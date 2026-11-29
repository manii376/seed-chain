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
[roadmap](docs/implementation-roadmap.md) · [build state](docs/BUILD_STATE.md) ·
[deployment plan](docs/MCP_DEPLOYMENT_PLAN.md) · [hackathon compliance](docs/SEED_HACKATHON_COMPLIANCE.md) ·
[deployability report](docs/MCP_DEPLOYABILITY_REPORT.md) · [submission checklist](docs/SUBMISSION_CHECKLIST.md)

**Deployment status:** the server is container-ready and tested locally with the mock provider. It
is **not publicly deployed yet**; see the deployment plan.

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
SEED_PROVIDER=mock seed-chain --transport streamable-http   # MCP at http://127.0.0.1:8000/mcp
python scripts/mcp_smoke.py http://127.0.0.1:8000/mcp --solve --poll 1   # end-to-end check

pytest -q && ruff check .                             # tests + lint
```

On Windows PowerShell, set the variable first: `$env:SEED_PROVIDER="mock"`.

Local development binds to `127.0.0.1` by default. The MCP SDK then enables DNS-rebinding
protection, so requests carrying any other `Host` header get HTTP 421 ("Invalid Host header").
That is correct on a laptop and wrong behind a public proxy, which is why the container binds
`0.0.0.0`.

### Container (public deployment)

```bash
docker build -t seed-chain .
docker run --rm -p 8000:8000 -v seed-chain-data:/data \
  -e SEED_BASE_URL=https://<provider>/v1 -e SEED_API_KEY=<server-side key> -e SEED_MODEL=<model> \
  seed-chain                                   # MCP at http://<host>:8000/mcp
```

The image runs `python -m seed_chain.entrypoint` as UID 10001 with `SEED_TRANSPORT=streamable-http`,
`SEED_HOST=0.0.0.0`, `PORT=8000` (platforms may override `PORT`) and `SEED_DB_PATH=/data/seed_chain.db`.
Mount a **persistent block-storage volume** at `/data`, or job history is lost on every
restart.

Some platforms, Railway included, mount volumes owned by root. There, start the container as root
(on Railway: `RAILWAY_RUN_UID=0`). The entry point then gives `/data` to 10001 (that directory and
its SQLite files only) and drops root permanently before the server starts. The server itself
never runs as root. Railway settings are in [deployment plan §13](docs/MCP_DEPLOYMENT_PLAN.md);
none of this has been run on Railway yet. Run exactly **one** instance per database and deploy stop-then-start. Provide model
credentials only as runtime environment variables or platform secrets; the image contains none.
Put TLS in front (platform edge or a reverse proxy) so judges connect to `https://<host>/mcp`.
After each deploy, run `python scripts/mcp_smoke.py https://<host>/mcp` from another network
(add `--solve` only when you accept the model cost). Full checklist: [deployment plan](docs/MCP_DEPLOYMENT_PLAN.md).

### MCP client configuration

stdio (Claude Desktop / Claude Code `.mcp.json` style):

```json
{
  "mcpServers": {
    "seed-chain": {
      "command": "/path/to/seed-chain/.venv/bin/seed-chain",
      "env": {
        "SEED_BASE_URL": "https://openrouter.ai/api/v1",
        "SEED_API_KEY": "<your OpenRouter key>",
        "SEED_MODEL": "qwen/qwen3-14b",
        "SEED_DB_PATH": "/path/to/seed_chain.db",
        "SEED_SOLVE_WAIT_S": "600"
      }
    }
  }
}
```

Remote judging (Streamable HTTP): judges connect to the public HTTPS endpoint with **no login, no
API key and no token**, for example `claude mcp add --transport http seed-chain https://<host>/mcp`.
The server is stateless at the MCP layer (no session to expire) and answers with plain JSON. The
model provider's key exists only in the server's environment and is never sent to MCP clients.

Local small model via Ollama: `SEED_BASE_URL=http://localhost:11434/v1 SEED_MODEL=qwen2.5:7b-instruct SEED_API_KEY=`.

## MCP tools

### `solve(prompt: string)` and `baseline(prompt: string)`

Both start a background job and return a **job envelope** immediately:

