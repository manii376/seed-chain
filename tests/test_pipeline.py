import asyncio
import inspect

import pytest

from seed_chain import mock
from seed_chain.mock import MockProvider, _claim, _load
from seed_chain.pipeline import (
    ABLATIONS,
    InputError,
    Pipeline,
    build_blind_verifier_vars,
    normalise,
)
from seed_chain.provider import Runner


def trail(result):
    return {c["id"]: c for c in result["claim_trail"]}


def cited_ids(result):
    fa = result["final_answer"]
    return {i for s in fa["answer"] + fa["assumptions_section"] for i in s["claims"]}


def calls(p, name):
    return [r for r in p.requests if r.name == name]


def test_full_solve(solve):
    r, _ = solve()
    assert r["status"] == "completed" and r["fallback"] is None
    assert r["final_answer"]["answer"] and r["final_text"]
    t = trail(r)
    assert {c["status"] for c in t.values()} <= {"accepted", "assumption", "rejected"}
    statuses = {i: t[i]["status"] for i in cited_ids(r)}
    assert set(statuses.values()) <= {"accepted", "assumption"}
    main = {i for s in r["final_answer"]["answer"] for i in s["claims"]}
    assert all(t[i]["status"] == "accepted" for i in main)


def test_wrong_baseline_calc_is_revised(solve):
    r, _ = solve()
    c3 = trail(r)["C3"]
    assert c3["versions"][0]["text"].endswith("22 units.")
    assert "21 units" in c3["claim"]["text"] and c3["status"] == "accepted"
    rej = {x["id"]: x for x in r["rejected_baseline_claims"]}
    assert "22" in rej["C3"]["text"] and "21" in rej["C3"]["revised_text"]


def test_specialists_in_a_layer_run_concurrently(settings):
    class Barrier(MockProvider):
        def __init__(self):
            super().__init__()
            self.inflight = 0
            self.peak = 0
            self.both = asyncio.Event()

        async def complete(self, req):
            if req.name == "specialist_worker" and "peer_answers_json" in req.variables:
                self.inflight += 1
                self.peak = max(self.peak, self.inflight)
                if self.inflight >= 2:
                    self.both.set()
                task = req.variables["task_json"]["id"]
                if task in ("T1", "T2") and not self.both.is_set():
                    await asyncio.wait_for(self.both.wait(), timeout=2)  # deadlocks if serial
                self.inflight -= 1
            return await super().complete(req)

    p = Barrier()
    r = asyncio.run(Pipeline(Runner(p, settings.model), settings).solve("Plan."))
    assert p.peak >= 2 and r["fallback"] is None


def test_peer_ask_answered_and_asker_reruns(solve):
    r, p = solve()
    t2 = [
        _load(x.variables["peer_answers_json"])
        for x in calls(p, "specialist_worker")
        if x.variables["task_json"]["id"] == "T2"
    ]
    assert t2[0] == [] and len(t2) == 2
    assert t2[1][0]["answer"] == "The stated constraints apply." and t2[1][0]["from"] == "T1"


def test_unknown_gap_stays_open_and_decision_recorded(solve):
    r, _ = solve()
    assert [g["question"] for g in r["open_gaps"]] == ["What is the deadline?"]
    assert r["decisions"] == ["T1: Use whole units."]
    assert any(m["type"] == "decision" and m["from"] == "T1" for m in r["messages"])


def test_blind_isolation(solve):
    r, p = solve()
    texts = {normalise(v["text"]) for c in r["claim_trail"] for v in c["versions"]}
    verifier = calls(p, "blind_verifier")
    assert verifier
    for req in verifier:
        user = req.user.replace(req.variables["prompt"], "")
        haystacks = [normalise(v) for k, v in req.variables.items() if k != "prompt"]
        for t in texts:
            assert t not in normalise(user)
            assert all(t not in h for h in haystacks)
    params = set(inspect.signature(build_blind_verifier_vars).parameters)
    assert params == {"question", "prompt", "tool_results"}


def test_question_leak_makes_assumption(solve):
    def echo(v):
        c = v["claim_json"]
        return {"claim_id": c["id"], "question": c["text"], "answer_type": "yes_no"}

    r, p = solve(handlers={"question_writer": echo}, ablations={"no_specialists"})
    c1 = trail(r)["C1"]
    assert any(e.get("outcome") == "question_leak" for e in c1["events"])
    assert c1["status"] == "assumption"
    assert not [x for x in calls(p, "blind_verifier") if x.variables["claim_id"] == "C1"]


