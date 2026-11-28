"""Phase A product corrections (mock provider only, no network).

A: no unverified draft as the answer; partial finalization; budget reserve; deadline.
B: gap routing before dependants run. C: revision with counter-evidence, back to the author.
D: conservative deduplication. I: the workstreams together, and the central invariant:
nothing that has not passed approval enters the final answer as an established claim."""

import asyncio

import pytest
from conftest import make_settings

from seed_chain import mock
from seed_chain.mock import MockProvider, _claim, _load
from seed_chain.pipeline import Pipeline, dedup_key, final_reserve, work_deadline
from seed_chain.provider import BudgetExceeded, ProviderError, Runner
from seed_chain.server import JobService
from seed_chain.store import Store

PROMPT = "Plan the batches."
DRAFT_ONLY = "UNVERIFIED-DRAFT-SENTENCE-7731"


def trail(r):
    return {c["id"]: c for c in r["claim_trail"]}


def calls(p, name):
    return [q for q in p.requests if q.name == name]


def run(handlers=None, provider=None, max_calls=300, deadline_s=None, ablations=(), **kw):
    s = make_settings(**kw)
    p = provider or MockProvider(handlers)
    runner = Runner(p, s.model, max_calls=max_calls)
    pipe = Pipeline(runner, s, ablations=set(ablations), deadline_s=deadline_s)
    return asyncio.run(pipe.solve(PROMPT)), p, runner


def assert_invariant(r):
    """Every written sentence rests only on decided claims: the answer section on accepted ones,
    the assumptions section on accepted or assumption ones. Every accepted claim was verified
    after its last revision. The generalist draft is never the answer."""
    assert r["fallback"] is None
    t = trail(r)
    fa = r["final_answer"]
    if fa is None:
        assert r["outcome"]["team"] == "unavailable" and r["stopped"] is not None
        assert r["baseline_answer"] not in r["final_text"]
        return
    for s in fa["answer"]:
        assert all(t[c]["status"] == "accepted" for c in s["claims"]), s
    for s in fa["assumptions_section"]:
        assert all(t[c]["status"] in ("accepted", "assumption") for c in s["claims"]), s
    for c in t.values():
        if c["status"] != "accepted":
            continue
        stages = [e["stage"] for e in c["events"]]
        last_rev = max((i for i, e in enumerate(c["events"])
                        if e["stage"] == "revision" and e.get("outcome") == "ok"), default=-1)  # fmt: skip
        verified = [i for i, s in enumerate(stages) if s == "verify" and i > last_rev]
        assert verified and "blind_answer" in c["events"][verified[-1]], c["id"]


def task(tid, deps=(), tools=("none",)):
    return {"id": tid, "goal": f"goal {tid}", "inputs": ["user prompt"], "output": "claims",
            "depends_on": list(deps), "tools": list(tools)}  # fmt: skip


def plan_of(*tasks):
    return lambda v: {"understanding": "u", "constraints": [], "tasks": list(tasks),
                      "parallelisable": False, "notes": ""}  # fmt: skip


def no_claims(v):
    return {"claims": []}


def exhausted(name):
    def f(v):
        raise BudgetExceeded(f"request-attempt budget of 120 exhausted during {name}")

    return f


# ================================================================ A: partial finalization


def test_a1_budget_stop_keeps_only_approved_claims():
    # round 0 decides; the revision of C3 ("22 units", wrong) cannot run: the team stops there
    r, p, _ = run({"revision_worker": exhausted("revision_worker")})
    t = trail(r)
    assert r["outcome"]["team"] == "partial" and r["status"] == "incomplete"
    assert r["stopped"]["kind"] == "budget" and r["stopped"]["stage"] == "revision"
    assert t["C3"]["status"] == "rejected" and "22 units" not in r["final_text"]
    assert {c for s in r["final_answer"]["answer"] for c in s["claims"]} <= {
        k for k, c in t.items() if c["status"] == "accepted"
    }
    assert r["final_answer"]["answer"]  # approved work survived the stop
    assert_invariant(r)


def test_a2_unverified_draft_sentence_never_reaches_final_text():
    draft = mock.generalist_answer({}) + " " + DRAFT_ONLY + "."
    for handlers in (
        {"revision_worker": exhausted("revision_worker")},  # partial
        {"specialist_worker": exhausted("specialist_worker")},  # unavailable
        {},
    ):  # fmt: skip  (a full run, too)
        r, _, _ = run({"generalist_answer": lambda v: draft, **handlers})
        assert DRAFT_ONLY in r["baseline_answer"]  # kept in the trace for analysis
        assert DRAFT_ONLY not in r["final_text"]
        assert_invariant(r)


