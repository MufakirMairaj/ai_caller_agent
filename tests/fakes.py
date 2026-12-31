"""Test doubles: a scripted LLM, a recording email sender, and test settings. No network, no audio."""

from __future__ import annotations

from app.config import Settings

DELIVERY = {"fulfilment": "delivery", "address_or_pickup_time": "House 5, Street 2, Gulberg", "payment_method": "cash on delivery", "notes": ""}
PICKUP = {"fulfilment": "pickup", "address_or_pickup_time": "today at 6 pm", "payment_method": "JazzCash", "notes": "gift wrap"}


def test_settings(tmp_path, **kw) -> Settings:
    base = dict(
        _env_file=None,
        data_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        filler_after_sec=5,
        llm_provider="ollama",
        openai_api_key="",
        owner_phone="+923000000001",
        owner_hours="",
        owner_days="",
        owner_email="owner@example.com",
        smtp_host="smtp.test",
        email_from="agent@example.com",
        twilio_auth_token="",
        record_calls=False,
    )
    base.update(kw)
    return Settings(**base)


class Scripted:
    """Each turn: list of ('say', text) / ('tool', name, args), or an Exception to raise.

    A turn can also be a callable(user_text, toolbox) returning such a list.
    """

    name = "scripted"

    def __init__(self, toolbox, turns):
        self.toolbox, self.turns, self.messages = toolbox, list(turns), []
        self.usage = {"in": 1000, "out": 100}
        self.seen: list[str] = []

    def seed(self, greeting):
        pass

    async def respond(self, user_text, context, on_text, on_start, on_done):
        self.seen.append(user_text)
        if not self.turns:
            on_text("Okay. ")
            return ""
        turn = self.turns.pop(0)
        if callable(turn) and not isinstance(turn, Exception):
            turn = turn(user_text, self.toolbox)
        if isinstance(turn, Exception):
            raise turn
        for step in turn:
            if step[0] == "say":
                on_text(step[1])
            else:
                on_start(step[1], False)
                on_done(step[1], self.toolbox.execute(step[1], step[2]))
        return ""


class FakeSender:
    """Records emails; can be told to fail the first N attempts."""

    def __init__(self, fail_first: int = 0):
        self.sent = []
        self.fail_first = fail_first
        self.calls = 0

    def __call__(self, msg):
        self.calls += 1
        if self.calls <= self.fail_first:
            raise ConnectionError("smtp down")
        self.sent.append(msg)


def order_script(product_id="P001", qty=1, name="Ali Khan", phone="03001234567", details=DELIVERY):
    """Turns for a complete order: build + read back, then place after the caller's yes."""
    setup = [
        ("tool", "add_to_cart", {"product_id": product_id, "quantity": qty, "options": ""}),
        ("tool", "set_customer_details", {"customer_name": name, "phone": phone}),
        ("tool", "set_delivery_details", details),
        ("tool", "get_order_summary", {}),
        ("say", "Shall I confirm this order? "),
    ]
    place = [
        ("tool", "place_order", {"customer_name": name, "phone": phone, "items": [{"product_id": product_id, "quantity": qty}]}),
        ("say", "Anything else? "),
    ]
    bye = [("say", "Thank you, goodbye! "), ("tool", "end_call", {"reason": "done"})]
    return [setup, place, bye]
