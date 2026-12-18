"""Resolve a printed monetary scale independently of the input file format."""
from __future__ import annotations

import re
import unicodedata

from app.rag.units import CURRENCIES, FACT_UNITS

NAMES = {code: name for name, code in reversed(list(CURRENCIES.items()))}
PREFIXES = {
    **{code: code for code in NAMES}, "US$": "USD", "HK$": "HKD", "$": "USD",
    "€": "EUR", "£": "GBP", "¥": "CNY", "RMB": "CNY", "JP¥": "JPY",
}
SCALE = {
    "100 million": "亿",
    "thousand": "千",
    "million": "百万",
    "billion": "十亿",
    "000,000": "百万",
}
_PREFIX = "|".join(map(re.escape, sorted(PREFIXES, key=len, reverse=True)))
_SCALE = "|".join(SCALE)
_ENGLISH = re.compile(
    rf"(?<![a-z])(?:(?P<prefix>{_PREFIX})\s*(?:in\s+)?(?P<scale>{_SCALE})s?"
    rf"|(?:in\s+)?(?P<reverse>{_SCALE})s?\s*(?P<suffix>{_PREFIX}))(?![a-z])", re.IGNORECASE,
)
_UNITS = "|".join(map(re.escape, sorted(FACT_UNITS, key=len, reverse=True)))
UNIT = re.compile(r"(?:金额)?单位\s*[:：]|(?<![a-z])units?\s*[:：]", re.IGNORECASE)
INLINE_UNIT = re.compile(rf"(?:元/股|{_UNITS})$")
_AMOUNT_PREFIX = re.compile(rf"^(\(?[+-]?)\s*({_PREFIX})\s*", re.IGNORECASE)
_UNQUALIFIED = re.compile(rf"^in\s+({_SCALE})s?(?:,.*)?$", re.IGNORECASE)


def currency_legend(text: str) -> str:
    raw = unicodedata.normalize("NFKC", text).strip().strip("() *").strip()
    if raw.upper() in PREFIXES:
        return NAMES[PREFIXES[raw.upper()]]
    if raw == "人民币":
        return "元"
    if raw.startswith("人民币"):
        raw = raw.removeprefix("人民币").strip()
    if raw in FACT_UNITS:
        return raw
    match = _ENGLISH.fullmatch(raw)
    return _english_unit(match) if match else ""


def _english_unit(match: re.Match[str]) -> str:
    prefix = (match["prefix"] or match["suffix"]).upper()
    scale = (match["scale"] or match["reverse"]).lower()
    return SCALE[scale] + NAMES[PREFIXES[prefix]]


def unit_in_legend(text: str, currency: str = "") -> str:
    raw = unicodedata.normalize("NFKC", text).strip()
    marker = UNIT.search(raw)
    if marker:
        raw = raw[marker.end():].strip()
        chinese = re.match(rf"(?:人民币\s*)?({_UNITS})", raw)
        if chinese:
            return chinese[1]
    explicit = {_english_unit(match) for match in _ENGLISH.finditer(raw)}
    if explicit:
        return explicit.pop() if len(explicit) == 1 else ""
    if currency and (match := _UNQUALIFIED.fullmatch(raw.strip("() "))):
        return SCALE[match[1].lower()] + NAMES[currency]
    return currency_legend(raw)


def html_unit_legend(text: str) -> bool:
    return bool(unit_in_legend(text) or _UNQUALIFIED.fullmatch(text.strip("() ")))


def metric_unit(metric: str, legend: str, currency: str) -> str:
    unit = unit_in_legend(legend, currency)
    code = FACT_UNITS.get(unit, ("", 0))[0]
    if code not in NAMES:
        return unit
    if currency and code != currency:
        return ""
    if re.search(r"weighted average shares|number of shares", metric, re.IGNORECASE):
        return unit.removesuffix(NAMES[code]) + "股"
    if re.search(r"\b(?:eps|per share)\b|每股", metric, re.IGNORECASE):
        return NAMES[code] + "/股"
    if re.search(r"^#|^number of\b|/(?:EBITDA|EBIT|revenue)\b|\b(?:rate|ratio|margin)\b|率$|占比$", metric, re.IGNORECASE):
        return ""
    return unit


def remove_currency_prefix(text: str, unit: str) -> str:
    raw = unicodedata.normalize("NFKC", text).strip()
    match = _AMOUNT_PREFIX.match(raw)
    if match:
        prefix = match[2].upper()
        code = FACT_UNITS.get(unit.removesuffix("/股"), ("", 0))[0]
        if PREFIXES[prefix] == code or (prefix == "$" and code in {"HKD", "USD"}):
            return match[1] + raw[match.end():]
    return raw
