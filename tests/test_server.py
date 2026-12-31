"""Integration + load + failure tests through the Twilio webhooks (scripted LLM, fake SMTP, no network).

call -> Excel (orders/calls/escalations) -> owner email, with several calls at once.
"""

import asyncio
import re

import httpx
import pytest

import app.call_session as call_session_mod
import server
from tests.fakes import DELIVERY, FakeSender, Scripted, order_script, test_settings

SCRIPTS: dict[str, list] = {}


@pytest.fixture
def phone(tmp_path, products_path, monkeypatch):
    s = test_settings(tmp_path, max_concurrent_calls=5)
    assert s.products_path == products_path  # the fixture already wrote the catalogue here
    # The fake brain plays the script registered for the caller's number.
    # Every webhook builds a new session, so the script list is shared (each turn is used once per call).
    def make(settings, system, toolbox):
        brain = Scripted(toolbox, [])
        brain.turns = SCRIPTS.setdefault(toolbox.ctx.caller_number, [])
        return brain

    monkeypatch.setattr(call_session_mod, "make_provider", make)
    p = server.Phone(s)
    p.notifier.sender = FakeSender()
    p.notifier._backoff = [0]
    monkeypatch.setattr(server, "_phone", p)
    yield p


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test")


async def post(c, path, **form):
    r = await c.post(path, data=form)
    assert r.status_code == 200, r.text
    return r.text


def says(xml: str) -> str:
    return " ".join(re.findall(r"<Say[^>]*>(.*?)</Say>", xml))


async def converse(c, sid, caller, lines):
    xml = await post(c, "/twilio/voice", CallSid=sid, From=caller)
    out = [xml]
    for line in lines:
        xml = await post(c, "/twilio/gather", CallSid=sid, SpeechResult=line, Confidence="0.92")
        out.append(xml)
        if "<Hangup" in xml or "<Dial" in xml:
            break
    return out


async def wait_done(phone, timeout=5):
    phone.notifier.flush(timeout)


def test_full_call_order_saved_emailed_and_logged(phone):
    SCRIPTS["+923001234567"] = order_script("P085", 2, "Ali Khan", "03001234567", DELIVERY)

    async def go():
        async with client() as c:
            out = await converse(c, "CA-int-1", "+923001234567", ["two usb c cables", "yes", "no thanks bye"])
            await wait_done(phone)
            return out

    out = asyncio.run(go())
    assert "automated AI assistant" in says(out[0]) and "recorded" in says(out[0])  # VC-1 / B2
    assert "<Gather" in out[0] and 'input="speech"' in out[0]
    assert any("Shall I confirm" in says(x) for x in out)
    assert any("order number is zero zero zero one" in says(x) for x in out)
    assert "<Hangup" in out[-1]
    orders = phone.store.read("orders")
    assert len(orders) == 1 and orders[0]["call_id"] == "CA-int-1" and orders[0]["idempotency_key"] == "CA-int-1"
    assert orders[0]["order_total"] == 2 * 799 + 200
    call = phone.store.read("calls")[0]
    assert call["call_id"] == "CA-int-1" and call["outcome"] == "order placed" and call["avg_speech_confidence"] == 0.92
    assert call["transcript_path"].endswith(".json")
    sent = phone.notifier.sender.sent
    assert any("New order ORD-" in m["Subject"] for m in sent)
    log = [r for r in phone.store.read("email_log") if r["type"] == "order"][0]
    assert log["status"] == "sent" and log["seconds_to_send"] <= 30


def test_five_simultaneous_calls_no_cross_talk_and_sixth_gets_callback(phone):
    in_stock = ["P001", "P002", "P003", "P005", "P008"]
    callers = {f"+92300000000{i}": (in_stock[i - 1], i, f"Caller {chr(65 + i)}", f"0300000000{i}") for i in range(1, 6)}
    for number, (pid, qty, name, ph) in callers.items():
        SCRIPTS[number] = order_script(pid, 1, name, ph, DELIVERY)

    async def go():
        async with client() as c:
            # All five connect first, so they're truly simultaneous.
            for i, number in enumerate(callers, start=1):
                await post(c, "/twilio/voice", CallSid=f"CA-load-{i}", From=number)
            busy = await post(c, "/twilio/voice", CallSid="CA-load-6", From="+923009999999")
            assert len(await phone.calls.active()) == 5

            async def talk(i, number):
                for line in ["I'd like one", "yes", "bye"]:
                    await post(c, "/twilio/gather", CallSid=f"CA-load-{i}", SpeechResult=line, Confidence="0.9")

            await asyncio.gather(*(talk(i, n) for i, n in enumerate(callers, start=1)))
            await wait_done(phone)
            return busy

    busy = asyncio.run(go())
    assert "lines are busy" in says(busy) and "<Hangup" in busy  # over capacity: callback, not dropped
    orders = phone.store.read("orders")
    assert len(orders) == 5 and len({o["order_id"] for o in orders}) == 5
    for o in orders:  # every order has exactly its own caller's item and name
        pid, _, name, ph = callers["+92" + o["phone"][1:]]
        assert o["product_id"] == pid and o["customer_name"] == name and o["call_id"].startswith("CA-load-")
    assert any(cb["reason"] == "all lines busy" for cb in phone.store.read("callbacks"))


