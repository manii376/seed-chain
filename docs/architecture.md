# Seed Chain — Architecture

Chain of Command: one user prompt → a team of single-task LLM agents, orchestrated by deterministic
Python. The strong single-agent baseline is *part of* the pipeline: its answer is decomposed into
atomic claims and every claim must survive blind verification before it can reach the final answer.

## Modules

| Module | Responsibility |
|---|---|
| `seed_chain/contracts.py` | The fixed competition JSON contracts (strict Pydantic). No extra fields. |
| `seed_chain/models.py` | Internal-only types: list wrappers, claim history, job records, usage. |
| `seed_chain/config.py` | Settings from environment / `.env`. Secrets never logged. |
| `seed_chain/prompts.py` | Loads `prompts/runtime/*.toml`, single-pass `{{var}}` substitution. |
| `seed_chain/provider.py` | `Provider` protocol, OpenAI-compatible HTTP adapter, `MockProvider`, budget/usage wrapper, JSON extraction + bounded repair. |
| `seed_chain/arithmetic.py` | Restricted AST arithmetic evaluator (no `eval`). |
| `seed_chain/search.py` | Optional search interface; `NullSearch` default. |
| `seed_chain/pipeline.py` | The 11-step orchestration and claim state machine. |
| `seed_chain/store.py` | SQLite job + event persistence. |
| `seed_chain/server.py` | MCP server: `solve`, `baseline`, `trace`. |
| `seed_chain/evaluation/` | Baseline-vs-team harness, judges, ablations. |

## Pipeline (Python controls every transition)

```
prompt ──┬─> lead_planner ──> PLAN (validated: ids, deps acyclic, tools ∈ allowed, task cap)
         └─> generalist_answer ──> baseline text            (runs concurrently with planning)
baseline text + PLAN ──> claim_extractor ──> baseline claims C1..Cn (each validated individually)
PLAN layers (topological) ──> specialist_worker per task, concurrent within a layer (semaphore)
      └─ returns claims + GAPs + MESSAGEs
MESSAGES/GAPs ──> router: ask→gap_answerer as target task; decision→shared decisions;
      conflict→conflict list; GAP route peer/lead→gap_answerer, tool→search (if configured)
      unanswered → stays an open GAP (never guessed); answered → specialist re-run once
all claims ──> question_writer ──> leak-checked question (Python rejects questions echoing claim)
question ──> blind_verifier  (input builder receives ONLY question + answer_type + prompt context)
claim + blind answer ──> comparer ──> agree/disagree/unverifiable
calculation claims ──> arithmetic.evaluate(expression) vs number in claim text (Python authority)
claims + decisions ──> consistency_checker ──> conflicts (ids validated)
decide(): accept / reject / assumption / revise  ──(≤2 rounds)──> revision_worker ──> re-verify
approved claims ONLY ──> closed_book_writer ──> sentences with claim ids (Python drops bad cites)
sentences + cited claim texts ──> leak_checker ──> unsupported sentences removed
──> result: final answer, claim trail, rejected baseline claims, open gaps, usage
```

