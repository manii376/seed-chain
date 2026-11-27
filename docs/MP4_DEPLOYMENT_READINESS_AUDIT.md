# MP4: PR #5 verification and deployment-readiness audit

Audit date: 2026-11-28. **Audit only.**

- Nothing was merged or deployed, no service or account was created, and no real model was called.
- No application code, `.env`, `.claude/settings.json` or `.codex/` was touched. This report is the
  only file written.

Labels used throughout:

- **[V]** verified in this audit, by a command, code reading or CI log;
- **[D]** taken from an existing repo document and not re-run;
- **[A]** assumption;
- **[R]** recommendation;
- **[W]** web research (third-party sources, cross-checked; confirm on the vendor's own pricing
  page before acting).

## 1. Executive summary

**The code is close to ready to deploy. The deployment itself is not ready.**

- `main` (`6fd91d9`) contains PR #4. It passes 433 tests locally and its CI is green **[V]**.
- PR #5 is a genuine docs-only PR, is accurate, and is safe to merge **[V]**.
- Nothing outside the code exists yet:
  - no public host;
  - no HTTPS URL;
  - no hosted model;
  - no provider spending cap;
  - no real-model run through the MCP server;
  - no repository access for the organisers. The repo is private, `manii376` is the only
    collaborator, and there are no invitations **[V]**.
- Two technical risks have not been tested:
  1. **The volume may not be writable.** The image runs as UID 10001. On most PaaS volume mounts,
     `/data` is owned by root, which would stop the server at startup **[A, high likelihood]**.
  2. **Real team jobs may be too slow.** The only real-model team run took 2,821.8 s, against a
     900 s job timeout **[D]**. On free-tier rate limits, team jobs (38 calls each with the mock
     provider **[V]**) would hit HTTP 429 and time out.
- **Security:** no Critical or High findings in the code. The main exposure is a shared quota and
  the provider bill on an endpoint that, by design, has no authentication.

**Deployment-readiness score: 58/100.** Code and tests 90, packaging 80, security controls 80,
external infrastructure 0, real-model validation 10, submission logistics 20. Weighted toward what
blocks a live judge session.

## 2. Verified Git and PR state

| Item | Result |
|---|---|
| Current branch | `main` **[V]** |
| `main` vs `origin/main` | Identical, `6fd91d9ff35a…` **[V]** |
| Working tree | Clean apart from the untracked `.claude/settings.json` and `.codex/` **[V]** |
| PR #4 | MERGED as `6fd91d9` (parents `71ed036`, `cc915e9`) **[V]** |
| PR #3 in `main` | Yes (`73dac77` → `71ed036`) **[V]** |
| PR #5 | OPEN, not draft, `pr4-merge-record` → `main`, head `0818c8c`, `mergeStateStatus: CLEAN` **[V]** |
| PR #5 changed files | `docs/PR4_FINAL_REVIEW.md` only (+55 −7), one commit. **Genuinely docs-only** **[V]** |
| PR #5 CI | `test` SUCCESS, `container` SUCCESS **[V]** |
| CI on `main` `6fd91d9` | Run 46057490379: `test` and `container` both succeeded. Ruff clean; 417 passed and 1 skipped, then 17 passed; smoke test `OK`; `docker stop` exited with `exit code: 0` **[V]** |
| Local tests on `main` | 433 passed, 2 skipped (Docker build, and bind to `0.0.0.0`; CI runs both). `ruff check` passed and 55 files were already formatted **[V]** |

### Accuracy of `docs/PR4_FINAL_REVIEW.md` (as in PR #5)

| Claim | Check |
|---|---|
| Merge commit, parents, CI run IDs and results, test counts | Match the data above **[V]** |
| S1 fixed (trace cache) and S3 fixed (`limit_concurrency=64`) | Present in code: `server.py` `trace`; `server.py:324` **[V]** |
| "Body limit also enforced on chunked bodies" | From the security auditor's reading of the SDK source; not tested here. It should be labelled that way. **[V: the label is missing]** |
| "Not deployed" | True **[V]** |

The PR #5 description matches its diff **[V]**.

### Discrepancies between docs and code

These are all in `docs/SEED_HACKATHON_COMPLIANCE.md`, which was last updated before PR #4's final
changes **[V]**:

1. **§3 "Streamable HTTP transport"** says "stateful sessions, SSE responses". The code is
   stateless and returns JSON responses (`server.py:272`, `json_response=True`), and GET `/mcp`
   returns 405.
