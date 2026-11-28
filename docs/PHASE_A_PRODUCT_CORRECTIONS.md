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
| Finalization itself cannot run (budget, window expired, leak checker down) | Fallback | MP21: every writer sentence is withheld, and the approved claims are written **verbatim** (`_verbatim`): one sentence per accepted claim (answer section) or assumption claim (assumptions section), exactly the claim's text, citing only itself. No model call is made. An identity halt stays `unavailable`. |
| Server job close to its timeout | Hard cancel at 900 s, job failed | Work stops at `work_deadline(job_timeout_s, model.timeout_s)` (default 675 s). Model finalization runs in its own window until `finalize_deadline(job_timeout_s)` (default 895 s), then falls back to verbatim. The hard timeout (900 s) is still the backstop. |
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
| **M6** The work deadline leaves at most 2 × `timeout_s` for finalization | **Fixed in MP21** (section 9) |
| **L1** Any `TimeoutError` was treated as the deadline (and crashed with no deadline set) | Fixed (`asyncio.timeout`, so only our own expiry counts); `test_review_l1_*` |
| **L2** Dependants were re-verified only one level deep | Fixed (transitive); `test_review_l2_*` |
| **L3** `answered_by` was set on unanswered search routes | Fixed; `test_review_l3_*` |
| **L4** A same-layer peer may answer from claims its own concurrent re-run replaces | **Fixed in MP21** (section 9) |
| **L5** Source links of superseded claims stayed in the trace | Fixed (removed after the re-run succeeds) |
| **L6** `communication_rounds` above 1 is ignored | Kept, documented (section 9) |
| **L7** Merged records carry the generalist record's task and author | Kept, verified complete; revision feedback now lists `also_asserted_by` (section 9) |
| **L8** `outcome` and `stopped` could be stubbed out of a large trace | Fixed (added to `trace_view.CORE`) |
| **L9** Orphaned planner call when the draft fails; `late_attempt` with providers that lack the hooks | Orphaned call **fixed in MP21**; `late_attempt` documented and deferred (section 9) |
| Test quality: the A5 test could pass vacuously | Fixed (it now asserts which budgets decide claims). A per-budget sweep was added. |

## 5. Tests

