"""跨批次抽取：同名知识点要合并 facts，而不是崩掉。

    python -m tests.test_extract_batches

曾经在这里踩过坑：合并逻辑用了 dup["facts_json"]，但 SELECT 只取了 id/kind，
只有"相邻两批抽到同一个名字"时才会触发，前几次测试都没碰到。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="bs_"))
os.environ["APP_DB"] = str(TMP / "t.db")
os.environ["LLM_PROVIDER"] = "mock"

from app import db, ingest, pipeline  # noqa: E402
from app.llm import get_llm  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def main() -> None:
    db.init_db()
    conn = db.connect()

    # 造一章约 8000 字，会被切成 5 个片段 → 2 批（MAX_CHUNKS_PER_BATCH=3）
    line = "二叉树的高度是指从根节点到最深叶子节点的路径长度。二叉树是树的一种特殊形式。" + "此处是填充内容用来把片段撑长。" * 40
    body = "\n\n".join([line] * 25)
    src = TMP / "book.txt"
    src.write_text("第1章 树的度量\n\n" + body, encoding="utf-8")

    book_id = ingest.import_book(conn, src, "批处理测试书")
    chapter = db.query_one(conn, "SELECT id FROM chapter WHERE book_id = ? ORDER BY order_no LIMIT 1", (book_id,))
    chunks = db.query_one(
        conn, "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ?", (chapter["id"],)
    )["n"]
    print(f"① 造出 {chunks} 个片段")
    check(chunks >= 4, f"片段数 ≥ 4 才会分成多批（实际 {chunks}）")

    print("\n② 跨批次重复不会崩，且 facts 会合并")
    created = pipeline.extract_chapter(conn, book_id, chapter["id"], get_llm())
    kps = db.query(
        conn,
        "SELECT name, kind, facts_json FROM knowledge_point WHERE chapter_id = ? ORDER BY order_no",
        (chapter["id"],),
    )
    check(len(kps) >= 1, f"抽出了 {len(kps)} 个知识点")

    names = [k["name"] for k in kps]
    check(len(names) == len(set(names)), f"没有重名知识点：{names}")
    check(all(k["kind"] == "core" for k in kps), "mock 返回的都保留了核心类型")

    # 两批返回的是同样三条事实，合并后应该仍是 3 条（去重，不堆叠）
    fact_counts = [len(db.loads(k["facts_json"] or "[]", [])) for k in kps]
    check(all(c == 3 for c in fact_counts), f"facts 合并后去重，没有堆叠：{fact_counts}")

    print("\n③ 检查记录里能看到跨批次合并")
    logs = db.query(
        conn, "SELECT error FROM model_call WHERE stage = 'extract_check' AND error LIKE '%跨批次合并%'"
    )
    check(bool(logs), f"记录了 {len(logs)} 条跨批次合并日志")

    conn.close()
    print("\n全部通过。")


if __name__ == "__main__":
    main()
