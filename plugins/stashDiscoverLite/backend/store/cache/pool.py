"""The ledger machinery every cache pool shares.

A pool is one table with a row per source URL (`source_url` is the primary
key), a file under `assets/<rel_path>`, a byte count and a status. The budget,
the least-recently-used trim, the statistics card and the clear action are the
same arithmetic in all three pools; only the table name, the default budget
and the columns a row carries differ.

The trim only ever considers `status='ok'` rows, both for the total and for
the rows it deletes. A pool may hold rows that are not files yet — the
trailer pool's `downloading` rows, or a failed download's `error` row — and
evicting those would throw away progress or a backoff the caller still needs.
"""

import concurrent.futures
import hashlib
import os

from .. import db

DAY_MS = 24 * 60 * 60 * 1000
# The fetch pool both media caches use: the sources answer too slowly to
# download a batch one at a time, and the database stays on the main thread.
WORKERS = 4
# The image pool's folder under `assets/`. The row paths are `cache/<sha1>.<ext>`
# (see `images.localize`); `present_paths` is the only reader of the shape.
IMAGE_DIR = "cache/"
# Above this many paths one directory scan is cheaper than one stat each
# (and a network mount makes every stat dearer); below it the whole-directory
# read of a large cache costs more than the few stats it replaces.
SCAN_THRESHOLD = 64


def _directory_names(path):
    try:
        with os.scandir(path) as entries:
            return {entry.name for entry in entries}
    except OSError:
        # An unreadable pool folder means every path is gone; the callers
        # blank the paths and the next fetch rebuilds the cache.
        return set()


def present_paths(root, rel_paths, rel_dir=IMAGE_DIR):
    """The paths whose direct child of `root/rel_dir` is really there.

    A read uses this to hide a path whose file is gone without writing the
    ledger; `images.reconcile` uses it to find the rows to delete. A small
    page takes one stat per path, a full one a single directory scan.
    """
    norm_root = os.path.normpath(root)
    folder = os.path.normpath(os.path.join(norm_root, rel_dir))
    wanted = {
        rel for rel in rel_paths if rel and rel.startswith(rel_dir)
    }
    if not wanted:
        return set()
    if len(wanted) <= SCAN_THRESHOLD:
        live = set()
        for rel_path in wanted:
            path = asset_path_in(norm_root, rel_path)
            if (
                path
                and os.path.dirname(path) == folder
                and os.path.exists(path)
            ):
                live.add(rel_path)
        return live
    names = _directory_names(folder)
    prefix = len(rel_dir)
    return {
        rel_path for rel_path in wanted if rel_path[prefix:] in names
    }


def asset_path_in(root, rel_path):
    """`rel_path` resolved under `root`, or "" when it would leave it.

    `rel_path` is written by this plugin, but a restored snapshot can carry
    any string in it. A bare join would let cache cleanup unlink a file
    outside `root`, so a path that escapes is refused here rather than
    followed.
    """
    if not rel_path:
        return ""
    root = os.path.normpath(root)
    path = os.path.normpath(os.path.join(root, rel_path))
    if not path.startswith(root + os.sep):
        return ""
    return path


def asset_path(plugin_dir, rel_path):
    """Where a pool's `rel_path` lives, or "" when it would escape assets/."""
    return asset_path_in(os.path.join(plugin_dir, "assets"), rel_path)


