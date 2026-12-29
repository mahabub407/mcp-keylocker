"""Plan and carry out a move, and undo one."""

from __future__ import annotations

import copy
import os
import re
import shlex
import shutil
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import detect, refs
from .config import ConfigFile, Server, get_launch, set_launch
from .keychain import keychain, store_checked
from .state import RUN, State, origin
from .util import IS_WINDOWS, KeylockerError, mask

COMMAND = "mcp-keylocker"


@dataclass
class Found:
    """One key in one entry."""

    server: Server
    spot: str  # "env GITHUB_TOKEN", "header Authorization", ...
    hit: detect.Hit
    shown_in_ps: bool = False  # the server only takes it on its command line

    @property
    def secret(self) -> str:
        return self.hit.secret


@dataclass
class Move:
    server: Server
    new: Dict[str, Any]
    original: Dict[str, Any]  # with references in place of keys
    keys: Dict[str, str]  # name -> secret
    use: str
    how: str
    found: List[Found] = field(default_factory=list)


# --------------------------------------------------------------- looking --


def find_keys(server: Server) -> List[Found]:
    raw, out = server.raw, []
    if server.url_key:
        url = raw[server.url_key]
        for hit in iter(lambda: detect.in_url(url), None):
            out.append(Found(server, f"{server.url_key} ({hit.label})", hit))
            url = hit.template(refs.ref("found/already"))
        for block in ("headers", "http_headers"):
            for name, value in (raw.get(block) or {}).items() if isinstance(raw.get(block), dict) else ():
                hit = detect.in_header(name, value) if isinstance(value, str) else None
                if hit:
                    out.append(Found(server, f"header {name}", hit))
        return out
    argv, env = get_launch(raw)
    if not argv[0]:
        return out
    for name, value in env.items():
        hit = detect.in_env(name, value) if isinstance(value, str) else None
        if hit:
            out.append(Found(server, f"env {name}", hit))
    args = argv[1:]
    for i in range(len(args)):
        for hit in iter(lambda: detect.in_arg(args, i), None):
            out.append(Found(server, f"argument {i + 1} ({hit.label})", hit, _stays_visible(argv, i + 1)))
            args[i] = hit.template(refs.ref("found/already"))
    return out


def _stays_visible(argv: List[str], i: int) -> bool:
    """run() can keep a key off the command line for docker -e and mcp-remote --header."""
    return not (is_docker_env(argv, i) or is_mcp_remote_header(argv, i))


def _base(cmd: str) -> str:
    name = cmd.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.rsplit(".", 1)[0] if name.endswith((".exe", ".cmd", ".bat")) else name


def is_docker_env(argv: List[str], i: int) -> bool:
    a = argv[i]
    return _base(argv[0]) in ("docker", "podman") and "=" in a and (
        argv[i - 1] in ("-e", "--env") or a.startswith("--env=")
    )


def is_mcp_remote_header(argv: List[str], i: int) -> bool:
    return argv[i - 1] == "--header" and any(
        a == "mcp-remote" or a.startswith("mcp-remote@") for a in argv[:i]
    )


# --------------------------------------------------------------- launcher --


def launcher(project: bool, override: Optional[str] = None) -> List[str]:
    """How a config should start this tool.

    Desktop apps don't see the shell's PATH, so configs in the user's own
    folders get the full path. Project configs are shared, so they get the
    bare command name.
    """
    if override:
        if not IS_WINDOWS:
            return shlex.split(override)
        return [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in shlex.split(override, posix=False)]
    if project:
        return [COMMAND]
    found = shutil.which(COMMAND)
    argv0 = Path(sys.argv[0])
    if argv0.name.lower() in (COMMAND, COMMAND + ".exe") and argv0.is_file():
        found = str(argv0)
    path = os.path.abspath(found) if found else ""
    slashed = path.replace("\\", "/")
    if any(part in slashed for part in ("/archive-v", "/builds-v", "/environments-v", "/pipx/.cache/", "/.cache/pipx/")):
        raise KeylockerError(
            "This copy of mcp-keylocker is a temporary one (uvx or pipx run), and your configs would stop working "
            "when it's cleaned up. Install it first: uv tool install mcp-keylocker"
        )
    if path:
        return [path]
    return [sys.executable, "-m", "mcp_keylocker"]


# --------------------------------------------------------------- planning --


