"""Deterministic offline provider for development and tests. Its outputs are canned and carry no
information about real model quality; never report mock runs as benchmark results."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from seed_chain import arithmetic
from seed_chain.provider import Completion, LLMRequest

Handler = Callable[[dict[str, str]], object]


def _unwrap(v: object) -> str:
    return re.sub(r"^<data>\n|\n</data>$", "", str(v))


def _load(v: object) -> object:
    """Template variables are native values; tolerate JSON strings too (older test handlers)."""
    return json.loads(_unwrap(v)) if isinstance(v, str) else v


def _claim(cid: str, task: str, text: str, kind: str, etype: str, expr: str | None = None) -> dict:
    return {
        "id": cid,
        "task_id": task,
        "text": text,
        "kind": kind,
        "evidence": {"type": etype, "detail": "mock", "expression": expr, "depends_on": []},
    }


def lead_planner(v: dict[str, str]) -> object:
    def task(tid: str, goal: str, tools: list[str], deps: list[str]) -> dict:
        return {"id": tid, "goal": goal, "inputs": ["user prompt"], "output": "claims",
                "depends_on": deps, "tools": tools}  # fmt: skip

    return {
        "understanding": "Mock understanding of the request.",
        "constraints": ["Use only stated information."],
        "tasks": [
            task("T1", "Establish facts and constraints", ["none"], []),
            task("T2", "Compute the required quantities", ["calculator"], []),
            task("T3", "Form a recommendation", ["none"], ["T1", "T2"]),
        ],
        "parallelisable": True,
        "notes": "T1 and T2 run in parallel; T3 depends on both.",
    }


def generalist_answer(v: dict[str, str]) -> object:
    return (
        "The process requires approval. 15% of 120 is 18. "
        "Three batches of 7 units give 22 units. Demand is assumed to be stable."
    )


def claim_extractor(v: dict[str, str]) -> object:
    return {
        "claims": [
            _claim("C1", "T1", "The process requires approval.", "fact", "given"),
            _claim("C2", "T2", "15% of 120 is 18.", "number", "calculation", "120 * 0.15"),
            _claim(
                "C3",
                "T2",
                "Three batches of 7 units give 22 units.",
                "number",
                "calculation",
                "3 * 7",
            ),
            _claim("C4", "T3", "Demand is assumed to be stable.", "assumption", "assumption"),
        ]
    }


def specialist_worker(v: dict[str, str]) -> object:
    task = _load(v["task_json"])
    ids = v["claim_ids"]
    tid = task["id"]
    if tid == "T1":
        return {
            "claims": [
                _claim(
                    ids[0], tid, "The request must follow the stated constraints.", "fact", "given"
                )
            ],
            "gaps": [
                {
                    "id": "G1",
                    "asked_by": tid,
                    "question": "What is the deadline?",
                    "why_needed": "Scheduling depends on it.",
                    "route": "lead",
                }
            ],  # fmt: skip
            "messages": [
                {"from": tid, "to": "all", "type": "decision", "body": "Use whole units."}
            ],
        }
    if tid == "T2":
        return {
            "claims": [
                _claim(ids[0], tid, "Doubling 18 gives 36.", "number", "calculation", "18 * 2")
            ],
            "gaps": [],
            "messages": [
                {"from": tid, "to": "T1", "type": "ask", "body": "Which constraints apply?"}
            ],
        }
    return {
        "claims": [
            _claim(
                ids[0],
                tid,
                "Proceeding in three batches is recommended.",
                "recommendation",
                "derivation",
            )
        ],
        "gaps": [],
        "messages": [],
    }


def gap_answerer(v: dict[str, str]) -> object:
    q = _unwrap(v["question"]).lower()
    body = "UNKNOWN" if "deadline" in q else "The stated constraints apply."
    return {"from": v["responder"], "to": v["asker"], "type": "answer", "body": body}


def question_writer(v: dict[str, str]) -> object:
    c = _load(v["claim_json"])
    expr = c["evidence"].get("expression")
    if expr:
        return {"claim_id": c["id"], "question": f"What is {expr}?", "answer_type": "number"}
    return {"claim_id": c["id"], "question": "Is the stated condition supported by the request?",
            "answer_type": "yes_no"}  # fmt: skip


def blind_verifier(v: dict[str, str]) -> object:
    q = _unwrap(v["question"])
    m = re.match(r"What is (.+)\?$", q)
    if m:
        try:
            return {"claim_id": v["claim_id"], "answer": f"{arithmetic.evaluate(m.group(1)):g}",
                    "basis": "calculation", "confidence": "high"}  # fmt: skip
        except arithmetic.ArithmeticError_:
            pass
    return {
        "claim_id": v["claim_id"],
        "answer": "yes",
        "basis": "reasoning",
        "confidence": "medium",
    }


def comparer(v: dict[str, str]) -> object:
    c = _load(v["claim_json"])
    ans = _load(v["verifier_json"])
    nums = arithmetic.numbers_in(ans["answer"])
    if nums:
        ok = arithmetic.matches_claim(nums[0], c["text"])
        return {"claim_id": c["id"], "verdict": "agree" if ok else "disagree",
                "reason": "Independent value matches." if ok else "Independent value differs."}  # fmt: skip
    return {"claim_id": c["id"], "verdict": "agree", "reason": "Independent answer is consistent."}


def consistency_checker(v: dict[str, str]) -> object:
    return {"conflicts": []}


def revision_worker(v: dict[str, str]) -> object:
    c = _load(v["claim_json"])
    expr = c["evidence"].get("expression")
    if expr:
        value = f"{arithmetic.evaluate(expr):g}"
        nums = re.findall(r"\d+(?:\.\d+)?", c["text"])
        c["text"] = c["text"][::-1].replace(nums[-1][::-1], value[::-1], 1)[::-1]
        return {"claims": [c]}
    c["kind"] = "assumption"
    c["evidence"] = {
        "type": "assumption",
        "detail": "could not be supported",
        "expression": None,
        "depends_on": [],
    }
    c["text"] = "Assumption: " + c["text"]
    return {"claims": [c]}


def closed_book_writer(v: dict[str, str]) -> object:
    claims = _load(v["claims_json"])
    assumptions = _load(v["assumptions_json"])
    answer = [{"sentence": c["text"], "claims": [c["id"]]} for c in claims]
    if claims:  # deliberately unsupported sentence so the leak checker path is exercised
        answer.append({"sentence": "Success is guaranteed.", "claims": [claims[0]["id"]]})
    return {
        "answer": answer,
        "assumptions_section": [{"sentence": c["text"], "claims": [c["id"]]} for c in assumptions],
    }


def leak_checker(v: dict[str, str]) -> object:
    items = _load(v["items_json"])
    out = []
    for it in items:
        support = " ".join(it["claims"]).lower()
        ok = it["sentence"].lower().rstrip(".") in support
        out.append(
            {"index": it["index"], "supported": ok, "reason": "entailed" if ok else "not in claims"}
        )
    return {"results": out}


def unsupported_claim_judge(v: dict[str, str]) -> object:
    items = _load(v["sentences_json"])
    return {
        "results": [
            {
                "index": i["index"],
                "supported": "guaranteed" not in i["sentence"].lower(),
                "reason": "mock",
            }
            for i in items
        ]
    }


def pairwise_judge(v: dict[str, str]) -> object:
    return {"winner": "tie", "reason": "Mock judge does not assess quality."}


def self_consistency_selector(v: dict[str, str]) -> object:
    return {"selected": 1, "reason": "Mock selector picks the first candidate."}


DEFAULT_HANDLERS: dict[str, Handler] = {
    f.__name__: f
    for f in (
        lead_planner, generalist_answer, claim_extractor, specialist_worker, gap_answerer,
        question_writer, blind_verifier, comparer, consistency_checker, revision_worker,
        closed_book_writer, leak_checker, unsupported_claim_judge, pairwise_judge,
        self_consistency_selector,
    )
}  # fmt: skip


class MockProvider:
    """Dispatches on the runtime prompt name. Tests override behaviour via `handlers`."""

    def __init__(self, handlers: dict[str, Handler] | None = None) -> None:
        self.handlers = {**DEFAULT_HANDLERS, **(handlers or {})}
        self.requests: list[LLMRequest] = []

    async def complete(self, req: LLMRequest) -> Completion:
        if req.before_send:  # one outbound request per call: counted against the job cap
            req.before_send()
        self.requests.append(req)
        try:
            out = self.handlers[req.name](req.variables)
        except Exception as e:
            if req.after_attempt:
                req.after_attempt("transport_failed", {"error": type(e).__name__})
            raise
        text = out if isinstance(out, str) else json.dumps(out)
        c = Completion(text, len(req.system + req.user) // 4, len(text) // 4)
        if req.after_attempt:
            req.after_attempt("response_received", {
                "http_status": 200, "usage_prompt_tokens": c.prompt_tokens,
                "usage_completion_tokens": c.completion_tokens})  # fmt: skip
        return c
