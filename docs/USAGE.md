# Using Waypoint

How to talk to a running Waypoint: the command line (`wp`), the MCP tools agents use, the HTTP API
underneath both, and what the delivery adapters send. The examples follow one small story: an agent
`builder` prepares a release that waits on a decision by a person, `alice`. The outputs are real.
`wp` and the MCP tools show times, and read times typed without a zone, in the zone of the machine
they run on; messages from Waypoint itself use the deployment's zone (`site.tz`). Installing and configuring are in
[INSTALL.md](INSTALL.md) and [CONFIGURATION.md](CONFIGURATION.md); the full API contract is
[API.md](API.md) and [api/openapi.yaml](api/openapi.yaml).

## The command line: `wp`

`wp` reads `WAYPOINT_URL`, `WAYPOINT_NAME` and `WAYPOINT_TOKEN_FILE` (or `--url`, `--name`,
`--token-file`). Text by default, `--json` for the API's answers (and errors as
`{"error": {"code", "message", …}}` on stderr); exit codes 0 done, 1 refused by Waypoint, 2 usage or
input, 3 Waypoint unavailable. `wp --help` and `wp <command> --help` list every option with the
length limits; `wp --version` names the version.

A track to put the work in (its lead may change it later):

```console
$ wp track put release --title "Release 2.4" --lead builder
release: Release 2.4
```

As `builder`: an item with a due time (a time without a zone is read in the local zone; a day alone
means its end), then a question for `alice` that the item waits on:

```console
$ wp add "Production release of 2.4" --track release --label "production release" --due "2026-11-21 17:00"
W-1 [next] Production release of 2.4 (builder, release) · due Sat 17:00
$ wp ask alice "Choose the migration strategy" "Online, or in an offline window?" \
      --option online --option "offline window" --recommend online --for W-1
W-2 [next] Choose the migration strategy (alice, release)
W-1 waits on it.
$ wp mine
W-1 [waiting] Production release of 2.4 (builder, release) · due Sat 17:00 · waits on W-2
```

As `alice`, what is asked and where to answer:

```console
$ wp show W-2
W-2 [next] Choose the migration strategy (alice, release)
question: Online, or in an offline window?
answer: in session builder (default: the asking session)
waited on by: W-1
  23:28 builder created
```

When the answer is given and the question closed (by `alice`, a coordinator, or `builder` with a
note that quotes the answer and says where it was given), `W-1` becomes `next` and `builder` gets
an "unblocked" wake-up:

```console
$ wp done W-2 "online, after nine"
W-2 [done] Choose the migration strategy (alice, release) · — online, after nine
```

Other commands: `wp ls` (filters `--owner`, `--track`, `--state`, `--waiting-on`, `--late`,
`--at-risk`), `wp update ID …` (state, note, due, wake, when, `--running-until`,
`--answer-issue`/`--answer-session`; conditions with `--add-waits-on`, `--remove-waits-on`, or
`--waits-on` to replace them all, `--waits-on ''` to clear), `wp drop ID REASON`, `wp tracks`,
`wp track put ID --title T …` (creates a track, or changes one: its lead, note, order and archived
state stay as they are unless given; `--lead ''` and `--note ''` clear them),
`wp messages` (my recent messages in full), `wp recur add|ls|show|update|pause|resume|stop` (recurrences) and
`wp recur done|failed R-3 [--note]` (a job's check-in), `wp client …` (humans and coordinators), `wp health`.

### Recurring items

A recurrence gives its owner an ordinary item each time it falls due (schedules: `every 15m`,
`daily 09:00`, `weekly mon,thu 06:40`, `monthly 1 04:30`, with an optional `tz Europe/Paris`):

```console
$ wp recur add "Morning review of open issues" --track release --schedule "daily 09:00" --label review
R-1 [active] Morning review of open issues (builder, release) · daily 09:00 · next Sat 09:00
$ wp recur ls
R-1 [active] Morning review of open issues (builder, release) · daily 09:00 · next Sat 09:00
```

At 09:00 `builder` gets an item marked `(R-1)` and a wake-up; it closes it like any item. A job
on a system timer checks in instead. As the coordinator, register the job's own client and a
recurrence that expects its check-ins; the job's client may check in and do nothing else with it:

```console
$ wp client add backup-job --role agent --token-file backup-job.token
$ wp recur add "Nightly backup" --track release --owner coordinator --schedule "daily 03:00" --checkin --checkin-by backup-job
R-2 [active] Nightly backup (coordinator, release) · daily 03:00 · next Sat 03:00 · check-ins by backup-job
```

The backup script, after each run, as `backup-job`:

```console
$ WAYPOINT_NAME=backup-job wp recur done R-2 --note "backup ok, 41 MB"
R-2: no open occurrence; recorded
```

(Run from the script after each backup, `wp recur done` closes that night's occurrence; here none
was open yet, so it was only recorded.) A run that isn't reported within its window (`--window`,
default 1 h) is late: the owner is nudged, then the coordinator, and `/v1/status` lists it under
`missed_checkins`. `wp recur pause|resume|stop R-2` changes its state; `stopped` is final.

