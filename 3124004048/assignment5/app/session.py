"""会话编排：状态转移 + 业务决策。

职责边界：
- statemachine 只判断"能不能转"；
- 本模块决定"该不该转、转完给人看什么"；
- pipeline 负责模型调用与校验。
"""
from __future__ import annotations

from typing import Any

from . import db, pipeline, planning
from . import progress as learning
from .contracts import clean_objective
from .contracts import MIN_RECALL_CHARS, normalize_text
from .statemachine import E_CHAPTER_DONE, E_CONFIRM, State, TransitionError, resolve

MAX_PROBE_DEPTH = 3
# 轮次划分逻辑见 app/planning.py：按预计耗时切分，知识点数量只作为安全上限，
# 不做"必须凑满 N 个"的目标。轮次边界存在 session_round_item，由 planner 写入。

# 每个事件只在这些状态下合法：后端先校验状态，再校验转移
EVENT_STATES: dict[str, set[State]] = {
    "plan_ready": {State.PLAN},
    "replan": {State.PLAN},
    "user_understood": {State.READ, State.FALLBACK},
    "user_unsure": {State.READ},
    "view_source": {State.READ, State.FALLBACK},
    "submit_recall": {State.RECALL},
    "user_correction": {State.PROBE},
    "probe_answer": {State.PROBE},
    "fallback_done": {State.FALLBACK},
    "mark_review": {State.SUMMARY},
    "next_round": {State.SUMMARY, State.COMPLETED},
    "review_round": {State.PLAN, State.SUMMARY, State.COMPLETED},
}


# ---------------------------------------------------------------- 读取

def _load(conn, session_id: str) -> dict[str, Any]:
    session = db.query_one(conn, "SELECT * FROM reading_session WHERE id = ?", (session_id,))
    if not session:
        raise ValueError("会话不存在")
    return session


def _kp(conn, kp_id: str) -> dict[str, Any]:
    kp = db.query_one(conn, "SELECT * FROM knowledge_point WHERE id = ?", (kp_id,))
    if not kp:
        raise ValueError("知识点不存在")
    return kp


def kp_view(conn, kp_id: str) -> dict[str, Any]:
    """一屏所需的最小信息：名称、简释、原文（带页码）。

    原文用抽取时摘下的那一句，而不是整块片段——否则"溯源"会变成贴一大段无关内容。
    """
    kp = _kp(conn, kp_id)
    quotes = pipeline.src_quotes(conn, kp_id, limit=3)
    return {
        "kp_id": kp["id"],
        "name": kp["name"],
        "brief": kp["brief"],
        "objective": clean_objective(kp.get("learning_objective")),
        "check_question": kp["check_question"],
        "level": kp["explain_level"],
        "source": [
            {
                "page_index": q["page_index"],
                "page_label": q["page_label"] or (q["page_index"] + 1),
                "excerpt": q["text"],
                "quoted": q["quoted"],
            }
            for q in quotes
        ],
    }


# ---------------------------------------------------------------- 状态转移

def _next_seq(conn, session_id: str) -> int:
    row = db.query_one(conn, "SELECT COALESCE(MAX(seq), 0) AS m FROM session_step WHERE session_id = ?", (session_id,))
    return int(row["m"]) + 1


def _transition(
    conn,
    session: dict[str, Any],
    event: str,
    *,
    kp_id: str | None = None,
    payload: Any = None,
    user_input: str | None = None,
) -> State:
    """执行一次合法转移，并记录 step。非法转移抛 TransitionError。"""
    current = State(session["state"])
    target = resolve(current, event)

    if event == "pause":
        db.update(conn, "reading_session", session["id"], prev_state=current.value)
    if event == "resume":
        prev = session.get("prev_state")
        if prev:
            target = State(prev)

    db.insert(
        conn,
        "session_step",
        id=db.new_id("step"),
        session_id=session["id"],
        seq=_next_seq(conn, session["id"]),
        from_state=current.value,
        to_state=target.value,
        event=event,
        kp_id=kp_id or session.get("cursor_kp_id"),
        payload_json=db.dumps(payload) if payload is not None else None,
        user_input=user_input,
    )
    fields: dict[str, Any] = {"state": target.value, "updated_at": _now()}
    if kp_id is not None:
        fields["cursor_kp_id"] = kp_id
    db.update(conn, "reading_session", session["id"], **fields)
    session["state"] = target.value
    if kp_id is not None:
        session["cursor_kp_id"] = kp_id
    return target


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 静态视图

def _fallback_view(conn, kp: dict[str, Any]) -> dict[str, Any]:
    """FALLBACK 不调模型：讲解用简释，依据用教材原文。

    这里必须给出明确的出口——不能让用户停在一个只能重复点「我不确定」的页面。
    """
    view = kp_view(conn, kp["id"])
    return {
        "state": "FALLBACK",
        "kp": view,
        "explain": kp["brief"],
        "cite": view["source"],
        "note": "这一轮先记作「待复习」，不是你学不会，是这条还没讲透。原文位置已保留，随时可以回来。",
        "actions": [
            {"event": "user_understood", "label": "看懂了，让我讲一遍"},
            {"event": "fallback_done", "label": "继续下一个"},
            {"event": "view_source", "label": "回看原文"},
            {"event": "pause", "label": "稍后复习"},
        ],
    }


