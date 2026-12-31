"""Point a Twilio phone number at the deployed server (voice webhook + status callback).

    python scripts/aws/twilio_webhooks.py --number +15551234567 --url https://xxxx.lambda-url.REGION.on.aws
    python scripts/aws/twilio_webhooks.py --number +15551234567 --show

Reads TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN from .env.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main() -> int:
    from twilio.rest import Client

    from app.config import get_settings

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--number", required=True)
    ap.add_argument("--url", help="server base URL (Lambda Function URL), no trailing slash")
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args()
    s = get_settings()
    if not (s.twilio_account_sid and s.twilio_auth_token):
        print("TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN are empty in .env", file=sys.stderr)
        return 1
    client = Client(s.twilio_account_sid, s.twilio_auth_token)
    found = client.incoming_phone_numbers.list(phone_number=args.number, limit=1)
    if not found:
        print(f"{args.number} is not a number in this Twilio account", file=sys.stderr)
        return 1
    num = found[0]
    if not args.show:
        if not args.url:
            print("--url is required", file=sys.stderr)
            return 2
        base = args.url.rstrip("/")
        num = num.update(voice_url=f"{base}/twilio/voice", voice_method="POST",
                         status_callback=f"{base}/twilio/status", status_callback_method="POST")
    print(f"{num.phone_number}: voice {num.voice_method} {num.voice_url}")
    print(f"{' ' * len(num.phone_number)}  status {num.status_callback_method} {num.status_callback}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
