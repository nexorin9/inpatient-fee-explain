# 压力集（生成语料 · 不参与判定）

> 这个目录里是**脚本生成的同构语料**：规模、脏形态、性能与演示的输入。
> 它**不是金标准** —— 判定 truth 在 `tests/gold/`（人工标注）。
> 边界与理由见 [`docs/gold-standard.md`](../../docs/gold-standard.md)。

---

## 1. 里面有什么

`synthetic-v1/` 是一次生成（`--scale 1 --seed 20260904`）的产物：

```
synthetic-v1/
├── manifest.json        # 规模 / 脏形态计数 / 逐文件 sha256 / dataset_sha256
├── csv/                 # 10 个投递批次，每批一个目录、四张表各一个 csv
│   ├── batch_001/费用明细.csv 医嘱.csv 护理执行.csv 病历文书.csv
│   └── …
├── xlsx/                # 同样的 10 批，每批一个投递工作簿（四张 sheet）
└── registry/住院登记.csv # 住院起止日与住院天数（R1 / R2 的权威依据）
```

* **csv**：费用明细走 UTF-8，其余三张走 **GB18030**（里面夹着 GBK 编不出来的生僻字）；
  每批的费用明细都带**分页重复表头**，其中一批的病历文书表**缺可选列**。
* **xlsx**：住院号按住院块**合并单元格**，部分时间写成 **Excel 日期序列号**，同样带重复表头。

两种形态读回来的实体数与脏行数**逐条相等** —— 这是语料自身的自洽性检查。

## 2. 怎么用

```python
from pathlib import Path
from inpatient_fee_explain.adapters.dropfile_csv import read_csv_directory
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook

csv_result = read_csv_directory(Path("tests/stress/synthetic-v1/csv/batch_001"))
xlsx_result = read_sample_workbook(Path("tests/stress/synthetic-v1/xlsx/batch_001.xlsx"))
assert csv_result.counts() == xlsx_result.counts()
```

## 3. 重新生成

```bash
python scripts/generate_dataset.py --out tests/stress/synthetic-v1 --scale 1
```

固定种子 → 逐字节可复现：`manifest.json` 里 `files[].sha256` 与 `dataset_sha256`
可以拿来核对，仓库里这份与重新生成的完全一致。

## 4. 纪律

* **不得**用它算 precision / recall / 拒判率 —— 那是 `tests/gold/` 的活；
* **不得**把它写进解释单、审计台账或任何对外产物 —— 它是测试输入，不是业务数据；
* 它的住院号（`ZY20260901xxxx`）是**合成的**，与真实患者无关。
