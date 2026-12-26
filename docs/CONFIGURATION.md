# Configuration reference

Every setting a Waypoint deployment makes, where it is set, its default and what it does. Waypoint
ships with safe defaults: it listens on `127.0.0.1` only, every request but the health check needs
a token, and the daemon never runs a command (a deliverer only calls `tmux` to type a line). Your own values (addresses, names, paths, push URLs) belong in
your configuration files, never in this repository.

| Where | What | Read by |
| --- | --- | --- |
| `waypoint.toml` (`--config`) | the daemon: listening, database, time zone, timings | `waypointd` |
| `deliver.toml` (`--config`) | one deliverer: its token and how each recipient is reached | `waypoint-deliver` |
| `imap-watch.toml` (`--config`) | the optional mail watcher: its token, the mailbox, the item it creates (section 9) | `waypoint-imap-watch` |
| environment `WAYPOINT_*` | a client's name, token file and the daemon's address | `waypoint-mcp`, `wp` |
| token files | each client's token | every client |
| systemd units | users, paths, start, hardening, backup schedule | systemd |
| the MCP client's config | how agent sessions start `waypoint-mcp` | e.g. Claude Code |

## 1. The daemon: `waypoint.toml`

Passed as `waypointd --config FILE …`. Every key is optional; the file may be empty or absent (then
all defaults apply). Unknown sections and keys, and values of the wrong type, are refused with the
key's name, so a typo can't fall back to a default unnoticed. The commented example is
[`config.example.toml`](../config.example.toml). `waypointd --config FILE check` checks a file
without starting anything: the keys, and that the coordinator and the ladder's `notify` targets are
registered clients (the database is opened read-only and never migrated; `--config-only` skips it).

| Key | Default | What it does |
| --- | --- | --- |
| `server.listen` | `["127.0.0.1"]` | The IP addresses to listen on, each named. `0.0.0.0`, `::` and host names are refused. Add a private-network address of the machine to reach Waypoint from other hosts. |
| `server.port` | `7130` | The TCP port, the same on every address. |
| `store.database` | `/var/lib/waypoint/waypoint.db` | The SQLite file. Created and migrated at start; the directory must exist and be writable by the daemon's user. |
| `site.tz` | `UTC` | IANA time zone for times shown to people, for day-precision dates (`when` with precision `day`), and the default zone of recurrence schedules (`daily 09:00` without its own `tz` is 09:00 in this zone). Stored times are always UTC. |
| `site.done_days` | `3` | How many days done and dropped items stay in the views (0 or more). |
| `site.coordinator` | first client with role `coordinator` | The client told about escalations, undeliverable messages, silent deliverers and outages. If set, it must be a registered coordinator, or `waypointd serve` refuses to start. |
| `site.default_ladder` | nudge at `0m`, escalate and flag at `1h` | The overdue ladder for items without their own: a list of `{after, action[, to]}`, `after` a delay like `0m`, `90m`, `2h`, `1d`; `action` one of `nudge`, `escalate`, `notify` (needs `to`, a registered human, checked at start), `flag`; only `notify` takes `to`. |
| `site.running_lease` | `2h` | How long `running` lasts unless the owner renews it with an update. At least `5m`, as is `site.running_grace`. |
| `site.running_grace` | `1h` | How long after the "still running?" check was delivered the item goes back to `next` without an update. |
| `backup.keep_days` | none (keep every backup) | After a backup that worked, `waypointd backup` removes the backups in its folder dated more than this many days before today (1 to 3650; see section 7). `--keep-days N` overrides it for one run. |

**Fixed timings** (not configurable; listed so operators know them): scheduler pass every 15 s;
a gap of more than 60 s between passes is an outage; delivery lease 120 s; a deliverer silent for
5 minutes is reported; confirmed or withdrawn messages are pruned after 30 days. Limits: at most 500
open connections (more get `503` at once) and 100 open event streams.

## 2. A deliverer: `deliver.toml`

Passed as `waypoint-deliver --config FILE`. One file per deliverer, kept by the Unix user it runs
as. The commented example is [`deliver.example.toml`](../deliver.example.toml). Unknown sections
and keys are refused, as in the daemon's file; `waypoint-deliver --config FILE --check` checks the
file and the token file, then exits.

### `[waypoint]`

| Key | Default | What it does |
| --- | --- | --- |
| `url` | `http://127.0.0.1:7130` | The daemon's address. |
| `token_file` | required | This deliverer's token file (see section 4). |
| `prefix` | `"[waypoint] "` | Put in front of every line typed into a pane. |
| `message` | `"full"` | Default for tmux recipients: `"full"` types the message text, `"ref"` types only a fixed sentence with the item id. Use `"ref"` for agent sessions (see section 2.1). |

