# Phase A: core product corrections

Branch `phase-a-product-corrections`, based on `origin/main` `2807bb5`. PR #9
(`attempt-ledger-integrity`) is not touched and not included. Everything below was developed and
tested with the mock provider only: no real model, no paid call, no deployment.

The rule this phase enforces: **nothing that has not passed approval enters the final answer as an
established claim, and the unverified generalist draft is never the team's answer.**

## 1. Defects fixed

| # | Defect (from the audit) | Where it was |
|---|---|---|
| A | A budget or provider stop returned the generalist draft as `final_text` (disclosed as `fallback`), and a stop threw away claims that were already approved. | `pipeline.py` `solve` |
| A' | The 120-attempt cap had no room set aside for the writer and leak checker. A run could spend everything on verification and then fail at the last step. The 900 s job timeout cancelled the job with no answer. | `provider.py` `Runner`, `server.py` |
| B | Gaps were routed once, after **all** layers had run. A re-run replaced the asker's claims after dependants had already used them, and those dependants were then downgraded. | `_specialists` |
| C | Revision got only a generic reason ("independent answer disagrees"). It never saw the verifier's answer and knew nothing about the claim's author. | `_verify_and_decide`, `_revise` |
| D | Identical generalist and specialist claims were each verified separately. | `_admit` |

## 2. Behaviour before and after

| Situation | Before | After |
|---|---|---|
| Budget runs out mid-verification | `final_text` = generalist draft, `fallback.used = "baseline"` | Claims whose verification **and** consistency check finished are decided. The writer, number check and leak checker run on accepted and assumption claims only. Result: `outcome.team = "partial"`, `status = "incomplete"`, `stopped = {kind, reason, stage, completed_stages, ...}`. |
| Stop before anything is approved | Generalist draft returned | `outcome.team = "unavailable"`, `final_answer = null`, and `final_text` says there is no verified answer. Over MCP this is a **failed** job (`error = "no verified answer: ..."`) with the full trace in `partial_result`. |
| Finalization itself cannot run (budget, identity halt) | Fallback | Fails closed: `unavailable`. A leak-checker provider error still withholds every sentence, as before. |
| Server job close to its timeout | Hard cancel at 900 s, job failed | Work stops at `work_deadline(job_timeout_s, model.timeout_s)` (default 675 s) and the job finalizes as above. The hard timeout is still the backstop. |
| Request budget | All 120 attempts available to any stage | `final_reserve = 2 × (max_retries + 1)` attempts (6 by default) are held back for the writer and leak checker while work runs. JSON re-asks and transport retries count against this. |
| Revision the budget cannot pay for | Started, then the job fell back | Not started: the claim is rejected ("revision not started: request budget reserved"), and the revision stage is `partial`. The cost estimate counts 4 attempts for the revision and its re-verification, plus 3 for each accepted dependant it sends back. |
| Verification round larger than the budget | Every claim was verified, then the round's consistency check could not run, so nothing was decided | A round verifies only as many claims as the budget can carry through consistency (`(work_left - (max_retries + 1)) // 3`). The others stay undecided, the team stops, and what was decided is written. |
| Gap from T1, where T2 depends on T1 | T2 ran with T1's first-run claims; T1 was re-run afterwards; T2's claims were downgraded | T1's gap is routed, T1 is re-run, and only then does T2 run, seeing only T1's final claims. Still one bounded round per layer; GAPs raised by a re-run stay open. |
| Ask to a task that has not run yet | Answered from that task's (empty) context, labelled as that task | Answered from the lead's context, and recorded as such (`gap_routing[].note`). |
| Rejected claim | `revision_worker(prompt, claim, "independent answer disagrees")` | `problem` is now a JSON object: decision reason, author (task id or `generalist`), author task, verification question, independent answer with basis and confidence, comparer verdict and reason, numeric check, conflicts, dependency claims. The author may also withdraw the claim (`{"claims": []}`). |
| Revised claim with accepted dependants | Dependants kept the decision made against the old text | Accepted dependants, direct or transitive, go back to `pending` and are verified again in the next round, which stays inside the 2-round cap. |
| Revision relabels a refuted claim "Assumption: ..." | n/a | If the independent check still disagrees, or the number still fails, the claim is sent back or rejected. It is never written as an assumption. |
| Re-run of an asker fails | n/a (old flow) | The first run's claims are restored and verified as usual (warning: "first-run claims kept"). |
| Identical generalist and specialist claim | Verified twice and written twice | The specialist claim is merged into the generalist record (`merged_from`, with its origin, task and evidence) and verified once. |

