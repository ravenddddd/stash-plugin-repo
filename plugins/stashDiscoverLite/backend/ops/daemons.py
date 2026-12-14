"""Start, stop and inspect the two resident workers.

`sync` is not a crawler: every tick it asks Stash to run the `Sync` plugin task,
and Stash's JobManager does the work. That keeps one execution path (a job), one
progress display and one cancel button, and means a long crawl can never block a
plugin operation. `media` polls the downloader and runs the imports.

The process shape is one detached Python process per role — a runtime file, a
pid file and a control file each — because Stash runs a plugin process only
while an operation is in flight, and something has to be alive between them.
The two files' names differ, so a status read can never take the other role's
process for its own.
"""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager

from .. import MANIFEST
from ..core import lockfile
from ..core.daemon_files import (
    HEARTBEATS,
    NAMES,
    PROBE_SECONDS,
    ROLE_MEDIA,
    ROLE_SYNC,
)
from ..core.errors import PluginError
from ..core.lockfile import pid_alive as _pid_alive
from ..store import db, sync_state

DEFAULT_INTERVAL = 300
# A worker's heartbeat is its liveness; three probe intervals without one
# means the PID file points at something else (a reused PID) or a dead worker.
HEARTBEAT_STALE_MS = 3 * PROBE_SECONDS * 1000

# The file names are shared with the worker, which removes them when it stops
# itself (the entry layer cannot import this module).
FILES = {
    ROLE_SYNC: {**NAMES[ROLE_SYNC], "heartbeat": HEARTBEATS[ROLE_SYNC]},
    ROLE_MEDIA: {**NAMES[ROLE_MEDIA], "heartbeat": HEARTBEATS[ROLE_MEDIA]},
}

# The sync role's names, kept as module names because the helpers default to
# them (and the tests read them).
PID_FILE = FILES[ROLE_SYNC]["pid"]
LOG_FILE = FILES[ROLE_SYNC]["log"]


def _files(role):
    return FILES.get(role) or FILES[ROLE_SYNC]


def _data_dir(plugin_dir):
    path = os.path.join(plugin_dir, "data")
    os.makedirs(path, exist_ok=True)
    return path


def _path(plugin_dir, name):
    return os.path.join(_data_dir(plugin_dir), name)