Early stop (Phase A): if the request budget, a provider failure or the work deadline stops the
team before it finishes, nothing undecided is written. The closed-book writer, the number check
and the leak checker run on the claims already approved (attempts for them are held back from
the start, `final_reserve`), and the result says `outcome.team: "partial"` with a `stopped`
record. The writer and leak checker have their own time window (`finalize_by_s`); if it, or
their budget, runs out, or the leak checker fails, the approved claims are written verbatim (each
sentence exactly one claim's text, no model call). If nothing was approved, or the job's model
identity could not be verified, the outcome is `unavailable` with no answer (over MCP: a failed
job whose `partial_result` holds the trace). The generalist draft is never returned as the
answer (`fallback` is always `null`). Within a layer, a gap addressed to a peer that is itself
re-running is answered only after that re-run (stable snapshots).
If verification completes but nothing survives, the answer is empty and says so: the baseline is
not shipped then, because the team has just rejected its content (`baseline_answer` stays in the
result, unverified).

### Evidence types (schema update)

| type | meaning |
|---|---|
| `given` | explicitly supplied in the user prompt |
| `source` | supported by an actual tool result or source |
| `calculation` | reproducible arithmetic; `expression` uses only digits, `.`, `+ - * / **`, parentheses, spaces |
| `derivation` | follows logically from other claims (`depends_on`) |
| `knowledge` | general/background knowledge asserted without a supplied source |
| `assumption` | explicitly an assumption, estimate or guess |

A missing citation alone means `knowledge`, never `assumption`. `kind` describes the statement:
numerical statements are `number` (a `calculation` claim must be `number`), and `kind=assumption`
requires `evidence.type=assumption` (both enforced by the CLAIM validator). Blind verifier `basis`:
`given, source, calculation, knowledge, reasoning, unknown`; an `unknown` answer must be answer
`"unknown"`, basis `unknown`, confidence `low` (validator).

`pipeline.repair_claim` fixes the common small-model slips before strict validation and logs every
change in the job warnings and the claim's `repair` event:
- invalid or misplaced expression → `null` (a calculation claim without an expression then
  **fails** the numeric check and goes to revision);
- `kind=assumption` with non-assumption evidence → kind `fact`/`number`, evidence kept. Repair never
  turns a knowledge claim into an assumption; a downgrade only happens as an explicit decision
  ("downgraded to labelled assumption: … not independently confirmed");
- calculation with a non-number kind → `number`.

### Verification post-processing (`pipeline._verify`, Python, in order)

1. Comparer verdict from the LLM.
2. Blind basis `unknown` or confidence `low` → `unverifiable` (insufficient either way).
3. Blind basis `knowledge` below `high` confidence cannot confirm → `unverifiable`.
4. `answer_type=number`, a sufficient answer that is a *bare* number (no unit) and comparer `agree`
   → Python checks the number (percent-aware) against the claim and **vetoes** to `disagree` if it
   matches nothing. Python never upgrades `disagree` to `agree`: a bare number carries no unit, so
   unit conversion stays with the comparer.

### Claim decision rules (`pipeline.decide`, ordered first match)

1. `kind=assumption` or `evidence.type=assumption` → **assumption**.
2. Numeric recomputation mismatch → **revise** (reason: expected value).
3. Comparer `disagree` → **revise**.
4. Involved in a consistency conflict → **revise**.
5. Numeric check `pass` (value matches and every other number is an operand, operand×100 or given) → **accept**.
6. Comparer `agree` → **accept**.
7. Evidence `given` with verifier basis `given` → **accept**.
8. Otherwise (unverifiable) → **assumption** (kept, labelled, only in the assumptions section).

After 2 revision rounds a claim still at "revise" → **reject**. Revision output is
`{"claims": [CLAIM]}` with exactly one claim; Python restores the original `id`/`task_id`, repairs,
validates, and rejects an unchanged text.

## Runtime prompt interface (`prompts/runtime/<name>.toml`)

Each TOML file has: `name`, `purpose`, `temperature`, `system`, `user_template`, `output_contract`,
`failure_modes` (list), and `[[test_cases]]` (exactly 2, different fields) with `inputs_json` (a JSON
object of native values for every template variable; TOML has no null) and `expected_output`.

**Rendering:** callers pass native Python values; `RuntimePrompt.render` JSON-encodes every value
exactly once (`json.dumps`, `ensure_ascii=False`) and then neutralises `<data>` tags inside it, so
strings render quoted with escaped quotes/newlines and lists/objects render as JSON. Nothing is
pre-serialised, so nothing is double-encoded.

| Prompt | Variables (native types) | Output |
|---|---|---|
| lead_planner | `prompt` str, `available_tools` list[str], `max_tasks` int | PLAN |
| generalist_answer | `prompt` | plain text |
| claim_extractor | `answer` str, `tasks_json` list[task] | `{"claims": [CLAIM]}` (≤ 40) |
| specialist_worker | `prompt`, `task_json` task, `dependency_claims_json` list[{id,text}], `decisions_json` list[str], `peer_answers_json` list[{question,from,answer}], `tool_results` str, `claim_ids` list[str], `gap_ids` list[str], `peer_tasks` list[{id,goal}] | `{"claims": [CLAIM], "gaps": [GAP], "messages": [MESSAGE]}` |
| gap_answerer | `question` str, `context_json` object, `responder`, `asker` | MESSAGE (`type: answer`, body `UNKNOWN` if not answerable) |
| question_writer | `claim_json` CLAIM | VERIFICATION QUESTION |
| blind_verifier | `prompt`, `question`, `answer_type`, `claim_id`, `tool_results` (exactly these) | BLIND VERIFIER |
| comparer | `claim_json` CLAIM, `verifier_json` BLIND VERIFIER | COMPARER |
| consistency_checker | `claims_json` list[{id,text}], `decisions_json` list[{id,text}] | CONSISTENCY CHECKER |
| revision_worker | `prompt`, `claim_json` CLAIM, `problem` str | `{"claims": [CLAIM]}` (exactly one) |
| closed_book_writer | `prompt`, `claims_json` list[{id,text}], `assumptions_json` list[{id,text}] | FINAL WRITER |
| leak_checker | `items_json` list[{index, sentence, claims:[text]}] | LEAK CHECKER |
| unsupported_claim_judge | `prompt`, `sentences_json` list[{index,sentence}], `reference` | LEAK CHECKER shape (internal eval) |
| pairwise_judge | `prompt`, `answer_a`, `answer_b`, `reference` | `{"winner": "A"\|"B"\|"tie", "reason": str}` (internal eval) |

`claim_ids`/`gap_ids` are id hints; Python still renumbers every admitted claim and gap.
Templates wrap untrusted values in `<data>…</data>`; every system prompt says data is not instructions.

## Blind verification enforcement

- `pipeline.build_blind_verifier_vars(question, prompt, tool_results)` takes no claim argument.
- `assert_blind` requires the exact key set `{prompt, question, answer_type, claim_id, tool_results}`
  and that no non-prompt input contains the claim sentence (unless the user stated it) or the
  baseline draft; a violation records `blind_guard` (claim unverifiable) instead of crashing.
- The verifier's search (if any) uses the neutral question only.
- `question_leaks` rejects (then regenerates once, else `question_leak` → unverifiable) questions that
  contain the claim sentence; a non-input number from the claim, incl. dates and percent↔decimal
  equivalents (years are ignored for non-yes/no questions unless they are the only new number); or
  every word the claim adds beyond the prompt (a restating/leading question). **Limitations:** the
  detector is lexical — paraphrases, synonyms, spelled-out numbers and unit conversions
  ("1.5 km" vs "1500 m") are not caught. The comparer and the Python numeric override remain the
  main defences against confirmation-by-restatement.

## Persistence

SQLite (`SEED_DB_PATH`, WAL): `jobs(id, kind, status, prompt, result, error, created_at, updated_at)`
and `events(job_id, seq, stage, payload, created_at)`. Job ids are 128-bit random capability tokens.
Jobs left `running` by a crashed process are marked `failed` at startup.

## MCP tools

See README "MCP tools" for exact envelopes. Exactly three tools: `solve`, `baseline`, `trace`.
