"""A small MCP server over stdio, with only the standard library, for tools that take plain arguments and
return a string.

It stands in for `mcp.server.mcpserver.MCPServer` (mcp 2.3), whose import costs seconds of CPU and tens of MB
in every process: a program can use either with the same tool functions. What a client sees is the same: the
handshake protocol (2024-11-05 to 2025-11-25) and the one without a handshake (2026-07-28), the tools and
their schemas, how arguments are converted, and every error text. The schemas are not derived here: they come
from a file made with the mcp library, {tool name: input schema}.

This file is shared between projects and is the same in each: change it in all of them or in none.
Left out: resources, prompts (both lists are empty), structured output, progress, async tools. Some malformed
requests that the library refuses, such as a tools/call with a wrong type in a field this file doesn't use, are
served here.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading

PYDANTIC = "2.14"  # the version in the links of pydantic's error texts; change it when the library's changes
HANDSHAKE = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MODERN = "2026-07-28"
_META = "io.modelcontextprotocol/"
_VERSION, _CAPS, _CLIENT = _META + "protocolVersion", _META + "clientCapabilities", _META + "clientInfo"
_EMPTY = {"resources/list": "resources", "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}


class ToolError(Exception):
    """Raised by a tool: its text goes to the caller as the tool's (error) result."""


def Field(description: str | None = None) -> str | None:
    """Stands in for pydantic's Field in an annotation. The description itself comes from the schema file."""
    return description


class _Error(Exception):
    """A JSON-RPC error."""

    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.error = {"code": code, "message": message}
        if data is not None:
            self.error["data"] = data


def _invalid() -> _Error:
    return _Error(-32602, "Invalid request parameters", "")


# ---------------------------------------------------------------- arguments, as pydantic checks them

_INT = re.compile(r"([+-]?)([0-9]+(?:_[0-9]+)*)(?:\.0+)?\Z")
_SPACE = "\t\n\x0b\x0c\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(map(chr, range(0x2000, 0x200b)))
_BOOLS = {"0": False, "off": False, "f": False, "false": False, "n": False, "no": False,
          "1": True, "on": True, "t": True, "true": True, "y": True, "yes": True}
_MISSING = object()
_TOO_BIG = "Unable to parse input string as an integer, exceeded maximum size"


def _shown(value) -> str:
    """A value in an error text: its repr, cut in the middle to about 50 bytes of whole characters."""
    text = repr(value)
    raw = text.encode("utf-8", "replace")
    if len(raw) <= 50:
        return text
    return raw[:25].decode("utf-8", "ignore") + "..." + raw[-24:].decode("utf-8", "ignore")


class _Bad(Exception):
    def __init__(self, loc: tuple, kind: str, message: str, value):
        super().__init__(message)
        self.problems = [(loc, kind, message, value)]


