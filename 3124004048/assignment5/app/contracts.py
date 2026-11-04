"""模型输出的结构化契约与校验层。

三条原则：
1. 模型不生成任何数据库 ID，只能引用后端给出的短 ref（p1/p2、c1/c2）。
2. 任何校验失败都走安全回退，**绝不默认"用户已经讲清"**。
3. evidence 的"确实说过"（present）与"是否表达该要点"（aligned）分开记录。

关于宽容度（10/27 修正）：
模型的实际输出常有多余字段、ref 命名不规范、来源缺失。这些**不是语义错误**，
不该让整份结果作废。因此解析层做归一化（ref 重排、字段忽略、无效来源丢弃），
校验层只管真正的硬规则（覆盖完备性、证据可核验）。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_REF_DIGITS = re.compile(r"(\d+)")

# 复述的最小体量。
# 第一档：低于这个字数直接不调用模型——省 token，也不给模型"善意放过"的机会。
# 第二档：只用来说明"这话里到底有多少内容"，所以刻意压低，只拦明显敷衍
#        （如"平衡平衡平衡平衡"）；真正的质量把关交给"每个要点必须有独立可核验引文"，
#        而不是靠字数——26 个字的有效复述和 200 个字的废话，字数区分不了。
MIN_RECALL_CHARS = 8
MIN_CHARS_PER_POINT = 5


# ---------------------------------------------------------------- 文本工具

def normalize_text(text: str | None) -> str:
    """NFKC 归一化并移除所有空白，用于引文比对。"""
    if not text:
        return ""
    return "".join(unicodedata.normalize("NFKC", text).split())


def excerpt_is_present(user_text: str | None, excerpt: str | None) -> bool:
    """引文是否真的来自用户回答。

    注意：这是"存在性"校验，通过不代表该句表达了模型声称的含义。
    """
    if not user_text or not excerpt:
        return False
    if len(normalize_text(excerpt)) < 4:
        return False
    return normalize_text(excerpt) in normalize_text(user_text)


def normalize_ref(raw: Any, valid_refs: set[str]) -> str | None:
    """把模型写的 p1 / P1 / 1 / point1 / kp1 统一成 p1，且必须真实存在。

    归一化失败返回 None —— 说明模型没按约定引用，调用方应按"未覆盖"处理。
    """
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in valid_refs:
        return text
    m = _REF_DIGITS.search(text)
    if not m:
        return None
    candidate = f"p{int(m.group(1))}"
    return candidate if candidate in valid_refs else None


# ---------------------------------------------------------------- 结果容器

@dataclass
class CheckResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, msg: str) -> None:
        self.ok = False
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def summary(self) -> str:
        parts = list(self.errors) + [f"warn: {w}" for w in self.warnings]
        return "；".join(parts)[:500]


@dataclass
class EvidenceCheck:
    ref: str
    present: bool
    aligned: bool | None = None   # None = 未核验，不用模型的自我声明填这一格
    excerpt: str = ""             # 模型给出的引文，落库以便事后审计"为什么判过"


# ---------------------------------------------------------------- PROBE / SUMMARY 契约

class ProbeResult(BaseModel):
    """追问的结构化输出。

    target_ref / hint_level 由后端固定，模型只是原样回填——用来做**硬校验**：
    一旦模型把目标换了，这一条就作废，不会被当成合法的追问。
    """

    model_config = ConfigDict(extra="ignore")

    target_ref: str = ""
    hint_level: int = 1
    question: str = Field(min_length=4, max_length=200)
    source_evidence: str = ""
    probe_type: str = "basics"


class ProbeVerdict(BaseModel):
    """对追问回答的判定。expressed=True 但没有可核验引文时，按未表达处理（安全方向）。"""
    model_config = ConfigDict(extra="ignore")

    expressed: bool = False
    excerpt: str = ""


class SummaryResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    learned: list[str] = Field(default_factory=list)
    unclear: list[str] = Field(default_factory=list)
    next_kp_id: str | None = None


# ---------------------------------------------------------------- EXTRACT 宽容解析

def _first_str(item: dict, *keys: str) -> str:
    for k in keys:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


KIND_ALIASES = {
    "core": "core",
    "core_knowledge": "core",
    "knowledge": "core",
    "concept": "core",
    "知识点": "core",
    "supporting": "supporting",
    "supporting_material": "supporting",
    "case": "supporting",
    "example": "supporting",
    "案例": "supporting",
    "non_knowledge": "non_knowledge",
    "nonknowledge": "non_knowledge",
    "other": "non_knowledge",
    "activities": "non_knowledge",
    "非知识": "non_knowledge",
}


_OBJ_PREFIX = re.compile(r"^(?:学完|读完|通过本节)?(?:你)?(?:就)?(?:能|可以|能够)?(?:讲清|说清|说明|理解|掌握|知道)[：:，,、]?\s*")


def clean_objective(text: str | None) -> str | None:
    """去掉目标里的"学完能讲清"这类前缀。

    前端已经在它前面加了"读完你要能讲清："，模型再写一遍就变成
    "读完你要能讲清：学完能讲清为什么……"。
    """
    if not text:
        return None
    t = text.strip()
    cleaned = _OBJ_PREFIX.sub("", t).strip()
    return cleaned or t


def _kind_of(value: str) -> str:
    return KIND_ALIASES.get((value or "").strip().lower(), "core")


def quote_matches(quote: str, content: str, threshold: float = 0.6) -> bool:
    """引文是否能在原文里找到。

    不要求 100% 子串：模型摘引文时常常改标点、跨句拼接，甚至合并两段。
    严格子串会把「符号主义的困境」这类需要跨段总结的知识点全部误杀，
    最后只剩能摘出干净单句的浅层定义。所以用相似度兜住。
    """
    q = normalize_text(quote)
    c = normalize_text(content)
    if not q or not c:
        return False
    if q in c:
        return True
    if len(q) < 8:
        return False
    from difflib import SequenceMatcher

    sm = SequenceMatcher(None, q, c, autojunk=False)
    if sm.quick_ratio() < threshold:
        return False
    matched = sum(b.size for b in sm.get_matching_blocks())
    return matched / len(q) >= threshold


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?|[一二三四五六七八九十百千两]+(?=[次种个条类代年层阶])")

_CN_DIGIT = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
# 「三次热潮」「两个部分」「四大流派」这类：目标声称要讲清 N 项
_CLAIM_RE = re.compile(
    r"(\d{1,2}|[一二两三四五六七八九十])\s*(?:次|个|种|类|大|项|条|部分|阶段|层面|代|步)"
)


_SEQ_ONLY_RE = re.compile(r"^第?\s*[一二三四五六七八九十\d]+\s*(?:次|个|种|项|部分|阶段|层|代)")


def is_bare_ordinal(text: str) -> bool:
    """「第一次热潮」「第三个阶段」这种只有序数、没有具体内容的标签。"""
    t = (text or "").strip()
    return bool(_SEQ_ONLY_RE.match(t)) and len(t) < 14


def claimed_item_count(text: str) -> int:
    """从学习目标里读出"要讲清几项"。

    目标是「讲清三次热潮和两次寒冬」时，要点至少得撑得起 3 条，
    否则就是"目标说得大，内容只有一句概括"。
    """
    nums: list[int] = []
    for m in _CLAIM_RE.finditer(text or ""):
        raw = m.group(1)
        nums.append(int(raw) if raw.isdigit() else _CN_DIGIT.get(raw, 0))
    return max(nums) if nums else 0


def unsupported_numbers(text: str, content: str) -> list[str]:
    """brief / learning_objective 里出现、但原文没有的数量词。

    用来抓「三次热潮两次寒冬」这种：原文只写了几起几落，模型按通识补了数字。
    """
    src = normalize_text(content)
    out: list[str] = []
    for num in _NUMBER_RE.findall(text or ""):
        if num not in src and num not in out:
            out.append(num)
    return out


def parse_extract(raw: Any, allowed_chunks: dict[str, str]) -> tuple[list[dict[str, Any]], CheckResult]:
    """把模型输出规整成可以直接入库的结构。

    归一化（不算错误）：
    - 多余的键忽略
    - ref 按 order_no 重排成 p1..pN
    - source 里引用了不存在的 chunk_ref → 丢弃该条来源
    - 缺少 order_no → 用数组顺序

    硬错误（整条知识点丢弃）：
    - 缺 name 或 brief
    - 参考要点少于 2 条
    """
    res = CheckResult(ok=True)

    if isinstance(raw, list):
        raw = {"knowledge_points": raw}
    if not isinstance(raw, dict):
        return [], CheckResult(ok=False, errors=["输出不是对象"])

    items = raw.get("knowledge_points") or raw.get("knowledgePoints") or raw.get("points")
    if items is None:
        # 模型有时会自己发明键名（"知识点"/"result"/"chapters"…）。
        # 只有一个列表值时，就当它是知识点列表——宁可救回来，也不要让整章报废。
        lists = [v for v in raw.values() if isinstance(v, list)]
        if len(lists) == 1:
            items = lists[0]
    items = items if isinstance(items, list) else []
    if not items:
        keys = list(raw.keys())[:8]
        return [], CheckResult(ok=False, errors=[f"未返回 knowledge_points（实际字段：{keys}）"])

    # 模型自报"哪些片段没被用到"——比让它保证"都覆盖了"更诚实，也更容易核对
    unused = raw.get("unused_chunks") or raw.get("未使用片段") or []
    if isinstance(unused, list):
        used_gap = [str(u) for u in unused if str(u).strip()]
        if used_gap:
            res.warn(f"这些片段没被任何知识点用到：{used_gap}——可能有内容被漏掉")

    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            res.warn(f"第 {idx} 项不是对象，已跳过")
            continue
        name = _first_str(item, "name", "title", "知识点", "kp")
        brief = _first_str(item, "brief", "explanation", "summary", "description", "简释")
        if not name or not brief:
            res.warn(f"第 {idx} 项缺 name/brief，已跳过")
            continue

        raw_points = item.get("key_points") or item.get("keyPoints") or item.get("points") or []
        points: list[dict[str, Any]] = []
        for j, p in enumerate(raw_points if isinstance(raw_points, list) else [], start=1):
            if isinstance(p, str):
                text, must, order = p.strip(), True, j
            elif isinstance(p, dict):
                text = _first_str(p, "text", "content", "point", "要点")
                # 一律 required：不允许模型自行判断"这条不重要可以漏"。
                # 用户可以在知识点编辑界面关掉某条的 must。
                must = True
                try:
                    order = int(p.get("order_no") or p.get("orderNo") or j)
                except (TypeError, ValueError):
                    order = j
            else:
                continue
            if len(text) < 2:
                continue
            points.append({"text": text[:200], "must": must, "order": order})

        kind = _kind_of(_first_str(item, "kind", "type", "content_type"))
        objective = _first_str(item, "learning_objective", "objective", "learningObjective")

        # 先抽事实、再写目标。模型若跳过 facts，目标和内容大概率对不上
        raw_facts = item.get("facts") or item.get("事实") or []
        facts = (
            [str(f).strip() for f in raw_facts if str(f).strip()][:10] if isinstance(raw_facts, list) else []
        )
        if kind == "core" and not facts:
            res.warn(f"[{name}] 没有先列 facts，学习目标和内容可能对不上")

        # "符号主义有三个本质问题" 这种 fact 没展开，等于什么都没说
        thin_facts = [f for f in facts if _CLAIM_RE.search(f) and len(f) < 22]
        if thin_facts:
            res.warn(f"[{name}] facts 里的「{thin_facts[0][:18]}」只是概括，具体内容没展开")

        # 教学活动、教学理念评价这类内容不该进伴读流程。
        # 模型很容易把"用某个任务串起全栈知识""体现应用驱动的教学理念"当成知识点，
        # 那是在替教材设计课程，不是提取教材内容。
        if kind == "non_knowledge":
            res.warn(f"[{name}] 属于教学活动/非知识性内容，已丢弃")
            continue

        # 核心知识点必须有考察要点；辅助材料（案例、图表说明）不参与考核，可以没有
        if kind == "core" and len(points) < 2:
            res.warn(f"[{name}] 核心知识点只有 {len(points)} 条要点，已跳过")
            continue
        if len(points) > 8:
            res.warn(f"[{name}] 参考要点 {len(points)} 条，截取前 8 条")
            points = points[:8]

        points.sort(key=lambda x: x["order"])
        for k, p in enumerate(points, start=1):
            p["ref"] = f"p{k}"          # ref 一律由后端重排，不信模型的命名
            p["order_no"] = k

        # ---- 目标 ↔ 内容一致性：这是"目标要求具体内容，内容只有一句概括"的检测点
        if objective:
            if facts:
                stray = unsupported_numbers(objective, "".join(facts))
                if stray:
                    res.warn(f"[{name}] 学习目标里的 {stray} 在 facts 里找不到，可能是模型补的")
            need = claimed_item_count(objective)
            if need >= 2 and len(points) < need:
                res.warn(
                    f"[{name}] 目标要讲清 {need} 项，但只有 {len(points)} 条要点——"
                    "内容没展开，或者目标定大了"
                )
            if brief:
                from difflib import SequenceMatcher

                ratio = SequenceMatcher(None, normalize_text(brief), normalize_text(objective)).ratio()
                if ratio >= 0.75:
                    res.warn(f"[{name}] 简释几乎是把目标复述了一遍（相似度 {ratio:.0%}），缺具体内容")

            # 要点凑够了数量，但每条只是「第一次热潮」这种空标签，等于没展开
            thin = [p["text"] for p in points if is_bare_ordinal(p["text"])]
            if len(thin) >= 2:
                res.warn(
                    f"[{name}] 有 {len(thin)} 条要点只有序数没有内容（如「{thin[0][:12]}」），"
                    "原文列举的东西可能没真正提出来"
                )

        sources: list[dict[str, str]] = []
        seen_refs: set[str] = set()
        for s in item.get("source") or []:
            if not isinstance(s, dict):
                continue
            cref = _first_str(s, "chunk_ref", "chunkRef", "chunk", "ref")
            quote = _first_str(s, "quote", "text", "content")
            if cref not in allowed_chunks or not quote:
                res.warn(f"[{name}] 丢弃无效来源 {cref or '?'}")
                continue
            # 原文校验：不能只看模型有没有填 quote——它完全可以编一句听起来很像教材的话。
            # 用相似度而不是严格子串，否则跨段总结型知识点会被全部误杀。
            if not quote_matches(quote, allowed_chunks[cref]):
                res.warn(f"[{name}] 引文与原文对不上，已丢弃：{quote[:24]}")
                continue
            if cref in seen_refs:
                res.warn(f"[{name}] 重复引用 {cref}，已合并")
                continue
            seen_refs.add(cref)
            sources.append({"chunk_ref": cref, "quote": quote})

        # 简释/目标里出现、原文却没有的数量词 → 多半是模型按通识补的
        # （典型：「三次热潮两次寒冬」，而原文只写"几起几落"）
        if sources:
            bad = unsupported_numbers(f"{brief}{objective}", allowed_chunks[sources[0]["chunk_ref"]])
            if bad:
                res.warn(f"[{name}] 简释/目标里有原文没有的数量词 {bad}，可能是模型凭常识补的")

        # 原文支持度是硬门槛：没有可核验证据的候选，不许留在核心列表里
        if not sources:
            if kind == "core":
                kind = "supporting"
                res.warn(f"[{name}] 核心知识点没有可核验的原文依据，降级为辅助材料")
            else:
                res.warn(f"[{name}] 没有原文依据，已丢弃")
                continue

        out.append(
            {
                "name": name[:60],
                "brief": brief[:400],
                "order_no": idx,
                "kind": kind,
                "learning_objective": objective[:120] or None,
                "facts": facts,
                "check_question": _first_str(item, "check_question", "question", "checkQuestion") or None,
                "key_points": points,
                "source": sources,
                # 生活类比：抽取时顺手生成，用户点「我不确定」时零延迟直接可读
                "analogy": _first_str(item, "analogy", "example", "metaphor")[:300] or None,
            }
        )

    # 同名去重：模型偶尔把同一个小节既标 core 又标 supporting，
    # 章节列表里就会出现两个一模一样的按钮
    deduped: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for kp in out:
        key = normalize_text(kp["name"])
        prev = seen.get(key)
        if prev is None:
            seen[key] = kp
            deduped.append(kp)
            continue
        if kp["kind"] == "core" and prev["kind"] != "core":
            deduped[deduped.index(prev)] = kp
            seen[key] = kp
            res.warn(f"「{kp['name']}」重复出现，保留核心版本")
        else:
            res.warn(f"「{kp['name']}」重复出现，已合并")
    out = deduped

    if not out:
        res.ok = False
        res.errors.append("没有解析出可用的知识点")
    return out, res


# ---------------------------------------------------------------- EVALUATE 严格校验

OFF_TOPIC_WORDS = {"off_topic", "offtopic", "unrelated", "irrelevant", "无关"}
TOO_SHORT_WORDS = {"too_short", "tooshort", "short", "过短"}


def _relevance_of(raw: dict[str, Any]) -> str:
    """模型对"这段复述到底有没有在回答"的判断。

    这是**第三个出口**：允许模型说"没在回答"，而不是被迫在 covered / missed 里二选一。
    没有这个出口时，模型面对一段废话只能勉强归类，从而把废话判成"讲清了"。
    """
    text = str(raw.get("relevance") or raw.get("relevant") or "relevant").strip().lower()
    if text in OFF_TOPIC_WORDS:
        return "off_topic"
    if text in TOO_SHORT_WORDS:
        return "too_short"
    return "relevant"


def parse_evaluate(
    raw: Any,
    kp_key_points: list[dict[str, Any]],
    user_text: str,
) -> tuple[dict[str, Any] | None, CheckResult, list[EvidenceCheck]]:
    """校验复述判定。

    这里**不放宽**：覆盖完备性、证据可核验，是安全回退的依据。
    只对"多余字段"和"ref 写法"做归一化。
    """
    res = CheckResult(ok=True)
    if not isinstance(raw, dict):
        return None, CheckResult(ok=False, errors=["输出不是对象"]), []

    valid = {p["ref"] for p in kp_key_points}

    def norm_list(keys: tuple[str, ...]) -> list[str]:
        acc: list[str] = []
        for key in keys:
            value = raw.get(key)
            if isinstance(value, list):
                for item in value:
                    r = normalize_ref(item, valid)
                    if r and r not in acc:
                        acc.append(r)
        return acc

    covered = norm_list(("covered_refs", "covered", "coveredRefs"))
    missed = norm_list(("missed_refs", "missed", "missedRefs"))

    # 先看模型认为这段复述有没有在回答；无关 / 过短时不进入覆盖判定
    relevance = _relevance_of(raw)
    if relevance != "relevant":
        covered = []
        missed = [p["ref"] for p in kp_key_points]   # 有序，不再从 set 里取
        res.add("复述过短，不足以判断" if relevance == "too_short" else "复述与该知识点无关，不判讲清")
    elif not missed and covered:
        # 模型没给 missed 时，用未覆盖的要点补齐——保守方向，不算放宽
        missed = [p["ref"] for p in kp_key_points if p["ref"] not in covered]

    covered_set, missed_set = set(covered), set(missed)
    if covered_set & missed_set:
        res.add(f"covered 与 missed 重叠: {sorted(covered_set & missed_set)}")
    missing = valid - (covered_set | missed_set)
    if missing:
        res.add(f"要点未被归类: {sorted(missing)}")

    evidence_raw = raw.get("evidence")
    checks: list[EvidenceCheck] = []
    if isinstance(evidence_raw, list):
        for ev in evidence_raw:
            if not isinstance(ev, dict):
                continue
            ref = normalize_ref(ev.get("ref") or ev.get("point_id") or ev.get("pointId"), valid)
            excerpt = _first_str(ev, "user_excerpt", "excerpt", "quote", "evidence")
            if not ref:
                res.warn("evidence 的 ref 无法识别，已忽略该条")
                continue
            if ref not in covered_set:
                res.warn(f"evidence 引用了未覆盖的要点 {ref}")
            checks.append(
                EvidenceCheck(ref=ref, present=excerpt_is_present(user_text, excerpt), excerpt=excerpt[:200])
            )

    needs_clarification = bool(raw.get("needs_clarification") or raw.get("needsClarification") or False)
    conflict_raw = raw.get("conflict") or {}
    if isinstance(conflict_raw, dict):
        has_conflict = bool(conflict_raw.get("has_conflict") or conflict_raw.get("hasConflict") or False)
        note = _first_str(conflict_raw, "note", "reason", "detail")
    else:
        has_conflict, note = False, ""

    if not missed_set and not any(c.present for c in checks):
        res.add("判定全部覆盖但没有任何可核验的引文证据")

    # 全体覆盖的两道门槛，防止"随便输入一段话 + 一条引文"就被判讲清
    if not missed_set:
        need = MIN_RECALL_CHARS + MIN_CHARS_PER_POINT * max(1, len(covered_set))
        got = len(normalize_text(user_text))
        if got < need:
            res.add(f"判定全部覆盖，但复述只有 {got} 字（讲清 {len(covered_set)} 个要点至少要 {need} 字），证据不足")
        # 每个被判覆盖的要点，都必须有自己的可核验引文；一条引文不能替所有要点背书
        with_evidence = {c.ref for c in checks if c.present}
        if len(with_evidence) < len(covered_set):
            res.add(f"{len(covered_set) - len(with_evidence)} 个要点缺少独立的可核验引文")
    if needs_clarification and not note:
        res.add("needs_clarification 为真但未说明原因")

    parsed = {
        "relevance": relevance,
        "covered_refs": covered,
        "missed_refs": missed,
        "evidence": [c.__dict__ for c in checks],
        "needs_clarification": needs_clarification or has_conflict,
        "conflict_note": note,
    }
    return parsed, res, checks
