import csv

from openpyxl import load_workbook

from app.order_store import ORDER_HEADERS, Order, OrderLine


def _order():
    return Order("Ali Khan", "03001234567", [OrderLine("P001", "Basmati Rice 5kg", 2, 2450), OrderLine("P031", "Fresh Milk 1L", 3, 230)])


def test_creates_workbook_with_headers(store):
    wb = load_workbook(store.orders_path)
    assert [c.value for c in wb["orders"][1]] == ORDER_HEADERS
    assert "callbacks" in wb.sheetnames


def test_save_order_rows_and_ids(store):
    r1 = store.save_order(_order())
    r2 = store.save_order(_order())
    assert r1.total == 2 * 2450 + 3 * 230
    assert r1.order_id.startswith("ORD-") and r1.order_id.endswith("-0001")
    assert r2.order_id.endswith("-0002")
    rows = list(load_workbook(store.orders_path)["orders"].iter_rows(min_row=2, values_only=True))
    assert len(rows) == 4
    assert rows[0][0] == r1.order_id and rows[0][8] == 4900 and rows[0][9] == r1.total


def test_locked_file_falls_back_to_csv(store, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("locked by Excel")

    monkeypatch.setattr("app.order_store.load_workbook", boom)
    r = store.save_order(_order())
    assert r.fallback and "locked" in r.warning
    with store.pending_csv_path.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2 and rows[0]["order_id"] == r.order_id


def test_callback(store):
    store.save_callback("Sara Ahmed", "03001112223", "wants a manager")
    rows = list(load_workbook(store.orders_path)["callbacks"].iter_rows(min_row=2, values_only=True))
    assert rows[0][1] == "Sara Ahmed" and rows[0][4] == "pending"


def test_pending_csv_is_recovered_and_formulas_are_neutralised(store, monkeypatch):
    import app.order_store as m

    real = m.load_workbook
    monkeypatch.setattr(m, "load_workbook", lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked")))
    r = store.save_order(_order())
    assert r.fallback
    monkeypatch.setattr(m, "load_workbook", real)
    assert store.flush_pending() == 2
    assert not store.pending_csv_path.exists()
    assert store.flush_pending() == 0
    store.save_callback("=HYPERLINK(1)", "03001112223", "x")
    wb = load_workbook(store.orders_path)
    assert [row[0] for row in wb["orders"].iter_rows(min_row=2, values_only=True)] == [r.order_id] * 2
    assert wb["orders"].cell(2, 7).value == 2
    assert wb["callbacks"].cell(2, 2).value.startswith("'=")


def test_open_in_excel_goes_to_csv(store):
    (store.orders_path.parent / f"~${store.orders_path.name}").write_text("x")
    assert store.save_order(_order()).fallback
