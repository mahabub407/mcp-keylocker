"""Read JSON-with-comments and TOML while remembering where every value sits.

That lets the tool change one string inside a config and leave the rest of the
file, comments and spacing included, exactly as it was.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .util import KeylockerError


@dataclass
class Node:
    value: Any
    start: int
    end: int
    members: Dict[str, "Node"] = field(default_factory=dict)  # objects
    items: List["Node"] = field(default_factory=list)  # arrays
    comments: Optional[List[Tuple[int, int]]] = None  # root only


Edit = Tuple[int, int, str]


def apply(text: str, edits: List[Edit]) -> str:
    edits = sorted(edits)
    for a, b in zip(edits, edits[1:]):
        if b[0] < a[1]:
            raise KeylockerError("Internal error: two edits overlap. Nothing was written.")
    out, pos = [], 0
    for s, e, new in edits:
        out += [text[pos:s], new]
        pos = e
    return "".join(out + [text[pos:]])


# ------------------------------------------------------------------- JSONC --


class _Json:
    def __init__(self, text: str):
        self.t, self.i, self.comments = text, 0, []

    def fail(self, why: str):
        line = self.t.count("\n", 0, self.i) + 1
        raise ValueError(f"{why} on line {line}")

    def ws(self) -> None:
        t, n = self.t, len(self.t)
        while self.i < n:
            if t[self.i] in " \t\r\n\ufeff":
                self.i += 1
            elif t.startswith("//", self.i):
                j = t.find("\n", self.i)
                j = n if j < 0 else j
                self.comments.append((self.i, j))
                self.i = j
            elif t.startswith("/*", self.i):
                j = t.find("*/", self.i + 2)
                if j < 0:
                    self.fail("unclosed comment")
                self.comments.append((self.i, j + 2))
                self.i = j + 2
            else:
                return

    _STR = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"')
    _LIT = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null")

    def parse(self) -> Node:
        self.ws()
        if self.i >= len(self.t):
            self.fail("unexpected end")
        c, start = self.t[self.i], self.i
        if c == '"':
            m = self._STR.match(self.t, self.i)
            if not m:
                self.fail("bad string")
            self.i = m.end()
            return Node(json.loads(m.group(0)), start, self.i)
        if c in "{[":
            close = "}" if c == "{" else "]"
            self.i += 1
            node = Node({} if c == "{" else [], start, start)
            while True:
                self.ws()
                if self.t[self.i:self.i + 1] == close:
                    self.i += 1
                    node.end = self.i
                    return node
                if c == "{":
                    if self.t[self.i:self.i + 1] != '"':
                        self.fail("expected a name in quotes")
                    key = self.parse().value
                    self.ws()
                    if self.t[self.i:self.i + 1] != ":":
                        self.fail("expected ':'")
                    self.i += 1
                    if key in node.value:
                        self.fail(f"'{key}' appears twice")
                    child = self.parse()
                    node.value[key], node.members[key] = child.value, child
                else:
                    child = self.parse()
                    node.value.append(child.value)
                    node.items.append(child)
                self.ws()
                nxt = self.t[self.i:self.i + 1]
                if nxt == ",":
                    self.i += 1
                elif nxt != close:
                    self.fail(f"expected ',' or '{close}'")
        m = self._LIT.match(self.t, self.i)
        if not m:
            self.fail("unexpected text")
        self.i = m.end()
        return Node(json.loads(m.group(0)), start, self.i)


def parse_json(text: str) -> Node:
    p = _Json(text)
    try:
        node = p.parse()
        p.ws()
    except RecursionError:
        raise ValueError("nested too deeply") from None
    if p.i != len(text):
        p.fail("unexpected text after the end")
    node.comments = p.comments
    return node


def _indent_at(text: str, pos: int) -> str:
    line = text[text.rfind("\n", 0, pos) + 1:pos]
    return line[: len(line) - len(line.lstrip(" \t"))]


def _indent_unit(text: str) -> str:
    m = re.search(r"\n([ \t]+)\S", text)
    return m.group(1) if m else "  "


def dump_json(value: Any, text: str, pos: int) -> str:
    """value as JSON, in the file's own indentation, ready to sit at pos."""
    if not isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if "\n" not in text or (isinstance(value, list) and all(not isinstance(v, (dict, list)) for v in value)
                            and len(json.dumps(value)) < 100):
        return json.dumps(value, ensure_ascii=False)
    nl = "\r\n" if "\r\n" in text else "\n"
    out = json.dumps(value, indent=_indent_unit(text), ensure_ascii=False)
    return out.replace("\n", nl + _indent_at(text, pos))


