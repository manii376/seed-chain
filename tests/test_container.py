"""Static checks of the container recipe and dependency pins; an optional real `docker build`."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def instructions():
    """Dockerfile instructions as (KEYWORD, arguments), continuations joined, comments dropped."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [
        (kw.upper(), rest.strip())
        for kw, _, rest in (ln.strip().partition(" ") for ln in joined.splitlines() if ln.strip())
    ]


def env_vars():
    out = {}
    for kw, args in instructions():
        if kw == "ENV":
            out.update(re.findall(r"(\w+)=(\S+)", args))
    return out


def lock_pins():
    pins = {}
    for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            m = re.match(r"([A-Za-z0-9_.\-]+)==([^\s;]+)", line)
            assert m, f"unpinned lock line: {line!r}"
            pins[re.sub(r"[-_.]+", "-", m[1]).lower()] = m[2]
    return pins


def test_base_image_is_pinned_by_digest():
    froms = [a for k, a in instructions() if k == "FROM"]
    assert len(froms) == 1
    assert re.fullmatch(r"python:3\.12[\w.\-]*@sha256:[0-9a-f]{64}", froms[0]), froms[0]


def test_runs_as_non_root_without_volume_and_with_exec_form_cmd():
    ins = instructions()
    users = [a for k, a in ins if k == "USER"]
    assert users and users[-1].split(":")[0] == "10001"
    assert not any(k == "VOLUME" for k, _ in ins)
    cmds = [a for k, a in ins if k == "CMD"]
    assert len(cmds) == 1 and json.loads(cmds[0]) == ["python", "-m", "seed_chain.entrypoint"]
    assert not any(k == "ENTRYPOINT" for k, _ in ins)
    assert any(k == "RUN" and "useradd --uid 10001" in a for k, a in ins)
    copies = [a for k, a in ins if k == "COPY"]
    assert copies == ["requirements.lock ./", "seed_chain/ ./seed_chain/", "prompts/ ./prompts/"]


def test_environment_defaults_for_http_and_no_secrets():
    env = env_vars()
    assert env["SEED_HOST"] == "0.0.0.0"  # noqa: S104 - the container must accept outside traffic
    assert env["SEED_TRANSPORT"] == "streamable-http" and env["PORT"] == "8000"
    assert env["SEED_DB_PATH"].startswith("/data/")
    secret = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL", re.IGNORECASE)
    assert not [k for k in env if secret.search(k)]
    args = [a for k, a in instructions() if k == "ARG"]
    assert not [a for a in args if secret.search(a)]


def test_dockerignore_is_an_allowlist():
    lines = [
        ln.strip()
        for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert lines[0] == "*"
    assert {ln for ln in lines if ln.startswith("!")} == {"!requirements.lock", "!seed_chain",
                                                          "!prompts"}  # fmt: skip


def test_lock_pins_mcp_and_every_runtime_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    deps = project["dependencies"]
    assert "mcp==2.3.0" in deps
    pins = lock_pins()
    assert pins["mcp"] == "2.3.0"
    for dep in deps:
        name = re.sub(r"[-_.]+", "-", re.match(r"[A-Za-z0-9_.\-]+", dep)[0]).lower()
        assert name in pins, f"{name} is a runtime dependency but not in requirements.lock"
    assert "pytest" not in pins and "ruff" not in pins  # dev tools stay out of the image


def _docker_ready():
    if os.environ.get("SEED_TEST_DOCKER") != "1" or not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ready(), reason="set SEED_TEST_DOCKER=1 with a running Docker")
def test_docker_build_and_image_contents():
    tag = "seed-chain:pytest"
    subprocess.run(["docker", "build", "-t", tag, str(ROOT)], check=True, timeout=900)

    def run(*cmd):
        out = subprocess.run(["docker", "run", "--rm", "--entrypoint", cmd[0], tag, *cmd[1:]],
                             capture_output=True, text=True, timeout=120, check=True)  # fmt: skip
        return out.stdout.strip()

    assert run("id", "-u") == "10001"
    assert set(run("ls", "-A", "/app").split()) == {"requirements.lock", "seed_chain", "prompts"}
    assert run("python", "-c", "import mcp, seed_chain.server; print('ok')") == "ok"
