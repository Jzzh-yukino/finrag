"""Evidence identity and per-document permission at model boundaries."""
from __future__ import annotations

from app.core.config import get_settings


def chunk_identity(chunk: dict) -> tuple:
    source = chunk.get("document_id") or chunk.get("source")
    for key in ("chunk_index", "fact_id", "chunk_id"):
        if chunk.get(key) is not None:
            return source, key, chunk[key]
    return source, "text", chunk["text"].strip()


def model_allowed(chunk: dict) -> bool:
    disclosure = chunk.get("document_id") or str(chunk.get("source", "")).startswith("disclosure:")
    return (not disclosure or get_settings().llm_mode != "real"
            or chunk.get("external_text_review") is True)
