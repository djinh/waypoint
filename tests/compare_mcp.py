"""Runs one MCP server program twice, with the mcp library and with stdio_mcp.py, sends both the same messages and
compares every reply, every request they make to the service behind them, and how they end.

    differences = compare(command, old_env, new_env, reply, calls)

`reply(method, path, body) -> (status, object)` plays that service. In the environments, {url} is its address and
{token} a file with a made-up token. `calls` are (tool, arguments) pairs; random arguments are added, made from the
tools' own schemas. This file is shared between projects and is the same in each, like stdio_mcp.py.
"""

import concurrent.futures
import http.server
import json
import os
import random
import re
import signal
import subprocess
import tempfile
import threading
import time

K = "io.modelcontextprotocol/"
MODERN = {K + "protocolVersion": "2026-07-28", K + "clientCapabilities": {}}
PAUSE = object()
CLIENT = {"name": "compare", "version": "1"}


class Service(http.server.ThreadingHTTPServer):
    """The service behind the tools: made-up replies, and a list of what was asked. A path with "wait=" is slow."""

    daemon_threads = True

    def __init__(self, reply, slow=1.5):
        self.reply, self.slow, self.seen = reply, slow, []
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # a server that was stopped in the middle of a request


class Handler(http.server.BaseHTTPRequestHandler):
    def answer(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw) if raw else None
        self.server.seen.append((self.command, self.path, body, self.headers.get("Authorization"),
                                 self.headers.get("Content-Type")))
        if "wait=" in self.path:
            time.sleep(self.server.slow)
        status, obj = self.server.reply(self.command, self.path, body)
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = answer

    def log_message(self, *a):
        pass


class Server:
    """The program under test."""

    def __init__(self, command, env):
        keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "PYTHONPATH", "SYSTEMROOT")}
        self.p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env={**keep, **env})
        self.lines, self.cv = [], threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            with self.cv:
                self.lines.append(json.loads(line))
                self.cv.notify_all()

    def send(self, *messages):
        for m in messages:
            if m is PAUSE:  # so what came before has had its effect
                self.p.stdin.flush()
                time.sleep(1)
                continue
            self.p.stdin.write(m if isinstance(m, bytes) else json.dumps(m).encode() + b"\n")
        self.p.stdin.flush()

    def until(self, rid, timeout=40):
        """The reply with this id."""
        def found():
            return next((m for m in self.lines if m.get("id") == rid and "method" not in m), None)
        with self.cv:
            if not self.cv.wait_for(found, timeout):
                raise TimeoutError(f"no reply to {rid}")
            return found()

    def end(self, how="eof", timeout=20):
        if how == "eof":
            self.p.stdin.close()
        else:
            self.p.send_signal(how)
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            self.p.kill()
            return "still running"


def request(rid, method, params=None):
    return {"jsonrpc": "2.0", "id": rid, "method": method, **({} if params is None else {"params": params})}


def modern(params=None, **meta):
    return {**(params or {}), "_meta": {**MODERN, **meta}}


def plain(params=None, **meta):
    return {**(params or {}), **({"_meta": meta} if meta else {})} or None


def initialize(version, rid=0):
    return request(rid, "initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": CLIENT})


INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def cancel(rid):
    return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}}


def every_method(p, tool):
    """Each method, with good and with wrong parameters. p puts the parameters in the protocol's form."""
    return [request(f"m{i}", m, x) for i, (m, x) in enumerate([
        ("ping", p()), ("tools/list", p()), ("tools/list", p({"cursor": "x"})), ("tools/list", p({"cursor": 5})),
        ("tools/list", p(progressToken="t")), ("tools/list", p(progressToken=[])), ("tools/list", p(progressToken=1.5)),
        ("resources/list", p()), ("resources/templates/list", p()), ("prompts/list", p()), ("prompts/list", p({"x": 1})),
        ("resources/read", p({"uri": "a://b"})), ("resources/read", p()), ("prompts/get", p({"name": "x"})),
        ("prompts/get", p({"name": 1})), ("resources/subscribe", p({"uri": "a://b"})), ("tasks/list", p()),
        ("logging/setLevel", p({"level": "info"})), ("server/discover", p()), ("no/such", p()), ("", p()),
        ("subscriptions/listen", p()), ("subscriptions/listen", p({"notifications": 1})),
        ("tools/call", p({"name": "no_such", "arguments": {}})), ("tools/call", p({"arguments": {}})),
        ("tools/call", p({"name": 5, "arguments": {}})), ("tools/call", p({"name": tool, "arguments": [1]})),
        ("tools/call", p({"name": tool, "arguments": None})), ("tools/call", p({"name": tool}))])]