```json
{"job_id": "a_TdtfSVmBN07tLoxpUJkQ", "kind": "solve", "status": "queued", "done": false,
 "poll": "Call trace(job_id) every 15-30 seconds until done is true."}
```

`status` is `queued` (accepted, waiting for a worker), `running`, `completed`, `failed` or
`interrupted` (the server restarted or shut down first). `done` is true once the status can no
longer change. If the job finishes within `SEED_SOLVE_WAIT_S` seconds (default 0), the envelope
already carries `"status": "completed"` and a `result`. Invalid input, a full queue or the daily job
limit give `{"error": "..."}` in plain language and create no job.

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
  "sources": [{"id": "S1", "title": "...", "url": "https://...", "snippet": "...",
               "retrieved": [{"agent": "T1", "stage": "initial", "query": "..."}]}],
  "source_retrieval": {"search": "disabled", "sources_retrieved": 0, "claims_with_sources": [],
                       "unsourced_source_claims": [], "note": "External search is disabled ..."},
  "stages": {"plan": {"status": "completed", "tasks": 3}, "...": {}},
  "planner_output": {}, "extractor_output": {}, "specialist_runs": [], "consistency_runs": [],
  "writer_output": {}, "leak_check": {},
  "outcome": {"team": "completed"},       // or "partial" (stopped early; approved claims only)
                                          // a completed solve job's envelope repeats it as "outcome"
  "stopped": null,                        // or {"kind": "budget"|"deadline"|..., "reason": "...", "stage": "..."}
  "fallback": null,                       // always null: the draft is never returned as the answer
  "warnings": [], "usage": {"calls": 38, "prompt_tokens": 0, "completion_tokens": 0,
                            "by_agent": {}, "model": "...", "estimated_cost_usd": null},
  "latency_s": 12.3
}
```

`baseline` result: `{"job_id", "mode": "baseline", "answer": "...", "usage": {...}, "latency_s"}`.

**Sources.** With search enabled (`SEED_SEARCH=tavily` or `searxng`), every search result is recorded as
`S1`, `S2`… as the search tool returned it (title flattened to one line; only plain `http(s)` URLs are kept). A claim whose
evidence type is `source` is linked to a result only if its evidence cites one that its own
specialist was shown; Python then appends `[provenance: S1 = <title> <url>]` to `evidence.detail`,
or `[provenance: no retrieved source matches this citation; treat as unsourced]`. `final_text`
gains a `Sources:` list only for sources linked to claims in the answer. With search disabled (the
default) there are no URLs, nothing is added, and `source_retrieval.note` says so.

### `trace(job_id: string)`

```jsonc
{"job_id": "...", "kind": "solve", "status": "queued|running|completed|failed|interrupted",
 "done": false, "created_at": "...", "started_at": null, "finished_at": null, "updated_at": "...",
 "error": null,
 "result": { /* as above, only when completed */ },
 "partial_result": { /* failed/interrupted: everything recorded before the stop, plus usage and
                        error; stages never reached are "not_executed" */ },
 "events": [{"seq": 1, "stage": "job_queued", "at": "...", "data": {"status": "queued"}}, ...]}
```

Events: lifecycle (`job_queued`, `job_started`, `job_completed`, `job_failed`, `job_interrupted`)
and pipeline progress (`plan, baseline, extract, specialists, communication, consistency, decide,
write`, `stopped` if the team had to stop early), each with a timestamp. Unknown ids return
`{"error": "unknown job_id: no job with this id exists on this server"}`. The job id is a 128-bit
capability: keep it private.

**Large traces.** If a trace is larger than `SEED_MAX_TRACE_BYTES` (default 40,000 bytes of compact
JSON), its largest sections (for example `usage.call_log` or `claim_trail`) are replaced by stubs
such as `{"omitted": true, "bytes": 55025, "items": 40, "retrieve": "trace(job_id,
section='claim_trail', page=1)"}`, and a top-level `truncated` object lists every omitted section.
The status, `final_text`, `final_answer`, `fallback`, `source_retrieval` and errors are never
omitted. `trace(job_id, section=..., page=...)` returns one section, paged so each page fits the
budget, with `pages` and `next_page`. Nothing is deleted.

