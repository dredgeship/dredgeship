"""章节切分测试：专打真实教材里的三种噪声。

    python -m tests.test_chapters

1. 习题区：习题编号长得和小节一模一样（1.1、1.2）
2. 前置内容：版权、序言不是"第X章"，但确实是独立一节
3. 跨章编号：第 2 章里出现 2.1 是正文；出现 1.1 才是习题/引用
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.contracts import parse_extract  # noqa: E402
from app.ingest import _heading_paths, _split_chapters, chapter_kind  # noqa: E402

TEXT = """版权信息

本书版权归某某出版社所有，未经许可不得复制、转载。

序言一

写这本书的初衷，是想把智能计算系统讲清楚。

第1章 绪论

1.1 人工智能

人工智能是研究如何让机器表现出智能行为的学科。

1.2 智能计算系统

智能计算系统包含硬件与软件两个层面。

1.3 驱动范例

本章用一个图像分类任务贯穿始终。

1.4 本章小结

本章介绍了基本概念与发展脉络。

习题

1.1 简述强人工智能和弱人工智能的区别。

1.2 简述人工智能研究的三个学派。

第2章 神经网络

2.1 卷积神经网络

适合图像处理，权重共享减少参数。

2.2 循环神经网络

适合文本与语音等序列数据。

习题

2.1 简述卷积操作如何转化为矩阵乘操作。

