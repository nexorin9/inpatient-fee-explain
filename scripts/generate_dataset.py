#!/usr/bin/env python3
"""合成数据底座：同构住院语料的本地生成脚本。

为什么要有它
------------
院内脱敏导出本轮拿不到，公开数据集（英文 / ICD 口径）与中国 HIS 的字段口径
也对不上。所以用一份**固定种子 · 可重跑 · 断网可跑**的本地生成脚本，按与
HIS 投递文件**同一套 schema** 产出同构语料，供三处使用：

* **压力集**（``tests/stress/``）：索引、召回、绑定、算子的规模与鲁棒性输入；
* **演示与容量基准**（``data/samples/``）：不入库的运行产物；
* **回归护栏**：同一个 ``--seed`` 重跑，产物**逐字节一致**（``manifest.json``
  里的 ``dataset_sha256`` 与逐文件 sha256 可核）。

红线
----
合成语料**不是金标准**。判定 truth 来自 ``tests/gold/`` 的人工标注；
本脚本的产物只进压力集与演示，**不得**用来宣称准确率。详见
``docs/gold-standard.md``。

跑法::

    # 运行产物（不入库）
    python scripts/generate_dataset.py --out data/samples/synthetic-v1 --scale 1
    # 压力集（入库）
    python scripts/generate_dataset.py --out tests/stress/synthetic-v1 --scale 1

产出的投递文件**就是任务 6 的取数适配层认得的样子**：四张表
（费用明细 / 医嘱 / 护理执行 / 病历文书）、规范中文列名、表结构坏毛病一应俱全。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import socket
import sys
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from random import Random
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

GENERATOR_VERSION = "1.0.0"
DEFAULT_SEED = 20260904
DEFAULT_OUT = Path("data/samples/synthetic-v1")
DEFAULT_SCALE = 1

#: 规模基线（scale=1）：住院笔数
BASE_ADMISSIONS = 200
ADMISSIONS_PER_BATCH = 20

#: 基准时刻（各住院按索引往后错开，模拟半年的出院量）
BASE_TIME = datetime(2026, 3, 12, 8, 0)

#: HIS 项目目录里由扫描件录入产生的生僻字：GB18030 能编码，GBK 不能
RARE_CHAR = "𤭢"

#: 住院号前缀用 ZY（与 HIS 一致），号段与手写样例不重叠
ADMISSION_SERIES = 20260901

#: 四张表的规范列名 —— 与 ``adapters/base.py`` 的 TableSpec 逐字一致
FEE_HEADER = [
    "费用行号",
    "住院号",
    "项目编码",
    "项目名称",
    "金额",
    "计费方式",
    "发生时间",
    "费用类别14",
    "医嘱号",
]
ORDER_HEADER = [
    "医嘱号",
    "住院号",
    "项目编码",
    "医嘱内容",
    "开立时间",
    "医嘱科室",
    "开立医生",
    "医嘱状态",
]
EXEC_HEADER = ["执行号", "医嘱号", "执行时间", "执行护士", "执行科室", "执行结果"]
NOTE_HEADER = ["文书号", "住院号", "文书类型", "文书内容", "文书时间", "作者"]
#: 住院登记（R1 住院期间 / R2 按日天数的权威依据），单独放一个目录，
#: 免得混进四张表的投递目录把 csv 猜表逻辑打乱
REGISTRY_HEADER = ["住院号", "入院时间", "出院时间", "住院天数", "科室", "登记号"]

#: 表 → 规范列名
TABLE_HEADERS: Dict[str, List[str]] = {
    "fee": FEE_HEADER,
    "order": ORDER_HEADER,
    "execution": EXEC_HEADER,
    "note": NOTE_HEADER,
    "registry": REGISTRY_HEADER,
}

#: 表 → 工作簿里的 sheet 名（与 ``adapters/base.py`` 的 TableSpec.label 一致）
SHEET_NAMES: Dict[str, str] = {
    "fee": "费用明细",
    "order": "医嘱",
    "execution": "护理执行",
    "note": "病历文书",
}

#: 表在语料里的固定顺序（canonical sha256 与 manifest 都按这个顺序）
TABLE_ORDER = ("fee", "order", "execution", "note", "registry")

TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# ---------------------------------------------------------------------------
# 语料素材
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """HIS 项目目录里的一项。

    ``category_14`` 只造**码值**，不解释含义 —— 14 类归集口径以
    《医疗保障基金结算清单填写规范》为准，那份字典归任务 11 落。
    """

    code: str
    name: str
    amount: str
    charge_type: str
    category_14: str
    order_content: str
    nurse: str


#: 项目目录（项目码 / 名称 / 标准金额 / 计费方式 / 费用类别14 / 医嘱内容 / 责任护士）
ITEMS: Tuple[Item, ...] = (
    Item("0301001", "静脉输液（含药物配置）", "12.50", "按次", "11", "静脉输液（含药物配置），按次", "张护士"),
    Item("0302005", "血常规检查", "25.00", "按次", "08", "血常规检查，按次", "李护士"),
    Item("0303009", "一次性注射器", "3.20", "按量", "07", "一次性注射器（低值耗材），按量", "王护士"),
    Item("0304002", "床位费", "45.00", "按日", "01", "床位费（普通病房），按日", "赵护士"),
    Item("0305008", "特殊口腔护理", "15.00", "按次", "09", "特殊口腔护理，按次", "张护士"),
    Item("0306001", "雾化吸入", "18.00", "按次", "09", "雾化吸入，按次", "李护士"),
    Item("0307003", "生命体征监测", "6.00", "按日", "12", "生命体征监测，按日", "王护士"),
    Item("0308006", "导尿管留置", "30.00", "按日", "10", "导尿管留置，按日", "赵护士"),
    Item("0309002", "肌肉注射", "6.50", "按次", "07", "肌肉注射，按次", "张护士"),
    Item("0310001", "微量泵泵入", "22.00", "按次", "07", "微量泵泵入，按次", "李护士"),
    Item("0311002", "心电监护", "9.00", "按日", "12", "心电监护，按日", "王护士"),
    Item("0312004", "一级护理", "12.00", "按日", "09", "一级护理，按日", "赵护士"),
    Item("0313006", "血生化检查", "42.00", "按次", "08", "血生化检查，按次", "李护士"),
    Item("0314008", "腹部超声检查", "60.00", "按次", "08", "腹部超声检查，按次", "王护士"),
    Item("0315003", "静脉采血", "8.00", "按次", "07", "静脉采血，按次", "李护士"),
    Item("0316007", "留置针", "12.00", "按量", "07", "留置针（低值耗材），按量", "张护士"),
    Item("0317005", "输液贴", "1.50", "按量", "07", "输液贴（低值耗材），按量", "王护士"),
    Item("0318009", "氧气吸入", "5.00", "按日", "10", "氧气吸入，按日", "赵护士"),
    Item("0319011", "膀胱冲洗", "20.00", "按次", "10", "膀胱冲洗，按次", "李护士"),
    Item("0320004", "术前备皮", "15.00", "按次", "05", "术前备皮，按次", "张护士"),
    Item("0321006", "换药", "25.00", "按次", "05", "换药（普通换药），按次", "王护士"),
    Item("0322008", "拆线", "30.00", "按次", "05", "拆线，按次", "赵护士"),
    Item("0323002", "心电图检查", "20.00", "按次", "08", "心电图检查，按次", "李护士"),
    Item("0324005", "胸部DR摄片", "80.00", "按次", "08", "胸部DR摄片，按次", "王护士"),
    Item("0325007", "一次性吸痰管", "9.00", "按量", "07", "一次性吸痰管（低值耗材），按量", "张护士"),
    Item("0326001", "心电监护（动态）", "35.00", "按日", "12", "动态心电监护，按日", "赵护士"),
    Item("0327003", "血糖监测", "6.00", "按次", "12", "血糖监测，按次", "李护士"),
    Item("0328009", "静脉输液（小儿）", "16.00", "按次", "11", "静脉输液（小儿），按次", "王护士"),
    Item("0329002", "特级护理", "35.00", "按日", "09", "特级护理，按日", "赵护士"),
    Item("0330004", "压疮护理", "18.00", "按次", "09", "压疮护理，按次", "张护士"),
    Item("0331006", "肠内营养", "45.00", "按日", "08", "肠内营养制剂，按日", "李护士"),
    Item("0332008", "血氧饱和度监测", "4.00", "按日", "12", "血氧饱和度监测，按日", "王护士"),
    Item("0333001", "留置导尿包", "26.00", "按量", "10", "留置导尿包（低值耗材），按量", "赵护士"),
    Item("0334003", "牵引治疗", "55.00", "按日", "05", "牵引治疗，按日", "张护士"),
    Item("0335005", "中药熏蒸", "28.00", "按次", "05", "中药熏蒸，按次", "李护士"),
)

#: 反复出现的高频项目（真实住院里「输液打了好几次」是常态）。
#: 全部取按次项目 —— 按日项目重复出现会被误读成「按日多计一天」。
COMMON_ITEMS: Tuple[Item, ...] = (
    Item("0301001", "静脉输液（含药物配置）", "12.50", "按次", "11", "静脉输液（含药物配置），按次", "张护士"),
    Item("0309002", "肌肉注射", "6.50", "按次", "07", "肌肉注射，按次", "张护士"),
    Item("0306001", "雾化吸入", "18.00", "按次", "09", "雾化吸入，按次", "李护士"),
    Item("0302005", "血常规检查", "25.00", "按次", "08", "血常规检查，按次", "李护士"),
    Item("0305008", "特殊口腔护理", "15.00", "按次", "09", "特殊口腔护理，按次", "李护士"),
)

#: 「无医嘱收费」专用项目：整份语料里每个住院只出现一次，
#: 保证这笔费用在本次住院里找不到任何医嘱依据
LONELY_ITEM = Item(
    "0399001", "新生儿蓝光治疗", "60.00", "按次", "09", "新生儿蓝光治疗，按次", "李护士"
)

DEPTS: Tuple[str, ...] = (
    "呼吸内科",
    "消化内科",
    "心血管内科",
    "骨科",
    "神经内科",
    "普外科",
    "泌尿外科",
    "内分泌科",
)

DOCTORS: Tuple[str, ...] = ("陈医生", "刘医生", "孙医生", "周医生", "吴医生", "郑医生")

NOTE_TYPES: Tuple[str, ...] = (
    "首次病程记录",
    "日常病程记录",
    "护理记录",
    "医患沟通记录",
    "会诊记录",
)

#: 住院级「脏形态」排期：第 i 笔住院（1 起算）当 i % modulus == 0 时挨一次。
#: 用取模而不是随机，是为了让脏形态计数**可预期**（测试要断言具体条数）。
SHAPE_SCHEDULE: Tuple[Tuple[str, int], ...] = (
    ("no_order", 5),
    ("cross_day", 7),
    ("ambiguous", 9),
    ("per_day_over", 11),
    ("empty_amount", 13),
    ("missing_item_name", 17),
    ("overlong_field", 19),
    ("rare_char", 23),
    ("void_order", 29),
    ("outside_stay", 31),
    ("empty_exec_time", 37),
    ("empty_note_content", 41),
    ("empty_charge_type", 43),
)

#: 批次级脏形态（按批号取模，0 起算）：缺可选列
#:
#: 「标题行」这种形态故意**不做**进语料：表头前多一行标题时，取数适配层会
#: 把它当成两行合并表头（分组名 + 子列名），于是分页重复表头的比对基准
#: 落在标题行上、跳不过去 —— 语料里留它只会制造与业务无关的噪声。
BATCH_SHAPES: Dict[int, Tuple[str, ...]] = {
    1: ("missing_optional_column",),
}

#: 所有批次都带「分页导出重复表头」—— 真实导出每翻一页都会把表头再打一遍
ALWAYS_BATCH_SHAPES: Tuple[str, ...] = ("repeated_header",)


# ---------------------------------------------------------------------------
# 断网守卫
# ---------------------------------------------------------------------------


class OfflineViolation(RuntimeError):
    """生成期间试图联网 —— 本脚本不联网，出现即视为 bug。"""


class OfflineGuard:
    """断网守卫：生成期间把 socket 连接全部拦掉。

    「不联网」不能只靠一句承诺 —— 这里直接把 ``connect`` 换成会抛错的桩，
    脚本还能跑完，就说明它**真的没走网络**。断网环境下重跑结果逐字节一致。
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._saved: List[Tuple[Any, str, Any]] = []

    def __enter__(self) -> "OfflineGuard":
        if not self.enabled:
            return self
        self._saved = [
            (socket.socket, "connect", socket.socket.connect),
            (socket.socket, "connect_ex", socket.socket.connect_ex),
            (socket, "create_connection", socket.create_connection),
        ]

        def _blocked(*_args: Any, **_kwargs: Any):
            raise OfflineViolation("生成脚本不得联网：断网守卫已拦截 socket 连接")

        socket.socket.connect = _blocked  # type: ignore[method-assign]
        socket.socket.connect_ex = _blocked  # type: ignore[method-assign]
        socket.create_connection = _blocked  # type: ignore[assignment]
        return self

    def __exit__(self, *_exc: Any) -> None:
        if not self.enabled:
            return
        for owner, name, original in self._saved:
            setattr(owner, name, original)
        self._saved = []


