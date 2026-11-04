"""学习进度口径的测试：状态判定 + 有效时长。

    python -m tests.test_progress

重点验证：
1. 四个状态按 explain_level + 有无 step 判定
2. 时长排除"离开页面"的长间隔
3. 重复学习不会让完成数翻倍（按 kp 覆盖，不累加）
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

from app import db, progress  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def main() -> None:
    db.init_db()
    conn = db.connect()

    db.insert(conn, "book", id="b1", title="t", format="txt", page_count=1, rel_path="x.txt")
    db.insert(
        conn, "chapter", id="c1", book_id="b1", title="第1章", level=1, order_no=1,
        page_start=0, page_end=0,
    )
    for i in range(4):
        db.insert(
            conn,
            "knowledge_point",
            id=f"k{i}",
            book_id="b1",
            chapter_id="c1",
            name=f"知识点{i}",
            brief="b",
            order_no=i,
            kind="core",
            explain_level="unread",
        )
    db.insert(
        conn, "reading_session", id="s1", book_id="b1", chapter_id="c1",
        state="READ", cursor_kp_id="k0", kp_total=4, kp_done=0,
    )
    conn.commit()

    print("① 没有任何学习记录 → 全部未开始")
    p = progress.chapter_progress(conn, "c1")
    check(p["counts"]["unread"] == 4 and p["counts"]["learning"] == 0, f"状态：{p['counts']}")
    check(p["minutes"] == 0, "时长 0")

    print("\n② 有 step 但没讲完 → 学习中")
    db.insert(
        conn, "session_step", id="st1", session_id="s1", seq=1,
        from_state="READ", to_state="READ", event="user_unsure", kp_id="k1",
        created_at="2026-10-31 10:00:00",
    )
    conn.commit()
    p = progress.chapter_progress(conn, "c1")
    check(p["counts"]["learning"] == 1, f"学习中 1 个：{p['counts']}")
    check(p["counts"]["unread"] == 3, "其余仍未开始")

    print("\n③ 学完两个 → 已讲清，状态以 explain_level 为准")
    db.update(conn, "knowledge_point", "k1", explain_level="clear")
    db.update(conn, "knowledge_point", "k2", explain_level="needs_review")
    conn.commit()
    p = progress.chapter_progress(conn, "c1")
    check(p["counts"]["clear"] == 1, f"已讲清 1 个：{p['counts']}")
    check(p["counts"]["needs_review"] == 1, "待复习 1 个")
    check(p["counts"]["learning"] == 0, "k1 讲清后不再算学习中")

    print("\n④ 重复学习不让完成数翻倍")
    for sid in ("st2", "st3"):
        db.insert(
            conn, "session_step", id=sid, session_id="s1", seq=2 if sid == "st2" else 3,
            from_state="RECALL", to_state="EVALUATE", event="submit_recall", kp_id="k1",
            created_at="2026-10-31 10:01:00",
        )
    conn.commit()
    p = progress.chapter_progress(conn, "c1")
    check(p["counts"]["clear"] == 1, f"仍然只算 1 个：{p['counts']}")

    print("\n⑤ 有效时长排除离开页面的长间隔")
    # 10:00 → 10:03 = 3 分钟；10:03 → 10:40 间隔 37 分钟，算离开，不计
    db.insert(
        conn, "session_step", id="st4", session_id="s1", seq=4,
        from_state="READ", to_state="READ", event="user_unsure", kp_id="k3",
        created_at="2026-10-31 10:03:00",
    )
    db.insert(
        conn, "session_step", id="st5", session_id="s1", seq=5,
        from_state="READ", to_state="READ", event="user_unsure", kp_id="k3",
        created_at="2026-10-31 10:40:00",
    )
    conn.commit()
    mins = progress.study_minutes(conn, "s1")
    check(mins == 3, f"只算 3 分钟（实际 {mins}），37 分钟的间隔被排除")

    print("\n⑥ 里程碑按真实状态判定")
    ms = {m["key"]: m["done"] for m in progress.milestones(conn, "c1")}
    check(ms["first_clear"] is True, "讲清第一个知识点：已达成")
    check(ms["first_topic"] is False, "整个小节讲清：未达成（还有 3 个没讲）")

    conn.close()
    print("\n全部通过。")


if __name__ == "__main__":
    main()