2.2 请计算习题2.1中三个网络完成一次正向过程所需要的乘法数量和加法数量。
"""


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def main() -> None:
    sections = _split_chapters(TEXT)
    titles = [s[0] for s in sections]
    print("  切分结果：")
    for title, _start, _end, level, parent in sections:
        print(f"    {'  ' * (level - 1)}L{level} {title}  [{chapter_kind(title)}]")

    print("\n① 习题没有被当成小节")
    check(not any("简述" in t or "请计算" in t for t in titles), "标题里没有题目句子")
    check(len(sections) == 10, f"总共 10 节：2 个前置 + 2 章 + 6 小节（实际 {len(sections)}）")

    print("② 一级章节齐全，且包含前置内容")
    level1 = [s for s in sections if s[3] == 1]
    check(len(level1) == 4, f"4 个一级：{[s[0] for s in level1]}")
    check("第1章 绪论" in titles and "第2章 神经网络" in titles, "两章都在")
    check(chapter_kind("版权信息") == "front", "版权信息被标为前置内容")
    check(chapter_kind("序言一") == "front", "序言被标为前置内容")
    check(chapter_kind("第1章 绪论") == "body", "正文章节标为 body")

    print("③ 小节挂到正确的父章下")
    level2 = [s for s in sections if s[3] == 2]
    check(len(level2) == 6, f"6 个小节（1.1~1.4 + 2.1~2.2），实际 {len(level2)}")
    parent_of_11 = next(s[4] for s in level2 if s[0].startswith("1.1"))
    parent_of_21 = next(s[4] for s in level2 if s[0].startswith("2.1"))
    check(parent_of_11 != parent_of_21, "1.1 与 2.1 属于不同的章")
    check(parent_of_11 is not None and parent_of_21 is not None, "父节点已解析")

    print("④ 章的范围覆盖它下面的所有小节")
    ch1 = next(s for s in sections if s[0] == "第1章 绪论")
    ch2 = next(s for s in sections if s[0] == "第2章 神经网络")
    check(ch1[2] == ch2[1], "第1章的结束正好是第2章的开始，中间没有漏内容")
    check(ch1[2] - ch1[1] > 150, f"第1章范围 {ch1[2] - ch1[1]} 字，包含正文而不只是标题")

    print("⑤ 没有章节结构的纯文本要兜底成整本一章")
    plain = _split_chapters("这是一段没有任何标题的连续文本。\n\n第二段内容。\n")
    check(len(plain) == 1 and plain[0][0] == "全文", "退化为「全文」一章")

    print("⑥ 同一片段被重复引用时要合并（否则 kp_chunk 主键冲突、整章回滚）")
    raw = {
        "knowledge_points": [
            {
                "name": "测试知识点",
                "brief": "这是一个用于测试的简释。",
                "order_no": 1,
                "key_points": [
                    {"ref": "a", "text": "要点一"},
                    {"ref": "b", "text": "要点二"},
                ],
                "source": [
                    {"chunk_ref": "c1", "quote": "原文第一句"},
                    {"chunk_ref": "c1", "quote": "原文第二句"},
                    {"chunk_ref": "c2", "quote": "另一段的原文"},
                ],
            }
        ]
    }
    kps, result = parse_extract(
        raw,
        {"c1": "原文第一句原文第二句", "c2": "另一段的原文", "c3": "无关内容"},
    )
    check(len(kps) == 1, "解析出一个知识点")
    check(len(kps[0]["source"]) == 2, f"重复的 c1 被合并，只剩 {len(kps[0]['source'])} 条来源")
    check(any("重复引用" in w for w in result.warnings), "重复引用被记为警告")

    print("⑦ 知识点分类：教学案例不能和概念并列")
    raw2 = {
        "knowledge_points": [
            {
                "name": "深度学习的局限",
                "kind": "core",
                "brief": "深度学习在推理和可解释性上存在局限。",
                "learning_objective": "能说明深度学习的主要局限",
                "key_points": [{"text": "依赖大量标注数据"}, {"text": "缺乏可解释性"}],
                "source": [{"chunk_ref": "c1", "quote": "深度学习依赖大量数据"}],
            },
            {
                "name": "图像风格迁移范例",
                "kind": "supporting",
                "brief": "用风格迁移任务串联全栈知识。",
                "key_points": [],
                "source": [{"chunk_ref": "c1", "quote": "深度学习依赖大量数据"}],
            },
            {
                "name": "体现应用驱动的教学理念",
                "kind": "non_knowledge",
                "brief": "本章体现了应用驱动的教学理念。",
                "key_points": [],
                "source": [],
            },
        ]
    }
    kps2, res2 = parse_extract(
        raw2, {"c1": "深度学习依赖大量数据，并且缺乏可解释性。", "c2": "无关内容"}
    )
    check(len(kps2) == 2, f"非知识性内容被丢弃，剩 {len(kps2)} 条")
    check([k["kind"] for k in kps2] == ["core", "supporting"], f"类型判定：{[k['kind'] for k in kps2]}")
    check(bool(kps2[0].get("learning_objective")), "核心知识点带学习目标")
    check(any("非知识性" in w for w in res2.warnings), "丢弃教学活动有记录")

    print("⑧ 核心知识点没有可核验原文 → 降级为辅助材料")
    raw3 = {
        "knowledge_points": [
            {
                "name": "凭空冒出来的知识点",
                "kind": "core",
                "brief": "这是模型自己编的内容。",
                "key_points": [{"text": "要点一"}, {"text": "要点二"}],
                "source": [{"chunk_ref": "c1", "quote": "这句话在原文里根本不存在"}],
            }
        ]
    }
    kps3, res3 = parse_extract(raw3, {"c1": "深度学习依赖大量数据。"})
    check(len(kps3) == 1, "候选仍被保留")
    check(kps3[0]["kind"] == "supporting", f"降级为辅助材料：{kps3[0]['kind']}")
    check(any("对不上" in w for w in res3.warnings), "引文校验失败被记录")

    print("⑨ 简释里的数量词必须能在原文找到（抓「三次热潮两次寒冬」这类补全）")
    raw4 = {
        "knowledge_points": [
            {
                "name": "人工智能发展历史",
                "kind": "core",
                "brief": "人工智能 60 多年的发展历史几起几落，经历了三次热潮和两次寒冬。",
                "learning_objective": "能讲清三次热潮和两次寒冬",
                "key_points": [{"text": "要点一"}, {"text": "要点二"}],
                "source": [{"chunk_ref": "c1", "quote": "人工智能的发展几起几落"}],
            }
        ]
    }
    kps4, res4 = parse_extract(
        raw4, {"c1": "人工智能的发展几起几落，经历多次高潮与低谷。"}
    )
    check(len(kps4) == 1, "知识点本身保留")
    bad = [w for w in res4.warnings if "数量词" in w]
    check(bool(bad), f"识别出原文没有的数量词：{bad[0][:60] if bad else '无'}")

    print("⑩ 跨段改写型引文也要能通过（否则「困境/局限」类知识点全被误杀）")
    raw5 = {
        "knowledge_points": [
            {
                "name": "符号主义的困境",
                "kind": "core",
                "brief": "符号主义在知识获取和求解器复杂度上都遇到困难。",
                "key_points": [{"text": "难以简洁表述所有知识"}, {"text": "求解器复杂度高"}],
                "source": [
                    {
                        "chunk_ref": "c1",
                        "quote": "难以找到简洁的符号逻辑体系表述所有知识，逻辑求解器时间复杂度高",
                    }
                ],
            }
        ]
    }
    src = "符号主义面临两方面困难：一是难以找到简洁的符号逻辑体系表述所有知识；二是逻辑求解器的时间复杂度高。"
    kps5, res5 = parse_extract(raw5, {"c1": src})
    check(len(kps5) == 1, "跨段拼接的引文被接受")
    check(kps5[0]["kind"] == "core", "仍然是核心知识点，没有被降级")
    check(kps5[0]["source"], "保留了原文依据")

    print("⑪ 目标说「三次热潮两次寒冬」，内容只有一句概括 → 必须报警")
    raw6 = {
        "knowledge_points": [
            {
                "name": "人工智能发展历史",
                "kind": "core",
                "facts": ["人工智能的发展几起几落"],
                "learning_objective": "能讲清人工智能经历的三次热潮和两次寒冬",
                "brief": "人工智能的发展几起几落",
                "key_points": [{"text": "早期的高潮"}, {"text": "随后的低谷"}],
                "source": [{"chunk_ref": "c1", "quote": "人工智能的发展几起几落"}],
            }
        ]
    }
    kps6, res6 = parse_extract(raw6, {"c1": "人工智能的发展几起几落，经历多次高潮与低谷。"})
    check(len(kps6) == 1, "知识点保留")
    check(
        any("目标要讲清" in w for w in res6.warnings),
        f"提示目标与内容不匹配：{[w for w in res6.warnings if '目标要讲清' in w][:1]}",
    )

    print("⑫ 简释只是把目标复述一遍 → 必须报警")
    raw7 = {
        "knowledge_points": [
            {
                "name": "智能计算系统的层次",
                "kind": "core",
                "facts": ["系统分为应用、算法、编译、芯片四层"],
                "learning_objective": "能说明智能计算系统分为应用算法编译芯片四个层次",
                "brief": "智能计算系统分为应用算法编译芯片四个层次",
                "key_points": [{"text": "应用层"}, {"text": "算法层"}],
                "source": [{"chunk_ref": "c1", "quote": "系统分为应用、算法、编译、芯片四层"}],
            }
        ]
    }
    kps7, res7 = parse_extract(raw7, {"c1": "系统分为应用、算法、编译、芯片四层。"})
    check(
        any("几乎是把目标复述" in w for w in res7.warnings),
        f"提示简释缺少具体内容：{[w for w in res7.warnings if '复述' in w][:1]}",
    )

    print("⑬ 要点只有「第一次热潮」这种空标签 → 必须报警")
    raw8 = {
        "knowledge_points": [
            {
                "name": "人工智能发展历史",
                "kind": "core",
                "facts": ["经历三次热潮", "经历两次寒冬"],
                "learning_objective": "能讲清三次热潮和两次寒冬",
                "brief": "人工智能的发展并非一帆风顺，其间经历三次热潮与两次寒冬，每次都有其技术背景。",
                "key_points": [{"text": "第一次热潮"}, {"text": "第二次热潮"}, {"text": "第一次寒冬"}],
                "source": [{"chunk_ref": "c1", "quote": "经历三次热潮和两次寒冬"}],
            }
        ]
    }
    kps8, res8 = parse_extract(raw8, {"c1": "人工智能经历三次热潮和两次寒冬。"})
    check(
        any("只有序数" in w for w in res8.warnings),
        f"抓到空标签要点：{[w for w in res8.warnings if '只有序数' in w][:1]}",
    )
    # 注意：这条 brief 与目标字面相似度较低（加了修饰），③ 抓不到——正好说明为什么要加这道检查
    check(
        not any("复述了一遍" in w for w in res8.warnings),
        "字面复述检查确实抓不到这种改写型复述（所以才需要第 ⑤ 道）",
    )

    print("⑭ 原文小节路径要能追溯到层级（但不是知识点边界）")
    body = """1.1 人工智能

