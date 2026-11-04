"""清掉某一章的旧知识点，用当前 prompt 重新抽一遍。

    python -m tools.reextract 第1章
    python -m tools.reextract ch_xxxx

改完 prompt 必须跑这个——`check_coverage` 只读数据，不会重新抽取。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, pipeline  # noqa: E402
from app.llm import get_llm  # noqa: E402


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
        print("用法：python -m tools.reextract <chapter_id 或章节标题关键词>")
        return 1

    conn = db.connect()
    chapter = _find_chapter(conn, argv[1])
    llm = get_llm()
    if llm.name == "mock":
        print("!! 当前是 mock 模式，抽出来的是假数据。请设置 LLM_PROVIDER=deepseek 后重跑。")
        return 1

    old = db.query_one(
        conn, "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ?", (chapter["id"],)
    )["n"]
    chunks = db.query_one(
        conn, "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ?", (chapter["id"],)
    )["n"]
    print(f"章节：{chapter['title']}｜片段 {chunks} 个｜现有知识点 {old} 个")

    # 旧会话的 cursor 指着即将被删的知识点；它是唯一没有 ON DELETE CASCADE 的引用
    conn.execute("UPDATE reading_session SET cursor_kp_id = NULL WHERE chapter_id = ?", (chapter["id"],))
    # 其余引用（key_point / kp_chunk / kp_hint / session_round_item / recall_attempt / probe）都是级联删
    conn.execute("DELETE FROM knowledge_point WHERE chapter_id = ?", (chapter["id"],))
    conn.commit()
    print(f"已清空 {old} 个旧知识点，开始重新抽取（分批调用模型，请稍候）…\n")

    created = pipeline.extract_chapter(conn, chapter["book_id"], chapter["id"], llm)
    print(f"抽取完成，共 {len(created)} 个知识点：\n")

    rows = db.query(
        conn,
        "SELECT name, kind, learning_objective, facts_json FROM knowledge_point "
        "WHERE chapter_id = ? ORDER BY order_no",
        (chapter["id"],),
    )
    core = 0
    for r in rows:
        mark = "●" if r["kind"] == "core" else "○"
        if r["kind"] == "core":
            core += 1
        facts = db.loads(r["facts_json"], [])
        print(f"{mark} [{r['kind']}] {r['name']}（{len(facts)} 条事实）")
        if r["learning_objective"]:
            print(f"    目标：{r['learning_objective']}")

    print(f"\n核心知识点 {core} 个，辅助材料 {len(rows) - core} 个。")
    print("接着跑：python -m tools.check_coverage " + argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
