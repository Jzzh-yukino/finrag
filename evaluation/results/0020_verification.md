# SPEC 0020 验证记录

审查基线为 `a05a21f`，验证日期为 2026-12-18。修复范围和验收用例见 [SPEC 0020](../../docs/specs/0020-review-remediation.md)。

## 修复与可复现用例

| 审查编号 | 核验路径 | 本次结果 |
| --- | --- | --- |
| R4 | [评测库隔离](../../tests/test_review_isolation.py) | 别名、默认端口、编码路径、歧义参数及实际库名不符时阻断。另用临时 PostgreSQL 验证两次建库、清表后主库哨兵保留 |
| S1 | [文档权限](../../tests/test_review_planner.py)、[重新解析](../../tests/test_review_isolation.py) | 未授权原件、字符串授权、视觉授权、混合来源及补检均有拒绝用例。授权正例使用模型替身 |
| S2、S3、S6、S7、R5、R6 | [Planner](../../tests/test_review_planner.py)、[聚合回归](../../tests/test_m1_pipeline.py) | 指定原件不执行行业 SQL，计算只接受已声明的查数或聚合依赖。相同长前缀的不同段落保留。临时库对并列排名及授权字段另作 SQL 验证 |
| S4、R2、R7 | [检索信息](../../frontend/tests/reducer.test.ts)、[拒答引用](../../frontend/tests/components.test.ts) | Top-5 五家公司均查询，最多四路并发，能收到实际年份回退，未发布引用禁用跳转 |
| R8–R11 | [金融反例与正常对照](../../tests/test_review_financial.py) | 拦截有向差额错误、年份及指标交换、跨逗号的预测或历史值污染、表头外币单位截断 |
| S5、R1、R3 | [评测状态](m4_acceptance.json)、[规格](../../docs/specs/0020-review-remediation.md) | 已用样例列为合成回归，真实盲测待验收。保留已有向量缓存忽略规则 |

## 执行结果

- Ruff 与 `git diff --check` 通过。设置 `FINRAG_SKIP_DB=1`、`LLM_MODE=mock`、`EMBEDDING_MODE=mock` 后运行 `python -m pytest tests/ evaluation/test_evaluation_suite.py -q`，430 项通过，111 项跳过。
- 前端 `npm test` 通过 13 个文件、84 项测试。`npm run build` 通过。jsdom 缺少 Canvas 实现，Vite 提示 PDF 相关大包。本次未做浏览器真实 PDF 渲染验收。
- 离线执行 `evaluation.run_experiments.main()`，将数据集与结果目录重定向至临时目录，复用本地 8,000 块向量缓存，不覆盖原始实验。后续复测路由、Reviewer、故障注入与合成回归时复用了本次检索报告。60 题四分类路由准确率 100%，30 题对抗 BM25 Full-Recall@8 为 100%，金融故障注入 29/29，合成回归 14/14。
- 错误归因共 35 项，与原报告分类计数一致。历史 SEC v1 占 23 项，历史端到端占 5 项，留出集检索占 6 项，代码审核对抗占 1 项。20 题中纯代码拦住 11/12 个错误，误拒 0/8 个正确答案。`REV-ADV-04` 的无依据因果解释仍依赖语义审核，Mock Reviewer 拦截通过。SEC 的模型结果来自存档回放。
- 临时 PostgreSQL 18 使用独立数据目录、回环端口和最小表结构，验证后关闭并移除。未运行 PostgreSQL/pgvector 与 Redis 全量联调、真实外部模型及独立人工盲测。未改动业务库，既有入库数据未重抽取。
