"""Load test: N simultaneous simulated phone calls against a RUNNING phone server (real LLM).

    python server.py                                   # in another terminal (use a test copy of data/!)
    python scripts/load_test.py --calls 5              # default URL http://localhost:8000
    python scripts/load_test.py --calls 5 --url https://xxxx.lambda-url.ap-southeast-1.on.aws   # `make outputs`

Each simulated caller orders a different product with a different name and phone number, exactly as
Twilio would post it (signed with TWILIO_AUTH_TOKEN when that is set). Afterwards the script reads
orders.xlsx and checks there was no cross-talk: every caller got exactly their own order, nothing
was lost or duplicated. Writes eval/results/load_<time>.json for scripts/metrics_report.py.

WARNING: this places real orders (and reduces stock) in the server's data folder.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.order_store import OrderStore  # noqa: E402

PRODUCTS = [("Samsung Galaxy A15", "P001"), ("USB C to USB C cable", "P085"), ("Logitech M170 wireless mouse", "P089"),
            ("Redmi Buds 5", "P073"), ("Anker 10000 power bank", "P057"), ("laptop backpack", "P091"),
            ("SanDisk 64GB flash drive", "P095"), ("tempered glass screen protector", "P083")]
NAMES = ["Ali Khan", "Sana Malik", "Usman Tariq", "Ayesha Noor", "Bilal Ahmed", "Hira Asif", "Omar Farooq", "Nadia Hussain"]


def sign(url: str, form: dict, token: str) -> dict:
    if not token:
        return {}
    from twilio.request_validator import RequestValidator

    return {"X-Twilio-Signature": RequestValidator(token).compute_signature(url, form)}


async def one_call(c: httpx.AsyncClient, base: str, token: str, i: int) -> dict:
    sid = f"CALOAD{int(time.time())}{i:02d}"
    caller = f"+92300555{i:04d}"
    product, pid = PRODUCTS[i % len(PRODUCTS)]
    name = NAMES[i % len(NAMES)]
    lines = [f"Hi, I'd like one {product} please.", "Yes, add one please. That's everything.", f"My name is {name}.",
             "Yes, the number I'm calling from.", "Pickup today at 6 pm, cash on delivery, no notes.",
             "Yes, please confirm.", "No thanks, goodbye."]
    latencies: list[float] = []

    async def post(path: str, **form) -> str:
        url = f"{base}{path}"
        form = {"CallSid": sid, "From": caller, **form}
        t0 = time.perf_counter()
        r = await c.post(url, data=form, headers=sign(url, form, token))
        latencies.append(time.perf_counter() - t0)
        r.raise_for_status()
        return r.text

    xml = await post("/twilio/voice")
    for line in lines:
        if "<Hangup" in xml or "<Dial" in xml:
            break
        xml = await post("/twilio/gather", SpeechResult=line, Confidence="0.9")
    await post("/twilio/status", CallStatus="completed")
    said = " ".join(re.findall(r"<Say[^>]*>(.*?)</Say>", xml))
    return {"call_sid": sid, "caller": caller, "expected_product": pid, "name": name, "latencies": latencies,
            "busy": "lines are busy" in said}


async def main_async(args) -> int:
    s = get_settings()
    base = args.url.rstrip("/")
    async with httpx.AsyncClient(timeout=60) as c:
        health = (await c.get(f"{base}/health")).json()
        print(f"Server: {health}")
        t0 = time.monotonic()
        results = await asyncio.gather(*(one_call(c, base, s.twilio_auth_token, i) for i in range(args.calls)),
                                       return_exceptions=True)
        wall = time.monotonic() - t0
    await asyncio.sleep(3)  # let the server finish writing rows
    store = OrderStore(s.orders_path, s.pending_orders_path, s.timezone)
    orders = store.read("orders")
    ok, problems, lat = 0, [], []
    for r in results:
        if isinstance(r, Exception):
            problems.append(f"call crashed: {r}")
            continue
        lat.extend(r["latencies"])
        if r["busy"]:
            problems.append(f"{r['call_sid']}: got 'lines busy' (over capacity)")
            continue
        mine = [o for o in orders if o.get("call_id") == r["call_sid"]]
        items = {str(o["product_id"]) for o in mine}
        if not mine:
            problems.append(f"{r['call_sid']}: no order saved")
        elif items != {r["expected_product"]} or any(o["customer_name"] != r["name"] for o in mine):
            problems.append(f"{r['call_sid']}: CROSS-TALK/WRONG ORDER {items} {[o['customer_name'] for o in mine]}")
        elif len({o['order_id'] for o in mine}) != 1:
            problems.append(f"{r['call_sid']}: duplicate orders")
        else:
            ok += 1
    out = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "url": base,
        "simultaneous_calls": args.calls,
        "orders_correct": ok,
        "problems": problems,
        "wall_time_sec": round(wall, 1),
        "webhook_latency_median_sec": round(statistics.median(lat), 3) if lat else None,
        "webhook_latency_p95_sec": round(sorted(lat)[int(0.95 * (len(lat) - 1))], 3) if lat else None,
    }
    path = ROOT / "eval" / "results" / f"load_{datetime.now():%Y%m%d_%H%M%S}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))
    print(f"{ok}/{args.calls} calls got exactly their own order. Saved {path.relative_to(ROOT)}")
    return 0 if ok == args.calls else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--calls", type=int, default=5)
    ap.add_argument("--url", default="http://localhost:8000")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
