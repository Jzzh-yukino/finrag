# Alphabet 2024 年第二季度 HTML 取数回归

中期业绩公告并列披露截至 6 月 30 日的单季和年初至今累计，资产负债表把完整日期写在表头同一格。查数时分别核对期间类型、数值、合并口径、单位、原格与表头。 [SEC 业绩公告原件](https://www.sec.gov/Archives/edgar/data/1652044/000165204424000076/googexhibit991q22024.htm)

| 指标 | 修复前基线 | 修复后回归 |
| --- | ---: | ---: |
| 可答题通过 | 0/8 | 8/8 |
| 不可答题误放 | 0/4 | 0/4 |

例如，合并营收的第二季度值为 84,742 百万美元，年初至今累计值为 165,281 百万美元。6 月 30 日的总资产为 414,770 百万美元。使用独立测试库、本地原件和 mock 模型，经 `/ask/sync` 验证。题集在修复前固定，现用于回归。以上结果按答案片段、位置和两层表头判分。 [题集](alphabet-2024-q2-html.json)

## 复现

下载原件 `googexhibit991q22024.htm` 到 `./disclosures`，核对 SHA-256 为 `2448df21eb9b9bfdf1c6794ec38774b1e3c3d703918846ef61d93eb3a9ba6bc2`。以下清单中的财年结日由发行人年报确认。 [2024 年 10-K](https://www.sec.gov/Archives/edgar/data/1652044/000165204425000014/goog-20241231.htm)

```json
{
  "googexhibit991q22024.htm": {
    "company": "Alphabet",
    "fiscal_year_end": "12-31",
    "html_tables": {
      "5": {"currency": "USD"},
      "6": {"currency": "USD"},
      "7": {"currency": "USD"}
    }
  }
}
```

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/alphabet-2024-q2-html.json
```
