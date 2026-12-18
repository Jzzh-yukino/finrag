# FinRAG · SPEC 0018 M2 验证

2026-12-18 在仓库虚拟环境复核。仅连接本机 5433 的 `finrag_ci_test` 和 6379 的 Redis DB 1。测试环境使用 `LLM_MODE=mock`、`EMBEDDING_MODE=mock`、`HF_HUB_OFFLINE=1`，检索消融另用本地 BGE 向量与离线交叉编码器。

| 验证 | 结果 |
| --- | --- |
| `ruff check app tests scripts evaluation` | 通过 |
| `python -m pytest tests/ evaluation/test_evaluation_suite.py -q`，`FINRAG_SKIP_DB=1` | 360 通过，108 跳过，0 失败 |
| 同一 pytest 命令，启用隔离库和 Redis | 463 通过，5 跳过，0 失败。`/health/ready` 返回 200，两项依赖正常 |
| `python -m evaluation.run_experiments` | 退出码 0，225.7 秒，M1 与 M2 门禁全部通过 |
| [财务故障](financial_fault_results.json) | 22/29 → 27/29。F-TIME-01、F-UNIT-01/03/04、F-FORE-01/02 全过。余下 F-SUFF-01 和 F-SSE-02 属于 M3 |
| [30 题对抗检索](retrieval_ablation.json) | `meta_filter_plus_hybrid_prod` 跨行业 Full-Recall@8 为 10/10，多公司 Full-Recall@5 为 10/10。BM25 全集 Full-Recall@8 为 30/30 |
| [60 题路由](routing_results.json) | 单意图 41/48 → 48/48，含最低、平均、前三名、消费电子和 Alphabet 大小写。含复合题为 48/60，Macro-F1 为 0.6666，余下 12 题待 Planner |

## 验证范围与口径

- `tests/test_m2_financial.py` 与 `tests/test_m2_integration.py` 验证六币种、跨量级计算、拒绝混币、预测口径、派生列及引文。96 亿元相对 800000 万元的同比为 20%。优先继承清单口径。样本中母公司表的指标和年份是合并表的严格子集，按附表处理。无法判定主表时保持待核验。
- 在测试库导入生成的港币 HTML、美元 Excel、英镑 Word 及更正公告，检查原件、事实、坐标、向量、倒排词、校正历史、重解析及嵌入失败整笔回滚。旧库原件需重解析以填充统一表，本次未迁移业务数据。
- 行业分母采用截止日可见、已有文档的库内公司，按主体去重。SQL 排除预测、待核验及不一致口径，仅在同币种内换算量级，排名保留并列。真库验证 4/8 作答并列明缺失公司、5/11 明确拒答、SSE 与同步终态一致。跨年回退仍限定主体、指定文档和披露日。
- 召回实验使用 1,000 份合成报告、8,000 块及内存精确向量检索，真库另测 SQL 硬约束。Full-Recall 统计来源。两组对比题的原有 Evidence Hit 要求两个数值在同一块，结果为 0。另按各自金标来源逐项核实数值，两组均为 10/10。nDCG 修正了同一来源多个块重复获得完整增益的问题，召回断言不变。
- 真库跳过 4 项需要两个物理库的隔离测试及 1 项需要 LibreOffice 的 DOC/XLS 转换。未调用付费 API，未对生产财报、生产向量索引或真实 LLM 质量作验证。
