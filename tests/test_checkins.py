"""Check-ins: a job on a timer reports each run; a run that isn't reported is late, climbs the ladder,
and shows in /v1/status."""

from __future__ import annotations

from datetime import datetime

import pytest

from waypoint.errors import ApiError
from waypoint.monitor import status
from waypoint.recurrences import Recurrences
from waypoint.scheduler import Scheduler


@pytest.fixture
def sched(store, tokens, tracks):
    store.settings.outage_seconds = 10**9
    for name in ("agent-a", "coordinator"):
        store.route(name, "host-1")
    return Scheduler(store)


@pytest.fixture
def rec(store, sched, who):
    r = Recurrences.of(store)
    # a nightly backup owned by the coordinator; the script checks in as agent-c
    r.create(who("coordinator"), {"track": "release", "title": "Nightly backup", "owner": "coordinator",
                                  "schedule": {"every": "1d", "from": "2026-03-10T03:00:00Z"}, "window": "1h",
                                  "checkin": True, "checkin_by": "agent-c", "overlap": "allow"})
    return r


def at(store, iso):
    store.clock.set(datetime.fromisoformat(iso.replace("Z", "+00:00")))


def test_ok_closes_the_oldest_open_occurrence(store, sched, rec, who):
    for day in ("11", "12"):  # two runs fall due; the first wasn't reported in time
        at(store, f"2026-03-{day}T03:00:00Z")
        sched.run_pass()
    got = rec.checkin(who("agent-c"), "R-1", {"result": "ok", "note": "backup ok, 41 MB"})
    assert got["occurrence"]["occurrence_at"] == "2026-03-11T03:00:00Z"  # the oldest, not the newest
    assert got["occurrence"]["state"] == "done" and got["occurrence"]["note"] == "backup ok, 41 MB"
    assert got["recurrence"]["open_occurrence"] == "W-2"
    h = rec.get("R-1", history=True)["history"][-1]
    assert h["by"] == "agent-c" and h["event"] == "checkin" and h["note"].startswith("ok: W-1")


def test_failed_drops_it_and_tells_the_owner(store, sched, rec, who):
    at(store, "2026-03-11T03:00:00Z")
    sched.run_pass()
    got = rec.checkin(who("agent-c"), "R-1", {"result": "failed", "note": "disk full"})
    assert got["occurrence"]["state"] == "dropped" and got["occurrence"]["note"] == "disk full"
    [m] = store.conn.execute("SELECT recipient, text FROM messages WHERE kind = 'recurring' AND text LIKE '%failed%'")
    assert m["recipient"] == "coordinator" and "disk full" in m["text"]


def test_a_checkin_with_nothing_open_is_recorded(store, sched, rec, who):
    got = rec.checkin(who("agent-c"), "R-1", {"result": "ok"})
    assert got["occurrence"] is None
    assert rec.get("R-1", history=True)["history"][-1]["note"] == "ok with no open occurrence"


def test_a_job_that_finishes_on_the_minute_finds_its_occurrence(store, sched, rec, who):
    """The occurrence of a check-in recurrence is made a few minutes early, so a job that starts at
    03:00 and reports at 03:00:02 closes it, whatever the pass timing."""
    at(store, "2026-03-11T02:54:59Z")
    sched.run_pass()
    assert rec.get("R-1")["open_occurrence"] is None  # more than 5 minutes early: nothing yet
    at(store, "2026-03-11T02:55:10Z")
    assert sched.run_pass().occurrences == 1
    r = rec.get("R-1")
    assert r["open_occurrence"] == "W-1" and r["next_at"] == "2026-03-12T03:00:00Z"
    w = store.get_item("W-1")
    assert w["occurrence_at"] == "2026-03-11T03:00:00Z" and w["due_at"] == "2026-03-11T04:00:00Z"
    [m] = store.conn.execute("SELECT fell_due_at, late FROM messages WHERE kind = 'recurring'").fetchall()
    assert m["fell_due_at"] == "2026-03-11T02:55:10Z" and m["late"] is None  # never dated in the future
    at(store, "2026-03-11T03:00:02Z")
    sched.run_pass()
    assert sched.run_pass().occurrences == 0  # no second one for the same time
    got = rec.checkin(who("agent-c"), "R-1", {"result": "ok"})
    assert got["occurrence"]["id"] == "W-1" and got["occurrence"]["state"] == "done"
    assert status(store)["missed_checkins"] == []


