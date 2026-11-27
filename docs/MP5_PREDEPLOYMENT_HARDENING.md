# MP5: pre-deployment hardening for Railway

Date: 2026-11-28. Branch `railway-volume-hardening`. PR #6, open and **not merged**.

**Nothing was deployed or purchased.** No account or key was created, no real model was called,
and `.env`, `.codex/`, `.claude/settings.json` and `results/` were not touched.

Evidence labels:

- **[L]** tested locally (Windows, project venv);
- **[CI]** tested in GitHub Actions (ubuntu-latest);
- **[VD]** taken from vendor documentation (Railway docs, read 2026-11-28);
- **[NR]** not yet tested on Railway.

## 1. PR #5 status

- Before merging, I re-checked PR #5. It was still docs-only (`docs/PR4_FINAL_REVIEW.md`), with
  CI green and no conflicts.
- One accuracy issue from the MP4 audit was fixed on the PR branch before merging (`c022cac`): the
  "body limit also covers chunked bodies" claim is now labelled as coming from the security
  auditor's reading of the SDK source, not from a test.
- CI was green again on `c022cac`.
- Merged with a normal merge commit, using `--match-head-commit`. No force-push and no squash.

## 2. Merge commit

- `ccec6c6`, with parents `6fd91d9` and `c022cac`.
- Local `main` was fast-forwarded to `origin/main`.

## 3. Volume permission architecture

The problem: Railway mounts volumes owned by `root` **[VD]**, and its documented fix for non-root
images is `RAILWAY_RUN_UID=0`, which starts the container as root **[VD]**. The image runs as
UID 10001.

The design (`seed_chain/entrypoint.py`, image `CMD ["python", "-m", "seed_chain.entrypoint"]`):

| Started as | What happens |
|---|---|
| UID 10001 (image default; plain `docker run`; local) | Nothing changes; the server starts |
| root (Railway with `RAILWAY_RUN_UID=0`, or `docker run --user 0`) | The four steps below run, then the server starts in the same process (PID 1 keeps getting SIGTERM) |

The root steps:

1. **Check.** `lstat("/data")` must be a real directory. A symlink, a file or a missing path stops
   startup; the directory is never created somewhere else.
2. **Repair.** The directory is opened with `O_DIRECTORY | O_NOFOLLOW`, so a swap after the check
   cannot redirect it. Then:
   - `fchown(10001:10001)` and `fchmod(0750)`: no 777, nothing world-writable;
   - `chown` of the four SQLite names only (`seed_chain.db`, `-wal`, `-shm`, `-journal`), relative
     to that fd, without following symlinks, and only if each is a regular file with a single
     link;
   - no recursion, and nothing outside `/data` is touched.
3. **Drop.** `setgroups([])`, `setgid(10001)`, `setuid(10001)`. It then verifies that real and
   effective IDs are all 10001 and that `setuid(0)` fails.
4. **Confirm.** `/data` must be writable and searchable by 10001.

Any failure prints `seed-chain: startup refused: <reason>` and exits 1. Paths and IDs are
constants: no environment variable chooses what is changed, and no shell is involved.

## 4. Does the application run as non-root?

**Yes, in every tested mode.**

- **Image default [CI]:** `id -u` returns 10001.
- **Started as root on a root-owned volume [CI]:** PID 1's `/proc/1/status` shows
  `Uid: 10001 10001 10001 10001`, `Gid: 10001 10001 10001 10001` and `Groups:` empty, while the
  server is serving MCP.
- **Entrypoint tests run as root [CI]:** the process reports uid, euid, gid and egid all 10001,
  with no supplementary groups.

## 5. Root-owned volume tests

**`tests/test_entrypoint.py`** **[CI]**, enabled in CI with `SEED_TEST_ROOT=1`:

- The entry point runs in a root subprocess through `sudo` against real root-owned directories.
  pytest itself never changes identity.
- Locally on Windows these 5 tests are skipped **[L]**.

| Test | Checks |
|---|---|
| root-owned volume repaired | `/data` goes from 0:0 to 10001:10001 with mode 750; the app runs as 10001; SQLite (WAL) creates and writes a database |
| existing database preserved | A root-owned database with a row survives; the old row is still readable, a new row is written, and the file is now 10001 |
| symlinked or missing data dir | Refused with exit 1; the symlink target stays root-owned; a missing directory is not created |
| ownership cannot be repaired | Directory made immutable (`chattr +i`): exit 1, "cannot give", still 0:0 (ran in CI; not skipped) |
| nothing outside `/data` touched | The parent directory, a file outside, a symlink target, a hard-link target, a subdirectory, a nested file and a non-SQLite file all keep their owners |
| no root (any OS) | `init` changes nothing **[L][CI]** |

**Container job** **[CI]** (`.github/workflows/ci.yml`): the real image runs with `--user 0` on a
root-owned host bind mount.

- The volume ends up `10001:10001 750`, `seed_chain.db` is owned by 10001, and a host file next to
  the volume stays root-owned.
- A completed job survives `docker restart`, and `docker stop` exits 0.
- **Negative case:** the default user (10001) on a root-owned volume exits 1 with "mount a writable
  volume there".
- The original Docker named-volume path (non-root, restart persistence, graceful stop) still
  passes: local Docker behaviour is unchanged.

## 6. SQLite preservation tests

- An existing root-owned database is preserved and becomes writable **[CI]** (section 5).
- A completed job survives a container restart, both on a Docker named volume and on a root-owned
  bind mount started as root **[CI]**.
- The existing store tests (migration, recovery, quota across restarts) are unchanged and pass
  **[L][CI]**.

## 7. Railway configuration

Documented in `docs/MCP_DEPLOYMENT_PLAN.md` §13 **[VD]**, not deployed **[NR]**.

