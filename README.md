# AI Caller: phone order agent

A phone line answered by an AI assistant ("Sara") for a shop:
- answers product and policy questions from the shop's own documents (RAG)
- takes orders step by step, reads them back and saves them to **Excel** after a clear "yes"
- emails the owner every order and escalation
- transfers the call to the owner, or takes a callback, when a person is needed

```
Caller ⇄ Twilio number ⇄ AWS Lambda (server.py, FastAPI) ⇄ LLM + tools
                              │   ├─ DynamoDB: each live call's state between webhooks
                              │   └─ S3: products.xlsx · orders.xlsx · knowledge index · transcripts
                              └─ owner email (printed to the log for now) · <Dial> to the owner's phone
```

**Setting this up for your own shop? Start with [CUSTOMIZE.md](CUSTOMIZE.md)**: change the store name, products and
policies by asking Claude, no coding needed.

More detail: [design doc](docs/design.md) (architecture and call-flow diagrams, requirement coverage,
escalation rules, security), [setup and deployment guide](docs/user_guide.md), [API (OpenAPI)](docs/api/openapi.json),
[evaluation report template](docs/evaluation_report_template.md), [test call scripts](docs/testing/call_scripts.md).

## Deploy to AWS (Lambda, free tier)

Everything is created by Terraform (`infra/`) and driven by the `Makefile`:

| AWS service | Used for | Free tier |
|---|---|---|
| Lambda (container image) + Function URL | the phone server, public HTTPS for Twilio | 1M requests + 400,000 GB-s a month, always |
| DynamoDB (provisioned 15 read / 25 write units) | each live call's state between webhooks | 25 + 25 units, 25 GB, always |
| S3 (private, versioned, encrypted) | Excel files, knowledge index, transcripts, Terraform state | a few MB used |
| ECR | the Lambda image (last 3 kept) | 500 MB a month for 12 months |
| SSM Parameter Store (SecureString) | secrets and settings from `.env` | standard parameters are free |
| CloudWatch Logs / EventBridge | logs (14 days), warm-up ping every 5 minutes | within free limits |

Needs: AWS CLI logged in (`aws sts get-caller-identity`), Terraform ≥ 1.10, Docker running, and `.env` filled in
(`OPENAI_API_KEY`, `TWILIO_*`, `OWNER_PHONE`, `TWILIO_PHONE_NUMBER`; optional `ALERT_EMAIL` for a $1 budget alert).

```bash
make bootstrap     # once per AWS account: S3 bucket for Terraform state
make deploy        # tests -> build image -> push to ECR -> .env settings to SSM -> terraform apply -> upload data -> /health
make twilio        # point TWILIO_PHONE_NUMBER at the Lambda URL (voice + status webhooks)
```

Then call the number. Day to day:

| Task | Command |
|---|---|
| Release a new version | `make deploy` |
| Changed `.env` (keys, owner phone, hours, ...) | `make config && make apply` |
| See what Terraform would change | `make plan` |
| Go back to an earlier version | `make rollback TAG=20261116-120000` |
| Watch calls live (printed emails appear here) | `make logs` |
| Orders / calls / escalations in Excel | `make orders-pull` → open `data/orders.xlsx`; after changing statuses `make orders-push` |
| Prices / stock | `make products-pull` → edit `data/products.xlsx` → `make products-push` |
| FAQ / policy documents | edit `data/kb/`, then `make kb` |
| Transcripts | `make logs-pull` |
| URL, bucket, table names | `make outputs` |

Pushes never overwrite S3 blindly: if a call saved an order (or changed stock) after your pull, the push is refused.
Pull again, redo the change, push. S3 keeps old versions for 30 days.

CI/CD: `.github/workflows/ci.yml` runs the tests and `terraform validate` on every push. `deploy.yml` deploys `main`
with GitHub OIDC (no AWS keys in GitHub). Turn it on when the repository exists: set `github_repo` in
`infra/terraform/envs/prod.tfvars`, `make apply`, then add the repository variables `AWS_ROLE_ARN`, `AWS_REGION`, `ALERT_EMAIL`.

## Test phone (local, easiest)

```bash
python call_ui.py        # or: make phone   -> opens http://localhost:8080
```
A page with a **Call** button: press it and talk to Sara through the laptop microphone and speakers
(or switch to **Type**). The transcript, cart, customer details and order number update live; when Sara
transfers, **Owner answered / No answer** buttons stand in for the owner. Orders, calls and escalations are
saved to `data/orders.xlsx` and transcripts to `logs/`, exactly like a real call. Only reachable from this computer.

## Run locally (development)

```bash
python3.11 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env                                      # fill it in
python scripts/make_sample_products.py                    # data/products.xlsx (129 products)
python scripts/make_sample_kb.py                          # data/kb/ sample FAQ + policies (PDF, DOCX, CSV, TXT, MD)
python scripts/ingest.py                                  # build the knowledge index
python main.py --text                                     # type instead of speaking (transfers ask "did the owner answer?")
python main.py                                            # microphone and speakers
python server.py                                          # the phone server on :8000 (or: docker compose up --build)
```

Locally, files stay in `data/` and call state in memory; with `S3_BUCKET`/`CALLS_TABLE` set it uses AWS instead.

## Telephony: Twilio number

1. `make twilio` sets the number's **A call comes in** webhook to `POST <Lambda URL>/twilio/voice` and
   **Call status changes** to `POST <Lambda URL>/twilio/status` (`make twilio-show` shows the current setting).
