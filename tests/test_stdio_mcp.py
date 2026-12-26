"""The slim MCP server (stdio_mcp.py) against the mcp library: the same tools, replies, errors and requests."""

import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from compare_mcp import Server, compare, compare_arguments, modern, request
from waypoint import mcp_server, stdio_mcp

# stdio_mcp.py does what this version of the library does; others differ in some texts and schemas. CI installs it.
LIBRARY = "2.3.0"
with_the_library = pytest.mark.skipif(importlib.metadata.version("mcp") != LIBRARY and not os.environ.get("CI"),
                                      reason=f"compares with mcp {LIBRARY}")
SRC = Path(mcp_server.__file__).parent
COMMAND = [sys.executable, "-m", "waypoint.mcp_server"]
ENV = {"WAYPOINT_URL": "{url}", "WAYPOINT_TOKEN_FILE": "{token}", "WAYPOINT_NAME": "agent-a", "TZ": "Europe/Paris"}

ITEM = {"id": "W-1", "title": "Ship it – „now“", "state": "waiting", "owner": "agent-a", "track": "demo", "late": True,
        "at_risk": True, "running_overdue": False, "recurrence": "R-1", "running_until": None, "label": "ship",
        "due_at": "2026-03-12T17:00:00Z", "wake_at": "2026-03-12T07:00:00Z", "note": "after\u2028lunch",
        "when": {"precision": "day", "start": "2026-03-12", "end": "2026-03-14"},
        "waits_on": [{"item": "W-2", "met": False}, {"time": "2026-03-11T10:00:00Z", "met": False}],
        "waited_on_by": ["W-3", "W-4"], "at_risk_from": [{"item": "W-2", "why": "late"}],
        "links": [{"url": "https://example.org/1", "label": "doc"}, {"url": "https://example.org/2", "label": None}],
        "question": {"text": "Go?", "options": ["yes", "no"], "recommendation": "yes"},
        "answer_at": {"issue": "https://example.org/issues/1"},
        "history": [{"at": "2026-03-10T10:00:00Z", "by": None, "event": "derived", "note": None, "changes": {"state": 1}},
                    {"at": "2026-03-10T11:00:00Z", "by": "agent-a", "event": "changed", "note": "hm", "changes": None}]}
BARE = {**ITEM, "id": "W-3", "state": "next", "late": False, "at_risk": False, "recurrence": None, "label": None,
        "due_at": None, "wake_at": None, "note": None, "when": None, "waits_on": [], "waited_on_by": [],
        "at_risk_from": [], "links": [], "question": None, "answer_at": None, "history": []}
RECURRENCE = {"id": "R-1", "state": "active", "title": "Check", "owner": "agent-a", "track": "demo", "label": "chk",
              "note": "n", "schedule": {"weekly": ["mon", "thu"], "at": "06:40", "tz": "Europe/Paris"},
              "next_at": "2026-03-12T05:40:00Z", "open_occurrence": "W-9", "checkin": True, "checkin_by": "agent-b",
              "window": "1h", "overlap": "skip", "catch_up": "latest"}
MESSAGE = {"id": "D-1", "fell_due_at": "2026-03-12T07:00:00Z", "kind": "wake", "item": "W-1", "state": "delivered",
           "text": "Reminder: W-1"}
SLOW = "W-77"


def failure(status, code, message="no", **kw):
    return status, {"error": {"code": code, "message": message, **kw}}


def service(method, path, body):
    """Waypoint, made up: some ids always fail in their own way."""
    url = urlsplit(path)
    parts, query = url.path.split("/")[2:], parse_qs(url.query)
    iid = parts[1] if len(parts) > 1 else None
    if iid == SLOW:
        time.sleep(1.5)
    fixed = {"W-404": failure(404, "not_found", "no such item"), "W-500": (500, {}), "W-200": (200, b"not json"),
             "W-401": failure(401, "unauthorized"), "W-503": failure(503, "unavailable"), "W-418": (418, b"[]"),
             "W-422": failure(422, "invalid", "title: too long", field="title"), "W-302": (302, {}),
             "W-409": failure(409, "cycle", "would wait on itself", cycle=["W-1", "W-2", "W-1"])}
    if iid in fixed:
        return fixed[iid]
    if parts[0] == "messages":
        return 200, {"messages": [] if "since" in query else [MESSAGE, {**MESSAGE, "item": None}]}
    if parts[0] == "recurrences":
        return (200, {"recurrences": [RECURRENCE]}) if method == "GET" and iid is None else (200, RECURRENCE)
    if parts[-1] == "ask":
        return 200, {"asked": BARE, "item": ITEM}
    if iid is None and method == "GET":
        return 200, {"items": [] if query.get("track") == ["none"] else [ITEM, BARE], "truncated": "state" in query}
    return 200, ITEM if iid == "W-1" else {**BARE, "id": iid or "W-3"}


