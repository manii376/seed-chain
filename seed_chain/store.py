"""SQLite persistence for jobs and their stage events. All SQL is parameterised."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

TERMINAL = frozenset({"completed", "failed", "interrupted"})

_JOBS = """
CREATE TABLE IF NOT EXISTS {} (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('solve', 'baseline')),
    status TEXT NOT NULL
        CHECK (status IN ('queued', 'running', 'completed', 'failed', 'interrupted')),
    prompt TEXT NOT NULL,
    result TEXT,
    partial_result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
)"""

SCHEMA = (
    _JOBS.format("jobs")
    + """;
CREATE TABLE IF NOT EXISTS events (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    stage TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
CREATE INDEX IF NOT EXISTS jobs_created_at ON jobs(created_at);
"""
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DailyLimitReached(Exception):
    def __init__(self, limit: int, resets_at: str) -> None:
        self.limit = limit
        self.resets_at = resets_at
        super().__init__(
            f"Daily job limit reached: this server accepts {limit} new solve/baseline jobs per "
            f"UTC day. Try again after {resets_at}. "
            "Checking existing jobs with trace(job_id) still works."
        )


class Store:
    def __init__(self, path: str = "seed_chain.db") -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)
        # Recovery: queued/running jobs of a previous process cannot resume; mark them interrupted.
        stale = self._db.execute("SELECT id FROM jobs WHERE status IN ('queued', 'running')")
        for (job_id,) in stale.fetchall():
            self.finish(
                job_id,
                None,
                "interrupted: the server restarted before this job finished",
                interrupted=True,
            )

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """One write transaction; the caller holds self._lock."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _migrate(self) -> None:
        """Rebuild a pre-lifecycle jobs table (old status CHECK, no new columns) in place."""
        # Off outside the transaction (it is a no-op inside one): DROP TABLE would cascade to events.
        self._db.execute("PRAGMA foreign_keys=OFF")
        try:
            with self._tx():  # check inside the write lock: another process may have migrated
                row = self._db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
                ).fetchone()
                if row is None or "queued" in row[0]:
                    return
                self._db.execute(_JOBS.format("jobs_new"))
                self._db.execute(
                    "INSERT INTO jobs_new (id, kind, status, prompt, result, error, created_at,"
                    " finished_at, updated_at) "
                    "SELECT id, kind, CASE WHEN status = 'failed' AND error GLOB 'interrupted:*'"
                    " THEN 'interrupted' ELSE status END, prompt, result, error, created_at,"
                    " CASE WHEN status = 'running' THEN NULL ELSE updated_at END, updated_at "
                    "FROM jobs"
                )
                self._db.execute("DROP TABLE jobs")
                self._db.execute("ALTER TABLE jobs_new RENAME TO jobs")
                if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise sqlite3.IntegrityError("jobs migration failed the foreign key check")
        finally:
            self._db.execute("PRAGMA foreign_keys=ON")

    def _event(self, job_id: str, stage: str, payload: dict[str, Any]) -> None:
        (seq,) = self._db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE job_id=?", (job_id,)
        ).fetchone()
        self._db.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            (job_id, seq, stage, json.dumps(payload, default=str), _now()),
        )

    def create(self, kind: str, prompt: str, max_per_day: int = 0) -> str:
        job_id = secrets.token_urlsafe(16)  # 128-bit capability: knowing the id grants trace access
        now = datetime.now(UTC)
        ts = now.isoformat(timespec="seconds")
        with self._lock, self._tx():
            if max_per_day > 0:
                day = now.replace(hour=0, minute=0, second=0, microsecond=0)
                resets_at = (day + timedelta(days=1)).isoformat(timespec="seconds")
                (count,) = self._db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE created_at >= ? AND created_at < ?",
                    (day.isoformat(timespec="seconds"), resets_at),
                ).fetchone()
                if count >= max_per_day:
                    raise DailyLimitReached(max_per_day, resets_at)
            self._db.execute(
                "INSERT INTO jobs (id, kind, status, prompt, created_at, updated_at) "
                "VALUES (?, ?, 'queued', ?, ?, ?)",
                (job_id, kind, prompt, ts, ts),
            )
            self._event(job_id, "job_queued", {"status": "queued"})
        return job_id

    def event(self, job_id: str, stage: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._event(job_id, stage, payload)

    def start(self, job_id: str) -> None:
        now = _now()
        with self._lock, self._tx():
            cur = self._db.execute(
                "UPDATE jobs SET status='running', started_at=?, updated_at=? "
                "WHERE id=? AND status='queued'",
                (now, now, job_id),
            )
            if cur.rowcount:
                self._event(job_id, "job_started", {"status": "running"})

    def finish(
        self,
        job_id: str,
        result: dict[str, Any] | None,
        error: str | None = None,
        *,
        partial: dict[str, Any] | None = None,
        interrupted: bool = False,
    ) -> None:
        status = "interrupted" if interrupted else ("failed" if error else "completed")
        now = _now()
        with self._lock, self._tx():
            cur = self._db.execute(
                "UPDATE jobs SET status=?, result=?, partial_result=?, error=?, finished_at=?,"
                " updated_at=? WHERE id=? AND status IN ('queued', 'running')",
                (
                    status,
                    json.dumps(result, default=str)
                    if status == "completed" and result is not None
                    else None,
                    None if partial is None else json.dumps(partial, default=str),
                    error,
                    now,
                    now,
                    job_id,
                ),
            )
            if cur.rowcount:
                payload: dict[str, Any] = {"status": status}
                if error:
                    payload["error"] = error
                self._event(job_id, f"job_{status}", payload)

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
            "done": row["status"] in TERMINAL,
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "updated_at": row["updated_at"],
            "error": row["error"],
            "result": json.loads(row["result"])
            if row["status"] == "completed" and row["result"]
            else None,
            "partial_result": json.loads(row["partial_result"]) if row["partial_result"] else None,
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
