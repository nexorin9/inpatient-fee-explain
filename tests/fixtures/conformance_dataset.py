"""三路 conformance 的**唯一数据源**：12 笔住院 × 四张表。

同一份数据落成三种形态，三份产物在同一个目录里：

* ``dropfile_12.xlsx`` —— 收费科投递文件（四个 sheet，单行表头）；
* ``oracle_12.sql`` —— HIS Oracle 只读视图的**建表与 INSERT 脚本**；
* ``his_api_12.json`` —— HIS 正式接口的**回放数据**。

三份产物的**字段名与顺序一一对应**（内部中文规范列名 → 视图英文大写列名 →
接口驼峰字段名），**行序也完全一致** —— 这样同一条费用在三条取数路上拿到
**同一个 ``source_row_ref``**，才能逐字段对照（行号口径见
``spec.md``：统一按「表内行序号 + 1」，第 1 行留给表头）。

刻意保持干净的地方：这份 conformance 样例**不含重复表头、不含合并单元格**。
那两类形态（以及重复表头造成的行号漂移）由 ``admission_A.xlsx`` 与任务 6 的
失败路径测试覆盖；conformance 样例要的是「同一行在三路上对得上」，
多一行表头就会让行号错位，那比脏数据更难排查。

刻意保留的脏形态（**三条路必须判得一模一样**，否则就是适配层有 bug）：

* 费用行金额为空 → 「金额为空」；
* 费用行项目名称为空 → 「缺列：项目名称」；
* 执行记录执行时间为空 → 「缺列：执行时间」；
* 病历文书内容为空 → 「缺列：文书内容」；
* 计费方式为空 → 按项目码目录推断（推断标记也必须三路一致）。

跑法：``python tests/fixtures/build_conformance_fixtures.py``（可重复执行，结果一致）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from openpyxl import Workbook

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "conformance"

#: 住院笔数（本轮 conformance 覆盖 12 笔住院）
ADMISSION_COUNT = 12

#: 基准时刻（各住院按索引往后错开）
BASE_TIME = datetime(2026, 3, 12, 8, 0)

#: HIS 项目目录里由扫描件录入产生的生僻字：GB18030 能编码，GBK 不能
RARE_CHAR = "𤭢"

#: 值的三种形态（写产物时按形态转换，解析后必须落回同一个值）
KIND_TEXT = "text"
KIND_NUMBER = "number"
KIND_DATE = "date"


@dataclass(frozen=True)
class ColumnDef:
    """一列的三形态口径。

    * ``canonical`` —— 内部中文规范列名（实体口径）；
    * ``oracle`` —— 只读视图里的英文大写列名；
    * ``api`` —— 正式接口返回的驼峰字段名；
    * ``kind`` —— 值形态（text / number / date），决定怎么写进三种产物；
    * ``filter_only`` —— 只用于定位住院、不落实体（对应视图里的过滤列）。
    """

    canonical: str
    oracle: str
    api: str
    sql_type: str
    kind: str = KIND_TEXT
    filter_only: bool = False


@dataclass(frozen=True)
class TableDef:
    """一张表的三形态口径。"""

    key: str
    label: str
    base_table: str
    view_name: str
    columns: Tuple[ColumnDef, ...]

    @property
    def data_columns(self) -> Tuple[ColumnDef, ...]:
        return tuple(column for column in self.columns if not column.filter_only)

    @property
    def canonical_headers(self) -> Tuple[str, ...]:
        return tuple(column.canonical for column in self.data_columns)

    @property
    def oracle_headers(self) -> Tuple[str, ...]:
        return tuple(column.oracle for column in self.columns)

    @property
    def api_headers(self) -> Tuple[str, ...]:
        return tuple(column.api for column in self.data_columns)


FEE_TABLE = TableDef(
    key="fee",
    label="费用明细",
    base_table="T_FEE_DETAIL",
    view_name="V_FEE_DETAIL",
    columns=(
        ColumnDef("费用行号", "FEE_LINE_ID", "feeLineId", "VARCHAR2(64)"),
        ColumnDef("住院号", "ADMISSION_NO", "admissionNo", "VARCHAR2(64)"),
        ColumnDef("项目编码", "ITEM_CODE", "itemCode", "VARCHAR2(32)"),
        ColumnDef("项目名称", "ITEM_NAME", "itemName", "VARCHAR2(200)"),
        ColumnDef("金额", "AMOUNT", "amount", "NUMBER(12,2)", KIND_NUMBER),
        ColumnDef("计费方式", "CHARGE_TYPE", "chargeType", "VARCHAR2(16)"),
        ColumnDef("发生时间", "OCCURRED_AT", "occurredAt", "DATE", KIND_DATE),
        ColumnDef("费用类别14", "CATEGORY_14", "category14", "VARCHAR2(8)"),
        ColumnDef("医嘱号", "ORDER_NO", "orderNo", "VARCHAR2(64)"),
    ),
)

ORDER_TABLE = TableDef(
    key="order",
    label="医嘱",
    base_table="T_ORDER_INFO",
    view_name="V_ORDER_INFO",
    columns=(
        ColumnDef("医嘱号", "ORDER_NO", "orderNo", "VARCHAR2(64)"),
        ColumnDef("住院号", "ADMISSION_NO", "admissionNo", "VARCHAR2(64)"),
        ColumnDef("项目编码", "ITEM_CODE", "itemCode", "VARCHAR2(32)"),
        ColumnDef("医嘱内容", "ORDER_CONTENT", "orderContent", "VARCHAR2(500)"),
        ColumnDef("开立时间", "ORDER_TIME", "orderTime", "DATE", KIND_DATE),
        ColumnDef("医嘱科室", "ORDER_DEPT", "orderDept", "VARCHAR2(64)"),
        ColumnDef("开立医生", "ORDER_DOCTOR", "orderDoctor", "VARCHAR2(64)"),
        ColumnDef("医嘱状态", "ORDER_STATUS", "orderStatus", "VARCHAR2(16)"),
    ),
)

EXECUTION_TABLE = TableDef(
    key="execution",
    label="护理执行",
    base_table="T_NURSE_EXEC",
    view_name="V_NURSE_EXEC",
    columns=(
        ColumnDef("执行号", "EXECUTION_NO", "executionNo", "VARCHAR2(64)"),
        ColumnDef("医嘱号", "ORDER_NO", "orderNo", "VARCHAR2(64)"),
        ColumnDef("执行时间", "EXEC_TIME", "execTime", "DATE", KIND_DATE),
        ColumnDef("执行护士", "EXEC_NURSE", "execNurse", "VARCHAR2(64)"),
        ColumnDef("执行科室", "EXEC_DEPT", "execDept", "VARCHAR2(64)"),
        ColumnDef("执行结果", "EXEC_RESULT", "execResult", "VARCHAR2(64)"),
        # 护理执行记录本身不带住院号，但视图用它定位住院 —— 只做过滤，不落实体
        ColumnDef("", "ADMISSION_NO", "", "VARCHAR2(64)", filter_only=True),
    ),
)

NOTE_TABLE = TableDef(
    key="note",
    label="病历文书",
    base_table="T_EMR_NOTE",
    view_name="V_EMR_NOTE",
    columns=(
        ColumnDef("文书号", "NOTE_ID", "noteId", "VARCHAR2(64)"),
        ColumnDef("住院号", "ADMISSION_NO", "admissionNo", "VARCHAR2(64)"),
        ColumnDef("文书类型", "NOTE_TYPE", "noteType", "VARCHAR2(64)"),
        ColumnDef("文书内容", "NOTE_CONTENT", "noteContent", "VARCHAR2(2000)"),
        ColumnDef("文书时间", "NOTE_TIME", "noteTime", "DATE", KIND_DATE),
        ColumnDef("作者", "AUTHOR", "author", "VARCHAR2(64)"),
    ),
)

TABLES: Tuple[TableDef, ...] = (FEE_TABLE, ORDER_TABLE, EXECUTION_TABLE, NOTE_TABLE)
TABLES_BY_KEY: Dict[str, TableDef] = {table.key: table for table in TABLES}

#: HIS 项目目录（简化目录：项目码 → 项目名 / 金额 / 计费方式 / 费用类别14 / 医嘱内容 / 执行人）
ITEM_CATALOG: Tuple[Tuple[str, str, str, str, str, str, str], ...] = (
    ("0301001", "静脉输液（含药物配置）", "12.50", "按次", "11", "静脉输液（含药物配置），按次", "张护士"),
    ("0302005", "血常规检查", "25.00", "按次", "08", "血常规检查，按次", "李护士"),
    ("0303009", "一次性注射器", "3.20", "按量", "07", "一次性注射器（低值耗材），按量", "王护士"),
    ("0304002", "床位费", "45.00", "按日", "01", "床位费（普通病房），按日", "赵护士"),
    ("0306001", "雾化吸入", "18.00", "", "09", "雾化吸入，按次", "张护士"),
    ("0307003", "生命体征监测", "6.00", "按日", "12", "生命体征监测，按日", "李护士"),
    ("0308006", "导尿管留置", "30.00", "按日", "10", "导尿管留置，按日", "赵护士"),
    ("0309002", "肌肉注射", "6.50", "按次", "07", "肌肉注射，按次", "王护士"),
    ("0310001", "微量泵泵入", "22.00", "按次", "07", "微量泵泵入，按次", "李护士"),
    ("0311002", "心电监护", "9.00", "按日", "12", "心电监护，按日", "王护士"),
)

#: 病历文书类型（按住院索引轮转）
NOTE_TYPES: Tuple[str, ...] = ("首次病程记录", "日常病程记录", "护理记录")

#: 科室（按住院索引轮转）
DEPTS: Tuple[str, ...] = ("呼吸内科", "消化内科", "心血管内科", "骨科", "神经内科")

#: 医生（按住院索引轮转）
DOCTORS: Tuple[str, ...] = ("陈医生", "刘医生", "孙医生", "周医生")


def admission_no(index: int) -> str:
    """第 ``index`` 笔住院的住院号（1 起算）。"""
    return f"ZY{20260312000 + index}"


def _fmt(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class Dataset:
    """一份 conformance 数据：四张表，每张表一行一个规范字典。"""

    rows: Dict[str, List[Dict[str, Any]]]

    def table(self, key: str) -> List[Dict[str, Any]]:
        return self.rows[key]

    @property
    def admissions(self) -> List[str]:
        seen: List[str] = []
        for row in self.rows["fee"]:
            number = row["住院号"]
            if number not in seen:
                seen.append(number)
        return seen


def build_dataset() -> Dataset:
    """造 12 笔住院 × 四张表的数据（确定性，无随机数）。"""
    fee_rows: List[Dict[str, Any]] = []
    order_rows: List[Dict[str, Any]] = []
    execution_rows: List[Dict[str, Any]] = []
    note_rows: List[Dict[str, Any]] = []

    for index in range(ADMISSION_COUNT):
        number = admission_no(index + 1)
        dept = DEPTS[index % len(DEPTS)]
        doctor = DOCTORS[index % len(DOCTORS)]
        admit = BASE_TIME + timedelta(days=index, hours=1)
        fee_count = 3 + (index % 3)
        order_seq = 0

        for slot in range(fee_count):
            item = ITEM_CATALOG[(index * 3 + slot) % len(ITEM_CATALOG)]
            item_code, item_name, amount, charge_type, category, order_text, nurse = item
            fee_id = f"F{index + 1:02d}{slot + 1:02d}"
            order_id = f"O{index + 1:02d}{slot + 1:02d}"
            occurred = admit + timedelta(hours=slot, minutes=5 * slot)
            order_time = occurred - timedelta(minutes=40)

            # 每 4 笔住院的最后一条费用没有对应医嘱（真实里「无医嘱收费」并不少见）
            has_order = not (index % 4 == 3 and slot == fee_count - 1)

            fee_row = {
                "费用行号": fee_id,
                "住院号": number,
                "项目编码": item_code,
                "项目名称": item_name,
                "金额": amount,
                "计费方式": charge_type,
                "发生时间": _fmt(occurred),
                "费用类别14": category,
                "医嘱号": order_id if has_order else "",
            }
            # 脏形态一：金额为空（三条路都必须判成「金额为空」）
            if index == 2 and slot == fee_count - 1:
                fee_row["金额"] = ""
            # 脏形态二：项目名称为空（三条路都必须判成「缺列：项目名称」）
            if index == 4 and slot == 0:
                fee_row["项目名称"] = ""
            # 生僻字：第 10 笔住院的一条费用行带 GB18030 收录、GBK 收录不了的字
            if index == 9 and slot == 0:
                fee_row["项目名称"] = f"{RARE_CHAR}{item_name}"
            fee_rows.append(fee_row)

            if not has_order:
                continue
            order_seq += 1
            order_rows.append(
                {
                    "医嘱号": order_id,
                    "住院号": number,
                    "项目编码": item_code,
                    "医嘱内容": order_text,
                    "开立时间": _fmt(order_time),
                    "医嘱科室": dept,
                    "开立医生": doctor,
                    # 第 6 笔住院的第一条医嘱已作废（作废医嘱不能当费用依据）
                    "医嘱状态": "作废" if (index == 5 and order_seq == 1) else "已执行",
                }
            )

            exec_id = f"E{index + 1:02d}{order_seq:02d}"
            exec_time = order_time + timedelta(minutes=30)
            # 跨自然日执行：第 2 笔住院的第一条执行落在次日零点后
            if index == 1 and order_seq == 1:
                exec_time = exec_time + timedelta(hours=8)
            exec_row = {
                "执行号": exec_id,
                "医嘱号": order_id,
                # 护理执行记录本身不带住院号，但视图 / 接口用它定位住院
                # （只做过滤，不落实体 —— 与 config/db_views.py 的口径一致）
                "住院号": number,
                "执行时间": _fmt(exec_time),
                "执行护士": nurse,
                "执行科室": dept,
                "执行结果": "已执行",
            }
            # 脏形态三：执行时间为空（三条路都必须判成「缺列：执行时间」）
            if index == 6 and order_seq == 2:
                exec_row["执行时间"] = ""
            execution_rows.append(exec_row)

        note_count = 1 + (index % 2)
        for slot in range(note_count):
            note_type = NOTE_TYPES[(index + slot) % len(NOTE_TYPES)]
            note_id = f"N{index + 1:02d}{slot + 1:02d}"
            note_time = admit + timedelta(hours=slot + 1)
            content = (
                f"患者{index + 1}号床，入院后病情平稳，{note_type}已记录，"
                f"嘱护理按医嘱执行并观察。"
            )
            note_row = {
                "文书号": note_id,
                "住院号": number,
                "文书类型": note_type,
                "文书内容": content,
                "文书时间": _fmt(note_time),
                "作者": doctor,
            }
            # 脏形态四：文书内容为空（三条路都必须判成「缺列：文书内容」）
            if index == 8 and slot == 0:
                note_row["文书内容"] = ""
            note_rows.append(note_row)

    return Dataset(
        rows={
            "fee": fee_rows,
            "order": order_rows,
            "execution": execution_rows,
            "note": note_rows,
        }
    )


# ---------------------------------------------------------------------------
# 形态一：收费科投递文件（xlsx）
# ---------------------------------------------------------------------------


def write_xlsx(dataset: Dataset, path: Path) -> Path:
    """写成投递工作簿（四个 sheet，单行表头，无合并单元格、无重复表头）。"""
    workbook = Workbook()
    workbook.remove(workbook.active)
    for table in TABLES:
        sheet = workbook.create_sheet(table.label)
        sheet.append(list(table.canonical_headers))
        for row in dataset.table(table.key):
            values: List[Any] = []
            for column in table.data_columns:
                raw = row.get(column.canonical, "")
                if column.kind == KIND_DATE:
                    values.append(
                        datetime.strptime(raw, "%Y-%m-%d %H:%M:%S") if raw else None
                    )
                elif column.kind == KIND_NUMBER:
                    values.append(float(raw) if raw not in ("", None) else None)
                else:
                    values.append(raw)
            sheet.append(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


# ---------------------------------------------------------------------------
# 形态二：HIS Oracle 只读视图（建表与 INSERT 脚本）
# ---------------------------------------------------------------------------


def _sql_literal(value: Any, kind: str) -> str:
    """值 → SQL 字面量。文本里的单引号按 Oracle 规矩翻倍。"""
    if value in ("", None):
        return "NULL"
    if kind == KIND_NUMBER:
        return f"{float(value):.2f}"
    if kind == KIND_DATE:
        return f"TO_DATE('{value}', 'YYYY-MM-DD HH24:MI:SS')"
    text = str(value).replace("'", "''")
    return f"'{text}'"


def write_oracle_sql(dataset: Dataset, path: Path) -> Path:
    """写成 Oracle 脚本：建表 + 建视图 + INSERT。

    视图的列顺序与 ``config/db_views.py`` 的列约定**逐字一致** ——
    取数时的列名指纹校验就是拿这里建出来的视图去比的，
    列序一旦漂移，适配层会中止取数并报出实际列名（不会静默返回空集）。
    """
    lines: List[str] = [
        "-- 三路 conformance 样例：HIS Oracle 只读视图的建表与 INSERT 脚本。",
        "-- 与 dropfile_12.xlsx / his_api_12.json 同源：字段名与顺序一一对应，行序一致。",
        "-- 在真实 Oracle 上可直接执行（账号需有 CREATE / INSERT 权限）。",
        "",
    ]
    for table in TABLES:
        lines.append(f"CREATE TABLE {table.base_table} (")
        column_lines = [
            f"    {column.oracle} {column.sql_type}" for column in table.columns
        ]
        lines.append(",\n".join(column_lines))
        lines.append(");")
        lines.append("")
        view_columns = ", ".join(column.oracle for column in table.columns)
        lines.append(
            f"CREATE OR REPLACE VIEW {table.view_name} AS\n"
            f"SELECT {view_columns}\n"
            f"  FROM {table.base_table};"
        )
        lines.append("")

    for table in TABLES:
        insert_columns = ", ".join(column.oracle for column in table.columns)
        for row in dataset.table(table.key):
            values: List[str] = []
            for column in table.columns:
                raw: Any = ""
                if column.filter_only:
                    # 过滤列：执行记录用它定位住院（护理执行本身不带住院号）
                    raw = row.get("住院号", "")
                else:
                    raw = row.get(column.canonical, "")
                values.append(_sql_literal(raw, column.kind))
            lines.append(
                f"INSERT INTO {table.base_table} ({insert_columns}) VALUES "
                f"({', '.join(values)});"
            )
        lines.append("")
    lines.append("COMMIT;")
    lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 形态三：HIS 正式接口（回放数据）
# ---------------------------------------------------------------------------


def _api_value(raw: Any, kind: str) -> Any:
    """规范值 → 接口返回值。接口的时间是 ISO 带时区，金额是字符串。"""
    if raw in ("", None):
        return None
    if kind == KIND_DATE:
        return datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S").isoformat() + "+08:00"
    if kind == KIND_NUMBER:
        return str(raw)
    return raw


def write_his_json(dataset: Dataset, path: Path) -> Path:
    """写成 HIS 正式接口的回放数据（每个端点一批数据行）。"""
    resources: Dict[str, Any] = {}
    for table in TABLES:
        rows: List[Dict[str, Any]] = []
        for row in dataset.table(table.key):
            payload: Dict[str, Any] = {}
            for column in table.data_columns:
                payload[column.api] = _api_value(
                    row.get(column.canonical, ""), column.kind
                )
            if table.key == "execution":
                # 护理执行端点按住院号定位；回放数据里带上住院号，
                # 方便替身按住院号过滤（接口层不会把它落进执行记录实体）
                payload["admissionNo"] = row.get("住院号", "")
            rows.append(payload)
        resources[table.key] = {
            "code": "0",
            "message": "成功",
            "data": {"rows": rows, "total": len(rows)},
        }

    document = {
        "meta": {
            "description": "三路 conformance 样例：HIS 正式接口回放数据（与 xlsx / sql 同源）",
            "admissions": ADMISSION_COUNT,
            "receiptNo": "HIS-RCP-CONFORMANCE-202603120001",
        },
        "resources": resources,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

XLSX_NAME = "dropfile_12.xlsx"
SQL_NAME = "oracle_12.sql"
JSON_NAME = "his_api_12.json"


def build_all(out_dir: Path = OUT_DIR) -> Dict[str, Path]:
    """生成三份同源产物，返回 ``形态 → 路径``。"""
    dataset = build_dataset()
    return {
        "dropfile": write_xlsx(dataset, out_dir / XLSX_NAME),
        "oracle": write_oracle_sql(dataset, out_dir / SQL_NAME),
        "his_api": write_his_json(dataset, out_dir / JSON_NAME),
    }


def main() -> None:
    paths = build_all()
    dataset = build_dataset()
    for name, path in paths.items():
        print(f"已生成 {name}：{path}")
    print(
        f"住院 {ADMISSION_COUNT} 笔 / 费用行 {len(dataset.table('fee'))} / "
        f"医嘱 {len(dataset.table('order'))} / 执行 {len(dataset.table('execution'))} / "
        f"文书 {len(dataset.table('note'))}"
    )


if __name__ == "__main__":
    main()
