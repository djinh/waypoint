"""wp against a real server on 127.0.0.1: items, ask, tracks, clients, exit codes, no tokens printed."""

from __future__ import annotations

import io
import json
import stat

import pytest

from waypoint import wp
from waypoint.client import WaypointClient


@pytest.fixture
def run(server, tokens, tmp_path, monkeypatch):
    for k in ("WAYPOINT_URL", "WAYPOINT_TOKEN_FILE", "WAYPOINT_NAME"):
        monkeypatch.delenv(k, raising=False)

    def go(who, *argv):
        tf = tmp_path / f"{who}.token"
        if not tf.exists():
            tf.write_text(tokens[who] + "\n")
        out, err = io.StringIO(), io.StringIO()
        code = wp.main(["--url", server.base, "--token-file", str(tf), "--name", who, *argv], out, err)
        text = out.getvalue() + err.getvalue()
        for t in tokens.values():
            assert t not in text
        return code, out.getvalue().strip(), err.getvalue().strip()

    return go


def test_add_ls_done(run, tracks):
    code, out, _ = run("agent-a", "add", "Release notes for 2.4", "--track", "release", "--due",
                       "2026-03-10T11:00:00Z", "--note", "draft")
    assert code == 0 and out.startswith("W-1 [next] Release notes for 2.4 (agent-a, release)")
    run("agent-b", "add", "Production release", "--track", "release", "--waits-on", "W-1")
    code, out, _ = run("alice", "ls", "--track", "release")
    assert out.splitlines()[1].startswith("W-2 [waiting] Production release") and "waits on W-1" in out
    code, out, _ = run("agent-a", "mine")
    assert out.startswith("W-1 [next]")
    code, out, _ = run("agent-a", "--json", "done", "W-1", "released 14:02")
    assert code == 0 and json.loads(out)["state"] == "done"
    code, out, _ = run("agent-b", "ls", "--state", "next")
    assert out.startswith("W-2 [next]")


def test_update_drop_show(run, tracks):
    run("agent-a", "add", "Hotfix", "--track", "release", "--wake", "2026-03-10T12:00:00Z")
    code, out, _ = run("agent-a", "update", "W-1", "--state", "running", "--note", "building", "--wake", "")
    assert code == 0 and "[running]" in out and "wake" not in out
    code, out, _ = run("agent-a", "drop", "W-1", "folded into 2.4")
    assert "[dropped]" in out
    code, out, _ = run("alice", "show", "W-1")
    assert "agent-a changed: folded into 2.4" in out


def test_ask(run, tracks, store):
    run("agent-b", "add", "Migration tool", "--track", "infra")
    for _ in range(2):
        code, out, _ = run("agent-b", "ask", "alice", "Choose the strategy", "Online or offline?",
                           "--option", "online", "--option", "offline", "--recommend", "online", "--for", "W-1")
        assert code == 0 and out.endswith("W-1 waits on it.")
    assert len(store.items()) == 2
    code, out, _ = run("alice", "ls", "--waiting-on", "alice")
    assert out.startswith("W-1 [waiting] Migration tool")


def test_a_question_with_no_item_waiting(run, tracks, store):
    code, out, _ = run("agent-b", "ask", "alice", "Choose the strategy", "Online or offline?", "--track", "release",
                       "--due", "2026-03-12T09:00:00Z")
    assert code == 0 and out.startswith("W-1 [next] Choose the strategy (alice, release)")
    it = store.get_item("W-1")
    assert (it["kind"], it["owner"], it["due_at"]) == ("decision", "alice", "2026-03-12T09:00:00Z")
    assert it["question"]["text"] == "Online or offline?"


def test_a_question_on_another_track_with_a_due_time(run, tracks, store):
    run("agent-b", "add", "Migration tool", "--track", "infra")
    code, _, _ = run("agent-b", "ask", "alice", "Choose", "Online?", "--for", "W-1", "--track", "release",
                     "--due", "2026-03-12T09:00:00Z")
    it = store.get_item("W-2")
    assert code == 0 and (it["track"], it["due_at"]) == ("release", "2026-03-12T09:00:00Z")


def test_owner_when_and_links(run, tracks, store):
    code, out, _ = run("coordinator", "add", "Cutover", "--track", "release", "--kind", "event", "--owner", "agent-a",
                       "--when", "2026-03-12", "--until", "2026-03-13", "--link", "https://ci.example.org/run/7")
    assert code == 0 and "(agent-a, release)" in out and "when 2026-03-12–2026-03-13" in out
    assert store.get_item("W-1")["when"] == {"start": "2026-03-12", "end": "2026-03-13", "precision": "day"}
    assert "link: https://ci.example.org/run/7" in run("agent-a", "show", "W-1")[1]
    assert run("agent-a", "update", "W-1", "--when", "2026-03-12T15:00:00+01:00")[0] == 0
    assert store.get_item("W-1")["when"] == {"start": "2026-03-12T14:00:00Z", "end": None, "precision": "minute"}


