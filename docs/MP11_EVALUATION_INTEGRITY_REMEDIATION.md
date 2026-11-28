# MP11: evaluation integrity remediation

Date: 2026-11-28. Branch `hosted-provider-integration`. PR #7, open and **not merged**.

**No live call, experiment, key, account, purchase or deployment.** Everything here is
implemented and tested with mock providers, mocked HTTP transports and throwaway local Git
repositories. No benchmark question, reference answer or rubric was created. **No result has
been achieved, and none is claimed.** `.env`, `.claude/settings.json`, `.codex/` and `results/`
were not modified. No mocked request body is evidence of how a live provider routes a request.

The durable protocol is `docs/EVALUATION_PROTOCOL.md` (now `three-arm-double-order-v2`).

## 1. Executive summary

MP10 found no critical runtime defect, but found that results could overstate what they show:
provider pinning could look confirmed when it was not, pairwise views used different item sets,
degraded team runs looked clean, unknown usage could pass as zero, a 5.004% deviation was
accepted after rounding, and the 120 "call" cap counted logical calls rather than HTTP requests.

All sixteen findings are addressed in code, tests and documentation. The harness now:

- records and aggregates provider and model identity for every application-model call;
- refuses to call a development run verified;
- in primary mode, requires a committed preregistration manifest and stops at the first
  unverified reply;
- keeps an outcome for every preregistered item and every arm, with explicit denominators;
- reports pairwise results over all items and, separately, over the common items;
- separates clean from degraded completions;
- caps real HTTP attempts;
- compares the arm C tolerance exactly and reserves the selector's budget;
- preserves answer structure in every arm;
- uses neutral `Answer 1`/`Answer 2` judge labels.

Old checkpoints are refused for resume, never reinterpreted.

## 2. Commits

