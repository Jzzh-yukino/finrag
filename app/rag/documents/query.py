"""Guard and answer for questions grounded in imported disclosure values."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise

from app.core.config import get_settings
from app.rag.accounting_ontology import accounting_kind, is_expense_or_outflow
from app.rag.answer_review import review_attribution
from app.rag.as_of import available_by, split_cutoff
from app.rag.documents.assistance import (
    EXACT_ALIAS_GROUPS,
    asks_cause,
    is_authorized,
    select_candidate_rows,
    select_operand_rows,
    to_simplified,
)
from app.rag.documents.catalog import select_passages, select_values
from app.rag.documents.tables import (
    BASIS_MARKER,
    YEAR,
    accounting_basis,
    chinese_year_to_ascii,
    normalize_fiscal_years,
    scope_of,
)
from app.rag.units import FACT_UNITS, MONEY_CODES, comparable_units, converted_value


def _requests_self_forecast(question: str) -> bool:
    """Quoted outlooks and instructions not to forecast are not self-forecast requests."""
    for match in re.finditer(r"(?:帮我|替我|请|你|自行)\s*预测", question):
        if not re.search(
            r"(?:不|不要|请勿|禁止|无需|避免|不能|不得|别|不需要)(?:再|你)?\s*$",
            question[:match.start()],
        ):
            return True
    return bool(re.match(r"^预测(?!报告|表|值|数据).{0,40}未来.{0,6}年", question))

_METRIC_ALIASES = {
    "营业收入": ("营业收入", "营收", "总收入", "revenue", "revenues", "total revenue", "total revenues"),
    "归母净利润": ("归母净利润", "归属于母公司股东的净利润", "归母净利"),
    "净利润": ("净利润", "net income", "net profit"),
    "总资产": ("总资产", "资产总计", "total assets"),
    "net profit attributable to dpag shareholders": (
        "net profit attributable to dpag shareholders", "德意志邮政股份公司股东应占净利润",
    ),
    "基本每股收益": ("基本每股收益",),
    "稀释每股收益": ("稀释每股收益",),
    "每股收益": ("每股收益",),
}
_HTML_STATEMENT_REFERENCE = re.compile(
    r"在\s*([a-z][a-z &'’.()-]*?\b(?:statements?|sheets?)\b[a-z &'’.()-]*)\s*中",
    re.IGNORECASE,
)
_WORKSHEET_REFERENCE = re.compile(r"在\s*「([^」]+)」\s*工作表")
_YEAR_END = re.compile(r"(?:年度|财年|年)(?:末|底)|year[- ]end", re.IGNORECASE)
_CHINESE_CAUSES = ("主要受", "主要由于", "主要因为", "主要系", "主要原因是", "归因于")
_ENGLISH_CAUSES = ("mainly due to", "primarily driven by", "largely driven by", "reflecting")
_PER_SHARE_QUERY = re.compile(
    r"每股|(?<![a-z0-9])(?:per[- ]share|(?:basic|diluted)\s+eps|eps)(?![a-z0-9])",
    re.IGNORECASE,
)
_RATIO_QUERY = re.compile(
    r"(?:毛利|净利|营业利润|经营利润|经营盈利|盈利|利润|收益|费用|研发费用|研发|管理费用|"
    r"销售费用|财务费用|资产负债|资本充足|不良贷款?|不良|拨备覆盖|净资产收益|总资产收益|"
    r"股息|分红|有效税|所得税|税|流动|速动|现金|回报|转换|增长|变动|收入|营收|成本|"
    r"债务|权益|资产)率"
    r"|净息差|净利差|比例|占比|比重|比率|倍数|杠杆|个百分点|基点|%|％"
    r"|(?<![a-z0-9])(?:margin|ratio|roe|roa|roic|nim|npl|yield|payout|multiple|leverage|"
    r"bps|percent|percentage)(?![a-z0-9])",
    re.IGNORECASE,
)
_MONETARY_QUERY = re.compile(
    r"营业收入|营收|总收入|收入|收益|利润|盈利|溢利|毛利|成本|费用|开支|支出|减值|"
    r"税费|所得税|资产|负债|权益|现金|货币资金|存货|应收|应付|股利|股息|派息|分红|"
    r"余额|金额|资本"
    r"|(?<![a-z0-9])(?:revenue|revenues|sales|turnover|income|profit|profits|earnings|"
    r"cost|costs|expense|expenses|expenditure|impairment|tax|taxes|asset|assets|"
    r"liability|liabilities|equity|cash|inventory|inventories|receivable|receivables|"
    r"payable|payables|dividend|dividends|balance|amount|capex|ebit)(?![a-z0-9])",
    re.IGNORECASE,
)


def _question_dimension(question: str, operation: str = "") -> str:
    """Detect expected unit dimension for dimension guardrails before row selection."""
    norm = to_simplified(question)
    if operation == "yoy":
        norm = re.sub(
            r"同比(?:增[长加减]?|下降|上升|下滑|变动|变化)?(?:了)?(?:率|比例|幅度)?",
            " ",
            norm,
        )
    if operation == "share":
        # Share calculations (A / B) operate on monetary line items, not % rows.
        return "monetary"
    if _PER_SHARE_QUERY.search(norm):
        return "per_share"
    if _RATIO_QUERY.search(norm):
        return "ratio"
    if _MONETARY_QUERY.search(norm):
        return "monetary"
    return "any"


def _unit_dimension(unit: str) -> str:
    text = (unit or "").strip()
    if not text:
        return "unknown"
    if "/股" in text or "／股" in text or re.search(r"\bper\s*share\b", text, re.IGNORECASE):
        return "per_share"
    if (text in {"%", "％", "倍", "个百分点", "個百分點", "bps", "x", "X"}
            or re.search(r"百分点|百分點|基点|基點|倍|%", text)):
        return "ratio"
    spec = FACT_UNITS.get(text)
    if (spec and spec[0] in MONEY_CODES) or (
        "股" not in text
        and re.search(r"(?:元|美元|港元|港币|欧元|日元|英镑|USD|EUR|HKD|CNY|RMB|GBP|JPY|AUD)", text, re.IGNORECASE)
    ):
        return "monetary"
    return "other"


def _matches_dimension(row: dict, dimension: str, *, allow_unknown: bool = False) -> bool:
    if dimension == "any":
        return True
    u_dim = _unit_dimension(row.get("unit", ""))
    if dimension == "ratio":
        return u_dim == "ratio"
    if dimension == "per_share":
        return u_dim == "per_share"
    if dimension == "monetary":
        return u_dim == "monetary" or (allow_unknown and u_dim == "unknown")
    return True


def _max_report_year(documents: list[dict], rows: list[dict]) -> int | None:
    years: list[int] = [
        int(r["year"]) for r in rows if not r.get("prediction") and r.get("year")
    ]
    for doc in documents:
        meta = doc.get("metadata") or {}
        if isinstance(meta.get("report_year"), int):
            years.append(meta["report_year"])
            continue
        date_text = meta.get("report_date") or ""
        try:
            parsed = date.fromisoformat(date_text)
        except (TypeError, ValueError):
            continue
        # Annual filings released Jan-Apr normally report the previous fiscal year.
        years.append(parsed.year - 1 if parsed.month <= 4 else parsed.year)
    return max(years) if years else None


def _attach_fallback_meta(
    result: dict,
    documents: list[dict],
    *,
    own_forecast: bool = False,
    future_out_of_range: bool = False,
) -> dict:
    if result.get("status") != "insufficient":
        return {**result, "fallback_eligible": False, "fallback_block_reason": ""}
    gap = result.get("evidence_gap") or ""
    refusal = result.get("refusal_reason") or ""
    answer = result.get("answer") or ""
    citations = result.get("retrieved", [])
    if any(c.get("uncertainty_kind") == "ocr_uncertain" for c in citations):
        reason = "uncertain_reading"
    elif gap == "报表口径不匹配":
        reason = "scope_mismatch"
    elif gap == "指定版本未匹配" or not documents:
        reason = "missing_document"
    elif not is_authorized(documents):
        reason = "unauthorized"
    elif own_forecast or "无法据此自行预测" in gap:
        reason = "self_forecast"
    elif gap == "运算超出可计算范围":
        reason = "unsupported_operation"
    elif gap == "负数列报语义不明确":
        reason = "ambiguous_negative_sign"
    elif (gap == "披露口径不唯一"
          or "不同披露给出的数值不同" in answer
          or "现有披露包含追溯调整" in answer):
        reason = "disclosure_conflict"
    elif gap in {"资料范围不明确", "计算范围不明确", "目标指标不唯一"}:
        reason = "scope_or_version_ambiguous"
    elif gap == "期间不明确":
        reason = "period_ambiguous"
    elif future_out_of_range:
        reason = "future_period_out_of_range"
    elif refusal == "answer_review_unavailable":
        reason = "answer_review_unavailable"
    elif "分母为零" in gap or "上期为负" in gap:
        reason = "math_undefined"
    elif gap == "操作数不可比":
        reason = "incomparable_operands"
    elif "无法确认明细互斥" in gap:
        reason = "non_additive_metrics"
    elif citations and all(c.get("uncertainty_kind") == "parse_incomplete" for c in citations):
        return {**result, "fallback_eligible": True, "fallback_block_reason": ""}
    elif "原文读数待核验" in gap:
        reason = "uncertain_reading"
    elif "金额单位" in gap or "报表口径" in gap:
        reason = "missing_unit_or_scope"
    else:
        return {**result, "fallback_eligible": True, "fallback_block_reason": ""}
    return {**result, "fallback_eligible": False, "fallback_block_reason": reason}


def _usable(row: dict) -> bool:
    return not row["uncertain"] and bool(row["unit"] and row["scope"] and row["location"])


def _fmt(value: str | Decimal) -> str:
    out = format(Decimal(value), "f")
    return out.rstrip("0").rstrip(".") if "." in out else out


def _distinct(rows: list[dict]) -> list[dict]:
    unique = {}
    for row in rows:
        key = (row["document"]["company"], row["scope"], row["unit"], Decimal(row["value"]),
               row["restated"], row.get("version_tag", ""), row["period"])
        unique.setdefault(key, row)
    return list(unique.values())


def _adjacent_week_years(a: dict, b: dict) -> bool:
    if (a["document"]["id"] != b["document"]["id"]
            or a.get("period_kind") != "year" or b.get("period_kind") != "year"
            or abs(a["year"] - b["year"]) != 1
            or a["location"].get("kind") != "html" or b["location"].get("kind") != "html"
            or a["location"].get("table") is None
            or a["location"]["table"] != b["location"].get("table")):
        return False
    ends = []
    for row in (a, b):
        match = re.fullmatch(r"(\d+)月(\d+)日", row.get("fiscal_year_end", ""))
        if not match:
            return False
        ends.append(date(row["year"], int(match[1]), int(match[2])))
    return abs((ends[0] - ends[1]).days) in {364, 371}


def _comparable(
    a: dict, b: dict, *, cross_quarter: bool = False, cross_basis: bool = False,
) -> bool:
    company = a["document"]["company"]
    if (a["scope"] != b["scope"] or not comparable_units(a["unit"], b["unit"])
            or (not cross_basis and a.get("accounting_basis", "gaap") != b.get("accounting_basis", "gaap"))
            or (a["document"]["id"] != b["document"]["id"]
                and not (company and company.casefold() == b["document"]["company"].casefold()))):
        return False
    if bool(a.get("fiscal_year_label")) != bool(b.get("fiscal_year_label")):
        return False
    if all(_statement_kind(r["section"]) == "balance" for r in (a, b)) or all(
        r.get("period_kind") == "point"
        and (r.get("accounting_kind") or accounting_kind(r["metric"], r["unit"], r["section"]))
        in {"stock", "stock_point_in_time"} for r in (a, b)
    ):
        return True
    spans = {"annual" if k == "year" else k for r in (a, b) if (k := r.get("period_kind"))}
    if len(spans) > 1:
        return False
    return _adjacent_week_years(a, b) or (
        (a.get("fiscal_year_end") or "12月31日") == (b.get("fiscal_year_end") or "12月31日")
        and (cross_quarter or _period_type(a["period"]) == _period_type(b["period"]))
    )


def _period_type(period: str) -> str:
    period = re.sub(r"追溯调整|调整[前后]|更正[前后]|经?重述[前后]?|restated", "", period, flags=re.IGNORECASE)
    period, _ = normalize_fiscal_years(period)
    return YEAR.sub("", chinese_year_to_ascii(period)).strip(" 年度()（）")


def _granularity(text: str) -> str:
    text = text.upper()
    quarter_number = {"一": "1", "二": "2", "三": "3", "四": "4", "两": "2"}
    cumulative = re.search(r"前([一二三四两1234])季|第?([一二三四1234])季度累计", text)
    if cumulative:
        raw = cumulative[1] or cumulative[2]
        return "YTDQ" + quarter_number.get(raw, raw)
    months = re.search(r"(?<!\d)(1[0-2]|0?[1-9])\s*月?\s*[-–—~～至到]\s*"
                       r"(1[0-2]|0?[1-9])\s*月", text)
    if months:
        return "H1" if (int(months[1]), int(months[2])) == (1, 6) else (
            f"M{int(months[1])}-{int(months[2])}"
        )
    quarter = re.search(r"第?([一二三四1234])季(?:度)?|Q([1-4])", text)
    if quarter:
        raw = quarter[1] or quarter[2]
        return "Q" + {"一": "1", "二": "2", "三": "3", "四": "4"}.get(raw, raw)
    if re.search(r"上半年|半年度|H1", text):
        return "H1"
    if re.search(r"下半年|H2", text):
        return "H2"
    if re.search(r"财年\s*[(（]截至", text):
        return ""
    iso = re.search(r"(?:19|20)\d{2}[-/](\d{1,2})[-/](\d{1,2})(?!\d)", text)
    if iso:
        return f"时点/{int(iso[1])}月{int(iso[2])}日"
    dated = re.search(r"(?:截至\s*)?(?:(?:19|20)\d{2}\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日"
                      r"\s*(?:的)?(单季|累计|六个月|时点)?", text)
    if dated:
        return f"{dated[3] or '时点'}/{int(dated[1])}月{int(dated[2])}日"
    month = re.search(r"(?:年|[-/])([01]?\d)月", text)
    if month:
        return "M" + month[1].lstrip("0")
    return ""


def _display_period(year: int, granularity: str) -> str:
    if "/" in granularity:
        kind, end = granularity.split("/", 1)
        return f"{year} 年截至{end}{kind}"
    suffix = {"H1": "上半年", "H2": "下半年"}.get(granularity, "")
    if granularity.startswith("Q"):
        suffix = f"第{granularity[1:]}季度"
    elif granularity.startswith("YTDQ"):
        suffix = f"前{granularity[4:]}季度累计"
    elif granularity.startswith("M"):
        suffix = f"{granularity[1:]}月"
    return f"{year} 年{suffix}"


def _matches_period(row: dict, granularity: str) -> bool:
    actual = _granularity(row["period"])
    if actual == granularity:
        return True
    if row.get("period_kind") == "point" or _statement_kind(row["section"]) == "balance":
        end = row.get("period_end") or actual.removeprefix("时点/")
        quarter_ends = {"Q1": "3月31日", "Q2": "6月30日", "Q3": "9月30日", "Q4": "12月31日"}
        if quarter_ends.get(granularity) == end or (not granularity and end == "12月31日"):
            return True
    kind, _, end = granularity.partition("/")
    period_kinds = {"时点": "point", "单季": "quarter", "累计": "ytd", "六个月": "half"}
    if end:
        return row.get("period_end") == end and row.get("period_kind") == period_kinds[kind]
    return not granularity and row.get("period_end") == "12月31日" and row.get("period_kind") == "point"


_DIRECTED_CHANGE = re.compile(
    r"较.{0,40}(?:变动|變化|变化|增加|减少|減少|增长|增長|下降|增减|增減)(?:了)?多少"
    r"|(?:比|相对(?:于)?).{0,40}(?:多或少|增加或减少|减少或增加|增减|增減|增加|减少|減少|变动|變化|变化|增长|增長|下降)(?:了)?多少"
    r"|增减额|增減額|变动额|變動額|变化额|變化額",
)
_PURE_PERIOD_METRIC = re.compile(
    r"^(?:(?:19|20)\d{2}(?:\s*[/\-–—]\s*(?:\d{2}|\d{4}))?(?:\s*年度?)?|"
    r"(?:FY|Q[1-4])\s*(?:19|20)?\d{2})$",
    re.IGNORECASE,
)


def _requested_version(text: str) -> str:
    if re.search(r"更正影响|更正影響|影响数|影響數|调整数|調整數|影响金额|影響金額|restatement impact", text, re.IGNORECASE):
        return "restatement_impact"
    if re.search(r"更正前|调整前|調整前|重述前|before restatement", text, re.IGNORECASE):
        return "before_restatement"
    if re.search(r"更正后|更正後|调整后|調整後|重述后|重述後|after restatement|as restated", text, re.IGNORECASE):
        return "after_restatement"
    return ""


def _matches_version(row: dict, version_tag: str) -> bool:
    if not version_tag:
        return True
    actual = row.get("version_tag")
    if actual:
        return actual == version_tag
    if version_tag == "before_restatement":
        return not row["restated"]
    if version_tag == "after_restatement":
        return bool(row["restated"])
    return False


_EXPLICIT_RATIO = re.compile(r"(?:用|按|根据).{0,30}?(?:和|与|及).{0,30}?(?:计算|求).{0,10}率|除以")


def _operation(question: str) -> str:
    q = to_simplified(question)
    if "同比" in q:
        return "yoy"
    if _EXPLICIT_RATIO.search(q):
        return "share"
    if _DIRECTED_CHANGE.search(q):
        return "subtract"
    if re.search(
        r"减去|(?<=收入)减|(?<=营收)减|(?<=利润)减|(?<=盈利)减|(?<=毛利)减|"
        r"(?<=更正后)减|(?<=调整后)减|(?<=重述后)减",
        q,
    ):
        return "subtract"
    if re.search(r"差额|相差|差多少|之差", q):
        return "difference"
    if re.search(r"合计|之和|加总", q):
        return "sum"
    if re.search(r"占比|(?<!应)占.*(?:多少|比例|百分比)", q):
        return "share"
    return ""


_NARROWING_ALIAS_PREFIX = re.compile(
    r"(?:主营|主营业务|其他|非|分部|海外|境外|境内|国内|利息|投资|公允|汇兑|营业外)\s*$",
)


def _clean_metric(label: str) -> str:
    # A PDF note column can be joined to the row label. Do not strip numeric
    # qualifiers such as share classes or a year in the name of an instrument.
    label = re.sub(r"\s+[一二三四五六七八九十]+[（(]\d+[）)](?:\([a-z]\))?$", "", label)
    duplicate = re.fullmatch(r"([A-Za-z][A-Za-z /&-]*?) \1 ([一-龥]+) \2(?: (\d+) \3)?", label)
    if duplicate:
        label = f"{duplicate[1]} {duplicate[2]}"
    bilingual = re.fullmatch(r"([A-Za-z][A-Za-z /&-]*) ([一-龥]+)", label)
    if bilingual:
        en, zh = bilingual[1].casefold(), to_simplified(bilingual[2])
        if any(en in group and zh in group for group in EXACT_ALIAS_GROUPS):
            return bilingual[2]
    return label


def _same_numeric_fact(rows: list[dict]) -> bool:
    """Require agreement on the complete reporting basis, independent of row names."""
    return bool(rows) and all(map(_usable, rows)) and len({
        (r["document"]["id"], r["year"], r["period"], r.get("fiscal_year_end", ""),
         r["scope"], r.get("accounting_basis", "gaap"), r.get("version_tag", ""),
         r["restated"], r["unit"], Decimal(r["value"])) for r in rows
    }) == 1


def _reconcile_selected_by_year(rows: list[dict], anchor_year: int) -> list[dict]:
    """Deduplicate identical multi-source facts per year so YoY retains prior-year rows."""
    if not rows or not any(r["year"] == anchor_year for r in rows):
        return []
    by_year: dict[int, list[dict]] = {}
    for row in rows:
        by_year.setdefault(row["year"], []).append(row)
    selected: list[dict] = []
    for group in by_year.values():
        if not _same_numeric_fact(group):
            return []
        selected.append(group[0])
    return selected


def _question_bases(text: str) -> list[str]:
    """Extract distinct basis mentions while collapsing parenthetical bilingual glosses."""
    out: list[str] = []
    prev_end = -1
    for match in BASIS_MARKER.finditer(text):
        kind = match.lastgroup
        if not kind:
            continue
        if (
            out
            and out[-1] == kind
            and prev_end >= 0
            and text[prev_end:match.start()].strip() in {"(", "（", "/", "／", ""}
            and text[match.end():].lstrip()[:1] in {")", "）", ""}
        ):
            prev_end = match.end()
            continue
        out.append(kind)
        prev_end = match.end()
    return out


def _leading_base_comparison(text: str) -> bool:
    """Detect leading '较/比/相对' before the first year or basis mention."""
    q = chinese_year_to_ascii(text)
    first_year = YEAR.search(q)
    first_basis = BASIS_MARKER.search(q)
    starts = [m.start() for m in (first_year, first_basis) if m]
    if not starts:
        return False
    return q[:min(starts)].strip() in {"较", "較", "比", "相对", "相对于"}


def _metric_key(label: str) -> str:
    key = to_simplified(label)
    compact = key.replace(" ", "")
    parent = re.fullmatch(
        r"(?:归属于母公司(?:所有者|股东)的?|归母)净利润\(扣非([前后])\)", compact,
    )
    return f"扣非{parent[1]}归母净利润" if parent else key


def _statement_kind(text: str) -> str:
    text = to_simplified(text)
    if re.search(r"附注|附註|notes? to|分部|segment", text):
        return ""
    if re.search(r"现金流量表|現金流量表|statements? of cash flows?|cash flow statements?", text):
        return "cash"
    if re.search(r"资产负债表|财务状况表|財務狀況表|balance sheets?|statements? of financial position", text):
        return "balance"
    if re.search(
        r"利润表|损益表|收益表|income statements?|statements? of (?:operations|income|profit)"
        r"|comprehensive operating statements?",
        text,
    ):
        return "income"
    return ""


_NOTE_OR_BREAKDOWN_QUERY = re.compile(
    r"附注|附註|明细|明細|分部|部门|部門|分类|分類|子公司|业务的|note\b|schedule\b|breakdown\b",
    re.IGNORECASE,
)


def _prefer_primary_statements(rows: list[dict], question: str) -> list[dict]:
    """Resolve primary-statement vs note-subtable collisions without hiding real primary conflicts."""
    if not rows or _NOTE_OR_BREAKDOWN_QUERY.search(to_simplified(question)):
        return rows
    primary = [r for r in rows if _statement_kind(r.get("section", ""))]
    if not primary or len(primary) == len(rows):
        return rows
    if not _same_document_conflict(primary):
        return primary
    return rows


def _statement_rows(question: str, rows: list[dict]) -> list[dict]:
    """Bind a primary-statement request before matching aliases or selecting operands."""
    q = to_simplified(question)
    if re.search(r"附注|附註|分部|部门|分类|子公司|业务的|原因|非国际财务报告准则", q):
        return rows
    kind = _statement_kind(q)
    if not kind:
        if re.search(r"现金流|存货变动|存货变化", q):
            kind = "cash"
        elif _YEAR_END.search(q) and re.search(r"存货|资产|负债|权益|货币资金|现金及|应收|应付|商誉", q):
            kind = "balance"
        elif re.search(r"净营收|营业收入|营业利润|销售成本|重组.*费用|管理费用|营业成本|所得税费用|毛利额|研发费用", q):
            kind = "income"
    if not kind:
        return rows
    primary = [r for r in rows if _statement_kind(r["section"]) == kind]
    if not primary:
        return rows
    # Do not discard evidence from other filings or scopes, including corrections.
    def key(row: dict) -> tuple:
        return (row["document"]["id"], row["year"], row["scope"], row["prediction"],
                row.get("version_tag"), _granularity(row["period"]), row.get("accounting_basis", "gaap"))

    covered = {key(r) for r in primary}
    return [r for r in rows if key(r) not in covered or _statement_kind(r["section"]) == kind]


_STATEMENT_TITLE_TERMS = (
    "合并资产负债表", "母公司资产负债表", "资产负债表", "合并财务状况表", "财务状况表",
    "合并利润表", "母公司利润表", "利润表", "合并损益表", "损益表", "综合收益表", "全面收益表",
    "合并现金流量表", "母公司现金流量表", "现金流量表",
    "consolidated balance sheets", "consolidated balance sheet", "balance sheets", "balance sheet",
    "consolidated statements of financial position", "statement of financial position",
    "consolidated statements of operations", "statement of operations",
    "consolidated statements of income", "consolidated income statements", "income statement",
    "consolidated statements of comprehensive income", "comprehensive operating statement",
    "consolidated statements of cash flows", "statement of cash flows", "cash flow statement",
)
_ABSENT_CORE_TARGETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("__absent__:cost", ("cost", "costs")),
    ("__absent__:expense", ("expense", "expenses")),
    ("__absent__:asset", ("assets", "asset")),
    ("__absent__:liability", ("liabilities", "liability", "负债")),
    ("__absent__:equity", ("equity",)),
    ("__absent__:debt", ("debt",)),
    ("__absent__:cash", ("cash",)),
    ("__absent__:loss", ("loss", "losses")),
)
_SINGLE_PERIOD_END_CLAUSE = re.compile(
    r"[（(]\s*(?:截至|截止|ended|ending|as\s+at|as\s+of)[^）)]*?(?:19|20)\d{2}[^）)]*[）)]"
    r"|(?:截至|截止|ended|ending|as\s+at|as\s+of)\s*[:：]?\s*"
    r"(?:(?:19|20)\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(?:19|20)\d{2}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+(?:19|20)\d{2})",
    re.IGNORECASE,
)


def _target_years(question: str) -> list[int]:
    """Extract target years without treating a single period-end note as a second target year."""
    ascii_q = chinese_year_to_ascii(question)
    years = list(dict.fromkeys(map(int, YEAR.findall(ascii_q))))
    if len(years) == 2:
        stripped = _SINGLE_PERIOD_END_CLAUSE.sub("", ascii_q)
        remaining = list(dict.fromkeys(map(int, YEAR.findall(stripped))))
        if len(remaining) == 1:
            return remaining
    return years


_NON_METRIC_ROW_LABELS = frozenset({
    "合计", "总计", "小计",
    "年初", "年末", "期初", "期末", "上年", "本年", "上期", "本期", "年度",
    "金额", "余额", "项目",
    "合并", "母公司", "本公司", "集团",
})


def _scan_metrics(question: str, rows: list[dict]) -> tuple[list[str], int]:
    """Scan non-overlapping metric spans, returning matched row labels and total distinct targets."""
    variants: dict[str, str] = {}
    literal_keys: set[str] = set()
    requested_scope = scope_of(question)
    scoped_keys: set[str] = set()
    for title in _STATEMENT_TITLE_TERMS:
        variants[to_simplified(title)] = ""
    for r in rows:
        raw_metric = r["metric"]
        if raw_metric.strip() and not _PURE_PERIOD_METRIC.fullmatch(
            chinese_year_to_ascii(raw_metric.strip())
        ):
            norm_key = _metric_key(raw_metric)
            if parent := r.get("parent_metric"):
                # Support v10's qualified English spelling and explicit parent-first paths.
                leaf_parent = parent.split(" > ")[-1]
                for spelling in (f"{raw_metric} {leaf_parent}", f"{leaf_parent} {raw_metric}",
                                 f"{leaf_parent}{raw_metric}", f"{leaf_parent} > {raw_metric}"):
                    key = _metric_key(spelling)
                    variants.setdefault(key, raw_metric)
                    literal_keys.add(key)
            if requested_scope and r["scope"] == requested_scope:
                scoped_keys.add(norm_key)
            if len(norm_key) >= 2 and norm_key not in _NON_METRIC_ROW_LABELS and norm_key not in variants:
                variants[norm_key] = raw_metric
                literal_keys.add(norm_key)
            for paren_en in re.findall(r"[（(]([A-Za-z][A-Za-z0-9 &/-]{3,})[）)]", raw_metric):
                paren_key = to_simplified(paren_en)
                if len(paren_key) >= 4 and paren_key not in variants:
                    variants[paren_key] = raw_metric
                    literal_keys.add(paren_key)
    # 优先保留原表指标名称。例如“主营业务收入”应完整匹配。
    alias_groups = [
        *(tuple(to_simplified(a) for a in aliases) for aliases in _METRIC_ALIASES.values()),
        *(tuple(to_simplified(a) for a in group) for group in EXACT_ALIAS_GROUPS),
    ]
    for aliases in alias_groups:
        actual_name = next(
            (variants[label] for label in aliases if label in scoped_keys and variants.get(label)),
            "",
        )
        if not actual_name:
            actual_name = next((variants[label] for label in aliases if variants.get(label)), "")
        if not actual_name:
            continue
        for alias in aliases:
            if alias:
                variants.setdefault(alias, actual_name)
    for aliases in alias_groups:
        sentinel = f"__absent__:{aliases[0]}"
        for alias in aliases:
            if alias:
                variants.setdefault(alias, sentinel)
    for sentinel, terms in _ABSENT_CORE_TARGETS:
        for term in terms:
            variants.setdefault(term, sentinel)
    hits: list[str] = []
    targets: list[str] = []
    if variants:
        # Consume the entire qualified term even when the requested row is absent.
        for term in ("扣非前归母净利润", "扣非后归母净利润", "存货变动", "存货变化"):
            variants.setdefault(term, f"__absent__:{term}")
        norm_q = to_simplified(question)
        pattern = "|".join(
            rf"(?<![a-z0-9]){re.escape(v)}(?![a-z0-9])" if v.isascii() else re.escape(v)
            for v in sorted(variants, key=len, reverse=True) if v
        )
        prev_end = -1
        for match in re.finditer(pattern, norm_q):
            matched_term = match[0]
            label = variants[matched_term]
            if not label:
                continue
            if (matched_term not in literal_keys and not matched_term.isascii()
                    and _NARROWING_ALIAS_PREFIX.search(norm_q[:match.start()])):
                continue
            # A parenthetical gloss immediately following a matched metric names the same metric.
            if (prev_end >= 0
                    and norm_q[prev_end:match.start()].strip() in {"(", "（"}
                    and match.end() < len(norm_q)
                    and norm_q[match.end():].lstrip()[:1] in {")", "）"}):
                prev_end = match.end()
                continue
            prev_end = match.end()
            target_id = label if label.startswith("__absent__:") else _metric_key(label)
            if target_id not in targets:
                targets.append(target_id)
            if not label.startswith("__absent__:") and label not in hits:
                hits.append(label)
    return hits, len(targets)


def _metrics(question: str, rows: list[dict]) -> list[str]:
    return _scan_metrics(question, rows)[0]


@dataclass(frozen=True)
class Operand:
    year: int
    metric: str
    period: str
    scope: str
    calendar_only: bool
    version_tag: str = ""
    accounting_basis: str = ""

    def matches(self, row: dict) -> bool:
        return (row["year"] == self.year
                and (not self.accounting_basis or row.get("accounting_basis", "gaap") == self.accounting_basis)
                and to_simplified(row["metric"]) == to_simplified(self.metric)
                and _matches_period(row, self.period)
                and (not self.scope or row["scope"] == self.scope)
                and (not self.calendar_only or row.get("fiscal_year_end", "") in {"", "12月31日"})
                and _matches_version(row, self.version_tag))


def _scope(text: str, metrics: list[str]) -> str:
    for label in metrics:
        text = re.sub(re.escape(label), "", text, flags=re.IGNORECASE)
    return scope_of(text)


def _operands(question: str, years: list[int], metrics: list[str], rows: list[dict]) -> list[Operand]:
    normalized_q = chinese_year_to_ascii(question)
    mentions = list(YEAR.finditer(normalized_q))
    if len(mentions) <= 1:
        # Consume complete labels first so 研究与开发费用 stays in one clause.
        names = "|".join(map(re.escape, sorted(metrics, key=len, reverse=True)))
        splitter = re.compile(
            rf"(?P<label>{names or '(?!)'})|减去|減去|[减減](?=\s*(?:合并|合併|综合|綜合|母公司|本公司|更正|调整|調整|重述))|除以|[和与與及、]|较|較|比",
            re.IGNORECASE,
        )
        clauses = []
        start = 0
        for match in splitter.finditer(normalized_q):
            if not match["label"]:
                clauses.append(normalized_q[start:match.start()])
                start = match.end()
        clauses.append(normalized_q[start:])
        clauses = [(clause, _metrics(clause, rows) or metrics) for clause in clauses]
        # Same-year restatement version comparison (e.g., 2024年更正后减更正前)
        version_clauses = [(clause, labels, _requested_version(clause)) for clause, labels in clauses]
        non_empty_versions = [(c, l, v) for c, l, v in version_clauses if v]
        if (len(non_empty_versions) == 2
                and len({v for _, _, v in non_empty_versions}) == 2
                and all(len(l) == 1 for _, l, _ in non_empty_versions)):
            return [
                Operand(
                    years[0], labels[0], _granularity(question),
                    _scope(question, metrics), _calendar_year(question), vtag,
                )
                for _, labels, vtag in non_empty_versions
            ]
        if len(clauses) == 2 and all(len(labels) == 1 for _, labels in clauses):
            periods = [_granularity(clause) for clause, _ in clauses]
            scopes = [_scope(clause, labels) for clause, labels in clauses]
            if all(periods) or all(scopes):
                return [Operand(years[0], labels[0], period or _granularity(question),
                                scope or _scope(question, metrics), _calendar_year(question))
                        for (_, labels), period, scope in zip(clauses, periods, scopes)]
        return [Operand(years[0], metric, _granularity(question), _scope(question, metrics),
                        _calendar_year(question), _requested_version(question)) for metric in metrics]
    starts = [0, *(mention.start() for mention in mentions[1:]), len(normalized_q)]
    clauses = [normalized_q[start:end] for start, end in pairwise(starts)]
    bindings = [_metrics(clause, rows) for clause in clauses]
    # In “2024和2023年的营收”, the trailing metric and qualifiers apply to both years.
    shared = len(metrics) == 1 and not any(bindings[:-1]) and all(
        not _granularity(clause) and not _scope(clause, metrics) and not _calendar_year(clause)
        for clause in clauses[:-1]
    )
    if not shared and any(len(labels) != 1 for labels in bindings):
        if len(metrics) != 1 or any(len(labels) > 1 for labels in bindings):
            return []
        bindings = [metrics for _ in clauses]
    shared_scope = _scope(question, metrics) if len(metrics) == 1 else ""
    result = [Operand(int(mention[0]), metrics[0] if shared else labels[0],
                      _granularity(clauses[-1] if shared else clause),
                      _scope(clause, metrics) or shared_scope,
                      _calendar_year(clauses[-1] if shared else clause),
                      _requested_version(clause))
              for mention, clause, labels in zip(mentions, clauses, bindings)]
    # Directed change ordering: "较2023年，2024年变动多少" => target (2024) - base (2023).
    if len(result) == 2 and normalized_q[:mentions[0].start()].strip() in {"较", "較", "比", "相对", "相对于"}:
        return [result[1], result[0]]
    return result


def _calendar_year(text: str) -> bool:
    return bool(re.search(r"自然年|calendar year", text, re.IGNORECASE))


def _in_source(row: dict, section: str, worksheet: str) -> bool:
    if worksheet:
        location = row["location"]
        return location.get("kind") == "excel" and location["sheet"].casefold() == worksheet
    return not section or (
        row["location"].get("kind") == "html"
        and " ".join(row["section"].casefold().split()) == section
    )


def _present(rows: list[dict], answer: str, *, missing: str = "") -> dict:
    if not missing:
        expected = {f"c{i}" for i in range(1, len(rows) + 1)}
        used = set(re.findall(r"\[(c\d+)\]", answer))
        if not expected or used != expected or not all(map(_usable, rows)):
            missing = "披露值引用未通过校验"
            rows, answer = [], missing + "。"
    citations = []
    for index, row in enumerate(rows, 1):
        doc = row["document"]
        source_metric = row.get("source_metric", row["metric"])
        basis_label = "Non-GAAP " if row.get("accounting_basis") == "non_gaap" else ""
        shown = f"{_fmt(row['value'])}{row['unit']}" if _usable(row) else "待核验"
        vtag = row.get("version_tag", "")
        version_suffix = {
            "before_restatement": "（更正前）",
            "restatement_impact": "（影响数）",
            "after_restatement": "（重述）",
        }.get(vtag, "（重述）" if row["restated"] else "")
        citations.append({
            "citation_id": f"c{index}", "source": doc["filename"],
            "section_path": row["section"], "score": 1.0,
            "text": f"{doc['company']} {row['scope']} {row['period']} {basis_label}{source_metric}：{shown}",
            "metric": source_metric, "accounting_basis": row.get("accounting_basis", "gaap"),
            **{k: row[k] for k in ("uncertainty_kind", "parent_metric")
               if row.get(k)},
            "operand": {"label": f"{basis_label}{row['period']}{row['scope']}{source_metric}"
                        + version_suffix,
                        "value": _fmt(row["value"]), "unit": row["unit"]} if _usable(row) else None,
            "company": doc["company"], "is_restated": row["restated"],
            **({"version_tag": vtag} if vtag else {}),
            "is_forecast": row["prediction"],
            "filing_date": doc["metadata"].get("filing_date") or doc["metadata"].get("report_date"),
            "scope": row["scope"], "period": row["period"],
            **({"fiscal_year_label": row["fiscal_year_label"]} if row.get("fiscal_year_label") else {}),
            "location": row["location"], "document_id": doc["id"],
            "external_text_review": doc["metadata"].get("external_text_review") is True,
            "original_url": f"/documents/{doc['id']}/original",
        })
    if any(r["scope"] == "single_entity" for r in rows):
        answer = answer.replace("single_entity", "单主体口径")
        if "单主体口径" not in answer:
            answer = "单主体口径下，" + answer
    return {
        "status": "insufficient" if missing else "done", "answer": answer,
        "refusal_reason": "disclosure_evidence_missing" if missing else "",
        "evidence_gap": missing, "retrieved": citations,
    }


async def answer_disclosure(
    question: str, documents: list[dict], *, as_of_date: str | None = None,
    separate_narrative: bool = False,
) -> dict:
    question, cutoff = split_cutoff(question, as_of_date)
    if cutoff:
        documents = [d for d in documents if available_by(d, cutoff)]
    for filename in sorted({d["filename"] for d in documents if d.get("filename")}, key=len, reverse=True):
        question = re.sub(re.escape(filename), " ", question, flags=re.IGNORECASE)
    result = await _answer_values(question, documents)
    if result["status"] != "done" or separate_narrative or not asks_cause(question):
        return _attach_fallback_meta(
            result,
            documents,
            own_forecast=bool(result.get("_own_forecast")),
            future_out_of_range=bool(result.get("_future_out_of_range")),
        )
    trace = result.get("trace", [])
    started = time.perf_counter()
    year = YEAR.search(normalize_fiscal_years(question)[0])
    rows = result["retrieved"]
    # 检索正文以实际用于本次答案的披露值为锚，查询仍限定在已选报告。
    if year and not any(step["node"] == "disclosure_supplement" for step in trace):
        terms = [c["metric"] for c in rows if c.get("metric")]
        if terms:
            passages = await select_passages(
                [rows[0]["document_id"]], terms, (*_CHINESE_CAUSES, *_ENGLISH_CAUSES),
            )
            result = await _include_attributed_reason(question, year[0], terms, documents,
                                                      passages, result)
            result["trace"] = [*result.get("trace", trace), {
                "node": "disclosure_supplement",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "detail": {"missing": "原因"},
            }]
            if len(result["retrieved"]) > len(rows) or result["status"] != "done":
                return _attach_fallback_meta(result, documents)
    gap = "所引材料未说明原因"
    missing_reason = {**result, "answer": result["answer"] + gap + "。", "status": "insufficient",
                      "refusal_reason": "disclosure_evidence_missing", "evidence_gap": gap,
                      "retrieved": rows}
    return _attach_fallback_meta(missing_reason, documents)


async def _include_attributed_reason(
    question: str, year: str, terms: list[str], documents: list[dict],
    passages: list[dict], result: dict,
) -> dict:
    matches = {}
    down = re.compile(r"下降|下滑|减少")
    up = re.compile(r"增长|上升|增加")
    current = result["retrieved"][0]
    rate = result.get("change_rate")
    explicit_scope = _scope(question, terms)
    metric_pattern = "|".join(re.escape(term) for term in sorted(set(terms), key=len, reverse=True))
    reason = "|".join(_CHINESE_CAUSES)
    attribution = re.compile(
        rf"(?:{metric_pattern})\s*(?:的\s*)?(?P<basis>同比|较上年同期|较上年)?\s*"
        r"(?P<direction>增长|上升|下降|下滑|减少|增加)\s*"
        r"(?:了?\s*(?P<amount>\d+(?:\.\d+)?)\s*(?P<unit>%|％|个百分点|万元|亿元))?"
        rf"\s*[，,。]?\s*(?:{reason})\s*[^。！？\n]+[。！？]?"
    )
    doc = next(doc for doc in documents if doc["id"] == current["document_id"])
    comparison = result.get("yoy_operands")
    english = _english_attribution_pattern(metric_pattern, doc["company"])
    for passage in passages:
        heading = passage["location"].get("heading", {}).get("text", "")
        if (comparison and current["scope"] == "合并" and passage["location"]["kind"] == "html"
                and not _segment_heading(heading)):
            for quote in _english_attributions(
                passage["text"], english, year, _granularity(current["period"]), question, comparison,
            ):
                matches.setdefault((passage["document_id"], quote), passage)
        for movement in attribution.finditer(passage["text"]):
            start = max(passage["text"].rfind(sep, 0, movement.start()) for sep in "。！？\n") + 1
            quote = passage["text"][start:movement.end()].strip()
            prefix = passage["text"][start:movement.start()].strip()
            # A qualifier immediately before the metric can narrow the subject.
            if not re.fullmatch(r"(?:管理层(?:披露|表示|指出)[，,]\s*)?(?:本年|本期|报告期|"
                                r"(?:19|20)\d{2}\s*年)?\s*(?:[第前一二三四1234季度上半年\s]*?)"
                                r"(?:集团|公司)?(?:合并|母公司)?\s*", prefix):
                continue
            scopes = {scope for scope in (scope_of(prefix), scope_of(heading)) if scope}
            if scopes - {current["scope"]} or (explicit_scope and not scopes):
                continue
            if _segment_heading(heading):
                continue
            if set(YEAR.findall(quote) or YEAR.findall(heading)) != {year}:
                continue
            if (_granularity(quote) or _granularity(heading)) != _granularity(current["period"]):
                continue
            negative = bool(down.fullmatch(movement["direction"]))
            if (down.search(question) and not negative) or (up.search(question) and not down.search(question)
                                                          and negative):
                continue
            if rate is not None and (not rate or negative != (rate < 0)):
                continue
            if movement["amount"] and (rate is None or not movement["basis"]
                                      or movement["unit"] not in {"%", "％"}
                                      or not _matches_rounding(abs(rate), movement["amount"])):
                continue
            if re.search(r"并非|不是|尚未|是否|可能|假设|预测|预计|环比", quote):
                continue
            matches.setdefault((passage["document_id"], quote), passage)
    if len(matches) != 1:
        return result
    (doc_id, quote), evidence = next(iter(matches.items()))
    doc = next(doc for doc in documents if doc["id"] == doc_id)
    cite = f"c{len(result['retrieved']) + 1}"
    heading = evidence["location"].get("heading", {}).get("text", "")
    source = {
        "citation_id": cite, "source": doc["filename"], "section_path": heading or "正文",
        "text": "\n".join(filter(None, (heading, evidence["text"]))),
        "score": 1.0, "location": evidence["location"],
        "company": doc["company"],
        "filing_date": doc["metadata"].get("filing_date") or doc["metadata"].get("report_date"),
        "document_id": doc_id, "original_url": f"/documents/{doc_id}/original",
        "external_text_review": doc["metadata"].get("external_text_review") is True,
    }
    if doc["metadata"].get("external_text_review") is True and get_settings().llm_mode == "real":
        statement = re.sub(r"[。\n]+(?=.)", "，", quote).strip("。，")
        detail = {}
        started = time.perf_counter()
        verdict = await review_attribution(question, f"{statement} [{cite}]", source, detail=detail)
        result = {**result, **detail, "trace": [*result.get("trace", []), {
            "node": "review_answer", "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "detail": {**detail, "status": "done" if verdict == "supported" else "insufficient"},
        }]}
        if verdict == "unavailable":
            return {**result, "status": "insufficient",
                    "refusal_reason": "answer_review_unavailable", "evidence_gap": "",
                    "answer": result["answer"] + "\n原因的答案校验未完成，请稍后重试。"}
        if verdict != "supported":
            return result
    return {**result,
            "answer": result["answer"] + f"\n{doc['filename']}披露：“{quote}” [{cite}]。",
            "retrieved": [*result["retrieved"], source]}


def _segment_heading(text: str) -> bool:
    return bool(re.search(r"海外|境外|国内|境内|分部|子公司|\b(?:segments?|subsidiaries)\b",
                          text, re.IGNORECASE))


def _english_attribution_pattern(metric: str, company: str) -> re.Pattern[str]:
    entity = rf"(?:{re.escape(company)}\s+)?" if company else ""
    reason = "|".join(_ENGLISH_CAUSES)
    return re.compile(
        rf"consolidated\s+{entity}(?:{metric})\s+in\s+(?P<quarter>Q[1-4])\s+(?P<year>(?:19|20)\d{{2}})"
        r"\s+(?P<direction>increased|rose|decreased|fell)\s+(?:by\s+)?"
        r"(?P<rate>\d{1,4}(?:\.\d{1,6})?)\s*%\s+year[- ]over[- ]year"
        r"(?:\s+to\s+\$\s*(?P<amount>\d[\d,]{0,15}(?:\.\d{1,6})?)\s+(?P<scale>million|billion))?"
        rf"\s*,?\s*(?:{reason})\s+\S.*",
        re.IGNORECASE,
    )


def _english_attributions(
    text: str, pattern: re.Pattern[str], year: str, quarter: str, question: str,
    comparison: tuple[Decimal, Decimal, str],
) -> list[str]:
    current_value, prior_value, unit = comparison
    exact_rate = (current_value - prior_value) * 100 / prior_value
    if ((exact_rate > 0 and re.search(r"下降|下滑|减少", question))
            or (exact_rate < 0 and re.search(r"增长|上升|增加", question))):
        return []
    quotes = []
    for part in re.split(r"(?<=[.!?])\s+|\n", text):
        quote = part.lstrip(" •·").strip()
        match = pattern.fullmatch(quote)
        if not match or re.search(r"\b(?:forecast|expected|might|could|not)\b", quote, re.IGNORECASE):
            continue
        if match["year"] != year or match["quarter"].upper() != quarter:
            continue
        increased = match["direction"].casefold() in {"increased", "rose"}
        if not exact_rate or increased != (exact_rate > 0) or not _matches_rounding(abs(exact_rate), match["rate"]):
            continue
        if match["amount"]:
            if unit != "百万美元":
                continue
            scale = 1000 if match["scale"].casefold() == "billion" else 1
            if not _matches_rounding(current_value / scale, match["amount"].replace(",", "")):
                continue
        quotes.append(quote)
    return quotes


def _matches_rounding(exact: Decimal, stated: str) -> bool:
    amount = Decimal(stated)
    return exact.quantize(amount, rounding=ROUND_HALF_UP) == amount


def _ambiguous_targets() -> dict:
    gap = "问句包含多个指标或期间但运算关系不明确"
    return _present([], gap + "，请明确所需的计算或比较方式。", missing=gap)


async def _answer_values(question: str, documents: list[dict]) -> dict:
    if not documents:
        return _present([], "未找到与问题主体吻合的指定版本。", missing="指定版本未匹配")
    own_forecast = _requests_self_forecast(question)
    if re.search(r"环比|复合增长率|年化增长率", to_simplified(question)):
        return _present([], "缺少支持该运算的明确计算口径。", missing="运算超出可计算范围")
    if len({d["company"].casefold() for d in documents}) > 1 or (
        len(documents) > 1 and re.search(r"这份|这本|该份|该报告", question)
    ):
        return _present([], "请指定一个公司和报告版本。", missing="资料范围不明确")
    section_match = _HTML_STATEMENT_REFERENCE.search(question)
    section = " ".join(section_match[1].casefold().split()) if section_match else ""
    sheet_match = _WORKSHEET_REFERENCE.search(question)
    worksheet = sheet_match[1].casefold() if sheet_match else ""
    question_without_source = _WORKSHEET_REFERENCE.sub("", question, count=1)
    question_without_source = _HTML_STATEMENT_REFERENCE.sub("", question_without_source, count=1)
    question_without_source, fiscal_labels = normalize_fiscal_years(question_without_source)
    years = _target_years(question_without_source)
    operation = _operation(question_without_source)
    disclosed_prediction = bool(
        re.search(r"预计|预期|预测|展望|预算", question)
        and re.search(r"公司|管理层|报告|披露|研报|年报|预计", question)
        and not own_forecast
        and not re.search(r"(?:实际|真实)(?:的)?(?:营收|营业|收入|净利|值|金额|业绩)", question)
    )
    if (not years and disclosed_prediction and len(documents) == 1
            and re.search(r"明年|下一年|下一财年", question)):
        date_text = documents[0]["metadata"].get("report_date", "")
        try:
            years = [date.fromisoformat(date_text).year + 1]
        except (TypeError, ValueError):
            pass
    if not years or (operation and len(years) > (2 if operation in {"sum", "difference", "subtract"} else 1)):
        return _present([], "请明确所问年度。", missing="期间不明确")
    year = years[0]
    yoy = operation == "yoy"
    search_years = list(range(1900, min(years))) if own_forecast else [year, year - 1] if yoy else years
    rows = await select_values(documents, search_years, anchor_year=year if yoy else None)
    bases = _question_bases(question_without_source)
    cross_basis = len(set(bases)) > 1
    if cross_basis and (operation not in {"subtract", "difference"} or len(bases) != 2):
        return _present([], "请明确两个会计准则口径的计算关系。", missing="计算范围不明确")
    basis = accounting_basis(question_without_source)
    if not cross_basis:
        rows = [r for r in rows if r.get("accounting_basis", "gaap") == basis]
    if scope_of(question_without_source) in {"合并", "母公司"} and (
        {r["scope"] for r in rows if r.get("scope")} == {"single_entity"}
        or all(d["metadata"].get("scope") == "single_entity" for d in documents)
    ):
        return _present([], "原件仅披露单主体口径，无法核实所问口径。", missing="报表口径不匹配")
    if _calendar_year(question_without_source):
        rows = [r for r in rows if not r.get("fiscal_year_label")]
    if fiscal_labels:
        exact = {r["year"] for r in rows if r.get("fiscal_year_label")
                 and fiscal_labels.get(r["year"]) == r["fiscal_year_label"]}
        rows = [r for r in rows if r["year"] not in exact
                or r.get("fiscal_year_label") == fiscal_labels[r["year"]]]
    # Broken line wraps can leave a lone character such as “额”. Exclude it
    # before either local operand matching or sending candidate IDs to the model.
    rows = [r for r in rows if _in_source(r, section, worksheet)
            and len(r["metric"].strip()) >= 2]
    if not section and not worksheet:
        rows = _statement_rows(question_without_source, rows)
    rows = [{**r, "metric": _clean_metric(r["metric"])} for r in rows]
    if bases:
        # Bind basis separately from the unqualified metric, including when
        # just one of two rows spells out the basis in its own label.
        rows = [{**r, "source_metric": r["metric"],
                 "metric": BASIS_MARKER.sub("", r["metric"]).strip(" ()（）-:：") or r["metric"]}
                for r in rows]
    # Qualify duplicate leaf labels without changing the source metric. Longest
    # matches distinguish overlapping parent names, e.g. 流动负债 and 非流动负债.
    normalized = to_simplified(question_without_source)
    qualifiers = {
        r["parent_metric"] for r in rows if r.get("parent_metric")
        and to_simplified(r["parent_metric"].split(" > ")[-1]) in normalized
    }
    if qualifiers:
        matched = {
            p for p in qualifiers
            if not any(p != q and to_simplified(p) in to_simplified(q) for q in qualifiers)
        }
        leaves = {r["metric"] for r in rows if r.get("parent_metric") in matched}
        rows = [r for r in rows if r["metric"] not in leaves or r.get("parent_metric") in matched]
    authorized = is_authorized(documents)
    max_year = _max_report_year(documents, rows)
    future_out_of_range = bool(
        not disclosed_prediction and not own_forecast
        and max_year is not None and max(years) > max_year
    )
    metric_question = BASIS_MARKER.sub(" ", question_without_source) if bases else question_without_source
    explicit_ratio = operation == "share" and _EXPLICIT_RATIO.search(to_simplified(metric_question))
    if explicit_ratio:
        # The computed ratio may also be a published row. It is not an operand.
        metric_question = re.split(r"(?:计算|計算|求)(?=.{0,10}率)", metric_question, maxsplit=1)[0]
    metrics, target_count = _scan_metrics(metric_question, rows)
    if (operation == "sum" and len(years) == 1 and len(metrics) == 1 and target_count == 1
            and re.search(r"(?:资产|负债|权益|收入|费用)合计", to_simplified(question_without_source))
            and not re.search(r"之和|加总|与|和|、", question_without_source)):
        operation = ""
    # Single disclosed % metric matching "占比" (e.g. "2024年研发投入占比是多少")
    if (operation == "share" and not explicit_ratio and len(metrics) == 1 and len(years) == 1 and target_count == 1
            and any(_unit_dimension(r.get("unit", "")) == "ratio"
                    and r["year"] == year
                    and to_simplified(r["metric"]) == to_simplified(metrics[0])
                    and r["prediction"] == disclosed_prediction
                    for r in rows)):
        operation = ""
    scope = _scope(question_without_source, metrics)
    granularity = _granularity(question_without_source)
    period_label = _display_period(year, granularity)
    calendar_only = _calendar_year(question_without_source)
    requested_version = _requested_version(question_without_source)
    dimension = _question_dimension(question_without_source, operation)
    semantic_trace: list[dict] = []
    model_gap = ""

    def _finish(payload: dict) -> dict:
        if semantic_trace:
            payload = {**payload, "trace": [*semantic_trace, *payload.get("trace", [])]}
        if future_out_of_range:
            payload = {**payload, "_future_out_of_range": True}
        if own_forecast:
            payload = {**payload, "_own_forecast": True}
        return payload

    if own_forecast:
        gap = "资料可用于转述已披露预测，无法据此自行预测"
        metric_keys = {to_simplified(metric) for metric in metrics}
        if not metric_keys or target_count >= 2 or len(years) >= 2:
            return _finish(_present([], gap + "。", missing=gap))
        matching = _distinct([
            r for r in rows if _usable(r) and not r["prediction"]
            and to_simplified(r["metric"]) in metric_keys
            and (not scope or r["scope"] == scope)
            and (not calendar_only or r.get("fiscal_year_end", "") in {"", "12月31日"})
            and _matches_period(r, granularity)
            and _matches_dimension(r, dimension)
            and _in_source(r, section, worksheet)
        ])
        last_year = max((r["year"] for r in matching), default=None)
        latest = [r for r in matching if r["year"] == last_year]
        if len(latest) == 1:
            row = latest[0]
            return _finish(_present(
                [row],
                f"{gap}。已核实的历史值为 "
                f"{row['period']}{row['metric']} {_fmt(row['value'])}{row['unit']} [c1]。",
                missing=gap,
            ))
        return _finish(_present([], gap + "。", missing=gap))

    if not operation and (len(years) >= 2 or target_count >= 2):
        return _finish(_ambiguous_targets())

    if operation and not yoy:
        year_set = set(years)
        operand_pool = [
            r for r in rows
            if r["year"] in year_set
            and r["prediction"] == disclosed_prediction
            and _usable(r) and (not scope or r["scope"] == scope)
            and (not calendar_only or r.get("fiscal_year_end", "") in {"", "12月31日"})
            and _matches_dimension(r, dimension)
        ]
        if len(years) > 1 and operation == "sum" and len(metrics) == 1:
            metric = metrics[0]
            for candidate in {r["metric"] for r in rows} - {metric}:
                if any(candidate.endswith(metric[-n:]) and re.search(
                    re.escape(candidate[:-n]) + r"(?:和|与|、)" + re.escape(metric),
                    question_without_source, re.IGNORECASE,
                ) for n in range(2, min(len(candidate), len(metric)))):
                    return _finish(_present([], "请明确是逐年计算，还是跨年合计。", missing="计算范围不明确"))
        operands = _operands(metric_question, years, metrics, rows)
        if cross_basis:
            if len(operands) == 1 and len(years) == 1:
                operands *= 2
            if len(operands) != 2:
                return _finish(_ambiguous_targets())
            ordered_bases = (
                [bases[1], bases[0]]
                if _leading_base_comparison(question_without_source)
                else bases
            )
            operands = [replace(op, accounting_basis=b) for op, b in zip(operands, ordered_bases)]
        local_valid = (
            len(operands) >= 2
            and (operation == "sum" or len(operands) == 2)
            and all(
                any(op.matches(r) for r in operand_pool)
                for op in operands
            )
        )
        if (not local_valid and not cross_basis and authorized
                and get_settings().llm_mode == "real" and len(operand_pool) >= 2):
            started = time.perf_counter()
            selection = await select_operand_rows(
                question_without_source, operation, operand_pool, authorized=True,
            )
            semantic_trace.append({
                "node": "disclosure_semantic_select",
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "detail": {
                    "mode": "operands",
                    "operation": operation,
                    "dimension": dimension,
                    "candidates_total": selection["candidates_total"],
                    "candidates_sent": selection["candidates_sent"],
                    "match_type": selection["match_type"],
                    "selected_ids": selection["selected_ids"],
                },
            })
            if selection["match_type"] == "exact_or_translation":
                selected = [
                    r for r in selection["selected_rows"]
                    if _matches_dimension(r, dimension)
                ]
                if len(selected) >= 2 and (operation == "sum" or len(selected) == 2):
                    operands = [
                        Operand(
                            r["year"], r["metric"], _granularity(r["period"]),
                            r["scope"], calendar_only, r.get("version_tag", ""),
                        )
                        for r in selected
                    ]
            model_gap = selection["missing"]
        if not operands and len(metrics) > 1:
            gap = "计算范围不明确"
            return _finish(_present([], "请明确是逐年计算，还是跨年合计。", missing=gap))
        return _finish(_calculate(
            operation, operands, [r for r in rows if r["prediction"] == disclosed_prediction],
            question_without_source,
        ))

    year_set = set(search_years)
    # Local hard filters BEFORE semantic ranking and LLM row_id selection.
    hard_filtered = [
        r for r in rows
        if r["year"] in year_set
        and r["prediction"] == disclosed_prediction
        and (not scope or r["scope"] == scope)
        and (not calendar_only or r.get("fiscal_year_end", "") in {"", "12月31日"})
        and _matches_period(r, granularity)
        and (not requested_version or yoy or _matches_version(r, requested_version))
        and _matches_dimension(r, dimension, allow_unknown=True)
    ]
    year_end_fallback = False
    if (not operation and not granularity and _YEAR_END.search(question_without_source)
            and not any(r["year"] == year for r in hard_filtered)):
        fallback_rows = [
            r for r in rows
            if r["year"] in year_set
            and r["prediction"] == disclosed_prediction
            and (not scope or r["scope"] == scope)
            and (not calendar_only or r.get("fiscal_year_end", "") in {"", "12月31日"})
            and _balance_sheet(r) and _granularity(r["period"]) == "Q4"
            and _matches_dimension(r, dimension, allow_unknown=True)
        ]
        if fallback_rows:
            hard_filtered = fallback_rows
            year_end_fallback = True
            period_label = f"{year} 年末（第4季度末）"

    metric_keys = {to_simplified(metric) for metric in metrics}
    local_matched = [
        r for r in hard_filtered if to_simplified(r["metric"]) in metric_keys
    ]
    local_unambiguous = len(metric_keys) == 1 and any(r["year"] == year for r in local_matched)
    accepted: list[dict] = []
    if (not local_unambiguous and authorized and get_settings().llm_mode == "real"
            and hard_filtered):
        strict_pool = [r for r in hard_filtered if _matches_dimension(r, dimension)]
        llm_pool = strict_pool or hard_filtered
        started = time.perf_counter()
        selection = await select_candidate_rows(
            question_without_source, llm_pool, authorized=True,
        )
        semantic_trace.append({
            "node": "disclosure_semantic_select",
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "detail": {
                "mode": "single",
                "dimension": dimension,
                "candidates_total": selection["candidates_total"],
                "candidates_sent": selection["candidates_sent"],
                "match_type": selection["match_type"],
                "selected_ids": selection["selected_ids"],
            },
        })
        model_gap = selection["missing"]
        if selection["match_type"] == "exact_or_translation":
            accepted = [
                r for r in selection["selected_rows"]
                if _matches_dimension(r, dimension, allow_unknown=True)
            ]
            if accepted:
                # Accept LLM-selected metric(s) directly — NO regex metric_keys veto.
                metrics = list(dict.fromkeys(r["metric"] for r in accepted))
                metric_keys = {to_simplified(m) for m in metrics}
                scope = _scope(question_without_source, metrics)
            else:
                metrics = []
                metric_keys = set()
        elif not local_matched:
            metrics = []
            metric_keys = set()

    matching_scope = [
        r for r in rows if to_simplified(r["metric"]) in metric_keys
        and r["prediction"] == disclosed_prediction and (not scope or r["scope"] == scope)
        and (not calendar_only or r.get("fiscal_year_end", "") in {"", "12月31日"})
        and _matches_dimension(r, dimension, allow_unknown=True)
    ]
    eligible = [r for r in matching_scope if _matches_period(r, granularity)]
    if requested_version and not operation:
        eligible = [r for r in eligible if _matches_version(r, requested_version)]
    if year_end_fallback and not eligible:
        eligible = [
            r for r in matching_scope if _balance_sheet(r) and _granularity(r["period"]) == "Q4"
        ]
    if accepted:
        # Expand selected descriptors back to their source rows so ranking
        # deduplication can never hide conflicting values in the same statement.
        paths = {(r["metric"], r.get("parent_metric", "")) for r in accepted}
        eligible = [r for r in eligible if (r["metric"], r.get("parent_metric", "")) in paths]
    if len(set(map(to_simplified, metrics))) > 1 or len(accepted) > 1:
        unreadable = [
            r for r in eligible if r["year"] in year_set
            and r.get("uncertainty_kind") == "ocr_uncertain"
        ]
        if unreadable:
            gap = f"{period_label}{metrics[0] if metrics else '目标指标'}的原文读数待核验"
            return _finish(_present(unreadable[:2], gap + "。", missing=gap))
        usable = [r for r in eligible if _usable(r)]
        primary = [r for r in usable if _statement_kind(r["section"])]
        reconciled: list[dict] = []
        if accepted:
            reconciled = _reconcile_selected_by_year(usable, year)
            if (not reconciled
                    and not _NOTE_OR_BREAKDOWN_QUERY.search(to_simplified(question_without_source))):
                reconciled = _reconcile_selected_by_year(primary, year)
        if not reconciled:
            return _finish(_present([], "请指定一个指标或说明计算关系。", missing="目标指标不唯一"))
        eligible = reconciled
        metrics = [next(r["metric"] for r in eligible if r["year"] == year)]
    metric = metrics[0] if metrics else ""
    candidates = rows
    rows = eligible
    current = [r for r in rows if r["year"] == year and _usable(r)]
    if not current:
        gap = f"缺少可核实的 {period_label}{metric or '目标指标'}披露值"
        if not disclosed_prediction and not rows and metric:
            target = Operand(year, metric, granularity, scope, calendar_only)
            predictions = [
                r for r in candidates if r["prediction"] and target.matches(r)
                and _matches_dimension(r, dimension, allow_unknown=True)
            ]
            if predictions:
                gap = f"{period_label}{metric}仅查到预测披露，缺少实际值"
                return _finish(_present(predictions[:1], gap + " [c1]。", missing=gap))
        unreadable = [r for r in rows if r["year"] == year
                      and r.get("uncertainty_kind") == "ocr_uncertain"]
        if unreadable:
            gap = f"{period_label}{metric}的原文读数待核验"
            return _finish(_present(unreadable[:2], gap + "。", missing=gap))
        # Hints affect messaging only when independently supported by the candidates.
        if metric and rows and all(not r["unit"] for r in rows):
            gap = f"缺少 {period_label}{metric}的金额单位"
        elif metric and rows and all(r["uncertain"] for r in rows):
            gap = f"{period_label}{metric}的原文读数待核验"
        elif model_gap == "scope" and rows and all(not r["scope"] for r in rows):
            gap = f"缺少 {period_label}{metric}的报表口径"
        return _finish(_present(rows[:2], gap + "。", missing=gap))
    current = _prefer_primary_statements(current, question_without_source)
    if _same_document_conflict(current):
        return _finish(_conflict_refusal(current))
    if yoy:
        r = _resolve_effective_version(current)
        prior = [p for p in rows if p["year"] == year - 1 and _usable(p)
                 and r and p["scope"] == r["scope"]]
        supplement = []
        extra = []
        # An independent correction may supersede even an embedded comparative column.
        if r and (not prior or len(documents) > 1):
            started = time.perf_counter()
            raw_metric = r.get("source_metric", metric)
            extra = await select_values(documents, [year - 1], metric=raw_metric)
            if bases:
                extra = [
                    {**p, "source_metric": p["metric"],
                     "metric": BASIS_MARKER.sub("", _clean_metric(p["metric"])).strip(" ()（）-:：")
                     or _clean_metric(p["metric"])}
                    for p in extra
                ]
            if not prior:
                supplement.append({
                    "node": "disclosure_supplement",
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "detail": {"missing": "上期可比披露值", "year": year - 1},
                })
            prior.extend(
                p for p in extra if _usable(p) and p["prediction"] == disclosed_prediction
                and p.get("accounting_basis", "gaap") == basis
                and _matches_period(p, granularity) and p["scope"] == r["scope"]
                and _matches_dimension(p, dimension)
                and _in_source(p, section, worksheet)
            )
        if r and not prior and any(
            p["year"] == year - 1 and p.get("uncertainty_kind") == "ocr_uncertain"
            and p.get("accounting_basis", "gaap") == basis
            and _matches_period(p, granularity) and p["scope"] in {"", r["scope"]}
            and p["prediction"] == disclosed_prediction and _in_source(p, section, worksheet)
            for p in [*rows, *extra]
        ):
            gap = "上期原文读数待核验"
            return _finish({**_present([r], gap + "。", missing=gap), "trace": supplement})
        prior = _prefer_primary_statements(prior, question_without_source)
        if _same_document_conflict(prior):
            return _finish(_conflict_refusal(prior))
        p = _resolve_effective_version(prior)
        if r and p and _comparable(r, p):
            if r.get("fiscal_year_end"):
                period_label = r["period"]
            a, b = Decimal(r["value"]), converted_value(p, r["unit"])
            if b > 0:
                value = _percent(a - b, b)
                answer = (
                    f"根据披露值计算{_version_note([r, p])}，{period_label}{metric}同比增减率为 {_fmt(value)}%。"
                    f"({_fmt(a)} − {_fmt(b)}) ÷ {_fmt(b)} = {_fmt(value)}%。"
                    f"本期 {_fmt(a)}{r['unit']} [c1]，上期 {_fmt(p['value'])}{p['unit']} [c2]。"
                )
                return _finish({**_present([r, p], answer), "trace": supplement, "change_rate": value,
                                "yoy_operands": (a, b, r["unit"])})
            gap = "分母为零，无法计算同比增长率" if b == 0 else "上期为负，缺少增长率计算口径"
            answer = (
                f"{gap}{_version_note([r, p])}。本期 {_fmt(a)}{r['unit']} [c1]，上期 {_fmt(p['value'])}{p['unit']} [c2]，"
                f"差额 {_fmt(a - b)}{r['unit']}。"
            )
            return _finish({**_present([r, p], answer, missing=gap), "trace": supplement})
        prior_label = _display_period(year - 1, granularity)
        gap = f"缺少可唯一核实的 {prior_label}可比{metric}披露值"
        if not r:
            return _finish({**_present([], gap + "。", missing=gap), "trace": supplement})
        if r.get("fiscal_year_end"):
            period_label = r["period"]
        return _finish({**_present(
            [r], f"{period_label}{metric}{_version_note([r])}为 {_fmt(r['value'])}{r['unit']} [c1]。{gap}。",
            missing=gap,
        ), "trace": supplement})
    current = _distinct(current)
    if len(current) != 1:
        return _finish(_report_conflicts(current, disclosed_prediction))
    row = current[0]
    if row.get("period_end") or row.get("fiscal_year_end") or row.get("fiscal_year_label"):
        period_label = row["period"]
    if disclosed_prediction:
        meta = row["document"]["metadata"]
        publisher = meta.get("publisher") or row["document"]["company"]
        reported = meta.get("filing_date") or meta.get("report_date")
        if not publisher or not reported:
            gap = "缺少预测发布方或披露日期"
            return _finish(_present([row], gap + "。", missing=gap))
        return _finish(_present([row], (
            f"{publisher}于 {reported} 披露，预计 {period_label}{metric}为 "
            f"{_fmt(row['value'])}{row['unit']} [c1]。"
        )))
    basis_prefix = "Non-GAAP " if row.get("accounting_basis") == "non_gaap" else ""
    return _finish(_present([row], f"{basis_prefix}{period_label}{row['scope']}{metric}为 "
                            f"{_fmt(row['value'])}{row['unit']} [c1]。"))


def _percent(a: Decimal, b: Decimal, places: int = 4) -> Decimal:
    return (a / b * 100).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _balance_sheet(row: dict) -> bool:
    name = " ".join(row["section"].casefold().split())
    return bool(re.search(r"资产负债表|balance sheets?|statements? of financial position", name))


def _version_note(rows: list[dict]) -> str:
    return "（采用重述/更正后披露值）" if any(r["restated"] for r in rows) else ""


def _resolve_effective_version(rows: list[dict]) -> dict | None:
    """Only corrections can supersede values within one comparable disclosure."""
    if not rows or any(not _comparable(rows[0], row) for row in rows[1:]):
        return None
    if len({(to_simplified(r["metric"]), r["year"], r["prediction"]) for r in rows}) != 1:
        return None
    originals = [r for r in rows if not r["restated"]]
    changes = [r for r in rows if r["restated"]]
    unit = rows[0]["unit"]
    if len({converted_value(r, unit) for r in originals}) > 1:
        return None
    if not changes:
        return originals[0]

    def reported(row: dict) -> str:
        meta = row["document"]["metadata"]
        return meta.get("filing_date") or meta.get("report_date") or ""

    if any(
        original["document"]["id"] != change["document"]["id"]
        for original in originals if reported(original)
        for change in changes if not reported(change)
    ):
        return None
    if len({converted_value(r, unit) for r in changes}) > 1 and not all(map(reported, changes)):
        return None
    latest = max(map(reported, changes))
    if latest and latest < max(map(reported, originals), default=""):
        return None
    winners = [r for r in changes if reported(r) == latest]
    return winners[0] if len({converted_value(r, unit) for r in winners}) == 1 else None


def _resolve_operand_version(operand: Operand, rows: list[dict], question: str = "") -> dict | None:
    matched = _prefer_primary_statements(
        [r for r in rows if _usable(r) and operand.matches(r)], question,
    )
    if not operand.version_tag:
        return _resolve_effective_version(matched)
    unique = _distinct(matched)
    return unique[0] if len(unique) == 1 else None


def _calculate(operation: str, operands: list[Operand], rows: list[dict], question: str) -> dict:
    for operand in operands:
        matches = _prefer_primary_statements(
            [r for r in rows if _usable(r) and operand.matches(r)], question,
        )
        if not matches:
            unreadable = [r for r in rows if operand.matches(r)
                          and r.get("uncertainty_kind") == "ocr_uncertain"]
            if unreadable:
                return _present(unreadable[:1], "原文读数待核验。", missing="原文读数待核验")
        if _same_document_conflict(matches):
            return _conflict_refusal(matches)
    options = [_resolve_operand_version(operand, rows, question) for operand in operands]
    confirmed = [r for r in options if r]
    cross_basis = (operation in {"difference", "subtract"}
                   and {op.accounting_basis for op in operands} == {"gaap", "non_gaap"})
    labels = {"gaap": "GAAP ", "non_gaap": "Non-GAAP "} if cross_basis else {}
    references = "，".join(
        f"{labels.get(row.get('accounting_basis', 'gaap'), '')}"
        f"{row['period']}{row['scope']}{row['metric']} {_fmt(row['value'])}{row['unit']} [c{i}]"
        for i, row in enumerate(confirmed, 1)
    )
    if len(options) < 2 or len(confirmed) != len(options) or (
        operation != "sum" and len(confirmed) != 2
    ):
        gap = "缺少明确且可核实的计算操作数"
        return _present(confirmed, f"{references}。{gap}。" if references else gap + "。", missing=gap)
    first = confirmed[0]
    # An absolute or signed difference between two single quarters is supported.
    single_quarters = (operation in {"difference", "subtract"}
                       and len({to_simplified(operand.metric) for operand in operands}) == 1
                       and all(operand.period.startswith("Q") for operand in operands))
    comparable = all(_comparable(first, r, cross_quarter=single_quarters, cross_basis=cross_basis)
                     for r in confirmed[1:])
    if not comparable:
        return _present(confirmed, f"{references}。操作数的财务口径、期间类型或单位不一致。",
                        missing="操作数不可比")
    if operation == "sum" and not _can_sum(list(dict.fromkeys(operand.metric for operand in operands)),
                                          confirmed):
        gap = "无法确认明细互斥，合计可能重复计入重叠项目"
        return _present(confirmed, gap + "。", missing=gap)
    nums = [converted_value(r, first["unit"]) for r in confirmed]
    unit = first["unit"]
    suffix = ""
    fixed_precision = False
    if operation == "sum":
        formula = " + ".join(map(_fmt, nums))
        value = sum(nums)
    elif operation in {"difference", "subtract"}:
        left, right = nums
        same_metric = to_simplified(operands[0].metric) == to_simplified(operands[1].metric)
        if operation == "difference" and left != right:
            higher = confirmed[0 if left > right else 1]
            higher_basis = labels.get(higher.get("accounting_basis", "gaap"), "")
            suffix = f"，{higher_basis}{higher['period']}{higher['scope']}{higher['metric']}更高"
            left, right = max(left, right), min(left, right)
            formula = f"{_fmt(left)} − {_fmt(right)}"
            value = left - right
        elif operation == "subtract" and not same_metric and left >= 0 and right < 0:
            right_row = confirmed[1]
            if is_expense_or_outflow(right_row["metric"], right_row["section"]):
                # Negative-presented expense: deduct its magnitude (equivalent to left + right).
                formula = f"{_fmt(left)} − |{_fmt(right)}|"
                value = left + right
                suffix = f"（注：原表{right_row['metric']}以负数列报为 {_fmt(right)}{unit}）"
            else:
                gap = "负数列报语义不明确"
                return _present(
                    confirmed,
                    f"{references}。右操作数为负数且无法确认是否属于负列报费用科目，无法安全执行减法，请结合原表核实。",
                    missing=gap,
                )
        else:
            right_fmt = f"({_fmt(right)})" if right < 0 else _fmt(right)
            formula = f"{_fmt(left)} − {right_fmt}"
            value = left - right
    else:
        if not nums[1]:
            gap = "分母为零，无法计算占比"
            return _present(confirmed, gap + "。", missing=gap)
        formula = f"{_fmt(nums[0])} ÷ {_fmt(nums[1])}"
        precision = re.search(r"保留\s*([0-9零一二三四五六七八九两])\s*位小数", question)
        if precision:
            digit = precision[1].replace("两", "二")
            places = int(digit) if digit.isdigit() else "零一二三四五六七八九".index(digit)
            value = _percent(*nums, places=places)
            fixed_precision = True
        else:
            value = _percent(*nums)
        unit = "%"
        suffix = "（百分比）"
    display = format(value, "f") if fixed_precision else _fmt(value)
    return _present(confirmed, (
        f"根据披露值计算{_version_note(confirmed)}，{formula} = {display}{unit}{suffix}。操作数：{references}。"
    ))


def _can_sum(metrics: list[str], rows: list[dict]) -> bool:
    if len(rows) < 2:
        return False
    periods = {(r["year"], _period_type(r["period"])) for r in rows}
    if len(metrics) == 1 and len(periods) != len(rows):
        return False
    if len({(r["metric"], r["year"], _period_type(r["period"])) for r in rows}) != len(rows):
        return False
    for row in rows:
        kind = accounting_kind(row["metric"], row["unit"], row["section"])
        if kind in {"ratio_non_additive", "per_share"}:
            return False
        if len(periods) > 1:
            if (_balance_sheet(row) or row.get("period_kind") == "point"
                    or kind == "stock_point_in_time"):
                return False
            groups = row["document"]["metadata"].get("additive_groups", [])
            if kind != "flow_additive" and not any(row["metric"] in group for group in groups):
                return False
    if len(metrics) == 1:
        return all(not _period_type(row["period"]) for row in rows)
    # 数据维护者可在导入清单明确声明互斥的同一张表内明细项。
    documents = {r["document"]["id"] for r in rows}
    if len(documents) != 1 or len({r["section"] for r in rows}) != 1:
        return False
    groups = rows[0]["document"]["metadata"].get("additive_groups", [])
    return any(set(metrics) <= set(group) for group in groups)


def _same_document_conflict(rows: list[dict]) -> bool:
    seen = {}
    for row in rows:
        key = (row["document"]["id"], to_simplified(row["metric"]), row["year"],
               row["scope"], _granularity(row["period"]), row.get("fiscal_year_end", ""),
               row.get("version_tag", ""), row["restated"])
        prior = seen.setdefault(key, row)
        if prior is row:
            continue
        if not comparable_units(prior["unit"], row["unit"]) or (
            converted_value(row, prior["unit"]) != Decimal(prior["value"])
        ):
            return True
    return False


def _conflict_refusal(rows: list[dict]) -> dict:
    return _present(_distinct(rows), "同一原件同口径下存在不同数值，请指定表格或核实原文。",
                    missing="披露口径不唯一")


def _report_conflicts(rows: list[dict], prediction: bool) -> dict:
    scopes = {(r["document"]["company"], r["scope"], _granularity(r["period"]),
               r.get("fiscal_year_end", "")) for r in rows}
    if prediction or len(scopes) != 1:
        return _present(rows, "存在多项披露，请明确报告版本和口径。", missing="披露口径不唯一")
    ordered = sorted(rows, key=lambda r: (
        {"before_restatement": 0, "original": 0, "restatement_impact": 1, "after_restatement": 2}.get(
            r.get("version_tag", ""), 2 if r["restated"] else 0
        ),
        r["document"]["metadata"].get("report_date") or "",
    ))
    restated = any(r["restated"] for r in rows)
    intro = "现有披露包含追溯调整。" if restated else "不同披露给出的数值不同。"
    lines = []
    for index, row in enumerate(ordered, 1):
        vtag = row.get("version_tag", "")
        if vtag == "restatement_impact":
            kind = "更正影响数"
        elif row["restated"]:
            kind = "重述值"
        elif restated and index == 1:
            kind = "首次披露"
        else:
            kind = "披露值"
        name = row["document"]["filename"]
        lines.append(f"{name}的{kind}为 {_fmt(row['value'])}{row['unit']} [c{index}]。")
    return _present(ordered, intro + "\n" + "\n".join(lines))