def test_an_empty_when_clears_it(run, tracks, store):
    run("agent-a", "add", "Soak", "--track", "release", "--when", "2026-03-12")
    assert run("agent-a", "update", "W-1", "--when", "")[0] == 0
    assert store.get_item("W-1")["when"] is None


def test_running_until_on_an_update(run, tracks, store):
    run("agent-a", "add", "Build", "--track", "release")
    code, _, _ = run("agent-a", "update", "W-1", "--state", "running", "--running-until", "2026-03-10T12:00:00Z")
    it = store.get_item("W-1")
    assert code == 0 and (it["state"], it["running_until"]) == ("running", "2026-03-10T12:00:00Z")


def test_a_cut_list_says_so(run, tracks, monkeypatch):
    real = WaypointClient.request

    def one(self, method, path, body=None, query=None, timeout=None):
        return real(self, method, path, body, {**query, "limit": 1} if method == "GET" else query, timeout)

    run("agent-a", "add", "A", "--track", "release")
    assert "narrow the filter" not in run("agent-a", "ls")[1]
    run("agent-a", "add", "B", "--track", "release")
    monkeypatch.setattr(WaypointClient, "request", one)
    assert run("agent-a", "ls")[1].splitlines()[1:] == ["(more; narrow the filter)"]


@pytest.mark.parametrize("argv, message", [
    (("update", "W-1"), "nothing to change"),
    (("update", "W-1", "--waits-on", "W-2", "--remove-waits-on", "W-3"), "not both"),
    (("ask", "alice", "Choose", "Online?"), "give --for"),
])
def test_what_wp_refuses_before_it_asks_waypoint(run, tracks, store, argv, message):
    run("agent-a", "add", "A", "--track", "release")
    version = store.get_item("W-1")["version"]
    code, out, err = run("agent-a", *argv)
    assert code == 2 and out == "" and message in err
    assert len(store.items()) == 1 and store.get_item("W-1")["version"] == version


def test_mine_needs_a_name_and_a_token_that_can_be_read(tmp_path, monkeypatch):
    for k in ("WAYPOINT_URL", "WAYPOINT_TOKEN_FILE", "WAYPOINT_NAME"):
        monkeypatch.delenv(k, raising=False)
    tf = tmp_path / "t.token"

    def go():
        err = io.StringIO()
        code = wp.main(["--url", "http://127.0.0.1:9", "--token-file", str(tf), "mine"], io.StringIO(), err)
        return code, err.getvalue().strip()

    assert go() == (2, "wp: cannot read the token file")  # missing
    tf.write_text("\n")
    tf.chmod(0o600)
    assert go() == (2, "wp: cannot read the token file")  # empty
    tf.write_text("t0ken\n")
    assert go() == (2, "wp: wp mine needs WAYPOINT_NAME or --name")


def test_exit_codes(run, tracks, server, tmp_path):
    code, _, err = run("agent-a", "update", "W-99", "--note", "x")
    assert code == 1 and err == "wp: not_found: no such item"
    code, _, err = run("agent-a", "add", "x", "--track", "release", "--due", "next week")
    assert code == 2 and "not a time" in err
    code, _, err = run("agent-a", "show", "W-1/../clients")
    assert code == 2 and "not an item id" in err
    run("agent-a", "add", "A", "--track", "release")
    run("agent-a", "add", "B", "--track", "release", "--waits-on", "W-1")
    code, _, err = run("agent-a", "update", "W-1", "--add-waits-on", "W-2")
    assert code == 1 and err == "wp: loop: the conditions would close a loop: W-1 → W-2 → W-1"
    out, errs = io.StringIO(), io.StringIO()
    tf = tmp_path / "agent-a.token"
    assert wp.main(["--url", "http://127.0.0.1:9", "--token-file", str(tf), "ls"], out, errs) == 3
    assert errs.getvalue().strip() == "wp: Waypoint unavailable"
    assert wp.main(["--url", server.base, "ls"], out, errs) == 2  # no token


