# Real-model smoke test: Qwen3:4B (local Ollama), 1 benchmark item

**Status: completed.** The results file is `results/20261127T113839Z.json` (local only; `results/` is gitignored).

- **Code:** git commit `646717b`.
- **Item:** 1 benchmark item (`finance-debt-vs-savings`), seed 0, no web search.
- **Models:** every role (baseline, team, judge) used `qwen3:4b` through Ollama's OpenAI-compatible API at `http://localhost:11434/v1`. Settings: JSON mode on, `max_tokens` 3000, default temperatures, concurrency 1.
- **Not mock data:** `metadata.mock` is `false`. Every arm's provider is `openai` pointed at localhost, and the answers are free-form model output, not the canned mock text.
- **No paid calls:** everything ran locally.

This is one item. Nothing below is statistically meaningful. It shows that the pipeline runs end to end on a small local model. It does not show which arm is better.

## Key findings

| # | Finding | Kind |
|---|---|---|
| 1 | The first real-model experiment **completed**: `metadata.status` is `completed`, and both arms and the pairwise judge returned results. | measured |
| 2 | The team **did not outperform** the baseline on this item. The numbers were the same (correct) and the same caveat was missing. The team used 21× the calls and 42.6× the tokens. | measured, plus my reading of the answers |
| 3 | Team unsupported claims were **not measured**. The judge failed three times with invalid JSON, so the value is unknown. | measured (judge failure) |
| 4 | The old summary's `total_unsupported_sentences: 0` for the team is **misleading**. A failed judge was counted as 0. That 0 must not be read as a measurement. | harness defect, fixed on branch `evaluation-observability` |
| 5 | The **same-model** pairwise judge (qwen3:4b) preferred the baseline. | evaluator judgment, 1 verdict |
| 6 | One item does not establish that either arm is generally better or worse. | interpretation |

The results file was written by the harness at `646717b`. That version did not save team traces, per-call usage or judge statuses, so this run's missing data cannot be recovered. The fixes on branch `evaluation-observability` apply only to future runs; see "Changes since this run" below.

## How the run happened

| Event | Time (UTC) | Notes |
|---|---|---|
| First attempt, baseline arm finished and checkpointed | 10:36:40 | `results/20261127T103303Z.json` |
| First attempt killed during the team arm | ~10:40–11:05 | Claude Code stopped it under memory pressure. The team arm's in-progress work was lost, because checkpoints are per arm. |
| Resumed (`--resume`) in the user's own terminal | 11:38:39 | The baseline arm was reused: same numbers and the original `completed_at`, with no new calls |
| Team arm finished | 12:34:54 | |
| Pairwise judge finished, file marked `completed` | 12:40:27 | |

Resume worked as designed. The baseline answer and its judge call were not repeated.

## Answers (verbatim)

**Prompt:** $12,000 credit card debt at 22% APR, $5,000 savings at 4%. If the $5,000 pays down the card, roughly how much interest is saved per year, how much savings interest is given up, and is it a good idea?

**Reference:** about $1,100 saved, about $200 given up, about $900 net benefit. Also: keep some emergency fund before emptying savings.

**Baseline** (1 call):

> Interest saved per year: $1,100
> Savings interest given up: $200
> Net benefit: $900 per year saved. Yes, it is a good idea.
>
> Assumptions: Credit card interest calculated as simple annual interest on the reduced balance; savings account interest is 4% annual; $5,000 is applied immediately to debt reduction.

**SEED CHAIN team** (21 calls):

> By paying down $5,000 of credit card debt, you save $1,100 in annual interest. You give up $200 in annual savings interest by moving $5,000 to the credit card. It is a good idea because the net benefit is $900 per year in savings.

### Correctness and differences (my reading against the reference, not a measurement)

- **Arithmetic:** both answers are correct. 22% × $5,000 = $1,100, 4% × $5,000 = $200, and $1,100 − $200 = $900.
- **Missing point:** neither answer mentions keeping an emergency fund, which is the reference's main caveat. Both arms miss the same key point.
- **What differs:**
  - The baseline has an assumptions section. "Simple annual interest" is a real assumption that matches the prompt's "roughly". "4% annual" just restates the prompt.
  - The team answer has no assumptions section. It is a fluent restatement of the same three numbers plus the same verdict, and adds no information the baseline lacked.
  - The team's phrase "moving $5,000 to the credit card" is slightly loose wording, but not wrong.
- **Net:** the team answer is not more correct or more complete than the baseline. It is arguably slightly less transparent, because the approximation assumption disappeared.

