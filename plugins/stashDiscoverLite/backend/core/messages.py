"""Every message the backend can send, by code and parameter names.

The backend holds no human text. A message is `{"code": ..., "params": {...}}`
and the frontend looks it up under `server.<code>` in its own catalogs, so the
four interface languages stay in one place and the backend has nothing to
translate.

`PARAMS` is the contract: a handler that invents a code, drops a parameter or
passes an extra one fails here rather than showing a malformed sentence.
"""

PARAMS = {
    # Errors (raised, then printed as one JSON object in the error channel).
    "search.noQuery": (),
    "indexer.notConfigured": (),
    "indexer.disabled": (),
    "indexer.requestFailed": ("detail",),
    "indexer.unknownSite": ("site",),
    "downloader.notConfigured": (),
    "downloader.disabled": (),
    "downloader.unsupported": ("type",),
    "indexer.unsupported": ("type",),
    "push.noSource": (),
    "push.unsupportedURL": (),
    "push.alreadyDownloading": ("downloadStatus",),
    "push.alreadyOwned": (),
    "qbittorrent.loginFailed": ("status", "detail"),
    "qbittorrent.noCookie": (),
    "qbittorrent.addFailed": ("status", "detail"),
    "qbittorrent.actionFailed": ("status", "detail"),
    # The download ledger's own actions (pause, resume, remove).
    "downloads.actionMissing": (),
    "downloads.actionUnconfigured": ("provider",),
    "downloads.actionUntracked": (),
    "downloads.actionImporting": (),
    "downloads.importDisabled": (),
    "downloads.notDone": (),
    # The manual file pick and the catch-up refresh.
    "downloads.fileRequired": (),
    "downloads.fileOutside": (),
    "downloads.fileMissing": (),
    "downloads.fileNotVideo": (),
    "downloads.noFolder": (),
    "downloads.notInLibrary": (),
    "downloads.folderMissing": (),
    "downloads.notImported": (),
    "downloads.noGenerateFlags": (),
    "main.unknownMode": ("mode",),
    # Connection tests: the indexers, then the downloader.
    "jackett.notTorznab": (),
    "torznab.notTorznab": (),
    "qbittorrent.loginRefused": ("status",),
    "qbittorrent.loginRefusedHint": (),
    "qbittorrent.checkCredentials": (),
    "qbittorrent.noCookieHint": (),
    "qbittorrent.sessionRejected": ("status",),
    "qbittorrent.sessionRejectedHint": (),
    # Whisparr (v3) integration.
    "whisparr.notConfigured": (),
    "whisparr.disabled": (),
    "whisparr.httpError": ("status", "detail"),
    "whisparr.badResponse": ("status",),
    "whisparr.versionUnsupported": ("version",),
    "whisparr.versionUnsupportedHint": (),
    "whisparr.noProfile": (),
    "whisparr.profileUnknown": ("id",),
    "whisparr.noRootFolder": (),
    "whisparr.rootFolderUnknown": ("root", "path"),
    "whisparr.rootFolderUnknownBare": ("root",),
    "whisparr.mappingMissing": ("root",),
    "whisparr.mappingMissingPath": ("root", "path"),
    "whisparr.mappingNotLibrary": ("root", "path"),
    "whisparr.mappingNoWrite": ("root", "path"),
    "whisparr.mappingNotVisible": ("root", "path"),
    "whisparr.mappingProbeFailed": ("root", "path"),
    "whisparr.mappingRootMissing": ("path",),
    "whisparr.sceneMissing": (),
    "whisparr.notStashdb": (),
    "whisparr.movieMissing": (),
    "whisparr.relinkMissing": (),
    "whisparr.rowMissing": (),
    "whisparr.actionUnknown": ("action",),
    # Connection test: Transmission.
    "transmission.authFailed": ("status",),
    "transmission.authFailedHint": (),
    "transmission.addFailed": ("status", "detail"),
    "transmission.fetchFailed": ("detail",),
    # A fetched .torrent that is unusable, whatever the link answered.
    "transmission.torrentTooLarge": (),
    "transmission.torrentEmpty": (),
    "transmission.torrentInvalid": (),
    # Source-level failures a page reports as a sentence: a configured source
    # that went away, or one the capability gate closed.
    "source.notConfigured": (),
    "source.unavailable": ("detail",),
    # The scene modal's refresh: the source has no such scene, or storing it
    # failed.
    "box.sceneNotFound": (),
    "box.sceneNotStored": (),
    # A manual shot-scrape link no scraper rule accepts.
    "shots.invalidLink": (),
    # A page whose rows the catalog could not store: a stream read stops and
    # keeps its cursor instead of moving past them.
    "catalog.pageNotStored": (),
    # The backup dialog's target.
    "backup.noConnection": (),
    "backup.noDirectory": (),
    "backup.fileMissing": (),
    "backup.fileInvalid": (),
    "backup.notOurDatabase": (),
    "backup.schemaTooNew": ("version", "supported"),
    "backup.integrity": (),
    "backup.migrationFailed": (),
    "backup.snapshotFailed": (),
    # Shared.
    # A database-wide operation (restore, VACUUM, a destructive clear) is
    # running: every other plugin call is refused until it finishes.
    "common.databaseBusy": (),
    # A crawl that writes the database is running.
    "common.taskRunning": ("task",),
    "common.timedOut": (),
    "common.queueUnreadable": (),
    # A resident worker did not stop for a database-wide operation.
    "common.workerRunning": ("worker",),
    "common.unreachable": ("host",),
    "common.httpStatus": ("status",),
    # The four API-key tests say the same thing; only the hint is service-specific.
    "common.keyRejected": ("status",),
    # Connection-test success lines: the product is a parameter, so the
    # sentence exists once instead of once per service.
    "common.ready": ("host", "product", "version"),
    # Every service answers a failed call with the same sentence; the product
    # is the parameter.
    "common.errorResponse": ("product", "description"),
    # A missing setting: a bare URL, or a named service's URL.
    "common.missingConfig": ("product",),
    "common.schemaTooNew": ("version", "supported"),
    "common.schemaIncomplete": ("version", "supported"),
    "common.titled": ("host", "title"),
    "common.reachable": ("host",),
}


def build(code, params):
    """The wire object for `code`, after checking the parameters."""
    expected = PARAMS.get(code)
    if expected is None:
        raise KeyError("unknown message code: {}".format(code))
    given = tuple(params)
    if set(given) != set(expected):
        raise ValueError(
            "{} expects {}, got {}".format(code, sorted(expected), sorted(given))
        )
    payload = {"code": code}
    if params:
        payload["params"] = dict(params)
    return payload


def message(code, **params):
    """A message object for a diagnostics item."""
    return build(code, params)
