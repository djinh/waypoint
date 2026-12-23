"""waypoint-deliver: the loop, de-duplication, giving up after 30 minutes, back-off, config."""

from __future__ import annotations

import re

import pytest

from waypoint import deliver
from waypoint.adapters import DELIVERED, RETRY, Undeliverable
from waypoint.client import ApiFailure, Unavailable, WaypointClient
from waypoint.deliver import Deliverer


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeClient:
    """Answers fetches from a script and records confirmations."""

    def __init__(self):
        self.batches = []
        self.acks = []
        self.ack_fails = 0

    def request(self, method, path, body=None, query=None, timeout=None):
        if method == "GET":
            if not self.batches:
                return {"deliveries": [], "lease_seconds": 120}
            nxt = self.batches.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return {"deliveries": nxt, "lease_seconds": 120}
        if self.ack_fails:
            self.ack_fails -= 1
            raise Unavailable()
        self.acks.append((path.split("/")[3], body))
        return {}


class Adapter:
    def __init__(self, *results):
        self.results = list(results)
        self.seen = []

    def deliver(self, d):
        self.seen.append(d["id"])
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


def msg(did="D-1", recipient="agent-a", attempt=1, **kw):
    return {"id": did, "recipient": recipient, "kind": "wake", "attempt": attempt, "text": "Reminder", "summary": "S",
            **kw}


def setup(*results, recipient="agent-a"):
    client, clock, adapter = FakeClient(), Clock(), Adapter(*results)
    return client, clock, adapter, Deliverer(client, {recipient: adapter}, clock=clock)


def round_(d, wait=0):
    d.poll(wait)
    d.work()


def test_delivered_and_confirmed():
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [[msg()]]
    round_(d)
    assert adapter.seen == ["D-1"] and client.acks == [("D-1", {"result": "delivered"})]
    assert d.pending == {} and d.unconfirmed == {}


def test_a_repeat_while_working_on_it_is_ignored():
    client, clock, adapter, d = setup(RETRY)
    client.batches = [[msg()], [msg(attempt=2)]]
    round_(d)
    round_(d)  # handed out again, but our retry time hasn't come
    assert adapter.seen == ["D-1"]
    clock.t += 5
    round_(d)
    assert adapter.seen == ["D-1", "D-1"]


def test_a_lost_confirmation_is_not_a_second_delivery():
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [[msg()], [msg(attempt=2)]]
    client.ack_fails = 1
    round_(d)
    assert client.acks == [] and "D-1" in d.unconfirmed
    round_(d)  # the message comes again after its lease: confirm, don't deliver again
    assert adapter.seen == ["D-1"]
    assert client.acks == [("D-1", {"result": "delivered"})]


def test_gives_up_after_30_minutes_from_the_first_hand_out():
    client, clock, adapter, d = setup(RETRY)
    client.batches = [[msg()]]
    round_(d)
    clock.t += 29 * 60 + 59
    round_(d)
    assert client.acks == []
    clock.t += 1
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "no chance to deliver within 30 minutes"})]


def test_after_a_restart_a_message_handed_out_before_gets_its_own_time():
    """A new run of the deliverer doesn't know whether the recipient was busy all along (the old
    run's `ever_busy` is gone), so its waiting times count from its own first try, not from the
    first hand-out: one blocked look after a restart is not 30 minutes of being blocked."""
    client, clock, adapter, d = setup(RETRY)
    client.batches = [[msg(attempt=15)]]  # first handed out about 28 minutes ago
    round_(d)
    clock.t += 2 * 60
    round_(d)
    assert client.acks == []
    clock.t += 28 * 60
    round_(d)
    assert client.acks[0][1]["detail"] == "no chance to deliver within 30 minutes"


def test_unknown_recipient_is_undeliverable_at_once():
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [[msg(recipient="agent-z")]]
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "no adapter configured for this recipient"})]


def test_an_adapter_error_is_retried_and_logged_by_type(caplog):
    client, clock, adapter, d = setup(ValueError("pane text: secret"), DELIVERED)
    client.batches = [[msg()]]
    round_(d)
    assert client.acks == []
    assert "adapter failed on D-1: ValueError" in caplog.text and "secret" not in caplog.text
    clock.t += 5
    round_(d)
    assert client.acks == [("D-1", {"result": "delivered"})]


