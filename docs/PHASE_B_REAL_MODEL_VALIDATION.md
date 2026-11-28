# Phase B (MP22): real-model integration and validation

Branch `phase-b-real-model-validation`, from `origin/main` `d3a27a5` (the Phase A merge). PR #9
is not touched. **No paid API call was made:** every real inference below ran on a local Ollama
server on the development laptop.

Evidence is labelled throughout:
- **[REAL]**: a real model produced the output, and the reply named the model that answered.
- **[MOCK]**: offline. The mock provider, or the real HTTP adapter over an `httpx.MockTransport` with canned replies.

## 1. Architecture: what changed

- **Before:** one `Runner` per job sent every agent's calls to one model. Each call record already kept the requested `model` and the reply's `response_model`, rejected a reply that named another model (`ModelMismatch`), recorded missing usage as unknown, and stored only the size of any thinking text.
- **After (small, opt-in, no new provider abstraction):**
  - **Per-agent model.** `Runner(overrides={"blind_verifier": (provider, cfg)})` sends the blind verifier's calls to its own model. The overridden calls share the job's request budget, finalization reserve, concurrency limit and call log. Identity checks use the override's own config.
  - **Configuration.** `SEED_VERIFIER_MODEL` and the other `SEED_VERIFIER_*` settings are read through the existing `model_from_env`. Setting `SEED_VERIFIER_BASE_URL` at all drops `SEED_API_KEY` for the verifier. The verifier never inherits the team's OpenRouter pins or reasoning setting. `seed-chain-preflight` checks the verifier like any other model. The MCP server wires this; the evaluation harness does not use it.
  - **Call records.** Each record gains `started_at` (UTC; finish = `started_at + latency_s`). An overridden call also records its `provider`.
  - **Verify events.** Each gains `verifier = {call, same_model_as_author, prior_answer_reached_reviser}`.
    - `call` is the `logical_call_id` of the verifier's call record, which holds the requested and reported model, usage and timing.
    - `same_model_as_author` compares the model the reply *named* with the team model, each name read under its own endpoint's naming rules (MP22.1). Ollama `name` and `name:latest` match only when both sides are Ollama. It is `null` (unknown) when the reply named no model, when one side is Ollama and the other hosted, or when two different hosted endpoints use different ids.
    - `prior_answer_reached_reviser` is `true` only once a revision of the claim was actually shown a blind verifier's answer.
  - **Cost.** `estimated_cost_usd` prices each call at the prices of the config it was sent with (MP22.1). It is `null` when any call ran on a config without both prices, or any call reported no token usage. The verifier never inherits `SEED_PRICE_*`; set `SEED_VERIFIER_PRICE_IN_PER_MTOK` and `SEED_VERIFIER_PRICE_OUT_PER_MTOK` to price it.
  - **Provider/config consistency.** `Runner` refuses an override whose provider's own config (what its transport uses) differs from the recorded config in any field: provider, base URL, key, model, routing, timeout, prices and so on. The error names the fields, never their values. A provider without a config object, such as the mock, is accepted.
  - **Injection.** When a caller injects the team provider, `JobService` builds no verifier from settings; a verifier must be injected too (`verifier=`, which needs `settings.verifier_model`). `JobService.aclose()` closes the HTTP clients the service itself built.
- **Unchanged:** MCP tools, inputs and paging, the result keys and every Phase A protection.
  - The standard mock trace grew past the 40 KB default trace budget (39,857 → about 42 KB), so `trace` now pages it. The paging behaviour itself is unchanged.
  - One test that asserted the mock fixture fits in 40 KB now uses an explicit 60 KB limit.

## 2. Providers

| Provider | Status |
|---|---|
| OpenAI-compatible HTTP (`SEED_PROVIDER=openai`): Ollama, vLLM, OpenRouter... | Existing adapter. **[REAL] exercised: Ollama 0.40.16** at `http://localhost:11434/v1`, models `llama3.2:3b` and `qwen3:4b` |
| OpenRouter (hosted, paid) | Existing, with routing pins. **Not exercised:** no key configured, and paid use is not approved |
| Mock (`SEED_PROVIDER=mock`) | Existing, offline |

