"""召回器 ③项目内涵类别字典召回的验收测试。

覆盖任务 21 的三组硬要求，外加几条不能破的线：

1. **字典命中** —— 项目码在字典里 → 召回「同类项目」片段，每条带
   HIS 行号出处与类别标签；同内涵类别（强）排在同归集类别（弱）前面；
2. **字典未命中** —— 项目码不在字典里 → **返回空集并标「字典未覆盖」**，
   一个类别都不编（``category_14`` 留空）；
3. **字典缺项降级** —— 字典文件读不到 / 解析不了 → 这一路**缺席**
   （标「字典不可用」），不抛异常、不静默当空集。

另外守住四条线：**字典没收录的项目不进同类分组**（不猜）、
**住院范围不串号**、**口径漂移要明说**、**结果可复现**。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
SCRIPTS = PROJECT_ROOT / "scripts"
for _path in (SRC, SCRIPTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from inpatient_fee_explain.adapters.base import ENTITY_FEE, ENTITY_ORDER  # noqa: E402
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.config.category_dictionary import (  # noqa: E402
    CATEGORY_DICT_ENV,
    STATUS_COVERED,
    STATUS_MISS,
    STATUS_UNAVAILABLE,
    load_category_dictionary,
)
from inpatient_fee_explain.index.recall_base import RecallChannel  # noqa: E402
from inpatient_fee_explain.index.recall_category import (  # noqa: E402
    CHANNEL,
    CHANNEL_NAME,
    MATCH_CATEGORY,
    MATCH_CONNOTATION,
    MATCH_SELF,
    SCORE_CATEGORY,
    SCORE_CONNOTATION,
    CategoryRecall,
    recall_category,
)
from inpatient_fee_explain.index.store import IndexStore  # noqa: E402
from inpatient_fee_explain.models import FeeLine, OrderRef  # noqa: E402

import generate_dataset  # noqa: E402  （scripts/generate_dataset.py）

FIXTURE = Path(__file__).parent / "fixtures" / "admission_A.xlsx"

#: 两笔住院（明文只在测试里，持久层只见哈希）
ADMISSION_A = "ZY20260312001"
ADMISSION_B = "ZY20260312002"

#: 字典里没收录的项目码 —— 用来验「不猜」
UNKNOWN_ITEM_CODE = "0999999"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _fee(
    fee_line_id: str,
    admission_no: str,
    item_code: str,
    item_name: str,
    amount: str,
    category_14: str,
    row: int,
    *,
    day: int = 12,
) -> FeeLine:
    return FeeLine(
        fee_line_id=fee_line_id,
        admission_no=admission_no,
        item_code=item_code,
        item_name=item_name,
        amount=amount,
        occurred_at=datetime(2026, 3, day, 9, 0, tzinfo=datetime.now().astimezone().tzinfo),
        category_14=category_14,
        source_row_ref=f"费用明细!{row}",
    )


def _order(
    order_no: str,
    admission_no: str,
    item_code: str,
    content: str,
    row: int,
    *,
    day: int = 12,
) -> OrderRef:
    return OrderRef(
        order_no=order_no,
        admission_no=admission_no,
        item_code=item_code,
        order_content=content,
        order_time=datetime(2026, 3, day, 8, 0, tzinfo=datetime.now().astimezone().tzinfo),
        order_dept="呼吸内科",
        order_doctor="王医生",
        source_row_ref=f"医嘱!{row}",
    )


@pytest.fixture()
def store():
    """受控索引：住院 A 里放同归集类别的多个项目 + 一条字典没收录的 + 住院 B 一条。"""
    fees_a: List[FeeLine] = [
        _fee("F201", ADMISSION_A, "0303009", "一次性注射器", "3.20", "07", 2),
        # 同内涵类别（低值耗材）
        _fee("F202", ADMISSION_A, "0316007", "留置针", "12.00", "07", 3),
        _fee("F203", ADMISSION_A, "0317005", "输液贴", "1.50", "07", 4),
        _fee("F204", ADMISSION_A, "0325007", "一次性吸痰管", "9.00", "07", 5),
        # 同归集类别（07）但内涵类别不同
        _fee("F205", ADMISSION_A, "0309002", "肌肉注射", "6.50", "07", 6),
        # 口径漂移：字典说 07，HIS 这一行写的是 05
        _fee("F206", ADMISSION_A, "0310001", "微量泵泵入", "22.00", "05", 7),
        _fee("F208", ADMISSION_A, "0315003", "静脉采血", "8.00", "07", 9),
        # 字典没收录 → 不进分组
        _fee("F207", ADMISSION_A, UNKNOWN_ITEM_CODE, "院内临时耗材", "5.00", "07", 8),
    ]
    orders_a: List[OrderRef] = [
        _order("O20260312201", ADMISSION_A, "0316007", "留置针，按量", 2),
    ]
    fees_b: List[FeeLine] = [
        _fee("F301", ADMISSION_B, "0303009", "一次性注射器", "3.20", "07", 2),
    ]
    with IndexStore() as index:
        index.write(
            {
                ENTITY_FEE: fees_a + fees_b,
                ENTITY_ORDER: orders_a,
            },
            source="test-controlled",
        )
        yield index


@pytest.fixture()
def admission_hash_a(store) -> str:
    return store.get("", ENTITY_FEE, "F201").admission_hash


@pytest.fixture()
def bundle():
    """真实投递样例（10 费用行 / 11 医嘱 / 9 执行 / 2 脏行）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def fixture_store(bundle):
    with IndexStore() as index:
        index.write_result(bundle)
        yield index


