"""Report the Python interpreter version used by the plugin.

The frontend calls this once at startup to decide whether the backend can run.
The answer is deliberately a normal output rather than an error: a version below
the minimum is a state the settings page explains, not a failed operation.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..entry.context import Ctx

MINIMUM = (3, 10)


def run(_ctx: Ctx) -> dict[str, Any]:
    """Return the Python version and whether it meets the minimum.

    Args:
        _ctx: Plugin invocation context; the probe needs no arguments.

    Returns:
        A dictionary with the detected version, minimum version, and support flag.
    """
    version = ".".join(str(part) for part in sys.version_info[:3])
    return {
        "python": version,
        "minimum": "{}.{}".format(*MINIMUM),
        "supported": sys.version_info[:2] >= MINIMUM,
    }
