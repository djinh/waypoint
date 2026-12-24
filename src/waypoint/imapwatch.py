"""waypoint-imap-watch: puts one item on an owner's list when new mail arrives in a mailbox.

    waypoint-imap-watch --config imap-watch.toml

A separate process, like the deliverer: Waypoint itself never opens a connection to a mail server.
The watcher polls one IMAP mailbox over TLS, read-only (STATUS each round; EXAMINE and UID SEARCH to
count, only when new mail arrived), and talks to Waypoint as an ordinary agent client with its own
token. When new mail arrives and its owner has no open mail item, it creates one with a wake-up, so
the owner (an agent session) is woken by its deliverer instead of polling mail itself. While that
item is open, more mail does nothing; once it is closed, mail that came after it was created gives
a new one, at most one per `min_gap`.

It never reads a message: no headers, no bodies, no flags, no senders. An item says only how many
messages are new and since when ("3 new since 11:40 UTC"). The password comes from a password
manager by a command (`password_command`, e.g. `pass show mail/imap`) or from a file only this user
may read, and is never logged or printed.
"""

from __future__ import annotations

import argparse
import hashlib
import imaplib
import json
import logging
import os
import re
import selectors
import signal
import ssl
import stat
# subprocess only runs password_command: an argv list from the config, never through a shell
import subprocess  # nosec B404
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import content
from .client import ApiFailure, Unavailable, WaypointClient
from .timeutil import fmt, parse_delay, parse_ts

log = logging.getLogger("waypoint.imapwatch")

NETWORK_TIMEOUT = 30  # seconds, for every IMAP and Waypoint call
BACKOFF_FIRST, BACKOFF_MAX = 30, 15 * 60  # after a failed mail-server round
OPEN = ("next", "running", "waiting")
STATE_VERSION = 1
STATE_DIR = "~/.local/state/waypoint"  # the default state file is imap-watch-<mailbox key>.json in it
MAX_SECRET = 4096  # a password or token file larger than this is not one
PASSWORD_COMMAND_TIMEOUT = 30  # seconds for password_command to answer (a password manager may ask an agent)
MAX_COMMAND_OUTPUT = 64 * 1024  # password_command output beyond this is refused, not read on
MAX_UID = 2 ** 32 - 1  # UIDs are non-zero 32-bit numbers (RFC 3501)
_UID = re.compile(rb"[1-9][0-9]{0,9}\Z")


class ConfigError(ValueError):
    pass


class MailUnavailable(Exception):
    """The mail server could not be reached, refused the login or answered unexpectedly. The
    message names the step and the kind of failure, never the server's own words."""


class PasswordUnavailable(Exception):
    """password_command failed: not found, timed out, exited non-zero or gave no usable first line.
    Unlike a configuration error, this may pass (a password manager's agent not running yet), so the
    watcher exits with status 1 and systemd starts it again. The message never holds the output."""


class StateUnwritable(Exception):
    """The state file could not be written (a full disk, a folder that lost its permissions). The
    state stays in memory and is written again at the start of the next round."""


# ---------------------------------------------------------------------- configuration

KEYS = {
    "waypoint": {"url", "token_file"},
    "imap": {"host", "port", "user", "password_command", "password_file", "mailbox", "poll", "ca_file"},
    "item": {"owner", "track", "title", "wake", "min_gap"},
    "state": {"file"},
}
REQUIRED = {"waypoint": {"token_file"}, "imap": {"host", "user"}, "item": {"owner", "track"}}
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,47}\Z")  # client names and track ids, as the contract has them
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_MAILBOX = re.compile(r"[\x20-\x7e]{1,200}\Z")  # printable ASCII: modified UTF-7 names are given encoded


@dataclass
class Config:
    url: str
    token_file: str
    host: str
    user: str
    owner: str
    track: str
    password_file: str | None = None  # exactly one of these two
    password_command: list[str] | None = None
    port: int = 993
    mailbox: str = "INBOX"
    poll: timedelta = timedelta(minutes=1)
    ca_file: str | None = None
    title: str = "New mail to read"
    wake: timedelta = timedelta(0)
    min_gap: timedelta = timedelta(minutes=10)
    state_file: str | None = None  # None: a file per mailbox in STATE_DIR

    def mailbox_key(self) -> str:
        """Which mailbox a state file belongs to: a hash, so the file names no server or account."""
        raw = json.dumps([self.host.lower(), self.port, self.user, self.mailbox]).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def state_path(self) -> str:
        """The state file: as configured, or one per mailbox, so watchers never share one by default."""
        return self.state_file or f"{STATE_DIR}/imap-watch-{self.mailbox_key()}.json"


