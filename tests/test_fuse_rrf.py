"""RRF 融合层的验收测试（任务 22）。

覆盖三组硬要求，外加几条不能破的线：

1. **兼容性测试** —— 固定多路排名输入 → 融合分与公式
   ``1/(rank + penalty + 1)``（rank **0 起算**）逐条重算相等，
   含 ``rank=0`` 与 ``penalty=0`` 两个边界；
2. **回归测试** —— 通道权重改变 → 排序与截断随之改变；
3. **截断** —— top-N 可配（配置值与调用覆盖各一条）。

另外守住四条线：**出处不丢**（每条融合结果都带 HIS 行号与来源通道）、
**缺失通道按 0 计入**（不在那一路的依据不会被抹掉）、**同路重复只算一次**、
**同样输入同样输出**（排序确定，不靠 dict 顺序碰运气）。

公式在测试里**独立重写一遍**（不复用产品代码的函数），公式改了这里
就该红 —— 这正是兼容性测试的意义。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
for _path in (SRC,):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from inpatient_fee_explain.config.fusion import (  # noqa: E402
    BASELINE_FILE,
    DEFAULT_CHANNEL_WEIGHTS,
    FUSION_CONFIG_ENV,
    FUSION_PENALTY_ENV,
    FUSION_TOP_N_ENV,
    FUSION_WEIGHT_ENV_PREFIX,
    FusionConfig,
    load_fusion_config,
)
from inpatient_fee_explain.index.fuse import (  # noqa: E402
    FusedHit,
    fuse,
    rrf_score,
    summarize,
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


def _expected_rrf(rank: int, penalty: float) -> float:
    """测试内**独立重写**一遍 RRF 公式（不复用产品代码）。"""
    return 1.0 / (rank + penalty + 1)


def _cfg(penalty: float = 0.0, top_n: int = 20, weights: Mapping[str, float] = None) -> FusionConfig:
    return FusionConfig(
        penalty=penalty,
        top_n=top_n,
        default_channel_weight=0.2,
        channel_weights=dict(weights if weights is not None else WEIGHTS),
        source="test",
    )


def _fixed_channels() -> Dict[str, List[RecallHit]]:
    """固定的五份文档 × 三路排名输入（跨路有重叠，用来验合并）。

    排名（0 起算）::

        exact:    X(0) Y(1) V(2)
        bm25:     Y(0) X(1) Z(2)
        category: Z(0) W(1)
    """
    return {
        "exact": [
            _hit("order", "O1", "医嘱!2", channel="exact"),
            _hit("order", "O2", "医嘱!3", channel="exact"),
            _hit("fee", "F1", "费用明细!5", channel="exact"),
        ],
        "bm25": [
            _hit("order", "O2", "医嘱!3", channel="bm25"),
            _hit("order", "O1", "医嘱!2", channel="bm25"),
            _hit("note", "N1", "病历文书!9", channel="bm25"),
        ],
        "category": [
            _hit("note", "N1", "病历文书!9", channel="category"),
            _hit("fee", "F2", "费用明细!7", channel="category"),
        ],
    }


# ---------------------------------------------------------------------------
# 1. 兼容性测试：融合分与公式逐条重算相等
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("penalty", [0.0, 1.0, 60.0])
def test_融合分与公式逐条重算相等(penalty: float) -> None:
    """固定排名输入下，每条融合结果的各路 RRF 分与总分都与公式重算相等。"""
    channels = _fixed_channels()
    fused = fuse(channels, config=_cfg(penalty=penalty))

    # 测试侧独立算一遍「每个文档在各路的名次」
    ranks: Dict[str, Dict[str, int]] = {}
    for channel, hits in channels.items():
        for rank, hit in enumerate(hits):
            ranks.setdefault(hit.key, {})[channel] = rank

    assert len(fused) == len(ranks), "跨路同一文档必须合并成一条"

    for item in fused:
        per_channel = ranks[item.key]
        expected_rrf = {ch: _expected_rrf(rk, penalty) for ch, rk in per_channel.items()}
        assert item.rrf_scores.keys() == expected_rrf.keys()
        for channel, value in expected_rrf.items():
            assert item.rrf_scores[channel] == pytest.approx(value, abs=1e-9), (
                f"{channel} 的 RRF 分与公式重算不一致"
            )
            assert item.contributions[channel] == pytest.approx(
                WEIGHTS[channel] * value, abs=1e-9
            ), f"{channel} 的加权贡献与公式重算不一致"
        expected_total = sum(WEIGHTS[ch] * v for ch, v in expected_rrf.items())
        assert item.score == pytest.approx(expected_total, abs=1e-9), "融合总分与公式重算不一致"


def test_rank0与penalty0边界() -> None:
    """rank=0 且 penalty=0 时分母为 1 → RRF 分恰为 1.0（不是 1/2）。

    **rank 0 起算**是公式的一部分：第 1 名 1/1、第 2 名 1/3、第 3 名 1/4。
    （参考实现的 docstring 写成 1/(rank+penalty) 且 rank 从 1 起算，
    与它的代码 ``1.0/($rank + penalty + 1)`` + 0 起算等价；本产品按代码走。）
    """
    assert rrf_score(0, 0.0) == pytest.approx(1.0)
    assert rrf_score(0, 0.0) == pytest.approx(_expected_rrf(0, 0.0))
    # rank 从 0 起算：第二条是 1/(1+0+1)=1/2，不是 1/3
    assert rrf_score(1, 0.0) == pytest.approx(1 / 2)
    assert rrf_score(2, 0.0) == pytest.approx(1 / 3)
    assert rrf_score(3, 0.0) == pytest.approx(1 / 4)
    # penalty 抬高分母
    assert rrf_score(0, 60.0) == pytest.approx(1 / 61)
    assert rrf_score(1, 60.0) == pytest.approx(1 / 62)


def test_非法rank与penalty直接报错() -> None:
    """rank 不是整数或为负 → 明确报错，不静默算出一个假分。"""
    with pytest.raises(ValueError):
        rrf_score(-1, 0.0)
    with pytest.raises(TypeError):
        rrf_score(1.5, 0.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rrf_score(0, -2.0)


def _penalty_flip_channels() -> Dict[str, List[RecallHit]]:
    """构造一组「penalty 调大后排序会翻转」的输入。

    * A：精确键第 1 名（rank 0）+ BM25 第 6 名（rank 5）；
    * B：精确键第 3 名（rank 2）+ BM25 第 1 名（rank 0）。

    penalty=0 时「排第 1」很值钱，A 领先；penalty 调大后名次之间的
    分差被压平，B 反超。
    """
    return {
        "exact": [
            _hit("order", "OA", "医嘱!8", channel="exact"),  # rank 0
            _hit("fee", "F1", "费用明细!40", channel="exact"),  # rank 1
            _hit("order", "OB", "医嘱!2", channel="exact"),  # rank 2
        ],
        "bm25": [
            _hit("order", "OB", "医嘱!2", channel="bm25"),  # rank 0
            _hit("fee", "F2", "费用明细!41", channel="bm25"),  # rank 1
            _hit("fee", "F3", "费用明细!42", channel="bm25"),  # rank 2
            _hit("fee", "F4", "费用明细!43", channel="bm25"),  # rank 3
            _hit("fee", "F5", "费用明细!44", channel="bm25"),  # rank 4
            _hit("order", "OA", "医嘱!8", channel="bm25"),  # rank 5
        ],
    }


def test_penalty改变会改变排序() -> None:
    """penalty 不是摆设：调大后「名次优势」被压平，排序随之翻转。"""
    channels = _penalty_flip_channels()
    low = fuse(channels, config=_cfg(penalty=0.0))
    high = fuse(channels, config=_cfg(penalty=60.0))
    key_a = "order:OA:医嘱!8"
    key_b = "order:OB:医嘱!2"
    order_low = [item.key for item in low]
    order_high = [item.key for item in high]
    assert order_low.index(key_a) < order_low.index(key_b), "penalty=0 时 A 应领先"
    assert order_high.index(key_b) < order_high.index(key_a), "penalty 调大后 B 应反超"
    assert order_low != order_high, "penalty 调大后排序应当改变（名次优势被压平）"


# ---------------------------------------------------------------------------
# 2. 回归测试：通道权重改变 → 排序与截断随之改变
# ---------------------------------------------------------------------------


def _weight_flip_channels() -> Dict[str, List[RecallHit]]:
    """构造一组「谁的权重高谁就排前面」的输入。

    * 文档 A：精确键第 6 名（rank 5）、BM25 第 1 名（rank 0）；
    * 文档 B：精确键第 1 名（rank 0），BM25 没有它。
    """
    return {
        "exact": [
            _hit("order", "OB", "医嘱!2", channel="exact"),
            _hit("fee", "F9", "费用明细!40", channel="exact"),
            _hit("fee", "F8", "费用明细!41", channel="exact"),
            _hit("fee", "F7", "费用明细!42", channel="exact"),
            _hit("fee", "F6", "费用明细!43", channel="exact"),
            _hit("order", "OA", "医嘱!8", channel="exact"),
        ],
        "bm25": [
            _hit("order", "OA", "医嘱!8", channel="bm25"),
        ],
        "category": [],
    }


def test_通道权重改变排序随之改变() -> None:
    """把信任度从精确键挪到 BM25，排序必须跟着变。"""
    channels = _weight_flip_channels()

    trust_exact = fuse(channels, config=_cfg(weights={"exact": 0.5, "bm25": 0.3, "category": 0.2}))
    trust_bm25 = fuse(channels, config=_cfg(weights={"exact": 0.2, "bm25": 0.6, "category": 0.2}))

    key_a = "order:OA:医嘱!8"
    key_b = "order:OB:医嘱!2"
    assert trust_exact[0].key == key_b, "信任精确键时，精确键第 1 名应当排最前"
    assert trust_bm25[0].key == key_a, "信任 BM25 时，BM25 第 1 名应当排最前"
    assert trust_exact[0].key != trust_bm25[0].key


def test_通道权重改变截断随之改变() -> None:
    """截断条数固定时，权重改变 ⇒ 被截出来的集合也跟着变。"""
    channels = _weight_flip_channels()
    trust_exact = fuse(channels, config=_cfg(top_n=1, weights={"exact": 0.5, "bm25": 0.3}))
    trust_bm25 = fuse(channels, config=_cfg(top_n=1, weights={"exact": 0.2, "bm25": 0.6}))
    assert len(trust_exact) == len(trust_bm25) == 1
    assert trust_exact[0].key != trust_bm25[0].key, "权重改变后截断出来的第一条应当不同"


def test_停用某一路权重为零则该路不参与() -> None:
    """显式把某一路权重配 0 = 停用该路：整路不参与，也不以 0 分出现在依据卡里。"""
    channels = _weight_flip_channels()
    only_bm25 = fuse(channels, config=_cfg(weights={"exact": 0.0, "bm25": 0.6, "category": 0.0}))
    assert all(item.channels == ("bm25",) for item in only_bm25)
    assert only_bm25[0].key == "order:OA:医嘱!8"
    # 停用的一路的召回结果整路不出现（不是「出现但 0 分」）
    assert all(item.key != "order:OB:医嘱!2" for item in only_bm25)


def test_配置里没提到的通道走默认权重而不是被丢掉() -> None:
    """新增一路召回时，配置没配它也不能悄悄不参与融合。"""
    channels = {
        "exact": [_hit("order", "O1", "医嘱!2", channel="exact")],
        "newway": [_hit("note", "N1", "病历文书!9", channel="newway")],
    }
    fused = fuse(channels, config=_cfg(weights={"exact": 0.5, "bm25": 0.3}))
    ways = {item.key: item for item in fused}
    assert "note:N1:病历文书!9" in ways
    assert ways["note:N1:病历文书!9"].contributions["newway"] == pytest.approx(
        0.2 * 1.0, abs=1e-9
    )


# ---------------------------------------------------------------------------
# 3. 截断
# ---------------------------------------------------------------------------


def test_截断topN可配() -> None:
    """配置里的 top_n 与调用时的覆盖都生效；top_n<=0 表示不截断。"""
    channels = _fixed_channels()
    assert len(fuse(channels, config=_cfg(top_n=2))) == 2
    assert len(fuse(channels, config=_cfg(top_n=20))) == 5
    assert len(fuse(channels, config=_cfg(top_n=2), top_n=3)) == 3, "调用覆盖应生效"
    assert len(fuse(channels, config=_cfg(top_n=0))) == 5, "top_n=0 表示不截断"


def test_截断后仍是全局排序的前N条() -> None:
    """截断不能改变前 N 条的顺序，也不能换人。"""
    channels = _fixed_channels()
    full = fuse(channels, config=_cfg(top_n=0))
    cut = fuse(channels, config=_cfg(top_n=3))
    assert [item.key for item in cut] == [item.key for item in full[:3]]
    assert [item.score for item in cut] == [item.score for item in full[:3]]


# ---------------------------------------------------------------------------
# 4. 出处与通道必须留住
# ---------------------------------------------------------------------------


def test_每条融合结果都带出处与来源通道() -> None:
    """依据卡上的每一项都要能点回 HIS 原文行 —— 融合层不许把行号弄丢。"""
    channels = _fixed_channels()
    fused = fuse(channels, config=_cfg())
    assert fused
    for item in fused:
        assert item.source_row_ref, "融合结果必须带 HIS 行号出处"
        assert "!" in item.source_row_ref, "行号口径应形如「医嘱!2」"
        assert item.channels, "必须记录命中了哪几路"
        assert set(item.channels) == set(item.contributions)
        assert item.primary_channel in item.contributions


def test_跨路同一文档合并成一条且行号一致() -> None:
    """同一条 HIS 记录被两路召回 → 合并成一条，行号不打架。"""
    channels = _fixed_channels()
    fused = fuse(channels, config=_cfg())
    refs = [item.source_row_ref for item in fused]
    assert len(refs) == len(set(refs)), "同一行号不应出现两次"
    merged = [item for item in fused if item.source_row_ref == "医嘱!3"][0]
    assert set(merged.channels) == {"exact", "bm25"}
    assert merged.channel_ranks == {"exact": 1, "bm25": 0}


# ---------------------------------------------------------------------------
# 5. 缺失通道按 0 计入（同 $ifNull 语义）
# ---------------------------------------------------------------------------


def test_缺失的通道按零计入不抹掉依据() -> None:
    """一条只在精确键出现的依据，不能因为另两路没召回它就被抹掉。"""
    channels = {
        "exact": [_hit("order", "O1", "医嘱!2", channel="exact")],
        "bm25": [],
        "category": [],
    }
    fused = fuse(channels, config=_cfg())
    assert len(fused) == 1
    item = fused[0]
    assert item.channels == ("exact",)
    assert item.score == pytest.approx(0.5 * 1.0, abs=1e-9)
    assert item.rrf_scores == {"exact": pytest.approx(1.0)}


def test_空输入返回空列表() -> None:
    assert fuse({}, config=_cfg()) == []
    assert fuse({"exact": [], "bm25": []}, config=_cfg()) == []


# ---------------------------------------------------------------------------
# 6. 同路重复只算一次
# ---------------------------------------------------------------------------


def test_同一路重复条目只取第一次() -> None:
    """同一路里同一条记录重复出现不该凭空加分（参考实现会重复计分，本产品不）。"""
    duplicated = _hit("order", "O1", "医嘱!2", channel="exact")
    channels = {"exact": [duplicated, duplicated, duplicated]}
    fused = fuse(channels, config=_cfg())
    assert len(fused) == 1
    assert fused[0].score == pytest.approx(0.5 * 1.0, abs=1e-9)
    assert fused[0].channel_ranks["exact"] == 0


# ---------------------------------------------------------------------------
# 7. 确定性
# ---------------------------------------------------------------------------


def test_同样输入同样输出() -> None:
    """两次调用结果逐条一致（排序不靠 dict 顺序碰运气）。"""
    channels = _fixed_channels()
    first = fuse(channels, config=_cfg())
    second = fuse(channels, config=_cfg())
    assert [item.key for item in first] == [item.key for item in second]
    assert [item.score for item in first] == [item.score for item in second]


def test_平分时的排序是确定的() -> None:
    """总分真平分时按「最好名次 → 主键」定序，结果可复现。"""
    channels = {
        "exact": [_hit("order", "OA", "医嘱!2", channel="exact")],
        "bm25": [_hit("order", "OB", "医嘱!3", channel="bm25")],
    }
    fused = fuse(channels, config=_cfg(weights={"exact": 0.5, "bm25": 0.5}))
    assert len(fused) == 2
    assert fused[0].score == pytest.approx(fused[1].score), "构造的应当是真平分"
    assert [item.key for item in fused] == ["order:OA:医嘱!2", "order:OB:医嘱!3"]
    assert fuse(channels, config=_cfg(weights={"exact": 0.5, "bm25": 0.5}))[0].key == fused[0].key


# ---------------------------------------------------------------------------
# 8. 配置读取（penalty / 权重 / 截断都从配置来）
# ---------------------------------------------------------------------------


def test_随包基线配置可读且与代码默认值一致() -> None:
    """基线 JSON 是通道权重的真源；与代码里的兜底默认值不许漂移。"""
    payload = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    assert payload["channel_weights"] == DEFAULT_CHANNEL_WEIGHTS, (
        "随包基线与代码兜底默认值漂移了，需同步"
    )
    config = load_fusion_config()
    assert config.penalty == pytest.approx(payload["penalty"])
    assert config.top_n == payload["top_n"]
    assert config.channel_weights == DEFAULT_CHANNEL_WEIGHTS
    assert config.issues == ()


def test_环境变量覆盖penalty权重与截断(monkeypatch: pytest.MonkeyPatch) -> None:
    """单项环境变量盖在配置文件之上（信息科按院调的三件套）。"""
    monkeypatch.setenv(FUSION_PENALTY_ENV, "12.5")
    monkeypatch.setenv(FUSION_TOP_N_ENV, "7")
    monkeypatch.setenv(f"{FUSION_WEIGHT_ENV_PREFIX}BM25", "0.9")
    config = load_fusion_config()
    assert config.penalty == pytest.approx(12.5)
    assert config.top_n == 7
    assert config.channel_weights["bm25"] == pytest.approx(0.9)
    assert config.channel_weights["exact"] == pytest.approx(DEFAULT_CHANNEL_WEIGHTS["exact"])


def test_非法配置值回退默认并留下说明(monkeypatch: pytest.MonkeyPatch) -> None:
    """值非法不抛异常（不打断归因），但要说清楚。"""
    monkeypatch.setenv(FUSION_PENALTY_ENV, "不是数字")
    monkeypatch.setenv(FUSION_TOP_N_ENV, "3.7")
    config = load_fusion_config()
    assert config.penalty == pytest.approx(0.0)
    assert config.top_n == 20
    assert config.issues, "非法值必须留下人话说明"


def test_配置文件读不到时回退基线(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """配置指向不存在的文件 → 回退基线默认值，不抛异常。"""
    monkeypatch.setenv(FUSION_CONFIG_ENV, str(tmp_path / "不存在.json"))
    config = load_fusion_config()
    assert config.channel_weights == DEFAULT_CHANNEL_WEIGHTS
    assert any("不存在" in issue for issue in config.issues)


def test_配置文件里的penalty与权重生效(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """配置文件是主入口：penalty、权重、截断条数都从文件来。"""
    path = tmp_path / "fusion.json"
    path.write_text(
        json.dumps(
            {
                "penalty": 3.0,
                "top_n": 5,
                "default_channel_weight": 0.1,
                "channel_weights": {"exact": 0.8, "bm25": 0.15, "category": 0.05},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(FUSION_CONFIG_ENV, str(path))
    config = load_fusion_config()
    assert config.penalty == pytest.approx(3.0)
    assert config.top_n == 5
    assert config.channel_weights["exact"] == pytest.approx(0.8)
    assert config.default_channel_weight == pytest.approx(0.1)


def test_配置里的penalty直接改变融合分(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """配置读对了 → 融合分随之变化（配置不是摆设）。"""
    path = tmp_path / "fusion.json"
    path.write_text(json.dumps({"penalty": 10.0}), encoding="utf-8")
    monkeypatch.setenv(FUSION_CONFIG_ENV, str(path))
    channels = _fixed_channels()
    fused = fuse(channels, config=load_fusion_config())
    for item in fused:
        for channel, rank in item.channel_ranks.items():
            assert item.rrf_scores[channel] == pytest.approx(
                _expected_rrf(rank, 10.0), abs=1e-9
            )


# ---------------------------------------------------------------------------
# 9. 摘要（依据卡标「基于 2/3 路」用）
# ---------------------------------------------------------------------------


def test_摘要给出实际用上的路数() -> None:
    """摘要里的路数按「本次实际用上的路」算，不是按配置里的路数。"""
    channels = {
        "exact": [_hit("order", "O1", "医嘱!2", channel="exact")],
        "bm25": [],
        "category": [],
    }
    fused = fuse(channels, config=_cfg())
    summary = summarize(fused, channels=["exact", "bm25", "category"])
    assert summary["total_channels"] == 3
    assert summary["available_channels"] == ["exact"]
    assert summary["used_channels"] == 1
    assert summary["label"] == "基于 1/3 路"


def test_融合结果可序列化便于落盘与送界面() -> None:
    """依据卡要把融合结果直接吐给前端，as_dict 必须能 JSON 化。"""
    fused = fuse(_fixed_channels(), config=_cfg())
    payload = json.dumps([item.as_dict() for item in fused], ensure_ascii=False)
    restored = json.loads(payload)
    assert restored[0]["source_row_ref"]
    assert "rrf_scores" in restored[0]
    assert "contributions" in restored[0]
    assert "primary_channel" in restored[0]
