"""校验内嵌页面脚本的语法：python -m tools.check_page"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.server import PAGE  # noqa: E402


def main() -> int:
    out_dir = ROOT / "data"
    out_dir.mkdir(exist_ok=True)
    (out_dir / "page.html").write_text(PAGE, encoding="utf-8")

    scripts = re.findall(r"<script>(.*?)</script>", PAGE, re.S)
    if not scripts:
        print("FAIL 页面中没有 script 块")
        return 1

    js_path = out_dir / "_page.js"
    js_path.write_text("\n".join(scripts), encoding="utf-8")

    # 裸换行会出现在字符串里 → Python 提前转义了 \n
    for idx, chunk in enumerate(scripts, start=1):
        for line_no, line in enumerate(chunk.splitlines(), start=1):
            if line.count("'") % 2 == 1 and "\\" not in line:
                print(f"WARN script#{idx} 第 {line_no} 行引号数量为奇数: {line.strip()[:70]}")

    try:
        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    except FileNotFoundError:
        print("SKIP 未找到 node，跳过语法检查")
        return 0

    if proc.returncode != 0:
        print("FAIL JS 语法错误：")
        print(proc.stderr.strip())
        return 1

    print(f"OK   {len(scripts)} 段脚本语法通过（{len(PAGE)} 字符）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
