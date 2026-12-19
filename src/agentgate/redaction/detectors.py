"""Regex detectors with validators (ADR-0003, ADR-0009).

Order is priority: when matches overlap, the earlier detector wins.
"""

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field


def _always(_: str) -> bool:
    return True


@dataclass(frozen=True)
class Detector:
    name: str  # config name
    entity: str  # placeholder label, e.g. EMAIL -> [EMAIL_1]
    pattern: re.Pattern[str]
    validate: Callable[[str], bool] = field(default=_always)
    group: int = 0  # capture group holding the sensitive value


def _digits(value: str) -> str:
    return "".join(c for c in value if c.isdigit())


def luhn_valid(number: str) -> bool:
    digits = [int(c) for c in _digits(number)]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return bool(digits) and total % 10 == 0


_CARD_PREFIX = re.compile(r"^(?:4|5[1-5]|2[2-7]|3[47]|6(?:011|5))")


def card_valid(value: str) -> bool:
    digits = _digits(value)
    return 13 <= len(digits) <= 19 and bool(_CARD_PREFIX.match(digits)) and luhn_valid(digits)


def iban_valid(value: str) -> bool:
    iban = value.replace(" ", "").upper()
    if not 15 <= len(iban) <= 34:
        return False
    rearranged = iban[4:] + iban[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


def phone_valid(value: str) -> bool:
    return 10 <= len(_digits(value)) <= 15


def high_entropy(value: str) -> bool:
    counts = Counter(value)
    entropy = -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())
    return entropy >= 3.0


DETECTORS: tuple[Detector, ...] = (
    Detector("private_key", "PRIVATE_KEY", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    Detector("jwt", "JWT", re.compile(
        r"\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{10,}")),
    Detector("aws_access_key", "AWS_KEY", re.compile(
        r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{16}\b")),
    Detector("aws_secret_key", "AWS_SECRET", re.compile(
        r"(?i)aws_?secret_?access_?key[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])"),
        group=1),
    Detector("api_key", "API_KEY", re.compile(
        r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"
        r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}"
        r"|(?:sk|rk)_live_[0-9A-Za-z]{16,})")),
    Detector("secret_assignment", "SECRET", re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d|access[_-]?key)\b[\"']?\s*[:=]\s*"
        r"[\"']?([A-Za-z0-9_\-./+=]{12,})"),
        validate=high_entropy, group=1),
    Detector("email", "EMAIL", re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    Detector("iban", "IBAN", re.compile(
        r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b"),
        validate=iban_valid),
    Detector("credit_card", "CARD", re.compile(
        r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"),
        validate=card_valid),
    Detector("phone", "PHONE", re.compile(
        r"(?<![\w+.:/-])(?:\+\d{1,3}[ .-]?)?(?:\(\d{1,5}\)|\d{1,5})"
        r"(?:[ .-]\d{2,5}){1,4}(?![\w.:/-])"),
        validate=phone_valid),
)

DETECTOR_NAMES = frozenset(d.name for d in DETECTORS)
