# MCP deployment plan — public judge endpoint

Status (2026-11-28): **code-complete and container-ready for Railway (section 13), not deployed.** The container, HTTP
tests and resource controls from section 11 are implemented on branch `mcp-deployability` (see
`docs/MCP_DEPLOYABILITY_REPORT.md`). Nothing has been deployed, bought or configured. The
requirements come from `docs/SEED_HACKATHON_COMPLIANCE.md`.

Target: `https://<public-hostname>/mcp`. Streamable HTTP, no authentication, reachable from any
network, and independent of the developer laptop.

## 1. Recommended architecture

```
 Judge's MCP client (Claude, Cursor, Inspector, ...)
        │  HTTPS, no auth headers
        ▼
 TLS termination (platform edge, or Caddy on a VM)  ── public hostname, managed certificate
        │  HTTP to the container, Host header preserved (plain JSON responses, no SSE)
        ▼
 seed-chain container — ONE always-on instance
   python -m seed_chain.entrypoint (image env: SEED_TRANSPORT=streamable-http, SEED_HOST=0.0.0.0,
                                  PORT=8000 or the platform's; path /mcp; stateless, JSON responses)
   ├── JobService: background asyncio job per solve/baseline call (queued → running → done)
   ├── SQLite on a persistent volume  (/data/seed_chain.db, the image default)
   └── outbound HTTPS ──► hosted OpenAI-compatible model API  (key from the secret store)
                     └─► optional SearXNG (only if external sources are required)
```

Why one instance: jobs run as `asyncio` tasks inside the server process and SQLite is a local
file. MCP itself is stateless (`stateless_http=True`, `json_response=True`), so no session can
expire, be lost on restart or exhaust a session table, but a second instance would still split the
jobs and the database. One small instance is enough because the model runs elsewhere.

## 2. Hosting requirements

Reject any platform or plan that cannot meet all of these. Check each against the provider's
current documentation before you choose; free tiers often fail 2–4.

1. Runs a long-lived container or Python process (not per-request functions).
2. **Always on**: no scale-to-zero or idle sleep during judging. A sleeping instance kills running
   jobs; on wake they get status `interrupted` (with their `partial_result`).
3. **CPU stays allocated between requests**, since background jobs run after the tool call returns.
4. **Persistent block-storage disk** mounted at `/data` for SQLite (survives redeploys and
   restarts). Not NFS/SMB/object-storage mounts: SQLite's WAL needs reliable locking and shared
   memory. The server runs as UID 10001. A volume it cannot write is either repaired at startup
   (container started as root, as on Railway with `RAILWAY_RUN_UID=0`: section 13) or refused
   with a one-line error.
4a. **Stop-then-start deploys** (never two instances on one database file): a new instance marks
   jobs it finds `queued`/`running` as `interrupted`.
5. Public HTTPS with a stable hostname (a platform subdomain is fine) and automatic certificates.
6. An HTTP idle timeout of at least 60 s. The server answers with plain JSON (no SSE), so proxy
   buffering is not a problem.
7. No platform authentication, IP allow-listing or geo-blocking in front of the service.
8. Encrypted secret or environment-variable storage.
9. Outbound HTTPS to the model provider.

Two fits to evaluate (not chosen, nothing purchased):

- **Container platform** with a mounted volume, a minimum of one running instance and a provided
  HTTPS subdomain.
