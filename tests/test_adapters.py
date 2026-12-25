"""The deliverer's adapters: tmux (empty input box only), push (summary only), webhook."""

from __future__ import annotations

import json
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from waypoint import adapters
from waypoint.adapters import (_ANSI, _RULE, DELIVERED, PENDING, RETRY, PushAdapter, TmuxAdapter, Undeliverable, WebhookAdapter,
                               input_box, input_is_empty, one_line)

GREY = "\x1b[38;5;245m"
DIMGREY = "\x1b[38;5;241m"
RESET = "\x1b[39m"
RULE = GREY + "─" * 100 + RESET


def pane(*box: str, above: str = "Tip: run the tests before you push") -> str:
    """A made-up screen in the shape of a Claude Code pane: output, a tip, the input box between two
    rules, and the footer."""
    return "\n".join([
        "● Done. The tests pass.",
        "",
        f"{DIMGREY}  ⎿  {above}{RESET}",
        RULE,
        *box,
        RULE,
        f"{RESET}  {DIMGREY}Model · ctx 12%{RESET}",
        "  \x1b[38;5;131m⏵⏵ accept edits on\x1b[38;5;241m (shift+tab to cycle)\x1b[39m",
    ])


EMPTY = pane(f"{DIMGREY}❯ {RESET}")
SUGGESTION = pane("\x1b[39m❯ \x1b[2mrun the migration tests next\x1b[0m")
SUGGESTION_22 = pane("❯ \x1b[2mcommit and push\x1b[22m")
TYPED = pane("\x1b[39m❯ please look at the failing test")
TYPED_THEN_SUGGESTION = pane("❯ fix\x1b[2m the failing test\x1b[0m")
TYPED_TWO_LINES = pane("❯ first line", "  second line")
MENU = pane("❯ 1. Yes", "  2. No, and tell Claude what to do differently")
NO_BOX = "Select login method:\n❯ 1. Account\n  2. API key\n"
ONE_RULE = "output\n" + RULE + "\n❯ \n"
# Claude Code 2.1.348 on: a suggestion (or the "Try …" placeholder) in grey 240 up to the default
# colour; typed text and "[Pasted text #1]" without colour
SUGGESTION_GREY = pane("\x1b[39m❯ \x1b[38;5;240mgo ahead with the next step\x1b[39m")
PLACEHOLDER_GREY = pane("\x1b[39m❯ \x1b[38;5;240mTry \"write a test for…\"\x1b[39m")
TYPED_GREY_ERA = pane("\x1b[39m❯ typed words here")
TYPED_THEN_GREY = pane("\x1b[39m❯ go\x1b[38;5;240m ahead with the next step\x1b[39m")
# a grey run that tmux ends with ESC[0m, or that switches straight to another colour, is not a
# suggestion up to a later ESC[39m: the typed words in between stay
GREY_THEN_RESET_TYPED = pane("❯ \x1b[38;5;240ma\x1b[1mb\x1b[0m typed \x1b[38;5;240mc\x1b[39m")
GREY_THEN_COLOUR_TYPED = pane("❯ \x1b[38;5;240ma\x1b[38;5;245mtyped\x1b[39m")
# the prompt sign in grey 241 (some panes): typed text after it is still typed text
TYPED_AFTER_241 = pane("\x1b[38;5;241m❯ please look at the failing test\x1b[39m")


@pytest.mark.parametrize("screen", [EMPTY, SUGGESTION, SUGGESTION_22, SUGGESTION_GREY, PLACEHOLDER_GREY])
def test_empty_input_box(screen):
    assert input_is_empty(screen)


@pytest.mark.parametrize("screen", [TYPED, TYPED_THEN_SUGGESTION, TYPED_TWO_LINES, MENU, NO_BOX, ONE_RULE, "",
                                    TYPED_GREY_ERA, TYPED_THEN_GREY, TYPED_AFTER_241, GREY_THEN_RESET_TYPED,
                                    GREY_THEN_COLOUR_TYPED])
def test_not_empty_or_no_box(screen):
    assert not input_is_empty(screen)


def test_one_line_removes_control_characters():
    assert one_line("a\nb\r\nc\td\x1b[31m red\x03 \x7f\x9b x") == "a b c d [31m red x"
    assert one_line("x" * 3000) == "x" * 2000


def with_box(screen: str, text: str) -> str:
    """The screen with `text` in its input box (what Claude Code shows once it has read typed text)."""
    lines = screen.splitlines()
    rules = [i for i, line in enumerate(lines) if _RULE.match(_ANSI.sub("", line))]
    top, bottom = rules[-2], rules[-1]
    return "\n".join(lines[:top + 1] + [f"❯\u00a0{text}"] + lines[bottom:])


class FakeTmux:
    """Records tmux calls and answers capture-pane from a list of screens, and pane_in_mode from
    a list of modes.

    Between typing and Enter, the box of the current screen shows the typed text (if `echo` and the
    box is empty), and the list of screens isn't advanced: the screens are what the pane shows before
    typing and after each Enter."""

    def __init__(self, screens, fail=(), modes=("0",), echo=True, shows=None, late=0, codes=None):
        self.screens = list(screens)
        self.modes = list(modes)
        self.calls = []
        self.fail = set(fail)
        self.codes = dict(codes or {})
        self.echo = echo
        self.shows = shows  # what the box shows for the typed text, if not the text itself
        self.late = late  # looks before the typed text shows
        self.typed = None  # typed, no Enter yet
        self.last = None

    def __call__(self, args):
        self.calls.append(args)
        verb = args[3] if args[1] in ("-L", "-S") else args[1]
        if verb in self.codes:
            code = self.codes[verb]
            if code != 0:
                return code, ""
        if verb in self.fail:
            return 1, ""
        if verb == "capture-pane":
            if self.typed is not None:
                screen = self.last or self.screens[0]
                if self.late:
                    self.late -= 1
                    return 0, screen
                shown = self.typed if self.shows is None else self.shows
                return 0, with_box(screen, shown) if self.echo and input_is_empty(screen) else screen
            self.last = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            return 0, self.last
        if verb == "display-message":
            m = self.modes.pop(0) if len(self.modes) > 1 else self.modes[0]
            return 0, (m + "\n") if m else ""
        if verb == "send-keys":
            self.typed = args[-1] if "-l" in args else None
        return 0, ""

    def sent(self):
        return [a for a in self.calls if "send-keys" in a]


DELIVERY = {"id": "D-7", "recipient": "agent-a", "kind": "wake", "text": "Reminder: W-1 (soak)\nnext line",
            "summary": "Check the soak (agent-a)"}


def test_tmux_types_into_an_empty_box():
    fake = FakeTmux([SUGGESTION])
    adapter = TmuxAdapter("main", socket="agents-test", run=fake)
    assert adapter.deliver(DELIVERY) == DELIVERED
    assert fake.calls[0] == ["tmux", "-L", "agents-test", "display-message", "-p", "-t", "=main:", "#{pane_in_mode}"]
    assert fake.calls[1] == ["tmux", "-L", "agents-test", "capture-pane", "-p", "-e", "-t", "=main:"]
    assert fake.sent() == [
        ["tmux", "-L", "agents-test", "send-keys", "-t", "=main:", "-l", "--", "[waypoint] Reminder: W-1 (soak) next line"],
        ["tmux", "-L", "agents-test", "send-keys", "-t", "=main:", "Enter"],
    ]


@pytest.mark.parametrize("screens", [[TYPED], [MENU], [NO_BOX], [EMPTY, TYPED]])
def test_tmux_never_types_over_someone(screens):
    fake = FakeTmux(screens)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == RETRY
    assert fake.sent() == []


@pytest.mark.parametrize("modes", [["1"], ["0", "1"], [""]])
def test_tmux_never_types_into_a_mode(modes):
    """Copy mode (or any mode), also when it starts between the two looks."""
    fake = FakeTmux([EMPTY], modes=modes)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == RETRY
    assert fake.sent() == []


def test_tmux_trailing_semicolon_is_kept():
    fake = FakeTmux([EMPTY])
    TmuxAdapter("main", run=fake).deliver(dict(DELIVERY, text="run it;"))
    assert fake.sent()[0][-1] == "[waypoint] run it; "


def test_tmux_socket_path_uses_s():
    fake = FakeTmux([EMPTY])
    TmuxAdapter("main", socket="/run/agents/tmux.sock", run=fake).deliver(DELIVERY)
    assert fake.calls[0][:3] == ["tmux", "-S", "/run/agents/tmux.sock"]


def test_tmux_missing_pane_or_server_is_retried():
    fake = FakeTmux([EMPTY], fail={"capture-pane"})
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == RETRY
    assert fake.sent() == []
    missing = TmuxAdapter("main", tmux="/nonexistent/tmux")
    assert missing.deliver(DELIVERY) == RETRY


def test_a_tmux_that_hangs_is_retried(tmp_path):
    hangs = tmp_path / "tmux"
    hangs.write_text("#!/bin/sh\nexec sleep 60\n")
    hangs.chmod(0o700)
    started = time.monotonic()
    assert TmuxAdapter("main", tmux=str(hangs), timeout=0.2).deliver(DELIVERY) == RETRY
    assert time.monotonic() - started < 30  # given up on, not waited out


def test_tmux_typing_failing_is_retried_with_no_enter():
    """Nothing went into the pane, so nothing is remembered: the next try is a fresh one."""
    fake = FakeTmux([EMPTY], fail={"send-keys"})
    adapter = TmuxAdapter("main", run=fake)
    assert adapter.deliver(DELIVERY) == RETRY
    assert len(fake.sent()) == 1 and "Enter" not in fake.sent()[0]
    fake.fail = set()
    assert adapter.deliver(DELIVERY) == DELIVERED


def test_tmux_enter_failing_is_reported():
    fake = FakeTmux([EMPTY])
    real = fake.__call__

    def run(args):
        if args[-1] == "Enter":
            return 1, ""
        return real(args)

    result = TmuxAdapter("main", run=run).deliver(DELIVERY)
    assert isinstance(result, Undeliverable) and result.reason == "typed, but Enter failed"


