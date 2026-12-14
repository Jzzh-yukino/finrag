# FinRAG 同快照消融总表

仅在同一题库与快照内比较。— 表示该档未运行、存档未采集或指标不适用。历史文件缺少逐策略耗时、无锚定对照和 Token 时不作估算。

## 一、留出集 v2（200 题）

来源为 `holdout_v2_eval_metrics.json`。按可答题各档样本量加权汇总已存档的分档指标，四舍五入可能带来尾差。Recall@5 看来源，证据命中看块内目标值。

语料种子 20261111，Embedding `local`，LLM `real`。

| 检索策略 | 可答题数 | Recall@5 | 证据命中 | MRR | 平均 ms | P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| vector_only | 160 | 73.75% | 70.63% | 0.6726 | — | — |
| keyword_only | 160 | 94.38% | 90.62% | 0.8669 | — | — |
| hybrid | 160 | 93.75% | 92.50% | 0.8575 | — | — |
| rrf_no_anchor | — | — | — | — | — | — |
| rrf | 160 | 85.63% | 82.50% | 0.8161 | — | — |
| rrf_rerank | — | — | — | — | — | — |

逐题计时复用同一批候选，累加各策略用到的向量、关键词、锚定和排序阶段。rrf_no_anchor 省去公司名识别与加权，rrf_rerank 包含重排。

### 端到端问答

可答题实测 160 道。端到端融合配置为 `—`。每题只跑一次问答，不能给每个检索策略单独归因。拒答率按应拒题的 1 − 漏拒率计算。

| 精确 | 简称 | 计算 | 可答题准确率 | 应拒题正确拒答率 | 总准确率 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 97.50% | 95.00% | 100.00% | 96.88% | 100.00% | 97.50% |

| 平均 ms | P50 ms | P95 ms | Prompt Token | Completion Token | 总 Token | LLM 调用 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| — | 742.3 | 1140.7 | — | — | — | — |

### 独立历史参照（800 题）

训练集 `real_eval_800_v3_metrics.json` 仅作背景，不与留出集拼接或计算增益。

语料种子 42，Embedding `local`，LLM `real`。

| 检索策略 | 可答题数 | Recall@5 | 证据命中 | MRR | 平均 ms | P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| vector_only | 700 | 81.86% | 77.43% | 0.7317 | — | — |
| keyword_only | 700 | 97.14% | 94.29% | 0.8764 | — | — |
| hybrid | 700 | 97.14% | 94.00% | 0.9049 | — | — |
| rrf_no_anchor | — | — | — | — | — | — |
| rrf | 700 | 92.00% | 88.00% | 0.8596 | — | — |
| rrf_rerank | — | — | — | — | — | — |

## 二、真实 SEC 120 题生成后答案审核

[FinRAG 真实财报答案审核评测](../docs/eval/answer-review-sec-v1-results.md) · [FinRAG SEC 答案审核回归评测 v2](../docs/eval/answer-review-sec-v2-results.md)

冻结证据和草稿，合并受控与自然组的分子、分母。拦错率和误拦率只看初审，正确交付要求可答题最终正文正确且状态为 done。判分由 Codex 完成，尚无独立人工盲标。

| 校验方案 | 拦错率 | 误拦率 | 正确交付率 | 平均 ms | P50 ms | P95 ms | 审核调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 仅确定性数字及引用校验 v1 | 14/49 (28.6%) | 24/59 (40.7%) | — | 0.268 | 0.175 | 0.810 | — |
| Agent 审核 v1 | 49/49 (100.0%) | 19/59 (32.2%) | 80/102 (78.4%) | 1781.030 | 1703.050 | 3684.200 | 278 |
| 仅确定性数字及引用校验 v2 | 14/49 (28.6%) | 10/59 (16.9%) | — | 0.331 | 0.180 | 1.130 | — |
| Agent 审核 v2 | 49/49 (100.0%) | 3/59 (5.1%) | 102/102 (100.0%) | 1611.150 | 1668.950 | 3260.200 | 248 |

| 校验方案 | 受控拦错 | 自然拦错 | 受控误拦 | 自然误拦 | 受控正确交付 | 自然正确交付 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 仅确定性数字及引用校验 v1 | 13/48 (27.1%) | 1/1 (100.0%) | 0/24 (0.0%) | 24/35 (68.6%) | — | — |
| Agent 审核 v1 | 48/48 (100.0%) | 1/1 (100.0%) | 0/24 (0.0%) | 19/35 (54.3%) | 63/66 (95.5%) | 17/36 (47.2%) |
| 仅确定性数字及引用校验 v2 | 13/48 (27.1%) | 1/1 (100.0%) | 0/24 (0.0%) | 10/35 (28.6%) | — | — |
| Agent 审核 v2 | 48/48 (100.0%) | 1/1 (100.0%) | 0/24 (0.0%) | 3/35 (8.6%) | 66/66 (100.0%) | 36/36 (100.0%) |

两版数字校验规则有变化，分别列基线。确定性校验只判草稿能否发布，未记录独立终稿交付和模型调用。其单题时延取各版 run.json 的 baseline_ms，P95 用最近秩。Agent 指标取各版 adjudication.json 的 metrics，耗时和调用含修订与复审，不含生成草稿。自然组错稿很少，不能外推线上拦错率。

## 三、复跑命令

在仓库根目录用虚拟环境执行。第一条只读本地存档并重建本表。

```powershell
python scripts/build_ablation_summary.py
```

重新评测需隔离的 PostgreSQL/pgvector 评测库，运行器会清空评测语料。下列真实模式需要本地模型和已配置的 LLM 凭据，会产生调用费用。新文件保留历史快照，逐题耗时和用量存入 eval.runs，汇总自动导出。

```powershell
$env:EMBEDDING_MODE = 'local'
$env:LLM_MODE = 'real'
python -m app.eval.runner --holdout 2 `
  --strategies vector_only,keyword_only,hybrid,rrf_no_anchor,rrf,rrf_rerank `
  --output reports/holdout_v2_latest.json
python scripts/build_ablation_summary.py --metrics reports/holdout_v2_latest.json `
  --output reports/ablation_latest.md
```

SEC 复用冻结草稿。重新审核会调用真实模型，新输出需按冻结金标重新判分。

```powershell
python scripts/run_answer_review_benchmark.py review --concurrency 3 `
  --cases docs/eval/answer-review-sec-v1.json `
  --drafts docs/eval/answer-review-sec-v1-drafts.json `
  --output reports/sec_review_latest.json
```
