from openpyxl import load_workbook

from app.state import CallState


def _build(tb):
    tb.ctx.on_user_utterance("fine thanks")
    tb.ctx.on_user_utterance("I want a phone")
    assert tb.execute("search_products", {"query": "galaxy a15", "limit": 3})["found"]
    assert tb.execute("add_to_cart", {"product_id": "P001", "quantity": 2})["ok"]
    assert tb.execute("add_to_cart", {"product_id": "P085", "quantity": 3})["ok"]
    r = tb.execute("set_customer_details", {"customer_name": "Ali Khan", "phone": "0300-123 4567"})
    assert r["phone"] == "03001234567" and r["phone_read_back"].startswith("zero three zero zero")
    d = tb.execute(
        "set_delivery_details",
        {"fulfilment": "pickup", "address_or_pickup_time": "today at 5pm", "payment_method": "cash", "notes": ""},
    )
    assert d["ok"] and d["payment_method"] == "cash on delivery"


def test_search_not_found_suggests(toolbox):
    r = toolbox.execute("search_products", {"query": "playstation", "limit": 3})
    assert r["ok"] and not r["found"] and len(r["closest_matches"]) == 2


def test_cannot_exceed_stock_or_add_out_of_stock(toolbox):
    r = toolbox.execute("add_to_cart", {"product_id": "P001", "quantity": 41})
    assert not r["ok"] and "Only 40" in r["error"]
    assert not toolbox.execute("add_to_cart", {"product_id": "P012", "quantity": 1})["ok"]


def test_input_validation(toolbox):
    assert not toolbox.execute("add_to_cart", {"product_id": "P001", "quantity": 0})["ok"]
    assert not toolbox.execute("add_to_cart", {"product_id": "P001", "quantity": "abc"})["ok"]
    assert not toolbox.execute("set_customer_details", {"customer_name": "A", "phone": "123"})["ok"]
    assert not toolbox.execute("nope", {})["ok"]
    assert not toolbox.execute("get_product", {"wrong": 1})["ok"]  # missing product_id


def test_place_order_rejected_without_confirmation(toolbox):
    _build(toolbox)
    items = [{"product_id": "P001", "quantity": 2}, {"product_id": "P085", "quantity": 3}]
    r = toolbox.execute("place_order", {"customer_name": "Ali Khan", "phone": "03001234567", "items": items})
    assert not r["ok"]
    s = toolbox.execute("get_order_summary", {})
    assert s["ok"] and s["cart_total"] == 2 * 54999 + 3 * 799
    r = toolbox.execute("place_order", {"customer_name": "Ali Khan", "phone": "03001234567", "items": items})
    assert not r["ok"] and "yes" in r["error"]


def test_full_order_saves_and_decrements(toolbox, kb, store):
    _build(toolbox)
    toolbox.execute("get_order_summary", {})
    toolbox.ctx.on_user_utterance("yes, confirm")
    items = [{"product_id": "P001", "quantity": 2}, {"product_id": "P085", "quantity": 3}]
    # Mismatched items are rejected
    bad = toolbox.execute("place_order", {"customer_name": "Ali Khan", "phone": "03001234567", "items": items[:1]})
    assert not bad["ok"]
    r = toolbox.execute("place_order", {"customer_name": "Ali Khan", "phone": "03001234567", "items": items})
    assert r["ok"] and r["total"] == 2 * 54999 + 3 * 799
    assert toolbox.ctx.state == CallState.SAVED and toolbox.ctx.cart.is_empty()
    assert kb.get("P001").qty == 38 and kb.get("P085").qty == 77
    rows = list(load_workbook(store.orders_path)["orders"].iter_rows(min_row=2, values_only=True))
    assert len(rows) == 2 and rows[0][0] == r["order_id"]


def test_callback_and_end_call(toolbox):
    assert toolbox.execute("request_human_callback", {"name": "Ali Khan", "phone": "03001234567", "reason": "complaint"})["ok"]
    assert toolbox.execute("end_call", {"reason": "done"})["ok"]
    assert toolbox.ctx.end_requested and toolbox.ctx.state == CallState.CLOSING


def test_place_order_accepts_stringified_items(toolbox):
    _build(toolbox)
    toolbox.execute("get_order_summary", {})
    toolbox.ctx.on_user_utterance("yes")
    items = "[{'product_id': 'P001', 'quantity': '2'}, {'product_id': 'P085', 'quantity': 3}]"
    r = toolbox.execute("place_order", {"customer_name": "Ali Khan", "phone": "03001234567", "items": items})
    assert r["ok"], r


def test_extra_args_are_ignored(toolbox):
    _build(toolbox)
    assert toolbox.execute("get_order_summary", {"customer_name": "Ali Khan"})["ok"]


def test_out_of_stock_search_offers_alternatives(toolbox):
    r = toolbox.execute("search_products", {"query": "s24 ultra", "limit": 1})
    assert r["found"] and not r["results"][0]["in_stock"]
    assert r["in_stock_alternatives"] and all(a["in_stock"] for a in r["in_stock_alternatives"])


def test_openai_tool_schemas_are_strict_compatible():
    from app.tools import openai_tools

    def check(schema):
        if schema.get("type") == "object":
            assert schema["additionalProperties"] is False
            assert set(schema["required"]) == set(schema["properties"])
            for sub in schema["properties"].values():
                check(sub)
        if schema.get("type") == "array":
            check(schema["items"])

    for t in openai_tools():
        check(t["function"]["parameters"])


def test_cheapest_iphone_is_a_phone_not_a_case(toolbox):
    r = toolbox.execute("search_products", {"query": "iphone", "sort": "cheapest", "limit": 3})
    names = [x["name"] for x in r["results"]]
    assert names[0] == "iPhone SE 128GB" and all(x["in_stock"] for x in r["results"])
    assert r["total_matches"] >= 10 and "note" in r


def test_filler_words_are_not_a_name(toolbox):
    for said in ("Um", "it's um", "you know", "the usual"):
        assert not toolbox.execute("set_customer_details", {"customer_name": said, "phone": "03001234567"})["ok"]
    assert toolbox.execute("set_customer_details", {"customer_name": "Uma Khan", "phone": "03001234567"})["ok"]


def test_out_of_stock_alternatives_are_the_same_family(toolbox):
    r = toolbox.execute("search_products", {"query": "Samsung Galaxy S24 Ultra", "sort": "best_match", "limit": 1})
    names = [a["name"] for a in r["in_stock_alternatives"]]
    assert all("Galaxy S24" in n for n in names), names
