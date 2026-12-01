"""极简评估页：用真实输入贯通 EVALUATE / PROBE / 落库。

启动：
    uvicorn app.server:app --reload --port 8000
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager

from pathlib import Path

import sqlite3
import traceback

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import db, ingest, pipeline, planning
from . import progress as learning
from .contracts import clean_objective
from . import session as sess
from .llm import LLMError, get_llm
from .statemachine import TransitionError

from .sample import DEMO_TEXT


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="书脉 · 伴读评估台", lifespan=lifespan)
llm = get_llm()


class ImportReq(BaseModel):
    path: str
    title: str | None = None


class StartReq(BaseModel):
    book_id: str
    chapter_id: str
    start_kp_id: str | None = None      # 从章节总览页点「从这一节开始学」时传


class EventReq(BaseModel):
    event: str
    payload: dict | None = None


@app.post("/api/demo-book")
def demo_book(refresh: bool = False):
    from pathlib import Path

    conn = db.connect()
    try:
        # 幂等：示例书只建一份，否则反复点会堆出一堆重复的 book
        if not refresh:
            existing = db.query_one(
                conn, "SELECT id FROM book WHERE title = ? AND status = 'parsed' ORDER BY created_at DESC LIMIT 1",
                ("数据结构（示例教材）",),
            )
            if existing:
                return _book_payload(conn, existing["id"])

        path = Path(__file__).resolve().parent.parent / "data" / "demo_book.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEMO_TEXT, encoding="utf-8")
        book_id = ingest.import_book(conn, path, "数据结构（示例教材）")
        return _book_payload(conn, book_id)
    finally:
        conn.close()


# 教材 epub 常常 100MB+，但体积几乎全是插图；我们只取文字，所以限制放宽到 200MB
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "data" / "uploads"


@app.post("/api/upload")
async def upload(file: UploadFile = File(...), title: str = Form("")):
    """接收用户上传的教材，解析成章节与原文片段。

    只处理用户自己的本地文件；上传后原文只用于切片，发给模型的仅是检索到的片段。
    """
    name = file.filename or "book"
    suffix = Path(name).suffix.lower().lstrip(".")
    allowed = ", ".join(sorted(ingest.SUPPORTED))
    if suffix not in ingest.SUPPORTED:
        raise HTTPException(400, f"不支持的格式：.{suffix}（支持 {allowed}）")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPLOAD_DIR / f"{db.new_id('up')}.{suffix}"
    size = 0
    try:
        with dest.open("wb") as fh:
            while True:
                chunk = await file.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(400, "文件超过 200MB，请拆分后再传")
                fh.write(chunk)
        if size == 0:
            raise HTTPException(400, "文件是空的")
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise

    conn = db.connect()
    try:
        book_id = ingest.import_book(conn, dest, (title or "").strip() or Path(name).stem)
        return _book_payload(conn, book_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.post("/api/import")
def import_book(req: ImportReq):
    conn = db.connect()
    try:
        book_id = ingest.import_book(conn, req.path, req.title)
        return _book_payload(conn, book_id)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


def _book_payload(conn, book_id: str) -> dict:
    book = db.query_one(conn, "SELECT * FROM book WHERE id = ?", (book_id,))
    chapters = db.query(
        conn,
        "SELECT id, title, level, parent_id, order_no, page_start, page_end FROM chapter "
        "WHERE book_id = ? ORDER BY order_no",
        (book_id,),
    )
    for ch in chapters:
        ch["kind"] = ingest.chapter_kind(ch["title"])
        n = db.query_one(
            conn, "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ?", (ch["id"],)
        )["n"]
        ch["chunk_count"] = int(n)
        n_kp = db.query_one(
            conn, "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ?", (ch["id"],)
        )["n"]
        n_done = db.query_one(
            conn,
            "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ? AND explain_level != 'unread'",
            (ch["id"],),
        )["n"]
        ch["kp_total"] = int(n_kp)
        ch["kp_done"] = int(n_done)
    return {"book": book, "chapters": chapters}


@app.get("/api/books")
def list_books():
    """书架：上传过的书不用重新传，关掉页面也还在。"""
    conn = db.connect()
    try:
        rows = db.query(
            conn,
            "SELECT b.id, b.title, b.format, b.status, b.page_count, b.created_at, "
            "(SELECT COUNT(*) FROM chapter c WHERE c.book_id = b.id AND c.parent_id IS NULL) AS chapter_count, "
            "(SELECT COUNT(*) FROM knowledge_point k WHERE k.book_id = b.id AND k.kind = 'core') AS kp_total, "
            "(SELECT COUNT(*) FROM knowledge_point k WHERE k.book_id = b.id AND k.kind = 'core' "
            " AND k.explain_level != 'unread') AS kp_done "
            "FROM book b WHERE b.status = 'parsed' ORDER BY b.created_at DESC",
        )
        return {"books": rows}
    finally:
        conn.close()


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str):
    conn = db.connect()
    try:
        book = db.query_one(conn, "SELECT * FROM book WHERE id = ?", (book_id,))
        if not book:
            raise HTTPException(404, "书不存在")
        db.query(conn, "DELETE FROM book WHERE id = ?", (book_id,))
        conn.commit()
        # 顺手清掉落盘的原文件，失败的不管（可能被占用）
        try:
            (UPLOAD_DIR / Path(book["rel_path"]).name).unlink(missing_ok=True)
            (Path(__file__).resolve().parent.parent / "data" / book["rel_path"]).unlink(missing_ok=True)
        except OSError:
            pass
        return {"deleted": book_id}
    finally:
        conn.close()


@app.post("/api/chapters/{chapter_id}/reset")
def reset_chapter(chapter_id: str):
    """把一章的学习进度清回未读，方便重刷。"""
    conn = db.connect()
    try:
        chapter = db.query_one(conn, "SELECT * FROM chapter WHERE id = ?", (chapter_id,))
        if not chapter:
            raise HTTPException(404, "章节不存在")
        conn.execute(
            "UPDATE knowledge_point SET explain_level = 'unread' WHERE chapter_id = ?", (chapter_id,)
        )
        conn.execute(
            "DELETE FROM session_round_item WHERE session_id IN "
            "(SELECT id FROM reading_session WHERE chapter_id = ?)",
            (chapter_id,),
        )
        conn.commit()
        n = db.query_one(
            conn, "SELECT COUNT(*) AS n FROM knowledge_point WHERE chapter_id = ?", (chapter_id,)
        )["n"]
        return {"chapter_id": chapter_id, "reset": int(n)}
    finally:
        conn.close()


class KpEditReq(BaseModel):
    name: str | None = None
    brief: str | None = None
    learning_objective: str | None = None


class KeyPointEditReq(BaseModel):
    text: str | None = None
    must: bool | None = None


class KeyPointAddReq(BaseModel):
    text: str
    must: bool = True


def _bump_version(conn, kp_id: str) -> int:
    """考察配置变了就 +1。评测样本靠这个判断自己是否过期。"""
    conn.execute(
        "UPDATE knowledge_point SET content_version = content_version + 1 WHERE id = ?", (kp_id,)
    )
    row = db.query_one(conn, "SELECT content_version FROM knowledge_point WHERE id = ?", (kp_id,))
    return int(row["content_version"]) if row else 1


@app.patch("/api/knowledge_points/{kp_id}")
def edit_knowledge_point(kp_id: str, req: KpEditReq):
    """改知识点本身。只动能改的字段，facts / 证据 / ID 都不动。"""
    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT * FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")

        fields: dict[str, str] = {}
        if req.name is not None:
            name = req.name.strip()
            if not name:
                raise HTTPException(400, "名称不能为空")
            fields["name"] = name[:60]
        if req.brief is not None:
            fields["brief"] = req.brief.strip()[:400]
        if req.learning_objective is not None:
            fields["learning_objective"] = req.learning_objective.strip()[:200] or None

        if not fields:
            raise HTTPException(400, "没有要修改的内容")

        db.update(conn, "knowledge_point", kp_id, **fields)
        ver = _bump_version(conn, kp_id)   # 名称/简释/目标都进 EVALUATE，算配置变更
        conn.commit()
        return {"ok": True, "kp_id": kp_id, "version": ver}
    finally:
        conn.close()


@app.patch("/api/key_points/{kp_id}/{ref}")
def edit_key_point(kp_id: str, ref: str, req: KeyPointEditReq):
    """改要点的文字或 must。

    **ref 不可变**：历史 recall_attempt 存的就是 p1/p2 这类 ref，
    换掉 ref 会让旧记录指向一个不存在的要点。
    """
    conn = db.connect()
    try:
        row = db.query_one(conn, "SELECT id FROM key_point WHERE kp_id = ? AND ref = ?", (kp_id, ref))
        if not row:
            raise HTTPException(404, "要点不存在")

        sets: list[str] = []
        params: list = []
        if req.text is not None:
            text = req.text.strip()
            if len(text) < 2:
                raise HTTPException(400, "要点太短")
            sets.append("content = ?")
            params.append(text[:200])
        if req.must is not None:
            sets.append("must = ?")
            params.append(1 if req.must else 0)
        if not sets:
            raise HTTPException(400, "没有要修改的内容")

        params.extend([kp_id, ref])
        conn.execute(f"UPDATE key_point SET {', '.join(sets)} WHERE kp_id = ? AND ref = ?", params)
        ver = _bump_version(conn, kp_id)
        conn.commit()
        return {"ok": True, "kp_id": kp_id, "ref": ref, "version": ver}
    finally:
        conn.close()


@app.delete("/api/key_points/{kp_id}/{ref}")
def delete_key_point(kp_id: str, ref: str):
    """删一条要点。至少保留一条，否则这个知识点没法判定了。"""
    conn = db.connect()
    try:
        row = db.query_one(conn, "SELECT id FROM key_point WHERE kp_id = ? AND ref = ?", (kp_id, ref))
        if not row:
            raise HTTPException(404, "要点不存在")
        total = db.query_one(conn, "SELECT COUNT(*) AS n FROM key_point WHERE kp_id = ?", (kp_id,))["n"]
        if int(total) <= 1:
            raise HTTPException(400, "至少要保留一条考察要点")

        conn.execute("DELETE FROM key_point WHERE kp_id = ? AND ref = ?", (kp_id, ref))
        ver = _bump_version(conn, kp_id)
        conn.commit()
        return {"ok": True, "deleted": ref, "version": ver}
    finally:
        conn.close()


@app.post("/api/knowledge_points/{kp_id}/key_points")
def add_key_point(kp_id: str, req: KeyPointAddReq):
    """追加一条要点。编号取当前最大 +1，**不复用被删掉的编号**。

    复用会让历史 recall_attempt（存的是 ref 字符串）指到一条完全不同的要点上。
    """
    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT id FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")
        text = req.text.strip()
        if len(text) < 2:
            raise HTTPException(400, "要点太短")

        rows = db.query(conn, "SELECT ref FROM key_point WHERE kp_id = ?", (kp_id,))
        mx = 0
        for r in rows:
            try:
                mx = max(mx, int(str(r["ref"]).lstrip("p")))
            except (TypeError, ValueError):
                continue
        ref = f"p{mx + 1}"

        db.insert(
            conn,
            "key_point",
            id=f"{kp_id}#{ref}",
            kp_id=kp_id,
            ref=ref,
            content=text[:200],
            must=1 if req.must else 0,
            order_no=mx + 1,
        )
        ver = _bump_version(conn, kp_id)
        conn.commit()
        return {"ok": True, "ref": ref, "version": ver}
    finally:
        conn.close()


@app.delete("/api/knowledge_points/{kp_id}")
def delete_knowledge_point(kp_id: str):
    """软删除：kind 置 deleted，学习记录和证据全部保留。"""
    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT kind FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")
        if kp["kind"] == "deleted":
            return {"ok": True, "already": True}
        db.update(conn, "knowledge_point", kp_id, kind="deleted", deleted_from=kp["kind"])
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@app.post("/api/knowledge_points/{kp_id}/restore")
def restore_knowledge_point(kp_id: str):
    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT kind, deleted_from FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")
        back = kp["deleted_from"] or "core"
        db.update(conn, "knowledge_point", kp_id, kind=back, deleted_from=None)
        conn.commit()
        return {"ok": True, "kind": back}
    finally:
        conn.close()


@app.get("/api/chapters/{chapter_id}/deleted")
def list_deleted(chapter_id: str):
    """已删除的知识点，供恢复用。"""
    conn = db.connect()
    try:
        rows = db.query(
            conn,
            "SELECT id, name, brief FROM knowledge_point WHERE chapter_id = ? AND kind = 'deleted' "
            "ORDER BY order_no",
            (chapter_id,),
        )
        return {"items": [dict(r) for r in rows]}
    finally:
        conn.close()


def _strip_num(title: str) -> str:
    """去掉 "4.1.2.1 " 这种编号前缀，用于比较标题和知识点是不是同一个东西。"""
    return re.sub(r"^[\d]+(?:\.[\d]+)*[\s、.．]+", "", title or "").strip()


def _collapse_duplicate_node(node: dict) -> dict:
    """标题节点下只挂了一个同名知识点时，合并成一层。

    典型情况：原文小节叫「4.1.2.1 第一阶段：2013年之前」，
    模型抽出的知识点也叫「第一阶段：2013年之前」，树里就出现两层一样的名字。
    """
    children = node.get("children") or []
    for c in children:
        _collapse_duplicate_node(c)

    out = []
    for c in children:
        kids = c.get("children") or []
        if (
            c.get("kp_id") is None
            and len(kids) == 1
            and kids[0].get("kp_id")
            and _strip_num(c["title"]) == _strip_num(kids[0]["title"])
        ):
            # 用知识点替换标题层，保留标题的完整说法
            merged = dict(kids[0])
            merged["title"] = c["title"]
            out.append(merged)
        else:
            out.append(c)
    node["children"] = out
    return node


@app.get("/api/chapters/{chapter_id}/tree")
def chapter_tree(chapter_id: str):
    """章节结构树：直接用原文 heading_path 建树，不经过模型。

    标题节点来自教材目录，叶子节点是知识点。这样"导图"忠实反映书的结构，
    不会出现模型自己编出来的分类。
    """
    conn = db.connect()
    try:
        chapter = db.query_one(conn, "SELECT id, title FROM chapter WHERE id = ?", (chapter_id,))
        if not chapter:
            raise HTTPException(404, "章节不存在")

        rows = db.query(
            conn,
            "SELECT k.id, k.name, k.kind, k.explain_level, k.clear_source, "
            "(SELECT s.heading_path FROM kp_chunk kc JOIN source_chunk s ON s.id = kc.chunk_id "
            " WHERE kc.kp_id = k.id LIMIT 1) AS hp "
            "FROM knowledge_point k WHERE k.chapter_id = ? AND k.kind IN ('core', 'supporting') "
            "ORDER BY k.order_no",
            (chapter_id,),
        )
        touched = learning._touched_kp_ids(conn)

        root: dict = {"title": chapter["title"], "children": []}
        # 章首导语（正式小节之前的内容）和"找不到归属"的分开列，
        # 不要让它们混在章根节点下，看起来像正式内容
        intro: dict = {"title": "章首导论", "children": []}
        orphan: dict = {"title": "未归类（原文片段已缺失）", "children": []}

        for r in rows:
            raw = db.loads(r["hp"] or "[]", [])
            leaf = {
                "title": r["name"],
                "kp_id": r["id"],
                "status": learning.status_of(r["explain_level"], touched, r["id"]),
                "clear_source": r["clear_source"],
                "supporting": r["kind"] == "supporting",
            }

            if not raw:
                orphan["children"].append(leaf)
                continue
            if raw[0] == chapter["title"] and len(raw) == 1:
                intro["children"].append(leaf)
                continue

            path = raw[1:] if raw[0] == chapter["title"] else raw
            node = root
            for seg in path:
                found = None
                for c in node["children"]:
                    if c.get("kp_id") is None and c["title"] == seg:
                        found = c
                        break
                if found is None:
                    found = {"title": seg, "children": []}
                    node["children"].append(found)
                node = found
            node["children"].append(leaf)

        if intro["children"]:
            root["children"].insert(0, intro)
        if orphan["children"]:
            root["children"].append(orphan)

        return _collapse_duplicate_node(root)
    finally:
        conn.close()


class VariantReq(BaseModel):
    target_ref: str | None = None


class VariantAnswerReq(BaseModel):
    text: str


class AppealReq(BaseModel):
    target_ref: str
    note: str | None = None


class CorrectReq(BaseModel):
    text: str


@app.post("/api/knowledge_points/{kp_id}/variant")
def make_variant(kp_id: str, req: VariantReq | None = None):
    """出一改变式题。返回里**不含答案**，避免直接看到。

    可传 `{"target_ref": "p2"}` 定向考察某个遗漏的要点（复述失败后的补救）。
    """
    from .llm import get_llm

    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT * FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")
        target_ref = req.target_ref if req else None
        return pipeline.generate_variant(conn, kp, get_llm(), target_ref=target_ref)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.post("/api/variants/{variant_id}/answer")
def answer_variant(variant_id: str, req: VariantAnswerReq):
    """判变式题。答错会让知识点退回待复习。"""
    from .llm import get_llm

    conn = db.connect()
    try:
        if len(req.text.strip()) < 2:
            raise HTTPException(400, "先写点你的想法")
        return pipeline.judge_variant(conn, variant_id, req.text.strip(), get_llm())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.post("/api/knowledge_points/{kp_id}/confirm_mastery")
def confirm_mastery(kp_id: str):
    """练习通过后，用户自主确认掌握。

    这不是"复述验证通过"——clear_source 记成 practice，和 recall 分开。
    要求至少有一次练习答对，不能凭空点。
    """
    conn = db.connect()
    try:
        kp = db.query_one(conn, "SELECT id, name FROM knowledge_point WHERE id = ?", (kp_id,))
        if not kp:
            raise HTTPException(404, "知识点不存在")

        passed = db.query_one(
            conn,
            "SELECT COUNT(*) AS n FROM variant_attempt a "
            "JOIN variant_question q ON q.id = a.question_id "
            "WHERE q.kp_id = ? AND a.verdict = 'correct'",
            (kp_id,),
        )
        if not int(passed["n"] or 0):
            raise HTTPException(400, "这个知识点还没有练习通过的记录，先做一道再确认")

        db.update(conn, "knowledge_point", kp_id, explain_level="clear", clear_source="practice")
        conn.commit()
        return {"ok": True, "explain_level": "clear", "clear_source": "practice"}
    finally:
        conn.close()


@app.post("/api/recall_attempts/{attempt_id}/appeal")
def appeal_recall_attempt(attempt_id: str, req: AppealReq):
    """学生申诉某条遗漏要点「其实讲到了」。只针对这一条复核。"""
    from .llm import get_llm

    conn = db.connect()
    try:
        return pipeline.appeal_recall(conn, attempt_id, req.target_ref, req.note, get_llm())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.get("/api/chapters/{chapter_id}/progress")
def chapter_progress(chapter_id: str):
    """学习进度：整章 + 分主题。只读统计，口径见 app/progress.py。"""
    conn = db.connect()
    try:
        return learning.chapter_progress(conn, chapter_id)
    finally:
        conn.close()


@app.get("/api/chapters/{chapter_id}/review_queue")
def chapter_review_queue(chapter_id: str):
    """待复习队列：启发式排序（今日建议复习 / 建议回顾 / 已掌握）。"""
    conn = db.connect()
    try:
        return learning.review_queue(conn, chapter_id)
    finally:
        conn.close()


@app.get("/api/knowledge_points/{kp_id}/profile")
def kp_profile_endpoint(kp_id: str):
    """知识点双维档案：理解能力（复述/追问）+ 应用能力（变式题）。"""
    conn = db.connect()
    try:
        p = learning.kp_profile(conn, kp_id)
        if not p:
            raise HTTPException(404, "知识点不存在")
        return p
    finally:
        conn.close()


@app.post("/api/asr")
async def asr_transcribe(file: UploadFile = File(...)):
    """语音转文字：接收 webm 音频，返回转写文本（本地 faster-whisper）。"""
    from starlette.concurrency import run_in_threadpool

    from . import asr

    data = await file.read()
    if not data:
        raise HTTPException(400, "空音频")
    try:
        return await run_in_threadpool(asr.transcribe, data)
    except Exception as exc:
        raise HTTPException(500, f"语音识别失败: {exc}") from exc


@app.post("/api/asr/correct")
def asr_correct(req: CorrectReq):
    """用大模型纠正语音转写的近音字（可选功能，默认不启用）。"""
    from .llm import get_llm

    conn = db.connect()
    try:
        return pipeline.correct_transcript(conn, req.text, get_llm())
    finally:
        conn.close()


@app.get("/api/chapters/{chapter_id}/extract_progress")
def extract_progress(chapter_id: str):
    """抽取进度：前端在建会话期间轮询，避免十几分钟没有任何反馈。"""
    return pipeline.extract_progress(chapter_id)


@app.get("/api/chapters/{chapter_id}/outline")
def chapter_outline(chapter_id: str):
    """章节总览：按原文目录层级分组，只读。

    分组用的是**原文小节路径的父级**（运行时算），不是模型生成的目录，
    也不依赖 knowledge_point.topic 字段——老数据同样能正确分组。
    """
    conn = db.connect()
    try:
        chapter = db.query_one(conn, "SELECT * FROM chapter WHERE id = ?", (chapter_id,))
        if not chapter:
            raise HTTPException(404, "章节不存在")

        rows = db.query(
            conn,
            "SELECT k.id, k.name, k.brief, k.kind, k.learning_objective, k.facts_json, k.order_no, "
            "k.explain_level, k.clear_source, "
            "(SELECT c.heading_path FROM kp_chunk kc JOIN source_chunk c ON c.id = kc.chunk_id "
            " WHERE kc.kp_id = k.id LIMIT 1) AS hp, "
            "(SELECT COUNT(*) FROM key_point p WHERE p.kp_id = k.id) AS np "
            "FROM knowledge_point k WHERE k.chapter_id = ? AND k.kind = 'core' ORDER BY k.order_no",
            (chapter_id,),
        )

        est = {e["kp_id"]: e["minutes"] for e in planning.estimate_chapter(conn, chapter_id)}

        # 要点明细：总览页里可以直接改
        point_map: dict[str, list[dict]] = {}
        for p in db.query(conn, "SELECT kp_id, ref, content, must FROM key_point ORDER BY order_no"):
            point_map.setdefault(p["kp_id"], []).append(
                {"ref": p["ref"], "content": p["content"], "must": bool(p["must"])}
            )

        groups: list[dict] = []
        index: dict[str, dict] = {}
        ungrouped: list[dict] = []

        for r in rows:
            path = db.loads(r["hp"] or "[]", [])
            quiet = {
                "kp_id": r["id"],
                "name": r["name"],
                "brief": r["brief"],
                "objective": clean_objective(r["learning_objective"]),
                "facts": len(db.loads(r["facts_json"] or "[]", [])),
                "points": int(r["np"] or 0),
                "minutes": float(est.get(r["id"], 0)),
                "level": r["kind"],
                "points_list": point_map.get(r["id"], []),
                "explain_level": r["explain_level"],
                "clear_source": r["clear_source"],
            }
            if not path:
                ungrouped.append(quiet)
                continue

            # 两级分组，层级深度统一：
            #   一级 = 章下面那一节（2.4 神经网络的设计基础）
            #   二级 = 再下一节（2.4.2 激活函数）；更深的（2.4.2.1）归到二级
            top = path[1] if len(path) >= 2 else path[0]
            if top not in index:
                index[top] = {"topic": top, "items": [], "subgroups": [], "_sub": {}}
                groups.append(index[top])
            g = index[top]

            sub = path[2] if len(path) >= 3 else None
            if sub:
                if sub not in g["_sub"]:
                    sg = {"topic": sub, "items": []}
                    g["_sub"][sub] = sg
                    g["subgroups"].append(sg)
                g["_sub"][sub]["items"].append(quiet)
            else:
                g["items"].append(quiet)

        def _finish(node: dict) -> None:
            node["count"] = len(node["items"])
            node["minutes"] = round(sum(i["minutes"] for i in node["items"]), 1)
            for sg in node.get("subgroups") or []:
                sg["count"] = len(sg["items"])
                sg["minutes"] = round(sum(i["minutes"] for i in sg["items"]), 1)
                node["count"] += sg["count"]
                node["minutes"] = round(node["minutes"] + sg["minutes"], 1)

        for g in groups:
            _finish(g)
            g.pop("_sub", None)

        total_min = round(sum(g["minutes"] for g in groups) + sum(i["minutes"] for i in ungrouped), 1)
        return {
            "chapter": {"id": chapter["id"], "title": chapter["title"]},
            "stats": {
                "core": len(rows),
                "groups": len(groups),
                "ungrouped": len(ungrouped),
                "minutes": total_min,
            },
            "groups": groups,
            "ungrouped": ungrouped,
        }
    finally:
        conn.close()


@app.get("/api/books/{book_id}/chapters")
def chapters(book_id: str):
    conn = db.connect()
    try:
        return _book_payload(conn, book_id)
    finally:
        conn.close()


@app.post("/api/sessions")
def start(req: StartReq):
    conn = db.connect()
    try:
        return sess.create_session(
            conn, book_id=req.book_id, chapter_id=req.chapter_id, llm=llm, start_kp_id=req.start_kp_id
        )
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise HTTPException(400, f"知识点入库冲突（已回滚，可重试）：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.get("/api/sessions/{session_id}")
def state(session_id: str):
    conn = db.connect()
    try:
        return sess.current_payload(conn, session_id)
    finally:
        conn.close()


@app.post("/api/sessions/{session_id}/event")
def event(session_id: str, req: EventReq):
    conn = db.connect()
    try:
        return sess.handle_event(conn, session_id, req.event, req.payload or {}, llm)
    except TransitionError as exc:
        raise HTTPException(409, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """未捕获异常也要返回 JSON。

    Starlette 默认返回纯文本 "Internal Server Error"，前端只能显示"响应不是 JSON"，
    真正的错误信息丢失，排查全靠猜。
    """
    traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={"detail": f"{type(exc).__name__}: {exc}"[:500], "path": str(request.url.path)},
    )


@app.get("/api/config")
def config():
    """前端启动时拉一次：当前用的是什么模型、有没有在离线模式。"""
    return {
        "provider": llm.name,
        "mock": llm.name == "mock",
        "max_upload_mb": MAX_UPLOAD_BYTES // (1024 * 1024),
    }


@app.get("/api/sessions/{session_id}/trace")
def trace(session_id: str):
    conn = db.connect()
    try:
        steps = db.query(
            conn,
            "SELECT seq, from_state, to_state, event FROM session_step WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
        calls = db.query(
            conn,
            "SELECT stage, COUNT(*) AS n, SUM(ok=0) AS failed, SUM(input_tokens) AS tin, "
            "SUM(output_tokens) AS tout FROM model_call GROUP BY stage",
        )
        return {"steps": steps, "calls": calls, "provider": llm.name}
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


# 注意：必须是 raw string。页面内含 JS 的 '\n'，普通字符串会被 Python 提前转义成真实换行，
# 导致浏览器端出现未闭合字符串、整段脚本不执行（表现为"按钮点了没反应"）。
PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>书脉 · 伴读评估台</title>
<style>
  :root{--ink:#1a1f36;--sub:#6b7280;--line:#e6e8ef;--brand:#3b5bdb;--warn:#f76707;--bg:#f7f8fb}
  *{box-sizing:border-box}
  body{margin:0;font-family:"Microsoft YaHei",system-ui,sans-serif;background:var(--bg);color:var(--ink)}
  .wrap{max-width:760px;margin:0 auto;padding:28px 20px 80px}
  h1{font-size:19px;margin:0 0 4px}
  .sub{color:var(--sub);font-size:13px;margin-bottom:22px}
  .card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:24px;margin-bottom:14px}
  .badge{display:inline-block;font-size:12px;padding:2px 9px;border-radius:999px;background:#eef2ff;color:var(--brand);margin-bottom:14px}
  .kp-name{font-size:21px;font-weight:600;margin:0 0 12px}
  .brief{font-size:15px;line-height:1.85;color:#374151;white-space:pre-wrap}
  .src{margin-top:18px;border-left:3px solid var(--line);padding-left:14px;color:var(--sub);font-size:13px;line-height:1.8}
  .src b{color:var(--brand);font-weight:600}
  .row{display:flex;gap:10px;flex-wrap:wrap;margin-top:20px}
  button{font:inherit;border-radius:10px;padding:11px 18px;border:1px solid var(--line);background:#fff;cursor:pointer}
  button:hover{border-color:#c7cbe0}
  button.primary{background:var(--brand);border-color:var(--brand);color:#fff}
  button.warn{border-color:var(--warn);color:var(--warn)}
  textarea{width:100%;min-height:96px;font:inherit;padding:12px;border:1px solid var(--line);border-radius:10px;resize:vertical;line-height:1.7}
  .q{font-size:16px;line-height:1.8;background:#fff8f0;border:1px solid #ffe0c2;border-radius:12px;padding:16px;margin:14px 0}
  .banner{background:#fff8f0;border:1px solid #ffd8a8;border-left:4px solid var(--warn);border-radius:10px;
    padding:12px 14px;font-size:13px;line-height:1.8;margin-bottom:16px}
  .banner code{background:#fff;padding:1px 5px;border-radius:4px;font-size:12px}
  input[type=file]{font:inherit;font-size:13px;color:var(--sub);max-width:330px;padding:6px 0}
  .chapters{max-height:230px;overflow:auto;margin-top:6px}
  .donut{width:92px;height:92px;border-radius:50%;position:relative;flex:0 0 auto;
    background:conic-gradient(#e9edf5 0 100%)}
  .donut::after{content:'';position:absolute;inset:13px;background:#fff;border-radius:50%}
  .donut-num{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
    font-size:17px;font-weight:600;z-index:1;letter-spacing:-.5px}
  .legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:var(--sub)}
  .legend i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:5px}
  .pbar{height:4px;background:#eef0f5;border-radius:2px;overflow:hidden;margin-left:auto;width:60px;flex:0 0 auto}
  .pbar span{display:block;height:100%;background:#12b76a}
  .tree,.tree-child{list-style:none;margin:0;padding-left:15px}
  .tree-child{border-left:1px solid #e6e9f2;margin-left:4px}
  .tnode{display:flex;align-items:center;gap:6px;padding:4px 0;font-size:13px;cursor:pointer;
    border-radius:5px}
  .tnode:hover{color:#3b5bdb}
  .tnode.branch{font-weight:600;font-size:13.5px}
  .tnode.leaf{font-weight:400;color:#333}
  .tnode.support{color:#8a90a8}
  .tcaret{color:#9aa0b5;font-size:10px;width:9px;flex:0 0 auto}
  .dot{width:7px;height:7px;border-radius:50%;flex:0 0 auto}
  .dot.clear{background:#12b76a}
  /* 练习确认：绿点外一圈淡蓝，和总览页的蓝色标签对应 */
  .dot.clear.practice{box-shadow:0 0 0 2px #c7d2fe}
  .dot.needs_review{background:#f79009}
  .dot.learning{background:#528bff}
  .dot.unread{background:#dfe3ea}
  .outline-group{border-bottom:1px solid var(--line)}
  .outline-group:last-child{border-bottom:none}
  .outline-head{display:flex;align-items:center;gap:8px;padding:13px 2px;cursor:pointer;
    font-size:14px;background:none;border-radius:0}
  .outline-head:hover{color:#3b5bdb}
  .outline-head b{font-weight:600}
  .outline-caret{color:#9aa0b5;width:10px;font-size:11px}
  .outline-items{padding:0 2px 12px}
  .outline-sub{margin-top:2px}
  .outline-head.sub{font-size:13px;padding:9px 2px 9px 14px;color:#333}
  .outline-item{padding:8px 0;border-top:1px dashed var(--line)}
  .oi-name{font-size:14px;font-weight:600;display:flex;align-items:center;gap:8px}
  .oi-actions{display:none;gap:6px;margin-left:auto}
  .outline-item:hover .oi-actions{display:flex}
  .linkbtn{border:none;background:none;color:#3b5bdb;font-size:12px;cursor:pointer;padding:2px 4px}
  .linkbtn:hover{text-decoration:underline}
  .linkbtn.danger{color:#c0392b}
  .editbox{margin-top:8px;padding:12px;background:#fafbff;border:1px solid var(--line);border-radius:8px}
  .editbox label{display:block;font-size:12px;color:var(--sub);margin:8px 0 3px}
  .editbox input,.editbox textarea{width:100%;font:inherit;font-size:13px;padding:6px 8px;
    border:1px solid var(--line);border-radius:6px;box-sizing:border-box;resize:vertical}
  /* checkbox 不吃 width:100%——否则它会把同一 flex 行里的文字输入框挤到 0 宽 */
  .editbox input[type=checkbox]{width:auto;flex:none}
  .spin{display:inline-block;width:11px;height:11px;border:2px solid var(--line);border-top-color:var(--brand);border-radius:50%;animation:spin 0.8s linear infinite;margin-right:6px;vertical-align:-2px}
  @keyframes spin{to{transform:rotate(360deg)}}
  .oi-brief{font-size:13px;color:var(--sub);margin-top:3px;line-height:1.6}
  .oi-meta{font-size:12px;color:#8a90a8;margin-top:4px}
  .book-list{display:flex;flex-direction:column;gap:8px}
  .book-item{display:flex;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--line);
    border-radius:10px;cursor:pointer;background:#fff}
  .book-item:hover{border-color:#c7cbe0;background:#fafbff}
  .book-main{flex:1;min-width:0}
  .book-title{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .book-meta{font-size:12px;color:var(--sub);margin-top:3px}
  .plan-list{margin:16px 0 2px}
  .plan-item{display:flex;align-items:center;gap:10px;padding:9px 0;border-bottom:1px dashed var(--line);font-size:14px}
  .plan-item:last-child{border-bottom:0}
  .plan-item.current{background:#f5f7ff;margin:2px -12px;padding:9px 12px;border-radius:8px;border-bottom:0}
  .plan-item.out{opacity:.42}
  .settings{margin:16px 0 2px;padding-top:14px;border-top:1px solid var(--line)}
  .seg{display:flex;align-items:center;gap:6px;margin-bottom:8px;flex-wrap:wrap}
  .seg-label{font-size:12px;color:var(--sub);width:60px;flex:none}
  .seg-btn{font-size:12px;padding:6px 10px;border-radius:8px;border:1px solid var(--line);background:#fff;cursor:pointer;color:var(--sub);font:inherit;font-size:12px}
  .seg-btn.on{background:#eef2ff;border-color:var(--brand);color:var(--brand);font-weight:600}
  .seg-btn:disabled{opacity:.45;cursor:default}
  .plan-idx{width:20px;height:20px;line-height:20px;text-align:center;border-radius:50%;background:#eef2ff;color:var(--brand);font-size:12px;flex:none}
  .plan-name{flex:1}
  .plan-min{color:var(--sub);font-size:12px;flex:none}
  .scaffold{background:#f5f7ff;border:1px solid #e2e8ff;border-radius:12px;padding:16px 18px;margin-top:16px}
  .scaffold-tag{font-size:12px;color:var(--brand);margin-bottom:8px}
  .relation{margin-top:12px;font-size:13px;color:#374151;background:#fff;border-radius:8px;padding:10px 12px;line-height:1.75;border:1px solid #eef0f8}
  .fb{font-size:14px;color:#374151;background:#f3f4f6;border-radius:10px;padding:12px 14px;line-height:1.7}
  .fb em{font-style:normal;color:var(--warn);font-weight:600}
  .muted{color:var(--sub);font-size:13px}
  .tag{font-size:12px;padding:1px 8px;border-radius:6px;background:#f3f4f6;color:var(--sub);margin-left:6px}
  .tag.clear{background:#e7f7ee;color:#0f8a4d}
  .tag.needs_review{background:#fff4e6;color:var(--warn)}
  /* 练习确认：蓝色，和“复述验证”的绿色区分开 */
  .tag.prac{background:#e8f0ff;color:#3b5bdb;font-weight:400}
  ul{padding-left:20px;line-height:1.9;margin:8px 0}
  .trace{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--sub);white-space:pre-wrap;line-height:1.7}
  .err{color:#c0392b;font-size:13px;margin-top:10px}
</style>
</head>
<body>
<div class="wrap">
  <h1>书脉 · 伴读评估台</h1>
  <div class="sub">一屏一个知识点 · 读完讲给我听 · 我告诉你漏了什么
    <span id="provider" class="tag"></span>
    <span id="busy" style="display:none;color:#3b5bdb;margin-left:8px">· 正在请求模型，抽取知识点可能要几十秒…</span>
  </div>

  <div id="mockBanner" class="banner" style="display:none">
    <b>离线演示模式（provider = mock）</b>：知识点、类比、追问、判定全部是<b>预设数据</b>，
    与你上传的书无关。要解析真实教材，请重启服务并设置 <code>LLM_PROVIDER=deepseek</code>。
  </div>

  <div class="card" id="setup">
    <div id="shelfView">
      <div class="muted" style="margin-bottom:10px">
        ① 书架：点一本书继续读，或上传新教材（pdf / txt / md / epub / docx，≤ 200MB）。
        <b>有 epub 就传 epub</b>——它自带章节结构，比转 txt 靠正则猜准得多。
      </div>
      <div id="bookList" class="book-list"><span class="muted">加载中…</span></div>
      <div class="row" style="margin-top:12px">
        <input type="file" id="file" accept=".pdf,.txt,.md,.epub,.docx">
        <button class="primary" onclick="uploadBook()">上传并解析</button>
        <button onclick="useDemo()">载入示例教材</button>
        <button onclick="loadTrace()">状态轨迹</button>
      </div>
    </div>

    <div id="chapterView" style="display:none">
      <div class="row" style="margin-bottom:10px">
        <button onclick="backToShelf()">← 书架</button>
        <span class="muted" id="bookName"></span>
      </div>
      <div class="row chapters" id="chapterRow"></div>
    </div>

    <div id="outlineView" style="display:none">
      <div class="row" style="margin-bottom:10px">
        <button onclick="backToChapters()">← 章节</button>
        <span class="muted" id="outlineTitle"></span>
      </div>
      <div id="outlineBody"></div>
    </div>

    <div class="err" id="err"></div>
  </div>

  <div id="stage"></div>
</div>

<script>
let SID = null, BOOK = null, KP = null;

const $ = id => document.getElementById(id);
const esc = s => (s ?? "").toString().replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

async function api(url, body, method){
  const busy = $('busy');
  const btns = Array.from(document.querySelectorAll('button'));
  if(busy){ busy.style.display = 'inline'; }
  btns.forEach(b => { b.disabled = true; });   // 防连点：一次只发一个请求
  const m = method || (body === undefined ? 'GET' : 'POST');
  try{
    const opt = body === undefined
      ? (m === 'GET' ? {} : {method: m})
      : (body instanceof FormData
          ? {method:'POST', body}
          : {method: m, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const r = await fetch(url, opt);
    const text = await r.text();
    let data = null;
    try { data = JSON.parse(text); } catch(e){ data = null; }
    if(!r.ok){
      const detail = (data && data.detail) || (text || '').slice(0, 200) || '空响应';
      throw new Error(`HTTP ${r.status} · ${detail}`);
    }
    if(data === null) throw new Error('返回的不是 JSON：' + (text || '').slice(0, 200));
    return data;
  } finally {
    if(busy){ busy.style.display = 'none'; }
    btns.forEach(b => { b.disabled = false; });
  }
}

function fail(e){ $('err').textContent = e.message || e; }

let CHAPTERS = [], SHOW_EXTRA = false;

function renderChapters(d){
  BOOK = d.book;
  CHAPTERS = d.chapters || [];
  SHOW_EXTRA = false;
  const usable = CHAPTERS.filter(c => (c.chunk_count || 0) > 0);
  $('shelfView').style.display = 'none';
  $('chapterView').style.display = 'block';
  $('bookName').textContent =
    `${d.book.title} · ${(d.book.format || '').toUpperCase()} · 共 ${CHAPTERS.length} 节，其中 ${usable.length} 节可学`;
  drawChapters();
}

function renderShelf(books){
  if(!books || !books.length){
    $('bookList').innerHTML = '<span class="muted">书架还是空的，上传一本教材试试。</span>';
    return;
  }
  $('bookList').innerHTML = books.map(b => `
    <div class="book-item" onclick="openBook('${b.id}')">
      <div class="book-main">
        <div class="book-title">${esc(b.title)}</div>
        <div class="book-meta">${(b.format || '').toUpperCase()} · ${b.chapter_count} 章 ·
          学过 ${b.kp_done || 0}/${b.kp_total || 0} 个知识点</div>
      </div>
      <button class="seg-btn" onclick="event.stopPropagation();delBook('${b.id}')">删除</button>
    </div>`).join('');
}

async function loadShelf(){
  try{ renderShelf((await api('/api/books')).books); }
  catch(e){ $('bookList').innerHTML = '<span class="muted">书架加载失败</span>'; }
}

async function openBook(id){
  try{
    $('err').textContent = '';
    renderChapters(await api('/api/books/' + id + '/chapters'));
  }catch(e){ fail(e); }
}

function backToShelf(){
  $('chapterView').style.display = 'none';
  $('shelfView').style.display = 'block';
  $('chapterRow').innerHTML = '';
  loadShelf();
}

async function delBook(id){
  if(!confirm('删除这本书？章节、知识点、学习记录会一起删掉。')) return;
  try{
    const r = await fetch('/api/books/' + id, {method: 'DELETE'});
    const d = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
    await loadShelf();
  }catch(e){ fail(e); }
}

function drawChapters(){
  // 只有挂了原文片段的章节才能学；有子节的"章"本身不挂原文，所以不在列表里
  const usable = CHAPTERS.filter(c => (c.chunk_count || 0) > 0);
  const body = usable.filter(c => c.kind === 'body');
  const extra = usable.filter(c => c.kind !== 'body');
  const btn = c => `<button onclick="openOutline('${c.id}')">${esc(c.title)}`
    + (c.kp_done ? ` · 已学 ${c.kp_done}` : '') + `</button>`;

  let html = body.map(btn).join('');
  if(extra.length){
    if(SHOW_EXTRA){
      html += extra.map(btn).join('');
      html += `<button onclick="toggleExtra()">收起前置/附录（${extra.length}）</button>`;
    }else{
      html += `<button onclick="toggleExtra()">显示 ${extra.length} 个前置/附录章节</button>`;
    }
  }
  $('chapterRow').innerHTML = html || '<span class="muted">没有可学习的章节</span>';
}

function toggleExtra(){ SHOW_EXTRA = !SHOW_EXTRA; drawChapters(); }

async function uploadBook(){
  const input = $('file');
  const f = input.files && input.files[0];
  if(!f){ $('err').textContent = '先选择一个文件'; return; }
  const fd = new FormData();
  fd.append('file', f);
  try{
    $('err').textContent = '';
    const d = await api('/api/upload', fd);
    renderChapters(d);
  }catch(e){ fail(e); }
}

async function useDemo(){
  try{
    $('err').textContent = '';
    renderChapters(await api('/api/demo-book', {}));
  }catch(e){ fail(e); }
}

let OUTLINE = null;
let PROGRESS = null;
let DELETED = [];
let CURRENT_KP_STATUS = [];
let EXPANDED = new Set();      // 章总览里展开着的主题，返回时恢复
let PRACTICE_FROM = null;      // 练习进入来源：summary / outline / shelf
let TREE = null;
let VIEW = 'list';
let NODE_SEQ = 0;

function countLeaves(node){
  if(node.kp_id) return 1;
  return (node.children || []).reduce((a, c) => a + countLeaves(c), 0);
}

function firstKp(node){
  if(node.kp_id) return node.kp_id;
  for(const c of (node.children || [])){
    const hit = firstKp(c);
    if(hit) return hit;
  }
  return null;
}

function renderTree(node, depth){
  if(node.kp_id){
    const cls = node.supporting ? 'leaf support' : 'leaf';
    // 练习确认的用「绿点 + 淡蓝外圈」，和总览页的蓝色标记对应上
    const dot = node.status === 'clear' && node.clear_source === 'practice'
      ? 'clear practice' : node.status;
    const tip = dot === 'clear practice' ? ' title="练习确认：做过变式题后自己标的，没经过复述验证"' : '';
    return `<li><span class="tnode ${cls}"${tip} onclick="startFrom('${node.kp_id}')">
      <i class="dot ${dot}"></i>${esc(node.title)}</span></li>`;
  }
  const kids = (node.children || []).map(c => renderTree(c, depth + 1)).join('');
  if(!kids) return '';
  const id = 'tn' + (++NODE_SEQ);
  const open = depth === 0;
  const kp = firstKp(node);
  return `<li>
    <span class="tnode branch" onclick="toggleNode('${id}', this)">
      <i class="tcaret">${open ? '▾' : '▸'}</i>${esc(node.title)}
      <span class="muted" style="font-weight:400">· ${countLeaves(node)} 个</span>
      ${kp ? `<button class="linkbtn" onclick="event.stopPropagation();startFrom('${kp}')">从这学</button>` : ''}
    </span>
    <ul class="tree-child" id="${id}" style="display:${open ? 'block' : 'none'}">${kids}</ul>
  </li>`;
}

function toggleNode(id, el){
  const box = $(id);
  if(!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : 'block';
  const caret = el.querySelector('.tcaret');
  if(caret) caret.textContent = open ? '▸' : '▾';
}

function setView(v){
  VIEW = v;
  drawOutline();
}

function fmtMin(m){
  const v = Number(m) || 0;
  return v >= 60 ? (v / 60).toFixed(1) + ' 小时' : Math.round(v) + ' 分钟';
}

async function openOutline(chapterId){
  try{
    $('err').textContent = '';
    const [o, p, d, t] = await Promise.all([
      api('/api/chapters/' + chapterId + '/outline'),
      api('/api/chapters/' + chapterId + '/progress').catch(() => null),
      api('/api/chapters/' + chapterId + '/deleted').catch(() => null),
      api('/api/chapters/' + chapterId + '/tree').catch(() => null),
    ]);
    OUTLINE = o;
    PROGRESS = p;
    DELETED = (d && d.items) || [];
    TREE = t;
    $('chapterView').style.display = 'none';
    $('outlineView').style.display = 'block';
    const s = OUTLINE.stats;
    $('outlineTitle').textContent =
      `${OUTLINE.chapter.title} · ${s.core} 个核心知识点 · 约 ${fmtMin(s.minutes)}`;
    drawOutline();
  }catch(e){ fail(e); }
}

function donutStyle(c){
  const rows = [
    ['#12b76a', c.clear], ['#f79009', c.needs_review], ['#528bff', c.learning], ['#e9edf5', c.unread],
  ];
  const total = rows.reduce((a, r) => a + r[1], 0) || 1;
  let acc = 0;
  const segs = rows.map(([col, n]) => {
    const from = acc / total * 100;
    acc += n;
    return `${col} ${from}% ${acc / total * 100}%`;
  });
  return `conic-gradient(${segs.join(',')})`;
}

function progressCard(){
  if(!PROGRESS || !PROGRESS.total) return '';
  const c = PROGRESS.counts;
  const pct = Math.round(c.clear / PROGRESS.total * 100);
  return `<div class="card" style="padding:18px 20px;margin-bottom:14px">
    <div class="row" style="align-items:center;gap:20px">
      <div class="donut" style="background:${donutStyle(c)}">
        <div class="donut-num">${pct}%</div>
      </div>
      <div style="flex:1">
        <div class="legend">
          <span><i style="background:#12b76a"></i>已讲清 ${c.clear}</span>
          <span><i style="background:#f79009"></i>待复习 ${c.needs_review}</span>
          <span><i style="background:#528bff"></i>学习中 ${c.learning}</span>
          <span><i style="background:#e9edf5"></i>未开始 ${c.unread}</span>
        </div>
        <div class="muted" style="margin-top:8px">
          共 ${PROGRESS.total} 个知识点${PROGRESS.minutes ? ` · 累计学习 ${fmtMin(PROGRESS.minutes)}` : ''}
          ${PROGRESS.practice_confirmed ? ` · 其中 ${PROGRESS.practice_confirmed} 个是练习确认` : ''}
        </div>
      </div>
    </div>
  </div>`;
}

function backToChapters(){
  $('outlineView').style.display = 'none';
  $('chapterView').style.display = 'block';
}

function drawOutline(){
  if(!OUTLINE) return '';
  const s = OUTLINE.stats;

  const item = it => `
    <div class="outline-item">
      <div class="oi-name">${esc(it.name)}
        ${it.explain_level === 'clear' && it.clear_source === 'practice'
          ? `<span class="tag prac" title="通过变式练习后你自己确认的，没有经过复述验证">练习确认</span>` : ''}
        ${it.explain_level === 'needs_review'
          ? `<span class="tag needs_review">待复习</span>` : ''}
        <span class="oi-actions">
          <button class="linkbtn" onclick="event.stopPropagation();practiceVariant('${it.kp_id}', {kind:'outline'})">练</button>
          <button class="linkbtn" onclick="event.stopPropagation();openEdit('${it.kp_id}')">改</button>
          <button class="linkbtn danger" onclick="event.stopPropagation();delKp('${it.kp_id}')">删</button>
        </span>
      </div>
      <div class="oi-brief">${esc(it.brief)}</div>
      <div class="oi-meta">${it.facts} 条事实 · ${it.points} 条要点 · 约 ${Math.round(it.minutes)} 分钟</div>
      <div id="edit_${it.kp_id}"></div>
    </div>`;

  const groups = OUTLINE.groups.map((g, i) => {
    const subs = (g.subgroups || []).map((sg, j) => `
      <div class="outline-sub">
        <div class="outline-head sub" onclick="event.stopPropagation();toggleSub(${i},${j})">
          <span class="outline-caret" id="scaret${i}_${j}">▸</span>
          <b>${esc(sg.topic)}</b>
          <span class="muted" style="margin-left:auto">${sg.count} 个 · 约 ${fmtMin(sg.minutes)}</span>
        </div>
        <div id="sgrp${i}_${j}" style="display:none">
          ${sg.items.map(item).join('')}
          <div class="row" style="margin-top:6px">
            <button class="seg-btn" onclick="startFrom('${sg.items[0].kp_id}')">从这一节开始学</button>
            <span class="muted">${sg.count} 个知识点，约 ${sg.count > 4 ? Math.ceil(sg.count / 4) + ' 轮' : '1 轮'}</span>
          </div>
        </div>
      </div>`).join('');

    // 只有"有直属知识点"或"有多个子组"时，父级才需要自己的入口；
    // 否则会和唯一子组的按钮重复（4.6.5 就是这种情况）
    const showGroupBtn = g.items.length > 0 || (g.subgroups || []).length > 1;
    const firstKp = (g.items[0] || (g.subgroups[0] && g.subgroups[0].items[0]) || {}).kp_id;

    const pm = (PROGRESS && PROGRESS.groups || []).find(x => x.topic === g.topic);
    const bar = pm && pm.done ? `<span class="pbar"><span style="width:${Math.round(pm.done / pm.total * 100)}%"></span></span>` : '';

    return `
    <div class="outline-group">
      <div class="outline-head" onclick="toggleGroup(${i}, this.dataset.topic)" data-topic="${esc(g.topic)}">
        <span class="outline-caret" id="caret${i}">${EXPANDED.has(g.topic) ? '▾' : '▸'}</span>
        <b>${esc(g.topic)}</b>
        ${bar}
        <span class="muted" style="margin-left:${bar ? '8px' : 'auto'}">${g.count} 个 · 约 ${fmtMin(g.minutes)}</span>
      </div>
      <div class="outline-items" id="grp${i}" style="display:${EXPANDED.has(g.topic) ? 'block' : 'none'}">
        ${g.items.map(item).join('')}
        ${subs}
        ${(showGroupBtn && firstKp) ? `<div class="row" style="margin-top:8px">
          <button class="seg-btn" onclick="startFrom('${firstKp}')">从这一节开始学</button></div>` : ''}
      </div>
    </div>`;
  }).join('');

  const un = OUTLINE.ungrouped.length ? `
    <div class="outline-group">
      <div class="outline-head"><b>未归类内容</b><span class="muted" style="margin-left:auto">${OUTLINE.ungrouped.length} 个</span></div>
      <div class="outline-items" style="display:block">
        ${OUTLINE.ungrouped.map(it => `<div class="outline-item"><div class="oi-name">${esc(it.name)}</div>
          <div class="oi-brief">${esc(it.brief)}</div></div>`).join('')}
      </div>
    </div>` : '';

  const deletedBlock = DELETED.length ? `
    <div class="outline-group" style="margin-top:14px">
      <div class="outline-head" onclick="toggleGroup(99)">
        <span class="outline-caret" id="caret99">▸</span>
        <b style="color:var(--sub);font-weight:500">已删除 ${DELETED.length} 个</b>
      </div>
      <div class="outline-items" id="grp99" style="display:none">
        ${DELETED.map(it => `<div class="outline-item">
          <div class="oi-name">${esc(it.name)}
            <span class="oi-actions" style="display:flex">
              <button class="linkbtn" onclick="restoreKp('${it.id}')">恢复</button>
            </span>
          </div>
          <div class="oi-brief">${esc(it.brief)}</div>
        </div>`).join('')}
      </div>
    </div>` : '';

  NODE_SEQ = 0;
  const bar = `
    <div class="row" style="margin-bottom:10px">
      <button class="primary" onclick="startFrom(null)">从头开始学</button>
      <button class="seg-btn" style="${VIEW === 'list' ? 'background:#eef2ff;color:#3b5bdb' : ''}"
        onclick="setView('list')">学习总览</button>
      <button class="seg-btn" style="${VIEW === 'tree' ? 'background:#eef2ff;color:#3b5bdb' : ''}"
        onclick="setView('tree')">结构导图</button>
      <span class="muted">${VIEW === 'tree'
        ? '按教材目录浏览，点标题展开，点「从这学」直接开始'
        : `共 ${s.core} 个知识点，${s.groups} 个主题，预计 ${fmtMin(s.minutes)}`}</span>
    </div>`;

  const treeBlock = (VIEW === 'tree' && TREE)
    ? `<div class="card" style="padding:14px 20px 18px"><ul class="tree">${renderTree(TREE, 0)}</ul></div>`
    : '';

  $('outlineBody').innerHTML = `
    ${progressCard()}
    ${bar}
    ${VIEW === 'tree' ? treeBlock : (groups + un + deletedBlock)}`;
}

function toggleGroup(i, topic){
  const box = $('grp' + i);
  const caret = $('caret' + i);
  if(!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : 'block';
  if(caret) caret.textContent = open ? '▸' : '▾';
  // 记住展开状态：从练习返回时能恢复原样
  if(topic){
    if(open) EXPANDED.delete(topic); else EXPANDED.add(topic);
  }
}

function findItem(kpId){
  if(!OUTLINE) return null;
  const scan = arr => (arr || []).find(x => x.kp_id === kpId);
  for(const g of OUTLINE.groups){
    const hit = scan(g.items);
    if(hit) return hit;
    for(const sg of (g.subgroups || [])){
      const h2 = scan(sg.items);
      if(h2) return h2;
    }
  }
  return scan(OUTLINE.ungrouped);
}

function openEdit(kpId){
  const it = findItem(kpId);
  const box = $('edit_' + kpId);
  if(!it || !box) return;
  if(box.innerHTML){ box.innerHTML = ''; return; }   // 再点一次收起

  const pts = it.points_list || [];
  box.innerHTML = `<div class="editbox">
    <div id="prof_${kpId}" class="muted" style="margin-bottom:10px"></div>
    <label>名称</label><input id="e_name_${kpId}" value="${esc(it.name)}">
    <label>简释</label><textarea id="e_brief_${kpId}" rows="3">${esc(it.brief)}</textarea>
    <label>学习目标（读完要能讲清什么）</label><input id="e_obj_${kpId}" value="${esc(it.objective || '')}">
    <label>考察要点（勾选 = 复述必须讲到；改文字不动编号，已有学习记录不受影响）</label>
    ${pts.length
      ? pts.map(p => `<div style="display:flex;gap:7px;align-items:center;margin-bottom:5px">
          <input type="checkbox" id="m_${kpId}_${p.ref}" ${p.must ? 'checked' : ''} title="取消勾选 = 讲到更好，漏了不算没讲清">
          <input id="e_pt_${kpId}_${p.ref}" value="${esc(p.content)}" style="flex:1">
          <button class="linkbtn danger" onclick="delPoint('${kpId}','${p.ref}')">删</button>
        </div>`).join('')
      : '<div class="muted">这个知识点没有要点</div>'}
    <div style="display:flex;gap:7px;margin-top:8px">
      <input id="e_new_${kpId}" placeholder="新增一条考察要点…" style="flex:1">
      <button class="seg-btn" onclick="addPoint('${kpId}')">添加</button>
    </div>
    <div class="row" style="margin-top:10px">
      <button class="primary" onclick="saveEdit('${kpId}')">保存</button>
      <button onclick="$('edit_${kpId}').innerHTML=''">取消</button>
    </div>
  </div>`;
  loadProfile(kpId);
}

async function saveEdit(kpId){
  const it = findItem(kpId);
  if(!it) return;
  try{
    await api('/api/knowledge_points/' + kpId, {
      name: $('e_name_' + kpId).value,
      brief: $('e_brief_' + kpId).value,
      learning_objective: $('e_obj_' + kpId).value,
    }, 'PATCH');

    for(const p of (it.points_list || [])){
      const el = $('e_pt_' + kpId + '_' + p.ref);
      const cb = $('m_' + kpId + '_' + p.ref);
      const body = {};
      if(el && el.value.trim() && el.value.trim() !== p.content) body.text = el.value;
      if(cb && cb.checked !== !!p.must) body.must = cb.checked;
      if(Object.keys(body).length){
        await api('/api/key_points/' + kpId + '/' + p.ref, body, 'PATCH');
      }
    }
    await openOutline(OUTLINE.chapter.id);
    openEdit(kpId);
  }catch(e){ alert(e.message); }
}

async function delPoint(kpId, ref){
  if(!confirm('删除这条考察要点？\n\n已有学习记录不受影响，但之后的判定不再考察这一条。')) return;
  try{
    await api('/api/key_points/' + kpId + '/' + ref, null, 'DELETE');
    await openOutline(OUTLINE.chapter.id);
    openEdit(kpId);
  }catch(e){ alert(e.message); }
}

async function addPoint(kpId){
  const inp = $('e_new_' + kpId);
  if(!inp || !inp.value.trim()) return;
  try{
    await api('/api/knowledge_points/' + kpId + '/key_points',
      {text: inp.value, must: true}, 'POST');
    await openOutline(OUTLINE.chapter.id);
    openEdit(kpId);
  }catch(e){ alert(e.message); }
}

async function delKp(kpId){
  if(!confirm('删除这个知识点？\n\n学习记录和原文证据都会保留，之后可以从「已删除」里恢复。')) return;
  try{
    await api('/api/knowledge_points/' + kpId, null, 'DELETE');
    await openOutline(OUTLINE.chapter.id);
  }catch(e){ alert(e.message); }
}

async function restoreKp(kpId){
  try{
    await api('/api/knowledge_points/' + kpId + '/restore', null, 'POST');
    await openOutline(OUTLINE.chapter.id);
  }catch(e){ alert(e.message); }
}

function toggleSub(i, j){
  const box = $('sgrp' + i + '_' + j);
  const caret = $('scaret' + i + '_' + j);
  if(!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : 'block';
  if(caret) caret.textContent = open ? '▸' : '▾';
}

function startFrom(kpId){ start(OUTLINE.chapter.id, kpId); }

async function start(chapterId, startKpId){
  try{
    $('err').textContent = '';
    const ch = CHAPTERS.find(c => c.id === chapterId);

    // 学过一部分的章节，先问用户：重头学，还是接着上次
    if(ch && ch.kp_done > 0 && !startKpId){
      const redo = confirm(`这一章已有 ${ch.kp_done} 个知识点学过。\n\n确定 = 清零，重头学一遍\n取消 = 保留进度，接着学`);
      if(redo){
        await api('/api/chapters/' + chapterId + '/reset', {});
        ch.kp_done = 0;
      }
    }

    // 抽取要跑几十批，给个进度，否则十几分钟没有任何反馈
    if(progTimer){ clearInterval(progTimer); }
    progTimer = setInterval(async () => {
      try{
        const p = await fetch('/api/chapters/' + chapterId + '/extract_progress').then(r => r.json());
        if(p && p.total){
          $('busy').textContent = `· 正在抽取知识点 ${p.done}/${p.total} 批…`;
        }
      }catch(e){}
    }, 2000);

    const r = await api('/api/sessions', {
      book_id: BOOK.id, chapter_id: chapterId, start_kp_id: startKpId || null,
    });
    SID = r.session_id;
    render(r);
  }catch(e){ fail(e); }
  finally{
    if(progTimer){ clearInterval(progTimer); progTimer = null; }
    $('busy').textContent = '· 正在请求模型…';
  }
}

let progTimer = null;

async function send(event, payload){
  try{
    $('err').textContent = '';
    const r = await api(`/api/sessions/${SID}/event`, {event, payload: payload || {}});
    if(r.error){ $('err').textContent = r.error; return; }
    render(r);
  }catch(e){ fail(e); }
}

const LEVEL_TEXT = {unread:'未开始', clear:'已讲清', needs_review:'待复习'};

function kpCard(kp, extra, progress){
  if(!kp) return '';
  const badge = kp.level === 'clear' ? '<span class="tag clear">本轮已讲清</span>'
              : kp.level === 'needs_review' ? '<span class="tag needs_review">待复习</span>' : '';
  const step = progress ? `第 ${progress.index} / ${progress.total} 个 · ` : '';
  return `<div class="card">
    <div class="badge">${step}当前知识点 ${badge}</div>
    <div class="kp-name">${esc(kp.name)}</div>
    ${kp.objective ? `<div class="muted" style="margin-bottom:10px">读完你要能讲清：${esc(kp.objective)}</div>` : ''}
    <div class="brief">${esc(kp.brief)}</div>
    <div class="src">${(kp.source||[]).map(s =>
      `<div><b>教材 p${esc(s.page_label)}</b> · ${esc(s.excerpt).slice(0,220)}…</div>`).join('')}</div>
    ${extra || ''}
  </div>`;
}

function render(p){
  const stage = $('stage');

  if(p.state === 'PLAN'){
    window._plan = p;
    const par = p.params || {mode:'smart', target_minutes:20, max_kp:4};
    const seg = (label, opts, cur, key) => `
      <div class="seg"><span class="seg-label">${label}</span>
        ${opts.map(o => `<button class="seg-btn ${String(cur) === String(o[0]) ? 'on' : ''}"
            onclick="replan('${key}','${o[0]}')">${o[1]}</button>`).join('')}
      </div>`;
    const items = (p.items || []).map(it => `
      <div class="plan-item ${it.current ? 'current' : ''}">
        <span class="plan-idx">${it.index}</span>
        <span class="plan-name">${esc(it.name)}</span>
        <span class="plan-min">约 ${it.minutes} 分钟</span>
        <span class="tag ${it.level === 'unread' ? '' : esc(it.level)}">${esc(LEVEL_TEXT[it.level] || '未开始')}</span>
      </div>`).join('');
    const label = (p.actions && p.actions[0] && p.actions[0].label) || '开始本轮';
    const modeText = {smart:'智能划分', by_count:'按个数划分', whole:'整章一轮'}[par.mode] || '智能划分';
    stage.innerHTML = `<div class="card">
      <div class="badge">本轮计划 · ${esc(modeText)}</div>
      <div class="kp-name">${esc(p.chapter_title || '')}</div>
      <div class="muted">本轮 ${p.round_size} 个知识点 · 约 ${p.minutes} 分钟${p.remaining ? ` · 本章还剩 ${p.remaining} 个` : ''}</div>
      <div class="plan-list">${items}</div>
      <div class="settings">
        ${seg('目标时长', [[15,'15 分钟'],[20,'20 分钟'],[25,'25 分钟']], par.target_minutes, 'target')}
        ${seg('每轮上限', [[3,'最多 3 个'],[4,'最多 4 个'],[5,'最多 5 个']], par.max_kp, 'max_kp')}
        ${seg('划分方式', [['smart','智能'],['by_count','按个数'],['whole','整章一轮']], par.mode, 'mode')}
      </div>
      ${p.warn ? `<div class="fb" style="border-left:3px solid var(--warn)">${esc(p.warn)}</div>` : ''}
      <div class="fb" style="margin-top:10px">${esc(p.scope_note || '')}</div>
      ${p.review_available ? `<div class="fb" style="border-left:3px solid var(--warn)">
        本章有 ${p.review_available} 个知识点标记为「待复习」。
        <button class="seg-btn" style="margin-left:8px" onclick="send('review_round')">只复习这些</button>
      </div>` : ''}
      <div class="row"><button class="primary" onclick="send('plan_ready')">${esc(label)}</button></div>
    </div>`;
    return;
  }

  if(p.state === 'READ'){
    const s = p.scaffold;
    const tagMap = {analogy:'换一种讲法', prerequisite:'先补一个基础概念', explain:'看一段教材原文'};
    const scaffold = s ? `<div class="scaffold">
        <div class="scaffold-tag">${esc(tagMap[s.kind] || '换一种讲法')}${s.degraded ? ' · 已降级为原文' : ''}</div>
        ${s.title ? `<div class="kp-name" style="font-size:17px;margin:0 0 10px">${esc(s.title)}</div>` : ''}
        <div class="brief">${esc(s.content)}</div>
        ${s.relation ? `<div class="relation">↳ 对应关系：${esc(s.relation)}</div>` : ''}
      </div>` : '';
    const actions = (p.actions || []).map(a =>
      `<button class="${a.event === 'user_understood' ? 'primary' : (a.event === 'user_unsure' ? 'warn' : '')}" onclick="send('${a.event}')">${esc(a.label)}</button>`
    ).join('');
    const j = (!s && p.last_judgement) ? `<div class="fb" style="margin-top:14px">
        <b>「${esc(p.last_judgement.kp_name || '')}」判为已讲清</b><br>
        判定依据：${(p.last_judgement.evidence || []).map(e =>
          `${esc(e.ref)}「${esc((e.excerpt || '').slice(0, 40))}」`).join('、') || '（没有可核验引文）'}
        <div class="muted" style="margin-top:6px">${esc(p.last_judgement.note || '')}</div>
      </div>` : '';
    const hintNote = (!s && p.hint) ? `<div class="fb" style="border-left:3px solid var(--warn)">${esc(p.hint)}</div>` : '';
    stage.innerHTML = kpCard(p.kp, scaffold + j + hintNote + `
      <div class="row">${actions || `
        <button class="primary" onclick="send('user_understood')">我懂了，讲一遍</button>
        <button class="warn" onclick="send('user_unsure')">我不确定</button>`}</div>`, p.progress);
  }
  else if(p.state === 'RECALL'){
    stage.innerHTML = kpCard(p.kp, `
      <div class="fb" style="margin-top:16px">${esc(p.prompt || '用你自己的话讲一遍。')}</div>
      <div style="margin-top:14px"><textarea id="recall" placeholder="讲给一个没学过的人听……"></textarea></div>
      <button id="recBtn" class="seg-btn" style="margin-top:8px;padding:12px 18px"
        onmousedown="startRecording()" onmouseup="stopRecording()"
        ontouchstart="event.preventDefault();startRecording()" ontouchend="stopRecording()">按住说话</button>
      <label style="font-size:13px;margin-top:8px;display:block"><input type="checkbox" id="useCorrection"> 大模型纠错（转写后自动纠正近音字，会多花几秒）</label>
      <div class="muted" style="margin-top:6px">识别结果可以改，再提交判定。</div>
      <div class="muted" style="margin-top:10px">你觉得自己这次讲得怎么样？（可选）</div>
      <div class="row" style="margin-top:6px;gap:14px">
        <label style="font-size:13px"><input type="radio" name="conf" value="confident"> 比较确定</label>
        <label style="font-size:13px"><input type="radio" name="conf" value="unsure"> 不太确定</label>
        <label style="font-size:13px"><input type="radio" name="conf" value="guessing"> 基本靠猜</label>
      </div>
      <div class="row"><button class="primary" onclick="submitRecall()">提交复述</button></div>`, p.progress);
  }
  else if(p.state === 'PROBE'){
    const lvl = p.hint_level || p.depth || 1;
    const lvlText = {1:'直接回忆', 2:'给点线索', 3:'拆小一步'}[lvl] || '';
    // 自信度校准：学生自评 vs 实际判定
    const conf = p.self_confidence;
    const hasMissed = (p.missed_refs || []).length > 0;
    let confNote = '';
    if(conf === 'confident' && hasMissed) confNote = '你之前觉得比较确定，但实际漏了要点——可能存在理解盲区。';
    else if(conf === 'confident' && !hasMissed) confNote = '自我判断准确：你觉得确定，也确实讲全了。';
    else if(conf === 'unsure' && !hasMissed) confNote = '实际理解比你自己想的好。';
    else if(conf === 'unsure' && hasMissed) confNote = '符合你的判断：确实还有遗漏。';
    else if(conf === 'guessing') confNote = '这次基本靠猜——下次先想清楚再讲，别依赖运气。';
    // 判定详情：讲到的 + 遗漏的，遗漏的每条可申诉「其实讲到了」
    const detail = (p.missed_detail && p.missed_detail.length)
      ? `<div class="fb" style="border-left:3px solid var(--warn);margin-top:10px">
          <div class="muted" style="margin-bottom:6px">判定详情</div>
          ${(p.covered_detail || []).map(d => `<div style="margin:3px 0"><span style="color:#12b76a">✓</span> ${esc(d.text)}${d.excerpt ? ` <span class="muted">（你的原话：「${esc(d.excerpt)}」）</span>` : ''}</div>`).join('')}
          ${p.missed_detail.map(d => `<div style="margin:3px 0"><span style="color:#f76707">✗</span> ${esc(d.text)}
            ${p.attempt_id ? `<button class="seg-btn" style="margin-left:8px" onclick="appeal('${p.attempt_id}','${d.ref}')">我其实讲到了</button>` : ''}
          </div>`).join('')}
        </div>` : '';
    stage.innerHTML = `<div class="card">
      <div class="badge">追问 · 第 ${lvl} 层${lvlText ? ' · ' + lvlText : ''}</div>
      ${p.feedback ? `<div class="fb">${esc(p.feedback)}</div>` : ''}
      ${confNote ? `<div class="fb" style="border-left:3px solid #528bff">${confNote}</div>` : ''}
      ${detail}
      ${p.target_text ? `<div class="muted" style="margin:12px 0 4px">这一层只补这一点：「${esc(p.target_text)}」</div>` : ''}
      <div class="q">${esc(p.question || '')}</div>
      <textarea id="answer" placeholder="试着用自己的话回答，答不上来也没关系"></textarea>
      <div class="row">
        <button class="primary" onclick="submitAnswer()">提交回答</button>
        <button onclick="correction()">我想说的其实是……</button>
      </div>
      <div class="muted" style="margin-top:10px">判定只输出「提到/遗漏」，不给分数；判定不可靠时走澄清，不判讲清。</div>
    </div>`;
  }
  else if(p.state === 'FALLBACK'){
    // 「回看原文」走本地滚动+高亮，不发请求——这个页面本来就显示着原文，
    // 发请求返回的是同样内容，用户会以为点了没反应
    const acts = (p.actions || [{event:'fallback_done', label:'继续'}]).map(a =>
      a.event === 'view_source'
        ? `<button onclick="showSource()">${esc(a.label)}</button>`
        : `<button class="${a.event === 'fallback_done' ? 'primary' : ''}" onclick="send('${a.event}')">${esc(a.label)}</button>`
    ).join('');
    stage.innerHTML = `<div class="card">
      <div class="badge">这一条先暂存 · 待复习</div>
      <div class="kp-name">${esc(p.kp ? p.kp.name : '')}</div>
      <div class="brief">${esc(p.explain || '')}</div>
      <div class="src" id="srcBlock">${(p.cite||[]).map(s =>
        `<div><b>教材 p${esc(s.page_label)}</b> · ${esc(s.excerpt)}</div>`).join('')}</div>
      <div class="fb" style="margin-top:16px">${esc(p.note || '')}</div>
      <div class="row">${acts}</div>
    </div>`;
  }
  else if(p.state === 'SUMMARY' || p.state === 'COMPLETED'){
    const done = p.state === 'COMPLETED';
    CURRENT_KP_STATUS = p.kp_status || [];
    const nextBtn = p.next_hint
      ? `<button class="primary" onclick="send('next_round')">开始下一轮</button>` : '';
    const confirmBtn = done ? '' : `<button onclick="send('confirm')">结束本轮</button>`;

    const block = (title, names, cls, extra) => `
      <div class="muted" style="margin-top:12px">${title}${names.length ? ' · ' + names.length + ' 个' : ''}</div>
      ${names.length
        ? `<ul>${names.map((n, idx) => `<li>${esc(n)}${extra ? extra(idx) : ''}</li>`).join('')}</ul>`
        : `<div class="muted" style="margin-left:2px">—</div>`}`;

    // 「练一道」对**所有**状态的知识点都开放：待复习的更需要练，
    // 没来得及的也可以通过做题先找找感觉。
    const btnsFor = (name) => {
      const k = (p.kp_status || []).find(x => x.name === name);
      if(!k) return '';
      // 待复习的点，练一道时定向考察它上次遗漏的第一个要点（定向补救）
      const target = (k.missed_refs && k.missed_refs.length) ? k.missed_refs[0] : null;
      const targetArg = target ? `'${target}'` : 'null';
      const practice = ` <button class="seg-btn" onclick="practiceVariant('${k.kp_id}', {kind:'summary'}, ${targetArg})">练一道</button>`;
      const undo = k.level === 'clear'
        ? ` <button class="seg-btn" onclick="markReview('${k.kp_id}')">判错了</button>` : '';
      return undo + practice;
    };

    stage.innerHTML = `<div class="card">
      <div class="badge">${done ? '本轮已结束' : '本轮小结'}</div>

      <div class="row" style="gap:18px;margin:6px 0 4px">
        <div><b style="font-size:20px">${(p.clear_names||[]).length}</b>
          <span class="muted">/${p.round_total || (p.clear_names||[]).length + (p.review_names||[]).length + (p.untouched_names||[]).length} 个讲清</span></div>
        <div><b style="font-size:20px">${p.minutes || 0}</b> <span class="muted">分钟</span></div>
      </div>

      ${block('已讲清', p.clear_names || [], 'clear', n => btnsFor((p.clear_names || [])[n]))}
      ${block('待复习', p.review_names || [], 'review', n => btnsFor((p.review_names || [])[n]))}
      ${block('没来得及', p.untouched_names || [], 'unread', n => btnsFor((p.untouched_names || [])[n]))}

      ${(p.milestones || []).length
        ? `<div class="fb" style="border-left:3px solid var(--ok);margin-top:14px">
             已达成：${p.milestones.map(esc).join('、')}</div>` : ''}

      ${p.next_name
        ? `<div class="fb">下次可以从「${esc(p.next_name)}」继续。</div>`
        : `<div class="fb">本章的知识点都读完了，可以在上面选其他章节继续。</div>`}
      ${p.review_available ? `<div class="fb" style="border-left:3px solid var(--warn)">
        还有 ${p.review_available} 个知识点没讲透。
        <button class="seg-btn" style="margin-left:8px" onclick="send('review_round')">只复习这些</button>
      </div>` : ''}
      ${p.error ? `<div class="fb" style="border-left:3px solid var(--warn)">${esc(p.error)}</div>` : ''}
      <div id="reviewQueueBox"></div>
      <div class="row">
        ${nextBtn}${confirmBtn}
        <button onclick="loadTrace()">看状态轨迹</button>
      </div>
    </div>`;
    loadReviewQueue(p.chapter_id);
  }
  else if(p.state === 'PAUSED'){
    const clearn = (p.clear || []).length;
    stage.innerHTML = `<div class="card">
      <div class="badge">已保存进度</div>
      <div class="muted" style="margin:8px 0">
        这次学了 <b>${p.minutes || 0}</b> 分钟，讲清了 <b>${clearn}</b> 个知识点。
      </div>
      ${clearn ? `<ul>${(p.clear || []).map(n => `<li>${esc(n)}</li>`).join('')}</ul>` : ''}
      ${p.next_name
        ? `<div class="fb">下次从「${esc(p.next_name)}」继续就行。</div>`
        : `<div class="fb">这一章的知识点都学过了。</div>`}
      <div class="muted" style="margin-top:10px">今天先到这里也可以，进度都存着。</div>
      <div class="row" style="margin-top:12px">
        <button class="primary" onclick="send('resume')">继续学</button>
        <button onclick="location.reload()">回到书架</button>
      </div>
    </div>`;
  }
  else {
    stage.innerHTML = `<div class="card"><div class="muted">state = ${esc(p.state)}</div></div>`;
  }

  // 学习中的页面都给一个"先歇会儿"的出口，随时能停，进度会存
  if(['READ', 'RECALL', 'PROBE', 'FALLBACK'].includes(p.state)){
    const bar = document.createElement('div');
    bar.className = 'row';
    bar.style.cssText = 'margin-top:6px;justify-content:flex-end';
    bar.innerHTML = `<button class="seg-btn" onclick="send('pause')">先歇会儿</button>`;
    stage.appendChild(bar);
  }
}

function markReview(kpId){
  send('mark_review', {kp_id: kpId});
}

function replan(key, value){
  const p = window._plan || {};
  const par = p.params || {mode:'smart', target_minutes:20, max_kp:4};
  const payload = {mode: par.mode, target_minutes: par.target_minutes, max_kp: par.max_kp};
  if(key === 'mode') payload.mode = value;
  if(key === 'target') payload.target_minutes = parseInt(value, 10);
  if(key === 'max_kp') payload.max_kp = parseInt(value, 10);
  send('replan', payload);
}

let RECORDER = null, REC_CHUNKS = [], REC_STREAM = null;

async function startRecording(){
  if(!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    alert('浏览器不支持录音，请用 Chrome / Edge'); return;
  }
  try{
    // 关回声消除 + 噪声抑制：这两项 WebRTC 处理对语音识别有害，会削掉清辅音（s/sh/f/x）
    REC_STREAM = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: true }
    });
    RECORDER = new MediaRecorder(REC_STREAM);
    REC_CHUNKS = [];
    RECORDER.ondataavailable = e => { if(e.data && e.data.size) REC_CHUNKS.push(e.data); };
    RECORDER.onstop = async () => {
      if(REC_STREAM){ REC_STREAM.getTracks().forEach(t => t.stop()); }
      await transcribeAudio(new Blob(REC_CHUNKS, {type: RECORDER.mimeType || 'audio/webm'}));
    };
    RECORDER.start();
    const b = $('recBtn');
    if(b){ b.textContent = '松开结束'; b.classList.add('on'); }
  }catch(e){ alert('无法访问麦克风：' + e.message); }
}

function stopRecording(){
  if(RECORDER && RECORDER.state !== 'inactive'){ RECORDER.stop(); }
}

// 把 webm/opus 转成 16kHz 单声道 PCM WAV（faster-whisper 最稳的输入格式）
function encodeWav(samples, sampleRate){
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const w = (o, t) => { for(let i = 0; i < t.length; i++) view.setUint8(o + i, t.charCodeAt(i)); };
  w(0, 'RIFF'); view.setUint32(4, 36 + samples.length * 2, true); w(8, 'WAVE');
  w(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true); w(36, 'data');
  view.setUint32(40, samples.length * 2, true);
  let o = 44;
  for(let i = 0; i < samples.length; i++){
    const v = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(o, v < 0 ? v * 0x8000 : v * 0x7fff, true); o += 2;
  }
  return buffer;
}

async function blobToWav(blob){
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if(!AudioCtx) throw new Error('浏览器不支持 Web Audio，无法转换录音格式');
  const ctx = new AudioCtx();
  const decoded = await ctx.decodeAudioData(await blob.arrayBuffer());
  const rate = 16000;
  const length = Math.max(1, Math.ceil(decoded.duration * rate));
  const offline = new OfflineAudioContext(1, length, rate);
  const src = offline.createBufferSource();
  src.buffer = decoded; src.connect(offline.destination); src.start(0);
  const rendered = await offline.startRendering();
  return new Blob([encodeWav(rendered.getChannelData(0), rate)], {type: 'audio/wav'});
}

async function transcribeAudio(blob){
  const b = $('recBtn');
  try{
    if(b) b.innerHTML = '<span class="spin"></span>识别中…';
    const wav = await blobToWav(blob);
    const fd = new FormData();
    fd.append('file', wav, 'rec.wav');
    const r = await fetch('/api/asr', {method: 'POST', body: fd});
    const data = await r.json();
    if(data && data.text){
      let t = data.text;
      const cb = $('useCorrection');
      if(cb && cb.checked){
        if(b) b.innerHTML = '<span class="spin"></span>纠错中…';
        t = await correctText(t);
      }
      const ta = $('recall');
      ta.value = (ta.value ? ta.value + '\n' : '') + t;
    } else if(data && data.detail){
      alert('识别失败：' + data.detail);
    }
  }catch(e){ alert('识别失败：' + e.message); }
  finally{ if(b){ b.textContent = '按住说话'; b.classList.remove('on'); } }
}

async function correctText(text){
  try{
    const r = await api('/api/asr/correct', {text}, 'POST');
    return (r && r.text) ? r.text : text;
  }catch(e){ return text; }
}

function submitRecall(){
  const t = ($('recall').value || '').trim();
  if(t.length < 2){ $('err').textContent = '先用一两句话说一下你的理解'; return; }
  const conf = document.querySelector('input[name="conf"]:checked');
  const payload = {user_text: t};
  if(conf) payload.self_confidence = conf.value;
  send('submit_recall', payload);
}
function submitAnswer(){
  const t = ($('answer').value || '').trim();
  if(t.length < 2){ $('err').textContent = '用一句话回答，答不上来也没关系'; return; }
  send('probe_answer', {user_text: t});
}
function correction(){
  const t = prompt('补充说明你想表达的意思：');
  if(t && t.trim()) send('user_correction', {user_text: t.trim()});
}
async function loadTrace(){
  if(!SID){ $('err').textContent = '先开始一轮会话'; return; }
  try{
    const d = await api(`/api/sessions/${SID}/trace`);
    $('provider').textContent = 'provider: ' + d.provider;
    const lines = d.steps.map(s => `${String(s.seq).padStart(2,' ')}. ${s.from_state} --[${s.event}]--> ${s.to_state}`).join('\n');
    const calls = d.calls.map(c => `${c.stage}: ${c.n} 次 (失败 ${c.failed}, token ${c.tin}/${c.tout})`).join('\n');
    $('stage').innerHTML = `<div class="card"><div class="badge">状态轨迹（后端权威）</div>
      <div class="trace">${esc(lines)}</div>
      <div class="badge" style="margin-top:18px">模型调用（实测）</div>
      <div class="trace">${esc(calls)}</div></div>`;
  }catch(e){ fail(e); }
}

fetch('/api/config').then(r=>r.json()).then(c=>{
  $('provider').textContent = 'provider: ' + c.provider;
  if(c.mock){ $('mockBanner').style.display = 'block'; }
}).catch(()=>{});
loadShelf();
// ---------------------------------------------------------------- 变式出题
let VARIANT = null;

async function practiceVariant(kpId, from, targetRef){
  try{
    // 记住从哪里进来的，"返回上一级"按它决定去哪
    PRACTICE_FROM = from || (SID ? {kind: 'summary'} : {kind: 'shelf'});
    // targetRef 传 p1/p2 时只针对该遗漏要点出题（复述失败后的定向补救）
    const body = targetRef ? {target_ref: targetRef} : {};
    VARIANT = await api('/api/knowledge_points/' + kpId + '/variant', body, 'POST');
    // 从章节总览进来时，先把列表收起来，否则题目写在下面看不见
    if($('outlineView')) $('outlineView').style.display = 'none';
    if($('chapterView')) $('chapterView').style.display = 'none';
    renderVariant(kpId);
    const box = $('stage');
    if(box) box.scrollIntoView({behavior: 'smooth', block: 'start'});
  }catch(e){ alert(e.message); }
}

function practiceBack(){
  const f = PRACTICE_FROM || {kind: 'shelf'};
  if(f.kind === 'summary' && SID){ backToSession(); return; }
  if(f.kind === 'outline' && OUTLINE){ openOutline(OUTLINE.chapter.id); return; }
  location.reload();
}

async function appeal(attemptId, ref){
  const note = (prompt('你觉得自己其实讲到了这一条。请补充：你刚才哪句话讲到了？（可留空，凭原复述复核）') || '').trim();
  if(!note && !confirm('没有补充说明，系统将凭你原来的复述重新复核，可能还是维持原判。确定吗？')) return;
  try{
    const r = await api('/api/recall_attempts/' + attemptId + '/appeal', {target_ref: ref, note: note}, 'POST');
    if(r.covered){
      alert('判定已更正：这一条算你讲到了。' + (r.reason ? '\n\n' + r.reason : ''));
    } else if(r.verdict === 'pending'){
      alert('这次复核没成功，先维持原判。');
    } else {
      alert('复核后维持原判：这一条确实还没讲到。' + (r.reason ? '\n\n' + r.reason : ''));
    }
    backToSession();
  }catch(e){ alert(e.message); }
}

async function loadReviewQueue(chapterId){
  if(!chapterId) return;
  try{
    const q = await api('/api/chapters/' + chapterId + '/review_queue');
    const box = $('reviewQueueBox');
    if(!box) return;
    if(!q.today.length && !q.revisit.length){ return; }
    const li = (x) => `<li>${esc(x.name)} <span class="muted">· ${esc(x.reason)}</span>
      <button class="seg-btn" onclick="practiceVariant('${x.kp_id}', {kind:'summary'})">练一道</button></li>`;
    box.innerHTML = `<div class="fb" style="border-left:3px solid var(--warn);margin-top:12px">
      <b>复习队列</b>
      ${q.today.length ? `<div class="muted" style="margin:6px 0">今日建议复习（${q.today.length}）</div><ul>${q.today.map(li).join('')}</ul>` : ''}
      ${q.revisit.length ? `<div class="muted" style="margin:6px 0">建议回顾（${q.revisit.length}）</div><ul>${q.revisit.map(li).join('')}</ul>` : ''}
    </div>`;
  }catch(e){}
}

async function loadProfile(kpId){
  try{
    const p = await api('/api/knowledge_points/' + kpId + '/profile');
    const box = $('prof_' + kpId);
    if(!box) return;
    const U = {verified:'已复述验证', needs_review:'待复习', partial:'部分验证', not_verified:'未验证'}[p.understanding.status] || '未验证';
    const A = {verified:'已练习验证', partial:'部分练习', not_verified:'未练习'}[p.application.status] || '未练习';
    box.innerHTML = `<div class="fb" style="border-left:3px solid var(--brand);margin:0 0 4px">
      <div>理解：<b>${U}</b>（复述 ${p.understanding.recall_count} 次 · 追问 ${p.understanding.probe_count} 次）</div>
      <div>应用：<b>${A}</b>（练习 ${p.application.attempt_count} 次 · 答对 ${p.application.correct_count}）</div>
    </div>`;
  }catch(e){}
}

function showSource(){
  const src = document.getElementById('srcBlock');
  if(!src) return;
  src.scrollIntoView({behavior:'smooth', block:'start'});
  src.style.background = '#fff8f0';
  setTimeout(() => { src.style.background = ''; }, 2000);
}

async function confirmMastery(kpId){
  if(!confirm('确认已经掌握这个知识点？\n\n这会标记为「练习确认」，和复述验证通过是分开记的。')) return;
  try{
    await api('/api/knowledge_points/' + kpId + '/confirm_mastery', null, 'POST');
    alert('已标记为掌握（来源：练习确认）');
    practiceBack();
  }catch(e){ alert(e.message); }
}

function renderVariant(kpId){
  const kp = (CURRENT_KP_STATUS || []).find(k => k.kp_id === kpId);
  stage.innerHTML = `<div class="card">
    <div class="badge">换个角度练一道</div>
    <div class="muted" style="margin:6px 0 10px">${esc(kp ? kp.name : '')}</div>
    <div class="fb">${esc(VARIANT.question)}</div>
    <textarea id="vaText" rows="5" style="width:100%;font:inherit;padding:10px;border:1px solid var(--line);border-radius:8px;box-sizing:border-box"
      placeholder="按你自己的理解回答，不用套原文"></textarea>
    <div class="row" style="margin-top:12px">
      <button class="primary" onclick="submitVariant()">提交</button>
      ${SID ? `<button onclick="backToSession()">回到本轮小结</button>` : ''}
      ${OUTLINE ? `<button class="seg-btn" onclick="openOutline('${OUTLINE.chapter.id}')">回到章节</button>` : ''}
      <button onclick="location.reload()">回到书架</button>
    </div>
  </div>`;
}

async function submitVariant(){
  const el = $('vaText');
  const text = (el && el.value || '').trim();
  if(text.length < 2){ alert('先写点你的想法'); return; }
  try{
    const r = await api('/api/variants/' + VARIANT.id + '/answer', {text});
    showVariantResult(r);
  }catch(e){ alert(e.message); }
}

function showVariantResult(r){
  const map = {correct: '答对了', partial: '答对一半', wrong: '没答对', unknown: '没判出来'};
  const color = r.verdict === 'correct' ? 'var(--ok)' : 'var(--warn)';
  stage.innerHTML = `<div class="card">
    <div class="badge">${map[r.verdict] || r.verdict}</div>
    <div class="fb" style="border-left:3px solid ${color}">${esc(r.feedback || '')}</div>
    <div class="muted" style="margin-top:14px">参考答案</div>
    <div class="fb">${esc(r.answer || '')}</div>
    ${r.verdict && r.verdict !== 'correct'
      ? `<div class="fb" style="border-left:3px solid var(--warn)">
           这道没做对。它不会改变你的学习状态——练习失败只记录在这里，不推翻复述结论。
           ${r.level === 'needs_review' ? '这个点本来就在「待复习」，可以回去再读一遍。' : ''}</div>` : ''}
    ${r.verdict === 'correct' && r.level !== 'clear'
      ? `<div class="fb" style="border-left:3px solid var(--ok)">
           这道练对了，但复述还没验证过。如果你觉得确实想清楚了，可以自己确认：
           <button class="seg-btn" style="margin-left:8px" onclick="confirmMastery('${r.kp_id}')">标记为已掌握</button>
         </div>` : ''}
    ${r.level === 'clear'
      ? `<div class="muted" style="margin-top:8px">
           当前状态：已讲清${r.clear_source === 'practice' ? '（练习确认）' : r.clear_source === 'recall' ? '（复述验证）' : ''}
         </div>` : ''}
    <div class="row">
      ${r.kp_id ? `<button class="seg-btn" onclick="practiceVariant('${r.kp_id}', PRACTICE_FROM)">再练一道</button>` : ''}
      <button class="primary" onclick="practiceBack()">返回上一级</button>
      <button onclick="location.reload()">回到书架</button>
    </div>
  </div>`;
}

async function backToSession(){
  try{
    const r = await api('/api/sessions/' + SID);
    render(r);
  }catch(e){ alert(e.message); }
}

</script>
</body>
</html>
"""
