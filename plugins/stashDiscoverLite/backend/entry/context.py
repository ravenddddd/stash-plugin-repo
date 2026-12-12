"""What one plugin invocation has: the input, the instance and its directory.

Handlers take a `Ctx` instead of separate `stash`/`plugin_dir` arguments, and
the plugin configuration is read at most once per process (it costs a GraphQL
round-trip). There is no language here: the backend answers with message codes
and the frontend owns every human sentence.
"""

from ..adapters.stash import StashApi
from ..core.protocol import PluginInput


class Ctx:
    def __init__(self, fragment, plugin_dir):
        self.input = PluginInput(fragment)
        self.stash = StashApi(fragment)
        self.plugin_dir = plugin_dir

    @property
    def mode(self):
        return self.input.mode

    def arg(self, key, default=""):
        return self.input.arg(key, default)

    def raw_arg(self, key, default=None):
        return self.input.raw_arg(key, default)

    @property
    def config(self):
        # The adapter caches the map per process; this is the handler-facing
        # name for it.
        return self.stash.config()
