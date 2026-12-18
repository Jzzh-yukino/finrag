"""将原生表格和识别出的表格转换成带原文位置的披露值。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.rag.documents.legends import (
    INLINE_UNIT,
    UNIT,
    currency_legend,
    html_unit_legend,
    metric_unit,
    remove_currency_prefix,
    unit_in_legend,
)
from app.rag.units import FACT_UNITS, MONEY_CODES

__all__ = [
    "SCOPES",
    "UNIT",
    "YEAR",
    "Cell",
    "Table",
    "currency_legend",
    "extract_values",
    "html_unit_legend",
    "number_of",
    "period_headers",
    "restatement_label",
    "scope_of",
    "unit_in_legend",
]

YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_ROW_UNIT = re.compile(r"\s*[（(]\s*(元\s*[/／]\s*股|[%％])\s*[）)]$")
_RESTATEMENT_LABELS = {"经重述", "重述", "重述后", "追溯调整", "调整后", "restated"}
_RESTATED_PERIOD = re.compile(
    r"(?<!未)(?<!未经)重述(?!前)|(?<!未)追溯调整(?!前)|调整后|更正后|(?<!not )\brestated\b",
    re.IGNORECASE,
)
_COLUMN_QUALIFIERS = {"实际值", "预算值", "预测值", "本期数", "上期数", "调整前", "重述前", "更正前", "更正后"}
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
_STATEMENT_PERIOD = re.compile(
    r"(?:fiscal\s+)?(year ended|quarter ended|three months ended|six months ended|year to date|as of)"
    r"\s+([a-z]+)\s+(\d{1,2})(?:,?\s+((?:19|20)\d{2}))?,?",
    re.IGNORECASE,
)
_PERIOD_GROUP = re.compile(
    r"(?:year|quarter|period|(?:[\w-]+\s+)?(?:months?|weeks?))\s+ended\b|year\s+to\s+date\b|as\s+of\b",
    re.IGNORECASE,
)
_CALENDAR_QUARTERS = {"3月31日": 1, "6月30日": 2, "9月30日": 3, "12月31日": 4}
_EXCEL_PERIOD = re.compile(r"(?:FY|Q[1-4])\s+(?:19|20)\d{2}", re.IGNORECASE)
_EXCEL_PERCENT_LABEL = re.compile(r"\s*\(in\s*%\)$", re.IGNORECASE)


@dataclass
class Cell:
    text: str
    location: dict
    uncertain: bool = False
    indent: float = 0
    bold: bool = False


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


def restatement_label(text: str) -> bool:
    normalized = "".join(text.casefold().split()).strip("()（）")
    return normalized in _RESTATEMENT_LABELS


def number_of(text: str) -> tuple[str | None, str]:
    text = unicodedata.normalize("NFKC", text).strip()
    units = INLINE_UNIT.search(text)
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


def _statement_period(label: str) -> tuple[str, str] | None:
    match = _STATEMENT_PERIOD.fullmatch(" ".join(label.casefold().split()))
    if not match or match[2] not in _MONTHS:
        return None
    month, day = _MONTHS.index(match[2]) + 1, int(match[3])
    try:
        date(int(match[4] or "2000"), month, day)
    except ValueError:
        return None
    kinds = {"year ended": "year", "quarter ended": "quarter", "three months ended": "quarter",
             "six months ended": "half", "year to date": "ytd", "as of": "point"}
    return kinds[match[1]], f"{month}月{day}日"


def _statement_period_label(year: str, caption: tuple[str, str], year_end: str) -> tuple[str, str]:
    kind, end = caption
    if kind == "year":
        return f"{year} 财年（截至{end}）", end
    if kind == "quarter":
        quarter = _CALENDAR_QUARTERS.get(end) if year_end == "12月31日" else None
        if year_end == end:
            quarter = 4
        if quarter is not None:
            return f"{year} 年第{quarter}季度（截至{end}）", year_end
        return f"{year} 年（截至{end}的单季）", ""
    if kind == "ytd":
        if year_end == "12月31日" and end == "6月30日":
            return f"{year} 年上半年（截至{end}）", year_end
        if year_end == "12月31日" and end == "9月30日":
            return f"{year} 年前三季度累计（截至{end}）", year_end
        return f"{year} 年（截至{end}累计）", year_end
    if kind == "half":
        half = {"6月30日": "上半年", "12月31日": "下半年"}.get(end)
        return (f"{year} 年{half}（截至{end}）" if half else f"{year} 年（截至{end}的六个月）"), ""
    return f"{year} 年（截至{end}的时点）", ""


def primary_scope(values: list[dict]) -> str:
    """Treat a standalone parent appendix as secondary to its group statement."""
    actual = [v for v in values if not v["prediction"] and v["scope"]]
    primary = [v for v in actual if re.search(
        r"利润表|损益表|现金流量表|资产负债表|income statement|balance sheet|statements? of",
        v["section"], re.IGNORECASE,
    )]
    scopes = {v["scope"] for v in primary or actual}
    if len(scopes) == 1:
        return scopes.pop()
    if scopes == {"合并", "母公司"}:
        group = {(v["metric"], v["year"]) for v in primary if v["scope"] == "合并"}
        parent = {(v["metric"], v["year"]) for v in primary if v["scope"] == "母公司"}
        if parent and parent < group:
            return "合并"
    return ""


def extract_values(tables: list[Table], metadata: dict) -> list[dict]:
    out = []
    declared_end = ""
    if metadata.get("fiscal_year_end"):
        cutoff = date.fromisoformat("2000-" + metadata["fiscal_year_end"])
        declared_end = f"{cutoff.month}月{cutoff.day}日"
    for table in tables:
        html_info = metadata.get("html_tables", {}).get(str(table.html_index), {})
        sheet_scope = metadata.get("excel_sheets", {}).get(table.section, {}).get("scope", "") \
            if table.is_worksheet else ""
        context = list(table.context)
        periods: dict[int, Cell] = {}
        # None means there was no group header. An empty map means its periods are unknown.
        period_captions: dict[int, Cell] | None = None
        column_periods: dict[int, Cell] = {}
        column_context: dict[int, list[Cell]] = {}
        group_label = ""
        group_cell = None
        indented_group = False
        year_end = ""
        for row in table.rows:
            label = row[0].text.strip() if row else ""
            inline_years = {}
            if table.html_index is not None and label.casefold() in {"", "item", "period", "项目"}:
                groups = {i: c for i, c in enumerate(row[1:], 1) if _PERIOD_GROUP.match(c.text.strip())}
                if groups:
                    period_captions = {i: c for i, c in groups.items() if _statement_period(c.text)}
                    inline_years = {i: c for i, c in period_captions.items() if YEAR.search(c.text)}
                    if not inline_years:
                        periods = {}
                        continue
            label_period = _statement_period(label) if table.html_index is not None else None
            found = inline_years or period_headers(
                row, fiscal=label_period is not None, worksheet=table.is_worksheet,
            )
            if found:
                group_label, group_cell = "", None
                column_periods = dict.fromkeys(found, row[0]) if label_period else (period_captions or {})
                periods = found if period_captions is None else {
                    i: c for i, c in found.items() if i in column_periods
                }
                fiscal_ends = {caption[1] for cell in column_periods.values()
                               if (caption := _statement_period(cell.text)) and caption[0] == "year"}
                year_end = next(iter(fiscal_ends)) if len(fiscal_ends) == 1 else (
                    declared_end if not fiscal_ends else ""
                )
                period_captions = None
                column_context = {}
                for i, cell in enumerate(row):
                    if i and cell.text:
                        column_context.setdefault(i, []).append(cell)
                continue
            if any(c.text for c in row):
                period_captions = None
            if periods and any(c.text for c in row[1:]) and all(
                not c.text or c.text in _COLUMN_QUALIFIERS or restatement_label(c.text)
                for c in row[1:]
            ):
                for i, cell in enumerate(row[1:], 1):
                    if cell.text:
                        column_context.setdefault(i, []).append(cell)
                continue
            if not periods or len(row) == 1 or not label or not any(c.text for c in row[1:]):
                if (table.html_index is not None and periods and label
                        and not html_unit_legend(label) and not UNIT.search(label)):
                    indented_group = False
                    group_label = label.rstrip(":：").strip().casefold()
                    group_cell = row[0]
                context.extend(c for c in row if c.text)
                continue
            if (UNIT.search(" ".join(c.text for c in row)) or html_unit_legend(label)) and not any(
                number_of(c.text)[0] is not None for c in row[1:]
            ):
                context.extend(c for c in row if c.text)
                continue
            metric = _ROW_PREFIX.sub("", label)
            metric = _NEGATIVE_SIGN_NOTE.sub("", metric)
            metric = _ROW_UNIT.sub("", metric).strip()
            if table.is_worksheet:
                metric = _EXCEL_PERCENT_LABEL.sub("", metric)
            if group_cell:
                deeper = row[0].indent > group_cell.indent
                if (indented_group and not deeper) or (not deeper and (
                    row[0].bold or re.match(r"total\b|合计|小计|总计", metric, re.IGNORECASE)
                )):
                    group_label, group_cell = "", None
                indented_group = deeper
            uses_group = bool(group_label and group_cell and group_cell is not row[0])
            if uses_group:
                metric = f"{metric} {group_label}"
            cell_periods: dict[int, set[tuple[int, int]]] = {}
            for i, period in periods.items():
                if i < len(row):
                    identity = id(period), id(column_periods.get(i))
                    cell_periods.setdefault(id(row[i]), set()).add(identity)
            seen = set()
            for i, period in periods.items():
                if i >= len(row):
                    continue
                cell = row[i]
                key = id(cell), id(period), id(column_periods.get(i))
                if key in seen or cell.text == "$" or (not cell.text and not cell.uncertain):
                    continue
                seen.add(key)
                value, cell_unit = number_of(cell.text)
                qualifiers = [period, *column_context.get(i, [])]
                headers = [period, row[0], *qualifiers[1:], *context]
                currency = html_info.get("currency") or metadata.get("currency", "")
                units = [(c, metric_unit(metric, c.text, currency)) for c in headers]
                if table.is_worksheet and re.search(r"shares \(in m\)$", metric, re.IGNORECASE):
                    units = [(row[0], "百万股")]
                unit_options = {unit for _, unit in units if unit}
                row_unit = _ROW_UNIT.search(label)
                explicit_unit = "".join(unicodedata.normalize("NFKC", row_unit[1]).split()) \
                    if row_unit else ""
                unit = cell_unit or explicit_unit or ("%" if "%" in label else "")
                if not unit and len(unit_options) == 1:
                    unit = next(iter(unit_options))
                if value is None and unit:
                    value, _ = number_of(remove_currency_prefix(cell.text, unit))
                code = FACT_UNITS.get(unit.removesuffix("/股"), ("", 0))[0]
                declared = {FACT_UNITS[found][0] for c in headers
                            if (found := unit_in_legend(c.text, currency)) in FACT_UNITS
                            and FACT_UNITS[found][0] in MONEY_CODES}
                if code in MONEY_CODES and ((currency and currency != code)
                                             or (declared and declared != {code})):
                    unit = ""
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
                original = any(re.search(r"调整前|重述前|更正前", c.text) for c in qualifiers)
                correction = metadata.get("document_type") == "correction" or metadata.get("supersedes_document_id")
                period_text = period.text
                forecast = re.search(r"预计|预测|展望|预算|\b(?:forecast|budget|outlook|guidance)\b",
                                     " ".join([table.section, *(c.text for c in qualifiers)]),
                                     re.IGNORECASE)
                column_forecast = re.search(r"(?:19|20)\d{2}\s*[Ee](?![a-zA-Z])", period_text)
                explicit_actual = any(c.text.strip() == "实际值" for c in qualifiers)
                fiscal_end = period_end = period_kind = ""
                caption_cell = column_periods.get(i)
                caption = (
                    _statement_period(caption_cell.text)
                    if caption_cell is not None
                    else _statement_period(period.text)
                )
                if caption is not None and period_match:
                    period_kind, period_end = caption
                    if caption_cell is not None:
                        supporting.append(caption_cell.location)
                    period_text, fiscal_end = _statement_period_label(period_match[1], caption, year_end)
                location = {**cell.location, "headers": _unique(supporting)}
                out.append({
                    "metric": metric, "period": period_text,
                    **({"fiscal_year_end": fiscal_end} if fiscal_end else {}),
                    **({"period_end": period_end, "period_kind": period_kind} if period_end else {}),
                    "year": int(period_match[1]) if period_match else None,
                    "value": value, "raw": cell.text, "unit": unit, "scope": scope,
                    "uncertain": cell.uncertain or period.uncertain or row[0].uncertain
                    or any(c.uncertain for c, match in units if match) or value is None
                    or len(cell_periods[id(cell)]) > 1,
                    "prediction": bool((column_forecast or forecast) and not explicit_actual),
                    "restated": bool(restated or (correction and not original)),
                    "section": table.section, "location": location,
                })
    default_scope = metadata.get("scope") or primary_scope(out)
    for row in out:
        if row["prediction"] and not row["scope"]:
            row["scope"] = default_scope
    return out


def _unique(positions: list[dict]) -> list[dict]:
    return [p for i, p in enumerate(positions) if p not in positions[:i]]