FRAMES = [b"garbage\n", b"\n", b"[]\n", b"5\n", b'{"jsonrpc":"2.0","id":null,"method":"ping"}\n',
          b'{"jsonrpc":"2.0","id":1.5,"method":"ping"}\n', b'{"jsonrpc":"2.0","id":2.0,"method":"ping"}\n',
          b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n', b'{"id":3,"method":"ping"}\n',
          b'{"jsonrpc":"1.0","id":4,"method":"ping"}\n', b'{"jsonrpc":"2.0","id":5,"method":7}\n',
          b'{"jsonrpc":"2.0","id":6,"method":"ping","params":null}\n', b'{"jsonrpc":"2.0","id":7,"method":"ping","x":1}\n',
          b'{"jsonrpc":"2.0","id":"8","method":"ping","params":[]}\n', b'[{"jsonrpc":"2.0","id":9,"method":"ping"}]\n',
          b'{"jsonrpc":"2.0","id":10,"method":"ping","params":{"a":"\\ud800"}}\n',
          b'{"jsonrpc":"2.0","id":11,"method":"ping","params":{"a":"\xff"}}\n',
          b'{"jsonrpc":"2.0","id":12,"method":"ping","params":{"a":NaN}}\n',
          b'{"jsonrpc":"2.0","id":13,"method":"ping","result":{}}\n', b'{"jsonrpc":"2.0","id":14,"result":{}}\n',
          b' {"jsonrpc":"2.0","id":15,"method":"ping"} \r\n', b'{"jsonrpc":"2.0","id":12345678901234567890123,"method":"ping"}\n',
          b'{"jsonrpc":"2.0","id":17,"method":"ping","error":{"code":1,"message":"x"}}\n',
          b'{"jsonrpc":"2.0","id":18,"id":19,"method":"ping"}\n', b'{"jsonrpc":"2.0","id":"","method":"ping"}\n']