def test_a3_unsupported_writer_content_is_removed_after_a_stop():
    # the mock writer always adds "Success is guaranteed." citing a real claim
    r, _, _ = run({"revision_worker": exhausted("revision_worker")})
    assert "Success is guaranteed." not in r["final_text"]
    assert any(x["sentence"] == "Success is guaranteed." for x in r["removed_sentences"])
    assert r["stages"]["leak_check"]["status"] == "completed"


def test_a3_finalizer_that_cannot_run_fails_closed():
    r, _, _ = run({"revision_worker": exhausted("revision_worker"),
                   "leak_checker": exhausted("leak_checker")})  # fmt: skip
    assert r["outcome"]["team"] == "unavailable" and r["final_answer"] is None
    assert "Success is guaranteed." not in r["final_text"]
    assert r["stages"]["leak_check"]["status"] == "failed"
    assert_invariant(r)


def test_a3_leak_checker_provider_error_withholds_everything():
    def down(v):
        raise ProviderError("HTTP 503")

    r, _, _ = run({"revision_worker": exhausted("revision_worker"), "leak_checker": down})
    assert r["outcome"]["team"] == "unavailable" and r["final_answer"] is None
    assert all(x["reason"] == "leak check unavailable" for x in r["removed_sentences"])


def test_a4_provider_failure_after_verification_preserves_approved_work():
    def flaky_verifier(v):
        if "18 * 2" in str(v["question"]):
            raise ProviderError("HTTP 503: no provider is available")
        return mock.blind_verifier(v)

    def writer_down(v):
        raise ProviderError("HTTP 503")

    r, _, _ = run({"blind_verifier": flaky_verifier, "closed_book_writer": writer_down})
    t = trail(r)
    doubled = next(c for c in t.values() if "Doubling 18" in c["claim"]["text"])
    assert doubled["status"] != "accepted"  # unverifiable: at most a labelled assumption
    assert r["stages"]["write"]["recovery"] == "claim-per-sentence writer"
    assert r["final_answer"]["answer"] and r["outcome"]["team"] == "completed"
    assert_invariant(r)


def test_a5_budget_before_finalization_capacity_returns_no_answer():
    r, p, runner = run(max_calls=5)
    assert r["outcome"]["team"] == "unavailable" and r["fallback"] is None
    assert r["final_answer"] is None and mock.generalist_answer({}) not in r["final_text"]
    assert runner.usage.provider_request_attempts <= 5
    assert_invariant(r)


@pytest.mark.parametrize("max_calls", [14, 18, 22, 26, 30])
def test_a5_reserve_lets_writer_and_leak_checker_run_after_work_stops(max_calls):
    r, p, runner = run(max_calls=max_calls)
    assert runner.usage.provider_request_attempts <= max_calls
    approved = any(c["status"] in ("accepted", "assumption") for c in r["claim_trail"])
    assert approved == (max_calls >= 22)  # from 22 on, some claims are decided (not vacuous)
    if approved:  # whatever was approved is written and leak-checked, never dropped
        names = [q.name for q in p.requests]
        assert "closed_book_writer" in names and "leak_checker" in names
        assert r["stages"]["leak_check"]["status"] == "completed"
        assert r["outcome"]["team"] == "partial" and r["final_answer"]["answer"]
    assert_invariant(r)


@pytest.mark.parametrize("max_calls", range(10, 42, 2))
def test_a5_a_round_never_verifies_more_than_it_can_decide(max_calls):
    """Verifying claims the budget cannot carry through consistency would decide nothing:
    every claim a round verified ends decided; the rest stay undecided and are not written."""
    r, _, runner = run(max_calls=max_calls)
    assert runner.usage.provider_request_attempts <= max_calls
    for c in r["claim_trail"]:
        verified = [e for e in c["events"] if e["stage"] == "verify" and "blind_answer" in e]
        if verified and not c["revisions"]:
            assert c["status"] != "pending", c["id"]
    assert_invariant(r)


class SlowOn(MockProvider):
    def __init__(self, names, delay=5.0, handlers=None):
        super().__init__(handlers)
        self.names, self.delay = set(names), delay

    async def complete(self, req):
        if req.name in self.names:
            await asyncio.sleep(self.delay)
        return await super().complete(req)


def test_a6_deadline_stops_work_and_never_reports_a_full_run():
    r, _, _ = run(provider=SlowOn({"specialist_worker"}), deadline_s=0.3)
    assert r["status"] == "incomplete" and r["outcome"]["team"] != "completed"
    assert r["stopped"]["kind"] == "deadline" and r["stopped"]["stage"] == "specialists"
    assert r["stages"]["specialists"]["status"] == "failed"
    assert_invariant(r)


def test_a6_deadline_after_approval_keeps_approved_claims():
    r, _, _ = run(provider=SlowOn({"revision_worker"}), deadline_s=0.5)
    assert r["stopped"]["kind"] == "deadline" and r["outcome"]["team"] == "partial"
    assert r["final_answer"]["answer"]
    assert_invariant(r)


