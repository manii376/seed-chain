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
    """revision_worker returns {"claims": [CLAIM]} with exactly one claim. The item is repaired,
    given the original id/task by Python, and validated against CLAIM in the pipeline."""

    claims: list[dict[str, Any]] = Field(min_length=1, max_length=1)


class PairwiseVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    winner: Literal["A", "B", "tie"]
    reason: str


class ClaimRecord(BaseModel):
    """Full history of one claim through the pipeline (returned in the trail)."""

    claim: Claim
    origin: Literal["baseline", "specialist"]
    status: Status = "pending"
    versions: list[Claim] = Field(default_factory=list)
    events: list[dict[str, Any]] = Field(default_factory=list)
    revisions: int = 0

    def log(self, stage: str, **data: Any) -> None:
        self.events.append({"stage": stage, **data})


class Usage(BaseModel):
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    by_agent: dict[str, int] = Field(default_factory=dict)


class TeamState(BaseModel):
    """Per-job mutable state. One instance per job: no state is shared between jobs."""

    records: dict[str, ClaimRecord] = Field(default_factory=dict)
    gaps: list[Gap] = Field(default_factory=list)
    open_gaps: list[Gap] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
