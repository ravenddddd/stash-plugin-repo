"""Whisparr's settings-side operations: the connection check and its options.

The check answers the settings card with one object: the badge's state and
sentence, plus the lists the card's selects need (quality profiles, root
folders) and the plugin-side view of the path mapping. It is also the hard
gate for the integration: a Whisparr that is not v3, a root folder it does not
know, or a mapped path Stash cannot scan keeps the feature from being turned
on.

The values in the payload win over the saved settings: a field that was just
edited is what the reader expects to be tested.
"""

import json
import os
import time
import urllib.parse

from ..core import log
from ..core import settings as settings_service
from ..core import values as core_values
from ..core.errors import PluginError
from ..core.messages import message
from ..services import downloads_poll, importer, path_marker
from ..services.whisparr import client as whisparr_service
from ..services.whisparr import mapping as whisparr_mapping
from ..store import db, downloads, fields, schema
from ..store.mirrors import owned as owned_mirror

DEFAULT_TIMEOUT = 8

_HINTS = {
    "whisparr.versionUnsupported": "whisparr.versionUnsupportedHint",
}


def _ids(raw):
    """A stored id list as Whisparr spells ids (ints where they are numeric)."""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = []
    if not isinstance(data, list):
        return []
    ids = []
    for value in data:
        found = _profile_id(value)
        if found == "" or found in ids:
            continue
        ids.append(found)
    return ids


def _values(ctx):
    cfg = ctx.config or {}

    def pick(name, key):
        raw = ctx.raw_arg(name, None)
        return str(raw or "") if raw is not None else str(cfg.get(key) or "")

    roots = ctx.raw_arg("roots", None)
    if roots is None:
        roots = cfg.get("whisparrRoots")
    download_only = ctx.raw_arg("download_only", None)
    if download_only is None:
        download_only = cfg.get("whisparrDownloadOnly")
    return {
        "url": pick("url", "whisparrUrl").strip(),
        "key": pick("api_key", "whisparrApiKey").strip(),
        "profile": pick("quality_profile_id", "whisparrQualityProfileId").strip(),
        "roots": whisparr_mapping.parse_roots(roots),
        "download_only": core_values.truthy(download_only),
        "connection_only": core_values.truthy(
            ctx.raw_arg("connection_only", None)
        ),
    }


def _mapping(ctx, stash_path):
    """Whether `stash_path`, as Stash names it, can be scanned from here."""
    if not stash_path:
        return {"path": "", "exists": False, "in_library": False}
    stashes = importer.stash_paths(ctx.stash)
    info = importer.system_info(ctx.stash)
    path = importer.filesystem_path(stash_path, info.get("workingDir"))
    return {
        "path": path,
        "exists": bool(path) and os.path.exists(path),
        "in_library": bool(importer.library_path(stash_path, stashes)),
    }


def _message(exc):
    detail = message(exc.code, **exc.params)
    hint_code = _HINTS.get(exc.code)
    return detail, message(hint_code) if hint_code else None


def _ready(result, cfg, version, tested):
    result["tested"] = tested
    result["state"] = "ok"
    result["detail"] = message(
        "common.ready",
        host=whisparr_service.host(cfg),
        product="Whisparr",
        version=version,
    )
    return result


