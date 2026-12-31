# Design: AI phone order agent

## 1. Goal and scope

A caller rings the shop's number. An automated assistant ("Sara") answers within one ring and says
it's an automated assistant and the call may be recorded. It then:
- answers product and policy questions from the shop's own documents
- takes an order step by step, reads it back and saves it after a clear "yes"
- emails the owner
- hands the call to the owner (or takes a callback) when it shouldn't continue alone

The catalogue has 129 sample products for an electronics shop in Pakistan, with FAQ and policies in `data/kb/`.

**Decisions agreed with the owner (changes to the original brief):**
- Orders, calls, escalations and the email log are kept in **Excel** (`data/orders.xlsx`). There is no SQL database, no login or roles, no web dashboard and no ER diagram. The owner works from Excel and the emails.
- Twilio is used with **TwiML `<Gather>`**: Twilio does the speech recognition (with a confidence score) and the speech output (`<Say>`, Amazon Polly neural voice). This was chosen over raw media streams to keep things simple.
- Customers cancel an earlier order **by phone**, giving the order number and the phone number it was placed with.
- Email is sent over **SMTP**, for example a Gmail account with an App Password.

## 2. Requirement coverage

| ID | Status | Where |
|---|---|---|
| VC-1 answer fast and disclose AI | Done | `server.py /twilio/voice` returns the greeting at once (no LLM call); `app/prompts.py GREETING` |
| VC-2 ≥3 (target 5) calls, isolated state, callback when over capacity | Done | one `CallSession` per CallSid (`server.py Phone.calls`); `MAX_CONCURRENT_CALLS`; busy → callback row + email |
| VC-3 barge-in; silence → re-prompt → escalate | Done | `<Gather>` speech barge-in; `call_session.run` silence → prompt → E9 |
| VC-4 transcript + recording | Done | `logs/call_*.json`; Twilio recording → `calls.recording_url` |
| RG-1 ingest PDF, DOCX, CSV, TXT; 300–500 token chunks with 10–15% overlap; metadata; vector DB | Done | `app/rag.py`, `scripts/ingest.py`, vectors in `data/kb_index/index.npz` (S3 on AWS) |
| RG-2 hybrid BM25 + vector, follow-up rewrite | Done | `KnowledgeIndex.search` (reciprocal rank fusion), `rewrite_followup` + LLM-written standalone question |
| RG-3 grounded answers, "nothing relevant" → offer transfer | Done | similarity gate `RAG_MIN_SCORE`; tool result instructions; E5 |
| RG-4 price, stock and offers only from tools | Done | catalogue chunks have prices stripped; prices come only from `products.xlsx` tools |
| RG-5 owner can update documents | Done (CLI) | put or remove files in `data/kb/`, run `python scripts/ingest.py` |
| OT-1 name, phone (caller ID confirmed), options, notes, address or pickup time, payment | Done | `set_customer_details`, `set_delivery_details`, `add_to_cart(options)` |
| OT-2 several items, corrections, stock checks, alternatives | Done | cart tools, similar in-stock alternatives |
| OT-3 totals in code | Done | `Cart.total`, `OrderRules.charge_for` |
| OT-4 read-back + clear yes; one order per call (idempotency key) | Done | `CallContext.can_place_order`, `idempotency_key = CallSid` |
| OT-5 cancel by order number + phone | Done | `lookup_order` → read-back → yes → `cancel_order` (stock restored) |
| EM-1 order email within 30 s | Done | `app/notifier.py` background thread |
| EM-2 escalation email, retries, `email_log` | Done | back-off retries; `email_log` sheet |
| EM-3 customer email | Not done (optional) | email addresses are hard to capture reliably by voice |
| ES-1 detect, say one sentence, transfer | Done | `app/escalation.py`, `CallSession._escalate`, `<Dial>` |
| ES-2 briefing before bridging | Done | `<Number url=/twilio/whisper>` speaks the summary to the owner |
| ES-3 no answer in 20 s → callback, "Callback Required", email | Done | `/twilio/dial-status` → callback mode |
| ES-4 owner hours + backup number | Done | `OWNER_HOURS`, `OWNER_DAYS`, `BACKUP_PHONE` |
| Dashboard (DB-1…DB-4) | Out of scope by agreement | Excel workbook with a status dropdown; `/calls/active` JSON for live calls |

