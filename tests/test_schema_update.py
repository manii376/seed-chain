"""Regression tests for the prompt-schema-update: knowledge evidence, expression whitelist, claim
repair, {"claims": [...]} wrappers, single JSON encoding, blind isolation, unknown answers, leaks."""

import inspect
import json

import pytest
from pydantic import ValidationError

from seed_chain import arithmetic
from seed_chain.contracts import BlindVerification, Claim, VerificationQuestion
from seed_chain.mock import _claim, generalist_answer
from seed_chain.pipeline import (
    BLIND_KEYS,
    BlindInputLeak,
    assert_blind,
    build_blind_verifier_vars,
    normalise,
    numeric_check,
    question_leaks,
    repair_claim,
)
from seed_chain.prompts import load_prompt


def claim(text, kind="fact", etype="knowledge", expr=None, cid="C1", task="T1"):
    return _claim(cid, task, text, kind, etype, expr)


def C(*a, **kw):
    return Claim.model_validate(claim(*a, **kw))


def trail(r):
    return {c["id"]: c for c in r["claim_trail"]}


def calls(p, name):
    return [x for x in p.requests if x.name == name]


def only(*claims):
    """claim_extractor handler returning the given claims."""
    return lambda v: {"claims": list(claims)}


def run_one(solve, c, **handlers):
    r, p = solve(handlers={"claim_extractor": only(c), **handlers}, ablations={"no_specialists"})
    return r, p, trail(r)["C1"]


# ---------------------------------------------------------------- knowledge and assumptions


@pytest.mark.parametrize("kind", ["fact", "number"])
def test_knowledge_claims_are_valid(kind):
    assert C("Paris is the capital of France.", kind).evidence.type == "knowledge"


def test_explicit_assumption_is_valid():
    assert C("Demand is stable.", "assumption", "assumption").kind == "assumption"


def test_assumption_kind_with_knowledge_evidence_rejected_then_repaired():
    """Repair never silently turns knowledge into an assumption: it fixes the kind and keeps the
    evidence; any downgrade is made (and logged) by the decision table."""
    raw = claim("Demand is stable.", "assumption", "knowledge")
    with pytest.raises(ValidationError, match="assumption"):
        Claim.model_validate(raw)
    fixed, notes = repair_claim(raw)
    assert fixed["evidence"]["type"] == "knowledge" and fixed["kind"] == "fact"
    assert Claim.model_validate(fixed)
    assert any("evidence kept" in n for n in notes)
    numeric, _ = repair_claim(claim("Demand grows 3% a year.", "assumption", "knowledge"))
    assert numeric["kind"] == "number" and numeric["evidence"]["type"] == "knowledge"
    assert raw["evidence"]["type"] == "knowledge"  # repair does not mutate its input


def test_unsupported_numerical_knowledge_goes_to_blind_verification(solve):
    c = claim("France's GDP in 2023 was 2.8 trillion dollars.", "number", "knowledge")
    assert Claim.model_validate(c).evidence.expression is None
    assert numeric_check(Claim.model_validate(c))[0] == "unchecked"
    r, p, c1 = run_one(solve, c)
    assert [x.variables["claim_id"] for x in calls(p, "blind_verifier")] == ["C1"]
    verify = next(e for e in c1["events"] if e["stage"] == "verify")
    assert verify["numeric"] == "unchecked" and "blind_answer" in verify


# ---------------------------------------------------------------- expressions


@pytest.mark.parametrize(("expr", "value"), [("120 * 0.15", 18), ("(2 + 3) * 4", 20),
                                             ("2 ** 10", 1024), ("-1.5 / 3", -0.5)])  # fmt: skip
def test_valid_calculation_expressions(expr, value):
    c = C(f"The result is {value:g}.", "number", "calculation", expr)
    assert c.evidence.expression == expr and arithmetic.evaluate(expr) == pytest.approx(value)


BAD_EXPRESSIONS = ["120 * x", "5 km * 2", "$5 * 2", "1,200 * 2", "120 * 15%", "2^3",
                   "sqrt(4)", "abs(-1)", "1e5"]  # fmt: skip


