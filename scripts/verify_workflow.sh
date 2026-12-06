#!/usr/bin/env bash
# 发布前可重复验证：从零建虚拟环境、装依赖、跑全量测试、起服务打健康检查、离线回放一次。
#
# 用法：
#   bash scripts/verify_workflow.sh          # 跑完整流程（约 3–6 分钟）
#   KEEP_WORK=1 bash scripts/verify_workflow.sh
#                                            # 保留临时工作目录，排障用
#   PYTHON=python3.12 bash scripts/verify_workflow.sh
#                                            # 指定解释器（需 3.10+，带 venv）
#
# 设计约束：
#   * 只在临时目录里落库、落日志、落导出物，**不往仓库里写运行产物**；
#   * 每一步失败就停，并打印该步的日志尾巴，退出码即失败步骤的退出码；
#   * 不依赖仓库外的东西：只认 requirements.txt / pyproject.toml / tests/fixtures/。
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT" || { printf '进不去项目目录：%s\n' "$ROOT" >&2; exit 1; }

STEP=0
FAILED=0
PASSED=0
: "${KEEP_WORK:=0}"

say()  { printf '\n== [%d/5] %s\n' "$STEP" "$1"; }
ok()   { PASSED=$((PASSED + 1)); printf '   OK    %s\n' "$1"; }
bad()  { FAILED=$((FAILED + 1)); printf '   FAIL  %s\n' "$1" >&2; }
die()  {
  local msg=$1 rc=${2:-1} log=${3:-}
  bad "$msg"
  if [ -n "$log" ] && [ -f "$log" ]; then
    printf '\n---- %s 最后 40 行 ----\n' "$log" >&2
    tail -n 40 "$log" >&2
    printf '---- %s ----\n\n' "$log" >&2
  fi
  exit "$rc"
}

# ---------------------------------------------------------------- 临时工作目录
WORK=$(mktemp -d "${TMPDIR:-/tmp}/ife-verify-XXXXXX") || {
  printf '建不了临时目录\n' >&2
  exit 1
}
export TMPDIR="$WORK/tmp"          # pytest 的 tmp 根也放这儿，别污染系统 TMPDIR
mkdir -p "$TMPDIR" "$WORK/data" "$WORK/drop" "$WORK/out"
SERVE_PID=""

cleanup() {
  local code=$?
  if [ -n "$SERVE_PID" ] && kill -0 "$SERVE_PID" 2>/dev/null; then
    kill "$SERVE_PID" 2>/dev/null || true
    wait "$SERVE_PID" 2>/dev/null || true
  fi
  # pip 的可编辑安装会在 src/ 下留 egg-info；它是构建残留，不留在工作区
  rm -rf "$ROOT"/src/*.egg-info 2>/dev/null || true
  if [ "$KEEP_WORK" = "1" ] || [ "$code" -ne 0 ]; then
    printf '\n工作目录保留在：%s\n' "$WORK" >&2
  elif [ "${WORK##*/}" != "${WORK##*/ife-verify-*}" ]; then
    # 只删本次自建、名字带固定前缀的临时目录（路径形式再核一遍，别碰别处）
    "${VENVPY:-python3}" - "$WORK" <<'PY' || printf '临时目录没删掉，可手动清理：%s\n' "$WORK" >&2
import shutil, sys
from pathlib import Path

target = Path(sys.argv[1]).resolve()
if not target.name.startswith("ife-verify-") or target.parent == Path("/"):
    sys.exit(f"拒绝删除：{target} 不符合 ife-verify-* 约定")
shutil.rmtree(target, ignore_errors=True)
PY
  else
    printf '临时目录名不合前缀约定，不删：%s\n' "$WORK" >&2
  fi
  exit "$code"
}
trap cleanup EXIT INT TERM