### Escalation triggers (all thresholds in `.env`)

| Code | Detection |
|---|---|
| E1 | Twilio `Confidence` < `ESC_LOW_CONFIDENCE` on `ESC_LOW_CONFIDENCE_TURNS` caller turns in a row |
| E2 | the same detail (name, phone, address, payment, item, "repeat") asked more than `ESC_REPEAT_ASKS` times |
| E3 | phrases like "operator", "talk to a person or manager", **or** the LLM calls `escalate_to_human(E3)`. "Are you a robot?" does not trigger it |
| E4 | complaint, refund demand, billing dispute, legal or safety words, or the LLM tool. Policy *questions* ("what's your refund policy?") don't trigger it |
| E5 | `search_knowledge` finds nothing, or the agent says it has no information, `ESC_KB_MISSES` times |
| E6 | unknown or out-of-stock items `ESC_UNKNOWN_ITEMS` times |
| E7 | anger or abuse wording on `ESC_NEGATIVE_TURNS` turns, or the LLM tool |
| E8 | cart value > `ESC_MAX_ORDER_VALUE` or any quantity > `ESC_MAX_ITEM_QUANTITY` |
| E9 | no speech for `ESC_SILENCE_SEC`, `ESC_SILENCE_COUNT` times |
| E10 | LLM failure not recovered by one quick retry within `ESC_FAULT_RECOVERY_SEC`; two internal tool errors; knowledge base unavailable |

Every escalation writes a row to the `escalations` sheet (reason code, summary, transfer target,
answered, callback required, status) and **always** emails the owner.

## 3. Architecture

```mermaid
flowchart LR
    caller((Caller)) <-->|PSTN| tw[1 Telephony gateway<br/>Twilio number<br/>Gather / Say / Dial / Record]
    tw -->|2 STT: SpeechResult + Confidence| srv
    srv -->|5 TTS: TwiML Say, Polly voice<br/>barge-in inside Gather| tw
    tw <-->|Dial + whisper| owner((Owner phone))
    subgraph srv[6 Backend: FastAPI server.py on AWS Lambda]
        sess[CallSession per CallSid<br/>loaded from / saved to DynamoDB each webhook]
        agent[3 Conversation agent<br/>OpenAI / Claude / Ollama + tools]
        rag[4 RAG service<br/>app/rag.py: numpy vectors + BM25]
        tools[Tools: products, cart, order, cancel,<br/>knowledge, escalate, callback]
        sess --> agent --> tools
        tools --> rag
    end
    tools --> xlsx[(S3: orders.xlsx<br/>orders, calls, escalations,<br/>callbacks, email_log)]
    tools --> prod[(S3: products.xlsx<br/>price + stock)]
    rag --> idx[(S3: kb_index/index.npz<br/>vectors)]
    sess <--> ddb[(DynamoDB<br/>live call state)]
    docs[data/kb/*.pdf .docx .csv .txt] -->|scripts/ingest.py<br/>OpenAI embeddings| idx
    srv --> mail[7 Notifier: owner emails<br/>printed to CloudWatch for now]
    mail --> inbox((Owner inbox))
    xlsx --> excel((Owner: make orders-pull,<br/>opens Excel))
```

The 7 components:
1. **Telephony gateway (Twilio):** owns the number, answers and records the call, transfers to the owner.
2. **Speech-to-text (Twilio `<Gather input="speech">`, `phone_call` model):** product-name hints, a confidence score for every turn.
3. **Conversation agent:** an LLM with tool calling; the cart and state live in `CallContext`, rules in `state.py`.
4. **RAG knowledge service:** `app/rag.py`, with ingest, chunking, embeddings, hybrid search and a relevance gate.
5. **Text-to-speech (`<Say>`, Polly neural voice):** barge-in, because `<Say>` is nested in `<Gather>`. The whole reply is returned in one webhook response.
6. **Backend and storage:** FastAPI webhooks on AWS Lambda (Function URL). Stateless: each webhook loads the call's
   `CallSession` snapshot from DynamoDB, runs one step and saves it. Excel files live in S3; every write downloads
   the newest version and uploads with S3 `If-Match`, so two simultaneous calls can never overwrite each other's orders.