def test_adapter_undeliverable_detail_goes_with_the_ack():
    client, clock, adapter, d = setup(Undeliverable("the endpoint refused it (HTTP 404)"))
    client.batches = [[msg()]]
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "the endpoint refused it (HTTP 404)"})]


def test_backs_off_while_waypoint_is_down():
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [Unavailable(), Unavailable(), Unavailable(), [msg()]]
    sleeps = []
    rounds = iter(range(10))
    d.run(stop=lambda: next(rounds) >= 4, sleep=sleeps.append)
    assert sleeps == [1, 2, 4]
    assert client.acks == [("D-1", {"result": "delivered"})]


def test_backing_off_never_waits_more_than_a_minute():
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [Unavailable() for _ in range(9)]
    sleeps = []
    d.run(stop=lambda: len(sleeps) >= 9, sleep=sleeps.append)
    assert sleeps == [1, 2, 4, 8, 16, 32, 60, 60, 60]


def test_messages_already_here_go_out_while_waypoint_is_down():
    client, clock, adapter, d = setup(RETRY, DELIVERED)
    client.batches = [[msg()], Unavailable()]
    rounds = iter(range(10))

    def sleep(s):
        clock.t += s

    round_(d)
    clock.t += 5
    d.run(stop=lambda: next(rounds) >= 1, sleep=sleep)
    assert adapter.seen == ["D-1", "D-1"] and client.acks == [("D-1", {"result": "delivered"})]


def test_a_refused_fetch_is_logged_and_tried_again_after_a_minute(caplog):
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [ApiFailure(401, "unauthorized", "no such token"), [msg()]]
    sleeps = []
    rounds = iter(range(10))
    d.run(stop=lambda: next(rounds) >= 2, sleep=sleeps.append)
    assert sleeps == [60] and "Waypoint refused the fetch: unauthorized" in caplog.text
    assert client.acks == [("D-1", {"result": "delivered"})]


@pytest.mark.parametrize("code, logged", [("not_found", False), ("forbidden", True)])
def test_a_refused_confirmation_is_dropped_and_the_next_one_still_goes(caplog, code, logged):
    """Asking again would be refused again. A message Waypoint no longer has is nothing to report."""
    client, clock, adapter, d = setup(DELIVERED)
    real = client.request

    def request(method, path, body=None, query=None, timeout=None):
        if path == "/v1/deliveries/D-1/ack":
            raise ApiFailure(404 if code == "not_found" else 403, code, "refused")
        return real(method, path, body, query, timeout)

    client.request = request
    client.batches = [[msg(), msg("D-2")]]
    round_(d)
    assert client.acks == [("D-2", {"result": "delivered"})] and d.unconfirmed == {}
    assert ("confirming D-1 refused" in caplog.text) is logged


def test_only_the_latest_delivered_ids_are_remembered(monkeypatch):
    monkeypatch.setattr(deliver, "REMEMBER", 2)
    client, clock, adapter, d = setup(DELIVERED)
    client.batches = [[msg("D-1"), msg("D-2"), msg("D-3")], [msg("D-3", attempt=2)]]
    round_(d)
    assert list(d.done) == ["D-2", "D-3"]  # a deliverer that runs for months doesn't grow
    round_(d)
    assert adapter.seen == ["D-1", "D-2", "D-3"]


def test_short_polls_while_work_is_pending():
    waits = []

    class Recording(FakeClient):
        def request(self, method, path, body=None, query=None, timeout=None):
            if method == "GET":
                waits.append(query["wait"])
            return super().request(method, path, body, query, timeout)

    client, clock, adapter = Recording(), Clock(), Adapter(RETRY)
    d = Deliverer(client, {"agent-a": adapter}, clock=clock)
    client.batches = [[msg()]]
    rounds = iter(range(10))
    d.run(stop=lambda: next(rounds) >= 2, sleep=lambda s: None)
    assert waits == [60, 5]


# ---------------------------------------------------------------------- against a real server


def test_end_to_end(server, store, tokens, tracks, mk, who):
    store.route("agent-b", "host-1")
    base = server.base
    d = Deliverer(WaypointClient(base, tokens["host-1"]), {"agent-b": Adapter(DELIVERED)})
    a = mk("agent-a", "A")
    mk("agent-b", "B", waits_on=[{"item": a["id"]}])
    store.patch_item(who("agent-a"), a["id"], {"state": "done"})
    round_(d)
    row = store.conn.execute("SELECT recipient, kind, ack_result FROM messages").fetchone()
    assert tuple(row) == ("agent-b", "unblocked", "delivered")


