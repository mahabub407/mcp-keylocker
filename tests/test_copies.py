import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from conftest import GITHUB, write

from mcp_keylocker import copies

ENTRY = {"mcpServers": {"gh": {"command": "x", "env": {"GITHUB_TOKEN": GITHUB}}}}


def old(path):
    os.utime(path, (time.time() - 9999,) * 2)
    return path


def test_copies_are_found_and_cleaned(home, cmd):
    write(home / ".claude.json", ENTRY)
    spots = [
        write(home / ".claude.json.backup", ENTRY),
        write(home / ".claude/backups/.claude.json.backup.1790000000000", ENTRY),
        write(home / ".claude/projects/-w/s.jsonl", json.dumps({"out": json.dumps({"t": GITHUB})}) + "\n" + '{"ok": 1}\n'),
        write(home / ".zsh_history", f": 1:0;export T={GITHUB}\n"),
        write(home / ".cursor/mcp.json.before-deepfreeze", ENTRY),
    ]
    for p in spots:
        old(p)
    db = home / ".cursor/state.vscdb"
    db.write_bytes(b"SQLite\0" + GITHUB.encode())
    rc = write(home / ".zshrc", f"export GITHUB_TOKEN={GITHUB}\n")
    other = write(home / "elsewhere/notes.txt", GITHUB)

    code, out = cmd("move", "--yes")
    assert code == 0 and "copies --clean" in out
    for p in [*spots, db, rc]:
        assert str(p) in out
    assert GITHUB not in out and str(other) not in out

    code, out = cmd("copies", "--clean", "--yes", "--in", home / "elsewhere")
    assert code == 1  # the database, .zshrc and the extra folder are only reported
    for p in spots:
        text = p.read_text("utf-8")
        assert GITHUB not in text and "[moved to keychain: gh/GITHUB_TOKEN]" in text
        assert time.time() - p.stat().st_mtime > 5000
    assert json.loads(spots[0].read_text("utf-8"))  # still valid JSON
    assert [json.loads(x) for x in spots[2].read_text("utf-8").splitlines()][1] == {"ok": 1}
    assert GITHUB in rc.read_text("utf-8") and GITHUB.encode() in db.read_bytes() and str(other) in out


def test_a_session_in_use_is_left_alone(home, cmd):
    write(home / ".claude.json", ENTRY)
    live = write(home / ".claude/projects/-w/now.jsonl", GITHUB)
    assert cmd("move", "--yes")[0] == 0
    code, out = cmd("copies", "--clean", "--yes")
    assert code == 1 and "in use" in out and GITHUB in live.read_text("utf-8")


def test_files_that_may_be_in_use_are_only_reported(home, cmd):
    write(home / ".cursor/mcp.json", ENTRY)
    keep = [write(home / p, json.dumps({"key": GITHUB})) for p in (
        ".codex/auth.json", ".claude/settings.json", ".claude/plugins/x/.mcp.json", ".cursor/mcp-work.json", ".gemini/.env")]
    gone = [write(home / p, json.dumps({"key": GITHUB})) for p in (
        ".codex/sessions/2026/r.jsonl", ".cursor/mcp-old.json", ".cursor/mcp.json.bak", ".claude/shell-snapshots/s.sh")]
    for p in keep + gone:
        old(p)
    assert cmd("move", "--yes", home / ".cursor/mcp.json")[0] == 0
    code, out = cmd("copies", "--clean", "--yes")
    assert code == 1
    assert all(GITHUB in p.read_text("utf-8") and str(p) in out for p in keep)
    assert not any(GITHUB in p.read_text("utf-8") for p in gone)


def test_every_spelling_is_found():
    secret = 'p"w\\ü&1+2/3'
    s = copies.Searcher({"n": secret})
    for form in (secret, json.dumps(secret), json.dumps({"a": json.dumps(secret)}), "x?k=p%22w%5C%C3%BC%261%2B2%2F3&y"):
        assert s.count(form.encode("utf-8")) == {"n": 1}, form
    assert copies.Searcher({"n": "short"}).count(b"short") == {}


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_git_history(home, cmd):
    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=home / "work", check=True, stdout=subprocess.DEVNULL)

    cfg = write(home / "work/sub/.mcp.json", ENTRY)
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "one")
    write(cfg, {**ENTRY, "x": 1})
    git("commit", "-qam", "two")
    code, out = cmd("move", "--yes", cfg)
    assert code == 0 and "gh/GITHUB_TOKEN is in 2 commits" in out


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_values_never_reach_a_command_line(home, cmd, monkeypatch):
    seen = []
    real = subprocess.Popen.__init__

    def spy(self, args, *a, **k):
        seen.append(repr(args))
        return real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    test_git_history.__wrapped__(home, cmd) if hasattr(test_git_history, "__wrapped__") else test_git_history(home, cmd)
    assert seen and not any(GITHUB in s for s in seen)
