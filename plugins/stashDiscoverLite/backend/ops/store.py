"""The one op registry.

A handler takes `(conn, payload, plugin_dir)` and returns the object the
frontend receives. Registering them in a dict rather than an if-chain means
the full surface is one readable list, and a test can assert that every op the
frontend calls is in it.

The background work is not here: `Sync` and `Scan` are Stash plugin tasks
(`ops/tasks.py`) and `sync.daemon` only starts or stops the heartbeat.
"""

import importlib

# What an op's process needs before the handler runs, as one word per need:
# `stash` hands the handler the Stash client this process was started with,
# `scrapers` loads the rule chain once (the order and the disabled list).
STASH = "stash"
SCRAPERS = "scrapers"


def _subscribed_ids(payload, stash):
    """The followed performers, studios and tags on the payload's endpoint.

    The subscription is Stash's custom field, so it is read here rather than
    kept in our store: there is one source of truth and no mirror to keep
    fresh. The caller (the page) never supplies the ids.
    """
    from ..services import subscriptions as subscriptions_service

    endpoint = str(payload.get("endpoint") or "").strip().lower()
    performers = []
    studios = []
    tags = []
    if stash is None:
        return performers, studios, tags
    for row in subscriptions_service.subscribed(stash):
        if endpoint and str(row.get("endpoint") or "").lower() != endpoint:
            continue
        kind = str(row.get("entity_type") or "").lower()
        if kind == "studio":
            studios.append(row.get("stash_id"))
        elif kind == "tag":
            tags.append(row.get("stash_id"))
        else:
            performers.append(row.get("stash_id"))
    return performers, studios, tags


def catalog_scenes(conn, payload, plugin_dir=None, stash=None):
    """`catalog.scenes`, reconciled first when the read is "missing" only.

    "Missing" is answered from the ownership mirror; a read that asks for it
    ensures the mirror describes the library as it is now. Other reads are a
    plain local query and never touch Stash.

    `subscribed_only` narrows the read to the entities the reader follows; the
    ids come from Stash, not from the page.
    """
    from ..store import criteria as criteria_filter
    from . import entities, owned

    # A quick read is the page's first paint: it answers from the rows the
    # store already holds and skips the mirrors the normal read refreshes,
    # so one SELECT is all the reader waits for.
    quick = payload.get("quick") is True
    owned_state = None
    if not quick and (
        payload.get("missing_only") is True
        or payload.get("include_owned") is True
        or criteria_filter.owned_requested(payload.get("criteria"))
    ):
        owned_state = owned.refresh(conn, payload, plugin_dir, stash=stash)
        entities.refresh(conn, payload, plugin_dir, stash=stash)
    if payload.get("subscribed_only") is True:
        performers, studios, tags = _subscribed_ids(payload, stash)
        payload = dict(
            payload,
            performer_ids=performers,
            studio_ids=studios,
            tag_ids=tags,
        )
    from ..store import catalog

    result = catalog.scenes(conn, payload, plugin_dir)
    if not quick:
        from . import local_covers

        local_covers.attach(stash, result.get("scenes") or [])
    if owned_state is not None:
        # The page shows what this read actually knew: a failed refresh leaves
        # the old mirror answering, and the caller marks its numbers with it.
        result["owned"] = owned_state
    return result


def catalog_scene(conn, payload, plugin_dir=None, stash=None):
    """`catalog.scene`, plus the library's own cover for an owned row.

    The dialog reads this row when it opens and again on refresh. A refresh
    replaces its slide list with this answer, so the local cover has to ride
    along here exactly as it does on a list read.
    """
    from ..store.catalog import read as catalog_read

    result = catalog_read.scene(conn, payload, plugin_dir)
    if result.get("scene") is not None and stash is not None:
        from . import local_covers

        local_covers.attach(stash, [result["scene"]])
    return result