class Names:
    """Picks a name for each key. One value gets one name, and a taken name is never overwritten."""

    def __init__(self) -> None:
        self.kc = keychain()
        self.chosen: Dict[str, str] = {}  # secret -> name

    def pick(self, server: str, label: str, secret: str) -> str:
        if secret in self.chosen:
            return self.chosen[secret]
        base = f"{refs.clean_name(server)}/{refs.clean_name(label)}"
        taken = set(self.chosen.values())
        n, name = 1, base
        while name in taken or self.kc.get(name) not in (None, secret):
            n += 1
            name = f"{base}-{n}"
        self.chosen[secret] = name
        return name


def plan(cfg: ConfigFile, server: Server, names: Names, launch: List[str], force_bridge: bool = False) -> Optional[Move]:
    found = find_keys(server)
    if not found:
        return None
    raw = server.raw
    keys: Dict[str, str] = {}

    def swap(hit: detect.Hit) -> str:
        name = names.pick(server.name, hit.label, hit.secret)
        keys[name] = hit.secret
        return hit.template(refs.ref(name))

    def redact(value: Any) -> Any:
        """The same value with every key in it swapped. One pass, longest key first."""
        by_secret = {secret: refs.ref(name) for name, secret in keys.items()}
        pattern = re.compile("|".join(re.escape(x) for x in sorted(by_secret, key=len, reverse=True)))

        def walk(v: Any) -> Any:
            if isinstance(v, str):
                return pattern.sub(lambda m: by_secret[m.group(0)], v)
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            return [walk(x) for x in v] if isinstance(v, list) else v

        return walk(value)

    if server.url_key:
        url, headers = _remote_parts(server, swap)
        native = cfg.is_claude_code and not force_bridge and not refs.names_in(url)
        if native:
            plain = {k: v for k, v in headers.items() if not refs.names_in(v)}
            secret = {k: v for k, v in headers.items() if refs.names_in(v)}
            new = {k: copy.deepcopy(v) for k, v in raw.items() if k != "headers"}
            if raw.get("headersHelper"):
                raise KeylockerError(f"'{server.name}' already has a headersHelper, so its key was left alone.")
            if plain:
                new["headers"] = plain
            new["headersHelper"] = shell_join(launch + ["headers"] + [pack_header(k, v) for k, v in secret.items()])
            how = "Claude Code asks for the header when it connects"
        else:
            if raw.get("type") == "ws" or url.startswith(("ws://", "wss://")):
                raise KeylockerError(f"'{server.name}' uses a WebSocket, which can't be bridged. Its key was left alone.")
            gone = {"type", "transport", "headers", "http_headers", "headersHelper", server.url_key}
            args = ["bridge", url]
            for k, v in headers.items():
                args += ["--header", f"{k}: {v}"]
            if str(raw.get("type") or raw.get("transport") or "").lower() == "sse":
                args.append("--sse")
            new = {}
            if "type" in raw or cfg.path.name in ("mcp.json", ".mcp.json") and server.table[-1] == "servers":
                new["type"] = "stdio"
            new.update({"command": launch[0], "args": launch[1:] + args})
            new.update({k: copy.deepcopy(v) for k, v in raw.items() if k not in gone})
            how = "a local bridge adds the header"
        use = origin(_bare_url(raw[server.url_key]))
    else:
        argv, env = get_launch(raw)
        new_env = dict(env)
        args = argv[1:]
        for name, value in env.items():
            hit = detect.in_env(name, value) if isinstance(value, str) else None
            if hit:
                new_env[name] = swap(hit)
        for i in range(len(args)):
            for hit in iter(lambda: detect.in_arg(args, i), None):
                args[i] = swap(hit)
        new_env, args = _keep_refs(new_env, redact), _keep_refs(args, redact)
        wrapped = argv[:1] + args
        if unwrap(argv) is None:
            wrapped = launch + ["run", "--"] + wrapped
        new = set_launch(raw, wrapped, new_env)
        how, use = "filled in when the server starts", RUN
    return Move(server, new, redact(raw), keys, use, how, found)


def _keep_refs(value: Any, redact) -> Any:
    """redact(), but leave the references already in place untouched."""
    if isinstance(value, str):
        out, pos = [], 0
        for m in refs.REF.finditer(value):
            out += [redact(value[pos:m.start()]), m.group(0)]
            pos = m.end()
        return "".join(out + [redact(value[pos:])])
    if isinstance(value, dict):
        return {k: _keep_refs(v, redact) for k, v in value.items()}
    return [_keep_refs(v, redact) for v in value] if isinstance(value, list) else value


def _bare_url(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc.rsplit("@", 1)[-1], p.path, "", ""))


