"""Runtime prompt loading and single-pass template rendering."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts" / "runtime"
PROMPT_NAMES = (
    "lead_planner",
    "generalist_answer",
    "claim_extractor",
    "specialist_worker",
    "gap_answerer",
    "question_writer",
    "blind_verifier",
    "comparer",
    "consistency_checker",
    "revision_worker",
    "closed_book_writer",
    "leak_checker",
    "unsupported_claim_judge",
    "pairwise_judge",
)
_VAR = re.compile(r"\{\{(\w+)\}\}")


@dataclass(frozen=True)
class RuntimePrompt:
    name: str
    purpose: str
    temperature: float
    system: str
    user_template: str
    output_contract: str
    failure_modes: list[str] = field(default_factory=list)
    test_cases: list[dict[str, Any]] = field(default_factory=list)

    @property
    def variables(self) -> set[str]:
        return set(_VAR.findall(self.user_template))

    def render(self, variables: dict[str, str]) -> str:
        missing = self.variables - variables.keys()
        if missing:
            raise KeyError(f"{self.name}: missing template variables {sorted(missing)}")
        # Single pass: values containing {{x}} are never re-expanded.
        return _VAR.sub(lambda m: neutralise(variables[m.group(1)]), self.user_template)


@cache
def load_prompt(name: str, directory: Path = PROMPT_DIR) -> RuntimePrompt:
    if name not in PROMPT_NAMES:
        raise KeyError(f"unknown prompt {name!r}")
    data = tomllib.loads((directory / f"{name}.toml").read_text(encoding="utf-8"))
    return RuntimePrompt(
        name=data["name"],
        purpose=data["purpose"],
        temperature=float(data["temperature"]),
        system=data["system"],
        user_template=data["user_template"],
        output_contract=data["output_contract"],
        failure_modes=list(data.get("failure_modes", [])),
        test_cases=list(data.get("test_cases", [])),
    )


_TAG = re.compile(r"<\s*/?\s*data\b[^>]*>", re.IGNORECASE)


def neutralise(text: object) -> str:
    """Remove anything that could open or close a <data> block. Applied to EVERY template value."""
    return _TAG.sub("[tag removed]", str(text))


def wrap_data(text: str) -> str:
    """Mark a value as untrusted data. Templates already place values inside <data> blocks, so this
    only neutralises embedded tags (render() does too; this keeps call sites explicit)."""
    return neutralise(text)