def test_the_lead_is_at_most_half_the_gap(store, sched, rec, who):
    rec.create(who("coordinator"), {"track": "release", "title": "Collector", "owner": "coordinator",
                                    "schedule": {"every": "5m", "from": "2026-03-10T10:00:00Z"}, "window": "5m",
                                    "checkin": True, "checkin_by": "agent-c"})
    at(store, "2026-03-10T09:57:29Z")
    sched.run_pass()
    assert rec.get("R-2")["open_occurrence"] is None
    at(store, "2026-03-10T09:57:30Z")  # 2.5 minutes before 10:00, half of the 5-minute gap
    sched.run_pass()
    assert store.get_item(rec.get("R-2")["open_occurrence"])["occurrence_at"] == "2026-03-10T10:00:00Z"


@pytest.mark.parametrize("catch_up", ["none", "latest"])
def test_an_occurrence_still_ahead_after_an_outage_is_not_missed(store, sched, rec, who, catch_up):
    """Waypoint comes back a few minutes before a check-in's time: that occurrence hasn't fallen due,
    so it is made early as usual, not skipped or marked as caught up."""
    rec.patch(who("coordinator"), "R-1", {"catch_up": catch_up})
    store.settings.outage_seconds = 60
    at(store, "2026-03-11T01:00:00Z")
    sched.run_pass()
    at(store, "2026-03-11T02:57:00Z")  # down for two hours, back 3 minutes before 03:00
    report = sched.run_pass()
    assert report.outage is not None and report.occurrences == 1 and report.occurrences_skipped == 0
    w = store.get_item(rec.get("R-1")["open_occurrence"])
    assert w["occurrence_at"] == "2026-03-11T03:00:00Z" and not (w["note"] or "").startswith("caught up")
    assert rec.get("R-1")["next_at"] == "2026-03-12T03:00:00Z"


def test_a_missed_occurrence_doesnt_take_the_next_one_with_it(store, sched, rec, who):
    """catch_up none: the run missed during the outage is skipped, the one a few minutes ahead still
    comes."""
    rec.create(who("coordinator"), {"track": "release", "title": "Collector", "owner": "coordinator",
                                    "schedule": {"every": "10m", "from": "2026-03-10T10:00:00Z"}, "window": "5m",
                                    "checkin": True, "checkin_by": "agent-c", "catch_up": "none",
                                    "overlap": "allow"})
    store.settings.outage_seconds = 60
    at(store, "2026-03-10T09:55:30Z")
    sched.run_pass()  # the 10:00 run comes early
    rec.checkin(who("agent-c"), "R-2", {"result": "ok"})
    at(store, "2026-03-10T10:16:00Z")  # down from 09:55:30: 10:10 was missed, 10:20 is 4 minutes ahead
    report = sched.run_pass()
    assert report.occurrences_skipped == 1
    assert "up to 11:10 fell due while Waypoint was down" in rec.get("R-2", history=True)["history"][-1]["note"]
    assert rec.get("R-2")["next_at"] == "2026-03-10T10:20:00Z"
    at(store, "2026-03-10T10:16:30Z")
    assert sched.run_pass().occurrences == 1
    w = store.get_item(rec.get("R-2")["open_occurrence"])
    assert w["occurrence_at"] == "2026-03-10T10:20:00Z" and w["note"] is None

