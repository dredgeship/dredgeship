"""统计某章的知识点分布：各主题点数、最大主题、未归类数量。

    python -m tools.outline_stats 第2章
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m tools.outline_stats <章节关键词>")
        return 1

    conn = db.connect()
    key = argv[1]
    chapter = db.query_one(
        conn, "SELECT * FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
    )
    if not chapter:
        raise SystemExit(f"找不到章节：{key}")

    rows = db.query(
        conn,
        "SELECT k.id, k.name, k.order_no, "
        "(SELECT c.heading_path FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
        " WHERE kc.kp_id = k.id LIMIT 1) AS hp "
        "FROM knowledge_point k WHERE k.chapter_id = ? AND k.kind = 'core' ORDER BY k.order_no",
        (chapter["id"],),
    )

    groups: dict[str, list[str]] = {}
    ungrouped: list[str] = []
    for r in rows:
        path = db.loads(r["hp"] or "[]", [])
        topic = path[-2] if len(path) >= 2 else (path[-1] if path else None)
        if topic:
            groups.setdefault(topic, []).append(r["name"])
        else:
            ungrouped.append(r["name"])

    print(f"\n章节：{chapter['title']}")
    print(f"核心知识点 {len(rows)} 个｜主题 {len(groups)} 个｜未归类 {len(ungrouped)} 个")
    if not rows:
        print("\n（还没有知识点，先跑 python -m tools.reextract）")
        return 0

    ordered = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    print(f"\n按知识点数量排序（最多 {len(ordered[0][1])} 个/主题）：")
    for topic, items in ordered:
        bar = "█" * min(30, len(items))
        print(f"  {len(items):>3}  {bar:<30} {topic}")

    print("\n明细：")
    for topic, items in ordered:
        print(f"\n■ {topic}（{len(items)} 个）")
        for n in items:
            print(f"    - {n}")

    if ungrouped:
        print(f"\n■ 未归类内容（{len(ungrouped)} 个）")
        for n in ungrouped:
            print(f"    - {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
