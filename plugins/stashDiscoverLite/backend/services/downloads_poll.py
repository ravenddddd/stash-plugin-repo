"""Refresh the download ledger from the downloaders.

Called by the resident heartbeat, never by a page. Each provider the ledger
still watches is asked once for the states of the torrents it took: tracked
rows by hash, and untracked ones against the provider's whole list, matched by
the per-scene save folder the push gave them (or, failing that, by release
name). Nothing here runs long work; a completed download only marks its row,
and the import step is a separate task.

A row's provider is the one it was pushed to, not the currently selected one:
its keys come from `DOWNLOADER_KEYS[provider]`, so switching the default
downloader leaves the old rows polling where they were.
"""

import os
import re

from ..core import log
from ..core import settings as settings_service
from ..store import db, downloads
from . import downloader

# The states that still need watching. `done` waits for its import; `error`
# and `unknown` are the reader's to retry.
WATCHED = ("downloading", "untracked")

# An import task that died (Stash stopped, the process was killed) leaves its
# row `importing`; past this window the row is handed back to the reader.
IMPORT_STALE_MS = 15 * 60 * 1000

# An untracked row is claimed by a full client list, so it keeps the fast beat
# only while claiming is plausible; after that it is still tried, just on the
# idle beat, and past the timeout it becomes an error the reader can act on.
UNTRACKED_ACTIVE_MS = 5 * 60 * 1000
UNTRACKED_TIMEOUT_MS = 10 * 60 * 1000

# How often the heartbeat asks Stash about an import's scan job. The job id
# is known, so a cancelled scan is noticed long before the stale window.
IMPORT_JOB_CHECK_MS = 30 * 1000

# Leftover claim tags are swept at most this often per provider: the tag menu
# is cosmetic, and a sweep is two calls to the client.
CLEANUP_INTERVAL_MS = 60 * 60 * 1000
_last_sweep = 0


def claim_cleanup_due(now=None):
    """Whether the claim-tag sweep's interval has passed.

    Read before `stash.config()`, so an idle heartbeat does not pay for that
    Stash call on every pass.
    """
    at = db.now_ms() if now is None else now
    # Zero is "never swept", not "swept at the epoch".
    return _last_sweep == 0 or at - _last_sweep >= CLEANUP_INTERVAL_MS


def sweep_claim_tags(cfg, conn=None, now=None):
    """Deletes claim tags the selected downloader still lists but nothing uses.

    qB 4.6 keeps tag definitions after the torrent that wore them is gone, so
    a canceled push leaves its `sdl-…` name behind. The heartbeat calls this
    when `claim_cleanup_due` says so; the interval keeps an idle plugin from
    asking the client more than once an hour.

    A ledger row naming a deleted tag loses that value too: the claim can no
    longer find anything, while the save-folder and name fallbacks still can.
    """
    global _last_sweep
    at = db.now_ms() if now is None else now
    _last_sweep = at
    provider = str(downloader.name(cfg) or "").strip().lower()
    if not provider:
        return 0
    cleaned = downloader.cleanup_claim_tags(cfg, provider)
    if not cleaned:
        return 0
    log.info(
        "claim tag cleanup: {} removed from {}".format(len(cleaned), provider)
    )
    if conn is not None:
        wanted = set(cleaned)
        for row in downloads.listing(conn):
            if str(row.get("claim_tag") or "") in wanted:
                downloads.update(conn, row["scene_key"], {"claim_tag": ""})
    return len(cleaned)

# qBittorrent's torrent states. The client spells them mixed-case
# (`stalledUP`, `missingFiles`); the comparison lowercases the answer, so the
# sets are lower-case too — a mixed-case set silently matched neither and a
# stalled torrent stayed `downloading` forever.
QB_DONE = {
    "uploading",
    "stalledup",
    "queuedup",
    "pausedup",
    "forcedup",
    "checkingup",
    "moving",
}
QB_ERROR = {"error", "missingfiles"}
# qBittorrent's "infinity" ETA when the rate or remaining time is unknown.
QB_UNKNOWN_ETA = 8640000

# Transmission's `status` enum: 5 is seed wait, 6 is seeding.
TR_DONE = (5, 6)


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value):
    return min(1.0, max(0.0, _num(value)))


