"""金标准标注 DSL：只负责把人工写下的字段摆成结构化数据，不含任何判定逻辑。

**这个模块为什么单独存在**：金标准最忌讳「自证循环」——用判定器造样本，再拿判定器
去判自己造的样本，必然全过。所以 `authoring/` 下的文件只允许做三件事：

1. 把人工逐条写下的**期望判定**（verdict / basis / binding）与**场景输入**摆成结构；
2. 给费用行 / 医嘱 / 执行记录编号 HIS 行号；
3. 把结果冻结成 JSON 供后续评估脚本读取。

**不允许**出现「根据输入特征推导期望结论」的代码。本模块只有字段摆放的构造器，
没有任何 `if` 判定；`tests/gold/test_gold_standard.py` 会用 AST 扫描强制
`authoring/` 目录不 import 产品的绑定器与算子模块。

字段语义（与 `src/inpatient_fee_explain/models.py` 一一对应）：

* ``Fee`` —— 一条住院费用行；``order_no`` 为空表示导出未带医嘱号（真实导出常见）。
* ``Ord`` —— 一条医嘱；``order_status`` 取「有效」/「作废」。
* ``Exe`` —— 一条护理执行记录。
* ``Adm`` —— 一次住院登记（住院号 + 入出院时间 + 科室）。
* ``B``  —— 期望的绑定结论（人工标注）。
* ``CASE`` —— 一个标注单元：一条费用行 + 期望结论。
* ``SCEN`` —— 一个场景：一次住院导出（费用行池 / 医嘱池 / 执行池）+ 该场景下的标注。
"""

from __future__ import annotations

from collections import namedtuple

#: 四层绑定的语义层名（与 `binding/binder.py` 的层标签同义，此处写业务口径，不写实现标签）
LAYER_EXACT = "精确键"
LAYER_TIME = "时间窗"
LAYER_CHARGE = "计费方式"
LAYER_STAFF = "执行人"

#: 有执行记录时命中的层
LAYERS_ALL = (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE, LAYER_STAFF)
#: 医嘱在但窗口内没有执行记录时命中的层（依据不完整，不判违规）
LAYERS_NO_EXEC = (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE)
#: 未命中任何层
LAYERS_NONE = ()

#: 医嘱号直连
KEY_ORDER_NO = "医嘱号"
#: 费用行未带医嘱号，按住院号 + 项目码取候选
KEY_ITEM_CODE = "项目码"


Fee = namedtuple(
    "Fee",
    "admission_no fee_line_id item_code item_name amount charge_type "
    "occurred_at category_14 order_no",
)
Ord = namedtuple(
    "Ord",
    "admission_no order_no item_code order_content order_time order_dept "
    "order_doctor order_status",
)
Exe = namedtuple(
    "Exe",
    "execution_no order_no exec_time exec_nurse exec_dept exec_result",
)
Adm = namedtuple("Adm", "admission_no admit_time discharge_time dept")


def B(
    order_no: str = "",
    execution_no: str = "",
    cross_day: bool = False,
    charge_type_inferred: bool = False,
    layers: tuple = LAYERS_NONE,
    exact_key: str = "",
    candidates: tuple = (),
):
    """期望的绑定结论（人工标注，不由程序推导）。

    ``order_no`` / ``execution_no`` 为空表示**不应**绑定到任何医嘱 / 执行记录；
    ``candidates`` 只在歧义样例里填写，列出并列候选医嘱号。
    """
    return {
        "order_no": order_no,
        "execution_no": execution_no,
        "cross_day": cross_day,
        "charge_type_inferred": charge_type_inferred,
        "layers": tuple(layers),
        "exact_key": exact_key,
        "candidates": tuple(candidates),
    }


#: 一个标注单元：一条费用行 + 人工写下的期望结论
CASE = namedtuple(
    "CASE",
    "cid verdict is_negative fee orders execs binding basis note",
)

#: 一个场景：一次住院导出（各实体池）+ 该场景下的全部标注
SCEN = namedtuple("SCEN", "sid title category admission fees orders execs cases")


__all__ = [
    "Adm",
    "B",
    "CASE",
    "Exe",
    "Fee",
    "KEY_ITEM_CODE",
    "KEY_ORDER_NO",
    "LAYER_CHARGE",
    "LAYER_EXACT",
    "LAYER_STAFF",
    "LAYER_TIME",
    "LAYERS_ALL",
    "LAYERS_NO_EXEC",
    "LAYERS_NONE",
    "Ord",
    "SCEN",
]
