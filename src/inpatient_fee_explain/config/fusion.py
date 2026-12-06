"""融合配置：RRF penalty、通道权重与截断条数（外置可更新）。

**为什么要外置**：三路召回的相对可信度是**院内口径**，不是数学常量。

* 精确键那一路给的是主键级证据 —— 命中就是命中；
* 中文 BM25 那一路给的是「说得像不像」，吃医嘱书写规范的亏；
* 项目内涵类别那一路给的是字典口径，吃院内内涵矩阵覆盖率的亏。

哪一路更可信取决于本院 HIS 的数据质量：医嘱内容写得规范的院，BM25 权重
可以往上提；内涵矩阵维护得勤的院，类别那一路可以往上提。所以 penalty
（名次折扣）与通道权重都放在配置里，由信息科按院调，**代码里不写死院务判断**。

加载优先级：显式路径 > 环境变量 ``FEE_FUSE_CONFIG_FILE`` > 随包基线
``fusion.json``；再叠加环境变量单项覆盖：

* ``FEE_FUSE_PENALTY`` —— 名次折扣（浮点，≥0）；
* ``FEE_FUSE_TOP_N`` —— 截断条数（整数，>0；0 = 不截断）；
* ``FEE_FUSE_WEIGHT_<通道>`` —— 单路权重，如 ``FEE_FUSE_WEIGHT_BM25=0.4``。

配置读不到或值非法时**回退默认值并留下人话说明**（``issues``），
不抛异常打断归因；非法值出现在环境变量里的处理与 BM25 参数一致。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

#: 融合配置文件的环境变量
FUSION_CONFIG_ENV = "FEE_FUSE_CONFIG_FILE"

#: penalty（名次折扣）的环境变量
FUSION_PENALTY_ENV = "FEE_FUSE_PENALTY"

#: 截断条数的环境变量
FUSION_TOP_N_ENV = "FEE_FUSE_TOP_N"

#: 单路权重环境变量的前缀（后缀即通道名，如 ``FEE_FUSE_WEIGHT_BM25``）
FUSION_WEIGHT_ENV_PREFIX = "FEE_FUSE_WEIGHT_"

#: 随包基线配置文件
BASELINE_FILE = Path(__file__).with_name("fusion.json")

#: 默认名次折扣（0 = 不做折扣）
DEFAULT_PENALTY = 0.0

#: 默认截断条数
DEFAULT_TOP_N = 20

#: 配置里没提到的通道，落到这个权重（不静默丢路）
DEFAULT_CHANNEL_WEIGHT = 0.2

#: 基线通道权重（与随包 ``fusion.json`` 一致；配置读不到时的兜底）
DEFAULT_CHANNEL_WEIGHTS: Dict[str, float] = {
    "exact": 0.5,
    "bm25": 0.3,
    "category": 0.2,
}


@dataclass(frozen=True)
class FusionConfig:
    """一次融合用的配置快照。

    * ``penalty`` —— RRF 名次折扣，分母为 ``rank + penalty + 1``；
    * ``channel_weights`` —— 每路召回的权重（显式配 0 即停用该路）；
    * ``default_channel_weight`` —— 配置没提到的通道用这个权重，
      **不静默丢路**（否则新加一路召回就悄悄不参与融合了）；
    * ``top_n`` —— 截断条数，``0`` 表示不截断；
    * ``issues`` —— 配置读不到 / 值非法时留下的人话说明。
    """

    penalty: float = DEFAULT_PENALTY
    top_n: int = DEFAULT_TOP_N
    default_channel_weight: float = DEFAULT_CHANNEL_WEIGHT
    channel_weights: Mapping[str, float] = field(default_factory=dict)
    source: str = ""
    issues: Tuple[str, ...] = ()

    def weight_of(self, channel: str) -> float:
        """取某一路的权重。显式配 0 的通道返回 0（该路被停用）。"""
        name = str(channel or "").strip()
        if name in self.channel_weights:
            return float(self.channel_weights[name])
        return float(self.default_channel_weight)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "penalty": self.penalty,
            "top_n": self.top_n,
            "default_channel_weight": self.default_channel_weight,
            "channel_weights": dict(self.channel_weights),
            "source": self.source,
            "issues": list(self.issues),
        }


def _env_float(name: str, default: float, issues: list) -> float:
    """读环境变量里的浮点数；读不到或不是数就回退默认（不抛异常）。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        issues.append(f"环境变量 {name} 不是数字，已回退默认值 {default}")
        return default
    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        issues.append(f"环境变量 {name} 不是有限数，已回退默认值 {default}")
        return default
    return value


