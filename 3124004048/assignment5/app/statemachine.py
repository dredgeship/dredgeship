"""会话状态机。

后端权威：前端只发送事件，不发送目标状态。
非法转移一律抛 TransitionError，由上层翻译成 409。
"""
from __future__ import annotations

from enum import Enum


class State(str, Enum):
    PLAN = "PLAN"
    READ = "READ"
    RECALL = "RECALL"
    EVALUATE = "EVALUATE"
    PROBE = "PROBE"
    FALLBACK = "FALLBACK"
    SUMMARY = "SUMMARY"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"


# 事件常量（避免各处硬编码字符串）
E_PLAN_READY = "plan_ready"
E_UNDERSTOOD = "user_understood"
E_UNSURE = "user_unsure"
E_VIEW_SOURCE = "view_source"
E_SUBMIT_RECALL = "submit_recall"
E_NEED_PROBE = "need_probe"
E_ALL_COVERED = "all_covered"
E_JUDGE_FAILED = "judge_failed"
E_GAP_EXPRESSED = "gap_expressed"
E_CONTINUE_PROBE = "continue_probe"
E_GIVE_UP = "give_up"
E_FALLBACK_DONE = "fallback_done"
E_PAUSE = "pause"
E_RESUME = "resume"
E_CONFIRM = "confirm"
E_CORRECT = "user_correction"     # 用户"我想说的其实是……" → 重新判定一次
E_CHAPTER_DONE = "chapter_done"   # 本章知识点走完 → 小结

TRANSITIONS: dict[tuple[State, str], State] = {
    (State.PLAN, E_PLAN_READY): State.READ,
    (State.PLAN, "replan"): State.PLAN,       # 调整划分参数，不改变状态
    (State.READ, E_UNDERSTOOD): State.RECALL,
    (State.READ, E_UNSURE): State.READ,          # 1~2 次：换讲法，不转状态
    (State.READ, E_VIEW_SOURCE): State.READ,
    (State.READ, E_GIVE_UP): State.FALLBACK,     # 第 3 次仍不懂 → 给讲解
    (State.READ, E_CHAPTER_DONE): State.SUMMARY,
    (State.RECALL, E_SUBMIT_RECALL): State.EVALUATE,
    (State.EVALUATE, E_NEED_PROBE): State.PROBE,
    (State.EVALUATE, E_ALL_COVERED): State.READ,
    (State.EVALUATE, E_JUDGE_FAILED): State.PROBE,   # 安全回退：不判 clear
    (State.PROBE, E_GAP_EXPRESSED): State.READ,
    (State.PROBE, E_CONTINUE_PROBE): State.PROBE,
    (State.PROBE, E_GIVE_UP): State.FALLBACK,
    (State.PROBE, E_CORRECT): State.EVALUATE,        # 每知识点最多一次
    (State.FALLBACK, E_FALLBACK_DONE): State.READ,
    (State.FALLBACK, E_VIEW_SOURCE): State.FALLBACK,
    (State.FALLBACK, E_UNDERSTOOD): State.RECALL,        # 看完解释想试着讲：回到复述，别把人堵死在讲解页
    (State.SUMMARY, E_CONFIRM): State.COMPLETED,
    (State.SUMMARY, "next_round"): State.PLAN,      # 本轮结束 → 规划下一轮
    (State.COMPLETED, "next_round"): State.PLAN,
    (State.PLAN, "review_round"): State.PLAN,       # 开一个只含「待复习」的轮次
    (State.SUMMARY, "review_round"): State.PLAN,
    (State.COMPLETED, "review_round"): State.PLAN,
    (State.SUMMARY, "mark_review"): State.SUMMARY,   # 用户推翻判定：改回待复习
    (State.PAUSED, E_RESUME): State.READ,            # 实际目标由 prev_state 决定
}

# 允许在"知识点结束"时转入 SUMMARY 的转移
SUMMARY_ALLOWED = {(State.EVALUATE, E_ALL_COVERED), (State.PROBE, E_GAP_EXPRESSED), (State.FALLBACK, E_FALLBACK_DONE)}

PAUSABLE = {State.READ, State.RECALL, State.EVALUATE, State.PROBE, State.FALLBACK, State.SUMMARY}


class TransitionError(Exception):
    def __init__(self, state: State, event: str, detail: str = ""):
        self.state, self.event, self.detail = state, event, detail
        super().__init__(f"非法转移: {state} --[{event}]--> ? {detail}".strip())


def resolve(state: State, event: str) -> State:
    """返回目标状态。暂停/恢复单独处理。"""
    if event == E_PAUSE:
        if state not in PAUSABLE:
            raise TransitionError(state, event, "当前状态不可暂停")
        return State.PAUSED
    if event == E_RESUME:
        if state is not State.PAUSED:
            raise TransitionError(state, event, "只有 PAUSED 可以恢复")
        return State.READ  # 具体恢复点由 prev_state + session_step 决定
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise TransitionError(state, event) from None