The blind verifier still gets exactly the 5 claim-free inputs (`build_blind_verifier_vars`, `assert_blind`). Revision feedback exists only after the blind answer, and it goes only to `revision_worker`.

## 3. Contract changes (all additive unless stated)

- **`solve` result:**
  - `outcome.team` gains `partial` and `unavailable`, and loses `fallback`.
  - New `stopped` (null when complete).
  - `status` is `incomplete` for a stopped run.
  - `fallback` is **always `null`**. It is kept so existing readers don't break.
  - `final_answer` is `null` when `unavailable`.
  - New trace keys: `gap_routing`, `claim_trail[].merged_from`, and `specialist_runs[]` fields `merged_into`, `answers_received` and `superseded_claims`.
  - New claim events: `merge`, plus revision events carrying `author`, `revised_by` and `feedback`.
- **MCP:**
  - Tool names, inputs and the job lifecycle are unchanged.
  - Behaviour change: a team run with nothing verified is now a `failed` job (`partial_result` holds the trace). It used to be `completed` with the draft as its answer.
  - `SOLVE_DESCRIPTION` now mentions `partial` and `unavailable`.
- **Event stream:** `stopped` replaces `fallback`.
- **Prompt `revision_worker`:**
  - `problem` may be a JSON object (template variables unchanged).
  - `{"claims": []}` is allowed as withdrawal (`RevisionOutput` no longer requires exactly one claim).
  - The prompt text and its first test case changed, so the prompt's hash in evaluation `prompt_versions` changes.
- **Evaluation harness:**
  - Rows carry `stopped`. `team_metrics` adds `team_outcome` and `stopped_kind`.
  - A `partial` team answer counts as a degraded completion and is judged. An `unavailable` one is `incomplete`: counted as failed and never judged.
  - `docs/EVALUATION_PROTOCOL.md` §9 records this. No preregistered run exists, so no registered protocol was invalidated.
- **No change:** CLAIM, PLAN, GAP, MESSAGE, VERIFICATION QUESTION and the other fixed JSON contracts; SQLite schema; `baseline`; `trace` paging.

## 4. Independent review

