"""In-process document jobs. Reservations include queued work, before create_task runs."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Literal

Kind = Literal["import", "reparse", "reindex"]
Progress = Callable[[int, int], None]
Work = Callable[[Progress], Awaitable[dict]]

_jobs: dict[str, dict] = {}
_tasks: set[asyncio.Task] = set()
_reindex_lock = asyncio.Lock()
_active_reindex: str | None = None
_document_locks: dict[str, asyncio.Lock] = {}
_LIMIT = 50


class JobConflict(Exception):
    """Resource busy, or all retained jobs still active."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def active_reindex_job_id() -> str | None:
    return _active_reindex


def get_job(job_id: str) -> dict | None:
    return _jobs.get(job_id)


async def submit(kind: Kind, work: Work, document_id: str | None = None) -> dict:
    global _active_reindex
    lock = None
    if kind == "reindex":
        lock = _reindex_lock
    elif document_id:
        lock = _document_locks.get(document_id)
    if lock and lock.locked():
        raise JobConflict("该任务已在运行")
    if len(_jobs) >= _LIMIT:
        oldest = next((k for k, j in _jobs.items() if j["status"] in {"failed", "done"}), None)
        if oldest is None:
            raise JobConflict("任务队列已满")
        del _jobs[oldest]
    if kind != "reindex" and document_id:
        lock = _document_locks.setdefault(document_id, asyncio.Lock())
    if lock:
        await lock.acquire()
    job_id = uuid.uuid4().hex
    now = _now()
    job = _jobs[job_id] = {
        "job_id": job_id,
        "kind": kind,
        "status": "queued",
        "document_id": document_id,
        "progress": {"processed": 0, "total": 0 if kind == "reindex" else 1},
        "result": None,
        "error": None,
        "created_at": now,
        "updated_at": now,
    }
    if kind == "reindex":
        _active_reindex = job_id

    def progress(processed: int, total: int) -> None:
        job.update(progress={"processed": processed, "total": total}, updated_at=_now())

    async def run() -> None:
        global _active_reindex
        job.update(status="running", updated_at=_now())
        try:
            result = await work(progress)
            if kind != "reindex":
                progress(1, 1)
                job["document_id"] = result.get("id", document_id)
            job.update(status="done", result=result)
        except asyncio.CancelledError:
            job.update(status="failed", error="任务已中断。")
            raise
        except Exception:  # noqa: BLE001 - never expose backend exceptions to job clients
            # Exception messages may contain DSNs, SQL or private document text.
            job.update(status="failed", error="任务执行失败，请检查文档格式与索引配置。")
        finally:
            job["updated_at"] = _now()
            if lock:
                lock.release()
            if kind == "reindex":
                _active_reindex = None
            elif document_id:
                _document_locks.pop(document_id, None)

    task = asyncio.create_task(run())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    accepted = {"job_id": job_id, "kind": kind, "status": "queued"}
    if kind == "reparse":
        accepted["document_id"] = document_id
    return accepted


async def drain() -> None:
    if _tasks:
        await asyncio.gather(*tuple(_tasks), return_exceptions=True)