# ---------------------------------------------------------------------------
# 1. 字典命中
# ---------------------------------------------------------------------------


def test_dictionary_hit_recalls_siblings(store, admission_hash_a):
    """项目码在字典里 → 召回同类项目，每条带 HIS 行号出处与类别标签。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)

    assert result.status == STATUS_COVERED
    assert result.dictionary_covered
    assert result.available
    assert result.hits, "字典已覆盖却一条同类项目都没召回"

    for hit in result.hits:
        assert hit.channel == CHANNEL
        assert hit.source_row_ref and "!" in hit.source_row_ref
        assert hit.metadata["match_basis"] in (
            MATCH_CONNOTATION,
            MATCH_CATEGORY,
            MATCH_SELF,
        )
        assert hit.metadata["category_14"] == "07"
        assert hit.metadata["category_name"]  # 本院口径显示名
        assert hit.metadata["connotation_class"]
        assert hit.metadata["dictionary_status"] == STATUS_COVERED


def test_connotation_class_outranks_category(store, admission_hash_a):
    """同内涵类别（强依据）排在同归集类别（弱依据）前面，分值也不同。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)

    strong = [hit for hit in result.hits if hit.metadata["match_basis"] == MATCH_CONNOTATION]
    weak = [hit for hit in result.hits if hit.metadata["match_basis"] == MATCH_CATEGORY]
    assert strong, "应有同内涵类别的命中"
    assert weak, "应有仅同归集类别的命中"
    assert strong[0].score == SCORE_CONNOTATION
    assert weak[0].score == SCORE_CATEGORY

    # 排序：强依据整段在前
    scores = [hit.score for hit in result.hits]
    assert scores == sorted(scores, reverse=True)

    strong_codes = {hit.metadata["item_code"] for hit in strong}
    assert strong_codes == {"0316007", "0317005", "0325007"}
    weak_codes = {hit.metadata["item_code"] for hit in weak}
    assert weak_codes == {"0309002", "0310001", "0315003"}


def test_query_item_excluded_by_default(store, admission_hash_a):
    """查询项自身默认不进同类分组（要 include_self 才带出来）。"""
    without = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)
    assert all(hit.metadata["item_code"] != "0303009" for hit in without.hits)

    with_self = recall_category(
        store, item_code="0303009", admission_hash=admission_hash_a, include_self=True
    )
    self_hits = [hit for hit in with_self.hits if hit.metadata["item_code"] == "0303009"]
    assert len(self_hits) == 1
    assert self_hits[0].metadata["match_basis"] == MATCH_SELF
    assert self_hits[0].source_row_ref == "费用明细!2"


