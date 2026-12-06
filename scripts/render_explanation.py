#!/usr/bin/env python3
"""渲染一张《住院费用解释单》（离线 demo / 实测截图用）。

跑法：

```bash
python scripts/render_explanation.py --sample tests/fixtures/admission_A.xlsx --out out/
```

做的是**主路径上的真事**：读真实形态投递文件 → 跑五步归因 → 依据卡 →
拼装解释单 → 导出掩码后的 HTML / CSV / PDF。

PDF 需要本机 Chromium（``pip install playwright && playwright install chromium``）；
没有时脚本会跳过 PDF 并说明原因，**不静默少导一个格式**。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rich.console import Console  # noqa: E402
from rich.text import Text  # noqa: E402
from rich.theme import Theme  # noqa: E402

from inpatient_fee_explain.adapters.dropfile import (  # noqa: E402
    DropFileFormatError,
    read_sample_workbook,
)
from inpatient_fee_explain.outbound.explanation import (  # noqa: E402
    FORMAT_CSV,
    FORMAT_HTML,
    FORMAT_PDF,
    PdfRendererUnavailableError,
    assemble_explanation,
    export_explanation,
)
from inpatient_fee_explain.workflow.session import (  # noqa: E402
    AttributionSession,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import AttributionData  # noqa: E402

THEME = Theme({
    "fee.head": "bold",
    "fee.ref": "cyan",
    "fee.ok": "green",
    "fee.warn": "magenta",
    "fee.err": "bold red",
    "fee.muted": "dim cyan",
})


def _load(sample: Path) -> Any:
    if sample.is_file():
        return read_sample_workbook(sample)
    workbooks = sorted(sample.glob("*.xlsx"))
    if not workbooks:
        raise SystemExit(f"目录里没有 xlsx 投递文件：{sample}")
    return read_sample_workbook(workbooks[0])


def _pick_card(cards: List[Dict[str, Any]]) -> Dict[str, Any]:
    """优先挑一条**已绑定**的费用行（有依据才拼得出单据）。"""
    for card in cards:
        if card.get("verdict") == "bound":
            return card
    return cards[0]


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(description="渲染《住院费用解释单》")
    parser.add_argument("--sample", default="tests/fixtures/admission_A.xlsx", help="投递文件")
    parser.add_argument("--out", default="out/explanation", help="导出目录")
    parser.add_argument("--issuer", default="收费员李四", help="出具人（收费员）")
    parser.add_argument("--dept", default="住院收费处", help="科室")
    parser.add_argument("--hospital", default="示例市第一人民医院", help="医院名称")
    parser.add_argument("--formats", default="html,csv,pdf", help="导出格式（逗号分隔）")
    args = parser.parse_args(argv)

    console = Console(theme=THEME, soft_wrap=True)
    sample = Path(args.sample)
    if not sample.exists():
        console.print(f"[fee.err]投递文件不存在：{sample}[/fee.err]")
        return 2

    try:
        bundle = _load(sample)
    except DropFileFormatError as exc:
        console.print(f"[fee.err]投递文件解析失败：{exc}[/fee.err]")
        return 2

    admission_no = bundle.fee_lines[0].admission_no
    data = AttributionData(
        admission_no=admission_no,
        fee_lines=bundle.fee_lines,
        orders=bundle.orders,
        executions=bundle.executions,
        notes=bundle.notes,
    )
    store = WorkflowStore(":memory:")
    session = AttributionSession.create(store, admission_no=admission_no, actor=args.issuer)
    session.run(data)
    cards = session.evidence_card()["cards"]
    card = _pick_card(cards)

    fee_line = next(
        (line for line in bundle.fee_lines if line.fee_line_id == card["fee_line_id"]),
        bundle.fee_lines[0],
    )
    sheet = assemble_explanation(
        admission_no=admission_no,
        fee_line=fee_line,
        card=card,
        patient_name="",
        dept=args.dept,
        hospital=args.hospital,
        issuer=args.issuer,
    )

    console.print(Text.assemble(("住院费用解释单", "fee.head"), (f"　{fee_line.item_name}", "")))
    console.print(
        Text.assemble(
            ("　费用行 ", "fee.muted"),
            (fee_line.source_row_ref, "fee.ref"),
            ("　金额 ", "fee.muted"),
            (f"{fee_line.amount:.2f} 元", ""),
            ("　结论 ", "fee.muted"),
            (sheet.conclusion.kind, "fee.warn" if sheet.conclusion.kind != "explainable" else "fee.ok"),
        )
    )
    if sheet.missing_fields:
        console.print(
            Text.assemble(
                ("　必填项缺失：", "fee.err"),
                ("、".join(sheet.missing_fields), "fee.err"),
            )
        )

    out_dir = Path(args.out)
    formats = [item.strip() for item in str(args.formats).split(",") if item.strip()]
    exported = 0
    for fmt in formats:
        try:
            result = export_explanation(
                sheet, out_dir, fmt=fmt, strict=not sheet.missing_fields, admission_no=admission_no
            )
        except PdfRendererUnavailableError as exc:
            console.print(f"[fee.warn]{fmt.upper()} 跳过：{exc}[/fee.warn]")
            continue
        except Exception as exc:  # noqa: BLE001 - demo 脚本要把原因说出来
            console.print(f"[fee.err]{fmt.upper()} 导出失败：{exc}[/fee.err]")
            continue
        exported += 1
        console.print(
            Text.assemble(
                ("　已导出 ", "fee.ok"),
                (str(result.path), "fee.ref"),
                (f"（{result.bytes_written} 字节）", "fee.muted"),
            )
        )

    if not exported:
        console.print("[fee.err]没有导出任何格式[/fee.err]")
        return 1
    console.print("[fee.muted]住院号与姓名已脱敏，明文不出本系统[/fee.muted]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
