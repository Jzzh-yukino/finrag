# FinRAG M4 历史报告（轻量 DAG Planner 与跨发行人合成回归）

> 0020 复核结论：下文保留原始运行记录。14 道合成题已参与规则调整，归入回归集。M4 独立真实财报盲测尚未验收。

## 1. 交付范围（SPEC 0018 M4）

- **轻量白名单 DAG Planner**（[app/rag/planner.py](file:///D:/Desktop/项目/finrag/app/rag/planner.py)）：
  - 强类型 Pydantic 协议 `ExecutionPlanSpec` / `PlanStepSpec`：严格限定 `steps <= 3`、无环依赖（禁止前向/重复 `step_id`）、白名单算子 `fact_lookup | sql_aggregate | financial_calc | hybrid_retrieve | synthesize`（拒绝任意 SQL/代码执行）。
  - **零额外延迟 Fast Path 守卫**（`should_use_planner()`）：单意图披露查询、单维度行业聚合与纯研报多公司检索保持零 Planner LLM 开销；仅复合/多跳问题（行业聚合 + 归因/多年/多指标/多行业/分部占比、跨主体披露对比、披露数值 + 开放定性总结）路由至 `planner`。
  - **波次并行执行 + 确定性计算**（`execute_plan()`）：支持 `$s1.companies` / `$s1.operands` 引用解析、`asyncio.gather` 并行扇出检索、同币种跨单位精确 `Decimal` 比较（禁止无汇率跨币种运算）、`effective_operand_chunk()` 自动优先最新重述披露值；空证据直接零 LLM 拒答，非空证据全部汇入统一 `generate -> review_answer`（保证未审核草稿零泄漏）。
- **状态机与 Contract v2.0 贯通**（[app/rag/graph.py](file:///D:/Desktop/项目/finrag/app/rag/graph.py)、[app/api/main.py](file:///D:/Desktop/项目/finrag/app/api/main.py)、[app/rag/llm.py](file:///D:/Desktop/项目/finrag/app/rag/llm.py)）：
  - 主图新增 `plan` 节点并向 SSE `node` 事件、`answer` / `refuse` 终态及 `/ask/sync` 输出 `plan` 字段（对齐前端 Contract v2.0 `ExecutionPlan`），`generate` 执行完毕后将 `synthesize` 置为 `done` 并记录 `latency_ms`。
  - 修复 `MockLLM` 拼接无句号事实行时粘连序号的问题（换行分隔各条引证陈述）。
- **跨发行人未见多格式盲测集**（[evaluation/blind_holdout.py](file:///D:/Desktop/项目/finrag/evaluation/blind_holdout.py)、[evaluation/datasets/blind_holdout_v1.json](file:///D:/Desktop/项目/finrag/evaluation/datasets/blind_holdout_v1.json)）：
  - 6 家与既有语料/单测完全不重叠的全新发行人（`锦江精密`、`HarbourEnergy`、`ApexRobotics`、`盛华医药`、`博雅软件`、`凌云智造`），覆盖 A 股 HTML + 独立更正公告、港股 HKEX `HK$ in millions` HTML、美股 SEC 非自然财年 `June 30` HTML + 预测披露、多表 Excel `.xlsx`（含未缓存公式）、Word `.docx`（负基数同比与极性翻转）、原生矢量 PDF（页码 + 单元格 `bbox` 溯源）与跨主体 Planner DAG 共 14 项检查。
  - **实测暴露并顺手修复的 4 项真实泛化缺口**：
    1. [app/rag/documents/query.py](file:///D:/Desktop/项目/finrag/app/rag/documents/query.py)：补齐中英文核心指标别名（`营业收入 ↔ revenue/revenues/total revenue(s)`、`净利润 ↔ net income/net profit`、`总资产 ↔ total assets`），解决中文查询英文港/美股财报找不到指标的问题。
    2. [app/rag/documents/legends.py](file:///D:/Desktop/项目/finrag/app/rag/documents/legends.py)：`SCALE` 增加 `"100 million": "亿"`，修复 `Unit: CNY 100 million` 被降级为 `元` 的缺陷。
    3. [app/rag/documents/tables.py](file:///D:/Desktop/项目/finrag/app/rag/documents/tables.py)：支持单行英文列头 `Fiscal Year Ended June 30, 2024` 直接解析 `period_end` 与 `fiscal_year_end`。
    4. [app/rag/planner.py](file:///D:/Desktop/项目/finrag/app/rag/planner.py)：多主体对比在披露存在追溯更正时，通过 `effective_operand_chunk()` 自动取最新重述值（`46.85亿元`）而非过期初版值（`48.2亿元`）。

---

## 2. M1–M4 量化回归总览

| 评测指标 | 初始基线（评审时） | M1–M3 里程碑后 | **M4 实测结果** | 门禁要求 |
| --- | :---: | :---: | :---: | :---: |
| 60 题路由 4 类 Accuracy / Macro-F1 | `68.3% / 0.5647` | `80.0% / 0.6923` | **`100.0% / 1.0000`** | `>= 92% / >= 0.90` |
| 48 题单意图 3 类 Accuracy | `85.4%` | `100.0%` | **`100.0%`** | `100%` |
| 金融与 SSE 故障注入集（29 项） | `8 / 29` | `29 / 29` | **`29 / 29`** | `29 / 29` |
| 对抗 30 题 BM25 Full-Recall@8 | `0.0%` | `100.0%` | **`100.0%`** | `>= 85%` |
| 跨行业 Full-Recall@8 / 多公司 Full-Recall@5 | `0.0% / 40.0%` | `100.0% / 100.0%` | **`100.0% / 100.0%`** | `>= 90% / >= 85%` |
| 留出集 v2 缩写锚定命中率 | `0.0%` | `100.0%` | **`100.0%`** | `100%` |
| 留出集 v2 真实重排 (`meta_filter_plus_hybrid_rerank`) | 未测（未缓存） | `R@5=97.5%, MRR=0.9700` | **`R@5=97.5%, Ev@5=92.5%, MRR=0.9700, nDCG@5=0.9142`** | 实测存档 |
| 代码校验对抗 20 题 EDR / FKR | `16.7% / 62.5%` | `91.7% / 0.0%` | **`91.7% / 0.0%`** | `>= 90% / <= 10%` |
| SEC Gate-108 混合审核 EDR / FKR / E2E(120) | `100.0% / 5.1% / 100.0%` | `100.0% / 5.1% / 100.0%` | **`100.0% / 5.1% / 100.0%`** | 保持不回退 |
| 跨发行人未见多格式盲测集（14 项） | 无 | 无 | **`14 / 14`** | `14 / 14` |

---

## 3. 验证命令与结果

- **代码规范**：`.\.venv\Scripts\ruff.exe check app tests scripts evaluation` → `All checks passed!`（退出码 `0`）
- **后端单测（含 16 项 M4 Planner、Fail-Closed 与解析回归用例）**：`FINRAG_SKIP_DB=1 LLM_MODE=mock EMBEDDING_MODE=mock .\.venv\Scripts\python.exe -m pytest tests/ evaluation/test_evaluation_suite.py -q` → `379 passed, 110 skipped`（`9.15s`，零失败）
- **双轴 Code Review 加固（Spec 5 项实现缺陷 + Standards 硬违背与核心坏味道）**：
  - `planner_notes` 在 `_dedupe_and_renumber()` 后逐条重映射本地 `[cK]` → 全局 `[cM]`，消除多子查询引用错位；
  - 上游 DAG 步骤失败（如 `<50%` 覆盖率）或 `$sN.companies` 解析为空时，严格跳过下游检索并 Fail-Closed（永不退化为无过滤全库检索）；
  - `fact_lookup` 严禁从 `insufficient` 结果提取操作数、`effective_operand_chunk()` 拒绝同级未取代冲突与日期倒挂、跨币种 `financial_calc` 直接 `cross_currency_incomparable` 零 LLM 拒答；
  - `_metrics_in()` 改为按问句出现顺序排序，`_planner_prompt()` 明确各算子 `params` 契约，`ExecutionPlanSpec.mode` 收窄为 `Literal["planner"]`；
  - `review_answer` 拒答时通过 `update_plan_step()` 将 `synthesize` 同步更新为 `failed`；`BLIND-13`/`14` 升级为端到端执行 `execute_plan()`；清理重复常量/死代码并在 `tests/` 补齐全部回归测试。
- **全量离线消融与门禁**：`HF_HUB_OFFLINE=1 FINRAG_SKIP_DB=1 LLM_MODE=mock EMBEDDING_MODE=mock .\.venv\Scripts\python.exe -m evaluation.run_experiments`（及修复后重跑路由/故障集/盲测与四级门禁）→ 退出码 `0`，**M1 / M2 / M3 / M4 门禁全部 PASS**（`FAILS: 0 0 0`）
- **前端测试与构建**：`npm test`（`13` 文件 `83` 测试全通过）+ `npm run build`（`vue-tsc -b && vite build` `2.32s` 零错误）

---

## 4. 诚实边界与待完成项

1. **人工盲标声明**：`blind_holdout_v1.json` 明确标注 `human_verified_source: "synthetic_unseen_multi_format_blind_v1"` 与 `human_blind_verified: false`。虽全部发行人与多格式文件对开发集零重叠且确实暴露并修复了 4 项真实泛化缺陷，但仍不等同于由外部金融分析师对照海量真实年报原件独立标注的 200+ 题生产盲测集。
2. **真库集成复跑待 Docker 启动**：本次 M4 验证时本机 Docker PostgreSQL（`127.0.0.1:5433`）与 Redis（`127.0.0.1:6379`）处于停止状态（`10061`），故 110 项数据库集成测试离线跳过（M1–M3 真库此前已在隔离库 `finrag_ci_test` 实测 `485 passed, 0 failed`）。启动 Docker 后可在 `finrag_ci_test` 复跑全量真库测试，并在真实 `LLM_MODE=real` 环境下抽测复杂多跳问题与前端 Stage 3 联调。
3. **老版 Word（`.doc`）转换**：环境未安装 LibreOffice，`.doc` 真实转换仍依赖目标部署镜像安装 LibreOffice。
