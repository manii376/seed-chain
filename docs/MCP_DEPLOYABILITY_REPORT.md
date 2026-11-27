# MCP deployability report — branch `mcp-deployability`

Date: 2026-11-27. Base: `main` at `71ed036`, which includes PR #3 (evaluation observability),
merged in this phase after an independent security review found no critical, high or medium
issues and CI passed.

**Scope.** This makes the existing application deployment-ready: code-complete, mock-tested and
container-ready. **Nothing is publicly deployed.** No hosting or model credits were bought, no paid
provider was connected and no real model was called. Public hosting, external connectivity and
judge-client compatibility are therefore **not** complete.

Status labels used below:

| Label | Meaning |
|---|---|
| Implemented and tested locally | Code exists and automated tests with the mock provider pass on this machine. |
| Implemented and tested in CI | Verified by the GitHub Actions run on PR #4 (Ubuntu, mock provider), not on this machine. |
| Implemented but not tested | Code or configuration exists; nothing here has executed it. |
| Not implemented | No code or configuration exists. |
| Requires external configuration | Needs an account, a host or a setting outside this repository. |

## Summary

| # | Area | Status |
|---|---|---|
| 1 | Docker deployment | Implemented and tested in CI (built, smoke-tested, restarted and stopped on GitHub Actions; not built on this machine, where the Docker daemon is off) |
| 2 | MCP SDK pinning (`mcp==2.3.0`) | Implemented and tested locally |
| 3 | Streamable HTTP integration tests | Implemented and tested locally; the 0.0.0.0 bind case tested in CI |
| 4 | Host-header behaviour (421) | Implemented and tested locally |
| 5 | Job lifecycle with `queued` and `interrupted` | Implemented and tested locally |
| 6 | Partial traces through MCP | Implemented and tested locally |
| 7 | Tool descriptions | Implemented and tested locally |
| 8 | Request-body and daily job limits | Implemented and tested locally; provider spending limit requires external configuration |
| 9 | Source provenance | Implemented and tested locally with a fake search tool; a real search backend requires external configuration |
| 10 | Trace size measurement and paging | Implemented and tested locally (mock workloads only) |
| 11 | Security findings | 4 medium and 6 low found by the review; fixed or documented below |
| 12 | README and security-model updates | Done |
| 13 | Tests and CI | 431 passed, 2 skipped locally; CI on PR #4: both jobs passed |
| 14 | Remaining deployment dependencies | Requires external configuration |
| 15 | Branch and pull request | `mcp-deployability`, PR #4 (open, not merged) |

## 1. Docker deployment

**Status: Implemented and tested in CI.** The Docker CLI is installed here, but its daemon is not
running, and it was not started (high memory use on this machine), so the image has not been built
locally. On PR #4 the CI `container` job (run 46025495425, commit `ccf85f6`) did the following:
- built the image;
- ran it with the mock provider and a named volume;
- passed `mcp_smoke.py --solve` (baseline and solve job ids returned in 0.05 s and 0.01 s, both
  completed);
- confirmed UID 10001 and that `/app` has no `.env`, `tests` or `docs`;
- returned a completed job after `docker restart`;
- saw `docker stop` exit with code 0.

- `Dockerfile`:
  - **Base image:** `python:3.12.16-slim-trixie`, pinned by digest `sha256:191083cd…`. The
    digest was verified against Docker Hub on 2026-11-27.
  - **Dependencies:** `pip install -r requirements.lock` in its own layer.
  - **Code:** `seed_chain/` and `prompts/` are copied to `/app` with `PYTHONPATH=/app`. Prompts
    are loaded relative to the package, so a wheel install would lose them.
  - **User:** non-root UID 10001, with `/data` owned by it.
  - **Environment:** `SEED_TRANSPORT=streamable-http`, `SEED_HOST=0.0.0.0`, `PORT=8000`,
    `SEED_DB_PATH=/data/seed_chain.db`.
  - **Process:** exec-form `CMD ["python", "-m", "seed_chain.server"]`.
  - **Not included:** no `VOLUME` (some platforms reject it), no secrets, no build tools.
- `.dockerignore` is an allowlist (`*`, then `seed_chain/`, `prompts/`, `requirements.lock`). Even
  so, `.env`, `*.db`, `results/`, `.git/`, `.venv/`, `.codex/`, `.claude/`, `tests/` and `docs/`
  never reach the build context.
