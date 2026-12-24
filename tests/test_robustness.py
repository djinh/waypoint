"""Robustness: the client never follows a redirect and never reads without a limit, token files
and the database are private, local admin writes keep the API's rules, and failures in the store,
the daemon's start and the API are reported clearly instead of hidden or turned into tracebacks."""

from __future__ import annotations

import asyncio
import http.client
import http.server
import logging
import os
import socket
import sqlite3
import stat
import threading

import pytest

from waypoint import client as client_mod
from waypoint import db, server
from waypoint.client import ApiFailure, Unavailable, WaypointClient, read_token
from waypoint.deliveries import Signal
from waypoint.errors import ApiError
from waypoint.events import Broadcaster
from waypoint.monitor import export_json


# ---------------------------------------------------------------- a tiny HTTP server for the client
class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list = []
    answer = b""  # the body of an /answer/STATUS request, or all of what /raw sends

    def do_GET(self):
        type(self).seen.append((self.server.server_port, self.headers.get("Authorization")))
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.other}/landing")
            self.end_headers()
        elif self.path.startswith("/big"):
            body = b'{"x": "' + b"a" * 200 + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/answer/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Content-Length", str(len(self.answer)))
            self.end_headers()
            self.wfile.write(self.answer)
        elif self.path == "/raw":
            self.wfile.write(self.answer)  # as it is, then the connection closes
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def two_servers():
    servers = [http.server.HTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    servers[0].other, servers[1].other = servers[1].server_port, servers[0].server_port
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for t in threads:
        t.start()
    _Handler.seen = []
    yield servers
    for s in servers:
        s.shutdown()
        s.server_close()


def test_the_client_never_follows_a_redirect(two_servers):
    a, b = two_servers
    c = WaypointClient(f"http://127.0.0.1:{a.server_port}", "secret-token-value")
    with pytest.raises(ApiFailure) as e:
        c.request("GET", "/redirect")
    assert e.value.status == 302 and "doesn't redirect" in e.value.message
    assert [port for port, _ in _Handler.seen] == [a.server_port]  # the other server saw nothing


def test_the_client_reads_a_bounded_answer(two_servers, monkeypatch):
    a, _ = two_servers
    monkeypatch.setattr(client_mod, "MAX_ANSWER", 100)
    c = WaypointClient(f"http://127.0.0.1:{a.server_port}", "t")
    assert c.request("GET", "/small") == {}
    with pytest.raises(ApiFailure) as e:
        c.request("GET", "/big")
    assert "narrow the request" in e.value.message


@pytest.mark.parametrize("body", [b"<html>not here</html>", b"", b"[]", b'{"error": "gone"}', b'{"error": {"code": "x"}}',
                                  b"\xff\xfe"])
def test_a_refusal_in_another_shape_is_still_a_refusal(two_servers, monkeypatch, body):
    """A proxy in front of Waypoint may answer 4xx with its own page: an ApiFailure with the status
    only, never a crash and never the page's words."""
    monkeypatch.setattr(_Handler, "answer", body)
    with pytest.raises(ApiFailure) as e:
        WaypointClient(f"http://127.0.0.1:{two_servers[0].server_port}", "t").request("GET", "/answer/404")
    assert (e.value.status, e.value.code, e.value.message, e.value.field) == (404, "invalid", "HTTP 404", None)


def test_an_answer_that_isnt_json_is_unavailable(two_servers, monkeypatch):
    c = WaypointClient(f"http://127.0.0.1:{two_servers[0].server_port}", "t")
    assert c.request("GET", "/answer/200") is None  # no body at all is fine
    monkeypatch.setattr(_Handler, "answer", b"<html>starting up</html>")
    with pytest.raises(Unavailable) as e:
        c.request("GET", "/answer/200")
    assert str(e.value) == "Waypoint unavailable"


@pytest.mark.parametrize("answer", [
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{}",  # what did arrive is valid JSON
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n0\r\n\r\n",
    b'HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{"items": [',
    b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConte",  # http.client takes the end for the end of the headers
    b"",
], ids=["cut off in a chunk", "no chunk size", "shorter than its length", "headers only", "cut off in the headers",
        "nothing"])
def test_an_answer_cut_off_or_garbled_is_unavailable(two_servers, monkeypatch, answer):
    """Waypoint stopping halfway through an answer is "try again later", never half an answer."""
    monkeypatch.setattr(_Handler, "answer", answer)
    with pytest.raises(Unavailable):
        WaypointClient(f"http://127.0.0.1:{two_servers[0].server_port}", "t").request("GET", "/raw")


def test_a_refusal_cut_off_halfway_keeps_its_status(two_servers, monkeypatch):
    monkeypatch.setattr(_Handler, "answer", b"HTTP/1.1 404 No\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{")
    with pytest.raises(ApiFailure) as e:
        WaypointClient(f"http://127.0.0.1:{two_servers[0].server_port}", "t").request("GET", "/raw")
    assert (e.value.status, e.value.message) == (404, "HTTP 404")


def test_the_token_file_must_hold_a_token_and_is_what_gets_sent(two_servers, tmp_path):
    p = tmp_path / "t.token"
    p.write_text(" \n")
    p.chmod(0o600)
    url = f"http://127.0.0.1:{two_servers[0].server_port}"
    with pytest.raises(ValueError, match="the token file is empty"):
        WaypointClient.from_token_file(url, str(p))
    p.write_text("tok\n")
    assert WaypointClient.from_token_file(url, str(p)).request("GET", "/small") == {}
    assert _Handler.seen == [(two_servers[0].server_port, "Bearer tok")]


def test_a_token_file_others_can_read_works_with_a_warning(tmp_path, capsys):
    p = tmp_path / "t.token"
    p.write_text("tok\n")
    os.chmod(p, 0o600)
    assert read_token(str(p)) == "tok"
    assert capsys.readouterr().err == ""
    os.chmod(p, 0o644)
    assert read_token(str(p)) == "tok"
    captured = capsys.readouterr()
    assert "can be read by other users" in captured.err and captured.out == ""


def test_a_token_file_must_hold_one_line(tmp_path):
    p = tmp_path / "t.token"
    os.chmod(tmp_path, 0o700)
    for text in ("QQQQ\nZZZZ\n", "QQQQ ZZZZ\n", "QQQQ\u00e9\n"):
        p.write_text(text, encoding="utf-8")
        os.chmod(p, 0o600)
        with pytest.raises(ValueError) as e:
            read_token(str(p))
        assert "one line" in str(e.value) and "QQQQ" not in str(e.value) and "ZZZZ" not in str(e.value)


def test_the_client_never_uses_a_proxy(monkeypatch):
    import http.server
    import importlib.util
    import threading

    import waypoint.client

    seen = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(502)
            self.end_headers()

        def log_message(self, *a):
            pass

    proxy = http.server.HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        for var in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(var, f"http://127.0.0.1:{proxy.server_port}")
        for var in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(var, raising=False)
        # a private copy of the module, built with this environment (the opener is made at import);
        # the real module stays as it is for the other tests
        spec = importlib.util.spec_from_file_location("waypoint_client_copy", waypoint.client.__file__)
        copy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(copy)
        c = copy.WaypointClient("http://127.0.0.1:9", "secret-token")  # nothing listens on 9
        with pytest.raises(copy.Unavailable):
            c.request("GET", "/v1/items")
        assert seen == []
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_an_answer_that_is_not_http_is_unavailable():
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def answer():
        conn, _ = srv.accept()
        conn.recv(65536)
        conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
        conn.close()

    threading.Thread(target=answer, daemon=True).start()
    from waypoint.client import Unavailable
    c = WaypointClient(f"http://127.0.0.1:{srv.getsockname()[1]}", "t")
    with pytest.raises(Unavailable):
        c.request("GET", "/v1/items")
    srv.close()


# ---------------------------------------------------------------- database, store, local admin
def test_a_new_database_is_private(tmp_path):
    old = os.umask(0o022)
    try:
        conn = db.connect(tmp_path / "w.db")
        conn.close()
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "w.db").stat().st_mode) == 0o600


