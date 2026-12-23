"""Refusing arguments that would otherwise be dropped: --until without --when, and state on recurrence create."""

from __future__ import annotations

import io

import pytest

from waypoint import wp
from waypoint.client import WaypointClient
from waypoint.mcp_server import build
from waypoint.recurrences import Recurrences

from test_mcp import call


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


@pytest.mark.parametrize("argv", [
    ("add", "Cutover", "--track", "release", "--until", "2026-03-13"),
    ("add", "Cutover", "--track", "release", "--when", "", "--until", "2026-03-13"),
])
def test_wp_add_refuses_until_without_when(run, tracks, store, argv):
    code, out, err = run("agent-a", *argv)
    assert code == 2 and out == "" and "--until needs --when" in err
    assert store.items() == []


@pytest.mark.parametrize("argv", [
    ("update", "W-1", "--note", "n", "--until", "2026-03-13"),
    ("update", "W-1", "--until", "2026-03-13"),
    ("update", "W-1", "--when", "", "--until", "2026-03-13"),
])
def test_wp_update_refuses_until_without_when(run, tracks, store, argv):
    assert run("agent-a", "add", "Cutover", "--track", "release", "--when", "2026-03-12")[0] == 0
    before = store.get_item("W-1")
    code, out, err = run("agent-a", *argv)
    assert code == 2 and out == "" and "--until needs --when" in err
    after = store.get_item("W-1")
    assert after["version"] == before["version"] and after["note"] is None and after["when"] == before["when"]


def test_wp_when_with_until_and_empty_until_still_work(run, tracks, store):
    code, _, _ = run("agent-a", "add", "Cutover", "--track", "release", "--when", "2026-03-12", "--until", "2026-03-13")
    assert code == 0
    assert store.get_item("W-1")["when"] == {"start": "2026-03-12", "end": "2026-03-13", "precision": "day"}

    code, _, _ = run("agent-a", "update", "W-1", "--when", "2026-03-14", "--until", "2026-03-15")
    assert code == 0
    assert store.get_item("W-1")["when"] == {"start": "2026-03-14", "end": "2026-03-15", "precision": "day"}

    code, _, _ = run("agent-a", "add", "Plain", "--track", "release", "--until", "")
    assert code == 0 and store.get_item("W-2")["when"] is None

    code, _, _ = run("agent-a", "update", "W-2", "--note", "noted", "--until", "")
    assert code == 0 and store.get_item("W-2")["note"] == "noted"

    code, _, _ = run("agent-a", "update", "W-1", "--when", "", "--until", "")
    assert code == 0 and store.get_item("W-1")["when"] is None


@pytest.mark.parametrize("extra", [
    {"until": "2026-03-13"},
    {"when": "", "until": "2026-03-13"},
])
def test_mcp_add_refuses_until_without_when(server, tokens, tracks, store, extra):
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    err, text = call(a, "wp_add", title="Cutover", track="release", **extra)
    assert err and "until needs when" in text
    assert store.items() == []


@pytest.mark.parametrize("extra", [
    {"note": "n", "until": "2026-03-13"},
    {"until": "2026-03-13"},
    {"when": "", "until": "2026-03-13"},
])
def test_mcp_update_refuses_until_without_when(server, tokens, tracks, store, extra):
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    assert not call(a, "wp_add", title="Cutover", track="release", when="2026-03-12")[0]
    before = store.get_item("W-1")
    err, text = call(a, "wp_update", id="W-1", **extra)
    assert err and "until needs when" in text
    after = store.get_item("W-1")
    assert after["version"] == before["version"] and after["note"] is None and after["when"] == before["when"]


def test_mcp_when_with_until_and_empty_until_still_work(server, tokens, tracks, store):
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    err, _ = call(a, "wp_add", title="Cutover", track="release", when="2026-03-12", until="2026-03-13")
    assert not err
    assert store.get_item("W-1")["when"] == {"start": "2026-03-12", "end": "2026-03-13", "precision": "day"}

    err, _ = call(a, "wp_update", id="W-1", when="2026-03-14", until="2026-03-15")
    assert not err
    assert store.get_item("W-1")["when"] == {"start": "2026-03-14", "end": "2026-03-15", "precision": "day"}

    err, _ = call(a, "wp_add", title="Plain", track="release", until="")
    assert not err and store.get_item("W-2")["when"] is None

    err, _ = call(a, "wp_update", id="W-2", note="noted", until="")
    assert not err and store.get_item("W-2")["note"] == "noted"

    err, _ = call(a, "wp_update", id="W-1", when="", until="")
    assert not err and store.get_item("W-1")["when"] is None


@pytest.mark.parametrize("state", ["paused", "active", "stopped"])
def test_mcp_recur_refuses_state_on_create(server, tokens, tracks, store, state):
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    err, text = call(a, "wp_recur", title="Morning review", track="release", schedule="daily 09:00", state=state)
    assert err and "state applies only when changing a recurrence" in text
    assert Recurrences.of(store).list(states=None) == []


def test_checks_happen_before_any_request(tmp_path, monkeypatch):
    def fail(self, *a, **kw):
        raise AssertionError("unexpected request to Waypoint")

    monkeypatch.setattr(WaypointClient, "request", fail)
    tf = tmp_path / "agent-a.token"
    tf.write_text("t0ken\n")
    tf.chmod(0o600)
    for argv in (
        ("add", "T", "--track", "release", "--until", "2026-03-13"),
        ("update", "W-1", "--remove-waits-on", "W-2", "--until", "2026-03-13"),
        ("update", "W-1", "--when", "", "--until", "2026-03-13"),
    ):
        out, err = io.StringIO(), io.StringIO()
        code = wp.main(["--url", "http://127.0.0.1:9", "--token-file", str(tf), *argv], out, err)
        assert code == 2 and out.getvalue() == "" and "--until needs --when" in err.getvalue()

    a = build(WaypointClient("http://127.0.0.1:9", "t0ken", timeout=2), "agent-a")
    for tool, kw, msg in (
        ("wp_add", {"title": "T", "track": "release", "until": "2026-03-13"}, "until needs when"),
        ("wp_update", {"id": "W-1", "note": "n", "until": "2026-03-13"}, "until needs when"),
        ("wp_recur", {"title": "R", "track": "release", "schedule": "daily 09:00", "state": "paused"},
         "state applies only when changing a recurrence"),
    ):
        err, text = call(a, tool, **kw)
        assert err and msg in text