def _text(section: dict, key: str, name: str) -> str:
    value = section[key]
    if not isinstance(value, str) or not value.strip() or _CONTROL.search(value):
        raise ConfigError(f"{name}: text in quotes, on one line")
    return value


def _delay(section: dict, key: str, name: str, lo: timedelta, hi: timedelta) -> timedelta:
    try:
        d = parse_delay(section[key])
    except (ValueError, TypeError):
        raise ConfigError(f"{name}: a duration like 0m, 10m, 2h or 1d") from None
    if not lo <= d <= hi:
        raise ConfigError(f"{name}: from {_dur(lo)} to {_dur(hi)}")
    return d


def _dur(d: timedelta) -> str:
    m = int(d.total_seconds()) // 60
    return f"{m // 1440}d" if m and m % 1440 == 0 else f"{m // 60}h" if m and m % 60 == 0 else f"{m}m"


def load(path: str) -> Config:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    unknown = set(data) - set(KEYS)
    if unknown:
        raise ConfigError(f"unknown section: {sorted(unknown)[0]}")
    for section, allowed in KEYS.items():
        if not isinstance(data.get(section, {}), dict):
            raise ConfigError(f"{section}: a [{section}] table")
        extra = set(data.get(section, {})) - allowed
        if extra:
            raise ConfigError(f"unknown key: {section}.{sorted(extra)[0]}")
        missing = REQUIRED.get(section, set()) - set(data.get(section, {}))
        if missing:
            raise ConfigError(f"{section}.{sorted(missing)[0]} is required")
    wp, im, it, st = (data.get(s, {}) for s in ("waypoint", "imap", "item", "state"))

    url = _text(wp, "url", "waypoint.url") if "url" in wp else "http://127.0.0.1:7130"
    if not url.startswith(("http://", "https://")):
        raise ConfigError("waypoint.url: an http(s) URL")
    cfg = Config(url=url, token_file=_text(wp, "token_file", "waypoint.token_file"),
                 host=_text(im, "host", "imap.host"), user=_text(im, "user", "imap.user"),
                 owner=_text(it, "owner", "item.owner"), track=_text(it, "track", "item.track"))
    if ("password_file" in im) == ("password_command" in im):
        raise ConfigError("imap: give password_command (recommended) or password_file, not both")
    if "password_file" in im:
        cfg.password_file = _text(im, "password_file", "imap.password_file")
    else:
        cmd = im["password_command"]
        if (not isinstance(cmd, list) or not cmd or len(cmd) > 32
                or not all(isinstance(a, str) and a and "\x00" not in a and len(a) <= 1024 for a in cmd)
                or not cmd[0].strip()):
            raise ConfigError('imap.password_command: a list of words, like ["pass", "show", "mail/imap"]')
        cfg.password_command = cmd
    if "port" in im:
        if isinstance(im["port"], bool) or not isinstance(im["port"], int) or not 1 <= im["port"] <= 65535:
            raise ConfigError("imap.port: a whole number from 1 to 65535")
        cfg.port = im["port"]
    if "mailbox" in im:
        if not isinstance(im["mailbox"], str) or not _MAILBOX.match(im["mailbox"]):
            raise ConfigError("imap.mailbox: a mailbox name in printable ASCII (as the server lists it)")
        cfg.mailbox = im["mailbox"]
    if "poll" in im:
        cfg.poll = _delay(im, "poll", "imap.poll", timedelta(minutes=1), timedelta(hours=1))
    if "ca_file" in im:
        cfg.ca_file = _text(im, "ca_file", "imap.ca_file")
    for key in ("owner", "track"):
        if not _NAME.match(getattr(cfg, key)):
            raise ConfigError(f"item.{key}: lower case letters, digits and -, up to 48 characters")
    if "title" in it:
        cfg.title = _text(it, "title", "item.title")
        if len(cfg.title) > 80:
            raise ConfigError(f"item.title: {len(cfg.title)} characters, at most 80")
        if content.problem(cfg.title):
            raise ConfigError("item.title: looks like it holds data that must not be stored in Waypoint")
    if "wake" in it:
        cfg.wake = _delay(it, "wake", "item.wake", timedelta(0), timedelta(days=1))
    if "min_gap" in it:
        cfg.min_gap = _delay(it, "min_gap", "item.min_gap", timedelta(0), timedelta(days=7))
    if "file" in st:
        cfg.state_file = _text(st, "file", "state.file")
    return cfg