def test_orders_are_recalled_as_siblings(store, admission_hash_a):
    """同类项目包含医嘱（内涵看的是医嘱内容那一侧）。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)
    order_hits = [hit for hit in result.hits if hit.entity == ENTITY_ORDER]
    assert len(order_hits) == 1
    assert order_hits[0].source_row_ref == "医嘱!2"
    assert order_hits[0].metadata["item_code"] == "0316007"


def test_limit_and_determinism(store, admission_hash_a):
    """限数生效；同一输入两次结果完全一致（可复现）。"""
    first = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)
    second = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)
    assert [hit.as_dict() for hit in first.hits] == [hit.as_dict() for hit in second.hits]

    limited = recall_category(
        store, item_code="0303009", admission_hash=admission_hash_a, limit=2
    )
    assert len(limited.hits) == 2


def test_admission_scope_isolation(store, admission_hash_a):
    """不跨住院串号：住院 B 的同类项目不进来。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)
    assert all(hit.admission_hash == admission_hash_a for hit in result.hits)
    assert not any(hit.source_row_ref == "费用明细!2" and hit.entity_key == "F301" for hit in result.hits)


def test_fee_line_id_lookup(store, admission_hash_a):
    """只给费用行号也能反查项目码再召回（归因主路径只拿着费用行）。"""
    result = recall_category(store, fee_line_id="F201", admission_hash=admission_hash_a)
    assert result.item_code == "0303009"
    assert result.status == STATUS_COVERED
    assert result.hits


# ---------------------------------------------------------------------------
# 2. 字典未命中 —— 不猜
# ---------------------------------------------------------------------------


def test_dictionary_miss_returns_empty_and_says_so(store, admission_hash_a):
    """项目码不在字典里 → 空集 +「字典未覆盖」，一个类别都不编。"""
    result = recall_category(store, item_code="8888888", admission_hash=admission_hash_a)

    assert result.status == STATUS_MISS
    assert not result.dictionary_covered
    assert result.hits == []
    assert result.category_14 == ""  # 没有编造类别
    assert result.connotation_class == ""
    assert "字典未覆盖" in result.label
    assert any("不猜" in note for note in result.notes)


def test_missing_item_code_is_not_guessed(store, admission_hash_a):
    """连项目码都没给 → 也不猜，返回「字典未覆盖」。"""
    result = recall_category(store, admission_hash=admission_hash_a)
    assert result.status == STATUS_MISS
    assert result.hits == []
    assert result.category_14 == ""


