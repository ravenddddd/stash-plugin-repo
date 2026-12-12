"""The settings page's statistics: the request log and the image cache.

Nothing here talks to a source or downloads anything; the request rows are
written by `services/source/client.py`, the image rows by `store/images.py`, and both
ops read them back as aggregates.
"""

import datetime

from ..store import db, requests
from ..store.cache import images as image_store
from ..store.cache import shot_cache, trailers

HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS
# The bucket unit a range gets: hours up to two days, days up to a month,
# weeks up to half a year, months beyond it. The page draws at most ~48 bars
# for the hourly case and a few dozen for the others.
HOURS_48 = 48 * HOUR_MS
DAYS_30 = 30 * DAY_MS
DAYS_183 = 183 * DAY_MS


def _range(payload):
    """`(from, to)` in milliseconds, both inclusive.

    Absent bounds mean the last 24 hours. The end is capped at now: a custom
    range can end at today's midnight and must not draw empty bars for hours
    that have not happened yet.
    """
    now = db.now_ms()
    try:
        since = int(payload.get("from"))
    except (TypeError, ValueError):
        since = now - DAY_MS
    try:
        until = int(payload.get("to"))
    except (TypeError, ValueError):
        until = now
    if since > until:
        since, until = until, since
    until = min(until, now)
    if since > until:
        since = until
    return since, until


def _at(moment):
    return int(moment.timestamp() * 1000)


def _midnight(day):
    return _at(datetime.datetime(day.year, day.month, day.day))


def _series(conn, since, until):
    """The bar strip's buckets, gap-filled, and the unit they are counted in.

    The labels come from the host's local clock (`strftime(..., 'localtime')`
    in `store/requests.py`), which is the same clock the range's dates are
    interpreted on. A first or last week/month may cover only part of the
    selected range; its bar is that part.
    """
    span = until - since
    start = datetime.datetime.fromtimestamp(since / 1000.0)
    end = datetime.datetime.fromtimestamp(until / 1000.0)
    if span <= HOURS_48:
        counts = {
            row["hour"]: row["requests"]
            for row in requests.hourly(conn, since, until)
        }
        cursor = start.replace(minute=0, second=0, microsecond=0)
        stop = end.replace(minute=0, second=0, microsecond=0)
        series = []
        while cursor <= stop:
            label = cursor.strftime("%Y-%m-%d %H")
            series.append({"at": _at(cursor), "requests": counts.get(label, 0)})
            cursor += datetime.timedelta(hours=1)
        return "hour", series

    counts = {
        row["day"]: row["requests"]
        for row in requests.daily(conn, since, until)
    }
    first = start.date()
    last = end.date()
    if span < DAYS_30:
        series = []
        cursor = first
        while cursor <= last:
            series.append({
                "at": _midnight(cursor),
                "requests": counts.get(cursor.isoformat(), 0),
            })
            cursor += datetime.timedelta(days=1)
        return "day", series
    if span < DAYS_183:
        totals = {}
        for day, value in counts.items():
            monday = datetime.date.fromisoformat(day)
            monday -= datetime.timedelta(days=monday.weekday())
            totals[monday] = totals.get(monday, 0) + value
        cursor = first - datetime.timedelta(days=first.weekday())
        stop = last - datetime.timedelta(days=last.weekday())
        series = []
        while cursor <= stop:
            series.append({
                "at": _midnight(cursor),
                "requests": totals.get(cursor, 0),
            })
            cursor += datetime.timedelta(days=7)
        return "week", series
    totals = {}
    for day, value in counts.items():
        moment = datetime.date.fromisoformat(day)
        key = (moment.year, moment.month)
        totals[key] = totals.get(key, 0) + value
    series = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        series.append({
            "at": _midnight(datetime.date(year, month, 1)),
            "requests": totals.get((year, month), 0),
        })
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return "month", series


def box_stats(conn, payload, _plugin_dir=None):
    """`stats.box` — one selected range's summary, breakdowns and bars.

    The page asks for its window (a preset or the custom dates) and gets that
    range only; the bucket unit is chosen here from the span, so a week is
    seven daily bars and a year is twelve monthly ones.
    """
    payload = payload if isinstance(payload, dict) else {}
    since, until = _range(payload)
    unit, series = _series(conn, since, until)
    summary = requests.summary(conn, since, until)
    summary["busiest"] = max(
        (bucket["requests"] for bucket in series), default=0
    )
    return {
        "from": since,
        "to": until,
        "bucket": unit,
        "summary": summary,
        "buckets": series,
        "by_endpoint": requests.by_endpoint(conn, since, until),
        "by_op": requests.by_op(conn, since, until),
        "by_caller": requests.by_caller(conn, since, until),
    }


def media_stats(conn, payload, _plugin_dir=None):
    """`stats.media` — the shot and trailer pools, side by side.

    The two budgets come from the page (the settings), so each usage figure is
    measured against the cap its own trim uses.
    """
    payload = payload if isinstance(payload, dict) else {}
    return {
        "shots": shot_cache.stats(conn, payload.get("shots_budget_mb")),
        "trailers": trailers.stats(conn, payload.get("trailers_budget_mb")),
    }


def image_stats(conn, payload, _plugin_dir=None):
    """`stats.images` — the cache ledger as the settings page draws it.

    `budget_mb` comes from the page (the `imageCacheMb` setting), so the
    usage figure is measured against the same cap the trim uses. The shared
    pool stats give the common fields; the image card adds the prefetch
    backlog and the per-status breakdown.
    """
    payload = payload if isinstance(payload, dict) else {}
    try:
        budget_mb = int(payload.get("budget_mb"))
    except (TypeError, ValueError):
        budget_mb = image_store.DEFAULT_CACHE_MB
    result = image_store.stats(conn, budget_mb)
    result["missing"] = image_store.missing_count(conn, db.now_ms())
    result["by_status"] = image_store.by_status(conn)
    return result
