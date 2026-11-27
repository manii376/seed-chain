"""Runtime prompt loading and single-pass template rendering.

Every template value is JSON-encoded exactly once (schema rule G): strings render with quotes and
escaped quotes/newlines, lists and dicts render as JSON. Callers pass native Python values, never
pre-serialised JSON, so nothing is double-encoded.
"""

from __future__ import annotations

import json
import re
import tomllib
import unicodedata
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
    "self_consistency_selector",
)
SHARED_FORMAT_TOKEN = "{{ANSWER_FORMAT}}"  # noqa: S105 - a template marker, not a secret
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

    def render(self, variables: dict[str, Any]) -> str:
        missing = self.variables - variables.keys()
        if missing:
            raise KeyError(f"{self.name}: missing template variables {sorted(missing)}")
        # Single pass: values containing {{x}} are never re-expanded.
        return _VAR.sub(lambda m: encode(variables[m.group(1)]), self.user_template)


@cache
def load_prompt(name: str, directory: Path = PROMPT_DIR) -> RuntimePrompt:
    if name not in PROMPT_NAMES:
        raise KeyError(f"unknown prompt {name!r}")
    data = tomllib.loads((directory / f"{name}.toml").read_text(encoding="utf-8"))
    return RuntimePrompt(
        name=data["name"],
        purpose=data["purpose"],
        temperature=float(data["temperature"]),
        system=_inject_format(data["system"]),
        user_template=data["user_template"],
        output_contract=data["output_contract"],
        failure_modes=list(data.get("failure_modes", [])),
        test_cases=[
            {**t, "inputs": json.loads(t["inputs_json"])} if "inputs_json" in t else t
            for t in data.get("test_cases", [])
        ],
    )


def _inject_format(system: str) -> str:
    if SHARED_FORMAT_TOKEN not in system:
        return system
    from seed_chain.answer_format import INSTRUCTION  # one source for prompts and the normaliser

    return system.replace(SHARED_FORMAT_TOKEN, INSTRUCTION)


_TAG = re.compile(r"<\s*/?\s*data\b[^>]*>", re.IGNORECASE)


def neutralise(text: object) -> str:
    """Remove anything that could open or close a <data> block. Applied to EVERY template value."""
    return _TAG.sub("[tag removed]", str(text))


_LOOKALIKE = str.maketrans({"＜": "<", "＞": ">", "﹤": "<", "﹥": ">"})


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        # look for tags hidden by invisible format chars or look-alike brackets; text without a
        # hidden tag is returned unchanged
        visible = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")
        visible = visible.translate(_LOOKALIKE)
        return neutralise(visible) if _TAG.search(visible) else value
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(v) for v in value]
    return value


def encode(value: Any) -> str:
    """JSON-encode a template value once. <data> tags are neutralised in every string leaf before
    encoding (escapes like \n inside a tag would otherwise hide it) and again after."""
    return neutralise(json.dumps(_clean(value), ensure_ascii=False))


def wrap_data(text: str) -> str:
    """Mark a value as untrusted data. Templates already place values inside <data> blocks, so this
    only neutralises embedded tags (render() does too; this keeps call sites explicit)."""
    return neutralise(text)
