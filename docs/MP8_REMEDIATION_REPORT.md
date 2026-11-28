# MP8: provider reliability and reproducibility remediation

Date: 2026-11-28. Branch `hosted-provider-integration`. PR #7, open and **not merged**.

**No live OpenRouter or Tavily call was made.** No key, account or credit exists, and nothing was
deployed. Everything below is tested with mocked HTTP only; nothing is live-verified. `.env`,
`.claude/settings.json`, `.codex/` and `results/` were not modified.

The only network access was two public, unauthenticated reads of OpenRouter's catalogue
(`/api/v1/models` and `/api/v1/models/<id>/endpoints`), plus documentation through Context7.

## 1. Executive summary

MP8 is complete for the code-level findings: H1, H2 (with the limits in section 8), H3, M1, M2,
M5, L1 and the call cap. Each has regression tests, and the suite and Ruff pass.

- Empty, null, missing and truncated replies can no longer become answers.
- A reply naming another model or an unpinned provider fails.
- Application calls are pinned to one OpenRouter endpoint with explicit reasoning, a seed and an
  8,192-token budget.
- The evaluation is closed-book only, reports provider cost without ever mixing it with
  estimates, and refuses to resume when any reproducibility setting changes.

Still open: M3 and M4 (deferred to MP9), the provider-side credit limits, and every live check.

## 2. Commits

- **Initial:** `6c73620`, the audited head.
- **MP8 commits:**
  - `5d94cac`: provider, config, server and pipeline (H1, M1, H2, L1, call cap, cost API);
  - `80bb52e`: evaluation and preflight (H3, M2, M5, resume);
  - `0dfebb9`: tests;
  - `95f4408`: docs;
  - plus the commit that adds this report.
- **Final:** the commit adding this report (docs only) on top of `95f4408`.

## 3. Files changed

- **Code:** `seed_chain/config.py`, `provider.py`, `pipeline.py`, `server.py`, `preflight.py`,
  `evaluation/harness.py`.
- **Tests:** `tests/test_reliability.py` (new, 51 tests). Two existing tests were updated, not
  weakened (section 9).
- **Docs:** `README.md`, `.env.example`, `docs/MCP_DEPLOYMENT_PLAN.md` (§7, §8 and the new §15),
  `docs/security-model.md`, `docs/SEED_HACKATHON_COMPLIANCE.md`, a superseded note in
  `docs/MP6_PROVIDER_INTEGRATION_REPORT.md`, and this report.

## 4–5. Findings: behaviour before and after

| Finding | Before (as reproduced in MP7) | After |
|---|---|---|
| **H1** empty, null or truncated | `""`, `null` and `finish_reason: length` returned SUCCESS; `Runner.text` gave `''` with outcome `ok` | `OpenAICompatibleProvider._parse` and `Runner.text`. **Empty, whitespace, null or missing content** gives `IncompleteOutput` after bounded retries (`max_retries + 1` attempts). **`finish_reason: length`** gives `IncompleteOutput` at once, with no retry and no JSON re-ask. Usage and cost of rejected replies are summed across attempts and kept on the error, then recorded in `call_log` with `failure: "incomplete_output"`. A failing baseline answer or team draft fails the job (`failed`, error in `trace`, `partial_result` kept), and the harness then never judges that arm. |
| **M1** model mismatch | A reply naming `qwen/qwen3-8b` was accepted | `model_matches`: an exact id, or the same id plus a dated snapshot suffix only. `qwen/qwen3-8b`, `-instruct`, `:free`, a different case and extra suffixes all fail. **OpenRouter replies without a model, or with a non-string model**, give `ModelMismatch`. Other servers (Ollama) may omit it, recorded as `null`. No retry, no other model. `call_log` records `model` (requested) and `response_model`. |
| **H2** routing | No routing: four endpoints, int4 and fp8 builds | OpenRouter requests send `provider: {order: ["deepinfra/fp8"], quantizations: ["fp8"], allow_fallbacks: false, require_parameters: true}`. A reply whose `provider` is not the pinned one gives `ModelMismatch`. HTTP 503 ("no provider is available") is a clear error. `call_log` records the routing sent and `response_provider`. All of this is configurable (section 6). |
| Reasoning, seed, budget | Implicit reasoning, no seed, 2,048 tokens | Application: `reasoning: {"enabled": false}`, `seed: 1234`, `max_tokens: 8192`. Judge: its own `reasoning: {"effort": "low"}`, 8,192 tokens, pinned to `google-ai-studio`, never inherited. An invalid value (reasoning, quantization, provider slug or seed) is a configuration error. Routing and reasoning are sent only to OpenRouter; for other servers the preflight prints "not sent" and `call_log` records `routing: null`. |
| **H3** search | The team could search, the baseline could not | `seed-chain-eval` exits unless `SEED_SEARCH=none`, explaining why. The preflight prints that the evaluation refuses. `metadata.search` is recorded and resume checks it. |
| **M2** reported cost | The harness copied only `estimated_cost_usd` | Rows add `reported_cost_usd`, `reported_cost_known_usd`, `reported_cost_complete` and `calls_without_reported_cost`. Arm summaries add `mean_reported_cost_usd` (complete items only), `items_with_incomplete_reported_cost` and `reported_cost` (a total). `disclosure.reported_cost` adds experiment totals for arms and judges. A total is `null` unless every call reported a charge (failed calls included); `known_usd` is then only a lower bound. It is never added to the estimate. |
| **M5** judge | Same truncation risk, 2,048-token budget | The judge goes through the same checks (H1, M1, H2). `judge_usage` carries the reported cost and per-call `failure`. A failed verdict has status `failed` and is never a tie, loss or zero (existing behaviour, now tested for truncation and empty content). The independent-key protection is unchanged. |
| **L1** URL matching | `https://e.test/page` linked to the source `https://e.test/p` | `cited_urls` takes whole URL tokens and compares them exactly. Prefixes, different queries and URLs embedded in other URLs no longer match. Trailing punctuation and surrounding parentheses are handled. The agent-scope restriction is unchanged. |
| **Call limit** | 300 | Default **120**, which is also the maximum. `SEED_MAX_CALLS_PER_JOB` above 120 or below 1 is a startup error (`load_settings`, and `Settings` validation). When a job hits the budget, the team falls back to the disclosed baseline (existing behaviour). |

