"""诊断：列出书与章节结构、片段数，必要时试着对某章建会话。

    python -m tools.diag_book              # 只列结构
    python -m tools.diag_book <chapter_id> # 额外试建一个会话（mock 模型）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402


def main(argv: list[str]) -> int:
    conn = db.connect()
    books = db.query(conn, "SELECT id, title, format, status, page_count FROM book ORDER BY created_at DESC LIMIT 5")
    for b in books:
        print("=" * 72)
        print(f"[{b['id']}] {b['title']} · {b['format']} · {b['status']} · {b['page_count']} 页")
        chapters = db.query(
            conn,
            "SELECT c.id, c.title, c.level, c.parent_id, c.order_no, "
            "(SELECT COUNT(*) FROM source_chunk s WHERE s.chapter_id = c.id) AS chunks "
            "FROM chapter c WHERE c.book_id = ? ORDER BY c.order_no",
            (b["id"],),
        )
        for ch in chapters:
            n_kp = db.query_one(
                conn, "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ?", (ch["id"],)
            )["n"]
            n_unread = db.query_one(
                conn,
                "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ? AND explain_level = 'unread'",
                (ch["id"],),
            )["n"]
            flag = "  [有子节]" if any(x["parent_id"] == ch["id"] for x in chapters) else ""
            print(
                f"  {'  ' * (ch['level'] - 1)}L{ch['level']} {ch['title'][:34]:<34} "
                f"片段 {ch['chunks']:>3}  知识点 {n_kp:>2} 未读 {n_unread:>2}{flag}"
            )

    if len(argv) > 1:
        key = argv[1]
        os.environ.setdefault("LLM_PROVIDER", "mock")
        from app import session as sess
        from app.llm import get_llm

        if key.startswith("ch_"):
            chapter = db.query_one(conn, "SELECT * FROM chapter WHERE id = ?", (key,))
            chapter_id = key
        else:
            chapter = db.query_one(
                conn, "SELECT * FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
            )
            chapter_id = chapter["id"] if chapter else ""
        if not chapter:
            print(f"\n找不到章节 {chapter_id}")
            return 1
        print(f"\n>>> 试建会话：{chapter['title']}")
        try:
            r = sess.create_session(
                conn, book_id=chapter["book_id"], chapter_id=chapter_id, llm=get_llm()
            )
            print(f"    OK  state={r['state']}  本轮 {r.get('round_size')} 个")
        except Exception as exc:  # noqa: BLE001
            import traceback

            print(f"    FAIL {type(exc).__name__}: {exc}")
            traceback.print_exc()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
