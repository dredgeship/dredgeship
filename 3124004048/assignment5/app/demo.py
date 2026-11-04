"""离线跑通一轮：验证状态机、契约校验、断点续读。

用法：
    python -m app.demo

不需要联网、不需要 API Key（LLM_PROVIDER=mock）。
注意：mock 的判定规则是写死的，只用于验证流程，不代表产品能力。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

from .sample import DEMO_TEXT  # noqa: E402


def _hr(title: str) -> None:
    print("\n" + "=" * 62)
    print(f"  {title}")
    print("=" * 62)


def _show(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:1400])


def main() -> int:
    db_file = BASE_DIR / "data" / "demo.db"
    db_file.parent.mkdir(exist_ok=True)
    if db_file.exists():
        db_file.unlink()
    os.environ["APP_DB"] = str(db_file)
    os.environ["LLM_PROVIDER"] = "mock"

    from . import db, ingest, session
    from .llm import get_llm

    db.init_db()
    conn = db.connect()
    llm = get_llm()

    book_path = BASE_DIR / "data" / "demo_book.txt"
    book_path.write_text(DEMO_TEXT, encoding="utf-8")

    _hr("① 导入书籍")
    book_id = ingest.import_book(conn, book_path, "数据结构（示例教材）")
    book = db.query_one(conn, "SELECT * FROM book WHERE id = ?", (book_id,))
    print(f"book_id={book_id}  status={book['status']}  pages={book['page_count']}")

    chapters = db.query(conn, "SELECT * FROM chapter WHERE book_id = ? ORDER BY order_no", (book_id,))
    for ch in chapters:
        n = db.query_one(conn, "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ?", (ch["id"],))["n"]
        print(f"  [{ch['id']}] L{ch['level']} {ch['title']}  (p{ch['page_start']}-{ch['page_end']}, {n} 段)")
    if not chapters:
        print("未识别到章节")
        return 1

    chapter_id = chapters[0]["id"]

    _hr("② 开始会话 → 先给本轮计划（PLAN）")
    r = session.create_session(conn, book_id=book_id, chapter_id=chapter_id, llm=llm)
    session_id = r["session_id"]
    print(f"session={session_id}  state={r['state']}  章节={r['chapter_title']}")
    print(f"本轮 {r['kp_total']} 个知识点，约 {r['minutes']} 分钟")
    for it in r["items"]:
        mark = "→" if it["current"] else " "
        print(f"  {mark} {it['index']}. {it['name']}   (约{it['minutes']}分钟, {it['level']})")
    print(f"说明：{r['scope_note']}")

    _hr("③ 点「开始本轮」→ 进入第一个知识点")
    r = session.handle_event(conn, session_id, "plan_ready", {}, llm)
    print(f"state={r['state']}  进度={r['progress']['index']}/{r['progress']['total']}")
    print(f"一屏简释：{r['kp']['brief']}")
    for s in r["kp"]["source"]:
        print(f"  原文 p{s['page_label']}：{s['excerpt'][:50]}...")

    _hr("④ 点「我不确定」→ 直接给一个生活类比（不是让用户自己想）")
    r = session.handle_event(conn, session_id, "user_unsure", {}, llm)
    sc = r.get("scaffold", {})
    print(f"state={r['state']}  类型={sc.get('kind')}  命中缓存={sc.get('cached')}")
    print(f"内容：{sc.get('content')}")
    print(f"对应：{sc.get('relation')}")

    _hr("⑤ 再点「我不确定」→ 拆解一个具体前置概念")
    r = session.handle_event(conn, session_id, "user_unsure", {}, llm)
    sc = r.get("scaffold", {})
    print(f"类型={sc.get('kind')}  概念={sc.get('title')}")
    print(f"讲解：{sc.get('content')}")
    print(f"为什么相关：{sc.get('relation')}")

    _hr("⑥ 点「再试一次」→ RECALL")
    r = session.handle_event(conn, session_id, "user_understood", {}, llm)
    print(f"state={r['state']}  提示：{r['prompt']}")

    _hr("⑦ 提交复述（故意没提「平衡」）→ EVALUATE → 判定漏掉要点 → PROBE")
    r = session.handle_event(
        conn,
        session_id,
        "submit_recall",
        {"user_text": "树的高度就是从上往下走多少层，节点越多查找要多走几步"},
        llm,
    )
    _show(r)
    print(f"\n>>> 判定是否 clear？没有。state={r['state']}，缺 {r['missed_refs']}，先追问。")

    _hr("⑧ 回答追问 → judge → 表达出缺口 → 进入下一个知识点")
    r = session.handle_event(
        conn,
        session_id,
        "probe_answer",
        {"user_text": "如果退化成链表，高度就是 n，查找要一个一个找，变成 O(n) 了"},
        llm,
    )
    _show(r)

    _hr("⑨ 第二个知识点：中途暂停 → 恢复（断点续读）")
    session.handle_event(conn, session_id, "user_understood", {}, llm)
    session.handle_event(conn, session_id, "pause", {}, llm)
    back = session.current_payload(conn, session_id)
    print(f"暂停后重进：state={back['state']}，可恢复")
    resumed = session.handle_event(conn, session_id, "resume", {}, llm)
    print(f"恢复后：state={resumed['state']}，当前知识点 {resumed['kp']['name']}")

    _hr("⑩ 提交复述（这次提到「平衡」）→ 全部覆盖 → 本章结束 → SUMMARY")
    r = session.handle_event(
        conn,
        session_id,
        "submit_recall",
        {"user_text": "平衡就是任意节点左右子树高度差不超过1，这样树高维持在对数级别，查找就是 O(log n)"},
        llm,
    )
    _show(r)

    _hr("⑪ 本轮小结")
    print(json.dumps({k: v for k, v in r.items() if k != "kp_status"}, ensure_ascii=False, indent=2))
    for item in r.get("kp_status", []):
        print(f"  - {item['name']}: {item['level']}")

    _hr("⑫ 成本与失败率：来自 model_call 实测，不是估算")
    stats = db.query(
        conn,
        "SELECT stage, COUNT(*) AS calls, SUM(ok=0) AS failed, "
        "SUM(input_tokens) AS tin, SUM(output_tokens) AS tout, SUM(retries) AS retries "
        "FROM model_call GROUP BY stage",
    )
    for s in stats:
        print(
            f"  {s['stage']:<18} calls={s['calls']:<3} failed={s['failed']:<2} "
            f"retries={s['retries']:<2} tokens={s['tin']}/{s['tout']}"
        )
    total = db.query_one(conn, "SELECT COUNT(*) AS n FROM model_call")["n"]
    print(f"  合计 {total} 次调用")

    _hr("⑬ 状态机轨迹（session_step）")
    steps = db.query(
        conn,
        "SELECT seq, from_state, to_state, event FROM session_step WHERE session_id = ? ORDER BY seq",
        (session_id,),
    )
    for s in steps:
        print(f"  {s['seq']:>2}. {s['from_state']:<9} --[{s['event']}]--> {s['to_state']}")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
