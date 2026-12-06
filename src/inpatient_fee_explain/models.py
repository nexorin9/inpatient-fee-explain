"""统一实体模型与边界强校验。

三路取数（投递文件 / Oracle 只读视图 / HIS 正式接口）最终都要落到这四个实体上，
本模块把字段语义与**边界强校验**一次定死：

* 金额一律 ``Decimal``，禁用 float（float 入参走十进制文本转换，不吃二进制近似）；
* 时间一律带时区并归一到 ``Asia/Shanghai``，**无时区的时间判脏**（多半是源系统没给时区）；
* ``charge_type`` 缺失时按 ``item_code`` 目录推断，并在实体上标「推断」；
* 住院号明文只在单次请求内存活：落盘、日志、导出只见加盐 HMAC（``FEE_INDEX_SALT``）；
* 结构化校验失败**不抛裸异常**：隔离成带 HIS 行号的脏行对象，不中断整批取数。

与参考产品的差别在这里：源实现在结构化输出失败时只 ``warnings.warn`` 放过（不阻断），
本产品把失败**拦在边界外**——脏行进脏数据区，不进索引、不进归因，也不让一行坏数据
把整次投递回放打断。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Dict, Iterable, List, Optional, Tuple, Type, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    ValidationError,
    model_validator,
)

from .audit.hmac import admission_hash
from .catalog import infer_charge_type_from_item_code
from .timezone import SHANGHAI_TZ

#: 判定结论的三个终态
VERDICT_BOUND = "bound"          # 已绑定
VERDICT_AMBIGUOUS = "ambiguous"  # 多解，需人工指定
VERDICT_UNBOUND = "unbound"      # 未找到依据

#: 单条费用行的金额上限（1000 万元）。超过即判「金额越界」——多半是串列或单位错。
MAX_AMOUNT = Decimal("10000000")

#: 脏行留档时视作住院号的字段名（这些值一律换成加盐 HMAC 后再留档）
ADMISSION_FIELDS = frozenset(
    {"住院号", "住院流水号", "admission_no", "inpatient_no", "admission"}
)

#: 校验器自带英文报错 → 中文（脏行理由要能直接给收费科看）
_MESSAGE_ZH = {
    "Field required": "必填字段不能为空",
    "Input should be a valid string": "不是文本",
    "Extra inputs are not permitted": "多出未定义字段",
    "Input should be a valid datetime": "时间不是日期时间",
}

#: 已作废的医嘱状态（作废医嘱不能再当费用依据）
VOID_STATUSES = frozenset({"作废", "已作废", "停止", "已停止", "cancel", "cancelled", "void"})


# ---------------------------------------------------------------------------
# 字段级校验算子
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> Any:
    """文本入参归一：None → 空串；非文本直接报中文错。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError(f"不是文本：{value!r}")


def _make_len_check(max_len: int, min_len: int):
    """长度边界检查（中文报错，理由里能直接看出是哪个字段越界）。"""

    def _check(value: str) -> str:
        stripped = value.strip()
        if len(stripped) < min_len:
            raise ValueError("必填字段不能为空")
        if len(stripped) > max_len:
            raise ValueError(f"长度越界（{len(stripped)} 字，上限 {max_len}）")
        return stripped

    return _check


def _text(max_len: int, min_len: int = 0) -> Any:
    """文本字段类型别名：``_text(64)`` 必填、``_text(64, 1)`` 带下限。"""
    return Annotated[
        str,
        BeforeValidator(_as_text),
        AfterValidator(_make_len_check(max_len, min_len)),
    ]


def _to_amount(value: Any) -> Decimal:
    """金额归一：只接受可解析的十进制数，结果一律 ``Decimal``。"""
    if isinstance(value, bool):
        raise ValueError("金额不是数值：布尔值")
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, float):
        # 先转十进制文本再入 Decimal，避免二进制近似（0.1 → Decimal('0.1')）
        amount = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip().replace(",", "").replace("￥", "").replace("¥", "")
        if not text:
            raise ValueError("金额为空")
        try:
            amount = Decimal(text)
        except InvalidOperation:
            raise ValueError(f"金额不是数值：{value.strip()}") from None
    else:
        raise ValueError(f"金额不是数值：{value!r}")
    if not amount.is_finite():
        raise ValueError("金额不是有限数值")
    if abs(amount) > MAX_AMOUNT:
        raise ValueError(f"金额越界（{amount}，单行上限 {MAX_AMOUNT}）")
    return amount


