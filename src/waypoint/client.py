"""A small client for Waypoint's HTTP API, for the deliverer, the MCP server and `wp`.

Standard library only. The token is read from a file and only ever sent in the Authorization
header; it never appears in an error message or a log line. Redirects are never followed, so the
token can't be sent on to another address.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request


class Unavailable(Exception):
    """Waypoint could not be reached (down, refused, timed out). The message is always the same."""

    def __init__(self):
        super().__init__("Waypoint unavailable")


class ApiFailure(Exception):
    """Waypoint answered with an error in the contract's shape."""

    def __init__(self, status: int, code: str, message: str, field: str | None = None,
                 cycle: list[str] | None = None):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.field = field
        self.cycle = cycle


MAX_ANSWER = 8 * 1024 * 1024  # Waypoint's own answers are far smaller; more is not Waypoint


def read_token(path: str) -> str:
    """The token in PATH. A file other users may read works, with a warning on stderr (never stdout:
    the MCP server speaks its protocol there)."""
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        mode = os.fstat(f.fileno()).st_mode
        token = f.read().strip()
    if not token:
        raise ValueError("the token file is empty")
    if not all("!" <= ch <= "~" for ch in token):  # never quote it: it would land in logs
        raise ValueError("the token file must hold just the token, on one line (visible ASCII, no spaces)")
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"waypoint: warning: the token file {path} can be read by other users; "
              f"make it private (chmod 600)", file=sys.stderr)
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Waypoint never redirects: a redirect means the URL points elsewhere, and following it would
    send the token there too. The 3xx answer comes back as an error instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No proxy either, whatever the environment says (http_proxy and the like): the token goes to
# Waypoint's own URL and nowhere else.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class WaypointClient:
    def __init__(self, url: str, token: str, timeout: float = 30):
        self.base = url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def __repr__(self) -> str:  # never show the token
        return f"WaypointClient({self.base!r})"

    @classmethod
    def from_token_file(cls, url: str, token_file: str, timeout: float = 30) -> "WaypointClient":
        return cls(url, read_token(token_file), timeout)

    def request(self, method: str, path: str, body=None, query: dict | None = None, timeout: float | None = None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as resp:
                payload = resp.read(MAX_ANSWER + 1)
                missing = resp.length  # of its Content-Length; None without one
                chunked = resp.chunked
            if len(payload) > MAX_ANSWER:
                raise ApiFailure(200, "invalid", f"the answer is larger than {MAX_ANSWER >> 20} MiB; narrow the request")
            # read(n) says nothing when the connection drops early. "No body" counts only when the
            # answer said so: with nothing at all, even its headers may have been cut off.
            if missing or (missing is None and not chunked and not payload):
                raise Unavailable()
        except urllib.error.HTTPError as e:
            raise self._failure(e) from None
        except (urllib.error.URLError, OSError, socket.timeout, http.client.HTTPException):
            raise Unavailable() from None  # HTTPException: an answer that isn't HTTP at all
        try:
            return json.loads(payload) if payload else None
        except ValueError:
            raise Unavailable() from None

    @staticmethod
    def _failure(e: urllib.error.HTTPError) -> Exception:
        if 300 <= e.code < 400:
            return ApiFailure(e.code, "invalid", f"HTTP {e.code}: Waypoint doesn't redirect; check the URL")
        # Any 5xx is "try again later", whatever its body says: waypointd answers a busy database (503)
        # and an unexpected error (500) in the contract's shape with code `unavailable`, and a caller
        # that took those as a refusal would give up on what it should retry (a deliverer's ack).
        if e.code >= 500:
            return Unavailable()
        try:
            err = json.loads(e.read(65536))["error"]
            return ApiFailure(e.code, err["code"], err["message"], err.get("field"), err.get("cycle"))
        except Exception:
            return ApiFailure(e.code, "invalid", f"HTTP {e.code}")
