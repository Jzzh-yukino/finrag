"""Resolve a printed monetary scale independently of the input file format."""
from __future__ import annotations

import re
import unicodedata

from app.rag.units import CURRENCIES, FACT_UNITS

NAMES = {code: name for name, code in reversed(list(CURRENCIES.items()))}
PREFIXES = {
    **{code: code for code in NAMES}, "US$": "USD", "U.S.$": "USD", "HK$": "HKD", "$": "USD",
    "€": "EUR", "£": "GBP", "¥": "CNY", "RMB": "CNY", "CNH": "CNY", "JP¥": "JPY",
    "U.S. DOLLARS": "USD", "U.S. DOLLAR": "USD", "US DOLLARS": "USD", "US DOLLAR": "USD",
    "HK DOLLARS": "HKD", "HK DOLLAR": "HKD", "HONG KONG DOLLARS": "HKD",
    "AUSTRALIAN DOLLARS": "AUD", "AUSTRALIAN DOLLAR": "AUD", "A$": "AUD", "AU$": "AUD",
    "EUROS": "EUR", "EURO": "EUR", "POUNDS": "GBP", "POUND": "GBP",
}
SCALE = {
    "100 million": "亿",
    "thousand": "千",
    "million": "百万",
    "billion": "十亿",
    "000,000": "百万",
    "'000,000": "百万",
    "'000": "千",
    "000": "千",
}
_TRAD_TRANS = str.maketrans({
    "萬": "万", "億": "亿", "幣": "币", "圓": "元", "歐": "欧", "鎊": "镑",
    "單": "单", "額": "额", "貨": "货", "為": "为", "註": "注", "佔": "占",
    "’": "'", "‘": "'", "\u00a0": " ", "\u200b": "", "\ufeff": "", "\u00ad": "",
})
_PREFIX = "|".join(map(re.escape, sorted(PREFIXES, key=len, reverse=True)))
_SCALE = "|".join(sorted(SCALE, key=len, reverse=True))
_ENGLISH = re.compile(
    rf"(?<![a-z])(?:(?P<prefix>{_PREFIX})\s*(?:in\s+)?(?P<scale>{_SCALE})s?(?![a-z0-9])"
    rf"|(?:in\s+)?(?P<reverse>{_SCALE})s?\s*(?:of\s+)?(?P<suffix>{_PREFIX})(?![a-z]))",
    re.IGNORECASE,
)
_COMPACT_M = re.compile(
    r"(?<![a-z])(?P<prefix>RMB|CNY|USD|US\$|HKD|HK\$|EUR|€|GBP|£|JPY|JP¥|AUD|AU?\$)\s*[']?\s*(?P<unit>m|mn|bn)(?![a-z])",
    re.IGNORECASE,
)
_UNITS = "|".join(map(re.escape, sorted(FACT_UNITS, key=len, reverse=True)))
_CN_LEGEND = re.compile(rf"(?:人民币\s*)?({_UNITS})")
UNIT = re.compile(
    r"(?:金额|货币)?单位\s*(?:为\s*[:：]?|[:：])|(?<![a-z])units?\s*[:：]",
    re.IGNORECASE,
)
INLINE_UNIT = re.compile(rf"(?:元/股|{_UNITS})$")
_AMOUNT_PREFIX = re.compile(rf"^(\(?[+-]?)\s*({_PREFIX})\s*", re.IGNORECASE)
_UNQUALIFIED = re.compile(
    r"(?:years?\s+ended\s+\()?(?:in\s+)?(thousand|million|billion|100 million)s?"
    r"(?:\s+of dollars)?(?:,\s*(?:except|unless|unaudited|audited)\b.*)?", re.IGNORECASE,
)
_QUALIFIED_CN_CURRENCY = re.compile(
    rf"(?:人民币|港元|港币|美元|美金|欧元|日元|英镑)\s*(?:{'|'.join(sorted({'亿', '十亿', '百万', '万', '千', ''}, key=len, reverse=True))})(?:元|港元|港币|美元|美金|欧元|日元|英镑)?$"
)


def _normalize_legend(text: str) -> str:
    return unicodedata.normalize("NFKC", text.translate(_TRAD_TRANS)).strip()


_DECLARATION = re.compile(
    r"\b(?:amounts|figures|financial statements|balances|values|numbers)\s+"
    r"(?:(?:are|have been)\s+)?(?:(?:expressed|presented|reported|stated|shown|denominated)\s+)?in\b"
    r"|(?:reporting|presentation|functional) currency\b"
    r"|^\(?in\s+(?:thousands|millions|billions)\s+of\b"
    r"|以.{1,12}(?:列示|表示|计价)|金额单位|记账本位币|币种\s*[:：]", re.IGNORECASE,
)
_DECLARED_CODES = {
    "AUD": r"Australian dollars?|AUD|澳元",
    "USD": r"U\.?S\.? dollars?|USD|美元",
    "HKD": r"Hong Kong dollars?|HKD|港元|港币",
    "CNY": r"CNY|RMB|人民币",
    "EUR": r"euros?|EUR|欧元",
    "JPY": r"Japanese yen|JPY|日元",
    "GBP": r"(?:British )?pounds?(?: sterling)?|GBP|英镑",
    "other": r"(?:Canadian|New Zealand|Singapore) dollars?|CAD|NZD|SGD|CHF",
}
_DECLARED_PATTERNS = {
    code: re.compile(rf"(?<![a-z])(?:{pattern})(?![a-z])", re.IGNORECASE)
    for code, pattern in _DECLARED_CODES.items()
}


