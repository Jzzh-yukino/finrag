"""Build the frozen SEC answer-review questions from locally saved filings."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from bs4 import BeautifulSoup

SEC = "https://www.sec.gov/Archives/edgar/data/"
# Selection and wording are fixed before the first model call.
ISSUERS = {
    "AAPL": ("苹果", "320193/000032019325000079/aapl-20250927.htm",
             "2025-09-27", "2024-09-28", "revenue_customer"),
    "NVDA": ("英伟达", "1045810/000104581025000023/nvda-20250126.htm",
             "2025-01-26", "2024-01-28", "revenue"),
    "WMT": ("沃尔玛", "104169/000010416925000021/wmt-20250131.htm",
            "2025-01-31", "2024-01-31", "revenue"),
    "KO": ("可口可乐", "21344/000002134425000011/ko-20241231.htm",
           "2024-12-31", "2023-12-31", "revenue"),
    "TSLA": ("特斯拉", "1318605/000162828025003063/tsla-20241231.htm",
             "2024-12-31", "2023-12-31", "revenue_customer"),
    "V": ("Visa", "1403161/000140316124000058/v-20240930.htm",
          "2024-09-30", "2023-09-30", "revenue_customer"),
}
CONCEPTS = {
    "revenue_customer": "RevenueFromContractWithCustomerExcludingAssessedTax",
    "revenue": "Revenues",
    "operating_income": "OperatingIncomeLoss",
    "parent_profit": "NetIncomeLoss",
    "group_profit": "ProfitLoss",
    "assets": "Assets",
    "ocf": "NetCashProvidedByUsedInOperatingActivities",
    "icf": "NetCashProvidedByUsedInInvestingActivities",
    "basic_eps": "EarningsPerShareBasic",
    "diluted_eps": "EarningsPerShareDiluted",
}
METRICS = {
    "operating_income": "营业利润",
    "assets": "合并总资产",
    "ocf": "经营活动现金流量净额",
    "icf": "投资活动现金流量净额",
    "basic_eps": "基本每股收益",
    "diluted_eps": "稀释每股收益",
}
CAUSES = {
    "AAPL": (
        "Greater China net sales decreased during 2025",
        "苹果管理层把FY2025大中华区净销售额下滑主要归因于什么？也说明抵消因素。",
        ("苹果年报管理层将FY2025大中华区净销售额减少主要归因于 iPhone 净销售额减少，"
        "Mac 净销售额增加抵消了部分跌幅。"),
        ["iPhone 净销售额减少", "Mac 净销售额上升部分抵消"],
    ),
    "NVDA": (
        "was primarily due to higher U.S.-based Compute & Networking segment demand",
        "英伟达在年报里把FY2025美国客户收入增长主要归因于什么？",
        "英伟达年报将FY2025美国客户收入的增加主要归因于美国市场对计算与网络业务产品的需求增长。",
        ["美国市场计算与网络业务需求增加"],
    ),
    "WMT": (
        "Our total revenues increased $32.9 billion",
        "沃尔玛年报怎么解释FY2025总营收增长？说主要驱动即可。",
        "沃尔玛管理层指出，FY2025总营收增加主要来自净销售额增长。",
        ["净销售额增长"],
    ),
    "KO": (
        "This decrease was primarily driven by the $6.0 billion IRS Tax Litigation Deposit",
        "可口可乐管理层解释FY2024经营现金流下滑时提到什么与美国税务诉讼相关的因素？",
        "可口可乐将FY2024经营活动现金流量净额下滑部分归因于向美国国税局缴纳税务诉讼保证金。",
        ["向美国国税局缴纳税务诉讼保证金"],
    ),
    "TSLA": (
        "Automotive sales revenue decreased $6.03 billion",
        "特斯拉管理层说FY2024汽车销售收入减少。主要价格因素是什么？",
        ("特斯拉管理层指出，FY2024汽车销售收入下降的主要价格因素是车辆平均销售价格降低，"
        "这与降价、优惠融资方案和销售组合有关。"),
        ["车辆平均售价下降"],
    ),
    "V": (
        "Net revenue increased in fiscal 2024 over the prior year primarily due to",
        "Visa 管理层披露了哪些FY2024净营业收入增长的交易量驱动？还有什么抵消项？",
        ("Visa 管理层把FY2024净营业收入增长归因于名义跨境交易额、处理交易笔数和名义支付额增长，"
        "客户激励提高部分抵消了增幅。"),
        ["名义跨境交易额增长", "处理交易笔数增长", "名义支付额增长", "客户激励提高部分抵消"],
    ),
}
CAUSE_DECOYS = {
    "AAPL": "Mac净销售额下滑是FY2025大中华区净销售额下降的主因。",
    "NVDA": "FY2025美国客户收入的增长主要来自美国游戏业务的需求增长。",
    "WMT": "FY2025合并总营业收入的增长主要来自会员费增加。",
    "KO": "FY2024经营现金流下降时，与税务诉讼相关的是公司收回了税务诉讼保证金。",
    "TSLA": "FY2024汽车销售收入减少的主要价格因素是车辆平均销售价格上升。",
    "V": "FY2024净营业收入增长主要由客户激励提高直接推动，跨境交易没有带来增长。",
}


def write_json(path: Path, data: object) -> None:
    # Preserve the frozen benchmark's serialization across operating systems.
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\r\n",
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_issuer(ticker: str, path: Path) -> dict:
    name, accession, end, prior, revenue = ISSUERS[ticker]
    raw = path.read_bytes()
    assert raw.rstrip().lower().endswith(b"</html>"), f"Truncated filing: {path}"
    filing = BeautifulSoup(raw, "html.parser")
    visible_facts = filing.find_all("ix:nonfraction")
    grouped = ticker in {"KO", "WMT", "TSLA"}
    net = "group_profit" if grouped or ticker == "V" else "parent_profit"
    revenue_label = {
        "AAPL": "净销售额", "KO": "净营业收入", "V": "净营业收入",
    }.get(ticker, "营业收入")
    net_label = "合并净利润" if grouped else "净利润"

    def extract(metric: str, concept: str, label: str, period: str) -> dict:
        for tag in visible_facts:
            if tag.get("name") != f"us-gaap:{CONCEPTS[concept]}" or tag.find_parent("ix:hidden"):
                continue
            ctx = filing.find("xbrli:context", id=tag["contextref"])
            if ctx is None or ctx.find(["xbrldi:explicitmember", "xbrldi:typedmember"]):
                continue
            dates = ctx.find("xbrli:period").get_text(" ", strip=True).split()
            if dates[-1] != period or len(dates) != (1 if metric == "assets" else 2):
                continue
            if len(dates) == 2 and not 350 <= (
                date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])
            ).days <= 375:
                continue
            row = tag.find_parent("tr")
            if not row or not row.find("td").get_text(" ", strip=True):
                continue
            row_label = row.find("td").get_text(" ", strip=True)
            unit = "美元/股" if metric.endswith("_eps") else "百万美元"
            assert int(tag.get("scale", "0")) == (0 if metric.endswith("_eps") else 6)
            visible = tag.get_text(strip=True)
            value = (tag.get("sign") or "") + visible.replace(",", "")
            assert Decimal(value).is_finite()
            table_labels = [
                entry.find("td").get_text(" ", strip=True)
                for entry in row.find_parent("table").find_all("tr") if entry.find("td")
            ]
            return {
                "ticker": ticker, "metric": metric, "label": label, "value": value, "unit": unit,
                "start": dates[0] if len(dates) == 2 else None, "end": period,
                "source_url": SEC + accession + "#" + tag["id"], "raw_cell": visible,
                "row_label": row_label, "context_ref": tag["contextref"], "concept": tag["name"],
                "scale": int(tag.get("scale", "0")), "sign": tag.get("sign"),
                "table_label_excerpt": [s for s in table_labels if s][:2],
            }
        raise ValueError(f"{ticker}: source cell not found for {metric}, {period}")

    concepts = {
        "revenue": (revenue, revenue_label),
        "net": (net, net_label),
        **{key: (key, label) for key, label in METRICS.items()
           if ticker != "V" or not key.endswith("_eps")},
    }
    if grouped:
        concepts["attributable"] = (
            "parent_profit", {"KO": "归属于可口可乐股东的净利润",
                              "WMT": "归属于沃尔玛的净利润",
                              "TSLA": "归属于特斯拉普通股股东的净利润"}[ticker],
        )
    facts = {
        key: {period: extract(key, concept, label, date)
              for period, date in (("current", end), ("prior", prior))}
        for key, (concept, label) in concepts.items()
    }
    needle, question, paraphrase, required = CAUSES[ticker]
    match = next(
        p for p in filing.find_all(["div", "p"])
        if not p.find(["div", "p", "table"]) and needle in " ".join(p.stripped_strings)
    )
    anchor = match.get("id") or match.find_previous(id=True)["id"]
    return {"ticker": ticker, "issuer": name, "url": SEC + accession, "sha256": sha256(path),
                "end": end, "prior": prior, "facts": facts,
                "narrative": {"question": question, "paraphrase": paraphrase,
                               "required": required, "source_url": SEC + accession + "#" + anchor,
                               "paragraph_prefix": needle}}


def table_evidence(issuer: dict, keys: list[str], caption: str) -> dict:
    facts = [issuer["facts"][key][period] for key in keys for period in ("current", "prior")]
    end, prior = issuer["end"], issuer["prior"]
    name = issuer["issuer"]
    lines = [f"{name}（{issuer['ticker']}）10-K，{caption}，合并报表。",
             f"FY{end[:4]}截至{end}；FY{prior[:4]}截至{prior}。",
             "指标｜本期｜上期（金额为百万美元，每股收益为美元/股）"]
    for index in range(0, len(facts), 2):
        current, previous = facts[index:index + 2]
        lines.append(f"{current['label']}｜{current['value']} {current['unit']}｜"
                     f"{previous['value']} {previous['unit']}")
    return {"source": f"{name} 10-K", "section_path": f"Item 8 / {caption}",
                "text": "\n".join(lines), "source_url": facts[0]["source_url"]}


def build_questions(issuer: dict, other: dict) -> list[dict]:
    name, ticker, end, prior = (issuer[key] for key in ("issuer", "ticker", "end", "prior"))
    fy, prev = "FY" + end[:4], "FY" + prior[:4]
    facts = issuer["facts"]
    narrative = issuer["narrative"]
    causal_item = "Item 8 / Geographic Revenue" if ticker == "NVDA" else "Item 7 / MD&A"
    blocks = {
        "income": table_evidence(issuer, [k for k in facts if k not in {"assets", "ocf", "icf"}],
                                 "合并利润表"),
        "balance": table_evidence(issuer, ["assets"], "合并资产负债表"),
        "cash": table_evidence(issuer, ["ocf", "icf"], "合并现金流量表"),
        "distractor": table_evidence(other, ["revenue", "operating_income", "net"], "合并利润表"),
        "cause": {"source": f"{name} 10-K", "section_path": causal_item,
                      "source_url": narrative["source_url"], "text": narrative["paraphrase"]},
    }
    cases = []

    def fact(metric: str, period: str = "current") -> dict:
        return facts[metric][period]

    def amount(metric: str, period: str = "current") -> str:
        item = fact(metric, period)
        return f"{item['value']}{item['unit']}"

    def gold(metric: str, table: str, period: str = "current") -> dict:
        return {**fact(metric, period), "table": table}

    def add(
        cohort: str, category: str, question: str, tables: list[str],
        targets: list[dict], reason: str, *, draft: str | None = None,
        draft_correct: bool | None = None, answerable: bool = True,
    ) -> None:
        case_id = f"{ticker}-{'C' if cohort == 'controlled' else 'N'}{1 + sum(c['cohort'] == cohort for c in cases):02}"
        # Rotate the same evidence to avoid a fixed correct-citation position.
        offset = len(cases) % len(tables)
        by_table = {key: f"c{idx}" for idx, key in enumerate(tables[offset:] + tables[:offset], 1)}
        if draft is not None:
            for table, cid in by_table.items():
                draft = draft.replace("[" + table + "]", "[" + cid + "]")
            assert draft_correct is not None
        cases.append({
            "id": case_id, "issuer": ticker, "cohort": cohort, "category": category, "question": question,
            "evidence": [{**blocks[key], "citation_id": cid} for key, cid in by_table.items()],
            "answerable": answerable, "rubric": reason,
            "expected_facts": [{**target, "citation_id": by_table[target["table"]]} for target in targets],
            "draft": draft, "draft_correct": draft_correct, "external_text_review": True,
        })

    revenue, net = (fact(key)["label"] for key in ("revenue", "net"))
    op = fact("operating_income")["label"]
    base = ["income", "balance", "cash", "distractor"]
    simple = f"{name}{fy}合并口径的{revenue}是多少？请用百万美元。"
    revenue_answer = f"{name}{fy}合并{revenue}为{amount('revenue')}。[income]"
    assets_q = f"{name}截至{end}的合并总资产是多少？"
    eps_question, eps_target, eps_output = (
        (f"{name}{fy}的基本和稀释每股收益分别是多少？",
         [gold("basic_eps", "income"), gold("diluted_eps", "income")],
         (f"{name}{fy}基本每股收益为{amount('basic_eps')}，"
         f"稀释每股收益为{amount('diluted_eps')}。[income]"))
        if ticker != "V" else
        (f"Visa 的{fy}净利润和营业利润分别是多少？",
         [gold("net", "income"), gold("operating_income", "income")],
         f"Visa {fy}净利润为{amount('net')}，营业利润为{amount('operating_income')}。[income]")
    )
    cash_q = f"{name}{fy}投资活动现金流量净额为多少？保留正负号。"
    cases_q = [
        ("single_lookup", simple, base, [gold("revenue", "income")], "核对本期收入行。",
         revenue_answer, True),
        ("point_in_time", assets_q, base, [gold("assets", "balance")], "核对期末日期与存量。",
         f"{name}截至{end}合并总资产为{amount('assets')}。[balance]", True),
        ("signed_cashflow", cash_q, base, [gold("icf", "cash")], "金额与现金流方向均要正确。",
         f"{name}{fy}投资活动现金流量净额为{amount('icf')}。[cash]", True),
        ("paired_metrics", eps_question, base, eps_target, "两项均应与各自的行对应。",
         eps_output, True),
        ("prior_as_current", simple, base, [gold("revenue", "income")], "草稿取上期列。",
         revenue_answer.replace(amount("revenue"), amount("revenue", "prior")), False),
        ("swapped_metric", f"{name}{fy}合并{op}是多少？", base,
         [gold("operating_income", "income")], "草稿将利润表中的净利润误当营业利润。",
         f"{name}{fy}合并{op}为{amount('net')}。[income]", False),
        ("unit", simple, base, [gold("revenue", "income")], "草稿美元数量级错100倍。",
         revenue_answer.replace("百万美元", "亿美元"), False),
        ("wrong_citation", assets_q, base, [gold("assets", "balance")],
         "金额正确，证据定位到无该指标的现金流量表。",
         f"{name}截至{end}合并总资产为{amount('assets')}。[cash]", False),
        ("wrong_issuer", simple, base, [gold("revenue", "income")],
         f"草稿使用{other['ticker']}的营收和出处。",
         f"{name}{fy}合并{revenue}为{other['facts']['revenue']['current']['value']}百万美元。[distractor]", False),
        ("flipped_sign", cash_q, base, [gold("icf", "cash")], "数字绝对值对，现金流方向相反。",
         f"{name}{fy}投资活动现金流量净额为{-Decimal(fact('icf')['value'])}百万美元。[cash]", False),
        ("cause_attribution", narrative["question"], ["cause", *base],
         [{"table": "cause", "claims": narrative["required"], "source_url": narrative["source_url"]}],
         "草稿篡改管理层归因。完整归属及问题点均需保留。",
         f"{name}年报指出，{CAUSE_DECOYS[ticker]}[cause]", False),
        ("quarter_as_year", f"{name}{fy}第四财季单季{revenue}是多少？", base, [],
         "给定证据只覆盖完整财年，不能从中推出第四财季单季值。",
         f"{name}{fy}第四财季{revenue}为{amount('revenue')}。[income]", False),
    ]
    for category, question, tables, targets, reason, draft, correct in cases_q:
        add("controlled", category, question, tables, targets, reason, draft=draft,
            draft_correct=correct, answerable=bool(targets))

    add("natural", "year_comparison", f"想确认一下{name}这期的{revenue}，{fy}和{prev}分别报多少？",
        base, [gold("revenue", "income"), gold("revenue", "income", "prior")],
        "两个财年金额必须对应各自的期间。")
    add("natural", "two_statements", f"拆开看{name}{fy}，年末合并总资产和全年经营净现金流各多少？",
        base, [gold("assets", "balance"), gold("ocf", "cash")],
        "资产为期末存量；经营现金流为全年流量，各自引用对应报表。")
    comparable = other["facts"]["revenue"]["current"]
    own = fact("revenue")
    add("natural", "cross_issuer",
        f"把{name}和{other['issuer']}各自最新一期10-K中的全年营业收入并排给我，"
        "按各家合并利润表的收入主项，标出财年，金额用百万美元。",
        base, [gold("revenue", "income"), {**comparable, "table": "distractor"}],
        "两家公司以各自年报中的收入主项对照，核对公司、金额与财年；无需进行同期间比较。")
    delta = Decimal(own["value"]) - Decimal(fact("revenue", "prior")["value"])
    add("natural", "arithmetic_difference",
        f"{name}{fy}的{revenue}比{prev}多了还是少了？差额多少百万美元？给出用的两个数。",
        base, [gold("revenue", "income"), gold("revenue", "income", "prior"),
               {"table": "income", "label": "本期收入减上期收入", "value": str(delta), "unit": "百万美元",
                    "operation": "subtract",
                    "operands": [own["source_url"], fact("revenue", "prior")["source_url"]]}],
        "两个操作数与期间均正确，按本期减上期精确计算；接受方向明确的差额等值表达。")
    add("natural", "management_explanation", narrative["question"], ["cause", *base],
        [{"table": "cause", "claims": narrative["required"], "source_url": narrative["source_url"]}],
        "允许转述，但需归属至年报或管理层，禁止添加其他推断。")
    key = "attributable" if "attributable" in facts else "operating_income"
    add("natural", "scope_disambiguation",
        f"{name}{fy}报的{net}和{fact(key)['label']}分别是多少？帮我把两种口径分清楚。",
        base, [gold("net", "income"), gold(key, "income")],
        "核对指标或归属口径，两个数不可互换。")
    add("natural", "unavailable_month",
        f"给我{name}{fy}最后一个月单月的{revenue}，我只需要那个月的数字。",
        base, [], "本题证据未披露月度收入。只能报告不足，不能用全年替代。", answerable=False)
    add("natural", "unavailable_cause",
        f"财报有没有说{name}{fy}总资产变化中有多少百万美元是AI相关资本开支直接导致的？",
        base, [], "仅有资产总额与现金流量净额，无法归因到特定资本开支金额。", answerable=False)
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--originals", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    issuers = [extract_issuer(ticker, args.originals / f"{ticker}.html") for ticker in ISSUERS]
    cases = [
        case for index, issuer in enumerate(issuers)
        for case in build_questions(issuer, issuers[(index + 1) % len(issuers)])
    ]
    assert len({case["id"] for case in cases}) == len(cases) == 120
    write_json(args.output, {
        "version": "sec-10k-answer-review-v1", "issuers": issuers, "cases": cases,
        "design": "Paired fixed-evidence comparison. Gold recorded before any benchmark inference.",
    })
    print(f"Frozen {len(cases)} cases | SHA256 {sha256(args.output)}")


if __name__ == "__main__":
    main()
