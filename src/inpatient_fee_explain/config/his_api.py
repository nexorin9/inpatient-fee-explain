"""HIS 正式接口的**端点、字段映射与回执错误码表**（外置，可更新）。

为什么外置：HIS 接口的字段名与回执码由厂商定义，随版本变 —— 与只读视图的
列名漂移是同一个病根（「昨天还好好的，今天一取数就报字段对不上」）。信息科
核对后改这一处即可，不必改代码、不必等发版。

**接口形态**（取数方向）::

    POST {HIS_API_BASE_URL}{path}
    Authorization: Bearer {HIS_API_TOKEN}
    Idempotency-Key: {sha256(资源 + 住院号 + 时间窗 + pull_id)}
    Content-Type: application/json

    {"admissionNo": "...", "since": "...", "until": "...", "pullId": "..."}

回执信封统一是「``code`` / ``message`` / ``receiptNo`` / ``data`` / ``failedRows``」：

* ``code = "0"`` —— 全量成功，``data.rows`` 是数据行；
* ``code = "PARTIAL"`` —— **部分成功**：成功行在 ``data.rows``，
  失败行在 ``failedRows`` 里逐条列出（``rowNo`` / ``code`` / ``message``），
  **不整包丢弃** —— 丢掉的行就是查无对账的窟窿；
* 其他 code —— 业务错误码，按 ``HIS_RECEIPT_CODES`` 映射成可重试 / 不可重试。

**字段映射**：HIS 返回英文驼峰字段（``feeLineId``…），内部实体用中文规范列名
（``费用行号``…）。映射表写在这里，适配层只负责翻译，实体构造仍复用
``adapters/base.py`` 的同一套逻辑 —— 这正是三条取数路能产出逐字段相等实体的原因。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

#: 回执码：全量成功
RECEIPT_OK = "0"

#: 回执码：部分成功（成功行 + 逐条失败行）
RECEIPT_PARTIAL = "PARTIAL"

#: 幂等键请求头（与出站写回用的同一个头名，HIS 接口平台通用）
IDEMPOTENCY_HEADER = "Idempotency-Key"

#: 客户端标识头（信息科在 HIS 侧按这个头统计调用量）
CLIENT_HEADER = "X-HIS-Client"

#: 客户端标识取值
CLIENT_NAME = "inpatient-fee-explain"


def _norm(key: Any) -> str:
    """字段名归一：大小写与下划线差异不算差异。

    ``feeLineId`` / ``FEE_LINE_ID`` / ``FeeLineId`` 归一后都是 ``feelineid`` ——
    不同 HIS 厂商对同一个字段的写法差在大小写与分隔符上，不是差在字段本身。
    """
    return str(key).strip().lower().replace("_", "").replace("-", "")


@dataclass(frozen=True)
class ApiResource:
    """一个 HIS 正式接口资源（四张表各一个端点）。

    * ``path`` —— 相对 ``HIS_API_BASE_URL`` 的端点路径；
    * ``fields`` —— ``((HIS 字段名, 中文规范列名), ...)``；
    * ``optional`` —— 缺了不影响其余资源（病历文书就是可选项）。
    """

    entity: str
    label: str
    path: str
    fields: Tuple[Tuple[str, str], ...]
    optional: bool = False

    @property
    def lookup(self) -> Dict[str, str]:
        """归一后的 HIS 字段名 → 中文规范列名。"""
        table: Dict[str, str] = {}
        for his_key, canonical in self.fields:
            table[_norm(his_key)] = canonical
            table.setdefault(_norm(canonical), canonical)
        return table

    def translate(self, raw: Mapping[str, Any]) -> Dict[str, Any]:
        """一行 HIS 原始字段 → ``中文规范列名 → 值``。

        HIS 直接返回中文列名时也认（有些厂商的接口就是中文键）。
        """
        values: Dict[str, Any] = {}
        if not isinstance(raw, Mapping):
            return values
        table = self.lookup
        for key, value in raw.items():
            canonical = table.get(_norm(key))
            if canonical is not None and canonical not in values:
                values[canonical] = value
        return values


# ---------------------------------------------------------------------------
# 四张表的正式接口端点与字段约定
# ---------------------------------------------------------------------------

FEE_API = ApiResource(
    entity="fee",
    label="费用明细",
    path="/api/v1/charge/fee-lines/pull",
    fields=(
        ("feeLineId", "费用行号"),
        ("admissionNo", "住院号"),
        ("itemCode", "项目编码"),
        ("itemName", "项目名称"),
        ("amount", "金额"),
        ("chargeType", "计费方式"),
        ("occurredAt", "发生时间"),
        ("category14", "费用类别14"),
        ("orderNo", "医嘱号"),
    ),
)

ORDER_API = ApiResource(
    entity="order",
    label="医嘱",
    path="/api/v1/charge/orders/pull",
    fields=(
        ("orderNo", "医嘱号"),
        ("admissionNo", "住院号"),
        ("itemCode", "项目编码"),
        ("orderContent", "医嘱内容"),
        ("orderTime", "开立时间"),
        ("orderDept", "医嘱科室"),
        ("orderDoctor", "开立医生"),
        ("orderStatus", "医嘱状态"),
    ),
)

EXECUTION_API = ApiResource(
    entity="execution",
    label="护理执行",
    path="/api/v1/nursing/executions/pull",
    fields=(
        ("executionNo", "执行号"),
        ("orderNo", "医嘱号"),
        ("execTime", "执行时间"),
        ("execNurse", "执行护士"),
        ("execDept", "执行科室"),
        ("execResult", "执行结果"),
    ),
)

NOTE_API = ApiResource(
    entity="note",
    label="病历文书",
    path="/api/v1/emr/notes/pull",
    fields=(
        ("noteId", "文书号"),
        ("admissionNo", "住院号"),
        ("noteType", "文书类型"),
        ("noteContent", "文书内容"),
        ("noteTime", "文书时间"),
        ("author", "作者"),
    ),
    optional=True,
)

#: 资源表（实体种类 → 资源约定）
API_RESOURCES: Dict[str, ApiResource] = {
    "fee": FEE_API,
    "order": ORDER_API,
    "execution": EXECUTION_API,
    "note": NOTE_API,
}

#: 取数顺序（费用 → 医嘱 → 执行 → 文书），与另两条取数路同序
API_ORDER: Tuple[str, ...] = ("fee", "order", "execution", "note")


# ---------------------------------------------------------------------------
# 回执错误码表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HisCodeSpec:
    """一个 HIS 回执码的业务含义。

    * ``error_code`` —— 映射到本产品的统一错误码；
    * ``retryable`` —— 等一等再来有没有意义（服务繁忙可重试，参数错不可重试）；
    * ``hint`` —— 给信息科看的中文处置提示。
    """

    error_code: str
    retryable: bool
    hint: str


#: HIS 回执码 → 本产品错误码。**未知码一律按不可重试处理**（不猜语义，宁可报错）。
HIS_RECEIPT_CODES: Dict[str, HisCodeSpec] = {
    "E1001": HisCodeSpec(
        "NOT_FOUND",
        False,
        "HIS 说这次住院不存在：请核对住院号是否输错、是否已归档到历史库",
    ),
    "E1002": HisCodeSpec(
        "SCHEMA_ERROR",
        False,
        "HIS 说请求参数不合法：请检查住院号格式与时间窗是否超出 HIS 的允许范围",
    ),
    "E1003": HisCodeSpec(
        "AUTH_FAILED",
        False,
        "HIS 说令牌无效或已过期：请信息科重新签发 HIS_API_TOKEN 并核对接口授权范围",
    ),
    "E1004": HisCodeSpec(
        "HIS_BUSINESS_ERROR",
        False,
        "HIS 说查询超出允许的时间窗：请缩小时间窗或改走只读视图那条路",
    ),
    "E1005": HisCodeSpec(
        "DATA_SOURCE_UNAVAILABLE",
        True,
        "HIS 接口服务繁忙：等几秒重试即可，持续失败请信息科看 HIS 前置机负载",
    ),
    "E1006": HisCodeSpec(
        "TIMEOUT_RETRYABLE",
        True,
        "HIS 接口处理超时：等几秒重试即可，持续超时请信息科看 HIS 接口队列",
    ),
}


def lookup_receipt_code(code: str) -> Optional[HisCodeSpec]:
    """回执码 → 业务含义；表里没有就返回 ``None``（调用方按未知码处置）。"""
    return HIS_RECEIPT_CODES.get(str(code).strip())


__all__ = [
    "API_ORDER",
    "API_RESOURCES",
    "CLIENT_HEADER",
    "CLIENT_NAME",
    "EXECUTION_API",
    "FEE_API",
    "HIS_RECEIPT_CODES",
    "IDEMPOTENCY_HEADER",
    "NOTE_API",
    "ORDER_API",
    "RECEIPT_OK",
    "RECEIPT_PARTIAL",
    "ApiResource",
    "HisCodeSpec",
    "lookup_receipt_code",
]
