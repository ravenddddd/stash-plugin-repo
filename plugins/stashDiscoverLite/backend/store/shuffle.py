"""A seeded deterministic shuffle for the `random` sort.

SQLite's `RANDOM()` cannot be seeded, and a fresh order on every page turn
would make the pager lie: page 2 would repeat rows page 1 already showed. So
the order is a CRC32 of the row's key and a seed carried in the address. The
same seed keeps the shuffle across page turns; picking `random` again draws a
new one.

The rank is computed here rather than in SQL: SQLite has no seedable hash, and
expressions built from the key's first characters keep the key's order for
almost every seed.
"""

import zlib


def rank(endpoint, scene_id, seed):
    """The row's place in this shuffle: stable, well mixed, seed-dependent."""
    try:
        value = int(seed or 0)
    except (TypeError, ValueError):
        value = 0
    key = "{0}:{1}:{2}".format(value, endpoint or "", scene_id or "")
    return zlib.crc32(key.encode("utf-8"))


def order_keys(keys, seed, descending):
    """`(endpoint, scene_id)` keys in the shuffled order."""
    return sorted(
        keys,
        key=lambda pair: rank(pair[0], pair[1], seed),
        reverse=bool(descending),
    )
