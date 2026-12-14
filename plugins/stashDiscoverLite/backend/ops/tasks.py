"""The two Stash plugin tasks: `Sync` and `Scan`.

They are Stash jobs, not a queue of our own: one process per task, one job in
Stash's JobManager (serial by default), progress on stderr with Stash's own
markers, cancel by killing the process. The store keeps only the timestamps
that decide when a sync is due (`sync_state`) and how much of a stream is
stored (`stream_state`).

`Sync` refreshes one recent window per subscription group — everything the
source dates after the recent cutoff, which includes the upcoming
(pre-ordered) scenes — and nothing else. `Scan` walks one entity's whole
filmography, or every subscribed entity, until an empty page — a short page
is a filter, not the end — under a runaway cap. Both only read sources the
page shows as enabled and this plugin supports.
"""

import json
import math
import time

from ..core import log, progress
from ..core import settings as settings_service
from ..services import scrapers
from ..services import subscriptions as subscriptions_service
from ..services.source import capabilities, queries, sources
from ..services.source import client as box_service
from ..store import catalog, db, streams, sync_state, sync_summary
from ..store.cache import images
from . import entities, owned
from . import streams as stream_ops

PAGE = queries.PER_PAGE
DEFAULT_RECENT_DAYS = 30
DEFAULT_REFRESH_HOURS = 24
# The clock the settings page reads as "last sync"; `recent:*` stays per group.
SCAN_PAUSE = 0.5
# A full filmography's runaway guard. The walk stops on an empty page; this
# cap only bounds a source that never answers one, and it must not shrink
# with the reported count — that count is the thing that can lie.
SCAN_MAX_PAGES = 200


