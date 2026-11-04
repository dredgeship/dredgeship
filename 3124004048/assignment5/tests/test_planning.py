"""轮次划分的纯函数测试（不依赖数据库、不调用模型）。

    python -m tests.test_planning
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.planning import estimate_minutes, split_rounds  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def kp(name: str, minutes: float, order: int) -> dict:
    return {"kp_id": name, "name": name, "order_no": order, "minutes": minutes, "read_chars": 0, "must_points": 3}


def main() -> None:
    print("① 单点估算随阅读量与要点数增长")
    small = estimate_minutes(200, 3)
    big = estimate_minutes(1500, 5)
    check(small < big, f"200 字 {small} 分钟 < 1500 字 {big} 分钟")
    check(estimate_minutes(0, 3) >= 2.0, "再短也有下限，不会出现 0 分钟")
    check(estimate_minutes(99999, 5) <= 30.0, "超长知识点有上限，不出现天文数字")

    print("② 按时间切分：不超过时长上限，也不超过个数上限")
    items = [kp(f"k{i}", 5.0, i) for i in range(1, 11)]
    rounds = split_rounds(items, target_minutes=20, max_kp=4, mode="smart")
    check(all(len(r) <= 4 for r in rounds), f"每轮 ≤4 个，实际 {[len(r) for r in rounds]}")
    check(all(sum(x['minutes'] for x in r) <= 24.0 for r in rounds), "每轮预计时长不超上限")
    check(sum(len(r) for r in rounds) == len(items), "所有知识点都被安排进去了")
    check([x["kp_id"] for r in rounds for x in r] == [x["kp_id"] for x in items], "顺序未被改变")

    print("③ 数量上限不是目标：内容少就短一轮")
    light = [kp("a", 3.0, 1), kp("b", 3.0, 2)]
    r2 = split_rounds(light, target_minutes=20, max_kp=4, mode="smart")
    check(len(r2) == 1 and len(r2[0]) == 2, "不为了凑满 4 个而拉长")

    print("④ 时长目标真的起作用：15 分钟档切得更碎")
    r15 = split_rounds(items, target_minutes=15, max_kp=5, mode="smart")
    r25 = split_rounds(items, target_minutes=25, max_kp=5, mode="smart")
    check(len(r15) >= len(r25), f"15 分钟 {len(r15)} 轮 ≥ 25 分钟 {len(r25)} 轮")

    print("⑤ 单个知识点超长时单独成轮，不硬塞")
    heavy = [kp("重", 26.0, 1), kp("轻", 4.0, 2)]
    r3 = split_rounds(heavy, target_minutes=20, max_kp=4, mode="smart")
    check(len(r3[0]) == 1 and r3[0][0]["kp_id"] == "重", "超长知识点独占一轮")
    check(r3[1][0]["kp_id"] == "轻", "后续知识点仍按顺序安排")

    print("⑥ 整章一轮与按个数划分")
    whole = split_rounds(items, target_minutes=20, max_kp=4, mode="whole")
    check(len(whole) == 1 and len(whole[0]) == 10, "整章一轮")
    by_count = split_rounds(items, target_minutes=20, max_kp=3, mode="by_count")
    check([len(r) for r in by_count] == [3, 3, 3, 1], f"按个数：{[len(r) for r in by_count]}")

    print("\n全部通过。")


if __name__ == "__main__":
    main()
