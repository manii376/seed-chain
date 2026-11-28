"""REAL-MODEL test (opt-in). Runs the whole team pipeline against a local Ollama server:

    SEED_LIVE_OLLAMA=1 pytest -p no:cacheprovider -q -s tests/test_live_ollama.py

Optional: SEED_LIVE_BASE_URL (default http://127.0.0.1:11434/v1), SEED_LIVE_TEAM_MODEL
(default llama3.2:3b), SEED_LIVE_VERIFIER_MODEL (default qwen3:4b; set it equal to the team
model to test a same-model run). No API key is used. A local model makes no paid call.

It records what each agent was actually sent, so it can check, on real model output, what mock
tests cannot: the blind verifier never received a claim's text, the writer received approved
claims only, the answer cites approved claims only, and every reply named the model requested.
The full result is written to results/phase_b/ (git-ignored)."""

import asyncio
import copy
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from seed_chain.config import ModelConfig, Settings
from seed_chain.pipeline import Pipeline
from seed_chain.provider import OpenAICompatibleProvider, Runner

pytestmark = pytest.mark.skipif(
    os.environ.get("SEED_LIVE_OLLAMA") != "1", reason="real-model test: set SEED_LIVE_OLLAMA=1"
)
URL = os.environ.get("SEED_LIVE_BASE_URL", "http://127.0.0.1:11434/v1")
TEAM = os.environ.get("SEED_LIVE_TEAM_MODEL", "llama3.2:3b")
VERIFIER = os.environ.get("SEED_LIVE_VERIFIER_MODEL", "qwen3:4b")
PROMPT = (
    "Pens cost 3 USD each. Ana buys 4 pens and pays with a 20 USD note. How much change does "
    "she get?"
)


class Recording(OpenAICompatibleProvider):
    """The real adapter, noting each agent's inputs (variables) as sent."""

    def __init__(self, cfg: ModelConfig) -> None:
        super().__init__(cfg, max_retries=1)
        self.sent: list[tuple[str, dict]] = []

    async def complete(self, req):
        self.sent.append((req.name, copy.deepcopy(req.variables)))
        return await super().complete(req)


def cfg(model: str, max_tokens: int) -> ModelConfig:
    return ModelConfig(provider="openai", base_url=URL, model=model, json_mode=True,
                       max_tokens=max_tokens, timeout_s=600)  # fmt: skip


def test_live_solve_keeps_every_protection():
    team, ver = Recording(cfg(TEAM, 2000)), Recording(cfg(VERIFIER, 4000))
    overrides = {"blind_verifier": (ver, ver.cfg)} if VERIFIER != TEAM else None
    runner = Runner(team, team.cfg, max_calls=60, max_retries=1, concurrency=1,
                    overrides=overrides)  # fmt: skip
    settings = Settings(model=team.cfg, max_tasks=2, max_claims=6, concurrency=1, max_retries=1)
    t0 = time.perf_counter()
    r = asyncio.run(Pipeline(runner, settings, deadline_s=2400, finalize_by_s=2900).solve(PROMPT))
    wall = round(time.perf_counter() - t0, 1)

    out = Path("results/phase_b")
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    sent = {"team": team.sent, "verifier": ver.sent}
    (out / f"{stamp}_live_pytest.json").write_text(
        json.dumps({"wall_s": wall, "team_model": TEAM, "verifier_model": VERIFIER, "result": r,
                    "inputs_sent": sent}, indent=1, default=str), encoding="utf-8")  # fmt: skip

    trail = {c["id"]: c for c in r["claim_trail"]}
    log = r["usage"]["call_log"]
    print(f"\nwall {wall}s outcome {r['outcome']} stages "
          f"{ {k: v['status'] for k, v in r['stages'].items()} }")  # fmt: skip
    print("claims", {k: c["status"] for k, c in trail.items()})
    print("final_text:", r["final_text"])

    # 1. real inference: every successful reply named the model that was requested
    ok = [c for c in log if c["outcome"] == "ok"]
    assert ok, "no model call succeeded"
    assert all(c["response_model"] == c["model"] for c in ok), [
        (c["agent"], c["model"], c["response_model"]) for c in ok
    ]
    assert {c["model"] for c in ok if c["agent"] == "blind_verifier"} <= {VERIFIER}
    # 2. blind verifier: exactly the five claim-free inputs; no claim text in any of them
    vsent = ver.sent if overrides else [s for s in team.sent if s[0] == "blind_verifier"]
    # short fragments ("3 USD") can legitimately appear as inputs copied from the prompt
    texts = {v["text"] for c in r["claim_trail"] for v in c["versions"] if len(v["text"]) > 12}
    for name, variables in vsent:
        assert name == "blind_verifier"
        assert set(variables) == {"prompt", "question", "answer_type", "claim_id", "tool_results"}
        assert PROMPT in str(variables["prompt"])  # the user's request, unchanged
        for t in texts:
            assert t not in str(variables["question"]) and t not in str(variables["tool_results"])
    # 3. writer: approved claims only (accepted in claims_json, assumption in assumptions_json)
    for name, variables in team.sent:
        if name == "closed_book_writer":
            assert {c["id"] for c in variables["claims_json"]} <= {
                k for k, c in trail.items() if c["status"] == "accepted"}  # fmt: skip
            assert {c["id"] for c in variables["assumptions_json"]} <= {
                k for k, c in trail.items() if c["status"] == "assumption"}  # fmt: skip
    # 4. the answer cites approved claims only, and is never the draft
    assert r["fallback"] is None
    fa = r["final_answer"]
    if fa is not None:
        for s in fa["answer"]:
            assert all(trail[c]["status"] == "accepted" for c in s["claims"])
        for s in fa["assumptions_section"]:
            assert all(trail[c]["status"] in ("accepted", "assumption") for c in s["claims"])
    assert (r["baseline_answer"] or "<no draft>") not in (r["final_text"] or "")
    # 5. usage: unknown is unknown, never zero
    for c in log:
        assert (c["total_tokens"] is None) == (c["prompt_tokens"] is None)
