# Security model

## Trust boundaries

| Source | Trust | Handling |
|---|---|---|
| User prompt (MCP `solve`/`baseline`) | untrusted | length-capped (`SEED_MAX_PROMPT_CHARS`), wrapped in `<data>` blocks, embedded `<data>` tags neutralised |
| Model output (any agent) | untrusted | extracted JSON validated against strict Pydantic contracts; then semantic checks in Python (ids exist, task/claim ownership forced, revision keeps id, citations exist, numbers recomputed) |
| Search results | untrusted | truncated, wrapped in `<data>`; never instructions |
| Arithmetic expressions | untrusted | restricted AST evaluator: numeric literals, + − × ÷ // % **, 5 pure functions; length, node-count, exponent and magnitude bounds on every intermediate |
| `job_id` from client | untrusted | parameterised SQL; length check; unknown → generic error |

## Prompt injection

Defence in depth rather than reliance on the model: (1) data blocks + system prompts that say data
is not instructions; (2) Python, not an LLM, decides every state transition, so an injected
instruction can at most corrupt one agent's output, which is then validated; (3) the final writer
sees only approved claims and the leak checker removes sentences not entailed by them; (4) agents
cannot impersonate each other — Python overwrites `from`, `asked_by`, `task_id`.

## Blind verification

`build_blind_verifier_vars()` has no claim parameter. `assert_blind()` additionally checks the
question-derived inputs. Questions that echo the claim or the claimed number are regenerated once,
then the claim is marked unverifiable (→ assumption).

## Credentials

The API key is a `SecretStr`, read from env/`.env`, sent only as an `Authorization` header, never
logged, never in error text (errors carry only HTTP status / exception type), never in traces or
evaluation output. `.env` is git-ignored. Unexpected exceptions are stored as
`internal error (<Type>)` only.

## Job isolation

Each job has its own `Runner` (usage, budget) and `Pipeline`/`TeamState`; nothing mutable is shared
between jobs except the HTTP client. The job id is a 128-bit random token; possession of it is the
access right to `trace`. There is no job listing tool. **Limitation:** there are no user accounts;
anyone who obtains a job id can read that trace. For a multi-tenant deployment put the HTTP
transport behind an authenticating reverse proxy and keep ids private.

## Resource limits

Per-call timeout, bounded transport retries (`SEED_MAX_RETRIES`, 4xx except 408/409/429 not retried),
bounded JSON repair retries, per-job call budget (`SEED_MAX_CALLS_PER_JOB`), per-job wall clock
(`SEED_JOB_TIMEOUT_S`), concurrency semaphores for model calls and for jobs, caps on tasks, claims,
gaps and messages per specialist, one communication round, two revision rounds. No loop in the
pipeline is unbounded.

## SQLite

WAL mode, foreign keys on, parameterised queries only, CHECK constraints on kind/status, a lock
around every statement. Jobs left `running` after a crash are marked `failed` on startup.

## Deployment notes

- **HTTP transport has no authentication.** The MCP SDK enables DNS-rebinding protection only on
  localhost. For `--host 0.0.0.0`, put the server behind an authenticating reverse proxy: anyone who
  can reach it can spend the configured API credits. Queued jobs are capped at 4×`SEED_CONCURRENCY`.
- **Search** (`SEED_SEARCH=searxng`) sends model-written queries, which may contain parts of the
  prompt, to the search backend and its upstream engines. It is off by default.
- **Retention:** prompts and results stay in SQLite until you delete the file. Use one
  `SEED_DB_PATH` per server process, since startup recovery marks any `running` jobs as failed.

The independent audit is recorded in `docs/security-review.md`.