# ---------------------------------------------------------------------------
# 语料生成
# ---------------------------------------------------------------------------


@dataclass
class Admission:
    """一笔住院：四张表 + 住院登记。"""

    index: int
    admission_no: str
    dept: str
    doctor: str
    admit_time: datetime
    discharge_time: datetime
    stay_days: int
    shapes: Tuple[str, ...] = ()
    fee: List[Dict[str, str]] = field(default_factory=list)
    order: List[Dict[str, str]] = field(default_factory=list)
    execution: List[Dict[str, str]] = field(default_factory=list)
    note: List[Dict[str, str]] = field(default_factory=list)
    registry: Dict[str, str] = field(default_factory=dict)


def admission_no(index: int) -> str:
    """第 ``index`` 笔住院的住院号（1 起算）。"""
    return f"ZY{ADMISSION_SERIES}{index:04d}"


def shapes_for(index: int) -> Tuple[str, ...]:
    """这一笔住院挨哪几种脏形态（按取模排期，可预期）。"""
    return tuple(name for name, modulus in SHAPE_SCHEDULE if index % modulus == 0)


def _fmt(moment: datetime) -> str:
    return moment.strftime(TIME_FORMAT)


def _vary_amount(base: str, rng: Random) -> str:
    """金额在标准价上下浮动（两位小数，字符串形态，避免浮点噪声）。"""
    value = Decimal(base) * Decimal(str(round(rng.uniform(0.9, 1.25), 2)))
    return f"{value.quantize(Decimal('0.01'))}"


