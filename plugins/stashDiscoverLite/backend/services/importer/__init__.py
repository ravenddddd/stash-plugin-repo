"""Import one completed download; `run` holds the flow.

The package splits by the question each module answers: `files` for the
folder the download left, `scan` for Stash's own scan and generate jobs,
`entities` for matching and creating, `metadata` for the Identify patch,
`rows` for the ledger row, and `pick` for the reader's manual choices.
"""

from .entities import BoxAccess, import_entity
from .files import (
    filesystem_path,
    library_path,
    map_path,
    stash_paths,
    system_info,
)
from .metadata import apply_metadata, identify_options
from .pick import candidates, choose_file, refresh
from .run import run_one
from .scan import generate_flags, scan_path

__all__ = [
    "BoxAccess",
    "apply_metadata",
    "candidates",
    "choose_file",
    "filesystem_path",
    "generate_flags",
    "identify_options",
    "import_entity",
    "library_path",
    "map_path",
    "refresh",
    "run_one",
    "scan_path",
    "stash_paths",
    "system_info",
]
