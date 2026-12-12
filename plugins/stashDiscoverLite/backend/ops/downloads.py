"""The download ledger, as the pages read it.

`downloads.list` is one local read — it never talks to a downloader; the
heartbeat is what refreshes the rows. `downloads.clear` is the reader's
"stop tracking", which also lifts the scene's lock.
"""

import json

from ..core import values
from ..core.errors import PluginError
from ..services import downloads_poll, importer
from ..store import catalog, db, downloads

# The status groups the filter menu offers, one per badge colour. The front
# end keeps only the labels; the mapping lives here so a badge, a filter and a
# sort never disagree.
GROUPS = ("active", "completed", "attention", "error")
GROUP_ORDER = {group: index for index, group in enumerate(GROUPS)}
SORTS = ("date", "title", "status")


def _endpoint(row):
    return str(row.get("scene_key") or "").rpartition(":")[0]


def _scene_id(row):
    return str(row.get("scene_key") or "").rpartition(":")[2]


def _warnings_count(row):
    try:
        parsed = json.loads(row.get("warnings") or "[]")
    except ValueError:
        return 0
    return len(parsed) if isinstance(parsed, list) else 0


def _group(row):
    """The row's colour group, for the filter and the badge.

    The page's badge text stays finer grained (awaiting import, conflict, …);
    the colour is the group's, so a filter and the badges it keeps always
    agree.
    """
    status = str(row.get("status") or "")
    if status in downloads.ACTIVE:
        return "active"
    if status == "done":
        if row.get("error"):
            return "attention"
        return "active" if int(row.get("import_enabled") or 0) else "completed"
    if status == "imported":
        return "attention" if _warnings_count(row) else "completed"
    if status in ("cancelled", "no_release"):
        return "attention"
    return "error"


def _cards(conn, rows, plugin_dir):
    pairs = [
        (_endpoint(row), _scene_id(row))
        for row in rows
        if _endpoint(row) and _scene_id(row)
    ]
    return catalog.cards_for(conn, pairs, plugin_dir) if pairs else {}


def _attach_scene(rows, cards):
    for row in rows:
        card = cards.get((_endpoint(row), _scene_id(row))) or {}
        images = card.get("images") or []
        row["cover"] = images[0] if images else ""
        row["cover_local"] = str(card.get("cover_local") or "")
        row["scene_title"] = str(card.get("title") or "")
        row["scene_code"] = str(card.get("code") or "")


def _search_text(row):
    return " ".join(
        str(value or "")
        for value in (
            row.get("title"),
            row.get("scene_title"),
            row.get("scene_code"),
            _scene_id(row),
        )
    ).casefold()


def _title_key(row):
    return (
        str(row.get("title") or "")
        or str(row.get("scene_title") or "")
        or _scene_id(row)
    ).casefold()


def _list(value):
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value or "")
    return [part.strip() for part in text.split(",") if part.strip()]


