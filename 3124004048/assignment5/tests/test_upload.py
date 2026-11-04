"""上传与多格式解析测试：txt / epub / docx 端到端走一遍。

    python -m tests.test_upload
"""
from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["APP_DB"] = str(ROOT / "data" / "upload_test.db")
os.environ["LLM_PROVIDER"] = "mock"
_if = ROOT / "data" / "upload_test.db"
if _if.exists():
    _if.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from app.server import app  # noqa: E402

TMP = ROOT / "data" / "_upload_tmp"

TXT_BODY = """第一章 树与二叉树

二叉树是每个节点最多有两个子节点的树结构。

树的高度是指从根节点到最深叶子节点的路径长度。

第二章 平衡二叉树

平衡指任意节点左右子树高度差的绝对值不超过 1。

这样查找能维持在对数级别。
"""


def check(cond: bool, msg: str) -> None:
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def make_txt() -> Path:
    p = TMP / "sample.txt"
    p.write_text(TXT_BODY, encoding="utf-8")
    return p


def make_epub() -> Path:
    container = (
        '<?xml version="1.0"?><container><rootfiles>'
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    opf = (
        '<?xml version="1.0"?><package version="2.0"><manifest>'
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c3" href="c3.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="c1"/><itemref idref="c2"/><itemref idref="c3"/></spine></package>'
    )
    c1 = (
        "<html><body><h2>第1章 树与二叉树</h2><p>二叉树是每个节点最多有两个子节点的树结构。</p>"
        "<p>树的高度是指从根节点到最深叶子节点的路径长度，按边数计算。</p></body></html>"
    )
    c2 = (
        "<html><body><h2>第2章 平衡二叉树</h2><p>平衡指任意节点左右子树高度差的绝对值不超过 1。</p>"
        "<p>这样查找的最坏复杂度能维持在对数级别。</p></body></html>"
    )
    # 第三节故意没有 h1/h2，首行是一大段正文——真实 epub 里很常见
    c3 = (
        "<html><body><p>本书由中国科学院计算技术研究所、软件研究所的专家学者倾心写就，"
        "以图像风格迁移等典型任务为主线。</p><p>全书分为九章，覆盖从芯片到应用的全栈内容。</p></body></html>"
    )
    p = TMP / "sample.epub"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/c1.xhtml", c1)
        zf.writestr("OEBPS/c2.xhtml", c2)
        zf.writestr("OEBPS/c3.xhtml", c3)
    return p


def make_docx() -> Path:
    from docx import Document

    doc = Document()
    doc.add_heading("第一章 树与二叉树", level=1)
    doc.add_paragraph("二叉树是每个节点最多有两个子节点的树结构。")
    doc.add_paragraph("树的高度是指从根节点到最深叶子节点的路径长度，按边数计算。")
    doc.add_heading("第二章 平衡二叉树", level=1)
    doc.add_paragraph("平衡指任意节点左右子树高度差的绝对值不超过 1。")
    doc.add_paragraph("这样查找的最坏复杂度能维持在对数级别。")
    p = TMP / "sample.docx"
    doc.save(str(p))
    return p


def upload(c, path: Path) -> dict:
    with path.open("rb") as fh:
        r = c.post("/api/upload", files={"file": (path.name, fh, "application/octet-stream")})
    if r.status_code != 200:
        raise SystemExit(f"上传失败 {path.name}: {r.status_code} {r.text[:200]}")
    return r.json()


def main() -> None:
    TMP.mkdir(parents=True, exist_ok=True)

    with TestClient(app) as c:
        print("① txt（无结构，章节靠正则切）")
        d = upload(c, make_txt())
        check(d["book"]["status"] == "parsed", f"解析完成，{d['book']['page_count']} 页")
        check(len(d["chapters"]) >= 2, f"识别到 {len(d['chapters'])} 章：{[x['title'] for x in d['chapters']]}")
        check(d["book"]["format"] == "txt", "格式记录为 txt")

        print("② epub（章节来自 spine，比正则可靠）")
        d = upload(c, make_epub())
        titles = [x["title"] for x in d["chapters"]]
        check(d["book"]["status"] == "parsed", f"解析完成，{d['book']['page_count']} 节")
        check(len(d["chapters"]) == 3, f"按 spine 切成 {len(d['chapters'])} 节：{titles}")
        check("树与二叉树" in titles[0], "有 h2 的节，标题取 h2 而不是正文首行")
        check("中国科学院" not in titles[2], f"没标题的节不能拿正文首行当标题：{titles[2]}")
        check(titles[2].startswith("第 3 节"), "无标题时用序号兜底")
        check(d["book"]["format"] == "epub", "格式记录为 epub")

        print("③ docx（章节来自 Heading 样式）")
        d = upload(c, make_docx())
        titles = [x["title"] for x in d["chapters"]]
        check(d["book"]["status"] == "parsed", f"解析完成，{d['book']['page_count']} 节")
        check(len(d["chapters"]) == 2, f"按 Heading 切成 {len(d['chapters'])} 章：{titles}")
        check("平衡二叉树" in titles[1], "第二章标题正确")
        check(d["book"]["format"] == "docx", "格式记录为 docx")

        print("④ 章节下确实生成了原文片段，且带页码")
        from app import db

        conn = db.connect()
        try:
            for ch_id in [d["chapters"][0]["id"]]:
                chunks = db.query(
                    conn, "SELECT page_index, page_label, content FROM source_chunk WHERE chapter_id = ?", (ch_id,)
                )
                check(len(chunks) >= 1, f"生成 {len(chunks)} 个原文片段")
                check(all(ck["content"].strip() for ck in chunks), "片段内容非空")
                first = chunks[0]
                label = first["page_label"] or f"#{first['page_index'] + 1}"
                print(f"     示例：{label} · {first['content'][:34]}…")
        finally:
            conn.close()

        print("⑤ 不支持的格式要被拒")
        bad = TMP / "bad.xyz"
        bad.write_text("x", encoding="utf-8")
        with bad.open("rb") as fh:
            r = c.post("/api/upload", files={"file": ("bad.xyz", fh, "application/octet-stream")})
        check(r.status_code == 400, f"拒绝 .xyz（{r.status_code}）")

        print("⑦ 小段落会被合并，避免片段碎片化（片段数暴涨 = 抽取调用次数暴涨）")
        many = TMP / "many.txt"
        body = "\n\n".join(f"这是第{i}段内容，" + "用于说明的补充文字。" * 10 for i in range(1, 31))
        many.write_text("第一章 测试章节\n\n" + body, encoding="utf-8")
        d = upload(c, many)
        conn = db.connect()
        try:
            n = db.query_one(
                conn, "SELECT COUNT(*) AS n FROM source_chunk WHERE chapter_id = ?", (d["chapters"][0]["id"],)
            )["n"]
        finally:
            conn.close()
        check(n < 10, f"30 个段落合并成 {n} 个片段")

        print("⑥ 空文件要被拒")
        empty = TMP / "empty.txt"
        empty.write_bytes(b"")
        with empty.open("rb") as fh:
            r = c.post("/api/upload", files={"file": ("empty.txt", fh, "text/plain")})
        check(r.status_code == 400, f"拒绝空文件（{r.status_code}）")

    print("\n全部通过。")


if __name__ == "__main__":
    main()
