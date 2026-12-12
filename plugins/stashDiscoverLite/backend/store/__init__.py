"""The plugin's own SQLite store.

Stash gives a plugin no durable storage on the host: plugin settings live in
Stash's YAML, and everything else the frontend writes is browser-local. A
private window therefore loses every ignore mark. This
package is the other half of the fix — a database beside the plugin entry
point, reached through `runPluginOperation` in `mode: "store"`.

Nothing here touches Stash's database, and nothing here performs a network
request: downloads belong to `backend.services`.
"""
