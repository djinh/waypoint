"""The HTTP API over a real server on 127.0.0.1: tokens, status codes, and every response in the contract's shape."""

from __future__ import annotations

import asyncio
import json

import pytest

from waypoint.api import ErrorGuard, create_app
from waypoint.schema import validator


def valid(name: str, body) -> None:
    errors = list(validator(name).iter_errors(body))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors[:3]]


ROUTES = [
    ("GET", "/v1/items"),
    ("POST", "/v1/items"),
    ("GET", "/v1/items/W-1"),
    ("PATCH", "/v1/items/W-1"),
    ("GET", "/v1/tracks"),
    ("PUT", "/v1/tracks/release"),
    ("GET", "/v1/views/timeline"),
    ("GET", "/v1/views/for/alice"),
    ("GET", "/v1/no-such-endpoint"),
    ("GET", "/"),
]


def test_health_needs_no_token(server):
    status, body, _ = server("GET", "/v1/health")
    assert status == 200
    valid("Health", body)


@pytest.mark.parametrize("method,path", ROUTES)
def test_no_token_no_data(server, tokens, method, path):
    for headers in ({}, {"Authorization": "Bearer not-a-token"}, {"Authorization": f"Basic {tokens['alice']}"}):
        status, body, _ = server(method, path, body={} if method in ("POST", "PATCH", "PUT") else None,
                                 headers=headers)
        assert status == 401, (method, path, headers)
        assert body == {"error": {"code": "unauthorized", "message": "a valid token is needed"}}


def test_token_in_query_string_is_ignored(server, tokens):
    status, _, _ = server("GET", f"/v1/items?token={tokens['alice']}")
    assert status == 401


def test_retired_client_is_refused(server, store, tokens):
    store.retire_client("agent-c")
    assert server("GET", "/v1/items", tokens["agent-c"])[0] == 401


def test_item_round_trip(server, tokens, tracks):
    status, item, headers = server("POST", "/v1/items", tokens["agent-a"], {
        "track": "release", "title": "Production release of 2.4", "label": "production release",
        "kind": "task", "due_at": "2026-03-12T18:00:00+01:00",
        "links": [{"url": "https://git.example.org/acme/app/issues/12", "label": "#12"}]})
    assert status == 201, item
    valid("Item", item)
    assert headers["location"] == f"/v1/items/{item['id']}"
    assert item["due_at"] == "2026-03-12T17:00:00Z"
    status, detail, _ = server("GET", f"/v1/items/{item['id']}", tokens["pages"])
    assert status == 200
    valid("ItemDetail", detail)
    assert detail["history"][0]["event"] == "created"
    status, patched, _ = server("PATCH", f"/v1/items/{item['id']}", tokens["agent-a"],
                                {"state": "running", "note": "deploying", "if_version": 1})
    assert status == 200 and patched["state"] == "running" and patched["version"] == 2
    valid("Item", patched)
    status, listed, _ = server("GET", "/v1/items?owner=agent-a&state=running", tokens["pages"])
    assert status == 200 and [i["id"] for i in listed["items"]] == [item["id"]] and not listed["truncated"]


def test_errors_are_in_the_contracts_shape(server, tokens, tracks):
    secret_value = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    cases = [
        ("POST", "/v1/items", {"track": "release", "title": "x", "kind": "task", "colour": secret_value}, 400, "invalid", "colour"),
        ("POST", "/v1/items", {"track": "release", "title": "x" * 81, "kind": "task"}, 400, "invalid", "title"),
        ("POST", "/v1/items", {"track": "release", "kind": "task"}, 400, "invalid", "title"),
        ("POST", "/v1/items", {"track": "release", "title": "x", "kind": "task", "due_at": "2026-03-12T17:00:00"}, 400, "invalid", "due_at"),
        ("POST", "/v1/items", {"track": "release", "title": secret_value, "kind": "task"}, 422, "content", "title"),
        ("POST", "/v1/items", {"track": "nope", "title": "x", "kind": "task"}, 400, "invalid", "track"),
        ("GET", "/v1/items/W-999", None, 404, "not_found", None),
        ("GET", "/v1/items/nonsense", None, 404, "not_found", None),
        ("GET", "/v1/items?colour=red", None, 400, "invalid", "colour"),
        ("GET", "/v1/items?state=late", None, 400, "invalid", "state"),
        ("GET", "/v1/items?limit=0", None, 400, "invalid", "limit"),
        ("GET", "/v1/items?changed_since=yesterday", None, 400, "invalid", "changed_since"),
        ("GET", "/v1/views/for/agent-a", None, 404, "not_found", None),
        ("GET", "/v1/views/for/nobody", None, 404, "not_found", None),
        ("GET", "/v1/views/timeline?from=2026-03-10T00:00:00Z&to=2026-03-09T00:00:00Z", None, 400, "invalid", "to"),
        ("DELETE", "/v1/items/W-1", None, 405, "method_not_allowed", None),
        ("GET", "/v1/elsewhere", None, 404, "not_found", None),
    ]
    for method, path, body, status, code, field in cases:
        got, out, _ = server(method, path, tokens["agent-a"], body)
        assert (got, out["error"]["code"]) == (status, code), (method, path, out)
        assert out["error"].get("field") == field, (path, out)
        valid("Error", out)
        assert secret_value not in str(out)


