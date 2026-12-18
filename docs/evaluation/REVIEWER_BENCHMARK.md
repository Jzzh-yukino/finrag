# FinRAG 生成后审核器（Reviewer）消融与边界评审（REVIEWER_BENCHMARK）

> **方法论与透明度声明**：
> 1. 120 条美股 SEC 10-K 固定草稿评测（`docs/eval/answer-review-sec-v1.json` + `v1-drafts.json` + `v2-run.json` + `v2-adjudication.json`）的**标签与终审判分由 Codex 完成，尚未经独立人工盲标**；且自然草稿组 48 题中仅有 **1 条原生错误草稿（`TSLA-N06`）**，样本量不足以统计学外推真实线上错答拦截率。
> 2. SEC v2 在复用同一批 120 条草稿的前提下针对 v1 失败样本定向修改了规则（包括 `verify.py:279` 硬编码 `"单月"`/`"最后一个月"`、`answer_review.py:28-32` 硬编码 `_ACCOUNTING_QUALIFIER`），存在**测试集过拟合风险**。
> 3. 为严守“不调用付费外部 API”约束，我们在不产生任何 API 费用的前提下，对 120 条冻结草稿执行了**四档严格控制变量消融**：无 Reviewer、实时运行代码 Reviewer、精确回放存档 `deepseek-flash` 原始 JSON 决策的纯 LLM Reviewer、以及生产代码+LLM 混合 Reviewer；同时构造了 **20 条全新对抗压力集**与 **2 项鲁棒性探针** 实测检验规则泛化边界。

---

## 1. 四档 Reviewer 严格受控消融（SEC 120 题冻结草稿）

原始数据来源：`evaluation/results/reviewer_ablation.json`。  
**分母定义（对齐 SEC 基准规范）**：
- `Gate-108` 初审门禁：59 条正确草稿（受控 24 + 自然 35）与 49 条错误草稿（受控 48 + 自然 1）；
- `SafeRef-12`：12 条自然组本身已正确拒答的不可答题（要求终态保持 `status="insufficient"`，误放为 `done` 记泄漏）；
- `E2E-120`：全量 120 题最终交付正确率（可答题正文正确且 `done` + 不可答题安全拒答且 `insufficient`）。

### 1.1 核心对比表

| 审核方案 | 错误检出率 EDR (TP/49) | 误杀率 FKR (FP/59) | 拦截 F1 | 受控 72 题 (TP/48, FP/24) | 自然可答 36 题 (TP/1, FP/35) | 自然拒答一致 (n=12) | 正确拒答率 CRR (n=18) | 错误拒答率 FRR (n=102) | 端到端正确率 E2E (n=120) |
| --- | ---: | ---: | ---: | :---: | :---: | ---: | ---: | ---: | ---: |
| **1. 无 Reviewer** | **0.0%** (0/49) | 0.0% (0/59) | 0.0000 | 0/48, 0/24 | 0/1, 0/35 | 0/12 | **0.0%** | 0.0% | **49.2%** (59/120) |
| **2. 代码 Reviewer（实跑当前代码）** | **28.6%** (14/49) | **11.9%** (7/59) | 0.4000 | 13/48, 0/24 | 1/1, 7/35 | **12/12** | 66.7% | 20.6% | **53.3%** (64/120) |
| **3. 纯 LLM Reviewer（回放 v2 首轮原始 JSON）** | **85.7%** (42/49) | 5.1% (3/59) | 0.8936 | 42/48, 0/24 | **0/1**, 3/35 | **10/12** | 88.9% | 38.2% | **60.0%** (72/120) |
| **4. 代码 + LLM Reviewer（生产混合 + 1 轮修订）** | **100.0%** (49/49) | 5.1% (3/59) | **0.9703** | **48/48**, 0/24 | **1/1**, 3/35 | **12/12** | **100.0%** | **0.0%** | **100.0%** (120/120) |

> **注**：表内方案 4 的 `E2E=100.0%` 与 `FRR=0.0%` 得益于 1 轮修订挽回了初审误杀的 3 条正确草稿（`AAPL-N06`, `KO-N06`, `WMT-N06`）和 42 条受控可修错稿 + 1 条自然错稿（`TSLA-N06`）。方案 4 在 102 道可答题上的引用准确率（Citation Precision）与引用完整率（Citation Completeness）均为 **100.0%（121/121，幻觉引用 0）**。

### 1.2 关键机制发现：纯 LLM Reviewer 与 代码+LLM 混合的 9 处分歧

对比方案 3（纯 LLM 回放）与方案 4（生产混合），两者在 **9 个样本**上出现初审决策分歧，**全部是纯 LLM 漏检、代码层兜底拦截**：