- **No `railway.json` or `railway.toml`:** Railway marks config-as-code as deprecated, with legacy
  support until 2027-01-01. Service settings are listed for the dashboard instead.
- **Build:** the Dockerfile, which Railway always uses when present.
- **Port:** Railway injects `PORT`, and the server reads it.
- **HTTPS:** a generated Railway domain with an automatic certificate.
- **Volume:** one, at `/data`.
- **Replicas:** 1. Railway does not allow replicas with a volume.
- **Restart policy:** on failure.
- **Healthcheck:** `/healthz`. Railway calls it only at deploy time, with a 300 s default timeout,
  from host `healthcheck.railway.app`, which the server accepts because it binds `0.0.0.0`.
- **Deploys:** expect a short downtime per deploy, because Railway never runs two deployments on
  one volume.
- **Variables:**
  - `RAILWAY_RUN_UID=0`;
  - `SEED_PROVIDER`, `SEED_BASE_URL` (https only), `SEED_API_KEY` (a secret, with a provider hard
    limit), `SEED_MODEL`, `SEED_JSON_MODE`, `SEED_CONCURRENCY`, `SEED_JOB_TIMEOUT_S`;
  - `SEED_MAX_JOBS_PER_DAY=100`;
  - `SEED_SEARCH`/`SEED_SEARCH_URL` only if SearXNG exists.

  The image sets the transport, host and database path. There is no authentication, and no key is
  in source control.

## 8. Documentation corrections

| File | Change |
|---|---|
| `docs/SEED_HACKATHON_COMPLIANCE.md` | The four stale statements fixed: transport is now stateless with JSON responses (not "stateful sessions, SSE"); the body limit is `SEED_MAX_REQUEST_BYTES` = 256 KB with HTTP 413 (not "SDK 4 MB"); interrupted jobs have status `interrupted` (not "marked `failed`"); search results are stored and linked, mock-tested (not "not stored, no test"). Plus a dated update note and the SQLite row. |
| `docs/MCP_DEPLOYMENT_PLAN.md` | New §13 for Railway; entry point in the architecture; image-default database path, replacing `seed_chain_public.db`, which the entry point would not repair; interrupted wording; SearXNG test status; root-owned volume handling |
| `docs/security-model.md` | Why there is no authentication; why the provider key stays private; that no spending limit is configured yet; the container user, volume ownership and privilege drop |
| `README.md` | Entry point; root-owned volumes and `RAILWAY_RUN_UID=0`; "not run on Railway yet" |
| `docs/MP4_DEPLOYMENT_READINESS_AUDIT.md` | Now committed (previously untracked) |

## 9. Security findings (this change)

- **Fixed during this phase:** the first version would chown `seed_chain.db` even if it was a hard
  link to another file on the same filesystem, which would hand that file to 10001. It now changes
  only regular, singly linked files. A test covers this (`d63890f`) **[CI]**.
- **Kept:** the server never runs as root, and root is dropped before any network listener or
  model call exists. No `chmod 777`, no recursion, no symlink following, no environment-controlled
  paths, no shell.
- **Residual [NR]:** whether Railway's root start grants `CAP_CHOWN`, `CAP_SETUID` and
  `CAP_SETGID` is unverified. Without them, startup is refused with a clear message: it fails
  closed, never running as root.
- **Residual:** a custom `SEED_DB_PATH` file name inside `/data` is not repaired if root-owned. A
  fresh volume avoids this, and the docs say to leave `SEED_DB_PATH` unset.
- **Unchanged decisions:**
  - a global cap of 100 jobs per day, with the existing quota message;
  - no authentication, and no IP or country blocking;
  - a per-job budget of 300 calls;
  - a 256 KB request body limit;
  - a provider-side hard spending limit required before deployment. None is configured, and none
    is claimed.

## 10. Test results

| Where | Commit | Result |
|---|---|---|
| Local **[L]** | `4277c09` | `pytest -q`: 434 passed, 7 skipped (5 root tests: no sudo on Windows; Docker build; 0.0.0.0 bind). `ruff check .`: all checks passed. `ruff format --check .`: 58 files already formatted. |
| CI **[CI]** | `4277c09` (run 46060391539) | `test`: Ruff clean; 423 passed, 1 skipped (Docker build only, so all root tests ran); HTTP suite 17 passed. `container`: build, smoke test, non-root check, named-volume restart, graceful stop (exit 0), Railway-style root start (all IDs 10001), restart persistence on the root-owned mount, and the non-root negative case (exit 1) all passed. |
| Local Docker | — | Not run: the Docker daemon is not available on this machine. CI covers it. |

## 11. Remaining deployment blockers

1. A hosted model provider with a dedicated key and a **hard spending limit** (recommended:
   OpenRouter with a per-key credit limit). Not created.
2. A Railway account and service with the §13 settings (Hobby plan, volume at `/data`, one
   replica). Not created **[NR]**.
3. On first deploy: confirm the root start repairs `/data` on Railway, then run
   `scripts/mcp_smoke.py https://<domain>/mcp` from an outside network **[NR]**.
4. One approved real-model job through the MCP server, to set `SEED_JOB_TIMEOUT_S` and
   `SEED_CONCURRENCY`. Not run.
5. Share the repository with `tech@seedglobaleducation.com`. Not done.
6. Optional: a real SearXNG instance, if web sources are needed.

## 12. Branch and pull request

- Branch `railway-volume-hardening`: `7430696` (entry point, tests, CI), `d63890f` (hard-link
  fix), `4277c09` (docs), plus the commit that adds this report.
- PR #6 (https://github.com/manii376/seed-chain/pull/6): **open, not merged.**
