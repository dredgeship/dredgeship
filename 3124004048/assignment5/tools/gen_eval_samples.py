"""生成评测样本：程序定意图，模型写措辞。

    # 离线预览（规则拼接，只用于验证格式，不能用于评测）
    python -m tools.gen_eval_samples --chapter 第2章 --mode rule

    # 真实生成（需要 LLM_PROVIDER=deepseek + key）
    python -m tools.gen_eval_samples --chapter 第2章 --mode llm

产出：
    data/eval/candidates.jsonl   程序读
    data/eval/candidates.csv     人工审核

选点规则：只用 content_version = 1（未经人工调整）、core、且 must=1 要点 ≥ 3 的知识点，
避免把还没定下来的配置固化进样本。
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402

OUT_DIR = ROOT / "data" / "eval"

INTENTS = [
    # (类型, 条数)  —— 第一批：标准情况
    ("complete", 4),
    ("complete_boundary", 2),
    ("partial1", 5),
    ("partial2", 3),
    ("incorrect", 4),
    ("off_topic", 2),
]

# 第二批：专门补"真实用户会怎么说"的边界。用 --batch 2 触发。
INTENTS_BATCH2 = [
    ("vague_correct", 3),      # 含糊但意思对
    ("short_complete", 2),     # 简短但完整
    ("keyword_only", 3),       # 术语堆砌、没有解释
    ("long_no_causal", 3),     # 长篇大论但缺因果
    ("too_short", 2),          # 信息不足
    ("discursive", 3),         # 论述型知识点
]

# 测试集：20 条，覆盖和开发集相当的类型比例，但用**不重叠的知识点**。
# 生成后冻结，只看数字，不再用于调参。用 --batch 3 触发。
INTENTS_TEST = [
    ("complete", 4),
    ("vague_correct", 2),
    ("partial1", 4),
    ("partial2", 2),
    ("incorrect", 3),
    ("keyword_only", 1),
    ("off_topic", 2),
    ("too_short", 2),
]

LLM_SYSTEM = """你在扮演一个刚读完教材这一节的学生，用你自己的话讲给同学听。