## 6. New environment variables and defaults

| Variable | Default | Notes |
|---|---|---|
| `SEED_MAX_TOKENS` | **8192** (was 2048) | Reasoning counts against it |
| `SEED_MODEL_SEED` | 1234 | `none` omits it; sent to every server |
| `SEED_PROVIDER_ORDER` | `deepinfra/fp8` | OpenRouter only; comma list; `none` clears it |
| `SEED_QUANTIZATIONS` | `fp8` | OpenRouter only; one of the documented levels |
| `SEED_ALLOW_FALLBACKS` | `false` | OpenRouter only |
| `SEED_REASONING` | `off` | `off`/`none`, `minimal`, `low`, `medium`, `high` |
| `SEED_MAX_CALLS_PER_JOB` | **120** (was 300) | Maximum 120 |
| `SEED_JUDGE_*` (same suffixes) | `google-ai-studio`, no quantization filter, `low`, 8192 | Never inherited from `SEED_*` |
| `SEED_TEAM_*`, `SEED_BASELINE_*` | fall back to `SEED_*` | The preflight fails on any difference, including seed, routing and reasoning |

## 7. OpenRouter parameters checked against the documentation

From `openrouter.ai/docs`, read through Context7 on 2026-11-28:

- **`provider` object:** `order` (string array of provider slugs; exact endpoint-variant slugs
  such as `deepinfra/turbo` are accepted), `allow_fallbacks` (default `true`),
  `require_parameters` ("only use providers that support all parameters in your request") and
  `quantizations` (documented values include `fp8`, `int4` and `bf16`).
- **`reasoning` object** (Chat Completions): `enabled: false` disables reasoning; `effort` is one
  of `max`, `xhigh`, `high`, `medium`, `low`, `minimal` or `none`. Reasoning tokens count against
  `max_tokens`. For Gemini 3, the effort or budget maps to Google's thinking level.
- **`seed`:** listed in `supported_parameters` on every `qwen/qwen3-14b` and
  `google/gemini-3.8-flash` endpoint, as are `reasoning`, `response_format` and
  `structured_outputs`.
- **Endpoint tags** (public endpoint list):
  - `qwen/qwen3-14b`: `deepinfra/fp8` (fp8, 16,384 max output, $0.12 / $0.24 per million
    tokens), `deepinfra/fp8/flex`, `deepinfra/fp8/priority` and `nextbit/int4`. The endpoints
    name the model `qwen/qwen3-14b-04-28`.
  - Gemini: `google-ai-studio`, `google-vertex/global` and their flex or priority variants, named
    `google/gemini-3.8-flash-20260902`.

## 8. Limits of provider pinning

What is verified: the request is built as documented, and replies naming another provider or
model are rejected (mock-tested).

What is not verifiable without a live call:

- whether OpenRouter honours `order` together with `allow_fallbacks: false` exactly;
- whether `provider` is present on every non-streaming reply. When absent, the call is accepted
  and recorded with `response_provider: null`;
- whether `model` comes back as the plain id or the permaslug. Both are accepted;
- whether replies ever reveal the quantization. They do not appear to, so it is recorded only as
  requested;
