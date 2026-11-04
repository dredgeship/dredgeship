"""文档解析：pdf / txt / md / epub / docx → 页 + 章节线索。

设计取舍：
- **epub 和 docx 自带结构**（epub 的 spine 顺序、docx 的 Heading 样式），
  比用正则猜"第X章"可靠得多，所以这两类直接用自带结构切章节；
- **pdf 和 txt 没有可靠结构**，只能按物理页/虚拟页切，章节交给 ingest 的正则 + 后续人工校正；
- epub 没有真正的页码（流式排版），用 spine 序号当 page_index，章节名当 page_label。
  溯源变成"第 3 节《平衡二叉树》"，仍然可定位，不会假装有页码。
"""
from __future__ import annotations

import html
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

LINES_PER_PAGE = 40        # txt/docx 无分页：按行数虚拟分页
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}


@dataclass
class Page:
    index: int
    label: str | None
    text: str


@dataclass
class Parsed:
    pages: list[Page]
    # 每页就是一个章节时，这里给出章节名（长度与 pages 一致）。
    # 为 None 表示"没有可靠结构"，由上层用正则切分。
    page_sections: list[str] | None = field(default=None)


# ---------------------------------------------------------------- 入口

def parse(path: Path, suffix: str) -> Parsed:
    suffix = suffix.lower().lstrip(".")
    if suffix == "pdf":
        return Parsed(pages=_read_pdf(path))
    if suffix == "epub":
        return _read_epub(path)
    if suffix == "docx":
        return _read_docx(path)
    if suffix in {"txt", "md"}:
        return Parsed(pages=_read_plain(path))
    raise ValueError(f"暂不支持的格式: {suffix}")


# ---------------------------------------------------------------- pdf

def _read_pdf(path: Path) -> list[Page]:
    try:
        import pymupdf as fitz          # 新版包名
    except ImportError:                 # pragma: no cover
        try:
            import fitz                 # 旧版兼容
        except ImportError as exc:
            raise RuntimeError("PDF 解析需要 pymupdf：pip install pymupdf") from exc

    pages: list[Page] = []
    with fitz.open(path) as doc:
        for i, page in enumerate(doc):
            pages.append(Page(index=i, label=str(i + 1), text=page.get_text("text")))
    if not pages:
        raise ValueError("PDF 里没有可提取的文字（可能是扫描件，需要 OCR）")
    return pages


# ---------------------------------------------------------------- txt / md

def _read_plain(path: Path) -> list[Page]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    if not text.strip():
        raise ValueError("文件内容为空")
    lines = text.splitlines()
    pages: list[Page] = []
    for i in range(0, len(lines), LINES_PER_PAGE):
        block = "\n".join(lines[i : i + LINES_PER_PAGE])
        pages.append(Page(index=len(pages), label=None, text=block))
    return pages or [Page(index=0, label=None, text=text)]


# ---------------------------------------------------------------- epub

class _TextExtractor(HTMLParser):
    """提取正文，同时记录 h1~h3，用来判断这一节的标题。"""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.headings: list[tuple[str, str]] = []
        self._skip = 0
        self._heading_buf: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self._skip += 1
        if tag in {"h1", "h2", "h3"}:
            self._heading_buf = []
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1
        if tag in {"h1", "h2", "h3"} and self._heading_buf is not None:
            text = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if text:
                self.headings.append((tag, text))
            self._heading_buf = None
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        self.parts.append(data)
        if self._heading_buf is not None:
            self._heading_buf.append(data)

    def text(self) -> str:
        raw = html.unescape("".join(self.parts))
        lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


TITLE_TAIL_PUNCT = "。？！；;?!…、．."


def _title_ok(text: str) -> bool:
    """标题不该是一句话：太长、或以句号问号结尾的，都不是标题。"""
    t = text.strip()
    return 0 < len(t) <= 40 and t[-1] not in TITLE_TAIL_PUNCT


def _clean_title(text: str) -> str:
    """去掉 epub 导航残留在正文开头的「第N节」前缀。"""
    t = re.sub(r"^第\s*\d{1,3}\s*节\s*", "", text.strip())
    return t or text.strip()


