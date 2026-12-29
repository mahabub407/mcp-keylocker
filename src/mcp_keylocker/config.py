"""Find MCP client configs, read the servers in them, and write one entry back."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import textedit
from .util import IS_MACOS, IS_WINDOWS, KeylockerError, atomic_write

URL_KEYS = ("url", "serverUrl", "httpUrl")  # most apps, Windsurf, Gemini CLI


@dataclass
class Server:
    table: Tuple[str, ...]  # where its table is, e.g. ("projects", "/work", "mcpServers")
    name: str
    raw: Dict[str, Any]

    @property
    def path(self) -> Tuple[str, ...]:
        return self.table + (self.name,)

    @property
    def url_key(self) -> Optional[str]:
        return next((k for k in URL_KEYS if isinstance(self.raw.get(k), str) and self.raw[k]), None)

    @property
    def where(self) -> str:
        """The project a ~/.claude.json entry belongs to, if it belongs to one."""
        return self.table[1] if len(self.table) == 3 and self.table[0] == "projects" else ""


def get_launch(raw: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """(command line, env) of a local server, in any of the shapes the apps use."""
    cmd = raw.get("command")
    if isinstance(cmd, dict):  # Zed's older shape
        argv = [str(cmd.get("path") or "")] + [str(a) for a in cmd.get("args") or []]
        env = cmd.get("env") or raw.get("env") or {}
    elif isinstance(cmd, list):
        argv, env = [str(a) for a in cmd] + [str(a) for a in raw.get("args") or []], raw.get("env") or {}
    else:
        argv, env = [str(cmd or "")] + [str(a) for a in raw.get("args") or []], raw.get("env") or {}
    return argv, env if isinstance(env, dict) else {}


def set_launch(raw: Dict[str, Any], argv: List[str], env: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of raw that starts argv with env, keeping its shape and its other settings."""
    new = copy.deepcopy(raw)
    holder = new
    if isinstance(new.get("command"), dict):
        holder = new["command"]
        holder["path"], holder["args"] = argv[0], argv[1:]
    elif isinstance(new.get("command"), list):
        new["command"] = list(argv)
        if "args" in new:
            new["args"] = []
    else:
        new["command"] = argv[0]
        if argv[1:] or "args" in new:
            new["args"] = argv[1:]
    target = holder if isinstance(holder.get("env"), dict) else new
    if env or isinstance(target.get("env"), dict):
        target["env"] = dict(env)
    return new


class ConfigFile:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        try:
            self.bytes = self.path.read_bytes()
        except FileNotFoundError:
            raise KeylockerError(f"Config file not found: {self.path}") from None
        except OSError as e:
            raise KeylockerError(f"Can't read {self.path}: {e.strerror}") from None
        self.bom = self.bytes.startswith(b"\xef\xbb\xbf")
        try:
            self.text = self.bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise KeylockerError(f"{self.path} isn't UTF-8 text.") from None
        self.is_toml = self.path.suffix.lower() == ".toml"
        self.data = self._parse(self.text)

    def _parse(self, text: str) -> Dict[str, Any]:
        if self.is_toml:
            try:
                import tomllib
            except ImportError:
                raise KeylockerError("Reading Codex's config.toml needs Python 3.11 or newer.") from None
            try:
                return tomllib.loads(text)
            except tomllib.TOMLDecodeError as e:
                raise KeylockerError(f"{self.path} isn't valid TOML: {e}") from None
        if not text.strip():
            return {}
        try:
            self.root = textedit.parse_json(text)
        except ValueError as e:
            raise KeylockerError(f"{self.path} isn't valid JSON: {e}") from None
        if not isinstance(self.root.value, dict):
            raise KeylockerError(f"{self.path} doesn't hold a JSON object.")
        return self.root.value

    @property
    def is_claude_code(self) -> bool:
        return self.path.name in (".claude.json", ".mcp.json")

    @property
    def is_project(self) -> bool:
        """A config that sits in a project folder, where other people may share it."""
        return self.path.name == ".mcp.json" or (
            self.path.parent.name in (".cursor", ".vscode", ".gemini", ".codex", ".zed", ".kiro", "settings")
            and self.path.resolve() not in {p.resolve() for _, p in user_configs()}
        )

    def _tables(self) -> Iterator[Tuple[Tuple[str, ...], Dict[str, Any]]]:
        d = self.data
        spots = [("mcp_servers",)] if self.is_toml else [("mcpServers",), ("servers",), ("mcp", "servers"), ("context_servers",)]
        if not self.is_toml and isinstance(d.get("projects"), dict):
            spots += [("projects", p, "mcpServers") for p in d["projects"]]
        for spot in spots:
            t: Any = d
            for k in spot:
                t = t.get(k) if isinstance(t, dict) else None
            if isinstance(t, dict):
                yield spot, t

    def servers(self) -> List[Server]:
        return [Server(spot, name, raw) for spot, t in self._tables() for name, raw in t.items() if isinstance(raw, dict)]

    # ------------------------------------------------------------ writing --

    def with_changes(self, changes: List[Tuple[Server, Dict[str, Any]]]) -> str:
        """The file's new text. Raises unless it parses to exactly the wanted change."""
        want = copy.deepcopy(self.data)
        edits: List[textedit.Edit] = []
        for server, new in changes:
            t: Any = want
            node = None if self.is_toml else self.root
            for k in server.table:
                t = t[k]
                node = node.members[k] if node else None
            t[server.name] = new
            if self.is_toml:
                edits += textedit.toml_edits(self.text, server.path, server.raw, new)
            else:
                edits += textedit.json_edits(self.text, node.members[server.name], new)
        text = textedit.apply(self.text, edits)
        keep = self.root if not self.is_toml else None
        got = self._parse(text)
        if keep is not None:
            self.root = keep
        if got != want:
            raise KeylockerError(f"Couldn't edit {self.path} safely, so it was left alone.")
        return text

    def comment_spans(self, text: str) -> List[Tuple[int, int]]:
        if self.is_toml:
            return textedit.scan_toml(text).comments
        return textedit.parse_json(text).comments or [] if text.strip() else []

    def write(self, text: str) -> None:
        if self.path.read_bytes() != self.bytes:
            raise KeylockerError(
                f"{self.path} changed while it was being worked on, so it was left alone. "
                "Close the app that uses it and run the command again."
            )
        data = (b"\xef\xbb\xbf" if self.bom else b"") + text.encode("utf-8")
        atomic_write(self.path, data)
        if self.path.read_bytes() != data:
            raise KeylockerError(f"{self.path} was changed by another program right after it was written. Close that app and run 'status'.")
        self.bytes, self.text = data, text
        self.data = self._parse(text)


