"""Move the shop's files between this computer and the S3 data bucket (used by the Lambda).

    python scripts/aws/data.py --bucket B pull orders          # data/orders.xlsx  <- S3 (open it in Excel)
    python scripts/aws/data.py --bucket B push orders          # data/orders.xlsx  -> S3 (after editing statuses)
    python scripts/aws/data.py --bucket B push products        # data/products.xlsx -> S3 (new prices / stock)
    python scripts/aws/data.py --bucket B push kb              # data/kb_index/index.npz -> S3 (after ingest.py)
    python scripts/aws/data.py --bucket B pull logs            # transcripts -> logs/
    python scripts/aws/data.py --bucket B status

Safe by design: a push only succeeds if S3 still has the version you pulled (S3 If-Match). If a call saved
an order meanwhile, the push is refused: pull again, redo your edit, push. Nothing in S3 is ever silently
overwritten (`--force` exists for the first upload of a file that already exists, e.g. after a restore).
The bucket also keeps old versions for 30 days.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

FILES = {
    "orders": "data/orders.xlsx",
    "products": "data/products.xlsx",
    "kb": "data/kb_index/index.npz",
}
STATE = ROOT / "data" / ".s3_versions.json"  # ETag of the version last pulled/pushed, per file


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))


def main() -> int:
    from botocore.exceptions import ClientError

    import boto3

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefix", default="")
    ap.add_argument("action", choices=["pull", "push", "status"])
    ap.add_argument("what", nargs="*", default=[])
    ap.add_argument("--force", action="store_true", help="push even though the file already exists in S3")
    args = ap.parse_args()
    s3 = boto3.client("s3")
    pre = (args.prefix.strip("/") + "/") if args.prefix.strip("/") else ""
    state = load_state()

    def key(rel: str) -> str:
        return pre + rel

    if args.action == "status":
        for name, rel in FILES.items():
            try:
                h = s3.head_object(Bucket=args.bucket, Key=key(rel))
                mine = state.get(rel)
                note = "same as your copy" if mine == h["ETag"] else ("changed since your pull" if mine else "never pulled")
                print(f"{name:9} {h['LastModified']:%Y-%m-%d %H:%M} {h['ContentLength']:>9} bytes  {note}")
            except ClientError:
                print(f"{name:9} not in S3 yet")
        return 0

    if "logs" in args.what and args.action == "pull":
        n = 0
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=args.bucket, Prefix=key("logs/")):
            for obj in page.get("Contents", []):
                dest = ROOT / obj["Key"][len(pre):]
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    s3.download_file(args.bucket, obj["Key"], str(dest))
                    n += 1
        print(f"Downloaded {n} new transcripts to logs/")
        args.what = [w for w in args.what if w != "logs"]

    for name in args.what:
        if name not in FILES:
            print(f"Unknown file '{name}'. Choose from: {', '.join(FILES)}, logs", file=sys.stderr)
            return 2
        rel = FILES[name]
        path = ROOT / rel
        if args.action == "pull":
            try:
                obj = s3.get_object(Bucket=args.bucket, Key=key(rel))
            except ClientError as e:
                print(f"{name}: not in S3 ({e.response['Error']['Code']})", file=sys.stderr)
                return 1
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(obj["Body"].read())
            state[rel] = obj["ETag"]
            print(f"{name}: downloaded to {rel}")
        else:
            if not path.exists():
                print(f"{name}: {rel} does not exist", file=sys.stderr)
                return 1
            kw = {"Bucket": args.bucket, "Key": key(rel), "Body": path.read_bytes()}
            if state.get(rel) and not args.force:
                kw["IfMatch"] = state[rel]
            elif not args.force:
                kw["IfNoneMatch"] = "*"
            try:
                r = s3.put_object(**kw)
            except ClientError as e:
                code = e.response["Error"]["Code"]
                if code in ("PreconditionFailed", "ConditionalRequestConflict"):
                    print(f"{name}: REFUSED - S3 has a newer version (a call changed it, or it already exists).\n"
                          f"  Pull it again, redo your change, then push. Your file is untouched: {rel}", file=sys.stderr)
                    return 1
                raise
            state[rel] = r["ETag"]
            print(f"{name}: uploaded {rel}")
    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