def test_local_client_add_keeps_the_label_rules(store, tokens):
    with pytest.raises(ApiError) as e:
        store.add_client("x1", "agent", label="L" * 41)
    assert e.value.field == "label"
    with pytest.raises(ApiError) as e:
        store.add_client("x2", "agent", label="ghp_" + "a" * 36)
    assert e.value.code == "content"
    with pytest.raises(ApiError) as e:
        store.add_client("x3", "agent", deliverer="agent-a")  # not a deliverer
    assert e.value.field == "deliverer"
    store.add_client("x4", "agent", label="Fine", deliverer="host-1")
    assert store.client_record("x4")["deliverer"] == "host-1"


def test_a_failed_commit_is_not_masked_by_the_rollback(store):
    with pytest.raises(ValueError):
        with store.tx() as c:
            c.execute("COMMIT")  # the transaction ends early, as a failed COMMIT would end it
            raise ValueError("the real error")


def test_a_failing_commit_listener_is_logged(store, mk, caplog):
    def broken(items, tracks):
        raise KeyError("x")

    store.commit_listeners.append(broken)
    with caplog.at_level(logging.ERROR, logger="waypoint.store"):
        mk("agent-a", "x")
    assert "commit listener failed: KeyError" in caplog.text


def test_the_export_is_one_snapshot_and_leaves_no_transaction(store, mk):
    mk("agent-a", "x")
    out = export_json(store)
    assert [it["title"] for it in out["items"]] == ["x"]
    assert not store.conn.in_transaction


def test_a_signal_to_a_closed_loop_is_dropped():
    sig = Signal()
    loop = asyncio.new_event_loop()
    entry = (loop, asyncio.Event())
    sig._waiters.add(entry)
    loop.close()
    sig.fire()  # no RuntimeError, so a write that fires it is never rolled back
    assert entry not in sig._waiters


