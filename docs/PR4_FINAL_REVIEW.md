# PR #4 final review

PR: https://github.com/manii376/seed-chain/pull/4 (branch `mcp-deployability`)
Reviewed: `330b10b` (as submitted). Fixes from this review: `03259c4`. Final PR head: `cc915e9`.
Merged into `main` as `6fd91d9` (normal merge commit) on 2026-11-28.

**Status: merged; post-merge checks pass (section 10).** **Not deployed, and not yet ready for public
deployment.** The external requirements in section 7 are still open.

## 1. PR state

- The PR is open, not a draft, and mergeable into `main`.
- CI is green on `330b10b` (run 46025719661):
  - `test`: 415 passed, 1 skipped, then 17 passed (the HTTP and Docker tests). Ruff is clean.
  - `container`: build, smoke test `OK`, restart persistence, and graceful stop with `exit code: 0`.
- The PR #3 observability work (`73dac77`, merged as `71ed036`) is in the branch's history.
- The working tree was clean apart from an untracked `.codex/`, which was left alone.
- Every feature claimed in `docs/MCP_DEPLOYABILITY_REPORT.md` was found in the committed code and
  in its tests.

## 2. Design decisions (confirmed in code)

| Decision | Where | Status |
|---|---|---|
| Exactly three tools (`solve`, `baseline`, `trace`) | `server.py` `build_server` | Confirmed; there is no fourth tool. |
| `trace(job_id, section=None, page=1)`; plain `trace(job_id)` still works | `server.py`, `trace_view.py` | Confirmed and tested over HTTP. |
| 100 new jobs per UTC day by default (`SEED_MAX_JOBS_PER_DAY`, 0 disables) | `config.py`, `store.create` | Confirmed. |
| No hourly limit | n/a | None added. |
| Polling does not use quota | `trace` never calls `store.create` | Tested (`test_daily_limit_through_the_tools`). |
| Quota survives restarts | Counted from the SQLite `jobs` table | Confirmed. It depends on `/data` being a persistent volume. |
| Concurrent requests cannot get past the quota | Threading lock plus `BEGIN IMMEDIATE` | Tested with threads and with two stores. |
| An exhausted quota is explained | `DailyLimitReached` message includes the reset time | Tested. |
| No authentication on the public endpoint | `streamable_http_app`, no auth | Tested (`test_initialize_and_tools_list_over_http_without_auth`). |
| Provider spending limit is a separate requirement | `docs/MCP_DEPLOYMENT_PLAN.md` §"Cost control" | Documented. |

## 3. MCP interface

All of the following are covered by the test suite against the real Streamable HTTP app, using the
mock provider:

- Initialization and tool discovery, with schemas (including `section`/`page`, where `page >= 1`).
- `solve` and `baseline` return a `job_id` quickly, even with a slow model.
- Status moves from queued to running to completed. Failed jobs return `error` plus
  `partial_result`. Interrupted jobs are reported as such.
- Completed jobs survive a new session and a server restart (also checked in CI against the real
  container).
- Host configuration:
  - Bound to localhost, the app rejects foreign `Host` and `Origin` headers.
  - Bound to `0.0.0.0`, it accepts any host.
  - `PORT` is read from the environment.
- Oversized input:
  - An HTTP body over `SEED_MAX_REQUEST_BYTES` gets `413`.
  - A prompt over `SEED_MAX_PROMPT_CHARS` gets a tool error.
- Unknown job IDs, malformed JSON-RPC, and an invalid section or page all get clear errors, and the
  server keeps serving.
- Large traces are bounded. Every omitted section can be retrieved through paging.
- `scripts/mcp_smoke.py` runs the full solve → trace workflow through the endpoint alone.

Judges can run the whole Chain of Command workflow using only `/mcp`.

## 4. Docker (CI evidence; Docker was not running on the review machine)

