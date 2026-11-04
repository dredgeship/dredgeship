"""本地启动入口。

    python run.py

为什么不用 `uvicorn app.server:app`：
Windows 下 uvicorn 是命令行脚本，sys.path[0] 指向 Scripts 目录而不是当前目录，
导入 `app` 包会报 ModuleNotFoundError。`--reload` 的 spawn 子进程同样继承这个错误路径。
这里显式把项目根目录塞进 sys.path 和 PYTHONPATH，子进程也能继承到。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ["PYTHONPATH"] = str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")
os.chdir(ROOT)          # 保证 data/app.db 等相对路径落在项目根目录下

import uvicorn  # noqa: E402

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    # 穿透演示时关掉热重载：重启会断开已建立的长连接
    reload = os.environ.get("RELOAD", "1") != "0"
    print(f"启动 http://127.0.0.1:{port}  （热重载{'开' if reload else '关'}，Ctrl+C 退出）")
    uvicorn.run("app.server:app", host=host, port=port, reload=reload)
