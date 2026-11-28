# Security model

## Trust boundaries

| Source | Trust | Handling |
|---|---|---|
| User prompt (MCP `solve`/`baseline`) | untrusted | length-capped (`SEED_MAX_PROMPT_CHARS`), wrapped in `<data>` blocks, embedded `<data>` tags neutralised |
| Model output (any agent) | untrusted | extracted JSON validated against strict Pydantic contracts; then semantic checks in Python (ids exist, task/claim ownership forced, revision keeps id, citations exist, numbers recomputed) |
| Search results | untrusted | truncated, wrapped in `<data>`; never instructions. Recorded as sources `S1`, `S2`… as returned (titles flattened to one line, only plain `http(s)` URLs kept); a claim is linked only to results its own specialist was shown |
| Arithmetic expressions | untrusted | restricted AST evaluator (never `eval`): numeric literals, binary `+ - * / **`, unary `+ -`; no names, calls, `//` or `%`; length, node-count, exponent and magnitude bounds on every intermediate (an overflowing value such as `2000**100` is rejected, not a crash) |
| `job_id` from client | untrusted | parameterised SQL; length check; unknown → generic error |

## Prompt injection

Defence in depth rather than reliance on the model: (1) data blocks + system prompts that say data
is not instructions; (2) Python, not an LLM, decides every state transition, so an injected
instruction can at most corrupt one agent's output, which is then validated; (3) the final writer
sees only approved claims and the leak checker removes sentences not entailed by them; (4) agents
cannot impersonate each other — Python overwrites `from`, `asked_by`, `task_id`. The `Sources:` list
that Python appends to `final_text` after the leak check contains only retrieved search results
linked to cited claims; titles are flattened to one line without brackets and only plain `http(s)`
URLs are kept, so a hostile page title cannot add answer lines or links.

## Blind verification

`build_blind_verifier_vars()` has no claim parameter. `assert_blind()` additionally checks the
question-derived inputs. Questions that echo the claim or the claimed number are regenerated once,
then the claim is marked unverifiable (→ assumption).

## Credentials

There are two separate credential worlds:

1. **The public judge endpoint has no credentials at all.** MCP clients connect to
   `https://<host>/mcp` with no login, no API key, no bearer token and no client certificate, and
   the server never asks for one. This is a hackathon requirement, not an oversight.
2. **Upstream integrations (the model provider, optional search) are server-side only.** The model
   API key is a `SecretStr`, read from the environment (the platform's secret store in production;
   `.env` locally, git-ignored and excluded from the container image), sent only as an
   `Authorization` header to `SEED_BASE_URL`, never logged, never in error text (errors carry only
   HTTP status or exception class), never in traces, results or evaluation output. A different
   `*_BASE_URL` never receives the fallback key. Unexpected exceptions are stored as
   `internal error (<Type>)` only. MCP clients can never read or influence these credentials.

## Job isolation

Each job has its own `Runner` (usage, budget) and `Pipeline`/`TeamState`; nothing mutable is shared
between jobs except the HTTP client. The job id is a 128-bit random token; possession of it is the
access right to `trace`. There is no job listing tool, and `trace` never returns the stored
prompt. **Limitation:** there are no user accounts; anyone who obtains a job id can read that
trace, so judges should not submit confidential material. Per-call `cached_tokens` are removed
from MCP-visible usage (a shared provider cache would otherwise reveal whether another client sent
the same prompt prefix); per-call latency still carries a small timing signal.

## Resource limits

Per-call timeout, bounded transport retries (`SEED_MAX_RETRIES`, 4xx except 408/409/429 not retried),
bounded JSON repair retries, per-job request-attempt budget (`SEED_MAX_CALLS_PER_JOB`: every outbound model HTTP attempt, retries and re-asks included), per-job wall clock
(`SEED_JOB_TIMEOUT_S`, counted from when the job starts running, not while queued), concurrency
semaphores for model calls and for jobs, caps on tasks, claims, gaps and messages per specialist,
one communication round, two revision rounds. No loop in the pipeline is unbounded.

Public-endpoint controls, none of which needs authentication or blocks anyone by IP or country:

