"""Checksum validators that keep the redaction patterns precise (few false positives)."""

from __future__ import annotations

import re

# --- Luhn + issuer ranges (payment cards) ----------------------------------------------------

_CARD_PREFIXES: tuple[tuple[re.Pattern[str], tuple[int, ...]], ...] = (
    (re.compile(r"^4"), (13, 16, 19)),  # Visa
    (re.compile(r"^(5[1-5]|222[1-9]|22[3-9]\d|2[3-6]\d\d|27[01]\d|2720)"), (16,)),  # Mastercard
    (re.compile(r"^3[47]"), (15,)),  # American Express
    (re.compile(r"^(6011|65|64[4-9])"), (16, 17, 18, 19)),  # Discover
    (re.compile(r"^(30[0-5]|36|38|39)"), (14,)),  # Diners
    (re.compile(r"^35(2[89]|[3-8]\d)"), (16, 17, 18, 19)),  # JCB
    (re.compile(r"^62"), (16, 17, 18, 19)),  # UnionPay
)


def luhn_ok(digits: str) -> bool:
    if not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def is_payment_card(raw: str) -> bool:
    digits = re.sub(r"[ -]", "", raw)
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    if not luhn_ok(digits):
        return False
    return any(p.match(digits) and len(digits) in lengths for p, lengths in _CARD_PREFIXES)


# --- IBAN (ISO 13616 mod 97) ------------------------------------------------------------------


def is_iban(raw: str) -> bool:
    s = re.sub(r"\s", "", raw)
    if not 15 <= len(s) <= 34 or not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", s):
        return False
    rearranged = s[4:] + s[:4]
    numeric = "".join(str(int(c, 36)) for c in rearranged)
    return int(numeric) % 97 == 1


# --- Verhoeff (Aadhaar) ---------------------------------------------------------------------

_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 6, 8, 7, 0),
    (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)


def verhoeff_ok(digits: str) -> bool:
    if not digits.isdigit():
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def is_aadhaar(raw: str) -> bool:
    digits = re.sub(r"[ -]", "", raw)
    return len(digits) == 12 and digits[0] in "23456789" and verhoeff_ok(digits)


# --- Other national ids ------------------------------------------------------------------------

_NINO_BAD_PREFIXES = {"BG", "GB", "NK", "KN", "TN", "NT", "ZZ"}


def is_uk_nino(raw: str) -> bool:
    s = re.sub(r"\s", "", raw).upper()
    return bool(re.fullmatch(r"[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]", s)) and s[:2] not in _NINO_BAD_PREFIXES


def is_pan(raw: str) -> bool:
    """Indian PAN: 5 letters, 4 digits, 1 letter; 4th letter is the holder type."""
    return bool(re.fullmatch(r"[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]", raw))


def phone_digit_count_ok(raw: str) -> bool:
    n = len(re.sub(r"\D", "", raw))
    return 8 <= n <= 15
