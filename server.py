"""Phone server: Twilio webhooks -> the same order agent used by `main.py`.

    uvicorn server:app --host 0.0.0.0 --port 8000      # locally (or: python server.py)
    AWS Lambda: lambda_handler.handler (same app behind a Lambda Function URL)

Twilio number -> Voice webhook: POST {base}/twilio/voice, status callback: POST {base}/twilio/status.

Stateless: each webhook loads the call's saved state (CallSession snapshot) from the call store, runs one
step, saves it and answers with TwiML. Locally the call store is in memory; on AWS it is DynamoDB and the
Excel files live in S3, so any Lambda instance can serve any webhook. Every call has its own cart, state and
transcript keyed by Twilio's CallSid, so several callers can order at the same time.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from loguru import logger
from twilio.twiml.voice_response import VoiceResponse

from app.call_session import Action, CallSession
from app.cloud import make_call_store, make_sync
from app.config import get_settings
from app.knowledge_base import KnowledgeBase
from app.notifier import EmailNotifier
from app.order_store import OrderStore
from app.rag import KnowledgeIndex, open_index
from app.twilio_io import TwilioIO
from app.ui import ConsoleUI

BUSY_MESSAGE = (
    "Sorry, all our lines are busy right now. We've noted your number and someone will call you back "
    "shortly. Goodbye!"
)
INDEX_REFRESH_SEC = 60


class Phone:
    """Shared, long-lived objects (catalogue, order store, knowledge index, call store)."""

    def __init__(self, settings=None) -> None:
        self.s = settings or get_settings()
        self.ui = ConsoleUI(self.s.currency)
        self.sync = make_sync(self.s)
        self.s.data_dir.mkdir(parents=True, exist_ok=True)
        self.s.logs_dir.mkdir(parents=True, exist_ok=True)
        self.sync.pull(self.s.products_path)
        if not self.s.products_path.exists():
            from scripts.make_sample_products import write_products

            write_products(self.s.products_path)
            try:
                self.sync.push(self.s.products_path)
            except Exception as e:
                logger.warning("Could not upload the sample products.xlsx: {}", e)
        self.kb = KnowledgeBase(self.s.products_path, sync=self.sync)
        self.store = OrderStore(self.s.orders_path, self.s.pending_orders_path, self.s.timezone, sync=self.sync)
        self.notifier = EmailNotifier(self.s, self.store)
        self._index_path = self.s.kb_index_dir / KnowledgeIndex.FILE
        self._pull_index()
        self.kb_index = open_index(self.s)
        self._index_checked = time.monotonic()
        self.calls = make_call_store(self.s)

    # ---------------------------------------------------------------- helpers
    def _pull_index(self) -> None:
        try:
            self.sync.pull(self._index_path)
        except Exception as e:
            logger.warning("Could not download the knowledge index: {}", e)

    def refresh(self) -> None:
        """Between webhooks: newest catalogue and (once a minute) knowledge index."""
        if not self.kb.has_unsaved_changes:
            self.kb.refresh()
        if self.sync.enabled and time.monotonic() - self._index_checked > INDEX_REFRESH_SEC:
            self._index_checked = time.monotonic()
            self._pull_index()
            if self.kb_index is not None:
                self.kb_index.reload_if_changed()
            else:
                self.kb_index = open_index(self.s)

    def finish_request(self) -> None:
        """Before answering Twilio: emails out, stock written, fallback rows moved into the workbook."""
        self.notifier.flush(10)
        if self.kb.has_unsaved_changes:
            try:
                self.kb.save()
            except Exception:
                logger.exception("Could not save stock")
        try:
            self.store.flush_pending()
        except Exception:
            logger.exception("Could not flush pending rows")

    def base_url(self, request: Request) -> str:
        return (self.s.public_base_url or str(request.base_url)).rstrip("/")

    def session(self, sid: str, caller: str) -> tuple[CallSession, TwilioIO]:
        io = TwilioIO(self.s, sid, self.kb.product_names())
        session = CallSession(
            self.s, self.kb, self.store, io, self.ui,
            notifier=self.notifier, kb_index=self.kb_index, call_id=sid, caller_number=caller, sync=self.sync,
        )
        return session, io

    async def load(self, sid: str) -> tuple[CallSession, TwilioIO, dict] | None:
        data = await self.calls.get(sid)
        if data is None:
            return None
        session, io = self.session(sid, data["ctx"].caller_number)
        session.restore(data)
        return session, io, data.get("server", {})

    async def save(self, session: CallSession, server: dict) -> None:
        data = session.snapshot()
        data["server"] = server
        info = {
            "started": session.log.started.isoformat(timespec="seconds"),
            "step": session.ctx.state.value,
            "cart": session.ctx.cart.summary(self.s.currency),
            "escalations": session.ctx.escalations,
        }
        await self.calls.put(session.ctx.call_id, data, active=not session.finalized,
                             caller=session.ctx.caller_number, info=info)

    async def start_recording(self, sid: str, base_url: str) -> None:
        """Record the whole call through the Twilio REST API (needs account SID + auth token)."""
        if not (self.s.record_calls and self.s.twilio_account_sid and self.s.twilio_auth_token):
            return
        from twilio.rest import Client

        try:
            client = Client(self.s.twilio_account_sid, self.s.twilio_auth_token)
            await asyncio.to_thread(
                client.calls(sid).recordings.create,
                recording_status_callback=f"{base_url}/twilio/recording",
                recording_status_callback_method="POST",
                recording_channels="dual",
            )
        except Exception as e:
            logger.warning("Could not start recording for {}: {}", sid, e)


_phone: Phone | None = None


def get_phone() -> Phone:
    """Created on first use (Lambda has no startup event; a cold start builds it once per instance)."""
    global _phone
    if _phone is None:
        t0 = time.monotonic()
        _phone = Phone()
        logger.info("Phone server ready in {:.1f}s: {} products, knowledge chunks: {}", time.monotonic() - t0,
                    len(_phone.kb), len(_phone.kb_index) if _phone.kb_index else "unavailable")
    return _phone


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_phone()
    yield
    if _phone is not None:
        _phone.notifier.close()


app = FastAPI(
    title="AI Caller - phone order agent",
    version="2.0.0",
    description="Twilio voice webhooks for the AI order-taking agent, plus health and live-call endpoints. "
    "Orders and call records are stored in orders.xlsx (on AWS: in the S3 data bucket).",
    lifespan=lifespan,
)


def twiml(xml: str) -> Response:
    return Response(content=xml, media_type="application/xml")


def hangup_twiml() -> Response:
    r = VoiceResponse()
    r.hangup()
    return twiml(str(r))


async def twilio_form(request: Request) -> dict:
    """Parse the webhook form and check Twilio's signature (when TWILIO_AUTH_TOKEN is set)."""
    form = dict(await request.form())
    phone = get_phone()
    s = phone.s
    if s.twilio_auth_token:
        from twilio.request_validator import RequestValidator

        url = phone.base_url(request) + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        sig = request.headers.get("X-Twilio-Signature", "")
        if not RequestValidator(s.twilio_auth_token).validate(url, form, sig):
            logger.warning("Rejected webhook with a bad Twilio signature: {}", url)
            raise HTTPException(status_code=403, detail="invalid Twilio signature")
    return form


