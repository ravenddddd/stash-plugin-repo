"""The database-wide operation marker, read by every plugin call.

A restore, VACUUM or a destructive clear is running while the marker is
held, so a call that starts now must not write beside it (and, because the
gate is coarse, reads are refused too). The marker is a file rather than a
row: the database is the thing being operated on. `lockfile` owns the
exclusive-file primitive.
"""

import os
from contextlib import contextmanager

from . import lockfile
from .errors import PluginError

NAME = "db.lock"


def _path(plugin_dir):
    return os.path.join(plugin_dir, "data", NAME)


def active(plugin_dir):
    """Whether a live database-wide operation holds the marker."""
    return bool(plugin_dir) and lockfile.held(_path(plugin_dir))


def acquire(plugin_dir):
    if not plugin_dir:
        return True
    os.makedirs(os.path.dirname(_path(plugin_dir)), exist_ok=True)
    return lockfile.claim(_path(plugin_dir))


def release(plugin_dir):
    if plugin_dir:
        lockfile.drop(_path(plugin_dir))


@contextmanager
def held(plugin_dir):
    """Hold the marker for the block; refuse if another operation owns it."""
    if not acquire(plugin_dir):
        raise PluginError("common.databaseBusy")
    try:
        yield
    finally:
        release(plugin_dir)
