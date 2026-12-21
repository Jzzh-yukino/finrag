"""合成研报或目录文档入库 CLI。"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

from app.core.winloop import ensure_selector_loop


async def _main() -> None:
    from app.rag import store
    from app.rag.ingest import ingest_corpus

    parser = argparse.ArgumentParser(description="FinRAG 语料入库")
    parser.add_argument("--companies", type=int, default=200)
    parser.add_argument("--years", default="2021,2022,2023,2024,2025")
    parser.add_argument("--seed", type=int, default=20260929)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reindex-embeddings", action="store_true", help="从现有块重建检索索引")
    parser.add_argument("--sparse-only", action="store_true", help="只补建稀疏倒排")
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--document-id", help="限定重建的原件 ID")
    mode.add_argument("--directory", type=Path, help="本地财务披露文件目录")
    mode.add_argument("--corrections", type=Path, help="审核后更正的 JSON 文件")
    mode.add_argument("--history", help="查看指定原件 ID 的更正和重解析记录")
    mode.add_argument("--reparse-stored", help="本地重解析数据库中的旧文档，传原件 ID 或 all")
    parser.add_argument("--manifest", type=Path, help="按目录相对文件名配置文档元数据")
    parser.add_argument("--reparse", action="store_true", help="重新解析已导入的相同原件")
    args = parser.parse_args()
    years = tuple(int(y) for y in args.years.split(",") if y.strip())

    if (args.sparse_only or args.document_id) and not args.reindex_embeddings:
        parser.error("--sparse-only 和 --document-id 需配合 --reindex-embeddings")
    if args.batch_size <= 0:
        parser.error("--batch-size 必须为正数")
    await store.init_store(allow_dimension_mismatch=args.reindex_embeddings)
    try:
        if args.reindex_embeddings:
            print(json.dumps(await store.reindex_embeddings(
                batch_size=args.batch_size, sparse_only=args.sparse_only,
                document_id=args.document_id,
            )))
            return
        if args.directory or args.corrections or args.history or args.reparse_stored:
            from app.rag.documents.catalog import (
                apply_corrections,
                import_directory,
                reparse_stored,
                revision_history,
            )

            if args.directory:
                metadata = _read_json(args.manifest) if args.manifest else None
                result = await import_directory(args.directory, metadata, reparse=args.reparse)
            elif args.corrections:
                result = await apply_corrections(_read_json(args.corrections))
            elif args.reparse_stored:
                result = await reparse_stored(args.reparse_stored)
            else:
                result = await revision_history(args.history)
            print(json.dumps(result, ensure_ascii=True))
            return
        stats = await ingest_corpus(n_companies=args.companies, years=years, seed=args.seed)
        print(f"入库完成: {stats}")
    finally:
        await store.close_store()


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


if __name__ == "__main__":
    ensure_selector_loop()
    asyncio.run(_main())
    sys.exit(0)
