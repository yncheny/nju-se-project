"""Deterministic expense allocations and their exact, reusable weights."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from uuid import UUID

from .errors import invalid
from .money import MAX_CENTS, parse_amount

_RATIO = re.compile(r"([0-9]{1,12})(?:\.([0-9]{1,6}))?")
_RATIO_SCALE = 1_000_000


class SplitMode(StrEnum):
    EQUAL = "EQUAL"
    WEIGHTED = "WEIGHTED"
    PERCENTAGE = "PERCENTAGE"
    AMOUNT = "AMOUNT"


@dataclass(frozen=True, slots=True)
class SplitMember:
    """One validated request member; the enclosing mode determines the value."""

    user_id: UUID
    value: str | None = None


@dataclass(frozen=True, slots=True)
class Allocation:
    user_id: UUID
    weight: Fraction
    amount_cents: int
    rounding_increment_cents: int


@dataclass(frozen=True, slots=True)
class Split:
    mode: SplitMode
    allocations: tuple[Allocation, ...]


def _ratio_units(value: str | None) -> int:
    match = _RATIO.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise invalid("split.members")
    return int(match[1]) * _RATIO_SCALE + int((match[2] or "").ljust(6, "0"))


def _member_units(mode: SplitMode, member: SplitMember) -> int:
    value = member.value
    if mode is SplitMode.EQUAL and value is None:
        return 1
    if mode is SplitMode.AMOUNT and value is not None:
        return parse_amount(value, allow_zero=True, field="split.members")
    if mode in (SplitMode.WEIGHTED, SplitMode.PERCENTAGE):
        return _ratio_units(value)
    raise invalid("split.members")


def allocate_by_weight(
    total_cents: int, weights: Mapping[UUID, Fraction]
) -> tuple[Allocation, ...]:
    """Allocate by normalized weights, retaining them even at a zero total."""
    if type(total_cents) is not int or not 0 <= total_cents <= MAX_CENTS:
        raise invalid("amount")
    if (
        any(
            not isinstance(weight, Fraction) or weight < 0
            for weight in weights.values()
        )
        or sum(weights.values()) != 1
    ):
        raise invalid("split.members")

    exact = {user_id: weight * total_cents for user_id, weight in weights.items()}
    floors = {
        user_id: quota.numerator // quota.denominator
        for user_id, quota in exact.items()
    }
    remaining = total_cents - sum(floors.values())
    # Negative remainders sort largest first; UUID order breaks exact ties.
    ranked = sorted(weights, key=lambda uid: (floors[uid] - exact[uid], uid))
    extra = set(ranked[:remaining])
    return tuple(
        Allocation(
            user_id=uid,
            weight=weights[uid],
            amount_cents=floors[uid] + int(uid in extra),
            rounding_increment_cents=int(uid in extra),
        )
        for uid in sorted(weights)
    )


def calculate_split(
    total_cents: int,
    mode: SplitMode,
    members: tuple[SplitMember, ...],
    payer_user_id: UUID,
) -> Split:
    """Validate a complete split and allocate one ordinary expense."""
    if type(total_cents) is not int or not 0 < total_cents <= MAX_CENTS:
        raise invalid("amount")
    units: dict[UUID, int] = {}
    for member in members:
        if member.user_id in units:
            raise invalid("split.members")
        units[member.user_id] = _member_units(mode, member)
    if payer_user_id not in units:
        raise invalid("split.members")

    denominator = sum(units.values())
    if denominator == 0:
        raise invalid("split.members")
    if mode is SplitMode.PERCENTAGE and denominator != 100 * _RATIO_SCALE:
        raise invalid("split.members")
    if mode is SplitMode.AMOUNT and denominator != total_cents:
        raise invalid("split.members", reason="SPLIT_TOTAL_MISMATCH")
    weights = {
        user_id: Fraction(value, denominator) for user_id, value in units.items()
    }
    return Split(mode, allocate_by_weight(total_cents, weights))
