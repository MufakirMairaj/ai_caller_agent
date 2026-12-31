"""LLM providers (Claude, Ollama) with a streamed tool-use loop.

Each provider keeps its own message history in its native format. The agent streams
text deltas out through `on_text` (the session splits them into sentences for TTS) and
announces tool calls through `on_tool_start` (used for filler phrases).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from loguru import logger

from app.config import Settings
from app.prompts import context_note
from app.state import CallContext
from app.tools import ToolBox, anthropic_tools, ollama_tools, openai_tools

TextCallback = Callable[[str], Awaitable[None] | None]
ToolStartCallback = Callable[[str, bool], Awaitable[None] | None]  # (tool name, text_already_spoken)
ToolDoneCallback = Callable[[str, dict], Awaitable[None] | None]  # (tool name, result)

MAX_TOOL_ROUNDS = 8
UNANSWERED_TURN = "Sorry, I didn't catch that. Could you say it again?"

# Models that accept mid-conversation {"role": "system"} messages.
_MID_SYSTEM_PREFIXES = (
    "claude-sonnet-5-5",
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-fable-5",
    "claude-mythos-5",
    "claude-haiku-5-5",
)


async def _maybe_await(result: Any) -> None:
    """Await the callback's result if it is async; do nothing if it was a normal function."""
    if asyncio.iscoroutine(result):
        await result


class LLMProvider(Protocol):
    name: str

    # Start a fresh conversation history that begins with the greeting.
    def seed(self, greeting: str) -> None: ...

    # Send the caller's words to the AI, run any tools it asks for, and return its full reply text.
    async def respond(
        self,
        user_text: str,
        context: str,
        on_text: TextCallback,
        on_tool_start: ToolStartCallback,
        on_tool_done: ToolDoneCallback,
    ) -> str: ...


# ============================================================================ Claude

_CLIENTS: dict[tuple, object] = {}


def _shared_client(key: tuple, factory):
    """One API client per event loop: the phone server builds a new session for every webhook, and reusing the
    client keeps its HTTPS connection to the LLM open (saves a TLS handshake, ~0.3-1 s, on every turn)."""
    import asyncio

    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return factory()
    k = (loop_id, *key)
    client = _CLIENTS.get(k)
    if client is None:
        if len(_CLIENTS) > 16:
            _CLIENTS.clear()
        client = _CLIENTS[k] = factory()
    return client


