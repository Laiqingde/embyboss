"""
金额计算与购买天数校验（纯函数，不依赖 Telegram / 数据库）。
"""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from typing import Union

CENT = Decimal("0.01")


# 应付金额 = 天数 × 单价，Decimal 计算，保留 2 位小数（ROUND_HALF_UP）。
def calc_amount(days: int, unit_price: Union[Decimal, str]) -> Decimal:
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("days 必须是正整数")
    if isinstance(unit_price, float):
        raise TypeError("unit_price 不接受 float，请传 Decimal 或字符串")
    try:
        price = Decimal(unit_price)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"unit_price 不是合法金额: {unit_price!r}")
    if not price.is_finite() or price <= 0:
        raise ValueError("unit_price 必须大于 0")
    return (price * days).quantize(CENT, rounding=ROUND_HALF_UP)


# 校验用户填写的天数：只接受整数（或纯数字字符串），且 min_days <= days <= max_days；返回 int，不合法抛 ValueError。
def validate_days(days: Union[int, str], min_days: int, max_days: int) -> int:
    if isinstance(days, bool):
        raise ValueError("天数必须是整数")
    if isinstance(days, str):
        text = days.strip()
        if not text.isdigit() or not text.isascii():
            raise ValueError("天数必须是整数")
        days = int(text)
    elif not isinstance(days, int):
        raise ValueError("天数必须是整数")
    if days < min_days:
        raise ValueError(f"天数不能少于 {min_days} 天")
    if days > max_days:
        raise ValueError(f"天数不能超过 {max_days} 天")
    return days