def _summary_payload(conn, session: dict[str, Any]) -> dict[str, Any]:
    last = db.query_one(
        conn,
        "SELECT payload_json FROM session_step WHERE session_id = ? AND to_state = 'SUMMARY' "
        "ORDER BY seq DESC LIMIT 1",
        (session["id"],),
    )
    data = db.loads(last["payload_json"], {}) if last else {}
    kps = db.query(
        conn,
        "SELECT id, name, explain_level FROM knowledge_point WHERE chapter_id = ? AND kind = 'core' "
        "ORDER BY order_no",
        (session["chapter_id"],),
    )
    remaining = sum(1 for k in kps if k["explain_level"] == "unread")
    review_total = sum(1 for k in kps if k["explain_level"] == "needs_review")

    # 本轮反馈以**真实状态**为准，不用模型总结出的 learned/unclear——
    # 那些是文字描述，可能和 explain_level 对不上。
    info = learning.round_summary(conn, session)
    reached = [m["label"] for m in learning.milestones(conn, session["chapter_id"]) if m["done"]]

    def _last_missed(kp_id: str) -> list[str]:
        # 最近一次判定漏了哪些要点——「待复习」点据此定向出变式题
        row = db.query_one(
            conn,
            "SELECT missed_refs_json FROM recall_attempt "
            "WHERE kp_id = ? AND missed_refs_json IS NOT NULL AND missed_refs_json != '[]' "
            "ORDER BY created_at DESC LIMIT 1",
            (kp_id,),
        )
        return db.loads(row["missed_refs_json"], []) if row else []

    kp_status = []
    for k in kps:
        item = {"kp_id": k["id"], "name": k["name"], "level": k["explain_level"]}
        if k["explain_level"] == "needs_review":
            item["missed_refs"] = _last_missed(k["id"])
        kp_status.append(item)

    return {
        "state": "SUMMARY",
        "chapter_id": session["chapter_id"],
        "learned": data.get("learned", []),
        "unclear": data.get("unclear", []),
        "next_kp_id": data.get("next_kp_id"),
        "kp_status": kp_status,
        "this_round": int(session["kp_done"]),
        "remaining": remaining,
        "review_available": review_total,
        "next_hint": (f"本章还有 {remaining} 个知识点没读，下一轮接着来。" if remaining else None),
        "note": "level 是本轮交互的记录：clear=本轮讲清了，needs_review=本轮还没讲透。",
        # ---- 本轮真实反馈
        "minutes": info["minutes"],
        "round_total": info["round_total"],
        "clear_names": info["clear"],
        "review_names": info["review"],
        "untouched_names": info["untouched"],
        "next_name": info["next_name"],
        "milestones": reached,
    }


def plan_payload(conn, session: dict[str, Any]) -> dict[str, Any]:
    """本轮计划：让人在开始前就知道"这一轮读什么、大概多久、后面还有多少"。

    时长一律写"约"：它是估算，不是承诺。自定义模式下用户可能选整章一轮，
    这时必须如实告诉他这轮要 60 分钟，而不是为了迎合 20 分钟的目标藏着不说。
    """
    params = planning.load_plan_params(conn, session["id"])
    chapter = db.query_one(conn, "SELECT title FROM chapter WHERE id = ?", (session["chapter_id"],))
    cursor = session.get("cursor_kp_id")

    rows = db.query(
        conn,
        "SELECT r.kp_id, r.order_in_round, r.planned_minutes, r.read_chars, "
        "k.name, k.brief, k.order_no, k.explain_level "
        "FROM session_round_item r JOIN knowledge_point k ON k.id = r.kp_id "
        "WHERE r.session_id = ? AND r.round_no = ? ORDER BY r.order_in_round",
        (session["id"], params["round_no"]),
    )
    stat = db.query_one(
        conn,
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN explain_level = 'unread' THEN 1 ELSE 0 END) AS unread, "
        "SUM(CASE WHEN explain_level = 'needs_review' THEN 1 ELSE 0 END) AS review "
        "FROM knowledge_point WHERE chapter_id = ? AND kind = 'core'",
        (session["chapter_id"],),
    )
    total_kp = int(stat["total"] or 0)
    unread_total = int(stat["unread"] or 0)
    review_total = int(stat["review"] or 0)

    if not rows:
        finished = total_kp > 0 and unread_total == 0
        return {
            "state": "PLAN",
            "chapter_title": chapter["title"] if chapter else "",
            "kp_total": total_kp,
            "round_size": 0,
            "minutes": 0,
            "items": [],
            "params": params,
            "finished": finished,
            "review_available": review_total,
            "scope_note": "这一章已经全部读完了，可以在上面选其他章节。" if finished else "这一章还没有可规划的知识点。",
            "actions": [],
        }

    items = [
        {
            "index": int(r["order_in_round"]),
            "kp_id": r["kp_id"],
            "name": r["name"],
            "brief": r["brief"],
            "minutes": round(float(r["planned_minutes"]), 1),
            "level": r["explain_level"],
            "current": r["kp_id"] == cursor,
            "in_round": True,
        }
        for r in rows
    ]
    round_min = round(sum(x["minutes"] for x in items), 1)
    remaining = max(0, unread_total - len(items))

    note = (
        f"这一轮读 {len(items)} 个点，约 {round_min} 分钟。"
        "读完一个就用你自己的话讲一遍，讲不清就当场补，不用急着往下翻。"
    )
    if remaining:
        note += f"本章还有 {remaining} 个，下一轮接着来。"

    warn = None
    heavy = [x for x in items if x["minutes"] >= planning.SINGLE_KP_WARN]
    if heavy and params["mode"] != "whole":
        warn = f"「{heavy[0]['name']}」这一个就约 {heavy[0]['minutes']} 分钟，如果觉得太长，可以把目标时长调小。"

    return {
        "state": "PLAN",
        "chapter_title": chapter["title"] if chapter else "",
        "kp_total": total_kp,
        "round_no": params["round_no"],
        "round_size": len(items),
        "minutes": round_min,
        "items": items,
        "params": params,
        "remaining": remaining,
        "review_available": review_total,
        "scope_note": note,
        "warn": warn,
        "actions": [{"event": "plan_ready", "label": "开始本轮"}],
    }


