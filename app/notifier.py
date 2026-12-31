"""Owner emails (orders, escalations, callbacks, cancellations). For now they are printed, not sent.

Emails are sent from a background thread so a slow mail server never delays the call. Failed
sends are retried with back-off; every final result (sent / failed / skipped) is written to the
`email_log` sheet with the number of attempts, the error and the seconds from event to delivery.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Callable

from loguru import logger

BACKOFF_SEC = [0, 2, 5, 10, 20]


@dataclass
class EmailJob:
    kind: str
    subject: str
    body: str
    recipient: str
    ref: str = ""
    created: float = field(default_factory=time.monotonic)


def console_sender(s) -> Callable[[EmailMessage], None]:
    """For now emails are only printed to the terminal (real sending comes later, see smtp_sender below)."""

    def send(msg: EmailMessage) -> None:
        line = "=" * 70
        print(f"\n{line}\nEMAIL (not sent, printed only)\nFrom: {msg['From']}\nTo: {msg['To']}\n"
              f"Subject: {msg['Subject']}\n{'-' * 70}\n{msg.get_content().rstrip()}\n{line}\n", flush=True)

    return send


# TODO: real email sending, to be set up at the end.
# import smtplib
# import ssl
#
# def smtp_sender(s) -> Callable[[EmailMessage], None]:
#     """Send one message with the SMTP settings (STARTTLS on 587, or SSL on 465)."""
#
#     def send(msg: EmailMessage) -> None:
#         ctx = ssl.create_default_context()
#         if s.smtp_ssl:
#             with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=15) as smtp:
#                 if s.smtp_user:
#                     smtp.login(s.smtp_user, s.smtp_password)
#                 smtp.send_message(msg)
#         else:
#             with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
#                 if s.smtp_starttls:
#                     smtp.starttls(context=ctx)
#                 if s.smtp_user:
#                     smtp.login(s.smtp_user, s.smtp_password)
#                 smtp.send_message(msg)
#
#     return send


def make_sender(s) -> Callable[[EmailMessage], None]:
    return console_sender(s)  # later: smtp_sender(s)


class EmailNotifier:
    def __init__(self, settings, store, sender: Callable[[EmailMessage], None] | None = None) -> None:
        self.s = settings
        self.store = store
        # Printing needs no settings. Later, with SMTP: bool(settings.smtp_host and settings.owner_email)
        self.configured = True
        self.sender = sender or make_sender(settings)
        self._q: queue.Queue[EmailJob | None] = queue.Queue()
        self._backoff = BACKOFF_SEC
        self._thread = threading.Thread(target=self._run, name="email", daemon=True)
        self._thread.start()

    # ---------------------------------------------------------------- public
    def send(self, kind: str, subject: str, body: str, ref: str = "", recipient: str = "") -> None:
        self._q.put(EmailJob(kind, subject, body, recipient or self.s.owner_email, ref))

    def flush(self, timeout: float = 30.0) -> bool:
        """Wait until queued emails are done (tests and shutdown)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        self.flush(10)
        self._q.put(None)

    # ---------------------------------------------------------------- worker
    def _run(self) -> None:
        while True:
            job = self._q.get()
            try:
                if job is None:
                    return
                self._deliver(job)
            except Exception:  # the worker must never die
                logger.exception("Email worker error")
            finally:
                self._q.task_done()

    def _deliver(self, job: EmailJob) -> None:
        if not self.configured:
            self._log(job, "skipped", 0, "email not configured (SMTP_HOST, OWNER_EMAIL)")
            return
        msg = EmailMessage()
        msg["Subject"] = job.subject
        msg["From"] = self.s.email_from or self.s.smtp_user or "ai-caller"
        msg["To"] = job.recipient
        msg.set_content(job.body)
        error = ""
        attempts = max(1, self.s.email_max_attempts)
        for attempt in range(1, attempts + 1):
            delay = self._backoff[min(attempt - 1, len(self._backoff) - 1)]
            if delay:
                time.sleep(delay)
            try:
                self.sender(msg)
                self._log(job, "sent", attempt, "")
                return
            except Exception as e:
                error = f"{type(e).__name__}: {e}"[:300]
                logger.warning("Email '{}' attempt {} failed: {}", job.subject, attempt, error)
        self._log(job, "failed", attempts, error)

    def _log(self, job: EmailJob, status: str, attempts: int, error: str) -> None:
        try:
            self.store.log_email(
                {
                    "type": job.kind,
                    "recipient": job.recipient,
                    "subject": job.subject,
                    "status": status,
                    "attempts": attempts,
                    "error": error,
                    "seconds_to_send": round(time.monotonic() - job.created, 2),
                    "ref": job.ref,
                }
            )
        except Exception:
            logger.exception("Could not write email_log")

    # ---------------------------------------------------------------- messages
    def _money(self, v: float) -> str:
        return f"{self.s.currency} {v:,.0f}"

    def order_confirmed(self, order, order_id: str, saved_to: str = "", transcript: str = "") -> None:
        lines = "\n".join(
            f"  {l.quantity} x {l.product_name}" + (f" ({l.options})" if l.options else "")
            + f"  @ {self._money(l.unit_price)} = {self._money(l.line_total)}"
            for l in order.lines
        )
        where = "Delivery address" if order.fulfilment == "delivery" else "Pickup time"
        body = (
            f"New phone order {order_id}\n\n"
            f"Customer: {order.customer_name}\nPhone: {order.phone}\n\n"
            f"Items:\n{lines}\n\n"
            f"Subtotal: {self._money(order.subtotal)}\n"
            f"Delivery charge: {self._money(order.delivery_charge)}\n"
            f"TOTAL: {self._money(order.total)}\n\n"
            f"Fulfilment: {order.fulfilment}\n{where}: {order.address_or_pickup_time}\n"
            f"Promised: {order.eta}\n"
            f"Payment method: {order.payment_method}\n"
            f"Notes: {order.notes or '-'}\n\n"
            f"Open the orders sheet: {saved_to or self.store.orders_path}\n"
            + (f"Call transcript: {transcript}\n" if transcript else "")
        )
        self.send("order", f"[{self.s.store_name}] New order {order_id} - {self._money(order.total)}", body, order_id)

    def escalation(self, esc: dict) -> None:
        body = (
            f"A call needs your attention.\n\n"
            f"Reason: {esc['reason_code']} - {esc['reason']}\n"
            f"Summary: {esc['summary']}\n"
            f"Caller number: {esc.get('caller_number') or 'unknown'}\n"
            f"Transfer: {esc.get('transferred_to') or 'not attempted'}\n"
            f"Call id: {esc.get('call_id')}\n\n"
            f"See the 'escalations' sheet in {self.store.orders_path}."
        )
        self.send("escalation", f"[{self.s.store_name}] Escalation {esc['reason_code']}: {esc['reason']}", body,
                  esc.get("escalation_id", ""))

    def callback_required(self, esc: dict, name: str, phone: str, request: str) -> None:
        body = (
            f"The transfer was not answered. Please call this customer back.\n\n"
            f"Name: {name or 'not given'}\nPhone: {phone or esc.get('caller_number') or 'unknown'}\n"
            f"Request: {request or esc.get('summary', '')}\n"
            f"Reason: {esc['reason_code']} - {esc['reason']}\n"
            f"Call id: {esc.get('call_id')}"
        )
        self.send("callback", f"[{self.s.store_name}] Callback required: {name or phone or esc.get('caller_number')}",
                  body, esc.get("escalation_id", ""))

    def order_cancelled(self, order: dict) -> None:
        body = (
            f"Order {order['order_id']} was cancelled by the customer on the phone.\n\n"
            f"Customer: {order.get('customer_name')}\nPhone: {order.get('phone')}\n"
            f"Total: {self._money(float(order.get('order_total') or 0))}\nStock has been restored."
        )
        self.send("cancellation", f"[{self.s.store_name}] Order {order['order_id']} cancelled", body, order["order_id"])

    def capacity_callback(self, caller: str, call_id: str) -> None:
        body = f"All lines were busy. Please call back {caller or 'unknown number'} (call id {call_id})."
        self.send("callback", f"[{self.s.store_name}] Missed call (lines busy): {caller}", body, call_id)
