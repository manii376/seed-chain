# MP13: final preregistration and reporting hardening

Date: 2026-11-28. Branch `hosted-provider-integration`. PR #7, open and **not merged**.
Starting commit `6f53dbf` (the MP12-audited head, CI green), verified before any change.

**No live call, experiment, key, account, purchase or deployment.** Mock providers and
throwaway local Git repositories only. No benchmark question, reference answer, rubric or
preregistration was created. `.env`, `.claude/settings.json` and `.codex/` were not touched.
No result is claimed.

## 1. Summary

This milestone closes the two preregistration-gate gaps from the MP12 audit (I-1, I-2), which
blocked a primary run, and fixes the five smaller findings (I-3 to I-7). One further defect was
found and fixed while testing I-7 (section 8). The live-validation limitations are unchanged.

## 2. I-1: canonical protocol binding

- `prereg.CANONICAL_PROTOCOL = "docs/EVALUATION_PROTOCOL.md"`.
- `files.evaluation_protocol.path` must equal it exactly, compared as a string before any path
  resolution. These are all refused:
  - another committed file (`bench/notes.md`);
  - a case variant;
  - `./docs/...` and `docs/../docs/...`;
  - backslashes;
  - a leading `/`.
- **Every material** must be:
  - tracked at exactly its path (checked with `git ls-files --stage`);
  - a regular file, not a symlink (Git mode `120000`, or a symlink on disk);
  - clean, with no staged or unstaged change;
  - identical to the manifest hash, comparing the committed blob both at `materials_commit`
    and at HEAD.
- **Refusals:** a protocol edit after preregistration is refused, whether committed or not. A
  missing protocol file is refused with "does not exist".
- **Recorded in run metadata:** `preregistration.protocol` holds the path, the preregistered
  and current sha256, and `status: verified`. The gate version is `prereg-gate-v2`.

## 3. I-2: untracked result-affecting files

- **Paths covered:** `prereg.RESULT_AFFECTING_PATHS` = `seed_chain/`, `prompts/`,
  `pyproject.toml` and `requirements.lock`.
- **How it is checked:** `dirty_paths()` reads
  `git status --porcelain=v1 -z --untracked-files=all` and lists every file individually: a
  modified, staged, deleted or untracked file, or an untracked file inside a new directory.
  `-z` makes paths exact on Windows and Linux.
- **Not inspected:** Git-ignored files such as `__pycache__`, and files outside the scope,
  such as `.claude/settings.json` and `.codex/`.
- **Read-only:** the check never stages, cleans, resets or deletes anything. A test confirms
  that unrelated local files and Git status are unchanged afterwards.

## 4. I-3: explicit identity and quantization fields

- **Fields per call** (`identity-policy-v2`):
  - `requested_model`, `returned_model` and `model_verification_status`;
  - `requested_provider`, `returned_provider` and `provider_verification_status`;
  - `requested_quantization`, `returned_quantization` and `quantization_verification_status`.
- **Call-level statuses:** `verified`, `unknown`, `mismatch` and `not_applicable`.
  `not_applicable` means no response was received, or nothing was requested to check
  against. The old call-level `unverified` is gone.
- **Arm-level status:** additionally uses `unverified`, meaning replies arrived but nothing was
  pinned.
- **Quantization:**
  - `returned_quantization` is always `null`. It is never copied from the request, and
    serving by DeepInfra is not taken as evidence of fp8.
  - Its status is `unknown` for every answered OpenRouter call.
  - It is never required for `verified`.
  - `identity.quantization` reports the requested values, `returned: null`, the status counts
    and `verified: false`.
- The inconsistent "unverified" wording in the experiment note is removed.

## 5. I-4: all-items first

- **Report keys** (`pairwise-all-items-v2`, `completed-only-v1`):
  - `pairwise_all_items` is the headline: every preregistered item.
  - `pairwise_common_items` covers only items where A, B and C were all judgeable.
  - `pairwise_completed_only` is labelled CONDITIONAL: per pair, only the items where both arms
    were judgeable.
- **Per-pair fields:** every pair carries `scope`, `denominator_items`, `preregistered_items`,
  `coverage` ("N of Z preregistered items"), and its not-judged counts with reasons.
- **Legacy view:** `summary.<arm>.pairwise` is kept for compatibility, labelled
  `scope: finished_items_legacy` with its own denominator.
- **CLI:**
  - It prints the all-items view first.
  - The `vsA` column is now `vsA all-items W/L/T/ps/nj of Z`.
  - Completed-only lines are printed as "completed-only (conditional) … over N of Z".
- **Migration:** the MP11 `pairwise` report key is replaced, and the version bump makes resume
  refuse older checkpoints. Stored results are never rewritten.

## 6. I-5: Markdown preservation

