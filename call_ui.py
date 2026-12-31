"""Local test phone: a web page with a Call button that talks to Sara on this computer.

    python call_ui.py            # then open http://localhost:8080

* Voice mode: you speak into the laptop microphone, Sara answers through the speakers
  (same engine as `python main.py`: Whisper speech-to-text, Piper voice).
* Type mode: type what the caller says, Sara's replies appear on screen.
* The page shows the transcript, cart, customer details and order numbers live. When Sara transfers the call,
  two buttons let you play the owner (answered / no answer), so escalations can be tested too.

Everything is saved exactly as in a real call: data/orders.xlsx, logs/call_*.json, printed emails.
One call at a time; nothing here is reachable from outside this computer (binds to 127.0.0.1).
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel

from app.call_session import CallEnded, CallSession, VoiceIO, VoiceModels
from app.config import get_settings
from app.knowledge_base import KnowledgeBase
from app.notifier import EmailNotifier
from app.order_store import OrderStore
from app.rag import open_index
from app.ui import ConsoleUI

PAGE = Path(__file__).resolve().parent / "ui" / "index.html"


# ============================================================================ events from the call
class WebUI(ConsoleUI):
    """Prints to the terminal as usual and also records what happens for the web page."""

    def __init__(self, mgr: "CallManager", currency: str) -> None:
        super().__init__(currency)
        self.mgr = mgr

    def agent(self, text: str) -> None:
        super().agent(text)
        self.mgr.event("agent", text)
        self.mgr.set_status("speaking")

    def customer(self, text: str) -> None:
        super().customer(text)
        self.mgr.event("caller", text)
        self.mgr.set_status("thinking")

    def listening(self) -> None:
        self.mgr.set_status("listening")

    def info(self, msg: str) -> None:
        super().info(msg)
        self.mgr.event("info", msg)

    def warn(self, msg: str) -> None:
        super().warn(msg)
        self.mgr.event("warn", msg)

    def error(self, msg: str) -> None:
        super().error(msg)
        self.mgr.event("error", msg)

    def tool(self, name: str) -> None:
        super().tool(name)
        self.mgr.event("tool", name)

    def status(self, ctx) -> None:
        pass  # the page reads the live call state itself


class _WebTransfer:
    """Transfer for local tests: the page asks you whether the owner answered."""

    mgr: "CallManager"

    async def transfer(self, number: str, briefing: str, timeout: int) -> bool:
        self.mgr.ask_transfer(number, briefing, timeout)
        try:
            while True:
                if self.mgr.stop.is_set():
                    return False
                try:
                    return self.mgr.transfer_answers.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.2)
        finally:
            self.mgr.transfer = None


class WebVoiceIO(_WebTransfer, VoiceIO):
    def __init__(self, settings, ui, models, mgr) -> None:
        super().__init__(settings, ui, models)
        self.mgr = mgr


class WebTextIO(_WebTransfer):
    """Type mode: the caller's lines come from the page."""

    interrupted = False
    TYPE_TIMEOUT = 300  # waiting for you to type is not "silence"

    def __init__(self, ui: WebUI, mgr: "CallManager") -> None:
        self.ui = ui
        self.mgr = mgr

    def say(self, sentence: str) -> None:
        if sentence.strip():
            self.ui.agent(sentence)

    async def drain(self) -> None:
        self.mgr.set_status("listening")

    async def close(self) -> None:
        return None

    async def listen(self, timeout: float) -> str | None:
        self.mgr.set_status("listening")
        end = time.monotonic() + self.TYPE_TIMEOUT
        while time.monotonic() < end:
            if self.mgr.stop.is_set():
                raise CallEnded()
            try:
                text = self.mgr.inbox.get_nowait().strip()
            except queue.Empty:
                await asyncio.sleep(0.15)
                continue
            if text:
                self.ui.customer(text)
            return text or None
        return None