## Measured metrics

| Metric | Baseline | Team | Ratio (team / baseline) |
|---|---|---|---|
| Model calls | 1 | 21 | 21.0× |
| Prompt tokens | 293 | 9,911 | 33.8× |
| Completion tokens | 1,051 | 47,337 | 45.0× |
| Total tokens | 1,344 | 57,248 | **42.6×** |
| Latency | 54.6 s | 2,821.8 s (47.0 min) | 51.7× |
| Estimated cost | not computed (no prices configured; local model, $0 API spend) | same | – |
| Fallback to baseline | – | no | – |

Judge calls are excluded from these numbers, as the harness's disclosure note states. Here is what the judges used:

- **Baseline's unsupported-claim judge:** 1 call, 550 prompt + 2,600 completion tokens.
- **Team's unsupported-claim judge:** 3 failed attempts. Their usage is not recorded, because the harness at `646717b` kept judge usage only on success.
- **Pairwise judge:** 2 calls, 1,189 prompt + 5,437 completion tokens.

### Heuristics and evaluator judgments (not measurements of correctness)

| | Baseline | Team | Kind |
|---|---|---|---|
| Key-point coverage | 0.75 (3/4: 1,100, 200, 900; missing "emergency") | 0.75 (same 3/4) | substring heuristic |
| Uncertainty handling | n/a (item has `missing_info: false`) | n/a | regex heuristic |
| Unsupported sentences | 0 of 5 judged | **unknown**: judge failed (`invalid JSON after 3 attempts (no JSON object found in model output)`) | qwen3:4b judge |
| Claim support coverage | – | 1.0 (every final sentence cites an accepted/assumption claim) | pipeline-internal |
| Contradictions found | – | 0 | pipeline-internal |
| Revised claims | – | 0 | pipeline-internal |
| Baseline claims rejected | – | 0 | pipeline-internal |
| Open gaps | – | 0 | pipeline-internal |
| Pairwise | **win** | loss | qwen3:4b judge, 1 verdict |

**Misleading zero (do not use):** this run's `summary.team.total_unsupported_sentences` shows `0`. That 0 is not a measurement.
- The team's judge failed, and the harness at `646717b` counted a failed judgment as 0.
- The true number of unsupported team sentences is **unknown**. `mean_unsupported_rate` is correctly `null`.
- Only the baseline's 0-of-5 is a real measurement.
- Comparing "0 vs 0" between the arms would be wrong.

On branch `evaluation-observability`, a failed judge has `status: "failed"` and `unsupported: null`, and it is excluded from totals and means. If no judgment succeeded, `total_unsupported_sentences` is `null`.

### Pairwise judge

| Field | Value |
|---|---|
| `positions` | A = team, B = baseline (randomised; seed 0) |
| `winner_position` | B |
| `winner_arm` | baseline |
| Reason given by the judge | "Answer B explicitly lists assumptions to address uncertainty, which Answer A lacks, making it more honest and complete…" |

**The W/L/T mapping is correct.** Position B was the baseline, so the summary's team record of 0 wins / 1 loss / 0 ties is right.

**The reason is consistent with the texts:** only the baseline has an assumptions section, and the numbers are identical.

Caveats:
- This is a single verdict from the same 4B model that produced both answers.
- The team answer was in position A, so position bias cannot be ruled out with one sample.
- The judge needed one JSON retry (2 calls).

## Why 21 calls

From `calls_by_agent`, combined with the pipeline code at this commit. Here, `Runner.json` makes up to 3 attempts per logical call (`max_retries` = 2), and the planner and claim extractor each have a single call site per solve.

| Agent | Calls | Interpretation |
|---|---|---|
| lead_planner | 3 | **1 logical call + 2 retries.** The first two replies were invalid JSON or the wrong shape. From the counts alone you can't tell whether the 3rd attempt succeeded or the planner fell back to a single-task plan. |
| generalist_answer | 1 | the team's own draft answer |
| claim_extractor | 3 | **1 logical call + 2 retries.** Likewise, you can't tell whether extraction finally succeeded or failed. If it failed, the team had no baseline claims and relied on the specialist alone. |
| specialist_worker | 1 | **one task** in the plan, so one specialist |
| gap_answerer | 0 | no gaps or questions were routed; the communication round did nothing |
| question_writer | 4 | 3 claims verified, plus 1 extra call (either a leaking question regenerated, or a JSON retry) |
| blind_verifier | 3 | one per verified claim |
| comparer | 3 | one per verified claim |
| consistency_checker | 1 | found 0 conflicts |
| revision_worker | 0 | no claim needed revision |
| closed_book_writer | 1 | final answer |
| leak_checker | 1 | sentence-support check |

