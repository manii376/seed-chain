"""Internal (non-contract) types: list wrappers around contract objects, claim history, usage."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from seed_chain.contracts import Claim, Gap, Message

Status = Literal["accepted", "rejected", "assumption", "revise", "pending"]


class Wrapper(BaseModel):
    """Containers that hold lists of contract objects. Items are validated one by one by the
    pipeline (a single bad claim is dropped, not the whole batch), so raw dicts are kept here."""

    model_config = ConfigDict(extra="forbid")


class ClaimList(Wrapper):
    claims: list[dict[str, Any]]


class SpecialistOutput(Wrapper):
    claims: list[dict[str, Any]] = Field(default_factory=list)
    gaps: list[dict[str, Any]] = Field(default_factory=list)
    messages: list[dict[str, Any]] = Field(default_factory=list)


class RevisionOutput(Wrapper):
    """revision_worker returns {"claims": [CLAIM]} with exactly one claim, or {"claims": []} to
    withdraw a claim its author cannot establish. The item is repaired, given the original id/task
    by Python, and validated against CLAIM in the pipeline."""

    claims: list[dict[str, Any]] = Field(max_length=1)


class PairwiseVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    winner: Literal["1", "2", "tie"]  # neutral labels: A, B and C already name experiment arms
    reason: str


class SelectorVerdict(BaseModel):
    """Arm C's self-consistency choice: a candidate number, never new text."""

    model_config = ConfigDict(extra="forbid")
    selected: int
    reason: str


class ClaimRecord(BaseModel):
    """Full history of one claim through the pipeline (returned in the trail)."""

    claim: Claim
    origin: Literal["baseline", "specialist"]
    status: Status = "pending"
    versions: list[Claim] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    revisions: int = 0
    # conservative deduplication: identical claims from other agents that share this record's
    # verification, each with its own origin, task and evidence as submitted
    merged_from: list[dict[str, Any]] = Field(default_factory=list)
    # set once a revision of this claim was shown an earlier blind verifier's answer (L8)
    reviser_saw_verifier_answer: bool = False

    def log(self, stage: str, **data: Any) -> None:
        self.events.append({"stage": stage, **data})

    def events_of(self, stage: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("stage") == stage]


class Usage(BaseModel):
    """Token totals are sums of what the provider reported. When `calls_without_usage` > 0 some
    calls reported no counts, so the totals are lower bounds, not measurements."""

    calls: int = 0  # logical calls (one per prompt sent; JSON re-asks included)
    provider_request_attempts: int = 0  # outbound model HTTP attempts: what the job cap counts
    prompt_tokens: int = 0
    completion_tokens: int = 0
    by_agent: dict[str, int] = Field(default_factory=dict)
    calls_without_usage: int = 0
    failed_calls: int = 0  # provider errors + replies that failed JSON validation
    call_log: list[dict[str, Any]] = Field(default_factory=list)  # one record per provider call

    def per_agent(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for c in self.call_log:
            a = out.setdefault(
                c["agent"],
                {"calls": 0, "ok": 0, "invalid_json": 0, "provider_error": 0, "json_retries": 0,
                 "transport_retries": 0, "prompt_tokens": 0, "completion_tokens": 0,
                 "calls_without_usage": 0, "latency_s": 0.0},
            )  # fmt: skip
            a["calls"] += 1
            a[c["outcome"]] = a.get(c["outcome"], 0) + 1
            a["json_retries"] += c["attempt"] > 1
            a["transport_retries"] += max(0, (c.get("transport_attempts") or 1) - 1)
            if c["total_tokens"] is None:
                a["calls_without_usage"] += 1
            else:
                a["prompt_tokens"] += c["prompt_tokens"]
                a["completion_tokens"] += c["completion_tokens"]
            a["latency_s"] = round(a["latency_s"] + c["latency_s"], 3)
        return out

    def report(self) -> dict[str, Any]:
        return {**self.model_dump(), "per_agent": self.per_agent()}


class TeamState(BaseModel):
    """Per-job mutable state. One instance per job: no state is shared between jobs."""

    records: dict[str, ClaimRecord] = Field(default_factory=dict)
    gaps: list[Gap] = Field(default_factory=list)
    open_gaps: list[Gap] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # observability: stage status and the raw (validated, pre-filter) output of each stage
    stages: dict[str, dict[str, Any]] = Field(default_factory=dict)
    planner_output: dict[str, Any] | None = None
    extractor_output: dict[str, Any] | None = None
    specialist_runs: list[dict[str, Any]] = Field(default_factory=list)
    consistency_runs: list[dict[str, Any]] = Field(default_factory=list)
    writer_output: dict[str, Any] | None = None
    leak_check: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None  # the validated plan the team executed
    removed_sentences: list[dict[str, Any]] = Field(default_factory=list)
    # every routed ask/GAP: who asked, the addressed recipient, who actually produced the answer
    gap_routing: list[dict[str, Any]] = Field(default_factory=list)
    # why the team stopped before finishing (budget, provider failure, deadline); None if it did not
    stopped: dict[str, Any] | None = None
    # provenance: search results as returned (S1, S2...) and the claims citing them
    sources: list[dict[str, Any]] = Field(default_factory=list)
    claim_sources: dict[str, list[str]] = Field(default_factory=dict)
