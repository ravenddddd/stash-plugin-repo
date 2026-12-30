"""Per-stream crawl state: how much of a source list is already in the store.

A stream is a source list read on demand (`trend`, `latest`) or one entity's
filmography (`entity:<kind>:<box id>`). `pages` is how many source pages of
that list have been written to the catalog; `total` is the count the source
reported, cached until the stream's clock runs out. `lock_at` is a soft lock:
a manual `Scan` renews it per page, and a reader that sees a fresh lock reads
the store instead of fetching the same pages beside it.
"""

from . import db

# Both source counts and the page-1 refresh share this clock. The live value
# comes from the settings (`recentRefreshHours` for a view list,
# `entityRefreshHours` for an entity); this is the fallback for a caller that
# names none.
TTL_MS = 24 * 60 * 60 * 1000
# A view list (the newest list and the ranking) never walks further than this
# by default: two pages of a hundred is more than its pager ever shows, and
# anything more would only cost requests. The settings (`latestRows` /
# `trendRows`) answer for each list; this is the fallback.
VIEW_MAX_PAGES = 2
# An entity's filmography may be deeper: `Scan` walks it page by page.
ENTITY_MAX_PAGES = 20
# How long a lock stays believable without a renewal.
LOCK_MS = 60 * 1000

_PER_PAGE = 100


def rows_to_pages(rows):
    """The source pages needed to hold `rows` rows of one view list."""
    value = int(rows or 0)
    return max(1, -(-value // _PER_PAGE))


def max_pages(stream):
    """The default page budget of one stream.

    A view list's real budget comes from its row setting
    (`ops.streams._view_pages`); this is the fallback for a caller without
    settings. An entity stream keeps the page budget, since its filmography
    is walked by `Scan`.
    """
    return VIEW_MAX_PAGES if stream in ("latest", "trend") else ENTITY_MAX_PAGES


def entity_key(kind, ids):
    """The canonical stream key for one entity's id set.

    A single id keeps the old `entity:<kind>:<id>` spelling, so existing
    `stream_state` rows stay valid. Several ids (the same local entity linked
    to more than one source tag) are sorted and comma-joined: the key names
    the set, not the order Stash returned it in.
    """
    values = sorted({
        str(item or "").strip().lower()
        for item in ids
        if str(item or "").strip()
    })
    return "entity:{}:{}".format(kind, ",".join(values))


# Column order and the type each one is read and written as. The reader and
# the partial writer share this list, so a new field is one entry here plus
# the DDL.
_FIELDS = (
    ("pages", int),
    ("total", int),
    ("fetched_at", int),
    ("lock_at", int),
    ("head_id", str),
    ("baseline_at", str),
    ("watermark", str),
)


def get(conn, endpoint, stream):
    columns = ", ".join(name for name, _kind in _FIELDS)
    row = conn.execute(
        """
        SELECT {columns}
        FROM stream_state
        WHERE endpoint = ? AND stream = ?
        """.format(columns=columns),
        (endpoint, stream),
    ).fetchone()
    if not row:
        return None
    return {
        name: (
            int(row[index] or 0)
            if kind is int
            else str(row[index] or "")
        )
        for index, (name, kind) in enumerate(_FIELDS)
    }


def save(conn, endpoint, stream, pages=None, total=None,
         fetched_at=None, lock_at=None, head_id=None,
         baseline_at=None, watermark=None):
    """Write one stream's state; `None` keeps the stored value.

    Only the fields the caller names are written, and `0`/`""` clear them.
    A read-modify-write would let two writers — a read's clock and a scan's
    page cursor — overwrite each other's columns from a stale snapshot. Two
    writers of the *same* column are still last-writer-wins, so a caller must
    not recompute a shared column from an older read.
    """
    provided = {
        "pages": pages,
        "total": total,
        "fetched_at": fetched_at,
        "lock_at": lock_at,
        "head_id": head_id,
        "baseline_at": baseline_at,
        "watermark": watermark,
    }
    fields = []
    values = []
    for name, kind in _FIELDS:
        value = provided[name]
        if value is None:
            continue
        fields.append(name)
        values.append(int(value) if kind is int else str(value))
    if fields:
        columns = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        updates = ", ".join(
            "{0}=excluded.{0}".format(name) for name in fields
        )
        conn.execute(
            """
            INSERT INTO stream_state(
                endpoint,
                stream,
                {columns}
            )
            VALUES(?, ?, {marks})
            ON CONFLICT(endpoint, stream) DO UPDATE SET
                {updates}
            """.format(columns=columns, marks=marks, updates=updates),
            (endpoint, stream, *values),
        )
        conn.commit()


def lock(conn, endpoint, stream):
    """Say "a scan is walking this stream right now".

    The row may not exist yet: a stream that was never read has no
    `stream_state` row, and a scan locks page 1 before the first save. The
    upsert creates the row (`pages`/`total` 0), so the first page is covered
    like the rest.
    """
    conn.execute(
        "INSERT INTO stream_state(endpoint, stream, pages, total, lock_at)"
        " VALUES(?, ?, 0, 0, ?)"
        " ON CONFLICT(endpoint, stream) DO UPDATE SET lock_at=excluded.lock_at",
        (endpoint, stream, db.now_ms()),
    )
    conn.commit()


def locked(state, now=None):
    if not state:
        return False
    now = db.now_ms() if now is None else now
    return int(state.get("lock_at") or 0) > now - LOCK_MS


def stale(state, now=None, ttl_ms=None):
    if not state:
        return True
    now = db.now_ms() if now is None else now
    ttl = TTL_MS if ttl_ms is None else int(ttl_ms)
    return now - int(state.get("fetched_at") or 0) >= ttl


def complete(state):
    if not state:
        return False
    total = int(state.get("total") or 0)
    return total > 0 and int(state.get("pages") or 0) * _PER_PAGE >= total