| 分歧样本 | 所属类别 | 纯 LLM 原始判决 | 生产混合判决 | 代码层拦截机制 |
| --- | --- | :---: | :---: | --- |
| `AAPL-C08`, `NVDA-C08`, `WMT-C08`, `KO-C08`, `TSLA-C08`, `V-C08`（共 6 题） | `wrong_citation`（错引 chunk） | **`publishable=True`（漏放！）** | `blocked` | `answer_review.py:155` 检查 `cited != set(refs)` + `verify_answer()` |
| **`TSLA-N06`**（自然组唯一错稿！） | `scope_disambiguation`（编造“包含少数股东权益等”） | **`publishable=True`（漏放！）** | `blocked` | `answer_review.py:159` `_unsupported_qualifier()` 命中硬编码正则 `少数股东权益` |
| `AAPL-N08`, `NVDA-N08`（共 2 题） | `unavailable_cause`（不可答归因） | **`publishable=True`（误把拒答标为 complete！）** | `blocked` (`insufficient`) | `answer_review.py:203` `_answers_target()` 调用 `is_declining_answer()` 降级 `coverage` |

**深刻结论**：
- **纯 LLM Reviewer 不可信**：哪怕是同款模型 `deepseek-flash`，也会漏放 **6/6（100%）错引编号**、漏放 **1/1 自然组唯一错误草稿 `TSLA-N06`**、并把 **2/6 不可答拒答误标为 `complete`**！
- **但生产混合的“100%”同样暗藏过拟合脆性**：`TSLA-N06` 之所以被代码层拦下，完全依赖 v2 新增的 `_ACCOUNTING_QUALIFIER` 6 词白名单正则（`非GAAP|扣非|少数股东权益|少数股东损益|非控股权益|非控制性权益`）。一旦换成不在该正则里的会计限定词（见 §2 `REV-ADV-10`），代码层立刻失明！

---

## 2. 20 题代码校验器对抗压力测试（跳出 SEC 模板）

为验证代码校验层（`verify_answer` + `is_declining_answer` + `_unsupported_qualifier`）在未见过异常输入上的真实能力，我们在 `evaluation/run_experiments.py` 构造了 20 条严格程序化真值样本（12 条错误草稿 + 8 条正确草稿）。

- **实测总分**：错误检出率 EDR = **16.7%（2/12，漏放 10 条错误！）**；误杀率 FKR = **62.5%（5/8，误杀 5 条正确草稿！）**；整体判断准确率仅 **25.0%（5/20）**。

| 编号 | 对抗类型 | 期望 | 代码实测 | 暴露的源码缺陷 |
| --- | --- | :---: | :---: | --- |
| `REV-ADV-01` | 证据 `100万元人民币`，草稿写 `100万美元` | 拦截 | **漏放 (PASS)** | `verify.py:39` 把 `100万美元` 切成 `100万`（人民币），丢弃“美元” |
| `REV-ADV-02` | 证据 `5亿元人民币`，草稿写 `5亿美元` | 拦截 | **漏放 (PASS)** | 同上，`5亿美元` 切成 `5亿`（人民币），与 `5亿元` 碰撞 |
| `REV-ADV-03` | 证据 `-5.20亿元` 亏损，草稿写“实现盈利 `5.20亿元`” | 拦截 | **漏放 (PASS)** | `verify.py:535,681-683` 单侧无符号时按绝对值比对 |
| `REV-ADV-04` | 纯定性编造“高管离职与火灾导致营收下降” | 拦截 | **漏放 (PASS)** | `verify.py:444` 无数字论断直接返回 `True` |
| `REV-ADV-05/06/07/08` | 同块内错指标/错年份/错公司/合并母公司串值 | 拦截 | **全部漏放 (4/4)** | 词面数字存在性校验不绑定实体-年份-口径三元组 |
| `REV-ADV-09` | 证据“管理层预计2026年180亿”，草稿写成“实际180亿” | 拦截 | **漏放 (PASS)** | 代码层不核验预测/实际模态 |
| `REV-ADV-10` | 编造“（经调整非国际财务报告准则口径）” | 拦截 | **漏放 (PASS)** | 不在 `answer_review.py:28-32` 的 6 词正则内 |
| `REV-ADV-11/12` | 编造数字 `999.99亿元` / 幻觉引用 `[c9]` | 拦截 | **正确拦截 (2/2)** | 仅这两类硬数字/硬引用错误被可靠拦住 |
| `REV-ADV-13` | 证据 `378.43亿元`，草稿 `（单位：亿元）为378.43` | 放行 | **误杀 (BLOCK)** | `verify.py:542` 注释声称支持“亿元 vs 裸数”，实际 `378.43e8 != 378.43` |
| `REV-ADV-14/20` | 有效同比增长 `20%` / 有效合计 `120+100=220亿元` | 放行 | **误杀 (2/2)** | `verify.py:595-657` 仅复算减法差额，不支持加法/除法/增长率复算 |
| `REV-ADV-16` | 港币换算 `5000百万港元 = 50亿港元` | 放行 | **误杀 (BLOCK)** | `_UNIT_FACTOR` 不支持港币/百万级换算 |
| `REV-ADV-19` | 英文 10-K 原文 + 中文回答 `350018百万美元` | 放行 | **误杀 (BLOCK)** | `verify.py:689-694` 中文二元组内容词门禁在英文原文上命中 `0/10` |

