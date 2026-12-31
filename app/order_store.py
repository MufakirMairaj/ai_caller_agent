"""Excel persistence (data/orders.xlsx) for orders, callbacks, calls, escalations and the email log.

Rows are written by column *name*, so an older workbook keeps its data: any missing column is
added at the end of the header row. If the workbook is locked (open in Excel), rows go to
`<sheet>_pending.csv` and status updates to `updates_pending.jsonl`; both are moved in later.
"""

from __future__ import annotations

import csv
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout
from loguru import logger
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation

ORDER_STATUSES = ["New", "Confirmed", "In Preparation", "Dispatched", "Delivered", "Cancelled", "Needs Review"]
CANCELLABLE = {"new", "confirmed", "needs review"}

ORDER_HEADERS = [
    "order_id",
    "timestamp",
    "customer_name",
    "phone",
    "product_id",
    "product_name",
    "quantity",
    "unit_price",
    "line_total",
    "order_total",
    "status",
    # added later; appended to older workbooks automatically
    "options",
    "subtotal",
    "delivery_charge",
    "fulfilment",
    "address_or_pickup_time",
    "payment_method",
    "notes",
    "eta",
    "call_id",
    "idempotency_key",
]
CALLBACK_HEADERS = ["timestamp", "name", "phone", "reason", "status", "call_id", "escalation_code"]
CALL_HEADERS = [
    "call_id",
    "caller_number",
    "started",
    "ended",
    "duration_sec",
    "outcome",
    "order_id",
    "escalation_code",
    "turns",
    "avg_speech_confidence",
    "median_latency_sec",
    "p95_latency_sec",
    "est_cost_usd",
    "transcript_path",
    "recording_url",
]
ESCALATION_HEADERS = [
    "escalation_id",
    "timestamp",
    "call_id",
    "caller_number",
    "reason_code",
    "reason",
    "summary",
    "transferred_to",
    "answered_by_owner",
    "callback_required",
    "status",
]
EMAIL_HEADERS = ["timestamp", "type", "recipient", "subject", "status", "attempts", "error", "seconds_to_send", "ref"]

SHEETS: dict[str, list[str]] = {
    "orders": ORDER_HEADERS,
    "callbacks": CALLBACK_HEADERS,
    "calls": CALL_HEADERS,
    "escalations": ESCALATION_HEADERS,
    "email_log": EMAIL_HEADERS,
}
_NUMERIC = {
    "quantity": int,
    "turns": int,
    "attempts": int,
    "unit_price": float,
    "line_total": float,
    "order_total": float,
    "subtotal": float,
    "delivery_charge": float,
    "duration_sec": float,
    "avg_speech_confidence": float,
    "median_latency_sec": float,
    "p95_latency_sec": float,
    "est_cost_usd": float,
    "seconds_to_send": float,
}


def _safe_cell(value):
    """Stop caller-supplied text being run as an Excel formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _unsafe(value):
    """Undo `_safe_cell`: remove the leading ' that was added to formula-like text."""
    if isinstance(value, str) and value[:1] == "'" and value[1:2] in ("=", "+", "-", "@"):
        return value[1:]
    return value


@dataclass
class OrderLine:
    product_id: str
    product_name: str
    quantity: int
    unit_price: float
    options: str = ""

    @property
    def line_total(self) -> float:
        """Price for this line: unit price x quantity."""
        return round(self.unit_price * self.quantity, 2)


@dataclass
class Order:
    customer_name: str
    phone: str
    lines: list[OrderLine]
    order_id: str = ""
    timestamp: str = ""
    status: str = "New"
    delivery_charge: float = 0.0
    fulfilment: str = ""  # delivery | pickup
    address_or_pickup_time: str = ""
    payment_method: str = ""
    notes: str = ""
    eta: str = ""
    call_id: str = ""
    idempotency_key: str = ""

    @property
    def subtotal(self) -> float:
        """Sum of all line totals (without delivery)."""
        return round(sum(line.line_total for line in self.lines), 2)

    @property
    def total(self) -> float:
        """Subtotal plus the delivery charge."""
        return round(self.subtotal + self.delivery_charge, 2)


