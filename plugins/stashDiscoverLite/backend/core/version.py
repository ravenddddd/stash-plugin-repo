"""The installed plugin version, read from the manifest beside the backend.

Stash copies the assembled package into its plugin directory and the Python
backend runs from there unchanged, so the manifest next to `backend/` is the
built package's source of truth. A dev install rewrites the version inside the
packaged manifest, which is why callers read it at runtime instead of baking a
constant into the code.
"""

import os

from .. import MANIFEST, PLUGIN_ID

# This file lives at <package>/backend/core/version.py.
_PACKAGE_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

_default_user_agent = None


def read_version(plugin_dir):
    """The manifest's top-level version line, or "" when it cannot be read.

    Args:
        plugin_dir: Package directory holding the manifest.
    """
    try:
        with open(
            os.path.join(str(plugin_dir), MANIFEST), "r", encoding="utf-8"
        ) as handle:
            for line in handle:
                if line.startswith("version:"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        return ""
    return ""


def _agent_for(plugin_dir):
    installed = read_version(plugin_dir)
    return "{}/{}".format(PLUGIN_ID, installed) if installed else PLUGIN_ID


def user_agent(plugin_dir=None):
    """The User-Agent that identifies this plugin and build to HTTP servers.

    The plugin id is the product token, with the manifest version appended when
    one is available (`stashDiscoverLite/1.0.1`). The installed package's answer
    is cached: a process reads its own manifest once.

    Args:
        plugin_dir: Package directory holding the manifest. Defaults to this
            installed package's root.
    """
    global _default_user_agent
    if plugin_dir is not None:
        return _agent_for(str(plugin_dir))
    if _default_user_agent is None:
        _default_user_agent = _agent_for(_PACKAGE_ROOT)
    return _default_user_agent
