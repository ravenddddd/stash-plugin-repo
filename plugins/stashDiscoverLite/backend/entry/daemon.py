"""The resident workers: the sync scheduler and the media worker.

Stash runs a plugin process only while an operation is in flight, so something
has to be alive between them if `Sync` is ever to run on its own, or if a
pushed download's progress is ever to move. Two processes do that, one each:

- `sync` asks Stash to run the `Sync` plugin task when the feed is due. The
  crawl itself is a Stash job, so a long walk has progress, appears in the task
  queue and can be cancelled from there. A setting governs it (`syncEnabled`),
  and the process exits when the reader turns that off.
- `media` polls the downloader and runs the imports. No setting gates it: a
  pushed download's progress and a manual import both need it, while `autoScan`
  only decides whether a finished row is queued by itself.

Both are started detached (see `ops/daemons.py`) with a runtime file holding
everything they need — the Stash connection, the API key if there is one, the
plugin directory and their role. The role picks which half of `run()` a process
executes; the process shape, the runtime file, the control file and the version
check are shared. Neither talks to the browser.
"""

import json
import os
import signal
import sys
import threading
import time
import traceback

# Running `python <dir>/backend/daemon.py` puts `backend/` at the front of
# sys.path, and anything in there that shares a name with a stdlib module can
# then shadow it: `backend/http.py` did, and every `urllib.request` import in
# this process died with "'http' is not a package". The module is `net.py` now,
# but the path entry still has to go: it is the script's directory, not a place
# to import from.
#
# Compared by realpath, and cwd-relative entries included: the launcher passes
# the plugin directory as it was given to the plugin, which is not always
# absolute, and an exact-string match misses "backend" — the entry that was
# breaking the daemon on the test host.
_HERE = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
_PLUGIN_DIR = os.path.dirname(os.path.dirname(_HERE))


def _without_script_dir(entries):
    kept = []
    for entry in entries:
        try:
            here = os.path.realpath(os.path.abspath(entry or os.getcwd()))
        except OSError:
            kept.append(entry)
            continue
        if here != _HERE:
            kept.append(entry)
    return kept


sys.path[:] = _without_script_dir(sys.path)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from backend import MANIFEST, PLUGIN_ID  # noqa: E402 - after the path fix
from backend.core import values  # noqa: E402
from backend.core.daemon_files import (  # noqa: E402
    HEARTBEAT_SECONDS,
    HEARTBEATS,
    NAMES,
    PROBE_SECONDS,
    ROLE_MEDIA,
)
from backend.core.jobs import has_job  # noqa: E402 - after the path fix

# A disabled media worker lets an import it already started finish, but not
# forever: the next start unsticks an `importing` row anyway.
IMPORT_DRAIN_SECONDS = 60
DEFAULT_INTERVAL = 300
DEFAULT_REFRESH_HOURS = 24

# The download ledger has its own clock: seconds while a torrent is moving,
# a minute when the list is empty. A tick is one batch query per provider plus
# a local write, so it can be much more frequent than the sync's five minutes.
DOWNLOAD_ACTIVE_SECONDS = 5
DOWNLOAD_IDLE_SECONDS = 60
DOWNLOAD_ERROR_SECONDS = 30

# Stale downloaded snapshots are swept on the loop at this cadence; a sweep
# only removes files older than `backups.SWEEP_MS`, so checking often is cheap
# but unnecessary on every short slice.
BACKUP_SWEEP_SECONDS = 60


def read_version(plugin_dir):
    """The version line of the manifest, without a YAML dependency."""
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


def _ctx(runtime, plugin_dir):
    """A context over the runtime's connection, for the worker's own calls.

    The fragment carries only what `Ctx` reads — the connection — because the
    worker is not a plugin operation and has no mode, op or payload.
    """
    from backend.entry.context import Ctx

    return Ctx({"server_connection": runtime.get("connection") or {}}, plugin_dir)


def _busy(stash):
    """Another `Sync` is queued or running: do not add a second one.

    A queued job counts: the job manager runs one ready job at a time, so a
    second `Sync` would only wait behind this one. A failed queue read must
    not stop the heartbeat; a duplicate `Sync` is harmless (it re-reads its
    own due clock).
    """
    return has_job(stash, "Sync") is True


def _write_beat(conn, role):
    from backend.store import sync_state

    sync_state.set_value(conn, HEARTBEATS[role], str(os.getpid()))


