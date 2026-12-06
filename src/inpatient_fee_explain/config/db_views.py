"""HIS Oracle 只读视图的**列约定**与**列名指纹表**（外置，可更新）。

为什么外置：HIS 只读视图的列名会随厂商版本升级漂移 —— 这是真实故障源
（「昨天还好好的，今天一取数就报列名对不上」）。把列约定与指纹放在配置里，
信息科核对后改这一处即可，不必改代码、不必等发版。

**指纹 = 列名按顺序拼起来后的 sha256。顺序也算**：视图把两列调换，
按名字取数就会取错列，这种漂移比改名更隐蔽，所以指纹把顺序算进去。

**列名 → 内部字段的映射**：视图列名是英文大写（``FEE_LINE_ID``），
内部实体用的是中文规范列名（``费用行号``）。映射表写在这里，
适配层只负责把视图的一行翻译成「中文规范列名 → 值」的字典，
实体构造仍复用 ``adapters/base.py`` 的同一套逻辑 ——
这正是三条取数路能产出逐字段相等实体的原因。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

#: 视图列的两种角色：``data`` 进实体字段；``filter`` 只用来定位（不落实体）
ROLE_DATA = "data"
ROLE_FILTER = "filter"


@dataclass(frozen=True)
class ColumnSpec:
    """一列视图列的约定。

    * ``name`` —— 视图里的列名（大写）；
    * ``field`` —— 映射到内部实体的中文规范列名；空串表示**不入实体**
      （例如护理执行视图的 ``ADMISSION_NO`` 只用来定位住院，不落执行记录）。
    """

    name: str
    field: str = ""
    role: str = ROLE_DATA


@dataclass(frozen=True)
class ViewSpec:
    """一张只读视图的列约定。"""

    entity: str
    label: str
    view_name: str
    columns: Tuple[ColumnSpec, ...]
    filter_column: str = "ADMISSION_NO"
    time_column: str = ""
    optional: bool = False

    @property
    def column_names(self) -> Tuple[str, ...]:
        """视图应有的列名（按顺序）。"""
        return tuple(column.name for column in self.columns)

    @property
    def field_index(self) -> Dict[str, int]:
        """中文规范列名 → 列下标（供 ``row_values`` 取值）。"""
        return {
            column.field: index
            for index, column in enumerate(self.columns)
            if column.field and column.role == ROLE_DATA
        }

    @property
    def fingerprint(self) -> str:
        """按列约定算出的指纹（与指纹表应一致）。"""
        return derive_fingerprint(self.column_names)


def derive_fingerprint(column_names: Sequence[str]) -> str:
    """列名序列 → 指纹（sha256，顺序敏感）。"""
    joined = "|".join(str(name).strip().upper() for name in column_names)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 四张只读视图的列约定
# ---------------------------------------------------------------------------

FEE_VIEW = ViewSpec(
    entity="fee",
    label="费用明细",
    view_name="V_FEE_DETAIL",
    columns=(
        ColumnSpec("FEE_LINE_ID", "费用行号"),
        ColumnSpec("ADMISSION_NO", "住院号"),
        ColumnSpec("ITEM_CODE", "项目编码"),
        ColumnSpec("ITEM_NAME", "项目名称"),
        ColumnSpec("AMOUNT", "金额"),
        ColumnSpec("CHARGE_TYPE", "计费方式"),
        ColumnSpec("OCCURRED_AT", "发生时间"),
        ColumnSpec("CATEGORY_14", "费用类别14"),
        ColumnSpec("ORDER_NO", "医嘱号"),
    ),
    filter_column="ADMISSION_NO",
    time_column="OCCURRED_AT",
)

ORDER_VIEW = ViewSpec(
    entity="order",
    label="医嘱",
    view_name="V_ORDER_INFO",
    columns=(
        ColumnSpec("ORDER_NO", "医嘱号"),
        ColumnSpec("ADMISSION_NO", "住院号"),
        ColumnSpec("ITEM_CODE", "项目编码"),
        ColumnSpec("ORDER_CONTENT", "医嘱内容"),
        ColumnSpec("ORDER_TIME", "开立时间"),
        ColumnSpec("ORDER_DEPT", "医嘱科室"),
        ColumnSpec("ORDER_DOCTOR", "开立医生"),
        ColumnSpec("ORDER_STATUS", "医嘱状态"),
    ),
    filter_column="ADMISSION_NO",
    time_column="ORDER_TIME",
)

EXECUTION_VIEW = ViewSpec(
    entity="execution",
    label="护理执行",
    view_name="V_NURSE_EXEC",
    columns=(
        ColumnSpec("EXECUTION_NO", "执行号"),
        ColumnSpec("ORDER_NO", "医嘱号"),
        ColumnSpec("EXEC_TIME", "执行时间"),
        ColumnSpec("EXEC_NURSE", "执行护士"),
        ColumnSpec("EXEC_DEPT", "执行科室"),
        ColumnSpec("EXEC_RESULT", "执行结果"),
        # 护理执行记录本身不带住院号，但视图用它定位住院 —— 只做过滤，不落实体
        ColumnSpec("ADMISSION_NO", "", ROLE_FILTER),
    ),
    filter_column="ADMISSION_NO",
    time_column="EXEC_TIME",
)

NOTE_VIEW = ViewSpec(
    entity="note",
    label="病历文书",
    view_name="V_EMR_NOTE",
    columns=(
        ColumnSpec("NOTE_ID", "文书号"),
        ColumnSpec("ADMISSION_NO", "住院号"),
        ColumnSpec("NOTE_TYPE", "文书类型"),
        ColumnSpec("NOTE_CONTENT", "文书内容"),
        ColumnSpec("NOTE_TIME", "文书时间"),
        ColumnSpec("AUTHOR", "作者"),
    ),
    filter_column="ADMISSION_NO",
    time_column="NOTE_TIME",
    optional=True,
)

#: 视图顺序即取数顺序（费用 → 医嘱 → 执行 → 文书）
VIEW_SPECS: Dict[str, ViewSpec] = {
    "fee": FEE_VIEW,
    "order": ORDER_VIEW,
    "execution": EXECUTION_VIEW,
    "note": NOTE_VIEW,
}

#: 视图读取顺序
VIEW_ORDER: Tuple[str, ...] = ("fee", "order", "execution", "note")

#: **列名指纹表**：视图实际列名（顺序敏感）的 sha256。
#: 与 ``VIEW_SPECS`` 的列约定必须一致 —— 不一致说明有人改了列约定却没更新指纹，
#: ``verify_fingerprints()`` 会把它查出来（doctor 自检与测试都跑这个）。
EXPECTED_FINGERPRINTS: Dict[str, str] = {
    "fee": "6221a7b3efe7fae4f603933d17daf4eed24621523f09e49c80c14a2c8c1125ce",
    "order": "9d3fea826c917aab60ab7f11708548b513d9c4b81e3ac180c12a277e1ee996ef",
    "execution": "7bdcd1b448a0c73ffc791b1c754a1f2adf0fef2ffc9d3b62a7f7c2630110d7e7",
    "note": "259686f98958e9c05629b953eb0a92c2c282c228947479f577e11a0fd24dd100",
}


def fingerprint_of(entity: str) -> str:
    """取某张视图的期望指纹。"""
    return EXPECTED_FINGERPRINTS[entity]


def verify_fingerprints() -> List[str]:
    """核对指纹表与列约定是否自洽。

    返回不一致的说明列表（空列表 = 自洽）。改了列约定忘了更新指纹，
    这里就会报出来 —— 免得「改了一半」的上线把真实漂移掩盖掉。
    """
    problems: List[str] = []
    for entity, spec in VIEW_SPECS.items():
        expected = EXPECTED_FINGERPRINTS.get(entity, "")
        derived = spec.fingerprint
        if not expected:
            problems.append(f"{spec.label}（{spec.view_name}）：指纹表里没有这一条")
        elif expected != derived:
            problems.append(
                f"{spec.label}（{spec.view_name}）：指纹表 {expected[:12]}… "
                f"与列约定算出的 {derived[:12]}… 不一致，请同步更新 EXPECTED_FINGERPRINTS"
            )
    return problems


__all__ = [
    "EXPECTED_FINGERPRINTS",
    "EXECUTION_VIEW",
    "FEE_VIEW",
    "NOTE_VIEW",
    "ORDER_VIEW",
    "ROLE_DATA",
    "ROLE_FILTER",
    "VIEW_ORDER",
    "VIEW_SPECS",
    "ColumnSpec",
    "ViewSpec",
    "derive_fingerprint",
    "fingerprint_of",
    "verify_fingerprints",
]