def json_edits(text: str, node: Node, new: Any) -> List[Edit]:
    """The smallest edits that turn the value at node into new."""
    old = node.value
    if old == new and type(old) is type(new):
        return []
    if isinstance(old, dict) and isinstance(new, dict) and list(old) == list(new):
        return [e for k in new for e in json_edits(text, node.members[k], new[k])]
    return [(node.start, node.end, dump_json(new, text, node.start))]


# -------------------------------------------------------------------- TOML --


@dataclass
class Stmt:
    """A ``key = value`` line. path includes the table it is in."""

    path: Tuple[str, ...]
    start: int  # start of its first line
    end: int  # past its last newline
    node: Node


@dataclass
class Header:
    path: Tuple[str, ...]
    start: int
    end: int
    array: bool


class _Toml:
    _BARE = re.compile(r"[A-Za-z0-9_-]+")

    def __init__(self, text: str):
        self.t, self.i = text, 0
        self.stmts: List[Stmt] = []
        self.headers: List[Header] = []
        self.comments: List[Tuple[int, int]] = []

    def sp(self, newlines: bool = False) -> None:
        while self.i < len(self.t):
            c = self.t[self.i]
            if c in " \t" or (newlines and c in "\r\n"):
                self.i += 1
            elif c == "#":
                j = self.t.find("\n", self.i)
                j = len(self.t) if j < 0 else j
                self.comments.append((self.i, j))
                self.i = j
            else:
                return

    def string(self) -> Node:
        import tomllib

        t, s = self.t, self.i
        q = t[s]
        if t.startswith(q * 3, s):
            j = s + 3
            while True:
                j = t.find(q * 3, j)
                if j < 0:
                    raise ValueError("unclosed string")
                back = len(t[:j]) - len(t[:j].rstrip("\\"))
                if q == '"' and back % 2:
                    j += 1
                    continue
                break
            j += 3
            while t[j:j + 1] == q:
                j += 1
        else:
            j = s + 1
            while t[j:j + 1] != q:
                if j >= len(t) or t[j] == "\n":
                    raise ValueError("unclosed string")
                j += 2 if (q == '"' and t[j] == "\\") else 1
            j += 1
        self.i = j
        return Node(tomllib.loads("v = " + t[s:j])["v"], s, j)

    def key(self) -> Tuple[str, ...]:
        parts = []
        while True:
            self.sp()
            if self.t[self.i:self.i + 1] in ("'", '"'):
                parts.append(self.string().value)
            else:
                m = self._BARE.match(self.t, self.i)
                if not m:
                    raise ValueError("expected a key")
                parts.append(m.group(0))
                self.i = m.end()
            self.sp()
            if self.t[self.i:self.i + 1] != ".":
                return tuple(parts)
            self.i += 1

    def value(self) -> Node:
        t, s = self.t, self.i
        c = t[s:s + 1]
        if c in ("'", '"') and c:
            return self.string()
        if c == "[":
            self.i += 1
            node = Node([], s, s)
            while True:
                self.sp(True)
                if t[self.i:self.i + 1] == "]":
                    self.i += 1
                    node.end = self.i
                    return node
                node.items.append(self.value())
                self.sp(True)
                if t[self.i:self.i + 1] == ",":
                    self.i += 1
        if c == "{":
            self.i += 1
            node = Node({}, s, s)
            while True:
                self.sp(True)
                if t[self.i:self.i + 1] == "}":
                    self.i += 1
                    node.end = self.i
                    return node
                k = self.key()
                if t[self.i:self.i + 1] != "=":
                    raise ValueError("expected '='")
                self.i += 1
                self.sp()
                node.members[".".join(k)] = self.value()
                self.sp(True)
                if t[self.i:self.i + 1] == ",":
                    self.i += 1
        m = re.compile(r"[^,\]}#\r\n]+").match(t, s)
        if not m:
            raise ValueError("expected a value")
        self.i = s + len(m.group(0).rstrip())
        return Node(None, s, self.i)

    def run(self) -> "_Toml":
        t, table = self.t, ()
        while True:
            self.sp(True)
            if self.i >= len(t):
                return self
            start = t.rfind("\n", 0, self.i) + 1
            if t[self.i] == "[":
                arr = t.startswith("[[", self.i)
                self.i += 2 if arr else 1
                table = self.key()
                self.i += 2 if arr else 1
                self._eol()
                self.headers.append(Header(table, start, self.i, arr))
            else:
                k = self.key()
                if t[self.i:self.i + 1] != "=":
                    raise ValueError("expected '='")
                self.i += 1
                self.sp()
                node = self.value()
                self._eol()
                self.stmts.append(Stmt(table + k, start, self.i, node))

    def _eol(self) -> None:
        self.sp()
        if self.t.startswith("\r\n", self.i):
            self.i += 2
        elif self.t.startswith("\n", self.i):
            self.i += 1
        elif self.i < len(self.t):
            raise ValueError("unexpected text at the end of a line")


