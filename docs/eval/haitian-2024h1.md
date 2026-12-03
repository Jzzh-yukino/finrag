# 海天味业 2024 年半年报取数试点

使用[上交所披露的海天味业 2024 年半年度报告](https://big5.sse.com.cn/site/cht/www.sse.com.cn/disclosure/listedinfo/announcement/c/new/2024-08-30/603288_20240830_FA2R.pdf)和[固定题集](haitian-2024h1.json)。11 道可答题核对合并和母公司利润表中的金额、单位、引用页及适用的跨页表头。两道不可答题分别要求报告未披露的年份，以及用半年报回答全年收入。

| 文字型 PDF 指标 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 可答题完全正确率 | 8/11（72.7%） | 11/11 |
| 已作答题的完全正确率 | 8/8 | 11/11 |
| 不可答题误放率 | 0/2 | 0/2 |

三道漏答来自第 37 页带阿拉伯数字序号的指标。修复后，问答返回该页的归母净利润和少数股东损益，并保留第 36 页的表头引用。第 38 页的母公司研发费用继续引用母公司利润表。另有回归用例验证分页数字递增时仍可正确识别续表，以及直接取数、同比和拒答时清楚标明期间。

阶段目标是**可答题完全正确率至少 90%**，答错和漏答都计入分母。评测额外防止对错误的数值符号和数量级给分。这组题用于定位和验证此次修复，范围覆盖一份文字型 PDF。

同一版本回跑[贵州茅台年报试点](moutai-2025-pilot.md)，6/6 道可答题正确，0/1 道不可答题误放。两个试点使用的都是文字型 PDF。

## 复现

对独立测试数据库和本地 API 使用同一个 `PG_DSN`，设置 `EMBEDDING_MODE=mock` 和 `LLM_MODE=mock`。将源文档保存为 `./disclosures/Haitian-2024H1.pdf`。SHA-256 应为 `0c5f9254bd762bdd9a913d7942a3137372c5819b54c42c99a0ca7985125e0647`。

在 `./disclosures.json` 设置公司名。

```json
{"Haitian-2024H1.pdf": {"company": "海天味业"}}
```

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/haitian-2024h1.json
```

本地 API 如启用鉴权，通过 `FINRAG_EVAL_API_KEY` 提供评测请求使用的 Key。
