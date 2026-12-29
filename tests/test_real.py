"""Moved configs with real software: the official Python SDK on both ends, and servers from npm.

Off by default. MCP_KEYLOCKER_NETWORK=1 turns it on; it needs Python 3.11+, Node.js, and
``pip install mcp uvicorn``.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import GITHUB, launcher_arg, write

pytestmark = [pytest.mark.network, pytest.mark.skipif(not os.environ.get("MCP_KEYLOCKER_NETWORK"), reason="not asked for")]
KEY = "made-up-key-4242424242"


@pytest.fixture
def sdk_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("sdk_server.py")), str(port), KEY])
    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            assert p.poll() is None, "the SDK server didn't start"
            time.sleep(0.2)
    yield f"http://127.0.0.1:{port}/mcp"
    p.kill()
    p.wait()


@pytest.fixture
def npm_cache(monkeypatch):
    """Use the real npm cache, since the home folder is a temporary one."""
    out = subprocess.run("npm config get cache", shell=True, stdout=subprocess.PIPE).stdout.decode().strip()
    monkeypatch.setenv("NPM_CONFIG_CACHE", out)


def moved(home, cmd, name, entry):
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {name: entry}})
    code, out = cmd("move", "--yes", "--launcher", launcher_arg())
    assert code == 0, out
    text = cfg.read_text("utf-8")
    assert KEY not in text and GITHUB not in text
    return json.loads(text)["mcpServers"][name]


def client(entry, use, **kw):
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=entry["command"], args=entry["args"], env={**os.environ, **entry.get("env", {})})
        with open(os.devnull, "w") as quiet:
            async with Client(stdio_client(params, errlog=quiet), **kw) as c:
                return await use(c)

    return asyncio.run(asyncio.wait_for(go(), 120))


@pytest.mark.parametrize("mode,version", [("auto", "2026-07-28"), ("legacy", "2025-11-25")])
def test_bridge_with_the_official_sdk(home, cmd, sdk_url, mode, version):
    entry = moved(home, cmd, "web", {"url": sdk_url, "headers": {"Authorization": f"Bearer {KEY}"}})

    async def use(c):
        steps = []

        async def progress(*a):
            steps.append(a)

        slow, add = await asyncio.gather(c.call_tool("slow", {"n": 5}, progress_callback=progress), c.call_tool("add", {"a": 2, "b": 3}))
        return c.protocol_version, slow.content[0].text, add.content[0].text, len(steps)

    assert client(entry, use, mode=mode) == (version, "done", "5", 5)


def test_mcp_remote_keeps_the_key_off_the_command_line(home, cmd, sdk_url, npm_cache):
    entry = moved(home, cmd, "web", {"command": "npx", "args": [
        "-y", "mcp-remote", sdk_url, "--allow-http", "--header", f"Authorization: Bearer {KEY}"]})

    async def use(c):
        r = await c.call_tool("add", {"a": 2, "b": 3})
        shown = ""
        if os.name != "nt":
            shown = subprocess.run(["ps", "ax", "-o", "command"], stdout=subprocess.PIPE).stdout.decode("utf-8", "replace")
            assert "mcp-remote" in shown
        return r.content[0].text, [x for x in shown.splitlines() if KEY in x and "sdk_server.py" not in x]

    assert client(entry, use, mode="legacy") == ("5", [])


def test_server_from_npm(home, cmd, npm_cache):
    entry = moved(home, cmd, "gh", {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                                    "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": GITHUB}})

    async def use(c):
        return len((await c.list_tools()).tools)

    assert client(entry, use, mode="legacy") > 5
