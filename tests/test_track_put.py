"""`wp track put` keeps fields not given on the command line, clears on '', and uses defaults for new tracks."""

from __future__ import annotations

import io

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
            tf.chmod(0o600)
        out, err = io.StringIO(), io.StringIO()
        code = wp.main(["--url", server.base, "--token-file", str(tf), "--name", who, *argv], out, err)
        return code, out.getvalue().strip(), err.getvalue().strip()

    return go


def track(store, tid: str) -> dict:
    [found] = [t for t in store.tracks(archived=True) if t["id"] == tid]
    return found


def test_rename_keeps_lead_note_and_order(run, store):
    assert run("alice", "track", "put", "release", "--title", "Release 2.4",
               "--lead", "agent-a", "--note", "main line", "--order", "10")[0] == 0
    code, out, _ = run("alice", "track", "put", "release", "--title", "Release 2.5")
    assert code == 0 and out == "release: Release 2.5"
    assert track(store, "release") == {
        "id": "release", "title": "Release 2.5", "lead": "agent-a", "note": "main line", "order": 10, "archived": False,
    }


def test_each_option_alone_changes_only_its_field(run, store):
    assert run("alice", "track", "put", "release", "--title", "Release 2.4",
               "--lead", "agent-a", "--note", "initial", "--order", "10")[0] == 0

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--lead", "agent-b")[0] == 0
    assert track(store, "release") == {
        "id": "release", "title": "Release 2.4", "lead": "agent-b", "note": "initial", "order": 10, "archived": False,
    }

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--note", "updated")[0] == 0
    assert track(store, "release") == {
        "id": "release", "title": "Release 2.4", "lead": "agent-b", "note": "updated", "order": 10, "archived": False,
    }

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--order", "25")[0] == 0
    assert track(store, "release") == {
        "id": "release", "title": "Release 2.4", "lead": "agent-b", "note": "updated", "order": 25, "archived": False,
    }


def test_empty_lead_and_note_clear_and_order_zero_sets_zero(run, store):
    assert run("alice", "track", "put", "release", "--title", "Release 2.4",
               "--lead", "agent-a", "--note", "keep me", "--order", "10")[0] == 0

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--note", "")[0] == 0
    assert track(store, "release")["note"] is None
    assert track(store, "release")["lead"] == "agent-a" and track(store, "release")["order"] == 10

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--lead", "")[0] == 0
    assert track(store, "release")["lead"] is None
    assert track(store, "release")["note"] is None and track(store, "release")["order"] == 10

    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--order", "0")[0] == 0
    assert track(store, "release")["order"] == 0
    assert track(store, "release")["lead"] is None and track(store, "release")["note"] is None


def test_new_track_gets_defaults(run, store):
    code, out, _ = run("alice", "track", "put", "fresh", "--title", "Fresh")
    assert code == 0 and out == "fresh: Fresh"
    assert track(store, "fresh") == {
        "id": "fresh", "title": "Fresh", "lead": None, "note": None, "order": 0, "archived": False,
    }


def test_archived_and_no_archived_keep_other_fields(run, store):
    assert run("alice", "track", "put", "ops", "--title", "Ops",
               "--lead", "agent-a", "--note", "runbooks", "--order", "7")[0] == 0

    assert run("alice", "track", "put", "ops", "--title", "Ops", "--archived")[0] == 0
    assert track(store, "ops") == {
        "id": "ops", "title": "Ops", "lead": "agent-a", "note": "runbooks", "order": 7, "archived": True,
    }

    assert run("alice", "track", "put", "ops", "--title", "Operations")[0] == 0
    assert track(store, "ops") == {
        "id": "ops", "title": "Operations", "lead": "agent-a", "note": "runbooks", "order": 7, "archived": True,
    }

    assert run("alice", "track", "put", "ops", "--title", "Operations", "--no-archived")[0] == 0
    assert track(store, "ops") == {
        "id": "ops", "title": "Operations", "lead": "agent-a", "note": "runbooks", "order": 7, "archived": False,
    }


def test_missing_keys_in_known_track_use_defaults(tmp_path, monkeypatch):
    sent = []

    def fake(self, method, path, body=None, query=None, timeout=None):
        sent.append((method, path, body, query))
        if method == "GET":
            return {"tracks": [{"id": "ops", "title": "Ops"}]}
        return {"id": "ops", **body}

    monkeypatch.setattr(WaypointClient, "request", fake)
    tf = tmp_path / "alice.token"
    tf.write_text("t0ken\n")
    tf.chmod(0o600)
    out, err = io.StringIO(), io.StringIO()
    code = wp.main(["--url", "http://127.0.0.1:9", "--token-file", str(tf),
                    "track", "put", "ops", "--title", "Operations"], out, err)
    assert code == 0 and err.getvalue() == ""
    assert sent[0] == ("GET", "/v1/tracks", None, {"archived": "true"})
    assert sent[1] == ("PUT", "/v1/tracks/ops",
                       {"title": "Operations", "lead": None, "note": None, "order": 0, "archived": False}, None)


def test_a_retired_lead_is_named_with_the_way_out(run, store):
    assert run("alice", "track", "put", "release", "--title", "Release 2.4", "--lead", "agent-c", "--order", "3")[0] == 0
    store.retire_client("agent-c")
    before = track(store, "release")
    code, out, err = run("alice", "track", "put", "release", "--title", "Release 2.5")
    assert code == 2 and out == "" and "release's lead agent-c is no longer" in err and "--lead ''" in err
    assert track(store, "release") == before
    # a lead given here keeps the API's own words
    code, _, err = run("alice", "track", "put", "release", "--title", "Release 2.5", "--lead", "nobody")
    assert code == 1 and "no such agent" in err
    assert run("alice", "track", "put", "release", "--title", "Release 2.5", "--lead", "")[0] == 0
    assert track(store, "release")["lead"] is None and track(store, "release")["order"] == 3
