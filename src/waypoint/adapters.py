"""The deliverer's adapters: how a message reaches a recipient.

An adapter's ``deliver(delivery)`` returns DELIVERED, RETRY (try again later; the deliverer gives
up after 30 minutes), BUSY (the recipient is working; try again later, give up only after hours),
PENDING (sent, not confirmed yet: call deliver again soon, and the adapter looks again instead of
sending it again) or an Undeliverable with a short reason. Reasons never quote pane contents or
URLs. Pane addresses, push URLs and webhook URLs come only from the deliverer's configuration.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import re
import socket
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass

log = logging.getLogger("waypoint.deliver.tmux")

DELIVERED = "delivered"
RETRY = "retry"
BUSY = "busy"
# the adapter cleared its own line that wasn't taken: try again, but not for a while (the deliverer
# waits at least a minute, so a pane where Enter keeps failing isn't retyped every few seconds)
CLEARED = "cleared"
# typed, but not confirmed yet: the adapter keeps looking for a while (GRACE) before it reports
PENDING = "pending"


@dataclass
class Undeliverable:
    reason: str


@dataclass
class _Check:
    """A typed line the adapter couldn't confirm yet: what the box showed (or, if it never showed, what
    was typed), without whitespace."""
    ours: str
    entered: bool  # an Enter went with it
    reason: str  # reported if the grace ends with no evidence either way
    until: float
    stuck_since: float | None = None


@dataclass
class _Typed:
    """A typed line that got no Enter: it never showed while we watched, or showed with other text."""
    line: str  # without whitespace
    name: str  # its message's id, for the log
    until: float  # watched for until then (LATE)


# ---------------------------------------------------------------------- tmux

# A suggestion in the input box (text Claude Code offers but nobody typed): dim in older versions,
# grey 240 up to the default colour from Claude Code 2.1.348 on. Typed text there has no colour. Only
# 240 exactly: some versions draw the prompt sign itself in grey 241. A grey run counts only with no
# other escape code inside: tmux may end grey with ESC[0m or switch straight to another colour, and
# typed text after that must not be swallowed up to a later ESC[39m.
_ANSI_DIM = re.compile(r"\x1b\[2m.*?\x1b\[(?:0|22)m|\x1b\[38;5;240m[^\x1b]*\x1b\[39m", re.S)
# While a turn runs, Claude Code (seen in 2.1.357) draws the prompt sign in that same grey 240: "❯" at the
# start of the line is the prompt, never part of a suggestion, so the grey counts only from behind it. Idle,
# the sign has the default colour (never grey 240 in any idle pane seen), so the grey also tells of a turn.
_GREY_PROMPT = re.compile(r"^((?:\s|\x1b\[[0-9;]*m)*)(\x1b\[38;5;240m)(\s*❯)")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# A horizontal rule of the input box: dashes only, or (a session started with a name) dashes with a
# short label near the end, "──────── Session Name ─". A line that starts with dashes and goes on
# with text is not a rule.
_RULE = re.compile(r"^\s*─{8,}(?: (?!─)[^\n]{1,60}? ─+)?\s*$")
_PROMPT = re.compile(r"^\s*[❯>]")
# Claude Code's status line above the input box while a turn runs: a glyph, a verb (or a few words)
# with "…", then the elapsed time in brackets ("✢ Thinking… (51s · ↓ 3.2k tokens)", "✻ Compacting
# conversation… (1m 3s · …)"). Idle it reads "✻ Worked for 14s". Older versions said "esc to
# interrupt" in the brackets. A task list may sit between it and the box. Only Claude Code's own status
# glyphs count (seen live: · ✢ ✳ ✶ ✻ ✽ *), so ordinary output such as "- Retrying the upload… (10s,
# then 20s)" or "press esc to interrupt" on an idle screen isn't taken for a running turn. While a hook
# runs, that comes first: "(running PreToolUse hook · 3s · …)".
_BUSY = re.compile(r"^\s*[·✢✳✶✻✽*]\s+\S[^…\n]{0,80}?…\s*\((?:running [^·()\n]{1,60} · )?"
                   r"(?:(?:\d+h\s*)?(?:\d+m\s*)?\d+s(?=\s*(?:·|\)))|esc to interrupt)")
# At the start of a turn the status line is only "✶ Ebbing…", for as long as the first answer takes. Then
# the footer below the box tells: "… · esc to interrupt" is there during a turn and never when idle. A
# very narrow pane cuts it off ("esc to i…" at 40 columns); the grey prompt sign is left then.
_BUSY_FOOTER = re.compile(r"(?:^|·)\s*esc to interrupt\b")
BUSY_LOOK_BACK = 12  # non-empty lines above the box searched for the status line
# A line submitted while a turn runs leaves the box and waits above it, marked "⎿  Queued · …"
_QUEUED = re.compile(r"^\s*⎿\s+Queued\b")
# C0 and C1 control characters and DEL; a message must never act as keys
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Characters that show as nothing: zero-width spaces and joiners, direction marks, the byte order
# mark, tag characters (Unicode category Cf), variation selectors and the invisible fillers. Claude
# Code removes them from the input box itself ("Removed 2 invisible characters"), so a typed line
# holding one never matches what the box shows, and it would hide text from the reader anyway.
_INVISIBLE_EXTRA = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0"
                              "\U000e0100-\U000e01ef]")
# How Claude Code shows a long typed line in its box: "[Pasted text #2]" or "[Pasted text #2 +3 lines]"
_PASTED = re.compile(r"^\[Pasted text #\d+(?: \+\d+ lines?)?\]$")


def input_box(capture: str) -> list[str] | None:
    """The lines of the input box of a Claude Code pane, colours and suggestions removed (see _ANSI_DIM
    and _GREY_PROMPT).

    The box is what lies between the last two horizontal rules of the screen. None when there is
    no such box (a menu, a dialog, a pane that isn't Claude Code): then nothing may be typed."""
    lines = [_ANSI.sub("", _ANSI_DIM.sub("", _GREY_PROMPT.sub(r"\1\3\2", line))) for line in capture.splitlines()]
    rules = [i for i, line in enumerate(lines) if _RULE.match(line)]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2], rules[-1]
    box = lines[top + 1:bottom]
    if not box or not _PROMPT.match(box[0]):
        return None
    return box


