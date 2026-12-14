"""The per-role file names shared by the launcher and the resident worker.

The launcher (`ops/daemons.py`) writes them; the worker
(`entry/daemon.py`) removes them on every exit path, and the launcher sweeps a
dead worker's files when it stops or notices none is running. They live in
`core` because the entry layer may not import `ops` (see
`tests/python/test_layering.py`).
"""

ROLE_SYNC = "sync"
ROLE_MEDIA = "media"

# How often a worker asks Stash whether it is still wanted, and how often it
# beats its liveness heartbeat (independent of the work tick).
PROBE_SECONDS = 60
HEARTBEAT_SECONDS = 30
HEARTBEATS = {
    ROLE_SYNC: "heartbeat:sync",
    ROLE_MEDIA: "heartbeat:media",
}

# One set per role. The legacy single process used `sync-daemon.*`; the names
# changed with the split so its pid file is never read as either role's.
NAMES = {
    ROLE_SYNC: {
        "pid": "daemon-sync.json",
        "control": "daemon-sync.stop",
        "runtime": "daemon-sync.runtime.json",
        "log": "daemon-sync.log",
        "lock": "daemon-sync.lock",
    },
    ROLE_MEDIA: {
        "pid": "daemon-media.json",
        "control": "daemon-media.stop",
        "runtime": "daemon-media.runtime.json",
        "log": "daemon-media.log",
        "lock": "daemon-media.lock",
    },
}