def test_a6_work_deadline_leaves_room_for_finalization():
    assert work_deadline(900, 120) == 675  # a quarter of the job, at most 2 call timeouts
    assert work_deadline(900, 30) == 840
    assert work_deadline(0.5, 120) == 0.375
    assert final_reserve(2) == 6


def test_a7_no_approved_claims_is_a_failed_mcp_job_not_an_answer():
    svc = JobService(make_settings(max_calls_per_job=5), provider=MockProvider(),
                     store=Store(":memory:"))  # fmt: skip

    async def go():
        env = await svc.start("solve", PROMPT)
        while not svc.store.get(env["job_id"])["done"]:
            await asyncio.sleep(0.01)
        return svc.trace(env["job_id"])

    t = asyncio.run(go())
    assert t["status"] == "failed" and t["result"] is None
    assert t["error"].startswith("no verified answer: request-attempt budget")
    p = t["partial_result"]
    assert p["outcome"]["team"] == "unavailable" and p["final_answer"] is None
    assert p["baseline_answer"] and p["baseline_answer"] not in p["final_text"]


def test_a7_completed_run_where_nothing_survives_says_so():
    def none_supported(v):
        return {"results": [{"index": i["index"], "supported": False, "reason": "no"}
                            for i in _load(v["items_json"])]}  # fmt: skip

    r, _, _ = run({"leak_checker": none_supported})
    assert r["outcome"]["team"] == "completed" and r["final_answer"]["answer"] == []
    assert "No claims survived verification" in r["final_text"]


@pytest.mark.parametrize("bad", ["question_writer", "closed_book_writer", "comparer"])
@pytest.mark.parametrize("max_calls", [9, 17, 25, 33, 41, 60])
def test_a8_cap_holds_with_json_retries_and_finalization(bad, max_calls):
    r, p, runner = run({bad: lambda v: "not json"}, max_calls=max_calls)
    assert runner.usage.provider_request_attempts <= max_calls
    assert len(p.requests) <= max_calls  # every attempt the provider saw was counted
    assert_invariant(r)


# ================================================================ B: gap routing


def gap_world(answer="Friday"):
    seen = []

    def specialist(v):
        t = _load(v["task_json"])
        ids = v["claim_ids"]
        got = _load(v["peer_answers_json"])
        seen.append({"task": t["id"], "answers": got, "deps": _load(v["dependency_claims_json"])})
        if t["id"] == "T1":
            if got:
                return {"claims": [_claim(ids[0], "T1", "The deadline is Friday.", "fact",
                                          "given")], "gaps": [], "messages": []}  # fmt: skip
            gap = {"id": "G1", "asked_by": "T1", "question": "What is the deadline?",
                   "why_needed": "Scheduling depends on it.", "route": "lead"}  # fmt: skip
            return {"claims": [_claim(ids[0], "T1", "The deadline is not known.", "fact",
                                      "given")], "gaps": [gap], "messages": []}  # fmt: skip
        return {"claims": [_claim(ids[0], "T2", "Work is scheduled before the deadline.",
                                  "fact", "derivation")], "gaps": [], "messages": []}  # fmt: skip

    def gap_answerer(v):
        if isinstance(answer, Exception):
            raise answer
        return {"from": v["responder"], "to": v["asker"], "type": "answer", "body": answer}

    handlers = {"lead_planner": plan_of(task("T1"), task("T2", ["T1"])),
                "claim_extractor": no_claims, "specialist_worker": specialist,
                "gap_answerer": gap_answerer}  # fmt: skip
    return handlers, seen


def test_b1_dependant_receives_the_resolved_upstream_result():
    handlers, seen = gap_world()
    r, _, _ = run(handlers)
    assert [s["task"] for s in seen] == ["T1", "T1", "T2"]  # T2 waits for T1's re-run
    assert seen[1]["answers"][0]["answer"] == "Friday"
    assert [d["text"] for d in seen[2]["deps"]] == ["The deadline is Friday."]
    assert_invariant(r)


def test_b2_stale_upstream_claim_is_gone_and_dependant_is_not_downgraded():
    handlers, seen = gap_world()
    r, _, _ = run(handlers)
    texts = [c["claim"]["text"] for c in r["claim_trail"]]
    assert "The deadline is not known." not in texts and "The deadline is Friday." in texts
    assert all("not known" not in d["text"] for d in seen[2]["deps"])
    t2 = next(c for c in r["claim_trail"] if c["claim"]["task_id"] == "T2")
    assert t2["status"] == "accepted"  # its dependency was final when it ran: no downgrade


