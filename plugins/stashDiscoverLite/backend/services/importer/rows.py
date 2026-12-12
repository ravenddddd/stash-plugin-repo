"""The ledger row's own state: its scene key, its actions, and its failure.

The row is what the import reads and writes; none of these helpers touch
the filesystem or the source.
"""

import json

from ...core import log
from ...store import catalog, db, downloads


def split_key(scene_key):
    at = str(scene_key or "").rfind(":")
    if at <= 0:
        return "", ""
    return scene_key[:at], scene_key[at + 1 :]


def fail_row(conn, scene_key, reason):
    """Leaves the row as "downloaded, needs a look" with the reason."""
    downloads.update(
        conn,
        scene_key,
        {
            "status": "done",
            "error": str(reason or "failed")[:200],
            "warnings": "[]",
            "checked_at": db.now_ms(),
            "import_file": "",
            "scan_job_id": "",
        },
    )
    log.warn("import {}: {}".format(scene_key, str(reason or "failed")[:200]))
    return {"status": "error", "error": str(reason or "failed")[:200]}


def box_row(conn, endpoint, box_id):
    result = catalog.scene(conn, {"endpoint": endpoint, "scene_id": box_id})
    row = (result or {}).get("scene") or {}
    if row:
        row["_id"] = box_id
    return row


_ACTION_MISSING = ("group missing", "tag missing")


def _row_actions(row):
    """The policy's import actions as recorded at push time.

    `group_id` is a JSON array; a row pushed before the list change holds one
    id as plain text, which is read as a one-item list.
    """
    raw_group = str((row or {}).get("group_id") or "").strip()
    try:
        groups = json.loads(raw_group) if raw_group else []
    except ValueError:
        groups = [raw_group]
    if not isinstance(groups, list):
        groups = [groups]
    group_ids = list(
        dict.fromkeys(
            str(item).strip()
            for item in groups
            if isinstance(item, (str, int)) and str(item).strip()
        )
    )
    try:
        raw = json.loads((row or {}).get("tag_ids") or "[]")
    except ValueError:
        raw = []
    tag_ids = [str(item).strip() for item in raw if str(item).strip()]
    return group_ids, tag_ids


def _scene_links(stash, scene_id):
    """The scene's group memberships and tags, for a merge rather than a wipe.

    A membership is `(group id, scene_index)`: the update sends the whole
    `groups` list, and an index left out is written as NULL, which reorders
    a multi-part group.
    """
    data = (
        stash.graphql(
            "query($id:ID!){findScene(id:$id){groups{group{id} scene_index} tags{id}}}",
            {"id": str(scene_id)},
        )
        or {}
    )
    scene = data.get("findScene") or {}
    groups = [
        (
            str(((entry or {}).get("group") or {}).get("id") or ""),
            (entry or {}).get("scene_index"),
        )
        for entry in scene.get("groups") or []
    ]
    tags = [str((entry or {}).get("id") or "") for entry in scene.get("tags") or []]
    return [item for item in groups if item[0]], [item for item in tags if item]


def apply_policy_actions(stash, scene, row):
    """Adds the policy's group and tags after the metadata patch.

    A group or tag deleted since the push fails the first import so the reader
    sees it; a retry (the row's error names the missing kind) skips the missing
    entries with a warning instead of blocking the scene forever.
    """
    group_ids, tag_ids = _row_actions(row)
    if not group_ids and not tag_ids:
        return True, ""
    relax = str(row.get("error") or "") in _ACTION_MISSING
    scene_id = str(scene.get("id") or "")
    if not scene_id:
        return False, "no scene"
    if group_ids:
        data = (
            stash.graphql(
                "query($ids:[ID!]!){findGroups(ids:$ids){groups{id}}}",
                {"ids": group_ids},
            )
            or {}
        )
        found = {
            str((entry or {}).get("id") or "")
            for entry in (data.get("findGroups") or {}).get("groups") or []
        }
        missing = [group for group in group_ids if group not in found]
        if missing and not relax:
            return False, "group missing"
        if missing:
            log.warn("import: {} group(s) are gone; skipping them".format(len(missing)))
            group_ids = [group for group in group_ids if group in found]
    if tag_ids:
        data = (
            stash.graphql(
                "query($ids:[ID!]!){findTags(ids:$ids){tags{id}}}",
                {"ids": tag_ids},
            )
            or {}
        )
        found = {
            str((entry or {}).get("id") or "")
            for entry in (data.get("findTags") or {}).get("tags") or []
        }
        missing = [tag for tag in tag_ids if tag not in found]
        if missing and not relax:
            return False, "tag missing"
        if missing:
            log.warn("import: {} tag(s) are gone; skipping them".format(len(missing)))
            tag_ids = [tag for tag in tag_ids if tag in found]
    current_groups, current_tags = _scene_links(stash, scene_id)
    payload = {"id": scene_id}
    if tag_ids:
        merged = current_tags + [tag for tag in tag_ids if tag not in current_tags]
        if merged != current_tags:
            payload["tag_ids"] = merged
    member = {item[0] for item in current_groups}
    additions = [group for group in group_ids if group not in member]
    if additions:
        payload["groups"] = [
            {"group_id": existing, "scene_index": index}
            for existing, index in current_groups
        ] + [{"group_id": group} for group in additions]
    if len(payload) == 1:
        return True, ""
    stash.graphql(
        "mutation($input:SceneUpdateInput!){sceneUpdate(input:$input){id}}",
        {"input": payload},
    )
    return True, ""
