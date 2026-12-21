"""One unit registry for extracted facts, legacy SQL rows and numeric verification."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

CURRENCIES = {"元": "CNY", "美元": "USD", "港元": "HKD", "欧元": "EUR", "日元": "JPY",
              "英镑": "GBP", "澳元": "AUD", "美金": "USD", "港币": "HKD"}
SCALES = {"": 1, "千": 1000, "万": 10000, "百万": 1000000, "亿": 100000000, "十亿": 10**9}
# (currency or non-monetary dimension, base-unit factor)
FACT_UNITS = {
    scale + name: (currency, factor)
    for name, currency in CURRENCIES.items() for scale, factor in SCALES.items()
}
FACT_UNITS.update({"%": ("PERCENT", 1), "％": ("PERCENT", 1), "倍": ("MULTIPLE", 1)})
MONEY_CODES = frozenset(CURRENCIES.values())


def comparable_units(left: str, right: str) -> bool:
    if left == right:
        return bool(left)
    a, b = FACT_UNITS.get(left), FACT_UNITS.get(right)
    return bool(a and b and a[0] in MONEY_CODES and a[0] == b[0])


def converted_value(row: dict, unit: str) -> Decimal:
    """Express an operand in the first operand's unit without FX conversion."""
    if not comparable_units(row["unit"], unit):
        raise ValueError("incompatible financial units")
    value = Decimal(row["value"])
    if row["unit"] == unit:
        return value
    return value * FACT_UNITS[row["unit"]][1] / FACT_UNITS[unit][1]


def normalize_fact(row: dict) -> tuple[str | None, Decimal | None]:
    unit = row.get("unit")
    spec = FACT_UNITS.get(unit)
    if not spec:
        return None, None
    currency, factor = spec
    if row.get("currency") not in (None, currency):
        return row["currency"], None
    try:
        number = Decimal(str(row["value"]))
        # Preserve all source digits on new writes, even though legacy value is float8.
        answer = row.get("answer", "")
        if answer.endswith(unit):
            precise = Decimal(answer[:-len(unit)].replace(",", "").translate(str.maketrans("−－", "--")))
            if float(number) != float(precise):
                raise ValueError("inconsistent fact value")
            number = precise
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("invalid fact value") from None
    if not number.is_finite():
        return None, None
    return currency, number * factor
