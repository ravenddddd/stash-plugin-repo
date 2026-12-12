"""One scene re-read from its source, for the modal's refresh button.

The modal used to fetch the detail in the browser and send it back as a
catalog row. The source call and the row mapping both live on the server now,
so the browser makes no request to a source and only receives the card row the
refresh needs.
"""

from ..core import log
from ..core.errors import PluginError
from ..services.source import capabilities, sources
from ..services.source import client as box_service
from ..services.source.queries import catalog_rows
from ..store import catalog


def refresh_scene(conn, payload, plugin_dir=None, stash=None):
    """Re-read one scene from its source, store it, and return its card row."""
    endpoint = str(payload.get("endpoint") or "").strip()
    if not endpoint:
        raise ValueError("box.refresh_scene needs an endpoint")
    scene_id = str(payload.get("scene_id") or "").strip()
    if not scene_id:
        raise ValueError("box.refresh_scene needs a scene id")
    configured = None
    if stash is not None:
        # The page sends no key; the server resolves the source's own, and
        # the configured URL keeps the case the reader typed.
        configured = sources.boxes_from({}, stash).get(endpoint.lower())
    box = dict(configured or {"endpoint": endpoint.lower(), "url": endpoint})

    cap = capabilities.ensure(conn, endpoint, box)
    if not cap or cap["status"] != capabilities.SUPPORTED:
        raise PluginError(
            "source.unavailable",
            detail=capabilities.unavailable_detail(cap),
        )

    detail = box_service.scene_detail(box, scene_id)
    if not detail:
        raise PluginError("box.sceneNotFound")

    rows = catalog_rows({"scenes": [detail]})
    if not rows:
        raise PluginError("box.sceneNotFound")
    result = catalog.upsert(conn, {"endpoint": endpoint, "scenes": rows},
                            plugin_dir)
    if not result.get("upserted"):
        errors = result.get("errors") or []
        log.warn("box.refresh_scene: not stored: {}".format(errors or "?"))
        raise PluginError("box.sceneNotStored")

    return {"scene": catalog.card(conn, endpoint, rows[0]["id"], plugin_dir)}
