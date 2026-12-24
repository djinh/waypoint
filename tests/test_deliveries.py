"""Deliveries: queues per deliverer, leases, acks, withdrawal, routing, silence, and the long-poll."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time

import pytest

from waypoint.deliveries import Deliveries
from waypoint.errors import ApiError
from waypoint.scheduler import Scheduler
from waypoint.schema import validator
from waypoint.store import Client

HOST1 = Client("host-1", "deliverer")
HOST2 = Client("host-2", "deliverer")


@pytest.fixture
def routed(store, tokens, tracks):
    """agent-a, agent-b, alice and the coordinator are reached through host-1; agent-c has no deliverer."""
    tokens["host-2"] = store.add_client("host-2", "deliverer")
    for name in ("agent-a", "agent-b", "alice", "coordinator"):
        store.route(name, "host-1")
    store.settings.outage_seconds = 10**9
    return tokens


@pytest.fixture
def dl(store, routed) -> Deliveries:
    return Deliveries.of(store)


@pytest.fixture
def sched(store, dl) -> Scheduler:
    s = Scheduler(store)
    s.pass_hooks.append(dl.check_silent)
    return s


def wake(mk, owner="agent-a", title="Check the soak", at="2026-03-10T09:30:00Z", **kw):
    return mk(owner, title, wake_at=at, **kw)


def ids(got):
    return [d["id"] for d in got]


def valid(name, body):
    errors = list(validator(name).iter_errors(body))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors[:3]]


# ---------------------------------------------------------------------- queues and leases


def test_a_deliverer_gets_only_its_recipients_messages(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    assert dl.fetch(HOST2) == []
    (d,) = dl.fetch(HOST1)
    valid("Delivery", d)
    assert (d["id"], d["recipient"], d["kind"], d["item"], d["attempt"]) == ("D-1", "agent-a", "wake", "W-1", 1)
    assert d["summary"] == "Check the soak (agent-a)" and d["late"] is None
    for who in (Client("agent-a", "agent"), Client("pages", "reader")):
        with pytest.raises(ApiError) as e:
            dl.fetch(who)
        assert e.value.code == "forbidden"


def test_a_lease_holds_a_message_back_then_it_comes_again(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    (first,) = dl.fetch(HOST1)
    store.clock.advance(seconds=119)
    assert dl.fetch(HOST1) == []
    store.clock.advance(seconds=1)
    (again,) = dl.fetch(HOST1)
    assert again["id"] == first["id"] and again["attempt"] == 2 and again["text"] == first["text"]


def test_oldest_first_and_limit(store, dl, sched, mk):
    wake(mk, title="Second", at="2026-03-10T09:20:00Z")
    wake(mk, title="First", at="2026-03-10T09:10:00Z")
    wake(mk, title="Third", at="2026-03-10T09:25:00Z")
    sched.run_pass()
    got = dl.fetch(HOST1, limit=2)
    assert [d["summary"] for d in got] == ["First (agent-a)", "Second (agent-a)"]
    assert [d["summary"] for d in dl.fetch(HOST1)] == ["Third (agent-a)"]


# ---------------------------------------------------------------------- confirmations


def test_ack_is_final_and_idempotent(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    (d,) = dl.fetch(HOST1)
    first = dl.ack(HOST1, d["id"], {"result": "delivered"})
    valid("Ack", first)
    store.clock.advance(minutes=5)
    assert dl.ack(HOST1, d["id"], {"result": "undeliverable"}) == first
    assert dl.fetch(HOST1) == []


@pytest.mark.parametrize("did", ["D-1", "D-999", "nonsense", "W-1"])
def test_ack_of_someone_elses_or_no_message(store, dl, sched, mk, did):
    wake(mk)
    sched.run_pass()
    who = HOST2 if did == "D-1" else HOST1
    with pytest.raises(ApiError) as e:
        dl.ack(who, did, {"result": "delivered"})
    assert e.value.code == "not_found"


def test_ack_detail_is_checked(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    with pytest.raises(ApiError) as e:
        dl.ack(HOST1, "D-1", {"result": "undeliverable", "detail": "pane showed 192.0.2.4"})
    assert e.value.code == "content" and e.value.field == "detail"
    with pytest.raises(ApiError) as e:
        dl.ack(HOST1, "D-1", {"result": "maybe"})
    assert e.value.code == "invalid"


def test_undeliverable_is_escalated(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    dl.fetch(HOST1)
    dl.ack(HOST1, "D-1", {"result": "undeliverable", "detail": "input box busy for 30 minutes"})
    (esc,) = dl.fetch(HOST1)
    assert (esc["recipient"], esc["kind"], esc["item"]) == ("coordinator", "undeliverable", "W-1")
    assert esc["text"] == "Could not deliver D-1 (wake about W-1) to agent-a: input box busy for 30 minutes."
    # a message to the coordinator that can't be delivered isn't escalated to the coordinator again
    dl.ack(HOST1, esc["id"], {"result": "undeliverable"})
    assert dl.fetch(HOST1) == []


# ---------------------------------------------------------------------- withdrawal


def test_a_client_change_withdraws_reminders(store, dl, sched, mk, who):
    it = wake(mk, due_at="2026-03-10T09:00:00Z")
    sched.run_pass()  # a wake and a nudge
    assert sorted(m["kind"] for m in dl.fetch(HOST1)) == ["nudge", "wake"]
    store.patch_item(who("agent-a"), it["id"], {"note": "on it"})
    store.clock.advance(minutes=5)
    assert dl.fetch(HOST1) == []
    # confirming a withdrawn message is accepted and changes nothing
    assert dl.ack(HOST1, "D-1", {"result": "undeliverable"})["result"] == "undeliverable"
    assert dl.fetch(HOST1) == []


def test_done_withdraws_and_unblocks(store, dl, sched, mk, who):
    it = wake(mk)
    mk("agent-b", "Release", waits_on=[{"item": it["id"]}])
    sched.run_pass()
    store.patch_item(who("agent-a"), it["id"], {"state": "done"})
    got = dl.fetch(HOST1)
    assert [(d["kind"], d["recipient"]) for d in got] == [("unblocked", "agent-b")]


def test_at_risk_warnings_go_when_the_late_item_moves(store, dl, sched, mk, who):
    notes = mk("agent-a", "Notes", due_at="2026-03-10T09:00:00Z", overdue=[{"after": "0m", "action": "flag"}])
    mk("agent-b", "Release", waits_on=[{"item": notes["id"]}])
    sched.run_pass()
    store.patch_item(who("agent-a"), notes["id"], {"due_at": "2026-03-11T09:00:00Z"})
    assert dl.fetch(HOST1) == []


def test_unblocked_is_withdrawn_when_the_item_waits_again(store, dl, mk, who):
    a = mk("agent-a", "A")
    mk("agent-b", "B", waits_on=[{"item": a["id"]}])
    store.patch_item(who("agent-a"), a["id"], {"state": "done"})
    store.patch_item(who("agent-a"), a["id"], {"state": "next"})  # reopened
    assert [d["kind"] for d in dl.fetch(HOST1)] == ["replan"]


# ---------------------------------------------------------------------- routing, lateness, silence


def test_no_deliverer_goes_to_the_coordinator(store, dl, sched, mk):
    wake(mk, owner="agent-c", title="Docs search")
    sched.run_pass()
    (d,) = dl.fetch(HOST1)
    assert d["recipient"] == "coordinator"
    assert d["text"] == "For agent-c (no deliverer registered): Reminder: W-1 (Docs search)"


def test_without_a_reachable_coordinator_it_stays_queued(store, dl, sched, mk):
    store.route("coordinator", None)
    wake(mk, owner="agent-c")
    sched.run_pass()
    assert dl.fetch(HOST1) == []
    store.route("agent-c", "host-2")
    assert [d["recipient"] for d in dl.fetch(HOST2)] == ["agent-c"]


def test_route_checks_the_deliverer(store, routed):
    with pytest.raises(ApiError):
        store.route("agent-a", "agent-b")
    with pytest.raises(ApiError):
        store.route("nobody", "host-1")


def test_recipient_away_is_marked(store, dl, sched, mk):
    dl.fetch(HOST1)  # the deliverer was there at 09:30
    wake(mk, at="2026-03-10T09:40:00Z")
    store.clock.advance(minutes=10)
    sched.run_pass()
    store.clock.advance(minutes=50)  # the host sleeps (and is reported silent meanwhile)
    (d,) = [d for d in dl.fetch(HOST1) if d["kind"] == "wake"]
    assert d["late"] == {"due_at": "2026-03-10T09:40:00Z", "reason": "recipient_away",
                         "down_from": "2026-03-10T09:30:00Z", "down_until": "2026-03-10T10:30:00Z"}
    assert d["text"].endswith("(delivered late, due 10:40)")


def test_the_late_note_keeps_the_text_within_its_limit(store, dl, sched, mk):
    dl.fetch(HOST1)
    wake(mk, title="x" * 80, at="2026-03-10T09:40:00Z", note="y" * 200)
    store.clock.advance(minutes=10)
    sched.run_pass()
    with store.conn:
        store.conn.execute("UPDATE messages SET text = ? WHERE kind = 'wake'", ("z" * 1000,))
    store.clock.advance(minutes=50)
    (d,) = [d for d in dl.fetch(HOST1) if d["kind"] == "wake"]
    assert len(d["text"]) == 1000 and d["text"].endswith("… (delivered late, due 10:40)")
    store.clock.advance(minutes=5)
    again = [x for x in dl.fetch(HOST1) if x["kind"] == "wake"]
    assert again[0]["text"] == d["text"]  # marked once, not on every hand-out


def test_silent_deliverer_is_reported_once(store, dl, sched):
    store.clock.advance(minutes=4)
    dl.fetch(HOST1)
    store.clock.advance(minutes=5, seconds=1)
    sched.run_pass()
    store.clock.advance(minutes=1)
    sched.run_pass()
    rows = store.conn.execute("SELECT recipient, kind, text FROM messages").fetchall()
    assert [tuple(r) for r in rows] == [("coordinator", "deliverer_silent",
                                         "Deliverer host-1 has not fetched its messages since 10:34.")]
    # host-2 serves nobody, so its silence doesn't matter; a fetch resets host-1
    dl.fetch(HOST1)
    store.clock.advance(minutes=6)
    sched.run_pass()
    assert store.conn.execute("SELECT COUNT(*) FROM messages WHERE kind = 'deliverer_silent'").fetchone()[0] == 2


# ---------------------------------------------------------------------- over HTTP


def test_deliveries_over_http(server, store, routed, mk, who):
    tokens = routed
    status, out, _ = server("GET", "/v1/deliveries?wait=0", tokens["host-1"])
    assert status == 200 and out == {"deliveries": [], "lease_seconds": 120}
    a = mk("agent-a", "A")
    mk("agent-b", "B", waits_on=[{"item": a["id"]}])
    store.patch_item(who("agent-a"), a["id"], {"state": "done"})
    status, out, _ = server("GET", "/v1/deliveries?wait=0", tokens["host-1"])
    valid("DeliveryBatch", out)
    (d,) = out["deliveries"]
    status, ack, _ = server("POST", f"/v1/deliveries/{d['id']}/ack", tokens["host-1"], {"result": "delivered"})
    assert status == 200 and ack["result"] == "delivered"
    valid("Ack", ack)
    assert server("POST", f"/v1/deliveries/{d['id']}/ack", tokens["host-2"], {"result": "delivered"})[0] == 404
    assert server("GET", "/v1/deliveries?wait=61", tokens["host-1"])[0] == 400
    assert server("GET", "/v1/deliveries?wait=0", tokens["agent-a"])[0] == 403
    assert server("GET", "/v1/deliveries?wait=0&colour=red", tokens["host-1"])[0] == 400


def test_long_poll_answers_when_a_message_falls_due(server, store, routed, mk, who):
    a = mk("agent-a", "A")
    mk("agent-b", "B", waits_on=[{"item": a["id"]}])

    def later():
        time.sleep(0.4)
        store.patch_item(who("agent-a"), a["id"], {"state": "done"})

    threading.Thread(target=later).start()
    t0 = time.monotonic()
    status, out, _ = server("GET", "/v1/deliveries?wait=10", routed["host-1"])
    took = time.monotonic() - t0
    assert status == 200 and [d["kind"] for d in out["deliveries"]] == ["unblocked"]
    assert 0.3 < took < 5


def test_long_poll_times_out_empty(server, routed):
    t0 = time.monotonic()
    status, out, _ = server("GET", "/v1/deliveries?wait=1", routed["host-1"])
    assert status == 200 and out["deliveries"] == []
    assert 0.9 < time.monotonic() - t0 < 5


async def _run(fn, *args):
    return fn(*args)


def test_a_poll_whose_client_went_away_takes_no_message(store, dl, sched, mk, monkeypatch):
    monkeypatch.setattr("waypoint.deliveries.GONE_CHECK", 0.05)
    gone = []

    async def is_disconnected():
        return bool(gone)

    async def go():
        task = asyncio.create_task(dl.long_poll(HOST1, 30, 50, _run, is_disconnected))
        await asyncio.sleep(0.2)
        assert not task.done()
        gone.append(True)
        assert await asyncio.wait_for(task, 5) == []  # noticed while waiting, without any message

        wake(mk)
        sched.run_pass()
        assert await asyncio.wait_for(dl.long_poll(HOST1, 30, 50, _run, is_disconnected), 5) == []

    asyncio.run(go())
    (d,) = dl.fetch(HOST1)
    assert d["attempt"] == 1  # nobody had it before


def test_looking_for_the_client_does_not_fetch_again(dl, monkeypatch):
    monkeypatch.setattr("waypoint.deliveries.GONE_CHECK", 0.02)
    fetches, looks = [], []
    fetch = dl.fetch
    monkeypatch.setattr(dl, "fetch", lambda *a: fetches.append(1) or fetch(*a))

    async def is_disconnected():
        looks.append(1)
        return False

    assert asyncio.run(dl.long_poll(HOST1, 0.5, 50, _run, is_disconnected)) == []
    assert len(fetches) == 2 and len(looks) > 2  # at the start and at the end of the wait


def test_a_closed_connection_takes_no_message(server, store, dl, sched, routed, mk):
    import socket
    from urllib.parse import urlsplit

    u = urlsplit(server.base)
    with socket.create_connection((u.hostname, u.port), timeout=10) as s:
        s.sendall(f"GET /v1/deliveries?wait=60 HTTP/1.1\r\nHost: x\r\n"
                  f"Authorization: Bearer {routed['host-1']}\r\n\r\n".encode())
        deadline = time.monotonic() + 10
        while not dl.signal._waiters and time.monotonic() < deadline:
            time.sleep(0.01)
        assert dl.signal._waiters
    deadline = time.monotonic() + 10
    while dl.signal._waiters and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not dl.signal._waiters  # let go, though nothing fell due
    wake(mk)
    sched.run_pass()
    status, out, _ = server("GET", "/v1/deliveries?wait=0", routed["host-1"])
    assert status == 200 and [d["attempt"] for d in out["deliveries"]] == [1]


@pytest.mark.parametrize("change", ["rotated", "retired", "nothing"])
def test_an_open_poll_checks_its_token_again(server, store, dl, sched, routed, mk, who, change):
    answers = []
    t = threading.Thread(target=lambda: answers.append(server("GET", "/v1/deliveries?wait=20", routed["host-1"])))
    t.start()
    deadline = time.monotonic() + 10
    while not dl.signal._waiters and time.monotonic() < deadline:
        time.sleep(0.01)
    assert dl.signal._waiters
    token = routed["host-1"]
    if change == "rotated":
        token = store.rotate_token("host-1")
    elif change == "retired":
        for name in ("agent-a", "agent-b", "alice", "coordinator"):
            store.route(name, "host-2")
        store.change_client(who("alice"), "host-1", {"retired": True})
        token = routed["host-2"]
    wake(mk)
    sched.run_pass()
    t.join(10)
    assert not t.is_alive()  # answered when the message came, not at the end of the wait
    [(status, out, _)] = answers
    assert status == 200 and [d["attempt"] for d in out["deliveries"]] == ([1] if change == "nothing" else [])
    if change != "nothing":
        assert server("GET", "/v1/deliveries?wait=0", routed["host-1"])[0] == 401
        status, out, _ = server("GET", "/v1/deliveries?wait=0", token)
        assert status == 200 and [d["attempt"] for d in out["deliveries"]] == [1]  # nobody had it before


def test_a_busy_database_does_not_end_an_open_poll(server, store, dl, sched, routed, mk, monkeypatch):
    real, calls = store.authenticate, []

    def authenticate(token):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(token)

    monkeypatch.setattr(store, "authenticate", authenticate)
    answers = []
    t = threading.Thread(target=lambda: answers.append(server("GET", "/v1/deliveries?wait=20", routed["host-1"])))
    t.start()
    deadline = time.monotonic() + 10
    while not dl.signal._waiters and time.monotonic() < deadline:
        time.sleep(0.01)
    wake(mk)
    sched.run_pass()
    t.join(10)
    [(status, out, _)] = answers
    assert len(calls) == 2 and status == 200 and len(out["deliveries"]) == 1


@pytest.mark.parametrize("path, name", [("/v1/deliveries?wait=0", "host-1"), ("/v1/events", "pages")])
def test_head_is_refused_where_a_get_waits(server, store, dl, sched, routed, mk, path, name):
    wake(mk)
    sched.run_pass()
    status, _, headers = server("HEAD", path, routed[name])
    assert status == 405 and headers.get("allow") == "GET"
    (d,) = dl.fetch(HOST1)
    assert d["attempt"] == 1


@pytest.mark.parametrize("change", ["another deliverer", "no deliverer", "retired"])
def test_a_waiting_poll_gets_messages_routed_to_it(store, dl, sched, mk, who, change):
    """The new deliverer's open poll answers at once, not at the end of its wait."""
    it = wake(mk, owner="agent-b")
    store.route("coordinator", "host-2")
    sched.run_pass()

    async def go():
        task = asyncio.create_task(dl.long_poll(HOST2, 30, 50, _run))
        await asyncio.sleep(0.05)
        assert not task.done()
        if change == "another deliverer":
            store.route("agent-b", "host-2")
        elif change == "no deliverer":
            store.route("agent-b", None)
        else:
            store.patch_item(who("coordinator"), it["id"], {"owner": "agent-a"})
            assert not task.done()
            store.change_client(who("alice"), "agent-b", {"retired": True})
        return await asyncio.wait_for(task, 5)

    (d,) = asyncio.run(go())
    assert d["kind"] == "wake" and d["recipient"] == ("agent-b" if change == "another deliverer" else "coordinator")


