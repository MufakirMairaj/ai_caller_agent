"""One "call": greeting, listen -> think -> speak loop, silence handling, transcript log."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from loguru import logger

from app.config import Settings
from app.escalation import CALLER_LINES, EscalationMonitor, Trigger, owner_number_now
from app.knowledge_base import KnowledgeBase
from app.llm_agent import Agent, make_provider
from app.order_store import OrderStore
from app.prompts import (
    DIDNT_CATCH,
    GREETING,
    LLM_ERROR,
    ORDER_NOT_SAVED,
    SILENCE_GOODBYE,
    SILENCE_PROMPTS,
    STILL_WORKING,
    SYSTEM_DOWN,
    CALLBACK_ASK,
    CALLBACK_AUTO,
    build_system_prompt,
    load_store_info,
)
from app.state import CallContext
from app.tools import FILLERS, OrderRules, ToolBox
from app.tts import SentenceSplitter
from app.ui import ConsoleUI

MAX_TURNS = 80
MAX_LLM_ERRORS = 3
# The model must never tell a caller an order exists when the system hasn't saved one.
_REPEATED_CONFIRMATION = re.compile(
    r"order (number|id|is (confirmed|placed|cancelled))|(is|has been) (confirmed|placed|cancelled)|total (is|comes|of)"
    r"|will be (delivered|ready)|delivered (today|tomorrow)", re.I
)
_FALSE_ORDER_CLAIM = re.compile(
    r"\border\b[^.?!]*\b(placed|confirmed|saved|booked|complete[d]?|successful(ly)?)\b|\border (number|id)\s*(is|was|:)?\s*(\d|zero|one|two|three|four|five|six|seven|eight|nine|ord)", re.I
)
_FUTURE_ORDER_TALK = re.compile(r"\b(shall|should|can|may|will|i'll|to|before|need to|could)\b", re.I)


class CallEnded(Exception):
    """The caller hung up (raised by an I/O's listen())."""


@dataclass
class Action:
    """What the call needs next: listen to the caller, transfer to a number, or end."""

    kind: str  # "listen" | "transfer" | "end"
    timeout: float = 0.0
    number: str = ""
    briefing: str = ""


# Session attributes saved between webhooks (the phone server keeps no memory between Twilio requests).
_STATE_FIELDS = (
    "llm_errors", "turns", "latencies", "pending", "escalation", "callback_mode", "callback_info", "silent",
    "finalized", "briefing", "transfer_targets", "wanted", "started_wall", "transcript_path", "recording_url",
)


# =============================================================================== I/O
class CallIO(Protocol):
    interrupted: bool

    async def listen(self, timeout: float) -> str | None:
        """Caller's words; '' if unintelligible; None on silence timeout."""

    # Speak (or print) one sentence to the caller.
    def say(self, sentence: str) -> None: ...

    # Wait until everything queued has been spoken.
    async def drain(self) -> None: ...

    # Release the microphone, speaker and background tasks.
    async def close(self) -> None: ...


class TextIO:
    """Type instead of speak. An empty line simulates silence."""

    def __init__(self, ui: ConsoleUI) -> None:
        """Text mode: keep a reference to the console UI."""
        self.ui = ui
        self.interrupted = False

    async def listen(self, timeout: float) -> str | None:
        """Read a typed line from the keyboard. An empty line counts as silence (returns None)."""
        try:
            line = await asyncio.to_thread(self.ui.console.input, "[bold green]You:[/] ")
        except EOFError:
            return None
        line = line.strip()
        return line or None

    def say(self, sentence: str) -> None:
        """Print the agent's sentence on screen instead of speaking it."""
        self.ui.agent(sentence)

    async def drain(self) -> None:
        """Nothing to wait for in text mode."""
        return None

    async def close(self) -> None:
        """Nothing to clean up in text mode."""
        return None

    async def transfer(self, number: str, briefing: str, timeout: int) -> bool:
        """Text mode can't dial: show the transfer and ask the tester whether the owner answered."""
        self.ui.info(f"[TRANSFER to {number}] Owner hears first: {briefing}")
        try:
            ans = await asyncio.to_thread(self.ui.console.input, f"Did the owner answer within {timeout}s? [y/N] ")
        except EOFError:
            return False
        return ans.strip().lower().startswith("y")


class VoiceIO:
    """Mic + VAD + Whisper in, Piper + speakers out.

    Sentences are synthesized and played in a pipeline (sentence N+1 is synthesized
    while N plays). By default the mic is muted while the agent speaks. With barge-in
    enabled (headphones!), caller speech stops playback and drops queued sentences.
    """

    def __init__(self, settings: Settings, ui: ConsoleUI, models: "VoiceModels") -> None:
        """Open the mic and speaker, set up echo cancellation and start the speak pipeline tasks."""
        from app.audio_io import Microphone, Speaker, make_echo_canceller
        from app.vad import FRAME, SAMPLE_RATE, UtteranceSegmenter

        self.s = settings
        self.ui = ui
        self.models = models
        self.aec = make_echo_canceller() if settings.echo_cancellation else None
        if settings.barge_in and self.aec is None:
            ui.warn("Barge-in is on without echo cancellation: use headphones, or Sara may interrupt herself.")
        self.mic = Microphone(settings.input_device, self.aec)
        self.speaker = Speaker(settings.output_device, self.aec)
        frame_ms = FRAME / SAMPLE_RATE * 1000
        self._barge_frames = max(3, round(settings.barge_in_min_speech_ms / frame_ms))
        self.segmenter = UtteranceSegmenter(
            models.vad, end_silence_ms=settings.end_silence_ms, max_utterance_sec=settings.max_utterance_sec
        )
        self.interrupted = False  # skip queued speech
        self.stop = threading.Event()  # set by hang_up(): end the call from outside (web UI button)
        self.unspoken: list[str] = []  # sentences cut off by an interruption, in order
        self.was_interrupted = False  # tell the LLM on the next turn
        self._text_q: asyncio.Queue[str | None] = asyncio.Queue()
        self._audio_q: asyncio.Queue[object] = asyncio.Queue(maxsize=3)
        self._speaking = threading.Event()
        self._pending = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._tasks: list[asyncio.Task] = []
        self._barge_stop = threading.Event()
        self._barge_thread: threading.Thread | None = None
        self.mic.start()
        self.mic.muted.set()
        if self.aec is not None:
            self.aec.set_delay(int((self.mic.latency + 0.05) * 1000))
        self._tasks = [asyncio.create_task(self._synth_loop()), asyncio.create_task(self._play_loop())]

    # ------------------------------------------------------------------- output
    def say(self, sentence: str) -> None:
        """Queue a sentence to be turned into audio and played (returns immediately)."""
        if not sentence.strip():
            return
        self.ui.agent(sentence)
        self._pending += 1
        self._idle.clear()
        self._text_q.put_nowait(sentence)

    def _done_one(self) -> None:
        """Mark one queued sentence as finished; when none are left, signal 'idle'."""
        self._pending = max(0, self._pending - 1)
        if self._pending == 0:
            self._idle.set()

    async def _synth_loop(self) -> None:
        """Background task: take sentences from the queue and turn them into audio with Piper TTS.

        Sentences arriving after an interruption are not spoken but saved in `unspoken`.
        """
        while True:
            sentence = await self._text_q.get()
            if sentence is None:
                await self._audio_q.put(None)
                return
            if self.interrupted or self.stop.is_set():
                self.unspoken.append(sentence)
                self._done_one()
                continue
            try:
                audio = await asyncio.to_thread(self.models.tts.synthesize, sentence)
            except Exception:
                logger.exception("TTS failed for: {}", sentence)
                self._done_one()
                continue
            await self._audio_q.put((sentence, audio))

    async def _play_loop(self) -> None:
        """Background task: play each synthesized sentence on the speaker, one after another.

        If playback is cut off by the caller, the sentence is saved in `unspoken`.
        """
        while True:
            item = await self._audio_q.get()
            if item is None:
                return
            sentence, audio = item
            try:
                if self.interrupted or self.stop.is_set():
                    self.unspoken.append(sentence)
                else:
                    self._begin_speaking()
                    finished = await asyncio.to_thread(self.speaker.play, audio, self.models.tts.sample_rate)
                    if not finished:
                        self.unspoken.append(sentence)
            except Exception:
                logger.exception("Playback failed")
            finally:
                self._done_one()
                if self._pending == 0:
                    self._end_speaking()

    def _begin_speaking(self) -> None:
        """Called when the agent starts talking.

        With barge-in: keep the mic open and start a thread that listens for the caller interrupting.
        Without barge-in: mute the mic so the agent doesn't hear itself.
        """
        if self._speaking.is_set():
            return
        self._speaking.set()
        if self.s.barge_in:
            if self._barge_thread is not None and self._barge_thread.is_alive():
                self._barge_stop.set()
                self._barge_thread.join(0.2)  # only one thread may feed the segmenter
            self.segmenter.reset()
            self.segmenter.start_frames = self._barge_frames  # stricter while Sara talks
            self.segmenter.min_rms = self.s.barge_in_min_rms
            self.mic.clear()
            self.mic.muted.clear()
            self._barge_stop.clear()
            self._barge_thread = threading.Thread(target=self._barge_monitor, daemon=True)
            self._barge_thread.start()
        else:
            self.mic.muted.set()

    def _end_speaking(self) -> None:
        """Called when the agent stops talking: stop the barge-in listener thread."""
        self._speaking.clear()
        self._barge_stop.set()

    def _barge_monitor(self) -> None:
        """Runs while the agent speaks: if the caller starts talking, stop playback."""
        grace_until = time.monotonic() + 0.3  # let the echo canceller settle on each new reply
        while not self._barge_stop.is_set():
            frame = self.mic.read(timeout=0.05)
            if frame is None:
                continue
            if time.monotonic() < grace_until:
                continue
            ev = self.segmenter.feed(frame)
            if ev is not None and ev.kind == "start":
                logger.info("Barge-in detected")
                self.ui.info("(caller interrupted, listening…)")
                self.interrupted = True
                self.was_interrupted = True
                self.speaker.stop()
                return  # segmenter stays in_speech; listen() continues the utterance

    async def drain(self) -> None:
        """Wait until all queued sentences have been played, then stop the barge-in thread."""
        await self._idle.wait()
        if self._barge_thread is not None:
            self._barge_stop.set()
            await asyncio.to_thread(self._barge_thread.join, 1.0)
            self._barge_thread = None

    # ------------------------------------------------------------------- input
    def _capture(self, timeout: float) -> object:
        """Blocking: returns audio array, None (silence timeout) or 'noise'."""
        self.segmenter.start_frames = 3
        self.segmenter.min_rms = 0.0
        if not self.segmenter.in_speech:
            self.segmenter.reset()
            time.sleep(0.15)  # let speaker echo die out before unmuting
            self.mic.clear()
        self.mic.muted.clear()
        started = self.segmenter.in_speech
        deadline = time.monotonic() + timeout
        try:
            while True:
                if self.stop.is_set() or (not started and time.monotonic() > deadline):
                    return None
                frame = self.mic.read(timeout=0.1)
                if frame is None:
                    continue
                ev = self.segmenter.feed(frame)
                if ev is None:
                    continue
                if ev.kind == "start":
                    started = True
                elif ev.kind == "end":
                    return ev.audio if ev.audio is not None else "noise"
        finally:
            self.mic.muted.set()

    def _wait_for_voice(self) -> None:
        """Blocking: listen on the mic until someone says something (used by --auto mode)."""
        self.segmenter.reset()
        self.mic.clear()
        self.mic.muted.clear()
        try:
            while True:
                frame = self.mic.read(timeout=0.1)
                if frame is not None and (ev := self.segmenter.feed(frame)) is not None and ev.kind == "end":
                    return
        finally:
            self.mic.muted.set()

    async def wait_for_caller(self) -> None:
        """Auto-answer mode: block until someone says something on the line."""
        await asyncio.to_thread(self._wait_for_voice)

    async def listen(self, timeout: float) -> str | None:
        """Listen for the caller's next sentence and turn it into text with Whisper.

        Returns the text, '' if it couldn't be understood, or None if the caller stayed silent.
        """
        if self.stop.is_set():
            raise CallEnded()
        self.interrupted = False
        if not self.was_interrupted:
            self.unspoken = []
        self.ui.listening()
        deadline = time.monotonic() + timeout  # shared, so line noise can't keep a dead call open
        while True:
            audio = await asyncio.to_thread(self._capture, max(0.2, deadline - time.monotonic()))
            if self.stop.is_set():
                raise CallEnded()
            if audio is None:
                return None
            if isinstance(audio, str):  # too short / noise: keep listening
                continue
            text = await asyncio.to_thread(self.models.stt.transcribe, audio)
            return text.strip()

    def hang_up(self) -> None:
        """End the call from another thread: stop speaking now and make listen() raise CallEnded."""
        self.stop.set()
        try:
            self.speaker.stop()
        except Exception:
            pass

    async def close(self) -> None:
        """Stop the speak pipeline tasks and close the microphone at the end of a call."""
        await self._text_q.put(None)
        for t in self._tasks:
            try:
                await asyncio.wait_for(t, 5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                t.cancel()
        self.mic.stop()


@dataclass
class VoiceModels:
    """Heavy models loaded once at startup and reused for every call."""

    vad: object
    stt: object
    tts: object

    @classmethod
    def load(cls, settings: Settings, product_names: list[str]) -> "VoiceModels":
        """Load the voice-activity detector, Whisper (speech-to-text) and Piper (text-to-speech)."""
        from app.stt import WhisperSTT
        from app.tts import PiperTTS
        from app.vad import SileroVAD

        return cls(
            vad=SileroVAD(settings.vad_threshold),
            stt=WhisperSTT(settings, product_names),
            tts=PiperTTS(settings),
        )


# =============================================================================== log
# 13-19 digits (optionally spaced) = a card number: never stored in transcripts (security).
_CARD_DIGITS = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def redact(text: str) -> str:
    """Remove anything that looks like a payment card number."""
    return _CARD_DIGITS.sub("[card number removed]", text or "")


@dataclass
class CallLog:
    started: datetime
    events: list[dict] = field(default_factory=list)

    def add(self, role: str, text: str, **extra) -> None:
        """Add one line to the call transcript (who spoke, what was said, the time)."""
        self.events.append(
            {"t": datetime.now().isoformat(timespec="seconds"), "role": role, "text": redact(text), **extra}
        )

    def path_for(self, logs_dir: Path, call_id: str) -> Path:
        """logs/call_<date>_<time>_<call id tail>.json (unique even for simultaneous calls)."""
        tail = re.sub(r"[^\w-]", "", call_id)[-40:]
        return logs_dir / f"call_{self.started:%Y%m%d_%H%M%S}{'_' + tail if tail else ''}.json"

    def save(self, logs_dir: Path, ctx: CallContext, tool_log: list[dict], provider: str, extra: dict | None = None) -> Path:
        """Write the transcript, final state and tool calls to the call's JSON file."""
        logs_dir.mkdir(parents=True, exist_ok=True)
        path = self.path_for(logs_dir, ctx.call_id)
        data = {
            "call_id": ctx.call_id,
            "caller_number": ctx.caller_number,
            "started": self.started.isoformat(timespec="seconds"),
            "ended": datetime.now().isoformat(timespec="seconds"),
            "provider": provider,
            "final_state": ctx.state.value,
            "end_reason": ctx.end_reason,
            "order_ids": ctx.order_ids,
            "cancelled_orders": ctx.cancelled_orders,
            "escalations": ctx.escalations,
            "customer": {"name": ctx.customer_name, "phone": ctx.phone},
            **(extra or {}),
            "transcript": self.events,
            "tool_calls": tool_log,
        }
        path.write_text(redact(json.dumps(data, indent=2, ensure_ascii=False, default=str)), encoding="utf-8")
        return path


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 3)


# =============================================================================== session
class CallSession:
    def __init__(
        self,
        settings: Settings,
        kb: KnowledgeBase,
        store: OrderStore,
        io: CallIO,
        ui: ConsoleUI,
        *,
        notifier=None,
        kb_index=None,
        call_id: str = "",
        caller_number: str = "",
        sync=None,
    ) -> None:
        """Set up one call: fresh call state, tools, system prompt, LLM provider and transcript log."""
        self.s = settings
        self.io = io
        self.ui = ui
        self.store = store
        self.notifier = notifier
        self.sync = sync  # S3Sync on AWS: transcripts are uploaded to the bucket
        import app.tools as tools_mod

        tools_mod.LOCAL_COUNTRY_CODE = settings.phone_country_code
        self.ctx = CallContext(call_id=call_id or f"LOCAL-{uuid.uuid4().hex[:10]}", caller_number=caller_number)
        if call_id:
            self.ctx.idempotency_key = call_id  # one order per phone call, even if a webhook is retried
        self.monitor = EscalationMonitor(settings)
        self.toolbox = ToolBox(
            kb,
            store,
            self.ctx,
            settings.currency,
            on_warning=ui.warn,
            rules=OrderRules.from_settings(settings),
            kb_index=kb_index,
            on_event=self._on_event,
        )
        system = build_system_prompt(
            settings.store_name,
            settings.currency,
            kb.categories(),
            "" if kb_index is not None else load_store_info(settings.store_info_path),
            knowledge=kb_index is not None,
            payment_methods=settings.payment_method_list,
        )
        self.provider = make_provider(settings, system, self.toolbox)
        self.agent = Agent(self.provider, self.ctx, settings.currency)
        self.log = CallLog(started=datetime.now())
        self.transcript_path = self.log.path_for(settings.logs_dir, self.ctx.call_id)
        self.llm_errors = 0
        self.turns = 0
        self.started_wall = time.time()
        self.latencies: list[float] = []
        self.pending: Trigger | None = None
        self.escalation: dict | None = None
        self.callback_mode = False
        self.callback_info: dict | None = None
        self.silent = 0
        self.finalized = False
        self.briefing = ""
        self.transfer_targets: list[tuple[str, str]] = []  # (label, number) still to try
        self.wanted: Action | None = None  # a transfer the session asked for
        self.recording_url = ""

    # ---------------------------------------------------------------- events from tools (worker thread)
    def _on_event(self, kind: str, data: dict) -> None:
        """React to something a tool did: email the owner, or queue an escalation."""
        if kind == "order_saved" and self.notifier:
            self.notifier.order_confirmed(data["order"], data["order_id"], data.get("saved_to", ""), str(self.transcript_path))
        elif kind == "order_cancelled" and self.notifier:
            self.notifier.order_cancelled(data["order"])
        elif kind == "escalate" and not self.escalation and not self.callback_mode:
            self.pending = Trigger(data["code"], data.get("summary", ""))
        elif kind == "fault" and not self.escalation:
            self.pending = Trigger("E10", f"{data.get('where')}: {data.get('error')}")
        elif kind == "callback":
            self.callback_info = data

    def _say(self, text: str) -> None:
        """Speak a fixed sentence and add it to the transcript."""
        self.log.add("agent", text)
        self.io.say(text)

    # ---------------------------------------------------------------- save / resume between webhooks
    def snapshot(self) -> dict:
        """Everything needed to continue this call in another process (pickled by the call store)."""
        monitor = {k: v for k, v in vars(self.monitor).items() if k != "s"}
        return {
            "v": 1,
            "ctx": self.ctx,
            "log": self.log,
            "monitor": monitor,
            "messages": self.provider.messages,
            "usage": getattr(self.provider, "usage", None),
            "agent": {"extra_note": self.agent.extra_note, "interrupted": self.agent.interrupted},
            "toolbox": {"log": self.toolbox.log, "kb_queries": self.toolbox.kb_queries,
                        "lookup_phone": getattr(self.toolbox, "_lookup_phone", None)},
            "fields": {f: getattr(self, f) for f in _STATE_FIELDS},
        }

    def restore(self, data: dict) -> "CallSession":
        """Load a snapshot into this freshly built session (same settings, store, IO)."""
        self.ctx = data["ctx"]
        self.toolbox.ctx = self.ctx
        self.agent.ctx = self.ctx
        self.log = data["log"]
        for k, v in data["monitor"].items():
            setattr(self.monitor, k, v)
        self.provider.messages = data["messages"]
        if data.get("usage") is not None and hasattr(self.provider, "usage"):
            self.provider.usage = data["usage"]
        self.agent.extra_note = data["agent"]["extra_note"]
        self.agent.interrupted = data["agent"]["interrupted"]
        self.toolbox.log = data["toolbox"]["log"]
        self.toolbox.kb_queries = data["toolbox"]["kb_queries"]
        if data["toolbox"].get("lookup_phone") is not None:
            self.toolbox._lookup_phone = data["toolbox"]["lookup_phone"]
        for k, v in data["fields"].items():
            setattr(self, k, v)
        return self

    # ---------------------------------------------------------------- step API (phone server)
    def _listen(self) -> Action:
        return Action("listen", timeout=self.s.esc_silence_sec)

    async def start(self) -> Action:
        """Greet the caller. Returns what to do next (always: listen)."""
        greeting = GREETING.format(store_name=self.s.store_name)
        self.agent.seed(greeting)
        self._say(greeting)
        await self.io.drain()
        return self._listen()

    async def step(self, text: str | None, confidence: float | None = None) -> Action:
        """Handle one thing the caller said (None = silence, '' = not understood) and return the next action."""
        try:
            await self._handle(text, confidence)
        except Exception:
            logger.exception("Call {} failed while handling a turn", self.ctx.call_id)
            self.ctx.request_end(self.ctx.end_reason or "aborted")
        return await self._next_action()

    async def transfer_result(self, answered: bool) -> Action:
        """The transfer the session asked for was answered (True) or not (False)."""
        try:
            await self._after_transfer(answered)
        except Exception:
            logger.exception("Call {} failed after a transfer", self.ctx.call_id)
            self.ctx.request_end(self.ctx.end_reason or "aborted")
        return await self._next_action()

    async def hangup(self) -> None:
        """The caller hung up. A transfer that was still ringing counts as not answered (-> callback)."""
        if self.finalized:
            return
        if self.escalation and not self.escalation.get("callback_required"):
            self.transfer_targets = []
            try:
                await self._after_transfer(False)
            except Exception:
                logger.exception("Call {}: could not record the unanswered transfer", self.ctx.call_id)
        self.wanted = None
        await self.end("caller hung up")

    async def end(self, reason: str = "") -> None:
        """Finish the call once: state, transcript, calls row, callback email."""
        if self.finalized:
            return
        self.finalized = True
        if not self.ctx.end_requested:
            self.ctx.request_end(reason or ("max turns" if self.turns >= MAX_TURNS else "aborted"))
        self.ctx.finish()
        await self._finalize()

    async def _next_action(self) -> Action:
        if self.wanted is not None:
            action, self.wanted = self.wanted, None
            return action
        if self.ctx.end_requested or self.turns >= MAX_TURNS:
            await self.end()
            return Action("end")
        return self._listen()

    async def _handle(self, text: str | None, confidence: float | None) -> None:
        if text is None:
            self.silent += 1
            self.log.add("system", "silence")
            trig = self.monitor.on_silence()
            if trig and not self.escalation:
                await self._escalate(trig)
                return
            if self.silent > self.s.max_silence_prompts or (self.escalation and self.silent > 1):
                self._say(SILENCE_GOODBYE)
                await self.io.drain()
                self.ctx.request_end("silence")
                return
            self._say(SILENCE_PROMPTS[min(self.silent - 1, len(SILENCE_PROMPTS) - 1)])
            await self.io.drain()
            return
        self.silent = 0
        if not text:
            self._say(DIDNT_CATCH)
            await self.io.drain()
            trig = self.monitor.on_didnt_catch()
            if trig and not self.escalation:
                await self._escalate(trig)
            return
        self.turns += 1
        self.log.add("caller", text, **({"confidence": confidence} if confidence is not None else {}))
        trig = None if (self.escalation or self.callback_mode) else self.monitor.on_caller_turn(text, confidence)
        if trig:
            self.ctx.on_user_utterance(text)
            await self._escalate(trig)
            return
        await self._agent_turn(text)
        if self.pending and not self.escalation:
            trig, self.pending = self.pending, None
            await self._escalate(trig)
        self.ui.status(self.ctx)

    # ---------------------------------------------------------------- local loop (text / microphone)
    async def run(self) -> CallContext:
        """Run the whole call: greet, then listen -> think -> speak until it ends; then save everything."""
        try:
            action = await self.start()
            while action.kind != "end":
                if action.kind == "transfer":
                    answered = await self.io.transfer(action.number, action.briefing, int(action.timeout))
                    action = await self.transfer_result(answered)
                    continue
                text = await self.io.listen(action.timeout)
                if not text and getattr(self.io, "was_interrupted", False):
                    # The "interruption" had no words in it (a cough, noise, or echo):
                    # carry on with what Sara was saying instead of going quiet.
                    self.io.was_interrupted = False
                    resume = list(getattr(self.io, "unspoken", []))
                    self.log.add("system", "false interruption, resuming")
                    for sentence in resume:
                        self.io.say(sentence)
                    await self.io.drain()
                    if resume:
                        continue
                if text and isinstance(self.io, VoiceIO):
                    self.ui.customer(text)
                action = await self.step(text, getattr(self.io, "last_confidence", None))
        except CallEnded:
            self.ctx.request_end(self.ctx.end_reason or "caller hung up")
        finally:
            await self.end()
        return self.ctx

    # ---------------------------------------------------------------- end of call
    def _outcome(self) -> str:
        if self.ctx.order_ids:
            return "order placed"
        if self.ctx.cancelled_orders:
            return "order cancelled"
        if self.escalation:
            return "transferred" if self.escalation.get("answered_by_owner") == "yes" else "callback required"
        if self.ctx.end_reason == "silence":
            return "silence"
        if self.ctx.end_reason in ("llm failure", "system fault", "aborted"):
            return "error"
        return "no order"

    def _cost(self, duration: float) -> float:
        usage = getattr(self.provider, "usage", {}) or {}
        llm = usage.get("in", 0) / 1e6 * self.s.cost_llm_in_per_m + usage.get("out", 0) / 1e6 * self.s.cost_llm_out_per_m
        phone = duration / 60 * self.s.cost_phone_per_min
        stt = self.turns * self.s.cost_stt_per_15s
        return round(llm + phone + stt, 4)

    async def _finalize(self) -> None:
        """Save transcript + calls row; make sure an unanswered escalation becomes a callback the owner hears about."""
        esc = self.escalation
        if esc and esc.get("callback_required") == "yes":
            info = self.callback_info or {}
            if not info:  # caller hung up before giving details: call back on the caller ID
                try:
                    await asyncio.to_thread(
                        self.store.save_callback,
                        self.ctx.customer_name or "unknown",
                        self.ctx.phone or self.ctx.caller_number or "unknown",
                        esc["summary"],
                        self.ctx.call_id,
                        esc["reason_code"],
                    )
                except Exception:
                    logger.exception("Could not save callback")
            if self.notifier:
                self.notifier.callback_required(
                    esc,
                    info.get("name") or self.ctx.customer_name,
                    info.get("phone") or self.ctx.phone or self.ctx.caller_number,
                    info.get("reason", ""),
                )
        duration = time.time() - self.started_wall
        extra = {
            "duration_sec": round(duration, 1),
            "outcome": self._outcome(),
            "avg_speech_confidence": self.monitor.avg_confidence,
            "latency_sec": {"median": _percentile(self.latencies, 0.5), "p95": _percentile(self.latencies, 0.95),
                            "turns": self.latencies},
            "llm_usage": getattr(self.provider, "usage", None),
            "est_cost_usd": self._cost(duration),
            "recording_url": self.recording_url or getattr(self.io, "recording_url", ""),
        }
        try:
            path = self.log.save(self.s.logs_dir, self.ctx, self.toolbox.log, self.provider.name, extra)
        except Exception:
            logger.exception("Could not save transcript")
            path = self.transcript_path
        if self.sync is not None and getattr(self.sync, "enabled", False) and Path(path).exists():
            try:
                await asyncio.to_thread(self.sync.push, Path(path))
                path = self.sync.uri(Path(path))
            except Exception:
                logger.exception("Could not upload transcript")
        row = {
            "call_id": self.ctx.call_id,
            "caller_number": self.ctx.caller_number,
            "started": self.log.started.strftime("%Y-%m-%d %H:%M:%S"),
            "ended": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "duration_sec": extra["duration_sec"],
            "outcome": extra["outcome"],
            "order_id": ", ".join(self.ctx.order_ids),
            "escalation_code": ", ".join(self.ctx.escalations),
            "turns": self.turns,
            "avg_speech_confidence": extra["avg_speech_confidence"],
            "median_latency_sec": extra["latency_sec"]["median"],
            "p95_latency_sec": extra["latency_sec"]["p95"],
            "est_cost_usd": extra["est_cost_usd"],
            "transcript_path": str(path),
            "recording_url": extra["recording_url"],
        }
        try:
            await asyncio.to_thread(self.store.save_call, row)
        except Exception:
            logger.exception("Could not save call row")
        self.ui.info(f"Call ended ({self.ctx.end_reason}). Transcript: {path}")

    # ---------------------------------------------------------------- escalation (ES-1..ES-4)
    def _summary(self, trig: Trigger) -> str:
        last = next((e["text"] for e in reversed(self.log.events) if e["role"] == "caller"), "")
        parts = [f"{trig.reason}" + (f" ({trig.detail})" if trig.detail else "")]
        if last:
            parts.append(f'Caller last said: "{last[:140]}"')
        if not self.ctx.cart.is_empty():
            parts.append(f"Cart: {self.ctx.cart.summary(self.s.currency)}")
        if self.ctx.customer_name:
            parts.append(f"Name: {self.ctx.customer_name}")
        return ". ".join(parts)[:500]

    async def _escalate(self, trig: Trigger) -> None:
        """Tell the caller, record + email the escalation, then ask for a transfer (or take a callback)."""
        if self.escalation:
            return
        code = trig.code
        self.ctx.escalations.append(code)
        self.log.add("system", f"escalation {code}: {trig.reason} {trig.detail}")
        self._say(CALLER_LINES[code])
        number, label = owner_number_now(self.s)
        can_transfer = bool(number) and getattr(self.io, "can_transfer", hasattr(self.io, "transfer"))
        summary = self._summary(trig)
        esc = {
            "escalation_id": f"ESC-{self.ctx.call_id}",
            "call_id": self.ctx.call_id,
            "caller_number": self.ctx.caller_number,
            "reason_code": code,
            "reason": trig.reason,
            "summary": summary,
            "transferred_to": f"{label} {number}" if can_transfer else "",
            "answered_by_owner": "",
            "callback_required": "",
            "_detail": trig.detail,
        }
        self.escalation = esc
        public = {k: v for k, v in esc.items() if not k.startswith("_")}
        await asyncio.to_thread(self.store.save_escalation, dict(public))
        if self.notifier:
            self.notifier.escalation(public)  # owner is emailed in every case

        if can_transfer:
            await self.io.drain()
            self.briefing = f"Call from your {self.s.store_name} phone assistant. {summary}"  # ES-2
            self.transfer_targets = [(label, number)]
            if label == "owner" and self.s.backup_phone and self.s.backup_phone != number:
                self.transfer_targets.append(("backup", self.s.backup_phone))
            self._dial_next(first=True)
            return
        await self._after_transfer(False, attempted=False)

    def _dial_next(self, first: bool = False) -> None:
        label, number = self.transfer_targets.pop(0)
        if not first:
            self._say("The owner isn't picking up, so let me try another number.")
            self.escalation["transferred_to"] += f", {label} {number}"
        self.wanted = Action("transfer", timeout=self.s.transfer_timeout_sec, number=number, briefing=self.briefing)

    async def _after_transfer(self, answered: bool, attempted: bool = True) -> None:
        esc = self.escalation
        if esc is None:
            return
        if not answered and self.transfer_targets:
            self._dial_next()
            return
        self.transfer_targets = []
        if answered:
            esc.update(answered_by_owner="yes", callback_required="no")
            await asyncio.to_thread(
                self.store.update_escalation, esc["escalation_id"],
                {"answered_by_owner": "yes", "callback_required": "no", "status": "Transferred",
                 "transferred_to": esc["transferred_to"]},
            )
            self.ctx.request_end("transferred to owner")
            return

        # ES-3: nobody answered (or no transfer possible): take a callback.
        esc.update(answered_by_owner="no" if attempted else "not attempted", callback_required="yes")
        await asyncio.to_thread(
            self.store.update_escalation, esc["escalation_id"],
            {"answered_by_owner": esc["answered_by_owner"], "callback_required": "yes", "status": "Callback Required",
             "transferred_to": esc["transferred_to"]},
        )
        code = esc["reason_code"]
        if code in ("E9", "E10"):  # no point continuing the conversation: call back on the caller ID
            self._say(CALLBACK_AUTO)
            await self.io.drain()
            detail = esc.get("_detail", "")
            reason = "silence" if code == "E9" else ("llm failure" if detail.startswith("llm") else "system fault")
            self.ctx.request_end(reason)
            return
        self.callback_mode = True
        caller = self.ctx.phone or self.ctx.caller_number
        self.agent.extra_note = (
            "OWNER UNAVAILABLE: the transfer was not answered. Collect the caller's name, the best number "
            f"(caller ID {caller or 'unknown'}: confirm it) and what they need, call request_human_callback, "
            "then say a short goodbye and call end_call. Do not offer another transfer."
        )
        self._say(CALLBACK_ASK)
        await self.io.drain()

    # ---------------------------------------------------------------- one agent turn
    def _guard(self, sentence: str) -> str:
        """Replace a claim that an order exists when none has actually been saved."""
        claim = _FALSE_ORDER_CLAIM.search(sentence)
        if not claim or _FUTURE_ORDER_TALK.search(sentence):
            return sentence
        if self.ctx.order_ids and self.ctx.cart.is_empty():
            return sentence
        logger.warning("Blocked false order claim: {}", sentence)
        self.log.add("system", f"blocked false order claim: {sentence}")
        return ORDER_NOT_SAVED

    async def _agent_turn(self, text: str) -> None:
        """Send the caller's words to the AI and speak its reply sentence by sentence as it streams in."""
        if getattr(self.io, "was_interrupted", False):
            self.agent.interrupted = True
            self.io.was_interrupted = False
        splitter = SentenceSplitter()
        spoken: list[str] = []
        filler_used = False
        t0 = time.perf_counter()
        first_audio: float | None = None

        announced = False

        def mark_speaking() -> None:
            """Latency = caller's words received -> the agent starts speaking (a filler phrase counts)."""
            nonlocal first_audio
            if first_audio is None:
                first_audio = time.perf_counter() - t0

        def emit(sentence: str, from_app: bool = False) -> None:
            nonlocal first_audio
            if announced and not from_app and _REPEATED_CONFIRMATION.search(sentence):
                logger.debug("Dropped repeated confirmation: {}", sentence)
                return  # the app already read the order number and total
            if first_audio is None:
                first_audio = time.perf_counter() - t0
            sentence = self._guard(sentence) if not from_app else sentence
            spoken.append(sentence)
            self.io.say(sentence)

        def flush() -> None:
            for sentence in splitter.flush():
                emit(sentence)

        def on_text(delta: str) -> None:
            if self.pending:  # an escalation was requested: the system speaks next
                return
            for sentence in splitter.feed(delta):
                emit(sentence)

        def on_tool_start(name: str, already_spoke: bool) -> None:
            nonlocal filler_used
            self.ui.tool(name)
            flush()  # anything said before the tool runs is heard before the wait
            if not filler_used and not already_spoke and not spoken and name in FILLERS:
                filler_used = True
                mark_speaking()
                self._say(FILLERS[name])

        def on_tool_done(name: str, result: dict) -> None:
            nonlocal announced
            args = self.toolbox.log[-1]["args"] if self.toolbox.log else {}
            trig = self.monitor.on_tool_result(name, args, result, self.ctx)
            if trig and not self.pending and not self.escalation and not self.callback_mode:
                self.pending = trig
            if name in ("place_order", "cancel_order") and result.get("ok"):
                flush()
                emit(result["announcement"], from_app=True)
                announced = True

        async def still_working() -> None:
            nonlocal filler_used
            await asyncio.sleep(self.s.filler_after_sec)
            if not spoken and not filler_used:
                filler_used = True
                mark_speaking()
                self._say(STILL_WORKING)

        tool_mark = len(self.toolbox.log)
        # A buffered IO (phone server) speaks the whole reply at once, so a "still working" line makes no sense.
        watchdog = asyncio.create_task(still_working()) if not getattr(self.io, "buffered", False) else None
        try:
            for attempt in (1, 2):
                try:
                    await self.agent.respond(text, on_text, on_tool_start, on_tool_done, retry=attempt > 1)
                    self.llm_errors = 0
                    break
                except Exception as e:
                    logger.exception("LLM turn failed (attempt {})", attempt)
                    self.ui.error(f"LLM error: {e}")
                    flush()
                    # E10: one quick retry if there's time left in the recovery window, else escalate.
                    if attempt == 1 and not spoken and time.perf_counter() - t0 < self.s.esc_fault_recovery_sec:
                        continue
                    self.llm_errors += 1
                    if not self.escalation:
                        self.pending = Trigger("E10", f"llm: {type(e).__name__}: {str(e)[:100]}")
                    elif self.llm_errors >= MAX_LLM_ERRORS:
                        self._give_up()
                    else:
                        self._say(LLM_ERROR)
                        spoken.append(LLM_ERROR)
                    break
        finally:
            if watchdog is not None:
                watchdog.cancel()
        flush()
        if first_audio is not None:
            self.latencies.append(round(first_audio, 3))
        if spoken:
            reply = " ".join(spoken)
            self.log.add("agent", reply, first_audio_sec=round(first_audio or 0, 2))
            trig = self.monitor.on_agent_reply(reply)
            searched_and_missed = any(
                e["tool"] == "search_knowledge" and e["result"].get("found") is False
                for e in self.toolbox.log[tool_mark:]
            )
            if not trig and not searched_and_missed:
                trig = self.monitor.on_knowledge_gap_reply(reply)
            if trig and not self.pending and not self.escalation and not self.callback_mode:
                self.pending = trig
        elif not self.ctx.end_requested and not self.pending:
            self._say(DIDNT_CATCH)
        logger.debug("turn took {:.2f}s, first speech {:.2f}s", time.perf_counter() - t0, first_audio or 0)
        await self.io.drain()

    def _give_up(self) -> None:
        """The brain is unreachable: end politely and make sure the caller isn't lost."""
        self._say(SYSTEM_DOWN)
        if self.ctx.phone and self.ctx.customer_name:
            self.toolbox.execute(
                "request_human_callback",
                {"name": self.ctx.customer_name, "phone": self.ctx.phone, "reason": "system error during call"},
            )
        self.ctx.request_end("llm failure")
