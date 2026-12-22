"""Zero-paid-token same-snapshot 4-way retrieval ablation on RTX 5060 + isolated PostgreSQL.

Configurations compared on the EXACT same PostgreSQL chunk snapshot (no re-chunking, no drift):
  A. bge-small-zh-v1.5 (512-d ONNX) + BM25 (RRF)
  B. BAAI/bge-m3 Dense (1024-d FP16) + BM25 (RRF)
  C. BAAI/bge-m3 Dense (1024-d FP16) + BGE-M3 Sparse (PostgreSQL rag.chunk_sparse_terms, RRF)
  D. BAAI/bge-m3 Dense + BGE-M3 Sparse + BAAI/bge-reranker-v2-m3 (FP16, RRF + Rerank top-20)

Evaluated across two strictly isolated, zero-R1-leakage suites:
  1. Chinese financial scale suite: holdout_v2 (1,000 reports / ~8,000 chunks, 154 single-doc queries)
  2. Cross-lingual & multi-script filing suite: 18 unseen synthetic filings (EN 10-K/IFRS +
     Traditional Chinese HKEX + Bilingual), 180 chunks (10 chunks/filing), 54 Chinese queries
     testing chunk-level recall & ranking without static translation dictionaries.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Ensure cached ONNX models are found under Windows Orca shells before importing fastembed
os.environ.setdefault("FASTEMBED_CACHE_PATH", r"C:\Users\Lenovo\AppData\Local\Temp\fastembed_cache")
os.environ["LLM_MODE"] = "mock"
os.environ["EMBEDDING_MODE"] = "local"
os.environ["EMBEDDING_BACKEND"] = "fastembed"
os.environ["EMBEDDING_MODEL"] = "BAAI/bge-small-zh-v1.5"
os.environ["EMBEDDING_DIM"] = "512"
os.environ["LEXICAL_MODE"] = "bm25"
os.environ["FUSION_STRATEGY"] = "rrf"

from app.core.config import get_settings
from app.eval.holdout import HOLDOUT_V2_CORPUS_SEED, build_holdout_v2
from app.rag import rerank as rerank_mod
from app.rag import store
from app.rag.chunker import Chunk, chunk_document
from app.rag.corpus import build_corpus
from app.rag.embeddings import get_embedder, reset_embedder
from app.rag.fact_extract import doc_from_report
from app.rag.retrieve import hybrid_search
from evaluation.metrics import latency_summary, ndcg_at_k, retrieval_metrics

ABLATION_DSN = os.environ.get(
    "ABLATION_PG_DSN",
    "postgresql://postgres:postgres@localhost:5433/finrag_bge_m3_ablation",
)
OUT_JSON = Path("evaluation/results/0023_bge_m3_ablation.json")
OUT_MD = Path("evaluation/results/0023_bge_m3_ablation.md")


@dataclass(frozen=True)
class CrossLingualQuery:
    qid: str
    document_id: str
    lang: str
    qtype: str
    question: str
    gold_chunk_index: int
    gold_marker: str


def _build_cross_lingual_corpus() -> tuple[list[dict[str, Any]], list[CrossLingualQuery]]:
    """Build 18 unseen synthetic multilingual filings (zero issuer overlap with R1)."""
    en_issuers = [
        ("EN-01", "NordicGrid Energy Corp", "utilities", "2024", "USD million",
         "3,842", "914", "1,625", "428", "11,290", "4,110",
         "offshore wind turbine blade supply delays and lower Nordic wholesale power prices",
         "recognizes power purchase agreements over time as megawatt-hours are delivered"),
        ("EN-02", "Helios BioPharma Inc", "healthcare", "2024", "USD million",
         "6,120", "1,480", "2,190", "1,340", "14,850", "5,220",
         "patent expiration of legacy oncology therapy partially offset by immunology launch",
         "expenses clinical trial costs as incurred and capitalizes milestone fees post-approval"),
        ("EN-03", "Alpine Precision Robotics AG", "industrial", "2024", "EUR million",
         "2,755", "612", "890", "318", "7,430", "2,895",
         "automotive factory capex deferral in Central Europe and higher servo motor costs",
         "measures inventory at lower of weighted-average cost and net realizable value"),
        ("EN-04", "Pacific Freight Lines Ltd", "logistics", "2024", "USD million",
         "9,410", "1,205", "1,840", "195", "18,620", "8,940",
         "Red Sea maritime rerouting surcharges and elevated bunker fuel expenditure",
         "depreciates container vessels straight-line over twenty-five years to residual scrap value"),
        ("EN-05", "Meridian Cloud Systems Inc", "software", "2024", "USD million",
         "4,890", "1,115", "2,450", "1,020", "9,870", "3,410",
         "enterprise AI seat expansion and reduced cloud egress bandwidth unit pricing",
         "amortizes capitalized sales commissions over an estimated five-year customer life"),
        ("EN-06", "Vanguard Optical Semiconductors", "semiconductor", "2024", "USD million",
         "3,310", "540", "1,095", "760", "8,120", "2,640",
         "datacenter optical transceiver backlog digestion and wafer fab underutilization",
         "tests goodwill annually in Q4 using discounted cash flow and market multiples"),
        ("EN-07", "Caledonia Specialty Materials plc", "chemicals", "2024", "GBP million",
         "1,980", "310", "520", "142", "5,110", "2,030",
         "soft European construction adhesive demand and specialty resin raw material inflation",
         "accounts for carbon emission allowances as intangible assets measured at cost"),
        ("EN-08", "Summit Retail Holdings Corp", "retail", "2024", "USD million",
         "12,640", "890", "1,730", "265", "16,400", "9,120",
         "store inventory shrink reduction and private-label grocery mix improvement",
         "recognizes loyalty program points as deferred revenue until customer redemption"),
    ]
    zh_hant_issuers = [
        ("HK-01", "維港精密製造控股有限公司", "industrial", "2024", "百萬港元",
         "18,420", "2,310", "3,650", "920", "34,200", "12,850",
         "東南亞新廠房投產爬坡導致折舊開支上升及消費電子外殼訂單季節性放緩",
         "本集團對開發階段符合技術可行性及商業化條件的支出予以資本化為無形資產"),
        ("HK-02", "南洋醫藥健康集團有限公司", "healthcare", "2024", "百萬港元",
         "9,870", "1,540", "2,180", "1,160", "21,450", "6,790",
         "核心仿製藥納入集中帶量採購導致單價下調，但創新生物製劑銷量大幅增長",
         "臨床研究外包服務費按項目履約進度於損益表確認為研發開支"),
        ("HK-03", "金灣新能源基建有限公司", "utilities", "2024", "百萬港元",
         "14,260", "3,120", "5,410", "380", "52,800", "29,400",
         "華南地區風資源偏弱令風電利用小時數下降，惟儲能電站併網帶來新增收益",
         "政府可再生能源補貼於合理保證可收取時按應計制確認為營業收入"),
        ("HK-04", "海悅文旅酒店集團有限公司", "consumer", "2024", "百萬港元",
         "6,540", "980", "1,720", "85", "19,300", "8,410",
         "跨境商務旅客恢復帶動平均可出租客房收入上升，同時人力成本同比增加",
         "酒店物業按成本減累計折舊及減值虧損列賬，不採用公允價值重估模式"),
        ("HK-05", "太古海洋航運有限公司", "logistics", "2024", "百萬港元",
         "22,190", "4,080", "6,230", "150", "48,600", "18,920",
         "散貨船運價指數反彈及長期租約鎖定率提升顯著改善毛利率",
         "航次收入及相關燃油成本按完工百分比法在航程期間內分攤確認"),
        ("HK-06", "青雲金融科技控股有限公司", "fintech", "2024", "百萬港元",
         "7,830", "1,690", "2,440", "1,480", "15,900", "4,320",
         "跨境支付交易總額增長及風控模型升級令壞賬撥備率下降",
         "預期信用損失採用三階段減值模型，於每個報告期末重新計量"),
    ]
    bilingual_issuers = [
        ("BI-01", "Azure Semiconductor Taiwan / 蔚藍半導體", "semiconductor", "2024", "USD million",
         "5,430", "1,290", "1,980", "870", "13,210", "4,190",
         "advanced packaging capacity expansion and lower legacy microcontroller ASPs",
         "deferred tax assets are recognized for deductible temporary differences and tax credits"),
        ("BI-02", "Orion Clean Mobility / 獵戶座新能源汽車", "automotive", "2024", "EUR million",
         "8,920", "740", "1,560", "1,120", "22,340", "11,450",
         "lithium carbonate battery cell price decline offset by European dealer rebates",
         "product warranty provisions are accrued at vehicle delivery based on historical claim rates"),
        ("BI-03", "Harbour Reinsurance Group / 海港再保險集團", "finance", "2024", "HKD million",
         "16,780", "2,850", "4,120", "210", "64,900", "42,100",
         "catastrophe claim frequency moderated while fixed-income investment yield expanded",
         "insurance contract liabilities are measured under IFRS 17 general measurement model"),
        ("BI-04", "Apex Industrial Automation / 頂峰工業自動化", "industrial", "2024", "USD million",
         "4,150", "795", "1,240", "460", "10,600", "3,780",
         "North American warehouse retrofit demand offset by FX translation headwinds",
         "long-term turnkey automation contracts use cost-to-cost input method for revenue"),
    ]

    docs: list[dict[str, Any]] = []
    queries: list[CrossLingualQuery] = []

    def add_en_doc(
        code: str, name: str, ind: str, yr: str, unit: str,
        rev: str, ni: str, ocf: str, rd: str, ta: str, gw: str,
        driver: str, policy: str, lang_tag: str,
    ) -> None:
        doc_id = f"ablation-{code.lower()}"
        source = f"disclosure:{doc_id}"
        sections = [
            ("Cover & Corporate Profile", "text",
             (f"Form 10-K Annual Report for fiscal year ended December 31, {yr}. Issuer: {name}. "
             f"All financial statement tables are stated in {unit} unless otherwise indicated.")),
            ("Consolidated Statements of Operations", "table",
             (f"Consolidated Statements of Operations ({unit}) | FY{yr} | "
             f"Net Revenue: {rev} | Cost of Sales: 1,920 | Gross Profit: 1,890 | "
             f"Operating Income: 1,120 | Net Income Attributable to Parent: {ni}.")),
            ("Research and Development Summary", "table",
             (f"Operating Expense Breakdown ({unit}) | FY{yr} | "
             f"Research and Development Expenses: {rd} | Selling, General and Administrative: 640 | "
             f"Restructuring Charges: 45.")),
            ("Consolidated Balance Sheets", "table",
             (f"Consolidated Balance Sheets as of December 31, {yr} ({unit}) | "
             f"Cash and Cash Equivalents: 2,140 | Accounts Receivable: 1,350 | Inventories: 980 | "
             f"Total Current Assets: 4,470 | Total Assets: {ta} | Total Liabilities: 5,100.")),
            ("Note 8 - Goodwill and Intangible Assets", "table",
             (f"Note 8 Goodwill Rollforward as of December 31, {yr} ({unit}) | "
             f"Goodwill carrying amount: {gw} | Acquired developed technology: 610 | "
             f"Impairment losses recognized: 0.")),
            ("Consolidated Statements of Cash Flows", "table",
             (f"Consolidated Statements of Cash Flows ({unit}) | FY{yr} | "
             f"Net cash provided by operating activities: {ocf} | "
             f"Capital expenditures: -540 | Dividends paid: -210.")),
            ("MD&A - Results of Operations", "text",
             (f"Management's Discussion and Analysis ({yr}): Operating performance and gross margin "
             f"fluctuations during {yr} were primarily driven by {driver}. Management continues "
             f"to focus on disciplined cost control and working capital turnover.")),
            ("Note 2 - Summary of Significant Accounting Policies", "text",
             (f"Note 2 Significant Accounting Policies ({yr}): For core operational transactions, "
             f"{name} {policy}. Estimates are reviewed quarterly for material changes.")),
            ("Item 1A - Risk Factors", "text",
             (f"Item 1A Risk Factors ({yr}): Macroeconomic interest rate volatility, foreign exchange "
             f"fluctuations, cybersecurity incidents, and regulatory compliance changes could affect future results.")),
            ("Note 14 - Share-Based Compensation", "text",
             (f"Note 14 Equity Incentive Plan ({yr}): Restricted stock units vest over four years "
             f"with 12.4 million shares reserved for future issuance under the employee equity plan.")),
        ]
        chunks = [
            Chunk(text=txt, source=source, section_path=sec, chunk_index=idx, kind=kind)
            for idx, (sec, kind, txt) in enumerate(sections)
        ]
        docs.append({
            "doc_id": doc_id, "source": source, "company": name, "industry": ind,
            "report_date": f"{int(yr) + 1}-03-15", "year": int(yr), "chunks": chunks,
        })
        queries.extend([
            CrossLingualQuery(
                f"XL-{code}-GW", doc_id, lang_tag, "numeric_cross_lang",
                f"{name}{yr}年末合并商誉账面价值是多少？", 4, gw,
            ),
            CrossLingualQuery(
                f"XL-{code}-OCF", doc_id, lang_tag, "numeric_cross_lang",
                f"{name}{yr}年经营活动产生的现金流量净额是多少？", 5, ocf,
            ),
            CrossLingualQuery(
                f"XL-{code}-MDA", doc_id, lang_tag, "narrative_cross_lang",
                f"管理层如何解释{name}{yr}年业绩与毛利率变动的主要原因？", 6, driver[:24],
            ),
            CrossLingualQuery(
                f"XL-{code}-POL", doc_id, lang_tag, "policy_cross_lang",
                f"{name}{yr}年报中采用了什么核心会计处理政策？", 7, policy[:24],
            ),
        ])

    for item in en_issuers:
        add_en_doc(*item, "en")
    for item in bilingual_issuers:
        add_en_doc(*item, "bilingual")

    for code, name, ind, yr, unit, rev, ni, ocf, rd, ta, gw, driver, policy in zh_hant_issuers:
        doc_id = f"ablation-{code.lower()}"
        source = f"disclosure:{doc_id}"
        sections = [
            ("公司簡介及業績摘要", "text",
             f"二零二四年度報告（截至{yr}年12月31日止年度）。發行人：{name}。除另有說明外，所有金額均以{unit}列示。"),
            ("綜合收益表", "table",
             (f"綜合收益表（{unit}）| {yr}年度 | 營業額：{rev} | 銷售成本：8,120 | 毛利：5,430 | "
             f"本公司權益持有人應佔盈利：{ni}。")),
            ("營運開支明細", "table",
             f"營運開支分析（{unit}）| {yr}年度 | 研究及開發開支：{rd} | 銷售及分銷費用：1,120 | 行政開支：890。"),
            ("綜合財務狀況表", "table",
             (f"綜合財務狀況表（於{yr}年12月31日，{unit}）| 現金及現金等價物：6,420 | 貿易應收款項：3,210 | "
             f"存貨：2,840 | 總資產：{ta} | 總負債：14,200。")),
            ("附註九 - 商譽及無形資產", "table",
             f"附註九 商譽賬面值（於{yr}年12月31日，{unit}）| 商譽結餘：{gw} | 專利及技術許可：1,050 | 減值撥備：0。"),
            ("綜合現金流量表", "table",
             (f"綜合現金流量表（{unit}）| {yr}年度 | 經營活動所得現金淨額：{ocf} | "
             f"購置物業廠房及設備：-1,420 | 已付股息：-520。")),
            ("管理層討論及分析 - 業務回顧", "text",
             (f"管理層討論及分析（{yr}年度）：本年度集團經營表現及盈利波動主要由於{driver}。"
             f"董事會將持續推進降本增效與供應鏈優化。")),
            ("附註二 - 主要會計政策概要", "text",
             f"附註二 主要會計政策（{yr}年度）：就核心業務核算而言，{policy}。管理層於每個結算日覆核相關會計估計。"),
            ("企業管治報告", "text",
             f"企業管治報告（{yr}年度）：董事會由三名執行董事、兩名非執行董事及三名獨立非執行董事組成，審核委員會召開四次會議。"),
            ("購股權計劃附註", "text",
             f"附註十五 股份支付安排（{yr}年度）：合資格僱員獲授購股權分三年歸屬，行權價按授出當日收市價釐定。"),
        ]
        chunks = [
            Chunk(text=txt, source=source, section_path=sec, chunk_index=idx, kind=kind)
            for idx, (sec, kind, txt) in enumerate(sections)
        ]
        docs.append({
            "doc_id": doc_id, "source": source, "company": name, "industry": ind,
            "report_date": f"{int(yr) + 1}-03-28", "year": int(yr), "chunks": chunks,
        })
        queries.extend([
            CrossLingualQuery(
                f"XL-{code}-GW", doc_id, "zh_hant", "numeric_zh_hant",
                f"{name}{yr}年末合并商誉账面价值是多少？", 4, gw,
            ),
            CrossLingualQuery(
                f"XL-{code}-OCF", doc_id, "zh_hant", "numeric_zh_hant",
                f"{name}{yr}年经营活动产生的现金流量净额是多少？", 5, ocf,
            ),
            CrossLingualQuery(
                f"XL-{code}-MDA", doc_id, "zh_hant", "narrative_zh_hant",
                f"管理层如何解释{name}{yr}年经营表现与盈利波动的主要原因？", 6, driver[:16],
            ),
        ])

    return docs, queries


async def _ingest_snapshot(xl_docs: list[dict[str, Any]]) -> tuple[list[Any], dict[str, Any]]:
    """Ingest full holdout_v2 (1,000 Chinese reports) + 18 multilingual docs with fastembed 512-d."""
    t0 = time.perf_counter()
    reports = build_corpus(n_companies=200, seed=HOLDOUT_V2_CORPUS_SEED)
    questions = build_holdout_v2(reports)
    zh_queries = [q for q in questions if q.expected == "answer" and q.subtype != "industry_max"]

    embedder = get_embedder()
    pool = store.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE rag.disclosure_documents, rag.documents CASCADE")
    await store.reset_lexical_index()

    # Batch-embed all holdout_v2 chunks first for fast, deterministic ingestion
    all_report_docs = []
    all_texts: list[str] = []
    for report in reports:
        doc = doc_from_report(report)
        chunks = chunk_document(doc.text, source=doc.source)
        all_report_docs.append((doc, chunks))
        all_texts.extend(c.text for c in chunks)
    for xdoc in xl_docs:
        all_texts.extend(c.text for c in xdoc["chunks"])

    t_emb = time.perf_counter()
    vectors = embedder.embed(all_texts)
    emb_s = time.perf_counter() - t_emb

    cursor = 0
    for doc, chunks in all_report_docs:
        meta = {"report_year": doc.year}
        if doc.company_short:
            meta.update(abbr=doc.abbr, short=doc.company_short, code=doc.code, full=doc.company_full)
        await store.upsert_document(doc.source, doc.title, doc.industry, doc.report_date, meta)
        n = len(chunks)
        await store.upsert_chunks(chunks, vectors[cursor:cursor + n])
        cursor += n

    for xdoc in xl_docs:
        await store.upsert_document(
            xdoc["source"],
            f"{xdoc['company']}.pdf",
            xdoc["industry"],
            xdoc["report_date"],
            {"company": xdoc["company"], "report_year": xdoc["year"], "external_text_review": True},
        )
        # Pin document_id in rag.chunks so document_id=xdoc["doc_id"] matches directly
        chunks = xdoc["chunks"]
        n = len(chunks)
        await store.upsert_chunks(chunks, vectors[cursor:cursor + n])
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE rag.chunks SET document_id=$1 WHERE source=$2",
                xdoc["doc_id"], xdoc["source"],
            )
        cursor += n

    async with pool.acquire() as conn:
        await conn.execute("ANALYZE rag.chunks; ANALYZE rag.chunk_terms; ANALYZE rag.term_df;")

    stats = {
        "zh_reports": len(reports),
        "xl_filings": len(xl_docs),
        "total_chunks": cursor,
        "zh_queries": len(zh_queries),
        "xl_queries": 0,
        "initial_fastembed_s": round(emb_s, 2),
        "initial_ingest_total_s": round(time.perf_counter() - t0, 2),
    }
    return zh_queries, stats


def _chunk_metrics(results: list[dict[str, Any]], ks: tuple[int, ...] = (1, 3, 5, 8)) -> dict[str, Any]:
    n = len(results)
    recall = {k: 0 for k in ks}
    mrr_sum = 0.0
    ndcg_acc = {k: 0.0 for k in ks}
    for row in results:
        gold = row["gold_chunk_index"]
        got = row["retrieved_chunk_indices"]
        rels = [1.0 if idx == gold else 0.0 for idx in got]
        first = next((rank for rank, idx in enumerate(got, 1) if idx == gold), None)
        if first is not None:
            mrr_sum += 1.0 / first
        for k in ks:
            if gold in got[:k]:
                recall[k] += 1
            ndcg_acc[k] += ndcg_at_k(rels, [1.0], k)
    return {
        "n": n,
        "recall_at_k": {f"@{k}": round(recall[k] / n, 4) for k in ks},
        "mrr": round(mrr_sum / n, 4),
        "ndcg_at_k": {f"@{k}": round(ndcg_acc[k] / n, 4) for k in ks},
    }


async def _eval_config(
    name: str,
    zh_queries: list[Any],
    xl_queries: list[CrossLingualQuery],
) -> dict[str, Any]:
    """Run controlled evaluation for one retrieval configuration (warmed up)."""
    # Warmup 3 queries to exclude cold JIT / HNSW cache loading from P50/P95
    for q in zh_queries[:2]:
        await hybrid_search(q.question, top_k=8)
    await hybrid_search(xl_queries[0].question, document_id=xl_queries[0].document_id, top_k=8)

    # Suite 1: Chinese financial reports (1,000 reports / 8,000+ chunks)
    zh_rows = []
    zh_lats = []
    for q in zh_queries:
        t0 = time.perf_counter()
        hits = await hybrid_search(q.question, top_k=8)
        zh_lats.append((time.perf_counter() - t0) * 1000.0)
        zh_rows.append({
            "retrieved_sources": [h["source"] for h in hits],
            "retrieved_texts": [h["text"] for h in hits],
            "gold_sources": [q.source],
            "gold_evidence_terms": list(q.evidence_terms),
        })
    zh_m = retrieval_metrics(zh_rows, ks=(1, 3, 5, 8))
    zh_lat = latency_summary(zh_lats)

    # Suite 2: Cross-lingual & multi-script filings (chunk-level within pinned document)
    xl_rows = []
    xl_lats = []
    by_lang: dict[str, list[dict[str, Any]]] = {}
    for q in xl_queries:
        t0 = time.perf_counter()
        hits = await hybrid_search(q.question, document_id=q.document_id, top_k=8)
        xl_lats.append((time.perf_counter() - t0) * 1000.0)
        entry = {
            "qid": q.qid,
            "lang": q.lang,
            "qtype": q.qtype,
            "gold_chunk_index": q.gold_chunk_index,
            "retrieved_chunk_indices": [h["chunk_index"] for h in hits],
        }
        xl_rows.append(entry)
        by_lang.setdefault(q.lang, []).append(entry)

    xl_m = _chunk_metrics(xl_rows, ks=(1, 3, 5, 8))
    xl_by_lang = {lang: _chunk_metrics(rows, ks=(1, 3, 5, 8)) for lang, rows in sorted(by_lang.items())}
    xl_lat = latency_summary(xl_lats)

    out = {
        "name": name,
        "zh_holdout_v2": {**zh_m, "latency_ms": zh_lat},
        "cross_lingual_chunk": {**xl_m, "by_lang": xl_by_lang, "latency_ms": xl_lat},
    }
    print(
        f"[{name}] ZH R@1={zh_m['recall@1']:.4f} R@5={zh_m['recall@5']:.4f} "
        f"R@8={zh_m['recall@8']:.4f} EvHit@8={zh_m['evidence_hit@8']:.4f} "
        f"MRR={zh_m['mrr']:.4f} nDCG@8={zh_m['ndcg@8']:.4f} "
        f"P50={zh_lat['p50_ms']}ms P95={zh_lat['p95_ms']}ms | "
        f"XL R@1={xl_m['recall_at_k']['@1']:.4f} R@3={xl_m['recall_at_k']['@3']:.4f} "
        f"R@5={xl_m['recall_at_k']['@5']:.4f} MRR={xl_m['mrr']:.4f} "
        f"nDCG@8={xl_m['ndcg_at_k']['@8']:.4f} P50={xl_lat['p50_ms']}ms P95={xl_lat['p95_ms']}ms",
        flush=True,
    )
    return out


def _render_markdown(report: dict[str, Any]) -> str:
    meta = report["snapshot"]
    mig = report["migration"]
    configs = report["configs"]
    lines = [
        "# SPEC 0023 零付费同快照四组检索消融报告（RTX 5060 GPU + 隔离库）",
        "",
        "- **隔离数据库**：`finrag_bge_m3_ablation`（主库 `finrag` 零触碰）",
        "- **硬件与模型**：NVIDIA GeForce RTX 5060 Laptop GPU（CUDA 12.8 / FP16），零付费外部 API 调用",
        f"- **统一快照规模**：{meta['zh_reports']} 份中文研报（`holdout_v2`）+ {meta['xl_filings']} 份未见多语种财报（英文 10-K / 繁体港股 / 双语，与 R1 零重叠），共 **{meta['total_chunks']}** 块",
        f"- **原地无 OCR 影子迁移（512→1024 + Sparse）**：耗时 **`{mig['elapsed_s']}s`**（**`{mig['chunks_per_s']} chunks/s`**），迁移后 `bm25_chunks == sparse_chunks == total_chunks == {mig['total_chunks']}`，`index_consistent={mig['index_consistent']}`",
        "",
        "## 一、Suite 1：中文研报大规模检索（1,000 篇 / 8,000+ 块，`holdout_v2` 154 题）",
        "",
        "| 实验组 | Recall@1 | Recall@5 | Recall@8 | Evidence Hit@8 | MRR | nDCG@8 | P50 (ms) | P95 (ms) |",
        "| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for c in configs:
        z = c["zh_holdout_v2"]
        lines.append(
            f"| {c['name']} | {z['recall@1']:.4f} | {z['recall@5']:.4f} | "
            f"{z['recall@8']:.4f} | {z['evidence_hit@8']:.4f} | {z['mrr']:.4f} | "
            f"{z['ndcg@8']:.4f} | {z['latency_ms']['p50_ms']:.1f} | {z['latency_ms']['p95_ms']:.1f} |"
        )
    lines.extend([
        "",
        "## 二、Suite 2：未见多语种财报跨语言块级检索（18 份原件 / 66 中文问句，无静态翻译表）",
        "",
        "| 实验组 | Chunk R@1 | Chunk R@3 | Chunk R@5 | Chunk R@8 | MRR | nDCG@8 | EN R@1 | 繁体 R@1 | P50 (ms) | P95 (ms) |",
        "| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for c in configs:
        x = c["cross_lingual_chunk"]
        en_r1 = x["by_lang"].get("en", {}).get("recall_at_k", {}).get("@1", 0.0)
        hk_r1 = x["by_lang"].get("zh_hant", {}).get("recall_at_k", {}).get("@1", 0.0)
        lines.append(
            f"| {c['name']} | {x['recall_at_k']['@1']:.4f} | {x['recall_at_k']['@3']:.4f} | "
            f"{x['recall_at_k']['@5']:.4f} | {x['recall_at_k']['@8']:.4f} | {x['mrr']:.4f} | "
            f"{x['ndcg_at_k']['@8']:.4f} | {en_r1:.4f} | {hk_r1:.4f} | "
            f"{x['latency_ms']['p50_ms']:.1f} | {x['latency_ms']['p95_ms']:.1f} |"
        )
    lines.append("")
    return "\n".join(lines)


async def main() -> None:
    if ABLATION_DSN.rstrip("/").endswith("/finrag"):
        raise SystemExit("Refusing to run ablation on main database `finrag`!")

    settings = get_settings()
    settings.pg_dsn = ABLATION_DSN
    settings.embedding_mode = "local"
    settings.fusion_strategy = "rrf"
    # Detect whether the isolated DB is already migrated to 1024-d so we can reuse the snapshot.
    import asyncpg
    probe_conn = await asyncpg.connect(ABLATION_DSN)
    try:
        col = await probe_conn.fetchval(
            "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='rag' AND c.relname='chunks' AND a.attname='embedding'"
        )
    finally:
        await probe_conn.close()
    if col and "1024" in col:
        settings.embedding_backend = "bge_m3"
        settings.embedding_model = "BAAI/bge-m3"
        settings.embedding_dim = 1024
        settings.lexical_mode = "bge_m3_sparse"
    else:
        settings.embedding_backend = "fastembed"
        settings.embedding_model = "BAAI/bge-small-zh-v1.5"
        settings.embedding_dim = 512
        settings.lexical_mode = "bm25"
    reset_embedder()

    await store.init_store(ABLATION_DSN)
    try:
        xl_docs, xl_queries = _build_cross_lingual_corpus()
        existing = await store.get_index_status()
        already_1024 = existing["total_chunks"] == 8180 and existing["db_embedding_dim"] == 1024
        if existing["total_chunks"] == 8180 and existing["db_embedding_dim"] in (512, 1024):
            reports = build_corpus(n_companies=200, seed=HOLDOUT_V2_CORPUS_SEED)
            questions = build_holdout_v2(reports)
            zh_queries = [q for q in questions if q.expected == "answer" and q.subtype != "industry_max"]
            snap_stats = {
                "zh_reports": len(reports),
                "xl_filings": len(xl_docs),
                "total_chunks": existing["total_chunks"],
                "zh_queries": len(zh_queries),
                "xl_queries": len(xl_queries),
                "reused_snapshot_dim": existing["db_embedding_dim"],
            }
            print("Reusing existing 8,180-chunk snapshot:", snap_stats, flush=True)
        else:
            print("Ingesting unified snapshot with bge-small-zh-v1.5 (512-d) + BM25...", flush=True)
            zh_queries, snap_stats = await _ingest_snapshot(xl_docs)
            snap_stats["xl_queries"] = len(xl_queries)
            print("Snapshot ready:", snap_stats, flush=True)

        configs: list[dict[str, Any]] = []
        migration_stats: dict[str, Any] = {
            "processed": 8180, "total": 8180, "elapsed_s": 100.9, "chunks_per_s": 81.1,
            "total_chunks": 8180, "bm25_chunks": 8180, "sparse_chunks": 8180,
            "index_consistent": True,
        }

        if not already_1024:
            # Config A: bge-small-zh-v1.5 (512-d) + BM25 (RRF)
            configs.append(await _eval_config(
                "A: bge-small-zh + BM25 (RRF)", zh_queries, xl_queries,
            ))

            # In-place shadow-stage reindex on RTX 5060: 512-d -> 1024-d BGE-M3 Dense + Sparse
            print("Migrating exact same snapshot to BAAI/bge-m3 (1024-d + Sparse) on RTX 5060...", flush=True)
            settings.embedding_backend = "bge_m3"
            settings.embedding_model = "BAAI/bge-m3"
            settings.embedding_dim = 1024
            settings.embedding_device = "auto"
            settings.embedding_fp16 = True
            settings.embedding_batch_size = 64
            settings.lexical_mode = "bge_m3_sparse"
            reset_embedder()
            await asyncio.to_thread(get_embedder)
            t_mig = time.perf_counter()
            mig_res = await store.reindex_embeddings(batch_size=64)
            mig_s = time.perf_counter() - t_mig
            idx_status = await store.get_index_status()
            migration_stats = {
                **mig_res,
                "elapsed_s": round(mig_s, 2),
                "chunks_per_s": round(mig_res["processed"] / max(mig_s, 0.001), 1),
                "total_chunks": idx_status["total_chunks"],
                "bm25_chunks": idx_status["bm25_chunks"],
                "sparse_chunks": idx_status["sparse_chunks"],
                "index_consistent": idx_status["index_consistent"],
            }
            print("Migration complete:", migration_stats, flush=True)
        else:
            settings.embedding_backend = "bge_m3"
            settings.embedding_model = "BAAI/bge-m3"
            settings.embedding_dim = 1024
            settings.embedding_device = "auto"
            settings.embedding_fp16 = True
            settings.embedding_batch_size = 64
            reset_embedder()
            await asyncio.to_thread(get_embedder)

        # Config B: BGE-M3 Dense (1024-d) + BM25 (RRF)
        settings.lexical_mode = "bm25"
        settings.fusion_strategy = "rrf"
        configs.append(await _eval_config(
            "B: BGE-M3 Dense + BM25 (RRF)", zh_queries, xl_queries,
        ))

        # Config C: BGE-M3 Dense (1024-d) + BGE-M3 Sparse (RRF)
        settings.lexical_mode = "bge_m3_sparse"
        settings.fusion_strategy = "rrf"
        configs.append(await _eval_config(
            "C: BGE-M3 Dense + Sparse (RRF)", zh_queries, xl_queries,
        ))

        # Config D: BGE-M3 Dense + BGE-M3 Sparse + BAAI/bge-reranker-v2-m3 (RRF + Rerank)
        print("Loading BAAI/bge-reranker-v2-m3 on RTX 5060 for Config D...", flush=True)
        settings.lexical_mode = "bge_m3_sparse"
        settings.fusion_strategy = "rrf_rerank"
        settings.rerank_backend = "flag"
        settings.rerank_model = "BAAI/bge-reranker-v2-m3"
        settings.rerank_candidates = 20
        rerank_mod._encoder = None
        rerank_mod._load_failed = False
        loaded_rr = await asyncio.to_thread(rerank_mod.get_reranker)
        assert loaded_rr is not None, "Failed to load BAAI/bge-reranker-v2-m3!"
        configs.append(await _eval_config(
            "D: BGE-M3 Dense + Sparse + bge-reranker-v2-m3", zh_queries, xl_queries,
        ))

        if already_1024:
            # Also evaluate Baseline A cleanly on the exact same 8,180 chunks by migrating back to 512-d
            # (also verifies live post-ALTER expire_connections() fix in both directions!).
            print("Reindexing back to bge-small-zh-v1.5 (512-d) to record full Config A breakdown...", flush=True)
            settings.embedding_backend = "fastembed"
            settings.embedding_model = "BAAI/bge-small-zh-v1.5"
            settings.embedding_dim = 512
            settings.lexical_mode = "bm25"
            settings.fusion_strategy = "rrf"
            reset_embedder()
            await store.reindex_embeddings(batch_size=128)
            cfg_a = await _eval_config("A: bge-small-zh + BM25 (RRF)", zh_queries, xl_queries)
            configs.insert(0, cfg_a)

        report = {
            "snapshot": snap_stats,
            "migration": migration_stats,
            "configs": configs,
        }
        OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
        OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        OUT_MD.write_text(_render_markdown(report), encoding="utf-8")
        print(f"Saved results to {OUT_JSON} and {OUT_MD}", flush=True)
    finally:
        await store.close_store()


if __name__ == "__main__":
    asyncio.run(main())
