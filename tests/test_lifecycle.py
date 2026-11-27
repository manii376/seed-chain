"""Job lifecycle, schema migration, startup recovery, daily limit, config and provider hardening."""

import asyncio
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime

import httpx
import pytest
from conftest import make_settings
from pydantic import SecretStr

from seed_chain import store as store_mod
from seed_chain.config import Settings, load_dotenv, load_settings
from seed_chain.mock import MockProvider
from seed_chain.provider import LLMRequest, ProviderError, extract_json
from seed_chain.server import JobService
from seed_chain.store import TERMINAL, DailyLimitReached, Store

RESTARTED = "interrupted: the server restarted before this job finished"


def stages(job):
    return [e["stage"] for e in job["events"]]


# ---------------------------------------------------------------- lifecycle


def test_fresh_lifecycle_events_and_timestamps():
    s = Store(":memory:")
    jid = s.create("solve", "p")
    job = s.get(jid)
    assert set(job) == {"job_id", "kind", "status", "done", "created_at", "started_at",
                        "finished_at", "updated_at", "error", "result", "partial_result",
                        "events"}  # fmt: skip
    assert (job["status"], job["done"], job["started_at"], job["finished_at"]) == (
        "queued", False, None, None)  # fmt: skip
    assert job["created_at"] and job["updated_at"] == job["created_at"]
    assert stages(job) == ["job_queued"]

    s.start(jid)
    s.start(jid)  # only queued -> running; a second start is a no-op
    job = s.get(jid)
    assert job["status"] == "running" and not job["done"] and job["started_at"]
    assert stages(job) == ["job_queued", "job_started"]

    s.event(jid, "plan", {"n": 1})
    s.finish(jid, {"answer": "ok"})
    job = s.get(jid)
    assert job["status"] == "completed" and job["done"] and job["result"] == {"answer": "ok"}
    assert job["finished_at"] >= job["started_at"] >= job["created_at"]
    assert job["error"] is None and job["partial_result"] is None
    assert stages(job) == ["job_queued", "job_started", "plan", "job_completed"]
    assert [e["seq"] for e in job["events"]] == [1, 2, 3, 4]
    assert all(e["at"] for e in job["events"])


def test_failed_and_interrupted_keep_partial_but_never_result():
    s = Store(":memory:")
    failed, stopped = s.create("solve", "p"), s.create("baseline", "p")
    s.start(failed)
    s.finish(failed, {"leaked": 1}, "boom", partial={"stages": {"plan": "completed"}})
    s.finish(stopped, None, "interrupted: x", partial={"mode": "baseline"}, interrupted=True)
    f, i = s.get(failed), s.get(stopped)
    assert (f["status"], f["error"], f["result"]) == ("failed", "boom", None)
    assert f["partial_result"] == {"stages": {"plan": "completed"}}
    assert f["events"][-1]["data"] == {"status": "failed", "error": "boom"}
    assert i["status"] == "interrupted" and i["done"] and i["started_at"] is None
    assert i["partial_result"] == {"mode": "baseline"} and stages(i)[-1] == "job_interrupted"
    assert TERMINAL == {"completed", "failed", "interrupted"}


@pytest.mark.parametrize("first", ["completed", "failed", "interrupted"])
def test_terminal_job_is_never_overwritten(first):
    s = Store(":memory:")
    jid = s.create("solve", "p")
    s.start(jid)
    if first == "completed":
        s.finish(jid, {"a": 1})
    else:
        s.finish(jid, None, "e", partial={"p": 1}, interrupted=first == "interrupted")
    before = s.get(jid)
    s.finish(jid, {"b": 2})
    s.finish(jid, None, "later", partial={"x": 1})
    s.finish(jid, None, "later", interrupted=True)
    s.start(jid)
    assert s.get(jid) == before


# ---------------------------------------------------------------- migration + recovery