def test_malformed_bodies(server, tokens, tracks):
    for raw in (b"not json", b"[1, 2]", b"\xff\xfe"):
        status, out, _ = server("POST", "/v1/items", tokens["agent-a"], raw=raw)
        assert status == 400 and out["error"]["code"] == "invalid"
    big = b'{"note": "' + b"x" * 70_000 + b'"}'
    status, out, _ = server("POST", "/v1/items", tokens["agent-a"], raw=big)
    assert status == 400 and out["error"]["message"] == "body: too large"


def test_roles_over_http(server, tokens, tracks, mk):
    it = mk("agent-a", "Someone's item")
    assert server("GET", "/v1/items", tokens["pages"])[0] == 200
    assert server("POST", "/v1/items", tokens["pages"], {"track": "release", "title": "x", "kind": "task"})[0] == 403
    assert server("PATCH", f"/v1/items/{it['id']}", tokens["agent-b"], {"note": "x"})[0] == 403
    for path in ("/v1/items", f"/v1/items/{it['id']}", "/v1/tracks", "/v1/views/timeline", "/v1/views/for/alice"):
        status, out, _ = server("GET", path, tokens["host-1"])
        assert status == 403 and out["error"]["code"] == "forbidden", path


def test_loop_and_version_conflict(server, tokens, mk):
    a = mk("agent-a", "A")
    b = mk("agent-a", "B", waits_on=[{"item": a["id"]}])
    status, out, _ = server("PATCH", f"/v1/items/{a['id']}", tokens["agent-a"], {"waits_on": [{"item": b["id"]}]})
    assert status == 409 and out["error"]["code"] == "loop" and out["error"]["cycle"] == [a["id"], b["id"], a["id"]]
    valid("Error", out)
    status, out, _ = server("PATCH", f"/v1/items/{a['id']}", tokens["agent-a"], {"note": "x", "if_version": 7})
    assert status == 409 and out["error"]["code"] == "version_conflict"


def test_tracks_over_http(server, tokens):
    status, t, _ = server("PUT", "/v1/tracks/release", tokens["agent-a"],
                          {"title": "Release 2.4", "lead": "agent-a", "order": 10})
    assert status == 200
    valid("Track", t)
    status, out, _ = server("PUT", "/v1/tracks/release", tokens["agent-b"], {"title": "Mine"})
    assert status == 403
    status, out, _ = server("PUT", "/v1/tracks/Bad_Id", tokens["agent-a"], {"title": "x"})
    assert status == 400
    status, out, _ = server("GET", "/v1/tracks", tokens["pages"])
    assert status == 200 and [x["id"] for x in out["tracks"]] == ["release"]


def test_views_over_http(server, tokens, mk):
    q = mk("alice", "Choose the strategy", caller="agent-b", kind="decision", question={"text": "Which?"})
    mk("agent-b", "Migration tool", track="infra", waits_on=[{"item": q["id"]}])
    status, tl, _ = server("GET", "/v1/views/timeline", tokens["pages"])
    assert status == 200
    valid("TimelineView", tl)
    assert tl["tz"] == "Europe/Paris" and len(tl["items"]) == 2 and len(tl["edges"]) == 1
    status, fv, _ = server("GET", "/v1/views/for/alice", tokens["pages"])
    assert status == 200
    valid("ForView", fv)
    assert fv["entries"][0]["id"] == q["id"] and fv["entries"][0]["unblocks"][0]["depth"] == 1
    status, tl, _ = server("GET", "/v1/views/timeline?track=infra", tokens["pages"])
    assert status == 200
    # the blocker from the other track comes along, with its track
    assert {i["id"] for i in tl["items"]} == {q["id"], "W-2"}
    assert {t["id"] for t in tl["tracks"]} == {"infra", "release"}


@pytest.mark.parametrize("query, field", [
    ("track=", "track"), ("track=,", "track"),
    ("from=2026-03-19T09:30:01Z", "from"),  # to defaults to now plus 9 days
    ("to=2026-03-07T09:29:59Z", "to"),  # from defaults to now minus 3 days
    ("from=2026-03-10T00:00:00Z&to=2026-03-09T00:00:00Z", "to"),
])
def test_an_empty_track_filter_or_an_inverted_window_is_refused(server, tokens, tracks, query, field):
    status, out, _ = server("GET", f"/v1/views/timeline?{query}", tokens["pages"])
    assert (status, out["error"]["code"], out["error"]["field"]) == (400, "invalid", field)