- **Startup:** `PORT` is read from the environment, and the server listens on `0.0.0.0` inside the
  container. Streamable HTTP is served at `/mcp`, stateless with JSON responses. Local development
  keeps `127.0.0.1` as the default.
- **Shutdown:** on SIGTERM, uvicorn stops gracefully (`timeout_graceful_shutdown=2`). Jobs still
  queued or running are recorded as `interrupted` with their partial trace. After a hard kill,
  startup recovery marks them `interrupted` on the next start.
- **Persistence:** SQLite lives at `/data/seed_chain.db`. Mount a writable block-storage volume
  there. If the path cannot be opened, the server logs one clear line and exits 1.
- **Static validation:** `tests/test_container.py` checks the pinned digest, the non-root `USER`,
  that there is no `VOLUME`, the exec-form `CMD`, the `ENV` defaults, that no secret-looking
  `ENV`/`ARG` exists, the allowlist and the lock. A real `docker build` test runs only with
  `SEED_TEST_DOCKER=1` and a running daemon. It was skipped here.

## 2. MCP SDK version and pinning

**Status: Implemented and tested locally.**
- **pyproject:** `pyproject.toml` pins `mcp==2.3.0` and declares `uvicorn>=0.31.1`, because the
  server imports uvicorn directly.
- **Lock file:** `requirements.lock` pins all 33 runtime packages to the versions the tests run on
  (for example `mcp==2.3.0`, `uvicorn==0.54.0`, `starlette==1.10.0`, `pydantic==2.14.4`,
  `httpx==0.29.0`). It comes from `uv pip compile pyproject.toml --universal --python-version 3.12`
  and has no hashes.
- **CI:** installs with `-c requirements.lock`, so the tests run on the same versions as the image.

## 3. HTTP tests and actual results

**Status: Implemented and tested locally.** `tests/test_http.py` has 17 tests. They run the exact
production ASGI app (`create_http_app`) under uvicorn on a real socket and use the official
`mcp.Client` and raw `httpx`. A response spy asserts that no 401 or 403 is ever returned unless the
test expects one.

| Required case | Test (in `tests/test_http.py` unless noted) | Result |
|---|---|---|
| Server starts, endpoint reachable, initialization, no auth | `test_initialize_and_tools_list_over_http_without_auth` | pass |
| Tool discovery, descriptions, input schemas | same | pass |
| `solve` and `baseline` accept a task (mock) and return a job id quickly (< 1 s with a 2 s-per-call model) | `test_solve_and_baseline_return_a_job_id_quickly_with_a_slow_model` | pass |
| `queued`, `running`, `completed` reported accurately | `test_trace_reports_queued_running_and_completed` | pass |
| Job timeout excludes queue time | `test_job_timeout_excludes_time_spent_queued` | pass |
| Failed job information and partial results | `test_failed_job_keeps_completed_stages_in_partial_result`, `test_failed_baseline_partial_result_has_the_baseline_shape` | pass |
| Unknown job id | `test_unknown_job_id_is_a_clear_error` | pass |
| New client session; server restart | `test_jobs_survive_new_sessions_and_a_restart` | pass |
| Default localhost Host behaviour (421 / 403) | `test_localhost_app_rejects_foreign_host_and_origin` | pass |
| 421 addressed (0.0.0.0 settings accept any Host and Origin) | `test_all_interfaces_app_accepts_any_host_and_origin` | pass |
| Real entry point, port from `PORT` | `test_entry_point_serves_on_port_from_env` | pass |
| Binding a socket to 0.0.0.0 | `test_entry_point_binds_all_interfaces` | **skipped locally** (would open a Windows firewall prompt); runs in CI |
| Malformed requests (invalid JSON, wrong Content-Type, unknown method, bad arguments, invalid UTF-8) | `test_malformed_requests_get_clear_errors_and_the_server_keeps_serving` | pass |
| Oversized requests rejected (413, with and without Content-Length) | same | pass |
| Daily limit through the tools | `test_daily_limit_through_the_tools` | pass |
| Large trace bounded and pageable over HTTP | `test_large_trace_is_bounded_and_pageable_over_http` | pass |
| GET `/mcp` → 405, `/healthz` → 200 | `tests/test_hardening.py::test_get_endpoints_health_check_and_no_event_stream` | pass |