| Check | Result |
|---|---|
| Python 3.12 base | `python:3.12.16-slim-trixie`, pinned by digest |
| Pinned dependencies | `requirements.lock`; `mcp==2.3.0` (also pinned in `pyproject.toml`) |
| Non-root | UID 10001 (CI checks `id -u`) |
| `PORT`, host `0.0.0.0`, `/mcp` | Set by environment defaults in the image; reached by the CI smoke test |
| Persistent data | `SEED_DB_PATH=/data/seed_chain.db`. CI restarts the container on a named volume and the job is still there. |
| Graceful shutdown | Exec-form CMD; `docker stop` exits 0 |
| No secrets in the image | `.dockerignore` allowlist (`requirements.lock`, `seed_chain`, `prompts`). CI checks that `/app/.env`, `tests` and `docs` are absent. |

## 5. Source provenance

- Sources are created only from search-tool results (`_register_sources`). Only plain http(s)
  URLs are kept, and titles are flattened.
- A claim is linked only to results its own specialist was shown (`_link_sources`). A source
  claim citing anything else is labelled unsourced. Model-written `[provenance:` notes are
  removed.
- `final_text` ends with a Python-built source list containing only the sources of cited claims.
  An agent cannot add a URL to that list.
- With search disabled, the pipeline still works, and `source_retrieval` says search is disabled.
- **Outstanding:** SearXNG has been tested only against mocked HTTP responses. No real
  SearXNG instance or other search provider has been tested.
- Note: the model writes the answer sentences themselves. Only the leak checker filters URLs or text
  inside them (auditor N7). Only the `Sources:` block is guaranteed to be clean.

## 6. Security and resource controls

The security-auditor agent ran an independent, read-only review.

**Blockers: none.**

| Control | Finding |
|---|---|
| Public endpoint, no auth | By design. |
| Model credentials | `SecretStr`, held on the server only. The key is never logged and never appears in errors. No redirects are followed. A different base URL never receives the fallback key. **OK** |
| Daily job quota | OK (section 2). |
| Per-job call budget | `max_calls_per_job=300`, checked before every call. **OK** |
| Queue capacity | Rejects above 4 × concurrency jobs in flight, without using quota. A test was added in this review. **OK** |
| Timeouts | Each job has a timeout counted from when it starts running; each model call has its own timeout. **OK** |
| Request body limit | 256 KB by default (413 above it, tested). The security auditor found, by reading the SDK source, that the limit also applies to chunked bodies; that case is not tested. **OK** |
| Trace pagination | Isolated per job. The DoS found in the review is **fixed in `03259c4`**. |
| SQLite | WAL mode, parameterised SQL. On restart, unfinished jobs are marked interrupted. **OK** |
| Error redaction | Clients get fixed-format messages, or `internal error (Type)`. **OK** |
| Host-header validation | Off when bound to `0.0.0.0`. Acceptable: there are no cookies or IP-based trust, and no CORS handler. |

Fixed in `03259c4`:

- **S1:** one anonymous client could tie up the event loop through `trace` on a large finished job.
  The view cache key included `page` even when no section was given, so every `page=N` missed the
  cache. Error replies were also cached and could push real views out of the cache. Now `page` is
  ignored without a section, and error replies are not cached. Tested.
- **S3:** uvicorn had no cap on open connections. `limit_concurrency=64` is now set.

Accepted and documented (not fixed):

- **S2:** one client can use up the global daily quota or fill the queue, and lock judges out
  until 00:00 UTC. A per-client limit would need trusted client IPs (`forwarded_allow_ips`) and
  would change the agreed global-quota design. Mitigations:
  - a provider hard spending limit;
  - a lower `SEED_MAX_JOBS_PER_DAY` if needed;
  - operators raise the limit or restart with a fresh database during judging if abuse occurs.
- **N1:** when one of several parallel model calls fails, its siblings are not cancelled. A few
  extra calls can run after the job has failed; the per-job budget bounds them.
