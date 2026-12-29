"""Find other plain text copies of keys that are now in the keychain.

This looks for the exact values, so it has no false alarms and it also finds
keys without a known shape. Values are searched inside this process: they are
never put on a command line.
"""

from __future__ import annotations

import json
import mmap
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

from .config import ConfigFile, app_support, claude_dir, project_configs, user_configs
from .util import IS_MACOS, IS_WINDOWS, KeylockerError, atomic_write

MIN_LENGTH = 8  # shorter values would match ordinary text
MAX_SIZE = 512 * 1024 * 1024
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}


def encodings(secret: str) -> Set[bytes]:
    """How a value looks inside plain text, JSON (also JSON inside JSON) and URLs."""
    forms = {secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}
    layer = {secret}
    for _ in range(2):
        layer = {json.dumps(x, ensure_ascii=a)[1:-1] for x in layer for a in (True, False)}
        forms |= layer
    return {f.encode("utf-8") for f in forms if f}


@dataclass
class Place:
    path: Path
    kind: str
    clean: bool  # may be cleaned; otherwise only reported
    advice: str = ""


@dataclass
class Copy:
    place: Place
    names: Dict[str, int] = field(default_factory=dict)  # key name -> how many times
    note: str = ""


IN_USE = "may still be in use: remove it by hand if nothing else needs it"
_SPARE = re.compile(r"bak|backup|old|orig|copy|before|prev|save", re.I)
_PAST_DIRS = {"backups", "projects", "sessions", "archived_sessions", "history", "file-history", "shell-snapshots", "debug", "log", "logs",
              "paste-cache", "todos", "tasks", "transcripts", "agent-transcripts", "tmp", "chats", "terminals", "session-env"}


def _is_history(rel: Path) -> bool:
    """A record of the past, safe to clean. A settings or sign-in file is not."""
    return (
        any(part in _PAST_DIRS for part in rel.parts[:-1])
        or rel.suffix in (".jsonl", ".log")
        or bool(re.search(r"\.(bak|backup)\b|history", rel.name))
    )


def marker(name: str) -> str:
    return f"[moved to keychain: {name}]"


# ------------------------------------------------------------------ where --


def places(configs: List[Path], extra: List[Path], cwd: Optional[Path] = None) -> Iterator[Place]:
    home = Path.home()
    cfgs = [p for _, p in user_configs() + project_configs(cwd or Path.cwd())] + configs
    live = {os.path.realpath(p) for p in cfgs}
    for p in cfgs:
        yield Place(p, "MCP config", False, "still in use here: run 'mcp-keylocker move' on it")
    # Backups that apps, people and other tools leave next to a config.
    for p in cfgs:
        for q in _glob(p.parent, p.name + "*") + _glob(p.parent, "." + p.name + "*"):
            if os.path.realpath(q) not in live:
                yield Place(q, "copy of a config", True)
        for q in _glob(p.parent, p.stem + "*" + p.suffix):  # mcp-old.json is a copy, mcp-work.json may be in use
            if os.path.realpath(q) not in live:
                spare = bool(_SPARE.search(q.name))
                yield Place(q, "copy of a config" if spare else "similar file", spare, "" if spare else IN_USE)
        for q in _walk(p.parent / "mcp-deepfreeze"):
            yield Place(q, "mcp-deepfreeze lock folder", False, "run 'mcp-deepfreeze lock' again to renew it")
    # What the AI apps keep about past sessions, including Claude Code's config backups.
    for d, what in (
        (claude_dir(), "Claude Code files"),
        (Path(os.environ.get("CODEX_HOME", home / ".codex")), "Codex files"),
        (home / ".gemini", "Gemini CLI files"),
        (home / ".cursor", "Cursor files"),
        (home / ".codeium", "Windsurf files"),
        (home / ".kiro", "Kiro files"),
        (home / ".thurin/backups", "thurin backup"),
        (home / ".agent-guard/backups", "agent-guard backup"),
    ):
        for q in _walk(d):
            if os.path.realpath(q) not in live:
                past = "backup" in what or _is_history(q.relative_to(d))
                yield Place(q, what, past, "" if past else IN_USE)
    logs = home / "Library/Logs/Claude" if IS_MACOS else app_support("Claude") / "logs"
    for q in _walk(logs):
        yield Place(q, "Claude Desktop log", True)
    for app in ("Code", "Cursor", "Windsurf", "VSCodium", "Code - Insiders"):
        for q in _walk(app_support(app) / "User/History"):
            yield Place(q, f"{app} local history", True)
    for name in (".bash_history", ".zsh_history", ".local/share/fish/fish_history", ".python_history", ".node_repl_history"):
        yield Place(home / name, "shell history", True)
    ps = app_support("Microsoft") / "Windows/PowerShell/PSReadLine" if IS_WINDOWS else home / ".local/share/powershell/PSReadLine"
    for q in _glob(ps, "*_history.txt"):
        yield Place(q, "shell history", True)
    for name in (".bashrc", ".bash_profile", ".profile", ".zshrc", ".zshenv", ".zprofile", ".config/fish/config.fish", ".env"):
        yield Place(home / name, "shell settings", False, IN_USE)
    for q in _glob(cwd or Path.cwd(), ".env*"):
        yield Place(q, ".env file", False, IN_USE)
    for d in extra:
        for q in _walk(d) if d.is_dir() else [d]:
            if os.path.realpath(q) not in live:
                yield Place(q, "searched folder", False, "clean it by hand, or add --clean-extra")


