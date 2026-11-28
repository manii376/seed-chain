# MP18: attempt-ledger and preregistration integrity

Date: 2026-11-28.

**Phase 1:** PR #8 (`post-merge-hardening` at `b0c6872`, the MP17-audited head) was verified
against GitHub and merged with a pinned merge commit `2807bb5`, whose parents are `e04db1f` and
`b0c6872`. `main` CI on `2807bb5` is green.

**Phase 2:** branch `attempt-ledger-integrity`, from `2807bb5`, with an open PR against `main`
that is **not merged**.

**Restrictions honoured:** no live call, key, account, purchase, experiment, benchmark or
deployment. `.env`, `.claude/settings.json` and `.codex/` were untouched. Nothing here shows what
a provider received or billed.

## 1. F-1: attempts counted by unique attempt id

The MP16 headline used `max(ledger count, call records + unsettled)`. That double-counted every
attempt that appeared in a call record but whose ledger entry was unsettled; MP17 measured 258
reported against 194 sent.

**Change:** `harness.attempt_union` builds one canonical entry per attempt id over the ledger
records and every call record (finished rows, unfinished work, discarded segments).
- **Sent:** an attempt counts if it reached `dispatch_started` or later in the ledger, or if a
  call record names it. A reservation that was never dispatched is not sent.
- **Headline:** the number of unique ids, plus attempts known only as counts (older records
  without ids). The latter make the totals non-authoritative.
- **Shown separately:**
  - confirmed responses, confirmed transport failures and uncertain in-flight attempts;
  - reserved-not-dispatched attempts, and attempts with no call record;
  - usage recovered from the ledger;
  - inconsistencies: a call record without a ledger entry, a call record whose ledger entry
    was never dispatched, duplicate call-record ids, and attempts without ids.
- **Usage and cost:** an attempt with no call record contributes the usage and cost its
  `response_received` event stored. If it stored none, the totals are incomplete, never zero.

| Scenario | Before (MP16) | After | Ground truth |
|---|---|---|---|
| Settled lines lost before resume (MP17 reproduction, same shape) | 258 vs 194 | equal | provider counter |
| Settle write fails | +1 | run stops (F-2); count exact | provider counter |
| Interrupted 3-resume chain (no response / unrecorded) | exact | exact | provider counter |
| Duplicate call records / duplicate ledger events | not tested | counted once, flagged | 1 |

The MP13 tests that MP16 had weakened to `>=` assert exact equality again. Their expected value
is computed independently from the raw ledger files: unique `dispatch_started` ids, plus the 9
attempts those tests fabricate without ids.

## 2. F-2: a ledger write failure stops the run

- **Typed error:** `attempt_ledger.LedgerWriteError` is a `BaseException`, like
  `KeyboardInterrupt`, so no arm, stage or judge handler written as `except Exception` can turn
  it into a model failure.
- **Latch:** the first failed write or fsync sets `ledger.failed`. Every later write, including
  every reservation, then raises, so no request is sent. A failed pre-dispatch write means the
  transport is never called.
- **Harness checks:** the harness also checks `ledger.failed` after every arm and every
  comparison, in case a concurrent step swallowed the error.
- **Run outcome:** the run ends `failed` with `metadata.infrastructure_error`
  (`kind: attempt_ledger`, stage `create`, `resume_import` or `run`). The CLI exits with code 4,
  and token and cost totals are reported incomplete. Earlier durable records are kept, and the
  failure never appears as an arm error.
- **No fallback ledger:** the run fails closed instead.

Tests inject failures at ledger creation, `reserved`, `dispatch_started`, `response_received`,
`settled`, a reservation deep inside the concurrent team arm, fsync, resume import and carryover
construction. Each checks that nothing is dispatched afterwards, against provider ground truth.

## 3. F-3: Git replace refs, fsmonitor, untracked cache

Every gate Git command runs as:

`git --no-replace-objects --no-optional-locks -c core.fsmonitor=false -c core.untrackedCache=false …`

It runs without inherited `GIT_*` variables. Command-line `-c` options take precedence over
repository and global config. As a result:
- replace refs can't substitute the objects being hashed;
- a configured fsmonitor program never runs (a sentinel file the hook would write is never
  created) and can't hide a change;
