# Security review — 2026-11-26

An independent, read-only `security-auditor` pass ran over the full implementation. It reproduced the C1, H1 and M1 issues against the code. Every critical, high and medium finding has been fixed or documented below. Regression tests are in `tests/test_security.py`, plus the updated tests in `tests/test_prompts.py`, `tests/test_pipeline.py` and `tests/test_provider.py`.

| ID | Severity | Finding | Resolution |
|---|---|---|---|
| C1 | critical | `round(1, -N)` in a model-written expression made the arithmetic evaluator compute `10**N`. This blocked the event loop for every job (measured: 42 s) | `round` now only accepts integer `ndigits` in [-15, 15]. Constants, unary ops and call results are all bounded, and `OverflowError` is caught. **Fixed** |
| H1 | high | `</data>` breakout: JSON variables like `claim_json` and `task_json` sat inside template `<data>` blocks but were never neutralised | `RuntimePrompt.render` now neutralises **every** value (`<\s*/?\s*data\b[^>]*>`). The double wrapping is also removed. **Fixed** |
| H2 | high | The leak checker failed open: when it errored, every writer sentence survived | It now fails closed: all sentences are withheld and the reason is recorded. **Fixed** |
| H2b | high | A "numeric pass" accepted a claim whenever any number in it equalled a trivial expression (`1+1` let "2 km … 900 million" through) | A pass now needs every other number in the claim to be an operand or to appear in the prompt. Otherwise the result is `partial` and the verdict rules decide. Operands no longer count as the result. **Fixed** |
| M1 | medium | Errors outside `ProviderError` crashed the job: OverflowError, RecursionError on nested JSON, malformed 200 responses | All of these are caught and turned into bounded retries or a `ProviderError`. **Fixed** |
| M2 | medium | The main API key was inherited by an evaluation arm that pointed at a different base URL | A key is not inherited when the arm sets its own `*_BASE_URL`. **Fixed** |
| M3 | medium | Unbounded job queue, and no auth over HTTP | The queue is capped at 4×concurrency and returns "server busy" beyond that. HTTP auth is **documented**: run behind an authenticating reverse proxy. |
| M4 | medium | The LLM comparer alone decided numeric agreement, and yes/no questions could just restate the claim | Python compares numeric blind answers and overrides the comparer. A yes/no question containing every content word of the claim counts as a leak. **Fixed** (still lexical, see limitations) |
| M5 | medium | Search sends model-controlled text to external engines | **Documented.** Search is off by default. |
| L1 | low | `concurrency=0` deadlocked | Floor of 1. **Fixed** |
| L2 | low | The decision broadcast channel was unbounded | Capped at 20 decisions of 300 characters each. **Fixed** |
| L3 | low | Dependents of deleted (re-run) claims stayed accepted | A missing dependency now counts as weak and the dependent becomes an assumption. **Fixed** |
| L4 | low | Two processes sharing one DB mark each other's jobs failed on startup | **Documented.** Give each server its own `SEED_DB_PATH`. |
| L5 | low | Response body size is unbounded, and backoff ran after the last attempt | Backoff **fixed**. Body size is **open** and bounded only by `max_tokens` and the job timeout. |
| L6 | low | The tag regex missed `< /data>` | **Fixed** (H1 regex) |
| L7 | low | Spelled-out numbers ("twelve") slip past the deterministic sentence check | **Open.** The LLM leak checker covers this, and H2 now fails closed. |
| L8 | low | Prompts and results are kept forever, and readable by anyone holding the id | **Documented** |
| L9 | low | CI actions are pinned by tag, not SHA, and there is no lockfile | **Open** (low risk; `contents: read`) |
| L10 | low | Orphaned sibling calls after a `gather` failure | **Open.** Bounded by the per-job call budget. |

The test-engineer independently found 8 bugs. Fixed: the budget exhaustion that was swallowed (root cause: `BudgetExceeded` subclassed `ProviderError`), the fail-open leak checker, operand-based numeric passes, the comma rewrite inside function calls, the `< /data>` regex, duplicate decisions on specialist re-run, and backoff after the final attempt. One finding was a deliberate design choice, not a bug: an empty verified answer does not fall back to the baseline (see decisions.md).