# A pane that behaves like Claude Code's input box: it reads keys raw, redraws typed text inside the
# box (after a short delay, as a busy session would), and on Enter moves the line above the box.
FAKE_PANE = r"""
import os, sys, termios, time, tty
tty.setraw(0)
out, line = [], ""
def draw():
    rule = "\u2500" * 60
    box = line or "\x1b[2mtry the tests\x1b[0m"
    sys.stdout.write("\x1b[H\x1b[2J" + "".join(o + "\r\n" for o in ["output"] + out[-8:])
                     + rule + "\r\n\u276f\u00a0" + box + "\r\n" + rule + "\r\n")
    sys.stdout.flush()
draw()
while sys.argv[1:] and not os.path.exists(sys.argv[1]):  # a slow start: typed text waits, unread
    time.sleep(0.05)
while True:
    data = os.read(0, 4096).decode("utf-8", "replace")
    if not data:
        break
    time.sleep(0.2)
    for ch in data:
        if ch == "\r":
            out.append("\u276f " + line)
            line = ""
        elif ch == "\x15":
            line = ""
        elif ch >= " ":
            line += ch
    draw()
"""


@pytest.fixture
def real_pane(tmp_path, request):
    """A real tmux server on a socket file in tmp_path, with a pane that acts like Claude Code's
    input box (FAKE_PANE). With the parameter "slow", it reads nothing until tmp_path/"go" exists."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    sock = str(tmp_path / "tmux.sock")
    script = tmp_path / "fake_pane.py"
    script.write_text(FAKE_PANE, encoding="utf-8")
    slow = f" {shlex.quote(str(tmp_path / 'go'))}" if getattr(request, "param", "") == "slow" else ""
    subprocess.run(["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "120", "-y", "20",
                    f"{shlex.quote(sys.executable)} -I {shlex.quote(str(script))}{slow}"], check=True, timeout=10)
    adapter = TmuxAdapter("t", socket=sock, settle=0.3, watch=3)
    for _ in range(50):
        if "try the tests" in (adapter.capture() or ""):
            break
        time.sleep(0.1)
    yield adapter, sock
    subprocess.run(["tmux", "-S", sock, "kill-server"], timeout=10, capture_output=True)


def wait_for(adapter, text):
    for _ in range(50):
        cap = adapter.capture() or ""
        if text in cap:
            return cap
        time.sleep(0.1)
    return cap


def test_real_tmux_types_literally(real_pane):
    adapter, sock = real_pane
    assert input_is_empty(adapter.capture())
    msg = dict(DELIVERY, text="C-c ; kill-server $(echo no) `echo no` and;")
    assert adapter.deliver(msg) == DELIVERED
    cap = wait_for(adapter, "and;")
    assert "[waypoint] C-c ; kill-server $(echo no) `echo no` and;" in cap  # typed literally, ";" kept
    assert subprocess.run(["tmux", "-S", sock, "has-session", "-t", "t"], timeout=5).returncode == 0


def test_real_tmux_copy_mode_is_not_typed_into(real_pane):
    adapter, sock = real_pane
    subprocess.run(["tmux", "-S", sock, "copy-mode", "-t", "t"], check=True, timeout=5)
    assert input_is_empty(adapter.capture())  # the screen looks ready...
    assert adapter.deliver(DELIVERY) == RETRY  # ...but the keys would go to copy mode
    subprocess.run(["tmux", "-S", sock, "send-keys", "-t", "t", "-X", "cancel"], check=True, timeout=5)
    assert adapter.deliver(DELIVERY) == DELIVERED
    assert "[waypoint] Reminder: W-1 (soak) next line" in wait_for(adapter, "next line")


def test_a_pane_that_still_runs_its_start_script_keeps_the_message(tmp_path):
    """An agent's session may wait minutes before the agent itself starts (its turn after a boot, say). The
    message is kept all that time and nothing reaches the script; then it arrives, once."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    from waypoint.deliver import Deliverer
    sock, go = str(tmp_path / "tmux.sock"), tmp_path / "go"
    script = tmp_path / "fake_pane.py"
    script.write_text(FAKE_PANE, encoding="utf-8")
    start = (f"echo 'waiting for its turn'; while [ ! -e {shlex.quote(str(go))} ]; do sleep 0.1; done; "
             f"exec {shlex.quote(sys.executable)} -I {shlex.quote(str(script))}")
    subprocess.run(["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "120", "-y", "20", start],
                   check=True, timeout=10)

    class Client:
        acks = []

        def request(self, method, path, body=None, query=None, timeout=None):
            if method == "POST":
                self.acks.append(body)
                return {}
            return {"deliveries": [] if self.acks else [{**DELIVERY, "recipient": "agent-a"}]}

    try:
        now, client = [1000.0], Client()
        adapter = TmuxAdapter("t", socket=sock, settle=0.3, watch=3)
        before = wait_for(adapter, "its turn")
        d = Deliverer(client, {"agent-a": adapter}, clock=lambda: now[0])
        for _ in range(100):  # 500 s
            d.poll(0)
            d.work()
            now[0] += 5
        assert len(d.pending) == 1 and client.acks == []
        assert adapter.capture() == before
        go.touch()
        wait_for(adapter, "try the tests")
        for _ in range(20):
            d.poll(0)
            d.work()
            now[0] += 5
            if client.acks:
                break
        assert client.acks == [{"result": "delivered"}]
        cap = wait_for(adapter, "[waypoint] ")
        assert cap.count("[waypoint] ") == 1
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-server"], timeout=10, capture_output=True)


def test_real_tmux_missing_session_on_running_server(tmp_path):
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    sock = str(tmp_path / "tmux.sock")
    subprocess.run(["tmux", "-S", sock, "-f", "/dev/null", "new-session", "-d", "-s", "t", "sleep 600"],
                   check=True, timeout=10)
    try:
        now = [1000.0]
        adapter = TmuxAdapter("nosuch:0.0", socket=sock, clock=lambda: now[0])
        assert adapter.deliver(DELIVERY) == RETRY
        now[0] += TmuxAdapter.GONE
        got = adapter.deliver(DELIVERY)
        assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"
        cap = subprocess.run(["tmux", "-S", sock, "capture-pane", "-p", "-t", "t"],
                             capture_output=True, text=True, check=True, timeout=5).stdout
        assert cap.strip() == ""
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-server"], timeout=10, capture_output=True)


# ---------------------------------------------------------------------- HTTP adapters


class Target:
    """An HTTP endpoint on 127.0.0.1 that records requests and answers with a set status."""

    def __init__(self):
        self.requests = []
        self.status = 200
        target = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                target.requests.append((dict(self.headers), body))
                self.send_response(target.status)
                if 300 <= target.status < 400:
                    self.send_header("Location", "/final")
                self.end_headers()

            def do_GET(self):  # where a redirect would lead: answers 200 to anything
                target.requests.append(({"method": "GET"}, b""))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def target():
    t = Target()
    yield t
    t.close()


def test_push_sends_the_summary_only(target):
    adapter = PushAdapter(target.url, title="Waypoint", priority="high")
    assert adapter.deliver(DELIVERY) == DELIVERED
    headers, body = target.requests[0]
    assert body.decode() == "Check the soak (agent-a)"
    assert headers["Title"] == "Waypoint" and headers["Priority"] == "high"
    assert b"Reminder" not in body


def test_webhook_sends_the_delivery(target):
    assert WebhookAdapter(target.url).deliver(DELIVERY) == DELIVERED
    headers, body = target.requests[0]
    assert json.loads(body) == {"delivery": DELIVERY}
    assert headers["Content-Type"] == "application/json"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("adapter", [PushAdapter, WebhookAdapter])
def test_a_redirect_is_undeliverable_not_delivered(target, status, adapter):
    # following it would turn the POST into a GET without the message and count a 200 as delivered
    target.status = status
    got = adapter(target.url).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason.startswith(f"the endpoint redirects (HTTP {status})")
    assert len(target.requests) == 1  # never followed


@pytest.mark.parametrize("status,result", [(500, RETRY), (503, RETRY), (429, RETRY), (404, "undeliverable")])
def test_http_failures(target, status, result):
    target.status = status
    got = WebhookAdapter(target.url).deliver(DELIVERY)
    if result == "undeliverable":
        assert isinstance(got, Undeliverable) and got.reason == "the endpoint refused it (HTTP 404)"
        assert target.url not in got.reason
    else:
        assert got == result


def test_unreachable_endpoint_is_retried():
    t = Target()
    url = t.url
    t.close()
    assert PushAdapter(url, timeout=2).deliver(DELIVERY) == RETRY


class Drip:
    """An endpoint that sends FIRST at once and then one byte of a header every 0.1 s, for ever."""

    def __init__(self, first: bytes, tls: ssl.SSLContext | None = None):
        self.first, self.tls, self.stop = first, tls, threading.Event()
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        try:
            conn, _ = self.sock.accept()
            with conn:
                if self.tls:
                    conn = self.tls.wrap_socket(conn, server_side=True)
                conn.recv(65536)
                conn.sendall(self.first)
                while not self.stop.wait(0.1):
                    conn.sendall(b"x")
        except OSError:
            pass  # the adapter hung up

    def close(self):
        self.stop.set()
        self.sock.close()
        self.thread.join(5)
        assert not self.thread.is_alive()


@pytest.fixture
def drip():
    made = []

    def make(first, tls=None):
        made.append(Drip(first, tls))
        return made[-1]

    yield make
    for d in made:
        d.close()


@pytest.mark.parametrize("first,result", [(b"", RETRY), (b"HTTP/1.1 503 Busy\r\nX-Slow: ", RETRY),
                                          (b"HTTP/1.1 200 OK\r\nX-Slow: ", DELIVERED)])
def test_a_dripping_endpoint_is_cut_off(drip, first, result):
    # every read gets something within the timeout; a status that did arrive counts
    d = drip(first)
    t0 = time.monotonic()
    assert WebhookAdapter(f"http://127.0.0.1:{d.port}/hook", timeout=0.5).deliver(DELIVERY) == result
    assert 1.4 < time.monotonic() - t0 < 5
    d.thread.join(5)
    assert not d.thread.is_alive()  # the endpoint saw the connection end


def test_a_dripping_tls_endpoint_is_cut_off(drip, tmp_path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl to make a certificate")
    crt, key = tmp_path / "s.pem", tmp_path / "s.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True, timeout=30)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    trusting = urllib.request.build_opener(adapters._NoRedirect, adapters._HTTPHandler, adapters._HTTPSHandler(
        context=ssl.create_default_context(cafile=str(crt))))
    url = "https://localhost:{}/hook"
    # the certificate is still checked
    assert WebhookAdapter(url.format(drip(b"HTTP/1.1 200 OK\r\n\r\n", ctx).port), timeout=2).deliver(DELIVERY) == RETRY
    monkeypatch.setattr(adapters, "_POST_OPENER", trusting)
    assert WebhookAdapter(url.format(drip(b"HTTP/1.1 200 OK\r\n\r\n", ctx).port)).deliver(DELIVERY) == DELIVERED
    for first, result in ((b"", RETRY), (b"HTTP/1.1 503 Busy\r\nX-Slow: ", RETRY),
                          (b"HTTP/1.1 200 OK\r\nX-Slow: ", DELIVERED)):  # delivered once, not sent again
        t0 = time.monotonic()
        assert WebhookAdapter(url.format(drip(first, ctx).port), timeout=0.5).deliver(DELIVERY) == result
        assert 1.4 < time.monotonic() - t0 < 5
    got = WebhookAdapter(url.format(drip(b"HTTP/1.1 404 No\r\nX-Slow: ", ctx).port), timeout=0.5).deliver(DELIVERY)
    assert isinstance(got, Undeliverable)