def _beat(plugin_dir, role):
    """Record this process's pid as the role's liveness heartbeat."""
    from backend.store import db, schema

    conn = db.connect(
        db.db_path(plugin_dir), page_cache_mb=db.SMALL_CACHE_MB
    )
    try:
        schema.ensure_schema(conn)
        _write_beat(conn, role)
    finally:
        conn.close()


def _run_heartbeat(plugin_dir, role, stop):
    """Beat on a background thread while the loop may be blocked on a tick."""
    from backend.store import db, schema

    conn = None
    try:
        while not stop.is_set():
            try:
                if conn is None:
                    conn = db.connect(
                        db.db_path(plugin_dir),
                        page_cache_mb=db.SMALL_CACHE_MB,
                    )
                    schema.ensure_schema(conn)
                _write_beat(conn, role)
            except Exception:  # a heartbeat failure must not stop the worker
                traceback.print_exc()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    conn = None
            if stop.wait(HEARTBEAT_SECONDS):
                break
    finally:
        if conn is not None:
            conn.close()


def tick_once(runtime):
    """One sync tick: dispatch `Sync` if it is due.

    The answer's `enabled` says whether the setting still wants this process;
    the loop exits on `False` instead of idling forever.
    """
    from backend.store import db, schema, sync_state

    ctx = _ctx(runtime, runtime["plugin_dir"])
    conn = db.connect(
        db.db_path(runtime["plugin_dir"]),
        page_cache_mb=db.SMALL_CACHE_MB,
    )
    try:
        schema.ensure_schema(conn)
        config = ctx.stash.config()
        # Absent or blank means the setting was never touched: on by default,
        # so a fresh install syncs between visits. `enabled` is the loop's own
        # answer too: the process exits when the reader turned the switch off,
        # even if the settings page's own stop call never arrived.
        wanted = config.get("syncEnabled", True)
        if isinstance(wanted, str) and not wanted.strip():
            wanted = True
        if not values.truthy(wanted):
            return {"enabled": False, "dispatched": False, "reason": "disabled"}
        interval = values.positive_int(
            config.get("recentRefreshHours"), DEFAULT_REFRESH_HOURS
        ) * 60 * 60 * 1000
        if not sync_state.any_due(
            conn, interval, stamp_key=sync_state.DISPATCH_KEY
        ):
            return {"enabled": True, "dispatched": False, "reason": "fresh"}
        if _busy(ctx.stash):
            return {"enabled": True, "dispatched": False, "reason": "busy"}
        job_id = ctx.stash.run_plugin_task("Sync")
        sync_state.mark(conn, sync_state.DISPATCH_KEY)
        return {"enabled": True, "dispatched": True, "job": job_id}
    finally:
        conn.close()


# The scene keys this process is importing right now. A row is `importing`
# while its thread works; this is what keeps the next tick from starting a
# second one — and, being per process, what lets a fresh daemon retry a row an
# older process left behind.
_imports_running = set()
_imports_lock = threading.Lock()


