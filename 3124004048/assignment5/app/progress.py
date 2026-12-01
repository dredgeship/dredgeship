"""学习进度统计（只读，不改任何状态、不写任何表）。

状态口径 —— 唯一真值来自 knowledge_point.explain_level：
    clear         → 已讲清
    needs_review  → 待复习（FALLBACK，或被用户推翻）
    unread + 有过 step → 学习中（进去过但没讲完）
    unread + 无 step   → 未开始

防重复计数：一律按 distinct kp_id，状态覆盖式，不做累加。
同一知识点学第二遍，完成数不会变成 2。

时长：按相邻 step 的间隔累加，单段超过 GAP_CAP 分钟视为离开页面，不计入。
这样挂着页面去吃饭不会把时长刷上天。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import db

GAP_CAP_MINUTES = 5          # 相邻两次操作间隔超过这个数，算离开
REVIEW_DAYS = 7              # clear 超过这么多天没验证，进入「建议回顾」

STATUSES = ("clear", "needs_review", "learning", "unread")
LABELS = {"clear": "已讲清", "needs_review": "待复习", "learning": "学习中", "unread": "未开始"}


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(ts[:26], fmt)
        except (TypeError, ValueError):
            continue
    return None


def _touched_kp_ids(conn) -> set[str]:
    """有过任何学习动作的知识点（用于区分"学习中"和"未开始"）。"""
    return {
        r["kp_id"]
        for r in db.query(
            conn, "SELECT DISTINCT kp_id FROM session_step WHERE kp_id IS NOT NULL AND kp_id != ''"
        )
    }


def status_of(level: str, touched: set[str], kp_id: str) -> str:
    if level == "clear":
        return "clear"
    if level == "needs_review":
        return "needs_review"
    return "learning" if kp_id in touched else "unread"


def study_minutes(conn, session_id: str) -> int:
    """有效学习时长（分钟）：相邻 step 间隔超过 GAP_CAP 的部分不算。"""
    rows = db.query(
        conn, "SELECT created_at FROM session_step WHERE session_id = ? ORDER BY seq", (session_id,)
    )
    stamps = [t for t in (_parse(r["created_at"]) for r in rows) if t]
    total = 0.0
    for a, b in zip(stamps, stamps[1:]):
        gap = (b - a).total_seconds() / 60
        if 0 < gap <= GAP_CAP_MINUTES:
            total += gap
    return int(round(total))


def _chapter_kps(conn, chapter_id: str) -> list[dict[str, Any]]:
    rows = db.query(
        conn,
        "SELECT k.id, k.name, k.explain_level, k.clear_source, "
        "(SELECT c.heading_path FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
        " WHERE kc.kp_id = k.id LIMIT 1) AS hp "
        "FROM knowledge_point k WHERE k.chapter_id = ? AND k.kind = 'core' ORDER BY k.order_no",
        (chapter_id,),
    )
    touched = _touched_kp_ids(conn)
    for r in rows:
        path = db.loads(r["hp"] or "[]", [])
        r["topic"] = path[1] if len(path) >= 2 else (path[0] if path else None)
        r["status"] = status_of(r["explain_level"], touched, r["id"])
    return rows


def _bucket(items: list[dict[str, Any]]) -> dict[str, int]:
    out = {s: 0 for s in STATUSES}
    for it in items:
        out[it["status"]] += 1
    return out


def chapter_progress(conn, chapter_id: str) -> dict[str, Any]:
    """整章 + 按主题的进度。"""
    kps = _chapter_kps(conn, chapter_id)
    total = len(kps)

    groups: dict[str, list[dict[str, Any]]] = {}
    for kp in kps:
        groups.setdefault(kp["topic"] or "未归类内容", []).append(kp)

    group_rows = []
    for topic, items in groups.items():
        counts = _bucket(items)
        group_rows.append(
            {
                "topic": topic,
                "total": len(items),
                "counts": counts,
                # 只统计"已讲清"占该主题的比例，不叫掌握率
                "done": counts["clear"],
            }
        )

    overall = _bucket(kps)
    # 已讲清里有多少是"练习确认"的——它没经过复述验证，单独标出来
    practice_n = sum(1 for k in kps if k["status"] == "clear" and k.get("clear_source") == "practice")
    session = db.query_one(
        conn,
        "SELECT id FROM reading_session WHERE chapter_id = ? ORDER BY updated_at DESC LIMIT 1",
        (chapter_id,),
    )
    minutes = study_minutes(conn, session["id"]) if session else 0

    return {
        "total": total,
        "counts": overall,
        "done": overall["clear"],
        "practice_confirmed": practice_n,
        "minutes": minutes,
        "groups": group_rows,
    }


def round_summary(conn, session: dict[str, Any]) -> dict[str, Any]:
    """本轮完成情况：只算本轮排进去的点，不混入整章。"""
    items = db.query(
        conn,
        "SELECT i.kp_id, k.name, k.explain_level FROM session_round_item i "
        "JOIN knowledge_point k ON k.id = i.kp_id "
        "WHERE i.session_id = ? ORDER BY i.order_in_round",
        (session["id"],),
    )
    touched = _touched_kp_ids(conn)

    clear, review, untouched = [], [], []
    for it in items:
        st = status_of(it["explain_level"], touched, it["kp_id"])
        if st == "clear":
            clear.append(it["name"])
        elif st == "needs_review":
            review.append(it["name"])
        elif st == "unread":
            untouched.append(it["name"])

    # 下次从哪继续：本章第一个还没讲清的点
    nxt = db.query_one(
        conn,
        "SELECT name FROM knowledge_point WHERE chapter_id = ? AND kind = 'core' "
        "AND explain_level = 'unread' ORDER BY order_no LIMIT 1",
        (session["chapter_id"],),
    )
    return {
        "minutes": study_minutes(conn, session["id"]),
        "round_total": len(items),
        "clear": clear,
        "review": review,
        "untouched": untouched,
        "next_name": nxt["name"] if nxt else None,
    }


def milestones(conn, chapter_id: str) -> list[dict[str, Any]]:
    """轻量里程碑：只根据已有状态判断是否达成，不存表、不做排行。"""
    kps = _chapter_kps(conn, chapter_id)
    clear = [k for k in kps if k["status"] == "clear"]
    out = [
        {"key": "first_clear", "label": "讲清第一个知识点", "done": len(clear) >= 1},
        {"key": "first_round", "label": "完整学完一轮", "done": _round_done(conn, chapter_id)},
        {"key": "first_topic", "label": "讲清一整个小节", "done": _topic_done(kps)},
        {"key": "review_cleared", "label": "把待复习的都补回来了", "done": _review_cleared(conn, chapter_id, kps)},
    ]
    return out


def _round_done(conn, chapter_id: str) -> bool:
    rows = db.query(
        conn,
        "SELECT i.kp_id, k.explain_level FROM session_round_item i "
        "JOIN reading_session s ON s.id = i.session_id "
        "JOIN knowledge_point k ON k.id = i.kp_id WHERE s.chapter_id = ?",
        (chapter_id,),
    )
    if not rows:
        return False
    by_round: dict[str, list[str]] = {}
    for r in rows:
        by_round.setdefault(r["kp_id"], []).append(r["explain_level"])
    return any(all(lv == "clear" for lv in levels) for levels in by_round.values())


def _topic_done(kps: list[dict[str, Any]]) -> bool:
    groups: dict[str, list[str]] = {}
    for k in kps:
        if k["topic"]:
            groups.setdefault(k["topic"], []).append(k["status"])
    return any(all(s == "clear" for s in v) and len(v) >= 2 for v in groups.values())


def _review_cleared(conn, chapter_id: str, kps: list[dict[str, Any]]) -> bool:
    had_review = db.query_one(
        conn,
        "SELECT COUNT(*) AS n FROM session_step st JOIN knowledge_point k ON k.id = st.kp_id "
        "WHERE k.chapter_id = ? AND st.event = 'give_up'",
        (chapter_id,),
    )
    if not had_review or not int(had_review["n"] or 0):
        return False
    return all(k["status"] != "needs_review" for k in kps)


def review_queue(conn, chapter_id: str) -> dict[str, Any]:
    """待复习队列：启发式排序，不是遗忘预测模型。

    三档：
      today   今日建议复习：needs_review，还没再次验证
      revisit 建议回顾：clear 但超过 REVIEW_DAYS 天没再验证
      ok      最近验证过，不用管

    每条都能说出「为什么排在这」——排序规则可解释。
    """
    kps = _chapter_kps(conn, chapter_id)
    today, revisit, ok = [], [], []
    for k in kps:
        if k["status"] == "unread":
            continue
        last = _last_verified(conn, k["id"])
        missed_n = _missed_count(conn, k["id"])
        days = _days_since(last)
        if k["status"] == "needs_review":
            reason = "复述有遗漏，还没再次验证"
            if missed_n > 1:
                reason += f"（累计 {missed_n} 次）"
            today.append({"kp_id": k["id"], "name": k["name"], "reason": reason, "missed": missed_n})
        elif days is not None and days > REVIEW_DAYS:
            revisit.append({"kp_id": k["id"], "name": k["name"], "reason": f"已 {days} 天没再验证"})
        else:
            ok.append({"kp_id": k["id"], "name": k["name"]})
    today.sort(key=lambda x: (-x["missed"], x["name"]))
    return {"today": today, "revisit": revisit, "ok": ok}


def _last_verified(conn, kp_id: str) -> str | None:
    """最近一次验证时间（复述判定或变式题作答）。"""
    r = db.query_one(
        conn, "SELECT created_at FROM recall_attempt WHERE kp_id = ? ORDER BY created_at DESC LIMIT 1", (kp_id,)
    )
    if r:
        return r["created_at"]
    v = db.query_one(
        conn,
        "SELECT a.created_at FROM variant_attempt a JOIN variant_question q ON q.id = a.question_id "
        "WHERE q.kp_id = ? ORDER BY a.created_at DESC LIMIT 1",
        (kp_id,),
    )
    return v["created_at"] if v else None


def _missed_count(conn, kp_id: str) -> int:
    n = db.query_one(
        conn,
        "SELECT COUNT(*) AS n FROM recall_attempt WHERE kp_id = ? "
        "AND missed_refs_json IS NOT NULL AND missed_refs_json != '[]'",
        (kp_id,),
    )
    return int(n["n"] if n else 0)


def _days_since(ts: str | None) -> int | None:
    t = _parse(ts)
    if not t:
        return None
    return (datetime.now() - t).days


def kp_profile(conn, kp_id: str) -> dict[str, Any] | None:
    """单个知识点的双维档案：理解能力（复述/追问）+ 应用能力（变式题）。

    两个维度分开积累证据——「能讲但不会用」和「不会讲但会做题」是不同的状态。
    """
    kp = db.query_one(
        conn, "SELECT id, name, explain_level, clear_source FROM knowledge_point WHERE id = ?", (kp_id,)
    )
    if not kp:
        return None

    recall = db.query_one(
        conn,
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN missed_refs_json IS NOT NULL AND missed_refs_json != '[]' THEN 1 ELSE 0 END) AS missed, "
        "MAX(created_at) AS last FROM recall_attempt WHERE kp_id = ?",
        (kp_id,),
    )
    probe_n = db.query_one(conn, "SELECT COUNT(*) AS n FROM probe WHERE kp_id = ?", (kp_id,))
    variant = db.query_one(
        conn,
        "SELECT COUNT(a.id) AS n, SUM(CASE WHEN a.verdict='correct' THEN 1 ELSE 0 END) AS correct, "
        "MAX(a.created_at) AS last FROM variant_attempt a "
        "JOIN variant_question q ON q.id = a.question_id WHERE q.kp_id = ?",
        (kp_id,),
    )

    def _understand_status() -> str:
        if kp["explain_level"] == "clear" and kp["clear_source"] == "recall":
            return "verified"
        if kp["explain_level"] == "needs_review":
            return "needs_review"
        if int(recall["n"] or 0) > 0:
            return "partial"
        return "not_verified"

    def _apply_status() -> str:
        total = int(variant["n"] or 0)
        correct = int(variant["correct"] or 0)
        if total == 0:
            return "not_verified"
        if correct == total:
            return "verified"
        return "partial"

    return {
        "kp_id": kp_id,
        "name": kp["name"],
        "explain_level": kp["explain_level"],
        "clear_source": kp["clear_source"],
        "understanding": {
            "status": _understand_status(),
            "recall_count": int(recall["n"] or 0),
            "missed_count": int(recall["missed"] or 0),
            "probe_count": int(probe_n["n"] or 0),
            "last_recall": recall["last"],
        },
        "application": {
            "status": _apply_status(),
            "attempt_count": int(variant["n"] or 0),
            "correct_count": int(variant["correct"] or 0),
            "last_attempt": variant["last"],
        },
    }
