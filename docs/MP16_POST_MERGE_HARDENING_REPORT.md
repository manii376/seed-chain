# MP16: post-merge hardening

Date: 2026-11-28. Branch `post-merge-hardening`, created from `main` at `e04db1f` (the PR #7
merge commit). PR open against `main`, **not merged**.

**No live call, experiment, key, account, purchase or deployment.** Deterministic mocks with
asyncio barriers and throwaway local Git repositories only. `.env`, `.claude/settings.json` and
`.codex/` were not touched. Nothing here proves how a provider received, processed or billed a
request.

## 1. Summary

The four open MP14 findings are fixed:
- **H-1:** a durable per-attempt ledger, so an attempt interrupted in flight is never lost.
- **H-2:** a unique identity for each discarded-work segment.
- **H-3:** Git index flags and ignored files are now detected by the preregistration gate.
- **H-4:** code fences, horizontal rules and lettered lists are preserved, and the
  unsupported-claim judge receives prose only.

The 120-attempt cap, judge separation, identity checks and every earlier protection are
unchanged.

## 2. H-1: durable request-attempt ledger

- **Where:** `seed_chain/attempt_ledger.py`, with its hooks in `seed_chain/provider.py`
  (`Runner._call`, `LLMRequest.before_send` / `after_attempt`) and `seed_chain/mock.py`. The
  harness opens one ledger per run, `<result>.attempts.jsonl`, next to the checkpoint.
- **Lifecycle:** each attempt is a sequence of events.
  - `reserved` is written, then the cap counter is incremented, then `dispatch_started` is
    written. All of this happens in the synchronous pre-send hook, with no `await` between the
    cap check, the counter and the record.
  - The `dispatch_started` write is flushed and fsynced before the transport is called, so the
    record exists before the request can leave.
  - The transport then reports `response_received` (any HTTP status, with that status) or
    `transport_failed` (an exception before any response).
  - The call's `settled` event links the attempt to the call record that holds its usage.
- **Fields recorded:** run id, item, arm, agent, logical call id, attempt id (UUID), retry
  index, model, timestamps, HTTP status or error type, and settled outcome.
- **Persistence:**
  - The file is append-only with one writer: the harness process, writing synchronously on a
    single-threaded event loop.
  - Only `dispatch_started` must be durable before the request leaves. Its fsync also makes the
    `reserved` line before it durable.
  - Outcome and settle lines are flushed but not fsynced. If one is lost in a crash, the
    attempt shows as uncertain, never as missing.
  - A truncated final line is skipped and reported.
  - Imports are fsynced once per batch.
  - Using fsync on every event doubled the test-suite time; this scheme does not.
- **States after a stop:**
  - `interrupted_unknown`: dispatch started, no outcome recorded.
  - `reserved_not_dispatched`: the cap slot was taken but the transport was never called.
  - A terminal state is never downgraded, whether by a stray event or an imported record.
- **Resume:** the earlier ledger is imported keyed by attempt id, so attempts are never
  duplicated, and repeated resumes of one checkpoint each count it once. A retry always gets a
  new attempt id; nothing is replayed under an old one.
- **Disclosure:**
  - `request_attempts.generation` and `.judge` now count every possibly-sent attempt. They are
    never lower than the call records plus the unsettled attempts.
  - `*_from_call_records` keeps the MP13 view.
  - `request_attempts.ledger` gives confirmed responses, confirmed transport failures,
    uncertain in-flight attempts, reserved-not-dispatched and unsettled counts, and whether the
    ledger agrees with the call records (`authoritative`).
  - An unsettled attempt has unknown usage, so the token and cost totals are marked
    incomplete, never zero.
  - A missing prior ledger makes the totals non-authoritative.
- **Hook-less providers:** these are test doubles only. Their attempt is recorded after the
  fact and flagged `recorded_after_the_fact`.

### Exactly-once, honestly

