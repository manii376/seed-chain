# Seed Chain evaluation protocol (three arms, double-order blind judging)

Protocol version `three-arm-double-order-v3` (v3: Phase A team outcomes, see section 9), implemented in `seed_chain/evaluation/harness.py`,
`seed_chain/evaluation/equal_budget.py` (arm C), `seed_chain/evaluation/prereg.py`
(preregistration gate) and `seed_chain/identity.py` (provider and model identity).

**Status: implemented and mock-tested only.** No live experiment has been run. Nothing in this
document is a result. The aim is a comparison that could show either that Seed Chain helps or
that it does not.

Labels: **[impl]** means implemented and covered by mocked tests. **[hyp]** means a design
assumption that only a live run can confirm.

## 1. Three arms

| Arm | Name (result key) | What it does | What it shares |
|---|---|---|---|
| A | standard baseline (`baseline`) | One direct answer: the `generalist_answer` prompt, temperature 0.3 | The application model and its configuration (model, pinned provider, quantization, reasoning, seed, output budget); search off; the same user prompt; the shared answer format |
| B | Seed Chain team (`team`) | The full Seed Chain pipeline: planner, specialists, claims and evidence, blind verification, comparison, communication, consistency, revision, closed-book writer and leak check. Per-role temperatures are recorded in `metadata.prompt_versions`. | Same as A |
| C | token-budget-matched baseline (`equal_budget`, the key kept so stored results stay readable) | The same single model writes N independent candidates (the `generalist_answer` prompt, temperature 0.3, its own seed each), then picks one with `self_consistency_selector` (temperature 0.0) | Same as A. It receives only the original request, its own candidates, arm B's token total for the item (its target), and arm A's token total (a size estimate) |

**[impl]**

- Arm C never receives arm B's answer, claims, evidence, verification results, drafts or trace.
  A test checks every request arm C makes.
- The evaluation refuses to run unless `SEED_SEARCH=none`, because only the team could search.

## 2. Token-budget matching (arm C)

- **What is matched [impl]:** reported application-model tokens: prompt plus completion, as
  reported by the provider. This covers every call of arm C, including the selection call and
  failed calls, compared against arm B's total for the same item. Judge tokens are never part
  of either budget.
- **What is not matched:** token matching does **not** establish equal underlying compute.
  Provider-side processing, caching and reasoning execution may differ between arms. Cost and
  latency are measured and reported separately, never matched.
- **How the controller decides [impl]:** before each extra candidate it estimates:
  - that candidate's cost, from the mean of earlier candidates (for the first one, arm A's
    total);
  - the selection call that would follow: the request's prompt tokens, plus every candidate's
    completion tokens, plus a 600-token template estimate, **times the maximum selector
    attempts** (`--selector-attempts`, default 1, so a JSON re-ask can never overshoot an
    unreserved budget).

  It stops when the candidate plus that reservation would exceed the target by more than the
  tolerance.
- **Request-attempt reservation [impl]:** a further candidate is generated only if the job's
  remaining request attempts cover the candidate (`max_retries + 1` attempts) plus the
  selection (`selector attempts × (max_retries + 1)`).
- **Other stops:**
  - 60 candidates;
  - the request-attempt budget;
  - 3 failed candidates;
  - a selector prompt that would exceed 30,000 tokens (Qwen3-14B has a 40,960-token context
    and keeps 8,192 for output);
  - any call whose usage is unknown (`usage_unknown`): no further candidate is generated.
- **Unknown usage [impl]:** a request that failed without reporting usage (for example a 503,
  or a transport error, also inside a call that later succeeded on retry) has **unknown**
  usage. It is never counted as zero tokens or zero cost, and the item is unmatched. Whether
  such requests are billed has not been established; that needs live-provider validation, and
  the policy stays conservative until then.
