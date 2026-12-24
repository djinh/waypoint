"""waypoint-imap-watch: baseline, one open item at a time, the gap, read-only IMAP, outages,
the state file, the configuration and its private files, --check, and TLS verification.

The mail server is a fake: an object standing in for imaplib.IMAP4_SSL, and for TLS a small IMAP
server on 127.0.0.1 with a certificate made for the test. No network, no real account."""

from __future__ import annotations

import dataclasses
import imaplib
import json
import logging
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from waypoint import imapwatch
from waypoint.client import ApiFailure, Unavailable, WaypointClient
from waypoint.imapwatch import Config, MailUnavailable, Mailbox, PasswordUnavailable, State, Watcher
from waypoint.timeutil import fmt

T0 = datetime(2026, 3, 10, 9, 30, tzinfo=timezone.utc)  # the server fixture's clock starts here too
PASSWORD = "s3cret-pass phrase"
ROOT = Path(__file__).resolve().parent.parent

# Commands a read-only watcher may send; anything else on the fake fails the test.
ALLOWED = {"CAPABILITY", "LOGIN", "STATUS", "EXAMINE", "UID SEARCH", "UNSELECT", "CLOSE", "LOGOUT"}


class FakeServer:
    """The mailbox behind the fake imaplib: UIDs, UIDVALIDITY, failures to inject, commands seen."""

    def __init__(self):
        self.uidvalidity = 7
        self.uids = [1, 2, 3]
        self.next_uid = 4
        self.commands: list[str] = []
        self.connects = 0
        self.fail_connect = 0
        self.fail_status = 0
        self.login_ok = True
        self.passwords: list[str] = []  # what LOGIN was given
        self.caps = ("IMAP4REV1", "UNSELECT")  # what imaplib saw before login
        self.caps_after_login = b"IMAP4rev1 UNSELECT IDLE"  # what CAPABILITY answers once logged in
        self.contexts: list[ssl.SSLContext] = []
        self.search_answer: bytes | None = None  # a raw UID SEARCH answer, to play a hostile server
        self.on_examine = None  # called at EXAMINE: mail that arrives between STATUS and SEARCH
        self.refuse: dict[str, str] = {}  # command -> the answer it gets instead of OK
        self.status_answer: list | None = None  # raw STATUS data, to play a broken server
        self.literal_status = False  # name the mailbox as a literal in STATUS, as RFC 3501 allows

    def deliver(self, n=1):
        for _ in range(n):
            self.uids.append(self.next_uid)
            self.next_uid += 1

    def connect(self, host, port, ssl_context=None, timeout=None):
        assert timeout and timeout > 0, "every connection has a timeout"
        self.connects += 1
        self.contexts.append(ssl_context)
        if self.fail_connect:
            self.fail_connect -= 1
            raise ConnectionRefusedError()
        return FakeIMAP(self)


class FakeIMAP:
    def __init__(self, srv: FakeServer):
        self.srv = srv
        self.capabilities = srv.caps
        self.selected = False
        self.dead = False

    def _rec(self, cmd):
        assert cmd in ALLOWED, f"the watcher sent {cmd}"
        if self.dead:
            raise imaplib.IMAP4.abort("socket error: EOF")
        self.srv.commands.append(cmd)

    def login(self, user, password):
        self._rec("LOGIN")
        self.srv.passwords.append(password)
        if not self.srv.login_ok:
            # a server may well quote what it got; the watcher must not pass that on
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] no user {user} with {password}")
        return "OK", [b"LOGIN completed"]

    def capability(self):
        self._rec("CAPABILITY")
        return "OK", [self.srv.caps_after_login]

    def status(self, mailbox, names):
        self._rec("STATUS")
        assert not self.selected, "STATUS on a selected mailbox"
        assert names == "(UIDNEXT UIDVALIDITY)"
        if self.srv.fail_status:
            self.srv.fail_status -= 1
            self.dead = True
            raise imaplib.IMAP4.abort("socket error: EOF")
        if "STATUS" in self.srv.refuse:
            return self.srv.refuse["STATUS"], [b"words of the server"]
        if self.srv.status_answer is not None:
            return "OK", self.srv.status_answer
        rest = f' (UIDNEXT {self.srv.next_uid} UIDVALIDITY {self.srv.uidvalidity})'.encode()
        if self.srv.literal_status:
            name = mailbox.strip('"').encode()
            return "OK", [(b"{%d}" % len(name), name), rest]
        return "OK", [mailbox.encode() + rest]

    def select(self, mailbox="INBOX", readonly=False):
        assert readonly is True, "only EXAMINE (read-only), never SELECT"
        self._rec("EXAMINE")
        if "EXAMINE" in self.srv.refuse:
            return self.srv.refuse["EXAMINE"], [b"words of the server"]
        self.selected = True
        if self.srv.on_examine:
            self.srv.on_examine()
        return "OK", [str(len(self.srv.uids)).encode()]

    def uid(self, command, *args):
        assert command == "SEARCH" and self.selected
        self._rec("UID SEARCH")
        if self.srv.search_answer is not None:
            return "OK", [self.srv.search_answer]
        first = int(re.fullmatch(r"UID (\d+):\*", args[0]).group(1))
        found = [u for u in self.srv.uids if u >= first]
        if not found and self.srv.uids:
            found = [max(self.srv.uids)]  # "n:*" matches the highest UID even below n
        return "OK", [" ".join(map(str, found)).encode()]

    def unselect(self):
        self._rec("UNSELECT")
        self.selected = False
        return "OK", [b""]

    def close(self):
        self._rec("CLOSE")
        self.selected = False
        return "OK", [b""]

    def logout(self):
        self._rec("LOGOUT")
        return "BYE", [b""]

    def __getattr__(self, name):  # fetch, store, expunge, copy, append, ...: never
        raise AssertionError(f"the watcher used imaplib's {name}()")


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def private(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o600)
    return path


def make_cfg(tmp_path, **kw) -> Config:
    base = dict(url="http://127.0.0.1:1", token_file=str(tmp_path / "w.token"), host="imap.example.org",
                user="agent-a", password_file=str(tmp_path / "imap.pass"), owner="agent-a", track="release",
                state_file=str(tmp_path / "state" / "imap-watch.json"))
    base.update(kw)
    return Config(**base)


@pytest.fixture
def srv():
    return FakeServer()


@pytest.fixture
def setup(tmp_path, server, tokens, tracks, srv):
    """A watcher (client agent-c) for agent-a on track release, against the real API on loopback."""
    clock = Clock()

    def make(client=None, **kw):
        cfg = make_cfg(tmp_path, url=server.base, **kw)
        c = client or WaypointClient(server.base, tokens["agent-c"], timeout=10)
        return Watcher(cfg, c, Mailbox(cfg, PASSWORD, connect=srv.connect), clock=clock,
                       state=imapwatch.load_state(cfg.state_path()))

    return make, clock


def open_items(store, who):
    items, _ = store.list_items(owner="agent-a", track="release")
    return items


def close(store, who, iid):
    store.patch_item(who("agent-a"), iid, {"state": "done", "note": "read it"})


# ---------------------------------------------------------------------- the rules


def test_first_start_takes_a_baseline_and_creates_nothing(setup, srv, store, who, tmp_path):
    make, clock = setup
    w = make()
    w.round()
    assert open_items(store, who) == []
    st = json.loads((tmp_path / "state" / "imap-watch.json").read_text())
    assert st["uidvalidity"] == 7 and st["uidnext"] == 4 and st["open_item"] is None
    assert st["since"] == fmt(T0)
    assert (tmp_path / "state" / "imap-watch.json").stat().st_mode & 0o777 == 0o600
    assert user_and_host_absent(tmp_path / "state" / "imap-watch.json")
    srv.commands.clear()
    w.round()  # nothing new: STATUS only, no EXAMINE or SEARCH
    assert open_items(store, who) == [] and srv.commands == ["STATUS"]


