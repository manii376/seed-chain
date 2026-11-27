"""Container entry point: make the data volume writable, drop root, then start the server.

The image runs as UID 10001. Platforms such as Railway mount volumes owned by root and, to make
them usable, start the container as root (RAILWAY_RUN_UID=0). In that case only, this module:

1. checks that /data is a real directory (never a symlink, never created elsewhere);
2. gives /data itself, and the SQLite files directly inside it, to 10001:10001 (no recursion,
   symlinks are never followed, nothing outside /data is touched);
3. drops to 10001:10001 permanently and confirms root cannot be regained;
4. starts the server in this same process (PID 1 keeps receiving SIGTERM).

Started as any other user (plain `docker run`, local development), it changes nothing.
Paths and IDs are constants: no environment variable chooses what gets chowned.
"""

from __future__ import annotations

import os
import stat
import sys

DATA_DIR = "/data"
APP_UID = APP_GID = 10001
DB_FILES = ("seed_chain.db", "seed_chain.db-wal", "seed_chain.db-shm", "seed_chain.db-journal")


class StartupError(Exception):
    pass


def prepare_data_dir(data_dir: str = DATA_DIR, uid: int = APP_UID, gid: int = APP_GID) -> None:
    """As root: hand `data_dir` and its SQLite files to uid:gid. Raises StartupError if unsafe."""
    try:
        st = os.lstat(data_dir)
    except FileNotFoundError:
        raise StartupError(f"{data_dir} does not exist; mount the volume there") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StartupError(f"{data_dir} must be a real directory (not a symlink or file)")
    fd = os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:  # operate on the opened directory, so a swap after the check cannot redirect us
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o750)
        for name in DB_FILES:
            try:
                f = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            # only plain, singly linked files: a symlink or a hard link could hand over another file
            if stat.S_ISREG(f.st_mode) and f.st_nlink == 1:
                os.chown(name, uid, gid, dir_fd=fd, follow_symlinks=False)
    except OSError as e:
        raise StartupError(f"cannot give {data_dir} to {uid}:{gid}: {e.strerror}") from None
    finally:
        os.close(fd)


def drop_privileges(uid: int = APP_UID, gid: int = APP_GID) -> None:
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if (os.getuid(), os.geteuid(), os.getgid(), os.getegid()) != (uid, uid, gid, gid):
        raise StartupError("privilege drop did not take effect")
    try:
        os.setuid(0)
    except PermissionError:
        return
    raise StartupError("root could be regained after dropping privileges")


def init(data_dir: str = DATA_DIR, uid: int = APP_UID, gid: int = APP_GID) -> None:
    """Root: prepare `data_dir` and drop to uid:gid. Anyone else (or Windows): do nothing."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    prepare_data_dir(data_dir, uid, gid)
    drop_privileges(uid, gid)
    if not os.access(data_dir, os.W_OK | os.X_OK):
        raise StartupError(f"{data_dir} is still not writable by {uid}:{gid}")


def main() -> None:
    try:
        init()
    except StartupError as e:
        print(f"seed-chain: startup refused: {e}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    from seed_chain.server import main as serve

    serve()


if __name__ == "__main__":
    main()