- **Unknown-usage report [impl]:** `unknown_usage` gives, per arm, the items with unknown
  usage, the calls involved, their request attempts and retries, and for arm C the items
  stopped because usage became unknown, the items unmatched for that reason, the items not run
  because arm B's usage was unknown, and the other unmatched reasons, each counted apart.
- **Recorded after every call:** the token usage, read back from the call log.
- **Reported per item:** `budget.label`, `target_tokens`, `actual_tokens`, `deviation_tokens`,
  `deviation_pct` (rounded, display only), `budget_matched`, `stop_reason`,
  `unmatched_reason`, `logical_calls` and `provider_request_attempts`.
- **Tolerance [impl]:** matched iff usage is known for every call and
  |actual − target| ≤ 5% × target, compared exactly on integers and the decimal tolerance (as a
  fraction). Exactly 5% is matched; 5.004% is unmatched, even though it displays as `5.0`.
- **Unmatched [impl]:**
  - an item outside the tolerance (over or under);
  - any call with unknown usage;
  - arm B's usage unknown (then arm C is not run at all);
  - arm C failing.

  Each of these is `budget_matched: false`. Comparisons involving arm C carry
  `budget_matched`, and summaries report a separate `budget_matched_only` breakdown. An
  unmatched item is never presented as a token-budget-matched comparison.
- **Seeds [impl]:** candidate i uses the base seed + 1000 + i; arm A and the selection use the
  base seed. All are deterministic and none comes from a runtime hash.
- **Limitations [hyp]:**
  - Granularity is one candidate. When the target is small compared with one candidate (for
    example, a team that stopped early), 5% may be unreachable and the item is unmatched.
  - Large budgets can hit the selector context limit first, which leaves the item under budget
    and unmatched. Hierarchical selection would avoid this; it is not implemented.
  - With one selector attempt, an invalid selector reply fails arm C for that item (recorded,
    visible in the accounting). More attempts reserve more budget and leave items further
    under target.
  - A seed improves repeatability only on providers that honour it.

## 3. Shared answer format

- **One file [impl]:** `prompts/shared/answer_format.md`. Its sha256-based version
  (`answer-format-v2-…`) is recorded in `metadata.prompt_versions.answer_format` and
  `metadata.versions`.
- **Injected into every answering prompt [impl]:**
  - `generalist_answer` (arms A and C) gets it as plain text;
  - `closed_book_writer` (arm B) gets it as JSON fields;
  - `seed_chain/answer_format.py` reads the same file.
