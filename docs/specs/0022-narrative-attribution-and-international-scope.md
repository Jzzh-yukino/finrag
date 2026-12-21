# 0022 文字归因通道、国际单主体口径继承与审核韧性（R1 封版规格）

基线为 `2dd01d7`（Parser v9，R1 240 题真实 DeepSeek `156/240 = 65.00%`，已作答 142 题数值准确率 `100%` / `0` 错答，预期拒答 `14/14`）。遵循 [ADR-19](../adr/0019-narrative-attribution-entity-scope-and-review-resilience.md) 与 [术语表](../../CONTEXT.md)。

> 评测纪律：本规格为 **R1 开发回归集封版优化**，严禁任何发行人或文件名硬编码。达标验收后立即冻结 R1，转入全新 4–6 份跨市场原件的 **R2 独立人工盲测**。

---

## 模块一（P0）：文字归因专属通道（攻克 `0/8` 归因题）

- **涉及文件**：`app/rag/graph.py`、`app/rag/documents/query.py`、`app/rag/retrieve.py`、`app/rag/documents/assistance.py`、`app/rag/answer_review.py`
- **实现要求**：
  1. **意图识别与无阻断路由**：
     - 识别纯文字/管理层归因/会计政策意图（如“如何解释……变化 / 给出了哪些直接原因 / 导致……变动的主要因素 / 采用了什么会计处理方法”，且不要求计算或单查某具体披露金额）。
     - 指定已授权披露文档时，直接进入单文档文字归因通道，绕过结构化查表（消除 `C01-07` `period_ambiguous`、`H01-15` `uncertain_reading`、`U04-06` `disclosure_conflict` 三类前置误拦）；未获 `external_text_review` 授权时严格拦截不外发。
     - 查数 + 归因复合意图仍保留双段协作，结构化单侧缺口仅记录缺项而不阻断文字回退。
  2. **双通道块配额（Prose-First Quota）**：
     - 在单文档文字归因检索中，对候选块按类型分配配额：正文/MD&A/附注文字段落保底 **≥ 75%（6/8）**；表格块仅保留含长文本说明的块（如更正原因表、管理层分部点评表），最多 **2/8**，防止纯数字主表挤占上下文。
  3. **跨语言归因与分部词扩展**：
     - 扩展 `english_search_terms()`，除标准会计指标名外，自动保留问句中的英文专名/分部词（如 `Gaming`、`DCAI`、`Upstream`）并补充常用财务归因英文短语（`net interest margin / drivers / primarily due to / driven by / decreased due to / increased due to`）。
  4. **防伪归因审核约束**：
     - 在审核指令与代码检查中强化约束：仅复述同期数字变动（如“营收下降 X%”）不得判定为回答了原因类问题，必须引用原文明确说明的驱动因素或会计处理表述。

---

## 模块二（P0）：审核细粒度诊断与有界韧性（清零 `answer_review_unavailable`）

- **涉及文件**：`app/rag/answer_review.py`、`app/rag/graph.py`、`app/core/config.py`
- **实现要求**：
  1. **细粒度错误码落盘**：在 `trace`、日志与内部状态记录审核不可用的精确根因：`review_timeout`、`review_schema_error`、`review_api_error`、`review_unauthorized`，对外仍统一返回 Fail-Closed 协议码 `answer_review_unavailable`。
  2. **分级超时 + 有界重试**：
     - 常规短答单次审核超时 `8s`，文字归因/长文审核单次超时 `12s`；
     - 仅在 `review_schema_error`（JSON 非法/字段不符）或瞬时网络/5xx 错误时允许最多 **1 次快速重试**；`review_timeout` 绝不重试；
     - 单请求总审核墙钟上限 **`20s`**，超时或重试仍失败严格 Fail-Closed。
  3. **预期拒答纯度守护**：复核原先 4 道因审核未完成而拒答的预期拒答题（`H01-17`、`H03-05`、`W04-10`、`C01-18`），确认全部由审核明确判 `answer_review_insufficient` 或结构化前置拦截，绝不因超时放宽引入任何误放。

---

## 模块三（P1）：文档级显式币种、`single_entity` 口径与跨年财年（Parser v10）

- **涉及文件**：`app/rag/documents/legends.py`、`app/rag/documents/tables.py`、`app/rag/documents/parsers.py`、`app/rag/documents/pdf.py`、`app/rag/documents/query.py`、`app/rag/documents/catalog.py`
- **实现要求**：
  1. **文档级显式币种声明继承**：
     - 解析文档正文/扉页/附注中的显式币种声明（如 `Australian dollars` / `AUD` / `in thousands of Australian dollars` / `人民币百万元`）；仅当文档存在**唯一且无冲突**的显式币种声明时，才允许表内无币种前缀的 `$` / `in thousands` 继承该币种，并将声明位置写入 `location.headers`；多币种冲突时继续标缺单位。
  2. **单主体口径（`single_entity`）与银行章节口径继承**：
     - 为无合并报表体系的公共机构/单主体报告新增 `single_entity` 口径：问句未指定口径时可命中并显式标明“单主体口径”；问句明确要求“合并”而原件仅含 `single_entity` 时严格 Fail-Closed 拒答。
     - 修复大型年报/银行报告（如 `A02`）主表跨页及章节级“本集团 / 合并”口径继承，消除主表行因 `scope=""` 掉出结构化查数的问题。
  3. **非自然财年截止年与 `fiscal_year_label`**：
     - 对 `2023/24`、`2023-24`、`FY24` 统一按财年截止年（`2024`）入库并保留 `fiscal_year_label="2023/24"`；查询“2023/24 财年”优先按 `fiscal_year_label` 与截止年精准匹配。
  4. **解析器版本升级**：升级 `PARSER_VERSION` 至 `10`，隔离库全量重解析验证。

---

## 封版验收标准（SPEC 0022 → R2 盲测触发条件）

1. **自动化回归零退化**：后端全量集成测试（`734+` 项 + 本轮新增 TDD 用例）、前端 Vitest（`84/84`）、`ruff check` 全部通过；未授权文档 0 外部调用。
2. **R1 240 题真实 DeepSeek 同口径封版硬门槛（隔离库重解析 v10）**：
   - **数值错答 = `0`**（严禁任何新错答，已作答数值准确率保持 `100%`）；
   - **预期拒答 = `14/14`（0 误放）**，且 14 题全部通过明确证据不足或前置规则拦截，**不依赖 `answer_review_unavailable` 兜底**；
   - **`answer_review_unavailable` 显著下降至接近 `0`**，且任何残余不可用均有细粒度根因记录；
   - **文字归因 8 题人工逐题核验原文要点 ≥ `5/8`**（严禁用数字正则评分器替代文字题核验）；
   - **R1 总通过率 ≥ `75%`（≥ 180/240）**。
3. **封版后立刻启动 R2**：满足上述全部硬门槛后，冻结 R1 不再微调，采集 4–6 份全新未接触过的跨市场真实财报，由人工对照原件核验标注后一次性跑出独立真实盲测成绩。