def test(ctx):
    values = _values(ctx)
    result = {
        "mode": "test_whisparr",
        "state": "fail",
        "detail": None,
        "hint": None,
        "checked_at": int(time.time() * 1000),
        "version": "",
        "quality_profiles": [],
        "root_folders": [],
        "tags": [],
        "mappings": [],
    }
    if not values["url"] or not values["key"]:
        result["detail"] = message(
            "common.missingConfig", product="Whisparr"
        )
        return result

    cfg = {"whisparrUrl": values["url"], "whisparrApiKey": values["key"]}
    timeout = DEFAULT_TIMEOUT
    try:
        system = whisparr_service.status(cfg, timeout=timeout)
        qualities = whisparr_service.quality_profiles(cfg, timeout=timeout)
        roots = whisparr_service.root_folders(cfg, timeout=timeout)
        labels = whisparr_service.tags(cfg, timeout=timeout)
    except PluginError as exc:
        result["detail"], result["hint"] = _message(exc)
        return result
    version = str(system.get("version") or "")
    result["version"] = version
    result["quality_profiles"] = [
        {"id": entry.get("id"), "name": str(entry.get("name") or "")}
        for entry in qualities
    ]
    result["root_folders"] = [
        {"path": str(entry.get("path") or ""), "freeSpace": entry.get("freeSpace")}
        for entry in roots
    ]
    result["tags"] = [
        {
            "id": entry.get("id"),
            "label": str(entry.get("label") or entry.get("name") or ""),
        }
        for entry in labels
    ]
    if not version.startswith("3."):
        result["detail"] = message(
            "whisparr.versionUnsupported", version=version or "?"
        )
        result["hint"] = message("whisparr.versionUnsupportedHint")
        return result
    if values["connection_only"]:
        return _ready(result, cfg, version, True)
    profile_ids = {str(entry["id"]) for entry in result["quality_profiles"]}
    if not values["profile"]:
        result["detail"] = message("whisparr.noProfile")
        return result
    if values["profile"] not in profile_ids:
        result["detail"] = message(
            "whisparr.profileUnknown", id=values["profile"]
        )
        return result
    if not values["roots"]:
        result["detail"] = message("whisparr.noRootFolder")
        return result
    root_paths = {entry["path"] for entry in result["root_folders"]}
    problems = []
    probeable = []
    skipped_probe = False

    def problem(code, **params):
        problems.append(message(code, **params))

    def fail_problems(hint=None):
        result["detail"] = problems
        if hint is not None:
            result["hint"] = hint
        return result

    download_only = values["download_only"]
    for entry in values["roots"]:
        mapping = _mapping(
            ctx, "" if download_only else entry["stash_path"]
        )
        row = {"root": entry["root"], **mapping}
        result["mappings"].append(row)
        if not entry["root"]:
            problem("whisparr.mappingRootMissing", path=entry["stash_path"])
        elif not download_only and not entry["stash_path"]:
            problem("whisparr.mappingMissing", root=entry["root"])
        elif entry["root"] not in root_paths and download_only:
            problem("whisparr.rootFolderUnknownBare", root=entry["root"])
        elif entry["root"] not in root_paths:
            problem(
                "whisparr.rootFolderUnknown",
                root=entry["root"],
                path=entry["stash_path"],
            )
        elif download_only:
            continue
        elif not mapping["exists"]:
            problem(
                "whisparr.mappingMissingPath",
                root=entry["root"],
                path=mapping["path"],
            )
        elif not mapping["in_library"]:
            problem(
                "whisparr.mappingNotLibrary",
                root=entry["root"],
                path=mapping["path"],
            )
        elif entry["probe"]:
            probeable.append(row)
        else:
            skipped_probe = True

    for mapping in probeable:
        try:
            visible, _, write_error = path_marker.probe(
                mapping["path"],
                lambda root=mapping["root"]: whisparr_service.filesystem_names(
                    cfg, root, timeout=timeout
                ),
            )
        except PluginError as exc:
            problem(
                "whisparr.mappingProbeFailed",
                root=mapping["root"],
                path=mapping["path"],
            )
            detail, hint = _message(exc)
            return fail_problems(hint or detail)
        if write_error:
            problem(
                "whisparr.mappingNoWrite",
                root=mapping["root"],
                path=mapping["path"],
            )
        elif not visible:
            problem(
                "whisparr.mappingNotVisible",
                root=mapping["root"],
                path=mapping["path"],
            )

    if problems:
        return fail_problems()

    return _ready(result, cfg, version, not skipped_probe)


def _saved(cfg):
    return {
        "profile": str(cfg.get("whisparrQualityProfileId") or "").strip(),
        "roots": whisparr_mapping.parse_roots(cfg.get("whisparrRoots")),
        "movie_tags": _ids(cfg.get("whisparrMovieTagIds")),
        "group_id": str(cfg.get("whisparrGroupId") or "").strip(),
        "group_name": str(cfg.get("whisparrGroupName") or "").strip(),
        "stash_tags": _ids(cfg.get("whisparrTagIds")),
        "download_only": settings_service.flag(
            cfg, "whisparrDownloadOnly", False
        ),
    }


