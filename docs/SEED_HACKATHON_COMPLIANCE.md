# SEED Hackathon 2026 compliance audit — SEED CHAIN (02 Chain of Command)

Audit date: 2026-11-27. This is an audit only: nothing was deployed, no real model was called, no
paid service was used and no application behaviour was changed.

**Code audited**

| Ref | Commit | Notes |
|---|---|---|
| `main` | `646717b` | What a deployment would ship today. |
| `evaluation-observability` (PR #3) | `73dac77` | Checked out during the audit. `seed_chain/server.py`, `store.py`, `config.py`, `search.py` and `provider.py`'s HTTP behaviour toward MCP clients are identical to `main`; PR #3 changes the *content* of the `solve` result (section 9). |

**Status definitions used below**

| Status | Meaning |
|---|---|
| COMPLIANT | Implemented, and verified by an automated test or by a run made in this audit, under the conditions the requirement names. |
| PARTIALLY COMPLIANT | Implemented, but part of the requirement is missing, or it was verified only under weaker conditions (for example on localhost). |
| NOT IMPLEMENTED | No code, configuration or action exists for it. |
| NOT VERIFIED | It may already hold, but nothing in this audit tested it. |
| NOT APPLICABLE | Does not apply to this project. |

A requirement about the *public* endpoint is never marked COMPLIANT on local evidence. Where a
requirement has a code part and a public-endpoint part, they are separate rows.

## Update after branch `mcp-deployability` (2026-11-27)

PR #3 is merged into `main` (`71ed036`). Branch `mcp-deployability` adds the container, HTTP
integration tests, job lifecycle (`queued`/`interrupted`), partial traces through MCP, rewritten tool
descriptions, daily job / request-body / trace-size limits and source provenance. The rows below
are updated to that branch. Every new COMPLIANT status rests on local mock-provider tests; **nothing
here is publicly deployed**, so every public-endpoint row is still NOT IMPLEMENTED or NOT VERIFIED.
Details and test results: `docs/MCP_DEPLOYABILITY_REPORT.md`.

## Headline

- The three MCP tools (`solve`, `baseline`, `trace`) already cover the five Chain of Command flows
  (A–E). No new tool is needed.
- The application is **not deployable as a public judge endpoint today**. There is no public host,
  no HTTPS, and the only real model configuration is Ollama on the developer laptop
  (`http://localhost:11434/v1`).
- Sources are claim-level evidence (type, detail, dependencies, verification). With search on,
  retrieved results are stored in the trace as `S1…` (title, http(s) URL, snippet, who saw them)
  and linked to the claims that cite them (tested with mocked search responses). With search off,
  the default, there are no source URLs, and the SearXNG backend has never been run against a real
  instance.

> **Update 2026-11-28 (branch `railway-volume-hardening`):** corrected four stale statements
> (transport type, request body limit, interrupted-job status, search-result storage). Added the
> container entry point that makes root-owned volumes (Railway) writable while the server runs as
> UID 10001. See `docs/MP5_PREDEPLOYMENT_HARDENING.md`. Nothing is deployed.
- The repository is private and not yet shared with `tech@seedglobaleducation.com`.

## Evidence collected in this audit

| # | What was run | Result |
|---|---|---|
| E1 | `pytest -q` on `73dac77` | 314 passed in 10.3 s |
| E2 | `ruff check .`, `ruff format --check .` | All checks passed; 42 files already formatted |
| E3 | Real Streamable HTTP server, mock provider: `seed-chain --transport streamable-http --host 127.0.0.1 --port 8765`, Python MCP client (`mcp` 2.3.0) at `http://127.0.0.1:8765/mcp`. Server started from a scratch directory so `.env` was not read. | Exactly 3 tools listed. `solve` returned a running job handle in 0.113 s; `baseline` in 0.005 s. Polling `trace` reached `completed` for both. `trace` from a **new MCP session** returned the job. After a **server restart** on the same SQLite file the completed job was still returned. |
| E4 | Same server, raw `POST /mcp` `initialize` with `Host: your-domain.example.com` | **HTTP 421 `Invalid Host header`** (the SDK enables DNS-rebinding protection when bound to `127.0.0.1`). |
| E5 | App built with `streamable_http_app(host="0.0.0.0")` settings (served on 127.0.0.1 only), same request | HTTP 200 — a proxied public Host header is accepted when the server is started with `--host 0.0.0.0`. |
| E6 | In-process MCP client, mock provider delayed 2 s per call, `SEED_CONCURRENCY=1` | `solve` returned `running` in 0.092 s, `baseline` in 0.001 s. A queued `baseline` job reports `running` while it waits for the solve job. The 5th queued job got `{"error": "server busy: too many queued jobs, retry later"}`. |
| E7 | Same mock solve job on `main` vs PR #3, `trace` payload size | `main`: 13.3 KB structured / 22.2 KB text content. PR #3: 34.5 KB / 56.3 KB. |
| E8 | Error cases over HTTP | Over-long prompt → `{"error": "prompt exceeds 20000 characters"}`; unknown id → `{"error": "unknown job_id"}`; missing argument → SDK validation error with `isError: true`; unknown tool → `Unknown tool` with `isError: true`. Domain errors are returned as `{"error": ...}` with `isError: false`. |
| E9 | `gh api repos/manii376/seed-chain` (read-only) | `private: true`; collaborators: `manii376` only; pending invitations: none. |
| E10 | `gh pr view 3` | OPEN, not draft, head `73dac77`, CI `test` SUCCESS (2026-11-27 13:14 UTC), mergeable, not in `main`. |
| E12 | Scan of all git history for common key formats and secret files | No `.env`, `*.db` or `results/` file ever committed. One key-shaped match: the dummy `sk-test-SECRET…` fixture in `tests/test_evaluation.py`. |
| E11 | MCP Inspector | Not installed (not a global npm package, not in the npx cache). Node v24.19.0 is present, so `npx @modelcontextprotocol/inspector` would work but would download it. Not run. |

The real-model data quoted below comes from `docs/REAL_MODEL_SMOKE_TEST.md` (one item, Qwen3:4B on
the laptop, via the evaluation harness, **not** via the MCP server).

## 1. Official MCP requirements

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| 1. One working MCP endpoint (code) | One `MCPServer("seed-chain")` with three tools; Streamable HTTP mounts it at `/mcp`. | `seed_chain/server.py:102-140`; E3 | COMPLIANT | None for the code. |
| 1. One working MCP endpoint (public) | Only run on localhost. | E3 | NOT IMPLEMENTED | Deploy (see `docs/MCP_DEPLOYMENT_PLAN.md`). |
| 2. Public hosting | None. | No Dockerfile, no platform config in the repo | NOT IMPLEMENTED | Choose a host that meets the plan's requirements and deploy. |
| 3. Stable HTTPS URL reachable from anywhere | The app serves plain HTTP; TLS must come from the platform or a proxy. README still shows `http://<host>:8000/mcp`. | `server.py:140`; `README.md:65-66` | NOT IMPLEMENTED | TLS at the platform edge or Caddy; fixed hostname; test from an outside network. |
| 4. No login, password, key or token (code) | No auth provider, token verifier or API-key check is configured. `initialize` without any header succeeded. | `server.py:103` (no `auth=`); E3, E4 | COMPLIANT | Keep it that way. |
| 4. No login, password, key or token (public) | — | — | NOT VERIFIED | Make sure the platform does not add auth (some default to private services). Test with a client that sends no headers. |
| 5. No permission errors when judges call tools | The container binds `0.0.0.0` (`SEED_HOST`), so the SDK's localhost-only Host/Origin check (421/403) is off; local development keeps `127.0.0.1`. The 421 case is reproduced and the `0.0.0.0` case passes in `tests/test_http.py`. No auth anywhere. | `Dockerfile`; `server.py` `create_http_app`; `tests/test_http.py` | NOT VERIFIED | Re-verify on the public URL with a client that sends no headers. |
| 6. Streamable HTTP transport | `--transport streamable-http` at `/mcp`, **stateless** (`stateless_http=True`) with **plain JSON responses** (`json_response=True`); GET `/mcp` returns 405, since no event stream is needed. | `server.py:127,140`; E3 | COMPLIANT | Re-verify through the public proxy (no SSE buffering). |
| 7. Every tool works and returns a clear result or error | All three work with the mock provider over HTTP. Errors are clear strings. Domain errors come back as `{"error": ...}` with `isError: false`. No real model has ever been called through the MCP server. | `server.py:67-99`; `tests/test_server.py`; E3, E8 | PARTIALLY COMPLIANT | One end-to-end real-model run through the server; optionally raise `ToolError` so domain errors set `isError: true`. |
| 8. No crashing or hanging | Per-call timeout, bounded retries, 120-call job budget (maximum), rejection of empty or truncated replies, 900 s job timeout, bounded queue, crash → generic `internal error (<Type>)`. Not load-tested. The measured local Qwen3:4B team run (2,821.8 s) would hit the 900 s job timeout (fails cleanly, does not hang). | `server.py:52-65`; `provider.py`; `tests/test_server.py:85-102`; E6 | PARTIALLY COMPLIANT | Measure team-job time on the chosen hosted model and set `SEED_JOB_TIMEOUT_S`; concurrent-job smoke test on the public URL. |
| 9. Tools over ~30 s return a job ID immediately | `solve`/`baseline` create the job and return; the pipeline runs in a background task. Holds only while `SEED_SOLVE_WAIT_S` < 30 (default 0). | `server.py:67-80`; E3, E6 | COMPLIANT | Keep `SEED_SOLVE_WAIT_S=0` in production. |
| 10. Second tool checks status and retrieves results | `trace(job_id)` returns status, timestamps, error, stage events and the full result. Works across sessions and restarts. | `server.py:95-99`; `store.py:87-113`; E3 | COMPLIANT | — |
| Must not depend on localhost, laptop, college Wi-Fi, VPN or temporary tunnels | The only real-model configuration is `SEED_BASE_URL=http://localhost:11434/v1`. | `.env` (git-ignored); `docs/REAL_MODEL_SMOKE_TEST.md` | NOT IMPLEMENTED | Hosted model API + always-on cloud host. |

## 2. Chain of Command requirements

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| A. Submit one complete task to the team | `solve(prompt)` starts the full team pipeline as a background job. | `server.py:105-110`; `pipeline.py` `solve` | COMPLIANT | — |
| B. Final answer with supporting sources | `final_text` cites claim ids; `claim_trail` gives evidence, dependencies and verification. With search on, results are stored as `S1…` (title, http(s) URL, snippet, who saw them), `source`-type claims are linked only to results their own specialist saw, `final_text` gains a `Sources:` list, and `source_retrieval` reports what happened. Search is off by default and the SearXNG backend has never been run against a real instance. | `pipeline.py` provenance helpers; `tests/test_provenance.py` (fake search) | PARTIALLY COMPLIANT | Decide whether to deploy SearXNG; if not, judges get claim evidence and an explicit "search disabled" note, not URLs. |
| C. Inspect which agent did which work | Merged with PR #3: plan, raw planner/extractor/specialist/writer output, `specialist_runs`, `stages`, messages with `from`/`to`, per-claim events, `usage.per_agent` and `call_log`. Large sections are paged through `trace(job_id, section, page)`. | `pipeline.py` `_trail`; `trace_view.py` | COMPLIANT | Re-check on the public endpoint. |
| D. Status and results for long-running tasks | `trace(job_id)` reports `queued`, `running`, `completed`, `failed` or `interrupted` with `done`, timestamps and lifecycle events; failed and interrupted jobs carry `partial_result`. | `store.py`; `server.py` `_run`; `tests/test_http.py` | COMPLIANT | — |
| E. Same task with a single agent | `baseline(prompt)` runs the single generalist prompt on the same model, as an async job. `solve` also returns its own single-agent draft as `baseline_answer`. | `server.py:112-115`; `pipeline.py:336-346` | COMPLIANT | — |

### Are the three tools sufficient?

| Question | Answer | Evidence |
|---|---|---|
| Does `solve` start the team and return a handle quickly? | Yes: 0.113 s over HTTP (mock), 0.092 s with a 2 s-per-call provider. | E3, E6 |
| Does `baseline` behave the same way? | Yes, same `JobService.start` path. Note: with `SEED_CONCURRENCY=1` a baseline waits behind a running solve job. | `server.py:112-115`; E6 |
| Does `trace` give status *and* results? | Yes. | `store.py:87-113`; E3 |
| Does `trace` give agent-level history? | Yes, at claim level on `main`; per-call and raw per-agent output only with PR #3. | section 6 |
| Does `trace` give claim evidence and sources? | Evidence yes; source URLs no. | section 6 |
| Can the final answer be read without reconstruction? | Yes: `result.final_text` (rendered with claim tags) and `result.final_answer` (structured). On fallback, `final_text` is the disclosed baseline and `fallback` says why. | `pipeline.py` `solve` |

Conclusion: **the three tools are sufficient**. The gaps are in what they return (sources,
failed-job traces, queued state, payload size) and in deployment, not in the tool set.

## 3. Public endpoint and transport

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| Endpoint path `/mcp` | SDK default `streamable_http_path="/mcp"`. | SDK `mcpserver/server.py:1118` | COMPLIANT | Proxy must forward `/mcp` unchanged. |
| Deployable as `https://your-domain.example.com/mcp` | Possible: run with `--host 0.0.0.0 --port $PORT` behind TLS. Not done. | E5 | NOT VERIFIED | Deploy and test. |
| Host and port configuration | `SEED_TRANSPORT`, `SEED_HOST` (default `127.0.0.1`) and `PORT` (default 8000) from the environment; the image sets `streamable-http` / `0.0.0.0` / 8000. Invalid values give a clear startup error. | `server.py` `main`; `Dockerfile` | COMPLIANT | — |
| Tool registration | Exactly `solve`, `baseline`, `trace`. | `tests/test_server.py:33-37`; E3 | COMPLIANT | — |
| Tool descriptions | Rewritten for an external assistant: what each tool does, that a job id comes back immediately, that a team job takes minutes, poll every 15–30 s until `done`, what the result contains; parameter descriptions in the schema. | `server.py` descriptions | COMPLIANT | — |
| Input schemas | `prompt: string` (required), `job_id: string` (required). Length limits are enforced in code, not in the schema. | E3 | COMPLIANT | Optional: `maxLength` in the schema. |
| Output formats | Structured JSON plus text. Traces above `SEED_MAX_TRACE_BYTES` (40,000) replace their largest sections with explicit stubs and a `truncated` notice; `trace(job_id, section, page)` pages them back. Measured mock sizes are in `docs/MCP_DEPLOYABILITY_REPORT.md`. Real-model sizes not measured. | `trace_view.py`; `server.py` `trace` | COMPLIANT | Measure one real trace after deployment. |
| Error handling | Clear strings; internals never leak; SDK validation errors set `isError`. | `server.py:63-65`; `tests/test_server.py:85-93`; E8 | COMPLIANT | — |
| Long-running job handling | Background `asyncio` task per job, semaphore on running jobs, queue cap `4 × SEED_CONCURRENCY`. Jobs live in the server process, so the host must be one always-on instance. | `server.py:35-80` | COMPLIANT | Host must not scale to zero or throttle CPU between requests. |
| SQLite persistence | WAL, parameterised SQL, events written as stages finish. Completed jobs survived a restart, including in CI on a root-owned bind mount with the container started as root (Railway's model): the entry point gives `/data` to 10001 and drops root. | `store.py`; `seed_chain/entrypoint.py`; `tests/test_entrypoint.py`; E3 | COMPLIANT | On the host: SQLite on a persistent volume, one process. |
| Job status transitions | `queued` → `running` (only when a worker starts) → `completed` / `failed` / `interrupted`; terminal states never overwritten; old databases migrated in place. | `store.py`; `tests/test_lifecycle.py` | COMPLIANT | — |
| Automated HTTP tests | `tests/test_http.py` runs the production ASGI app over real HTTP with the official client; CI runs it as its own step and also builds the container and smoke-tests it. | `tests/test_http.py`; `.github/workflows/ci.yml` | COMPLIANT | — |
| MCP Inspector for local testing | Not installed; Node is available. | E11 | NOT VERIFIED | Optional: `npx @modelcontextprotocol/inspector` (downloads the package). |

**Missing automated HTTP tests** (all can use the mock provider):

1. Start the real Streamable HTTP server on a free port and list exactly three tools.
2. `solve` → poll `trace` → `completed`, over HTTP.
3. `trace` from a second MCP session returns the same job.
4. A completed job survives a server restart on the same database file.
5. A server bound to `127.0.0.1` returns 421 for a foreign `Host`, and one started with `--host 0.0.0.0` returns 200. This catches the proxy error before deployment.
6. Queue-full, over-long prompt and unknown job id come back as clear errors over HTTP.
7. A size budget for the `trace` payload of a mock solve job.
8. A post-deploy smoke script that runs the same checks against the public URL with no auth headers. Run it by hand, not in CI.

## 4. No-authentication requirement and public-demo safety

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| No login page, judge API key, bearer token or permission blocking | None in the app. | `server.py:103`; E3 | COMPLIANT | Keep platform auth off; re-verify publicly. |
| No IP or country blocking | None in the app; platform or WAF settings unknown. | — | NOT VERIFIED | Check the chosen platform's defaults. |
| Upstream model credentials stay server-side | `SecretStr`, sent only as `Authorization` to the configured base URL. Error text carries only HTTP status or exception type. The key is never in traces. A fallback key is never sent to a different base URL. | `config.py:14,72-73`; `provider.py:89-141`; `tests/test_security.py:84`; `tests/test_server.py:85-93` | COMPLIANT | Store the key in the platform's secret store, never in the image. |
| Input size limits | 20,000-character prompt; HTTP request body capped at `SEED_MAX_REQUEST_BYTES` (default 262,144 bytes, HTTP 413 above it); `job_id` 10–64 characters. | `server.py` `start`/`trace`/`create_http_app`; `config.py`; `tests/test_http.py` | COMPLIANT | — |
| Job execution budgets | 120 calls per job (maximum), 6 tasks, 24 claims (first verification pass 92 calls, checked at startup), 1 communication round, 2 revisions, per-call and per-job timeouts. | `config.py:24-39` | COMPLIANT | — |
| Global spend cap (no-auth endpoint) | `SEED_MAX_JOBS_PER_DAY` (default 100, persistent, per UTC day, atomic) bounds daily model calls to jobs × `SEED_MAX_CALLS_PER_JOB`. A provider-side hard limit is still needed: anyone can use up the daily quota. | `store.py` `create`; `server.py` `start` | PARTIALLY COMPLIANT | Set a hard spending limit on the provider account (external configuration). |
| Queue capacity | `4 × SEED_CONCURRENCY` jobs in the process. | `server.py:72-73`; `tests/test_security.py:94`; E6 | COMPLIANT | — |
| Concurrency limits | One setting bounds both concurrent jobs and model calls per job (up to `concurrency²` calls in flight). With `1`, a baseline waits behind a long solve. | `server.py:36-46` | PARTIALLY COMPLIANT | Production `SEED_CONCURRENCY` ≥ 2, sized to the provider's rate limit. |
| Timeouts | Per call `SEED_TIMEOUT_S`, per job `SEED_JOB_TIMEOUT_S` (900 s). 429 and 5xx retried with 1–2 s backoff, `Retry-After` ignored. | `provider.py:94-141`; `server.py:57-60` | PARTIALLY COMPLIANT | Set the job timeout from a measured hosted-model run; consider honouring `Retry-After`. |
| Data isolation between jobs | Separate `Runner`, `Pipeline` and `TeamState` per job. 128-bit job ids are the only access right. No listing tool. The prompt is not returned by `trace`. | `server.py:40-50`; `store.py:55`; `tests/test_server.py:105-119` | COMPLIANT | — |
| Public demo isolated from development data | Only by configuration: `SEED_DB_PATH` selects the database. No retention or purge. | `config.py:34`; `docs/security-model.md` | PARTIALLY COMPLIANT | New database file on the host's volume; separate API key with its own limit; never copy local `*.db` or `results/`; purge policy. |
| Secret redaction | As above, plus `.env` is git-ignored and unexpected exceptions are stored as `internal error (<Type>)`. | `.gitignore`; `server.py:63-65` | COMPLIANT | — |
| Existing docs consistent with no-auth rule | `docs/security-model.md` and `README.md` now describe a public HTTPS endpoint with no authentication and server-side-only provider credentials. | `docs/security-model.md`; `README.md` | COMPLIANT | — |

## 5. Model hosting

> **Update 2026-11-28 (branch `hosted-provider-integration`):** the defaults now target OpenRouter
> (`https://openrouter.ai/api/v1`, `qwen/qwen3-14b` for every runtime role and the baseline). The
> evaluation judge is `google/gemini-3.8-flash` on its own key, `SEED_JUDGE_API_KEY`. Tavily web
> search was added (`SEED_SEARCH=tavily`), and `seed-chain-preflight` is an offline configuration
> check. **Implemented and mock-tested only.** No OpenRouter or Tavily request has been made, no
> key exists, and the rows below stay NOT VERIFIED for live use. See
> `docs/MP6_PROVIDER_INTEGRATION_REPORT.md`.

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| Model reachable from a public server | Development only: Ollama + Qwen3:4B at `http://localhost:11434/v1`. | `.env` (ignored); `docs/REAL_MODEL_SMOKE_TEST.md` | NOT IMPLEMENTED | Option A below. |
| Provider abstraction supports a hosted OpenAI-compatible API | `OpenAICompatibleProvider`: `POST {SEED_BASE_URL}/chat/completions`, bearer key, optional `response_format=json_object`, usage parsing. | `provider.py:69-141`; `config.py` | COMPLIANT | — |
| Hosted provider tested | OpenRouter adapter behaviour is mock-tested (`tests/test_hosted_providers.py`); no live OpenRouter call has been made. | — | NOT VERIFIED | One owner-approved test job on `qwen/qwen3-14b` with key A. |
| Model hosted in the same cloud (Option B) | None. | — | NOT IMPLEMENTED | Not recommended (see the deployment plan). |
| Model capacity for the pipeline | Qwen3:4B on the laptop: 4,096-token context, ~17 tokens/s, JSON retries on planner and extractor, a 2,821.8 s team job. | `docs/REAL_MODEL_SMOKE_TEST.md` | NOT VERIFIED | Pick a model with a larger context window and reliable JSON output; measure one job. |

Options A and B are compared in `docs/MCP_DEPLOYMENT_PLAN.md`. Recommendation: **Option A**, a hosted
OpenAI-compatible API.

## 6. Source and trace requirements

Status is for `main`; the "Current implementation" column says where PR #3 differs.

| Requirement | Current implementation | Evidence in code | Status | Required action |
|---|---|---|---|---|
| Source URLs | With search on: stored per source (`http(s)` only, never invented) and linked to claims only when cited and actually shown. Off by default. | `pipeline.py` `_register_sources`, `_link_sources`; `tests/test_provenance.py` | PARTIALLY COMPLIANT | Needs a deployed search backend to produce any URL. |
| Source titles or descriptions | Title (flattened to one line, brackets removed) and snippet stored as the search tool returned them. Off by default. | same | PARTIALLY COMPLIANT | Same. |
| Claim IDs | `C<n>` on every claim; final sentences cite them. | `contracts.py:21,161-164` | COMPLIANT | — |
| Claim evidence | `evidence.type` (`given`, `source`, `calculation`, `derivation`, `knowledge`, `assumption`), `detail`, `expression`. | `contracts.py:67-71` | COMPLIANT | — |
| Evidence dependencies | `evidence.depends_on` (claim ids). | `contracts.py:71` | COMPLIANT | — |
| Specialist contributions | Claims tagged by task plus raw output per run in `specialist_runs` (PR #3, merged). | `pipeline.py` `_trail` | COMPLIANT | — |
| Blind-verification questions | `claim_trail[].events[]` `verify.question`; PR #3 also logs rejected (leaking) questions. | `pipeline.py:728-748,794-801` | COMPLIANT | — |
| Verifier answers | `verify.blind_answer` (answer, basis, confidence). | `pipeline.py:794-801` | COMPLIANT | — |
| Comparison verdicts | `verify.comparison` (verdict, reason) plus Python numeric check. | same | COMPLIANT | — |
| Claim decisions | `decision` events per claim; top-level `decisions`. | `pipeline.py:891-993` | COMPLIANT | — |
| Revision history | `versions[]` and `revision` events (outcome, round, text). | `pipeline.py:955-975` | COMPLIANT | — |
| Final writer output | Filtered `final_answer`, `removed_sentences` and the raw draft in `writer_output`. | `pipeline.py` `_write` | COMPLIANT | — |
| Leak-check decisions | Every per-sentence verdict in `leak_check`, plus removed sentences with reasons. | `pipeline.py` `_write` | COMPLIANT | — |

### Evaluation trace vs MCP runtime trace (not the same thing)

| | Evaluation results file (`results/*.json`, harness) | MCP `trace(job_id)` (SQLite) |
|---|---|---|
| Who sees it | Developers only; never served over MCP | Anyone holding the job id |
| Team trace | `arms.team.trace` = the pipeline result minus usage and latency (PR #3) | `result` = the full pipeline result, usage included |
| Per-call usage | `call_log`, `per_agent` (PR #3) | Same keys inside `result.usage` (PR #3) |
| Judge outputs | Unsupported-claim judge, pairwise judge, key-point coverage | None |
| Live progress | Checkpoint `progress` (stage, running arm, calls so far) | Coarse stage events only: `plan`, `baseline`, `extract`, `specialists`, `communication`, `consistency`, `decide`, `write`, `fallback` |
| Failed run | Partial trace and usage kept | `partial_result`: everything recorded before the stop, usage and error; unreached stages `not_executed` |

### Sources without search

Without search the application can still say, for every sentence, which claims support it. For each
claim it also shows whether the evidence was given in the prompt, calculated (and checked by Python),
derived from other claims, model knowledge, or an assumption, and whether a blind verifier
independently agreed. That is useful for self-contained tasks, where the data is in the prompt. It
is not a citation of external sources. For research tasks that need web sources you must configure
`SEED_SEARCH=searxng` and `SEED_SEARCH_URL` (a reachable SearXNG instance with JSON output).
Retrieved results are stored in the trace (`sources`, `source_retrieval`) and linked to claims;
this is tested with mocked search responses (`tests/test_provenance.py`). A real SearXNG instance
has never been tested.

## 7. Asynchronous execution

| Step | Current implementation | Evidence | Status | Required action |
|---|---|---|---|---|
| 1–3. `solve` creates a job and returns its id promptly | Yes. | E3, E6 | COMPLIANT | Public re-check. |
| 4. Job runs independently | Background task in the server process; keeps running after the MCP request ends or the session closes. | `server.py:75-77`; E3 (new-session trace) | COMPLIANT | The host must keep the process and CPU running between requests. |
| 5–6. `trace` returns running or completed | Yes, with `queued` distinguished from `running`. | `tests/test_http.py` | COMPLIANT | — |
| 7. Final answer and trace stay accessible | In SQLite indefinitely; survived a restart. | E3 | COMPLIANT | Persistent volume on the host (NOT VERIFIED there). |
| `baseline` follows the same pattern | Yes. | E3, E6 | COMPLIANT | — |
| Persistence across restart | Completed and failed jobs persist; running jobs are not resumed. | `store.py:47-52` | COMPLIANT | — |
| Interrupted jobs reported honestly | Status `interrupted` (a terminal state, `done: true`) with error `interrupted: the server restarted before this job finished` (or `... shut down ...`), plus `partial_result` when anything was recorded. | `store.py` startup recovery; `server.py` `_run`; `tests/test_lifecycle.py` | COMPLIANT | — |
| Real-model duration fits the job timeout | Local Qwen3:4B team arm: 2,821.8 s (~47 min) vs a 900 s default timeout. | `docs/REAL_MODEL_SMOKE_TEST.md` | NOT VERIFIED | Measure on the hosted model; set `SEED_JOB_TIMEOUT_S` with margin. |

## 8. GitHub and submission

| Requirement | Current implementation | Evidence | Status | Required action |
|---|---|---|---|---|
| Repository shared with `tech@seedglobaleducation.com` | Private repo; only collaborator `manii376`; no pending invitations. | E9 | NOT IMPLEMENTED | Owner sends the invite (Settings → Collaborators → Add people → the email). Not done in this audit. |
| No ZIP instead of repository access | — | — | NOT APPLICABLE | Share the repository itself. |
| Slides, document and/or demo recording | Nothing in the repository. Material elsewhere was not checked. | — | NOT VERIFIED | See `docs/SUBMISSION_CHECKLIST.md`. |
| Google Form submission | Form not yet received. | — | NOT VERIFIED | Prepare answers in advance. |
| Mentor call booked and attended | Booking link sent separately; not visible here. | — | NOT VERIFIED | Owner books and attends. |

## 9. PR #3 (`evaluation-observability`)

| Check | Result |
|---|---|
| GitHub state | OPEN, not draft, mergeable (`CLEAN`) |
| Latest commit | `73dac7736e09e429d286b959bc99442b3609f609` "Evaluation observability and metric integrity" |
| CI | `test` (ruff, format, pytest) SUCCESS, completed 2026-11-27 13:14:47 UTC |
| In `main`? | No. `main` is `646717b`. Not merged in this audit. |
| Update | Merged normally on 2026-11-27 14:44 UTC as merge commit `71ed036`, after an independent security review found no critical, high or medium issues. |

**Effect on the MCP runtime trace.** `server.py` and `store.py` are unchanged, so the tool set,
envelopes, status values and persistence are the same. The `solve` result is a superset of
`main`'s: all existing keys are kept, and it adds `stages`, `planner_output`, `extractor_output`,
`specialist_runs`, `consistency_runs`, `writer_output` and `leak_check`. `usage` gains
`calls_without_usage`, `failed_calls`, `call_log` and `per_agent`, and claim events can include
`question_rejected`. The mock trace grows from 22 KB to 56 KB of text (E7). A failed MCP job still
stores `result: null`: `Pipeline.partial_trace()` exists but `JobService` does not call it. (Fixed on `mcp-deployability`: failed and interrupted jobs now store `partial_result`.)
