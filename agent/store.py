"""SQLite 持久化后端：会话镜像（L1）、事实记忆（L2）、schema 管理与 JSON 容错。

本模块只处理连接与字典记录的读写，不感知 asyncio.Lock、裁剪算法或 HTTP，也不调用 LLM；
Session / TurnRecord 的序列化与重建由 agent/session.py 负责，避免循环依赖。
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
SCHEMA_VERSION = 2

_MEMORY_COLS = (
    "id, content, kind, source_session, pinned, created_at, updated_at, "
    "source_turn, keywords, hit_count, last_used_at"
)
_META_INT_KEYS = (
    "extract_calls",
    "extract_failures",
    "extract_prompt_tokens",
    "extract_completion_tokens",
)
_META_KEYS = (*_META_INT_KEYS, "extract_cost_cny")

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

-- L2 事实记忆主表：source_session 不设外键，L1 删会话 / TTL / LRU 回收不影响长期记忆
CREATE TABLE IF NOT EXISTS memories (
    id             TEXT PRIMARY KEY,
    content        TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'fact',
    source_session TEXT,
    pinned         INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    source_turn    INTEGER,
    keywords       TEXT NOT NULL DEFAULT '',
    hit_count      INTEGER NOT NULL DEFAULT 0,
    last_used_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_memories_pinned ON memories(pinned);
CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at);
CREATE INDEX IF NOT EXISTS idx_memories_source_session ON memories(source_session);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, keywords,
    content='memories', content_rowid='rowid',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, keywords) VALUES (new.rowid, new.content, new.keywords);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, keywords)
    VALUES ('delete', old.rowid, old.content, old.keywords);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, keywords)
    VALUES ('delete', old.rowid, old.content, old.keywords);
    INSERT INTO memories_fts(rowid, content, keywords) VALUES (new.rowid, new.content, new.keywords);
END;

CREATE TABLE IF NOT EXISTS memory_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace('"', '""')


def _memory_from_tuple(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "content": str(row[1] or ""),
        "kind": str(row[2] or "fact"),
        "source_session": row[3],
        "pinned": bool(row[4]),
        "created_at": float(row[5]),
        "updated_at": float(row[6]),
        "source_turn": int(row[7]) if row[7] is not None else None,
        "keywords": str(row[8] or ""),
        "hit_count": int(row[9] or 0),
        "last_used_at": float(row[10]) if row[10] is not None else None,
    }


class SQLiteStore:
    """单进程 SQLite 存储；会话写入由会话锁串行化，记忆写入由 MemoryManager 写锁串行化。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteStore 尚未 open()")
        return self._conn

    @property
    def opened(self) -> bool:
        return self._conn is not None

    def open(self) -> None:
        """创建父目录、连接数据库并幂等初始化/迁移 schema（v1 -> v2 保留全部 L1 数据）。"""
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False 兼容 FastAPI TestClient 门户线程与测试线程的只读核查；
        # 生产请求均在同一事件循环内执行，写操作由会话锁 / MemoryManager._write_lock 串行化。
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            prev_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if prev_version and prev_version != SCHEMA_VERSION:
                logger.info("SQLite schema 迁移：user_version %s -> %s", prev_version, SCHEMA_VERSION)
            conn.executescript(_SCHEMA)
            conn.executemany(
                "INSERT OR IGNORE INTO memory_meta(key, value) VALUES (?, '0')",
                [(k,) for k in _META_KEYS],
            )
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
        except Exception:
            conn.close()
            raise
        self._conn = conn

    def close(self) -> None:
        """关闭连接，不删除库文件；幂等。"""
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

    # ------------------------------------------------------------------
    # L2 事实记忆存储原语
    # ------------------------------------------------------------------
    def insert_memory(self, fields: dict[str, Any]) -> dict[str, Any]:
        conn = self._require_conn()
        now = time.time()
        with conn:
            for _ in range(5):
                mid = str(fields.get("id") or f"mem_{secrets.token_hex(6)}")
                try:
                    conn.execute(
                        "INSERT INTO memories "
                        "(id, content, kind, source_session, pinned, created_at, updated_at, "
                        "source_turn, keywords, hit_count, last_used_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            mid,
                            str(fields.get("content") or ""),
                            str(fields.get("kind") or "fact"),
                            fields.get("source_session"),
                            1 if fields.get("pinned") else 0,
                            float(fields.get("created_at", now)),
                            float(fields.get("updated_at", now)),
                            int(fields["source_turn"]) if fields.get("source_turn") is not None else None,
                            str(fields.get("keywords") or ""),
                            int(fields.get("hit_count") or 0),
                            fields.get("last_used_at"),
                        ),
                    )
                    break
                except sqlite3.IntegrityError:
                    if fields.get("id"):
                        raise
            else:
                raise RuntimeError("无法生成唯一的记忆 ID")
        return self.get_memory(mid)  # type: ignore[return-value]

    def get_memory(self, mem_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        row = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (mem_id,)
        ).fetchone()
        return _memory_from_tuple(row) if row else None

    def update_memory(self, mem_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {"content", "kind", "keywords", "pinned", "updated_at"}
        sets: list[str] = []
        params: list[Any] = []
        for key in allowed:
            if key not in fields:
                continue
            val = fields[key]
            if key == "pinned":
                val = 1 if val else 0
            elif key == "updated_at":
                val = float(val)
            else:
                val = str(val or "")
            sets.append(f"{key} = ?")
            params.append(val)
        if not sets:
            return self.get_memory(mem_id)
        if "updated_at" not in fields:
            sets.append("updated_at = ?")
            params.append(time.time())
        params.append(mem_id)
        conn = self._require_conn()
        with conn:
            cur = conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", params)
        if not cur.rowcount:
            return None
        return self.get_memory(mem_id)

    def delete_memory(self, mem_id: str) -> bool:
        conn = self._require_conn()
        with conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
        return bool(cur.rowcount)

    def list_memories(
        self,
        *,
        kind: str | None = None,
        q: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if q and q.strip():
            pat = f"%{_like_escape(q.strip())}%"
            clauses.append("(content LIKE ? ESCAPE '\\' OR keywords LIKE ? ESCAPE '\\')")
            params.extend([pat, pat])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(1000, int(limit))))
        conn = self._require_conn()
        rows = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories {where} "
            "ORDER BY pinned DESC, updated_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [_memory_from_tuple(r) for r in rows]

    def all_memories(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        rows = conn.execute(f"SELECT {_MEMORY_COLS} FROM memories ORDER BY updated_at DESC").fetchall()
        return [_memory_from_tuple(r) for r in rows]

    def memory_counts(self) -> dict[str, int]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN pinned = 1 THEN 1 ELSE 0 END), 0) FROM memories"
        ).fetchone()
        return {"count": int(row[0]), "pinned": int(row[1])}

    def search_memory_candidates(
        self, terms: list[str], *, per_route_limit: int = 50, total_limit: int = 100
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """三路并集候选召回：FTS5 trigram（>=3 字符）+ LIKE（含 2 字词）+ pinned 全集。

        返回 (去重候选列表, FTS 命中 id 集合)；FTS 语法异常时降级跳过该路。
        """
        conn = self._require_conn()
        merged: dict[str, dict[str, Any]] = {}
        fts_ids: set[str] = set()

        # 先放置顶全集，确保总量封顶时不把 pinned 挤出候选
        pinned_rows = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE pinned = 1 "
            "ORDER BY updated_at DESC LIMIT ?",
            (per_route_limit,),
        ).fetchall()
        for r in pinned_rows:
            item = _memory_from_tuple(r)
            merged[item["id"]] = item

        long_terms = [t for t in terms if len(t) >= 3][:per_route_limit]
        if long_terms:
            match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms)
            try:
                frows = conn.execute(
                    "SELECT rowid, bm25(memories_fts) AS rank FROM memories_fts "
                    "WHERE memories_fts MATCH ? ORDER BY rank LIMIT ?",
                    (match_expr, per_route_limit),
                ).fetchall()
                rowids = [int(r[0]) for r in frows]
                if rowids:
                    placeholders = ",".join("?" for _ in rowids)
                    mrows = conn.execute(
                        f"SELECT rowid, {_MEMORY_COLS} FROM memories WHERE rowid IN ({placeholders})",
                        rowids,
                    ).fetchall()
                    by_rowid = {int(r[0]): _memory_from_tuple(r[1:]) for r in mrows}
                    for rid in rowids:
                        item = by_rowid.get(rid)
                        if item and item["id"] not in fts_ids:
                            fts_ids.add(item["id"])
                            if item["id"] not in merged:
                                merged[item["id"]] = item
            except sqlite3.OperationalError as exc:
                logger.warning("FTS5 候选检索降级为 LIKE：%s", exc)

        if terms:
            clauses: list[str] = []
            params: list[Any] = []
            for term in terms[:24]:
                pat = f"%{_like_escape(term)}%"
                clauses.append("(content LIKE ? ESCAPE '\\' OR keywords LIKE ? ESCAPE '\\')")
                params.extend([pat, pat])
            params.append(per_route_limit)
            lrows = conn.execute(
                f"SELECT {_MEMORY_COLS} FROM memories WHERE {' OR '.join(clauses)} "
                "ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                params,
            ).fetchall()
            for r in lrows:
                item = _memory_from_tuple(r)
                if item["id"] not in merged:
                    merged[item["id"]] = item

        # 保证所有已收集的 pinned 候选优先保留在 total_limit 内
        ordered = sorted(
            merged.values(),
            key=lambda it: (0 if it["pinned"] else 1, -it["updated_at"]),
        )
        return ordered[:total_limit], fts_ids

    def touch_memories(self, ids: list[str]) -> None:
        if not ids:
            return
        now = time.time()
        conn = self._require_conn()
        with conn:
            conn.executemany(
                "UPDATE memories SET hit_count = COALESCE(hit_count, 0) + 1, last_used_at = ? WHERE id = ?",
                [(now, mid) for mid in ids],
            )

    def enforce_memory_capacity(self, max_items: int) -> list[str]:
        """按 pinned ASC、COALESCE(last_used_at, updated_at) ASC 淘汰非置顶记录至 <= max_items。"""
        max_items = max(1, int(max_items))
        excess = self.memory_counts()["count"] - max_items
        if excess <= 0:
            return []
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT id FROM memories WHERE pinned = 0 "
            "ORDER BY COALESCE(last_used_at, updated_at) ASC, updated_at ASC LIMIT ?",
            (excess,),
        ).fetchall()
        ids = [str(r[0]) for r in rows]
        if ids:
            with conn:
                conn.executemany("DELETE FROM memories WHERE id = ?", [(mid,) for mid in ids])
        return ids

    def get_memory_meta(self) -> dict[str, float]:
        conn = self._require_conn()
        rows = dict(conn.execute("SELECT key, value FROM memory_meta").fetchall())
        result: dict[str, float] = {}
        for key in _META_KEYS:
            try:
                raw = float(rows.get(key, 0) or 0)
            except (TypeError, ValueError):
                raw = 0.0
            result[key] = float(int(raw)) if key in _META_INT_KEYS else raw
        return result

    def increment_memory_meta(self, deltas: dict[str, float | int]) -> None:
        if not deltas:
            return
        conn = self._require_conn()
        with conn:
            for key, delta in deltas.items():
                if key not in _META_KEYS:
                    continue
                row = conn.execute("SELECT value FROM memory_meta WHERE key = ?", (key,)).fetchone()
                try:
                    current = float(row[0]) if row else 0.0
                except (TypeError, ValueError):
                    current = 0.0
                value = current + float(delta)
                text = str(int(round(value))) if key in _META_INT_KEYS else repr(value)
                conn.execute(
                    "INSERT INTO memory_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, text),
                )
