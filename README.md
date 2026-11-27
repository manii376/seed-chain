# Seed Chain — Chain of Command

**An agent team that starts where the single agent stops.** One complicated prompt goes in. A strong
single-agent baseline answers it. That answer is split into atomic claims. Independent specialists
investigate each sub-task, and every claim is blind-verified: the verifier never sees the claim.
Numbers are recomputed in Python. Contradictions are found, and failing claims are revised at most
twice. The final answer is written only from approved claims, and every sentence cites them.

Research question: *on the same prompt and the same model, does a coordinated agent network produce
a better answer than a strong single agent?* This repo contains the system and an honest harness to
measure that. **It makes no claim that the team wins. Run the benchmark to find out.**

- Domain-agnostic. 14 single-task runtime prompts in `prompts/runtime/`, written to work with 7B–14B models.
- Works with any OpenAI-compatible API (OpenAI, vLLM, Ollama, LM Studio, Together, …), with or without search.
- Deterministic Python orchestration (`seed_chain/pipeline.py`). No LLM decides control flow.
- MCP server with exactly three tools: `solve`, `baseline`, `trace`.

Docs: [architecture](docs/architecture.md) · [decisions](docs/decisions.md) ·
[security model](docs/security-model.md) · [security review](docs/security-review.md) ·
[roadmap](docs/implementation-roadmap.md) · [build state](docs/BUILD_STATE.md)

## Install

Requires Python ≥ 3.11.

```bash
git clone https://github.com/manii376/seed-chain && cd seed-chain
uv venv && uv pip install -e ".[dev]"      # or: python -m venv .venv && pip install -e ".[dev]"
cp .env.example .env                       # then set SEED_BASE_URL / SEED_API_KEY / SEED_MODEL
```

## Run

```bash
# offline smoke run (mock provider, canned outputs, no API key)
SEED_PROVIDER=mock seed-chain                         # MCP over stdio
seed-chain --transport streamable-http --port 8000    # MCP at http://127.0.0.1:8000/mcp

pytest -q && ruff check .                             # tests + lint
```

On Windows PowerShell, set the variable first: `$env:SEED_PROVIDER="mock"`.

### MCP client configuration

stdio (Claude Desktop / Claude Code `.mcp.json` style):

```json
{
  "mcpServers": {
    "seed-chain": {
      "command": "/path/to/seed-chain/.venv/bin/seed-chain",
      "env": {
        "SEED_BASE_URL": "https://api.openai.com/v1",
        "SEED_API_KEY": "sk-...",
        "SEED_MODEL": "gpt-4o-mini",
        "SEED_DB_PATH": "/path/to/seed_chain.db",
        "SEED_SOLVE_WAIT_S": "600"
      }
    }
  }
}
```

Remote judging (streamable HTTP): start `seed-chain --transport streamable-http --host 0.0.0.0 --port 8000`
and connect to `http://<host>:8000/mcp`, for example `claude mcp add --transport http seed-chain http://<host>:8000/mcp`.
The judge's own model credentials go in the server's environment.

Local small model via Ollama: `SEED_BASE_URL=http://localhost:11434/v1 SEED_MODEL=qwen2.5:7b-instruct SEED_API_KEY=`.

## MCP tools

### `solve(prompt: string)` and `baseline(prompt: string)`

Both start a background job and return a **job envelope**:

```json
{"job_id": "a_TdtfSVmBN07tLoxpUJkQ", "kind": "solve", "status": "running",
 "poll": "call trace(job_id) until status is completed or failed"}
```

If the job finishes within `SEED_SOLVE_WAIT_S` seconds (default 0), the envelope is returned with
`"status": "completed"` and a `result`. Failures give `"status": "failed", "error": "..."`. Invalid
input gives `{"error": "..."}`.

`solve` result:

```jsonc
{
  "job_id": "...", "mode": "solve", "status": "completed",
  "final_answer": {                       // FINAL WRITER contract, after the leak check
    "answer": [{"sentence": "15% of 120 is 18.", "claims": ["C2"]}],
    "assumptions_section": [{"sentence": "Demand is assumed to be stable.", "claims": ["C4"]}]
  },
  "final_text": "15% of 120 is 18. [C2]\n\nAssumptions:\n- Demand is assumed to be stable. [C4]",
  "claim_trail": [{
    "id": "C3", "origin": "baseline", "status": "accepted", "revisions": 1,
    "claim": { /* CLAIM contract, current version */ },
    "versions": [ /* every CLAIM version */ ],
    "events": [ /* verify: question, blind_answer, comparison, numeric; decision; revision */ ]
  }],
  "rejected_baseline_claims": [{"id": "C3", "text": "Three batches of 7 units give 22 units.",
                                "reason": "original rejected; replaced by revised claim (accepted)",
                                "revised_text": "Three batches of 7 units give 21 units."}],
  "open_gaps": [ /* GAP contract: questions that could not be answered (never guessed) */ ],
  "gaps": [], "messages": [ /* MESSAGE contract */ ], "decisions": ["T1: Use whole units."],
  "conflicts": [], "removed_sentences": [{"sentence": "...", "reason": "..."}],
  "plan": { /* PLAN contract */ }, "baseline_answer": "...",
  "fallback": null,                       // or {"used": "baseline", "reason": "..."}
  "warnings": [], "usage": {"calls": 38, "prompt_tokens": 0, "completion_tokens": 0,
                            "by_agent": {}, "model": "...", "estimated_cost_usd": null},
  "latency_s": 12.3
}
```

`baseline` result: `{"job_id", "mode": "baseline", "answer": "...", "usage": {...}, "latency_s"}`.