- **New file `tests/test_phase_a.py`:** 121 tests (A1–A8, B1–B5, C1–C6, D1–D5, integration, M6-A–H, L4-A–F, and one per fixed review finding of both reviews).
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
  pytest -p no:cacheprovider -q           891 passed, 7 skipped   (after MP21)
  ruff check .                            All checks passed
  ruff format --check .                   clean
  ```

  The 7 skipped tests are the ones skipped before Phase A: Docker (run separately, below), root-volume tests that need Linux and sudo, and a test that binds `0.0.0.0`. No type checker is configured.

  MP21 also ran, with a local Docker daemon:
  - `SEED_TEST_DOCKER=1 pytest tests/test_container.py`: 6 passed, including the image build.
  - The CI container smoke test (`docker run -e SEED_PROVIDER=mock ...` then `scripts/mcp_smoke.py --solve`): tools `baseline`, `solve` and `trace` listed; both jobs completed over HTTP.

## 6. Known limitations and remaining risks

- **Open items after MP21:** see section 9.

- **Revision runs "on behalf of" the author.** The same `revision_worker` role is given the author's identity, task and the feedback. The original specialist prompt is not re-invoked, and the trace says so (`revised_by`).
- **Gap answers are produced by `gap_answerer`** from the addressed task's (or the lead's) context, not by the peer agent itself. `gap_routing[].answered_by` says so.
- **Layer-by-layer gap routing** adds latency (one routing round per layer, not one per job). The number of calls is unchanged.
- **Dedup is exact-text only** (whitespace and a final full stop aside). It rarely fires on real paraphrases, by design: an uncertain match keeps claims apart. Only pending, unverified generalist claims and same-batch claims are merge targets; specialist-to-specialist merges across tasks are not attempted.
- **The finalization reserve covers JSON re-asks, not every transport retry.** If the writer or leak checker run out anyway, the approved claims are written verbatim (MP21).
- **Deadline:** in-flight calls are cancelled when the work deadline fires. Their attempts are counted but have no call record; the result reports them as `usage.unrecorded_attempts` and marks cost as incomplete.
- **Re-verifying dependants is blind** and uses the dependant's unchanged text. It catches a dependant that is wrong on its own terms. A dependant that is only wrong *because* its upstream changed relies on the verifier noticing that.
- **No real-model evidence.** None of this has been run against a real model. Small-model JSON reliability, latency and the budget split on real prompts are still unmeasured (Phase B).

## 7. Deferred (not in this phase)

- **MP19 findings F-1b, F-1c, F-3b, F-4, F-5, F-6b and F-6c** are unchanged and deferred. They live on PR #9's branch or in its code, which this branch does not modify.
- **Evaluation concern (recorded, not fixed):** search access can differ between team and baseline. The MCP server may enable search for `solve`, but `baseline` never searches. The evaluation harness refuses `SEED_SEARCH` ≠ `none`.

## 8. Recommended next milestone

**Phase B: real-model validation.** Run 2–3 benchmark items through `solve` on the hosted target model, then read the full traces. Report per-agent JSON failure rates, how often runs stop and at which stage, and latency against `work_deadline`. Tune prompts only after that.

## 9. MP21: final audit, remediation and merge gate

MP21 re-checked MP20 against the code (not against the report), fixed the open findings that
affect correctness, ran a second independent read-only review, and fixed its medium findings.

### M6: approved work and the finalization deadline

- **Root cause:**
  - The server gave the pipeline only a work deadline (675 s of 900 s).
  - The writer and leak checker then ran without a time limit of their own. One writer call with JSON and transport retries can take far longer than the remaining 225 s.
  - If finalization overran, the hard `wait_for(900 s)` cancelled the job, and every approved claim was lost. A finalization budget stop ended as `unavailable` for the same reason.
- **Fix:** a three-level deadline model.
  - The work deadline is `work_deadline` (675 s). After it, no new work starts and in-flight work is cancelled.
  - The model finalization window ends at `finalize_deadline` (895 s). Inside it, the writer, number check and leak checker run with their JSON and transport retries, using the attempt reserve.
  - The hard job timeout (900 s) is unchanged and remains the last backstop.
- **Verbatim finalizer:** if the window expires, the request budget runs out, the leak checker fails, or no written sentence survives the checks (review 2, M4), `_verbatim` writes the approved claims directly.
  - Each accepted claim becomes one answer sentence; each assumption claim becomes one assumptions sentence. Every sentence is exactly that claim's text and cites only itself.
  - No model call is needed, and support is exact by construction (asserted in code).
  - Everything the writer composed is withheld and listed in `removed_sentences`.
  - Within a controlled deadline, approved work is therefore never lost.
- **Hard kills:** an external kill or the hard timeout still cannot return an answer. The job is `failed` or `interrupted` with a partial trace. That trace now says plainly that it holds no answer (`outcome.team: "unavailable"`, `final_answer: null`, and a `final_text` notice that `baseline_answer` and `writer_output` are not answers).
- **Ordering guard:** `Pipeline` refuses a finalization deadline earlier than the work deadline. The server computes `finalize_by = max(work, finalize_deadline)`.
- **Tests:**
  - `test_m6_a_b_*`: a work deadline, then model finalization inside its window.
  - `test_m6_c_*`: a hung writer is cut at its window; JSON retries across 10 budgets never exceed the cap.
  - `test_m6_d_*`: transport retries are counted, and the reserve is exhausted safely.
  - `test_m6_e_*`: a leak-checker failure withholds all written sentences.
  - `test_m6_f_*`: nothing approved gives `unavailable`.
  - `test_m6_g_*`: a shutdown during finalization leaves an `interrupted` job whose trace keeps the decisions.
  - `test_m6_server_*`: the server's deadline values.
  - `test_m4_*`: writer or leak checker output that keeps nothing.
  - `assert_invariant` and `verbatim_ok` (M6-H) are checked in every one of these.

### L4: same-layer gap routing

- **Root cause:** all asks of a layer were routed at once and all askers re-run at once. An ask to a same-layer peer that was itself re-running was answered from that peer's first-run claims, which its re-run then replaced.
- **Fix:** waves inside `_communicate`.
  - An asker is served only after every same-layer asker it addresses has been re-run.
  - Askers that wait on each other (a cycle) get no answer from one another; the question stays an open GAP with a status saying why.
  - Contexts never include claims or decisions of tasks still in flux.
  - A peer's context contains only what that peer produced, not draft claims the extractor assigned to its task.
  - Calls are not added and stay bounded. Only waves that depend on each other run in sequence.
- **Trace:** `gap_routing[]` gains:
  - `snapshot` (the claim ids in the context, and the tasks excluded as unsettled);
  - `responder_run` (`initial` or `rerun`);
  - `applied` (whether the asker's re-run succeeded).
  A failed re-run puts its answered GAPs back into `open_gaps`. A stopped round keeps its unrouted GAPs open.
- **Tests:** `test_l4_a_b_c_*`, `test_l4_d_*`, `test_l4_e_*`, `test_l4_f_*`, `test_l4_cycle_*`, `test_review2_l2_l3_*`, `test_review2_l4_*`.

### L6, L7 and L9: decisions

- **L6 (`communication_rounds` > 1 is ignored): kept, documented.** Neither the abstract nor the hackathon requirements ask for configurable repeated rounds; they ask for gaps to be routed and recorded, bounded. Values above 1 behave as 1. Multi-round messaging was not added.
- **L7 (merged provenance): kept, verified, extended.** `merged_from` keeps origin, task, submitted id, the full submitted claim (with its evidence) and repairs. It survives the MCP store and trace paging (`test_l7_*`), and the revision feedback now lists `also_asserted_by`. The record's own `task_id` and `origin` stay the generalist draft's.
- **L9:**
  - **Orphaned planner call: fixed.** Plan and draft settle together before a failure is raised, so usage is complete and nothing runs after the job fails (`test_l9_*`).
  - **`late_attempt`: deferred.** It applies only to providers without the request hooks; the real adapter and the mock both have them. It can let the attempt count pass the cap by the number of concurrent calls, but it cannot write a claim or change the answer, because it only increments a counter after a reply. It is accounting, PR #9's area.

### Second independent review (read-only, after the MP21 changes)

The reviewer found no critical or high findings, and no path by which unverified content reaches the answer section.

| Finding | Resolution |
|---|---|
| M1 A failed re-run restored a whole-state snapshot, overwriting a concurrent peer's re-run | Fixed: only the asker's own entries are restored (`test_review2_m1_*`, confirmed not vacuous) |
| M2 Dependants of rejected or undecided claims were written as assumptions | Fixed: a claim depending on a rejected or missing claim is rejected; one depending on an undecided claim stays undecided and is not written; depending on an assumption still makes it an assumption (`test_review2_m2_*`; `test_dependency_on_rejected_claim_is_rejected` replaces the old expectation) |
| M3 An original explicit assumption contradicted by the check is written | Kept by design (docs/decisions.md: explicit assumptions are never sent to revision, and they are labelled). The guard for claims a revision relabelled "Assumption:" stays. |
| M4 Approved claims lost when writer or leak checker output keeps nothing | Fixed: verbatim finalizer (`test_m4_*`; the leak-checker "nothing supported" test now expects the verbatim claims) |
| M5 A failed or interrupted job's `partial_result` was easy to misread | Fixed: `outcome`, `final_answer: null` and a `final_text` notice (`test_review2_m5_*`) |
| L1 Revision stage misreported after a cancelled revision | Fixed (a running stage stays running; the stage is settled after each round) |
| L2 / L3 Lead context held in-flux decisions; peer context held draft claims | Fixed (`test_review2_l2_l3_*`) |
| L4 GAPs lost when communication stopped | Fixed (`test_review2_l4_*`) |
| L5 Cycle mode is conservative for askers only waiting on a cycle | Kept: it loses an answer, never gives a stale one |
| L6 Minor record details | Number-check record kept in the verbatim path (fixed). An identity halt after a deadline keeps `stopped.kind = "deadline"`, with the halt in `warnings` (kept). `completed_stages` can list communication from an earlier layer (kept). `usage.calls` counts logical calls cancelled while queued (kept). |
| L7 Deadline ordering not validated | Fixed (`test_review2_l7_*`); `job_timeout_s <= 0` is still not validated (pre-existing) |
| L8 Round-2 verification by the same model may echo the round-1 answer it fed the reviser | Open, design risk: inputs stay blind, but agreement is weaker evidence. Phase B should measure it. |
| L9 Source titles printed unchecked; envelope `status: completed` with `result.status: incomplete` | Documented. The envelope now also carries `outcome`, so a partial run is visible without opening `result`. |

### Contract compatibility (final)

- **MCP tools:** `solve`, `baseline` and `trace` are unchanged in name and input, and trace paging is unchanged. Additive changes: the envelope's `outcome`, and `outcome`/`final_text` in `partial_result`.
- **One behaviour change:** a team run with nothing verified is a `failed` job, not a `completed` job carrying the draft.
- **Event stream:** the `fallback` event is gone and `stopped` takes its place. Events are informational (no code parses them; `scripts/mcp_smoke.py` only counts them). An alias was not added, because a "fallback" event would describe something that no longer happens. This is a breaking change only for a client that matched the event name.
- **Result `fallback`:** always `null`, kept for old readers.
- **Evaluation:** `PROTOCOL_VERSION` bumped to `three-arm-double-order-v3`, because team outcomes changed. Checkpoints from v2 will not resume into v3, which is intended. Prompt hashes follow the files (`revision_worker` changed).

### Phase A acceptance after MP21

| ID | Status | Evidence |
|---|---|---|
| A | PASS | no fallback path; `assert_invariant` in every Phase A test |
| B | PASS | verbatim finalizer; budget sweeps |
| C | PASS | three-level deadlines, M6 tests; a hard kill still loses the answer (by nature) |
| D | PASS | layer ordering and same-layer waves |
| E | PASS | feedback with author and `also_asserted_by` |
| F | PASS | re-verification of revisions and of dependants |
| G | PASS | D tests |
| H | PASS | `test_d4` |
| I | PASS | one documented behaviour change (failed job when nothing is verified), and the event rename |
| J | PASS | blind-input tests |
| K | PASS | 121 Phase A tests |
| L | PASS | 891 passed, 7 skipped; ruff clean; Docker build and smoke run locally |
| M | PASS | second review: no critical or high findings; mediums fixed or kept by documented decision |
| N | PASS | PR #9 head `0bd7254`, unchanged |

### Remaining limitations

- **No real-model run.** Everything above is proven with the mock provider only.
- **L8:** same-model re-verification after feedback.
- **Hard kills:** an external kill or the hard timeout returns no answer, only a trace that says so.
- **Revision and gap answers are role-played:** revision runs on behalf of the author, and gap answers come from `gap_answerer`. The trace says both.
- **Dedup is exact-text only.**
- **`late_attempt`** (L9), deferred.
- **Search fairness** (must be resolved before Phase C): `solve` may search on a server with search enabled, while `baseline` never does. The harness refuses search, so evaluations are closed-book.
