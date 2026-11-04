"""原文覆盖表：每段原文最后落在哪个知识点里。

    python -m tools.coverage_table 第1章

用途：以**原文**为准检查覆盖，而不是以某个版本的提取结果为准。
     标了「未被引用」的片段，就是没被任何知识点吸收的内容。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402


def _find_chapter(conn, key: str) -> dict:
    if key.startswith("ch_"):
        row = db.query_one(conn, "SELECT * FROM chapter WHERE id = ?", (key,))
    else:
        row = db.query_one(
            conn, "SELECT * FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
        )
    if not row:
        raise SystemExit(f"找不到章节：{key}")
    return row


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m tools.coverage_table <chapter_id 或章节标题关键词>")
        return 1

    conn = db.connect()
    chapter = _find_chapter(conn, argv[1])

    chunks = db.query(
        conn,
        "SELECT id, heading_path, paragraph_no, page_label, substr(content, 1, 46) AS head "
        "FROM source_chunk WHERE chapter_id = ? ORDER BY paragraph_no",
        (chapter["id"],),
    )
    links = db.query(
        conn,
        "SELECT kc.chunk_id, k.name, k.kind FROM kp_chunk kc "
        "JOIN knowledge_point k ON k.id = kc.kp_id WHERE k.chapter_id = ?",
        (chapter["id"],),
    )
    owners: dict[str, list[tuple[str, str]]] = {}
    for row in links:
        owners.setdefault(row["chunk_id"], []).append((row["name"], row["kind"]))

    print(f"\n章节：{chapter['title']}｜片段 {len(chunks)} 个｜知识点 {len({n for v in owners.values() for n, _ in v})} 个")
    print("=" * 72)

    current = None
    uncovered: list[int] = []
    for c in chunks:
        path = db.loads(c["heading_path"] or "[]", [])
        heading = path[-1] if path else "(无小节标题)"
        if heading != current:
            print(f"\n■ {heading}")
            current = heading

        got = owners.get(c["id"])
        no = f"[{c['paragraph_no']:>3}]"
        if got:
            label = "、".join(f"{n}{'' if k == 'core' else '（辅助）'}" for n, k in got)
            print(f"  {no} → {label}")
        else:
            uncovered.append(c["paragraph_no"])
            print(f"  {no} → 未被引用　{c['head']}…")

    print("\n" + "=" * 72)
    if uncovered:
        print(f"未覆盖片段 {len(uncovered)}/{len(chunks)}：{uncovered}")
        print("这些段落的原文没有被任何知识点吸收，值得人工看一眼是否漏了内容。")
    else:
        print(f"全部 {len(chunks)} 个片段都被至少一个知识点引用。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
