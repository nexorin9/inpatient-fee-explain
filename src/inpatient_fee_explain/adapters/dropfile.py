"""取数形态一（上）：收费科投递文件（xlsx）。

真实导出长什么样，这里就按什么样读：

* 四个 sheet（费用明细 / 医嘱 / 护理执行 / 病历文书），前三个必需、第四个可选；
  列名按表头映射，**缺必需列直接报错**，不静默补空；
* **两行合并表头**：第一行分组名横跨多列合并，第二行才是子列名
  （「项目信息」下挂「项目编码」「项目名称」）——按「分组名/子列名」与子列名双路匹配；
* **合并单元格**：住院号跨 3 行合并、项目名称跨 2 行合并都很常见，
  Excel 读进来是「左上角有值、其余为空」，这里铺满整个合并区，别把数据读丢；
* 分页导出会在中间重复一遍表头 —— 认出来跳过，并留一条结构说明；
* 脏行（金额为空、必填列缺值、字段超长）隔离到脏数据区，
  带 HIS 行号与原因，不进索引；
* 发生时间可能是 Excel 日期单元格、文本或日期序列号，三种都认。

同族的 csv 形态在 ``dropfile_csv.py``；两者共用 ``adapters/base.py`` 里的
列约定与实体构造，所以同源数据走两条路产出逐字段相等的实体。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Sequence

from openpyxl import load_workbook

from ..models import StructuralNote
from .base import (
    SHEET_SPECS,
    AdapterResult,
    DropFileFormatError,
    SheetSpec,
    TableSpec,
    build_entity_from_row,
    clean_text,
    detect_header,
    merge_results,
    row_values,
)

#: 兼容旧名：统一内部结构已从 SampleBundle 改名 AdapterResult（不再只服务样例）
SampleBundle = AdapterResult

__all__ = [
    "AdapterResult",
    "DropFileAdapter",
    "DropFileFormatError",
    "SampleBundle",
    "SheetSpec",
    "read_sample_directory",
    "read_sample_workbook",
]


@dataclass
class DropFileAdapter:
    """投递文件（xlsx）适配器 —— 端口 ``FeeDataAdapter`` 的实现。

    归因主路径只认端口，不认形态：换数据源时业务代码一行不改。
    """

    path: Path
    name: str = "dropfile"

    def describe(self) -> str:
        return f"收费科投递文件（xlsx）：{self.path}"

    def fetch(self) -> AdapterResult:
        return read_sample_workbook(self.path)


def read_sample_directory(directory: Path) -> List[AdapterResult]:
    """读取目录**顶层**的投递文件，返回「一份投递一个结果」。

    xlsx：一个工作簿就是一份投递（四张表在一个文件里）；
    csv：一张表一个文件，所以**整个目录的 csv 合并成一份投递** ——
    分开读的话费用行找不到医嘱与执行记录，归因会全线「未找到依据」。
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise DropFileFormatError(f"投递目录不存在：{directory}")
    bundles: List[AdapterResult] = []
    csv_results: List[AdapterResult] = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith(("~$", ".")):
            continue
        if path.suffix.lower() == ".xlsx":
            bundles.append(read_sample_workbook(path))
        elif path.suffix.lower() == ".csv":
            from .dropfile_csv import read_csv_file

            csv_results.append(read_csv_file(path))
    if csv_results:
        merged = merge_results(csv_results)
        merged.source = str(directory)
        merged.source_path = directory
        bundles.append(merged)
    return bundles


def read_sample_workbook(path: Path) -> AdapterResult:
    """读一份投递工作簿，归一成四类实体 + 脏数据区。"""
    path = Path(path)
    if not path.is_file():
        raise DropFileFormatError(f"投递文件不存在：{path}")

    result = AdapterResult(source=str(path), source_path=path)
    # 合并单元格要靠 merged_cells，所以不能用 read_only 模式
    workbook = load_workbook(filename=path, data_only=True, read_only=False)
    try:
        for sheet_name, spec in SHEET_SPECS.items():
            if sheet_name not in workbook.sheetnames:
                if spec.optional_sheet:
                    result.add_note(
                        StructuralNote(
                            sheet=sheet_name,
                            issue="缺可选 sheet",
                            detail="本表缺失，不影响其余表解析",
                        )
                    )
                    continue
                raise DropFileFormatError(
                    f"投递文件缺少 sheet「{sheet_name}」，现有 sheet：{workbook.sheetnames}",
                    sheet=sheet_name,
                )
            _read_sheet(workbook[sheet_name], sheet_name, spec, result)
        for sheet_name in workbook.sheetnames:
            if sheet_name not in SHEET_SPECS:
                result.add_note(
                    StructuralNote(
                        sheet=sheet_name,
                        issue="未识别 sheet 已跳过",
                        detail="本产品只认费用明细 / 医嘱 / 护理执行 / 病历文书四张表",
                    )
                )
    finally:
        workbook.close()
    return result


