"""Stash jobs that write this database, for the operations that need it idle."""

from ..core.errors import PluginError
from ..core.jobs import job_label

# Jobs that write this database. `Request` tasks write their answer row too,
# but each is one short turn; blocking on them would make a search and an
# import mutually exclusive.
BLOCKING_TASKS = ("Sync", "Scan", "Trailer")


def _blocking_task(stash):
    """The running plugin task that writes the database, or ""."""
    if stash is None:
        return ""
    try:
        jobs = stash.job_queue()
    except Exception as error:  # noqa: BLE001 - the queue is the guard
        raise PluginError("common.queueUnreadable") from error
    for job in jobs or []:
        # Only a running job is writing now; a queued one is refused at the
        # entry gate while the database marker is held.
        if str(job.get("status") or "").upper() != "RUNNING":
            continue
        task = job_label(job)
        if task in BLOCKING_TASKS:
            return task
    return ""


def require_idle(stash):
    """Refuse when a job that writes the database is running."""
    task = _blocking_task(stash)
    if task:
        raise PluginError("common.taskRunning", task=task)
