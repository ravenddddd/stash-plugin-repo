"""`backup.create` / `backup.cleanup`: the snapshot the settings page downloads.

The file is the plugin's own SQLite database, so putting it back is copying it
over `data/sdl.sqlite3` and reopening Stash. Two things shape it:

- `VACUUM INTO` writes a consistent, single-file copy (no WAL beside it) of a
  database other processes may be writing to.
- The three cache ledgers are emptied in the copy: the files they name live in
  `assets/cache/` and are not in the backup, so keeping the rows would be a
  list of things that are not there.

Settings and the custom fields are deliberately not in it: settings live in
Stash's `config.yml` and the fields in Stash's own database, which Stash's own
backup already covers.

Every backup operation sweeps stale downloaded snapshots, so an orphan is
cleaned even when the resident workers are down.
"""

import contextlib
import os
import re
import shutil
import sqlite3
import tempfile
import time

from .. import PLUGIN_ID
from ..adapters.stash_db import attach_uri
from ..core import db_lock
from ..core.errors import PluginError
from ..store import backups, db, downloads, schema
from ..store.cache import images, shot_cache, trailers
from ..store.cache.pool import asset_path_in
from . import busy, daemons

# File ledgers, not data: their rows point at files outside the backup.
CACHE_TABLES = ("image_files", "shot_files", "trailer_files")

# Tables every plugin database has; Stash's own database has `scenes` too, so
# the plugin's own vocabulary is what tells the two apart.
REQUIRED_TABLES = ("scenes", "decisions", "downloads", "sync_state")

SNAPSHOT_SUFFIX = ".sqlite"
PREIMPORT_PREFIX = "{}-preimport-".format(PLUGIN_ID)
_NAME = re.compile(
    r"^{}-(?:preimport-)?(\d{{8}}-\d{{6}})\.sqlite$".format(re.escape(PLUGIN_ID))
)


def _snapshot_name(preimport=False):
    prefix = PREIMPORT_PREFIX if preimport else "{}-".format(PLUGIN_ID)
    return "{}{}{}".format(
        prefix, time.strftime("%Y%m%d-%H%M%S"), SNAPSHOT_SUFFIX
    )


def _parse_name(name):
    """The moment the name carries, milliseconds, or None."""
    match = _NAME.match(str(name or ""))
    if not match:
        return None
    try:
        return int(time.mktime(time.strptime(match.group(1), "%Y%m%d-%H%M%S")) * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def _uri(path):
    """A read-only, immutable SQLite URI: no locks, no `-wal`/`-shm`."""
    return attach_uri(path) + "&immutable=1"


def _probe(path, plugin_dir=None, integrity=False):
    """`(schema version, reason)`; reason is None when this build can take it."""
    try:
        with open(path, "rb") as handle:
            if handle.read(16) != b"SQLite format 3\0":
                return None, "invalid"
        conn = sqlite3.connect(_uri(path), uri=True)
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > schema.SCHEMA_VERSION:
                return version, "too-new"
            marks = ",".join("?" for _ in REQUIRED_TABLES)
            found = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type='table' AND name IN ({})".format(marks),
                    REQUIRED_TABLES,
                )
            }
            if found != set(REQUIRED_TABLES):
                return version, "not-our-db"
            # A missing index is remade on restore; a missing table would
            # come back empty, so only the tables decide importability.
            current = version >= schema.SCHEMA_VERSION
            if current and not schema.tables_complete(conn):
                return version, "not-our-db"
            # A restored `rel_path` drives an unlink inside the plugin's asset
            # directory, so a snapshot carrying one that resolves outside it
            # is refused rather than imported. Our own snapshots empty these
            # ledgers.
            if plugin_dir:
                root = os.path.join(plugin_dir, "assets")
            else:
                root = os.path.dirname(os.path.abspath(path))
            for table in CACHE_TABLES:
                try:
                    rows = conn.execute(
                        "SELECT rel_path FROM {} WHERE rel_path != ''".format(
                            table
                        )
                    )
                except sqlite3.Error:
                    continue
                if any(not asset_path_in(root, row[0]) for row in rows):
                    return version, "not-our-db"
            if integrity:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or str(row[0]).strip().lower() != "ok":
                    return version, "integrity"
            return version, None
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None, "invalid"