def _read_sheet(sheet, sheet_name: str, spec: TableSpec, result: AdapterResult) -> None:
    rows = [list(row) for row in sheet.iter_rows(values_only=True)]
    rows = _expand_merged_cells(sheet, rows)

    header = detect_header(rows, spec)
    if not header.rows:
        raise DropFileFormatError(f"sheet「{sheet_name}」没有表头行", sheet=sheet_name)
    if header.missing_required:
        raise DropFileFormatError(
            f"sheet「{sheet_name}」缺必需列：{'、'.join(header.missing_required)}",
            sheet=sheet_name,
            missing=list(header.missing_required),
        )
    if header.missing_optional:
        result.add_note(
            StructuralNote(
                sheet=sheet_name,
                issue="缺可选列",
                detail=f"{'、'.join(header.missing_optional)}（整表按空值处理，不静默补默认值）",
            )
        )
    if len(header.rows) > 1:
        result.add_note(
            StructuralNote(
                sheet=sheet_name,
                issue="合并表头已识别",
                detail=(
                    f"第 {header.rows[0] + 1}–{header.rows[-1] + 1} 行是分组名 + 子列名两行表头，"
                    "按「分组名/子列名」与子列名双路匹配"
                ),
            )
        )

    index = header.data_start
    total = len(rows)
    while index < total:
        row = rows[index]
        if all(cell is None or (isinstance(cell, str) and not cell.strip()) for cell in row):
            index += 1
            continue
        span = _repeated_header_span(rows, index, header)
        if span:
            result.add_note(
                StructuralNote(
                    sheet=sheet_name,
                    issue="重复表头已跳过",
                    detail=f"第 {index + 1} 行与表头一致，按分页导出处理",
                )
            )
            index += span
            continue
        values = row_values(row, header.columns)
        ref = f"{sheet_name}!{index + 1}"
        entity, dirty = build_entity_from_row(spec, values, ref)
        if entity is not None:
            result.add_entity(spec.entity, entity)
        elif dirty is not None:
            result.add_dirty(dirty)
        index += 1


def _expand_merged_cells(sheet, rows: List[List[Any]]) -> List[List[Any]]:
    """把合并单元格的左上角值铺满整个合并区。

    真实导出里合并单元格很常见：住院号跨 3 行合并、项目名称跨 2 行合并。
    Excel 读进来是「左上角有值、其余为空」，不铺开就会把住院号读丢成空值。
    """
    merged = getattr(sheet, "merged_cells", None)
    if merged is None:
        return rows
    for cell_range in merged.ranges:
        min_row = cell_range.min_row - 1
        if min_row >= len(rows):
            continue
        source_row = rows[min_row]
        value = source_row[cell_range.min_col - 1] if cell_range.min_col - 1 < len(source_row) else None
        if value is None:
            continue
        for row_index in range(min_row, min(cell_range.max_row, len(rows))):
            target_row = rows[row_index]
            for col_index in range(cell_range.min_col - 1, min(cell_range.max_col, len(target_row))):
                if target_row[col_index] is None:
                    target_row[col_index] = value
    return rows


def _repeated_header_span(
    rows: Sequence[Sequence[Any]], index: int, header
) -> int:
    """重复表头占几行（0 表示不是重复表头）。

    分页导出会把表头再打一遍；两行合并表头时是**两行**一起重复。
    """
    header_rows = header.rows
    if not header_rows:
        return 0
    row = rows[index]
    first = clean_text(row[0]) if row else ""
    expected_row = rows[header_rows[0]]
    expected = clean_text(expected_row[0]) if expected_row else ""
    if not first or first != expected:
        return 0
    if len(header_rows) == 2 and index + 1 < len(rows):
        second = clean_text(rows[index + 1][0]) if rows[index + 1] else ""
        expected_second_row = rows[header_rows[1]]
        expected_second = clean_text(expected_second_row[0]) if expected_second_row else ""
        if second and second == expected_second:
            return 2
    return 1
