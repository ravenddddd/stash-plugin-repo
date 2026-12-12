"""Mirrors of Stash's own database, as the lists read them.

`owned` copies the library's stash-box links into `owned_keys`, `entity_states`
the subscribed/ignored custom field, and `performer_links` the performer links
and favourite flags. Each write is a diff: a read rebuilds the mirror often,
and an unchanged table should not journal.
"""
