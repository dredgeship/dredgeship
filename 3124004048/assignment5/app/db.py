"""SQLite 访问层（保持极简，不用 ORM）。"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Iterable

BASE_DIR = Path(__file__).resolve().parent.parent
SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def db_path() -> Path:
    p = Path(os.getenv("APP_DB", str(BASE_DIR / "data" / "app.db")))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def connect() -> sqlite3.Connection:
    # timeout + WAL：内网穿透后会有多人同时访问，默认配置容易撞 "database is locked"
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.commit()
        _migrate(conn)
    finally:
        conn.close()


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """轻量迁移。

    SQLite 改不了已有的 CHECK 约束，只能重建表；加列则可以直接 ALTER。
    """
    # knowledge_point：知识点类型与学习目标（区分核心知识 / 辅助案例）
    _add_column(conn, "knowledge_point", "kind", "TEXT NOT NULL DEFAULT 'core'")
    _add_column(conn, "knowledge_point", "learning_objective", "TEXT")
    _add_column(conn, "knowledge_point", "facts_json", "TEXT")
    _add_column(conn, "knowledge_point", "topic", "TEXT")
    # 软删除：kind 改成 'deleted'，原类型记在这里，便于恢复
    _add_column(conn, "knowledge_point", "deleted_from", "TEXT")
    # 考察配置版本：用户改过要点/must 就 +1。历史数据一律 1（= 未经人工审核）
    _add_column(conn, "knowledge_point", "content_version", "INTEGER NOT NULL DEFAULT 1")
    # clear 的来源：recall / practice，用于区分"复述验证"和"练习后自主确认"
    _add_column(conn, "knowledge_point", "clear_source", "TEXT")
    # variant_question：定向出题（针对某个遗漏的考察要点）
    _add_column(conn, "variant_question", "target_ref", "TEXT")
    # recall_attempt：判定申诉（学生认为某条"其实讲到了"）
    _add_column(conn, "recall_attempt", "appealed", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "recall_attempt", "appeal_reason", "TEXT")
    _add_column(conn, "recall_attempt", "appeal_verdict", "TEXT")
    _add_column(conn, "recall_attempt", "self_confidence", "TEXT")
    # kp_chunk：模型摘录的那句原文，用于精准溯源
    _add_column(conn, "kp_chunk", "quote", "TEXT")
    # source_chunk：原文小节路径，给抽取提供结构线索
    _add_column(conn, "source_chunk", "heading_path", "TEXT")

    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='book'").fetchone()
    if not row or "'epub'" in (row[0] or ""):
        return

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.executescript(
            """
            BEGIN;
            CREATE TABLE book_new (
              id          TEXT PRIMARY KEY,
              title       TEXT NOT NULL,
              format      TEXT NOT NULL CHECK (format IN ('pdf','txt','md','epub','docx')),
              rel_path    TEXT NOT NULL,
              page_count  INTEGER,
              status      TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending','parsing','parsed','failed')),
              created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            );
            INSERT INTO book_new (id, title, format, rel_path, page_count, status, created_at)
              SELECT id, title, format, rel_path, page_count, status, created_at FROM book;
            DROP TABLE book;
            ALTER TABLE book_new RENAME TO book;
            COMMIT;
            """
        )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def query(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def query_one(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
    row = conn.execute(sql, tuple(params)).fetchone()
    return dict(row) if row else None


def insert(conn: sqlite3.Connection, table: str, **fields: Any) -> str:
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(fields.values()))
    return fields.get("id", "")


def update(conn: sqlite3.Connection, table: str, row_id: str, **fields: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default
