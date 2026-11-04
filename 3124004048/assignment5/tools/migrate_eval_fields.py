"""给第一批评测样本补上 planned_* / gold_* / generation_status 字段。

背景：原来只有一个 expected_class，把"生成器想生成什么"和"实际是什么"混在一起。
s013 就是典型：计划生成 partial（漏 p1/p2），但复述其实讲全了，gold 应该是 complete，
同时要标记 generation_status = intent_failed，否则会掩盖生成环节的问题。

    python -m tools.migrate_eval_fields
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EVAL_DIR = ROOT / "data" / "eval"

# 人工确认过"生成意图没实现"的样本：planned 保留原意图，gold 改成实际情况
FIXES = {
    "s013": {
        "planned_class": "partial",
        "planned_missed": ["p2", "p1"],
        "gold_class": "complete",
        "gold_missed": [],
        "generation_status": "intent_failed",
        "note": "计划漏 p1/p2，但复述用「对应位置乘起来再加到一起」讲到了，实际是 complete",
    },
}


def main() -> int:
    jl_path = EVAL_DIR / "candidates.jsonl"
    if not jl_path.exists():
        raise SystemExit("找不到 candidates.jsonl")

    rows = [json.loads(l) for l in jl_path.open(encoding="utf-8") if l.strip()]
    changed = 0

    for r in rows:
        sid = r["sample_id"]
        if "planned_class" not in r:
            r["planned_class"] = r.get("expected_class", "")
            r["planned_missed"] = r.get("expected_missed", [])
            r["gold_class"] = r.get("expected_class", "")
            r["gold_missed"] = r.get("expected_missed", [])
            r["generation_status"] = "pending"
            changed += 1
        fix = FIXES.get(sid)
        if fix:
            for k in ("planned_class", "planned_missed", "gold_class", "gold_missed", "generation_status"):
                r[k] = fix[k]
            r["expected_class"] = fix["gold_class"]
            r["expected_missed"] = fix["gold_missed"]
            if fix.get("note"):
                base = (r.get("reviewer_note") or "").strip()
                r["reviewer_note"] = (base + "；" if base else "") + fix["note"]
            changed += 1

    with jl_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # CSV 同步重写
    csv_path = EVAL_DIR / "candidates.csv"
    cols = [
        "sample_id", "knowledge_point", "planned_class", "gold_class", "generation_status",
        "student_response", "planned_missed", "gold_missed", "intent_note", "auto_flags",
        "review_status", "reviewer_note",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([
                r["sample_id"], r["knowledge_point"], r["planned_class"], r["gold_class"],
                r["generation_status"], r["student_response"],
                ",".join(r.get("planned_missed") or []), ",".join(r.get("gold_missed") or []),
                r.get("intent_note", ""), ",".join(r.get("auto_flags") or []),
                r.get("review_status", "pending"), r.get("reviewer_note", ""),
            ])

    print(f"已更新 {changed} 处，共 {len(rows)} 条样本")
    fails = [r for r in rows if r["generation_status"] == "intent_failed"]
    print(f"intent_failed：{len(fails)} 条")
    for r in fails:
        print(f"  {r['sample_id']} 计划 {r['planned_class']} → 实际 {r['gold_class']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