- **Changes** (`join-blocks-v2`, `layout-v2`):
  - A bold-only line (`**Steps**`, `**Steps:**`) is treated like a heading and is never merged
    into the next sentence.
  - Bold introductions inside a sentence (`**Note:** …`) stay in their paragraph.
  - Nested list items keep their indentation.
  - Only a list marker followed by a space is removed from caveats and from the
    unsupported-claim judge input, so `**Dosage:**` and `**Bold** start` stay intact.
- **Contract:** the same formatter serves all three arms, and the original answer is stored
  separately from the judge-visible text.
- **Tests:** a bold-only heading, bold intro text, a bold caveat, a bold sentence start, bold
  unsupported-claim input, mixed tables and lists, nested lists, multiple paragraphs, adjacent
  headings and paragraphs, and A/B/C contract equality.

## 7. I-6: unknown usage, still conservative

The policy is unchanged:
- unknown usage is never zero;
- failed requests are never assumed free;
- arm C stops when its budget cannot be determined;
- such items are unmatched.

The new `unknown_usage` section (`unknown-usage-v1`) reports:
- **Per arm:** items with unknown usage, the calls involved, and the request attempts and
  retries in those calls.
- **For arm C:**
  - items stopped because usage became unknown;
  - items unmatched for that reason;
  - items not run because arm B's usage was unknown;
  - other unmatched reasons, kept apart.

The arm C summary also gains `unmatched_by_reason`. Only live-provider validation can establish
whether failed requests are billed.

## 8. I-7: discarded-work attempts, counted once

- **Disclosure totals:** `disclosure.request_attempts` totals generation and judge attempts
  over finished items, this run's unfinished work and work discarded on resume, and shows each
  part separately. `generation_logical_calls` is reported too.
- **Tokens:** `disclosure.generation_tokens` gives the known total, plus `complete`, which is
  false if any usage is unknown.
- **Unfinished work** includes the finished arms and comparisons of the unfinished item, and
  the calls of the arm or judgment that was running. The current item's finished comparisons
  are now also checkpointed, so judge attempts there are not lost on an interruption.
- **Discarded work:** `resume_carryover.discarded` holds one entry per (source run id, item,
  arm or pair, kind), carrying logical calls, attempts, known tokens, unknown-usage calls and
  reported cost.
- **Chains of resumes:** entries are inherited along the chain and de-duplicated by that key.
  Arms reused on resume are counted in the rows and never as discarded. The reported cost stays
  incomplete if any discarded call lacked a cost.
- **Defect found while testing:** the first version keyed entries on `evaluation_id`, the
  timestamp file stem, which collides for two runs started in the same second. That dropped
  attempts. Each run now gets a random `run_uid`, and a test covers the collision. Older
  checkpoints without one fall back to evaluation id plus start time.

## 9. Unchanged live-validation limitations

These are unchanged and unanswered:
- provider identity stays unverified when metadata is absent;
- quantization stays unknown;
- hosted model matching stays strict;
- unknown usage stays conservative;
- the 120 request-attempt cap, separate judge accounting and separate search accounting are
  unchanged;
- provider-side credit limits remain mandatory.

Still unknown until live testing:
- whether provider identity is always returned;
- whether failed attempts are billed;
- whether the seed is honoured;
- whether reasoning-off behaves as expected;
- whether routing is honoured;
- whether arm C can match within 5%;
- whether three arms fit the cap.

## 10. Tests and results

Local, Windows, Python 3.12:
- **Before:** 668 passed, 7 skipped.
- **After:** **714 passed, 7 skipped** (721 collected).
- **New file:** `tests/test_mp13_hardening.py` has 46 tests, run three times with the same
  result. The symlink test ran here rather than skipping.
- **Skipped locally:**
  - the Docker container test (Docker is not running locally; CI's `container` job runs it);
  - 5 Linux root-only entrypoint tests (CI runs them);
  - 1 `0.0.0.0` bind test (CI only).
- **Ruff:** check passes; format check passes.
- **Coverage:** not measured; no coverage tool is installed.
- **Changed existing assertions** (each moved to the new contract, none removed or loosened):
  - result key sets now list the new report sections;
  - identity field names now carry `_status`;
  - no-reply and unpinned cases now expect `not_applicable` instead of `unknown` or
    `unverified`, and the test also asserts the arm-level `unverified`;
  - the preregistration fixture puts its placeholder protocol at the canonical path;
  - the dirty-code refusal message changed.

CI runs on the final pushed head of PR #7; its result is recorded on the PR.

## 11. Primary-run readiness

The known gate defects are closed. A primary run is still **blocked** on:
- provider credit limits;
- live OpenRouter smoke tests (identity fields, billing of failed requests);
- live Tavily validation;
- a development three-arm run, to establish the arm C match rate and whether three arms fit
  the attempt cap;
- writing and preregistering an actual benchmark.

Railway deployment and an external audit remain separate blockers for public use.