- whether Qwen3-14B with reasoning disabled still emits empty `<think>` tags in `content`;
- whether `seed` is honoured by DeepInfra. A seed makes runs more repeatable; it does not
  guarantee identical outputs.

**A fully controlled model-build comparison must not be claimed** until a live smoke test shows
the `provider` and `model` fields on real replies.

## 9. Tests

**`tests/test_reliability.py`**, 51 tests, all mocked:

- **H1:**
  - empty, whitespace, null and missing content, with bounded attempts and the rejected replies'
    usage and cost summed;
  - `length` with usable-looking text failing at once;
  - a normal reply still succeeding;
  - JSON truncation (no re-ask, logged with tokens and cost);
  - empty answers rejected by `Runner.text` for any provider;
  - a truncated baseline answer, and a truncated team draft, each failing the job, with the
    failure visible in `trace` and `partial_result`.
- **M5:** truncated or empty pairwise and unsupported-claim judge replies are failures, never
  ties.
- **M1:** nine model-id comparison cases; a different, missing or non-string model failing with no
  retry; the mismatch appearing in `call_log` and the job error; local servers still working.
- **H2:** the exact default request body and call-log records; an unpinned provider rejected; a
  503 is a clear error; overrides; four invalid-setting errors; the judge's own routing, reasoning
  and budget; preflight unfairness for seed, reasoning, order and quantization.
- **H3 and resume:** the evaluation refuses search; metadata records every setting; resume is
  refused for a changed seed, reasoning, provider order or judge reasoning.
- **M2:** cost complete, one missing, all missing, or a failed call; estimate and reported cost
  kept separate; rows, summaries and experiment totals; a judge-only gap; mock runs giving unknown
  cost, never zero.
- **L1:** exact match, prefix collision, a different query, trailing punctuation, parentheses, a
  URL inside a URL, a source never received, and several exact matches.
- **Call cap:** default 120; 120 allowed; 121, 300 and 0 refused; `Settings` validation; the job
  runner using the configured cap.

**Existing tests changed (assertions not weakened):**

- `test_observability.py::test_reported_reasoning_tokens_are_captured` asserted that a
  `finish_reason: length` reply succeeds, which is the H1 defect. It now asserts the rejection,
  checks that reasoning tokens are still captured from the rejected reply, and checks the
  non-truncated case.
- `test_security.py::test_m1_null_usage_tokens` sent an OpenRouter-default reply with no `model`
  field, which a real OpenRouter reply always has. It now includes one, and the null-usage
  assertion is unchanged.

## 10. Full test and Ruff results

| Where | Commit | Result |
|---|---|---|
| Local (Windows, project venv) | `95f4408` | `pytest -q`: **527 passed, 7 skipped** (5 Linux root tests, the Docker build, the 0.0.0.0 bind). `ruff check .`: all checks passed. `ruff format --check .`: all files formatted. |
| Docker | — | Not run locally (no Docker daemon). CI builds and runs the image. |

## 11. CI status

CI run **46065679411** on `95f4408`, the last code and docs commit:

- `test` succeeded: Ruff clean (63 files formatted); **516 passed, 1 skipped** (only the Docker
  build test, so the 5 Linux root-owned-volume tests ran); HTTP suite 17 passed. In total that is
  534, matching the local 527 + 7.
- `container` succeeded: build, smoke test `OK`, restart persistence, graceful stop (`exit code: 0`),
  Railway-style root start and the non-root negative case (`exit code: 1`, expected).

The commit adding this report changes documentation only; its CI result is in the PR checks.

## 12. Remaining MP7 findings

- **M3** (equal-compute baseline): deferred to MP9, **not resolved**.
- **M4** (identical answer formatting, judging both orders): deferred to MP9, **not resolved**.
- **H4** (spending): not resolved. See section 13.
- The primary experiment has not been run.

## 13. Blockers before any live test (each needs explicit approval)

1. **The OpenRouter credit limits do not exist.** Key A ($4) and key B ($1), with auto-recharge
   off, must be created in the dashboard first. The 120-call cap and the 100-jobs-a-day cap are
   not spending protection.
2. A live smoke call per key, checking `model`, `provider`, `usage`, `usage.cost`, the behaviour
   of `reasoning.enabled: false` on Qwen3-14B, and that `deepinfra/fp8` is served.
3. Check current prices and endpoint availability on the day.
4. A Tavily key and one live search (search stays off for Experiment A).
5. One end-to-end `solve`, to measure calls against the 120 budget, latency and cost.
6. MP9 (M3 and M4) before Experiment A.

## 14. No live calls

No live OpenRouter or Tavily call was made during MP8. No API key, account, credit, purchase or
deployment was created or changed.