def scan_toml(text: str) -> _Toml:
    return _Toml(text).run()


def dump_toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(dump_toml(v) for v in value) + "]"
    if isinstance(value, dict):
        def k(x):
            return x if _Toml._BARE.fullmatch(x) else dump_toml(x)
        return "{ " + ", ".join(f"{k(a)} = {dump_toml(b)}" for a, b in value.items()) + " }"
    raise KeylockerError(f"Can't write a {type(value).__name__} to TOML.")


def toml_edits(text: str, path: Tuple[str, ...], old: Dict[str, Any], new: Dict[str, Any]) -> List[Edit]:
    """Edits that turn the table at path from old into new."""
    doc = scan_toml(text)
    n = len(path)
    nl = "\r\n" if "\r\n" in text else "\n"
    edits: List[Edit] = []

    def under(p: Tuple[str, ...]) -> List[Stmt]:
        return [s for s in doc.stmts if s.path[: len(p)] == p]

    def change(p: Tuple[str, ...], a: Any, b: Any, node: Optional[Node]) -> None:
        if a == b:
            return
        if node is None:
            exact = [s for s in doc.stmts if s.path == p]
            node = exact[0].node if exact else None
        if isinstance(a, dict) and isinstance(b, dict) and list(a) == list(b):
            for k in a:
                change(p + (k,), a[k], b[k], node.members.get(k) if node else None)
            return
        if node is None:
            raise KeylockerError(f"Can't find {'.'.join(p)} in the TOML file to change it.")
        edits.append((node.start, node.end, dump_toml(b)))

    for k in old:
        if k in new:
            change(path + (k,), old[k], new[k], None)
        else:
            p = path + (k,)
            edits += [(s.start, s.end, "") for s in under(p)]
            edits += [(h.start, h.end, "") for h in doc.headers if h.path[: n + 1] == p]
    added = {k: v for k, v in new.items() if k not in old}
    if added:
        head = [h for h in doc.headers if h.path == path and not h.array]
        if not head:
            raise KeylockerError(f"Can't find [{'.'.join(path)}] in the TOML file to change it.")
        at = head[0].end
        lead = "" if text[:at].endswith("\n") else nl
        edits.append((at, at, lead + "".join(f"{k} = {dump_toml(v)}{nl}" for k, v in added.items())))
    return edits