CALLS = [
    ("wp_mine", {}), ("wp_list", {}), ("wp_list", {"track": "none"}), ("wp_list", {"state": "all", "owner": "agent-a"}),
    *[("wp_get", {"id": i}) for i in ("W-1", "w-3", "R-1", "W-404", "W-500", "W-200", "W-401", "W-503", "W-418",
                                      "W-422", "W-302", "W-409", "x", "", " W-1 ")],
    ("wp_get", {}), ("wp_get", {"id": 5}), ("wp_get", {"id": "W-1", "x": 1}),
    ("wp_add", {"title": "T", "track": "demo", "waits_on": ["W-2", "2026-03-12 10:00"], "due": "2026-03-12",
                "wake": "2026-03-12T09:00", "when": "2026-03-12", "until": "2026-03-13", "note": "n", "label": "l",
                "links": ["https://example.org"], "running_until": "2026-03-12T10:00", "owner": "agent-b"}),
    ("wp_add", {"title": "T", "track": "demo", "waits_on": '["W-2", "W-3"]'}),
    ("wp_add", {"title": "T", "track": "demo", "wake": "2026-03-12"}), ("wp_add", {"title": "T", "until": "x"}),
    ("wp_add", {"title": "T", "track": "demo", "due": "2026-03-12Z"}), ("wp_add", {"title": None, "track": ["demo"]}),
    ("wp_add", {"title": "T", "track": "demo", "waits_on": [1, "W-2", None], "links": "https://example.org"}),
    ("wp_update", {"id": "W-1"}), ("wp_update", {"id": "W-1", "note": "", "due": "", "wake": "", "when": "", "waits_on": []}),
    ("wp_update", {"id": "W-1", "state": "running", "running_until": "2026-03-12", "answer_at": "agent-b"}),
    ("wp_update", {"id": "W-409", "add_waits_on": ["W-1"]}), ("wp_done", {"id": "W-1", "note": "ok \u2013 done"}),
    ("wp_done", {"id": "W-1"}), ("wp_ask", {"human": "bob", "question": "Go?", "title": "Go", "for_item": "W-1",
                                            "options": ["yes", "no"], "due": "2026-03-12"}),
    ("wp_ask", {"human": "bob", "question": "Go?", "title": "Go"}),
    ("wp_ask", {"human": "bob", "question": "Go?", "title": "Go", "track": "demo", "answer_at": "https://example.org/1"}),
    ("wp_recur", {"title": "C", "track": "demo", "schedule": "weekly mon,thu 06:40", "checkin": "yes", "note": ""}),
    ("wp_recur", {"id": "R-1", "state": "paused", "label": "", "checkin": False}), ("wp_recur", {"state": "paused"}),
    ("wp_recur", {"id": "R-1", "schedule": "now and then"}), ("wp_recur", {"checkin": 7}),
    ("wp_messages", {}), ("wp_messages", {"limit": "5"}), ("wp_messages", {"limit": 2.5}), ("wp_messages", {"limit": 10 ** 30}),
    ("wp_messages", {"since": "2026-03-12T10:00"}), ("wp_messages", {"since": "yesterday"})]


@with_the_library
def test_the_same_as_the_library_message_by_message():
    differences = compare(COMMAND, {**ENV, "WAYPOINT_MCP": "old"}, {**ENV, "WAYPOINT_MCP": "slim"}, service, CALLS,
                          slow=("wp_get", {"id": SLOW}), quick=("wp_messages", {}))
    assert not differences, "\n".join(differences[:20])


@with_the_library
def test_arguments_are_checked_as_the_library_does():
    differences = compare_arguments(stdio_mcp.arguments)
    assert not differences, "\n".join(differences)


@with_the_library
def test_the_same_while_the_daemon_is_down(tmp_path):
    token = tmp_path / "token"
    token.write_text("made-up")
    token.chmod(0o600)
    replies = []
    for which in ("old", "slim"):
        s = Server(COMMAND, {**ENV, "WAYPOINT_URL": "http://127.0.0.1:9", "WAYPOINT_TOKEN_FILE": str(token),
                             "WAYPOINT_MCP": which})
        s.send(request(1, "tools/call", modern({"name": "wp_mine", "arguments": {}})))
        replies.append(s.until(1))
        assert s.end() == 0
    assert replies[0] == replies[1]
    assert replies[0]["result"]["content"][0]["text"] == "Error executing tool wp_mine: Waypoint unavailable"


@pytest.mark.parametrize("env", [{"WAYPOINT_NAME": ""}, {"WAYPOINT_NAME": "a", "WAYPOINT_TOKEN_FILE": "/nonexistent"}])
def test_the_same_when_it_is_not_set_up(env):
    got = [subprocess.run(COMMAND, env={**os.environ, **env, "WAYPOINT_MCP": which}, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=60) for which in ("old", "slim")]
    assert (got[0].returncode, got[0].stdout, got[0].stderr) == (got[1].returncode, got[1].stdout, got[1].stderr)
    assert got[1].returncode == 2 and got[1].stderr.startswith("waypoint-mcp: ")