def test_revision_limit(solve):
    def disagree(v):
        return {
            "claim_id": v["claim_json"]["id"],
            "verdict": "disagree",
            "reason": "no",
        }

    def revise(v):
        c = v["claim_json"]
        return {"claims": [{**c, "text": c["text"] + " (rev)"}]}

    def no_number(v):
        return {
            "claim_id": v["claim_id"],
            "answer": "no",
            "basis": "reasoning",
            "confidence": "medium",
        }

    def neutral(v):  # the default "What is 120 * 0.15?" trips a question_leak false positive
        return {"claim_id": v["claim_json"]["id"], "question": "Is it supported?",
                "answer_type": "yes_no"}  # fmt: skip

    r, p = solve(
        handlers={"comparer": disagree, "revision_worker": revise, "blind_verifier": no_number,
                  "question_writer": neutral},
        ablations={"no_specialists"},
    )  # fmt: skip
    t = trail(r)
    non_assumption = [c for c in t.values() if c["claim"]["kind"] != "assumption"]
    assert non_assumption
    for c in non_assumption:
        assert c["status"] == "rejected" and c["revisions"] == 2
    assert all(c["revisions"] <= 2 for c in t.values())
    assert len(calls(p, "revision_worker")) == 2 * len(non_assumption)


def test_consistency_conflict_triggers_revision(solve):
    seen = []

    def checker(v):
        seen.append(1)
        return {
            "conflicts": [{"claims": ["C1", "C2"], "reason": "clash"}] if len(seen) == 1 else []
        }

    def revise(v):
        c = v["claim_json"]
        return {"claims": [{**c, "text": c["text"] + " Revised."}]}

    r, _ = solve(handlers={"consistency_checker": checker, "revision_worker": revise},
                 ablations={"no_specialists"})  # fmt: skip
    t = trail(r)
    assert t["C1"]["revisions"] == 1 and t["C2"]["revisions"] == 1
    assert any(c.get("source") == "checker" for c in r["conflicts"])


def _writer(answer, assumptions=()):
    def w(v):
        return {"answer": list(answer), "assumptions_section": list(assumptions)}

    return w


def test_writer_bad_citations_and_numbers_removed(solve):
    w = _writer(
        [
            {"sentence": "The process requires approval.", "claims": ["C1"]},
            {"sentence": "Unknown citation.", "claims": ["C99"]},
            {"sentence": "No citation.", "claims": []},
            {"sentence": "The process requires approval within 5 days.", "claims": ["C1"]},
            {"sentence": "Demand is assumed to be stable.", "claims": ["C4"]},
        ]
    )
    r, _ = solve(handlers={"closed_book_writer": w}, ablations={"no_specialists"})
    fa = r["final_answer"]
    assert fa["answer"] == [{"sentence": "The process requires approval.", "claims": ["C1"]}]
    assert fa["assumptions_section"] == [
        {"sentence": "Demand is assumed to be stable.", "claims": ["C4"]}
    ]
    reasons = {x["sentence"]: x["reason"] for x in r["removed_sentences"]}
    assert "citation" in reasons["Unknown citation."]
    assert "citation" in reasons["No citation."]
    assert "number" in reasons["The process requires approval within 5 days."]


def test_leak_checker_unsupported_removed(solve):
    r, _ = solve()
    assert "Success is guaranteed." not in r["final_text"]
    assert any(x["sentence"] == "Success is guaranteed." for x in r["removed_sentences"])


def test_leak_checker_omitted_index_removed(solve):
    def only_first(v):
        return {"results": [{"index": 0, "supported": True, "reason": "ok"}]}

    r, _ = solve(handlers={"leak_checker": only_first}, ablations={"no_specialists"})
    assert len(r["final_answer"]["answer"]) + len(r["final_answer"]["assumptions_section"]) == 1
    assert any(x["reason"] == "not checked" for x in r["removed_sentences"])


def test_planner_garbage_uses_single_task_plan(solve):
    r, _ = solve(handlers={"lead_planner": lambda v: "not json at all"})
    assert [t["id"] for t in r["plan"]["tasks"]] == ["T1"]
    assert r["status"] == "completed" and r["fallback"] is None
    assert any("planner fallback" in w for w in r["warnings"])


def test_budget_exhaustion_never_returns_the_baseline(solve):
    """Phase A: the unverified draft is never the team's answer (it was, as a 'fallback')."""
    r, _ = solve(max_calls=5)
    assert r["fallback"] is None and r["final_answer"] is None
    assert r["outcome"]["team"] == "unavailable" and r["status"] == "incomplete"
    assert r["stopped"]["kind"] == "budget" and r["stopped"]["stage"] == "extract"
    assert r["baseline_answer"] == mock.generalist_answer({})  # kept in the trace only
    assert r["baseline_answer"] not in r["final_text"] and "No verified answer" in r["final_text"]


