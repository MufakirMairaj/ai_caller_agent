"""Write the sample knowledge base into data/kb/ (one file per format: TXT, MD, CSV, DOCX, PDF).

This is SAMPLE business data for the demo electronics shop. Replace these files with your own
documents, then run `python scripts/ingest.py`. Product prices and stock are deliberately NOT in
these documents: the agent always reads them live from products.xlsx.

Usage:  python scripts/make_sample_kb.py [--force]
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KB = ROOT / "data" / "kb"

FAQ_TXT = """GENERAL FAQ
Q: Where is your shop?
A: Our shop is at Shop 12, Main Market, Block 5. You can visit us during opening hours to see products before buying.

Q: Are your products original?
A: Yes. Every phone, laptop and accessory we sell is brand new, sealed and original, with the official company warranty where the brand offers one in Pakistan.

Q: Do you sell used or refurbished phones?
A: No. We only sell brand new, sealed products. We do not buy, sell or exchange used phones.

Q: Do you take old phones in exchange?
A: We do not offer trade-in or exchange of old devices at the moment.

Q: Can I reserve a product and pay later?
A: We can hold an in-stock item for pickup until closing time on the same day. After that it goes back on sale.

Q: Do you set up the phone for me?
A: Yes. When you pick up a phone or laptop from the shop, our staff can transfer contacts and set up your accounts for free. This service is not available with home delivery.

Q: Do you install software on laptops?
A: New laptops come with the operating system the manufacturer ships. We do not install pirated software. We can install free programs like browsers and a free office suite on pickup.

Q: Do you sell phones with PTA approval?
A: Yes. All phones we sell are PTA approved, so they work with every Pakistani SIM from day one.

Q: Do you offer installments?
A: We do not offer installment plans in the shop. Some banks offer installment plans on their credit cards, but we cannot take card payments over the phone.

Q: Can I order for someone else?
A: Yes. Give us the receiver's name, phone number and address. Payment on delivery is collected from whoever receives the order.

Q: Do you have gift wrapping?
A: Yes, we gift wrap any item free of charge. Just ask for gift wrap when you order and tell us any message for the card.

Q: Can I get a printed invoice?
A: Yes. Every order comes with a printed invoice that shows the warranty details. Keep it, because it is needed for returns and warranty claims.

Q: Do you sell wholesale or bulk?
A: Yes, we supply offices and resellers. For bulk or wholesale orders our owner will speak to you directly about rates and delivery.
"""

DELIVERY_DOCX = [
    ("Delivery Policy", None),
    ("Delivery area", "We deliver within the city limits only. We do not ship to other cities at the moment. Customers outside the city can collect from the shop."),
    ("Delivery charges", "Delivery costs Rs 200 per order. Delivery is free for orders of Rs 3,000 or more. Pickup from the shop is always free."),
    ("Delivery time", "Orders confirmed before 4 pm are delivered the same day. Orders confirmed after 4 pm are delivered the next day. We do not deliver on Sundays, so Saturday evening and Sunday orders arrive on Monday."),
    ("Delivery hours", "Our riders deliver between 11 am and 9 pm. The rider calls you about 30 minutes before arriving."),
    ("Checking your order", "Please open the parcel in front of the rider and check the item and its seal before paying. If anything is wrong, refuse the parcel and call us. Once the seal is broken the return policy applies."),
    ("Missed delivery", "If nobody answers when the rider arrives, the rider tries once more the same day. After two missed attempts the order comes back to the shop and we call you to arrange a new time."),
    ("Changing the address", "You can change the delivery address before the rider leaves the shop. Call us with your order number. After dispatch the address cannot be changed."),
    ("Pickup", "You can choose to pick up your order from the shop at a time that suits you during opening hours. Bring your order number. We keep pickup orders for 3 days."),
]

RETURNS_PDF = [
    ("Returns, Refunds and Warranty", ""),
    ("RETURNS", "You can return an unopened item in its original sealed box within 7 days of purchase. Bring the printed invoice. Opened items can only be returned if they are faulty."),
    ("FAULTY ITEMS", "If an item is faulty when you open it, tell us within 7 days. We replace it with the same item, or give a refund if it is out of stock. Faults caused by drops, water or misuse are not covered."),
    ("REFUNDS", "Refunds go back to the original payment method within 5 working days. Cash on delivery orders are refunded by bank transfer, JazzCash or Easypaisa. Delivery charges are not refunded unless the item was faulty."),
    ("NON RETURNABLE ITEMS", "Earphones and earbuds cannot be returned once opened, for hygiene reasons. Screen protectors and phone covers cannot be returned once fitted. Items bought on clearance cannot be returned."),
    ("WARRANTY", "Phones and laptops carry the official brand warranty, usually one year, handled by the brand's service centre. Chargers, power banks and audio accessories carry a 6 month shop warranty against manufacturing faults. Cables and covers have no warranty."),
    ("WARRANTY CLAIMS", "For a warranty claim, bring the item, the box and the invoice to the shop. We send shop warranty items for checking and you get a replacement or repair within 7 to 10 working days."),
]

PAYMENT_CSV = [
    ("What payment methods do you accept?", "We accept cash on delivery, bank transfer, JazzCash and Easypaisa. Cards are accepted only in the shop, not over the phone."),
    ("Can I pay by credit card over the phone?", "No. For your safety we never take card numbers or card details over the phone. You can pay by card in the shop, or choose cash on delivery, bank transfer, JazzCash or Easypaisa."),
    ("How do I pay by bank transfer?", "After you order, we send our bank account details by SMS to the phone number on the order. Send the payment and share the receipt by SMS or WhatsApp. We dispatch once the payment is received."),
    ("How do I pay with JazzCash or Easypaisa?", "After you order, we send our JazzCash or Easypaisa account number by SMS. Send the amount and share the transaction ID. We dispatch once the payment is received."),
    ("Is there extra charge for cash on delivery?", "No. There is no extra fee for cash on delivery. Only the normal delivery charge applies."),
    ("Do you give discounts?", "Our prices are fixed and we do not give discounts over the phone. Any current offers are applied automatically to the price the assistant tells you."),
    ("Can I get a receipt for my bank transfer order?", "Yes. Every order comes with a printed invoice delivered with the parcel."),
]

HOURS_MD = """# Opening hours and contact