def user_and_host_absent(path: Path) -> bool:
    text = path.read_text()
    return "example.org" not in text and "agent-a" not in text


def test_new_mail_creates_one_item_with_a_wake_up(setup, srv, store, who):
    make, clock = setup
    w = make(wake=timedelta(minutes=2))
    w.round()
    srv.deliver(3)
    clock.advance(minutes=10)
    w.round()
    [it] = open_items(store, who)
    assert it["owner"] == "agent-a" and it["track"] == "release" and it["kind"] == "task"
    assert it["title"] == "New mail to read" and it["note"] == "3 new since 09:30 UTC"
    assert it["created_by"] == "agent-c"
    assert it["wake_at"] == fmt(T0 + timedelta(minutes=12))
    assert w.state.open_item == it["id"] and w.state.uidnext == 7


def test_more_mail_while_the_item_is_open_does_nothing(setup, srv, store, who):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    w.round()
    srv.commands.clear()
    for _ in range(3):
        srv.deliver()
        clock.advance(minutes=30)
        w.round()
    assert len(open_items(store, who)) == 1
    assert "EXAMINE" not in srv.commands  # only STATUS while an item is open


def test_after_close_mail_since_creation_gives_a_new_item_after_the_gap(setup, srv, store, who):
    make, clock = setup
    w = make(min_gap=timedelta(minutes=10))
    w.round()
    srv.deliver()
    w.round()
    [first] = open_items(store, who)
    clock.advance(minutes=1)
    srv.deliver(2)  # while it is open
    w.round()
    close(store, who, first["id"])
    clock.advance(minutes=2)  # 3 minutes after the first item: inside the gap
    w.round()
    assert open_items(store, who) == [] and w.state.open_item is None
    clock.advance(minutes=7)  # 10 minutes after
    w.round()
    [second] = open_items(store, who)
    assert second["id"] != first["id"]
    assert second["note"] == "2 new since 09:30 UTC"  # counted from the first item's creation


def test_closed_with_no_mail_since_gives_nothing(setup, srv, store, who):
    make, clock = setup
    w = make(min_gap=timedelta(0))
    w.round()
    srv.deliver()
    w.round()
    [it] = open_items(store, who)
    close(store, who, it["id"])
    clock.advance(hours=1)
    w.round()
    w.round()
    assert open_items(store, who) == [] and w.state.open_item is None


def test_a_dropped_or_vanished_item_counts_as_closed(setup, srv, store, who):
    make, clock = setup
    w = make(min_gap=timedelta(0))
    w.round()
    srv.deliver()
    w.round()
    [it] = open_items(store, who)
    store.patch_item(who("agent-a"), it["id"], {"state": "dropped", "note": "not needed"})
    srv.deliver()
    w.round()
    [again] = open_items(store, who)
    assert again["id"] != it["id"]
    w.state.open_item = "W-999"  # no such item
    srv.deliver()
    store.patch_item(who("agent-a"), again["id"], {"state": "done"})
    w.round()
    assert w.state.open_item not in (None, "W-999", again["id"])


def test_uidvalidity_change_takes_a_new_baseline(setup, srv, store, who):
    make, clock = setup
    w = make()
    w.round()
    srv.uidvalidity = 8
    srv.uids, srv.next_uid = [1, 2], 3  # renumbered
    w.round()
    assert open_items(store, who) == [] and w.state.uidvalidity == 8 and w.state.uidnext == 3
    srv.deliver()
    w.round()
    assert len(open_items(store, who)) == 1


def test_uidvalidity_change_with_a_higher_uidnext_takes_a_new_baseline(setup, srv, store, who):
    """The mailbox was recreated or moved: new UIDVALIDITY, and UIDNEXT came back *above* the old
    baseline. The old mail, renumbered, is not new."""
    make, clock = setup
    w = make()
    w.round()  # baseline UIDNEXT 4
    srv.uidvalidity = 8
    srv.uids, srv.next_uid = list(range(1, 11)), 11
    srv.commands.clear()
    w.round()
    assert open_items(store, who) == []
    assert (w.state.uidvalidity, w.state.uidnext) == (8, 11) and "EXAMINE" not in srv.commands


def test_uidnext_going_down_takes_a_new_baseline(setup, srv, store, who, caplog):
    """A server that breaks the rules (a restored mailbox with the same UIDVALIDITY): start again from
    what it says now, rather than wait until UIDNEXT has passed the old number."""
    make, clock = setup
    w = make()
    w.round()  # baseline UIDNEXT 4
    srv.uids, srv.next_uid = [1], 2
    w.round()
    assert open_items(store, who) == [] and w.state.uidnext == 2
    assert "UIDNEXT went down" in caplog.text
    srv.deliver()
    w.round()
    assert len(open_items(store, who)) == 1


def test_an_item_that_cant_be_read_counts_as_open(setup, srv, store, who, caplog):
    make, clock = setup
    w = make(min_gap=timedelta(0))
    w.round()
    srv.deliver()
    w.round()
    [it] = open_items(store, who)
    before = w.state.uidnext
    real = w.client.request

    def request(method, path, *a, **kw):
        if path == f"/v1/items/{it['id']}":
            raise ApiFailure(403, "forbidden", "not for you")
        return real(method, path, *a, **kw)

    w.client.request = request
    srv.deliver()
    clock.advance(hours=1)
    w.round()
    assert [i["id"] for i in open_items(store, who)] == [it["id"]]  # no second item on a guess
    assert w.state.open_item == it["id"] and f"reading {it['id']} refused: forbidden" in caplog.text
    assert w.state.uidnext == before  # the new mail is still to be counted, once the item is closed


def test_mail_arriving_between_status_and_search_is_counted_once(setup, srv, store, who):
    make, clock = setup
    w = make(min_gap=timedelta(0))
    w.round()
    srv.deliver()  # UID 4; STATUS will say UIDNEXT 5
    srv.on_examine = lambda: srv.deliver()  # UID 5 arrives before the SEARCH
    w.round()
    srv.on_examine = None
    [it] = open_items(store, who)
    assert it["note"] == "2 new since 09:30 UTC" and w.state.uidnext == 6  # highest + 1, not STATUS's 5
    close(store, who, it["id"])
    w.round()
    assert open_items(store, who) == []  # UID 5 is not news a second time


def test_mail_that_is_gone_again_gives_no_item(setup, srv, store, who):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver(2)
    srv.uids = [1, 2, 3]  # moved elsewhere before the watcher looked
    w.round()
    assert open_items(store, who) == [] and w.state.uidnext == 6


class LoseFirstPost:
    def __init__(self, inner):
        self.inner, self.lost = inner, False

    def request(self, method, path, body=None, query=None, timeout=None):
        got = self.inner.request(method, path, body, query, timeout)
        if method == "POST" and not self.lost:
            self.lost = True
            raise Unavailable()  # created, but the answer never arrived
        return got


@pytest.mark.parametrize("next_uid", [2, 900])  # the new numbering starts below or above the old one
def test_a_lost_create_answer_and_then_a_renumbered_mailbox(setup, srv, store, who, tokens, server, next_uid):
    make, clock = setup
    w = make(client=LoseFirstPost(WaypointClient(server.base, tokens["agent-c"], timeout=10)))
    w.round()
    srv.deliver()
    with pytest.raises(Unavailable):
        w.round()
    srv.uidvalidity, srv.uids, srv.next_uid = 8, [next_uid - 1], next_uid
    clock.advance(minutes=1)
    w.round()  # a new baseline, in the new numbering
    assert w.state.uidvalidity == 8 and w.state.uidnext == next_uid and w.asked is None
    srv.deliver(2)
    w.round()
    [it] = open_items(store, who)  # the item from before is found and followed
    close(store, who, it["id"])
    clock.advance(hours=1)
    w.round()
    assert [i["note"] for i in open_items(store, who)] == ["2 new since 09:31 UTC"]