@pytest.mark.parametrize("expr", BAD_EXPRESSIONS)
def test_invalid_expression_rejected_by_contract_and_arithmetic(expr):
    with pytest.raises(ValidationError, match="expression"):
        C("The result is 1.", "number", "calculation", expr)
    with pytest.raises(arithmetic.ArithmeticError_):
        arithmetic.evaluate(expr)


def test_floor_division_rejected_by_arithmetic():
    with pytest.raises(arithmetic.ArithmeticError_, match="floor"):
        arithmetic.evaluate("7 // 2")


def test_floor_division_rejected_by_contract():
    with pytest.raises(ValidationError):
        C("The result is 3.", "number", "calculation", "7 // 2")


def test_percentage_as_decimal_passes_numeric_check():
    c = C("15% of 120 is 18.", "number", "calculation", "120 * 0.15")
    assert numeric_check(c)[0] == "pass"


def test_percent_sign_in_expression_repaired_with_warning(solve):
    raw = claim("15% of 120 is 18.", "number", "calculation", "120 * 15%")
    with pytest.raises(ValidationError):
        Claim.model_validate(raw)
    fixed, notes = repair_claim(raw)
    assert fixed["evidence"]["expression"] is None and "invalid expression" in notes[0]
    r, _, c1 = run_one(solve, raw)
    assert c1["claim"]["evidence"]["expression"] is None
    assert any("repaired" in w and "invalid expression" in w for w in r["warnings"])


def test_calculation_with_kind_fact_rejected_then_repaired():
    raw = claim("3 times 7 is 21.", "fact", "calculation", "3 * 7")
    with pytest.raises(ValidationError, match="number"):
        Claim.model_validate(raw)
    fixed, notes = repair_claim(raw)
    assert fixed["kind"] == "number" and Claim.model_validate(fixed)
    assert notes == ["calculation claim: kind set to number"]


def test_expression_on_non_calculation_evidence_repaired():
    raw = claim("Paris is the capital.", "fact", "knowledge", "1 + 1")
    fixed, notes = repair_claim(raw)
    assert fixed["evidence"]["expression"] is None and Claim.model_validate(fixed) and notes


@pytest.mark.parametrize("item", [None, "x", [], {"evidence": "x"}])
def test_repair_claim_leaves_non_claims_alone(item):
    assert repair_claim(item) == (item, [])


# ---------------------------------------------------------------- {"claims": [...]} wrappers

ARRAY = json.dumps([claim("The process requires approval.", "fact", "given")])


def test_extractor_bare_array_retries_then_warns(solve):
    r, p = solve(handlers={"claim_extractor": lambda v: ARRAY}, ablations={"no_specialists"})
    assert r["status"] == "completed"
    assert len(calls(p, "claim_extractor")) == 3  # first try + 2 bounded repair retries
    assert "invalid" in calls(p, "claim_extractor")[1].user.split("</data>")[-1]
    assert any("claim extraction failed" in w for w in r["warnings"])
    assert r["claim_trail"] == []


def test_specialist_bare_array_retries_then_warns(solve):
    r, p = solve(handlers={"specialist_worker": lambda v: ARRAY})
    assert r["status"] == "completed"
    assert any(w.startswith("specialist T1 failed") for w in r["warnings"])
    assert (
        len([x for x in calls(p, "specialist_worker") if x.variables["task_json"]["id"] == "T1"])
        == 3
    )


def test_specialist_receives_new_variables(solve):
    _, p = solve()
    v = calls(p, "specialist_worker")[0].variables
    assert "id_prefix" not in v and isinstance(v["claim_ids"], list) and v["gap_ids"]
    assert all(set(t) == {"id", "goal"} for t in v["peer_tasks"])
    t3 = next(x for x in calls(p, "specialist_worker") if x.variables["task_json"]["id"] == "T3")
    deps = t3.variables["dependency_claims_json"]
    assert deps and all(set(d) == {"id", "text"} for d in deps)


def _disagree(v):
    return {"claim_id": v["claim_json"]["id"], "verdict": "disagree", "reason": "no"}


FACT = claim("The bridge is closed.", "fact", "knowledge")