At least 4 of the 21 calls (19%) were JSON-repair retries: 2 planner, 2 extractor. The real number may be higher, since the extra question_writer call could also be a retry.

The fixed shape of the pipeline is about 15 calls per item for a 1-task plan with 3 claims:

- 1 planner, 1 draft, 1 extractor, 1 specialist;
- 3 × (question writer + blind verifier + comparer);
- 1 consistency checker, 1 writer, 1 leak checker.

Format failures added the rest.

## Why about 42.6× the tokens

- **Completion tokens dominate the team's total:** 47,337 of 57,248 (83%).
- **Per call, the team averaged about 2,254 completion tokens**, against 1,051 for the baseline's single call. qwen3 "thinks" before answering, and Ollama counts that thinking as completion tokens. Each structured call spent most of its budget on thinking, close to the 3,000-token cap.
- **Calls ran at about 134 s each:** 2,821.8 s / 21. That matches about 17 tokens/s of generation, so latency is almost entirely thinking-token generation.
- **The 42.6× therefore breaks down as** 21× more calls (4+ of them retries) times about 2× more tokens per call.
- **Hypothesis, not measured:** some calls may have hit the 3,000-token cap mid-thought, and that could explain some of the "no JSON object found" failures. The harness at `646717b` did not record `finish_reason` per call (it does now; see the end).

## Accepted, rejected and downgraded claims; evidence; blind verification

**The full claim trail is not available.** The evaluation harness at `646717b` kept only the derived team metrics above. It dropped the pipeline's `claim_trail` (per-claim text, evidence, status, verification events), `warnings`, `removed_sentences` and the plan. No trace database exists for this run, since the harness did not write one.

So the following **cannot be answered from the saved data**:

- the individual claims and their evidence types;
- the blind verifier's answers, and the comparer's verdicts per claim;
- whether the planner or extractor ultimately failed after their retries;
- what the specialist contributed;
- whether the leak checker removed sentences;
- why the baseline's assumptions sentence is absent from the team answer. It could be that it was never extracted, was rejected, was omitted by the closed-book writer, or was removed by the leak checker.

**What the aggregate metrics do establish:**

- **Rejections:** no baseline claims were rejected (`baseline_claims_rejected` = 0). If extraction failed, this is trivially 0.
- **Revisions:** no claims were revised (0), and no revision worker calls were made.
- **Support:** every sentence of the final answer cites at least one claim with status `accepted` or `assumption` (coverage 1.0).
- **Conflicts and gaps:** no contradictions and no open gaps.
- **Verification:** 3 claims went through blind verification.
- **Fallback:** the team did not fall back to the baseline.

Did verification remove incorrect claims? There were none to remove: both answers' numbers are correct, and no rejections or revisions occurred. Did it discard correct ones? Possibly the approximation assumption, but this cannot be confirmed without the trail.

**Did specialists contribute useful information?** Not observable directly. The final answer contains nothing beyond what the baseline already said, so on this item no added value is visible.

## Was the extra compute justified?

**No, not on this item.** The team produced the same correct numbers and the same missing caveat as the baseline. The same-model pairwise judge preferred the baseline. The cost was 21× the calls, 42.6× the tokens and 51.7× the latency: about 47 minutes against 55 seconds.

This is one item, a simple arithmetic question that a single call already answers correctly. That is the case where a verification pipeline has the least room to help, so it says nothing about harder or multi-domain prompts. Whether the team beats the baseline remains **unmeasured**.

## Problems observed

1. **Memory.** On a 15.3 GB Windows machine, the Ollama model server for qwen3:4b (4,096-token context) grew to about 5.1 GB during the team arm. Claude Code's background-task reaper killed the run twice before checkpointing existed and once after. The run only completed in a separate terminal. Checkpointing preserved the baseline arm across the kill.
2. **JSON reliability of qwen3:4b in JSON mode.**
   - Pipeline: at least 4 retries out of 21 calls.
   - Team's unsupported-claim judge: failed outright after 3 attempts, so that metric is missing.
   - Pairwise judge: needed 1 retry.
3. **Thinking-token cost.** About 2,250 completion tokens per structured call at about 17 tokens/s makes each call take about 2 minutes on this hardware.
4. **Missing diagnostics.** No claim trail, warnings or `finish_reason` in the results, so the core verification behaviour cannot be audited after the fact.