`scripts/mcp_smoke.py URL [--solve]` connects with no auth, checks the three tools, runs
`baseline` (and optionally `solve`) and polls `trace` until done. CI runs it against the container.
After deployment, run it by hand against the public URL.

## 4. Host-header behaviour

**Status: Implemented and tested locally.**
- **Localhost binding:** when the app is built for `127.0.0.1` (the local default), the MCP SDK
  turns on DNS-rebinding protection. A foreign `Host` header gets HTTP 421 "Invalid Host header"
  and a foreign `Origin` gets 403. Both are reproduced by tests.
- **Container binding:** the container sets `SEED_HOST=0.0.0.0`, so the check is off and the same
  requests return 200. That is correct for a public server behind TLS and a proxy.
- **Default container settings:** no 401, 403 or 421 path remains.

## 5. Job lifecycle and queued state

**Status: Implemented and tested locally.**
- **States:** `queued` → `running` → `completed` | `failed` | `interrupted`.
  - A job is created `queued`.
  - It becomes `running` only when a worker slot is free; `store.start` runs inside the
    concurrency semaphore.
  - The job timeout starts at that point, not while the job waits.
- **Records:** every transition writes a timestamped lifecycle event (`job_queued`, `job_started`,
  `job_completed`, `job_failed`, `job_interrupted`) and the columns `started_at`/`finished_at`.
- **Integrity:** terminal states are never overwritten.
- **`trace` output:** `done`, `started_at`, `finished_at` and `partial_result` are added; existing
  keys keep their meaning, and `result` is still set only for completed jobs.
- **Migration:** databases created before this change are migrated in place on first open, keeping
  job ids and events. Old `failed: interrupted…` rows become `interrupted`.
- **Lifecycle control:** deterministic Python only; no LLM is involved.

## 6. Partial trace functionality

**Status: Implemented and tested locally.** Failed and interrupted jobs store `partial_result`.
For `solve` it contains everything recorded before the stop:
- the plan and the raw planner output;
- the baseline draft;
- the raw extractor output and the claims with their evidence and dependencies;
- specialist runs with raw outputs, gaps and messages;
- verification questions, blind answers and comparer verdicts;
- consistency runs, decisions and revisions;
- the writer output, leak-check results and removed sentences;
- sources;
- usage (with per-call `cached_tokens` removed) and the error.

Stages are labelled `completed`, `partial`, `failed`, `skipped`, `incomplete` or `not_executed`;
nothing is filled in for work that did not happen. Baseline jobs get a baseline-shaped partial
result, and a job that never started gets `null`. Error text never contains API keys, file paths
or environment details; unexpected errors read `internal error (<Type>)`.

## 7. Tool description changes

**Status: Implemented and tested locally.** There are still exactly three tools.
- **`solve`:** says it submits to the full team, returns a job id immediately, usually takes
  several minutes, that the caller should poll `trace` every 15–30 s until `done`, and what the
  result contains.
- **`baseline`:** says it is one generalist agent without the specialist pipeline, returns
  promptly, can still take a while, and is read with `trace`.
- **`trace`:** lists the five statuses and `done`, the result and `partial_result`, the polling
  interval, the unknown-id error and how to page large traces.
- **Parameters:** each has a description in the input schema.
- **Interface addition:** `trace` gained two optional parameters, `section` and `page`, for paging
  large traces (section 10). `trace(job_id)` behaves as before, and `job_id` is still the only
  required argument.

## 8. Request and daily job limits

**Status: Implemented and tested locally.** The provider spending limit requires external
configuration.