Discovery results:
- Ollama was installed and reachable, and both models answered a test call. Each reply named its own model (`llama3.2:3b`, `qwen3:4b`) and reported usage.
- No hosted provider key exists in `.env` or the environment (`SEED_API_KEY` is empty), so **no paid call was possible or attempted**.

## 3. Setup (local, free)

```
SEED_PROVIDER=openai
SEED_BASE_URL=http://localhost:11434/v1
SEED_API_KEY=                    # empty: Ollama needs none
SEED_MODEL=llama3.2:3b           # the team (and baseline)
SEED_VERIFIER_MODEL=qwen3:4b     # optional: the blind verifier on another model family
SEED_VERIFIER_MAX_TOKENS=4000    # qwen3 "thinks" before answering
SEED_MAX_TASKS=2  SEED_MAX_CLAIMS=10  SEED_CONCURRENCY=1  SEED_MAX_RETRIES=1
SEED_TIMEOUT_S=600  SEED_JOB_TIMEOUT_S=3600
```

Secrets stay in the environment or `.env` (git-ignored). Nothing in this phase reads, prints or stores a key. The results files contain prompts, model outputs and usage, not keys.

## 4. Model identity

- Every call record keeps `model` (requested) and `response_model` (what the reply named). A reply naming another model is refused (`ModelMismatch`) and recorded with the model it named, and its content is not used. **[MOCK]** `test_e2e_substituted_model_*` checks this for all calls and for verifier-only substitution.
- **[REAL]** In both real runs, every successful call's `response_model` equals its requested model: `llama3.2:3b` for every team role, and `qwen3:4b` for `blind_verifier`.
- **Limit:** Ollama reports the model *name* it served. Like any OpenAI-compatible server, it gives no stronger proof of the weights used.

## 5. Real-model runs

Five runs completed. First, **R1** (the full pipeline through the `Pipeline` API) and **R2** (a full `solve` job over MCP); then, in the completion run, **R3–R5** over MCP (below).

Prompts:
- **calculation (R1):** "Pens cost 3 USD each. Ana buys 4 pens and pays with a 20 USD note. How much change does she get?" (expected: 8 USD).
- **factual (R2):** "Give the chemical symbols of gold and of silver, and say which of the two elements has the higher atomic number." (expected: Au, Ag; gold, 79 > 47).

| | R1 `tests/test_live_ollama.py` | R2 `scripts/live_smoke.py` over MCP (Streamable HTTP, local server) |
|---|---|---|
| Models | team `llama3.2:3b`, verifier `qwen3:4b` | same |
| Settings | 2 tasks, 6 claims, concurrency 1, 1 retry | 2 tasks, 10 claims, concurrency 1, 1 retry |
| Job status / outcome | completed / `completed` | MCP job `completed` / `completed` |
| Stages | all completed except `leak_check` failed, then verbatim | all completed except `write` and `leak_check` failed, then verbatim |
| Model calls | 45, all `ok` | 51: 48 `ok`, 3 `invalid_json` (writer ×2, leak checker ×1) |
| Tokens (provider-reported) | 32,398; 0 calls without usage | 39,230; 0 calls without usage |
| Cost | unknown (no prices for local models: `null`, not 0) | unknown (`null`) |
| Wall time | 566 s | 1,334 s |
| Verifier share of provider time | 395 s of 566 s | most of 1,328 s |
| Claims | 1 accepted, 1 assumption, 4 rejected | 4 accepted, 4 assumption, 1 rejected |
| Final answer | `20 USD [C3]` + `Assumption: pens_cost * pens_quantity` | Au and Ag [C1]; gold's atomic number 79 [C2]; an IUPAC sentence [C3]; "Au, Ag" [C6]; assumptions incl. "gold has the higher atomic number" (twice) |
| Correct? | **No**: the change (8 USD) is not stated. "20 USD" is a true but context-free claim that a reader may misread | **Partly**: symbols and 79 correct; the comparison is only an assumption |

