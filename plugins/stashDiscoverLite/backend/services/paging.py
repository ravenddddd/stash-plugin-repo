"""The pager's window: what one list read can answer, and how far it reaches.

A read used to answer a handful of overlapping numbers — the source's count,
the stored pages, the rows held, the walk's budget — and every surface
combined them with its own formula. This module is the one formula: it takes
the same inputs and answers the two numbers a pager needs, the rows the
filters leave now (`matched`) and the furthest row the list can serve
(`reach`), plus whether that reach is the true end (`whole`).

`reach` is the number the old `missingTotal` (the tab) and `streamExtent`
(the feed) each derived. Keeping both meanings here is deliberate: the two
lists differ in what they can store, not in how a pager reads them.
"""


def _int(value):
    return max(0, int(value or 0))


def _entity_reach(
    matched,
    total,
    stored,
    budget,
    owned_ok,
    owned_count,
    include_owned,
    store_only,
    decision_view,
):
    """How far an entity's filmography can be paged, in rows.

    Mirrors the tab's rule, branch for branch: a store-only or decision view
    answers what the filters leave; including the library's half takes the
    source's count; a missing view subtracts what the library owns but never
    promises rows the source pages have not stored; and the walk's budget caps
    all of it.
    """
    if store_only or decision_view:
        return matched
    if include_owned:
        # The source's total counts rows this list's local filters may hide
        # (an ignored entity), so it is an upper bound, not this view's row
        # count: promising it showed "1-40 of ~1,758" over 865 visible rows.
        # What the walk can still add is the only honest reach.
        reach = max(matched, min(total, matched + max(0, total - stored)))
        if budget > 0:
            reach = min(reach, max(budget, matched))
        return reach
    if not owned_ok:
        # Without an owned count the source's total says nothing about this
        # list: `total - 0` would turn a one-row list into "1 of 800".
        return matched
    reach = max(0, total - owned_count, matched)
    reach = min(reach, matched + max(0, total - stored))
    if budget > 0:
        reach = min(reach, max(budget, matched))
    return reach


def _view_reach(servable, whole, cap, matched):
    """How far the newest or trending list can be paged, in rows."""
    if whole:
        return servable
    return max(cap, matched)


def entity_allowance(held, pages, total, max_pages, page_size):
    """Rows an on-demand entity walk can still serve.

    The walk adds source pages, so its budget is the rows held plus the pages
    the source still has — not the stream's storage ceiling. Once the stored
    pages cover the source's total, nothing is left to add even when that
    total is larger than the rows stored (duplicate or overlapping ids make
    it so); promising the storage ceiling there sent the pager to pages the
    walk answered empty, and the read's `ended` then collapsed the whole
    list's reach to the rows on hand.
    """
    page_size = max(1, int(page_size or 1))
    held = _int(held)
    pages = _int(pages)
    total = _int(total)
    if total > 0:
        source_pages = (total + page_size - 1) // page_size
        remaining = max(0, min(int(max_pages), source_pages) - pages)
        return min(total, held + remaining * page_size)
    remaining = max(0, int(max_pages) - pages)
    return held + remaining * page_size


def window(
    *,
    kind,
    quick,
    cached_only,
    decision_view,
    include_owned,
    matched,
    total,
    stored,
    rows,
    budget,
    owned_ok,
    owned_count,
    ended,
    complete,
    cap,
    count,
):
    """One read's pager window.

    `kind` is one of `entity`, `latest` or `trend`. `matched` is the ranking's
    filtered row count (trend only); `count` is the catalog read's filtered
    count; `rows` is the entity's unfiltered stored rows; `budget` is the
    existing "how far the on-demand walk can still reach" number.
    """
    entity = kind == "entity"
    trend = kind == "trend"
    store_only = bool(cached_only)
    if entity:
        served = _int(count)
        reach = _entity_reach(
            served,
            _int(total),
            _int(rows if rows is not None else stored),
            _int(budget),
            owned_ok,
            _int(owned_count),
            include_owned,
            store_only,
            decision_view,
        )
        whole = (not quick) and (complete or ended)
    else:
        if trend:
            if matched is not None:
                served = _int(matched)
            else:
                held = _int(stored)
                source = _int(total)
                served = (
                    min(held, source) if held > 0 and source > 0 else held
                ) or _int(count)
            settled = matched is not None and _int(stored) >= _int(cap)
            whole = (not quick) and (
                complete or decision_view or store_only or settled
            )
        else:
            held = _int(stored)
            if store_only or decision_view:
                served = _int(count)
            else:
                served = min(_int(count), held) if held > 0 else _int(count)
            whole = (not quick) and (complete or decision_view or store_only)
        reach = _view_reach(served, whole, _int(cap), served)
    # A read that came back past the end is the last word on where this list
    # stops: the pager may not offer pages beyond what the read answered.
    if ended:
        reach = min(reach, served)
        whole = True
    return {
        "matched": served,
        "reach": max(served, reach),
        "whole": bool(whole),
        "ended": bool(ended),
    }
