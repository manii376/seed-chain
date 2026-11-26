# Decisions

Each entry: decision — why.

## Contract-related (flagged, per spec instruction)

None of the ten fixed contracts gained, lost or renamed a field or enum value. These are the
interpretations we made where the spec was silent:

1. **ID formats are validated** — `T\d+`, `C\d+`, `G\d+`. The spec examples use these forms.
2. **MESSAGE `from`/`to` also accept `lead`; `to` also accepts `all`.** GAPs can route to the lead,
   and decisions are broadcasts. Tasks still use `T\d+`. Flagged as an extension of the value space,
   not of the shape.
3. **List wrappers are internal, not contracts**: `claim_extractor` returns `{"claims": [CLAIM]}`,
   `specialist_worker` returns `{"claims": [CLAIM], "gaps": [GAP], "messages": [MESSAGE]}`. They live
   in `seed_chain/models.py`. Each item inside is validated against the strict contract one by one,
   so one bad item is dropped (and logged in `warnings`) rather than failing the batch.
4. **`evidence.expression`**: omitted or `null` → `None`; `""` → `None`; a non-empty expression on a
   non-calculation claim is a validation error. **`evidence.depends_on`**: omitted or `null` → `[]`.
5. **gap_answerer reuses MESSAGE** (`type: answer`); body `UNKNOWN` means unanswerable. Python
   overwrites `from`/`to`/`type` so a model cannot impersonate another task.
6. **Python assigns claim and gap ids** sequentially (C1, C2, …) and rewrites in-batch
   `depends_on`. Model-chosen ids are never trusted for uniqueness.
7. **Evaluation prompts** (`unsupported_claim_judge`, `pairwise_judge`) are internal: the first
   reuses the LEAK CHECKER shape; the second returns `{"winner": "A"|"B"|"tie", "reason"}`.

## Engineering

- **Prompts in TOML** (stdlib `tomllib`) — no YAML dependency; multi-line literal strings keep
  `{{vars}}` and backslashes intact.
- **httpx instead of the `openai` SDK** — httpx is already an MCP SDK dependency; one POST is all an
  OpenAI-compatible adapter needs.
- **MCP SDK v2 (`MCPServer`)** — installed version is 2.3.0; v1's `FastMCP` name is deprecated.
- **Jobs run in the background**; `solve`/`baseline` return a job envelope immediately (or the
  result inline if it finishes within `SEED_SOLVE_WAIT_S`). `trace` returns the persisted state.
- **Job id = 128-bit random capability token** (`secrets.token_urlsafe(16)`). Simplest isolation
  model that works for multiple clients without accounts. See security-model.md.
- **Baseline and planner run concurrently** — neither depends on the other.
- **Specialists do not see the baseline claims** — independence; seeing them would anchor.
- **One communication round** (configurable): asks and GAPs are routed after all specialists ran,
  askers with answers re-run once; GAPs raised in the re-run stay open. Bounded by construction.
- **Ordered first-match decision table** (`pipeline.decide`) after the architecture review: an
  explicit assumption is never sent to revision; numeric mismatch outranks the comparer.
- **Revision rounds are global and capped at 2** (config values above 2 are clamped). Consistency is
  re-checked each round, but only conflicts touching claims still in play count.
- **Fallback policy**: provider/budget failure *before* verification finishes → return the baseline,
  labelled `fallback: {"used": "baseline"}`. After verification the answer is written from approved
  claims only, even if that is short — we never ship known-rejected content. Writer failure → a
  deterministic one-claim-per-sentence writer.
- **Leak check is two-layered**: a deterministic check (every number in a sentence must occur in its
  cited claims) plus the LLM leak checker; only sentences explicitly marked supported survive.
- **An `unknown` blind answer cannot confirm a claim**: comparer `agree` with verifier basis
  `unknown` is downgraded to `unverifiable` by Python.
- **Search is optional**: `NullSearch` by default; a free self-hostable SearXNG adapter is included.
  Tool GAPs with no search configured stay open.

## Architecture review outcomes (architecture-planner)

Adopted: ordered decision table; question-leak state (unverifiable → assumption); normalised leak
checks (case, punctuation, thousands separators); verifier searches from the question only;
global revision rounds with focused conflict recheck; dependency propagation (accepted claims that
depend on non-accepted ones become assumptions); router edge states; fallback rules; `</data>`
escaping; revision must keep id and task and change the text; job deadline.

Deferred: dedup of overlapping baseline/specialist claims (cost optimisation, not correctness).
