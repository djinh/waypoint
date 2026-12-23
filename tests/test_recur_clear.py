"""Clearing a recurrence's note or label with '' from `wp recur` and the `wp_recur` MCP tool."""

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


def test_wp_recur_clears_and_sets_note_and_label(run, tracks, store):
    rec = Recurrences.of(store)
    code, _, _ = run("agent-a", "recur", "add", "Morning review", "--track", "release",
                     "--schedule", "daily 09:00", "--label", "review", "--note", "check logs")
    assert code == 0
    assert rec.get("R-1")["label"] == "review" and rec.get("R-1")["note"] == "check logs"

    code, _, _ = run("agent-a", "recur", "update", "R-1", "--note", "")
    assert code == 0
    assert rec.get("R-1")["note"] is None and rec.get("R-1")["label"] == "review"

    code, _, _ = run("agent-a", "recur", "update", "R-1", "--label", "")
    assert code == 0
    assert rec.get("R-1")["label"] is None and rec.get("R-1")["note"] is None

    code, _, _ = run("agent-a", "recur", "update", "R-1", "--label", "daily", "--note", "back again")
    assert code == 0
    assert rec.get("R-1")["label"] == "daily" and rec.get("R-1")["note"] == "back again"


def test_wp_recur_add_with_empty_note_or_label(run, tracks, store):
    rec = Recurrences.of(store)
    code, _, _ = run("agent-a", "recur", "add", "Nightly check", "--track", "release",
                     "--schedule", "daily 09:00", "--label", "", "--note", "")
    assert code == 0
    assert rec.get("R-1")["label"] is None and rec.get("R-1")["note"] is None


def test_mcp_recur_clears_and_sets_note_and_label(server, tokens, tracks, store):
    rec = Recurrences.of(store)
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    err, _ = call(a, "wp_recur", title="Morning review", track="release", schedule="daily 09:00",
                  label="review", note="check logs")
    assert not err
    assert rec.get("R-1")["label"] == "review" and rec.get("R-1")["note"] == "check logs"

    err, _ = call(a, "wp_recur", id="R-1", note="")
    assert not err
    assert rec.get("R-1")["note"] is None and rec.get("R-1")["label"] == "review"

    err, _ = call(a, "wp_recur", id="R-1", label="")
    assert not err
    assert rec.get("R-1")["label"] is None and rec.get("R-1")["note"] is None

    err, _ = call(a, "wp_recur", id="R-1", label="daily", note="back again")
    assert not err
    assert rec.get("R-1")["label"] == "daily" and rec.get("R-1")["note"] == "back again"


def test_mcp_recur_create_with_empty_note_or_label(server, tokens, tracks, store):
    rec = Recurrences.of(store)
    a = build(WaypointClient(server.base, tokens["agent-a"], timeout=10), "agent-a")
    err, _ = call(a, "wp_recur", title="Nightly check", track="release", schedule="daily 09:00", label="", note="")
    assert not err
    assert rec.get("R-1")["label"] is None and rec.get("R-1")["note"] is None
