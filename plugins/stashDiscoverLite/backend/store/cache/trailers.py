"""The preview-trailer cache.

data18's preview mp4 sits on a hotlink-protected host: a browser request from
the plugin page is refused, and a browser cannot set the Referer the host
wants. The backend downloads it once with that header and serves it from the
plugin's own assets, like the image cache does for covers.

DMM's preview mp4 (r18's `sample_url`) is public, but the reader's browser may
not have a route to the host; the backend downloads it the same way, with a
DMM Referer.

The transfer runs as a Stash plugin task (`Trailer` in the manifest): a preview
can be over 100 MB, and a task is the only place the plugin can report
progress — Stash reads the `\\x01p\\x02` lines on stderr and updates the job.
The task marks the row `downloading` and refreshes `bytes`/`total_bytes` as the
body arrives; `trailer.ensure` is a cheap lookup the carousel polls, so the bar
keeps working when the modal is closed and reopened.
"""

import hashlib
import json
import os
import urllib.error
import urllib.request

from ... import PLUGIN_ID
from ...services import scrapers
from .. import db, fields
from .pool import Pool, asset_path

DEFAULT_CACHE_MB = 2048
ERROR_TTL_MS = 3600 * 1000
# How long a `downloading` row is trusted before a fresh call may start over:
# the task refreshes `accessed_at` on every chunk, so this only expires when
# the process died.
DOWNLOADING_TTL_MS = 10 * 60 * 1000
# A started task writes progress at least once a second. A row that has not
# moved for this long is checked against Stash's job queue before its progress
# is trusted again: a cancelled task is killed without cleanup, and its row
# would otherwise show the last percentage for the whole TTL.
STALE_CHECK_MS = 5 * 1000
# The single-file limit: large enough for every current source's preview.
MAX_TRAILER_BYTES = 512 * 1024 * 1024
TRAILER_TIMEOUT_S = 60
TRAILER_UA = "stashDiscoverLite"


POOL = Pool("trailer_files", DEFAULT_CACHE_MB, progress=True)


def _asset(rel_path):
    return "/plugin/{}/assets/{}".format(PLUGIN_ID, rel_path)


def lookup(conn, plugin_dir, url):
    """The local asset URL for an already-downloaded trailer, or ""."""
    if not url or not plugin_dir:
        return ""
    row = conn.execute(
        "SELECT rel_path FROM trailer_files"
        " WHERE source_url=? AND status='ok'",
        (url,),
    ).fetchone()
    if not row:
        return ""
    rel_path = row[0] or ""
    if not rel_path or not os.path.exists(asset_path(plugin_dir, rel_path)):
        conn.execute(
            "DELETE FROM trailer_files WHERE source_url=?", (url,)
        )
        conn.commit()
        return ""
    conn.execute(
        "UPDATE trailer_files SET accessed_at=? WHERE source_url=?",
        (db.now_ms(), url),
    )
    conn.commit()
    return _asset(rel_path)


def _declared_length(value):
    """A header's length as an int, or 0 when it is missing or unusable."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _resume_total(header, offset):
    """The full length a `Content-Range: bytes 12-99/100` announces.

    `0` means the response did not name a total (`*`); None means the header
    does not line up with the part we asked to continue.
    """
    try:
        unit, rest = str(header or "").split(" ", 1)
        span, total = rest.split("/", 1)
        start = span.split("-", 1)[0]
        if unit.lower() != "bytes" or int(start) != offset:
            return None
        return 0 if total.strip() == "*" else int(total)
    except (AttributeError, TypeError, ValueError):
        return None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _download(
    url,
    part_path,
    extra_headers=None,
    max_bytes=MAX_TRAILER_BYTES,
    on_progress=None,
):
    """Append one trailer's body to `part_path`, resuming a partial file.

    A part left by an earlier attempt is continued with a `Range` request; a
    server that ignores the range starts the file over. The finished length is
    checked against the length the response declared, so a transfer that ends
    early is an error rather than a short file.

    `on_progress(size, total)` runs after every chunk, with the file's length
    so far and the full length (0 when the response did not declare one).
    Returns `(size, total)` once the body is complete.
    """
    headers = {"User-Agent": TRAILER_UA, "Accept": "video/*"}
    for key, value in (extra_headers or {}).items():
        headers[str(key)] = str(value)
    offset = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    if offset:
        headers["Range"] = "bytes={}-".format(offset)

    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=TRAILER_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        if offset and exc.code == 416:
            # The part already holds the whole file; drop it and start over.
            _remove(part_path)
        raise

    with response:
        content_type = (response.headers.get("Content-Type") or "").lower()
        if not content_type.startswith("video/"):
            raise ValueError(
                "unsupported trailer type: {}".format(content_type)
            )
        status = getattr(response, "status", None) or 200
        if offset and status == 206:
            total = _resume_total(
                response.headers.get("Content-Range"), offset
            )
            if total is None:
                raise ValueError("unexpected resume response")
            mode = "ab"
        else:
            # A full body: the first attempt, or a server that answered the
            # range request with the whole file. Start the file over.
            offset = 0
            total = _declared_length(response.headers.get("Content-Length"))
            mode = "wb"

        size = offset
        with open(part_path, mode) as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("trailer too large")
                handle.write(chunk)
                if on_progress is not None:
                    try:
                        on_progress(size, total)
                    except Exception:
                        # A progress write must never lose the download.
                        pass
    if not size:
        raise ValueError("empty trailer")
    if total and size != total:
        raise ValueError(
            "incomplete trailer: {}/{} bytes".format(size, total)
        )
    return size, total


def _discover(plugin_dir, links):
    """Ask the ordered scraper rules for the scene's preview URL."""
    try:
        return scrapers.trailer_only(plugin_dir or "", links)
    except Exception:
        return ""


