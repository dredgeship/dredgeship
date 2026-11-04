"""epub → txt（只提文本，作为导入前的转换工具，不进主流程）。

用法：
    python -m tools.epub2txt 你的书.epub data/my_book.txt

说明：
- epub 是 zip + XHTML 集合，spine 决定阅读顺序；
- 这里不做图片、样式、脚注精细化处理，只保证正文和标题顺序正确；
- 转换后的 txt 交给 /api/import，页码会按 40 行虚拟分页（够演示和自用）。
"""
from __future__ import annotations

import html
import re
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path

BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        raw = html.unescape(raw)
        lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag)
    return m.group(1) if m else None


def _resolve(base: str, href: str) -> str:
    from urllib.parse import unquote

    href = unquote(href)
    if not base:
        return href
    return f"{base}/{href}" if href else base


def convert(epub_path: Path) -> list[tuple[str, str]]:
    """返回 [(章节名, 正文)]，顺序与 spine 一致。"""
    with zipfile.ZipFile(epub_path) as zf:
        container = zf.read("META-INF/container.xml").decode("utf-8", "ignore")
        opf_path = _attr(
            re.search(r"<rootfile\b[^>]*>", container).group(0) if re.search(r"<rootfile\b[^>]*>", container) else "",
            "full-path",
        ) or "OEBPS/content.opf"
        opf = zf.read(opf_path).decode("utf-8", "ignore")
        base = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""

        manifest: dict[str, str] = {}
        for tag in re.findall(r"<item\b[^>]*>", opf):
            iid, href = _attr(tag, "id"), _attr(tag, "href")
            if iid and href:
                manifest[iid] = href

        spine = re.findall(r"<itemref\b[^>]*>", opf)
        order: list[str] = []
        for tag in spine:
            idref = _attr(tag, "idref")
            href = manifest.get(idref or "")
            if href and href.lower().endswith((".xhtml", ".html", ".htm")):
                order.append(href)

        chapters: list[tuple[str, str]] = []
        for href in order:
            try:
                raw = zf.read(_resolve(base, href)).decode("utf-8", "ignore")
            except KeyError:
                continue
            parser = _TextExtractor()
            parser.feed(raw)
            body = parser.text()
            if len(body) < 30:
                continue
            title = body.splitlines()[0][:40]
            chapters.append((title, body))
        return chapters


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    src = Path(argv[1])
    dst = Path(argv[2]) if len(argv) > 2 else src.with_suffix(".txt")
    if not src.exists():
        print(f"文件不存在: {src}")
        return 1

    chapters = convert(src)
    if not chapters:
        print("没有提取到正文，可能是不支持的 epub 结构或加密文件")
        return 1

    out: list[str] = []
    for title, body in chapters:
        text = body.strip()
        # 不要再补"第N节"前缀：它会把原本的"第1章 …"标题行变成"第9节 第1章"，
        # 后续按正则切章节时一级标题会全部消失。
        if not text.startswith(title.strip()[:10]):
            text = f"{title}\n\n{text}"
        out.append(text + "\n")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(out), encoding="utf-8")

    total = sum(len(b) for _, b in chapters)
    print(f"OK  提取 {len(chapters)} 节 / {total} 字 → {dst}")
    print("接着可以：POST /api/import  {\"path\": \"%s\", \"title\": \"书名\"}" % dst.as_posix())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
