# MP9: evaluation fairness and blind judging

Date: 2026-11-28. Branch `hosted-provider-integration`. PR #7, open and **not merged**.

**No live call, experiment, key, account, purchase or deployment.** Everything here is
implemented and tested with mock providers. **No result has been achieved, and none is claimed.**
`.env`, `.claude/settings.json`, `.codex/` and `results/` were not modified.

The durable protocol is `docs/EVALUATION_PROTOCOL.md`. This report records what MP9 changed and
how it was tested.

> **Superseded terms (MP11).** Arm C, called "equal-budget" below, is now named the
> **token-budget-matched baseline**: it matches reported input and output tokens, which does not
> establish equal underlying compute (cost and latency are measured separately). The judge now
> sees `Answer 1`/`Answer 2`, not A/B. The 120 per-job limit now counts every outbound model
> HTTP attempt, not logical calls. The result key `equal_budget` is unchanged. See
> `docs/MP11_EVALUATION_INTEGRITY_REMEDIATION.md`.

## 1. Verdict

**Complete at code level, mock-tested.**

- There are three arms (A, B, C), and C is budget-matched to B per item within 5%.
- Every pair is judged blind in both orders, with position sensitivity reported.
- Team fallbacks are separated from genuine team answers.
- All arms share one answer format.
- The manifest records every setting, and resume refuses any change.

What still needs live confirmation is listed in section 9.

## 2. Starting state

- `hosted-provider-integration` at `e962f24`, PR #7 open with CI green, a clean tree apart from
  the untouched untracked `.claude/settings.json` and `.codex/`.
- MP9 commits:
  - `f3510f8`: answer format, selector prompt, per-call seed, workload limits, team outcome;
  - `cc2a253`: three-arm harness, equal-budget controller, double-order judging;
  - `6d17dab`: fairness tests;
  - `c8f6f05`: docs;
  - plus the commit adding this report.

## 3. Three arms

- **A, `baseline`:** one call to `generalist_answer`, temperature 0.3 (kept as documented).
- **B, `team`:** the full pipeline, unchanged in architecture. Its per-role temperatures are
  recorded in `metadata.prompt_versions.prompts.*.temperature`.
- **C, `equal_budget`** (`seed_chain/evaluation/equal_budget.py`):
  - candidates come from `generalist_answer` with seeds base + 1000 + i;
  - one `self_consistency_selector` call picks one candidate; it never writes new text;
  - C uses arm A's model configuration, identical to B's (the preflight and the manifest check
    this);
  - its inputs are limited to the request, its own candidates, B's token total and A's token
    total. A test checks every request C makes for team-only content.

Search is disabled for all three arms; the evaluation refuses `SEED_SEARCH` other than `none`.

## 4. Equal-budget methodology

- **Target:** arm B's total application-model tokens for the item, as reported. Arm C is not
  run when that total is unknown.
- **Counted:** every C call: candidates, the selection, and failed calls, using the rejected
  replies' reported tokens.
- **Controller:** before each candidate, it predicts that candidate's tokens and those of the
  selection call that would follow, and stops if the total would exceed target × 1.05. Other
  stops:
  - 60 candidates;
  - the call budget;
  - 3 failures;
  - a selector prompt over 30,000 tokens (the context limit);
  - unknown usage.
- **Report:** per item, the target, actual tokens, deviation in tokens and percent,
  `budget_matched`, `stop_reason` and `unmatched_reason`. Pairs involving C carry
  `budget_matched`, and summaries give `budget_matched_only` statistics.
- **Mock demonstration** (not a result): two items matched at −0.57% and −0.01%, using 33 and
  35 candidates.
- **Limitations:**
  - It matches tokens, not cost or latency, which are reported separately.
  - Granularity is one candidate.
  - Very large budgets hit the selector context limit, which leaves the item under budget and
    unmatched. Hierarchical selection is not implemented.
  - Seeds only help where the provider honours them.

## 5. Fallback handling

- **In results:** `pipeline.solve` adds `outcome: {team: completed | fallback}`. A fallback
  records its `kind` (`budget` or `provider_error`), `stage`, `calls_used` and `reason`. MCP
  users still receive the labelled baseline text.
- **In the harness:** a team row's `outcome` is `completed`, `fallback`, `failed` or
  `incomplete`.
  - A non-completed team answer gets `judge_text: null` and is never scored for unsupported
    claims.
  - Every pair that includes it is `not_run`, never a win, loss or tie.
  - Summaries report `outcomes`, `fallback_rate`, `fallbacks` (per item: kind, stage, calls) and
    `operational` (every run that made calls). Quality metrics use genuine completions only.