### `[recipient.<client name>]`

One table per recipient registered with this deliverer (`wp client route NAME DELIVERER`). The
name is the recipient's client name.

| Key | Adapter | Default | What it does |
| --- | --- | --- | --- |
| `adapter` | all | required | `tmux`, `push` or `webhook`. |
| `target` | tmux | required | The tmux target: session, window or pane (e.g. `main`, `agents:2.0`, or a pane id such as `%3`). The session name must match exactly: `main` never reaches a session called `main-2`. |
| `socket` | tmux | the default server | A socket name (`tmux -L NAME`), or a socket file path starting with `/` (`tmux -S PATH`; Unix limits such paths to about 100 bytes). |
| `prefix` | tmux | `[waypoint].prefix` | Per-recipient prefix. |
| `message` | tmux | `[waypoint].message` | `"full"` or `"ref"` for this recipient. Refused on other adapters. |
| `url` | push, webhook | required | `http(s)` URL. Push: a topic URL that accepts a plain-text POST (e.g. an ntfy-style service); webhook: any endpoint that accepts JSON. |
| `title` | push | `"Waypoint"` | The push notification's title header: Latin-1 text, since HTTP headers carry nothing else. |
| `priority` | push | none | The push service's `Priority` header, if it has one (Latin-1 text). |

### 2.1 `message = "ref"`

A line typed into an agent's pane arrives as that agent's own input. With `"full"` it includes item
titles and notes written by other clients; with `"ref"` it is only, for example,
`[waypoint] wake-up for W-12 (reminder): read it with wp_get W-12`, and the agent reads the item
with its tools. Messages without an item carry no details in the pane; the line says "read it with
wp_messages", and the agent reads them there.

**Fixed timings of the deliverer**: it waits up to 60 s per long-poll (5 s while it has work);
retries a message every 5 s; gives up after 30 minutes of being blocked (input box not empty, a
menu, no pane) or 4 hours of the recipient being busy; waits 60 s after clearing its own line that
wasn't taken; looks every second for up to 8 s until the box shows a typed line before it presses
Enter, and again for up to 8 s after Enter until the line is taken; types nothing into a pane for
2 minutes after a line that never showed.

## 3. Clients: environment for `waypoint-mcp` and `wp`

| Variable | `wp` flag | Default | What it does |
| --- | --- | --- | --- |
| `WAYPOINT_NAME` | `--name` | none; required by `waypoint-mcp` and `wp mine` | The client's name (an agent session's name, a person's name). |
| `WAYPOINT_TOKEN_FILE` | `--token-file` | `~/.config/waypoint/tokens/$WAYPOINT_NAME.token` | The client's token file. |
| `WAYPOINT_URL` | `--url` | `http://127.0.0.1:7130` | The daemon's address. |
| `WAYPOINT_MCP` | | `slim` | `waypoint-mcp` only. `slim`: serve without the MCP library, which starts about ten times quicker and takes a third of the memory; the tools are the same. `old`: with the library, as before 2.1.47. |

## 4. Clients and tokens

Every caller is a registered client with a name (lower case letters, digits and `-`, up to 48
characters), a role and a token:

| Role | For |
| --- | --- |
| `human` | a person: reads and writes everything, manages clients |
| `coordinator` | the agent that chases and re-plans: writes every item; manages agent, deliverer and reader clients |
| `agent` | an agent session: writes its own items and items it creates for others |
| `deliverer` | one per host and Unix user that delivers messages |
| `reader` | a page or a monitor: reads only |

- **The first human and coordinator** are registered on the database directly, as the daemon's Unix
  user: `waypointd --config FILE client add NAME human|coordinator --token-file PATH`. Every other
  client is registered over the API by a human or coordinator: `wp client add NAME --role ROLE
  --token-file PATH [--deliverer DELIVERER]`.
- **Token files** are created new with mode 0600 and never overwritten; the token is never printed.
  `waypointd client add|rotate|route` and `wp client add|rotate` print their status line on stderr
  and nothing on stdout (`wp --json` prints the client record, without the token), so a script can
  capture stdout or pipe the token file right after the command.
  Waypoint stores only a hash. Put each file where its client's Unix user, and only that user, can
  read it; by default `~/.config/waypoint/tokens/<name>.token` (directory mode 0700).
- **Routing**: a recipient's messages go through the deliverer it is registered with
  (`wp client route NAME DELIVERER`, `-` for none). Messages for a client without a deliverer go to
  the coordinator.
