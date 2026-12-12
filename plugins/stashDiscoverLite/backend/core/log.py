"""The plugin's own log lines.

Stash shows stderr in its log view; the \x01i\x02 / \x01w\x02 / \x01e\x02
prefixes are Stash's severity markers. stdout is reserved for the single
result line, so nothing here may write to it.
"""

import sys

from .. import PLUGIN_ID

_PREFIX = "[{}]".format(PLUGIN_ID)


def info(msg):
    print("\x01i\x02{} {}".format(_PREFIX, msg), file=sys.stderr, flush=True)


def warn(msg):
    print("\x01w\x02{} {}".format(_PREFIX, msg), file=sys.stderr, flush=True)


def error(msg):
    print("\x01e\x02{} {}".format(_PREFIX, msg), file=sys.stderr, flush=True)