def _links(conn, endpoint, scene_id):
    """The scene's stored links, or None when the catalog has no such row."""
    row = conn.execute(
        "SELECT urls_json FROM scenes WHERE endpoint=? AND box_scene_id=?",
        (endpoint, scene_id),
    ).fetchone()
    if row is None:
        return None
    return fields.url_list(json.loads(row[0] or "[]"), fields.MAX_URLS)


def _resolve(conn, payload, plugin_dir):
    """`(url, policy)`: the caller's URL, or the rule's answer for the scene."""
    url = fields.optional_text(payload.get("url"), 2000).strip()
    if url:
        policy = scrapers.trailer_policy(plugin_dir, url)
        if policy is not None:
            return url, policy
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    links = _links(conn, endpoint, scene_id) or []
    found = _discover(plugin_dir, links)
    if not found:
        return "", None
    return found, scrapers.trailer_policy(plugin_dir, found)


def _row(conn, url):
    return conn.execute(
        "SELECT status, error, bytes, total_bytes, accessed_at"
        " FROM trailer_files WHERE source_url=?",
        (url,),
    ).fetchone()


def _trailer_job_active(stash):
    """Whether a `Trailer` task is running or queued; None when unknown.

    Stash's own queue is the only signal that a transfer is still alive once
    its progress stops moving: cancelling a job kills the process, and the row
    it was writing stays `downloading`.
    """
    if stash is None:
        return None
    try:
        for job in stash.job_queue():
            description = str((job or {}).get("description") or "")
            if description.endswith(": Trailer"):
                return True
    except Exception:  # noqa: BLE001 - an unreadable queue is not a dead task
        return None
    return False


def ensure(conn, payload, plugin_dir=None, stash=None):
    """The cache lookup the carousel polls.

    `ok` carries the local asset; `downloading` carries the transfer's
    `bytes`/`total`; `error` keeps a failed preview out of the way for an
    hour; `ready` means a `Trailer` task should fetch it.
    """
    if not scrapers.trailers_enabled():
        return {"status": "off", "url": "", "cached": False}
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    links = _links(conn, endpoint, scene_id)
    if links is None:
        return {"status": "missing", "url": "", "cached": False}
    if not plugin_dir:
        return {"status": "error", "url": "", "error": "no plugin dir"}
    url, _policy = _resolve(conn, payload, plugin_dir)
    if not url:
        return {
            "status": "none" if links else "nosource",
            "url": "",
            "cached": False,
        }
    local = lookup(conn, plugin_dir, url)
    if local:
        return {"status": "ok", "url": local, "cached": True, "source": url}

    now = db.now_ms()
    row = _row(conn, url)
    force = payload.get("force") is True
    if row is not None:
        status, error, size, total, at = row
        if status == "downloading" and now - (at or 0) < DOWNLOADING_TTL_MS:
            if now - (at or 0) >= STALE_CHECK_MS:
                # The row stopped moving. Only a live `Trailer` job explains
                # that; without one the task was cancelled (or crashed) and
                # its last percentage would otherwise stick for ten minutes.
                if _trailer_job_active(stash) is False:
                    conn.execute(
                        "DELETE FROM trailer_files WHERE source_url=?", (url,)
                    )
                    conn.commit()
                    return {
                        "status": "ready",
                        "url": "",
                        "cached": False,
                        "source": url,
                    }
            return {
                "status": "downloading",
                "url": "",
                "cached": False,
                "source": url,
                "bytes": int(size or 0),
                "total": int(total or 0),
            }
        if (
            status == "error"
            and not force
            and now - (at or 0) < ERROR_TTL_MS
        ):
            return {
                "status": "error",
                "url": "",
                "cached": False,
                "source": url,
                "error": error or "download failed",
            }
    return {"status": "ready", "url": "", "cached": False, "source": url}


