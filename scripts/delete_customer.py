"""Delete a customer's personal data on request (name, phone, address in every sheet + transcripts).

    python scripts/delete_customer.py 03001234567          # asks for confirmation
    python scripts/delete_customer.py 03001234567 --yes

Order rows are kept for the accounts but their name, phone and address become "deleted".
Call transcripts in logs/ that mention the number are deleted.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import get_settings  # noqa: E402
from app.order_store import OrderStore  # noqa: E402
from app.tools import ToolError, normalize_phone  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phone")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    s = get_settings()
    try:
        phone = normalize_phone(args.phone)
    except ToolError as e:
        print(e)
        return 1
    last10 = re.sub(r"\D", "", phone)[-10:]
    store = OrderStore(s.orders_path, s.pending_orders_path, s.timezone)
    variants = {phone, args.phone, "+" + s.phone_country_code + phone.lstrip("0")}
    if not args.yes and input(f"Delete personal data for {phone}? [y/N] ").strip().lower() != "y":
        return 1
    rows = sum(store.delete_customer_data(v) for v in variants)
    removed = 0
    for f in s.logs_dir.glob("call_*.json"):
        if last10 in re.sub(r"\D", "", f.read_text(encoding="utf-8")):
            f.unlink()
            removed += 1
    print(f"Anonymised {rows} row(s) in {s.orders_path.name}; deleted {removed} transcript(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
