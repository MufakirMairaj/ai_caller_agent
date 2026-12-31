"""Turn numbers into the exact words Sara should say (so the LLM never converts them)."""

from __future__ import annotations

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
         "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def _under_1000(n: int) -> str:
    """Write a number below 1000 in words, e.g. 245 -> 'two hundred forty-five'."""
    parts = []
    if n >= 100:
        parts.append(f"{_ONES[n // 100]} hundred")
        n %= 100
    if n >= 20:
        parts.append(_TENS[n // 10] + (f"-{_ONES[n % 10]}" if n % 10 else ""))
    elif n or not parts:
        parts.append(_ONES[n])
    return " ".join(parts)


def number_to_words(n: int) -> str:
    """2450 -> 'two thousand four hundred fifty'. Supports up to 999,999,999."""
    n = int(round(n))
    if n < 0:
        return "minus " + number_to_words(-n)
    if n < 1000:
        return _under_1000(n)
    parts = []
    for value, word in ((1_000_000, "million"), (1000, "thousand")):
        if n >= value:
            parts.append(f"{number_to_words(n // value)} {word}")
            n %= value
    if n:
        parts.append(_under_1000(n))
    return " ".join(parts)


def number_to_words_lakh(n: int) -> str:
    """South Asian grouping: 429999 -> 'four lakh twenty-nine thousand nine hundred ninety-nine'."""
    n = int(round(n))
    if n < 100_000:
        return number_to_words(n)
    parts = []
    for value, word in ((10_000_000, "crore"), (100_000, "lakh"), (1000, "thousand")):
        if n >= value:
            parts.append(f"{number_to_words_lakh(n // value) if value == 10_000_000 else number_to_words(n // value)} {word}")
            n %= value
    if n:
        parts.append(_under_1000(n))
    return " ".join(parts)


def round_for_speech(n: int) -> int:
    """Round so a price is quick to say: 329,999 -> 330,000; 4,999 -> 5,000; 165 stays 165."""
    if n < 1000:
        return n
    step = 10 if n < 10_000 else 100 if n < 100_000 else 1000 if n < 10_000_000 else 100_000
    return (n + step // 2) // step * step  # halves round up


def money_words(amount: float, currency: str = "PKR", exact: bool = False) -> str:
    """Price in words. Rounded for speech unless `exact`; 'about' is added only when
    rounding changes the amount by more than 0.2% (329,999 is simply 'three lakh thirty thousand')."""
    whole = int(round(amount))
    prefix = ""
    if not exact:
        rounded = round_for_speech(whole)
        if abs(rounded - whole) > whole * 0.002:
            prefix = "about "
        whole = rounded
    unit = {"PKR": "rupees", "INR": "rupees", "USD": "dollars", "EUR": "euros", "GBP": "pounds"}.get(
        currency.upper(), currency
    )
    if whole == 1 and unit.endswith("s"):
        unit = unit[:-1]
    words = number_to_words_lakh(whole) if currency.upper() in ("PKR", "INR") else number_to_words(whole)
    return f"{prefix}{words} {unit}"


def digits_words(s: str) -> str:
    """'0300 1234' -> 'zero three zero zero, one two three four' (grouped for clarity)."""
    digits = [c for c in s if c.isdigit()]
    words = [_ONES[int(d)] for d in digits]
    groups = [" ".join(words[i:i + 4]) for i in range(0, len(words), 4)]
    return ", ".join(groups)
