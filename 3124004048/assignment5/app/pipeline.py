"""四段结构化调用：EXTRACT / EVALUATE / PROBE / SUMMARY。

统一规则：
- 模型只拿到短 ref（p1、c1），永远不生成数据库 ID。
- 每次调用记 model_call（token / 重试 / 是否非法 JSON），成本靠实测。
- 校验失败 → 安全回退：EVALUATE 宁可判 degraded，也不判 clear。
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from . import db
from .contracts import (
    CheckResult,
    ProbeResult,
    SummaryResult,
    parse_evaluate,
    parse_extract,
)
from .llm import BaseLLM, LLMError

MAX_CHUNKS_PER_BATCH = 3          # 一次看太多片段，模型只能抓主干、丢细节
MAX_CHUNK_CHARS = 1800


# ---------------------------------------------------------------- prompts

EXTRACT_SYSTEM = """你是教材内容抽取助手。只输出 JSON。

你在做的是**从教材里抽内容**，不是设计课程，也不是写教材。
下面字段的**顺序就是你的思考顺序**，请严格按此顺序生成。

1) facts：先把原文里的事实逐条摘出来（3~8 条，每条一句话）
   - **禁止概括**：不许写"有三个本质问题""经历了多个阶段""包括若干方法"。
     必须把三个问题分别写出来、每个阶段分别写出来、每个方法分别写出来。
   - 原文出现的专有名词、数字、年份、模型名、系统名（如 MYCIN、五代机计划、M-P 神经元、
     NP 完全、不可判定），只要和这个知识点有关，就必须出现在 facts 里。
   - 每条 fact 都要能在原文找到对应句子。
   - 自检：写完 facts 回头看，如果某条是"X 有几个方面"这种句式，说明你偷懒了，必须展开。

2) learning_objective：一句话说明学完能讲清什么
   - **直接写内容，不要以"学完能讲清""能说明"开头**（界面会自己加前缀）。
     写"为什么深层网络更依赖梯度稳定"，不要写"能讲清为什么……"。
   - **只能要求 facts 里已有的内容。**
   - facts 里没有"三次热潮两次寒冬"，就不许把它写进目标。

3) name：名称（≤20 字，尽量用教材原词）

4) brief：3 行以内简释，是对 facts 的概括
   - 不许出现 facts 里没有的数字、列举、年份。

5) key_points：2~5 条考察要点（ref 固定 p1、p2…；order_no 表示解释顺序）
   - 每条必须是 objective 的一个可单独验证的子项。
   - 不许把 objective 原样抄一遍当要点。
   - 列举型内容（N 个阶段 / N 个部分）尽量拆成可分别验证的要点。
   - **不要写纯调试/代码展示细节**：第几行代码、"每 N 次打印损失值"、"暂停 0.001 秒"、
     变量叫什么名字——这些答不上来不代表没理解这个知识点。
   - **但要保留有教学价值的实现条件**：用了哪个优化器、为什么冻结网络参数、
     输入尺寸为什么这么定、为什么用 detach 剥离计算图——这些是理解的一部分。

6) source：原文引用（chunk_ref 只能取给定的 c1、c2…；quote 逐字摘自该片段）
   - quote 必须是"最直接解释这个知识点的那一句或几句"，随便找一句原文充数不算。
   - 一个知识点可以用多条 source，分别对应不同段落。

7) analogy：一个具体的生活类比，点明"例子里的什么"对应"教材里的什么"

8) kind：core | supporting | non_knowledge

【抽多少】
按"原文里可以独立讲授的内容块"切，不是按主题概括。
一章通常 10~20 个知识点。宁可多抽几个，也不要把大段原文压成一个概括。
但也不要为凑数把一句话拆成两个点。

【片段上的 heading】
每个片段带一个 heading，是它在原文中的小节标题。
- 它只帮你理解结构，**不是知识点边界**：
  一个小节里可以有多个独立知识点；相邻几个小节也可能合起来讲一个主题。
- 特别注意小节末尾的短段落（例如"热潮"小节末尾讲热潮为何褪去），
  那属于这个话题的一部分，不要因为它排在末尾就漏掉。
- 同一主题分散在多个小节时（比如两次热潮各自末尾都讲了寒冬），要合起来看。

【覆盖要求】
给你的每个片段（c1、c2…）都应该至少贡献一个知识点；一个片段里有几个内容块就抽几个。
最后在 JSON 顶层用 unused_chunks 列出"你完全没用到"的片段编号，没有就写 []。

【示例】原文写着：
  "符号主义面临三个本质性问题。（1）逻辑问题：难以找到简洁的符号逻辑体系表述所有知识。
   （2）常识问题：世间的常识数不胜数，无法用逻辑表达式全部记录。
   （3）求解器问题：命题逻辑求解是 NP 完全的，谓词逻辑一般不可判定。"

  ✓ 正确：抽一个知识点「符号主义的三个本质性问题」，facts 逐条写：
      逻辑问题——难以找到简洁的符号逻辑体系表述所有知识
      常识问题——常识数量巨大，无法用逻辑表达式全部记录
      求解器问题——命题逻辑求解 NP 完全，谓词逻辑一般不可判定
    key_points 也是这三条，各自可单独验证。

  ✗ 错误：facts 只写一句"符号主义有三个本质性问题"。
    用户学完仍不知道是哪三个，等于没学。

【拆还是合】
- 原文用一句总括列举了 N 项（"分为三类：A、B、C"）时，**合成一个知识点**，
  facts 里逐项写出 A/B/C 各自的内容。拆成 N 个独立点会丢掉"总共有哪几类"这个框架。
- 只有某一项在原文里有独立成段的大篇幅展开，才把它拆出去。
- 一段里塞了几件互不相关的事，就拆开。
- **演进/历史类内容按阶段拆**：原文若按"第一次热潮……第二次热潮……"分段讲述，
  且每个阶段都有独立段落和具体事件，就按阶段各成一个知识点。
  不要把它们合成一个大而空的"XX 发展历史"——那种点最后只能写出
  "经历了三次热潮两次寒冬"，具体时间和事件全被压掉。

【不要漏掉这些】
"局限""困境""为什么需要""优缺点""适用条件""演进脉络"同样是核心知识点，
价值往往高于名词定义。不要因为原文分散在多段、摘不出干净整句就跳过——用多条 source 支撑即可。

【kind 怎么判断】
- core：概念与定义、分类与体系、原理与机制、原则与准则、发展脉络、结构与层次、优缺点与局限
- supporting：典型案例、应用场景、实验演示、图表说明、历史事件、补充说明
- non_knowledge：教学活动设计、课程组织方式、教学理念评价、教材没有的跨领域关联