OLD_SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('solve', 'baseline')),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    prompt TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE events (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    stage TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (job_id, seq)
);
"""  # schema of the pre-lifecycle store (git show HEAD:seed_chain/store.py)


def _old_db(path):
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    rows = [
        ("done-job-0001", "solve", "completed", json.dumps({"answer": "ok"}), None),
        ("crash-job-001", "baseline", "failed", None, "boom"),
        ("restart-job-1", "solve", "failed", None, "interrupted: server restarted"),
        ("running-job-1", "solve", "running", None, None),
    ]
    for i, (jid, kind, status, result, error) in enumerate(rows):
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, 'p', ?, ?, ?, ?)",
            (jid, kind, status, result, error, f"2026-01-0{i + 1}T00:00:00+00:00",
             f"2026-01-0{i + 1}T00:05:00+00:00"),
        )  # fmt: skip
        for seq in (1, 2):
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?)",
                       (jid, seq, f"stage{seq}", json.dumps({"n": seq}), "2026-01-01T00:00:00"))  # fmt: skip
    db.commit()
    db.close()


def test_old_schema_database_is_migrated_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    _old_db(path)
    s = Store(path)
    done, crash = s.get("done-job-0001"), s.get("crash-job-001")
    restart, running = s.get("restart-job-1"), s.get("running-job-1")
    assert done["status"] == "completed" and done["result"] == {"answer": "ok"}
    assert crash["status"] == "failed" and crash["error"] == "boom"
    assert restart["status"] == "interrupted"  # old 'failed' + 'interrupted:%' error
    for j in (done, crash, restart):
        assert j["finished_at"] == j["updated_at"] and j["started_at"] is None
        assert stages(j) == ["stage1", "stage2"]  # events kept, no new ones
        assert j["events"][1]["data"] == {"n": 2}
    # a job running in the old process is recovered at startup
    assert running["status"] == "interrupted" and running["error"] == RESTARTED
    assert stages(running) == ["stage1", "stage2", "job_interrupted"] and running["finished_at"]

    assert (
        "queued" in s._db.execute("SELECT sql FROM sqlite_master WHERE name='jobs'").fetchone()[0]
    )
    assert s._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert s._db.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):  # foreign keys are enforced again
        s.event("no-such-job", "x", {})
    new = s.create("solve", "after migration")
    assert s.get(new)["status"] == "queued"

    snapshot = {j: s.get(j) for j in ("done-job-0001", "crash-job-001", "restart-job-1",
                                       "running-job-1")}  # fmt: skip
    s._db.close()
    s2 = Store(path)  # reopening a migrated database changes nothing (except the new queued job)
    assert {j: s2.get(j) for j in snapshot} == snapshot
    assert s2.get(new)["status"] == "interrupted"


def test_startup_recovery_marks_queued_and_running_interrupted(tmp_path):
    path = str(tmp_path / "jobs.db")
    s1 = Store(path)
    queued, running, done = (
        s1.create("solve", "p"),
        s1.create("baseline", "p"),
        s1.create("solve", "p"),
    )
    s1.start(running)
    s1.finish(done, {"ok": True})
    s2 = Store(path)
    for jid in (queued, running):
        j = s2.get(jid)
        assert j["status"] == "interrupted" and j["done"] and j["error"] == RESTARTED
        assert j["finished_at"] and j["result"] is None
        assert j["events"][-1]["stage"] == "job_interrupted"
        assert j["events"][-1]["data"] == {"status": "interrupted", "error": RESTARTED}
    assert s2.get(queued)["started_at"] is None and s2.get(running)["started_at"]
    assert s2.get(done) == s1.get(done)


# ---------------------------------------------------------------- daily limit


class Clock(datetime):
    at: datetime

    @classmethod
    def now(cls, tz=None):
        return cls.at


def test_daily_limit_message_and_utc_day_boundary(monkeypatch):
    monkeypatch.setattr(store_mod, "datetime", Clock)
    Clock.at = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)
    s = Store(":memory:")
    s.create("solve", "yesterday")
    s.create("solve", "yesterday")
    Clock.at = datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC)  # first second of the next UTC day
    s.create("baseline", "today", max_per_day=2)  # yesterday's jobs do not count
    Clock.at = datetime(2026, 1, 2, 23, 59, 59, tzinfo=UTC)
    s.create("solve", "today", max_per_day=2)
    with pytest.raises(DailyLimitReached) as e:
        s.create("solve", "one too many", max_per_day=2)
    assert e.value.limit == 2 and e.value.resets_at == "2026-01-03T00:00:00+00:00"
    msg = str(e.value)
    assert "Daily job limit reached" in msg and "2 new solve/baseline jobs per UTC day" in msg
    assert "Try again after 2026-01-03T00:00:00+00:00" in msg and "trace(job_id)" in msg
    assert s._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 4  # nothing was created


def test_daily_limit_zero_is_unlimited():
    s = Store(":memory:")
    assert len({s.create("solve", "p", max_per_day=0) for _ in range(30)}) == 30


def test_daily_limit_cannot_be_exceeded_by_threads_or_two_stores(tmp_path):
    path = str(tmp_path / "jobs.db")
    stores = [Store(path), Store(path)]  # two connections, e.g. two server processes
    ok, limited = [], []

    def worker(s):
        for _ in range(5):
            try:
                ok.append(s.create("solve", "p", max_per_day=7))
            except DailyLimitReached:
                limited.append(1)

    threads = [threading.Thread(target=worker, args=(stores[i % 2],)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(ok) == 7 and len(limited) == 33
    assert stores[0]._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 7


def test_service_daily_limit_and_lone_surrogate_create_no_job():
    async def run():
        svc = JobService(make_settings(max_jobs_per_day=1), provider=MockProvider(),
                         store=Store(":memory:"))  # fmt: skip
        bad = await svc.start("solve", "a\ud800b")  # decodable from JSON, not UTF-8 encodable
        first = await svc.start("baseline", "p")
        second = await svc.start("solve", "p")
        await asyncio.gather(*list(svc._tasks))
        return svc, bad, first, second

    svc, bad, first, second = asyncio.run(run())
    assert bad == {"error": "prompt must be valid UTF-8 text"}
    assert "job_id" in first and "job_id" not in second
    assert second["error"].startswith("Daily job limit reached")
    assert svc.store._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_queue_capacity_rejects_without_consuming_the_daily_quota():
    async def run():
        svc = JobService(make_settings(concurrency=1, max_jobs_per_day=10, solve_wait_s=0),
                         provider=MockProvider(), store=Store(":memory:"))  # fmt: skip
        outs = [await svc.start("baseline", "p") for _ in range(5)]  # no await yields: 5 in flight
        await asyncio.gather(*list(svc._tasks))
        return svc, outs, await svc.start("baseline", "p")

    svc, outs, after = asyncio.run(run())
    assert all("job_id" in o for o in outs[:4])  # capacity is 4 x concurrency
    assert outs[4] == {"error": "server busy: too many queued jobs, retry later"}
    assert "job_id" in after  # capacity frees up once jobs finish
    assert svc.store._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 5


# ---------------------------------------------------------------- config


@pytest.fixture
def env(monkeypatch, tmp_path):
    """No SEED_* variables, cwd without the repo .env; undoes what load_dotenv writes."""
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.chdir(tmp_path)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):  # load_dotenv sets os.environ directly
        del os.environ[k]


def test_defaults_and_integer_env(env, monkeypatch):
    s = load_settings()
    assert (s.max_jobs_per_day, s.max_request_bytes) == (100, 262_144)
    assert Settings().max_jobs_per_day == 100
    monkeypatch.setenv("SEED_MAX_JOBS_PER_DAY", "0")
    monkeypatch.setenv("SEED_MAX_REQUEST_BYTES", "4096")
    s = load_settings()
    assert (s.max_jobs_per_day, s.max_request_bytes) == (0, 4096)


@pytest.mark.parametrize("key", ["SEED_MAX_JOBS_PER_DAY", "SEED_MAX_REQUEST_BYTES",
                                 "SEED_CONCURRENCY", "SEED_MAX_TOKENS"])  # fmt: skip
@pytest.mark.parametrize("value", ["abc", "-1", "1.5", "10 # ten"])
def test_invalid_integer_env_names_the_variable(env, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key) as e:
        load_settings()
    assert "non-negative integer" in str(e.value) and repr(value) in str(e.value)


def test_dotenv_inline_comments_and_quotes(env, monkeypatch):
    monkeypatch.setenv("SEED_T_KEEP", "from-environment")
    (env / ".env").write_text(
        "# full-line comment\n"
        "SEED_T_PLAIN=plain  # inline comment\n"
        "SEED_T_TAB=tab\t# inline comment\n"
        'SEED_T_DQ="quoted # not a comment"  # but this is\n'
        "SEED_T_SQ='single # kept'\n"
        "SEED_T_HASH=http://x.test/a#frag\n"
        "SEED_T_EMPTY=# only a comment\n"
        "  SEED_T_SPACED  =  spaced value  \n"
        "SEED_T_KEEP=from-dotenv\n"
        "not a variable line\n"
        "SEED_MAX_JOBS_PER_DAY=5  # five a day\n",
        encoding="utf-8",
    )
    load_dotenv()
    e = os.environ
    assert e["SEED_T_PLAIN"] == "plain" and e["SEED_T_TAB"] == "tab"
    assert e["SEED_T_DQ"] == "quoted # not a comment" and e["SEED_T_SQ"] == "single # kept"
    assert e["SEED_T_HASH"] == "http://x.test/a#frag" and e["SEED_T_EMPTY"] == ""
    assert e["SEED_T_SPACED"] == "spaced value" and e["SEED_T_KEEP"] == "from-environment"
    assert load_settings().max_jobs_per_day == 5


# ---------------------------------------------------------------- provider hardening


@pytest.mark.parametrize(
    "text",
    [
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        '{"a": 1e999}',
        '{"a": "\\ud800"}',
        '{"a":' * 100_000 + "1" + "}" * 100_000,
    ],
    ids=["nan", "inf", "-inf", "overflow", "lone-surrogate", "deep-nesting"],
)
def test_extract_json_rejects_non_strict_json(text):
    with pytest.raises(ValueError):
        extract_json(text)


def test_extract_json_still_accepts_strict_json():
    assert extract_json('ok: {"a": "\\u00e9\\ud83d\\ude00", "b": [1.5, -2e3]}') == {
        "a": "é\U0001f600", "b": [1.5, -2000.0]}  # fmt: skip


def _reply(message, usage=None, finish=None, raw=None):
    body = raw or json.dumps({"choices": [{"message": message, "finish_reason": finish}],
                              "usage": usage})  # fmt: skip
    return lambda r: httpx.Response(200, content=body)


def _complete(p, user="u"):
    return asyncio.run(p.complete(LLMRequest("comparer", "s", user, 0, 5)))


@pytest.mark.parametrize(
    "usage",
    [
        '{"prompt_tokens": "12", "completion_tokens": 3}',
        '{"prompt_tokens": 12.0, "completion_tokens": 3}',
        '{"prompt_tokens": Infinity, "completion_tokens": 3}',
        '{"prompt_tokens": 1e999, "completion_tokens": 3}',
        '{"prompt_tokens": true, "completion_tokens": 3}',
        '{"prompt_tokens": -5, "completion_tokens": 3}',
        '{"prompt_tokens": 12}',
    ],
)
def test_unusable_usage_counts_are_not_reported(provider, usage):
    raw = '{"choices": [{"message": {"content": "hi"}}], "usage": ' + usage + "}"
    c = _complete(provider(_reply(None, raw=raw)))
    assert c.text == "hi" and not c.usage_reported
    assert (c.prompt_tokens, c.completion_tokens) in {(0, 0), (0, 3), (12, 0)}


def test_request_building_errors_surface_only_the_class_name(provider):
    key = "sk-test-SECRET-é-123"  # non-ASCII: the header cannot be encoded
    p = provider(lambda r: pytest.fail("must not be sent"), api_key=SecretStr(key))
    with pytest.raises(ProviderError) as e:
        _complete(p)
    assert str(e.value) == "comparer: provider call failed (UnicodeEncodeError)"
    assert e.value.attempts == 1 and key not in str(e.value)

    p = provider(lambda r: pytest.fail("must not be sent"))
    with pytest.raises(ProviderError) as e:
        _complete(p, user="lone \ud800 surrogate")
    assert str(e.value) == "comparer: provider call failed (UnicodeEncodeError)"

    p = provider(lambda r: pytest.fail("must not be sent"), base_url="http://sk-SECRET\x00h/v1")
    with pytest.raises(ProviderError) as e:
        _complete(p)
    assert str(e.value) == "comparer: provider call failed (InvalidURL)"


@pytest.mark.parametrize(
    "message, chars",
    [
        ({"content": "hi", "reasoning": None, "reasoning_content": "abcd"}, 4),
        ({"content": "hi", "reasoning": "", "reasoning_content": "abc"}, 3),
        ({"content": "hi", "reasoning": "xy", "reasoning_content": "abc"}, 2),
        ({"content": "hi", "reasoning": 7}, None),
        ({"content": "hi"}, None),
    ],
)
def test_reasoning_size_falls_back_to_reasoning_content(provider, message, chars):
    c = _complete(provider(_reply(message)))
    assert c.text == "hi" and c.reasoning_chars == chars


@pytest.mark.parametrize("finish, want", [("x" * 100, "x" * 32), ("stop", "stop"), (5, None)])
def test_finish_reason_is_capped(provider, finish, want):
    assert _complete(provider(_reply({"content": "hi"}, finish=finish))).finish_reason == want