def pane_busy(capture: str) -> bool:
    """True if the lines just above the input box, its grey prompt sign or the footer below it show a turn
    running. A line typed then can be taken as a paste and lose its Enter, so the adapter waits until the
    session is idle."""
    raw = capture.splitlines()
    lines = [_ANSI.sub("", line) for line in raw]
    rules = [i for i, line in enumerate(lines) if _RULE.match(line)]
    if len(rules) < 2:
        return False
    top, bottom = rules[-2], rules[-1]
    if _GREY_PROMPT.match(raw[top + 1]):
        return True
    above = [line for line in lines[:top] if line.strip()][-BUSY_LOOK_BACK:]
    return any(_BUSY.search(x) for x in above) or any(_BUSY_FOOTER.search(x) for x in lines[bottom + 1:])


def queued(capture: str, line: str) -> bool:
    """True if `line` waits above the input box as a queued message: the lines just before a
    "⎿  Queued" mark, from the prompt sign on, are that line (compared without whitespace)."""
    lines = [_ANSI.sub("", x) for x in capture.splitlines()]
    rules = [i for i, x in enumerate(lines) if _RULE.match(x)]
    if len(rules) < 2:
        return False
    above = lines[:rules[-2]]
    ours = _squash(line)
    for i, mark in enumerate(above):
        if not _QUEUED.match(mark):
            continue
        for j in range(i - 1, max(i - 40, -1), -1):  # a long line wraps over several screen lines
            if _PROMPT.match(above[j]):
                if _squash(_PROMPT.sub("", " ".join(above[j:i]), count=1)) == ours:
                    return True
                break
    return False


def box_text(capture: str) -> str | None:
    """What the input box holds, as one line (wrapped lines joined), or None without a box."""
    box = input_box(capture)
    if box is None:
        return None
    text = _PROMPT.sub("", " ".join(box), count=1).replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def input_is_empty(capture: str) -> bool:
    """True only if the input box exists and holds nothing but the prompt (and suggestions)."""
    box = input_box(capture)
    if box is None:
        return False
    text = "".join(box)
    text = _PROMPT.sub("", text, count=1)
    return text.replace(" ", " ").strip() == ""


def visible(text: str) -> str:
    """The text without characters that show as nothing (see _INVISIBLE_EXTRA); other spaces than
    the plain one become plain spaces."""
    text = "".join("" if unicodedata.category(ch) == "Cf" else " " if unicodedata.category(ch) == "Zs" else ch
                   for ch in text)
    return _INVISIBLE_EXTRA.sub("", text)


