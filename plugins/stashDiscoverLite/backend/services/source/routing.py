"""Route a stash-box request through Stash's job queue.

A plugin operation and the media daemon are not Stash jobs: they can run while
a `Sync` or `Scan` job holds the queue. To keep one stash-box request in flight
at a time, they submit a one-request `Request` task and wait for its answer.

A process that is already running as a task (Sync, Scan, Trailer, Request)
makes its source requests directly: Stash executes one job at a time, so it
already has the only slot, and a task that submitted and waited for another
job would deadlock — the nested job can never start.
"""

import json
import sqlite3
import time
import uuid

from ...store import db, pacer, task_results
from ...store import requests as request_log

TASK_NAME = "Request"
POLL_SECONDS = 1.0
# A task whose job is FINISHED but whose row is not visible yet gets a few
# short re-reads; the row is committed before the process exits, but another
# connection may see the commit a moment later.
FINISHED_GRACE_READS = 3

_router = None


def _is_busy(error):
    """Whether a SQLite failure is lock contention, not a broken store.

    The extended error name is exposed by the interpreter; a hand-built error
    (as in tests) has none, so its message is the fallback.
    """
    name = str(getattr(error, "sqlite_errorname", "") or "")
    if name:
        return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
    text = str(error).lower()
    return "locked" in text or "busy" in text


def configure(stash, plugin_dir, in_task):
    """Tell this process where to submit tasks and whether it is one.

    No Stash client means no queue to submit to: a test that calls the box
    service directly keeps its old, direct behaviour.
    """
    global _router
    if stash is None:
        _router = None
        return
    _router = {
        "stash": stash,
        "plugin_dir": str(plugin_dir or ""),
        "in_task": bool(in_task),
    }


def should_route():
    """True for a caller outside a Stash job, once the entry configured it.

    The client must have the task methods; a test's minimal Stash stub does
    not, and it keeps talking to its own fake source directly.
    """
    if _router is None or _router["in_task"]:
        return False
    stash = _router["stash"]
    return hasattr(stash, "run_plugin_task") and hasattr(stash, "find_job")


def _pace(box, conn, box_service):
    """Reserve this request's slot in the store and wait for it.

    The Request task that performs the call is a fresh process, so its own
    in-process clock starts empty; the reservation is what keeps a page read
    and an import thread at the source's cap together.
    """
    wait_ms = pacer.reserve(
        conn,
        box_service.source_key(box.get("endpoint")),
        box_service.requests_per_minute(box),
    )
    if wait_ms > 0:
        time.sleep(wait_ms / 1000.0)


def fetch(box, query_text, variables=None, timeout=None, op="graphql",
          page=None, per_page=None):
    """Ask a Request task for one response and wait for it.

    The caller blocks until the task answers, is canceled, or finishes without
    a result. Waiting behind a long `Sync` is intended: that is what keeps the
    source under one connection.
    """
    # Imported here, not at module load: `main` imports this module for every
    # op, and the client drags in urllib.request — a cost a local-only read
    # should not pay on every cold start.
    from . import client as box_service

    router = _router
    conn = None
    try:
        conn = db.connect(
            db.db_path(str(router["plugin_dir"])),
            page_cache_mb=db.SMALL_CACHE_MB,
        )
        # The pacer row is not user data: losing a reservation to a power cut
        # only means one request fires early (the connection already runs
        # NORMAL, set by db.connect). Its normal busy timeout lets a read
        # wait out a long writer instead of failing after two seconds.
        _pace(box, conn, box_service)
        endpoint = str(box.get("endpoint") or "").strip()
        request_id = uuid.uuid4().hex
        args = {
            "mode": "task",
            "task": TASK_NAME,
            "request_id": request_id,
            "endpoint": endpoint,
            "query": query_text,
            "variables": json.dumps(variables or {}, ensure_ascii=False),
            "timeout": int(timeout or box_service.DEFAULT_TIMEOUT),
            "op": str(op or "graphql"),
            "caller": request_log.caller(),
        }
        if isinstance(page, int):
            args["page"] = page
        if isinstance(per_page, int):
            args["per_page"] = per_page

        job_id = router["stash"].run_plugin_task(
            TASK_NAME,
            args,
            description="stash-box request: {} {}".format(
                str(op or "graphql"),
                box_service.host_of(endpoint) or endpoint,
            ),
        )
        missed = 0
        while True:
            answer = task_results.get(conn, request_id)
            if answer is not None:
                try:
                    task_results.delete(conn, request_id)
                except sqlite3.OperationalError as error:
                    if not _is_busy(error):
                        raise
                    # The answer is in hand; an undeleted row is pruned later.
                error = answer.get("error")
                if error:
                    raise box_service.BoxError(
                        str(error.get("kind") or "request"),
                        str(error.get("message") or "request failed"),
                    )
                return answer.get("data")

            job = router["stash"].find_job(job_id)
            status = str((job or {}).get("status") or "").upper()
            if status in ("FAILED", "CANCELLED"):
                message = str((job or {}).get("error") or "").strip()
                raise box_service.BoxError(
                    "job",
                    message or "request task " + status.lower(),
                )
            if status == "FINISHED":
                # A row is written before the task exits; allow the reader's
                # connection one or two more looks before calling it missing.
                missed += 1
                if missed >= FINISHED_GRACE_READS:
                    raise box_service.BoxError(
                        "job", "request task returned no result"
                    )
                time.sleep(POLL_SECONDS / 4)
                continue
            if job is None:
                raise box_service.BoxError(
                    "job", "request task disappeared"
                )
            time.sleep(POLL_SECONDS)
    except sqlite3.OperationalError as error:
        if not _is_busy(error):
            raise
        raise box_service.BoxError(
            "busy", "the plugin database is busy: {}".format(error)
        ) from error
    finally:
        if conn is not None:
            conn.close()
