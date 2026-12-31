"""Whole-call behaviour with a scripted brain (no network or audio)."""

import asyncio

from openpyxl import load_workbook

from app.call_session import CallSession
from app.config import Settings
from app.ui import ConsoleUI


class FakeIO:
    interrupted = False

    def __init__(self, lines):
        self.lines = list(lines)
        self.said = []

    async def listen(self, timeout):
        return self.lines.pop(0) if self.lines else None

    def say(self, s):
        self.said.append(s)

    async def drain(self):
        pass

    async def close(self):
        pass


class Scripted:
    """Each turn: list of ('say', text) or ('tool', name, args), or an Exception to raise."""

    name = "scripted"

    def __init__(self, toolbox, turns):
        self.toolbox, self.turns, self.messages = toolbox, list(turns), []

    def seed(self, greeting):
        pass

    async def respond(self, user_text, context, on_text, on_start, on_done):
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        for step in turn:
            if step[0] == "say":
                on_text(step[1])
            else:
                on_start(step[1], False)
                on_done(step[1], self.toolbox.execute(step[1], step[2]))
        return ""


def run_call(tmp_path, kb, store, lines, turns):
    s = Settings(_env_file=None, data_dir=tmp_path, logs_dir=tmp_path / "logs", filler_after_sec=5, llm_provider="ollama")
    io = FakeIO(lines)
    session = CallSession(s, kb, store, io, ConsoleUI())
    session.provider = Scripted(session.toolbox, turns)
    session.agent.provider = session.provider
    ctx = asyncio.run(session.run())
    return ctx, io


ORDER = {"customer_name": "Ali Khan", "phone": "03001234567", "items": [{"product_id": "P001", "quantity": 1}]}
SETUP = [
    ("tool", "add_to_cart", {"product_id": "P001", "quantity": 1}),
    ("tool", "set_customer_details", {"customer_name": "Ali Khan", "phone": "03001234567"}),
    ("tool", "set_delivery_details", {"fulfilment": "pickup", "address_or_pickup_time": "today at 5pm", "payment_method": "cash on delivery", "notes": ""}),
    ("tool", "get_order_summary", {}),
    ("say", "Shall I confirm this order?"),
]


def test_real_order_number_is_announced_by_the_app(tmp_path, kb, store):
    ctx, io = run_call(
        tmp_path, kb, store, ["I'd like a Galaxy A15", "yes please"],
        [SETUP, [("tool", "place_order", ORDER), ("say", "Thank you! "), ("tool", "end_call", {"reason": "done"})]],
    )
    assert len(ctx.order_ids) == 1
    assert any("order number is zero zero zero one" in s for s in io.said)


def test_false_order_claim_is_never_spoken(tmp_path, kb, store):
    ctx, io = run_call(
        tmp_path, kb, store, ["I'd like a Galaxy A15", "bye"],
        [SETUP, [("say", "Your order has been placed. Order number 12345. "), ("tool", "end_call", {"reason": "bye"})]],
    )
    assert not ctx.order_ids
    assert not any("12345" in s or "been placed" in s for s in io.said)
    assert load_workbook(store.orders_path)["orders"].max_row == 1


def test_talking_about_a_future_order_is_allowed(tmp_path, kb, store):
    _, io = run_call(
        tmp_path, kb, store, ["hi"],
        [[("say", "Shall I get your order confirmed for you now? "), ("tool", "end_call", {"reason": "x"})]],
    )
    assert any("Shall I get your order" in s for s in io.said)


def test_repeated_brain_failures_end_politely_without_crashing(tmp_path, kb, store):
    ctx, io = run_call(tmp_path, kb, store, ["a", "b", "c", "d"], [RuntimeError("x")] * 3)
    assert ctx.end_reason == "llm failure"
    assert ctx.escalations == ["E10"]  # not recovered after one quick retry -> system-fault escalation
    assert any("system is having trouble" in x for x in io.said) and "call you back" in io.said[-1]
    esc = load_workbook(store.orders_path)["escalations"]
    assert esc.cell(2, 5).value == "E10" and esc.cell(2, 11).value == "Callback Required"


def test_silence_ends_call(tmp_path, kb, store):
    ctx, io = run_call(tmp_path, kb, store, [], [])
    assert ctx.end_reason == "silence" and "Goodbye" in io.said[-1]


def test_re_reading_summary_keeps_the_yes(toolbox):
    toolbox.execute("add_to_cart", {"product_id": "P001", "quantity": 1})
    toolbox.execute("set_customer_details", {"customer_name": "Ali Khan", "phone": "03001234567"})
    toolbox.execute("set_delivery_details", {"fulfilment": "pickup", "address_or_pickup_time": "today at 5pm", "payment_method": "cash on delivery", "notes": ""})
    toolbox.execute("get_order_summary", {})
    toolbox.ctx.on_user_utterance("yes")
    toolbox.execute("get_order_summary", {})
    assert toolbox.execute("place_order", ORDER)["ok"]


def test_false_interruption_resumes_unspoken_sentences(tmp_path, kb, store):
    class InterruptedIO(FakeIO):
        was_interrupted = False

        async def listen(self, timeout):
            if not self.lines:
                return None
            line = self.lines.pop(0)
            if line == "<noise>":
                self.was_interrupted = True
                self.unspoken = ["It has a great camera."]
                return ""
            return line

    s = Settings(_env_file=None, data_dir=tmp_path, logs_dir=tmp_path / "logs", filler_after_sec=5, llm_provider="ollama")
    io = InterruptedIO(["<noise>", "bye"])
    session = CallSession(s, kb, store, io, ConsoleUI())
    session.provider = Scripted(session.toolbox, [[("say", "Goodbye! "), ("tool", "end_call", {"reason": "bye"})]])
    session.agent.provider = session.provider
    asyncio.run(session.run())
    assert "It has a great camera." in io.said
    assert "Sorry, I didn't catch that. Could you say it again?" not in io.said
