"""Deterministic Chain of Command orchestration. Python, not an LLM, makes every state transition."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from seed_chain import arithmetic
from seed_chain.answer_format import join_blocks
from seed_chain.config import Settings
from seed_chain.contracts import (
    BlindVerification,
    Claim,
    Comparison,
    ConsistencyReport,
    FinalAnswer,
    Gap,
    LeakReport,
    Message,
    Plan,
    Sentence,
    Task,
    VerificationQuestion,
)
from seed_chain.models import ClaimList, ClaimRecord, RevisionOutput, SpecialistOutput, TeamState
from seed_chain.prompts import wrap_data
from seed_chain.provider import BudgetExceeded, ProviderError, Runner
from seed_chain.search import NullSearch, SearchTool, format_results

log = logging.getLogger(__name__)
EventSink = Callable[[str, dict[str, Any]], None]
ABLATIONS = {
    "no_specialists",
    "no_communication",
    "no_verification",
    "no_numeric",
    "no_consistency",
    "no_revision",
    "no_leak_check",
}
# Stage status values: completed | partial (some units failed) | failed (error recorded; any
# recovery is named) | skipped (ablated or nothing to do; reason given) | not_executed (the job
# stopped before reaching it) | incomplete (started but never finished).
STAGES = (
    "plan", "draft", "extract", "specialists", "communication", "verification",
    "consistency", "revision", "write", "number_check", "leak_check",
)  # fmt: skip


_PROVENANCE = " [provenance: "  # Python-written suffix on a "source" claim's evidence.detail
_WEB_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+", re.IGNORECASE)


def cited_urls(text: str) -> set[str]:
    """Whole URLs written in `text`, each as written and without trailing sentence punctuation.
    Matching is by equality only: https://e.test/p is not cited by https://e.test/page, by
    https://e.test/p?q=1, or by a URL that merely contains it (https://x.test/?u=https://e.test/p).
    """
    out = set()
    for m in _WEB_URL.finditer(text):
        out.add(m.group(0))
        out.add(m.group(0).rstrip(".,;:!?"))
    return out


SOURCE_NOTES = {
    "disabled": "External search is disabled on this server, so no source titles or URLs exist. "
    "Each claim's evidence says whether it came from the request (given), a checked calculation, "
    "a derivation from other claims, model knowledge or an assumption.",
    "none": "Search is enabled but returned no results for this task, so no sources are cited.",
    "retrieved": "Sources are search results as the search tool returned them. A claim is "
    "linked to a source only when its evidence cites a result its own agent was shown.",
}


def _rollup(total: int, failed: int) -> str:
    return "completed" if not failed else "failed" if failed >= total else "partial"


class InputError(ValueError):
    pass


def normalise(text: str) -> str:
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text.lower())
    return " ".join(re.sub(r"[^\w.%]+", " ", text).split())


def claim_view(c: Claim) -> dict[str, Any]:
    return c.model_dump()


# ---------------------------------------------------------------- plan helpers


def topo_layers(tasks: list[Task]) -> list[list[Task]]:
    """Kahn layering; raises ValueError on a dependency cycle."""
    remaining = {t.id: t for t in tasks}
    done: set[str] = set()
    layers: list[list[Task]] = []
    while remaining:
        layer = [t for t in remaining.values() if set(t.depends_on) <= done]
        if not layer:
            raise ValueError("dependency cycle in plan")
        layers.append(layer)
        for t in layer:
            done.add(t.id)
            del remaining[t.id]
    return layers


def single_task_plan(prompt: str, tools: list[str]) -> Plan:
    return Plan(
        understanding="Fallback plan: the whole request as one task.",
        constraints=[],
        tasks=[
            Task(
                id="T1",
                goal="Answer the complete user request.",
                inputs=["user prompt"],
                output="claims",
                depends_on=[],
                tools=[t for t in tools if t != "none"] or ["none"],
            )
        ],
        parallelisable=False,
        notes="Planner output was unusable; Python substituted a single-task plan.",
    )


# ---------------------------------------------------------------- claim repair


def repair_claim(item: Any) -> tuple[Any, list[str]]:
    """Fix common small-model slips that would otherwise drop a whole (possibly correct) claim.
    Every change is reported in the claim's events and the job warnings, never silent; the strict
    CLAIM contract remains the final gate."""
    if not isinstance(item, dict) or not isinstance(item.get("evidence"), dict):
        return item, []
    item = {**item, "evidence": {**item["evidence"]}}
    ev = item["evidence"]
    notes: list[str] = []
    expr = ev.get("expression")
    if expr not in (None, "") and ev.get("type") != "calculation":
        ev["expression"] = None
        notes.append("expression removed from non-calculation evidence")
    elif isinstance(expr, str) and expr.strip() and not arithmetic.valid_expression(expr):
        ev["expression"] = None
        notes.append(f"invalid expression {expr[:60]!r} removed; numeric check will fail")
    if item.get("kind") == "assumption" and ev.get("type") not in ("assumption", None):
        # evidence decides the epistemic status; kind only describes the statement
        item["kind"] = "number" if re.search(r"\d", str(item.get("text", ""))) else "fact"
        notes.append(
            f"kind assumption with {ev.get('type')} evidence: kind set to {item['kind']} "
            "(evidence kept; any downgrade is decided by verification)"
        )
    if ev.get("type") == "calculation" and item.get("kind") in (
        "fact",
        "decision",
        "recommendation",
    ):
        item["kind"] = "number"
        notes.append("calculation claim: kind set to number")
    return item, notes


# ---------------------------------------------------------------- blind verification


def build_blind_verifier_vars(
    question: VerificationQuestion, prompt: str, tool_results: str
) -> dict[str, str]:
    """The ONLY constructor of blind_verifier inputs. It has no claim parameter by design."""
    return {
        "prompt": wrap_data(prompt),
        "question": wrap_data(question.question),
        "answer_type": question.answer_type,
        "claim_id": question.claim_id,
        "tool_results": wrap_data(tool_results),
    }


class BlindInputLeak(AssertionError):
    """Raised when blind-verifier inputs would expose the claim or the baseline draft."""


BLIND_KEYS = frozenset({"prompt", "question", "answer_type", "claim_id", "tool_results"})


def assert_blind(variables: dict[str, Any], claim: Claim, prompt: str, baseline: str = "") -> None:
    """Second layer after the claim-free builder signature. The verifier may receive only the user
    prompt, the neutral question, the answer type, an opaque id and independent tool results. It
    must never receive the claim text, the baseline draft, or another agent's conclusion."""
    if set(variables) != BLIND_KEYS:
        raise BlindInputLeak(f"blind verifier inputs must be exactly {sorted(BLIND_KEYS)}")
    needle = normalise(claim.text)
    given = needle and needle in normalise(prompt)  # stated by the user: given info, not a leak
    draft = normalise(baseline)
    for key, value in variables.items():
        if key == "prompt":
            continue
        text = normalise(str(value))
        if needle and not given and key != "tool_results" and needle in text:
            raise BlindInputLeak(f"blind verifier input {key!r} contains claim {claim.id}")
        if len(draft) > 40 and draft not in normalise(prompt) and draft in text:
            raise BlindInputLeak(f"blind verifier input {key!r} contains the baseline draft")


