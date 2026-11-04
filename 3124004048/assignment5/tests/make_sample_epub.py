"""生成一个最小 epub，用于测试 tools/epub2txt.py。

    python -m tests.make_sample_epub
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CONTAINER = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    "<rootfiles>"
    '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
    "</rootfiles></container>"
)

OPF = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
    "<manifest>"
    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>'
    "</manifest>"
    '<spine toc="ncx"><itemref idref="c1"/><itemref idref="c2"/></spine>'
    "</package>"
)

CH1 = (
    "<html><head><title>树</title><style>p{}</style></head><body>"
    "<h2>第1章 树与二叉树</h2>"
    "<p>二叉树是每个节点最多有两个子节点的树结构。</p>"
    "<p>树的高度是指从根节点到最深叶子节点的路径长度。</p>"
    "</body></html>"
)

CH2 = (
    "<html><body><h2>第2章 平衡二叉树</h2>"
    "<p>平衡二叉树的任意节点左右子树高度差的绝对值不超过 1。</p>"
    "<p>这样查找的最坏复杂度能维持在对数级别。</p>"
    "</body></html>"
)


def main() -> int:
    out = ROOT / "data" / "sample.epub"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", CONTAINER)
        zf.writestr("OEBPS/content.opf", OPF)
        zf.writestr("OEBPS/c1.xhtml", CH1)
        zf.writestr("OEBPS/c2.xhtml", CH2)
    print(f"已生成 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