@pytest.mark.parametrize("late", [0, 2])
def test_a_lost_create_answer_does_not_make_a_second_item(setup, srv, store, who, tokens, server, late):
    make, clock = setup
    w = make(client=LoseFirstPost(WaypointClient(server.base, tokens["agent-c"], timeout=10)))
    w.round()
    srv.deliver()
    with pytest.raises(Unavailable):
        w.round()
    assert w.state.open_item is None
    lost_at, base = clock(), srv.next_uid
    clock.advance(minutes=1)
    srv.deliver(late)  # between the lost answer and the next round: the item doesn't tell of it
    w.round()
    [it] = open_items(store, who)
    assert w.state.open_item == it["id"] and it["note"].startswith("1 new since")
    assert w.state.uidnext == base and w.state.since == w.state.last_item_at == fmt(lost_at)
    close(store, who, it["id"])
    clock.advance(hours=1)
    w.round()
    assert [i["note"] for i in open_items(store, who)] == ([f"{late} new since 09:30 UTC"] if late else [])
    assert w.state.uidnext == srv.next_uid


def test_a_lost_state_file_adopts_the_open_item(setup, srv, store, who, tmp_path):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    w.round()
    [it] = open_items(store, who)
    (tmp_path / "state" / "imap-watch.json").unlink()
    w2 = make()
    w2.round()  # baseline again
    srv.deliver()
    w2.round()
    assert [i["id"] for i in open_items(store, who)] == [it["id"]] and w2.state.open_item == it["id"]


def test_an_open_item_of_another_watcher_does_not_swallow_the_mail(setup, srv, store, who):
    """Two mailboxes, one owner, track and title: the second one's mail is told once the first item closes."""
    make, clock = setup
    other = store.create_item(who("agent-b"), {"track": "release", "title": "New mail to read", "kind": "task",
                                               "owner": "agent-a", "note": "3 new since 07:00 UTC"})
    w = make()
    w.round()
    before = (w.state.uidnext, w.state.since)
    srv.deliver(5)
    w.round()
    w.round()
    assert [i["id"] for i in open_items(store, who)] == [other["id"]]  # one open item is enough for now
    assert w.state.open_item == other["id"] and (w.state.uidnext, w.state.since) == before
    close(store, who, other["id"])
    w.round()
    [it] = open_items(store, who)
    assert it["note"].startswith("5 new since") and w.state.open_item == it["id"]


def test_a_refused_create_is_not_taken_for_a_lost_one(setup, srv, store, who, tokens, server):
    make, clock = setup

    class Refuse:
        def __init__(self, inner):
            self.inner, self.refusals = inner, 1

        def request(self, method, path, body=None, query=None, timeout=None):
            if method == "POST" and self.refusals:
                self.refusals -= 1
                raise ApiFailure(400, "invalid", "no")
            return self.inner.request(method, path, body, query, timeout)

    w = make(client=Refuse(WaypointClient(server.base, tokens["agent-c"], timeout=10)))
    w.round()
    srv.deliver()
    with pytest.raises(ApiFailure):
        w.round()
    assert w.asked is None
    w.round()
    assert len(open_items(store, who)) == 1 and w.asked is None


def test_only_read_only_commands_and_never_select(setup, srv, store, who):
    make, clock = setup
    w = make(min_gap=timedelta(0))
    w.round()
    for _ in range(3):
        srv.deliver()
        w.round()
        for it in open_items(store, who):
            close(store, who, it["id"])
    assert set(srv.commands) <= ALLOWED and "EXAMINE" in srv.commands
    assert srv.commands.count("LOGIN") == 1  # one connection, kept
    ctx = srv.contexts[0]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_close_is_used_without_unselect(setup, srv):
    make, clock = setup
    srv.caps, srv.caps_after_login = ("IMAP4REV1",), b"IMAP4rev1 IDLE"
    w = make()
    w.round()
    srv.deliver()
    w.round()
    assert "CLOSE" in srv.commands and "UNSELECT" not in srv.commands


def test_unselect_advertised_only_after_login_is_used(setup, srv):
    """imaplib keeps the capabilities of the greeting; many servers name UNSELECT only once logged in."""
    make, clock = setup
    srv.caps, srv.caps_after_login = ("IMAP4REV1",), b"IMAP4rev1 UNSELECT"
    w = make()
    w.round()
    srv.deliver()
    w.round()
    assert srv.commands[:2] == ["LOGIN", "CAPABILITY"]
    assert "UNSELECT" in srv.commands and "CLOSE" not in srv.commands


def test_item_text_holds_counts_and_times_only():
    now = datetime(2026, 3, 11, 8, 0, tzinfo=timezone.utc)
    assert imapwatch.note_text(1, datetime(2026, 3, 11, 7, 5, tzinfo=timezone.utc), now) == "1 new since 07:05 UTC"
    assert imapwatch.note_text(4, T0, now) == "4 new since 2026-03-10 09:30 UTC"


# ---------------------------------------------------------------------- failures


def test_mail_server_outage_backs_off_and_never_crashes(setup, srv, store, who, caplog):
    make, clock = setup
    w = make()
    w.round()
    srv.fail_connect = 5
    w.mailbox.drop()
    slept = []
    w.run(stop=lambda: len(slept) >= 7, sleep=slept.append)
    assert slept == [60, 60, 120, 240, 480, 60, 60]  # backoff, at least the poll interval, then back to it
    assert "mail server: connect: ConnectionRefusedError" in caplog.text


def test_backoff_is_capped(setup, srv):
    make, clock = setup
    w = make()
    srv.fail_connect = 100
    slept = []
    w.run(stop=lambda: len(slept) >= 8, sleep=slept.append)
    assert max(slept) == imapwatch.BACKOFF_MAX and slept[-1] == imapwatch.BACKOFF_MAX


def test_a_dropped_connection_is_replaced_at_once(setup, srv, store, who):
    make, clock = setup
    w = make()
    w.round()
    srv.fail_status = 1
    srv.deliver()
    w.round()  # no exception: reconnected within the round
    assert srv.connects == 2 and len(open_items(store, who)) == 1


def test_waypoint_down_keeps_the_state_and_carries_on(setup, srv, store, who, tmp_path, caplog):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    good = w.client
    w.client = WaypointClient("http://127.0.0.1:9", "t0ken", timeout=2)  # nothing listens there
    before = (tmp_path / "state" / "imap-watch.json").read_text()
    with pytest.raises(Unavailable):
        w.round()
    assert (tmp_path / "state" / "imap-watch.json").read_text() == before
    slept = []
    w.run(stop=lambda: len(slept) >= 1, sleep=slept.append)
    assert slept == [60] and "Waypoint unavailable" in caplog.text
    w.client = good
    w.round()
    assert len(open_items(store, who)) == 1


def test_waypoint_refusing_is_logged_with_the_field(setup, srv, caplog):
    make, clock = setup
    w = make(owner="nobody")  # not a client
    w.round()
    srv.deliver()
    slept = []
    w.run(stop=lambda: len(slept) >= 1, sleep=slept.append)
    assert slept == [300] and "Waypoint refused: invalid (field owner)" in caplog.text


def test_the_password_never_shows(setup, srv, caplog, tmp_path, capsys):
    caplog.set_level(logging.DEBUG)
    make, clock = setup
    srv.login_ok = False
    w = make()
    with pytest.raises(MailUnavailable) as e:
        w.round()
    assert str(e.value) == "login: error"
    slept = []
    w.run(stop=lambda: len(slept) >= 2, sleep=slept.append)
    assert PASSWORD not in caplog.text and PASSWORD not in repr(w.mailbox) and PASSWORD not in repr(w)
    assert "AUTHENTICATIONFAILED" not in caplog.text  # the server's own words are not passed on


def renewing(w, *answers):
    """W's mailbox gets its password again from ANSWERS, one per call; an exception is raised."""
    left = list(answers)

    def renew():
        got = left.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    w.mailbox._renew = renew
    return left