Amount = Annotated[Decimal, BeforeValidator(_to_amount)]


def _to_timestamp(value: Any) -> datetime:
    """时间归一：统一成 ``Asia/Shanghai`` 带时区；无时区判脏，不猜。"""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("时间为空")
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            try:
                value = datetime.fromisoformat(text.replace(" ", "T", 1))
            except ValueError:
                raise ValueError(f"时间无法解析：{text}") from None
    if not isinstance(value, datetime):
        raise ValueError(f"时间不是日期时间：{value!r}")
    if value.utcoffset() is None:
        raise ValueError(
            f"时间无时区：{value:%Y-%m-%d %H:%M:%S}（须带 Asia/Shanghai 时区）"
        )
    return value.astimezone(SHANGHAI_TZ)


Timestamp = Annotated[datetime, BeforeValidator(_to_timestamp)]


def _to_optional_timestamp(value: Any) -> Optional[datetime]:
    """可选时间：空值（未出院 / 源系统没给）留空，不猜。"""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _to_timestamp(value)


OptionalTimestamp = Annotated[Optional[datetime], BeforeValidator(_to_optional_timestamp)]


# ---------------------------------------------------------------------------
# 实体
# ---------------------------------------------------------------------------


class HisEntity(BaseModel):
    """所有 HIS 实体的公共底座。

    * **边界强校验**：字段级硬要求在模型里定死，适配层不再重复校验；
    * **明文住院号不外泄**：``model_dump`` / ``model_dump_json`` / ``repr``
      一律只给加盐 HMAC，明文只活在内存里。
    """

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=False,
        populate_by_name=True,
    )

    def model_dump(self, **kwargs: Any) -> Dict[str, Any]:
        """落盘 / 传参形态：住院号已换成加盐 HMAC。"""
        data = super().model_dump(**kwargs)
        return _swap_admission_for_hash(data)

    def model_dump_json(self, **kwargs: Any) -> str:
        indent = kwargs.pop("indent", None)
        data = self.model_dump(mode="json", **kwargs)
        return json.dumps(data, ensure_ascii=False, indent=indent)

    def __repr_args__(self):
        for key, value in super().__repr_args__():
            if key == "admission_no":
                value = f"hmac:{admission_hash(value)[:12]}"
            yield key, value

    @property
    def admission_hash(self) -> str:
        """住院号的加盐 HMAC（持久层与审计层唯一能看到的关联键）。"""
        return admission_hash(getattr(self, "admission_no", ""))

    def persist_dict(self) -> Dict[str, Any]:
        """落盘形态：住院号换成加盐 HMAC，明文不出内存。值已是可 JSON 序列化的形态。"""
        return self.model_dump(mode="json")


class FeeLine(HisEntity):
    """一条住院费用行（权威来源：HIS 收费明细只读视图）。"""

    fee_line_id: _text(64, 1)
    admission_no: _text(64, 1)
    item_code: _text(32, 1)
    item_name: _text(200, 1)
    amount: Amount
    charge_type: _text(16) = ""
    occurred_at: Timestamp
    category_14: _text(8) = ""
    source_row_ref: _text(120, 1)
    order_no: _text(64) = ""
    charge_type_inferred: bool = False

    @model_validator(mode="after")
    def _infer_charge_type(self) -> "FeeLine":
        """计费方式缺失时按项目码目录推断，并标「推断」。目录未覆盖就不猜。"""
        if self.charge_type:
            return self
        inferred = infer_charge_type_from_item_code(self.item_code)
        if inferred:
            self.charge_type = inferred
            self.charge_type_inferred = True
        return self

    @property
    def occurred_at_iso(self) -> str:
        return self.occurred_at.isoformat()

    @property
    def charge_type_display(self) -> str:
        """依据卡上显示的计费方式：推断出来的要标出来，别让收费员以为是 HIS 原值。"""
        if self.charge_type_inferred:
            return f"{self.charge_type}（按项目码目录推断）"
        return self.charge_type


