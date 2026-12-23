"""waypoint-deliver: fetches this host's messages from Waypoint and hands each to its adapter.

    waypoint-deliver --config deliver.toml

One deliverer runs per host and user where recipients live. It long-polls Waypoint, keeps the
messages it is working on (and ignores them when they are handed out again), retries the ones
whose adapter can't deliver yet, and gives up after 30 minutes from the first hand-out with an
`undeliverable` confirmation, which Waypoint escalates. When Waypoint is down it backs off and
tries again; a host that slept simply picks up its queue when it wakes.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import tomllib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from .adapters import (BUSY, CLEARED, DELIVERED, MESSAGE_MODES, PENDING, RETRY, PushAdapter, TmuxAdapter,
                       Undeliverable, WebhookAdapter)
from .client import ApiFailure, Unavailable, WaypointClient, read_token

log = logging.getLogger("waypoint.deliver")

GIVE_UP_SECONDS = 30 * 60
# A recipient that is busy (a turn running) gets its message when the turn ends; give up only if it
# stays busy for this long (a session that never stops is worth telling the coordinator about).
BUSY_GIVE_UP_SECONDS = 4 * 3600
RETRY_SECONDS = 5
CLEARED_SECONDS = 60  # after the adapter cleared a line that wasn't taken
REMEMBER = 2000  # delivered ids kept, so a re-hand-out after a lost confirmation isn't delivered twice
FETCH_LIMIT = 50  # the server's default batch; a full batch may leave held messages out
SLEPT_SECONDS = 300  # wall-clock time that passed while the monotonic clock didn't: the machine slept


class ConfigError(ValueError):
    pass


@dataclass
class Pending:
    delivery: dict
    first_seen: float  # wall-clock seconds of the first hand-out we know of
    next_try: float = 0.0
    last_seen: float = 0.0  # when a fetch last handed it out (again)
    # When this process first tried it; the 4 hours count from here. Earlier hand-outs (another run
    # of the deliverer, or before the machine slept) say nothing about how busy the recipient was.
    first_try: float | None = None
    # When the recipient last became blocked (idle, but nothing can be typed), as this process saw
    # it; None while it is busy or before the first try.
    blocked_since: float | None = None
    ever_busy: bool = False
    # its last answer was PENDING: a line is typed and still being checked; never dropped then, or
    # the line could stay in the box and block the pane
    typing: bool = False

    def deadline(self) -> float:
        """When to give up: 4 hours after the first try at the latest, and 30 minutes after the
        recipient became blocked, if it is blocked now."""
        if self.first_try is None:
            return float("inf")
        overall = self.first_try + BUSY_GIVE_UP_SECONDS
        return overall if self.blocked_since is None else min(overall, self.blocked_since + GIVE_UP_SECONDS)


@dataclass
class Deliverer:
    client: WaypointClient
    adapters: dict  # recipient name -> adapter
    clock: object = time.time
    lease_seconds: int = 120
    pending: dict[str, Pending] = field(default_factory=dict)
    done: "OrderedDict[str, dict]" = field(default_factory=OrderedDict)  # id -> its confirmation (sent or not)
    unconfirmed: dict[str, dict] = field(default_factory=dict)  # id -> ack body still to send
    # Drop a held message the server stopped handing out (withdrawn: its item closed or changed).
    # It hands a held, unconfirmed message out again after every lease, so one missing for two
    # leases while fetches work is no longer wanted.
    track_withdrawn: bool = False
    # A monotonic clock, to notice that the machine slept (time.monotonic stops during a suspend,
    # the wall clock doesn't); after a sleep the waiting times start over.
    monotonic: object = None
    _polls_since: dict = field(default_factory=dict)  # id -> successful fetches without it
    _last_clocks: tuple | None = None

    # ------------------------------------------------------------------ one round
    def poll(self, wait: int) -> None:
        """Fetch (waiting up to `wait` seconds) and take in what came."""
        got = self.client.request("GET", "/v1/deliveries", query={"wait": wait}, timeout=wait + 15)
        self.lease_seconds = got.get("lease_seconds", self.lease_seconds)
        now = self.clock()
        seen = set()
        for d in got["deliveries"]:
            did = d["id"]
            seen.add(did)
            if did in self.done:
                # delivered already; only the confirmation got lost
                self.unconfirmed.setdefault(did, dict(self.done[did]))
                continue
            if did in self.pending:
                self.pending[did].delivery = d
                self.pending[did].last_seen = now
                continue
            # a message handed out before (attempt > 1) was first handed out about this long ago
            first = now - (d.get("attempt", 1) - 1) * self.lease_seconds
            self.pending[did] = Pending(d, first_seen=first, last_seen=now)
        if self.track_withdrawn and len(got["deliveries"]) < FETCH_LIMIT:
            self._drop_withdrawn(seen, now)

    def _drop_withdrawn(self, seen: set, now: float) -> None:
        """Held messages the server no longer hands out: withdrawn, so neither typed nor confirmed."""
        for did in list(self._polls_since):
            if did not in self.pending:  # settled meanwhile
                del self._polls_since[did]
        for did, p in list(self.pending.items()):
            if did in seen:
                self._polls_since.pop(did, None)
                continue
            self._polls_since[did] = self._polls_since.get(did, 0) + 1
            if p.typing:
                continue  # its line is being checked: let the adapter finish with it first
            if self._polls_since[did] >= 3 and now - p.last_seen > 2 * self.lease_seconds + 30:
                del self.pending[did]
                self._polls_since.pop(did, None)
                adapter = self.adapters.get(p.delivery["recipient"])
                if hasattr(adapter, "settled"):
                    adapter.settled(did)
                log.info("%s for %s (%s): withdrawn; dropped", did, p.delivery["recipient"], p.delivery["kind"])

    def _check_sleep(self, now: float) -> None:
        """After the machine slept, the waiting times start over: time asleep isn't time blocked."""
        if self.monotonic is None:
            return
        mono = self.monotonic()
        if self._last_clocks is not None:
            wall_was, mono_was = self._last_clocks
            if (now - wall_was) - (mono - mono_was) > SLEPT_SECONDS:
                log.info("the machine slept; waiting times start over for %d message(s)", len(self.pending))
                for p in self.pending.values():
                    p.first_try, p.blocked_since, p.ever_busy = None, None, False
                    p.next_try = 0.0
        self._last_clocks = (now, mono)

    def work(self) -> None:
        """Try every pending message that is due for a try; confirm what is settled."""
        for name, adapter in self.adapters.items():
            if hasattr(adapter, "tidy"):
                try:
                    adapter.tidy()  # e.g. a typed line that showed in a pane after it was reported
                except Exception as exc:  # an adapter bug must not stop the deliverer
                    log.error("adapter tidy failed for %s: %s", name, type(exc).__name__)
        now = self.clock()
        self._check_sleep(now)
        for did, p in list(self.pending.items()):
            if p.next_try > now and now < p.deadline():
                continue
            if p.first_try is None:
                p.first_try = now
            d = p.delivery
            adapter = self.adapters.get(d["recipient"])
            if adapter is None:
                result = Undeliverable("no adapter configured for this recipient")
            else:
                try:
                    result = adapter.deliver(d)
                except Exception as exc:  # an adapter bug must not stop the deliverer
                    log.error("adapter failed on %s: %s", did, type(exc).__name__)
                    result = RETRY
            p.typing = result == PENDING
            if result == PENDING:
                # sent, not confirmed yet: the adapter looks again next time (for a bounded while)
                p.next_try = now + RETRY_SECONDS
                continue
            if result in (BUSY, RETRY, CLEARED):
                if result == BUSY:
                    p.ever_busy, p.blocked_since = True, None
                elif p.blocked_since is None:
                    p.blocked_since = now
                if now >= p.deadline():
                    blocked_long = p.blocked_since is not None and now >= p.blocked_since + GIVE_UP_SECONDS
                    result = Undeliverable("no chance to deliver within 30 minutes" if blocked_long
                                           else "the recipient stayed busy for 4 hours")
                else:
                    p.next_try = now + (CLEARED_SECONDS if result == CLEARED else RETRY_SECONDS)
                    continue
            body = {"result": "delivered"} if result == DELIVERED else {"result": "undeliverable",
                                                                         "detail": result.reason}
            del self.pending[did]
            self._polls_since.pop(did, None)
            if hasattr(adapter, "settled"):
                adapter.settled(did)  # the adapter's summary of repeated cases for this message
            self._remember(did, body)
            self.unconfirmed[did] = body
            log.info("%s for %s (%s): %s", did, d["recipient"], d["kind"], body["result"])
        self.confirm()

    def confirm(self) -> None:
        for did, body in list(self.unconfirmed.items()):
            try:
                self.client.request("POST", f"/v1/deliveries/{did}/ack", body)
            except ApiFailure as e:
                if e.code in ("unauthorized", "rate_limited", "unavailable"):
                    log.warning("confirming %s refused for now: %s; trying again later", did, e.code)
                    return  # not this confirmation's fault: keep it, and the rest, for later
                if e.code != "not_found":
                    log.warning("confirming %s refused: %s", did, e.code)
            except Unavailable:
                return  # try the rest later
            del self.unconfirmed[did]

    def _remember(self, did: str, body: dict) -> None:
        self.done[did] = body  # the whole confirmation, so a re-sent one keeps its detail
        while len(self.done) > REMEMBER:
            self.done.popitem(last=False)

    # ------------------------------------------------------------------ the loop
    def run(self, stop=lambda: False, sleep=time.sleep) -> None:
        backoff = 1
        while not stop():
            try:
                self.poll(wait=RETRY_SECONDS if (self.pending or self.unconfirmed) else 60)
                backoff = 1
            except Unavailable:
                log.warning("Waypoint unavailable; trying again in %s s", backoff)
                self.work()  # messages already here can still go out
                sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            except ApiFailure as e:
                log.error("Waypoint refused the fetch: %s", e.code)
                sleep(60)
                continue
            self.work()