def declared_currencies(text: str) -> set[str]:
    """Only defaults and standalone currency legends, never incidental transactions."""
    raw = _normalize_legend(text).strip("(). *")
    if not raw:
        return set()
    declaration = _DECLARATION.search(raw)
    standalone = re.fullmatch(r"(?:人民币|美元|港元|澳元)(?:千|万|百万|亿)?元?", raw)
    if not (declaration or standalone or any(p.fullmatch(raw) for p in _DECLARED_PATTERNS.values())):
        return set()
    return {code for code, pattern in _DECLARED_PATTERNS.items() if pattern.search(raw)}


def currency_legend(text: str) -> str:
    raw = _normalize_legend(text).strip("() *").strip()
    if raw.upper() in PREFIXES:
        return NAMES[PREFIXES[raw.upper()]]
    if raw == "人民币":
        return "元"
    if raw.startswith("人民币"):
        tail = raw.removeprefix("人民币").strip()
        if tail in FACT_UNITS:
            return tail
    if raw in FACT_UNITS:
        return raw
    match = _ENGLISH.fullmatch(raw)
    if match:
        return _english_unit(match)
    compact = _COMPACT_M.fullmatch(raw)
    if compact:
        scale = "十亿" if compact["unit"].lower() == "bn" else "百万"
        return scale + NAMES[PREFIXES[compact["prefix"].upper()]]
    return ""


def _english_unit(match: re.Match[str], currency: str = "", *, allow_bare_dollar: bool = True) -> str:
    prefix = (match["prefix"] or match["suffix"]).upper()
    scale = (match["scale"] or match["reverse"]).lower()
    if prefix == "$":
        if currency in {"AUD", "USD", "HKD"}:
            return SCALE[scale] + NAMES[currency]
        if not allow_bare_dollar or currency or scale in {"000", "'000"}:
            return ""
        return SCALE[scale] + NAMES["USD"]
    return SCALE[scale] + NAMES[PREFIXES[prefix]]


def unit_in_legend(text: str, currency: str = "", *, allow_bare_dollar: bool = True) -> str:
    raw = _normalize_legend(text)
    if not raw:
        return ""
    marker = UNIT.search(raw)
    if marker:
        raw = raw[marker.end():].strip()
        chinese = _CN_LEGEND.match(raw)
        if chinese:
            return chinese[1]
    bare = re.fullmatch(r"\$\s*(?:(?:in\s+)?(thousands?|millions?|billions?|'?000))?", raw.strip("() "), re.IGNORECASE)
    if bare:
        if currency not in {"AUD", "USD", "HKD"}:
            return ""
        scale = SCALE[bare[1].lower().rstrip("s")] if bare[1] else ""
        return scale + NAMES[currency]
    explicit = {_english_unit(match, currency, allow_bare_dollar=allow_bare_dollar) for match in _ENGLISH.finditer(raw)}
    explicit.discard("")
    for compact in _COMPACT_M.finditer(raw):
        scale = "十亿" if compact["unit"].lower() == "bn" else "百万"
        explicit.add(scale + NAMES[PREFIXES[compact["prefix"].upper()]])
    if explicit:
        return explicit.pop() if len(explicit) == 1 else ""
    stripped = raw.strip("() *").strip()
    if _QUALIFIED_CN_CURRENCY.fullmatch(stripped):
        chinese = _CN_LEGEND.match(stripped)
        if chinese:
            return chinese[1]
    if currency in NAMES and (match := _UNQUALIFIED.fullmatch(raw.strip("() "))):
        return SCALE[match[1].lower()] + NAMES[currency]
    return currency_legend(raw)


def html_unit_legend(text: str) -> bool:
    raw = _normalize_legend(text)
    return bool(unit_in_legend(raw, "USD") or _UNQUALIFIED.fullmatch(raw.strip("() "))
                or re.fullmatch(r"\$\s*'?(?:000)?", raw.strip("() ")))


def metric_unit(metric: str, legend: str, currency: str, *, allow_bare_dollar: bool = True) -> str:
    unit = unit_in_legend(legend, currency, allow_bare_dollar=allow_bare_dollar)
    code = FACT_UNITS.get(unit, ("", 0))[0]
    if code not in NAMES:
        return unit
    if currency and code != currency:
        return ""
    if re.search(r"weighted average shares|number of shares", metric, re.IGNORECASE):
        return unit.removesuffix(NAMES[code]) + "股"
    if re.search(r"\b(?:eps|per share)\b|每股", metric, re.IGNORECASE):
        return NAMES[code] + "/股"
    if re.search(
        r"^#|^number of\b|/(?:EBITDA|EBIT|revenue)\b|\b(?:rate|ratio|margin)\b|率$|占比$|佔比$|比例$",
        metric, re.IGNORECASE,
    ):
        return ""
    return unit


def remove_currency_prefix(text: str, unit: str) -> str:
    raw = _normalize_legend(text)
    match = _AMOUNT_PREFIX.match(raw)
    if match:
        prefix = match[2].upper()
        code = FACT_UNITS.get(unit.removesuffix("/股"), ("", 0))[0]
        if PREFIXES[prefix] == code or (prefix == "$" and code in {"HKD", "USD", "AUD"}):
            return match[1] + raw[match.end():]
    return raw
