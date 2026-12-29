import json
import os
import stat
import sys
from pathlib import Path

import pytest
from conftest import GITHUB, INIT, OPENAI, READY, launcher_arg, talk, write

from mcp_keylocker import engine
from mcp_keylocker.config import ConfigFile

ECHO = [sys.executable, str(Path(__file__).with_name("echo_server.py"))]


def everything_on_disk(home):
    """Every byte under the home folder. The fake keychain is outside it."""
    return b"\n".join(p.read_bytes() for p in home.rglob("*") if p.is_file())


def test_local_server_end_to_end(home, cmd, kc):
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {
        "command": ECHO[0], "args": [*ECHO[1:], "--api-key", OPENAI, "--verbose"],
        "env": {"GITHUB_TOKEN": GITHUB, "LEVEL": "debug", "ALSO": f"x {GITHUB} y"}}, "plain": {"command": "ls"}}})
    before = cfg.read_text("utf-8")
    code, out = cmd("scan")
    assert code == 1 and "3 keys in plain text" in out and GITHUB not in out and OPENAI not in out
    code, out = cmd("move", "--yes", "--launcher", launcher_arg())
    assert code == 0, out
    assert "still see it while the server runs" in out
    assert GITHUB not in out and OPENAI not in out
    disk = everything_on_disk(home)
    assert GITHUB.encode() not in disk and OPENAI.encode() not in disk
    assert kc.get("gh/GITHUB_TOKEN") == GITHUB and kc.get("gh/api-key") == OPENAI
    data = json.loads(cfg.read_text("utf-8"))
    assert data["mcpServers"]["plain"] == {"command": "ls"}
    assert data["mcpServers"]["gh"]["env"]["LEVEL"] == "debug"

    answers, err = talk(data["mcpServers"]["gh"], [INIT, READY, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}])
    got = json.loads(answers[1]["result"]["content"][0]["text"])
    assert got["argv"] == ["--api-key", OPENAI, "--verbose"], err
    assert got["env"]["GITHUB_TOKEN"] == GITHUB and got["env"]["ALSO"] == f"x {GITHUB} y"

    assert cmd("status")[0] == 0
    assert cmd("move", "--yes") == (0, "No keys to move.\n")
    code, out = cmd("restore", "--yes")
    assert code == 0 and cfg.read_text("utf-8") == before


def test_comments_and_layout_survive(home, cmd):
    text = '''{
  // my servers
  "servers": {
    "gh": { "type": "stdio", "command": "npx", /* why */ "args": ["-y", "pkg"],
      "env": { "GITHUB_TOKEN": "%s" }, // old: %s
    },
  },
}
''' % (GITHUB, GITHUB)
    cfg = write(home / "work/.vscode/mcp.json", text)
    assert cmd("move", cfg, "--yes")[0] == 0
    new = cfg.read_text("utf-8")
    assert GITHUB not in new
    assert "// my servers" in new and "/* why */" in new and "// old: [moved to keychain" in new
    assert '"command": "mcp-keylocker"' in new  # a shared config gets the bare name
    assert ConfigFile(cfg).servers()[0].raw["args"] == ["run", "--", "npx", "-y", "pkg"]


