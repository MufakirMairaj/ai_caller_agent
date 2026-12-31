import pandas as pd
import pytest

from app.knowledge_base import KnowledgeBase


def test_loads_catalog(kb):
    assert len(kb) == 129
    counts = {c: sum(p.category == c for p in kb.all()) for c in kb.categories()}
    assert counts["Mobile Phones"] == 35 and counts["Laptops"] == 34
    assert all(any(p.qty == 0 for p in kb.all() if p.category == c) for c in counts)  # every category has a sold-out item
    assert kb.get("p001").name == "Samsung Galaxy A15 128GB"


def test_exact_and_fuzzy_search(kb):
    assert kb.search("galaxy a15")[0][0].name == "Samsung Galaxy A15 128GB"
    # misheard / misspelled
    assert kb.search("mackbook air")[0][0].name.startswith("MacBook Air")
    assert kb.search("power bank")[0][0].category == "Chargers & Power Banks"
    assert kb.search("lenovo ideapad")[0][0].name.startswith("Lenovo IdeaPad")


def test_no_match_returns_empty_but_closest_suggests(kb):
    assert kb.search("helicopter") == []
    assert len(kb.closest("helicopter", 2)) == 2


def test_check_stock(kb):
    assert kb.check_stock("P001", 5)["available"] is True
    r = kb.check_stock("P001", 999)
    assert r["available"] is False and r["max_available"] == 40
    assert kb.check_stock("P012", 1)["available"] is False  # out of stock item
    assert kb.check_stock("NOPE", 1)["found"] is False


def test_reserve_and_save(kb, products_path):
    kb.reserve_and_decrement([("P001", 3), ("p001", 2)])
    assert kb.get("P001").qty == 35
    kb.save()
    df = pd.read_excel(products_path)
    assert int(df.loc[df.product_id == "P001", "qty"].iloc[0]) == 35
    assert KnowledgeBase(products_path).get("P001").qty == 35


def test_reserve_rejects_short_stock_atomically(kb):
    with pytest.raises(ValueError):
        kb.reserve_and_decrement([("P001", 1), ("P002", 999)])
    assert kb.get("P001").qty == 40  # nothing decremented


@pytest.mark.parametrize(
    "query,expected",
    [
        ("handsfree", "Wired Earphones with Mic"),
        ("iphone charger", "Apple 20W USB C Power Adapter"),
        ("airpods pro", "Apple AirPods Pro 2nd Gen"),
        ("pendrive", "SanDisk 64GB USB Flash Drive"),
        ("screen guard", "Tempered Glass Screen Protector"),
        ("bluetooth speaker", "JBL Flip 6 Bluetooth Speaker"),
        ("iphone 16 pro max", "iPhone 16 Pro Max 256GB"),
        ("iphone 16e", "iPhone 16e 128GB"),
        ("macbook pro m4", "MacBook Pro M4 14 inch 16GB 512GB"),
    ],
)
def test_everyday_names(kb, query, expected):
    assert kb.search(query)[0][0].name == expected


def test_no_false_substring_matches(kb):
    assert all(p.category == "Laptops" for p, _ in kb.search("gaming laptop", 5))
    assert all("Case" not in p.name and "Cover" not in p.name for p, _ in kb.search("iphone 15 pro", 1))
    assert kb.search("refrigerator") == []
    assert all(p.category == "Laptops" for p, _ in kb.search("laptop", 3))
    assert kb.search("a15")[0][0].name == "Samsung Galaxy A15 128GB"
    assert all(p.name.startswith("HP") and p.category == "Laptops" for p, _ in kb.search("hp laptop", 2))


def test_reload_picks_up_external_edits(kb, products_path):
    import os

    df = pd.read_excel(products_path)
    df.loc[df.product_id == "P001", "price"] = 9999
    df.to_excel(products_path, index=False)
    os.utime(products_path, (1, 1))
    assert kb.reload_if_changed() and kb.get("P001").price == 9999


def test_spoken_units_match_catalogue(kb):
    assert kb.search("xiaomi 33 watt charger", 1)[0][0].name == "Xiaomi 33W Fast Charger"