7. **Notifier:** owner emails with retries, logged to `email_log` (printed to the log for now; SMTP comes later). The owner uses Excel (status dropdown) instead of a web dashboard.

## 4. Call flow

```mermaid
sequenceDiagram
    participant C as Caller
    participant T as Twilio
    participant S as server.py / CallSession
    participant L as LLM + tools
    participant X as orders.xlsx
    participant E as Email
    participant O as Owner
    C->>T: dials number
    T->>S: POST /twilio/voice (CallSid, From)
    S-->>T: Gather[Say greeting: automated assistant, call may be recorded]
    loop each turn
        C->>T: speaks
        T->>S: POST /twilio/gather (SpeechResult, Confidence)
        S->>S: load call state (DynamoDB); first turn: start recording (REST)
        S->>S: escalation checks (E1,E3,E4,E7)
        S->>L: caller text + context note
        L->>L: tools: search_products / search_knowledge / add_to_cart ...
        L-->>S: reply sentences (streamed)
        S-->>T: Gather[Say reply]
    end
    L->>S: get_order_summary -> read-back, "Shall I confirm?"
    C->>S: "yes" (code checks the very next utterance)
    L->>X: place_order (once per call: idempotency key = CallSid)
    S-->>C: app speaks the real order number + total + ETA
    S->>E: owner email (order) within seconds
    alt escalation trigger
        S-->>C: one sentence
        S->>X: escalations row, then email owner
        S-->>T: Dial owner (timeout 20 s, whisper URL)
        T->>O: rings; on answer /twilio/whisper speaks the briefing, then bridges
        alt no answer
            T->>S: /twilio/dial-status no-answer
            S-->>C: take name, number and request -> callbacks row, "Callback Required", email
        end
    end
    T->>S: /twilio/status completed -> calls row + transcript JSON (S3)
```

## 5. Data model (Excel sheets in `orders.xlsx`, kept in the S3 data bucket)

Rows are written by column name. An older workbook keeps its rows and gains any new columns.

| Sheet | Columns |
|---|---|
| orders (one row per item) | order_id, timestamp, customer_name, phone, product_id, product_name, quantity, unit_price, line_total, order_total, **status** (dropdown: New, Confirmed, In Preparation, Dispatched, Delivered, Cancelled, Needs Review), options, subtotal, delivery_charge, fulfilment, address_or_pickup_time, payment_method, notes, eta, call_id, idempotency_key |
| calls | call_id, caller_number, started, ended, duration_sec, outcome, order_id, escalation_code, turns, avg_speech_confidence, median_latency_sec, p95_latency_sec, est_cost_usd, transcript_path, recording_url |
| escalations | escalation_id, timestamp, call_id, caller_number, reason_code, reason, summary, transferred_to, answered_by_owner, callback_required, status |
| callbacks | timestamp, name, phone, reason, status, call_id, escalation_code |
| email_log | timestamp, type, recipient, subject, status, attempts, error, seconds_to_send, ref |
| products.xlsx | product_id, name, category, price, qty, description, aliases |
| knowledge (`index.npz`) | chunk id, text, source, doc_type, section, page, chunk number, tokens, embedding |
| DynamoDB `calls` | call_id, state (compressed CallSession snapshot), caller, info, updated, live (sparse index), expires (TTL 2 days); `lock#<call_id>` items serialise webhooks of one call |

## 6. Security

- **Disclosure:** the greeting says the assistant is automated and the call may be recorded. If asked, it confirms it is an AI.
- **No card details:** card payments are refused by `set_delivery_details`, and 13–19 digit numbers are removed from transcripts (`redact`).
- **Prompt injection:**
  - Caller speech and passages are data. The system prompt says so, and retrieved text is filtered (`neutralise`).
  - Tools have no price or total arguments (extra arguments are dropped), so prices always come from the catalogue.
  - `place_order` checks the items against the confirmed cart and requires a yes recognised in code.
  - `lookup_order` and `cancel_order` require the order number **and** the matching phone number, and return the same error either way so nothing about other customers leaks.
  - Tests: `tests/test_notifier_security.py`, `tests/test_rag.py::test_injection_in_documents_is_neutralised`, scenario S20.