def _resolve(directory, name):
    """The snapshot file inside `directory`; anything else is refused."""
    wanted = str(name or "").strip()
    root = os.path.realpath(directory)
    path = os.path.realpath(os.path.join(directory, wanted))
    if os.path.dirname(path) != root:
        raise PluginError("backup.fileInvalid")
    if not os.path.isfile(path):
        raise PluginError("backup.fileMissing")
    return path


def _active_downloads(conn):
    marks = ",".join("?" for _ in downloads.ACTIVE)
    row = conn.execute(
        "SELECT COUNT(*) FROM downloads WHERE status IN ({})".format(marks),
        downloads.ACTIVE,
    ).fetchone()
    return int(row[0] or 0)


def _target_dir(stash):
    """Stash's backup directory: the configured one, else beside its database.

    A relative setting is resolved against Stash's working directory, the way
    Stash's own process resolves it.
    """
    if stash is None:
        raise PluginError("backup.noConnection")
    data = stash.graphql(
        "query{configuration{general{backupDirectoryPath databasePath}}"
        " systemStatus{workingDir}}"
    ) or {}
    general = (data.get("configuration") or {}).get("general") or {}
    working = str((data.get("systemStatus") or {}).get("workingDir") or "").strip()
    configured = str(general.get("backupDirectoryPath") or "").strip()
    if configured:
        if os.path.isabs(configured) or not working:
            return configured
        return os.path.join(working, configured)
    database = str(general.get("databasePath") or "").strip()
    if database:
        return os.path.dirname(database)
    raise PluginError("backup.noDirectory")


def _sweep(plugin_dir):
    if plugin_dir:
        backups.sweep(plugin_dir)


def target(conn, payload=None, plugin_dir=None, stash=None):
    """Where an export-to-directory would land, or why it cannot.

    An expected failure comes back as its message code, which the dialog
    translates; anything else keeps its text, which a bug report needs.
    """
    _sweep(plugin_dir)
    try:
        return {"ok": True, "dir": _target_dir(stash)}
    except PluginError as error:
        return {"ok": False, "code": error.code, "dir": ""}
    except Exception as error:  # noqa: BLE001 - the dialog shows the reason
        return {"ok": False, "detail": str(error), "dir": ""}


def _snapshot(conn, path):
    """One consistent copy of the plugin database, cache ledgers emptied."""
    try:
        os.remove(path)
    except OSError:
        pass
    conn.execute("VACUUM INTO ?", (path,))
    db.private(path)
    copy = db.connect(path)
    try:
        with copy:
            for table in CACHE_TABLES:
                copy.execute("DELETE FROM {}".format(table))
    finally:
        copy.close()
    return int(os.path.getsize(path))


def export(conn, payload=None, plugin_dir=None, stash=None):
    """Write a snapshot into Stash's backup directory; no browser involved."""
    _sweep(plugin_dir)
    directory = _target_dir(stash)
    os.makedirs(directory, exist_ok=True)
    name = _snapshot_name()
    path = os.path.join(directory, name)
    # The same second is an acceptable overwrite: the name is a moment, not a
    # version, and two clicks in one second are two copies of one state.
    size = _snapshot(conn, path)
    return {"file": name, "path": path, "bytes": size}


def create(conn, payload=None, plugin_dir=None):
    """Snapshot the database into `assets/`; answers the URL to download it."""
    if not plugin_dir:
        raise ValueError("backup.create needs the plugin directory")
    _sweep(plugin_dir)
    token = backups.new_token()
    path = backups.path_for(plugin_dir, token)
    size = _snapshot(conn, path)
    name = os.path.basename(path)
    return {
        "token": token,
        "file": name,
        "url": "/plugin/{}/assets/{}".format(PLUGIN_ID, name),
        "bytes": size,
        "created_at": db.now_ms(),
    }


def cleanup(conn, payload=None, plugin_dir=None):
    """Delete one snapshot, by token. Unknown or stale tokens are a no-op."""
    payload = payload if isinstance(payload, dict) else {}
    if not plugin_dir:
        return {"removed": False}
    _sweep(plugin_dir)
    token = str(payload.get("token") or "").strip().lower()
    if not backups.is_token(token):
        return {"removed": False}
    path = backups.path_for(plugin_dir, token)
    try:
        os.remove(path)
        return {"removed": True}
    except OSError:
        return {"removed": False}


