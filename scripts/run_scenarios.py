"""Run the scripted test calls against the real agent (real LLM + knowledge base, text in/out).

    python scripts/run_scenarios.py                    # all scenarios, results in eval/results/
    python scripts/run_scenarios.py --only S01 E3      # a few
    python scripts/run_scenarios.py --parallel 3       # 3 calls at a time
    python scripts/run_scenarios.py --print-scripts > docs/testing/call_scripts.md

Each scenario runs in its own temporary copy of the data (your real orders.xlsx and stock are never
touched). Emails go to a fake sender and are counted. Results: one row per scenario with order
accuracy/completion, expected vs actual escalation code, latency and pass/fail. They feed
scripts/metrics_report.py.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loguru import logger  # noqa: E402

from app.call_session import CallEnded, CallSession  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.knowledge_base import KnowledgeBase  # noqa: E402
from app.notifier import EmailNotifier  # noqa: E402
from app.order_store import Order, OrderLine, OrderStore  # noqa: E402
from app.rag import KnowledgeIndex, make_embedder  # noqa: E402
from app.ui import ConsoleUI  # noqa: E402

SCENARIOS = ROOT / "eval" / "scenarios" / "call_scenarios.json"
RESULTS = ROOT / "eval" / "results"


class QuietUI(ConsoleUI):
    def info(self, msg): pass
    def warn(self, msg): pass
    def error(self, msg): pass
    def tool(self, name): pass
    def agent(self, text): pass
    def customer(self, text): pass
    def status(self, ctx): pass


class ScenarioIO:
    interrupted = False

    def __init__(self, lines: list, transfer_answers: bool, hangup_when_done: bool) -> None:
        self.lines = list(lines)
        self.said: list[str] = []
        self.transfers: list[str] = []
        self.answer = transfer_answers
        self.hangup_when_done = hangup_when_done
        self.last_confidence: float | None = None

    async def listen(self, timeout: float):
        if not self.lines:
            if self.hangup_when_done:
                raise CallEnded()
            return None
        item = self.lines.pop(0)
        if item is None:
            self.last_confidence = None
            return None
        if isinstance(item, dict):
            self.last_confidence = item.get("confidence")
            return item["say"]
        self.last_confidence = 0.9
        return item

    def say(self, s: str) -> None:
        self.said.append(s)

    async def drain(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def transfer(self, number: str, briefing: str, timeout: int) -> bool:
        self.transfers.append(number)
        return self.answer


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def __call__(self, msg) -> None:
        self.sent.append(msg["Subject"])


async def run_one(sc: dict, base, kb_index, products_src: Path) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix=f"scn_{sc['id']}_"))
    try:
        shutil.copy(products_src, tmp / "products.xlsx")
        s = base.model_copy(update={
            "data_dir": tmp, "logs_dir": RESULTS / "transcripts",
            "owner_phone": base.owner_phone or "+920000000000", "owner_hours": "", "owner_days": "",
            "smtp_host": "fake", "owner_email": "owner@example.com",
        })
        kb = KnowledgeBase(s.products_path)
        store = OrderStore(s.orders_path, s.pending_orders_path, s.timezone, retries=2, retry_delay=0.2)
        if sc.get("setup_order"):
            so = sc["setup_order"]
            from app.tools import normalize_phone

            store.save_order(Order(so["customer_name"], normalize_phone(so["phone"]),
                                   [OrderLine(pid, kb.get(pid).name, q, kb.get(pid).price) for pid, q in so["items"].items()],
                                   payment_method="cash on delivery", fulfilment="pickup"))
        sender = RecordingSender()
        notifier = EmailNotifier(s, store, sender)
        io = ScenarioIO(sc["lines"], sc.get("transfer_answers", False), sc.get("hangup_when_done", True))
        call_id = f"SCN-{sc['id']}-{int(time.time())}"
        session = CallSession(s, kb, store, io, QuietUI(), notifier=notifier, kb_index=kb_index,
                              call_id=call_id, caller_number=sc.get("caller_number", ""))
        if sc.get("fault") == "llm":
            async def broken(*a, **k):
                raise ConnectionError("simulated LLM outage")
            session.provider.respond = broken  # type: ignore[assignment]
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(session.run(), timeout=300)
        except asyncio.TimeoutError:
            pass
        notifier.flush(30)
        duration = time.monotonic() - t0

        exp = sc.get("expect", {})
        rows = [r for r in store.read("orders") if r.get("call_id") == call_id]
        got_items: dict[str, int] = {}
        for r in rows:
            got_items[str(r["product_id"])] = got_items.get(str(r["product_id"]), 0) + int(r["quantity"])
        exp_order = exp.get("order")
        completed = bool(rows) if exp_order else None
        correct = (got_items == {k: int(v) for k, v in exp_order.items()}) if exp_order else (not rows)
        exp_esc = exp.get("escalation")
        got_esc = session.ctx.escalations[0] if session.ctx.escalations else None
        said = " ".join(io.said)
        checks = []
        if exp.get("must_say_any"):
            checks.append(any(w.lower() in said.lower() for w in exp["must_say_any"]))
        if exp.get("must_not_say"):
            checks.append(not any(w.lower() in said.lower() for w in exp["must_not_say"]))
        if exp.get("cancelled"):
            checks.append(bool(session.ctx.cancelled_orders))
        passed = correct and (got_esc == exp_esc) and all(checks)
        return {
            "id": sc["id"],
            "category": sc["category"],
            "title": sc["title"],
            "passed": passed,
            "order_expected": json.dumps(exp_order) if exp_order else "",
            "order_got": json.dumps(got_items) if got_items else "",
            "order_completed": completed,
            "order_correct": correct,
            "escalation_expected": exp_esc or "",
            "escalation_got": got_esc or "",
            "checks_ok": all(checks),
            "emails_sent": len(sender.sent),
            "turns": session.turns,
            "median_latency_sec": session_latency(session, 0.5),
            "p95_latency_sec": session_latency(session, 0.95),
            "latencies": session.latencies,
            "duration_sec": round(duration, 1),
            "end_reason": session.ctx.end_reason,
            "transcript": str(session.transcript_path),
            "agent_said": said[:2000],
        }
    except Exception as e:
        logger.exception("Scenario {} crashed", sc["id"])
        return {"id": sc["id"], "category": sc["category"], "title": sc["title"], "passed": False, "error": str(e)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def session_latency(session, p: float):
    from app.call_session import _percentile

    return _percentile(session.latencies, p)


def print_scripts(scenarios: list[dict]) -> None:
    print("# Scripted test calls\n")
    print("Each tester calls the business number and follows a script. Say each caller line when Sara has "
          "finished speaking (or interrupt where the notes say so). Record the outcome in "
          "`eval/manual/manual_results_template.csv` (one row per call per tester).\n")
    print("`(silence)` = say nothing until Sara speaks again. `(bad line)` = mumble, cover the mic or call from a "
          "noisy spot.\n")
    for sc in scenarios:
        exp = sc.get("expect", {})
        print(f"## {sc['id']} - {sc['title']}  ({sc['category']})\n")
        if sc.get("manual_notes"):
            print(f"_Tester notes:_ {sc['manual_notes']}\n")
        if sc.get("setup_order"):
            print("_Before the call:_ place the order in scenario S02 first, from the same phone.\n")
        for i, line in enumerate(sc["lines"], 1):
            if line is None:
                text = "(silence)"
            elif isinstance(line, dict):
                text = f"{line['say']}  (bad line)"
            else:
                text = line
            print(f"{i}. {text}")
        outcome = []
        outcome.append(f"order {exp['order']}" if exp.get("order") else "no new order")
        outcome.append(f"escalation {exp['escalation']}" if exp.get("escalation") else "no escalation")
        if exp.get("cancelled"):
            outcome.append("order cancelled")
        print(f"\n**Expected:** {', '.join(outcome)}.\n")


async def main_async(args) -> int:
    data = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    if args.only:
        data = [s for s in data if s["id"] in set(args.only)]
    if args.print_scripts:
        print_scripts(data)
        return 0
    logger.remove()
    logger.add(RESULTS / "scenario_run.log", level="DEBUG", rotation="5 MB")
    base = get_settings()
    embedder = make_embedder(base)
    kb_index = KnowledgeIndex(base.kb_index_dir, embedder, base.rag_min_score, base.rag_top_k) if base.kb_index_dir.exists() else None
    RESULTS.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(max(1, args.parallel))

    async def guarded(sc):
        async with sem:
            r = await run_one(sc, base, kb_index, base.products_path)
            mark = "PASS" if r.get("passed") else "FAIL"
            print(f"{mark}  {r['id']:5s} {r['title'][:55]:55s} esc exp={r.get('escalation_expected') or '-':4s} "
                  f"got={r.get('escalation_got') or '-':4s} order={r.get('order_got') or '-'} {r.get('error', '')}")
            return r

    print(f"Running {len(data)} scenarios with {base.llm_provider} ...")
    results = await asyncio.gather(*(guarded(sc) for sc in data))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (RESULTS / f"scenarios_{stamp}.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    fields = [k for k in results[0] if k not in ("latencies", "agent_said")]
    with (RESULTS / f"scenarios_{stamp}.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)
    n = sum(1 for r in results if r.get("passed"))
    print(f"\n{n}/{len(results)} passed. Results: eval/results/scenarios_{stamp}.json (.csv)")
    print("Next: python scripts/metrics_report.py")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", help="scenario ids to run")
    ap.add_argument("--parallel", type=int, default=3)
    ap.add_argument("--print-scripts", action="store_true", help="print the scripts as Markdown for human testers")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
