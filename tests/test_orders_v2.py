"""Order details, delivery charge, one order per call, idempotency, cancel by phone, old workbook upgrade."""

from openpyxl import Workbook, load_workbook

from app.order_store import Order, OrderLine, OrderStore
from app.state import CallState
from app.tools import OrderRules, ToolBox
from tests.fakes import DELIVERY, PICKUP


def _confirmed(tb, product="P085", qty=2, details=DELIVERY, name="Sara Ahmed", phone="03011112222"):
    tb.execute("add_to_cart", {"product_id": product, "quantity": qty, "options": "black"})
    tb.execute("set_customer_details", {"customer_name": name, "phone": phone})
    assert tb.execute("set_delivery_details", details)["ok"]
    s = tb.execute("get_order_summary", {})
    assert s["ok"], s
    tb.ctx.on_user_utterance("yes please")
    return s


def _place(tb, product="P085", qty=2, name="Sara Ahmed", phone="03011112222"):
    return tb.execute("place_order", {"customer_name": name, "phone": phone, "items": [{"product_id": product, "quantity": qty}]})


def test_delivery_charge_in_code_and_free_above_threshold(toolbox):
    s = _confirmed(toolbox, "P085", 2)  # 2 x 799 = 1598 < 3000 -> Rs 200 delivery
    assert s["delivery_charge"] == 200 and s["order_total"] == 1598 + 200
    assert "Delivery to House 5" in s["read_back"] and "cash on delivery" in s["read_back"]
    assert "(black)" in s["read_back"]
    r = _place(toolbox)
    assert r["ok"] and r["total"] == 1798 and "delivered" in r["announcement"]


def test_free_delivery_and_pickup(kb, store, ctx):
    tb = ToolBox(kb, store, ctx, "PKR", rules=OrderRules(delivery_charge=200, free_delivery_above=3000))
    s = _confirmed(tb, "P001", 1)
    assert s["delivery_charge"] == 0  # 54,999 >= 3,000
    assert OrderRules().charge_for("pickup", 100) == 0


def test_order_row_has_all_fields(toolbox, store):
    _confirmed(toolbox, details=PICKUP)
    r = _place(toolbox)
    rows = store.read("orders")
    row = rows[0]
    assert row["order_id"] == r["order_id"] and row["status"] == "New"
    assert row["fulfilment"] == "pickup" and row["address_or_pickup_time"] == "today at 6 pm"
    assert row["payment_method"] == "JazzCash" and row["notes"] == "gift wrap" and row["options"] == "black"
    assert row["subtotal"] == 1598 and row["delivery_charge"] == 0 and row["order_total"] == 1598
    assert row["idempotency_key"] == toolbox.ctx.idempotency_key


def test_card_payment_is_refused(toolbox):
    for said in ("credit card", "Visa", "my debit card 4111 1111 1111 1111"):
        r = toolbox.execute("set_delivery_details", {**DELIVERY, "payment_method": said})
        assert not r["ok"] and "card" in r["error"].lower()
    r = toolbox.execute("set_delivery_details", {**DELIVERY, "payment_method": "bitcoin"})
    assert not r["ok"] and "Accepted payment methods" in r["error"]


def test_delivery_needs_an_address_and_summary_needs_details(toolbox):
    assert not toolbox.execute("set_delivery_details", {**DELIVERY, "address_or_pickup_time": "here"})["ok"]
    toolbox.execute("add_to_cart", {"product_id": "P001", "quantity": 1, "options": ""})
    toolbox.execute("set_customer_details", {"customer_name": "Ali Khan", "phone": "03001234567"})
    r = toolbox.execute("get_order_summary", {})
    assert not r["ok"] and "set_delivery_details" in r["error"]


def test_one_order_per_call(toolbox):
    _confirmed(toolbox)
    assert _place(toolbox)["ok"]
    toolbox.ctx.try_go(CallState.ORDER_BUILDING)
    _confirmed(toolbox, "P001", 1)
    r = _place(toolbox, "P001", 1)
    assert not r["ok"] and "only one order per call" in r["error"]


