"""按关键词查看知识点的事实、目标与要点。

    python -m tools.diag_kp sigmoid ReLU tanh
    python -m tools.diag_kp 激活函数
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402


def main(argv: list[str]) -> int:
    keys = argv[1:] or ["sigmoid"]
    conn = db.connect()

    where = " OR ".join(["name LIKE ?"] * len(keys))
    params = tuple(f"%{k}%" for k in keys)
    rows = db.query(
        conn,
        "SELECT k.id, k.name, k.kind, k.learning_objective, k.facts_json, k.chapter_id, "
        "(SELECT COUNT(*) FROM key_point p WHERE p.kp_id = k.id) AS np, "
        "(SELECT c.heading_path FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
        " WHERE kc.kp_id = k.id LIMIT 1) AS hp "
        "FROM knowledge_point k ORDER BY k.order_no",
    )
    matched = [r for r in rows if any(k in r["name"] for k in keys)]

    print(f"匹配 {len(matched)} 个知识点\n" + "=" * 70)
    for r in matched:
        facts = db.loads(r["facts_json"] or "[]", [])
        print(f"\n■ {r['name']}　[{r['kind']}]　{r['np']} 条要点　{len(facts)} 条事实")
        if r["learning_objective"]:
            print(f"  目标：{r['learning_objective']}")
        for f in facts:
            print(f"    - {f}")
        pts = db.query(conn, "SELECT content FROM key_point WHERE kp_id = ? ORDER BY order_no", (r["id"],))
        for p in pts:
            print(f"    · {p['content'][:70]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