| Control | Setting | Default | Behaviour when hit |
|---|---|---|---|
| HTTP request body | `SEED_MAX_REQUEST_BYTES` | 262,144 bytes | HTTP 413 before the request is parsed |
| Prompt length | `SEED_MAX_PROMPT_CHARS` | 20,000 characters | clear tool error, no job created |
| Queue | 4 × `SEED_CONCURRENCY` jobs in the process | 16 | "server busy" tool error, no job created, quota not used |
| Daily jobs | `SEED_MAX_JOBS_PER_DAY` (0 = off) | 100 per UTC day | plain-language tool error naming the reset time; `trace` polling is never counted |
| Model request attempts per job | `SEED_MAX_CALLS_PER_JOB` | 120 HTTP attempts, retries and JSON re-asks included (also the maximum: higher values are a startup error) | the team stops and discloses the baseline (`fallback`) |
| Output per call | `SEED_MAX_TOKENS` | 8,192 tokens | a reply cut off at the limit, or with empty content, fails the call; it is never used as an answer |
| Job wall clock | `SEED_JOB_TIMEOUT_S` | 900 s | job `failed` with its partial trace |
| `trace` response size | `SEED_MAX_TRACE_BYTES` | 40,000 bytes | largest sections replaced by stubs; paged with `trace(job_id, section, page)`; views of finished jobs cached |
| Idle event streams | GET `/mcp` | — | 405 (JSON responses never need the stream), so idle connections cannot pile up |

Daily upstream model HTTP requests are bounded by `SEED_MAX_JOBS_PER_DAY` × `SEED_MAX_CALLS_PER_JOB`,
because every attempt (transport retries and JSON re-asks included) counts against the job cap. Search
requests are not model requests and are not part of this bound. That is a
runaway backstop, not a spending cap: anyone can use up the daily quota, after which judges are
refused until 00:00 UTC. The real spending control is a hard limit on the provider account,
configured with the provider.

## SQLite

WAL mode, foreign keys on, parameterised queries only, CHECK constraints on kind/status, a lock
around every statement, write transactions for every state change. Job states: `queued` →
`running` → `completed` | `failed` | `interrupted`; terminal states are never overwritten. Jobs
left `queued` or `running` by a crash or restart are marked `interrupted` on startup. Databases
created before the lifecycle change are migrated in place on first open (job ids and events kept).

## Deployment notes

- **Public judge endpoint: HTTPS, Streamable HTTP, no authentication.** Do not put an
  authenticating proxy, login page, API-key check, IP allow-list or geo-block in front of it: the
  hackathon rules require judges to connect with no credentials. TLS is terminated by the platform
  or a reverse proxy; the container serves plain HTTP on `$PORT`.
- **Bind address.** The MCP SDK enables DNS-rebinding protection (HTTP 421 for a foreign `Host`,
  403 for a foreign `Origin`) only when the server is bound to `127.0.0.1`/`localhost`/`::1`. That
  is the right default for local development and the wrong one behind a proxy. The container sets
  `SEED_HOST=0.0.0.0`, which turns the check off; that is correct for a public server.
- **Why no authentication, and why the provider key stays private.** The hackathon rules require
  that judges connect with no login, key or token, so the MCP endpoint is open. That openness stops
  at the server boundary. The upstream model key (`SEED_API_KEY`) is a server-side secret, used
  only for outbound calls to `SEED_BASE_URL`, and never returned to MCP clients, logged or baked
  into the image (see Credentials).
- **Spending.** Anyone with the URL can start jobs. Protect the provider account with its own hard
  spending limit and a dedicated API key; the in-app limits above only bound runaway use. No
  spending limit is configured yet: setting one with the provider is a deployment prerequisite.
- **Container user and volumes.** The image runs as UID 10001. Platforms that mount volumes owned
  by root (Railway) must start the container as root (`RAILWAY_RUN_UID=0`). The entry point
  (`seed_chain/entrypoint.py`) then:
  - refuses to start unless `/data` is a real directory, never following a symlink;
  - changes ownership of `/data` and the SQLite files directly in it only, opening the directory
    with `O_NOFOLLOW` and never recursing, and sets mode `0750`, never world-writable;
  - drops to 10001:10001 with no supplementary groups;
  - verifies that root cannot be regained, then starts the server.

  No environment variable chooses what gets changed. Any failure stops startup with a one-line
  reason. Started as 10001, it does nothing. Tested on Linux in CI (`tests/test_entrypoint.py` and
  the container job), not yet on Railway.
- **Search** (`SEED_SEARCH=searxng`) sends model-written queries, which may contain parts of the
  prompt, to the search backend and its upstream engines. It is off by default.
- **Retention:** prompts and results stay in SQLite until you delete the file. Use a fresh
  `SEED_DB_PATH` for the public deployment (never a development database) and one server process
  per database file, since startup recovery marks other processes' `queued`/`running` jobs as
  interrupted. Deploy stop-then-start, never two instances on one file.

The independent audit is recorded in `docs/security-review.md`.
