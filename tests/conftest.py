import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fake_mcp_keylocker import FileKeychain
from mcp_keylocker import cli, keychain

HERE = Path(__file__).resolve().parent
GITHUB = "ghp_" + "Ab3" * 12
OPENAI = "sk-proj-" + "Zx9_" * 8
FAKE = [sys.executable, str(HERE / "fake_mcp_keylocker.py")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty home folder, an empty keychain, and a project folder to stand in."""
    h = tmp_path / "home dir"  # a space, as in many Windows user names
    (h / "work").mkdir(parents=True)
    for var, sub in {"HOME": "", "USERPROFILE": "", "XDG_CONFIG_HOME": ".config", "XDG_DATA_HOME": ".local/share",
                     "APPDATA": "AppData/Roaming", "LOCALAPPDATA": "AppData/Local", "MCP_KEYLOCKER_HOME": "keylocker"}.items():
        monkeypatch.setenv(var, str(h / sub) if sub else str(h))
    for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CODE_MCP_SERVER_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(h / "work")
    monkeypatch.setenv("FAKE_KEYCHAIN", str(tmp_path / "keychain.json"))
    kc = FileKeychain(tmp_path / "keychain.json")
    keychain.use(kc)
    yield h
    keychain.use(None)


@pytest.fixture
def kc():
    return keychain.keychain()


@pytest.fixture
def cmd(capsys):
    """Run one command in this process. Returns (exit code, everything it printed)."""

    def go(*argv):
        code = cli.main([str(a) for a in argv])
        out = capsys.readouterr()
        return code, out.out + out.err

    return go


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def launcher_arg():
    return " ".join(f'"{p}"' if os.name == "nt" else "'" + p + "'" for p in FAKE)


def start(argv, env=None, **kw):
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={**os.environ, **(env or {})}, **kw)


def talk(entry, messages, timeout=30):
    """Start a config entry the way an app would and exchange messages. Returns (answers, stderr)."""
    p = start([entry["command"], *entry.get("args", [])], entry.get("env"))
    out, err = p.communicate(b"".join(json.dumps(m).encode() + b"\n" for m in messages), timeout=timeout)
    return [json.loads(x) for x in out.splitlines()], err.decode("utf-8", "replace")


INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}
