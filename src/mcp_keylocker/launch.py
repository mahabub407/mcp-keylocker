"""Start a local server with its keys filled in, and print headers for Claude Code."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Callable, Dict, List

from . import refs
from .engine import is_docker_env, is_mcp_remote_header, unpack_header
from .keychain import keychain
from .state import RUN, State, origin
from .util import IS_WINDOWS, KeylockerError


def reader(use: str) -> Callable[[str], str]:
    """A lookup that only hands out keys allowed for this use."""
    state, cache = State(), {}

    def lookup(name: str) -> str:
        if name not in cache:
            kc = keychain()
            value = kc.get(name)
            if value is None:
                flag = "local" if use == RUN else use
                raise KeylockerError(
                    f"The key '{name}' isn't in the {kc.label} on this computer. Add it with: mcp-keylocker set {name} --for {flag}"
                )
            state.check(name, use)
            cache[name] = value
        return cache[name]

    return lookup


def prepare(argv: List[str], env: Dict[str, str], lookup: Callable[[str], str]) -> tuple:
    """(argv, env) with keys filled in, off the command line wherever the server allows it."""
    new_env = {k: refs.fill(v, lookup) if "{{keychain:" in v else v for k, v in env.items()}
    out = list(argv)
    for i, a in enumerate(argv):
        if not refs.names_in(a):
            continue
        if i and is_docker_env(argv, i):
            # docker run -e NAME (no value) takes the value from docker's own environment
            lead = "--env=" if a.startswith("--env=") else ""
            name, _, value = a[len(lead):].partition("=")
            new_env[name] = refs.fill(value, lookup)
            out[i] = lead + name
        elif i and is_mcp_remote_header(argv, i):
            # mcp-remote fills ${NAME} in a header from its environment
            name, _, value = a.partition(":")
            var = f"MCP_KEYLOCKER_HEADER_{i}"
            new_env[var] = refs.fill(value.strip(), lookup)
            out[i] = f"{name}:${{{var}}}"
        else:
            out[i] = refs.fill(a, lookup)
    return out, new_env


def run(argv: List[str]) -> int:
    if not argv:
        raise KeylockerError("Nothing to start. Use: mcp-keylocker run -- COMMAND [ARGS]")
    args, env = prepare(argv, dict(os.environ), reader(RUN))
    exe = shutil.which(args[0], path=env.get("PATH"))
    if not exe:
        raise KeylockerError(f"Can't find the server's command: {argv[0]}")
    sys.stdout.flush()
    if not IS_WINDOWS:
        import signal

        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and exec would pass that on
        os.execvpe(exe, args, env)
    if exe.lower().endswith((".cmd", ".bat")):
        for before, after in zip(argv, args):
            if before != after and any(c in after for c in '"%&|<>^!\r\n'):
                raise KeylockerError("A key in this server's arguments has characters that Windows would run as a command. Pass it in env instead.")
    return _run_windows([exe] + args[1:], env)


def _run_windows(args: List[str], env: Dict[str, str]) -> int:
    """Run the server as a child that Windows ends together with this process."""
    import signal

    job = _kill_with_me()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    proc = subprocess.Popen(args, env=env)
    code = proc.wait()
    del job
    return code


def _kill_with_me():
    import ctypes
    from ctypes import wintypes

    class BASIC(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED(ctypes.Structure):
        _fields_ = [
            ("Basic", BASIC), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    info = EXTENDED()
    info.Basic.LimitFlags = 0x2000 | 0x800  # end the job's processes with its last handle; let one leave if it asks to
    if job and k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        k.AssignProcessToJobObject(job, k.GetCurrentProcess())
    return job


def headers(words: List[str], url: str) -> int:
    """What Claude Code's headersHelper expects: one JSON object on stdout."""
    url = os.environ.get("CLAUDE_CODE_MCP_SERVER_URL") or url
    if not url:
        raise KeylockerError("No server address given. Claude Code passes it by itself; elsewhere add --url.")
    lookup = reader(origin(url))
    out = {}
    for word in words:
        name, template = unpack_header(word)
        value = refs.fill(template, lookup)
        check_header(name, value)
        out[name] = value
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def check_header(name: str, value: str) -> None:
    if any(ord(c) < 32 and c != "\t" or ord(c) == 127 or ord(c) > 255 for c in value):
        raise KeylockerError(f"The value for the {name} header has a line break or another character a header can't hold.")
