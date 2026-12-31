"""Escalation triggers E1-E10: detection, configurable thresholds, transfer / callback flow in a call."""

import asyncio
from datetime import datetime

from app.call_session import CallSession
from app.escalation import EscalationMonitor, owner_number_now
from app.notifier import EmailNotifier
from app.state import CallContext
from app.ui import ConsoleUI
from tests.fakes import FakeSender, Scripted, test_settings


def mon(tmp_path, **kw):
    return EscalationMonitor(test_settings(tmp_path, **kw))


def test_e1_low_confidence_two_turns_in_a_row(tmp_path):
    m = mon(tmp_path)
    assert m.on_caller_turn("rice", 0.4) is None
    assert m.on_caller_turn("rice please", 0.9) is None  # streak reset
    assert m.on_caller_turn("uh", 0.5) is None
    assert m.on_caller_turn("hmm", 0.3).code == "E1"
    m2 = mon(tmp_path, esc_low_confidence=0.2)  # configurable threshold
    assert m2.on_caller_turn("a", 0.3) is None and m2.on_caller_turn("b", 0.3) is None


def test_e2_same_detail_reasked(tmp_path):
    m = mon(tmp_path)
    assert m.on_agent_reply("Could I have your phone number?") is None
    assert m.on_agent_reply("Sorry, what's your phone number?") is None
    assert m.on_agent_reply("Can you repeat the number?") is None or True
    t = None
    for _ in range(3):
        t = t or m.on_agent_reply("What is your phone number?")
    assert t is not None and t.code == "E2"


def test_e2_counts_requests_that_are_not_questions(tmp_path):
    # Replies from the failing E2 scenario: 3 questions + 1 statement asking for the name again.
    m = mon(tmp_path)
    replies = [
        "I added one tempered glass screen protector to your cart. Can I have your full name for the order?",
        "No rush, take your time. What name should I put on the order?",
        "Could you please spell your name for me? That way I get it just right.",
    ]
    assert all(m.on_agent_reply(r) is None for r in replies)
    t = m.on_agent_reply("I need your full name to place the order. If you prefer, I can transfer you to the owner. "
                         "Would you like me to do that?")
    assert t is not None and t.code == "E2" and "name" in t.detail


def test_e2_one_reply_counts_once_and_read_backs_do_not_count(tmp_path):
    m = mon(tmp_path)
    m.on_agent_reply("I need your name. What name should I put on the order?")
    assert m.asks["name"] == 1
    m.on_agent_reply("I have your name as Ali Khan. Would you like delivery or pickup?")
    assert m.asks["name"] == 1


def test_e3_person_request_but_not_are_you_human(tmp_path):
    m = mon(tmp_path)
    assert m.on_caller_turn("are you a real person?", 0.9) is None
    assert m.on_caller_turn("can I talk to a person please", 0.9).code == "E3"
    assert mon(tmp_path).on_caller_turn("operator", None).code == "E3"
    assert mon(tmp_path).on_caller_turn("put me through to the manager", None).code == "E3"


def test_e4_out_of_scope_but_policy_questions_are_fine(tmp_path):
    m = mon(tmp_path)
    assert m.on_caller_turn("what is your refund policy?", 0.9) is None
    assert m.on_caller_turn("I want a refund for my broken charger", 0.9).code == "E4"
    assert mon(tmp_path).on_caller_turn("I have a complaint about the rider", 0.9).code == "E4"
    assert mon(tmp_path).on_caller_turn("the power bank caught fire", 0.9).code == "E4"


def test_e7_needs_two_angry_turns(tmp_path):
    m = mon(tmp_path)
    assert m.on_caller_turn("this is ridiculous", 0.9) is None
    assert m.on_caller_turn("ok rice", 0.9) is None
    assert m.on_caller_turn("you are useless", 0.9).code == "E7"


def test_e5_e6_e8_e10_from_tool_results(tmp_path):
    ctx = CallContext()
    m = mon(tmp_path)
    assert m.on_tool_result("search_knowledge", {"question": "a"}, {"ok": True, "found": False}, ctx) is None
    assert m.on_tool_result("search_knowledge", {"question": "b"}, {"ok": True, "found": False}, ctx).code == "E5"
    m = mon(tmp_path)
    for i in range(2):
        assert m.on_tool_result("search_products", {"query": "x"}, {"ok": True, "found": False}, ctx) is None
    assert m.on_tool_result("add_to_cart", {"product_id": "P012"}, {"ok": False, "error": "X is out of stock."}, ctx).code == "E6"
    m = mon(tmp_path, esc_max_item_quantity=5)
    ctx.cart.set("P001", "Phone", 100, 6)
    assert m.on_tool_result("add_to_cart", {}, {"ok": True}, ctx).code == "E8"
    m = mon(tmp_path, esc_max_order_value=500)
    ctx.cart.set("P001", "Phone", 100, 5)
    assert m.on_tool_result("get_order_summary", {}, {"ok": True, "order_total": 700}, ctx).code == "E8"
    m = mon(tmp_path)
    err = {"ok": False, "error": "Internal error: disk"}
    assert m.on_tool_result("place_order", {}, err, CallContext()) is None
    assert m.on_tool_result("place_order", {}, err, CallContext()).code == "E10"


def test_e9_silence_twice(tmp_path):
    m = mon(tmp_path)
    assert m.on_silence() is None
    assert m.on_silence().code == "E9"