A read-only reviewer agent (the project's `security-auditor`) reviewed the uncommitted change. It
found **no path by which the draft, or a pending, rejected or unverified claim, reaches the final
answer**. Its findings and how each was resolved:

| Finding | Resolution |
|---|---|
| **H1** The harness judges a `partial` run as a completed (degraded) team answer | **Kept as a decision, made explicit and tested.** A partial answer is the team's own verified-only output. Excluding it would hide the team's failures from the comparison. It is reported as `completed_degraded`, with `stopped` on the row and `team.team_outcome = "partial"`. `unavailable` is `incomplete`: counted as failed and never judged (`test_review_h1_*`). Revisit before Phase C if you would rather report partial runs as a separate outcome. |
| **M1** A revision could relabel a refuted claim as an assumption, and it was then written | Fixed (`_round`: a revised assumption that is still contradicted is sent back or rejected); `test_review_m1_*` |
| **M2** A failed re-run lost the asker's first-run claims | Fixed (they are restored); `test_review_m2_*` |
| **M3** An identity halt during finalization was reported as a budget stop | Fixed (the exception's own kind is kept); `test_review_m3_*` |
| **M4** Calls cancelled by the deadline left no usage record, so cost could read as complete | Fixed in the pipeline's usage report: `unrecorded_attempts`, and cost is marked incomplete; `test_review_m4_*`. The Runner and attempt ledger are unchanged; their accounting is PR #9's area. |
| **M5** The revision budget check ignored the dependants a revision sends back | Fixed (they are counted). In addition, a verification round is capped at what it can decide; this was found while testing. |
| **M6** The work deadline leaves at most 2 × `timeout_s` for finalization | Open. If finalization overruns, the hard timeout fails the job and the trace is kept, so it fails closed, but approved work is lost. |
| **L1** Any `TimeoutError` was treated as the deadline (and crashed with no deadline set) | Fixed (`asyncio.timeout`, so only our own expiry counts); `test_review_l1_*` |
| **L2** Dependants were re-verified only one level deep | Fixed (transitive); `test_review_l2_*` |
| **L3** `answered_by` was set on unanswered search routes | Fixed; `test_review_l3_*` |
| **L4** A same-layer peer may answer from claims its own concurrent re-run replaces | Open (affects specialist input only) |
| **L5** Source links of superseded claims stayed in the trace | Fixed (removed after the re-run succeeds) |
| **L6** `communication_rounds` above 1 is ignored | Open, pre-existing: one round, as before |
| **L7** Merged records carry the generalist record's task and author | Open, by design: the specialist's provenance is in `merged_from` |
| **L8** `outcome` and `stopped` could be stubbed out of a large trace | Fixed (added to `trace_view.CORE`) |
| **L9** Orphaned planner call when the draft fails; `late_attempt` with providers that lack the hooks | Open, pre-existing |
| Test quality: the A5 test could pass vacuously | Fixed (it now asserts which budgets decide claims). A per-budget sweep was added. |

## 5. Tests

- **New file `tests/test_phase_a.py`:** 98 tests (A1–A8, B1–B5, C1–C6, D1–D5, integration, and one per fixed review finding).
- **Shared invariant checker:** `assert_invariant` checks that:
  - every answer sentence cites only accepted claims;
  - assumption sentences cite only accepted or assumption claims;
  - every accepted claim has a blind verification after its last revision;
  - there is never a fallback;
  - no draft text appears in an unavailable result.
- **Integration test:** cuts the budget at every stage (every 3 attempts) of a run that combines a gap re-run, a duplicate, a revision with a dependant and an unverified draft sentence.
- **Existing tests whose assertions encoded the removed fallback,** or the exact attempt where an old budget cut landed, were rewritten to the new behaviour. Each still checks the stage, outcome and accounting it checked before:
  - `test_pipeline.py` (2 tests)
  - `test_observability.py` (2)
  - `test_evaluation_fairness.py` (2)
  - `test_evaluation_integrity.py` (1)
  - `test_mp13_hardening.py` (1)
  - `test_http.py` (1)

  No test was deleted or skipped.
- **Results** (Windows, Python 3.12, from the worktree root, network blocked by proxy):

  ```
  pytest -p no:cacheprovider -q           868 passed, 7 skipped
  ruff check .                            All checks passed
  ruff format --check .                   clean
  ```

  The 7 skipped tests are the ones skipped before Phase A: Docker, root-volume tests that need Linux and sudo, and a test that binds `0.0.0.0`. The Docker build and smoke test were not run locally because no Docker daemon was available; CI runs them. No type checker is configured.

## 6. Known limitations and remaining risks

- **Open review items:** M6, L4, L6, L7 and L9 (above).

- **Revision runs "on behalf of" the author.** The same `revision_worker` role is given the author's identity, task and the feedback. The original specialist prompt is not re-invoked, and the trace says so (`revised_by`).
- **Gap answers are produced by `gap_answerer`** from the addressed task's (or the lead's) context, not by the peer agent itself. `gap_routing[].answered_by` says so.
- **Layer-by-layer gap routing** adds latency (one routing round per layer, not one per job). The number of calls is unchanged.
- **Dedup is exact-text only** (whitespace and a final full stop aside). It rarely fires on real paraphrases, by design: an uncertain match keeps claims apart. Only pending, unverified generalist claims and same-batch claims are merge targets; specialist-to-specialist merges across tasks are not attempted.
- **The finalization reserve covers JSON re-asks, not every transport retry.** If the writer or leak checker run out anyway, the result fails closed (`unavailable`).
- **Deadline:** in-flight calls are cancelled when the work deadline fires. Their attempts are counted but have no usage record (the same as the existing hard timeout).
- **Re-verifying dependants is blind** and uses the dependant's unchanged text. It catches a dependant that is wrong on its own terms. A dependant that is only wrong *because* its upstream changed relies on the verifier noticing that.
- **No real-model evidence.** None of this has been run against a real model. Small-model JSON reliability, latency and the budget split on real prompts are still unmeasured (Phase B).

## 7. Deferred (not in this phase)

- **MP19 findings F-1b, F-1c, F-3b, F-4, F-5, F-6b and F-6c** are unchanged and deferred. They live on PR #9's branch or in its code, which this branch does not modify.
- **Evaluation concern (recorded, not fixed):** search access can differ between team and baseline. The MCP server may enable search for `solve`, but `baseline` never searches. The evaluation harness refuses `SEED_SEARCH` ≠ `none`.

## 8. Recommended next milestone

**Phase B: real-model validation.** Run 2–3 benchmark items through `solve` on the hosted target model, then read the full traces. Report per-agent JSON failure rates, how often runs stop and at which stage, and latency against `work_deadline`. Tune prompts only after that.