def catalog_entities(conn, payload, plugin_dir=None, stash=None):
    """`catalog.entities`, with the subscription slice resolved when asked.

    The browser cannot name the followed entities — the subscription is a
    custom field on the library record, and only this process can read Stash —
    so a picker over the subscription feed asks for `subscribed_only` and the
    ids are resolved here, exactly as the feed's own scene read does.

    The library's own names are read once per request (the same query that
    says which rows are linked). They let the picker label a row the way the
    cards do and search by that label; `catalog.entities` receives the ids
    whose local name matches the term, so the match happens before its LIMIT.
    """
    if payload.get("subscribed_only") is True:
        performers, studios, tags = _subscribed_ids(payload, stash)
        payload = dict(
            payload,
            performer_ids=performers,
            studio_ids=studios,
            tag_ids=tags,
        )
    from ..services import library as library_service
    from ..store import catalog

    index = library_service.library_index(
        stash, payload.get("endpoint"), str(payload.get("kind") or "")
    )
    if index is not None:
        query = str(payload.get("q") or "").strip().casefold()
        if query:
            # The reader searches by the name the picker and the cards show.
            local_ids = [
                box_id
                for box_id, info in index.items()
                if query in info["name"].casefold()
            ]
            if local_ids:
                payload = dict(payload, local_ids=local_ids)
    # A merged local record is one picker row: the query groups its box ids
    # together through this map, and the row's id becomes the box ids it
    # covers, so the criterion matches all of them.
    local_map = (
        {box_id: info["id"] for box_id, info in index.items()}
        if index is not None
        else None
    )
    rows = catalog.entities(conn, payload, plugin_dir, local_map=local_map)
    if index is None:
        return rows
    groups = {}
    for info in index.values():
        groups.setdefault(info["id"], info)
    for row in rows:
        key = str(row.get("id") or "")
        if key.startswith("local:"):
            info = groups.get(key[len("local:"):])
            if info:
                row["id"] = ",".join(info["ids"])
                row["local_name"] = info["name"]
                row["in_library"] = True
                continue
        row["in_library"] = key.strip().lower() in index
    return rows


def subscription_counts(conn, payload, _plugin_dir=None, stash=None):
    """Subscribed performers, studios and tags per source.

    Counted from the rows the sync itself walks (`services.subscriptions`):
    one row per (entity, source) link, grouped here so the settings page does
    not have to page Stash's whole library itself.
    """
    from ..services import subscriptions as subscriptions_service

    if stash is None:
        return {"counts": []}
    counts = {}
    for row in subscriptions_service.subscribed(stash):
        endpoint = str(row.get("endpoint") or "").strip().lower()
        if not endpoint:
            continue
        bucket = counts.setdefault(
            endpoint,
            {"endpoint": endpoint, "performers": 0, "studios": 0, "tags": 0},
        )
        kind = str(row.get("entity_type") or "").strip().lower()
        if kind == "studio":
            bucket["studios"] += 1
        elif kind == "tag":
            bucket["tags"] += 1
        else:
            bucket["performers"] += 1
    return {"counts": [counts[endpoint] for endpoint in sorted(counts)]}


def sync_status(conn, payload, _plugin_dir=None, stash=None):
    """The page-open due check: is the subscription feed due?

    The interval is `recentRefreshHours`, the clock the daemon and `Sync`
    read too. `syncEnabled` governs the heartbeat only. Opening a Stash page
    still asks this for the backend-health check, but only the Discover page
    dispatches `Sync` from the answer; browsing the library does not start a
    crawl.
    """
    from ..core import settings as settings_service
    from ..store import db, sync_state, sync_summary

    interval = payload.get("interval_ms")
    if not isinstance(interval, int) or interval <= 0:
        hours = payload.get("refresh_hours")
        if not isinstance(hours, int) or hours <= 0:
            # The same clock the daemon and `Sync` read. The payload's two
            # keys stay as explicit overrides; the page sends neither.
            reader = getattr(stash, "config", None)
            cfg = reader() if callable(reader) else {}
            hours = settings_service.int_setting(cfg, "recentRefreshHours")
        interval = hours * 60 * 60 * 1000
    clocks = sync_state.clocks(conn)
    keys = sorted(key for key in clocks if key.startswith("recent:"))
    # Groups that have only ever failed keep a `failed:` clock and no
    # `recent:` one: the refresh menu must still see them as subscribed.
    failed_keys = sorted(key for key in clocks if key.startswith("failed:"))
    now = db.now_ms()
    # "Last sync" is the last pass, not the oldest group's clock — one stale
    # group (or an unsubscribed one, before the prune) would otherwise say the
    # sync had stopped. An empty pass stamps it too, which is what settles this
    # check on an install with nothing subscribed. Older stores have no `last`
    # row, so the oldest group is still the fallback.
    oldest = min(
        (sync_state.get(conn, key) for key in keys), default=None
    )
    last = sync_state.get(conn, sync_state.LAST_PASS_KEY)
    # The question itself is `sync_state.any_due`: the scheduler and `Sync` ask
    # it
    # too, and one copy keeps the three answers from drifting apart.
    due = sync_state.any_due(conn, interval, now)
    at = last or oldest or 0
    return {
        "due": due,
        "at": at,
        "age_ms": None if not at else now - at,
        "keys": keys,
        "failed_keys": failed_keys,
        "summary": sync_summary.read(conn),
    }