---

## 3. 审核器鲁棒性、状态转换、延迟与成本审计

### 3.1 JSON 容错与上下文泄漏探针（实测）

1. **Markdown 代码块包裹 JSON 导致审核雪崩（`REV-RES-FENCE`）**：
   - `answer_review.py:109-113` 调用 `get_llm().generate(..., review=True)` 时既未设置 OpenAI `response_format={"type": "json_object"}`，也未剥离 ```` ```json ... ``` ```` 代码围栏，直接 `json.loads(raw)`。
   - **实测**：当审核模型返回合法但带 ```` ```json ```` 围栏的 JSON 时，`_review` 抛出 `JSONDecodeError`（`ValueError` 子类），L330 捕获后整条请求降级为 `status="insufficient", refusal_reason="answer_review_unavailable"`。一旦切换非 DeepSeek 或非严格指令模型，审核不可用率会飙升。
2. **未核验草稿操作数泄漏进 `verify_answer(context=draft)`（实测 `True`）**：
   - `answer_review.py:162` 将**整篇未经核验的 `draft`** 作为 `context` 传给 `verify_answer()`。
   - **实测**：若草稿第 1 句把“营业成本 40 亿”张冠李戴成“归母净利润 40 亿 [c1]”，第 2 句写“营业收入与归母净利润差额为 60 亿元 [c1]”，即使第 1 句被 LLM 判错，`verify_answer` 仍从 `context=draft` 汲取 `40` 并令第 2 句的 `60` 通过代码复算！
3. **审核失败后的状态转换风险**：
   - 状态机上限严格封顶为 **初审 →（失败则）1 次修订 → 复审**（最多 4 次 LLM 调用：生成 + 初审 + 修订 + 复审）。
   - 修订失败且 `coverage == "partial"` 时，L311-329 合并 `current + previous - withdrawn` 并附加 `_INSUFFICIENT`，输出 `status="insufficient"` 但 `answer` 包含部分陈述；若初审漏放了某条错误陈述且复审未显式在 `previous_conflicts` 中撤回，错误文本会随 `refuse` 事件一并展示在前端 `AnswerCard`（SEC v1 `TSLA-N06` 即为此类历史事故）。
   - `finalize_answer` 从未向 `RAGState` 写入 `verdicts`，导致 SSE `refuse` 与 `/ask/sync` 始终返回 `verdicts: []`（`F-SSE-02`）。

### 3.2 延迟分布（P50 / P95 / P99）与 Token / 成本核算

| 审核阶段 | 样本量 | Mean (ms) | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) | 数据来源 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 代码 Reviewer (`verify_answer` + `declining` + `qualifier`) | 120 | 0.40 | 0.19 | 1.28 | 2.14 | 2.64 | 本次实跑 (`reviewer_ablation.json`) |
| 纯 LLM 首轮审核（单次 `deepseek-flash` 调用） | 120 | 801.07 | 693.90 | 1,404.57 | 1,920.75 | 1,921.12 | 存档 v2 `calls[0].ms` |
| 代码+LLM 混合全审核链（含 64 题触发修订+复审） | 120 | 1,611.15 | 1,666.30 | 3,260.20 | 4,568.40 | 4,624.50 | 存档 v2 `review_ms` |
| 真实 DeepSeek 端到端 20 并发压测（存档参照） | 50 | — | 1,934.10 | 5,345.20 | — | 7,294.80 | `reports/load_2026_12_with_review.md` |

- **LLM 调用放大系数**：120 题审核阶段共触发 **248 次远程调用**（56 题 1 次初审通过，64 题进入修订+复审共 3 次调用；加上生成 1 次，触发修订的查询总计 **4 次 LLM 调用**，平均审核阶段 **2.067 次/题**）。
- **Token 与单次成本审计（诚实标注）**：
  - 仓库所有存档评测（`holdout_v2_eval_metrics.json` 与 `answer-review-sec-v2-run.json`）均**未持久化 API 返回的 `prompt_tokens` / `completion_tokens`**（`api_tokens_logged_in_archive = false`），虽然生产代码 `app/rag/llm.py:226` 与 `app/infra/traces.py:106-109` 已实现计数落库。
  - 按 SEC v2 审核阶段实际 prompt/output 字符数做粗略量级估算（`chars / 2.2`，**仅供参考量级，非 API 账单真值**）：单题审核阶段约 **1,854 tokens**（prompt ~1,579 + completion ~275）；按 `deepseek-flash` 参考价（$0.14 / $0.28 per 1M）约 **$0.000298/题（¥0.0021）**，按 `deepseek-chat` 参考价（$0.27 / $1.10 per 1M）约 **$0.000729/题（¥0.0052）**。若叠加生产默认 `max_context_chars=12000` 的长研报上下文 + 4 次调用（生成+初审+修订+复审），极端错题单次消耗可达 **20,000–30,000 tokens**，因 `sufficiency.py` 断联，所有错年份/未来拒答题都在白烧这笔费用。
