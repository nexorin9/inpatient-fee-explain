"""项目内涵矩阵（已包含闭包）与 14 类费用归集字典的验收测试。

任务 11 的四组硬要求，外加几条不能破的线：

1. **直接包含** —— 矩阵里有 (主项, 已包含项) 这条边 → 判定「已覆盖 / 直接包含」，
   带依据说明与院内确认状态；
2. **传递闭包** —— 主项经中间项间接包含 → 判定「已覆盖 / 传递包含」，
   并给出**证据链**（A → B → C），不是只说「包含」；
3. **未覆盖** —— 矩阵没覆盖的 (项目, 项目) 对 → 「未覆盖 · 需人工核实」，
   **不猜**；14 类字典查不到项目码 → 「字典未覆盖」，**一个类别都不编**；
4. **成环报错** —— A 包含 A、传递闭包成环 → 加载即报错并**报出成环路径**。

另外守住：字典文件读不到 / 解析不了 → 标「不可用」不静默当空集；
环境变量可覆盖随包基线；官方 14 类名称与顺序不得漂移；
随包基线矩阵本身必须通过一致性校验。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.binding.matrix import (  # noqa: E402
    CATEGORY_14_ORDER,
    CATEGORY_14_SOURCE,
    CATEGORY14_BASELINE_FILE,
    CATEGORY14_ENV,
    INTEGRITY_CYCLE,
    INTEGRITY_SELF_INCLUSION,
    MATRIX_BASELINE_FILE,
    MATRIX_COVERED,
    MATRIX_ENV,
    MATRIX_MISS,
    MATRIX_UNAVAILABLE,
    NOTE_UNCOVERED,
    RELATION_DIRECT,
    RELATION_TRANSITIVE,
    STATUS_COVERED,
    STATUS_MISS,
    STATUS_UNAVAILABLE,
    Category14Dictionary,
    ConnotationMatrix,
    MatrixIntegrityError,
    load_category14_dictionary,
    load_connotation_matrix,
)

FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures"


# ---------------------------------------------------------------------------
# 随包基线
# ---------------------------------------------------------------------------


def test_baseline_files_exist():
    """随包基线两份资产都要在（外置可更新，但基线不能缺）。"""
    assert CATEGORY14_BASELINE_FILE.is_file()
    assert MATRIX_BASELINE_FILE.is_file()


def test_baseline_matrix_passes_integrity_check():
    """随包基线矩阵必须自洽：不得自含、不得成环。"""
    matrix = load_connotation_matrix()
    matrix.check_integrity()  # 不抛异常即通过
    assert matrix.available is True
    assert matrix.size > 0


def test_baseline_category14_matches_official_order():
    """14 类名称与顺序必须与官方口径一致（口径漂移要看得见）。"""
    dictionary = load_category14_dictionary()
    assert dictionary.available is True
    assert dictionary.order_matches_official() is True
    assert len(dictionary.classes) == len(CATEGORY_14_ORDER) == 14
    assert dictionary.issues == ()
    assert CATEGORY_14_SOURCE  # 依据出处不能为空


# ---------------------------------------------------------------------------
# ① 直接包含
# ---------------------------------------------------------------------------


def test_direct_inclusion_is_covered_with_basis():
    """直接包含：已覆盖 + 直接包含 + 有依据说明。"""
    matrix = load_connotation_matrix()
    verdict = matrix.verdict("0301001", "0303009")
    assert verdict.status == MATRIX_COVERED
    assert verdict.covered is True
    assert verdict.relation == RELATION_DIRECT
    assert verdict.path == ("0301001", "0303009")
    assert verdict.basis  # 依据不能空
    assert "§3.3" in verdict.basis  # 负面清单条款出处
    assert verdict.basis_type
    assert verdict.as_dict()["covered"] is True


def test_direct_inclusion_lists_children_and_parents():
    """直接包含关系可正查也可反查。"""
    matrix = load_connotation_matrix()
    assert "0303009" in matrix.direct_children("0301001")
    assert "0301001" in matrix.direct_parents("0303009")
    assert matrix.direct_children("0303009") == []


# ---------------------------------------------------------------------------
# ② 传递闭包
# ---------------------------------------------------------------------------


def test_transitive_closure_is_covered_with_evidence_path():
    """传递闭包：特级护理 → 一级护理 → 特殊口腔护理。"""
    matrix = load_connotation_matrix()
    verdict = matrix.verdict("0329002", "0305008")
    assert verdict.status == MATRIX_COVERED
    assert verdict.relation == RELATION_TRANSITIVE
    assert verdict.path == ("0329002", "0312004", "0305008")
    assert len(verdict.path) == 3
    assert verdict.basis


def test_closure_lists_all_descendants():
    """闭包查询：主项的全部已包含项目（直接 + 间接）。"""
    matrix = load_connotation_matrix()
    closure = matrix.closure("0329002")
    assert "0312004" in closure  # 直接
    assert "0305008" in closure  # 传递
    assert matrix.closure("0305008") == []  # 叶子没有下游
    assert "0329002" in matrix.ancestors("0305008")


def test_closure_does_not_contain_self():
    """闭包里不能出现主项自己。"""
    matrix = load_connotation_matrix()
    for parent in matrix.covered_items():
        assert parent not in matrix.closure(parent)


# ---------------------------------------------------------------------------
# ③ 未覆盖（宁可不可判定，不猜）
# ---------------------------------------------------------------------------


def test_uncovered_pair_is_undecidable_not_guessed():
    """矩阵没覆盖的组合 → 未覆盖 · 需人工核实。"""
    matrix = load_connotation_matrix()
    verdict = matrix.verdict("0302005", "0304002")
    assert verdict.status == MATRIX_MISS
    assert verdict.covered is False
    assert verdict.undecidable is True
    assert verdict.relation is None
    assert verdict.path == ()
    assert verdict.note == NOTE_UNCOVERED
    assert verdict.basis == ""  # 没覆盖就没有依据可引


def test_same_item_pair_is_not_an_inclusion():
    """同一项目不构成包含关系（不得把 A 自己判成已包含）。"""
    matrix = load_connotation_matrix()
    verdict = matrix.verdict("0301001", "0301001")
    assert verdict.status == MATRIX_MISS
    assert "同一项目" in verdict.note


def test_missing_item_code_is_not_guessed():
    """项目码为空 → 未覆盖，不抛异常也不瞎判。"""
    matrix = load_connotation_matrix()
    verdict = matrix.verdict("", "0303009")
    assert verdict.status == MATRIX_MISS
    assert verdict.undecidable is True


def test_coverage_report_lists_uncovered_codes():
    """覆盖率报告要列出没覆盖的项目码（方便补矩阵）。"""
    matrix = load_connotation_matrix()
    report = matrix.coverage(["0301001", "0303009", "9999999"])
    assert report["total"] == 3
    assert report["covered"] == 2
    assert report["uncovered"] == 1
    assert "9999999" in report["uncovered_codes"]


# ---------------------------------------------------------------------------
# ④ 成环报错 / 自含报错
# ---------------------------------------------------------------------------


def _write_matrix(tmp_path: Path, edges: List[Dict[str, Any]], name: str = "m.json") -> Path:
    path = tmp_path / name
    payload = {
        "version": "test",
        "basis": {"rule_source": "测试用"},
        "items": {},
        "edges": edges,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_self_inclusion_is_rejected(tmp_path):
    """A 包含 A → 加载即报错。"""
    path = _write_matrix(
        tmp_path,
        [{"parent": "A", "child": "A", "basis": "自含", "basis_type": "测试"}],
    )
    with pytest.raises(MatrixIntegrityError) as excinfo:
        load_connotation_matrix(path)
    assert excinfo.value.kind == INTEGRITY_SELF_INCLUSION
    assert "A" in excinfo.value.path
    assert "自含" in str(excinfo.value)


def test_cycle_is_rejected_with_cycle_path(tmp_path):
    """传递闭包成环 → 报错并报出成环路径。"""
    path = _write_matrix(
        tmp_path,
        [
            {"parent": "A", "child": "B", "basis": "x"},
            {"parent": "B", "child": "C", "basis": "x"},
            {"parent": "C", "child": "A", "basis": "x"},
        ],
    )
    with pytest.raises(MatrixIntegrityError) as excinfo:
        load_connotation_matrix(path)
    error = excinfo.value
    assert error.kind == INTEGRITY_CYCLE
    assert len(error.path) >= 3
    assert error.path[0] == error.path[-1]  # 首尾同码 = 一条环
    assert set(error.path) == {"A", "B", "C"}
    assert "成环" in str(error)


def test_two_node_cycle_is_rejected(tmp_path):
    """两节点互含也是环。"""
    path = _write_matrix(
        tmp_path,
        [
            {"parent": "A", "child": "B", "basis": "x"},
            {"parent": "B", "child": "A", "basis": "x"},
        ],
    )
    with pytest.raises(MatrixIntegrityError) as excinfo:
        load_connotation_matrix(path)
    assert excinfo.value.kind == INTEGRITY_CYCLE


def test_validate_can_be_skipped(tmp_path):
    """显式跳过校验时能加载出来（但默认必须校验）。"""
    path = _write_matrix(
        tmp_path,
        [
            {"parent": "A", "child": "B", "basis": "x"},
            {"parent": "B", "child": "A", "basis": "x"},
        ],
    )
    matrix = load_connotation_matrix(path, validate=False)
    assert matrix.available is True
    assert matrix.size == 2


# ---------------------------------------------------------------------------
# 降级：文件读不到 / 解析不了
# ---------------------------------------------------------------------------


def test_matrix_file_missing_degrades_to_unavailable(tmp_path):
    """矩阵文件读不到 → 标「矩阵不可用」，判定走未覆盖，不静默当空矩阵。"""
    matrix = load_connotation_matrix(tmp_path / "nope.json")
    assert matrix.available is False
    assert matrix.degraded_reason
    verdict = matrix.verdict("0301001", "0303009")
    assert verdict.status == MATRIX_UNAVAILABLE
    assert verdict.covered is False


def test_matrix_file_broken_json_degrades_to_unavailable(tmp_path):
    """矩阵文件不是合法 JSON → 同样降级，不抛异常打断归因。"""
    path = tmp_path / "broken.json"
    path.write_text("{ 不是 json", encoding="utf-8")
    matrix = load_connotation_matrix(path)
    assert matrix.available is False
    assert "JSON" in matrix.degraded_reason


def test_category14_file_missing_degrades_to_unavailable(tmp_path):
    """14 类字典读不到 → 标「字典不可用」。"""
    dictionary = load_category14_dictionary(tmp_path / "nope.json")
    assert dictionary.available is False
    match = dictionary.lookup("0301001")
    assert match.status == STATUS_UNAVAILABLE
    assert match.seq is None and match.code is None and match.name is None


# ---------------------------------------------------------------------------
# 环境变量覆盖
# ---------------------------------------------------------------------------


def test_env_var_overrides_baseline(tmp_path, monkeypatch):
    """环境变量可覆盖随包基线（院内更新自己的字典 / 矩阵）。"""
    path = _write_matrix(
        tmp_path,
        [{"parent": "X", "child": "Y", "basis": "院内矩阵"}],
        name="local_matrix.json",
    )
    monkeypatch.setenv(MATRIX_ENV, str(path))
    matrix = load_connotation_matrix()
    assert matrix.source == str(path)
    assert matrix.verdict("X", "Y").covered is True
    # 基线里的关系不该被带进来（覆盖不是追加）
    assert matrix.verdict("0301001", "0303009").status == MATRIX_MISS


def test_category14_env_var_overrides_baseline(tmp_path, monkeypatch):
    """14 类字典同样支持环境变量覆盖。"""
    path = tmp_path / "local_cat14.json"
    path.write_text(
        json.dumps(
            {
                "version": "local-1",
                "classes": [{"seq": i, "code": f"{i:02d}", "name": name}
                            for i, name in enumerate(CATEGORY_14_ORDER, start=1)],
                "items": {"0301001": {"official_seq": 5}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(CATEGORY14_ENV, str(path))
    dictionary = load_category14_dictionary()
    assert dictionary.version == "local-1"
    assert dictionary.lookup("0301001").name == "治疗"
    assert dictionary.lookup("0303009").status == STATUS_MISS


# ---------------------------------------------------------------------------
# 14 类费用归集字典
# ---------------------------------------------------------------------------


def test_category14_lookup_covered():
    """字典命中 → 给出官方类别（序号 + 代码 + 名称）。"""
    dictionary = load_category14_dictionary()
    match = dictionary.lookup("0301001")
    assert match.status == STATUS_COVERED
    assert match.covered is True
    assert match.seq == 5
    assert match.name == "治疗"
    assert match.code == "05"
    assert match.label == "治疗（05）"
    assert match.as_dict()["name"] == "治疗"


def test_category14_lookup_miss_is_not_guessed():
    """字典未命中 → 字典未覆盖，类别字段一律留空（不编）。"""
    dictionary = load_category14_dictionary()
    match = dictionary.lookup("9999999")
    assert match.status == STATUS_MISS
    assert match.covered is False
    assert match.seq is None
    assert match.code is None
    assert match.name is None
    assert match.label == STATUS_MISS


def test_category14_pending_item_is_not_guessed():
    """待确认的项目码不给类别，只说明待谁确认。"""
    dictionary = load_category14_dictionary()
    pending = dictionary.pending.get("0313008")
    assert pending
    match = dictionary.lookup("0313008")
    assert match.status == STATUS_MISS
    assert "待确认" in match.note


def test_category14_coverage_over_real_dropfile_sample():
    """真实投递样例里的费用行项目码要能被 14 类字典覆盖（覆盖不到就明说）。"""
    dictionary = load_category14_dictionary()
    result = read_sample_workbook(FIXTURE_DIR / "admission_A.xlsx")
    codes = {fee.item_code for fee in result.fee_lines if fee.item_code}
    assert codes, "样例里应有费用行"
    report = dictionary.coverage(codes)
    assert report["total"] > 0
    # 样例里的项目码都应收敛到官方 14 类；未覆盖的必须在字典里显式登记为待确认
    for code in report["uncovered_codes"]:
        assert code in dictionary.pending, f"未覆盖的项目码 {code} 未登记待确认原因"


def test_category14_entries_are_consistent_with_classes():
    """字典里的每条映射都指向真实存在的 14 类（坏条目在解析时就该丢掉）。"""
    dictionary = load_category14_dictionary()
    for code, seq in dictionary.items.items():
        assert seq in dictionary.classes
        assert dictionary.classes[seq].name in CATEGORY_14_ORDER


# ---------------------------------------------------------------------------
# 构造对象直用
# ---------------------------------------------------------------------------


def test_matrix_can_be_constructed_in_memory():
    """矩阵可以直接用内存结构构造（便于后续算子接自己的矩阵）。"""
    from inpatient_fee_explain.binding.matrix import ConnotationEdge

    matrix = ConnotationMatrix(
        edges=[
            ConnotationEdge(parent="A", child="B", basis="基线"),
            ConnotationEdge(parent="B", child="C", basis="基线"),
        ],
        items={"A": "甲", "B": "乙", "C": "丙"},
    )
    matrix.check_integrity()
    assert matrix.verdict("A", "C").relation == RELATION_TRANSITIVE
    assert matrix.item_name("B") == "乙"
    assert matrix.as_dict()["edges"] == 2


def test_dictionary_as_dict_reports_issues():
    """字典自述里要带得上问题清单（口径漂移、丢条目都能看见）。"""
    dictionary = Category14Dictionary()
    assert dictionary.as_dict()["order_matches_official"] is False
    assert dictionary.status() == STATUS_COVERED
    dictionary.available = False
    assert dictionary.status() == STATUS_UNAVAILABLE
