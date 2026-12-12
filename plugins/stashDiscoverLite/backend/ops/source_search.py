"""One search on the source itself: the cards the term found.

The Discover page's search mode asks the source, not the catalog, so a film
the plugin has never crawled — nobody subscribed to its performer, no studio
page was opened — is still one query away. `searchScenes` is the source's own
full-text search: every token is matched against the scene's title, code,
date, performers and studio (aliases included), and one request answers both
the count and the page.

The source's answer is a relevance-ordered window of at most 100 rows. It is
stored in the catalog like any other source page and remembered as a window
(`search_window_rows`), so the pane's filters, order and pages are the same
store read every other list uses: `catalog.scenes` restricted to the window's
ids. A submitted term replaces the window; a filter, sort or page turn reads
it, and a window the prune dropped falls back to a source search.
"""

from ..core.errors import PluginError
from ..services.source import capabilities, queries, sources
from ..services.source import client as box_service
from ..store import catalog, fields, search_windows
from ..store import criteria as criteria_filter
from . import entities, owned

# The source's per-page maximum, and the one-shot window the page draws from:
# the same page size every other source read uses.
PER_PAGE = queries.PER_PAGE


def _window_read(payload, endpoint, ids):
    """The store read's inputs for one window, with the page and order."""
    sort = str(payload.get("sort") or "").strip().lower()
    relevance = sort in ("", "relevance")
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
        # The source's order is the window's rank, which the store does not
        # know: the relevance branch reads the filtered set whole and slices
        # it after ordering by id.
        "sort": None if relevance else sort,
        "offset": 0 if relevance else offset,
        "limit": len(ids) if relevance else limit,
    }
    return base, relevance, offset, limit


def run(conn, payload, plugin_dir=None, stash=None):
    payload = payload if isinstance(payload, dict) else {}
    endpoint = fields.part(payload, "endpoint")
    term = fields.optional_text(payload.get("q"), 300).strip()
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

    # A stored window answers filters, sorts and page turns without the
    # source, so the capability check belongs to the reads that ask it — a
    # blocked source must not take a local window read down with it.
    window = search_windows.get(conn, endpoint, term)
    if payload.get("refresh") is True or window is None:
        cap = capabilities.ensure(conn, endpoint, box)
        if not cap or cap["status"] != capabilities.SUPPORTED:
            raise PluginError(
                "source.unavailable",
                detail=capabilities.unavailable_detail(cap),
            )
        page = box_service.search_scenes(box, term, per_page=PER_PAGE)
        rows = [row for row in queries.catalog_rows(page) if row.get("id")]
        if rows:
            catalog.upsert(
                conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir
            )
        window = search_windows.save(
            conn,
            endpoint,
            term,
            int(page.get("count") or 0),
            [row["id"] for row in rows],
        )
        search_windows.prune(conn, endpoint)
    ids = list(window["ids"])
    # The window read applies the library half and the ignored-entity
    # decisions from the same mirrors every other list reads. The store's
    # own op refreshes them first when the criteria ask; a search answers
    # the same criteria and has to do the same, or an owned or ignored row
    # the library gained since the last feed read still counts as missing.
    criteria = payload.get("criteria")
    if (
        payload.get("missing_only") is True
        or payload.get("include_owned") is True
        or criteria_filter.owned_requested(criteria)
    ):
        owned.refresh(conn, payload, plugin_dir, stash=stash)
        entities.refresh(conn, payload, plugin_dir, stash=stash)
    read, relevance, offset, limit = _window_read(payload, endpoint, ids)
    result = catalog.scenes(conn, read, plugin_dir)
    scenes = result.get("scenes") or []
    if relevance:
        # The source's relevance order: the window's rank, restored over the
        # filtered set before the page is sliced.
        by_id = {str(card.get("id")): card for card in scenes}
        ordered = [by_id[scene_id] for scene_id in ids if scene_id in by_id]
        scenes = ordered[offset:offset + limit]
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
    }