def test_client_errors(server, tokens):
    c = WaypointClient(server.base, "not-a-token")
    with pytest.raises(ApiFailure) as e:
        c.request("GET", "/v1/items")
    assert e.value.code == "unauthorized" and "not-a-token" not in str(e.value)
    assert "not-a-token" not in repr(c)
    with pytest.raises(Unavailable) as e:
        WaypointClient("http://127.0.0.1:9", tokens["alice"], timeout=2).request("GET", "/v1/items")
    assert str(e.value) == "Waypoint unavailable"


@pytest.fixture
def busy():
    """A stand-in for waypointd while its database is busy: every request answers 503 or 500 with
    the contract's JSON error body, as waypointd's own handlers do."""
    import http.server
    import json
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        status = 503

        def _answer(self):
            if self.headers.get("Content-Length"):
                self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"error": {"code": "unavailable", "message": "try again shortly"}}).encode()
            self.send_response(Handler.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = _answer

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.handler = Handler
    srv.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("status", [503, 500])
def test_a_json_5xx_is_unavailable_not_a_refusal(busy, status):
    busy.handler.status = status
    with pytest.raises(Unavailable):
        WaypointClient(busy.base, "t0ken", timeout=5).request("GET", "/v1/items")


def test_an_ack_answered_503_is_kept_for_later(busy):
    d = Deliverer(WaypointClient(busy.base, "t0ken", timeout=5), {"agent-a": Adapter(DELIVERED)}, clock=Clock())
    d.unconfirmed["D-1"] = {"result": "delivered"}
    d.confirm()
    assert d.unconfirmed == {"D-1": {"result": "delivered"}}


def test_a_fetch_answered_503_backs_off_from_one_second(busy):
    d = Deliverer(WaypointClient(busy.base, "t0ken", timeout=5), {"agent-a": Adapter(DELIVERED)}, clock=Clock())
    slept = []

    def sleep(s):
        slept.append(s)

    d.run(stop=lambda: len(slept) >= 3, sleep=sleep)
    assert slept == [1, 2, 4]


# ---------------------------------------------------------------------- configuration


def test_example_config_loads(tmp_path, monkeypatch):
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    text = open(os.path.join(root, "deliver.example.toml"), encoding="utf-8").read()
    tok = tmp_path / "token"
    tok.write_text("t0ken\n")
    cfg = tmp_path / "deliver.toml"
    cfg.write_text(text.replace('"~/.config/waypoint/tokens/host-1.token"', f'"{tok}"'))
    assert str(tok) in cfg.read_text()
    client, adapters = deliver.load(str(cfg))
    assert sorted(adapters) == ["agent-a", "alice", "ops-bot"]
    assert client.base == "http://127.0.0.1:7130"


@pytest.mark.parametrize("body,err", [
    ('[recipient.a]\nadapter = "carrier-pigeon"\n', "adapter must be"),
    ('[recipient.a]\nadapter = "tmux"\n', "missing target"),
    ('[recipient.a]\nadapter = "push"\nurl = "file:///etc/passwd"\n', "url: an http(s) URL with a host"),
    ('[recipient.a]\nadapter = "push"\nurl = "ntfy.sh/topic"\n', "url: an http(s) URL with a host"),
    ('[recipient.a]\nadapter = "push"\nurl = "https:///topic"\n', "url: an http(s) URL with a host"),
    ('[recipient.a]\nadapter = "webhook"\nurl = "https://e.org/a b"\n', "url: text without spaces"),
    ('[recipient.a]\nadapter = "webhook"\nurl = 3\n', "url: text without spaces"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = ""\n', "target: text without spaces"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = 3\n', "target: text without spaces"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = "1"\n', "target must name a session"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = "main"\nsocket = 7\n', "socket: text without control characters"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = "main.0"\n', "target: give session, session:window"),
    ('[recipient.a]\nadapter = "tmux"\ntarget = "main"\nprefix = 7\n', "prefix must be text"),
    ('[recipient.a]\nadapter = "push"\nurl = "https://push.example.org/t"\npriority = 5\n', "priority must be text"),
    ('[recipient]\na = "tmux"\n', "a [recipient.a] table"),
])
def test_bad_configs(tmp_path, body, err):
    tok = tmp_path / "token"
    tok.write_text("t0ken\n")
    cfg = tmp_path / "d.toml"
    cfg.write_text(f'[waypoint]\ntoken_file = "{tok}"\n{body}')
    with pytest.raises(deliver.ConfigError, match=re.escape(err)):
        deliver.load(str(cfg))


def test_paths_with_spaces_are_fine(tmp_path):
    d = tmp_path / "my dir"
    d.mkdir()
    tok = d / "token"
    tok.write_text("t0ken\n")
    cfg = tmp_path / "d.toml"
    cfg.write_text(f'[waypoint]\ntoken_file = "{tok}"\n[recipient.a]\nadapter = "tmux"\ntarget = "main"\n'
                   f'socket = "{d / "sock"}"\n')
    client, adapters = deliver.load(str(cfg))
    assert adapters["a"].socket == str(d / "sock")


@pytest.mark.parametrize("waypoint,err", [
    ('url = "127.0.0.1:7130"\n', "waypoint.url: an http(s) URL with a host"),
    ('url = 7130\n', "waypoint.url: text without spaces"),
])
def test_bad_waypoint_settings(tmp_path, waypoint, err):
    tok = tmp_path / "token"
    tok.write_text("t0ken\n")
    cfg = tmp_path / "d.toml"
    cfg.write_text(f'[waypoint]\ntoken_file = "{tok}"\n{waypoint}')
    with pytest.raises(deliver.ConfigError, match=re.escape(err)):
        deliver.load(str(cfg))


def test_main_reports_config_errors(tmp_path, capsys):
    cfg = tmp_path / "d.toml"
    cfg.write_text("[waypoint]\n")
    assert deliver.main(["--config", str(cfg)]) == 2
    assert "token_file is required" in capsys.readouterr().err


def test_main_delivers_for_the_configured_recipients(tmp_path, monkeypatch):
    tok = tmp_path / "token"
    tok.write_text("t0ken\n")
    tok.chmod(0o600)
    cfg = tmp_path / "d.toml"
    cfg.write_text(f'[waypoint]\nurl = "http://127.0.0.1:9"\ntoken_file = "{tok}"\n'
                   '[recipient.agent-a]\nadapter = "tmux"\ntarget = "main"\n')
    ran = []
    monkeypatch.setattr(Deliverer, "run", lambda self: ran.append(self))
    assert deliver.main(["--config", str(cfg)]) == 0
    [d] = ran
    assert d.client.base == "http://127.0.0.1:9" and list(d.adapters) == ["agent-a"]


def test_a_busy_recipient_is_waited_for_hours_not_minutes():
    from waypoint.adapters import BUSY
    client, clock, adapter, d = setup(BUSY)
    client.batches = [[msg()]]
    round_(d)
    clock.t += 3 * 3600
    round_(d)
    assert client.acks == []  # still waiting after 3 hours: the session is working
    adapter.results = [DELIVERED]
    clock.t += 5
    round_(d)
    assert client.acks == [("D-1", {"result": "delivered"})]


def test_busy_for_four_hours_is_reported():
    from waypoint.adapters import BUSY
    client, clock, adapter, d = setup(BUSY)
    client.batches = [[msg()]]
    round_(d)
    clock.t += 4 * 3600
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "the recipient stayed busy for 4 hours"})]


