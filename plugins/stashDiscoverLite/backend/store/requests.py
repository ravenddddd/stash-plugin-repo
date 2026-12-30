"""The source request log: one row per HTTP attempt to a stash-box.

`services/source/client.py` is the only place that talks to a source, so it is also the
only writer here. A row says what was asked (operation, page size, variables
summary), what it cost (throttle wait, duration, retry wait, bytes) and what
came back (the number of entities and the source's total).

The log is best effort: a database that is busy or missing must never fail a
request, so every write is guarded and a failure only means one row is lost.
It has no time-based retention and no clear target: a row stays for as long
as the database.

`configure()` is called once per process by `main()`; a process that never
configures it (a unit test calling the service directly) simply records
nothing.
"""

import json

from . import db, schema

# A variables summary is a debugging aid, not the payload; the cap keeps a
# pathological filter (hundreds of performer ids) from bloating the log.
VARS_LIMIT = 512

_path = None
_caller = ""
_conn = None
_ready = None


def configure(plugin_dir, caller=""):
    """Point the recorder at this install's database for this process."""
    global _path, _caller, _conn, _ready
    _path = db.db_path(plugin_dir)
    _caller = str(caller or "")
    _conn = None
    _ready = None


def caller():
    """The operation this process runs, as the log labels it."""
    return _caller


def close():
    """Drop the process's connection (tests, and a clean shutdown)."""
    global _conn, _ready
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
    _conn = None
    _ready = None


def _connection():
    global _conn, _ready
    if _ready is False:
        return None
    if _conn is not None:
        return _conn
    if not _path:
        _ready = False
        return None
    try:
        conn = db.connect(_path, page_cache_mb=db.SMALL_CACHE_MB)
        # The log must not wait out a long catalogue write: a lost row beats a
        # stalled request.
        conn.execute("PRAGMA busy_timeout=2000")
        schema.ensure_schema(conn)
        _conn = conn
        _ready = True
        return conn
    except Exception:
        _ready = False
        return None


def vars_text(variables):
    """The variables as a short single-line JSON string ('' when unusable)."""
    try:
        text = json.dumps(
            variables or {}, ensure_ascii=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return ""
    return text[:VARS_LIMIT]


def record(
    endpoint="",
    op="",
    attempt=1,
    wait_ms=0,
    retry_wait_ms=0,
    duration_ms=0,
    status=0,
    outcome="ok",
    size=0,
    page=None,
    per_page=None,
    returned=None,
    total=None,
    error="",
    variables=None,
):
    """Append one attempt. Never raises."""
    conn = _connection()
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO box_requests(at, endpoint, op, caller, attempt,"
            " wait_ms, retry_wait_ms, duration_ms, status, outcome, bytes,"
            " page, per_page, returned, total, error, vars)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                db.now_ms(),
                str(endpoint or ""),
                str(op or ""),
                _caller,
                int(attempt or 1),
                int(wait_ms or 0),
                int(retry_wait_ms or 0),
                int(duration_ms or 0),
                int(status or 0),
                str(outcome or "ok"),
                int(size or 0),
                page if isinstance(page, int) else None,
                per_page if isinstance(per_page, int) else None,
                returned if isinstance(returned, int) else None,
                total if isinstance(total, int) else None,
                str(error or "")[:200],
                vars_text(variables),
            ),
        )
        conn.commit()
    except Exception:
        return


def _window(conn, since, until):
    """One window's totals; both ends are inclusive milliseconds."""
    row = conn.execute(
        """
        SELECT COUNT(*),
               COALESCE(SUM(CASE WHEN outcome <> 'ok' THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN attempt > 1 THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN status = 429 THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(bytes), 0),
               COALESCE(SUM(returned), 0),
               AVG(duration_ms)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        """,
        (since, until),
    ).fetchone()
    return {
        "requests": int(row[0] or 0),
        "errors": int(row[1] or 0),
        "retries": int(row[2] or 0),
        "ratelimit": int(row[3] or 0),
        "bytes": int(row[4] or 0),
        "returned": int(row[5] or 0),
        "avg_duration_ms": int(row[6]) if row[6] is not None else None,
    }


