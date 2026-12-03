# 微软 2024 年报 HTML 取数试点

导入完整的微软投资者关系网站年报，评测第 17 张顶层表 `INCOME STATEMENTS`。通过 10-K 审计意见核对合并口径，通过 SEC 的 XBRL 披露核对美元币种。导入时仅为第 17 张表声明已核实的口径和币种。 [微软年报原件](https://www.microsoft.com/investor/reports/ar24/) · [SEC 10-K](https://www.sec.gov/Archives/edgar/data/789019/000095017024087843/msft-20240630.htm) · [SEC 净利润数据](https://data.sec.gov/api/xbrl/companyconcept/CIK0000789019/us-gaap/NetIncomeLoss.json)

12 道可答题逐项核对金额、单位、财年截止日、表号和单元格位置。题集包括括号负数、比较年度、基本与稀释每股收益、加权平均股数，以及收入和成本组下的重名行。4 道不可答题分别指定自然年、缺失年份、母公司口径和错误章节。 [固定题集](msft-2024-html.json)

| HTML 评测指标 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 可答题完全正确率 | 0/12 | 12/12 |
| 已作答题完全正确率 | 无作答（0/0） | 12/12 |
| 不可答题误放率 | 0/4 | 0/4 |

此次评测通过本地导入和 `/ask/sync` 完成，使用 mock 模式。结果达到 90% 的阶段目标，覆盖这份报告的合并利润表。题集参与了缺陷定位，其他发行人和同一报告的其他报表仍需单独评测。

## 复现

将完整 HTML 原件保存为 `./disclosures/MSFT-2024-Annual.html`。本次快照的 SHA-256 为 `2b49e38b25f3bea8634b603ad5db64ba0803f27e27f93cc406884e6990974065`。在 `./disclosures.json` 中声明第 17 张表的口径与币种。

```json
{
  "MSFT-2024-Annual.html": {
    "company": "微软",
    "html_tables": {"17": {"scope": "合并", "currency": "USD"}}
  }
}
```

使用独立测试库，让导入命令和本地 API 指向同一个 `PG_DSN`，设置 `EMBEDDING_MODE=mock` 和 `LLM_MODE=mock`。若启用 API 鉴权，通过 `FINRAG_EVAL_API_KEY` 提供评测密钥。

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/msft-2024-html.json
```
