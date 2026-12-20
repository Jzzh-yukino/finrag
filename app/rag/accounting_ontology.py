"""保守识别报表项目的可加性。未登记的混合摘要项不参与跨期合计。"""
from __future__ import annotations

import re
from typing import Literal

AccountingKind = Literal["flow_additive", "stock_point_in_time", "ratio_non_additive", "per_share"]

_FLOWS = {
    "营业收入", "主营业务收入", "营业总收入", "营收", "营业成本", "营业利润", "利润总额",
    "净利润", "归母净利润", "归属于母公司股东的净利润", "研发费用", "研究与开发费用",
    "销售费用", "管理费用", "财务费用", "经营活动产生的现金流量净额", "经营性现金流净额",
    "收入", "毛利", "經營盈利", "除稅前盈利", "年度盈利", "銷售成本", "收入成本",
    "revenue", "revenues", "net income", "net sales", "operating income",
}
_STOCKS = {
    "总资产", "资产总计", "资产合计", "总负债", "负债合计", "净资产", "股东权益", "货币资金",
    "存货", "应收账款", "应付账款", "總資產", "資產總計", "總負債", "負債合計", "淨資產",
    "股東權益", "存貨", "應收賬款", "應付賬款",
    "total assets", "total liabilities", "total equity",
}

_NON_EXPENSE_TERMS = re.compile(
    r"净收入|淨收入|净盈利|净利润|淨利潤|利润|利潤|盈利|毛利|收益|净额|淨額|"
    r"资产|資產|负债|負債|权益|權益|现金流|現金流|率|占比|佔比|比例|比率|倍数|倍數|每股|"
    r"退税|退稅|返还|返還|补贴|補貼|抵减|抵減|冲回|沖回|"
    r"\b(?:income|profit|earnings|revenue|sales|margin|rate|ratio|percent|per share|eps|"
    r"asset|assets|liability|liabilities|equity|cash flow|ebitda|ebit|refundable|benefit|credit)\b",
    re.IGNORECASE,
)
_EXPENSE_ALLOW_INCOME_TAX = re.compile(
    r"所得税费用|所得稅費用|所得税开支|所得稅開支|所得税支出|所得稅支出|"
    r"\b(?:income tax(?:es)? expense|provision for income taxes?)\b",
    re.IGNORECASE,
)
_EXPENSE_ALLOW_COST_OF_SALES = re.compile(
    r"销售成本|銷售成本|销货成本|銷貨成本|营业成本|營業成本|收入成本|"
    r"\bcost of (?:sales|revenues?|goods sold)\b|\bcogs\b",
    re.IGNORECASE,
)
_EXPENSE_ALLOW_NET_OUTFLOW = re.compile(
    r"(?:利息|手续费及佣金|手續費及佣金|费用|費用|成本|支出|开支|開支)净支出|"
    r"(?:利息|手續費及佣金|費用|成本|支出|開支)淨支出",
    re.IGNORECASE,
)
_EXPENSE_ALLOW_IMPAIRMENT = re.compile(
    r"资产减值|資產減值|信用减值|信用減值|减值损失|減值損失|减值亏损|減值虧損|"
    r"\bimpairment\s+(?:loss(?:es)?|charges?|expenses?)\b",
    re.IGNORECASE,
)
_EXPENSE_TERMS = re.compile(
    r"费用|費用|开支|開支|支出|成本|减值|減值|损失|損失|"
    r"所得税|所得稅|税金|稅金|税费|稅費|税项|稅項|折旧|折舊|摊销|攤銷|"
    r"\b(?:expenses?|expenditures?|costs?|impairments?|losses?|loss on|"
    r"depreciation|amortization|amortisation|tax(?:es)?|interest expense|finance costs?)\b",
    re.IGNORECASE,
)


def is_expense_or_outflow(metric: str, section: str = "") -> bool:
    """判定科目是否明确属于成本、费用、支出、税费、减值或折旧摊销类项目。

    利润、净利润、净利息收入、递延所得税资产、现金流、比率等可合理为正或负的
    结果类/余额类科目严格返回 False。
    """
    name = " ".join(metric.strip().split())
    if not name:
        return False
    # Explicitly unambiguous compound expense names take precedence over generic
    # substrings such as "income" (income tax expense) or "sales" (cost of sales).
    if _EXPENSE_ALLOW_INCOME_TAX.search(name):
        return not bool(re.search(r"资产|資產|负债|負債|率|占比|佔比|asset|liability|rate|ratio", name, re.IGNORECASE))
    if _EXPENSE_ALLOW_COST_OF_SALES.search(name):
        return not bool(re.search(r"率|占比|佔比|比例|ratio|margin|%", name, re.IGNORECASE))
    if _EXPENSE_ALLOW_IMPAIRMENT.search(name):
        return not bool(re.search(r"准备|準備|率|占比|佔比|reserve|allowance|rate|ratio", name, re.IGNORECASE))
    if _EXPENSE_ALLOW_NET_OUTFLOW.search(name):
        return True
    if _NON_EXPENSE_TERMS.search(name):
        return False
    return bool(_EXPENSE_TERMS.search(name))


def accounting_kind(metric: str, unit: str, section: str = "") -> AccountingKind | None:
    name = metric.casefold().strip()
    if "/股" in unit or re.search(r"每股|per share|\beps\b", name):
        return "per_share"
    if unit in {"%", "％", "倍", "个百分点", "個百分點"} or re.search(
        r"率|占比|佔比|比重|比值|倍数|倍數|ratio|margin|percent", name
    ):
        return "ratio_non_additive"
    if name in _STOCKS or re.search(r"余额|餘額|期末|期初", name):
        return "stock_point_in_time"
    if name in _FLOWS or re.search(
        r"利润表|利潤表|损益表|損益表|收益表|现金流量表|現金流量表|"
        r"income statements?|cash flow statements?|"
        r"statements? of (?:income|profit|cash flows?|operations)", section, re.IGNORECASE
    ):
        return "flow_additive"
    return None
