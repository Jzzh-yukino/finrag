"""保守识别报表项目的可加性。未登记的混合摘要项不参与跨期合计。"""
from __future__ import annotations

import re
from typing import Literal

AccountingKind = Literal["flow_additive", "stock_point_in_time", "ratio_non_additive", "per_share"]

_FLOWS = {
    "营业收入", "主营业务收入", "营业总收入", "营收", "营业成本", "营业利润", "利润总额",
    "净利润", "归母净利润", "归属于母公司股东的净利润", "研发费用", "研究与开发费用",
    "销售费用", "管理费用", "财务费用", "经营活动产生的现金流量净额", "经营性现金流净额",
    "revenue", "revenues", "net income", "net sales", "operating income",
}
_STOCKS = {
    "总资产", "资产总计", "资产合计", "总负债", "负债合计", "净资产", "股东权益", "货币资金",
    "存货", "应收账款", "应付账款", "total assets", "total liabilities", "total equity",
}


def accounting_kind(metric: str, unit: str, section: str = "") -> AccountingKind | None:
    name = metric.casefold().strip()
    if "/股" in unit or re.search(r"每股|per share|\beps\b", name):
        return "per_share"
    if unit in {"%", "％", "倍", "个百分点"} or re.search(
        r"率|占比|比重|比值|倍数|ratio|margin|percent", name
    ):
        return "ratio_non_additive"
    if name in _STOCKS or re.search(r"余额|期末|期初", name):
        return "stock_point_in_time"
    if name in _FLOWS or re.search(
        r"利润表|损益表|现金流量表|income statements?|cash flow statements?|"
        r"statements? of (?:income|cash flows?|operations)", section, re.IGNORECASE
    ):
        return "flow_additive"
    return None
