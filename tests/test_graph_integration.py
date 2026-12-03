"""问答图端到端测试，使用本地 PostgreSQL 和 mock 模型。"""
import asyncio
import os

import pytest

# 在任何 app 导入之前固定 mock 模式：get_settings 有缓存，谁先调用谁定值；
# 不设这一行，测试会走 local 模式尝试下载 embedding 模型（CI 无网必败）
os.environ["EMBEDDING_MODE"] = "mock"
os.environ["LLM_MODE"] = "mock"

from app.core.winloop import ensure_selector_loop
from app.rag import store
from app.rag.corpus import build_corpus
from app.rag.graph import ask
from app.rag.ingest import ingest_report

ensure_selector_loop()

pytestmark = pytest.mark.skipif(
    os.environ.get("FINRAG_SKIP_DB") == "1",
    reason="FINRAG_SKIP_DB=1：跳过需要数据库的集成测试",
)


def _run(body):
    async def wrapper():
        await store.init_store()
        try:
            return await body()
        finally:
            await store.close_store()

    return asyncio.run(wrapper())


def test_rag_graph_是进程级单例():
    """FR-5：/ask 每请求 build_rag_graph() 是纯浪费；单例必须稳定复用。"""
    from app.rag.graph import get_rag_graph

    assert get_rag_graph() is get_rag_graph()


async def _reset_and_seed(n: int, seed: int):
    pool = store.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE rag.documents CASCADE")
    await store.reset_lexical_index()
    reports = build_corpus(n_reports=n, seed=seed)
    for r in reports:
        await ingest_report(r)
    return reports


def test_正常问答走通并带有效引用():
    """用 FactRegistry 出题：问题与标准答案同源，答案必须包含事实里的数字。"""
    async def body():
        reports = await _reset_and_seed(10, 42)
        fact = reports[0].facts[0]
        final = await ask(fact.question)
        assert final["status"] == "done", f"应通过校验: {final.get('verdicts')}"
        assert final["answer"], "应有答案"
        assert final["retrieved"], "应有检索结果"
        import re

        cited = set(re.findall(r"\[(c\d+)\]", final["answer"]))
        assert cited == {c["citation_id"] for c in final["retrieved"]}
        # 答案忠实度：标准答案里的数字应出现在生成答案中
        want = re.findall(r"\d+(?:\.\d+)?", fact.answer)
        got = final["answer"]
        assert any(w in got for w in want), f"答案应包含事实数字 {want}: {got[:80]}"

    _run(body)


def test_幻觉内容在审核后拒答并且只检索一次():
    async def body():
        await _reset_and_seed(10, 42)
        final = await ask("预测宁德润能未来三年营收")
        assert final["status"] == "insufficient", final
        assert "999.99" not in final["answer"]
        assert final["retry_count"] == 1
        nodes = [step["node"] for step in final["trace"]]
        assert nodes == ["understand_query", "retrieve", "generate", "review_answer"]

    _run(body)


def test_错年份问题被审核拒答():
    async def body():
        reports = await _reset_and_seed(10, 42)
        company = reports[0].title.split("2025")[0]
        final = await ask(f"{company}2019年的营业收入是多少？")
        assert final["status"] == "insufficient"
        assert final["refusal_reason"] == "answer_review_insufficient"

    _run(body)


def test_未来预测问题被审核拒答():
    """问 2026 年且不含"预测"触发词——真实用户的时间错问形态。"""
    async def body():
        reports = await _reset_and_seed(10, 42)
        company = reports[0].title.split("2025")[0]
        final = await ask(f"{company}2026年的营业收入预计是多少？")
        assert final["status"] == "insufficient"
        assert final["refusal_reason"] == "answer_review_insufficient"

    _run(body)


def test_语料外指标被审核拒答():
    """问市值——语料不覆盖该指标，正确行为是拒答而不是拿营业收入充当。"""
    async def body():
        reports = await _reset_and_seed(10, 42)
        company = reports[0].title.split("2025")[0]
        final = await ask(f"{company}2025年的总市值是多少？")
        assert final["status"] == "insufficient"
        assert final["refusal_reason"] == "answer_review_insufficient"

    _run(body)
