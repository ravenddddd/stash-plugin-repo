"""The library's own cover for the owned rows of one page.

A list's rows are the source's; a row the library owns can draw Stash's own
screenshot instead, which is the picture the reader already sees inside Stash.
The store read already resolved the local scene id while marking the row owned,
so this is one batched `findScenes(ids:)` for the page — only when the page has
owned rows, and only for the normal read (a quick paint answers from the store
alone).

The URL is stored as a path relative to the page's origin: Stash's answer
carries its external origin, and the plugin is served from that same origin.
"""

from ..core import log
from ..core.urls import asset_path

BATCH = 200
# One page's worth. A caller that asks for a whole listing (an entity read with
# no limit) keeps the source covers instead of walking every owned scene.
MAX_ROWS = 500


def _screenshots(stash, ids):
    """scene id → its screenshot path, from Stash in one batch."""
    covers = {}
    for start in range(0, len(ids), BATCH):
        chunk = ids[start:start + BATCH]
        data = stash.graphql(
            "query($ids:[ID!]!){findScenes(ids:$ids){scenes{id"
            " paths{screenshot}}}}",
            {"ids": chunk},
        ) or {}
        for scene in (data.get("findScenes") or {}).get("scenes") or []:
            cover = asset_path((scene.get("paths") or {}).get("screenshot"))
            if cover:
                covers[str(scene.get("id") or "")] = cover
    return covers


def attach(stash, scenes):
    """Add `local_cover` to the owned rows of a page, in place."""
    if not scenes or stash is None:
        return
    ids = [
        str(row.get("local_scene_id") or "")
        for row in scenes
        if row.get("state") == "owned"
    ]
    ids = [local_id for local_id in dict.fromkeys(ids) if local_id]
    if not ids or len(ids) > MAX_ROWS:
        return
    try:
        covers = _screenshots(stash, ids)
    except Exception as error:  # noqa: BLE001 - a cover is not worth a failure
        log.warn("owned covers unavailable: {}".format(error))
        return
    for row in scenes:
        if row.get("state") != "owned" or row.get("local_cover"):
            continue
        cover = covers.get(str(row.get("local_scene_id") or ""))
        if cover:
            row["local_cover"] = cover
