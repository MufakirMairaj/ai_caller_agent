"""AWS pieces used when the phone server runs on Lambda (and harmless no-ops when it runs locally).

* FileSync: keeps local copies of data files (products.xlsx, orders.xlsx, the knowledge index, transcripts)
  in step with an S3 bucket. Writes use S3 conditional requests (If-Match / If-None-Match), so two Lambda
  instances can never overwrite each other's orders: the loser gets SyncConflict, re-downloads and retries.
* CallStore: where a call's state lives between Twilio webhooks. MemoryCallStore for a single local process,
  DynamoCallStore on Lambda (one item per call plus a tiny lock item, so webhooks of one call run one at a
  time, and a TTL so old calls disappear by themselves).
* load_ssm_secrets: copies SecureString parameters (OPENAI_API_KEY, TWILIO_AUTH_TOKEN, ...) into the
  environment at cold start, so secrets never sit in Lambda configuration or Terraform state.
"""

from __future__ import annotations

import asyncio
import os
import pickle
import threading
import time
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

from loguru import logger


class SyncConflict(RuntimeError):
    """Someone else changed the file in S3 since we downloaded it."""


# ============================================================================ files
class NullSync:
    """Local disk only (development, tests, Docker)."""

    enabled = False

    def pull(self, path: Path, max_age: float = 0.0) -> bool:
        return False

    def push(self, path: Path) -> None:
        return None

    def uri(self, path: Path) -> str:
        return str(path)


class S3Sync:
    """Mirror local folders to S3: {data_dir: "data", logs_dir: "logs"} -> s3://bucket/prefix/data/..."""

    enabled = True

    def __init__(self, bucket: str, roots: dict[Path, str], prefix: str = "", client=None) -> None:
        import boto3

        self.bucket = bucket
        self.roots = {Path(k).resolve(): v.strip("/") for k, v in roots.items()}
        self.prefix = prefix.strip("/")
        self.s3 = client or boto3.client("s3")
        self._etags: dict[str, str | None] = {}
        self._pulled_at: dict[str, float] = {}
        self._lock = threading.RLock()

    def key(self, path: Path) -> str:
        full = Path(path).resolve()
        for root, name in self.roots.items():
            if full.is_relative_to(root):
                rel = f"{name}/{full.relative_to(root).as_posix()}"
                return f"{self.prefix}/{rel}" if self.prefix else rel
        raise ValueError(f"{path} is not under a synced folder")

    def uri(self, path: Path) -> str:
        return f"s3://{self.bucket}/{self.key(path)}"

    @staticmethod
    def _code(e) -> str:
        return str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))

    def pull(self, path: Path, max_age: float = 0.0) -> bool:
        """Download the file if S3 has a newer version. Returns True if the local copy changed."""
        from botocore.exceptions import ClientError

        path = Path(path)
        key = self.key(path)
        with self._lock:
            if max_age and time.monotonic() - self._pulled_at.get(key, 0) < max_age:
                return False
            etag = self._etags.get(key) if path.exists() else None
            kw = {"Bucket": self.bucket, "Key": key}
            if etag:
                kw["IfNoneMatch"] = etag
            try:
                obj = self.s3.get_object(**kw)
            except ClientError as e:
                code = self._code(e)
                if code in ("304", "NotModified"):
                    self._pulled_at[key] = time.monotonic()
                    return False
                if code in ("NoSuchKey", "404"):
                    self._etags[key] = None
                    self._pulled_at[key] = time.monotonic()
                    return False
                raise
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.dl")
            with open(tmp, "wb") as f:
                for chunk in obj["Body"].iter_chunks(1 << 20):
                    f.write(chunk)
            os.replace(tmp, path)
            self._etags[key] = obj["ETag"]
            self._pulled_at[key] = time.monotonic()
            return True

    def push(self, path: Path) -> None:
        """Upload the local file, only if S3 still has the version we downloaded (else SyncConflict)."""
        from botocore.exceptions import ClientError

        path = Path(path)
        key = self.key(path)
        with self._lock:
            kw = {"Bucket": self.bucket, "Key": key, "Body": path.read_bytes()}
            etag = self._etags.get(key)
            if etag:
                kw["IfMatch"] = etag
            else:
                kw["IfNoneMatch"] = "*"
            try:
                resp = self.s3.put_object(**kw)
            except ClientError as e:
                if self._code(e) in ("PreconditionFailed", "412", "ConditionalRequestConflict", "409"):
                    self._pulled_at.pop(key, None)
                    raise SyncConflict(f"{key} changed in S3") from e
                raise
            self._etags[key] = resp["ETag"]
            self._pulled_at[key] = time.monotonic()


def make_sync(settings):
    if settings.s3_bucket:
        return S3Sync(settings.s3_bucket, {settings.data_dir: "data", settings.logs_dir: "logs"}, settings.s3_prefix)
    return NullSync()


# ============================================================================ call state
def _pack(state: dict) -> bytes:
    return zlib.compress(pickle.dumps(state, protocol=pickle.HIGHEST_PROTOCOL), 6)


def _unpack(blob: bytes) -> dict:
    return pickle.loads(zlib.decompress(blob))  # written only by this app (IAM-restricted table)