def test_blocked_time_counts_from_when_blocking_began():
    """After a long turn, text left in the box (or someone starting to type) gets its own 30 minutes."""
    from waypoint.adapters import BUSY
    client, clock, adapter, d = setup(BUSY)
    client.batches = [[msg()]]
    round_(d)
    clock.t += 3600                     # an hour-long turn
    adapter.results = [RETRY]           # idle now, but something is in the box
    round_(d)
    assert client.acks == []
    clock.t += 29 * 60
    round_(d)
    assert client.acks == []
    clock.t += 60
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "no chance to deliver within 30 minutes"})]


def test_busy_again_resets_the_blocked_clock_but_not_the_4_hours():
    from waypoint.adapters import BUSY
    client, clock, adapter, d = setup(BUSY)
    client.batches = [[msg()]]
    round_(d)
    for _ in range(14):                 # 15-minute stretches, busy and blocked in turn
        clock.t += 15 * 60
        adapter.results = [RETRY if adapter.results[0] == BUSY else BUSY]
        round_(d)
    assert client.acks == []            # 3.5 hours, never blocked for 30 minutes at a stretch
    clock.t += 30 * 60
    round_(d)
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "the recipient stayed busy for 4 hours"})]


def test_after_a_clear_the_next_try_waits_a_minute():
    from waypoint.adapters import CLEARED
    client, clock, adapter, d = setup(CLEARED)
    client.batches = [[msg()]]
    round_(d)
    assert adapter.seen == ["D-1"]
    clock.t += 59
    round_(d)
    assert adapter.seen == ["D-1"]  # not retyped every few seconds
    clock.t += 1
    round_(d)
    assert adapter.seen == ["D-1", "D-1"]