@pytest.mark.parametrize(
    "reply",
    [
        ARRAY,
        {"claims": [claim("A."), claim("B.")]},  # two claims: exactly one is allowed
        "not json",
        '{"claims": [{"id": "C1", "text": "trunc',
        {"claims": "The bridge is open."},
    ],
)
def test_bad_revision_output_rejects_claim_without_crash(solve, reply):
    r, p, c1 = run_one(solve, FACT, comparer=_disagree, revision_worker=lambda v: reply)
    assert r["status"] == "completed" and c1["status"] == "rejected"
    assert c1["revisions"] == 0 and len(calls(p, "revision_worker")) == 3


def test_revision_cannot_change_id_or_task(solve):
    def hijack(v):
        c = v["claim_json"]
        return {"claims": [{**c, "id": "C99", "task_id": "T9", "text": "The bridge is open."}]}

    r, _, c1 = run_one(solve, FACT, comparer=_disagree, revision_worker=hijack)
    assert c1["revisions"] >= 1 and "C99" not in trail(r)
    assert all(v["id"] == "C1" and v["task_id"] == "T1" for v in c1["versions"])


def test_revision_is_repaired_before_validation(solve):
    def to_assumption(v):
        c = v["claim_json"]
        return {"claims": [{**c, "kind": "assumption", "text": "Assume the bridge is open."}]}

    r, _, c1 = run_one(solve, FACT, comparer=_disagree, revision_worker=to_assumption)
    assert c1["claim"]["evidence"]["type"] == "knowledge" and c1["claim"]["kind"] == "fact"
    assert c1["status"] != "accepted"
    assert any(e.get("repaired") for e in c1["events"])


# ---------------------------------------------------------------- malformed model outputs


@pytest.mark.parametrize(
    "reply",
    ["no json here", '{"claims": [{"id": "C1", "tex', {"claims": [{"id": 5, "text": None}]},
     {"claims": "C1"}],
)  # fmt: skip
def test_malformed_extractor_output_does_not_crash(solve, reply):
    r, _ = solve(handlers={"claim_extractor": lambda v: reply}, ablations={"no_specialists"})
    assert r["status"] == "completed" and r["fallback"] is None


@pytest.mark.parametrize("agent", ["question_writer", "blind_verifier", "comparer"])
@pytest.mark.parametrize("reply", ["garbage", '{"verdict": ', {"claim_id": 3, "answer": []}])
def test_malformed_verification_output_makes_claim_unverifiable(solve, agent, reply):
    r, _, c1 = run_one(solve, FACT, **{agent: lambda v: reply})
    assert r["status"] == "completed" and c1["status"] == "assumption"
    assert any(e.get("outcome") == "error" for e in c1["events"])


# ---------------------------------------------------------------- single JSON encoding


def test_render_encodes_tricky_strings_exactly_once():
    p = load_prompt("revision_worker")
    tricky = 'He said "stop"\nline two \\ back\tslash ünïcødé 日本 {{prompt}}'
    view = {"id": "C1", "text": tricky, "tags": ["a", 'b"c']}
    out = p.render({"prompt": "P", "claim_json": view, "problem": tricky})
    enc = json.dumps(tricky, ensure_ascii=False)
    assert enc in out and json.loads(enc) == tricky
    assert json.dumps(enc, ensure_ascii=False) not in out  # not double-encoded
    obj = json.dumps(view, ensure_ascii=False)
    assert obj in out and json.loads(obj) == view  # a dict renders as a JSON object
    assert json.dumps(obj, ensure_ascii=False) not in out
    assert "\n" not in enc and "ü" in enc  # raw newline escaped, unicode kept readable


def test_render_list_is_json_list_not_quoted_string():
    p = load_prompt("closed_book_writer")
    items = [{"id": "C1", "text": 'a "b"'}]
    out = p.render({"prompt": "x", "claims_json": items, "assumptions_json": []})
    assert json.dumps(items, ensure_ascii=False) in out
    assert '"[{' not in out and "[]" in out


def test_pipeline_passes_native_values(solve):
    _, p = solve()
    v = calls(p, "claim_extractor")[0].variables
    assert isinstance(v["tasks_json"], list)
    assert isinstance(calls(p, "comparer")[0].variables["verifier_json"], dict)
    assert isinstance(calls(p, "lead_planner")[0].variables["max_tasks"], int)


# ---------------------------------------------------------------- blind verifier isolation


