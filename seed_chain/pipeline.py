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
from seed_chain.provider import (
    BudgetExceeded,
    IdentityUnverified,
    ProviderError,
    Runner,
    same_model,
)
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


def final_reserve(max_retries: int) -> int:
    """Request attempts held back for finalization: the closed-book writer and the leak checker,
    each with its JSON re-asks. Transport retries beyond this end in a fail-closed result."""
    return 2 * (max_retries + 1)


def work_deadline(job_timeout_s: float, call_timeout_s: float) -> float:
    """When a server job stops launching work so that finalization still has a protected
    window: a quarter of the job, at most two provider-call timeouts, before the end."""
    return max(0.0, job_timeout_s - min(0.25 * job_timeout_s, 2 * call_timeout_s))


def finalize_deadline(job_timeout_s: float) -> float:
    """When the model finalization (writer, leak checker, their JSON and transport retries)
    must be done: just before the hard job timeout, leaving time to write the approved claims
    verbatim and store the result."""
    return max(0.0, job_timeout_s - min(5.0, 0.05 * job_timeout_s))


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


def dedup_key(c: Claim) -> tuple[str, ...] | None:
    """Identity of a claim's proposition for conservative deduplication, or None if it must never
    be merged. Text is compared exactly, apart from runs of whitespace and a final full stop: case,
    signs, units, symbols, digits and thousands separators all keep claims apart. Kind, evidence
    type and the arithmetic expression must match too. "source" claims are never merged, because
    each is linked only to the results its own agent was shown."""
    if c.evidence.type == "source":
        return None
    text = " ".join(c.text.split()).removesuffix(".")
    expr = " ".join((c.evidence.expression or "").split())
    return (text, c.kind, c.evidence.type, expr)


# ---------------------------------------------------------------- pipeline


