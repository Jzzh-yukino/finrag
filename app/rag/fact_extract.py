"""从研报正文 / 表格抽取结构化事实（FR-10 返工：不得读取 ground truth）。

为什么必须这样（返工单 RW-1）：
旧版 `ingest` 直接把 `Report.facts`（语料生成器产出的**标准答案**）写进
`rag.facts`，聚合节点查表等于抄答案——industry_max 20/20 不能证明系统能从
文本里取数。本模块只接收 `text / source / year / company` 元信息，用
"指标词 + 数值 + 单位" 与 Markdown 表格解析事实；**抽不出来就不入表**。

评测代码（`app/eval/*`、tests）可以读 `Report.facts` 做 P/R 对账；生产入库
路径不允许 import corpus 的 `all_facts`，由 AST 不变量测试守死。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from app.rag.corpus import Report
from app.rag.units import FACT_UNITS, MONEY_CODES

_NUMBER = r"[-−－]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AMOUNT = r"亿元|万元|元"
_BODY_PATTERNS = {
    label: re.compile(rf"{name}\s*(?:为|达)?\s*({_NUMBER})\s*({units})")
    for label, name, units in (
        ("营业收入", r"(?:实现)?营业收入", _AMOUNT),
        ("同比增长", "同比增长", "%|％"),
        ("归母净利润", "归母净利润", _AMOUNT),
        ("毛利率", "毛利率", "%|％"),
        ("研发费用率", "研发费用率", "%|％"),
        ("经营性现金流", "经营性现金流净额", _AMOUNT),
    )
}
_SENTENCE = re.compile(r"[。；;！？\n]")
_COMMA = re.compile(r"，|,(?!\d{3}(?:\D|$))")
_MONEY = "|".join(sorted(
    (u for u, (code, _) in FACT_UNITS.items() if code in MONEY_CODES), key=len, reverse=True,
))
_COLUMN_UNIT = re.compile(rf"(?:[（(]|收入\s*[/：:]?)\s*(?:单位[：:]\s*)?({_MONEY})\s*[）)]?$")
_NON_ACTUAL = re.compile(r"预计|预期|预测|展望|目标|上年|去年|同期|上期|前年|(?:19|20)\d{2}\s*[EeFf]")
_NORMALIZE = str.maketrans("−－％", "--%")
_FACT_VALUE = re.compile(rf"({_NUMBER})\s*({_AMOUNT}|%|％)")


@dataclass(frozen=True)
class IngestDoc:
    """入库 DTO：只有文本与元信息，**没有 facts**。"""

    source: str
    title: str
    industry: str | None
    report_date: str | None
    text: str
    year: int
    company_short: str | None = None
    abbr: str | None = None
    code: str | None = None
    company_full: str | None = None


def doc_from_report(report: Report) -> IngestDoc:
    """从 Report 只取文本/元信息构建 DTO；不读 report.facts。"""
    company = getattr(report, "company", None)
    return IngestDoc(
        source=report.source,
        title=report.title,
        industry=report.industry,
        report_date=report.report_date,
        text=report.text,
        year=int(report.year or 0),
        company_short=getattr(company, "short", None),
        abbr=getattr(company, "abbr", None),
        code=getattr(company, "code", None),
        company_full=getattr(company, "full", None),
    )


def _priority(clause: str, year: int | None) -> int:
    years = {int(y) for y in re.findall(
        r"(?<!\d)((?:19|20)\d{2})(?=\s*(?:年|[EeFf]|公司|实现|合并|营业收入|归母净利|毛利率))",
        clause,
    )}
    if _NON_ACTUAL.search(clause) or (year is not None and years - {year}):
        return -1
    return int(bool(years or re.search(r"本年|本期|报告期", clause)))


def _amount(raw: str) -> Decimal:
    return Decimal(raw.translate(_NORMALIZE).replace(",", ""))


def _body_matches(text: str, metric: str, year: int | None) -> list[tuple[int, re.Match[str]]]:
    pattern = _BODY_PATTERNS.get(metric)
    if not pattern:
        return []
    candidates = []
    for sentence in _SENTENCE.split(text):
        if "|" in sentence:
            continue
        priority = 0
        for clause in _COMMA.split(sentence):
            # A comma does not end the preceding forecast or reporting period.
            priority = _priority(clause, year) or priority
            if priority >= 0:
                candidates.extend((priority, match) for match in pattern.finditer(clause))
    return candidates


def _selected_match(text: str, metric: str, year: int | None) -> re.Match[str] | None:
    candidates = _body_matches(text, metric, year)
    best = max((priority for priority, _ in candidates), default=-1)
    matches = [m for priority, m in candidates if priority == best]
    values = {(_amount(m[1]), m[2].translate(_NORMALIZE)) for m in matches}
    return matches[0] if len(values) == 1 else None


def supports_body_fact(text: str, metric: str, answer: str, year: int | None = None) -> bool:
    expected = _FACT_VALUE.fullmatch(answer)
    match = _selected_match(text, metric, year)
    return bool(expected and match and _amount(match[1]) == _amount(expected[1])
                and match[2].translate(_NORMALIZE) == expected[2].translate(_NORMALIZE))


def _fact(doc: IngestDoc, chunks: list, metric: str, segment: str | None,
          raw: str, unit: str, needle: str) -> dict:
    unit = unit.translate(_NORMALIZE)
    number = _amount(raw)
    key = f"segment-{segment}" if segment else metric
    return {
        "fact_id": f"{doc.source}-{key}", "year": doc.year, "metric": metric,
        "segment": segment, "value": float(number), "unit": unit,
        "answer": raw.translate(_NORMALIZE) + unit,
        "chunk_index": next((int(c.chunk_index) for c in chunks if needle in c.text), 0),
    }


def _body_facts(doc: IngestDoc, chunks: list) -> list[dict]:
    rows = []
    for metric in _BODY_PATTERNS:
        match = _selected_match(doc.text, metric, doc.year)
        if not match:
            continue
        rows.append(_fact(doc, chunks, metric, None, match[1], match[2], match[0]))
    return rows


def _segment_facts(doc: IngestDoc, chunks: list) -> list[dict]:
    """按表头绑定业务名和当期收入，排除占比、增速及预测列。"""
    active = False
    layout = None
    rows: dict[str, dict] = {}
    conflicts = set()
    for line in doc.text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            active = "分业务收入" in line and _priority(line, doc.year) >= 0
            layout = None
        if not active or not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        labels = [i for i, c in enumerate(cells) if c in {"业务板块", "业务", "板块", "项目", "业务名称"}]
        if labels:
            columns = [(i, _priority(c, doc.year)) for i, c in enumerate(cells)
                       if "收入" in c and not re.search("比|率|增速|增长", c)]
            best = max((rank for _, rank in columns), default=-1)
            indices = [i for i, rank in columns if rank == best and rank >= 0]
            layout = None
            if len(labels) == len(indices) == 1:
                header = cells[indices[0]]
                unit = _COLUMN_UNIT.search(header)
                if not unit and re.search(r"[（(]|元|币|镑|单位", header):
                    continue
                layout = (labels[0], indices[0], unit[1] if unit else None, len(cells))
            continue
        if not layout or len(cells) != layout[3]:
            continue
        label, index, unit, _ = layout
        segment = cells[label]
        cell = re.fullmatch(rf"({_NUMBER})\s*({_MONEY})?", cells[index])
        if not segment or not cell or not (cell[2] or unit) or (cell[2] and unit and cell[2] != unit):
            continue
        row = _fact(doc, chunks, "分业务收入", segment, cell[1], cell[2] or unit, line)
        if segment in rows and rows[segment]["answer"] != row["answer"]:
            conflicts.add(segment)
        rows[segment] = row
    return [row for segment, row in rows.items() if segment not in conflicts]


def extract_facts(doc: IngestDoc, chunks: list) -> list[dict]:
    """正文 + 分业务表格 -> rag.facts 行。抽不出来就不入表。"""
    return [*_body_facts(doc, chunks), *_segment_facts(doc, chunks)]