@pytest.mark.parametrize("answer", ["UNKNOWN", ProviderError("HTTP 503")])
def test_b3_unanswered_gap_stays_open_and_nothing_is_fabricated(answer):
    handlers, seen = gap_world(answer)
    r, _, _ = run(handlers)
    assert [s["task"] for s in seen] == ["T1", "T2"]  # no re-run without an answer
    assert [g["question"] for g in r["open_gaps"]] == ["What is the deadline?"]
    route = r["gap_routing"][0]
    assert route["status"].startswith("unanswered")
    assert "Friday" not in r["final_text"]


def test_b4_trace_records_asker_recipient_responder_and_updated_claims():
    handlers, _ = gap_world()
    r, _, _ = run(handlers)
    (route,) = r["gap_routing"]
    assert route == {"asker": "T1", "item": route["item"], "kind": "gap", "addressed_to": "lead",
                     "question": "What is the deadline?", "context": "lead",
                     "answered_by": "gap_answerer", "status": "answered", "answer": "Friday"}  # fmt: skip
    first, rerun = [x for x in r["specialist_runs"] if x["task_id"] == "T1"]
    assert rerun["run"] == "rerun" and rerun["answers_received"][0]["answer"] == "Friday"
    assert rerun["superseded_claims"] == first["admitted_claims"]
    assert rerun["admitted_claims"] and rerun["admitted_claims"] != first["admitted_claims"]
    answer = [m for m in r["messages"] if m["type"] == "answer"]
    assert answer and answer[0]["from"] == "lead" and answer[0]["to"] == "T1"


def test_b4_ask_to_a_task_that_has_not_run_is_answered_from_the_lead_honestly():
    def specialist(v):
        t = _load(v["task_json"])
        msgs = ([{"from": "T1", "to": "T2", "type": "ask", "body": "What will you compute?"}]
                if t["id"] == "T1" and not _load(v["peer_answers_json"]) else [])  # fmt: skip
        return {"claims": [_claim(v["claim_ids"][0], t["id"], f"Claim of {t['id']}.", "fact",
                                  "given")], "gaps": [], "messages": msgs}  # fmt: skip

    r, p, _ = run({"lead_planner": plan_of(task("T1"), task("T2", ["T1"])),
                   "claim_extractor": no_claims, "specialist_worker": specialist})  # fmt: skip
    (route,) = r["gap_routing"]
    assert route["addressed_to"] == "T2" and route["context"] == "lead"
    assert "has not run yet" in route["note"]
    assert calls(p, "gap_answerer")[0].variables["responder"] == "lead"


def test_b5_gap_rounds_are_bounded():
    def always_asks(v):
        t = _load(v["task_json"])
        gap = {"id": "G1", "asked_by": t["id"], "question": f"Question from {t['id']}?",
               "why_needed": "x", "route": "lead"}  # fmt: skip
        return {"claims": [_claim(v["claim_ids"][0], t["id"], f"Claim {t['id']}.", "fact",
                                  "given")], "gaps": [gap], "messages": []}  # fmt: skip

    r, p, _ = run({"lead_planner": plan_of(task("T1"), task("T2", ["T1"]), task("T3", ["T2"])),
                   "claim_extractor": no_claims, "specialist_worker": always_asks,
                   "gap_answerer": lambda v: {"from": v["responder"], "to": v["asker"],
                                              "type": "answer", "body": "An answer."}})  # fmt: skip
    assert len(calls(p, "gap_answerer")) == 3  # one per task's first run; re-runs never re-route
    assert len(calls(p, "specialist_worker")) == 6
    assert len(r["open_gaps"]) == 3  # each re-run's new GAP stays open


def test_b5_no_communication_ablation_routes_nothing():
    handlers, seen = gap_world()
    r, p, _ = run(handlers, ablations=("no_communication",))
    assert not calls(p, "gap_answerer") and [s["task"] for s in seen] == ["T1", "T2"]
    assert r["stages"]["communication"]["reason"] == "ablated: no_communication"


# ================================================================ C: revision feedback


def wrong_double(v):
    t = _load(v["task_json"])
    if t["id"] == "T2":
        return {"claims": [_claim(v["claim_ids"][0], "T2", "Doubling 18 gives 35.", "number",
                                  "calculation", "18 * 2")], "gaps": [], "messages": []}  # fmt: skip
    return mock.specialist_worker(v)


def test_c1_author_receives_the_independent_counter_evidence():
    r, p, _ = run({"specialist_worker": wrong_double})
    rev = next(q for q in calls(p, "revision_worker")
               if "Doubling" in _load(q.variables["claim_json"])["text"])  # fmt: skip
    fb = rev.variables["problem"]
    assert fb["author"] == "T2" and fb["author_task"]["id"] == "T2"
    assert fb["verification_question"] == "What is 18 * 2?"
    assert fb["independent_answer"] == {"answer": "36", "basis": "calculation",
                                        "confidence": "high"}  # fmt: skip
    assert fb["comparer"]["verdict"] == "disagree" and fb["numeric_check"]["status"] == "fail"
    assert "35" not in str(calls(p, "blind_verifier")[0].variables)  # still blind beforehand


