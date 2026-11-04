"""把历史遗留的 must=0 改成 1。

背景：以前 accepts 模型输出的 must 字段，导致 178 条要点被模型判为"非必需"——
用户复述时漏掉它们，系统也算讲清。新规则是「抽取时一律 required，由用户审核后调整」。

安全措施：
- 只处理 content_version = 1 的知识点（= 从未被人工改过）
- 执行前把改前值导出到 data/must_backup_<时间>.json，可人工回滚
- 默认 dry-run，加 --apply 才真正写库

    python -m tools.migrate_must           # 只看会改什么
    python -m tools.migrate_must --apply   # 真正执行
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402


def main(argv: list[str]) -> int:
    apply = "--apply" in argv

    conn = db.connect()
    rows = db.query(
        conn,
        "SELECT k.id AS kp_id, k.name, k.content_version, p.ref, p.content "
        "FROM key_point p JOIN knowledge_point k ON k.id = p.kp_id "
        "WHERE p.must = 0 ORDER BY k.order_no, p.order_no",
    )

    by_version_1 = [r for r in rows if int(r["content_version"] or 1) == 1]
    skipped = len(rows) - len(by_version_1)

    print(f"must=0 的要点：{len(rows)} 条")
    print(f"  可改（content_version=1，从未人工调整）：{len(by_version_1)} 条")
    print(f"  跳过（已被人工改过）：{skipped} 条")

    if not by_version_1:
        print("\n没有需要修改的数据。")
        return 0

    backup = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "must=0 的原始记录，回滚时把 must 改回 0 即可",
        "items": [
            {"kp_id": r["kp_id"], "name": r["name"], "ref": r["ref"],
             "content": r["content"], "must": 0}
            for r in by_version_1
        ],
    }
    out_dir = ROOT / "data"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"must_backup_{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n改前快照已保存：{path.name}（{len(by_version_1)} 条）")

    kp_ids = sorted({r["kp_id"] for r in by_version_1})
    print(f"涉及知识点：{len(kp_ids)} 个")

    if not apply:
        print("\n这是 dry-run，没有写库。确认后加 --apply 执行。")
        return 0

    conn.executemany(
        "UPDATE key_point SET must = 1 WHERE kp_id = ? AND must = 0",
        [(k,) for k in kp_ids],
    )
    conn.commit()

    left = db.query_one(conn, "SELECT COUNT(*) AS n FROM key_point WHERE must = 0")["n"]
    total = db.query_one(conn, "SELECT COUNT(*) AS n FROM key_point")["n"]
    print("\n已执行。当前状态：")
    print(f"  must=1：{int(total) - int(left)} 条")
    print(f"  must=0：{left} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