### Completion run: R3–R5 over MCP

Run after the user freed memory, **one job at a time**. Each job got a fresh local server with the R2 settings (`scripts/live_smoke.py`), and the models were unloaded between jobs. Free RAM was sampled every 15 s into `results/phase_b/*_memory.log`. No memory-guard stop occurred. R1 and R2 files were not changed.

Prompts:
- **calculation (R3):** the R1 pens prompt (expected 8 USD).
- **incomplete (R4):** "My train leaves at 14:20 and goes to Lyon. At what time will I arrive?" (no arrival time can be supported).
- **baseline (R5):** the R2 factual prompt, single agent.

| | R3 `solve` calculation | R4 `solve` incomplete | R5 `baseline` factual |
|---|---|---|---|
| Job status / outcome | `completed` / `completed` | `completed` / `completed` | `completed` |
| Model calls | 66, all `ok` | 31, all `ok` | 1 (`generalist_answer`) |
| Models (requested → reported) | team `llama3.2:3b` → `llama3.2:3b`; verifier `qwen3:4b` → `qwen3:4b` | same | `llama3.2:3b` → `llama3.2:3b` |
| Tokens (provider-reported) | 47,818; 0 calls without usage | 19,338; 0 without usage | 690 |
| Cost | unknown (`null`) | unknown (`null`) | unknown (`null`) |
| Wall time | 842 s | 231 s | 10 s |
| Free RAM: start / minimum / end | 4.07 / **1.69** / 3.52 GB | 4.50 / 2.78 / 3.42 GB | 4.66 / 3.42 / 3.42 GB |
| Stages | all completed except `leak_check` failed, then verbatim | all completed except `leak_check` failed, then verbatim | n/a |
| Final answer | `20 USD [C3] 20 USD [C6]`; assumptions `pens_cost * pens_quantity`, `4`, `0` | answer section empty; assumptions: arrival time unknown, leaves 14:20, "The train travels for 160 minutes."; 2 open GAPs (distance, duration) | correct: Au and Ag, gold higher, plus caveats |
| Correct? | **No** (8 USD not stated; see finding 7) | **Partly**: no arrival time was invented, but a fabricated 160-minute duration appears as an assumption (finding 8) | **Yes** |

What R3–R5 add:
- **R3, calculation (draft "Ana gets $2", wrong; not shipped).** The writer's "She gets 16 USD in change." was removed by the number check. Every reply named its requested model. `prior_answer_reached_reviser` is now reported correctly: `true` only for C9, whose revision was shown a verifier answer.
- **R4, incomplete (draft fabricated "17:05"; not shipped).** The team published no arrival time. Its uncertainty is explicit, as assumptions and two open GAPs.
- **R5, baseline over MCP.** Works as a single real call. On this one prompt it gave the correct, complete answer in 10 s, against the team's 22 minutes with the comparison only as an assumption (R2). This is an observation, not a comparison: one prompt, one run, no judge. The formal comparison is MP23.

### Trace reconstruction (R2, MCP)

Every step can be followed from the trace alone (`results/phase_b/20261128T145107Z_solve_factual.json`):

- **Prompt:**
  - Plan: T1 "Get the chemical symbols of gold and silver"; T2 "Compare the atomic numbers", depending on T1.
  - Generalist draft (correct).
- **Claims:**
  - The extractor admitted C1–C5 from the draft.
  - Specialist T1 admitted C6–C8; specialist T2 admitted C9.
  - T1's gap went to the lead and came back UNKNOWN, so it stayed open.