def test_clears_count_as_blocked_for_the_30_minutes():
    from waypoint.adapters import CLEARED
    client, clock, adapter, d = setup(CLEARED)
    client.batches = [[msg()]]
    for _ in range(31):
        round_(d)
        clock.t += 60
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "no chance to deliver within 30 minutes"})]


def test_settling_tells_the_adapter():
    from waypoint.adapters import CLEARED
    client, clock, adapter, d = setup(CLEARED, DELIVERED)
    settled = []
    adapter.settled = settled.append
    client.batches = [[msg()]]
    round_(d)
    clock.t += 60
    round_(d)
    assert settled == ["D-1"] and client.acks == [("D-1", {"result": "delivered"})]


def test_every_round_lets_adapters_tidy_and_a_failing_tidy_is_logged(caplog):
    client, clock, adapter, d = setup(DELIVERED)
    calls = []

    def tidy():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("pane text that must not be logged")

    adapter.tidy = tidy
    round_(d)  # no message: tidy runs anyway
    client.batches.append([msg()])
    round_(d)  # tidy fails, the message still goes
    assert calls == [1, 1] and client.acks == [("D-1", {"result": "delivered"})]
    assert "adapter tidy failed for agent-a: RuntimeError" in caplog.text
    assert "must not be logged" not in caplog.text


def test_a_pending_message_is_looked_at_again_and_not_confirmed_until_settled():
    from waypoint.adapters import PENDING
    client, clock, adapter, d = setup(PENDING, PENDING, DELIVERED)
    client.batches = [[msg()]]
    round_(d)
    assert client.acks == []
    clock.t += 4
    round_(d)
    assert adapter.seen == ["D-1"]  # looked at every few seconds, not in a tight loop
    clock.t += 1
    round_(d)
    clock.t += 5
    round_(d)
    assert adapter.seen == ["D-1", "D-1", "D-1"] and client.acks == [("D-1", {"result": "delivered"})]