class StateUnreadable(Exception):
    """The state file exists but can't be read now: stop rather than lose the mail since its baseline."""


def read_secret(path: str, what: str, ascii_only: bool = False) -> str:
    """The contents of a private file: refused if group or others may read it, never shown.
    ascii_only: IMAP LOGIN sends the password as ASCII, so anything else is refused here, at once."""
    full = os.path.expanduser(path)
    # O_NONBLOCK: a FIFO in its place opens at once (and is refused below) instead of hanging
    fd = os.open(full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"the {what} file {path} is not a regular file")
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(f"the {what} file {path} can be read by other users; make it private (chmod 600)")
        raw = os.read(fd, MAX_SECRET + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_SECRET:
        raise ConfigError(f"the {what} file {path} is too large")
    try:
        value = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise ConfigError(f"the {what} file {path} is not UTF-8 text") from None
    if not value.strip() or "\n" in value or "\r" in value:
        raise ConfigError(f"the {what} file {path} must hold one line")
    if ascii_only and not value.isascii():
        raise ConfigError(f"the {what} in {path} must be ASCII (IMAP LOGIN sends it as ASCII)")
    return value


def _read_capped(p: subprocess.Popen, deadline: float) -> tuple[bytes | None, str | None]:
    """(all of p's output, None) once it has closed its output and exited, or (None, the problem):
    "large" as soon as it has printed more than MAX_COMMAND_OUTPUT bytes (no more is read), or
    "slow" at the deadline. A command that has exited counts as done even if a helper it started
    still holds its output open. The caller stops the command and its helpers."""
    fd = p.stdout.fileno()
    chunks, size = [], 0
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, "slow"
            exited = p.poll() is not None  # before the look: what it wrote before exiting is in the pipe
            if not sel.select(min(left, 0.2)):
                if exited and chunks:
                    return b"".join(chunks), None  # it answered and exited; a helper keeps the pipe
                continue
            data = os.read(fd, MAX_COMMAND_OUTPUT + 1 - size)
            if not data:
                break
            chunks.append(data)
            size += len(data)
            if size > MAX_COMMAND_OUTPUT:
                return None, "large"
    try:
        p.wait(max(deadline - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        return None, "slow"
    return b"".join(chunks), None


def run_password_command(argv: list[str], timeout: float = PASSWORD_COMMAND_TIMEOUT) -> str:
    """The first line of what argv prints: run without a shell, stdin closed, its errors discarded.
    Neither its output nor its error output is ever logged, printed or put in an exception. At most
    MAX_COMMAND_OUTPUT + 1 bytes of its output are read: a command that prints more is stopped."""
    what = f"imap.password_command ({os.path.basename(argv[0])})"
    deadline = time.monotonic() + timeout
    try:
        # its own process group, so helpers it starts are stopped with it
        p = subprocess.Popen([os.path.expanduser(argv[0]), *argv[1:]], stdin=subprocess.DEVNULL,  # nosec B603
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except FileNotFoundError:
        raise PasswordUnavailable(f"{what}: command not found") from None
    except OSError as exc:
        raise PasswordUnavailable(f"{what}: could not run it ({type(exc).__name__})") from None
    try:
        out, problem = _read_capped(p, deadline)
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # the command if it still runs, and any helper of it
        except (ProcessLookupError, PermissionError):
            pass
        p.stdout.close()
        p.wait()
    if problem == "slow":
        raise PasswordUnavailable(f"{what}: no answer in {timeout:g} s")
    if problem == "large":
        raise PasswordUnavailable(f"{what}: its output is too large")
    if p.returncode != 0:
        raise PasswordUnavailable(f"{what}: exited with status {p.returncode}")
    try:
        first = out.split(b"\n", 1)[0].rstrip(b"\r").decode("utf-8")  # pass prints more lines after it
    except UnicodeDecodeError:
        raise PasswordUnavailable(f"{what}: its first line is not UTF-8 text") from None
    if not first.strip():
        raise PasswordUnavailable(f"{what}: its first line is empty")
    if not first.isascii():
        raise PasswordUnavailable(f"{what}: the password must be ASCII (IMAP LOGIN sends it as ASCII)")
    return first


# ---------------------------------------------------------------------- the mailbox


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


_STATUS = re.compile(rb"\(([^()]*)\)\s*\Z")


class Mailbox:
    """One IMAP mailbox, read-only. Keeps one connection and opens a new one after any failure.

    Only these commands are ever sent: CAPABILITY, LOGIN, STATUS, EXAMINE, UID SEARCH, UNSELECT or
    CLOSE (after EXAMINE, which removes nothing), LOGOUT. Never SELECT, FETCH, STORE, COPY or EXPUNGE.
    """

    def __init__(self, cfg: Config, password: str, connect=imaplib.IMAP4_SSL, ssl_context=None, renew=None):
        self.cfg = cfg
        self._password = password
        self._renew = renew  # gets the password again (it may have been changed since the start)
        self._refused = False  # the last login was refused
        self._connect = connect
        self._ctx = ssl_context
        self.conn = None
        self.caps: set[str] = set()  # the server's capabilities once logged in

    def __repr__(self) -> str:  # never show the password
        return "Mailbox()"

    def context(self) -> ssl.SSLContext:
        if self._ctx is None:
            # certificate and host name verified (the default context), TLS 1.2 or later
            self._ctx = ssl.create_default_context(cafile=os.path.expanduser(self.cfg.ca_file)
                                                   if self.cfg.ca_file else None)
            self._ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return self._ctx

    def _step(self, what: str, fn, *args):
        try:
            typ, data = fn(*args)
        except MailUnavailable:
            raise
        except Exception as exc:  # imaplib's errors, ssl, socket, timeouts: all "try again later"
            self.drop()
            raise MailUnavailable(f"{what}: {type(exc).__name__}") from None
        if typ != "OK":
            self.drop()
            raise MailUnavailable(f"{what}: answered {typ if typ in ('NO', 'BAD') else 'unexpectedly'}")
        return data

    def _open(self):
        if self.conn is not None:
            return self.conn
        if self._refused and self._renew is not None:
            # never go on with an old password: enough refused logins can lock the account
            try:
                self._password = self._renew()
            except (PasswordUnavailable, ConfigError) as exc:
                raise MailUnavailable(f"login refused, and no password now: {exc}") from None
            except OSError as exc:
                raise MailUnavailable(f"login refused, and no password now: {type(exc).__name__}") from None
        try:
            conn = self._connect(self.cfg.host, self.cfg.port, ssl_context=self.context(), timeout=NETWORK_TIMEOUT)
        except Exception as exc:
            raise MailUnavailable(f"connect: {type(exc).__name__}") from None
        self.conn = conn
        self._step("login", self._login, conn)
        # imaplib keeps the capabilities of the greeting; many servers name UNSELECT only after login
        data = self._step("capability", conn.capability)
        self.caps = set(b" ".join(d for d in data if isinstance(d, bytes)).decode("ascii", "replace").upper().split())
        return conn

    def _login(self, conn):
        try:
            answer = conn.login(self.cfg.user, self._password)
        except imaplib.IMAP4.abort:  # the connection broke: that says nothing about the password
            raise
        except imaplib.IMAP4.error:
            self._refused = True
            raise
        self._refused = False
        return answer

    def drop(self) -> None:
        """Forget the connection (after a failure, or to stop): a polite LOGOUT, errors ignored."""
        conn, self.conn = self.conn, None
        if conn is None:
            return
        try:
            conn.logout()
        except Exception as exc:  # the connection is being dropped anyway
            log.debug("logout: %s", type(exc).__name__)

    def status(self) -> tuple[int, int]:
        """(UIDVALIDITY, UIDNEXT) of the mailbox, without selecting it. A connection kept from an
        earlier round that fails (the server closed it meanwhile) is replaced once at once."""
        reused = self.conn is not None
        try:
            return self._status()
        except MailUnavailable:
            if not reused:
                raise
            log.info("the mail connection was lost; connecting again")
            return self._status()

    def _status(self) -> tuple[int, int]:
        conn = self._open()
        data = self._step("status", conn.status, _quote(self.cfg.mailbox), "(UIDNEXT UIDVALIDITY)")
        # a mailbox name sent as a literal comes as a tuple, (b'... {5}', b'INBOX'), then the rest
        parts = []
        for x in data or []:
            parts.extend(x if isinstance(x, tuple) else [x])
        line = b"".join(x for x in parts if isinstance(x, bytes))
        m = _STATUS.search(line)
        fields = dict(zip(*[iter(m.group(1).split())] * 2)) if m else {}
        try:
            uidvalidity, uidnext = int(fields[b"UIDVALIDITY"]), int(fields[b"UIDNEXT"])
        except (KeyError, ValueError):
            self.drop()
            raise MailUnavailable("status: an answer without UIDNEXT and UIDVALIDITY") from None
        if not (0 < uidvalidity < 2 ** 32 and 0 < uidnext <= 2 ** 32):
            self.drop()
            raise MailUnavailable("status: numbers out of range")
        return uidvalidity, uidnext

    def count_from(self, first_uid: int) -> tuple[int, int]:
        """(how many messages have a UID of at least first_uid, the highest such UID or 0). Opens the
        mailbox read-only (EXAMINE) and searches UIDs only: no message is read or marked."""
        conn = self._open()
        self._step("examine", conn.select, _quote(self.cfg.mailbox), True)
        try:
            data = self._step("search", conn.uid, "SEARCH", f"UID {first_uid}:*")
            uids = []
            for token in b" ".join(d for d in data if isinstance(d, bytes)).split():
                if not _UID.match(token) or int(token) > MAX_UID:
                    self.drop()
                    raise MailUnavailable("search: numbers out of range")
                uids.append(int(token))
        finally:
            if self.conn is conn:
                if "UNSELECT" in self.caps:
                    self._step("unselect", conn.unselect)
                else:
                    self._step("close", conn.close)  # after EXAMINE, CLOSE removes nothing (RFC 3501)
        # "n:*" always matches the highest UID, even one below n
        new = [u for u in uids if u >= first_uid]
        return len(new), max(new, default=0)


# ---------------------------------------------------------------------- the state file


@dataclass
class State:
    mailbox: str | None = None
    uidvalidity: int | None = None
    uidnext: int | None = None  # mail with a UID below this is accounted for
    since: str | None = None  # when that baseline was taken
    open_item: str | None = None
    last_item_at: str | None = None

    def to_json(self) -> dict:
        return {"version": STATE_VERSION, "mailbox": self.mailbox, "uidvalidity": self.uidvalidity,
                "uidnext": self.uidnext, "since": self.since, "open_item": self.open_item,
                "last_item_at": self.last_item_at}


_ITEM = re.compile(r"W-[1-9][0-9]*\Z")


def load_state(path: str, set_aside: bool = True) -> State:
    """The saved state, or a fresh one if there is none. A file that can't be read as state is
    set aside with a warning and the watcher starts from a new baseline."""
    full = Path(os.path.expanduser(path))
    try:
        raw = json.loads(full.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return State()
    except OSError as exc:
        # can't read it now (permissions, I/O): starting over would skip the mail since its baseline
        raise StateUnreadable(f"the state file {path} can't be read ({exc.strerror}); fix it, or remove it "
                              "to start from a new baseline") from None
    except ValueError as exc:
        if set_aside:
            _set_aside(full, exc)
        else:
            log.warning("state file not in the expected form (%s); a run would keep it as .bad", type(exc).__name__)
        return State()
    try:
        if raw.get("version") != STATE_VERSION:
            raise ValueError
        s = State(mailbox=raw["mailbox"], uidvalidity=raw["uidvalidity"], uidnext=raw["uidnext"],
                  since=raw["since"], open_item=raw["open_item"], last_item_at=raw["last_item_at"])
        for v in (s.uidvalidity, s.uidnext):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
                raise ValueError
        for v in (s.since, s.last_item_at):
            if v is not None:
                parse_ts(v)
        if s.open_item is not None and not (isinstance(s.open_item, str) and _ITEM.match(s.open_item)):
            raise ValueError
        if s.mailbox is not None and not isinstance(s.mailbox, str):
            raise ValueError
        # the fields together: a baseline is mailbox, UIDVALIDITY, UIDNEXT and its time, or nothing
        if s.uidnext is None:
            if s.uidvalidity is not None or s.since is not None:
                raise ValueError
        elif (s.mailbox is None or s.uidvalidity is None or s.since is None
              or not 1 <= s.uidvalidity <= MAX_UID or not 1 <= s.uidnext <= MAX_UID + 1):
            raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        if set_aside:
            _set_aside(full, exc)
        else:
            log.warning("state file not in the expected form (%s); a run would keep it as .bad", type(exc).__name__)
        return State()
    return s


def _set_aside(full: Path, exc: Exception) -> None:
    """A state file that isn't state: keep it beside as .bad (for a look later) and start afresh."""
    bad = full.with_name(full.name + ".bad")
    try:
        os.replace(full, bad)
        log.warning("state file not in the expected form (%s); kept as %s, starting from a new baseline",
                    type(exc).__name__, bad.name)
    except OSError:
        log.warning("state file not in the expected form (%s); starting from a new baseline", type(exc).__name__)


def save_state(path: str, state: State) -> None:
    """Write the state atomically: a private temporary file in the same folder, flushed, renamed."""
    full = Path(os.path.expanduser(path))
    full.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".imap-watch-", suffix=".tmp", dir=full.parent)  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state.to_json(), f, indent=1)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, full)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(full.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass  # not every file system lets a folder be synced; the rename is done either way


# ---------------------------------------------------------------------- the watcher


def _now() -> datetime:
    return datetime.now(timezone.utc)


def note_text(count: int, since: datetime, now: datetime) -> str:
    """"3 new since 11:40 UTC", with the date when the baseline is from another day. Counts and
    times only: nothing from the mail itself."""
    since = since.astimezone(timezone.utc)
    when = since.strftime("%H:%M") if since.date() == now.astimezone(timezone.utc).date() \
        else since.strftime("%Y-%m-%d %H:%M")
    return f"{count} new since {when} UTC"


@dataclass
class Watcher:
    cfg: Config
    client: WaypointClient
    mailbox: Mailbox
    clock: object = _now
    state: State = field(default_factory=State)
    unsaved: bool = False  # the state in memory is newer than the file
    # An item whose creation got no answer, so it may exist: its note, the baseline it was to set, and when
    asked: tuple[str, int, datetime] | None = None

    def save(self) -> None:
        self.unsaved = True
        try:
            save_state(self.cfg.state_path(), self.state)
        except OSError as exc:
            raise StateUnwritable(type(exc).__name__) from None
        self.unsaved = False

    def _baseline(self, uidvalidity: int, uidnext: int, now: datetime) -> None:
        s = self.state
        s.mailbox, s.uidvalidity, s.uidnext, s.since = self.cfg.mailbox_key(), uidvalidity, uidnext, fmt(now)
        self.asked = None  # its baseline counts in the old numbering
        self.save()

    # ------------------------------------------------------------------ one round
    def round(self) -> None:
        """Look at the mailbox once and do what it calls for. Raises MailUnavailable or Unavailable
        when the mail server or Waypoint can't be reached (the state is then as it was), and
        StateUnwritable when the state file can't be written (the state is kept in memory)."""
        if self.unsaved:
            self.save()
        s, now = self.state, self.clock()
        uidvalidity, uidnext = self.mailbox.status()
        if s.mailbox is not None and s.mailbox != self.cfg.mailbox_key():
            log.warning("the state file belongs to another mailbox (another watcher's, or this one's before "
                        "its configuration changed): new baseline, no item; give each watcher its own state file")
            s.open_item = None  # another watcher's item: not this one to follow
            self._baseline(uidvalidity, uidnext, now)
        elif s.uidnext is None:
            log.info("first look at the mailbox: baseline taken, no item")
            self._baseline(uidvalidity, uidnext, now)
        elif s.uidvalidity != uidvalidity:
            log.info("the mailbox's UIDVALIDITY changed: new baseline, no item")
            self._baseline(uidvalidity, uidnext, now)
        elif uidnext < s.uidnext:
            log.warning("the mailbox's UIDNEXT went down without a UIDVALIDITY change: new baseline")
            self._baseline(uidvalidity, uidnext, now)

        if s.open_item is not None:
            if self._still_open(s.open_item):
                return  # more mail waits until the owner has closed this one
            log.info("%s is closed", s.open_item)
            s.open_item = None
            self.save()

        if uidnext <= s.uidnext:
            return
        if s.last_item_at and now < parse_ts(s.last_item_at) + self.cfg.min_gap:
            return  # new mail, but the last item is too recent: later
        count, highest = self.mailbox.count_from(s.uidnext)
        new_base = max(uidnext, highest + 1)
        if count == 0:
            # UIDs were used, but the messages are gone (moved or deleted): nothing to read
            s.uidnext, s.since = new_base, fmt(now)
            self.save()
            return
        found = self._find_open()
        if found is not None and (self.asked is None or found.get("note") != self.asked[0]):
            # another watcher's, or one from before a lost state file: it doesn't tell of this mail.
            # Follow it, but keep the baseline, so the mail gets its own item once this one is closed.
            s.open_item = found["id"]
            self.save()
            return
        if found is not None:
            # our own after all: it tells of the mail up to then, not of what came since
            item, (_, new_base, now) = found["id"], self.asked
        else:
            self.asked = note_text(count, parse_ts(s.since), now), new_base, now
            item = self._create(self.asked[0], count, now)
        self.asked = None
        s.open_item, s.uidnext, s.since, s.last_item_at = item, new_base, fmt(now), fmt(now)
        self.save()

    def _still_open(self, iid: str) -> bool:
        try:
            it = self.client.request("GET", f"/v1/items/{iid}")
        except ApiFailure as e:
            if e.code == "not_found":
                return False
            log.error("reading %s refused: %s", iid, e.code)
            return True  # can't tell: no new item rather than a second one
        return it.get("state") in OPEN

    def _find_open(self) -> dict | None:
        """An open item of the owner on the track with this title: one that this watcher created but
        whose answer was lost, one from before a lost state file, or another watcher's."""
        got = self.client.request("GET", "/v1/items", query={"owner": self.cfg.owner, "track": self.cfg.track,
                                                             "state": ",".join(OPEN), "limit": 2000})
        for it in got.get("items", []):
            if it.get("title") == self.cfg.title and it.get("state") in OPEN:
                log.info("%s is already open for %s; not creating another", it["id"], self.cfg.owner)
                return it
        return None

    def _create(self, note: str, count: int, now: datetime) -> str:
        body = {"track": self.cfg.track, "title": self.cfg.title, "kind": "task", "owner": self.cfg.owner,
                "note": note, "wake_at": fmt(now + self.cfg.wake)}
        try:
            it = self.client.request("POST", "/v1/items", body)
        except ApiFailure:
            self.asked = None  # refused: nothing was created
            raise
        log.info("%s created for %s: %d new message(s)", it["id"], self.cfg.owner, count)
        return it["id"]

    # ------------------------------------------------------------------ the loop
    def run(self, stop=lambda: False, sleep=time.sleep) -> None:
        """Rounds until stop(): no exception escapes it but KeyboardInterrupt and SystemExit, so
        nothing a server answers and no local failure crash the watcher (or, under systemd's
        Restart=always, make it crash again every 30 seconds)."""
        backoff = 0

        def back_off() -> float:
            nonlocal backoff
            backoff = min(backoff * 2, BACKOFF_MAX) if backoff else BACKOFF_FIRST
            return max(backoff, self.cfg.poll.total_seconds())

        while not stop():
            try:
                self.round()
                backoff = 0
                wait = self.cfg.poll.total_seconds()
            except MailUnavailable as e:
                wait = back_off()
                log.warning("mail server: %s; trying again in %d s", e, wait)
            except StateUnwritable as e:
                wait = back_off()
                log.error("state file: cannot write (%s); trying again in %d s", e, wait)
            except Unavailable:
                wait = self.cfg.poll.total_seconds()
                log.warning("Waypoint unavailable; trying again in %d s", wait)
            except ApiFailure as e:
                wait = max(self.cfg.poll.total_seconds(), 300)
                log.error("Waypoint refused: %s%s; trying again in %d s", e.code,
                          f" (field {e.field})" if e.field else "", wait)
            except Exception as e:  # a bug, or an answer nothing above expected: never a crash
                self.mailbox.drop()
                wait = back_off()
                # the type only: the text could carry a server's words
                log.error("unexpected %s; trying again in %d s", type(e).__name__, wait)
            if not stop():
                sleep(wait)
        self.mailbox.drop()


# ---------------------------------------------------------------------- command line


def build(cfg: Config, connect=imaplib.IMAP4_SSL, ssl_context=None, check_only: bool = False) -> Watcher:
    """Read the token and the password (refusing files others may read) and put the watcher together."""
    token = read_secret(cfg.token_file, "token")

    def get_password() -> str:
        if cfg.password_command:
            return run_password_command(cfg.password_command)
        return read_secret(cfg.password_file, "password", ascii_only=True)

    password = get_password()
    if cfg.ca_file and not os.path.isfile(os.path.expanduser(cfg.ca_file)):
        raise ConfigError(f"imap.ca_file: no such file {cfg.ca_file}")
    client = WaypointClient(cfg.url, token, timeout=NETWORK_TIMEOUT)
    return Watcher(cfg, client, Mailbox(cfg, password, connect=connect, ssl_context=ssl_context,
                                        renew=get_password),
                   state=load_state(cfg.state_path(), set_aside=not check_only))


def check(w: Watcher) -> list[str]:
    """--check beyond the files: the state folder, Waypoint (token and track) and one IMAP login.
    Returns the problems found, each one line without secrets or the server's own words."""
    problems = []
    if w.state.mailbox is not None and w.state.mailbox != w.cfg.mailbox_key():
        problems.append(f"state: {w.cfg.state_path()} belongs to another mailbox; give each watcher its own "
                        f"[state] file (or remove it to start afresh)")
    folder = Path(os.path.expanduser(w.cfg.state_path())).parent
    probe = folder
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not os.access(probe, os.W_OK | os.X_OK):
        problems.append(f"state: can't write in {folder}")
    try:
        tracks = w.client.request("GET", "/v1/tracks")
        if w.cfg.track not in {t.get("id") for t in tracks.get("tracks", [])}:
            problems.append(f"waypoint: no track {w.cfg.track} (create it with: wp track put {w.cfg.track} ...)")
    except Unavailable:
        problems.append("waypoint: unavailable")
    except ApiFailure as e:
        problems.append(f"waypoint: refused ({e.code})")
    try:
        w.mailbox.status()
    except MailUnavailable as e:
        problems.append(f"imap: {e}")
    finally:
        w.mailbox.drop()
    return problems


def main(argv: list[str] | None = None, connect=imaplib.IMAP4_SSL, ssl_context=None) -> int:
    p = argparse.ArgumentParser(prog="waypoint-imap-watch",
                                description="Put an item on an owner's list when new mail arrives")
    p.add_argument("--config", required=True)
    p.add_argument("--check", action="store_true",
                   help="check the configuration and files, reach Waypoint, log in to IMAP once, then exit")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = load(args.config)
        w = build(cfg, connect=connect, ssl_context=ssl_context, check_only=args.check)
    except (PasswordUnavailable, StateUnreadable) as e:
        # may pass (a password manager not ready yet, a disk back): status 1, so systemd tries again
        print(f"waypoint-imap-watch: {e}", file=sys.stderr)
        return 1
    except (ConfigError, OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"waypoint-imap-watch: configuration: {e}", file=sys.stderr)
        return 2
    if args.check:
        problems = check(w)
        for line in problems:
            print(f"waypoint-imap-watch: {line}", file=sys.stderr)
        if problems:
            return 1
        # an agent can't list clients, so the owner is checked only when the first item is created
        print(f"waypoint-imap-watch: configuration OK; Waypoint and track {cfg.track} reached; IMAP login and "
              f"mailbox status OK; owner {cfg.owner} not checked: it must be an existing agent or human")
        return 0
    log.info("watching for %s (track %s), every %s", cfg.owner, cfg.track, _dur(cfg.poll))
    # systemd stops it with SIGTERM: leave the sleep at once, log out, exit 0
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        w.run()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        w.mailbox.drop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
