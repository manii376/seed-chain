# MP6: hosted provider (OpenRouter) and web search (Tavily) integration

Date: 2026-11-28. Branch `hosted-provider-integration`. PR #7, open and **not merged**.

> **Superseded in part by `docs/MP8_REMEDIATION_REPORT.md`:** defaults changed to 8,192 output
> tokens and 120 calls per job; provider pinning, explicit reasoning, a seed, rejection of
> empty/truncated output and of model mismatches were added; evaluations are closed-book only.

**No live API was called.** No account, key or credit was created or bought, and nothing was
deployed. `.env`, `.codex/`, `.claude/settings.json` and `results/` were not modified. `.env` was
read for variable **names** only.

Status labels:

- **IMPL+MOCK**: implemented and mock-tested;
- **IMPL**: implemented but untested;
- **CRED**: requires credentials;
- **APPROVAL**: requires explicit approval;
- **NOT IMPL**: not implemented.

## 1. OpenRouter integration status: IMPL+MOCK; live use CRED + APPROVAL

- **Adapter:** the existing `OpenAICompatibleProvider` is used; no new provider class.
  OpenRouter is OpenAI-compatible at `https://openrouter.ai/api/v1/chat/completions`.
- **Defaults** (`seed_chain/config.py`): base URL `https://openrouter.ai/api/v1` and model
  `qwen/qwen3-14b`. The old `gpt-4o-mini`/OpenAI default is gone.
- **Added to the adapter:**
  - the model id the provider actually used, from the reply's `model` field, recorded in every
    `call_log` record as `response_model` (next to the configured `model`);
  - OpenRouter's per-call `usage.cost`, recorded as `cost_reported`. Per job it is
    `usage.reported_cost_usd`: the sum, or `null` unless every answered call reported a cost;
  - an error inside an HTTP 200 reply (`finish_reason: "error"`, or a choice `error` object, which
    OpenRouter documents for non-streaming provider failures) is now a failure that is retried.
    Previously the partial text was accepted as the answer;
  - plain-language reasons for HTTP 400, 401, 402, 403, 404, 408, 429, 502 and 503. Error bodies
    are still never read, so nothing the upstream echoes can leak;
  - 429 honours `Retry-After`, capped at 30 s. Other retries keep the existing backoff.
    Retries stay bounded by `SEED_MAX_RETRIES`;
  - `estimated_cost_usd` is now `null` (unknown) when any call reported no usage; it was a lower
    bound.
- **Unchanged:** strict JSON extraction, Pydantic validation and re-asks, the per-job call budget,
  timeouts, provider error reporting, latency per call, and tokens recorded as `null` when not
  reported.
