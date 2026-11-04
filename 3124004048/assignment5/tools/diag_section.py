"""专项检查某一小节：原文 → 知识点 → 归属与重复。只读，不改任何数据。

    python -m tools.diag_section 第4章 4.6

输出四块：
  ① 该小节的原文片段（含 heading_path）
  ② 挂在该小节下的知识点（目标 / 事实 / 要点 / 引文）
  ③ 归属核对：知识点的 kp_chunk 是否真的来自它被归到的小节
  ④ 重复检测：要点两两相似度、知识点目标重叠
"""
from __future__ import annotations

import sys
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.contracts import normalize_text  # noqa: E402


def _find_chapter(conn, key: str) -> dict:
    row = db.query_one(
        conn, "SELECT * FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
    )
    if not row:
        raise SystemExit(f"找不到章节：{key}")
    return row


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("用法：python -m tools.diag_section <章节关键词> <小节编号，如 4.6>")
        return 1

    conn = db.connect()
    chapter = _find_chapter(conn, argv[1])
    section = argv[2]

    chunks = db.query(
        conn,
        "SELECT id, paragraph_no, heading_path, page_label, content FROM source_chunk "
        "WHERE chapter_id = ? ORDER BY paragraph_no",
        (chapter["id"],),
    )

    # ① 属于该小节的原文片段
    print("=" * 74)
    print(f"① 原文片段（{chapter['title']} · {section}）")
    print("=" * 74)
    in_section = []
    for c in chunks:
        path = db.loads(c["heading_path"] or "[]", [])
        top = path[1] if len(path) >= 2 else ""
        if top.startswith(section + " ") or top.startswith(section + "."):
            in_section.append(c)
            print(f"\n[{c['paragraph_no']}] {' > '.join(path[1:]) if len(path) > 1 else '(无)'}")
            body = c["content"].strip()
            print("  " + body[:400].replace("\n", "\n  "))

    if not in_section:
        print("（没有片段归属这个编号，检查小节号是否写对）")
        return 0

    chunk_ids = {c["id"] for c in in_section}

    # ② 挂在这批片段上的知识点
    kps = db.query(
        conn,
        "SELECT DISTINCT k.id, k.name, k.brief, k.learning_objective, k.kind, k.facts_json, k.order_no "
        "FROM knowledge_point k JOIN kp_chunk kc ON kc.kp_id = k.id "
        "WHERE kc.chunk_id IN (" + ",".join("?" * len(chunk_ids)) + ") AND k.kind != 'deleted' "
        "ORDER BY k.order_no",
        tuple(chunk_ids),
    )

    print("\n" + "=" * 74)
    print(f"② 知识点（{len(kps)} 个）")
    print("=" * 74)
    for k in kps:
        facts = db.loads(k["facts_json"] or "[]", [])
        points = db.query(conn, "SELECT ref, content, must FROM key_point WHERE kp_id = ? ORDER BY order_no", (k["id"],))
        quotes = db.query(
            conn,
            "SELECT kc.chunk_id, kc.quote, c.heading_path FROM kp_chunk kc "
            "JOIN source_chunk c ON c.id = kc.chunk_id WHERE kc.kp_id = ?",
            (k["id"],),
        )
        print(f"\n■ [{k['kind']}] {k['name']}")
        print(f"  目标：{k['learning_objective'] or '(无)'}")
        print(f"  事实 {len(facts)} 条 / 要点 {len(points)} 条")
        for p in points:
            print(f"    {'*' if p['must'] else ' '} {p['ref']} {p['content'][:56]}")
        for q in quotes:
            path = db.loads(q["heading_path"] or "[]", [])
            belong = "✓" if q["chunk_id"] in chunk_ids else "✗ 不属于本小节"
            print(f"  引文 {belong}｜{path[-1] if path else '?'}")
            if q["quote"]:
                print(f"      「{q['quote'][:70]}」")

    # ③ 归属核对
    outside = db.query(
        conn,
        "SELECT DISTINCT k.name FROM knowledge_point k JOIN kp_chunk kc ON kc.kp_id = k.id "
        "JOIN source_chunk c ON c.id = kc.chunk_id "
        "WHERE k.chapter_id = ? AND k.kind != 'deleted' AND kc.chunk_id NOT IN ("
        + ",".join("?" * len(chunk_ids))
        + ") AND k.name IN ("
        + ",".join("?" * len(kps))
        + ")",
        (chapter["id"], *chunk_ids, *[k["name"] for k in kps]),
    ) if kps else []

    print("\n" + "=" * 74)
    print("③ 归属核对")
    print("=" * 74)
    print(f"  引文全部落在本小节的知识点：{len(kps) - len(outside)} / {len(kps)}")
    for o in outside:
        print(f"  ⚠ 有引文来自别处：{o['name']}")

    # ④ 重复检测
    print("\n" + "=" * 74)
    print("④ 重复检测（要点相似度 ≥ 0.55，或目标高度重合）")
    print("=" * 74)
    all_points = []
    for k in kps:
        for p in db.query(conn, "SELECT ref, content FROM key_point WHERE kp_id = ?", (k["id"],)):
            all_points.append((k["name"], p["ref"], normalize_text(p["content"])))
    hits = 0
    for i in range(len(all_points)):
        for j in range(i + 1, len(all_points)):
            a, b = all_points[i], all_points[j]
            ratio = SequenceMatcher(None, a[2], b[2]).ratio()
            if ratio >= 0.55:
                hits += 1
                print(f"  {ratio:.0%}  {a[0]}/{a[1]}  ≈  {b[0]}/{b[1]}")
    if not hits:
        print("  要点之间没有明显重复")

    print("\n  知识点目标两两比较：")
    for i in range(len(kps)):
        for j in range(i + 1, len(kps)):
            a = normalize_text((kps[i]["learning_objective"] or "") + kps[i]["brief"])
            b = normalize_text((kps[j]["learning_objective"] or "") + kps[j]["brief"])
            if not a or not b:
                continue
            ratio = SequenceMatcher(None, a, b).ratio()
            if ratio >= 0.5:
                print(f"  {ratio:.0%}  {kps[i]['name']}  ≈  {kps[j]['name']}")

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
