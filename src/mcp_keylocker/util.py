"""Small helpers shared by every module."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Optional

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"


class KeylockerError(Exception):
    """A problem to show the user in one line. Never holds a secret."""


def mask(value: str) -> str:
    """A label for a secret that is safe to print."""
    for prefix in ("github_pat_", "sk-ant-", "sk-proj-", "sk-", "ghp_", "gho_", "ghs_", "glpat-",
                   "xoxb-", "xoxp-", "AKIA", "AIza", "ntn_", "secret_", "lin_api_", "pk_", "Bearer "):
        if value.startswith(prefix) and len(value) >= len(prefix) + 12:
            return f"{prefix}... ({len(value)} characters)"
    return f"({len(value)} characters)"


def atomic_write(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    """Replace a file in one step, keeping its permissions. Follows symlinks.

    The temporary file is created readable by its owner only, and only then
    given the mode of the file it replaces.
    """
    real = Path(os.path.realpath(path))
    if mode is None:
        try:
            mode = stat.S_IMODE(real.stat().st_mode)
        except FileNotFoundError:
            mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=".keylocker-", dir=str(real.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not IS_WINDOWS:
            os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def assert_no_secret(data: bytes, secrets: Iterable[str], what: str) -> None:
    """Last check before a file is written: it must not hold any of these values."""
    from .copies import encodings

    for s in secrets:
        if len(s) >= 6 and any(form in data for form in encodings(s)):
            raise KeylockerError(f"Stopped: {what} would still hold a key in plain text. Nothing was written.")


def data_dir() -> Path:
    override = os.environ.get("MCP_KEYLOCKER_HOME")
    if override:
        return Path(override)
    home = Path.home()
    if IS_WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "mcp-keylocker"
    if IS_MACOS:
        return home / "Library" / "Application Support" / "mcp-keylocker"
    return Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "mcp-keylocker"
