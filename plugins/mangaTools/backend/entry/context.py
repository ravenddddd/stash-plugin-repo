"""What one plugin invocation has: the input and the Stash connection."""

from __future__ import annotations

from typing import Any

from ..adapters.stash import StashApi
from ..core.protocol import PluginInput


class Ctx:
    """State for one plugin invocation."""

    def __init__(self, fragment: Any) -> None:
        """Parse the input fragment into input and Stash access."""
        self.input = PluginInput(fragment)
        self.stash = StashApi(fragment)

    @property
    def mode(self) -> str:
        """Return the operation mode."""
        return self.input.mode

    def arg(self, key: str, default: Any = "") -> Any:
        """Read one operation argument.

        Args:
            key: Argument name.
            default: Value returned when the argument is absent.

        Returns:
            The argument value or the default.
        """
        return self.input.arg(key, default)
