"""Remote MCP servers for tests: one per generation of the protocol, plus broken ones."""

import base64
import json
import queue
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = "tok-9f8e7d6c5b4a39281706"


class _Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def server_bind(self):  # HTTPServer looks its own name up, which can take seconds on macOS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


class Remote:
    def __init__(self, mode, token=TOKEN, sse=False, header="Authorization", prefix="Bearer "):
        self.mode, self.token, self.sse = mode, token, sse
        self.header, self.prefix = header, prefix
        self.seen, self.sessions, self.cancelled = [], set(), threading.Event()
        self.location = None
        self.drop_first_stream = False
        self.old_queue = queue.Queue()
        remote = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def answer(self, code, body=None, ctype="application/json", **headers):
                data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                if data:
                    self.send_header("Content-Type", ctype)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def stream(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

            def event(self, data, eid=None, event=None):
                text = (f"event: {event}\n" if event else "") + (f"id: {eid}\n" if eid else "")
                self.wfile.write((text + f"data: {data if isinstance(data, str) else json.dumps(data)}\n\n").encode())
                self.wfile.flush()

            def handle_any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                remote.seen.append((self.command, self.path, dict(self.headers.items()), body))
                if remote.mode == "redirect":
                    return self.answer(307, Location=remote.location)
                if self.headers.get(remote.header) != remote.prefix + remote.token:
                    return self.answer(401, {"error": f"bad key {self.headers.get(remote.header)}"})
                getattr(self, "do_" + remote.mode)(body)

            do_GET = do_POST = do_DELETE = lambda self: self.handle_any()

            # --- 2025-06-18: sessions --------------------------------------

            def do_session(self, m):
                sid = self.headers.get("Mcp-Session-Id")
                if self.command == "DELETE":
                    remote.sessions.discard(sid)
                    return self.answer(200)
                if self.command == "GET":
                    last = self.headers.get("Last-Event-ID")
                    self.stream()
                    if last:
                        return self.event({"jsonrpc": "2.0", "id": 7, "result": {"resumed": last}}, eid="e2")
                    self.event({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                    time.sleep(5)
                    return
                if m.get("method") == "initialize":
                    sid = f"s{len(remote.seen)}"
                    remote.sessions.add(sid)
                    r = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "remote", "version": "1"}}
                    return self.reply(m, r, Mcp_Session_Id=sid)
                if sid not in remote.sessions:
                    return self.answer(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Session not found"}})
                if self.headers.get("MCP-Protocol-Version") != "2025-06-18":
                    return self.answer(400, {"error": "no version header"})
                if "id" not in m or "method" not in m:
                    return self.answer(202)
                if remote.drop_first_stream:
                    remote.drop_first_stream = False
                    self.stream()
                    self.wfile.write(b"id: e1\nretry: 10\ndata:\n\n")
                    return
                self.reply(m, {"echo": m.get("params")})

            def reply(self, m, result, **headers):
                msg = {"jsonrpc": "2.0", "id": m["id"], "result": result}
                if not remote.sse:
                    return self.answer(200, msg, **headers)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b": keep-alive\r\n\r\n")
                if m["method"] == "tools/call":
                    self.event({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
                self.event(msg)

            # --- 2026-07-28: no sessions, mirrored headers -------------------

            def do_modern(self, m):
                if self.command != "POST":
                    return self.answer(405)

                def bad(code, text, status=400):
                    return self.answer(status, {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": text}})

                params = m.get("params") or {}
                version = (params.get("_meta") or {}).get("io.modelcontextprotocol/protocolVersion")
                if version != "2026-07-28":
                    return bad(-32022, "unsupported version")
                h = self.headers
                if h.get("MCP-Protocol-Version") != version or h.get("Mcp-Method") != m["method"]:
                    return bad(-32020, "header mismatch")
                if h.get("Mcp-Session-Id"):
                    return bad(-32020, "no sessions here")

                def plain(v):
                    if v and v.startswith("=?base64?"):
                        return base64.b64decode(v[9:-2]).decode()
                    return v

                if m["method"] == "tools/list":
                    schema = {"type": "object", "properties": {"region": {"type": "string", "x-mcp-header": "Region"}, "slow": {}}}
                    return self.reply(m, {"tools": [{"name": "wetter ☔", "inputSchema": schema}]})
                if m["method"] == "tools/call":
                    if plain(h.get("Mcp-Name")) != params["name"]:
                        return bad(-32020, "Mcp-Name")
                    args = params.get("arguments") or {}
                    if plain(h.get("Mcp-Param-Region")) != args.get("region"):
                        return bad(-32020, "Mcp-Param-Region")
                    if args.get("slow"):
                        self.stream()
                        try:
                            for _ in range(100):
                                self.event({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
                                time.sleep(0.05)
                        except OSError:
                            remote.cancelled.set()
                        return
                self.reply(m, {"ok": m["method"]})

            # --- 2024-11-05: HTTP+SSE ---------------------------------------

            def do_old(self, m):
                if self.command == "GET":
                    self.stream()
                    self.event(remote.location or "/messages?sid=1", event="endpoint")
                    while True:
                        msg = remote.old_queue.get()
                        if msg is None:
                            return
                        self.event(msg, event="message")
                if self.path.startswith("/messages"):
                    self.answer(202)
                    if "id" in m:
                        remote.old_queue.put({"jsonrpc": "2.0", "id": m["id"], "result": {"old": m["method"]}})
                    return
                self.answer(405)

        self.httpd = _Server(("127.0.0.1", 0), H)
        self.origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.url = self.origin + "/mcp"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.old_queue.put(None)
        self.httpd.shutdown()
        self.httpd.server_close()