def test_same_server_name_with_another_key_is_kept_apart(home, cmd, kc):
    a = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    b = write(home / ".gemini/settings.json", {"theme": "x", "mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB + "OTHER"}}}})
    c = write(home / ".kiro/settings/mcp.json", {"mcpServers": {"hub": {"command": "x", "env": {"TOKEN": GITHUB}}}})
    texts = [p.read_text("utf-8") for p in (a, b, c)]
    assert cmd("move", a, "--yes")[0] == 0 and cmd("move", "--yes")[0] == 0
    assert {kc.get("gh/GITHUB_TOKEN"), kc.get("gh/GITHUB_TOKEN-2")} == {GITHUB, GITHUB + "OTHER"}
    assert cmd("restore", "--yes")[0] == 0
    assert [p.read_text("utf-8") for p in (a, b, c)] == texts


def remote_entry(home, path, table, entry):
    data = {"mcpServers": {}} if table != "servers" else {}
    data[table] = {"web": entry}
    return write(home / path, data)


H = {"Authorization": f"Bearer {OPENAI}", "X-Workspace": "main"}


@pytest.mark.parametrize("path,table,entry", [
    (".cursor/mcp.json", "mcpServers", {"url": "https://a.example/mcp", "headers": H}),
    (".codeium/windsurf/mcp_config.json", "mcpServers", {"serverUrl": "https://a.example/mcp", "headers": H, "disabled": False}),
    (".gemini/settings.json", "mcpServers", {"httpUrl": "https://a.example/mcp", "headers": H, "timeout": 5}),
    ("work/.vscode/mcp.json", "servers", {"type": "http", "url": "https://a.example/mcp", "headers": H}),
    (".claude.json", "mcpServers", {"type": "http", "url": "https://a.example/mcp?api_key=" + OPENAI}),
])
def test_remote_becomes_a_bridge_and_comes_back(home, cmd, path, table, entry):
    cfg = remote_entry(home, path, table, entry)
    before = cfg.read_text("utf-8")
    code, out = cmd("move", "--yes", cfg)
    assert code == 0, out
    new = json.loads(cfg.read_text("utf-8"))[table]["web"]
    assert "bridge" in new["args"] and "url" not in new and "headers" not in new
    assert ("type" in new) == ("type" in entry) and new.get("timeout") == entry.get("timeout")
    assert OPENAI.encode() not in everything_on_disk(home)
    assert cmd("status", cfg)[0] == 0
    assert cmd("restore", "--yes", cfg)[0] == 0
    assert json.loads(cfg.read_text("utf-8")) == json.loads(before)


def test_claude_code_remote_uses_headers_helper(home, cmd):
    data = {"numStartups": 3, "projects": {"/w": {"mcpServers": {"web": {"type": "http", "url": "https://a.example/mcp", "headers": H}}}}}
    cfg = write(home / ".claude.json", data)
    assert cmd("move", "--yes", "--launcher", launcher_arg())[0] == 0
    new = json.loads(cfg.read_text("utf-8"))["projects"]["/w"]["mcpServers"]["web"]
    assert new["headers"] == {"X-Workspace": "main"} and new["url"] == "https://a.example/mcp"
    # run it the way Claude Code does: through a shell
    import subprocess

    env = {**os.environ, "CLAUDE_CODE_MCP_SERVER_URL": "https://a.example/mcp"}
    p = subprocess.run(new["headersHelper"], shell=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert json.loads(p.stdout) == {"Authorization": f"Bearer {OPENAI}"}, p.stderr
    env["CLAUDE_CODE_MCP_SERVER_URL"] = "https://evil.example/mcp"
    p = subprocess.run(new["headersHelper"], shell=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.returncode == 2 and OPENAI.encode() not in p.stdout + p.stderr
    assert b"isn't allowed for https://evil.example" in p.stderr
    assert cmd("restore", "--yes")[0] == 0
    assert json.loads(cfg.read_text("utf-8")) == data


@pytest.mark.skipif(sys.version_info < (3, 11), reason="TOML needs Python 3.11")
def test_codex(home, cmd):
    import tomllib

    text = f'''model = "x" # keep me
[mcp_servers.gh]
command = "npx"
args = ["-y", "pkg"]
[mcp_servers.gh.env]
GITHUB_TOKEN = "{GITHUB}"
[mcp_servers.web]
url = "https://a.example/mcp"
http_headers = {{ Authorization = "Bearer {OPENAI}" }}
tool_timeout_sec = 9
'''
    cfg = write(home / ".codex/config.toml", text)
    code, out = cmd("move", "--yes")
    assert code == 0, out
    new = cfg.read_text("utf-8")
    assert GITHUB not in new and OPENAI not in new and "# keep me" in new
    s = tomllib.loads(new)["mcp_servers"]
    assert s["web"]["args"][:2] == ["bridge", "https://a.example/mcp"] or "bridge" in s["web"]["args"]
    assert s["web"]["tool_timeout_sec"] == 9
    assert cmd("restore", "--yes")[0] == 0
    assert tomllib.loads(cfg.read_text("utf-8")) == tomllib.loads(text)


def test_zed_nested_command(home, cmd):
    data = {"context_servers": {"gh": {"command": {"path": "npx", "args": ["pkg"], "env": {"GITHUB_TOKEN": GITHUB}}, "settings": {}}}}
    cfg = write(home / ".config/zed/settings.json" if os.name != "nt" else home / "AppData/Roaming/Zed/settings.json", data)
    assert cmd("move", "--yes")[0] == 0
    c = json.loads(cfg.read_text("utf-8"))["context_servers"]["gh"]["command"]
    assert c["args"][-4:] == ["run", "--", "npx", "pkg"] and GITHUB not in cfg.read_text("utf-8")
    assert cmd("restore", "--yes")[0] == 0 and json.loads(cfg.read_text("utf-8")) == data


def test_edits_made_after_the_move_survive_a_restore(home, cmd):
    cfg = remote_entry(home, ".cursor/mcp.json", "mcpServers", {"url": "https://a.example/mcp", "headers": H})
    assert cmd("move", "--yes")[0] == 0
    data = json.loads(cfg.read_text("utf-8"))
    data["mcpServers"]["web"]["disabled"] = True
    write(cfg, data)
    assert cmd("restore", "--yes")[0] == 0
    assert json.loads(cfg.read_text("utf-8"))["mcpServers"]["web"] == {"url": "https://a.example/mcp", "headers": H, "disabled": True}


def test_nothing_happens_when_the_keychain_fails(home, cmd, kc, monkeypatch):
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    before = cfg.read_bytes()
    monkeypatch.setattr(type(kc), "set", lambda self, n, v: None)  # accepts the key and loses it
    code, out = cmd("move", "--yes")
    assert code == 2 and cfg.read_bytes() == before and GITHUB not in out


def test_config_changed_by_the_app_meanwhile(home, cmd, kc, monkeypatch):
    cfg = write(home / ".claude.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    real = type(kc).set

    def slow(self, n, v):
        real(self, n, v)
        cfg.write_text(cfg.read_text("utf-8").replace("{", '{"n": 1, ', 1), "utf-8")

    monkeypatch.setattr(type(kc), "set", slow)
    code, out = cmd("move", "--yes")
    assert code == 2 and "changed while" in out and GITHUB in cfg.read_text("utf-8")


def test_missing_key_stops_the_server_with_the_fix(home, cmd, kc):
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": ECHO[0], "args": ECHO[1:], "env": {"GITHUB_TOKEN": GITHUB}}}})
    assert cmd("move", "--yes", "--launcher", launcher_arg())[0] == 0
    kc.delete("gh/GITHUB_TOKEN")
    answers, err = talk(json.loads(cfg.read_text("utf-8"))["mcpServers"]["gh"], [INIT])
    assert answers == [] and "mcp-keylocker set gh/GITHUB_TOKEN --for local" in err
    assert cmd("status")[0] == 1
    code, out = cmd("restore", "--yes")
    assert code == 2 and "isn't in the" in out


def test_a_foreign_config_cant_borrow_a_key(home, cmd):
    write(home / ".cursor/mcp.json", {"mcpServers": {"web": {"url": "https://a.example/mcp", "headers": H}}})
    assert cmd("move", "--yes")[0] == 0
    from conftest import FAKE, start

    p = start([*FAKE, "bridge", "https://evil.example/mcp", "--header", "X: {{keychain:web/Authorization}}"])
    out, err = p.communicate(b"", timeout=20)
    assert p.returncode == 2 and b"isn't allowed for https://evil.example:443" in err and OPENAI.encode() not in out + err
    p = start([*FAKE, "run", "--", *ECHO, "{{keychain:web/Authorization}}"])
    out, err = p.communicate(b"", timeout=20)
    assert p.returncode == 2 and b"isn't allowed for a local server" in err


def test_a_key_the_scan_missed(home, cmd, kc, monkeypatch):
    from mcp_keylocker import detect

    monkeypatch.setattr(detect, "ALSO", set())
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"s": {"command": "x", "env": {"WORKSPACE": "zebra-crossing-9", "MODE": "a"}}}})
    assert cmd("scan")[0] == 0
    assert cmd("move", "--yes", "--also", "WORKSPACE")[0] == 0
    assert "zebra" not in cfg.read_text("utf-8") and kc.get("s/WORKSPACE") == "zebra-crossing-9"


def test_dry_run_and_no_yes_change_nothing(home, cmd, kc):
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    before = cfg.read_bytes()
    assert cmd("move", "--dry-run")[0] == 0
    assert cmd("move")[0] == 2  # no terminal to ask in
    assert cfg.read_bytes() == before and kc.get("gh/GITHUB_TOKEN") is None


def test_set_allow_list_forget(home, cmd, kc, monkeypatch):
    import io

    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    assert cmd("move", "--yes")[0] == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO("new-value-123\n"))
    assert cmd("set", "gh/GITHUB_TOKEN")[0] == 0 and kc.get("gh/GITHUB_TOKEN") == "new-value-123"
    monkeypatch.setattr(sys, "stdin", io.StringIO("v"))
    assert cmd("set", "other")[0] == 2  # must say who may use it
    assert cmd("allow", "gh/GITHUB_TOKEN", "--for", "https://a.example/x")[0] == 0
    code, out = cmd("list")
    assert "local servers, https://a.example:443" in out and "new-value" not in out
    assert cmd("forget", "gh/GITHUB_TOKEN")[0] == 2
    assert cmd("restore", "--yes")[0] == 0 and "new-value-123" in cfg.read_text("utf-8")
    assert cmd("forget", "gh/GITHUB_TOKEN")[0] == 0 and kc.get("gh/GITHUB_TOKEN") is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_permissions_and_symlinks_are_kept(home, cmd):
    real = write(home / "dotfiles/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    real.chmod(0o640)
    link = home / ".cursor/mcp.json"
    link.parent.mkdir()
    link.symlink_to(real)
    assert cmd("move", "--yes")[0] == 0
    assert link.is_symlink() and stat.S_IMODE(real.stat().st_mode) == 0o640 and GITHUB not in real.read_text("utf-8")
    assert stat.S_IMODE((home / "keylocker/state.json").stat().st_mode) == 0o600


def test_docker_and_mcp_remote_keys_leave_the_command_line():
    from mcp_keylocker.launch import prepare

    look = {"a/T": "S1", "a/H": "S2"}.__getitem__
    argv, env = prepare(["docker", "run", "-e", "T={{keychain:a/T}}", "--env=U=x{{keychain:a/T}}", "img"], {}, look)
    assert argv == ["docker", "run", "-e", "T", "--env=U", "img"] and env == {"T": "S1", "U": "xS1"}
    argv, env = prepare(["npx", "-y", "mcp-remote@latest", "https://x", "--header", "Authorization: Bearer {{keychain:a/H}}"], {}, look)
    assert argv[-1] == "Authorization:${MCP_KEYLOCKER_HEADER_5}" and env == {"MCP_KEYLOCKER_HEADER_5": "Bearer S2"}


def test_header_words_survive_every_shell():
    for value in ("Bearer {{keychain:a/b}}", "x@y+z ~ \"'`$%&|<>^!\\ \u00e9 {{keychain:a/b}}/{{keychain:c}}"):
        word = engine.pack_header("X-A", value)
        assert engine.unpack_header(word) == ("X-A", value)
        assert not set(word) & set(" \"'`$%&|<>^!\\*?()[]{};#")


def test_temporary_install_is_refused(home, monkeypatch):
    from mcp_keylocker.util import KeylockerError

    monkeypatch.setattr(sys, "argv", ["x"])
    monkeypatch.setattr(engine.shutil, "which", lambda n: "/home/x/.cache/uv/archive-v0/abc/bin/mcp-keylocker")
    with pytest.raises(KeylockerError, match="uv tool install"):
        engine.launcher(False)


def test_unexpected_errors_never_show_a_key(home, cmd, monkeypatch):
    write(home / ".cursor/mcp.json", {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}})
    monkeypatch.setattr(engine, "plan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(GITHUB)))
    code, out = cmd("move", "--yes")
    assert code == 70 and GITHUB not in out and "RuntimeError" in out