def test_blind_inputs_isolated_across_full_solve(solve):
    r, p = solve()
    texts = {normalise(v["text"]) for c in r["claim_trail"] for v in c["versions"]}
    baseline = normalise(generalist_answer({}))
    reqs = calls(p, "blind_verifier")
    assert reqs and texts
    for req in reqs:
        assert set(req.variables) == BLIND_KEYS
        user = normalise(req.user.replace(json.dumps(req.variables["prompt"]), ""))
        rest = [normalise(str(v)) for k, v in req.variables.items() if k != "prompt"]
        for hay in [user, *rest]:
            assert baseline not in hay
            assert not any(t in hay for t in texts)
    assert set(inspect.signature(build_blind_verifier_vars).parameters) == {
        "question", "prompt", "tool_results"}  # fmt: skip


def _vars(question="What is the value?", tool_results="(no tool results)", prompt="Plan."):
    q = VerificationQuestion(claim_id="C1", question=question, answer_type="short_text")
    return build_blind_verifier_vars(q, prompt, tool_results)


BASE = "The process requires approval and the total cost is high overall."
PARIS = C("Paris is the capital of France.")


def test_assert_blind_accepts_clean_inputs():
    assert_blind(_vars(), PARIS, "Plan.", BASE)


@pytest.mark.parametrize(
    "variables",
    [
        {**_vars(), "claim": "x"},
        {k: v for k, v in _vars().items() if k != "tool_results"},
        _vars(question="Paris is the capital of France. True?"),
        _vars(tool_results=f"Draft: {BASE}"),
    ],
)
def test_assert_blind_raises(variables):
    with pytest.raises(BlindInputLeak):
        assert_blind(variables, PARIS, "Plan.", BASE)


def test_assert_blind_allows_claim_given_in_prompt():
    prompt = "Paris is the capital of France. Plan a trip."
    v = _vars(question="Paris is the capital of France. What next?", prompt=prompt)
    assert_blind(v, PARIS, prompt, BASE)


def test_blind_guard_records_outcome_instead_of_crashing(solve, monkeypatch):
    import seed_chain.pipeline as pl

    monkeypatch.setattr(pl, "build_blind_verifier_vars", lambda q, p, t: {"claim": "leak"})
    r, p, c1 = run_one(solve, FACT)
    assert r["status"] == "completed" and not calls(p, "blind_verifier")
    assert any(e.get("outcome") == "blind_guard" for e in c1["events"])
    assert c1["status"] == "assumption"


# ---------------------------------------------------------------- unknown answers


def bv(answer, basis, confidence):
    return {"claim_id": "C1", "answer": answer, "basis": basis, "confidence": confidence}


@pytest.mark.parametrize(
    "data",
    [bv("unknown", "knowledge", "low"), bv("Paris", "unknown", "high"),
     bv("unknown", "unknown", "medium"), bv("Paris", "unknown", "low")],
)  # fmt: skip
def test_inconsistent_unknown_rejected(data):
    with pytest.raises(ValidationError, match="unknown"):
        BlindVerification.model_validate(data)


@pytest.mark.parametrize(
    "data", [bv("unknown", "unknown", "low"), bv(" Unknown ", "unknown", "low"),
             bv("Paris", "knowledge", "medium")]
)  # fmt: skip
def test_consistent_answers_valid(data):
    assert BlindVerification.model_validate(data)


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (bv("yes", "reasoning", "low"), "assumption"),
        (bv("unknown", "unknown", "low"), "assumption"),
        (bv("yes", "knowledge", "medium"), "assumption"),
        (bv("yes", "knowledge", "high"), "accepted"),
    ],
)
def test_insufficient_blind_answer_cannot_accept(solve, answer, status):
    r, _, c1 = run_one(solve, FACT, blind_verifier=lambda v: {**answer, "claim_id": v["claim_id"]})
    verify = next(e for e in c1["events"] if e["stage"] == "verify")
    assert c1["status"] == status
    if status == "assumption":
        assert verify["comparison"]["verdict"] == "unverifiable"


def test_low_confidence_number_not_overridden_to_agree(solve):
    c = claim("Three batches of 7 give 21.", "number", "knowledge")

    def qw(v):
        return {"claim_id": "C1", "question": "How many units in three batches of 7?",
                "answer_type": "number"}  # fmt: skip

    r, _, c1 = run_one(
        solve, c, question_writer=qw,
        blind_verifier=lambda v: bv("21", "reasoning", "low"),
    )  # fmt: skip
    assert c1["status"] == "assumption"


