"""Values the catalog package's modules share."""

from .. import fields

# One IN list per query; keeps below SQLite's bound-parameter limit on old
# builds (999 by default before 3.32).
BATCH = 400
MAX_URLS = fields.MAX_URLS
# The card/detail display cap; tags_json stores every tag for the picker and
# filters.
MAX_TAGS = 40