这一节介绍人工智能。

1.1.3 人工智能的发展历史

1.1.3.1 第一次热潮

第一次热潮的内容。

1.1.3.2 第二次热潮

第二次热潮的内容，末尾讲寒冬。

1.1 简述强人工智能和弱人工智能的区别。
"""
    paths = _heading_paths(body)
    texts = [p[-1] for _off, p in paths]
    check("1.1 人工智能" in texts, f"识别到一级小节：{texts}")
    deep = [p for _off, p in paths if p and p[-1].startswith("1.1.3.1")]
    check(len(deep) == 1 and len(deep[0]) == 3, f"1.1.3.1 带完整三层路径：{deep[0] if deep else None}")
    check(
        not any("简述" in t for t in texts),
        "习题行没有被误当成小节标题",
    )

    print("⑮ 同名知识点去重（模型会把同一个小节既标 core 又标 supporting）")
    raw9 = {
        "knowledge_points": [
            {
                "name": "第一次热潮",
                "kind": "supporting",
                "facts": ["1956 年达特茅斯会议"],
                "brief": "第一次热潮的概况。",
                "key_points": [{"text": "达特茅斯会议"}, {"text": "逻辑理论家"}],
                "source": [{"chunk_ref": "c1", "quote": "1956 年达特茅斯会议"}],
            },
            {
                "name": "第一次热潮",
                "kind": "core",
                "facts": ["1956 年达特茅斯会议", "逻辑理论家证明数学定理"],
                "brief": "第一次热潮的起点与代表性成果。",
                "key_points": [{"text": "达特茅斯会议"}, {"text": "逻辑理论家"}],
                "source": [{"chunk_ref": "c1", "quote": "1956 年达特茅斯会议"}],
            },
        ]
    }
    kps9, res9 = parse_extract(raw9, {"c1": "1956 年达特茅斯会议召开，会上展示了逻辑理论家。"})
    check(len(kps9) == 1, f"同名合并成一个（实际 {len(kps9)} 个）")
    check(kps9[0]["kind"] == "core", f"保留核心版本（实际 {kps9[0]['kind']}）")
    check(any("重复出现" in w for w in res9.warnings), "重复被记录")

    print("\n全部通过。")


if __name__ == "__main__":
    main()
