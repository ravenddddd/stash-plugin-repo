"""The settings registry, shared with the front end.

`src/config/settings.json` is the one place a plugin setting's type and default
are written down; the bundle imports it, the build copies it beside `backend/`,
and this module reads the same copy. A key that is not there is a typo, and a
default cannot be true on one side and false on the other.
"""

import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))

# In the repository the JSON sits under src/config (next to the TS import); in
# an installed plugin the build puts it at the plugin root, beside backend/.
_CANDIDATES = (
    os.path.join(_ROOT, "settings.json"),
    os.path.join(_ROOT, "src", "config", "settings.json"),
)

_registry = None


def registry():
    global _registry
    if _registry is None:
        for path in _CANDIDATES:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    _registry = json.load(handle)
                break
            except OSError:
                continue
    if _registry is None:
        raise RuntimeError("the settings registry cannot be read")
    return _registry


def keys():
    return registry().get("keys") or {}


def spec(key):
    found = keys().get(key)
    if found is None:
        raise KeyError("unknown setting: {}".format(key))
    return found


def default(key):
    found = spec(key).get("default")
    return found