def test_uncovered_item_does_not_join_group(store, admission_hash_a):
    """字典没收录的项目码 → 不进同类分组（判不了就明说）。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)

    assert all(hit.metadata["item_code"] != UNKNOWN_ITEM_CODE for hit in result.hits)
    assert result.uncovered_items == 1
    assert any("不在字典里" in note for note in result.notes)


# ---------------------------------------------------------------------------
# 3. 字典缺项降级 —— 这一路缺席，不炸
# ---------------------------------------------------------------------------


def test_dictionary_file_missing_degrades_channel(store, admission_hash_a, tmp_path, monkeypatch):
    """字典文件读不到 → 「字典不可用」，这一路缺席（不是「没查到」）。"""
    missing = tmp_path / "not-there.json"
    monkeypatch.setenv(CATEGORY_DICT_ENV, str(missing))
    dictionary = load_category_dictionary()

    assert not dictionary.available
    assert dictionary.status() == STATUS_UNAVAILABLE

    result = CategoryRecall(store, dictionary=dictionary).recall(
        item_code="0303009", admission_hash=admission_hash_a
    )
    assert result.status == STATUS_UNAVAILABLE
    assert not result.available
    assert result.hits == []
    assert result.notes


def test_dictionary_file_corrupt_degrades_channel(store, admission_hash_a, tmp_path, monkeypatch):
    """字典文件不是合法 JSON → 同样降级，不抛异常。"""
    broken = tmp_path / "broken.json"
    broken.write_text("{ 不是 JSON", encoding="utf-8")
    monkeypatch.setenv(CATEGORY_DICT_ENV, str(broken))

    dictionary = load_category_dictionary()
    assert not dictionary.available

    result = CategoryRecall(store, dictionary=dictionary).recall(
        item_code="0303009", admission_hash=admission_hash_a
    )
    assert result.status == STATUS_UNAVAILABLE
    assert result.hits == []


def test_hospital_dictionary_overrides_baseline(store, admission_hash_a, tmp_path, monkeypatch):
    """院内字典**覆盖**基线（不是追加）：基线里的项目码在院内字典里就是未覆盖。"""
    custom = tmp_path / "hospital.json"
    custom.write_text(
        json.dumps(
            {
                "version": "hospital-1",
                "categories": {"77": "院内自定义类"},
                "items": {
                    "0303009": {
                        "category_14": "77",
                        "connotation_class": "院内一次性耗材",
                        "item_name": "一次性注射器",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(CATEGORY_DICT_ENV, str(custom))
    dictionary = load_category_dictionary()

    assert dictionary.available
    assert dictionary.version == "hospital-1"
    assert dictionary.category_name("77") == "院内自定义类"

    result = CategoryRecall(store, dictionary=dictionary).recall(
        item_code="0303009", admission_hash=admission_hash_a
    )
    assert result.status == STATUS_COVERED
    assert result.category_14 == "77"
    assert result.connotation_class == "院内一次性耗材"

    # 覆盖而非追加：基线里有、院内字典里没有的项目码 → 字典未覆盖
    baseline_only = CategoryRecall(store, dictionary=dictionary).recall(
        item_code="0301001", admission_hash=admission_hash_a
    )
    assert baseline_only.status == STATUS_MISS
    assert baseline_only.hits == []


def test_item_without_category_is_dropped(store, admission_hash_a, tmp_path, monkeypatch):
    """字典条目缺类别 → 丢弃（不猜），并记账。"""
    custom = tmp_path / "partial.json"
    custom.write_text(
        json.dumps(
            {
                "version": "partial-1",
                "categories": {"77": "院内自定义类"},
                "items": {
                    "0303009": {"connotation_class": "只有内涵类别"},
                    "0316007": {"category_14": "77", "connotation_class": "正常条目"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(CATEGORY_DICT_ENV, str(custom))
    dictionary = load_category_dictionary()

    assert dictionary.dropped_items == 1
    assert not dictionary.covers("0303009")
    assert dictionary.covers("0316007")


# ---------------------------------------------------------------------------
# 4. 口径漂移要明说
# ---------------------------------------------------------------------------


def test_category_mismatch_is_reported(store, admission_hash_a):
    """字典类别与 HIS 费用类别不一致 → 明说，不静默、不改数。"""
    result = recall_category(store, item_code="0303009", admission_hash=admission_hash_a)

    mismatched = [hit for hit in result.hits if hit.metadata.get("category_mismatch")]
    assert mismatched, "字典与 HIS 口径不一致时应标出来"
    assert mismatched[0].metadata["his_category_14"] == "05"
    assert mismatched[0].metadata["category_14"] == "07"
    assert any("不一致" in note for note in result.notes)


# ---------------------------------------------------------------------------
# 5. 通道协议与真实投递样例
# ---------------------------------------------------------------------------


def test_channel_follows_recall_protocol(store):
    """这一路实现统一通道协议，融合层（任务 22/23）可按同一份 kwargs 调。"""
    recall = CategoryRecall(store)
    assert isinstance(recall, RecallChannel)
    assert recall.channel == CHANNEL == "category"
    assert recall.name == CHANNEL_NAME
    assert recall.search(item_code="0303009") == recall.recall(item_code="0303009").hits


def test_works_on_real_delivery_sample(fixture_store, bundle):
    """在真实投递样例上跑通：字典覆盖项目码，同类项目带 HIS 行号。"""
    admission_hash = bundle.fee_lines[0].admission_hash
    result = recall_category(fixture_store, item_code="0306001", admission_hash=admission_hash)

    assert result.status == STATUS_COVERED
    assert result.hits
    for hit in result.hits:
        assert hit.source_row_ref.startswith(("费用明细!", "医嘱!"))
        assert hit.metadata["category_14"]
        assert hit.metadata["connotation_class"]


def test_baseline_dictionary_covers_sample_catalog():
    """基线字典覆盖合成语料的项目目录（数据底座与字典口径一致）。"""
    dictionary = load_category_dictionary()
    assert dictionary.available
    missing = [item.code for item in generate_dataset.ITEMS if not dictionary.covers(item.code)]
    assert missing == [], f"这些项目码不在字典里：{missing}"


def test_baseline_dictionary_covers_fixture_items(bundle):
    """基线字典覆盖投递样例里的项目码（字典没收录的样例行是脏行，不参与）。"""
    dictionary = load_category_dictionary()
    for fee in bundle.fee_lines:
        assert dictionary.covers(fee.item_code), f"{fee.item_code} 不在字典里"
