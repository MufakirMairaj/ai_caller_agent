"""Copy the app settings from .env into SSM Parameter Store (SecureString) for the Lambda.

    python scripts/aws/config.py --prefix /ai-caller/prod/            # what `make config` runs
    python scripts/aws/config.py --prefix /ai-caller/prod/ --dry-run  # list what would change

* Every non-empty KEY=value in .env becomes /ai-caller/prod/KEY (encrypted with the free aws/ssm key).
* Local-only settings (microphone, Whisper, paths, AWS wiring) are skipped.
* Parameters that are no longer in .env are deleted, so .env stays the single source of truth.
* ADMIN_TOKEN is generated (and written back to .env) if it is missing.
Values are never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP = {
    # set by Terraform / the Lambda image
    "S3_BUCKET", "S3_PREFIX", "CALLS_TABLE", "SSM_PREFIX", "DATA_DIR", "LOGS_DIR", "MODELS_DIR", "SERVER_PORT",
    "AWS_REGION", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "ALERT_EMAIL",
    # local voice mode only
    "WHISPER_MODEL", "WHISPER_DEVICE", "PIPER_VOICE", "PIPER_LENGTH_SCALE", "INPUT_DEVICE", "OUTPUT_DEVICE",
    "VAD_THRESHOLD", "END_SILENCE_MS", "MAX_UTTERANCE_SEC", "BARGE_IN", "ECHO_CANCELLATION",
    "BARGE_IN_MIN_SPEECH_MS", "BARGE_IN_MIN_RMS", "OLLAMA_HOST",
}
_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        key, value = m.group(1).upper(), m.group(2).strip()
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        out[key] = value
    return out


def ensure_admin_token(path: Path, env: dict[str, str]) -> None:
    if env.get("ADMIN_TOKEN"):
        return
    token = secrets.token_urlsafe(24)
    text = path.read_text(encoding="utf-8")
    if re.search(r"^ADMIN_TOKEN=.*$", text, flags=re.M):
        text = re.sub(r"^ADMIN_TOKEN=.*$", f"ADMIN_TOKEN={token}", text, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\nADMIN_TOKEN={token}\n"
    path.write_text(text, encoding="utf-8")
    env["ADMIN_TOKEN"] = token
    print("Generated ADMIN_TOKEN and saved it in .env")


def config_hash(values: dict[str, str]) -> str:
    h = hashlib.sha256()
    for k in sorted(values):
        h.update(f"{k}={values[k]}\n".encode())
    return h.hexdigest()[:12]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prefix", required=True, help="e.g. /ai-caller/prod/")
    ap.add_argument("--env-file", default=str(ROOT / ".env"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--hash-only", action="store_true", help="print the config hash and exit")
    args = ap.parse_args()
    path = Path(args.env_file)
    env = read_env(path)
    if not args.hash_only and not args.dry_run:
        ensure_admin_token(path, env)
    values = {k: v for k, v in env.items() if v and k not in SKIP}
    if args.hash_only:
        print(config_hash(values))
        return 0
    prefix = "/" + args.prefix.strip("/") + "/"

    import boto3

    ssm = boto3.client("ssm")
    existing: dict[str, str] = {}
    token = None
    while True:
        kw = {"Path": prefix, "WithDecryption": True}
        if token:
            kw["NextToken"] = token
        r = ssm.get_parameters_by_path(**kw)
        existing.update({p["Name"][len(prefix):]: p["Value"] for p in r["Parameters"]})
        token = r.get("NextToken")
        if not token:
            break
    changed = [k for k, v in values.items() if existing.get(k) != v]
    stale = [k for k in existing if k not in values]
    for k in changed:
        print(f"  set    {prefix}{k}")
        if not args.dry_run:
            ssm.put_parameter(Name=prefix + k, Value=values[k], Type="SecureString", Overwrite=True, Tier="Standard")
    for k in stale:
        print(f"  delete {prefix}{k}")
        if not args.dry_run:
            ssm.delete_parameter(Name=prefix + k)
    print(f"{len(values)} settings, {len(changed)} changed, {len(stale)} removed. Config hash {config_hash(values)}")
    for need in ("OPENAI_API_KEY", "OWNER_PHONE", "TWILIO_AUTH_TOKEN"):
        if need not in values:
            print(f"WARNING: {need} is empty in .env", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