def current_payload(conn, session_id: str) -> dict[str, Any]:
    """刷新/重进时恢复现场。"""
    session = _load(conn, session_id)
    state = session["state"]
    if state == "PLAN":
        return plan_payload(conn, session)
    if state in {"READ", "RECALL"} and session.get("cursor_kp_id"):
        kp = _kp(conn, session["cursor_kp_id"])
        payload: dict[str, Any] = {
            "state": state,
            "kp": kp_view(conn, kp["id"]),
            "progress": {"index": int(session["kp_done"]) + 1, "total": int(session["kp_total"])},
        }
        if state == "RECALL":
            payload["prompt"] = "用你自己的话讲一遍，讲给一个没学过的人听。"
        return payload
    if state == "PROBE":
        row = db.query_one(
            conn,
            "SELECT * FROM probe WHERE kp_id = ? ORDER BY created_at DESC LIMIT 1",
            (session.get("cursor_kp_id"),),
        )
        # 从最近的 recall_attempt 恢复判定详情（申诉会更新它，回来时能看到最新结果）
        kp_id = session.get("cursor_kp_id")
        att = db.query_one(
            conn,
            "SELECT id, covered_refs_json, missed_refs_json FROM recall_attempt "
            "WHERE session_id = ? AND kp_id = ? ORDER BY created_at DESC LIMIT 1",
            (session_id, kp_id),
        )
        covered = db.loads(att["covered_refs_json"], []) if att else []
        missed = db.loads(att["missed_refs_json"], []) if att else []
        ref_detail: dict[str, str] = {}
        all_refs = covered + missed
        if all_refs and kp_id:
            rows = db.query(
                conn,
                "SELECT ref, content FROM key_point WHERE kp_id = ? AND ref IN ("
                + ",".join("?" for _ in all_refs)
                + ")",
                (kp_id, *all_refs),
            )
            ref_detail = {r["ref"]: r["content"] for r in rows}
        return {
            "state": "PROBE",
            "question": row["question"] if row else None,
            "target_ref": (db.loads(row["targeted_refs_json"], []) or [None])[0] if row else None,
            "kp": kp_view(conn, kp_id) if kp_id else None,
            "can_correct": True,
            "attempt_id": att["id"] if att else None,
            "covered_refs": covered,
            "missed_refs": missed,
            "covered_detail": [{"ref": r, "text": ref_detail.get(r, "")} for r in covered],
            "missed_detail": [{"ref": r, "text": ref_detail.get(r, "")} for r in missed],
        }
    if state == "FALLBACK" and session.get("cursor_kp_id"):
        return _fallback_view(conn, _kp(conn, session["cursor_kp_id"]))
    if state == "SUMMARY":
        return _summary_payload(conn, session)
    return {"state": state, "cursor_kp_id": session.get("cursor_kp_id")}


# ---------------------------------------------------------------- 会话生命周期

