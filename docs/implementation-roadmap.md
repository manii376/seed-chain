# Implementation roadmap

| Phase | Scope | Status |
|---|---|---|
| 0 | Inspection, architecture docs, independent design review | done |
| 1 | Package, pyproject, contracts, config, logging, errors, .gitignore, .env.example, README, CI | done |
| 2 | 14 runtime prompts (TOML) + loader, single-pass rendering | done |
| 3 | OpenAI-compatible provider, mock provider, bounded retries, budget, usage | done |
| 4 | Deterministic pipeline, concurrency, message routing, GAPs | done |
| 5 | Blind verification, safe arithmetic, comparer, consistency, decisions, ≤2 revisions | done |
| 6 | Closed-book writer, provenance, deterministic + LLM leak check | done |
| 7 | SQLite traces, MCP `solve`/`baseline`/`trace`, background jobs, restart recovery | done |
| 8 | Evaluation harness, judges, ablations, public benchmark prompts | done (mock dry-run only) |
| 9 | Independent security review + fixes | done |
| 10 | Delivery: docs, tests, GitHub | done |

## Next (post-MVP)

1. Run the benchmark against real models (equal-model, plus David vs Goliath), publish raw JSON.
2. Tune prompts against 7B–14B models using measured JSON-failure rates per agent.
3. Dedupe overlapping baseline and specialist claims before verification, to cut calls.
4. Auth for multi-tenant HTTP deployments. Resume jobs interrupted by a restart.
