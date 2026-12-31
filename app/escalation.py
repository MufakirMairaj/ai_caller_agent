"""Escalation triggers E1-E10. Detection is in code (plus the LLM's `escalate_to_human` tool for E3/E4/E7).

Every threshold comes from settings (.env), never hard-coded. The monitor only *detects*; the call
session decides what to do (tell the caller, transfer to the owner, take a callback, email the owner).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, time
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

REASONS = {
    "E1": "Low speech-recognition confidence",
    "E2": "Repeated misunderstanding",
    "E3": "Caller asked for a person",
    "E4": "Out of scope (complaint, refund, billing, legal or safety)",
    "E5": "Knowledge gap: no answer in the store documents",
    "E6": "Unknown or unavailable items requested repeatedly",
    "E7": "Caller angry or abusive",
    "E8": "Large or unusual order",
    "E9": "Silence or poor line",
    "E10": "System fault",
}

# One sentence to the caller for each trigger (ES-1).
CALLER_LINES = {
    "E1": "I'm having trouble hearing you clearly, so let me connect you to a member of our team.",
    "E2": "I'm sorry I keep missing that. Let me connect you to a member of our team.",
    "E3": "Of course, let me connect you to a member of our team now.",
    "E4": "That's something our owner needs to handle personally, so let me connect you now.",
    "E5": "I don't have that information, so let me connect you to someone who does.",
    "E6": "Let me connect you to our owner, who can check other options for you.",
    "E7": "I'm sorry for the trouble. Let me connect you to our owner right away.",
    "E8": "For an order this size, let me connect you to our owner to finalise it.",
    "E9": "The line seems very quiet, so let me connect you to a member of our team.",
    "E10": "I'm sorry, our system is having trouble, so let me connect you to a member of our team.",
}

_PERSON = re.compile(
    r"\b(operator|human( being)?|real person|representative|customer (service|care|support)|"
    r"(talk|speak|connect|transfer|put)\s+(me\s+)?(to|with|through to)\s+(a|an|the|some|your)?\s*"
    r"(person|someone|somebody|human|manager|owner|staff|agent|representative|supervisor|boss|real person)|"
    r"someone real|a real human)\b",
    re.I,
)
_ARE_YOU_HUMAN = re.compile(r"\bare you (a |an )?(real|human|person|robot|bot|ai|computer)", re.I)
_OUT_OF_SCOPE = re.compile(
    r"\b(complain(t|ts|ing)?|(want|need|get|give|demand|where is|issue)\b[\w\s]{0,15}\brefund|money back|"
    r"billing (dispute|issue|problem|error)|overcharg\w*|charged (me )?twice|double charged|"
    r"lawyer|legal action|sue\b|suing|court|police|fraud|scam(med)?|chargeback|"
    r"(caught|catch|on) fire|explod\w*|electric shock|injur\w*|burn(ed|t)? (me|my|his|her)|unsafe|dangerous)\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"\b(idiot|stupid|useless|ridiculous|nonsense|rubbish|pathetic|incompetent|worst|terrible service|"
    r"shut up|damn|hell|fuck\w*|shit\w*|bloody|bastard|crap|angry|furious|fed up|sick of|waste of (my )?time|"
    r"bakwas|pagal|ullu|ghatiya|bewakoof)\b",
    re.I,
)
_NO_INFO = re.compile(
    r"\b(don'?t|do not|didn'?t) (have|see|find) (any |that |the |this )?(info|information|details)\b"
    r"|\bno (info|information|details) (about|on)\b|\b(isn'?t|is not|not) mentioned\b",
    re.I,
)
# What detail the agent is asking for (E2 counts re-asks of the same detail).
_DETAILS = [
    ("repeat", re.compile(r"didn'?t (catch|get|hear)|say (that|it) again|repeat|come again|pardon", re.I)),
    ("phone", re.compile(r"\b(phone|mobile|contact)\b|(?<!order )\bnumber\b(?! of)", re.I)),
    ("name", re.compile(r"\b(your )?(full )?name\b|spell", re.I)),
    ("address", re.compile(r"\baddress|where (should|shall|do) we deliver|location", re.I)),
    ("payment", re.compile(r"\b(pay|payment)\b", re.I)),
    ("item", re.compile(r"\bwhich (one|model|product)|what (would you like|can i get)|which (size|colou?r)", re.I)),
]


# A request for a detail that isn't phrased as a question ("I need your full name to place the order.").
_REQUEST = re.compile(
    r"\b(i (still |really )?need|i('ll| will) need|we need|please (tell|give|share|provide|spell|say|confirm)|"
    r"could you (please )?(tell|give|spell|share)|may i (have|get))\b", re.I)


@dataclass
class Trigger:
    code: str
    detail: str = ""

    @property
    def reason(self) -> str:
        return REASONS[self.code]


@dataclass
class EscalationMonitor:
    s: object  # app.config.Settings
    low_conf_streak: int = 0
    negative_turns: int = 0
    kb_misses: int = 0
    unknown_items: int = 0
    silences: int = 0
    tool_faults: int = 0
    asks: dict[str, int] = field(default_factory=dict)
    confidences: list[float] = field(default_factory=list)
    _last_agent_questions: list[str] = field(default_factory=list)

    # ---------------------------------------------------------------- caller side
    def on_caller_turn(self, text: str, confidence: float | None) -> Trigger | None:
        self.silences = 0
        if confidence is not None:
            self.confidences.append(confidence)
            if confidence < self.s.esc_low_confidence:
                self.low_conf_streak += 1
                if self.low_conf_streak >= self.s.esc_low_confidence_turns:
                    return Trigger("E1", f"confidence {confidence:.2f} on {self.low_conf_streak} turns in a row")
            else:
                self.low_conf_streak = 0
        t = text or ""
        if _PERSON.search(t) and not _ARE_YOU_HUMAN.search(t):
            return Trigger("E3", f'caller said "{t[:120]}"')
        if _OUT_OF_SCOPE.search(t):
            return Trigger("E4", f'caller said "{t[:120]}"')
        if _NEGATIVE.search(t):
            self.negative_turns += 1
            if self.negative_turns >= self.s.esc_negative_turns:
                return Trigger("E7", f'{self.negative_turns} angry/abusive turns, last: "{t[:120]}"')
        return None

    def on_silence(self) -> Trigger | None:
        """No intelligible speech for the silence timeout (E9)."""
        self.silences += 1
        if self.silences >= self.s.esc_silence_count:
            return Trigger("E9", f"no intelligible speech {self.silences} times")
        return None

    # ---------------------------------------------------------------- agent side
    def on_agent_reply(self, text: str) -> Trigger | None:
        """Count re-asks of the same detail (E2).

        Counted: question sentences ("What name should I put on the order?") and explicit requests that are not
        phrased as questions ("I need your full name to place the order."). Read-backs ("I have your number as
        ...") are not requests. One reply counts at most once per detail.
        """
        questions = []
        for chunk in re.split(r"(?<=\?)", text or ""):
            chunk = chunk.strip()
            if chunk.endswith("?"):
                # only the question sentence itself, not a read-back that comes before it
                questions.append(re.split(r"(?<=[.!])\s+", chunk)[-1])
        requests = [s for s in re.split(r"(?<=[.!])\s+", text or "") if not s.strip().endswith("?")
                    and _REQUEST.search(s)]
        seen: set[str] = set()
        for q in questions + requests:
            for name, rx in _DETAILS:
                if rx.search(q):
                    if name in seen:
                        break
                    seen.add(name)
                    self.asks[name] = self.asks.get(name, 0) + 1
                    if self.asks[name] > self.s.esc_repeat_asks:  # first ask + N re-asks
                        return Trigger("E2", f"asked for {name} {self.asks[name]} times")
                    break
            else:
                if q in requests:
                    continue
                # Same question repeated word for word also counts as a re-ask.
                if any(fuzz.ratio(q.lower(), prev.lower()) > 90 for prev in self._last_agent_questions):
                    self.asks["same question"] = self.asks.get("same question", 0) + 1
                    if self.asks["same question"] >= self.s.esc_repeat_asks:
                        return Trigger("E2", f'repeated question "{q[:80]}"')
                self._last_agent_questions.append(q)
        return None

    def on_knowledge_gap_reply(self, text: str) -> Trigger | None:
        """The agent told the caller it doesn't have the information (counts toward E5 like a search miss)."""
        if _NO_INFO.search(text or ""):
            self.kb_misses += 1
            if self.kb_misses >= self.s.esc_kb_misses:
                return Trigger("E5", f"no answer available {self.kb_misses} times")
        return None

    def on_didnt_catch(self) -> Trigger | None:
        self.asks["repeat"] = self.asks.get("repeat", 0) + 1
        if self.asks["repeat"] > self.s.esc_repeat_asks:
            return Trigger("E2", f"asked caller to repeat {self.asks['repeat']} times")
        return None

    # ---------------------------------------------------------------- tools
    def on_tool_result(self, name: str, args: dict, result: dict, ctx) -> Trigger | None:
        err = str(result.get("error", ""))
        if err.startswith("Internal error"):
            self.tool_faults += 1
            if self.tool_faults >= 2:
                return Trigger("E10", f"{name} failed: {err[:120]}")
        if name == "search_knowledge" and result.get("found") is False:
            self.kb_misses += 1
            if self.kb_misses >= self.s.esc_kb_misses:
                return Trigger("E5", f'no answer found {self.kb_misses} times, last: "{args.get("question", "")[:100]}"')
        unknown = (
            (name == "search_products" and result.get("found") is False)
            or (name == "add_to_cart" and ("out of stock" in err or "No product" in err))
            or (name == "search_products" and result.get("found") and not any(r.get("in_stock") for r in result.get("results", [])))
        )
        if unknown:
            self.unknown_items += 1
            if self.unknown_items >= self.s.esc_unknown_items:
                return Trigger("E6", f'{self.unknown_items} unknown/unavailable items, last: "{args.get("query") or args.get("product_id", "")}"')
        if name in ("add_to_cart", "get_order_summary") and result.get("ok"):
            big = [l for l in ctx.cart.lines.values() if l.quantity > self.s.esc_max_item_quantity]
            total = float(result.get("order_total") or ctx.cart.total)
            if big:
                return Trigger("E8", f"{big[0].quantity} x {big[0].name} (limit {self.s.esc_max_item_quantity})")
            if total > self.s.esc_max_order_value:
                return Trigger("E8", f"order value {total:,.0f} (limit {self.s.esc_max_order_value:,.0f})")
        return None

    @property
    def avg_confidence(self) -> float | None:
        return round(sum(self.confidences) / len(self.confidences), 3) if self.confidences else None


def owner_number_now(s, now: datetime | None = None) -> tuple[str, str]:
    """(number to transfer to, label). Owner inside availability hours, else the backup number (ES-4)."""
    now = now or datetime.now(ZoneInfo(s.timezone))
    owner_ok = bool(s.owner_phone)
    if owner_ok and s.owner_days.strip():
        days = {d.strip().lower()[:3] for d in s.owner_days.split(",") if d.strip()}
        owner_ok = now.strftime("%a").lower()[:3] in days
    if owner_ok and s.owner_hours.strip():
        try:
            start, end = (time.fromisoformat(x.strip()) for x in s.owner_hours.split("-"))
            owner_ok = start <= now.time() <= end
        except ValueError:
            pass
    if owner_ok:
        return s.owner_phone, "owner"
    if s.backup_phone:
        return s.backup_phone, "backup"
    return "", "none"