class MemoryCallStore:
    """Call states in this process (local server, tests). Same interface as DynamoCallStore."""

    def __init__(self) -> None:
        self._items: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def locked(self, call_id: str):
        lock = self._locks.setdefault(call_id, asyncio.Lock())
        async with lock:
            yield

    async def get(self, call_id: str) -> dict | None:
        item = self._items.get(call_id)
        return _unpack(item["state"]) if item else None

    async def put(self, call_id: str, state: dict, *, active: bool, caller: str = "", info: dict | None = None) -> None:
        self._items[call_id] = {"state": _pack(state), "active": active, "caller": caller,
                                "updated": time.time(), "info": info or {}}

    async def active(self, max_idle: float = 900) -> list[dict]:
        now = time.time()
        return [{"call_id": k, "caller": v["caller"], **v["info"]} for k, v in self._items.items()
                if v["active"] and now - v["updated"] < max_idle]


class DynamoCallStore:
    """DynamoDB layout (kept small so it fits the always-free provisioned capacity):

    * "<CallSid>"       state (zlib+pickle), caller, info, updated, expires (TTL), live="1" while the call is on
    * "lock#<CallSid>"  lock_until, expires: a tiny separate item, so locking costs 1 write unit
    * GSI "live": only items with `live` set (sparse), projecting caller/info/updated -> cheap list of live calls
    """

    LOCK_SEC = 25
    TTL_SEC = 2 * 24 * 3600
    LIVE_INDEX = "live"

    def __init__(self, table: str, client=None) -> None:
        import boto3

        self.table = table
        self.db = client or boto3.client("dynamodb")

    @asynccontextmanager
    async def locked(self, call_id: str, wait: float = 20.0):
        """Webhooks of one call run one at a time (e.g. a status callback arriving during a turn)."""
        from botocore.exceptions import ClientError

        key = {"call_id": {"S": f"lock#{call_id}"}}
        deadline = time.time() + wait
        while True:
            now = int(time.time())
            try:
                await asyncio.to_thread(
                    self.db.put_item,
                    TableName=self.table,
                    Item={**key, "lock_until": {"N": str(now + self.LOCK_SEC)}, "expires": {"N": str(now + 3600)}},
                    ConditionExpression="attribute_not_exists(lock_until) OR lock_until < :now",
                    ExpressionAttributeValues={":now": {"N": str(now)}},
                )
                break
            except ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException" or time.time() > deadline:
                    raise
                await asyncio.sleep(0.15)
        try:
            yield
        finally:
            try:
                await asyncio.to_thread(self.db.delete_item, TableName=self.table, Key=key)
            except Exception:
                logger.exception("Could not release the lock of call {}", call_id)

    async def get(self, call_id: str) -> dict | None:
        r = await asyncio.to_thread(self.db.get_item, TableName=self.table, Key={"call_id": {"S": call_id}},
                                    ConsistentRead=True, ProjectionExpression="#s",
                                    ExpressionAttributeNames={"#s": "state"})
        item = r.get("Item")
        if not item or "state" not in item:
            return None
        return _unpack(item["state"]["B"])

    async def put(self, call_id: str, state: dict, *, active: bool, caller: str = "", info: dict | None = None) -> None:
        now = int(time.time())
        blob = _pack(state)
        if len(blob) > 380_000:
            logger.warning("Call {} state is {} bytes, close to the DynamoDB item limit", call_id, len(blob))
        item = {
            "call_id": {"S": call_id}, "state": {"B": blob}, "caller": {"S": caller or ""}, "updated": {"N": str(now)},
            "expires": {"N": str(now + self.TTL_SEC)}, "info": {"S": _json(info or {})},
        }
        if active:
            item["live"] = {"S": "1"}
        await asyncio.to_thread(self.db.put_item, TableName=self.table, Item=item)

    async def active(self, max_idle: float = 900) -> list[dict]:
        import json

        now = int(time.time())
        out, start = [], None
        while True:
            kw = {"TableName": self.table, "IndexName": self.LIVE_INDEX,
                  "KeyConditionExpression": "live = :one", "FilterExpression": "updated > :since",
                  "ExpressionAttributeValues": {":one": {"S": "1"}, ":since": {"N": str(now - int(max_idle))}}}
            if start:
                kw["ExclusiveStartKey"] = start
            r = await asyncio.to_thread(self.db.query, **kw)
            for it in r.get("Items", []):
                out.append({"call_id": it["call_id"]["S"], "caller": it.get("caller", {}).get("S", ""),
                            **json.loads(it.get("info", {}).get("S", "{}"))})
            start = r.get("LastEvaluatedKey")
            if not start:
                return out


def _json(d: dict) -> str:
    import json

    return json.dumps(d, default=str)


def make_call_store(settings):
    return DynamoCallStore(settings.calls_table) if settings.calls_table else MemoryCallStore()


# ============================================================================ secrets
def load_ssm_secrets(prefix: str) -> int:
    """Copy every parameter under `prefix` (e.g. /ai-caller/prod/) into os.environ. Returns how many."""
    import boto3

    ssm = boto3.client("ssm")
    n, token = 0, None
    prefix = "/" + prefix.strip("/") + "/"
    while True:
        kw = {"Path": prefix, "WithDecryption": True, "Recursive": False}
        if token:
            kw["NextToken"] = token
        r = ssm.get_parameters_by_path(**kw)
        for p in r.get("Parameters", []):
            name = p["Name"][len(prefix):]
            os.environ.setdefault(name.upper(), p["Value"])
            n += 1
        token = r.get("NextToken")
        if not token:
            return n
