import io
import json
import threading
import time

import pytest
from conftest import INIT, READY, launcher_arg, talk, write
from remote import TOKEN, Remote

from mcp_keylocker import bridge
from mcp_keylocker.util import KeylockerError

META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}


def call(i, name="t", **args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}


@pytest.fixture
def remote():
    made = []

    def make(*a, **k):
        made.append(Remote(*a, **k))
        return made[-1]

    yield make
    for r in made:
        r.close()


class Session:
    """A bridge running in this process, fed line by line."""

    def __init__(self, url, token=TOKEN, header="Authorization: Bearer {{keychain:k}}", **kw):
        self.keys = {"k": token}
        self.out, self.lock = [], threading.Condition()
        self.b = bridge.Bridge(url, dict([bridge.parse_header(header)]), lambda: self.keys.__getitem__, out=self, **kw)

    def write(self, data):
        with self.lock:
            self.out.append(json.loads(data))
            self.lock.notify_all()

    def flush(self):
        pass

    def send(self, *msgs):
        self.b.run(io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in msgs)))
        return self.out

    def answer(self, i, timeout=10):
        with self.lock:
            assert self.lock.wait_for(lambda: any(m.get("id") == i for m in self.out), timeout), self.out
            return next(m for m in self.out if m.get("id") == i)


@pytest.mark.parametrize("sse", [False, True])
def test_sessions_through_a_moved_config(home, cmd, remote, sse):
    r = remote("session", sse=sse)
    cfg = write(home / ".cursor/mcp.json", {"mcpServers": {"web": {"url": r.url, "headers": {"Authorization": f"Bearer {TOKEN}"}}}})
    assert cmd("move", "--yes", "--launcher", launcher_arg())[0] == 0
    answers, err = talk(json.loads(cfg.read_text("utf-8"))["mcpServers"]["web"], [INIT, READY, call(1, x=1), call(2, x="\u2614")])
    by_id = {m["id"]: m for m in answers if "id" in m}
    assert by_id[0]["result"]["serverInfo"]["name"] == "remote", err
    assert by_id[1]["result"]["echo"]["arguments"] == {"x": 1} and by_id[2]["result"]["echo"]["arguments"] == {"x": "\u2614"}
    if sse:
        assert sum(m.get("method") == "notifications/progress" for m in answers) == 2
    assert r.sessions == set()  # it said goodbye
    assert TOKEN not in err


def test_server_messages_arrive(remote):
    s = Session(remote("session").url)
    s.send(INIT, READY)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not any(m.get("method") == "notifications/tools/list_changed" for m in s.out):
        time.sleep(0.02)
    assert any(m.get("method") == "notifications/tools/list_changed" for m in s.out)


def test_modern_protocol(remote):
    r = remote("modern", sse=True)
    s = Session(r.url)
    s.send({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": META}})
    # the app remembers the tool from an earlier run, so the bridge has to look its headers up
    m = call(2, "wetter ☔", region=" Köln ")
    m["params"]["_meta"] = META
    s.b.stop.clear()
    s.send(m)
    assert s.answer(1)["result"] == {"ok": "server/discover"}
    assert s.answer(2)["result"] == {"ok": "tools/call"}
    assert not any(isinstance(m.get("id"), str) for m in s.out)  # its own lookup stays inside


def test_modern_cancel_closes_the_stream(remote):
    r = remote("modern")
    s = Session(r.url)
    m = call(5, "x", slow=True)
    m["params"]["_meta"] = META

    def lines():
        yield json.dumps(m).encode()
        deadline = time.monotonic() + 5
        while not s.out and time.monotonic() < deadline:
            time.sleep(0.02)
        yield json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}}).encode()

    s.b.run(lines())
    assert r.cancelled.wait(5)
    assert not any(m.get("id") == 5 for m in s.out)


@pytest.mark.parametrize("told", [True, False])
def test_old_sse_transport(remote, told):
    s = Session(remote("old").url, sse=told)
    s.send(INIT, READY, call(1))
    assert s.answer(0)["result"] == {"old": "initialize"} and s.answer(1)["result"] == {"old": "tools/call"}


def test_old_transport_cant_point_elsewhere(remote):
    r, evil = remote("old"), remote("session")
    r.location = evil.origin + "/messages"
    s = Session(r.url, sse=True)
    s.b.post_ready.wait = lambda t: threading.Event().wait(0.5)
    s.send(INIT)
    assert "error" in s.answer(0) and evil.seen == []


def test_redirect_to_another_host_gets_no_key(remote):
    r, evil = remote("redirect"), remote("session")
    r.location = evil.url
    s = Session(r.url)
    s.send(INIT)
    assert "redirected" in s.answer(0)["error"]["message"] and evil.seen == []


def test_expired_session_is_renewed(remote):
    r = remote("session")
    s = Session(r.url)
    s.send(INIT, READY)
    r.sessions.clear()
    s.b.stop.clear()
    s.b.session = "gone"
    s.send(call(3, a=1))
    assert s.answer(3)["result"]["echo"]["arguments"] == {"a": 1}


def test_broken_stream_is_resumed(remote):
    r = remote("session")
    s = Session(r.url)
    s.b.run(iter([json.dumps(INIT).encode()]))
    s.b.session = next(iter(r.sessions), None) or r.sessions.add("again") or "again"
    r.drop_first_stream = True
    s.b.stop.clear()
    s.b.run(iter([json.dumps(call(7)).encode()]))
    assert s.answer(7)["result"] == {"resumed": "e1"}


def test_refused_key(remote, capsys):
    s = Session(remote("session").url, token="wrong-key-123456")
    s.send(INIT)
    message = s.answer(0)["error"]["message"]
    assert "refused the key (HTTP 401)" in message and "mcp-keylocker set k" in message
    assert "wrong-key" not in json.dumps(s.out) + capsys.readouterr().err


def test_replaced_key_is_picked_up_without_a_restart(remote):
    r = remote("session")
    s = Session(r.url)
    s.send(INIT, READY)
    r.token = s.keys["k"] = "tok-new-0123456789"
    r.sessions.add("x")
    s.b.session = "x"
    s.b.stop.clear()
    s.send(call(4, b=2))
    assert s.answer(4)["result"]["echo"]["arguments"] == {"b": 2}


def test_unreachable_and_bad_values():
    s = Session("http://127.0.0.1:9/mcp")
    s.send(INIT)
    assert "could not reach 127.0.0.1" in s.answer(0)["error"]["message"]
    with pytest.raises(KeylockerError) as e:
        Session("https://a.example/mcp", token="line1\nline2")
    assert "line1" not in str(e.value)


def test_password_in_the_address_is_sent_as_basic(remote):
    r = remote("session", token="bWU6cHcxMjM0NQ==", prefix="Basic ")
    b = bridge.Bridge(r.url.replace("//", "//me:{{keychain:k}}@"), {}, lambda: {"k": "pw12345"}.__getitem__, out=io.BytesIO())
    b.run(iter([json.dumps(INIT).encode()]))
    assert json.loads(b.out.getvalue())["result"]["protocolVersion"]
    assert "pw12345" not in b.url


def test_header_encoding_matches_the_spec():
    assert bridge.header_value("us-west1") == "us-west1"
    assert bridge.header_value("Hello, 世界") == "=?base64?SGVsbG8sIOS4lueVjA==?="
    assert bridge.header_value(" padded ") == "=?base64?IHBhZGRlZCA=?="
    assert bridge.header_value("=?base64?literal?=") == "=?base64?PT9iYXNlNjQ/bGl0ZXJhbD89?="
    assert bridge.header_value(True) == "true" and bridge.header_value(42) == "42"