def summary(conn, since, until):
    """The selected range's totals."""
    return _window(conn, since, until)


def by_endpoint(conn, since, until):
    """Every source that appears in the range, busiest first."""
    rows = conn.execute(
        """
        SELECT endpoint,
               COUNT(*),
               COALESCE(SUM(CASE WHEN outcome <> 'ok' THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(bytes), 0),
               COALESCE(SUM(returned), 0),
               AVG(duration_ms)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        GROUP BY endpoint
        ORDER BY 2 DESC
        """,
        (since, until),
    ).fetchall()
    return [
        {
            "endpoint": row[0],
            "requests": int(row[1] or 0),
            "errors": int(row[2] or 0),
            "bytes": int(row[3] or 0),
            "returned": int(row[4] or 0),
            "avg_duration_ms": int(row[5]) if row[5] is not None else None,
        }
        for row in rows
    ]


def by_op(conn, since, until):
    """Per operation over the selected range."""
    rows = conn.execute(
        """
        SELECT op,
               COUNT(*),
               COALESCE(SUM(CASE WHEN outcome <> 'ok' THEN 1 ELSE 0 END), 0),
               AVG(duration_ms),
               AVG(per_page),
               AVG(returned),
               COALESCE(SUM(returned), 0),
               COALESCE(SUM(total), 0)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        GROUP BY op
        ORDER BY 2 DESC
        """,
        (since, until),
    ).fetchall()
    return [
        {
            "op": row[0],
            "requests": int(row[1] or 0),
            "errors": int(row[2] or 0),
            "avg_duration_ms": int(row[3]) if row[3] is not None else None,
            "avg_per_page": round(row[4], 1) if row[4] is not None else None,
            "avg_returned": round(row[5], 1) if row[5] is not None else None,
            "returned": int(row[6] or 0),
            "total": int(row[7] or 0),
        }
        for row in rows
    ]


def by_caller(conn, since, until):
    """Per plugin operation (or task) over the selected range."""
    rows = conn.execute(
        """
        SELECT caller,
               COUNT(*),
               COALESCE(SUM(CASE WHEN outcome <> 'ok' THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(returned), 0),
               COALESCE(SUM(bytes), 0)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        GROUP BY caller
        ORDER BY 2 DESC
        """,
        (since, until),
    ).fetchall()
    return [
        {
            "caller": row[0],
            "requests": int(row[1] or 0),
            "errors": int(row[2] or 0),
            "returned": int(row[3] or 0),
            "bytes": int(row[4] or 0),
        }
        for row in rows
    ]


# The bucket labels are local calendar strings, not epoch offsets: a day, a
# week or a month starts on the host's clock, and `strftime(..., 'localtime')`
# is the only way SQLite and the Python series builder agree on those edges.
def hourly(conn, since, until):
    """Counts per local clock hour, keyed `YYYY-MM-DD HH`."""
    rows = conn.execute(
        """
        SELECT strftime('%Y-%m-%d %H', at / 1000, 'unixepoch', 'localtime'),
               COUNT(*)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        GROUP BY 1
        ORDER BY 1
        """,
        (since, until),
    ).fetchall()
    return [{"hour": row[0], "requests": int(row[1] or 0)} for row in rows]


def daily(conn, since, until):
    """Counts per local calendar day, keyed `YYYY-MM-DD`."""
    rows = conn.execute(
        """
        SELECT strftime('%Y-%m-%d', at / 1000, 'unixepoch', 'localtime'),
               COUNT(*)
        FROM box_requests
        WHERE at >= ? AND at <= ?
        GROUP BY 1
        ORDER BY 1
        """,
        (since, until),
    ).fetchall()
    return [{"day": row[0], "requests": int(row[1] or 0)} for row in rows]
