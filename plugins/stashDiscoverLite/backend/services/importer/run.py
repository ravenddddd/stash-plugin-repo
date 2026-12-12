"""Import one completed download: pick its file, scan it, link and fill it.

The reader pushed a known stash-box scene, so the import knows exactly what
the file is supposed to be. It does not scan a folder blindly:

1. the folder is translated from the downloader's mount into Stash's
   configured library spelling (`/downloads/sdl-A` -> `data/sdl-A`);
2. the videos under it are listed and probed with the same ffprobe Stash uses;
3. the one whose duration matches the box row is chosen — ads and extras are
   never scanned, and a file that does not agree is never linked;
4. only that file goes through Stash's own `metadataScan`, with the reader's
   saved scan settings, and the scene it produced receives the box metadata
   (missing fields only) plus the stash-box link.

It runs in the heartbeat, never as a Stash job: the job queue is serial, so a
job that waits for the scan it just queued would deadlock.
"""

import json
import os

from ...core import log
from ...store import db, downloads
from . import files, scan
from .entities import BoxAccess
from .metadata import apply_metadata, identify_options
from .rows import apply_policy_actions, box_row, fail_row, split_key


def run_one(
    conn,
    stash,
    scene_key,
    plugin_dir="",
    path_map=None,
    options=None,
    file="",
):
    """Imports one row; the row's status is the only state it keeps.

    `file` is the reader's manual choice from the picker, relative to the
    row's folder. It bypasses the duration match: the reader already decided
    which file is the scene, so only that file is scanned.
    """
    options = options or {}
    scene_key = str(scene_key or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    row = downloads.get(conn, scene_key)
    if row is None:
        return {"status": "missing"}
    if row["status"] in ("downloading", "untracked"):
        return {"status": "not done"}
    # The picker queues the import by writing `import_file`; the daemon only
    # names the row, so the file choice is read back here.
    file = str(file or row.get("import_file") or "").strip()

    # The qB path comes from its category, so the content path the poll read
    # is the exact file or folder; a folder-prefix mapping from before that
    # still works when the policy carries none.
    stored = str(row["content_path"] or "").rstrip("/\\")
    if not stored:
        stored = str(row["save_path"] or "").rstrip("/\\")
    if not stored:
        return fail_row(conn, scene_key, "no folder")
    row_from = str(row.get("path_from") or "")
    row_to = str(row.get("path_to") or "")
    mapping = (row_from, row_to) if (row_from or row_to) else path_map
    endpoint, box_id = split_key(scene_key)
    if not endpoint or not box_id:
        return fail_row(conn, scene_key, "bad scene key")
    box = box_row(conn, endpoint, box_id)
    expected = int(float(box.get("duration") or 0))

    target = files.library_path(
        files.map_path(stored, mapping), files.stash_paths(stash)
    )
    if not target:
        return fail_row(conn, scene_key, "not in library")

    downloads.update(
        conn,
        scene_key,
        {
            "status": "importing",
            "error": "",
            "warnings": "[]",
            "checked_at": db.now_ms(),
        },
    )
    try:
        info = files.system_info(stash)
        local = files.filesystem_path(target, info.get("workingDir"))
        manual = str(file or "").strip()
        if manual:
            # The reader named the file, so the box's duration is not needed:
            # a scene without one still gets its single chosen file scanned.
            if os.path.isdir(local):
                relative = manual.replace("\\", "/").lstrip("/")
                local_file = os.path.join(local, *relative.split("/"))
                scan_path = str(target).rstrip("/") + "/" + relative
            else:
                # The row's content path is a file already; the choice is it.
                local_file = local
                scan_path = target
            if not os.path.isfile(local_file):
                return fail_row(conn, scene_key, "missing")
            entries = [
                {
                    "path": local_file,
                    "size": os.path.getsize(local_file),
                    "scan": scan_path,
                }
            ]
            chosen, reason = entries, ""
            flags = scan.scan_flags(stash)
        else:
            if os.path.isfile(local):
                # A single-file torrent under a category can land directly in
                # the category folder; scanning that folder would sweep in
                # other torrents' files, so only this file is looked at.
                entries = [
                    {
                        "path": local,
                        "size": os.path.getsize(local),
                        "scan": target,
                    }
                ]
            else:
                if not os.path.isdir(local):
                    return fail_row(conn, scene_key, "missing")
                entries = files.videos(local, files.video_extensions(stash))
                if not entries:
                    return fail_row(conn, scene_key, "no files")
                # `path` is what this process can open; `scan` is the spelling
                # Stash's scan accepts (the configured library form).
                for entry in entries:
                    relative = os.path.relpath(entry["path"], local).replace("\\", "/")
                    entry["scan"] = str(target).rstrip("/") + "/" + relative
            ffprobe = files.ffprobe_binary(stash, info)
            for entry in entries:
                entry["duration"] = files.probe_duration(ffprobe, entry["path"])

            flags = scan.scan_flags(stash)
            chosen, reason = files.select_files(entries, expected)
            if not chosen and all(entry.get("duration") is None for entry in entries):
                # Nothing could be probed, so nothing can be verified.
                # Scanning the folder to find out would put every file in the
                # library before the match is known; the reader matches the
                # file by hand instead.
                return fail_row(conn, scene_key, "durations unreadable")
            if not chosen:
                return fail_row(conn, scene_key, reason)
        paths = [entry["scan"] for entry in chosen]
        job_id = scan.start_scan(stash, paths, flags)
        downloads.update(conn, scene_key, {"scan_job_id": str(job_id)})
        scan.wait_scan(stash, job_id)
        scene = scan.scene_for(scan.scenes_under(stash, paths[0]), paths)
        if scene is None:
            return fail_row(conn, scene_key, reason or "scene not found")

        access = BoxAccess(stash, conn)
        options = dict(options)
        options.update(identify_options(stash, endpoint))
        warnings = apply_metadata(
            conn, stash, access, scene, box, endpoint, options, plugin_dir
        )
        # The policy's own actions follow the metadata switch: with it off the
        # reader asked for a bare scan, and the grouping waits for the next
        # import attempt.
        if options.get("metadata"):
            ok, reason = apply_policy_actions(stash, scene, row)
            if not ok:
                return fail_row(conn, scene_key, reason)

        generated = False
        if options.get("generate"):
            flags = scan.generate_flags(stash)
            if flags:
                payload = dict(flags)
                payload["sceneIDs"] = [str(scene.get("id"))]
                stash.graphql(
                    "mutation($input:GenerateMetadataInput!)"
                    "{metadataGenerate(input:$input)}",
                    {"input": payload},
                )
                generated = True

        now = db.now_ms()
        scene_files = scene.get("files") or []
        content = str((scene_files[0] or {}).get("path") if scene_files else paths[0])
        values = {
            "status": "imported",
            "local_id": str(scene.get("id")),
            "content_path": content,
            "error": "",
            "warnings": json.dumps(warnings, ensure_ascii=False),
            "imported_at": now,
            "checked_at": now,
            "import_file": "",
            "scan_job_id": "",
        }
        if options.get("metadata"):
            values["metadata_at"] = now
        if generated:
            values["generate_at"] = now
        downloads.update(conn, scene_key, values)
        log.info("import {}: imported {}".format(scene_key, scene.get("id")))
        return {"status": "imported", "local_id": str(scene.get("id"))}
    except Exception as exc:  # noqa: BLE001 - the row records the failure
        return fail_row(conn, scene_key, str(exc) or "failed")