def test_no_timer_is_left_after_a_post(target):
    before = threading.active_count()
    assert WebhookAdapter(target.url, timeout=60).deliver(DELIVERY) == DELIVERED
    t = Target()
    t.close()
    assert WebhookAdapter(t.url, timeout=60).deliver(DELIVERY) == RETRY
    deadline = time.monotonic() + 5
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert threading.active_count() <= before


# ---------------------------------------------------------------------- a session started with a name

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def named(prompt_line: str | None = None, busy: bool = True) -> str:
    """A real capture of a named, busy session (anonymised: only the box and what is around it), with
    its prompt line replaced if given, and the spinner line dropped for an idle one."""
    lines = (FIXTURES / "named-session-busy.cap").read_text(encoding="utf-8").splitlines()
    if prompt_line is not None:
        lines = [prompt_line if ANSI_FREE(line).startswith("❯") else line for line in lines]
    if not busy:
        lines = [line for line in lines if "Slithering" not in line]
    return "\n".join(lines) + "\n"


def ANSI_FREE(line: str) -> str:
    import re
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line)


def test_the_real_capture_has_a_label_in_its_top_rule():
    raw = (FIXTURES / "named-session-busy.cap").read_text(encoding="utf-8")
    assert "─ Session Name ─" in ANSI_FREE(raw)


@pytest.mark.parametrize("screen", [
    named(),                                                       # busy: spinner above the box
    named(busy=False),                                             # idle
    named("\x1b[38;5;241m❯\u00a0\x1b[2mcheck the soak\x1b[0m\x1b[39m"),  # a suggestion
])
def test_named_session_empty_box(screen):
    assert input_is_empty(screen)


@pytest.mark.parametrize("screen", [
    named("\x1b[39m❯\u00a0please look at the failing test"),       # typed text, busy
    named("❯\u00a0wait", busy=False),                             # typed text, idle
])
def test_named_session_typed_text(screen):
    assert input_box(screen) is not None
    assert not input_is_empty(screen)


def test_named_session_is_typed_into():
    fake = FakeTmux([named(busy=False)])
    assert TmuxAdapter("main", socket="agents-test", run=fake).deliver(DELIVERY) == DELIVERED
    assert fake.sent()[0][-1] == "[waypoint] Reminder: W-1 (soak) next line"


def grey_era(typed: str | None = None) -> str:
    """A real capture of an idle Claude Code 2.1.348 pane (anonymised) whose box shows a suggestion in
    grey 240, or, if given, `typed` (no colour) in its place."""
    raw = (FIXTURES / "grey-suggestion-2.1.348.cap").read_text(encoding="utf-8")
    if typed is not None:
        raw = raw.replace("\x1b[38;5;240mgo ahead with the next step\x1b[39m", typed)
    return raw


def test_the_grey_era_capture_shows_its_suggestion_in_grey_240():
    raw = grey_era()
    assert "\x1b[38;5;240mgo ahead with the next step\x1b[39m" in raw
    assert "\x1b[2m" not in raw


def test_grey_suggestion_is_an_empty_box():
    assert input_is_empty(grey_era())
    assert box_text(grey_era()) == ""
    assert not pane_busy(grey_era())


def test_grey_era_typed_text_is_not_empty():
    assert not input_is_empty(grey_era("go ahead"))
    assert box_text(grey_era("go ahead")) == "go ahead"
    assert box_text(grey_era("go\x1b[38;5;240m ahead with the next step\x1b[39m")) == "go"


def test_grey_suggestion_pane_is_typed_into():
    fake = FakeTmux([grey_era()])
    assert TmuxAdapter("main", socket="agents-test", run=fake).deliver(DELIVERY) == DELIVERED
    assert fake.sent()[0][-1] == "[waypoint] Reminder: W-1 (soak) next line"


def test_grey_era_typed_text_is_left_alone():
    fake = FakeTmux([grey_era("half a sentence")] * 3)
    result = TmuxAdapter("main", socket="agents-test", run=fake).deliver(DELIVERY)
    assert result != DELIVERED
    assert fake.sent() == []


@pytest.mark.parametrize("line", [
    "──────── Session Name ─",
    "  ──────────────── agent-a ──────  ",
    "─" * 40,
])
def test_rules(line):
    assert _RULE.match(line)


@pytest.mark.parametrize("line", [
    "──────── Section heading",              # dashes, then text: not a rule
    "──────── notes ─ and more text",
    "──────── " + "x" * 61 + " ─",           # a label longer than any session name
    "────────  ─",                           # no label text
    "─── short ─",                           # too few dashes in front
    "text ──────── text ─",
])
def test_not_rules(line):
    assert not _RULE.match(line)


def test_dashes_in_output_above_the_box_dont_confuse_it():
    screen = "──────── Results\n" + named(busy=False)
    assert input_is_empty(screen)
    only_one_rule = "──────── Results\n❯\u00a0\n" + RULE + "\n"
    assert input_box(only_one_rule) is None


# ---------------------------------------------------------------------- busy panes and lost Enters

from waypoint.adapters import BUSY, CLEARED, box_text, pane_busy, queued  # noqa: E402

ORANGE, SALMON = "\x1b[38;5;174m", "\x1b[38;5;216m"
TIP = f"{DIMGREY}  ⎿  Tip: Use /btw to ask a quick side question{RESET}"


def status_pane(status: str | None, box: str = f"{DIMGREY}❯ {RESET}", tip: bool = True) -> str:
    """A pane in Claude Code's layout with a status line above the input box (shapes as seen in real
    panes: a glyph, a verb, and while a turn runs "…" with the elapsed time)."""
    lines = ["● Done. The tests pass.", ""]
    if status is not None:
        lines.append(status)
        if tip:
            lines.append(TIP)
    lines += ["", RULE, box, RULE, f"{RESET}  {DIMGREY}Model · ctx 12%{RESET}"]
    return "\n".join(lines)


BUSY_STATUS = [
    f"{ORANGE}✢{RESET} {SALMON}Hyperspacing…{ORANGE} {DIMGREY}(51s · ↓{RESET} {DIMGREY}3.2k tokens){RESET}",
    f"{ORANGE}✻{RESET} {ORANGE}Smooshing… {DIMGREY}(3m 4s · ↓{RESET} {DIMGREY}3.4k tokens · thinking with high effort){RESET}",
    f"{ORANGE}·{RESET} {SALMON}Ebbing…{ORANGE} {DIMGREY}(10s · ↓{RESET} {DIMGREY}878 tokens){RESET}",
    f"{ORANGE}✶{RESET} {SALMON}Tinkering…{ORANGE} {DIMGREY}(1h 2m 11s · ↓{RESET} {DIMGREY}5.2k tokens){RESET}",
    "✳ Working… (esc to interrupt)",
    "✻ Compacting conversation… (1m 3s · ↓ 2.1k tokens)",
    "✶ Running the test suite… (2m 3s · ↓ 4.4k tokens)",
    "✶ Baking… (2h 12m 17s · ↓ 129.5k tokens)",  # a real capture, 23 Dec 2026
]
IDLE_STATUS = [
    f"{ORANGE}✻{RESET} {DIMGREY}Worked for 26s · done 1:06 PM{RESET}",
    "✻ Sautéed for 7m 35s · done 1:03 PM · 1 shell still running",
    None,
]


@pytest.mark.parametrize("status", BUSY_STATUS)
def test_busy_panes(status):
    for tip in (True, False):
        screen = status_pane(status, tip=tip)
        assert input_is_empty(screen) and pane_busy(screen)


@pytest.mark.parametrize("status", IDLE_STATUS)
def test_idle_panes(status):
    screen = status_pane(status)
    assert input_is_empty(screen) and not pane_busy(screen)


def test_the_real_named_capture_is_busy():
    assert pane_busy(named()) and not pane_busy(named(busy=False))


def test_older_output_with_dots_is_not_a_status_line():
    screen = "\n".join(["● Waiting… (this takes a while)", "", "● Done.", "", "", "",
                        status_pane(IDLE_STATUS[0])])
    assert not pane_busy(screen)


@pytest.mark.parametrize("screens", [[status_pane(BUSY_STATUS[0])],
                                     [status_pane(IDLE_STATUS[0]), status_pane(BUSY_STATUS[1])]])
def test_a_busy_session_is_not_typed_into(screens):
    fake = FakeTmux(screens)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == BUSY
    assert fake.sent() == []


def test_typed_into_an_idle_session():
    fake = FakeTmux([status_pane(IDLE_STATUS[1])])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == ["[waypoint] Reminder: W-1 (soak) next line", "Enter"]


TYPED_LINE = "[waypoint] Reminder: W-1 (soak) next line"
LOOKS = int(TmuxAdapter.DEFAULT_WATCH)  # looks per watch when the settle wait is 0 (as in tests)


def after_grace(adapter, got, delivery=None):
    """A line the adapter couldn't confirm is pending first; looked at again once GRACE is over,
    it is reported (or settled, if the pane shows evidence by then)."""
    assert got == PENDING
    end = adapter._clock() + TmuxAdapter.GRACE
    adapter._clock = lambda: end
    return adapter.deliver(delivery or DELIVERY)


def test_enter_that_didnt_take_is_sent_once_more():
    idle = status_pane(IDLE_STATUS[0])
    stuck = status_pane(IDLE_STATUS[0], box=f"❯ {TYPED_LINE}")
    fake = FakeTmux([idle, idle, *[stuck] * LOOKS, idle])  # still there after the whole watch
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter"]


def test_a_line_that_stays_in_the_box_is_reported_not_delivered():
    idle = status_pane(IDLE_STATUS[0])
    # Claude Code wraps a long input over several lines; it is still our line
    stuck = status_pane(IDLE_STATUS[0], box="❯ [waypoint] Reminder: W-1\n  (soak) next line")
    fake = FakeTmux([idle, idle, stuck, stuck])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    # never more than one extra Enter; the clear is tried once per box line and once more (the box
    # never changed), then nothing more is sent
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u", "C-u", "C-u"]


