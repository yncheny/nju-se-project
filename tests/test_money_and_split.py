from fractions import Fraction
from uuid import UUID

import pytest

from shared_ledger.domain.errors import DomainError
from shared_ledger.domain.money import MAX_CENTS, format_amount, parse_amount
from shared_ledger.domain.split import (
    SplitMember,
    SplitMode,
    allocate_by_weight,
    calculate_split,
)

A = UUID(int=1)
B = UUID(int=2)
C = UUID(int=3)


@pytest.mark.parametrize(
    ("value", "cents", "formatted"),
    [
        ("12", 1200, "12.00"),
        ("012.3", 1230, "12.30"),
        ("0.01", 1, "0.01"),
        ("92233720368547758.07", MAX_CENTS, "92233720368547758.07"),
    ],
)
def test_parse_amount(value, cents, formatted):
    assert parse_amount(value) == cents
    assert format_amount(cents) == formatted


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "-1",
        "+1",
        "1.001",
        ".01",
        "1.",
        "1e2",
        "1,000",
        " 1",
        "１",
        1.1,
        True,
        "92233720368547758.08",
    ],
)
def test_invalid_amount(value):
    with pytest.raises(DomainError, match="VALIDATION_ERROR") as exc:
        parse_amount(value)
    assert exc.value.field == "amount"


def test_zero_correction_target_and_signed_result():
    assert parse_amount("0.00", allow_zero=True) == 0
    assert format_amount(0) == "0.00"
    assert format_amount(-1) == "-0.01"


def test_equal_split_breaks_ties_by_user_id_not_input_order():
    members = (SplitMember(C), SplitMember(A), SplitMember(B))
    result = calculate_split(100, SplitMode.EQUAL, members, C)
    assert result == calculate_split(100, SplitMode.EQUAL, members[::-1], C)
    assert [
        (item.user_id, item.amount_cents, item.rounding_increment_cents)
        for item in result.allocations
    ] == [(A, 34, 1), (B, 33, 0), (C, 33, 0)]


@pytest.mark.parametrize(
    ("mode", "values", "cents", "expected"),
    [
        (SplitMode.WEIGHTED, ("0", "0.100001", "0.300003"), 400, [0, 100, 300]),
        (SplitMode.PERCENTAGE, ("10", "15", "75.00"), 380, [38, 57, 285]),
        (SplitMode.AMOUNT, ("0", "2.00", "3"), 500, [0, 200, 300]),
    ],
)
def test_allocate_explicit_modes(mode, values, cents, expected):
    members = tuple(SplitMember(uid, value) for uid, value in zip((A, B, C), values))
    split = calculate_split(cents, mode, members, A)
    assert [item.amount_cents for item in split.allocations] == expected
    assert sum(item.weight for item in split.allocations) == 1


def test_zero_total_retains_original_custom_amount_weights():
    members = (SplitMember(A, "0"), SplitMember(B, "2"), SplitMember(C, "3"))
    split = calculate_split(500, SplitMode.AMOUNT, members, A)
    weights = {item.user_id: item.weight for item in split.allocations}
    zero = allocate_by_weight(0, weights)
    assert [item.weight for item in zero] == [
        Fraction(0),
        Fraction(2, 5),
        Fraction(3, 5),
    ]
    assert [item.amount_cents for item in zero] == [0, 0, 0]
    reallocated = allocate_by_weight(1001, {item.user_id: item.weight for item in zero})
    assert [item.amount_cents for item in reallocated] == [0, 400, 601]


@pytest.mark.parametrize(
    ("mode", "members"),
    [
        (SplitMode.EQUAL, ()),
        (SplitMode.EQUAL, (SplitMember(B),)),
        (SplitMode.EQUAL, (SplitMember(A), SplitMember(A))),
        (SplitMode.EQUAL, (SplitMember(A, "1"),)),
        (SplitMode.WEIGHTED, (SplitMember(A, "0"),)),
        (SplitMode.WEIGHTED, (SplitMember(A, "1000000000000"),)),
        (SplitMode.WEIGHTED, (SplitMember(A, "0.0000001"),)),
        (SplitMode.PERCENTAGE, (SplitMember(A, "99.999999"),)),
        (SplitMode.AMOUNT, (SplitMember(A, "0.99"),)),
    ],
)
def test_invalid_split(mode, members):
    with pytest.raises(DomainError, match="VALIDATION_ERROR"):
        calculate_split(100, mode, members, A)
