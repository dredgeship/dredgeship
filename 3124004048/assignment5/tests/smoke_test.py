"""接口冒烟测试（离线）：python -m tests.smoke_test"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["APP_DB"] = str(ROOT / "data" / "api_test.db")
os.environ["LLM_PROVIDER"] = "mock"
if (ROOT / "data" / "api_test.db").exists():
    (ROOT / "data" / "api_test.db").unlink()

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.server import app  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def main() -> None:
    with TestClient(app) as c:
        print("① 导入示例教材")
        r = c.post("/api/demo-book").json()
        check(r["book"]["status"] == "parsed", "书籍解析完成")
        check(len(r["chapters"]) == 2, f"识别到 {len(r['chapters'])} 个章节")
        book_id, chapter_id = r["book"]["id"], r["chapters"][0]["id"]

        print("①b 书架：上传过的书能找回来")
        shelf = c.get("/api/books").json()["books"]
        check(len(shelf) >= 1, f"书架返回 {len(shelf)} 本")
        check(all("kp_total" in b and "chapter_count" in b for b in shelf), "带章节数与学习进度")
        check(shelf[0]["title"].startswith("数据结构"), f"书名正确：{shelf[0]['title']}")

        print("② 开始会话 → 先给本轮计划")
        s = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid = s["session_id"]
        check(s["state"] == "PLAN", "先停在 PLAN，不把整章直接推给用户")
        check(len(s.get("items") or []) >= 1, f"本轮列出 {len(s.get('items') or [])} 个知识点")
        check(len(s["items"]) <= s["kp_total"], "本轮不超过全章")
        check(int(s.get("minutes") or 0) > 0, f"给出时间预期：约 {s.get('minutes')} 分钟")
        check(bool(s.get("scope_note")), "说明了本轮范围")
        check(s["items"][0]["current"] is True, "标出了从哪个知识点开始")
        check(s.get("params", {}).get("mode") == "smart", "默认按智能划分")

        print("②b 调整划分参数（5 分钟目标 + 最多 2 个）→ 应重新分组")
        rp = c.post(
            f"/api/sessions/{sid}/event",
            json={"event": "replan", "payload": {"target_minutes": 10, "max_kp": 2, "mode": "by_count"}},
        ).json()
        check(rp["state"] == "PLAN", "调整参数后仍停在 PLAN")
        check(len(rp["items"]) <= 2, f"按个数划分生效：本轮 {len(rp['items'])} 个")
        check(rp["params"]["mode"] == "by_count", "模式已切换")
        rp2 = c.post(
            f"/api/sessions/{sid}/event", json={"event": "replan", "payload": {"mode": "whole", "target_minutes": 20, "max_kp": 4}}
        ).json()
        check(len(rp2["items"]) == rp2["kp_total"], "整章一轮：本轮 = 全章")
        c.post(f"/api/sessions/{sid}/event", json={"event": "replan", "payload": {"mode": "smart", "target_minutes": 20, "max_kp": 4}})

        r = c.post(f"/api/sessions/{sid}/event", json={"event": "plan_ready", "payload": {}}).json()
        check(r["state"] == "READ", "点「开始」后进入 READ")
        check(r.get("progress", {}).get("index") == 1, "带进度 1/N")
        check(bool(r["kp"]["source"]), "知识点带原文锚点")

        print("③ 点「我不确定」→ 必须给出真实内容，而不是一句提示")
        u = c.post(f"/api/sessions/{sid}/event", json={"event": "user_unsure", "payload": {}}).json()
        sc = u.get("scaffold") or {}
        check(u["state"] == "READ", "仍停在阅读态")
        check(len((sc.get("content") or "").strip()) >= 8, "第一次：返回了实际的类比内容")
        check(bool((sc.get("relation") or "").strip()), "第一次：给出了例子与概念的对应关系")
        check(sc.get("kind") == "analogy", "第一次用的是类比")
        u = c.post(f"/api/sessions/{sid}/event", json={"event": "user_unsure", "payload": {}}).json()
        sc = u.get("scaffold") or {}
        check(sc.get("kind") == "prerequisite", "第二次：改为拆解前置概念")
        check(bool((sc.get("title") or "").strip()), "第二次：点名了一个具体的基础概念")
        check("想想" not in (sc.get("content") or ""), "内容里不出现把工作推回给用户的话")

        print("③b 连点「我不确定」：第 2 次提示后果，第 3 次有路可回")
        s6 = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid6 = s6["session_id"]
        c.post(f"/api/sessions/{sid6}/event", json={"event": "plan_ready", "payload": {}})
        a1 = c.post(f"/api/sessions/{sid6}/event", json={"event": "user_unsure", "payload": {}}).json()
        a2 = c.post(f"/api/sessions/{sid6}/event", json={"event": "user_unsure", "payload": {}}).json()
        check(a1.get("hint") is None, "第 1 次只给类比，不吓唬人")
        check(bool(a2.get("hint")), f"第 2 次说明后果：{a2.get('hint')}")
        check(
            any(x["event"] == "user_unsure" and "跳过" in x["label"] for x in a2.get("actions", [])),
            "按钮改成「先跳过这个点」，不再是含糊的「还是不懂」",
        )
        f1 = c.post(f"/api/sessions/{sid6}/event", json={"event": "user_unsure", "payload": {}}).json()
        check(f1["state"] == "FALLBACK", "第 3 次进入讲解页")
        check(
            any(x["event"] == "user_understood" for x in f1.get("actions", [])),
            "讲解页有「看懂了，让我讲一遍」的出口，不是死胡同",
        )
        back = c.post(f"/api/sessions/{sid6}/event", json={"event": "user_understood", "payload": {}}).json()
        check(back["state"] == "RECALL", f"能从讲解页回到复述（实际 {back['state']}）")

        print("④ 我懂了 → 提交复述 → 应进入 PROBE（缺要点）")
        c.post(f"/api/sessions/{sid}/event", json={"event": "user_understood", "payload": {}})
        p = c.post(
            f"/api/sessions/{sid}/event",
            json={"event": "submit_recall", "payload": {"user_text": "树越高，查找时要多走几步"}},
        ).json()
        check(p["state"] == "PROBE", "未讲清 → 追问，而不是放过")
        check(bool(p.get("missed_refs")), f"指出缺失要点 {p.get('missed_refs')}")
        check(bool(p.get("question")), "生成了追问问题")

        print("④b 同一缺口连追三层，目标不许漂移")
        s5 = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid5 = s5["session_id"]
        c.post(f"/api/sessions/{sid5}/event", json={"event": "plan_ready", "payload": {}})
        c.post(f"/api/sessions/{sid5}/event", json={"event": "user_understood", "payload": {}})
        q1 = c.post(
            f"/api/sessions/{sid5}/event",
            json={"event": "submit_recall", "payload": {"user_text": "树越高查找越慢，节点多的时候要多走几步"}},
        ).json()
        check(q1["state"] == "PROBE", "进入追问")
        target = q1.get("target_ref")
        check(target is not None, f"第 1 层靶子 = {target}")
        check(q1.get("hint_level") == 1, "第 1 层用「直接回忆」")

        q2 = c.post(
            f"/api/sessions/{sid5}/event",
            json={"event": "probe_answer", "payload": {"user_text": "这个我不太清楚"}},
        ).json()
        q3 = c.post(
            f"/api/sessions/{sid5}/event",
            json={"event": "probe_answer", "payload": {"user_text": "还是不太明白"}},
        ).json()
        check(q2.get("target_ref") == target, f"第 2 层仍是同一靶子（{q2.get('target_ref')}）")
        check(q3.get("target_ref") == target, f"第 3 层仍是同一靶子（{q3.get('target_ref')}）")
        check(q2.get("hint_level") == 2 and q3.get("hint_level") == 3, "提示层级逐层递进，不是原地打转")
        check(len({q1["question"], q2["question"], q3["question"]}) >= 2, "三层不是同一句话反复问")

        print("⑤ 回答追问 → 表达出缺口")
        p = c.post(
            f"/api/sessions/{sid}/event",
            json={"event": "probe_answer", "payload": {"user_text": "退化成链表后高度是 n，查找变成 O(n)"}},
        ).json()
        check(p["state"] == "READ", "进入下一个知识点")

        print("⑥ 非法事件应被后端拒绝")
        bad = c.post(f"/api/sessions/{sid}/event", json={"event": "probe_answer", "payload": {"user_text": "x"}})
        check(bad.status_code == 409, f"READ 状态下 probe_answer 被拒（{bad.status_code}）")

        print("⑦ 收尾：复述覆盖全部要点 → SUMMARY")
        c.post(f"/api/sessions/{sid}/event", json={"event": "user_understood", "payload": {}})
        p = c.post(
            f"/api/sessions/{sid}/event",
            json={
                "event": "submit_recall",
                "payload": {"user_text": "平衡指左右子树高度差不超过1，使树高维持在对数级别"},
            },
        ).json()
        check(p["state"] == "SUMMARY", "本章结束进入小结")
        check(len(p["kp_status"]) == 2, "小结包含全部知识点状态")

        print("⑦b 用户推翻判定 → 改回待复习")
        target_kp = p["kp_status"][0]["kp_id"]
        mr = c.post(
            f"/api/sessions/{sid}/event", json={"event": "mark_review", "payload": {"kp_id": target_kp}}
        ).json()
        check(
            any(k["kp_id"] == target_kp and k["level"] == "needs_review" for k in mr["kp_status"]),
            "用户说「判错了」后状态改回待复习",
        )

        print("⑧ 断点恢复")
        c.post(f"/api/sessions/{sid}/event", json={"event": "confirm", "payload": {}})
        st = c.get(f"/api/sessions/{sid}").json()
        check(st["state"] == "COMPLETED", "会话已完成")

        print("⑦c 一轮结束后能接着开下一轮")
        # 学习进度是章节级的、跨会话保留；先把上一段测试写进去的状态清掉，否则没有"未读"点
        from app import db as _db

        _c = _db.connect()
        _c.execute("UPDATE knowledge_point SET explain_level = 'unread' WHERE chapter_id = ?", (chapter_id,))
        _c.commit()
        _c.close()

        s4 = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid4 = s4["session_id"]
        c.post(
            f"/api/sessions/{sid4}/event",
            json={"event": "replan", "payload": {"mode": "by_count", "max_kp": 1, "target_minutes": 15}},
        )
        c.post(f"/api/sessions/{sid4}/event", json={"event": "plan_ready", "payload": {}})
        c.post(f"/api/sessions/{sid4}/event", json={"event": "user_understood", "payload": {}})
        r = c.post(
            f"/api/sessions/{sid4}/event",
            json={"event": "submit_recall", "payload": {"user_text": "平衡是左右子树高度差不超过一，让树高维持在对数级别"}},
        ).json()
        check(r["state"] == "SUMMARY", f"读完本轮最后一个点进入小结（实际 {r['state']}）")
        check(bool(r.get("next_hint")), f"小结里提示还有内容：{r.get('next_hint')}")
        nr = c.post(f"/api/sessions/{sid4}/event", json={"event": "next_round", "payload": {}}).json()
        check(nr["state"] == "PLAN", f"能开下一轮（实际 {nr['state']}）")
        check(len(nr.get("items") or []) >= 1, f"下一轮列出了 {len(nr.get('items') or [])} 个知识点")
        check(nr["round_no"] == 2, f"轮次递增到 {nr['round_no']}")
        check(
            all(i["level"] == "unread" for i in nr["items"]),
            "下一轮只包含没读过的点，不重复出现刚讲完的",
        )
        # 反复调参 + 调完再切轮次，不能撞 session_round_item 主键（(session_id, kp_id) 不含 round_no）
        for cap in (1, 2, 3, 1, 4):
            rp = c.post(
                f"/api/sessions/{sid4}/event",
                json={"event": "replan", "payload": {"mode": "by_count", "max_kp": cap, "target_minutes": 15}},
            )
            check(rp.status_code == 200, f"反复调参 max_kp={cap} 不冲突（{rp.status_code}）")
        check(
            c.post(f"/api/sessions/{sid4}/event", json={"event": "replan", "payload": {"max_kp": 2}}).json()["round_no"] == 2,
            "调参不改变轮次号",
        )

        print("⑦d 复习轮：只排「待复习」的知识点")
        _c = _db.connect()
        _c.execute(
            "UPDATE knowledge_point SET explain_level = 'needs_review' WHERE chapter_id = ? AND order_no = 1",
            (chapter_id,),
        )
        _c.commit()
        _c.close()
        rv = c.post(f"/api/sessions/{sid4}/event", json={"event": "review_round", "payload": {}}).json()
        check(rv["state"] == "PLAN", f"复习轮进入计划页（实际 {rv['state']}）")
        check(len(rv.get("items") or []) == 1, f"复习轮只排 1 个待复习点（实际 {len(rv.get('items') or [])}）")
        check(rv["items"][0]["level"] == "needs_review", "排进来的确实是待复习的点")

        print("⑨ 防护：敷衍复述不能被判通过")
        s2 = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid2 = s2["session_id"]
        c.post(f"/api/sessions/{sid2}/event", json={"event": "plan_ready", "payload": {}})
        c.post(f"/api/sessions/{sid2}/event", json={"event": "user_understood", "payload": {}})
        r1 = c.post(
            f"/api/sessions/{sid2}/event", json={"event": "submit_recall", "payload": {"user_text": "不知道"}}
        ).json()
        check(r1["state"] == "RECALL" and bool(r1.get("error")), "太短的复述在程序层被拦住，根本不会调模型")
        r2 = c.post(
            f"/api/sessions/{sid2}/event",
            json={"event": "submit_recall", "payload": {"user_text": "平衡平衡平衡平衡"}},
        ).json()
        check(r2["state"] == "PROBE", "只堆关键词、没解释 → 追问，而不是判讲清")
        check(r2.get("judge_status") == "degraded" or bool(r2.get("missed_refs")), "要么明确降级，要么指出缺失要点")
        lv = c.get(f"/api/sessions/{sid2}").json()
        check(lv["state"] == "PROBE", "没有因为敷衍复述进入下一知识点")

        s3 = c.post("/api/sessions", json={"book_id": book_id, "chapter_id": chapter_id}).json()
        sid3 = s3["session_id"]
        c.post(f"/api/sessions/{sid3}/event", json={"event": "plan_ready", "payload": {}})
        c.post(f"/api/sessions/{sid3}/event", json={"event": "user_understood", "payload": {}})
        r3 = c.post(
            f"/api/sessions/{sid3}/event",
            json={"event": "submit_recall", "payload": {"user_text": "今天天气不错，我中午吃了面条和鸡蛋"}},
        ).json()
        check(r3["state"] == "PROBE", "与知识点无关的长句同样不能判讲清")
        check(
            r3.get("judge_status") == "degraded" or "关系不大" in (r3.get("feedback") or ""),
            f"被识别为「没在回答」：{r3.get('feedback')}",
        )
        check(r3.get("target_ref") is not None, f"降级后仍有明确的追问靶子：{r3.get('target_ref')}")

        print("⑩b 重置本章进度 / 删除书籍")
        rs = c.post(f"/api/chapters/{chapter_id}/reset").json()
        check(rs["reset"] >= 1, f"重置了 {rs['reset']} 个知识点")
        chs = c.get(f"/api/books/{book_id}/chapters").json()["chapters"]
        target_ch = [x for x in chs if x["id"] == chapter_id][0]
        check(target_ch["kp_done"] == 0, "章节进度归零")

        tmp = ROOT / "data" / "_smoke_del.txt"
        tmp.write_text("第一章 临时\n\n临时内容，用于删除测试。", encoding="utf-8")
        with tmp.open("rb") as fh:
            d = c.post("/api/upload", files={"file": ("_smoke_del.txt", fh, "text/plain")}).json()
        bid = d["book"]["id"]
        check(c.delete(f"/api/books/{bid}").status_code == 200, "删除成功")
        check(all(b["id"] != bid for b in c.get("/api/books").json()["books"]), "书架里已消失")
        tmp.unlink(missing_ok=True)

        print("⑨b 编辑知识点：改名 / 改要点 / 软删除 / 恢复")
        outline = c.get(f"/api/chapters/{chapter_id}/outline").json()
        first_group = next(g for g in outline["groups"] if g["items"])
        target = first_group["items"][0]
        kp_id = target["kp_id"]
        old_points = [p["ref"] for p in target.get("points_list") or []]

        r = c.patch(f"/api/knowledge_points/{kp_id}", json={"name": "改过的名字", "brief": "改过的简释"})
        check(r.status_code == 200, f"改名成功（{r.status_code}）")
        after = c.get(f"/api/chapters/{chapter_id}/outline").json()
        hit = [i for g in after["groups"] for i in g["items"] if i["kp_id"] == kp_id][0]
        check(hit["name"] == "改过的名字", f"名称已更新：{hit['name']}")
        check(hit["brief"] == "改过的简释", "简释已更新")

        if old_points:
            ref = old_points[0]
            r = c.patch(f"/api/key_points/{kp_id}/{ref}", json={"text": "改过的要点内容"})
            check(r.status_code == 200, "改要点成功")
            kp_rows = [i for g in c.get(f"/api/chapters/{chapter_id}/outline").json()["groups"]
                       for i in g["items"] if i["kp_id"] == kp_id][0]
            same_refs = [p["ref"] for p in kp_rows.get("points_list") or []]
            check(same_refs == old_points, f"要点编号没变（{same_refs}），历史记录不会错位")

        r = c.delete(f"/api/knowledge_points/{kp_id}")
        check(r.status_code == 200, "删除成功")
        after = c.get(f"/api/chapters/{chapter_id}/outline").json()
        check(all(i["kp_id"] != kp_id for g in after["groups"] for i in g["items"]), "总览里不再出现")

        deleted = c.get(f"/api/chapters/{chapter_id}/deleted").json()["items"]
        check(any(d["id"] == kp_id for d in deleted), "「已删除」里能找到，可以恢复")

        r = c.post(f"/api/knowledge_points/{kp_id}/restore")
        check(r.status_code == 200, "恢复成功")
        after = c.get(f"/api/chapters/{chapter_id}/outline").json()
        check(any(i["kp_id"] == kp_id for g in after["groups"] for i in g["items"]), "又回到总览里")

        print("⑨c 结构导图：层级来自原文目录，知识点不重不漏")
        tree = c.get(f"/api/chapters/{chapter_id}/tree").json()

        def count_nodes(node):
            if node.get("kp_id"):
                return 1
            return sum(count_nodes(x) for x in (node.get("children") or []))

        def depth_of(node):
            if node.get("kp_id"):
                return 0
            kids = node.get("children") or []
            return 1 + max((depth_of(k) for k in kids), default=0)

        outline_now = c.get(f"/api/chapters/{chapter_id}/outline").json()
        check(
            count_nodes(tree) >= outline_now["stats"]["core"],
            f"树上 {count_nodes(tree)} 个知识点 ≥ 核心 {outline_now['stats']['core']}",
        )
        # 示例教材是纯文本、没有编号小节，所以这里只能验到"结构存在"；
        # 真实教材（带 2.4.2.1 这类小节）上手动验证过 3 层。
        check(depth_of(tree) >= 1, f"树有 {depth_of(tree)} 层")

        ids = []

        def collect(node):
            if node.get("kp_id"):
                ids.append(node["kp_id"])
            for x in node.get("children") or []:
                collect(x)

        collect(tree)
        check(len(ids) == len(set(ids)), "同一个知识点不会在树上出现两次")

        leaves = []

        def collect_leaves(node):
            if node.get("kp_id"):
                leaves.append(node)
            for x in node.get("children") or []:
                collect_leaves(x)

        collect_leaves(tree)
        check(all("clear_source" in x for x in leaves), "树上叶子带 clear_source，能区分练习确认")

        print("⑨d 变式出题：出题不泄答案、判题返回结构完整")
        kp_row = c.get(f"/api/chapters/{chapter_id}/outline").json()["groups"][0]["items"][0]
        r = c.post(f"/api/knowledge_points/{kp_row['kp_id']}/variant")
        check(r.status_code == 200, f"出题成功（{r.status_code}）")
        vq = r.json()
        check(bool(vq.get("question")), "返回了题目")
        check("answer" not in vq, "出题响应里**不含答案**（否则一眼就看到了）")

        r = c.post(f"/api/variants/{vq['id']}/answer", json={"text": "我觉得大概是十层左右，比较十次"})
        check(r.status_code == 200, "判题成功")
        res = r.json()
        check(res.get("verdict") in ("correct", "partial", "wrong", "unknown"), f"verdict 合法：{res.get('verdict')}")
        check(bool(res.get("feedback")), "给了具体反馈")
        check(bool(res.get("answer")), "判完才展示参考答案")

        print("⑨e 练习确认掌握：必须先练过，来源标为 practice")
        outline_now = c.get(f"/api/chapters/{chapter_id}/outline").json()
        pool = [i for g in outline_now["groups"] for i in g["items"]]
        kp_e = pool[-1]["kp_id"] if len(pool) > 1 else pool[0]["kp_id"]

        r = c.post(f"/api/knowledge_points/{kp_e}/confirm_mastery")
        check(r.status_code == 400, "没练过不能直接确认掌握")

        vq = c.post(f"/api/knowledge_points/{kp_e}/variant").json()
        c.post(f"/api/variants/{vq['id']}/answer", json={"text": "完全平衡的话高度约十层，最多比较十次"})
        r = c.post(f"/api/knowledge_points/{kp_e}/confirm_mastery")
        check(r.status_code == 200, "练过之后可以确认")

        _c = db.connect()
        row = db.query_one(_c, "SELECT explain_level, clear_source FROM knowledge_point WHERE id = ?", (kp_e,))
        _c.close()
        check(row["explain_level"] == "clear", "状态变成 clear")
        check(row["clear_source"] == "practice", f"来源记为 practice（实际 {row['clear_source']}）")

        print("⑩ 状态轨迹与调用统计")
        t = c.get(f"/api/sessions/{sid}/trace").json()
        check(len(t["steps"]) >= 8, f"记录 {len(t['steps'])} 步转移")
        allowed_self = {"user_unsure", "view_source", "continue_probe", "replan", "mark_review"}
        check(all(s["from_state"] != s["to_state"] or s["event"] in allowed_self
                  for s in t["steps"]), "自转移只出现在允许的事件上")
        print("     调用：", ", ".join(f"{x['stage']}x{x['n']}" for x in t["calls"]))

    print("\n全部通过。")


if __name__ == "__main__":
    main()
