# Manual testing (3+ people)

1. Print the scripts: `python scripts/run_scenarios.py --print-scripts > docs/testing/call_scripts.md`.
2. Each tester calls the business number and follows a script. Mix the conditions: quiet room, noisy street,
   speakerphone, different accents, interrupting Sara.
3. After each call, open `data/orders.xlsx` → `calls` sheet and copy the call's `call_id` (Twilio CallSid).
4. Copy `manual_results_template.csv` to `manual_results.csv`, add one row per call per tester:
   - `order_placed` / `order_correct`: Y or N (compare the `orders` sheet with the script's expected order)
   - `escalation_observed`: the `reason_code` in the `escalations` sheet (blank if none)
   - `transfer_answered`, `email_received_within_30s`: Y or N
5. Run `python scripts/metrics_report.py`. Rows with a `call_id` are also used for word error rate: the script's
   caller lines are compared with what speech-to-text heard (from `logs/call_*.json`).
6. Extra WER samples: copy `wer_pairs_template.csv` to `wer_pairs.csv` (reference = what was said,
   hypothesis = what the transcript shows).
