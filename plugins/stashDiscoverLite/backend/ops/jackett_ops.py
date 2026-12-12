"""The advanced panel's two pre-search lookups: configured sites and caps."""

from ..services import indexer


def indexers(ctx):
    """`t=indexers` — the sites the panel can offer before a first search."""
    return {"mode": "indexers", "indexers": indexer.fetch_indexers(
        indexer.with_provider(ctx.config, ctx.arg("provider", ""))
    )}


def caps(ctx):
    """`t=caps` per selected site — the category union the picker shows."""
    return {
        "mode": "caps",
        "caps": indexer.fetch_caps(
            indexer.with_provider(ctx.config, ctx.arg("provider", "")),
            ctx.raw_arg("indexers", []),
        ),
    }