def _env_int(name: str, default: int, issues: list) -> int:
    """读环境变量里的整数；读不到或不是整数就回退默认（不抛异常）。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        issues.append(f"环境变量 {name} 不是整数，已回退默认值 {default}")
        return default


def _channel_weights_from_env(base: Mapping[str, float], issues: list) -> Dict[str, float]:
    """叠加 ``FEE_FUSE_WEIGHT_<通道>`` 单项覆盖。"""
    weights = dict(base)
    for key, raw in os.environ.items():
        if not key.startswith(FUSION_WEIGHT_ENV_PREFIX):
            continue
        channel = key[len(FUSION_WEIGHT_ENV_PREFIX) :].strip().lower()
        if not channel:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            issues.append(f"环境变量 {key} 不是数字，权重未变更")
            continue
        weights[channel] = value
    return weights


def _parse(raw: Mapping[str, Any], source: str, issues: list) -> FusionConfig:
    """把配置文件的原始字典解析成 :class:`FusionConfig`（非法值回退默认）。"""
    penalty = raw.get("penalty", DEFAULT_PENALTY)
    try:
        penalty = float(penalty)
    except (TypeError, ValueError):
        issues.append(f"配置 penalty 不是数字，已回退默认值 {DEFAULT_PENALTY}")
        penalty = DEFAULT_PENALTY
    if penalty < 0:
        issues.append(f"配置 penalty 不能为负（当前 {penalty}），已回退默认值 {DEFAULT_PENALTY}")
        penalty = DEFAULT_PENALTY

    top_n = raw.get("top_n", DEFAULT_TOP_N)
    try:
        top_n = int(top_n)
    except (TypeError, ValueError):
        issues.append(f"配置 top_n 不是整数，已回退默认值 {DEFAULT_TOP_N}")
        top_n = DEFAULT_TOP_N
    if top_n < 0:
        issues.append(f"配置 top_n 不能为负（当前 {top_n}），已回退默认值 {DEFAULT_TOP_N}")
        top_n = DEFAULT_TOP_N

    default_weight = raw.get("default_channel_weight", DEFAULT_CHANNEL_WEIGHT)
    try:
        default_weight = float(default_weight)
    except (TypeError, ValueError):
        issues.append(
            f"配置 default_channel_weight 不是数字，已回退默认值 {DEFAULT_CHANNEL_WEIGHT}"
        )
        default_weight = DEFAULT_CHANNEL_WEIGHT
    if default_weight < 0:
        issues.append("配置 default_channel_weight 不能为负，已回退默认值")
        default_weight = DEFAULT_CHANNEL_WEIGHT

    weights: Dict[str, float] = dict(DEFAULT_CHANNEL_WEIGHTS)
    raw_weights = raw.get("channel_weights") or {}
    if isinstance(raw_weights, Mapping):
        for channel, value in raw_weights.items():
            name = str(channel or "").strip().lower()
            if not name:
                continue
            try:
                weight = float(value)
            except (TypeError, ValueError):
                issues.append(f"配置 channel_weights.{name} 不是数字，该路权重未变更")
                continue
            if weight < 0:
                issues.append(f"配置 channel_weights.{name} 不能为负，该路权重未变更")
                continue
            weights[name] = weight
    else:
        issues.append("配置 channel_weights 不是字典，已用基线权重")

    return FusionConfig(
        penalty=penalty,
        top_n=top_n,
        default_channel_weight=default_weight,
        channel_weights=weights,
        source=source,
        issues=tuple(issues),
    )


def load_fusion_config(path: Optional[Any] = None) -> FusionConfig:
    """读融合配置。

    优先级：显式路径 > 环境变量 ``FEE_FUSE_CONFIG_FILE`` > 随包基线
    ``fusion.json``。文件读不到 / 解析不了时**回退基线并留下人话说明**，
    不抛异常打断归因。最后叠加环境变量单项覆盖。
    """
    issues: list = []
    candidate: Optional[Path] = None
    if path is not None:
        candidate = Path(path)
    elif os.environ.get(FUSION_CONFIG_ENV):
        candidate = Path(os.environ[FUSION_CONFIG_ENV])
    else:
        candidate = BASELINE_FILE

    raw: Mapping[str, Any] = {}
    source = str(candidate)
    try:
        if not candidate.is_file():
            issues.append(f"融合配置文件不存在（{candidate}），已用基线默认值")
            raw = {}
        else:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(payload, Mapping):
                issues.append(f"融合配置文件不是字典（{candidate}），已用基线默认值")
                raw = {}
            else:
                raw = payload
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        issues.append(f"融合配置文件读不到（{candidate}：{exc}），已用基线默认值")
        raw = {}

    config = _parse(raw, source, issues)

    # 环境变量单项覆盖盖在文件之上
    penalty = _env_float(FUSION_PENALTY_ENV, config.penalty, issues)
    if penalty < 0:
        issues.append(f"环境变量 {FUSION_PENALTY_ENV} 不能为负，已回退 {config.penalty}")
        penalty = config.penalty
    top_n = _env_int(FUSION_TOP_N_ENV, config.top_n, issues)
    if top_n < 0:
        issues.append(f"环境变量 {FUSION_TOP_N_ENV} 不能为负，已回退 {config.top_n}")
        top_n = config.top_n
    weights = _channel_weights_from_env(config.channel_weights, issues)

    return FusionConfig(
        penalty=penalty,
        top_n=top_n,
        default_channel_weight=config.default_channel_weight,
        channel_weights=weights,
        source=source,
        issues=tuple(config.issues) + tuple(issues),
    )


def default_fusion_config() -> FusionConfig:
    """直接给一份基线配置（不读文件、不读环境变量）。"""
    return FusionConfig(
        penalty=DEFAULT_PENALTY,
        top_n=DEFAULT_TOP_N,
        default_channel_weight=DEFAULT_CHANNEL_WEIGHT,
        channel_weights=dict(DEFAULT_CHANNEL_WEIGHTS),
        source="builtin",
    )


__all__ = [
    "BASELINE_FILE",
    "DEFAULT_CHANNEL_WEIGHT",
    "DEFAULT_CHANNEL_WEIGHTS",
    "DEFAULT_PENALTY",
    "DEFAULT_TOP_N",
    "FUSION_CONFIG_ENV",
    "FUSION_PENALTY_ENV",
    "FUSION_TOP_N_ENV",
    "FUSION_WEIGHT_ENV_PREFIX",
    "FusionConfig",
    "default_fusion_config",
    "load_fusion_config",
]
