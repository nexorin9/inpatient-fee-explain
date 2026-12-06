"""取数形态一（下）：收费科投递的 csv。

xlsx 之外，收费科还常把同一批数据导成 csv 投递 —— 从老 HIS 导出的 csv
多半是 **GB18030** 编码（而且里面夹着 GBK 编不出来的生僻字，
用 GBK 解必然炸，用 GB18030 才解得开）。csv 的坑与 xlsx 不一样：

* **编码**：BOM → UTF-8 → GB18030 → GBK 依次探测，解不开就报编码错，
  不猜、不用 ``errors="ignore"`` 悄悄吃掉坏字节；
* **表结构未知**：一份投递目录里四张表分四个 csv，靠表头列名认出是哪张表；
* **列数不齐**：导出脚本按分隔符拼字段，字段里带分隔符时会多出一列；
* **超长字段**：项目名称 / 文书内容偶尔几百字，超过模型字段上限即判脏；
* **标题行**：表头之前常有标题行、制表人行，往下扫最多 6 行找表头。

与 xlsx 共用同一套列约定与实体构造（见 ``adapters/base.py``），
所以同源数据走两条路必须产出逐字段相等的实体 —— 这是任务 17 三路 conformance 的地基。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Sequence

from ..models import StructuralNote, make_dirty_row
from .base import (
    ALL_SPECS,
    AdapterResult,
    DropFileFormatError,
    EncodingError,
    TableSpec,
    build_entity_from_row,
    clean_text,
    detect_encoding,
    detect_header,
    detect_table,
    merge_results,
    row_values,
)

#: csv 单字段上限（默认 128KB 太小，导出脚本偶尔把整段医嘱塞进一格）
csv.field_size_limit(1_000_000)


@dataclass
class CsvDropFileAdapter:
    """投递文件（csv）适配器 —— 端口 ``FeeDataAdapter`` 的实现。"""

    path: Path
    name: str = "dropfile-csv"

    def describe(self) -> str:
        return f"收费科投递文件（csv）：{self.path}"

    def fetch(self) -> AdapterResult:
        return read_csv_file(self.path)


__all__ = [
    "CsvDropFileAdapter",
    "read_csv_directory",
    "read_csv_file",
]


def read_csv_directory(directory: Path) -> AdapterResult:
    """读取目录**顶层**的 csv 投递文件，合并成**一份投递**。

    csv 形态是一张表一个文件（四张表四个 csv），但**一份投递**才是一笔住院的
    全套数据 —— 分开读的话，费用行找不到医嘱与执行记录，归因会全线「未找到依据」。
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise DropFileFormatError(f"投递目录不存在：{directory}")
    results: List[AdapterResult] = []
    for path in sorted(directory.glob("*.csv")):
        if path.name.startswith(("~$", ".")):
            continue
        results.append(read_csv_file(path))
    merged = merge_results(results)
    merged.source = str(directory)
    merged.source_path = directory
    return merged


def read_csv_file(
    path: Path, spec: Optional[TableSpec] = None, *, encoding: Optional[str] = None
) -> AdapterResult:
    """读一份 csv 投递文件，归一成内部结构。

    ``spec`` 给了就直接按该表解析；没给就靠表头列名认出是哪张表。
    """
    path = Path(path)
    if not path.is_file():
        raise DropFileFormatError(f"投递文件不存在：{path}")

    raw = path.read_bytes()
    if encoding is None:
        encoding, reason = detect_encoding(raw)
    else:
        reason = f"调用方指定 {encoding}"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError as exc:
        raise EncodingError(f"投递文件按 {encoding} 解码失败：{exc}") from exc

    result = AdapterResult(source=str(path), source_path=path)
    delimiter = _detect_delimiter(text)
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))

    if spec is None:
        spec, header = detect_table(rows, ALL_SPECS)
    else:
        header = detect_header(rows, spec)
    if not header.rows:
        raise DropFileFormatError(f"csv「{path.name}」没有表头行", sheet=spec.label)
    if header.missing_required:
        raise DropFileFormatError(
            f"csv「{path.name}」缺必需列：{'、'.join(header.missing_required)}",
            sheet=spec.label,
            missing=list(header.missing_required),
        )

    result.add_note(
        StructuralNote(
            sheet=spec.label,
            issue="文件编码",
            detail=f"{path.name}：{reason}；分隔符 {delimiter!r}",
        )
    )
    if header.missing_optional:
        result.add_note(
            StructuralNote(
                sheet=spec.label,
                issue="缺可选列",
                detail=f"{'、'.join(header.missing_optional)}（整表按空值处理，不静默补默认值）",
            )
        )
    if len(header.rows) > 1:
        result.add_note(
            StructuralNote(
                sheet=spec.label,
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
        if not any(clean_text(cell) for cell in row):
            index += 1
            continue
        span = _repeated_header_span(rows, index, header)
        if span:
            result.add_note(
                StructuralNote(
                    sheet=spec.label,
                    issue="重复表头已跳过",
                    detail=f"第 {index + 1} 行与表头一致，按分页导出处理",
                )
            )
            index += span
            continue
        if len(row) != header.width:
            result.add_dirty(
                _ragged_row(spec, index + 1, len(row), header.width, row)
            )
            index += 1
            continue
        values = row_values(row, header.columns)
        ref = f"{spec.label}!{index + 1}"
        entity, dirty = build_entity_from_row(spec, values, ref)
        if entity is not None:
            result.add_entity(spec.entity, entity)
        elif dirty is not None:
            result.add_dirty(dirty)
        index += 1
    return result


def _detect_delimiter(text: str) -> str:
    """猜分隔符：逗号 / 制表符 / 分号（看表头行的出现次数）。"""
    lines = text.splitlines()
    head = lines[0] if lines else ""
    counts = {",": head.count(","), "\t": head.count("\t"), ";": head.count(";")}
    best = max(counts, key=lambda key: counts[key])
    return best if counts[best] > 0 else ","


def _ragged_row(
    spec: TableSpec, line_no: int, actual: int, expected: int, row: Sequence[str]
) -> Any:
    """列数与表头不一致的行：判脏并报行号，不猜哪一列是哪一列。"""
    return make_dirty_row(
        entity=spec.entity,
        reason=f"列数与表头不一致：{actual} 列（表头 {expected} 列）",
        values={"行号": str(line_no), "内容": " | ".join(str(cell) for cell in row)[:120]},
        source_row_ref=f"{spec.label}!{line_no}",
    )


def _repeated_header_span(
    rows: Sequence[Sequence[Any]], index: int, header
) -> int:
    """重复表头占几行（0 表示不是重复表头）。"""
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
