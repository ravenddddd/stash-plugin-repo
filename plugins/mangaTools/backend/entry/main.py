"""Mode dispatch and the only writer of the result line.

Stash reads the answer from one stdout line: a handler's return becomes
`{"output": ...}`, a `PluginError` becomes `{"error": ...}`, and anything else
logs a traceback to stderr and answers `{"error": ...}`. Each handler module is
imported only when its mode runs.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any, Callable, Optional, Sequence, cast

from ..core import protocol
from ..core.errors import PluginError

Handler = Callable[[Any], Any]

MODES: dict[str, tuple[str, str]] = {
    "task": ("backend.ops.tasks", "run"),
    "asset.upload": ("backend.ops.assets", "upload"),
    "asset.prune": ("backend.ops.assets", "prune"),
    "icon.fetch": ("backend.ops.site_icon", "fetch"),
    "probe": ("backend.ops.probe", "run"),
}


def handler_for(mode: str) -> Optional[Handler]:
    """Resolve the handler registered for one mode.

    Args:
        mode: Mode name from the plugin input.

    Returns:
        The handler callable, or None when the mode is unknown.
    """
    spec = MODES.get(mode)
    if spec is None:
        return None
    module, attribute = spec
    return cast(Handler, getattr(importlib.import_module(module), attribute))


def main(argv: Optional[Sequence[str]] = None) -> None:
    """Dispatch one plugin invocation and emit its result line.

    Args:
        argv: Optional argument list instead of `sys.argv`.
    """
    try:
        from .context import Ctx

        fragment = protocol.read_fragment(argv)
        ctx = Ctx(fragment)
        mode = (ctx.mode or "").strip()
        handler = handler_for(mode)
        if handler is None:
            raise PluginError("main.unknownMode", mode=mode or "(empty)")
        protocol.emit_result(handler(ctx))
    except PluginError as error:
        protocol.emit_error(error.wire())
    except Exception as error:  # noqa: BLE001 - the one line back is the channel
        import traceback

        print("FATAL: {!r}".format(error), file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        protocol.emit_error("{}: {}".format(type(error).__name__, error))
        sys.exit(1)