def test_c1_generalist_claims_go_back_to_the_generalist():
    r, p, _ = run()
    # (the mock revision handler edits claim_json in place, so match on the feedback)
    fb = next(q.variables["problem"] for q in calls(p, "revision_worker")
              if q.variables["problem"]["verification_question"] == "What is 3 * 7?")  # fmt: skip
    assert fb["author"] == "generalist" and fb["independent_answer"]["answer"] == "21"


def test_c2_corrected_claim_returns_to_pending_and_is_verified_again():
    r, p, _ = run({"specialist_worker": wrong_double})
    c = next(c for c in r["claim_trail"] if c["claim"]["text"] == "Doubling 18 gives 36.")
    stages = [e["stage"] for e in c["events"]]
    assert c["status"] == "accepted" and c["revisions"] == 1
    assert stages.index("revision") < len(stages) - 1 - stages[::-1].index("verify")
    qs = [q for q in calls(p, "question_writer")
          if _load(q.variables["claim_json"])["id"] == c["id"]]  # fmt: skip
    assert len(qs) == 2  # a fresh, blind verification of the corrected text
    assert_invariant(r)


def test_c3_withdrawal_and_assumption_downgrade():
    r, _, _ = run({"specialist_worker": wrong_double, "revision_worker": no_claims})
    c = next(c for c in r["claim_trail"] if "Doubling 18" in c["claim"]["text"])
    assert c["status"] == "rejected"
    assert any(e.get("reason") == "withdrawn by its author" for e in c["events"])
    assert "35" not in r["final_text"]

    def to_assumption(v):  # the mock's own path for claims without an expression
        c = _load(v["claim_json"])
        c.update(kind="assumption", text="Assumption: " + c["text"],
                 evidence={"type": "assumption", "detail": "cannot be established",
                           "expression": None, "depends_on": []})  # fmt: skip
        return {"claims": [c]}

    r, _, _ = run({"specialist_worker": wrong_double, "revision_worker": to_assumption})
    c = next(c for c in r["claim_trail"] if "Doubling 18" in c["claim"]["text"])
    assert c["status"] == "assumption" and c["claim"]["text"].startswith("Assumption:")
    assert_invariant(r)


def stubborn(v):  # always returns a different, still wrong number
    c = _load(v["claim_json"])
    c["text"] = c["text"].rstrip(".") + "0."
    return {"claims": [c]}


def test_c4_c5_revisions_never_bypass_verification_and_stop_at_two():
    r, p, _ = run({"specialist_worker": wrong_double, "revision_worker": stubborn})
    c = next(c for c in r["claim_trail"] if "Doubling 18" in c["claim"]["text"])
    assert c["revisions"] == 2 and c["status"] == "rejected"
    assert any("revision limit reached" in (e.get("reason") or "") for e in c["events"])
    assert len([e for e in c["events"] if e["stage"] == "verify"]) == 3  # every version checked
    assert all(c["id"] not in s["claims"] for s in r["final_answer"]["answer"])
    assert_invariant(r)


def test_c6_trace_names_author_reason_verifier_answer_revision_and_decision():
    r, _, _ = run({"specialist_worker": wrong_double})
    c = next(c for c in r["claim_trail"] if c["claim"]["text"] == "Doubling 18 gives 36.")
    rev = next(e for e in c["events"] if e["stage"] == "revision" and e.get("outcome") == "ok")
    assert rev["author"] == "T2" and rev["revised_by"] == "revision_worker"
    assert rev["feedback"]["independent_answer"]["answer"] == "36"
    assert "evaluates to 36" in rev["feedback"]["decision_reason"]
    decisions = [e["status"] for e in c["events"] if e["stage"] == "decision"]
    assert decisions == ["revise", "accepted"]
    assert [v["text"] for v in c["versions"]] == ["Doubling 18 gives 35.", "Doubling 18 gives 36."]


def test_c_revised_claim_reverifies_its_accepted_dependants():
    def extractor(v):
        a = _claim("C1", "T1", "Three batches of 7 units give 22 units.", "number",
                   "calculation", "3 * 7")  # fmt: skip
        b = _claim("C2", "T1", "The batches fill the order.", "fact", "derivation")
        b["evidence"]["depends_on"] = ["C1"]
        return {"claims": [a, b]}

    r, p, _ = run({"claim_extractor": extractor}, ablations=("no_specialists",))
    t = trail(r)
    assert t["C1"]["status"] == "accepted" and t["C1"]["revisions"] == 1
    assert t["C2"]["status"] == "accepted"
    assert len([e for e in t["C2"]["events"] if e["stage"] == "verify"]) == 2
    assert any(
        "a claim it depends on was revised" in (e.get("reason") or "") for e in t["C2"]["events"]
    )
    assert_invariant(r)