def _part_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _start(conn, url, now, size=0):
    """Marks the row `downloading` before the first byte arrives.

    `size` is a resumed part's length, so the progress `ensure` reports starts
    where the transfer will.
    """
    conn.execute(
        "INSERT INTO trailer_files(source_url, rel_path, bytes, total_bytes,"
        " status, error, fetched_at, accessed_at)"
        " VALUES(?, '', ?, 0, 'downloading', '', ?, ?)"
        " ON CONFLICT(source_url) DO UPDATE SET"
        " rel_path='', bytes=?, total_bytes=0, status='downloading',"
        " error='', accessed_at=excluded.accessed_at",
        (url, size, now, now, size),
    )
    conn.commit()


def download(conn, payload, plugin_dir, on_progress=None):
    """Fetch the preview into the cache; the `Trailer` task's body.

    The row exists as `downloading` for the whole transfer, so a second call
    (a reopened modal, a queued duplicate job) does not start another copy and
    `ensure` can report the progress. `on_progress(size, total)` receives the
    same numbers the row holds.
    """
    if not plugin_dir:
        return {"status": "error", "url": "", "error": "no plugin dir"}
    if not scrapers.trailers_enabled():
        return {"status": "off", "url": "", "cached": False}
    url, policy = _resolve(conn, payload, plugin_dir)
    if not url:
        return {"status": "none", "url": "", "cached": False}
    local = lookup(conn, plugin_dir, url)
    if local:
        return {"status": "ok", "url": local, "cached": True}

    now = db.now_ms()
    row = _row(conn, url)
    force = payload.get("force") is True
    if row is not None:
        status, error, _size, _total, at = row
        if status == "downloading" and now - (at or 0) < DOWNLOADING_TTL_MS:
            return {"status": "downloading", "url": "", "cached": False}
        if (
            status == "error"
            and not force
            and now - (at or 0) < ERROR_TTL_MS
        ):
            return {
                "status": "error",
                "url": "",
                "cached": False,
                "error": error or "download failed",
            }

    name = hashlib.sha1(url.encode("utf-8")).hexdigest() + ".mp4"
    rel_path = "cache/trailers/" + name
    target = asset_path(plugin_dir, rel_path)
    part = target + ".part"
    os.makedirs(os.path.dirname(target), exist_ok=True)

    # At most one ledger write a second: each commit takes the database's
    # write lock, and a fast link would otherwise starve every other
    # operation (a cleanup op was seen waiting on a 100 MB transfer). The
    # stderr progress still goes out per chunk for Stash's job queue.
    last = [0]

    def mark(size, total):
        now = db.now_ms()
        if now - last[0] >= 1000:
            last[0] = now
            conn.execute(
                "UPDATE trailer_files SET bytes=?, total_bytes=?,"
                " accessed_at=? WHERE source_url=?",
                (size, total, now, url),
            )
            conn.commit()
        if on_progress is not None:
            on_progress(size, total)

    _start(conn, url, now, _part_size(part))
    try:
        size, _total = _download(
            url,
            part,
            (policy or {}).get("headers") or {},
            MAX_TRAILER_BYTES,
            mark,
        )
    except Exception as exc:  # network, content type, size, short body
        _record_error(
            conn, url, str(exc)[:200], db.now_ms(), size=_part_size(part)
        )
        return {
            "status": "error",
            "url": "",
            "cached": False,
            "error": str(exc)[:200],
            "source": url,
        }

    os.replace(part, target)

    POOL.record(
        conn,
        url,
        rel_path,
        "",
        size,
        "ok",
        db.now_ms(),
        total_bytes=size,
    )
    conn.commit()
    # The file just written is the one the caller is about to play (or the
    # task is about to report); the trim must not take it, even when it alone
    # is larger than the budget.
    POOL.trim(conn, plugin_dir, POOL.budget(payload), keep={url})
    # The trim unlinked files and deleted their ledger rows in the current
    # transaction; commit it here, or a connection closed by the task rolls
    # the deletions back and leaves 'ok' rows pointing at missing files.
    conn.commit()
    if url not in POOL.present(conn, [url]):
        return {
            "status": "error",
            "url": "",
            "cached": False,
            "error": "evicted",
            "source": url,
        }
    return {
        "status": "ok",
        "url": _asset(rel_path),
        "cached": False,
        "source": url,
    }


def _record_error(conn, url, message, now, size=0):
    """Keeps a failed preview out of the way for an hour.

    `size` is what the partial file already holds, so a forced retry (or one
    after the hour) resumes instead of starting over.
    """
    POOL.record(conn, url, "", "", size, "error", now, error=message)
    conn.commit()


def stats(conn, budget_mb=None):
    """The trailer pool as the settings page draws it."""
    return POOL.stats(conn, budget_mb)


def _clear_parts(plugin_dir):
    """Removes partial transfers the ledger does not name."""
    directory = os.path.join(plugin_dir, "assets", "cache", "trailers")
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if name.endswith(".part"):
            _remove(os.path.join(directory, name))


def clear(conn, plugin_dir):
    """Deletes every trailer file, partial transfer and ledger row."""
    removed = POOL.clear(conn, plugin_dir)
    _clear_parts(plugin_dir)
    return removed
