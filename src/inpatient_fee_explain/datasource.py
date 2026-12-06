"""常驻服务的数据源装配：按住院号取一次数，归一成一次归因的输入。

取数形态有三种（投递文件 / HIS 只读视图 / HIS 正式接口），常驻服务只认
**端口**：本模块按环境变量挑一个形态装上，归因主路径一行不改。

三条硬规矩：

1. **默认启动路径不得指向本地替身** —— 凭据位全从环境变量读，没有就明说
   缺哪一项（``FeeError`` 带错误码与中文处置提示），不塞默认地址；
2. **数据源不可用就不出结论** —— 取数失败走 ``degrade.fetch_with_degrade``，
   产出 ``数据源不可用`` 与「本次无数据」，**不拿旧缓存冒充新数据**；
3. **明文住院号只在内存里活** —— 本模块不做任何落盘，落盘一律是加盐 HMAC。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .adapters.base import AdapterResult, ErrorCode, FeeError, merge_results
from .adapters.db_oracle import OracleViewAdapter
from .adapters.dropfile import read_sample_directory
from .adapters.his_api import HisApiAdapter
from .degrade import FetchOutcome, SourceCache, fetch_with_degrade
from .models import FeeLine
from .workflow.steps import AttributionData

#: 取数形态的环境变量与取值
ENV_DATA_SOURCE = "FEE_DATA_SOURCE"
ENV_DROP_DIR = "FEE_DROP_DIR"

MODE_AUTO = "auto"
MODE_DROPFILE = "dropfile"
MODE_ORACLE = "oracle"
MODE_HIS_API = "his_api"

#: 形态 → 展示名（界面与 /api/v1/health 用）
MODE_LABEL: Dict[str, str] = {
    MODE_DROPFILE: "收费科投递文件（xlsx/csv）",
    MODE_ORACLE: "HIS 只读视图（Oracle）",
    MODE_HIS_API: "HIS 正式接口",
}

#: 自动挑选形态时看的凭据位
ENV_HIS_API_BASE_URL = "HIS_API_BASE_URL"
ENV_HIS_DB_DSN = "HIS_DB_DSN"

#: 三种形态的合法取值
VALID_MODES: Tuple[str, ...] = (MODE_AUTO, MODE_DROPFILE, MODE_ORACLE, MODE_HIS_API)


def resolve_mode(env: Mapping[str, str]) -> str:
    """定取数形态。

    显式配了 ``FEE_DATA_SOURCE`` 就照配的来（写错值直接报错，不猜）；
    没配就按凭据位自动挑：正式接口 > 只读视图 > 投递目录。
    """
    raw = (env.get(ENV_DATA_SOURCE) or "").strip().lower()
    if raw:
        if raw not in VALID_MODES:
            raise FeeError(
                f"{ENV_DATA_SOURCE} 的取值不认：{raw}"
                f"（可选 {'、'.join(VALID_MODES)}）",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
            )
        return raw
    if (env.get(ENV_HIS_API_BASE_URL) or "").strip():
        return MODE_HIS_API
    if (env.get(ENV_HIS_DB_DSN) or "").strip():
        return MODE_ORACLE
    return MODE_DROPFILE


def slice_for_admission(result: AdapterResult, admission_no: str) -> AdapterResult:
    """把一份投递结果切成「本次住院」的那一片。

    投递目录里躺着几十笔住院，整目录读进来再切是唯一稳妥的做法
    （费用行与医嘱在同一个工作簿里，分开读会互相找不到）。

    * 费用行 / 医嘱 / 文书带住院号，按住院号切；
    * **护理执行不带住院号**，按「本次住院的医嘱号」挂过来 ——
      挂不上的执行记录不属于本次住院，直接丢（不猜归属）。
    """
    wanted = (admission_no or "").strip()
    fees: List[FeeLine] = [
        fee for fee in result.fee_lines if fee.admission_no == wanted
    ]
    orders = [order for order in result.orders if order.admission_no == wanted]
    order_numbers = {order.order_no for order in orders}
    executions = [
        execution
        for execution in result.executions
        if execution.order_no in order_numbers
    ]
    notes = [note for note in result.notes if note.admission_no == wanted]

    sliced = AdapterResult(
        source=result.source,
        source_path=result.source_path,
        fee_lines=fees,
        orders=orders,
        executions=executions,
        notes=notes,
        dirty_rows=list(result.dirty_rows),
        structural_notes=list(result.structural_notes),
        meta=dict(result.meta),
    )
    return sliced


@dataclass
class DropDirectoryAdapter:
    """投递目录适配器 —— 端口 ``FeeDataAdapter`` 的实现。

    目录里 xlsx 一份工作簿就是一份投递；csv 一张表一个文件，整个目录的
    csv 合并成一份投递（分开读的话费用行找不到医嘱与执行记录）。
    """

    directory: Path
    name: str = "dropfile"

    def describe(self) -> str:
        return f"{MODE_LABEL[MODE_DROPFILE]}：{self.directory}"

    def fetch(self) -> AdapterResult:
        results = read_sample_directory(self.directory)
        if not results:
            raise FeeError(
                f"投递目录里没有可读的投递文件：{self.directory}",
                code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
                retryable=False,
            )
        merged = merge_results(results)
        merged.source = str(self.directory)
        merged.source_path = Path(self.directory)
        return merged


@dataclass
class DataSourceSettings:
    """数据源装配参数（全部来自环境变量）。"""

    mode: str = MODE_DROPFILE
    drop_dir: Optional[Path] = None
    env: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        drop_dir: Optional[Path] = None,
    ) -> "DataSourceSettings":
        source: Mapping[str, str] = os.environ if env is None else env
        raw_dir = (source.get(ENV_DROP_DIR) or "").strip()
        directory = Path(drop_dir) if drop_dir is not None else (
            Path(raw_dir) if raw_dir else None
        )
        return cls(mode=resolve_mode(source), drop_dir=directory, env=dict(source))

    @property
    def label(self) -> str:
        return MODE_LABEL.get(self.mode, self.mode)


class AdmissionDataProvider:
    """按住院号取一次数，产出 ``AttributionData`` 或一条「本次无数据」。

    ``adapter_factory`` 只给测试注入用（协议替身）；产品路径上不传，
    按 ``settings.mode`` 装真实适配器。
    """

    def __init__(
        self,
        settings: DataSourceSettings,
        *,
        adapter_factory: Optional[Callable[[str], Any]] = None,
        cache: Optional[SourceCache] = None,
    ) -> None:
        self.settings = settings
        self._adapter_factory = adapter_factory
        self.cache = cache if cache is not None else SourceCache()

    # -- 形态 ----------------------------------------------------------------

    def describe(self) -> str:
        """一句话说明当前连的是什么（给 /api/v1/health 与日志用）。"""
        if self._adapter_factory is not None:
            return "注入的取数适配器（测试替身）"
        if self.settings.mode == MODE_DROPFILE:
            directory = self.settings.drop_dir
            return f"{MODE_LABEL[MODE_DROPFILE]}：{directory or f'{ENV_DROP_DIR} 未配置'}"
        if self.settings.mode == MODE_ORACLE:
            return f"{MODE_LABEL[MODE_ORACLE]}：{ENV_HIS_DB_DSN}"
        return f"{MODE_LABEL[MODE_HIS_API]}：{ENV_HIS_API_BASE_URL}"

    def build_adapter(self, admission_no: str) -> Any:
        """按形态装一个适配器（端口实现）。"""
        if self._adapter_factory is not None:
            return self._adapter_factory(admission_no)
        mode = self.settings.mode
        if mode == MODE_ORACLE:
            return OracleViewAdapter(admission_no=admission_no, env=dict(self.settings.env))
        if mode == MODE_HIS_API:
            return HisApiAdapter(admission_no=admission_no, env=dict(self.settings.env))
        directory = self.settings.drop_dir
        if directory is None:
            raise FeeError(
                f"投递目录未配置：请设置 {ENV_DROP_DIR} 指向收费科投递目录，"
                f"或设置 {ENV_DATA_SOURCE} 指定别的取数形态。",
                code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
                retryable=False,
            )
        return DropDirectoryAdapter(Path(directory))

    # -- 取数 ----------------------------------------------------------------

    def fetch(self, admission_no: str) -> Tuple[FetchOutcome, Optional[AdapterResult]]:
        """取一次数。

        返回 ``(取数结论, 本次住院的那一片)``；取数失败时第二项恒为 ``None``
        —— 拿不到就是拿不到，不拿缓存顶替。
        """
        adapter = self.build_adapter(admission_no)
        outcome = fetch_with_degrade(adapter, cache=self.cache)
        if not outcome.available or outcome.result is None:
            return outcome, None

        result = outcome.result
        if self.settings.mode == MODE_DROPFILE or self._adapter_factory is not None:
            result = slice_for_admission(result, admission_no)
        if not result.fee_lines:
            raise FeeError(
                f"查不到住院号 {admission_no} 的费用明细："
                "数据源里没有这次住院的记录（本次不出结论）。",
                code=ErrorCode.NOT_FOUND,
                retryable=False,
            )
        return outcome, result

    def attribution_data(
        self,
        admission_no: str,
        result: AdapterResult,
        *,
        recall_channels: Optional[List[Any]] = None,
        stay_days_mode: str = "charge",
    ) -> AttributionData:
        """把取数结果装成一次归因的输入。"""
        return AttributionData(
            admission_no=admission_no,
            fee_lines=list(result.fee_lines),
            orders=list(result.orders),
            executions=list(result.executions),
            notes=list(result.notes),
            admission=None,
            recall_channels=list(recall_channels or []),
            stay_days_mode=stay_days_mode,
        )


__all__ = [
    "ENV_DATA_SOURCE",
    "ENV_DROP_DIR",
    "MODE_AUTO",
    "MODE_DROPFILE",
    "MODE_HIS_API",
    "MODE_LABEL",
    "MODE_ORACLE",
    "VALID_MODES",
    "AdmissionDataProvider",
    "DataSourceSettings",
    "DropDirectoryAdapter",
    "resolve_mode",
    "slice_for_admission",
]