def _version(plugin_dir):
    try:
        with open(
            os.path.join(plugin_dir, MANIFEST), "r", encoding="utf-8"
        ) as handle:
            for line in handle:
                if line.strip().startswith("version:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        return ""
    return ""


def _read_pid(plugin_dir, name=None):
    try:
        with open(
            _path(plugin_dir, name or PID_FILE), "r", encoding="utf-8"
        ) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _api_key(stash):
    """A long-lived key for the detached process, if the instance has one.

    The session cookie a plugin process is handed dies with Stash, so a worker
    that outlives it needs the API key instead. Empty is a valid answer: an
    instance without authentication accepts local requests as they are.
    """
    if stash is None:
        return ""
    try:
        data = stash.graphql("query{configuration{general{apiKey}}}")
        return str(
            ((data.get("configuration") or {}).get("general") or {}).get(
                "apiKey"
            )
            or ""
        ).strip()
    except Exception:
        return ""


def _connection(stash, api_key):
    """What the heartbeat needs to reach Stash after the parent is gone."""
    if stash is None:
        return {}
    return {
        "scheme": getattr(stash, "_scheme", "http"),
        "host": getattr(stash, "_host", "127.0.0.1"),
        "port": getattr(stash, "_port", 9999),
        "ApiKey": api_key,
    }


def _log_tail(plugin_dir, name=None, limit=1500):
    """The last lines of one worker's log, so a failure is visible in the UI."""
    try:
        with open(_path(plugin_dir, name or LOG_FILE), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _stale_paths(plugin_dir, files):
    """The pid, runtime and control files a dead worker leaves behind."""
    return [
        _path(plugin_dir, files[key])
        for key in ("control", "pid", "runtime")
    ]


def _drop_paths(paths):
    for path in paths:
        lockfile.drop(path)


def _sweep_stale(plugin_dir, files):
    """Drop a dead worker's files under the start lock (never a starter's)."""
    if not plugin_dir:
        return
    lock = _path(plugin_dir, files["lock"])
    if not lockfile.claim(lock):
        return
    try:
        _drop_paths(_stale_paths(plugin_dir, files))
    finally:
        lockfile.drop(lock)


def status(conn=None, plugin_dir=None, _payload=None, role=ROLE_SYNC):
    files = _files(role)
    info = _read_pid(plugin_dir, files["pid"]) or {}
    pid = info.get("pid")
    version = _version(plugin_dir)
    beat = 0
    owner = ""
    if conn is not None:
        beat, owner = sync_state.get_value(conn, files["heartbeat"])
    now = db.now_ms()
    fresh = beat > 0 and now - beat <= HEARTBEAT_STALE_MS
    owner = owner.strip()
    owner_ok = not owner or owner == str(pid)
    started = int(info.get("started_at") or 0)
    starting = started > 0 and now - started <= HEARTBEAT_STALE_MS
    if conn is None:
        running = _pid_alive(pid)
    else:
        running = _pid_alive(pid) and ((fresh and owner_ok) or starting)
    if not running:
        _sweep_stale(plugin_dir, files)
    return {
        "role": role,
        "running": running,
        "pid": pid if running else None,
        "version": info.get("version") or "",
        "plugin_version": version,
        "version_matches": (info.get("version") or version) == version,
        "heartbeat_at": beat,
        "heartbeat_age_ms": (now - beat) if beat else None,
        "started_at": info.get("started_at"),
        "log_tail": _log_tail(plugin_dir, files["log"]) if running else "",
    }


def _launch(plugin_dir, runtime_path, log_path):
    options = {}
    if sys.platform == "win32":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        options["creationflags"] = detached | group
    else:
        options["start_new_session"] = True
    log = open(log_path, "ab", buffering=0)
    try:
        process = subprocess.Popen(
            [sys.executable, os.path.join(plugin_dir, "backend", "entry", "daemon.py"),
             runtime_path],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            cwd=plugin_dir,
            **options,
        )
    finally:
        log.close()
    return process.pid


def _acquire_start_lock(plugin_dir, files):
    """One starter per role: an exclusive file, with a stale-pid retry."""
    path = _path(plugin_dir, files["lock"])
    return path if lockfile.claim(path) else None


def _release_start_lock(lock):
    if lock:
        lockfile.drop(lock)


def start(conn, payload, plugin_dir, stash=None, role=ROLE_SYNC):
    files = _files(role)
    # `ensure` runs on every page load and the common answer is "already
    # running": that path must not pay for the key request or the lock.
    current = status(conn, plugin_dir, None, role)
    if current["running"]:
        return {**current, "message": "already running"}
    # The key is read before the lock: a GraphQL read, not state another
    # starter could change.
    api_key = _api_key(stash)
    version = _version(plugin_dir)
    interval = payload.get("interval_seconds")
    if not isinstance(interval, int) or interval <= 0:
        interval = DEFAULT_INTERVAL
    runtime_path = _path(plugin_dir, files["runtime"])
    control_path = _path(plugin_dir, files["control"])
    pid_path = _path(plugin_dir, files["pid"])
    runtime = {
        "role": role,
        "plugin_dir": plugin_dir,
        "version": version,
        "interval_seconds": interval,
        "control": control_path,
        "connection": _connection(stash, api_key),
    }
    # One starter per role across plugin processes: two tabs both call ensure,
    # and a check-then-launch without a lock spawns two workers (the second
    # pid overwrites the first, orphaning it). The per-role lock is held only
    # for the check and the launch, not the heartbeat wait below.
    lock = _acquire_start_lock(plugin_dir, files)
    if lock is None:
        state = status(conn, plugin_dir, None, role)
        return {
            **state,
            "message": "already running" if state["running"] else "starting",
        }
    try:
        current = status(conn, plugin_dir, None, role)
        if current["running"]:
            return {**current, "message": "already running"}
        _drop_paths(_stale_paths(plugin_dir, files))
        if conn is not None:
            conn.execute(
                "DELETE FROM sync_state WHERE key=?",
                (files["heartbeat"],),
            )
            conn.commit()
        with open(runtime_path, "w", encoding="utf-8") as handle:
            json.dump(runtime, handle)
        db.private(runtime_path)  # the file may hold an API key

        pid = _launch(
            plugin_dir, runtime_path, _path(plugin_dir, files["log"])
        )
        record = {
            "pid": pid,
            "version": version,
            "started_at": db.now_ms(),
            "api_key": bool(api_key),
        }
        with open(pid_path, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
        db.private(pid_path)
    finally:
        _release_start_lock(lock)
    # Give the child a moment to show up in the heartbeats.
    for _ in range(20):
        time.sleep(0.1)
        state = status(conn, plugin_dir, None, role)
        age = state["heartbeat_age_ms"]
        if age is not None and age < 5000:
            return {**state, "message": "started", "api_key": bool(api_key)}
    return {**status(conn, plugin_dir, None, role), "message": "started",
            "api_key": bool(api_key)}


def stop(conn, payload, plugin_dir, role=ROLE_SYNC):
    files = _files(role)
    # The same claim start() takes: a stop must not remove the files a
    # concurrent start is about to write. It waits outside the lock it cannot
    # get and reports the state it saw.
    lock = _acquire_start_lock(plugin_dir, files)
    if lock is None:
        return {**status(conn, plugin_dir, None, role), "message": "starting"}
    try:
        current = status(conn, plugin_dir, None, role)
        control_path = _path(plugin_dir, files["control"])
        stale_files = _stale_paths(plugin_dir, files)
        if not current["running"]:
            _drop_paths(stale_files)
            return {
                **status(conn, plugin_dir, None, role),
                "message": "not running",
            }
        with open(control_path, "w", encoding="utf-8") as handle:
            handle.write("stop\n")
        # The worker checks the control file every few seconds; give it time,
        # and keep the file until it is really gone.
        for _ in range(300):
            time.sleep(0.1)
            if not _pid_alive(current["pid"]):
                break
        if _pid_alive(current["pid"]):
            return {
                **status(conn, plugin_dir, None, role),
                "message": "stopping",
            }
        _drop_paths(stale_files)
        return {**status(conn, plugin_dir, None, role), "message": "stopped"}
    finally:
        _release_start_lock(lock)


@contextmanager
def stopped(conn, plugin_dir, stash=None, ensure=False):
    """Stop both resident workers; restart on exit.

    `ensure` starts both roles the way a page load would, so a restore
    leaves the workers in their normal state. Without it, only the roles
    that were running when the block began are started again.
    """
    if not plugin_dir:
        yield
        return
    was_running = (
        []
        if ensure
        else [
            role
            for role in (ROLE_SYNC, ROLE_MEDIA)
            if status(conn, plugin_dir, None, role)["running"]
        ]
    )
    try:
        for role, worker in ((ROLE_SYNC, "sync"), (ROLE_MEDIA, "media")):
            result = stop(conn, {}, plugin_dir, role)
            # "starting" means a page load holds the start lock: the worker
            # is about to launch and write, so the operation must not proceed.
            if result.get("running") or result.get("message") == "starting":
                raise PluginError("common.workerRunning", worker=worker)
        yield
    finally:
        for role in (ROLE_SYNC, ROLE_MEDIA) if ensure else was_running:
            try:
                if role == ROLE_SYNC:
                    action(conn, {"action": "ensure"}, plugin_dir, stash)
                else:
                    media_action(conn, {"action": "ensure"}, plugin_dir, stash)
            except Exception:  # noqa: BLE001 - the next page load retries
                pass


def _sync_wanted(stash):
    """Whether the reader's one setting wants the sync process alive."""
    cfg = stash.config() if stash is not None else {}
    # One setting governs both the process and its work: unattended sync on
    # means a page load keeps the scheduler alive; off means no process is
    # started. The page-open due check is separate (see ops/store.py).
    wanted = cfg.get("syncEnabled", True)
    return (
        wanted
        if isinstance(wanted, bool)
        else str(wanted).strip().lower() not in ("false", "0", "no", "off")
    )


def action(conn, payload, plugin_dir, stash=None):
    """The sync role: `ensure` starts only when the setting asks for it."""
    what = str(payload.get("action") or "status").strip().lower()
    if what == "start":
        return start(conn, payload, plugin_dir, stash)
    if what == "stop":
        return stop(conn, payload, plugin_dir)
    if what == "ensure":
        if not _sync_wanted(stash):
            return status(conn, plugin_dir)
        return start(conn, payload, plugin_dir, stash)
    return status(conn, plugin_dir)


def media_action(conn, payload, plugin_dir, stash=None):
    """The media role: no setting gates it, so `ensure` always starts.

    A pushed download's progress and a manual import both need this worker;
    `autoScan` only decides whether a finished row is queued by itself. The
    process therefore outlives every switch on the settings page.
    """
    what = str(payload.get("action") or "status").strip().lower()
    if what == "stop":
        return stop(conn, payload, plugin_dir, ROLE_MEDIA)
    if what in ("start", "ensure"):
        return start(conn, payload, plugin_dir, stash, role=ROLE_MEDIA)
    return status(conn, plugin_dir, None, ROLE_MEDIA)
