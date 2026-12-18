"""Isolated zero-DB-mutation execution harness mirroring FinRAG's exact production logic.

Faithfully mirrors:
1. BM25 with production tokenization, alias mapping and query weights.
2. `app/rag/store.py` pgvector cosine similarity using real local cached `BAAI/bge-small-zh-v1.5`
   ONNX weights (`local_files_only=True`, zero network calls).
3. Currency-safe normalized ranks including all tied winners.
4. `app/rag/documents/catalog.py` `select_documents`, `select_values`, `select_passages`
   SQL semantics, allowing `app.rag.documents.query.answer_disclosure` to execute unaltered
   on real HTML/XLSX/DOCX documents in memory.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np

from app.core.config import get_settings
from app.rag import rerank
from app.rag.as_of import available_by, split_cutoff
from app.rag.chunker import Chunk, chunk_document
from app.rag.corpus import Report
from app.rag.documents import query as disclosure_query
from app.rag.documents.catalog import _validate_metadata
from app.rag.documents.protocol import LocalDocumentParser
from app.rag.documents.tables import extract_values
from app.rag.fact_extract import doc_from_report, extract_facts
from app.rag.retrieve import (
    balance,
    constrained_fusion,
    detect_anchor,
    fuse,
    mentioned,
    query_years,
    rrf_fuse,
)
from app.rag.sql_aggregate import aggregate_result, metric_names
from app.rag.store import _term_frequencies, company_aliases, lexical_weights
from app.rag.units import FACT_UNITS, normalize_fact

DEFAULT_LOCAL_FASTEMBED_CACHE = Path(r"C:\Users\Lenovo\AppData\Local\Temp\fastembed_cache")


def _l2_normalize(arr: np.ndarray) -> np.ndarray:
    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    norms = np.linalg.norm(arr.astype(np.float64), axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return (arr.astype(np.float64) / norms).astype(np.float32)


class OfflineLocalEmbedder:
    """Loads locally cached BAAI/bge-small-zh-v1.5 ONNX weights strictly offline."""

    def __init__(
        self,
        model_name: str = "BAAI/bge-small-zh-v1.5",
        cache_dir: Path = DEFAULT_LOCAL_FASTEMBED_CACHE,
    ) -> None:
        from fastembed import TextEmbedding

        self.model_name = model_name
        self.cache_dir = cache_dir
        self._model = TextEmbedding(
            model_name=model_name,
            cache_dir=str(cache_dir),
            local_files_only=True,
        )

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 512), dtype=np.float32)
        vecs = list(self._model.embed(texts))
        return _l2_normalize(np.asarray(vecs, dtype=np.float32))


@dataclass
class IndexedDoc:
    source: str
    title: str
    industry: str | None
    report_date: str | None
    meta: dict[str, Any]


class InMemoryFinRAGStore:
    """Exact in-memory mirror of `app/rag/store.py` for zero-DB ablation experiments."""

    def __init__(self, *, chunk_term_limit: int = 0, query_term_limit: int = 0) -> None:
        self.chunk_term_limit = chunk_term_limit
        self.query_term_limit = query_term_limit
        self.documents: dict[str, IndexedDoc] = {}
        self.chunks: list[dict[str, Any]] = []
        self.vectors: np.ndarray | None = None
        self.facts: list[dict[str, Any]] = []
        # Inverted index: term -> list[(chunk_idx_in_self_chunks, tf)]
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.term_df: dict[str, int] = defaultdict(int)
        self.avg_len: float = 0.0

    def ingest_reports(
        self,
        reports: list[Report],
        embedder: OfflineLocalEmbedder | None = None,
        *,
        precomputed_vectors: np.ndarray | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        all_chunks: list[Chunk] = []
        for report in reports:
            doc = doc_from_report(report)
            meta = {"report_year": doc.year}
            if doc.company_short:
                meta.update(abbr=doc.abbr, short=doc.company_short, code=doc.code, full=doc.company_full)
            self.documents[doc.source] = IndexedDoc(
                source=doc.source,
                title=doc.title,
                industry=doc.industry,
                report_date=doc.report_date,
                meta=meta,
            )
            doc_chunks = chunk_document(doc.text, source=doc.source)
            for fact in extract_facts(doc, doc_chunks):
                currency, value = normalize_fact(fact)
                self.facts.append({**fact, "source": doc.source, "industry": doc.industry,
                                   "company": doc.company_short, "filing_date": doc.report_date,
                                   "scope": "合并", "period_kind": "annual", "title": doc.title,
                                   "currency": currency, "canonical_value": value})
            all_chunks.extend(doc_chunks)

        for idx, c in enumerate(all_chunks):
            self.chunks.append(
                {
                    "id": idx,
                    "source": c.source,
                    "section_path": c.section_path,
                    "chunk_index": c.chunk_index,
                    "kind": c.kind,
                    "text": c.text,
                    "char_len": len(c.text),
                    "industry": self.documents[c.source].industry,
                    "company": self.documents[c.source].meta.get("short"),
                    "report_year": self.documents[c.source].meta["report_year"],
                    "filing_date": self.documents[c.source].report_date,
                    "document_id": c.source,
                }
            )
            merged: dict[str, int] = {}
            text_terms = _term_frequencies(c.text, limit=self.chunk_term_limit or None)
            for term, tf in text_terms:
                merged[term] = merged.get(term, 0) + tf
            for term, tf in _term_frequencies(c.source):
                merged[term] = merged.get(term, 0) + tf
            for term, tf in merged.items():
                self.postings[term].append((idx, tf))
                self.term_df[term] += 1

        self.avg_len = (
            sum(c["char_len"] for c in self.chunks) / len(self.chunks)
            if self.chunks
            else 0.0
        )

        if precomputed_vectors is not None:
            self.vectors = precomputed_vectors
        elif embedder is not None:
            self.vectors = embedder.embed([c["text"] for c in self.chunks])

        return {
            "reports": len(reports),
            "chunks": len(self.chunks),
            "facts": len(self.facts),
            "unique_terms": len(self.term_df),
            "avg_chunk_len": round(self.avg_len, 1),
            "ingest_s": round(time.perf_counter() - t0, 2),
        }

    def company_names(self) -> dict[str, str]:
        return company_aliases([vars(doc) for doc in self.documents.values()])

    def vector_search(
        self, query_vec: np.ndarray, top_k: int, industry: str | None = None,
        *, allowed: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        if self.vectors is None or len(self.chunks) == 0:
            return []
        sims = self.vectors @ query_vec.astype(np.float32)
        if industry is not None:
            mask = np.array([c["industry"] == industry for c in self.chunks], dtype=bool)
            sims = np.where(mask, sims, -np.inf)
        if allowed is not None:
            mask = np.zeros(len(self.chunks), dtype=bool)
            mask[list(allowed)] = True
            sims = np.where(mask, sims, -np.inf)
        n_valid = int(np.sum(np.isfinite(sims)))
        k = min(top_k, n_valid)
        if k <= 0:
            return []
        top_idx = np.argpartition(-sims, k - 1)[:k]
        top_idx = top_idx[np.argsort(-sims[top_idx])]
        return [
            {**self.chunks[int(i)], "score": float(sims[int(i)])}
            for i in top_idx
        ]

    def keyword_search(
        self, query: str, top_k: int, industry: str | None = None,
        *, allowed: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Exact mirror of `app/rag/store.py::keyword_search()` + `retrieve.keyword_weights()`."""
        weighted = lexical_weights(query, self.company_names(), limit=self.query_term_limit or None)
        term_list, term_weights = list(weighted), list(weighted.values())

        n_chunks = len(self.chunks)
        if n_chunks == 0 or self.avg_len <= 0:
            return []

        scores: dict[int, float] = defaultdict(float)
        for term, q_weight in zip(term_list, term_weights, strict=True):
            df = self.term_df.get(term, 0)
            if df <= 0:
                continue
            idf = math.log(1.0 + (n_chunks - df + 0.5) / (df + 0.5))
            for cid, tf in self.postings.get(term, ()):
                chunk = self.chunks[cid]
                if allowed is not None and cid not in allowed:
                    continue
                if industry is not None and chunk["industry"] != industry:
                    continue
                denom = tf + 1.2 * (0.25 + 0.75 * chunk["char_len"] / self.avg_len)
                scores[cid] += q_weight * idf * (tf * 2.2) / denom

        top = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
        return [{**self.chunks[cid], "score": float(sc)} for cid, sc in top]

    def search_strategy(
        self,
        question: str,
        query_vec: np.ndarray,
        strategy: str,
        *,
        top_k: int = 8,
        keyword_k: int = 4,
        industry: str | None = None,
        industries: list[str] | None = None,
        document_id: str | None = None,
        as_of_date: date | None = None,
        resolve_abbr_anchor: bool = False,
        encoder: Any | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        """Run a controlled retrieval strategy and return (rows, latency_ms)."""
        t0 = time.perf_counter()
        question, cutoff = split_cutoff(question, as_of_date.isoformat() if as_of_date else None)
        companies = self.company_names()
        anchor = detect_anchor(question, companies)
        if resolve_abbr_anchor and anchor:
            anchor = companies.get(anchor, anchor)

        constrained = industries is not None or bool(document_id or cutoff)
        if constrained and industry and not industries:
            industries = [industry]
        targets = mentioned(question, companies) if constrained else []
        if constrained:
            anchor = targets[0] if len(targets) == 1 else None
            n = get_settings().rerank_candidates if strategy == "hybrid_rrf_rerank" else 0

            async def recall(company: str | None, years: list[int]) -> tuple[list[dict], list[dict]]:
                allowed = {
                    c["id"] for c in self.chunks
                    if (not industries or c["industry"] in industries)
                    and (not company or c["company"] == company)
                    and (not years or c["report_year"] in years)
                    and (not document_id or c["document_id"] == document_id)
                    and (not cutoff or available_by(c, cutoff))
                }
                return (
                    self.vector_search(query_vec, max(top_k, n), allowed=allowed),
                    self.keyword_search(question, max(keyword_k, n), allowed=allowed),
                )

            mode = "rrf" if "rrf" in strategy else "minmax"
            ranked, _ = asyncio.run(constrained_fusion(
                recall, targets, query_years(question), top_k, mode, 0.6, 0.4,
            ))
            rows = ranked[:top_k]
        elif strategy == "bm25":
            rows = self.keyword_search(question, top_k=top_k, industry=industry)
        elif strategy == "vector":
            rows = self.vector_search(query_vec, top_k=top_k, industry=industry)
        elif strategy == "hybrid_minmax_no_anchor":
            v = self.vector_search(query_vec, top_k=top_k, industry=industry)
            k = self.keyword_search(question, top_k=keyword_k, industry=industry)
            rows = fuse(v, k, vector_weight=0.6, keyword_weight=0.4, anchor=None)[:top_k]
        elif strategy == "hybrid_minmax":
            v = self.vector_search(query_vec, top_k=top_k, industry=industry)
            k = self.keyword_search(question, top_k=keyword_k, industry=industry)
            rows = fuse(v, k, vector_weight=0.6, keyword_weight=0.4, anchor=anchor)[:top_k]
        elif strategy == "hybrid_rrf_no_anchor":
            v = self.vector_search(query_vec, top_k=top_k, industry=industry)
            k = self.keyword_search(question, top_k=keyword_k, industry=industry)
            rows = rrf_fuse(v, k, vector_weight=0.6, keyword_weight=0.4, anchor=None)[:top_k]
        elif strategy in {"hybrid_rrf", "hybrid_rrf_rerank"}:
            use_rerank = strategy == "hybrid_rrf_rerank"
            n = get_settings().rerank_candidates if use_rerank else 0
            v = self.vector_search(query_vec, top_k=max(top_k, n), industry=industry)
            k = self.keyword_search(question, top_k=max(keyword_k, n), industry=industry)
            ranked = rrf_fuse(v, k, vector_weight=0.6, keyword_weight=0.4, anchor=anchor)
            rows = ranked[:top_k]
        else:
            raise ValueError(f"Unknown strategy: {strategy}")

        if strategy == "hybrid_rrf_rerank":
            if encoder is None:
                raise ValueError("Offline reranking requires a loaded local encoder")
            with patch.object(rerank, "_encoder", encoder):
                scored = rerank.rerank(question, ranked)
            if n <= 0 or len(scored) != len(ranked) or any(
                not np.isfinite(r.get("rerank_score", np.nan)) for r in scored[:n]
            ):
                raise RuntimeError("Cannot count missing cross-encoder scores as reranking")
            rows = balance(scored, targets, top_k)[:top_k]
            if rows:
                rows[0]["candidates_scored"] = min(len(scored), n)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        for i, r in enumerate(rows, start=1):
            r["citation_id"] = f"c{i}"
            r["anchor"] = anchor
            r["anchor_hit"] = r.get("company") in targets if constrained else bool(anchor and anchor in r["source"])
        return rows, elapsed_ms

    def aggregate_facts(
        self, metric: str, year: int, industry: str | None = None, direction: str = "max",
        *, as_of_date: date | None = None, top_n: int = 1, scope: str = "合并",
        period_kind: str = "annual", currency: str | None = None, companies: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Mirror SQL cohort, version resolution, ranks and coverage with Decimal."""
        members = {
            d.meta.get("short", d.title) for d in self.documents.values()
            if (industry is None or d.industry == industry)
            and (not as_of_date or (d.report_date and d.report_date <= as_of_date.isoformat()))
        }
        groups: dict[str, list[dict]] = defaultdict(list)
        dimensions = set()
        for row in self.facts:
            source = row["source"]
            company = row.get("company") or (source.split("-")[2] if source.count("-") >= 2 else source)
            if (industry and row.get("industry") != industry or companies and company not in companies
                    or as_of_date and not available_by(row, as_of_date.isoformat())):
                continue
            members.add(company)
            if (row["metric"].lower() not in metric_names(metric) or row["year"] != year
                    or row.get("segment") is not None or row.get("uncertain") or row.get("is_forecast")
                    or row.get("scope", "合并") != scope or row.get("period_kind", "annual") != period_kind):
                continue
            spec = FACT_UNITS.get(row.get("unit"))
            if currency and (not spec or spec[0] != currency):
                continue
            if not spec or row.get("currency") not in (None, spec[0]):
                return None
            canonical = row.get("canonical_value")
            value = Decimal(str(canonical)) if canonical is not None else Decimal(str(row["value"])) * spec[1]
            if not value.is_finite():
                return None
            dimensions.add((spec[0], row.get("period_start"), row.get("period_end")))
            groups[company].append({**row, "company": company, "norm_val": value, "currency": spec[0]})
        if len(dimensions) > 1:
            return None
        effective = []
        for group in groups.values():
            originals = [r for r in group if not r.get("is_restated")]
            changes = [r for r in group if r.get("is_restated")]
            if len({r["norm_val"] for r in originals}) > 1:
                return None
            if changes:
                latest = max(str(r.get("filing_date") or "") for r in changes)
                if (any(str(r.get("filing_date") or "") > latest for r in originals)
                        or (len({r["norm_val"] for r in changes}) > 1
                            and any(not r.get("filing_date") for r in changes))):
                    return None
                group = [r for r in changes if str(r.get("filing_date") or "") == latest]
                if len({r["norm_val"] for r in group}) != 1:
                    return None
            effective.append(max(group, key=lambda r: str(r.get("filing_date") or "")))
        ranks = sorted({r["norm_val"] for r in effective}, reverse=direction != "min")
        total = sum(r["norm_val"] for r in effective)
        for row in effective:
            row.update(rank_no=ranks.index(row["norm_val"]) + 1, avg_value=total / len(effective),
                       sum_value=total, count_value=len(effective))
        effective.sort(key=lambda r: (r["rank_no"], r["source"]))
        return aggregate_result(effective, list(companies or members), metric, year, industry,
                                direction, top_n, scope, currency)


# ---------------------------------------------------------------------------
# In-memory Disclosure Catalog Mirror (runs real `app/rag/documents/query.py`)
# ---------------------------------------------------------------------------


class InMemoryDisclosureCatalog:
    """In-memory mirror of `rag.disclosure_*` tables for running real `answer_disclosure`."""

    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.values: list[dict[str, Any]] = []
        self.passages: list[dict[str, Any]] = []

    def import_bytes(
        self, filename: str, data: bytes, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        doc_id = hashlib.sha256(data).hexdigest()
        _validate_metadata(metadata)
        parsed = LocalDocumentParser().parse(data, filename, {"external_vision": False})
        tables, passages = parsed.tables, parsed.passages
        if not metadata.get("document_type") and re.search(r"更正|修订|correction", filename, re.IGNORECASE):
            metadata = {**metadata, "document_type": "correction"}
        company = metadata.get("company", "")
        if not company:
            match = re.match(
                r"([^\W\d_]{2,40}?公司)"
                r"|([^\W\d_]{2,40}?)(?=20\d{2}|19\d{2}|年度报告|年报|财务报表)",
                Path(filename).stem,
            )
            company = next((v for v in match.groups() if v), "") if match else ""
        doc_record = {
            "id": doc_id,
            "filename": filename,
            "company": company,
            "metadata": dict(metadata),
        }
        self.documents.append(doc_record)
        extracted = extract_values(tables, metadata)
        for ordinal, val in enumerate(extracted, start=1):
            self.values.append(
                {**val, "document_id": doc_id, "document": doc_record, "ordinal": ordinal}
            )
        for ordinal, p in enumerate(passages, start=1):
            if p.text.strip() and not p.uncertain:
                self.passages.append(
                    {
                        "document_id": doc_id,
                        "ordinal": ordinal,
                        "text": p.text,
                        "location": p.location,
                    }
                )
        return {
            "id": doc_id,
            "filename": filename,
            "company": company,
            "tables": len(tables),
            "values": len(extracted),
            "passages": len(passages),
            "uncertain_values": sum(1 for v in extracted if v["uncertain"]),
            "missing_unit_values": sum(1 for v in extracted if not v["unit"]),
            "missing_scope_values": sum(1 for v in extracted if not v["scope"]),
        }

    def select_documents(
        self, question: str, document_id: str | None = None, *, as_of_date: date | None = None,
    ) -> list[dict[str, Any]]:
        question = question.casefold()
        available = [d for d in self.documents if not as_of_date or available_by(d, as_of_date.isoformat())]
        if document_id:
            selected = [d for d in available if d["id"] == document_id]
            out = []
            for sel in selected:
                conflict = any(
                    other["company"] != ""
                    and other["company"].casefold() != sel["company"].casefold()
                    and not (sel["company"] != "" and other["company"].casefold() in sel["company"].casefold())
                    and other["company"].casefold() in question
                    for other in self.documents
                )
                if not conflict:
                    out.append(sel)
            return out

        rows = []
        for d in sorted(available, key=lambda x: (x["filename"], x["id"])):
            aliases = d["metadata"].get("aliases", [])
            if (
                (d["company"] and d["company"].casefold() in question)
                or (d["filename"].casefold() in question)
                or any(a and a.casefold() in question for a in aliases)
            ):
                rows.append(d)
        explicit = [r for r in rows if r["filename"].casefold() in question]
        return explicit or rows

    async def select_values(
        self,
        documents: list[dict[str, Any]],
        years: list[int],
        *,
        anchor_year: int | None = None,
        metric: str | None = None,
    ) -> list[dict[str, Any]]:
        doc_ids = {d["id"] for d in documents}
        year_set = set(years)
        anchor_docs = (
            {v["document_id"] for v in self.values if v["year"] == anchor_year}
            if anchor_year is not None
            else None
        )
        out = []
        for v in self.values:
            if v["document_id"] not in doc_ids:
                continue
            if v["year"] not in year_set:
                continue
            if metric is not None and v["metric"].casefold() != metric.casefold():
                continue
            if anchor_docs is not None and v["document_id"] not in anchor_docs:
                continue
            out.append(dict(v))
        return out

    async def select_passages(
        self, document_ids: list[str], terms: list[str], cues: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        id_set = set(document_ids)
        out = []
        for p in self.passages:
            if p["document_id"] not in id_set:
                continue
            low = p["text"].lower()
            if any(t.lower() in low for t in terms) and any(c in low for c in cues):
                out.append(dict(p))
            if len(out) >= 80:
                break
        return out

    @contextmanager
    def patch_disclosure_query(self) -> Iterator[None]:
        """Temporarily bind `app.rag.documents.query` to this in-memory catalog."""
        orig_values = disclosure_query.select_values
        orig_passages = disclosure_query.select_passages
        disclosure_query.select_values = self.select_values  # type: ignore[assignment]
        disclosure_query.select_passages = self.select_passages  # type: ignore[assignment]
        try:
            yield
        finally:
            disclosure_query.select_values = orig_values
            disclosure_query.select_passages = orig_passages
