"""Locate CLI dependencies in a few common spots.

MCP subprocesses spawned by Claude Code don't inherit the user's interactive
shell PATH, so tools installed via `pip install --user` (into
~/Library/Python/X.Y/bin) or similar often aren't on `shutil.which`. Before
giving up we check a handful of well-known locations; any hit updates PATH
for the lifetime of the server so child subprocesses see it too.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def find_pymobiledevice3() -> str | None:
    """Return a usable `pymobiledevice3` executable path, or None if absent."""
    if hit := shutil.which("pymobiledevice3"):
        return hit

    candidates: list[Path] = []
    home = Path.home()
    # Homebrew and system Python installs (pip install --user)
    for py_dir in (home / "Library" / "Python").glob("*/bin/pymobiledevice3"):
        candidates.append(py_dir)
    # pipx
    candidates.append(home / ".local" / "bin" / "pymobiledevice3")
    # vphone-cli's bundled venv (common sibling install on this repo)
    candidates.append(
        home / "workspace" / "OpenSource" / "vphone-cli" / ".venv" / "bin" / "pymobiledevice3"
    )
    candidates.append(Path("/opt/homebrew/bin/pymobiledevice3"))
    candidates.append(Path("/usr/local/bin/pymobiledevice3"))

    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            _prepend_path(str(cand.parent))
            return str(cand)
    return None


def _prepend_path(directory: str) -> None:
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if directory in parts:
        return
    os.environ["PATH"] = os.pathsep.join([directory, *parts])