def _confidence(form: dict) -> float | None:
    try:
        conf = form.get("Confidence")
        return float(conf) if conf not in (None, "") else None
    except ValueError:
        return None


async def _respond(phone: Phone, session: CallSession, io: TwilioIO, action: Action, server: dict, base: str) -> Response:
    xml = io.twiml(action, base)
    server["last_twiml"] = xml
    server["last_seen"] = time.time()
    await asyncio.to_thread(phone.finish_request)
    await phone.save(session, server)
    return twiml(xml)


# ==================================================================== Twilio webhooks
@app.post("/twilio/voice", tags=["twilio"], summary="Incoming call (Voice webhook)")
async def voice(request: Request, form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid, caller = form.get("CallSid", ""), form.get("From", "")
    base = phone.base_url(request)
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded is not None:  # Twilio retried the webhook: same answer again
            return twiml(loaded[2].get("last_twiml") or str(VoiceResponse()))
        if len(await phone.calls.active()) >= phone.s.max_concurrent_calls:
            logger.warning("Over capacity: offering callback to {}", caller)
            await asyncio.to_thread(phone.store.save_callback, "unknown", caller or "unknown", "all lines busy", sid, "")
            phone.notifier.capacity_callback(caller, sid)
            phone.notifier.flush(10)
            r = VoiceResponse()
            r.say(BUSY_MESSAGE, voice=phone.s.twilio_voice, language=phone.s.twilio_language)
            r.hangup()
            return twiml(str(r))
        await asyncio.to_thread(phone.refresh)
        session, io = phone.session(sid, caller)
        action = await session.start()
        return await _respond(phone, session, io, action, {"recording": False}, base)


@app.post("/twilio/gather", tags=["twilio"], summary="Caller's speech from <Gather>")
async def gather(request: Request, form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid = form.get("CallSid", "")
    base = phone.base_url(request)
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded is None or loaded[0].finalized:
            return hangup_twiml()
        session, io, server = loaded
        await asyncio.to_thread(phone.refresh)
        text = (form.get("SpeechResult") or "").strip()
        jobs = [session.step(text or None, _confidence(form))]
        if not server.get("recording"):  # the call is surely in progress now
            server["recording"] = True
            jobs.append(phone.start_recording(sid, base))
        action = (await asyncio.gather(*jobs))[0]
        return await _respond(phone, session, io, action, server, base)


@app.post("/twilio/whisper", tags=["twilio"], summary="Owner answered the transfer: play the briefing")
async def whisper(request: Request, form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid = request.query_params.get("sid", "")
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded is None:
            return twiml(str(VoiceResponse()))
        session, io, server = loaded
        briefing = session.briefing
        await session.transfer_result(True)  # ends the AI part of the call; the owner takes over
        server["owner_answered"] = True
        await asyncio.to_thread(phone.finish_request)
        await phone.save(session, server)
        return twiml(io.whisper_twiml(briefing))


@app.post("/twilio/dial-status", tags=["twilio"], summary="Transfer finished or was not answered")
async def dial_status(request: Request, form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid = form.get("CallSid", "")
    base = phone.base_url(request)
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded is None or loaded[0].finalized or loaded[2].get("owner_answered"):
            return hangup_twiml()  # the owner talked to the caller and the bridged call is over
        session, io, server = loaded
        status = form.get("DialCallStatus", "")
        action = await session.transfer_result(status in ("completed", "answered"))
        return await _respond(phone, session, io, action, server, base)


@app.post("/twilio/status", tags=["twilio"], summary="Call status callback (hang-up)")
async def call_status(form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid, status = form.get("CallSid", ""), form.get("CallStatus", "")
    if status not in ("completed", "busy", "failed", "no-answer", "canceled"):
        return {"ok": True}
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded and not loaded[0].finalized:
            session, _io, server = loaded
            await session.hangup()
            await asyncio.to_thread(phone.finish_request)
            await phone.save(session, server)
    return {"ok": True}


@app.post("/twilio/recording", tags=["twilio"], summary="Recording is ready")
async def recording(form: dict = Depends(twilio_form)):
    phone = get_phone()
    sid, url = form.get("CallSid", ""), form.get("RecordingUrl", "")
    if form.get("RecordingStatus", "completed") != "completed" or not url:
        return {"ok": True}
    url = url + ".mp3"
    async with phone.calls.locked(sid):
        loaded = await phone.load(sid)
        if loaded:
            session, _io, server = loaded
            session.recording_url = url
            await phone.save(session, server)
    await asyncio.to_thread(phone.store.update, "calls", {"call_id": sid}, {"recording_url": url})
    return {"ok": True}


# ==================================================================== info
@app.get("/", include_in_schema=False)
async def root():
    from fastapi.responses import RedirectResponse

    return RedirectResponse("/docs")


@app.get("/health", tags=["info"], summary="Health check")
async def health():
    phone = get_phone()
    return {
        "ok": True,
        "products": len(phone.kb),
        "knowledge_chunks": len(phone.kb_index) if phone.kb_index else 0,
        "active_calls": len(await phone.calls.active()),
        "max_calls": phone.s.max_concurrent_calls,
        "email_configured": phone.notifier.configured,
        "storage": "s3" if phone.sync.enabled else "local",
    }


@app.get("/calls/active", tags=["info"], summary="Live calls (callers' numbers: needs X-Admin-Token on AWS)")
async def active_calls(request: Request):
    import hmac

    phone = get_phone()
    token = phone.s.admin_token
    if token:
        if not hmac.compare_digest(request.headers.get("X-Admin-Token", ""), token):
            raise HTTPException(status_code=401, detail="admin token required")
    elif phone.sync.enabled:  # public URL and no token configured: don't expose callers' numbers
        raise HTTPException(status_code=404)
    return await phone.calls.active()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="0.0.0.0", port=get_settings().server_port)