def is_stashdb(endpoint):
    """Whisparr v3 identifies a scene by its StashDB id, nothing else."""
    try:
        host = urllib.parse.urlparse(str(endpoint or "")).hostname or ""
    except ValueError:
        return False
    return host.lower() == "stashdb.org"


def _relink(cfg, scene_key):
    """The Whisparr movie id for a row's StashDB scene, or ""."""
    endpoint, _, scene_id = str(scene_key or "").rpartition(":")
    if not endpoint or not scene_id or not is_stashdb(endpoint):
        return ""
    movie = whisparr_service.movie_by_stash_id(cfg, scene_id)
    if not movie:
        return ""
    return str(movie.get("id") or "")


def _policy(saved):
    """The import half of the policy, resolved once at push time.

    The Whisparr settings own this half: the default root mapping translates
    the file back to a Stash path, and the group and tags are the import
    actions configured beside it.
    """
    if saved["download_only"]:
        return {
            "profile": "",
            "pathFrom": "",
            "pathTo": "",
            "groupIds": "[]",
            "tagIds": "[]",
            "claimTag": "",
            "importEnabled": False,
        }
    root = saved["roots"][0]
    group_id = saved["group_id"]
    return {
        "profile": "",
        "pathFrom": root["root"],
        "pathTo": root["stash_path"],
        "groupIds": "[]" if not group_id else json.dumps([group_id]),
        "tagIds": json.dumps(saved["stash_tags"]),
        "claimTag": "",
        "importEnabled": True,
    }


def _title(ctx, scene_id):
    title = str(ctx.arg("title", "") or "").strip()
    code = str(ctx.arg("code", "") or "").strip()
    return title or code or str(scene_id)