- `wp client rotate NAME --token-file NEWFILE` replaces a token; the old one stops at once.
  `wp client retire NAME` retires a client once its open items are handed over or closed.

## 5. The MCP server for agent sessions

`waypoint-mcp` is a stdio MCP server; the agent's client starts it per session. It reads the
variables of section 3. Register it once per Unix user, for example in Claude Code:

```sh
claude mcp add --scope user waypoint -- /path/to/waypoint-mcp
```

and make sure whatever starts each session sets `WAYPOINT_NAME` (the server inherits the session's
environment), with the session's token at the default path or named by `WAYPOINT_TOKEN_FILE`.

## 6. systemd units

Examples in [`systemd/`](../systemd/); adjust them to your installation.

| Unit | Settings you are likely to change |
| --- | --- |
| `waypoint.service` (system) | `User=`/`Group=` (default `waypoint`), `ExecStart=` (path to `waypointd`, `--config` path), `StateDirectory=waypoint` (the database folder, `/var/lib/waypoint`), `ConfigurationDirectory=waypoint` (`/etc/waypoint`). Hardening options are meant to stay as they are. |
| `waypoint-deliver.service` (user) | `ExecStart=` (path to `waypoint-deliver`, `--config` path, default `~/.config/waypoint/deliver.toml`). Run `loginctl enable-linger USER` so it runs without a login. |
| `waypoint-imap-watch.service` (user) | `ExecStart=` (path to `waypoint-imap-watch`, `--config` path, default `~/.config/waypoint/imap-watch.toml`); one copy per watched mailbox. Exit status 2 (a configuration error) is not restarted. |
| `waypoint-backup.service` + `.timer` (system) | `ExecStart=` (the backup folder, default `/var/lib/waypoint/backup`; `--keep-days N` there, or `backup.keep_days` in `waypoint.toml`); `OnCalendar=` in the timer (default 03:30 daily). |

## 7. Backups

`waypointd --config FILE backup DIR` writes `waypoint-YYYYMMDD.db` (a consistent copy of the
database) and `waypoint-YYYYMMDD.json` (clients without token data, tracks, items with history) into
`DIR`, mode 0600, replacing the same day's pair. Run it as the daemon's user; it never migrates the
database, and refuses one whose schema differs from its own version. Days are UTC dates.

Old backups are kept unless you set `backup.keep_days` (or pass `--keep-days N`). Then, only after
the new pair was written, the command removes the files in `DIR` named exactly
`waypoint-YYYYMMDD.db` or `.json` (and the `.db-wal`/`.db-shm` files SQLite leaves when a copy is
opened) whose date is more than N days before today: with 30 on 27 November, 27 October and older go
and 28 October stays. The date in the name decides, not the file's time. Other files, symlinks,
subfolders and later dates are left alone. A `.db-wal`/`.db-shm` goes only once no `.db` of its date
is left beside it, so a copy that stays keeps its write-ahead files. It prints what it removed; a
file it cannot remove is reported on stderr and the command exits 1. A failed backup removes
nothing.

## 8. A worked example

A small setup: one server with the daemon, one Unix user `agents` running two agent sessions in
tmux, and a person who gets push notifications.

`/etc/waypoint/waypoint.toml`:

```toml
[server]
listen = ["127.0.0.1", "192.0.2.10"]   # loopback and the machine's private-network address
port = 7130

[site]
tz = "Europe/Paris"
coordinator = "coordinator"
running_lease = "3h"
```

`~agents/.config/waypoint/deliver.toml`:

```toml
[waypoint]
url = "http://127.0.0.1:7130"
token_file = "~/.config/waypoint/tokens/host-1.token"
message = "ref"

[recipient.builder]
adapter = "tmux"
socket = "builder"      # tmux -L builder
target = "main"

[recipient.reviewer]
adapter = "tmux"
socket = "reviewer"
target = "main"

[recipient.alice]
adapter = "push"
url = "https://push.example.org/alice-topic"
```

Clients: `alice` (human), `coordinator`, `host-1` (deliverer), `builder` and `reviewer` (agents,
routed to `host-1`), and `alice` routed to `host-1` as well. Each agent session is started with
`WAYPOINT_NAME=builder` or `WAYPOINT_NAME=reviewer`, its token in
`~agents/.config/waypoint/tokens/`.

## 9. The mail watcher: `imap-watch.toml`

