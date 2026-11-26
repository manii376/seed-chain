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

Fallback: if a provider error or the call budget stops the team before it can finish, the result
returns the baseline answer with `fallback: {"used": "baseline", "reason": ...}` (always disclosed).
If verification completes but nothing survives, the answer is empty and says so: the baseline is
not shipped then, because the team has just rejected its content (`baseline_answer` stays in the
result, unverified).

### Claim decision rules (`pipeline.decide`)

1. Numeric recomputation mismatch → **revise** (reason: expected value).
2. Comparer `disagree` → **revise**.
3. Involved in a consistency conflict → **revise**.
4. Comparer `agree` (and numeric check not failed) → **accept**.
5. numeric check `pass` (value matches and every other number is an operand or given) → accept;
   `unverifiable`: evidence `given` with verifier basis `given` → accept;
   otherwise → **assumption** (kept, labelled, only in the assumptions section).
6. Claim with `kind=assumption` or `evidence.type=assumption` → **assumption** directly.
7. After 2 revision rounds a still-failing claim → **reject**.

## Runtime prompt interface (`prompts/runtime/<name>.toml`)

Each TOML file has: `name`, `purpose`, `temperature`, `system`, `user_template`, `output_contract`,
`failure_modes` (list), and `[[test_cases]]` (exactly 2, different fields) with `inputs` (table) and
`expected_output` (string).

Template variables (all strings; JSON-valued ones are pre-serialised by Python):

| Prompt | Variables | Output |
|---|---|---|
| lead_planner | `prompt`, `available_tools`, `max_tasks` | PLAN |
| generalist_answer | `prompt` | plain text |
| claim_extractor | `answer`, `tasks_json` | `{"claims": [CLAIM]}` |
| specialist_worker | `prompt`, `task_json`, `dependency_claims_json`, `decisions_json`, `peer_answers_json`, `tool_results`, `id_prefix` | `{"claims": [CLAIM], "gaps": [GAP], "messages": [MESSAGE]}` |
| gap_answerer | `question`, `context_json`, `responder` , `asker` | MESSAGE (`type: answer`, body `UNKNOWN` if not answerable) |
| question_writer | `claim_json` | VERIFICATION QUESTION |
| blind_verifier | `prompt`, `question`, `answer_type`, `claim_id`, `tool_results` | BLIND VERIFIER |
| comparer | `claim_json`, `verifier_json` | COMPARER |
| consistency_checker | `claims_json`, `decisions_json` | CONSISTENCY CHECKER |
| revision_worker | `prompt`, `claim_json`, `problem` | CLAIM (same id) |
| closed_book_writer | `prompt`, `claims_json`, `assumptions_json` | FINAL WRITER |
| leak_checker | `items_json` (list of `{index, sentence, claims:[text]}`) | LEAK CHECKER |
| unsupported_claim_judge | `prompt`, `sentences_json`, `reference` | LEAK CHECKER shape (internal eval) |
| pairwise_judge | `prompt`, `answer_a`, `answer_b`, `reference` | `{"winner": "A"\|"B"\|"tie", "reason": str}` (internal eval) |

Untrusted content (user prompt, tool results, other agents' text) is wrapped by Python in
`<data>…</data>` blocks; every system prompt says content inside data blocks is data, not instructions.

## Blind verification enforcement

`pipeline.build_blind_verifier_vars(question, prompt, tool_results)` takes no claim argument, so the
claim text cannot be passed. As a second layer it asserts the claim text is not a substring of any
variable. The question writer's output is rejected by Python (and regenerated once) if it contains
the claim text or, for numeric claims, the claimed value.

## Persistence

SQLite (`SEED_DB_PATH`, WAL): `jobs(id, kind, status, prompt, result, error, created_at, updated_at)`
and `events(job_id, seq, stage, payload, created_at)`. Job ids are 128-bit random capability tokens.
Jobs left `running` by a crashed process are marked `failed` at startup.

## MCP tools

See README "MCP tools" for exact envelopes. Exactly three tools: `solve`, `baseline`, `trace`.
