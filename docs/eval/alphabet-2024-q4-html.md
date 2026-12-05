# Alphabet 2024 财年及第四季度 HTML 取数回归

原件是 Alphabet 随 Form 8-K 发布的 2024 财年及第四季度财务业绩附件。原始 HTML 的合并利润表和现金流量表同时列出季度和财年。两组列重复使用相同年份。合并资产负债表另按期末日期披露。 [SEC EDGAR 原件](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000010/googexhibit991q42024.htm)

先根据原件固定 10 道可答题和 4 道不可答题，逐题标记期间、口径、金额或每股单位、原格和两层表头位置。随后通过本地目录导入原件并使用 `/ask/sync` 提问。测试库独立，嵌入和文本模型使用 mock 配置。

| 指标 | 修复前基线 | 修复后回归 |
| --- | ---: | ---: |
| 可答题通过 | 0/10 | 10/10 |
| 不可答题误放 | 0/4 | 0/4 |

利润表中，全年的营收是 350,018 百万美元，第四季度是 96,469 百万美元，分别指向同一表内的不同单元格。报告还覆盖美元每股、负数现金流和截至 12 月 31 日的资产余额。回归检查预先记录的答案片段以及原格和表头坐标。用于本轮定位的题集归入回归，正式验收另取新原件并人工复核完整答复。

## 正文归因回归

重新导入同一原件后，分别通过 `/ask/sync` 和 SSE 询问第四季度合并营收增长的原因。代码用本期 96,469 百万美元、上期 86,310 百万美元算出 11.7704%，与公告披露的整数 12% 一致。两个接口引用同一个 `div`，通过 `location.selector` 可在下载的原件中定位。把问题改为全年增长的原因或第四季度下降的原因后，均仅返回可核实的变动及缺证据说明。该验证在本地完成，沿用 mock 模式。 [SEC EDGAR 原件](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000010/googexhibit991q42024.htm)

## 复现

原件名为 `googexhibit991q42024.htm`，SHA-256 为 `8a8453762d96bc290a0441ac46f8e4fcf59e10225dd5a5880dc6ea4ec290100c`。以下导入清单明确声明已确认的三张报表的币种。 [题集](alphabet-2024-q4-html.json)

```json
{
  "googexhibit991q42024.htm": {
    "company": "Alphabet",
    "html_tables": {
      "5": {"currency": "USD"},
      "6": {"currency": "USD"},
      "7": {"currency": "USD"}
    }
  }
}
```

将原件放入 `./disclosures`，让导入命令和本地 API 使用同一个隔离的 `PG_DSN`。

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/alphabet-2024-q4-html.json
```