判断方法：问自己"用户读完这个，要能讲清什么？"
如果答不出一个明确的知识性问题，它就不是 core。
像"用某个任务串联若干章节的内容""体现某种教学理念"——这是教学活动描述，不是知识点。
案例、范例、演示即使内容很丰富，kind 也只能是 supporting，不能和概念并列。

【硬性规则】
1. 不得编造 chunk_ref；quote 必须逐字来自该片段，程序会做原文比对，对不上直接作废。
2. brief / learning_objective / key_points 只能依据原文，**不许写教材没讲的内容**。
3. 不要输出任何数据库 ID。
4. 只输出 JSON，键名必须与下面完全一致。

【输出格式】（键名与顺序都必须一致）
{"knowledge_points":[
  {"facts":["原文里的第一条事实","第二条事实"],
   "learning_objective":"学完能讲清……",
   "name":"","brief":"",
   "key_points":[{"ref":"p1","text":"","order_no":1,"must":true}],
   "source":[{"chunk_ref":"c1","quote":"原文里的连续片段"}],
   "analogy":"","kind":"core","order_no":1,"check_question":""}
],
 "unused_chunks":[]}"""

EVALUATE_SYSTEM = """你是复述评估器。只输出 JSON。

先判断 relevance，再判断覆盖。

第一步：relevance —— 这段复述到底有没有在回答这个知识点
- "relevant"：用户在尝试解释它
- "off_topic"：与知识点无关、答非所问、纯敷衍（"不知道""随便""嗯""1234"）
- "too_short"：只是几个词或一句口号，没有任何展开

当 relevance 不是 "relevant" 时：
- covered_refs 必须为空数组，missed_refs 列出全部 ref
- 不要勉强寻找"看起来像"的对应关系

第二步：covered / missed
1. 措辞不同但含义一致 → 算覆盖。
2. 只出现术语、没有说明关系/条件/因果 → 不算覆盖。
3. 不确定是否表达清楚 → 归入 missed（宁可多问一句，不要漏判）。
4. 只有用户真的用自己的话解释了某个要点，才能把该 ref 放进 covered_refs。
5. 自相矛盾或与教材原文冲突 → needs_clarification=true，并在 conflict.note 写明。

输出格式：
{"relevance":"relevant","covered_refs":[],"missed_refs":[],"evidence":[{"ref":"p1","user_excerpt":""}],"needs_clarification":false,"conflict":{"has_conflict":false,"note":""}}

硬性规则：
1. covered_refs 与 missed_refs 必须恰好覆盖全部给定 ref，不得重叠、不得遗漏。
2. user_excerpt 必须逐字摘自用户复述中的连续片段，不得改写、不得拼接句子。
3. 只输出 JSON。"""

PROBE_SYSTEM = """你是伴读导师。用户复述时漏掉了一个要点，你要**只针对这一个要点**追问他。

铁律：
1. 考察目标只能是你收到的【必须补上的要点】，**不允许换成知识点里的其他概念**。
   知识点名字里提到的其他东西（流派、分类、相关技术）一律不许出现在问题里，
   除非它们就在【必须补上的要点】里。
2. 问题必须能由【教材原文】支撑。source_evidence 从【教材原文】里逐字摘一句。
3. 不要引入教材没要求的新知识，不要问"你觉得/你了解过 XX 吗"这类发散问题。
4. 不要给答案，不要说"标准答案是"。
5. 按给定【提示层级】问，不要自己升级或降级。
6. 不要重复【已问过的问题】的角度。

只输出 JSON：
{"target_ref":"","hint_level":1,"question":"","source_evidence":""}"""

HINT_LEVELS = {
    1: "第一层·直接回忆：只问「这个要点是什么」，不给线索，让用户自己回忆",
    2: "第二层·提供线索：给一个方向性提示（它和什么有关），但答案仍要用户自己说出来",
    3: "第三层·具体引导：把问题拆得更小，从一个更具体、更小的切口引到该要点",
}

# 模型不听话时的兜底问题：机械，但**目标一定正确**
FALLBACK_QUESTIONS = {
    1: "回到原文：{point}——你能用自己的话说说这部分吗？",
    2: "提示一下，和「{point}」有关。你能想到什么？",
    3: "我们拆小一点：{point}，这里的核心是什么？",
}

SUMMARY_SYSTEM = """你是伴读助手。只输出 JSON。

根据本轮的学习记录，输出：
{"learned":["本轮确实讲清的内容"],"unclear":["本轮尚未讲清的内容"],"next_kp_id":null}