def test_a_busy_waypoint_exits_3(tmp_path):
    """waypointd answers a busy database with 503 and a JSON body: that is "unavailable" (3), not a
    refusal (1)."""
    import http.server
    import threading

    class Busy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"error": {"code": "unavailable", "message": "try again shortly"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Busy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        tf = tmp_path / "t.token"
        tf.write_text("t0ken\n")
        tf.chmod(0o600)
        out, errs = io.StringIO(), io.StringIO()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        assert wp.main(["--url", url, "--token-file", str(tf), "ls"], out, errs) == 3
        assert errs.getvalue().strip() == "wp: Waypoint unavailable"
    finally:
        srv.shutdown()
        srv.server_close()


def test_tracks(run):
    code, out, _ = run("agent-a", "track", "put", "release", "--title", "Release 2.4", "--lead", "agent-a")
    assert code == 0 and out == "release: Release 2.4"
    code, out, _ = run("agent-b", "track", "put", "release", "--title", "Mine now")
    assert code == 1
    code, out, _ = run("pages", "tracks")
    assert out == "release: Release 2.4 (lead agent-a)"


def test_clients(run, tmp_path, server):
    newfile = tmp_path / "agent-d.token"
    code, out, err = run("coordinator", "client", "add", "agent-d", "--role", "agent", "--deliverer", "host-1",
                         "--token-file", str(newfile))
    # stdout stays empty: the status goes to stderr, so a script capturing stdout gets nothing extra
    assert code == 0 and out == "" and err.splitlines()[0] == "agent-d (agent) · via host-1"
    assert stat.S_IMODE(newfile.stat().st_mode) == 0o600
    token = newfile.read_text().strip()
    assert token not in out
    code, _, err = run("coordinator", "client", "add", "agent-e", "--role", "agent", "--token-file", str(newfile))
    assert code == 2 and "exists already" in err
    code, out, _ = run("agent-a", "client", "ls")
    assert code == 1
    rotated = tmp_path / "agent-d.new"
    code, out, err = run("alice", "client", "rotate", "agent-d", "--token-file", str(rotated))
    assert code == 0 and rotated.read_text().strip() != token
    assert out == "" and "token written to" in err
    code, out, _ = run("alice", "--json", "client", "rotate", "agent-d", "--token-file", str(tmp_path / "j"))
    assert code == 0 and json.loads(out)["name"] == "agent-d" and "token" not in json.loads(out)
    code, out, _ = run("alice", "client", "route", "agent-d", "-")
    assert out == "agent-d (agent)"
    code, out, _ = run("alice", "client", "retire", "agent-d")
    assert out.endswith("retired")
    code, out, _ = run("coordinator", "client", "ls")
    assert "agent-d (agent) · retired" in out


def test_client_ls_shows_labels_and_when_a_deliverer_last_fetched(run, tmp_path, server, tokens):
    code, _, err = run("coordinator", "client", "add", "agent-d", "--role", "agent", "--label", "Build agent",
                       "--token-file", str(tmp_path / "agent-d.token"))
    assert code == 0 and err.splitlines()[0] == "agent-d (agent) · Build agent"
    assert "last fetch" not in run("coordinator", "client", "ls")[1]
    assert server("GET", "/v1/deliveries?wait=0", tokens["host-1"])[0] == 200
    [line] = [x for x in run("coordinator", "client", "ls")[1].splitlines() if "last fetch" in x]
    assert line.startswith("host-1 (deliverer) · Host-1 · last fetch ")


def test_a_token_file_that_cant_be_written_changes_nothing(run, tmp_path):
    """The file is made before Waypoint is asked: a wrong path costs no client its working token."""
    nowhere = str(tmp_path / "no" / "such" / "folder.token")
    for argv in (("add", "agent-d", "--role", "agent"), ("rotate", "agent-a")):
        code, _, err = run("coordinator", "client", *argv, "--token-file", nowhere)
        assert code == 2 and err == "wp: cannot write the token file"
    assert "agent-d" not in run("coordinator", "client", "ls")[1]
    assert run("agent-a", "ls")[0] == 0  # its token still works


def test_health(server):
    out = io.StringIO()
    assert wp.main(["--url", server.base, "health"], out, io.StringIO()) == 0
    assert out.getvalue().startswith("ok ")


def test_a_full_disk_while_rotating_keeps_the_old_token(run, tmp_path, monkeypatch):
    """The room for the token is written and synced before Waypoint is asked: a full disk fails
    then (here: the sync of that room), and the old token still works."""
    import errno
    import os

    from waypoint import server as srv_mod

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(srv_mod.os, "fsync", full)
    target = str(tmp_path / "new.token")
    code, _, err = run("coordinator", "client", "rotate", "agent-a", "--token-file", target)
    monkeypatch.undo()
    assert code == 2 and err == "wp: cannot write the token file"
    assert not os.path.exists(target)
    assert run("agent-a", "ls")[0] == 0  # its token was never changed


def test_a_rotated_token_file_holds_just_the_token(run, tmp_path):
    target = tmp_path / "new.token"
    code, _, _ = run("coordinator", "client", "rotate", "agent-a", "--token-file", str(target))
    assert code == 0
    text = target.read_text()
    assert text.endswith("\n") and text.count("\n") == 1 and len(text.strip()) == 43



def test_a_failure_after_the_token_changed_keeps_the_file(tmp_path, monkeypatch):
    """Once Waypoint has issued the new token, the file is its only copy: never removed."""
    import errno
    import os

    from waypoint import server as srv_mod
    calls = []

    def second_fails(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(srv_mod.os, "fsync", second_fails)
    target = tmp_path / "new.token"
    with pytest.raises(OSError):
        srv_mod.issue_token(str(target), lambda: "T" * 43)
    monkeypatch.undo()
    assert target.read_text() == "T" * 43 + "\n"



def test_wp_says_so_when_the_token_changed_but_the_file_failed(run, tmp_path, monkeypatch):
    import errno

    from waypoint import server as srv_mod
    calls = []

    def second_fails(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(srv_mod.os, "fsync", second_fails)
    target = tmp_path / "new.token"
    code, _, err = run("coordinator", "client", "rotate", "agent-a", "--token-file", str(target))
    monkeypatch.undo()
    assert code == 2 and "the token was changed" in err and "only copy" in err
    assert target.exists()
