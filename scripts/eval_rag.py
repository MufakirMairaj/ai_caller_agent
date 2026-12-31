"""Evaluate the knowledge base on eval/rag/questions.json.

    python scripts/eval_rag.py              # hit rate (top-3) + faithfulness (LLM judge)
    python scripts/eval_rag.py --no-judge   # hit rate only (no LLM calls besides embeddings)

* Hit (top-3): the expected document is among the top-3 passages AND one of those passages contains
  the expected phrase. For "unanswerable" questions (expected_source null) a hit means nothing was
  returned, so the agent says it doesn't know instead of guessing.
* Faithfulness: an answer is written ONLY from the retrieved passages (same rule as the agent), then
  a judge model checks every claim in it is supported by those passages. Unanswerable questions are
  faithful when the answer says the information isn't available.
Failures are listed in the report, not hidden.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.rag import KnowledgeIndex, make_embedder  # noqa: E402

QUESTIONS = ROOT / "eval" / "rag" / "questions.json"
RESULTS = ROOT / "eval" / "results"

ANSWER_PROMPT = (
    "You answer a shop customer's question using ONLY the passages below. If they don't contain the answer, "
    "reply exactly: I don't have that information. One or two sentences.\n\nPassages:\n{passages}\n\nQuestion: {q}"
)
JUDGE_PROMPT = (
    "Passages:\n{passages}\n\nAnswer: {a}\n\nIs every factual claim in the answer supported by the passages? "
    "An answer saying the information isn't available is supported only if the passages really don't contain it. "
    "Reply with one word: YES or NO."
)


def norm(t: str) -> str:
    return " ".join(t.lower().replace("\n", " ").split())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--k", type=int, default=3)
    args = ap.parse_args()

    s = get_settings()
    index = KnowledgeIndex(s.kb_index_dir, make_embedder(s), s.rag_min_score, args.k)
    if not len(index):
        print("Index is empty: run python scripts/ingest.py first.", file=sys.stderr)
        return 1
    qs = json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]
    client = None
    if not args.no_judge:
        from openai import OpenAI

        client = OpenAI(api_key=s.openai_api_key or None, timeout=30)

    rows = []
    for q in qs:
        passages, info = index.search(q["question"], args.k)
        sources = [p.source for p in passages]
        exp = q["expected_source"]
        if exp is None:
            hit = not passages
        else:
            hit = exp in sources and any(norm(q["expected_phrase"]) in norm(p.text) for p in passages if p.source == exp)
        row = {"id": q["id"], "question": q["question"], "expected_source": exp, "sources": sources,
               "best_score": round(float(info.get("best_score") or 0), 3), "hit": hit}
        if client:
            ptxt = "\n---\n".join(p.text for p in passages) or "(no passages)"
            ans = client.chat.completions.create(
                model=s.openai_model, temperature=0,
                messages=[{"role": "user", "content": ANSWER_PROMPT.format(passages=ptxt, q=q["question"])}],
            ).choices[0].message.content.strip()
            verdict = client.chat.completions.create(
                model=s.openai_model, temperature=0,
                messages=[{"role": "user", "content": JUDGE_PROMPT.format(passages=ptxt, a=ans)}],
            ).choices[0].message.content.strip().upper()
            row.update(answer=ans, faithful=verdict.startswith("YES"))
        rows.append(row)
        mark = "hit " if hit else "MISS"
        print(f"{mark} {q['id']} {q['question'][:60]:60s} -> {sources[:3]}"
              + (f"  faithful={row['faithful']}" if client else ""))

    n = len(rows)
    hit_rate = sum(r["hit"] for r in rows) / n
    summary = {"questions": n, "k": args.k, "hit_rate_top_k": round(hit_rate, 3)}
    if client:
        summary["faithfulness"] = round(sum(r["faithful"] for r in rows) / n, 3)
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = RESULTS / f"rag_eval_{stamp}.json"
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2), encoding="utf-8")
    print(f"\n{summary}\nMisses: {[r['id'] for r in rows if not r['hit']]}")
    if client:
        print(f"Unfaithful: {[r['id'] for r in rows if not r['faithful']]}")
    print(f"Saved {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
