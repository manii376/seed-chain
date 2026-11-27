"""The container entry point against real root-owned directories (Railway mounts volumes as root).

The root tests need Linux and passwordless sudo (GitHub's ubuntu runners have it) and run only
with SEED_TEST_ROOT=1. Each case runs the entry point in a root subprocess, so pytest itself never
changes identity. The no-root test runs everywhere.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from seed_chain import entrypoint

ROOT = Path(__file__).resolve().parents[1]
UID = 10001


def _root_ready():
    if (
        os.environ.get("SEED_TEST_ROOT") != "1"
        or sys.platform != "linux"
        or not shutil.which("sudo")
    ):
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


needs_root = pytest.mark.skipif(not _root_ready(), reason="set SEED_TEST_ROOT=1 on Linux with sudo")


def sudo(*cmd):
    return subprocess.run(["sudo", "-n", *cmd], capture_output=True, text=True, check=True).stdout


def run_as_root(code):
    """Run `code` as root with the repo importable; return (exit code, parsed JSON stdout, stderr)."""
    script = textwrap.dedent(code)
    out = subprocess.run(["sudo", "-n", "env", f"PYTHONPATH={ROOT}", sys.executable, "-c", script],
                         capture_output=True, text=True, timeout=60)  # fmt: skip
    data = json.loads(out.stdout) if out.stdout.strip() else None
    return out.returncode, data, out.stderr


def owner(path):
    return tuple(int(x) for x in sudo("stat", "-c", "%u %g", str(path)).split())


@pytest.fixture
def base():
    """A world-traversable scratch dir (10001 must reach the data dir) removed as root after."""
    d = Path(tempfile.mkdtemp(prefix="seed-entry-", dir="/tmp"))
    d.chmod(0o755)
    yield d
    subprocess.run(["sudo", "-n", "chattr", "-R", "-i", str(d)], capture_output=True)
    sudo("rm", "-rf", str(d))


def root_dir(path):
    sudo("mkdir", "-p", str(path))
    sudo("chown", "root:root", str(path))
    sudo("chmod", "755", str(path))


INIT_AND_USE_DB = """
    import json, os, sqlite3, sys
    from seed_chain.entrypoint import init, StartupError
    data = {data!r}
    try:
        init(data)
    except StartupError as e:
        print(e, file=sys.stderr); sys.exit(1)
    db = sqlite3.connect(os.path.join(data, "seed_chain.db"))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('written by the app')")
    db.commit()
    rows = [r[0] for r in db.execute("SELECT v FROM t ORDER BY rowid")]
    print(json.dumps({{"ids": [os.getuid(), os.geteuid(), os.getgid(), os.getegid()],
                      "groups": os.getgroups(), "rows": rows}}))
"""


@needs_root
def test_root_owned_volume_is_repaired_and_the_app_runs_unprivileged(base):
    data = base / "data"
    root_dir(data)
    assert owner(data) == (0, 0)
    code, out, err = run_as_root(INIT_AND_USE_DB.format(data=str(data)))
    assert code == 0, err
    assert out["ids"] == [UID] * 4 and out["groups"] == []
    assert out["rows"] == ["written by the app"]
    assert owner(data) == (UID, UID)
    assert sudo("stat", "-c", "%a", str(data)).strip() == "750"  # not world-writable
    assert owner(data / "seed_chain.db") == (UID, UID)


@needs_root
def test_existing_root_owned_database_is_preserved_and_writable(base):
    data = base / "data"
    root_dir(data)
    run_as_root(f"""
        import sqlite3
        db = sqlite3.connect({str(data / "seed_chain.db")!r})
        db.execute("CREATE TABLE t (v TEXT)"); db.execute("INSERT INTO t VALUES ('old job')")
        db.commit()
    """)
    assert owner(data / "seed_chain.db") == (0, 0)
    code, out, err = run_as_root(INIT_AND_USE_DB.format(data=str(data)))
    assert code == 0, err
    assert out["rows"] == ["old job", "written by the app"]
    assert owner(data / "seed_chain.db") == (UID, UID)


@needs_root
def test_symlinked_or_missing_data_dir_is_refused(base):
    real = base / "elsewhere"
    root_dir(real)
    sudo("ln", "-s", str(real), str(base / "data"))
    code, out, err = run_as_root(INIT_AND_USE_DB.format(data=str(base / "data")))
    assert code == 1 and "real directory" in err and out is None
    assert owner(real) == (0, 0)  # the symlink target was never chowned
    code, _, err = run_as_root(INIT_AND_USE_DB.format(data=str(base / "missing")))
    assert code == 1 and "does not exist" in err
    assert not (base / "missing").exists()


@needs_root
def test_startup_fails_safely_when_ownership_cannot_be_repaired(base):
    data = base / "data"
    root_dir(data)
    if subprocess.run(["sudo", "-n", "chattr", "+i", str(data)], capture_output=True).returncode:
        pytest.skip("this filesystem does not support the immutable flag")
    code, out, err = run_as_root(INIT_AND_USE_DB.format(data=str(data)))
    assert code == 1 and "cannot give" in err and out is None
    assert owner(data) == (0, 0)


@needs_root
def test_nothing_outside_data_and_no_symlink_target_is_touched(base):
    data = base / "data"
    root_dir(data)
    root_dir(data / "sub")
    sudo("touch", str(base / "outside.txt"), str(data / "sub" / "nested.txt"),
         str(data / "other.txt"))  # fmt: skip
    sudo("ln", "-s", str(base / "outside.txt"), str(data / "seed_chain.db-wal"))
    sudo("touch", str(base / "linked.txt"))
    sudo("ln", str(base / "linked.txt"), str(data / "seed_chain.db"))  # hard link
    run_as_root(f"""
        from seed_chain.entrypoint import prepare_data_dir
        prepare_data_dir({str(data)!r})
    """)
    assert owner(data) == (UID, UID)
    for untouched in (base / "outside.txt", base / "linked.txt", data / "sub", data / "sub" / "nested.txt",
                      data / "other.txt"):  # fmt: skip
        assert owner(untouched) == (0, 0), untouched
    assert owner(base) != (UID, UID)


def test_without_root_init_changes_nothing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(entrypoint, "prepare_data_dir", lambda *a: calls.append(a))
    monkeypatch.setattr(entrypoint, "drop_privileges", lambda *a: calls.append(a))
    if hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
    entrypoint.init(str(tmp_path))
    assert calls == []