## Pipeline

```
plan ║ baseline → extract claims → specialists (parallel per dependency layer) → asks/GAPs routed
→ question_writer → blind_verifier (no claim in input) → comparer + Python recompute → consistency
→ decide: accept | assumption | revise (≤2) | reject → closed-book writer → leak check → result
```

Details: [docs/architecture.md](docs/architecture.md).

## Evaluation

```bash
seed-chain-preflight                                          # offline config check (no calls)
seed-chain-eval --provider mock --limit 2                     # offline dry run (numbers meaningless)
seed-chain-eval                                               # three arms, all on SEED_* (not run yet)
seed-chain-eval --ablations all                               # one extra team arm per ablation
```

**Three arms, judged blind in both orders** (full protocol: [docs/EVALUATION_PROTOCOL.md](docs/EVALUATION_PROTOCOL.md)):

- A, the standard baseline: one direct answer.
- B, the Seed Chain team.
- C, the token-budget-matched baseline: the same single model writes independent candidates and
  picks one itself, using about the same reported tokens as B on that item (within 5%, compared
  exactly, or the item is marked `budget_matched: false`). Matching reported tokens does not
  establish equal underlying compute; cost and latency are measured separately.

Every pair (A–B, A–C, B–C) is judged twice under the neutral labels `Answer 1` and `Answer 2`,
once in each order. The result for a pair is one of: a stable win, a stable tie,
position-sensitive, unjudged or not run. A team run that stops with no verified answer is never
judged or scored; one that stops with a partial (verified-only) answer is judged as a degraded
completion. Every preregistered item keeps an outcome for every arm (clean or
degraded completion, fallback, failed, interrupted, not run, unverified), every rate carries its
numerator and denominator, and pairwise results are reported over all items and, separately,
over the items where all three arms produced a judgeable answer. All answers share one answer
format (`prompts/shared/answer_format.md`).

Runs are `--mode development` (default: provider identity recorded, never enforced, never
reported as preregistered) or `--mode primary` (requires a committed preregistration manifest
and a verified provider and model snapshot on every application-model reply; see the protocol).

Prompts are in `benchmarks/prompts.jsonl`. These are public examples from unrelated fields, not the
judges' prompts. Results are written to `results/<timestamp>.json`, covering:

- unsupported-sentence rate;
- key-point, caveat and constraint coverage heuristics, and an optional reference-pattern match;
- uncertainty handling, claim support coverage, contradictions and revision effectiveness;
- latency, calls, tokens and cost, generation and judging kept separate;
- per-pair blind outcomes, with the order-reversal disagreement rate.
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

### Hosted providers (OpenRouter and Tavily)

The defaults target OpenRouter, an OpenAI-compatible API, so no extra provider code is involved.
None of this has been called live yet; every test uses mocked HTTP.

| Role | Configured by | Default model |
|---|---|---|
| Every runtime role (planner, specialists, extractor, question writer, blind verifier, comparer, consistency checker, gap answerer, revision worker, leak checker, closed-book writer) and the generalist baseline | `SEED_*` (key A) | `qwen/qwen3-14b` |
| Evaluation team and baseline arms | `SEED_TEAM_*` / `SEED_BASELINE_*`, falling back to `SEED_*` | `qwen/qwen3-14b`; the preflight requires identical settings |
| Evaluation judges (unsupported-claim and pairwise) | `SEED_JUDGE_*` (key B); never falls back to `SEED_API_KEY` | `google/gemini-3.8-flash` |

1. **OpenRouter:** create two keys in the dashboard, each with its own credit limit and with
   auto-recharge off (proposed: key A $4 for the application, key B $1 for the judge). Set them as
   `SEED_API_KEY` and `SEED_JUDGE_API_KEY` in the server environment (Railway variables), never in
   Git. The judge refuses to run on the application key.
2. **Tavily** (optional web search): create a free API key (1,000 credits a month; one basic search
   costs one credit). Set `SEED_SEARCH=tavily` and `SEED_TAVILY_API_KEY`. The key stays on the
   server. Results are untrusted data: titles, URLs and snippets are kept as returned, and nothing
   is invented.