# ---------------------------------------------------------------- question-answer leakage


def leaks(c, question, answer_type, prompt=""):
    q = VerificationQuestion(claim_id="C1", question=question, answer_type=answer_type)
    return question_leaks(q, c, prompt)


PCT = C("15% of 120 is 18.", "number", "calculation", "120 * 0.15")
WALL = C("The Berlin Wall fell on 9 November 1989.")
GDP = C("France's GDP in 2023 was 2.8 trillion dollars.", "number")
HAMLET = C("Shakespeare wrote Hamlet.")


@pytest.mark.parametrize(
    ("c", "question", "answer_type", "leak"),
    [
        (PCT, "What is 15% of 120? Is it 18?", "number", True),
        (WALL, "Did the Berlin Wall fall in 1989?", "yes_no", True),
        (WALL, "When did the Berlin Wall fall?", "short_text", False),
        (C("The discount rate is 15%.", "number"), "Is the discount rate 0.15?", "yes_no", True),
        (C("The rate is 0.15.", "number"), "Is the rate 15%?", "yes_no", True),
        (C("The bridge is 2.5 km long.", "number"), "Is it 2.5 km long?", "yes_no", True),
        (C("The bridge is 2.5 km long.", "number"), "How long is the bridge in km?", "number",
         False),
        (PARIS, "Is Paris the capital of France?", "yes_no", True),
        (PARIS, "What is the capital of France?", "short_text", False),
        (HAMLET, "Who wrote Hamlet?", "short_text", False),
        (GDP, "What was France's GDP in 2023?", "number", False),
        (PARIS, "Paris is the capital of France.", "short_text", True),
    ],
)  # fmt: skip
def test_question_leaks(c, question, answer_type, leak):
    assert leaks(c, question, answer_type) is leak


def test_restating_question_is_not_a_leak_when_prompt_states_it():
    prompt = "Is Paris the capital of France?"
    assert not leaks(PARIS, "Is Paris the capital of France?", "yes_no", prompt)


def test_yes_no_restatement_with_other_verb_form_leaks():
    assert leaks(HAMLET, "Did Shakespeare write Hamlet?", "yes_no")


@pytest.mark.parametrize("question", ["What is 120 * 0.15?", "What is 15% of 120?"])
def test_percent_input_question_is_not_a_leak(question):
    assert not leaks(PCT, question, "number")


# ---------------------------------------------------------------- schema-update security review


def _verifier(answer, basis, confidence):
    return lambda v: {"claim_id": v["claim_id"], "answer": answer, "basis": basis,
                      "confidence": confidence}  # fmt: skip


def _comparer(verdict):
    return lambda v: {"claim_id": v["claim_json"]["id"], "verdict": verdict, "reason": "r"}


def _neutral_q(answer_type="short_text"):
    return lambda v: {"claim_id": v["claim_json"]["id"], "question": "What is the budget?",
                      "answer_type": answer_type}  # fmt: skip


def test_h1_low_confidence_disagreement_is_not_accepted_via_given_rule(solve):
    c = claim("The budget is 900 USD.", kind="number", etype="given")
    r, _, rec = run_one(solve, c, question_writer=_neutral_q(), comparer=_comparer("disagree"),
                        blind_verifier=_verifier("500 USD", "given", "low"))  # fmt: skip
    assert rec["status"] != "accepted"


def test_h1_low_confidence_agreement_cannot_use_given_rule(solve):
    c = claim("The budget is 900 USD.", kind="number", etype="given")
    _, _, rec = run_one(solve, c, question_writer=_neutral_q(), comparer=_comparer("agree"),
                        blind_verifier=_verifier("900 USD", "given", "low"))  # fmt: skip
    assert rec["status"] == "assumption"


def test_h2_numeric_override_skipped_when_answer_has_units(solve):
    c = claim("The pipe is 250 mm long.", kind="number", etype="knowledge")
    _, _, rec = run_one(solve, c, question_writer=_neutral_q("number"),
                        comparer=_comparer("disagree"),
                        blind_verifier=_verifier("250 cm", "calculation", "high"))  # fmt: skip
    assert rec["status"] != "accepted"  # comparer's unit-aware disagreement stands