- **N2:** dict sections and single oversized items can exceed `max_trace_bytes`, but never the
  job's own total trace size.
- **N4:** `/data` must be a persistent volume. Never run two replicas on one database file.
- **N5:** no retention policy; the database grows for the length of the event.
- **N6:** the lock file has no hashes; the base image is pinned by digest.
- **N8:** platform logs can contain job IDs and tracebacks. Treat them as sensitive.
- **N9:** a plain-HTTP `SEED_BASE_URL` would send the key in clear text. This is operator
  configuration.
- **N10:** extremely deep model JSON can make that job's own trace unreadable. No other job is
  affected.

## 7. Outstanding external requirements (before public deployment)

1. A hosted OpenAI-compatible model provider, with a dedicated key that has a **hard spending
   limit**.
2. A host with a public HTTPS URL, a persistent volume at `/data`, and one replica.
3. One approved real-model test job against the deployed endpoint. No real-model calls were made
   in this review.
4. Optional: a reachable SearXNG instance, if judged tasks need web sources. This is not yet tested
   against a real instance.

## 8. Test results

- Local, at `03259c4`: `433 passed, 2 skipped`. The 2 skips are the Docker image test (Docker not
  running) and the bind-to-`0.0.0.0` test (skipped on desktops to avoid a firewall prompt). CI runs
  both.
  - `ruff check`: all checks passed.
  - `ruff format --check`: 54 files already formatted.
- CI on `330b10b`: green (section 1). CI on the fix commits: see the PR checks.

## 9. Delivery decision

PR #4 was judged safe to merge once CI passed on the fix commits. CI did pass, and it was then
merged (section 10). It has not been deployed publicly, and nothing was purchased.

## 10. Merge and post-merge verification

**Pre-merge checks**
- The PR head was still `cc915e9`, with no commits added after the review.
- `main` was unchanged at `71ed036`.
- Merge state was `CLEAN`.
- No secrets were found in tracked files or in the PR's commits. `.env.example` has an empty
  `SEED_API_KEY`.

**Merge**
- `gh pr merge 4 --merge --match-head-commit cc915e9` created merge commit `6fd91d9`, with parents
  `71ed036` and `cc915e9`.
- There was no squash, no force-push, and no branch was deleted.
- Local `main` was fast-forwarded to `origin/main` (`6fd91d9`).

**CI, verified in CI**
- PR head `cc915e9` (run 46057044924): `test` and `container` both succeeded.
- Merge commit `6fd91d9` (run 46057490379): both jobs succeeded.
  - `test`: Ruff clean; 417 passed, 1 skipped, then 17 passed (HTTP and Docker tests).
  - `container`: build succeeded, smoke test `OK`, container restart kept the completed job, and
    `docker stop` exited with `exit code: 0`.

**Verified locally on `main` at `6fd91d9`** (Windows, project venv, mock provider):
- Tests: `433 passed, 2 skipped`.
  - Skipped: the Docker build test (Docker not running) and the bind-to-`0.0.0.0` test. CI runs
    both.
- `ruff check`: all checks passed. `ruff format --check`: 55 files already formatted.
- The tests cover:
  - the three tools over Streamable HTTP, with no authentication;
  - trace pagination;
  - the daily limit, across threads and two stores;
  - SQLite persistence across a restart;
  - partial results kept on failed jobs;
  - the container configuration (pinned digest, non-root user, `.dockerignore` allowlist, lock
    file).
- Docker was not built locally. The image build and run evidence comes from CI only.

**Remaining known limitations:** see section 6 ("Accepted and documented") and section 7. In short:
- one client can use up the global daily quota (S2);
- sibling model calls are not cancelled when one fails (N1);
- dict sections can exceed the trace byte limit (N2);
- `/data` must be a persistent volume (N4);
- there is no retention policy (N5);
- the lock file has no hashes (N6);
- SearXNG has not been tested against a real instance;
- no real-model call has been made.

**Public deployment has not occurred.**
