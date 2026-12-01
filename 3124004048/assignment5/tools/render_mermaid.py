"""把两份说明书里的 mermaid 图渲染成 PNG（用 Edge 无头模式）。

    python -m tools.render_mermaid

输出：docs/figures/*.png
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
FIG = DOCS / "figures"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
CDN = "https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js"

HTML_TMPL = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<script src="{cdn}"></script>
<script>mermaid.initialize({{startOnLoad:false, theme:'default', themeVariables:{{fontFamily:'"Microsoft YaHei"'}},
  flowchart:{{htmlLabels:false}}, sequence:{{useMaxWidth:false}},
  themeCSS:'text, .nodeLabel, .edgeLabel, span, div {{ font-family: "Microsoft YaHei" !important; }}'}});</script>
<style>*{{font-family:"Microsoft YaHei",sans-serif !important}} body{{margin:0;background:#fff;padding:24px}} .mermaid{{display:inline-block}}</style>
</head><body>
<div class="mermaid">
{code}
</div>
<script>mermaid.run({{querySelector:'.mermaid'}});</script>
</body></html>
"""

FILES = [
    ("系统设计说明书.md", "sys"),
    ("数据库设计说明书.md", "db"),
]


def render(name: str, code: str) -> Path:
    html = HTML_TMPL.format(cdn=CDN, code=code)
    hp = FIG / f"{name}.html"
    hp.write_text(html, encoding="utf-8")
    png = FIG / f"{name}.png"
    subprocess.run(
        [
            EDGE, "--headless=new", "--disable-gpu", "--no-sandbox",
            f"--screenshot={png}", "--window-size=1400,1000",
            "--virtual-time-budget=15000",
            str(hp),
        ],
        check=True, capture_output=True, timeout=60,
    )
    return png


def main() -> int:
    FIG.mkdir(exist_ok=True)
    # 单文件渲染：python -m tools.render_mermaid <mmd文件> <输出名>
    if len(sys.argv) == 3:
        code = Path(sys.argv[1]).read_text(encoding="utf-8")
        png = render(sys.argv[2], code)
        print(f"  {sys.argv[2]}.png  {png.stat().st_size // 1024} KB")
        return 0

    count = 0
    for rel, prefix in FILES:
        text = (DOCS / rel).read_text(encoding="utf-8")
        blocks = re.findall(r"```mermaid\n(.*?)```", text, re.S)
        for i, code in enumerate(blocks, 1):
            name = f"{prefix}-{i}"
            png = render(name, code)
            print(f"  {name}.png  {png.stat().st_size // 1024} KB")
            count += 1
    print(f"共渲染 {count} 个图")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
