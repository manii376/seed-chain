# SEED Hackathon 2026 submission checklist — SEED CHAIN

As of 2026-11-27 (updated after branch `mcp-deployability`). "Verified" means checked during the compliance audit
(`docs/SEED_HACKATHON_COMPLIANCE.md`). Items outside the repository (slides, video, form, mentor
call) could not be checked and are marked **Owner to confirm**.

Claude does not send invitations, submit forms or book meetings without the owner's explicit
authorization.

## Technical

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 1 | Public MCP endpoint `https://<public-hostname>/mcp`, Streamable HTTP, no auth | **Not started** | No host or hosted model yet. Follow `docs/MCP_DEPLOYMENT_PLAN.md`, sections 2–7. |
| 2 | Model reachable from the public server (not `localhost:11434`) | **Not started** | Choose a hosted OpenAI-compatible provider, set a spending limit and approve one test job. |
| 3 | Pre-deployment code work (Dockerfile, HTTP tests, failed-job trace, tool descriptions, spend cap) | **Done on branch `mcp-deployability`, tested locally with mocks** | See `docs/MCP_DEPLOYABILITY_REPORT.md`. Not merged: review the pull request first. The Docker image has not been built on this machine (Docker daemon off); CI builds and smoke-tests it. |
| 4 | PR #3 decision (merge or not) | **Done** | Merged 2026-11-27 as `71ed036` after a security review with no critical/high findings. |
| 5 | External MCP testing from outside the development network | **Not started** | `docs/MCP_DEPLOYMENT_PLAN.md` section 10, steps 2–8, after deployment. |
| 6 | Test with at least two MCP clients (for example Claude Code and MCP Inspector) | **Not started** | After deployment. |
| 7 | End-to-end real-model job through the MCP server, with the time recorded | **Not started** | Never done: the only real run used the evaluation harness on the laptop. |
| 8 | Endpoint stays up through the whole judging window (always on, persistent disk) | **Not started** | Hosting requirements 2–4 in the plan. |

## GitHub

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 9 | Repository shared with `tech@seedglobaleducation.com` | **Not done** (verified) | Private repository; collaborators: `manii376` only; no pending invitations. Owner: GitHub → Settings → Collaborators → Add people → `tech@seedglobaleducation.com`. Confirm it shows as pending or accepted. |
| 10 | Repository access, not a ZIP | Reminder | Share the repository itself. |
| 11 | Before sharing: no secrets in history | **Verified (pattern scan)** | `.env`, `*.db` and `results/` were never committed. A scan of all history for common key formats found one match: a dummy `sk-test-SECRET…` fixture in `tests/test_evaluation.py`, used to check that keys never leak. A pattern scan can miss unusual formats. |
| 12 | README states the public URL and how judges connect | **Partly done** | README now explains the no-auth HTTPS connection (`claude mcp add --transport http seed-chain https://<host>/mcp`) and the container. Fill in the real URL after deployment. |

## Presentation and submission

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 13 | Slides and/or written document | **Owner to confirm** | Nothing in the repository. Suggested content: problem, team design (planner → specialists → blind verification → closed-book writer), claim trail, honest single-item results (`docs/REAL_MODEL_SMOKE_TEST.md`), and how judges use `solve`, `baseline` and `trace`. |
| 14 | Demo recording | **Owner to confirm** | Nothing in the repository. Record it against the **public** endpoint once deployed: `solve` → job id → `trace` running → completed with `final_text` and `claim_trail`, then `baseline` for comparison. |
| 15 | Google Form submission | **Waiting for the form** | Prepare the answers in advance: public MCP URL, repository URL, sub-theme 02 Chain of Command, links to the slides, document and video. |

## Mentor

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 16 | Mentor call booked (the link is sent separately) | **Owner to confirm** | Required; missing it means disqualification. |
| 17 | Mentor call attended | **Owner to confirm** | Required. Bring the compliance audit and the deployment plan. |

## Order of work

1. Book the mentor call (16) as soon as the link arrives.
2. Share the repository (9) after the history check (11).
3. ~~Decide on PR #3 (4)~~ done. Review and merge the `mcp-deployability` pull request (3).
4. Choose a provider and host. Set the spending limit. Deploy (1, 2, 8).
5. Run the external tests (5, 6, 7). Update the README (12).
6. Record the demo against the public URL (14). Finish the slides (13).
7. Submit the Google Form (15). Attend the mentor call (17).
