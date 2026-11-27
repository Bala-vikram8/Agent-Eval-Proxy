"""Redaction hook shared by the proxy and the eval worker.

The proxy runs it on every trace before the row is written, so stored messages, replies
and tool arguments never carry the values these patterns match. The eval worker runs it
again on the text it hands to the judge, so rows written before the hook existed, or with
REDACT_TRACES=0 on the proxy, still never reach the judge unredacted.

It is pattern based. It catches the obvious identifiers (email addresses, card numbers
that pass the Luhn check, US social security numbers, phone numbers, API keys and bearer
tokens), not every kind of personal data. Treat it as a floor, not as compliance.
"""
import re


def luhn_valid(digits: str) -> bool:
    """True for digit strings that pass the Luhn check every card number passes. Keeps
    13 to 19 digit values that are not cards, such as millisecond timestamps, untouched
    nine times out of ten."""
    total = 0
    for position, char in enumerate(reversed(digits)):
        digit = int(char)
        if position % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def is_card(value: str) -> bool:
    return luhn_valid(re.sub(r"\D", "", value))


# (label, pattern, extra check on the matched text or None)
PATTERNS = (
    # Bounded to the RFC lengths and anchored at the start of the local part, so a long
    # hex or base64 blob is scanned once instead of once per character.
    ("email", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}"), None),
    # 4-4-4-x groups with spaces or dashes, or a plain run of 13 to 19 digits, Luhn checked.
    ("card", re.compile(r"\b(?:\d{4}[ -]){3}\d{1,7}\b|\b\d{13,19}\b"), is_card),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), None),
    # 10 digits with separators, optionally after a country code that carries a plus sign
    # or a separator of its own. Not preceded by $ or a digit, never a longer bare run of
    # digits, and not followed by a decimal, so money, ids and timestamps are left alone.
    # A sentence ending full stop after the number is fine.
    ("phone", re.compile(r"(?<![\w$.])(?:\+\d{1,3}[ .-]?|\d{1,3}[ .-])?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\w)(?!\.\d)"), None),
    ("api_key", re.compile(r"\b(?:sk|rk|pk|key)-[A-Za-z0-9_-]{16,}"), None),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"), None),
)


def redact_text(text: str) -> tuple[str, int]:
    """Return the text with every match replaced by a labelled placeholder, and the count."""
    total = 0
    for name, pattern, check in PATTERNS:
        def replace(match):
            nonlocal total
            if check is not None and not check(match.group(0)):
                return match.group(0)
            total += 1
            return f"[redacted {name}]"
        text = pattern.sub(replace, text)
    return text, total


def redact_value(value):
    """Walk JSON-like data (dicts, lists, strings) and redact every string in it.
    Keys are left alone. Returns (new value, number of replacements)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        total, items = 0, []
        for item in value:
            item, count = redact_value(item)
            items.append(item)
            total += count
        return items, total
    if isinstance(value, dict):
        total, result = 0, {}
        for key, item in value.items():
            item, count = redact_value(item)
            result[key] = item
            total += count
        return result, total
    return value, 0