3. **Check offline:** run `seed-chain-preflight` (add `--production` for the public server and
   `--require-search` to insist on search). It prints the role mapping and whether each key is set,
   never its value. It ends with `READY FOR MOCK TESTING`, `READY FOR LIVE PROVIDER CONNECTION`
   (configuration only), `MISSING CREDENTIALS` or `INVALID CONFIGURATION`.
4. **Local testing without spending:** `SEED_PROVIDER=mock`, or a local Ollama with
   `SEED_BASE_URL=http://localhost:11434/v1`, `SEED_MODEL=<local model>`,
   `SEED_JUDGE_BASE_URL=http://localhost:11434/v1` and `SEED_JUDGE_MODEL=<another local model>`.

Model ids and prices change. Check them on openrouter.ai before any paid use. OpenRouter's
per-call `usage.cost` is recorded as `reported_cost_usd`. `estimated_cost_usd` uses only the prices
you configure, and is `null` when any call reported no usage.

## Environment variables

See [.env.example](.env.example) for the full annotated list. The main ones:

| Variable | Default | Meaning |
|---|---|---|
| `SEED_PROVIDER` | `openai` | `openai` (any OpenAI-compatible API) or `mock` |
| `SEED_BASE_URL` | `https://openrouter.ai/api/v1` | API base URL |
| `SEED_API_KEY` | empty | Bearer key A (empty for keyless local servers) |
| `SEED_MODEL` | `qwen/qwen3-14b` | model name (all runtime roles and the baseline) |
| `SEED_TEMPERATURE` | per prompt | overrides every prompt's temperature |
| `SEED_MAX_TOKENS` | 8192 | max output tokens per call (reasoning counts against it); a reply cut off at this limit fails the call |
| `SEED_MAX_CALLS_PER_JOB` | 120 | outbound model HTTP request attempts per job (every retry and JSON re-ask counts; none is sent after the cap); values above 120 are refused at startup. Not a spending limit: set a credit limit on the provider account |
| `SEED_MODEL_SEED` | 1234 | OpenAI-standard `seed`, sent to every server (`none` to omit) |
| `SEED_PROVIDER_ORDER` / `SEED_QUANTIZATIONS` / `SEED_ALLOW_FALLBACKS` | `deepinfra/fp8` / `fp8` / `false` | OpenRouter routing (sent only to openrouter.ai); `none` clears a list |
| `SEED_REASONING` | `off` | OpenRouter reasoning: `off` sends `{"enabled": false}`; `minimal`/`low`/`medium`/`high` send `{"effort": ...}` |
| `SEED_CONCURRENCY` | 4 | concurrent model calls / jobs |
| `SEED_JOB_TIMEOUT_S` | 900 | per-job wall clock |
| `SEED_SOLVE_WAIT_S` | 0 | wait for inline result before returning a handle |
| `SEED_SEARCH` | `none` | `tavily` (with `SEED_TAVILY_API_KEY`) or `searxng` (with `SEED_SEARCH_URL`) |
| `SEED_DB_PATH` | `seed_chain.db` | SQLite file (container: `/data/seed_chain.db`) |
| `SEED_MAX_JOBS_PER_DAY` | 100 | accepted solve+baseline jobs per UTC day (0 = off); polling not counted |
| `SEED_MAX_REQUEST_BYTES` | 262144 | HTTP request body limit (413 above it) |
| `SEED_MAX_TRACE_BYTES` | 40000 | `trace` response budget before sections are paged (0 = off) |
| `SEED_TRANSPORT` / `SEED_HOST` / `PORT` | `stdio` / `127.0.0.1` / 8000 | server transport, bind address, port (container: `streamable-http` / `0.0.0.0` / 8000) |
| `SEED_TEAM_*`, `SEED_BASELINE_*` | fall back to `SEED_*` | evaluation arms (keep identical) |
| `SEED_JUDGE_*` | OpenRouter, `google/gemini-3.8-flash`, **no key**, `google-ai-studio`, reasoning `low`, 8192 tokens | evaluation judge; needs its own `SEED_JUDGE_API_KEY`; never inherits the application's key, routing, reasoning or budget |

## Release notes