# ================================================================ D: deduplication


def specialist_says(text, kind="number", etype="calculation", expr="120 * 0.15", deps=()):
    def f(v):
        t = _load(v["task_json"])
        if t["id"] != "T2":
            return mock.specialist_worker(v)
        c = _claim(v["claim_ids"][0], "T2", text, kind, etype, expr)
        c["evidence"]["depends_on"] = list(deps)
        return {"claims": [c], "gaps": [], "messages": []}

    return f


def test_d1_identical_generalist_and_specialist_claim_verified_once():
    r, p, _ = run({"specialist_worker": specialist_says("15% of 120 is 18.")})
    matches = [c for c in r["claim_trail"] if c["claim"]["text"] == "15% of 120 is 18."]
    assert len(matches) == 1
    (c,) = matches
    assert c["origin"] == "baseline" and c["status"] == "accepted"
    assert [(m["origin"], m["task_id"]) for m in c["merged_from"]] == [("specialist", "T2")]
    assert any(e["stage"] == "merge" for e in c["events"])
    t2 = next(x for x in r["specialist_runs"] if x["task_id"] == "T2")
    assert t2["merged_into"] == [c["id"]] and t2["admitted_claims"] == []
    asked = [q for q in calls(p, "question_writer")
             if _load(q.variables["claim_json"])["text"] == "15% of 120 is 18."]  # fmt: skip
    assert len(asked) == 1


def test_d1_merged_specialist_claim_is_still_a_dependency_of_downstream_tasks():
    seen = {}

    def f(v):
        t = _load(v["task_json"])
        if t["id"] == "T3":
            seen["deps"] = [d["text"] for d in _load(v["dependency_claims_json"])]
        return specialist_says("15% of 120 is 18.")(v)

    run({"specialist_worker": f})
    assert "15% of 120 is 18." in seen["deps"]


@pytest.mark.parametrize("text", [
    "15% of 120 is not 18.",       # negation
    "15% of 120 is 19.",           # number
    "15% of 120 is -18.",          # sign
    "15% of 120 is 18 USD.",       # unit
    "15% of 120 EUR is 18.",       # unit / currency
    "In 2023, 15% of 120 is 18.",  # date / timeframe
    "15% of 120 is 18 in France.", # location
    "If taxed, 15% of 120 is 18.", # condition
    "Roughly 15% of 120 is 18.",   # scope / quantifier
    "15% Of 120 is 18.",           # case is not normalised either
    "15% of 120 is 1,8.",          # punctuation inside numbers
])  # fmt: skip
def test_d2_claims_that_differ_in_meaning_are_not_merged(text):
    r, p, _ = run({"specialist_worker": specialist_says(text)})
    texts = [c["versions"][0]["text"] for c in r["claim_trail"]]  # as submitted
    assert "15% of 120 is 18." in texts and text in texts
    assert all(not c["merged_from"] for c in r["claim_trail"])


@pytest.mark.parametrize("variant", [
    {"etype": "knowledge", "expr": None, "kind": "number"},   # different evidence type
    {"expr": "0.15 * 120"},                                    # different expression
    {"kind": "fact", "etype": "given", "expr": None},          # different kind
    {"deps": ["C1"]},                                          # different dependencies
    {"etype": "source", "expr": None},                         # sources are never merged
])  # fmt: skip
def test_d3_incompatible_evidence_or_dependencies_stay_separate(variant):
    kw = {"kind": "number", "etype": "calculation", "expr": "120 * 0.15", **variant}
    r, _, _ = run({"specialist_worker": specialist_says("15% of 120 is 18.", **kw)})
    assert len([c for c in r["claim_trail"] if c["claim"]["text"] == "15% of 120 is 18."]) == 2


def test_d3_whitespace_and_final_full_stop_are_the_only_normalisation():
    a = _claim("C1", "T1", "15% of 120 is 18.", "number", "calculation", "120 * 0.15")
    b = _claim("C2", "T2", "15%  of 120 is 18", "number", "calculation", "120  * 0.15")
    from seed_chain.contracts import Claim

    assert dedup_key(Claim.model_validate(a)) == dedup_key(Claim.model_validate(b))


def test_d4_rejected_baseline_claim_with_a_merged_duplicate_is_still_reported():
    r, _, _ = run({"specialist_worker": specialist_says(
        "Three batches of 7 units give 22 units.", expr="3 * 7"),
        "revision_worker": stubborn})  # fmt: skip
    rejected = {x["text"] for x in r["rejected_baseline_claims"]}
    assert "Three batches of 7 units give 22 units." in rejected
    c = next(c for c in r["claim_trail"]
             if c["versions"][0]["text"] == "Three batches of 7 units give 22 units.")  # fmt: skip
    assert c["status"] == "rejected" and c["merged_from"][0]["task_id"] == "T2"


