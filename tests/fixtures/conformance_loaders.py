"""把三份同源产物读回内存（**只在测试层**）。

* ``oracle_12.sql`` → 解析建表 / 建视图 / INSERT，还原成内存里的四张只读视图；
* ``his_api_12.json`` → 还原成 HIS 正式接口的四个端点批次。

这两个解析器只服务 conformance 测试：它们让 **``.sql`` / ``.json`` 才是
那条路的唯一数据源**，而不是从 Python 字典里直接喂进去 —— 否则「三份产物
字段名与顺序一一对应」就没人核了。

**替身不是最终对接方式**：真实对接形态是 ``oracledb.connect(dsn=…, user=…,
password=…)`` 连院内 HIS 只读视图、以及 ``POST {HIS_API_BASE_URL}{path}``
带 ``Authorization: Bearer`` 与 ``Idempotency-Key`` 头的正式接口；
本文件里的解析器只在 ``tests/`` 里出现。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from conformance_dataset import TABLES_BY_KEY

#: CREATE TABLE <name> ( col TYPE, ... )
_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+([A-Za-z0-9_$#\.]+)\s*\((.*)\)", re.IGNORECASE | re.DOTALL
)
#: CREATE OR REPLACE VIEW <name> AS SELECT <cols> FROM <base>
_CREATE_VIEW = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+([A-Za-z0-9_$#\.]+)\s+AS\s+"
    r"SELECT\s+(.+?)\s+FROM\s+([A-Za-z0-9_$#\.]+)",
    re.IGNORECASE | re.DOTALL,
)
#: INSERT INTO <base> ( <cols> ) VALUES ( <vals> )
_INSERT = re.compile(
    r"INSERT\s+INTO\s+([A-Za-z0-9_$#\.]+)\s*\((.+?)\)\s*VALUES\s*\((.+)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
#: TO_DATE('...', '...')
_TO_DATE = re.compile(r"^TO_DATE\s*\(\s*'([^']*)'\s*,", re.IGNORECASE)


def _strip_comments(sql: str) -> str:
    """去掉 ``--`` 行注释（保留行结构，便于按行排查）。"""
    lines = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _split_statements(sql: str) -> List[str]:
    """按分号切语句（数据里不含分号 —— 写样例时已避开）。"""
    return [
        statement.strip()
        for statement in _strip_comments(sql).split(";")
        if statement.strip()
    ]


def _split_top_level(text: str, separator: str = ",") -> List[str]:
    """按分隔符切分，**不切**引号内与括号内的分隔符。"""
    parts: List[str] = []
    buffer: List[str] = []
    depth = 0
    in_quote = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_quote:
            if char == "'":
                if index + 1 < len(text) and text[index + 1] == "'":
                    buffer.append("''")
                    index += 2
                    continue
                in_quote = False
            buffer.append(char)
        else:
            if char == "'":
                in_quote = True
                buffer.append(char)
            elif char == "(":
                depth += 1
                buffer.append(char)
            elif char == ")":
                depth -= 1
                buffer.append(char)
            elif char == separator and depth == 0:
                parts.append("".join(buffer).strip())
                buffer = []
            else:
                buffer.append(char)
        index += 1
    tail = "".join(buffer).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_value(text: str) -> Any:
    """SQL 字面量 → Python 值。"""
    value = text.strip()
    if not value or value.upper() == "NULL":
        return None
    date_match = _TO_DATE.match(value)
    if date_match:
        return date_match.group(1)
    if value.startswith("'"):
        inner = value[1:]
        if inner.endswith("'"):
            inner = inner[:-1]
        return inner.replace("''", "'")
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        return value


def parse_oracle_script(path: Path) -> Dict[str, Dict[str, Any]]:
    """解析 Oracle 脚本 → ``视图名 → {"columns": [...], "rows": [...]}``。

    视图的列名与列序**取自脚本本身**（不是取自配置表）—— 这样列序一旦漂移，
    取数时的列名指纹校验就会中止并报出实际列名，而不是被替身悄悄补齐。
    """
    sql = Path(path).read_text(encoding="utf-8")
    base_tables: Dict[str, List[str]] = {}
    base_rows: Dict[str, List[Tuple[str, ...]]] = {}
    views: Dict[str, Dict[str, Any]] = {}

    for statement in _split_statements(sql):
        view_match = _CREATE_VIEW.search(statement)
        if view_match:
            view_name = view_match.group(1).upper()
            columns = [
                column.strip().upper()
                for column in _split_top_level(view_match.group(2))
            ]
            views[view_name] = {
                "columns": columns,
                "base": view_match.group(3).upper(),
                "rows": [],
            }
            continue
        table_match = _CREATE_TABLE.search(statement)
        if table_match:
            # 按顶层逗号切 —— ``NUMBER(12,2)`` 里那个逗号不算分隔符
            base_tables[table_match.group(1).upper()] = [
                line.strip().split()[0].upper()
                for line in _split_top_level(table_match.group(2))
                if line.strip()
            ]
            continue
        insert_match = _INSERT.search(statement)
        if insert_match:
            base = insert_match.group(1).upper()
            columns = [
                column.strip().upper()
                for column in _split_top_level(insert_match.group(2))
            ]
            values = [_parse_value(item) for item in _split_top_level(insert_match.group(3))]
            base_rows.setdefault(base, []).append(tuple(values))
            base_tables.setdefault(base, columns)

    for view in views.values():
        base = view["base"]
        columns: List[str] = view["columns"]
        base_columns: List[str] = base_tables.get(base, [])
        rows: List[Tuple[Any, ...]] = []
        for raw_row in base_rows.get(base, []):
            lookup = dict(zip(base_columns, raw_row))
            rows.append(tuple(lookup.get(column) for column in columns))
        view["rows"] = rows
    return views


def load_oracle_views(path: Path) -> Dict[str, Any]:
    """解析脚本 → 替身用的 ``{视图名: FakeView}``。"""
    from fake_oracle import view as make_view

    parsed = parse_oracle_script(path)
    return {
        name: make_view(spec["columns"], spec["rows"])
        for name, spec in parsed.items()
    }


def load_his_datasets(path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """读取回放 JSON → 替身用的 ``{实体种类: 数据行}``。"""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    resources = document.get("resources") or {}
    datasets: Dict[str, List[Dict[str, Any]]] = {}
    for key, table in TABLES_BY_KEY.items():
        resource = resources.get(key) or {}
        data = resource.get("data") or {}
        rows = data.get("rows") or []
        datasets[key] = [dict(row) for row in rows]
    return datasets


__all__ = [
    "load_his_datasets",
    "load_oracle_views",
    "parse_oracle_script",
]
