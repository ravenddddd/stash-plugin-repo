"""The label a Stash job carries, and whether such a job is queued.

Stash exposes only `id`, `status` and `description` for a job, so the
description is the one identifier available. Every plugin job is labelled
`Running plugin task: <label>`, where the label is the task name unless the
plugin passed an explicit description (`RunPluginTask` keeps the prefix and
appends the description). The job manager runs one ready job at a time, so a
queued job counts as active for the callers that ask.
"""

_PREFIX = "Running plugin task: "


def job_label(job):
    """The label Stash appended after its prefix, or "" for a native job.

    For the plugin's own tasks this is the task name ("Sync", "Scan"); a job
    queued with an explicit description carries that description instead, so
    a caller must not match it by task name.
    """
    description = str(job.get("description") or "")
    if not description.startswith(_PREFIX):
        return ""
    return description[len(_PREFIX) :].strip()


def has_job(stash, label):
    """True/False whether such a job is queued or running; None if unknown."""
    try:
        for job in stash.job_queue() or []:
            if job_label(job) == label:
                return True
    except Exception:  # noqa: BLE001 - an unreadable queue is not a no
        return None
    return False