_STOP = frozenset(
    "a an the of is are was were be been being to in on at for and or by with as that this these "
    "those it its from has have had does do did what which who whom whose when where why how than "
    "then there their they not no yes".split()
)


def _tokens(text: str) -> set[str]:
    """Lower-case word tokens, crude plural folding, stopwords removed."""
    out = set()
    for w in re.findall(r"[a-z]+", text.lower()):
        if w in _STOP:
            continue
        out.add(w[:-1] if len(w) > 3 and w.endswith("s") else w)
    return out


def _same_number(a: float, b: float) -> bool:
    a, b = abs(a), abs(b)
    return any(abs(x - b) <= 1e-9 * max(1.0, abs(b)) for x in (a, a / 100, a * 100))


def question_leaks(q: VerificationQuestion, claim: Claim, prompt: str) -> bool:
    """Lexical leak detector (limitations: paraphrases, synonyms and spelled-out numbers pass).

    Leak if the question (1) contains the claim sentence, (2) contains a number from the claim that
    is not an input (prompt or expression), including dates and percent/decimal equivalents, or
    (3) contains every word the claim adds beyond the user prompt (a restating or leading question,
    e.g. "Is Paris the capital of France?"), so nothing would be left for the verifier to supply.
    """
    if normalise(claim.text) in normalise(q.question):
        return True
    inputs = arithmetic.numbers_in(claim.evidence.expression or "") + arithmetic.numbers_in(prompt)
    claimed = [
        n
        for n in arithmetic.numbers_in(claim.text)
        if not any(_same_number(n, i) or _same_number(i, n) for i in inputs)  # 15% ~ 0.15
    ]
    if q.answer_type != "yes_no":
        non_years = [n for n in claimed if not (n.is_integer() and 1000 <= abs(n) <= 2100)]
        claimed = non_years or claimed  # a year is the answer only if it is the only new number
    q_nums = arithmetic.numbers_in(q.question)
    if any(_same_number(n, m) for n in claimed for m in q_nums):
        return True
    q_words = _tokens(q.question)
    new_words = _tokens(claim.text) - _tokens(prompt)
    answer_material = new_words - q_words
    has_number_answer = bool(claimed)
    if new_words and not answer_material and not has_number_answer:
        return True
    # yes/no confirmation: every named entity the claim adds is already in the question, so the
    # verifier only has to say "yes" (catches verb-form changes like "wrote" -> "write")
    entities = {w.lower() for w in re.findall(r"\b[A-Z][a-z]+", claim.text)} - _tokens(prompt)
    entities -= _STOP
    return q.answer_type == "yes_no" and bool(entities) and entities <= q_words


def numeric_check(claim: Claim, prompt: str = "") -> tuple[str, str]:
    """Returns (status, detail): status in pass | fail | partial | unchecked.
    pass = recomputed value matches AND every other number in the claim is an operand or given in
    the prompt; partial = the value matches but the claim has other unverified numbers."""
    if claim.evidence.type != "calculation":
        return "unchecked", "not a calculation claim"
    if not claim.evidence.expression:
        return "fail", "calculation claim has no valid arithmetic expression to recompute"
    try:
        value = arithmetic.evaluate(claim.evidence.expression)
    except arithmetic.ArithmeticError_ as e:
        return "fail", f"expression cannot be recomputed: {e}"
    # operands of the expression are inputs, not the claimed result (unless nothing else is left)
    operands = set(arithmetic.numbers_in(claim.evidence.expression))
    if not set(arithmetic.numbers_in(claim.text)) - operands:
        operands = set()
    if arithmetic.matches_claim(value, claim.text, exclude=operands):
        ops = arithmetic.numbers_in(claim.evidence.expression)
        known = set(ops) | {round(o * 100, 9) for o in ops} | set(arithmetic.numbers_in(prompt))
        rest = [n for n in arithmetic.numbers_in(claim.text) if n not in known]
        if all(arithmetic.matches_claim(value, f"{n:g}") for n in rest):
            return "pass", f"{claim.evidence.expression} = {value:g}"
        return "partial", f"{claim.evidence.expression} = {value:g}; other numbers unverified"
    return "fail", f"{claim.evidence.expression} evaluates to {value:g}, not the value in the claim"


def decide(
    claim: Claim,
    verdict: str,
    basis: str,
    numeric: str,
    in_conflict: bool,
) -> tuple[str, str]:
    """Ordered first-match decision table (docs/architecture.md)."""
    if claim.kind == "assumption" or claim.evidence.type == "assumption":
        return "assumption", "claim is an explicit assumption"
    if numeric == "fail":
        return "revise", "numeric recomputation mismatch"
    if verdict == "disagree":
        return "revise", "independent answer disagrees"
    if in_conflict:
        return "revise", "contradicts another claim or decision"
    if numeric == "pass":
        return "accepted", "numeric recomputation matches"
    if verdict == "agree":
        return "accepted", "independent answer agrees"
    if claim.evidence.type == "given" and basis == "given":
        return "accepted", "given information, independently located"
    return (
        "assumption",
        f"downgraded to labelled assumption: {claim.evidence.type} claim not independently confirmed",
    )


# ---------------------------------------------------------------- pipeline