def _import_one(runtime, scene_key):
    """Imports one queued row; the ledger row is the only state it keeps."""
    from backend.core import settings as settings_service
    from backend.services import importer
    from backend.store import db, schema

    try:
        ctx = _ctx(runtime, runtime["plugin_dir"])
        from backend.services.source import routing
        from backend.store import requests as request_log

        # The daemon is not a Stash job: its source reads are submitted as
        # one-request tasks, so they queue behind a Sync or Scan instead of
        # racing it. The request task logs under this label.
        request_log.configure(runtime["plugin_dir"], "import")
        routing.configure(
            ctx.stash, runtime["plugin_dir"], in_task=False
        )
        conn = db.connect(
            db.db_path(runtime["plugin_dir"]),
            page_cache_mb=db.SMALL_CACHE_MB,
        )
        try:
            schema.ensure_schema(conn)
            # The mapping is the one recorded with the row; there is no
            # per-provider settings pair to fall back to any more.
            cfg = ctx.stash.config()
            path_map = None
            importer.run_one(
                conn,
                ctx.stash,
                scene_key,
                runtime["plugin_dir"],
                path_map,
                {
                    # The field strategies, creation and cover/organized
                    # switches come from Stash's Identify defaults; only the
                    # plugin's own two switches travel here.
                    "metadata": settings_service.import_metadata(cfg),
                    "generate": settings_service.import_generate(cfg),
                },
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a crashed import stays in the row
        traceback.print_exc(file=sys.stderr)
    finally:
        with _imports_lock:
            _imports_running.discard(scene_key)


def start_imports(runtime, scene_keys):
    """Runs each queued row's import in its own thread.

    The import must not be a Stash job: the queue is serial, so a job that
    waits for the scan it just queued would deadlock at the wait (the scan
    stays `READY` behind it). A thread leaves the queue free to do the scan.
    """
    for scene_key in scene_keys:
        with _imports_lock:
            if scene_key in _imports_running:
                continue
            _imports_running.add(scene_key)
        threading.Thread(
            target=_import_one,
            args=(runtime, scene_key),
            daemon=True,
            name="import {}".format(scene_key),
        ).start()


def poll_downloads(runtime):
    """One media pass: refresh the ledger and start the imports.

    Returns whether anything is still moving. A failed read is the caller's to
    retry: an exception leaves the rows as they are, and the loop backs off.
    """
    from backend.services import downloads_poll
    from backend.services.whisparr import poll as whisparr_poll
    from backend.store import db, schema
    from backend.store import downloads as ledger

    ctx = _ctx(runtime, runtime["plugin_dir"])
    conn = db.connect(
        db.db_path(runtime["plugin_dir"]),
        page_cache_mb=db.SMALL_CACHE_MB,
    )
    try:
        schema.ensure_schema(conn)
        # A canceled import never writes its row back, and an `importing` row
        # is not one of the watched statuses — this has to run before the
        # early return, or nothing would ever hand the row to the reader again.
        with _imports_lock:
            running = set(_imports_running)
        downloads_poll.unstick_imports(conn, running=running)
        # A canceled push can leave its claim tag in qB's global tag list.
        # The settings read behind it is Stash call, so it happens at most
        # once an hour, not on every pass.
        if downloads_poll.claim_cleanup_due():
            try:
                downloads_poll.sweep_claim_tags(ctx.stash.config(), conn)
            except Exception:  # noqa: BLE001 - cleanup must not stop the loop
                pass
        rows = ledger.listing(conn)
        moving = False
        # The settings read is a Stash call: skip it (and every provider) when
        # the ledger has nothing to watch.
        if any(row["status"] in downloads_poll.WATCHED for row in rows):
            moving = downloads_poll.refresh(
                conn, ctx.stash.config(), ctx.stash, running=running
            )
            # The refresh may have queued an import (automatic import).
            rows = ledger.listing(conn)
        # Whisparr rows are watched by their own poller; it skips the batch
        # read when there is no row of its own.
        moving = whisparr_poll.refresh(conn, ctx.stash) or moving
        rows = ledger.listing(conn)
        queued = [
            row["scene_key"]
            for row in rows
            if row["status"] == "importing"
        ]
    finally:
        conn.close()
    # Imports run while the loop sleeps: their progress is the row's status,
    # and nothing else has to be polled for them.
    start_imports(runtime, queued)
    return moving


def _still_wanted(runtime, plugin_dir):
    """Whether this process should keep working.

    `ok` keeps it alive; `uninstalled` and `disabled` are the two verdicts
    that stop it. A failed Stash query is not a verdict — Stash may be
    restarting — so the worker keeps running and asks again on the next probe.
    """
    if not os.path.isdir(plugin_dir):
        return "uninstalled"
    connection = runtime.get("connection") or {}
    if not connection:
        # Nothing to ask: an instance with no reachable connection still has
        # the control file and the version check.
        return "ok"
    try:
        data = _ctx(runtime, plugin_dir).stash.graphql(
            "query{plugins{id enabled}}"
        )
    except Exception:  # noqa: BLE001 - an unreachable Stash is not a verdict
        return "ok"
    plugins = (data or {}).get("plugins")
    if not isinstance(plugins, list):
        return "ok"
    for plugin in plugins:
        if str((plugin or {}).get("id") or "") == PLUGIN_ID:
            return "ok" if plugin.get("enabled") else "disabled"
    # A plugin that is not listed is gone (uninstalled) or was renamed.
    return "disabled"


def _remove_worker_files(plugin_dir, role, runtime_path=""):
    """Drop the pid, runtime and control files on every exit path.

    The runtime file may hold the API key, so it does not outlive the
    process. `runtime_path` is the file this process actually read; it is
    removed alongside the canonical one. The data directory is named by hand
    instead of through the launcher's `_path`: that helper creates the
    directory, and an uninstalled plugin directory must not be recreated just
    to delete files in it.
    """
    files = NAMES.get(role)
    if files is None:
        # An unknown role names no files; deleting another role's would be
        # worse than leaving this one behind.
        return
    data_dir = os.path.join(plugin_dir, "data")
    for path in (
        os.path.join(data_dir, files["pid"]),
        os.path.join(data_dir, files["runtime"]),
        os.path.join(data_dir, files["control"]),
        runtime_path,
    ):
        if not path:
            continue
        try:
            os.unlink(path)
        except OSError:
            pass


def _drain_imports(wait=time.sleep, limit=IMPORT_DRAIN_SECONDS):
    """Let imports already started finish before a disabled worker exits."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        with _imports_lock:
            if not _imports_running:
                return
        wait(1)


def run(runtime_path, sleep=time.sleep):
    with open(runtime_path, "r", encoding="utf-8") as handle:
        runtime = json.load(handle)
    plugin_dir = runtime["plugin_dir"]
    role = str(runtime["role"])
    interval = max(
        1, int(runtime.get("interval_seconds") or DEFAULT_INTERVAL)
    )
    control = runtime.get("control") or ""
    # Check for stop and for an upgrade every few seconds, not once per
    # interval: a worker asleep for five minutes cannot be stopped promptly.
    # At least a second, or a runtime file with a zero interval would make the
    # loop spin.
    slice_seconds = max(1, min(5, interval))

    stopping = {"value": False}

    def _stop(_signum, _frame):
        stopping["value"] = True

    for name in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, name, signal.SIGTERM), _stop)

    last_tick = None
    last_download = None
    last_probe = None
    last_sweep = None
    download_gap = DOWNLOAD_IDLE_SECONDS
    beat_thread = None
    beat_stop = None
    from backend.services.downloads_poll import take_wake
    from backend.store import backups
    try:
        while not stopping["value"]:
            if control and os.path.exists(control):
                break
            current = read_version(plugin_dir)
            if current and runtime.get("version") and current != runtime["version"]:
                # The plugin directory was replaced by an update; this process is
                # running code that no longer exists on disk.
                break
            now = time.monotonic()
            # A snapshot the settings page did not get to delete cannot outlive
            # the browser that asked for it; either role sweeps, independent of
            # the media tick and its connection.
            if last_sweep is None or now - last_sweep >= BACKUP_SWEEP_SECONDS:
                last_sweep = now
                try:
                    backups.sweep(plugin_dir)
                except Exception:  # noqa: BLE001 - cleanup must not stop the loop
                    traceback.print_exc()
            if last_probe is None or now - last_probe >= PROBE_SECONDS:
                last_probe = now
                verdict = _still_wanted(runtime, plugin_dir)
                if verdict != "ok":
                    # Disabled or uninstalled: the process must not keep polling
                    # downloaders with the connection it was handed.
                    print(
                        "daemon {}: {}; stopping".format(role, verdict),
                        file=sys.stderr,
                    )
                    if role == ROLE_MEDIA:
                        _drain_imports()
                    break
            if beat_thread is None:
                beat_stop = threading.Event()
                beat_thread = threading.Thread(
                    target=_run_heartbeat,
                    args=(plugin_dir, role, beat_stop),
                    daemon=True,
                )
                beat_thread.start()
            if role == ROLE_MEDIA:
                # No setting gates this worker: a pushed download's progress and a
                # manual import both depend on it, and `autoScan` only decides
                # whether a finished row is queued by itself. A push wakes the
                # loop so its first progress does not wait for the idle gap.
                woken = runtime.get("connection") and take_wake(plugin_dir)
                if runtime.get("connection") and (
                    woken
                    or last_download is None
                    or now - last_download >= download_gap
                ):
                    try:
                        active = poll_downloads(runtime)
                        download_gap = (
                            DOWNLOAD_ACTIVE_SECONDS
                            if active
                            else DOWNLOAD_IDLE_SECONDS
                        )
                    except Exception:  # a provider down is not a dead worker
                        traceback.print_exc()
                        download_gap = DOWNLOAD_ERROR_SECONDS
                    last_download = now
            elif last_tick is None or now - last_tick >= interval:
                try:
                    result = tick_once(runtime)
                except Exception:  # a bad tick must not take the worker down
                    traceback.print_exc()
                    result = None
                last_tick = now
                # The switch answers the process itself: the reader may have
                # turned sync off elsewhere, and the settings page's stop call is
                # best effort.
                if isinstance(result, dict) and result.get("enabled") is False:
                    break
            sleep(slice_seconds)
    finally:
        if beat_stop is not None:
            beat_stop.set()
        if beat_thread is not None:
            beat_thread.join(2)
        # The runtime file may hold the API key, so no exit path may
        # leave it behind: a control stop, an upgrade, or sync turned
        # off all come through here.
        _remove_worker_files(plugin_dir, role, runtime_path)
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else ""))
