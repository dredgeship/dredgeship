"""轮次规划：把一章知识点切成若干"约 20 分钟能走完"的轮次。

单点耗时 T_i = 阅读 + 理解 + 复述
- 阅读：**去重后**的关联原文字数 ÷ 300 字/分钟
- 理解：1 分钟起，随阅读量增长，上限 3 分钟
- 复述：1 分钟起，随核心要点数增长，上限 2 分钟

这些是**可调的初始假设**，不是科学常数。真实阅读速度因人因书而异，
后面要用实测数据（每轮实际耗时、暂停次数）回校参数，而不是现在假装精确。
"""
from __future__ import annotations

from typing import Any

from . import db

READ_CHARS_PER_MIN = 300.0   # 初始假设：每分钟 300 个中文字
MIN_MINUTES = 2.0            # 再短的知识点也要给 2 分钟
SINGLE_KP_WARN = 25.0        # 单个知识点超过这个时长，提示用户考虑单独拆一轮


def estimate_minutes(read_chars: int, must_points: int) -> float:
    read_min = read_chars / READ_CHARS_PER_MIN
    understand_min = 1.0 + min(2.0, read_chars / 800.0)
    speak_min = 1.0 + min(1.0, max(0, must_points - 2) * 0.35)
    return round(max(MIN_MINUTES, min(30.0, read_min + understand_min + speak_min)), 1)


def estimate_chapter(conn, chapter_id: str) -> list[dict[str, Any]]:
    """按教材顺序估算每个知识点的耗时。

    同一段原文被多个知识点引用时，只算给**最先出现**的那个知识点——
    书是顺着读的，同一段不需要读两遍。
    """
    kps = db.query(
        conn,
        "SELECT k.id, k.name, k.order_no, k.brief, k.explain_level, "
        "(SELECT COUNT(*) FROM key_point p WHERE p.kp_id = k.id AND p.must = 1) AS must_points, "
        "(SELECT COUNT(*) FROM key_point p WHERE p.kp_id = k.id) AS all_points "
        "FROM knowledge_point k WHERE k.chapter_id = ? AND k.kind = 'core' ORDER BY k.order_no",
        (chapter_id,),
    )

    seen_chunks: set[str] = set()
    out: list[dict[str, Any]] = []
    for kp in kps:
        rows = db.query(
            conn,
            "SELECT c.id, LENGTH(c.content) AS n FROM kp_chunk kc "
            "JOIN source_chunk c ON c.id = kc.chunk_id WHERE kc.kp_id = ? ORDER BY c.paragraph_no",
            (kp["id"],),
        )
        new_chars = 0
        for r in rows:
            if r["id"] in seen_chunks:
                continue      # 去重：已经算给别人了
            seen_chunks.add(r["id"])
            new_chars += int(r["n"] or 0)
        if new_chars == 0:
            new_chars = len(kp["brief"] or "") * 2   # 没有原文锚点时用简释兜底

        must = int(kp["must_points"] or kp["all_points"] or 3)
        out.append(
            {
                "kp_id": kp["id"],
                "name": kp["name"],
                "order_no": kp["order_no"],
                "level": kp["explain_level"],
                "read_chars": new_chars,
                "must_points": must,
                "minutes": estimate_minutes(new_chars, must),
            }
        )
    return out


def split_rounds(
    items: list[dict[str, Any]],
    *,
    target_minutes: int = 20,
    max_kp: int = 4,
    mode: str = "smart",
) -> list[list[dict[str, Any]]]:
    """把知识点顺序切成轮次。

    优先级（与产品约定一致）：
    1. 预计耗时：加进来会明显超时就切
    2. 数量上限：作为安全上限，不是必须凑满的目标
    3. 顺序：绝不打乱教材顺序（相关知识点天然相邻，顺序切分就不会拆开它们）
    """
    if not items:
        return []
    if mode == "whole":
        return [items]

    # 目标 20 分钟 → 允许浮动到 24；选 15 分钟档则切得更碎
    max_minutes = max(12.0, float(target_minutes) * 1.2)

    rounds: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_min = 0.0
    for it in items:
        if cur:
            over_time = mode == "smart" and cur_min + it["minutes"] > max_minutes
            over_count = len(cur) >= max_kp
            if over_time or over_count:
                rounds.append(cur)
                cur, cur_min = [], 0.0
        cur.append(it)
        cur_min += it["minutes"]
    if cur:
        rounds.append(cur)
    return rounds


def round_summary(rounds: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """给规划页用的轮次概览（不暴露算法参数，只给结果）。"""
    out = []
    for i, rnd in enumerate(rounds, start=1):
        out.append(
            {
                "round_no": i,
                "count": len(rnd),
                "minutes": round(sum(x["minutes"] for x in rnd), 1),
                "first": rnd[0]["name"] if rnd else "",
                "last": rnd[-1]["name"] if rnd else "",
            }
        )
    return out


def apply_round(conn, session_id: str, rnd: list[dict[str, Any]], round_no: int = 1) -> None:
    """把某一轮写入 session_round_item。

    整会话覆盖，而不是只删同 round_no：表主键是 (session_id, kp_id)，
    不含 round_no。replan 时轮次号一变，旧轮记录没删掉，新轮插入就会撞主键。
    一个会话同时只需要"当前这一轮"的分组，历史轮次靠 session_step 追溯。
    """
    conn.execute("DELETE FROM session_round_item WHERE session_id = ?", (session_id,))
    for i, it in enumerate(rnd, start=1):
        db.insert(
            conn,
            "session_round_item",
            session_id=session_id,
            kp_id=it["kp_id"],
            round_no=round_no,
            order_in_round=i,
            planned_minutes=it["minutes"],
            read_chars=it["read_chars"],
        )


def save_plan_params(conn, session_id: str, *, mode: str, target_minutes: int, max_kp: int, round_no: int = 1) -> None:
    conn.execute(
        "INSERT INTO session_plan (session_id, mode, target_minutes, max_kp, round_no, updated_at) "
        "VALUES (?,?,?,?,?, datetime('now')) "
        "ON CONFLICT(session_id) DO UPDATE SET mode=excluded.mode, "
        "target_minutes=excluded.target_minutes, max_kp=excluded.max_kp, "
        "round_no=excluded.round_no, updated_at=excluded.updated_at",
        (session_id, mode, target_minutes, max_kp, round_no),
    )


def load_plan_params(conn, session_id: str) -> dict[str, Any]:
    row = db.query_one(conn, "SELECT * FROM session_plan WHERE session_id = ?", (session_id,))
    if row:
        return {
            "mode": row["mode"],
            "target_minutes": int(row["target_minutes"]),
            "max_kp": int(row["max_kp"]),
            "round_no": int(row["round_no"]),
        }
    return {"mode": "smart", "target_minutes": 20, "max_kp": 4, "round_no": 1}