# ---------------------------------------------------------------------- configuration

# Every key a section may hold, so a typo is refused instead of loading silently.
WAYPOINT_KEYS = {"url", "token_file", "prefix", "message"}
ADAPTER_KEYS = {
    "tmux": {"adapter", "target", "socket", "prefix", "message"},
    "push": {"adapter", "url", "title", "priority"},
    "webhook": {"adapter", "url"},
}


def _header_text(name: str, key: str, value) -> None:
    """Push titles and priorities travel as HTTP headers, which carry Latin-1 only."""
    if not isinstance(value, str):
        raise ConfigError(f"recipient {name}: {key} must be text")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise ConfigError(f"recipient {name}: {key} must be Latin-1 text (it is sent as an HTTP header)") from None


def _text_value(where: str, value, spaces_ok: bool = False) -> str:
    """A setting that must be non-empty text without control characters, and without spaces unless
    spaces_ok (a path may hold them; a target or URL may not)."""
    if (not isinstance(value, str) or not value or any(ord(c) < 32 or c == "\x7f" for c in value)
            or (not spaces_ok and any(c.isspace() for c in value))):
        raise ConfigError(f"{where}: text without {'control characters' if spaces_ok else 'spaces'}")
    return value


def _http_url(where: str, value) -> str:
    _text_value(where, value)
    scheme, sep, rest = value.partition("://")
    if not sep or scheme not in ("http", "https") or not rest.split("/", 1)[0]:
        raise ConfigError(f"{where}: an http(s) URL with a host")
    return value


