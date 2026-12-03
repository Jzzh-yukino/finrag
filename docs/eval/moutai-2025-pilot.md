# 贵州茅台 2025 年报取数试点

使用[上交所披露的贵州茅台 2025 年年度报告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/listedinfo/announcement/c/new/2026-04-17/600519_20260417_9QS4.pdf)和 [7 道人工核对题](moutai-2025-pilot.json)。6 道可答题覆盖合并营业收入、营业总收入、负数财务费用、跨页的营业利润和利润总额，以及母公司营业收入。另有 1 道要求报告未披露年度的反例。

| 文字型 PDF 指标 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 已作答题的完全正确率 | 4/4 | 6/6 |
| 可答题作答率 | 4/6 | 6/6 |
| 不可答题误放率 | 0/1 | 0/1 |

修改前，系统漏读了合并利润表无表头的下一页，导致两道可答题拒答。修改后，第 62 页的答案各自引用该页数值，第 61 页的年度和单位也在表头引用中。第 63 页新起的母公司利润表保留独立口径。判分使用问答接口返回的数值、单位和引用页。本试点的问题用于发现缺陷和验证修复，覆盖一份真实文字型 PDF。

## 复现

准备独立测试数据库与本地 API，两者使用同一个 `PG_DSN`。用 `EMBEDDING_MODE=mock` 和 `LLM_MODE=mock` 可复现判分。将源 PDF 保存为 `./disclosures/Kweichow-Moutai-2025.pdf`。SHA-256 应为 `474905deeaf0f875fc0a1b097a626c0c7852c427faadc5d7fc7816cbf45ea288`。

清单 `./disclosures.json` 使用以下内容，确保问题里的公司名与导入的主体一致。

```json
{"Kweichow-Moutai-2025.pdf": {"company": "贵州茅台"}}
```

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/moutai-2025-pilot.json
```

评测接口若启用鉴权，通过环境变量 `FINRAG_EVAL_API_KEY` 提供对应的 Key。
