"""The shared final-answer contract (prompts/shared/answer_format.md) and what the judge sees.

Every answering role gets the same instruction text (injected into its system prompt). For
judging, every arm's answer is rendered into the same two-part layout. Rendering only moves text
between headings and drops claim-id tags: no sentence is reworded, dropped or added, apart from
the literal "None stated." when an answer lists no assumptions or caveats.

Structure is preserved in every arm: free-text answers keep every line (headings, lists, tables,
paragraphs) as written, and the team writer's JSON entries are joined by `join_blocks`, which
keeps list items and table rows on their own lines and headings and paragraphs apart instead of
running everything into one paragraph. The arm's original answer is stored separately.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

FORMAT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "shared" / "answer_format.md"
INSTRUCTION = FORMAT_PATH.read_text(encoding="utf-8").strip()
VERSION = "answer-format-v2-" + hashlib.sha256(INSTRUCTION.encode("utf-8")).hexdigest()[:12]
JOIN_VERSION = "join-blocks-v3"  # code fences, horizontal rules, lettered lists
LAYOUT_VERSION = "layout-v3"  # bullet-only marker stripping; nesting kept; code-aware
JUDGE_INPUT_VERSION = "claim-judge-input-v1"  # prose only: fenced code is not a factual claim
ANSWER_HEAD = "Answer:"
CAVEATS_HEAD = "Assumptions and caveats:"
NONE_STATED = "None stated."

_CLAIM_TAG = re.compile(r"[ \t]*\[(?:C\d+|S\d+)(?:\s*,\s*(?:C\d+|S\d+))*\]")
_HEADS = r"answer|assumptions(?:\s*(?:and|&)\s*caveats)?|caveats"
# a heading ends in a colon ("Answer:", "**Assumptions:** none") or is alone on its line ("## Answer")
_HEAD = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*:\s*(?:\*\*)?\s*", re.IGNORECASE)
_HEAD_ALONE = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*$", re.IGNORECASE)
_HEADING = re.compile(r"^#{1,6}\s")
# heading, list item, numbered or lettered item, table row, quote
_BLOCK = re.compile(r"^(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|[a-z][.)]\s|\||>)")
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_RULE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")  # a horizontal rule
_TABLE_RULE = re.compile(r"^\|?\s*:?-{3,}")
_NUMBERED = re.compile(r"^\d+[.)]\s+")
# a single list marker followed by whitespace; never the "**" of bold text
_BULLET = re.compile(r"^[-*+]\s+")
# a line that is only bold (or underscore-bold) text, optionally ending in a colon: a label
_BOLD_LINE = re.compile(r"^(\*\*|__)(?=\S).*?\S\1:?$")


def _fence_lines(text: str) -> int:
    return sum(1 for line in text.splitlines() if _FENCE.match(line))


def join_blocks(parts: list[str], tags: list[str] | None = None) -> str:
    """Join writer entries deterministically without losing structure. An entry that starts
    with a Markdown block marker (heading, list item, lettered item, table row, quote) or spans
    several lines is a block: consecutive blocks are joined by a newline; headings, bold-only
    label lines (`**Steps**`) and horizontal rules (`---`) get a blank line on both sides; prose
    next to a block starts a new paragraph; consecutive prose sentences share a paragraph. An
    entry that starts with a newline starts a new paragraph. Leading indentation of a block (a
    nested list item) is kept.

    Fenced code (``` or ~~~) is kept verbatim, line by line, also when a block arrives split
    across entries: entries inside an open fence are joined by single newlines and never
    stripped or merged into prose. An unclosed fence is left as written (nothing is invented).

    `tags` (one per entry, e.g. claim ids) are appended after each entry, except inside code:
    tags of code entries are placed on their own line after the closing fence, so code is never
    altered. No text changes."""
    out, prev, in_code, held = "", None, False, []
    for i, raw in enumerate(parts):
        tag = (tags or [""] * len(parts))[i]
        stripped = raw.strip()
        if not stripped:
            continue
        starts_in_code, fences = in_code, _fence_lines(raw)
        if starts_in_code or fences:
            kind, t = "code", raw.strip("\r\n").rstrip()  # verbatim, indentation kept
        elif _HEADING.match(stripped) or _BOLD_LINE.match(stripped) or _RULE.match(stripped):
            kind, t = "heading", stripped
        elif _BLOCK.match(stripped) or "\n" in stripped:
            kind, t = "block", raw.strip("\r\n").rstrip()  # keep a nested item's indentation
        else:
            kind, t = "prose", stripped
        if prev is None:
            sep = ""
        elif starts_in_code:
            sep = "\n"  # the same code block continues
        elif (
            "code" in (kind, prev)
            or "heading" in (kind, prev)
            or raw.lstrip(" \t").startswith("\n")
        ):
            sep = "\n\n"
        elif kind == prev:
            sep = "\n" if kind == "block" else " "
        else:
            sep = "\n\n"  # between prose and a list or table
        out += sep + t
        in_code = starts_in_code ^ (fences % 2 == 1)
        if kind == "code":
            if tag:
                held.append(tag)
            if not in_code and held:  # the block is closed: its tags go after it
                out += "\n" + " ".join(dict.fromkeys(held))
                held = []
        elif tag:
            out += " " + tag
        prev = kind
    if held:
        out += "\n" + " ".join(dict.fromkeys(held))
    return out


def _item(c: str) -> str:
    """One caveat line: its own list marker removed (never bold `**`), nesting kept."""
    indent = c[: len(c) - len(c.lstrip())] if _BULLET.match(c.lstrip()) else ""
    return f"{indent}- {_BULLET.sub('', c.strip())}"


def layout(answer: str, caveats: list[str]) -> str:
    items = [c.rstrip() for c in caveats if c.strip()] or [NONE_STATED]
    return f"{ANSWER_HEAD}\n{answer.strip()}\n\n{CAVEATS_HEAD}\n" + "\n".join(map(_item, items))


def strip_tags(text: str) -> str:
    """Remove claim/source id tags such as [C1] or [C2, S1]; nothing else changes."""
    return _CLAIM_TAG.sub("", text)


def from_final_answer(final_answer: dict[str, Any]) -> str:
    """The team writer's JSON answer in the shared layout (claim ids dropped, wording and block
    structure kept)."""
    answer = join_blocks([strip_tags(s["sentence"]) for s in final_answer["answer"]])
    caveats = [strip_tags(s["sentence"]) for s in final_answer.get("assumptions_section") or []]
    return layout(answer, caveats)


def normalise(text: str) -> tuple[str, bool]:
    """A free-text answer in the shared layout. Returns (text, conformed): conformed is True when
    the answer already used the two headings. Otherwise every line is kept, in order, under
    "Answer:", and only a trailing "Assumptions:"-style block (if any) moves under the second
    heading, so no content is lost or invented and lists, tables and headings stay as written."""
    lines = strip_tags(text or "").strip().splitlines()
    answer: list[str] = []
    caveats: list[str] = []
    target = answer
    seen_answer = seen_caveats = False
    in_code = False
    for line in lines:
        if _FENCE.match(line) or in_code:  # code lines are never read as layout headings
            in_code ^= bool(_FENCE.match(line))
            target.append(line)
            continue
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
    items = [c for c in caveats if c.strip() and _BULLET.sub("", c.strip()).rstrip(".").lower()
             not in ("none", "none stated")]  # fmt: skip
    return layout(body, items), seen_answer and seen_caveats


def sentences(judge_text: str) -> list[str]:
    """Sentences of a shared-layout answer for the unsupported-claim judge. Layout headings,
    Markdown headings and table rule rows carry no claim and are left out; list markers and
    numbering are dropped, so "1. Do X." is one sentence, not "1." and "Do X.". Bold and other
    inline formatting are kept exactly. Fenced code blocks are not prose and are left out (see
    `code_blocks`): code is shown to users unchanged but is never judged as a factual claim, and
    never treated as verified either. Inline `code` inside a sentence stays."""
    out = []
    in_code = False
    for line in judge_text.splitlines():
        if _FENCE.match(line) or in_code:
            in_code ^= bool(_FENCE.match(line))
            continue
        line = _NUMBERED.sub("", _BULLET.sub("", line.strip()))
        if (not line or line in (ANSWER_HEAD, CAVEATS_HEAD, NONE_STATED)
                or _HEADING.match(line) or _TABLE_RULE.match(line) or _RULE.match(line)):  # fmt: skip
            continue
        out += [p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()]
    return out


def code_blocks(judge_text: str) -> int:
    """Number of fenced code blocks left out of the claim judge's input (an unclosed one counts)."""
    return (_fence_lines(judge_text) + 1) // 2
