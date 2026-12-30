"""The Whisparr half of the media heartbeat.

Whisparr leads a row: it searches, downloads and imports, and this pass copies
what it says onto the ledger. One queue read and one movie read per tick cover
every Whisparr row, so a library with many watched rows still costs two
requests — not one per row.

The import handoff is the row's `done` state: the file Whisparr imported is
written as `content_path`, and the importer resolves its mapping against the
current Whisparr roots before falling back to the row's stored pair. When
automatic import is on the row goes straight to `importing`, which is the
state the daemon's import loop picks up.

Nothing here raises to the caller: an unreachable Whisparr leaves the rows as
they are and the next tick tries again.
"""

import datetime
import json
import os
import re

from ...core import log
from ...core import settings as settings_service
from ...core.errors import PluginError
from ...store import db, downloads
from .. import importer
from . import client as whisparr_service
from . import mapping as whisparr_mapping

# Released but not imported after a day: the search found nothing (yet).
RELEASE_GRACE_MS = 24 * 60 * 60 * 1000

# Rows this pass looks at. `imported` is included: tracking upgrades is the
# next step's work, and the movie read that answers it is already here.
WATCHED = {
    "waiting_release",
    "requested",
    "searching",
    "downloading",
    "import_pending",
    "blocked",
    "done",
    "no_release",
    "imported",
    "upgrading",
}

_CLOCK = re.compile(r"^(?:(\d+)\.)?(\d+):(\d+):(\d+)$")

# A row whose scene is in Stash; `upgrading` is the same scene with Whisparr
# downloading a replacement file.
IN_LIBRARY = ("imported", "upgrading")


def _seconds(text):
    """Whisparr's `timeleft` (`HH:MM:SS`, optionally `D.HH:MM:SS`) as seconds."""
    match = _CLOCK.match(str(text or "").strip())
    if not match:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _messages(entry):
    """Every status message Whisparr attached to a queue entry."""
    out = []
    for item in entry.get("statusMessages") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        for line in item.get("messages") or []:
            text = str(line or "").strip()
            if text:
                out.append(text)
        if title and not item.get("messages"):
            out.append(title)
    return out


def _queue_values(entry):
    """The ledger values one queue entry answers with."""
    state = str(entry.get("trackedDownloadState") or "").strip().lower()
    messages = _messages(entry)
    if state in ("failed", "failedpending", "ignored"):
        status = "error"
    elif state == "importblocked":
        status = "blocked"
    elif state in ("importpending", "importing", "imported"):
        status = "import_pending"
    else:
        status = "downloading"
    size = float(entry.get("size") or 0)
    left = float(entry.get("sizeleft") or 0)
    progress = 0.0 if size <= 0 else max(0.0, min(1.0, (size - left) / size))
    quality = (
        ((entry.get("quality") or {}).get("quality") or {}).get("name")
        or (entry.get("quality") or {}).get("name")
        or ""
    )
    if quality.strip().lower() == "unknown":
        quality = ""
    return {
        "status": status,
        "state": state,
        "progress": progress,
        "eta": _seconds(entry.get("timeleft")),
        "queue_id": str(entry.get("id") or ""),
        "quality": str(quality),
        "indexer": str(entry.get("indexer") or ""),
        "error": " · ".join(messages) if status in ("error", "blocked") else "",
        "warnings": json.dumps(messages, ensure_ascii=False) if messages else "[]",
    }


def _release_date(conn, scene_key):
    at = str(scene_key or "").rfind(":")
    if at <= 0:
        return ""
    endpoint, box_id = scene_key[:at], scene_key[at + 1 :]
    row = conn.execute(
        "SELECT release_date FROM scenes WHERE endpoint=? AND box_scene_id=?",
        (endpoint, box_id),
    ).fetchone()
    return str(row[0] or "") if row else ""


def _released(release, today):
    return not release or release[:10] <= today


def _past_grace(release, added_at, now):
    """True once a scene has had its day — after release and after the push."""
    deadline = int(added_at or 0) + RELEASE_GRACE_MS
    if release:
        try:
            day = datetime.date.fromisoformat(release[:10])
        except ValueError:
            day = None
        if day is not None:
            stamp = datetime.datetime.combine(
                day, datetime.time.min
            ).timestamp() * 1000
            deadline = max(deadline, int(stamp) + RELEASE_GRACE_MS)
    return now > deadline


FIND_SCENE = "query($id:ID!){findScene(id:$id){id files{id path}}}"
ASSIGN_FILE = (
    "mutation($input:AssignSceneFileInput!){sceneAssignFile(input:$input)}"
)
SET_PRIMARY = (
    "mutation($input:SceneUpdateInput!){sceneUpdate(input:$input){id}}"
)
DESTROY_SCENE = (
    "mutation($input:SceneDestroyInput!){sceneDestroy(input:$input)}"
)
DESTROY_FILES = "mutation($ids:[ID!]!){destroyFiles(ids:$ids)}"


