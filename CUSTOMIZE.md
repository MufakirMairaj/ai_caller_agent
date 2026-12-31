# Make this AI caller your own

This guide is for shop owners. You don't need to know how to code: you tell Claude what you want, and it edits the
files for you.

## 1. Set up once

1. Install [Claude Code](https://claude.com/claude-code) and Python 3.11.
2. Download this project and open a terminal in its folder.
3. Type `claude` and press Enter.
4. Paste this:

> Set up this project on my computer by following "Run locally" in README.md. Create .env from .env.example, but don't
> ask me for my keys in chat. Tell me which lines to fill in myself. Don't deploy anything.

5. Open the `.env` file in a text editor and paste your own OpenAI key after `OPENAI_API_KEY=`. You only need the Twilio
   details when you want a real phone number.
6. Ask Claude: *"I've added my key. Build the knowledge index."*

**Keep your keys private.** They belong only in `.env`. Don't paste them into a chat, an email or any other file.

## 2. Tell Claude about your shop

Copy this, replace the parts in [brackets], and paste it into Claude:

> Read CUSTOMIZE.md, then set this project up for my shop:
>
> - Store name: [Ali Electronics]
> - Assistant's name: [Sara]
> - What we sell: [phones and accessories]
> - Address: [Shop 5, Main Road, Lahore]
> - Opening hours and days: [10am to 9pm, Monday to Saturday]
> - Currency and time zone: [PKR, Pakistan]
> - Delivery charge: [200], free above [3000]
> - Same-day delivery if ordered before: [4pm]
> - Payment methods: [cash on delivery, bank transfer]
> - Returns and warranty: [unopened items within 7 days with receipt]
> - Phone number for transferred calls: I will add it to .env myself
>
> Update every place these appear, list anything you were unsure about, and don't deploy.

## 3. Change one thing at a time

| I want to change | Say this to Claude |
|---|---|
| Store name | "Change the store name to Ali Electronics." |
| All products | "Replace the products with the ones in my file products-new.xlsx." |
| One price | "Change the price of the iPhone 15 128GB to 319999." |
| Stock | "Set the stock of the Galaxy A15 to 25." |
| Add a product | "Add a product: Redmi Note 14, Mobile Phones, price 62000, 10 in stock." |
| Remove a product | "Remove the Galaxy S24 Ultra." |
| Opening hours | "We now open 11am to 10pm every day. Update it everywhere." |
| Delivery | "Delivery is now 250, and free above 5000. Update it everywhere." |
| Return policy | "Change returns to 14 days. Update it everywhere." |
| Common questions | "Add this question and answer to the FAQ: ..." |
| Greeting | "Change the greeting to: ... Keep the part that says it's an AI and the call may be recorded." |
| Assistant's name | "Rename the assistant from Sara to Ayesha everywhere callers hear or see it." |

### Your product list

Products are in `data/products.xlsx`. You can also edit it yourself in Excel. Keep the column names exactly as they are:

| Column | Meaning | Example |
|---|---|---|
| product_id | A different code for each product | P001 |
| name | Product name | Samsung Galaxy A15 128GB |
| category | Group | Mobile Phones |
| price | Numbers only | 54999 |
| qty | How many you have | 40 |
| description | Short details | 6.5 inch display, 50MP camera |
| aliases | Other names customers say | mobile, galaxy |

## 4. Test it

Ask Claude: *"Start the test phone."* Then open http://localhost:8080 and press **Call**, or switch to **Type** to
type instead of speaking.

Try these:
- "What is your shop's address?"
- "How much is [one of your products]?"
- "What are your delivery charges?"
- Place a small order from start to finish.

If an answer is wrong, tell Claude: *"I asked ... and it said ..., but the right answer is ... Fix it."*

Changes don't show up in a running test phone. Ask Claude to restart it.

## 5. Go live

If your phone line is already running on AWS, changes on your computer don't reach callers until they are uploaded.
When you're happy with your tests, ask Claude:

> Put my changes live. First tell me exactly what will change and which commands you'll run, and wait for my OK.

For a new phone line, follow "Deploy to AWS" in [README.md](README.md). AWS, Twilio and OpenAI can charge you money.

## Something went wrong?

- *"Undo your last change."*
- *"The test phone won't start. Find out why and fix it."*
- *"Explain what you changed in simple words."*

---

## Notes for Claude

The user may not be technical: use plain words, and say what you changed.

**Where things are**

| What | Where |
|---|---|
| Store name, currency, time zone, delivery charge, free-delivery amount, cutoff, payment methods, pickup address, owner hours and days | `.env` (comments in `.env.example`) |
| Products, prices, stock | `data/products.xlsx`, sheet `products` |
| Store facts and policies callers ask about | `data/kb/` and `data/store_info.txt` |
| Greeting, assistant's name, how it talks | `GREETING` and `SYSTEM_PROMPT` in `app/prompts.py` |
| Assistant's name on the test page and in the terminal | `ui/index.html`, `app/ui.py` |

**Rules**

- Never print, ask for or commit secret values. To edit `.env`, change only the named line, without displaying the file.
- Many facts are stored more than once. Hours, address, delivery, payment and returns can each appear in `.env`,
  `data/store_info.txt` and several `data/kb/` files, including the .docx and .pdf. Search them all and keep them consistent.
- The sample files in `data/kb/` describe a phone shop in Pakistan. For another kind of shop, replace them, and also
  update the product examples in `SYSTEM_PROMPT`. Don't invent policies: ask the user.
- After any change in `data/kb/`, run `python scripts/ingest.py` (needs `OPENAI_API_KEY`).
- Keep the columns in `products.xlsx`, keep `product_id` unique, and don't put prices in `data/kb/`.
- Don't run `make_sample_products.py` or `make_sample_kb.py` with `--force`: they overwrite the shop's own data.
- Keep the greeting's statement that the caller is talking to an AI and may be recorded.
- Spoken currency names are in `money_words` in `app/speech_text.py`. Add the currency there if it's missing.
- Restart the app after changes, and run `python -m pytest -q` after changing code.
- If the shop is live on AWS, run `make products-pull` before editing products and `make products-push` after. Use
  `make kb` for `data/kb/`, `make config && make apply` for `.env`, and `make deploy` for code. Ask before running any of these.