def test_a_job_slower_than_the_lead_checks_in_to_its_own_run(store, sched, rec, who):
    """Every 5 minutes, the job takes 3: each check-in closes the occurrence of the run that made it.
    An early occurrence while the previous run is open would be skipped (overlap skip), and every
    later check-in would close the next run's occurrence."""
    from datetime import timedelta
    rec.create(who("coordinator"), {"track": "release", "title": "Collector", "owner": "coordinator",
                                    "schedule": {"every": "5m", "from": "2026-03-10T10:00:00Z"}, "window": "5m",
                                    "checkin": True, "checkin_by": "agent-c"})
    t = datetime.fromisoformat("2026-03-10T09:55:00+00:00")
    reports = {f"2026-03-10T10:{m + 3:02d}:00Z": f"2026-03-10T10:{m:02d}:00Z" for m in range(0, 30, 5)}
    closed = []
    while t <= datetime.fromisoformat("2026-03-10T10:30:00+00:00"):  # a pass every 15 s
        store.clock.set(t)
        sched.run_pass()
        now = t.strftime("%Y-%m-%dT%H:%M:%SZ")
        if now in reports:
            got = rec.checkin(who("agent-c"), "R-2", {"result": "ok"})
            closed.append((reports[now], got["occurrence"] and got["occurrence"]["occurrence_at"]))
        t += timedelta(seconds=15)
    assert closed and all(run == occ for run, occ in closed), closed


def test_a_recurrence_without_checkins_is_never_early(store, sched, rec, who):
    rec.create(who("agent-a"), {"track": "release", "title": "Review", "schedule": {"every": "1d",
                                "from": "2026-03-11T03:00:00Z"}})
    at(store, "2026-03-11T02:59:59Z")
    sched.run_pass()
    assert rec.get("R-2")["open_occurrence"] is None


def test_who_may_check_in(store, sched, rec, who):
    at(store, "2026-03-11T03:00:00Z")
    sched.run_pass()
    with pytest.raises(ApiError) as e:
        rec.checkin(who("agent-b"), "R-1", {"result": "ok"})
    assert e.value.code == "forbidden"
    with pytest.raises(ApiError) as e:
        rec.patch(who("agent-c"), "R-1", {"note": "the check-in client can't change it"})
    assert e.value.code == "forbidden"
    rec.checkin(who("coordinator"), "R-1", {"result": "ok"})
    with pytest.raises(ApiError) as e:
        rec.checkin(who("agent-c"), "R-1", {"result": "ok", "note": "key " + "deadbeef" * 5})
    assert e.value.code == "content"


def test_no_checkins_for_a_recurrence_without_them(store, sched, rec, who):
    rec.create(who("agent-a"), {"track": "release", "title": "Review", "schedule": {"daily": "09:00"}})
    with pytest.raises(ApiError) as e:
        rec.checkin(who("agent-a"), "R-2", {"result": "ok"})
    assert e.value.field == "checkin"


def test_a_missed_run_is_late_and_listed_in_status(store, sched, rec, who):
    at(store, "2026-03-11T03:00:00Z")
    sched.run_pass()
    assert status(store)["missed_checkins"] == []
    at(store, "2026-03-11T04:01:00Z")  # the window (1h) passed without a check-in
    sched.run_pass()
    s = status(store)
    assert s["missed_checkins"] == [{"recurrence": "R-1", "occurrence": "W-1", "occurrence_at": "2026-03-11T03:00:00Z"}]
    assert s["ok"] is False
    kinds = [r[0] for r in store.conn.execute("SELECT kind FROM messages WHERE item = 1 ORDER BY num")]
    assert "nudge" in kinds  # the ladder's first step, to the owner


def test_the_api(server, tokens, tracks, store, sched, rec):
    at(store, "2026-03-11T03:00:00Z")
    sched.run_pass()
    st, out, _ = server("POST", "/v1/recurrences/R-1/checkin", tokens["agent-c"], {"result": "ok"})
    assert st == 200 and out["occurrence"]["state"] == "done"
    assert server("POST", "/v1/recurrences/R-1/checkin", tokens["agent-b"], {"result": "ok"})[0] == 403
    assert server("POST", "/v1/recurrences/R-1/checkin", tokens["agent-c"], {"result": "maybe"})[0] == 400


def test_readers_and_deliverers_may_not_check_in(server, tokens, tracks, store, sched, rec):
    for who in ("pages", "host-1"):
        assert server("POST", "/v1/recurrences/R-1/checkin", tokens[who], {"result": "ok"})[0] == 403, who