| Control | Setting (default) | Verified behaviour |
|---|---|---|
| HTTP request body | `SEED_MAX_REQUEST_BYTES` (262,144) | 413 before parsing, with or without Content-Length |
| Prompt size | `SEED_MAX_PROMPT_CHARS` (20,000) | clear error; no job created |
| Invalid text | — | prompts that are not valid UTF-8 are rejected; lone surrogates in model or search text are replaced |
| Queue | 4 × `SEED_CONCURRENCY` (16) | "server busy" error; quota not used |
| Daily jobs | `SEED_MAX_JOBS_PER_DAY` (100; 0 = off) | counted in SQLite per UTC day (survives restarts); atomic under concurrent submissions (8 threads on 2 connections never exceed it); plain-language error naming the reset time; `trace` polling never counted; no job is silently dropped |
| Model calls per job | `SEED_MAX_CALLS_PER_JOB` (300) | team stops and discloses the baseline (`fallback`) |
| Job wall clock | `SEED_JOB_TIMEOUT_S` (900) | `failed` with `partial_result`; queue time excluded |
| Model concurrency | `SEED_CONCURRENCY` (4) | bounds running jobs and calls per job |
| Trace size | `SEED_MAX_TRACE_BYTES` (40,000) | section 10 |
| Database growth | — | not capped: about 15–210 KB per mock solve job; no retention purge (see section 14) |

- **Why a default of 100 per day:** it is enough for a judging panel to try many tasks, and it
  limits a runaway client to 100 × 300 = 30,000 model calls a day. Upstream HTTP requests can
  reach × (`SEED_MAX_RETRIES` + 1) of that, because transport retries are not counted as calls.
- **It is a backstop, not a spending cap.** Anyone can use up the quota, which then locks judges
  out until 00:00 UTC.
- **Hourly cap considered and not added:** the security review suggested one. It would refuse
  legitimate bursts during a judging session just as often as it slowed abuse. Raise the daily
  limit for the judging window if needed.
- **The real cost control is a hard spending limit on the provider account.** That requires
  external configuration.
- **No authentication, IP blocking or geo-blocking was added.**

## 9. Source provenance

**Status: Implemented and tested locally with a fake search tool.** A real search backend requires
external configuration.

- **Recording search results:** every result (specialist, gap-tool or verifier search) becomes
  `S1`, `S2`… in `result.sources`, holding the title, snippet, URL and who retrieved it with which
  query. The title is flattened to one line with brackets removed. Only plain `http(s)` URLs are
  kept; anything else is stored as `null`.
- **What specialists see:** results arrive with ids. The specialist prompt asks them to put the id
  in `evidence.detail`.
- **When a claim counts as sourced:** a `source`-type claim is linked only if its evidence cites
  the id or URL of a result its own specialist was shown.
  - If it is, Python appends `[provenance: S1 = <title> <url>]`.
  - Otherwise Python appends `[provenance: no retrieved source matches this citation; treat as
    unsourced]`.
  - Claims extracted from the baseline draft can never be linked; it was written without tools.
  - Model-written fake provenance notes are stripped first.
  - The CLAIM schema is unchanged; only `evidence.detail` text is extended.
- **Where it shows:**
  - `claim_trail[].sources` lists the linked ids.
  - Verifier events record `sources_shown`.
  - `final_text` gains a `Sources:` list only for sources linked to claims in the answer.
  - `source_retrieval` reports whether search was on, the counts and a note.
- **With search disabled (the default):** there are no URLs and `final_text` is unchanged. The note
  says "External search is disabled on this server, so no source titles or URLs exist…".
- **Never invented:** no URL is ever made up, and general knowledge is never labelled as sourced.
- **Limitation:** the SearXNG backend has been tested only through a mocked HTTP response, never
  against a real instance. Externally sourced research tasks need a reachable SearXNG with JSON
  output (`SEED_SEARCH=searxng`, `SEED_SEARCH_URL`).

## 10. Actual trace size measurements

**Status: Implemented and tested locally (mock workloads only; no real-model sizes).**
- **How measured:** through the real `JobService` and the in-process MCP client, with the default
  `SEED_MAX_TRACE_BYTES=40000`.
- **Columns:**
  - "Full" is the compact JSON of the stored job.
  - "Returned" is what `trace(job_id)` sends.
  - "MCP response" is the serialised tool result, which carries both structured content and a
    pretty-printed text copy.

