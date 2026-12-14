"""The process boundary: one JSON fragment in, one JSON line out.

Stash hands the plugin a fragment whose `args` values are either plain values
or typed envelopes (`str`, `i`, `b`, `f`, `o`, `a`); and it reads the plugin's
result from a single stdout line shaped `{"output": ...}` or
`{"error": ...}`. Both conventions live here so no other module has to know
them.
"""

import json
import os
import sys

from . import log


def _unwrap(value):
    """One argument value, out of Stash's typed envelope when it is one.

    Stash's input model wraps each value as `{"str": ...}` / `{"i": ...}` /
    `{"b": ...}` / `{"f": ...}` / `{"o": [{key, value}, ...]}` / `{"a": [...]}`
    (see `pkg/plugin/args.go`). The current server flattens most of them
    before this process starts, so this is the path for a host that does not;
    covering all six keeps a wrapped `force` boolean from reading as the
    default.
    """
    if not isinstance(value, dict) or len(value) != 1:
        return value
    key, inner = next(iter(value.items()))
    if key == "str" and isinstance(inner, str):
        return inner
    if key == "i" and isinstance(inner, int) and not isinstance(inner, bool):
        return inner
    if key == "b" and isinstance(inner, bool):
        return inner
    if key == "f" and isinstance(inner, (int, float)):
        return float(inner)
    if key == "o" and isinstance(inner, list):
        out = {}
        for pair in inner:
            if not isinstance(pair, dict):
                continue
            item_key = pair.get("key")
            if item_key is None:
                continue
            out[str(item_key)] = _unwrap(pair.get("value"))
        return out
    if key == "a" and isinstance(inner, list):
        return [_unwrap(item) for item in inner]
    return value


def _clean(value):
    """`value` with `safe_text` applied to every string it holds."""
    if isinstance(value, str):
        return safe_text(value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(key): _clean(item) for key, item in value.items()}
    return value


class PluginInput:
    def __init__(self, fragment):
        self._fragment = fragment if isinstance(fragment, dict) else {}
        self._args = self._fragment.get("args", {}) or {}

    @property
    def mode(self):
        # The same reader as every other argument: a wrapped `mode` must not
        # reach the dispatcher as a dict, and a null one is "empty".
        return self.arg("mode")

    def arg(self, key, default=""):
        return self.raw_arg(key, default)

    def raw_arg(self, key, default=None):
        # Objects and lists arrive with their envelopes unwrapped and their
        # strings repaired; a caller that wants the whole payload gets the
        # plain mapping. A null argument counts as absent.
        value = _clean(_unwrap(self._args.get(key)))
        return default if value is None else value


def read_fragment(argv=None):
    """The fragment from argv[1] (a path or inline JSON) or from stdin.

    Any argument that names an existing file is read from it — the suffix
    does not matter — and the file is then deleted: Stash hands over a
    temporary one. A manual run with a file to keep should pass the JSON
    inline instead.
    """
    argv = sys.argv if argv is None else argv
    if len(argv) > 1:
        arg = argv[1]
        if os.path.isfile(arg):
            with open(arg, "r", encoding="utf-8") as handle:
                fragment = json.load(handle)
            try:
                os.unlink(arg)
            except OSError:
                pass
            return fragment
        return json.loads(arg)
    return json.loads(sys.stdin.read())


def safe_text(value):
    """Replace lone surrogates a code-page decode left in the string.

    A Windows process whose stdin was decoded with the local code page can
    carry U+DC80..DCFF; such a character cannot be encoded as UTF-8, so it
    breaks `urllib.parse.quote` and `json.dumps` much later. Replacing it here
    costs one failed search instead of the whole call.
    """
    if not isinstance(value, str):
        return value
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "replace").decode("utf-8")


def emit_answer(answer):
    """Write one already-shaped `{"output"}` or `{"error"}` line unchanged."""
    print(json.dumps(answer, ensure_ascii=False), flush=True)


def emit_result(obj):
    """The one line stdout carries. Nothing is logged for it: an operation that
    succeeds is the normal case, and a page makes several of them per visit —
    the log is for the ones that did not."""
    emit_answer({"output": obj})


def emit_error(msg):
    log.warn("error → {}".format(msg[:200]))
    emit_answer({"error": msg})
