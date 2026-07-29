from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from core import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS tag (
    id TEXT PRIMARY KEY,
    group_name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    owner TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS script (
    id TEXT PRIMARY KEY,
    tag_id TEXT NOT NULL,
    name TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    engine TEXT NOT NULL,
    target_db TEXT,
    target_table TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (tag_id) REFERENCES tag(id)
);
CREATE TABLE IF NOT EXISTS job (
    id TEXT PRIMARY KEY,
    tag_id TEXT NOT NULL,
    script_id TEXT,
    name TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    plan_json TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (tag_id) REFERENCES tag(id),
    FOREIGN KEY (script_id) REFERENCES script(id)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class Repository:
    """Sync sqlite3 business store for tag/script/job artifacts.

    Separate from the LangGraph checkpointer (data-isolation: artifact metadata only,
    never raw data). Connection-per-call keeps it thread-safe for the ToolNode/asyncio layer.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    # ── tag (label-spec) ───────────────────────────────────────────────
    def create_tag(self, group_name: str, spec: dict[str, Any], owner: str | None = None) -> str:
        tag_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tag(id, group_name, spec_json, status, owner, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (tag_id, group_name, _dumps(spec), "draft", owner, now, now),
            )
        return tag_id

    def get_tag(self, tag_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM tag WHERE id=?", (tag_id,)).fetchone()

    def list_tags(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return list(conn.execute("SELECT * FROM tag ORDER BY rowid DESC").fetchall())

    def update_tag_status(self, tag_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tag SET status=?, updated_at=? WHERE id=?", (status, _now(), tag_id)
            )

    def update_tag_spec(self, tag_id: str, spec: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE tag SET spec_json=?, updated_at=? WHERE id=?",
                (_dumps(spec), _now(), tag_id),
            )

    # ── script (compute.sql) ───────────────────────────────────────────
    def create_script(
        self, tag_id: str, name: str, sql: str, engine: str,
        target_db: str | None, target_table: str | None,
    ) -> str:
        script_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO script(id, tag_id, name, sql_text, engine, target_db, target_table,"
                " version, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,1,'draft',?,?)",
                (script_id, tag_id, name, sql, engine, target_db, target_table, now, now),
            )
        return script_id

    def get_script(self, script_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM script WHERE id=?", (script_id,)).fetchone()

    def list_scripts(self, tag_id: str | None = None) -> list[sqlite3.Row]:
        with self._connect() as conn:
            if tag_id is None:
                return list(conn.execute("SELECT * FROM script ORDER BY rowid DESC").fetchall())
            return list(
                conn.execute(
                    "SELECT * FROM script WHERE tag_id=? ORDER BY rowid DESC", (tag_id,)
                ).fetchall()
            )

    def update_script_sql(self, script_id: str, sql: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE script SET sql_text=?, version=version+1, updated_at=? WHERE id=?",
                (sql, _now(), script_id),
            )

    # ── job (manifest) ─────────────────────────────────────────────────
    def create_job(
        self, tag_id: str, name: str, manifest: dict[str, Any],
        plan: dict[str, Any] | None = None, script_id: str | None = None,
    ) -> str:
        job_id = uuid.uuid4().hex
        now = _now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO job(id, tag_id, script_id, name, manifest_json, plan_json,"
                " status, created_at, updated_at) VALUES (?,?,?,?,?,?, 'draft', ?, ?)",
                (
                    job_id, tag_id, script_id, name, _dumps(manifest),
                    _dumps(plan) if plan is not None else None, now, now,
                ),
            )
        return job_id

    def get_job(self, job_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()

    def list_jobs(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return list(conn.execute("SELECT * FROM job ORDER BY rowid DESC").fetchall())

    def update_job_plan(self, job_id: str, plan: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE job SET plan_json=?, updated_at=? WHERE id=?", (_dumps(plan), _now(), job_id)
            )

    def update_job_status(self, job_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE job SET status=?, updated_at=? WHERE id=?", (status, _now(), job_id)
            )


_repo: Repository | None = None


def get_repo() -> Repository:
    """Module-level singleton, lazily initialized (also wired into service lifespan)."""
    global _repo
    if _repo is None:
        _repo = Repository(settings.TAGDEV_DB_PATH)
        _repo.init_db()
    return _repo


def init_business_db() -> Repository:
    """Initialize the business DB at startup. Call from the FastAPI lifespan."""
    return get_repo()
