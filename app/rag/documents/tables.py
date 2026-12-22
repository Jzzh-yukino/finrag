"""将原生表格和识别出的表格转换成带原文位置的披露值。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

from app.rag.documents.legends import (
    INLINE_UNIT,
    UNIT,
    currency_legend,
    declared_currencies,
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
    "apply_document_evidence",
    "chinese_year_to_ascii",
    "currency_legend",
    "explanatory_table_text",
    "extract_values",
    "html_unit_legend",
    "normalize_fiscal_years",
    "number_of",
    "period_headers",
    "restatement_label",
    "scope_of",
    "statement_scope_heading",
    "unit_in_legend",
]

YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_CN_DIGIT_MAP = str.maketrans("零〇一二三四五六七八九", "00123456789")
_CHINESE_YEAR = re.compile(r"([一二][零〇一二三四五六七八九]{3})\s*年?")
_FISCAL_SLASH = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[/\-–—]\s*(\d{2}|\d{4})(?!\d)")
_FY_TOKEN = re.compile(r"\bFY\s*'?((?:19|20)?\d{2})\b", re.IGNORECASE)
_ROW_UNIT = re.compile(r"\s*[（(]\s*(元\s*[/／]\s*股|[%％])\s*[）)]$")
_RESTATEMENT_LABELS = {
    "经重述", "經重述", "重述", "重述后", "重述後", "追溯调整", "追溯調整",
    "调整后", "調整後", "更正后", "更正後", "restated", "asrestated",
}
_RESTATED_PERIOD = re.compile(
    r"(?<!未)(?<!未经)重述(?!前)|(?<!未)追溯调整(?!前)|(?<!未)追溯調整(?!前)|"
    r"调整后|調整後|更正后|更正後|(?<!not )\brestated\b|\bas restated\b",
    re.IGNORECASE,
)
_BEFORE_RESTATEMENT = re.compile(
    r"调整前|調整前|重述前|更正前|\bbefore restatement\b|\bas previously reported\b",
    re.IGNORECASE,
)
_RESTATEMENT_IMPACT = re.compile(
    r"更正影响|更正影響|影响数|影響數|影响比例|影響比例|调整数|調整數|影响金额|影響金額|差异|差異|"
    r"\badjustments?\b|\brestatement impact\b",
    re.IGNORECASE,
)
_COLUMN_QUALIFIERS = {
    "实际值", "實際值", "预算值", "預算值", "预测值", "預測值",
    "本期数", "本期數", "上期数", "上期數",
    "调整前", "調整前", "重述前", "更正前", "更正后", "更正後",
    "调整后", "調整後", "重述后", "重述後",
    "影响数", "影響數", "调整数", "調整數", "更正影响", "更正影響",
    "影响比例", "影響比例", "影响金额", "影響金額",
    "amount", "actual", "budget", "target",
}
_AUX_COLUMN = re.compile(
    r"^(?:notes?|explanations?\s+in\s+note|附注|附註|註|备注|備註|"
    r"变动|變動|增减|增減|同比|环比|占比|佔比|比例|影响比例|影響比例|"
    r"yoy(?:\s+in\s*%)?|change(?:\s+over\s+.*|\s+from\s+.*)?|variation|"
    r"result|unit\s+of\s+measure|单位|單位|%|％|[（）()\s/%％+-])+$",
    re.IGNORECASE,
)
_PERCENT_COLUMN = re.compile(
    r"[%％]|\bin\s*%|影响比例|影響比例|占比|佔比|比例|变动率|變動率|"
    r"\bvariation\s*\(\s*%\s*\)|\bchange\s*\(\s*%\s*\)",
    re.IGNORECASE,
)
_NON_LABEL_HEADER = re.compile(r"^(?:notes?|附注|附註|註|unit(?:\s+of\s+measure)?|单位|單位)$", re.IGNORECASE)
_YEAR_LIKE_HEADER = re.compile(
    r"^(?:(?:FY\s*'?(?:19|20)?\d{2}|Q[1-4]\s+(?:19|20)\d{2}|"
    r"(?:19|20)\d{2}\s*[/\-–—]\s*(?:\d{2}|\d{4})|(?:19|20)\d{2})(?:\s*(?:年度?|财年|財年|actual|target|e))?"
    r"(?:\s*[（(][^）)]{0,16}[）)])?(?:\s*(?:调整后|調整後|调整前|調整前|更正前|更正后|更正後|重述前|重述后|重述後|restated))?)$",
    re.IGNORECASE,
)
_LABEL_HEADERS = {
    "项目", "項目", "科目", "指标", "指標", "年份", "年度", "期间", "期間",
    "财务指标", "財務指標", "会计期间", "會計期間", "时间", "時間", "类别", "類別",
    "item", "items", "unit", "particulars", "metric", "metrics", "indicator", "indicators",
    "period", "measure", "performance measures",
}
SCOPES = re.compile(
    r"合并|合併|本集团|本集團|单主体(?:口径)?|"
    r"(?<!其他)綜合(?!(?:評估|評分|考慮|利用|毛利率|稅率|成本|治理|管理|分析|水平|實力|能力|影響|因素|方案|指標))|"
    r"母公司(?!\s*(?:股东|股東|所有者|权益|權益|擁有人|持有人))|"
    r"本公司(?=\s*(?:財務狀況表|資產負債表|利潤表|損益表|現金流量表|權益變動表|財務報表|報表|口徑|口径))|"
    r"\bconsolidated\b|\bparent company\b",
    re.IGNORECASE,
)
NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?")
_ROW_PREFIX = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.]|[1-9][0-9]?[.．、](?=\s*[一-龥])"
    r"|其中[：:]|加[：:]|減[：:]|减[：:])\s*",
)
_NOTE_TITLE = re.compile(
    r"(?:财务|財務)?(?:报表附注|報表附註)|notes to (?:the )?(?:consolidated )?financial statements",
    re.IGNORECASE,
)
_OTHER_ENTITY = re.compile(
    r"(?:子公司|联营企业|聯營企業|合营企业|合營企業|被投资单位).{0,24}"
    r"(?:财务信息|財務資料|财务报表|財務報表|资产负债表|資產負債表|利润表|利潤表|抵消前)"
    r"|(?:financial (?:information|statements)|balance sheets?) of .{0,40}"
    r"(?:subsidiar|associate|joint venture)|(?:subsidiar\w*|associate|joint venture).{0,24}"
    r"(?:financial statements|balance sheets?|financial information)"
    r"|(?:集团|集團)内.{0,16}(?:抵消|抵銷)前"
    r"|administered\s*\(\s*non-?controlled\s*\)|non-?controlled\s+(?:income|expenses|assets|liabilities)",
    re.IGNORECASE,
)
_NON_DEC_FY_END = re.compile(
    r"(?:financial\s+year\s+ended|years?\s+ended|as\s+at)\s+"
    r"(?:(?:30\s+June|31\s+March|30\s+September|31\s+January|31\s+May)"
    r"|(?:June\s+30|March\s+31|September\s+30|January\s+31|May\s+31))",
    re.IGNORECASE,
)


_GROUP_STATEMENT = re.compile(
    r"(?:\bgroup\s*[-–—:|]?\s*|^)(?:balance sheets?|income statements?|cash flow statements?|"
    r"statements? of (?:income|comprehensive income|financial position|cash flows?|"
    r"changes in equity|operations|profit or loss))[a-z]?$", re.IGNORECASE,
)
_NEGATIVE_SIGN_NOTE = re.compile(
    r"\s*[（(](?:净亏损|淨虧損|亏损总额|虧損總額|亏损|虧損|损失|損失)以\s*[“\"]?\s*[－−-]\s*[”\"]?"
    r"\s*号\s*填\s*列[）)]$",
)
_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_MONTH_ABBR = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MONTH_NAME_PATTERN = "|".join(sorted(_MONTH_ABBR, key=len, reverse=True))
_DATE_MDY = re.compile(
    rf"(?:as\s+of\s+)?({_MONTH_NAME_PATTERN})\.?\s+(\d{{1,2}}),?\s+((?:19|20)\d{{2}})",
    re.IGNORECASE,
)
_DATE_DMY = re.compile(
    rf"(?:as\s+of\s+|at\s+)?(\d{{1,2}})\s+({_MONTH_NAME_PATTERN})\.?,?\s+((?:19|20)\d{{2}})",
    re.IGNORECASE,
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
_CLEAN_TRANS = str.maketrans({"\u00a0": " ", "\u00ad": "", "\u200b": "", "\ufeff": ""})


def _clean_text(text: str) -> str:
    return " ".join(re.sub(r"\u00ad\s*", "", text).translate(_CLEAN_TRANS).split())


def chinese_year_to_ascii(text: str) -> str:
    """Convert Chinese numeral years such as 二零二四年 into ASCII digits (2024年)."""
    def _repl(match: re.Match[str]) -> str:
        digits = match[1].translate(_CN_DIGIT_MAP)
        if digits.startswith(("19", "20")):
            return match[0].replace(match[1], digits)
        return match[0]
    return _CHINESE_YEAR.sub(_repl, text)


_FISCAL_LABEL = re.compile(
    r"(?<!\d)(?P<start>(?:19|20)\d{2})\s*[/\-–—]\s*(?P<end>\d{4}|\d{2})(?!\d|[-/]\d)"
    r"|(?<![A-Za-z0-9])FY\s*'?(?P<fy>\d{2})(?![A-Za-z0-9])", re.IGNORECASE,
)


def normalize_fiscal_years(text: str) -> tuple[str, dict[int, str]]:
    """Index adjacent-year labels by closing year without rewriting calendar dates."""
    labels = {}

    def replace(match: re.Match[str]) -> str:
        if match["fy"]:
            end = 2000 + int(match["fy"])
        else:
            end = int(match["start"]) + 1
            if match["end"] not in (str(end), str(end)[-2:]):
                return match[0]
        labels[end] = f"{end - 1}/{end % 100:02d}"
        return str(end)

    return _FISCAL_LABEL.sub(replace, text), labels


def _extract_year(text: str) -> str | None:
    normalized = chinese_year_to_ascii(_clean_text(text))
    normalized, _ = normalize_fiscal_years(normalized)
    match = YEAR.search(normalized)
    if match:
        return match[1]
    fy = _FY_TOKEN.search(normalized)
    if fy:
        raw = fy[1]
        return raw if len(raw) == 4 else f"20{raw}"
    return None


def _is_date_header(text: str) -> bool:
    clean = _clean_text(text)
    for pattern, month_group, day_group, year_group in (
        (_DATE_MDY, 1, 2, 3), (_DATE_DMY, 2, 1, 3),
    ):
        match = pattern.fullmatch(clean)
        if match:
            try:
                date(int(match[year_group]), _MONTH_ABBR[match[month_group].lower()], int(match[day_group]))
                return True
            except ValueError:
                return False
    return False


def _is_period_cell(text: str, *, allow_date: bool = True) -> bool:
    clean = _clean_text(text)
    if not clean:
        return False
    normalized = chinese_year_to_ascii(clean)
    if _EXCEL_PERIOD.fullmatch(normalized):
        return True
    if _YEAR_LIKE_HEADER.fullmatch(normalized):
        return True
    if allow_date and _is_date_header(clean):
        return True
    return bool(YEAR.search(normalized) and (
        re.search(r"年|财年|財年|年度|季度|半年度|月\s*\d{1,2}\s*日", normalized)
        or _STATEMENT_PERIOD.fullmatch(normalized.casefold())
        or _FISCAL_SLASH.search(normalized)
    ))


def _is_pure_period_label(text: str) -> bool:
    clean = _clean_text(text).strip("：:")
    if not clean:
        return True
    normalized = chinese_year_to_ascii(clean)
    return bool(_YEAR_LIKE_HEADER.fullmatch(normalized) or _is_date_header(clean))


def _version_tag(qualifiers: list[Cell], *, correction_doc: bool) -> str:
    joined = " ".join(_clean_text(c.text) for c in qualifiers if c.text)
    if _RESTATEMENT_IMPACT.search(joined):
        return "restatement_impact"
    if _BEFORE_RESTATEMENT.search(joined):
        return "before_restatement"
    if any(not c.uncertain and _RESTATED_PERIOD.search(_clean_text(c.text)) for c in qualifiers):
        return "after_restatement"
    return "after_restatement" if correction_doc else "original"


@dataclass
class Cell:
    text: str
    location: dict
    uncertain: bool = False
    indent: float = 0
    bold: bool = False
    continuation: dict | None = None
    uncertainty_kind: Literal["", "ocr_uncertain", "parse_incomplete"] = ""

    def __post_init__(self) -> None:
        # Legacy source readers used True only for unreadable cells.
        if self.uncertain and not self.uncertainty_kind:
            self.uncertainty_kind = "ocr_uncertain"
        self.uncertain = bool(self.uncertainty_kind)


@dataclass
class Table:
    section: str
    rows: list[list[Cell]]
    context: list[Cell] = field(default_factory=list)
    infer_scope_from_context: bool = True
    html_index: int | None = None
    is_worksheet: bool = False
    inherited_context: list[Cell] = field(default_factory=list)
    usd_evidence: list[Cell] = field(default_factory=list)
    currency_declaration: tuple[str, dict] | None = None
    currency_conflict: bool = False
    single_entity: Cell | None = None
    chapter_scope: Cell | None = None


_SINGLE_ENTITY = re.compile(
    r"\bsingle[- ](?:reporting )?entity\b|\bstandalone financial statements\b|"
    r"\b(?:public[- ]sector|government) (?:reporting )?(?:entity|department|agency|body)\b|"
    r"\b(?:the department|the agency) is (?:a |an )?(?:\w+ ){0,4}reporting entity\b|"
    r"\b(?:has no subsidiaries|does not control any (?:other )?entities)\b|"
    r"单主体(?:口径|报表)|无(?:需合并的)?子公司|不存在纳入合并范围的子公司|政府部门财务报表", re.IGNORECASE,
)
_MAIN_STATEMENT = re.compile(
    r"资产负债表|資產負債表|财务状况表|利润表|利潤表|损益表|现金流量表|現金流量表|"
    r"权益变动表|财务报表|財務報表|balance sheets?|income statements?|cash flow statements?|"
    r"statements? of (?:income|financial position|cash flows?|operations|changes in equity|"
    r"comprehensive income|profit or loss)|financial statements?", re.IGNORECASE,
)


def explanatory_table_text(text: str) -> bool:
    """Retain explanations embedded in tables, excluding just labels and figures."""
    return bool(re.search(r"[一-龥]{12,}|(?:[a-zA-Z]{2,}[\s,]+){7,}", text) and re.search(
        r"原因|由于|导致|影响|归因|说明|政策|处理|主要系|due to|driven by|because|reflect|result|attribut",
        text, re.IGNORECASE,
    ))


_DUAL_TITLE = re.compile(
    r"(?:合[并併]|本集[团團])\s*(?:及|和|与|與|、|/)\s*(?:母公司|本公司|本行|公司)"
    r"|(?:本行|母公司|本公司)\s*(?:及|和|与|與|、|/)\s*本集[团團]",
)


def statement_scope_heading(cell: Cell, previous: Cell | None) -> Cell | None:
    """Track a printed statement heading until a note, entity or chapter boundary."""
    text = _clean_text(cell.text)
    if not text or len(text) > 80 or re.search(r"(?:…|[.·]{3,})\s*\d+$", text):
        return previous
    if is_note_boundary(text) or _DUAL_TITLE.search(text) or re.search(
        r"本行|母公司(?!股东)|parent company|本公司财务", text, re.IGNORECASE,
    ):
        return None
    if re.search(r"[。！？!?]|[，,].{5,}", text):
        return previous
    if scope_of(text) == "合并" and (_MAIN_STATEMENT.search(text) or text in {"合并", "本集团", "本集團"}):
        return None if cell.uncertain else cell
    if re.match(r"第.{1,6}[章节篇]|chapter\s|section\s", text, re.IGNORECASE):
        return None
    return previous


def apply_document_evidence(tables: list[Table], blocks: list[Cell]) -> None:
    """Collect document defaults after parsing, including any conflicting late notes."""
    declarations: dict[str, dict] = {}
    single = None
    dual = False
    for ordinal, block in enumerate(blocks, 1):
        text = block.text
        if block.uncertain or not text:
            continue
        for code in declared_currencies(text):
            loc = block.location
            declarations.setdefault(code, {
                **loc, "kind": "currency_declaration", "page": loc.get("page"),
                "paragraph": loc.get("paragraph") or loc.get("block") or ordinal,
            })
        if _SINGLE_ENTITY.search(text):
            single = single or block
        if (len(text) <= 80 and not re.search(r"[。！？!?.]", text)
                and not re.search(r"\b(?:AASB|IFRS|IAS|ASC)\s*\d+|exclude|not consolidated", text, re.IGNORECASE)
                and ((_MAIN_STATEMENT.search(text) and scope_of(text) in {"合并", "母公司"})
                     or _DUAL_TITLE.search(text))):
            dual = True
    if single:
        dual = dual or any(scope_of(t.section) in {"合并", "母公司"} or any(
            _clean_text(c.text) in _COLUMN_SCOPE for row in t.rows[:5] for c in row[1:]
        ) for t in tables)
    for table in tables:
        if single and not dual:
            table.single_entity = single
        if declarations:
            # A standalone code outside the grid is a default, not a 1x scale.
            table.context = [c for c in table.context if not (
                not UNIT.search(c.text)
                and declared_currencies(c.text)
                and unit_in_legend(c.text) in {"澳元", "美元", "元", "港元", "欧元", "英镑", "日元"}
            )]
            table.usd_evidence = []
            if len(declarations) == 1 and next(iter(declarations)) in MONEY_CODES:
                table.currency_declaration = next(iter(declarations.items()))
            elif len(declarations) > 1:
                table.currency_conflict = True


def is_note_boundary(text: str) -> bool:
    return bool(_NOTE_TITLE.search(text) or _OTHER_ENTITY.search(text))


def scope_of(text: str) -> str:
    if _DUAL_TITLE.search(text):
        return ""
    text = re.sub(r"无(?:需合并的)?子公司|不存在纳入合并范围的子公司", "", text)
    names = {
        "consolidated": "合并", "parent company": "母公司",
        "本集团": "合并", "本集團": "合并", "单主体": "single_entity", "单主体口径": "single_entity",
        "合併": "合并", "綜合": "合并", "本公司": "母公司",
    }
    scopes = {names.get(s.lower(), s) for s in SCOPES.findall(text)}
    return next(iter(scopes)) if len(scopes) == 1 else ""


def restatement_label(text: str) -> bool:
    normalized = "".join(_clean_text(text).casefold().split()).strip("()（）")
    return normalized in _RESTATEMENT_LABELS


def number_of(text: str) -> tuple[str | None, str]:
    text = unicodedata.normalize("NFKC", _clean_text(text)).strip()
    units = INLINE_UNIT.search(text)
    unit = units[0] if units else ""
    raw = text[:units.start()].strip() if units else text
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1].strip()
    if len(raw) > 32 or not NUMBER.fullmatch(raw):
        return None, unit
    return str(Decimal(raw.replace(",", ""))), unit


def period_headers(
    row: list[Cell], *, fiscal: bool = False, worksheet: bool = False,
) -> dict[int, Cell]:
    if not row:
        return {}
    if worksheet:
        tagged = {
            i: c for i, c in enumerate(row[1:], 1)
            if _EXCEL_PERIOD.fullmatch(_clean_text(c.text))
        }
        if tagged and all(
            i in tagged or not _clean_text(c.text) or _AUX_COLUMN.fullmatch(_clean_text(c.text))
            for i, c in enumerate(row[1:], 1)
        ):
            return tagged
    cleaned_label = _clean_text(row[0].text)
    found = {
        i: c for i, c in enumerate(row)
        if i and _extract_year(c.text) and (
            _is_period_cell(c.text) or not _AUX_COLUMN.fullmatch(_clean_text(c.text))
        )
    }
    # Guard against rows where a stray sentence mentions a year (e.g., "Revenue in 2024 grew").
    found = {
        i: c for i, c in found.items()
        if not re.search(r"[。.!！？?]|(?<![a-z])(?:the|and|for|with|from|to)\s+\w+\s+(?:19|20)\d{2}",
                         _clean_text(c.text), re.IGNORECASE)
        or _is_period_cell(c.text)
    }
    if not found:
        return {}
    if fiscal:
        return found if all(
            _extract_year(c.text) for c in row[1:] if _clean_text(c.text)
        ) else {}
    non_empty_rest = [
        (i, _clean_text(c.text)) for i, c in enumerate(row[1:], 1)
        if c is not row[0] and _clean_text(c.text)
    ]
    all_period_or_aux = all(i in found or _AUX_COLUMN.fullmatch(txt) for i, txt in non_empty_rest)
    label_is_header = (
        not cleaned_label
        or cleaned_label.casefold() in _LABEL_HEADERS
        or html_unit_legend(cleaned_label)
    )
    if label_is_header and (all_period_or_aux or (len(found) >= 1 and len(found) == len(non_empty_rest))):
        return found
    if all_period_or_aux and all(
        re.search(r"年|财年|財年|\bFY\b|\bQ[1-4]\b|[/\-–—]", chinese_year_to_ascii(_clean_text(c.text)), re.IGNORECASE)
        or _is_date_header(c.text)
        for c in found.values()
    ) and not re.search(r"人数|人數|数量|數量|台|辆|輛|家|个|個|笔|筆|次|件", cleaned_label):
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


def _group_evidence(tables: list[Table], correction: bool, metadata: dict) -> dict[int, list[Cell]]:
    """Only sibling statements may inherit a uniquely supported group basis."""
    evidence: dict[int, list[Cell]] = {}
    companions = []
    mixed = metadata.get("scope") == "母公司" or any(
        info.get("scope") == "母公司" for key in ("excel_sheets", "html_tables")
        for info in metadata.get(key, {}).values()
    )
    for index, table in enumerate(tables):
        if not table.is_worksheet and not correction:
            continue
        headings = [*table.context, *(row[0] for row in table.rows[:8] if row and row[0].text)]
        titles = [table.section, *(c.text for c in headings)]
        if any(is_note_boundary(part) for part in titles):
            continue
        if any(scope_of(part) == "母公司" for part in titles):
            mixed = True
            continue
        if table.is_worksheet:
            for c in headings:
                match = _GROUP_STATEMENT.search(_clean_text(c.text))
                if match and not c.uncertain:
                    if match[0].lower().startswith("group"):
                        evidence[index] = [c]
                    else:
                        companions.append(index)
                    break
        if not correction:
            continue
        # Parent-attributable and minority amounts together identify a group
        # statement even when the correction notice omits its original title.
        labels = {re.sub(r"\s+", "", row[0].text): row[0]
                  for row in table.rows if row and not row[0].uncertain}
        parent = next((c for name, c in labels.items() if re.search(
            r"归属于母公司(?:股东|所有者)(?:的)?(?:权益|净利润)", name,
        )), None)
        minority = next((c for name, c in labels.items()
                         if name in {"少数股东权益", "少数股东损益"}), None)
        if parent and minority:
            evidence[index] = [parent, minority]
        elif any({"更正前", "更正后"} <= {c.text.strip() for c in row} for row in table.rows):
            companions.append(index)
    if evidence and not mixed:
        basis = next(iter(evidence.values()))
        for index in companions:
            evidence.setdefault(index, basis)
    return evidence


_COLUMN_SCOPE = {
    "合并": "合并", "合併": "合并", "集团": "合并", "本集团": "合并",
    "公司": "母公司", "母公司": "母公司", "本公司": "母公司", "本行": "母公司",
}


def _parallel_scopes(row: list[Cell], periods: dict[int, Cell]) -> dict[int, Cell]:
    """Only interpret standalone 公司 in a paired group/company heading."""
    cells = [c for c in row if _clean_text(c.text) in _COLUMN_SCOPE]
    scopes = {_COLUMN_SCOPE[_clean_text(c.text)] for c in cells}
    if scopes not in ({"合并", "母公司"}, {"合并"}):
        return {}
    if any(c.uncertain for c in cells):
        return {}
    if all(i < len(row) and _clean_text(row[i].text) in _COLUMN_SCOPE for i in periods):
        return {i: row[i] for i in periods}
    # PDF layout sometimes places the first right-aligned qualifier in column zero.
    aligned = {}
    for i, period in periods.items():
        box = period.location.get("bbox")
        matches = [c for c in cells if box and c.location.get("bbox")
                   and abs(c.location["bbox"][2] - box[2]) <= 5]
        if len(matches) != 1:
            return {}
        aligned[i] = matches[0]
    return aligned


_STANDARD = r"国际财务报告准则|國際財務報告準則|公认会计准则|公認會計準則|通用会计准则|通用會計準則"
BASIS_MARKER = re.compile(
    rf"(?P<non_gaap>非(?:{_STANDARD})|非准则|经调整|經調整|"
    r"(?<![a-z])(?:non[\s\-‐‑–]*(?:ifrs|gaap)|adjusted)(?![a-z]))"
    rf"|(?P<gaap>{_STANDARD}|法定(?:准则|口径)?|(?<![a-z])(?:ifrs|gaap)(?![a-z]))",
    re.IGNORECASE,
)


def _explicit_basis(text: str, *, reject_dual: bool = False) -> Literal["", "gaap", "non_gaap"]:
    found = {m.lastgroup for m in BASIS_MARKER.finditer(text)}
    if reject_dual and len(found) > 1:
        return ""
    if "non_gaap" in found:
        return "non_gaap"
    if "gaap" in found:
        return "gaap"
    return ""


def accounting_basis(text: str) -> Literal["gaap", "non_gaap"]:
    return "non_gaap" if _explicit_basis(text) == "non_gaap" else "gaap"


def _resolve_accounting_basis(
    row_text: str, col_text: str, table_text: str,
) -> Literal["gaap", "non_gaap"]:
    """Resolve basis by specificity: row label > column/parent header > table context."""
    for layer, reject_dual in ((row_text, False), (col_text, True), (table_text, True)):
        resolved = _explicit_basis(layer, reject_dual=reject_dual)
        if resolved:
            return resolved
    return "gaap"


def extract_values(tables: list[Table], metadata: dict) -> list[dict]:
    out = []
    declared_end = ""
    if metadata.get("fiscal_year_end"):
        cutoff = date.fromisoformat("2000-" + metadata["fiscal_year_end"])
        declared_end = f"{cutoff.month}月{cutoff.day}日"
    correction = bool(
        metadata.get("document_type") == "correction" or metadata.get("supersedes_document_id")
    )
    group_sources = _group_evidence(tables, correction, metadata)
    for table_idx, table in enumerate(tables):
        html_info = metadata.get("html_tables", {}).get(str(table.html_index), {})
        sheet_scope = metadata.get("excel_sheets", {}).get(table.section, {}).get("scope", "") \
            if table.is_worksheet else ""
        context = list(table.context)
        periods: dict[int, Cell] = {}
        # None means there was no group header. An empty map means its periods are unknown.
        period_captions: dict[int, Cell] | None = None
        column_periods: dict[int, Cell] = {}
        column_context: dict[int, list[Cell]] = {}
        basis_header: Cell | None = None
        scope_headers: dict[int, Cell] = {}
        column_percent: set[int] = set()
        parents: list[Cell] = []
        parents_with_indented_children: set[int] = set()
        year_end = ""
        currency = html_info.get("currency") or metadata.get("currency", "")
        usd_evidence = table.usd_evidence if not currency else []
        if usd_evidence:
            currency = "USD"
        declaration = table.currency_declaration if not currency else None
        allow_bare_dollar = not (declaration or table.currency_conflict)
        group_evidence = group_sources.get(table_idx, [])
        if table.chapter_scope and _MAIN_STATEMENT.search(table.section):
            group_evidence = [table.chapter_scope]
        for row_idx, row in enumerate(table.rows):
            label = _clean_text(row[0].text) if row else ""
            inline_years = {}
            if table.html_index is not None and (
                label.casefold() in {"", "item", "period", "项目", "項目"} or html_unit_legend(label)
            ):
                groups = {i: c for i, c in enumerate(row[1:], 1)
                          if c is not row[0] and _PERIOD_GROUP.match(_clean_text(c.text))}
                if groups:
                    period_captions = {
                        i: c for i, c in groups.items()
                        if _statement_period(c.text) or _clean_text(c.text).casefold() == "year ended"
                    }
                    if label and html_unit_legend(label):
                        context.append(row[0])
                    inline_years = {i: c for i, c in period_captions.items() if _extract_year(c.text)}
                    if not inline_years:
                        periods = {}
                        continue
            label_period = _statement_period(label) if table.html_index is not None else None
            found = inline_years or period_headers(
                row, fiscal=label_period is not None, worksheet=table.is_worksheet,
            )
            if found:
                parents.clear()
                basis_header = row[0] if BASIS_MARKER.search(label) else None
                column_periods = dict.fromkeys(found, row[0]) if label_period else (period_captions or {})
                periods = found if period_captions is None else {
                    i: c for i, c in found.items() if i in column_periods
                }
                if (table.html_index is not None and not row[0].uncertain
                        and re.match(r"^(?:fiscal )?years? ended\b", label, re.IGNORECASE)):
                    column_periods = dict.fromkeys(periods, row[0])
                # Propagate merged period header cells across trailing empty columns when the
                # immediately following row provides sub-column qualifiers (e.g., 更正前/影响数/更正后).
                if (not table.html_index and not table.is_worksheet
                        and row_idx + 1 < len(table.rows)):
                    next_row = table.rows[row_idx + 1]
                    if (len(next_row) >= len(row) and any(_clean_text(c.text) for c in next_row[1:])
                            and all(not _clean_text(c.text)
                                    or _clean_text(c.text) in _COLUMN_QUALIFIERS
                                    or restatement_label(c.text)
                                    or _PERCENT_COLUMN.search(_clean_text(c.text))
                                    for c in next_row[1:])
                            and not any(number_of(c.text)[0] is not None for c in next_row[1:])):
                        expanded = dict(periods)
                        for col_i in sorted(periods):
                            span_cell = periods[col_i]
                            j = col_i + 1
                            while j < len(row) and not _clean_text(row[j].text):
                                if j < len(next_row) and _clean_text(next_row[j].text):
                                    expanded[j] = span_cell
                                    j += 1
                                else:
                                    break
                        periods = expanded
                fiscal_ends = {caption[1] for cell in column_periods.values()
                               if (caption := _statement_period(cell.text)) and caption[0] == "year"}
                year_end = next(iter(fiscal_ends)) if len(fiscal_ends) == 1 else (
                    declared_end if not fiscal_ends else ""
                )
                period_captions = None
                column_context = {}
                scope_headers = _parallel_scopes(table.rows[row_idx - 1], periods) if row_idx else {}
                column_percent = {
                    i for i, c in periods.items() if _PERCENT_COLUMN.search(_clean_text(c.text))
                }
                if label and unit_in_legend(label, currency or (declaration[0] if declaration else "")):
                    context.append(row[0])
                for i, cell in enumerate(row):
                    if i and _clean_text(cell.text):
                        column_context.setdefault(i, []).append(cell)
                continue
            if any(_clean_text(c.text) for c in row):
                period_captions = None
            if periods and (paired := _parallel_scopes(row, periods)):
                scope_headers = paired
                continue
            # Column qualifier / restatement sub-header row
            if periods and any(_clean_text(c.text) for c in row[1:]) and all(
                not _clean_text(c.text)
                or _clean_text(c.text) in _COLUMN_QUALIFIERS
                or BASIS_MARKER.fullmatch(_clean_text(c.text))
                or restatement_label(c.text)
                for c in row[1:]
            ) and not any(number_of(c.text)[0] is not None for c in row[1:]):
                for i, cell in enumerate(row[1:], 1):
                    txt = _clean_text(cell.text)
                    if txt:
                        column_context.setdefault(i, []).append(cell)
                        if _PERCENT_COLUMN.search(txt):
                            column_percent.add(i)
                continue
            # Per-column unit/note sub-header row (e.g., ['', '', 'Notes', 'RMB’000', 'RMB’000'])
            if (periods and (not label or _NON_LABEL_HEADER.fullmatch(label))
                    and any(_clean_text(c.text) for c in row[1:])
                    and not any(number_of(c.text)[0] is not None for c in row[1:])
                    and all(not _clean_text(c.text)
                            or _NON_LABEL_HEADER.fullmatch(_clean_text(c.text))
                            or unit_in_legend(c.text, currency)
                            or _PERCENT_COLUMN.search(_clean_text(c.text))
                            or html_unit_legend(_clean_text(c.text))
                            for c in row[1:])):
                for i, cell in enumerate(row[1:], 1):
                    txt = _clean_text(cell.text)
                    if txt:
                        column_context.setdefault(i, []).append(cell)
                        if _PERCENT_COLUMN.search(txt) and not unit_in_legend(txt, currency):
                            column_percent.add(i)
                continue
            # Handle bilingual label rows where col 0 is empty and col 1 holds text label
            label_cell = row[0] if row else None
            if not label and periods and len(row) > 1 and 1 not in periods:
                alt = _clean_text(row[1].text)
                if alt and not _NON_LABEL_HEADER.fullmatch(alt) and number_of(alt)[0] is None:
                    label = alt
                    label_cell = row[1]
            if periods and label and label_cell is row[0]:
                total = re.search(r"^(?:sub)?total\b|合计|合計|小计|小計|总计|總計", label, re.IGNORECASE)
                empty = all(c is label_cell or not _clean_text(c.text) for c in row[1:])
                if total:
                    parents.clear()
                elif (empty and not html_unit_legend(label) and not UNIT.search(label)
                      and not _is_pure_period_label(label) and not _is_date_header(label)
                      and not _NON_LABEL_HEADER.fullmatch(label)
                      and not scope_of(label) and not _MAIN_STATEMENT.search(label)
                      and number_of(label)[0] is None):
                    while parents and label_cell.indent <= parents[-1].indent:
                        parents.pop()
                    parents.append(label_cell)
                    continue
                elif not empty:
                    while parents and label_cell.indent <= parents[-1].indent and (
                        id(parents[-1]) in parents_with_indented_children or label_cell.bold
                        or label_cell.indent < parents[-1].indent
                    ):
                        parents.pop()
                if parents and label_cell.indent > parents[-1].indent:
                    parents_with_indented_children.add(id(parents[-1]))
            if not periods or len(row) == 1 or not label or not any(_clean_text(c.text) for c in row[1:]):
                context.extend(c for c in row if _clean_text(c.text))
                continue
            if (UNIT.search(" ".join(_clean_text(c.text) for c in row))
                    or html_unit_legend(label)) and not any(
                number_of(c.text)[0] is not None for c in row[1:]
            ):
                context.extend(c for c in row if _clean_text(c.text))
                continue
            # Bilingual row label: English in col 0 + Chinese in col 1 (e.g., HK annual reports)
            metric_label = label
            extra_label_cells: list[Cell] = []
            if (periods and min(periods) >= 2 and len(row) > 1 and row[0] is label_cell):
                col1 = _clean_text(row[1].text)
                if (col1 and number_of(col1)[0] is None
                        and not _NON_LABEL_HEADER.fullmatch(col1)
                        and not _AUX_COLUMN.fullmatch(col1)
                        and not re.fullmatch(r"\d{1,3}(?:\.\d+)?", col1)
                        and re.search(r"[\u3400-\u9fff]", col1)
                        and not re.search(r"[\u3400-\u9fff]", label)):
                    metric_label = f"{label} {col1}"
                    extra_label_cells.append(row[1])
            metric = _ROW_PREFIX.sub("", metric_label)
            metric = _NEGATIVE_SIGN_NOTE.sub("", metric)
            metric = _ROW_UNIT.sub("", metric).strip()
            if table.is_worksheet:
                metric = _EXCEL_PERCENT_LABEL.sub("", metric)
            if _is_pure_period_label(metric):
                continue
            parent_metric = " > ".join(_clean_text(c.text).rstrip(":：").strip() for c in parents)
            unit_metric = f"{metric} {parent_metric}".strip()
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
                cell_text = _clean_text(cell.text)
                key = id(cell), id(period), id(column_periods.get(i))
                if key in seen or cell_text == "$" or (not cell_text and not cell.uncertain):
                    continue
                seen.add(key)
                value, cell_unit = number_of(cell.text)
                qualifiers = [period, *column_context.get(i, [])]
                col_headers = [period, *qualifiers[1:]]
                headers = [period, label_cell, *extra_label_cells, *qualifiers[1:], *context]
                is_pct_col = i in column_percent
                # Hierarchical unit resolution:
                # cell > row label > column header > table legend / immediate heading
                # > inherited section-wide / page-header unit declaration.
                row_unit = _ROW_UNIT.search(metric_label)
                explicit_unit = "".join(unicodedata.normalize("NFKC", row_unit[1]).split()) \
                    if row_unit else ""
                row_pct = "%" if (not explicit_unit and re.search(r"[%％]", metric_label)) else ""
                col_units = [(c, metric_unit(unit_metric, c.text, currency, allow_bare_dollar=allow_bare_dollar))
                             for c in col_headers]
                ctx_units = [(c, metric_unit(unit_metric, c.text, currency, allow_bare_dollar=allow_bare_dollar))
                             for c in [label_cell, *context]]
                inherited_units = [
                    (c, metric_unit(unit_metric, c.text, currency, allow_bare_dollar=allow_bare_dollar))
                    for c in table.inherited_context
                ]
                used_inherited = False
                if is_pct_col:
                    col_units = [(c, "%") for c in col_headers if _PERCENT_COLUMN.search(_clean_text(c.text))]
                    units = col_units
                    unit = cell_unit or explicit_unit or row_pct or "%"
                else:
                    if table.is_worksheet and re.search(r"shares \(in m\)$", metric, re.IGNORECASE):
                        ctx_units = [(label_cell, "百万股")]
                        col_units = []
                        inherited_units = []
                    col_unit_opts = {u for _, u in col_units if u and u not in {"%", "％"}}
                    ctx_unit_opts = {u for _, u in ctx_units if u and u not in {"%", "％"}}
                    inh_unit_opts = {u for _, u in inherited_units if u and u not in {"%", "％"}}
                    if cell_unit:
                        unit = cell_unit
                        units = []
                    elif explicit_unit or row_pct:
                        unit = explicit_unit or row_pct
                        units = []
                    elif len(col_unit_opts) == 1:
                        unit = next(iter(col_unit_opts))
                        units = [(c, u) for c, u in col_units if u == unit]
                    elif len(ctx_unit_opts) == 1:
                        unit = next(iter(ctx_unit_opts))
                        units = [(c, u) for c, u in ctx_units if u == unit]
                    elif len(ctx_unit_opts) == 0 and len(inh_unit_opts) == 1:
                        unit = next(iter(inh_unit_opts))
                        units = [(c, u) for c, u in inherited_units if u == unit]
                        used_inherited = True
                    else:
                        units = [(c, u) for c, u in [*col_units, *ctx_units] if u]
                        all_opts = {u for _, u in units if u}
                        unit = next(iter(all_opts)) if len(all_opts) == 1 else ""
                inherited_currency = False
                if declaration and not unit and not cell_unit and not row_pct and not explicit_unit:
                    # A document declaration supplies the currency only, never the table scale.
                    default, _ = declaration
                    candidates = [*col_headers, *context, *table.inherited_context]
                    inferred = [(c, metric_unit(unit_metric, c.text, default)) for c in candidates
                                if not unit_in_legend(c.text, allow_bare_dollar=False)]
                    if not any(u for _, u in inferred) and re.match(r"^\(?[+-]?\s*\$", cell_text):
                        inferred.append((cell, metric_unit(unit_metric, "$", default)))
                    options = {u for _, u in inferred if u}
                    if len(options) == 1 and not any(u for _, u in [*col_units, *ctx_units, *inherited_units]):
                        unit = options.pop()
                        units = [(c, u) for c, u in inferred if u]
                        inherited_currency = True
                if value is None and unit:
                    value, _ = number_of(remove_currency_prefix(cell.text, unit))
                code = FACT_UNITS.get(unit.removesuffix("/股"), ("", 0))[0]
                if code in MONEY_CODES:
                    if col_units and any(u for _, u in col_units):
                        currency_sources = col_headers
                    elif used_inherited:
                        currency_sources = [*col_headers, *table.inherited_context]
                    else:
                        currency_sources = [*col_headers, *context]
                    declared = {
                        FACT_UNITS[found][0]
                        for c in currency_sources
                        if (found := unit_in_legend(
                            c.text, currency, allow_bare_dollar=allow_bare_dollar,
                        )) in FACT_UNITS
                        and FACT_UNITS[found][0] in MONEY_CODES
                    }
                    if (currency and currency != code) or (declared and declared != {code}):
                        unit = ""
                # A subsidiary can itself publish consolidated figures. Its scope is
                # never interchangeable with the filing entity's consolidated scope.
                nearby = " ".join([table.section, *(_clean_text(c.text) for c in headers)])
                scope = ""
                inferred_scope = False
                isolated_scope = is_note_boundary(nearby)
                if not _OTHER_ENTITY.search(nearby):
                    scope = scope_of(period.text)
                    if not _NOTE_TITLE.search(nearby):
                        if i in scope_headers:
                            scope = _COLUMN_SCOPE[_clean_text(scope_headers[i].text)]
                        elif _DUAL_TITLE.search(nearby) and not scope:
                            isolated_scope = True
                        else:
                            scope = scope or scope_of(table.section) or sheet_scope
                        if not isolated_scope and not scope and table.infer_scope_from_context:
                            scope = scope_of(nearby)
                        if not isolated_scope:
                            scope = scope or html_info.get("scope") or metadata.get("scope", "")
                        if not isolated_scope and not scope and group_evidence and not SCOPES.search(nearby):
                            scope = "合并"
                            inferred_scope = True
                        if not isolated_scope and not scope and table.single_entity and not SCOPES.search(
                            _SINGLE_ENTITY.sub("", nearby)
                        ):
                            scope = "single_entity"
                period_year = _extract_year(period.text)
                supporting = [period.location, label_cell.location, *(c.location for c in extra_label_cells)]
                if i in scope_headers:
                    supporting.append(scope_headers[i].location)
                if label_cell.continuation:
                    supporting.append(label_cell.continuation)
                supporting.extend(c.location for c in parents)
                supporting.extend(c.location for c, match in units if match)
                if (usd_evidence and unit and any(
                    match and not unit_in_legend(c.text) for c, match in units
                )):
                    supporting.extend(c.location for c in usd_evidence)
                supporting.extend(c.location for c in col_headers if c is not period)
                supporting.extend(c.location for c in headers if SCOPES.search(c.text))
                if inherited_currency and declaration and unit:
                    supporting.append(declaration[1])
                if scope == "single_entity" and table.single_entity:
                    supporting.append(table.single_entity.location)
                if inferred_scope:
                    supporting.extend(c.location for c in group_evidence)
                version_tag = _version_tag(qualifiers, correction_doc=correction)
                restated = [
                    c for c in qualifiers
                    if not c.uncertain and _RESTATED_PERIOD.search(_clean_text(c.text))
                ]
                supporting.extend(c.location for c in restated)
                is_restated = version_tag == "after_restatement"
                period_text = _clean_text(period.text)
                if correction:
                    combined = re.fullmatch(
                        r"(\d{4})年(?:12月31日|6月30日)[和及]\1年(年?年度|半年度)",
                        re.sub(r"\s+", "", period_text),
                    )
                    if combined:
                        period_text = combined[1] + ("年上半年" if combined[2] == "半年度" else "年度")
                forecast = re.search(r"预计|預計|预测|預測|展望|预算|預算|\b(?:forecast|budget|outlook|guidance)\b",
                                     " ".join([table.section, *(_clean_text(c.text) for c in qualifiers)]),
                                     re.IGNORECASE)
                column_forecast = re.search(r"(?:19|20)\d{2}\s*[Ee](?![a-zA-Z])", period_text)
                explicit_actual = any(_clean_text(c.text) in {"实际值", "實際值"} for c in qualifiers)
                fiscal_end = period_end = period_kind = ""
                caption_cell = column_periods.get(i)
                caption = (
                    _statement_period(caption_cell.text)
                    if caption_cell is not None
                    else _statement_period(period.text)
                )
                if caption_cell and _clean_text(caption_cell.text).casefold() == "year ended":
                    caption = _statement_period("year ended " + period.text)
                if (not caption and caption_cell and not caption_cell.uncertain
                        and re.match(r"^(?:fiscal )?years? ended\b", _clean_text(caption_cell.text), re.IGNORECASE)
                        and _is_date_header(period.text)
                        and (mdy := _DATE_MDY.fullmatch(_clean_text(period.text)))):
                    caption = ("year", f"{_MONTH_ABBR[mdy[1].lower()]}月{int(mdy[2])}日")
                if caption is not None and period_year:
                    period_kind, period_end = caption
                    if caption_cell is not None:
                        supporting.append(caption_cell.location)
                    period_text, fiscal_end = _statement_period_label(period_year, caption, year_end)
                _, fiscal_labels = normalize_fiscal_years(period.text)
                label_year = fiscal_labels.get(int(period_year)) if period_year else None
                fy_ctx = " ".join(_clean_text(c.text) for c in [*table.context, *qualifiers])
                if not label_year and period_year and _NON_DEC_FY_END.search(fy_ctx):
                    y = int(period_year)
                    label_year = f"{y - 1}/{str(y)[-2:]}"
                if not period_end and period_year:
                    as_at = re.search(
                        r"\bas\s+at\s+(?:(\d{1,2})\s+(June|March|September|January|May|December)|"
                        r"(June|March|September|January|May|December)\s+(\d{1,2}))\b",
                        fy_ctx, re.IGNORECASE,
                    )
                    if as_at:
                        day = int(as_at[1] or as_at[4])
                        mon_word = (as_at[2] or as_at[3])[:3].lower()
                        if mon_word in _MONTH_ABBR:
                            period_end = f"{_MONTH_ABBR[mon_word]}月{day}日"
                            period_kind = "point"
                fiscal_info = {"fiscal_year_label": label_year} if label_year else {}
                evidence = [cell, label_cell, *parents, *extra_label_cells, *qualifiers,
                            *(c for c, match in units if match)]
                if basis_header:
                    evidence.append(basis_header)
                    supporting.append(basis_header.location)
                if caption_cell:
                    evidence.append(caption_cell)
                if i in scope_headers:
                    evidence.append(scope_headers[i])
                if any(c.uncertainty_kind == "ocr_uncertain" for c in evidence):
                    uncertainty = "ocr_uncertain"
                elif (any(c.uncertain for c in evidence) or len(metric.strip()) < 2
                      or (isolated_scope and not scope) or value is None
                      or len(cell_periods[id(cell)]) > 1 or not period_year):
                    uncertainty = "parse_incomplete"
                else:
                    uncertainty = ""
                location = {**cell.location, **fiscal_info, "headers": _unique(supporting)}
                basis = _resolve_accounting_basis(
                    " ".join([metric, *(_clean_text(c.text) for c in extra_label_cells)]),
                    " ".join([
                        parent_metric,
                        basis_header.text if basis_header else "",
                        caption_cell.text if caption_cell else "",
                        *(_clean_text(c.text) for c in col_headers),
                    ]),
                    " ".join([
                        table.section,
                        *(_clean_text(c.text) for c in context),
                        *(c.text for c in table.inherited_context),
                    ]),
                )
                out.append({
                    "accounting_basis": basis,
                    "metric": metric, "parent_metric": parent_metric, "period": period_text, **fiscal_info,
                    **({"fiscal_year_end": fiscal_end} if fiscal_end else {}),
                    **({"period_end": period_end, "period_kind": period_kind} if period_end else {}),
                    "year": int(period_year) if period_year else None,
                    "value": value, "raw": cell.text, "unit": unit, "scope": scope,
                    "uncertain": bool(uncertainty), "uncertainty_kind": uncertainty,
                    "prediction": bool((column_forecast or forecast) and not explicit_actual),
                    "restated": is_restated,
                    "version_tag": version_tag,
                    "section": table.section, "location": location,
                })
    default_scope = metadata.get("scope") or primary_scope(out)
    for row in out:
        if row["prediction"] and not row["scope"] and not row["uncertain"]:
            row["scope"] = default_scope
        if not row["uncertain"] and not (row["unit"] and row["scope"]):
            row.update(uncertain=True, uncertainty_kind="parse_incomplete")
    return out


def _unique(positions: list[dict]) -> list[dict]:
    return [p for i, p in enumerate(positions) if p not in positions[:i]]