- **Small Linux VM** running Docker plus Caddy (automatic Let's Encrypt). This needs a DNS name
  pointing at the VM.

Tunnels (ngrok, Cloudflare quick tunnels) and the laptop are excluded by the rules.

## 3. Public HTTPS setup

- **Terminate TLS** at the platform edge or with Caddy. The app itself serves plain HTTP inside
  the host.
- **Start command:** the image's `CMD ["python", "-m", "seed_chain.server"]` with
  `SEED_TRANSPORT=streamable-http`, `SEED_HOST=0.0.0.0` and `PORT` from the environment (default
  8000). Outside the container the same is
  `SEED_TRANSPORT=streamable-http SEED_HOST=0.0.0.0 PORT=8000 seed-chain`.
  - Binding to the default `127.0.0.1` behind a proxy returns HTTP 421 `Invalid Host header` on
    every request. This is reproduced by `tests/test_http.py`.
  - With `0.0.0.0` the SDK's DNS-rebinding check is off, which is correct for a public server.
    `tests/test_http.py` checks that the same request then succeeds.
- **Proxy:**
  - forward `/mcp` unchanged (no path rewrite);
  - keep the `Host` header;
  - pass through the `MCP-Protocol-Version` and `Accept` headers;
  - allow request bodies up to `SEED_MAX_REQUEST_BYTES` (256 KiB by default).
- Caddy example (VM option): `<public-hostname> { reverse_proxy 127.0.0.1:8000 }`, with the
  container published only on `127.0.0.1:8000` of the VM.
- **No CORS headers are sent.** Server-side clients (desktop and cloud assistants) do not need
  them; a browser-only client may. Test with the clients judges are likely to use.

## 4. Model hosting

### Options

| | Option A: hosted OpenAI-compatible API | Option B: model in the same cloud (vLLM/Ollama) |
|---|---|---|
| Reliability | The provider's SLA; we handle 429s and 5xx (bounded retries exist). | We operate it: GPU node, model server, restarts, memory. |
| Latency | Usually far faster than our laptop (not measured). | GPU: fast if sized right. CPU-only: unusable; the laptop CPU run took 2,821.8 s for one team job. |
| Cost | Pay per token, no idle cost. Can be capped with a provider spending limit. | A GPU instance billed for every hour it is up during judging, whether used or not. |
| Model capacity | Large-context models with reliable JSON output are available. | Limited by GPU memory; small models showed JSON retries and truncation (Qwen3:4B, 4,096-token context). |
| Concurrent jobs | Bounded by the provider rate limit; `SEED_CONCURRENCY` sets our side. | Bounded by GPU memory and batching. |
| Compatibility with our code | Direct: set `SEED_BASE_URL`, `SEED_API_KEY`, `SEED_MODEL`. | Direct: `SEED_BASE_URL=http://<model-service>:8000/v1`, empty key. |

**Recommendation: Option A.** It needs no GPU, no model operations and no idle cost, and the code
already supports it. Option B is only worth it if the rules or budget forbid a hosted API.

### Provider compatibility checklist (verify with one owner-approved test call)

`OpenAICompatibleProvider` (`seed_chain/provider.py`) sends:
- `POST {SEED_BASE_URL}/chat/completions`
- `Authorization: Bearer <key>`
- `model`, `messages`, `temperature` (each prompt's own value) and `max_tokens`
- `response_format: {"type": "json_object"}` when `SEED_JSON_MODE=true`

It expects back:
- `choices[0].message.content` as a string
- `usage.prompt_tokens` and `usage.completion_tokens`

The provider and model must accept `temperature` and `max_tokens`. Some reasoning models reject one
or both, and the error would be a non-retried HTTP 400. If JSON mode is unsupported, keep
`SEED_JSON_MODE=false`; the code extracts and repairs JSON either way.

### Cost estimate method (no prices assumed)

- The single measured team job used **21 calls and 57,248 tokens** on a thinking model
  (Qwen3:4B). The baseline used 1 call and 1,344 tokens.
- A non-thinking model should use fewer completion tokens. That has not been measured.
- Cost per job = prompt tokens × input price + completion tokens × output price.
- Set `SEED_PRICE_IN_PER_MTOK` and `SEED_PRICE_OUT_PER_MTOK`, and every result reports
  `usage.estimated_cost_usd`.
- Budget the judging window as (expected judge jobs × cost per job) plus a margin. Set the
  provider's hard spending limit to that amount.

### Exact external dependencies (Option A)

1. A container or VM host meeting section 2, with a persistent volume.
2. A public hostname with a TLS certificate (platform-provided, or your DNS name with Let's Encrypt).
3. A hosted OpenAI-compatible model API account with:
   - a dedicated API key for this deployment;
   - a hard spending limit;
   - rate limits that fit `SEED_CONCURRENCY`.
4. Optional, only if web sources are needed: a reachable SearXNG instance with JSON output. That
   is one more always-on service; the client is tested only with mocked responses.
5. Python dependencies from `pyproject.toml`: `mcp` (2.3.0 audited; pin it), `pydantic`, `httpx`,
   and `uvicorn` through `mcp`.

## 5. Secret management

- **API key:** only `SEED_API_KEY`, set in the platform secret store. Never in the image, the
  repository, `.env` files copied into the image, or logs.
  - The app keeps it as `SecretStr` and sends it only to `SEED_BASE_URL`.
  - Errors contain only HTTP status codes.
- **Separate key:** use a new key for the public deployment, never the development one, so it can
  be revoked and capped on its own.
- **Image contents:** add a `.dockerignore` that excludes `.env`, `.env.*`, `*.db*`, `results/`,
  `.codex/`, `.claude/`, `.venv/` and `.git/`.
- **After judging:** rotate the key.

## 6. Resource requirements

- **Server:** 1 small instance. The app is I/O-bound because the model runs elsewhere.
  - Plan for about 512 MB to 1 GB RAM and a fraction of a vCPU.
  - Measure RSS during the first deployed jobs; this has not been measured.
- **Disk:** a mock `solve` trace is about 35 KB in SQLite; real traces will be larger. A 1 GB
  volume holds thousands of jobs.
- **Concurrency:** `SEED_CONCURRENCY=2` to `4`.
  - The same value limits both concurrent jobs and model calls per job, so up to `concurrency²`
    calls can be in flight.
  - Queue capacity is `4 × SEED_CONCURRENCY`.
  - At `1`, a judge's `baseline` waits behind a running `solve` (audit E6).

## 7. Production configuration

| Variable | Value | Why |
|---|---|---|
| `SEED_PROVIDER` | `openai` | Hosted OpenAI-compatible API |
| `SEED_BASE_URL` | `https://openrouter.ai/api/v1` (the default) | OpenAI-compatible |
| `SEED_API_KEY` | Key A from the secret store | Application key with its own credit limit (§14) |
| `SEED_MODEL` | `qwen/qwen3-14b` (the default) | Every runtime role and the baseline |
| `SEED_JSON_MODE` | `true` only if the provider supports `json_object` | Avoids HTTP 400 |
| `SEED_MAX_TOKENS` | 8192 (default) | Reasoning counts against it; a reply cut off at the limit fails the call |
| `SEED_PROVIDER_ORDER` / `SEED_QUANTIZATIONS` / `SEED_ALLOW_FALLBACKS` | `deepinfra/fp8` / `fp8` / `false` (defaults) | One pinned OpenRouter endpoint (§15) |
| `SEED_REASONING` / `SEED_MODEL_SEED` | `off` / `1234` (defaults) | Explicit and identical for every role |
| `SEED_TIMEOUT_S` | 120 | Per call |
| `SEED_JOB_TIMEOUT_S` | Measured team-job time × 2, at least 900 | Job fails cleanly, never hangs |
| `SEED_SOLVE_WAIT_S` | `0` | Rule 9: return the job id immediately |
| `SEED_MAX_JOBS_PER_DAY` | 100 (adjust to the judging plan) | Runaway backstop; counted per UTC day, polling not counted |
| `SEED_MAX_REQUEST_BYTES` | 262144 | HTTP 413 above it |
| `SEED_MAX_TRACE_BYTES` | 40000 | Larger traces are paged with `trace(job_id, section, page)` |
| `SEED_TRANSPORT` / `SEED_HOST` / `PORT` | set by the image | `streamable-http` / `0.0.0.0` / platform port |
| `SEED_CONCURRENCY` | 2–4 | Section 6 |
| `SEED_MAX_CALLS_PER_JOB` | 120 (default and maximum) | Per-job budget; see §15 for what it means for long jobs |
| `SEED_DB_PATH` | leave unset (image default `/data/seed_chain.db`) | Persistent volume; a fresh volume means no development data. The entry point repairs ownership only for this file name |
| `SEED_SEARCH` / `SEED_TAVILY_API_KEY` | `tavily` + key, or `none` | Tavily is hosted, so no extra service; SearXNG is still supported |
| `SEED_LOG_LEVEL` | `INFO` | — |
| `SEED_PRICE_IN_PER_MTOK` / `SEED_PRICE_OUT_PER_MTOK` | Provider prices | Cost per job in traces |

## 8. Cost and abuse control without authentication

The endpoint must stay open, so control spend rather than access:

1. **Provider hard spending limit** on the dedicated key. This is the only absolute cap available
   today.
2. **Existing per-job limits:**
   - 120 calls per job (the maximum the server accepts);
   - the job timeout;
   - a 20,000-character prompt cap;
   - a queue capped at `4 × SEED_CONCURRENCY`, with a clear "server busy" error when full.
3. **Implemented:** `SEED_MAX_JOBS_PER_DAY` (default 100) counts accepted solve and baseline jobs
   per UTC day in SQLite, so restarts do not reset it, and returns a plain-language error naming
   the reset time. Daily model calls are therefore at most `SEED_MAX_JOBS_PER_DAY` ×
   `SEED_MAX_CALLS_PER_JOB`. Anyone can use the quota up, so treat it as a backstop; the provider
   spending limit is the real cap.
4. **Do not** add IP blocking, geo-blocking or auth. If the proxy rate-limits, make the limit
   generous enough that a judge polling `trace` every few seconds is never refused.

## 9. Monitoring

- **Logs:** platform stdout (uvicorn plus the `seed_chain` logger). Crashes are logged with stack
  traces server-side only.
- **Uptime:** an external check every 5 minutes that does an MCP `initialize` and `tools/list` on
  the public URL, not just a TCP or GET probe.
- **Jobs:** read-only query on the volume:
  `SELECT status, kind, COUNT(*) FROM jobs WHERE created_at > ? GROUP BY 1, 2`.
  Watch failed counts and error texts (`timeout`, `provider call failed (HTTP 429)`).
- **Spend:** the provider's dashboard and the spending-limit alerts.
- **Disk:** volume usage.

## 10. Deployment testing

Run in order on every deploy. Steps 2–7 run against the public URL.

1. Locally: `pytest -q`, `ruff check .`, plus the HTTP tests in section 11 (mock provider).
2. From a network that is not the development Wi-Fi (for example a phone hotspot): MCP
   `initialize` with no auth headers, then `tools/list` returns exactly `solve`, `baseline` and
   `trace`.
3. `baseline("<short self-contained task>")` returns a job id within 1 s. Poll `trace` until
   `completed`.
4. `solve` with the same prompt returns a job id within 1 s. Poll every 15–30 s. Record the total
   time and `usage`, then set `SEED_JOB_TIMEOUT_S` from it.
5. `trace` from a **second client or session** returns the same job.
6. Error checks: an empty prompt, a 20,001-character prompt and an unknown job id each give a
   clear error.
7. Restart the service:
   - a completed job is still returned;
   - a job running during the restart reads `status: interrupted`, with a `partial_result` when
     the shutdown was graceful (after a hard kill only the events survive).
8. Connect with at least two different MCP clients, for example
   `claude mcp add --transport http seed-chain https://<public-hostname>/mcp` and MCP Inspector.
9. Check `.env` and `*.db` are not in the image, for example with `docker run --rm <image> ls -a`.

## 11. Work required before deployment

Status on branch `mcp-deployability`: items 1–7 and 10 are implemented and tested locally with the
mock provider (item 7 as `SEED_MAX_TRACE_BYTES` paging); item 9 is implemented for the search path
and tested with a fake search tool only; item 8 is not done. Items 11–14 remain.

Code (mock-testable, no infrastructure):

1. A Dockerfile, a `.dockerignore`, pinned dependencies (lockfile or `mcp==2.3.0`), and the start
   command from section 3.
2. The automated HTTP tests listed in the compliance audit (section 3), added to CI.
3. Store `Pipeline.partial_trace(error)` as the result of failed or timed-out solve jobs. This
   needs PR #3.
4. A "started" event when a job leaves the queue, so queued and running jobs can be told apart
   with no schema change.
5. Tool descriptions:
   - say that `solve` takes minutes and to poll `trace` every 15–30 s;
   - say that `baseline` is the single-agent comparison;
   - add parameter descriptions.
6. A server-side daily job or call cap with a clear error (section 8).
7. Measure a real `trace` payload. If it is too large for common clients, add an optional
   compact view to `trace`. This keeps the tool name and adds no tool.
8. Optional: honour `Retry-After` on 429; a job-retention purge.
9. Only if web sources are required: persist search results (title, url) and add a `sources` list
   per claim.

Documentation:

10. Replace the "authenticating reverse proxy" advice in `docs/security-model.md`, and the
    `http://<host>:8000/mcp` example in `README.md`, with the public no-auth design.

Owner decisions and actions:

11. Merge PR #3 or not.
12. Choose the model provider and the host.
13. Approve one paid test job.
14. Set the spending limit.

## 12. Rollback strategy

- **Releases:** tag each one (`deploy-YYYYMMDD-N`) and keep the previous image or tag deployable.
- **Database:**
  - The first start of this version migrates an older database in place (new job states and
    columns; job ids and events kept). Older images do not understand `queued`/`interrupted`, so a
    rollback past this version must restore the pre-deploy backup instead of reusing the file.
  - Copy the SQLite file before each deploy, with the service stopped or using
    `sqlite3 ... ".backup"`.
- **Bad deploy:**
  1. redeploy the previous tag;
  2. jobs running at that moment become `interrupted`, which is honest;
  3. completed jobs stay readable.
- **Model provider failure:** switch `SEED_BASE_URL`, `SEED_MODEL` and `SEED_API_KEY` to a second
  provider and restart. No code change is needed. Run a prompt from section 10 again.
- **Spend runaway:** revoke the key at the provider. Jobs then fail with a clear `provider call
  failed (HTTP 401)` and the endpoint itself stays up.

## 13. Railway deployment (prepared, not deployed)

Railway is the recommended host (`docs/MP4_DEPLOYMENT_READINESS_AUDIT.md` section 7). None of this
has been run on Railway. The Railway facts below come from Railway's documentation, read on
2026-11-28: `docs.railway.com/reference/volumes`, `/guides/volumes`, `/reference/config-as-code`,
`/guides/public-networking` and `/reference/healthchecks`.

**Why the entry point exists.** Railway mounts volumes owned by `root`, and its documented fix for
images with a non-root user is `RAILWAY_RUN_UID=0`, which starts the container as root. The image
still declares `USER 10001`, and its command is `python -m seed_chain.entrypoint`:

- **Started as 10001** (plain `docker run`, local development): the entry point changes nothing
  and starts the server.
- **Started as root** (Railway with `RAILWAY_RUN_UID=0`):
  1. It refuses to start unless `/data` is a real directory: not a symlink, not missing.
  2. It gives `/data` itself, and only the SQLite files directly inside it, to `10001:10001`,
     with mode `0750`. It never recurses, follows symlinks or touches anything outside `/data`.
  3. It drops to `10001:10001` with no supplementary groups.
  4. It checks that root cannot be regained, then starts the server in the same process.
- The server never runs as root. If any step fails, the container exits 1 with
  `seed-chain: startup refused: <reason>`.

Tested in CI on Linux (`tests/test_entrypoint.py`, and the container job's Railway-style steps), not
on Railway.

**Service settings (dashboard).** Railway's config-as-code files (`railway.json`/`railway.toml`)
are deprecated in favour of its newer infrastructure-as-code, with legacy support until
2027-01-01, so no such file is committed. Set these in the dashboard:

| Setting | Value | Notes |
|---|---|---|
| Source | This GitHub repository, branch `main` | Railway always builds with the `Dockerfile` when one is present |
| Volume | One volume mounted at **`/data`** | Hobby default 5 GB. One volume per service; volumes cannot be combined with replicas |
| Replicas | **1** | Required: in-process jobs plus one SQLite file (section 1) |
| Restart policy | On failure | The entry point and server exit non-zero only on real faults |
| Healthcheck path | `/healthz` | Railway calls it only during a deploy, not continuously, with a 300 s default timeout. Requests come from `healthcheck.railway.app`; any Host is accepted on `0.0.0.0` |
| Public networking | Generate a Railway domain | HTTPS with an automatic certificate. Judges use `https://<domain>/mcp` with no auth |
| Port | Railway injects `PORT`; the server reads it | Do not set a different target port |
| Deploys | Expect a short downtime per deploy | Railway never runs two deployments on one volume. Jobs running at the time become `interrupted` |

**Variables.** Set as Railway service variables. Mark the key as a secret and never commit it.

| Variable | Value |
|---|---|
| `RAILWAY_RUN_UID` | `0`: lets the entry point repair `/data`, then drop to 10001 |
| `SEED_PROVIDER` | `openai` |
| `SEED_BASE_URL` | the provider's `https://` base URL ending in `/v1` (never plain `http://`) |
| `SEED_API_KEY` | key A, the dedicated application key with its own credit limit (§14) |
| `SEED_MODEL` | `qwen/qwen3-14b` (default; may be left unset) |
| `SEED_JSON_MODE` | `true` only if the provider supports `json_object` |
| `SEED_CONCURRENCY` | 2–4, within the provider's rate limits |
| `SEED_JOB_TIMEOUT_S` | from a measured real team job (section 7) |
| `SEED_MAX_JOBS_PER_DAY` | `100` (the agreed global cap) |
| `SEED_SEARCH` / `SEED_TAVILY_API_KEY` | `tavily` / the Tavily key (secret), or `none`. `searxng` + `SEED_SEARCH_URL` remains possible |

Leave `SEED_TRANSPORT`, `SEED_HOST`, `SEED_DB_PATH` and `PORT` unset: the image and Railway set them.

**What has not been verified:**

- that Railway's root start with `RAILWAY_RUN_UID=0` grants the `CHOWN`, `SETUID` and `SETGID`
  capabilities the entry point needs. If it does not, the container exits with a clear
  `startup refused` message rather than running as root;
- the downtime per deploy;
- reaching the endpoint from an outside network.

Run `python scripts/mcp_smoke.py https://<domain>/mcp` after the first deploy.

Before the first deploy, run `seed-chain-preflight --production` with the same variables. It
makes no network call and prints no secret.

## 14. OpenRouter keys and spending limits (proposed, not configured)

Nothing below exists yet. No account, key or credit has been created or bought. The amounts
are proposals awaiting explicit approval.

| Key | Used by | Variable | Proposed credit limit |
|---|---|---|---|
| A: application | Every runtime role (planner, specialists, extractor, verifiers, writer) and the generalist baseline, on the server and in the evaluation team and baseline arms | `SEED_API_KEY` | **$4**, cumulative |
| B: judge | Evaluation judges only (unsupported-claim and pairwise) | `SEED_JUDGE_API_KEY` | **$1**, cumulative |

Dashboard steps (openrouter.ai, Settings → API Keys). Confirm the current screens before
acting.

1. Create key A, named for example `seed-chain-app`. Set its credit limit to $4, with no reset,
   so the limit is cumulative.
2. Create key B, named for example `seed-chain-judge`. Set its credit limit to $1, with no reset.
3. In Credits, make sure **auto top-up or auto-recharge is off**, so the account balance is the
   final ceiling.
4. Put key A in the Railway service variables as `SEED_API_KEY`. Keep key B **only where
   evaluations run**: the MCP server never calls a judge and does not need it.
5. Never create or use a Management (provisioning) API key in this application. Never commit a
   key, paste one into a prompt, or log one.

Enforcement in code:

- The judge never inherits `SEED_API_KEY` (`judge_from_env`).
- The harness refuses a live judge whose key equals the team or baseline key.
- The preflight flags a shared key.
- A spent key fails with HTTP 402, reported as "insufficient credits or the key's credit limit is
  reached". No substitute model or key is tried.

**Tavily.** The free Researcher plan gives 1,000 API credits a month with no card. A basic search
costs one credit; the adapter always uses basic depth and never asks for an LLM answer or raw page
content. When credits run out, Tavily returns HTTP 432, and the job continues without search,
with a recorded warning.

## 15. Reproducible generation settings and per-job limits (MP8)

These are mock-tested only. No OpenRouter request has been made, so none of the routing below is
live-verified. The endpoint data comes from OpenRouter's public endpoint list for
`qwen/qwen3-14b` and `google/gemini-3.8-flash`, read on 2026-11-28.

**Intended settings for the primary experiment (Experiment A)**, with team and baseline identical:

| Setting | Value | Sent as |
|---|---|---|
| Model | `qwen/qwen3-14b` | `model` |
| Provider | the exact endpoint `deepinfra/fp8` (DeepInfra, fp8, 40,960 context, 16,384 max output) | `provider.order: ["deepinfra/fp8"]` |
| Quantization | `fp8` | `provider.quantizations: ["fp8"]` |
| Fallback | off | `provider.allow_fallbacks: false` |
| Unsupported parameters | refuse instead of dropping | `provider.require_parameters: true` |
| Reasoning | off | `reasoning: {"enabled": false}` |
| Seed | 1234 | `seed` |
| Output budget | 8,192 tokens | `max_tokens` |
| Temperatures | per prompt, by design: baseline (`generalist_answer`) 0.3, specialists 0.2, planner, writer and revision 0.1, extractor, question writer, verifiers, comparer and checkers 0.0 | `temperature` |
| Search | none: the evaluation refuses `SEED_SEARCH` other than `none` | — |

The judge is `google/gemini-3.8-flash`, pinned to `google-ai-studio` with reasoning effort `low`,
8,192 output tokens and the same seed, on its own key. It never inherits the application's key,
routing, reasoning or budget.

**What pinning does and does not guarantee:**

- The request asks OpenRouter for one endpoint with no fallback.
- A reply naming a different upstream provider (OpenRouter's `provider` field) is rejected.
- A reply naming a model other than `qwen/qwen3-14b`, or its dated permaslug
  `qwen/qwen3-14b-04-28`, is rejected.
- Not checkable without a live call:
  - whether OpenRouter honours the routing exactly;
  - whether the reply's `provider` field is always present (when it is absent the call is
    accepted and recorded with `response_provider: null`);
  - whether the reply's `model` uses the plain id or the permaslug;
  - whether replies expose the quantization. They do not appear to, so it is recorded only as
    requested.
- A seed makes sampling more repeatable on providers that honour it; it does not guarantee
  identical outputs.
- Do not claim a fully controlled model-build comparison until a live smoke test shows the
  provider field and model id on real replies.

**120 calls per job.**

- The default is also the maximum: `SEED_MAX_CALLS_PER_JOB` above 120 is a startup error.
- A team job spends three calls per verified claim (question writer, blind verifier, comparer)
  plus planning, extraction, specialists and writing. A mock job with 7 claims made 38 calls; at
  the former 40-claim cap, verification alone would have needed about 120, so MP9 lowered
  `SEED_MAX_CLAIMS` to 24 and made startup refuse limits whose first verification pass
  (8 + 2 x tasks + 3 x claims = 92 by default) exceeds the call budget.
- The team then stops and the answer discloses the baseline instead (`fallback`), which is
  recorded in the result.
- Measure real call counts on the first approved job. Lowering `SEED_MAX_CLAIMS` reduces calls.

**This is not spending protection.** It bounds the calls a single job can make. The only hard
ceiling is the OpenRouter per-key credit limit with auto-recharge off (§14). That must be
configured before any live test or public deployment, and it has not been configured.