def _file_size(movie):
    found = (movie or {}).get("movieFile")
    if not isinstance(found, dict):
        return 0
    try:
        return int(found.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _scene_files(stash, scene_id):
    """The scene's files, or None when the scene is gone."""
    try:
        data = stash.graphql(FIND_SCENE, {"id": str(scene_id)}) or {}
    except Exception:  # noqa: BLE001 - a failed read is "not known", not a crash
        return None
    scene = data.get("findScene")
    if not isinstance(scene, dict):
        return None
    return [entry for entry in scene.get("files") or [] if isinstance(entry, dict)]


def _upgrade(conn, stash, row, path, size, mapping, now, auto_scan):
    """Move a file Whisparr upgraded into the scene the row imported.

    The scene keeps its id and everything attached to it; only the file is
    swapped. When the scene is gone the row falls back to a normal import;
    when anything cannot be verified the row records the attempt and a
    warning instead of retrying the same swap on every tick.
    """
    key = row["scene_key"]

    def settle(reason):
        values = {
            "external_path": path,
            "external_size": size,
            "checked_at": now,
            "warnings": json.dumps([reason], ensure_ascii=False),
        }
        downloads.update(conn, key, values)

    target = importer.map_path(path, mapping)
    if not target or not importer.library_path(target, importer.stash_paths(stash)):
        settle("Whisparr's file is not inside a Stash library path")
        return
    info = importer.system_info(stash)
    local = importer.filesystem_path(target, info.get("workingDir"))
    if not local or not os.path.exists(local):
        settle("Whisparr's file is not visible to Stash")
        return

    old_id = str(row.get("local_id") or "")
    old_files = _scene_files(stash, old_id) if old_id else None
    if old_files is None:
        # The imported scene is gone: import the new file as a fresh one.
        status = "importing" if auto_scan else "done"
        downloads.update(
            conn,
            key,
            {
                "status": status,
                "content_path": path,
                "external_path": path,
                "external_size": size,
                "completed_at": now,
                "checked_at": now,
                "error": "",
                "warnings": "[]",
            },
        )
        return

    scene = importer.scan_path(stash, target)
    if not isinstance(scene, dict) or not scene.get("id"):
        settle("the upgraded file did not produce a scene")
        return
    new_id = str(scene.get("id"))
    if new_id == old_id:
        # Stash matched the file to the same scene (a move, not a new one).
        downloads.update(
            conn,
            key,
            {
                "status": "imported",
                "content_path": target,
                "external_path": path,
                "external_size": size,
                "upgraded_at": now,
                "checked_at": now,
                "warnings": "[]",
            },
        )
        return
    files = [f for f in scene.get("files") or [] if isinstance(f, dict)]
    chosen = next(
        (f for f in files if str(f.get("path") or "") == target),
        files[0] if files else None,
    )
    if chosen is None or chosen.get("id") is None:
        settle("the upgraded file could not be read back")
        return
    file_id = str(chosen["id"])
    try:
        stash.graphql(
            ASSIGN_FILE,
            {"input": {"scene_id": old_id, "file_id": file_id}},
        )
        stash.graphql(
            SET_PRIMARY,
            {"input": {"id": old_id, "primary_file_id": file_id}},
        )
        stash.graphql(
            DESTROY_SCENE,
            {
                "input": {
                    "id": new_id,
                    "delete_file": False,
                    "destroy_file_entry": False,
                }
            },
        )
    except Exception as exc:  # noqa: BLE001 - the row records it
        settle("the upgrade could not be moved into the scene: " + str(exc)[:120])
        return

    warnings = []
    for old in old_files:
        old_file_id = str(old.get("id") or "")
        if not old_file_id or old_file_id == file_id:
            continue
        old_path = str(old.get("path") or "")
        mapped = importer.map_path(old_path, mapping)
        on_disk = (
            importer.filesystem_path(mapped, info.get("workingDir"))
            if mapped
            else ""
        )
        if on_disk and os.path.exists(on_disk):
            warnings.append("the old file still exists: " + old_path)
            continue
        try:
            stash.graphql(DESTROY_FILES, {"ids": [old_file_id]})
        except Exception as exc:  # noqa: BLE001 - keep the entry, say why
            warnings.append(
                "the old file entry could not be removed: " + str(exc)[:80]
            )
    downloads.update(
        conn,
        key,
        {
            "status": "imported",
            "content_path": target,
            "external_path": path,
            "external_size": size,
            "upgraded_at": now,
            "checked_at": now,
            "warnings": json.dumps(warnings, ensure_ascii=False)
            if warnings
            else "[]",
            "error": "",
        },
    )


def refresh(conn, stash=None):
    """One pass over the Whisparr rows; returns whether any row is still moving."""
    rows = [
        row
        for row in downloads.listing(conn)
        if row["provider"] == "whisparr" and row["status"] in WATCHED
    ]
    if not rows:
        return False
    cfg = stash.config() if stash is not None else {}
    if not whisparr_service.enabled(cfg) or not whisparr_service.configured(cfg):
        return False
    try:
        queue_entries = whisparr_service.queue(cfg)
        movies = whisparr_service.movies(cfg)
    except PluginError as exc:
        log.warn(
            "Whisparr poll: {} ({})".format(exc.code, ", ".join(exc.params))
        )
        return True

    by_movie = {
        str(entry.get("id")): entry
        for entry in movies
        if entry.get("id") is not None
    }
    queued = {}
    for entry in queue_entries:
        movie_id = entry.get("movieId")
        if movie_id is not None:
            queued[str(movie_id)] = entry

    now = db.now_ms()
    today = datetime.date.today().isoformat()
    auto_scan = settings_service.auto_scan(cfg)
    roots = whisparr_mapping.parse_roots(
        settings_service.text(cfg, "whisparrRoots")
    )
    moving = False
    for row in rows:
        movie_id = str(row.get("external_id") or "")
        if not movie_id:
            continue
        movie = by_movie.get(movie_id)
        if movie is None:
            # The movie is gone from Whisparr: nothing is watching this row.
            # A row whose scene is in the library keeps its success — an
            # upgrade in flight settles back to imported — and only stops the
            # upgrade watch; every other row fails, because the request can
            # never continue.
            values = {"state": "movie-gone", "checked_at": now}
            if row["status"] in IN_LIBRARY:
                values["track_upgrades"] = 0
                if row["status"] == "upgrading":
                    values["status"] = "imported"
            else:
                values.update(
                    {
                        "status": "error",
                        "error": "movie gone",
                        "queue_id": "",
                    }
                )
            downloads.update(conn, row["scene_key"], values)
            continue
        entry = queued.get(movie_id)
        if entry is not None:
            values = _queue_values(entry)
            if row["status"] in IN_LIBRARY:
                # The scene is in the library; this entry is its upgrade
                # downloading. The file branch below swaps the new file when
                # the entry clears.
                values["status"] = "upgrading"
                # `warnings` on an imported row is the import result; the
                # queue's messages are not part of it.
                values.pop("warnings", None)
            values["checked_at"] = now
            downloads.update(conn, row["scene_key"], values)
            moving = True
            continue

        path = whisparr_service.movie_file(movie)
        size = _file_size(movie)
        if path:
            if row["status"] in IN_LIBRARY:
                baseline = str(row.get("external_path") or "")
                changed = bool(
                    baseline
                    and (
                        path != baseline
                        or (
                            size
                            and row.get("external_size")
                            and size != row.get("external_size")
                        )
                    )
                )
                if changed and row.get("track_upgrades"):
                    _upgrade(
                        conn,
                        stash,
                        row,
                        path,
                        size,
                        whisparr_mapping.mapping_for(
                            path,
                            roots,
                            (row.get("path_from"), row.get("path_to")),
                        ),
                        now,
                        auto_scan,
                    )
                    moving = True
                    continue
                values = {"checked_at": now}
                if row["status"] == "upgrading":
                    # The upgrade entry is gone without a new file; settle on
                    # the scene that is still imported.
                    values["status"] = "imported"
                if not baseline:
                    values.update(
                        {"external_path": path, "external_size": size}
                    )
                downloads.update(conn, row["scene_key"], values)
                continue
            if row["status"] in ("done", "importing"):
                values = {"checked_at": now}
                if not row.get("external_path"):
                    values.update(
                        {"external_path": path, "external_size": size}
                    )
                downloads.update(conn, row["scene_key"], values)
                moving = moving or row["status"] == "importing"
                continue
            import_enabled = int(row.get("import_enabled", 1) or 0)
            status = "importing" if auto_scan and import_enabled else "done"
            downloads.update(
                conn,
                row["scene_key"],
                {
                    "status": status,
                    "content_path": path,
                    "external_path": path,
                    "external_size": size,
                    "completed_at": now,
                    "checked_at": now,
                    "error": "",
                    "warnings": "[]",
                },
            )
            moving = moving or status == "importing"
            continue

        if row["status"] == "upgrading":
            # The upgrade's entry is gone and the movie has no file: it did
            # not land; the scene stays the imported one.
            downloads.update(
                conn,
                row["scene_key"],
                {"status": "imported", "checked_at": now},
            )
            continue

        release = _release_date(conn, row["scene_key"])
        if not _released(release, today):
            downloads.update(
                conn,
                row["scene_key"],
                {"status": "waiting_release", "checked_at": now},
            )
            moving = True
            continue
        if row["status"] == "no_release":
            downloads.update(conn, row["scene_key"], {"checked_at": now})
            moving = True
            continue
        status = (
            "searching"
            if not _past_grace(release, row.get("added_at"), now)
            else "no_release"
        )
        downloads.update(
            conn,
            row["scene_key"],
            {"status": status, "checked_at": now},
        )
        moving = True
    return moving