def scenarios(tool):
    """name -> (messages, the ids that must be answered before the end, how to end)."""
    env = lambda **kw: {"_meta": {K + k: v for k, v in kw.items()}}  # noqa: E731
    last = request("last", "tools/list", modern())
    out = {
        "modern: every method": ([*every_method(modern, tool), last], "eof"),
        "modern: envelopes": ([
            request(1, "server/discover", modern()), initialize("2025-11-25"), request(2, "tools/list"),
            request(3, "tools/list", env(protocolVersion="2025-11-25", clientCapabilities={})),
            request(4, "tools/list", env(protocolVersion=7, clientCapabilities={})),
            request(5, "tools/list", env(protocolVersion="2026-07-28")), request(6, "no/such", env(clientCapabilities={})),
            request(7, "initialize"), request(8, "initialize", {"protocolVersion": 5}), request(9, "tools/list", {"_meta": 5}),
            request(10, "tools/list", modern(**{K + "clientCapabilities": 5})),
            request(11, "tools/list", modern(**{K + "clientInfo": 5})),
            request(12, "tools/list", modern(**{K + "clientInfo": CLIENT})),
            request(13, "tools/list", modern(**{K + "clientInfo": {"name": "x"}})),
            request(14, "tools/list", modern(**{K + "clientInfo": None})), INITIALIZED, last], "eof"),
        "modern: opened with another version": ([
            request(1, "tools/list", env(protocolVersion="2030-01-01", clientCapabilities={})), last], "eof"),
        "modern: listen, and a cancel": ([
            request("a", "subscriptions/listen", modern({"notifications": {"toolsListChanged": True}})),
            request(7, "subscriptions/listen", modern({"notifications": {"promptsListChanged": False}})),
            request("c", "subscriptions/listen", modern({"notifications": {"resourcesListChanged": True,
                                                                           "resourceSubscriptions": ["a://b"]}})),
            request("acks", "tools/list", modern()), PAUSE, cancel("7"), cancel("none"), cancel(None), last], "eof"),
        "handshake: before it": ([
            request(1, "ping"), request(2, "tools/list"), request(3, "no/such"), request(4, "server/discover"),
            request(5, "tools/list", modern()), request(6, "initialize"),
            request(7, "initialize", {"protocolVersion": 5, "capabilities": {}, "clientInfo": CLIENT}),
            request(8, "initialize", {"protocolVersion": "2025-11-25"}), initialize("2025-06-18"),
            initialize("2024-11-05", 9), request("last", "tools/list")], "eof"),
        "handshake: only the notification": ([INITIALIZED, request("last", "tools/list")], "eof"),
        "handshake: odd frames": ([initialize("2025-11-25"), *FRAMES, request("last", "ping")], "eof"),
        "killed": ([request("last", "server/discover", modern())], signal.SIGTERM),
    }
    for v in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "1999-01-01", "2026-07-28"):
        out[f"handshake {v}: every method"] = ([initialize(v), INITIALIZED, *every_method(plain, tool),
                                                request("last", "tools/list")], "eof")
    return out


# ---------------------------------------------------------------- random arguments

TEXTS = ["", "x", "1", " 1 ", "1.0", "1.5", "-3", "1_000", "null", "true", "Yes", "[]", '["a"]', '{"a":1}', '"q"', "[", "é" * 30,
         "a\nb", "it's \"so\"", "9" * 30, "2026-12-24", "2026-12-24T18:00", "2026-13-01"]


def a_value(rnd, schema, depth=0):
    """Mostly what the schema asks for, and sometimes anything."""
    if rnd.random() < 0.25 or depth > 3:
        return rnd.choice([None, True, 0, 1, 7, -1, 2.0, 1.5, 10 ** 20, [], {}, [1, None], {"a": "b"}, *TEXTS])
    if "anyOf" in schema:
        return a_value(rnd, rnd.choice(schema["anyOf"]), depth + 1)
    kind = schema.get("type")
    if kind == "integer":
        return rnd.choice([0, 1, 5, "3", 2.0])
    if kind == "boolean":
        return rnd.choice([True, False, "yes", 0])
    if kind == "null":
        return None
    if kind == "array":
        return [a_value(rnd, schema["items"], depth + 1) for _ in range(rnd.randrange(4))]
    if kind == "object":
        return {rnd.choice("abc"): rnd.choice(TEXTS) for _ in range(rnd.randrange(3))}
    return rnd.choice(TEXTS)


def random_calls(tools, n, seed=1):
    rnd = random.Random(seed)  # nosec B311
    for _ in range(n):
        t = rnd.choice(tools)
        props, needed = t["inputSchema"]["properties"], t["inputSchema"].get("required", [])
        names = [p for p in props if rnd.random() < (0.9 if p in needed else 0.3)]
        args = {p: a_value(rnd, props[p]) for p in names if p != "wait"}  # a wait is tried on its own
        if rnd.random() < 0.1:
            args["not_an_argument"] = 1
        yield t["name"], args


# ---------------------------------------------------------------- the comparison

def _run(command, env, reply, messages, how):
    service = Service(reply)
    with tempfile.TemporaryDirectory() as tmp:
        token = os.path.join(tmp, "token")
        with open(os.open(token, os.O_CREAT | os.O_WRONLY, 0o600), "w") as f:
            f.write("made-up")
        env = {k: v.format(url=f"http://127.0.0.1:{service.server_port}", token=token) for k, v in env.items()}
        s = Server(command, env)
        try:
            result = messages(s)
            t = time.monotonic()
            ended = s.end(how)
            stayed = time.monotonic() - t
            time.sleep(0.1)
            return {"replies": result if result is not None else s.lines, "requests": service.seen, "exit": ended,
                    "stayed": stayed}
        finally:
            s.p.kill()
            service.shutdown()
            service.server_close()


