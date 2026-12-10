from decimal import Decimal

import pytest

from bot.payments.pricing import calc_amount, validate_days


@pytest.mark.parametrize("days,price,expected", [
    (30, Decimal("1.00"), Decimal("30.00")),
    (31, Decimal("0.33"), Decimal("10.23")),
    (3650, "0.01", Decimal("36.50")),
    # 四舍五入边界：ROUND_HALF_UP，0.005 进位（银行家舍入会得到 0.12 / 0.02）
    (1, Decimal("0.125"), Decimal("0.13")),
    (1, Decimal("0.015"), Decimal("0.02")),
    (1, Decimal("0.0149"), Decimal("0.01")),
    (3, Decimal("0.335"), Decimal("1.01")),  # 1.005 -> 1.01
])
def test_calc_amount(days, price, expected):
    amount = calc_amount(days, price)
    assert amount == expected
    assert amount.as_tuple().exponent == -2  # 恰好 2 位小数


def test_calc_amount_rejects_float_price():
    with pytest.raises(TypeError):
        calc_amount(30, 0.33)


@pytest.mark.parametrize("days", [0, -1, True, 30.0, "30"])
def test_calc_amount_rejects_bad_days(days):
    with pytest.raises(ValueError):
        calc_amount(days, Decimal("1.00"))


@pytest.mark.parametrize("price", ["0", "-1", "abc", "NaN", "Infinity"])
def test_calc_amount_rejects_bad_price(price):
    with pytest.raises(ValueError):
        calc_amount(30, price)


@pytest.mark.parametrize("days", [30, 31, 3650, "30", " 100 "])
def test_validate_days_ok(days):
    assert validate_days(days, 30, 3650) == int(str(days).strip())


@pytest.mark.parametrize("days", [29, 0, -30, 3651, "29", "3651", 30.0, 30.5, "30.5", "abc", "", True, None, "３０"])
def test_validate_days_rejected(days):
    with pytest.raises(ValueError):
        validate_days(days, 30, 3650)


def test_validate_days_custom_max():
    assert validate_days(60, 30, 60) == 60
    with pytest.raises(ValueError):
        validate_days(61, 30, 60)