class RehandingClient(FakeClient):
    """Like the server: a message handed out and not confirmed comes again after each lease,
    until it is withdrawn."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.held = {}  # id -> (delivery, handed out at)
        self.withdrawn = set()

    def request(self, method, path, body=None, query=None, timeout=None):
        if method == "GET":
            got = super().request(method, path, body, query, timeout)
            now = self.clock.t
            out = list(got["deliveries"])
            for d in out:
                self.held[d["id"]] = (d, now)
            for did, (d, at) in list(self.held.items()):
                if did in self.withdrawn or any(x["id"] == did for x in out):
                    continue
                if now - at >= 120:
                    self.held[did] = (d, now)
                    out.append(dict(d, attempt=d["attempt"] + 1))
            return {"deliveries": out, "lease_seconds": 120}
        result = super().request(method, path, body, query, timeout)
        self.held.pop(path.split("/")[3], None)
        return result


def test_a_withdrawn_message_is_dropped_not_typed():
    from waypoint.adapters import BUSY
    clock, adapter = Clock(), Adapter(BUSY)
    client = RehandingClient(clock)
    d = Deliverer(client, {"agent-a": adapter}, clock=clock, track_withdrawn=True)
    client.batches = [[msg()]]
    for _ in range(10):  # busy for a while: the server keeps handing it out, it stays
        round_(d)
        clock.t += 30
    assert "D-1" in d.pending
    client.withdrawn.add("D-1")  # its item was closed
    for _ in range(12):
        round_(d)
        clock.t += 30
    assert "D-1" not in d.pending and client.acks == []
    adapter.results = [DELIVERED]
    tries = len(adapter.seen)
    round_(d)
    assert len(adapter.seen) == tries  # never typed after all


def test_a_held_message_is_kept_while_the_server_still_hands_it_out():
    from waypoint.adapters import BUSY
    clock, adapter = Clock(), Adapter(BUSY)
    client = RehandingClient(clock)
    d = Deliverer(client, {"agent-a": adapter}, clock=clock, track_withdrawn=True)
    client.batches = [[msg()]]
    for _ in range(40):  # 20 minutes busy, handed out again every lease
        round_(d)
        clock.t += 30
    assert "D-1" in d.pending
    adapter.results = [DELIVERED]
    round_(d)
    assert client.acks == [("D-1", {"result": "delivered"})]


def test_after_the_machine_slept_the_waiting_times_start_over():
    clock, adapter = Clock(), Adapter(RETRY)
    mono = [0.0]
    client = FakeClient()
    d = Deliverer(client, {"agent-a": adapter}, clock=clock, monotonic=lambda: mono[0])
    client.batches = [[msg()]]
    round_(d)
    clock.t += 3600  # an hour asleep: the wall clock moved, the monotonic one didn't
    round_(d)        # the network isn't up yet: one RETRY
    assert client.acks == []
    for _ in range(29):
        clock.t += 60
        mono[0] += 60
        round_(d)
    assert client.acks == []
    clock.t += 61
    mono[0] += 61
    round_(d)
    assert client.acks[0][1]["detail"] == "no chance to deliver within 30 minutes"



def test_a_withdrawn_message_whose_line_is_being_checked_is_not_dropped():
    from waypoint.adapters import PENDING
    clock, adapter = Clock(), Adapter(PENDING)
    client = RehandingClient(clock)
    d = Deliverer(client, {"agent-a": adapter}, clock=clock, track_withdrawn=True)
    client.batches = [[msg()]]
    round_(d)
    client.withdrawn.add("D-1")
    for _ in range(20):  # 10 minutes: the line is still being checked
        clock.t += 30
        round_(d)
    assert "D-1" in d.pending  # the adapter finishes with its line first
    adapter.results = [DELIVERED]
    clock.t += 30
    round_(d)
    assert "D-1" not in d.pending and client.acks == [("D-1", {"result": "delivered"})]
    assert d._polls_since == {}


def test_withdrawal_bookkeeping_is_dropped_with_the_message():
    from waypoint.adapters import BUSY
    clock, adapter = Clock(), Adapter(BUSY)
    client = FakeClient()
    d = Deliverer(client, {"agent-a": adapter}, clock=clock, track_withdrawn=True)
    client.batches = [[msg()]]
    round_(d)
    clock.t += 30
    round_(d)
    assert "D-1" in d._polls_since
    adapter.results = [DELIVERED]
    clock.t += 30
    round_(d)
    assert client.acks and d._polls_since == {}


def test_a_confirmation_refused_for_now_is_kept_with_its_detail():
    from waypoint.client import ApiFailure
    client, clock, adapter, d = setup(Undeliverable("recipient session not running"))
    client.batches = [[msg()]]
    real = client.request
    refusals = [ApiFailure(401, "unauthorized", "a valid token is needed")]

    def request(method, path, body=None, query=None, timeout=None):
        if method == "POST" and refusals:
            raise refusals.pop()
        return real(method, path, body, query, timeout)

    client.request = request
    round_(d)  # refused: kept
    assert client.acks == [] and "D-1" in d.unconfirmed
    round_(d)  # accepted now, with its detail
    assert client.acks == [("D-1", {"result": "undeliverable", "detail": "recipient session not running"})]


def test_a_repeat_after_a_lost_confirmation_keeps_the_detail():
    client, clock, adapter, d = setup(Undeliverable("recipient session not running"))
    client.batches = [[msg()]]
    round_(d)
    client.batches = [[msg(attempt=2)]]  # the confirmation got lost: it comes again
    round_(d)
    assert client.acks[-1] == ("D-1", {"result": "undeliverable", "detail": "recipient session not running"})