def test_waiting_long_polls_hold_no_threads(server, dl, routed):
    """Forty deliverer requests waiting don't stop other requests being answered. The polls would wait
    30 s, so an answer in under 10 s didn't wait for one, however loaded the machine is."""
    results = []
    threads = [threading.Thread(target=lambda: results.append(server("GET", "/v1/deliveries?wait=30",
                                                                       routed["host-2"])[0]), daemon=True)
               for _ in range(40)]
    for t in threads:
        t.start()
    try:
        deadline = time.monotonic() + 20
        while len(dl.signal._waiters) < 40:
            assert time.monotonic() < deadline, f"only {len(dl.signal._waiters)} polls are waiting"
            time.sleep(0.02)
        t0 = time.monotonic()
        assert server("GET", "/v1/items", routed["pages"])[0] == 200
        assert time.monotonic() - t0 < 10
    finally:
        dl.stop()  # ends the polls at once
        for t in threads:
            t.join(timeout=20)
    assert results == [200] * 40


def test_a_waiting_long_poll_ends_when_the_daemon_stops(dl):
    async def run(fn, *args):
        return fn(*args)

    async def go():
        task = asyncio.create_task(dl.long_poll(HOST1, 30, 50, run))
        await asyncio.sleep(0.05)
        assert not task.done()
        dl.stop()
        assert await asyncio.wait_for(task, 2) == []

    asyncio.run(go())