2. `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` in `.env`: the token makes the server reject forged webhooks, and the two together let it record calls.
3. On a trial account, Twilio can only call **verified** numbers. Verify `OWNER_PHONE` (and `BACKUP_PHONE`) under *Verified Caller IDs*, or transfers will fail.
4. Turn off voicemail on the owner's phone, or keep its ring time above `TRANSFER_TIMEOUT_SEC`. Otherwise voicemail counts as "answered".

## Email

For now owner emails (orders, escalations, callbacks, cancellations) are **printed in the server terminal**
instead of being sent, and recorded in the `email_log` sheet. Real sending (SMTP) is commented out in
`app/notifier.py` and will be set up later.

## Your data

| What | Where (AWS / local) | How to change it |
|---|---|---|
| Products, prices, stock | S3 `data/products.xlsx` / `data/products.xlsx` | `make products-pull`, edit in Excel (keep the columns), `make products-push` |
| FAQ, policies, hours | `data/kb/` (PDF, DOCX, CSV, TXT, MD) → index in S3 | Add, replace or delete files, then `make kb` |
| Orders, calls, escalations, callbacks, email log | S3 `data/orders.xlsx` | `make orders-pull`; change an order's `status` with its dropdown; `make orders-push` |
| Transcripts | S3 `logs/call_*.json` / `logs/` | `make logs-pull`. Deleted after `LOG_RETENTION_DAYS` (S3: 90 days) |
| Delete a customer's data | | `make orders-pull`, `python scripts/delete_customer.py 03001234567`, `make orders-push` |

## Environment variables

All settings, with comments, are in [`.env.example`](.env.example). The main groups:
- **Brain:** `LLM_PROVIDER`, `OPENAI_API_KEY`, `OPENAI_MODEL`
- **Store rules:** delivery charge, free-delivery amount, same-day cutoff, payment methods
- **Phone:** Twilio settings, `TWILIO_PHONE_NUMBER`, `MAX_CONCURRENT_CALLS`
- **Owner:** phone, backup phone, hours and email
- **Escalation thresholds:** `ESC_*`, one per trigger E1–E10
- **Email** (SMTP, not used yet)
- **Knowledge base:** chunk size and overlap, top-k, relevance threshold
- **Cost rates** for the per-call cost estimate
- **AWS:** `ADMIN_TOKEN`, `ALERT_EMAIL` (`S3_BUCKET`, `CALLS_TABLE`, `SSM_PREFIX` are set by Terraform)

## Testing

```bash
pytest -q                                   # unit, integration, load and failure tests (no network)
python scripts/run_scenarios.py             # 35 scripted calls against the real LLM -> eval/results/
python scripts/eval_rag.py                  # 50 knowledge-base questions: top-3 hit rate + faithfulness
python scripts/load_test.py --calls 5 --url <Lambda URL>   # 5 simultaneous calls against the deployed server
python scripts/metrics_report.py            # all metrics vs targets -> eval/reports/metrics_*.md
```

- **Unit tests** cover totals, delivery charges, validation, the yes check, escalation triggers, chunking and search.
- **Integration test** (`tests/test_server.py`): Twilio webhook → Excel → email.
- **AWS tests** (`tests/test_aws.py`, moto): S3 conflict handling, parallel orders from two instances, stock, DynamoDB
  locks, SSM, and a whole call with every webhook on a new Lambda instance.
- **Load test:** 5 simultaneous calls with no cross-talk; a 6th caller gets a callback.
- **Failure tests:** speech-to-text outage, LLM outage, Excel locked, owner not answering.
- **Manual testing by 3+ people:** see [eval/manual/README.md](eval/manual/README.md) and the printed
  [call scripts](docs/testing/call_scripts.md).

## Project layout

```
server.py               Twilio webhooks (FastAPI), stateless: loads/saves each call per webhook
lambda_handler.py       AWS Lambda entry point (Mangum), secrets from SSM
app/cloud.py            S3 file sync (conditional writes), DynamoDB call store, SSM secrets
main.py                 local text / microphone modes
app/call_session.py     one call: greeting, listen → think → speak, escalation, transcript, call record
app/twilio_io.py        turns a call step into TwiML (Gather / Say / Dial / Hangup)
app/llm_agent.py        OpenAI / Claude / Ollama providers with streamed tool calls
app/tools.py            tool schemas + implementations (prices, totals, delivery charge in code)
app/state.py            state machine, cart, yes-detection
app/escalation.py       E1-E10 detection, owner hours / backup number
app/rag.py              knowledge base: loaders, chunking, embeddings, numpy vectors + BM25 hybrid search
app/notifier.py         owner emails (printed for now) with retries + email_log
app/order_store.py      Excel sheets (orders, calls, escalations, callbacks, email_log)
app/knowledge_base.py   products.xlsx: fuzzy product search, stock
scripts/                sample data, ingest, scenarios, RAG eval, load test, metrics, delete customer
scripts/aws/            settings to SSM, S3 data pull/push, Twilio webhook setup
infra/                  Terraform: bootstrap (state bucket) + terraform (Lambda, ECR, S3, DynamoDB, IAM, alarms)
Makefile                test / deploy / rollback / data commands
.github/workflows/      CI (tests, terraform validate) and deploy (OIDC)
docker/                 lambda.Dockerfile (AWS) and entrypoint.sh (local docker compose)
eval/                   scenarios, RAG questions, manual test templates, results, reports
docs/                   design, user + deployment guide, OpenAPI, evaluation template, call scripts
tests/                  pytest
```