规则：
1. learned 只写用户真的用自己的话讲出来的内容。
2. unclear 只写经过追问仍未讲清的内容。
3. 只输出 JSON。"""


# ---------------------------------------------------------------- 调用日志

def log_call(
    conn,
    *,
    stage: str,
    session_id: str | None,
    ok: bool,
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    retries: int = 0,
    json_invalid: int = 0,
    latency_ms: int = 0,
    error: str | None = None,
) -> None:
    db.insert(
        conn,
        "model_call",
        id=db.new_id("call"),
        session_id=session_id,
        stage=stage,
        model=model,
        ok=1 if ok else 0,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        retries=retries,
        json_invalid=json_invalid,
        latency_ms=latency_ms,
        error=error,
    )
    conn.commit()


def _call_with_retry(conn, llm: BaseLLM, stage: str, system: str, user: str, session_id: str | None):
    """调用一次，失败重试一次。返回 (data, retries, json_invalid, error)。"""
    last_error = None
    for attempt in range(2):
        started = time.time()
        json_invalid = 0
        try:
            resp = llm.complete_json(stage, system, user)
            log_call(
                conn,
                stage=stage,
                session_id=session_id,
                ok=True,
                model=resp.model,
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                retries=attempt,
                latency_ms=int((time.time() - started) * 1000),
            )
            return resp.data, attempt, 0, None
        except LLMError as exc:
            last_error = str(exc)
            json_invalid = 1 if "JSON" in last_error else 0
            log_call(
                conn,
                stage=stage,
                session_id=session_id,
                ok=False,
                retries=attempt,
                json_invalid=json_invalid,
                latency_ms=int((time.time() - started) * 1000),
                error=last_error,
            )
    return None, 1, 1, last_error


# ---------------------------------------------------------------- EXTRACT

# 抽取进度（按章节记在内存里，供前端轮询）。进程重启即清空，够用。
_EXTRACT_PROGRESS: dict[str, dict[str, Any]] = {}
EXTRACT_WORKERS = 4          # 并发调用数：再高容易被限流


def extract_progress(chapter_id: str) -> dict[str, Any]:
    return _EXTRACT_PROGRESS.get(chapter_id) or {"done": 0, "total": 0, "running": False}


def _extract_batch(llm: BaseLLM, batch: list[dict[str, Any]]) -> dict[str, Any]:
    """只调模型，不碰数据库——这一步是并发跑的。"""
    payload = []
    for i, c in enumerate(batch):
        path = db.loads(c.get("heading_path") or "[]", [])
        payload.append(
            {
                "chunk_ref": f"c{i + 1}",
                "page_index": c["page_index"],
                # 原文小节标题：帮模型理解结构，但**不是知识点边界**
                "heading": path[-1] if path else "",
                "content": c["content"][:MAX_CHUNK_CHARS],
            }
        )
    user = (
        "【原文片段】\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n\n请抽取知识点。"
    )

    last_error = ""
    for _ in range(2):          # 模型偶尔吐坏 JSON，重试一次通常就好
        try:
            resp = llm.complete_json("extract", EXTRACT_SYSTEM, user)
            return {
                "data": resp.data,
                "model": resp.model,
                "in": resp.input_tokens,
                "out": resp.output_tokens,
            }
        except LLMError as exc:
            last_error = str(exc)
    return {"error": last_error or "模型调用失败"}


def _make_batches(chunks: list[dict[str, Any]], max_n: int = MAX_CHUNKS_PER_BATCH) -> list[list[dict[str, Any]]]:
    """按原文小节切批：同一小节的片段尽量放一起，不从小节中间断开。

    小节只是"上下文边界"，不是知识点边界——一个小节可以出多个知识点，
    相邻小节也可以由模型合并成一个主题。
    """
    sections: list[tuple[str, list[dict[str, Any]]]] = []
    for c in chunks:
        key = c.get("heading_path") or ""
        if sections and sections[-1][0] == key:
            sections[-1][1].append(c)
        else:
            sections.append((key, [c]))

    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for _key, group in sections:
        # 小节本身也可能很长（几十个片段），part 保证不会一次塞爆上下文
        for i in range(0, len(group), max_n):
            part = group[i : i + max_n]
            if cur and len(cur) + len(part) > max_n:
                batches.append(cur)
                cur = []
            cur.extend(part)
            if len(cur) >= max_n:
                batches.append(cur)
                cur = []
    if cur:
        batches.append(cur)
    return batches


def extract_chapter(conn, book_id: str, chapter_id: str, llm: BaseLLM) -> list[str]:
    """按片段分批抽取一章的知识点，汇总后固化为知识点 + 参考要点 + 原文关联。

    返回新建的 knowledge_point.id 列表（按 order_no 排序）。
    """
    chunks = db.query(
        conn,
        "SELECT id, content, page_index, page_label, heading_path FROM source_chunk "
        "WHERE chapter_id = ? ORDER BY paragraph_no",
        (chapter_id,),
    )
    if not chunks:
        return []

    # 若该章已抽取过，直接返回（避免重复计费）
    existing = db.query(
        conn,
        "SELECT id FROM knowledge_point WHERE chapter_id = ? ORDER BY order_no",
        (chapter_id,),
    )
    if existing:
        _EXTRACT_PROGRESS[chapter_id] = {"done": 0, "total": 0, "running": False}
        return [r["id"] for r in existing]

    created: list[str] = []
    order_base = 0

    batches = _make_batches(chunks)
    _EXTRACT_PROGRESS[chapter_id] = {"done": 0, "total": len(batches), "running": True}

    # 先并发把模型调完（这一步是瓶颈：一批 10~30 秒，36 批串行要十几分钟），
    # 再串行解析入库——SQLite 同一个连接不能多线程写。
    raw_results: list[Any] = [None] * len(batches)
    with ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as pool:
        future_to_idx = {}
        for i, batch in enumerate(batches):
            future_to_idx[pool.submit(_extract_batch, llm, batch)] = i

        for fut in as_completed(future_to_idx):
            idx = future_to_idx[fut]
            try:
                raw_results[idx] = fut.result()
            except Exception as exc:  # noqa: BLE001
                raw_results[idx] = {"error": str(exc)}
            _EXTRACT_PROGRESS[chapter_id]["done"] = sum(
                1 for r in raw_results if r is not None
            )

    for batch, raw in zip(batches, raw_results):
        ref_map = {f"c{i + 1}": c["id"] for i, c in enumerate(batch)}
        # 给模型看的内容 = 校验引文时用的内容，两边必须一致
        content_map = {f"c{i + 1}": c["content"][:MAX_CHUNK_CHARS] for i, c in enumerate(batch)}

        if not raw or raw.get("error"):
            log_call(
                conn,
                stage="extract",
                session_id=None,
                ok=False,
                error=str((raw or {}).get("error") or "空结果")[:300],
            )
            continue

        log_call(
            conn,
            stage="extract",
            session_id=None,
            ok=True,
            model=raw.get("model"),
            input_tokens=int(raw.get("in") or 0),
            output_tokens=int(raw.get("out") or 0),
        )
        kps, check = parse_extract(raw.get("data") or {}, content_map)
        if not check.ok or check.warnings:
            # 归一化/拒绝原因必须落库，否则"没抽到知识点"无从排查
            log_call(conn, stage="extract_check", session_id=None, ok=check.ok, error=check.summary())
        if not kps:
            continue

        for kp in kps:
            # 跨批次去重：相邻两批可能把同一个小节各抽一次（单批内的去重在 parse_extract 里做）
            dup = db.query_one(
                conn,
                "SELECT id, kind, facts_json FROM knowledge_point WHERE chapter_id = ? AND name = ?",
                (chapter_id, kp["name"]),
            )
            if dup:
                # 合并而不是覆盖：两批各自的 facts、要点、证据都要留下，
                # 否则去重的同时会把有效内容一起丢掉
                old_facts = db.loads(dup["facts_json"] or "[]", [])
                merged_facts = list(dict.fromkeys(list(old_facts) + list(kp.get("facts") or [])))

                meta: dict[str, Any] = {"facts_json": db.dumps(merged_facts[:14])}
                if kp.get("kind") == "core" and dup["kind"] != "core":
                    meta["kind"] = "core"
                    meta["learning_objective"] = kp.get("learning_objective")
                db.update(conn, "knowledge_point", dup["id"], **meta)

                have = {
                    p["content"]
                    for p in db.query(conn, "SELECT content FROM key_point WHERE kp_id = ?", (dup["id"],))
                }
                order = len(have)
                for p in kp["key_points"]:
                    if p["text"] in have:
                        continue
                    order += 1
                    db.insert(
                        conn,
                        "key_point",
                        id=f"{dup['id']}#p{order}",
                        kp_id=dup["id"],
                        ref=f"p{order}",
                        content=p["text"],
                        must=1 if p["must"] else 0,
                        order_no=order,
                    )

                for s in kp["source"]:
                    chunk_id = ref_map.get(s["chunk_ref"])
                    if not chunk_id:
                        continue
                    if db.query_one(
                        conn, "SELECT 1 AS x FROM kp_chunk WHERE kp_id = ? AND chunk_id = ?", (dup["id"], chunk_id)
                    ):
                        continue
                    db.insert(
                        conn, "kp_chunk", kp_id=dup["id"], chunk_id=chunk_id, is_primary=1, quote=s.get("quote")
                    )

                log_call(
                    conn,
                    stage="extract_check",
                    session_id=None,
                    ok=True,
                    error=f"「{kp['name']}」跨批次合并：facts {len(old_facts)}→{len(merged_facts)}，"
                    f"要点 {order}",
                )
                continue

            # 主题：取来源小节的**父级**标题，用于导航分组。
            # 取父级而不是自身，是因为知识点已经对应到最细小节（2.4.2.1），
            # 主题应该是它所属的那一节（2.4.2 激活函数）。
            topic = None
            if kp.get("source"):
                first_chunk = ref_map.get(kp["source"][0]["chunk_ref"])
                if first_chunk:
                    row = db.query_one(conn, "SELECT heading_path FROM source_chunk WHERE id = ?", (first_chunk,))
                    path = db.loads((row or {}).get("heading_path") or "[]", [])
                    if len(path) >= 2:
                        topic = path[-2]
                    elif path:
                        topic = path[-1]

            order_base += 1
            kp_id = db.new_id("kp")
            db.insert(
                conn,
                "knowledge_point",
                id=kp_id,
                book_id=book_id,
                chapter_id=chapter_id,
                name=kp["name"],
                brief=kp["brief"],
                check_question=kp["check_question"],
                kind=kp.get("kind", "core"),
                learning_objective=kp.get("learning_objective"),
                facts_json=db.dumps(kp.get("facts") or []),
                topic=topic,
                order_no=order_base,
            )
            # 参考要点：ref 已由后端归一为 p1..pN，长 ID 在这里拼
            for p in kp["key_points"]:
                db.insert(
                    conn,
                    "key_point",
                    id=f"{kp_id}#{p['ref']}",
                    kp_id=kp_id,
                    ref=p["ref"],
                    order_no=p["order_no"],
                    content=p["text"],
                    must=1 if p["must"] else 0,
                )
            # 原文关联：chunk_ref → 真实 chunk_id（只接受后端给过的引用）
            primary_chunk = None
            seen_chunks: set[str] = set()
            for s in kp["source"]:
                chunk_id = ref_map.get(s["chunk_ref"])
                if not chunk_id or chunk_id in seen_chunks:
                    continue          # 防御：解析层已去重，这里再挡一次唯一约束
                seen_chunks.add(chunk_id)
                primary_chunk = primary_chunk or chunk_id
                db.insert(
                    conn,
                    "kp_chunk",
                    kp_id=kp_id,
                    chunk_id=chunk_id,
                    is_primary=1,
                    quote=s.get("quote"),   # 存下模型摘的那一句，溯源才有意义
                )
            # 类比随抽取一起生成：用户点「我不确定」时零延迟，不用等模型
            if kp.get("analogy"):
                db.insert(
                    conn,
                    "kp_hint",
                    id=db.new_id("hint"),
                    kp_id=kp_id,
                    kind="analogy",
                    content=kp["analogy"],
                    cite_chunk_id=primary_chunk,
                )
            created.append(kp_id)

    conn.commit()
    _EXTRACT_PROGRESS[chapter_id] = {"done": len(batches), "total": len(batches), "running": False}
    return created


# ---------------------------------------------------------------- EVALUATE

def evaluate_recall(
    conn,
    *,
    session_id: str,
    kp: dict[str, Any],
    user_text: str,
    llm: BaseLLM,
    correction_used: bool = False,
) -> dict[str, Any]:
    """评估用户复述。

    返回：
      {"status": "ok"|"degraded", "covered_refs": [...], "missed_refs": [...],
       "needs_clarification": bool, "conflict_note": str, "evidence": [...]}

    注意：本函数**不写 explain_level**，它只用于路由。
    """
    key_points = db.query(
        conn,
        "SELECT ref, content, must, order_no FROM key_point WHERE kp_id = ? ORDER BY order_no",
        (kp["id"],),
    )
    if not key_points:
        return _degraded_attempt(conn, session_id, kp["id"], user_text, "该知识点没有参考要点", correction_used)

    sources = db.query(
        conn,
        "SELECT c.content FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
        "WHERE kc.kp_id = ? LIMIT 3",
        (kp["id"],),
    )
    user = (
        f"【知识点】{kp['name']}\n"
        f"【简释】{kp['brief']}\n"
        "【参考要点】\n"
        + json.dumps(
            [{"ref": p["ref"], "content": p["content"]} for p in key_points],
            ensure_ascii=False,
            indent=2,
        )
        + "\n【教材原文】（节选）\n"
        + "\n".join(s["content"][:600] for s in sources)
        + f"\n【用户复述】\n{user_text}\n\n请逐条判定。"
    )

    data, retries, _, error = _call_with_retry(conn, llm, "evaluate", EVALUATE_SYSTEM, user, session_id)
    all_refs = [p["ref"] for p in key_points]
    if data is None:
        return _degraded_attempt(
            conn, session_id, kp["id"], user_text, f"模型调用失败: {error}", correction_used, missed_refs=all_refs
        )

    parsed, check, checks = parse_evaluate(data, key_points, user_text)
    if parsed is None or not check.ok:
        return _degraded_attempt(
            conn,
            session_id,
            kp["id"],
            user_text,
            check.summary() or "校验失败",
            correction_used,
            raw=json.dumps(data, ensure_ascii=False),
            # 保留 relevance：降级也要让上层知道"是没回答"还是"答得不全"
            relevance=(parsed or {}).get("relevance", "unknown"),
            # 降级时把所有要点都当作缺口。留空会让追问完全失去靶子
            missed_refs=(parsed or {}).get("missed_refs") or all_refs,
        )

    attempt_id = db.new_id("recall")
    db.insert(
        conn,
        "recall_attempt",
        id=attempt_id,
        session_id=session_id,
        kp_id=kp["id"],
        user_text=user_text,
        covered_refs_json=db.dumps(parsed["covered_refs"]),
        missed_refs_json=db.dumps(parsed["missed_refs"]),
        evidence_json=db.dumps([c.__dict__ for c in checks]),
        evidence_present_ok=1 if checks and all(c.present for c in checks) else 0,
        evidence_aligned=None,
        needs_clarification=1 if parsed["needs_clarification"] else 0,
        conflict_note=parsed["conflict_note"] or None,
        judge_status="retry_ok" if retries else "ok",
        correction_used=1 if correction_used else 0,
        model_raw=json.dumps(data, ensure_ascii=False),
    )
    conn.commit()
    return {
        "status": "ok",
        "attempt_id": attempt_id,
        "relevance": parsed.get("relevance", "relevant"),
        "covered_refs": parsed["covered_refs"],
        "missed_refs": parsed["missed_refs"],
        "needs_clarification": parsed["needs_clarification"],
        "conflict_note": parsed["conflict_note"],
        "evidence": [c.__dict__ for c in checks],
        "warnings": check.warnings,
    }


def _degraded_attempt(
    conn,
    session_id,
    kp_id,
    user_text,
    reason: str,
    correction_used: bool,
    raw: str | None = None,
    relevance: str = "unknown",
    missed_refs: list[str] | None = None,
) -> dict:
    """安全回退：不判 clear，转为澄清追问。

    missed_refs 不能留空——否则下一轮追问拿不到目标要点，模型会问出用户从没提过的概念。
    """
    attempt_id = db.new_id("recall")
    pending = list(missed_refs or [])
    db.insert(
        conn,
        "recall_attempt",
        id=attempt_id,
        session_id=session_id,
        kp_id=kp_id,
        user_text=user_text,
        covered_refs_json="[]",
        missed_refs_json=db.dumps(pending),
        evidence_json="[]",
        evidence_present_ok=0,
        needs_clarification=1,
        conflict_note=f"判定失败：{reason}"[:300],
        judge_status="degraded",
        correction_used=1 if correction_used else 0,
        model_raw=raw,
    )
    conn.commit()
    return {
        "status": "degraded",
        "attempt_id": attempt_id,
        "relevance": relevance,
        "covered_refs": [],
        "missed_refs": pending,
        "needs_clarification": True,
        "conflict_note": reason,
        "evidence": [],
    }


# ---------------------------------------------------------------- PROBE

def pick_target_ref(missed_refs: list[str], key_points: list[dict[str, Any]]) -> str | None:
    """挑一个缺口来追问。

    两条规则：
    1. 只追核心要点（must=1）——补充要点问三轮会把用户逼疯，也问不出深度；
    2. 在核心要点里挑"解释顺序最靠前"的：先补基础，再补进阶。
    """
    order = {p["ref"]: p["order_no"] for p in key_points}
    must = {p["ref"]: bool(p.get("must")) for p in key_points}
    candidates = [r for r in missed_refs if r in order]
    if not candidates:
        return None
    core = [r for r in candidates if must.get(r)]
    pool = core or candidates
    return min(pool, key=lambda r: order[r])


def generate_probe(
    conn,
    *,
    session_id: str,
    kp: dict[str, Any],
    attempt: dict[str, Any],
    user_answer_before: str,
    probe_type: str,
    llm: BaseLLM,
) -> dict[str, Any]:
    key_points = db.query(
        conn,
        "SELECT ref, content, order_no, must FROM key_point WHERE kp_id = ? ORDER BY order_no",
        (kp["id"],),
    )
    target = pick_target_ref(attempt.get("missed_refs") or [], key_points)
    if target:
        target_text = next((p["content"] for p in key_points if p["ref"] == target), "")
    else:
        # 没有明确缺口（判定降级时很常见）：退回知识点自带的理解检查问题。
        # 拿"核心概念的含义"这种占位符去问，模型只能自由发挥，于是问出用户从没提过的概念。
        target_text = kp.get("check_question") or (key_points[0]["content"] if key_points else "")

    asked = db.query(
        conn,
        "SELECT question FROM probe WHERE recall_attempt_id = ? ORDER BY depth",
        (attempt["attempt_id"],),
    )
    # 提示层级由程序定：第 1 次直接回忆，第 2 次给线索，第 3 次拆小。
    # 让模型自己决定层级，它就会一路发散出去。
    level = min(3, len(asked) + 1)

    src_text, _ = _src_text(conn, kp["id"], limit=2)
    asked_block = ""
    if asked:
        asked_block = (
            "【已问过的问题】（换角度，不要换个说法重复）\n"
            + "\n".join(f"- {a['question']}" for a in asked)
            + "\n"
        )

    user = (
        f"【知识点】{kp['name']}\n"
        f"【教材原文】（问题只能依据这里，不许引入原文没有的概念）\n{src_text[:1200]}\n"
        f"【用户复述】{user_answer_before[:500]}\n"
        f"【必须补上的要点】（本次追问的唯一目标，不许换成知识点里的别的东西）\n"
        f"  [{target or '?'}] {target_text}\n"
        f"【提示层级】{HINT_LEVELS[level]}\n"
        f"{asked_block}"
        f"\n请只针对上面那一个要点提问。"
        f'target_ref 必须原样填 "{target or ""}"，hint_level 必须填 {level}，'
        f"source_evidence 必须从【教材原文】逐字摘一句。"
    )

    parsed: ProbeResult | None = None
    last_error = ""
    for _ in range(2):
        data, _, _, error = _call_with_retry(conn, llm, "probe", PROBE_SYSTEM, user, session_id)
        if data is None:
            last_error = str(error)
            continue
        try:
            cand = ProbeResult.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            last_error = f"schema: {exc}"
            continue
        # 硬校验：目标必须是我们指定的那个，并且要有教材依据。
        # 不采信模型自己说的"我很切题"，只认它回填的 target_ref。
        if target and (cand.target_ref or "").strip() != target:
            last_error = f"目标漂移（拿到 {cand.target_ref or '空'}，期望 {target}）"
            log_call(conn, stage="probe_check", session_id=session_id, ok=False, error=last_error)
            continue
        if not cand.source_evidence.strip():
            last_error = "缺少教材依据"
            log_call(conn, stage="probe_check", session_id=session_id, ok=False, error=last_error)
            continue
        parsed = cand
        break

    depth = db.query_one(
        conn, "SELECT COUNT(*) AS n FROM probe WHERE recall_attempt_id = ?", (attempt["attempt_id"],)
    )["n"]

    if parsed is None:
        # 兜底：问题机械，但考察目标一定正确——比一个跑偏的"聪明问题"有用
        question = FALLBACK_QUESTIONS[level].format(point=target_text[:36])
        degraded = True
    else:
        question = parsed.question
        degraded = False

    db.insert(
        conn,
        "probe",
        id=db.new_id("probe"),
        recall_attempt_id=attempt["attempt_id"],
        kp_id=kp["id"],
        depth=depth + 1,
        probe_type=probe_type,
        question=question,
        targeted_refs_json=db.dumps([target] if target else []),
    )
    conn.commit()
    return {
        "question": question,
        "probe_type": probe_type,
        "target_ref": target,
        "target_text": target_text,
        "hint_level": level,
        "degraded": degraded,
        "error": last_error or None,
    }


# ---------------------------------------------------------------- 脚手架：真正"换一种讲法"

ANALOGY_SYSTEM = """你是伴读导师。用户读完简释后仍表示不理解，需要你**直接给出**一个新的理解入口。