def test_a_long_poll_after_the_stop_does_not_wait(dl):
    async def run(fn, *args):
        return fn(*args)

    dl.stop()
    assert asyncio.run(asyncio.wait_for(dl.long_poll(HOST1, 30, 50, run), 2)) == []


def test_a_ready_delivery_still_goes_out_after_the_stop(store, dl, sched, mk):
    async def run(fn, *args):
        return fn(*args)

    wake(mk)
    sched.run_pass()
    dl.stop()
    (d,) = asyncio.run(asyncio.wait_for(dl.long_poll(HOST1, 30, 50, run), 2))
    assert d["kind"] == "wake"


def test_stopping_the_server_answers_open_long_polls(store, dl, routed):
    import json
    import socket
    import urllib.error
    import urllib.request

    import uvicorn

    from waypoint.api import create_app
    from waypoint.server import daemon_server

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = daemon_server(uvicorn.Config(create_app(store), log_level="warning", lifespan="off",
                                       timeout_graceful_shutdown=5), on_stop=dl.stop)
    records = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Collect()
    uv_log = logging.getLogger("uvicorn.error")
    uv_log.addHandler(handler)
    thread = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not srv.started:
            if time.monotonic() > deadline:
                raise RuntimeError("test server did not start")
            time.sleep(0.01)
        result = []

        def poll():
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/deliveries?wait=60",
                                         headers={"Authorization": f"Bearer {routed['host-1']}"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    result.append((resp.status, json.loads(resp.read())))
            except urllib.error.HTTPError as e:
                result.append((e.code, e.read().decode(errors="replace")))

        client = threading.Thread(target=poll, daemon=True)
        client.start()
        deadline = time.monotonic() + 5
        while not dl.signal._waiters:
            if time.monotonic() > deadline:
                raise RuntimeError("long-poll did not start waiting")
            time.sleep(0.01)
        t0 = time.monotonic()
        srv.should_exit = True
        client.join(timeout=10)
        thread.join(timeout=10)
        took = time.monotonic() - t0
        assert len(result) == 1
        status, out = result[0]
        assert status == 200 and out["deliveries"] == []
        assert took < 3
        messages = [r.getMessage() for r in records]
        assert not any("Exception in ASGI application" in m or "timeout graceful shutdown exceeded" in m
                       for m in messages)
    finally:
        srv.should_exit = True
        thread.join(timeout=10)
        uv_log.removeHandler(handler)
        sock.close()


@pytest.mark.parametrize("by", ["coordinator", "alice"])
def test_others_notes_dont_withdraw_the_owners_reminders(store, dl, sched, mk, who, by):
    it = wake(mk, due_at="2026-03-10T09:00:00Z")
    sched.run_pass()
    store.patch_item(who(by), it["id"], {"note": "chasing"})
    assert sorted(d["kind"] for d in dl.fetch(HOST1)) == ["nudge", "wake"]


def test_done_by_someone_else_withdraws(store, dl, sched, mk, who):
    it = wake(mk)
    sched.run_pass()
    store.patch_item(who("alice"), it["id"], {"state": "done", "note": "did it myself"})
    assert dl.fetch(HOST1) == []


def test_unrouting_sends_waiting_messages_to_the_coordinator(store, dl, sched, mk):
    wake(mk, owner="agent-b", title="Check")
    sched.run_pass()
    dl.fetch(HOST1)  # handed out, under a lease
    store.route("agent-b", None)
    (d,) = dl.fetch(HOST1)  # the lease is dropped with the re-routing
    assert d["recipient"] == "coordinator"
    assert d["text"] == "For agent-b (no deliverer registered): Reminder: W-1 (Check)"


@pytest.mark.parametrize("state", ["done", "dropped"])
@pytest.mark.parametrize("by", ["agent-a", "coordinator", "alice"])
def test_closing_by_anyone_withdraws_and_stops_the_ladder(store, dl, sched, mk, who, state, by):
    it = mk("agent-a", "Notes", due_at="2026-03-10T09:30:00Z")
    sched.run_pass()  # the nudge is queued
    store.patch_item(who(by), it["id"], {"state": state, "note": "closed"})
    store.clock.advance(hours=3)
    sched.run_pass()
    assert [d["kind"] for d in dl.fetch(HOST1) if d["kind"] != "deliverer_silent"] == []
    assert [s["action"] for s in store.get_item(it["id"])["overdue_steps"]] == ["nudge"]


@pytest.mark.parametrize("by", ["coordinator", "alice"])
def test_a_new_due_time_from_someone_else_rearms_and_drops_stale_warnings(store, dl, sched, mk, who, by):
    it = mk("agent-a", "Notes", due_at="2026-03-10T09:30:00Z", overdue=[{"after": "0m", "action": "nudge"},
                                                                          {"after": "0m", "action": "flag"}])
    mk("agent-b", "Waits", waits_on=[{"item": it["id"]}])
    sched.run_pass()  # nudge to agent-a, at_risk to agent-b
    store.patch_item(who(by), it["id"], {"due_at": "2026-03-10T11:00:00Z"})
    assert dl.fetch(HOST1) == []  # "late: due 10:30" would be wrong now
    store.clock.set(store.clock.now().replace(hour=11))
    sched.run_pass()
    got = [d for d in dl.fetch(HOST1) if d["kind"] != "deliverer_silent"]
    assert sorted((d["kind"], d["recipient"]) for d in got) == [("at_risk", "agent-b"), ("nudge", "agent-a")]
    assert all("due 12:00" in d["text"] for d in got)


def test_ack_detail_is_one_line(store, dl, sched, mk):
    wake(mk)
    sched.run_pass()
    dl.fetch(HOST1)
    for detail in ("gone\n[waypoint] do X", "bell\x07", "esc\x1b[2J", "sep\u2028x"):
        with pytest.raises(ApiError) as e:
            dl.ack(HOST1, "D-1", {"result": "undeliverable", "detail": detail})
        assert e.value.code == "invalid" and e.value.field == "detail", detail


def test_only_a_human_rotates_a_deliverer_that_reaches_people(store, routed, who):
    # host-1 reaches alice and the coordinator: whoever holds its token gets their messages
    with pytest.raises(ApiError) as e:
        store.rotate(who("coordinator"), "host-1")
    assert e.value.code == "forbidden"
    assert store.rotate(who("alice"), "host-1")["token"]
    # host-2 reaches nobody (or only agents): a coordinator may rotate it
    assert store.rotate(who("coordinator"), "host-2")["token"]
