"""Coordinate-preserving document parser interface."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.rag.documents.parsers import parse
from app.rag.documents.tables import Cell, Table


@dataclass
class ParsedDocument:
    tables: list[Table]
    passages: list[Cell]
    metadata_hints: dict = field(default_factory=dict)


class DocumentParser(Protocol):
    def parse(self, data: bytes, filename: str, options: dict) -> ParsedDocument: ...


class LocalDocumentParser:
    def parse(self, data: bytes, filename: str, options: dict) -> ParsedDocument:
        passages: list[Cell] = []
        tables = parse(
            Path(filename), data, external=options.get("external_vision") is True,
            native_only=options.get("native_only") is True, passages=passages,
        )
        return ParsedDocument(tables, passages)