只输出 JSON：{"analogy":"","relation":""}

要求：
1. analogy：一个具体、可想象的生活场景（排队、查字典、快递分拣、书架取书这类），2~3 句。
   不要空泛比喻（禁止"就像一座山""像一棵大树"这种没有信息量的说法）。
2. relation：一句话点明"例子里的 A 对应教材里的 B"，必须建立可检验的对应关系。
3. 不要重复简释，不要给结论式定义。
4. 禁止说"你可以试着想想""自己去体会"这类把工作推回给用户的话。
5. 只输出 JSON。"""

PREREQ_SYSTEM = """你是伴读导师。用户对当前知识点仍不理解，需要你**直接讲清一个前置概念**。

只输出 JSON：{"concept":"","explain":"","relation":""}

要求：
1. concept：一个具体的基础概念名，不超过 12 字，不要给一串概念。
2. explain：3 句以内，用大白话把这个概念本身讲明白，不要提当前知识点。
3. relation：一句话说明这个概念为什么是当前知识点的前提。
4. 只讲一个概念。不要展开成知识树，不要列多个前置知识。
5. 禁止把"去找前置知识"作为建议抛回给用户。
6. 只输出 JSON。"""


def _src_text(conn, kp_id: str, limit: int = 3) -> tuple[str, str | None]:
    """给模型当上下文用的原文：要相对完整，所以用 chunk 内容。"""
    rows = db.query(
        conn,
        "SELECT c.id, c.content FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
        "WHERE kc.kp_id = ? LIMIT ?",
        (kp_id, limit),
    )
    text = "\n".join(r["content"][:500] for r in rows)
    return text, (rows[0]["id"] if rows else None)


def src_quotes(conn, kp_id: str, limit: int = 3) -> list[dict[str, Any]]:
    """给用户看的原文锚点：优先用模型摘的那一句。

    直接回吐整块 chunk 会让溯源变成「贴一大段和这个知识点无关的原文」——
    用户看到的是神经元、感知机、1957 年，而知识点是「人工智能发展历史」。
    """
    rows = db.query(
        conn,
        "SELECT kc.quote, c.content, c.page_index, c.page_label FROM kp_chunk kc "
        "JOIN source_chunk c ON c.id = kc.chunk_id WHERE kc.kp_id = ? ORDER BY kc.rowid LIMIT ?",
        (kp_id, limit),
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        quote = (r["quote"] or "").strip()
        text = quote if quote else r["content"][:260]
        out.append(
            {
                "page_index": r["page_index"],
                "page_label": r["page_label"],
                "text": text,
                "quoted": bool(quote),
            }
        )
    return out


def get_or_build_hint(conn, *, kp: dict[str, Any], kind: str, llm: BaseLLM, session_id: str | None = None) -> dict[str, Any]:
    """取「我不确定」时要展示的内容。

    kind='analogy'：优先用抽取时预生成的那条（零延迟）；没有就现场生成。
    kind='prerequisite'：现场生成——因为它取决于用户具体卡在哪里。

    模型不可用时也要给得出东西，绝不返回一句"你自己想想"。
    """
    kind = "prerequisite" if kind == "prerequisite" else "analogy"
    row = db.query_one(
        conn,
        "SELECT * FROM kp_hint WHERE kp_id = ? AND kind = ? ORDER BY created_at DESC LIMIT 1",
        (kp["id"], kind),
    )
    if row and row["content"]:
        return {
            "kind": kind,
            "title": row["title"],
            "content": row["content"],
            "relation": row["relation"],
            "cached": True,
            "degraded": False,
        }

    src_text, cite_id = _src_text(conn, kp["id"])
    system = ANALOGY_SYSTEM if kind == "analogy" else PREREQ_SYSTEM
    user = (
        f"【知识点】{kp['name']}\n【简释】{kp['brief']}\n"
        f"【教材原文】（节选）\n{src_text}\n\n请输出 JSON。"
    )
    data, _, _, error = _call_with_retry(conn, llm, f"hint_{kind}", system, user, session_id)
    if not isinstance(data, dict):
        return _degraded_hint(conn, kp, f"生成失败: {error}")

    content = str(
        data.get("analogy") or data.get("explain") or data.get("content") or data.get("text") or ""
    ).strip()
    relation = str(data.get("relation") or data.get("mapping") or "").strip()
    title = str(data.get("concept") or data.get("title") or "").strip() or None
    if len(content) < 8:
        return _degraded_hint(conn, kp, "生成内容过短")

    db.insert(
        conn,
        "kp_hint",
        id=db.new_id("hint"),
        kp_id=kp["id"],
        kind=kind,
        title=title,
        content=content[:800],
        relation=relation[:300] or None,
        cite_chunk_id=cite_id,
    )
    conn.commit()
    return {
        "kind": kind,
        "title": title,
        "content": content,
        "relation": relation,
        "cached": False,
        "degraded": False,
    }


def _degraded_hint(conn, kp: dict[str, Any], reason: str) -> dict[str, Any]:
    """降级：直接用教材原文。原文本身就是最可靠的一种"换讲法"。"""
    src_text, cite_id = _src_text(conn, kp["id"], limit=1)
    return {
        "kind": "explain",
        "title": "先看教材原文",
        "content": src_text[:500] or kp["brief"],
        "relation": None,
        "cached": False,
        "degraded": True,
        "error": reason,
    }


# ---------------------------------------------------------------- PROBE 回答判定

JUDGE_PROBE_SYSTEM = """你是复述评估器。只输出 JSON。

