# ADR-20 主财务报表优先级、通用双语科目对齐与归因召回增强

2026-12-21 经设计评审确认。针对 SPEC 0022 首轮 v10 实测与 26 题定向回放暴露的三类共性问题（主表与附注子表同名冲突、国际标准科目双语/括号短名未对齐、`previously_supported` 回显导致 `review_schema_error` 及文字归因 Top-8 召回密度不足），确立以下三项通用架构规则。延续 [ADR-18](0018-real-filing-recall-and-controlled-fallback.md) 与 [ADR-19](0019-narrative-attribution-entity-scope-and-review-resilience.md)。

## 1. 主财务报表优先级（Primary Statement Precedence）

在同原件、同年度、同口径下出现多个不同披露值时：

- 若用户问句**未**显式指定附注、明细、分部或子表（如 `附注/明细/分部/子公司/note/schedule/breakdown`），且候选中存在来自**主财务报表**（资产负债表/财务状况表、利润表/综合经营表/全面收益表、现金流量表，排除附注及非受控代管表）的子集；
- 当该主表子集内部**无冲突**时，主财务报表优先胜出，不再被附注分项子表触发 `disclosure_conflict`；
- 当主表内部本身存在多值冲突、或问句显式指向附注/明细/分部时，继续严格 Fail-Closed 拒答。

## 2. 括号英文短名自动索引与点时点表头

> 注：原计划在静态别名组增补公共部门等长尾科目译名的做法，已由 [ADR-21](0021-multilingual-bge-m3-retrieval-and-general-invariants.md) 正式撤回并取代为多语言 BGE-M3 检索表示；本节仅保留以下两项通用解析规则：

- 表行名含括号内英文标准短名（如 `Net Result From Transactions (Net Operating Balance)`）时自动索引该短名供精确匹配；
- 对资产负债表表前 `As at 30 June YYYY` / `As at 31 March YYYY` 等非 12 月末时点声明，自动绑定 `period_end` 与 `period_kind="point"`，与问句日期精确对齐。

## 3. 审核输入回显清理与文字归因 Top-12 / MD&A 加权

- `ReviewPayload` 归一化层清理 `deepseek-flash` 偶发回显的输入键 `previously_supported`（与既有的 `type: "json_object"` 回显处理一致），同时保留 `extra="forbid"`、逐句覆盖与引用存在性硬校验，并在 `trace` 中记录脱敏后的 `schema_error` 摘要；
- 文字归因专属通道在受 `max_context_chars=12000` 字符保险丝硬约束的前提下，将单文档候选窗口由 `8` 放宽至 `12`（保持正文段落 ≥75% 配额），并对 MD&A / 管理层讨论与分析 / 业务回顾等章节施以轻度加权（`×1.25`）。
