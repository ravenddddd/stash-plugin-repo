"""Talking to the configured stash-box sources.

`sources` reads the configured list, `capabilities` decides whether an
endpoint speaks stash-box, `routing` puts one request through Stash's job
queue, `client` is the HTTP surface, and `queries` the query and row shape.
"""