| Workload (mock) | Status | Full trace (B) | Returned (B) | Sections paged out | MCP response (B) | MCP text (B) | Claims | Model calls | Trace events |
|---|---|---|---|---|---|---|---|---|---|
| Small (1 task) | completed | 24,372 | 24,372 | 0 | 72,297 | 42,675 | 5 | 28 | 13 |
| Multi-specialist (3 tasks) | completed | 31,645 | 31,645 | 0 | 95,020 | 56,464 | 7 | 38 | 13 |
| Gaps + peer messages (6 tasks) | completed | 141,194 | 31,766 | 3 | 92,139 | 53,745 | 40 | 161 | 13 |
| Claim revisions | completed | 38,344 | 38,344 | 0 | 114,547 | 67,986 | 7 | 53 | 13 |
| Largest (6 tasks, 40 claims, search, revisions) | completed | 208,477 | 24,516 | 4 | 71,245 | 41,306 | 40 | 239 | 13 |
| Failed (timeout mid-pipeline) | failed | 16,701 | 16,701 | 0 | 50,711 | 30,090 | 7 | 18 | 8 |
| Team stopped by provider errors (fallback) | completed | 20,321 | 20,321 | 0 | 59,588 | 34,945 | 6 | 18 | 10 |

- **Largest observed:** the full trace was 208,477 bytes and the largest MCP response 114,547
  bytes. Before paging, the largest mock MCP response was 629,094 bytes.
- **Why paging was added:** a full MCP response is about 3× the compact trace, and real models
  write longer text than the mock. Many MCP clients cap tool output.
- **How it works:**
  - Over the budget, the largest sections are replaced by explicit stubs (`omitted`, `bytes`,
    `items`, `retrieve`), and a `truncated` notice lists them.
  - `trace(job_id, section=..., page=...)` pages them back. Tests check that every section
    reassembles exactly.
  - Status, `final_text`, `final_answer`, `fallback`, `source_retrieval` and errors are never
    omitted, and nothing is deleted.
  - Views of finished jobs are cached, so polling them is cheap.
- **Not measured:** real-model trace sizes. Measure one after deployment.

## 11. Security findings

**PR #3 review (before merge): no critical, high or medium findings.** Its low and info items
were handled on this branch:
- per-call `cached_tokens` stripped from MCP-visible usage (a cross-client prompt-cache side
  channel);
- strict UTF-8, finite-number JSON parsing (NaN, Infinity, lone surrogates and deep nesting are
  invalid JSON);
- non-numeric or infinite token counts treated as "not reported";
- request-building errors reduced to the exception class name;
- `finish_reason` capped at 32 characters;
- trace output bounded by paging (section 10). Stored raw outputs are still bounded only by
  `SEED_MAX_TOKENS`.

**Architecture review: risks adopted into the design.**
- **Migration order:** foreign keys switched off before the transaction, so the events table
  survives.
- **Container defaults:** the app is built with the host value and the transport comes from the
  environment, so the container cannot start in stdio or hit the 421.
- **Stateless HTTP with JSON responses:** no session can expire or be lost on restart, and an
  initialize flood cannot exhaust the session table.
- **Shutdown and storage:** a short graceful-shutdown window, a clear error when the volume is not
  writable, and stop-then-start deploys.

**Public-endpoint review (on this branch): no critical or high findings.**

| Finding | Severity | Resolution |
|---|---|---|
| A large power expression (`2000**100`) crashed the whole job with OverflowError (pre-existing) | Medium | Fixed in `arithmetic._bounded`; tested |
| One client can use the daily quota and the queue | Medium | Documented as a backstop; the provider spending limit is the real control; hourly cap not added (section 8) |
| `trace` did quadratic re-serialisation on the event loop | Medium | Linear size accounting plus a 64-entry cache of finished-job views; tested |
| Search titles and URLs went unescaped into `final_text` | Medium | Titles flattened and bracket-free; URLs must fully match plain `http(s)`; tested |
| GET `/mcp` held idle event streams open | Low | GET `/mcp` returns 405, which the spec allows; `/healthz` added for platform health checks |
| A failed final store write left the job `running` | Low | Logged and swallowed so the worker survives; restart recovery still applies; tested |
| The model could fake a provenance note | Low | Stripped case-insensitively before the real note; tested |
| Non-list trace sections are returned whole | Low | Documented; bounded by `SEED_MAX_TOKENS` |
| Lone surrogates in plain text broke every later `trace` | Low | Replaced in model text and search fields; tested end to end |
| Provider retries are not counted against the call budget | Low | Documented bound × (`SEED_MAX_RETRIES` + 1) |
| Three security-model statements were inaccurate | Docs | Corrected |

**Owner decision needed:** the Docker image has no `--init`. Python is PID 1, so `docker stop`
exits 0, and the CI job asserts that.