def _path(value):
    """A save path compared the way two clients spell it, not byte for byte."""
    return str(value or "").replace("\\", "/").rstrip("/").lower()


def _name(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _qb_values(item):
    state = str(item.get("state") or "")
    status = (
        "error"
        if state.lower() in QB_ERROR
        else "done"
        if state.lower() in QB_DONE or _clamp(item.get("progress")) >= 1
        else "downloading"
    )
    eta = int(_num(item.get("eta")))
    return {
        "status": status,
        "state": state,
        "progress": _clamp(item.get("progress")),
        "dlspeed": int(_num(item.get("dlspeed"))),
        "eta": 0 if eta >= QB_UNKNOWN_ETA else eta,
        "content_path": str(item.get("content_path") or ""),
        "torrent_id": str(item.get("hash") or ""),
    }


def _tr_values(item):
    error = int(_num(item.get("error")))
    status_code = int(_num(item.get("status")))
    # Transmission's `error`: 0 is fine, 1 a tracker warning (still moving),
    # 2 a tracker error and 3 a local error — only those two are failures.
    status = (
        "error"
        if error >= 2
        else "done"
        if status_code in TR_DONE or _clamp(item.get("percentDone")) >= 1
        else "downloading"
    )
    return {
        "status": status,
        "state": str(status_code),
        "progress": _clamp(item.get("percentDone")),
        "dlspeed": int(_num(item.get("rateDownload"))),
        "eta": int(max(0, _num(item.get("eta")))),
        "content_path": "",
        "torrent_id": str(item.get("id") or ""),
    }


def _tags(provider, item):
    """The torrent's free tags, whichever word the provider uses."""
    found = downloader.SPECS.get(str(provider or "").strip().lower())
    if not found:
        return []
    if found["label_field"] == "tags":
        return [
            tag.strip()
            for tag in str(item.get("tags") or "").split(",")
            if tag.strip()
        ]
    labels = item.get("labels")
    return [str(label) for label in labels or [] if str(label or "").strip()]


def _extract(provider, item):
    """One client's torrent in the ledger's terms: hash, folder, name, state."""
    if provider == "qbittorrent":
        return {
            "hash": str(item.get("hash") or "").lower(),
            "save": _path(item.get("save_path") or item.get("content_path")),
            "save_path": str(item.get("save_path") or ""),
            "tags": _tags(provider, item),
            "name": str(item.get("name") or ""),
            "values": _qb_values(item),
        }
    return {
        "hash": str(item.get("hashString") or "").lower(),
        "save": _path(item.get("downloadDir")),
        "save_path": str(item.get("downloadDir") or ""),
        "tags": _tags(provider, item),
        "name": str(item.get("name") or ""),
        "values": _tr_values(item),
    }


def _apply(conn, row, extracted, stash=None, auto_scan=False):
    """Writes one provider answer onto the row; completion stamps the time.

    The first answer that says "done" is also the moment to hand the row to
    the import task, when the reader asked for that. The dispatch is best
    effort: a queue that refuses it leaves the row for the manual button.
    """
    values = dict(extracted["values"])
    if extracted.get("save_path"):
        values["save_path"] = extracted["save_path"]
    if extracted["hash"]:
        values["torrent_hash"] = extracted["hash"]
    values["checked_at"] = db.now_ms()
    if values["status"] == "error":
        values["error"] = str(row.get("error") or "") or "failed"
    else:
        values["error"] = ""
    completed = values["status"] == "done" and not row.get("completed_at")
    if completed:
        values["completed_at"] = db.now_ms()
    downloads.update(conn, row["scene_key"], values)
    # A download-only row has no import half at all; the automatic scan skips
    # it even when the switch was turned on after the push.
    if completed and auto_scan and int(row.get("import_enabled", 1) or 0):
        # Queue the import in the ledger; the daemon's own pass runs it (a
        # Stash task would deadlock waiting for the scan it just queued).
        downloads.update(
            conn,
            row["scene_key"],
            {"status": "importing", "error": "", "checked_at": db.now_ms()},
        )


def _claim(row, items):
    """An untracked row's torrent: by its claim tag, folder, or release name.

    The claim tag is the identity for a push without a hash (a .torrent link
    on an older qB); folder and name stay as the fallback for rows written
    before the tag existed.
    """
    claim = str(row.get("claim_tag") or "")
    if claim:
        for item in items:
            if claim in item.get("tags") or []:
                return item
    folder = _path(row.get("save_path"))
    if folder:
        for item in items:
            if _path(item.get("save")) == folder:
                return item
    title = _name(row.get("title"))
    if title:
        for item in items:
            if _name(item.get("name")) == title:
                return item
    return None


WAKE_FILE = "downloads.wake"


def wake(plugin_dir):
    """Asks the heartbeat for a poll now instead of at its next idle tick.

    The push is the moment a row appears; waiting up to a minute for the first
    progress would read as broken. A file is the signal the daemon already
    understands (it watches its own directory), and a lost write only means
    the next scheduled tick.
    """
    if not plugin_dir:
        return
    try:
        path = os.path.join(plugin_dir, "data", WAKE_FILE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError:
        pass


def take_wake(plugin_dir):
    """Consumes the wake signal; True when a poll was asked for."""
    if not plugin_dir:
        return False
    path = os.path.join(plugin_dir, "data", WAKE_FILE)
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError:
        pass
    return False


# The word a row carries when its import died before it could finish.
IMPORT_STOPPED = "import stopped"


def unstick_imports(conn, now=None, running=None):
    """Hands crashed import rows back to the reader; returns how many moved.

    An import is a Stash task, and a canceled task (or a killed process) never
    reaches the code that writes the row, so it would stay `importing` forever.
    The heartbeat runs this before deciding whether anything needs a provider:
    an import is not a watched row, and the check itself needs no downloader.
    """
    now = now or db.now_ms()
    running = running if running is not None else set()
    moved = 0
    for row in downloads.listing(conn):
        if row["status"] != "importing":
            continue
        # This process is importing it right now: a slow mount or a long
        # Scan ahead of the import is not a crash.
        if row["scene_key"] in running:
            continue
        # The import task stamps `checked_at` when it starts; a row without one
        # (written straight as importing) falls back to the push's time.
        seen = row["checked_at"] or row["added_at"] or 0
        if now - seen <= IMPORT_STALE_MS:
            continue
        downloads.update(
            conn,
            row["scene_key"],
            {
                "status": "done",
                "error": IMPORT_STOPPED,
                "checked_at": now,
            },
        )
        moved += 1
    return moved


def _release_claim(conn, cfg, provider, row, extracted):
    """Drops the claim tag once the row has a hash again.

    The tag only exists to claim an untracked push. Removing it from the
    torrent is not the end on qB 4.6+: tags are a global list there, so the
    definition is deleted too, or the name would sit in the tag menu forever.
    """
    claim = str(row.get("claim_tag") or "")
    torrent_hash = str(extracted.get("hash") or "")
    if not claim or not torrent_hash:
        return
    if downloader.remove_tags(cfg, provider, [torrent_hash], [claim]):
        downloads.update(conn, row["scene_key"], {"claim_tag": ""})
        downloader.delete_tags(cfg, provider, [claim])


def _unstick_cancelled(conn, stash, running):
    """A row whose scan was cancelled or failed is handed back at once.

    `unstick_imports` waits out the stale window; this asks Stash about the
    job it recorded, so the reader is not left with a silent "importing" row
    for fifteen minutes. A job still running (or a row this process is
    importing) is left alone.
    """
    if stash is None:
        return
    for row in downloads.listing(conn):
        if row["status"] != "importing":
            continue
        if row["scene_key"] in (running or set()):
            continue
        job_id = str(row.get("scan_job_id") or "").strip()
        if not job_id:
            continue
        checked = int(row.get("checked_at") or 0)
        if db.now_ms() - checked < IMPORT_JOB_CHECK_MS:
            continue
        try:
            data = stash.graphql(
                "query($id:ID!){findJob(input:{id:$id}){status}}",
                {"id": job_id},
            ) or {}
        except Exception:  # noqa: BLE001 - Stash down leaves the row alone
            continue
        status = str((data.get("findJob") or {}).get("status") or "")
        if status not in ("CANCELLED", "FAILED", "STOPPING"):
            downloads.update(conn, row["scene_key"], {"checked_at": db.now_ms()})
            continue
        downloads.update(
            conn,
            row["scene_key"],
            {
                "status": "done",
                "error": "import stopped",
                "checked_at": db.now_ms(),
                "scan_job_id": "",
            },
        )


def refresh(conn, cfg, stash=None, running=None):
    """One pass over the ledger; returns whether anything still needs watching.

    A provider that cannot be reached leaves its rows as they are (the next
    tick tries again); a provider that is no longer configured turns them
    `unknown`, which is retryable — the reader can push again.
    """
    now = db.now_ms()
    # A crashed import is not a row to watch: it is a row to un-stick, so the
    # manual button can try again.
    unstick_imports(conn, now, running)
    _unstick_cancelled(conn, stash, running)
    # A Whisparr row is watched by its own poller: the downloader providers
    # here would answer "unknown", which is retryable, and a heartbeat could
    # then lift the scene's lock mid-download.
    rows = [
        row
        for row in downloads.listing(conn)
        if row["status"] in WATCHED and row["provider"] != "whisparr"
    ]
    if not rows:
        return False
    auto_scan = settings_service.auto_scan(cfg) and stash is not None
    unpolled = set()
    for provider in sorted({row["provider"] for row in rows}):
        group = [row for row in rows if row["provider"] == provider]
        module = downloader.provider_module(provider)
        endpoint = downloader.provider_endpoint(cfg, provider)
        if module is None or endpoint is None:
            for row in group:
                downloads.update(
                    conn,
                    row["scene_key"],
                    {
                        "status": "unknown",
                        "error": "not configured",
                        "checked_at": now,
                    },
                )
            continue
        hashes = [row["torrent_hash"] for row in group if row["torrent_hash"]]
        untracked = [row for row in group if not row["torrent_hash"]]
        token = downloader.provider_token(cfg, provider)
        try:
            tracked = (
                downloader.with_token(
                    module.statuses, *endpoint, hashes, token=token
                )
                if hashes
                else []
            )
            recent = (
                downloader.with_token(module.statuses, *endpoint, token=token)
                if untracked
                else []
            )
        except Exception as exc:  # a provider down is not a ledger change
            log.warn("downloads: {} poll failed: {}".format(provider, exc))
            # Its rows are unknown this pass: an untracked one must not be
            # timed out for a failure to ask the provider.
            unpolled.add(provider)
            continue
        by_hash = {}
        for item in tracked:
            extracted = _extract(provider, item)
            if extracted["hash"]:
                by_hash[extracted["hash"]] = extracted
        for row in group:
            if row["torrent_hash"]:
                extracted = by_hash.get(row["torrent_hash"].lower())
                if extracted is None:
                    downloads.update(
                        conn,
                        row["scene_key"],
                        {
                            "status": "error",
                            "error": "missing",
                            "checked_at": now,
                        },
                    )
                else:
                    _apply(conn, row, extracted, stash, auto_scan)
                    _release_claim(conn, cfg, provider, row, extracted)
                continue
            extracted = _claim(
                row, [_extract(provider, item) for item in recent]
            )
            if extracted is not None:
                _apply(conn, row, extracted, stash, auto_scan)
                _release_claim(conn, cfg, provider, row, extracted)
    remaining = [
        row for row in downloads.listing(conn) if row["status"] in WATCHED
    ]
    # Claiming is attempted every pass; the timeout only fires after a pass
    # that did not claim the row and in which its provider answered, so a
    # fresh match is never timed out and an outage never is.
    for row in remaining:
        if row["status"] != "untracked" or row["provider"] in unpolled:
            continue
        if now - (row["added_at"] or 0) < UNTRACKED_TIMEOUT_MS:
            continue
        downloads.update(
            conn,
            row["scene_key"],
            {
                "status": "error",
                "error": "claim_timeout",
                "checked_at": now,
            },
        )
    active = any(
        row["status"] == "downloading"
        or (
            row["status"] == "untracked"
            and now - (row["added_at"] or 0) <= UNTRACKED_ACTIVE_MS
        )
        for row in remaining
    )
    return active