class OrderRef(HisEntity):
    """一条医嘱（权威来源：HIS 医嘱域）。"""

    order_no: _text(64, 1)
    admission_no: _text(64, 1)
    item_code: _text(32, 1)
    order_content: _text(500, 1)
    order_time: Timestamp
    order_dept: _text(64, 1)
    order_doctor: _text(64) = ""
    order_status: _text(16) = ""
    source_row_ref: _text(120, 1)

    @property
    def is_void(self) -> bool:
        """医嘱是否已作废 —— 作废医嘱不能再作为费用依据（拒判规则用）。"""
        status = self.order_status.strip()
        if not status:
            return False
        return status in VOID_STATUSES or any(
            token in status for token in ("作废", "停止", "取消", "cancel", "void")
        )


class AdmissionRef(HisEntity):
    """一次住院登记（住院起止日与科室）。

    这是 R1「费用须落在住院期间」与 R2「按日计费天数 ≤ 实际住院天数」的
    权威依据：费用行本身不带住院起止日，必须由住院登记补上。
    """

    admission_no: _text(64, 1)
    admit_time: Timestamp
    discharge_time: OptionalTimestamp = None
    dept: _text(64) = ""
    source_row_ref: _text(120) = ""

    @property
    def stay_days(self) -> int:
        """住院自然日数（入院日与出院日都算）；未出院按至今计。"""
        end = self.discharge_time
        if end is None:
            end = datetime.now(tz=SHANGHAI_TZ)
        return (end.date() - self.admit_time.date()).days + 1

    def contains(self, moment: datetime) -> bool:
        """费用发生时间是否落在住院期间内（按**时刻**精确比较）。"""
        if moment < self.admit_time:
            return False
        if self.discharge_time is not None and moment > self.discharge_time:
            return False
        return True

    def covers_fee(self, moment: datetime) -> bool:
        """费用是否落在住院期间内（**入院按时刻、出院按自然日**）。

        * **入院按时刻**：还没入院不能有费用，入院当日上午的费用也要核时刻；
        * **出院按自然日**：出院当日仍算在院——出院时间在 HIS 里通常记 00:00，
          按时刻比较会把出院当天的费用全判成越期。
        """
        if moment < self.admit_time:
            return False
        if self.discharge_time is not None and moment.date() > self.discharge_time.date():
            return False
        return True


class ExecutionRef(HisEntity):
    """一条护理执行记录（权威来源：护理执行 / 移动护理）。"""

    execution_no: _text(64, 1)
    order_no: _text(64, 1)
    exec_time: Timestamp
    exec_nurse: _text(64) = ""
    exec_dept: _text(64) = ""
    exec_result: _text(64) = ""
    source_row_ref: _text(120, 1)


class NoteSnippet(HisEntity):
    """一段病历文书片段（权威来源：EMR 病历文书）。"""

    note_id: _text(64, 1)
    admission_no: _text(64, 1)
    note_type: _text(64, 1)
    segment: _text(4000, 1)
    note_time: Timestamp
    author: _text(64) = ""
    source_row_ref: _text(120) = ""


class DirtyRow(BaseModel):
    """脏数据行：隔离留档，带 HIS 行号与原因，不进索引。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_row_ref: str
    entity: str
    reason: str
    raw_snippet: str = ""
    field: str = ""
    admission_hash: str = ""


class StructuralNote(BaseModel):
    """表结构层面的问题（缺可选列、重复表头等），显式记录而不是静默补空。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    sheet: str
    issue: str
    detail: str = ""


# ---------------------------------------------------------------------------
# 边界校验入口
# ---------------------------------------------------------------------------

EntityT = TypeVar("EntityT", bound=HisEntity)


