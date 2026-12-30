"""One search on the source itself: the cards the term found.

The Discover page's search mode asks the source, not the catalog, so a film
the plugin has never crawled — nobody subscribed to its performer, no studio
page was opened — is still one query away. It uses the allowed `queryScenes`
scene query with either the `code` or the `title` criterion, chosen by `by`.
One request answers both the count and the page.

The source's answer is a date-ordered window of at most 100 rows. It is
stored in the catalog like any other source page and remembered as a window
(`search_window_rows`), so the pane's filters, order and pages are the same
store read every other list uses: `catalog.scenes` restricted to the window's
ids. A submitted term replaces the window; a filter, sort or page turn reads
it, and a window the prune dropped falls back to a source query.
"""

from ..core.errors import PluginError
from ..services.source import capabilities, queries, sources
from ..services.source import client as box_service
from ..store import catalog, fields, search_windows
from ..store.sql import escape_like
from . import mirrors

# The source's per-page maximum, and the one-shot window the page draws from:
# the same page size every other source read uses.
PER_PAGE = queries.PER_PAGE


def _window_read(payload, endpoint, ids):
    """The store read's inputs for one window, with the page and order."""
    sort = str(payload.get("sort") or "").strip().lower() or "date"
    limit = payload.get("limit", PER_PAGE)
    if not isinstance(limit, int) or limit <= 0:
        limit = PER_PAGE
    offset = payload.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        offset = 0
    criteria = payload.get("criteria")
    base = {
        "endpoint": endpoint,
        "scene_ids": ids,
        "criteria": criteria if isinstance(criteria, dict) else {},
        "direction": payload.get("direction"),
        "seed": payload.get("seed"),
        "sort": sort,
        "offset": offset,
        "limit": limit,
    }
    return base, offset, limit


def run(conn, payload, plugin_dir=None, stash=None):
    payload = payload if isinstance(payload, dict) else {}
    endpoint = fields.part(payload, "endpoint")
    term = search_windows.normalize_term(payload.get("q"))
    field = search_windows.normalize_by(payload.get("by"))
    if not term:
        return {
            "endpoint": endpoint,
            "count": 0,
            "total": 0,
            "fetched": 0,
            "scenes": [],
        }

    boxes = sources.boxes_from(payload, stash)
    box = boxes.get(endpoint)
    if box is None:
        raise PluginError("source.notConfigured")

    # The field is part of the window identity: the same term searched by
    # code and by title answers different rows.
    term_key = search_windows.window_key(field, term)
    # A stored window answers filters, sorts and page turns without the
    # source, so the capability check belongs to the reads that ask it — a
    # blocked source must not take a local window read down with it.
    window = search_windows.get(conn, endpoint, term_key)
    if payload.get("refresh") is True or window is None:
        cap = capabilities.ensure(conn, endpoint, box)
        if not cap or cap["status"] != capabilities.SUPPORTED:
            raise PluginError(
                "source.unavailable",
                detail=capabilities.unavailable_detail(cap),
            )
        escaped = escape_like(term)
        criteria = (
            {"code": {"value": escaped, "modifier": "INCLUDES"}}
            if field == "code"
            else {"title": escaped}
        )
        scene_input = queries.scene_input(
            "search", 1, PER_PAGE, criteria=criteria
        )
        page = box_service.scene_page(
            box, scene_input, op="queryScenes.search"
        )
        rows = [row for row in queries.catalog_rows(page) if row.get("id")]
        if rows:
            catalog.upsert(
                conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir
            )
        window = search_windows.save(
            conn,
            endpoint,
            term_key,
            int(page.get("count") or 0),
            [row["id"] for row in rows],
        )
        search_windows.prune(conn, endpoint)
    ids = list(window["ids"])
    # The window read applies the library half and the ignored-entity
    # decisions from the same mirrors every other list reads.
    mirrors.refresh_read(conn, payload, plugin_dir, stash=stash)
    read, offset, limit = _window_read(payload, endpoint, ids)
    result = catalog.scenes(conn, read, plugin_dir)
    scenes = result.get("scenes") or []
    from . import local_covers

    local_covers.attach(stash, scenes)
    return {
        "endpoint": endpoint,
        # Rows the filters leave, the source's own count, and the window size:
        # the search pane's three numbers.
        "count": int(result.get("count") or 0),
        "total": int(window["total"] or 0),
        "fetched": len(ids),
        "offset": offset,
        "limit": limit,
        "scenes": scenes,
        "window_at": int(window["at"] or 0),
    }
