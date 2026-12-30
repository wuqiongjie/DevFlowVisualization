"""SQLite 内容管理 API 单元测试：schema、分页搜索、行 CRUD、只读 SQL 与注入防护。"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import unittest
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from agent.config import ROOT
from agent.server import app


class DbAdminAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.rel = f".data/test_db_admin_{uuid.uuid4().hex[:10]}.db"
        self.path: Path = ROOT / self.rel
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path))
        conn.executescript(
            """
            CREATE TABLE notes (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT,
                score REAL DEFAULT 0
            );
            INSERT INTO notes (id, title, body, score) VALUES
                (1, 'alpha', '{"a": 1}', 9.5),
                (2, 'beta', 'plain text', 3.0),
                (3, 'gamma', '{"a": 2}', 7.2);
            CREATE INDEX idx_notes_score ON notes(score);
            CREATE TABLE pairs (left_key TEXT, right_key TEXT, val TEXT, PRIMARY KEY(left_key, right_key));
            INSERT INTO pairs VALUES ('L1', 'R1', 'v1');
            CREATE TABLE plain (v TEXT);
            INSERT INTO plain VALUES ('a'), ('b');
            """
        )
        conn.commit()
        conn.close()
        self.client = TestClient(app)

    def tearDown(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                p.unlink()

    def test_databases_and_page(self) -> None:
        data = self.client.get("/api/db/databases").json()
        names = [d["name"] for d in data["databases"]]
        self.assertIn(self.rel, names)
        page = self.client.get("/db")
        self.assertEqual(page.status_code, 200)
        self.assertIn("SQLite 内容管理", page.text)

    def test_schema(self) -> None:
        data = self.client.get("/api/db/schema", params={"db": self.rel}).json()
        tables = {t["name"]: t for t in data["tables"]}
        self.assertEqual(tables["notes"]["row_count"], 3)
        self.assertEqual(tables["notes"]["pk_columns"], ["id"])
        self.assertEqual(tables["notes"]["row_key_column"], "id")
        self.assertTrue(tables["notes"]["editable"])
        self.assertEqual(tables["pairs"]["pk_columns"], ["left_key", "right_key"])
        self.assertEqual(tables["plain"]["row_key_column"], "__db_admin_rowid__")
        self.assertTrue(any(i["name"] == "idx_notes_score" for i in tables["notes"]["indexes"]))

    def test_rows_filter_sort_and_paginate(self) -> None:
        res = self.client.get(
            "/api/db/rows",
            params={"db": self.rel, "table": "notes", "q": "gamma", "page": 1, "page_size": 10},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["rows"][0]["cells"]["title"], "gamma")
        self.assertEqual(data["rows"][0]["row_key"], {"id": 3})

        res = self.client.get(
            "/api/db/rows",
            params={"db": self.rel, "table": "notes", "order_by": "score", "order_dir": "desc", "page_size": 2},
        )
        data = res.json()
        self.assertEqual([r["cells"]["id"] for r in data["rows"]], [1, 3])
        self.assertEqual(data["pages"], 2)

    def test_row_crud(self) -> None:
        created = self.client.post(
            "/api/db/rows",
            json={"db": self.rel, "table": "notes", "values": {"title": "delta", "body": '{"ok": true}', "score": 1.5}},
        )
        self.assertEqual(created.status_code, 200)
        sid = created.json()["row_key"]["id"]

        fetched = self.client.get(
            "/api/db/row",
            params={"db": self.rel, "table": "notes", "pk": json.dumps({"id": sid})},
        )
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["cells"]["body"], '{"ok": true}')

        updated = self.client.put(
            "/api/db/rows",
            json={"db": self.rel, "table": "notes", "pk": {"id": sid}, "values": {"title": "delta-2", "score": 2.5}},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["updated"], 1)

        deleted = self.client.request(
            "DELETE", "/api/db/rows", json={"db": self.rel, "table": "notes", "pk": {"id": sid}}
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["deleted"], 1)
        missing = self.client.get(
            "/api/db/row",
            params={"db": self.rel, "table": "notes", "pk": json.dumps({"id": sid})},
        )
        self.assertEqual(missing.status_code, 404)

    def test_composite_pk_and_rowid_tables(self) -> None:
        upd = self.client.put(
            "/api/db/rows",
            json={
                "db": self.rel, "table": "pairs",
                "pk": {"left_key": "L1", "right_key": "R1"},
                "values": {"val": "v2"},
            },
        )
        self.assertEqual(upd.status_code, 200)
        rows = self.client.get("/api/db/rows", params={"db": self.rel, "table": "pairs"}).json()
        self.assertEqual(rows["rows"][0]["cells"]["val"], "v2")

        rows = self.client.get("/api/db/rows", params={"db": self.rel, "table": "plain"}).json()
        row_key = rows["rows"][0]["row_key"]
        self.assertEqual(set(row_key), {"__db_admin_rowid__"})
        deleter = self.client.request(
            "DELETE", "/api/db/rows", json={"db": self.rel, "table": "plain", "pk": row_key}
        )
        self.assertEqual(deleter.status_code, 200)

    def test_readonly_sql(self) -> None:
        ok = self.client.post("/api/db/sql", json={"db": self.rel, "sql": "SELECT id, title FROM notes ORDER BY id"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["row_count"], 3)

        for bad in ("DELETE FROM notes", "INSERT INTO notes(title) VALUES('x')", "SELECT 1; SELECT 2"):
            res = self.client.post("/api/db/sql", json={"db": self.rel, "sql": bad})
            self.assertEqual(res.status_code, 400, bad)

    def test_security_and_validation(self) -> None:
        cases = [
            ("/api/db/rows", {"db": "../outside.db", "table": "notes"}),
            ("/api/db/rows", {"db": "README.md", "table": "notes"}),
            ("/api/db/rows", {"db": self.rel, "table": "notes; DROP TABLE notes"}),
            ("/api/db/rows", {"db": self.rel, "table": "notes--"}),
        ]
        for url, params in cases:
            res = self.client.get(url, params=params)
            self.assertIn(res.status_code, (400, 404), (url, params))

        bad_insert = self.client.post(
            "/api/db/rows",
            json={"db": self.rel, "table": "notes", "values": {"title": "x", "unknown": 1}},
        )
        self.assertEqual(bad_insert.status_code, 400)
        bad_pk = self.client.put(
            "/api/db/rows",
            json={"db": self.rel, "table": "notes", "pk": {"wrong": 1}, "values": {"title": "x"}},
        )
        self.assertEqual(bad_pk.status_code, 400)
        self.assertEqual(
            self.client.get("/api/db/rows", params={"db": self.rel, "table": "notes"}).json()["total"], 3
        )

    def test_export(self) -> None:
        csv_res = self.client.get("/api/db/export", params={"db": self.rel, "table": "notes", "format": "csv"})
        self.assertEqual(csv_res.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(csv_res.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["title"], "alpha")

        json_res = self.client.get("/api/db/export", params={"db": self.rel, "table": "notes", "format": "json"})
        self.assertEqual(json_res.status_code, 200)
        self.assertEqual(len(json.loads(json_res.content)), 3)


if __name__ == "__main__":
    unittest.main()