@with_the_library
def test_the_frozen_schemas_are_the_library_s():
    tools = mcp_server.build(mcp_server.WaypointClient("http://127.0.0.1", "x"), "t")._tool_manager.list_tools()
    assert json.loads((SRC / "mcp_schemas.json").read_text(encoding="utf-8")) == {t.name: t.parameters for t in tools}, \
        "a tool's arguments changed: run scripts/freeze_schemas.py"


def test_the_shared_files_are_the_agreed_ones():
    """The same two files are in another project. Change them in both, then the hashes here."""
    shared = {SRC / "stdio_mcp.py": "553393997875d3b26dc2ffec6df6114de98f6ab50572b7f3d196b3910704de32",
              Path(__file__).with_name("compare_mcp.py"): "5930e3b158fd15c041b4891cd203e07ab012af408c0267c4e3843d54e9e12dd0"}
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in shared} == {p.name: h for p, h in shared.items()}


@pytest.mark.parametrize("which", [None, "", "slim", "something else", "old"])
def test_only_old_loads_the_big_libraries(which):
    code = ("import sys, waypoint.mcp_server; print([m for m in ('mcp', 'pydantic', 'anyio', 'starlette', 'httpx', "
            "'jsonschema', 'sqlite3', 'asyncio') if m in sys.modules])")
    env = {k: v for k, v in os.environ.items() if k != "WAYPOINT_MCP"}
    r = subprocess.run([sys.executable, "-c", code], env=env if which is None else {**env, "WAYPOINT_MCP": which},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and ("'mcp'" in r.stdout if which == "old" else r.stdout.strip() == "[]"), r.stdout + r.stderr


def test_the_slim_server_checks_arguments_and_ends(tmp_path):
    """The basics, whatever library is installed."""
    token = tmp_path / "token"
    token.write_text("made-up")
    token.chmod(0o600)
    s = Server(COMMAND, {**ENV, "WAYPOINT_URL": "http://127.0.0.1:9", "WAYPOINT_TOKEN_FILE": str(token), "WAYPOINT_MCP": "slim"})
    s.send(request(1, "tools/list", modern()), request(2, "tools/call", modern({"name": "wp_get", "arguments": {}})))
    assert [t["name"] for t in s.until(1)["result"]["tools"]] == [
        "wp_mine", "wp_list", "wp_get", "wp_add", "wp_update", "wp_done", "wp_ask", "wp_recur", "wp_messages"]
    assert "id\n  Field required [type=missing, input_value={}, input_type=dict]" in s.until(2)["result"]["content"][0]["text"]
    assert s.end() == 0


def test_what_a_tool_prints_stays_out_of_the_protocol(tmp_path):
    (tmp_path / "s.json").write_text(json.dumps({"t": {"type": "object", "properties": {}}}))
    program = tmp_path / "p.py"
    program.write_text(f"""
import os, sys
from waypoint.stdio_mcp import MCPServer
server = MCPServer("x", instructions="", schemas={str(tmp_path / "s.json")!r})
@server.tool(description="")
def t():
    print("stray", flush=True)
    os.system("echo from a child")
    return repr(sys.stdin.read())
server.run("stdio")
""")
    call = json.dumps(request(1, "tools/call", modern({"name": "t", "arguments": {}}))) + "\n"
    p = subprocess.Popen([sys.executable, str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    late = threading.Timer(20, p.kill)  # a tool that reads the protocol's input would wait for ever
    late.start()
    p.stdin.write(call)
    p.stdin.flush()
    line = p.stdout.readline()  # the reply, not the print
    rest, err = p.communicate(timeout=20)
    late.cancel()
    assert line, "no reply: the tool waits for input"
    assert json.loads(line)["result"]["content"] == [{"type": "text", "text": "''"}]  # it read nothing of the protocol
    assert rest == "" and err == "stray\nfrom a child\n"


def test_a_crash_is_answered_when_nobody_reads_stderr(tmp_path):
    (tmp_path / "s.json").write_text(json.dumps({"t": {"type": "object", "properties": {}}}))
    program = tmp_path / "p.py"
    program.write_text(f"""
from waypoint.stdio_mcp import MCPServer
server = MCPServer("x", instructions="", schemas={str(tmp_path / "s.json")!r})
@server.tool(description="")
def t():
    raise RuntimeError("secret")
server.run("stdio")
""")
    nobody, err = os.pipe()
    os.close(nobody)
    s = Server([sys.executable, str(program)], {}, stderr=err)
    os.close(err)
    s.send(request(1, "tools/call", modern({"name": "t", "arguments": {}})))
    assert s.until(1, timeout=20)["result"]["content"] == [{"type": "text", "text": "Error executing tool t"}]
    s.end()


def test_a_schema_it_cannot_check_stops_the_start(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"t": {"type": "object", "properties": {"a": {"type": "number"}}}}))
    server = stdio_mcp.MCPServer("x", instructions="", schemas=str(f))
    with pytest.raises(ValueError, match="can't check"):
        @server.tool(description="")
        def t(a):
            return ""
