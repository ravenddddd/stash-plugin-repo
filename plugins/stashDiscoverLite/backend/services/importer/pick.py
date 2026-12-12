"""The reader's manual choices around a row.

The picker lists the videos a failed row can take, records the chosen file,
and the catch-up refresh re-runs the metadata and generate steps on a row
that is already imported.
"""

import json
import os

from ...core.errors import PluginError
from ...store import db, downloads
from . import files, scan
from .entities import BoxAccess
from .metadata import apply_metadata, identify_options
from .rows import apply_policy_actions, box_row, split_key


def candidates(conn, stash, scene_key):
    """The row's videos for the manual picker, with best-effort durations."""
    row = downloads.get(conn, scene_key)
    reason = files.pickable(row)
    if reason:
        return {"error": reason}
    _target, local, reason = files.row_folder(conn, stash, row)
    if reason:
        return {"error": reason}
    entries = files.video_entries(stash, local)
    if not entries:
        return {"error": "no files"}
    entries.sort(key=lambda item: item["size"], reverse=True)
    entries = entries[:50]
    info = files.system_info(stash)
    ffprobe = files.ffprobe_binary(stash, info)
    for entry in entries:
        entry["duration"] = files.probe_duration(
            ffprobe, os.path.join(local, *entry["path"].split("/"))
        )
    return {"files": entries}


# Why a row's folder cannot take a manual pick, as the code the dialog words.


_FOLDER_ERRORS = {
    "no folder": "downloads.noFolder",
    "not in library": "downloads.notInLibrary",
    "missing": "downloads.folderMissing",
}


def choose_file(conn, stash, scene_key, relative):
    """Records the reader's manual file and queues the import for it.

    The path is checked against the row's own folder, not trusted: a crafted
    value must not make the importer scan a file elsewhere on the disk.
    """
    row = downloads.get(conn, scene_key)
    if row is None:
        raise PluginError("downloads.actionMissing")
    if not int(row.get("import_enabled", 1) or 0):
        raise PluginError("downloads.importDisabled")
    if row.get("status") in ("downloading", "untracked", "importing"):
        raise PluginError("downloads.notDone")
    _target, local, reason = files.row_folder(conn, stash, row)
    if reason:
        raise PluginError(_FOLDER_ERRORS[reason])
    relative = str(relative or "").replace("\\", "/").strip().lstrip("/")
    if not relative:
        raise PluginError("downloads.fileRequired")
    base = local if os.path.isdir(local) else os.path.dirname(local)
    base = os.path.realpath(base)
    full = os.path.realpath(os.path.join(base, *relative.split("/")))
    if os.path.commonpath([base, full]) != base:
        raise PluginError("downloads.fileOutside")
    if not os.path.isfile(full):
        raise PluginError("downloads.fileMissing")
    extension = relative.rsplit(".", 1)[-1].lower() if "." in relative else ""
    if extension not in files.video_extensions(stash):
        raise PluginError("downloads.fileNotVideo")
    downloads.update(
        conn,
        scene_key,
        {
            "import_file": relative,
            "status": "importing",
            "error": "",
            "checked_at": db.now_ms(),
        },
    )
    return downloads.get(conn, scene_key)


def refresh(conn, stash, scene_key, metadata=False, generate=False, plugin_dir=""):
    """Runs the catch-up import steps on a row that is already imported."""
    row = downloads.get(conn, scene_key)
    if row is None:
        raise PluginError("downloads.actionMissing")
    scene_id = str(row.get("local_id") or "")
    if row.get("status") != "imported" or not scene_id:
        raise PluginError("downloads.notImported")
    values = {}
    if metadata:
        endpoint, box_id = split_key(scene_key)
        box = box_row(conn, endpoint, box_id)
        if not box:
            raise RuntimeError("box row is gone")
        scene = scan.scene_by_id(stash, scene_id)
        if not scene:
            raise RuntimeError("scene is gone")
        options = {"metadata": True}
        options.update(identify_options(stash, endpoint))
        warnings = apply_metadata(
            conn,
            stash,
            BoxAccess(stash, conn),
            scene,
            box,
            endpoint,
            options,
            plugin_dir,
        )
        ok, reason = apply_policy_actions(stash, scene, row)
        if not ok:
            raise RuntimeError(reason)
        values["warnings"] = json.dumps(warnings, ensure_ascii=False)
        values["metadata_at"] = db.now_ms()
    if generate:
        flags = scan.generate_flags(stash)
        if not flags:
            raise PluginError("downloads.noGenerateFlags")
        payload = dict(flags)
        payload["sceneIDs"] = [scene_id]
        stash.graphql(
            "mutation($input:GenerateMetadataInput!){metadataGenerate(input:$input)}",
            {"input": payload},
        )
        values["generate_at"] = db.now_ms()
    if values:
        downloads.update(conn, scene_key, values)
    return downloads.get(conn, scene_key)
