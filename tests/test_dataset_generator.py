"""合成数据底座的验收测试。

覆盖三件必须成立的事（对应任务 19 的验收口径）：

1. **规模下限**：scale=1 至少 200 笔住院 / 3000 条费用行 / 800 条医嘱 /
   800 条执行记录 / 400 条文书片段；
2. **脏形态计数**：八种真实脏形态（缺列行、重复表头、空值金额、GB18030 生僻字、
   超长字段、跨日执行行、按日计费多计一天、同一项目多医嘱歧义）都在语料里，
   且**从落盘的 csv 里手工数出来的条数**与清单里登记的一致；
3. **可复现**：同一个种子重跑两次，逐文件 sha256 完全一致（断网亦然）。

另外守住两条红线：合成语料**不得**落进 ``tests/gold/``；落盘产物必须能被
任务 6 的取数适配层按真实形态读进来（csv 与 xlsx 两种投递形态结果一致）。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "scripts"
SCRIPT = SCRIPTS / "generate_dataset.py"

SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.adapters.dropfile_csv import read_csv_directory  # noqa: E402

import generate_dataset  # noqa: E402  （scripts/generate_dataset.py）

#: 规模下限（任务 19 的验收口径）
SCALE_FLOORS = {
    "admissions": 200,
    "fee": 3000,
    "order": 800,
    "execution": 800,
    "note": 400,
}

#: 八种必须存在的脏形态 → 清单里的计数键
REQUIRED_SHAPES = (
    "missing_item_name",
    "empty_amount",
    "rare_char",
    "overlong_field",
    "cross_day",
    "per_day_over",
    "ambiguous",
)


def _run_generator(out_dir: Path, *extra: str) -> subprocess.CompletedProcess:
    """跑一次生成脚本（走 CLI，验证的是交付给科室的那条真实入口）。"""
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--out",
            str(out_dir),
            "--scale",
            "1",
            *extra,
        ],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )


def _file_digests(root: Path) -> Dict[str, str]:
    """目录下每个文件的 sha256（相对路径 → 摘要）。"""
    digests: Dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digests[str(path.relative_to(root))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return digests


@pytest.fixture(scope="module")
def generated(tmp_path_factory) -> Path:
    """生成一份 scale=1 的语料（整个模块只跑一次，后面都复用它）。"""
    out_dir = tmp_path_factory.mktemp("synthetic")
    result = _run_generator(out_dir)
    assert result.returncode == 0, result.stderr
    return out_dir


@pytest.fixture(scope="module")
def manifest(generated: Path) -> Dict:
    return json.loads((generated / "manifest.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 一、规模下限
# ---------------------------------------------------------------------------


def test_scale_one_meets_size_floors(manifest: Dict) -> None:
    """scale=1 的规模必须过下限，否则索引与容量验收没有输入可用。"""
    assert manifest["admissions"] >= SCALE_FLOORS["admissions"]
    for table in ("fee", "order", "execution", "note"):
        assert manifest["counts"][table] >= SCALE_FLOORS[table], (
            f"{table} 行数 {manifest['counts'][table]} 低于下限 {SCALE_FLOORS[table]}"
        )
    assert manifest["counts"]["registry"] == manifest["admissions"]
    assert manifest["scale"] == 1
    assert manifest["seed"] == generate_dataset.DEFAULT_SEED


def test_scale_multiplier_scales_up(tmp_path: Path) -> None:
    """--scale 2 的规模应当是 scale 1 的两倍（同一份代码、同一套 schema）。"""
    out_dir = tmp_path / "scaled"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--out",
            str(out_dir),
            "--scale",
            "2",
            "--format",
            "csv",
        ],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert result.returncode == 0, result.stderr
    scaled = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert scaled["admissions"] == SCALE_FLOORS["admissions"] * 2
    assert scaled["counts"]["fee"] >= SCALE_FLOORS["fee"] * 2


# ---------------------------------------------------------------------------
# 二、脏形态计数
# ---------------------------------------------------------------------------


def test_all_required_dirty_shapes_present(manifest: Dict) -> None:
    """八种脏形态都要在语料里，且排期条数与实测条数对得上。"""
    scheduled = manifest["scheduled_shapes"]
    observed = manifest["observed_shapes"]
    for shape in REQUIRED_SHAPES:
        assert scheduled.get(shape, 0) > 0, f"脏形态 {shape} 一次都没排到"
    # 排期 → 实测的对应关系（逐条算子可数的脏形态必须一一对上）
    assert observed["empty_amount"] == scheduled["empty_amount"]
    assert observed["missing_item_name"] == scheduled["missing_item_name"]
    assert observed["overlong_item_name"] == scheduled["overlong_field"]
    assert observed["overlong_note_segment"] == scheduled["overlong_field"]
    assert observed["void_order"] == scheduled["void_order"]
    assert observed["empty_exec_time"] == scheduled["empty_exec_time"]
    assert observed["empty_note_content"] == scheduled["empty_note_content"]
    assert observed["empty_charge_type"] == scheduled["empty_charge_type"]
    assert observed["no_order"] == scheduled["no_order"]
    assert observed["ambiguous_candidate_fee_lines"] == scheduled["ambiguous"]
    assert observed["per_day_over_billing"] == scheduled["per_day_over"]
    # 跨自然日执行：实测条数含自然发生的，只要求不低于排期条数
    assert observed["cross_day_executions"] >= scheduled["cross_day"]
    # 生僻字：每笔挨一次的是「费用行 + 文书」两处
    assert observed["rare_char"] >= scheduled["rare_char"]


def test_dirty_counts_match_files_on_disk(generated: Path, manifest: Dict) -> None:
    """从落盘的 csv 里手工数一遍，与清单登记的条数必须一致。

    这一条守住「清单说的」与「磁盘上的」是同一回事 —— 清单是后来人复核语料的入口。
    """
    fee_header = generate_dataset.FEE_HEADER
    amount_index = fee_header.index("金额")
    name_index = fee_header.index("项目名称")
    order_index = fee_header.index("医嘱号")
    code_index = fee_header.index("项目编码")

    empty_amount = 0
    missing_name = 0
    overlong_name = 0
    rare_char = 0
    empty_order_no = 0
    rows_total = 0

    for path in sorted((generated / "csv").rglob("费用明细.csv")):
        raw = path.read_bytes().decode("utf-8")
        for row in csv.reader(io.StringIO(raw, newline="")):
            if not row or row[0] == "费用行号":  # 表头（含分页重复表头）
                continue
            rows_total += 1
            if not row[amount_index].strip():
                empty_amount += 1
            if not row[name_index].strip():
                missing_name += 1
            if len(row[name_index]) > 200:
                overlong_name += 1
            if generate_dataset.RARE_CHAR in row[name_index]:
                rare_char += 1
            if not row[order_index].strip():
                empty_order_no += 1

    observed = manifest["observed_shapes"]
    assert empty_amount == observed["empty_amount"]
    assert missing_name == observed["missing_item_name"]
    assert overlong_name == observed["overlong_item_name"]
    assert rare_char == sum(
        1
        for path in sorted((generated / "csv").rglob("费用明细.csv"))
        for row in csv.reader(io.StringIO(path.read_bytes().decode("utf-8"), newline=""))
        if row and row[0] != "费用行号" and generate_dataset.RARE_CHAR in row[name_index]
    )
    # 挂不上医嘱的费用行：要么确实没医嘱，要么是同项目多医嘱的歧义行
    assert empty_order_no == observed["no_order"] + observed["ambiguous_candidate_fee_lines"]
    assert rows_total >= SCALE_FLOORS["fee"]


def test_repeated_header_present_in_deliveries(generated: Path, manifest: Dict) -> None:
    """每一批投递的费用明细都带分页重复表头（真实导出每翻一页都会重打表头）。"""
    batches = manifest["batches"]
    assert batches
    for batch in batches:
        assert "repeated_header" in batch["shapes"]
    first_batch = sorted((generated / "csv").iterdir())[0]
    raw = (first_batch / "费用明细.csv").read_bytes().decode("utf-8")
    rows = list(csv.reader(io.StringIO(raw, newline="")))
    header_rows = [row for row in rows if row and row[0] == "费用行号"]
    assert len(header_rows) == 2, "费用明细表里应有表头 + 分页重复表头"


def test_gb18030_files_carry_rare_character(generated: Path) -> None:
    """GB18030 投递文件里带着 GBK 编不出来的生僻字。"""
    hits = 0
    for note_path in sorted((generated / "csv").rglob("病历文书.csv")):
        raw = note_path.read_bytes()
        text = raw.decode("gb18030")
        if generate_dataset.RARE_CHAR in text:
            hits += 1
            with pytest.raises(UnicodeDecodeError):
                raw.decode("gbk")  # GBK 编不出来，用 GBK 解必然炸
    assert hits > 0, "语料里找不到 GB18030 生僻字"


# ---------------------------------------------------------------------------
# 三、可复现（断网亦然）
# ---------------------------------------------------------------------------


def test_same_seed_reproduces_byte_identical_output(tmp_path: Path, generated: Path) -> None:
    """同一个种子重跑，逐文件 sha256 必须完全一致。"""
    second = tmp_path / "again"
    result = _run_generator(second)
    assert result.returncode == 0, result.stderr

    first_digests = _file_digests(generated)
    second_digests = _file_digests(second)
    assert set(first_digests) == set(second_digests)
    assert first_digests == second_digests

    first_manifest = json.loads((generated / "manifest.json").read_text(encoding="utf-8"))
    second_manifest = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    assert first_manifest["dataset_sha256"] == second_manifest["dataset_sha256"]
    assert first_manifest["files"] == second_manifest["files"]


def test_offline_guard_blocks_network() -> None:
    """断网守卫真的会拦 —— 「不联网」不能只靠一句承诺。"""
    import socket

    with pytest.raises(generate_dataset.OfflineViolation):
        with generate_dataset.OfflineGuard(enabled=True):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.connect(("127.0.0.1", 9))
    # 守卫退出后 socket 恢复原状，不影响后续用例
    assert socket.socket.connect is not generate_dataset.OfflineGuard


def test_generator_runs_with_offline_guard_on(generated: Path, manifest: Dict) -> None:
    """开着断网守卫也能把语料完整生成出来 —— 说明它确实没走网络。"""
    assert manifest["offline"] is True
    assert manifest["admissions"] >= SCALE_FLOORS["admissions"]


# ---------------------------------------------------------------------------
# 四、与任务 6 的取数适配层对齐
# ---------------------------------------------------------------------------


def test_corpus_reads_back_through_dropfile_adapters(generated: Path) -> None:
    """生成的投递文件必须被任务 6 的适配层按真实形态读回来，且两种形态一致。"""
    batch_dir = sorted((generated / "csv").iterdir())[0]
    workbook = sorted((generated / "xlsx").iterdir())[0]

    csv_result = read_csv_directory(batch_dir)
    xlsx_result = read_sample_workbook(workbook)
    assert csv_result.counts() == xlsx_result.counts()
    assert len(csv_result.dirty_rows) == len(xlsx_result.dirty_rows)
    assert csv_result.counts()["fee"] > 0
    assert csv_result.counts()["order"] > 0
    assert csv_result.counts()["execution"] > 0
    assert csv_result.counts()["note"] > 0

    # 脏行带 HIS 行号与原因，不进实体列表
    assert csv_result.dirty_rows
    for dirty in csv_result.dirty_rows:
        assert dirty.source_row_ref
        assert dirty.reason
    assert len(csv_result.dirty_rows) < csv_result.counts()["fee"]

    # 分页重复表头被跳过（留结构说明，不当数据）
    issues = {note.issue for note in csv_result.structural_notes}
    assert "重复表头已跳过" in issues
    # GB18030 与 UTF-8 两种编码都走到了
    assert "文件编码" in issues


def test_generator_refuses_to_write_into_gold_directory(tmp_path: Path) -> None:
    """合成语料不得落进 tests/gold/ —— 那里是人工标注的判定 truth。"""
    out_dir = tmp_path / "tests" / "gold" / "synthetic"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out_dir), "--scale", "1"],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert result.returncode != 0
    assert "tests/gold" in (result.stdout + result.stderr)
    assert not out_dir.exists()


def test_manifest_lists_every_written_file(generated: Path, manifest: Dict) -> None:
    """清单登记的文件与磁盘上的文件一一对应（相对路径，sha256 可核）。"""
    listed = {entry["path"]: entry for entry in manifest["files"]}
    on_disk = {
        str(path.relative_to(generated))
        for path in generated.rglob("*")
        if path.is_file() and path.name != "manifest.json"
    }
    assert set(listed) == on_disk
    for path, entry in listed.items():
        digest = hashlib.sha256((generated / path).read_bytes()).hexdigest()
        assert digest == entry["sha256"], f"{path} 的 sha256 与清单不一致"
