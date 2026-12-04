"""将原生表格和识别出的表格转换成带原文位置的披露值。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
UNIT = re.compile(
    r"(?:(?:金额)?单位|\bunit)\s*[:：]\s*(?:人民币\s*)?(亿元|万元|千元|百万元|元|%|CNY)",
    re.IGNORECASE,
)
_CURRENCY_LEGEND = re.compile(r"人民币\s*(亿元|百万元|万元|千元|元)|CNY", re.IGNORECASE)
_ROW_UNIT = re.compile(r"\s*[（(]\s*(元\s*[/／]\s*股|[%％])\s*[）)]$")
_RESTATEMENT_LABELS = {"经重述", "重述", "重述后", "追溯调整", "调整后", "restated"}
_RESTATED_PERIOD = re.compile(
    r"(?<!未)(?<!未经)重述(?!前)|(?<!未)追溯调整(?!前)|调整后|(?<!not )\brestated\b",
    re.IGNORECASE,
)
_COLUMN_QUALIFIERS = {"实际值", "预算值", "预测值", "本期数", "上期数", "调整前", "重述前"}
SCOPES = re.compile(r"合并|母公司(?!股东|所有者)|\bconsolidated\b|\bparent company\b",
                    re.IGNORECASE)
NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?")
_ROW_PREFIX = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.]|[1-9][0-9]?[.．、](?=\s*[一-龥])"
    r"|其中[：:]|加[：:]|减[：:])\s*",
)
_NEGATIVE_SIGN_NOTE = re.compile(
    r"\s*[（(](?:净亏损|亏损总额|亏损|损失)以\s*[“\"]?\s*[－−-]\s*[”\"]?"
    r"\s*号\s*填\s*列[）)]$",
)
_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_IN_MILLIONS = re.compile(r"in millions(?:,\s*except per share amounts)?", re.IGNORECASE)
_DOLLAR_PREFIX = re.compile(r"^(\(?[+-]?)\s*\$\s*")
_EXCEL_PERIOD = re.compile(r"(?:FY|Q[1-4])\s+(?:19|20)\d{2}", re.IGNORECASE)
_EXCEL_EURO_MILLIONS = re.compile(
    r"(?:^|\bexpressed in\s+)€\s*000,000s?\s*\*?$", re.IGNORECASE,
)
_EXCEL_PERCENT_LABEL = re.compile(r"\s*\(in\s*%\)$", re.IGNORECASE)
_EXCEL_NON_AMOUNT = re.compile(
    r"^#|^number of\b|/(?:EBITDA|EBIT|revenue)\b|\b(?:rate|ratio|margin)\b",
    re.IGNORECASE,
)
_HTML_ROW_GROUPS = {
    "revenue": {"product", "service and other"},
    "cost of revenue": {"product", "service and other"},
    "earnings per share": {"basic", "diluted"},
    "weighted average shares outstanding": {"basic", "diluted"},
}


@dataclass
class Cell:
    text: str
    location: dict
    uncertain: bool = False


@dataclass
class Table:
    section: str
    rows: list[list[Cell]]
    context: list[Cell] = field(default_factory=list)
    infer_scope_from_context: bool = True
    html_index: int | None = None
    is_worksheet: bool = False


def scope_of(text: str) -> str:
    names = {"consolidated": "合并", "parent company": "母公司"}
    scopes = {names.get(s.lower(), s) for s in SCOPES.findall(text)}
    return next(iter(scopes)) if len(scopes) == 1 else ""


def currency_legend(text: str) -> str:
    """A standalone currency/scale label printed above a table."""
    matched = _CURRENCY_LEGEND.fullmatch(text.strip())
    return (matched[1] or "元") if matched else ""


def unit_in_legend(text: str) -> str:
    marked = UNIT.search(text)
    if marked:
        return "元" if marked[1].upper() == "CNY" else marked[1]
    return currency_legend(text)


def restatement_label(text: str) -> bool:
    normalized = "".join(text.casefold().split()).strip("()（）")
    return normalized in _RESTATEMENT_LABELS


def number_of(text: str) -> tuple[str | None, str]:
    text = unicodedata.normalize("NFKC", text).strip()
    units = re.search(r"(元/股|亿元|万元|千元|百万元|元|%)$", text)
    unit = units[0] if units else ""
    raw = text[:units.start()].strip() if units else text
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    if len(raw) > 32 or not NUMBER.fullmatch(raw):
        return None, unit
    return str(Decimal(raw.replace(",", ""))), unit


def period_headers(
    row: list[Cell], *, fiscal: bool = False, worksheet: bool = False,
) -> dict[int, Cell]:
    if worksheet:
        tagged = {i: c for i, c in enumerate(row[1:], 1) if _EXCEL_PERIOD.fullmatch(c.text.strip())}
        if tagged and all(i in tagged or c.text.strip().casefold() in {"", "yoy in %"}
                          for i, c in enumerate(row[1:], 1)):
            return tagged
    found = {i: c for i, c in enumerate(row) if i and YEAR.search(c.text)}
    label = row[0].text.strip() if row else ""
    if not found:
        return {}
    if fiscal:
        return found if all(YEAR.fullmatch(c.text) for c in row[1:] if c.text) else {}
    if (not label or label in {"项目", "科目", "指标", "年份", "年度", "期间",
                              "财务指标", "会计期间", "时间", "类别", "Item"}
            or len(found) == len([c for c in row[1:] if c.text])
            and all(re.fullmatch(r"(?:19|20)\d{2}年(?:度)?(?:.*调整后)?", c.text)
                    for c in found.values())):
        return found
    return {}


def _fiscal_year_end(label: str) -> str:
    match = re.fullmatch(r"year ended\s+([a-z]+)\s+(\d{1,2}),?", label.casefold())
    if not match or match[1] not in _MONTHS:
        return ""
    month, day = _MONTHS.index(match[1]) + 1, int(match[2])
    try:
        date(2000, month, day)
    except ValueError:
        return ""
    return f"{month}月{day}日"


def _html_amount_unit(metric: str, legend: str, currency: str) -> str:
    metric = metric.casefold()
    if metric in {"basic", "diluted"}:
        return ""
    if metric.endswith("weighted average shares outstanding"):
        return "百万股"
    if currency != "USD":
        return ""
    if metric.endswith("earnings per share"):
        return "美元/股" if "except per share amounts" in legend.casefold() else ""
    return "百万美元"


def _worksheet_units(metric: str, context: list[Cell], label: Cell) -> list[tuple[Cell, str]]:
    normalized = metric.casefold()
    if normalized == "number of shares (in m)":
        return [(label, "百万股")]
    if _EXCEL_NON_AMOUNT.search(metric):
        return []
    unit = "欧元/股" if normalized in {"basic eps", "diluted eps", "eps"} else "百万欧元"
    return [(c, unit) for c in context if _EXCEL_EURO_MILLIONS.search(c.text.strip())]


def extract_values(tables: list[Table], metadata: dict) -> list[dict]:
    out = []
    for table in tables:
        html_info = metadata.get("html_tables", {}).get(str(table.html_index), {})
        sheet_scope = metadata.get("excel_sheets", {}).get(table.section, {}).get("scope", "") \
            if table.is_worksheet else ""
        context = list(table.context)
        periods: dict[int, Cell] = {}
        fiscal_dates: dict[int, tuple[str, Cell]] = {}
        column_context: dict[int, list[Cell]] = {}
        group_label = ""
        group_cell = None
        for row in table.rows:
            label = row[0].text.strip() if row else ""
            year_end = _fiscal_year_end(label) if table.html_index is not None else ""
            found = period_headers(row, fiscal=bool(year_end), worksheet=table.is_worksheet)
            if found:
                group_label, group_cell = "", None
                periods = found
                column_context = {}
                fiscal_dates = {}
                for i, cell in enumerate(row):
                    if i and cell.text:
                        column_context.setdefault(i, []).append(cell)
                for i in found:
                    if year_end:
                        fiscal_dates[i] = (year_end, row[0])
                continue
            if periods and any(c.text for c in row[1:]) and all(
                not c.text or c.text in _COLUMN_QUALIFIERS or restatement_label(c.text)
                for c in row[1:]
            ):
                for i, cell in enumerate(row[1:], 1):
                    if cell.text:
                        column_context.setdefault(i, []).append(cell)
                continue
            if not periods or len(row) == 1 or not label or not any(c.text for c in row[1:]):
                if table.html_index is not None and periods and label:
                    group_label = label.rstrip(":").strip().casefold()
                    group_cell = row[0]
                context.extend(c for c in row if c.text)
                continue
            if UNIT.search(" ".join(c.text for c in row)) and not any(
                number_of(c.text)[0] is not None for c in row[1:]
            ):
                context.extend(c for c in row if c.text)
                continue
            metric = _ROW_PREFIX.sub("", label)
            metric = _NEGATIVE_SIGN_NOTE.sub("", metric)
            metric = _ROW_UNIT.sub("", metric).strip()
            if table.is_worksheet:
                metric = _EXCEL_PERCENT_LABEL.sub("", metric)
            uses_group = metric.casefold() in _HTML_ROW_GROUPS.get(group_label, ())
            if uses_group:
                metric = f"{metric} {group_label}"
            for i, period in periods.items():
                if i >= len(row):
                    continue
                cell = row[i]
                if not cell.text and not cell.uncertain:
                    continue
                value, cell_unit = number_of(cell.text)
                qualifiers = [period, *column_context.get(i, [])]
                headers = [period, row[0], *qualifiers[1:], *context]
                units = [(c, unit_in_legend(c.text)) for c in headers]
                if table.html_index is not None:
                    units.extend(
                        (c, _html_amount_unit(metric, c.text, html_info.get("currency", "")))
                        for c in context if _IN_MILLIONS.fullmatch(c.text.strip("() "))
                    )
                if table.is_worksheet:
                    units.extend(_worksheet_units(metric, context, row[0]))
                unit_options = {unit for _, unit in units if unit}
                row_unit = _ROW_UNIT.search(label)
                explicit_unit = "".join(unicodedata.normalize("NFKC", row_unit[1]).split()) \
                    if row_unit else ""
                unit = cell_unit or explicit_unit or ("%" if "%" in label else "")
                if not unit and len(unit_options) == 1:
                    unit = next(iter(unit_options))
                if value is None and unit in {"百万美元", "美元/股"}:
                    raw = _DOLLAR_PREFIX.sub(r"\1", unicodedata.normalize("NFKC", cell.text))
                    value, _ = number_of(raw)
                nearby = " ".join([table.section, *[c.text for c in headers]])
                scope = scope_of(period.text) or scope_of(table.section) or sheet_scope
                if not scope and table.infer_scope_from_context:
                    scope = scope_of(nearby)
                scope = scope or html_info.get("scope") or metadata.get("scope", "")
                period_match = YEAR.search(period.text)
                supporting = [period.location, row[0].location]
                if uses_group and group_cell is not None:
                    supporting.append(group_cell.location)
                supporting.extend(c.location for c, match in units if match)
                supporting.extend(c.location for c in headers if SCOPES.search(c.text))
                restated = [c for c in qualifiers if not c.uncertain and _RESTATED_PERIOD.search(c.text)]
                supporting.extend(c.location for c in restated)
                period_text = period.text
                forecast = re.search(r"预计|预测|展望|预算|\b(?:forecast|budget)\b",
                                     " ".join([table.section, *(c.text for c in qualifiers)]),
                                     re.IGNORECASE)
                column_forecast = re.search(r"(?:19|20)\d{2}\s*[Ee](?![a-zA-Z])", period_text)
                explicit_actual = any(c.text.strip() == "实际值" for c in qualifiers)
                fiscal_end, fiscal_caption = fiscal_dates.get(i, ("", None))
                if fiscal_caption is not None:
                    supporting.append(fiscal_caption.location)
                    period_text = f"{period.text} 财年（截至{fiscal_end}）"
                location = {**cell.location, "headers": _unique(supporting)}
                out.append({
                    "metric": metric, "period": period_text,
                    **({"fiscal_year_end": fiscal_end} if fiscal_end else {}),
                    "year": int(period_match[1]) if period_match else None,
                    "value": value, "raw": cell.text, "unit": unit, "scope": scope,
                    "uncertain": cell.uncertain or period.uncertain or row[0].uncertain
                    or any(c.uncertain for c, match in units if match) or value is None,
                    "prediction": bool((column_forecast or forecast) and not explicit_actual),
                    "restated": bool(restated),
                    "section": table.section, "location": location,
                })
    return out


def _unique(positions: list[dict]) -> list[dict]:
    return [p for i, p in enumerate(positions) if p not in positions[:i]]
