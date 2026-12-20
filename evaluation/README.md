# FinRAG 独立生产可靠性评测套件（隔离工作区）

本目录是面向 FinRAG 的**隔离评测框架**，与核心业务代码 `app/` 及既有回归集 `tests/` 物理隔离，满足以下红线：

1. **零业务代码修改**：直接导入并评测 `app/` 现有真实实现，不重构核心代码。
2. **零外部付费调用**：全程离线执行，不调用外部 LLM API 或外部视觉服务。
3. **零数据库污染**：不连接生产或开发 PostgreSQL / Redis 实例；在内存中精确镜像 `app/rag/store.py` 与 `app/rag/documents/catalog.py` 的 SQL 语义。
4. **严禁伪造数据**：所有指标均来自真实代码运行结果或仓库存档快照；离线缺失的模型（如 1.04GB `BAAI/bge-reranker-base`）与缺失的人工盲标均显式标注 `blocked_offline` / `human_blind_verified: false`。

## 目录结构

```text
evaluation/
├── schema.py                  # Golden Dataset Pydantic v2 Schema 与 JSON Schema 导出
├── metrics.py                 # 独立指标库（路由、检索、严格数值、引用、拒答、Reviewer、P50/P95/P99、Token/成本）
├── harness.py                 # 精确镜像 store.py（BM25 limit=64/12 + 离线 bge-small-zh-v1.5）与 catalog.py
├── fixtures.py                # 真实 HTML / XLSX / DOCX 财报样例与 60 题路由基准构造器
├── run_experiments.py         # 一键运行 5 组受控实验并导出 JSON 原始结果
├── test_evaluation_suite.py   # 评测框架自身的单元测试（校验指标公式与 Schema 约束）
├── datasets/
│   ├── golden_schema.json     # 导出的 Golden Dataset JSON Schema
│   └── routing_golden.json    # 60 题路由评测集（单意图 + 多意图/多跳冲突）
└── results/                   # 运行后生成的全部原始实验 JSON（8 份评审报告的直接数据来源）
```

## 运行环境要求

- Python 3.12（使用仓库 `.venv`）
- 本地已缓存的 `BAAI/bge-small-zh-v1.5` ONNX 模型（默认路径 `C:\Users\Lenovo\AppData\Local\Temp\fastembed_cache`，`local_files_only=True`；首次跑完会在 `evaluation/results/hv2_bge_small_zh_chunks.npy` 缓存 8,000 块向量矩阵以加速复跑）
- 仓库内已有存档评测文件：`docs/eval/answer-review-sec-v1*.json`、`docs/eval/answer-review-sec-v2*.json`、`reports/holdout_v2_eval_items.jsonl`

## 复现命令

在仓库根目录执行：

```powershell
# 1. 运行全量受控实验与消融（约 60s 首次嵌入 8,000 块，缓存后约 4s）
.\.venv\Scripts\python.exe -m evaluation.run_experiments

# 2. 验证评测框架自测与结果文件完整性
.\.venv\Scripts\python.exe -m pytest evaluation/test_evaluation_suite.py -q

# 3. 代码规范检查
.\.venv\Scripts\python.exe -m ruff check evaluation
```

## 评测范围与诚实边界

| 实验维度 | 数据与执行方式 | 边界说明 |
| --- | --- | --- |
| 路由评测 | 60 题程序化真值集（单意图 48 + 多意图/多跳 12） | 确定性真值，无模型随机性 |
| 检索消融 | `holdout_v2` 1,000 篇 / 8,000 块 + 160 题 + 30 题对抗查询，实跑本地 `bge-small-zh-v1.5` 与精确 BM25 镜像 | 有本地缓存时运行 `BAAI/bge-reranker-base`，缺失时标记 `blocked_offline` |
| M4 跨发行人合成回归 | 沿用历史标识 `blind_holdout_v1`，含 14 个已用于调优的样例 | 运行后查看 `results/m4_acceptance.json`。离线命令成功仅代表回归通过，独立真实盲测未运行时验收状态为 `pending` |
| Reviewer 消融 | 120 条冻结 SEC 10-K 草稿（无 Reviewer / 代码实跑 / 纯 LLM 回放 / 代码+LLM 混合）+ 20 条代码校验对抗集 + JSON 容错探针 | SEC 120 题标签由 Codex 判分（非独立人工盲标）；自然错稿仅 1 条；原始存档未记录 API Token，成本仅作字符估算参考 |
| 金融异常测试 | 实跑 HTML / XLSX / DOCX 解析器、`answer_disclosure`、`fact_extract`、`chunker`、`aggregate_facts`、`FastAPI TestClient` SSE | 覆盖时间、单位/币种、口径、版本/更正、预测/实际、缺失证据、SSE 发布边界 |
