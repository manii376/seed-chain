import pytest
from pydantic import ValidationError

from seed_chain import contracts as c

TASK = {"id": "T1", "goal": "g", "inputs": [], "output": "o", "depends_on": [], "tools": ["none"]}
PLAN = {
    "understanding": "u",
    "constraints": [],
    "tasks": [TASK],
    "parallelisable": True,
    "notes": "",
}
EVID = {"type": "given", "detail": "d", "expression": None, "depends_on": []}
CLAIM = {"id": "C1", "task_id": "T1", "text": "x", "kind": "fact", "evidence": EVID}

VALID = [
    (c.Task, TASK),
    (c.Plan, PLAN),
    (c.Evidence, EVID),
    (c.Claim, CLAIM),
    (c.Gap, {"id": "G1", "asked_by": "T1", "question": "q", "why_needed": "w", "route": "peer"}),
    (c.Message, {"from": "T1", "to": "all", "type": "ask", "body": "b"}),
    (c.VerificationQuestion, {"claim_id": "C1", "question": "q", "answer_type": "number"}),
    (
        c.BlindVerification,
        {"claim_id": "C1", "answer": "a", "basis": "given", "confidence": "high"},
    ),
    (c.Comparison, {"claim_id": "C1", "verdict": "agree", "reason": "r"}),
    (c.ConsistencyReport, {"conflicts": [{"claims": ["C1"], "reason": "r"}]}),
    (c.FinalAnswer, {"answer": [{"sentence": "s", "claims": ["C1"]}], "assumptions_section": []}),
    (c.LeakReport, {"results": [{"index": 0, "supported": True, "reason": "r"}]}),
]


@pytest.mark.parametrize(("model", "data"), VALID, ids=lambda x: getattr(x, "__name__", ""))
def test_valid_examples_parse(model, data):
    model.model_validate(data)


@pytest.mark.parametrize(("model", "data"), VALID, ids=lambda x: getattr(x, "__name__", ""))
def test_extra_fields_rejected(model, data):
    with pytest.raises(ValidationError):
        model.model_validate({**data, "surprise": 1})


@pytest.mark.parametrize(
    ("model", "data", "field", "bad"),
    [
        (c.Task, TASK, "tools", ["web"]),
        (c.Claim, CLAIM, "kind", "opinion"),
        (c.Evidence, EVID, "type", "vibes"),
        (c.Gap, VALID[4][1], "route", "email"),
        (c.Message, VALID[5][1], "type", "shout"),
        (c.VerificationQuestion, VALID[6][1], "answer_type", "essay"),
        (c.BlindVerification, VALID[7][1], "basis", "guess"),
        (c.BlindVerification, VALID[7][1], "confidence", "total"),
        (c.Comparison, VALID[8][1], "verdict", "maybe"),
    ],
)
def test_bad_enums_rejected(model, data, field, bad):
    with pytest.raises(ValidationError):
        model.model_validate({**data, field: bad})


def test_expression_only_for_calculation():
    calc = c.Evidence.model_validate({**EVID, "type": "calculation", "expression": "1+1"})
    assert calc.expression == "1+1"
    with pytest.raises(ValidationError):
        c.Evidence.model_validate({**EVID, "type": "given", "expression": "1+1"})


def test_expression_and_depends_on_omitted_or_null():
    omitted = c.Evidence.model_validate({"type": "given", "detail": "d"})
    nulls = c.Evidence.model_validate({"type": "given", "detail": "d", "depends_on": None})
    empty = c.Evidence.model_validate({"type": "calculation", "detail": "d", "expression": ""})
    assert omitted.expression is None and omitted.depends_on == []
    assert nulls.depends_on == []
    assert empty.expression is None


@pytest.mark.parametrize(
    "tasks",
    [
        [{**TASK, "depends_on": ["T9"]}],
        [{**TASK, "depends_on": ["T1"]}],
        [TASK, TASK],
    ],
    ids=["unknown-dep", "self-dep", "duplicate-id"],
)
def test_plan_rejects_bad_tasks(tasks):
    with pytest.raises(ValidationError):
        c.Plan.model_validate({**PLAN, "tasks": tasks})


def test_message_from_alias_roundtrip():
    m = c.Message.model_validate({"from": "lead", "to": "T2", "type": "answer", "body": "b"})
    assert m.from_ == "lead"
    dumped = m.model_dump(by_alias=True)
    assert dumped["from"] == "lead" and "from_" not in dumped
    assert c.Message.model_validate(dumped) == m