def _clear_media_files(plugin_dir):
    """Remove the files behind the three cache ledgers; returns their counts.

    The ledgers are dropped with the tables; without this their files would
    stay under `assets/cache/` with nothing naming them.
    """
    import os

    from ..services import images as image_service

    root = os.path.join(image_service.asset_root(plugin_dir), "cache")
    removed = {"images": 0, "shots": 0, "trailers": 0}
    for key, sub in (("images", ""), ("shots", "shots"), ("trailers", "trailers")):
        folder = os.path.join(root, sub) if sub else root
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for entry in entries:
            path = os.path.join(folder, entry)
            if not os.path.isfile(path):
                continue
            try:
                os.remove(path)
                removed[key] += 1
            except OSError:
                pass
    return removed


def debug_reset(conn, payload, plugin_dir=None):
    """Drop every business table and recreate the schema.

    There is no UI for this: the catalog is a cache, and "clear it" is a
    debugging action, not a product one. The tables include the request log
    (`box_requests`/`request_results`), so those records go with the reset.
    `images: true` also removes the cached media files behind the image, shot
    and trailer ledgers, not just the rows.
    """
    from ..store import schema

    payload = payload if isinstance(payload, dict) else {}
    drop_files = payload.get("images") is True
    schema.reset(conn)
    removed = {"images": 0, "shots": 0, "trailers": 0}
    if drop_files and plugin_dir:
        removed = _clear_media_files(plugin_dir)
    return {"ok": True, "version": schema.SCHEMA_VERSION, **removed}