# ============================================================================ the call
class CallManager:
    def __init__(self) -> None:
        self.s = get_settings()
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.state = "starting"  # starting | ready | calling | listening | thinking | speaking | ended | error
        self.problem = ""
        self.voice_state = "loading"  # loading | ready | unavailable
        self.voice_problem = ""
        self.models: VoiceModels | None = None
        self.session: CallSession | None = None
        self.io = None
        self.mode = ""
        self.call_no = 0
        self.summary: dict = {}
        self.transfer: dict | None = None
        self.inbox: queue.Queue[str] = queue.Queue()
        self.transfer_answers: queue.Queue[bool] = queue.Queue()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    # ------------------------------------------------------------------ setup
    def boot(self) -> None:
        """Load catalogue, order store, knowledge base; check the AI key; load voice models in the background."""
        from main import preflight, setup_logging

        setup_logging(self.s.logs_dir, False)
        if not self.s.products_path.exists():
            from scripts.make_sample_products import write_products

            write_products(self.s.products_path)
        self.kb = KnowledgeBase(self.s.products_path)
        self.store = OrderStore(self.s.orders_path, self.s.pending_orders_path, self.s.timezone)
        self.notifier = EmailNotifier(self.s, self.store)
        self.kb_index = open_index(self.s)
        if self.kb_index is not None and len(self.kb_index) == 0:
            self.kb_index = None
        checker = _Collector(self.s.currency)
        if preflight(self.s, checker):
            self.state = "ready"
        else:
            self.state = "error"
            self.problem = checker.last or "The AI service is not available."
        threading.Thread(target=self._load_voice, daemon=True).start()

    def _load_voice(self) -> None:
        try:
            self.models = VoiceModels.load(self.s, self.kb.product_names())
            self.voice_state = "ready"
        except Exception as e:
            logger.exception("Voice models failed to load")
            self.voice_state = "unavailable"
            self.voice_problem = f"{type(e).__name__}: {e}"

    # ------------------------------------------------------------------ helpers for the call thread
    def event(self, kind: str, text: str) -> None:
        with self.lock:
            self.events.append({"id": len(self.events), "kind": kind, "text": text, "t": time.strftime("%H:%M:%S")})

    def set_status(self, state: str) -> None:
        if self.state not in ("ended", "error", "ready"):
            self.state = state

    def ask_transfer(self, number: str, briefing: str, timeout: int) -> None:
        while not self.transfer_answers.empty():
            self.transfer_answers.get_nowait()
        self.transfer = {"number": number, "briefing": briefing, "timeout": timeout}
        self.event("transfer", f"Transferring to {number}. Owner hears: {briefing}")

    # ------------------------------------------------------------------ actions from the page
    def start(self, mode: str) -> None:
        if self.thread and self.thread.is_alive():
            raise HTTPException(409, "A call is already in progress.")
        if self.state == "error":
            raise HTTPException(400, self.problem)
        if mode == "voice" and self.voice_state != "ready":
            raise HTTPException(400, "Voice is still loading." if self.voice_state == "loading"
                                else f"Voice unavailable: {self.voice_problem}. Use Type mode.")
        self.stop.clear()
        while not self.inbox.empty():
            self.inbox.get_nowait()
        with self.lock:
            self.events = []
        self.summary = {}
        self.transfer = None
        self.mode = mode
        self.call_no += 1
        self.state = "calling"
        self.thread = threading.Thread(target=self._run_call, args=(mode,), daemon=True)
        self.thread.start()

    def _run_call(self, mode: str) -> None:
        ui = WebUI(self, self.s.currency)
        try:
            if mode == "voice":
                self.io = WebVoiceIO(self.s, ui, self.models, self)
            else:
                self.io = WebTextIO(ui, self)
            self.session = CallSession(self.s, self.kb, self.store, self.io, ui, notifier=self.notifier,
                                       kb_index=self.kb_index, caller_number="")
            ctx = asyncio.run(self._call(self.session))
            self.notifier.flush(15)
            self.summary = {
                "end_reason": ctx.end_reason,
                "orders": list(ctx.order_ids),
                "cancelled": list(ctx.cancelled_orders),
                "escalations": list(ctx.escalations),
                "transcript": str(self.session.transcript_path),
            }
        except Exception as e:
            logger.exception("Call failed")
            self.event("error", f"The call stopped: {type(e).__name__}: {e}")
        finally:
            self.state = "ended" if self.state != "error" else "error"
            self.transfer = None
            self._between_calls()

    async def _call(self, session: CallSession):
        try:
            return await session.run()
        finally:
            if hasattr(self.io, "close"):
                await self.io.close()

    def _between_calls(self) -> None:
        try:
            if self.kb.has_unsaved_changes:
                self.kb.save()
            self.store.flush_pending()
        except Exception as e:
            self.event("warn", f"Housekeeping: {e}")

    def hang_up(self) -> None:
        self.stop.set()
        if isinstance(self.io, VoiceIO):
            self.io.hang_up()

    def say(self, text: str) -> None:
        if not (self.thread and self.thread.is_alive()) or self.mode != "text":
            raise HTTPException(400, "No typed call in progress.")
        self.inbox.put(text)

    def answer_transfer(self, answered: bool) -> None:
        if self.transfer is None:
            raise HTTPException(400, "No transfer is ringing.")
        self.transfer_answers.put(answered)
        self.event("info", "Owner answered." if answered else "Owner did not answer.")

    # ------------------------------------------------------------------ what the page shows
    def snapshot(self, since: int) -> dict:
        with self.lock:
            events = self.events[since:]
        ctx = self.session.ctx if self.session else None
        cart = []
        if ctx is not None:
            try:
                cart = [{"name": l.name, "qty": l.quantity, "price": l.unit_price, "total": l.line_total,
                         "options": l.options} for l in list(ctx.cart.lines.values())]
            except Exception:
                cart = []
        live = bool(self.thread and self.thread.is_alive())
        return {
            "state": self.state,
            "problem": self.problem,
            "voice": self.voice_state,
            "voice_problem": self.voice_problem,
            "in_call": live,
            "mode": self.mode,
            "call_no": self.call_no,
            "events": events,
            "next": since + len(events),
            "store": self.s.store_name,
            "currency": self.s.currency,
            "llm": f"{self.s.llm_provider} / {self.s.openai_model if self.s.llm_provider == 'openai' else ''}".strip(" /"),
            "knowledge_chunks": len(self.kb_index) if getattr(self, "kb_index", None) else 0,
            "cart": cart,
            "cart_total": ctx.cart.total if ctx is not None else 0,
            "step": ctx.state.value if ctx is not None else "",
            "customer": {"name": ctx.customer_name, "phone": ctx.phone} if ctx is not None else {},
            "orders": list(ctx.order_ids) if ctx is not None else [],
            "escalations": list(ctx.escalations) if ctx is not None else [],
            "transfer": self.transfer,
            "summary": self.summary,
        }