## 12. README and security-model updates

**Status: Done.**

`docs/security-model.md` now distinguishes:
1. **The public judge endpoint:** HTTPS, Streamable HTTP, no login, no client API key, no token.
   It explicitly says *not* to put an authenticating proxy, IP allow-list or geo-block in front.
2. **Upstream integrations:** provider credentials are server-side only, held in environment
   variables or the platform's secret store, and never exposed to MCP clients.

It also covers the bind-address and 421 explanation, the public-endpoint controls table, job
states and migration, retention, and stop-then-start deploys.

`README.md` covers:
- the container command;
- the persistent volume and the single-instance rule;
- the no-auth HTTPS connection for judges;
- the new envelope and `trace` format with statuses, `done`, `partial_result`, paging and sources;
- the new variables;
- the honest deployment status ("not publicly deployed yet").

Also updated: `docs/MCP_DEPLOYMENT_PLAN.md`, `docs/SEED_HACKATHON_COMPLIANCE.md`,
`docs/SUBMISSION_CHECKLIST.md`, `docs/BUILD_STATE.md` and `.env.example`. The `.env` loader now
strips inline comments; copying `.env.example` used to put comment text into values.

## 13. Tests and CI

**Local results (Windows, Python 3.12):**
- `pytest -q`: **431 passed, 2 skipped** in 17.6 s (final run). The test engineer's two earlier
  full runs showed no flakes. The skips are the 0.0.0.0 bind test (CI only) and the optional
  Docker build test.
- `ruff check .`: all checks passed.
- `ruff format --check .`: 53 files already formatted.

**New test files:**
- `tests/test_http.py`
- `tests/test_lifecycle.py`
- `tests/test_provenance.py`
- `tests/test_trace_view.py`
- `tests/test_hardening.py`
- `tests/test_container.py`

`tests/test_store.py` and `tests/test_server.py` were updated for the lifecycle contract. One real
bug the tests found (the `truncated` notice could push a view past its limit) was fixed.

**CI (`.github/workflows/ci.yml`):**
- **`test` job:** installs with the lock as constraints, runs lint and format, the unit tests, and
  a separate "MCP Streamable HTTP integration tests" step with `CI=true`, which also runs the
  0.0.0.0 bind test.
- **`container` job:**
  1. builds the image;
  2. runs it with the mock provider and a named volume;
  3. runs `mcp_smoke.py --solve`;
  4. checks UID 10001 and that `/app` has no `.env`, `tests` or `docs`;
  5. checks that a completed job survives a container restart;
  6. checks that `docker stop` exits 0.

**CI result on GitHub** (PR #4, run 46025495425, commit `ccf85f6`): both jobs passed.
- `test`: ruff clean; unit tests 415 passed, 1 skipped (the optional Docker build test); the
  "MCP Streamable HTTP integration tests" step 17 passed, including the real 0.0.0.0 bind test.
- `container`: passed every step in section 1.

## 14. Remaining deployment dependencies

All of these require external configuration:
1. **Host:** a container host meeting `docs/MCP_DEPLOYMENT_PLAN.md` section 2:
   - one always-on instance, with CPU between requests;
   - a writable block-storage volume at `/data`;
   - stop-then-start deploys;
   - no platform authentication.
2. **HTTPS:** a stable public hostname with TLS in front of the container.
3. **Model:** a hosted OpenAI-compatible model API:
   - a dedicated server-side API key;
   - a hard spending limit;
   - one owner-approved test job to confirm compatibility and measure team-job duration, then set
     `SEED_JOB_TIMEOUT_S`. The local Qwen3:4B team job took about 47 minutes.
4. **Search (optional):** a SearXNG instance, only if judges' tasks need web sources.
5. **External testing:** after deployment, `scripts/mcp_smoke.py` from another network and at
   least two MCP clients.
6. **Not implemented:**
   - a job-retention purge (the database grows without limit);
   - honouring `Retry-After` on 429s.
7. **Submission obligations:** see `docs/SUBMISSION_CHECKLIST.md`. Repository sharing, slides,
   video, the Google Form and the mentor call are all with the owner.

## 15. GitHub branch and pull request

- Branch: `mcp-deployability` (from `main` at `71ed036`).
- Pull request: https://github.com/manii376/seed-chain/pull/4 (open, not merged).