判断用户的这次回答，是否表达了给定的那**一个**参考要点。

输出：{"expressed": true, "excerpt": "逐字摘自用户回答的连续片段"}

规则：
1. 只判断"参考要点"里那一条，不要因为回答里提到了别的相关内容就算通过。
2. 措辞不同但含义一致、或能与【教材原文】对应上 → expressed=true（允许等价表达）。
3. 只出现术语、没有说明关系/条件/因果 → expressed=false。
4. 不确定 → expressed=false（宁可继续问，不要放过）。
5. excerpt 必须逐字来自用户回答，不得改写。
6. 只输出 JSON。"""


def judge_probe_answer(
    conn, *, kp: dict[str, Any], target_ref: str | None, answer: str, llm: BaseLLM, session_id: str
) -> dict[str, Any]:
    """判定追问回答是否表达了目标要点。

    expressed=true 但引文无法核验时，一律降为 false（安全方向）。
    """
    if not target_ref:
        return {"expressed": False, "excerpt": "", "reason": "没有待补的要点"}

    from .contracts import normalize_text

    if len(normalize_text(answer)) < 6:
        return {"expressed": False, "excerpt": "", "reason": "回答过短，按未表达处理"}

    point = db.query_one(conn, "SELECT content FROM key_point WHERE kp_id = ? AND ref = ?", (kp["id"], target_ref))
    if not point:
        return {"expressed": False, "excerpt": "", "reason": "目标要点不存在"}

    src_text, _ = _src_text(conn, kp["id"], limit=1)
    user = (
        f"【知识点】{kp['name']}\n"
        f"【教材原文】{src_text[:600]}\n"
        f"【参考要点】{point['content']}\n"
        f"【用户回答】{answer}\n\n"
        "请只判断这一次回答有没有表达上面那一个要点。措辞不同但含义一致、或能把教材原文对应上，都算表达。"
    )
    data, _, _, error = _call_with_retry(conn, llm, "judge", JUDGE_PROBE_SYSTEM, user, session_id)
    if data is None:
        return {"expressed": False, "excerpt": "", "reason": f"判定失败: {error}"}

    try:
        from .contracts import ProbeVerdict, excerpt_is_present

        parsed = ProbeVerdict.model_validate(data)
    except Exception:  # noqa: BLE001
        return {"expressed": False, "excerpt": "", "reason": "verdict schema 校验失败"}

    verified = excerpt_is_present(answer, parsed.excerpt)
    if parsed.expressed and not verified:
        return {"expressed": False, "excerpt": parsed.excerpt, "reason": "引文无法核验，按未表达处理"}
    return {"expressed": bool(parsed.expressed), "excerpt": parsed.excerpt, "reason": ""}


# ---------------------------------------------------------------- SUMMARY

def build_summary(conn, session_id: str, llm: BaseLLM) -> dict[str, Any]:
    session = db.query_one(conn, "SELECT * FROM reading_session WHERE id = ?", (session_id,))
    if not session:
        raise ValueError("会话不存在")
    steps = db.query(
        conn,
        "SELECT kp_id, event, payload_json FROM session_step WHERE session_id = ? ORDER BY seq",
        (session_id,),
    )
    kps = db.query(
        conn,
        "SELECT id, name, explain_level FROM knowledge_point WHERE chapter_id = ? ORDER BY order_no",
        (session["chapter_id"],),
    )
    user = (
        "【本轮知识点与状态】\n"
        + json.dumps(
            [{"id": k["id"], "name": k["name"], "level": k["explain_level"]} for k in kps],
            ensure_ascii=False,
        )
        + "\n【步骤】\n"
        + json.dumps([{"kp_id": s["kp_id"], "event": s["event"]} for s in steps], ensure_ascii=False)
        + "\n请生成本轮小结。"
    )
    data, _, _, error = _call_with_retry(conn, llm, "summary", SUMMARY_SYSTEM, user, session_id)
    if data is None:
        return {"learned": [], "unclear": [], "next_kp_id": None, "degraded": True, "error": error}
    try:
        parsed = SummaryResult.model_validate(data)
    except Exception:  # noqa: BLE001
        return {"learned": [], "unclear": [], "next_kp_id": None, "degraded": True}
    return {
        "learned": parsed.learned,
        "unclear": parsed.unclear,
        "next_kp_id": parsed.next_kp_id,
        "degraded": False,
    }

# ---------------------------------------------------------------- 变式出题
# 独立模块，不参与 READ/RECALL/EVALUATE/PROBE 主流程。

VARIANT_SYSTEM = """你在给一个刚学完这个概念的学生出一道**变式题**。