- **Blind verification:** each claim had a neutral question and a `qwen3:4b` answer. The questions were often off target, and the comparer (on the team's 3B model) misjudged:
  - C2, "Gold has the higher atomic number.", was asked "What is the atomic number of gold?"; the answer 79 does not test the comparison, yet the comparer said "agree";
  - C3 (the IUPAC sentence) was accepted on an answer that does not support it.
- **Consistency and revision:**
  - The 3B consistency checker flagged C2, C7, C8 and C9 as conflicting. No real conflict existed.
  - C2 was revised to "Gold has the atomic number 79.", re-verified (`prior_answer_reached_reviser: true`) and accepted.
  - C7's revision returned unchanged text, so C7 was rejected.
  - C8 and C9 were revised to "Assumption: gold has the higher atomic number."
- **Writer:**
  - The writer returned invalid JSON twice, so the claim-per-sentence writer took over.
  - The leak checker answered for one sentence only. It rejected C1's exact text as "adds information", and left the other sentences unanswered.
  - With nothing surviving, the verbatim finalizer wrote the accepted claims (answer section) and the assumption claims (assumptions section).
- **Final answer:** every sentence cites only accepted claims (answer) or assumption claims (assumptions).

R1 (calculation) can be followed the same way. Its file also records every agent's inputs as sent. The generalist draft said "Ana gets $2", which is wrong, and it was **not** shipped. The writer's "She gets 3 USD change." was removed by the number check ("3" is not in the cited claim).

### Blind verification [REAL]

R1 recorded every blind-verifier request (`inputs_sent.verifier`), and the live test asserts on them:
- each had exactly the five inputs `prompt, question, answer_type, claim_id, tool_results`;
- no claim text appeared in the question or tool results;
- the writer's `claims_json` held only accepted claims, and `assumptions_json` only assumption claims;
- every answer sentence cites only accepted claims.

### Verifier independence (L8)

- **R1 and R2 ran the verifier on a different model family** (Qwen) from the authors (Llama). Every verify event says `same_model_as_author: false`. This is a stronger set-up than same-model checking, **but independence of reasoning is not proven**: both are small models, and agreement can still be shared error.
- A verification after a revision that was shown an earlier verifier answer is flagged `prior_answer_reached_reviser: true`; such an agreement is weaker evidence. No redesign was made, because no defect was demonstrated; this is a measurement for MP23's evaluation.
- **Correction (review M1):** the two real runs were recorded *before* this flag was fixed. In them, the flag is `true` for every re-verification after a revision, including R1 C1 and C2, whose revisions received no verifier answer (`question_leak`, numeric-only feedback). The code now sets the flag only when the answer reached the reviser (`test_review_m1_*`). The stored evidence files were not edited.
- **The deciding comparer runs on the team's model.** `same_model_as_author: false` describes the blind answer only, not the verdict.
- With no override, verify events say `same_model_as_author: true` (**[MOCK]** `test_same_model_verification_is_labelled_as_such`).

### What the real runs show about the system (findings)

1. **The protections held on real output.** The draft never became the answer; unsupported writer sentences were removed; only approved claims were written; every verifier call was blind.
2. **Answer quality with 3B–4B models is poor.** In R1 the 3B extractor produced context-free fragments ("20 USD", "4", "pens_cost * pens_quantity") instead of self-contained claims. A fragment ("20 USD") was accepted and published as the whole answer. Approval does not make a fragment a useful answer. Recommendation (MP23, needs approval):
   - a deterministic self-containedness check at claim admission;
   - and/or a larger team model.
3. **Small-model judges misfire.**
   - A question writer asked "What is the task ID of the claim?"; the verifier answered "C5" and the comparer agreed (R1, C5 was later rejected).
   - The consistency checker raised false conflicts (R2).
   - The leak checker rejected an exact claim copy, and answered only 1 of 8 sentences (R2).
4. **The claim cap has no specialist share.** In R1 the draft's six claims filled `max_claims=6`, and both specialists' claims were dropped ("claim cap reached"). With the default of 24 this is less likely, but still possible.
5. **Latency.** `qwen3:4b` thinking dominates (R1: 395 s of 566 s). A full real job takes 10–22 minutes on this laptop, against 9–15 s for one direct call.
6. **The verbatim finalizer was used in every team run (R1–R4)**, after writer and leak-checker failures. It kept approved work. In R2 it wrote a sentence the small leak checker had (wrongly) rejected, because the sentence is the claim's exact text. This is the Phase A design: exact text needs no model check.
7. **A false conflict vetoed a verified correct answer (R3, C9).**
   - Revision turned "2 USD" into "1 USD" and then into the correct "8 USD". The deterministic recomputation passed (`20 - 3 * 4 = 8`), and the blind verifier (qwen3:4b) agreed.
   - In the last round, the 3B consistency checker flagged a conflict that does not exist ("Cannot be true that pens cost 20 USD and 8 USD simultaneously").
   - The decision table ranks a conflict above a numeric pass, so C9 was rejected at the revision limit.
   - This is the code doing what it is designed to do, with a misfiring judge. **Not changed in MP22.** Recommendation for MP23 (needs approval): let a numeric pass outrank a checker conflict that names no number, or require conflicts to cite the contradicting values.
8. **Unverifiable claims are written as assumptions (R4, C3).**
   - "The train travels for 160 minutes." was invented: no input supports it, and the blind verifier answered `unknown`.
   - The decision table turns an unconfirmed claim into a labelled assumption, so it appears in the Assumptions section. It carries no "Assumption:" prefix in its own text.
   - This is the Phase A design (principle 3: "an explicitly labelled assumption"), and it is not hidden. But it lets a fabricated number reach the output, under "Assumptions". Recommendation for MP23 (needs approval): drop, rather than downgrade, unverifiable claims that state a number not present in the request.
9. **Memory.** A team job with both models loaded drops free RAM by about 2.4 GB (R3: 4.07 → 1.69 GB). Running one job at a time with nothing else open completed all three jobs; the earlier attempt (about 2 GB free at the start) was stopped by the memory guard.

## 6. Failure tests [MOCK]

`tests/test_phase_b.py`, through the real `OpenAICompatibleProvider` with the network replaced:

| Condition | Result |
|---|---|
| Provider unavailable (connection refused) | the job fails with `ProviderError`; no answer |
| Timeout (`ReadTimeout`) in verification | no claim is approved by a verification that never returned; usage unknown, not 0 |
| Rate limit (429 + Retry-After) | retried, then `provider_error` recorded |
| Malformed body / empty content / not JSON / wrong schema (writer) | writer `failed`, claim-per-sentence writer, leak check; only claim texts written |
| Missing usage | every call `total_tokens: null`, cost incomplete |
| Substituted model (all calls / verifier only) | refused (`ModelMismatch`); the job fails / no verdict is used |
| Budget exhaustion | the cap holds; partial or unavailable, approved claims only |
| Healthy run | identity and usage recorded on every call |

Provider-level unit tests for these conditions already existed (`test_provider.py`, `test_hosted_providers.py`, `test_reliability.py`).

## 7. Tests and commands

```
pytest -p no:cacheprovider -q                                    # 939 passed, 8 skipped [MOCK] (after MP22.1)
ruff check .  &&  ruff format --check .                          # clean
SEED_LIVE_OLLAMA=1 pytest -p no:cacheprovider -q -s tests/test_live_ollama.py   # [REAL] 1 passed, 566 s
SEED_TEST_DOCKER=1 pytest -p no:cacheprovider -q tests/test_container.py        # 6 passed
docker run -e SEED_PROVIDER=mock ... ; python scripts/mcp_smoke.py <url> --solve # OK [MOCK]
python scripts/live_smoke.py http://127.0.0.1:8766/mcp --baseline              # [REAL] factual completed (R2); then stopped by memory guard
python scripts/live_smoke.py <url> --only calculation                             # [REAL] R3 completed
python scripts/live_smoke.py <url> --only incomplete                              # [REAL] R4 completed
python scripts/live_smoke.py <url> --only none --baseline                         # [REAL] R5 completed (baseline only)
```

- The 8 skips are environment-only:
  - Docker (run separately, above);
  - Linux root-volume tests;
  - the `0.0.0.0` bind test;
  - the opt-in live test.
- For the MCP live run, start the server with the settings in section 3 plus `SEED_TRANSPORT=streamable-http PORT=8766 SEED_MAX_TRACE_BYTES=0`.
- Run only one job at a time on a laptop.

## 8. Independent review

A read-only reviewer agent (the project's `security-auditor`) reviewed the uncommitted change and both real-model evidence files. It reported **no critical or high findings**.

| Finding | Resolution |
|---|---|
| M1 `prior_answer_reached_reviser` set for every revision, even without a verifier answer (and the docs said so) | Fixed: a flag on the claim record is set only when the feedback held an independent answer (`test_review_m1_*`). Docs corrected; the stored evidence predates the fix |
| M2 Preflight ignored `SEED_VERIFIER_*` | Fixed: the verifier is checked like the other models (`test_review_m2_*`) |
| M3 Verifier inherited the team's OpenRouter pins and reasoning | Fixed: reset unless `SEED_VERIFIER_*` sets them (`test_review_m3_*`) |
| M4 `live_smoke.py` crashed on a bounded (truncated) trace | Fixed: omitted sections are fetched page by page (`test_review_m4_*`). R2 ran with `SEED_MAX_TRACE_BYTES=0` |
| L1 `same_model_as_author` compared requested names only | Fixed: compares the reported model with `model_matches`; `null` when unreported |
| L2 Cost: same id on a differently priced endpoint; verifier prices unused; token totals mix both models | Fixed in MP22.1: per-call pricing by each call's own config (below) |
| L3 The work deadline uses the team's timeout only | Documented |
| L4 `JobService` builds a real verifier even with an injected mock team | Fixed in MP22.1 (below) |
| L5 `.env.example` said "a different base URL" | Fixed (the key is dropped whenever the variable is set) |
| L6 Override provider and config could disagree | Fixed for model names; extended to every config field in MP22.1 (below) |
| L7 Call-record `provider` is the adapter type (`openai`), not the endpoint | Documented |
| L8 Docs understated small-model misfires; the comparer runs on the team model | Fixed in sections 5 and 9 |
| L9 R2 `removed_sentences` lists sentences the verbatim finalizer re-added | Documented: they were removed from the writer path, then re-added as exact claim texts |
| L10 A verification question carried the claim's expression | Pre-existing (Phase A); the numeric check overruled the wrong "agree" |
| T1–T5 Test gaps | Fixed: an override through the real adapter (the team key never reaches the verifier endpoint; identity checked against the verifier's config); the timeout test asserts the verifier was called; sentences must cite at least one claim; the live test checks the `prompt` input; a priced positive control for cost |

The reviewer confirmed:
- **Identity:** each override uses its own adapter and identity check, and all 96 real call records name the requested model.
- **Key handling:** no key reaches another endpoint or any trace.
- **Shared limits:** overridden calls share the cap, reserve and semaphore.
- **Blind inputs:** all 7 R1 verifier requests had exactly the five claim-free inputs.
- **Citations:** both final answers cite approved claims only.
- **Verbatim finalizer:** acceptable (exact claim text cannot carry unapproved content).

### Corrective pass (MP22.1)

An external review of the full PR #11 diff found three correctness problems in the provider and model metadata. They are fixed in a follow-up commit on the same branch. No stored R1–R5 evidence was edited. Under the new rule, R1 and R2 (team and verifier on the same Ollama server) still read `same_model_as_author: false`.

| Finding | Fix | Tests |
|---|---|---|
| 1. `_verifier_identity` normalised the verifier's reported name with the **team's** Ollama rule | `provider.same_model(team_cfg, verifier_cfg, reported)` reads each side under its own config and returns `null` when the names cannot be compared reliably | `test_mp221_same_model_*` (both Ollama, hosted/Ollama, Ollama/hosted, unreported, hosted endpoints), `test_mp221_pipeline_reads_the_verifier_*` |
| 2. Override validation compared model names only | Every `ModelConfig` field of the provider's own config must equal the recorded config. Field names only in the error | `test_mp221_matching_*`, `*_different_model_*`, `*_different_base_url_*`, `*_incompatible_config_*` |
| 3. Cost used team prices for verifier calls with the same model id | Per-call prices from each call's config; `null` when any is unpriced or usage is missing; the verifier never inherits team prices | `test_mp221_cost_*`, `test_mp221_verifier_never_inherits_team_prices` |
| Lifecycle: the verifier's HTTP client | `JobService.aclose()` closes the clients it built; injected providers are left to the caller | `test_mp221_job_service_closes_*` |
| Injection: an injected mock team still got a real verifier from settings | No verifier is built beside an injected team provider | `test_mp221_injected_mock_never_builds_a_real_verifier` |

Independent review of the corrective pass (read-only `security-auditor`): **no critical or high findings**.

| Finding | Resolution |
|---|---|
| M1 `same_model` said `false` for different names on two different Ollama servers (names are local aliases) | Fixed: `null` unless both are on the same server (`test_mp221_same_model_both_ollama`) |
| M1b Ollama is detected by `:11434` in the base URL; behind a proxy or on another port it is treated as hosted | Documented. On the same endpoint the adapter's identity check already refuses a reply naming `name:latest` for `name` there, so no verdict uses it |
| M2 A 200 reply with a malformed body was not marked as unknown usage (pre-existing): a later good attempt looked fully counted | Fixed: usage and cost become unknown (`test_mp221_malformed_then_good_reply_*`) |
| L3 `cost_usd()` alone does not see attempts cancelled in flight | Documented: `usage_report` (the only producer of `estimated_cost_usd`) already marks them unknown |
| L4 Providers without a `ModelConfig` (mocks, wrappers) skip the config check; the team pair is not checked | Documented |
| L5 Injected team, `verifier_model` set, no verifier injected: the verifier runs on the team model | Chosen behaviour (no real endpoint called unasked); the call log names the model actually used |
| L6 A trailing `/` makes one endpoint look like two | Accepted: the result is `null`, never a wrong `true`/`false` |
| L7 `model_matches` is asymmetric (author pinned to a snapshot, reply names the base id: `false`) | Pre-existing, accepted |
| L8 `main()` does not call `aclose()` | Documented in section 9 |

## 9. Known limitations

- **Real-model evidence is five runs (four team runs, one baseline), on three prompts, with 3B–4B local models.** It shows the pipeline and every protection work on real output. It says nothing about quality at scale, or with larger or hosted models.
- **Answer quality was poor:**
  - calculation wrong twice (R1, R3);
  - factual partly right (R2);
  - incomplete-information honest about the missing time, but with a fabricated duration under assumptions (R4).
  These problems are documented; no prompt was tuned.
- **Not run:** any hosted provider (no key, no approval).
- **Model identity** is the model name the server reports.
- **Independence** of the verifier is not proven (L8); the flags in the trace only make it visible. The comparer that turns the blind answer into a verdict runs on the team's model.
- **Small judges misfire** (question writer, comparer, consistency and leak checkers on a 3B model). The protections stop unapproved text, but they cannot make a weak approval correct.
- **Search fairness** (from Phase A) remains open, and must be resolved before Phase C.
- **`same_model_as_author` is often `null` across endpoints (MP22.1).** It is `null` for a hosted team with an Ollama verifier (or the reverse), or two hosted endpoints with different ids, even when the weights may be the same. It is `true` or `false` only when both names follow one naming scheme, and it still rests on the name the server reported.
- **The cost estimate is per config, not per endpoint price list.** Two configs with equal prices are priced the same, whatever the endpoint actually charges. The estimate is only as right as the `*_PRICE_*` values given; provider-reported cost (`reported_cost_usd`) remains the per-call record of charges.
- **HTTP clients at shutdown.** The MCP server keeps one client per model for its lifetime. `main()` does not call `JobService.aclose()`, so the clients are released at process exit. There is no per-job leak: clients are built once per process, not per job.
- **Config checks need a config.** A provider object without a `ModelConfig` (the mock, or a wrapper around the real adapter) is not compared, and the team's own provider is not checked against the runner's config. Ollama is recognised only by port `11434` in the base URL.