@pytest.mark.parametrize("prompt", ["", "   ", "x" * 51])
def test_bad_prompt_raises(solve, prompt):
    with pytest.raises(InputError):
        solve(prompt=prompt, max_prompt_chars=50)


@pytest.mark.parametrize("ablation", sorted(ABLATIONS))
def test_each_ablation_completes(solve, ablation):
    r, _ = solve(ablations={ablation})
    assert r["status"] == "completed" and r["fallback"] is None


def test_unknown_ablation_raises(settings):
    with pytest.raises(ValueError):
        Pipeline(Runner(MockProvider(), settings.model), settings, ablations={"no_brain"})


def test_dependency_on_rejected_claim_is_rejected(solve):
    """MP21 (review M2): a claim whose premise was refuted is not written, not even as an
    assumption (it used to become an unlabelled assumption)."""

    def extractor(v):
        c1 = _claim("C1", "T1", "The bridge is closed.", "fact", "given")
        c2 = _claim("C2", "T1", "Traffic uses the ferry.", "fact", "given")
        c2["evidence"]["depends_on"] = ["C1"]
        return {"claims": [c1, c2]}

    def comparer(v):
        c = v["claim_json"]
        bad = "bridge" in c["text"]
        return {"claim_id": c["id"], "verdict": "disagree" if bad else "agree", "reason": "r"}

    def no_change(v):
        return {"claims": [v["claim_json"]]}  # unchanged text -> revision invalid -> rejected

    r, _ = solve(handlers={"claim_extractor": extractor, "comparer": comparer,
                           "revision_worker": no_change}, ablations={"no_specialists"})  # fmt: skip
    t = trail(r)
    assert t["C1"]["status"] == "rejected"
    assert t["C2"]["claim"]["evidence"]["depends_on"] == ["C1"]
    assert t["C2"]["status"] == "rejected"
    assert "ferry" not in r["final_text"] and "bridge" not in r["final_text"]


# ---------------------------------------------------------------- documented bugs


def test_leak_checker_failure_does_not_pass_unsupported_sentence(solve):
    r, _ = solve(handlers={"leak_checker": lambda v: "garbage"})
    assert "Success is guaranteed." not in r["final_text"]


def test_budget_short_of_a_full_run_still_writes_and_leak_checks(solve):
    """Phase A: the writer and leak checker keep their reserve, so a budget one attempt short of
    a full run ends in a partial answer from approved claims (it used to fall back)."""
    full, p = solve()
    n = len(p.requests) - 1  # every call except the final leak_checker call
    assert p.requests[-1].name == "leak_checker"
    r, _ = solve(max_calls=n)
    # the last round verifies only what it can still decide; the rest stays undecided
    assert r["fallback"] is None and r["outcome"]["team"] == "partial"
    assert r["stopped"]["kind"] == "budget"
    assert r["stages"]["leak_check"]["status"] == "completed"
    approved = {c["id"] for c in r["claim_trail"] if c["status"] in ("accepted", "assumption")}
    for s in r["final_answer"]["answer"] + r["final_answer"]["assumptions_section"]:
        assert set(s["claims"]) <= approved


def test_empty_final_answer_does_not_ship_rejected_baseline(solve):
    """Decision (docs/decisions.md): after verification, never fall back to the baseline, because it
    contains content the team just rejected. The baseline stays available, clearly labelled."""

    def none_supported(v):
        return {"results": [{"index": i["index"], "supported": False, "reason": "no"}
                            for i in _load(v["items_json"])]}  # fmt: skip

    r, _ = solve(handlers={"leak_checker": none_supported})
    # MP21 (review M4): when no written sentence survives, the approved claims are written
    # verbatim; the baseline (with its rejected content) is still never shipped
    assert r["fallback"] is None
    t = trail(r)
    for s in r["final_answer"]["answer"]:
        (cid,) = s["claims"]
        assert t[cid]["status"] == "accepted" and s["sentence"] == t[cid]["claim"]["text"]
    assert r["final_answer"]["answer"] and "22 units" not in r["final_text"]
    assert r["baseline_answer"] not in r["final_text"]
    assert r["baseline_answer"]


def test_numeric_check_ignores_operands():
    from seed_chain.contracts import Claim
    from seed_chain.pipeline import numeric_check

    c = Claim.model_validate(_claim("C1", "T1", "Multiplying 120 by 1 gives 150.", "number",
                                    "calculation", "120*1"))  # fmt: skip
    assert numeric_check(c)[0] == "fail"


def test_rerun_does_not_duplicate_decisions(solve):
    def always(v):
        return {"from": v["responder"], "to": v["asker"], "type": "answer", "body": "Friday."}

    r, _ = solve(handlers={"gap_answerer": always})
    assert r["decisions"] == ["T1: Use whole units."]
