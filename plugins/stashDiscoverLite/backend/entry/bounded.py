"""Run a regex-carrying request in a child process under a deadline.

The filter dialog's regex modifiers reach Python's `re`, whose matching is a
C loop that a signal or a thread cannot interrupt (and Windows has no
`SIGALRM`). A pattern with catastrophic backtracking would pin the plugin
process for as long as the reader asked. The request is instead run in a
child process: the parent holds the deadline, kills the child on expiry and
answers `common.timedOut`. The child is the plugin entry script (`stashDiscoverLite.py`)
over the same fragment, printing its one result line; the parent parses and
re-emits that line, so the backend needs no second entry path.

Only a payload whose criteria carry a regex modifier pays for the child;
every other request stays in-process.
"""

import json
import os
import sys

from ..core.errors import PluginError

TIMEOUT_SECONDS = 10
_WORKER_ENV = "SDL_BOUNDED_WORKER"
_PLUGIN_ENV = "SDL_BOUNDED_PLUGIN_DIR"


def in_worker():
    """Whether this process is already the bounded child."""
    return os.environ.get(_WORKER_ENV) == "1"


def run(fragment, plugin_dir):
    """Run `fragment` in a child process and return its parsed answer line.

    The child is the normal entry path with a deadline around it. A timeout
    kills it and raises `common.timedOut`; a child that printed no line is a
    plain runtime error.
    """
    # Imported here: main imports this module on every entry to ask
    # `in_worker`, and most requests never spawn a child.
    import subprocess

    root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    env = dict(os.environ)
    env[_WORKER_ENV] = "1"
    env[_PLUGIN_ENV] = plugin_dir
    try:
        done = subprocess.run(
            [sys.executable, os.path.join(root, "stashDiscoverLite.py")],
            input=json.dumps(fragment),
            encoding="utf-8",
            stdout=subprocess.PIPE,
            timeout=TIMEOUT_SECONDS,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise PluginError("common.timedOut") from error
    line = (done.stdout or "").strip()
    if not line:
        raise RuntimeError("the bounded worker answered nothing")
    try:
        return json.loads(line)
    except ValueError as error:
        raise RuntimeError("the bounded worker answered non-JSON") from error