# ---------------------------------------------------------------- 解释器
pick_python() {
  local cand
  for cand in "${PYTHON:-}" python3.10 python3.11 python3.12 python3 python; do
    [ -n "$cand" ] || continue
    command -v "$cand" >/dev/null 2>&1 || continue
    if "$cand" -c 'import sys,venv; raise SystemExit(0 if sys.version_info[:2] >= (3,10) else 1)' \
        >/dev/null 2>&1; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

# ---------------------------------------------------------------- 服务就绪探测
wait_healthcheck() {
  local url=$1 tries=60 i
  for ((i = 1; i <= tries; i++)); do
    if curl -fsS --max-time 2 "$url" >"$WORK/health.txt" 2>/dev/null; then
      grep -q 'EVERYTHING OK' "$WORK/health.txt" && return 0
    fi
    if [ -n "$SERVE_PID" ] && ! kill -0 "$SERVE_PID" 2>/dev/null; then
      return 2   # 进程自己退了，别再等
    fi
    sleep 0.5
  done
  return 1
}

PY=$(pick_python) || {
  printf '找不到 3.10+ 的解释器（可用 PYTHON=... 指定）\n' >&2
  exit 1
}
printf '项目：%s\n解释器：%s（%s）\n工作目录：%s\n' \
  "$ROOT" "$PY" "$("$PY" -c 'import platform;print(platform.python_version())')" "$WORK"
command -v curl >/dev/null 2>&1 || { printf '缺 curl，健康检查打不了\n' >&2; exit 1; }

# ================================================================ 1 建环境装依赖
STEP=$((STEP + 1)); say "建虚拟环境并装依赖（pip install -e .[dev]）"
"$PY" -m venv "$WORK/venv" >"$WORK/venv.log" 2>&1 \
  || die "venv 建不起来" 1 "$WORK/venv.log"
VENVPY="$WORK/venv/bin/python"
"$VENVPY" -m pip install --disable-pip-version-check -q --upgrade pip >>"$WORK/venv.log" 2>&1 \
  || die "pip 升级失败" 1 "$WORK/venv.log"
"$VENVPY" -m pip install --disable-pip-version-check -q -e '.[dev]' >>"$WORK/venv.log" 2>&1 \
  || die "依赖装不上（离线机器请先备好 wheel）" 1 "$WORK/venv.log"
"$WORK/venv/bin/fee-explain" --version >"$WORK/version.txt" 2>&1 \
  || die "装完了但 fee-explain 命令起不来" 1 "$WORK/version.txt"
ok "依赖就绪，$(tr -d '\n' <"$WORK/version.txt")"
printf '   运行期依赖：%s 个包\n' \
  "$("$VENVPY" -c 'import importlib.metadata as m,re,sys
reqs=[r for r in m.requires("inpatient-fee-explain") or [] if "extra ==" not in r]
print(len(reqs))')"

# ================================================================ 2 全量测试
STEP=$((STEP + 1)); say "跑全量测试 pytest（pyproject 的 addopts 已带 -q）"
"$VENVPY" -m pytest >"$WORK/pytest.log" 2>&1
rc=$?
# 只取最后那条「N passed / N failed」汇总行；再 -q 一层会把这条也压掉
summary=$(grep -E "[0-9]+ (passed|failed|error)" "$WORK/pytest.log" | tail -n 1 \
  | sed -E 's/^=+ *//; s/ *=+$//')
if [ "$rc" -ne 0 ]; then
  die "pytest 没全绿（rc=${rc}）" "$rc" "$WORK/pytest.log"
fi
printf '   %s\n' "${summary:-（pytest 退出码 0，但没解析到汇总行）}"
ok "全量测试通过"

# ================================================================ 3 起服务 + 健康检查
STEP=$((STEP + 1)); say "起常驻服务并打 /healthcheck"
PORT=$("$VENVPY" -c 'import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')
export FEE_DATA_DIR="$WORK/data" FEE_DROP_DIR="$WORK/drop"
export FEE_INDEX_SALT=$("$VENVPY" -c 'import secrets;print(secrets.token_hex(32))')
"$WORK/venv/bin/fee-explain" serve --host 127.0.0.1 --port "$PORT" \
  --data-dir "$WORK/data" >"$WORK/serve.log" 2>&1 &
SERVE_PID=$!
wait_healthcheck "http://127.0.0.1:$PORT/healthcheck"
hc=$?
if [ "$hc" -ne 0 ]; then
  die "服务没起来或 /healthcheck 不通（${PORT}）" 2 "$WORK/serve.log"
fi
printf '   curl http://127.0.0.1:%s/healthcheck -> %s\n' "$PORT" "$(tr -d '\n' <"$WORK/health.txt")"
HOME_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/")
[ "$HOME_CODE" = "200" ] || die "主屏打不开（HTTP ${HOME_CODE}）" 3 "$WORK/serve.log"
ok "服务就绪，主屏 HTTP 200"

# ================================================================ 4 跑一次 replay
STEP=$((STEP + 1)); say "离线回放一次投递文件（fee-explain replay）"
"$WORK/venv/bin/fee-explain" replay --sample tests/fixtures/ \
  --out "$WORK/out/verdicts.jsonl" >"$WORK/replay.log" 2>&1 \
  || die "replay 失败" 4 "$WORK/replay.log"
tail -n 1 "$WORK/replay.log" | sed 's/^/   /'
ROWS=$("$VENVPY" - "$WORK/out/verdicts.jsonl" <<'PY'
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
assert rows, "结论文件是空的"
keys = sorted({r["verdict"] for r in rows})
print(f"{len(rows)}|{'/'.join(keys)}")
PY
)
[ -n "$ROWS" ] || die "结论文件为空或不是逐行 JSON" 5 "$WORK/replay.log"
N_ROWS=${ROWS%%|*}
N_VERDICTS=${ROWS##*|}
[ "$N_ROWS" -ge 1 ] || die "结论条数为 0" 6 "$WORK/replay.log"
ok "回放落盘 $N_ROWS 条结论，判定取值：$N_VERDICTS"

# 停服务：后面不该再有进程攥着临时库
kill "$SERVE_PID" 2>/dev/null || true
wait "$SERVE_PID" 2>/dev/null || true
SERVE_PID=""

# ================================================================ 5 发布内容自检
STEP=$((STEP + 1)); say "发布内容自检（该留的在、该排除的没被排除）"
"$VENVPY" - "$ROOT" <<'PY'
import fnmatch, pathlib, sys

root = pathlib.Path(sys.argv[1])
MUST_KEEP = [
    "README.md", "LICENSE", "qrcode.jpg", "pyproject.toml", "requirements.txt",
    ".env.example", ".gitignore",
    "src/inpatient_fee_explain/serve.py",
    "docs/concepts/visual-target.md",
    "docs/screenshots/01-main-ready-1440.png",
    "docs/screenshots/09-explanation-sheet.png",
    "docs/api-spec.md", "docs/DEPLOY.md",
    "tests/gold", "tests/fixtures",
    "reports/gold-matrix.json", "reports/gold-matrix.md",
    "scripts/verify_workflow.sh",
]
# 运行时产物：允许存在（谁刚跑过测试就会有），但必须被 .gitignore 挡住
MUST_IGNORE = ["out/", "data/", "__pycache__", ".pytest_cache", "*.pyc", "logs/"]

pats = [
    ln.strip() for ln in (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    if ln.strip() and not ln.strip().startswith("#")
]

def ignored(rel: str):
    p = pathlib.PurePosixPath(rel)
    for pat in pats:
        neg = pat.startswith("!")
        core = pat.lstrip("!").strip().rstrip("/")
        if not core:
            continue
        cand = core.lstrip("/")
        if "/" in cand:
            hit = fnmatch.fnmatch(rel, cand) or rel.startswith(cand + "/")
        else:
            hit = any(fnmatch.fnmatch(part, cand) for part in p.parts)
        if hit:
            return None if neg else pat
    return None

fail = 0
for rel in MUST_KEEP:
    if not (root / rel).exists():
        print(f"   FAIL  缺文件：{rel}")
        fail += 1
print(f"   OK    保留项 {len(MUST_KEEP)} 项全在")

for rel in ("qrcode.jpg", "tests/gold", "tests/gold/loader.py",
            "docs/screenshots/01-main-ready-1440.png", "reports/gold-matrix.json"):
    hit = ignored(rel)
    if hit:
        print(f"   FAIL  .gitignore 的 `{hit}` 会把 {rel} 挡在仓库外")
        fail += 1
print("   OK    qrcode.jpg / tests/gold / docs/screenshots / reports 均未被 .gitignore 排除")

for rel in MUST_IGNORE:
    hit = ignored(rel.rstrip("/") + "/x.py" if rel.endswith("/") else rel)
    if not hit:
        print(f"   FAIL  .gitignore 没挡住运行时产物：{rel}")
        fail += 1
print("   OK    运行时产物（out / data / logs / __pycache__ / .pytest_cache / *.pyc）仍被排除")

leftover = [str(p.relative_to(root)) for p in root.rglob("__pycache__")
            if ".venv" not in p.parts]
print(f"   INFO  工作区现存 __pycache__：{len(leftover)} 处"
      + ("（发布前跑 task 16 的清理步骤即可）" if leftover else ""))
sys.exit(1 if fail else 0)
PY
rc=$?
if [ "$rc" -ne 0 ]; then
  die "发布内容自检不通过" "$rc"
fi
ok "发布内容自检通过"

# ================================================================ 汇总
printf '\n以下全部跑通：\n'
printf '  1. 干净虚拟环境 + pip install -e .[dev]\n'
printf '  2. pytest -q 全量通过（%s）\n' "$summary"
printf '  3. fee-explain serve 起来，/healthcheck 返回 EVERYTHING OK，主屏 HTTP 200\n'
printf '  4. fee-explain replay 落盘 %s 条结论（%s）\n' "$N_ROWS" "$N_VERDICTS"
printf '  5. 发布内容自检：保留项齐全、.gitignore 未误伤交付物\n'
printf '检查项：%d 通过 / %d 失败\n' "$PASSED" "$FAILED"
exit 0