def list_snapshots(conn, payload=None, plugin_dir=None, stash=None):
    """The snapshots in Stash's backup directory, with what a row can tell.

    Only the cheap header read is done per file (`mode=ro&immutable=1`): the
    schema version, whether it is one of our databases, and whether this build
    can take it. `integrity_check` waits for the restore.
    """
    active = _active_downloads(conn)
    # `target` sweeps stale downloaded snapshots before resolving the directory.
    where = target(conn, {}, plugin_dir, stash)
    if not where.get("ok"):
        return {**where, "files": [], "active_downloads": active}
    directory = where["dir"]

    files = []
    try:
        entries = list(os.scandir(directory))
    except OSError as error:
        return {
            **where,
            "ok": False,
            "detail": str(error),
            "files": [],
            "active_downloads": active,
        }
    for entry in entries:
        at = _parse_name(entry.name)
        if at is None:
            continue
        try:
            if not entry.is_file():
                continue
            info = entry.stat()
        except OSError:
            continue
        version, reason = _probe(entry.path, plugin_dir)
        files.append(
            (
                int(info.st_mtime * 1000),
                {
                    "name": entry.name,
                    "at": at,
                    "bytes": int(info.st_size),
                    "schema": version,
                    "importable": reason is None,
                },
            )
        )
    files.sort(key=lambda pair: pair[0], reverse=True)
    return {
        **where,
        "files": [row for _modified, row in files],
        "active_downloads": active,
    }


def _migrated_copy(path):
    """A temporary, migrated copy of an older snapshot.

    The migration runs on the copy, so a failure never leaves the live
    database at a version this build cannot open.
    """
    handle, temp = tempfile.mkstemp(prefix="sdl-restore-", suffix=".sqlite")
    os.close(handle)
    try:
        shutil.copyfile(path, temp)
        copy = sqlite3.connect(temp)
        try:
            schema.ensure_schema(copy)
        finally:
            copy.close()
    except Exception as error:  # noqa: BLE001 - the live database is untouched
        try:
            os.remove(temp)
        except OSError:
            pass
        raise PluginError("backup.migrationFailed") from error
    return temp


def restore(conn, payload=None, plugin_dir=None, stash=None):
    """Replace this database with one snapshot from the backup directory.

    The copy goes through SQLite's online backup API — the destination is this
    process's connection, not a file swap — after the two resident workers are
    stopped and Stash is not running a task that writes the database. Files
    the restored ledgers do not name are swept from the media caches.
    """
    payload = payload if isinstance(payload, dict) else {}
    directory = _target_dir(stash)
    path = _resolve(directory, payload.get("name"))
    version, reason = _probe(path, plugin_dir, integrity=True)
    if reason == "invalid":
        raise PluginError("backup.fileInvalid")
    if reason == "not-our-db":
        raise PluginError("backup.notOurDatabase")
    if reason == "too-new":
        raise PluginError(
            "backup.schemaTooNew",
            version=version,
            supported=schema.SCHEMA_VERSION,
        )
    if reason == "integrity":
        raise PluginError("backup.integrity")
    # A call that starts after the marker is taken is refused; one already in
    # flight can still commit and be replaced by the snapshot.
    with db_lock.held(plugin_dir):
        migrated = None
        if version < schema.SCHEMA_VERSION:
            migrated = _migrated_copy(path)
        try:
            # The copy is taken before the workers stop: VACUUM INTO is
            # consistent on a database other processes are writing, and it
            # keeps the whole copy out of the workers' downtime.
            if payload.get("backup_first") is not False:
                preimport = os.path.join(
                    directory, _snapshot_name(preimport=True)
                )
                try:
                    _snapshot(conn, preimport)
                except Exception as error:  # noqa: BLE001 - nothing replaced
                    raise PluginError("backup.snapshotFailed") from error

            with daemons.stopped(
                conn, plugin_dir, stash=stash, ensure=True
            ):
                # The schedulers are down, but a task the queue already holds
                # may still be writing (a task that starts later is refused at
                # the entry gate).
                busy.require_idle(stash)

                conn.commit()
                with contextlib.closing(
                    sqlite3.connect(_uri(migrated or path), uri=True)
                ) as source:
                    source.backup(conn)
                schema.ensure_schema(conn)
                # The snapshot's cache ledgers were emptied, so the cache
                # files they no longer name are reclaimed here; they are
                # fetched again on demand.
                images.reconcile(conn, {}, plugin_dir)
                shot_cache.POOL.sweep(conn, plugin_dir, "cache/shots/")
                trailers.POOL.sweep(conn, plugin_dir, "cache/trailers/")
                return {"file": os.path.basename(path)}
        finally:
            if migrated:
                try:
                    os.remove(migrated)
                except OSError:
                    pass