These are the application's own durable records: each attempt is counted exactly once, and an
interrupted dispatch is never lost. Whether the provider received, processed or billed an
attempt that got no response cannot be known locally. Such attempts are counted as possibly
sent, and are never reported as confirmed receipts or as free.

OpenRouter documents idempotency keys for private-endpoint creation and webhook deliveries, but
not for chat completions. So none is sent, and no provider-side de-duplication is assumed.

## 3. H-2: discarded-work segment identity

- **Segment id:** every segment carries a `segment_id`, derived from its source run, item, arm,
  kind, state and sorted attempt ids. The same segment read again always gets the same id, and
  two segments with different attempts never share one.
- **De-duplication:** carryover de-duplicates by `segment_id`, not by (run, item, arm, kind).
- **Totals:** `work_totals` counts attempts by unique attempt id, plus any attempts a segment
  reports beyond its ids. `duplicate_attempt_ids` exposes an attempt that appears in two
  merged segments, and it is counted once.
- **Legacy records** (MP13 entries without attempt ids):
  - They get a stable, content-derived `legacy-` id, never a new random one, so loading them
    repeatedly does not duplicate work.
  - Two identical legacy records cannot be told apart. One is kept,
    `ambiguous_legacy_duplicates` is incremented and `exact` is false.
  - Legacy records whose content differs are kept separately.
- **What a segment records:** its attempt ids, source run, item, arm, kind and state.
  Generation and judge segments stay separate, and reused work is never treated as discarded.

## 4. H-3: Git bypasses in the preregistration gate

`prereg-gate-v3` (`seed_chain/evaluation/prereg.py`) now refuses three more conditions:
- **Index flags:** any tracked file under the result-affecting paths that is marked
  `assume-unchanged` or `skip-worktree` (read with `git ls-files -v`), even if unmodified. The
  gate reports the path and never clears the flag.
- **Ignored files:** any Git-ignored file under those paths, whatever rule ignores it: a nested
  `.gitignore`, `.git/info/exclude` or the global `core.excludesFile` (read with
  `git ls-files --others --ignored --exclude-standard -z`).
- **Allowed exceptions:** generated caches only. That means files inside `__pycache__`,
  `.pytest_cache`, `.ruff_cache` or `.mypy_cache`, plus `*.pyc` and `*.pyo`, matched per path
  component. A broad ignore rule cannot hide a module outside a cache directory.

Also:
- Git subprocesses run without inherited `GIT_*` variables, so `GIT_INDEX_FILE` or
  `GIT_WORK_TREE` cannot point the check at another index or tree.
- `unsafe_conditions()` lists every problem individually.
- The gate stays read-only. Tests confirm that Git status, the index flags and file contents
  are unchanged after each check.
- `.claude/` and `.codex/` are outside the scope and are never inspected.
- The canonical-protocol and symlink protections from MP13 are unchanged.

## 5. H-4: Markdown blocks and the claim judge

