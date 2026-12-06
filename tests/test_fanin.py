"""fan-in 等齐栅栏 + 单路失败降级的验收测试（任务 23）。

覆盖任务要求的三种情形，外加几条不能破的线：

1. **正常三路** —— 三路齐，结果集标「基于 3/3 路」，无降级；
2. **缺一路** —— 一路失败，其余两路照常出结果，标「基于 2/3 路」，
   名次折扣按剩余路数重算；
3. **两路缺席** —— 只剩一路，仍然出结果，标「基于 1/3 路」。

另外守住四条线：

* **栅栏等齐** —— 融合只在所有路都结束后才发生（注入的探针融合函数
  在被调用时能看到三路都已跑完）；
* **单路失败不中断** —— 注入抛异常的召回器，其余两路结果仍产出；
* **不静默** —— 缺席路数、缺席原因、折扣重算前后都写在结果集里，
  绝不悄悄按 2/3 路算却标 3/3；
* **出处不丢** —— 每条融合结果仍带 HIS 行号出处。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from inpatient_fee_explain.config.fusion import FusionConfig  # noqa: E402
from inpatient_fee_explain.index.fanin import (  # noqa: E402
    DEGRADED_PENALTY_STEP,
    STATUS_DISABLED,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_UNAVAILABLE,
    ChannelOutcome,
    FanInResult,
    collect,
    effective_penalty,
    fan_in,
)
from inpatient_fee_explain.index.recall_base import RecallHit  # noqa: E402

WEIGHTS: Dict[str, float] = {"exact": 0.5, "bm25": 0.3, "category": 0.2}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _hit(entity: str, key: str, ref: str, *, channel: str = "exact", text: str = "") -> RecallHit:
    """造一条召回片段（带 HIS 行号出处）。"""
    return RecallHit(
        entity=entity,
        entity_key=key,
        admission_hash="adm_hash_0001",
        source_row_ref=ref,
        text=text or f"{entity} {key}",
        channel=channel,
        score=1.0,
    )


class _FakeChannel:
    """可控的召回通道替身。"""

    channel = "exact"
    name = "精确键"

    def __init__(
        self,
        channel: str,
        name: str,
        hits: Sequence[RecallHit] = (),
        *,
        error: BaseException = None,
        unavailable: bool = False,
        status: str = "",
        recorder: List[str] = None,
        delay_marker: str = "",
    ) -> None:
        self.channel = channel
        self.name = name
        self._hits = list(hits)
        self._error = error
        self._unavailable = unavailable
        self._status = status
        self._recorder = recorder if recorder is not None else []
        self._delay_marker = delay_marker

    def search(self, **kwargs: Any) -> List[RecallHit]:
        self._recorder.append(self.channel)
        if self._delay_marker:
            # 用来验证「栅栏等齐」：此刻其他路还没跑完
            self._recorder.append(self._delay_marker)
        if self._error is not None:
            raise self._error
        if self._unavailable:
            return _UnavailableResult(self._status or "字典不可用")
        return list(self._hits)


class _UnavailableResult:
    """通道自报不可用时的返回形状（内涵类别那一路用）。"""

    def __init__(self, status: str) -> None:
        self.hits: List[RecallHit] = []
        self.available = False
        self.status = status


class _FeeErrorLike(Exception):
    """带 code / retryable 的错误（对齐适配层的错误契约）。"""

    def __init__(self, message: str, code: str, retryable: bool) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


def _cfg(penalty: float = 0.0, top_n: int = 20, weights: Mapping[str, float] = None) -> FusionConfig:
    return FusionConfig(
        penalty=penalty,
        top_n=top_n,
        default_channel_weight=0.2,
        channel_weights=dict(weights or WEIGHTS),
        source="test",
    )


def _three_channels(recorder: List[str] = None) -> Dict[str, _FakeChannel]:
    """三路齐备的正常通道（每路两条片段，行号各不相同）。"""
    return {
        "exact": _FakeChannel(
            "exact",
            "精确键",
            [
                _hit("order", "ORD001", "医嘱!2", channel="exact"),
                _hit("execution", "EXE001", "护理执行!2", channel="exact"),
            ],
            recorder=recorder,
        ),
        "bm25": _FakeChannel(
            "bm25",
            "中文BM25",
            [
                _hit("fee", "FEE001", "费用明细!2", channel="bm25", text="静脉输液"),
                _hit("note", "NOTE001", "病历文书!2", channel="bm25", text="输液记录"),
            ],
            recorder=recorder,
        ),
        "category": _FakeChannel(
            "category",
            "项目内涵类别",
            [_hit("fee", "FEE002", "费用明细!3", channel="category", text="同类项目")],
            recorder=recorder,
        ),
    }


# ---------------------------------------------------------------------------
# 情形一：正常三路
# ---------------------------------------------------------------------------


def test_three_channels_available_no_degradation():
    """三路齐 → 「基于 3/3 路」，不降级，融合分与公式一致。"""
    result = fan_in(_three_channels(), config=_cfg())

    assert result.total_channels == 3
    assert result.available_channels == ("exact", "bm25", "category")
    assert result.missing_channels == ()
    assert result.failed_channels == ()
    assert result.degraded is False
    assert result.label == "基于 3/3 路"
    assert result.notice == "本次融合基于 3/3 路"
    assert result.penalty_adjusted is False
    assert result.base_penalty == result.effective_penalty == 0.0
    assert result.hit_count == 5


def test_three_channels_each_hit_keeps_source_row_ref():
    """每条融合结果都带 HIS 行号出处（依据卡要能点回原文行）。"""
    result = fan_in(_three_channels(), config=_cfg())

    refs = {hit.source_row_ref for hit in result.hits}
    assert {"医嘱!2", "护理执行!2", "费用明细!2", "病历文书!2", "费用明细!3"} <= refs
    for hit in result.hits:
        assert hit.source_row_ref
        assert hit.channels  # 每条都记着命中了哪几路


# ---------------------------------------------------------------------------
# 情形二：缺一路
# ---------------------------------------------------------------------------


def test_one_channel_failed_others_still_produce():
    """一路抛异常 → 其余两路照常出结果，标「基于 2/3 路」。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel(
        "bm25", "中文BM25", error=TimeoutError("这一路召回超时了")
    )

    result = fan_in(channels, config=_cfg())

    assert result.total_channels == 3
    assert result.available_channels == ("exact", "category")
    assert result.missing_channels == ("bm25",)
    assert result.degraded is True
    assert result.label == "基于 2/3 路"
    assert result.notice == "本次融合基于 2/3 路"
    # 其余两路的结果仍然产出（精确键 2 条 + 内涵类别 1 条）
    assert result.hit_count == 3
    refs = {hit.source_row_ref for hit in result.hits}
    assert {"医嘱!2", "护理执行!2", "费用明细!3"} <= refs


