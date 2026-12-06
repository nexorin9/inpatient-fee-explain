"""出站写回的**端点、凭据位与回执码表**（外置，可更新）。

入站三条路（投递文件 / 只读视图 / 正式接口）只读；出站只有三处真正写出去
（``spec.md`` → 「正式对接层」与「输出闭环」）：

============================  ====================================  ==============
端点                          作用                                  通道
============================  ====================================  ==============
退费申请                      把勾选并授权的条目推进 HIS 退费审批流    HIS
解释单归档                    《住院费用解释单》回写 HIS 收费域        HIS
收费备注回写                  把解释结论写进住院收费备注              HIS
院内消息推送                  给收费员/组长推一条待办提醒             院内消息中心
============================  ====================================  ==============

**为什么要外置**：端点路径与回执码由 HIS 厂商定义，随版本变 —— 与只读视图
「昨天还好好的今天列名就变了」是同一个病根。信息科核对后改这一处即可，
不必改代码、不必等发版。

**接口形态**（写回方向）::

    POST {HIS_API_BASE_URL}/api/v1/fee/refund/apply
    POST {HIS_API_BASE_URL}/api/v1/fee/explanation/archive
    POST {HIS_API_BASE_URL}/api/v1/fee/remark
    POST {MESSAGE_CENTER_BASE_URL}/api/v1/notify

    Authorization: Bearer {HIS_API_TOKEN}
    Idempotency-Key: {sha256(住院号哈希 + 费用行号 + 依据指纹)}
    Content-Type: application/json

回执信封统一是「``code`` / ``message`` / ``receiptNo`` / ``data`` / ``failedRows``」：

* ``code = "0"`` —— 全部条目受理成功，``receiptNo`` 是业务回执号；
* ``code = "PARTIAL"`` —— **部分成功**：受理成功的条目在 ``data.accepted``，
  失败的条目在 ``failedRows`` 里**逐条**列出（``rowNo`` / ``code`` / ``message``），
  **不整包丢弃** —— 退费是动钱的，丢掉的行就是家属没退成的钱；
* 其他 code —— 业务错误码，按 ``OUTBOUND_RECEIPT_CODES`` 映射成可重试 / 不可重试，
  **未知码不猜语义**（原码透出，让人对着 HIS 文档查）。

**凭据位全部是环境变量，无默认值**：``HIS_API_BASE_URL`` / ``HIS_API_TOKEN`` /
``MESSAGE_CENTER_BASE_URL`` / ``MESSAGE_CENTER_TOKEN``。本模块不提供任何默认
地址 —— 默认值一旦存在，早晚有人拿它当生产配置。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# 回执码
# ---------------------------------------------------------------------------

#: 回执码：全部条目受理成功
RECEIPT_OK = "0"

#: 回执码：部分成功（成功条目 + 逐条失败条目）
RECEIPT_PARTIAL = "PARTIAL"

#: 幂等键请求头（与取数侧同名 —— HIS 接口平台通用）
IDEMPOTENCY_HEADER = "Idempotency-Key"

#: 客户端标识头（信息科在 HIS 侧按这个头统计调用量）
CLIENT_HEADER = "X-HIS-Client"

#: 客户端标识取值
CLIENT_NAME = "inpatient-fee-explain"

# ---------------------------------------------------------------------------
# 通道
# ---------------------------------------------------------------------------

#: 通道：HIS 收费域（退费申请 / 解释单归档 / 收费备注）
TARGET_HIS = "his"

#: 通道：院内消息中心（webhook 推送）
TARGET_MESSAGE_CENTER = "message_center"

#: 通道显示名（报错与 doctor 报告里用）
TARGET_LABEL: Dict[str, str] = {
    TARGET_HIS: "HIS 收费域",
    TARGET_MESSAGE_CENTER: "院内消息中心",
}

# ---------------------------------------------------------------------------
# 凭据位（全部环境变量；无默认值）
# ---------------------------------------------------------------------------

#: HIS 正式接口地址（出站写回与入站取数共用同一个 HIS 接口平台）
ENV_HIS_BASE_URL = "HIS_API_BASE_URL"

#: HIS 正式接口令牌
ENV_HIS_TOKEN = "HIS_API_TOKEN"

#: 院内消息中心地址
ENV_MESSAGE_BASE_URL = "MESSAGE_CENTER_BASE_URL"

#: 院内消息中心令牌
ENV_MESSAGE_TOKEN = "MESSAGE_CENTER_TOKEN"

#: 通道 → 必填凭据位（缺任一项即启动即报错，不带默认值发请求）
CREDENTIAL_ENV: Dict[str, Tuple[str, str]] = {
    TARGET_HIS: (ENV_HIS_BASE_URL, ENV_HIS_TOKEN),
    TARGET_MESSAGE_CENTER: (ENV_MESSAGE_BASE_URL, ENV_MESSAGE_TOKEN),
}


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundEndpoint:
    """一个出站写回端点。

    * ``key`` —— 端点标识（代码里用它，不写路径）；
    * ``label`` —— 中文名（界面与报错里用）；
    * ``target`` —— 走哪个通道（决定用哪套凭据）；
    * ``path`` —— 相对 base_url 的端点路径；
    * ``required_fields`` —— 载荷必填字段，**缺一项就不出站**（宁可不出站，
      也不发一个 HIS 会半途接不住的包）。
    """

    key: str
    label: str
    target: str
    path: str
    required_fields: Tuple[str, ...] = ()
    optional_fields: Tuple[str, ...] = ()

    @property
    def credential_env(self) -> Tuple[str, str]:
        """该端点用哪两个环境变量当凭据。"""
        return CREDENTIAL_ENV[self.target]

    def as_dict(self) -> Dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "target": self.target,
            "path": self.path,
        }


#: 退费申请：勾选并授权的条目推进 HIS 退费审批流（**这一步动钱**）
REFUND_APPLY = OutboundEndpoint(
    key="refund_apply",
    label="退费申请",
    target=TARGET_HIS,
    path="/api/v1/fee/refund/apply",
    required_fields=("admissionNo", "items", "reason"),
    optional_fields=("operator", "approver", "explanationNo", "remark"),
)

#: 解释单归档：《住院费用解释单》回写 HIS 收费域
EXPLANATION_ARCHIVE = OutboundEndpoint(
    key="explanation_archive",
    label="解释单归档",
    target=TARGET_HIS,
    path="/api/v1/fee/explanation/archive",
    required_fields=("admissionNo", "explanationNo", "items"),
    optional_fields=("operator", "archiveRemark", "generatedAt"),
)

#: 收费备注回写：把解释结论写进住院收费备注
CHARGE_REMARK = OutboundEndpoint(
    key="charge_remark",
    label="收费备注回写",
    target=TARGET_HIS,
    path="/api/v1/fee/remark",
    required_fields=("admissionNo", "remark"),
    optional_fields=("operator", "explanationNo", "refundReceiptNo", "feeLineIds"),
)

#: 院内消息推送：给收费员/组长推一条待办提醒
MESSAGE_NOTIFY = OutboundEndpoint(
    key="message_notify",
    label="院内消息推送",
    target=TARGET_MESSAGE_CENTER,
    path="/api/v1/notify",
    required_fields=("receiver", "title", "body"),
    optional_fields=("bizType", "bizId", "level", "feeLineIds"),
)

#: 端点表（key → 端点）
OUTBOUND_ENDPOINTS: Dict[str, OutboundEndpoint] = {
    endpoint.key: endpoint
    for endpoint in (REFUND_APPLY, EXPLANATION_ARCHIVE, CHARGE_REMARK, MESSAGE_NOTIFY)
}

#: 端点路径 → 端点（测试替身与日志按路径认端点）
ENDPOINT_BY_PATH: Dict[str, OutboundEndpoint] = {
    endpoint.path: endpoint for endpoint in OUTBOUND_ENDPOINTS.values()
}


def get_endpoint(key: str) -> Optional[OutboundEndpoint]:
    """按 key 取端点；取不到返回 ``None``（调用方自己决定是拒还是退）。"""
    return OUTBOUND_ENDPOINTS.get(str(key or "").strip())


# ---------------------------------------------------------------------------
# 回执错误码表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundCodeSpec:
    """一个出站回执码的业务含义。

    * ``error_code`` —— 映射到本产品的统一错误码；
    * ``retryable`` —— 等一等再来有没有意义；
    * ``hint`` —— 给信息科看的中文处置提示。

    码段 ``E2xxx`` 是**本产品约定的写回侧码段**（与取数侧 ``E1xxx`` 分开），
    语义以院方 HIS 接口文档为准；信息科核对后改这一张表即可。
    """

    error_code: str
    retryable: bool
    hint: str


#: 出站回执码 → 本产品错误码。**未知码一律按不可重试处理**（不猜语义，宁可报错）。
OUTBOUND_RECEIPT_CODES: Dict[str, OutboundCodeSpec] = {
    "E2001": OutboundCodeSpec(
        "NOT_FOUND",
        False,
        "HIS 说这次住院不存在：请核对住院号是否输错、是否已归档到历史库",
    ),
    "E2002": OutboundCodeSpec(
        "HIS_BUSINESS_ERROR",
        False,
        "HIS 说该费用行已退费或不可退：请让收费员核对勾选条目是否重复提交",
    ),
    "E2003": OutboundCodeSpec(
        "AUTH_FAILED",
        False,
        "HIS 说令牌无效或未开通写回权限：请信息科重新签发令牌并核对接口授权范围",
    ),
    "E2004": OutboundCodeSpec(
        "DATA_SOURCE_UNAVAILABLE",
        True,
        "HIS 写回服务繁忙：等几秒重试即可，持续失败请信息科看 HIS 前置机负载",
    ),
    "E2005": OutboundCodeSpec(
        "SCHEMA_ERROR",
        False,
        "HIS 说请求字段不合规：请按 docs/api-spec.md 的字段规范核对载荷",
    ),
    "E2006": OutboundCodeSpec(
        "TIMEOUT_RETRYABLE",
        True,
        "HIS 写回处理超时：等几秒重试即可（重试带同一个幂等键，不会重复退费）",
    ),
    "E2007": OutboundCodeSpec(
        "HIS_BUSINESS_ERROR",
        False,
        "HIS 说该退费未获授权：请确认收费组长已在院内退费审批里授权",
    ),
}


def lookup_outbound_code(code: str) -> Optional[OutboundCodeSpec]:
    """回执码 → 业务含义；表里没有就返回 ``None``（调用方按未知码处置）。"""
    return OUTBOUND_RECEIPT_CODES.get(str(code or "").strip())


__all__ = [
    "CREDENTIAL_ENV",
    "CHARGE_REMARK",
    "CLIENT_HEADER",
    "CLIENT_NAME",
    "ENDPOINT_BY_PATH",
    "ENV_HIS_BASE_URL",
    "ENV_HIS_TOKEN",
    "ENV_MESSAGE_BASE_URL",
    "ENV_MESSAGE_TOKEN",
    "EXPLANATION_ARCHIVE",
    "IDEMPOTENCY_HEADER",
    "MESSAGE_NOTIFY",
    "OUTBOUND_ENDPOINTS",
    "OUTBOUND_RECEIPT_CODES",
    "RECEIPT_OK",
    "RECEIPT_PARTIAL",
    "REFUND_APPLY",
    "TARGET_HIS",
    "TARGET_LABEL",
    "TARGET_MESSAGE_CENTER",
    "OutboundCodeSpec",
    "OutboundEndpoint",
    "get_endpoint",
    "lookup_outbound_code",
]
