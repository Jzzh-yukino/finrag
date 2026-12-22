"""混合检索：向量召回 + 关键词召回 -> 并集 -> 融合重排。

设计决策（ADR-04 展开）：为什么重排用分数融合 + 来源去重而不是 cross-encoder：
- cross-encoder 要额外下载模型、每次查询多一次推理，万级块下收益不确定；
- 分数融合（min-max 归一后加权）完全透明可测——每个 chunk 的得分
  怎么来的一句话说清，出问题能定位；
- 来源去重（同文档最多留 2 块）防止"一篇研报霸榜"——混合检索的
  经典失效模式：某篇文档用词碰巧全中，前十名全是它的段落，
  其他研报的证据被挤出上下文。这个规则直接写进重排，不依赖调参。

留有余地：rerank 函数是独立纯函数，评测数据说话后要上 cross-encoder
只换这个函数，检索与生成的接口不动。
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import date

from app.core.config import get_settings
from app.core.logging import get_logger
from app.rag import store
from app.rag.as_of import split_cutoff
from app.rag.documents.tables import explanatory_table_text, normalize_fiscal_years

log = get_logger("retrieve")

# 实体锚定加权（D13）：问题里点到名的公司，其文档的块分数乘这个系数。
# 为什么需要：易混公司对（"华曜新能" vs "华曜新源"）共享前缀，trigram
# 二元组大面积重合——纯词面打分会把两家的块混在一起排名。完整实体名
# 是唯一可靠的判别依据，这是生产 RAG 的标准做法（entity-aware
# retrieval：先链接实体，再给该实体的文档加权），不是为评测开的门。
COMPANY_ANCHOR_BOOST = 2.0


def _min_max(scores: list[float]) -> list[float]:
    """min-max 归一化。全相等时退化为 1.0（避免除 0，也避免虚高）。"""
    if not scores:
        return []
    lo, hi = min(scores), max(scores)
    if hi - lo < 1e-9:
        return [1.0] * len(scores)
    return [(s - lo) / (hi - lo) for s in scores]


def detect_anchor(question: str, companies: list[str] | dict[str, str]) -> str | None:
    """从问题里识别被点到名的公司（最长匹配优先）。

    最长匹配优先：公司名互为前缀时（"华曜" 与 "华曜新能"），短名会
    把长名的问题错锚到短名文档上——取最长命中避免这种错位。
    问题不含任何已知公司名时返回 None（锚定不生效，回退纯语义排序）。
    """
    hits = [c for c in companies if c and c.lower() in question.lower()]
    if not hits:
        return None
    name = max(hits, key=len)
    return companies[name] if isinstance(companies, dict) else name


def rrf_fuse(
    vector_rows: list[dict],
    keyword_rows: list[dict],
    vector_weight: float = 0.6,
    keyword_weight: float = 0.4,
    k: int = 60,
    max_per_source: int = 2,
    anchor: str | None = None,
    lexical_route: str = "keyword",
) -> list[dict]:
    """Reciprocal Rank Fusion（FR-6）：按**名次**融合，不依赖两路分数量纲。

    为什么需要它：min-max 加权直接把两路分数归一后相加，而向量余弦与 BM25
    的量纲/分布完全不同（BM25 无上界、余弦集中在 0.3-0.7），一路的分差会被
    另一路吞掉。RRF 只看 rank：score = Σ weight/(k + rank)，k=60 是原论文
    默认值（抑制头部极端名次）。实体锚定与同文档限流仍复用同一套逻辑。
    """
    scores: dict[tuple[str, int], float] = {}
    merged: dict[tuple[str, int], dict] = {}
    routes = (
        ("vector", vector_rows, vector_weight),
        (lexical_route, keyword_rows, keyword_weight),
    )
    for route, rows, weight in routes:
        for rank, row in enumerate(rows, 1):
            key = (row["source"], row["chunk_index"])
            contribution = weight / (k + rank)
            scores[key] = scores.get(key, 0.0) + contribution
            if key in merged:
                merged[key]["via"].append(route)
            else:
                item = dict(row)
                item["via"] = [route]
                merged[key] = item

    for key, item in merged.items():
        item["score"] = scores[key]

    if anchor:
        for item in merged.values():
            if anchor in item["source"]:
                item["score"] *= COMPANY_ANCHOR_BOOST

    ranked = sorted(merged.values(), key=lambda r: r["score"], reverse=True)
    per_source: dict[str, int] = {}
    out: list[dict] = []
    for item in ranked:
        n = per_source.get(item["source"], 0)
        if n >= max_per_source:
            continue
        per_source[item["source"]] = n + 1
        out.append(item)
    return out


def fuse(
    vector_rows: list[dict],
    keyword_rows: list[dict],
    vector_weight: float = 0.6,
    keyword_weight: float = 0.4,
    max_per_source: int = 2,
    anchor: str | None = None,
    lexical_route: str = "keyword",
) -> list[dict]:
    """两路召回融合重排：min-max 归一后加权求和，实体锚定，同文档限流，降序输出。

    权重 0.6/0.4 的来历：向量路管"语义相关"，关键词路管"实体精确"，
    金融问答两者都重要；初始取偏语义的 6:4，评测后按数据调（ADR-04）。

    anchor（D13）：被点到名的公司 source，其块在融合后乘
    COMPANY_ANCHOR_BOOST——放在排序与限流之前，让"问 A 公司"时
    A 的块稳定压过同行业易混公司的块。
    """
    v_scores = _min_max([r["score"] for r in vector_rows])
    k_scores = _min_max([r["score"] for r in keyword_rows])

    merged: dict[tuple[str, int], dict] = {}
    routes = (
        ("vector", vector_rows, v_scores, vector_weight),
        (lexical_route, keyword_rows, k_scores, keyword_weight),
    )
    for route, rows, norm, weight in routes:
        for row, s in zip(rows, norm, strict=False):
            key = (row["source"], row["chunk_index"])
            if key in merged:
                merged[key]["score"] += weight * s
                merged[key]["via"].append(route)
            else:
                item = dict(row)
                item["score"] = weight * s
                item["via"] = [route]
                merged[key] = item

    if anchor:
        # source 形如 "{industry}-{idx:03d}-{company}"，anchor 是公司名——
        # 用包含判断（公司名全局唯一且互不为子串，由语料不变量测试看守，
        # 不存在"A 的公司名是 B 的公司名子串"导致误锚的情况）
        for item in merged.values():
            if anchor in item["source"]:
                item["score"] *= COMPANY_ANCHOR_BOOST

    ranked = sorted(merged.values(), key=lambda r: r["score"], reverse=True)

    # 来源去重：同一文档最多 max_per_source 块，防单篇霸榜
    per_source: dict[str, int] = {}
    out: list[dict] = []
    for item in ranked:
        n = per_source.get(item["source"], 0)
        if n >= max_per_source:
            continue
        per_source[item["source"]] = n + 1
        out.append(item)
    return out


async def keyword_weights(question: str) -> dict[str, float]:
    """关键词路的领域权重（FR-4 起 IDF 由 SQL 里的 BM25 直接算）。

    为什么不在这里算 IDF：df 已经入库预计算，BM25 在一条 SQL 里用 df 打分；
    这里只保留"指标词加权"这一层领域先验（与检索策略无关）。早期版在这里
    每次查询 `count(*)` + 全表 df，是关键词路最贵的两次 O(N) 扫描。
    """
    from app.rag.store import _extract_terms, boost_metric_terms

    terms = _extract_terms(question)
    return boost_metric_terms(question, dict.fromkeys(terms, 1.0))


def fusion_strategy() -> str:
    strategy = get_settings().fusion_strategy.lower()
    return strategy if strategy in ("rrf", "rrf_rerank") else "minmax"


def mentioned(question: str, names: Iterable[str] | dict[str, str]) -> list[str]:
    """Keep all non-overlapping mentions, preferring the longest at each position."""
    text = question.casefold()
    hits = []
    for alias in names:
        if not alias or alias.casefold() not in text:
            continue
        for match in re.finditer(re.escape(alias.casefold()), text):
            if alias.isdigit() and (
                text[max(0, match.start() - 1):match.start()].isdigit()
                or text[match.end():match.end() + 1].isdigit()
            ):
                continue
            hits.append((match.start(), match.end(), names[alias] if isinstance(names, dict) else alias))
    selected: list[tuple[int, int, str]] = []
    for start, end, name in sorted(hits, key=lambda h: h[0] - h[1]):
        if not any(start < b and a < end for a, b, _ in selected):
            selected.append((start, end, name))
    return list(dict.fromkeys(name for _, _, name in sorted(selected)))


def query_years(question: str) -> list[int]:
    question, _ = normalize_fiscal_years(question)
    return list(dict.fromkeys(map(int, re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", question))))


Recall = Callable[[str | None, list[int]], Awaitable[tuple[list[dict], list[dict]]]]


async def constrained_fusion(
    recall: Recall, companies: list[str], years: list[int], top_k: int, strategy: str,
    vw: float, kw: float, *, single_document: bool = False,
    lexical_route: str = "keyword",
) -> tuple[list[dict], str]:
    """Each issuer contributes its own candidates before global reranking."""
    quota = max(1, top_k // max(1, len(companies)))
    fuse_rows = rrf_fuse if strategy.startswith("rrf") else fuse
    per_source_cap = max(2, top_k) if single_document and len(companies) <= 1 else (
        max(2, quota) if len(companies) > 1 else 2
    )

    async def for_company(company: str | None) -> tuple[list[dict], bool]:
        vectors, lexical = await recall(company, years)
        count = len({(r["source"], r["chunk_index"]) for r in vectors + lexical})
        relaxed = bool(years and count < quota)
        if relaxed:
            more_v, more_k = await recall(company, [])

            def supplement(strict: list[dict], more: list[dict]) -> list[dict]:
                seen = {(r["source"], r["chunk_index"]) for r in strict}
                return strict + [r for r in more if (r["source"], r["chunk_index"]) not in seen]

            vectors = supplement(vectors, more_v)
            lexical = supplement(lexical, more_k)
        ranked = fuse_rows(
            vectors, lexical, vector_weight=vw, keyword_weight=kw, anchor=company if len(companies) == 1 else None,
            max_per_source=per_source_cap, lexical_route=lexical_route,
        )
        for r in ranked:
            if company and not r.get("company") and company in r["source"]:
                r["company"] = company
            if relaxed and r.get("report_year") in years:
                r["score"] += 0.15 if fuse_rows is fuse else 0.003
        return ranked, relaxed

    groups = await asyncio.gather(*(for_company(c) for c in companies or [None]))
    ranked = sorted((r for group, _ in groups for r in group), key=lambda r: -r["score"])
    level = "relaxed_year" if any(relaxed for _, relaxed in groups) else "none"
    return balance(ranked, companies, top_k), level


def balance(rows: list[dict], companies: list[str], top_k: int) -> list[dict]:
    """Reserve each available quota, then fill vacant slots by global score."""
    if len(companies) < 2:
        return rows
    quota = max(1, top_k // len(companies))
    buckets = {company: [] for company in companies}
    rest = []
    for row in rows:
        bucket = buckets.get(row.get("company"))
        if bucket is not None and len(bucket) < quota:
            bucket.append(row)
        else:
            rest.append(row)
    return [bucket[i] for i in range(quota) for bucket in buckets.values() if i < len(bucket)] + rest


def prose_first(rows: list[dict], top_k: int, detail: dict) -> list[dict]:
    """Reserve prose slots even when there are too few passages to fill the window."""
    prose, tables = [], []
    for row in rows:
        if row.get("kind") not in {"table", "raw_table"}:
            prose.append(row)
        elif explanatory_table_text(row["text"]):
            tables.append(row)
    tables = tables[:top_k // 4]
    prose = prose[:top_k - len(tables)]
    detail.update(prose_quota_applied=True, prose_chunks=len(prose), table_chunks=len(tables))
    return prose + tables


def retrieval_details(rows: list[dict]) -> dict:
    """Count final, visible hits, including the legacy lexical counter."""
    settings = get_settings()
    route = "sparse" if settings.lexical_mode == "bge_m3_sparse" else "keyword"
    routes = [row.get("via", []) for row in rows]
    detail = {
        "embedding_backend": settings.embedding_backend,
        "embedding_model": settings.embedding_model,
        "lexical_mode": settings.lexical_mode,
        "raw_table_hits": sum(row.get("kind") == "raw_table" for row in rows),
        "vector_hits": sum("vector" in via for via in routes),
        "keyword_hits": sum(route in via for via in routes),
        "sparse_hits": sum("sparse" in via for via in routes),
        "both_hits": sum("vector" in via and route in via for via in routes),
    }
    if any("rerank_score" in row for row in rows):
        detail["rerank_model"] = settings.rerank_model
    return detail


async def hybrid_search(
    question: str, industry: str | None = None, top_k: int | None = None,
    *, as_of_date: date | None = None, document_id: str | None = None,
    industries: list[str] | None = None, detail: dict | None = None,
    target_company: str | None = None,
    english_terms: list[str] | None = None,
    prose_only: bool = False,
) -> list[dict]:
    from app.rag.ingest import encode_query, encode_query_async

    question, cutoff = split_cutoff(question, as_of_date.isoformat() if as_of_date else None)
    settings = get_settings()
    top_k = top_k or settings.retrieve_top_k
    names = await store.company_names()
    companies = [target_company] if target_company else mentioned(question, names)
    years = query_years(question)
    if industries is None:
        industries = mentioned(question, await store.industry_names())
    if industry and industry not in industries:
        industries.append(industry)
    qv, q_sparse = (await encode_query_async(question) if settings.embed_in_thread
                    else encode_query(question))
    sparse = settings.lexical_mode == "bge_m3_sparse"
    if sparse and q_sparse is None:
        raise ValueError("当前模型未返回稀疏查询权重")
    strategy = fusion_strategy()
    candidates = settings.rerank_candidates if strategy == "rrf_rerank" else 0
    weights = None if sparse else await keyword_weights(question)
    # A document filter already pins the issuer. Search the translations alone
    # so repeated company/year tokens cannot overwhelm the English BM25 hits.
    phrases = english_terms if document_id and not sparse else None
    translated: list[dict] = []

    async def recall(company: str | None, target: list[int]) -> tuple[list[dict], list[dict]]:
        filters = {
            "as_of_date": date.fromisoformat(cutoff) if cutoff else None,
            "document_id": document_id, "company": company, "years": target,
            "industries": industries,
        }
        if prose_only:
            filters["prose_only"] = True
        k = max(settings.retrieve_keyword_k, candidates, top_k if prose_only else 0)
        searches = [
            store.vector_search(qv, top_k=max(top_k, settings.retrieve_top_k, candidates), **filters),
            store.sparse_search(q_sparse, top_k=k, **filters) if sparse else
            store.keyword_search(question, top_k=k, weights=weights, **filters),
        ]
        if phrases:
            searches.append(store.keyword_search(" ".join(phrases), top_k=k, **filters))
        vector, keyword, *extra = await asyncio.gather(*searches)
        if extra:
            translated.extend(extra[0])
        return vector, keyword

    vw = 0.0 if settings.embedding_mode == "mock" else settings.vector_weight
    kw = 1.0 if settings.embedding_mode == "mock" else settings.keyword_weight
    ranked, level = await constrained_fusion(
        recall, companies, years, top_k, strategy, vw, kw, single_document=bool(document_id),
        lexical_route="sparse" if sparse else "keyword",
    )
    if strategy == "rrf_rerank":
        from app.rag.rerank import rerank

        ranked = await asyncio.to_thread(rerank, question, ranked)
        if ranked and "rerank_score" not in ranked[0]:
            strategy = "rrf"
        ranked = balance(ranked, companies, top_k)
    rows = ranked[:top_k]
    if phrases and translated:
        rows = _include_english_hits(rows, translated, phrases, years, top_k)
    for i, item in enumerate(rows, 1):
        item["citation_id"] = f"c{i}"
        item["anchor"] = companies[0] if len(companies) == 1 else None
        item["anchor_hit"] = item.get("company") in companies
        item["retrieval_strategy"] = strategy
    if detail is not None:
        detail.update(
            **retrieval_details(rows),
            filters_applied={"companies": companies, "industries": industries,
                             "years": years, "as_of_date": cutoff},
            fallback_level=level,
            per_entity_counts={c: sum(r.get("company") == c for r in rows) for c in companies},
        )
    return rows


def _include_english_hits(
    rows: list[dict], translated: list[dict], phrases: list[str], years: list[int], top_k: int,
) -> list[dict]:
    """Reserve up to a third of the context for distinct English phrase hits."""
    pattern = re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, phrases)) + r")(?![a-z0-9])",
                         re.IGNORECASE)
    matches = [row for row in translated if pattern.search(" ".join(row["text"].split()))]
    if not matches:
        return rows
    # Prefer rows citing the requested year over a bare heading or comparative.
    matches.sort(key=lambda r: not any(str(y) in r["text"] for y in years))
    chosen = {}
    for row in matches:
        key = row["source"], row["chunk_index"]
        chosen.setdefault(key, row)
        if len(chosen) >= max(1, top_k // 3):
            break
    # Preserve the order of existing hits, including any already ranked first.
    remaining = top_k - len(chosen)
    kept = []
    for row in rows:
        key = row["source"], row["chunk_index"]
        if key in chosen:
            chosen.pop(key)
        elif remaining:
            remaining -= 1
        else:
            continue
        kept.append(row)
    # Raw BM25 scores are not comparable to fused scores.
    floor = rows[-1]["score"] if rows else 0.0
    return kept + [{**r, "via": ["keyword"], "score": floor} for r in chosen.values()]
