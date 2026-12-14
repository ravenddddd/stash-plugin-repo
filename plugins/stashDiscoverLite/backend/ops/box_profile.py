"""One performer's full profile, fetched when its page opens.

The catalog stores what a card needs; the extra fields (ethnicity, colours,
height, measurements, career) cost one source request per performer and are
only shown on the performer page. They are cached in the store for a week, so
opening the same page again is a local read.
"""

from ..core.errors import PluginError
from ..services.source import capabilities, sources
from ..services.source import client as box_service
from ..store import db, fields, profiles


def _full_profile(kind, conn, payload, stash, load, save, fetch):
    """One entity's full record: the stored answer, else the source's.

    The cache is keyed on `profile_at` alone: an entity with none of the extra
    fields stores an empty JSON object, and that is still a fresh answer. A
    gate that closed or a source that failed keeps the stored basics and says
    why — a source failure is not a page failure.
    """
    endpoint = fields.part(payload, "endpoint")
    entity_id = fields.entity_key(fields.text(payload, kind + "_id"))
    force = payload.get("force") is True

    stored = load(conn, endpoint, entity_id)
    now = db.now_ms()
    if not force and stored["at"] and now - stored["at"] < profiles.TTL_MS:
        return {kind: stored[kind], "cached": True}

    boxes = sources.boxes_from(payload, stash)
    box = boxes.get(endpoint)
    if box is None:
        raise PluginError("source.notConfigured")
    cap = capabilities.ensure(conn, endpoint, box)
    if not cap or cap["status"] != capabilities.SUPPORTED:
        return {
            kind: stored[kind],
            "cached": False,
            "error": capabilities.unavailable_detail(cap),
        }
    try:
        data = fetch(box, entity_id)
    except box_service.BoxError as error:
        return {kind: stored[kind], "cached": False, "error": error.message}
    if not isinstance(data, dict):
        return {kind: stored[kind], "cached": False}
    fresh = save(conn, endpoint, entity_id, data)
    return {kind: fresh[kind], "cached": False}


def profile(conn, payload, _plugin_dir=None, stash=None):
    """One performer's full profile, fetched when its page opens."""
    return _full_profile(
        "performer",
        conn,
        payload,
        stash,
        profiles.load,
        profiles.save,
        box_service.performer_detail,
    )


def studio(conn, payload, _plugin_dir=None, stash=None):
    """One studio's full record, fetched when its page opens."""
    return _full_profile(
        "studio",
        conn,
        payload,
        stash,
        profiles.load_studio,
        profiles.save_studio,
        box_service.studio_detail,
    )


def tag(conn, payload, _plugin_dir=None, stash=None):
    """One tag's full record, fetched when its page opens."""
    return _full_profile(
        "tag",
        conn,
        payload,
        stash,
        profiles.load_tag,
        profiles.save_tag,
        box_service.tag_detail,
    )