def one_line(text: str, limit: int = 2000) -> str:
    """The message as literal, visible text on one line: control characters and newlines become
    spaces, characters that show as nothing are left out, and the text is composed (NFC), as the box
    shows it: an "e" with a separate combining accent is shown, and must be typed, as one "é"."""
    flat = unicodedata.normalize("NFC", visible(_CONTROL.sub(" ", text)))
    return re.sub(r" {2,}", " ", flat).strip()[:limit]


# "ref" messages: what is typed comes only from these fixed words and a checked item id, never from
# text a client wrote (a title, label, note or owner). A typed line arrives as the session's own user
# input, so client-written text there would be a prompt-injection path.
MESSAGE_MODES = ("full", "ref")
_REF_KIND = {
    "wake": "reminder",
    "unblocked": "can start",
    "replan": "re-plan",
    "at_risk": "at risk",
    "nudge": "late",
    "escalate": "escalation",
    "notify": "late",
    "undeliverable": "undeliverable",
    "deliverer_silent": "deliverer silent",
    "outage": "outage summary",
    "running_check": "still running?",
    "recurring": "recurring",
}
_REF_NO_ITEM = {
    "outage": "Waypoint was down for a while (outage summary): read it with wp_messages",
    "deliverer_silent": "a deliverer stopped fetching its messages (deliverer silent): read it with wp_messages",
    "undeliverable": "a message could not be delivered (undeliverable): read it with wp_messages",
    "recurring": "a recurrence needs attention (recurring): read it with wp_messages",
}
_REF_FALLBACK = "check your items with wp_mine"
_ITEM_ID = re.compile(r"W-[1-9][0-9]{0,9}")


def ref_line(delivery: dict) -> str:
    """The fixed sentence a "ref" recipient gets: the item id and a fixed word for the kind, or a
    fixed sentence; anything unexpected gives the fallback. No client-written text, ever."""
    kind = delivery.get("kind")
    item = delivery.get("item")
    word = _REF_KIND.get(kind) if isinstance(kind, str) else None
    if word is None:
        return _REF_FALLBACK
    if item is None:
        return _REF_NO_ITEM.get(kind, _REF_FALLBACK)
    if not isinstance(item, str) or not _ITEM_ID.fullmatch(item):
        return _REF_FALLBACK
    return f"wake-up for {item} ({word}): read it with wp_get {item}"


def exact_targets(target: str) -> tuple[str, str]:
    """(the pane target, the session target) for tmux, matching the session NAME exactly. tmux takes
    `-t name` as an exact name first, then as the start of a name, then as a pattern, so with `agent`
    not running, `-t agent` would reach `agent-two` and type into the wrong session. `=name:` (pane
    commands) and `=name` (has-session) match only that name. Ids (`%3`, `@1`, `$0`) and targets that
    already start with `=` are left as they are."""
    if not target or target[0] in "%@$=":
        return target, target.split(":", 1)[0]
    name, _, rest = target.partition(":")
    window, dot, pane = rest.partition(".")
    # a window NAME is matched by its beginning too (`build` reaches `build-2`): `=build` is exact.
    # Indexes, ids and tmux's special tokens (+, -, !, ^, $, {…}) stay as they are.
    if window and not window.isdigit() and window[0] not in "@!+-^${=":
        window = "=" + window
    return f"={name}:{window}{dot}{pane}", f"={name}"


