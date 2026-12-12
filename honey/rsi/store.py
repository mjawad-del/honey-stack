"""Tiny persistence layer: append-only JSONL, atomic JSON, a lock, and git commits of ~/.honey."""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
import json
import os
import time

from honey import paths


WINDOWS = os.name == "nt"
RETRIES = 40


def ensure_dir(p: str) -> str:
    os.makedirs(p, exist_ok=True)
    return p


def replace(src: str, dst: str, *, dir_fd=None) -> None:
    """os.replace, retried briefly: Windows refuses to replace a file another process has open."""
    for attempt in range(RETRIES):
        try:
            if dir_fd is None:
                os.replace(src, dst)
            else:
                os.replace(src, dst, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return
        except PermissionError:
            if not WINDOWS or attempt == RETRIES - 1:
                raise
            time.sleep(0.025)


def _open_read(file: str):
    """open() for reading, retried briefly: Windows refuses to open a file while another process replaces it."""
    for attempt in range(RETRIES):
        try:
            return open(file, encoding="utf-8")
        except PermissionError:
            if not WINDOWS or attempt == RETRIES - 1:
                raise
            time.sleep(0.025)


def append_jsonl(file: str, obj: dict) -> None:
    ensure_dir(os.path.dirname(file))
    line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)  # single write with O_APPEND: safe across concurrent hooks
    finally:
        os.close(fd)


def read_jsonl(file: str) -> list:
    out = []
    try:
        with _open_read(file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue  # tolerate a torn line rather than lose the file
    except FileNotFoundError:
        pass
    return out


def _mkstemp(directory: str, dir_fd=None):
    """tempfile.mkstemp without importing tempfile (which pulls shutil, lzma and zstd into every hook)."""
    for attempt in range(100):
        tmp = os.path.join(directory, f".tmp-{os.getpid()}-{time.time_ns()}-{attempt}")
        try:
            return os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600, dir_fd=dir_fd), tmp
        except FileExistsError:
            continue
    raise FileExistsError(f"no unique temp name in {directory}")


def write_json(file: str, obj, sort=False, *, create_only=False, dir_fd=None) -> None:
    directory = os.path.dirname(file)
    if dir_fd is None:
        ensure_dir(directory)
    fd, tmp = _mkstemp(directory, dir_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=sort)
            f.write("\n")
        if not create_only:
            replace(tmp, file, dir_fd=dir_fd)
        elif WINDOWS:
            os.rename(tmp, file)  # Windows rename refuses an existing destination.
        else:
            os.link(tmp, file, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.unlink(tmp, dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)
        raise


def write_jsonl(file: str, rows: list) -> None:
    ensure_dir(os.path.dirname(file))
    fd, tmp = _mkstemp(os.path.dirname(file))
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")
    replace(tmp, file)


def read_json(file: str, default=None):
    try:
        with _open_read(file) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def write_text(file: str, text: str) -> None:
    ensure_dir(os.path.dirname(file))
    fd, tmp = _mkstemp(os.path.dirname(file))
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    replace(tmp, file)


@contextlib.contextmanager
def session_lock(file):
    """Serialize each session's read/modify/write without blocking other sessions."""
    from honey import filelock
    ensure_dir(os.path.dirname(file))
    with filelock.exclusive(file + '.lock'):
        yield


@contextlib.contextmanager
def lock(blocking=True, timeout=None):
    """Exclusive lock on ~/.honey/.lock. Yields False if non-blocking (or `timeout` seconds pass) while held."""
    from honey import filelock
    ensure_dir(paths.home())
    fd = os.open(paths.path(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        if blocking and deadline is None:
            filelock.lock(fd)
        else:
            while not filelock.try_lock(fd):
                if deadline is None or time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            filelock.unlock(fd)
    finally:
        os.close(fd)


_job = ContextVar("rsi_job", default=None)


@contextlib.contextmanager
def job_lock(blocking=True):
    """One owner of queue and remote effects, allowing short ledger writes during I/O.

    A competing detached job skips the pass. Interactive work reports contention
    instead of waiting for a provider. Both OS locks are released on a crash.
    """
    from honey import filelock
    if _job.get() is not None:
        if blocking:
            raise SystemExit("RSI job in progress. Retry after it finishes.")
        yield False
        return
    with contextlib.ExitStack() as local:
        if not local.enter_context(lock(blocking=blocking)):
            yield False
            return
        ensure_dir(paths.path("state"))
        fd = os.open(paths.path("state", "job.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if not filelock.try_lock(fd):
                local.close()
                if blocking:
                    raise SystemExit("RSI job in progress. Retry after it finishes.")
                yield False
                return
            token = _job.set(local)
            try:
                yield True
            finally:
                _job.reset(token)
                filelock.unlock(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def unlocked():
    """Drop only the ledger lock, never the job claim. Recheck inputs on return."""
    local = _job.get()
    if local is None:
        yield
        return
    local.close()
    token = _job.set(None)
    try:
        yield
    finally:
        _job.reset(token)
        local.enter_context(lock())


GITIGNORE = "events/\nstate/\ndigests/\ncache/\nlogs/\nbackups/\n.lock\n.tmp-*\n"


def git_commit(message: str) -> bool:
    """Commit ~/.honey (RSI's own data repo; never a user repo). Returns True if a commit was made."""
    h = paths.home()
    ensure_dir(h)

    def git(*args):
        import subprocess
        return subprocess.run(["git", "-C", h, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)

    if not os.path.isdir(os.path.join(h, ".git")):
        git("init", "-q")
        git("config", "user.name", "honey-rsi")
        git("config", "user.email", "honey-rsi@localhost")
        git("config", "commit.gpgsign", "false")
    gi = os.path.join(h, ".gitignore")
    if not os.path.exists(gi):
        write_text(gi, GITIGNORE)
    git("add", "-A")
    if not git("status", "--porcelain").stdout.strip():
        return False
    return git("commit", "-q", "--no-verify", "-m", message).returncode == 0