@pytest.mark.parametrize("query", ["from=2026-03-19T09:30:00Z", "to=2026-03-07T09:30:00Z"])
def test_a_window_may_start_or_end_at_the_others_default(server, tokens, tracks, query):
    assert server("GET", f"/v1/views/timeline?{query}", tokens["pages"])[0] == 200


def test_archived_tracks_only_when_named(server, tokens, tracks):
    assert server("PUT", "/v1/tracks/old", tokens["alice"], {"title": "Old", "archived": True})[0] == 200
    for query, expected in (("", {"infra", "release"}), ("?track=old", {"old"}), ("?track=old,infra", {"old", "infra"})):
        status, tl, _ = server("GET", f"/v1/views/timeline{query}", tokens["pages"])
        assert status == 200 and {t["id"] for t in tl["tracks"]} == expected, query


def test_internal_errors_log_the_type_only(server, store, tokens, capfd, caplog):
    """An unexpected error answers 500 in the contract's shape; its message never reaches a log."""

    def broken(*a, **kw):
        raise ValueError("value from a request: hunter2")

    store.tracks = broken
    status, out, _ = server("GET", "/v1/tracks", tokens["alice"])
    assert status == 500 and out == {"error": {"code": "unavailable", "message": "internal error"}}
    # the server logs after the answer is sent: wait for Waypoint's own line, then look at every log
    import time
    deadline = time.monotonic() + 5
    while "internal error on GET /v1/tracks: ValueError" not in caplog.text and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.2)  # room for anything else the server would log after it
    assert "internal error on GET /v1/tracks: ValueError" in caplog.text
    err = capfd.readouterr().err
    assert "hunter2" not in caplog.text + err
    assert "Traceback" not in caplog.text + err


# ---------------------------------------------------------------- query parameters, bodies, startup
def test_query_parameters_given_twice_or_not_true_or_false(server, tokens):
    for query, field in (("owner=agent-a&owner=agent-b", "owner"), ("late=maybe", "late"), ("late=", "late")):
        status, out, _ = server("GET", f"/v1/items?{query}", tokens["pages"])
        assert (status, out["error"]["code"], out["error"]["field"]) == (400, "invalid", field), query


def test_true_and_false_filters(server, store, tokens, mk):
    late = mk("agent-a", "Late", due_at="2026-03-10T09:00:00Z")
    fine = mk("agent-a", "Fine")
    for value, expected in (("true", late), ("1", late), ("false", fine), ("0", fine)):
        status, out, _ = server("GET", f"/v1/items?late={value}", tokens["pages"])
        assert status == 200 and [i["id"] for i in out["items"]] == [expected["id"]], value


def test_state_all_lists_closed_items_too(server, store, tokens, mk, who):
    done, still_open = mk("agent-a", "Done"), mk("agent-a", "Open")
    store.patch_item(who("agent-a"), done["id"], {"state": "done"})

    def listed(query):
        status, out, _ = server("GET", f"/v1/items{query}", tokens["pages"])
        assert status == 200
        return [i["id"] for i in out["items"]]

    assert listed("") == [still_open["id"]]
    assert listed("?state=all") == [done["id"], still_open["id"]]
    assert server("GET", "/v1/items?state=,", tokens["pages"])[0] == 400  # no state at all is not "all"


def test_changed_since_without_state_lists_every_state(server, store, tokens, mk, who):
    """The contract: changed_since covers any state, so a page that syncs by time sees items close."""
    done, still_open = mk("agent-a", "Done"), mk("agent-a", "Open")
    store.patch_item(who("agent-a"), done["id"], {"state": "done"})

    def listed(query):
        status, out, _ = server("GET", f"/v1/items{query}", tokens["pages"])
        assert status == 200
        return [i["id"] for i in out["items"]]

    since = "changed_since=2026-03-01T00:00:00Z"
    assert listed(f"?{since}") == [done["id"], still_open["id"]]
    assert listed(f"?{since}&state=next") == [still_open["id"]]  # an explicit state still filters


def test_a_large_body_without_a_length_is_refused(server, store, tokens, tracks):
    """A chunked body names no length up front, so it is counted as it arrives."""
    import http.client

    conn = http.client.HTTPConnection(server.base.removeprefix("http://"), timeout=10)
    try:
        # just over the limit, in two chunks that are each under it
        chunks = [b'{"note": "' + b"x" * 40_000, b"x" * 26_000 + b'"}']
        conn.request("POST", "/v1/items", body=iter(chunks), encode_chunked=True,
                     headers={"Authorization": f"Bearer {tokens['agent-a']}", "Transfer-Encoding": "chunked"})
        resp = conn.getresponse()
        assert resp.status == 400
        assert json.loads(resp.read())["error"]["message"] == "body: too large"
    finally:
        conn.close()
    assert store.items() == []


