"""Where the note of a pending session attachment lives. Kept apart from ledger.py so the prompt hook can look for the note
without importing the ledger (fingerprint, git, the model): see Ledger.set_pending_attach and take_pending_attach."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path


def pending_path(common: Path | str, tree_label: str) -> Path:
    """The note file of a pending session attachment for one work tree of one clone (no folder is made here)."""
    from .. import paths

    key = f"{os.path.normcase(os.path.realpath(common))}|{tree_label}".encode()
    return paths.state_dir() / "eng-pending" / (hashlib.sha256(key).hexdigest()[:32] + ".json")