class ClaudeProvider:
    name = "claude"

    def __init__(self, settings: Settings, system_prompt: str, toolbox: ToolBox) -> None:
        """Create the Claude client and prepare the (cached) system prompt and tool list."""
        import anthropic

        if not settings.anthropic_api_key:
            # The SDK can also pick up `ant auth login` profiles, so only warn.
            logger.warning("ANTHROPIC_API_KEY is empty; relying on other SDK credentials.")
        self._anthropic = anthropic
        self.client = _shared_client(
            ("anthropic", settings.anthropic_api_key, settings.llm_timeout_sec),
            lambda: anthropic.AsyncAnthropic(
                api_key=settings.anthropic_api_key or None, max_retries=1, timeout=settings.llm_timeout_sec
            ),
        )
        self.s = settings
        self.model = settings.claude_model
        self.toolbox = toolbox
        # Frozen for the whole call -> cacheable prefix (tools + system).
        self.system = [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
        self.tools = anthropic_tools()
        self.messages: list[dict] = []
        self.usage = {"in": 0, "out": 0}
        self.mid_system_ok = self.model.startswith(_MID_SYSTEM_PREFIXES)

    def seed(self, greeting: str) -> None:
        """Start the history with a fake 'call connected' user turn followed by the greeting."""
        # History must start with a user turn.
        self.messages = [
            {"role": "user", "content": "(phone call connected)"},
            {"role": "assistant", "content": [{"type": "text", "text": greeting}]},
        ]

    def _request_kwargs(self) -> dict:
        """Build the parameters for one Claude API request (model, tools, history, caching, effort)."""
        kw: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.s.claude_max_tokens,
            "system": self.system,
            "tools": self.tools,
            "messages": self.messages,
            "cache_control": {"type": "ephemeral"},  # also cache the growing history
        }
        if self.model.startswith("claude-sonnet-5-5"):
            # Lowest-latency setting on Sonnet 5.5: no extended thinking.
            kw["thinking"] = {"type": "between_tools"}
            kw["output_config"] = {"effort": self.s.claude_effort}
        elif self.model.startswith(("claude-haiku-5-5", "claude-opus-5", "claude-fable-5", "claude-sonnet-5")):
            kw["output_config"] = {"effort": self.s.claude_effort}
        return kw

    async def _stream_once(self, on_text: TextCallback) -> tuple[Any, bool]:
        """Make one streamed Claude request, passing text to `on_text` as it arrives.

        Returns (final message, whether any text was spoken).
        """
        kw = self._request_kwargs()
        spoke = False
        if self.s.claude_fallbacks and self.model.startswith(
            ("claude-sonnet-5-5", "claude-opus-5", "claude-fable-5")
        ):
            cm = self.client.beta.messages.stream(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw
            )
        else:
            cm = self.client.messages.stream(**kw)
        async with cm as stream:
            async for event in stream:
                if event.type == "text" and event.text:
                    spoke = True
                    await _maybe_await(on_text(event.text))
            final = await stream.get_final_message()
        u = getattr(final, "usage", None)
        if u is not None:
            self.usage["in"] += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
            self.usage["out"] += u.output_tokens or 0
        return final, spoke

    async def respond(
        self,
        user_text: str,
        context: str,
        on_text: TextCallback,
        on_tool_start: ToolStartCallback,
        on_tool_done: ToolDoneCallback,
    ) -> str:
        """One caller turn with Claude: stream the reply, run tools it calls, repeat until it is done.

        Returns all the text Claude said this turn.
        """
        if self.mid_system_ok:
            self.messages.append({"role": "user", "content": user_text})
            self.messages.append({"role": "system", "content": context})
        else:
            self.messages.append({"role": "user", "content": f"[{context}]\n{user_text}"})

        full_text: list[str] = []
        for _ in range(MAX_TOOL_ROUNDS):
            final, spoke = await self._stream_once(on_text)
            tool_uses = [b for b in final.content if getattr(b, "type", "") == "tool_use"]
            if final.stop_reason in ("refusal", "max_tokens") or not final.content:
                # Keep the history valid for the next turn: an empty turn, or a tool call
                # with no result, would make every later request fail.
                logger.warning("Claude stopped ({}): {}", final.stop_reason, getattr(final, "stop_details", None))
                self.messages.append({"role": "assistant", "content": [{"type": "text", "text": UNANSWERED_TURN}]})
                break
            # Append the assistant turn unchanged (thinking/fallback blocks included).
            self.messages.append(
                {
                    "role": "assistant",
                    "content": [b.model_dump(exclude_none=True, by_alias=True, mode="json") for b in final.content],
                }
            )
            full_text.extend(b.text for b in final.content if getattr(b, "type", "") == "text")

            if final.stop_reason != "tool_use" or not tool_uses:
                break
            results = []
            for i, tu in enumerate(tool_uses):
                await _maybe_await(on_tool_start(tu.name, spoke or i > 0))
                out = await asyncio.to_thread(self.toolbox.execute, tu.name, tu.input)
                await _maybe_await(on_tool_done(tu.name, out))
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tu.id,
                        "content": json.dumps(out, ensure_ascii=False),
                        **({"is_error": True} if not out.get("ok", True) else {}),
                    }
                )
            # All results for one assistant turn go back in a single user message.
            self.messages.append({"role": "user", "content": results})
        return " ".join(t.strip() for t in full_text if t.strip())


