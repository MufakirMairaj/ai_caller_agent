"""Conversation state machine + cart. Enforced in code, not only in the prompt."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from enum import Enum


class CallState(str, Enum):
    GREETING = "GREETING"
    SMALL_TALK = "SMALL_TALK"
    DISCOVERY = "DISCOVERY"
    ORDER_BUILDING = "ORDER_BUILDING"
    COLLECT_DETAILS = "COLLECT_DETAILS"
    CONFIRMATION = "CONFIRMATION"
    SAVED = "SAVED"
    CLOSING = "CLOSING"
    END = "END"


S = CallState
# The customer can always go back to DISCOVERY / ORDER_BUILDING (until the call ends).
ALLOWED: dict[CallState, set[CallState]] = {
    S.GREETING: {S.SMALL_TALK, S.DISCOVERY, S.ORDER_BUILDING, S.CLOSING},
    S.SMALL_TALK: {S.DISCOVERY, S.ORDER_BUILDING, S.CLOSING},
    S.DISCOVERY: {S.ORDER_BUILDING, S.COLLECT_DETAILS, S.CLOSING},
    S.ORDER_BUILDING: {S.DISCOVERY, S.COLLECT_DETAILS, S.CONFIRMATION, S.CLOSING},
    S.COLLECT_DETAILS: {S.DISCOVERY, S.ORDER_BUILDING, S.CONFIRMATION, S.CLOSING},
    S.CONFIRMATION: {S.DISCOVERY, S.ORDER_BUILDING, S.COLLECT_DETAILS, S.SAVED, S.CLOSING},
    S.SAVED: {S.DISCOVERY, S.ORDER_BUILDING, S.CLOSING},
    S.CLOSING: {S.END, S.DISCOVERY, S.ORDER_BUILDING},
    S.END: set(),
}


class InvalidTransition(RuntimeError):
    pass


@dataclass
class CartLine:
    product_id: str
    name: str
    unit_price: float
    quantity: int
    options: str = ""

    @property
    def line_total(self) -> float:
        """Price for this line: unit price x quantity."""
        return round(self.unit_price * self.quantity, 2)


@dataclass
class Cart:
    lines: dict[str, CartLine] = field(default_factory=dict)

    def set(self, product_id: str, name: str, unit_price: float, quantity: int, options: str = "") -> None:
        """Put a product in the cart with this quantity (0 or less removes it)."""
        if quantity <= 0:
            self.lines.pop(product_id, None)
        else:
            self.lines[product_id] = CartLine(product_id, name, unit_price, quantity, options)

    def remove(self, product_id: str) -> bool:
        """Remove a product from the cart. Returns True if it was there."""
        return self.lines.pop(product_id, None) is not None

    def clear(self) -> None:
        """Empty the cart."""
        self.lines.clear()

    @property
    def total(self) -> float:
        """Total price of everything in the cart."""
        return round(sum(l.line_total for l in self.lines.values()), 2)

    @property
    def item_count(self) -> int:
        """Total number of items (adds up the quantities)."""
        return sum(l.quantity for l in self.lines.values())

    def is_empty(self) -> bool:
        """True if the cart has nothing in it."""
        return not self.lines

    def signature(self) -> tuple:
        """A fingerprint of the cart contents, used to detect if the cart changed."""
        return tuple(sorted((pid, l.quantity, l.options) for pid, l in self.lines.items()))

    def summary(self, currency: str = "PKR") -> str:
        """One-line text description of the cart for the AI, e.g. '2 x iPhone 15 (P005) @ ... = ...'."""
        if not self.lines:
            return "empty"
        parts = [
            f"{l.quantity} x {l.name} ({l.product_id})" + (f" [{l.options}]" if l.options else "")
            + f" @ {l.unit_price:g} = {l.line_total:g}"
            for l in self.lines.values()
        ]
        return "; ".join(parts) + f"; items subtotal {self.total:g} {currency}"


# --------------------------------------------------------------------- yes / no
_NEGATIVE = re.compile(
    r"\b(no|nope|nah|not|don'?t|do not|wait|hold on|change|cancel|stop|actually|but|"
    r"instead|remove|add|wrong|incorrect|nahi|nahin)\b",
    re.I,
)
_AFFIRMATIVE = re.compile(
    r"\b(yes|yeah|yea|yep|yup|sure|ok|okay|confirm|confirmed|correct|right|"
    r"go ahead|please do|do it|absolutely|definitely|of course|perfect|that'?s right|"
    r"sounds good|haan|han|ji|theek)\b",
    re.I,
)


def is_affirmative(text: str) -> bool:
    """Conservative 'clear yes' check used to gate place_order."""
    t = (text or "").strip().lower()
    if not t or _NEGATIVE.search(t):
        return False
    return bool(_AFFIRMATIVE.search(t))


# --------------------------------------------------------------------- machine
@dataclass
class CallContext:
    state: CallState = CallState.GREETING
    cart: Cart = field(default_factory=Cart)
    customer_name: str = ""
    phone: str = ""
    # Telephony
    call_id: str = ""
    idempotency_key: str = field(default_factory=lambda: uuid.uuid4().hex)  # one order per call session
    caller_number: str = ""  # caller ID from the phone network, confirmed verbally before use
    # Delivery details
    fulfilment: str = ""  # delivery | pickup
    address_or_pickup_time: str = ""
    payment_method: str = ""
    notes: str = ""
    # Cancelling an earlier order: (order_id, user turn when it was read back)
    pending_cancel: tuple[str, int] | None = None
    cancelled_orders: list[str] = field(default_factory=list)
    escalations: list[str] = field(default_factory=list)
    # Confirmation gating
    confirmation_signature: tuple | None = None  # cart+details read back to the customer
    customer_confirmed: bool = False
    last_user_text: str = ""
    user_turns: int = 0
    order_ids: list[str] = field(default_factory=list)
    end_requested: bool = False
    end_reason: str = ""
    history: list[CallState] = field(default_factory=list)

    # -------------------------------------------------------------- transitions
    def go(self, new: CallState) -> None:
        """Move to a new conversation step. Raises InvalidTransition if that move isn't allowed."""
        if new == self.state:
            return
        if new not in ALLOWED[self.state]:
            raise InvalidTransition(f"{self.state.value} -> {new.value} not allowed")
        self.history.append(self.state)
        self.state = new

    def try_go(self, new: CallState) -> bool:
        """Like `go`, but returns False instead of raising if the move isn't allowed."""
        try:
            self.go(new)
            return True
        except InvalidTransition:
            return False

    # -------------------------------------------------------------- events
    def on_user_utterance(self, text: str) -> None:
        """Update the state after the caller speaks.

        This is the ONLY place a 'yes' to the order summary is accepted as confirmation.
        """
        self.last_user_text = text
        self.user_turns += 1
        if self.state == S.GREETING:
            self.go(S.SMALL_TALK)
        elif self.state == S.SMALL_TALK and self.user_turns >= 2:
            self.go(S.DISCOVERY)
        elif self.state == S.CONFIRMATION:
            # The only place a confirmation can be granted: the caller's next utterance
            # after the order summary was read back.
            self.customer_confirmed = (
                self.confirmation_signature == self.details_signature()
                and is_affirmative(text)
            )

    def details_signature(self) -> tuple:
        """Fingerprint of cart + customer details, used to check nothing changed since the read-back."""
        return (
            self.cart.signature(),
            self.customer_name.strip().lower(),
            self.phone,
            self.fulfilment,
            self.address_or_pickup_time,
            self.payment_method,
            self.notes,
        )

    def on_lookup(self) -> None:
        """A product was looked up: move to the DISCOVERY step if appropriate."""
        if self.state in (S.GREETING, S.SMALL_TALK, S.SAVED):
            self.try_go(S.DISCOVERY)

    def on_cart_changed(self) -> None:
        """The cart changed: cancel any earlier confirmation and move to ORDER_BUILDING."""
        self.invalidate_confirmation()
        if self.state != S.ORDER_BUILDING:
            self.try_go(S.ORDER_BUILDING) or (
                self.try_go(S.DISCOVERY) and self.try_go(S.ORDER_BUILDING)
            )

    def on_details_set(self) -> None:
        """Name/phone were set: cancel any earlier confirmation and move to COLLECT_DETAILS."""
        self.invalidate_confirmation()
        if self.state not in (S.COLLECT_DETAILS,):
            if not self.try_go(S.COLLECT_DETAILS):
                self.try_go(S.DISCOVERY)
                self.try_go(S.COLLECT_DETAILS)

    def on_summary_read(self) -> None:
        """The order summary was read back: move to CONFIRMATION and remember what was read."""
        self.go(S.CONFIRMATION)
        signature = self.details_signature()
        # Re-reading an unchanged order must not cancel a yes the caller already gave.
        if signature != self.confirmation_signature:
            self.customer_confirmed = False
        self.confirmation_signature = signature

    def invalidate_confirmation(self) -> None:
        """Forget any confirmation, so the caller must say yes again."""
        self.confirmation_signature = None
        self.customer_confirmed = False

    def can_place_order(self) -> tuple[bool, str]:
        """Check the order may be saved (summary read, nothing changed, caller said yes).

        Returns (True, '') or (False, reason the AI should follow).
        """
        if self.state != S.CONFIRMATION:
            return False, (
                f"Current step is {self.state.value}. Call get_order_summary, read it back "
                "and get a clear yes before place_order."
            )
        if self.confirmation_signature != self.details_signature():
            return False, "Order changed since the read-back. Call get_order_summary again."
        if not self.customer_confirmed:
            return False, (
                "The caller has not clearly said yes to the read-back yet. "
                "Ask 'Shall I confirm this order?' and wait for a clear yes."
            )
        return True, ""

    def cancel_confirmed(self) -> str | None:
        """Order id the caller has said a clear yes to cancelling, on the turn after the read-back."""
        if not self.pending_cancel:
            return None
        order_id, turn = self.pending_cancel
        # "yes, cancel it" is a yes here ("cancel" only counts as a "no" when confirming a new order).
        said = re.sub(r"\bcancel(led|ling)?\b", "", self.last_user_text, flags=re.I)
        if self.user_turns == turn + 1 and is_affirmative(said):
            return order_id
        return None

    def on_order_saved(self, order_id: str) -> None:
        """An order was saved: record its id, empty the cart and move to SAVED."""
        self.go(S.SAVED)
        self.order_ids.append(order_id)
        self.cart.clear()
        self.invalidate_confirmation()

    def request_end(self, reason: str) -> None:
        """Ask for the call to end (with a reason) and move to CLOSING."""
        self.end_requested = True
        self.end_reason = reason
        self.try_go(S.CLOSING) or (self.try_go(S.DISCOVERY) and self.try_go(S.CLOSING))

    def finish(self) -> None:
        """Final step of every call: make sure the state ends at END."""
        if self.state != S.CLOSING:
            self.request_end(self.end_reason or "ended")
        self.go(S.END)
