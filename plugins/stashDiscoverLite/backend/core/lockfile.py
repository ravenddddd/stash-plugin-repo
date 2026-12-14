"""Exclusive pid files: one holder, and a dead holder's file is taken over.

Both the daemon starters and the database-wide operation marker need the
same primitive: an `O_EXCL` file holding the owner's pid, created atomically,
and replaced when the recorded process is gone. A file is used rather than a
database row because one of the holders guards the database itself.
"""

import os
import sys
import time

# How long an empty or half-written file counts as "being created right now".
# The window between the exclusive create and the pid write is microseconds;
# this only decides what a reader does when it sees that window.
GRACE_SECONDS = 5


def pid_alive(pid):
    """Whether `pid` is a live process; a Windows probe must not signal it."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
    except Exception:
        return False
    # A process that exited but was not reaped still answers `kill(pid, 0)`;
    # on Linux its state says so, and treating a zombie as running would keep
    # the pid file forever and block every restart.
    try:
        with open("/proc/{}/stat".format(pid), "r", encoding="utf-8") as handle:
            fields = handle.read().split()
        if len(fields) > 2 and fields[2] == "Z":
            return False
    except OSError:
        pass  # no procfs (macOS, Windows): the signal probe is the answer
    return True


def _read_pid(path):
    try:
        with open(path, "r", encoding="ascii") as handle:
            return int(handle.read().strip() or 0)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return 0


def drop(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def held(path):
    """Whether another live process holds `path`; a corpse is reaped."""
    pid = _read_pid(path)
    if pid is None:
        return False
    if pid and pid_alive(pid):
        return True
    if pid == 0:
        # Empty or half-written: either the owner is creating it right now
        # or a writer died. Only the file's age can tell them apart.
        try:
            age = time.time() - os.path.getmtime(path)
        except OSError:
            return False
        if age < GRACE_SECONDS:
            return True
    drop(path)
    return False


def claim(path):
    """Create `path` holding this pid; False when a live holder exists."""
    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if held(path):
                return False
            # `held` reaped the stale file; try once more.
            continue
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return True
    return False