def _remote_parts(server: Server, swap) -> Tuple[str, Dict[str, str]]:
    raw = server.raw
    url = raw[server.url_key]
    for hit in iter(lambda: detect.in_url(url), None):  # a URL can hold more than one key
        url = swap(hit)
    headers = {}
    for block in ("headers", "http_headers"):
        if isinstance(raw.get(block), dict):
            for name, value in raw[block].items():
                hit = detect.in_header(name, value) if isinstance(value, str) else None
                headers[name] = swap(hit) if hit else str(value)
    return url, headers


def pack_header(name: str, template: str) -> str:
    """A header as one word that needs no quoting in sh, cmd or PowerShell.

    A key's name stands between @ signs, a space is +, and anything unusual is ~XX.
    """
    def enc(text: str) -> str:
        return "".join(
            c if c.isascii() and (c.isalnum() or c in "._/-:") else "+" if c == " " else "".join(f"~{b:02X}" for b in c.encode())
            for c in text
        )

    out, pos = [], 0
    for m in refs.REF.finditer(template):
        out += [enc(template[pos:m.start()]), f"@{m.group(1)}@"]
        pos = m.end()
    return f"{name}=" + "".join(out + [enc(template[pos:])])


def unpack_header(word: str) -> Tuple[str, str]:
    name, eq, body = word.partition("=")
    if not eq or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name):
        raise KeylockerError("A header must look like Name=value.")
    body = body.replace("+", " ")
    body = re.sub(r"@(" + refs.NAME + r")@", lambda m: refs.ref(m.group(1)), body)
    raw = re.sub(rb"~([0-9A-F]{2})", lambda m: bytes([int(m.group(1), 16)]), body.encode("utf-8"))
    return name, raw.decode("utf-8")


def shell_join(argv: List[str]) -> str:
    out = []
    for i, a in enumerate(argv):
        plain = all(c.isalnum() or c in "._/-:=+~@\\" for c in a) if IS_WINDOWS else shlex.quote(a) == a or i > 0
        out.append(a if plain else f'"{a}"' if IS_WINDOWS else shlex.quote(a))
    return " ".join(out)


# ---------------------------------------------------------------- undoing --


def unwrap(argv: List[str]) -> Optional[List[str]]:
    """The original command line inside one of our ``run --`` command lines, or None."""
    for i, a in enumerate(argv[:-2]):
        if a == "run" and argv[i + 1] == "--" and i >= 1 and _ours(argv[:i]):
            return argv[i + 2:]
    return None


def _ours(launch: List[str]) -> bool:
    return _base(launch[-1]) in (COMMAND, "mcp_keylocker") or any("mcp_keylocker" in a or COMMAND in a for a in launch)


def uses_us(server: Server) -> bool:
    return bool(refs.names_in_all(server.raw)) or (
        isinstance(server.raw.get("headersHelper"), str) and COMMAND.replace("-", "") in server.raw["headersHelper"].replace("-", "").replace("_", "")
    )


def names_used(server: Server) -> List[str]:
    out = refs.names_in_all({k: v for k, v in server.raw.items() if k != "headersHelper"})
    helper = server.raw.get("headersHelper")
    if isinstance(helper, str) and uses_us(server):
        out += [n for n in re.findall(r"@(" + refs.NAME + r")@", helper) if n not in out]
    return out


def undo(server: Server, state: State, config: Path) -> Dict[str, Any]:
    """The entry as it was, with real keys in it."""
    raw = server.raw

    def lookup(name: str) -> str:
        value = keychain().get(name)
        if value is None:
            raise KeylockerError(f"The key '{name}' isn't in the {keychain().label}, so '{server.name}' was left as it is.")
        return value

    note = state.recall(config, list(server.path))
    argv, env = get_launch(raw)
    inner = unwrap(argv)
    if inner is not None:
        new = set_launch(raw, inner, env)
        if note and "args" not in note["original"] and new.get("args") == []:
            new.pop("args")
    elif note:
        new = copy.deepcopy(note["original"])
        for k, v in raw.items():  # keep what was edited since
            if note["moved"].get(k) != v:
                if k in ("command", "args", "headersHelper"):
                    raise KeylockerError(f"'{server.name}' was edited since its key was moved. Put it back by hand, or move it again first.")
                new[k] = v
        for k in list(new):
            if k in note["moved"] and k not in raw and k not in ("command", "args"):
                new.pop(k)
    else:
        raise KeylockerError(f"No record of how '{server.name}' looked before, so it was left as it is.")
    return refs.fill_all(new, lookup)


__all__ = ["Found", "Move", "Names", "find_keys", "launcher", "mask", "plan", "store_checked", "undo"]