### `trace(job_id: string)`

```jsonc
{"job_id": "...", "kind": "solve", "status": "running|completed|failed",
 "created_at": "...", "updated_at": "...", "error": null,
 "events": [{"seq": 1, "stage": "plan", "at": "...", "data": {...}}, ...],
 "result": { /* as above, once completed */ }}
```

Stages: `plan, baseline, extract, specialists, communication, consistency, decide, write`
(`fallback` if the team pipeline had to stop). Unknown ids return `{"error": "unknown job_id"}`.
The job id is a 128-bit capability: keep it private.

## Pipeline

```
plan ║ baseline → extract claims → specialists (parallel per dependency layer) → asks/GAPs routed
→ question_writer → blind_verifier (no claim in input) → comparer + Python recompute → consistency
→ decide: accept | assumption | revise (≤2) | reject → closed-book writer → leak check → result
```

Details: [docs/architecture.md](docs/architecture.md).

## Evaluation

```bash
seed-chain-eval --provider mock --limit 2                     # offline dry run (numbers meaningless)
seed-chain-eval                                               # equal-model: both arms use SEED_*
SEED_TEAM_MODEL=qwen2.5:7b-instruct SEED_TEAM_BASE_URL=http://localhost:11434/v1 \
SEED_BASELINE_MODEL=gpt-4o seed-chain-eval                    # David vs Goliath
seed-chain-eval --ablations all                               # one extra team arm per ablation
```

Prompts are in `benchmarks/prompts.jsonl`. These are public examples from unrelated fields, not the
judges' prompts. Results are written to `results/<timestamp>.json`, covering unsupported-sentence
rate, key-point coverage, uncertainty handling, claim support coverage, contradictions, revision
effectiveness, latency, calls, tokens, cost and a blind pairwise verdict with randomised order.
Compute differences between the arms are disclosed in the output.

The same file is a checkpoint. It is created when the run starts and rewritten atomically (temp
file, fsync, replace) after every finished arm and every finished item. `metadata.status` is
`running`, `completed`, `interrupted` (Ctrl-C/cancel) or `failed`. A hard kill cannot be caught,
so it leaves `running` with a stale `metadata.progress.updated_at`. Only `completed` files are
full results. Finished arms of an unfinished item are kept in `metadata.progress.current_item`.
To continue a stopped run without repeating finished calls, use
`seed-chain-eval <same options> --resume results/<file>.json`. This writes a new file and refuses
if the seed, prompts, arms or judge differ.

Each team row also keeps the full trace in `arms.team.trace`: plan, raw stage outputs, claim trail
with verification events, consistency rounds, writer output, leak-check verdicts and removed
sentences. `trace.stages` gives every stage a status: `completed`, `partial`, `failed`, `skipped`,
`not_executed` or `incomplete`. Every row has `call_log`, one record per provider call with agent,
attempt, outcome, latency, reported tokens, `finish_reason` and `reasoning_chars`, and `per_agent`
totals.

Unavailable measurements are `null` and left out of means; they are never 0. That covers a failed
judge, a failed stage and missing token usage. Judges carry a `status`, and a failed pairwise
judge is neither a tie nor a loss. While an arm runs, `metadata.progress.running_arm` records each
finished call, so a hard kill shows how far it got.

**No benchmark results are published in this repo.** The one real-model smoke test (qwen3:4b, one
item) is described in `docs/REAL_MODEL_SMOKE_TEST.md`; it is not a benchmark.

## Environment variables

See [.env.example](.env.example) for the full annotated list. The main ones:

| Variable | Default | Meaning |
|---|---|---|
| `SEED_PROVIDER` | `openai` | `openai` (any OpenAI-compatible API) or `mock` |
| `SEED_BASE_URL` | `https://api.openai.com/v1` | API base URL |
| `SEED_API_KEY` | empty | Bearer key (empty for keyless local servers) |
| `SEED_MODEL` | `gpt-4o-mini` | model name |
| `SEED_TEMPERATURE` | per prompt | overrides every prompt's temperature |
| `SEED_MAX_TOKENS` | 2048 | max completion tokens per call |
| `SEED_MAX_CALLS_PER_JOB` | 300 | hard budget per job |
| `SEED_CONCURRENCY` | 4 | concurrent model calls / jobs |
| `SEED_JOB_TIMEOUT_S` | 900 | per-job wall clock |
| `SEED_SOLVE_WAIT_S` | 0 | wait for inline result before returning a handle |
| `SEED_SEARCH` / `SEED_SEARCH_URL` | `none` | `searxng` + URL to enable search |
| `SEED_DB_PATH` | `seed_chain.db` | SQLite file |
| `SEED_TEAM_*`, `SEED_BASELINE_*`, `SEED_JUDGE_*` | fall back to `SEED_*` | per-arm evaluation models |

## Known limitations

- No benchmark results yet (one smoke-test item only). Whether the team beats the baseline is **unmeasured**.
- The prompts have only been run against the mock provider. Small-model JSON reliability is
  untested. Invalid JSON is retried (bounded), then the item is dropped or the run falls back.
- Numeric checking only covers claims with `evidence.type = calculation` and an expression. A match
  means some number in the claim equals the recomputed value, within the claim's rounding.
- The question-leak check is lexical (normalised text and numbers). A paraphrase can slip past it.
- A team run costs many more model calls than the baseline (about 40 for a 4-claim, 3-task mock run). The evaluation output reports this.
- Job isolation is by unguessable id only. There are no accounts. Put the HTTP transport behind an
  authenticating proxy for multi-tenant use.
- Jobs interrupted by a server restart are marked failed, not resumed.