def _int_setting(config, key, default):
    try:
        value = int(str((config or {}).get(key) or "").strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _groups(subscriptions):
    out = {}
    for row in subscriptions:
        kind = str(row.get("entity_type") or "").strip().lower()
        endpoint = str(row.get("endpoint") or "").strip().lower()
        stash_id = str(row.get("stash_id") or "").strip().lower()
        if kind not in ("performer", "studio", "tag") or not endpoint or not stash_id:
            continue
        out.setdefault((endpoint, kind), []).append(stash_id)
    return out


def _walk_window(conn, box, endpoint, kind, ids, plugin_dir="", since=None,
                 on_progress=None, counters=None):
    """One subscription group's recent window, newest first.

    The date filter (`date > since`) keeps both the released days and the
    upcoming pre-orders: a pre-order's date is in the future, so the source
    returns it in the same walk. The old two-window pass read the same rows
    twice; this one lets the source do the bounding.

    There is no page budget: the walk stops at the window's short page. The
    window itself is `recentDays` wide, so the source decides how many pages
    that is. `on_progress(0..1)` reports this group's own fraction; the caller
    turns it into the pass's single bar. `counters`, when given, carries the
    pages requested and rows written so far — the only counts a failed group
    leaves.

    A page the store could not take raises: the group keeps its old clock and
    baseline and the next pass retries the window. A partially stored page
    advances, dropping the rows that failed (the per-row savepoint's
    contract).
    """
    pages = 0
    upserted = 0
    expected = 0
    top = ""
    while True:
        page = pages + 1
        if page > 1:
            time.sleep(0.25)
        # Count the request even when it fails: the summary reports requests.
        pages = page
        if counters is not None:
            counters["pages"] = page
        result = box_service.scene_page(
            box,
            queries.scene_input(
                "entity:" + kind,
                page,
                PAGE,
                cutoff=since,
                ids=ids,
            ),
        )
        scenes = result.get("scenes") or []
        rows = queries.catalog_rows(result)
        if page == 1:
            top = max(
                (str(row.get("updated") or "") for row in rows),
                key=lambda text: stream_ops.source_time(text) or 0.0,
                default="",
            )
        upserted += catalog.upsert_page(conn, endpoint, rows, plugin_dir)
        if counters is not None:
            counters["rows"] = upserted
        if page == 1:
            # The source's count for the window is what the bar divides by;
            # absent, it stays where it is until the next group.
            expected = int(result.get("count") or 0)
        if expected and on_progress is not None:
            on_progress(min(page * PAGE / float(expected), 0.99))
        if len(scenes) < PAGE:
            break
    return top


def _group_hold(conn, key):
    """A subscription group's stored watermark, when it has one.

    The value is a small JSON object beside the group's clock: `baseline`
    says the recent window was filled once, `wm` is the newest source update
    that pass saw. An absent or unreadable value means "no baseline yet".
    """
    return sync_state.object_value(conn, key)


def _kept_clocks(conn, config, boxes, groups):
    """The group clocks a prune keeps.

    A subscription outlives a transient source failure: a clock on a source
    the reader still enables whose capability is `error` (or still unknown)
    stays, so the source is retried rather than forgotten for a day. Clocks
    of a box Stash dropped, one the reader switched off, or a source proven
    unsupported go.
    """
    keep = []
    for endpoint in sources.enabled_endpoints(config, boxes):
        row = capabilities.ensure(conn, endpoint, boxes[endpoint])
        if row is not None and row["status"] == capabilities.UNSUPPORTED:
            continue
        keep.extend(
            "recent:{}:{}".format(ep, kind)
            for (ep, kind) in groups
            if ep == endpoint
        )
    return keep


def _flag(ctx, key):
    """A task argument as a boolean, however the caller sent it."""
    return str(ctx.arg(key) or "").strip().lower() in ("true", "1", "yes", "on")


def sync(conn, ctx):
    """Refresh each due subscription group's recent window.

    One walk per group: the source's `date > cutoff` filter keeps the released
    days and the upcoming pre-orders, which are dated in the future. Both land
    in the same catalog, so a pre-order no longer spends a separate pass'
    requests.

    `force` runs every group regardless of its clock: the reader asked now.
    It still respects the recent range and the request limit — this is a
    normal pass brought forward, not a full crawl (`Scan` is that).
    """
    # The read path drops ledger rows whose file is gone; this is the other
    # direction — files nothing references. It runs before the early return
    # below so an install with no subscriptions still sweeps.
    try:
        images.reconcile(conn, {}, ctx.plugin_dir)
    except Exception as exc:  # noqa: BLE001 - maintenance, never fails a pass
        log.warn("Sync: image sweep failed: {}".format(exc))
    config = ctx.stash.config() if ctx.stash is not None else {}
    scrapers.set_config(config)
    subscriptions = subscriptions_service.subscribed(ctx.stash)
    # Every group, and the ones this pass walks. A one-source pass ("refresh
    # this source's subscriptions") must not treat the other sources as gone:
    # their clocks are pruned last, and only against the full map.
    all_groups = _groups(subscriptions)
    only = _endpoint_arg(ctx)
    groups = (
        {
            (endpoint, kind): ids
            for (endpoint, kind), ids in all_groups.items()
            if endpoint == only
        }
        if only
        else all_groups
    )
    if not subscriptions:
        log.info("Sync: nothing subscribed")
        progress.message("No subscribed performers, studios or tags")
        # The clocks of the last subscription outlive it. Kept, they make the
        # feed look due forever, so every heartbeat tick and every page load
        # dispatches an empty pass that returns here again. Prune them, and
        # stamp the pass so the interval starts from this check.
        sync_state.prune(conn, [])
        sync_state.mark(conn, sync_state.LAST_PASS_KEY, db.now_ms())
        return {"pages": 0, "upserted": 0, "groups": 0, "failed": 0}

    boxes = sources.boxes_from({}, ctx.stash)
    usable = capabilities.usable_endpoints(conn, config, boxes)
    # A subscription link outlives the box it pointed at: removing or editing
    # a stash-box leaves its stash_ids behind. A group whose endpoint is no
    # longer configured, enabled, or supported can never be refreshed, so it
    # is dropped like an unsubscribed one — otherwise its clock stays stale
    # and every heartbeat tick and page load dispatches a pass that does
    # nothing.
    reachable = {
        (endpoint, kind): ids
        for (endpoint, kind), ids in groups.items()
        if endpoint in usable
    }
    # What a later prune may keep: usable groups plus those on a source in a
    # transient failure (not one switched off, dropped or unsupported).
    kept = _kept_clocks(conn, config, boxes, all_groups)
    if not reachable:
        log.info("Sync: no enabled source for the subscribed links")
        progress.message("No enabled source matches the subscribed links")
        if only:
            # One source asked and has nothing to walk: the other sources'
            # clocks and the pass clock are not this call's to touch.
            return {"pages": 0, "upserted": 0, "groups": 0, "failed": 0}
        sync_state.prune(conn, kept)
        if not kept:
            # Nothing left to retry: stamp the pass so the due check settles.
            sync_state.mark(conn, sync_state.LAST_PASS_KEY, db.now_ms())
        return {"pages": 0, "upserted": 0, "groups": 0, "failed": 0}

    cutoff = settings_service.cutoff_date(
        _int_setting(config, "recentDays", DEFAULT_RECENT_DAYS)
    )
    interval = _int_setting(
        config, "recentRefreshHours", DEFAULT_REFRESH_HOURS
    ) * 60 * 60 * 1000

    # The library mirror is what "missing" is answered from; refresh it before
    # the rows so the read that follows is already honest. It reads Stash's own
    # SQLite file (see ops/owned.py) and is a no-op if the file is unreachable.
    known = owned.refresh(
        conn,
        {
            "boxes": [
                {"endpoint": endpoint, "api_key": box.get("api_key", "")}
                for endpoint, box in boxes.items()
            ]
        },
        ctx.plugin_dir,
        stash=ctx.stash,
    )
    # The states a list read filters on; refreshed alongside ownership so a
    # state edited in Stash's own UI lands without waiting for a page.
    entities.refresh(conn, {}, ctx.plugin_dir, stash=ctx.stash)

    # A group that is gone leaves its clock behind; keeping it would hold the
    # "last sync" reading at the day it stopped and make every pass look due.
    sync_state.prune(conn, kept)
    now = db.now_ms()
    pages = 0
    upserted = 0
    ran = 0
    failed = 0
    force = _flag(ctx, "force")
    # One bar for the whole pass: the due groups are collected first, so each
    # page can be reported as a fraction of the pass instead of restarting the
    # bar at every group.
    targets = []
    for (endpoint, kind), ids in sorted(reachable.items()):
        box = boxes.get(endpoint)
        if box is None:
            continue
        key = "recent:{}:{}".format(endpoint, kind)
        failure_key = key.replace("recent:", "failed:", 1)
        if not force:
            due, _at = sync_state.due(conn, key, interval, now)
            if not due:
                continue
            if sync_state.failed(
                conn, failure_key, sync_state.FAILURE_BACKOFF_MS, now
            ):
                continue
        targets.append((key, failure_key, endpoint, kind, ids))
    total = len(targets)
    partial = 0
    for index, (key, failure_key, endpoint, kind, ids) in enumerate(targets):
        box = boxes[endpoint]
        progress.message("Refreshing {} {}".format(kind, endpoint))

        def report(fraction, index=index, total=total):
            progress.progress(min((index + fraction) / total, 0.99))

        # The pages and rows this group writes; both the success and failure
        # branches read them, so a partial group is counted too.
        written = {"pages": 0, "rows": 0}

        # One walk: the source's date filter keeps the released days and the
        # upcoming pre-orders together, so the second pass the old code ran
        # only reread the same rows. A failed walk may have written earlier
        # pages — those stay and are counted — and it leaves the due clock
        # where it was; a short failure backoff keeps page opens from retrying
        # it at once.
        hold = _group_hold(conn, key)
        try:
            if hold.get("baseline") and hold.get("wm"):
                # The recent window is filled; from here the group follows
                # the source's changes, so a quiet day costs one page.
                wm = stream_ops.delta_pages(
                    conn,
                    box,
                    endpoint,
                    "entity:" + kind,
                    ids,
                    str(hold["wm"]),
                    cutoff=cutoff,
                    plugin_dir=ctx.plugin_dir,
                    progress=written,
                )[1]
                sync_state.set_value(
                    conn,
                    key,
                    json.dumps(
                        {"baseline": True, "wm": wm}, ensure_ascii=False
                    ),
                )
            else:
                top = _walk_window(
                    conn, box, endpoint, kind, ids,
                    ctx.plugin_dir,
                    since=cutoff,
                    on_progress=report,
                    counters=written,
                )
                if top:
                    sync_state.set_value(
                        conn,
                        key,
                        json.dumps(
                            {"baseline": True, "wm": top},
                            ensure_ascii=False,
                        ),
                    )
                else:
                    sync_state.mark(conn, key)
        except Exception as error:  # noqa: BLE001 - one group, not the pass
            log.warn(
                "Sync: {} {} failed: {}".format(kind, endpoint, error)
            )
            failed += 1
            # The group's earlier pages are real writes; count them, and mark
            # the pass as partial when a failed group contributed rows.
            pages += written["pages"]
            upserted += written["rows"]
            if written["rows"]:
                partial += 1
            sync_state.mark_failed(conn, failure_key, now)
        else:
            pages += written["pages"]
            upserted += written["rows"]
            sync_state.clear_failed(conn, failure_key)
            ran += 1
        # A failed group still counts as visited, so the bar moves on.
        progress.progress(min((index + 1) / total, 0.99))

    # The page reports this as "last sync": the pass that actually refreshed
    # something, not the oldest group underneath it.
    if ran:
        sync_state.mark(conn, sync_state.LAST_PASS_KEY, now)
        # The same numbers this pass logs, kept for the settings page. A
        # one-source pass still replaces them: the age above and the counts
        # must describe one run, even when that run covered one source.
        sync_summary.record(
            conn,
            ran,
            pages,
            upserted,
            failed=failed,
            partial=partial,
            now=now,
        )
    # The planner's statistics follow the bulk write; refresh them once at
    # the end of the pass.
    if upserted:
        try:
            conn.execute("ANALYZE")
        except Exception as exc:  # noqa: BLE001 - maintenance, not the sync
            log.warn("Sync: analyze failed: {}".format(exc))
    progress.progress(1.0)
    log.info(
        "Sync: {} groups, {} pages, {} rows, {} failed".format(
            ran, pages, upserted, failed
        )
    )
    if failed:
        progress.message("{} group(s) failed; see the log".format(failed))
    return {
        "pages": pages,
        "upserted": upserted,
        "groups": ran,
        "failed": failed,
        "owned": known["count"],
    }


def _scope_targets(scope, subscriptions):
    """`entity:<endpoint>|<kind>|<box id[,box id]>` or `subscribed`."""
    scope = str(scope or "").strip()
    if scope == "subscribed":
        out = []
        for row in subscriptions:
            out.append((
                str(row.get("endpoint") or "").strip().lower(),
                str(row.get("entity_type") or "").strip().lower(),
                [str(row.get("stash_id") or "").strip().lower()],
            ))
        return out
    if scope.startswith("entity:"):
        parts = scope[len("entity:"):].split("|")
        if len(parts) == 3 and all(parts):
            endpoint, kind, target_id = parts
            if kind in ("performer", "studio", "tag"):
                ids = sorted({
                    item.strip().lower()
                    for item in target_id.split(",")
                    if item.strip()
                })
                if ids:
                    return [(endpoint.strip().lower(), kind, ids)]
    return []


def _endpoint_arg(ctx):
    """The `endpoint` argument, however the caller sent it.

    The page's refresh button passes it as a top-level argument, beside the
    manifest's `mode`/`task` defaults; a caller that sends a `payload` map is
    what the tests use. Both shapes mean the same thing (`_scan_scope`).
    """
    payload = ctx.raw_arg("payload")
    endpoint = ""
    if isinstance(payload, dict):
        endpoint = str(payload.get("endpoint") or "")
    if not endpoint:
        endpoint = str(ctx.arg("endpoint") or "")
    return endpoint.strip().lower()


def _scan_scope(ctx):
    """The scan scope, however the caller sent it.

    The page's Scan buttons pass `scope` as a top-level argument, beside the
    manifest's `mode`/`task` defaults; a caller that sends a `payload` map is
    what the tests use. Both shapes mean the same thing.
    """
    payload = ctx.raw_arg("payload")
    scope = ""
    if isinstance(payload, dict):
        scope = str(payload.get("scope") or "")
    if not scope:
        scope = str(ctx.arg("scope") or "")
    return scope.strip()


def scan(conn, ctx):
    """Walk one entity, or every subscribed entity, until an empty page.

    One target's page write failing keeps that target's cursor where it was
    and is counted as a failure; the remaining targets still walk. A walk
    that hits the page cap is left unrefreshed and counted as failed, because
    neither its end nor its links are known.
    """
    scope = _scan_scope(ctx)
    if not scope:
        # Clicking Scan in Stash's Tasks page must not even read the
        # subscription list: the scope is the request, and there is none.
        log.info("Scan: no scope, nothing to do")
        progress.message("Scan needs a scope (open it from a performer or studio tab)")
        return {"pages": 0, "targets": 0, "failed": 0}
    config = ctx.stash.config() if ctx.stash is not None else {}
    scrapers.set_config(config)
    subscriptions = subscriptions_service.subscribed(ctx.stash)
    targets = _scope_targets(scope, subscriptions)
    if not targets:
        log.info("Scan: no scope, nothing to do")
        progress.message("Scan needs a scope (open it from a performer or studio tab)")
        return {"pages": 0, "targets": 0, "failed": 0}

    boxes = sources.boxes_from({}, ctx.stash)
    usable = capabilities.usable_endpoints(conn, config, boxes)
    # Same filter as Sync: a link to a source the reader switched off (or one
    # this plugin does not speak to) is not a scan target.
    targets = [target for target in targets if target[0] in usable]
    if not targets:
        log.info("Scan: no enabled source for the targets")
        progress.message("No enabled source matches the scan targets")
        return {"pages": 0, "targets": 0, "failed": 0}

    total_pages = 0
    done_pages = 0
    failed = 0
    for endpoint, kind, target_ids in targets:
        box = boxes.get(endpoint)
        if box is None:
            continue
        try:
            # The first page of the change list answers the count and the
            # watermark's starting point in one request: the newest source time
            # before this walk begins. Edits during the walk are newer than it,
            # so the delta that follows the scan cannot miss them.
            probe = box_service.scene_page(
                box,
                queries.scene_input(
                    "entity:" + kind, 1, 1, ids=target_ids, sort="UPDATED_AT"
                ),
            )
            count = int(probe.get("count") or 0)
            probe_scenes = probe.get("scenes") or []
            baseline_at = str((probe_scenes[0] or {}).get("updated") or "")
            pages_total = max(1, int(math.ceil(count / float(PAGE))))
            total_pages += pages_total
            key = streams.entity_key(kind, target_ids)
            # The whole filmography, from the head: an addition the source
            # dated back (a 2019 scene entered today) lands in the middle, and
            # a walk that resumed after the stored pages would step over it.
            # The writes are upserts, so the pages already stored cost
            # requests, not damage.
            progress.message(
                "Scanning {} {}: {} pages".format(
                    kind, ", ".join(target_ids), pages_total
                )
            )
            head_first = ""
            seen_ids = set()
            # Links present before the walk are the only ones this pass may
            # prune: a link another process writes while the pages are read
            # is not in this set and is left for the next Scan to judge.
            linked_before = catalog.linked_scene_ids(
                conn, endpoint, kind, target_ids
            )
            saw_end = False
            for page in range(1, SCAN_MAX_PAGES + 1):
                if page > 1:
                    time.sleep(SCAN_PAUSE)
                streams.lock(conn, endpoint, key)
                result = box_service.scene_page(
                    box,
                    queries.scene_input(
                        "entity:" + kind, page, PAGE, ids=target_ids
                    ),
                )
                if not (result.get("scenes") or []):
                    # Only an empty page proves the list ended: a short page
                    # can be a filter or an underreported count.
                    saw_end = True
                    break
                rows = queries.catalog_rows(result)
                if page == 1 and rows:
                    head_first = str(rows[0].get("id") or "")
                seen_ids.update(str(row.get("id") or "") for row in rows)
                catalog.upsert_page(conn, endpoint, rows, ctx.plugin_dir)
                streams.save(
                    conn,
                    endpoint,
                    key,
                    pages=page,
                    total=max(count, len(seen_ids)),
                    head_id=head_first if page == 1 else None,
                )
                done_pages += 1
                progress.progress(min(done_pages / float(total_pages), 0.99))
            if not saw_end:
                # Neither the end nor the links are known; leaving the clock
                # alone makes the next pass try again.
                failed += 1
                log.warn(
                    "Scan: {} {} hit the page cap; links kept".format(
                        kind, endpoint
                    )
                )
                continue
            # A link the source no longer returns is a deleted scene or a
            # removed association. Only a walk that read an empty page after
            # rows may say so; a short page can be a filter, and a count the
            # source does not serve must not turn into "everything past it is
            # stale".
            if len(seen_ids) < count:
                log.warn(
                    "Scan: {} {} ended after {} of {} rows; links kept".format(
                        kind, endpoint, len(seen_ids), count
                    )
                )
            elif seen_ids:
                stale = linked_before - seen_ids
                if stale:
                    with conn:
                        removed = catalog.prune_links(
                            conn, endpoint, kind, target_ids, stale
                        )
                    if removed:
                        log.info(
                            "Scan: pruned {} stale links for {}".format(
                                removed, kind
                            )
                        )
            # A full walk reads the head too, so the 12-hour clock is
            # confirmed by it: the byline's "refreshed … ago" is true again.
            # The pass also fixes the watermark: it started at `baseline_at`,
            # so every edit made while the pages were read is newer than the
            # watermark and will be picked up by the next delta.
            streams.save(
                conn,
                endpoint,
                key,
                fetched_at=db.now_ms(),
                baseline_at=baseline_at or None,
                watermark=baseline_at or None,
            )
        except Exception as error:  # noqa: BLE001 - one target, not the scan
            log.warn(
                "Scan: {} {} failed: {}".format(kind, endpoint, error)
            )
            failed += 1

    # A full walk rewrites large parts of the catalog; refresh the planner's
    # row counts once, the way the Sync pass does.
    if done_pages:
        try:
            conn.execute("ANALYZE")
        except Exception as exc:  # noqa: BLE001 - maintenance, not the scan
            log.warn("Scan: analyze failed: {}".format(exc))
    progress.progress(1.0)
    log.info(
        "Scan: {} targets, {} pages, {} failed".format(
            len(targets), done_pages, failed
        )
    )
    return {
        "pages": done_pages,
        "targets": len(targets),
        "failed": failed,
    }


def trailer(conn, ctx):
    """Fetch one scene's preview into the cache, reporting progress.

    The carousel starts this job after `trailer.ensure` answers `ready`, so a
    100 MB preview runs where Stash can show it in the task queue and cancel
    it, instead of blocking an operation for minutes.
    """
    from ..store.cache import trailers

    # A bare click in Stash's Tasks page has no scene and no URL. Returning
    # before the config read and the cache lookup keeps that click inert.
    if not (
        str(ctx.arg("url") or "").strip()
        or str(ctx.arg("scene_id") or "").strip()
    ):
        log.info("Trailer: no target, nothing to do")
        progress.message("Trailer needs a scene")
        return {"status": "noop", "url": "", "cached": False}

    scrapers.set_config(ctx.stash.config() if ctx.stash is not None else {})

    def report(size, total):
        if total > 0:
            progress.progress(size / float(total))

    result = trailers.download(
        conn,
        {
            "endpoint": str(ctx.arg("endpoint") or ""),
            "scene_id": str(ctx.arg("scene_id") or "").strip(),
            "url": str(ctx.arg("url") or "").strip(),
            "cache_mb": ctx.arg("cache_mb"),
            # A reader pressing the retry glyph asks now, past the error TTL.
            "force": _flag(ctx, "force"),
        },
        ctx.plugin_dir,
        on_progress=report,
    )
    if result.get("status") == "ok":
        progress.progress(1.0)
    elif result.get("status") == "error":
        progress.message("trailer: " + str(result.get("error") or "failed"))
    log.info("Trailer: {}".format(result.get("status")))
    return result


# The tasks the manifest declares, by the name `runPluginTask` passes. Kept as
# a constant so a test can hold it to the manifest's list.


# The only custom field the plugin writes: performer/studio/tag carry
# `subscribed` or `ignored`, and nothing else is ours.
CLEAR_FIELDS = (entities.STATE_FIELD,)
# How many performer ids one bulk update carries: the answer holds a row per
# id, and the queue's progress still moves in visible steps.
CLEAR_BATCH = 200
# Studios and tags have no bulk input that accepts custom fields (only the
# performer one does), so those go one record at a time.
CLEAR_PAGE = 500

_DISCOVER = {
    "performer": (
        "query($f:[CustomFieldCriterionInput!],$page:Int,$per:Int){"
        " findPerformers(performer_filter:{custom_fields:$f},"
        " filter:{page:$page, per_page:$per}){count performers{id}}}",
        "findPerformers",
        "performers",
    ),
    "studio": (
        "query($f:[CustomFieldCriterionInput!],$page:Int,$per:Int){"
        " findStudios(studio_filter:{custom_fields:$f},"
        " filter:{page:$page, per_page:$per}){count studios{id}}}",
        "findStudios",
        "studios",
    ),
    "tag": (
        "query($f:[CustomFieldCriterionInput!],$page:Int,$per:Int){"
        " findTags(tag_filter:{custom_fields:$f},"
        " filter:{page:$page, per_page:$per}){count tags{id}}}",
        "findTags",
        "tags",
    ),
}

_CLEAR = {
    "performer": "mutation($input:BulkPerformerUpdateInput!)"
    "{bulkPerformerUpdate(input:$input){id}}",
    "studio": "mutation($input:StudioUpdateInput!){studioUpdate(input:$input){id}}",
    "tag": "mutation($input:TagUpdateInput!){tagUpdate(input:$input){id}}",
}


def _clear_wanted(ctx):
    """The fields this run is for: only ours, and a name it does not write is
    dropped rather than guessed at."""
    raw = str(ctx.arg("fields", "all") or "").strip().lower()
    if raw in ("", "all", "state", entities.STATE_FIELD.lower()):
        return list(CLEAR_FIELDS)
    chosen = [field for field in CLEAR_FIELDS if field.lower() == raw]
    return chosen


def _clear_dry_run(ctx):
    raw = str(ctx.arg("dryRun", "true") or "").strip().lower()
    return raw not in ("false", "0", "no", "off")


def _ids_with(stash, kind, field):
    """Every id carrying `field`, paged so a large library stays one answer at
    a time. `NOT_NULL` is the same question the dialog counts with."""
    query, root, collection = _DISCOVER[kind]
    ids = []
    page = 1
    while True:
        data = stash.graphql(
            query,
            {"f": [{"field": field, "modifier": "NOT_NULL"}],
             "page": page, "per": CLEAR_PAGE},
        )
        block = (data or {}).get(root) or {}
        rows = block.get(collection) or []
        for row in rows:
            local_id = str(row.get("id") or "").strip()
            if local_id:
                ids.append(local_id)
        if len(rows) < CLEAR_PAGE:
            break
        page += 1
        if page > 200:  # a page this deep is a runaway, not a library
            break
    return ids


def clear_fields(conn, ctx):
    """Remove the plugin's custom fields from every record carrying them.

    Runs as a task, not from the settings page: the write is one mutation per
    studio and tag, and a page that owned it would have to stay open for the
    whole job. The dialog only asks whether to rehearse and hands the answer
    over; the counts and the progress live in Stash's own job list.
    """
    fields = _clear_wanted(ctx)
    dry_run = _clear_dry_run(ctx)
    if not fields:
        raise ValueError("no fields selected")
    if ctx.stash is None:
        raise ValueError("ClearFields needs a Stash connection")

    counts = {}
    ids = {}
    for kind in ("performer", "studio", "tag"):
        found = _ids_with(ctx.stash, kind, fields[0])
        ids[kind] = found
        counts[kind] = len(found)
        progress.message(
            "{}: {} with {}".format(kind, len(found), fields[0])
        )
    total = sum(counts.values())
    progress.message(
        "Clear plugin fields: {} record(s) carry it".format(total)
    )
    if dry_run:
        progress.message("Dry run complete; nothing was removed.")
        progress.progress(1.0)
        return {"dry_run": True, "counts": counts, "cleared": 0, "failed": 0}

    cleared = 0
    failed = 0
    done = 0
    remove = {"remove": list(fields)}

    # Performers take the bulk mutation, so they go in batches.
    performer_ids = ids["performer"]
    for start in range(0, len(performer_ids), CLEAR_BATCH):
        batch = performer_ids[start:start + CLEAR_BATCH]
        try:
            ctx.stash.graphql(
                _CLEAR["performer"],
                {"input": {"ids": batch, "custom_fields": dict(remove)}},
            )
            cleared += len(batch)
        except Exception as error:  # noqa: BLE001 - one batch, not the run
            failed += len(batch)
            log.error("could not clear performers {}: {}".format(
                ",".join(batch[:3]), error
            ))
        done += len(batch)
        progress.progress(min(0.99, done / float(total)) if total else 1.0)

    # Studios and tags have no bulk input carrying custom fields; one at a time.
    for kind in ("studio", "tag"):
        for local_id in ids[kind]:
            try:
                ctx.stash.graphql(
                    _CLEAR[kind],
                    {"input": {"id": local_id, "custom_fields": dict(remove)}},
                )
                cleared += 1
            except Exception as error:  # noqa: BLE001 - one record, not the run
                failed += 1
                log.error("could not clear {} {}: {}".format(
                    kind, local_id, error
                ))
            done += 1
            if done % 50 == 0 or done == total:
                progress.progress(min(0.99, done / float(total)) if total else 1.0)

    progress.progress(1.0)
    progress.message(
        "Done: {} cleared, {} failed".format(cleared, failed)
    )
    if failed:
        raise RuntimeError(
            "{} cleared, {} failed - see the log".format(cleared, failed)
        )
    return {"dry_run": False, "counts": counts, "cleared": cleared, "failed": 0}


def _optional_int(ctx, name):
    raw = str(ctx.arg(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def request(conn, ctx):
    """One stash-box request for a caller that is not a Stash job.

    The caller generates the request id and waits for the row; this process is
    already a job, so the HTTP call is direct and Stash's queue serializes it
    with every other job. The request log is labelled with the original
    caller, not with this task.
    """
    from ..store import requests as request_log
    from ..store import task_results

    request_id = str(ctx.arg("request_id") or "").strip()
    if not request_id:
        log.info("Request: no request id; nothing to do")
        return {"status": "noop"}

    endpoint = str(ctx.arg("endpoint") or "").strip().lower()
    raw_variables = ctx.arg("variables", "{}")
    try:
        variables = (
            json.loads(raw_variables)
            if isinstance(raw_variables, str)
            else (raw_variables or {})
        )
    except ValueError:
        variables = {}
    if not isinstance(variables, dict):
        variables = {}
    caller = str(ctx.arg("caller") or "request")
    op = str(ctx.arg("op") or "graphql")
    try:
        timeout = int(str(ctx.arg("timeout") or "").strip())
    except (TypeError, ValueError):
        timeout = box_service.DEFAULT_TIMEOUT

    try:
        boxes = sources.boxes_from({}, ctx.stash)
    except Exception as exc:  # noqa: BLE001 - the answer says why
        task_results.save(
            conn,
            request_id,
            error={"kind": "config", "message": str(exc)},
        )
        return {"status": "error"}
    box = boxes.get(endpoint)
    if box is None:
        task_results.save(
            conn,
            request_id,
            error={"kind": "config", "message": "source is not configured"},
        )
        return {"status": "error"}

    request_log.configure(ctx.plugin_dir, caller)
    try:
        data = box_service.query(
            box,
            str(ctx.arg("query") or ""),
            variables,
            timeout=timeout,
            op=op,
            page=_optional_int(ctx, "page"),
            per_page=_optional_int(ctx, "per_page"),
        )
    except box_service.BoxError as exc:
        task_results.save(
            conn,
            request_id,
            error={"kind": exc.kind, "message": exc.message},
        )
        return {"status": "error"}
    except Exception as exc:  # noqa: BLE001 - the caller reads the reason
        task_results.save(
            conn,
            request_id,
            error={"kind": "request", "message": str(exc)},
        )
        return {"status": "error"}

    task_results.save(conn, request_id, data=data)
    return {"status": "ok"}


TASKS = {
    "sync": sync,
    "scan": scan,
    "trailer": trailer,
    "clearfields": clear_fields,
    "request": request,
}


def run(ctx):
    task = str(ctx.arg("task") or "").strip().lower()
    handler = TASKS.get(task)
    if handler is None:
        raise ValueError("unknown task: {}".format(task or "(empty)"))
    from ..store import schema

    conn = db.connect(
        db.db_path(ctx.plugin_dir),
        page_cache_mb=(
            db.SMALL_CACHE_MB if task == "request" else db.DEFAULT_CACHE_MB
        ),
    )
    try:
        schema.ensure_schema(conn)
        return handler(conn, ctx)
    finally:
        conn.close()