# Op -> (module, attribute, needs). `None` as the module means "defined in
# this file"; `needs` is empty for an op that reads only the store. Resolved on
# the call, not at import: a process answers one op, and importing every store
# and op module for all of them is what a cold start used to cost. Tests assert
# the names; the frontend's ops are all here.
OPS = {
    "catalog.scenes": (None, "catalog_scenes", {STASH}),
    "catalog.stream": ("backend.ops.streams", "stream", {STASH, SCRAPERS}),
    "catalog.latest": ("backend.ops.streams", "latest", {STASH, SCRAPERS}),
    "downloader.categories": ("backend.ops.push", "categories", {STASH}),
    # The search upserts rows whose `shots_status` reads the scraper chain.
    "catalog.search": ("backend.ops.source_search", "run", {STASH, SCRAPERS}),
    "backup.create": ("backend.ops.backup", "create", frozenset()),
    "backup.cleanup": ("backend.ops.backup", "cleanup", frozenset()),
    "backup.target": ("backend.ops.backup", "target", {STASH}),
    "backup.export": ("backend.ops.backup", "export", {STASH}),
    "backup.list": ("backend.ops.backup", "list_snapshots", {STASH}),
    "backup.restore": ("backend.ops.backup", "restore", {STASH}),
    "catalog.scene": (None, "catalog_scene", {STASH}),
    "catalog.entities": (None, "catalog_entities", {STASH}),
    "performers.linked": ("backend.ops.performers", "linked", {STASH}),
    "performers.list": ("backend.ops.performers", "list_performers", {STASH}),
    "performers.scenes": ("backend.ops.performers", "performer_scenes", {STASH}),
    "decisions.set": ("backend.store.decisions", "set_op", frozenset()),
    "decisions.clear": ("backend.store.decisions", "clear_op", frozenset()),
    "decisions.list": ("backend.store.decisions", "list_op", frozenset()),
    "shots.fetch": ("backend.store.shots", "fetch", {STASH, SCRAPERS}),
    "shots.cache": ("backend.store.cache.shot_cache", "ensure", {SCRAPERS}),
    "downloads.list": ("backend.ops.downloads", "list_rows", frozenset()),
    "downloads.clear": ("backend.ops.downloads", "clear_row", frozenset()),
    "downloads.import_now": ("backend.ops.downloads", "import_now", frozenset()),
    "downloads.files": ("backend.ops.downloads", "list_files", {STASH}),
    "downloads.pick_file": ("backend.ops.downloads", "pick_file", {STASH}),
    "downloads.refresh": ("backend.ops.downloads", "refresh_row", {STASH}),
    "scrapers.list": ("backend.ops.scrapers", "list_rules", {STASH, SCRAPERS}),
    "scrapers.check": ("backend.ops.scrapers", "check_rules", {STASH, SCRAPERS}),
    "trailer.ensure": ("backend.store.cache.trailers", "ensure", {STASH, SCRAPERS}),
    "entities.list": ("backend.ops.entities", "list_states", {STASH}),
    "entities.excluded": ("backend.ops.entities", "excluded", frozenset()),
    "entity.import": ("backend.services.importer", "import_entity", {STASH, SCRAPERS}),
    "image.ensure": ("backend.store.cache.images", "ensure", {SCRAPERS}),
    "box.refresh_scene": ("backend.ops.box_scene", "refresh_scene", {STASH, SCRAPERS}),
    "sources.list": ("backend.ops.source_list", "list_sources", {STASH}),
    "box.profile": ("backend.ops.box_profile", "profile", {STASH}),
    "box.studio": ("backend.ops.box_profile", "studio", {STASH}),
    "box.tag": ("backend.ops.box_profile", "tag", {STASH}),
    "subscriptions.counts": (None, "subscription_counts", {STASH}),
    "sync.daemon": ("backend.ops.daemons", "action", {STASH}),
    "media.daemon": ("backend.ops.daemons", "media_action", {STASH}),
    "sync.status": (None, "sync_status", {STASH}),
    "stats.box": ("backend.ops.stats", "box_stats", frozenset()),
    "stats.images": ("backend.ops.stats", "image_stats", frozenset()),
    "stats.media": ("backend.ops.stats", "media_stats", frozenset()),
    # The settings page's database section: what the file holds, and the
    # operations on it (see ops/maintenance.py).
    "db.stats": ("backend.ops.maintenance", "stats", frozenset()),
    "db.maintenance": ("backend.ops.maintenance", "maintenance", frozenset()),
    "db.clear": ("backend.ops.maintenance", "clear", frozenset()),
    "debug.reset": (None, "debug_reset", frozenset()),
}


def handler_for(op):
    """The handler for one op, importing only that op's module."""
    spec = OPS.get(op)
    if spec is None:
        return None
    module, attribute, _needs = spec
    if module is None:
        return globals().get(attribute)
    return getattr(importlib.import_module(module), attribute)


def run(op, payload, plugin_dir, stash=None):
    """Entry point used by the mode dispatcher."""
    from ..store import db, schema

    op = (op or "load").strip().lower()
    payload = payload if isinstance(payload, dict) else {}
    handler = handler_for(op)
    needs = (OPS.get(op) or (None, None, frozenset()))[2]

    conn = db.connect(db.db_path(plugin_dir))
    try:
        schema.ensure_schema(conn)
        if handler is None:
            raise ValueError("unknown store op: {}".format(op))
        if SCRAPERS in needs:
            from ..services import scrapers as scrapers_service

            scrapers_service.set_config(
                stash.config() if stash is not None else {}
            )
        if STASH in needs:
            return handler(conn, payload, plugin_dir, stash=stash)
        return handler(conn, payload, plugin_dir)
    finally:
        conn.close()