def test_a_refused_login_gets_the_password_again(setup, srv, caplog):
    make, clock = setup
    w = make()
    w.round()
    assert srv.passwords == [PASSWORD]
    left = renewing(w, PasswordUnavailable("imap.password_command (pass): exited with status 2"),
                    OSError(5, "with " + PASSWORD), "n3w-secret", "never asked")
    srv.login_ok = False
    w.mailbox.drop()
    with pytest.raises(MailUnavailable, match="^login: error$"):
        w.round()
    connects = srv.connects
    with pytest.raises(MailUnavailable, match="no password now: .*exited with status 2"):
        w.round()
    with pytest.raises(MailUnavailable, match="no password now: OSError$"):
        w.round()
    assert srv.connects == connects  # no login with the old one meanwhile
    srv.login_ok = True
    w.round()
    assert srv.passwords == [PASSWORD, PASSWORD, "n3w-secret"]
    w.mailbox.drop()
    w.round()  # it works: kept, not asked for again
    assert srv.passwords[-1] == "n3w-secret" and left == ["never asked"]


def test_a_connection_lost_at_login_does_not_ask_for_the_password(setup, srv, monkeypatch):
    make, clock = setup
    w = make()
    left = renewing(w, "never asked")

    def login(self, user, password):
        raise imaplib.IMAP4.abort("socket error: EOF")

    with monkeypatch.context() as m:
        m.setattr(FakeIMAP, "login", login)
        with pytest.raises(MailUnavailable):
            w.round()
    w.round()
    assert left == ["never asked"] and srv.passwords == [PASSWORD]


def test_build_reads_a_changed_password_file(tmp_path, srv, server, tokens):
    private(tmp_path / "w.token", tokens["agent-c"] + "\n")
    secret = private(tmp_path / "imap.pass", "old-secret\n")
    w = imapwatch.build(make_cfg(tmp_path, url=server.base), connect=srv.connect)
    srv.login_ok = False
    with pytest.raises(MailUnavailable):
        w.mailbox.status()
    secret.write_text("n3w-secret\n")
    srv.login_ok = True
    w.mailbox.status()
    assert srv.passwords == ["old-secret", "n3w-secret"]


@pytest.mark.parametrize("answer", [b"9" * 5000, b"4 4294967296", b"4 0", b"4 x5", b"4 -5"])
def test_a_hostile_search_answer_is_a_mail_failure_not_a_crash(setup, srv, store, who, caplog, answer):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    srv.search_answer = answer
    slept = []
    w.run(stop=lambda: len(slept) >= 2, sleep=slept.append)  # no exception
    assert slept == [60, 60] and "mail server: search: " in caplog.text
    assert open_items(store, who) == [] and w.state.uidnext == 4  # nothing taken from that answer
    srv.search_answer = None
    w.round()
    assert len(open_items(store, who)) == 1


@pytest.mark.parametrize("command, answer, logged", [
    ("STATUS", "NO", "status: answered NO"),
    ("STATUS", "PREAUTH", "status: answered unexpectedly"),
    ("EXAMINE", "BAD", "examine: answered BAD"),
])
def test_a_refused_command_is_a_mail_failure_without_the_servers_words(setup, srv, store, who, caplog, command,
                                                                       answer, logged):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    srv.refuse = {command: answer}
    slept = []
    w.run(stop=lambda: len(slept) >= 1, sleep=slept.append)
    assert slept == [60] and f"mail server: {logged}" in caplog.text
    assert "words of the server" not in caplog.text and w.mailbox.conn is None
    assert open_items(store, who) == [] and w.state.uidnext == 4
    srv.refuse = {}
    w.round()
    assert len(open_items(store, who)) == 1


@pytest.mark.parametrize("data, logged", [
    ([None], "without UIDNEXT and UIDVALIDITY"),
    ([], "without UIDNEXT and UIDVALIDITY"),
    ([b'"INBOX" (MESSAGES 3)'], "without UIDNEXT and UIDVALIDITY"),
    ([b'"INBOX" (UIDNEXT soon UIDVALIDITY 7)'], "without UIDNEXT and UIDVALIDITY"),
    ([b'"INBOX" (UIDNEXT 0 UIDVALIDITY 7)'], "numbers out of range"),
    ([b'"INBOX" (UIDNEXT 5 UIDVALIDITY 4294967296)'], "numbers out of range"),
])
def test_a_broken_status_answer_is_a_mail_failure_and_changes_nothing(setup, srv, store, who, data, logged):
    make, clock = setup
    w = make()
    w.round()
    before = dataclasses.replace(w.state)
    srv.status_answer = data
    with pytest.raises(MailUnavailable, match=logged):
        w.round()
    assert w.state == before and w.mailbox.conn is None and open_items(store, who) == []


def test_a_stop_during_a_round_ends_it_without_another_wait(setup, srv):
    make, clock = setup
    w = make()
    stops = iter([False, True, True])
    slept = []
    w.run(stop=lambda: next(stops), sleep=slept.append)
    assert slept == [] and srv.commands[-1] == "LOGOUT" and w.mailbox.conn is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_an_unwritable_state_folder_is_logged_and_survived(setup, srv, store, who, tmp_path, caplog):
    make, clock = setup
    w = make()
    w.round()
    folder = tmp_path / "state"
    srv.deliver()
    folder.chmod(0o500)
    try:
        slept = []
        w.run(stop=lambda: len(slept) >= 3, sleep=slept.append)  # no exception
        assert "state file: cannot write (PermissionError)" in caplog.text
        assert slept == [60, 60, 120]  # backs off like a mail failure
        assert len(open_items(store, who)) == 1  # created once, not once per round
    finally:
        folder.chmod(0o700)
    w.round()  # writable again: the state that couldn't be written is written now
    saved = json.loads((folder / "imap-watch.json").read_text())
    assert saved["open_item"] == open_items(store, who)[0]["id"]


def test_any_other_exception_is_logged_by_type_and_survived(setup, srv, caplog):
    make, clock = setup

    class Odd:
        def request(self, method, path, body=None, query=None, timeout=None):
            raise KeyError("words from somewhere")

    w = make(client=Odd())
    w.round()
    srv.deliver()
    slept = []
    w.run(stop=lambda: len(slept) >= 2, sleep=slept.append)  # no exception
    assert "unexpected KeyError" in caplog.text and "words from somewhere" not in caplog.text
    assert slept == [60, 60] and w.mailbox.conn is None  # the connection was dropped too


# ---------------------------------------------------------------------- the state file


def test_state_is_written_atomically_and_privately(tmp_path):
    path = tmp_path / "deep" / "er" / "s.json"
    imapwatch.save_state(str(path), State(mailbox="k", uidvalidity=1, uidnext=2, since=fmt(T0)))
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["s.json"]  # no temporary file left
    assert imapwatch.load_state(str(path)).uidnext == 2


