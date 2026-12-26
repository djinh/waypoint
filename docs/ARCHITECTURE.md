# Architecture

Waypoint is one daemon, `waypointd`, with an HTTP API. Everything else (the MCP server, `wp`,
the deliverers, pages) is a client of that API. This page describes the code; the API itself is
in [API.md](API.md) and [api/openapi.yaml](api/openapi.yaml).

## Modules (`src/waypoint/`)

| Module | Does |
| --- | --- |
| `server.py` | `waypointd`: loads the config, opens the database, binds the listen addresses, runs uvicorn. Also the local commands: `client add`, `client rotate` and `client route` (tokens go to a 0600 file, never to the terminal), `backup` and `check`. |
| `config.py` | The TOML configuration and its safety checks (loopback by default, wildcard addresses refused, a valid time zone and ladder), and the check that the clients it names exist. |
| `api.py` | The Starlette app: the token guard (pure ASGI middleware), the routes, query parsing, error responses. Handlers stay thin; the store does the work. |
| `store.py` | Clients, tracks and items in SQLite; validation beyond the schema; permissions; conditions and loop refusal; derivation of states and flags; history. |
| `monitor.py` | `/v1/status` (what needs attention), `/metrics` (Prometheus counts), and `waypointd backup` (a consistent database copy and a JSON export, and removing those older than `backup.keep_days`). |
| `events.py` | `/v1/events`: the broadcaster that turns committed changes into server-sent events. |
| `views.py` | The two read models, built from serialized items; they load only the items they show. |
| `scheduler.py` | The scheduler: a pass every 15 seconds re-derives what time changes, sends wake-ups, climbs overdue ladders and catches up after an outage. |
| `deliveries.py` | Handing messages to deliverers: the queue per deliverer, leases, the long-poll and its thread-safe signal, acknowledgements, withdrawal of stale messages, silent deliverers. |
| `client.py` | A small client for the API (standard library only), shared by the deliverer, the mail watcher, the MCP server and `wp`. The token comes from a file and goes only into the Authorization header. |
| `deliver.py` | `waypoint-deliver`, the deliverer: long-polls its queue, hands each message to its recipient's adapter, retries, gives up after 30 minutes, confirms. |
| `imapwatch.py` | `waypoint-imap-watch`, the mail watcher: looks at one IMAP mailbox read-only and puts one item on an owner's list when new mail arrives; a client of the API with role `agent`. |
| `mcp_server.py` | `waypoint-mcp`, the MCP server for one agent session: nine tools over the API (stdio, with `stdio_mcp.py`; or the official MCP Python SDK with `WAYPOINT_MCP=old`). |
| `stdio_mcp.py`, `mcp_schemas.json` | A small MCP server with the standard library only, for a quick start: for valid requests the same protocol versions, argument checks and error texts as the SDK, compared message by message in the tests (some malformed requests that the SDK refuses are served). The tools' schemas are made with the SDK (`scripts/freeze_schemas.py`). |
| `wp.py` | `wp`, the command line: the same operations for scripts and humans, plus tracks and clients. |
| `present.py` | Shared by the MCP server and `wp`: reading the times, conditions, schedules and ids people type; items, recurrences and messages as one line. |
| `adapters.py` | The adapters: `tmux` (types into an empty input box only), `push` (the summary only), `webhook` (the delivery as JSON). |
| `messages.py` | `Outbox`: composes messages (text for agents, a title-and-owner summary for push) and writes them; turns `unblocked`, `met` (a running item's condition; sent as kind `unblocked`) and `replan` transitions into messages. |
| `schema.py` | Validates request bodies against the contract's own schemas (`openapi.json`, a copy of `docs/api/openapi.yaml`). |
| `contract.py` | Reads the contract's limits for help texts; standard library only, for the clients. |
| `content.py` | The content check on free text. |
| `db.py` | SQLite connection settings and the numbered migrations. |
| `clock.py`, `timeutil.py` | The time source (faked in tests) and timestamp/day parsing. |
| `errors.py` | `ApiError` and the error codes. |
| `recur.py` | Schedules of recurring items: checking them, and the next occurrence in a zone (pure). |
| `recurrences.py` | Recurrences: create, read, change, pause, stop, check-ins; who may do which; their history; what happens when a client is retired. The scheduler creates the occurrences. |

## Data

One SQLite file in write-ahead mode, foreign keys on. `PRAGMA user_version` holds the schema
version; `db.MIGRATIONS` is the ordered list of migrations, each run once; all pending ones run in
one transaction, so a failure leaves the database as it was. An applied migration is never edited.

- `items`: one row per item. Ids are `W-<num>` over an `AUTOINCREMENT` key, so they are never
  reused. Derived values (`state` for next/waiting, `late`, `at_risk_from`) are stored, so reads
  and filters are cheap and every change to them is in the history.
- `conditions`: an item's conditions, each either another item (`dep`) or a time (`at`), with
  `met_at` once met.
- `history`: every change to an item, by a client or by Waypoint itself (`by` is NULL).
- `tracks`: title, lead, note, order, and whether it is archived.
- `clients`: name, role, label, deliverer and the SHA-256 of the token (never the token).
- `deliverers`: when each deliverer last fetched, and whether its silence was reported.
- `recurrences`, `recurrence_history`: the templates with their schedules, and every change, occurrence
  and check-in. An occurrence is a row in `items` that names its recurrence.
- `messages`: every message Waypoint sends, written the moment it falls due, in the same
  transaction as its cause, with its delivery state (lease, attempts, confirmation, withdrawal).
- `wakes`: which wake-up (item, `wake_at`) was handled, and how: sent, dropped, cancelled.
- `ladder_steps`: the overdue steps taken (or skipped in a catch-up) per item and due time.
- `passes`: the time of every scheduler pass of the last day.

Confirmed or withdrawn messages are deleted after 30 days (each left a line in its item's history);
unconfirmed ones are kept however old, and so are items, their history, wake-ups and ladder steps:
the file grows with use (about a few kilobytes per item with its history), which SQLite handles
well into hundreds of thousands of items.

At start the daemon reads the whole file once, front to back, before it opens the database (at most
256 MB): the first pass needs most of it, and on a disk that is busy (a machine that just booted)
thousands of small reads take minutes. While it runs it keeps up to 32 MB of the database in memory.

The database runs with `synchronous = NORMAL`: a crash of Waypoint loses nothing that was
committed, and the file stays consistent after a power loss or an OS crash, but the last
transactions before such a loss may be missing. A message is written in the same transaction as
its cause, so either both are kept or neither is.

## Writes and derivation

Every write runs in one transaction (`BEGIN IMMEDIATE`), and inside it, after the change,
`Store.recompute()` brings everything derived in line with the data and the clock:

1. conditions: an item condition is met when its item is done; a time condition when the time
   has passed;
2. states: `next` when every condition is met, else `waiting` (`running`, `done`, `dropped`
   are left alone);
3. `late`: past `due_at` and still open;
4. `at_risk_from`: for an open item, the late or dropped items it waits on, directly or through
   others, by conditions not yet met. Found from each late or dropped item down to what it holds up:
   those are few, and a walk up from every open item would grow with the square of the graph.

It recomputes the whole graph each time. That keeps the rules in one place and the picture
consistent; a group of agents has hundreds of open items, not millions. Each change is written
with a history event, and the changes someone should hear about come back as `Transition`s
(`unblocked`, `met` for a running item's condition, `replan`, `late`, `at_risk`). Listeners
registered on the store get them inside the same transaction, so a wake-up commits or rolls back
together with the change that caused it. `late` and `at_risk` send nothing by themselves: the overdue
ladder tells people about those.

Loops are refused in the same transaction as the write: after the new conditions are inserted, a
search from the item through item conditions looks for a way back to it; if there is one, the
transaction rolls back and the API answers `409 loop` with the path.

## The scheduler

`Scheduler.run_pass()` is one transaction, run every `pass_seconds` (15) by a task in the app's
lifespan (the first pass runs before the app takes requests):

1. Record the pass. If the previous pass is more than `outage_seconds` (60) ago, Waypoint was down
   from that pass until now: the **outage**. Passes older than a week and
   settled messages older than 30 days are deleted.
2. `recompute()`: time conditions met, `late` set; transitions become `unblocked`/`replan`
   messages.
3. **Wake-ups** whose time has come and that weren't handled: a `wake` message to the owner. An
   item that is done or dropped has its wake-up cancelled. A wake-up that fell due during an outage
   carries a late note, or is dropped if the item's owner changed it after that time.
4. **Ladders**: for each open item past `due_at` that its owner hasn't changed since then (after the
   change that set this due time; a coordinator's or a human's note doesn't count), the steps whose
   time has come and that weren't taken. A step's time is `start + after`, where `start` is the due
   time, or the moment the due time was set if that was later (an item created or re-dated already
   late starts with a nudge). After an outage only the steps at the furthest time are taken and
   earlier ones are recorded as skipped: no burst of every missed step. Steps: `nudge` → owner,
   `escalate` → coordinator, `notify` → the named human (title and owner only), `flag` → an
   `at_risk` message to the owner of every open item downstream.
5. **The running lease**: a running item whose `running_until` passed gets one `running_check`
   message to its owner (the message's number is kept on the item: that is `running_overdue`).
   When the deliverer confirms the check, the item's lapse time is set to that moment plus the
   grace; a pass after an outage moves pending lapse times later by the outage's length. At its
   lapse time the item goes back to `next`/`waiting` as Waypoint's own change. The owner's
   updates renew the lease and forget the check (and withdraw it if it's still queued). Items
   that were running before leases existed get one at the first pass (now plus the lease).
6. **Recurrences**: each active recurrence whose `next_at` has come (up to 5 minutes early for one with
   check-ins) gets its occurrence, an ordinary item, as its overlap and catch-up rules say. Each runs
   in its own savepoint: one that fails is rolled back and paused, the coordinator is told, and the
   pass goes on.
7. The pass hooks: deliverers that went silent are reported (see Deliveries).
8. After an outage, one `outage` summary to the coordinator.

Each step is recorded with its messages in the same transaction, so it runs once, also across
restarts. Delays are absolute durations (`1d` is 24 hours, also across a daylight-saving change);
times in message texts are local to the deployment's zone.

## Deliveries

A recipient is registered with one deliverer (`clients.deliverer`, set with `waypointd client
route` or `client add --deliverer`). A deliverer's queue is every message of its recipients that is
not confirmed, not withdrawn and not under a lease. `fetch()` hands them out oldest first, taking a
lease (`lease_seconds`, 120) and raising `attempt`; it also records the deliverer's last contact.

`GET /v1/deliveries` is async: it registers with a `Signal`, looks, and if nothing is ready waits on
the signal until the wait is over or the earliest lease runs out. `Outbox.add()` fires the signal
for every new message, from whatever thread wrote it (`call_soon_threadsafe`), so a long-poll
answers within moments of a message falling due and holds no thread while it waits. Nothing is
handed out until the answer is being built, so a client that disconnects loses nothing: its
messages come again when their leases run out. A poll that has waited checks its token again before
it looks, so a deliverer that was retired or got a new token meanwhile is handed nothing.

Withdrawal is hooked to the store: `Store.change_listeners` (the owner changed an item, someone
closed it, or it got a new due time) and the transitions (an item went back to `waiting`). A
scheduler pass hook reports deliverers that serve someone and haven't fetched for `silent_seconds`
(300), once per silence.

## The deliverer

`waypoint-deliver --config deliver.toml` runs once per host and user where recipients live (see
`deliver.example.toml`). Its configuration says, per recipient, which adapter reaches it and how
(a tmux target, a push URL, a webhook URL); Waypoint never holds any of that.

The loop: fetch (`wait=60`, or 5 seconds while something is pending), take in the new messages
(ignoring ids already pending, and confirming without delivering again ids it delivered before
whose confirmation was lost), try each pending message whose retry time has come, and confirm what
is settled. An adapter answers one of:

- delivered;
- undeliverable, with a short reason;
- retry: nothing could be sent now; asked again after 5 seconds;
- busy: the recipient is working; asked again after 5 seconds;
- pending: sent, but not confirmed yet; asked again after 5 seconds, and the adapter then only looks;
- cleared: the adapter removed its own line, which wasn't taken; tried again after a minute.

A message is confirmed `undeliverable`, and Waypoint tells the coordinator, when its recipient could
not be reached for 30 minutes, or 4 hours after this run's first try at the latest. The 30 minutes
start when the recipient was first found blocked (idle, but nothing could be typed), and start over
whenever it is busy again. Both count from this run's first try, not from the first hand-out: a new
run doesn't know whether the recipient was busy before. After the host slept (the wall clock moved
while the monotonic clock didn't) they start over too, so time asleep isn't time blocked.

A held message that the server stops handing out (it hands an unconfirmed one out again after every
lease) was withdrawn. After two leases without it, over at least three fetches that worked and weren't
full, the deliverer drops it, neither typing nor confirming it; never while its line is still being
checked (pending). Waypoint being down means back-off (1, 2, 4 … 60 seconds).

### The tmux adapter

It types a message into the recipient's pane, but only into an empty input box, and then checks that
the session took it. Text it didn't type is never touched.

**Finding the pane.** The configured target is resolved with exact names: `main` becomes `=main:` for
pane commands and `=main` for `has-session`, and a window name `build` becomes `=build`. tmux would
otherwise take a name as the start of a longer one, so with `main` not running a message would land in
`main-2`. Pane, window and session ids (`%3`, `@1`, `$0`) are used as they are.

**Finding the input box.** The adapter captures the pane with its colours (`capture-pane -p -e`). The
input box is what lies between the last two horizontal rules; a rule may carry a short label, such as
the session name Claude Code draws into the top rule of a named session. Colours and suggestions are
removed. A suggestion is text Claude Code offers but nobody typed: dim (`ESC[2m … ESC[0m` or
`ESC[22m`), or from Claude Code 2.1.348 on grey 240 (`ESC[38;5;240m … ESC[39m`). Typed text has no
colour. During a turn the prompt sign `❯` itself may have that grey; it still counts as the prompt.

**When it types.** Only when all of this holds; it looks twice, the second time right before typing:

- The pane is not in a mode (`#{pane_in_mode}`). In copy mode the screen still shows an empty box, but
  keys go to the mode and the message would be lost.
- There is an input box. A menu, a dialog or another program has none.
- No turn is running. During a turn, Claude Code's status line above the box shows a verb (or a few
  words) with "…" and the elapsed time; a task list may sit between it and the box, so the last 12
  non-empty lines above the box are searched. The start of a turn shows no time yet, so `esc to
  interrupt` in the footer below the box counts too, and so does the grey prompt sign. A line typed then can be taken as a paste and lose its
  `Enter`, and the session would only read it at the end of the turn anyway.
- Nothing is left in the box after the prompt sign.
- No line of the adapter's own is pending in this pane, and the pane is not on hold (both below).

Otherwise the delivery waits.

**What it types.** The message as literal text on one line (`send-keys -l --`):

- control characters and newlines become spaces;
- characters that show as nothing are left out (zero-width spaces, direction marks, variation
  selectors);
- the text is composed (NFC), as the box shows it;
- a `;` at the end gets a space after it, because tmux would read it as a command separator.

With `message = "ref"` it types a fixed sentence instead (`adapters.ref_line`), built from a fixed word
for the message kind and the item id, checked against `W-<n>`. A message without an item (an outage
summary, for example) gets a fixed sentence that points to `wp_messages`; anything unexpected gives
"check your items with wp_mine". No client-written text (titles, labels, notes, owners) is ever typed
in that mode.

**Before `Enter`.** The adapter looks every second, for up to 8 seconds, until the box shows the line,
or `[Pasted text #n]`, which is how Claude Code shows a long one. If the box shows only the start of
the line, it keeps looking. Then it sends a separate `Enter`. There are two cases without an `Enter`:

- The line never shows. The message becomes pending (below), and nothing more is typed into the pane
  for 2 minutes (`TmuxAdapter.HOLD`), so a session that reads the line late doesn't get the next message
  added to it.
- Other text shows with the line. The message is reported "typed, but not submitted".

In both cases the adapter remembers the line for 30 minutes (`TmuxAdapter.LATE`), because it may still
show up in the box; the other text may itself be an earlier line that showed late. If an idle pane's box
then holds exactly a remembered line, the adapter clears it: it is unsent, and would block every later
message to that pane. The same goes for several remembered lines run together, in the order they were
typed and with nothing else before, between or after them. The deliverer gives each adapter a look every
round (`tidy()`), so this happens even when no message is waiting.

**After `Enter`.** The adapter watches the pane, looking every second for up to 8 seconds: a loaded
machine can redraw a pane seconds after the session took the line.

- The line was taken: delivered. This needs evidence: the box is empty, the line waits above the box as
  a queued message ("⎿  Queued"), or the pane turned busy and the line is gone from the box (the pane
  was idle when the line was typed, so the turn is ours).
- The line has someone's text after it: no second `Enter`; reported "typed, but not submitted".
- At the end of the watch the box still holds exactly what it showed before `Enter`, in an idle pane:
  `Enter` once more, and a second watch. If the line is still there after that, it is cleared, and the
  message is tried again after at least a minute, so a pane where `Enter` keeps failing isn't retyped
  every few seconds.
- No evidence either way, because the pane can't be read or the box holds other text: the message
  becomes pending.

**Pending.** A pending message is not reported at once, because a loaded machine often shows the
evidence seconds later. It stays pending for up to 2 minutes (`TmuxAdapter.GRACE`). The deliverer asks
again every 5 seconds; the adapter then only looks and never types the line again, and nothing else is
typed into that pane.

- Evidence as above, after an `Enter`: delivered.
- The line has someone's text after it: reported "typed, but not submitted", and left alone.
- The box holds exactly the line, in an idle pane: it is cleared, and the message is typed again a
  minute later. A line that had no `Enter` is cleared at once. One that had is cleared after 30 seconds
  in the box (`TmuxAdapter.STUCK`), so a pane that redraws late doesn't get a second copy.
- No evidence by the end: reported "typed, but not confirmed", or "typed, but it didn't show in the
  box". Nothing more is sent.

**Clearing a line.** The adapter sends `C-u`, which in Claude Code deletes only back to the start of a
screen line. It sends it again while what is left is the start of the line, at most once per box line
and once more, with a look after each, and stops at anything else. It sends nothing unless a look right
before the first `C-u` shows exactly the line. Apart from the remembered lines above, only the attempt
that typed a line may clear it: a line left by an earlier attempt or an earlier deliverer process, or
recalled with the Up arrow, blocks the box like anyone's text.

**Modes, again.** The watch can't see copy mode. So the adapter asks again whether the pane is in a mode
before each `Enter`, before it clears a line, and before each further `C-u`. If it is, nothing more is
sent, and a message being submitted is reported "typed, but not submitted".

**Logs.** Each case is logged, without the text. When a message's line isn't taken more than once, the
first time is logged, and the total when the message is settled. Failure reasons never quote the pane.

**tmux itself.** A `socket` starting with `/` is a socket file (`-S`), anything else a socket name
(`-L`). Every tmux call has a timeout. A missing tmux binary or pane means "try again later". If the
recipient's tmux server or session is not running (checked with `has-session` when `#{pane_in_mode}`
fails or gives unexpected output), the message is reported undeliverable after 2 minutes
(`TmuxAdapter.GONE`); a tmux timeout never counts as missing.

### The push and webhook adapters

They send one POST: the summary as text, or the whole delivery as JSON. A 2xx answer means delivered. A
4xx answer other than 408 and 429 means undeliverable. Anything else (a timeout, no connection, a 5xx)
means retry. One request takes at most 30 seconds in all (10 for each step), however slowly the
endpoint answers, so it can't hold up the other recipients. (Only a name with several dead addresses
takes longer: 10 seconds for each.) A status that arrived in time counts, even if the rest didn't.
Failure reasons never quote the URL.

## The mail watcher

`waypoint-imap-watch --config imap-watch.toml` (see `imap-watch.example.toml`) watches one IMAP
mailbox for one owner. It is a separate process and an ordinary client of the API (role `agent`,
its own token), like the deliverer; `waypointd` never opens a connection to a mail server.

**The mailbox, read-only.** It keeps one TLS connection (`imaplib.IMAP4_SSL`, the default SSL
context: certificate and host name verified, TLS 1.2 or later; `ca_file` replaces the system's CAs,
it never turns verification off). After `LOGIN` it asks `CAPABILITY` once (imaplib keeps only the
greeting's list, and many servers name `UNSELECT` only to a logged-in client). Each round, every
`poll`, it asks `STATUS (UIDNEXT UIDVALIDITY)`, which needs no selected mailbox. Only when it is
about to create an item does it count the new messages: `EXAMINE` (read-only), `UID SEARCH UID n:*`
(UIDs only), then `UNSELECT` if the server names it, otherwise `CLOSE`, which removes nothing after
`EXAMINE` (RFC 3501, 6.4.2). It never sends `SELECT`, `FETCH`, `STORE`, `COPY` or `EXPUNGE`: no
header or body is read, no flag changes, so mail content, which is untrusted, never reaches
Waypoint. Every call has a 30-second timeout. A failure drops the connection; a kept connection that
fails is replaced once at once (the server closed it meanwhile), otherwise the watcher waits 30
seconds, doubling to 15 minutes, and never less than `poll`. Error messages name the step and the
kind of failure (`login: error`, `connect: SSLCertVerificationError`), never the server's words, and
the password is never logged. The password comes at start from `password_command` (an argv list
from the config, run without a shell, stdin closed, error output discarded, 30-second timeout, first
line of its output; a command that prints more than 64 KiB is stopped; a failure at start is exit
status 1, so systemd tries again) or from `password_file`. After a refused login it is got again the
same way before the next try, so a changed password needs no restart and the old one isn't sent on
and on; while it can't be got, there is no login. An answer out of bounds (a UID that is not a number
from 1 to 2^32-1, of at most 10 digits) counts as such a failure; nothing from it is kept. No
exception leaves the loop: a state file that can't be written is logged ("state file: cannot write
(PermissionError)"), kept in memory, written again at the start of every round and retried with the
same pauses; anything unexpected is logged by its type only, the connection dropped, and the round
retried the same way.

**Items.** The state is the mailbox's `UIDVALIDITY`, a baseline `UIDNEXT` (mail below it is accounted
for) and when it was taken, the open item's id, and when the last item was created:

1. No state, a state for another mailbox, a new `UIDVALIDITY` (or `UIDNEXT` going down): take the
   current `UIDNEXT` as the baseline; no item.
2. An open item: read it (`GET /v1/items/{id}`). Still `next`, `running` or `waiting`: nothing more
   this round, however much mail comes. Done, dropped or gone: forget it.
3. `UIDNEXT` above the baseline and the last item at least `min_gap` ago: count. None left (moved or
   deleted meanwhile): move the baseline, no item. Otherwise look for an open item of the owner on
   the track with the same title and follow it; only if there is none, create one (`kind` task, the
   configured title, the note "3 new since 11:40 UTC", `wake_at` now plus `wake`). The baseline moves
   to the new `UIDNEXT`, unless the item found isn't the one this mail asked for.

Mail that comes while an item is open stays above the baseline, so when the item is closed, a new one
follows (after `min_gap`). The look in step 3 makes creation safe to repeat: an item whose creation got
no answer is found by its title and note instead of doubled, and the baseline is the one from when it was
asked for, so mail that came since is still told. Any other open item with the title
(another watcher's, or one left from before a lost state file) is followed too, so the owner has one at
a time, but it says nothing of this mail: the baseline stays, and the mail gets its own item after
that one is closed. The
watcher created the item for another owner, so the API would let it change it while open; it never
does.

The state file is JSON, written to a 0600 temporary file in the same folder, flushed and renamed, so
it is either the old state or the new one. It names the mailbox only by a hash of server, port, user
and mailbox name, and by default its path holds that hash too (`imap-watch-<hash>.json`), so two
watchers never share a file unless configured to. A file that can't be read as state, whose fields
don't fit together, or that belongs to another mailbox is replaced by a new baseline, with a warning
(the open item of another mailbox's state is not followed).

## The MCP server

`waypoint-mcp` is started by the agent's client for each session, over stdio. It reads the
session's client name from `WAYPOINT_NAME`, the API's address from `WAYPOINT_URL` and the token
from `WAYPOINT_TOKEN_FILE` (default `~/.config/waypoint/tokens/<name>.token`). Its nine tools
(`wp_mine`, `wp_list`, `wp_get`, `wp_add`, `wp_update`, `wp_done`, `wp_ask`, `wp_messages`, `wp_recur`) each make one to a
few API calls and answer in short text, one line per item; descriptions stay under 200 characters
because they cost context in every session. Its only conveniences are on input: item ids and times
as plain strings (a time without a zone is read in the machine's local zone), a day for `when`, a day
for a due time or an "until", meaning its end (a wake-up needs a time), and an empty string to clear a
field. Every rule is the daemon's. Errors are the API's code and message,
or "Waypoint unavailable".

## The event stream

`Store.tx()` notes which items (every history event), recurrences and tracks a transaction touched,
and after the commit calls `Store.commit_listeners`. The `Broadcaster` turns each into one event with
a sequence number, keeps the last 1000 for clients that reconnect with `Last-Event-ID`, and puts it
on every subscriber's asyncio queue with `call_soon_threadsafe`. A full queue (a reader too slow)
is replaced by a single `reset`. Each stream checks every second whether its client went away, so
connections are let go at once; `waypointd serve` gives open streams 5 seconds when it stops. At each
heartbeat a stream re-checks its token, so a retired or rotated client's stream ends; one client may
hold at most 10 streams.
Waiting long-polls are answered at once, with no deliveries, when it stops.

## Requests

`TokenGuard` checks the bearer token before routing, so a request without a valid token learns
nothing (not even whether a path exists). Bodies are limited to 64 KiB, must be JSON objects, and
are validated against the contract's schemas, which refuse unknown fields. Error messages name the
field, never the value. Store calls run in a thread pool; the store serializes its own access to
the database connection.

## Tests

`tests/` uses pytest. Servers bind 127.0.0.1 on a port the OS hands out, databases live in
`tmp_path`, time comes from a `FakeClock`. `test_views_examples.py` replays the invented scenario
of `examples/make_examples.py` through the store and checks that the daemon's views equal the
committed examples.