def push(ctx):
    """Hand one StashDB scene to Whisparr and write its ledger row."""
    cfg = ctx.config or {}
    whisparr_service.require_enabled(cfg)
    saved = _saved(cfg)
    # The push dialog may override this one push; an absent argument keeps
    # the saved value, an empty one is a real choice (no group, no tags).
    root_arg = ctx.raw_arg("root", None)
    stash_arg = ctx.raw_arg("stash_path", None)
    if root_arg is not None or stash_arg is not None:
        saved["roots"] = [
            {
                "root": str(root_arg or "").strip(),
                "stash_path": str(stash_arg or "").strip(),
            }
        ]
    profile_arg = ctx.raw_arg("quality_profile_id", None)
    if profile_arg is not None:
        saved["profile"] = str(profile_arg).strip()
    movie_tags_arg = ctx.raw_arg("movie_tags", None)
    if movie_tags_arg is not None:
        saved["movie_tags"] = _ids(movie_tags_arg)
    group_id_arg = ctx.raw_arg("group_id", None)
    if group_id_arg is not None:
        saved["group_id"] = str(group_id_arg).strip()
    group_name_arg = ctx.raw_arg("group_name", None)
    if group_name_arg is not None:
        saved["group_name"] = str(group_name_arg).strip()
    tag_ids_arg = ctx.raw_arg("tag_ids", None)
    if tag_ids_arg is not None:
        saved["stash_tags"] = _ids(tag_ids_arg)
    if not saved["profile"]:
        raise PluginError("whisparr.noProfile")
    if not saved["roots"] or not saved["roots"][0]["root"]:
        raise PluginError("whisparr.noRootFolder")
    if not saved["download_only"] and not saved["roots"][0]["stash_path"]:
        raise PluginError(
            "whisparr.mappingMissing", root=saved["roots"][0]["root"]
        )

    endpoint = str(ctx.arg("endpoint", "") or "").strip()
    scene_id = str(ctx.arg("scene_id", "") or "").strip()
    if not endpoint or not scene_id:
        raise PluginError("whisparr.sceneMissing")
    if not is_stashdb(endpoint):
        raise PluginError("whisparr.notStashdb")

    scene_key = fields.stash_key(endpoint, scene_id)
    title = _title(ctx, scene_id)
    conn = db.connect(
        db.db_path(ctx.plugin_dir), page_cache_mb=db.SMALL_CACHE_MB
    )
    try:
        schema.ensure_schema(conn)
        active = downloads.active(conn, scene_key)
        if active is not None:
            if active["provider"] == "whisparr":
                return {
                    "mode": "push_whisparr",
                    "state": active["status"],
                    "movie_id": active["external_id"],
                    "tracked": True,
                }
            raise PluginError(
                "push.alreadyDownloading", downloadStatus=active["status"]
            )

        # The dialog's "owned" flag is the row it opened with; a scene
        # imported into Stash since then is in the mirror even if the dialog
        # still shows it as missing. Handing it to Whisparr would download it
        # again.
        if owned_mirror.is_owned(conn, scene_key):
            raise PluginError("push.alreadyOwned")

        root = saved["roots"][0]
        policy = _policy(saved)
        movie = whisparr_service.movie_by_stash_id(cfg, scene_id)
        if movie and whisparr_service.movie_file(movie):
            # Whisparr already imported it; only the Stash side is left.
            movie_id = str(movie.get("id") or "")
            whisparr_service.ensure_tags(cfg, movie, saved["movie_tags"])
            status = (
                "importing"
                if settings_service.auto_scan(cfg) and policy["importEnabled"]
                else "done"
            )
            downloads.record(
                conn,
                scene_key,
                "whisparr",
                whisparr_service.base_url(cfg),
                title,
                root["root"],
                status=status,
                policy=policy,
                external_id=movie_id,
                track_upgrades=True,
            )
            downloads.update(
                conn,
                scene_key,
                {
                    "content_path": whisparr_service.movie_file(movie),
                    "status": status,
                },
            )
            downloads_poll.wake(ctx.plugin_dir)
            return {
                "mode": "push_whisparr",
                "state": status,
                "movie_id": movie_id,
                "tracked": True,
            }

        if movie:
            movie_id = str(movie.get("id") or "")
            whisparr_service.ensure_tags(cfg, movie, saved["movie_tags"])
        else:
            added = whisparr_service.add_movie(
                cfg,
                {
                    "title": title,
                    "foreignId": scene_id,
                    "qualityProfileId": _profile_id(saved["profile"]),
                    "rootFolderPath": root["root"],
                    "monitored": True,
                    "tags": saved["movie_tags"],
                    "addOptions": {"searchForMovie": False},
                },
            )
            movie_id = str(added.get("id") or "")
        if not movie_id:
            raise PluginError("whisparr.movieMissing")
        command = whisparr_service.search_movie(
            cfg, _profile_id(movie_id)
        )
        command_id = ""
        if isinstance(command, dict):
            command_id = str(command.get("id") or "")

        downloads.record(
            conn,
            scene_key,
            "whisparr",
            whisparr_service.base_url(cfg),
            title,
            root["root"],
            status="requested",
            policy=policy,
            external_id=movie_id,
            track_upgrades=True,
        )
        if command_id:
            downloads.update(conn, scene_key, {"command_id": command_id})
        downloads_poll.wake(ctx.plugin_dir)
        return {
            "mode": "push_whisparr",
            "state": "requested",
            "movie_id": movie_id,
            "tracked": True,
        }
    finally:
        conn.close()


def _profile_id(value):
    text = str(value or "").strip()
    try:
        return int(text)
    except ValueError:
        return text


# A row's own status while the download it owns is still running. A completed
# row (`done`, `importing`, `imported`) is not stopped through the queue: the
# torrent removal deletes its data, and a finished download has nothing left to
# stop.
_ACTIVE_ROW_STATUSES = frozenset({
    "downloading",
    "requested",
    "searching",
    "waiting_release",
    "upgrading",
})


def _movie_queue_entries(cfg, movie_id):
    """One movie's queue entries, or None when the queue cannot be read."""
    try:
        entries = whisparr_service.queue(cfg)
    except Exception as error:  # noqa: BLE001 - the caller has a fallback
        log.warn("whisparr queue lookup failed: {}".format(error))
        return None
    return [
        entry
        for entry in entries
        if str(entry.get("movieId")) == str(movie_id)
    ]


def _queue_ids(cfg, row, movie_id):
    """The active queue entries a movie owns.

    Only entries with data left are returned: a completed download sitting in
    Whisparr's queue awaits import, and removing the movie would delete data
    the reader may still want. A queue that cannot be read falls back to the id
    the row remembers, and only while the row itself still looks active.
    """
    known = str(row.get("queue_id") or "").strip()
    if movie_id:
        entries = _movie_queue_entries(cfg, movie_id)
        if entries is not None:
            return [
                str(entry.get("id") or "").strip()
                for entry in entries
                if _still_downloading(entry)
                and str(entry.get("id") or "").strip()
            ]
    status = str(row.get("status") or "").strip().lower()
    return [known] if known and status in _ACTIVE_ROW_STATUSES else []


