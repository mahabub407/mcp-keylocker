"""What the tool remembers: which key may be used where, and how entries looked before.

No key is ever written here. Entries are kept with references in place of keys.
"""

from __future__ import annotations

import datetime
import json
import os
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import KeylockerError, assert_no_secret, atomic_write, data_dir

RUN = "run"  # this key may be handed to local servers


def origin(url: str) -> str:
    """scheme://host:port of a URL, the part that decides who receives a key."""
    p = urllib.parse.urlsplit(url)
    try:
        port = p.port
    except ValueError:
        port = None
    if p.scheme not in ("http", "https", "ws", "wss") or not p.hostname:
        raise KeylockerError("That isn't an http(s) address.")
    port = port or {"http": 80, "ws": 80}.get(p.scheme, 443)
    return f"{p.scheme}://{p.hostname.lower()}:{port}"


class State:
    def __init__(self) -> None:
        self.path = data_dir() / "state.json"
        self.data: Dict[str, Any] = {"version": 1, "keys": {}, "moves": []}
        try:
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            raise KeylockerError(f"Can't read {self.path}: {e}") from None

    @property
    def keys(self) -> Dict[str, Dict[str, Any]]:
        return self.data["keys"]

    def allow(self, name: str, use: str) -> None:
        k = self.keys.setdefault(name, {"uses": [], "added": datetime.date.today().isoformat()})
        if use not in k["uses"]:
            k["uses"].append(use)

    def check(self, name: str, use: str) -> None:
        """Refuse to hand a key to a place it wasn't stored for.

        A reference is only a name, so a config someone else wrote could ask
        for your key by name and send it to their own server.
        """
        uses = self.keys.get(name, {}).get("uses", [])
        if use in uses:
            return
        target = "a local server" if use == RUN else use
        flag = "local" if use == RUN else use
        raise KeylockerError(
            f"The key '{name}' isn't allowed for {target}. If you trust this config, run: "
            f"mcp-keylocker allow {name} --for {flag}"
        )

    def remember(self, config: Path, path: List[str], original: Dict[str, Any], moved: Dict[str, Any]) -> None:
        where = os.path.realpath(config)
        self.data["moves"] = [m for m in self.data["moves"] if (m["config"], m["path"]) != (where, path)]
        self.data["moves"].append({"config": where, "path": path, "original": original, "moved": moved})

    def recall(self, config: Path, path: List[str]) -> Optional[Dict[str, Any]]:
        where = os.path.realpath(config)
        return next((m for m in self.data["moves"] if (m["config"], m["path"]) == (where, path)), None)

    def forget(self, config: Path, path: List[str]) -> None:
        where = os.path.realpath(config)
        self.data["moves"] = [m for m in self.data["moves"] if (m["config"], m["path"]) != (where, path)]

    def save(self, secrets: List[str] = ()) -> None:  # type: ignore[assignment]
        raw = (json.dumps(self.data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        assert_no_secret(raw, secrets, "the tool's own notes")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(self.path, raw)