class Pool:
    """One cache table, with the operations every cache repeats."""

    def __init__(self, table, default_mb, content_type=False, progress=False):
        self.table = table
        self.default_mb = default_mb
        # `content_type` is the column the image and shot ledgers keep from
        # the response; `progress` is the trailer pool's total_bytes/error
        # pair, written by the download task.
        self._content_type = content_type
        self._progress = progress

    def budget(self, payload, key="cache_mb"):
        """The byte budget a pool operation was asked for."""
        try:
            mb = int((payload or {}).get(key))
        except (TypeError, ValueError):
            mb = self.default_mb
        return max(16, mb) * 1024 * 1024

    def record(
        self,
        conn,
        url,
        rel_path,
        content_type,
        size,
        status,
        now,
        total_bytes=0,
        error="",
    ):
        """Writes or replaces one row; the caller commits."""
        if self._progress:
            conn.execute(
                "INSERT INTO {table}(source_url, rel_path, bytes,"
                " total_bytes, status, error, fetched_at, accessed_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(source_url) DO UPDATE SET"
                " rel_path=excluded.rel_path, bytes=excluded.bytes,"
                " total_bytes=excluded.total_bytes, status=excluded.status,"
                " error=excluded.error, fetched_at=excluded.fetched_at,"
                " accessed_at=excluded.accessed_at".format(table=self.table),
                (url, rel_path, size, total_bytes, status, error, now, now),
            )
            return
        conn.execute(
            "INSERT INTO {table}(source_url, rel_path, content_type, bytes,"
            " status, fetched_at, accessed_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(source_url) DO UPDATE SET"
            " rel_path=excluded.rel_path, content_type=excluded.content_type,"
            " bytes=excluded.bytes, status=excluded.status,"
            " fetched_at=excluded.fetched_at, accessed_at=excluded.accessed_at"
            .format(table=self.table),
            (url, rel_path, content_type, size, status, now, now),
        )

    def localize(
        self,
        conn,
        plugin_dir,
        urls,
        budget_bytes,
        rel_dir,
        fetch,
        headers_for,
        limit,
        error_ttl_ms=60 * 60 * 1000,
        force=False,
    ):
        """Fetch a batch into this pool; returns `(files, errors, evicted)`.

        The caller says which URLs it wants and how to fetch one; the pool
        owns the ledger side every cache repeats: a cached row is served and
        touched, a recent failure is kept out of the way, the rest is fetched
        in parallel, written under `rel_dir`, recorded, trimmed and re-checked
        against the ledger.

        `fetch(url, headers)` answers `(bytes, content_type, extension)` and
        `headers_for(url)` the request's headers. `force` ignores the failure
        TTL, for a reader who asked to retry now.
        """
        files = {}
        errors = {}
        missing = []
        seen = set()
        now = db.now_ms()
        for raw in urls[:limit]:
            url = raw.strip() if isinstance(raw, str) else ""
            if not url.startswith(("http://", "https://")):
                continue
            if url in seen:
                continue
            seen.add(url)
            row = conn.execute(
                "SELECT rel_path, status, fetched_at FROM {table}"
                " WHERE source_url=?".format(table=self.table),
                (url,),
            ).fetchone()
            if row:
                rel_path, status, fetched_at = row
                if (
                    status == "ok"
                    and rel_path
                    and os.path.exists(asset_path(plugin_dir, rel_path))
                ):
                    conn.execute(
                        "UPDATE {table} SET accessed_at=?"
                        " WHERE source_url=?".format(table=self.table),
                        (now, url),
                    )
                    files[url] = rel_path
                    continue
                if (
                    status != "ok"
                    and not force
                    and now - (fetched_at or 0) < error_ttl_ms
                ):
                    errors[url] = status
                    continue
                if status == "ok" and rel_path:
                    # The file is gone (a plugin update or a manual delete):
                    # give the row another chance instead of serving a dead
                    # path.
                    conn.execute(
                        "DELETE FROM {table} WHERE source_url=?".format(
                            table=self.table
                        ),
                        (url,),
                    )
            missing.append(url)

        # The loop's `accessed_at` updates (and any stale-row delete) are
        # persisted before the network phase: a fetch batch can take tens of
        # seconds and must not hold the database's write lock for all of it.
        conn.commit()

        if missing:
            # A source's host may want a Referer the browser cannot send;
            # the rules are read once, not per worker.
            headers = {url: headers_for(url) for url in missing}
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=WORKERS
            ) as pool:
                futures = {
                    url: pool.submit(fetch, url, headers[url])
                    for url in missing
                }
                for url in missing:
                    try:
                        data, content_type, ext = futures[url].result()
                    except Exception as exc:
                        message = str(exc)[:200] or "fetch failed"
                        self.record(conn, url, "", "", 0, "error", now)
                        conn.commit()
                        errors[url] = message
                        continue
                    name = hashlib.sha1(url.encode("utf-8")).hexdigest()
                    rel_path = rel_dir + name + "." + ext
                    target = asset_path(plugin_dir, rel_path)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    temp = target + ".tmp-" + str(os.getpid())
                    with open(temp, "wb") as handle:
                        handle.write(data)
                    os.replace(temp, target)
                    self.record(
                        conn, url, rel_path, content_type, len(data), "ok", now
                    )
                    # One commit per file: the next `.result()` may wait on a
                    # slow sibling, and the lock must not be held across it.
                    conn.commit()
                    files[url] = rel_path

        conn.commit()
        # The files answered for this batch are not the ones to evict: a
        # single file larger than the budget would otherwise be deleted and
        # its path returned anyway.
        evicted = self.trim(conn, plugin_dir, budget_bytes, keep=set(files))
        conn.commit()
        if files:
            live = self.present(conn, files.keys())
            files = {url: rel for url, rel in files.items() if url in live}
        return files, errors, evicted

    def trim(self, conn, plugin_dir, budget, keep=None):
        """Drop least-recently-used ok rows until the pool is under budget.

        Only `ok` rows are counted and deleted: a `downloading` row has no
        file yet and an `error` row carries the backoff, so neither belongs in
        the eviction order.

        `keep` is the set of source URLs the caller just wrote (or answered
        from). They are not evicted in this pass: deleting a file seconds
        after downloading it, and then answering with its path, is how a
        single file larger than the whole budget used to disappear. The
        budget is a soft cap — a pool holding only `keep` rows stays over it
        until the next write needs the room. Returns the number of rows
        removed.
        """
        protected = set(keep or ())
        total = conn.execute(
            "SELECT COALESCE(SUM(bytes), 0) FROM {table}"
            " WHERE status='ok'".format(table=self.table)
        ).fetchone()[0] or 0
        if total <= budget:
            return 0
        target = int(budget * 0.9)
        removed = 0
        for url, rel_path, size in conn.execute(
            "SELECT source_url, rel_path, bytes FROM {table}"
            " WHERE status='ok' ORDER BY accessed_at ASC".format(
                table=self.table
            )
        ).fetchall():
            if total <= target:
                break
            if url in protected:
                continue
            path = asset_path(plugin_dir, rel_path)
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            conn.execute(
                "DELETE FROM {table} WHERE source_url=?".format(
                    table=self.table
                ),
                (url,),
            )
            total -= size
            removed += 1
        return removed

    def present(self, conn, urls):
        """The subset of `urls` whose row is still `ok` after a trim."""
        wanted = [url for url in urls if url]
        if not wanted:
            return set()
        found = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for (url,) in conn.execute(
                "SELECT source_url FROM {table}"
                " WHERE status='ok' AND source_url IN ({marks})".format(
                    table=self.table, marks=marks
                ),
                chunk,
            ):
                found.add(url)
        return found

    def sweep(self, conn, plugin_dir, rel_dir):
        """Delete files in this pool's folder that no ledger row names.

        A restore replaces the ledger with an older one, so files written
        after that backup are named by nothing and would otherwise stay
        forever — `trim` and `clear` only walk the ledger. Directories and
        other non-files are left alone.
        """
        keep = {
            os.path.basename(str(rel_path))
            for (rel_path,) in conn.execute(
                "SELECT rel_path FROM {table} WHERE rel_path != ''".format(
                    table=self.table
                )
            )
        }
        directory = os.path.join(plugin_dir, "assets", rel_dir)
        removed = 0
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return 0
        for entry in entries:
            if entry.name in keep or not entry.is_file():
                continue
            try:
                os.remove(entry.path)
                removed += 1
            except OSError:
                continue
        return removed

    def stats(self, conn, budget_mb=None):
        """The pool as the settings page draws it."""
        try:
            mb = int(budget_mb)
        except (TypeError, ValueError):
            mb = self.default_mb
        budget = max(16, mb) * 1024 * 1024
        now = db.now_ms()
        since = now - DAY_MS
        files, used = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM {table}"
            " WHERE status='ok'".format(table=self.table)
        ).fetchone()
        failed = conn.execute(
            "SELECT COUNT(*) FROM {table}"
            " WHERE status='error'".format(table=self.table)
        ).fetchone()[0] or 0
        downloading = conn.execute(
            "SELECT COUNT(*) FROM {table}"
            " WHERE status='downloading'".format(table=self.table)
        ).fetchone()[0] or 0
        fetched, fetched_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM {table}"
            " WHERE fetched_at >= ?".format(table=self.table),
            (since,),
        ).fetchone()
        accessed = conn.execute(
            "SELECT COUNT(*) FROM {table}"
            " WHERE status='ok' AND accessed_at >= ?".format(
                table=self.table
            ),
            (since,),
        ).fetchone()[0] or 0
        oldest = conn.execute(
            "SELECT MIN(accessed_at) FROM {table}"
            " WHERE status='ok'".format(table=self.table)
        ).fetchone()[0]
        newest = conn.execute(
            "SELECT MAX(fetched_at) FROM {table}".format(table=self.table)
        ).fetchone()[0]
        files = int(files or 0)
        used = int(used or 0)
        return {
            "files": files,
            "bytes": used,
            "avg_bytes": int(used / files) if files else 0,
            "failed": int(failed),
            "downloading": int(downloading),
            "budget_bytes": budget,
            "fetched_day": int(fetched or 0),
            "fetched_bytes_day": int(fetched_bytes or 0),
            "accessed_day": int(accessed),
            "oldest_access": int(oldest) if oldest else None,
            "newest_fetch": int(newest) if newest else None,
        }

    def by_status(self, conn):
        """Per-status counts and bytes, busiest first (the image card)."""
        return [
            {
                "status": row[0],
                "files": int(row[1] or 0),
                "bytes": int(row[2] or 0),
            }
            for row in conn.execute(
                """
                SELECT status,
                       COUNT(*),
                       COALESCE(SUM(bytes), 0)
                FROM {table}
                GROUP BY status
                ORDER BY 2 DESC
                """.format(table=self.table)
            ).fetchall()
        ]

    def clear(self, conn, plugin_dir):
        """Deletes every file and ledger row; returns the row count."""
        rows = conn.execute(
            "SELECT rel_path FROM {table}".format(table=self.table)
        ).fetchall()
        for (rel_path,) in rows:
            path = asset_path(plugin_dir, rel_path) if plugin_dir else ""
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        conn.execute("DELETE FROM {table}".format(table=self.table))
        conn.commit()
        return len(rows)