class TmuxAdapter:
    """Types the message into a tmux pane, but only into an empty input box.

    message="full" types the message's text; message="ref" types only a fixed sentence with the
    item id (see ref_line), for sessions that must never receive text written by other clients."""

    DEFAULT_SETTLE = 1.0
    # how long to watch a pane after Enter before calling the line not taken: a loaded machine can
    # redraw a pane seconds after the session took the line
    DEFAULT_WATCH = 8.0
    # after a typed line that never showed in the box: type nothing more into the pane for this long,
    # so a session that reads it late doesn't get the next line added to it
    HOLD = 120.0
    # ... and it is watched for this long: if it shows up in the box later, exactly as typed, in an
    # idle pane, it is cleared (see tidy). A session starting under load can draw it minutes late,
    # also together with the next message's line, typed after the hold.
    LATE = 1800.0
    # A line the watch couldn't confirm (no evidence either way after Enter, or never shown) is not
    # reported at once: on a loaded machine the pane often shows the evidence seconds later. The
    # adapter keeps the message pending and looks again each round for this long; only then is it
    # reported. While a line is pending, nothing else is typed into the pane.
    GRACE = 120.0
    # A pending line that sits in an idle box, exactly as before Enter, for this long is cleared and
    # typed again: shorter, and a pane that redraws late would get a second copy.
    STUCK = 30.0
    # A recipient's tmux server or session that isn't running is given this long to come back before
    # the adapter reports undeliverable, rather than waiting out the deliverer's 30-minute limit.
    GONE = 120.0

    def __init__(self, target: str, socket: str | None = None, prefix: str = "[waypoint] ",
                 tmux: str = "tmux", run=None, timeout: float = 5, message: str = "full",
                 settle: float | None = None, watch: float | None = None, sleep=time.sleep,
                 clock=time.monotonic):
        if message not in MESSAGE_MODES:
            raise ValueError("message must be full or ref")
        # seconds between looks at the pane after Enter, and how long to keep looking
        self.settle = self.DEFAULT_SETTLE if settle is None else settle
        self.watch = self.DEFAULT_WATCH if watch is None else watch
        self._sleep = sleep
        self._clock = clock
        self._hold_until = 0.0
        self.target = target  # as configured, for the log
        self._pane, self._session = exact_targets(target)
        self.socket = socket
        self.prefix = prefix
        self.message = message
        self.tmux = tmux
        self.timeout = timeout
        self._run = run or self._subprocess
        # per message id: how often its line wasn't taken (logged the first time, summed up at the end)
        self._not_taken: dict[str, int] = {}
        # typed lines that got no Enter and may still show in the box, in the order they were typed
        self._late: list[_Typed] = []
        # message id -> its typed line that isn't confirmed yet (see GRACE)
        self._checks: dict[str, _Check] = {}
        # when the recipient's tmux server or session was first seen missing (None while present)
        self._missing_since: float | None = None
        # when it was last seen missing, so a stale timer starts over after a quiet gap > GONE
        self._missing_last: float | None = None

    def _subprocess(self, args: list[str]) -> tuple[int, str]:
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return 127, ""
        return p.returncode, p.stdout

    def _tmux(self, *args: str) -> tuple[int, str]:
        base = [self.tmux]
        if self.socket:
            # a path is a socket file (-S); anything else a socket name (-L)
            base += ["-S", self.socket] if self.socket.startswith("/") else ["-L", self.socket]
        return self._run(base + list(args))

    def capture(self) -> str | None:
        code, out = self._tmux("capture-pane", "-p", "-e", "-t", self._pane)
        return out if code == 0 else None

    def ready(self):
        """True if the message may be typed now; otherwise RETRY, BUSY or Undeliverable.

        Not ready: no pane, a mode (in copy mode capture-pane still shows the normal screen, but
        typed keys go to the mode), anything in the input box or no box (RETRY), a missing tmux
        server or session (RETRY for GONE seconds, then Undeliverable), or a turn running
        (BUSY: a line typed then can lose its Enter, and the session would only read it at the
        end of the turn anyway). Whatever the box holds is never touched, also a line an earlier
        attempt typed: only the attempt that typed a line may clear it. The one exception is lines
        of ours that got no Enter (they never showed while we watched, or showed with other text): if
        the box later holds exactly one of them, or several run together, in an idle pane, within
        LATE seconds, it is cleared: see tidy. After a line of ours that
        never showed, nothing is typed for HOLD seconds, and nothing while a line of ours waits to be
        confirmed (GRACE)."""
        if self._clock() < self._hold_until or self._checks:
            return RETRY  # a pending line is settled only by its own re-check: until then, nothing else
        code, out = self._tmux("display-message", "-p", "-t", self._pane, "#{pane_in_mode}")
        mode = out.strip() if code == 0 else None
        if mode in ("0", "1"):
            self._missing_since = self._missing_last = None
            if mode == "1":
                return RETRY
        else:
            if code != 127 and self._session_gone():
                log.warning("recipient session not running for %d s; reporting undeliverable", self.GONE)
                return Undeliverable("recipient session not running")
            return RETRY
        cap = self.capture()
        if cap is None or input_box(cap) is None:
            return RETRY
        if pane_busy(cap):
            return BUSY  # whatever the box holds: it may be text typed during the turn
        if input_is_empty(cap):
            return True
        self._tidy(cap)  # emptied or not: type only in the next round, on a fresh look
        return RETRY

    def _session_gone(self) -> bool:
        """Called after display-message failed (not 127) or gave unexpected output. True once the
        target's session has been missing for GONE seconds; a gap longer than GONE between missing
        looks starts the timer over, and exit 127 (tmux timeout or missing binary) is never missing."""
        code, _ = self._tmux("has-session", "-t", self._session)
        if code == 0:
            self._missing_since = self._missing_last = None
            return False
        if code == 127:
            return False
        now = self._clock()
        if self._missing_since is None or (self._missing_last is not None and now - self._missing_last > self.GONE):
            self._missing_since = now
        self._missing_last = now
        return now - self._missing_since >= self.GONE

    def _in_mode(self) -> bool:
        """True if the pane is in a mode (copy mode, a choose list), or tmux can't say. capture-pane
        still shows the normal screen then, but keys go to the mode: an Enter there would end a
        person's copy mode and copy their selection."""
        code, out = self._tmux("display-message", "-p", "-t", self._pane, "#{pane_in_mode}")
        return code != 0 or out.strip() != "0"

    def tidy(self) -> None:
        """The deliverer calls this every round, also with no message for this pane. If a line of
        ours that got no Enter (it never showed while we watched, or showed with other text) is now
        all the box holds, exactly as typed, in an idle pane, clear it: it is still unsent, and it
        would block every later message to this pane (a session starting under heavy load can draw it
        minutes after the watch). The same for several such lines run together. Nothing is looked at
        unless such a line is remembered."""
        if not self._remembered() or self._in_mode():
            return
        cap = self.capture()
        if cap is None or input_box(cap) is None or pane_busy(cap) or input_is_empty(cap):
            return
        self._tidy(cap)

    def _remember(self, line: str, name: str) -> None:
        self._late.append(_Typed(line, name, self._clock() + self.LATE))

    def _remembered(self) -> bool:
        """Forget lines watched for LATE seconds; True if any are left."""
        now = self._clock()
        self._late = [t for t in self._late if now < t.until]
        return bool(self._late)

    def _made_of(self, text: str) -> list[_Typed]:
        """The remembered lines that `text` (without whitespace) consists of, with nothing before,
        between or after them; [] if it holds anything else. In the order they were typed (tmux keeps
        it), each at most once."""
        ends: dict[int, list[_Typed]] = {0: []}  # where a run of whole lines ends in `text` -> those lines
        for t in self._late:
            for end, lines in list(ends.items()):
                if text.startswith(t.line, end):
                    ends.setdefault(end + len(t.line), [*lines, t])
        return ends.get(len(text), [])

    def _tidy(self, cap: str) -> bool:
        """`cap` shows an idle pane, not in a mode, with text in the box. If that text is exactly a
        remembered line, or several run together (one showed late, after the next was typed), clear
        it (once: a clear that stops halfway is not tried again). True if the box is empty now."""
        if not self._remembered():
            return False
        ours = _squash(box_text(cap) or "")
        lines = self._made_of(ours)
        if not lines or any(c.ours == t.line for c in self._checks.values() for t in lines):
            return False  # a pending line is the pending check's to handle
        self._late = [t for t in self._late if not any(t is used for used in lines)]
        what, were = f"{lines[0].name}'s line", "it was"
        if len(lines) > 1:
            what, were = f"the lines of {', '.join(t.name for t in lines)}", "they were"
        if not self._clear(ours):
            log.warning("pane %s: %s showed in the box late; tried to clear it, but the box isn't "
                        "empty; left alone", self.target, what)
            return False
        log.warning("pane %s: %s showed in the box late, after %s reported; cleared", self.target, what, were)
        return True

    def settled(self, delivery_id: str) -> None:
        """The deliverer is done with this message: log the last of its not-taken cases, if repeated."""
        self._checks.pop(delivery_id, None)
        count = self._not_taken.pop(delivery_id, 0)
        if count > 1:
            log.warning("pane %s: %s's line wasn't taken %d times in all", self.target, delivery_id, count)

    def deliver(self, delivery: dict):
        if delivery.get("id") in self._checks:
            return self._recheck(delivery["id"])  # typed already: look, never type it again
        state = self.ready()
        if state is not True:
            return state
        body = ref_line(delivery) if self.message == "ref" else delivery["text"]
        text = one_line(self.prefix + body)
        if text.endswith(";"):
            text += " "  # tmux reads a trailing ";" as a command separator, even with -l
        # look again right before typing: never type over someone who just started
        state = self.ready()
        if state is not True:
            return state
        code, _ = self._tmux("send-keys", "-t", self._pane, "-l", "--", text)
        if code != 0:
            return RETRY
        name = delivery.get("id", "") or "a message"
        shown = self._shown(_squash(text))
        if shown is None:
            # never an Enter on a line we haven't seen: the session may not have read it yet, and an
            # Enter that arrives with the text can end up in the box as a line break
            log.warning("pane %s: %s's line didn't show in the box; no Enter, nothing typed for %d s",
                        self.target, name, self.HOLD)
            self._hold_until = self._clock() + self.HOLD
            self._remember(_squash(text), name)
            return self._pending(delivery.get("id", ""), _squash(text), False, "typed, but it didn't show in the box")
        if shown == "":
            # the other text may be an earlier line of ours that showed late: then tidy clears both
            log.warning("pane %s: other text showed in the box with %s's line; no Enter", self.target, name)
            self._remember(_squash(text), name)
            return Undeliverable("typed, but not submitted")
        return self._submit(shown, delivery.get("id", ""))

    def _looks(self) -> int:
        return max(1, math.ceil(self.watch / self.settle)) if self.settle > 0 else max(1, int(self.watch))

    def _shown(self, ours: str) -> str | None:
        """After typing: look every `settle` seconds, for up to `watch` seconds, until the box shows
        our line. Returns what the box shows (without whitespace): our line, or Claude Code's
        "[Pasted text #n]" for a long one (the box was empty right before we typed). "" if the box
        shows other text (someone typed too), None if it never showed all of our line."""
        for look in range(self._looks()):
            self._sleep(self.settle)
            cap = self.capture()
            now = box_text(cap) if cap is not None else None
            if not now:
                continue  # not drawn yet, or no box for a moment
            if _squash(now) == ours or _PASTED.match(now):
                return _squash(now)
            if ours.startswith(_squash(now)):
                continue  # only the start of our line is drawn so far
            return ""
        return None

    def _watch(self, ours: str) -> str:
        """After an Enter: look at the pane every `settle` seconds for up to `watch` seconds.

        `ours` is what the box showed before Enter. Taken only on evidence that the session has the
        line: the box is empty, our line waits above the box as a queued message, or the pane is busy
        and the box no longer holds our line (it was idle when we typed, so the turn is ours). A
        pane that can't be read, or a box that shows something else, is no evidence: keep looking.
        "taken"; "added" when the box holds our line with someone's text after it; "stuck" when the
        box still holds exactly our line, in an idle pane, at the end; "unsure" when it ends with no
        evidence either way."""
        last = "unsure"
        for look in range(self._looks()):
            self._sleep(self.settle)
            cap = self.capture()
            if cap is None:
                last = "unsure"
                continue
            text = box_text(cap)
            now = _squash(text) if text is not None else None
            if now is not None and now != ours and now.startswith(ours):
                return "added"  # our line still in the box, busy or not: not taken
            if input_is_empty(cap) or queued(cap, ours) or (pane_busy(cap) and now != ours):
                return "taken"
            if now == ours:
                # still our line: in a busy pane the turn isn't ours, and no second Enter goes there
                last = "unsure" if pane_busy(cap) else "stuck"
            else:
                last = "unsure"
        return last

    def _submit(self, ours: str, delivery_id: str = ""):
        """Enter, then make sure it took (see _watch). `ours` is what the box showed, without
        whitespace (Claude Code wraps long input). Only if the box still holds exactly that in an
        idle pane after the whole watch: Enter once more and watch again. If it is still stuck, clear
        it (this attempt typed it, and nothing was added) and try again in a minute; if our line got
        text added, or the watch saw no evidence either way, report "typed, but not submitted" and
        press nothing more. Before each of those keys the pane must not be in a mode (the watch can't
        see one): if it is, nothing more is sent."""
        name = delivery_id or "a message"
        first = delivery_id not in self._not_taken
        if self._in_mode():
            log.warning("pane %s: %s's line is typed, but the pane is in a mode; left alone", self.target, name)
            return Undeliverable("typed, but not submitted")
        for attempt in range(2):
            code, _ = self._tmux("send-keys", "-t", self._pane, "Enter")
            if code != 0:
                return Undeliverable("typed, but Enter failed")
            seen = self._watch(ours)
            if seen == "taken":
                return DELIVERED
            if seen == "added":
                return Undeliverable("typed, but not submitted")  # never press Enter on someone's text
            if seen == "unsure":
                return self._pending(delivery_id, ours, True, "typed, but not confirmed")
            if self._in_mode():
                # someone is scrolling back (or tmux can't say): never a key into a mode; our line stays
                log.warning("pane %s: %s's line wasn't taken, and the pane is in a mode; left alone",
                            self.target, name)
                return Undeliverable("typed, but not submitted")
            if attempt == 0 and first:
                log.warning("pane %s: %s's line wasn't taken; pressing Enter once more", self.target, name)
        # still exactly our line, typed by this attempt, idle for two whole watches: clear it
        why = f"{name}'s line after two Enters; trying again in a minute"
        if not self._clear(ours):
            log.warning("pane %s: tried to clear %s, but the box isn't empty; left alone", self.target, why)
            return Undeliverable("typed, but not submitted")
        if first:
            log.warning("pane %s: cleared %s", self.target, why)
        self._not_taken[delivery_id] = self._not_taken.get(delivery_id, 0) + 1
        return CLEARED  # nothing left behind; typed again, but not for a while

    def _pending(self, delivery_id: str, ours: str, entered: bool, reason: str):
        """Keep looking at a line we couldn't confirm, for GRACE seconds (see _recheck)."""
        if not delivery_id:
            return Undeliverable(reason)  # nothing to know it by when it comes again
        self._checks[delivery_id] = _Check(ours, entered, reason, self._clock() + self.GRACE)
        return PENDING

    def _recheck(self, delivery_id: str):
        """Look again at a pending line; never type it again. After Enter it counts as taken on the
        watch's evidence (an empty box, the line queued above it, or a busy pane without it in the box).
        Our line with someone's text after it is reported and left alone. Exactly our line in an idle
        box, for STUCK seconds after Enter, or as soon as a line that never showed shows: cleared
        (only if it is exactly ours, see _clear), and the message goes again later. A grey suggestion
        counts as no text, as everywhere (see _ANSI_DIM). No evidence by the end of GRACE: reported."""
        c = self._checks[delivery_id]
        now = self._clock()
        cap = None if self._in_mode() else self.capture()
        if cap is not None and input_box(cap) is not None:
            text = box_text(cap)
            box = _squash(text) if text is not None else None
            busy = pane_busy(cap)
            mine = box == c.ours and not busy
            if box is not None and box != c.ours and box.startswith(c.ours):
                # first: our line still in the box, busy or not, means it wasn't taken
                del self._checks[delivery_id]
                log.warning("pane %s: someone added text to %s's line; reported, left alone",
                            self.target, delivery_id)
                return Undeliverable("typed, but not submitted")
            if c.entered and (input_is_empty(cap) or queued(cap, c.ours) or (busy and box != c.ours)):
                del self._checks[delivery_id]
                log.warning("pane %s: %s's line was taken after all; delivered", self.target, delivery_id)
                return DELIVERED
            c.stuck_since = (c.stuck_since if c.stuck_since is not None else now) if mine else None
            if mine and (not c.entered or now - c.stuck_since >= self.STUCK):
                return self._clear_pending(delivery_id)
        if now >= c.until:
            del self._checks[delivery_id]
            log.warning("pane %s: no sign that %s's line was taken in %d s; reported, not retyped",
                        self.target, delivery_id, self.GRACE)
            return Undeliverable(c.reason)
        return PENDING

    def _clear_pending(self, delivery_id: str):
        c = self._checks.pop(delivery_id)
        self._late = [t for t in self._late if (t.line, t.name) != (c.ours, delivery_id)]
        how = "after Enter" if c.entered else "late, with no Enter"
        if not self._clear(c.ours):
            log.warning("pane %s: %s's line still sat in the box %s; tried to clear it, but the box isn't "
                        "empty; left alone", self.target, delivery_id, how)
            return Undeliverable("typed, but not submitted")
        log.warning("pane %s: %s's line still sat in the box %s; cleared, trying again in a minute",
                    self.target, delivery_id, how)
        return CLEARED

    def _clear(self, ours: str) -> bool:
        """Clear our own line from the box; True once the box is empty. Claude Code's C-u deletes only
        back to the start of a screen line, so a wrapped line takes one per line: send C-u again
        while what is left is the start of our line, at most once per box line and one more. Stop at
        anything else (someone's text), a pane that can't be read, or a mode. Nothing at all is sent
        unless the box holds exactly our line right before the first C-u."""
        cap = self.capture()
        box = input_box(cap) if cap is not None else None
        if box is None or _squash(box_text(cap) or "") != ours:
            return False  # not (only) our line any more: a person's text is never cleared
        for i in range(len(box) + 1):
            if i and self._in_mode():
                return False
            code, _ = self._tmux("send-keys", "-t", self._pane, "C-u")
            if code != 0:
                return False
            self._sleep(self.settle)
            cap = self.capture()
            if cap is None:
                return False
            if input_is_empty(cap):
                return True
            text = box_text(cap)
            if not text or not ours.startswith(_squash(text)):
                return False
        return False


