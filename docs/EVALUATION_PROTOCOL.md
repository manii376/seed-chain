# Seed Chain evaluation protocol (three arms, double-order blind judging)

Protocol version `three-arm-double-order-v1`, implemented in `seed_chain/evaluation/harness.py`
and `seed_chain/evaluation/equal_budget.py`.

**Status: implemented and mock-tested only.** No live experiment has been run. Nothing in this
document is a result. The aim is a comparison that could show either that Seed Chain helps or
that it does not.

Labels: **[impl]** means implemented and covered by mocked tests. **[hyp]** means a design
assumption that only a live run can confirm.

## 1. Three arms

| Arm | Name | What it does | What it shares |
|---|---|---|---|
| A | `baseline` | One direct answer: the `generalist_answer` prompt, temperature 0.3 | The application model and its configuration (model, pinned provider, quantization, reasoning, seed, output budget); search off; the same user prompt; the shared answer format |
| B | `team` | The full Seed Chain pipeline: planner, specialists, claims and evidence, blind verification, comparison, communication, consistency, revision, closed-book writer and leak check. Per-role temperatures are recorded in `metadata.prompt_versions`. | Same as A |
| C | `equal_budget` | The same single model writes N independent candidates (the `generalist_answer` prompt, temperature 0.3, its own seed each), then picks one with `self_consistency_selector` (temperature 0.0) | Same as A. It receives only the original request, its own candidates, arm B's token total for the item (its target), and arm A's token total (a size estimate) |

**[impl]**

- Arm C never receives arm B's answer, claims, evidence, verification results, drafts or trace.
  A test checks every request arm C makes.
- The evaluation refuses to run unless `SEED_SEARCH=none`, because only the team could search.

## 2. Equal-budget method (arm C)

- **What is matched [impl]:** total application-model tokens (prompt plus completion, as reported
  by the provider). This covers every call of arm C, including the selection call and failed
  calls, compared against arm B's total for the same item. Judge tokens are never part of
  either budget.
- **How the controller decides [impl]:** before each extra candidate it estimates:
  - that candidate's cost, from the mean of earlier candidates (for the first one, arm A's
    total);
  - the selection call that would follow: the request's prompt tokens, plus every candidate's
    completion tokens, plus a 600-token template estimate.

  It stops when the estimated total would exceed the target by more than the tolerance.
- **Other stops:**
  - 60 candidates;
  - the per-job call budget (one call is kept for the selection);
  - 3 failed candidates;
  - a selector prompt that would exceed 30,000 tokens (Qwen3-14B has a 40,960-token context
    and keeps 8,192 for output);
  - any call whose usage is unknown.
- **Recorded after every call:** the token usage, read back from the call log.
- **Reported per item:** `budget.target_tokens`, `actual_tokens`, `deviation_tokens`,
  `deviation_pct`, `budget_matched`, `stop_reason` and `unmatched_reason`.
- **Tolerance:** |deviation| ≤ 5% of the target.
- **Not equal-budget [impl]:**
  - an item outside the tolerance;
  - any call with unknown usage;
  - arm B's usage unknown (then arm C is not run at all);
  - arm C failing.

  Each of these is `budget_matched: false`. Comparisons involving arm C carry
  `budget_matched`, and summaries report a separate `budget_matched_only` breakdown. An
  unmatched item is never presented as an equal-budget comparison.
- **Seeds [impl]:** candidate i uses the base seed + 1000 + i; arm A and the selection use the
  base seed. All are deterministic and none comes from a runtime hash.
- **Limitations [hyp]:**
  - Tokens are matched, not cost or latency. Those are reported separately.
  - Granularity is one candidate. When the target is small compared with one candidate (for
    example, a team that stopped early), 5% may be unreachable and the item is unmatched.
  - Large budgets can hit the selector context limit first, which leaves the item under budget
    and unmatched. Hierarchical selection would avoid this; it is not implemented.
  - A seed improves repeatability only on providers that honour it.