def _glob(d: Path, pattern: str) -> List[Path]:
    import fnmatch

    try:
        return sorted(d / n for n in os.listdir(d) if fnmatch.fnmatchcase(n, _literal(pattern)))
    except OSError:
        return []


def _literal(pattern: str) -> str:
    return "".join(c if c == "*" else f"[{c}]" if c in "[?" else c for c in pattern)


def _walk(d: Path) -> Iterator[Path]:
    if d.is_file():
        yield d
        return
    for root, dirs, files in os.walk(d):  # doesn't follow links to folders
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for f in files:
            yield Path(root) / f


# ------------------------------------------------------------------- look --


class Searcher:
    def __init__(self, secrets: Dict[str, str]):
        """secrets: name -> value"""
        self.by_form: Dict[bytes, str] = {}
        for name, value in secrets.items():
            if len(value) >= MIN_LENGTH:
                for form in encodings(value):
                    self.by_form.setdefault(form, name)
        forms = sorted(self.by_form, key=len, reverse=True)
        self.pattern = re.compile(b"|".join(re.escape(f) for f in forms)) if forms else None

    def count(self, data) -> Dict[str, int]:
        out: Dict[str, int] = {}
        if self.pattern:
            for m in self.pattern.finditer(data):
                name = self.by_form[m.group(0)]
                out[name] = out.get(name, 0) + 1
        return out

    def replace(self, data: bytes) -> bytes:
        return self.pattern.sub(lambda m: marker(self.by_form[m.group(0)]).encode(), data) if self.pattern else data


def look(searcher: Searcher, where: Iterator[Place]) -> Tuple[List[Copy], List[str]]:
    """Copies found, and files that couldn't be read."""
    found, unread, seen = [], [], set()
    for place in where:
        try:
            st = os.stat(place.path)
            key = (st.st_dev, st.st_ino) if st.st_ino else os.path.realpath(place.path)
            if key in seen or not os.path.isfile(place.path):
                continue
            seen.add(key)
            if not st.st_size:
                continue
            if st.st_size > MAX_SIZE:
                unread.append(f"{place.path} (larger than 512 MB)")
                continue
            with open(place.path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
                names = searcher.count(data)
                binary = names and data.find(b"\0") >= 0
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            unread.append(f"{place.path} ({getattr(e, 'strerror', None) or e})")
            continue
        if names:
            c = Copy(place, names)
            if binary and place.clean:
                c.place = Place(place.path, place.kind, False, "not a text file, so it can't be cleaned safely")
            found.append(c)
    return found, unread


def clean(searcher: Searcher, copy: Copy, busy_seconds: float = 120) -> str:
    """Replace the keys in one file with a marker. Returns why not, or ''."""
    path = copy.place.path
    st = os.stat(path)
    sessions = copy.place.kind.endswith(("history", "log", "files"))
    if sessions and time.time() - st.st_mtime < busy_seconds:
        return "in use in the last 2 minutes: close the app and run this again"
    data = path.read_bytes()
    new = searcher.replace(data)
    after = os.stat(path)
    if (after.st_mtime_ns, after.st_size) != (st.st_mtime_ns, st.st_size):
        return "changed while it was being read: close the app and run this again"
    atomic_write(path, new)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return "" if not searcher.count(path.read_bytes()) else "a copy is still there"


# -------------------------------------------------------------------- git --


def git_history(searcher: Searcher, config: Path) -> Dict[str, int]:
    """How many commits of this config hold each key. Values never reach git's command line."""
    git = shutil.which("git")
    folder = Path(os.path.realpath(config)).parent
    if not git or not folder.is_dir():
        return {}

    def run(args: List[str], data: bytes = b"") -> bytes:
        p = subprocess.run([git, "-C", str(folder), *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
        return p.stdout if p.returncode == 0 else b""

    try:
        name = Path(os.path.realpath(config)).name
        prefix = run(["rev-parse", "--show-prefix"])
        commits = run(["log", "--all", "-n", "2000", "--format=%H", "--", name]).split()
        if not commits:
            return {}
        rel = prefix.rstrip(b"\r\n") + name.encode()
        out: Dict[str, int] = {}
        blobs = run(["cat-file", "--batch"], b"".join(c + b":" + rel + b"\n" for c in commits))
        pos = 0
        while pos < len(blobs):
            nl = blobs.index(b"\n", pos)
            head = blobs[pos:nl].split()
            pos = nl + 1
            if len(head) == 3 and head[1] == b"blob":
                size = int(head[2])
                for n in searcher.count(blobs[pos:pos + size]):
                    out[n] = out.get(n, 0) + 1
                pos += size + 1
        return out
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return {}


__all__ = ["Copy", "Place", "Searcher", "clean", "encodings", "git_history", "look", "marker", "places", "ConfigFile", "KeylockerError"]
