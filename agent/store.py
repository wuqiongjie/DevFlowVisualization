"""SQLite 持久化后端：会话镜像存储、schema 管理与 JSON 容错。

本模块只处理连接与字典记录的读写，不感知 asyncio.Lock、裁剪算法或 HTTP；
Session / TurnRecord 的序列化与重建由 agent/session.py 负责，避免循环依赖。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    messages    TEXT NOT NULL,
    turns       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at);
"""


class SQLiteStore:
    """单进程 SQLite 存储；所有写操作由调用方在会话锁内串行执行。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteStore 尚未 open()")
        return self._conn

    def open(self) -> None:
        """创建父目录、连接数据库并初始化 schema。"""
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=1000")
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        with conn:
            conn.executescript(_SCHEMA)
        self._conn = conn

    def close(self) -> None:
        """关闭连接，不删除库文件。"""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def load_all(self) -> list[dict[str, Any]]:
        """读取全部会话记录；单行损坏时跳过并告警，不阻塞启动。"""
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT id, messages, turns, created_at, updated_at, version FROM sessions"
        ).fetchall()
        records: list[dict[str, Any]] = []
        for sid, raw_messages, raw_turns, created_at, updated_at, version in rows:
            try:
                messages = json.loads(raw_messages)
                turns = json.loads(raw_turns)
                if not isinstance(messages, list) or not isinstance(turns, list):
                    raise ValueError("messages / turns 必须为数组")
                records.append(
                    {
                        "id": sid,
                        "messages": messages,
                        "turns": turns,
                        "created_at": float(created_at),
                        "updated_at": float(updated_at),
                        "version": int(version),
                    }
                )
            except (ValueError, TypeError, KeyError) as exc:
                logger.warning("跳过损坏的会话记录 %s: %s", sid, exc)
        return records

    def upsert(self, record: dict[str, Any]) -> None:
        """以单条事务写入或覆盖一个会话。"""
        conn = self._require_conn()
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO sessions "
                "(id, messages, turns, created_at, updated_at, version) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    record["id"],
                    json.dumps(record["messages"], ensure_ascii=False),
                    json.dumps(record["turns"], ensure_ascii=False),
                    float(record["created_at"]),
                    float(record["updated_at"]),
                    int(record["version"]),
                ),
            )

    def delete(self, sid: str) -> None:
        conn = self._require_conn()
        with conn:
            conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))

    def delete_many(self, sids: list[str]) -> None:
        if not sids:
            return
        conn = self._require_conn()
        with conn:
            conn.executemany("DELETE FROM sessions WHERE id = ?", [(sid,) for sid in sids])

    def count(self) -> int:
        conn = self._require_conn()
        row = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
        return int(row[0]) if row else 0