def _still_downloading(entry):
    """Whether a queue entry still has data to fetch."""
    return float(entry.get("sizeleft") or 0) > 0


def action(ctx):
    """Cancel, retry or remove one Whisparr row."""
    cfg = ctx.config or {}
    whisparr_service.require_enabled(cfg)
    scene_key = str(ctx.arg("scene_key", "") or "").strip()
    what = str(ctx.arg("action", "") or "").strip().lower()
    if not scene_key:
        raise PluginError("whisparr.sceneMissing")
    conn = db.connect(
        db.db_path(ctx.plugin_dir), page_cache_mb=db.SMALL_CACHE_MB
    )
    try:
        schema.ensure_schema(conn)
        row = downloads.get(conn, scene_key)
        if row is None or row["provider"] != "whisparr":
            raise PluginError("whisparr.rowMissing")
        movie_id = str(row["external_id"] or "")
        now = db.now_ms()
        if what == "cancel":
            queue_id = str(row["queue_id"] or "")
            if not queue_id and movie_id:
                entries = _movie_queue_entries(cfg, movie_id) or []
                queue_id = str((entries[0] if entries else {}).get("id") or "")
            if queue_id:
                whisparr_service.remove_queue_entry(cfg, queue_id)
            if movie_id:
                whisparr_service.set_monitored(
                    cfg, _profile_id(movie_id), False
                )
            # Cancelling an upgrade stops the transfer; the scene itself is
            # still imported and keeps its row.
            status = (
                "imported" if row["status"] == "upgrading" else "cancelled"
            )
            downloads.update(
                conn,
                scene_key,
                {
                    "status": status,
                    "queue_id": "",
                    "error": "",
                    "checked_at": now,
                },
            )
            return {"mode": "whisparr_action", "state": status}
        if what == "remove":
            if not movie_id:
                raise PluginError("whisparr.movieMissing")
            delete_files = ctx.arg("files", False) is True
            # The movie delete does not touch the download client's queue. A
            # running torrent would finish with no movie to import it, so its
            # entries are stopped first; a failed stop still lets the movie go.
            queue_failed = False
            for queue_id in _queue_ids(cfg, row, movie_id):
                try:
                    whisparr_service.remove_queue_entry(cfg, queue_id)
                except Exception as error:  # noqa: BLE001 - the movie still goes
                    queue_failed = True
                    log.warn(
                        "whisparr queue removal failed: {}".format(error)
                    )
            # A movie that is already gone has nothing left to delete; the
            # ledger row still goes.
            if whisparr_service.movie(cfg, _profile_id(movie_id)):
                whisparr_service.remove_movie(
                    cfg, _profile_id(movie_id), delete_files
                )
            downloads.clear(conn, scene_key)
            return {
                "mode": "whisparr_action",
                "state": "removed",
                "queue_failed": queue_failed,
            }
        if what == "retry":
            if str(row.get("error") or "") == "movie gone":
                # The movie record vanished from Whisparr (deleted, or re-added
                # with a new id). Resolve it again by its StashDB id before the
                # ordinary retry; a movie that is still absent fails here.
                movie_id = _relink(cfg, scene_key)
                if not movie_id:
                    raise PluginError("whisparr.relinkMissing")
                downloads.update(
                    conn, scene_key, {"external_id": movie_id}
                )
            if not movie_id:
                raise PluginError("whisparr.movieMissing")
            whisparr_service.set_monitored(cfg, _profile_id(movie_id), True)
            command = whisparr_service.search_movie(
                cfg, _profile_id(movie_id)
            )
            command_id = ""
            if isinstance(command, dict):
                command_id = str(command.get("id") or "")
            downloads.update(
                conn,
                scene_key,
                {
                    "status": "requested",
                    "command_id": command_id,
                    "error": "",
                    "warnings": "[]",
                    "checked_at": now,
                },
            )
            return {"mode": "whisparr_action", "state": "requested"}
        raise PluginError("whisparr.actionUnknown", action=what)
    finally:
        conn.close()
