"""Parse decimal amounts at the boundary; calculate in integer cents."""

import re

from .errors import invalid

MAX_CENTS = 2**63 - 1  # PostgreSQL BIGINT
_AMOUNT = re.compile(r"([0-9]+)(?:\.([0-9]{1,2}))?")


def parse_amount(value: str, *, allow_zero: bool = False, field: str = "amount") -> int:
    match = _AMOUNT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise invalid(field)
    whole = match[1].lstrip("0") or "0"
    if len(whole) > 17:
        raise invalid(field)
    cents = int(whole) * 100 + int((match[2] or "").ljust(2, "0"))
    if cents > MAX_CENTS or (cents == 0 and not allow_zero):
        raise invalid(field)
    return cents


def format_amount(cents: int) -> str:
    whole, fraction = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{sign}{whole}.{fraction:02d}"