class Pipeline:
    def __init__(
        self,
        runner: Runner,
        settings: Settings,
        search: SearchTool | None = None,
        ablations: set[str] | frozenset[str] = frozenset(),
        on_event: EventSink | None = None,
        deadline_s: float | None = None,
        finalize_by_s: float | None = None,
    ) -> None:
        """Deadlines, in seconds after solve() starts (the server sets both below its hard job
        timeout, which stays the last backstop):
        `deadline_s`: the team stops launching work and finalizes from what it has approved.
        `finalize_by_s`: the closed-book writer and leak checker must have finished; if they have
        not, the approved claims are written verbatim (see `_verbatim`), with no model call."""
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
        if deadline_s is not None and finalize_by_s is not None and finalize_by_s < deadline_s:
            raise ValueError("finalize_by_s must not be earlier than deadline_s")
        self.deadline_s = deadline_s
        self.finalize_by_s = finalize_by_s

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
        got = await asyncio.gather(
            self._plan(prompt, tools, st),
            self.r.text("generalist_answer", {"prompt": wrap_data(prompt)}),
            return_exceptions=True,
        )  # both settle first, so no call is left running after the job has failed
        for x in (got[1], got[0]):  # a failing baseline call fails the job (the draft first)
            if isinstance(x, BaseException):
                raise x
        plan, baseline = got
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
        # Finalization capacity: ordinary work may not use the attempts the closed-book writer and
        # the leak checker need (each may re-ask for JSON up to max_retries times).
        self.r.reserve = min(final_reserve(self.r.max_retries), self.r.attempts_left())
        deadline = None
        try:
            if self.deadline_s is None:
                await self._work(prompt, baseline, plan, st)
            else:
                left = max(0.0, self.deadline_s - (time.perf_counter() - t0))
                async with asyncio.timeout(left) as deadline:
                    await self._work(prompt, baseline, plan, st)
        except (ProviderError, BudgetExceeded) as e:
            self._record_stop(st, e)
        except TimeoutError as e:
            if deadline is None or not deadline.expired():
                raise  # not our deadline: an ordinary failure of the job
            self._record_stop(st, e)
        finally:
            self.r.reserve = 0  # whatever is left now belongs to finalization
        self._propagate(st)  # a stop may leave accepted claims resting on undecided ones
        final, removed, final_error = await self._finalize(prompt, st, t0)
        if final_error:
            st.warnings.append(final_error)
        error = st.stopped["reason"] if st.stopped else None
        sentences = len(final.answer) + len(final.assumptions_section) if final else 0
        if st.stopped is None:
            team = "completed"
        else:  # never the baseline draft: only what passed approval, or nothing
            team = "partial" if final is not None and sentences else "unavailable"
            if team == "unavailable":
                final = None
        outcome = {"team": team, "calls_used": self.r.usage.calls,
                   "provider_request_attempts": self.r.usage.provider_request_attempts}  # fmt: skip
        if st.stopped:
            outcome.update({k: st.stopped[k] for k in ("kind", "reason", "stage")})
        if final is None:
            text = (
                f"No verified answer: the team stopped ({error}) before any claim could be "
                "written and checked. The generalist draft is not a verified answer; see "
                "baseline_answer, claim_trail and stopped."
            )
        else:
            text = render_text(final, self._cited_sources(final, st))
        return {
            **base,
            "status": "completed" if st.stopped is None else "incomplete",
            "outcome": outcome,
            "fallback": None,  # kept for compatibility: the baseline is never returned as final
            "stopped": st.stopped,
            "final_answer": final.model_dump() if final is not None else None,
            "final_text": text,
            "removed_sentences": removed,
            **self._trail(st, error=error),
            "usage": self.usage_report(),
            "latency_s": round(time.perf_counter() - t0, 3),
        }

    async def _work(self, prompt: str, baseline: str, plan: Plan, st: TeamState) -> None:
        """Every stage that produces or decides claims. A stop inside it leaves only claims that
        completed the decision table approved; finalization then runs on those alone."""
        await self._extract(baseline, plan, st)
        if "no_specialists" not in self.ab:
            await self._specialists(prompt, plan, st)
        else:
            self._stage(st, "specialists", "skipped", reason="ablated: no_specialists")
            self._stage(st, "communication", "skipped", reason="no specialists")
        await self._verify_and_decide(prompt, plan, st)

    async def _finalize(
        self, prompt: str, st: TeamState, t0: float
    ) -> tuple[FinalAnswer | None, list[dict[str, Any]], str | None]:
        """Write the approved claims: the closed-book writer, number check and leak checker,
        within the protected window up to `finalize_by_s`. If that window or the request budget
        runs out, or the leak checker cannot run, the approved claims are written verbatim
        instead (`_verbatim`): approved work is never lost to a controlled stop. Returns
        (answer or None, removed sentences, error)."""
        if st.stopped and st.stopped["kind"] == "identity_unverified":
            # replies may not be from the pinned model: nothing more is written for this job
            return None, st.removed_sentences, "finalization not attempted: identity unverified"
        window = None
        why = None
        try:
            if self.finalize_by_s is None:
                final, removed = await self._write(prompt, st)
            else:
                left = max(0.0, self.finalize_by_s - (time.perf_counter() - t0))
                async with asyncio.timeout(left) as window:
                    final, removed = await self._write(prompt, st)
        except IdentityUnverified as e:
            if st.stopped is None:
                self._record_stop(st, e)
            return None, st.removed_sentences, f"finalization failed: {e}"
        except BudgetExceeded as e:
            why = f"request budget reached during finalization ({e})"
            if st.stopped is None:
                self._record_stop(st, e)
        except TimeoutError as e:
            if window is None or not window.expired():
                raise
            why = f"finalization window of {self.finalize_by_s:g}s reached"
            if st.stopped is None:
                self._record_stop(st, e, kind="deadline", reason=why)
        else:
            approved = any(r.status in ("accepted", "assumption") for r in st.records.values())
            if st.stages.get("leak_check", {}).get("status") == "failed":
                why = "leak checker unavailable"
            elif approved and not (final.answer or final.assumptions_section):
                why = "no written sentence survived the citation, number and leak checks"
            else:
                return final, removed, None
        st.warnings.append(f"{why}: approved claims written verbatim")
        return self._verbatim(st, why), st.removed_sentences, None

    def _verbatim(self, st: TeamState, why: str) -> FinalAnswer:
        """Deterministic finalizer: every accepted claim as one answer sentence and every
        assumption claim as one assumptions sentence, each citing only itself and equal to the
        claim's text. Support is exact by construction, so no model leak check is needed; nothing
        the writer composed survives."""
        accepted = [(k, r.claim) for k, r in st.records.items() if r.status == "accepted"]
        assumed = [(k, r.claim) for k, r in st.records.items() if r.status == "assumption"]
        gone = {x["sentence"] for x in st.removed_sentences}
        for s in (st.writer_output or {}).get("answer", []) + (st.writer_output or {}).get(
            "assumptions_section", []
        ):
            if s["sentence"] not in gone:
                st.removed_sentences.append(
                    {
                        "sentence": s["sentence"],
                        "reason": f"withheld: {why}; claims written verbatim",
                    }
                )
        final = FinalAnswer(
            answer=[Sentence(sentence=c.text, claims=[k]) for k, c in accepted],
            assumptions_section=[Sentence(sentence=c.text, claims=[k]) for k, c in assumed],
        )
        texts = {k: c.text for k, c in accepted + assumed}
        assert all(s.sentence == texts[s.claims[0]] and len(s.claims) == 1
                   for s in final.answer + final.assumptions_section)  # fmt: skip
        recovery = "approved claims written verbatim (exact text: no model check needed)"
        if st.stages.get("write", {}).get("status") != "completed":
            self._stage(st, "write", "failed", error=why, recovery=recovery)
        if st.stages.get("number_check", {}).get("status") != "completed":
            self._stage(st, "number_check", "completed", checked=len(texts), removed=0)
        self._stage(st, "leak_check", "failed", error=why, recovery=recovery)
        self.emit("write", sentences=len(final.answer), assumptions=len(final.assumptions_section),
                  removed=len(st.removed_sentences), verbatim=True)  # fmt: skip
        return final

    def _record_stop(
        self, st: TeamState, e: BaseException, kind: str | None = None, reason: str | None = None
    ) -> None:
        if kind is not None:
            reason = reason or str(e)
        elif isinstance(e, TimeoutError):
            kind, reason = "deadline", f"work deadline of {self.deadline_s:g}s reached"
        elif isinstance(e, BudgetExceeded):
            kind, reason = e.kind, str(e)
        else:
            kind, reason = "provider_error", str(e)
        # the innermost stage still running (an enclosing one, e.g. verification around a
        # revision, is running too)
        running = [k for k in STAGES if st.stages.get(k, {}).get("status") == "running"]
        stage = running[-1] if running else None
        st.stopped = {"kind": kind, "reason": reason, "stage": stage,
                      "completed_stages": [k for k in STAGES
                                           if st.stages.get(k, {}).get("status") == "completed"],
                      "calls_used": self.r.usage.calls,
                      "provider_request_attempts": self.r.usage.provider_request_attempts}  # fmt: skip
        for rec in st.records.values():
            if rec.status == "pending":
                rec.log("decision", status="pending", reason=f"not decided: team stopped ({kind})")
        st.warnings.append(f"team pipeline stopped: {reason}")
        self.emit("stopped", kind=kind, reason=reason, during=stage)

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
    ) -> tuple[list[Claim], list[str]]:
        """Validate claims one by one, assign fresh unique ids, rewrite in-batch dependencies.
        A specialist claim identical to a pending generalist (baseline) claim, or to an earlier
        claim of the same batch, is merged into it (see `dedup_key`): it shares that record's
        verification and is listed in its `merged_from`, with its own origin, task and evidence.
        Returns the new claims and the ids of the records that absorbed a duplicate."""
        task_ids = {t.id for t in plan.tasks}
        mapping: dict[str, str] = {}
        admitted: list[tuple[Claim, list[str], list[str]]] = []
        merged: list[str] = []
        batch_merges: dict[str, list[dict[str, Any]]] = {}  # twins that are not records yet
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
            c.task_id = force_task or (c.task_id if c.task_id in task_ids else plan.tasks[0].id)
            if origin == "specialist" and (twin := self._twin(c, mapping, admitted, st)):
                mapping[c.id] = twin.id
                entry = {"origin": origin, "task_id": c.task_id, "submitted_id": c.id,
                         "claim": c.model_dump(), "repairs": notes}  # fmt: skip
                if twin.id in st.records:
                    rec = st.records[twin.id]
                    rec.merged_from.append(entry)
                    rec.log("merge", **{k: entry[k] for k in ("origin", "task_id", "submitted_id")})
                else:  # an earlier claim of this batch, not yet a record
                    batch_merges.setdefault(twin.id, []).append(entry)
                merged.append(twin.id)
                continue
            new_id = f"C{self._next_claim}"
            self._next_claim += 1
            mapping[c.id] = new_id
            c.id = new_id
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
            for entry in batch_merges.get(c.id, []):
                st.records[c.id].merged_from.append(entry)
                st.records[c.id].log("merge", **{k: entry[k] for k in ("origin", "task_id",
                                                                       "submitted_id")})  # fmt: skip
            out.append(c)
        return out, list(dict.fromkeys(merged))

    def _twin(
        self,
        c: Claim,
        mapping: dict[str, str],
        admitted: list[tuple[Claim, list[str], list[str]]],
        st: TeamState,
    ) -> Claim | None:
        """An identical claim this one may share verification with, or None. Candidates are
        earlier claims of the same batch and generalist (baseline) claims not yet verified or
        revised. Identical means the same `dedup_key` and the same dependencies; anything less
        (or any doubt) keeps the claims apart."""
        key = dedup_key(c)
        if key is None:
            return None
        deps = {mapping.get(d, d) for d in c.evidence.depends_on}
        for other, raw_deps, _ in admitted:
            if dedup_key(other) == key and {mapping.get(d, d) for d in raw_deps} == deps:
                return other
        for rec in st.records.values():
            if (rec.origin == "baseline" and rec.status == "pending" and not rec.revisions
                    and not rec.events_of("verify") and dedup_key(rec.claim) == key
                    and set(rec.claim.evidence.depends_on) == deps):  # fmt: skip
                return rec.claim
        return None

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
        claims, _ = self._admit(cl.claims, "baseline", st, plan, force_task=None)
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
        # final upstream claims only: a task runs after every task it depends on has settled its
        # gaps (and been re-run), so it never sees a claim that a re-run later replaced
        deps = [
            {"id": r.claim.id, "text": r.claim.text}
            for r in st.records.values()
            if (r.origin == "specialist" and r.claim.task_id in task.depends_on)
            or any(
                m["origin"] == "specialist" and m["task_id"] in task.depends_on
                for m in r.merged_from
            )  # fmt: skip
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
        admitted, merged = self._admit(out.claims, "specialist", st, plan, force_task=task.id)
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
        run_rec = {"task_id": task.id, "run": run, "status": "completed", "output": out.model_dump(),
                   "admitted_claims": [c.id for c in admitted], "merged_into": merged,
                   "gaps": [g.id for g in gaps], "messages": len(msgs)}  # fmt: skip
        if peer_answers:
            run_rec["answers_received"] = peer_answers
        st.specialist_runs.append(run_rec)
        return gaps, msgs

    async def _specialists(self, prompt: str, plan: Plan, st: TeamState) -> None:
        """Layer by layer: run a layer's tasks in parallel, route their asks and GAPs (one
        bounded round), re-run the askers that got answers, and only then release the next
        layer, so dependants consume their upstream tasks' final claims."""
        self._stage(st, "specialists", "running")
        talk = "no_communication" not in self.ab and self.s.communication_rounds >= 1
        ran: set[str] = set()
        totals = {"routed": 0, "answered": 0, "reruns": 0, "rerun_failed": 0}
        for layer in topo_layers(plan.tasks):
            results = await asyncio.gather(
                *(self._run_specialist(prompt, plan, t, st, []) for t in layer),
                return_exceptions=True,
            )
            pending: dict[str, list[Gap | Message]] = {}
            stop: BaseException | None = None
            for t, res in zip(layer, results, strict=True):
                if isinstance(res, BudgetExceeded):
                    stop = stop or res
                    continue
                if isinstance(res, BaseException):
                    if not isinstance(res, ProviderError):
                        raise res
                    st.warnings.append(f"specialist {t.id} failed: {res}")
                    continue
                ran.add(t.id)
                gaps, msgs = res
                pending[t.id] = [*gaps, *[m for m in msgs if m.type == "ask"]]
            if stop is not None or not talk:
                st.open_gaps += [x for items in pending.values() for x in items
                                 if isinstance(x, Gap)]  # fmt: skip
                if stop is not None:
                    raise stop
                continue
            await self._communicate(prompt, plan, pending, st, ran, totals)
        self.emit("specialists", claims=sum(r.origin == "specialist" for r in st.records.values()))
        runs = [r for r in st.specialist_runs if r["run"] == "initial"]
        failed = sum(r["status"] == "failed" for r in runs)
        self._stage(st, "specialists", _rollup(len(runs), failed), tasks=len(runs), failed=failed)
        if not talk:
            why = "ablated: no_communication" if "no_communication" in self.ab else "0 rounds"
            self._stage(st, "communication", "skipped", reason=why)
        elif not totals["routed"]:
            self._stage(st, "communication", "skipped", reason="no gaps or questions to route")
        else:
            self._stage(st, "communication", "partial" if totals["rerun_failed"] else "completed",
                        **totals)  # fmt: skip
        self.emit("communication", routed=totals["routed"], answered=totals["answered"])

    async def _communicate(
        self,
        prompt: str,
        plan: Plan,
        pending: dict[str, list[Gap | Message]],
        st: TeamState,
        ran: set[str],
        totals: dict[str, int],
    ) -> None:
        """One bounded round for one layer: route every ask/GAP, then re-run each asker that
        received an answer. A re-run's own new GAPs stay open; they are not routed again.

        Answers come from a stable snapshot: a same-layer peer that is itself an asker may still
        be replaced by its own re-run, so its askers are served only after that re-run (waves).
        Askers that wait on each other (a cycle) get no answer from one another (the question
        stays an open GAP); the lead's context never includes claims of a task still in flux."""
        jobs = [(asker, item) for asker, items in pending.items() for item in items]
        if not jobs:
            return
        self._stage(st, "communication", "running")
        who = {id(item): self._responder(plan, asker, item, ran) for asker, item in jobs}
        remaining = [a for a in pending if pending[a]]
        stop: BaseException | None = None
        while remaining and stop is None:
            busy = set(remaining)
            wave = [a for a in remaining
                    if not ({who[id(i)] for i in pending[a]} & (busy - {a}))]  # fmt: skip
            cycle = not wave
            wave = wave or list(remaining)  # askers waiting on each other: serve the rest now
            wave_jobs = [(a, i) for a in wave for i in pending[a]]
            routed = await asyncio.gather(
                *(self._route(prompt, plan, a, i, st, who[id(i)], busy, cycle) for a, i in wave_jobs),
                return_exceptions=True,
            )  # fmt: skip
            answers: dict[str, list[dict[str, str]]] = {}
            asked: dict[str, list[Gap]] = {}
            for (asker, item), answer in zip(wave_jobs, routed, strict=True):
                if isinstance(answer, BaseException):
                    if not isinstance(answer, BudgetExceeded):
                        raise answer
                    stop, answer = stop or answer, None
                if answer is None:
                    if isinstance(item, Gap):
                        st.open_gaps.append(item)
                    continue
                question = item.question if isinstance(item, Gap) else item.body
                answers.setdefault(asker, []).append({"question": question, **answer})
                if isinstance(item, Gap):
                    asked.setdefault(asker, []).append(item)
            totals["routed"] += len(wave_jobs)
            totals["answered"] += sum(len(v) for v in answers.values())
            if stop is not None:  # answered but never applied, and never routed: still open
                st.open_gaps += [g for gs in asked.values() for g in gs]
                st.open_gaps += [i for a in remaining if a not in wave
                                 for i in pending[a] if isinstance(i, Gap)]  # fmt: skip
                break
            order = list(answers)
            reruns = await asyncio.gather(
                *(self._rerun(prompt, plan, a, answers[a], st) for a in order),
                return_exceptions=True,
            )
            for asker, res in zip(order, reruns, strict=True):
                if isinstance(res, BaseException):
                    if not isinstance(res, BudgetExceeded):
                        raise res
                    stop, res = stop or res, False
                if res is False:  # the answers never reached a final claim: still unresolved
                    totals["rerun_failed"] += 1
                    st.open_gaps += asked.get(asker, [])
                for route in st.gap_routing:
                    if route["asker"] == asker and route.get("status") == "answered":
                        route["applied"] = res is True
            totals["reruns"] += len(order)
            remaining = [a for a in remaining if a not in wave]
            if stop is not None:  # later waves were never routed
                st.open_gaps += [i for a in remaining for i in pending[a] if isinstance(i, Gap)]
        if stop is not None:
            raise stop
        self._stage(st, "communication", "partial" if totals["rerun_failed"] else "completed",
                    **totals)  # fmt: skip

    def _responder(self, plan: Plan, asker: str, item: Gap | Message, ran: set[str]) -> str:
        """Whose context answers an ask/GAP: "tool" (search), a task id, or "lead"."""
        if isinstance(item, Gap) and item.route == "tool":
            return "tool"
        if isinstance(item, Message):
            responder = item.to if item.to.startswith("T") else "lead"
        else:
            responder = "lead"
            if item.route == "peer":
                others = [t.id for t in plan.tasks if t.id != asker]
                responder = others[0] if len(others) == 1 else "lead"
        return responder if responder == "lead" or responder in ran else "lead"

    async def _rerun(
        self, prompt: str, plan: Plan, asker: str, answers: list[dict[str, str]], st: TeamState
    ) -> bool:
        """Re-run an asker with the answers it received. Its first-run claims (unverified, and not
        yet seen by any dependant) are replaced; they stay listed in its first run's record."""
        task = next(t for t in plan.tasks if t.id == asker)
        mine = lambda m: m["origin"] == "specialist" and m["task_id"] == asker  # noqa: E731
        superseded = {k: r for k, r in st.records.items()
                      if r.origin == "specialist" and r.claim.task_id == asker}  # fmt: skip
        # only this asker's own entries are taken out (and put back if the re-run fails): peers
        # re-running in the same wave change theirs at the same time
        own_merges = {k: [m for m in r.merged_from if mine(m)] for k, r in st.records.items()}
        own_decisions = [d for d in st.decisions if d.startswith(f"{asker}: ")]
        own_conflicts = [c for c in st.conflicts if c.get("from") == asker]
        for cid in superseded:  # out of the ledger while the re-run is admitted
            del st.records[cid]
        for r in st.records.values():  # its duplicates merged into generalist claims, too
            r.merged_from = [m for m in r.merged_from if not mine(m)]
        st.decisions = [d for d in st.decisions if not d.startswith(f"{asker}: ")]
        st.conflicts = [c for c in st.conflicts if c.get("from") != asker]
        try:
            gaps, _ = await self._run_specialist(prompt, plan, task, st, answers, "rerun")
        except ProviderError as e:  # keep the first run's (still unverified) claims as they were
            st.warnings.append(f"specialist re-run {asker} failed, first-run claims kept: {e}")
            st.records.update(superseded)
            for k, entries in own_merges.items():
                if k in st.records:
                    st.records[k].merged_from += entries
            st.decisions += own_decisions
            st.conflicts += own_conflicts
            return False
        except BaseException:  # a stop: the first run's claims stay out (they were unverified)
            for k in superseded:
                st.claim_sources.pop(k, None)
            raise
        for k in superseded:
            st.claim_sources.pop(k, None)
        rerun = next(r for r in reversed(st.specialist_runs)
                     if r["task_id"] == asker and r["run"] == "rerun")  # fmt: skip
        rerun["superseded_claims"] = list(superseded)
        st.open_gaps += gaps
        return True

    async def _route(
        self,
        prompt: str,
        plan: Plan,
        asker: str,
        item: Gap | Message,
        st: TeamState,
        responder: str,
        unsettled: set[str] = frozenset(),  # type: ignore[assignment]
        cycle: bool = False,
    ) -> dict[str, str] | None:
        """Answer an ask/GAP from existing context; None means unanswered (it stays a GAP).
        Every route is recorded in `gap_routing`: the asker, the recipient it addressed, whose
        context answered it, the claim snapshot that context held, and the component that
        produced the answer (search, or the gap_answerer prompt speaking from that context;
        never the peer agent itself). `unsettled`: tasks of this layer whose claims a re-run may
        still replace; their claims are never used as context."""
        question = item.question if isinstance(item, Gap) else item.body
        addressed = item.route if isinstance(item, Gap) else item.to
        route: dict[str, Any] = {
            "asker": asker,
            "item": item.id if isinstance(item, Gap) else "message",
            "kind": "gap" if isinstance(item, Gap) else "ask",
            "addressed_to": addressed,
            "question": question,
        }
        st.gap_routing.append(route)
        if responder == "tool":
            route["context"] = "search"
            if not self.search.available:
                route["status"] = "unanswered: search disabled"
                return None
            try:
                found = await self.search.search(item.question)
            except Exception:  # noqa: BLE001
                route["status"] = "unanswered: search failed"
                return None
            if not found:
                route["status"] = "unanswered: no results"
                return None
            ids = self._register_sources(st, found, item.question, agent=asker, stage="gap",
                                         gap=item.id)  # fmt: skip
            route.update(status="answered", answered_by="search", sources=ids)
            return {"from": "tool", "answer": format_results(found, ids)}
        if responder == "lead" and addressed.startswith("T") and addressed != asker:
            route["note"] = f"{addressed} has not run yet; answered from the lead's context"
        route["context"] = responder
        if cycle and responder in unsettled - {asker}:
            route["status"] = (f"unanswered: {responder} is itself waiting for answers in this "
                               "layer, so its claims may still change")  # fmt: skip
            return None
        stable = [r for r in st.records.values()
                  if not (r.origin == "specialist" and r.claim.task_id in unsettled)]  # fmt: skip
        if responder == "lead":
            used = [r for r in stable if r.claim.task_id != asker]
            flux = tuple(f"{t}: " for t in unsettled - {asker})
            context = {
                "understanding": plan.understanding,
                "constraints": plan.constraints,
                "decisions": [d for d in st.decisions if not d.startswith(flux)] if flux
                else st.decisions,
                "claims": [r.claim.text for r in used],
            }  # fmt: skip
        else:
            task = next(t for t in plan.tasks if t.id == responder)
            # what that peer itself produced (its claims, and claims it asserted that were
            # merged into draft records); generalist-draft claims are not the peer's
            used = [r for r in stable if (r.origin == "specialist" and r.claim.task_id == responder)
                    or any(m["task_id"] == responder for m in r.merged_from)]  # fmt: skip
            context = {"goal": task.goal, "claims": [r.claim.text for r in used]}
            runs = [x["run"] for x in st.specialist_runs
                    if x["task_id"] == responder and x["status"] == "completed"]  # fmt: skip
            route["responder_run"] = runs[-1] if runs else None
        route["snapshot"] = {"claim_ids": [r.claim.id for r in used],
                             "excluded_unsettled": sorted(unsettled - {asker})}  # fmt: skip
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
            route["status"] = "unanswered: request budget reached"
            raise
        except ProviderError as e:
            route["status"] = f"unanswered: {str(e)[:200]}"
            return None
        route["answered_by"] = "gap_answerer"
        msg.from_, msg.to, msg.type = responder, asker, "answer"
        st.messages.append(msg)
        if msg.body.strip().strip(".").upper() == "UNKNOWN" or not msg.body.strip():
            route.update(status="unanswered: UNKNOWN", answer=msg.body)
            return None
        route.update(status="answered", answer=msg.body)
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
        call: dict[str, Any] = {}
        v = await self.r.json("blind_verifier", variables, BlindVerification, record=call)
        v.claim_id = c.id
        verifier = self._verifier_identity(rec, call, variables)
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
            verifier=verifier,
        )
        # counter-evidence for a possible revision (never shown to any blind verifier)
        return {**result, "verdict": cmp.verdict, "basis": basis, "reason": cmp.reason,
                "question": q.question, "blind_answer": v.model_dump()}  # fmt: skip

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
        """Rounds of blind verification, consistency and decisions; claims sent back go to their
        author's revision and return to `pending` for fresh verification (at most two rounds).
        A stop (budget, provider) inside a round decides only the claims whose verification and
        consistency check both finished; everything else stays undecided and is never written."""
        pending = [cid for cid, r in st.records.items() if r.status == "pending"]
        max_rounds = 0 if "no_revision" in self.ab else min(self.s.max_revisions, 2)
        n = {"verified": 0, "errors": 0, "rounds": 0, "attempts": 0, "revised_ok": 0,
             "revise_errors": 0, "not_started": 0}  # fmt: skip
        if pending:
            self._stage(st, "verification", "running")
        try:
            for rnd in range(max_rounds + 1):
                if not pending:
                    break
                pending = await self._round(prompt, plan, st, pending, rnd, max_rounds, n)
        except BaseException:
            # a stop on its way out: the running stage is reported failed by _stages; if no
            # revision was running, the attempts that did finish are summarised here
            if st.stages.get("revision", {}).get("status") != "running":
                self._settle_revision(st, n)
            raise
        self._settle_revision(st, n)
        self._settle_stages(st, n)
        self._propagate(st)

    def _settle_revision(self, st: TeamState, n: dict[str, int]) -> None:
        extra = {"not_started_for_budget": n["not_started"]} if n["not_started"] else {}
        if n["attempts"]:
            status = _rollup(n["attempts"], n["revise_errors"])
            self._stage(st, "revision", "partial" if extra and status == "completed" else status,
                        attempts=n["attempts"], revised=n["revised_ok"],
                        errors=n["revise_errors"], **extra)  # fmt: skip
        elif extra:  # claims needed revision but the budget could not pay for any
            self._stage(st, "revision", "partial", attempts=0, **extra,
                        reason="request budget reserved for final writing")  # fmt: skip

    def _settle_stages(self, st: TeamState, n: dict[str, int]) -> None:
        if "no_verification" in self.ab:
            self._stage(st, "verification", "skipped", reason="ablated: no_verification")
        elif not n["verified"]:
            self._stage(st, "verification", "skipped", reason="no claims to verify")
        else:
            self._stage(st, "verification", _rollup(n["verified"], n["errors"]),
                        claims=n["verified"], errors=n["errors"], rounds=n["rounds"])  # fmt: skip
        if "no_consistency" in self.ab:
            self._stage(st, "consistency", "skipped", reason="ablated: no_consistency")
        elif all(r["status"] == "skipped" for r in st.consistency_runs):
            self._stage(st, "consistency", "skipped", reason="fewer than 2 live claims")
        if not n["attempts"] and not n["not_started"]:
            why = "ablated: no_revision" if "no_revision" in self.ab else "no claim needed revision"
            self._stage(st, "revision", "skipped", reason=why)

    async def _round(
        self,
        prompt: str,
        plan: Plan,
        st: TeamState,
        pending: list[str],
        rnd: int,
        max_rounds: int,
        n: dict[str, int],
    ) -> list[str]:
        """One verification round. Returns the claim ids pending for the next round."""
        n["rounds"] += 1
        self._stage(st, "verification", "running")
        recs = [st.records[cid] for cid in pending]
        short = None
        if "no_verification" not in self.ab:
            # verify only what the budget can also carry through the round's consistency check
            # (with its JSON re-asks); verifying more would decide nothing
            cons = 0 if "no_consistency" in self.ab else self.r.max_retries + 1
            k = max(0, (self.r.work_left() - cons) // 3)
            if k < len(recs):
                for rec in recs[k:]:
                    rec.log("verify", outcome="not_run",
                            reason="request budget reserved for consistency and final writing")  # fmt: skip
                short = BudgetExceeded(
                    f"request-attempt budget of {self.r.max_calls} cannot verify "
                    f"{len(recs) - k} more claim(s) and keep the finalization reserve"
                )
                recs = recs[:k]
        results = await asyncio.gather(
            *(self._verify_safe(prompt, plan, r) for r in recs), return_exceptions=True
        )
        stop = next((r for r in results if isinstance(r, BaseException)), None)
        if stop is not None and not isinstance(stop, BudgetExceeded):
            raise stop
        stop = stop or short
        done = [(rec, res) for rec, res in zip(recs, results, strict=True)
                if not isinstance(res, BaseException)]  # fmt: skip
        n["verified"] += len(done)
        n["errors"] += sum(res["reason"] == "verification error" for _, res in done)
        for rec, res in zip(recs, results, strict=True):
            if isinstance(res, BaseException):
                rec.log("verify", outcome="not_run", reason=str(res))
        if not done:
            if stop is not None:
                raise stop
            return []
        # consistency covers the round's finished claims; a stop here decides none of them
        conflicted = await self._consistency(st, {rec.claim.id for rec, _ in done}, rnd)
        to_revise: list[tuple[ClaimRecord, str, dict[str, Any]]] = []
        for rec, res in done:
            status, reason = decide(
                rec.claim, res["verdict"], res["basis"], res["numeric"], rec.claim.id in conflicted
            )
            if status == "revise" and res["numeric"] == "fail":
                reason = res["numeric_detail"]
            refuted = res["numeric"] == "fail" or res["verdict"] == "disagree"
            if status == "assumption" and rec.revisions and refuted:
                # relabelling a refuted claim "Assumption:" must not get it written anyway (an
                # original explicit assumption is never sent to revision: docs/decisions.md)
                status = "revise"
                reason = "revised into an assumption that the independent check still contradicts"
            rec.log("decision", round=rnd, status=status, reason=reason)
            if status != "revise":
                rec.status = status
            elif rnd >= max_rounds or stop is not None:
                rec.status = "rejected"
                why = "revision limit reached" if rnd >= max_rounds else "team stopped"
                rec.log("decision", round=rnd, status="rejected", reason=f"{why}: {reason}")
            else:
                to_revise.append((rec, reason, res))
        self.emit("decide", round=rnd, revise=len(to_revise))
        if stop is not None:
            raise stop
        # do not start a revision whose fresh verification the work budget cannot pay for:
        # revision + question writer + blind verifier + comparer, 3 more for every accepted
        # dependant it sends back for re-verification, and one consistency check per round
        left, affordable = self.r.work_left() - 1, 0
        for rec, _, _ in to_revise:
            need = 4 + 3 * len(self._dependants(st, {rec.claim.id}))
            if need > left:
                break
            left -= need
            affordable += 1
        for rec, reason, _ in to_revise[affordable:]:
            rec.status = "rejected"
            n["not_started"] += 1
            rec.log("decision", round=rnd, status="rejected",
                    reason=f"revision not started: request budget reserved ({reason})")  # fmt: skip
        if to_revise[affordable:]:
            st.warnings.append(
                f"{len(to_revise) - affordable} revision(s) not started: the "
                "request budget left could not pay for their fresh verification"
            )
        to_revise = to_revise[:affordable]
        if not to_revise:
            return []
        self._stage(st, "revision", "running")
        revised = await asyncio.gather(
            *(self._revise(prompt, plan, st, rec, why, res) for rec, why, res in to_revise),
            return_exceptions=True,
        )
        nxt: list[str] = []
        for (rec, _, _), outcome in zip(to_revise, revised, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, BudgetExceeded):
                    raise outcome
                stop = stop or outcome
                rec.status = "rejected"  # its revision never ran: the disputed text stands refuted
                rec.log(
                    "decision", round=rnd, status="rejected", reason=f"revision not run: {outcome}"
                )
                continue
            n["attempts"] += 1
            if outcome == "ok":
                n["revised_ok"] += 1
                nxt.append(rec.claim.id)
                continue
            n["revise_errors"] += outcome == "error"
            rec.status = "rejected"
            reason = "withdrawn by its author" if outcome == "withdrawn" else "revision failed"
            rec.log("decision", round=rnd, status="rejected", reason=reason)
        self._settle_revision(st, n)  # this round's revisions are done: a later stop keeps it
        if stop is not None:
            raise stop
        # a revised claim's accepted dependants (direct or not) were judged against its old
        # text: re-verify them
        for cid in self._dependants(st, set(nxt)):
            other = st.records[cid]
            other.status = "pending"
            other.log("decision", round=rnd, status="pending",
                      reason="a claim it depends on was revised; verified again")  # fmt: skip
            nxt.append(cid)
        return list(dict.fromkeys(nxt))

    @staticmethod
    def _dependants(st: TeamState, changed: set[str]) -> list[str]:
        """Accepted claims that depend, directly or through other accepted claims, on `changed`."""
        out: list[str] = []
        frontier = set(changed)
        while frontier:
            found = [k for k, r in st.records.items() if r.status == "accepted" and k not in out
                     and k not in changed and frontier & set(r.claim.evidence.depends_on)]  # fmt: skip
            out += found
            frontier = set(found)
        return out

    def _author(self, rec: ClaimRecord) -> str:
        return "generalist" if rec.origin == "baseline" else rec.claim.task_id

    def _feedback(
        self, plan: Plan, st: TeamState, rec: ClaimRecord, reason: str, res: dict[str, Any]
    ) -> dict[str, Any]:
        """What the author needs to repair a claim, available only after blind verification:
        the neutral question, the independent answer with its basis and confidence, the
        comparer's verdict, the numeric check, conflicts naming the claim and the author's task."""
        task = next((t for t in plan.tasks if t.id == rec.claim.task_id), None)
        blind = res.get("blind_answer") or {}
        return {
            "decision_reason": reason,
            "author": self._author(rec),
            "author_task": {"id": task.id, "goal": task.goal} if task else None,
            "also_asserted_by": [m["task_id"] for m in rec.merged_from],
            "verification_question": res.get("question"),
            "independent_answer": {k: blind.get(k) for k in ("answer", "basis", "confidence")}
            if blind else None,
            "comparer": {"verdict": res.get("verdict"), "reason": res.get("reason")},
            "numeric_check": {"status": res.get("numeric"), "detail": res.get("numeric_detail")},
            "conflicts": [c for c in st.conflicts if rec.claim.id in (c.get("claims") or [])],
            "dependency_claims": [
                {"id": d, "text": st.records[d].claim.text, "status": st.records[d].status}
                for d in rec.claim.evidence.depends_on if d in st.records
            ],
        }  # fmt: skip

    async def _revise(
        self,
        prompt: str,
        plan: Plan,
        st: TeamState,
        rec: ClaimRecord,
        reason: str,
        res: dict[str, Any],
    ) -> str:  # 'ok' | 'invalid' | 'withdrawn' | 'error'
        """Back to the claim's author (its specialist task, or the generalist for draft claims):
        the revision_worker repairs it on the author's behalf, given the verification feedback.
        The result returns to `pending` and is verified blind again; it never skips the ledger."""
        old = rec.claim
        feedback = self._feedback(plan, st, rec, reason, res)
        log = {"author": feedback["author"], "revised_by": "revision_worker", "feedback": feedback}
        try:
            new = await self.r.json(
                "revision_worker",
                {
                    "prompt": wrap_data(prompt),
                    "claim_json": claim_view(old),
                    "problem": feedback,
                },
                RevisionOutput,
            )
        except ProviderError as e:
            rec.log("revision", outcome="error", reason=str(e), **log)
            return "error"
        if not new.claims:
            rec.log("revision", outcome="withdrawn", **log)
            return "withdrawn"
        item, notes = repair_claim({**new.claims[0], "id": old.id, "task_id": old.task_id})
        try:
            new = Claim.model_validate(item)
        except ValidationError as e:
            rec.log("revision", outcome="invalid", reason=str(e).splitlines()[0], **log)
            return "invalid"
        if notes:
            rec.log("revision", repaired=notes)
        if normalise(new.text) == normalise(old.text):
            rec.log("revision", outcome="invalid", reason="text unchanged", **log)
            return "invalid"
        new.evidence.depends_on = [
            d for d in new.evidence.depends_on if d in old.evidence.depends_on
        ]
        if self._state is not None:
            self._link_sources(new, rec.origin, self._state)
        rec.revisions += 1
        if feedback.get("independent_answer"):  # this revision saw a blind verifier's answer
            rec.reviser_saw_verifier_answer = True
        rec.claim = new
        rec.versions.append(new.model_copy(deep=True))
        rec.status = "pending"
        rec.log("revision", outcome="ok", round=rec.revisions, text=new.text, **log)
        return "ok"

    def _propagate(self, st: TeamState) -> None:
        """Accepted (or assumption) claims cannot rest on weaker premises: a claim that depends
        on a rejected or missing claim is rejected; one that depends on an undecided (pending)
        claim becomes undecided and is not written; an accepted claim that depends on an
        assumption becomes an assumption. Repeated until nothing changes."""
        changed = True
        while changed:
            changed = False
            for rec in st.records.values():
                if rec.status not in ("accepted", "assumption"):
                    continue
                deps = rec.claim.evidence.depends_on
                gone = [
                    d for d in deps if d not in st.records or st.records[d].status == "rejected"
                ]
                open_ = [d for d in deps if d in st.records and st.records[d].status == "pending"]
                assumed = [d for d in deps if d in st.records
                           and st.records[d].status == "assumption"]  # fmt: skip
                if gone:
                    new, why = "rejected", f"depends on rejected claim(s) {gone}"
                elif open_:
                    new, why = "pending", f"depends on undecided claim(s) {open_}"
                elif assumed and rec.status == "accepted":
                    new, why = "assumption", f"depends on assumption claim(s) {assumed}"
                else:
                    continue
                rec.status = new
                rec.log("decision", status=new, reason=why)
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
                st.warnings.append(f"leak checker failed; all written sentences withheld: {e}")
                self._stage(st, "leak_check", "failed", error=str(e),
                            recovery="all written sentences withheld")  # fmt: skip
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
            "outcome": {"team": "unavailable", "reason": error or "the job did not finish"},
            "final_answer": None,
            "final_text": "No verified answer: the job did not finish. baseline_answer is the "
            "unverified generalist draft and writer_output is unchecked writer text; neither is "
            "an answer. claim_trail shows what had been decided.",
            "plan": st.plan,
            "baseline_answer": self._baseline or None,
            "removed_sentences": st.removed_sentences,
            **self._trail(st, error),
        }

    def _verifier_identity(
        self, rec: ClaimRecord, call: dict[str, Any], variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Who checked this claim, on which model, and what that check could and could not see.
        Separate calls are not evidence of independent reasoning: `same_model_as_author` says
        whether the verifier ran the authors' model, and `prior_answer_reached_reviser` whether
        an earlier verifier answer was shown to the revision that produced this text (L8)."""
        # requested and reported model, usage and timing are on the call record in
        # usage.call_log with this logical_call_id
        verifier_cfg = self.r.overrides.get("blind_verifier", (None, self.r.cfg))[1]
        return {
            "call": call.get("logical_call_id"),
            # by the model the reply named, each side under its own endpoint's naming rules;
            # None when the reply named none or the two names cannot be compared reliably
            "same_model_as_author": same_model(self.r.cfg, verifier_cfg,
                                               call.get("response_model")),
            "prior_answer_reached_reviser": rec.reviser_saw_verifier_answer,
        }  # fmt: skip

    def usage_report(self) -> dict[str, Any]:
        u = self.r.usage.report()
        u["model"] = self.r.cfg.model
        u["provider"] = self.r.cfg.provider
        u["estimated_cost_usd"] = self.r.cost_usd()
        u.update(self.r.reported_cost())  # provider-reported; complete or explicitly not
        # attempts cancelled in flight (the work deadline) have no call record: their usage and
        # cost are unknown, so no total may claim to be complete
        recorded = sum(c.get("request_attempts") or 0 for c in u["call_log"])
        if (missing := u["provider_request_attempts"] - recorded) > 0:
            u.update(unrecorded_attempts=missing, estimated_cost_usd=None,
                     reported_cost_usd=None, reported_cost_complete=False)  # fmt: skip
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
                "merged_from": r.merged_from,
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
            "gap_routing": st.gap_routing,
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
