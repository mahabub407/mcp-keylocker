"""The command line."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__, copies, detect, engine, refs
from .config import ConfigFile, find
from .keychain import keychain, store_checked
from .state import RUN, State, origin
from .util import KeylockerError, mask


def say(text: str = "") -> None:
    print(text)


def _configs(paths: List[str]) -> List[Tuple[str, ConfigFile]]:
    if paths:
        return [(str(p), ConfigFile(Path(p))) for p in paths]
    found, problems = find()
    for p in problems:
        print(f"[unreadable] {p}", file=sys.stderr)
    return found


def _yes(question: str, assume: bool) -> bool:
    if assume:
        return True
    if not sys.stdin.isatty():
        raise KeylockerError("This needs a yes. Run it in a terminal, or add --yes.")
    return input(question + " [y/N] ").strip().lower() in ("y", "yes")


def _title(s) -> str:
    return s.name + (f" (project {s.where})" if s.where else "")


# ------------------------------------------------------------- scan, status --


def cmd_scan(a) -> int:
    rows, total = [], 0
    for label, cfg in _configs(a.config):
        for s in cfg.servers():
            for f in engine.find_keys(s):
                total += 1
                rows.append({"app": label, "config": str(cfg.path), "server": s.name, "project": s.where or None,
                             "where": f.spot, "key": mask(f.secret), "on_command_line": f.shown_in_ps})
    if a.json:
        say(json.dumps({"keys": rows}, indent=2))
    else:
        last = None
        for r in rows:
            if r["config"] != last:
                say(f"{r['app']}: {r['config']}" if r["app"] != r["config"] else r["config"])
                last = r["config"]
            say(f"  {r['server']}" + (f" (project {r['project']})" if r["project"] else "") + f": {r['where']}  {r['key']}")
        say(f"{total} key{'s' * (total != 1)} in plain text." + (" Move them with: mcp-keylocker move" if total else ""))
    return 1 if total else 0


def cmd_status(a) -> int:
    state, bad = State(), 0
    for label, cfg in _configs(a.config):
        say(f"{label}: {cfg.path}" if label != str(cfg.path) else label)
        for s in cfg.servers():
            plain, names = engine.find_keys(s), engine.names_used(s)
            problems = [f"{len(plain)} key{'s' * (len(plain) != 1)} in plain text"] if plain else []
            url = _entry_url(s)
            for n in names:
                if keychain().get(n) is None:
                    problems.append(f"'{n}' isn't in the {keychain().label}")
                else:
                    try:
                        state.check(n, origin(url) if url else RUN)
                    except KeylockerError as e:
                        problems.append(str(e))
            bad += bool(problems)
            word = "problem" if names and problems else "plain text" if problems else "in keychain" if names else "no keys"
            say(f"  [{word}] {_title(s)}" + "".join(f"\n      {p}" for p in problems))
    return 1 if bad else 0


def _entry_url(s) -> Optional[str]:
    if s.url_key:
        return engine._bare_url(s.raw[s.url_key])
    argv, _ = engine.get_launch(s.raw)
    if "bridge" in argv[:-1] and engine._ours(argv[: argv.index("bridge")] or [""]):
        return engine._bare_url(refs.REF.sub("x", argv[argv.index("bridge") + 1]))
    return None


# --------------------------------------------------------------------- move --


def cmd_move(a) -> int:
    kc = keychain()
    detect.ALSO.update(a.also)
    names = engine.Names()
    work, problems = [], 0
    for _label, cfg in _configs(a.config):
        launch = engine.launcher(cfg.is_project, a.launcher)
        moves = []
        for s in cfg.servers():
            if a.server and s.name not in a.server:
                continue
            try:
                m = engine.plan(cfg, s, names, launch, a.bridge)
            except KeylockerError as e:
                say(f"[skipped] {_title(s)}: {e}")
                problems += 1
                continue
            if m:
                moves.append(m)
        if moves:
            work.append((cfg, moves))
    if not work:
        say("No keys to move." if not problems else "Nothing was moved.")
        return 1 if problems else 0
    for cfg, moves in work:
        say(str(cfg.path))
        for m in moves:
            say(f"  {_title(m.server)}: {m.how}")
            for f in m.found:
                say(f"    {f.spot}  {mask(f.secret)}  ->  {names.chosen[f.secret]}")
                if f.shown_in_ps:
                    say("      This server takes the key as an argument, so other programs can still see it while the server runs.")
    if a.dry_run:
        say("Nothing was changed (--dry-run).")
        return 0
    if not _yes(f"Move these into the {kc.label}?", a.yes):
        say("Nothing was changed.")
        return 1

    state, moved = State(), {}
    for cfg, moves in work:
        text = cfg.with_changes([(m.server, m.new) for m in moves])
        keys = {n: v for m in moves for n, v in m.keys.items()}
        text, elsewhere = _scrub_comments(cfg, text, keys)
        for m in moves:
            for name, secret in m.keys.items():
                store_checked(name, secret)
                state.allow(name, m.use)
            state.remember(cfg.path, list(m.server.path), m.original, m.new)
        state.save(list(keys.values()))
        cfg.write(text)
        moved.update(keys)
        say(f"[moved] {len(keys)} key{'s' * (len(keys) != 1)} out of {cfg.path}")
        for n in elsewhere:
            say(f"  '{n}' is also somewhere else in this file, outside the servers that were moved.")
    left = _report_copies(moved, [c.path for c, _ in work], [], None)
    say()
    say("Restart the apps that use these configs." + (" Then clean the copies with: mcp-keylocker copies --clean" if left else ""))
    return 1 if problems else 0


def _scrub_comments(cfg: ConfigFile, text: str, keys: Dict[str, str]) -> Tuple[str, List[str]]:
    """Swap keys inside comments too, and name any that remain elsewhere in the file."""
    s = copies.Searcher(keys)
    out, pos = [], 0
    for start, end in cfg.comment_spans(text):
        out += [text[pos:start], s.replace(text[start:end].encode()).decode()]
        pos = end
    text = "".join(out + [text[pos:]])
    return text, sorted(s.count(text.encode()))


# ------------------------------------------------------------------- copies --


def _known_secrets(state: State) -> Dict[str, str]:
    out = {}
    for name in state.keys:
        value = keychain().get(name)
        if value:
            out[name] = value
    return out


def _report_copies(secrets: Dict[str, str], configs: List[Path], extra: List[Path], cleaner) -> int:
    searcher = copies.Searcher(secrets)
    short = [n for n, v in secrets.items() if len(v) < copies.MIN_LENGTH]
    found, unread = copies.look(searcher, copies.places(configs, extra))
    left, dirty_git = 0, set()
    if found:
        say()
        say("Plain text copies of these keys are also in:")
    for c in found:
        what = ", ".join(f"{n}" + (f" x{k}" if k > 1 else "") for n, k in sorted(c.names.items()))
        action = c.place.advice
        if cleaner and c.place.clean:
            problem = copies.clean(searcher, c)
            action = f"not cleaned: {problem}" if problem else "cleaned"
        left += action != "cleaned"
        say(f"  {c.place.path}\n    {c.place.kind}: {what}" + (f" ({action})" if action else ""))
    for p in dict.fromkeys(configs):
        for n, k in sorted(copies.git_history(searcher, p).items()):
            say(f"  {p}\n    git history: {n} is in {k} commit{'s' * (k != 1)}. Cleaning can't undo that. Get a new key and store it with: mcp-keylocker set {n}")
            dirty_git.add(n)
    for u in unread:
        say(f"  not searched: {u}")
    for n in short:
        say(f"  not searched: '{n}' is too short to look for without false alarms.")
    if not found and not dirty_git:
        say("No other plain text copies were found in the places this tool looks.")
    elif found and cleaner is not None:
        say("A key that sat in a log, a chat history or git may have been seen. Replacing it is safer than cleaning alone.")
    return left


def cmd_copies(a) -> int:
    state = State()
    secrets = _known_secrets(state)
    if not secrets:
        say("No keys have been moved yet.")
        return 0
    configs = [Path(p) for p in {m["config"] for m in state.data["moves"]}]
    if a.clean and not _yes("Replace the keys in backups, logs and histories with a marker? This can't be undone.", a.yes):
        return 1
    return 1 if _report_copies(secrets, configs, [Path(p) for p in a.extra], a.clean or None) else 0


# ------------------------------------------------------------------ restore --


def cmd_restore(a) -> int:
    state, done = State(), 0
    todo = []
    for _label, cfg in _configs(a.config):
        changes = []
        for s in cfg.servers():
            if (a.server and s.name not in a.server) or not engine.uses_us(s):
                continue
            changes.append((s, engine.undo(s, state, cfg.path)))
        if changes:
            todo.append((cfg, changes))
            say(str(cfg.path) + ": " + ", ".join(_title(s) for s, _ in changes))
    if not todo:
        say("No server here uses a key from the keychain.")
        return 0
    if not _yes("Write these keys back into the configs in plain text?", a.yes):
        return 1
    for cfg, changes in todo:
        cfg.write(cfg.with_changes(changes))
        for s, _ in changes:
            state.forget(cfg.path, list(s.path))
            done += 1
        state.save()
    say(f"[restored] {done} server{'s' * (done != 1)}. The keys are also still in the {keychain().label}; 'mcp-keylocker forget NAME' removes one.")
    return 0


# --------------------------------------------------------------------- keys --


def _use(text: str) -> str:
    return RUN if text == "local" else origin(text)


def cmd_set(a) -> int:
    if not refs.REF.fullmatch(refs.ref(a.name)):
        raise KeylockerError("A key's name can use letters, digits, '.', '_', '-' and '/'.")
    state = State()
    known = state.keys.get(a.name, {}).get("uses")
    if not a.for_ and not known:
        raise KeylockerError("Say who may use this key: --for local (a server on this computer) or --for https://its.address")
    if sys.stdin.isatty():
        value = getpass.getpass(f"Value for {a.name} (hidden): ")
    else:
        value = sys.stdin.read().rstrip("\r\n")
    if not value:
        raise KeylockerError("No value given.")
    for f in a.for_ or []:
        state.allow(a.name, _use(f))
    store_checked(a.name, value)
    state.save([value])
    say(f"Stored '{a.name}' in the {keychain().label}. Restart the apps that use it.")
    return 0


def cmd_allow(a) -> int:
    state = State()
    state.allow(a.name, _use(a.for_))
    state.save()
    say(f"'{a.name}' may now be used for {'servers on this computer' if a.for_ == 'local' else _use(a.for_)}.")
    return 0


def cmd_list(a) -> int:
    state = State()
    for name, k in sorted(state.keys.items()):
        there = "" if keychain().get(name) is not None else "  (missing from the keychain)"
        say(f"{name}  for {', '.join('local servers' if u == RUN else u for u in k['uses'])}{there}")
    if not state.keys:
        say("No keys stored.")
    return 0


def cmd_forget(a) -> int:
    state = State()
    used = [f"{_title(s)} in {cfg.path}" for _l, cfg in _configs([]) for s in cfg.servers() if a.name in engine.names_used(s)]
    used += [m["config"] for m in state.data["moves"] if a.name in refs.names_in_all(m["original"]) and os.path.exists(m["config"])
             and not any(m["config"] in os.path.realpath(u.split(" in ", 1)[-1]) for u in used)]
    if used and not a.force:
        raise KeylockerError(f"'{a.name}' is still used by {'; '.join(used)}. Put those back with 'restore' first, or add --force.")
    gone = keychain().delete(a.name)
    state.keys.pop(a.name, None)
    state.save()
    say(f"Removed '{a.name}'." if gone else f"'{a.name}' wasn't in the {keychain().label}.")
    return 0


# --------------------------------------------------------------- the parser --


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mcp-keylocker", description="Move MCP API keys out of plain text configs and into the computer's keychain.")
    p.add_argument("--version", action="version", version=f"mcp-keylocker {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    def add(name: str, fn, help_: str, config: bool = False):
        s = sub.add_parser(name, help=help_, description=help_)
        s.set_defaults(fn=fn)
        if config:
            s.add_argument("config", nargs="*", help="config files (default: every one found on this computer)")
        return s

    s = add("scan", cmd_scan, "List keys that sit in plain text. Exits 1 if there are any.", True)
    s.add_argument("--json", action="store_true")
    s = add("move", cmd_move, "Move keys into the keychain and point the configs at them.", True)
    s.add_argument("-s", "--server", action="append", help="only this server (repeat for more)")
    s.add_argument("--also", action="append", default=[], metavar="NAME", help="treat this env variable or header as a key too, if scan missed it")
    s.add_argument("--dry-run", action="store_true", help="show what would change")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask")
    s.add_argument("--bridge", action="store_true", help="use the bridge in Claude Code configs too, for a .mcp.json that other apps read")
    s.add_argument("--launcher", help="how configs should start this tool (default: its full path, or its bare name in project configs)")
    s = add("status", cmd_status, "Show each server, and check that its keys are there. Exits 1 on a problem.", True)
    s = add("copies", cmd_copies, "Find other plain text copies of the moved keys. Exits 1 if any are left.")
    s.add_argument("--clean", action="store_true", help="replace them with a marker in backups, logs and histories")
    s.add_argument("--in", dest="extra", action="append", default=[], metavar="PATH", help="also search this folder or file")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask")
    s = add("restore", cmd_restore, "Put the configs back as they were, keys included.", True)
    s.add_argument("-s", "--server", action="append", help="only this server (repeat for more)")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask")
    s = add("set", cmd_set, "Store or replace a key. Asks for it, or reads it from standard input.")
    s.add_argument("name")
    s.add_argument("--for", dest="for_", action="append", metavar="WHO", help="'local', or the address of the remote server that may get it")
    s = add("allow", cmd_allow, "Let one more place use a key.")
    s.add_argument("name")
    s.add_argument("--for", dest="for_", required=True, metavar="WHO")
    add("list", cmd_list, "List stored keys and who may use them. Never shows a value.")
    s = add("forget", cmd_forget, "Remove a key from the keychain.")
    s.add_argument("name")
    s.add_argument("--force", action="store_true")
    s = add("run", None, "Used inside configs: start a local server with its keys. run -- COMMAND ARGS")
    s = add("bridge", None, "Used inside configs: connect an app to a remote server with its key.")
    s.add_argument("url")
    s.add_argument("--header", action="append", default=[])
    s.add_argument("--sse", action="store_true", help="the server uses the old HTTP+SSE transport")
    s = add("headers", None, "Used inside configs: print headers for Claude Code's headersHelper.")
    s.add_argument("word", nargs="+", metavar="Name=value")
    s.add_argument("--url", default="")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    try:
        if argv[:1] == ["run"] and argv[1:2] not in (["-h"], ["--help"]):
            from .launch import run

            return run(argv[2:] if argv[1:2] == ["--"] else argv[1:])
        p = parser()
        a: Any = p.parse_args(argv)
        if not a.cmd:
            p.print_help()
            return 2
        if a.cmd == "bridge":
            from .bridge import main as bridge

            return bridge(a.url, a.header, a.sse)
        if a.cmd == "headers":
            from .launch import headers

            return headers(a.word, a.url)
        return a.fn(a)
    except KeylockerError as e:
        print(f"mcp-keylocker: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except Exception as e:  # a traceback could show a key, so only the kind of error is printed
        tb = e.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        spot = f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}" if tb else "?"
        print(f"mcp-keylocker: unexpected {type(e).__name__} at {spot}. Please report this.", file=sys.stderr)
        return 70


if __name__ == "__main__":
    raise SystemExit(main())
