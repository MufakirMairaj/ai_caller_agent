"""The local test phone (call_ui.py): Call button -> typed call -> order saved; transfer buttons; hang up."""

import time

import pytest
from fastapi.testclient import TestClient

import app.call_session as call_session_mod
import call_ui
import main
from tests.fakes import DELIVERY, Scripted, order_script, test_settings


@pytest.fixture
def phone(tmp_path, products_path, monkeypatch):
    script: list = []

    def make(settings, system, toolbox):
        brain = Scripted(toolbox, [])
        brain.turns = script
        return brain

    monkeypatch.setattr(call_session_mod, "make_provider", make)
    monkeypatch.setattr(main, "preflight", lambda s, ui: True)
    monkeypatch.setattr(call_ui.VoiceModels, "load", classmethod(lambda cls, s, names: (_ for _ in ()).throw(
        RuntimeError("no audio in tests"))))
    m = call_ui.CallManager()
    m.s = test_settings(tmp_path)
    m.boot()
    monkeypatch.setattr(call_ui, "mgr", m)
    client = TestClient(call_ui.app)
    yield client, m, script
    m.hang_up()


def wait(client, cond, timeout=8.0):
    end = time.monotonic() + timeout
    st = {}
    while time.monotonic() < end:
        st = client.get("/api/state").json()
        if cond(st):
            return st
        time.sleep(0.05)
    raise AssertionError(f"timed out, last state: {st}")


def test_page_is_served(phone):
    client, _, _ = phone
    r = client.get("/")
    assert r.status_code == 200 and "callBtn" in r.text


def test_typed_call_places_an_order(phone):
    client, m, script = phone
    script.extend(order_script("P085", 2, "Ali Khan", "03001234567", DELIVERY))
    assert client.post("/api/call", json={"mode": "text"}).json()["ok"]
    st = wait(client, lambda s: any(e["kind"] == "agent" for e in s["events"]))
    assert "automated AI assistant" in st["events"][0]["text"]
    for line in ["two usb c cables", "yes", "no thanks bye"]:
        wait(client, lambda s: s["state"] == "listening" or not s["in_call"])
        client.post("/api/say", json={"text": line})
        time.sleep(0.2)
    st = wait(client, lambda s: not s["in_call"] and s["summary"])
    assert st["summary"]["orders"] and st["orders"] == st["summary"]["orders"]
    assert any(e["kind"] == "caller" and e["text"] == "two usb c cables" for e in client.get("/api/state").json()["events"])
    assert m.store.read("orders")[0]["customer_name"] == "Ali Khan"
    assert m.store.read("calls")[0]["outcome"] == "order placed"


def test_transfer_buttons_and_voice_unavailable(phone):
    client, m, script = phone
    st = wait(client, lambda s: s.get("voice") == "unavailable")
    assert client.post("/api/call", json={"mode": "voice"}).status_code == 400  # no audio here
    client.post("/api/call", json={"mode": "text"})
    wait(client, lambda s: s["state"] == "listening")
    client.post("/api/say", json={"text": "let me talk to the manager"})
    st = wait(client, lambda s: s["transfer"] is not None)
    assert st["transfer"]["number"] == "+923000000001"
    client.post("/api/transfer", json={"answered": False})
    st = wait(client, lambda s: s["transfer"] is None and s["state"] == "listening")
    assert "E3" in st["escalations"]
    client.post("/api/hangup")
    wait(client, lambda s: not s["in_call"])
    esc = m.store.read("escalations")[0]
    assert esc["reason_code"] == "E3" and esc["status"] == "Callback Required"