## Opening hours
The shop is open Monday to Saturday from 10 am to 9 pm. We are closed on Sundays and on public holidays such as Eid.

## Phone orders
You can order by phone during opening hours. Our automated assistant also takes orders outside opening hours; those orders are processed the next working day.

## Contact
You can reach the shop on this number. For complaints, refunds or billing problems our owner handles your call personally.

## Ramadan timings
During Ramadan the shop opens from 1 pm to 5 pm and again from 9 pm to 1 am.
"""


def _write_docx(path: Path, sections) -> None:
    import docx

    d = docx.Document()
    for title, body in sections:
        if body is None:
            d.add_heading(title, level=0)
            continue
        d.add_heading(title, level=1)
        d.add_paragraph(body)
    d.save(str(path))


def _write_pdf(path: Path, sections) -> None:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_page()
    for title, body in sections:
        if not body:
            pdf.set_font("Helvetica", "B", 16)
            pdf.cell(0, 10, title, new_x="LMARGIN", new_y="NEXT")
            continue
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 8, title, new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 11)
        pdf.multi_cell(0, 6, body)
        pdf.ln(2)
    pdf.output(str(path))


def write_kb(kb_dir: Path = KB, force: bool = False) -> list[Path]:
    kb_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "faq_general.txt": lambda p: p.write_text(FAQ_TXT, encoding="utf-8"),
        "hours_and_contact.md": lambda p: p.write_text(HOURS_MD, encoding="utf-8"),
        "delivery_policy.docx": lambda p: _write_docx(p, DELIVERY_DOCX),
        "returns_refunds_warranty_policy.pdf": lambda p: _write_pdf(p, RETURNS_PDF),
    }
    written = []
    for name, fn in files.items():
        path = kb_dir / name
        if path.exists() and not force:
            continue
        fn(path)
        written.append(path)
    path = kb_dir / "faq_payment.csv"
    if force or not path.exists():
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["question", "answer"])
            w.writerows(PAYMENT_CSV)
        written.append(path)
    return written


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="overwrite existing files")
    args = ap.parse_args()
    written = write_kb(KB, args.force)
    for p in written:
        print("wrote", p.relative_to(ROOT))
    if not written:
        print("Nothing written (files exist). Use --force to overwrite.", file=sys.stderr)


if __name__ == "__main__":
    main()
