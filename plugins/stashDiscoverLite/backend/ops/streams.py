"""Source lists read on demand: trending, newest release, one entity.

Nothing here runs in the background. A view asks for a slice; this module
makes sure the source pages that slice needs are in the catalog, then reads
the catalog. `stream_state` remembers how many pages of each list are stored,
so the next request is a local query.

A stream is `trend`, `latest`, or `entity:<kind>:<box id>`. They share the
paging rules; only the query differs (`services/source/queries.scene_input`).
"""

import math
import time
from datetime import datetime

from ..core import settings as settings_service
from ..core import values
from ..core.errors import PluginError
from ..services import paging
from ..services.source import capabilities, queries, sources
from ..services.source import client as box_service
from ..store import catalog, db, fields, streams, trend
from . import entities, owned

PAGE = queries.PER_PAGE
# A background walk leaves the source alone between pages; an interactive read
# is allowed to be quicker.
SCAN_PAUSE = 0.5
READ_PAUSE = 0.25
# Extra source pages one read may fetch to fill a slice the local filters emptied.
REFILL_PAGES = 3
# A change walk normally ends at a short page or at the watermark. This is the
# runaway guard for a source that ignores `page` or a watermark that never
# parses; reaching it is logged by the caller's row count, not silently.
DELTA_MAX_PAGES = 100