- **No model substitution:** requests send a single `model` and never `models` or `route`. An
  unknown or unavailable model gives a clear `ProviderError` (for example "HTTP 400: bad request
  (invalid parameters or an unknown model id)") and nothing else is tried.
- **Prices** stay configurable (`SEED_PRICE_*`). None are hard-coded. Current prices must be
  checked on openrouter.ai before use.

## 2. Environment variable mapping

**Existing names** (found in the code and `.env.example`; `.env` currently sets `SEED_PROVIDER`,
`SEED_BASE_URL`, `SEED_API_KEY`, `SEED_MODEL`, `SEED_JSON_MODE`, `SEED_MAX_TOKENS`,
`SEED_TIMEOUT_S`, `SEED_CONCURRENCY` and `SEED_DB_PATH`, values not shown):

| Variable family | Read by | Purpose |
|---|---|---|
| `SEED_PROVIDER`, `SEED_BASE_URL`, `SEED_API_KEY`, `SEED_MODEL`, `SEED_TEMPERATURE`, `SEED_MAX_TOKENS`, `SEED_TIMEOUT_S`, `SEED_JSON_MODE`, `SEED_PRICE_IN_PER_MTOK`, `SEED_PRICE_OUT_PER_MTOK` | server (`load_settings`), harness | The application model: **one** configuration for every runtime role and the MCP `baseline` tool |
| `SEED_TEAM_*`, `SEED_BASELINE_*` (same suffixes) | harness only | Evaluation arm overrides, falling back to `SEED_*` |
| `SEED_JUDGE_*` (same suffixes) | harness only | Evaluation judge |
| `SEED_SEARCH`, `SEED_SEARCH_URL` | server, harness | Search backend |

**New** (this PR):

| Variable | Default | Purpose |
|---|---|---|
| `SEED_TAVILY_API_KEY` | empty | Tavily key, server-side (`SecretStr`), required when `SEED_SEARCH=tavily` |
| `SEED_SEARCH=tavily` | — | New accepted value, alongside `none` and `searxng` |

**Changed defaults:**

- `SEED_BASE_URL` → `https://openrouter.ai/api/v1`, and `SEED_MODEL` → `qwen/qwen3-14b`.
- The judge (`judge_from_env`) defaults to `google/gemini-3.8-flash` on
  `https://openrouter.ai/api/v1`, with **no key** unless `SEED_JUDGE_API_KEY` is set. Before, it
  inherited every `SEED_*` value, including the key.

## 3. Team and baseline fairness: IMPL+MOCK

| Role (actual names) | Provider | Model | Key |
|---|---|---|---|
| `lead_planner`, `specialist_worker`, `claim_extractor`, `question_writer`, `blind_verifier`, `comparer`, `consistency_checker`, `gap_answerer`, `revision_worker`, `leak_checker`, `closed_book_writer` | OpenRouter | `qwen/qwen3-14b` | A (`SEED_API_KEY`) |
| `generalist_answer` (the MCP `baseline` tool and the baseline arm) | OpenRouter | `qwen/qwen3-14b` | A |
| `unsupported_claim_judge`, `pairwise_judge` | OpenRouter | `google/gemini-3.8-flash` | B (`SEED_JUDGE_API_KEY`) |

- **On the MCP server**, every role, including the baseline, uses the same `Settings.model` by
  construction, so team and baseline cannot diverge.
- **In the evaluation**, `SEED_TEAM_*` and `SEED_BASELINE_*` both fall back to `SEED_*`. The
  preflight fails on any difference in provider, base URL, model, temperature, max tokens, JSON
  mode or timeout.
- Both arms render the same user prompt. Per-prompt default temperatures apply equally, since the
  baseline is a single prompt.
- Experiment A has **not** been run.

## 4. Independent judge configuration: IMPL+MOCK; live use CRED

- **Separate model by default:** `DEFAULT_JUDGE_MODEL = "google/gemini-3.8-flash"`. The preflight
  fails if the judge model equals the team or baseline model.
- **Separate key, enforced:** `judge_from_env` never copies `SEED_API_KEY`. The harness exits
  before any call if a live judge's key equals the team or baseline key. The preflight reports the
  same.
- A judge with no `SEED_JUDGE_API_KEY` gets an HTTP 401 ("authentication failed") instead of
  silently spending on key A.
- The judge is only used by `seed-chain-eval`; the MCP server never calls it.
- **Model id:** `google/gemini-3.8-flash` was set as specified. Its availability on OpenRouter has
  **not** been checked (no live call).

## 5. Tavily integration status: IMPL+MOCK; live use CRED + APPROVAL

`TavilySearch` in `seed_chain/search.py` follows Tavily's official documentation, read through
Context7 from docs.tavily.com.

- **Request:** `POST https://api.tavily.com/search`, `Authorization: Bearer <SEED_TAVILY_API_KEY>`.
  The body is `{query (≤400 chars), max_results (1–20), search_depth: "basic", topic: "general",
  include_answer: false, include_raw_content: false, include_images: false}`. A basic search costs
  1 credit.
- **Query:** exactly what the orchestration layer passes. That is the task goal for specialists,
  the GAP question, or the verifier's neutral question; the verifier never searches from the claim
  text (unchanged pipeline code).
- **Normalisation:**
  - `title` (≤200 chars), `url` (≤500) and `content`, kept as the snippet (≤800), are taken as
    returned;
  - `meta` is `{provider: "tavily", score, published_date}` when present;
  - items without a URL, and anything that is not an object, are dropped, never filled in.
- **Failures:**
  - 429 → `SearchRateLimited`, and a timeout → `SearchTimeout`;
  - 401, 432 (plan or key limit), 433 (pay-as-you-go limit), other statuses and malformed JSON →
    `SearchError`, with a reason and never the key or body;
  - the pipeline already treats search failures as non-fatal and records a warning.
- **Startup:** `SEED_SEARCH=tavily` without a key fails at startup with a clear message;
  `make_search` raises.
- **Unchanged:** SearXNG is still supported, and search can still be disabled
  (`SEED_SEARCH=none`, the default).
- **Untrusted data:** results enter prompts only inside `<data>` blocks with tags neutralised.
  Tested with an injected `</data>`, which becomes `[tag removed]`.

## 6. Source mapping and provenance: IMPL+MOCK (existing mechanism, unchanged schema)

- The CLAIM JSON schema and runtime prompts are unchanged. Sources live in the existing `sources`
  list and `claim_sources` mapping.
- **IDs:** each job assigns `S1`, `S2`… with one ID per URL. Title and URL are kept, plus `meta`
  from the provider, and each source records who saw it (`retrieved[].agent`/`stage`).
- **Linking:** a `source` claim links only to results its own task's agent was shown. In the mock
  test, T2's citation of `[S1]` stays unlinked because T2 never received S1.
- **Revision and output:**
  - links survive revision (a test forces a disagreement and revision);
  - `final_text` gets a Python-built `Sources:` list with the real title and URL of cited sources;
  - the MCP `trace(job_id, section="sources")` returns ID, title, URL and `meta`.
- **Nothing invented:** an injected URL inside a snippet never becomes a source URL, and
  knowledge or assumption claims carry no source.
- **Closed-book writing** still sees only approved claims. This is covered by the existing
  `tests/test_pipeline.py` and `tests/test_schema_update.py`.

## 7. Preflight behaviour: IMPL+MOCK

Run `seed-chain-preflight [--production] [--require-search]` (`seed_chain/preflight.py`).

- **No network:** it reads the same environment and `.env` as the server.
- **What it prints:**
  - the runtime role list, taken from `prompts/runtime`;
  - each configuration (runtime, team, baseline, judge) with provider, model, base URL and
    `key=set|missing`, never a value;
  - the fairness result and the search backend.
- **Errors:**
  - an empty model, or a non-http(s) base URL, or credentials or a query inside the URL;
  - a local or Ollama URL, or plain `http`, under `--production`;
  - team and baseline differences;
  - the judge model or key equal to the team's;
  - an unknown `SEED_SEARCH`, `searxng` without a URL, or `none` under `--require-search`.
- **Missing credentials:** a non-local key, or `SEED_TAVILY_API_KEY` when `SEED_SEARCH=tavily`.
- **Final status:** `READY FOR MOCK TESTING`, `READY FOR LIVE PROVIDER CONNECTION` (configuration
  only), `MISSING CREDENTIALS` (exit 2) or `INVALID CONFIGURATION` (exit 1).
- **On this machine's `.env`:** the runtime is local Ollama and `SEED_JUDGE_API_KEY` is not set,
  so it reports `MISSING: judge: SEED_JUDGE_API_KEY` and `MISSING CREDENTIALS`. That is correct.

## 8. Secret handling: IMPL+MOCK

- Keys are `SecretStr`. The OpenRouter and Tavily keys are sent only as `Authorization` headers,
  never in a request body, a prompt, a trace, a log, an error message or preflight output. Tests
  assert this for all three keys.
- No key is hard-coded or committed; `.env.example` has placeholders only.
- No OpenRouter Management API key is used anywhere.
- `public_cfg` in evaluation results still omits keys.

## 9. Spending protection readiness: APPROVAL + CRED (documented, not configured)

`docs/MCP_DEPLOYMENT_PLAN.md` §14 documents the setup:

- key A ($4 cumulative) for the application, and key B ($1 cumulative) for judges only;
- auto-recharge off;
- dashboard steps, and no Management key.

**These are proposed limits. No key or limit exists.** When a limit is hit, OpenRouter returns
HTTP 402, reported as "insufficient credits or the key's credit limit is reached". The job fails
or falls back; no other key or model is tried.

Tavily's free plan (1,000 credits a month, no card) is documented. When it runs out (HTTP 432),
search is skipped with a warning.

## 10. Tests and results

`tests/test_hosted_providers.py`: **42 tests, all mocked with an httpx `MockTransport`; no live
API.** They cover:

- **OpenRouter:**
  - base URL, Bearer header, and the key absent from the body;
  - the model, JSON mode, and no substitution fields;
  - reported tokens, model and cost;
  - HTTP 400, 401, 402, 404 and 503 reasons, without echoing the key or body;
  - client errors not retried, while 503 is retried;
  - 429 `Retry-After` (120 capped to 30, then 2) and bounded retries for timeouts and 429;
  - an error inside a 200 reply, rejected and then retried;
  - three malformed replies;
  - usage in the runner: actual model, `cost_reported`, `reported_cost_usd`, the estimate, missing
    usage as `null`, and an unknown cost when usage is missing;
  - an unknown model producing one clear error with no substitution.
- **Roles:**
  - OpenRouter and Qwen defaults;
  - team equal to baseline;
  - judge on Gemini without key A, and with key B;
  - the harness refusing a shared judge key before any run.
- **Tavily:**
  - request structure, the server-side key, and query truncation;
  - normalisation, metadata, dropped URL-less items and empty results;
  - 429, 401, 432, 433, 500, non-JSON, and wrong shape (two variants);
  - timeout;
  - selection (`none`, `searxng`, `tavily`, and a missing key).
- **Cross-component** (real pipeline and `JobService`, mock model, Tavily over a mock transport):
  - a source reaches only its specialist;
  - links survive revision;
  - the real Sources entry and no fabricated sources;
  - an injected `</data>` neutralised, with the injected URL never becoming a source;
  - the MCP trace `sources` page with title, URL and `meta`.
- **Preflight:**
  - the mock, missing and live states, with no secret in the output;
  - 9 invalid configurations;
  - the missing Tavily key, and required search.

| Where | Commit | Result |
|---|---|---|
| Local (Windows) | `d4bdfbb` | `pytest -q`: **476 passed, 7 skipped** (5 Linux root tests, Docker build, 0.0.0.0 bind). `ruff check .`: all checks passed. `ruff format --check .`: 61 files already formatted. |
| CI (run 46062762002) | `d4bdfbb` | `test`: Ruff clean (61 files formatted); **465 passed, 1 skipped** (Docker build only, so the Linux root tests ran); HTTP suite 17 passed. `container`: build, smoke test `OK`, restarts, graceful stop (exit 0), Railway-style root start, non-root negative case (exit 1) all passed. |

## 11. Remaining live integration checks (all require APPROVAL; most CRED)

1. Create OpenRouter keys A and B with the §14 limits and auto-recharge off.
2. Confirm on openrouter.ai that `qwen/qwen3-14b` and `google/gemini-3.8-flash` exist, check their
   current prices, and decide `SEED_JSON_MODE` (whether the routed provider supports
   `response_format`).
3. One approved live call per key: check the reply's `model`, `usage` and `usage.cost`, and the
   402 behaviour at the limit if it is cheap to provoke.
4. Create a Tavily key, then one approved live search: check the real response shape against the
   mock.
5. One approved end-to-end `solve` through the MCP server with Tavily on, to measure latency,
   calls, tokens, cost and trace size, and to set `SEED_JOB_TIMEOUT_S` and `SEED_CONCURRENCY`.
6. Experiment A (team against baseline on Qwen3-14B, judged by Gemini), after approval of its
   cost.

## 12. Git branch and pull request

- Branch `hosted-provider-integration`, from `main` at `bf80a75`.
- Commits: `af4acf0` (code and tests), `d4bdfbb` (docs), then this report.
- PR #7 (https://github.com/manii376/seed-chain/pull/7): **open, not merged.**