def test_a_clear_that_doesnt_empty_the_box_stops_there(caplog):
    idle = status_pane(IDLE_STATUS[0])
    stuck = stuck_box(TYPED_LINE)
    fake = FakeTmux([idle, idle, stuck])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u", "C-u"]
    assert "left alone" in caplog.text


def test_other_text_in_the_box_after_enter_is_no_sign_of_taken():
    """The box should be empty once the session took the line. Someone's text there instead is no
    evidence either way: reported, not called delivered, and nothing more is sent."""
    idle = status_pane(IDLE_STATUS[0])
    other = status_pane(IDLE_STATUS[0], box="❯ something else")
    fake = FakeTmux([idle, idle, other])
    adapter = TmuxAdapter("main", run=fake)
    got = after_grace(adapter, adapter.deliver(DELIVERY))
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_box_text():
    assert box_text(status_pane(None, box="❯ hello\n  world")) == "hello world"
    assert box_text(status_pane(None)) == ""
    assert box_text(NO_BOX) is None


def test_the_settle_wait_is_used():
    waits = []
    fake = FakeTmux([status_pane(IDLE_STATUS[0])])
    TmuxAdapter("main", run=fake, settle=1.0, sleep=waits.append).deliver(DELIVERY)
    assert waits == [1.0, 1.0]  # one look until the line shows, one after Enter


def test_busy_with_text_in_the_box_is_busy():
    """Text typed during a turn sits in the box until it ends: that is busy, not blocked."""
    screen = status_pane(BUSY_STATUS[0], box="❯\u00a0something typed while it works")
    fake = FakeTmux([screen])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == BUSY
    assert fake.sent() == []


def test_our_line_with_someone_elses_text_after_it_is_not_submitted():
    idle = status_pane(IDLE_STATUS[0])
    added = status_pane(IDLE_STATUS[0], box=f"❯\u00a0{TYPED_LINE} and more")
    fake = FakeTmux([idle, idle, added])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]  # no Enter on someone else's text


def test_our_line_is_recognised_however_it_wraps():
    idle = status_pane(IDLE_STATUS[0])
    wrapped = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder: W-1 (soak) ne\n  xt line")
    fake = FakeTmux([idle, idle, *[wrapped] * LOOKS, idle])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter"]



# ---------------------------------------------------------------------- lines left unsent

def stuck_box(line: str) -> str:
    return status_pane(IDLE_STATUS[0], box=f"❯\u00a0{line}")


def test_a_line_not_taken_after_two_enters_is_cleared_and_tried_again(caplog):
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, *[stuck_box(TYPED_LINE)] * (2 * LOOKS + 1), idle])
    adapter = TmuxAdapter("main", run=fake)
    assert adapter.deliver(DELIVERY) == CLEARED  # nothing left behind; typed again after a minute
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u"]
    assert "D-7's line wasn't taken; pressing Enter once more" in caplog.text
    assert "cleared D-7's line after two Enters; trying again in a minute" in caplog.text
    assert TYPED_LINE not in caplog.text  # the log names the case, not the text


def test_an_earlier_line_of_ours_is_never_cleared():
    """Only the attempt that typed a line may clear it: a line left by an earlier attempt, an earlier
    deliverer process or the Up arrow blocks the box like anyone's text."""
    idle = status_pane(IDLE_STATUS[0])
    adapter = TmuxAdapter("main", run=FakeTmux([idle]))
    assert adapter.deliver(DELIVERY) == DELIVERED
    fake = FakeTmux([stuck_box(TYPED_LINE)])  # its Enter was lost after all, or it was recalled
    adapter._run = fake
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="Reminder: W-2 (deploy)")) == RETRY
    assert adapter.deliver(DELIVERY) == RETRY  # its own message too: not typed again, not cleared
    assert fake.sent() == []


@pytest.mark.parametrize("box,mode", [
    ("please look at the failing test", "ref"),                                  # a person's text
    ("[waypoint] Reminder: W-1 (soak) next line and more", "full"),              # ours plus someone's
    ("[waypoint] wake-up for W-17 (reminder): read it with wp_get W-17 thanks", "ref"),
    ("[waypoint] wake-up for W-17 (reminder): read it with wp_get W-17", "full"),  # a full-mode adapter
                                                                                  # doesn't know it
    ("[waypoint] Reminder: W-1 (soak) next line", "full"),                       # not typed by this attempt
    ("[waypoint] wake-up for W-17 (reminder): read it with wp_get W-17", "ref"),   # a ref line, after a restart
])
def test_other_text_is_never_touched(box, mode):
    fake = FakeTmux([stuck_box(box)])
    assert TmuxAdapter("main", run=fake, message=mode).deliver(DELIVERY) == RETRY
    assert fake.sent() == []  # no Ctrl-U, nothing typed: delivery stays blocked


def test_a_busy_pane_with_our_line_is_left_alone():
    adapter = TmuxAdapter("main", run=FakeTmux([status_pane(IDLE_STATUS[0])]))
    adapter.deliver(DELIVERY)
    fake = FakeTmux([status_pane(BUSY_STATUS[0], box=f"❯\u00a0{TYPED_LINE}")])
    adapter._run = fake
    assert adapter.deliver(DELIVERY) == BUSY and fake.sent() == []



# ---------------------------------------------------------------------- after a clear

def test_repeats_for_one_message_are_logged_first_and_last(caplog):
    idle = status_pane(IDLE_STATUS[0])
    stuck = stuck_box(TYPED_LINE)
    adapter = TmuxAdapter("main", run=FakeTmux([idle]))
    for _ in range(3):
        adapter._run = FakeTmux([idle, idle, *[stuck] * (2 * LOOKS + 1), idle])
        assert adapter.deliver(DELIVERY) == CLEARED
    assert caplog.text.count("pressing Enter once more") == 1
    assert caplog.text.count("cleared D-7's line") == 1
    adapter.settled("D-7")
    assert "D-7's line wasn't taken 3 times in all" in caplog.text
    adapter.settled("D-7")  # nothing more to say
    assert caplog.text.count("times in all") == 1


@pytest.mark.parametrize("line", [
    "[waypoint] wake-up for W-12 (reminder): read it with wp_get W-99",   # the ids differ
    "[waypoint] wake-up for W-12 (reminder): read it with wp_get W-123",
])
def test_a_ref_line_must_name_one_item(line):
    fake = FakeTmux([stuck_box(line)])
    assert TmuxAdapter("main", run=fake, message="ref").deliver(DELIVERY) == RETRY
    assert fake.sent() == []


# ---------------------------------------------------------------------- a pane that redraws late, a busy one

QUEUED_LINE = (f"{DIMGREY}\x1b[48;5;255m❯ {TYPED_LINE}{RESET}\n"
               f"{DIMGREY}\x1b[49m  ⎿  Queued · ctrl+x ctrl+s to send now{RESET}")
# the box of a busy pane with a queued message (shape from a real pane): a dim hint only
QUEUED_HINT = f"{DIMGREY}❯\u00a0\x1b[2m{RESET}Press up to edit queued messages\x1b[0m"


def queued_pane(box: str = QUEUED_HINT) -> str:
    return "\n".join(["● Still working on it.", "", QUEUED_LINE, "", status_pane(BUSY_STATUS[0], box=box)])


def test_a_pane_that_redraws_late_is_waited_for(caplog):
    """The session took the line at once, but a loaded machine redrew the pane seconds later: one
    Enter, no "not taken", no clear (seen twice in one night)."""
    idle = status_pane(IDLE_STATUS[0])
    late = stuck_box(TYPED_LINE)
    fake = FakeTmux([idle, idle, late, late, late, idle])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert "wasn't taken" not in caplog.text


def test_a_turn_that_starts_after_enter_means_taken():
    """Idle when typed, busy after Enter with our line gone from the box: the turn is ours."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, status_pane(BUSY_STATUS[0], box="❯ something typed since")])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_a_turn_with_our_line_still_in_the_box_is_not_ours():
    """Claude Code draws the status line and the box in one frame: busy with our line still in the box
    means some other turn. Not delivered, and no second Enter into a busy pane."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE}")])
    adapter = TmuxAdapter("main", run=fake)
    got = after_grace(adapter, adapter.deliver(DELIVERY))
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_a_busy_pane_with_our_line_and_more_in_the_box_is_not_taken():
    """Busy with our line gone from the box means the turn is ours; busy with our line still there and
    someone's text after it does not: never delivered, and nothing more is sent."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE} and more")])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_a_queued_line_is_taken():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, queued_pane()])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert input_is_empty(queued_pane()) and pane_busy(queued_pane())


def test_queued_names_only_that_line():
    assert queued(queued_pane(), TYPED_LINE)
    assert queued(queued_pane(), TYPED_LINE.replace(" ", "  "))  # wrapped or not
    assert not queued(queued_pane(), "[waypoint] Reminder: W-2 (deploy)")
    assert not queued(status_pane(BUSY_STATUS[0]), TYPED_LINE)
    assert not queued(NO_BOX, TYPED_LINE)
    wrapped = queued_pane().replace(f"❯ {TYPED_LINE}", "❯ [waypoint] Reminder: W-1\n  (soak) next line")
    assert queued(wrapped, TYPED_LINE)


def test_a_queued_mark_without_a_line_above_it_is_not_ours():
    lines = [line for line in queued_pane().splitlines() if TYPED_LINE not in line]
    assert "Queued" in "\n".join(lines) and not queued("\n".join(lines), TYPED_LINE)


def test_two_rules_with_nothing_between_are_no_input_box():
    screen = "\n".join(["● Done.", RULE, RULE, "  footer"])
    assert input_box(screen) is None and not input_is_empty(screen)


def test_the_watch_looks_every_settle_for_the_watch_time():
    waits = []
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, stuck_box(TYPED_LINE)])
    TmuxAdapter("main", run=fake, settle=1.0, watch=8.0, sleep=waits.append).deliver(DELIVERY)
    # one look until the line shows, two whole watches, and a look after each C-u (one box line: two)
    assert waits == [1.0] * 19


@pytest.mark.parametrize("modes, keys", [
    (["0", "0", "1"], [TYPED_LINE]),                              # scrolled back while it showed
    (["0", "0", "0", "1"], [TYPED_LINE, "Enter"]),                # ...during the first watch
    (["0", "0", "0", "0", "1"], [TYPED_LINE, "Enter", "Enter"]),  # ...or during the second
])
def test_no_key_goes_into_a_mode_after_typing(modes, keys, caplog):
    """capture-pane shows the normal screen in copy mode, so the mode is asked again before the
    second Enter and before the C-u: an Enter there would end a person's copy mode."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, stuck_box(TYPED_LINE)], modes=modes)
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == keys  # no Enter and no C-u into the mode
    assert "the pane is in a mode; left alone" in caplog.text