@dataclass
class SaveResult:
    order_id: str
    total: float
    saved_to: Path
    fallback: bool = False
    warning: str = ""
    duplicate: bool = False
    extra: dict = field(default_factory=dict)


class OrderStore:
    def __init__(
        self,
        orders_path: Path,
        pending_csv_path: Path,
        timezone: str = "Asia/Karachi",
        retries: int = 3,
        retry_delay: float = 1.0,
        sync=None,
    ) -> None:
        """Remember file paths and timezone, set up locks, and create orders.xlsx if it doesn't exist."""
        self.orders_path = Path(orders_path)
        self.pending_csv_path = Path(pending_csv_path)  # orders fallback (kept for compatibility)
        self.tz = ZoneInfo(timezone)
        self.retries = retries
        self.retry_delay = retry_delay
        self._lock = threading.RLock()
        self._file_lock = FileLock(str(self.orders_path) + ".lock", timeout=5)
        self.orders_path.parent.mkdir(parents=True, exist_ok=True)
        from app.cloud import NullSync

        self.sync = sync or NullSync()  # S3Sync on AWS: orders.xlsx lives in S3
        self.sync.pull(self.orders_path)
        before = self._mtime()
        self._ensure_workbook()
        if self.sync.enabled and self._mtime() != before:
            try:
                self.sync.push(self.orders_path)
            except Exception as e:  # another instance created it first: use theirs
                logger.info("orders.xlsx was created elsewhere ({}), downloading", e)
                self.sync.pull(self.orders_path)

    # ---------------------------------------------------------------- helpers
    def now(self) -> datetime:
        """Current time in the store's timezone."""
        return datetime.now(self.tz)

    def stamp(self) -> str:
        """Current time as text, e.g. '2026-11-12 14:30:00'."""
        return self.now().strftime("%Y-%m-%d %H:%M:%S")

    def pending_path(self, sheet: str) -> Path:
        """Backup CSV file used for a sheet when orders.xlsx is locked."""
        if sheet == "orders":
            return self.pending_csv_path
        return self.pending_csv_path.with_name(f"{sheet}_pending.csv")

    @property
    def updates_pending_path(self) -> Path:
        """Backup file for status updates that couldn't be written while orders.xlsx was locked."""
        return self.pending_csv_path.with_name("updates_pending.jsonl")

    def excel_lock_file_present(self) -> bool:
        """Excel creates '~$orders.xlsx' while the workbook is open."""
        return (self.orders_path.parent / f"~${self.orders_path.name}").exists()

    def _atomic_save(self, wb) -> None:
        """Write-then-rename so a crash mid-write can't corrupt the orders file."""
        if self.excel_lock_file_present():
            raise PermissionError("workbook is open in Excel")
        tmp = self.orders_path.with_name(f".{self.orders_path.stem}.tmp.xlsx")
        wb.save(tmp)
        os.replace(tmp, self.orders_path)

    def _ensure_workbook(self) -> None:
        """Create orders.xlsx with all its sheets and headers if it doesn't exist yet."""
        if self.orders_path.exists():
            self._upgrade_workbook()
            return
        try:
            with self._file_lock:
                if self.orders_path.exists():
                    return
                wb = Workbook()
                wb.active.title = "orders"
                for name in SHEETS:
                    self._sheet(wb, name)
                wb.save(self.orders_path)
                logger.info("Created {}", self.orders_path)
        except (PermissionError, Timeout, OSError) as e:
            logger.warning("Could not create {}: {}", self.orders_path, e)

    def _upgrade_workbook(self) -> None:
        """Add any missing sheets/columns to an existing workbook once (e.g. one made by an older version)."""
        if getattr(self, "_upgraded", False):
            return
        self._upgraded = True
        try:
            wb = load_workbook(self.orders_path, read_only=True)
            names = set(wb.sheetnames)
            headers = {n: [c for c in next(wb[n].iter_rows(max_row=1, values_only=True), ())] for n in names & set(SHEETS)}
            wb.close()
            if set(SHEETS) <= names and all(set(SHEETS[n]) <= set(headers.get(n, [])) for n in SHEETS):
                return
            with self._file_lock:
                wb = load_workbook(self.orders_path)
                for name in SHEETS:
                    self._sheet(wb, name)
                self._atomic_save(wb)
                logger.info("Upgraded {} with new sheets/columns", self.orders_path)
        except Exception as e:  # locked or unreadable: rows still get written by column name later
            logger.warning("Could not upgrade {} now: {}", self.orders_path, e)

    @staticmethod
    def _sheet(wb, name: str):
        """Get a sheet, creating it and adding any missing header columns."""
        ws = wb[name] if name in wb.sheetnames else wb.create_sheet(name)
        wanted = SHEETS[name]
        header = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        header = [h for h in header if h is not None] if any(header) else []
        if not header:
            for i, h in enumerate(wanted, start=1):
                ws.cell(1, i, h)
        else:
            for h in wanted:
                if h not in header:
                    header.append(h)
                    ws.cell(1, len(header), h)
        if name == "orders" and not any(getattr(dv, "_status_dv", False) for dv in ws.data_validations.dataValidation):
            col = OrderStore._columns(ws)["status"]
            letter = ws.cell(1, col).column_letter
            dv = DataValidation(type="list", formula1='"' + ",".join(ORDER_STATUSES) + '"', allow_blank=True)
            dv._status_dv = True
            dv.add(f"{letter}2:{letter}100000")
            ws.add_data_validation(dv)
        return ws

    @staticmethod
    def _columns(ws) -> dict[str, int]:
        """Map each header name to its column number, e.g. {'order_id': 1, ...}."""
        return {c.value: c.column for c in ws[1] if c.value}

    def _mtime(self) -> float:
        return self.orders_path.stat().st_mtime_ns if self.orders_path.exists() else 0

    def _with_retries(self, fn):
        """Run `fn` while holding the file lock, retrying a few times if it fails.

        With S3: download the latest orders.xlsx first and upload it afterwards only if nobody changed it
        in between; if somebody did (another call saving at the same moment), start again on their version.
        Raises PermissionError if every attempt fails.
        """
        from app.cloud import SyncConflict

        last: Exception | None = None
        conflicts = 0
        attempt = 0
        while attempt < self.retries:
            try:
                with self._file_lock:
                    self.sync.pull(self.orders_path)
                    before = self._mtime()
                    result = fn()
                    if self._mtime() != before:
                        self.sync.push(self.orders_path)
                    return result
            except SyncConflict as e:
                conflicts += 1
                last = e
                if conflicts > 8:
                    break
                logger.info("orders.xlsx changed in S3 meanwhile, retrying ({})", conflicts)
                threading.Event().wait(0.05 * conflicts)
                continue
            except Exception as e:  # locked, or a damaged file: a row must never be lost
                last = e
                attempt += 1
                logger.warning("Write attempt {} failed: {}", attempt, e)
                threading.Event().wait(self.retry_delay)
        raise PermissionError(str(last))

    # ---------------------------------------------------------------- generic rows
    def _write_rows(self, sheet: str, rows: list[dict]) -> None:
        """Add rows to the end of a sheet in orders.xlsx (values placed by column name)."""
        self._ensure_workbook()
        wb = load_workbook(self.orders_path)
        ws = self._sheet(wb, sheet)
        cols = self._columns(ws)
        for r in rows:
            row_idx = ws.max_row + 1
            for key, value in r.items():
                if key in cols:
                    ws.cell(row_idx, cols[key], _safe_cell(value))
        self._atomic_save(wb)

    def append(self, sheet: str, rows: list[dict]) -> SaveResult:
        """Append rows to a sheet; falls back to `<sheet>_pending.csv` if the workbook is locked."""
        with self._lock:
            try:
                self._with_retries(lambda: self._write_rows(sheet, rows))
                return SaveResult("", 0.0, self.orders_path)
            except PermissionError as e:
                path = self.pending_path(sheet)
                self._append_csv(path, SHEETS[sheet], rows)
                warning = f"{self.orders_path.name} is locked (open in Excel?). Saved to {path.name} instead."
                logger.error("{} ({})", warning, e)
                return SaveResult("", 0.0, path, True, warning)

    def read(self, sheet: str) -> list[dict]:
        """All rows of a sheet as dicts (plus rows still waiting in the pending CSV)."""
        rows: list[dict] = []
        with self._lock:
            try:
                self.sync.pull(self.orders_path, max_age=1.0)
            except Exception as e:
                logger.warning("Could not refresh orders.xlsx from S3: {}", e)
            if self.orders_path.exists():
                try:
                    wb = load_workbook(self.orders_path, read_only=True)
                    if sheet in wb.sheetnames:
                        it = wb[sheet].iter_rows(values_only=True)
                        header = next(it, None) or ()
                        for values in it:
                            if values and any(v is not None for v in values):
                                rows.append({h: _unsafe(v) for h, v in zip(header, values) if h})
                    wb.close()
                except Exception as e:
                    logger.warning("Could not read sheet {}: {}", sheet, e)
            pending = self.pending_path(sheet)
            if pending.exists():
                with pending.open(newline="", encoding="utf-8") as f:
                    rows.extend({k: self._restore(k, v) for k, v in r.items()} for r in csv.DictReader(f))
        return rows

    def update(self, sheet: str, match: dict, changes: dict) -> int:
        """Set `changes` on every row whose columns equal `match`. Returns rows changed (or queued)."""
        with self._lock:

            def write() -> int:
                """Change matching rows inside orders.xlsx and save it. Returns how many rows changed."""
                self._ensure_workbook()
                wb = load_workbook(self.orders_path)
                ws = self._sheet(wb, sheet)
                cols = self._columns(ws)
                n = 0
                for row_idx in range(2, ws.max_row + 1):
                    if all(
                        str(_unsafe(ws.cell(row_idx, cols[k]).value) or "") == str(v)
                        for k, v in match.items()
                        if k in cols
                    ):
                        for k, v in changes.items():
                            if k in cols:
                                ws.cell(row_idx, cols[k], _safe_cell(v))
                        n += 1
                if n:
                    self._atomic_save(wb)
                return n

            try:
                n = self._with_retries(write)
            except PermissionError as e:
                logger.error("Update queued, workbook locked: {}", e)
                with self.updates_pending_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"sheet": sheet, "match": match, "changes": changes}) + "\n")
                return 1
            if n == 0:
                n = self._update_pending_csv(sheet, match, changes)
            return n

    def _update_pending_csv(self, sheet: str, match: dict, changes: dict) -> int:
        """Apply the same update to rows still waiting in the backup CSV. Returns rows changed."""
        path = self.pending_path(sheet)
        if not path.exists():
            return 0
        with path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            headers = reader.fieldnames or SHEETS[sheet]
            rows = list(reader)
        n = 0
        for r in rows:
            if all(str(r.get(k, "")) == str(v) for k, v in match.items()):
                r.update({k: v for k, v in changes.items() if k in headers})
                n += 1
        if n:
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=headers)
                w.writeheader()
                w.writerows(rows)
        return n

    # ---------------------------------------------------------------- order ids
    def _existing_ids(self) -> set[str]:
        """All order ids already saved (in the workbook and the backup CSV)."""
        return {str(r["order_id"]) for r in self.read("orders") if r.get("order_id")}

    def next_order_id(self, when: datetime | None = None) -> str:
        """Next free order id for the day, e.g. 'ORD-20261112-0003'."""
        when = when or self.now()
        prefix = f"ORD-{when:%Y%m%d}-"
        nums = [
            int(i[len(prefix):])
            for i in self._existing_ids()
            if i.startswith(prefix) and i[len(prefix):].isdigit()
        ]
        return f"{prefix}{(max(nums) + 1 if nums else 1):04d}"

    # ---------------------------------------------------------------- orders
    def find_by_idempotency_key(self, key: str) -> dict | None:
        """Find an order already saved with this key (used to avoid saving the same order twice)."""
        if not key:
            return None
        for r in self.read("orders"):
            if str(r.get("idempotency_key") or "") == key:
                return r
        return None

    def save_order(self, order: Order) -> SaveResult:
        """Save an order (one row per item) and give it a new order id.

        If the same order was already saved (same idempotency key), returns the existing one instead.
        """
        if not order.lines:
            raise ValueError("Order has no items")
        preset_id = order.order_id

        def rows_for(order_id: str) -> list[dict]:
            return [
                {
                    "order_id": order_id,
                    "timestamp": order.timestamp,
                    "customer_name": order.customer_name,
                    "phone": order.phone,
                    "product_id": line.product_id,
                    "product_name": line.product_name,
                    "options": line.options,
                    "quantity": line.quantity,
                    "unit_price": line.unit_price,
                    "line_total": line.line_total,
                    "subtotal": order.subtotal,
                    "delivery_charge": order.delivery_charge,
                    "order_total": order.total,
                    "fulfilment": order.fulfilment,
                    "address_or_pickup_time": order.address_or_pickup_time,
                    "payment_method": order.payment_method,
                    "notes": order.notes,
                    "eta": order.eta,
                    "call_id": order.call_id,
                    "idempotency_key": order.idempotency_key,
                    "status": order.status,
                }
                for line in order.lines
            ]

        def write() -> SaveResult:
            """Check for a duplicate, pick the next id and add the rows - all on the newest workbook,
            so a retry after someone else's save (another call / Lambda instance) picks a fresh id."""
            existing = self.find_by_idempotency_key(order.idempotency_key)
            if existing:  # a retried request must never create a second order
                logger.warning("Duplicate save ignored for key {}", order.idempotency_key)
                return SaveResult(
                    str(existing["order_id"]), float(existing.get("order_total") or 0), self.orders_path, duplicate=True
                )
            now = self.now()
            order.order_id = preset_id or self.next_order_id(now)
            order.timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
            self._write_rows("orders", rows_for(order.order_id))
            return SaveResult(order.order_id, order.total, self.orders_path)

        with self._lock:
            try:
                res = self._with_retries(write)
            except PermissionError as e:
                if not order.order_id:
                    order.order_id = self.next_order_id(self.now())
                order.timestamp = order.timestamp or self.stamp()
                path = self.pending_path("orders")
                self._append_csv(path, SHEETS["orders"], rows_for(order.order_id))
                warning = (f"{self.orders_path.name} is locked (open in Excel?). "
                           f"Order {order.order_id} saved to {path.name} instead.")
                logger.error("{} ({})", warning, e)
                return SaveResult(order.order_id, order.total, path, True, warning)
            if not res.duplicate:
                logger.info("Saved order {} ({} lines)", order.order_id, len(order.lines))
            return res

    def find_order(self, order_number: str, phone: str) -> dict | None:
        """Find an order by its number (full id or the spoken last digits) AND the phone it was placed with.

        The phone must match, so a caller can never see or change someone else's order.
        """
        digits = re.sub(r"\D", "", str(order_number or ""))
        if not digits or not phone:
            return None
        def key(p) -> str:
            d = re.sub(r"\D", "", str(p or ""))
            return d[-10:] if len(d) >= 10 else d

        rows = [r for r in self.read("orders") if key(r.get("phone")) == key(phone) and r.get("order_id")]
        matches: dict[str, list[dict]] = {}
        for r in rows:
            oid = str(r["order_id"])
            oid_digits = re.sub(r"\D", "", oid)
            seq = oid.rsplit("-", 1)[-1]
            if oid_digits == digits or (len(digits) <= 4 and int(seq or 0) == int(digits)):
                matches.setdefault(oid, []).append(r)
        if not matches:
            return None
        oid = max(matches)  # most recent date wins when only the short number was given
        lines = matches[oid]
        first = lines[0]
        return {
            "order_id": oid,
            "customer_name": first.get("customer_name"),
            "phone": first.get("phone"),
            "status": first.get("status") or "",
            "order_total": float(first.get("order_total") or 0),
            "lines": [
                {
                    "product_id": l.get("product_id"),
                    "product_name": l.get("product_name"),
                    "quantity": int(l.get("quantity") or 0),
                }
                for l in lines
            ],
        }

    def set_order_status(self, order_id: str, status: str) -> int:
        """Change the status of an order, e.g. to 'Dispatched'."""
        return self.update("orders", {"order_id": order_id}, {"status": status})

    # ---------------------------------------------------------------- callbacks / calls / escalations / email
    def save_callback(self, name: str, phone: str, reason: str, call_id: str = "", escalation_code: str = "") -> SaveResult:
        """Save a 'please call me back' request to the callbacks sheet."""
        row = {
            "timestamp": self.stamp(),
            "name": name,
            "phone": phone,
            "reason": reason,
            "status": "pending",
            "call_id": call_id,
            "escalation_code": escalation_code,
        }
        res = self.append("callbacks", [row])
        if res.fallback:
            res.warning = f"{self.orders_path.name} locked; callback saved to {res.saved_to.name}."
        return res

    def save_call(self, row: dict) -> SaveResult:
        """Save a summary row for one phone call to the calls sheet."""
        return self.append("calls", [row])

    def save_escalation(self, row: dict) -> SaveResult:
        """Save an escalation (problem handed to a human) with status 'Open'."""
        row = {"timestamp": self.stamp(), "status": "Open", **row}
        return self.append("escalations", [row])

    def update_escalation(self, escalation_id: str, changes: dict) -> int:
        """Change fields of an existing escalation."""
        return self.update("escalations", {"escalation_id": escalation_id}, changes)

    def log_email(self, row: dict) -> SaveResult:
        """Record that an email was sent (or failed) in the email_log sheet."""
        return self.append("email_log", [{"timestamp": self.stamp(), **row}])

    def delete_customer_data(self, phone: str) -> int:
        """Anonymise a customer's personal data on request (orders are kept for the accounts)."""
        n = 0
        for sheet, name_col, phone_col in (
            ("orders", "customer_name", "phone"),
            ("callbacks", "name", "phone"),
            ("calls", None, "caller_number"),
            ("escalations", None, "caller_number"),
        ):
            changes = {phone_col: "deleted"}
            if name_col:
                changes[name_col] = "deleted"
            if sheet == "orders":
                changes["address_or_pickup_time"] = "deleted"
            n += self.update(sheet, {phone_col: phone}, changes)
        return n

    # ---------------------------------------------------------------- recovery
    def flush_pending(self) -> int:
        """Move rows/updates that fell back to CSV/JSONL into orders.xlsx. Returns rows moved."""
        moved = 0
        with self._lock:
            for sheet in SHEETS:
                path = self.pending_path(sheet)
                if not path.exists():
                    continue
                with path.open(newline="", encoding="utf-8") as f:
                    rows = [{k: self._restore(k, v) for k, v in r.items()} for r in csv.DictReader(f)]

                def write() -> None:
                    """Copy this sheet's backup CSV rows into orders.xlsx, skipping orders already there."""
                    self._ensure_workbook()
                    wb = load_workbook(self.orders_path)
                    ws = self._sheet(wb, sheet)
                    cols = self._columns(ws)
                    done = (
                        {str(r[0]) for r in ws.iter_rows(min_row=2, max_col=1, values_only=True)}
                        if sheet == "orders"
                        else set()
                    )
                    for row in rows:
                        if sheet == "orders" and str(row.get("order_id")) in done:
                            continue
                        row_idx = ws.max_row + 1
                        for k, v in row.items():
                            if k in cols and v not in ("", None):
                                ws.cell(row_idx, cols[k], _safe_cell(v))
                    self._atomic_save(wb)

                try:
                    self._with_retries(write)
                except PermissionError as e:
                    logger.warning("Pending rows stay in {} for now: {}", path.name, e)
                    continue
                path.unlink()
                moved += len(rows)
            upath = self.updates_pending_path
            if upath.exists() and not self.excel_lock_file_present():
                updates = [json.loads(l) for l in upath.read_text(encoding="utf-8").splitlines() if l.strip()]
                upath.unlink()
                for u in updates:
                    self.update(u["sheet"], u["match"], u["changes"])
        return moved

    @staticmethod
    def _restore(header: str, value):
        """Turn text from a CSV back into a number for numeric columns (e.g. '3' -> 3)."""
        conv = _NUMERIC.get(header)
        if conv and value not in ("", None):
            try:
                return conv(float(value)) if conv is int else conv(value)
            except (TypeError, ValueError):
                return value
        return value

    @staticmethod
    def _append_csv(path: Path, headers: list[str], rows: list[dict]) -> None:
        """Add rows to a CSV file, writing the header first if the file is new."""
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerows(rows)