def build_round(
    conn,
    session_id: str,
    chapter_id: str,
    cursor_kp_id: str | None,
    *,
    mode: str,
    target_minutes: int,
    max_kp: int,
    round_no: int | None = None,
    only: str = "unread",
    from_order: int | None = None,
) -> dict[str, Any]:
    """按当前参数重新切分，并把 cursor 所在的那一轮写进 session_round_item。

    only="unread"：正常学习，只排没读过的；
    only="review"：复习轮，只排标记为「待复习」的。
    """
    est = planning.estimate_chapter(conn, chapter_id)
    if not est:
        return {"round_no": 1, "round": [], "rounds": [], "finished": True}

    if only == "review":
        pending = [e for e in est if e.get("level") == "needs_review"]
    else:
        # 只对"还没读过"的知识点分组。否则第二轮会把上一轮已经讲过的点又排进来，
        # 用户会看到自己刚学完的内容重复出现。
        pending = [e for e in est if e.get("level", "unread") == "unread"]

    if from_order is not None:
        # 「从这一节开始学」：把起点之前的点排除，第一轮就从这里开始
        pending = [e for e in pending if int(e["order_no"]) >= from_order]

    if not pending:
        return {"round_no": 0, "round": [], "rounds": [], "estimates": est, "finished": True}

    rounds = planning.split_rounds(pending, target_minutes=target_minutes, max_kp=max_kp, mode=mode)
    idx = 0
    if cursor_kp_id:
        idx = next((i for i, rnd in enumerate(rounds) if any(x["kp_id"] == cursor_kp_id for x in rnd)), 0)
    rnd = rounds[idx]
    no = int(round_no) if round_no else idx + 1
    planning.apply_round(conn, session_id, rnd, round_no=no)
    planning.save_plan_params(
        conn, session_id, mode=mode, target_minutes=int(target_minutes), max_kp=int(max_kp), round_no=no
    )
    return {"round_no": no, "round": rnd, "rounds": rounds, "estimates": est}


def create_session(
    conn,
    *,
    book_id: str,
    chapter_id: str,
    llm,
    force_reextract: bool = False,
    mode: str = "smart",
    target_minutes: int = 20,
    max_kp: int = 4,
    start_kp_id: str | None = None,
) -> dict[str, Any]:
    if force_reextract:
        db.query(conn, "DELETE FROM knowledge_point WHERE chapter_id = ?", (chapter_id,))
        conn.commit()

    pipeline.extract_chapter(conn, book_id, chapter_id, llm)

    # 只有核心知识点进入伴读流程；案例、图表说明这类辅助材料入库但不参与学习
    kps = db.query(
        conn,
        "SELECT id FROM knowledge_point WHERE chapter_id = ? AND kind = 'core' ORDER BY order_no",
        (chapter_id,),
    )
    if not kps:
        # 分清"一条都没抽到"和"抽到的都是辅助材料"，否则用户不知道该改什么
        stat = db.query_one(
            conn,
            "SELECT COUNT(*) AS total, SUM(CASE WHEN kind = 'supporting' THEN 1 ELSE 0 END) AS sup "
            "FROM knowledge_point WHERE chapter_id = ?",
            (chapter_id,),
        )
        total = int(stat["total"] or 0)
        if total:
            raise ValueError(
                f"本章抽到 {total} 条内容，但都属于辅助材料（案例/图表说明），"
                "没有可教学的核心知识点。可以换一章试试，或检查原文是否以案例为主。"
            )
        raise ValueError("该章没有抽取到知识点，请检查原文或稍后重试")

    session_id = db.new_id("sess")
    db.insert(
        conn,
        "reading_session",
        id=session_id,
        book_id=book_id,
        chapter_id=chapter_id,
        state=State.PLAN.value,
        cursor_kp_id=kps[0]["id"],
        kp_total=len(kps),
        kp_done=0,
        started_at=_now(),
        updated_at=_now(),
    )
    conn.commit()

    # 从指定知识点开始（章节总览页的「从这一节开始学」）：
    # 只对 order_no >= 它的知识点切分，保证第一轮真的从那里开始，
    # 而不是被排进一个包含更早内容的轮次。
    from_order = None
    if start_kp_id:
        row = db.query_one(conn, "SELECT order_no FROM knowledge_point WHERE id = ?", (start_kp_id,))
        if row:
            from_order = int(row["order_no"])

    # 按"预计耗时"切第一轮，而不是按固定个数
    built = build_round(
        conn,
        session_id,
        chapter_id,
        start_kp_id or kps[0]["id"],
        mode=mode,
        target_minutes=target_minutes,
        max_kp=max_kp,
        from_order=from_order,
    )
    if built["round"]:
        db.update(conn, "reading_session", session_id, cursor_kp_id=built["round"][0]["kp_id"])
    conn.commit()

    session = _load(conn, session_id)
    # 停在 PLAN：先把"这一轮要读什么"交给用户看，点「开始」才进 READ
    return {"session_id": session_id, "kp_total": len(kps), **plan_payload(conn, session)}


# ---------------------------------------------------------------- 主事件入口