def source_time(value):
    """A source timestamp as seconds, or None when it is absent/unknown.

    stash-box answers `updated` as RFC3339 (UTC, `Z`). The comparison is on
    the parsed instant, not the text, so a different offset spelling still
    orders correctly; an unparseable value is treated as unknown rather than
    as "the beginning of time".
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(
            text.replace("Z", "+00:00")
        ).timestamp()
    except ValueError:
        return None


def _ttl_ms(kind, cfg):
    """One stream's freshness clock, from the settings.

    The newest and trending lists share `recentRefreshHours` with the
    subscription sync; an entity's filmography has its own
    `entityRefreshHours`, so opening a tab does not follow the feed's clock.
    """
    if kind.startswith("entity:"):
        hours = settings_service.int_setting(cfg, "entityRefreshHours")
    else:
        hours = settings_service.int_setting(cfg, "recentRefreshHours")
    return hours * 60 * 60 * 1000


def _view_pages(kind, cfg):
    """The page budget of a view list, from its row setting.

    `None` for an entity stream: those keep the store's page budget, since
    `Scan` walks a filmography past what the feeds ever show.
    """
    if kind not in ("latest", "trend"):
        return None
    key = "trendRows" if kind == "trend" else "latestRows"
    return streams.rows_to_pages(settings_service.int_setting(cfg, key))


def _served_pages(state, cap_pages, quick):
    """The stored pages a read serves: all of them for a quick paint."""
    pages = int((state or {}).get("pages") or 0)
    return pages if quick else min(pages, cap_pages)


def _restore_state(conn, endpoint, key, prior):
    """Put a reset stream back after its walk failed.

    A reset clears the pages and the clock before the walk; without this a
    failed walk (a source timeout, say) would leave the list answering empty
    until a later source read succeeds. A ranking cannot be restored — the
    walk cleared it, as a failed TTL refresh does — so `trend` keeps the
    reset state.
    """
    if not prior:
        return
    streams.save(
        conn,
        endpoint,
        key,
        pages=prior.get("pages") or 0,
        total=prior.get("total") or 0,
        fetched_at=prior.get("fetched_at") or 0,
        lock_at=prior.get("lock_at") or 0,
        head_id=prior.get("head_id") or "",
        baseline_at=prior.get("baseline_at") or "",
        watermark=prior.get("watermark") or "",
    )


def _trim_over_cap(conn, endpoint, key, kind, cap_pages):
    """Shrink a view list whose stored pages exceed its row setting.

    A lower ceiling has to reach pages already stored, or the pager keeps
    promising and serving them. The stream is reset rather than sliced — its
    clock goes with it, so the next read re-walks from the head to the new
    ceiling — and a ranking's order is cleared with it.
    """
    if kind not in ("latest", "trend"):
        return
    state = streams.get(conn, endpoint, key)
    if not state or int(state.get("pages") or 0) <= cap_pages:
        return
    streams.save(
        conn,
        endpoint,
        key,
        pages=0,
        total=0,
        fetched_at=0,
        lock_at=0,
        head_id="",
        baseline_at="",
        watermark="",
    )
    if kind == "trend":
        trend.clear(conn, endpoint)


def spec(payload):
    """`(endpoint, stream key, query kind, target ids)` from a payload."""
    endpoint = fields.part(payload, "endpoint")
    raw = fields.optional_text(payload.get("stream"), 300).strip().lower()
    raw = raw or "latest"
    if raw in ("trend", "latest"):
        return endpoint, raw, raw, []
    parts = raw.split(":")
    if len(parts) == 3 and parts[0] == "entity" and parts[1] in (
        "performer",
        "studio",
        "tag",
    ):
        kind = "entity:" + parts[1]
        ids = sorted({
            item.strip()
            for item in parts[2].split(",")
            if item.strip()
        })
        if not ids:
            raise ValueError("entity stream has no id")
        return endpoint, streams.entity_key(parts[1], ids), kind, ids
    raise ValueError("unknown stream: {}".format(raw))


def _clamp(payload, key, default, hi):
    return min(values.positive_int(payload.get(key), default), hi)


def _fetch_page(conn, box, endpoint, kind, target_ids, page, plugin_dir=""):
    """Fetch one source page, write its rows and (for a ranking) its order.

    Returns `(rows_on_page, source_count, overlap, ids, top_updated)`, where
    `overlap` is how many of the page's scenes the store already held *before*
    this write, `ids` are the page's scene ids in source order, and
    `top_updated` is the newest source update time on the page. An entity head
    walk uses the ids to find the previous head row; `overlap` alone cannot
    tell a row this stream wrote from one another stream wrote first.
    """
    result = box_service.scene_page(
        box,
        queries.scene_input(kind, page, PAGE, ids=target_ids or None),
    )
    scenes = result.get("scenes") or []
    rows = queries.catalog_rows(result)
    overlap = catalog.count_existing(
        conn, endpoint, [row.get("id") for row in rows]
    )
    # The plugin directory decides whether a row has a shots source; without
    # it every synced scene would be recorded as `nosource` (see the note in
    # `store/catalog._upsert_scene`).
    catalog.upsert(conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir)
    if kind == "trend":
        offset = (page - 1) * PAGE
        trend.replace(
            conn,
            endpoint,
            [(row["id"], offset + index + 1) for index, row in enumerate(rows)],
        )
    ids = [str(row.get("id") or "") for row in rows]
    top = max(
        (str(row.get("updated") or "") for row in rows),
        key=lambda text: source_time(text) or 0.0,
        default="",
    )
    return len(scenes), int(result.get("count") or 0), overlap, ids, top


def _observed_total(page, count, pages, reported, total):
    """The source's count, capped by the rows its pages actually served.

    A source can report more rows than its query serves — a count taken
    before a filter it applies, or overlapping ids. Once a page comes back
    short or empty, the rows observed are the list's real extent; keeping the
    larger count promises pages the walk answers empty, and one such read
    then collapses the pager's reach until a refresh rebuilds it.
    """
    observed = ((page - 1) * PAGE + count) if count else pages * PAGE
    known = reported or total
    return min(known, observed) if known > 0 else observed


def walk(conn, box, endpoint, kind, target_ids, first, last, pause=READ_PAUSE,
         on_page=None, plugin_dir=""):
    """Fetch pages `first..last`; stop early on a short page.

    Returns `(last_page_written, total_from_source, rows_on_last_page,
    first_id, first_top)`, where `first_id` is the first row of the first page
    read and `first_top` is that page's newest source update time. An empty
    page does not advance `pages`: the list ends at the page before it, and a
    caller that recorded the empty page as stored would offer a page the store
    can never fill.
    """
    pages = first - 1
    total = 0
    last_rows = 0
    first_id = ""
    first_top = ""
    for page in range(first, last + 1):
        if page > first and pause:
            time.sleep(pause)
        count, reported, _, ids, top = _fetch_page(
            conn, box, endpoint, kind, target_ids, page, plugin_dir
        )
        if page == first:
            first_top = top
            if ids:
                first_id = ids[0]
        last_rows = count
        if count == 0:
            total = _observed_total(page, 0, pages, reported, total)
            break
        pages = page
        total = reported or total
        if on_page is not None:
            on_page(page, total)
        if count < PAGE:
            total = _observed_total(page, count, pages, reported, total)
            break
    return pages, total, last_rows, first_id, first_top


def _walk_head(conn, box, endpoint, kind, target_ids, budget, pause,
               plugin_dir="", head_id=""):
    """Read from the head until the previous head row is seen.

    With `head_id`, only that row stops the walk: a row another stream already
    wrote is not evidence that this stream has read this far. Without one (the
    first refresh after upgrade, or a cleared marker), a page whose rows are
    *all* already stored stops it. A short page ends the list, and `budget`
    caps a runaway catch-up. Returns the new head id (page one's first row),
    or "" when the list is empty.
    """
    pages = 0
    total = 0
    first_id = ""
    first_top = ""
    for page in range(1, budget + 1):
        if page > 1:
            time.sleep(pause)
        count, reported, overlap, ids, top = _fetch_page(
            conn, box, endpoint, kind, target_ids, page, plugin_dir
        )
        if page == 1:
            first_top = top
            if ids:
                first_id = ids[0]
        if count == 0:
            total = _observed_total(page, 0, pages, reported, total)
            break
        pages = page
        total = reported or total
        if head_id:
            if head_id in ids:
                break
        elif overlap >= count:
            break
        if count < PAGE:
            total = _observed_total(page, count, pages, reported, total)
            break
    return pages, total, first_id, first_top


def delta_pages(conn, box, endpoint, kind, target_ids, watermark,
                cutoff=None, pause=READ_PAUSE, plugin_dir="",
                bootstrap=False, progress=None):
    """Read the changes newer than `watermark`, newest first.

    The query is ordered by the source's `updated`, so page one holds the
    newest change. A page whose newest row is not newer than the watermark
    ends the walk: everything below it is known, and rows sharing the
    watermark's timestamp were on the page that recorded it. A quiet round is
    therefore one request and no writes.

    `bootstrap` reads exactly one page and records its top as the watermark:
    that is how a complete stream from before the watermark existed starts
    incrementing without a full re-walk.

    Returns `(pages, watermark, rows_written, top, total)`. `pages` counts
    the pages *requested* — a quiet round is one request with no writes, and
    the caller's summary reports requests. `top` is page one's newest update
    (what a baseline records); `watermark` is the value the caller should
    store — page one's `top` when the round read anything new, otherwise the
    one it was given.
    `progress`, when given, receives the pages requested and rows written so
    far, so a failed walk still has counts to add; the bootstrap branch
    reports its one page too.
    """
    floor = source_time(watermark) if watermark else None
    pages = 0
    written = 0
    top = ""
    total = 0
    for page in range(1, DELTA_MAX_PAGES + 1):
        if page > 1:
            time.sleep(pause)
        # The request happens even when the page holds nothing new, and one
        # that fails was still made: the summary counts requests.
        pages = page
        if progress is not None:
            progress["pages"] = page
        result = box_service.scene_page(
            box,
            queries.scene_input(
                kind,
                page,
                PAGE,
                cutoff=cutoff,
                ids=target_ids or None,
                sort="UPDATED_AT",
            ),
        )
        scenes = result.get("scenes") or []
        rows = queries.catalog_rows(result)
        total = int(result.get("count") or 0) or total
        if page == 1 and rows:
            top = str(rows[0].get("updated") or "")
        if bootstrap:
            if rows:
                catalog.upsert(
                    conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir
                )
                written += len(rows)
                if progress is not None:
                    progress["rows"] = written
            break
        if not rows:
            break
        stamps = [source_time(row.get("updated")) for row in rows]
        usable = [stamp for stamp in stamps if stamp is not None]
        if floor is not None:
            if not usable:
                # No usable timestamps on the page: the watermark cannot be
                # applied, and walking on could loop over the same rows.
                break
            if max(usable) <= floor:
                # Nothing on this page is newer than the last round's start.
                # Rows sharing the watermark's timestamp were on the page
                # that set it, so equality is the end, not a change.
                break
        catalog.upsert(
            conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir
        )
        written += len(rows)
        if progress is not None:
            progress["rows"] = written
        if len(scenes) < PAGE:
            break
    newest = source_time(top) if top else None
    if top and (floor is None or (newest is not None and newest > floor)):
        watermark = top
    return pages, watermark, written, top, total


def ensure(conn, box, endpoint, key, kind, target_ids, need_pages,
           reset=False, ignore_lock=False, budget=None,
           pause=READ_PAUSE, on_page=None, plugin_dir="", ttl_ms=None):
    """Make sure the first `need_pages` pages of `key` are in the store.

    Returns `(state, fetched_pages, refreshed)`. A fresh page-1 fetch is what
    refreshes the TTL; a deeper fetch only adds pages (and does not push
    `fetched_at` forward, or the top of the list would never be re-read).
    `refreshed` says the head was re-read on this call — the caller answers
    the head in that case, since the pages it had are no longer confirmed.
    """
    now = db.now_ms()
    if budget is None:
        budget = streams.max_pages(key)
    state = streams.get(conn, endpoint, key)
    prior = state
    if reset:
        streams.save(
            conn, endpoint, key, pages=0, total=0,
            fetched_at=0, lock_at=0, head_id="",
            baseline_at="", watermark="",
        )
        if kind == "trend":
            trend.clear(conn, endpoint)
        state = streams.get(conn, endpoint, key)
    if state and streams.locked(state) and not ignore_lock:
        return state, 0, False

    refresh = streams.stale(state, ttl_ms=ttl_ms)
    stored = state["pages"] if state else 0
    if not refresh and stored >= need_pages:
        return state, 0, False

    entity = kind.startswith("entity:")
    current = state or {}
    watermark = str(current.get("watermark") or "")
    # A stream with a watermark refreshes by reading the source's changes, not
    # by re-walking the head: an edit can land in the middle, where a head
    # walk never looks. A failed delta keeps the old watermark; only a
    # successful read advances it (the caller sees the exception and the TTL
    # clock stays where it was).
    if refresh and entity and watermark:
        pages, watermark, _rows, _top, total = delta_pages(
            conn, box, endpoint, kind, target_ids, watermark,
            pause=pause, plugin_dir=plugin_dir,
        )
        streams.save(
            conn, endpoint, key,
            fetched_at=now,
            total=total or None,
            watermark=watermark,
        )
        return streams.get(conn, endpoint, key), pages, True
    if refresh and entity and streams.complete(current):
        # Complete, but from before the watermark existed: page one of the
        # change list is the clock, and its rows are worth keeping.
        pages, watermark, _rows, top, total = delta_pages(
            conn, box, endpoint, kind, target_ids, "",
            pause=pause, plugin_dir=plugin_dir, bootstrap=True,
        )
        streams.save(
            conn, endpoint, key,
            fetched_at=now,
            total=total or None,
            baseline_at=current.get("baseline_at") or top,
            watermark=watermark,
        )
        return streams.get(conn, endpoint, key), pages, True

    if refresh:
        first, last = 1, 1
    else:
        first, last = stored + 1, min(need_pages, budget)
        if first > last:
            return state, 0, False

    # A fresh page 1 is a new observation of the ranking, not an append.
    if kind == "trend" and refresh:
        trend.clear(conn, endpoint)
    head_id = None
    top = ""
    try:
        if refresh and entity:
            # An entity's list only grows at its head, so a refresh reads
            # from page one until it meets the row that was the head last
            # time. Rows another stream wrote are not a stop signal; only the
            # marker is.
            marker = (state or {}).get("head_id") or ""
            if marker or stored > 0:
                pages, total, head_id, top = _walk_head(
                    conn,
                    box,
                    endpoint,
                    kind,
                    target_ids,
                    budget,
                    pause,
                    plugin_dir,
                    marker,
                )
            else:
                # A stream that has never stored anything is lazy: page one
                # is enough to establish the head, and its rows are the
                # marker.
                pages, total, _last_rows, head_id, top = walk(
                    conn, box, endpoint, kind, target_ids, 1, 1, pause,
                    plugin_dir=plugin_dir,
                )
        else:
            pages, total, _last_rows, _first, top = walk(
                conn, box, endpoint, kind, target_ids, first, last, pause,
                on_page, plugin_dir,
            )
        # The two view streams restart their extent with the head a refresh
        # just re-confirmed: `trend` because it cleared its ranking, `latest`
        # because its rows survive in the catalog but are no longer confirmed.
        # Keeping the old count would make `stored` promise rows nobody
        # re-read, and `ensure` would never refill them (`stored >= need`).
        restarts = refresh and kind in ("trend", "latest")
        kept = pages if restarts else max(stored, pages)
        # A stream that just became complete has a baseline: its first page is
        # where the walk started (`baseline_at`). Recording that as the
        # watermark means the edits made while the later pages were read are
        # still newer than it, and the first delta picks them up. A stream
        # that was already complete without a watermark is the pre-feature
        # upgrade case and gets its clock from a one-page delta (`ensure`
        # above).
        baseline = current.get("baseline_at") or top
        completed = total > 0 and kept * PAGE >= total
        state = streams.save(
            conn,
            endpoint,
            key,
            pages=kept,
            total=total or (state or {}).get("total") or 0,
            fetched_at=now if refresh else None,
            head_id=head_id if refresh and entity else None,
            # A stream's first page is the baseline's start: edits during the
            # rest of the baseline are newer than this, so the first delta
            # after the baseline completes picks them up.
            baseline_at=baseline if refresh else None,
            watermark=(
                baseline
                if completed and not current.get("watermark")
                else None
            ),
        )
    except Exception:
        # A reset cleared the pages and the clock before the walk; a failed
        # walk puts them back (a ranking's order cannot be).
        if reset and kind != "trend":
            _restore_state(conn, endpoint, key, prior)
        raise
    return streams.get(conn, endpoint, key), pages - first + 1, refresh


def latest(conn, payload, plugin_dir=None, stash=None):
    """Re-read one entity's head now, as if its refresh interval had run out.

    "Scan for new releases" is the refresh the TTL path already does, asked
    for explicitly: the stream's clock is cleared, `ensure` takes its head
    walk (pages from the top until one holds a row the store already had), and
    the call answers what moved. It is not `Scan`: that one walks the whole
    filmography without a budget and stays a Stash task, because it takes
    hundreds of requests.

    A `Scan` that holds the stream's lock answers `locked` instead of queueing
    behind it — the scan will read the head itself on its first page.
    """
    endpoint, key, kind, target_ids = spec(payload)
    if not kind.startswith("entity:"):
        raise ValueError("catalog.latest answers one entity's stream")
    boxes = sources.boxes_from(payload, stash)
    box = boxes.get(endpoint)
    if box is None:
        raise PluginError("source.notConfigured")
    cap = capabilities.ensure(conn, endpoint, box)
    if not cap or cap["status"] != capabilities.SUPPORTED:
        raise PluginError(
            "source.unavailable",
            detail=capabilities.unavailable_detail(cap),
        )
    state = streams.get(conn, endpoint, key)
    if state and streams.locked(state):
        return {"ok": False, "locked": True, "pages": 0, "added": 0, "total": 0}
    cfg = stash.config() if stash is not None else {}
    entity = kind.split(":", 1)[1]
    before = catalog.count_entity(conn, endpoint, entity, target_ids)
    # The clock is what makes `ensure` refresh; clearing it is the whole
    # point of this op. The lock is cleared too: the check above just said
    # there is no live one, and a stale row must not answer "locked forever".
    streams.save(conn, endpoint, key, fetched_at=0, lock_at=0)
    state, pages, _refreshed = ensure(
        conn,
        box,
        endpoint,
        key,
        kind,
        target_ids,
        1,
        plugin_dir=plugin_dir or "",
        ttl_ms=_ttl_ms(kind, cfg),
    )
    after = catalog.count_entity(conn, endpoint, entity, target_ids)
    return {
        "ok": True,
        "locked": False,
        "pages": pages,
        "added": max(0, after - before),
        "total": int(state.get("total") or 0),
        "rows": after,
        "fetched_at": int(state.get("fetched_at") or 0),
    }


def stream(conn, payload, plugin_dir=None, stash=None):
    endpoint, key, kind, target_ids = spec(payload)
    boxes = sources.boxes_from(payload, stash)
    box = boxes.get(endpoint)
    if box is None:
        raise PluginError("source.notConfigured")

    limit = _clamp(payload, "limit", 100, 500)
    offset = payload.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        offset = 0
    from ..store import criteria as criteria_filter

    criteria = payload.get("criteria")
    criteria = criteria if isinstance(criteria, dict) else {}
    released = criteria_filter.release_states(payload)
    # No window criterion means both ends; the lists always seed one.
    include_upcoming = not released or "upcoming" in released
    states = criteria_filter.decision_states(payload)
    # Only the how-to-read criteria go to a source-backed catalog read; the
    # dialog's own criteria are local filters and wait for the cached path.
    window_criteria = {
        key: criteria[key]
        for key in ("released", "scene_state", "cache")
        if isinstance(criteria.get(key), dict)
    }
    need = max(1, int(math.ceil((offset + limit) / float(PAGE))))

    # A "missing" read excludes what the library owns, so the mirror has to be
    # current before the rows are selected. One local SELECT over Stash's own
    # database (see owned.py); other reads never touch it. The source list was
    # already resolved above, so it is handed over rather than fetched again.
    from ..store import criteria as criteria_filter

    # The page's first paint: answer from the rows the store already holds and
    # skip everything that makes them fresh — the ownership and entity
    # mirrors, and the source head walk. The normal read that follows this one
    # refreshes them; this one has to stay a single SELECT so the reader sees
    # the list at once instead of a spinner.
    quick = payload.get("quick") is True
    # One config read for the whole op: `stash.config()` is a GraphQL request.
    # A quick paint must stay a single local SELECT, so it uses the registry's
    # defaults for the provisional numbers; the read that follows corrects them.
    cfg = {} if quick else (stash.config() if stash is not None else {})
    # The list's own ceiling: a view list follows its row setting, an entity
    # stream keeps the page budget.
    cap_pages = _view_pages(kind, cfg) or streams.max_pages(key)
    wants_owned = criteria_filter.owned_requested(payload.get("criteria"))
    owned_state = None
    if not quick and (
        payload.get("missing_only") is True
        or payload.get("include_owned") is True
        or wants_owned
    ):
        owned_state = owned.refresh(
            conn,
            {
                "boxes": [
                    {"endpoint": endpoint, "api_key": box.get("api_key", "")}
                    for endpoint, box in boxes.items()
                ],
                # The read may carry the entity whose owned count the tab
                # shows: one attach answers both, so they agree by construction.
                "owned_entity": payload.get("owned_entity"),
            },
            plugin_dir,
            stash=stash,
        )
        entities.refresh(conn, {}, plugin_dir, stash=stash)

    # Cache-only lists never read the source: no head refresh, no missing
    # pages. They answer from what the store already holds, and the pager's
    # reach follows those rows. A quick read is one of them by definition.
    cached_only = (
        quick
        or criteria_filter.read_cached_only(criteria)
        or criteria_filter.forces_cache(criteria)
    )
    # A decision filter ("wanted" / "hidden") is a view over the rows already
    # stored: walking the source to fill its slice would ask for the whole
    # filmography to find the few marked scenes, and on a large library that
    # walk is what looks like a stuck request. It never reads the source.
    decision_view = bool(states) and "normal" not in states
    covered = False
    # A criterion is a local filter over stored rows: the source fills a page
    # without knowing about it, so asking for one asks for a cache-only read.
    # The window, the state and the cache scope are the list's own and do not.
    if cached_only:
        state = streams.get(conn, endpoint, key)
        refreshed = False
    else:
        current = streams.get(conn, endpoint, key)
        # An entity window the store already answers needs no source page:
        # Scan, Sync and other entity streams share the catalog, so
        # `stream_state.pages` can lag the rows while every row the page asks
        # for is local. The check is the same filtered count the read below
        # uses, so a page the filters empty still walks.
        covered = decision_view
        if (
            not covered
            and kind.startswith("entity:")
            and not streams.locked(current)
            and payload.get("reset") is not True
            and current is not None
            and not streams.stale(
                current, ttl_ms=_ttl_ms(kind, cfg)
            )
            and offset > 0
        ):
            probe = catalog.scenes(
                conn,
                _read_payload(payload, {
                    "endpoint": endpoint,
                    "limit": 1,
                    "offset": 0,
                    "criteria": window_criteria,
                    **_entity_filter(kind, target_ids),
                }),
            )
            covered = int(probe.get("count") or 0) >= offset + limit
        if covered:
            state = current
            refreshed = False
        else:
            cap = capabilities.ensure(conn, endpoint, box)
            if not cap or cap["status"] != capabilities.SUPPORTED:
                # The gate is closed: answer the rows already stored. The
                # source's status point is where the reader re-checks it.
                cached_only = True
                state = current
                refreshed = False
            else:
                # A lower ceiling has to reach pages already stored: reset
                # the list (and its clock) before the walk, so it re-reads
                # from the head at the new depth. A read that never walks
                # (quick, cache-only, a closed gate) leaves the stream alone.
                _trim_over_cap(conn, endpoint, key, kind, cap_pages)
                state, _, refreshed = ensure(
                    conn,
                    box,
                    endpoint,
                    key,
                    kind,
                    target_ids,
                    need,
                    reset=payload.get("reset") is True,
                    ignore_lock=payload.get("force") is True,
                    on_page=None,
                    budget=cap_pages,
                    plugin_dir=plugin_dir or "",
                    ttl_ms=_ttl_ms(kind, cfg),
                )

    # An expired view list answers the head. Its deeper pages were stored but
    # never re-confirmed, so serving them would promise rows this cycle has
    # not seen; re-confirming them in the same request would mean walking
    # the list's whole ceiling, which is the slow path this shape avoids. So a
    # refresh answers page 1 and says so — the client restarts at page 1 and
    # walks again from a known state.
    if refreshed and kind in ("trend", "latest"):
        offset = 0

    # A page can come back empty for two different reasons: the source's list
    # ends there, or the local filters — owned rows, ignored entities, the
    # released toggle — took every row of that page out. The first is an end;
    # the second means the next page may well hold rows, and recording the
    # empty page as the list's ceiling was the "1-40 … then of 40" bug. Walk
    # a bounded number of extra pages until the requested slice has a row, and
    # report `ended` only when the source itself answered empty or short.
    # A fresh `Scan` lock means someone is walking this stream already: read
    # what is stored rather than queueing behind it.
    locked = streams.locked(streams.get(conn, endpoint, key))
    ended = False
    if (
        kind != "trend"
        and not locked
        and not decision_view
        and not cached_only
        and not covered
    ):
        read = {
            "endpoint": endpoint,
            "limit": 1,
            "offset": 0,
            "criteria": window_criteria,
            **_entity_filter(kind, target_ids),
        }
        # "Released only" fills the page; with upcoming rows included one row
        # on the page is enough to prove it is not the end.
        target = offset + (limit if not include_upcoming else 1)
        budget = REFILL_PAGES
        while budget > 0:
            state = streams.get(conn, endpoint, key) or state
            count = catalog.scenes(conn, _read_payload(payload, read))["count"]
            if kind.startswith("entity:"):
                # The row count, not the page count, is what "the source has
                # nothing more" means: overlapping ids and already-known rows
                # make pages a poor proxy.
                known_total = int(state.get("total") or 0)
                stored_rows = catalog.count_entity(
                    conn, endpoint, kind.split(":", 1)[1], target_ids
                )
                done = known_total > 0 and stored_rows >= known_total
            else:
                done = streams.complete(state)
            if (
                count >= target
                or state["pages"] >= cap_pages
                or done
            ):
                break
            pages, total, last_rows, _first, _top = walk(
                conn, box, endpoint, kind, target_ids,
                state["pages"] + 1, state["pages"] + 1, READ_PAUSE,
                plugin_dir=plugin_dir or "",
            )
            budget -= 1
            if pages > state["pages"]:
                streams.save(
                    conn, endpoint, key, pages=pages,
                    total=total or state["total"],
                )
            elif total and total != int(state.get("total") or 0):
                # The walk learned the list's real extent without adding a
                # page above it (an empty page): keep that total.
                streams.save(conn, endpoint, key, total=total)
            if last_rows == 0:
                # The source has no row here: the list really ends above it.
                ended = True
                break
            if last_rows < PAGE:
                ended = True
                break
    entity_rows = None
    if kind.startswith("entity:"):
        final = streams.get(conn, endpoint, key) or {}
        entity_rows = catalog.count_entity(
            conn, endpoint, kind.split(":", 1)[1], target_ids
        )
        known_total = int(final.get("total") or 0)
        if known_total > 0 and entity_rows >= known_total:
            ended = True

    # A ranking page can be empty because the filters took the stored ranks
    # out, not because the ranking ends: the next source page may hold the
    # rows this window asks for. The generic refill above cannot see the
    # ranking, so walk its pages here until the filtered count covers the
    # window (bounded like any other refill).
    if kind == "trend" and not cached_only and not locked and not decision_view:
        target = offset + limit
        budget = REFILL_PAGES
        while budget > 0:
            current = streams.get(conn, endpoint, key) or {}
            if int(current.get("pages") or 0) >= cap_pages:
                break
            left = trend.filtered_count(
                conn,
                endpoint,
                missing_only=payload.get("missing_only") is True,
                criteria=window_criteria,
                q=None,
            )
            if left >= target:
                break
            first = int(current.get("pages") or 0) + 1
            pages, total, last_rows, _first, _top = walk(
                conn, box, endpoint, kind, target_ids,
                first, first, READ_PAUSE,
                plugin_dir=plugin_dir or "",
            )
            if pages >= first:
                streams.save(
                    conn, endpoint, key, pages=pages,
                    total=total or current.get("total"),
                )
            elif total and total != int(current.get("total") or 0):
                streams.save(conn, endpoint, key, total=total)
            budget -= 1
            if last_rows == 0 or last_rows < PAGE:
                ended = True
                break

    state = streams.get(conn, endpoint, key) or {}
    # The ceiling the list serves: a view list never answers pages past the
    # row setting (a leftover page from a larger setting included). A quick
    # paint paints what is stored — the corrected read that follows applies
    # the setting and replaces its numbers — but its window already reports
    # the ceiling, not the old extent.
    pages_painted = _served_pages(state, cap_pages, quick)
    pages_counted = (
        min(int(state.get("pages") or 0), cap_pages)
        if kind in ("latest", "trend")
        else int(state.get("pages") or 0)
    )
    ceiling = pages_counted * PAGE
    matched = None
    if kind == "trend":
        # The stored ranking is served through the same ceiling as the rows:
        # a page above it (a larger setting left it behind) is not answered,
        # and the pager's numbers agree with what a page can hold.
        start = min(offset, ceiling)
        take = max(0, min(limit, ceiling - start))
        pairs = trend.page(
            conn,
            endpoint,
            take,
            start,
            missing_only=payload.get("missing_only") is True,
            # The window and the state are criteria, the same shape the
            # catalog read takes; the dialog's row criteria apply to a stored
            # read, as they do for the catalog.
            criteria=criteria if cached_only else window_criteria,
            # A local order (duration, studio, decision time) reads the same
            # stored ranking; the source only ever gives its own rank order.
            # Reversing the rank needs no source read either.
            sort=payload.get("sort"),
            direction=payload.get("direction"),
            # The shuffle seed rides with the page layer; a ranking served
            # without a source walk keeps the same shuffle across turns.
            seed=payload.get("seed") if cached_only else None,
            # A search is a stored-rows filter too: the source has no search.
            q=payload.get("q") if cached_only else None,
        )
        # What the filters leave of the stored ranking. A trend page's `count`
        # is its own length, so without this a "wanted" view of a 200-row
        # ranking promised 200 rows while holding four.
        matched = min(
            trend.filtered_count(
                conn,
                endpoint,
                missing_only=payload.get("missing_only") is True,
                criteria=criteria if cached_only else window_criteria,
                q=payload.get("q") if cached_only else None,
            ),
            ceiling,
        )
        cards = catalog.cards_for(
            conn, [(endpoint, scene_id) for scene_id, _ in pairs], plugin_dir
        )
        ordered = []
        for scene_id, rank in pairs:
            card = cards.get((endpoint, scene_id))
            if card is not None:
                card["rank"] = rank
                ordered.append(card)
        scenes = catalog.states(conn, ordered)
        count = len(scenes)
    else:
        result = catalog.scenes(
            conn,
            _read_payload(payload, {
                "endpoint": endpoint,
                "limit": limit,
                "offset": offset,
                # A local order only makes sense over the stored rows; the
                # caller asks for it together with `cached_only`.
                "sort": payload.get("sort") if cached_only else None,
                "direction": payload.get("direction") if cached_only else None,
                "seed": payload.get("seed") if cached_only else None,
                "q": payload.get("q") if cached_only else None,
                "criteria": criteria if cached_only else window_criteria,
                # "Newest" in the store means the newest list's stored pages,
                # not the whole catalog: the paged rows are the ones that are
                # certainly the source's newest (see `catalog.scenes`). A
                # quick paint may paint a page stored above the ceiling; the
                # window below still reports the ceiling.
                "newest_rows": (
                    pages_painted * PAGE if kind == "latest" else None
                ),
                **_entity_filter(kind, target_ids),
            }),
        )
        scenes = result["scenes"]
        count = result["count"]

    # "Complete" for an entity answers the reader's question — does the store
    # hold this filmography whole? — which is about rows, not pages: a page
    # count says nothing once new releases push the old pages down. The page
    # based test stays where it belongs, in the walk's own refill check.
    rows = None
    total_known = int(state.get("total") or 0)
    complete = total_known > 0 and ceiling >= total_known
    if kind.startswith("entity:"):
        rows = (
            entity_rows
            if entity_rows is not None
            else catalog.count_entity(
                conn, endpoint, kind.split(":", 1)[1], target_ids
            )
        )
        known_total = int(state.get("total") or 0)
        # `ended` is the source saying there is no row past this list. The
        # source's count can still be higher (it included upcoming rows, or
        # changed between the count and the walk); the finished walk wins.
        complete = ended or (known_total > 0 and rows >= known_total)
    # What an on-demand entity read can still reach: rows already held plus
    # the source pages its walk may still add. The source's total can be far
    # larger than the stream may store, and promising those pages sends the
    # reader to empty ones.
    reach = None
    if kind.startswith("entity:"):
        reach = paging.entity_allowance(
            int(rows or 0),
            int(state.get("pages") or 0),
            int(state.get("total") or 0),
            streams.max_pages(key),
            PAGE,
        )
    # A quick paint's extra stored pages are painted, not promised: the
    # window it reports is the ceiling, and the read that follows replaces it.
    if kind in ("latest", "trend") and quick:
        count = min(count, ceiling)
    # The two numbers the pager draws, in the one place both lists agree on.
    # `total` and `stored` stay for the surfaces that have not moved to the
    # window yet; the window is what they should consume.
    total_value = (
        int(matched or 0)
        if cached_only and kind == "trend"
        else (count if cached_only else int(state.get("total") or 0))
    )
    stored_value = (
        # A stored answer is counted through the same ceiling as the rows: a
        # quick paint may hold more pages, its window does not promise them.
        min(int(matched or count or 0), ceiling)
        if cached_only
        else (
            int(rows)
            if kind.startswith("entity:") and rows is not None
            else ceiling
        )
    )
    if not quick:
        from . import local_covers

        local_covers.attach(stash, scenes)
    # The list's own ceiling: a view list follows its row setting, an entity
    # stream keeps the page budget.
    result = {
        "endpoint": endpoint,
        "stream": key,
        "scenes": scenes,
        # The rows this page's filters matched in the store.
        "count": count,
        "fetched_at": int(state.get("fetched_at") or 0),
        # The source's own answer: there is no row past this list's end. A
        # page the local filters emptied is not one of these.
        "ended": ended,
        # The head was re-read on this call: the rows above are page 1's,
        # whatever offset the caller asked for.
        "refreshed": refreshed,
        "window": paging.window(
            kind=(
                "entity"
                if kind.startswith("entity:")
                else (kind if kind in ("latest", "trend") else "latest")
            ),
            quick=quick,
            cached_only=cached_only,
            decision_view=decision_view,
            include_owned=payload.get("include_owned") is True,
            matched=matched,
            total=total_value,
            stored=stored_value,
            rows=rows,
            budget=reach,
            owned_ok=bool(owned_state and owned_state.get("refreshed") is True),
            owned_count=int(
                (owned_state or {}).get("owned_count") or 0
            ),
            ended=ended,
            complete=complete,
            cap=(
                min(total_value, cap_pages * PAGE)
                if total_value > 0
                else cap_pages * PAGE
            ),
            count=count,
        ),
    }
    if owned_state is not None:
        # What this read knew about the library's ownership: the page marks
        # its numbers with it (a failed refresh leaves the old mirror answering).
        result["owned"] = owned_state
    return result


def _read_payload(payload, base):
    """Carry the read's scope and criteria into a catalog read."""
    out = dict(base)
    if payload.get("missing_only") is True:
        out["missing_only"] = True
    criteria = payload.get("criteria")
    if isinstance(criteria, dict) and criteria:
        out["criteria"] = criteria
    return out


def _entity_filter(kind, target_ids):
    """The catalog filter an entity stream reads with.

    `entity:performer:<id>` reads only that performer's rows; without this the
    local read returns the whole endpoint slice, even though the source query
    and the `total` were scoped to the entity. The id-shaped list takes the
    union: a local tag linked to several source tags reads all of them.
    """
    if kind.startswith("entity:") and target_ids:
        return {"{}_ids".format(kind.split(":", 1)[1]): target_ids}
    return {}
