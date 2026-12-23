"""Durable atomic file writes for configuration and security state."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def fsync_directory(path: str | Path) -> None:
    """Persist directory entries after an atomic replacement."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(target_path: str | Path, content: str) -> None:
    """Write a 0600 file atomically and persist both data and directory metadata."""
    target = Path(target_path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=parent, prefix=f"{target.name}_", suffix=".tmp"
    )
    try:
        os.fchmod(tmp_fd, 0o600)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
        fsync_directory(parent)
    except (OSError, UnicodeEncodeError):
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
        raise