def test_idempotency_key_prevents_duplicate_rows(store):
    o = Order("Ali Khan", "03001234567", [OrderLine("P001", "Phone", 1, 100)], idempotency_key="CA123")
    a = store.save_order(o)
    b = store.save_order(Order("Ali Khan", "03001234567", [OrderLine("P001", "Phone", 1, 100)], idempotency_key="CA123"))
    assert b.duplicate and b.order_id == a.order_id
    assert len(store.read("orders")) == 1


def test_cancel_by_phone_flow(toolbox, kb, store):
    _confirmed(toolbox)
    oid = _place(toolbox)["order_id"]
    qty_after_order = kb.get("P085").qty
    # Wrong phone: nothing about the order is revealed.
    r = toolbox.execute("lookup_order", {"order_number": "0001", "phone": "03990000000"})
    assert not r["ok"] and "No order found" in r["error"]
    # Cancel without a read-back + yes is refused.
    assert not toolbox.execute("cancel_order", {"order_number": "0001"})["ok"]
    r = toolbox.execute("lookup_order", {"order_number": "zero zero zero one", "phone": "0301-111 2222"})
    assert not r["ok"]  # spoken words aren't digits: agent must pass digits
    r = toolbox.execute("lookup_order", {"order_number": "0001", "phone": "0301-111 2222"})
    assert r["ok"] and r["order_id"] == oid and r["can_cancel"]
    toolbox.ctx.on_user_utterance("no wait")
    assert not toolbox.execute("cancel_order", {"order_number": "0001"})["ok"]
    toolbox.execute("lookup_order", {"order_number": oid, "phone": "03011112222"})
    toolbox.ctx.on_user_utterance("yes cancel it")
    r = toolbox.execute("cancel_order", {"order_number": "0001"})
    assert r["ok"] and "cancelled" in r["announcement"]
    assert all(row["status"] == "Cancelled" for row in store.read("orders"))
    assert kb.get("P085").qty == qty_after_order + 2  # stock restored
    # A cancelled order can't be cancelled again.
    r = toolbox.execute("lookup_order", {"order_number": "0001", "phone": "03011112222"})
    assert r["ok"] and not r["can_cancel"]


def test_old_workbook_is_upgraded_without_losing_rows(tmp_path):
    path = tmp_path / "orders.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "orders"
    old = ["order_id", "timestamp", "customer_name", "phone", "product_id", "product_name", "quantity",
           "unit_price", "line_total", "order_total", "status"]
    ws.append(old)
    ws.append(["ORD-20261110-0001", "2026-11-10 17:34:00", "Old Customer", "03000000000", "P001", "Phone", 1, 10, 10, 10, "confirmed"])
    wb.create_sheet("callbacks").append(["timestamp", "name", "phone", "reason", "status"])
    wb.save(path)
    store = OrderStore(path, tmp_path / "orders_pending.csv", retries=1, retry_delay=0)
    store.save_order(Order("New Person", "03111111111", [OrderLine("P002", "X", 2, 5)], payment_method="JazzCash"))
    wb = load_workbook(path)
    header = [c.value for c in wb["orders"][1]]
    assert header[:11] == old and "payment_method" in header and "idempotency_key" in header
    rows = store.read("orders")
    assert rows[0]["customer_name"] == "Old Customer" and rows[1]["payment_method"] == "JazzCash"
    assert {"calls", "escalations", "email_log"} <= set(wb.sheetnames)


def test_customer_data_can_be_deleted(toolbox, store):
    _confirmed(toolbox)
    _place(toolbox)
    store.save_callback("Sara Ahmed", "03011112222", "x")
    assert store.delete_customer_data("03011112222") >= 2
    assert store.read("orders")[0]["customer_name"] == "deleted"
    assert store.read("callbacks")[0]["phone"] == "deleted"


def test_caller_id_and_spoken_number_match():
    from app.tools import normalize_phone

    assert normalize_phone("+923001234567") == "03001234567"
    assert normalize_phone("0300-123 4567") == "03001234567"
    assert normalize_phone("00923001234567") == "03001234567"
    assert normalize_phone("+14155550123") == "+14155550123"  # other countries stay international
