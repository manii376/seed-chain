"""Preregistration manifest: schema and the primary-run gate (MP11 N12).

No benchmark items, references or rubric are created here. This module only checks that the
materials a primary run uses were frozen in Git before the run, and that the run is configured
exactly as declared.

Commit relationship (no self-referencing hash):
- `materials_commit` (recorded in the manifest): the commit that contains the benchmark,
  reference answers (if any), scoring rubric and evaluation protocol exactly as hashed.
- manifest commit (derived, never recorded in the manifest itself): the last commit that
  changed the manifest file. `materials_commit` must be a strict ancestor of it.
- run commit: the HEAD the primary run executes; the manifest commit must be an ancestor of it.
The result records all three plus the manifest's own sha256.

Manifest (JSON):
{
  "schema_version": "preregistration-v1",
  "benchmark_version": "<name or version>",
  "preregistered_at_utc": "<ISO 8601, UTC offset 0>",
  "materials_commit": "<full commit hash>",
  "files": {
    "benchmark":           {"path": "<repo-relative>", "sha256": "<hex>"},
    "scoring_rubric":      {"path": "...", "sha256": "..."},
    "evaluation_protocol": {"path": "...", "sha256": "..."},
    "reference_answers":   {"path": "...", "sha256": "..."}          (optional)
  },
  "arm_definitions": {"baseline": "...", "team": "...", "equal_budget": "..."},
  "primary_metrics": ["..."],
  "pairwise_judging_protocol": "...",
  "exclusion_and_failure_rules": ["..."],
  "model_provider_config": {...},
  "token_budget_tolerance": 0.05,
  "statistical_analysis": "...",
  "run_settings": {...}   (exactly what `seed-chain-eval --mode primary --print-run-settings` prints)
}
File hashes are sha256 of the committed Git blob, so line-ending conversion in a checkout
cannot change them.
"""

from __future__ import annotations

import hashlib
import json
import subprocess  # noqa: S404 - git only, fixed argument lists
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "preregistration-v1"
REQUIRED: dict[str, type | tuple[type, ...]] = {
    "schema_version": str,
    "benchmark_version": str,
    "preregistered_at_utc": str,
    "materials_commit": str,
    "files": dict,
    "arm_definitions": dict,
    "primary_metrics": list,
    "pairwise_judging_protocol": str,
    "exclusion_and_failure_rules": list,
    "model_provider_config": dict,
    "token_budget_tolerance": (int, float),
    "statistical_analysis": str,
    "run_settings": dict,
}
REQUIRED_FILES = ("benchmark", "scoring_rubric", "evaluation_protocol")
OPTIONAL_FILES = ("reference_answers",)
RUN_SETTING_KEYS = ("arms", "judge", "search", "seed", "protocol", "versions", "identity_policy",
                    "equal_budget", "prompt_versions", "workload")  # fmt: skip
CODE_PATHS = ("seed_chain", "prompts")  # must be committed: the run commit describes the code


class PreregistrationError(SystemExit):
    pass


def run_settings(metadata: dict[str, Any]) -> dict[str, Any]:
    """Every result-affecting setting of a run (no timestamps or commits)."""
    out = {k: metadata.get(k) for k in RUN_SETTING_KEYS}
    out["benchmark"] = {k: (metadata.get("benchmark") or {}).get(k) for k in ("sha256", "items")}
    return json.loads(json.dumps(out))  # plain JSON types, comparable with a parsed manifest


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=root,
            capture_output=True,
            timeout=30,
            check=False,  # noqa: S607
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise PreregistrationError(f"preregistration: git unavailable ({e})") from e


def _ok(root: Path, *args: str) -> bool:
    return _git(root, *args).returncode == 0


def _out(root: Path, *args: str) -> str:
    r = _git(root, *args)
    return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else ""


def _fail(msg: str) -> PreregistrationError:
    return PreregistrationError(f"primary mode refused: {msg}")


def _rel(root: Path, p: Path) -> str:
    try:
        return (root / p).resolve().relative_to(root.resolve()).as_posix()
    except ValueError as e:
        raise _fail(f"{p} is outside the repository") from e


def _committed_clean(root: Path, rel: str) -> None:
    if not _ok(root, "ls-files", "--error-unmatch", "--", rel):
        raise _fail(f"{rel} is not committed to Git")
    if _out(root, "status", "--porcelain", "--", rel):
        raise _fail(f"{rel} has uncommitted changes")


def _blob_sha(root: Path, commit: str, rel: str) -> str | None:
    r = _git(root, "show", f"{commit}:{rel}")
    return hashlib.sha256(r.stdout).hexdigest() if r.returncode == 0 else None