- **Webhooks:** HTTPS Lambda Function URL; every request must carry a valid Twilio signature (`TWILIO_AUTH_TOKEN`).
  `/calls/active` (callers' numbers) needs the `X-Admin-Token` header on AWS.
- **Input validation:** names, phone numbers, quantities, addresses and payment methods are checked in the tools. Text that would start an Excel formula is neutralised.
- **Deleting customer data on request:** `python scripts/delete_customer.py <phone>`.
- **Secrets** live in `.env` (git-ignored) and, on AWS, in SSM Parameter Store as SecureString (`make config`),
  read by the Lambda at cold start. They are never in Terraform state, Lambda configuration or the image.
- **AWS:** least-privilege Lambda role; private, encrypted, versioned S3 bucket with TLS-only policy; ECR scan on push.

## 7. Tool choices

| Need | Choice | Why |
|---|---|---|
| Phone number, call control | Twilio Programmable Voice | Standard API; `<Gather>`, `<Dial timeout>`, whisper URL, recording and status callbacks cover answering, transfer, briefing and recording without a media server |
| Speech-to-text | Twilio `<Gather>` (`phone_call` model) | Confidence score per turn (needed for E1); product-name hints; no audio handling on our side |
| Text-to-speech | Twilio `<Say>` Polly neural | No audio files to generate or host; built-in barge-in |
| LLM | OpenAI `gpt-4.1-mini` (Claude or Ollama selectable) | Fast tool calling; already in the project |
| Embeddings | OpenAI `text-embedding-3-small` | Cheap, good quality; same key |
| Vector index | numpy + one `index.npz` file | Tiny and fast for a shop's documents; no database to run; one file to copy to S3 |
| Keyword search | rank-bm25 | Exact matches (model numbers, "JazzCash") that vectors miss |
| Storage | Excel (`openpyxl`, file lock, atomic save) | The owner's existing workflow; agreed with the owner |
| Email | SMTP (`smtplib`) | Works with Gmail or any provider; no vendor lock-in |
| Web framework | FastAPI (+ Mangum on Lambda) | Async; same app locally (uvicorn) and on Lambda; generates the OpenAPI spec |
| Hosting | AWS Lambda container image + Function URL | Free tier (1M requests, 400k GB-s/month); public HTTPS without API Gateway; scales per call |
| Call state | DynamoDB (provisioned, always-free capacity) | Lambda keeps no memory between webhooks |
| Files | S3 with conditional writes | Excel stays the owner's tool; no lost orders with parallel calls |
| Infrastructure | Terraform (S3 state, native locking) + Makefile + GitHub Actions (OIDC) | Reproducible, reviewable deploys; rollback by image tag |

## 8. Latency

- The system prompt is fixed and cached; the live cart goes in a short note each turn.
- LLM output is streamed and split into sentences; the reply is returned when the turn is complete (Lambda can't keep
  working after it answers, so early partial replies were dropped when moving to Lambda).
- A scheduled warm-up every 5 minutes keeps one Lambda instance warm (no cold start for the first caller).
- Query embeddings are cached in memory.
- Excel writes and tools run in worker threads, so they never block other calls.
- A filler phrase ("Let me check that for you") plays before slow tool calls.
- Latency is logged for every turn (`latency_sec` in each transcript), along with the estimated cost per call.

## 9. Known limits

- **Stateless server.** Call state is in DynamoDB, so any Lambda instance can serve any webhook (tested: a whole call
  with every webhook on a fresh instance, `tests/test_aws.py`). `MAX_CONCURRENT_CALLS` limits calls at once.
- **Voicemail.** If the owner's voicemail picks up, Twilio counts the transfer as answered. Turn voicemail off on the owner's number, or keep the ring time under the voicemail delay.
- **Speech recognition** is English (`TWILIO_LANGUAGE`); Urdu-English mixing works only partly.
- **Editing orders.xlsx.** The owner edits a downloaded copy (`make orders-pull`); `make orders-push` is refused if a
  new order arrived meanwhile (pull again and redo the edit). Old versions are kept in S3 for 30 days.
