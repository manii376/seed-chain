from seed_chain.store import Store


def test_roundtrip():
    s = Store(":memory:")
    jid = s.create("solve", "hello")
    s.event(jid, "plan", {"n": 1})
    s.event(jid, "write", {"n": 2})
    assert s.get(jid)["status"] == "queued"
    s.finish(jid, {"answer": "ok"})
    job = s.get(jid)
    assert job["status"] == "completed" and job["result"] == {"answer": "ok"}
    assert [(e["seq"], e["stage"], e["data"]) for e in job["events"]] == [
        (1, "job_queued", {"status": "queued"}),
        (2, "plan", {"n": 1}),
        (3, "write", {"n": 2}),
        (4, "job_completed", {"status": "completed"}),
    ]
    s.finish(jid, None, "boom")  # a terminal job is never overwritten
    assert s.get(jid) == job


def test_ids_unique_and_long():
    s = Store(":memory:")
    ids = {s.create("baseline", "p") for _ in range(200)}
    assert len(ids) == 200 and all(len(i) >= 20 for i in ids)


def test_restart_marks_running_interrupted(tmp_path):
    db = str(tmp_path / "jobs.db")
    s1 = Store(db)
    running = s1.create("solve", "p")
    s1.start(running)
    done = s1.create("solve", "p")
    s1.finish(done, {"ok": True})
    s2 = Store(db)
    assert s2.get(running)["status"] == "interrupted"
    assert "restart" in s2.get(running)["error"]
    assert s2.get(done)["status"] == "completed"


def test_injection_job_id_returns_none():
    s = Store(":memory:")
    s.create("solve", "p")
    for bad in ["' OR '1'='1", "x'; DROP TABLE jobs; --", ""]:
        assert s.get(bad) is None
    assert s.create("solve", "still works")