def build_entity(
    model: Type[EntityT],
    values: Dict[str, Any],
    *,
    entity: str = "",
    source_row_ref: str = "",
) -> Tuple[Optional[EntityT], Optional[DirtyRow]]:
    """按实体模型校验一行。

    返回 ``(实体, None)`` 或 ``(None, 脏行对象)`` —— **不抛裸异常**：
    一行脏数据不能中断整批取数，但也不能悄悄进索引。

    ``values`` 里多余的列会被忽略（源视图多一列不该判脏），缺列与越界则判脏。
    """
    allowed = set(model.model_fields)
    payload = {key: value for key, value in values.items() if key in allowed}
    ref = source_row_ref or str(payload.get("source_row_ref") or "")
    try:
        built = model.model_validate(payload)
    except ValidationError as exc:
        return None, DirtyRow(
            source_row_ref=ref,
            entity=entity or model.__name__,
            reason=_format_validation_error(exc),
            field=_first_failed_field(exc),
            raw_snippet=raw_snippet(values),
            admission_hash=admission_hash_of(values),
        )
    return built, None


def build_entities(
    model: Type[EntityT],
    rows: Iterable[Dict[str, Any]],
    *,
    entity: str = "",
) -> Tuple[List[EntityT], List[DirtyRow]]:
    """批量校验：返回（通过校验的实体、脏行）。"""
    entities: List[EntityT] = []
    dirty: List[DirtyRow] = []
    for values in rows:
        built, bad = build_entity(model, values, entity=entity)
        if built is not None:
            entities.append(built)
        elif bad is not None:
            dirty.append(bad)
    return entities, dirty


def make_dirty_row(
    *,
    entity: str,
    reason: str,
    values: Dict[str, Any],
    source_row_ref: str,
    field: str = "",
) -> DirtyRow:
    """适配层在**解析阶段**就判脏时用这个留档（留档内容一律脱敏）。"""
    return DirtyRow(
        source_row_ref=source_row_ref,
        entity=entity,
        reason=reason,
        field=field,
        raw_snippet=raw_snippet(values),
        admission_hash=admission_hash_of(values),
    )


def raw_snippet(values: Dict[str, Any], limit: int = 8) -> str:
    """留档片段：住院号换成加盐 HMAC，其余字段截断后留痕。"""
    parts: List[str] = []
    for name, value in list(values.items())[:limit]:
        text = _plain(value)
        if not text:
            continue
        if name in ADMISSION_FIELDS:
            parts.append(f"admission_hash={admission_hash(text)}")
            continue
        parts.append(f"{name}={text}")
    return " | ".join(parts)[:200]


def admission_hash_of(values: Dict[str, Any]) -> str:
    """从一行原始值里取住院号并算加盐 HMAC（取不到返回空串）。"""
    for name in ADMISSION_FIELDS:
        if name in values:
            text = _plain(values.get(name))
            if text:
                return admission_hash(text)
    return ""


def _swap_admission_for_hash(data: Dict[str, Any]) -> Dict[str, Any]:
    if "admission_no" in data:
        plain = data.pop("admission_no")
        data["admission_hash"] = admission_hash(plain or "")
    return data


def _format_validation_error(exc: ValidationError) -> str:
    parts: List[str] = []
    for error in exc.errors():
        location = "／".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "")).replace("Value error, ", "")
        message = _MESSAGE_ZH.get(message, message)
        parts.append(f"{location}：{message}" if location else message)
    return "；".join(parts)


def _first_failed_field(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return ""
    return "／".join(str(part) for part in errors[0].get("loc", ()))


def _plain(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


__all__ = [
    "ADMISSION_FIELDS",
    "MAX_AMOUNT",
    "SHANGHAI_TZ",
    "VERDICT_AMBIGUOUS",
    "VERDICT_BOUND",
    "VERDICT_UNBOUND",
    "VOID_STATUSES",
    "AdmissionRef",
    "DirtyRow",
    "ExecutionRef",
    "FeeLine",
    "HisEntity",
    "NoteSnippet",
    "OrderRef",
    "StructuralNote",
    "admission_hash_of",
    "build_entities",
    "build_entity",
    "make_dirty_row",
    "raw_snippet",
]
