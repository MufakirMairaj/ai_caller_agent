# User and deployment guide

## For the shop owner

### Every day
- **New orders** arrive by email within seconds (for now the email is printed in the server log: `make logs`) and appear in
  `orders.xlsx` → sheet `orders`, one row per item. Download it with `make orders-pull`.
  Move each order through the **status** dropdown: New → Confirmed → In Preparation → Dispatched → Delivered
  (or Cancelled / Needs Review). Orders that are New, Confirmed or Needs Review can be cancelled by the
  customer by phone.
- **Escalations:** when Sara can't or shouldn't continue, your phone rings. When you pick up you first hear a short
  briefing (who is calling and why), then you're connected. If you don't answer within 20 seconds:
  - Sara takes the caller's name, number and request
  - the escalation is marked **Callback Required** in the `escalations` sheet
  - you get a "Callback required" email
- **Callbacks** (including "all lines busy" calls): sheet `callbacks`.
- **Every call:** sheet `calls` has the outcome, the order number, the recording link (MP3 on Twilio), the transcript
  file and the estimated cost.

The live `orders.xlsx` is in AWS (S3). `make orders-pull` gives you a copy; after changing statuses run
`make orders-push`. If an order came in after your pull, the push is refused so nothing is lost: pull again,
redo the status changes, push.

### Changing products, prices and stock
`make products-pull`, edit `data/products.xlsx`, `make products-push`. Keep the columns
`product_id, name, category, price, qty, description, aliases`. `aliases` holds names customers actually say
("handsfree, earphones"). The next call uses the new file. Stock goes down automatically when an order is saved and
back up when one is cancelled (that's why a push is refused if a call changed stock after your pull).

### Changing the FAQ and policies
Put PDF, Word (.docx), CSV (`question,answer` columns), .txt or .md files in `data/kb/`. Replace or delete files
to change or remove information, then run:
```bash
make kb                                                          # re-index and upload to AWS
python scripts/ingest.py --search "do you deliver on sunday"    # check what Sara will find
```
Don't put prices in these documents: Sara always reads prices and stock from `products.xlsx`.

### When you're not available
Set `OWNER_HOURS` and `OWNER_DAYS`. Outside those times calls go to `BACKUP_PHONE`, or straight to a
callback if no backup number is set.

### Privacy
- Callers hear that Sara is an automated assistant and that the call may be recorded.
- Sara never takes card details by phone.
- To delete a customer's data: `make orders-pull`, `python scripts/delete_customer.py <phone>`, `make orders-push`.
- Transcripts are deleted after `LOG_RETENTION_DAYS`.

## Deployment (AWS)

### Accounts you need
| Service | Used for | Notes |
|---|---|---|
| OpenAI | the agent + knowledge-base embeddings | `OPENAI_API_KEY` |
| Twilio | phone number, speech recognition, voice, transfers, recordings | about $1.15/month per US number plus per-minute charges. Trial accounts can only call verified numbers |
| AWS | Lambda, DynamoDB, S3, ECR, SSM, CloudWatch | free tier; see the table in the README. `ALERT_EMAIL` adds a $1/month budget alert |
| Email (later) | owner emails | not needed yet: emails are printed in the server log |

### First deploy
```bash
aws sts get-caller-identity     # the AWS CLI is logged in
make bootstrap                  # once: Terraform state bucket
make deploy                     # tests, image, settings, infrastructure, sample data, health check
make twilio                     # point the Twilio number at the new URL
```
`make deploy` prints the health check of the live server (product count, knowledge chunks, `"storage": "s3"`).

### Changing settings
Edit `.env`, then `make config && make apply`. Settings and secrets are stored encrypted in SSM Parameter Store;
`make apply` starts fresh Lambda instances that read them.

### Releasing, rolling back
- `make deploy`: new image tag (date-time), Terraform plan + apply, smoke test.
- `make rollback TAG=<older tag>`: the last 3 images are kept in ECR.
- With GitHub: pushing to `main` runs the same pipeline (`.github/workflows/deploy.yml`), see the README.

### Troubleshooting
| Symptom | Check |
|---|---|
| Caller hears "an application error has occurred" | `make logs`; Twilio Console → Monitor → Logs → Errors shows the webhook response |
| 403 on every webhook | the Twilio number must point at exactly the `function_url` (`make twilio-show`); `TWILIO_AUTH_TOKEN` correct (`make config && make apply`) |
| Transfer never rings | trial account: verify the number; `OWNER_PHONE` in +92… format; check `OWNER_HOURS` |
| No emails | emails are printed in the log for now (`make logs`); the `email_log` sheet lists each one |
| "Knowledge base is empty" | `make kb` (needs `OPENAI_API_KEY`) |
| Push refused | someone/something changed the file in S3 after your pull: pull again, redo, push |
| Slow first answer | a cold start; the warm-up ping keeps one instance ready (`warmup_enabled`) |