目标不是让他背原文，而是看他能不能把方法用到新情况上。

题型三选一：
- numeric   把原文里的数值、规模换掉，让他用同样的方法重新算
- condition 换一个前提条件，问"这种情况下会怎样、为什么"
- reverse   给结论问原因，或给现象问机制

硬性要求：
1. 必须能从他学过的事实推出来，不能需要课外知识。
2. 不要问"是什么"，答案不能是原文里的某一句话。
3. 题目要具体，给出必要的数值或条件，不要"请谈谈你的理解"这种。
4. 判断对错的标准要写清楚（2~4 条）。

只输出 JSON：
{"question": "...", "answer": "...", "vtype": "numeric|condition|reverse"}"""

JUDGE_SYSTEM = """你在批改一道变式题。

判断学生的回答和参考答案是否等价。注意：
- 措辞不同但意思对 → correct
- 只说对一部分，或漏了关键推理 → partial
- 说错了，或者答非所问 → wrong

feedback 要具体：对在哪、错在哪、补什么。
不要写"回答得不错""继续努力"这种空话。

只输出 JSON：
{"verdict": "correct|partial|wrong", "feedback": "..."}"""

APPEAL_SYSTEM = """你是判定复核员。学生复述后，系统判他"遗漏了一个考察要点"，但他申诉说其实讲到了。

