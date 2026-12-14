"""The catalog: one row per (source, box scene). A row is a card.

There is no URL identity and no cross-source merge: the same release on
two sources is two rows, and a decision made on one does not answer for the
other. `stash_key` is the ownership key, computed at write time so
"missing only" is an index lookup.

The package splits by what a caller does with it: `write` (upserts and link
pruning), `projection` (the row shape both reads share), `filters` (the
WHERE), `read` (the views), `remove`, and the filter dialog's `picker`.
The ownership mirror lives in `store.mirrors`.
"""

from . import write as write
from .filters import scene_filter
from .picker import entities
from .projection import verify_performer_images
from .read import (
    cached_performers,
    card,
    cards_for,
    count_entity,
    count_existing,
    performer,
    scene,
    scenes,
    states,
)
from .write import linked_scene_ids, prune_links, upsert, upsert_page

__all__ = [
    "cached_performers",
    "card",
    "cards_for",
    "count_entity",
    "count_existing",
    "entities",
    "linked_scene_ids",
    "performer",
    "prune_links",
    "scene",
    "scene_filter",
    "scenes",
    "states",
    "upsert",
    "upsert_page",
    "verify_performer_images",
]