# ---------------------------------------------------------------------- taken only on evidence

def test_a_line_that_never_shows_gets_no_enter_and_holds_the_pane(caplog):
    """Two lines were logged delivered while both sat unsent in an idle session's box, the second
    added after the first. The box hadn't shown them yet, so "the box doesn't start with our line"
    read as taken. Now: no Enter on a line the box never showed, report it, and type nothing more
    into that pane for a while."""
    now = [1000.0]
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle], echo=False)
    adapter = TmuxAdapter("main", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == PENDING
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]  # no Enter
    assert "D-7's line didn't show in the box" in caplog.text and TYPED_LINE not in caplog.text
    # the next message for that pane: the box still looks empty, but nothing is typed
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == RETRY
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]
    now[0] += TmuxAdapter.HOLD  # the line was lost after all: reported, and the pane is free again
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but it didn't show in the box"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]
    fake.echo, fake.typed = True, None
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == DELIVERED


def test_a_line_that_shows_late_is_waited_for_before_enter():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle], late=LOOKS - 1)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert sum(1 for a in fake.calls if "capture-pane" in a) == 2 + LOOKS + 1  # ready, shows, watch


def test_other_text_with_ours_before_enter_gets_no_enter():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle], shows=f"{TYPED_LINE} and more")
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]


@pytest.mark.parametrize("placeholder", ["[Pasted text #1]", "[Pasted text #12 +3 lines]"])
def test_a_long_line_shown_as_pasted_text_is_ours(placeholder):
    """Claude Code shows a long typed line as "[Pasted text #1]" (seen on 2.1.330 with a 2300-character
    line). That is our line, before and after Enter."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle], shows=placeholder)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    stuck = stuck_box(placeholder)
    fake = FakeTmux([idle, idle, *[stuck] * (2 * LOOKS + 1), idle], shows=placeholder)
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == CLEARED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u"]


def test_an_enter_that_became_a_line_break_gets_one_more():
    """An Enter that ends up in the box as a line break leaves our line and an empty line: still our
    line, so after the watch it gets the second Enter, not "taken"."""
    idle = status_pane(IDLE_STATUS[0])
    broken = status_pane(IDLE_STATUS[0], box=f"❯ {TYPED_LINE}\n  ")
    fake = FakeTmux([idle, idle, *[broken] * LOOKS, idle])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter"]


def test_a_pane_that_cant_be_read_after_enter_is_not_taken():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle])
    real = fake.__call__
    entered = []

    def run(args):
        if args[-1] == "Enter":
            entered.append(1)
        if entered and "capture-pane" in args:
            return 1, ""
        return real(args)

    adapter = TmuxAdapter("main", run=run)
    got = after_grace(adapter, adapter.deliver(DELIVERY))
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"


def test_one_line_leaves_out_invisible_characters():
    assert one_line("a​b⁠c﻿d‮e\U000e0041f g️ h‍ㅤi") == "abcdef g hi"
    assert one_line("wake-up for W-1   read it") == "wake-up for W-1 read it"


def test_a_line_with_invisible_characters_matches_the_box():
    """The box never shows invisible characters, so a typed line holding one could never be seen as
    ours; they are left out before typing."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle])
    assert TmuxAdapter("main", run=fake).deliver(dict(DELIVERY, text="Reminder:​ W-1")) == DELIVERED
    assert fake.sent()[0][-1] == "[waypoint] Reminder: W-1"


def test_one_line_is_composed_as_the_box_shows_it():
    """The box shows composed text: "e" + a combining accent typed as two characters would never
    match it, so the line is composed (NFC) before typing."""
    assert one_line("cafe\u0301 Ame\u0301lie Zu\u0308rich") == "caf\u00e9 Am\u00e9lie Z\u00fcrich"
    assert one_line("\u1112\u1161\u11ab") == "\ud55c"  # Hangul jamo -> one syllable


def test_a_decomposed_line_is_delivered():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle])  # the fake box shows what was typed, already composed
    assert TmuxAdapter("main", run=fake).deliver(dict(DELIVERY, text="Reminder: cafe\u0301")) == DELIVERED
    assert fake.sent()[0][-1] == "[waypoint] Reminder: caf\u00e9"


def test_a_box_that_shows_the_start_of_our_line_is_waited_for():
    """A box drawn part way shows only the start of our line: that is not other text."""
    idle = status_pane(IDLE_STATUS[0])
    part = with_box(idle, TYPED_LINE[:15])
    fake = FakeTmux([idle, idle, idle])
    real = fake.__call__
    looks = []

    def run(args):
        if "capture-pane" in args and fake.typed is not None:
            looks.append(1)
            if len(looks) <= 2:
                return 0, part
        return real(args)

    assert TmuxAdapter("main", run=run).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_a_box_that_never_shows_more_than_the_start_is_like_never_shown():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle], shows=TYPED_LINE[:15])
    adapter = TmuxAdapter("main", run=fake)
    got = after_grace(adapter, adapter.deliver(DELIVERY))
    assert isinstance(got, Undeliverable) and got.reason == "typed, but it didn't show in the box"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]


# ---------------------------------------------------------------------- clearing a wrapped line

def test_a_wrapped_line_is_cleared_one_screen_line_at_a_time():
    """Claude Code's C-u deletes back to the start of a screen line only: a line wrapped over three
    takes three (seen with a 300-character CJK line)."""
    idle = status_pane(IDLE_STATUS[0])
    three = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:\n  W-1 (soak)\n  next line")
    two = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:\n  W-1 (soak)")
    one = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:")
    fake = FakeTmux([idle, idle, *[three] * (2 * LOOKS), three, two, one, idle])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == CLEARED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u", "C-u", "C-u"]


def test_the_clear_stops_at_text_that_isnt_ours(caplog):
    idle = status_pane(IDLE_STATUS[0])
    three = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:\n  W-1 (soak)\n  next line")
    other = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder: please wait")
    fake = FakeTmux([idle, idle, *[three] * (2 * LOOKS), three, other])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u"]
    assert "left alone" in caplog.text


def test_the_clear_sends_no_key_into_a_mode():
    idle = status_pane(IDLE_STATUS[0])
    three = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:\n  W-1 (soak)\n  next line")
    two = status_pane(IDLE_STATUS[0], box="❯\u00a0[waypoint] Reminder:\n  W-1 (soak)")
    # modes: two looks before typing, before the first Enter, after each watch; then scrolled back
    fake = FakeTmux([idle, idle, *[three] * (2 * LOOKS), three, two], modes=["0"] * 5 + ["1"])
    got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter", "C-u"]


@pytest.mark.parametrize("broken", ["send-keys", "capture-pane"])
def test_the_clear_stops_when_tmux_fails(broken, caplog):
    """C-u can't be sent, or the pane can't be read after it: whether the box is empty isn't known,
    so it is not called cleared, and no more keys go there."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, stuck_box(TYPED_LINE)])
    keys = []

    def run(args):
        if "send-keys" in args:
            keys.append(args[-1])
        if "C-u" in keys and broken in args:
            return 1, ""
        return fake(args)

    got = TmuxAdapter("main", run=run).deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert keys == [TYPED_LINE, "Enter", "Enter", "C-u"] and "left alone" in caplog.text


def test_the_clear_sends_nothing_unless_the_box_holds_exactly_our_line(caplog):
    """Right before the first C-u the box is looked at once more: someone's text there (also after
    our line was taken late) is never cleared, not even by the first C-u."""
    idle = status_pane(IDLE_STATUS[0])
    stuck = stuck_box(TYPED_LINE)
    for before in (status_pane(IDLE_STATUS[0], box="❯ a person's question"),
                   status_pane(IDLE_STATUS[0], box=f"❯ {TYPED_LINE} and more"),
                   idle):
        fake = FakeTmux([idle, idle, *[stuck] * (2 * LOOKS), before])
        got = TmuxAdapter("main", run=fake).deliver(DELIVERY)
        assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
        assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "Enter"]  # no C-u


# ---------------------------------------------------------------------- a line that shows after it was reported

def unshown(now):
    """An adapter whose typing of DELIVERY's line never showed in the box, not even during the grace
    (reported, no Enter). `now` ends at the end of the grace, also the end of the hold."""
    adapter = TmuxAdapter("main", run=FakeTmux([status_pane(IDLE_STATUS[0])], echo=False), clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == PENDING
    now[0] += TmuxAdapter.GRACE
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but it didn't show in the box"
    return adapter


def test_a_line_that_shows_after_it_was_reported_is_cleared_and_the_next_message_goes(caplog):
    """After a reboot, a session starting under heavy load drew a typed line in its box minutes
    after the watch gave up. No Enter had gone with it, and ready() left it alone like
    anyone's text, so every later message to that pane, a critical one too, found the box full."""
    now = [1000.0]
    adapter = unshown(now)
    now[0] += 5 * 60  # it showed up late, and the next message comes
    late = stuck_box(TYPED_LINE)
    fake = FakeTmux([late, late, status_pane(IDLE_STATUS[0])])
    adapter._run = fake
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == RETRY  # typed next round
    assert [a[-1] for a in fake.sent()] == ["C-u"]
    assert "D-7's line showed in the box late, after it was reported; cleared" in caplog.text
    assert TYPED_LINE not in caplog.text
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == DELIVERED
    assert [a[-1] for a in fake.sent()] == ["C-u", "[waypoint] W-9 is due", "Enter"]


def test_tidy_clears_it_with_no_message_waiting():
    """The next message may come hours later: the deliverer calls
    tidy() every round, so the line goes as soon as it shows."""
    now = [1000.0]
    adapter = unshown(now)
    now[0] += 30
    late = stuck_box(TYPED_LINE)
    fake = FakeTmux([late, late, status_pane(IDLE_STATUS[0])])
    adapter._run = fake
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]
    adapter.tidy()  # forgotten once cleared: nothing more is looked at
    assert [a[-1] for a in fake.sent()] == ["C-u"] and len(fake.calls) == 5  # mode, look, look, C-u, look


def test_tidy_looks_at_nothing_without_a_remembered_line():
    fake = FakeTmux([stuck_box(TYPED_LINE)])
    adapter = TmuxAdapter("main", run=fake)
    assert adapter.deliver(DELIVERY) == RETRY  # an earlier line of ours, as before: left alone
    calls = len(fake.calls)
    adapter.tidy()
    assert len(fake.calls) == calls and fake.sent() == []


