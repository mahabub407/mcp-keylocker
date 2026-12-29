"""Let an app that starts local servers use a remote one, with the key added here.

The app talks to this process over stdin and stdout. Every message is passed
on over Streamable HTTP with the key in its header, and answers come back the
same way. Messages aren't changed, so the app and the server agree on a
protocol version between themselves. Supported: the 2026-07-28 protocol
(no sessions, mirrored headers), 2025-03-26 to 2025-11-25 (sessions), and the
older HTTP+SSE transport.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import __version__, refs
from .launch import check_header, reader
from .state import origin
from .util import KeylockerError

MODERN = "2026-07-28"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
MODERN_ERRORS = range(-32049, -32019)  # codes the protocol keeps for itself since 2026-07-28


def log(text: str) -> None:
    print(f"mcp-keylocker: {text}", file=sys.stderr, flush=True)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could carry the key to another server, so none is followed blindly."""

    def redirect_request(self, *args, **kwargs):
        return None


def _opener(url: str):
    host = urllib.parse.urlsplit(url).hostname or ""
    handlers: List[Any] = [_NoRedirect()]
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost"):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def sse_events(resp) -> Iterator[Tuple[str, str, Optional[str], Optional[int]]]:
    """(event, data, id, retry) for each event, as they arrive."""
    event, data, eid, retry = "message", [], None, None
    for raw in iter(resp.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data or eid is not None or retry is not None:
                yield event, "\n".join(data), eid, retry
            event, data, eid, retry = "message", [], None, None
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if name == "data":
            data.append(value)
        elif name == "event":
            event = value
        elif name == "id" and "\0" not in value:
            eid = value
        elif name == "retry" and value.isdigit():
            retry = int(value)


def header_value(value: Any) -> str:
    """A body value as a header, encoded the way the 2026-07-28 spec asks for."""
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    plain = all(32 <= ord(c) < 127 or c == "\t" for c in text) and text == text.strip()
    if plain and not (text.startswith("=?base64?") and text.endswith("?=")):
        return text
    return "=?base64?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def param_headers(schema: Any, path: Tuple[str, ...] = ()) -> List[Tuple[Tuple[str, ...], str]]:
    """Tool arguments the server wants repeated in Mcp-Param-* headers."""
    out = []
    props = schema.get("properties") if isinstance(schema, dict) else None
    for name, sub in props.items() if isinstance(props, dict) else ():
        if isinstance(sub, dict):
            h = sub.get("x-mcp-header")
            if isinstance(h, str) and re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", h):
                out.append((path + (name,), h))
            out += param_headers(sub, path + (name,))
    return out


class Bridge:
    def __init__(self, url: str, headers: Dict[str, str], lookup: Callable[[], Callable[[str], str]],
                 out=None, sse: bool = False):
        self.url_template, self.header_templates, self.new_lookup = url, headers, lookup
        self.out = out or sys.stdout.buffer
        self.write_lock = threading.Lock()
        self.key_lock = threading.Lock()
        self.session: Optional[str] = None
        self.version: Optional[str] = None
        self.hello: Optional[Dict[str, Any]] = None  # initialize, kept to renew an expired session
        self.renew_lock = threading.Lock()
        self.open: Dict[Any, Any] = {}  # request id -> its open response
        self.cancelled: set = set()
        self.tools: Dict[str, List[Tuple[Tuple[str, ...], str]]] = {}
        self.old_sse = sse
        self.post_url: Optional[str] = None  # the old transport names a second address
        self.post_ready = threading.Event()
        self.waiting: Dict[Any, threading.Event] = {}
        self.stop = threading.Event()
        self._load_keys()
        self.opener = _opener(self.url)
        if urllib.parse.urlsplit(self.url).scheme == "http" and not isinstance(self.opener, type(None)):
            host = urllib.parse.urlsplit(self.url).hostname or ""
            if host not in ("localhost", "127.0.0.1", "::1") and not host.endswith(".localhost"):
                log(f"warning: {host} is reached over plain http, so the key crosses the network unencrypted.")

    # ---------------------------------------------------------------- keys --

    def _load_keys(self) -> bool:
        """Read the keys. True if anything changed since the last time."""
        lookup = self.new_lookup()
        url = refs.fill(self.url_template, lookup)
        auth = {}
        userinfo, _, host = urllib.parse.urlsplit(url).netloc.rpartition("@")
        if userinfo:  # http.client doesn't send a URL's user and password by itself
            pair = urllib.parse.unquote(userinfo).encode("utf-8")
            auth["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
            url = urllib.parse.urlunsplit(urllib.parse.urlsplit(url)._replace(netloc=host))
        for name, template in self.header_templates.items():
            auth[name] = refs.fill(template, lookup)
            check_header(name, auth[name])
        changed = getattr(self, "auth", None) is not None and (self.auth, self.url) != (auth, url)
        self.url, self.auth = url, auth
        return changed

    # -------------------------------------------------------------- output --

    def emit(self, msg: Any) -> None:
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self.write_lock:
            try:
                self.out.write(data)
                self.out.flush()
            except (OSError, ValueError):
                self.stop.set()

    def fail(self, rid: Any, text: str, code: int = -32000) -> None:
        log(text)
        if rid is not None:
            self.emit({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": f"mcp-keylocker: {text}"}})

    # ---------------------------------------------------------------- http --

    def _headers(self, msg: Optional[Dict[str, Any]]) -> Dict[str, str]:
        h = {"User-Agent": f"mcp-keylocker/{__version__}", "Accept": "application/json, text/event-stream"}
        if msg is not None:
            h["Content-Type"] = "application/json"
        params = (msg or {}).get("params")
        params = params if isinstance(params, dict) else {}
        meta = params.get("_meta")
        version = meta.get(VERSION_KEY) if isinstance(meta, dict) else None
        if isinstance(version, str) and version >= MODERN:
            method = str(msg.get("method"))  # type: ignore[union-attr]
            h["MCP-Protocol-Version"] = version
            h["Mcp-Method"] = method
            target = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}.get(method)
            if target and params.get(target) is not None:
                h["Mcp-Name"] = header_value(params[target])
            if method == "tools/call":
                for path, name in self.tools.get(str(params.get("name")), ()):
                    value: Any = params.get("arguments")
                    for k in path:
                        value = value.get(k) if isinstance(value, dict) else None
                    if value is not None and not isinstance(value, (dict, list)):
                        h[f"Mcp-Param-{name}"] = header_value(value)
        else:
            if self.version:
                h["MCP-Protocol-Version"] = self.version
            if self.session:
                h["Mcp-Session-Id"] = self.session
        h.update(self.auth)
        return h

    def _request(self, method: str, msg: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, str]] = None,
                 url: Optional[str] = None, timeout: Optional[float] = None):
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8") if msg is not None else None
        target = url or self.url
        for _ in range(3):
            req = urllib.request.Request(target, data=body, headers={**self._headers(msg), **(extra or {})}, method=method)
            try:
                return self.opener.open(req, timeout=timeout) if timeout else self.opener.open(req)
            except urllib.error.HTTPError as e:
                if e.code not in (301, 302, 303, 307, 308):
                    raise
                to = urllib.parse.urljoin(target, e.headers.get("Location") or "")
                if e.code not in (307, 308) or origin(to) != origin(target):
                    host = urllib.parse.urlsplit(to).hostname
                    raise KeylockerError(
                        f"the server redirected to {host}. The key was not sent there. If that's right, put the new address in the config."
                    ) from None
                target = to
        raise KeylockerError("the server keeps redirecting.")

    def _why(self, e: Exception) -> str:
        """A one-line reason. Never quotes the server's text, which could repeat the key."""
        host = urllib.parse.urlsplit(self.url).hostname
        if isinstance(e, KeylockerError):
            return str(e)
        if isinstance(e, urllib.error.HTTPError):
            if e.code in (401, 403):
                names = refs.names_in_all([self.url_template, self.header_templates])
                return (f"{host} refused the key (HTTP {e.code}). If it was replaced, store the new one with: "
                        f"mcp-keylocker set {names[0] if names else 'NAME'}")
            return f"{host} answered HTTP {e.code}."
        return f"could not reach {host}: {type(getattr(e, 'reason', e)).__name__}"

    # ------------------------------------------------------------ messages --

    def handle(self, msg: Dict[str, Any]) -> None:
        """Pass one message to the server and its answer back."""
        rid = msg.get("id") if "method" in msg else None
        try:
            if self.old_sse:
                return self._old_post(msg, rid)
            self._send(msg, rid)
        except urllib.error.HTTPError as e:
            self._http_error(e, rid)
        except KeylockerError as e:
            self.fail(rid, str(e))
        except Exception as e:  # connection problems of every kind
            if rid not in self.cancelled:
                self.fail(rid, self._why(e))
        finally:
            self.open.pop(rid, None)

    def _http_error(self, e: urllib.error.HTTPError, rid: Any, body: Optional[bytes] = None) -> None:
        answer = _rpc_error(e.read(65536) if body is None else body)
        if answer and rid is not None and e.code not in (401, 403):
            answer["id"] = rid
            return self.emit(answer)
        self.fail(rid, self._why(e))

    def _send(self, msg: Dict[str, Any], rid: Any) -> None:
        method = msg.get("method")
        if method == "notifications/cancelled":
            target = (msg.get("params") or {}).get("requestId")
            resp = self.open.get(target)
            if resp is not None and not self.version:  # no sessions: closing the answer is the cancel
                self.cancelled.add(target)
                _abort(resp)
                return
        if method == "initialize":
            self.hello, self.session, self.version = msg, None, None
        tried = set()
        session = self.session
        while True:
            try:
                resp = self._request("POST", msg)
                break
            except urllib.error.HTTPError as e:
                body = e.read(65536)
                code = ((_rpc_error(body) or {}).get("error") or {}).get("code")
                if e.code in (401, 403) and "key" not in tried and self._reload_keys():
                    tried.add("key")
                elif e.code == 404 and session and method != "initialize" and "session" not in tried:
                    tried.add("session")
                    self._renew(session)
                elif code == -32020 and method == "tools/call" and "tools" not in tried:
                    tried.add("tools")
                    self._learn_tools(msg)
                elif method in ("initialize", "server/discover") and e.code in (400, 404, 405) and code is None and self._old_connect():
                    self.old_sse = True
                    return self._old_post(msg, rid)
                else:
                    return self._http_error(e, rid, body)
        with resp:
            if method == "initialize" and resp.headers.get("Mcp-Session-Id"):
                self.session = resp.headers["Mcp-Session-Id"]
            self.open[rid] = resp
            if rid is None:
                resp.read()
                if method == "notifications/initialized":
                    threading.Thread(target=self._listen, daemon=True).start()
                return
            if "text/event-stream" in (resp.headers.get("Content-Type") or "").lower():
                return self._stream(resp, msg, rid)
            raw = resp.read()
        if not raw.strip():
            return self.fail(rid, "the server sent an empty answer.")
        try:
            answer = json.loads(raw)
        except ValueError:
            return self.fail(rid, "the server's answer isn't JSON. Is this the right address?")
        for m in answer if isinstance(answer, list) else [answer]:
            self._deliver(m, msg)

    def _reload_keys(self) -> bool:
        with self.key_lock:
            return self._load_keys()

    def _deliver(self, m: Any, request: Dict[str, Any]) -> bool:
        """Hand one message to the app. True if it answers the request."""
        is_answer = isinstance(m, dict) and "method" not in m and m.get("id") == request.get("id")
        if is_answer and isinstance(m.get("result"), dict):
            result = m["result"]
            if request.get("method") == "initialize" and isinstance(result.get("protocolVersion"), str):
                self.version = result["protocolVersion"]
            if request.get("method") == "tools/list":
                self._note_tools(result)
        self.emit(m)
        return is_answer

    def _note_tools(self, result: Dict[str, Any]) -> None:
        for t in result.get("tools") or []:
            if isinstance(t, dict) and isinstance(t.get("name"), str):
                self.tools[t["name"]] = param_headers(t.get("inputSchema"))

    def _stream(self, resp, msg: Dict[str, Any], rid: Any) -> None:
        last = None
        wait = 1.0
        for _ in range(5):
            try:
                for _event, data, eid, retry in sse_events(resp):
                    last = eid or last
                    wait = retry / 1000 if retry is not None else wait
                    if data and self._deliver(json.loads(data), msg):
                        return
            except (OSError, ValueError, AttributeError):  # the connection broke, or we closed it
                pass
            if rid in self.cancelled:
                return
            if not last or not self.version:  # only the session protocols can resume a stream
                break
            time.sleep(min(wait, 10))
            resp = self._request("GET", extra={"Last-Event-ID": last, "Accept": "text/event-stream"})
        self.fail(rid, "the connection closed before the server answered.")

    def _renew(self, stale: str) -> None:
        """The server forgot our session: start a new one, the way the app started this one."""
        with self.renew_lock:
            if self.session != stale or not self.hello:
                return
            self.session = None
            hello = {**self.hello, "id": "mcp-keylocker-renew"}
            with self._request("POST", hello) as resp:
                self.session = resp.headers.get("Mcp-Session-Id")
                if "text/event-stream" in (resp.headers.get("Content-Type") or "").lower():
                    for _event, data, _id, _retry in sse_events(resp):
                        if data and json.loads(data).get("id") == hello["id"]:
                            break
                else:
                    resp.read()
            self._request("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}).close()
            log("the server's session had expired, so a new one was started.")

    def _learn_tools(self, msg: Dict[str, Any]) -> None:
        meta = (msg.get("params") or {}).get("_meta")
        cursor = None
        for _ in range(100):
            params = {"_meta": meta, **({"cursor": cursor} if cursor else {})}
            ask = {"jsonrpc": "2.0", "id": "mcp-keylocker-tools", "method": "tools/list", "params": params}
            result: Dict[str, Any] = {}
            with self._request("POST", ask) as resp:
                if "text/event-stream" in (resp.headers.get("Content-Type") or "").lower():
                    for _event, data, _id, _retry in sse_events(resp):
                        m = json.loads(data) if data else {}
                        if m.get("id") == ask["id"]:
                            result = m.get("result") or {}
                            break
                else:
                    result = json.loads(resp.read()).get("result") or {}
            self._note_tools(result)
            cursor = result.get("nextCursor")
            if not cursor:
                return

    def _listen(self) -> None:
        """Messages the server starts itself, in the protocols with sessions."""
        last, pause = None, 1.0
        while not self.stop.is_set() and self.version and self.version < MODERN:
            began = time.monotonic()
            try:
                extra = {"Accept": "text/event-stream", **({"Last-Event-ID": last} if last else {})}
                with self._request("GET", extra=extra) as resp:
                    if "text/event-stream" not in (resp.headers.get("Content-Type") or "").lower():
                        return
                    for _event, data, eid, retry in sse_events(resp):
                        last = eid or last
                        pause = retry / 1000 if retry is not None else pause
                        if data:
                            self.emit(json.loads(data))
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500:
                    return  # 405: this server doesn't offer it
            except Exception:
                pass
            pause = 1.0 if time.monotonic() - began > 60 else min(pause * 2, 60)
            self.stop.wait(pause)

    # ---------------------------------------------- the old HTTP+SSE transport --

    def _old_connect(self) -> bool:
        if self.post_ready.is_set():
            return True
        try:
            resp = self._request("GET", extra={"Accept": "text/event-stream"}, timeout=30)
        except Exception:
            return False
        if "text/event-stream" not in (resp.headers.get("Content-Type") or "").lower():
            resp.close()
            return False
        try:
            resp.fp.raw._sock.settimeout(None)  # the stream stays open for the whole session
        except AttributeError:
            pass

        def read() -> None:
            try:
                for event, data, _eid, _retry in sse_events(resp):
                    if event == "endpoint":
                        to = urllib.parse.urljoin(self.url, data)
                        if origin(to) != origin(self.url):
                            log("the server sent its messages address on another host. The key was not sent there.")
                            break
                        self.post_url = to
                        self.post_ready.set()
                    elif data:
                        m = json.loads(data)
                        self.emit(m)
                        done = self.waiting.pop(m.get("id"), None) if isinstance(m, dict) and "method" not in m else None
                        if done:
                            done.set()
            except Exception:
                pass
            for rid in list(self.waiting):
                self.fail(rid, "the connection to the server closed.")
                self.waiting.pop(rid).set()
            self.post_ready.clear()

        threading.Thread(target=read, daemon=True).start()
        return self.post_ready.wait(30)

    def _old_post(self, msg: Dict[str, Any], rid: Any) -> None:
        if not self._old_connect():
            return self.fail(rid, f"could not open a stream to {urllib.parse.urlsplit(self.url).hostname}.")
        done = threading.Event()
        if rid is not None:
            self.waiting[rid] = done
        try:
            self._request("POST", msg, url=self.post_url).close()
        except BaseException:
            self.waiting.pop(rid, None)
            raise
        if rid is not None:
            done.wait()

    # ----------------------------------------------------------------- run --

    def run(self, lines) -> int:
        busy: List[threading.Thread] = []
        for raw in lines:
            if self.stop.is_set():
                break
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                self.emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if not isinstance(m, dict):
                    continue
                if "id" in m and "method" in m and m["method"] not in ("initialize", "server/discover"):
                    t = threading.Thread(target=self.handle, args=(m,), daemon=True)
                    t.start()
                    busy = [b for b in busy if b.is_alive()] + [t]
                else:  # these must arrive in order
                    self.handle(m)
        deadline = time.monotonic() + 10  # the app has closed: let running calls finish briefly
        for t in busy:
            t.join(max(0, deadline - time.monotonic()))
        self.stop.set()
        if self.session:
            try:
                self._request("DELETE", timeout=3).close()
            except Exception:
                pass
        return 0


def _abort(resp) -> None:
    """Close a response another thread is reading. close() alone would wait for that read."""
    import socket

    try:
        resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except (AttributeError, OSError):
        pass


def _rpc_error(body: bytes) -> Optional[Dict[str, Any]]:
    try:
        m = json.loads(body)
    except ValueError:
        return None
    ok = isinstance(m, dict) and isinstance(m.get("error"), dict) and isinstance(m["error"].get("code"), int)
    return m if ok else None


def parse_header(text: str) -> Tuple[str, str]:
    name, colon, value = text.partition(":")
    if not colon or not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", name.strip()):
        raise KeylockerError("A header must look like 'Name: value'.")
    return name.strip(), value.strip()


def main(url: str, headers: List[str], sse: bool) -> int:
    where = origin(re.sub(r"//[^/@]*@", "//", refs.REF.sub("x", url)))
    b = Bridge(url, dict(parse_header(h) for h in headers), lambda: reader(where), sse=sse)
    return b.run(sys.stdin.buffer)