**MP18.** Accounting and gate integrity; no measured quality claim.

- Evaluation attempt totals count each unique attempt id once across the ledger and the call
  records (no more over- or under-counting when one request appears in both).
- A failure to write the evaluation attempt ledger stops the run (`infrastructure_error`, exit
  code 4) instead of being reported as an arm failure; no request is sent without its record.
- The ledger is created exclusively with a run header, and records what each reply reported
  (usage, cost, model, provider) before parsing.
- Primary mode refuses replace refs and grafts, and runs git with replace objects, fsmonitor,
  the untracked cache and optional index writes disabled.
- Scope is unchanged: the durable ledger covers evaluation runs only, not MCP jobs.

**MP16.** Accounting, gate and formatting hardening; no measured quality claim.

- `solve`'s `final_text` keeps fenced code blocks verbatim (also when the writer split one
  across entries), with claim tags after the closing fence instead of inside the code;
  horizontal rules and lettered lists (`a)`) keep their own lines. Call records in traces carry
  `logical_call_id` and `attempt_ids`.
- Evaluations write a durable per-attempt ledger (`<result>.attempts.jsonl`) before each
  request is sent; an interrupted in-flight request is reported as uncertain, never dropped.
- Primary mode also refuses `assume-unchanged`/`skip-worktree` files and Git-ignored source or
  prompt files under the protected paths.

**MP13.** Formatting and reporting changes only; no measured quality claim.

- `solve`'s `final_text` keeps a bold-only label line such as `**Steps**` on its own line
  (it was merged into the next sentence) and keeps the indentation of nested list items.
- Evaluation results: pairwise results are reported as `pairwise_all_items` (the headline),
  `pairwise_common_items` and `pairwise_completed_only` (conditional), each with its
  denominator; new `unknown_usage` section; disclosure totals include work in progress and
  work discarded on resume, each attempt counted once; identity records carry explicit
  requested/returned quantization fields (`returned_quantization` is always null).
- Primary mode is bound to `docs/EVALUATION_PROTOCOL.md` and refuses untracked or uncommitted
  files under `seed_chain/`, `prompts/`, `pyproject.toml` and `requirements.lock`.

**MP11 (user-visible output changes).** These change what the MCP tools return. They are
formatting and accounting changes, not measured quality improvements.

- `baseline` and `solve` follow the same shared answer format, which now explicitly allows
  headings, bulleted and numbered lists, and Markdown tables.
- `solve`'s `final_text` keeps the team writer's structure: list items and table rows stay on
  their own lines, and headings and paragraphs are separated, instead of every sentence being
  joined into one paragraph. Claim tags are still appended per sentence.
- The per-job limit (`SEED_MAX_CALLS_PER_JOB`, 120) now counts every outbound model HTTP
  attempt, including transport retries and JSON re-asks. Jobs that retry often reach it sooner
  and fall back to the disclosed baseline. Traces report `calls` (logical) and
  `provider_request_attempts` separately.
- A model call whose request failed without reporting usage now counts as unknown usage, never
  as zero tokens, so such jobs report no cost estimate.

## Known limitations

- No benchmark results yet (one smoke-test item only). Whether the team beats the baseline is **unmeasured**.
- The prompts have only been run against the mock provider. Small-model JSON reliability is
  untested. Invalid JSON is retried (bounded), then the item is dropped or the team stops early and
  writes only what it has approved.
- Numeric checking only covers claims with `evidence.type = calculation` and an expression. A match
  means some number in the claim equals the recomputed value, within the claim's rounding.
- The question-leak check is lexical (normalised text and numbers). A paraphrase can slip past it.
- A team run costs many more model calls than the baseline (about 40 for a 4-claim, 3-task mock run). The evaluation output reports this.
- Job isolation is by unguessable id only. There are no accounts, by design: the public judge
  endpoint must not require authentication. Anyone holding a job id can read its trace.
- Jobs interrupted by a server restart are marked `interrupted` (with a partial trace when the
  shutdown was graceful), not resumed.
- The public endpoint has no per-user quota. `SEED_MAX_JOBS_PER_DAY` is a runaway backstop, not a
  spending cap; set a hard spending limit with the model provider.