@pytest.mark.parametrize("screen,mode", [
    (status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE}"), "0"),  # a turn runs: it may be the session's
    (stuck_box(f"{TYPED_LINE} and more"), "0"),                       # someone added text
    (stuck_box("please look at the failing test"), "0"),               # someone's text
    (stuck_box(TYPED_LINE[:20]), "0"),                                 # only the start of it
    (stuck_box(TYPED_LINE), "1"),                                      # a mode: keys would go there
])
def test_only_exactly_our_late_line_in_an_idle_pane_is_cleared(screen, mode):
    now = [1000.0]
    adapter = unshown(now)
    now[0] += TmuxAdapter.HOLD
    fake = FakeTmux([screen], modes=(mode,))
    adapter._run = fake
    adapter.tidy()
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) in (RETRY, BUSY)
    assert fake.sent() == []


def test_after_the_late_window_it_is_left_alone_like_anyones_text():
    now = [1000.0]
    adapter = unshown(now)
    now[0] += TmuxAdapter.LATE
    fake = FakeTmux([stuck_box(TYPED_LINE)])
    adapter._run = fake
    adapter.tidy()
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == RETRY
    assert fake.sent() == []


def test_a_late_clear_that_stops_halfway_is_not_tried_again(caplog):
    now = [1000.0]
    adapter = unshown(now)
    now[0] += TmuxAdapter.HOLD
    late = stuck_box(TYPED_LINE)
    fake = FakeTmux([late, late, stuck_box("[waypoint] Reminder: someone typed")])
    adapter._run = fake
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]
    assert "D-7's line showed in the box late; tried to clear it, but the box isn't empty" in caplog.text
    fake.screens = [late]
    adapter.tidy()
    assert adapter.deliver(DELIVERY) == RETRY
    assert [a[-1] for a in fake.sent()] == ["C-u"]


# ---------------------------------------------------------------------- late lines that run together

SECOND = dict(DELIVERY, id="D-8", text="W-9 is due")
SECOND_LINE = "[waypoint] W-9 is due"
BOTH = TYPED_LINE + SECOND_LINE


def second_typed(now, shows=BOTH):
    """After unshown(): the box still looked empty when the hold ended, D-8's line was typed, and then
    the box showed `shows`: no Enter, reported."""
    adapter = unshown(now)
    adapter._run = FakeTmux([status_pane(IDLE_STATUS[0])], shows=shows)
    got = adapter.deliver(SECOND)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in adapter._run.sent()] == [SECOND_LINE]
    return adapter


def test_a_late_line_with_the_next_ones_is_cleared_and_the_pane_is_free(caplog):
    """The first line showed more than HOLD late, together with the next message's: the box held
    neither exactly, so nothing cleared it and the pane stayed blocked."""
    now = [1000.0]
    adapter = second_typed(now)
    both = stuck_box(BOTH)
    fake = adapter._run = FakeTmux([both, both, status_pane(IDLE_STATUS[0])])
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]
    assert "the lines of D-7, D-8 showed in the box late, after they were reported; cleared" in caplog.text
    assert "W-9" not in caplog.text and TYPED_LINE not in caplog.text
    calls = len(fake.calls)
    adapter.tidy()  # both forgotten: nothing more is looked at
    assert len(fake.calls) == calls
    assert adapter.deliver(dict(DELIVERY, id="D-9", text="W-5 is due")) == DELIVERED


def test_late_lines_together_are_cleared_when_the_next_message_comes():
    now = [1000.0]
    adapter = second_typed(now)
    both = stuck_box(BOTH)
    fake = adapter._run = FakeTmux([both, both, status_pane(IDLE_STATUS[0])])
    third = dict(DELIVERY, id="D-9", text="W-5 is due")
    assert adapter.deliver(third) == RETRY  # typed next round, on a fresh look
    assert adapter.deliver(third) == DELIVERED
    assert [a[-1] for a in fake.sent()] == ["C-u", "[waypoint] W-5 is due", "Enter"]


def test_wrapped_late_lines_are_cleared_one_screen_line_at_a_time():
    now = [1000.0]
    adapter = second_typed(now)
    two = stuck_box("[waypoint] Reminder: W-1 (soak)\n  next line[waypoint] W-9 is due")
    one = stuck_box("[waypoint] Reminder: W-1 (soak)")
    fake = adapter._run = FakeTmux([two, two, one, status_pane(IDLE_STATUS[0])])
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u", "C-u"]


def test_late_lines_that_show_one_after_the_other_are_each_cleared():
    """Only the first shows at first (other text for the second's watch), the second after the clear."""
    now = [1000.0]
    adapter = second_typed(now, shows=TYPED_LINE)
    first, second, empty = stuck_box(TYPED_LINE), stuck_box(SECOND_LINE), status_pane(IDLE_STATUS[0])
    fake = adapter._run = FakeTmux([first, first, empty, second, second, empty])
    adapter.tidy()
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u", "C-u"]


def test_late_lines_together_wait_for_the_pending_check():
    """The second line didn't show during its watch either: while it is pending, the box is its check's."""
    now = [1000.0]
    adapter = unshown(now)
    adapter._run = FakeTmux([status_pane(IDLE_STATUS[0])], echo=False)
    assert adapter.deliver(SECOND) == PENDING
    both = stuck_box(BOTH)
    fake = adapter._run = FakeTmux([both])
    adapter.tidy()
    assert adapter.deliver(SECOND) == PENDING and fake.sent() == []
    now[0] += TmuxAdapter.GRACE
    got = adapter.deliver(SECOND)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but it didn't show in the box"
    fake.screens = [both, both, status_pane(IDLE_STATUS[0])]
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]


def test_the_same_line_typed_twice_is_cleared_twice_over_but_no_more():
    """Two messages can have the same line, e.g. two "ref" sentences without an item."""
    now = [1000.0]
    adapter = unshown(now)
    adapter._run = FakeTmux([status_pane(IDLE_STATUS[0])], shows=TYPED_LINE * 2)
    assert isinstance(adapter.deliver(dict(DELIVERY, id="D-8")), Undeliverable)
    fake = adapter._run = FakeTmux([stuck_box(TYPED_LINE * 3)])
    adapter.tidy()
    assert fake.sent() == []  # typed twice, not three times: someone else's
    twice = stuck_box(TYPED_LINE * 2)
    fake.screens = [twice, twice, status_pane(IDLE_STATUS[0])]
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]


@pytest.mark.parametrize("screen,mode", [
    (stuck_box(f"{BOTH} and more"), "0"),                           # someone's text after them
    (stuck_box(f"please {BOTH}"), "0"),                             # ...before them
    (stuck_box(f"{TYPED_LINE} and {SECOND_LINE}"), "0"),            # ...between them
    (stuck_box(BOTH[:-3]), "0"),                                    # not all of the second (yet)
    (stuck_box(SECOND_LINE + TYPED_LINE), "0"),                     # not the order they were typed in
    (stuck_box(SECOND_LINE * 2), "0"),                              # typed only once
    (status_pane(BUSY_STATUS[0], box=f"❯ {BOTH}"), "0"),            # a turn runs
    (stuck_box(BOTH), "1"),                                         # a mode: keys would go there
])
def test_only_exactly_our_late_lines_in_an_idle_pane_are_cleared(screen, mode):
    now = [1000.0]
    adapter = second_typed(now)
    fake = adapter._run = FakeTmux([screen], modes=(mode,))
    adapter.tidy()
    assert adapter.deliver(dict(DELIVERY, id="D-9", text="W-5 is due")) in (RETRY, BUSY)
    assert fake.sent() == []


def test_a_line_that_showed_with_someones_text_is_cleared_once_it_is_alone():
    now = [1000.0]
    adapter = TmuxAdapter("main", run=FakeTmux([status_pane(IDLE_STATUS[0])], shows=f"wait {TYPED_LINE}"),
                          clock=lambda: now[0])
    assert isinstance(adapter.deliver(DELIVERY), Undeliverable)
    fake = adapter._run = FakeTmux([stuck_box(f"wait {TYPED_LINE}")])
    adapter.tidy()
    assert fake.sent() == []
    alone = stuck_box(TYPED_LINE)
    fake.screens = [alone, alone, status_pane(IDLE_STATUS[0])]
    adapter.tidy()
    assert [a[-1] for a in fake.sent()] == ["C-u"]


def test_late_lines_together_are_left_alone_after_the_late_window():
    now = [1000.0]
    adapter = second_typed(now)
    now[0] += TmuxAdapter.LATE - TmuxAdapter.GRACE  # the first line's window is over, not the second's
    fake = adapter._run = FakeTmux([stuck_box(BOTH)])
    adapter.tidy()
    assert fake.sent() == []


@pytest.mark.parametrize("real_pane", ["slow"], indirect=True)
def test_real_tmux_late_lines_together_are_cleared(real_pane, tmp_path):
    adapter, _ = real_pane
    now = [1000.0]
    adapter._clock, adapter.watch = lambda: now[0], 0.6
    for d in (DELIVERY, SECOND):  # typed, not read: neither shows, each is reported after its grace
        assert adapter.deliver(d) == PENDING
        now[0] += TmuxAdapter.GRACE
        assert isinstance(adapter.deliver(d), Undeliverable)
    (tmp_path / "go").touch()
    assert BOTH in wait_for(adapter, SECOND_LINE)
    adapter.tidy()
    assert input_is_empty(adapter.capture())
    adapter.watch = 3
    assert adapter.deliver(dict(DELIVERY, id="D-9", text="W-5 is due")) == DELIVERED


# ---------------------------------------------------------------------- a line not confirmed at once: a grace

GREY_ONLY = status_pane(IDLE_STATUS[0], box="\x1b[39m❯ \x1b[38;5;240mgo ahead with the next step\x1b[39m")
BUSY_OURS = status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE}")