## 3. Shared answer format

- **One file [impl]:** `prompts/shared/answer_format.md`. Its sha256-based version is recorded in
  `metadata.prompt_versions.answer_format`.
- **Injected into every answering prompt [impl]:**
  - `generalist_answer` (arms A and C) gets it as plain text;
  - `closed_book_writer` (arm B) gets it as JSON fields;
  - `seed_chain/answer_format.py` reads the same file.
- **Judge-visible text [impl]:** every arm is rendered as `Answer:` followed by
  `Assumptions and caveats:` with one item per line, or `- None stated.`.
  - Team claim tags (`[C1]`, `[S2]`) are removed.
  - Free text is moved under the headings line by line, without rewording, dropping or adding
    content.
  - `answer` (the original output) and `judge_text` are stored separately for every arm.
- **Still possible [hyp]:** the team's claim-by-claim sentence style may remain recognisable.
  Formatting removes structural cues, not style.

## 4. Double-order blind judging

- **Pairs [impl]:** A–B, A–C and B–C, plus baseline against each ablation arm.
- **Labels [impl]:** the judge sees neutral labels A and B, the request, the reference notes and
  the two judge texts. It never sees arm names, models or traces.
- **Two orders [impl]:**
  - the first order is drawn from the seeded RNG (`--seed`) and recorded as `first_positions`;
  - the second judgment is the exact reverse;
  - both raw verdicts (`response`) and their mapping back to arms are kept.
- **One outcome per pair [impl]:**
  - `stable_x` or `stable_y`: the same arm wins in both orders;
  - `stable_tie`: both orders tie;
  - `position_sensitive`: the winner changes with order, including one win and one tie;
  - `unjudged`: either judgment failed or was invalid;
  - `not_run`: an arm failed or the team fell back.

  The two judgments are never counted as two observations, and a failure is never a tie or a
  loss.
- **Position-bias reporting [impl]:** per arm and opponent, the summary gives `stable_wins`,
  `stable_losses`, `stable_ties`, `position_sensitive`, `unjudged`, `not_run`, and
  `order_reversal_disagreement_rate`, which is the position-sensitive pairs divided by all pairs
  judged in both orders.
- **Judge [impl]:** the same judge for every pair: `google/gemini-3.8-flash`, its own key,
  pinned provider, reasoning `low`, 8,192 tokens.

## 5. Objective metrics (primary)

Pairwise preference is secondary. A model's opinion is not proof of correctness.

**[impl]**

- **Unsupported-claim rate:** the independent judge model checks each sentence against the
  request and reference.
- **Heuristics:** key-point, caveat and constraint coverage (item fields `key_points`,
  `caveats`, `constraints`), and `reference_match_heuristic` (item `expected_answers`, regular
  expressions). Each is `null` when the item lacks the field; nothing is invented.
- **Rates:** failure rate and fallback rate.
- **Usage:** latency, tokens, and reported and estimated cost.

**Not implemented:** scoring correctness by a human or by an exact-answer key for free-form tasks.
Benchmark items must supply `expected_answers` where an exact check is possible.

## 6. Cost and failure accounting

**[impl]**

- Per arm and per judge operation, the results record calls, failed calls, tokens as reported,
  `reported_cost_usd` (null unless every call reported a charge), `reported_cost_known_usd`
  (a lower bound), estimated cost (separate), latency and calls without usage.
- `disclosure.reported_cost` keeps `arms` (generation) and `judge` apart. `combined_usd` is an
  extra figure, null unless both are complete.
- Failed calls, missing usage and missing cost are never zero.

## 7. Fallback and failure

- **Outcome [impl]:** the team result carries `outcome`:
  - `completed`;
  - `fallback`, with its kind (`budget` or `provider_error`), the stage where it happened,
    `calls_used` and the reason;
  - `failed`;
  - `incomplete`.

  An MCP `solve` fallback still returns the baseline answer to users, labelled as such.