class _Collector(ConsoleUI):
    """Keeps the last error preflight() reports so the page can show it."""

    last = ""

    def error(self, msg: str) -> None:
        super().error(msg)
        self.last = msg


# ============================================================================ web server
mgr = CallManager()


@asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=lambda: mgr.boot(), daemon=True).start()
    yield
    mgr.hang_up()


app = FastAPI(title="AI Caller - local test phone", docs_url=None, redoc_url=None, lifespan=lifespan)


class StartBody(BaseModel):
    mode: str = "voice"


class SayBody(BaseModel):
    text: str


class TransferBody(BaseModel):
    answered: bool


@app.get("/")
def page():
    return FileResponse(PAGE)


@app.get("/api/state")
def state(since: int = 0):
    if mgr.state == "starting":
        return {"state": "starting", "events": [], "next": since, "voice": "loading", "in_call": False}
    return mgr.snapshot(since)


@app.post("/api/call")
def call(body: StartBody):
    mgr.start("text" if body.mode == "text" else "voice")
    return {"ok": True}


@app.post("/api/hangup")
def hangup():
    mgr.hang_up()
    return {"ok": True}


@app.post("/api/say")
def say(body: SayBody):
    mgr.say(body.text[:500])
    return {"ok": True}


@app.post("/api/transfer")
def transfer(body: TransferBody):
    mgr.answer_transfer(body.answered)
    return {"ok": True}


if __name__ == "__main__":
    import webbrowser

    import uvicorn

    port = 8080
    print(f"\n  Test phone: http://localhost:{port}\n")
    threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
