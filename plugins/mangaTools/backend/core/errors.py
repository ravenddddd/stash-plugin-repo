"""A failure the page can translate.

The backend holds no sentences: it answers with a code and parameters, and the
UI's catalogs own the wording (the same rule the rest of the plugin follows).
"""

from __future__ import annotations

import json
from typing import Any


class PluginError(Exception):
    """A failure the page can translate."""

    def __init__(self, code: str, **params: Any) -> None:
        """Store the message code and its interpolation parameters."""
        super().__init__(code)
        self.code = code
        self.params = params

    def wire(self) -> str:
        """Serialize the error for the plugin output line."""
        return json.dumps(
            {"code": self.code, "params": self.params}, ensure_ascii=False
        )