# ---------------------------------------------------------------- the daemon's start
def test_serve_reports_a_busy_port_without_a_traceback(tmp_path, capsys):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    port = busy.getsockname()[1]
    try:
        cfgp = tmp_path / "c.toml"
        cfgp.write_text(f'[server]\nport = {port}\n[store]\ndatabase = "{tmp_path / "w.db"}"\n')
        assert server.main(["--config", str(cfgp), "serve"]) == 1
    finally:
        busy.close()
    err = capsys.readouterr().err
    assert f"cannot listen on 127.0.0.1 port {port}" in err and "Traceback" not in err


def test_serve_refuses_a_newer_schema_cleanly(tmp_path, capsys):
    conn = sqlite3.connect(tmp_path / "w.db")
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    cfgp = tmp_path / "c.toml"
    cfgp.write_text(f'[store]\ndatabase = "{tmp_path / "w.db"}"\n')
    assert server.main(["--config", str(cfgp), "serve"]) == 1
    err = capsys.readouterr().err
    assert "newer than this Waypoint" in err and "Traceback" not in err


# ---------------------------------------------------------------- the API
def test_401_names_the_scheme(server):
    st, _, headers = server("GET", "/v1/items")
    assert st == 401 and headers.get("www-authenticate") == "Bearer"


def test_responses_are_not_cached_or_sniffed(server, tokens):
    _, _, headers = server("GET", "/v1/items", tokens["agent-a"])
    assert headers.get("x-content-type-options") == "nosniff" and headers.get("cache-control") == "no-store"


def test_the_event_stream_keeps_its_own_cache_header(server, tokens):
    host, port = server.base.replace("http://", "").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request("GET", "/v1/events", headers={"Authorization": f"Bearer {tokens['pages']}"})
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("cache-control") == "no-cache"
    assert resp.getheader("x-content-type-options") == "nosniff"
    conn.close()


def test_too_many_event_streams_are_refused(server, tokens, monkeypatch):
    import waypoint.api
    monkeypatch.setattr(waypoint.api, "MAX_STREAMS", 0)
    st, body, _ = server("GET", "/v1/events", tokens["pages"])
    assert st == 503 and body["error"]["code"] == "unavailable"


def test_an_odd_last_event_id_is_a_reset_not_an_error(store):
    b = Broadcaster(store)
    assert b._parse(f"{b.run}-²") == -1 and b._parse(f"{b.run}-x") == -1


@pytest.mark.parametrize("message, status", [("database is locked", 503), ("no such table: items", 500)])
def test_only_a_busy_database_is_try_again(server, tokens, store, mk, monkeypatch, message, status):
    mk("agent-a", "x")

    def fail(*a, **kw):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(store, "get_item", fail)
    st, body, _ = server("GET", "/v1/items/W-1", tokens["agent-a"])
    assert st == status and body["error"]["code"] == "unavailable"


# ---------------------------------------------------------------- small edges
@pytest.mark.parametrize("message, status", [("database is locked", 503), ("no such table: tokens", 500)])
def test_a_busy_database_during_authentication_is_try_again(server, tokens, store, monkeypatch, message, status):
    def fail(*a, **kw):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(store, "authenticate", fail)
    st, body, _ = server("GET", "/v1/items", tokens["agent-a"])
    assert st == status and body["error"]["code"] == "unavailable"


def test_publish_goes_on_past_a_closed_loop(store):
    b = Broadcaster(store)
    dead = asyncio.new_event_loop()
    dead.close()
    got = []

    class Live:
        def call_soon_threadsafe(self, fn, queue, ev):
            got.append(ev[1])

    b._subscribers.update({(dead, asyncio.Queue()), (Live(), asyncio.Queue())})
    b.publish("track", {"id": "release"})
    assert got == ["track"] and len(b._subscribers) == 1


def test_timestamps_at_the_edge_of_the_calendar(server, tokens, store, who, tracks):
    from waypoint.recurrences import Recurrences
    from waypoint.timeutil import parse_ts
    for value in ("9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00"):
        with pytest.raises(ValueError):
            parse_ts(value)
    st, body, _ = server("POST", "/v1/items", tokens["agent-a"],
                         {"title": "x", "track": "release", "kind": "task", "due_at": "9999-12-31T23:00:00-05:00"})
    assert st == 400 and body["error"]["field"] == "due_at"
    Recurrences.of(store).create(who("agent-a"), {"track": "release", "title": "Daily", "schedule": {"daily": "09:00"}})
    st, body, _ = server("GET", "/v1/views/timeline?from=9999-12-31T00:00:00Z&to=9999-12-31T23:59:59Z",
                         tokens["agent-a"])
    assert st == 200 and [u["at"] for u in body["upcoming"]] == ["9999-12-31T08:00:00Z"]
