"""取数适配层。

三种真实取数形态统一产出同一套内部结构（``AdapterResult``）：

* ``dropfile`` —— 收费科离线投递的 **xlsx**（多 sheet / 合并表头 / 合并单元格 /
  重复表头 / 脏行隔离）；
* ``dropfile_csv`` —— 同一族的 **csv** 形态（GB18030 与 UTF-8 探测 /
  生僻字 / 超长字段 / 列数不齐）；
* ``db_oracle`` —— HIS Oracle 只读视图（凭据走环境变量 + 列名指纹校验）；
* ``his_api`` —— HIS 正式接口（凭据走环境变量 + 回执错误码 + 部分成功 +
  幂等重投）。

端口（``FeeDataAdapter``）、内部结构、列约定与错误契约都在 ``base.py``。
"""

from .base import (
    ALL_SPECS,
    ENTITY_EXECUTION,
    ENTITY_FEE,
    ENTITY_NOTE,
    ENTITY_ORDER,
    ERROR_SPECS,
    EXEC_SPEC,
    FEE_SPEC,
    NOTE_SPEC,
    ORDER_SPEC,
    SHEET_SPECS,
    AdapterResult,
    DropFileFormatError,
    EncodingError,
    ErrorCode,
    ErrorSpec,
    FeeDataAdapter,
    FeeError,
    TableSpec,
    error_spec,
    merge_results,
)
from .conformance import (
    ConformanceReport,
    FieldDifference,
    compare_routes,
    normalize,
    slice_by_admission,
)
from .db_oracle import (
    AuthError,
    ColumnDriftError,
    DbConfig,
    OracleViewAdapter,
)
from .dirty_ledger import (
    DirtyRowLedger,
    assert_dirty_rows_not_indexed,
    dirty_row_keys,
)
from .dropfile import (
    SampleBundle,
    SheetSpec,
    read_sample_directory,
    read_sample_workbook,
)
from .dropfile_csv import read_csv_directory, read_csv_file
from .his_api import (
    HisApiAdapter,
    HisApiAuthError,
    HisApiConfig,
    HisApiError,
    HisApiTimeoutError,
    IdempotencyViolationError,
)

__all__ = [
    "ALL_SPECS",
    "ENTITY_EXECUTION",
    "ENTITY_FEE",
    "ENTITY_NOTE",
    "ENTITY_ORDER",
    "ERROR_SPECS",
    "EXEC_SPEC",
    "FEE_SPEC",
    "NOTE_SPEC",
    "ORDER_SPEC",
    "SHEET_SPECS",
    "AdapterResult",
    "AuthError",
    "ColumnDriftError",
    "ConformanceReport",
    "DbConfig",
    "DirtyRowLedger",
    "DropFileFormatError",
    "EncodingError",
    "ErrorCode",
    "ErrorSpec",
    "FeeDataAdapter",
    "FeeError",
    "FieldDifference",
    "HisApiAdapter",
    "HisApiAuthError",
    "HisApiConfig",
    "HisApiError",
    "HisApiTimeoutError",
    "IdempotencyViolationError",
    "OracleViewAdapter",
    "SampleBundle",
    "SheetSpec",
    "TableSpec",
    "assert_dirty_rows_not_indexed",
    "compare_routes",
    "dirty_row_keys",
    "error_spec",
    "merge_results",
    "normalize",
    "read_csv_directory",
    "read_csv_file",
    "read_sample_directory",
    "read_sample_workbook",
    "slice_by_admission",
]
