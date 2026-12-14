# FinRAG

[![CI](https://github.com/Jzzh-yukino/finrag/actions/workflows/ci.yml/badge.svg)](https://github.com/Jzzh-yukino/finrag/actions/workflows/ci.yml)

面向财报和研报的问答系统，可查财务表里的数字、做简单计算，并回到原文核对。

- **多格式入库**支持扫描和原生 PDF、HTML、Word、Excel。默认本地解析，模糊的单元格标为待核验。[导入与核验指南](docs/document-ingestion.md)
- **财务查数**按公司、期间、指标、口径和单位匹配数据，给出原表位置。差额、同比等计算可追溯到操作数。
- **开放问答**使用 BM25 与 pgvector 混合检索。LangGraph 编排草稿生成和证据审核，FastAPI 通过 SSE 向 Vue 页面发布进度、答案和引用。[答案审核设计](docs/adr/0016-post-generation-answer-review.md)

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
- 运行 `python -m pytest tests/ -q` 执行后端测试，数据库集成测试请使用独立的 PostgreSQL 和 Redis。在 `frontend/` 运行 `npm test` 和 `npm run build`。[贡献指南](AGENTS.md)