def test_a_failing_first_pass_does_not_keep_the_app_from_serving(store, caplog):
    from waypoint.scheduler import Scheduler

    store.settings.pass_seconds = 0
    sched = Scheduler(store)
    calls = []

    def run_pass():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("value from an item: hunter2")

    sched.run_pass = run_pass
    app = create_app(store, scheduler=sched)

    async def run():
        async with app.router.lifespan_context(app):
            for _ in range(200):  # the loop goes on with the next pass
                if len(calls) > 1:
                    break
                await asyncio.sleep(0.02)

    asyncio.run(run())
    assert len(calls) > 1
    assert "first scheduler pass failed: ValueError" in caplog.text and "hunter2" not in caplog.text


@pytest.mark.parametrize("kind, raised", [("lifespan", True), ("http", False)])
def test_only_a_requests_error_is_swallowed(kind, raised):
    """An error while starting up must reach the server, or it would serve a broken app."""

    async def broken(scope, receive, send):
        raise RuntimeError("no")

    async def run():
        await ErrorGuard(broken)({"type": kind, "method": "GET", "path": "/"}, None, None)

    if raised:
        with pytest.raises(RuntimeError):
            asyncio.run(run())
    else:
        asyncio.run(run())


def test_text_must_be_valid_unicode(server, store, tokens, tracks):
    # "\ud800" is half of a surrogate pair: valid as a JSON escape, but not text UTF-8 can carry
    cases = [
        b'{"track": "release", "title": "x", "kind": "task", "links": [{"url": "https://e.org/", "label": "\\ud800"}]}',
        b'{"track": "release", "title": "x", "kind": "task", "links": [{"url": "https://e.org/\\udfff"}]}',
        b'{"track": "release", "title": "x", "kind": "decision", "owner": "alice", "question": {"text": "a\\ud83d"}}',
        b'{"track": "release", "title": "x", "kind": "task", "\\ud800": 1}',
    ]
    for raw in cases:
        status, out, _ = server("POST", "/v1/items", tokens["agent-a"], raw=raw)
        assert status == 400 and out["error"]["code"] == "invalid" and "Unicode" in out["error"]["message"], raw
    assert server("GET", "/v1/items?state=all", tokens["pages"])[1]["items"] == []  # nothing stored
    # a whole pair is an ordinary character
    status, item, _ = server("POST", "/v1/items", tokens["agent-a"],
                             raw=b'{"track": "release", "title": "x", "kind": "task", "note": "ok \\ud83d\\ude00"}')
    assert status == 201 and item["note"] == "ok \U0001F600"


def test_a_stored_unpaired_surrogate_does_not_break_reads(server, store, tokens, mk):
    # stored before the API refused it: answers still go out, with the value as a JSON escape
    item = mk("agent-a", "Old item", links=[{"url": "https://e.org/", "label": "\ud800"}])
    status, listed, _ = server("GET", "/v1/items", tokens["pages"])
    assert status == 200 and listed["items"][0]["links"][0]["label"] == "\ud800"
    status, detail, _ = server("GET", f"/v1/items/{item['id']}", tokens["pages"])
    assert status == 200
    assert server("GET", "/v1/views/timeline", tokens["pages"])[0] == 200


def test_deeply_nested_json_is_refused(server, tokens, tracks):
    raw = b'{"note": ' + b"[" * 20_000 + b"]" * 20_000 + b"}"
    status, out, _ = server("POST", "/v1/items", tokens["agent-a"], raw=raw)
    assert status == 400 and out["error"]["code"] == "invalid"


def test_times_before_the_year_1000_keep_four_digits(server, store, tokens, tracks):
    status, item, _ = server("POST", "/v1/items", tokens["agent-a"], {
        "track": "release", "title": "Odd wake", "kind": "task", "wake_at": "0001-01-01T00:00:00Z"})
    assert status == 201 and item["wake_at"] == "0001-01-01T00:00:00Z"
    status, got, _ = server("GET", f"/v1/items/{item['id']}", tokens["pages"])
    assert status == 200 and got["wake_at"] == "0001-01-01T00:00:00Z"
    # compared as text, a year 999 time is in the past, as it should be
    status, out, _ = server("PATCH", f"/v1/items/{item['id']}", tokens["agent-a"],
                            {"state": "running", "running_until": "0999-01-01T00:00:00Z"})
    assert status == 400 and out["error"]["field"] == "running_until", out