def build_adapters(recipients: dict, prefix: str, message: str = "full") -> dict:
    if message not in MESSAGE_MODES:
        raise ConfigError('waypoint.message must be "full" or "ref"')
    out = {}
    for name, rc in recipients.items():
        if not isinstance(rc, dict):
            raise ConfigError(f"recipient {name}: a [recipient.{name}] table")
        kind = rc.get("adapter")
        extra = set(rc) - ADAPTER_KEYS.get(kind, set(rc))
        if extra and not ("message" in extra and kind != "tmux"):
            raise ConfigError(f"recipient {name}: unknown key {sorted(extra)[0]} for adapter {kind}")
        if kind == "push":
            for key in ("title", "priority"):
                if key in rc:
                    _header_text(name, key, rc[key])
        if "message" in rc and kind != "tmux":
            raise ConfigError(f"recipient {name}: message is a tmux option")
        if rc.get("message", message) not in MESSAGE_MODES:
            raise ConfigError(f'recipient {name}: message must be "full" or "ref"')
        if not isinstance(prefix, str) or not isinstance(rc.get("prefix", prefix), str):
            raise ConfigError(f"recipient {name}: prefix must be text")
        if kind == "tmux":
            target = _text_value(f"recipient {name}: target", rc.get("target", "x"))
            if target.isdigit():  # tmux would read it as a window index of the current session
                raise ConfigError(f"recipient {name}: target must name a session (or a %pane id), not a number")
            if target[0] not in "%@$=" and "." in target.split(":", 1)[0]:
                # `main.0` used to reach a pane by tmux's loose matching; the session name is exact now
                raise ConfigError(f'recipient {name}: target: give session, session:window or session:window.pane '
                                  f'(e.g. "agents:2.0"), or a pane id such as "%3"')
            if "socket" in rc:
                _text_value(f"recipient {name}: socket", rc["socket"], spaces_ok=True)
        if kind in ("push", "webhook") and "url" in rc:
            _http_url(f"recipient {name}: url", rc["url"])
        try:
            if kind == "tmux":
                out[name] = TmuxAdapter(rc["target"], socket=rc.get("socket"), prefix=rc.get("prefix", prefix),
                                        message=rc.get("message", message))
            elif kind == "push":
                out[name] = PushAdapter(rc["url"], title=rc.get("title", "Waypoint"), priority=rc.get("priority"))
            elif kind == "webhook":
                out[name] = WebhookAdapter(rc["url"])
            else:
                raise ConfigError(f"recipient {name}: adapter must be tmux, push or webhook")
        except KeyError as e:
            raise ConfigError(f"recipient {name}: missing {e.args[0]}") from None
    return out