Passed as `waypoint-imap-watch --config FILE`. Optional: run one only where an agent should be woken
when mail arrives in a mailbox, instead of polling the mail itself. One file per watched mailbox,
kept by the Unix user it runs as. The commented example is
[`imap-watch.example.toml`](../imap-watch.example.toml). Unknown sections and keys are refused.
`waypoint-imap-watch --config FILE --check` checks the file and the permissions of the token file
(and of the password file, if one is used), gets the password, checks that the state file is this
mailbox's, reaches Waypoint (the token works, the track exists), logs in to the mail server once and
asks for the mailbox's status, then exits: 0 when all is well, 1 with one line per problem (or when
`password_command` failed), 2 for a configuration error. It changes nothing, in
Waypoint or in the mailbox. It can't check `item.owner`: an agent client may not list clients, so
a misspelt owner shows only when the first item is created (the log says `Waypoint refused: invalid
(field owner)`, every 5 minutes). Its OK line says so; check the name with `wp client ls` (as a human or the coordinator).

The watcher is a client with role `agent` (`wp client add mail-watch --role agent --token-file
...`); the items it creates are its own, handed to `item.owner`. Durations are written like the
daemon's (`0m`, `10m`, `2h`, `1d`).

### `[waypoint]`

| Key | Default | What it does |
| --- | --- | --- |
| `url` | `http://127.0.0.1:7130` | The daemon's address. |
| `token_file` | required | The watcher's token file. Refused if its group or others may read it (`chmod 600`). |

### `[imap]`

| Key | Default | What it does |
| --- | --- | --- |
| `host` | required | The mail server. Implicit TLS only (no plain IMAP, no STARTTLS); its certificate and host name are verified. |
| `port` | `993` | The IMAPS port. |
| `user` | required | The account's login name. |
| `password_command` | one of the two | **Recommended.** A command that prints the password on its first line, as a list of words, e.g. `["pass", "show", "mail/imap"]` for [pass](https://www.passwordstore.org/). It is run at start, and again after a refused login (the password may have been changed), without a shell, with stdin closed and its error output discarded; it must answer within 30 seconds. Only the first line of its output is used, ASCII only. The output is never logged or printed. If the command is not found, times out, exits non-zero or prints no usable first line, the watcher says which (never what it printed) and, at start, exits with status 1, so systemd tries again: a password manager whose agent isn't ready yet is not a configuration error. It runs with the watcher's environment, so under systemd the password manager must work without a prompt. |
| `password_file` | one of the two | A file holding the password (or an app password) on one line, ASCII only (IMAP `LOGIN` sends it as ASCII; anything else is a configuration error). Refused if its group or others may read it, or if it is a symlink. Read again after a refused login. Never logged or printed. |
| `mailbox` | `"INBOX"` | The mailbox to watch, in printable ASCII as the server lists it (a name with other characters is given in IMAP's modified UTF-7). |
| `poll` | `"1m"` | How often to look, from `1m` to `1h`. |
| `ca_file` | the system's CAs | A PEM file of the CA that signed the server's certificate, for a server with a private CA. It replaces the system's CAs for this connection; verification stays on. |

### `[item]`

| Key | Default | What it does |
| --- | --- | --- |
| `owner` | required | Whose list the item goes on: an agent or a human, by client name. Not checked by `--check` (see above). |
| `track` | required | The item's track; it must exist (`wp track put mail --title "Mail"`). |
| `title` | `"New mail to read"` | The item's title, at most 80 characters; the content check applies. |
| `wake` | `"0m"` | The item's `wake_at`: this long after it is created (`0m`: at the scheduler's next pass). Up to `1d`. |
| `min_gap` | `"10m"` | At least this long between two items, from one creation to the next. Up to `7d`. |

The item's note says how many messages are new and since when, in UTC (`3 new since 11:40 UTC`), and
nothing else: no sender, subject, address or text.

### `[state]`

| Key | Default | What it does |
| --- | --- | --- |
| `file` | `~/.local/state/waypoint/imap-watch-<key>.json`, `<key>` a hash of server, port, user and mailbox | Where the watcher keeps its place: the mailbox's `UIDVALIDITY` and `UIDNEXT`, the open item, the last creation time. Written atomically, mode 0600, its folder created 0700. The default is one file per mailbox, so two watchers never share one; if you set it, give each watcher its own. A file left by another mailbox is not used: the watcher logs a warning and takes a new baseline, and `--check` reports it. |

**Fixed timings of the watcher**: every IMAP and Waypoint call times out after 30 s; after a failed
round at the mail server it waits 30 s, doubling to 15 minutes, and never less than `poll`; a kept
connection the server closed is replaced at once, once; a state file that can't be written, or any
other unexpected failure, is retried with the same pauses as the mail server; after Waypoint refused
a request it waits 5 minutes (Waypoint unavailable: `poll`).