# --------------------------------------------------------------- finding --


def app_support(name: str) -> Path:
    """The per-user settings folder of a desktop app."""
    home = Path.home()
    if IS_MACOS:
        return home / "Library/Application Support" / name
    if IS_WINDOWS:
        return Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / name
    return Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / name


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def user_configs() -> List[Tuple[str, Path]]:
    home = Path.home()
    code = app_support("Code") / "User"
    cline = Path("globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json")
    claude_json = claude_dir() / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else home / ".claude.json"
    out = [
        ("Claude Desktop", app_support("Claude") / "claude_desktop_config.json"),
        ("Claude Code", claude_json),
        ("Cursor", home / ".cursor/mcp.json"),
        ("Windsurf", home / ".codeium/windsurf/mcp_config.json"),
        ("VS Code", code / "mcp.json"),
        ("VS Code settings", code / "settings.json"),
        ("Cline", code / cline),
        ("Gemini CLI", home / ".gemini/settings.json"),
        ("Codex", Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml"),
        ("Kiro", home / ".kiro/settings/mcp.json"),
        ("Zed", (app_support("Zed") if IS_WINDOWS else home / ".config/zed") / "settings.json"),
    ]
    if IS_WINDOWS:  # the Microsoft Store build of Claude Desktop keeps its own copy of AppData
        packages = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local")) / "Packages"
        out += [("Claude Desktop (Store)", p) for p in packages.glob("Claude_*/LocalCache/Roaming/Claude/claude_desktop_config.json")]
    return out


def project_configs(cwd: Path) -> List[Tuple[str, Path]]:
    return [
        ("Claude Code project", cwd / ".mcp.json"),
        ("Cursor project", cwd / ".cursor/mcp.json"),
        ("VS Code project", cwd / ".vscode/mcp.json"),
        ("Gemini CLI project", cwd / ".gemini/settings.json"),
        ("Codex project", cwd / ".codex/config.toml"),
        ("Kiro project", cwd / ".kiro/settings/mcp.json"),
        ("Zed project", cwd / ".zed/settings.json"),
    ]


def find(cwd: Optional[Path] = None) -> Tuple[List[Tuple[str, ConfigFile]], List[str]]:
    """Every config on this computer that has servers in it, and any that couldn't be read."""
    seen, out, problems = set(), [], []
    for label, p in user_configs() + project_configs(cwd or Path.cwd()):
        try:
            if not p.is_file():
                continue
            key = os.path.realpath(p)
            if key in seen:
                continue
            seen.add(key)
            cfg = ConfigFile(p)
        except KeylockerError as e:
            problems.append(str(e))
            continue
        except OSError as e:
            problems.append(f"Can't read {p}: {e.strerror}")
            continue
        if cfg.servers():
            out.append((label, cfg))
    return out, problems