2. **§4 "Input size limits"** says "SDK 4 MB request body". The code caps the body at 256 KB
   (`config.py` `max_request_bytes=262_144`) and returns 413 above it.
3. **§7 "Interrupted jobs reported honestly"** says they are "Marked `failed` with
   `interrupted: server restarted`". The code gives them status `interrupted` (`store.py`
   recovery).
4. **Headline and §6 "Sources without search"** say search results "are not stored in any trace"
   and the path "has no test". Results are now stored as `S1…` with provenance and tested with
   mocks (`tests/test_provenance.py`). The remaining gap is that no real SearXNG instance has been
   tested.

None of these affects behaviour. Fix them in a docs pass **[R]**.

## 3. Deployment-readiness audit (code and configuration)

| Area | Status | Evidence |
|---|---|---|
| Dockerfile | Ready | Base image pinned by digest; Python 3.12.16; locked dependencies; non-root UID 10001; exec-form CMD; allowlist `.dockerignore` (`Dockerfile`, `.dockerignore`) **[V]** |
| Persistent SQLite | Ready in code; **risk on PaaS** | `SEED_DB_PATH=/data/seed_chain.db` and WAL. The image chowns `/data` (`Dockerfile:19`), but a platform volume mounted there replaces that ownership. Docker named volumes copy it, which is why CI passes; Fly.io and Railway volumes are typically root-owned **[A]**. The server then exits with a clear error (`server.py` `main`). |
| Container restart | Ready | CI restarts the container on a named volume and the job is still there; unfinished jobs become `interrupted` **[V]** |
| HTTP and Streamable HTTP | Ready | Stateless JSON at `/mcp`, `/healthz`, GET returns 405; `PORT` and `SEED_HOST` read from the environment **[V]** |
| MCP compatibility | Ready | MCP SDK 2.3.0; official client used in tests; exactly three tools **[V]**. Not tried with Claude Desktop or MCP Inspector **[D]**. |
| HTTPS | **Missing** | The app serves plain HTTP. TLS must come from the platform edge **[V]**. |
| Environment config | Ready | `.env.example`; every limit is set by environment variable; invalid values give named errors (`config.py`) **[V]** |
| Hosted model compatibility | Untested | Any OpenAI-compatible `/chat/completions` endpoint with an optional JSON mode (`provider.py`). No hosted model has been called **[V]**. |
| API key protection | Ready | `SecretStr`; never logged or returned; redirects not followed **[V]** (plus the security auditor's review) |
| Spending controls | **Partial** | Per-job budget of 300 calls (`server.py:93`) and 100 jobs per UTC day (`server.py:146`). The provider hard cap is not configured **[V]**. |
| Job quotas | Ready | Atomic and persistent; `trace` polling is free **[V]** |
| Concurrent requests | Ready | Queue cap of 4 × concurrency (`server.py:143`); a semaphore on running jobs; 64 connections; up to concurrency² model calls in flight **[V]** |
| Job timeouts | Ready in code; **value untested** | `wait_for(..., job_timeout_s)` (`server.py:121`), default 900 s. The only real team run took 2,821.8 s **[D]**. |
| Trace retrieval and pagination | Ready | `trace_view.py`; cache hardened in `03259c4` **[V]** |
| Failed-job recovery | Ready | `partial_result` kept on failure and timeout; restart marks jobs interrupted **[V]** |
| Search integration | Untested against a real instance | SearXNG client (`search.py`); mocks only **[V]** |
| Logging and errors | Ready | Fixed-format errors; `internal error (Type)`; tracebacks only in server logs (`server.py:113,131`) **[V]** |
| Rate-limit handling | **Weak for free tiers** | Retries use `min(2**attempt, 8)` s backoff and ignore `Retry-After` (`provider.py:158`); `max_retries=2` **[V]** |

## 4. Security audit

The code-level evidence comes from this audit and from the independent security-auditor review on
`330b10b`; the relevant files were unchanged after `03259c4` **[V]**.

| # | Area | Severity | Finding and evidence |
|---|---|---|---|
| 1 | Unauthenticated endpoint abuse | **Medium** | No authentication, by design. Abuse is bounded by the quota, the per-job call budget, the queue cap (`server.py:143`) and the 64-connection cap. There is no per-client limit, and uvicorn logs show the proxy's IP because `forwarded_allow_ips` is not set. |
| 2 | Daily quota exhaustion | **Medium** | One script can use all 100 jobs a day (`store.py` `create`) and lock judges out until 00:00 UTC. Accepted design. Operator mitigation: raise `SEED_MAX_JOBS_PER_DAY` or restart with a fresh database **[R]**. |
| 3 | Provider spending abuse | **High (operational, not code)** | The worst case is 100 jobs × 300 calls = 30,000 calls a day. Until a provider-side hard cap exists, that bill is uncapped. Closed by a prepaid or hard-limited key **[R]**. |
| 4 | Sensitive information leakage | Low | No secrets in errors or traces; `cached_tokens` stripped; 128-bit job IDs (`store.py:131`). Server logs hold job IDs and tracebacks (`server.py:113,131`). Treat platform logs as sensitive. |
| 5 | Prompt injection through search | Low | Results are wrapped as data; only http(s) URLs kept; claims link only to results their own agent was shown (`pipeline.py` `_register_sources`/`_link_sources`). The answer sentences can still contain text the model wrote, filtered only by the LLM leak checker. |
| 6 | Malformed requests | Informational | 413 above the body limit, 405 on GET, JSON-RPC errors; the server keeps serving (`tests/test_http.py`) **[V]**. Domain errors come back with `isError: false` **[D]**. |
| 7 | Resource exhaustion | Low | Trace cache DoS fixed (`03259c4`); connection cap in place. Sibling model calls are not cancelled when one fails (auditor N1). No retention policy (N5). |
| 8 | Database corruption | Low | WAL, transactions, migrations, recovery on restart. Running two replicas on one file would mark each other's jobs interrupted. Run a single instance only. |
| 9 | Container security | Low | Non-root, pinned digest, allowlisted build context. The lock file has no hashes (N6). Running as root to work around volume ownership would weaken this; prefer a chown-at-start entrypoint **[R]**. |
| 10 | Secret management | Informational | Git history scan found no keys; `.env` is git-ignored; `.env.example` has an empty key **[V]**. A plain-HTTP `SEED_BASE_URL` would send the key unencrypted. Use an https base URL only. |

No Critical findings. The one High is operational and closed by the provider configuration in §7.

## 5. Hackathon judge assessment

The requirements below come from `docs/SEED_HACKATHON_COMPLIANCE.md` **[D]**. The original
hackathon brief was not available in this audit, so no other criteria are assumed.

**Verified requirements and current state**

| Requirement | State |
|---|---|
| One public MCP endpoint, HTTPS, no auth, Streamable HTTP | Code ready; **not deployed** |
| Must not depend on localhost, a laptop or tunnels | **Not met** (the only real model is local Ollama) |
| Long tools return a job ID; a second tool returns status and results | Met (`solve`/`baseline` → `trace`) **[V]** |
| Chain of Command flows A–E | Met in code **[D, V via tests]** |
| Repo shared with `tech@seedglobaleducation.com` | **Not done** **[V]** |
| Slides, document or demo; Google Form; mentor call | Not verified |

**What differentiates it** (verified in code):

- every final sentence cites claim IDs;
- each claim carries typed evidence and dependencies;
- blind verifiers check claims without seeing the original answer;
- arithmetic is re-checked in Python;
- the leak checker drops unsupported sentences;
- the full per-agent trace can be paged through MCP;
- an honest fallback disclosure when the team fails;
- a built-in single-agent `baseline` for side-by-side comparison.

**What is weak:**

- The only measured evidence is one item on Qwen3:4B. There the team gave the same answer as the
  baseline with 21× the calls, and a same-model judge preferred the baseline **[D]**. No evidence
  yet shows that the team adds quality.
- Team jobs take minutes, so a live demo depends on polling.
- No search, so no real external citations.

**Hard to demonstrate live:**

- blind verification and revisions, which are buried in a large JSON trace;
- what the team adds over the baseline, without a prepared task where the baseline makes a
  detectable mistake.

**Missing evidence:**

- one real hosted-model run through the public endpoint (latency, trace size, cost);
- a small benchmark (5–10 items) on the chosen model with judge results;
- a run against a client such as Claude Desktop or MCP Inspector.

**What would make the live demo convincing [R]:**

- Two or three pre-tested prompts where the baseline makes a checkable error, such as arithmetic
  over the data in the prompt, and the team catches it. Show `final_text` with claim tags, then
  `trace(job_id, section="claim_trail")` to show the verifier's verdict.
- Keep one completed job ID ready in case live latency is bad.

**Highest judging impact, in order [R]:**

1. A working public endpoint.
2. Measured team-vs-baseline evidence on the chosen model.
3. A scripted demo flow.
4. A one-page explainer of the trace.

## 6. Remaining blockers

| # | Blocker | Kind |
|---|---|---|
| B1 | No hosted model with a hard spending cap | External |
| B2 | No public always-on host with HTTPS and a persistent `/data` volume | External |
| B3 | Volume ownership vs UID 10001 on the chosen platform: untested, likely fails startup | Code or config (small) |
| B4 | No real-model job through the MCP server; job timeout and `SEED_CONCURRENCY` not set from measurements | Validation |
| B5 | Repository not shared with `tech@seedglobaleducation.com` | Submission |
| B6 | Post-deploy smoke test from an outside network with no headers (`scripts/mcp_smoke.py`) | Validation |
| — | Optional: real SearXNG, if tasks need web sources | External |

## 7. Recommended hosting and model provider

The pricing facts below come from third-party pages read on 2026-11-28 and some conflict, so
confirm them on the vendors' own pricing pages **[W]**.

### Hosting

| Option | Persistent storage | Always on | HTTPS | Cost | Notes |
|---|---|---|---|---|---|
| **Railway (Hobby)** | Volumes (5 GB on Hobby) | Yes | Generated domain with TLS | $5/month minimum, metered; **user-set hard usage limit (min $10) that stops workloads** | Builds from the Dockerfile in the GitHub repo; low complexity |
| Fly.io | Volumes ($0.15/GB-month) | Yes (~$2/month smallest machine) | Yes | Pay-as-you-go; free plan status conflicting in sources | Needs `flyctl` and a `fly.toml` |
| Render | Paid instances only ($0.25/GB-month) | Free tier sleeps after 15 min | Yes | ~$7/month always-on plus disk | Free tier unusable: sleeps and has no disk |
| Oracle Cloud Always Free | Block volume | Yes | Self-managed (Caddy plus a domain) | $0 | 2 OCPU / 12 GB ARM; Mumbai/Hyderabad often "out of capacity"; idle reclaim; highest complexity |
| Hugging Face Spaces, Koyeb free | Ephemeral or none | Sleeps | Yes | $0 | No persistence, so job history and quota reset |

**Recommendation: Railway Hobby [R].**

- It meets every hard requirement: always on, a volume, HTTPS, Docker from the repo.
- Its account-level hard usage limit bounds the hosting bill, and setup is the simplest.
- Region latency hardly matters, because jobs are asynchronous and polled.
- Card acceptance from India was not verified. Indian cards need international payments enabled
  **[A]**.
- Resolve B3 first. Railway mounts volumes as root, and its documented workaround is to run as
  root (`RAILWAY_RUN_UID=0`) **[A]**. A small entrypoint that chowns `/data` and then drops to
  10001 keeps the container non-root **[R]**.

### Model provider

Free tiers cannot carry this workload:

- A mock solve makes 38 calls **[V]**, and the real local run used 21× the baseline's calls
  **[D]**.
- Groq's free plan is reported as 30 requests per minute, 1,000 per day and **8,000 tokens per
  minute**, with no spend limit on the free tier **[W]**. A mock solve alone sends ~16,000 prompt
  tokens **[V]**, so team jobs would hit HTTP 429.
- The code ignores `Retry-After` and retries only twice, so such jobs fail.
- Gemini's free limits were cut in 2026 to between tens and hundreds of requests a day per model
  **[W]**.

**Recommendation: OpenRouter, prepaid credits, with a dedicated key that has its own USD credit
limit [R].**

- Prepaid balance plus a per-key cap is a true hard ceiling. A spent key fails with HTTP 402 or
  403 and is never billed beyond the cap **[W]**. That error is surfaced to the client by the
  existing `ProviderError` path.
- It exposes an OpenAI-compatible API at `/api/v1`, so no code change is needed, and offers many
  fast models behind one key.
- There is a 5.5% fee on credit purchases **[W]**.
- Choose the model by measurement (B4): a fast model with reliable JSON output and a context
  window of at least 32k, with `SEED_JSON_MODE=true` if it supports it.

## 8. Prioritised roadmap

| P | Item | Size | Why |
|---|---|---|---|
| P0 | Merge PR #5 | trivial | Records the merge |
| P0 | Make `/data` writable on PaaS volumes while staying non-root (entrypoint chown, then drop privileges), with a CI check that mounts a root-owned volume | small | B3 |
| P0 | OpenRouter account, prepaid credit, key with a hard limit; one approved real job **locally** against it through the MCP server; record latency, calls, tokens, cost, trace size | small | B1, B4 |
| P0 | Set `SEED_JOB_TIMEOUT_S`, `SEED_CONCURRENCY` and `SEED_MAX_JOBS_PER_DAY` from that measurement (daily cost ≤ key limit) | trivial | B4, spend |
| P0 | Deploy to Railway with a volume at `/data`; run `scripts/mcp_smoke.py https://<host>/mcp` from another network | small | B2, B6 |
| P0 | Share the repo with `tech@seedglobaleducation.com` | trivial | B5 |
| P1 | Honour `Retry-After` and add jitter on 429 | small | Robustness under provider rate limits |
| P1 | 5–10 item benchmark, team vs baseline, on the chosen model | medium | Judge evidence |
| P1 | Demo script with prompts where the baseline fails visibly; keep a known-good job ID | small | Live demo |
| P2 | Docs pass: fix the four `SEED_HACKATHON_COMPLIANCE.md` discrepancies (§2) | small | Accuracy |
| P2 | Cancel sibling calls on failure (TaskGroup); `forwarded_allow_ips` for real client IPs in logs | small | N1, abuse triage |
| P3 | Real SearXNG instance, if web sources are needed | medium | External citations |

## 9. Estimated completion

About **75%** of the work needed to submit **[A, judgement]**:

- core pipeline, MCP interface, tests, container and security hardening: ~95%;
- deployment: ~10% (plans and scripts exist; nothing provisioned);
- real-model validation and evaluation evidence: ~20%;
- submission logistics: ~20%.

## 10. Exact next actions (awaiting approval)

1. Approve merging PR #5. The merge is a normal merge commit.
2. Approve the P0 code fix for volume ownership (B3), on a new branch with a test.
3. You create the OpenRouter account, buy a small credit (e.g. $5–10), and create a key with a
   hard limit. I then make **one** approved real-model job locally through the MCP server and
   record the measurements.
4. You create the Railway account with a hard usage limit. I prepare the deploy steps and
   environment list. You click deploy; I run the smoke test against the public URL.
5. You send the repository invitation to `tech@seedglobaleducation.com`.

Nothing in this list has been started.

## Sources (web research, §7)

- [Fly.io pricing 2026 (srvrlss.io)](https://www.srvrlss.io/blog/fly-io-pay-as-you-go/)
- [Is Fly.io free? (convika.com)](https://convika.com/compare/fly-io-free-tier/)
- [Fly.io pricing for machines, volumes, egress (deploymanage.com)](https://deploymanage.com/blog/fly-io-pricing)
- [Render free tier 2026 (agentdeals.dev)](https://agentdeals.dev/vendor/render)
- [Is Render free for production? (convika.com)](https://convika.com/compare/render-free-tier-production/)
- [Railway pricing 2026 (temps.sh)](https://temps.sh/blog/railway-pricing-2026)
- [Railway pricing 2026 (budgetforge.dev)](https://www.budgetforge.dev/tools/railway-pricing-2026)
- [OpenRouter team spend controls](https://openrouter.ai/blog/tutorials/team-spend-controls-setup/)
- [Hard spending caps for OpenAI, Anthropic, Gemini and OpenRouter (billfuse.dev)](https://billfuse.dev/guides/ai-api-spending-caps)
- [OpenRouter pricing (omidsaffari.com)](https://omidsaffari.com/blog/openrouter-pricing)
- [Groq free tier rate limits 2026 (opengpuradar.com)](https://opengpuradar.com/providers/groq)
- [Groq free tier 2026 (klymentiev.com)](https://klymentiev.com/blog/groq-pricing)
- [Gemini API free tier rate limits 2026 (aipromptshub.co)](https://aipromptshub.co/blog/gemini-api-free-tier-rate-limits)
- [Oracle Always Free ARM now 2 core / 12 GB (dev.to)](https://dev.to/karthik_yk/oracles-famous-free-4-core24gb-arm-tier-is-now-2-core12gb-check-the-docs-2jln)
- [Oracle free ARM in Mumbai: out of capacity (codewing.app)](https://www.codewing.app/blog/oracle-cloud-free-arm-vps-mumbai-out-of-capacity)
- [Hugging Face Space runtime docs](https://huggingface.co/docs/huggingface_hub/main/en/package_reference/space_runtime)
- [Free Docker hosting compared (miget.com)](https://miget.com/blog/best-free-docker-hosting)
