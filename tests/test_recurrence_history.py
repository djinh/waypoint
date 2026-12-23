"""Recurrence history returned by GET /v1/recurrences/{id}."""

from __future__ import annotations

import json

from waypoint import monitor
from waypoint.recurrences import Recurrences
from waypoint.scheduler import Scheduler
from waypoint.schema import validator

DAILY = {"daily": "09:00"}


def body(**kw):
    return {"track": "release", "title": "Morning review", "schedule": DAILY, **kw}


def valid(name: str, payload) -> None:
    errors = list(validator(name).iter_errors(payload))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors[:3]]


def test_new_recurrence_has_created_event(server, tokens, tracks):
    st, created, _ = server("POST", "/v1/recurrences", tokens["agent-a"], body())
    assert st == 201 and "history" not in created
    valid("Recurrence", created)
    st, detail, _ = server("GET", f"/v1/recurrences/{created['id']}", tokens["pages"])
    assert st == 200
    valid("RecurrenceDetail", detail)
    assert list(validator("Recurrence").iter_errors(detail))  # Recurrence rejects history
    assert detail["history"] == [
        {"at": created["created_at"], "by": "agent-a", "event": "created", "changes": None, "note": None},
    ]


def test_changes_and_pause_appear_in_history_oldest_first(server, tokens, tracks, clock):
    st, r, _ = server("POST", "/v1/recurrences", tokens["agent-a"], body())
    assert st == 201
    clock.advance(minutes=5)
    st, changed, _ = server("PATCH", f"/v1/recurrences/{r['id']}", tokens["agent-a"],
                            {"title": "Evening review", "window": "2h"})
    assert st == 200 and "history" not in changed
    valid("Recurrence", changed)
    clock.advance(minutes=5)
    st, paused, _ = server("PATCH", f"/v1/recurrences/{r['id']}", tokens["agent-a"], {"state": "paused"})
    assert st == 200 and "history" not in paused
    valid("Recurrence", paused)
    st, detail, _ = server("GET", f"/v1/recurrences/{r['id']}", tokens["pages"])
    assert st == 200
    valid("RecurrenceDetail", detail)
    history = detail["history"]
    assert [h["event"] for h in history] == ["created", "changed", "changed"]
    assert [h["at"] for h in history] == sorted(h["at"] for h in history)
    assert history[1]["by"] == "agent-a" and history[1]["note"] is None
    assert history[1]["changes"] == {"title": ["Morning review", "Evening review"], "window": ["1h", "2h"]}
    assert history[2]["by"] == "agent-a" and history[2]["note"] is None
    assert history[2]["changes"] == {"state": ["active", "paused"]}


def test_checkin_without_open_occurrence_is_in_history(server, tokens, tracks, clock):
    st, r, _ = server("POST", "/v1/recurrences", tokens["coordinator"],
                      body(owner="coordinator", checkin=True, checkin_by="agent-c"))
    assert st == 201
    clock.advance(minutes=5)
    st, ci, _ = server("POST", f"/v1/recurrences/{r['id']}/checkin", tokens["agent-c"],
                       {"result": "ok", "note": "backup ok, 41 MB"})
    assert st == 200 and ci["occurrence"] is None and "history" not in ci["recurrence"]
    valid("Checkin", ci)
    clock.advance(minutes=5)
    long_note = "word " * 39 + "words"  # 200 chars, the maximum Note length
    st, ci2, _ = server("POST", f"/v1/recurrences/{r['id']}/checkin", tokens["agent-c"],
                        {"result": "failed", "note": long_note})
    assert st == 200 and ci2["occurrence"] is None and "history" not in ci2["recurrence"]
    valid("Checkin", ci2)
    st, detail, _ = server("GET", f"/v1/recurrences/{r['id']}", tokens["pages"])
    assert st == 200
    valid("RecurrenceDetail", detail)
    history = detail["history"]
    assert [h["event"] for h in history] == ["created", "checkin", "checkin"]
    assert history[1]["by"] == "agent-c" and history[1]["changes"] is None
    assert history[1]["note"] == "ok with no open occurrence: backup ok, 41 MB"
    assert history[2]["by"] == "agent-c" and history[2]["changes"] is None
    assert history[2]["note"] == f"failed with no open occurrence: {long_note}"


def test_scheduler_events_appear_in_history(server, store, tokens, tracks, clock):
    store.settings.outage_seconds = 10**9
    st, r, _ = server("POST", "/v1/recurrences", tokens["agent-a"],
                      body(schedule={"every": "15m"}, overlap="skip"))
    assert st == 201
    sched = Scheduler(store)
    clock.advance(minutes=15)
    sched.run_pass()
    clock.advance(minutes=15)
    sched.run_pass()
    st, detail, _ = server("GET", f"/v1/recurrences/{r['id']}", tokens["pages"])
    assert st == 200
    valid("RecurrenceDetail", detail)
    assert [h["event"] for h in detail["history"]] == ["created", "occurred", "skipped"]
    assert detail["history"][1]["by"] is None and detail["history"][1]["note"].startswith("W-1 for ")
    assert detail["history"][2]["by"] is None and "W-1 still open" in detail["history"][2]["note"]


def test_a_long_history_is_cut_to_the_newest_200_and_the_backup_keeps_all(server, store, tokens, tracks, who, tmp_path):
    """It is never trimmed: a recurrence that runs every 15 minutes would outgrow the client's limit in three years."""
    recs = Recurrences.of(store)
    rid = recs.create(who("agent-a"), body())["id"]

    def shown():
        st, detail, _ = server("GET", f"/v1/recurrences/{rid}", tokens["pages"])
        assert st == 200
        valid("RecurrenceDetail", detail)
        return detail["history"]

    for i in range(199):
        recs.patch(who("agent-a"), rid, {"note": f"change {i}"})
    assert len(shown()) == 200 and shown()[0]["event"] == "created"
    for i in range(199, 230):
        recs.patch(who("agent-a"), rid, {"note": f"change {i}"})
    assert [h["changes"]["note"][1] for h in shown()] == [f"change {i}" for i in range(30, 230)]
    _, exported = monitor.backup(store, tmp_path / "backup")
    [kept] = json.loads(exported.read_text(encoding="utf-8"))["recurrences"]
    assert [h["event"] for h in kept["history"]] == ["created"] + ["changed"] * 230
    assert kept["history"][-200:] == shown()


def test_list_post_and_patch_answers_have_no_history(server, tokens, tracks):
    st, created, _ = server("POST", "/v1/recurrences", tokens["agent-a"], body())
    assert st == 201 and "history" not in created
    valid("Recurrence", created)
    st, listed, _ = server("GET", "/v1/recurrences", tokens["pages"])
    assert st == 200 and len(listed["recurrences"]) == 1 and "history" not in listed["recurrences"][0]
    valid("RecurrenceList", listed)
    st, patched, _ = server("PATCH", f"/v1/recurrences/{created['id']}", tokens["agent-a"], {"note": "updated"})
    assert st == 200 and "history" not in patched
    valid("Recurrence", patched)


def test_unknown_id_is_still_404(server, tokens, tracks):
    for bad in ("R-999", "R-01", "W-1", "nonsense"):
        st, out, _ = server("GET", f"/v1/recurrences/{bad}", tokens["agent-a"])
        assert st == 404 and out["error"]["code"] == "not_found"
        valid("Error", out)