def test_d5_deduplication_saves_verifier_calls():
    _, dup, _ = run({"specialist_worker": specialist_says("15% of 120 is 18.")})
    _, apart, _ = run({"specialist_worker": specialist_says("15% of 120 is 18 USD.")})
    for name in ("question_writer", "blind_verifier", "comparer"):
        assert len(calls(apart, name)) - len(calls(dup, name)) == 1, name


def test_d_rerun_drops_the_askers_merged_duplicates():
    def f(v):  # T2 duplicates C2 on its first run, then (after an answer) says something else
        t = _load(v["task_json"])
        if t["id"] != "T2":
            return mock.specialist_worker(v)
        if _load(v["peer_answers_json"]):
            return {"claims": [_claim(v["claim_ids"][0], "T2", "Doubling 18 gives 36.",
                                      "number", "calculation", "18 * 2")],
                    "gaps": [], "messages": []}  # fmt: skip
        return {"claims": [_claim(v["claim_ids"][0], "T2", "15% of 120 is 18.", "number",
                                  "calculation", "120 * 0.15")], "gaps": [],
                "messages": [{"from": "T2", "to": "T1", "type": "ask", "body": "Which?"}]}  # fmt: skip

    r, _, _ = run({"specialist_worker": f})
    c = next(c for c in r["claim_trail"] if c["claim"]["text"] == "15% of 120 is 18.")
    assert c["merged_from"] == []  # the superseded first run no longer vouches for it


# ================================================================ I: integration


def test_i_everything_at_once_keeps_the_invariant():
    """A gap answer changes an upstream claim, a specialist duplicates a draft claim, a wrong
    claim is revised and its dependant re-verified, and the budget runs out partway."""
    handlers, _ = gap_world()

    def specialist(v):
        out = handlers["specialist_worker"](v)
        t = _load(v["task_json"])
        if t["id"] == "T2":
            out["claims"].append(_claim("C299", "T2", "15% of 120 is 18.", "number",
                                        "calculation", "120 * 0.15"))  # fmt: skip
        return out

    def extractor(v):
        a = _claim("C1", "T1", "Three batches of 7 units give 22 units.", "number",
                   "calculation", "3 * 7")  # fmt: skip
        b = _claim("C2", "T1", "The batches fill the order.", "fact", "derivation")
        b["evidence"]["depends_on"] = ["C1"]
        c = _claim("C3", "T2", "15% of 120 is 18.", "number", "calculation", "120 * 0.15")
        return {"claims": [a, b, c]}

    draft = "Three batches of 7 units give 22 units. " + DRAFT_ONLY + "."
    base = {**handlers, "specialist_worker": specialist, "claim_extractor": extractor,
            "generalist_answer": lambda v: draft}  # fmt: skip
    full, p, _ = run(base)
    assert_invariant(full)
    assert next(c for c in full["claim_trail"] if c["claim"]["text"] == "15% of 120 is 18.")[
        "merged_from"
    ]
    n = len(p.requests)
    for max_calls in range(8, n + 2, 3):  # a budget stop at every stage
        r, _, runner = run(base, max_calls=max_calls)
        assert runner.usage.provider_request_attempts <= max_calls
        assert DRAFT_ONLY not in r["final_text"] and "22 units" not in r["final_text"]
        assert_invariant(r)


def test_i_blind_verifier_never_sees_any_claim_text_in_any_round():
    r, p, _ = run({"specialist_worker": wrong_double})
    texts = {v["text"] for c in r["claim_trail"] for v in c["versions"]}
    for q in calls(p, "blind_verifier"):
        assert set(q.variables) == {"prompt", "question", "answer_type", "claim_id",
                                    "tool_results"}  # fmt: skip
        for t in texts:
            assert t not in str(q.variables), t


# ================================================================ review findings


def test_review_m1_revision_cannot_launder_a_refuted_claim_into_an_assumption():
    def relabel(v):  # keeps the refuted number, only calls it an assumption
        c = _load(v["claim_json"])
        c.update(kind="assumption", text="Assumption: " + c["text"],
                 evidence={"type": "assumption", "detail": "x", "expression": None,
                           "depends_on": []})  # fmt: skip
        return {"claims": [c]}

    def calc_disagrees(v):  # the independent check still contradicts the relabelled claim
        c = _load(v["claim_json"])
        verdict = "disagree" if "35" in c["text"] else "agree"
        return {"claim_id": c["id"], "verdict": verdict, "reason": "r"}

    r, _, _ = run({"specialist_worker": wrong_double, "revision_worker": relabel,
                   "comparer": calc_disagrees})  # fmt: skip
    c = next(c for c in r["claim_trail"] if "Doubling 18" in c["claim"]["text"])
    assert c["status"] == "rejected" and "35" not in r["final_text"]
    assert any("still contradicts" in (e.get("reason") or "") for e in c["events"])


