"""The real keychain of this computer. Off by default: MCP_KEYLOCKER_REAL_KEYCHAIN=1 turns it on."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GITHUB, INIT, READY, talk, write
from remote import TOKEN, Remote

from mcp_keylocker import keychain

pytestmark = [pytest.mark.keychain, pytest.mark.skipif(not os.environ.get("MCP_KEYLOCKER_REAL_KEYCHAIN"), reason="not asked for")]


@pytest.fixture
def real():
    kc = {"darwin": "MacKeychain", "win32": "WindowsCredentials"}.get(sys.platform, "SecretService")
    kc = getattr(keychain, kc)()
    names = ["kltest/a", "kltest/long", "gh/GITHUB_TOKEN", "web/Authorization"]
    for n in names:
        kc.delete(n)
    yield kc
    for n in names:
        kc.delete(n)


@pytest.mark.parametrize("value", ["simple", "sp ace\"'\\$%", "ünï☔\nline two\n", "x" * 2560, "y" * 2561, "é" * 6000, "z" * 8192])
def test_round_trip(real, value):
    assert real.get("kltest/a") is None
    real.set("kltest/a", value)
    assert real.get("kltest/a") == value
    real.set("kltest/a", "replaced")
    assert real.get("kltest/a") == "replaced"
    assert real.delete("kltest/a") is True and real.get("kltest/a") is None and real.delete("kltest/a") is False


def test_whole_flow_with_the_installed_command(home, real):
    """scan, move, start both kinds of server, restore: separate processes, real keychain."""
    own = {"PYTHONPATH": str(Path(__file__).parent.parent / "src")}
    if sys.platform == "darwin":  # macOS finds the login keychain through HOME, so that has to be the real one
        import pwd

        own["HOME"] = pwd.getpwuid(os.getuid()).pw_dir

    def kl(command, *args):
        p = subprocess.run([sys.executable, "-m", "mcp_keylocker", command, str(cfg), *args], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=90, env={**os.environ, **own})
        return p.returncode, p.stdout.decode("utf-8", "replace")

    r = Remote("session")
    try:
        echo = str(Path(__file__).with_name("echo_server.py"))
        cfg = write(home / ".cursor/mcp.json", {"mcpServers": {
            "gh": {"command": sys.executable, "args": [echo], "env": {"GITHUB_TOKEN": GITHUB}},
            "web": {"url": r.url, "headers": {"Authorization": f"Bearer {TOKEN}"}}}})
        before = cfg.read_text("utf-8")
        launcher = f'"{sys.executable}" -m mcp_keylocker'
        code, out = kl("move", "--yes", "--launcher", launcher)
        assert code == 0, out
        assert GITHUB not in cfg.read_text("utf-8") + out and TOKEN not in cfg.read_text("utf-8") + out
        servers = json.loads(cfg.read_text("utf-8"))["mcpServers"]
        for s in servers.values():
            s["env"] = {**s.get("env", {}), **own}
        answers, err = talk(servers["gh"], [INIT, READY, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}])
        assert json.loads(answers[1]["result"]["content"][0]["text"])["env"]["GITHUB_TOKEN"] == GITHUB, err
        answers, err = talk(servers["web"], [INIT, READY, {"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        assert {m.get("id") for m in answers} >= {0, 1} and not any("error" in m for m in answers), err
        assert kl("status")[0] == 0
        code, out = kl("restore", "--yes")
        assert code == 0 and json.loads(cfg.read_text("utf-8")) == json.loads(before), out
    finally:
        r.close()
