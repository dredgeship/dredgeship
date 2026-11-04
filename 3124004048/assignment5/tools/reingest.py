"""重新解析一本书：重建章节与片段（会带上新的 heading_path），然后按章重抽。

    python -m tools.reingest 智能计算系统

注意：会删掉这本书的所有学习记录。原文件仍在 data/books/ 下，不会丢。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, ingest  # noqa: E402

DATA = ROOT / "data"


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m tools.reingest <书名关键词或 book_id>")
        return 1

    conn = db.connect()
    key = argv[1]
    if key.startswith("book_"):
        book = db.query_one(conn, "SELECT * FROM book WHERE id = ?", (key,))
    else:
        book = db.query_one(
            conn, "SELECT * FROM book WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
        )
    if not book:
        raise SystemExit(f"找不到这本书：{key}")

    src = DATA / book["rel_path"]
    if not src.exists():
        raise SystemExit(f"原文件不在了：{src}")

    print(f"书：{book['title']}｜{book['format']}｜{book['page_count']} 页")
    print(f"原文件：{src}")
    print("注意：会删除这本书的章节、片段、知识点与学习记录。\n")

    # reading_session 对 book 的引用不一定带级联，先显式清掉
    conn.execute("DELETE FROM reading_session WHERE book_id = ?", (book["id"],))
    conn.execute("DELETE FROM book WHERE id = ?", (book["id"],))
    conn.commit()

    new_id = ingest.import_book(conn, src, book["title"])
    chapters = db.query(
        conn, "SELECT id, title, (SELECT COUNT(*) FROM source_chunk s WHERE s.chapter_id = c.id) AS chunks "
        "FROM chapter c WHERE book_id = ? ORDER BY order_no",
        (new_id,),
    )
    print(f"\n重新解析完成：{len(chapters)} 节")
    with_heading = 0
    for ch in chapters:
        n = db.query_one(
            conn,
            "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ? AND heading_path IS NOT NULL "
            "AND heading_path != '[]'",
            (ch["id"],),
        )["n"]
        if n:
            with_heading += 1
        mark = "✓" if n else " "
        print(f"  {mark} {ch['title'][:24]:<24} 片段 {ch['chunks']:>3}（带小节路径 {n}）")

    print(f"\n{with_heading}/{len(chapters)} 节识别出了小节标题。")
    if not with_heading:
        print("!! 一个都没识别出来：这本教材可能没有编号小标题，或者编号格式不常见。")
        print("   告诉我原文里小标题长什么样，我调识别规则。")
    else:
        print("接着跑：python -m tools.reextract 第1章")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