def test_h2_python_never_upgrades_disagree_to_agree(solve):
    """A bare number has no unit, so it cannot overrule the comparer's unit-aware disagreement."""
    c = claim("The pipe is 250 mm long.", kind="number", etype="knowledge")
    _, _, rec = run_one(solve, c, question_writer=_neutral_q("number"),
                        comparer=_comparer("disagree"),
                        blind_verifier=_verifier("250", "calculation", "high"))  # fmt: skip
    assert rec["status"] != "accepted"


def test_h2_python_vetoes_agree_on_mismatched_bare_number(solve):
    c = claim("The pipe is 250 mm long.", kind="number", etype="knowledge")
    _, _, rec = run_one(solve, c, question_writer=_neutral_q("number"),
                        comparer=_comparer("agree"),
                        blind_verifier=_verifier("300", "calculation", "high"))  # fmt: skip
    assert rec["status"] != "accepted"
    verify = [e for e in rec["events"] if e["stage"] == "verify" and "comparison" in e]
    assert verify[0]["comparison"]["verdict"] == "disagree"


@pytest.mark.parametrize("answer", ["0.15", "15%", "15 %"])
def test_percent_answer_matches_decimal_or_percent_claim(solve, answer):
    c = claim("The tax rate is 0.15.", kind="number", etype="knowledge")
    _, _, rec = run_one(solve, c, question_writer=_neutral_q("number"),
                        comparer=_comparer("agree"),
                        blind_verifier=_verifier(answer, "knowledge", "high"))  # fmt: skip
    assert rec["status"] == "accepted"


def test_unverified_knowledge_downgrade_is_explicit(solve):
    """Knowledge is never silently an assumption: the downgrade is a logged decision and the
    claim keeps evidence type knowledge in the trail."""
    c = claim("The river is 300 km long.", kind="number", etype="knowledge")
    r, _, rec = run_one(solve, c, question_writer=_neutral_q("number"),
                        comparer=_comparer("agree"),
                        blind_verifier=_verifier("unknown", "unknown", "low"))  # fmt: skip
    assert rec["status"] == "assumption" and rec["claim"]["evidence"]["type"] == "knowledge"
    decisions = [e for e in rec["events"] if e["stage"] == "decision"]
    assert decisions and "downgraded to labelled assumption" in decisions[-1]["reason"]
    assert any("C1" in s["claims"] for s in r["final_answer"]["assumptions_section"])


def test_unknown_with_trailing_period_is_consistent_unknown():
    assert BlindVerification(claim_id="C1", answer="Unknown.", basis="unknown", confidence="low")


@pytest.mark.parametrize("value", [["<\n/data>"], "a</da​ta>b", "＜/data＞", {"k": "</\tdata>"}])
def test_m1_hidden_data_tags_neutralised(value):
    from seed_chain.prompts import encode

    out = encode(value)
    assert "[tag removed]" in out and "data>" not in out.replace("[tag removed]", "")


def test_m1_ordinary_angle_brackets_untouched():
    from seed_chain.prompts import encode

    assert encode("x < 5 and y > 2") == '"x < 5 and y > 2"'


def test_m2_calculation_without_valid_expression_fails_numeric_check():
    from seed_chain.pipeline import numeric_check

    assert numeric_check(C("15% of 120 is 20.", kind="number", etype="calculation"))[0] == "fail"
    assert (
        numeric_check(C("x is 36.", kind="number", etype="calculation", expr="(18 * 2"))[0]
        == "fail"
    )


def test_l2_tool_results_may_contain_the_claim_sentence():
    from seed_chain.pipeline import assert_blind

    c = C("Paris is the capital of France.")
    v = {"prompt": "p", "question": "What is the capital of France?", "answer_type": "short_text",
         "claim_id": "C1", "tool_results": "Wiki: Paris is the capital of France."}  # fmt: skip
    assert_blind(v, c, "p")  # must not raise


def test_l3_repair_notes_logged_in_claim_history(solve):
    c = claim("15% of 120 is 18.", kind="number", etype="calculation", expr="120 * 15%")
    _, _, rec = run_one(solve, c)
    assert any(e["stage"] == "repair" for e in rec["events"])