# ============================================================================ OpenAI
class OpenAIProvider:
    """OpenAI Chat Completions with streamed text and tool calls."""

    name = "openai"

    def __init__(self, settings: Settings, system_prompt: str, toolbox: ToolBox) -> None:
        """Create the OpenAI client and prepare the system prompt and tool list."""
        from openai import AsyncOpenAI

        self.client = _shared_client(
            ("openai", settings.openai_api_key, settings.llm_timeout_sec),
            lambda: AsyncOpenAI(
                api_key=settings.openai_api_key or None, timeout=settings.llm_timeout_sec, max_retries=1
            ),
        )
        self.s = settings
        self.model = settings.openai_model
        self.toolbox = toolbox
        # Kept identical for the whole call, so OpenAI's automatic prompt caching applies.
        self.system = {"role": "system", "content": system_prompt}
        self.tools = openai_tools()
        self.messages: list[dict] = []
        self.usage = {"in": 0, "out": 0}

    def seed(self, greeting: str) -> None:
        """Start the history with the greeting the agent already said."""
        self.messages = [{"role": "assistant", "content": greeting}]

    def _request_kwargs(self) -> dict:
        """Build the parameters for one streamed OpenAI chat request."""
        kw: dict[str, Any] = {
            "model": self.model,
            "messages": [self.system, *self.messages],
            "tools": self.tools,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": self.s.claude_max_tokens,
        }
        if self.s.openai_reasoning_effort:
            kw["reasoning_effort"] = self.s.openai_reasoning_effort
        return kw

    async def respond(
        self,
        user_text: str,
        context: str,
        on_text: TextCallback,
        on_tool_start: ToolStartCallback,
        on_tool_done: ToolDoneCallback,
    ) -> str:
        """One caller turn with OpenAI: stream the reply, collect tool calls, run them, repeat until done.

        Returns all the text the model said this turn.
        """
        # The live cart goes after the caller's words, so the earlier history stays cacheable.
        self.messages.append({"role": "user", "content": user_text})
        self.messages.append({"role": "system", "content": context})
        full: list[str] = []
        for _ in range(MAX_TOOL_ROUNDS):
            text_parts: list[str] = []
            calls: dict[int, dict[str, str]] = {}
            stream = await self.client.chat.completions.create(**self._request_kwargs())
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    self.usage["in"] += chunk.usage.prompt_tokens or 0
                    self.usage["out"] += chunk.usage.completion_tokens or 0
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    text_parts.append(delta.content)
                    await _maybe_await(on_text(delta.content))
                for tc in delta.tool_calls or []:
                    call = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        call["id"] = tc.id
                    if tc.function and tc.function.name:
                        call["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        call["arguments"] += tc.function.arguments
            text = "".join(text_parts)
            ordered = [calls[i] for i in sorted(calls)]
            if not text.strip() and not ordered:
                # Keep the history well-formed even if the model returned nothing.
                self.messages.append({"role": "assistant", "content": UNANSWERED_TURN})
                break
            full.append(text)
            assistant: dict[str, Any] = {"role": "assistant", "content": text or None}
            if ordered:
                assistant["tool_calls"] = [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                    for c in ordered
                ]
            self.messages.append(assistant)
            if not ordered:
                break
            for i, c in enumerate(ordered):
                await _maybe_await(on_tool_start(c["name"], bool(text.strip()) or i > 0))
                # A malformed or truncated argument string comes back as a tool error, not a crash.
                out = await asyncio.to_thread(self.toolbox.execute, c["name"], c["arguments"] or "{}")
                await _maybe_await(on_tool_done(c["name"], out))
                self.messages.append(
                    {"role": "tool", "tool_call_id": c["id"], "content": json.dumps(out, ensure_ascii=False)}
                )
        return " ".join(t.strip() for t in full if t.strip())


# ============================================================================ Ollama
class OllamaProvider:
    name = "ollama"

    def __init__(self, settings: Settings, system_prompt: str, toolbox: ToolBox) -> None:
        """Create the local Ollama client and prepare the system prompt and tool list."""
        import ollama

        self.client = ollama.AsyncClient(host=settings.ollama_host)
        self.model = settings.ollama_model
        self.system_prompt = system_prompt
        self.toolbox = toolbox
        self.tools = ollama_tools()
        self.messages: list[dict] = []

    def seed(self, greeting: str) -> None:
        """Start the history with the greeting the agent already said."""
        self.messages = [{"role": "assistant", "content": greeting}]

    async def respond(
        self,
        user_text: str,
        context: str,
        on_text: TextCallback,
        on_tool_start: ToolStartCallback,
        on_tool_done: ToolDoneCallback,
    ) -> str:
        """One caller turn with a local Ollama model: stream the reply, run tools, repeat until done.

        Returns all the text the model said this turn.
        """
        self.messages.append({"role": "user", "content": user_text})
        full: list[str] = []
        for _ in range(MAX_TOOL_ROUNDS):
            system = {"role": "system", "content": f"{self.system_prompt}\n{context}"}
            text_parts: list[str] = []
            tool_calls: list[Any] = []
            stream = await self.client.chat(
                model=self.model,
                messages=[system, *self.messages],
                tools=self.tools,
                stream=True,
                options={"temperature": 0.3},
            )
            async for chunk in stream:
                msg = chunk.message
                if msg.content:
                    text_parts.append(msg.content)
                    await _maybe_await(on_text(msg.content))
                if msg.tool_calls:
                    tool_calls.extend(msg.tool_calls)
            text = "".join(text_parts)
            full.append(text)
            assistant: dict[str, Any] = {"role": "assistant", "content": text}
            if tool_calls:
                assistant["tool_calls"] = [
                    {"function": {"name": tc.function.name, "arguments": dict(tc.function.arguments or {})}}
                    for tc in tool_calls
                ]
            self.messages.append(assistant)
            if not tool_calls:
                break
            for i, tc in enumerate(tool_calls):
                await _maybe_await(on_tool_start(tc.function.name, bool(text.strip()) or i > 0))
                out = await asyncio.to_thread(
                    self.toolbox.execute, tc.function.name, dict(tc.function.arguments or {})
                )
                await _maybe_await(on_tool_done(tc.function.name, out))
                self.messages.append(
                    {"role": "tool", "content": json.dumps(out, ensure_ascii=False), "tool_name": tc.function.name}
                )
            # Refresh context (cart may have changed) on the next round.
            context = context_note(self.toolbox.ctx, self.toolbox.currency)
        return " ".join(t.strip() for t in full if t.strip())


# ============================================================================ Agent
class Agent:
    """Thin wrapper: updates call state from the user's words and calls the provider."""

    def __init__(self, provider: LLMProvider, ctx: CallContext, currency: str) -> None:
        """Keep the chosen AI provider and the call state together."""
        self.provider = provider
        self.ctx = ctx
        self.currency = currency
        self.interrupted = False
        self.extra_note = ""  # set by the session, e.g. "owner unavailable: take a callback"

    def seed(self, greeting: str) -> None:
        """Start the AI's conversation history with the greeting."""
        self.provider.seed(greeting)

    async def respond(
        self,
        user_text: str,
        on_text: TextCallback,
        on_tool_start: ToolStartCallback,
        on_tool_done: ToolDoneCallback,
        retry: bool = False,
    ) -> str:
        """Update call state with the caller's words, add a note about the cart, and ask the AI to reply.

        If the turn fails halfway, the history is rolled back so the next turn still works.
        """
        if not retry:  # a retried turn must not count the caller's words twice
            self.ctx.on_user_utterance(user_text)
        note = context_note(self.ctx, self.currency, interrupted=self.interrupted)
        if self.extra_note:
            note += " " + self.extra_note
        self.interrupted = False
        history = self.provider.messages  # type: ignore[attr-defined]
        mark = len(history)
        try:
            return await self.provider.respond(user_text, note, on_text, on_tool_start, on_tool_done)
        except BaseException:
            # Roll back a half-finished turn so the history stays valid
            # (e.g. no tool_use without its tool_result).
            del history[mark:]
            raise


def make_provider(settings: Settings, system_prompt: str, toolbox: ToolBox) -> LLMProvider:
    """Create the AI provider chosen in settings (ollama, openai or claude)."""
    if settings.llm_provider == "ollama":
        return OllamaProvider(settings, system_prompt, toolbox)
    if settings.llm_provider == "openai":
        return OpenAIProvider(settings, system_prompt, toolbox)
    return ClaudeProvider(settings, system_prompt, toolbox)