def test_a_failed_write_leaves_the_old_state(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    imapwatch.save_state(str(path), State(mailbox="k", uidvalidity=1, uidnext=2, since=fmt(T0)))

    def boom(*a):
        raise OSError("disk full")

    monkeypatch.setattr(imapwatch.os, "replace", boom)
    with pytest.raises(OSError):
        imapwatch.save_state(str(path), State(mailbox="k", uidvalidity=1, uidnext=9, since=fmt(T0)))
    assert imapwatch.load_state(str(path)).uidnext == 2
    assert [p.name for p in tmp_path.iterdir()] == ["s.json"]


def test_a_failed_write_reports_its_own_error_even_if_the_clean_up_fails(tmp_path, monkeypatch):
    def fails(why):
        def boom(*a):
            raise OSError(why)
        return boom

    monkeypatch.setattr(imapwatch.os, "replace", fails("disk full"))
    monkeypatch.setattr(imapwatch.os, "unlink", fails("no such file"))
    with pytest.raises(OSError, match="disk full"):
        imapwatch.save_state(str(tmp_path / "s.json"), State())


def test_a_folder_that_cant_be_synced_is_no_failure(tmp_path, monkeypatch):
    """Some network file systems refuse fsync on a folder; the state is written all the same."""
    real = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(22, "Invalid argument")
        real(fd)

    monkeypatch.setattr(imapwatch.os, "fsync", fsync)
    path = tmp_path / "s.json"
    imapwatch.save_state(str(path), State(mailbox="k", uidvalidity=1, uidnext=2, since=fmt(T0)))
    assert imapwatch.load_state(str(path)).uidnext == 2


@pytest.mark.parametrize("text", ["not json", "[]", '{"version": 1}', '{"version": 2}',
                                  '{"version":1,"mailbox":"k","uidvalidity":"x","uidnext":1,"since":null,'
                                  '"open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":"k","uidvalidity":1,"uidnext":1,"since":null,'
                                  '"open_item":"rm -rf","last_item_at":null}',
                                  # each field fine alone, but not together (review finding 3):
                                  '{"version":1,"mailbox":"k","uidvalidity":7,"uidnext":5,"since":null,'
                                  '"open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":"k","uidvalidity":7,"uidnext":0,'
                                  '"since":"2026-03-10T09:30:00Z","open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":null,"uidvalidity":7,"uidnext":5,'
                                  '"since":"2026-03-10T09:30:00Z","open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":"k","uidvalidity":4294967296,"uidnext":5,'
                                  '"since":"2026-03-10T09:30:00Z","open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":5,"uidvalidity":7,"uidnext":5,'
                                  '"since":"2026-03-10T09:30:00Z","open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":"k","uidvalidity":7,"uidnext":null,"since":null,'
                                  '"open_item":null,"last_item_at":null}',
                                  '{"version":1,"mailbox":"k","uidvalidity":null,"uidnext":5,'
                                  '"since":"2026-03-10T09:30:00Z","open_item":null,"last_item_at":null}'])
def test_a_bad_state_file_means_a_new_baseline(tmp_path, text, caplog):
    path = tmp_path / "s.json"
    path.write_text(text)
    assert imapwatch.load_state(str(path)) == State()
    assert "new baseline" in caplog.text


def test_a_state_file_without_since_is_a_new_baseline_not_a_crash(setup, srv, store, who, tmp_path):
    make, clock = setup
    w = make()
    w.round()
    path = tmp_path / "state" / "imap-watch.json"
    st = json.loads(path.read_text())
    st["since"] = None
    path.write_text(json.dumps(st))
    w2 = make()
    srv.deliver()
    w2.round()  # a new baseline, then the next mail gives an item
    srv.deliver()
    w2.round()
    assert len(open_items(store, who)) == 1


def test_a_state_file_of_another_mailbox_is_not_used(setup, srv, store, who, tmp_path, caplog):
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    w2 = make(mailbox="Archive")
    w2.round()  # same file, another mailbox: baseline, no item
    assert open_items(store, who) == []
    [warn] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "belongs to another mailbox" in warn.getMessage()


def test_the_open_item_of_another_mailbox_is_not_followed(setup, srv, server, tokens, store, who):
    """Review nit 10: a state file of another mailbox drops its open item; it is not read, nor waited on."""
    make, clock = setup
    w = make()
    w.round()
    srv.deliver()
    w.round()
    [item] = open_items(store, who)
    assert w.state.open_item == item["id"]

    class Recording(WaypointClient):
        def request(self, method, path, *a, **kw):
            calls.append((method, path))
            return super().request(method, path, *a, **kw)

    calls = []
    w2 = make(client=Recording(server.base, tokens["agent-c"], timeout=10), mailbox="Archive")
    assert w2.state.open_item == item["id"]  # same file, written by the INBOX watcher
    w2.round()
    assert w2.state.open_item is None
    assert ("GET", f"/v1/items/{item['id']}") not in calls
    assert imapwatch.load_state(w2.cfg.state_path()).open_item is None


def test_watchers_of_two_mailboxes_keep_their_own_state_by_default(setup, srv, store, who, tmp_path,
                                                                     monkeypatch):
    """Review finding 2: a copied config without [state] file must not share one state file."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    make, clock = setup
    inbox = make(state_file=None)
    archive = make(state_file=None, mailbox="Archive", title="New archive mail")
    assert inbox.cfg.state_path() != archive.cfg.state_path()
    assert inbox.cfg.state_path().startswith("~/.local/state/waypoint/imap-watch-")
    inbox.round()
    archive.round()
    srv.deliver()
    # both restart (their state comes from their files again), then look
    inbox, archive = make(state_file=None), make(state_file=None, mailbox="Archive", title="New archive mail")
    inbox.round()
    archive.round()
    assert sorted(i["title"] for i in open_items(store, who)) == ["New archive mail", "New mail to read"]


# ---------------------------------------------------------------------- configuration and files


def example_text(tmp_path) -> str:
    text = (ROOT / "imap-watch.example.toml").read_text(encoding="utf-8")
    for old, new in (('"~/.config/waypoint/tokens/mail-watch.token"', "w.token"),
                     ):
        assert old in text, old
        text = text.replace(old, f'"{tmp_path / new}"')
    old = 'password_command = ["pass", "show", "mail/imap"]'
    assert old in text and '# password_file = "~/.config/waypoint/imap-password"' in text
    text = text.replace(old, f'password_file = "{tmp_path / "imap.pass"}"')
    old = '# file = "~/.local/state/waypoint/imap-watch-work.json"'
    assert old in text  # left out in the example: the default is a file per mailbox
    return text.replace(old, f'file = "{tmp_path / "state.json"}"')


def test_the_example_uses_pass(tmp_path):
    p = tmp_path / "w.toml"
    p.write_text((ROOT / "imap-watch.example.toml").read_text(encoding="utf-8"))
    cfg = imapwatch.load(str(p))
    assert cfg.password_command == ["pass", "show", "mail/imap"] and cfg.password_file is None


def test_example_config_loads(tmp_path):
    cfg_path = tmp_path / "w.toml"
    cfg_path.write_text(example_text(tmp_path))
    cfg = imapwatch.load(str(cfg_path))
    assert (cfg.host, cfg.port, cfg.mailbox, cfg.owner, cfg.track) == ("imap.example.org", 993, "INBOX", "agent-a",
                                                                        "mail")
    assert cfg.poll == timedelta(minutes=2) and cfg.min_gap == timedelta(minutes=15)
    assert cfg.wake == timedelta(0) and cfg.title == "New mail to read"


GOOD = ('[waypoint]\ntoken_file = "t"\n[imap]\nhost = "imap.example.org"\nuser = "alice"\npassword_file = "p"\n'
        '[item]\nowner = "agent-a"\ntrack = "mail"\n')


def test_defaults(tmp_path):
    p = tmp_path / "w.toml"
    p.write_text(GOOD)
    cfg = imapwatch.load(str(p))
    assert (cfg.url, cfg.port, cfg.mailbox, cfg.poll, cfg.wake, cfg.min_gap, cfg.ca_file) == (
        "http://127.0.0.1:7130", 993, "INBOX", timedelta(minutes=1), timedelta(0), timedelta(minutes=10), None)
    assert cfg.state_file is None
    assert re.fullmatch(r"~/\.local/state/waypoint/imap-watch-[0-9a-f]{16}\.json", cfg.state_path())
    other = dataclasses.replace(cfg, mailbox="Archive")
    assert other.state_path() != cfg.state_path()


@pytest.mark.parametrize("change,err", [
    (("", "[extra]\n"), "unknown section: extra"),
    (('track = "mail"\n', 'track = "mail"\ncolour = "red"\n'), "unknown key: item.colour"),
    (('host = "imap.example.org"\n', ""), "imap.host is required"),
    (('password_file = "p"\n', ""), "give password_command (recommended) or password_file"),
    (('password_file = "p"\n', 'password_file = "p"\npassword_command = ["pass", "show", "m"]\n'), "not both"),
    (('password_file = "p"\n', 'password_command = "pass show m"\n'), "imap.password_command: a list"),
    (('password_file = "p"\n', 'password_command = []\n'), "imap.password_command: a list"),
    (('password_file = "p"\n', 'password_command = ["pass", ""]\n'), "imap.password_command: a list"),
    (('password_file = "p"\n', 'password_command = [" ", "x"]\n'), "imap.password_command: a list"),
    (('password_file = "p"\n', 'password_command = ["pass", 3]\n'), "imap.password_command: a list"),
    (('owner = "agent-a"\n', ""), "item.owner is required"),
    (('token_file = "t"\n', ""), "waypoint.token_file is required"),
    (('host = "imap.example.org"\n', 'host = "imap.example.org"\nport = true\n'), "imap.port"),
    (('host = "imap.example.org"\n', 'host = "imap.example.org"\nport = 0\n'), "imap.port"),
    (('host = "imap.example.org"\n', 'host = "imap.example.org"\npoll = "10s"\n'), "imap.poll: a duration"),
    (('host = "imap.example.org"\n', 'host = "imap.example.org"\npoll = "0m"\n'), "imap.poll: from 1m to 1h"),
    (('host = "imap.example.org"\n', 'host = "imap.example.org"\nmailbox = "Entwürfe"\n'), "imap.mailbox"),
    (('track = "mail"\n', 'track = "mail"\ntitle = "' + "x" * 81 + '"\n'), "item.title: 81 characters"),
    (('track = "mail"\n', 'track = "mail"\ntitle = "Mail for bob@example.org"\n'), "item.title: looks like"),
    (('track = "mail"\n', 'track = "mail"\ntitle = "two\\nlines"\n'), "item.title: text in quotes"),
    (('track = "mail"\n', 'track = "Mail Box"\n'), "item.track: lower case"),
    (('track = "mail"\n', 'track = "mail"\nmin_gap = "8d"\n'), "item.min_gap: from 0m to 7d"),
    (('token_file = "t"\n', 'token_file = "t"\nurl = "ftp://x"\n'), "waypoint.url"),
    (('', "state = 3\n"), "state: a [state] table"),
])
def test_bad_configs(tmp_path, change, err):
    old, new = change
    text = GOOD.replace(old, new, 1) if old else new + GOOD if new.startswith("state") else GOOD + new
    p = tmp_path / "w.toml"
    p.write_text(text)
    with pytest.raises(imapwatch.ConfigError, match=re.escape(err)):
        imapwatch.load(str(p))


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620])
def test_secret_files_others_may_read_are_refused(tmp_path, mode):
    p = tmp_path / "pass"
    p.write_text("pw\n")
    p.chmod(mode)
    with pytest.raises(imapwatch.ConfigError, match="can be read by other users") as e:
        imapwatch.read_secret(str(p), "password")
    assert "pw" not in str(e.value).replace(str(p), "")


def test_a_non_ascii_password_is_a_configuration_error(tmp_path, capsys):
    """IMAP LOGIN sends the password as ASCII: say so at the start (exit 2), not as
    'login: UnicodeEncodeError' every round."""
    with pytest.raises(imapwatch.ConfigError, match="must be ASCII") as e:
        imapwatch.read_secret(str(private(tmp_path / "p", "pässword\n")), "password", ascii_only=True)
    assert "pässword" not in str(e.value)
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path))
    files(tmp_path)
    (tmp_path / "imap.pass").write_text("pässword\n")
    assert imapwatch.main(["--config", str(p), "--check"]) == 2
    assert "must be ASCII" in capsys.readouterr().err


def test_secret_files(tmp_path):
    assert imapwatch.read_secret(str(private(tmp_path / "a", " pass word \n")), "password") == " pass word "
    for bad in ("", "\n", "one\ntwo\n"):
        with pytest.raises(imapwatch.ConfigError, match="one line"):
            imapwatch.read_secret(str(private(tmp_path / "b", bad)), "password")
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "a")
    with pytest.raises(OSError):
        imapwatch.read_secret(str(link), "password")  # a symlink is not followed


def test_a_secret_file_that_holds_no_secret(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir(mode=0o700)
    with pytest.raises(imapwatch.ConfigError, match="is not a regular file"):
        imapwatch.read_secret(str(folder), "password")
    big = private(tmp_path / "big", "x" * (imapwatch.MAX_SECRET + 1))
    with pytest.raises(imapwatch.ConfigError, match="is too large") as e:
        imapwatch.read_secret(str(big), "password")
    assert "xxx" not in str(e.value)
    binary = private(tmp_path / "binary", "")
    binary.write_bytes(b"\xff\xfepw\n")
    with pytest.raises(imapwatch.ConfigError, match="is not UTF-8 text"):
        imapwatch.read_secret(str(binary), "password")


def test_the_ca_file_must_exist(tmp_path, srv):
    p = tmp_path / "w.toml"
    p.write_text(GOOD.replace('user = "alice"\n', 'user = "alice"\nca_file = "ca.pem"\n'))
    assert imapwatch.load(str(p)).ca_file == "ca.pem"
    files(tmp_path)
    with pytest.raises(imapwatch.ConfigError, match="imap.ca_file: no such file"):
        imapwatch.build(make_cfg(tmp_path, ca_file=str(tmp_path / "missing.pem")), connect=srv.connect)
    assert srv.connects == 0


def files(tmp_path, token_mode=0o600, pass_mode=0o600):
    private(tmp_path / "w.token", "t0ken\n").chmod(token_mode)
    private(tmp_path / "imap.pass", PASSWORD + "\n").chmod(pass_mode)


def test_main_refuses_readable_files(tmp_path, capsys):
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path))
    files(tmp_path, token_mode=0o644)
    assert imapwatch.main(["--config", str(p), "--check"]) == 2
    assert "token file" in capsys.readouterr().err
    files(tmp_path, pass_mode=0o640)
    assert imapwatch.main(["--config", str(p), "--check"]) == 2
    err = capsys.readouterr().err
    assert "password file" in err and PASSWORD not in err


def test_check_leaves_a_malformed_state_file_where_it_is(tmp_path, server, tokens, store, who, srv, capsys):
    store.put_track(who("agent-a"), "mail", {"title": "Mail"})
    files(tmp_path)
    (tmp_path / "w.token").write_text(tokens["agent-c"] + "\n")
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))
    cfg = imapwatch.load(str(p))
    state = Path(cfg.state_path())
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("not json")
    imapwatch.main(["--config", str(p), "--check"], connect=srv.connect)
    assert state.read_text() == "not json" and not state.with_name(state.name + ".bad").exists()


def test_check_ok(tmp_path, server, tokens, store, who, srv, capsys):
    store.put_track(who("agent-a"), "mail", {"title": "Mail"})
    files(tmp_path)
    (tmp_path / "w.token").write_text(tokens["agent-c"] + "\n")
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))
    assert imapwatch.main(["--config", str(p), "--check"], connect=srv.connect) == 0
    out = capsys.readouterr()
    assert "configuration OK" in out.out and PASSWORD not in out.out + out.err
    # review finding 5: an agent can't look clients up, so --check must not claim the owner is fine
    assert "owner agent-a not checked: it must be an existing agent or human" in out.out
    assert srv.commands == ["LOGIN", "CAPABILITY", "STATUS", "LOGOUT"]
    assert not (tmp_path / "state.json").exists()  # --check changes nothing
    assert store.list_items(owner="agent-a")[0] == []


def test_check_reports_each_problem(tmp_path, server, tokens, srv, capsys):
    files(tmp_path)
    (tmp_path / "w.token").write_text(tokens["agent-c"] + "\n")
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))
    srv.login_ok = False
    assert imapwatch.main(["--config", str(p), "--check"], connect=srv.connect) == 1
    err = capsys.readouterr().err
    assert "no track mail" in err and "imap: login: error" in err and PASSWORD not in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_check_reports_an_unwritable_state_folder_and_waypoint_down(tmp_path, setup, srv):
    make, clock = setup
    folder = tmp_path / "locked"
    folder.mkdir()
    # the state folder doesn't exist yet: the nearest folder that does decides
    w = make(client=WaypointClient("http://127.0.0.1:9", "t0ken", timeout=2),
             state_file=str(folder / "state" / "s.json"))
    folder.chmod(0o500)
    try:
        problems = imapwatch.check(w)
    finally:
        folder.chmod(0o700)
    assert problems == [f"state: can't write in {folder / 'state'}", "waypoint: unavailable"]
    assert srv.commands[-1] == "LOGOUT"  # the mailbox was tried all the same, and left


def test_sigterm_logs_out_and_exits_0(tmp_path, server, srv, monkeypatch):
    files(tmp_path)
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))

    def run(self):
        self.round()
        signal.raise_signal(signal.SIGTERM)
        pytest.fail("still running after SIGTERM")

    monkeypatch.setattr(Watcher, "run", run)
    # a handler of the test's own first, so a watcher that sets none fails the test, not the test run
    before = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        assert imapwatch.main(["--config", str(p)], connect=srv.connect) == 0
    finally:
        signal.signal(signal.SIGTERM, before)
    assert srv.commands == ["LOGIN", "CAPABILITY", "STATUS", "LOGOUT"]
    assert json.loads((tmp_path / "state.json").read_text())["uidnext"] == 4


def test_check_reports_a_state_file_of_another_mailbox(tmp_path, server, tokens, store, who, srv, capsys):
    store.put_track(who("agent-a"), "mail", {"title": "Mail"})
    files(tmp_path)
    (tmp_path / "w.token").write_text(tokens["agent-c"] + "\n")
    imapwatch.save_state(str(tmp_path / "state.json"), State(mailbox="0123456789abcdef", uidvalidity=1, uidnext=2,
                                                            since=fmt(T0)))
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))
    assert imapwatch.main(["--config", str(p), "--check"], connect=srv.connect) == 1
    assert "belongs to another mailbox" in capsys.readouterr().err


def test_check_with_a_wrong_token(tmp_path, server, srv, store, who, capsys):
    store.put_track(who("agent-a"), "mail", {"title": "Mail"})
    files(tmp_path)
    p = tmp_path / "w.toml"
    p.write_text(example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"'))
    assert imapwatch.main(["--config", str(p), "--check"], connect=srv.connect) == 1
    assert "waypoint: refused (unauthorized)" in capsys.readouterr().err


def test_main_reports_config_errors(tmp_path, capsys):
    p = tmp_path / "w.toml"
    p.write_text("[waypoint]\n")
    assert imapwatch.main(["--config", str(p)]) == 2
    assert "waypoint.token_file is required" in capsys.readouterr().err


def test_console_script_is_declared():
    assert 'waypoint-imap-watch = "waypoint.imapwatch:main"' in (ROOT / "pyproject.toml").read_text()


# ---------------------------------------------------------------------- TLS, for real


class TinyImapServer:
    """Just enough IMAP4rev1 over TLS on 127.0.0.1 for imaplib: records every command it gets."""

    def __init__(self, cert: Path, key: Path):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.commands: list[str] = []
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.1)
        while not self.stopping.is_set():
            try:
                raw, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                with self.ctx.wrap_socket(raw, server_side=True) as conn:
                    conn.settimeout(10)
                    self._session(conn.makefile("rwb", buffering=0))
            except (OSError, ssl.SSLError):
                continue

    def _session(self, f):
        f.write(b"* OK [CAPABILITY IMAP4rev1 UNSELECT] ready\r\n")
        while line := f.readline():
            tag, _, rest = line.decode().rstrip("\r\n").partition(" ")
            word = rest.split(" ", 2)
            cmd = word[0].upper() if word[0].upper() != "UID" else "UID " + word[1].upper()
            self.commands.append(cmd)
            if cmd == "CAPABILITY":
                f.write(b"* CAPABILITY IMAP4rev1 UNSELECT\r\n")
            elif cmd == "STATUS":
                f.write(b'* STATUS "INBOX" (UIDNEXT 12 UIDVALIDITY 99)\r\n')
            elif cmd == "EXAMINE":
                f.write(b"* 2 EXISTS\r\n* OK [UIDVALIDITY 99] ok\r\n")
                f.write(f"{tag} OK [READ-ONLY] done\r\n".encode())
                continue
            elif cmd == "UID SEARCH":
                f.write(b"* SEARCH 10 11\r\n")
            elif cmd == "LOGOUT":
                f.write(b"* BYE\r\n")
                f.write(f"{tag} OK done\r\n".encode())
                return
            elif cmd not in ("LOGIN", "UNSELECT"):
                f.write(f"{tag} BAD not here\r\n".encode())
                continue
            f.write(f"{tag} OK done\r\n".encode())

    def stop(self):
        self.stopping.set()
        self.thread.join(timeout=10)
        self.sock.close()


@pytest.fixture
def tls_server(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=waypoint test server",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True, timeout=60)
    srv = TinyImapServer(cert, key)
    yield srv, cert
    srv.stop()


def test_tls_certificate_is_verified(tls_server, tmp_path):
    srv, cert = tls_server
    cfg = make_cfg(tmp_path, host="127.0.0.1", port=srv.port)
    with pytest.raises(MailUnavailable, match="connect: SSLCertVerificationError"):
        Mailbox(cfg, PASSWORD).status()  # a certificate no system CA signed
    assert "LOGIN" not in srv.commands  # the password was never sent


def test_tls_with_its_ca_file_works_read_only(tls_server, tmp_path):
    srv, cert = tls_server
    cfg = make_cfg(tmp_path, host="127.0.0.1", port=srv.port, ca_file=str(cert))
    mb = Mailbox(cfg, PASSWORD)
    assert mb.status() == (99, 12)
    assert mb.count_from(10) == (2, 11)
    mb.drop()
    # imaplib's own CAPABILITY commands, before and after LOGIN, differ between Python releases;
    # the watcher asks once after LOGIN, and UNSELECT shows that it read the answer
    assert [c for c in srv.commands if c != "CAPABILITY"] == ["LOGIN", "STATUS", "EXAMINE", "UID SEARCH",
                                                               "UNSELECT", "LOGOUT"]
    assert "CAPABILITY" in srv.commands[srv.commands.index("LOGIN"):srv.commands.index("STATUS")]
    assert not {"SELECT", "FETCH", "STORE", "COPY", "EXPUNGE"} & set(srv.commands)


def test_tls_host_name_must_match(tls_server, tmp_path):
    srv, cert = tls_server
    # the certificate names 127.0.0.1 only: no DNS name, and a CN that is no host name
    cfg = make_cfg(tmp_path, host="localhost", port=srv.port, ca_file=str(cert))
    with pytest.raises(MailUnavailable, match="connect: SSLCertVerificationError"):
        Mailbox(cfg, PASSWORD).status()


def test_a_silent_server_times_out(tmp_path, monkeypatch):
    sock = socket.create_server(("127.0.0.1", 0))  # accepts, never answers
    try:
        monkeypatch.setattr(imapwatch, "NETWORK_TIMEOUT", 0.5)
        cfg = make_cfg(tmp_path, host="127.0.0.1", port=sock.getsockname()[1])
        with pytest.raises(MailUnavailable, match="connect: "):
            Mailbox(cfg, PASSWORD).status()
    finally:
        sock.close()


# ---------------------------------------------------------------------- password_command


def command(tmp_path, code: str) -> list[str]:
    """A password command: this Python running a small script (no shell anywhere)."""
    script = tmp_path / "pw.py"
    script.write_text(code)
    return [sys.executable, "-I", str(script)]


def test_password_command_gives_its_first_line(tmp_path):
    cmd = command(tmp_path, f"print({PASSWORD!r}); print('login: alice'); print('url: x')\n")
    assert imapwatch.run_password_command(cmd) == PASSWORD
    crlf = command(tmp_path, f"import sys; sys.stdout.buffer.write({(PASSWORD + chr(13) + chr(10)).encode()!r})\n")
    assert imapwatch.run_password_command(crlf) == PASSWORD
    # a non-UTF-8 line after the password doesn't matter: only the first line is read
    tail = command(tmp_path, f"import sys; sys.stdout.buffer.write({PASSWORD.encode()!r} + b'\\n\\xff\\n')\n")
    assert imapwatch.run_password_command(tail) == PASSWORD


def test_password_command_runs_without_a_shell_or_stdin(tmp_path):
    out = tmp_path / "seen.json"
    cmd = command(tmp_path, f"""import json, sys
json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}, open({str(out)!r}, "w"))
print("pw")
""") + ["a b", "$HOME", "; echo hi"]
    assert imapwatch.run_password_command(cmd) == "pw"
    assert json.loads(out.read_text()) == {"argv": ["a b", "$HOME", "; echo hi"], "stdin": ""}


@pytest.mark.parametrize("code,err", [
    (f"import sys; print({PASSWORD!r}); print('oops', file=sys.stderr); sys.exit(3)\n", "exited with status 3"),
    ("print('')\nprint('second')\n", "its first line is empty"),
    ("pass\n", "its first line is empty"),
    ("print('p\\u00e4ssword')\n", "must be ASCII"),
    ("import sys; sys.stdout.buffer.write(b'\\xff\\xfe\\n')\n", "not UTF-8"),
    ("print('x' * 70000)\n", "too large"),
])
def test_password_command_failures_never_show_its_output(tmp_path, code, err):
    with pytest.raises(imapwatch.PasswordUnavailable, match=re.escape(err)) as e:
        imapwatch.run_password_command(command(tmp_path, code))
    text = str(e.value)
    assert text.startswith("imap.password_command (") and PASSWORD not in text and "oops" not in text
    assert "ssword" not in text.replace("password", "")
    assert e.value.__context__ is None or e.value.__suppress_context__  # no chained text from the command


def test_password_command_not_found_or_too_slow(tmp_path):
    with pytest.raises(imapwatch.PasswordUnavailable, match="command not found"):
        imapwatch.run_password_command([str(tmp_path / "no-such-command")])
    with pytest.raises(imapwatch.PasswordUnavailable, match=r"no answer in 0\.5 s"):
        imapwatch.run_password_command(command(tmp_path, "import time; time.sleep(30)\n"), timeout=0.5)


def test_password_command_that_cant_be_run(tmp_path):
    script = tmp_path / "not-executable"
    script.write_text("#!/bin/sh\necho pw\n")
    script.chmod(0o600)
    with pytest.raises(imapwatch.PasswordUnavailable, match=r"could not run it \(PermissionError\)"):
        imapwatch.run_password_command([str(script)])


def test_password_command_output_is_capped_not_read_to_the_end(tmp_path):
    # a command that never stops printing is refused as soon as it passes the limit, not at the timeout
    endless = command(tmp_path, "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n")
    t0 = time.monotonic()
    with pytest.raises(imapwatch.PasswordUnavailable, match="its output is too large") as e:
        imapwatch.run_password_command(endless, timeout=20)
    assert time.monotonic() - t0 < 10
    assert "xxx" not in str(e.value)


def test_password_command_output_limit_is_exact(tmp_path):
    limit = imapwatch.MAX_COMMAND_OUTPUT
    at = command(tmp_path, f"import sys; sys.stdout.write('p' + 'x' * {limit - 2} + '\\n')\n")
    assert imapwatch.run_password_command(at) == "p" + "x" * (limit - 2)
    over = command(tmp_path, f"import sys; sys.stdout.write('p' + 'x' * {limit - 1} + '\\n')\n")
    with pytest.raises(imapwatch.PasswordUnavailable, match="too large"):
        imapwatch.run_password_command(over)


def test_password_command_that_keeps_running_after_its_answer_is_too_slow(tmp_path):
    # it printed a line and closed its output, but never exits: refused at the timeout, and stopped
    lingers = command(tmp_path, "import os, time\nprint('pw', flush=True)\nos.close(1)\ntime.sleep(30)\n")
    t0 = time.monotonic()
    with pytest.raises(imapwatch.PasswordUnavailable, match=r"no answer in 0\.5 s"):
        imapwatch.run_password_command(lingers, timeout=0.5)
    assert time.monotonic() - t0 < 5


def config_with_command(tmp_path, server, cmd: list[str]) -> Path:
    p = tmp_path / "w.toml"
    text = example_text(tmp_path).replace('url = "http://127.0.0.1:7130"', f'url = "{server.base}"')
    text = text.replace(f'password_file = "{tmp_path / "imap.pass"}"', f"password_command = {json.dumps(cmd)}")
    p.write_text(text)
    return p


def test_check_ok_with_password_command(tmp_path, server, tokens, store, who, srv, capsys):
    store.put_track(who("agent-a"), "mail", {"title": "Mail"})
    private(tmp_path / "w.token", tokens["agent-c"] + "\n")
    p = config_with_command(tmp_path, server, command(tmp_path, f"print({PASSWORD!r}); print('more')\n"))
    assert imapwatch.main(["--config", str(p), "--check"], connect=srv.connect) == 0
    out = capsys.readouterr()
    assert "configuration OK" in out.out and PASSWORD not in out.out + out.err
    assert srv.passwords == [PASSWORD]  # the first line, and nothing else, was the password


def test_a_failing_password_command_exits_1_so_systemd_retries(tmp_path, server, srv, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    private(tmp_path / "w.token", "t0ken\n")
    p = config_with_command(tmp_path, server, command(tmp_path, f"print({PASSWORD!r}); raise SystemExit(2)\n"))
    assert imapwatch.main(["--config", str(p)], connect=srv.connect) == 1
    out = capsys.readouterr()
    assert "imap.password_command (" in out.err and "exited with status 2" in out.err
    assert PASSWORD not in out.out + out.err + caplog.text and srv.commands == []



def test_a_status_answer_with_the_mailbox_as_a_literal_is_read(setup, srv):
    make, clock = setup
    srv.literal_status = True
    w = make()
    assert w.mailbox.status() == (7, 4)


def test_a_fifo_in_place_of_a_secret_file_is_refused_without_hanging(tmp_path):
    fifo = tmp_path / "token"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(imapwatch.ConfigError, match="not a regular file"):
        imapwatch.read_secret(str(fifo), "token")


def test_a_state_file_that_cant_be_read_stops_the_watcher(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    path = tmp_path / "s.json"
    path.write_text("{}")
    os.chmod(path, 0)
    try:
        with pytest.raises(imapwatch.StateUnreadable, match="can't be read"):
            imapwatch.load_state(str(path))
    finally:
        os.chmod(path, 0o600)


def test_a_malformed_state_file_is_kept_aside(tmp_path, caplog):
    path = tmp_path / "s.json"
    path.write_text("not json")
    assert imapwatch.load_state(str(path)) == State()
    assert (tmp_path / "s.json.bad").read_text() == "not json" and not path.exists()
    assert "kept as s.json.bad" in caplog.text


def test_password_command_whose_helper_keeps_its_output_open(tmp_path):
    # the command prints the password and exits, but a helper it started still holds stdout
    cmd = command(tmp_path, "import subprocess, sys, time\n"
                            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                            "print('pw', flush=True)\n")
    t0 = time.monotonic()
    assert imapwatch.run_password_command(cmd, timeout=10) == "pw"
    assert time.monotonic() - t0 < 5
