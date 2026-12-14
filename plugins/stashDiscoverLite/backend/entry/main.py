"""Mode dispatch and the only writer of the result line.

Stash reads the plugin's answer from one stdout line. Every path through this
module writes exactly one: a handler's return value becomes `{"output": ...}`,
a `PluginError` becomes `{"error": ...}`, and anything else is logged to stderr
with a traceback and reported as an error too.
"""

import importlib
import sys

from ..core import db_lock, log, protocol
from ..core.errors import PluginError

# Both modes reach the same op registry (see `_store`).
STORE_MODES = ("store", "image")


def _caller(ctx, mode):
    """The label the request log puts on this process's source calls."""
    if mode in STORE_MODES:
        return str(ctx.arg("op", "load") or "load")
    if mode == "task":
        return "task " + str(ctx.arg("task") or "").strip().lower()
    return mode


def _store(ctx):
    """Both `store` and `image` modes reach the same op registry."""
    from ..ops import store

    op = ctx.arg("op", "load") or "load"
    return store.run(op, ctx.raw_arg("payload", {}), ctx.plugin_dir, ctx.stash)




# Mode -> (module, attribute); `None` means "defined in this file". Every
# plugin call is a fresh process, so importing the handlers a call does not
# use is paid on every request: a `store` call must not drag in the downloader,
# the indexer and their HTTP stacks.
MODES = {
    "search": ("backend.ops.search", "run"),
    "push_download": ("backend.ops.push", "run"),
    "download_action": ("backend.ops.downloads_action", "run"),
    "path_probe": ("backend.ops.path_probe", "run"),
    "test_indexer": ("backend.ops.diagnostics", "indexer_check"),
    "test_downloader": ("backend.ops.diagnostics", "downloader_check"),
    "test_whisparr": ("backend.ops.whisparr", "test"),
    "push_whisparr": ("backend.ops.whisparr", "push"),
    "whisparr_action": ("backend.ops.whisparr", "action"),
    "indexers": ("backend.ops.jackett_ops", "indexers"),
    "caps": ("backend.ops.jackett_ops", "caps"),
    "store": (None, "_store"),
    "image": (None, "_store"),
    "task": ("backend.ops.tasks", "run"),
}


def handler_for(mode):
    """The handler for one mode, importing only what it needs."""
    spec = MODES.get(mode)
    if spec is None:
        return None
    module, attribute = spec
    if module is None:
        return globals().get(attribute)
    return getattr(importlib.import_module(module), attribute)


def main(plugin_dir, argv=None):
    try:
        from ..store import requests as request_log
        from .context import Ctx

        fragment = protocol.read_fragment(argv)
        ctx = Ctx(fragment, plugin_dir)
        mode = (ctx.mode or "").strip()
        # A database-wide operation refuses every call, its own included: a
        # second one that arrives now must not run beside the first.
        if db_lock.active(ctx.plugin_dir):
            raise PluginError("common.databaseBusy")
        from . import bounded

        if mode in STORE_MODES and not bounded.in_worker():
            from ..core import regex as regex_filter

            if regex_filter.wanted(ctx.raw_arg("payload")):
                protocol.emit_answer(bounded.run(fragment, plugin_dir))
                return
        from ..services.source import routing

        # A task already holds Stash's only job slot; everything else submits
        # a one-request task instead of talking to a source directly.
        routing.configure(
            ctx.stash, plugin_dir, in_task=(mode == "task")
        )
        handler = handler_for(mode)
        if handler is None:
            # Not fatal: Stash gets the error and the process still succeeds.
            raise PluginError("main.unknownMode", mode=mode or "(empty)")
        # Every source call this process makes is logged under the operation
        # that asked for it (stats.box reads it back).
        request_log.configure(plugin_dir, _caller(ctx, mode))
        protocol.emit_result(handler(ctx))
    except PluginError as exc:
        protocol.emit_error(exc.wire())
    except Exception as exc:
        # Imported here: the traceback module costs about a fifth of a cold
        # start and is only ever needed on this path.
        import traceback

        log.error("FATAL: {!r}".format(exc))
        traceback.print_exc(file=sys.stderr)
        # stdout is the only result channel; an exception has to come back
        # through it too or the frontend just waits for a timeout.
        protocol.emit_error("{}: {}".format(type(exc).__name__, exc))
        sys.exit(1)
