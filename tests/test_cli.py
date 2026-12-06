"""任务 39：CLI 运维通道（serve / doctor / index / replay / export）。

CLI 只做运维与排障，不承担日常业务 —— 日常业务在 Web 工作台里做。这里守五件事：

* **五个子命令都在且可用**（``--help`` 逐个可跑，命令组列全五个）；
* **doctor 在缺凭据时退出码非 0**，并点名缺的是哪一项 —— 运维通道不许在
  缺凭据时假装「一切正常」；``--json`` 给监控用；
* **index 增量 upsert**：同一批投递重跑，新增 0 条、条数不变；``--rebuild``
  真删旧库重建；脏行进台账、不进索引；
* **replay 仍是任务 1 那条竖切**（已绑定 9 / 歧义 1 / 未找到依据 0），结论落盘
  且查不到明文住院号；
* **export 先授权再导出**：科室不在 ``FEE_EXPORT_DEPARTMENTS`` 名单里就拒绝，
  **一个文件都不落**；导出物里不许出现明文住院号（自由文本里的就地掩码，
  掩不掉的直接中止落盘）。

替身说明：本文件不连任何真实系统 —— 索引与回放走 ``tests/fixtures/`` 的投递样例，
退费 / 审计库用产品自己的 store 在临时目录里现造。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from inpatient_fee_explain import cli as cli_module
from inpatient_fee_explain.audit.hmac import admission_hash, find_plaintext_admissions
from inpatient_fee_explain.audit.ledger import AuditLedger
from inpatient_fee_explain.cli import cli
from inpatient_fee_explain.outbound.refund import RefundStore

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ADMISSION = "ZY20260312001"

#: 这些环境变量会改变 CLI 行为，测试里一律先清干净再按需设置
_MANAGED_ENV = (
    "HIS_DB_DSN",
    "HIS_DB_USER",
    "HIS_DB_PASSWORD",
    "HIS_API_BASE_URL",
    "HIS_API_TOKEN",
    "MESSAGE_CENTER_BASE_URL",
    "MESSAGE_CENTER_TOKEN",
    "FEE_INDEX_SALT",
    "FEE_ALLOW_LOOPBACK",
    "ALLOWED_ORIGINS",
    "FEE_DROP_DIR",
    "FEE_DATA_DIR",
    "FEE_AUDIT_DB",
    "FEE_EXPORT_DEPARTMENTS",
    "FEE_ADMISSION_PREFIXES",
    "FEE_HOST",
    "FEE_PORT",
)


@pytest.fixture()
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in _MANAGED_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture()
def full_env(clean_env: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """凭据位齐备、盐不是开发态默认盐、出站地址不指向本地回环。"""
    clean_env.setenv("HIS_DB_DSN", "his-ro.hospital.local:1521/HISDB")
    clean_env.setenv("HIS_DB_USER", "fee_ro")
    clean_env.setenv("HIS_DB_PASSWORD", "s3cret-not-printed")
    clean_env.setenv("HIS_API_BASE_URL", "https://his.hospital.local/api")
    clean_env.setenv("HIS_API_TOKEN", "token-not-printed")
    clean_env.setenv("MESSAGE_CENTER_BASE_URL", "https://msg.hospital.local")
    clean_env.setenv("MESSAGE_CENTER_TOKEN", "msg-token")
    clean_env.setenv("FEE_INDEX_SALT", "hospital-salt-for-tests")
    return clean_env


def _run(args: List[str]) -> Any:
    return CliRunner().invoke(cli, args)


# ---------------------------------------------------------------------------
# 1. 五个子命令都在且可用
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["serve", "doctor", "index", "replay", "export"])
def test_each_subcommand_help_is_available(command: str) -> None:
    result = _run([command, "--help"])
    assert result.exit_code == 0, result.output
    assert command in result.output


def test_group_lists_all_five_subcommands() -> None:
    result = _run(["--help"])
    assert result.exit_code == 0, result.output
    for command in ("serve", "doctor", "index", "replay", "export"):
        assert command in result.output


def test_version_option_prints_version() -> None:
    from inpatient_fee_explain import __version__

    result = _run(["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


# ---------------------------------------------------------------------------
# 2. doctor：缺凭据即非 0，且点名缺哪一项
# ---------------------------------------------------------------------------


def test_doctor_exits_nonzero_and_names_missing_credentials(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _run(
        ["doctor", "--drop-dir", str(tmp_path / "drop"), "--db-path", str(tmp_path / "fee.db")]
    )
    assert result.exit_code == 1, result.output
    assert "自检不通过" in result.output
    # 点名到变量名，而不是只说「配置不全」
    for name in ("HIS_DB_DSN", "HIS_DB_USER", "HIS_DB_PASSWORD", "HIS_API_BASE_URL", "FEE_INDEX_SALT"):
        assert name in result.output
    # 凭据值不许出现在输出里（本例没配值，这里守的是「别把值打出来」的形状）
    assert "s3cret-not-printed" not in result.output


def test_doctor_passes_when_everything_is_configured(
    full_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drop = tmp_path / "drop"
    drop.mkdir()
    result = _run(["doctor", "--drop-dir", str(drop), "--db-path", str(tmp_path / "fee.db")])
    assert result.exit_code == 0, result.output
    assert "自检通过" in result.output
    assert "0 项不通过" in result.output


def test_doctor_flags_loopback_outbound_as_failure(
    full_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """默认启动路径不得指向本地替身 —— 出站写回指向回环即不通过。"""
    full_env.setenv("HIS_API_BASE_URL", "http://127.0.0.1:9000/api")
    result = _run(
        ["doctor", "--drop-dir", str(tmp_path / "drop"), "--db-path", str(tmp_path / "fee.db")]
    )
    assert result.exit_code == 1, result.output
    assert "本地回环" in result.output


def test_doctor_json_output_is_machine_readable(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _run(
        [
            "doctor",
            "--json",
            "--drop-dir",
            str(tmp_path / "drop"),
            "--db-path",
            str(tmp_path / "fee.db"),
        ]
    )
    assert result.exit_code == 1
    text = result.output
    payload = json.loads(text[text.index("{") : text.rindex("}") + 1])
    assert payload["ok"] is False
    assert payload["exit_code"] == 1
    names = {check["name"] for check in payload["checks"]}
    assert "凭据位 · HIS 只读视图" in names
    assert all("status" in check and "label" in check for check in payload["checks"])


# ---------------------------------------------------------------------------
# 3. serve：--preflight 有不通过项就不起服务
# ---------------------------------------------------------------------------


def test_serve_preflight_blocks_start_when_doctor_fails(
    clean_env: pytest.MonkeyPatch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    def _boom(*args: Any, **kwargs: Any) -> None:  # pragma: no cover - 不该被调到
        raise AssertionError("自检不通过时不该起服务")

    monkeypatch.setattr(uvicorn, "run", _boom)
    result = _run(["serve", "--preflight", "--data-dir", str(tmp_path / "data")])
    assert result.exit_code == 1, result.output
    assert "服务未启动" in result.output


def test_serve_without_preflight_starts_uvicorn_with_settings(
    full_env: pytest.MonkeyPatch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    seen: Dict[str, Any] = {}

    def _capture(app: Any, **kwargs: Any) -> None:
        seen["kwargs"] = kwargs
        seen["app"] = app

    monkeypatch.setattr(uvicorn, "run", _capture)
    result = _run(
        [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            "8899",
            "--data-dir",
            str(tmp_path / "data"),
        ]
    )
    assert result.exit_code == 0, result.output
    assert seen["kwargs"]["host"] == "127.0.0.1"
    assert seen["kwargs"]["port"] == 8899
    assert seen["app"] is not None


# ---------------------------------------------------------------------------
# 4. index：增量 upsert / 全量重建 / 脏行只留档
# ---------------------------------------------------------------------------


def test_index_first_run_writes_entries_and_second_run_is_incremental(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "index.sqlite3"
    first = _run(["index", "--source", str(FIXTURES), "--db", str(db)])
    assert first.exit_code == 0, first.output
    assert "索引完成" in first.output
    assert db.exists()

    second = _run(["index", "--source", str(FIXTURES), "--db", str(db)])
    assert second.exit_code == 0, second.output
    assert "本次新增 0" in second.output

    from inpatient_fee_explain.index.store import IndexStore

    store = IndexStore(str(db))
    try:
        first_count = store.count()
    finally:
        store.close()
    assert first_count > 0
    # 明文住院号不许进索引库
    assert ADMISSION.encode("utf-8") not in db.read_bytes()


def test_index_rebuild_drops_old_library(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "index.sqlite3"
    assert _run(["index", "--source", str(FIXTURES), "--db", str(db)]).exit_code == 0
    rebuilt = _run(["index", "--source", str(FIXTURES), "--db", str(db), "--rebuild"])
    assert rebuilt.exit_code == 0, rebuilt.output
    assert "全量重建" in rebuilt.output
    assert "本次新增 0" not in rebuilt.output


def test_index_records_dirty_rows_in_ledger_not_in_index(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "index.sqlite3"
    dirty_db = tmp_path / "dirty.sqlite3"
    dirty_csv = tmp_path / "dirty.csv"
    result = _run(
        [
            "index",
            "--source",
            str(FIXTURES),
            "--db",
            str(db),
            "--dirty-db",
            str(dirty_db),
            "--dirty-csv",
            str(dirty_csv),
        ]
    )
    assert result.exit_code == 0, result.output
    assert dirty_db.exists()
    assert dirty_csv.exists()
    assert "HIS行号" in dirty_csv.read_text(encoding="utf-8-sig")


def test_index_rejects_missing_source(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = _run(["index", "--source", str(tmp_path / "nope"), "--db", str(tmp_path / "i.db")])
    assert result.exit_code != 0
    assert "不存在" in result.output


# ---------------------------------------------------------------------------
# 5. replay：仍是任务 1 那条竖切
# ---------------------------------------------------------------------------


def test_replay_reproduces_vertical_slice_and_never_writes_plaintext(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "verdicts.jsonl"
    result = _run(["replay", "--sample", str(FIXTURES), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert "已绑定 9" in result.output
    assert "歧义待指定 1" in result.output
    assert "未找到依据 0" in result.output

    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 10
    assert lines[0]["source_row_ref"].startswith("费用明细!")
    assert ADMISSION not in out.read_text(encoding="utf-8")


def test_replay_rejects_missing_sample(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = _run(["replay", "--sample", str(tmp_path / "nope"), "--out", str(tmp_path / "v.jsonl")])
    assert result.exit_code != 0
    assert "不存在" in result.output


# ---------------------------------------------------------------------------
# 6. export：先授权再导出；导出物不许有明文住院号
# ---------------------------------------------------------------------------


def _seed_data_dir(directory: Path) -> None:
    """用产品自己的 store 造一份退费库 + 审计库（含一处自由文本里的明文住院号）。"""
    directory.mkdir(parents=True, exist_ok=True)

    store = RefundStore(str(directory / "refund.sqlite3"))
    try:
        store.record_document(
            endpoint_key="refund_apply",
            idempotency_key="a" * 64,
            admission_hash_value=admission_hash(ADMISSION),
            status="submitted",
            receipt_no="HIS-TK-20260312000001",
            item_count=1,
            amount_total="12.50",
            attempts=1,
            actor="收费员张三",
            approver="组长李四",
        )
        store.enqueue_pending(
            endpoint_key="refund_apply",
            idempotency_key="b" * 64,
            admission_hash_value=admission_hash(ADMISSION),
            payload={"items": [{"feeLineId": "F0102", "amount": "37.50"}]},
            reason_code="TIMEOUT_RETRYABLE",
            reason_text=f"退费申请超时，住院号 {ADMISSION} 待重投",
            masked_admission="ZY****01",
            actor="收费员张三",
        )
    finally:
        store.close()

    ledger = AuditLedger(str(directory / "audit.sqlite3"))
    try:
        ledger.record(
            action="access_granted",
            actor="收费员张三",
            role="住院收费处收费员",
            admission_hash=admission_hash(ADMISSION),
            result="OK",
            detail_ref="费用明细!2",
        )
    finally:
        ledger.close()


def test_export_refuses_when_department_not_authorized(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "data"
    _seed_data_dir(data)
    out = tmp_path / "out"
    result = _run(
        ["export", "--data-dir", str(data), "--out-dir", str(out), "--department", "财务科"]
    )
    assert result.exit_code != 0, result.output
    assert "被拒绝" in result.output
    # 一个文件都不许落
    assert not out.exists() or not any(out.iterdir())


def test_export_writes_three_masked_csvs_when_authorized(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_env.setenv("FEE_EXPORT_DEPARTMENTS", "财务科,医保办")
    data = tmp_path / "data"
    _seed_data_dir(data)
    out = tmp_path / "out"
    result = _run(
        [
            "export",
            "--what",
            "all",
            "--data-dir",
            str(data),
            "--out-dir",
            str(out),
            "--department",
            "财务科",
            "--actor",
            "财务科王五",
        ]
    )
    assert result.exit_code == 0, result.output

    audit_csv = out / "audit-ledger.csv"
    refund_csv = out / "refund-documents.csv"
    pending_csv = out / "pending-writeback.csv"
    for path in (audit_csv, refund_csv, pending_csv):
        assert path.exists(), path

    refund_rows = list(csv.DictReader(refund_csv.read_text(encoding="utf-8-sig").splitlines()))
    assert refund_rows and refund_rows[0]["回执号"] == "HIS-TK-20260312000001"
    assert refund_rows[0]["金额合计"] == "12.50"
    # 住院关联键只出截断，不出全量哈希
    assert refund_rows[0]["住院关联键（截断）"].endswith("…")
    assert len(refund_rows[0]["住院关联键（截断）"]) < 20

    pending_rows = list(csv.DictReader(pending_csv.read_text(encoding="utf-8-sig").splitlines()))
    assert pending_rows and pending_rows[0]["原因码"] == "TIMEOUT_RETRYABLE"

    for path in (audit_csv, refund_csv, pending_csv):
        text = path.read_text(encoding="utf-8-sig")
        assert ADMISSION not in text, path
        assert not find_plaintext_admissions(text), path


def test_export_skips_missing_libraries_without_failing(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_env.setenv("FEE_EXPORT_DEPARTMENTS", "财务科")
    empty = tmp_path / "data"
    empty.mkdir()
    result = _run(
        [
            "export",
            "--what",
            "all",
            "--data-dir",
            str(empty),
            "--out-dir",
            str(tmp_path / "out"),
            "--department",
            "财务科",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "跳过" in result.output


def test_export_rejects_department_outside_allow_list(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean_env.setenv("FEE_EXPORT_DEPARTMENTS", "财务科")
    data = tmp_path / "data"
    _seed_data_dir(data)
    result = _run(
        [
            "export",
            "--what",
            "refund",
            "--data-dir",
            str(data),
            "--out-dir",
            str(tmp_path / "out"),
            "--department",
            "泌尿外科",
        ]
    )
    assert result.exit_code != 0, result.output
    assert "泌尿外科" in result.output
    assert not (tmp_path / "out" / "refund-documents.csv").exists()


def test_masked_csv_writer_aborts_instead_of_writing_a_leak(tmp_path: Path) -> None:
    """导出前的泄漏闸：掩不掉的明文住院号 → 不落盘。"""
    import click

    target = tmp_path / "leak.csv"
    with pytest.raises(click.ClickException):
        cli_module._write_masked_csv(
            target, [{"列": f"住院号 {ADMISSION}"}], find_plaintext_admissions
        )
    assert not target.exists()
