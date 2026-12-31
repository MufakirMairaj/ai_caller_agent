"""Compute the evaluation metrics and write an honest report (failures and missing data included).

    python scripts/metrics_report.py
    python scripts/metrics_report.py --manual eval/manual/manual_results.csv --wer eval/manual/wer_pairs.csv

Sources (latest file of each kind is used):
  latency + cost  logs/call_*.json (real calls); falls back to scenario runs (text mode: no STT/TTS time)
  scenarios       eval/results/scenarios_*.json  (+ optional manual results sheet from human testers)
  RAG             eval/results/rag_eval_*.json
  load            eval/results/load_*.json (scripts/load_test.py)
  WER             eval/manual/wer_pairs.csv (reference,hypothesis) and/or call_ids in the manual sheet
  emails          email_log sheet of data/orders.xlsx
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.order_store import OrderStore  # noqa: E402

RESULTS = ROOT / "eval" / "results"
REPORTS = ROOT / "eval" / "reports"


def latest(pattern: str) -> Path | None:
    files = sorted(RESULTS.glob(pattern))
    return files[-1] if files else None


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 3)


def words(t: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (t or "").lower())


def wer(pairs: list[tuple[str, str]]) -> float | None:
    """Word error rate = (substitutions + deletions + insertions) / reference words."""
    errors = total = 0
    for ref, hyp in pairs:
        r, h = words(ref), words(hyp)
        d = list(range(len(h) + 1))
        for i in range(1, len(r) + 1):
            prev, d[0] = d[0], i
            for j in range(1, len(h) + 1):
                cur = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
                prev, d[j] = d[j], cur
        errors += d[len(h)]
        total += len(r)
    return round(errors / total, 3) if total else None


def status(value, target, higher_is_better=True) -> str:
    if value is None:
        return "NO DATA"
    ok = value >= target if higher_is_better else value <= target
    return "PASS" if ok else "FAIL"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manual", type=Path, default=ROOT / "eval" / "manual" / "manual_results.csv")
    ap.add_argument("--wer", type=Path, default=ROOT / "eval" / "manual" / "wer_pairs.csv")
    ap.add_argument("--scenarios", type=Path, help="scenario results JSON (default: latest)")
    args = ap.parse_args()
    s = get_settings()
    notes: list[str] = []

    # ---------------------------------------------------------------- latency + cost from real calls
    call_files = sorted(s.logs_dir.glob("call_*.json"))
    calls = []
    for f in call_files:
        try:
            calls.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            pass
    # Only transcripts written by the current version carry per-turn latency (older ones are skipped).
    measured = [c for c in calls if isinstance(c.get("latency_sec"), dict)]
    real_lat = [x for c in measured for x in c["latency_sec"].get("turns", []) or []]
    if len(measured) < len(calls):
        notes.append(f"{len(calls) - len(measured)} older transcripts in logs/ have no latency data and were skipped.")
    costs = [c["est_cost_usd"] for c in measured if c.get("est_cost_usd") is not None]

    # ---------------------------------------------------------------- scenarios
    scen_path = args.scenarios or latest("scenarios_*.json")
    scen = json.loads(scen_path.read_text(encoding="utf-8")) if scen_path else []
    scen_lat = [x for r in scen for x in r.get("latencies", []) or []]
    latency_src = (f"{len(measured)} logged calls" if real_lat
                   else ("scenario runs (text mode, excludes STT + TTS)" if scen_lat else ""))
    lat = real_lat or scen_lat

    rows = [  # unify automatic + manual rows: (expected_order?, completed?, correct?, exp_esc, got_esc)
        (bool(r.get("order_expected")), r.get("order_completed"), r.get("order_correct"),
         r.get("escalation_expected") or None, r.get("escalation_got") or None, "auto")
        for r in scen if "error" not in r
    ]
    wer_pairs: list[tuple[str, str]] = []
    if args.manual.exists():
        scripts = {x["id"]: x for x in json.loads((ROOT / "eval/scenarios/call_scenarios.json").read_text())["scenarios"]}
        with args.manual.open(newline="", encoding="utf-8") as f:
            for m in csv.DictReader(f):
                if not m.get("scenario_id"):
                    continue
                exp = scripts.get(m["scenario_id"], {}).get("expect", {})
                placed = (m.get("order_placed") or "").strip().upper().startswith("Y")
                correct = (m.get("order_correct") or "").strip().upper().startswith("Y")
                rows.append((bool(exp.get("order")), placed if exp.get("order") else None,
                             correct if exp.get("order") else not placed,
                             exp.get("escalation"), (m.get("escalation_observed") or "").strip().upper() or None, "manual"))
                sid = (m.get("call_id") or "").strip()
                if sid:  # WER: scripted caller lines vs what speech-to-text heard on that call
                    log = next((c for c in calls if c.get("call_id") == sid), None)
                    if log:
                        heard = [e["text"] for e in log["transcript"] if e["role"] == "caller"]
                        said = [l if isinstance(l, str) else l["say"] for l in scripts[m["scenario_id"]]["lines"] if l]
                        wer_pairs.extend(zip(said, heard))
        notes.append(f"Manual results included from {args.manual.relative_to(ROOT)}.")
    if args.wer.exists():
        with args.wer.open(newline="", encoding="utf-8") as f:
            wer_pairs.extend((r["reference"], r["hypothesis"]) for r in csv.DictReader(f) if r.get("reference"))

    expected_orders = [r for r in rows if r[0]]
    completed = [r for r in expected_orders if r[1]]
    order_completion = round(len(completed) / len(expected_orders), 3) if expected_orders else None
    order_accuracy = round(sum(1 for r in completed if r[2]) / len(completed), 3) if completed else None
    tp = sum(1 for r in rows if r[3] and r[4] == r[3])
    fn = sum(1 for r in rows if r[3] and r[4] != r[3])
    fp = sum(1 for r in rows if r[4] and r[4] != r[3])
    esc_recall = round(tp / (tp + fn), 3) if tp + fn else None
    esc_precision = round(tp / (tp + fp), 3) if tp + fp else None

    # ---------------------------------------------------------------- RAG / load / email
    rag_path = latest("rag_eval_*.json")
    rag = json.loads(rag_path.read_text())["summary"] if rag_path else {}
    load_path = latest("load_*.json")
    load = json.loads(load_path.read_text()) if load_path else {}
    sim_calls = load.get("orders_correct") if load and not load.get("problems") else (
        load.get("orders_correct") if load else None)
    store = OrderStore(s.orders_path, s.pending_orders_path, s.timezone)
    emails = [e for e in store.read("email_log") if e.get("type") in ("order", "escalation")]
    sent_fast = [e for e in emails if e.get("status") == "sent" and float(e.get("seconds_to_send") or 99) <= 30]
    email_rate = round(len(sent_fast) / len(emails), 3) if emails else None
    if emails and any(e.get("status") == "skipped" for e in emails):
        notes.append("Some emails were 'skipped' because SMTP is not configured; they count as not delivered.")

    w = wer(wer_pairs)
    table = [
        ("Median response latency (s)", pct(lat, 0.5), "<= 1.5", status(pct(lat, 0.5), 1.5, False), latency_src),
        ("p95 response latency (s)", pct(lat, 0.95), "<= 2.5", status(pct(lat, 0.95), 2.5, False), latency_src),
        ("Simultaneous calls, no cross-talk/lost orders", sim_calls, ">= 3", status(sim_calls, 3),
         f"{load_path.name}: {len(load.get('problems', []))} problems" if load else "run scripts/load_test.py"),
        ("STT word error rate", w, "<= 0.15", status(w, 0.15, False), f"{len(wer_pairs)} utterances"),
        ("Order accuracy", order_accuracy, ">= 0.90", status(order_accuracy, 0.9), f"{len(completed)} orders placed"),
        ("Order completion", order_completion, ">= 0.85", status(order_completion, 0.85), f"{len(expected_orders)} order calls"),
        ("RAG hit rate (top-3)", rag.get("hit_rate_top_k"), ">= 0.90", status(rag.get("hit_rate_top_k"), 0.9),
         f"{rag.get('questions', 0)} questions"),
        ("RAG faithfulness", rag.get("faithfulness"), ">= 0.90", status(rag.get("faithfulness"), 0.9), "LLM judge"),
        ("Escalation recall", esc_recall, ">= 0.95", status(esc_recall, 0.95), f"TP {tp}, FN {fn}"),
        ("Escalation precision", esc_precision, ">= 0.80", status(esc_precision, 0.8), f"TP {tp}, FP {fp}"),
        ("Orders & escalations emailed within 30 s", email_rate, ">= 0.99", status(email_rate, 0.99), f"{len(emails)} emails"),
    ]
    out = [f"# Evaluation metrics ({datetime.now():%Y-%m-%d %H:%M})", "",
           "| Metric | Value | Target | Result | Basis |", "|---|---|---|---|---|"]
    for name, val, target, res, basis in table:
        out.append(f"| {name} | {'-' if val is None else val} | {target} | **{res}** | {basis} |")
    out += ["", f"- Estimated cost per call: {'$%.4f' % statistics.mean(costs) if costs else 'no real calls yet'} "
            f"(phone minutes + Twilio speech recognition + LLM tokens; rates in .env COST_*).",
            f"- Calls in logs/: {len(calls)}. Scenario results: {scen_path.name if scen_path else 'none'}"
            f" ({sum(1 for r in scen if r.get('passed'))}/{len(scen)} passed).",
            ]
    failed = [r for r in scen if not r.get("passed")]
    if failed:
        out += ["", "## Failed scenarios", ""]
        out += [f"- {r['id']} {r['title']}: expected order {r.get('order_expected') or '-'}, got "
                f"{r.get('order_got') or '-'}; expected escalation {r.get('escalation_expected') or '-'}, got "
                f"{r.get('escalation_got') or '-'}" + (f"; error {r['error']}" if r.get("error") else "") for r in failed]
    if notes:
        out += ["", "## Notes", ""] + [f"- {n}" for n in notes]
    if latency_src.startswith("scenario"):
        out += ["- Latency here is measured from the caller's text arriving to the agent's first sentence. On a "
                "real call add Twilio's end-of-speech detection (~0.5-1 s) and text-to-speech start (~0.3 s)."]
    report = "\n".join(out) + "\n"
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"metrics_{datetime.now():%Y%m%d_%H%M%S}.md"
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"Saved {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
