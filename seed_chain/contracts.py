"""Fixed competition data contracts. Field names and enum values are specification: do not change.

All models forbid extra fields. Optional `evidence.expression` and `evidence.depends_on` accept
omission or null (expression -> None, depends_on -> []).

Schema rules (prompt-schema-update): expressions use only digits, ".", + - * / **, parentheses
and spaces; kind "assumption" requires evidence type "assumption"; calculation claims are kind
"number".
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from seed_chain.arithmetic import valid_expression

TaskId = Field(pattern=r"^T\d+$")
ClaimId = Field(pattern=r"^C\d+$")
EXPRESSION = re.compile(r"[0-9.+\-*/() ]+")  # character set; full rule: valid_expression

Tool = Literal["search", "calculator", "none"]
Kind = Literal["fact", "number", "decision", "recommendation", "assumption"]
EvidenceType = Literal["given", "source", "calculation", "derivation", "knowledge", "assumption"]
Route = Literal["peer", "tool", "lead"]
MessageType = Literal["ask", "answer", "decision", "conflict"]
AnswerType = Literal["number", "yes_no", "short_text"]
Basis = Literal["given", "source", "calculation", "knowledge", "reasoning", "unknown"]
Confidence = Literal["high", "medium", "low"]
Verdict = Literal["agree", "disagree", "unverifiable"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Task(Contract):
    id: str = TaskId
    goal: str = Field(min_length=1)
    inputs: list[str]
    output: str
    depends_on: list[str]
    tools: list[Tool]


class Plan(Contract):
    understanding: str
    constraints: list[str]
    tasks: list[Task] = Field(min_length=1)
    parallelisable: bool
    notes: str

    @model_validator(mode="after")
    def _ids_unique_and_deps_known(self) -> Plan:
        ids = [t.id for t in self.tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate task ids")
        for t in self.tasks:
            unknown = set(t.depends_on) - set(ids)
            if unknown or t.id in t.depends_on:
                raise ValueError(f"task {t.id} has invalid depends_on {sorted(unknown) or t.id}")
        return self


class Evidence(Contract):
    type: EvidenceType
    detail: str
    expression: str | None = None
    depends_on: list[str] = Field(default_factory=list)

    @field_validator("depends_on", mode="before")
    @classmethod
    def _null_deps(cls, v: object) -> object:
        return [] if v is None else v

    @model_validator(mode="after")
    def _expression_only_for_calculation(self) -> Evidence:
        if self.type != "calculation" and self.expression not in (None, ""):
            raise ValueError("expression is only allowed for calculation evidence")
        if self.expression == "":
            self.expression = None
        if self.expression is not None and not valid_expression(self.expression):
            raise ValueError(
                "expression may contain only digits, '.', + - * / **, parentheses and spaces"
            )
        return self


class Claim(Contract):
    id: str = ClaimId
    task_id: str = TaskId
    text: str = Field(min_length=1, max_length=2000)
    kind: Kind
    evidence: Evidence

    @model_validator(mode="after")
    def _kind_matches_evidence(self) -> Claim:
        if self.kind == "assumption" and self.evidence.type != "assumption":
            raise ValueError("kind 'assumption' requires evidence type 'assumption'")
        if self.evidence.type == "calculation" and self.kind != "number":
            raise ValueError("a calculation claim is a numerical statement: kind must be 'number'")
        return self


class Gap(Contract):
    id: str = Field(pattern=r"^G\d+$")
    asked_by: str = TaskId
    question: str = Field(min_length=1)
    why_needed: str
    route: Route


class Message(Contract):
    from_: str = Field(alias="from", pattern=r"^(T\d+|lead)$")
    to: str = Field(pattern=r"^(T\d+|lead|all)$")
    type: MessageType
    body: str


class VerificationQuestion(Contract):
    claim_id: str = ClaimId
    question: str = Field(min_length=1)
    answer_type: AnswerType


class BlindVerification(Contract):
    claim_id: str = ClaimId
    answer: str
    basis: Basis
    confidence: Confidence

    @model_validator(mode="after")
    def _unknown_is_consistent(self) -> BlindVerification:
        unknown = self.answer.strip().strip(".").lower() == "unknown"
        if (unknown or self.basis == "unknown") and not (
            unknown and self.basis == "unknown" and self.confidence == "low"
        ):
            raise ValueError(
                'an unknown answer must be answer "unknown", basis unknown, confidence low'
            )
        return self


class Comparison(Contract):
    claim_id: str = ClaimId
    verdict: Verdict
    reason: str


class Conflict(Contract):
    claims: list[str] = Field(min_length=1)
    reason: str


class ConsistencyReport(Contract):
    conflicts: list[Conflict]


class Sentence(Contract):
    sentence: str = Field(min_length=1)
    claims: list[str]


class FinalAnswer(Contract):
    answer: list[Sentence]
    assumptions_section: list[Sentence]


class LeakResult(Contract):
    index: int = Field(ge=0)
    supported: bool
    reason: str


class LeakReport(Contract):
    results: list[LeakResult]
