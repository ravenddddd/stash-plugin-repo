"""Warm performer profiles in batches — kept for when sources can answer.

The crawl currently stores the page-only fields inline: `SCENE_FIELDS` selects
`PERFORMER_FIELDS` inside every scene's performer block, so `catalog.upsert`
writes a full profile on every scene write (`services/source/queries.catalog_rows`).
This module is the lower-bandwidth alternative: one `findPerformers(ids:)`
request per batch, deduplicated over the page, instead of repeating each
performer's profile once per scene.

It is NOT wired in. stash-box added the batch query on the develop branch in
commit 4367809 (2026-08-26, PR #1211), and no tagged release has it yet:
v0.10.3 predates the commit, and javstash, StashDB and PMVStash all reject the
field (checked by introspection on 2026-12-02). The schema documents a maximum
of 100 ids per request; `BATCH` is 50.

To re-enable when a release source ships it, call `warm()` after the
`catalog.upsert` in `ops/streams._fetch_page`, `ops/tasks._walk_window` and
`ops/tasks.scan`, and `backfill()` per due endpoint at the end of
`ops/tasks.sync`; then drop the inline selection from `SCENE_FIELDS` if the
response size matters. The tests here already cover the module.

Only missing profiles are fetched. A source that predates the batch query
answers a GraphQL validation error; that is a capability verdict for this
process, and the endpoint is left alone after the first refusal.
"""

from ..core import log
from ..store import db, profiles
from .source import client as box_service

# Ids per request: a full profile is a wide row (tattoos, piercings, images),
# and a long id list is query complexity the source may reject.
BATCH = 50
# Ids one sync pass fills per endpoint that is due; the rest follow over the
# next passes, so a first upgrade does not turn into a bulk crawl.
BACKFILL = 200
# The missing check is one SQL statement; keep below SQLite's parameter cap.
MISSING_BATCH = 400

# Endpoints that answered a GraphQL error to the batch query in this process.
_unsupported = set()


def reset():
    """Forget the process's unsupported verdicts (tests)."""
    _unsupported.clear()


def _endpoint(value):
    return str(value or "").strip().lower()


def _ids(values):
    """Unique, non-empty ids in the order they were offered."""
    out = []
    seen = set()
    for value in values or []:
        text = str(value or "").strip().lower()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def missing_ids(conn, endpoint, performer_ids):
    """The offered ids whose stored row has never had a profile."""
    wanted = _ids(performer_ids)
    if not wanted:
        return []
    out = []
    for start in range(0, len(wanted), MISSING_BATCH):
        chunk = wanted[start:start + MISSING_BATCH]
        marks = ",".join("?" for _ in chunk)
        present = {
            row[0]
            for row in conn.execute(
                "SELECT box_performer_id FROM box_performers"
                " WHERE endpoint=? AND profile_at=0"
                " AND box_performer_id IN ({})".format(marks),
                [_endpoint(endpoint)] + chunk,
            )
        }
        out.extend(pid for pid in chunk if pid in present)
    return out


def sync(conn, box, endpoint, performer_ids, now=None, budget=None):
    """Fetch and store the profiles these performers are still missing.

    `budget` caps how many ids one call spends, which is what keeps a Sync
    pass's backfill bounded. A failure never propagates: the scene write that
    called this is the thing worth keeping.
    """
    endpoint = _endpoint(endpoint)
    empty = {"missing": 0, "saved": 0, "skipped": False}
    if not endpoint or box is None:
        return empty
    if endpoint in _unsupported:
        return {"missing": 0, "saved": 0, "skipped": True}
    ids = missing_ids(conn, endpoint, performer_ids)
    if budget is not None and budget >= 0:
        ids = ids[:budget]
    if not ids:
        return empty

    now = db.now_ms() if now is None else now
    saved = 0
    for start in range(0, len(ids), BATCH):
        batch = ids[start:start + BATCH]
        try:
            records = box_service.performers_by_ids(box, batch)
        except box_service.BoxError as error:
            if error.kind == "graphql":
                # The field is not in this source's schema; every later page
                # of this process would get the same refusal.
                _unsupported.add(endpoint)
            log.warn(
                "Performer profiles: {} skipped: {}".format(
                    endpoint, error.message
                )
            )
            break
        except Exception as exc:  # noqa: BLE001 - profiles never fail a pass
            log.warn(
                "Performer profiles: {} failed: {}".format(endpoint, exc)
            )
            break
        for record in records or []:
            if not isinstance(record, dict):
                continue
            performer_id = str(record.get("id") or "").strip()
            if not performer_id:
                continue
            try:
                profiles.save(conn, endpoint, performer_id, record, now=now)
                saved += 1
            except Exception as exc:  # noqa: BLE001 - one row, not the batch
                log.warn(
                    "Performer profiles: {} {} not stored: {}".format(
                        endpoint, performer_id, exc
                    )
                )
    return {"missing": len(ids), "saved": saved, "skipped": False}


def warm(conn, box, endpoint, rows, now=None):
    """Sync the profiles of the performers one scene page carries.

    `rows` is the shape `services/source/queries.catalog_rows` returns, so every
    crawl path can call this after `catalog.upsert` without mapping again.
    """
    performer_ids = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for performer in row.get("performers") or []:
            if isinstance(performer, dict):
                performer_ids.append(performer.get("id"))
    return sync(conn, box, endpoint, performer_ids, now=now)


def backfill(conn, box, endpoint, limit=BACKFILL, now=None):
    """Fill the profiles the catalog already carries but never fetched.

    Ordered by the performer's last store write, so the ones the crawl still
    sees are warmed first. `limit` is the pass's ceiling; the rest wait for
    the next one.
    """
    endpoint = _endpoint(endpoint)
    if not endpoint or box is None or endpoint in _unsupported:
        return {"missing": 0, "saved": 0, "skipped": False}
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = BACKFILL
    rows = conn.execute(
        "SELECT box_performer_id FROM box_performers"
        " WHERE endpoint=? AND profile_at=0"
        " ORDER BY updated_at DESC LIMIT ?",
        (endpoint, max(1, limit)),
    ).fetchall()
    return sync(
        conn,
        box,
        endpoint,
        [row[0] for row in rows],
        now=now,
        budget=max(1, limit),
    )