- **Code fences** (`join-blocks-v3`): fenced code (``` or ~~~, with its language label) is kept
  verbatim, including indentation, tabs and internal newlines. This also holds when a block
  arrives split across writer entries: entries inside an open fence are joined line by line
  and never merged into prose. An unclosed fence is left as written.
- **Claim tags:** in `solve`'s `final_text`, the tags of code entries go on their own line
  after the closing fence, never inside the code.
- **Rules and lettered lists:** horizontal rules (`---`, `***`, `___`) stand alone between blank
  lines, so `---` can't turn the line above into a setext heading. Lettered items (`a)`, `b.`)
  are list items.
- **Baseline answers:** in free-text answers, lines inside a code block are never read as
  layout headings.
- **Writer instruction:** the shared format tells the writer to keep a whole code block, a
  horizontal rule and each lettered item as one entry. The joiner does not rely on that.
- **Claim judge** (`claim-judge-input-v1`): it receives prose sentences only, with fenced code
  blocks left out. So code is neither judged as a factual sentence nor treated as verified.
  Inline `code` inside a sentence stays.
- **Three texts per arm:** the original `answer`, the judge-visible `judge_text`, and
  `claim_judge_input` (sentence count and `code_blocks_excluded`) are kept apart.
- **Contract:** all three arms still share one contract; a test checks the team and baseline
  renderings are identical.

## 6. Tests

`tests/test_mp16_hardening.py` adds 56 tests; the H-1 cases below use asyncio barriers.

**H-1:**
- Interruptions before reservation, after reservation but before dispatch (a failed persistence
  write), while in flight (one request and four concurrent), after the response but before the
  call record, and during a retry.
- Transport failures, where each retry gets a new id.
- The cap and the ledger under 40 concurrent calls with a cap of 5.
- Terminal states never downgraded, and truncated ledger lines.
- A 3-resume harness chain checked against provider ground truth in three modes: interrupted
  before send, in flight with no response, and response received but call record missing.
- Interruption while writing the checkpoint, and while importing the ledger on resume.
- Repeated resume of one checkpoint, and a missing prior ledger.

**H-2:**
- The same segment twice, and distinct segments sharing run, item, arm and kind.
- Same-second runs and multiple kinds.
- Stable legacy ids, ambiguous legacy duplicates, and duplicate attempt ids across merged
  segments.
- Segment ids surviving serialization and resume.

**H-3:**
- A clean tree, `assume-unchanged` (modified and unmodified), `skip-worktree`, `info/exclude`,
  a committed nested `.gitignore`, and a global excludes file.
- Allowed caches and local files, and a broad ignore rule unable to hide a module.
- Existing refusals unchanged, `GIT_*` overrides ignored, and the full list of conditions.
- Read-only snapshots for every case.

**H-4:**
- Python, Bash and JSON fences; a split fence; an unclosed fence; multiple fences; indented
  code.
- Horizontal rules, lettered and nested lettered lists, and mixed code, lists and tables.
- Tags kept out of code, prose-only claim-judge input, baseline code not read as headings,
  the shared three-arm contract, and the harness recording the claim-judge input.

**Changed existing assertions:**
- Result key sets now include `attempt_ledger`.
- The hard-kill test compares disclosure without the new ledger section. Its simulated kill
  copies a snapshot without the ledger file, and the test now also asserts `prior_missing`.
- Three MP13 tests that fabricate checkpoints now assert on `*_from_call_records`. They delete
  finished rows or forge failed arms, and the ledger still remembers those rows' real
  attempts. Each also asserts the headline count is not lower.
- The MP13 test helper no longer copies a real arm's call log into a forged failed arm.

No assertion was removed.

**Results** (local, Windows, Python 3.12):
- **Before:** 714 passed, 7 skipped.
- **After:** **770 passed, 7 skipped**. The new file passed three repeated runs.
- **Skipped locally:**
  - the Docker container test (Docker isn't running locally; CI's `container` job runs it);
  - 5 Linux root-only tests;
  - 1 `0.0.0.0` bind test (CI only).
- **Ruff:** check and format both clean.
- **Coverage:** not measured; no coverage tool is installed.

## 7. CI

CI runs on the PR head. Its result is recorded on the PR; this report cannot contain the result
of the run that includes it.

## 8. Remaining limitations

- Provider-side receipt and billing of uncertain attempts remain unknown, by design.
- The ledger covers evaluation runs only. MCP `solve` and `baseline` jobs keep the
  request-attempt cap and call records, but write no ledger.
- A hard kill can lose an outcome line that was flushed but not fsynced. That attempt then
  shows as uncertain, which is conservative and never a loss.
- The gate's protection is as strong as Git's view of the repository. It does not inspect the
  installed Python environment.

## 9. Live-testing blockers

- Provider credit limits on keys A and B, with auto-recharge off.
- Live OpenRouter smoke tests: whether replies always report the provider, and whether failed
  or interrupted requests are billed.
- Live Tavily validation.
- A development three-arm run, to measure arm C's match rate and whether three arms fit the cap.
- Writing and preregistering an actual benchmark.
- The primary experiment.
- Railway deployment and an external audit.
