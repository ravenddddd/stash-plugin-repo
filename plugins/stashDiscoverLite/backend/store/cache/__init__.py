"""The media caches: covers and entity images, scene stills, previews.

Every pool has one ledger table and one folder under `assets/`; `pool`
holds the budget, the trim and the fetch batch they share. `store.shots`
(outside this package) is the scene row's own record of which stills and
trailer URL it has, and calls `shot_cache` to localize them.
"""
