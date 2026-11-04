"""EPUB 结构诊断：看系统到底从书里读到了什么。

    python -m tools.diag_epub 智能计算系统
    python -m tools.diag_epub 智能计算系统 2.4.2

只读不写，不改任何数据。
"""
from __future__ import annotations

import html
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.ingest import _heading_paths  # noqa: E402


def _find_book(conn, key: str) -> dict:
    if key.startswith("book_"):
        row = db.query_one(conn, "SELECT * FROM book WHERE id = ?", (key,))
    else:
        row = db.query_one(
            conn, "SELECT * FROM book WHERE title LIKE ? ORDER BY rowid DESC LIMIT 1", (f"%{key}%",)
        )
    if not row:
        raise SystemExit(f"找不到这本书：{key}")
    return row


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag)
    return m.group(1) if m else None


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python -m tools.diag_epub <书名关键词> [小节关键词]")
        return 1

    conn = db.connect()
    book = _find_book(conn, argv[1])
    keyword = argv[2] if len(argv) > 2 else ""
    path = ROOT / "data" / book["rel_path"]
    if not path.exists():
        raise SystemExit(f"原文件不在：{path}")

    print(f"书：{book['title']}｜{book['format']}｜{path.name}\n")

    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()

        print("=" * 72)
        print("① 包内文件（前 25 个）")
        for n in names[:25]:
            print("   ", n)
        print(f"   …共 {len(names)} 个文件")

        print("\n" + "=" * 72)
        print("② 导航文档检测（EPUB3 nav / EPUB2 ncx）")
        navs = [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")) and "nav" in n.lower()]
        ncxs = [n for n in names if n.lower().endswith(".ncx")]
        print(f"   nav.xhtml 候选：{navs or '（没有）'}")
        print(f"   toc.ncx   候选：{ncxs or '（没有）'}")
        print(f"   → 当前实现：**不读这两个文件**，只按 opf 的 spine 顺序取正文")

        if ncxs:
            print("\n③ NCX 目录树（如果存在，说明这本书带完整层级）")
            try:
                ncx = zf.read(ncxs[0]).decode("utf-8", "ignore")
                points = re.findall(r"<navPoint\b[^>]*>(.*?)</navPoint>", ncx, re.S)
                for block in points[:8]:
                    label = re.search(r"<text>(.*?)</text>", block, re.S)
                    src = re.search(r'<content\b[^>]*src="([^"]*)"', block)
                    text = html.unescape(label.group(1)).strip() if label else ""
                    print(f"   - {text[:38]:<38} → {src.group(1) if src else '?'}")
                print(f"   …共 {len(points)} 个 navPoint（完整层级在 toc.ncx 里）")
            except KeyError:
                print("   读取失败")

        # 找到关键小节所在的 XHTML
        target = None
        for n in names:
            low = n.lower()
            if not low.endswith((".xhtml", ".html", ".htm")):
                continue
            if "nav" in low or "toc" in low or "cover" in low:
                continue      # 目录/封面不是正文
            raw = zf.read(n).decode("utf-8", "ignore")
            if keyword and keyword in raw:
                target = (n, raw)
                break
        if not target and keyword:
            print(f"\n!! 所有 XHTML 里都没找到「{keyword}」")
        if target:
            name, raw = target
            print("\n" + "=" * 72)
            print(f"④ XHTML 正文结构：{name}")
            heads = re.findall(r"<h([1-6])[^>]*>(.*?)</h\1>", raw, re.S | re.I)
            print(f"   h1~h6 标签 {len(heads)} 个：")
            for lv, txt in heads[:25]:
                t = re.sub(r"<[^>]+>", "", txt)
                t = html.unescape(re.sub(r"\s+", " ", t)).strip()
                print(f"     h{lv}  {t[:50]}")

            body = re.sub(r"<[^>]+>", "\n", raw)
            body = html.unescape(body)
            lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
            print(f"\n   纯文本行 {len(lines)} 行，其中被 _heading_paths 认作标题的：")
            text_only = "\n".join(lines)
            paths = _heading_paths(text_only)
            for off, p in paths:
                print(f"     {' > '.join(p)[:80]}")
            if not paths:
                print("     （一个都没识别出来）")

    # 与数据库中的 chunk 对照
    chapter = db.query_one(
        conn, "SELECT * FROM chapter WHERE book_id = ? AND title LIKE ? ORDER BY order_no LIMIT 1",
        (book["id"], f"%{keyword[:4]}%" if keyword else "%第2章%"),
    )
    if chapter:
        chunks = db.query(
            conn,
            "SELECT paragraph_no, heading_path, length(content) AS n, substr(content, 1, 60) AS head "
            "FROM source_chunk WHERE chapter_id = ? ORDER BY paragraph_no",
            (chapter["id"],),
        )
        print("\n" + "=" * 72)
        print(f"⑤ 数据库里的片段（{chapter['title']}，共 {len(chunks)} 个）")
        for c in chunks:
            p = db.loads(c["heading_path"] or "[]", [])
            print(f"   [{c['paragraph_no']:>2}] {c['n']:>4}字  {' > '.join(p) if p else '(空)'}")
            print(f"        首行：{c['head']}…")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
