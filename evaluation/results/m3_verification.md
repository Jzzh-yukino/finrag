# SPEC 0018 M3 验证

2026-12-18 在仓库虚拟环境运行。仅使用本机 5433 的 `finrag_ci_test` 和 Redis 6379 DB 1。设置 `LLM_MODE=mock`、`EMBEDDING_MODE=mock`、`HF_HUB_OFFLINE=1`，检索消融使用本地 BGE 与交叉编码器。

| 检查 | 结果 |
| --- | --- |
| `ruff check app tests scripts evaluation` | 通过 |
| `python -m pytest tests/ evaluation/test_evaluation_suite.py -q`，`FINRAG_SKIP_DB=1` | 362 通过，110 跳过，0 失败（移除 `sufficiency.py` 与 `pre_guard` 后复跑） |
| 同一 pytest 命令，启用隔离库与 Redis | 移除 `pre_guard` 前 485 通过，5 跳过，0 失败（移除后待 Docker 重启复跑真库确认） |
| `python -m evaluation.run_experiments` | 退出码 0，M1、M2、M3 全部门禁通过 |
| [财务与 SSE](financial_fault_results.json) | 29/29。已彻底删除 `sufficiency.py` 与独立 `pre_guard` 节点；F-SUFF-01 验证空检索在 `retrieve` 内零模型调用拒答，非空检索直通 `generate → review_answer`。F-SSE-01 未泄露草稿，F-SSE-02 拒答判定非空，SSE 与同步响应逐字段一致 |
| [检索](retrieval_ablation.json) | 30 题 BM25 Full-Recall@8 为 100%。生产混合检索跨行业 Full-Recall@8、多公司 Full-Recall@5 均为 100% |
| [审核](reviewer_ablation.json) | 20 题代码审核拦截 11/12 个错误，误杀 0/8，EDR 91.7%，FKR 0%。JSON 围栏和未核验草稿操作数泄漏探针通过。SEC 120 题混合审核使用已存档的 LLM 结果回放 |

- `tests/test_m3_reviewer_and_traces.py` 覆盖三种分支、补检去重、无新证据保留已核实部分、修订与补检各至多一次、总审核至多两次，以及 SQL 遥测聚合、筛选、并发替换词频索引。并发测试使用独立 PostgreSQL 连接。另核对披露原始单元格、跨量级同比和并列排名逐条证据。
- 否决项仅公开陈述序号、判定类型、安全原因与证据定位，避免草稿或审核器复述的数字进入响应。拒答可保留已核验部分。成本按每百万输入和输出 token 单价配置，`LLM_PROMPT_USD_PER_MILLION` 和 `LLM_COMPLETION_USD_PER_MILLION` 默认均为 0，mock 固定为 0。
- REV-ADV-04 仍是纯代码核验漏判，新增审核器 mock 探针拦截了无依据的归因。未调用付费模型，未测试真实 LLM 的该项准确率。联库跳过 4 项需两个物理数据库的隔离测试、1 项需 LibreOffice 的 DOC/XLS 转换。未使用生产数据。