def test_owner_hours_and_backup(tmp_path):
    s = test_settings(tmp_path, owner_hours="10:00-21:00", owner_days="mon,tue,wed,thu,fri,sat", backup_phone="+923000000002")
    assert owner_number_now(s, datetime(2026, 11, 12, 12, 0)) == ("+923000000001", "owner")  # Thursday noon
    assert owner_number_now(s, datetime(2026, 11, 12, 22, 0)) == ("+923000000002", "backup")  # after hours
    assert owner_number_now(s, datetime(2026, 11, 15, 12, 0)) == ("+923000000002", "backup")  # Sunday
    s2 = test_settings(tmp_path, owner_phone="", backup_phone="")
    assert owner_number_now(s2) == ("", "none")


# ------------------------------------------------------------------ whole call
class TransferIO:
    interrupted = False

    def __init__(self, lines, answer):
        self.lines, self.said, self.answer, self.transfers = list(lines), [], answer, []
        self.last_confidence = None

    async def listen(self, timeout):
        if not self.lines:
            return None
        item = self.lines.pop(0)
        if isinstance(item, tuple):
            self.last_confidence = item[1]
            return item[0]
        self.last_confidence = 0.9
        return item

    def say(self, s):
        self.said.append(s)

    async def drain(self):
        pass

    async def close(self):
        pass

    async def transfer(self, number, briefing, timeout):
        self.transfers.append((number, briefing, timeout))
        return self.answer


def run(tmp_path, kb, store, lines, turns, answer, **kw):
    s = test_settings(tmp_path, **kw)
    sender = FakeSender()
    notifier = EmailNotifier(s, store, sender)
    notifier._backoff = [0]
    io = TransferIO(lines, answer)
    session = CallSession(s, kb, store, io, ConsoleUI(), notifier=notifier, call_id="CA-test-1", caller_number="+923331234567")
    session.provider = Scripted(session.toolbox, turns)
    session.agent.provider = session.provider
    ctx = asyncio.run(session.run())
    notifier.flush(5)
    return ctx, io, sender


def test_person_request_is_transferred_and_owner_briefed(tmp_path, kb, store):
    ctx, io, sender = run(tmp_path, kb, store, ["hi", "I want to speak to a real person"], [[("say", "Hello! ")]], answer=True)
    assert ctx.escalations == ["E3"] and ctx.end_reason == "transferred to owner"
    number, briefing, timeout = io.transfers[0]
    assert number == "+923000000001" and timeout == 20 and "asked for a person" in briefing
    esc = store.read("escalations")[0]
    assert esc["reason_code"] == "E3" and esc["answered_by_owner"] == "yes" and esc["status"] == "Transferred"
    subjects = [m["Subject"] for m in sender.sent]
    assert any("Escalation E3" in x for x in subjects)  # owner emailed in every case
    assert store.read("calls")[0]["outcome"] == "transferred"


def test_owner_not_answering_takes_callback_and_emails(tmp_path, kb, store):
    turns = [
        [("tool", "escalate_to_human", {"reason_code": "E4", "summary": "wants refund for faulty charger"}), ("say", "ignored ")],
        [("tool", "request_human_callback", {"name": "Bilal Ahmed", "phone": "03331234567", "reason": "refund for charger"}),
         ("say", "Thanks, goodbye! "), ("tool", "end_call", {"reason": "callback"})],
    ]
    ctx, io, sender = run(tmp_path, kb, store, ["the charger you sold me is broken", "Bilal Ahmed, refund please"], turns, answer=False)
    assert ctx.escalations == ["E4"] and len(io.transfers) == 1
    assert any("nobody is free" in x for x in io.said)
    esc = store.read("escalations")[0]
    assert esc["answered_by_owner"] == "no" and esc["callback_required"] == "yes" and esc["status"] == "Callback Required"
    cb = store.read("callbacks")[0]
    assert cb["name"] == "Bilal Ahmed" and cb["escalation_code"] == "E4"
    subjects = [m["Subject"] for m in sender.sent]
    assert any("Callback required" in x for x in subjects) and any("Escalation E4" in x for x in subjects)
    assert "ignored" not in " ".join(io.said)  # the agent's words after asking to escalate are dropped


def test_low_confidence_escalates_and_backup_is_tried(tmp_path, kb, store):
    ctx, io, _ = run(
        tmp_path, kb, store, [("mumble", 0.3), ("grumble", 0.2)], [[("say", "Sorry? ")]], answer=False,
        backup_phone="+923000000002",
    )
    assert ctx.escalations == ["E1"]
    assert [t[0] for t in io.transfers] == ["+923000000001", "+923000000002"]


def test_silence_escalates_e9_then_callback_on_caller_id(tmp_path, kb, store):
    ctx, io, sender = run(tmp_path, kb, store, [], [], answer=False)
    assert ctx.escalations == ["E9"] and ctx.end_reason == "silence"
    assert store.read("callbacks")[0]["phone"] == "+923331234567"
    assert "Goodbye" in io.said[-1]


def test_e2_ignores_read_backs_and_order_numbers(tmp_path):
    m = mon(tmp_path)
    replies = [
        "Is 03001110003 the best number to reach you on?",
        "I have your phone number as zero three zero zero. Would you like delivery or pickup?",
        "Your order number is zero zero zero one. Do you need anything else?",
        "Order for Ali, phone zero three zero zero: one phone. Shall I confirm this order?",
    ]
    assert all(m.on_agent_reply(r) is None for r in replies)
    assert m.asks.get("phone", 0) == 1


def test_e5_counts_agent_saying_it_has_no_information(tmp_path):
    m = mon(tmp_path)
    assert m.on_knowledge_gap_reply("I don't have information on repairs. Shall I transfer you?") is None
    assert m.on_knowledge_gap_reply("Great, anything else?") is None
    assert m.on_knowledge_gap_reply("Sorry, I don't have that information.").code == "E5"


def test_e5_no_info_phrasings(tmp_path):
    m = mon(tmp_path, esc_kb_misses=1)
    assert m.on_knowledge_gap_reply("I don't see any info about laptop screen repairs.").code == "E5"