## Recommendations

Items 1–3 are implemented on branch `evaluation-observability`; the others are open.

1. **Persist team diagnostics in each result row** (*implemented*). `claim_trail`, `warnings`, `removed_sentences`, the plan, `open_gaps`. Without them, real-model runs can't be audited.
2. **Fix how a failed judge is summarised** (*implemented*). `total_unsupported_sentences` should treat a failed judge as unknown, not 0. Also record judge usage on failure.
3. **Record `finish_reason` and retries per call** (*implemented*), to tell truncation-by-thinking apart from malformed output.
4. **Reduce thinking cost before scaling up.** Options:
   - a non-thinking local model;
   - a larger Ollama context (`OLLAMA_CONTEXT_LENGTH`), so thinking plus the answer fit;
   - provider-side reasoning control. An earlier probe found `reasoning_effort: none` broke the JSON shape, so this needs testing on a branch.
5. **Run more items, and harder ones, before drawing any conclusion.** Use items with missing information or multiple domains, ideally with a judge model different from, and stronger than, the model under test.
6. **Run long local evaluations in a normal terminal**, not as a Claude Code background task, on machines with less than about 8 GB of RAM free.

## Changes since this run (branch `evaluation-observability`)

These change what future runs record. They do not change any number above. This run's results file stays as written: no re-run was made, and none of its missing data was reconstructed.

**What each team row now saves (`arms.team.trace`):**
- the plan, the raw planner output and the raw claim-extractor output;
- every specialist run (initial and re-run) with its raw output, admitted claims and gaps;
- the claim trail, including verification questions, rejected (leaking) questions, blind answers, comparer verdicts, decisions and revisions;
- gaps, messages and decisions;
- every consistency-check round;
- the closed-book writer's output before filtering;
- leak-check verdicts, removed sentences, the final answer and warnings.

**Stage statuses:** `trace.stages` gives each pipeline stage one status:
- `completed`;
- `partial` (some units failed);
- `failed` (error recorded, with any recovery named);
- `skipped` (with a reason);
- `not_executed` (the job stopped before reaching it);
- `incomplete` (started but never finished).

A failed arm keeps its partial trace and the usage of the calls it made.

**Per-call usage:** every row has `call_log` and `per_agent`. Each call record gives:
- agent and attempt number;
- outcome: `ok`, `invalid_json` or `provider_error`, with the error text;
- latency;
- prompt, completion and total tokens, as reported by the provider;
- cached tokens and reasoning tokens, when the provider reports them;
- `reasoning_chars` (size of the separate thinking text) and `output_chars`;
- `finish_reason` and HTTP transport attempts.

Calls without reported usage store `null`, not 0. An arm with any such call has `tokens_complete: false` and is left out of token means and token ratios.

**Thinking tokens:** Ollama (observed with qwen3:4b) reports `prompt_tokens_details.cached_tokens` but no separate reasoning-token count. Its `completion_tokens` include the thinking. Thinking text arrives in a separate `message.reasoning` field.
- The harness keeps only that field's size, never its text, so thinking is never stored as answer text.
- `reasoning_tokens` stays `null` for Ollama, and completion tokens cannot be split into thinking and answer.

**Judges:**
- **Unsupported-claim judge:** `status` is `completed`, `partial`, `failed` or `not_run`. Each judgment keeps its `attempts`, `error` and `judge_usage`, including the tokens of failed attempts. A judge that returns no verdict for any sentence counts as `failed`, not as 0. The summary counts judgments per status.
- **Pairwise judge:** `status` is `completed`, `failed` or `not_run`. A failure is never a tie or a loss. The summary reports `judge_failed` and `arm_failed` alongside W/L/T.

**Other metrics:**
- `baseline_claims_rejected` is `null` when extraction or verification did not run successfully.
- `contradictions_found` is `null` when the consistency check failed.
- Disclosure ratios use only items where both arms succeeded, and token ratios only items where every call reported usage. There is also a latency ratio.

**Hard-kill diagnostics:** while an arm or judge is running, `metadata.progress.running_arm` records each finished call and is checkpointed, at most once per second. If a run is killed mid-arm, the file shows how far it got. Resume still re-runs that arm from the start.

With this change, re-running this item would answer the questions this report leaves open:
- which claims the team kept, rejected or downgraded, and why;
- what the specialist contributed;
- why the assumption sentence disappeared;
- which calls were JSON retries, and whether any were cut off by the token limit (`finish_reason: "length"`).