# ---------------------------------------------------------------------- HTTP adapters

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirected POST would be followed as a GET without the message (301-303), and a 200 at the
    end would count as delivered while nothing arrived. A 3xx comes back as an error instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _TotalLimit:
    """An HTTP connection that is cut TOTAL times its timeout after it starts to connect. The timeout
    itself is for each read, so an endpoint that sends a byte now and then could hold the deliverer,
    and with it every other recipient's messages, for as long as it likes."""

    TOTAL = 3
    _timer = None
    _over = False

    def connect(self):
        self._timer = threading.Timer(self.TOTAL * self.timeout, self._cut)
        self._timer.daemon = True
        self._timer.start()
        super().connect()
        if self._over:  # it ran out before there was a socket to cut
            raise TimeoutError("the endpoint took too long")

    def _cut(self):
        self._over = True
        try:
            # On the connection itself, not SSLSocket.shutdown(), which takes the TLS state away from
            # under the thread that is reading. Only the reading side: that thread then sees a plain
            # end and keeps what it has; with the sending side closed too, TLS can't say goodbye and
            # a status that had arrived would be lost in an error.
            socket.socket.shutdown(self.sock, socket.SHUT_RD)
        except (OSError, TypeError):
            pass  # OSError: closed meanwhile; TypeError: there is no socket yet (self.sock is None)

    def getresponse(self):
        try:
            return super().getresponse()
        finally:
            self._timer.cancel()

    def close(self):
        if self._timer is not None:
            self._timer.cancel()
        super().close()