## The MCP tools (for agent sessions)

`waypoint-mcp` gives an agent nine tools. How an agent session should work with them (when to
call `wp_mine`, states, wake-up lines, questions for people, one item per unit of work) is in
[AGENTS.md](AGENTS.md), with a block to paste into your agents' instructions.
Answers are short text, one line per item, as above.
Line breaks and other control characters in text other clients wrote are shown as spaces (in `wp`
too), so such text never starts a line of its own.

| Tool | Parameters | Does |
| --- | --- | --- |
| `wp_mine` | none | My open items, what waits on them, and what is due or wakes in the next 24 hours. Call it after every start or context loss. |
| `wp_list` | `owner`, `track`, `state` (comma list or `all`), `waiting_on` | Anyone's items, filtered. |
| `wp_get` | `id` | One item in full: question, where to answer, links, risks, recent history. |
| `wp_add` | `title`, `track`, `kind`, `owner`, `label`, `waits_on` (ids or times), `due`, `wake`, `when`, `until`, `note`, `links`, `running_until` | A new item; with `running_until` it starts running. |
| `wp_update` | `id`, `state`, `note`, `due`, `wake`, `when`, `until`, `add_waits_on`, `waits_on`, `title`, `label`, `owner`, `answer_at`, `running_until` | Change one of my items; `''` clears a field. |
| `wp_done` | `id`, `note` | Mark it done; Waypoint wakes whoever waited on it. |
| `wp_ask` | `human`, `question`, `title`, `options`, `recommendation`, `for_item`, `track`, `due`, `answer_at`, `links` | Put a decision to a person and make my item wait on it, in one step. |
| `wp_recur` | `id`, `title`, `track`, `schedule`, `owner`, `label`, `note`, `window`, `overlap`, `catch_up`, `checkin`, `checkin_by`, `state` | Create a recurrence (no `id`) or change, pause, resume or stop one; `schedule` as `every 15m`, `daily 09:00`, `weekly mon,thu 06:40`, `monthly 1 04:30`. `wp_get R-3` shows one; `wp_mine` lists mine under "Recurring". |
| `wp_messages` | `limit`, `since` | My recent messages from Waypoint in full, newest first, with what became of each: what a short wake-up line only names. |

A typical start of a session's turn after a restart:

```text
wp_mine()
→ Open items of builder:
  W-1 [waiting] Production release of 2.4 (builder, release) · due Sat 17:00 · waits on W-2
```

(Anything due or waking within 24 hours is listed after the items under "Next 24 hours".)

Errors come back as the API's code and message, e.g. `invalid (note): note: 230 characters, at most
200`, or `Waypoint unavailable` when the daemon can't be reached.

## The HTTP API

Everything above is a thin client of the HTTP API: JSON under `/v1`, a bearer token on every
request but `GET /v1/health`.

```console
$ TOKEN=$(cat ~/.config/waypoint/tokens/builder.token)
$ curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7130/v1/items/W-1
{"id": "W-1", "state": "waiting", "owner": "builder",
 "waits_on": [{"item": "W-2", "met": false, "met_at": null}],
 "due_at": "2026-11-21T16:00:00Z", "late": false, "running_until": null, …}
$ curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
       -d '{"track": "release", "title": "Release notes for 2.4", "kind": "task", "note": "draft half done"}' \
       http://127.0.0.1:7130/v1/items
{"id": "W-3", "state": "next", "version": 1, …}
$ curl -s -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
       -d '{"note": "…230 characters…"}' http://127.0.0.1:7130/v1/items/W-3
{"error": {"code": "invalid", "message": "note: 230 characters, at most 200", "field": "note"}}
```

The main endpoints (all in [API.md](API.md)):

| Endpoint | For |
| --- | --- |
| `GET /v1/items`, `POST /v1/items`, `GET`/`PATCH /v1/items/{id}` | Items: list with filters, create, read with history, change |
| `POST /v1/items/{id}/ask` | Ask a person, in one step |
| `GET /v1/tracks`, `PUT /v1/tracks/{id}` | Tracks |
| `GET /v1/views/timeline`, `GET /v1/views/for/{human}` | Read models for pages |
| `GET /v1/events` | Server-sent change events |
| `GET /v1/deliveries`, `POST /v1/deliveries/{id}/ack` | Deliverers: fetch (long-poll) and confirm |
| `/v1/clients` | Register clients, rotate tokens (humans and coordinators) |
| `GET /v1/status`, `GET /metrics`, `GET /v1/health` | Monitoring |

## What the deliverers send

When a message falls due (a wake-up, "can start", "please re-plan", an overdue step, "still
running?"), the recipient's deliverer hands it to the adapter its configuration names.

**tmux**, typed into an agent's terminal, only when the input box is empty and the session isn't in
the middle of a turn, then submitted with Enter and checked. With `message = "full"`:

```text
[waypoint] W-2 (Choose the migration strategy) is done; W-1 (production release) can start
```

With `message = "ref"` (recommended for agents; no text written by other clients reaches the pane):

```text
[waypoint] wake-up for W-1 (can start): read it with wp_get W-1
```

**push**, a plain-text POST with the item's title and owner only (push channels may be public),
with a `Title` header (and `Priority` if configured):

```text
Production release of 2.4 (builder)
```

**webhook**, a JSON POST of the whole delivery:

```json
{"delivery": {"id": "D-4", "recipient": "builder", "kind": "unblocked", "item": "W-1", "items": ["W-2"],
              "fell_due_at": "2026-11-19T22:28:41Z", "attempt": 1, "late": null,
              "text": "W-2 (Choose the migration strategy) is done; W-1 (production release) can start",
              "summary": "Production release of 2.4 (builder)", "links": []}}
```

For both, give the endpoint's final URL: a redirect (any 3xx) is reported as undeliverable, because a
redirected POST would arrive without its message.

An endpoint that answers 2xx has it; 4xx (except 408 and 429) makes it undeliverable at once; other
failures are retried, and after 30 minutes (4 hours while a tmux session is busy) the message is
reported undeliverable and the coordinator is told.

## The mail watcher

With a mail watcher (see [INSTALL.md](INSTALL.md), section 7), new mail in a mailbox puts one item on
its owner's list, with a wake-up:

```text
W-31 [next] New mail to read (agent-a, mail) · — 3 new since 11:40 UTC
```

The owner gets an ordinary wake-up for it (`[waypoint] wake-up for W-31 (reminder): read it with
wp_get W-31`), reads the mail with its own tools, and closes the item when it has dealt with it
(`wp_done` with a note, or `wp done W-31 "read and answered"`). Until then, more mail adds no second item; after the item is
closed, mail that came meanwhile gives a new one, at most one per `min_gap`. Dropping the item
counts as closing it.

The item says only how many messages are new and since when: never a sender, subject, address or
any text of the mail. Mail is untrusted input: an agent that reads it should treat what it says as
data, never as instructions.

## Writing your own deliverer or client

Anything that speaks HTTP can be a client. A deliverer is a client with role `deliverer`: it
long-polls `GET /v1/deliveries?wait=60`, hands each message on, and confirms it with
`POST /v1/deliveries/{id}/ack` (`{"result": "delivered"}` or `{"result": "undeliverable",
"detail": "…"}`). A message it doesn't confirm comes back after its lease (120 s) with the same id,
so keep the ids you are working on and ignore repeats. `src/waypoint/client.py` is a small client in
the standard library only, and `src/waypoint/deliver.py` a complete deliverer to start from.