def unsure(now, screens=None):
    """An adapter and its fake tmux after Enter on DELIVERY's line with no evidence either way during
    the watch (a busy pane that still shows our line): pending, not reported."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, BUSY_OURS])
    adapter = TmuxAdapter("main", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == PENDING
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    if screens is not None:
        fake.screens = list(screens)
    return adapter, fake


@pytest.mark.parametrize("screen", [
    status_pane(IDLE_STATUS[0]),                                    # the box is empty now
    GREY_ONLY,                                                      # empty but for a grey suggestion
    queued_pane(),                                                  # our line waits above the box
    status_pane(BUSY_STATUS[0], box="❯ something typed since"),      # busy, our line gone from the box
])
def test_a_line_taken_late_is_delivered_not_reported(screen, caplog):
    """Under load (about 6.6) two lines were reported "not confirmed" that the sessions had taken: they
    answered within the minute. A later look shows the evidence: delivered, and nothing is typed again."""
    now = [1000.0]
    adapter, fake = unsure(now, [screen])
    now[0] += 5
    assert adapter.deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert "D-7's line was taken after all" in caplog.text and "reported" not in caplog.text


def test_while_a_line_is_pending_nothing_else_is_typed_into_the_pane():
    now = [1000.0]
    adapter, fake = unsure(now)
    fake.screens, fake.typed = [status_pane(IDLE_STATUS[0])], None
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == RETRY
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    now[0] += TmuxAdapter.GRACE
    # the grace is over, but until D-7's own re-check settles it, nothing else is typed: the new
    # line's evidence (an empty box after its Enter) must not count for D-7
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == RETRY
    fake.screens = [BUSY_OURS]
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"
    fake.screens = [status_pane(IDLE_STATUS[0])]
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == DELIVERED


def test_the_deliverer_giving_up_ends_the_check():
    now = [1000.0]
    adapter, fake = unsure(now)
    adapter.settled("D-7")
    fake.screens, fake.typed = [status_pane(IDLE_STATUS[0])], None
    assert adapter.deliver(dict(DELIVERY, id="D-8", text="W-9 is due")) == DELIVERED


def test_a_pending_line_still_in_an_idle_box_is_cleared_after_a_while(caplog):
    """Exactly our line, idle, after Enter: not cleared at the first look (a pane that redraws late
    would get a second copy), only once it sat there for STUCK seconds; then typed again later."""
    now = [1000.0]
    adapter, fake = unsure(now, [stuck_box(TYPED_LINE)])
    now[0] += 5
    assert adapter.deliver(DELIVERY) == PENDING
    now[0] += TmuxAdapter.STUCK - 1
    assert adapter.deliver(DELIVERY) == PENDING
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    now[0] += 1
    fake.screens = [stuck_box(TYPED_LINE)] * 2 + [status_pane(IDLE_STATUS[0])]  # look, look before C-u, after
    assert adapter.deliver(DELIVERY) == CLEARED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "C-u"]
    assert "D-7's line still sat in the box after Enter; cleared" in caplog.text


def test_a_pending_line_that_wont_clear_is_reported_and_left_alone(caplog):
    now = [1000.0]
    adapter, fake = unsure(now, [stuck_box(TYPED_LINE)])  # C-u changes nothing in this pane
    assert adapter.deliver(DELIVERY) == PENDING
    now[0] += TmuxAdapter.STUCK
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter", "C-u", "C-u"]  # once per box line and once more
    assert "tried to clear it, but the box isn't empty; left alone" in caplog.text


def test_a_stuck_look_that_changes_starts_the_wait_over():
    now = [1000.0]
    adapter, fake = unsure(now, [stuck_box(TYPED_LINE), BUSY_OURS, stuck_box(TYPED_LINE)])
    for _ in range(3):
        assert adapter.deliver(DELIVERY) == PENDING
        now[0] += TmuxAdapter.STUCK - 1
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


@pytest.mark.parametrize("screen", [
    stuck_box(f"{TYPED_LINE} and more"),                                  # someone added text
    status_pane(IDLE_STATUS[0], box=f"❯ {TYPED_LINE}\x1b[1m more\x1b[0m"),  # ...not in grey: real text
    status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE} and more"),           # ...in a busy pane: not taken
])
def test_our_pending_line_with_text_after_it_is_reported_and_left_alone(screen, caplog):
    now = [1000.0]
    adapter, fake = unsure(now, [screen])
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not submitted"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert "someone added text to D-7's line" in caplog.text


@pytest.mark.parametrize("screen", [
    stuck_box("please look at the failing test"),  # someone's text instead
    BUSY_OURS,                                     # a turn runs with our line in the box
    NO_BOX,                                        # a dialog
])
def test_no_evidence_for_the_whole_grace_is_reported_with_no_more_keys(screen, caplog):
    now = [1000.0]
    adapter, fake = unsure(now, [screen])
    for _ in range(int(TmuxAdapter.GRACE // 5) - 1):
        now[0] += 5
        assert adapter.deliver(DELIVERY) == PENDING
    now[0] += 5
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]
    assert "no sign that D-7's line was taken in 120 s; reported" in caplog.text


def test_a_pending_line_gets_no_key_into_a_mode():
    now = [1000.0]
    adapter, fake = unsure(now, [stuck_box(TYPED_LINE)])
    fake.modes = ["1"]
    now[0] += TmuxAdapter.STUCK
    assert adapter.deliver(DELIVERY) == PENDING
    now[0] += TmuxAdapter.GRACE
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "typed, but not confirmed"
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def never_shown(now):
    fake = FakeTmux([status_pane(IDLE_STATUS[0])], echo=False)
    adapter = TmuxAdapter("main", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == PENDING
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]
    return adapter, fake


@pytest.mark.parametrize("late", [
    stuck_box(TYPED_LINE),
    status_pane(IDLE_STATUS[0], box=f"❯ {TYPED_LINE}\x1b[38;5;240m and a suggestion\x1b[39m"),  # grey: no text
])
def test_a_line_that_shows_late_during_the_grace_is_cleared_and_sent_again_unreported(late, caplog):
    """The line that never showed showed 9 s after it was reported, and was cleared. Now it is not
    reported: cleared as it shows (no Enter went with it), and the message goes again later."""
    now = [1000.0]
    adapter, fake = never_shown(now)
    now[0] += 9
    fake.screens, fake.echo = [late, late, status_pane(IDLE_STATUS[0])], True
    adapter.tidy()  # the pending check handles it, not tidy
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]
    fake.typed = None
    assert adapter.deliver(DELIVERY) == CLEARED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "C-u"]
    assert "D-7's line still sat in the box late, with no Enter; cleared" in caplog.text
    assert "reported" not in caplog.text
    now[0] += TmuxAdapter.HOLD
    assert adapter.deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "C-u", TYPED_LINE, "Enter"]


@pytest.mark.parametrize("screen", [
    stuck_box(f"{TYPED_LINE} and more"),               # someone typed after it
    status_pane(BUSY_STATUS[0], box=f"❯ {TYPED_LINE}"),  # a turn runs
    stuck_box(TYPED_LINE[:20]),                          # only the start of it
])
def test_only_exactly_our_late_line_is_cleared_during_the_grace(screen):
    now = [1000.0]
    adapter, fake = never_shown(now)
    fake.screens, fake.typed = [screen], None
    got = adapter.deliver(DELIVERY)
    assert got == PENDING or (isinstance(got, Undeliverable) and got.reason == "typed, but not submitted")
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE]


# ---------------------------------------------------------------------- a missing session


@pytest.mark.parametrize("target,session", [("main:@0.%0", "=main"), ("main", "=main"), ("%3", "%3")])
def test_missing_session_is_undeliverable_after_gone(target, session):
    now = [1000.0]
    fake = FakeTmux([EMPTY], codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter(target, socket="agents-test", run=fake, clock=lambda: now[0])
    assert adapter.ready() == RETRY
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.ready() == RETRY
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.ready()
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"
    got_deliver = adapter.deliver(DELIVERY)
    assert isinstance(got_deliver, Undeliverable) and got_deliver.reason == "recipient session not running"
    has_calls = [c for c in fake.calls if "has-session" in c]
    assert has_calls and all(c == ["tmux", "-L", "agents-test", "has-session", "-t", session] for c in has_calls)
    assert fake.sent() == []


def test_copy_mode_is_retried_forever_without_has_session():
    now = [1000.0]
    fake = FakeTmux([EMPTY], modes=("1",))
    adapter = TmuxAdapter("main:@0.%0", run=fake, clock=lambda: now[0])
    for _ in range(10):
        assert adapter.ready() == RETRY
        assert adapter.deliver(DELIVERY) == RETRY
        now[0] += TmuxAdapter.GONE
    assert adapter.deliver(DELIVERY) == RETRY
    assert [c for c in fake.calls if "has-session" in c] == []
    # once the session really disappears, the same adapter still reports it after GONE
    fake.codes = {"display-message": 1, "has-session": 1}
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"


@pytest.mark.parametrize("recovery", ["display-message", "has-session"])
def test_session_found_before_gone_resets_the_timer(recovery):
    now = [1000.0]
    fake = FakeTmux([TYPED], codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter("main:@0.%0", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 10
    assert adapter.deliver(DELIVERY) == RETRY
    # session is seen again before GONE
    if recovery == "display-message":
        fake.codes = {}
    else:
        fake.codes = {"display-message": 1, "has-session": 0}
    assert adapter.deliver(DELIVERY) == RETRY
    # missing again: timer must start over from here
    fake.codes = {"display-message": 1, "has-session": 1}
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 10  # past GONE since the first disappearance, but only 10 s since the second
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 11
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"


@pytest.mark.parametrize("codes,expect_has_session", [
    ({"display-message": 127, "has-session": 1}, False),
    ({"display-message": 1, "has-session": 127}, True),
])
def test_tmux_exit_127_is_not_missing(codes, expect_has_session):
    now = [1000.0]
    fake = FakeTmux([EMPTY], codes=codes)
    adapter = TmuxAdapter("main:@0.%0", run=fake, clock=lambda: now[0])
    for _ in range(10):
        assert adapter.ready() == RETRY
        assert adapter.deliver(DELIVERY) == RETRY
        now[0] += TmuxAdapter.GONE
    assert adapter.deliver(DELIVERY) == RETRY
    has_calls = [c for c in fake.calls if "has-session" in c]
    assert bool(has_calls) is expect_has_session
    # 127 must not have started the missing timer: real missing still gets a full GONE
    fake.codes = {"display-message": 1, "has-session": 1}
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"


def test_missing_at_first_try_still_waits_for_gone():
    now = [500.0]
    fake = FakeTmux([EMPTY], codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter("main", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"


def test_missing_session_reason_and_log_never_name_target_or_socket(caplog):
    now = [1000.0]
    fake = FakeTmux([EMPTY], codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter("main:@0.%0", socket="/tmp/x/sock", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable)
    assert got.reason == "recipient session not running"
    assert "recipient session not running" in caplog.text
    for secret in ("main:@0.%0", "main", "/tmp/x/sock"):
        assert secret not in got.reason
        assert secret not in caplog.text
    assert ["tmux", "-S", "/tmp/x/sock", "has-session", "-t", "=main"] in fake.calls


def test_tidy_with_failing_display_message_is_unchanged(caplog):
    now = [1000.0]
    adapter = unshown(now)
    now[0] += TmuxAdapter.HOLD
    fake = FakeTmux([stuck_box(TYPED_LINE)], codes={"display-message": 1, "has-session": 1})
    adapter._run = fake
    assert adapter.tidy() is None
    now[0] += TmuxAdapter.GONE
    assert adapter.tidy() is None
    assert [c for c in fake.calls if "display-message" in c]
    assert [c for c in fake.calls if "has-session" in c] == []
    assert "recipient session not running" not in caplog.text
    # tidy() didn't start the missing timer: deliver() still waits a full GONE
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"


def test_empty_display_message_with_missing_session_is_undeliverable_after_gone():
    now = [1000.0]
    fake = FakeTmux([EMPTY], modes=("",), codes={"has-session": 1})
    adapter = TmuxAdapter("main:0.0", socket="agents-test", run=fake, clock=lambda: now[0])
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"
    assert ["tmux", "-L", "agents-test", "has-session", "-t", "=main"] in fake.calls
    assert fake.sent() == []


def test_empty_display_message_with_live_session_retries_and_resets_timer():
    now = [1000.0]
    fake = FakeTmux([EMPTY], modes=("",), codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter("main:0.0", run=fake, clock=lambda: now[0])
    # start the missing timer first
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 10
    assert adapter.deliver(DELIVERY) == RETRY
    # display-message exits 0 with empty output, while has-session exits 0: RETRY and timer resets
    fake.codes = {"has-session": 0}
    assert adapter.deliver(DELIVERY) == RETRY
    # missing again right after: past GONE from the first start, so only a reset keeps this RETRY
    fake.codes = {"display-message": 1, "has-session": 1}
    now[0] += 5
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 10
    assert adapter.deliver(DELIVERY) == RETRY
    # odd empty output with live session never reports Undeliverable even after 10 * GONE
    fake.codes = {"has-session": 0}
    for _ in range(10):
        assert adapter.deliver(DELIVERY) == RETRY
        now[0] += TmuxAdapter.GONE
    assert adapter.deliver(DELIVERY) == RETRY
    assert fake.sent() == []


def test_missing_timer_starts_over_after_a_quiet_gap():
    now = [1000.0]
    fake = FakeTmux([EMPTY], codes={"display-message": 1, "has-session": 1})
    adapter = TmuxAdapter("main:0.0", run=fake, clock=lambda: now[0])
    # normal retries every 5 s for GONE still report Undeliverable at GONE
    assert adapter.deliver(DELIVERY) == RETRY
    steps = int(TmuxAdapter.GONE // 5)
    for _ in range(steps - 1):
        now[0] += 5
        assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 5
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"
    # quiet gap longer than GONE (e.g. 3 hours with no messages), then missing again: starts over
    now[0] += 3 * 3600
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += TmuxAdapter.GONE - 1
    assert adapter.deliver(DELIVERY) == RETRY
    now[0] += 1
    got = adapter.deliver(DELIVERY)
    assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"



def test_a_status_line_above_a_task_list_is_busy():
    tasks = ["  ⎿  ☒ Read the issue", "     ☐ Write the fix", "     ☐ Add tests", "     ☐ Run the suite",
             "     ☐ Open the PR"]
    screen = "\n".join(["✢ Thinking… (51s · ↓ 3.2k tokens)", *tasks, "", RULE, "❯ ", RULE, "  Model · ctx 12%"])
    assert pane_busy(screen)
    idle = screen.replace("✢ Thinking… (51s · ↓ 3.2k tokens)", "✻ Worked for 51s")
    assert not pane_busy(idle)



@pytest.mark.parametrize("line", ["- Retrying the upload… (10s, then 20s)", "Press esc to interrupt a turn.",
                                  "* Retrying the upload… (10s, then 20s)", "· Waiting… (5s or so)",
                                  "● Waiting… (5s at most)", "  Building… (3m 2s)"])
def test_ordinary_output_on_an_idle_screen_is_not_a_running_turn(line):
    screen = "\n".join([line, "", "✻ Worked for 51s", "", RULE, "❯ ", RULE, "  Model · ctx 12%"])
    assert not pane_busy(screen)


@pytest.mark.parametrize("target,pane,session", [
    ("agent", "=agent:", "=agent"),
    ("agent:1.2", "=agent:1.2", "=agent"),
    ("two:build", "=two:=build", "=two"),
    ("two:build.1", "=two:=build.1", "=two"),
    ("two:@4", "=two:@4", "=two"),
    ("two:!", "=two:!", "=two"),
    ("main:@0.%0", "=main:@0.%0", "=main"),
    ("%3", "%3", "%3"),
    ("@1", "@1", "@1"),
    ("=agent:", "=agent:", "=agent"),
])
def test_tmux_targets_match_the_session_name_exactly(target, pane, session):
    from waypoint.adapters import exact_targets
    assert exact_targets(target) == (pane, session)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_a_missing_session_is_not_matched_by_prefix(tmp_path):
    # only "agent-two" runs: a message for "agent" must not land there
    sock = str(tmp_path / "sock")
    subprocess.run(["tmux", "-S", sock, "new-session", "-d", "-s", "agent-two", "-x", "80", "-y", "24", "cat"],
                   check=True, timeout=10)
    try:
        now = [1000.0]
        adapter = TmuxAdapter("agent", socket=sock, clock=lambda: now[0])
        assert adapter.deliver(DELIVERY) == RETRY
        now[0] += TmuxAdapter.GONE
        got = adapter.deliver(DELIVERY)
        assert isinstance(got, Undeliverable) and got.reason == "recipient session not running"
        cap = subprocess.run(["tmux", "-S", sock, "capture-pane", "-p", "-t", "=agent-two:"],
                             capture_output=True, text=True, timeout=10).stdout
        assert "[waypoint]" not in cap
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-server"], timeout=10, capture_output=True)


# ---------------------------------------------------------------- the prompt sign in grey 240 (2.1.357, a turn running)
STATUS_TIMED = "· Percolating… \x1b[38;5;240m(5m 29s · ↓ 10.8k tokens)\x1b[39m"
STATUS_HOOK = "✶ Cogitating… \x1b[38;5;240m(running PreToolUse hook · 3s · ↓ 242 tokens · thought for 1s)\x1b[39m"
STATUS_BARE = "✶ Ebbing…"  # the start of a turn
FOOTER = "  ⏵⏵ bypass permissions on \x1b[38;5;240m(shift+tab to cycle)\x1b[39m"
FOOTER_BUSY = "  ⏵⏵ bypass permissions on \x1b[38;5;240m(shift+tab to cycle) · esc to interrupt\x1b[39m"
FOOTER_CUT = "  ⏵⏵ bypass permissions on \x1b[38;5;240m· esc to i…\x1b[39m"  # 40 columns wide


def grey_prompt(typed: str = "", status: str = STATUS_TIMED, footer: str = FOOTER) -> str:
    """A real capture of a busy Claude Code 2.1.357 pane (anonymised), whose prompt sign has the grey of a
    suggestion, with `typed` behind it (typed text has no colour, as seen live) and the given status
    line and footer (all seen live)."""
    lines = (FIXTURES / "busy-grey-prompt-2.1.357.cap").read_text(encoding="utf-8").splitlines()
    raw = "\n".join(status if "Percolating" in x else footer if "bypass" in x else x for x in lines) + "\n"
    assert raw.count("\x1b[38;5;240m❯\u00a0\x1b[39m") == 1
    return raw.replace("\x1b[38;5;240m❯\u00a0\x1b[39m", "\x1b[38;5;240m❯\u00a0\x1b[39m" + typed)


def test_a_grey_prompt_sign_is_still_the_prompt():
    assert input_is_empty(grey_prompt()) and pane_busy(grey_prompt())
    assert box_text(grey_prompt("typed words")) == "typed words"
    assert not input_is_empty(grey_prompt("typed words"))
    assert input_is_empty(grey_prompt("\x1b[38;5;240mgo ahead\x1b[39m"))  # a suggestion behind it
    assert box_text(grey_prompt("go\x1b[38;5;240m ahead\x1b[39m")) == "go"
    assert box_text(pane("\x1b[38;5;240m❯ go ahead\x1b[39m")) == ""  # sign and suggestion in one run


def test_a_pane_with_a_grey_prompt_sign_is_busy_not_unreadable():
    fake = FakeTmux([grey_prompt()])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == BUSY and fake.sent() == []


def plain_prompt(**kw) -> str:
    """The same pane with the prompt sign in the default colour, as it is when idle."""
    return grey_prompt(**kw).replace("\x1b[38;5;240m❯\u00a0\x1b[39m", "\x1b[39m❯\u00a0")


@pytest.mark.parametrize("screen", [
    plain_prompt(status=STATUS_TIMED), plain_prompt(status=STATUS_HOOK),   # by the status line alone
    plain_prompt(status=STATUS_BARE, footer=FOOTER_BUSY),                  # by the footer alone
    grey_prompt(status=STATUS_BARE, footer=FOOTER_CUT), grey_prompt(status=""),  # by the grey sign alone
], ids=["time", "hook", "footer", "sign, footer cut off", "sign"])
def test_a_running_turn_is_seen_by_each_of_its_signs(screen):
    assert pane_busy(screen)
    fake = FakeTmux([screen])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == BUSY and fake.sent() == []


@pytest.mark.parametrize("status", ["", "✻ Worked for 14s", "● press esc to interrupt", "* Loading the page…",
                                    "  Footer: (shift+tab to cycle) · esc to interrupt"])
def test_an_idle_pane_isnt_busy_for_what_its_output_says(status):
    assert not pane_busy(plain_prompt(status=status)) and input_is_empty(plain_prompt(status=status))


@pytest.mark.parametrize("status,footer", [(STATUS_TIMED, FOOTER), (STATUS_HOOK, FOOTER), (STATUS_BARE, FOOTER_BUSY),
                                           (STATUS_BARE, FOOTER_CUT)])
def test_a_line_that_starts_a_turn_with_a_grey_prompt_sign_is_delivered(status, footer):
    """The session took the line at once, but neither its box nor the start of the turn was recognised,
    so the line was reported "typed, but not confirmed"."""
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, grey_prompt(status=status, footer=footer)])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == DELIVERED
    assert [a[-1] for a in fake.sent()] == [TYPED_LINE, "Enter"]


def test_a_line_still_in_a_box_with_a_grey_prompt_sign_is_not_taken():
    idle = status_pane(IDLE_STATUS[0])
    fake = FakeTmux([idle, idle, grey_prompt(TYPED_LINE)])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY) == PENDING
    fake = FakeTmux([idle, idle, grey_prompt(TYPED_LINE + " and more")])
    assert TmuxAdapter("main", run=fake).deliver(DELIVERY).reason == "typed, but not submitted"