def test_review_m2_failed_rerun_keeps_the_first_run_claims():
    handlers, seen = gap_world()
    first = handlers["specialist_worker"]

    def rerun_fails(v):
        if _load(v["peer_answers_json"]):
            raise ProviderError("HTTP 503")
        return first(v)

    r, _, _ = run({**handlers, "specialist_worker": rerun_fails})
    texts = [c["claim"]["text"] for c in r["claim_trail"]]
    assert "The deadline is not known." in texts  # kept, and verified like any claim
    assert r["stages"]["communication"]["status"] == "partial"
    assert any("first-run claims kept" in w for w in r["warnings"])
    assert_invariant(r)


def test_review_m3_identity_halt_in_finalization_keeps_its_kind():
    from seed_chain.provider import IdentityUnverified

    def halted(v):
        raise IdentityUnverified("reply not from the pinned model")

    r, _, _ = run({"closed_book_writer": halted})
    assert r["outcome"]["team"] == "unavailable"
    assert r["stopped"]["kind"] == "identity_unverified"


def test_review_m4_cancelled_calls_leave_a_record_with_unknown_usage():
    class SlowAfterSend(MockProvider):  # the request has gone out when the deadline fires
        async def complete(self, req):
            if req.name == "specialist_worker":
                req.before_send()
                await asyncio.sleep(5)
            return await super().complete(req)

    r, _, runner = run(provider=SlowAfterSend(), deadline_s=0.3)
    u = r["usage"]
    assert r["stopped"]["kind"] == "deadline" and u["unrecorded_attempts"] >= 1
    assert u["reported_cost_complete"] is False and u["reported_cost_usd"] is None
    assert u["estimated_cost_usd"] is None

    full, _, _ = run()  # nothing cancelled: no unrecorded attempts are reported
    assert "unrecorded_attempts" not in full["usage"]


def test_review_l1_a_foreign_timeout_is_not_a_deadline():
    def times_out(v):
        raise TimeoutError("something inside timed out")

    with pytest.raises(TimeoutError):
        run({"specialist_worker": times_out})  # no deadline set: an ordinary job failure
    with pytest.raises(TimeoutError):
        run({"specialist_worker": times_out}, deadline_s=60)  # ours has not expired


def test_review_l2_dependants_are_reverified_transitively():
    def extractor(v):
        a = _claim("C1", "T1", "Three batches of 7 units give 22 units.", "number",
                   "calculation", "3 * 7")  # fmt: skip
        b = _claim("C2", "T1", "The batches fill the order.", "fact", "derivation")
        c = _claim("C3", "T1", "The order ships on time.", "fact", "derivation")
        b["evidence"]["depends_on"], c["evidence"]["depends_on"] = ["C1"], ["C2"]
        return {"claims": [a, b, c]}

    r, _, _ = run({"claim_extractor": extractor}, ablations=("no_specialists",))
    t = trail(r)
    for cid in ("C2", "C3"):
        assert len([e for e in t[cid]["events"] if e["stage"] == "verify"]) == 2, cid
    assert_invariant(r)


def test_review_l3_unanswered_search_gap_names_no_answerer():
    handlers, _ = gap_world()
    first = handlers["specialist_worker"]

    def tool_gap(v):
        out = first(v)
        for g in out["gaps"]:
            g["route"] = "tool"
        return out

    r, _, _ = run({**handlers, "specialist_worker": tool_gap})
    (route,) = r["gap_routing"]
    assert route["status"] == "unanswered: search disabled" and "answered_by" not in route


def test_review_h1_harness_judges_partial_runs_as_degraded_never_unavailable(tmp_path, monkeypatch):
    """Decision (docs/PHASE_A_PRODUCT_CORRECTIONS.md): a partial answer is the team's own,
    verified-only output, so it is judged, as a degraded completion with its stop recorded; an
    unavailable result has no answer, so it is incomplete (a failed arm) and never judged."""
    import os

    from test_evaluation_fairness import per_arm_providers, run_eval

    from seed_chain.evaluation import harness

    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    per_arm_providers(monkeypatch, team={"revision_worker": exhausted("revision_worker")})
    _, rep = run_eval(tmp_path / "p")
    t = rep["rows"][0]["arms"]["team"]
    assert t["stopped"]["kind"] == "budget" and t["team"]["team_outcome"] == "partial"
    assert harness.arm_outcome(t) == "completed_degraded" and t["completion_grade"] == "degraded"
    assert t["unsupported"]["status"] == "completed"  # judged

    per_arm_providers(monkeypatch, team={"specialist_worker": exhausted("specialist_worker")})
    _, rep = run_eval(tmp_path / "u")
    t = rep["rows"][0]["arms"]["team"]
    assert harness.arm_outcome(t) == "failed" and t["judge_text"] is None
    assert t["unsupported"]["status"] == "not_run"
