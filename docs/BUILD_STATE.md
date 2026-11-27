# BUILD STATE (for resuming in a new session)

Last updated: 2026-11-26 (MVP delivered)

## Context

- Spec: Seed Hackathon 2026, Chain of Command master prompt. Hard rules:
  - The ten fixed JSON contracts in `seed_chain/contracts.py` must not change (interpretations are flagged in docs/decisions.md).
  - There are exactly 14 runtime prompts.
  - The MCP tools are exactly `solve`, `baseline` and `trace`.
  - Never fabricate benchmark results or claim the team beats the baseline.
- Env: Python 3.12 with uv. The venv is `.venv` (`uv pip install -e ".[dev]"`). MCP SDK 2.3.0 (`MCPServer`).
- GitHub: https://github.com/manii376/seed-chain (private). Remote is `origin`, branch `main`.
- Dev subagents: 7 definitions in `.claude/agents/*.md`. They register only after a Claude Code restart.
  This session ran their roles through built-in agent types: Plan for the read-only roles, general-purpose for the rest.

## Module map

contracts → models → config → prompts (TOML loader) → provider (OpenAI-compatible HTTP, Runner) → mock →
arithmetic → search → pipeline → store → server (JobService + MCP) → evaluation/harness

## Status

| Item | State |
|---|---|
| Contracts, config, prompts (14), provider, mock, arithmetic, search interface | done, tested |
| Pipeline (all 11 steps), concurrency, communication, GAPs, blind verification, revisions ≤2, leak check | done, tested (mock) |
| SQLite store, MCP server (3 tools, background jobs, restart recovery) | done, tested in-process + real stdio subprocess |
| Evaluation harness, 8 public benchmark prompts, ablations, judges | done, mock dry-run only |
| Security audit + fixes | done (docs/security-review.md) |
| Tests | 165 passed (`pytest -q`), ruff check/format clean |
| Real-model runs | 1-item smoke test with local qwen3:4b (docs/REAL_MODEL_SMOKE_TEST.md); no benchmark yet |

## Prompt schema update (branch `prompt-schema-update`, 2026-11-26)

- Authoritative schema changes:
  - the `knowledge` evidence type and blind-verifier basis;
  - kind/evidence validators;
  - `{"claims": [...]}` wrappers for claim_extractor, specialist_worker and revision_worker;
  - whitelist-only arithmetic;
  - JSON-encoding of every template value.
- All 14 prompts were updated; test cases now live in `inputs_json`.
- Details are in docs/decisions.md ("Schema update") and docs/architecture.md.
- Status: on the branch, pushed, **not merged**. It needs review before merging into main.

## Evaluation checkpointing and observability (2026-11-27)

- PR #2 (merged): the results file is a checkpoint, written atomically after every arm and item. Runs can be continued with `--resume`.
- Branch `evaluation-observability`:
  - full team trace and per-stage status in each result row;
  - per-call and per-agent usage (`call_log`, `per_agent`);
  - explicit judge statuses (a failure is never 0, a tie or a loss);
  - stage-aware metrics;
  - paired disclosure ratios;
  - `progress.running_arm` for hard-kill diagnostics.

## Remaining / next steps

1. Run `seed-chain-eval` against real models (equal-model and David vs Goliath) and commit the raw results JSON.
2. Measure per-agent JSON failure rates on 7B–14B models, then tune the prompts.
3. Streamable-HTTP transport has not been exercised by an automated test (stdio and in-process have).
4. The SearXNG search path is untested (no instance available).
5. Open low-severity items in docs/security-review.md: L5 body size, L7 spelled-out numbers, L9 SHA pinning, L10 orphaned calls.
6. Optional: dedupe overlapping baseline and specialist claims to cut calls.
