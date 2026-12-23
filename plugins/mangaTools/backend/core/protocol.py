"""The process boundary: one JSON fragment in, one JSON line out.

Stash writes the plugin input to stdin as JSON and reads the answer from a single
stdout line shaped `{"output": ...}` or `{"error": ...}`. Arguments arrive as
plain values in the `args` map.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Optional, Sequence


class PluginInput:
    """The JSON input Stash passed to this plugin process."""

    def __init__(self, fragment: Any) -> None:
        """Keep the input fragment and its args map."""
        self._fragment: dict[str, Any] = fragment if isinstance(fragment, dict) else {}
        args = self._fragment.get("args", {}) or {}
        self._args: dict[str, Any] = args if isinstance(args, dict) else {}

    @property
    def mode(self) -> str:
        """Return the operation mode from the args map."""
        return str(self._args.get("mode", "") or "")

    def arg(self, key: str, default: Any = "") -> Any:
        """Read one argument from the args map.

        Args:
            key: Argument name.
            default: Value returned when the argument is absent.

        Returns:
            The argument value or the default.
        """
        return self._args.get(key, default)


def read_fragment(argv: Optional[Sequence[str]] = None) -> dict[str, Any]:
    """Read the plugin input JSON from argv or stdin.

    Args:
        argv: Optional argument list instead of `sys.argv`.

    Returns:
        The decoded input fragment, or an empty dict when it is not an object.
    """
    arguments = list(sys.argv if argv is None else argv)
    if len(arguments) > 1:
        fragment = json.loads(arguments[1])
    else:
        fragment = json.loads(sys.stdin.read())
    return fragment if isinstance(fragment, dict) else {}


def emit(payload: dict[str, Any]) -> None:
    """Write the one line Stash reads. ASCII off: titles are Japanese."""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_result(value: Any) -> None:
    """Write a successful output line."""
    emit({"output": value})


def emit_error(message: str) -> None:
    """Write an error output line."""
    emit({"error": message})
