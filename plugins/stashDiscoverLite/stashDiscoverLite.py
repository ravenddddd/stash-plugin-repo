"""The plugin entry point Stash runs (see `exec:` in the manifest).

It has three jobs, all of which must happen before `backend` is imported:
decode stdin/stdout as UTF-8 regardless of the host's code page, put the
plugin directory on `sys.path`, and hand over to `backend.entry.main`.
"""

import os
import sys

# Windows decodes stdin with the local code page (cp936 on a Chinese system),
# but Stash writes UTF-8. A Japanese or Chinese search term then either raises
# UnicodeDecodeError or arrives as lone surrogates (U+DC80..DCFF), which only
# blow up later inside urllib's quote(). Decode it as UTF-8 explicitly.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from backend.entry.main import main  # noqa: E402  (needs the path above)

if __name__ == "__main__":
    # The bounded worker (backend/entry/bounded.py) names the caller's plugin
    # directory here, which is not the script's own in tests.
    main(os.environ.get("SDL_BOUNDED_PLUGIN_DIR") or _HERE)