- the untracked cache can't hide a new file;
- `git status` never rewrites `.git/index`.

The last point was found while testing on Linux. Without `--no-optional-locks`, the gate's own
`git status` refreshed the index and changed it; the tests now compare the raw index bytes
before and after.

Any ref under `refs/replace/` (loose or packed) and any `.git/info/grafts` file is refused before
any hash or ancestry check, whatever it points at. Nothing is removed. The gate version is now
`prereg-gate-v4`.

**Linux evidence.** The MP17 attack suite was re-run under WSL2 Ubuntu (kernel 6.6, Git 2.53)
against this branch's `prereg.py`:
- the `git replace` and `core.fsmonitor` bypasses are now refused, with state unchanged;
- every earlier index-flag, ignore-rule, `GIT_*` and path case behaves as before;
- the one case that changed is the informational replace ref on committed source, now refused,
  as intended.

CI also runs `tests/test_mp18_integrity.py` on Linux.

## 4. F-6: exclusive creation and run validation

- **Exclusive creation:** a new ledger is opened in exclusive-create mode and starts with a
  durable header (`run_uid`, version). An existing file is never appended to: creation fails
  with `LedgerWriteError` and the file is left as it was.
- **Validation on resume:** the earlier ledger is read and checked before anything new is
  created. A header naming another run is refused; so is an older headerless ledger whose own
  records name another run. Either way nothing is sent and the reserved result file is removed.
- **Corruption:** a corrupt or torn ledger is accepted with its problems reported, and the
  totals are marked non-authoritative.

## 5. F-7: response metadata in `response_received`

- **What is stored:** the adapter reads the reply once (`_peek`) and writes what it reports into
  the durable `response_received` event before parsing: HTTP status, returned model and
  provider, prompt and completion tokens, provider cost and finish reason. The receipt time is
  also recorded.
- **Nothing invented:** absent or malformed fields stay absent, never coerced.
- **Recovery:** an attempt interrupted during parsing keeps its usage. Disclosure uses that usage
  once, and only if the attempt has no call record. Missing usage or cost still makes the totals
  incomplete.
- **Mock:** the mock reports its token counts the same way.

## 6. Scope and limits

- **Evaluation only:** the durable ledger covers evaluation runs. MCP `solve` and `baseline` jobs
  keep the 120-attempt cap and their call records, but have no durable per-attempt ledger. A
  decision on MCP-job durable accounting is still needed before audited live use or public
  deployment.
- **Local guarantee only:** this is exactly-once accounting of the application's own records.
  Whether the provider received, processed or billed an attempt that got no response stays
  unknown and is reported as uncertain. No idempotency key is sent, because OpenRouter documents
  none for chat completions.
- **Unchanged:** the 120 cap, H-2 segment ids, H-3/MP13 gate checks, H-4 formatting, and the
  three MCP tools.

## 7. Tests

`tests/test_mp18_integrity.py` adds 42 tests. Existing tests were updated:
- the ledger lifecycle event list now starts with `ledger_header`;
- the gate version is now `prereg-gate-v4`;
- the MP16 chain test expects recovered usage in the "unrecorded" mode (F-7);
- the two MP13 `>=` assertions are restored to exact equality.

No assertion was removed or weakened.

**Results** (local, Windows, Python 3.12):
- **After:** **812 passed, 7 skipped** (770 before).
- **Skipped locally:**
  - the Docker test (Docker isn't running locally; CI's `container` job runs it);
  - 5 Linux root-only tests;
  - 1 `0.0.0.0` bind test (CI only).
- **Ruff:** check and format both clean.
- **Coverage:** not measured.

CI runs on the PR head, and the result is recorded on the PR.

## 8. Remaining blockers

- Provider-side credit limits on keys A and B, with auto-recharge off.
- Live OpenRouter smoke tests.
- Uncertainty about whether failed or interrupted requests are billed.
- Live Tavily validation.
- A development three-arm run.
- Writing and preregistering an actual benchmark.
- The primary experiment.
- A decision on a durable ledger for MCP jobs.
- Railway deployment and an external audit.
- MP17 F-4 (repo-root shadow modules, bytecode caches) and F-5 (rare formatting gaps) are still
  open.
