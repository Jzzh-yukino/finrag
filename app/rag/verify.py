"""引用校验：答案里的每个数字论断必须能在被引 chunk 里找到依据。

设计决策（ADR-09）：金融场景幻觉零容忍，但"让 LLM 自己保证不编"
不可靠——所以校验是结构性的：抽取答案中的数字论断（含数字的句子），
逐个检查其数字与关键词是否出现在它引用的 chunk 文本里。任一论断
找不到依据 -> 整篇答案降级为"资料不足"拒答，而不是"带病输出"。

与 DataCrew 安全闸的同构思想：不信任生成端，用确定性规则兜底。
这里刻意用词面重合而不是语义相似——语义判断又需要一个模型，
而词面校验对"编数字"这类最高危幻觉已经足够（模型编的数字几乎不可能
恰好出现在语料里），且完全确定、可单测、零依赖。

FR-7 收紧三处（都是真实误判/漏判形态）：
1. **数字按边界匹配**：旧版子串匹配让 "5" 命中 "56.4"、"20" 命中 "2025"——
   编造的 5 亿元只要证据里出现 56.4% 就能蒙混过关。现在要求数字前后
   都不是数字/小数点。
2. **单位归一后比较**：亿元/万元/元/百分比先换算再比数值——"0.5亿元" 与
   "5000万元" 是同一个数，不能因为写法不同误杀。
3. **一句话里的所有 [cN] 都参与核对**：旧版只取第一个引用，一句话引了
   [c1][c2] 时 c2 的证据根本没被检查；现在把所有被引 chunk 拼起来核对，
   任何一个引用编号不存在都判无据。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, DecimalException
from itertools import combinations

from app.rag.metric_lexicon import METRIC_GROUPS
from app.rag.units import CURRENCIES, FACT_UNITS, SCALES

_CURRENCY_PREFIX = {
    "US$": "USD", "USD": "USD", "$": "USD", "HK$": "HKD", "HKD": "HKD",
    "EUR": "EUR", "€": "EUR", "¥": "CNY", "￥": "CNY", "RMB": "CNY", "CNY": "CNY",
    "JPY": "JPY", "GBP": "GBP", "AUD": "AUD", "A$": "AUD",
}
_ENGLISH_SCALE = {"billion": 10**9, "million": 10**6, "thousand": 10**3}
_PREFIX = "|".join(map(re.escape, _CURRENCY_PREFIX))
_SPACED_UNIT = r"(?:百万|亿|万|千)[ \t]+(?:" + "|".join(CURRENCIES) + ")"
_UNIT = (
    _SPACED_UNIT + "|" + "|".join(map(re.escape, sorted([*FACT_UNITS, *(u + "/股" for u in CURRENCIES)],
                                  key=len, reverse=True)))
    + r"|(?:亿|万)(?!(?:美元|港元|欧元|日元|英镑|澳元|美金|港币))"
    + r"|(?:billion|million|thousand)(?:\s*(?:USD|HKD|EUR|CNY|JPY|GBP|AUD))?"
    + r"|USD|HKD|EUR|CNY|JPY|GBP|AUD"
)
_DIGITS = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_NUM = re.compile(
    rf"(?<![\d.])(?P<sign>[+\-−负正]?)(?:(?P<prefix>{_PREFIX})[ \t]*(?P<inner>[+\-−]?))?"
    rf"(?P<num>{_DIGITS}(?:[eE][+-]?\d+)?)"
    r"(?:\s*[×xX*]\s*10\s*(?:\^|\*\*)?\s*(?P<exp>[+-]?\d+))?"
    rf"(?:[ \t]*(?P<unit>{_UNIT}))?(?!\d|\.\d)", re.IGNORECASE,
)
_ACCOUNTING = re.compile(
    rf"(?<!\w)\([ \t]*((?:(?:{_PREFIX})[ \t]*)?{_DIGITS})[ \t]*\)", re.IGNORECASE,
)
_DECLARED_UNIT = re.compile(rf"单位\s*[:：]\s*({_UNIT})", re.IGNORECASE)
_NEGATIVE = re.compile(r"亏损|净亏|净流出|下降|下滑|减少|跌|缩减|赤字")
_POSITIVE = re.compile(r"盈利|增长(?!率)|上升|增加|净流入")

# 全角数字/符号 → 半角，1 字符对 1 字符，保证 raw/span 不变。
_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９．，％＋－ｅＥ　",
    "0123456789.,%+-eE ",
)

# 中文数字（含财务大写）。只有带量级/单位/“百分之”的才当数字，
# 避免把“一个”里的“一”误识别成数据。
_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6,
    "柒": 7, "捌": 8, "玖": 9,
}
_CN_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000, "拾": 10, "佰": 100, "仟": 1000}
_CN_BIG_UNITS = {"万": 10_000, "亿": 100_000_000, "萬": 10_000, "億": 100_000_000}
_CN_UNITS = {**_CN_SMALL_UNITS, **_CN_BIG_UNITS}
_CN_MAGNITUDE = set(_CN_UNITS)
_CN_NUM = re.compile(
    r"(?P<sign>[负正]?)"
    r"(?P<prefix>百分之)?"
    r"(?P<num>[零〇一二三四五六七八九十百千万亿两"
    r"壹贰叁肆伍陆柒捌玖拾佰仟萬億]+"
    r"(?:点[零〇一二三四五六七八九]+)?)"
    rf"(?:\s*(?P<unit>{_UNIT}))?"
)

# 无引用论断的哨兵：刻意不用中文状态词——改写查询按词形过滤 missing
# 列表，中文状态词会被当证据词拼回问题，污染下一轮检索
NO_CITATION = "<no-citation>"

@dataclass(frozen=True)
class Quantity:
    raw: str
    value: Decimal
    currency: str
    dimension: str
    signed: bool
    polarity: int


@dataclass
class ClaimVerdict:
    claim: str          # 论断原文（含数字的句子）
    citation_id: str    # 论断引用的编号（多引用用 + 连接，如 c1+c2）
    supported: bool     # 数字+关键词是否都在被引 chunk 里
    missing: list[str]  # 缺失的证据词


_CALENDAR_DATE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})"
    r"(?:([-/.])\d{1,2}\2\d{1,2}|\s*年\s*\d{1,2}月(?:\s*\d{1,2}日)?)(?!\d)"
)
_FISCAL_YEAR_RE = re.compile(r"(?i)FY\s*((?:19|20)\d{2})(?!\d)")
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}\s*年")
_FILING_REF_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:10\s*-?\s*[KQ]|(?:8|6)\s*-\s*K|(?:20|40)\s*-\s*F|S\s*-\s*[13]"
    r"|(?:Item|Note|ASC|Section)\s+\d+(?:[.\-]\d+)*[A-Z]?|Part\s+(?:[IVX]+|\d+)"
    r"|Q[1-4]|[1-4]Q)(?![a-z0-9])"
)
_CITATION_RE = re.compile(r"\[(c\d+)\]")
_TRAILING_CITATIONS_RE = re.compile(r"(?:\[c\d+\][ \t]*)+(?:[。!?！？][ \t]*)?$")


def _parse_chinese_number(text: str) -> Decimal:
    """把中文数字（含财务大写）转成 Decimal；支持“点”小数与口语省略。

    口语规则：最后一个量级单位后只跟一个数字、且该单位后没有“零”时，
    尾数落在下一级（一万二=12000，一百二=120）；有“零”则严格解析
    （一万零二=10002，一百零二=102）。
    """
    text = text.replace("萬", "万").replace("億", "亿")
    integer, _, decimal = text.partition("点")
    total = 0
    section = 0
    number = 0
    last_unit = 0
    zero_after_unit = False
    for ch in integer:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            if ch == "零":
                zero_after_unit = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit >= 10_000:
                section = (section + number) * unit
                total += section
                section = 0
            else:
                section += (number or 1) * unit
            number = 0
            last_unit = unit
            zero_after_unit = False
    if number and last_unit >= 10 and not zero_after_unit:
        value = Decimal(total + section + number * (last_unit // 10))
    else:
        value = Decimal(total + section + number)
    if decimal:
        value += Decimal("0." + "".join(str(_CN_DIGITS[ch]) for ch in decimal))
    return value


def _is_chinese_number_candidate(match: re.Match[str]) -> bool:
    """过滤“一个/二〇二三”这类非数据中文串，只保留带量级/单位/百分之的。"""
    num = match.group("num")
    if not num:
        return False
    if num in {"万", "亿", "萬", "億"} and match.group("unit") in {"元", "亿元"}:
        return False  # “亿元/万元”是单位，不是数字
    has_digit = any(ch in _CN_DIGITS for ch in num)
    if not has_digit:
        return num == "十" and bool(match.group("unit") or match.group("prefix"))
    return bool(
        match.group("prefix")
        or match.group("unit")
        or any(ch in _CN_MAGNITUDE for ch in num)
    )


def _has_data_number(text: str) -> bool:
    """去掉年份/日期后还有没有数据数字。"""
    return bool(_parse_numbers(_number_text(text, keep_years=False)))


def _number_text(text: str, *, keep_years: bool = True) -> str:
    normalized = _CITATION_RE.sub(" ", text.translate(_FULLWIDTH_TRANS))
    normalized = _FILING_REF_RE.sub(" ", normalized)
    if keep_years:
        normalized = _CALENDAR_DATE_RE.sub(r"\1年", normalized)
        normalized = _FISCAL_YEAR_RE.sub(r"\1年", normalized)
        return normalized
    normalized = _CALENDAR_DATE_RE.sub(" ", normalized)
    normalized = _FISCAL_YEAR_RE.sub(" ", normalized)
    return _YEAR_RE.sub(" ", normalized)


def _inherit_table_units(text: str) -> str:
    """Expand only bare table cells with an explicit column unit or adjacent table legend."""
    if "|" not in text:
        return text
    lines = text.split("\n")
    units: list[str] = []
    caption = ""
    for i, line in enumerate(lines):
        if not line.strip().startswith("|"):
            units = []
            if line.strip():
                caption = line
            continue
        cells = line.strip().strip("|").split("|")
        if not units:
            legend = re.search(rf"[（(]({_UNIT})[）)]\s*[:：]?\s*$", caption)
            for cell in cells:
                column = re.search(rf"[（(]({_UNIT})[）)]", cell)
                units.append(column[1] if column else
                             legend[1] if legend and "金额" in cell else "")
            caption = ""
        elif len(cells) == len(units):
            for j, unit in enumerate(units):
                if unit:
                    cells[j] = re.sub(
                        rf"^(\s*[+\-−]?{_DIGITS})(?=\s*(?:\[c\d+\]\s*)*$)",
                        lambda m, u=unit: m[1] + u, cells[j],
                    )
            lines[i] = "|" + "|".join(cells) + "|"
    return "\n".join(lines)


def split_claims(answer: str, *, cohesive: bool = False) -> list[tuple[str, str]]:
    """把答案拆成 (论断, 引用编号) 对。

    三步预处理（缺一步引用校验就形同虚设）：
    1. 引用归属：LLM 习惯把引用放在句子末尾（"……56.4%。[c1]"），而按
       句号切会把 [c1] 切到下一段开头——claim 和它的引用被拆开，校验
       必然误杀。先把句末的 [cN] 挪到句首，让引用跟着它修饰的句子走。
    2. 去列表序号："1. 宁德润能……" 里的 "1" 是序号不是数据，不剥掉
       会被当成数字论断，还常因无引用而误杀整篇答案。
    3. 只有年份/日期的复述句不算数据论断（"你要查的是 2022 年的收入指标"）。

    一句话里可以有多个引用（"营收 X。[c1][c2]"）：按出现顺序去重后用
    "+" 连接。
    """
    # 句末引用 -> 句首（引用修饰的是它前面的句子）。
    # 支持一句多个引用 [c1][c2]：整条引用链一起搬到句首，否则按句号切分后
    # 后面的 [c2] 会掉到下一段、失去所属论断（FR-7 多引用 bug）。
    normalized = re.sub(
        r"([。!?！？])\s*((?:\[c\d+\][ \t]*)+)"
        r"|([；;\n])[ \t]*((?:\[c\d+\][ \t]*)+)(?=[\n。!?！？]|$)",
        lambda m: (m.group(2) or m.group(4)).strip() + (m.group(1) or m.group(3)),
        _inherit_table_units(answer),
    )
    suffix = _TRAILING_CITATIONS_RE.search(normalized) if cohesive else None
    inherited = _CITATION_RE.findall(suffix[0]) if suffix else []
    claims: list[tuple[str, str]] = []
    single_citation_scope = suffix and not _CITATION_RE.search(normalized[:suffix.start()])
    separator = r"[。！？!?\n]" if single_citation_scope else r"[。！？!?；;\n]"
    for sentence in re.split(separator, normalized):
        sentence = re.sub(
            r"(^|[：:，；;]|(?<!\d),)\s*\d+[.、)）](?!\d)\s*", r"\1", sentence.strip(),
        )
        # 先摘引用标记再查数字——[c1] 里的 1 不是数据，
        # 顺序反了会让每个带引用的句子都被当成数字论断
        citations = list(dict.fromkeys(_CITATION_RE.findall(sentence) or inherited))
        citation_id = "+".join(citations)
        sentence = re.sub(r"\[c\d+\]\s*", "", sentence).strip()
        if not sentence or not _has_data_number(sentence):
            continue
        claims.append((sentence, citation_id))
    return claims


# 拒答话术：模型“说不知道”时，把它当成 insufficient 终态（Q3）。
_DECLINE_RE = re.compile(
    r"无法确定|无法回答|无法提供|无法给出|无法计算|无法获取|无法判断|无法仅凭"
    r"|不能确定|未披露|未提供|未提及|未直接给出|未给出|没有直接给出|没有给出"
    r"|未找到|未包含|未涉及|没有(?:相关)?数据|无法核实|未说明|证据缺失|证据不支持|(?<!无)缺项"
)


def _asked_metric_phrases(question: str) -> set[str]:
    """问题里问的指标说法：注册词 + “X年的<短语>是多少”里的短语。"""
    phrases = set(_metric_terms_in(question))
    match = re.search(
        r"(?:年|财年|季度)的([^，。？?]{2,24}?)(?:是多少|为多少|多大|怎么样|如何|是什么|$|[，。？?])",
        question,
    )
    if match:
        phrases.add(match.group(1).strip())
    return {p for p in phrases if p}


def _has_positive_metric_answer(answer: str, question: str) -> bool:
    """答案里有没有“所问指标 + 数字”的正向陈述（用于区分拒答 vs 带免责的作答）。"""
    clauses = re.split(r"[，。；;\n]", answer)
    if "单月" in question or "最后一个月" in question:
        clauses = [clause for clause in clauses if "单月" in clause or "最后一个月" in clause]
    for phrase in _asked_metric_phrases(question):
        pattern = (
            re.escape(phrase)
            + r"\s*(?:（[^）]{0,8}）)?\s*"
            + r"(?:为|是|达到|录得|约|实现|[:：])?\s*[-+]?\d"
        )
        if any(re.search(pattern, clause) for clause in clauses):
            return True
    return False


def is_declining_answer(answer: str, question: str = "") -> bool:
    """答案是否在宣称拒答（Q3）。

    v2 边界指标实测：模型写“无法确定自由现金流是多少”，终态却是 done——
    校验只看“有没有编数字”，没有把“明确说不知道”当成拒答。v2 的拒答答案
    往往会先复述问题、再列一条**相关指标**的数字（“未提供自由现金流，仅提供
    经营性现金流 129.88 亿元”），所以不能要求整句无数字。

    判据：首句/末句含拒答词，且答案里没有“所问指标 + 数字”的正向陈述。
    正向陈述用问题里的指标说法（含同义词）判断，避免把“给了正确数字、只是
    补了一句未提供其他项”的答案误判成拒答。
    """
    clean = re.sub(r"\[c\d+\]", "", answer or "")
    # 年份不是“答案数字”：去掉 2023年 这类年份后再切句
    clean = re.sub(r"(?:19|20)\d{2}\s*年", "", clean)
    sentences = [s.strip() for s in re.split(r"[。；;\n]", clean) if s.strip()]
    if not sentences:
        return False
    probes = sentences if len(sentences) == 1 else [sentences[0], sentences[-1]]
    if not any(_DECLINE_RE.search(s) for s in probes):
        return False
    return not (question and _has_positive_metric_answer(clean, question))


def _metric_terms_in(claim: str) -> list[str]:
    return [s for group in METRIC_GROUPS.values() for s in group if s in claim]


def verify_answer(
    answer: str, chunks: list[dict], *, cohesive: bool = False, context: str = "",
) -> tuple[bool, float, list[ClaimVerdict]]:
    """校验答案。返回 (是否通过, 支持率, 逐论断裁定)。

    门禁策略是严格的：每个含数字的论断都必须带引用、且数字与实词都能在
    被引 chunk 里找到——一个都不放过。金融场景"带病输出"比"拒答"
    危险得多，所以这里不做比例折中；min_citation_overlap 只作为报告
    指标（支持率）留在配置里，不参与门禁。
    没有数字论断的纯定性回答直接放行——校验只管数字幻觉。
    """
    by_id = {c.get("citation_id"): c for c in chunks}
    verdicts: list[ClaimVerdict] = []
    claims = split_claims(answer, cohesive=cohesive)

    def cited_evidence(citation_id: str) -> str:
        ids = citation_id.split("+")
        return "\n".join(by_id[cid]["text"] for cid in ids) if all(cid in by_id for cid in ids) else ""

    # Only directly verified literals can serve as operands in another claim.
    operands = []
    if any(_CHANGE_RE.search(claim) for claim, _ in claims):
        for claim, citation_id in [*claims, *split_claims(context)]:
            evidence = cited_evidence(citation_id)
            if evidence and not _missing_evidence(claim, evidence):
                operands.extend(_cited_operands(claim, evidence))

    for claim, citation_id in claims:
        evidence = cited_evidence(citation_id)
        if not evidence:
            verdicts.append(ClaimVerdict(claim, citation_id, False, [NO_CITATION]))
            continue
        missing = _missing_evidence(claim, evidence, operands)
        verdicts.append(ClaimVerdict(claim, citation_id, not missing, missing))

    if not verdicts:
        return True, 1.0, verdicts  # 纯定性回答，放行
    supported = sum(1 for v in verdicts if v.supported)
    ratio = supported / len(verdicts)
    passed = all(v.supported for v in verdicts)
    return passed, ratio, verdicts


def _unit_info(unit: str, prefix: str = "") -> tuple[str, str, int]:
    currency = _CURRENCY_PREFIX.get(prefix.upper(), "UNSPECIFIED")
    if unit in {"%", "％", "倍"}:
        return currency, "multiple" if unit == "倍" else "percent", 1
    dimension = "per_share" if unit.endswith("/股") else "money"
    unit = re.sub(r"[ \t]+", "", unit.removesuffix("/股"))
    if unit in FACT_UNITS:
        code, factor = FACT_UNITS[unit]
    elif unit in {"亿", "万"}:
        code, factor = currency, SCALES[unit]
    elif unit:
        english = re.fullmatch(r"(billion|million|thousand)?\s*([A-Z]{3})?", unit, re.IGNORECASE)
        if not english:
            return "INVALID", "invalid", 1
        code = (english[2] or currency).upper()
        factor = _ENGLISH_SCALE.get((english[1] or "").lower(), 1)
    else:
        return (currency, "money" if prefix else "bare", 1)
    if prefix and currency != code:
        return "INVALID", "invalid", 1
    return code, dimension, factor


def _polarity(sign: str, context: str) -> int:
    # A change *to* an amount describes the level, not a negative amount.
    if re.search(r"(?:至|到)\s*$", context):
        context = ""
    negative, positive = _NEGATIVE.search(context), _POSITIVE.search(context)
    if sign in {"-", "−", "负"}:
        return 0 if "盈利" in context or "净流入" in context else -1
    if negative:
        return 0 if positive or sign else -1
    return 1


def _parse_numbers_ex(text: str) -> list[Quantity]:
    """Normalize scales to base units. Preserve source slices even for accounting signs."""
    normalized = text.translate(_FULLWIDTH_TRANS)
    # Only a complete parenthesized number gets an accounting sign, never a formula.
    normalized = _ACCOUNTING.sub(lambda m: "-" + m[1].ljust(len(m[0]) - 1), normalized)
    matches = [*_NUM.finditer(normalized),
               *(m for m in _CN_NUM.finditer(normalized) if _is_chinese_number_candidate(m))]
    out = []
    end = 0
    for m in sorted(matches, key=lambda hit: (hit.start(), -hit.end())):
        if m.start() < end:
            continue
        chinese = m.re is _CN_NUM
        sign = m["sign"] or ("" if chinese else m["inner"]) or ""
        unit = "%" if chinese and m["prefix"] else m["unit"] or ""
        prefix = "" if chinese else (m["prefix"] or "")
        is_year = bool(re.match(r"\s*年", normalized[m.end():]))
        if not unit and not prefix and not is_year:
            left = re.split(r"[。！？；;\n]", normalized[:m.start()])[-1]
            right = re.split(r"[。！？；;\n]", normalized[m.end():], maxsplit=1)[0]
            declared = set(_DECLARED_UNIT.findall(left + " " + right))
            if len(declared) == 1:
                unit = declared.pop()
        currency, dimension, factor = _unit_info(unit, prefix)
        try:
            value = (_parse_chinese_number(m["num"]) if chinese
                     else Decimal(m["num"].replace(",", "")))
            if not chinese and m["exp"]:
                value = value.scaleb(int(m["exp"]))
            value *= factor
        except (ValueError, DecimalException, OverflowError):
            out.append(Quantity(m[0], Decimal(0), "INVALID", "invalid", True, 0))
            continue
        context = re.split(r"[，,。！？；;|\n]", normalized[end:m.start()])[-1][-12:]
        polarity = 1 if is_year else _polarity(sign, context)
        if polarity < 0:
            value = -value
        end = m.end()
        if text[m.start()] == "(":
            closing = re.search(r"\)", text[m.start():])
            if closing:
                end = max(end, m.start() + closing.end())
        out.append(Quantity(text[m.start():end], value, currency, dimension, bool(sign), polarity))
    return out


def _parse_numbers(text: str) -> list[tuple[str, float, str]]:
    """Legacy tuple API. The old USD unit was one million dollars."""
    items = []
    for q in _parse_numbers_ex(text):
        kind, value = q.dimension, q.value
        if kind == "money" and q.currency not in {"CNY", "UNSPECIFIED"}:
            kind = q.currency.lower()
            if kind == "usd":
                value /= 10**6
        elif kind == "per_share":
            kind = q.currency.lower() + "/share"
        items.append((q.raw, float(value), kind))
    return items


def _compatible(a: Quantity, b: Quantity) -> bool:
    return (a.dimension == b.dimension and a.dimension != "invalid"
            and (a.currency == b.currency or {a.currency, b.currency} <= {"CNY", "UNSPECIFIED"}))


def _same_number(a: Quantity, b: Quantity) -> bool:
    return bool(a.polarity and a.polarity == b.polarity
                and _compatible(a, b) and a.value == b.value)


_AMOUNT = rf"[+\-−]?(?:{_PREFIX})?{_DIGITS}(?:[ \t]*(?:{_UNIT}))?"
_BINARY = rf"(?P<a>{_AMOUNT})\s*(?P<op>[-−–+＋÷/])\s*(?P<b>{_AMOUNT})"
_GROWTH_RE = re.compile(
    rf"[（(]\s*(?P<a>{_AMOUNT})\s*[-−–]\s*(?P<b>{_AMOUNT})\s*[）)]"
    rf"\s*[÷/]\s*(?P<base>{_AMOUNT})(?:\s*[×*]\s*100%)?\s*=\s*(?P<result>{_AMOUNT})"
)
_EQUATION_RE = re.compile(rf"(?<![\d.]){_BINARY}\s*=\s*(?P<result>{_AMOUNT})")
_PAREN_DIFFERENCE_RE = re.compile(
    rf"(?<![\d.])(?P<result>{_AMOUNT})\s*[（(]\s*{_BINARY}\s*[）)]"
)
_CHANGE_RE = re.compile(
    r"差额|相差|差异|差值|净增加|净减少|增加|减少|增多|多出|少于|多了|少了"
    r"|高出|低于|增长率?|下降率?|变动|净增|净减|净变化|变化|合计|之和|总计|占比|比例"
)
_CHANGE_RESULT_RE = re.compile(
    rf"(?:{_CHANGE_RE.pattern})(?:了|的?金额)?(?:为|是|约|达|[:：]|\s)*"
    rf"(?P<result>{_AMOUNT})(?![\d.]|,\d|\s*年)"
)
_LEADING_DIFFERENCE_RE = re.compile(rf"(?<![\d.,])(?P<result>{_AMOUNT})\s*(?:的)?(?:差额|差值|差异)")


def _inherit_formula_unit(n: Quantity, result: Quantity) -> Quantity:
    if n.dimension == "bare" and result.dimension == "money":
        token = _NUM.fullmatch(result.raw)
        if token:
            _, _, factor = _unit_info(token["unit"] or "", token["prefix"] or "")
            return Quantity(n.raw, n.value * factor, result.currency, "money", n.signed, n.polarity)
    return n


def _operand_matches(number: Quantity, evidence: list[Quantity]) -> list[Quantity]:
    return [item for item in evidence if _same_number(number, item)]


def _cited_operands(claim: str, evidence: str) -> list[Quantity]:
    claim = _number_text(claim, keep_years=False)
    claim = _EQUATION_RE.sub(r"\g<a>；\g<b>", claim)
    claim = _PAREN_DIFFERENCE_RE.sub(r"\g<a>；\g<b>", claim)
    claim = _CHANGE_RESULT_RE.sub(" ", _LEADING_DIFFERENCE_RE.sub(" ", claim))
    available = _parse_numbers_ex(_number_text(evidence, keep_years=False))
    return [n for n in _parse_numbers_ex(claim) if _operand_matches(n, available)]


def _difference_matches(result: Quantity, a: Quantity, b: Quantity, *, magnitude: bool) -> bool:
    if not _compatible(a, b) or not _compatible(a, result):
        return False
    delta = a.value - b.value
    return (abs(delta) == abs(result.value) if magnitude and not result.signed
            else delta == result.value)


def _percent_matches(result: Quantity, a: Quantity, b: Quantity, *, growth: bool) -> bool:
    if (not _compatible(a, b) or b.value <= 0 or result.dimension != "percent"
            or a.dimension != "money" or not result.polarity):
        return False
    exact = (a.value - b.value if growth else a.value) * 100 / b.value
    precision = Decimal(1).scaleb(min(0, result.value.as_tuple().exponent))
    try:
        return exact.quantize(precision, rounding=ROUND_HALF_UP) == result.value
    except DecimalException:
        return False


def _sum_matches(result: Quantity, a: Quantity, b: Quantity) -> bool:
    return (a.dimension == "money" and _compatible(a, b) and _compatible(a, result)
            and a.value + b.value == result.value)


def _money_scale(number: Quantity) -> int | None:
    token = _NUM.fullmatch(number.raw.translate(_FULLWIDTH_TRANS))
    if number.dimension == "money" and token and (token["unit"] or token["prefix"]):
        return _unit_info(token["unit"] or "", token["prefix"] or "")[2]
    return None


def _formula_pairs(
    a: Quantity, b: Quantity, evidence: list[Quantity], *, percent: bool,
) -> list[tuple[Quantity, Quantity]]:
    if percent and a.dimension == b.dimension == "bare":
        # A percentage supplies no monetary scale. Infer it only from a pair in the citations.
        amounts = [(item, scale) for item in evidence if (scale := _money_scale(item))]
        return [
            (x, y) for x, sx in amounts if x.polarity == a.polarity and x.value == a.value * sx
            for y, sy in amounts if y.polarity == b.polarity and y.value == b.value * sy
            and x is not y and x.currency == y.currency and sx == sy
        ]
    return [(x, y) for x in _operand_matches(a, evidence) for y in _operand_matches(b, evidence)
            if x is not y]


def _check_explicit_formulas(
    claim: str, literal_evidence: list[Quantity],
) -> tuple[str, bool, list[str]]:
    derived = False
    errors = []

    def check_formula(match: re.Match[str], *, magnitude: bool) -> str:
        nonlocal derived
        a, b, result = (_parse_numbers_ex(match[key])[0] for key in ("a", "b", "result"))
        a, b = (_inherit_formula_unit(n, result) for n in (a, b))
        valid = False
        growth = match.re is _GROWTH_RE
        percent = growth or match["op"] in {"/", "÷"}
        for x, y in _formula_pairs(a, b, literal_evidence, percent=percent):
            if growth:
                base = _parse_numbers_ex(match["base"])[0]
                denominator = b if b.dimension == "bare" else y
                valid = _same_number(base, denominator) and _percent_matches(result, x, y, growth=True)
            elif percent:
                valid = _percent_matches(result, x, y, growth=False)
            elif match["op"] in {"+", "＋"}:
                valid = _sum_matches(result, x, y)
            else:
                valid = _difference_matches(result, x, y, magnitude=magnitude)
            if valid:
                break
        if valid:
            derived = True
        else:
            errors.append(match[0])
        return " "

    # Consume equations even if the incorrect result happens to be a literal in the evidence.
    remaining = _GROWTH_RE.sub(lambda m: check_formula(m, magnitude=False), claim)
    remaining = _EQUATION_RE.sub(lambda m: check_formula(m, magnitude=False), remaining)
    remaining = _PAREN_DIFFERENCE_RE.sub(lambda m: check_formula(m, magnitude=True), remaining)
    return remaining, derived, errors


_CLAUSE_BREAK = re.compile(r"[，；;。\n、]|,(?!\d{3}(?!\d))|(?<=[元币镑%股倍])(?:和|与|及|以及)")
_COMPARISON = re.compile(r"较|(?<!同)(?<!环)比(?!例|率)")
_DIRECTED = re.compile(r"增加|减少|增多|多出|少于|多了|少了|高出|低于|增长|下降|净增|净减")
_LIST_SEPARATOR = re.compile(r"、|和|与|以及|及|，|,(?!\d{3}(?!\d))")


def _fact_clauses(text: str) -> list[str]:
    """Align parallel label/value lists before separating individual facts."""
    if "分别" in text:
        labels, values = re.split(r"分别(?:为|是)?", text, maxsplit=1)
        names, amounts = _LIST_SEPARATOR.split(labels), _LIST_SEPARATOR.split(values)
        if len(names) == len(amounts) and len(names) > 1:
            return [name + amount for name, amount in zip(names, amounts, strict=True)]
    return _CLAUSE_BREAK.split(text)


def _metric_groups(claim: str) -> list[tuple[str, ...]]:
    return [terms for label, terms in METRIC_GROUPS.items()
            if label != "同比增长" and any(t in claim for t in terms)]


def _directed_difference(
    claim: str, evidence: str, change: str, result: Quantity, rows: list[list[Quantity]],
) -> bool:
    """Bind target and baseline before testing a directional change."""
    clauses = _fact_clauses(evidence)
    groups = _metric_groups(claim)
    if len(groups) == 1:
        clauses = [part for part in clauses if not _metric_terms_in(part)
                   or any(t in part for t in groups[0])]
        evidence = "\n".join(clauses)
    dated: list[tuple[int, Quantity]] = []
    periods: dict[str, list[Quantity]] = {"本期": [], "上期": []}
    for clause in clauses:
        years = _YEAR_RE.findall(clause)
        amounts = [n for n in _parse_numbers_ex(_number_text(clause, keep_years=False))
                   if _compatible(result, n)]
        if len(years) == len(amounts) == 1:
            dated.append((int(years[0][:4]), amounts[0]))
        for period, observations in periods.items():
            if period in clause:
                observations.extend(amounts)
    comparison = _COMPARISON.split(claim, maxsplit=1)
    if len(comparison) == 2:
        operands = []
        for label in comparison:
            scoped = _literal_scope(label, evidence)
            matches = [n for n in _parse_numbers_ex(_number_text(scoped, keep_years=False))
                       if _compatible(n, result)]
            if len(matches) != 1:
                return False
            operands.append(matches[0])
        target, base = operands
    elif len(dated) == 2 and dated[0][0] != dated[1][0]:
        (_, base), (_, target) = sorted(dated, key=lambda item: item[0])
    elif all(len(values) == 1 for values in periods.values()):
        target, base = periods["本期"][0], periods["上期"][0]
    elif re.search(r"(?:从|由).*(?:至|到)", claim):
        stated = [n for n in _parse_numbers_ex(_number_text(claim, keep_years=False))
                  if _compatible(result, n)]
        if len(stated) != 2:
            return False
        base, target = stated
    else:
        # Financial tables list the current period before the comparison column.
        if dated or not re.search(r"[|｜]", evidence):
            return False
        pairs = [[n for n in row if _compatible(result, n)] for row in rows]
        pairs = [pair for pair in pairs if len(pair) == 2]
        if len(pairs) != 1:
            return False
        target, base = pairs[0]
    delta = target.value - base.value
    decreasing = bool(re.search(r"减少|少于|少了|低于|下降|净减", change))
    return (target.polarity != 0 and base.polarity != 0 and delta != 0
            and (not result.signed or result.value == delta)
            and (delta < 0) == decreasing and abs(delta) == abs(result.value))


def _check_prose_derived_claims(
    claim: str, evidence: str, literal_evidence: list[Quantity], context: list[Quantity],
) -> tuple[str, bool, list[str]]:
    remaining, derived, errors = claim, False, []
    results = {
        match.span("result"): match
        for pattern in (_CHANGE_RESULT_RE, _LEADING_DIFFERENCE_RE)
        for match in pattern.finditer(remaining)
    }
    if not results:
        return remaining, derived, errors
    # Other derived values cannot be reused as operands.
    literals = _CHANGE_RESULT_RE.sub(" ", _LEADING_DIFFERENCE_RE.sub(" ", remaining))
    mentioned = _parse_numbers_ex(_number_text(literals, keep_years=False))
    local = {match for n in mentioned for match in _operand_matches(n, literal_evidence)}
    verified = local | {match for n in context for match in _operand_matches(n, literal_evidence)}
    metrics = _metric_terms_in(claim)
    rows = []
    for line in evidence.splitlines():
        if metrics and not any(term in line for term in metrics):
            continue
        # A neighbouring metric is not the previous period of the named one.
        clauses = re.split(r"[，；;。]|,(?!\d{3})", line)
        if metrics and len(clauses) > 1:
            names = [c for c in clauses if any(t in c for t in metrics)]
            line = "，".join(names)
        rows.append(_parse_numbers_ex(_number_text(line, keep_years=False)))
    pairs = [*combinations(verified, 2), *(pair for row in rows for pair in combinations(row, 2))]
    for (start, end), match in sorted(results.items(), reverse=True):
        parsed = _parse_numbers_ex(match[0])
        if not parsed:
            continue
        result = parsed[0]
        directed = result.dimension == "money" and _DIRECTED.search(match[0])
        if directed and not any(match[0] in line for line in evidence.splitlines()):
            if _directed_difference(literals, evidence, match[0], result, rows):
                remaining = remaining[:start] + " " + remaining[end:]
                derived = True
            else:
                errors.append(match[0])
            continue
        if _operand_matches(result, literal_evidence):
            # Verbatim values stay in the claim for normal literal and scope checks.
            continue
        amounts = [n for n in mentioned if n.dimension == "money"]
        if not amounts:
            amounts = [n for n in context if n.dimension == "money"]
        if re.search(r"合计|之和|总计", match[0]) or result.dimension == "percent":
            # A single metric with two explicitly dated observations supplies its own operands.
            year_text = literals
            if not amounts and len(rows) == 1 and len(set(_YEAR_RE.findall(evidence))) == 2:
                amounts = [n for n in rows[0] if n.dimension == "money"]
                year_text = evidence
            if len(amounts) != 2:
                continue
            a, b = amounts
            if not any(x is not y for x in _operand_matches(a, literal_evidence)
                       for y in _operand_matches(b, literal_evidence)):
                errors.append(match[0])
                continue
            if result.dimension == "percent":
                growth = bool(re.search("增长|下降|增加|减少", match[0]))
                years = _YEAR_RE.findall(year_text)
                if growth and (re.search(r"由.*(?:至|到)|从.*(?:至|到)", literals)
                               or (len(years) == 2 and years[0][:4] < years[1][:4])):
                    a, b = b, a
                valid = _percent_matches(result, a, b, growth=growth)
            else:
                valid = _sum_matches(result, a, b)
            if not valid:
                errors.append(match[0])
        else:
            valid = any(
                _difference_matches(result, a, b, magnitude=True)
                or _difference_matches(result, b, a, magnitude=True)
                for a, b in pairs
            )
        if valid:
            remaining = remaining[:start] + " " + remaining[end:]
            derived = True
    return remaining, derived, errors


def _check_calculations(
    claim: str, evidence: str, context: list[Quantity],
) -> tuple[str, bool, list[str]]:
    if not _CHANGE_RE.search(claim) and "=" not in claim and not re.search(r"[（(]", claim):
        return claim, False, []
    literals = _parse_numbers_ex(_number_text(evidence, keep_years=False))
    remaining, formula, errors = _check_explicit_formulas(claim, literals)
    remaining, derived, missing = _check_prose_derived_claims(remaining, evidence, literals, context)
    return remaining, formula or derived, errors + missing


def _literal_scope(claim: str, evidence: str) -> str:
    """Keep a repeated amount bound to its metric, year and reporting scope when explicit."""
    clauses = _fact_clauses(evidence)
    candidates = [c for c in clauses if _has_data_number(c)]
    if not candidates:
        return evidence
    count = len(candidates)
    # Only narrow an axis where each alternative has an explicit label.
    for pattern in (_YEAR_RE, re.compile(r"母公司(?!股东)|合并"), re.compile(r"[一-龥]{1,8}公司")):
        wanted = {m[0] for m in pattern.finditer(claim)}
        if len(wanted) == 1 and all(pattern.search(c) for c in candidates):
            candidates = [c for c in candidates if any(m[0] in wanted for m in pattern.finditer(c))]
    metrics = _metric_groups(claim)
    if len(metrics) == 1 and any(t in evidence for t in metrics[0]):
        named = [c for c in candidates if any(t in c for t in metrics[0])]
        if all(_metric_terms_in(c) for c in candidates):
            candidates = named
    if "实际" in claim:
        candidates = [c for c in candidates if not re.search("预计|预测|预期|目标|展望", c)]
    if not candidates:
        return ""
    if len(candidates) == count:
        return evidence
    return "\n".join(candidates)


def _missing_evidence(
    claim: str, evidence: str, context: list[Quantity] | None = None,
) -> list[str]:
    """论断里找不到依据的成分。

    两层检查，严格程度不同：
    1. 数字（硬门禁）：论断里的每个数字都必须在被引证据里按**边界 + 单位**
       找到——模型编的数字几乎不可能恰好出现在语料里，这一层拦最高危的幻觉。
       双向校验币种和极性，允许方向词等价于对应的显式符号。
    2. 内容词（软门禁）：把论断切中文二元组，至少 2 个要能在证据里
       找到——防止"数字碰巧对上但话题完全不对"的张冠李戴。
       软门禁不要求全部命中：答案的引导语（"根据检索到的研报内容："）
       不是论断内容，逐词要求全中会把正常答案误杀（实测踩坑）。
    """
    normalized, derived, missing = _check_calculations(_number_text(claim), evidence, context or [])
    # All named monetary operands must occur in the evidence for a multi-metric claim.
    groups = _metric_groups(claim)
    if len(groups) > 1 and re.search(r"[一-龥]", evidence):
        missing.extend(terms[0] for terms in groups if not any(t in evidence for t in terms))
    # A sentence may cite multiple facts. Match each amount against its own
    # labelled clause instead of matching the whole sentence as a bag of numbers.
    years = set(_YEAR_RE.findall(normalized))
    for part in _fact_clauses(normalized):
        numbers = _parse_numbers_ex(part)
        if not numbers:
            continue
        literals = _parse_numbers_ex(_number_text(part, keep_years=False))
        label = part
        if len(years) == 1 and not _YEAR_RE.search(part):
            label = next(iter(years)) + part
        if len(literals) > 1 and (len(set(_YEAR_RE.findall(part))) > 1 or len(groups) > 1):
            missing.append("多项数值缺少逐项对应关系")
        scoped = _literal_scope(label, evidence) if len(literals) == 1 else evidence
        evidence_numbers = _parse_numbers_ex(_number_text(scoped))
        for quantity in numbers:
            if not _operand_matches(quantity, evidence_numbers):
                missing.append(quantity.raw)
    if not re.search(r"[一-龥]", evidence) and re.search("[A-Za-z]{3,}", evidence):
        return missing
    bigrams = _content_bigrams(claim)
    if re.fullmatch(rf"(?:{_NEGATIVE.pattern})\s*{_AMOUNT}", claim):
        return missing  # The direction word itself is already checked by numeric polarity.
    hits = sum(1 for g in bigrams if g in evidence)
    # 短论断（“670.91亿元”：只有“亿元”一个内容词）不能按 2 个二元组要求，
    # 否则答案数字完全正确也会被判无据；数字硬门禁仍是主要依据。
    if bigrams and hits < min(2, len(bigrams)) and not (derived and not _metric_terms_in(claim)):
        missing.append(f"内容词命中不足({hits}/{len(bigrams)})")
    return missing


def _content_bigrams(text: str) -> list[str]:
    """论断的中文内容二元组（去停用 glue：问答套话不是证据）。"""
    stop = {"根据", "研报", "内容", "检索", "资料", "显示", "所示", "如下"}
    out: list[str] = []
    for run in re.findall(r"[一-龥]{2,}", text):
        if len(run) == 2:
            if run not in stop:
                out.append(run)
        else:
            out.extend(run[i : i + 2] for i in range(len(run) - 1))
    return [g for g in out if g not in stop]
