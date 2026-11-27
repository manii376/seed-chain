"""The shared final-answer contract (prompts/shared/answer_format.md) and what the judge sees.

Every answering role gets the same instruction text (injected into its system prompt). For
judging, every arm's answer is rendered into the same two-part layout. Rendering only moves text
between headings and drops claim-id tags: no sentence is reworded, dropped or added, apart from
the literal "None stated." when an answer lists no assumptions or caveats.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

FORMAT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "shared" / "answer_format.md"
INSTRUCTION = FORMAT_PATH.read_text(encoding="utf-8").strip()
VERSION = "answer-format-v1-" + hashlib.sha256(INSTRUCTION.encode("utf-8")).hexdigest()[:12]
ANSWER_HEAD = "Answer:"
CAVEATS_HEAD = "Assumptions and caveats:"
NONE_STATED = "None stated."

_CLAIM_TAG = re.compile(r"\s*\[(?:C\d+|S\d+)(?:\s*,\s*(?:C\d+|S\d+))*\]")
_HEADS = r"answer|assumptions(?:\s*(?:and|&)\s*caveats)?|caveats"
# a heading ends in a colon ("Answer:", "**Assumptions:** none") or is alone on its line ("## Answer")
_HEAD = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*:\s*(?:\*\*)?\s*", re.IGNORECASE)
_HEAD_ALONE = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*$", re.IGNORECASE)


def layout(answer: str, caveats: list[str]) -> str:
    items = [c.strip() for c in caveats if c.strip()] or [NONE_STATED]
    return f"{ANSWER_HEAD}\n{answer.strip()}\n\n{CAVEATS_HEAD}\n" + "\n".join(
        f"- {c.lstrip('-* ').strip()}" for c in items
    )


def strip_tags(text: str) -> str:
    """Remove claim/source id tags such as [C1] or [C2, S1]; nothing else changes."""
    return _CLAIM_TAG.sub("", text)


def from_final_answer(final_answer: dict[str, Any]) -> str:
    """The team writer's JSON answer in the shared layout (claim ids dropped, wording kept)."""
    answer = " ".join(strip_tags(s["sentence"]).strip() for s in final_answer["answer"])
    caveats = [strip_tags(s["sentence"]) for s in final_answer.get("assumptions_section") or []]
    return layout(answer, caveats)


def normalise(text: str) -> tuple[str, bool]:
    """A free-text answer in the shared layout. Returns (text, conformed): conformed is True when
    the answer already used the two headings. Otherwise every line is kept, in order, under
    "Answer:", and only a trailing "Assumptions:"-style block (if any) moves under the second
    heading, so no content is lost or invented."""
    lines = strip_tags(text or "").strip().splitlines()
    answer: list[str] = []
    caveats: list[str] = []
    target = answer
    seen_answer = seen_caveats = False
    for line in lines:
        m = _HEAD.match(line) or _HEAD_ALONE.match(line)
        if m:
            rest = line[m.end() :].strip()
            if m.group(1).lower() == "answer":
                target, seen_answer = answer, True
            else:
                target, seen_caveats = caveats, True
            if rest:  # "Assumptions: none." -> "none." (filtered below), or inline content
                target.append(rest)
            continue
        target.append(line)
    body = "\n".join(answer).strip()
    items = [c for c in (x.strip() for x in caveats) if c and c.lstrip("-* ").rstrip(".").lower()
             not in ("none", "none stated")]  # fmt: skip
    return layout(body, items), seen_answer and seen_caveats


def sentences(judge_text: str) -> list[str]:
    """Sentences of a shared-layout answer, headings excluded (for the unsupported-claim judge)."""
    out = []
    for line in judge_text.splitlines():
        line = line.strip().lstrip("-* ").strip()
        if not line or line in (ANSWER_HEAD, CAVEATS_HEAD, NONE_STATED):
            continue
        out += [p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()]
    return out
