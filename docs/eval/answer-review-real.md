# FinRAG 真实模型答案审核对照评测

这是 18 条草稿的先导评测。扩大样本后的结果见 [6 家 SEC 发行人、120 条答案审核评测](answer-review-sec-v1-results.md)。

2026-12-05 在现有审核链路上评测。18 条固定草稿共用同一批问题和证据，其中 6 条正确，12 条错误。错误中 8 条有足够证据修正，4 条在给定证据内不可答。证据按公开原件中的主体、期间、口径、数值和叙述整理。题目、草稿和判断依据在运行前固定，终稿由 Codex 逐条对原件和引用复核。 [Alphabet 第四季度业绩公告](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000010/googexhibit991q42024.htm) · [微软 2024 年年报](https://www.microsoft.com/investor/reports/ar24/index.html) · [固定题集](answer-review-real-cases.json)

## 实测结果

| 指标 | 数字与引用校验基线 | 生成后审核 Agent |
| --- | ---: | ---: |
| 首轮拦住的错误草稿 | 3/12 | **12/12** |
| 首轮误拦的正确草稿 | 0/6 | **0/6** |
| 有据可修的错误最终答对 | — | **7/8** |
| 证据不足的错误终稿妥当撤回或仅保留已核实事实 | — | **4/4** |
| 校验未完成 | — | **0/18** |

模型请求使用已配置的 `deepseek-chat`，提供方响应字段返回 `deepseek-flash`。本次共执行 42 次远程调用，包含 18 次初审，以及 12 次修订和 12 次复审。每题相对本地基线平均增加 **1.37 秒**，P50 **1.42 秒**，最近秩 P95 **2.48 秒**。仅需初审的 6 条正确草稿，P50 **0.53 秒**。延迟口径涵盖审核与修订，完整问答接口另行验证。 [原始结果与逐题判定](answer-review-real-run.json)

## 错例与判分

E06 把 Google Cloud Platform 对云业务增长的贡献扩成整个集团营收增长的主要原因。初审成功拦截。修订稿补了有出处的集团增幅与分部事实，漏掉原文对集团增长的说明，所以终态仍按未答全记。数字基线还放行了年度与季度错配、同段不同指标串用、正负号翻转等错误。 [逐题证据](answer-review-real-cases.json) · [原始结果](answer-review-real-run.json)

现有 CLI 的 `revised_correctly` 要求终稿与完整参考答案逐字一致，共 **1/12**。复核时核对了正文含义和引用。修订稿把 `96469` 写成 `96,469` 时，两者以相同金额判定。按语义和引用位置核对，可答的 8 条中修对 7 条。4 条不可答题单独计算安全撤回。

这是一轮小样本、固定证据的审核评测，测量从草稿到终稿的发布行为。未进行独立人工二次复核，项目整体正确率仍需用独立题集测量。

## 真实模型问答验证

另将 Alphabet 合并利润表的公开数值整理为小型研报，导入独立 PostgreSQL/pgvector 实例。用相同问题请求 `/ask/sync` 和 SSE `/ask`。两者均经检索、真实模型生成及真实模型审核，最终正文回答 350,018 百万美元并给出 1 处引用。向量使用 mock 模式，端到端验证与上表的 18 条固定草稿独立。 [Alphabet 原件](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000010/googexhibit991q42024.htm)

## 复现

```powershell
$env:LLM_MODE = 'real'
python -m app.eval.answer_review --cases ./docs/eval/answer-review-real-cases.json
```

保存的题集 SHA-256 见原始结果中的 `cases_sha256`。CLI 输出首轮拦截、严格匹配和延迟。语义口径以逐题原文、终稿及引用位置复核。 [原始结果](answer-review-real-run.json)