def test_failed_channel_records_reason_and_retryable():
    """缺席原因写进结果集：超时算可重试，权限错不可重试。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel(
        "bm25",
        "中文BM25",
        error=_FeeErrorLike("只读账号没权限", "AUTH_FAILED", False),
    )

    result = fan_in(channels, config=_cfg())

    assert len(result.failed_channels) == 1
    failure = result.failed_channels[0]
    assert failure.channel == "bm25"
    assert failure.name == "中文BM25"
    assert failure.error_type == "AUTH_FAILED"
    assert failure.retryable is False
    assert "没权限" in failure.message
    # 缺席说明要出现在摘要里（界面据此提示）
    assert any("中文BM25" in note for note in result.notes)


def test_timeout_is_retryable():
    """超时 → 可重试（界面可以提示「稍后重试」）。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel(
        "bm25", "中文BM25", error=TimeoutError("读取超时")
    )

    result = fan_in(channels, config=_cfg())

    assert result.failed_channels[0].error_type == "TIMEOUT_RETRYABLE"
    assert result.failed_channels[0].retryable is True


def test_missing_channel_recomputes_penalty_by_remaining_channels():
    """缺席一路 → 名次折扣按剩余路数重算（有据可查，不静默）。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel("bm25", "中文BM25", error=RuntimeError("炸了"))

    result = fan_in(channels, config=_cfg(penalty=0.0))

    assert result.base_penalty == 0.0
    assert result.effective_penalty == DEGRADED_PENALTY_STEP
    assert result.penalty_adjusted is True
    assert any("重算" in note for note in result.notes)


def test_penalty_recompute_keeps_rrf_formula_1_over_rank_plus_penalty_plus_one():
    """折扣重算后仍按 1/(rank+penalty+1) 算（公式没被改掉，只是 penalty 变了）。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel("bm25", "中文BM25", error=RuntimeError("炸了"))

    result = fan_in(channels, config=_cfg(penalty=0.0))

    # 缺席 1 路 → penalty = 1；rank 0 的片段分 = 1/(0+1+1) = 0.5
    top = result.hits[0]
    expected = 1.0 / (0 + result.effective_penalty + 1)
    assert top.rrf_scores["exact"] == pytest.approx(expected)
    # 三路齐时同一片段的分 = 1/(0+0+1) = 1.0（折扣没重算）
    full = fan_in(_three_channels(), config=_cfg(penalty=0.0))
    assert full.hits[0].rrf_scores["exact"] == pytest.approx(1.0)


