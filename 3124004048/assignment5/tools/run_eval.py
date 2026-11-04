"""用审核通过的样本跑真实的 EVALUATE + PROBE，输出混淆矩阵与两类错误。

    # 离线验证管道（判定不准，只看流程）
    python -m tools.run_eval --mode mock

    # 真实评测
    python -m tools.run_eval

样本来源：data/eval/candidates.csv 里 review_status = approved 的行。

**不污染生产数据**：每条样本建一个临时会话，跑完立刻删干净。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, pipeline  # noqa: E402

EVAL_DIR = ROOT / "data" / "eval"

# 混淆矩阵的四个格子。too_short 单列：它对用户的含义是"没通过"，
# 但和 partial 的成因不同（一个是漏了，一个是说得太少），混在一起会看不清。
MATRIX_CLASSES = ["complete", "partial", "incorrect", "too_short"]

# "没讲清"的集合，用于算假阳性 / 假阴性
NOT_CLEAR = ("partial", "incorrect", "too_short", "off_topic")


def _load_samples(split: str = "dev") -> list[dict]:
    """JSONL 提供完整字段，CSV 提供人工审核后的结果。

    合并规则：CSV 里非空的字段覆盖 JSONL（审核时可能改过标签或复述），
    其余字段（kp_id / 版本 / 原文摘录）从 JSONL 取。
    """
    prefix = "test_" if split == "test" else ""
    jl_path = EVAL_DIR / f"{prefix}candidates.jsonl"
    csv_path = EVAL_DIR / f"{prefix}candidates.csv"
    if not jl_path.exists() or not csv_path.exists():
        raise SystemExit("找不到评测样本，先跑 tools.gen_eval_samples")

    base = {}
    for line in jl_path.open(encoding="utf-8"):
        if line.strip():
            r = json.loads(line)
            base[r["sample_id"]] = r

    out: list[dict] = []
    for r in csv.DictReader(csv_path.open(encoding="utf-8-sig")):
        if r["review_status"] != "approved":
            continue
        item = dict(base.get(r["sample_id"]) or {})
        if not item:
            continue
        # 新版列名是 gold_class / gold_missed，旧版是 expected_class / expected_missed
        gold_class = (r.get("gold_class") or r.get("expected_class") or item.get("gold_class") or "").strip()
        item["expected_class"] = gold_class or item.get("expected_class", "")

        if (r["student_response"] or "").strip():
            item["student_response"] = r["student_response"]

        gold_missed = r.get("gold_missed")
        if gold_missed is None:
            gold_missed = r.get("expected_missed") or ""
        item["expected_missed"] = [x for x in gold_missed.split(",") if x.strip()]
        item["planned_class"] = r.get("planned_class") or item.get("planned_class") or item["expected_class"]
        item["generation_status"] = r.get("generation_status") or item.get("generation_status") or "pending"
        item["reviewer_note"] = r["reviewer_note"]
        out.append(item)

    if not out:
        raise SystemExit("没有 approved 的样本，先审核")
    return out


def _kp(conn, kp_id: str) -> dict:
    row = db.query_one(conn, "SELECT * FROM knowledge_point WHERE id = ?", (kp_id,))
    if not row:
        raise SystemExit(f"知识点不存在：{kp_id}（可能重抽过了，样本已过期）")
    return row


def _cleanup(conn, session_id: str) -> None:
    for sql in (
        "DELETE FROM probe WHERE recall_attempt_id IN (SELECT id FROM recall_attempt WHERE session_id = ?)",
        "DELETE FROM recall_attempt WHERE session_id = ?",
        "DELETE FROM session_step WHERE session_id = ?",
        "DELETE FROM session_round_item WHERE session_id = ?",
        "DELETE FROM reading_session WHERE id = ?",
    ):
        conn.execute(sql, (session_id,))
    conn.commit()


def _classify(payload: dict, judge_status: str | None, has_conflict: bool) -> str:
    """把 EVALUATE 的输出映射成三分类。"""
    if payload.get("relevance") == "off_topic":
        return "off_topic"
    if payload.get("relevance") == "too_short":
        return "too_short"
    if judge_status == "degraded":
        return "degraded"
    if has_conflict:
        return "incorrect"
    if payload.get("missed_refs"):
        return "partial"
    return "complete"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["mock", "llm"], default="llm")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--replay", help="从已有 report json 重算指标，不重新调模型")
    ap.add_argument("--split", choices=["dev", "test"], default="dev", help="dev=开发集，test=独立测试集")
    args = ap.parse_args(argv[1:])

    from app.llm import get_llm

    llm = get_llm()
    if args.mode == "llm" and llm.name == "mock" and not args.replay:
        raise SystemExit("当前是 mock 模式。要真实评测请设置 LLM_PROVIDER=deepseek，或用 --mode mock 只验证管道。")

    samples = _load_samples(args.split)
    if args.limit:
        samples = samples[: args.limit]

    conn = db.connect()
    results: list[dict] = []

    if args.replay:
        # 标签改过之后不用重新烧钱：模型那次的输出是事实，只需要用新的 gold 重算
        old = json.loads(Path(args.replay).read_text(encoding="utf-8"))["results"]
        by_id = {r["sample_id"]: r for r in old}
        for s in samples:
            o = by_id.get(s["sample_id"])
            if not o:
                continue
            results.append({**o, "expected": s["expected_class"], "expected_missed": s["expected_missed"]})
        print(f"重算 {len(results)} 条（用 {Path(args.replay).name} 的模型输出 + 最新 gold 标签）")
        samples = []      # 跳过模型调用

    print(f"共 {len(samples) or len(results)} 条样本｜provider = {llm.name}\n" + "=" * 74)

    for i, s in enumerate(samples, 1):
        sid = s["sample_id"]
        kp = _kp(conn, s["knowledge_point_id"])
        ch = db.query_one(conn, "SELECT book_id FROM chapter WHERE id = ?", (kp["chapter_id"],))
        if not ch:
            print(f"{sid} 跳过：知识点没有章节")
            continue

        rec = {"sample_id": sid, "kp": kp["name"], "expected": s["expected_class"]}
        session_id = None
        try:
            # 直接调 evaluate_recall，不经过状态机：
            # build_round 只排 unread 的点，同一个知识点测第二次时 cursor 会漂移到别处，
            # 结果就是"拿 A 的复述去判 B"，全部 off_topic。
            session_id = db.new_id("evalsess")
            db.insert(
                conn,
                "reading_session",
                id=session_id,
                book_id=ch["book_id"],
                chapter_id=kp["chapter_id"],
                state="READ",
                cursor_kp_id=kp["id"],
                kp_total=1,
                kp_done=0,
                started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                updated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            conn.commit()

            result = pipeline.evaluate_recall(
                conn, session_id=session_id, kp=kp, user_text=s["student_response"], llm=llm
            )
            payload = dict(result)   # relevance / covered_refs / missed_refs / status

            attempt = db.query_one(
                conn,
                "SELECT * FROM recall_attempt WHERE session_id = ? ORDER BY rowid DESC LIMIT 1",
                (session_id,),
            )
            judge_status = attempt["judge_status"] if attempt else None
            has_conflict = bool(attempt["conflict_note"]) if attempt else False

            actual = _classify(payload, judge_status, has_conflict)

            # 判完有缺口，再看追问打不打得准
            if attempt and payload.get("missed_refs") and judge_status != "degraded":
                try:
                    pipeline.generate_probe(
                        conn,
                        session_id=session_id,
                        kp=kp,
                        attempt=attempt,
                        user_answer_before=s["student_response"],
                        probe_type="basics",
                        llm=llm,
                    )
                except Exception:  # noqa: BLE001
                    pass
            probe_row = None
            if attempt:
                probe_row = db.query_one(
                    conn,
                    "SELECT targeted_refs_json FROM probe WHERE recall_attempt_id = ? "
                    "ORDER BY depth DESC LIMIT 1",
                    (attempt["id"],),
                )

            rec.update(
                {
                    "actual": actual,
                    "judge_status": judge_status,
                    "covered": db.loads(attempt["covered_refs_json"], []) if attempt else [],
                    "missed": db.loads(attempt["missed_refs_json"], []) if attempt else [],
                    "expected_missed": list(s["expected_missed"]),
                    # 隔离方式不经过状态机，按判定结果推导"本该去哪"
                    "state_after": (
                        "PROBE" if (payload.get("missed_refs") and judge_status != "degraded") else "READ"
                    ),
                    "probe_target": (
                        (db.loads(probe_row["targeted_refs_json"], []) or [None])[0] if probe_row else None
                    ),
                    "model_raw": (attempt["model_raw"] if attempt else "")[:2000],
                    "response": s["student_response"][:120],
                }
            )
            print(f"{sid} 期望 {s['expected_class']:<9} 实际 {actual:<9} 漏 {rec['missed']}")
        except Exception as exc:  # noqa: BLE001
            rec.update({"actual": "error", "error": str(exc)[:200]})
            print(f"{sid} 出错：{exc}")
        finally:
            if session_id:
                _cleanup(conn, session_id)
        results.append(rec)

    # ---------- 指标 ----------
    main_rows = [r for r in results if r["expected"] in MATRIX_CLASSES]
    cm = {e: {a: 0 for a in MATRIX_CLASSES} for e in MATRIX_CLASSES}
    for r in main_rows:
        if r["actual"] in MATRIX_CLASSES:
            cm[r["expected"]][r["actual"]] += 1

    print("\n" + "=" * 74)
    print(f"混淆矩阵（行 = 人工标注 gold，列 = 系统判定）　n = {len(main_rows)}")
    print("=" * 74)
    print(f"{'':<11}" + "".join(f"{a:>11}" for a in MATRIX_CLASSES))
    for e in MATRIX_CLASSES:
        print(f"{e:<11}" + "".join(f"{cm[e][a]:>11}" for a in MATRIX_CLASSES))

    # 被判成矩阵外的类（off_topic / error）也要交代清楚，不能悄悄丢掉
    outside = [r for r in main_rows if r["actual"] not in MATRIX_CLASSES]
    if outside:
        print(f"\n  另有 {len(outside)} 条被判为矩阵外的类："
              + "、".join(f"{r['sample_id']}→{r['actual']}" for r in outside))

    # 二分类统计要覆盖 off_topic：它不在矩阵里，但也是"没通过"
    tp = sum(1 for r in results if r["expected"] == "complete" and r["actual"] == "complete")
    fp = sum(1 for r in results if r["expected"] in NOT_CLEAR and r["actual"] == "complete")
    fn = sum(1 for r in results if r["expected"] == "complete" and r["actual"] in NOT_CLEAR)
    tn = sum(1 for r in results if r["expected"] in NOT_CLEAR and r["actual"] in NOT_CLEAR)

    print("\n【两类错误】把「判为 complete」当作正类：")
    print(f"  假阳性 FP = {fp}　（实际没讲清，却判讲清 → 用户跳过，漏洞被永久放过）")
    print(f"  假阴性 FN = {fn}　（实际讲清了，却判没讲清 → 多追问一轮）")
    if fp + tn:
        print(f"  假阳性率 = {fp / (fp + tn):.1%}")
    if fn + tp:
        print(f"  假阴性率 = {fn / (fn + tp):.1%}")
    total = len(main_rows)
    total_bin = len([r for r in results if r["expected"] in MATRIX_CLASSES + ["off_topic"]])
    if total:
        exact = sum(cm[c][c] for c in MATRIX_CLASSES)
        print(f"  四分类准确率 = {exact / total:.1%}（{exact}/{total}）"
              f"　← 只看矩阵内的 {total} 条")
    if total_bin:
        print(f"  二分类准确率 = {(tp + tn) / total_bin:.1%}（{tp + tn}/{total_bin}）"
              f"　← 通过 / 没通过，含 off_topic")

    # 业务口径：只要不是 complete 就算"没通过"，看有没有把没通过判成通过
    not_clear_expected = [r for r in results if r["expected"] in NOT_CLEAR]
    leaked = [r for r in not_clear_expected if r["actual"] == "complete"]
    print("\n【业务口径】期望「没通过」的样本里，实际被判成「通过」的：")
    print(f"  {len(leaked)}/{len(not_clear_expected)}"
          + (f"　→ {[r['sample_id'] for r in leaked]}" if leaked else "　（没有漏放）"))

    # 要点级
    p_hit = p_tot = r_hit = r_tot = 0
    for r in results:
        if r["expected"] not in ("partial", "incorrect"):
            continue
        exp = set(r["expected_missed"])
        act = set(r["missed"])
        p_hit += len(exp & act)
        p_tot += len(act)
        r_hit += len(exp & act)
        r_tot += len(exp)
    if p_tot and r_tot:
        prec = p_hit / p_tot
        rec = r_hit / r_tot
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0
        print("\n【要点级缺口定位】（只看 partial / incorrect 样本）")
        print(f"  Precision {prec:.1%}　Recall {rec:.1%}　F1 {f1:.1%}")

    # PROBE
    probes = [r for r in results if r.get("probe_target")]
    if probes:
        hit = sum(1 for r in probes if r["probe_target"] in r["expected_missed"])
        print(f"\n【PROBE 目标命中】{hit}/{len(probes)} = {hit / len(probes):.1%}")

    # off_topic / too_short
    for special in ("off_topic", "too_short"):
        exp = [r for r in results if r["expected"] == special]
        if exp:
            ok = sum(1 for r in exp if r["actual"] == special)
            print(f"\n【{special} 检出】{ok}/{len(exp)}")

    # 失败案例
    bad = [r for r in results if r["expected"] in MATRIX_CLASSES and r["actual"] != r["expected"]]
    if bad:
        print("\n" + "=" * 74)
        print(f"判定错误的 {len(bad)} 条")
        print("=" * 74)
        for r in bad:
            print(f"\n{r['sample_id']}　期望 {r['expected']} → 实际 {r['actual']}")
            print(f"  知识点：{r['kp']}")
            print(f"  复述：{r['response']}…")
            print(f"  期望漏：{r['expected_missed']}　实际漏：{r['missed']}")
            if r.get("model_raw"):
                print(f"  模型原始输出：{r['model_raw'][:200]}")

    out = EVAL_DIR / f"report_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(
        json.dumps({"provider": llm.name, "results": results, "confusion": cm}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n明细已保存：{out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
