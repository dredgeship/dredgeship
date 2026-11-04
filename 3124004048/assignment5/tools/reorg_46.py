"""4.6 驱动范例的重组（人工审核的脚本版本，可复用为其它小节的处理方式）。

    python -m tools.reorg_46            # 只看计划
    python -m tools.reorg_46 --apply    # 执行

原则：
- 不合并知识点，只修正"内容边界"和"考察要点"
- 删除的是纯调试/环境配置细节，保留算法条件与实现约束
- ref 不回收，历史学习记录不受影响
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402

# 知识点名 -> 要做的修改
PLAN: dict[str, dict] = {
    "创建输入图像": {
        "objective": "为什么算法开始时要创建一张与内容图像同尺寸的随机图像，它在非实时风格迁移中扮演什么角色",
        "drop": ["p2", "p3"],          # 损失构成、梯度优化 → 归到「损失计算」和「运行流程」
        "keep_note": "只保留「优化对象是什么」",
    },
    "加载内容图像和风格图像": {
        "objective": "如何把图像读成 (1, C, H, W) 的张量，以及为什么两张图的尺寸必须一致",
        "drop": ["p1", "p2"],          # 设备选择、尺寸数值 → 运行环境配置，不是算法知识
        "keep_note": "保留张量维度转换、尺寸一致性检查；目标同步收窄",
    },
    "显示内容图像和风格图像": {
        "drop": ["p3", "p4"],          # "第3行代码"、"暂停0.001秒" → 纯代码展示
        "keep_note": "保留显示的目的是验证读入正确",
    },
    "风格迁移网络的搭建": {
        "objective": "如何以预训练 VGG19 为骨架，把内容/风格损失作为模块插入指定层，以及为什么不更新网络参数",
        "keep_note": "名字和 4.6.4「定义并计算损失函数」的论证对齐",
    },
    "风格迁移算法的运行流程": {
        "drop": ["p4"],                # "每迭代50次打印损失" → 调试日志
        "keep_note": "保留 LBFGS、优化像素而非参数",
    },
}


def main(argv: list[str]) -> int:
    apply = "--apply" in argv
    conn = db.connect()

    chapter = db.query_one(
        conn, "SELECT id FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", ("%第4章%",)
    )
    if not chapter:
        raise SystemExit("找不到第4章")

    changed = 0
    for name, plan in PLAN.items():
        kp = db.query_one(
            conn, "SELECT * FROM knowledge_point WHERE chapter_id = ? AND name = ?", (chapter["id"], name)
        )
        if not kp:
            print(f"跳过（找不到）：{name}")
            continue

        print(f"\n■ {name}　版本 v{kp['content_version']}")
        if plan.get("objective"):
            print(f"  目标改为：{plan['objective'][:60]}…")
        for ref in plan.get("drop", []):
            p = db.query_one(conn, "SELECT content FROM key_point WHERE kp_id = ? AND ref = ?", (kp["id"], ref))
            if p:
                print(f"  删 {ref}：{p['content'][:56]}")
            else:
                print(f"  删 {ref}：（不存在，跳过）")
        if plan.get("keep_note"):
            print(f"  说明：{plan['keep_note']}")

        if apply:
            if plan.get("objective"):
                db.update(conn, "knowledge_point", kp["id"], learning_objective=plan["objective"])
            for ref in plan.get("drop", []):
                conn.execute("DELETE FROM key_point WHERE kp_id = ? AND ref = ?", (kp["id"], ref))
            conn.execute(
                "UPDATE knowledge_point SET content_version = content_version + 1 WHERE id = ?",
                (kp["id"],),
            )
            changed += 1

    if apply:
        conn.commit()
        print(f"\n已修改 {changed} 个知识点，版本号 +1。")
    else:
        print("\n这是 dry-run，没有写库。确认后加 --apply。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
