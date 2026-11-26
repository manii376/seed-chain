"""SQLite persistence for jobs and their stage events. All SQL is parameterised."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import UTC, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('solve', 'baseline')),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    prompt TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    stage TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str = "seed_chain.db") -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        # Recovery: jobs left running by a previous process cannot resume; mark them failed.
        self._db.execute(
            "UPDATE jobs SET status='failed', error='interrupted: server restarted', updated_at=? "
            "WHERE status='running'",
            (_now(),),
        )

    def create(self, kind: str, prompt: str) -> str:
        job_id = secrets.token_urlsafe(16)  # 128-bit capability: knowing the id grants trace access
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs (id, kind, status, prompt, created_at, updated_at) "
                "VALUES (?, ?, 'running', ?, ?, ?)",
                (job_id, kind, prompt, _now(), _now()),
            )
        return job_id

    def event(self, job_id: str, stage: str, payload: dict[str, Any]) -> None:
        with self._lock:
            (seq,) = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE job_id=?", (job_id,)
            ).fetchone()
            self._db.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                (job_id, seq, stage, json.dumps(payload, default=str), _now()),
            )

    def finish(self, job_id: str, result: dict[str, Any] | None, error: str | None = None) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE jobs SET status=?, result=?, error=?, updated_at=? WHERE id=?",
                (
                    "failed" if error else "completed",
                    None if result is None else json.dumps(result, default=str),
                    error,
                    _now(),
                    job_id,
                ),
            )

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            events = self._db.execute(
                "SELECT seq, stage, payload, created_at FROM events WHERE job_id=? ORDER BY seq",
                (job_id,),
            ).fetchall()
        return {
            "job_id": row["id"],
            "kind": row["kind"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "error": row["error"],
            "result": json.loads(row["result"]) if row["result"] else None,
            "events": [
                {
                    "seq": e["seq"],
                    "stage": e["stage"],
                    "at": e["created_at"],
                    "data": json.loads(e["payload"]),
                }
                for e in events
            ],
        }