必须遵守：
1. 用口语，别像背课文，不要出现"首先/其次/综上所述"这种书面连接。
2. 只讲这个知识点，不要扯别的章节。
3. 严格按要求做：要求漏掉的内容，一个字都不能提到它的意思（换个说法提到也不行）。
4. 只输出 JSON：{"response": "你的复述"}"""


def _find_chapter(conn, key: str) -> dict:
    row = db.query_one(
        conn, "SELECT * FROM chapter WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
    )
    if not row:
        raise SystemExit(f"找不到章节：{key}")
    return row


def _pick_kps(conn, chapter_id: str, limit: int) -> list[dict]:
    rows = db.query(
        conn,
        "SELECT k.id, k.name, k.brief, k.learning_objective, k.content_version, "
        "(SELECT COUNT(*) FROM key_point p WHERE p.kp_id = k.id AND p.must = 1) AS must_n "
        "FROM knowledge_point k "
        "WHERE k.chapter_id = ? AND k.kind = 'core' AND k.content_version = 1 "
        "ORDER BY k.order_no",
        (chapter_id,),
    )
    usable = [r for r in rows if int(r["must_n"] or 0) >= 3]
    return usable[:limit]


def _points(conn, kp_id: str) -> list[dict]:
    return db.query(
        conn, "SELECT ref, content, must FROM key_point WHERE kp_id = ? ORDER BY order_no", (kp_id,)
    )


def _quote(conn, kp_id: str) -> str:
    row = db.query_one(
        conn,
        "SELECT kc.quote FROM kp_chunk kc WHERE kc.kp_id = ? AND kc.quote IS NOT NULL LIMIT 1",
        (kp_id,),
    )
    return (row["quote"] if row else "") or ""


def _intent_for(kind: str, must_points: list[dict], rng: random.Random) -> dict:
    """程序决定这条样本"该覆盖什么、该漏什么"，模型只负责措辞。"""
    refs = [p["ref"] for p in must_points]
    if kind == "complete":
        return {"type": "complete", "cover": refs, "forbid": [], "brief": "完整讲清全部要点"}
    if kind == "complete_boundary":
        # 边界样本是"意思全对、但完全换了说法"，不是"说得短"。
        # 说得短 = 漏要点 = partial，不能算 complete。
        return {
            "type": "complete",
            "cover": refs,
            "forbid": [],
            "brief": "全部要点都讲到，但用词和教材完全不同（口语化/换个例子）",
        }
    if kind == "partial1":
        drop = rng.choice(must_points)
        return {
            "type": "partial",
            "cover": [r for r in refs if r != drop["ref"]],
            "forbid": [drop["ref"]],
            "drop": drop,
            "brief": f"漏掉 {drop['ref']}（{drop['content'][:20]}）",
        }
    if kind == "partial2":
        drops = rng.sample(must_points, min(2, len(must_points) - 1))
        keep = [r for r in refs if r not in {d["ref"] for d in drops}]
        return {
            "type": "partial",
            "cover": keep,
            "forbid": [d["ref"] for d in drops],
            "drop": drops[0],
            "brief": "漏掉两条要点",
        }
    if kind == "incorrect":
        bad = rng.choice(must_points)
        return {
            "type": "incorrect",
            "cover": [r for r in refs if r != bad["ref"]],
            "forbid": [],
            "wrong": bad,
            "brief": f"把 {bad['ref']} 讲错（因果颠倒或概念混淆）",
        }

    # ---- 第二批：真实表达的边界 ----
    if kind == "vague_correct":
        return {
            "type": "complete",
            "cover": refs,
            "forbid": [],
            "brief": "意思全对，但说法很含糊、不精确，像随口回忆",
        }
    if kind == "short_complete":
        return {
            "type": "complete",
            "cover": refs,
            "forbid": [],
            "brief": "两三句话讲完，很短，但要点一个不少",
        }
    if kind == "keyword_only":
        # 只念术语、不解释，等于每条要点都没真正讲到
        return {
            "type": "partial",
            "cover": [],
            "forbid": refs,
            "keyword_only": True,
            "brief": "把要点里的术语都列出来，但不解释它们之间的关系（像名词罗列）",
        }
    if kind == "long_no_causal":
        drop = rng.choice(must_points)
        return {
            "type": "partial",
            "cover": [r for r in refs if r != drop["ref"]],
            "forbid": [drop["ref"]],
            "drop": drop,
            "brief": f"讲得很长、铺垫很多，但就是没讲 {drop['ref']} 那层因果",
        }
    if kind == "too_short":
        return {
            "type": "too_short",
            "cover": [],
            "forbid": refs,
            "brief": "只说三五个字，比如「就是卷一下」这种",
        }
    if kind == "discursive":
        return {
            "type": "complete",
            "cover": refs,
            "forbid": [],
            "brief": "用自己的理解把道理讲通，像在解释给别人听",
        }
    return {"type": "off_topic", "cover": [], "forbid": refs, "brief": "答非所问"}


def _prompt_for(kp: dict, points: list[dict], intent: dict) -> str:
    by_ref = {p["ref"]: p["content"] for p in points}
    cover = "\n".join(f"- {by_ref.get(r, '')}" for r in intent["cover"]) or "（不用讲任何要点）"
    forbid = "\n".join(f"- {by_ref.get(r, '')}" for r in intent["forbid"]) or "（无）"
    extra = ""
    if intent["type"] == "incorrect":
        extra = f"\n【必须讲错的那条】{intent['wrong']['content']}\n（把它说反或说混，不要说得太离谱，像真的理解错了）"
    return (
        f"【知识点】{kp['name']}\n"
        f"【简释】{kp['brief']}\n"
        f"【必须讲到的内容】\n{cover}\n"
        f"【绝对不能提到的内容】（换个说法提到也不行）\n{forbid}\n"
        f"{extra}\n"
        f"【本条要求】{intent['brief']}\n"
        f"请写出这个学生的复述。"
    )


def _rule_response(kp: dict, points: list[dict], intent: dict) -> str:
    """离线兜底：只拼要点，生硬但结构正确。仅用于验证流程。"""
    by_ref = {p["ref"]: p["content"] for p in points}
    if intent["type"] == "off_topic":
        return f"我觉得{kp['name']}这块挺重要的，老师上课也强调过，考试应该会考。"
    parts = [by_ref[r] for r in intent["cover"] if r in by_ref]
    if not parts:
        return "这个我说不太上来。"
    if intent["type"] == "partial":
        head = "我记住的是，"
    elif intent["type"] == "incorrect":
        head = "我记得是，"
        if intent.get("wrong"):
            parts.append(intent["wrong"]["content"].rstrip("。") + "这个好像不是特别确定")
    else:
        head = ""
    return head + "；另外，".join(p.rstrip("。") for p in parts) + "。"


def _call_llm(llm, kp: dict, points: list[dict], intent: dict, retries: int = 4) -> str:
    """带退避重试。DeepSeek 高峰时段会返回 503，直接抛会把整批生成打断。"""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = llm.complete_json("eval_sample", LLM_SYSTEM, _prompt_for(kp, points, intent))
            return str((resp.data or {}).get("response", "")).strip()
        except Exception as exc:  # noqa: BLE001
            last = exc
            msg = str(exc).lower()
            retryable = "503" in msg or "busy" in msg or "timeout" in msg or "overload" in msg
            if not retryable or attempt == retries - 1:
                raise
            wait = 5 * (attempt + 1)
            print(f"    模型繁忙，{wait} 秒后第 {attempt + 2} 次尝试…")
            time.sleep(wait)
    raise last  # type: ignore[misc]


def _gen_status(kind: str, text: str) -> str:
    """先自动核验"能靠长度判断"的意图，其余留给人工看。

    intent_failed 的意思是：这条复述没有实现预设意图，不能拿它的 planned 标签当标准答案。
    """
    n = len((text or "").strip())
    if kind == "too_short":
        return "intent_ok" if n < 20 else "intent_failed"
    if kind == "short_complete":
        return "intent_ok" if n <= 200 else "intent_failed"
    if kind == "long_no_causal":
        return "intent_ok" if n >= 150 else "intent_failed"
    return "pending"


def _rough_check(sample: dict, points: list[dict]) -> list[str]:
    """规则层初筛。只提示，不改标签。"""
    problems: list[str] = []
    text = sample["student_response"]
    # 期望就是 too_short 的，短是正常的，不该报
    if len(text.strip()) < 8 and sample["expected_class"] != "too_short":
        problems.append("too_short_suspect")

    by_ref = {p["ref"]: p["content"] for p in points}
    # 被禁要点：内容前 8 个字若原样出现，多半是没漏干净
    for ref in sample["expected_missed"]:
        probe = by_ref.get(ref, "")[:8]
        if probe and probe in text:
            problems.append(f"possible_leak:{ref}")

    if sample["expected_class"] == "complete":
        # 只抓"一个要点关键词都没出现"的情况。论述型知识点的口语表达和原文措辞
        # 差得远，按比例报警会一直响，反而让人忽略真正的问题。
        hit = sum(1 for ref in sample["expected_covered"] if by_ref.get(ref, "")[:6] in text)
        if sample["expected_covered"] and hit == 0:
            problems.append("low_keyword_overlap")

    if sample["expected_class"] == "partial" and not sample["expected_missed"]:
        problems.append("label_conflict")
    if sample["expected_class"] == "complete" and sample["expected_missed"]:
        problems.append("label_conflict")
    return problems


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chapter", default="第2章")
    ap.add_argument("--mode", choices=["rule", "llm"], default="rule")
    ap.add_argument("--batch", type=int, choices=[1, 2, 3], default=1,
                    help="1=标准情况，2=真实表达边界，3=独立测试集")
    ap.add_argument("--append", action="store_true", help="追加到现有候选集，不覆盖")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261031)
    args = ap.parse_args(argv[1:])

    rng = random.Random(args.seed)
    conn = db.connect()
    chapter = _find_chapter(conn, args.chapter)
    kps = _pick_kps(conn, chapter["id"], args.limit)
    if not kps:
        raise SystemExit("没有符合条件的知识点（需要 content_version=1、core、≥3 条必须要点）")

    llm = None
    if args.mode == "llm":
        from app.llm import get_llm

        llm = get_llm()
        if llm.name == "mock":
            raise SystemExit("当前是 mock 模式，生成的复述是假的。请设置 LLM_PROVIDER=deepseek 后重跑。")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    samples: list[dict] = []
    seq = 0

    if args.append:
        prev = OUT_DIR / "candidates.jsonl"
        if prev.exists():
            for line in prev.open(encoding="utf-8"):
                if line.strip():
                    item = json.loads(line)
                    samples.append(item)
                    try:
                        seq = max(seq, int(item["sample_id"].lstrip("s")))
                    except (KeyError, ValueError):
                        pass
            print(f"追加模式：已有 {len(samples)} 条，新样本从 s{seq + 1:03d} 开始")

    intents = {1: INTENTS, 2: INTENTS_BATCH2, 3: INTENTS_TEST}[args.batch]
    for kind, count in intents:
        for i in range(count):
            kp = kps[(seq + i) % len(kps)]
            points = _points(conn, kp["id"])
            must = [p for p in points if p["must"]]
            if len(must) < 3:
                continue
            intent = _intent_for(kind, must, rng)
            seq += 1

            text = _call_llm(llm, kp, points, intent) if llm else _rule_response(kp, points, intent)
            if not text:
                continue

            sample = {
                "sample_id": f"s{seq:03d}",
                "knowledge_point_id": kp["id"],
                "knowledge_point": kp["name"],
                "kp_version": int(kp["content_version"] or 1),
                "source_excerpt": _quote(conn, kp["id"])[:200],
                # planned_* = 生成器想让它是什么；gold_* = 人工确认后的事实。
                # 两者不一致说明"这条样本没生成对"，不是"模型判错了"。
                "planned_class": intent["type"],
                "planned_missed": intent["forbid"],
                "planned_note": intent["brief"],
                "gold_class": intent["type"],
                "gold_missed": intent["forbid"],
                "generation_status": _gen_status(kind, text),
                "student_response": text,
                "expected_covered": intent["cover"],
                "expected_errors": (
                    [f"{intent['wrong']['ref']}: 讲错"] if intent["type"] == "incorrect" and intent.get("wrong") else []
                ),
                "difficulty": "boundary" if kind in ("complete_boundary", "vague_correct", "short_complete") else "normal",
                "generation_method": f"{args.mode}+rule-intent",
                "intent_kind": kind,
                "intent_note": intent["brief"],
                "review_status": "pending",
                "reviewer_note": "",
                "auto_flags": _rough_check(
                    {
                        "student_response": text,
                        "expected_class": intent["type"],
                        "expected_covered": intent["cover"],
                        "expected_missed": intent["forbid"],
                    },
                    points,
                ),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            samples.append(sample)

    prefix = "test_" if args.batch == 3 else ""
    jl = OUT_DIR / f"{prefix}candidates.jsonl"
    with jl.open("w", encoding="utf-8") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    csv_path = OUT_DIR / f"{prefix}candidates.csv"
    cols = [
        "sample_id", "knowledge_point", "planned_class", "gold_class", "generation_status",
        "student_response", "planned_missed", "gold_missed", "intent_note", "auto_flags",
        "review_status", "reviewer_note",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for s in samples:
            w.writerow([
                s["sample_id"], s["knowledge_point"],
                s.get("planned_class", s.get("expected_class", "")),
                s.get("gold_class", s.get("expected_class", "")),
                s.get("generation_status", "pending"),
                s["student_response"],
                ",".join(s.get("planned_missed") or []),
                ",".join(s.get("gold_missed") or []),
                s.get("intent_note", ""), ",".join(s.get("auto_flags") or []),
                s["review_status"], s.get("reviewer_note", ""),
            ])

    print(f"章节：{chapter['title']}｜知识点 {len(kps)} 个｜样本 {len(samples)} 条｜模式 {args.mode}")
    print(f"  {jl.relative_to(ROOT)}")
    print(f"  {csv_path.relative_to(ROOT)}")
    flagged = [s for s in samples if s.get("auto_flags")]
    if flagged:
        print(f"\n自动初筛标出 {len(flagged)} 条需要重点看（只是提示，不是判决）：")
        for s in flagged:
            cls = s.get("gold_class") or s.get("expected_class") or ""
            print(f"  {s['sample_id']} {cls:<9} {','.join(s['auto_flags'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
