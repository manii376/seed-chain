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
JOIN_VERSION = "join-blocks-v2"
LAYOUT_VERSION = "layout-v2"  # bullet-only marker stripping; nesting kept
ANSWER_HEAD = "Answer:"
CAVEATS_HEAD = "Assumptions and caveats:"
NONE_STATED = "None stated."

_CLAIM_TAG = re.compile(r"[ \t]*\[(?:C\d+|S\d+)(?:\s*,\s*(?:C\d+|S\d+))*\]")
_HEADS = r"answer|assumptions(?:\s*(?:and|&)\s*caveats)?|caveats"
# a heading ends in a colon ("Answer:", "**Assumptions:** none") or is alone on its line ("## Answer")
_HEAD = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*:\s*(?:\*\*)?\s*", re.IGNORECASE)
_HEAD_ALONE = re.compile(rf"^\s*(?:\*\*|#+\s*)?({_HEADS})\s*(?:\*\*)?\s*$", re.IGNORECASE)
_HEADING = re.compile(r"^#{1,6}\s")
_BLOCK = re.compile(r"^(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|\||>)")  # heading, list item, table, quote
_TABLE_RULE = re.compile(r"^\|?\s*:?-{3,}")
_NUMBERED = re.compile(r"^\d+[.)]\s+")
# a single list marker followed by whitespace; never the "**" of bold text
_BULLET = re.compile(r"^[-*+]\s+")
# a line that is only bold (or underscore-bold) text, optionally ending in a colon: a label
_BOLD_LINE = re.compile(r"^(\*\*|__)(?=\S).*?\S\1:?$")


def join_blocks(parts: list[str]) -> str:
    """Join writer entries deterministically without losing structure. An entry that starts
    with a Markdown block marker (heading, list item, table row, quote) or spans several lines
    is a block: consecutive blocks are joined by a newline, headings and bold-only label lines
    (`**Steps**`) get a blank line on both sides, prose next to a block starts a new paragraph,
    and consecutive prose sentences share a paragraph. An entry that starts with a newline
    starts a new paragraph. Leading indentation of a block (a nested list item) is kept. No text
    changes."""
    out, prev = "", None
    for raw in parts:
        t = raw.strip()
        if not t:
            continue
        if _HEADING.match(t) or _BOLD_LINE.match(t):
            kind = "heading"
        elif _BLOCK.match(t) or "\n" in t:
            kind = "block"
            t = raw.strip("\r\n").rstrip()  # keep a nested item's indentation
        else:
            kind = "prose"
        if prev is None:
            sep = ""
        elif "heading" in (kind, prev) or raw.lstrip(" \t").startswith("\n"):
            sep = "\n\n"
        elif kind == prev:
            sep = "\n" if kind == "block" else " "
        else:
            sep = "\n\n"  # between prose and a list or table
        out += sep + t
        prev = kind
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
    items = [c for c in caveats if c.strip() and _BULLET.sub("", c.strip()).rstrip(".").lower()
             not in ("none", "none stated")]  # fmt: skip
    return layout(body, items), seen_answer and seen_caveats


def sentences(judge_text: str) -> list[str]:
    """Sentences of a shared-layout answer for the unsupported-claim judge. Layout headings,
    Markdown headings and table rule rows carry no claim and are left out; list markers and
    numbering are dropped, so "1. Do X." is one sentence, not "1." and "Do X.". Bold and other
    inline formatting are kept exactly."""
    out = []
    for line in judge_text.splitlines():
        line = _NUMBERED.sub("", _BULLET.sub("", line.strip()))
        if (not line or line in (ANSWER_HEAD, CAVEATS_HEAD, NONE_STATED)
                or _HEADING.match(line) or _TABLE_RULE.match(line)):  # fmt: skip
            continue
        out += [p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()]
    return out