def test_transfer_not_answered_becomes_callback(phone):
    SCRIPTS["+923007777777"] = [
        [("tool", "request_human_callback", {"name": "Zara Khan", "phone": "03007777777", "reason": "complaint"}),
         ("say", "Thanks, the owner will call you. Goodbye! "), ("tool", "end_call", {"reason": "cb"})],
    ]

    async def go():
        async with client() as c:
            await post(c, "/twilio/voice", CallSid="CA-esc-1", From="+923007777777")
            xml = await post(c, "/twilio/gather", CallSid="CA-esc-1", SpeechResult="let me talk to the manager", Confidence="0.9")
            assert "<Dial" in xml and "+923000000001" in xml and 'timeout="20"' in xml and "/twilio/whisper" in xml
            xml = await post(c, "/twilio/dial-status", CallSid="CA-esc-1", DialCallStatus="no-answer")
            assert "nobody is free" in says(xml) and "<Gather" in xml
            xml = await post(c, "/twilio/gather", CallSid="CA-esc-1", SpeechResult="Zara Khan, it's about a complaint", Confidence="0.9")
            assert "<Hangup" in xml
            await wait_done(phone)

    asyncio.run(go())
    esc = phone.store.read("escalations")[0]
    assert esc["reason_code"] == "E3" and esc["status"] == "Callback Required" and esc["answered_by_owner"] == "no"
    assert phone.store.read("callbacks")[0]["name"] == "Zara Khan"
    subjects = [m["Subject"] for m in phone.notifier.sender.sent]
    assert any("Escalation E3" in x for x in subjects) and any("Callback required" in x for x in subjects)


def test_transfer_answered_plays_briefing_then_hangs_up(phone):
    async def go():
        async with client() as c:
            await post(c, "/twilio/voice", CallSid="CA-esc-2", From="+923008888888")
            await post(c, "/twilio/gather", CallSid="CA-esc-2", SpeechResult="I want a refund, the phone is faulty", Confidence="0.9")
            xml = await post(c, "/twilio/whisper?sid=CA-esc-2", CallSid="CA-child")
            assert "Out of scope" in says(xml)  # ES-2 briefing for the owner
            xml = await post(c, "/twilio/dial-status", CallSid="CA-esc-2", DialCallStatus="completed")
            assert "<Hangup" in xml
            await wait_done(phone)

    asyncio.run(go())
    esc = phone.store.read("escalations")[0]
    assert esc["reason_code"] == "E4" and esc["answered_by_owner"] == "yes" and esc["status"] == "Transferred"


def test_stt_outage_silence_escalates_and_hangup_is_handled(phone):
    async def go():
        async with client() as c:
            await post(c, "/twilio/voice", CallSid="CA-stt", From="+923006666666")
            # STT returns nothing twice (outage / dead line) -> E9 escalation -> transfer attempt
            xml = await post(c, "/twilio/gather", CallSid="CA-stt")
            assert "still there" in says(xml)
            xml = await post(c, "/twilio/gather", CallSid="CA-stt")
            assert "<Dial" in xml
            await post(c, "/twilio/status", CallSid="CA-stt", CallStatus="completed")  # caller hangs up
            await wait_done(phone)

    asyncio.run(go())
    call = phone.store.read("calls")[0]
    assert call["escalation_code"] == "E9" and call["outcome"] == "callback required"
    assert phone.store.read("callbacks")[0]["phone"] == "+923006666666"


def test_llm_outage_escalates_e10(phone):
    SCRIPTS["+923005555555"] = [RuntimeError("LLM down"), RuntimeError("LLM down")]

    async def go():
        async with client() as c:
            await post(c, "/twilio/voice", CallSid="CA-llm", From="+923005555555")
            xml = await post(c, "/twilio/gather", CallSid="CA-llm", SpeechResult="I want a phone", Confidence="0.9")
            assert "system is having trouble" in says(xml) and "<Dial" in xml
            await post(c, "/twilio/dial-status", CallSid="CA-llm", DialCallStatus="busy")
            await wait_done(phone)

    asyncio.run(go())
    assert phone.store.read("escalations")[0]["reason_code"] == "E10"


def test_excel_locked_order_goes_to_csv_and_is_not_lost(phone):
    SCRIPTS["+923004444444"] = order_script("P001", 1, "Hina Ali", "03004444444", DELIVERY)
    (phone.store.orders_path.parent / f"~${phone.store.orders_path.name}").write_text("x")  # "open in Excel"

    async def go():
        async with client() as c:
            await converse(c, "CA-lock", "+923004444444", ["a galaxy a15", "yes", "bye"])
            await wait_done(phone)

    asyncio.run(go())
    assert phone.store.pending_csv_path.exists()
    (phone.store.orders_path.parent / f"~${phone.store.orders_path.name}").unlink()
    phone.store.flush_pending()
    assert phone.store.read("orders")[0]["customer_name"] == "Hina Ali"


def test_health_and_signature_check(phone):
    async def go():
        async with client() as c:
            h = (await c.get("/health")).json()
            assert h["ok"] and h["products"] > 25
            phone.s = phone.s.model_copy(update={"twilio_auth_token": "secret", "public_base_url": "https://x.test"})
            r = await c.post("/twilio/voice", data={"CallSid": "CA-forged", "From": "+1"})
            assert r.status_code == 403

    asyncio.run(go())