def handle_event(conn, session_id: str, event: str, payload: dict[str, Any] | None, llm) -> dict[str, Any]:
    payload = payload or {}
    session = _load(conn, session_id)
    state = State(session["state"])

    if event == "pause":
        _transition(conn, session, "pause")
        db.update(conn, "reading_session", session_id, ended_at=_now())
        conn.commit()
        session = _load(conn, session_id)
        info = learning.round_summary(conn, session)
        # 退出反馈：完成了什么、用了多久、下次从哪继续。不写任何催人的话。
        return {"state": "PAUSED", **info}

    if event == "resume":
        _transition(conn, session, "resume", kp_id=session.get("cursor_kp_id"))
        conn.commit()
        return current_payload(conn, session_id)

    if event == "confirm":
        _transition(conn, session, E_CONFIRM)
        db.update(conn, "reading_session", session_id, ended_at=_now())
        conn.commit()
        payload = _summary_payload(conn, session)
        payload["state"] = "COMPLETED"
        payload["note"] = "本轮已结束。还有没读的知识点，可以直接开始下一轮。"
        return payload

    if state is State.PAUSED:
        return {"state": "PAUSED", "hint": "会话已暂停，先 resume"}

    allowed = EVENT_STATES.get(event)
    if allowed is not None and state not in allowed:
        raise TransitionError(
            state, event, f"当前状态不接受该事件（允许状态：{'/'.join(s.value for s in allowed)}）"
        )

    if event == "next_round":
        # 从本轮结束处接着学：跳过已读，按同样的参数重新切一轮
        row = db.query_one(
            conn,
            "SELECT id FROM knowledge_point WHERE chapter_id = ? AND explain_level = 'unread' "
            "AND kind = 'core' ORDER BY order_no LIMIT 1",
            (session["chapter_id"],),
        )
        if not row:
            payload = _summary_payload(conn, session)
            payload["state"] = session["state"]
            payload["error"] = "本章的知识点都读完了，可以在上面选其他章节。"
            return payload

        params = planning.load_plan_params(conn, session["id"])
        built = build_round(
            conn,
            session["id"],
            session["chapter_id"],
            row["id"],
            mode=params["mode"],
            target_minutes=params["target_minutes"],
            max_kp=params["max_kp"],
            round_no=params["round_no"] + 1,
        )
        if not built["round"]:
            payload = _summary_payload(conn, session)
            payload["state"] = session["state"]
            payload["error"] = "没有可以继续学习的知识点了。"
            return payload

        first_kp = built["round"][0]["kp_id"]
        db.update(
            conn, "reading_session", session["id"], cursor_kp_id=first_kp, kp_done=0, retell_count=0
        )
        conn.commit()
        _transition(conn, session, "next_round", kp_id=first_kp)
        conn.commit()
        session = _load(conn, session["id"])
        return plan_payload(conn, session)

    if event == "review_round":
        # 只复习标记为「待复习」的知识点，不用把整章重学一遍
        rows = db.query(
            conn,
            "SELECT id FROM knowledge_point WHERE chapter_id = ? AND explain_level = 'needs_review' "
            "AND kind = 'core' ORDER BY order_no",
            (session["chapter_id"],),
        )
        if not rows:
            payload = plan_payload(conn, session) if session["state"] == "PLAN" else _summary_payload(conn, session)
            payload["state"] = session["state"]
            payload["error"] = "本章没有标记为「待复习」的知识点。"
            return payload

        params = planning.load_plan_params(conn, session["id"])
        built = build_round(
            conn,
            session["id"],
            session["chapter_id"],
            rows[0]["id"],
            mode=params["mode"],
            target_minutes=params["target_minutes"],
            max_kp=params["max_kp"],
            round_no=params["round_no"] + 1,
            only="review",
        )
        if not built["round"]:
            payload = plan_payload(conn, session) if session["state"] == "PLAN" else _summary_payload(conn, session)
            payload["state"] = session["state"]
            payload["error"] = "没有可以复习的知识点。"
            return payload

        first_kp = built["round"][0]["kp_id"]
        db.update(conn, "reading_session", session["id"], cursor_kp_id=first_kp, kp_done=0, retell_count=0)
        conn.commit()
        _transition(conn, session, "review_round", kp_id=first_kp)
        conn.commit()
        session = _load(conn, session["id"])
        return plan_payload(conn, session)

    if event == "replan":
        # 只调整划分参数，不改变状态，也不重建会话
        mode = str(payload.get("mode") or "smart")
        if mode not in {"smart", "by_count", "whole"}:
            mode = "smart"
        try:
            target = int(payload.get("target_minutes") or 20)
            cap = int(payload.get("max_kp") or 4)
        except (TypeError, ValueError):
            target, cap = 20, 4
        target = max(10, min(60, target))
        cap = max(1, min(8, cap))

        cur_params = planning.load_plan_params(conn, session["id"])
        built = build_round(
            conn,
            session["id"],
            session["chapter_id"],
            session.get("cursor_kp_id"),
            mode=mode,
            target_minutes=target,
            max_kp=cap,
            round_no=cur_params["round_no"],   # 调参不改变轮次号
        )
        # 不写 session_step：调参不是学习过程中的一步。每次拖参数都记一条，
        # 真正的学习轨迹会被二三十条 PLAN --[replan]--> PLAN 淹没。
        if built["round"] and not any(x["kp_id"] == session.get("cursor_kp_id") for x in built["round"]):
            # 重新切分后 cursor 不在本轮了，落到本轮第一个
            db.update(conn, "reading_session", session["id"], cursor_kp_id=built["round"][0]["kp_id"])
            conn.commit()
            session = _load(conn, session["id"])
        conn.commit()
        return plan_payload(conn, session)

    if event == "plan_ready":
        _transition(conn, session, "plan_ready", kp_id=session.get("cursor_kp_id"))
        conn.commit()
        return {
            "state": "READ",
            "kp": kp_view(conn, session["cursor_kp_id"]),
            "progress": {"index": int(session["kp_done"]) + 1, "total": int(session["kp_total"])},
        }

    if event == "user_understood":
        _transition(conn, session, "user_understood")
        conn.commit()
        return {
            "state": "RECALL",
            "kp": kp_view(conn, session["cursor_kp_id"]),
            "progress": {"index": int(session["kp_done"]) + 1, "total": int(session["kp_total"])},
            "prompt": "用你自己的话讲一遍，讲给一个没学过的人听。",
        }

    if event == "user_unsure":
        # 次数按用户实际点击计，不受模型重试/校验失败影响
        retell = int(session["retell_count"]) + 1
        kp = _kp(conn, session["cursor_kp_id"])

        if retell <= 2:
            _transition(conn, session, "user_unsure")
            db.update(conn, "reading_session", session_id, retell_count=retell)
            conn.commit()
            # 关键：不是给一句"你应该怎么想"，而是直接给一种新的理解方式
            kind = "analogy" if retell == 1 else "prerequisite"
            scaffold = pipeline.get_or_build_hint(conn, kp=kp, kind=kind, llm=llm, session_id=session_id)
            return {
                "state": "READ",
                "retell": retell,
                "scaffold": scaffold,
                "kp": kp_view(conn, kp["id"]),
                # 第 2 次之后要说清后果：再点一次就会记为待复习并跳走，
                # 否则用户以为"我不确定"只是多看一点解释
                "hint": (
                    "再点一次「我不确定」，就会先把这个点记为待复习、跳到下一个；想练的话随时可以回来复习。"
                    if retell == 2
                    else None
                ),
                "actions": [
                    {"event": "user_understood", "label": "再试一次"},
                    {"event": "user_unsure", "label": "还是不懂" if retell == 1 else "先跳过这个点"},
                    {"event": "view_source", "label": "回看原文"},
                ],
            }

        # 第 3 次：结束尝试，暂存待复习，并给出明确的下一步
        _transition(conn, session, "give_up")
        db.update(conn, "reading_session", session_id, retell_count=retell)
        db.update(conn, "knowledge_point", kp["id"], explain_level="needs_review", clear_source=None)
        conn.commit()
        return _fallback_view(conn, kp)

    if event == "view_source":
        _transition(conn, session, "view_source")
        conn.commit()
        if state is State.FALLBACK:
            payload = _fallback_view(conn, _kp(conn, session["cursor_kp_id"]))
            payload["show_source"] = True
            return payload
        return {"state": state.value, "kp": kp_view(conn, session["cursor_kp_id"]), "show_source": True}

    if event == "submit_recall":
        user_text = (payload.get("user_text") or "").strip()
        self_conf = payload.get("self_confidence")
        # 太短的复述直接拦在这里：不调模型，也不会被模型"善意"放过
        if len(normalize_text(user_text)) < MIN_RECALL_CHARS:
            return {
                "state": "RECALL",
                "error": f"再多说一点（至少 {MIN_RECALL_CHARS} 个字）：一两句话没法判断，试着讲给一个没学过的人听",
            }
        _transition(conn, session, "submit_recall", user_input=user_text)
        conn.commit()   # 先落状态，再调模型（慢调用不能留在事务里）
        result = pipeline.evaluate_recall(
            conn, session_id=session_id, kp=_kp(conn, session["cursor_kp_id"]), user_text=user_text, llm=llm
        )
        if self_conf in ("confident", "unsure", "guessing"):
            db.update(conn, "recall_attempt", result["attempt_id"], self_confidence=self_conf)
            result["self_confidence"] = self_conf
        conn.commit()
        return _route_after_evaluate(conn, session, result, llm, user_text)

    if event == "user_correction":
        row = db.query_one(
            conn,
            "SELECT * FROM recall_attempt WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        )
        if not row or row["correction_used"]:
            return {"state": state.value, "error": "这一轮已经用掉一次补充说明"}
        extra = (payload.get("user_text") or "").strip()
        if not extra:
            return {"state": state.value, "error": "请补充说明你想表达的意思"}
        merged = f"{row['user_text']}\n{extra}"
        result = pipeline.evaluate_recall(
            conn,
            session_id=session_id,
            kp=_kp(conn, session["cursor_kp_id"]),
            user_text=merged,
            llm=llm,
            correction_used=True,
        )
        conn.commit()
        return _route_after_evaluate(conn, session, result, llm, merged)

    if event == "mark_review":
        # 用户推翻系统的判定：把某个知识点从「已讲清」改回「待复习」
        kp_id = payload.get("kp_id")
        if not kp_id:
            return {"state": "SUMMARY", "error": "缺少知识点"}
        row = db.query_one(
            conn, "SELECT id FROM knowledge_point WHERE id = ? AND chapter_id = ?", (kp_id, session["chapter_id"])
        )
        if not row:
            return {"state": "SUMMARY", "error": "知识点不存在"}
        _transition(conn, session, "mark_review", kp_id=kp_id)
        db.update(conn, "knowledge_point", kp_id, explain_level="needs_review", clear_source=None)
        conn.commit()
        return _summary_payload(conn, session)

    if event == "probe_answer":
        return _handle_probe_answer(conn, session, payload, llm)

    if event == "fallback_done":
        return _finish_kp(conn, session, "fallback_done", llm, level=None)

    raise TransitionError(state, event, "未知事件")


# ---------------------------------------------------------------- 路由

def _route_after_evaluate(conn, session, result, llm, user_text) -> dict[str, Any]:
    kp = _kp(conn, session["cursor_kp_id"])
    degraded = result["status"] != "ok"
    needs_clarify = bool(result.get("needs_clarification"))
    missed = result.get("missed_refs") or []

    if degraded or needs_clarify or missed:
        event = "judge_failed" if degraded else "need_probe"
        _transition(conn, session, event)
        conn.commit()
        probe_type = "clarify" if (degraded or needs_clarify) else "basics"
        probe = pipeline.generate_probe(
            conn,
            session_id=session["id"],
            kp=kp,
            attempt={"attempt_id": result["attempt_id"], "missed_refs": missed},
            user_answer_before=user_text,
            probe_type=probe_type,
            llm=llm,
        )
        conn.commit()
        # 反馈要区分"没在回答"和"答得不全"，否则用户会以为系统在挑刺
        relevance = result.get("relevance") or "relevant"

        # 把 p3 这种内部编号翻成人话——用户不知道 p3 是什么，也就不知道要补哪里
        missed_label = "有一处表述"
        ref_detail: dict[str, str] = {}
        all_refs = missed + list(result.get("covered_refs") or [])
        if all_refs:
            rows = db.query(
                conn,
                "SELECT ref, content FROM key_point WHERE kp_id = ? AND ref IN ("
                + ",".join("?" for _ in all_refs)
                + ")",
                (kp["id"], *all_refs),
            )
            ref_detail = {r["ref"]: r["content"] for r in rows}
            missed_labels = [f"「{ref_detail[r][:26]}」" for r in missed if r in ref_detail]
            if missed_labels:
                missed_label = "、".join(missed_labels[:2])

        # 学生原话证据（ref → 模型摘的 excerpt），用于「教材原文 vs 你的表达」对照
        evidence_map: dict[str, str] = {}
        for ev in result.get("evidence") or []:
            if isinstance(ev, dict) and ev.get("ref"):
                evidence_map[ev["ref"]] = ev.get("excerpt") or ""

        if relevance == "off_topic":
            feedback = "你这段回答和当前知识点关系不大。先回到上面那句原文，我们再看一次。"
        elif relevance == "too_short":
            feedback = "这段复述太短了，展开一点：它是什么，为什么会这样。"
        elif degraded:
            feedback = (
                f"这次没能判断清楚（{result.get('conflict_note') or '证据不足'}），"
                "我们回到教材那一句再看一遍。"
            )
        else:
            total = len(missed) + len(result.get("covered_refs") or [])
            feedback = (
                f"{len(result.get('covered_refs') or [])}/{total} 个要点讲到了，"
                f"但 {missed_label} 还没说到。"
            )
        return {
            "state": "PROBE",
            "probe_type": probe_type,
            "feedback": feedback,
            "covered_refs": result.get("covered_refs", []),
            "missed_refs": missed,
            "attempt_id": result["attempt_id"],
            "self_confidence": result.get("self_confidence"),
            "covered_detail": [{"ref": r, "text": ref_detail.get(r, ""), "excerpt": evidence_map.get(r, "")} for r in (result.get("covered_refs") or [])],
            "missed_detail": [{"ref": r, "text": ref_detail.get(r, "")} for r in missed],
            "question": probe["question"],
            "target_ref": probe.get("target_ref"),
            "target_text": probe.get("target_text"),
            "hint_level": probe.get("hint_level"),
            "degraded": probe.get("degraded", False),
            "judge_status": result["status"],
            "can_correct": True,
        }

    # 全部覆盖：把判定依据一并交出去，让"为什么判过"是可见的
    # clear_source 记下来源：这是复述验证通过的，不是练习确认的
    db.update(conn, "knowledge_point", kp["id"], explain_level="clear", clear_source="recall")
    conn.commit()
    judgement = {
        "kp_name": kp["name"],
        "covered": result.get("covered_refs", []),
        "evidence": [c for c in (result.get("evidence") or []) if c.get("present")],
        "note": "以上是按要点记录的你讲到的内容。判得不准的话，可以在小结里把它改回「待复习」。",
    }
    return _finish_kp(conn, session, "all_covered", llm, level="clear", judgement=judgement)


def _handle_probe_answer(conn, session, payload, llm) -> dict[str, Any]:
    answer = (payload.get("user_text") or "").strip()
    if len(answer) < 2:
        return {"state": "PROBE", "error": "试着用一句话回答，答不上来也没关系"}

    kp = _kp(conn, session["cursor_kp_id"])
    attempt = db.query_one(
        conn,
        "SELECT * FROM recall_attempt WHERE session_id = ? AND kp_id = ? ORDER BY created_at DESC LIMIT 1",
        (session["id"], kp["id"]),
    )
    if not attempt:
        return {"state": "PROBE", "error": "没有找到对应的复述记录"}

    target_ref = pipeline.pick_target_ref(
        db.loads(attempt["missed_refs_json"], []),
        db.query(conn, "SELECT ref, order_no, must FROM key_point WHERE kp_id = ?", (kp["id"],)),
    )
    verdict = pipeline.judge_probe_answer(conn, kp=kp, target_ref=target_ref, answer=answer, llm=llm, session_id=session["id"])

    last_probe = db.query_one(
        conn, "SELECT * FROM probe WHERE recall_attempt_id = ? ORDER BY depth DESC LIMIT 1", (attempt["id"],)
    )
    if last_probe:
        db.update(conn, "probe", last_probe["id"], user_answer=answer, verdict="expressed" if verdict["expressed"] else "partial")
    conn.commit()

    if verdict["expressed"]:
        db.update(conn, "knowledge_point", kp["id"], explain_level="clear", clear_source="recall")
        conn.commit()
        return _finish_kp(conn, session, "gap_expressed", llm, level="clear")

    depth = db.query_one(
        conn, "SELECT COUNT(*) AS n FROM probe WHERE recall_attempt_id = ?", (attempt["id"],)
    )["n"]
    if depth < MAX_PROBE_DEPTH:
        _transition(conn, session, "continue_probe")
        probe = pipeline.generate_probe(
            conn,
            session_id=session["id"],
            kp=kp,
            attempt={"attempt_id": attempt["id"], "missed_refs": db.loads(attempt["missed_refs_json"], [])},
            user_answer_before=answer,
            probe_type="dig_deeper",
            llm=llm,
        )
        conn.commit()
        return {
            "state": "PROBE",
            "question": probe["question"],
            "target_ref": probe.get("target_ref"),
            "target_text": probe.get("target_text"),
            "hint_level": probe.get("hint_level"),
            "depth": depth + 1,
            "feedback": "还差一点点，同一个点我们换个角度再想一层。",
            "hint": "还差一点点，同一个点我们换个角度再想一层。",
            "can_correct": True,
        }

    _transition(conn, session, "give_up")
    db.update(conn, "knowledge_point", kp["id"], explain_level="needs_review", clear_source=None)
    conn.commit()
    return _fallback_view(conn, kp)


def _finish_kp(conn, session, event: str, llm, level: str | None, judgement: dict[str, Any] | None = None) -> dict[str, Any]:
    """当前知识点结束：推进到下一个，或收尾成本章小结。"""
    kp = _kp(conn, session["cursor_kp_id"]) if session.get("cursor_kp_id") else None
    if kp and level:
        db.update(conn, "knowledge_point", kp["id"], explain_level=level)

    kp_done = int(session["kp_done"]) + 1
    db.update(conn, "reading_session", session["id"], kp_done=kp_done, retell_count=0)
    session["kp_done"] = kp_done
    session["retell_count"] = 0

    # 本轮的下一个知识点（不再是"按个数一直往下推"）
    nxt_id = _next_in_round(conn, session["id"], int(kp["order_no"]) if kp else 0)

    if nxt_id:
        _transition(conn, session, event, kp_id=nxt_id)
        conn.commit()
        return {
            "state": "READ",
            "kp_done": kp_done,
            "kp_total": session["kp_total"],
            "progress": {"index": kp_done + 1, "total": int(session["kp_total"])},
            "kp": kp_view(conn, nxt_id),
            "transition_note": "上一个知识点完成，进入下一个。",
            "last_judgement": judgement,
        }

    # 本章走完：先从当前状态回到 READ，再收尾成 SUMMARY（两步都留痕，状态机保持可校验）
    _transition(conn, session, event, kp_id=None)
    _transition(conn, session, "chapter_done", kp_id=None)
    # 先提交：summary 要调模型，若留在事务里，用户重复点击会读到旧状态并产生非法转移
    conn.commit()
    summary = pipeline.build_summary(conn, session["id"], llm)
    _write_summary_payload(conn, session, summary)
    conn.commit()
    return _summary_payload(conn, session)


def _next_in_round(conn, session_id: str, order_no: int) -> str | None:
    """本轮里排在当前知识点之后的那个。轮次边界由 session_round_item 决定。"""
    params = planning.load_plan_params(conn, session_id)
    row = db.query_one(
        conn,
        "SELECT r.kp_id FROM session_round_item r JOIN knowledge_point k ON k.id = r.kp_id "
        "WHERE r.session_id = ? AND r.round_no = ? AND k.order_no > ? "
        "ORDER BY r.order_in_round LIMIT 1",
        (session_id, params["round_no"], order_no),
    )
    return row["kp_id"] if row else None


def _write_summary_payload(conn, session, summary: dict[str, Any]) -> None:
    last = db.query_one(
        conn,
        "SELECT id FROM session_step WHERE session_id = ? AND to_state = 'SUMMARY' ORDER BY seq DESC LIMIT 1",
        (session["id"],),
    )
    if last:
        db.update(conn, "session_step", last["id"], payload_json=db.dumps(summary))
