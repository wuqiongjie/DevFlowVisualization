"""SQLite 内容管理 API：库发现、表结构、分页浏览、行增删改、只读 SQL 与导出。

约束：
- 仅允许操作项目根目录内的 .db / .sqlite / .sqlite3 文件，避免任意路径读写；
- 所有表名、列名、索引名经标识符白名单校验后加双引号，杜绝 SQL 注入；
- SQL 控制台以 PRAGMA query_only=ON 执行，仅支持单条只读语句；
- 每次请求独立短连接（busy_timeout=5000），与常驻 SessionStore 连接安全共存。
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .config import ROOT, get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/db", tags=["db-admin"])

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DB_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
ROWID_ALIAS = "__db_admin_rowid__"
SQL_READ_PREFIXES = ("SELECT", "WITH", "PRAGMA", "EXPLAIN")
MAX_SQL_ROWS = 500
MAX_EXPORT_ROWS = 20000
MAX_FILTER_COLUMNS = 60
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}


def _quote(name: str) -> str:
    """校验并引用 SQL 标识符。"""
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise HTTPException(status_code=400, detail=f"非法标识符: {name!r}")
    return f'"{name}"'


def _resolve_db(db: str | None) -> Path:
    """将相对路径解析为项目内的数据库文件，拒绝越界与非数据库后缀。"""
    rel = (db or get_settings().session_db_path).strip()
    if not rel:
        rel = ".data/sessions.db"
    path = (ROOT / rel).resolve()
    try:
        path.relative_to(ROOT.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="数据库路径必须位于项目目录内") from exc
    if path.suffix.lower() not in DB_SUFFIXES:
        raise HTTPException(status_code=400, detail="仅支持 .db / .sqlite / .sqlite3 文件")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"数据库文件不存在: {rel}")
    return path


def _rel(path: Path) -> str:
    return path.resolve().relative_to(ROOT.resolve()).as_posix()


@contextmanager
def _connect(db: str | None, *, query_only: bool = False) -> Iterator[sqlite3.Connection]:
    path = _resolve_db(db)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if query_only:
            conn.execute("PRAGMA query_only=ON")
        yield conn
    except sqlite3.Error as exc:
        raise HTTPException(status_code=400, detail=f"SQLite 错误: {exc}") from exc
    finally:
        conn.close()


def _jsonable(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _table_info(conn: sqlite3.Connection, table: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
        (table,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"表或视图不存在: {table}")
    q = _quote(table)
    columns = [
        {
            "cid": int(r["cid"]),
            "name": r["name"],
            "type": r["type"] or "",
            "notnull": bool(r["notnull"]),
            "default": r["dflt_value"],
            "pk": int(r["pk"]),
        }
        for r in conn.execute(f"PRAGMA table_info({q})")
    ]
    is_view = row["type"] == "view"
    indexes: list[dict[str, Any]] = []
    if not is_view:
        for idx in conn.execute(f"PRAGMA index_list({q})"):
            cols = [
                {"name": c["name"], "seqno": int(c["seqno"])}
                for c in conn.execute(f"PRAGMA index_info({_quote(idx['name'])})")
            ]
            indexes.append(
                {
                    "name": idx["name"],
                    "unique": bool(idx["unique"]),
                    "origin": idx["origin"],
                    "columns": cols,
                }
            )
    pk_cols = [c["name"] for c in sorted((c for c in columns if c["pk"] > 0), key=lambda x: x["pk"])]
    has_rowid = False
    if not is_view:
        try:
            conn.execute(f"SELECT rowid FROM {q} LIMIT 0")
            has_rowid = True
        except sqlite3.Error:
            has_rowid = False
    return {
        "name": table,
        "is_view": is_view,
        "sql": row["sql"],
        "columns": columns,
        "indexes": indexes,
        "pk_columns": pk_cols,
        "row_key_column": ROWID_ALIAS if (not pk_cols and has_rowid) else (pk_cols[0] if len(pk_cols) == 1 else None),
        "has_rowid": has_rowid,
        "editable": not is_view and (bool(pk_cols) or has_rowid),
    }


def _row_identity(row: sqlite3.Row, info: dict[str, Any]) -> dict[str, Any]:
    pk_cols = info["pk_columns"]
    if pk_cols:
        return {col: _jsonable(row[col]) for col in pk_cols}
    if info["has_rowid"]:
        return {ROWID_ALIAS: row[ROWID_ALIAS]}
    return {}


def _where_identity(info: dict[str, Any], pk: dict[str, Any]) -> tuple[str, list[Any]]:
    """根据行标识构造 WHERE 子句，标识必须完全匹配表的主键或内部 rowid。"""
    if not isinstance(pk, dict) or not pk:
        raise HTTPException(status_code=400, detail="缺少行标识 pk")
    pk_cols = info["pk_columns"]
    key_cols = pk_cols if pk_cols else ([ROWID_ALIAS] if info["has_rowid"] else [])
    if not key_cols or set(pk) != set(key_cols) or any(
        not isinstance(v, (str, int, float, bytes)) for v in pk.values()
    ):
        raise HTTPException(status_code=400, detail="行标识与表主键不匹配")
    parts = [("rowid = ?" if col == ROWID_ALIAS else f"{_quote(col)} = ?") for col in key_cols]
    return " AND ".join(parts), [pk[col] for col in key_cols]


def _select_clause(info: dict[str, Any]) -> str:
    cols = [_quote(c["name"]) for c in info["columns"]]
    if info["has_rowid"] and not info["is_view"]:
        cols.append(f"rowid AS {ROWID_ALIAS}")
    return ", ".join(cols)


def _filter_sql(
    info: dict[str, Any], q: str, order_by: str | None, order_dir: str
) -> tuple[str, list[Any], str]:
    where, params = "", []
    term = (q or "").strip()
    if term:
        names = [c["name"] for c in info["columns"]][:MAX_FILTER_COLUMNS]
        if names:
            like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where = " WHERE " + " OR ".join(f"CAST({_quote(n)} AS TEXT) LIKE ? ESCAPE '\\'" for n in names)
            params = [like] * len(names)
    direction = "DESC" if (order_dir or "").lower() == "desc" else "ASC"
    col_names = {c["name"] for c in info["columns"]}
    order_col = order_by if order_by in col_names else (info["pk_columns"][0] if info["pk_columns"] else None)
    order = f" ORDER BY {_quote(order_col)} {direction}" if order_col else ""
    return where, params, order


def _parse_db_payload(body: dict[str, Any]) -> dict[str, Any]:
    """将请求体中的行值按表列白名单转换为 SQLite 绑定参数。"""
    values = body.get("values")
    if not isinstance(values, dict):
        raise HTTPException(status_code=400, detail="values 必须为对象")
    allowed = {c["name"] for c in body["_info"]["columns"]}
    cleaned: dict[str, Any] = {}
    for key, val in values.items():
        if key not in allowed:
            raise HTTPException(status_code=400, detail=f"未知字段: {key}")
        if isinstance(val, (dict, list)):
            val = json.dumps(val, ensure_ascii=False)
        elif isinstance(val, bool):
            val = int(val)
        cleaned[key] = val
    if not cleaned:
        raise HTTPException(status_code=400, detail="至少需要提供一个字段")
    return cleaned


class RowsQuery(BaseModel):
    db: str | None = None
    table: str
    q: str = ""
    order_by: str | None = None
    order_dir: str = "asc"


class RowMutation(BaseModel):
    db: str | None = None
    table: str
    pk: dict[str, Any] | None = None
    values: dict[str, Any] | None = None


class SqlQuery(BaseModel):
    db: str | None = None
    sql: str = Field(..., min_length=1, max_length=20000)
    limit: int = Field(default=200, ge=1, le=MAX_SQL_ROWS)


@router.get("/databases")
async def list_databases() -> dict[str, Any]:
    """列出项目内可管理的 SQLite 文件。"""
    found: list[dict[str, Any]] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in DB_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        stat = path.stat()
        found.append(
            {
                "name": _rel(path),
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    found.sort(key=lambda x: x["name"])
    default_db = _rel(_resolve_db(get_settings().session_db_path)) if (ROOT / get_settings().session_db_path).is_file() else None
    return {"databases": found, "default_db": default_db or (found[0]["name"] if found else None)}


@router.get("/schema")
async def get_schema(db: str | None = None) -> dict[str, Any]:
    """返回数据库中的所有表/视图、列、索引、行数与建表语句。"""
    with _connect(db) as conn:
        rows = conn.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        tables: list[dict[str, Any]] = []
        for r in rows:
            info = _table_info(conn, r["name"])
            try:
                count = int(conn.execute(f"SELECT COUNT(*) FROM {_quote(info['name'])}").fetchone()[0])
            except sqlite3.Error:
                count = -1
            info["row_count"] = count
            tables.append(info)
        path = _resolve_db(db)
        return {
            "db": _rel(path),
            "size": path.stat().st_size,
            "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0],
            "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
            "tables": tables,
        }


@router.get("/rows")
async def get_rows(
    db: str | None = None,
    table: str = Query(..., min_length=1),
    q: str = "",
    order_by: str | None = None,
    order_dir: str = "asc",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    with _connect(db, query_only=True) as conn:
        info = _table_info(conn, table)
        q_ident = _quote(info["name"])
        where, params, order = _filter_sql(info, q, order_by, order_dir)
        total = int(conn.execute(f"SELECT COUNT(*) FROM {q_ident}{where}", params).fetchone()[0])
        sql = (
            f"SELECT {_select_clause(info)} FROM {q_ident}{where}{order} "
            f"LIMIT ? OFFSET ?"
        )
        result = conn.execute(sql, [*params, page_size, (page - 1) * page_size]).fetchall()
        rows = [
            {
                "row_key": _row_identity(r, info),
                "cells": {c["name"]: _jsonable(r[c["name"]]) for c in info["columns"]},
            }
            for r in result
        ]
        return {
            "table": info["name"],
            "columns": info["columns"],
            "editable": info["editable"],
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
        }


@router.get("/row")
async def get_row(db: str | None = None, table: str = Query(...), pk: str = Query(...)) -> dict[str, Any]:
    """按行标识读取单行完整内容（用于展开长 JSON / 大文本单元格）。"""
    try:
        identity = json.loads(pk)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="pk 必须为 JSON 对象") from exc
    with _connect(db, query_only=True) as conn:
        info = _table_info(conn, table)
        where, params = _where_identity(info, identity)
        row = conn.execute(
            f"SELECT {_select_clause(info)} FROM {_quote(info['name'])} WHERE {where}", params
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="行不存在或标识已变更")
        return {"row_key": _row_identity(row, info), "cells": {c["name"]: _jsonable(row[c["name"]]) for c in info["columns"]}}


@router.post("/rows")
async def insert_row(req: RowMutation) -> dict[str, Any]:
    if not req.values:
        raise HTTPException(status_code=400, detail="values 不能为空")
    with _connect(req.db) as conn:
        info = _table_info(conn, req.table)
        if not info["editable"]:
            raise HTTPException(status_code=400, detail="视图或无主键/rowid 的表不支持写入")
        payload = _parse_db_payload({**req.model_dump(), "_info": info})
        cols = list(payload)
        sql = (
            f"INSERT INTO {_quote(info['name'])} "
            f"({', '.join(_quote(c) for c in cols)}) VALUES ({', '.join('?' for _ in cols)})"
        )
        with conn:
            cur = conn.execute(sql, list(payload.values()))
        row_key: dict[str, Any] = {}
        if info["pk_columns"]:
            row_key = {c: payload.get(c, cur.lastrowid) for c in info["pk_columns"]}
        elif info["has_rowid"] and cur.lastrowid is not None:
            row_key = {ROWID_ALIAS: cur.lastrowid}
        return {"ok": True, "row_key": row_key}


@router.put("/rows")
async def update_row(req: RowMutation) -> dict[str, Any]:
    with _connect(req.db) as conn:
        info = _table_info(conn, req.table)
        if not info["editable"]:
            raise HTTPException(status_code=400, detail="视图或无主键/rowid 的表不支持修改")
        payload = _parse_db_payload({**req.model_dump(), "_info": info})
        where, where_params = _where_identity(info, req.pk or {})
        assignments = ", ".join(f"{_quote(c)} = ?" for c in payload)
        with conn:
            cur = conn.execute(
                f"UPDATE {_quote(info['name'])} SET {assignments} WHERE {where}",
                [*payload.values(), *where_params],
            )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="目标行不存在或标识已变更")
        return {"ok": True, "updated": cur.rowcount}


@router.delete("/rows")
async def delete_row(req: RowMutation) -> dict[str, Any]:
    with _connect(req.db) as conn:
        info = _table_info(conn, req.table)
        if not info["editable"]:
            raise HTTPException(status_code=400, detail="视图或无主键/rowid 的表不支持删除")
        where, params = _where_identity(info, req.pk or {})
        with conn:
            cur = conn.execute(f"DELETE FROM {_quote(info['name'])} WHERE {where}", params)
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="目标行不存在或标识已变更")
        return {"ok": True, "deleted": cur.rowcount}


@router.post("/sql")
async def run_sql(req: SqlQuery) -> dict[str, Any]:
    """只读 SQL 查询：禁止多语句与任何写入，最多返回 limit 行。"""
    sql = req.sql.strip().rstrip(";").strip()
    if not sql:
        raise HTTPException(status_code=400, detail="SQL 不能为空")
    if ";" in sql:
        raise HTTPException(status_code=400, detail="一次仅允许执行一条 SQL 语句")
    first = sql.split(None, 1)[0].upper()
    if first not in SQL_READ_PREFIXES:
        raise HTTPException(status_code=400, detail="仅支持 SELECT / WITH / PRAGMA / EXPLAIN 只读查询")
    started = time.perf_counter()
    with _connect(req.db, query_only=True) as conn:
        cur = conn.execute(sql)
        columns = [d[0] for d in (cur.description or [])]
        fetched = cur.fetchmany(req.limit + 1)
        truncated = len(fetched) > req.limit
        rows = [{col: _jsonable(r[i]) for i, col in enumerate(columns)} for r in fetched[: req.limit]]
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }


@router.get("/export")
async def export_table(
    db: str | None = None,
    table: str = Query(..., min_length=1),
    format: str = Query(default="csv", pattern="^(csv|json)$"),
    q: str = "",
    order_by: str | None = None,
    order_dir: str = "asc",
) -> Response:
    with _connect(db, query_only=True) as conn:
        info = _table_info(conn, table)
        where, params, order = _filter_sql(info, q, order_by, order_dir)
        result = conn.execute(
            f"SELECT {_select_clause(info)} FROM {_quote(info['name'])}{where}{order} LIMIT ?",
            [*params, MAX_EXPORT_ROWS],
        ).fetchall()
        columns = [c["name"] for c in info["columns"]]
        data = [{col: _jsonable(row[col]) for col in columns} for row in result]
        filename = f"{info['name']}.{format}"
        if format == "json":
            content = json.dumps(data, ensure_ascii=False, indent=2)
            return Response(
                content=content.encode("utf-8"),
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in data:
            writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
        return Response(
            content=("\ufeff" + buf.getvalue()).encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