def build_admission(index: int, rng: Random) -> Admission:
    """造一笔住院：基础四张表 + 该笔挨到的脏形态。"""
    number = admission_no(index)
    dept = DEPTS[index % len(DEPTS)]
    doctor = DOCTORS[index % len(DOCTORS)]
    shapes = shapes_for(index)
    stay_days = 3 + (index % 10)
    admit = BASE_TIME + timedelta(days=index, hours=index % 24)
    discharge = admit + timedelta(days=stay_days, hours=6)

    admission = Admission(
        index=index,
        admission_no=number,
        dept=dept,
        doctor=doctor,
        admit_time=admit,
        discharge_time=discharge,
        stay_days=stay_days,
        shapes=shapes,
    )

    fee_count = 15 + rng.randint(0, 4)
    order_seq = 0
    exec_seq = 0

    for slot in range(fee_count):
        # 每 5 行里有一行取「高频项目」：同一住院里同一项目出现多次是常态，
        # 归因时得靠医嘱号与时间窗把它们分开（这正是绑定内核要过的关）。
        if slot % 5 == 4:
            item = COMMON_ITEMS[(index + slot // 10) % len(COMMON_ITEMS)]
        else:
            item = ITEMS[(index * 7 + slot * 3) % len(ITEMS)]
        occurred = admit + timedelta(
            hours=rng.randint(0, stay_days * 24 - 1),
            minutes=rng.choice((0, 5, 15, 30, 45)),
        )
        order_no = f"O{index:04d}{order_seq + 1:04d}"
        order_time = occurred - timedelta(minutes=rng.randint(20, 120))
        order_seq += 1
        exec_seq += 1

        admission.fee.append(
            {
                "费用行号": f"F{index:04d}{slot + 1:04d}",
                "住院号": number,
                "项目编码": item.code,
                "项目名称": item.name,
                "金额": _vary_amount(item.amount, rng),
                "计费方式": item.charge_type,
                "发生时间": _fmt(occurred),
                "费用类别14": item.category_14,
                "医嘱号": order_no,
            }
        )
        admission.order.append(
            {
                "医嘱号": order_no,
                "住院号": number,
                "项目编码": item.code,
                "医嘱内容": item.order_content,
                "开立时间": _fmt(order_time),
                "医嘱科室": dept,
                "开立医生": doctor,
                "医嘱状态": "已执行",
            }
        )
        admission.execution.append(
            {
                "执行号": f"E{index:04d}{exec_seq:04d}",
                "医嘱号": order_no,
                "执行时间": _fmt(order_time + timedelta(minutes=rng.randint(20, 180))),
                "执行护士": item.nurse,
                "执行科室": dept,
                "执行结果": "已执行",
            }
        )

    for slot in range(2 + rng.randint(0, 1)):
        note_type = NOTE_TYPES[(index + slot) % len(NOTE_TYPES)]
        admission.note.append(
            {
                "文书号": f"N{index:04d}{slot + 1:03d}",
                "住院号": number,
                "文书类型": note_type,
                "文书内容": (
                    f"患者{index}号床，入院后病情平稳，{note_type}已记录，"
                    "嘱护理按医嘱执行并观察。"
                ),
                "文书时间": _fmt(admit + timedelta(hours=slot + 1)),
                "作者": doctor,
            }
        )

    admission.registry = {
        "住院号": number,
        "入院时间": _fmt(admit),
        "出院时间": _fmt(discharge),
        "住院天数": str(stay_days),
        "科室": dept,
        "登记号": f"RY{index:06d}",
    }

    _apply_shapes(admission, rng)
    return admission


def _apply_shapes(admission: Admission, rng: Random) -> None:
    """把这笔住院挨到的脏形态落到具体行上。"""
    fees = admission.fee
    orders = admission.order
    executions = admission.execution
    notes = admission.note
    if not fees:
        return

    position = {name: number for number, (name, _) in enumerate(SHAPE_SCHEDULE)}

    def fee_slot(offset: int) -> int:
        return (offset * 3 + 1) % len(fees)

    def order_slot(offset: int) -> int:
        return (offset * 5 + 2) % len(orders)

    def exec_slot(offset: int) -> int:
        return (offset * 7 + 3) % len(executions)

    for name in admission.shapes:
        offset = position.get(name, 0)
        if name == "no_order":
            # 无医嘱收费：费用行不挂医嘱，对应医嘱与执行记录一并撤掉。
            # 项目码换成**只此一笔**的专项目录项，保证这笔费用在本次住院里
            # 真的找不到任何医嘱依据（R5「无依据」），而不是「同项目还有别的医嘱」。
            target = fee_slot(offset)
            order_no = fees[target]["医嘱号"]
            fees[target]["医嘱号"] = ""
            fees[target]["项目编码"] = LONELY_ITEM.code
            fees[target]["项目名称"] = LONELY_ITEM.name
            fees[target]["金额"] = LONELY_ITEM.amount
            orders[:] = [row for row in orders if row["医嘱号"] != order_no]
            executions[:] = [row for row in executions if row["医嘱号"] != order_no]
        elif name == "ambiguous":
            # 同一项目两条医嘱 → 归因多解，必须列候选而不是自动取第一条
            target = fee_slot(offset)
            source = fees[target]
            twin_no = f"O{admission.index:04d}9{target + 1:03d}"
            source_order = orders[order_slot(offset)] if orders else None
            orders.append(
                {
                    "医嘱号": twin_no,
                    "住院号": admission.admission_no,
                    "项目编码": source["项目编码"],
                    "医嘱内容": source_order["医嘱内容"]
                    if source_order
                    else source["项目名称"],
                    "开立时间": source_order["开立时间"]
                    if source_order
                    else source["发生时间"],
                    "医嘱科室": admission.dept,
                    "开立医生": admission.doctor,
                    "医嘱状态": "已执行",
                }
            )
            source["医嘱号"] = ""
        elif name == "cross_day":
            # 跨自然日执行：开立在夜里，执行落在次日零点后
            if not orders:
                continue
            opened = orders[order_slot(offset)]["开立时间"]
            order_time = datetime.strptime(opened, TIME_FORMAT)
            crossed = _fmt(order_time.replace(hour=23, minute=40) + timedelta(minutes=40))
            for row in executions:
                if row["医嘱号"] == orders[order_slot(offset)]["医嘱号"]:
                    row["执行时间"] = crossed
                    break
        elif name == "per_day_over":
            # 按日计费多算一天：把这一行改成按日项目（床位费），
            # 再按住院天数 +1 天计 —— 触发 R2「按日计费天数 > 实际住院天数」
            target = fee_slot(offset)
            source = fees[target]
            source["项目编码"] = "0304002"
            source["项目名称"] = "床位费"
            source["计费方式"] = "按日"
            source["金额"] = "45.00"
            for order_row in orders:
                if order_row["医嘱号"] == source["医嘱号"]:
                    order_row["项目编码"] = "0304002"
                    order_row["医嘱内容"] = "床位费（普通病房），按日"
                    break
            for extra in range(1, admission.stay_days + 1):
                fees.append(
                    {
                        **source,
                        "费用行号": f"{source['费用行号']}D{extra:02d}",
                        "发生时间": _fmt(
                            admission.admit_time + timedelta(days=extra, hours=1)
                        ),
                    }
                )
        elif name == "empty_amount":
            fees[fee_slot(offset)]["金额"] = ""
        elif name == "missing_item_name":
            fees[fee_slot(offset)]["项目名称"] = ""
        elif name == "overlong_field":
            # 超长字段：项目名超 200 字、文书内容超 4000 字，两条都判脏
            fees[fee_slot(offset)]["项目名称"] = "超长项目名称" + "长" * 230
            if notes:
                notes[0]["文书内容"] = "超长文书内容" + "详" * 4200
        elif name == "rare_char":
            fees[fee_slot(offset)]["项目名称"] = (
                RARE_CHAR + fees[fee_slot(offset)]["项目名称"]
            )
            if notes:
                notes[-1]["文书内容"] = RARE_CHAR + notes[-1]["文书内容"]
        elif name == "void_order":
            if orders:
                orders[order_slot(offset)]["医嘱状态"] = "作废"
        elif name == "outside_stay":
            # 费用日期不在住院期间（出院之后）
            fees[fee_slot(offset)]["发生时间"] = _fmt(
                admission.discharge_time + timedelta(hours=6)
            )
        elif name == "empty_exec_time":
            if executions:
                executions[exec_slot(offset)]["执行时间"] = ""
        elif name == "empty_note_content":
            if notes:
                notes[0]["文书内容"] = ""
        elif name == "empty_charge_type":
            # 计费方式为空 → 按项目码目录推断（目录覆盖得到时标「推断」）
            target = fee_slot(offset)
            fees[target]["项目编码"] = "0306001"
            fees[target]["项目名称"] = "雾化吸入"
            fees[target]["计费方式"] = ""


def build_corpus(seed: int, scale: int) -> List[Admission]:
    """造整份语料（确定性：同一个 seed + scale 必得同一份）。"""
    rng = Random(seed)
    return [
        build_admission(index, rng) for index in range(1, BASE_ADMISSIONS * scale + 1)
    ]


# ---------------------------------------------------------------------------
# 语料统计
# ---------------------------------------------------------------------------


def collect_rows(admissions: Sequence[Admission]) -> Dict[str, List[Dict[str, str]]]:
    """把住院列表摊平成五张表。"""
    rows: Dict[str, List[Dict[str, str]]] = {name: [] for name in TABLE_ORDER}
    for admission in admissions:
        rows["fee"].extend(admission.fee)
        rows["order"].extend(admission.order)
        rows["execution"].extend(admission.execution)
        rows["note"].extend(admission.note)
        rows["registry"].append(admission.registry)
    return rows


def scheduled_shapes(admissions: Sequence[Admission]) -> Dict[str, int]:
    """排期命中的脏形态计数（生成侧口径，精确可预期）。"""
    counter: Counter = Counter()
    for admission in admissions:
        counter.update(admission.shapes)
    return {name: counter.get(name, 0) for name, _ in SHAPE_SCHEDULE}


def observed_shapes(rows: Dict[str, List[Dict[str, str]]]) -> Dict[str, int]:
    """在摊平后的行上**实测**出来的脏形态计数（数据侧口径）。

    两者对不上时以实测为准 —— 实测才反映「这批数据读进去会怎样」。
    """
    fee = rows["fee"]
    order = rows["order"]
    execution = rows["execution"]
    note = rows["note"]

    stay_days = {row["住院号"]: int(row["住院天数"] or 0) for row in rows["registry"]}
    orders_by_admission: Dict[str, Dict[str, int]] = {}
    for row in order:
        bucket = orders_by_admission.setdefault(row["住院号"], {})
        bucket[row["项目编码"]] = bucket.get(row["项目编码"], 0) + 1

    per_day_counter: Dict[Tuple[str, str], int] = {}
    for row in fee:
        if row["计费方式"] != "按日" or not row["金额"]:
            continue
        key = (row["住院号"], row["项目编码"])
        per_day_counter[key] = per_day_counter.get(key, 0) + 1

    order_time = {row["医嘱号"]: row["开立时间"] for row in order}
    cross_day = 0
    for row in execution:
        opened = order_time.get(row["医嘱号"])
        if opened and row["执行时间"] and opened[:10] != row["执行时间"][:10]:
            cross_day += 1

    ambiguous = 0
    without_order = 0
    multi_order = 0
    for row in fee:
        bucket = orders_by_admission.get(row["住院号"], {})
        candidates = bucket.get(row["项目编码"], 0)
        if candidates > 1:
            multi_order += 1
            # 「没挂医嘱 + 同一项目有多条医嘱」才是真的多解；
            # 挂了医嘱号的同项目多条医嘱靠时间窗就能分开，不算歧义。
            if not row["医嘱号"]:
                ambiguous += 1
        elif candidates == 0 and not row["医嘱号"]:
            without_order += 1

    over_billing = 0
    for (admission_number, _item_code), count in per_day_counter.items():
        if count > stay_days.get(admission_number, 0):
            over_billing += 1

    return {
        "empty_amount": sum(1 for row in fee if not row["金额"]),
        "missing_item_name": sum(1 for row in fee if not row["项目名称"]),
        "overlong_item_name": sum(1 for row in fee if len(row["项目名称"]) > 200),
        "overlong_note_segment": sum(1 for row in note if len(row["文书内容"]) > 4000),
        "rare_char": sum(1 for row in fee if RARE_CHAR in row["项目名称"])
        + sum(1 for row in note if RARE_CHAR in row["文书内容"]),
        "empty_charge_type": sum(1 for row in fee if not row["计费方式"]),
        "no_order": without_order,
        "void_order": sum(1 for row in order if row["医嘱状态"] == "作废"),
        "empty_exec_time": sum(1 for row in execution if not row["执行时间"]),
        "empty_note_content": sum(1 for row in note if not row["文书内容"]),
        "cross_day_executions": cross_day,
        "ambiguous_candidate_fee_lines": ambiguous,
        "same_item_multi_order": multi_order,
        "per_day_over_billing": over_billing,
    }


def corpus_digest(rows: Dict[str, List[Dict[str, str]]]) -> str:
    """语料内容的 canonical sha256（与落盘形态无关，只看数据本身）。"""
    digest = hashlib.sha256()
    for table in TABLE_ORDER:
        digest.update(table.encode("utf-8"))
        digest.update(b"\n")
        for row in rows[table]:
            payload = json.dumps(
                row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            digest.update(payload.encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 落盘：csv
# ---------------------------------------------------------------------------

#: 各张表的 csv 编码 —— 费用明细走 UTF-8，其余三张走 GB18030，
#: 好让取数适配层的编码探测两条路都走到（GB18030 里夹着 GBK 编不出来的生僻字）
CSV_ENCODINGS: Dict[str, str] = {
    "fee": "utf-8",
    "order": "gb18030",
    "execution": "gb18030",
    "note": "gb18030",
    "registry": "utf-8",
}

CSV_TABLE_FILES: Dict[str, str] = {
    "fee": "费用明细.csv",
    "order": "医嘱.csv",
    "execution": "护理执行.csv",
    "note": "病历文书.csv",
    "registry": "住院登记.csv",
}


def _csv_text(
    table: str,
    rows: Sequence[Dict[str, str]],
    *,
    drop_author: bool = False,
    repeated_header: bool = False,
) -> str:
    """一张表的 csv 文本（不含编码）。"""
    header = list(TABLE_HEADERS[table])
    if table == "note" and drop_author:
        header = [name for name in header if name != "作者"]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    for position, row in enumerate(rows):
        writer.writerow([row.get(name, "") for name in header])
        if repeated_header and table == "fee" and position == len(rows) // 2:
            # 分页导出：翻页时把表头又打了一遍
            writer.writerow(list(header))
    return buffer.getvalue()


def _write_csv(
    path: Path,
    table: str,
    rows: Sequence[Dict[str, str]],
    *,
    drop_author: bool = False,
    repeated_header: bool = False,
) -> Dict[str, Any]:
    """写一张 csv，返回文件元信息（sha256 / 行数 / 编码）。"""
    text = _csv_text(
        table,
        rows,
        drop_author=drop_author,
        repeated_header=repeated_header,
    )
    encoding = CSV_ENCODINGS[table]
    try:
        payload = text.encode(encoding)
    except UnicodeEncodeError as exc:  # pragma: no cover - 生成期自检
        raise SystemExit(f"csv 编码 {encoding} 写不下：{exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return {
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "encoding": encoding,
        "rows": len(rows),
    }


# ---------------------------------------------------------------------------
# 落盘：xlsx（逐字节可复现）
# ---------------------------------------------------------------------------

EXCEL_EPOCH = datetime(1899, 12, 30)
_FIXED_ZIP_TIME = (2026, 3, 12, 0, 0, 0)
_FIXED_MODIFIED = "2026-03-12T00:00:00Z"
_MODIFIED_RE = re.compile(rb"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)")


def _excel_serial(moment: datetime) -> float:
    return (moment - EXCEL_EPOCH).total_seconds() / 86400.0


def _deterministic_xlsx(workbook) -> bytes:
    """把工作簿存成**逐字节可复现**的 xlsx。

    openpyxl 存盘时会写「当前时间」（docProps/core.xml 的 modified），
    zip 条目也带写入时刻 —— 两者都会让两次运行产出不同字节。
    这里把 modified 钉死、zip 时间戳钉死，产物才能逐字节复现。
    """
    workbook.properties.created = datetime(2026, 3, 12)
    workbook.properties.creator = "inpatient-fee-explain"
    buffer = io.BytesIO()
    workbook.save(buffer)
    source = zipfile.ZipFile(io.BytesIO(buffer.getvalue()))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "docProps/core.xml":
                data = _MODIFIED_RE.sub(
                    rb"\g<1>" + _FIXED_MODIFIED.encode("ascii") + rb"\g<2>", data
                )
            info = zipfile.ZipInfo(name, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            target.writestr(info, data)
    return output.getvalue()


def _write_xlsx(
    path: Path, tables: Dict[str, List[Dict[str, str]]], *, repeated_header: bool = True
) -> Dict[str, Any]:
    """写一批投递的工作簿：四张表 + 住院号合并单元格 + Excel 序列号时间 + 重复表头。"""
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    total_rows = 0
    for table in ("fee", "order", "execution", "note"):
        sheet = workbook.create_sheet(SHEET_NAMES[table])
        header = TABLE_HEADERS[table]
        sheet.append(list(header))
        rows = tables[table]
        total_rows += len(rows)
        # 先把整张表的值排好（含重复表头行），再按**最终行号**算合并单元格，
        # 否则中间插一行重复表头会把后面的合并区间全部推偏。
        sheet_rows: List[Tuple[List[Any], str]] = []
        for position, row in enumerate(rows):
            values: List[Any] = []
            for name in header:
                raw = row.get(name, "")
                if name in ("发生时间", "开立时间", "执行时间", "文书时间"):
                    moment = datetime.strptime(raw, TIME_FORMAT) if raw else None
                    if moment is not None and position % 7 == 3:
                        values.append(_excel_serial(moment))  # 部分导出把时间写成数字
                    else:
                        values.append(moment)
                elif name == "金额":
                    values.append(float(raw) if raw else None)
                else:
                    values.append(raw)
            sheet_rows.append((values, row.get("住院号", "")))
            if repeated_header and table == "fee" and position == len(rows) // 2:
                sheet_rows.append((list(header), ""))
        for values, _admission in sheet_rows:
            sheet.append(values)
        if table == "fee":
            _merge_admission_column(sheet, sheet_rows)

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _deterministic_xlsx(workbook)
    path.write_bytes(payload)
    return {
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "encoding": "xlsx",
        "rows": total_rows,
    }


def _merge_admission_column(sheet, sheet_rows: Sequence[Tuple[List[Any], str]]) -> None:
    """把住院号按住院块合并成单元格（真实导出就是这么导的）。"""
    column = 2  # 住院号在第 2 列
    start = 0
    total = len(sheet_rows)
    while start < total:
        number = sheet_rows[start][1]
        end = start
        while end + 1 < total and sheet_rows[end + 1][1] == number and number:
            end += 1
        if end > start:
            sheet.merge_cells(
                start_row=start + 2,
                end_row=end + 2,
                start_column=column,
                end_column=column,
            )
        start = end + 1


# ---------------------------------------------------------------------------
# 组装与落盘
# ---------------------------------------------------------------------------


@dataclass
class Generated:
    """一次生成的结果。"""

    out_dir: Path
    seed: int
    scale: int
    offline: bool
    rows: Dict[str, List[Dict[str, str]]]
    files: List[Dict[str, Any]]
    manifest: Dict[str, Any]


def _batch_slices(
    admissions: Sequence[Admission],
) -> List[Tuple[str, Dict[str, List[Dict[str, str]]]]]:
    """把住院按投递批次切开（一次投递 = 一批）。"""
    batches: List[Tuple[str, Dict[str, List[Dict[str, str]]]]] = []
    for index in range(0, len(admissions), ADMISSIONS_PER_BATCH):
        chunk = admissions[index : index + ADMISSIONS_PER_BATCH]
        batch_no = index // ADMISSIONS_PER_BATCH + 1
        tables: Dict[str, List[Dict[str, str]]] = {name: [] for name in TABLE_ORDER}
        for admission in chunk:
            tables["fee"].extend(admission.fee)
            tables["order"].extend(admission.order)
            tables["execution"].extend(admission.execution)
            tables["note"].extend(admission.note)
            tables["registry"].append(admission.registry)
        batches.append((f"batch_{batch_no:03d}", tables))
    return batches


def generate(
    out_dir: Path,
    *,
    seed: int = DEFAULT_SEED,
    scale: int = DEFAULT_SCALE,
    offline: bool = True,
    write_csv: bool = True,
    write_xlsx: bool = True,
) -> Generated:
    """生成语料并落盘，返回统计与清单。"""
    out_dir = Path(out_dir)
    if "tests/gold" in out_dir.as_posix():
        raise SystemExit("合成语料不得落进 tests/gold/：那里是人工标注的判定 truth")

    admissions = build_corpus(seed, scale)
    rows = collect_rows(admissions)
    batches = _batch_slices(admissions)

    for name in ("csv", "xlsx", "registry"):
        target = out_dir / name
        if target.exists():
            shutil.rmtree(target)
    manifest_path = out_dir / "manifest.json"
    if manifest_path.exists():
        manifest_path.unlink()

    files: List[Dict[str, Any]] = []
    batch_meta: List[Dict[str, Any]] = []

    if write_csv:
        for index, (batch_name, tables) in enumerate(batches):
            shapes = tuple(BATCH_SHAPES.get(index, ())) + ALWAYS_BATCH_SHAPES
            drop_author = "missing_optional_column" in shapes
            batch_dir = out_dir / "csv" / batch_name
            for table in ("fee", "order", "execution", "note"):
                info = _write_csv(
                    batch_dir / CSV_TABLE_FILES[table],
                    table,
                    tables[table],
                    drop_author=drop_author and table == "note",
                    repeated_header="repeated_header" in shapes,
                )
                info["path"] = str(
                    (batch_dir / CSV_TABLE_FILES[table]).relative_to(out_dir)
                )
                files.append(info)
            batch_meta.append(
                {
                    "batch": batch_name,
                    "admissions": len(tables["registry"]),
                    "rows": {name: len(tables[name]) for name in TABLE_ORDER},
                    "shapes": list(shapes),
                }
            )

        registry_path = out_dir / "registry" / CSV_TABLE_FILES["registry"]
        info = _write_csv(registry_path, "registry", rows["registry"])
        info["path"] = str(registry_path.relative_to(out_dir))
        files.append(info)

    if write_xlsx:
        for batch_name, tables in batches:
            path = out_dir / "xlsx" / f"{batch_name}.xlsx"
            info = _write_xlsx(path, tables)
            info["path"] = str(path.relative_to(out_dir))
            files.append(info)

    manifest: Dict[str, Any] = {
        "generator": "scripts/generate_dataset.py",
        "version": GENERATOR_VERSION,
        "seed": seed,
        "scale": scale,
        "offline": offline,
        "admissions": len(admissions),
        "counts": {name: len(rows[name]) for name in TABLE_ORDER},
        "scheduled_shapes": scheduled_shapes(admissions),
        "observed_shapes": observed_shapes(rows),
        "batches": batch_meta,
        "files": sorted(files, key=lambda item: item["path"]),
        "dataset_sha256": corpus_digest(rows),
        "note": (
            "刻意不写生成时刻：写进去就没法逐字节复现。"
            "本语料只作压力集与演示，不得当作金标准（truth 在 tests/gold/）。"
        ),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    return Generated(
        out_dir=out_dir,
        seed=seed,
        scale=scale,
        offline=offline,
        rows=rows,
        files=files,
        manifest=manifest,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generate_dataset.py",
        description="生成同构住院语料（固定种子 · 可重跑 · 断网可跑）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"落盘目录（默认 {DEFAULT_OUT}）",
    )
    parser.add_argument(
        "--scale",
        type=int,
        default=DEFAULT_SCALE,
        help=f"规模倍数，1 = {BASE_ADMISSIONS} 笔住院（默认 {DEFAULT_SCALE}）",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"随机种子（默认 {DEFAULT_SEED}）",
    )
    parser.add_argument(
        "--offline",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="默认开启断网守卫：生成期间任何 socket 连接都会被拦掉",
    )
    parser.add_argument(
        "--format",
        choices=("csv", "xlsx", "both"),
        default="both",
        help="落盘形态：csv（投递目录）/ xlsx（投递工作簿）/ both（默认）",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.scale < 1:
        print("规模倍数必须 ≥ 1", file=sys.stderr)
        return 2

    with OfflineGuard(args.offline):
        result = generate(
            args.out,
            seed=args.seed,
            scale=args.scale,
            offline=args.offline,
            write_csv=args.format in ("csv", "both"),
            write_xlsx=args.format in ("xlsx", "both"),
        )

    counts = result.manifest["counts"]
    print(f"合成语料已生成：{result.out_dir}")
    print(
        f"  住院 {result.manifest['admissions']} 笔 / 费用行 {counts['fee']} / "
        f"医嘱 {counts['order']} / 执行 {counts['execution']} / "
        f"文书 {counts['note']} / 住院登记 {counts['registry']}"
    )
    print(
        f"  种子 {result.seed} · 规模 ×{result.scale} · "
        f"断网守卫 {'开' if result.offline else '关'}"
    )
    print("  排期脏形态：")
    for name, count in result.manifest["scheduled_shapes"].items():
        print(f"    {name}：{count}")
    print("  实测脏形态：")
    for name, count in result.manifest["observed_shapes"].items():
        print(f"    {name}：{count}")
    print(f"  dataset_sha256：{result.manifest['dataset_sha256']}")
    print(f"  文件 {len(result.files)} 个，清单 {result.out_dir / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