class Pipeline:
    def __init__(
        self,
        runner: Runner,
        settings: Settings,
        search: SearchTool | None = None,
        ablations: set[str] | frozenset[str] = frozenset(),
        on_event: EventSink | None = None,
    ) -> None:
        unknown = set(ablations) - ABLATIONS
        if unknown:
            raise ValueError(f"unknown ablations {sorted(unknown)}")
        self.r = runner
        self.s = settings
        self.search = search or NullSearch()
        self.ab = set(ablations)
        self._emit = on_event or (lambda stage, payload: None)
        self._next_claim = 1
        self._baseline = ""
        self._next_gap = 1
        self._state: TeamState | None = None
        self._mode: str | None = None

    @property
    def mode(self) -> str | None:
        """None until solve() or baseline() has accepted the prompt, then "solve" or "baseline"."""
        return self._mode

    def emit(self, stage: str, **payload: Any) -> None:
        self._emit(stage, payload)

    def check_prompt(self, prompt: str) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise InputError("prompt must be a non-empty string")
        if len(prompt) > self.s.max_prompt_chars:
            raise InputError(f"prompt exceeds {self.s.max_prompt_chars} characters")
        return prompt.strip()

    # ---------------- baseline

    async def baseline(self, prompt: str) -> dict[str, Any]:
        prompt = self.check_prompt(prompt)
        self._mode = "baseline"
        t0 = time.perf_counter()
        answer = await self.r.text("generalist_answer", {"prompt": wrap_data(prompt)})
        self.emit("baseline", chars=len(answer))
        return {
            "mode": "baseline",
            "answer": answer,
            "usage": self.usage_report(),
            "latency_s": round(time.perf_counter() - t0, 3),
        }

    # ---------------- team

    async def solve(self, prompt: str) -> dict[str, Any]:
        prompt = self.check_prompt(prompt)
        self._mode = "solve"
        t0 = time.perf_counter()
        st = self._state = TeamState()
        tools = ["calculator", "none"] + (["search"] if self.search.available else [])
        self._stage(st, "draft", "running")
        plan, baseline = await asyncio.gather(
            self._plan(prompt, tools, st),
            self.r.text("generalist_answer", {"prompt": wrap_data(prompt)}),
        )  # a failing baseline call fails the job: there is nothing to fall back to
        self._stage(st, "draft", "completed", chars=len(baseline))
        self._baseline = baseline
        st.plan = plan.model_dump()
        self.emit("plan", plan=plan.model_dump())
        self.emit("baseline", chars=len(baseline))
        base: dict[str, Any] = {
            "mode": "solve",
            "plan": plan.model_dump(),
            "baseline_answer": baseline,
        }
        try:
            await self._extract(baseline, plan, st)
            if "no_specialists" not in self.ab:
                await self._specialists(prompt, plan, st)
            else:
                self._stage(st, "specialists", "skipped", reason="ablated: no_specialists")
                self._stage(st, "communication", "skipped", reason="no specialists")
            await self._verify_and_decide(prompt, plan, st)
            final, removed = await self._write(prompt, st)  # only BudgetExceeded escapes _write
        except (ProviderError, BudgetExceeded) as e:
            # The team could not finish: the (disclosed, unverified) baseline is the best available.
            st.warnings.append(f"team pipeline stopped: {e}")
            self.emit("fallback", reason=str(e))
            stage = next((k for k, v in st.stages.items() if v.get("status") == "running"), None)
            fallback = {"used": "baseline", "reason": str(e),
                        "kind": e.kind if isinstance(e, BudgetExceeded) else "provider_error",
                        "stage": stage, "calls_used": self.r.usage.calls,
                        "provider_request_attempts": self.r.usage.provider_request_attempts}  # fmt: skip
            return {
                **base,
                "status": "completed",
                # NOT a team answer: the baseline draft is returned so API users still get one
                "outcome": {"team": "fallback", **fallback},
                "fallback": fallback,
                "final_answer": None,
                "final_text": baseline,
                **self._trail(st, error=str(e)),
                "usage": self.usage_report(),
                "latency_s": round(time.perf_counter() - t0, 3),
            }
        return {
            **base,
            "status": "completed",
            "outcome": {
                "team": "completed",
                "calls_used": self.r.usage.calls,
                "provider_request_attempts": self.r.usage.provider_request_attempts,
            },
            "fallback": None,
            "final_answer": final.model_dump(),
            "final_text": render_text(final, self._cited_sources(final, st)),
            "removed_sentences": removed,
            **self._trail(st),
            "usage": self.usage_report(),
            "latency_s": round(time.perf_counter() - t0, 3),
        }

    # ---------------- step 1: plan

    async def _plan(self, prompt: str, tools: list[str], st: TeamState) -> Plan:
        self._stage(st, "plan", "running")
        try:
            plan = await self.r.json(
                "lead_planner",
                {
                    "prompt": wrap_data(prompt),
                    "available_tools": tools,
                    "max_tasks": self.s.max_tasks,
                },
                Plan,
            )
            st.planner_output = plan.model_dump()  # as returned, before Python trims it
            tasks = plan.tasks[: self.s.max_tasks]
            keep = {t.id for t in tasks}
            for t in tasks:
                t.depends_on = [d for d in t.depends_on if d in keep]
                t.tools = [x for x in t.tools if x in tools] or ["none"]
            plan.tasks = tasks
            topo_layers(tasks)
            self._stage(st, "plan", "completed", tasks=len(tasks))
            return plan
        except (ProviderError, ValueError, ValidationError) as e:
            st.warnings.append(f"planner fallback: {e}")
            self._stage(st, "plan", "failed", error=str(e), recovery="single-task plan")
            return single_task_plan(prompt, tools)

    # ---------------- claim admission

    def _admit(
        self,
        raw: list[dict[str, Any]],
        origin: str,
        st: TeamState,
        plan: Plan,
        force_task: str | None,
    ) -> list[Claim]:
        """Validate claims one by one, assign fresh unique ids, rewrite in-batch dependencies."""
        task_ids = {t.id for t in plan.tasks}
        mapping: dict[str, str] = {}
        admitted: list[tuple[Claim, list[str], list[str]]] = []
        for item in raw:
            if len(st.records) + len(admitted) >= self.s.max_claims:
                st.warnings.append("claim cap reached; extra claims dropped")
                break
            item, notes = repair_claim(item)
            try:
                c = Claim.model_validate(item)
            except ValidationError as e:
                st.warnings.append(f"invalid {origin} claim dropped: {str(e).splitlines()[0]}")
                continue
            if notes:
                st.warnings.append(f"{origin} claim repaired: {'; '.join(notes)}")
            new_id = f"C{self._next_claim}"
            self._next_claim += 1
            mapping[c.id] = new_id
            c.id = new_id
            c.task_id = force_task or (c.task_id if c.task_id in task_ids else plan.tasks[0].id)
            self._link_sources(c, origin, st)
            admitted.append((c, list(c.evidence.depends_on), notes))
        out = []
        for c, deps, notes in admitted:
            c.evidence.depends_on = [
                mapping.get(d, d) for d in deps if mapping.get(d, d) in st.records or d in mapping
            ]
            st.records[c.id] = ClaimRecord(
                claim=c, origin=origin, versions=[c.model_copy(deep=True)]
            )
            if notes:
                st.records[c.id].log("repair", notes=notes)
            out.append(c)
        return out

    # ---------------- step 3: extraction

    async def _extract(self, baseline: str, plan: Plan, st: TeamState) -> None:
        self._stage(st, "extract", "running")
        try:
            cl = await self.r.json(
                "claim_extractor",
                {
                    "answer": wrap_data(baseline),
                    "tasks_json": [t.model_dump() for t in plan.tasks],
                },
                ClaimList,
            )
        except ProviderError as e:
            st.warnings.append(f"claim extraction failed: {e}")
            self._stage(st, "extract", "failed", error=str(e))
            return
        st.extractor_output = cl.model_dump()
        claims = self._admit(cl.claims, "baseline", st, plan, force_task=None)
        self._stage(st, "extract", "completed", returned=len(cl.claims), admitted=len(claims))
        self.emit("extract", claims=[c.model_dump() for c in claims])

    # ---------------- steps 4-5: specialists and communication

    async def _run_specialist(
        self,
        prompt: str,
        plan: Plan,
        task: Task,
        st: TeamState,
        peer_answers: list[dict[str, str]],
        run: str = "initial",
    ) -> tuple[list[Gap], list[Message]]:
        deps = [
            {"id": r.claim.id, "text": r.claim.text}
            for r in st.records.values()
            if r.origin == "specialist" and r.claim.task_id in task.depends_on
        ]
        tool_results = "(no tool results)"
        if "search" in task.tools and self.search.available:
            try:
                found = await self.search.search(task.goal)
                ids = self._register_sources(st, found, task.goal, agent=task.id, stage=run)
                tool_results = format_results(found, ids)
            except Exception as e:  # noqa: BLE001 - search is optional; never fatal
                st.warnings.append(f"search failed for {task.id}: {type(e).__name__}")
        idx = [t.id for t in plan.tasks].index(task.id) + 1
        variables = {
            "prompt": wrap_data(prompt),
            "task_json": task.model_dump(),
            "dependency_claims_json": deps,
            "decisions_json": st.decisions,
            "peer_answers_json": peer_answers,
            "tool_results": wrap_data(tool_results),
            # id hints only: Python renumbers every admitted claim and gap to keep ids unique
            "claim_ids": [f"C{idx * 100 + i}" for i in range(1, 21)],
            "gap_ids": [f"G{idx * 10 + i}" for i in range(1, 6)],
            "peer_tasks": [{"id": t.id, "goal": t.goal} for t in plan.tasks if t.id != task.id],
        }
        try:
            out = await self.r.json("specialist_worker", variables, SpecialistOutput)
        except ProviderError as e:
            st.specialist_runs.append(
                {"task_id": task.id, "run": run, "status": "failed", "error": str(e)}
            )
            raise
        admitted = self._admit(out.claims, "specialist", st, plan, force_task=task.id)
        gaps: list[Gap] = []
        for g in out.gaps[:5]:
            try:
                gap = Gap.model_validate({**g, "id": f"G{self._next_gap}", "asked_by": task.id})
            except ValidationError:
                continue
            self._next_gap += 1
            gaps.append(gap)
        msgs: list[Message] = []
        valid_targets = {t.id for t in plan.tasks} | {"lead", "all"}
        for m in out.messages[:5]:
            try:
                msg = Message.model_validate({**m, "from": task.id})
            except ValidationError:
                continue
            if msg.to not in valid_targets or msg.to == task.id:
                msg.to = "lead"
            msgs.append(msg)
        st.gaps += gaps
        st.messages += msgs
        for msg in msgs:
            if msg.type == "decision" and len(st.decisions) < 20:
                st.decisions.append(f"{msg.from_}: {msg.body[:300]}")
            elif msg.type == "conflict":
                st.conflicts.append(
                    {"source": "message", "from": msg.from_, "to": msg.to, "reason": msg.body}
                )
        st.specialist_runs.append(
            {"task_id": task.id, "run": run, "status": "completed", "output": out.model_dump(),
             "admitted_claims": [c.id for c in admitted], "gaps": [g.id for g in gaps],
             "messages": len(msgs)}
        )  # fmt: skip
        return gaps, msgs

    async def _specialists(self, prompt: str, plan: Plan, st: TeamState) -> None:
        self._stage(st, "specialists", "running")
        layers = topo_layers(plan.tasks)
        pending: dict[str, list[Gap | Message]] = {}
        for layer in layers:
            results = await asyncio.gather(
                *(self._run_specialist(prompt, plan, t, st, []) for t in layer),
                return_exceptions=True,
            )
            for t, res in zip(layer, results, strict=True):
                if isinstance(res, BudgetExceeded):
                    raise res
                if isinstance(res, BaseException):
                    if not isinstance(res, ProviderError):
                        raise res
                    st.warnings.append(f"specialist {t.id} failed: {res}")
                    continue
                gaps, msgs = res
                pending[t.id] = [*gaps, *[m for m in msgs if m.type == "ask"]]
        self.emit("specialists", claims=sum(r.origin == "specialist" for r in st.records.values()))
        runs = [r for r in st.specialist_runs if r["run"] == "initial"]
        failed = sum(r["status"] == "failed" for r in runs)
        self._stage(st, "specialists", _rollup(len(runs), failed), tasks=len(runs), failed=failed)
        if "no_communication" in self.ab or self.s.communication_rounds < 1:
            st.open_gaps += [x for items in pending.values() for x in items if isinstance(x, Gap)]
            why = "ablated: no_communication" if "no_communication" in self.ab else "0 rounds"
            self._stage(st, "communication", "skipped", reason=why)
            return
        # One bounded communication round: route every ask/GAP, then re-run askers that got answers.
        answers: dict[str, list[dict[str, str]]] = {}
        jobs = [(asker, item) for asker, items in pending.items() for item in items]
        if jobs:
            self._stage(st, "communication", "running")
        routed = await asyncio.gather(*(self._route(prompt, plan, a, i, st) for a, i in jobs))
        for (asker, item), answer in zip(jobs, routed, strict=True):
            question = item.question if isinstance(item, Gap) else item.body
            if answer is None:
                if isinstance(item, Gap):
                    st.open_gaps.append(item)
                continue
            answers.setdefault(asker, []).append({"question": question, **answer})
        self.emit("communication", routed=len(jobs), answered=sum(len(v) for v in answers.values()))
        rerun_failed = 0
        for asker, peer_answers in answers.items():
            task = next(t for t in plan.tasks if t.id == asker)
            # re-run replaces the asker's unverified claims; its new GAPs stay open (not routed again)
            for cid in [
                k
                for k, r in st.records.items()
                if r.origin == "specialist" and r.claim.task_id == asker
            ]:
                del st.records[cid]
            st.decisions = [d for d in st.decisions if not d.startswith(f"{asker}: ")]
            st.messages = [m for m in st.messages if m.from_ != asker]
            st.conflicts = [c for c in st.conflicts if c.get("from") != asker]
            try:
                gaps, _ = await self._run_specialist(prompt, plan, task, st, peer_answers, "rerun")
            except BudgetExceeded:
                raise
            except ProviderError as e:
                st.warnings.append(f"specialist re-run {asker} failed: {e}")
                rerun_failed += 1
                continue
            st.open_gaps += gaps
        if not jobs:
            self._stage(st, "communication", "skipped", reason="no gaps or questions to route")
        else:
            self._stage(
                st, "communication", "partial" if rerun_failed else "completed",
                routed=len(jobs), answered=sum(len(v) for v in answers.values()),
                reruns=len(answers), rerun_failed=rerun_failed,
            )  # fmt: skip

    async def _route(
        self, prompt: str, plan: Plan, asker: str, item: Gap | Message, st: TeamState
    ) -> dict[str, str] | None:
        """Answer an ask/GAP from existing context; None means unanswered (it stays a GAP)."""
        if isinstance(item, Gap) and item.route == "tool":
            if not self.search.available:
                return None
            try:
                found = await self.search.search(item.question)
            except Exception:  # noqa: BLE001
                return None
            if not found:
                return None
            ids = self._register_sources(st, found, item.question, agent=asker, stage="gap",
                                         gap=item.id)  # fmt: skip
            return {"from": "tool", "answer": format_results(found, ids)}
        if isinstance(item, Message):
            responder = item.to if item.to.startswith("T") else "lead"
            question = item.body
        else:
            responder = "lead"
            question = item.question
            if item.route == "peer":
                others = [t.id for t in plan.tasks if t.id != asker]
                responder = others[0] if len(others) == 1 else "lead"
        if responder == "lead":
            context = {
                "understanding": plan.understanding,
                "constraints": plan.constraints,
                "decisions": st.decisions,
                "claims": [r.claim.text for r in st.records.values() if r.claim.task_id != asker],
            }
        else:
            task = next(t for t in plan.tasks if t.id == responder)
            context = {
                "goal": task.goal,
                "claims": [
                    r.claim.text for r in st.records.values() if r.claim.task_id == responder
                ],
            }
        try:
            msg = await self.r.json(
                "gap_answerer",
                {
                    "question": wrap_data(question),
                    "context_json": context,
                    "responder": responder,
                    "asker": asker,
                },
                Message,
            )
        except BudgetExceeded:
            raise
        except ProviderError:
            return None
        msg.from_, msg.to, msg.type = responder, asker, "answer"
        st.messages.append(msg)
        if msg.body.strip().strip(".").upper() == "UNKNOWN" or not msg.body.strip():
            return None
        return {"from": responder, "answer": msg.body}

    # ---------------- steps 6-8: verification, consistency, decisions, revision

    async def _verify(self, prompt: str, plan: Plan, rec: ClaimRecord) -> dict[str, Any]:
        c = rec.claim
        numeric = ("unchecked", "ablated") if "no_numeric" in self.ab else numeric_check(c, prompt)
        result: dict[str, Any] = {"numeric": numeric[0], "numeric_detail": numeric[1]}
        if "no_verification" in self.ab:
            return {
                **result,
                "verdict": "agree",
                "basis": "unknown",
                "reason": "verification ablated",
            }
        q = None
        for _ in range(2):  # one regeneration if the question leaks the claim
            q = await self.r.json(
                "question_writer", {"claim_json": claim_view(c)}, VerificationQuestion
            )
            q.claim_id = c.id
            if not question_leaks(q, c, prompt):
                break
            rec.log("question_rejected", question=q.model_dump(), reason="question leaks the claim")
        else:
            rec.log("verify", outcome="question_leak", question=q.question if q else None)
            return {
                **result,
                "verdict": "unverifiable",
                "basis": "unknown",
                "reason": "question_leak",
            }
        task = next((t for t in plan.tasks if t.id == c.task_id), None)
        tool_results = "(no tool results)"
        shown: list[str] = []
        if task and "search" in task.tools and self.search.available and self._state:
            try:  # verifier searches from the neutral question only, never from the claim
                found = await self.search.search(q.question)
                shown = self._register_sources(self._state, found, q.question,
                                               agent="blind_verifier", stage="verification",
                                               claim=c.id)  # fmt: skip
                tool_results = format_results(found, shown)
            except Exception as e:  # noqa: BLE001 - search is optional
                log.info("verifier search failed: %s", type(e).__name__)
        variables = build_blind_verifier_vars(q, prompt, tool_results)
        try:
            assert_blind(variables, c, prompt, self._baseline)
        except BlindInputLeak as e:
            rec.log("verify", outcome="blind_guard", reason=str(e))
            return {
                **result,
                "verdict": "unverifiable",
                "basis": "unknown",
                "reason": "blind_guard",
            }
        v = await self.r.json("blind_verifier", variables, BlindVerification)
        v.claim_id = c.id
        cmp = await self.r.json(
            "comparer",
            {"claim_json": claim_view(c), "verifier_json": v.model_dump()},
            Comparison,
        )
        basis = v.basis
        weak = v.basis == "unknown" or v.confidence == "low"
        if weak:
            basis = "unknown"  # an insufficient answer can never satisfy the given-information rule
            if cmp.verdict == "agree":  # it cannot confirm; a disagreement still sends to revision
                cmp.reason = (
                    f"Insufficient independent answer (basis {v.basis}, confidence {v.confidence})."
                )
                cmp.verdict = "unverifiable"
        if v.basis == "knowledge" and v.confidence != "high" and cmp.verdict == "agree":
            # same-model memory checking itself: require high confidence before it can confirm
            cmp.reason = "Knowledge-based independent answer below high confidence."
            cmp.verdict = "unverifiable"
        blind_nums = arithmetic.numbers_in(v.answer)
        bare_number = re.fullmatch(r"\s*-?[\d,]*\.?\d+\s*%?\s*", v.answer) is not None
        # H2: only a bare number (no unit) may override the comparer; units stay the comparer's job
        if (
            q.answer_type == "number"
            and not weak
            and bare_number
            and len(blind_nums) == 1
            and cmp.verdict == "agree"
        ):
            # Veto only: a bare number cannot carry the unit the question may ask for, so Python
            # may refuse an "agree" whose number matches nothing in the claim, but never turns the
            # comparer's unit-aware "disagree" into an acceptance.
            n = blind_nums[0]
            candidates = [n, n / 100] if "%" in v.answer else [n]
            exclude = set(arithmetic.numbers_in(q.question)) - {n}
            if not any(arithmetic.matches_claim(x, c.text, exclude) for x in candidates):
                cmp.reason = "Python numeric comparison: independent value differs from the claim."
                cmp.verdict = "disagree"
        rec.log(
            "verify",
            question=q.model_dump(),
            blind_answer=v.model_dump(),
            comparison=cmp.model_dump(),
            numeric=numeric[0],
            numeric_detail=numeric[1],
            sources_shown=shown,
        )
        return {**result, "verdict": cmp.verdict, "basis": basis, "reason": cmp.reason}

    async def _verify_safe(self, prompt: str, plan: Plan, rec: ClaimRecord) -> dict[str, Any]:
        try:
            return await self._verify(prompt, plan, rec)
        except BudgetExceeded:
            raise
        except ProviderError as e:  # one claim's failure makes it unverifiable, not the job failed
            rec.log("verify", outcome="error", reason=str(e))
            return {
                "numeric": "unchecked",
                "numeric_detail": "",
                "verdict": "unverifiable",
                "basis": "unknown",
                "reason": "verification error",
            }

    async def _consistency(self, st: TeamState, focus: set[str], rnd: int = 0) -> set[str]:
        if "no_consistency" in self.ab:
            return set()
        live = [r.claim for r in st.records.values() if r.status not in ("rejected",)]
        if len(live) < 2 and not st.decisions:
            st.consistency_runs.append(
                {"round": rnd, "status": "skipped", "reason": "fewer than 2 live claims"}
            )
            return set()
        self._stage(st, "consistency", "running")
        decisions = [{"id": f"D{i + 1}", "text": d} for i, d in enumerate(st.decisions)]
        try:
            rep = await self.r.json(
                "consistency_checker",
                {
                    "claims_json": [{"id": c.id, "text": c.text} for c in live],
                    "decisions_json": decisions,
                },
                ConsistencyReport,
            )
        except ProviderError as e:
            st.warnings.append(f"consistency check failed: {e}")
            st.consistency_runs.append({"round": rnd, "status": "failed", "error": str(e)})
            self._consistency_stage(st)
            return set()
        flagged: set[str] = set()
        for conf in rep.conflicts:
            ids = [i for i in conf.claims if i in st.records]
            if not ids or not (set(ids) & focus):
                continue
            st.conflicts.append({"source": "checker", "claims": ids, "reason": conf.reason})
            flagged |= set(ids) & focus
        st.consistency_runs.append(
            {"round": rnd, "status": "completed",
             "conflicts": [c.model_dump() for c in rep.conflicts], "flagged": sorted(flagged)}
        )  # fmt: skip
        self._consistency_stage(st)
        self.emit("consistency", conflicts=len(rep.conflicts))
        return flagged

    def _consistency_stage(self, st: TeamState) -> None:
        """Status over the checks run so far (set after each, so a later stop keeps it)."""
        ran = [r for r in st.consistency_runs if r["status"] != "skipped"]
        bad = sum(r["status"] == "failed" for r in ran)
        self._stage(st, "consistency", _rollup(len(ran), bad), checks=len(ran), failed=bad)

    async def _verify_and_decide(self, prompt: str, plan: Plan, st: TeamState) -> None:
        pending = [cid for cid, r in st.records.items() if r.status == "pending"]
        max_rounds = 0 if "no_revision" in self.ab else min(self.s.max_revisions, 2)
        verified = errors = rounds = attempts = revised_ok = revise_errors = 0
        if pending:
            self._stage(st, "verification", "running")
        for rnd in range(max_rounds + 1):
            if not pending:
                break
            rounds += 1
            recs = [st.records[cid] for cid in pending]
            results = await asyncio.gather(*(self._verify_safe(prompt, plan, r) for r in recs))
            verified += len(results)
            errors += sum(r["reason"] == "verification error" for r in results)
            conflicted = await self._consistency(st, set(pending), rnd)
            to_revise: list[tuple[ClaimRecord, str]] = []
            for rec, res in zip(recs, results, strict=True):
                status, reason = decide(
                    rec.claim,
                    res["verdict"],
                    res["basis"],
                    res["numeric"],
                    rec.claim.id in conflicted,
                )
                if status == "revise" and res["numeric"] == "fail":
                    reason = res["numeric_detail"]
                rec.log("decision", round=rnd, status=status, reason=reason)
                if status == "revise":
                    if rnd >= max_rounds:
                        rec.status = "rejected"
                        rec.log(
                            "decision",
                            round=rnd,
                            status="rejected",
                            reason=f"revision limit reached: {reason}",
                        )
                    else:
                        to_revise.append((rec, reason))
                else:
                    rec.status = status
            self.emit("decide", round=rnd, revise=len(to_revise))
            pending = []
            if to_revise:
                self._stage(st, "revision", "running")
            revised = await asyncio.gather(
                *(self._revise(prompt, rec, why) for rec, why in to_revise)
            )
            for (rec, _), outcome in zip(to_revise, revised, strict=True):
                attempts += 1
                if outcome == "ok":
                    revised_ok += 1
                    pending.append(rec.claim.id)
                else:
                    revise_errors += outcome == "error"
                    rec.status = "rejected"
                    rec.log("decision", status="rejected", reason="revision failed")
            if to_revise:  # settled now, so a stop in a later round does not mark it failed
                self._stage(st, "revision", _rollup(attempts, revise_errors), attempts=attempts,
                            revised=revised_ok, errors=revise_errors)  # fmt: skip
        self._propagate(st)
        if "no_verification" in self.ab:
            self._stage(st, "verification", "skipped", reason="ablated: no_verification")
        elif not verified:
            self._stage(st, "verification", "skipped", reason="no claims to verify")
        else:
            self._stage(st, "verification", _rollup(verified, errors), claims=verified,
                        errors=errors, rounds=rounds)  # fmt: skip
        if "no_consistency" in self.ab:
            self._stage(st, "consistency", "skipped", reason="ablated: no_consistency")
        elif all(r["status"] == "skipped" for r in st.consistency_runs):
            self._stage(st, "consistency", "skipped", reason="fewer than 2 live claims")
        if not attempts:
            why = "ablated: no_revision" if "no_revision" in self.ab else "no claim needed revision"
            self._stage(st, "revision", "skipped", reason=why)

    async def _revise(
        self, prompt: str, rec: ClaimRecord, problem: str
    ) -> str:  # 'ok' | 'invalid' | 'error'
        old = rec.claim
        try:
            new = await self.r.json(
                "revision_worker",
                {
                    "prompt": wrap_data(prompt),
                    "claim_json": claim_view(old),
                    "problem": problem,
                },
                RevisionOutput,
            )
        except ProviderError as e:
            rec.log("revision", outcome="error", reason=str(e))
            return "error"
        item, notes = repair_claim({**new.claims[0], "id": old.id, "task_id": old.task_id})
        try:
            new = Claim.model_validate(item)
        except ValidationError as e:
            rec.log("revision", outcome="invalid", reason=str(e).splitlines()[0])
            return "invalid"
        if notes:
            rec.log("revision", repaired=notes)
        if normalise(new.text) == normalise(old.text):
            rec.log("revision", outcome="invalid", reason="text unchanged")
            return "invalid"
        new.evidence.depends_on = [
            d for d in new.evidence.depends_on if d in old.evidence.depends_on
        ]
        if self._state is not None:
            self._link_sources(new, rec.origin, self._state)
        rec.revisions += 1
        rec.claim = new
        rec.versions.append(new.model_copy(deep=True))
        rec.status = "pending"
        rec.log("revision", outcome="ok", round=rec.revisions, text=new.text)
        return "ok"

    def _propagate(self, st: TeamState) -> None:
        """Accepted claims that depend on rejected/assumption claims cannot stay accepted."""
        changed = True
        while changed:
            changed = False
            for rec in st.records.values():
                if rec.status != "accepted":
                    continue
                weak = [
                    d
                    for d in rec.claim.evidence.depends_on
                    if d not in st.records or st.records[d].status != "accepted"
                ]
                if weak:
                    rec.status = "assumption"
                    rec.log("decision", status="assumption", reason=f"depends on unverified {weak}")
                    changed = True

    # ---------------- steps 9-10: closed-book writing and leak check

    async def _write(self, prompt: str, st: TeamState) -> tuple[FinalAnswer, list[dict[str, Any]]]:
        approved = {cid: r.claim for cid, r in st.records.items() if r.status == "accepted"}
        assumed = {cid: r.claim for cid, r in st.records.items() if r.status == "assumption"}
        if not approved and not assumed:
            for name in ("write", "number_check", "leak_check"):
                self._stage(st, name, "skipped", reason="no accepted or assumption claims")
            return FinalAnswer(answer=[], assumptions_section=[]), []
        self._stage(st, "write", "running")
        try:
            fa = await self.r.json(
                "closed_book_writer",
                {
                    "prompt": wrap_data(prompt),
                    "claims_json": [{"id": k, "text": c.text} for k, c in approved.items()],
                    "assumptions_json": [{"id": k, "text": c.text} for k, c in assumed.items()],
                },
                FinalAnswer,
            )
            st.writer_output = fa.model_dump()  # as written, before citation/number/leak filters
            self._stage(st, "write", "completed",
                        sentences=len(fa.answer) + len(fa.assumptions_section))  # fmt: skip
        except ProviderError as e:
            st.warnings.append(f"writer failed, using claim-per-sentence writer: {e}")
            self._stage(st, "write", "failed", error=str(e), recovery="claim-per-sentence writer")
            fa = FinalAnswer(
                answer=[Sentence(sentence=c.text, claims=[k]) for k, c in approved.items()],
                assumptions_section=[
                    Sentence(sentence=c.text, claims=[k]) for k, c in assumed.items()
                ],
            )
        removed = st.removed_sentences  # on the state, so a partial trace keeps what was removed
        body: list[Sentence] = []
        assumptions: list[Sentence] = []
        for s, section in [(s, "answer") for s in fa.answer] + [
            (s, "assumptions") for s in fa.assumptions_section
        ]:
            cites = [c for c in dict.fromkeys(s.claims) if c in approved or c in assumed]
            if not cites:
                removed.append(
                    {"sentence": s.sentence, "reason": "no valid approved claim citation"}
                )
                continue
            s = Sentence(sentence=s.sentence, claims=cites)
            if section == "answer" and all(c in approved for c in cites):
                body.append(s)
            else:
                assumptions.append(
                    s
                )  # anything resting on an assumption goes to the assumptions section
        everything = {**approved, **assumed}
        items = body + assumptions
        keep = [True] * len(items)
        for i, s in enumerate(
            items
        ):  # deterministic check: every number must come from cited claims
            cited_nums = set()
            for c in s.claims:
                cited_nums |= set(arithmetic.numbers_in(everything[c].text))
            if set(arithmetic.numbers_in(s.sentence)) - cited_nums:
                keep[i] = False
                removed.append(
                    {"sentence": s.sentence, "reason": "number not present in cited claims"}
                )
        self._stage(st, "number_check", "completed", checked=len(items), removed=keep.count(False))
        if "no_leak_check" in self.ab:
            self._stage(st, "leak_check", "skipped", reason="ablated: no_leak_check")
        elif not any(keep):
            self._stage(st, "leak_check", "skipped", reason="no sentences left to check")
        if "no_leak_check" not in self.ab and any(keep):
            self._stage(st, "leak_check", "running")
            payload = [
                {
                    "index": i,
                    "sentence": s.sentence,
                    "claims": [
                        ("ASSUMPTION: " if c in assumed else "") + everything[c].text
                        for c in s.claims
                    ],
                }
                for i, s in enumerate(items)
                if keep[i]
            ]
            try:
                rep = await self.r.json("leak_checker", {"items_json": payload}, LeakReport)
                verdicts = {r.index: r for r in rep.results}
                unanswered = [p["index"] for p in payload if p["index"] not in verdicts]
                st.leak_check = {"results": [r.model_dump() for r in rep.results],
                                 "unanswered": unanswered}  # fmt: skip
                for p in payload:
                    r = verdicts.get(p["index"])
                    if r is None or not r.supported:  # only explicitly supported sentences survive
                        keep[p["index"]] = False
                        removed.append(
                            {"sentence": p["sentence"], "reason": r.reason if r else "not checked"}
                        )
                self._stage(st, "leak_check", "completed", checked=len(payload),
                            withheld=sum(not keep[p["index"]] for p in payload),
                            unanswered=len(unanswered))  # fmt: skip
            except ProviderError as e:  # unchecked sentences never survive
                st.warnings.append(f"leak checker failed; all sentences withheld: {e}")
                self._stage(st, "leak_check", "failed", error=str(e),
                            recovery="all sentences withheld")  # fmt: skip
                for p in payload:
                    keep[p["index"]] = False
                    removed.append({"sentence": p["sentence"], "reason": "leak check unavailable"})
        final = FinalAnswer(
            answer=[s for i, s in enumerate(body) if keep[i]],
            assumptions_section=[s for j, s in enumerate(assumptions) if keep[len(body) + j]],
        )
        self.emit(
            "write",
            sentences=len(final.answer),
            assumptions=len(final.assumptions_section),
            removed=len(removed),
        )
        return final, removed

    # ---------------- output

    def _stage(self, st: TeamState, name: str, status: str, **detail: Any) -> None:
        st.stages[name] = {"status": status, **detail}

    def _stages(self, st: TeamState, error: str | None = None) -> dict[str, dict[str, Any]]:
        out = {}
        for name in STAGES:
            s = dict(st.stages.get(name, {"status": "not_executed"}))
            if s["status"] == "running":  # the job stopped while this stage was in progress
                s = {"status": "failed", "error": error} if error else {"status": "incomplete"}
            out[name] = s
        return out

    def partial_trace(self, error: str | None = None) -> dict[str, Any]:
        """What an unfinished solve() or baseline() recorded. Stages it never reached are
        `not_executed`; a stage it was still in is `failed` (with `error`), or `incomplete` if no
        error is given. Nothing is filled in for work that did not happen."""
        if self._mode == "baseline":  # one call, and it did not return
            stage = {"status": "failed", "error": error} if error else {"status": "incomplete"}
            return {"mode": "baseline", "answer": None, "stages": {"generalist_answer": stage}}
        st = self._state or TeamState()
        return {
            "mode": "solve",
            "plan": st.plan,
            "baseline_answer": self._baseline or None,
            "removed_sentences": st.removed_sentences,
            **self._trail(st, error),
        }

    def usage_report(self) -> dict[str, Any]:
        u = self.r.usage.report()
        u["model"] = self.r.cfg.model
        u["estimated_cost_usd"] = self.r.cost_usd()
        u.update(self.r.reported_cost())  # provider-reported; complete or explicitly not
        return u

    # ---------------- provenance

    def _register_sources(
        self, st: TeamState, results: list[Any], query: str, **retrieval: Any
    ) -> list[str]:
        """Record search results as returned (S1, S2...; one id per URL) and who saw them. Titles
        are flattened to one line without brackets and only plain http(s) URLs are kept, because
        both are later printed in final_text after the leak check."""
        ids = []
        for r in results:
            url = r.url if _WEB_URL.fullmatch(r.url or "") else None
            title = re.sub(r"[\[\]]", "", " ".join(r.title.split()))
            src = next(
                (x for x in st.sources
                 if (x["url"] == url if url else x["url"] is None and x["title"] == title)),
                None,
            )  # fmt: skip
            if src is None:
                src = {"id": f"S{len(st.sources) + 1}", "title": title, "url": url,
                       "snippet": r.snippet, "retrieved": []}  # fmt: skip
                if meta := getattr(r, "meta", None):  # provider metadata as returned (e.g. score)
                    src["meta"] = meta
                st.sources.append(src)
            src["retrieved"].append({**retrieval, "query": query[:300]})
            ids.append(src["id"])
        return ids

    def _link_sources(self, c: Claim, origin: str, st: TeamState) -> None:
        """A "source" claim is linked only to results its own specialist was shown; otherwise it
        is labelled unsourced. Python never attaches a source the agent did not see."""
        if c.evidence.type != "source":
            st.claim_sources.pop(c.id, None)
            return
        detail = re.split(r"\s*\[provenance:", c.evidence.detail, flags=re.IGNORECASE)[0]
        seen = (
            {
                x["id"]
                for x in st.sources
                if any(r.get("agent") == c.task_id for r in x["retrieved"])
            }
            if origin == "specialist"
            else set()  # the baseline draft is written without tools: it cannot cite a result
        )
        urls = cited_urls(detail)
        cited = [
            x for x in st.sources
            if x["id"] in seen
            and (re.search(rf"\b{x['id']}\b", detail) or (x["url"] and x["url"] in urls))
        ]  # fmt: skip
        st.claim_sources[c.id] = [x["id"] for x in cited]
        refs = "; ".join(
            f"{x['id']} = {x['title']} <{x['url'] or 'no URL returned'}>" for x in cited
        )
        c.evidence.detail = (
            detail
            + _PROVENANCE
            + (refs or "no retrieved source matches this citation; treat as unsourced")
            + "]"
        )

    def _cited_sources(self, final: FinalAnswer, st: TeamState) -> list[dict[str, Any]]:
        """Sources linked to the claims the final answer cites, with the claims they support."""
        used: dict[str, list[str]] = {}
        for sent in final.answer + final.assumptions_section:
            for cid in sent.claims:
                for sid in st.claim_sources.get(cid, []):
                    used.setdefault(sid, [])
                    if cid not in used[sid]:
                        used[sid].append(cid)
        return [{**x, "supports": used[x["id"]]} for x in st.sources if x["id"] in used]

    def _source_status(self, st: TeamState) -> dict[str, Any]:
        state = "disabled" if not self.search.available else "retrieved" if st.sources else "none"
        return {
            "search": "enabled" if self.search.available else "disabled",
            "sources_retrieved": len(st.sources),
            "claims_with_sources": sorted(k for k, v in st.claim_sources.items() if v),
            "unsourced_source_claims": sorted(k for k, v in st.claim_sources.items() if not v),
            "note": SOURCE_NOTES[state],
        }

    def _trail(self, st: TeamState, error: str | None = None) -> dict[str, Any]:
        trail = [
            {
                "id": cid,
                "origin": r.origin,
                "status": r.status,
                "revisions": r.revisions,
                "sources": st.claim_sources.get(cid, []),
                "claim": r.claim.model_dump(),
                "versions": [v.model_dump() for v in r.versions],
                "events": r.events,
            }
            for cid, r in st.records.items()
        ]
        rejected = [
            {
                "id": cid,
                "text": r.versions[0].text,
                "reason": next(
                    (e.get("reason") for e in reversed(r.events) if e.get("status") == "rejected"),
                    None,
                ),
            }
            for cid, r in st.records.items()
            if r.origin == "baseline" and r.status == "rejected"
        ] + [
            {
                "id": cid,
                "text": r.versions[0].text,
                "reason": f"original rejected; replaced by revised claim ({r.status})",
                "revised_text": r.claim.text,
            }
            for cid, r in st.records.items()
            if r.origin == "baseline" and r.status != "rejected" and r.revisions
        ]
        return {
            "claim_trail": trail,
            "rejected_baseline_claims": rejected,
            "open_gaps": [g.model_dump() for g in st.open_gaps],
            "gaps": [g.model_dump() for g in st.gaps],
            "messages": [m.model_dump(by_alias=True) for m in st.messages],
            "decisions": st.decisions,
            "conflicts": st.conflicts,
            "warnings": st.warnings,
            "stages": self._stages(st, error),
            "planner_output": st.planner_output,
            "extractor_output": st.extractor_output,
            "specialist_runs": st.specialist_runs,
            "consistency_runs": st.consistency_runs,
            "writer_output": st.writer_output,
            "leak_check": st.leak_check,
            "sources": st.sources,
            "source_retrieval": self._source_status(st),
        }


def render_text(final: FinalAnswer, sources: list[dict[str, Any]] | None = None) -> str:
    text = join_blocks(
        [s.sentence for s in final.answer], [f"[{', '.join(s.claims)}]" for s in final.answer]
    )  # never inside code
    if final.assumptions_section:
        text += "\n\nAssumptions:\n" + "\n".join(
            f"- {s.sentence} [{', '.join(s.claims)}]" for s in final.assumptions_section
        )
    if text and sources:  # only sources the cited claims are linked to; never added otherwise
        text += "\n\nSources:\n" + "\n".join(
            f"- [{x['id']}] {x['title']} - {x['url'] or 'no URL returned'} "
            f"(supports {', '.join(x['supports'])})"
            for x in sources
        )
    return text or "No claims survived verification; see claim_trail and rejected_baseline_claims."