def _pick_title(parser: _TextExtractor, raw_html: str, body: str) -> str | None:
    """按可靠性依次尝试：h1 → h2/h3 → <title> → 首行。

    epub 的每个 xhtml 常常没有 h1，首行又是正文段落，直接拿首行会把章节名
    变成一长串宣传语——所以一定要先做形态判断。
    """
    for level in ("h1", "h2", "h3"):
        for tag, text in parser.headings:
            if tag == level and _title_ok(text):
                return _clean_title(text)

    m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.S | re.I)
    if m:
        t = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
        if _title_ok(t):
            return _clean_title(t)

    first = body.splitlines()[0] if body else ""
    if _title_ok(first):
        return _clean_title(first)
    return None


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag)
    return m.group(1) if m else None


def _resolve(base: str, href: str) -> str:
    href = unquote(href)
    return f"{base}/{href}" if base and href else href


def _read_epub(path: Path) -> Parsed:
    """按 spine 顺序取正文，每个 spine 文档一"页" = 一章。"""
    pages: list[Page] = []
    titles: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            container = zf.read("META-INF/container.xml").decode("utf-8", "ignore")
            root = re.search(r"<rootfile\b[^>]*>", container)
            opf_path = (_attr(root.group(0), "full-path") if root else None) or "OEBPS/content.opf"
            opf = zf.read(opf_path).decode("utf-8", "ignore")
            base = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""

            manifest: dict[str, str] = {}
            for tag in re.findall(r"<item\b[^>]*>", opf):
                iid, href = _attr(tag, "id"), _attr(tag, "href")
                if iid and href:
                    manifest[iid] = href

            for tag in re.findall(r"<itemref\b[^>]*>", opf):
                href = manifest.get(_attr(tag, "idref") or "")
                if not href or not href.lower().endswith((".xhtml", ".html", ".htm")):
                    continue
                try:
                    raw = zf.read(_resolve(base, href)).decode("utf-8", "ignore")
                except KeyError:
                    continue
                parser = _TextExtractor()
                parser.feed(raw)
                body = parser.text()
                if len(body) < 30:
                    continue
                # 取不到标题的多半是封面、版权页、目录页——标明"未识别"，让上层归到前置内容，
                # 不要混进正文章节列表里当"第 N 节"
                title = _pick_title(parser, raw, body) or f"第 {len(pages) + 1} 节 · 未识别标题"
                titles.append(title)
                pages.append(Page(index=len(pages), label=title, text=body))
    except KeyError as exc:
        raise ValueError(f"epub 结构异常（缺少 {exc}），可能不是标准 epub 或已加密") from exc

    if not pages:
        raise ValueError("epub 里没有提取到正文")
    return Parsed(pages=pages, page_sections=titles)


# ---------------------------------------------------------------- docx

def _read_docx(path: Path) -> Parsed:
    """用 Heading 样式切章节；没有 Heading 时退化成虚拟分页。"""
    try:
        from docx import Document
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("docx 解析需要 python-docx：pip install python-docx") from exc

    doc = Document(str(path))
    blocks: list[tuple[str, str]] = []   # (style, text)
    for p in doc.paragraphs:
        text = (p.text or "").strip()
        if not text:
            continue
        style = ""
        try:
            style = (p.style.name or "") if p.style is not None else ""
        except Exception:  # noqa: BLE001
            style = ""
        blocks.append((style, text))

    if not blocks:
        raise ValueError("docx 里没有可提取的正文")

    def is_heading(style: str) -> bool:
        s = style.lower()
        return s.startswith("heading") or s.startswith("标题") or s == "title"

    pages: list[Page] = []
    titles: list[str] = []
    buf: list[str] = []
    current = path.stem

    for style, text in blocks:
        if is_heading(style) and buf:
            pages.append(Page(index=len(pages), label=current, text="\n".join(buf)))
            titles.append(current)
            buf = []
        if is_heading(style):
            current = text[:40]
        buf.append(text)
    if buf:
        pages.append(Page(index=len(pages), label=current, text="\n".join(buf)))
        titles.append(current)

    if len(pages) <= 1:
        # 没有 Heading：退回虚拟分页，章节交给上层正则
        text = "\n".join(t for _, t in blocks)
        lines = text.splitlines()
        virt = [
            Page(index=i // LINES_PER_PAGE, label=None, text="\n".join(lines[i : i + LINES_PER_PAGE]))
            for i in range(0, len(lines), LINES_PER_PAGE)
        ]
        return Parsed(pages=virt or [Page(index=0, label=None, text=text)])

    return Parsed(pages=pages, page_sections=titles)