def _by_id(replies):
    """In an order of its own: requests are handled side by side, so replies may come in any."""
    return sorted(json.dumps(m, sort_keys=True, ensure_ascii=False) for m in replies)


def _same_links(x):
    return re.sub(r"errors\.pydantic\.dev/[0-9.]+/", "errors.pydantic.dev/", x) if isinstance(x, str) else x


def _script(frames):
    def play(s):
        s.send(*frames)
        s.until("last")
        n = -1
        while n != len(s.lines):  # until it is quiet: calls still running reply after the last request
            n = len(s.lines)
            time.sleep(1)
    return play


def _calls(calls, n, p, first):
    def play(s):
        s.send(*first)
        s.send(request("tools", "tools/list", p()))
        tools = s.until("tools")["result"]["tools"]
        for i, (tool, args) in enumerate([*calls, *random_calls(tools, n)]):
            s.send(request(f"c{i}", "tools/call", p({"name": tool, "arguments": args})))
            s.until(f"c{i}")  # one at a time, so the service sees them in order
    return play


def _waiting(slow, quick, act, p, first):
    """A slow call and a quick one side by side; then wait for the slow one, cancel it, or leave."""
    def play(s):
        s.send(*first)
        s.send(request("slow", "tools/call", p({"name": slow[0], "arguments": slow[1]})))
        time.sleep(0.2)
        s.send(request("last", "tools/call", p({"name": quick[0], "arguments": quick[1]})))
        s.until("last")
        assert not any(m.get("id") == "slow" for m in s.lines), "the quick call waited for the slow one"
        if act == "wait":
            s.until("slow")
        if act == "cancel":
            s.send(cancel("slow"))
            time.sleep(2)
            s.send(request("after", "tools/list", p()))
            s.until("after")
    return play


def compare(command, old_env, new_env, reply, calls, *, slow=None, quick=None, n=300, workers=5):
    """The differences, as texts; empty when there are none. slow: a call whose request has "wait=" in its path."""
    eras = {"modern": (modern, []), "handshake": (plain, [initialize("2025-11-25"), INITIALIZED])}
    jobs = {name: (_script(frames), how) for name, (frames, how) in scenarios(calls[0][0]).items()}
    for era, (p, first) in eras.items():
        jobs[f"{era}: tool calls"] = (_calls(calls, n, p, first), "eof")
        for act in ("wait", "cancel", "leave") if slow else ():
            jobs[f"{era}: a slow call, {act}"] = (_waiting(slow, quick, act, p, first), "eof")
    out = []
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        runs = {name: [pool.submit(_run, command, env, reply, play, how) for env in (old_env, new_env)]
                for name, (play, how) in jobs.items()}
        for name, pair in runs.items():
            old, new = (f.result() for f in pair)
            if old["exit"] != new["exit"]:
                out.append(f"{name}: ends with {old['exit']} / {new['exit']}")
            if name.endswith("leave") and new["stayed"] < 0.5 < old["stayed"]:
                out.append(f"{name}: a call under way was given up when the client left")
            # Requests of calls made one at a time keep their order; those side by side have none.
            asked = (lambda x: [json.dumps(r) for r in x]) if name.endswith("tool calls") else _by_id
            for what, form in (("replies", _by_id), ("requests", asked)):
                a, b = ([_same_links(x) for x in form(r[what])] for r in (old, new))
                if len(a) != len(b):
                    out.append(f"{name}: {len(a)} / {len(b)} {what}")
                out += [f"{name}: {what}\n    old {x[:600]}\n    new {y[:600]}" for x, y in zip(a, b) if x != y]
    return out