请**只针对这一个要点**，重新判断这段复述到底有没有覆盖它。

判断标准：
- 措辞不同但含义一致 → 算覆盖（covered=true）
- 只出现术语、没说清关系/条件/因果 → 不算覆盖
- 拿不准 → 宁可维持原判（covered=false），不要轻易翻案

只输出 JSON：
{"covered": true|false, "reason": "一句话说明"}"""


def generate_variant(conn, kp: dict, llm: BaseLLM, target_ref: str | None = None) -> dict[str, Any]:
    """针对一个知识点（或某个具体考察要点）出一道变式题。不把答案返回给前端。

    target_ref 传 p1/p2 时，只围绕该要点出题——用于复述遗漏后的定向补救。
    """
    points = db.query(
        conn, "SELECT ref, content FROM key_point WHERE kp_id = ? ORDER BY order_no", (kp["id"],)
    )
    facts = db.loads(kp.get("facts_json") or "[]", [])
    target = None
    if target_ref:
        target = next((p for p in points if p["ref"] == target_ref), None)

    if target:
        user = (
            f"【知识点】{kp['name']}\n"
            f"【这次只考察这一个要点】{target['content']}\n"
            f"【他学过的事实】\n" + "\n".join(f"- {f}" for f in facts[:8]) + "\n\n"
            "请**只围绕上面这个要点**出一道变式题，不要牵扯其他要点。"
        )
    else:
        user = (
            f"【知识点】{kp['name']}\n"
            f"【学生要能讲清】{kp.get('learning_objective') or kp.get('brief') or ''}\n"
            f"【他学过的事实】\n" + "\n".join(f"- {f}" for f in facts[:10]) + "\n\n"
            f"【已经考过的要点】\n" + "\n".join(f"- {p['content']}" for p in points) + "\n\n"
            "请出这一道变式题。"
        )
    data, _, _, error = _call_with_retry(conn, llm, "variant_generate", VARIANT_SYSTEM, user, None)
    if not data:
        raise ValueError(error or "变式题生成失败")

    question = str(data.get("question") or "").strip()
    answer = str(data.get("answer") or "").strip()
    if len(question) < 8 or len(answer) < 4:
        raise ValueError("模型没给出有效题目，换个知识点试试")

    vid = db.new_id("vq")
    db.insert(
        conn,
        "variant_question",
        id=vid,
        kp_id=kp["id"],
        question=question[:500],
        answer=answer[:800],
        vtype=str(data.get("vtype") or "")[:20],
        target_ref=(target["ref"] if target else None),
    )
    conn.commit()
    return {"id": vid, "question": question[:500], "vtype": data.get("vtype"), "kp_name": kp["name"]}


def judge_variant(conn, question_id: str, user_answer: str, llm: BaseLLM) -> dict[str, Any]:
    """判变式题。答错把知识点退回待复习——这是唯一会改动学习状态的地方。"""
    q = db.query_one(conn, "SELECT * FROM variant_question WHERE id = ?", (question_id,))
    if not q:
        raise ValueError("题目不存在")

    user = (
        f"【题目】{q['question']}\n\n"
        f"【参考答案】{q['answer']}\n\n"
        f"【学生回答】{user_answer[:1500]}\n\n"
        "请判断他答得对不对。"
    )
    data, _, _, error = _call_with_retry(conn, llm, "variant_judge", JUDGE_SYSTEM, user, None)
    if not data:
        # 判不出来不惩罚学生，也不改学习状态
        return {"verdict": "unknown", "feedback": error or "这次没判出来，不算你错", "answer": q["answer"]}

    verdict = str(data.get("verdict") or "wrong").strip()
    if verdict not in ("correct", "partial", "wrong"):
        verdict = "wrong"
    feedback = str(data.get("feedback") or "").strip()

    db.insert(
        conn,
        "variant_attempt",
        id=db.new_id("va"),
        question_id=question_id,
        user_answer=user_answer[:2000],
        verdict=verdict,
        feedback=feedback[:600],
    )
    # 练习答错**不改 explain_level**：练习和复述是两类证据，权限不同。
    # 只有复述验证能推翻掌握结论，练习失败只记录在这里（variant_attempt）。
    conn.commit()

    cur = db.query_one(conn, "SELECT explain_level, clear_source FROM knowledge_point WHERE id = ?", (q["kp_id"],))
    return {
        "verdict": verdict,
        "feedback": feedback[:600],
        "answer": q["answer"],
        "kp_id": q["kp_id"],
        "level": (cur["explain_level"] if cur else None),
        "clear_source": (cur["clear_source"] if cur else None),
    }


def appeal_recall(conn, attempt_id: str, target_ref: str, note: str | None, llm: BaseLLM) -> dict[str, Any]:
    """学生申诉某条遗漏要点「其实讲到了」。只针对这一条复核，不重判全部。

    复核通过（covered=true）→ 把该 ref 从 missed 移到 covered，appeal_verdict='overturned'。
    复核失败 / 维持原判 → appeal_verdict='pending' / 'upheld'。
    """
    att = db.query_one(conn, "SELECT * FROM recall_attempt WHERE id = ?", (attempt_id,))
    if not att:
        raise ValueError("判定记录不存在")

    point = db.query_one(
        conn, "SELECT content FROM key_point WHERE kp_id = ? AND ref = ?", (att["kp_id"], target_ref)
    )
    if not point:
        raise ValueError("这个要点不存在")

    missed = db.loads(att["missed_refs_json"], [])
    covered = db.loads(att["covered_refs_json"], [])
    if target_ref not in missed:
        raise ValueError("这个要点不在遗漏列表里，不需要申诉")

    user = (
        f"【考察要点】{point['content']}\n"
        f"【学生复述】{att['user_text']}\n"
        f"【学生申诉说明】{note or '我其实讲到了'}\n\n"
        "请复核：这段复述到底有没有覆盖这个要点？"
    )
    data, _, _, error = _call_with_retry(conn, llm, "appeal", APPEAL_SYSTEM, user, None)
    if not data:
        db.update(conn, "recall_attempt", attempt_id, appealed=1, appeal_reason=note, appeal_verdict="pending")
        conn.commit()
        return {"verdict": "pending", "covered": False, "reason": "这次复核没成功，先维持原判"}

    covered_flag = bool(data.get("covered"))
    reason = str(data.get("reason") or "").strip()
    verdict = "overturned" if covered_flag else "upheld"

    updates: dict[str, Any] = {"appealed": 1, "appeal_reason": note, "appeal_verdict": verdict}
    if covered_flag:
        updates["missed_refs_json"] = db.dumps([r for r in missed if r != target_ref])
        updates["covered_refs_json"] = db.dumps(covered + [target_ref])
    db.update(conn, "recall_attempt", attempt_id, **updates)
    conn.commit()
    return {"verdict": verdict, "covered": covered_flag, "reason": reason[:300]}


CORRECT_SYSTEM = """你是语音转写纠错助手。下面这段文字是学生复述某个知识点时的语音转写结果。

语音识别可能把术语或近音字认错（例如「步长」认成「不长」，「卷积」认成「卷鸡」）。
请根据上下文，把明显的错字纠正成正确的专业术语和通顺表达。

规则：
1. 只纠正明显的同音字 / 近音字错误，不润色、不改写、不增删内容
2. 拿不准的地方保持原样，不要瞎猜
3. 保留原有的段落和标点结构

只输出 JSON：{"text": "纠正后的完整文本"}"""


def correct_transcript(conn, text: str, llm: BaseLLM) -> dict[str, Any]:
    """用大模型纠正语音转写的近音字错误。失败时返回原文，不阻塞主流程。"""
    if not text or not text.strip():
        return {"text": text}
    data, _, _, error = _call_with_retry(conn, llm, "asr_correct", CORRECT_SYSTEM, text.strip(), None)
    if not data or not str(data.get("text") or "").strip():
        return {"text": text}
    return {"text": str(data["text"]).strip()}
