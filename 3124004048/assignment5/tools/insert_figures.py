"""裁剪 mermaid 渲染图的白边，并把文档里的 mermaid 代码块替换为图片引用。

    python -m tools.insert_figures
"""
from __future__ import annotations

import re
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
FIG = DOCS / "figures"

# 渲染时按顺序生成的图（与 render_mermaid.py 一致）
ORDER = ["sys-1", "sys-2", "sys-3", "sys-4", "sys-5", "db-1"]

FILES = [
    ("系统设计说明书.md", "sys", 5),
    ("数据库设计说明书.md", "db", 1),
]


def trim_white(png: Path) -> None:
    img = Image.open(png).convert("RGB")
    # 找非白色像素的边界框
    bbox = Image.eval(img, lambda x: 255 - x if x < 250 else 0).getbbox()
    if not bbox:
        return
    pad = 16
    left = max(0, bbox[0] - pad)
    top = max(0, bbox[1] - pad)
    right = min(img.width, bbox[2] + pad)
    bottom = min(img.height, bbox[3] + pad)
    img.crop((left, top, right, bottom)).save(png)


def main() -> int:
    # 1. 裁剪白边
    for png in sorted(FIG.glob("*.png")):
        trim_white(png)
    print("白边裁剪完成")

    # 2. 替换文档里的 mermaid 块为图片引用
    idx = 0
    for rel, prefix, count in FILES:
        md = DOCS / rel
        text = md.read_text(encoding="utf-8")
        blocks = re.findall(r"```mermaid\n(.*?)```", text, re.S)
        if len(blocks) != count:
            print(f"[跳过] {rel}：mermaid 块数不符（{len(blocks)} != {count}）")
            continue
        for i in range(count):
            name = ORDER[idx]
            idx += 1
            block = f"```mermaid\n{blocks[i]}```"
            ref = f"![{name}]({name}.png)"
            text = text.replace(block, ref, 1)
        md.write_text(text, encoding="utf-8")
        print(f"{rel}：已替换 {count} 个图为图片引用")

    print(f"共替换 {idx} 个图")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
