"""Arguments that would otherwise be dropped or misread: --until without --when, state on recurrence
create, and a day where a time is wanted."""

from __future__ import annotations

import io

import pytest

from waypoint import wp
from waypoint.client import WaypointClient
from waypoint.mcp_server import build
from waypoint.present import InputError, to_condition, to_end, to_ts, to_wake, to_when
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


# ---------------------------------------------------------------------- a day where a time is wanted


def local_ts(text: str) -> str:
    return to_ts(text)  # this machine's zone, whatever it is


def test_a_day_as_due_means_its_end(run, server, tokens, tracks, store):
    end = local_ts("2026-03-12T23:59:59")
    assert run("agent-a", "add", "Report", "--track", "release", "--due", "2026-03-12")[0] == 0
    assert run("agent-a", "add", "Report 2", "--track", "release")[0] == 0
    assert run("agent-a", "update", "W-2", "--due", " 2026-03-12 ")[0] == 0
    mcp = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    assert not call(mcp, "wp_add", title="Report 3", track="release", due="2026-03-12")[0]
    assert not call(mcp, "wp_add", title="Report 4", track="release")[0]
    assert not call(mcp, "wp_update", id="W-4", due="2026-03-12")[0]
    assert [store.get_item(f"W-{n}")["due_at"] for n in (1, 2, 3, 4)] == [end] * 4
    # a time stays the time it is, midnight included
    assert run("agent-a", "update", "W-1", "--due", "2026-03-12T00:00")[0] == 0
    assert store.get_item("W-1")["due_at"] == local_ts("2026-03-12T00:00:00")


def test_a_day_as_due_and_until_everywhere(run, server, tokens, tracks, store):
    """The other places that take a due time or an end: a question to a person, and a running item."""
    end = local_ts("2026-03-12T23:59:59")
    mcp = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    for n in range(4):
        assert run("agent-a", "add", f"Work {n}", "--track", "release")[0] == 0
    assert run("agent-a", "ask", "alice", "Q", "Which?", "--for", "W-1", "--due", "2026-03-12")[0] == 0
    assert run("agent-a", "ask", "alice", "Q", "Which?", "--track", "release", "--due", "2026-03-12")[0] == 0
    assert not call(mcp, "wp_ask", human="alice", title="Q", question="Which?", for_item="W-2", due="2026-03-12")[0]
    assert not call(mcp, "wp_ask", human="alice", title="Q", question="Which?", track="release", due="2026-03-12")[0]
    asked = [i for i in store.items() if i["owner"] == "alice"]
    assert [i["due_at"] for i in asked] == [end] * 4
    assert run("agent-a", "add", "Runs", "--track", "release", "--running-until", "2026-03-12")[0] == 0
    assert run("agent-a", "update", "W-3", "--state", "running", "--running-until", "2026-03-12")[0] == 0
    assert not call(mcp, "wp_add", title="Runs too", track="release", running_until="2026-03-12")[0]
    assert not call(mcp, "wp_update", id="W-4", state="running", running_until="2026-03-12")[0]
    assert [i["running_until"] for i in store.items() if i["state"] == "running"] == [end] * 4


def test_a_day_as_the_end_of_a_window_or_a_run_means_its_end():
    assert to_when("2026-03-12T14:00", "2026-03-13")["end"] == local_ts("2026-03-13T23:59:59")
    assert to_when("2026-03-12", "2026-03-13") == {"start": "2026-03-12", "end": "2026-03-13", "precision": "day"}
    assert to_end("20260312") == to_end("2026-03-12") == local_ts("2026-03-12T23:59:59")
    assert to_end("2026-03-12T14:00:00Z") == "2026-03-12T14:00:00Z"


@pytest.mark.parametrize("value", ["2026-03-12Z", "2026-03-12z", "2026-03-12+05:30", "2026-03-12-05:00",
                                   "2026-03-12+01", "20260312Z", " 2026-03-12+0100 ", "2026-03-12 +01:00",
                                   "2026-03-12T+01:00", "2026-03-12 Z", "2026-03-12TZ", "2026-03-12T-0500"])
def test_a_day_with_a_zone_is_refused_not_misread(value):
    for read in (to_ts, to_end, to_wake, to_condition, lambda v: to_when(v, None), lambda v: to_when("2026-03-11T09:00", v)):
        with pytest.raises(InputError, match="is a day with a zone; give a time too, e.g. 2026-?03-?12T09:00[Z+-]"):
            read(value)


@pytest.mark.parametrize("value", ["2026-03-12x09:00", "2026-03-12_09:00", "2026-W11-4Z", "2026-03-12-", "2026-03", "Z", "",
                                   "2026-03-12T", "2026-03-12  +01:00"])
def test_only_a_t_or_a_space_goes_between_day_and_time(value):
    with pytest.raises(InputError, match="not a time"):
        to_ts(value)


def test_times_with_and_without_a_zone():
    want = "2026-03-12T08:00:00Z"
    for v in ("2026-03-12T08:00Z", "2026-03-12 08:00Z", "2026-03-12t08:00z", "2026-03-12T09:00+01:00",
              "2026-03-12 03:00:00-05:00", "20260312T0800Z", " 2026-03-12T08:00:00.5Z "):
        assert to_ts(v) == want, v
    assert to_ts("2026-03-12") == to_ts("2026-03-12T00:00") == to_ts("2026-03-12 00:00:00")


def test_the_suggested_time_is_accepted(run, tracks, store):
    code, out, err = run("agent-a", "add", "Look", "--track", "release", "--wake", "2026-03-12+05:30")
    assert code == 2 and out == "" and store.items() == []
    assert run("agent-a", "add", "Look", "--track", "release", "--wake", err.rsplit("e.g. ", 1)[1])[0] == 0
    assert store.get_item("W-1")["wake_at"] == "2026-03-12T03:30:00Z"


def test_a_day_as_wake_is_refused(run, server, tokens, tracks, store):
    code, out, err = run("agent-a", "add", "Look", "--track", "release", "--wake", "2026-03-12")
    assert code == 2 and out == "" and "2026-03-12 is a day; give a time too, e.g. 2026-03-12T09:00" in err
    mcp = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    failed, text = call(mcp, "wp_add", title="Look", track="release", wake="2026-03-12")
    assert failed and "is a day; give a time too" in text
    assert store.items() == []
    assert run("agent-a", "add", "Look", "--track", "release")[0] == 0
    assert run("agent-a", "update", "W-1", "--wake", "2026-03-12")[0] == 2
    assert call(mcp, "wp_update", id="W-1", wake="2026-03-12")[0]
    assert store.get_item("W-1")["wake_at"] is None