Verified OK by the auditor: blind-verifier input isolation, parameterised SQL, credential handling (SecretStr, no key in errors, logs or eval output), single-pass rendering, and that every loop is bounded.

## Schema-update review (branch `prompt-schema-update`)

The `security-auditor` ran an independent read-only pass over the schema-update diff. It found no critical issues. All high and medium findings are fixed, and each fix has a regression test in `tests/test_schema_update.py`.

| ID | Severity | Finding | Resolution |
|---|---|---|---|
| H1 | high | A low-confidence `disagree` was downgraded to `unverifiable`, and the "given + given" rule then accepted the claim | Only `agree` is downgraded. A weak answer's basis becomes `unknown`, so the given rule cannot fire. **Fixed** |
| H2 | high | The Python numeric override ignored units ("250 mm" vs "250 cm" became agree) | The override now applies only when the blind answer is a bare number; unit-bearing answers keep the comparer's verdict. **Fixed** |
| M1 | medium | JSON-encoding hid `<\n/data>`, and zero-width or full-width tags bypassed neutralisation | Every string leaf is neutralised before encoding, after stripping format chars (Cf) and mapping look-alike brackets, and again after encoding. **Fixed** |
| M2 | medium | A calculation claim whose expression was invalid or removed skipped the numeric check and could be accepted on the comparer alone | A missing or unevaluable expression on a calculation claim now **fails** the numeric check, which sends the claim to revision. One shared `valid_expression` rule covers the contract, repair and evaluator (`//` included). **Fixed** |
| M3 | medium | Leak-detector false positives on percent inputs (15% vs 0.15) | Inputs are matched with percent/decimal equivalence. **Fixed** |
| M4 | medium | A same-model `knowledge` answer at high confidence can confirm the model's own hallucination | **Documented limitation.** `knowledge` confirms only at high confidence; independent sources need search. |
| L1 | low | Lexical leak-detector bypasses: number words, synonyms, unit rescaling, decimal commas | **Documented** (architecture.md "Blind verification enforcement") |
| L2 | low | `assert_blind` rejected independent search results that quote the claim | Tool results are exempt from the claim-text check. **Fixed** |
| L3 | low | Repair notes were not recorded in the claim's own history | They are now logged as a `repair` event. **Fixed** |
| L4 | low | Prompt/Python mismatches (revision "keep unchanged", comparer at medium confidence, specialist example) | Prompts aligned. **Fixed** |

The test-engineer also found three bugs: the contract accepted `//`, the percent-input leak false positive, and verb-form restatements ("wrote" → "write"). All three are fixed, the last via a yes/no named-entity rule.

## Pre-merge review of PR #1

Independent pre-merge pass over the full PR diff.

**Unresolved findings:**
- **Introduced by this PR's feature area:** schema-update **M4** (medium) is the only one. A same-model `knowledge` answer at high confidence can confirm the model's own hallucination. It is mitigated but not solved.
  - Before this PR, a `reasoning`-basis (general knowledge) agreement at **any** confidence was accepted. The PR now requires high confidence for `knowledge`, so the risk is smaller than on `main`.
  - Real independence needs a different verifier model or enabled search.
- **Older, unchanged by this PR:**
  - L5: response body size.
  - L7 and schema L1: the lexical leak detector misses paraphrases and number words.
  - L9: CI actions are pinned by tag, not SHA.
  - L10: orphaned sibling calls.
  - M3, M5, L4 and L8 are documented deployment limits.

**Fixed during this review:**

| Issue | Fix |
|---|---|
| `repair_claim` converted `kind=assumption` + `knowledge` evidence into evidence `assumption`: a logged, but **implicit**, knowledge→assumption downgrade | Repair now fixes the kind (`fact`/`number`) and keeps the evidence. Downgrades happen only in `decide()`, with the reason "downgraded to labelled assumption: … not independently confirmed" |
| The numeric override could upgrade a comparer `disagree` to `agree` on a bare number, which is unit-unsafe when the question asks for a different unit than the claim | Python can now only **veto** an `agree` (agree → disagree), never upgrade one |
| Percent answers ("15%") were compared without scaling | Veto comparison is now percent-aware |
| The repair note said "numeric check skipped", but the check now fails | Note corrected |
| `"Unknown."` with a trailing period failed the unknown-consistency validator | Trailing period accepted |