- **In evaluations [impl]:** a fallback or failed team answer is never judged, never scored for
  unsupported claims and never counted as a win, loss or tie. Its pairs are `not_run`.
- **Reporting:** team quality metrics use genuine completions only. `outcomes`, `fallback_rate`,
  `fallbacks` (per item: kind, stage, calls) and `operational` (latency and calls over every run
  that made calls) are reported alongside.
- **Workload limits [impl]:** a first verification pass costs `8 + 2 x max_tasks + 3 x max_claims`
  calls. That is 5 fixed calls (planner, draft, extractor, writer, leak checker), up to 3
  consistency checks, 2 specialist runs per task, and question writer, blind verifier and
  comparer per claim. Startup refuses limits where this exceeds `SEED_MAX_CALLS_PER_JOB`, which
  is capped at 120.
  - The defaults are 6 tasks and 24 claims, which gives 92 calls. `max_claims` was 40, which
    needed 140.
  - Revisions (4 calls per revised claim per round), gap answers and JSON re-asks are not
    covered. A job that needs them beyond the budget falls back, and that is reported.

## 8. Benchmark preregistration

**Required before any primary run** (procedure; the code records the hash):

1. Write the benchmark items: `id`, `prompt`, `reference`, and optionally `key_points`,
   `caveats`, `constraints`, `expected_answers` and `missing_info`. Write the scoring rubric.
   Commit them.
2. Record the commit and the file's sha256 (stored as `metadata.benchmark.sha256`) before any
   live call on those items.
3. Never tune prompts, limits or the protocol on those items. Development uses
   `benchmarks/prompts.jsonl`, which is public example data and not the evaluation set.
4. References are notes for the judge, not ground truth, unless independently verified. Say
   which in the write-up.

The harness validates the item schema (unique ids, a non-empty prompt, string lists, valid
regular expressions) **[impl]**.

## 9. Reproducibility and resume

**[impl]**

- Resume refuses to continue if any of these differ: `seed`, `prompts_file`, `mock`, `arms` (per
  arm: model, base URL, routing, quantizations, fallbacks, reasoning, seed, temperature, output
  budget, JSON mode, timeout, ablations), `judge`, `search`, `git_commit`, `protocol` (version,
  pairs, judging rules), `equal_budget` (controller version, tolerance and limits),
  `prompt_versions` (sha256 and temperature of every prompt, plus the format version),
  `benchmark` (sha256) and `workload` (tasks, claims, call budget, retries, revisions, rounds).
- Resume also replays the judge-order RNG and refuses on any mismatch.
- Results are written to a new file every time (exclusive create); earlier files are never
  modified.

## 10. Settings for the future primary experiment

These have not been run.

| Setting | Value |
|---|---|
| Arms | A, B, C (do not use `--no-equal-budget`) |
| Application model | `qwen/qwen3-14b`, `provider.order: ["deepinfra/fp8"]`, `quantizations: ["fp8"]`, `allow_fallbacks: false`, `require_parameters: true`, reasoning off, seed 1234, `max_tokens` 8192 |
| Temperatures | per prompt, as recorded (baseline and candidates 0.3; selector, verifiers and checkers 0.0; specialists 0.2; planner, writer and revision 0.1) |
| Search | none |
| Workload | 6 tasks, 24 claims, 120 calls, 2 revisions, 1 communication round, 2 retries |
| Equal budget | `equal-budget-v1`, 5% tolerance, at most 60 candidates, selector prompt at most 30,000 tokens |
| Judge | `google/gemini-3.8-flash`, `google-ai-studio`, reasoning low, 8192 tokens, its own key B |
| Judging | `three-arm-double-order-v1`, both orders for every pair |
| Benchmark | a preregistered file whose sha256 is recorded before the run |

**Blocked until:** OpenRouter keys A and B exist with credit limits and auto-recharge off, live
smoke tests pass, and the benchmark is preregistered.