def _integer(v, loc):
    if isinstance(v, (bool, int)):
        return int(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise _Bad(loc, "finite_number", "Input should be a finite number", v)
        if not v.is_integer():
            raise _Bad(loc, "int_from_float", "Input should be a valid integer, got a number with a fractional part", v)
        if not -2.0 ** 63 < v < 2.0 ** 63:
            raise _Bad(loc, "int_parsing_size", _TOO_BIG, v)
        return int(v)
    if isinstance(v, str):
        m = _INT.match(v.strip(_SPACE))
        if m:
            digits = m.group(2).replace("_", "").lstrip("0") or "0"
            if len(digits) > 4300:  # what Python converts at most
                raise _Bad(loc, "int_parsing_size", _TOO_BIG, v)
            return int(m.group(1) + digits)
        raise _Bad(loc, "int_parsing", "Input should be a valid integer, unable to parse string as an integer", v)
    raise _Bad(loc, "int_type", "Input should be a valid integer", v)


def _boolean(v, loc):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.lower() in _BOOLS:
        return _BOOLS[v.lower()]
    low = -2 ** 63 - isinstance(v, int)  # a float at the very edge counts as too big
    if isinstance(v, str) or (isinstance(v, (int, float)) and low < v < 2 ** 63 and v == int(v)):
        raise _Bad(loc, "bool_parsing", "Input should be a valid boolean, unable to interpret input", v)
    raise _Bad(loc, "bool_type", "Input should be a valid boolean", v)


def _check(schema: dict, v, loc: tuple):
    """v as the type its schema names, or _Bad."""
    if "anyOf" in schema:  # a type, or null
        return None if v is None else _check(schema["anyOf"][0], v, loc)
    kind = schema.get("type")
    if kind is None:  # anything
        return v
    if kind == "string":
        if isinstance(v, str):
            return v
        raise _Bad(loc, "string_type", "Input should be a valid string", v)
    if kind == "integer":
        return _integer(v, loc)
    if kind == "boolean":
        return _boolean(v, loc)
    if kind == "object":
        if isinstance(v, dict):
            return v
        raise _Bad(loc, "dict_type", "Input should be a valid dictionary", v)
    if not isinstance(v, list):
        raise _Bad(loc, "list_type", "Input should be a valid list", v)
    out, problems = [], []
    for i, item in enumerate(v):
        try:
            out.append(_check(schema["items"], item, loc + (i,)))
        except _Bad as e:
            problems += e.problems
    if problems:
        bad = _Bad((), "", "", None)
        bad.problems = problems
        raise bad
    return out


def _supported(schema: dict) -> bool:
    """Whether _check knows this schema (told at start, not at a call)."""
    if "anyOf" in schema:
        return len(schema["anyOf"]) == 2 and schema["anyOf"][1] == {"type": "null"} and _supported(schema["anyOf"][0])
    known = {"title", "description", "default", "type"}
    kind = schema.get("type")
    if kind == "array":
        return set(schema) <= known | {"items"} and _supported(schema["items"])
    if kind == "object":
        return set(schema) <= known | {"additionalProperties"} and schema.get("additionalProperties") is True
    return set(schema) <= known and kind in (None, "string", "integer", "boolean")


def arguments(tool: str, schema: dict, given: dict) -> dict:
    """The tool's arguments, checked and converted; ToolError with pydantic's text when they don't fit.
    Unknown ones are ignored, and the function's own defaults fill in what is left out."""
    given = dict(given)
    out, problems = {}, []
    for name, want in schema["properties"].items():
        v = given.get(name, _MISSING)
        if isinstance(v, str) and want.get("type") != "string":
            try:  # some clients send a list or an object as a string of JSON
                parsed = json.loads(v)
                if not isinstance(parsed, (str, int, float)):
                    v = given[name] = parsed
            except (ValueError, RecursionError):
                pass
    for name, want in schema["properties"].items():
        v = given.get(name, _MISSING)
        if v is _MISSING:
            if name in schema.get("required", ()):
                problems.append(((name,), "missing", "Field required", given))
            continue
        try:
            out[name] = _check(want, v, (name,))
        except _Bad as e:
            problems += e.problems
    if not problems:
        return out
    lines = [f"{len(problems)} validation error{'s' if len(problems) > 1 else ''} for {tool}Arguments"]
    for loc, kind, message, value in problems:
        lines += [".".join(str(x) for x in loc),
                  f"  {message} [type={kind}, input_value={_shown(value)}, input_type={type(value).__name__}]",
                  f"    For further information visit https://errors.pydantic.dev/{PYDANTIC}/v/{kind}"]
    raise ToolError("\n".join(lines))


# ---------------------------------------------------------------- the server

def _key(request_id):
    """A cancel may name request 7 as "7"."""
    if isinstance(request_id, str):
        try:
            return int(request_id)
        except ValueError:
            pass
    return request_id


def _meta_ok(params: dict) -> bool:
    meta = params.get("_meta")
    if meta is None:
        return True
    if not isinstance(meta, dict):
        return False
    token = meta.get("progressToken", 0)
    return isinstance(token, (str, int)) or (isinstance(token, float) and token.is_integer())


def _implementation(v) -> bool:
    return isinstance(v, dict) and isinstance(v.get("name"), str) and isinstance(v.get("version"), str)


class MCPServer:
    def __init__(self, name: str, instructions: str, schemas: str):
        self.name, self.instructions = name, instructions
        with open(schemas, encoding="utf-8") as f:
            self._schemas = json.load(f)
        self._tools: dict = {}  # name -> (function, description)
        self._lock = threading.Lock()  # for the output and the two tables below
        self._running: dict = {}  # request -> its newest call, so a cancel finds it
        self._gone = False  # the client has left: no more answers
        self._listening: dict = {}  # request -> its id: a stream of changes that never come
        self._out = None
        self._modern: bool | None = None  # decided by the client's first request
        self._ready = False  # handshake done

    def tool(self, *, description: str, structured_output: bool = False):
        if structured_output:
            raise ValueError("structured output is not supported")

        def register(fn):
            schema = self._schemas[fn.__name__]
            if not all(_supported(p) for p in schema["properties"].values()):
                raise ValueError(f"{fn.__name__}: a type this server can't check")
            self._tools[fn.__name__] = (fn, description)
            return fn
        return register

    # ---- requests

    def _tool_list(self, params) -> dict:
        return {"tools": [{"name": n, "description": d, "inputSchema": self._schemas[n]}
                          for n, (_, d) in self._tools.items()]}

    def _call(self, name: str, given: dict) -> dict:
        def result(text, error):
            return {"content": [{"type": "text", "text": text}], "isError": error}
        if name not in self._tools:
            return result(f"Unknown tool: {name}", True)
        try:
            text = self._tools[name][0](**arguments(name, self._schemas[name], given))
            if not isinstance(text, str):
                raise TypeError("a tool returns a string")
            return result(text, False)
        except ToolError as e:
            return result(f"Error executing tool {name}: {e}", True)
        except Exception as e:  # the caller gets no detail of a crash, and stderr only its kind
            try:
                print(f"{self.name}: tool {name} raised {type(e).__name__}", file=sys.stderr)
            except OSError:
                pass  # nobody reads stderr any more; the caller still gets its answer
            return result(f"Error executing tool {name}", True)

    def _capabilities(self, modern: bool) -> dict:
        return {"prompts": {"listChanged": modern}, "resources": {"listChanged": modern, "subscribe": modern},
                "tools": {"listChanged": modern}}

    def _initialize(self, params: dict) -> dict:
        version = params.get("protocolVersion")
        if not (isinstance(version, str) and isinstance(params.get("capabilities"), dict)
                and _implementation(params.get("clientInfo"))):
            raise _invalid()
        self._ready = True
        return {"protocolVersion": version if version in HANDSHAKE else HANDSHAKE[-1],
                "capabilities": self._capabilities(False), "serverInfo": {"name": self.name, "version": ""},
                "instructions": self.instructions}

    def _envelope(self, method: str, params: dict | None) -> None:
        """Without a handshake, each request says which protocol it speaks."""
        if method == "initialize":
            data: dict = {"supported": [MODERN]}
            if isinstance((params or {}).get("protocolVersion"), str):
                data["requested"] = params["protocolVersion"]
            raise _Error(-32022, f"connection is serving the {MODERN} protocol; the initialize handshake is not "
                                 "accepted", data)
        meta = (params or {}).get("_meta")
        if not isinstance(meta, dict):
            raise _Error(-32602, f"params._meta must be an object carrying the required '{_VERSION}' and '{_CAPS}' "
                                 "envelope keys")
        missing = [k for k in (_VERSION, _CAPS) if k not in meta]
        if missing:
            raise _Error(-32602, f"params._meta is missing the required envelope key(s): {', '.join(missing)}")
        version = meta[_VERSION]
        if not isinstance(version, str):
            raise _Error(-32602, "the protocol-version envelope value must be a string")
        if version != MODERN:
            raise _Error(-32022, "Unsupported protocol version", {"supported": [MODERN], "requested": version})
        if not isinstance(meta[_CAPS], dict) or not (meta.get(_CLIENT) is None or _implementation(meta[_CLIENT])):
            raise _invalid()

    def _answer(self, method: str, params: dict | None):
        """The result of a request, or None when it is answered later (a tool call) or never (a listen)."""
        modern = self._modern
        if modern:
            self._envelope(method, params)
        elif method != "initialize" and isinstance((params or {}).get("_meta"), dict) and _VERSION in params["_meta"]:
            raise _Error(-32600, "this connection serves the handshake protocol era; requests carrying the "
                                 f"{MODERN} envelope are not accepted on it")
        p = params or {}
        served = {"tools/list", "tools/call", "resources/read", "prompts/get", *_EMPTY}
        served |= {"server/discover", "subscriptions/listen"} if modern else {"initialize", "ping"}
        if method not in served:
            raise _Error(-32601, "Method not found", method)
        if not _meta_ok(p):
            raise _invalid()
        if method == "initialize":
            return self._initialize(p)
        if method == "ping":
            return {}
        if not modern and not self._ready:
            raise _invalid()
        if method in ("tools/list", *_EMPTY):
            if not (p.get("cursor") is None or isinstance(p["cursor"], str)):
                raise _invalid()
            return self._tool_list(p) if method == "tools/list" else {_EMPTY[method]: []}
        if method == "server/discover":
            return {"supportedVersions": [MODERN], "capabilities": self._capabilities(True),
                    "instructions": self.instructions}
        if method == "resources/read":
            if not isinstance(p.get("uri"), str):
                raise _invalid()
            raise _Error(-32602, f"Unknown resource: {p['uri']}", {"uri": p["uri"]})
        if method == "prompts/get":
            if not isinstance(p.get("name"), str):
                raise _invalid()
            raise _Error(-32603, "Internal server error") if modern else _Error(0, f"Unknown prompt: {p['name']}")
        if method == "subscriptions/listen":
            if not isinstance(p.get("notifications"), dict):
                raise _invalid()
        elif not (isinstance(p.get("name"), str) and (p.get("arguments") is None or isinstance(p["arguments"], dict))):
            raise _invalid()
        return None

    # ---- the wire

    def _write(self, message: dict) -> None:
        """With the lock held: one message, whole."""
        data = json.dumps(message, separators=(",", ":")).encode() + b"\n"
        try:
            self._out.write(data)
            self._out.flush()
        except (OSError, ValueError):
            pass  # the client is gone; the end of stdin will say so

    def _result(self, method: str, result: dict) -> dict:
        if not self._modern:
            return result
        extra: dict = {"resultType": "complete", "_meta": {_META + "serverInfo": {"name": self.name, "version": ""}}}
        if method in ("server/discover", "tools/list", *_EMPTY):
            extra.update(ttlMs=0, cacheScope="private")
        return {**result, **extra}

    def _run_call(self, rid, call: threading.Event, params: dict) -> None:
        result = self._result("tools/call", self._call(params["name"], params.get("arguments") or {}))
        with self._lock:
            if self._running.get(_key(rid)) is call:  # not a newer call with the same id
                del self._running[_key(rid)]
            if not (call.is_set() or self._gone):
                self._write({"jsonrpc": "2.0", "id": rid, "result": result})

    def _request(self, rid, method: str, params: dict | None) -> None:
        if self._modern is None:
            meta = (params or {}).get("_meta")
            self._modern = method != "initialize" and isinstance(meta, dict) and _VERSION in meta
        try:
            result = self._answer(method, params)
            reply = None if result is None else {"result": self._result(method, result)}
        except _Error as e:
            reply = {"error": e.error}
        if reply is not None:
            with self._lock:
                self._write({"jsonrpc": "2.0", "id": rid, **reply})
        elif method == "tools/call":
            call = threading.Event()  # set: cancelled, never answered
            with self._lock:
                self._running[_key(rid)] = call
            # Its own thread, so a call that waits doesn't hold up the others. Not a daemon: when the client
            # leaves, a call that is under way still finishes its work.
            threading.Thread(target=self._run_call, args=(rid, call, params)).start()
        else:
            asked = params["notifications"]
            honored = {k: True for k in ("toolsListChanged", "promptsListChanged", "resourcesListChanged")
                       if asked.get(k) is True}
            if asked.get("resourceSubscriptions"):
                honored["resourceSubscriptions"] = asked["resourceSubscriptions"]
            with self._lock:
                self._listening[_key(rid)] = rid
                self._write({"jsonrpc": "2.0", "method": "notifications/subscriptions/acknowledged",
                             "params": {"_meta": {_META + "subscriptionId": rid}, "notifications": honored}})

    def _notified(self, method: str, params: dict | None) -> None:
        if method == "notifications/initialized":
            self._ready = True
        elif method == "notifications/cancelled":
            with self._lock:
                rid = (params or {}).get("requestId")
                if isinstance(rid, (str, int)) and not isinstance(rid, bool):  # True would be request 1
                    if call := self._running.pop(_key(rid), None):
                        call.set()
                    self._listening.pop(_key(rid), None)

    def _line(self, line: bytes) -> None:
        """One message. What isn't one is dropped, as there is no id to answer to."""
        try:
            m = json.loads(line.decode("utf-8", "replace"))
            json.dumps(m, ensure_ascii=False).encode()  # half a character (a lone surrogate) isn't JSON text
        except (ValueError, RecursionError):
            return
        if not isinstance(m, dict) or m.get("jsonrpc") != "2.0" or not isinstance(m.get("method"), str):
            return
        if isinstance(m.get("error"), dict):  # a reply, though this server never asks
            return
        params = m.get("params")
        if not (params is None or isinstance(params, dict)):
            return
        rid = m.get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool):
            self._request(rid, m["method"], params)
        else:
            self._notified(m["method"], params)

    def run(self, transport: str = "stdio") -> None:
        """Serve until stdin ends. Meanwhile file 1 is stderr, so a stray print can't break into a message,
        and file 0 is empty."""
        if transport != "stdio":
            raise ValueError("only stdio")
        source, sink = os.dup(0), os.dup(1)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        os.dup2(2, 1)
        self._out = os.fdopen(sink, "wb")
        try:
            with os.fdopen(source, "rb") as lines:
                for line in lines:
                    self._line(line)
        except KeyboardInterrupt:
            pass
        with self._lock:
            self._gone = True
            for rid in self._listening.values():
                self._write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Connection closed"}})
            self._listening.clear()