def test_effective_penalty_zero_missing_keeps_base():
    """三路齐时折扣不变（兼容性：任务 22 的公式逐条相等）。"""
    assert effective_penalty(0.0, 0) == 0.0
    assert effective_penalty(2.0, 0) == 2.0
    assert effective_penalty(0.0, 2) == pytest.approx(2 * DEGRADED_PENALTY_STEP)


# ---------------------------------------------------------------------------
# 情形三：两路缺席
# ---------------------------------------------------------------------------


def test_two_channels_missing_single_channel_still_produces():
    """两路缺席 → 只剩一路，仍出结果，标「基于 1/3 路」。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel("bm25", "中文BM25", error=RuntimeError("炸了"))
    channels["category"] = _FakeChannel("category", "项目内涵类别", error=RuntimeError("也炸了"))

    result = fan_in(channels, config=_cfg())

    assert result.available_channels == ("exact",)
    assert result.missing_channels == ("bm25", "category")
    assert result.label == "基于 1/3 路"
    assert result.degraded is True
    assert result.hit_count == 2
    assert result.effective_penalty == pytest.approx(2 * DEGRADED_PENALTY_STEP)


def test_all_channels_missing_produces_no_hits_but_says_so():
    """三路全炸 → 不出依据，但要明说「基于 0/3 路」，不能装作有结论。"""
    channels = {
        name: _FakeChannel(name, label, error=RuntimeError("炸了"))
        for name, label in (("exact", "精确键"), ("bm25", "中文BM25"), ("category", "项目内涵类别"))
    }

    result = fan_in(channels, config=_cfg())

    assert result.hit_count == 0
    assert result.available_channels == ()
    assert result.label == "基于 0/3 路"
    assert result.degraded is True
    assert len(result.failed_channels) == 3


# ---------------------------------------------------------------------------
# 栅栏等齐
# ---------------------------------------------------------------------------


def test_barrier_fuses_only_after_all_channels_finished():
    """栅栏：所有路都跑完才进融合（不许先返回的那一路提前进）。"""
    recorder: List[str] = []
    channels = _three_channels(recorder)

    seen_at_fuse: Dict[str, Any] = {}

    def spy_fuse(channels_map, *, config=None, top_n=None):
        seen_at_fuse["ran"] = list(recorder)
        seen_at_fuse["channels"] = set(channels_map)
        return []

    result = fan_in(channels, config=_cfg(), fuse_fn=spy_fuse)

    # 融合被调用时，三路都已经在 recorder 里了
    assert set(seen_at_fuse["ran"]) >= {"exact", "bm25", "category"}
    assert seen_at_fuse["channels"] == {"exact", "bm25", "category"}
    assert result.hit_count == 0  # 探针没给结果


def test_collect_runs_every_channel_before_fuse():
    """采集段（栅栏前半段）逐路都调用过，缺席的那路也算跑过。"""
    recorder: List[str] = []
    channels = _three_channels(recorder)
    channels["bm25"] = _FakeChannel(
        "bm25", "中文BM25", error=RuntimeError("炸了"), recorder=recorder
    )

    outcomes = collect(channels, config=_cfg())

    assert {item.channel for item in outcomes} == {"exact", "bm25", "category"}
    assert set(recorder) == {"exact", "bm25", "category"}
    by_channel = {item.channel: item for item in outcomes}
    assert by_channel["exact"].status == STATUS_OK
    assert by_channel["bm25"].status == STATUS_FAILED
    assert by_channel["category"].status == STATUS_OK


# ---------------------------------------------------------------------------
# 其他不变量
# ---------------------------------------------------------------------------


def test_channel_self_reports_unavailable_is_treated_as_absent():
    """通道自报不可用（字典不可用）→ 缺席，不是「没查到」。"""
    channels = _three_channels()
    channels["category"] = _FakeChannel(
        "category", "项目内涵类别", unavailable=True, status="字典不可用"
    )

    result = fan_in(channels, config=_cfg())

    assert result.available_channels == ("exact", "bm25")
    assert result.label == "基于 2/3 路"
    assert result.failed_channels[0].error_type == "字典不可用"
    assert result.failed_channels[0].retryable is False


def test_zero_weight_channel_is_disabled_not_failed():
    """权重配 0 的路按配置停用：不调用、不算证据缺席、不降级。"""
    recorder: List[str] = []
    channels = _three_channels(recorder)
    weights = dict(WEIGHTS)
    weights["category"] = 0.0

    result = fan_in(channels, config=_cfg(weights=weights))

    assert result.available_channels == ("exact", "bm25")
    assert result.disabled_channels == ("category",)
    assert result.degraded is False
    assert result.failed_channels == ()
    assert result.penalty_adjusted is False
    assert "category" not in recorder  # 停用的路不白跑


def test_duplicate_channel_names_rejected():
    """两路同名会让「基于 2/3 路」算错 → 直接拒。"""
    channels = [
        _FakeChannel("exact", "精确键", [_hit("order", "O1", "医嘱!2")]),
        _FakeChannel("exact", "精确键", [_hit("order", "O2", "医嘱!3")]),
    ]

    with pytest.raises(ValueError, match="召回通道重名"):
        fan_in(channels, config=_cfg())


def test_channel_name_mismatch_with_mapping_key_rejected():
    """映射键与通道自身名字对不上 → 权重会算到别的路上，直接拒。"""
    channels = {
        "bm25": _FakeChannel("exact", "精确键", [_hit("order", "O1", "医嘱!2")]),
    }

    with pytest.raises(ValueError, match="通道名与映射键不一致"):
        fan_in(channels, config=_cfg())


def test_per_channel_kwargs_are_passed_to_each_channel():
    """各路专属参数按通道名分发（精确键要医嘱号、BM25 要查询串……）。"""
    seen: Dict[str, Dict[str, Any]] = {}

    class _Recorder(_FakeChannel):
        def search(self, **kwargs: Any) -> List[RecallHit]:
            seen[self.channel] = dict(kwargs)
            return list(self._hits)

    channels = {
        "exact": _Recorder("exact", "精确键", [_hit("order", "O1", "医嘱!2")]),
        "bm25": _Recorder("bm25", "中文BM25", [_hit("fee", "F1", "费用明细!2")]),
    }

    fan_in(
        channels,
        search_kwargs={"admission_hash": "adm_hash_0001"},
        per_channel_kwargs={
            "exact": {"order_no": "ORD001"},
            "bm25": {"query": "静脉输液"},
        },
        config=_cfg(),
    )

    assert seen["exact"] == {"admission_hash": "adm_hash_0001", "order_no": "ORD001"}
    assert seen["bm25"] == {"admission_hash": "adm_hash_0001", "query": "静脉输液"}


def test_result_as_dict_carries_degradation_contract():
    """结果集要带齐界面要用的字段（可用路数 / 总路数 / 缺席原因 / 折扣）。"""
    channels = _three_channels()
    channels["bm25"] = _FakeChannel("bm25", "中文BM25", error=RuntimeError("炸了"))

    payload = fan_in(channels, config=_cfg()).as_dict()

    assert payload["total_channels"] == 3
    assert payload["available_channels"] == ["exact", "category"]
    assert payload["used_channels"] == 2
    assert payload["missing_channels"] == ["bm25"]
    assert payload["failed_channels"][0]["channel"] == "bm25"
    assert payload["degraded"] is True
    assert payload["label"] == "基于 2/3 路"
    assert payload["effective_penalty"] > payload["base_penalty"]
    assert payload["hit_count"] == 3


def test_same_input_same_output():
    """同样输入同样输出（不靠 dict 顺序碰运气）。"""
    first = fan_in(_three_channels(), config=_cfg())
    second = fan_in(_three_channels(), config=_cfg())

    assert [hit.key for hit in first.hits] == [hit.key for hit in second.hits]
    assert [hit.score for hit in first.hits] == [hit.score for hit in second.hits]
    assert first.label == second.label


def test_outcome_elapsed_ms_recorded():
    """每路耗时记下来（界面能看出哪一路慢）。"""
    outcomes = collect(_three_channels(), config=_cfg())

    assert all(item.elapsed_ms >= 0 for item in outcomes)
    assert all(isinstance(item, ChannelOutcome) for item in outcomes)
    assert all(item.status == STATUS_OK for item in outcomes)