def load(path: str) -> tuple[WaypointClient, dict]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    unknown = set(data) - {"waypoint", "recipient"}
    if unknown:
        raise ConfigError(f"unknown section: {sorted(unknown)[0]}")
    wp = data.get("waypoint", {})
    extra = set(wp) - WAYPOINT_KEYS
    if extra:
        raise ConfigError(f"unknown key: waypoint.{sorted(extra)[0]}")
    if "token_file" not in wp:
        raise ConfigError("waypoint.token_file is required")
    _text_value("waypoint.token_file", wp["token_file"], spaces_ok=True)
    url = _http_url("waypoint.url", wp.get("url", "http://127.0.0.1:7130"))
    client = WaypointClient(url, read_token(wp["token_file"]), timeout=30)
    adapters = build_adapters(data.get("recipient", {}), wp.get("prefix", "[waypoint] "),
                              wp.get("message", "full"))
    return client, adapters


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="waypoint-deliver", description="Deliver Waypoint's messages on this host")
    p.add_argument("--config", required=True)
    p.add_argument("--check", action="store_true", help="check the configuration and the token file, then exit")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        client, adapters = load(args.config)
    except (ConfigError, OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"waypoint-deliver: configuration: {e}", file=sys.stderr)
        return 2
    if args.check:
        print(f"waypoint-deliver: configuration OK, {len(adapters)} recipient(s)")
        return 0
    log.info("delivering for %d recipient(s)", len(adapters))
    Deliverer(client, adapters, track_withdrawn=True, monotonic=time.monotonic).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
