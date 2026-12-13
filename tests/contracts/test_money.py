from decimal import Decimal

import pytest

from finops_agent.contracts import Money, to_decimal
from finops_agent.contracts.money import round_cents


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "NaN", "abc", True, None, [1]])
def test_to_decimal_rejects_values_that_are_not_finite_amounts(bad):
    with pytest.raises(ValueError):
        to_decimal(bad)


def test_to_decimal_keeps_float_text_exact():
    assert to_decimal(0.1) == Decimal("0.1")
    assert to_decimal("  12.50 ") == Decimal("12.50")
    assert to_decimal(7) == Decimal(7)


def test_round_cents_rounds_half_up():
    assert round_cents(Decimal("2.345")) == Decimal("2.35")
    assert round_cents(Decimal("-2.345")) == Decimal("-2.35")


def test_money_refuses_to_mix_currencies():
    sgd = Money(amount="10.00", currency="SGD")
    assert (sgd + Money(amount="5.00", currency="SGD")).amount == Decimal("15.00")
    with pytest.raises(ValueError):
        sgd + Money(amount="5.00", currency="USD")
    with pytest.raises(ValueError):
        Money(amount=float("nan"), currency="SGD")
