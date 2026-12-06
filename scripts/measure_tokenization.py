#!/usr/bin/env python3
"""在压力集上度量中文分词的鲁棒性指标。

**这不是通过判定的门槛** —— 压力集是脚本生成的同构语料，不是金标准
（truth 在 ``tests/gold/``）。这里量三样东西，纯属鲁棒性观测：

1. **词典命中率** —— 切出来的词里有多少真来自医学词条词典；
2. **降级比例** —— 有多少条记录走了「降级切分」（字符二元）路径；
3. **耗时** —— 分词本身的吞吐（毫秒/千条）。

用法::

    python scripts/measure_tokenization.py                 # 默认压力集 batch_001
    python scripts/measure_tokenization.py --batch 3        # 第 3 批
    python scripts/measure_tokenization.py --json           # 机器可读输出
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from inpatient_fee_explain.adapters.dropfile_csv import (  # noqa: E402
    read_csv_directory,
)
from inpatient_fee_explain.index.bm25 import BM25Tokenizer  # noqa: E402

#: 实体种类 → 该实体的可检索正文（与索引层同一口径）
CONTENT_FIELDS: Dict[str, tuple] = {
    "fee": ("item_name", "item_code", "charge_type", "category_14"),
    "order": ("order_content", "item_code", "order_dept", "order_doctor"),
    "execution": ("exec_result", "exec_dept", "exec_nurse", "order_no"),
    "note": ("note_type", "segment", "author"),
}


def content_of(kind: str, entity: Any) -> str:
    parts = [str(getattr(entity, field, "") or "") for field in CONTENT_FIELDS[kind]]
    return " ".join(part for part in parts if part)


def measure(batch_dir: Path) -> Dict[str, Any]:
    result = read_csv_directory(batch_dir)
    tokenizer = BM25Tokenizer()
    started = time.perf_counter()
    total_tokens = 0
    dictionary_tokens = 0
    degraded_records = 0
    records = 0
    per_entity: Dict[str, Dict[str, int]] = {}

    for kind, items in result.entities.items():
        bucket = per_entity.setdefault(
            kind, {"records": 0, "tokens": 0, "dictionary_tokens": 0, "degraded": 0}
        )
        for entity in items:
            tokenized = tokenizer.tokenize(content_of(kind, entity))
            records += 1
            bucket["records"] += 1
            total_tokens += tokenized.total_tokens
            dictionary_tokens += tokenized.dictionary_tokens
            bucket["tokens"] += tokenized.total_tokens
            bucket["dictionary_tokens"] += tokenized.dictionary_tokens
            if tokenized.mode == BM25Tokenizer.MODE_DEGRADED:
                degraded_records += 1
                bucket["degraded"] += 1

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "batch": batch_dir.name,
        "records": records,
        "tokens": total_tokens,
        "dictionary_tokens": dictionary_tokens,
        "dictionary_hit_rate": round(
            dictionary_tokens / total_tokens if total_tokens else 0.0, 4
        ),
        "degraded_records": degraded_records,
        "degraded_rate": round(degraded_records / records if records else 0.0, 4),
        "elapsed_ms": round(elapsed_ms, 3),
        "per_entity": per_entity,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="压力集分词鲁棒性度量")
    parser.add_argument(
        "--stress-root",
        type=Path,
        default=ROOT / "tests" / "stress" / "synthetic-v1" / "csv",
        help="压力集 csv 目录",
    )
    parser.add_argument("--batch", type=int, default=1, help="第几批（从 1 起）")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args()

    batch_dir = args.stress_root / f"batch_{args.batch:03d}"
    if not batch_dir.exists():
        print(f"[NO] 压力集不存在：{batch_dir}", file=sys.stderr)
        return 2

    report = measure(batch_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"压力集分词鲁棒性度量（{report['batch']}）")
    print(f"  记录数            : {report['records']}")
    print(f"  切出词条数        : {report['tokens']}")
    print(f"  词典命中词条      : {report['dictionary_tokens']}")
    print(f"  词典命中率        : {report['dictionary_hit_rate']:.4f}")
    print(f"  降级切分记录数    : {report['degraded_records']}")
    print(f"  降级比例          : {report['degraded_rate']:.4f}")
    print(f"  分词耗时          : {report['elapsed_ms']:.3f} ms")
    print("  分实体：")
    for kind, bucket in sorted(report["per_entity"].items()):
        rate = (
            bucket["dictionary_tokens"] / bucket["tokens"] if bucket["tokens"] else 0.0
        )
        print(
            f"    {kind:<10} 记录 {bucket['records']:>5}  词条 {bucket['tokens']:>6}  "
            f"词典命中率 {rate:.4f}  降级 {bucket['degraded']}"
        )
    print("  说明：以上为鲁棒性指标，不参与通过判定（金标准在 tests/gold/）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
