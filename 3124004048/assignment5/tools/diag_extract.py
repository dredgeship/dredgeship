"""诊断 EXTRACT 阶段：打印模型原始返回 + 解析结果。

用法（需要真实模型的环境变量）：
    $env:LLM_PROVIDER="deepseek"; python -m tools.diag_extract
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.contracts import parse_extract  # noqa: E402
from app.llm import get_llm  # noqa: E402
from app.pipeline import EXTRACT_SYSTEM, MAX_CHUNKS_PER_BATCH, MAX_CHUNK_CHARS  # noqa: E402


def main() -> int:
    conn = db.connect()
    chapter = db.query_one(conn, "SELECT * FROM chapter ORDER BY rowid DESC LIMIT 1")
    if not chapter:
        print("库里没有章节，先跑一次 python -m app.demo 或导入一本书")
        return 1

    chunks = db.query(
        conn,
        "SELECT id, content, page_index FROM source_chunk WHERE chapter_id = ? ORDER BY paragraph_no LIMIT ?",
        (chapter["id"], MAX_CHUNKS_PER_BATCH),
    )
    ref_map = {f"c{i + 1}": c["id"] for i, c in enumerate(chunks)}
    payload = [
        {"chunk_ref": ref, "page_index": c["page_index"], "content": c["content"][:MAX_CHUNK_CHARS]}
        for ref, c in zip(ref_map, chunks)
    ]
    user = "【原文片段】\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n\n请抽取知识点。"

    llm = get_llm()
    print(f"provider = {llm.name}   章节 = {chapter['title']}   片段数 = {len(chunks)}")
    print("-" * 70 + " 原始返回 " + "-" * 70)
    try:
        resp = llm.complete_json("extract", EXTRACT_SYSTEM, user)
    except Exception as exc:  # noqa: BLE001
        print(f"调用失败: {exc}")
        return 1
    print(resp.raw)
    print("-" * 70 + " 解析结果 " + "-" * 70)
    kps, check = parse_extract(resp.data, set(ref_map))
    print(f"ok={check.ok}  知识点数={len(kps)}")
    if check.errors:
        print("错误：")
        for e in check.errors:
            print("  -", e)
    if check.warnings:
        print("警告：")
        for w in check.warnings:
            print("  -", w)
    if kps:
        print(json.dumps(
            [{"name": k["name"], "points": [p["text"][:40] for p in k["key_points"]],
              "sources": len(k["source"])} for k in kps],
            ensure_ascii=False, indent=2,
        ))
    return 0 if kps else 1


if __name__ == "__main__":
    sys.exit(main())
