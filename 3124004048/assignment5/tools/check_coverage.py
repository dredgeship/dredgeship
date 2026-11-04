"""开发期的独立完整性检查：只报告问题，**不改任何数据**。

    python -m tools.check_coverage 第1章
    python -m tools.check_coverage ch_xxxx

为什么单独做成工具而不是塞进抽取流程：
- 它只诊断、不修复，混进主流程会让"抽取"和"审查"两件事互相污染；
- 开发期手动跑，验证机制可靠到什么程度；上线后按需降频。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.llm import get_llm  # noqa: E402

SYSTEM = """你是教材知识点提取的质量审查员。只输出 JSON。

给你一章教材原文，以及系统已经提取出来的知识点。请检查下面六类问题。
**只报问题，不要重写知识点，不要给出你认为正确的版本。**

1. missing —— 原文里讲了、但没被提取出来的重要知识（把原文那句话填进 evidence）
2. over_merged —— 一个知识点把几件不相关的事合并了
3. over_split —— 同一主题被拆成多个知识点，本可以合并
4. objective_overreach —— 学习目标要求的内容，在该知识点的内容里并不存在
5. points_gap —— key_points 没有覆盖学习目标
6. vague —— 只写了概括结论，漏掉原文明确列举的具体内容（说"N 个阶段/N 个部分"却没列出来）

判断 missing 时的排除项（这些不算遗漏）：
- 已经被提取成"辅助材料"的内容（会单独列给你）；
- 章节导引、内容结构说明、目录式交代（"本章先讲…再讲…"）；
- 纯过渡句、修辞性表述。

没有问题的项返回空数组。每一条都要写 why（一句话）。

输出格式：
{"missing":[{"topic":"","evidence":"","why":""}],
 "over_merged":[{"name":"","why":""}],
 "over_split":[{"names":[],"why":""}],
 "objective_overreach":[{"name":"","why":""}],
 "points_gap":[{"name":"","why":""}],
 "vague":[{"name":"","why":""}]}"""

MAX_SRC_CHARS = 6000

SECTIONS = [
    ("missing", "① 原文有、但没提取出来的知识"),
    ("over_split", "② 同一主题被拆得太碎"),
    ("over_merged", "③ 一个知识点合并了不相关的内容"),
    ("objective_overreach", "④ 学习目标超出了知识点内容"),
    ("points_gap", "⑤ 要点没覆盖学习目标"),
    ("vague", "⑥ 只有概括结论、没列具体内容"),
]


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


def _collect(conn, chapter_id: str) -> tuple[str, list[dict], dict[str, list[str]]]:
    chunks = db.query(
        conn,
        "SELECT page_label, content FROM source_chunk WHERE chapter_id = ? ORDER BY page_index, paragraph_no",
        (chapter_id,),
    )
    source = "\n".join(f"[p{c['page_label'] or '?'}] {c['content']}" for c in chunks)[:MAX_SRC_CHARS]

    kps = db.query(
        conn,
        "SELECT id, name, brief, learning_objective, facts_json FROM knowledge_point "
        "WHERE chapter_id = ? AND kind = 'core' ORDER BY order_no",
        (chapter_id,),
    )

    name_of_id = {k["id"]: k["name"] for k in kps}
    by_kp: dict[str, list[str]] = {}
    for p in db.query(conn, "SELECT kp_id, content FROM key_point ORDER BY order_no"):
        if p["kp_id"] in name_of_id:
            by_kp.setdefault(name_of_id[p["kp_id"]], []).append(p["content"])
    return source, kps, by_kp


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m tools.check_coverage <chapter_id 或章节标题关键词>")
        return 1

    conn = db.connect()
    chapter = _find_chapter(conn, argv[1])
    source, kps, by_kp = _collect(conn, chapter["id"])
    if not kps:
        print("这一章还没有核心知识点，先抽取再检查。")
        return 1

    supporting = db.query(
        conn,
        "SELECT name FROM knowledge_point WHERE chapter_id = ? AND kind = 'supporting' ORDER BY order_no",
        (chapter["id"],),
    )
    support_block = (
        "\n\n【已提取为辅助材料（不单独考核，不算遗漏）】\n" + "、".join(s["name"] for s in supporting)
        if supporting
        else ""
    )

    blocks = []
    for k in kps:
        try:
            facts = json.loads(k["facts_json"] or "[]")
        except (TypeError, ValueError):
            facts = []
        blocks.append(
            "### " + k["name"] + "\n"
            + f"目标：{k['learning_objective'] or '(无)'}\n"
            + f"简释：{k['brief']}\n"
            + (("事实：" + " / ".join(facts) + "\n") if facts else "")
            + "要点：" + ("、".join(by_kp.get(k["name"], [])) or "(无)")
        )

    user = (
        f"【章节】{chapter['title']}\n\n"
        f"【原文（可能截断）】\n{source}\n\n"
        "【已提取的核心知识点】\n" + "\n\n".join(blocks) + support_block
    )

    llm = get_llm()
    resp = llm.complete_json("coverage_check", SYSTEM, user)
    db.insert(
        conn,
        "model_call",
        id=db.new_id("call"),
        stage="coverage_check",
        model=llm.name,
        ok=1,
        input_tokens=getattr(resp, "input_tokens", 0),
        output_tokens=getattr(resp, "output_tokens", 0),
        retries=0,
        json_invalid=0,
        latency_ms=0,
        error=None,
    )
    conn.commit()

    data = resp.data or {}
    print(f"\n章节：{chapter['title']}｜核心知识点 {len(kps)} 个｜provider={llm.name}\n" + "=" * 70)
    for key, label in SECTIONS:
        items = data.get(key) or []
        print(f"\n{label}：{len(items)} 条")
        for it in items:
            if key == "missing":
                print(f"  - {it.get('topic', '')}")
                if it.get("evidence"):
                    print(f"    原文：{str(it['evidence'])[:90]}")
            elif key == "over_split":
                print(f"  - {' + '.join(it.get('names') or [])}")
            else:
                print(f"  - {it.get('name', '')}")
            if it.get("why"):
                print(f"    原因：{it['why']}")

    total = sum(len(data.get(k) or []) for k, _ in SECTIONS)
    print("\n" + "=" * 70)
    print(f"合计 {total} 条问题。这份报告只做诊断，不修改任何数据。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