def list_rows(conn, payload, plugin_dir=None):
    """The ledger, filtered, sorted and paged here rather than on the page.

    `scene_keys` is the push lock's read: those rows come back whole. Without
    it the page's own query applies: a search over title/scene title/code and
    the scene id, a source endpoint, a downloader provider, status groups, a
    sort and a page.
    The distinct providers ride along for the toolbar's downloader menu. Only
    the page rows get the catalog join unless the search or title sort needs
    the scene fields first.
    """
    payload = payload if isinstance(payload, dict) else {}
    scene_keys = payload.get("scene_keys")
    paged = not isinstance(scene_keys, list)
    rows = downloads.listing(conn, scene_keys if not paged else None)
    for row in rows:
        row["group"] = _group(row)

    source = str(payload.get("source") or "").strip().lower()
    if source:
        rows = [row for row in rows if _endpoint(row).lower() == source]
    downloader = str(payload.get("downloader") or "").strip().lower()
    query = str(payload.get("q") or "").strip().casefold()
    sort = str(payload.get("sort") or "date")
    if sort not in SORTS:
        sort = "date"
    direction = "asc" if str(payload.get("dir") or "") == "asc" else "desc"
    statuses = {value for value in _list(payload.get("status")) if value in GROUPS}
    page = values.clamp_int(payload.get("page"), 1, 100000, 1)
    per = values.clamp_int(payload.get("per"), 1, 1000, 40)

    cards = {}
    if not paged:
        cards = _cards(conn, rows, plugin_dir)
        _attach_scene(rows, cards)
    elif query or sort == "title":
        cards = _cards(conn, rows, plugin_dir)
        _attach_scene(rows, cards)
        if query:
            rows = [row for row in rows if query in _search_text(row)]

    downloaders = sorted(
        {
            str(row.get("provider") or "").lower()
            for row in rows
            if row.get("provider")
        }
    )
    if statuses:
        rows = [row for row in rows if row["group"] in statuses]
    if downloader:
        rows = [
            row
            for row in rows
            if str(row.get("provider") or "").lower() == downloader
        ]
    total = len(rows)

    if sort == "title":
        rows.sort(key=_title_key, reverse=direction == "desc")
    elif sort == "status":
        rows.sort(
            key=lambda row: GROUP_ORDER.get(row["group"], 0),
            reverse=direction == "desc",
        )
    else:
        rows.sort(
            key=lambda row: int(row.get("added_at") or 0),
            reverse=direction == "desc",
        )

    if paged:
        start = (page - 1) * per
        rows = rows[start : start + per]
        if not cards:
            _attach_scene(rows, _cards(conn, rows, plugin_dir))
    return {
        "downloads": rows,
        "total": total,
        "downloaders": downloaders,
    }


def import_now(conn, payload, plugin_dir=None):
    """Queues one row for the heartbeat's import pass.

    The import itself must not run as a Stash task (the job queue is serial,
    so a task that waits for its own scan deadlocks); it runs in the daemon,
    where the queue is free. This only marks the row and wakes the heartbeat.
    """
    payload = payload if isinstance(payload, dict) else {}
    scene_key = str(payload.get("scene_key") or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    row = downloads.get(conn, scene_key)
    if row is None:
        raise PluginError("downloads.actionMissing")
    if not int(row.get("import_enabled", 1) or 0):
        raise PluginError("downloads.importDisabled")
    if row["status"] in ("downloading", "untracked"):
        raise PluginError("downloads.notDone")
    # The row's last failure reason stays until this attempt answers: the
    # importer reads a "group missing"/"tag missing" marker to relax the
    # policy's actions instead of failing the same way again.
    downloads.update(
        conn,
        scene_key,
        {"status": "importing", "checked_at": db.now_ms()},
    )
    downloads_poll.wake(plugin_dir or "")
    return {"queued": True, "status": "importing"}


def list_files(conn, payload, _plugin_dir=None, stash=None):
    """The videos a row can pick from, for the manual import dialog."""
    payload = payload if isinstance(payload, dict) else {}
    scene_key = str(payload.get("scene_key") or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    return importer.candidates(conn, stash, scene_key)


def pick_file(conn, payload, plugin_dir=None, stash=None):
    """Records the reader's file and queues the import for it."""
    payload = payload if isinstance(payload, dict) else {}
    scene_key = str(payload.get("scene_key") or "").strip()
    path = str(payload.get("path") or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    row = importer.choose_file(conn, stash, scene_key, path)
    downloads_poll.wake(plugin_dir or "")
    return {"row": row}


def refresh_row(conn, payload, plugin_dir=None, stash=None):
    """Runs the catch-up steps on a row that is already imported."""
    payload = payload if isinstance(payload, dict) else {}
    scene_key = str(payload.get("scene_key") or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    metadata = payload.get("metadata") is True
    generate = payload.get("generate") is True
    if not metadata and not generate:
        raise ValueError("nothing to do")
    row = importer.refresh(
        conn,
        stash,
        scene_key,
        metadata=metadata,
        generate=generate,
        plugin_dir=plugin_dir or "",
    )
    return {"row": row}


def clear_row(conn, payload, _plugin_dir=None):
    payload = payload if isinstance(payload, dict) else {}
    scene_key = str(payload.get("scene_key") or "").strip()
    if not scene_key:
        raise ValueError("scene_key is required")
    row = downloads.get(conn, scene_key)
    if row is not None and row["status"] == "importing":
        raise PluginError("downloads.actionImporting")
    return {"removed": downloads.clear(conn, scene_key)}
