# FinRAG

[![CI](https://github.com/Jzzh-yukino/finrag/actions/workflows/ci.yml/badge.svg)](https://github.com/Jzzh-yukino/finrag/actions/workflows/ci.yml)

面向财报和研报的问答系统，可查财务表里的数字、做简单计算，并回到原文核对。

- **多格式入库与双时间治理**支持原生/扫描 PDF、A/港/美股 HTML、多工作表 Excel 与 Word，自动识别 6 类币种与 `100 million` 等单位图例；入库与统一检索/事实表事务同步，支持 Point-in-Time（`as_of_date`）历史时点与更正公告重述版本链，模糊单元格标为待核验。[导入与核验指南](docs/document-ingestion.md)
- **财务查数与规范聚合**按公司、期间、指标、口径和单位匹配数据并回溯原件坐标；支持 `MAX/MIN/Top-N/AVG/SUM/COUNT` 规范化 SQL 聚合、并列全量返回与覆盖率披露，禁止存量跨期求和与跨币种无汇率混算。
- **混合检索、DAG 规划与发布前审核**使用无静默截断 BM25、pgvector HNSW（`ef_search=200`）与 `bge-reranker-base` 混合重排；单意图直达零额外开销 Fast Path，复合多跳查询经白名单 `<=3` 步 Pydantic DAG Planner 并行扇出并汇入统一三路审核（含 `<=1` 次定向补检与声明级 `verdicts`），FastAPI 通过 SSE 向 Vue 页面发布实时进度、执行计划、证据链与脱敏拒答。[答案审核设计](docs/adr/0016-post-generation-answer-review.md)

## 本地运行

准备 Python 3.11+、Node.js 22 和 Docker。在已激活的 Python 虚拟环境中运行。首次启动前，将 `.env.example` 复制为 `.env`。默认配置可用 mock 模式演示问答。

```sh
docker compose up -d
python -m pip install -e ".[dev]"
python -m app.rag --companies 5 --years 2025
python -m app.main
```

另开终端启动前端。

```sh
cd frontend
npm ci
npm run dev
```

打开 `http://localhost:5174`。API 文档在 `http://localhost:8001/docs`。导入真实财报时，运行 `python -m app.rag --directory ./disclosures`，可用 `--manifest` 指定文件元数据。启用真实模型时，在 `.env` 设置 `LLM_MODE=real` 和 `LLM_API_KEY`。使用本地语义向量可设 `EMBEDDING_MODE=local`。

## 评测与开发

- [同快照消融总表](reports/ablation_summary.md)汇总留出集 v2 检索与问答、SEC 答案审核的效果和耗时，并附复跑命令。
- [真实模型审核评测](docs/eval/answer-review-sec-v2-results.md)使用 6 家公司的 SEC 年报和 120 条固定证据样本。回归中，6 道差额题的正确交付从 0/6 提升到 6/6。报告附题库、运行结果和逐题判分。
- [历史检索与问答评测](reports/holdout_v2.md)记录独立留出集上的检索、计算和拒答表现。
- [生产可靠性评审与 M1–M4 回归](docs/evaluation/PRODUCTION_READINESS.md)及[M4 历史报告](evaluation/results/m4_verification.md)。运行 `python -m evaluation.run_experiments` 可离线复跑 60 题路由、8,000 块检索消融、SEC/对抗审核、29 项金融故障注入与 14 项跨发行人合成回归。独立真实财报盲测尚未验收，详见 [SPEC 0020](docs/specs/0020-review-remediation.md)。
- 运行 `python -m pytest tests/ -q` 执行后端测试，数据库集成测试请使用独立的 PostgreSQL 和 Redis。在 `frontend/` 运行 `npm test` 和 `npm run build`。[贡献指南](AGENTS.md)
