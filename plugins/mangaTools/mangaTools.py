"""The plugin entry point Stash runs (see `exec:` in the manifest).

Three jobs, all before `backend` is imported: decode stdin/stdout as UTF-8
regardless of the host's code page, put the plugin directory on `sys.path`, and
hand over to `backend.entry.main`.
"""

import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from backend.entry.main import main  # noqa: E402  (needs the path above)

if __name__ == "__main__":
    main()
