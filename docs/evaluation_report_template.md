# Evaluation report

> Fill in after running the steps in section 2. Paste the table from `eval/reports/metrics_*.md`.
> Report failures honestly: every FAIL needs a cause and a next step.

## 1. Setup
- Date(s):
- Version / commit:
- LLM: `OPENAI_MODEL=` · Speech: Twilio `phone_call` · Voice: `TWILIO_VOICE=`
- Knowledge base: documents, chunks (`python scripts/ingest.py --list`)
- Testers (3+): names, phones used, places and conditions (quiet, street, speakerphone, accents)

## 2. Method
| Test | Command / procedure | Size |
|---|---|---|
| Automated scenarios | `python scripts/run_scenarios.py` | 35 scripted calls |
| Manual phone calls | `docs/testing/call_scripts.md`, results in `eval/manual/manual_results.csv` | ≥ 3 testers × ≥ 30 calls |
| RAG | `python scripts/eval_rag.py` | 50 questions |
| Load | `python scripts/load_test.py --calls 5` | 5 simultaneous calls |
| Unit, integration, failure tests | `pytest -q` | |
| Metrics | `python scripts/metrics_report.py` | |

## 3. Results

| Metric | Target | Result | PASS/FAIL | Basis (n) |
|---|---|---|---|---|
| Median response latency | ≤ 1.5 s | | | |
| p95 response latency | ≤ 2.5 s | | | |
| Simultaneous calls, no cross-talk or lost orders | ≥ 3 | | | |
| STT word error rate | ≤ 15% | | | |
| Order accuracy | ≥ 90% | | | |
| Order completion | ≥ 85% | | | |
| RAG hit rate (top-3) | ≥ 90% | | | |
| RAG faithfulness | ≥ 90% | | | |
| Escalation recall | ≥ 95% | | | |
| Escalation precision | ≥ 80% | | | |
| Orders & escalations emailed within 30 s | ≥ 99% | | | |
| Estimated cost per call | (report) | | | |

## 4. Failures and analysis
For each failed scenario or metric: what happened (transcript excerpt), why, and the fix (or why it's accepted).

| ID | What happened | Cause | Fix / next step |
|---|---|---|---|
| | | | |

## 5. Escalation confusion table
| Expected \\ Detected | none | E1 | E2 | E3 | E4 | E5 | E6 | E7 | E8 | E9 | E10 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| none | | | | | | | | | | | |
| E1…E10 | | | | | | | | | | | |

## 6. Latency breakdown (one typical call)
| Stage | Time |
|---|---|
| Caller stops → Twilio end-of-speech detection | |
| Webhook → first sentence ready (logged `latency_sec`) | |
| Twilio text-to-speech start | |
| **Total heard by caller** | |

## 7. Conclusions and next steps