- Starting commit: `0eb2c22` (PR #7 head, CI green), verified before any change.
- Final commit: the PR #7 head commit that adds this report (a commit cannot name its own hash).

## 3. Findings and status

| # | Finding | Status | Main files | Test evidence (`tests/test_evaluation_integrity.py` unless noted) |
|---|---|---|---|---|
| N1 | Provider verification not visible or enforceable | Fixed | `seed_chain/identity.py`, `provider.py` (Runner guard, `IdentityUnverified`), `harness.py` (`--mode`, `identity_report`, `_stop_if_unverified`) | `test_call_identity_states`, `test_primary_policy_stops_generation_on_an_absent_provider_field`, `test_development_run_never_claims_verified_pinning`, `test_pinning_is_verified_only_for_a_primary_run_with_every_arm_verified`, `test_primary_mode_refuses_mock_subsets_and_unpinned_models`, `test_an_arm_where_nothing_answered_is_a_failure_not_an_identity_violation` |
| N2 | Pairwise survivorship bias, differing denominators | Fixed | `harness.py` (`accounting`, `pairwise_report`, `quality_coverage`) | `test_all_item_and_common_item_reporting`, `test_items_not_reached_are_not_run_and_the_running_item_is_interrupted` |
| N3 | Degraded team runs counted as clean | Fixed | `harness.py` (`completion_grade`, `by_completion_grade`) | `test_completion_grade` (5 cases), `test_degraded_team_completions_are_not_clean` (extraction, consistency, both), `test_clean_team_completion` |
| N4 | Unknown usage treated optimistically | Fixed | `provider.py` (non-200 and transport failures make usage unknown; a failed call with no reply counts in `calls_without_usage`), `equal_budget.py` | `test_a_failed_request_without_usage_is_unknown_not_free`, `test_a_retried_call_has_unknown_usage`, `test_arm_c_stops_conservatively_on_unknown_usage_and_keeps_the_failure` |
| N5 | "Equal budget" wording | Fixed | `equal_budget.py` (`LABEL`), `harness.py` labels and help, README, protocol, MP9 note | `test_arm_c_is_labelled_token_budget_matched`, `test_no_document_or_label_claims_equal_compute` |
| N6 | Arbitrary dated suffix accepted; snapshot drift | Fixed | `provider.py` (`valid_snapshot_suffix`), `identity.py` (experiment snapshot, drift) | `test_snapshot_suffix_must_be_a_real_date` (12 cases), `test_other_models_still_never_match`, `test_snapshot_drift_across_calls_and_arms_is_a_mismatch_and_stops_primary`, `test_resumed_runs_keep_the_first_snapshot` |
| N7 | Team answers flattened to one paragraph | Fixed | `answer_format.py` (`join_blocks`, v2), `pipeline.py` (`render_text`), `prompts/shared/answer_format.md` | `test_team_answer_structure_is_preserved` (6 cases), `test_mixed_content_keeps_every_word_and_drops_only_claim_tags`, `test_render_text_keeps_structure_and_claim_tags`, `test_baseline_lists_tables_and_headings_survive_normalisation`, `test_both_arm_kinds_share_one_visible_contract` |
| N8 | Cap counted logical calls, not HTTP attempts | Fixed | `provider.py` (`before_send` hook, `provider_request_attempts`), `models.py`, `mock.py`, `harness.py` | `test_first_attempt_counts_once`, `test_every_transport_retry_is_an_attempt` (1, 2), `test_a_json_reask_is_another_attempt`, `test_cap_reached_before_a_request_sends_nothing`, `test_cap_reached_during_a_retry_sequence`, `test_resume_carries_over_attempts_of_discarded_work` |
| N9 | Deviation rounded before comparison | Fixed | `equal_budget.py` (`within_tolerance`, exact `Fraction`) | `test_tolerance_is_compared_unrounded` (6 cases), `test_a_deviation_that_rounds_to_five_percent_is_unmatched` |
| N10 | Untested failure paths | Fixed | tests | every case listed in MP10 N10 (see section 13) |
| N11 | Selector re-ask could overshoot | Fixed | `equal_budget.py` (`SELECTOR_MAX_ATTEMPTS`, token and attempt reservation), `provider.py` (`Runner.json(max_attempts=)`), `--selector-attempts` | `test_selector_reservation_scales_with_its_attempts`, `test_selector_usage_is_in_the_total_and_an_overshoot_is_unmatched`, `test_an_invalid_selector_reply_is_not_re_asked_beyond_its_reservation`, `test_arm_c_keeps_request_attempts_for_the_selection` |
| N12 | No preregistration manifest | Fixed (mechanism only; no benchmark created) | `seed_chain/evaluation/prereg.py`, `harness.py` | `test_preregistration_*` (14 tests on temporary Git repos), `test_primary_mode_without_a_manifest_is_refused_before_any_call`, `test_print_run_settings_matches_what_verify_compares` |
| N13 | A/B judge labels collide with arm names | Fixed | `prompts/runtime/pairwise_judge.toml`, `models.py` (`PairwiseVerdict`), `harness.py` | `test_judge_sees_answer_1_and_2_and_no_arm_identifier`; `test_evaluation.py`, `test_evaluation_fairness.py` updated to the new labels |
| N14 | Disagreement denominator implicit | Fixed | `harness.py` (`pair_stats.position_disagreement`) | `test_position_disagreement_shows_numerator_denominator_and_exclusions` |
| N15 | Ollama `name` vs `name:latest` | Fixed (Ollama only) | `provider.py` (`is_ollama`, `model_matches(ollama=)`) | `test_ollama_latest_tag_is_equivalent_only_for_ollama` |
| N16 | User-visible output change undocumented | Fixed | `README.md` (Release notes) | documentation |

## 4. Code changes

- `seed_chain/identity.py` (new): per-call identity, `IdentityGuard` (development / primary
  policy, experiment snapshot, drift), `arm_identity`, the policy manifest.
- `seed_chain/evaluation/prereg.py` (new): manifest schema, `run_settings`, `verify`.
- `seed_chain/provider.py`: request-attempt hook and counter, unknown usage on failed attempts,
  `IdentityUnverified`, strict snapshot dates, Ollama matching, `Runner.json(max_attempts=)`,
  `Runner.attempts_left()`.
- `seed_chain/models.py`: `Usage.provider_request_attempts`; `PairwiseVerdict.winner` is
  `"1"|"2"|"tie"`.
- `seed_chain/mock.py`: the mock counts one request attempt per call.
- `seed_chain/evaluation/equal_budget.py`: token-budget-matched label, exact tolerance, selector
  and attempt reservation, failure metadata.
- `seed_chain/evaluation/harness.py`: modes, identity, completion grades, all-item accounting,
  pairwise all-items and common-items views, explicit denominators, attempts in rows and
  disclosure, versions and resume keys, resume carryover, printed summary.
- `seed_chain/answer_format.py`, `seed_chain/pipeline.py`, `prompts/shared/answer_format.md`:
  structure-preserving answers.
- `prompts/runtime/pairwise_judge.toml`: neutral labels.
- `seed_chain/preflight.py`, `seed_chain/config.py`: wording of the request-attempt cap.

## 5. Provider verification policy

States `verified`, `unverified`, `mismatch`, `unknown` per call, plus `not_applicable` per arm
run when no call returned a reply. An absent provider field is `unknown`, never `verified`.

- **Quantization:** requested only. OpenRouter replies carry `provider` but no quantization
  field (checked in OpenRouter's current API reference), so it stays `unknown`.
- **Development mode:** records everything; `provider_pinning_verified` is always false.
- **Primary mode:** refuses unless every application model is an OpenRouter model with a pinned
  provider, quantization and fallbacks off. The first reply not verified for both provider and
  model, or with snapshot drift, latches the job (no further request), makes the arm
  `unverified` (never judged, outside verified metrics) and stops the run (exit code 3, the
  checkpoint says why).
- **Judge:** tracked by a separate guard and reported in `identity.judge`; not enforced.

## 6. Pairwise and all-item aggregation

- `accounting` (`pairwise-all-items-v1`): an outcome per item per arm, and rates as
  `{value, numerator, denominator}` over the preregistered items.
- `pairwise.all_items`: each pair over all items. Missing comparisons are `not_run` with
  reasons, never ties or losses.
- `pairwise.common_items` (`common-items-v1`): only items where A, B and C were all judgeable.
- `summary.<arm>.quality_coverage`: completed-only quality stated with its coverage. There is
  no combined quality/completion score.

## 7. Clean and degraded completions

`completion_grade` is `clean` or `degraded`, with `degraded_stages`, `degraded_stage_count` and
`degradation_reasons`. A clean team run has every stage `completed` or `skipped` (ablation),
observed from a mock run. Failed extraction, consistency, verification, writer or leak-check
stages all still return an answer and are therefore `degraded`. `outcome` stays `completed` for
API compatibility. Quality is reported for all completions and separately per grade.

## 8. Token-budget-matched terminology

Arm C is the **token-budget-matched baseline**. It matches reported input and output tokens
only. That does not establish equal underlying compute; cost and latency are measured
separately, and items outside the tolerance are unmatched. The result key `equal_budget` and the
module name are kept so stored results stay readable.

## 9. HTTP request-attempt accounting

| Situation | Logical calls | Request attempts |
|---|---|---|
| One successful call | 1 | 1 |
| 503, 503, then 200 | 1 | 3 |
| Invalid JSON, then valid (re-ask) | 2 | 2 |
| Cap 2, server always 503, 4 retries allowed | 1 | 2 (no third request; `budget_exhausted`) |

- The cap is checked and incremented immediately before each `POST`, with no `await` between
  the check and the increment.
- Default and maximum: 120 attempts per job.
- Judge runners are separately capped and reported.
- Search requests are not counted.
- The cap is not a spending limit: provider-side credit limits are still required.

## 10. Formatting preservation

Free text keeps every line. Team writer entries are joined by `join_blocks`: list items and
table rows on their own lines, headings and paragraphs apart, prose sentences together. Only
claim tags are removed; nothing is reworded, dropped or added. The original answer and the
judge-visible text are stored separately. The same contract applies to all three arms.

## 11. Selector budget reservation

- `SELECTOR_MAX_ATTEMPTS = 1` by default, configurable with `--selector-attempts` (1–3) and
  recorded in metadata.
- Before each further candidate the controller reserves the selector's estimated tokens times
  its attempts, and its worst-case request attempts.
- Selector usage is part of the total; an overshoot is unmatched.
- Trade-off: with one attempt, an invalid selector reply fails arm C for that item, visibly.

## 12. Preregistration manifest

The schema is in section 10 of the protocol and the module docstring.

- `materials_commit`, recorded in the manifest, must be a strict ancestor of the manifest
  commit. The manifest commit is derived from Git, so the manifest never names its own commit.
- The manifest commit must be an ancestor of the run commit.
- File hashes are of committed Git blobs, so line-ending conversion cannot change them.
- `--print-run-settings` prints the exact `run_settings` to declare.
- Development mode is the default and cannot be mistaken for a primary run (`run_mode`,
  `preregistered: false`, a note).

## 13. Tests and results

Local, Windows, Python 3.12 (project `.venv`):

- Before the changes: 562 passed, 7 skipped.
- After: **668 passed, 7 skipped** (675 collected). The new file `test_evaluation_integrity.py`
  has 106 tests.
- **Skipped:**
  - 1 Docker container test: Docker is not running on this machine; CI's `container` job runs it.
  - 5 root-only entrypoint tests (Linux with sudo; CI runs them).
  - 1 `0.0.0.0` bind test (CI only).
- `ruff check .`: all checks passed. `ruff format --check .`: all files formatted.
- **Coverage:** not measured. `pytest-cov` is not installed and none was added.
- **Changes to existing tests:**
  - judge labels `A`/`B` became `1`/`2`, and `answer_a`/`answer_b` became `answer_1`/`answer_2`;
  - the result key set now includes `accounting`, `pairwise` and `identity`.

  No assertion was removed or loosened.

MP10 N10 failure paths and where they are tested:

| Path | Test |
|---|---|
| Arm C reaches the request-attempt budget | `test_arm_c_stops_at_the_request_attempt_cap`, `test_arm_c_keeps_request_attempts_for_the_selection` |
| Arm C stops after three failed candidates | `test_arm_c_stops_after_three_failed_candidates` |
| Provider-error fallback | `test_provider_error_fallback_is_a_fallback_not_a_completion` |
| Incomplete team outcome | `test_team_outcomes_map_to_item_outcomes` |
| Degraded team completion | `test_degraded_team_completions_are_not_clean` |
| Unknown provider identity | `test_primary_policy_stops_generation_on_an_absent_provider_field` |
| Model snapshot drift | `test_snapshot_drift_across_calls_and_arms_is_a_mismatch_and_stops_primary` |
| Missing usage after a transport failure | `test_a_failed_request_without_usage_is_unknown_not_free` |
| Preregistration missing | `test_preregistration_missing_manifest`, `test_primary_mode_without_a_manifest_is_refused_before_any_call` |
| Preregistration hash mismatch | `test_preregistration_hash_mismatch` |
| Pairwise all-item reporting | `test_all_item_and_common_item_reporting` |
| Common-items reporting | `test_all_item_and_common_item_reporting` |
| Position-reversal denominator | `test_position_disagreement_shows_numerator_denominator_and_exclusions` |
| Exact unrounded tolerance boundary | `test_tolerance_is_compared_unrounded` |

## 14. CI

CI (`test`, including the root and HTTP suites, and `container`) runs on the final pushed head
of PR #7. The status is recorded on the PR; this report cannot contain the result of the run
that includes it.

## 15. Remaining live-provider uncertainties

- Whether OpenRouter replies report `provider` on every call. If they do not, primary mode
  stops by design.
- Whether failed (non-200) or timed-out requests are billed. They are treated as unknown, which
  makes affected items unmatched and their cost unknown.
- Whether the pinned endpoint honours quantization. It is not reported, so it stays unverified.
- Whether the snapshot suffix OpenRouter returns is stable across a run.
- Whether `seed` is honoured.

## 16. Remaining blockers

- Provider-side credit limits on keys A and B (auto-recharge off).
- Live OpenRouter smoke tests (identity fields, usage on failures).
- Live Tavily validation.
- A development three-arm run.
- Creating the actual benchmark, references and rubric, then preregistering them with the
  manifest.
- The primary experiment.
- Railway deployment and an external audit.
