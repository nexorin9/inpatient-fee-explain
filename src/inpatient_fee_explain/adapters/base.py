"""取数适配层的端口、契约与共享解析内核。

三种真实取数形态（收费科投递文件 / HIS Oracle 只读视图 / HIS 正式接口）
必须产出**同一个内部结构**，否则归因结果不可信、跨源对账无从谈起。
本模块把三样东西一次定死：

1. **端口**（``FeeDataAdapter``）：任何形态只要实现 ``fetch()`` 就能接进归因主路径；
2. **内部结构**（``AdapterResult``）：四类实体（费用行 / 医嘱 / 护理执行 / 病历文书）
   + 脏数据区（``DirtyRow``）+ 结构说明（``StructuralNote``）；
3. **错误契约**（``FeeError``）：业务层只认错误码，不认异常文本。

共享解析内核（表头识别 / 列解析 / 值归一 / 行→实体）也放在这里：
xlsx 与 csv 两条路径共用同一套列约定与同一套实体构造，
**同源样例走两条路必须产出逐字段相等的实体** —— 这是任务 17 三路 conformance 的地基。

与参考产品的差别：源实现的 reader 各自返回一个 Document 列表，形态不一，
结构化失败只 ``warnings.warn`` 放过；本产品把归一化收到端口后面，
**脏数据留在边界外，业务层只见过干净实体**。
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from ..models import (
    SHANGHAI_TZ,
    DirtyRow,
    ExecutionRef,
    FeeLine,
    NoteSnippet,
    OrderRef,
    StructuralNote,
    build_entity,
    make_dirty_row,
)

#: Excel 日期序列号的纪元（1899-12-30），与 Excel 1900 日期系统一致
EXCEL_EPOCH = datetime(1899, 12, 30)

#: 表头最多往下扫几行（前面可能有标题行 / 说明行 / 制表人行）
MAX_HEADER_SCAN = 6


# ---------------------------------------------------------------------------
# 错误契约
# ---------------------------------------------------------------------------


class ErrorCode:
    """统一错误码。

    分级表（可重试 / 不可重试 / 数据源不可用 / 列名漂移 / 授权失败 /
    编码错误）与中文处置提示在同文件的 ``ERROR_SPECS``；业务层只认这里的码，
    不认异常文本 —— 换一句话不影响上层处置逻辑。
    """

    SCHEMA_ERROR = "SCHEMA_ERROR"
    ENCODING_ERROR = "ENCODING_ERROR"
    DATA_SOURCE_UNAVAILABLE = "DATA_SOURCE_UNAVAILABLE"
    DIRTY_ROW = "DIRTY_ROW"
    #: 视图列名 / 列顺序与指纹表不一致（任务 7 引入）
    COLUMN_DRIFT = "COLUMN_DRIFT"
    #: 只读账号没有视图权限（任务 7 引入）
    AUTH_FAILED = "AUTH_FAILED"
    #: 正式接口请求超时（可重试，任务 8 引入）
    TIMEOUT_RETRYABLE = "TIMEOUT_RETRYABLE"
    #: 正式接口部分成功：成功行 + 逐条失败行（任务 8 引入）
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    #: HIS 回执里的业务错误码（不可重试，任务 8 引入）
    HIS_BUSINESS_ERROR = "HIS_BUSINESS_ERROR"
    #: 目标不存在（住院号查无 / 端点不存在，不可重试，任务 8 引入）
    NOT_FOUND = "NOT_FOUND"
    #: 同一幂等键回执号变了 —— HIS 幂等契约违约（任务 8 引入）
    HIS_IDEMPOTENCY_VIOLATION = "HIS_IDEMPOTENCY_VIOLATION"
    #: 出站写回配置有误：凭据位缺失 / 地址指向本地替身（任务 31 引入）
    OUTBOUND_MISCONFIGURED = "OUTBOUND_MISCONFIGURED"
    #: 未经人工确认（勾选 / 授权）就写回 —— **不出站**（任务 34 引入）
    WRITEBACK_NOT_ALLOWED = "WRITEBACK_NOT_ALLOWED"
    #: 岗位策略越界（科室 / 条数 / 时间窗 / 操作 / 住院号格式）—— **拒绝出数**（任务 35 引入）
    POLICY_VIOLATION = "POLICY_VIOLATION"
    #: 策略文件缺失 / 读不懂 / 审计不可用 —— 按安全默认**拒绝全部查询**（任务 35 引入）
    POLICY_UNAVAILABLE = "POLICY_UNAVAILABLE"
    #: 审计台账写不进去 —— 审计断了就不出数（任务 36 引入）
    AUDIT_WRITE_FAILED = "AUDIT_WRITE_FAILED"
    #: 明文住院号试图落盘（审计 / 索引 / 导出物）—— 硬红线（任务 36 引入）
    PLAINTEXT_ADMISSION = "PLAINTEXT_ADMISSION"


#: 严重度：``error`` 会挡住结论，``warning`` 只是要人看一眼
SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"


@dataclass(frozen=True)
class ErrorSpec:
    """一个错误码的处置契约。

    * ``retryable`` —— 该码的**默认**可重试性。实例上的 ``FeeError.retryable``
      优先于它（例：缺凭据也是 ``DATA_SOURCE_UNAVAILABLE``，但那是配置问题，
      配好之前重试多少次都没用，所以实例显式覆盖为不可重试）；
    * ``severity`` —— ``error`` 挡住出结论，``warning`` 只提示；
    * ``title`` / ``remedy`` —— 一句话定性 + 中文处置提示。
      处置提示是给**收费员与信息科**看的，不是给开发看的异常栈。
    """

    code: str
    retryable: bool
    severity: str
    title: str
    remedy: str


#: 统一错误码表：码 → 处置契约。业务层查这张表，不解析异常文本。
ERROR_SPECS: Dict[str, ErrorSpec] = {
    ErrorCode.DATA_SOURCE_UNAVAILABLE: ErrorSpec(
        code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
        retryable=True,
        severity=SEVERITY_ERROR,
        title="数据源不可用",
        remedy=(
            "请检查 HIS 只读视图 / 正式接口是否可达、网络与防火墙是否放行；"
            "等几秒重试即可，持续失败请信息科看 HIS 前置机与数据库实例状态。"
        ),
    ),
    ErrorCode.COLUMN_DRIFT: ErrorSpec(
        code=ErrorCode.COLUMN_DRIFT,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="视图列结构已变更",
        remedy=(
            "HIS 升级改了视图列名或列顺序，本产品已中止取数（不会用空集糊弄界面）。"
            "请核对实际列名后更新 config/db_views.py 的列约定与指纹表。"
        ),
    ),
    ErrorCode.AUTH_FAILED: ErrorSpec(
        code=ErrorCode.AUTH_FAILED,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="授权失败",
        remedy=(
            "请信息科给只读账号补上视图 SELECT 授权，或核对 HIS_API_TOKEN "
            "是否过期、是否开通了本接口权限。"
        ),
    ),
    ErrorCode.TIMEOUT_RETRYABLE: ErrorSpec(
        code=ErrorCode.TIMEOUT_RETRYABLE,
        retryable=True,
        severity=SEVERITY_ERROR,
        title="请求超时",
        remedy=(
            "等几秒重试即可；持续超时请信息科看 HIS 接口队列与前置机负载。"
        ),
    ),
    ErrorCode.PARTIAL_SUCCESS: ErrorSpec(
        code=ErrorCode.PARTIAL_SUCCESS,
        retryable=False,
        severity=SEVERITY_WARNING,
        title="部分成功",
        remedy=(
            "本次成功行已入库，失败行已逐条留档在脏数据区并带 HIS 行号；"
            "请让收费科按行号核对失败明细后重投。"
        ),
    ),
    ErrorCode.ENCODING_ERROR: ErrorSpec(
        code=ErrorCode.ENCODING_ERROR,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="编码无法识别",
        remedy=(
            "请让收费科把投递文件另存为 CSV(UTF-8) 或 GB18030 后重投；"
            "HIS 侧请把 NLS_LANG 设为 SIMPLIFIED CHINESE_CHINA.AL32UTF8。"
        ),
    ),
    ErrorCode.SCHEMA_ERROR: ErrorSpec(
        code=ErrorCode.SCHEMA_ERROR,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="数据结构不符",
        remedy=(
            "请核对投递文件的表头与列名（缺必需列不会被静默补空），"
            "或让信息科确认该端点返回的是接口数据而不是登录页 / 网关错误页。"
        ),
    ),
    ErrorCode.DIRTY_ROW: ErrorSpec(
        code=ErrorCode.DIRTY_ROW,
        retryable=False,
        severity=SEVERITY_WARNING,
        title="脏数据隔离",
        remedy=(
            "该行已隔离到脏数据区并带 HIS 行号，不进索引；"
            "请让收费科按行号核对后重投。"
        ),
    ),
    ErrorCode.HIS_BUSINESS_ERROR: ErrorSpec(
        code=ErrorCode.HIS_BUSINESS_ERROR,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="HIS 回执业务报错",
        remedy=(
            "请对着 HIS 接口文档核对回执错误码与请求参数；"
            "错误码不在本产品码表里的，请信息科补到 config/his_api.py。"
        ),
    ),
    ErrorCode.NOT_FOUND: ErrorSpec(
        code=ErrorCode.NOT_FOUND,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="目标不存在",
        remedy=(
            "请核对住院号与接口端点路径（有的院把接口挂在 /his 之下）。"
        ),
    ),
    ErrorCode.HIS_IDEMPOTENCY_VIOLATION: ErrorSpec(
        code=ErrorCode.HIS_IDEMPOTENCY_VIOLATION,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="幂等契约违约",
        remedy=(
            "同一幂等键在 HIS 侧回执号变了，说明 HIS 没按 Idempotency-Key 去重、"
            "可能已生成第二份批次记录。请信息科核对 HIS 幂等配置，或换一个 pull_id 重拉。"
        ),
    ),
    ErrorCode.OUTBOUND_MISCONFIGURED: ErrorSpec(
        code=ErrorCode.OUTBOUND_MISCONFIGURED,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="出站写回配置有误",
        remedy=(
            "请在环境变量里配置 HIS_API_BASE_URL / HIS_API_TOKEN"
            "（院内消息中心另需 MESSAGE_CENTER_BASE_URL / MESSAGE_CENTER_TOKEN），"
            "并确认地址指向院内真实 HIS 接口而不是本地回环地址 —— "
            "本产品不提供默认地址与默认令牌。"
        ),
    ),
    ErrorCode.WRITEBACK_NOT_ALLOWED: ErrorSpec(
        code=ErrorCode.WRITEBACK_NOT_ALLOWED,
        retryable=False,
        severity="error",
        title="未经确认，未写回",
        remedy=(
            "本次写回里有条目没有被收费员勾选、或没有被组长授权，已按原样拒绝，"
            "一个字节都没有送出去。请先在勾选区逐条确认（退费还需组长授权）再提交。"
        ),
    ),
    ErrorCode.POLICY_VIOLATION: ErrorSpec(
        code=ErrorCode.POLICY_VIOLATION,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="超出岗位可查范围，已拒绝出数",
        remedy=(
            "本次查询超出该岗位的可查范围（科室 / 条数上限 / 可查时间窗 / 允许操作 / "
            "住院号格式），已按原样拒绝，没有返回任何费用明细，也没有截断成半截结果。"
            "请确认查询科室与住院号是否正确；确需扩大范围，由信息科在岗位策略表里调整。"
        ),
    ),
    ErrorCode.POLICY_UNAVAILABLE: ErrorSpec(
        code=ErrorCode.POLICY_UNAVAILABLE,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="岗位策略不可用，已拒绝全部查询",
        remedy=(
            "岗位策略文件读不到（或审计台账不可用），已按安全默认拒绝全部查询 —— "
            "读不到策略不等于放行。请信息科核对环境变量 FEE_POLICY_FILE 指向的策略表"
            "是否存在且可读，并确认审计台账可写。"
        ),
    ),
    ErrorCode.AUDIT_WRITE_FAILED: ErrorSpec(
        code=ErrorCode.AUDIT_WRITE_FAILED,
        retryable=True,
        severity=SEVERITY_ERROR,
        title="审计台账写入失败",
        remedy=(
            "审计没记上就等于这次访问没留痕，本产品已中止本次出数（不静默丢审计）。"
            "请信息科确认审计库文件可写、磁盘未满；若是锁库 / 忙，等几秒重试即可。"
        ),
    ),
    ErrorCode.PLAINTEXT_ADMISSION: ErrorSpec(
        code=ErrorCode.PLAINTEXT_ADMISSION,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="明文住院号试图落盘",
        remedy=(
            "有调用方把明文住院号当成关联键往审计 / 索引里写，已被拦下。"
            "请改用加盐 HMAC 关联键（audit.hmac.correlation_key）；"
            "若 HIS 的住院号前缀不是默认的 ZY，请配 FEE_ADMISSION_PREFIXES。"
        ),
    ),
}


def error_spec(code: str) -> ErrorSpec:
    """查错误码的处置契约；未登记的码给一个不猜语义的兜底条目。

    未登记的码**不猜**：只说「未登记」并把码原样带出去，让信息科对着
    HIS 文档查，而不是本产品替它编一句处置建议。
    """
    spec = ERROR_SPECS.get(code)
    if spec is not None:
        return spec
    return ErrorSpec(
        code=code,
        retryable=False,
        severity=SEVERITY_ERROR,
        title="未登记的错误码",
        remedy=(
            f"错误码 {code or '（空）'} 不在本产品的码表里，"
            "本产品不猜它的语义；请信息科核对原始日志与 HIS 接口文档后"
            "补到 adapters/base.py 的 ERROR_SPECS。"
        ),
    )


class FeeError(Exception):
    """适配层统一错误。

    业务层只认 ``code``，不认异常文本 —— 换一句话不影响上层处置逻辑。
    """

    code: str = ErrorCode.DATA_SOURCE_UNAVAILABLE
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        source_row_ref: str = "",
        retryable: Optional[bool] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = retryable
        self.source_row_ref = source_row_ref

    def as_dict(self) -> Dict[str, Any]:
        """给日志 / 接口层用的结构化错误。"""
        return {
            "code": self.code,
            "message": self.message,
            "source_row_ref": self.source_row_ref,
            "retryable": self.retryable,
        }

    @property
    def spec(self) -> ErrorSpec:
        """本错误码的处置契约（码表查得到就给，查不到给兜底条目）。"""
        return error_spec(self.code)

    @property
    def title(self) -> str:
        """一句话定性 —— 「数据源不可用」而不是「ORA-12154」。"""
        return self.spec.title

    @property
    def remedy(self) -> str:
        """中文处置提示（给收费员与信息科看的话）。"""
        return self.spec.remedy


class DropFileFormatError(FeeError):
    """投递文件结构不合法（缺必需列、表不认识、编码解不开等）。"""

    code: str = ErrorCode.SCHEMA_ERROR

    def __init__(
        self,
        message: str,
        *,
        sheet: str = "",
        missing: Sequence[str] = (),
    ) -> None:
        super().__init__(message, code=ErrorCode.SCHEMA_ERROR)
        self.sheet = sheet
        self.missing = list(missing)


class EncodingError(FeeError):
    """编码探测失败：UTF-8 与 GB18030 都解不开。"""

    code: str = ErrorCode.ENCODING_ERROR


# ---------------------------------------------------------------------------
# 表结构约定（四张表）
# ---------------------------------------------------------------------------

ENTITY_FEE = "fee"
ENTITY_ORDER = "order"
ENTITY_EXECUTION = "execution"
ENTITY_NOTE = "note"


@dataclass(frozen=True)
class TableSpec:
    """一张表的列约定。

    ``required`` 是必需列（缺了就报错，不静默补空）；``optional`` 是可选列
    （缺了整表按空值处理，但要留结构说明）；``aliases`` 是同义列名 ——
    不同 HIS 厂商对同一列叫法不一样（「住院流水号」/「住院号」）。
    """

    entity: str
    label: str
    required: Tuple[str, ...]
    optional: Tuple[str, ...] = ()
    aliases: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    optional_sheet: bool = False

    def accepted(self, canonical: str) -> Tuple[str, ...]:
        """规范列名 + 别名（精确名优先，别名靠后）。"""
        return (canonical,) + tuple(self.aliases.get(canonical, ()))


FEE_SPEC = TableSpec(
    entity=ENTITY_FEE,
    label="费用明细",
    required=("费用行号", "住院号", "项目编码", "项目名称", "金额", "发生时间"),
    optional=("计费方式", "费用类别14", "医嘱号"),
    aliases={
        "住院号": ("住院流水号", "住院号码"),
        "项目编码": ("收费项目编码", "项目代码"),
        "项目名称": ("收费项目名称", "项目名"),
        "金额": ("费用金额", "金额(元)"),
        "发生时间": ("记账时间", "收费时间"),
        "医嘱号": ("医嘱编号", "医嘱号码"),
    },
)

ORDER_SPEC = TableSpec(
    entity=ENTITY_ORDER,
    label="医嘱",
    required=("医嘱号", "住院号", "项目编码", "医嘱内容", "开立时间", "医嘱科室"),
    optional=("开立医生", "医嘱状态"),
    aliases={
        "住院号": ("住院流水号", "住院号码"),
        "医嘱号": ("医嘱编号", "医嘱号码"),
        "项目编码": ("收费项目编码", "项目代码"),
        "医嘱内容": ("医嘱名称", "内容"),
        "开立时间": ("开嘱时间", "医嘱时间"),
        "医嘱科室": ("开立科室",),
    },
)

EXEC_SPEC = TableSpec(
    entity=ENTITY_EXECUTION,
    label="护理执行",
    required=("执行号", "医嘱号", "执行时间"),
    optional=("执行护士", "执行科室", "执行结果"),
    aliases={
        "执行号": ("执行记录号",),
        "医嘱号": ("医嘱编号", "医嘱号码"),
        "执行时间": ("实际执行时间",),
        "执行护士": ("执行人",),
    },
)

NOTE_SPEC = TableSpec(
    entity=ENTITY_NOTE,
    label="病历文书",
    required=("文书号", "住院号", "文书类型", "文书内容", "文书时间"),
    optional=("作者",),
    aliases={
        "住院号": ("住院流水号", "住院号码"),
        "文书号": ("文书编号", "文档号"),
        "文书类型": ("文书名称", "文种"),
        "文书内容": ("内容", "正文"),
        "文书时间": ("记录时间", "书写时间"),
    },
    optional_sheet=True,
)

#: 兼容旧名：原先叫 SheetSpec，现在四张表与 csv 猜表共用同一份列约定
SheetSpec = TableSpec

#: 投递文件里的四张表（顺序即读取顺序）
SHEET_SPECS: Dict[str, TableSpec] = {
    FEE_SPEC.label: FEE_SPEC,
    ORDER_SPEC.label: ORDER_SPEC,
    EXEC_SPEC.label: EXEC_SPEC,
    NOTE_SPEC.label: NOTE_SPEC,
}

#: csv 形态按表结构猜 spec 时逐个试
ALL_SPECS: Tuple[TableSpec, ...] = (FEE_SPEC, ORDER_SPEC, EXEC_SPEC, NOTE_SPEC)


# ---------------------------------------------------------------------------
# 内部结构与端口
# ---------------------------------------------------------------------------


@dataclass
class AdapterResult:
    """三路取数统一产出的内部结构。

    * 实体：四类，字段口径与 ``models.py`` 完全一致；
    * 脏数据区：解析阶段就判脏的行，带 HIS 行号与原因，**不进索引**；
    * 结构说明：缺可选列、重复表头、合并表头等表结构层面的提示。
    """

    source: str = ""
    source_path: Optional[Path] = None
    fee_lines: List[FeeLine] = field(default_factory=list)
    orders: List[OrderRef] = field(default_factory=list)
    executions: List[ExecutionRef] = field(default_factory=list)
    notes: List[NoteSnippet] = field(default_factory=list)
    dirty_rows: List[DirtyRow] = field(default_factory=list)
    structural_notes: List[StructuralNote] = field(default_factory=list)
    #: 形态特有元信息（如 HIS 正式接口的回执号与抓取时刻），业务层可读
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def entities(self) -> Dict[str, List[Any]]:
        """按实体种类分组（索引层只认这个结构）。"""
        return {
            ENTITY_FEE: self.fee_lines,
            ENTITY_ORDER: self.orders,
            ENTITY_EXECUTION: self.executions,
            ENTITY_NOTE: self.notes,
        }

    @property
    def is_clean(self) -> bool:
        """一行脏数据都没有才算干净（不干净也能出结论，但界面要标出来）。"""
        return not self.dirty_rows

    def counts(self) -> Dict[str, int]:
        return {name: len(items) for name, items in self.entities.items()}

    def add_entity(self, kind: str, entity: Any) -> None:
        """把一个实体放进对应列表（各形态的实体构造都走这里）。"""
        if kind == ENTITY_FEE:
            self.fee_lines.append(entity)
        elif kind == ENTITY_ORDER:
            self.orders.append(entity)
        elif kind == ENTITY_EXECUTION:
            self.executions.append(entity)
        elif kind == ENTITY_NOTE:
            self.notes.append(entity)
        else:  # pragma: no cover - 内部约定错误
            raise TypeError(f"未知实体种类：{kind}")

    def add_dirty(self, dirty: DirtyRow) -> None:
        """脏行进脏数据区 —— 绝不进实体列表（也就是绝不进索引）。"""
        self.dirty_rows.append(dirty)

    def add_note(self, note: StructuralNote) -> None:
        """表结构层面的提示（缺可选列、重复表头、合并表头……）。"""
        self.structural_notes.append(note)


@runtime_checkable
class FeeDataAdapter(Protocol):
    """取数适配端口。

    三种形态（投递文件 / Oracle 只读视图 / HIS 正式接口）实现同一个接口，
    归因主路径只认这个端口，不认具体形态 —— 换数据源不改业务代码。
    """

    name: str

    def describe(self) -> str:
        """一句话说明这个适配器连的是什么（给 doctor 与日志用）。"""
        ...

    def fetch(self) -> AdapterResult:
        """取数并归一成内部结构；失败抛 ``FeeError``，不返回半截结果。"""
        ...


def merge_results(results: Iterable[AdapterResult]) -> AdapterResult:
    """把多份结果合并成一份（一个投递目录 = 一份投递）。"""
    merged = AdapterResult(source="merged")
    for result in results:
        merged.source_path = merged.source_path or result.source_path
        merged.fee_lines.extend(result.fee_lines)
        merged.orders.extend(result.orders)
        merged.executions.extend(result.executions)
        merged.notes.extend(result.notes)
        merged.dirty_rows.extend(result.dirty_rows)
        merged.structural_notes.extend(result.structural_notes)
    return merged


# ---------------------------------------------------------------------------
# 值归一
# ---------------------------------------------------------------------------


def clean_text(value: Any) -> str:
    """单元格值 → 去空白文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_datetime(value: Any) -> Optional[datetime]:
    """时间归一：Excel 日期单元格 / 文本 / 日期序列号都认，统一 Asia/Shanghai。

    csv 里的时间是**文本**，所以文本形态必须比 xlsx 更宽：
    ``2026-03-12 10:05`` / ``2026/03/12 10:05:00`` / ``20260312100500``
    （HIS 常见的 14 位紧凑写法）/ ``46047.5``（Excel 序列号写成文本）。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=SHANGHAI_TZ)
        return value.astimezone(SHANGHAI_TZ)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_excel_serial(float(value))
    text = clean_text(value)
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y%m%d%H%M%S",
        "%Y%m%d",
    ):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=SHANGHAI_TZ)
        except ValueError:
            continue
    # 文本形态的 Excel 序列号
    try:
        serial = float(text)
    except ValueError:
        serial = None
    if serial is not None:
        return _from_excel_serial(serial)

    # ISO-8601（HIS 正式接口的常见写法：2026-03-12T09:20:00+08:00）
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ)


def _from_excel_serial(serial: float) -> Optional[datetime]:
    """Excel 日期序列号 → 带时区时间；不在合理区间返回 None。"""
    if 20000 < serial < 80000:  # 1954-08 ~ 2119-03 之间才算日期
        return (EXCEL_EPOCH + timedelta(days=serial)).replace(tzinfo=SHANGHAI_TZ)
    return None


def detect_encoding(raw: bytes) -> Tuple[str, str]:
    """探测投递文本文件的编码，返回 ``(编码, 判定依据)``。

    顺序：BOM → UTF-8 → GB18030 → GBK。GB18030 是 GBK 的超集，
    所以 GBK 文件会被 GB18030 接管（结果一致，只是判定依据写 GB18030）。

    真实坑：收费科从老 HIS 导出的 csv 多半是 GB18030，
    里面还夹着 GBK 编不出来的生僻字 —— 用 GBK 解必然炸，用 GB18030 才解得开。
    """
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig", "UTF-8 BOM"
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        raise EncodingError(
            "投递文件是 UTF-16 编码，请让收费科另存为 UTF-8 或 GB18030 的 CSV 后重投"
        )
    try:
        raw.decode("utf-8")
        return "utf-8", "UTF-8 无 BOM"
    except UnicodeDecodeError:
        pass
    for encoding in ("gb18030", "gbk"):
        try:
            raw.decode(encoding)
            return encoding, f"{encoding.upper()} 探测命中"
        except UnicodeDecodeError:
            continue
    raise EncodingError(
        "投递文件编码无法识别：UTF-8 与 GB18030 都解不开，"
        "请让收费科另存为 CSV(UTF-8) 后重投"
    )


# ---------------------------------------------------------------------------
# 表头识别与列解析
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HeaderInfo:
    """一次表头识别的结果。"""

    rows: Tuple[int, ...]
    columns: Dict[str, int]
    missing_required: Tuple[str, ...]
    missing_optional: Tuple[str, ...]
    names: Tuple[Tuple[str, ...], ...]

    @property
    def data_start(self) -> int:
        """数据行起始下标（表头最后一行的下一行）。"""
        return (self.rows[-1] + 1) if self.rows else 0

    @property
    def width(self) -> int:
        return len(self.names)


def _candidate_names(
    group: Sequence[Any], sub: Optional[Sequence[Any]], index: int
) -> Tuple[str, ...]:
    """一列的候选名。

    合并表头时一列有两个名字：分组名（横跨多列合并）与子列名；
    解析时任选其一命中即可，所以 ``项目信息/项目编码`` 与 ``项目编码`` 都认。
    """
    group_name = clean_text(group[index]) if index < len(group) else ""
    sub_name = ""
    if sub is not None and index < len(sub):
        sub_name = clean_text(sub[index])
    names: List[str] = []
    if group_name and sub_name and group_name != sub_name:
        names.append(f"{group_name}/{sub_name}")
    for name in (sub_name, group_name):
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _header_from_rows(
    rows: Sequence[Sequence[Any]],
    group_index: int,
    sub_index: Optional[int],
    spec: TableSpec,
) -> HeaderInfo:
    """按给定行（或行对）解析列映射。"""
    group = rows[group_index]
    sub = rows[sub_index] if sub_index is not None and sub_index != group_index else None
    width = max(len(group), len(sub) if sub is not None else 0)
    names = [_candidate_names(group, sub, index) for index in range(width)]
    columns, missing, missing_optional = _resolve_columns(names, spec)
    used = (group_index,) if sub is None else (group_index, sub_index)
    return HeaderInfo(
        rows=used,
        columns=columns,
        missing_required=tuple(missing),
        missing_optional=tuple(missing_optional),
        names=tuple(names),
    )


def _resolve_columns(
    names: Sequence[Tuple[str, ...]], spec: TableSpec
) -> Tuple[Dict[str, int], List[str], List[str]]:
    """规范列名 → 列下标；返回 (映射, 缺失必需列, 缺失可选列)。"""
    columns: Dict[str, int] = {}
    missing: List[str] = []
    for canonical in spec.required:
        index = _find_column(names, canonical, spec)
        if index is None:
            missing.append(canonical)
        else:
            columns[canonical] = index
    missing_optional: List[str] = []
    for canonical in spec.optional:
        index = _find_column(names, canonical, spec)
        if index is None:
            missing_optional.append(canonical)
        else:
            columns[canonical] = index
    return columns, missing, missing_optional


def _find_column(
    names: Sequence[Tuple[str, ...]], canonical: str, spec: TableSpec
) -> Optional[int]:
    """找规范列（或其别名）所在列下标；精确名优先，别名靠后。"""
    for wanted in spec.accepted(canonical):
        for index, candidates in enumerate(names):
            if wanted in candidates:
                return index
    return None


def detect_header(
    rows: Sequence[Sequence[Any]], spec: TableSpec, *, max_scan: int = MAX_HEADER_SCAN
) -> HeaderInfo:
    """在已知表结构的表里找表头行。

    支持三种真实形态：单行表头、**两行合并表头**（分组名 + 子列名）、
    表头前有标题 / 说明行（往下找）。返回缺列最多的那个候选，
    由调用方决定是报错还是降级。
    """
    limit = min(max_scan, len(rows))
    best: Optional[HeaderInfo] = None
    for index in range(limit):
        single = _header_from_rows(rows, index, None, spec)
        if not single.missing_required:
            return single
        if best is None or len(single.missing_required) < len(best.missing_required):
            best = single
        if index + 1 < len(rows):
            pair = _header_from_rows(rows, index, index + 1, spec)
            if not pair.missing_required:
                return pair
            if len(pair.missing_required) < len(best.missing_required):
                best = pair
    return best if best is not None else HeaderInfo((), {}, (), (), ())


def detect_table(
    rows: Sequence[Sequence[Any]],
    specs: Sequence[TableSpec] = ALL_SPECS,
    *,
    max_scan: int = MAX_HEADER_SCAN,
) -> Tuple[TableSpec, HeaderInfo]:
    """csv 形态专用：表结构未知，先猜是哪张表。

    猜法：逐行 × 逐 spec × 单行/两行表头试一遍，取缺列最少者；
    完全命中就立刻返回。
    """
    limit = min(max_scan, len(rows))
    best: Optional[Tuple[int, int, TableSpec, HeaderInfo]] = None
    for index in range(limit):
        for spec in specs:
            for sub in (None, index + 1 if index + 1 < len(rows) else None):
                info = _header_from_rows(rows, index, sub, spec)
                if not info.missing_required:
                    return spec, info
                score = len(info.missing_required)
                if best is None or score < best[0]:
                    best = (score, index, spec, info)
    if best is None:
        raise DropFileFormatError("投递文件里找不到表头行")
    _, _, spec, info = best
    raise DropFileFormatError(
        f"csv 表结构无法识别：按「{spec.label}」解析缺必需列 "
        f"{'、'.join(info.missing_required) or '（无）'}",
        sheet=spec.label,
        missing=list(info.missing_required),
    )


# ---------------------------------------------------------------------------
# 行 → 实体（xlsx 与 csv 共用）
# ---------------------------------------------------------------------------


def build_entity_from_row(
    spec: TableSpec, values: Mapping[str, Any], ref: str
) -> Tuple[Optional[Any], Optional[DirtyRow]]:
    """把一行原始值变成实体或脏行。

    判脏顺序是刻意的：**先看必填列有没有值，再看金额，再看时间**，
    这样收费员看到的理由永远是「最先出问题的那一项」，而不是一串校验器报错。
    """
    if spec.entity == ENTITY_FEE:
        return _build_fee(values, ref)
    if spec.entity == ENTITY_ORDER:
        return _build_order(values, ref)
    if spec.entity == ENTITY_EXECUTION:
        return _build_execution(values, ref)
    if spec.entity == ENTITY_NOTE:
        return _build_note(values, ref)
    raise TypeError(f"未知表种类：{spec.entity}")


def _missing(values: Mapping[str, Any], columns: Sequence[str]) -> List[str]:
    return [column for column in columns if not clean_text(values.get(column))]


def _build_fee(
    values: Mapping[str, Any], ref: str
) -> Tuple[Optional[FeeLine], Optional[DirtyRow]]:
    missing = _missing(values, ("费用行号", "住院号", "项目编码", "项目名称", "发生时间"))
    if missing:
        return None, _dirty(ref, ENTITY_FEE, f"缺列：{'、'.join(missing)}", values)

    raw_amount = values.get("金额")
    if raw_amount is None or clean_text(raw_amount) == "":
        return None, _dirty(ref, ENTITY_FEE, "金额为空", values)

    occurred_at = parse_datetime(values.get("发生时间"))
    if occurred_at is None:
        return None, _dirty(
            ref,
            ENTITY_FEE,
            f"发生时间无法解析：{clean_text(values.get('发生时间'))}",
            values,
        )

    fee, bad = build_entity(
        FeeLine,
        {
            "fee_line_id": clean_text(values.get("费用行号")),
            "admission_no": clean_text(values.get("住院号")),
            "item_code": clean_text(values.get("项目编码")),
            "item_name": clean_text(values.get("项目名称")),
            "amount": raw_amount,
            "charge_type": clean_text(values.get("计费方式")),
            "occurred_at": occurred_at,
            "category_14": clean_text(values.get("费用类别14")),
            "source_row_ref": ref,
            "order_no": clean_text(values.get("医嘱号")),
        },
        entity=ENTITY_FEE,
        source_row_ref=ref,
    )
    if fee is not None:
        return fee, None
    return None, bad


def _build_order(
    values: Mapping[str, Any], ref: str
) -> Tuple[Optional[OrderRef], Optional[DirtyRow]]:
    missing = _missing(
        values, ("医嘱号", "住院号", "项目编码", "医嘱内容", "开立时间", "医嘱科室")
    )
    if missing:
        return None, _dirty(ref, ENTITY_ORDER, f"缺列：{'、'.join(missing)}", values)

    order_time = parse_datetime(values.get("开立时间"))
    if order_time is None:
        return None, _dirty(
            ref,
            ENTITY_ORDER,
            f"开立时间无法解析：{clean_text(values.get('开立时间'))}",
            values,
        )

    order, bad = build_entity(
        OrderRef,
        {
            "order_no": clean_text(values.get("医嘱号")),
            "admission_no": clean_text(values.get("住院号")),
            "item_code": clean_text(values.get("项目编码")),
            "order_content": clean_text(values.get("医嘱内容")),
            "order_time": order_time,
            "order_dept": clean_text(values.get("医嘱科室")),
            "order_doctor": clean_text(values.get("开立医生")),
            "order_status": clean_text(values.get("医嘱状态")),
            "source_row_ref": ref,
        },
        entity=ENTITY_ORDER,
        source_row_ref=ref,
    )
    if order is not None:
        return order, None
    return None, bad


def _build_execution(
    values: Mapping[str, Any], ref: str
) -> Tuple[Optional[ExecutionRef], Optional[DirtyRow]]:
    missing = _missing(values, ("执行号", "医嘱号", "执行时间"))
    if missing:
        return None, _dirty(ref, ENTITY_EXECUTION, f"缺列：{'、'.join(missing)}", values)

    exec_time = parse_datetime(values.get("执行时间"))
    if exec_time is None:
        return None, _dirty(
            ref,
            ENTITY_EXECUTION,
            f"执行时间无法解析：{clean_text(values.get('执行时间'))}",
            values,
        )

    execution, bad = build_entity(
        ExecutionRef,
        {
            "execution_no": clean_text(values.get("执行号")),
            "order_no": clean_text(values.get("医嘱号")),
            "exec_time": exec_time,
            "exec_nurse": clean_text(values.get("执行护士")),
            "exec_dept": clean_text(values.get("执行科室")),
            "exec_result": clean_text(values.get("执行结果")),
            "source_row_ref": ref,
        },
        entity=ENTITY_EXECUTION,
        source_row_ref=ref,
    )
    if execution is not None:
        return execution, None
    return None, bad


def _build_note(
    values: Mapping[str, Any], ref: str
) -> Tuple[Optional[NoteSnippet], Optional[DirtyRow]]:
    missing = _missing(values, ("文书号", "住院号", "文书类型", "文书内容", "文书时间"))
    if missing:
        return None, _dirty(ref, ENTITY_NOTE, f"缺列：{'、'.join(missing)}", values)

    note_time = parse_datetime(values.get("文书时间"))
    if note_time is None:
        return None, _dirty(
            ref,
            ENTITY_NOTE,
            f"文书时间无法解析：{clean_text(values.get('文书时间'))}",
            values,
        )

    note, bad = build_entity(
        NoteSnippet,
        {
            "note_id": clean_text(values.get("文书号")),
            "admission_no": clean_text(values.get("住院号")),
            "note_type": clean_text(values.get("文书类型")),
            "segment": clean_text(values.get("文书内容")),
            "note_time": note_time,
            "author": clean_text(values.get("作者")),
            "source_row_ref": ref,
        },
        entity=ENTITY_NOTE,
        source_row_ref=ref,
    )
    if note is not None:
        return note, None
    return None, bad


def _dirty(
    ref: str, entity: str, reason: str, values: Mapping[str, Any]
) -> DirtyRow:
    """解析阶段判脏：留档带 HIS 行号与原因，留档内容已脱敏。"""
    return make_dirty_row(
        entity=entity,
        reason=reason,
        values=dict(values),
        source_row_ref=ref,
    )


def row_values(
    row: Sequence[Any], columns: Mapping[str, int]
) -> Dict[str, Any]:
    """按列映射取出这一行的值（越界的列按缺列处理，交给判脏逻辑）。"""
    values: Dict[str, Any] = {}
    for name, index in columns.items():
        values[name] = row[index] if index < len(row) else None
    return values


__all__ = [
    "ALL_SPECS",
    "ENTITY_EXECUTION",
    "ENTITY_FEE",
    "ENTITY_NOTE",
    "ENTITY_ORDER",
    "ERROR_SPECS",
    "EXEC_SPEC",
    "SEVERITY_ERROR",
    "SEVERITY_WARNING",
    "EncodingError",
    "ErrorCode",
    "ErrorSpec",
    "FEE_SPEC",
    "FeeDataAdapter",
    "FeeError",
    "NOTE_SPEC",
    "ORDER_SPEC",
    "SHEET_SPECS",
    "AdapterResult",
    "DropFileFormatError",
    "HeaderInfo",
    "TableSpec",
    "build_entity_from_row",
    "clean_text",
    "detect_encoding",
    "detect_header",
    "detect_table",
    "error_spec",
    "merge_results",
    "parse_datetime",
    "row_values",
]