def check_schema(m: Any) -> None:
    if not isinstance(m, dict):
        raise _fail("manifest is not a JSON object")
    for k, t in REQUIRED.items():
        v = m.get(k)
        if not isinstance(v, t) or isinstance(v, bool) or v in ("", [], {}):
            raise _fail(f"manifest field {k!r} is missing, empty or not {t}")
    if m["schema_version"] != SCHEMA_VERSION:
        raise _fail(f"schema_version must be {SCHEMA_VERSION!r}")
    try:
        ts = datetime.fromisoformat(m["preregistered_at_utc"].replace("Z", "+00:00"))
    except ValueError as e:
        raise _fail("preregistered_at_utc is not an ISO 8601 timestamp") from e
    if ts.utcoffset() is None or ts.utcoffset().total_seconds() != 0:
        raise _fail("preregistered_at_utc must be in UTC")
    for k in (*REQUIRED_FILES, *[f for f in OPTIONAL_FILES if f in m["files"]]):
        f = m["files"].get(k)
        if not (isinstance(f, dict) and isinstance(f.get("path"), str) and f["path"]
                and isinstance(f.get("sha256"), str) and len(f["sha256"]) == 64):  # fmt: skip
            raise _fail(f"files.{k} needs a path and a 64-hex sha256")


def verify(
    manifest_path: Path,
    benchmark_path: Path,
    benchmark_version: str,
    settings: dict[str, Any],
    root: Path,
) -> dict[str, Any]:
    """Every primary-run check; raises PreregistrationError (a SystemExit) naming the first
    that fails. Returns the record stored in the result's metadata."""
    if not manifest_path.is_file():
        raise _fail(f"manifest {manifest_path} does not exist")
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise _fail(f"manifest {manifest_path} is not valid JSON ({e})") from e
    check_schema(m)
    if not _ok(root, "rev-parse", "--git-dir"):
        raise _fail("not a Git repository")
    head = _out(root, "rev-parse", "HEAD")
    mrel = _rel(root, manifest_path)
    _committed_clean(root, mrel)
    manifest_commit = _out(root, "log", "-1", "--format=%H", "--", mrel)
    materials = _out(
        root, "rev-parse", "--verify", "--quiet", f"{m['materials_commit']}^{{commit}}"
    )
    if not materials:
        raise _fail(f"materials_commit {m['materials_commit']!r} is not in this repository")
    if materials == manifest_commit or not _ok(
        root, "merge-base", "--is-ancestor", materials, manifest_commit
    ):
        raise _fail("materials_commit must be a strict ancestor of the commit adding the manifest")
    if not _ok(root, "merge-base", "--is-ancestor", manifest_commit, head):
        raise _fail("the manifest commit is not an ancestor of the run commit")
    for p in CODE_PATHS:
        if _out(root, "status", "--porcelain", "--untracked-files=no", "--", p):
            raise _fail(
                f"uncommitted changes under {p}/: the run commit would not describe the code"
            )
    files = {}
    for k in (*REQUIRED_FILES, *[f for f in OPTIONAL_FILES if f in m["files"]]):
        f = m["files"][k]
        rel = _rel(root, Path(f["path"]))
        if not (root / rel).is_file():
            raise _fail(f"files.{k}: {rel} does not exist")
        _committed_clean(root, rel)
        if _blob_sha(root, materials, rel) != f["sha256"]:
            raise _fail(f"files.{k}: {rel} at materials_commit does not match the manifest hash")
        if _blob_sha(root, "HEAD", rel) != f["sha256"]:
            raise _fail(f"files.{k}: {rel} changed after preregistration (hash mismatch)")
        files[k] = {"path": rel, "sha256": f["sha256"]}
    if files["benchmark"]["path"] != _rel(root, benchmark_path):
        raise _fail(f"--prompts {benchmark_path} is not the preregistered benchmark "
                    f"{files['benchmark']['path']}")  # fmt: skip
    if m["benchmark_version"] != benchmark_version:
        raise _fail(f"--benchmark-version {benchmark_version!r} differs from the manifest's "
                    f"{m['benchmark_version']!r}")  # fmt: skip
    tol = (settings.get("equal_budget") or {}).get("tolerance")
    if m["token_budget_tolerance"] != tol:
        raise _fail(f"token_budget_tolerance {m['token_budget_tolerance']} differs from the "
                    f"run's {tol}")  # fmt: skip
    if m["run_settings"] != settings:
        diff = sorted(k for k in set(m["run_settings"]) | set(settings)
                      if m["run_settings"].get(k) != settings.get(k))  # fmt: skip
        raise _fail(f"result-affecting settings differ from the preregistered run_settings: {diff}")
    return {
        "schema_version": SCHEMA_VERSION,
        "manifest_path": mrel,
        "manifest_sha256": _blob_sha(root, "HEAD", mrel),
        "manifest_commit": manifest_commit,
        "materials_commit": materials,
        "run_commit": head,
        "benchmark_version": m["benchmark_version"],
        "preregistered_at_utc": m["preregistered_at_utc"],
        "files": files,
        "relationship": "materials_commit (materials frozen) is a strict ancestor of "
        "manifest_commit (last change to the manifest), which is an ancestor of run_commit",
    }