- **Structure is preserved in every arm [impl]:** headings, paragraphs, bulleted and numbered
  lists, Markdown tables, inline formatting, assumptions and caveats are kept. Sources appear
  in the MCP `final_text`; the closed-book evaluation has none to show.
  - Free-text answers (A, C) keep every line, in order.
  - The team writer returns one JSON entry per sentence, heading, list item or whole table.
    `join_blocks` (`join-blocks-v2`) joins them deterministically: consecutive list items and
    table rows stay on their own lines (nested items keep their indentation), headings and
    bold-only label lines such as `**Steps**` are separated by a blank line, and consecutive
    prose sentences share a paragraph. Earlier versions joined every sentence into one
    paragraph, and v1 merged a bold-only label into the next sentence.
  - Only a list marker followed by a space (`- `, `* `, `+ `) is removed from caveat lines
    and from unsupported-claim judge input (`layout-v3`); bold `**` and other inline formatting
    are never stripped.
  - `join-blocks-v3`: fenced code (``` or ~~~, with its language label) is kept verbatim,
    including indentation and internal newlines, also when a block arrives split across
    writer entries; an unclosed fence is left as written. Claim tags of code entries are placed
    on their own line after the closing fence, never inside code. Horizontal rules (`---`,
    `***`, `___`) stand alone between blank lines; lettered items (`a)`, `b.`) are list items.
    The writer is told to keep a whole code block in one entry, but the joiner does not rely
    on it. Code lines inside a free-text answer are never read as layout headings.
- **Claim-judge input [impl] (`claim-judge-input-v1`):** the unsupported-claim judge receives
  prose sentences only. Fenced code blocks are left out (`claim_judge_input` records the
  sentence count and `code_blocks_excluded`), so code is neither judged as a factual sentence
  nor treated as verified. Inline code inside a sentence stays. Three texts are kept apart per
  arm: the original `answer`, the judge-visible `judge_text`, and this claim-judge input.
- **Judge-visible text [impl]:** every arm is rendered as `Answer:` followed by
  `Assumptions and caveats:` with one item per line, or `- None stated.`.
  - Team claim tags (`[C1]`, `[S2]`) and internal identifiers are removed.
  - Nothing is reworded, dropped or added to make answers look alike.
  - `answer` (the original output) and `judge_text` are stored separately for every arm.
- **Still possible [hyp]:** the team's claim-by-claim sentence style may remain recognisable.
  Formatting removes structural cues, not style.

## 4. Double-order blind judging

- **Pairs [impl]:** A–B, A–C and B–C, plus baseline against each ablation arm.
- **Labels [impl]:** the judge sees **`Answer 1` and `Answer 2`** (never A/B/C, which name
  arms), the request, the reference notes and the two judge texts. It never sees arm names,
  models or traces. The label-to-arm mapping is stored, never sent.
- **Two orders [impl]:**
  - the first order is drawn from the seeded RNG (`--seed`) and recorded as `first_positions`;
  - the second judgment is the exact reverse;
  - both raw verdicts (`response`) and their mapping back to arms are kept.
- **One outcome per pair [impl]:**
  - `stable_x` or `stable_y`: the same arm wins in both orders;
  - `stable_tie`: both orders tie;
  - `position_sensitive`: the winner changes with order, including one win and one tie;
  - `unjudged`: either judgment failed or was invalid;
  - `not_run`: an arm failed, the team fell back, the arm is identity-unverified, or the item
    was never reached.

  The two judgments are never counted as two observations, and a failure is never a tie or a
  loss.
- **Position disagreement [impl]:** `position_disagreement` gives the numerator
  (position-sensitive pairs), the denominator (eligible judged pairs = stable +
  position-sensitive), the stable count, and the excluded `unjudged` and `not_run` pairs with
  reasons. No percentage is reported without its numerator and denominator.
- **Judge [impl]:** the same judge for every pair: `google/gemini-3.8-flash`, its own key,
  pinned provider, reasoning `low`, 8,192 tokens. Its identity is tracked separately from the
  application model.

## 5. Reporting: every item, every arm

**[impl]** Nothing is dropped from the accounting.

- **`accounting`:** for every preregistered item and every arm one outcome:
  `completed` (clean), `completed_degraded`, `fallback`, `failed`, `interrupted`, `not_run` or
  `unverified`. Per arm: items attempted, the count of each outcome, and completion, clean,
  degraded, fallback, failure, interrupted, not-run and unverified rates, each as
  `{value, numerator, denominator}` with the preregistered item count as the denominator.
- **`pairwise_all_items` (headline):** each pair over **all** preregistered items: wins for
  each arm, stable ties, position-sensitive, unjudged, not run, items judged, items not judged
  and why. Every pair has the same denominator. The CLI prints this view first, and its `vsA`
  column is the all-items comparison against the baseline with its denominator.
- **`pairwise_common_items`:** the same statistics over only the items where every core arm
  (A, B and C) produced a valid, judgeable answer.
- **`pairwise_completed_only`:** a **conditional** quality comparison: per pair, only the items
  where both arms of that pair produced judgeable answers, so denominators differ by pair.
  Never overall performance.
- Every pair entry carries `scope`, `denominator_items`, `preregistered_items` and `coverage`
  ("N of Z preregistered items"). The legacy `summary.<arm>.pairwise` (items the run finished)
  is kept for compatibility and labelled `scope: finished_items_legacy`.
- **Quality with coverage:** each arm's `quality_coverage` reads, for example, `Unsupported-claim
  rate: X over Y of Z preregistered items (W with a genuine completed answer)`. A completed-only
  score is never presented as overall performance, and there is no combined quality/completion
  score.
- **Clean and degraded completions:** `completion_grade` is `clean` (every stage completed, or
  skipped by design such as an ablation) or `degraded` (any stage failed, partial, incomplete or
  never executed although an answer was returned), with `degraded_stages`,
  `degraded_stage_count` and `degradation_reasons`. `outcome` stays `completed` for API
  compatibility. Quality is reported over all genuine completions and separately for clean and
  degraded ones (`by_completion_grade`).

## 6. Objective metrics (primary)

Pairwise preference is secondary. A model's opinion is not proof of correctness.

**[impl]**

- **Unsupported-claim rate:** the independent judge model checks each sentence against the
  request and reference. Markdown headings and table rule rows are not sentences.
- **Heuristics:** key-point, caveat and constraint coverage (item fields `key_points`,
  `caveats`, `constraints`), and `reference_match_heuristic` (item `expected_answers`, regular
  expressions). Each is `null` when the item lacks the field; nothing is invented.
- **Rates:** see section 5.
- **Usage:** latency, logical calls, provider request attempts, tokens, and reported and
  estimated cost.

**Not implemented:** scoring correctness by a human or by an exact-answer key for free-form tasks.
Benchmark items must supply `expected_answers` where an exact check is possible.

## 7. Cost, request attempts and failure accounting

**[impl]**

- **Request-attempt cap:** `SEED_MAX_CALLS_PER_JOB` (default and maximum 120) caps **outbound
  model HTTP request attempts** per job. Every transport retry, every JSON re-ask and every
  failed request is one attempt. The counter is checked and incremented immediately before each
  request, so no request is sent once the cap is reached; the call then fails with
  `BudgetExceeded` ("request-attempt budget of 120 exhausted"). Since Phase A the team then
  stops and writes from approved claims only (or has no answer); it never falls back to the
  baseline. Attempts for the writer and leak checker are held back from the start.
- **Two counters:** `logical_calls` (one per prompt sent, re-asks included; `model_calls` is the
  same number under its old name) and `provider_request_attempts`, in traces, call logs
  (`request_attempts` per call), rows, summaries and fallback records.
- **Kept apart:** each judgment has its own runner and cap; judge attempts and tokens are
  reported separately (`disclosure.request_attempts.judge`) and never count toward arm C's
  budget. Search (Tavily/SearXNG) requests are not model requests and are not counted here.
- **Not a spending limit:** the attempt cap bounds runaway loops. Provider-side credit limits
  are still required.
- **Every attempt counted once [impl]:** `disclosure.request_attempts` totals finished items,
  this run's unfinished work (the unfinished item's arms and comparisons, and the arm or
  judgment that was running) and work discarded by earlier checkpoints on resume, with each
  part shown (`*_finished_items`, `*_in_progress`, `*_discarded`) for generation and judging.
  Discarded work is recorded in `metadata.resume_carryover.discarded`, one entry per
  (source run id, item, arm, kind), inherited along a chain of resumes and de-duplicated by
  that key, so no attempt is counted twice or dropped. `run_uid` is a random id per run
  (timestamp file names can collide). Arms reused on resume are counted in the rows, not as
  discarded. Known tokens and reported cost of discarded work are included; unknown usage keeps
  `disclosure.generation_tokens.complete` and the reported cost total incomplete.
  Each discarded segment carries a `segment_id` (`segment-id-v1`), derived from its source
  run, item, arm, kind, state and attempt ids; segments are de-duplicated by it, so distinct
  segments that share run, item, arm and kind are never merged. Segments from older
  checkpoints, which have no attempt ids, get a stable content-derived `legacy-` id; two
  identical legacy records cannot be told apart, so one is kept and
  `ambiguous_legacy_duplicates` makes `exact` false. An attempt id that appears in two merged
  segments is counted once (`duplicate_attempt_ids`).
- **Durable attempt ledger [impl] (`attempt-ledger-v2`):** every outbound model HTTP attempt of
  an evaluation gets a unique `attempt_id` and is written to `<result>.attempts.jsonl` (created
  exclusively, never appended to if it already exists; its first line is a header naming the
  run; one writer) before it is sent: `reserved` (the cap slot is taken), then
  `dispatch_started`, fsynced before the transport is called, then `response_received` (any
  HTTP status: the provider received it; it also stores what the reply reported, read before
  parsing: returned model and provider, prompt/completion tokens, provider cost, finish reason;
  absent fields stay absent) or `transport_failed` (no response). A `settled`
  event links the attempt to the call record holding its usage. Each record holds the run id,
  item, arm, agent, logical call id, retry index, model and timestamps.
  - When a run stops, an attempt still at `dispatch_started` is `interrupted_unknown`
    (possibly sent; provider receipt unknown), and one only `reserved` is
    `reserved_not_dispatched` (never sent). A terminal state is never downgraded, and a
    truncated last line is skipped and reported.
  - Resume imports the earlier ledger keyed by attempt id, so an attempt is never duplicated
    and an interrupted in-flight attempt is never lost. A retry always gets a new attempt id;
    nothing is replayed under an old one.
  - **Accounting by unique attempt id (`attempt-id-union-v1`):** `disclosure.request_attempts
    .generation` / `.judge` are the size of the union of attempt ids from the ledger (reached
    `dispatch_started` or later) and from every call record (finished rows, unfinished work,
    discarded segments). Each id counts once, whichever records mention it; a reservation never
    dispatched is not sent. Attempts known only as counts (older records without ids) are added
    and make the totals non-authoritative. `request_attempts.ledger` shows confirmed
    responses, confirmed transport failures, uncertain in-flight attempts, reserved-not-
    dispatched, attempts with no call record, usage recovered from the ledger, and the
    inconsistencies (call record without ledger entry, duplicate call-record ids, attempts
    without ids). An attempt with no call record contributes the usage and cost its
    `response_received` event stored; if it stored none, token and cost totals are incomplete,
    never zero.
  - **A ledger write failure stops the run:** it raises `LedgerWriteError`, which no arm, stage
    or judge handler can catch as an ordinary failure. The ledger then refuses every further
    write, so no request is sent; the run ends `failed` with `metadata.infrastructure_error`
    (`kind: attempt_ledger`, stage `create`, `resume_import` or `run`), the CLI exits with code
    4, token and cost totals are incomplete, and earlier durable records are kept. A pre-dispatch
    write that fails means the request is never sent.
  - **Resume validation:** the earlier ledger is read and checked before the new one is
    created: a header (or, for older ledgers, its own records) naming another run is refused.
    A torn or unreadable line is skipped, reported in `problems`, and makes the totals
    non-authoritative.
  - **Limit:** this is exactly-once accounting of the application's own durable records. It
    cannot show whether the provider received, processed or billed an attempt that got no
    response; such attempts are reported as uncertain. OpenRouter documents no idempotency key
    for chat completions, so none is sent and no provider-side de-duplication is assumed. A
    missing earlier ledger makes the totals non-authoritative (`prior_missing`).
- Per arm and per judge operation, the results record calls, failed calls, tokens as reported,
  `reported_cost_usd` (null unless every call reported a charge), `reported_cost_known_usd`
  (a lower bound), estimated cost (separate), latency and calls without usage.
- `disclosure.reported_cost` keeps `arms` (generation) and `judge` apart. `combined_usd` is an
  extra figure, null unless both are complete.
- Failed calls, missing usage and missing cost are never zero.

## 8. Provider and model identity

**[impl]** Every application-model call (A, B, C, ablations) records `identity`
(`identity-policy-v2`) with explicit fields: `requested_model`, `returned_model`,
`model_verification_status`, `requested_provider`, `returned_provider`,
`provider_verification_status`, `requested_quantization`, `returned_quantization`,
`quantization_verification_status`, `fallback_reported`, `snapshot_drift` and the reasons.

- **Call-level statuses:** `verified` (independently supported by returned metadata),
  `unknown` (a reply arrived but the evidence is unavailable), `mismatch` (returned evidence
  conflicts with the request, including snapshot drift) and `not_applicable` (no response was
  received, or nothing was requested to check against: no pinned provider, no requested
  quantization, or not an OpenRouter endpoint). An absent provider field is `unknown`, never
  `verified`. A correctly built request body is not proof of routing.
- **Arm-level status** additionally uses `unverified`: replies arrived and none conflicted, but
  something was not pinned, so nothing could be verified.
- **Quantization:** requested only. OpenRouter replies report `provider` but no quantization,
  so `returned_quantization` is always `null` (never copied from the request) and the status
  of every answered call is `unknown`. A reply served by DeepInfra does not show that fp8 was
  used. Quantization is never required for `verified`, and `identity.quantization.verified` is
  always false; no result claims it was verified.
- **Snapshots:** dated suffixes must be real calendar dates (`-MM-DD`, `-YYYYMMDD`,
  `-YYYY-MM-DD`, years 2000–2099). The first verified returned id of each requested model is
  the experiment's snapshot; any later different id in any arm is `mismatch` with
  `snapshot_drift`. For local Ollama only, `name` and `name:latest` are the same model
  (Ollama's documented default tag); hosted matching stays strict.
- **Arm runs with nothing to verify:** if no call of an arm run returned a reply (every request
  failed, or the arm was not run) and none reported a mismatch, its identity is
  `not_applicable` and its outcome is `failed`, not `unverified`. A transient 503 therefore does
  not stop a primary run; the item is still reported as failed.
- **Aggregated** per arm run (`row.identity`) and per experiment (`identity`):
  `provider_pinning_verified`, counts by status, the runs not verified, drift and the
  established snapshots. The judge is tracked separately (`identity.judge`).
- **Development mode** (default): identity is recorded, never enforced, and
  `provider_pinning_verified` is always false.
- **Primary mode:** every application model must be an OpenRouter model with a pinned provider,
  a quantization and fallbacks off, or the run is refused. The first reply that is not
  verified for both provider and model (or drifts) stops that job; the arm is `unverified`,
  never judged and outside every verified metric; and the run stops. A failed reply that
  reports a mismatch also stops it. `provider_pinning_verified` is true only when every arm run
  was verified.

## 9. Fallback and failure

- **Outcome [impl]:** the team result carries `outcome`:
  - `completed` (with `completion_grade`);
  - `fallback`, with its kind (`budget`, `identity_unverified` or `provider_error`), the stage
    where it happened, `calls_used`, `provider_request_attempts` and the reason;
  - `failed`;
  - `incomplete`.

  Since Phase A the pipeline produces no `fallback`: a stop yields `outcome.team: "partial"`
  (an answer from approved claims only, recorded as a degraded completion and judged) or
  `"unavailable"` (no answer: `incomplete`, counted as failed). The `stopped` record gives the
  kind, stage and reason. `fallback` remains only for results written before Phase A.
- **In evaluations [impl]:** a fallback or failed team answer is never judged, never scored for
  unsupported claims and never counted as a win, loss or tie. Its pairs are `not_run`, and it
  stays in the all-item accounting.
- **Workload limits [impl]:** a first verification pass costs `8 + 2 x max_tasks + 3 x max_claims`
  logical calls. That is 5 fixed calls (planner, draft, extractor, writer, leak checker), up to
  3 consistency checks, 2 specialist runs per task, and question writer, blind verifier and
  comparer per claim. Startup refuses limits where this exceeds `SEED_MAX_CALLS_PER_JOB`.
  - The defaults are 6 tasks and 24 claims, which gives 92 calls.
  - Revisions (4 calls per revised claim per round), gap answers, JSON re-asks and transport
    retries are not covered; each retry or re-ask now also uses a request attempt. A job that
    needs them beyond the budget stops early (partial or unavailable), and that is reported.
  A revision whose fresh verification the remaining budget cannot pay for is not started; the
  claim is rejected and the revision stage is `partial`.

## 10. Preregistration manifest

**[impl]** The mechanism exists. No benchmark, reference answers or rubric have been created.

- **Schema** (`preregistration-v1`, documented in `seed_chain/evaluation/prereg.py`):
  `benchmark_version`, `preregistered_at_utc` (UTC), `materials_commit`, `files` (`benchmark`,
  `scoring_rubric`, `evaluation_protocol`, optional `reference_answers`, each with a path and the
  sha256 of its committed Git blob), `arm_definitions`, `primary_metrics`,
  `pairwise_judging_protocol`, `exclusion_and_failure_rules`, `model_provider_config`,
  `token_budget_tolerance`, `statistical_analysis` and `run_settings`.
- **Commit relationship (no self-reference):** `materials_commit` contains the materials exactly
  as hashed. The manifest commit (the last commit that changed the manifest, derived from Git
  and never written in the manifest) must have `materials_commit` as a strict ancestor, and the
  run commit (HEAD) must descend from the manifest commit. The result records all three and the
  manifest's sha256.
- **Primary gate:** `seed-chain-eval --mode primary --manifest <file> --benchmark-version <v>`
  refuses to run unless the manifest exists, is committed and clean; the schema is complete;
  every material exists, is committed at exactly its path as a regular file (not a symbolic
  link), is clean, and its blob hash matches both at `materials_commit` and at HEAD; the commit
  chain holds; `--prompts` is the preregistered benchmark; the version and tolerance
  match; and `run_settings` equals the run's result-affecting settings exactly (print them with
  `--print-run-settings`). Primary mode also refuses mock arms, `--limit`, `--ids` and
  `--no-equal-budget`.
- **Canonical protocol (gate `prereg-gate-v2`):** `files.evaluation_protocol.path` must be
  exactly `docs/EVALUATION_PROTOCOL.md`. Any other path, a case or path variant
  (`./docs/...`, `docs/../docs/...`, backslashes, a leading `/`) or a symbolic link is refused,
  so the gate always checks the real protocol, and an edit after preregistration refuses the
  run. The result records the protocol path, its preregistered and current sha256, and its
  status.
- **Git object and config integrity (gate `prereg-gate-v4`):** every gate git command runs as
  `git --no-replace-objects --no-optional-locks -c core.fsmonitor=false
  -c core.untrackedCache=false ...` without inherited `GIT_*` variables. Command-line options
  override repository and global config, so replace refs cannot substitute the objects being
  hashed, a configured fsmonitor program is never run and cannot hide a change, the untracked
  cache cannot hide a new file, and `git status` never rewrites the index. Any ref under
  `refs/replace/` (loose or packed) or a `.git/info/grafts` file is refused outright, before any
  hash or ancestry check, whatever it points at; nothing is removed.
- **Result-affecting files:** no modified, staged, deleted or
  untracked file may exist under `seed_chain/`, `prompts/`, `pyproject.toml` or
  `requirements.lock`; each is checked individually (`git status --porcelain -z
  --untracked-files=all`). Also refused, because `git status` cannot see their changes:
  tracked files marked `assume-unchanged` or `skip-worktree` (`git ls-files -v`; refused even
  unmodified, never cleared) and Git-ignored files under those paths, whichever rule ignores
  them (a nested `.gitignore`, `.git/info/exclude` or the global `core.excludesFile`). Only
  generated caches are allowed: files inside `__pycache__`, `.pytest_cache`, `.ruff_cache` or
  `.mypy_cache`, and `*.pyc`/`*.pyo`. Git runs without inherited `GIT_*` variables, so
  `GIT_INDEX_FILE` or `GIT_WORK_TREE` cannot point the check elsewhere. Paths outside this scope, such as a user's
  `.claude/settings.json` or `.codex/`, are not inspected. The check only reads: nothing is
  staged, cleaned or deleted.
- **Development mode** is the default. It is labelled `run_mode: development`,
  `preregistered: false`, with a note that it must not be reported as a preregistered or
  provider-pinned experiment. Development uses `benchmarks/prompts.jsonl`, which is public
  example data and not the evaluation set.
- **Procedure:** write and commit the benchmark, references and rubric; write the manifest
  naming that commit; commit the manifest; never tune prompts, limits or the protocol on those
  items. References are notes for the judge, not ground truth, unless independently verified.

The harness validates the item schema (unique ids, a non-empty prompt, string lists, valid
regular expressions).

## 11. Reproducibility and resume

**[impl]**

- Resume refuses to continue if any of these differ: `seed`, `prompts_file`, `mock`, `arms` (per
  arm: model, base URL, routing, quantizations, fallbacks, reasoning, seed, temperature, output
  budget, JSON mode, timeout, ablations), `judge`, `search`, `git_commit`, `protocol`,
  `equal_budget` (controller and matching versions, tolerance, limits, selector attempts and
  reservation), `prompt_versions`, `benchmark` (sha256), `workload` (tasks, claims,
  request-attempt cap, retry policy, revisions, rounds), `run_mode`, `versions` (pairwise and
  common-items aggregation, completion grade, judge labels, disagreement calculation, answer
  format and join, token matching, selector reservation, identity policy, request-attempt
  accounting), `identity_policy` and `preregistration` (manifest hash and commits).
- A checkpoint written before these versions existed is refused, never reinterpreted.
- Resume replays the judge-order RNG and refuses on any mismatch, re-establishes the model
  snapshot from reused calls, and records in `resume_carryover` the work it discards, exactly
  once along a chain of resumes (section 7). A reused arm that is not identity-verified stops a primary
  run again.
- Results are written to a new file every time (exclusive create); earlier files are never
  modified.

## 12. Settings for the future primary experiment

These have not been run.

| Setting | Value |
|---|---|
| Mode | `--mode primary` with a committed manifest |
| Arms | A, B, C (do not use `--no-equal-budget`) |
| Application model | `qwen/qwen3-14b`, `provider.order: ["deepinfra/fp8"]`, `quantizations: ["fp8"]`, `allow_fallbacks: false`, `require_parameters: true`, reasoning off, seed 1234, `max_tokens` 8192 |
| Temperatures | per prompt, as recorded (baseline and candidates 0.3; selector, verifiers and checkers 0.0; specialists 0.2; planner, writer and revision 0.1) |
| Search | none |
| Workload | 6 tasks, 24 claims, 120 request attempts per job, 2 revisions, 1 communication round, 2 retries |
| Token-budget-matched baseline | `token-budget-matched-v2`, exact 5% tolerance, 1 selector attempt (reserved), at most 60 candidates, selector prompt at most 30,000 tokens |
| Judge | `google/gemini-3.8-flash`, `google-ai-studio`, reasoning low, 8192 tokens, its own key B, labels `Answer 1`/`Answer 2` |
| Judging | `three-arm-double-order-v3`, both orders for every pair |
| Benchmark | preregistered as in section 10 |

**Blocked until:** OpenRouter keys A and B exist with credit limits and auto-recharge off, live
smoke tests pass (including whether replies report the serving provider, and whether failed
requests are billed), and the benchmark is created and preregistered.