- **Call budget:** a first verification pass costs `8 + 2·tasks + 3·claims`. With 40 claims
  this was 140, more than the 120 cap, so normal runs could exhaust it in verification alone.
  The cap is unchanged; `max_claims` is now 24 (92 calls), and startup refuses limits that do
  not fit. Revisions, gap answers and re-asks can still exhaust the budget; those runs fall back
  and are reported.

## 6. Shared answer format (M4)

- **Source:** `prompts/shared/answer_format.md`, injected into `generalist_answer` (arms A and
  C) and `closed_book_writer` (arm B). `seed_chain/answer_format.py` uses the same file.
- **Judge-visible text:** `Answer:` then `Assumptions and caveats:` with one item per line, or
  `- None stated.`.
  - Claim tags are removed.
  - Free text is moved under the headings without rewording.
  - A content line that merely starts with "Answer" is not taken as a heading.
  - `answer` and `judge_text` are stored separately.
- **Tests:** identical headings for all arms; no claim tags or arm names in what the judge sees;
  assumptions and caveats preserved; "Assumptions: none" turned into "None stated." once.
- **Remaining cue:** the team's claim-built sentence style may still be recognisable. That is
  documented, not solved.

## 7. Blind judging in both orders

- **Mechanics:** neutral A/B labels. The first order is a seeded random draw, stored as
  `first_positions`; the second order is its exact reverse. Both raw verdicts are kept as
  `response` and mapped to arms only after they return.
- **Pairs:** A–B, A–C and B–C, plus ablations against A.
- **One outcome per pair:** `stable_x`, `stable_y`, `stable_tie`, `position_sensitive`,
  `unjudged` or `not_run`.
- **Summary per arm and opponent:** stable wins, losses and ties, position-sensitive, unjudged
  and not run, and `order_reversal_disagreement_rate`. Each pair counts once.
- **Failures:** a failed or truncated judge leaves the pair `unjudged`.

## 8. Tests and results

- **New:** `tests/test_evaluation_fairness.py`, 34 tests, mocked:
  - **three-arm execution:** same prompt, same configuration, search off, arm C isolated;
  - **budget controller:** matched within tolerance with every call counted; over and under
    budget; unknown usage; failed candidates counted; deterministic seeds; an invalid selection;
    the selector context guard; an unknown team budget, which does not run C;
  - **fallback:** pipeline outcome; a fallback never judged or scored, with its rate reported;
    the workload limit relationship;
  - **shared format:** the same instruction everywhere; content preserved; no identity leaks
    to the judge;
  - **double order:** 7 classification cases; reversed mapping and position-bias reporting; one
    failed order leaves the pair unjudged;
  - **reproducibility:** every manifest setting recorded; resume refused for 5 kinds of change;
    benchmark validation and objective metrics; generation and judge costs kept separate; old
    results never overwritten.
- **Existing tests updated to the new protocol with the same intent** (no assertion weakened):
  - `test_checkpoint.py`: arm sequences include `equal_budget`; resume still reproduces the
    judge order, now via `first_positions`; the latency-free comparison drops nested latency.
  - `test_evaluation.py`: four pairs including the ablation; stable ties in place of ties; judge
    mapping and both orders checked per comparison; the random-first-order check is over all
    comparisons.
  - `test_observability.py`: provider build order includes arm C; failed judges are `unjudged`
    and never ties; failed arms are `not_run`.
  - `test_prompts.py`: 15 prompts (the new selector).
  - `test_reliability.py`: a 40-call budget is now refused (below one verification pass), and
    the runner check uses 100.
- **Local, on `c8f6f05`:** `pytest -q` gives **562 passed, 7 skipped** (5 Linux root tests, the
  Docker build, the 0.0.0.0 bind). `ruff check .` and `ruff format --check .` are clean.
- **CI:** see section 10.

## 9. Remaining blockers (all need explicit approval)

1. **No OpenRouter credit limits exist.** Keys A ($4) and B ($1), with auto-recharge off, must
   be created first.
2. Live smoke tests: provider and model fields, reasoning off on Qwen3-14B, pinned routing and
   reported cost on real replies.
3. **Arm C on real token sizes:** check that budgets are matched on real items (granularity and
   the selector context limit).
4. **Benchmark preregistration:** commit the items, references, expected-answer patterns and
   rubric, and record the sha256, before any primary run.
5. The primary experiment has not been run.
6. Public deployment has not been done.

## 10. CI

CI run **46068545456** on `c8f6f05`:

- `test` succeeded: Ruff clean (69 files formatted); **551 passed, 1 skipped** (only the Docker
  build test, so the Linux root tests ran); HTTP suite 17 passed. In total that is 569, matching
  the local 562 + 7.
- `container` succeeded: build, smoke test `OK`, restarts, graceful stop (`exit code: 0`),
  Railway-style root start and the non-root negative case (`exit code: 1`, expected).

The commit adding this report changes documentation only; its CI result is in the PR checks.