class _HTTPConnection(_TotalLimit, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_TotalLimit, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._context)


_POST_OPENER = urllib.request.build_opener(_NoRedirect, _HTTPHandler, _HTTPSHandler)


def _post(url: str, data: bytes, headers: dict, timeout: float):
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with _POST_OPENER.open(req, timeout=timeout):
            return DELIVERED  # the status decides; the answer's body is never read
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            return Undeliverable(f"the endpoint redirects (HTTP {e.code}); give its final URL")
        if 400 <= e.code < 500 and e.code not in (408, 429):
            return Undeliverable(f"the endpoint refused it (HTTP {e.code})")
        return RETRY
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return RETRY


class PushAdapter:
    """A push notification, e.g. to an ntfy topic: the summary (title and owner) only, because push
    channels may be public."""

    def __init__(self, url: str, title: str = "Waypoint", priority: str | None = None, timeout: float = 10):
        self.url = url
        self.title = title
        self.priority = priority
        self.timeout = timeout

    def deliver(self, delivery: dict):
        headers = {"Title": one_line(self.title, 100), "Content-Type": "text/plain; charset=utf-8"}
        if self.priority:
            headers["Priority"] = one_line(self.priority, 20)
        return _post(self.url, one_line(delivery["summary"], 140).encode("utf-8"), headers, self.timeout)


class WebhookAdapter:
    """A POST of the delivery as JSON, for other people's setups."""

    def __init__(self, url: str, timeout: float = 10):
        self.url = url
        self.timeout = timeout

    def deliver(self, delivery: dict):
        body = json.dumps({"delivery": delivery}).encode("utf-8")
        return _post(self.url, body, {"Content-Type": "application/json"}, self.timeout)
