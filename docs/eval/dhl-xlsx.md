# DHL 财务工作簿取数评测

使用 DHL 投资者关系网站发布的完整 XLSX。先按原件核对题目、值、单位和单元格，再固定两套各含 12 道可答题与 4 道不可答题的题集。2024 工作簿用于定位并修复问题，2023 工作簿在代码修改完成后首次打分。两份工作簿来自同一发行人。 [2024 工作簿](https://reporting-hub.group.dhl.com/ecomaXL/files/DHL-Group-Statbook-Q4-FY-2024.xlsx) · [2023 工作簿](https://reporting-hub.group.dhl.com/ecomaXL/files/DHL_Group_Statbook_Q4_2023.xlsx)

每次用目录导入原件，通过 `/ask/sync` 提问并锁定原件 ID。可答题要求数字、单位及指定工作表的单元格和表头均正确。可计算题另核对公式和每项操作数。真实表格经过本地解析，嵌入和文本模型使用 mock 配置。2023 年营业利润以当期工作簿的 6,345 百万欧元为准。2024 年报的比较数为重述后的 6,343 百万欧元。 [2023 合并利润表](https://reporting-hub.group.dhl.com/2023-fy/en/consolidated-financial-statements/income-statement/) · [2024 合并利润表](https://reporting-hub.group.dhl.com/2024-fy/en/consolidated-financial-statements/income-statement/)

## 实测结果

| 指标 | 2024 修复前 | 2024 回归复测 | 2023 留出首次评测 |
| --- | ---: | ---: | ---: |
| 可答题完全正确率 | 0/12 | 12/12 | 9/12（75%） |
| 已作答题的完全正确率 | 无作答（0/0） | 12/12 | 9/9 |
| 可答题作答率 | 0/12 | 12/12 | 9/12 |
| 不可答题误放率 | 0/4 | 0/4 | 0/4 |

留出的 3 道可答题均漏答。

| 题目 | 原表证据 | 实测结果 |
| --- | --- | --- |
| 德意志邮政股份公司股东应占净利润 | `P&L!P20`，3,677 百万欧元 | 把“应占”识别为占比计算，提示缺少操作数 |
| 2023 年末总资产 | `Balance Sheet!J21`，66,814 百万欧元 | 未将“年末”的时点查询对应到第四季度末 |
| 第四季度末净债务与 EBITDA 的比值 | `Balance Sheet!J54`，1.6 倍 | 找到单元格，未识别单元格格式中的倍数单位 |

### 2026-12-04 第二轮回归

使用原 SHA-256 对应的两份工作簿重新导入，通过 `/ask/sync` 锁定各自的原件 ID。2023 题集已用于修复上面的三个错例，现作为回归题集。

| 回归样本 | 可答题通过 | 不可答题误放 |
| --- | ---: | ---: |
| DHL 2023 | 12/12（修复前 9/12） | 0/4 |
| DHL 2024 | 12/12 | 0/4 |

三个错例现在分别定位到 `P&L!P20` 的 3,677 百万欧元、`Balance Sheet!J21` 的 66,814 百万欧元和 `Balance Sheet!J54` 的 1.6 倍。本表沿用金额、公式片段和引用位置进行回归判分。新的独立工作簿与完整答案人工复核用于正式验收。

## 复现

每轮在独立测试库中导入一份工作簿。API 与导入命令使用同一个 `PG_DSN`，设置 `EMBEDDING_MODE=mock` 和 `LLM_MODE=mock`。若启用鉴权，通过 `FINRAG_EVAL_API_KEY` 传评测接口密钥。

| 文件 | SHA-256 | 题集 |
| --- | --- | --- |
| `DHL-Group-Statbook-Q4-FY-2024.xlsx` | `def4c65149b03783b91e2edc04dfdf6c8b015ee049e3ad6cea3e693835bb8f19` | [修复用题集](dhl-2024-xlsx.json) |
| `DHL_Group_Statbook_Q4_2023.xlsx` | `221bca3cd2c38266210e1ff2bba53b0b46270ee3dc9985193ff28ee8f9a4d5e5` | [留出题集](dhl-2023-xlsx-holdout.json) |

将所选原件放入 `./disclosures`。清单以对应原件的文件名为键，声明已核实的合并工作表。例如测试 2023 工作簿时使用以下清单。

```json
{
  "DHL_Group_Statbook_Q4_2023.xlsx": {
    "company": "DHL集团",
    "excel_sheets": {
      "P&L": {"scope": "合并"},
      "CF Statement": {"scope": "合并"},
      "Balance Sheet": {"scope": "合并"}
    }
  }
}
```

```powershell
python -m app.rag --directory ./disclosures --manifest ./disclosures.json --reparse
python -m app.eval.disclosure --cases ./docs/eval/dhl-2023-xlsx-holdout.json
```
