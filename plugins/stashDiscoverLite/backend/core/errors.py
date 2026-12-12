"""An error the frontend turns into a sentence.

The backend never writes the sentence itself: it raises a code and parameters,
and `backend.entry.main` prints one JSON object in the error channel. Stash surfaces
that object verbatim as a GraphQL error message, so the frontend parses it and
looks the code up in its catalogs; anything else (an unexpected exception) is
shown as the raw `Type: message` text it always was.
"""

import json

from .messages import build


class PluginError(Exception):
    def __init__(self, code, **params):
        self.code = code
        self.params = params
        super().__init__(self.wire())

    def wire(self):
        return json.dumps(
            build(self.code, self.params), ensure_ascii=False, sort_keys=True
        )
