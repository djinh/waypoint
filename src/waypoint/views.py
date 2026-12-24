"""The read models for pages (docs/API.md, Views), built from serialized items.

They load only the items they show: finished items stay in the database for good, so a view that
read them all would take longer every day, with every other request waiting."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import recur
from .errors import ApiError
from .recurrences import Recurrences
from .store import OPEN, Store, item_id, item_num
from .timeutil import fmt, parse_ts


def _deps(it: dict) -> list[str]:
    return [c["item"] for c in it["waits_on"] if "item" in c]


def _order(items: dict[str, dict], ids: set[str], track_order: dict[str, tuple],
           deps: dict[str, list[str]] | None = None) -> list[str]:
    """Track order, then dependency order (depth in the graph), then id. DEPS: what each item waits
    on, for the whole graph (default: as ITEMS have it, when they are the whole graph)."""
    if deps is None:
        deps = {i: [d for d in _deps(it) if d in items] for i, it in items.items()}
    memo: dict[str, int] = {}

    def depth(start: str) -> int:
        # A depth-first walk with an explicit stack, so a chain of any length can't hit Python's
        # recursion limit. Each node is entered, then finished once everything it waits on is.
        # `path` holds the nodes entered but not finished: exactly the current node's ancestors, so
        # meeting one of them again is a loop (which Waypoint refuses anyway; it counts as 0).
        if start in memo:
            return memo[start]
        stack, path = [(start, False)], set()
        while stack:
            iid, finish = stack.pop()
            ups = deps.get(iid, [])
            if finish:
                memo[iid] = 1 + max((memo.get(u, 0) for u in ups), default=-1)
                path.discard(iid)
            elif iid not in memo and iid not in path:
                path.add(iid)
                stack.append((iid, True))
                stack.extend((u, False) for u in ups if u not in memo and u not in path)
        return memo[start]

    far = (1 << 30, "")
    return sorted(ids, key=lambda i: (track_order.get(items[i]["track"], far), depth(i), item_num(i)))


def _edges(items: dict[str, dict], order: list[str]) -> list[dict]:
    present = set(order)
    return [
        {"from": c["item"], "to": iid, "met": c["met"]}
        for iid in order
        for c in items[iid]["waits_on"]
        if "item" in c and c["item"] in present
    ]


def _add_risk_sources(items: dict[str, dict], ids: set[str]) -> None:
    for i in list(ids):
        ids.update(s["item"] for s in items[i]["at_risk_from"])


def _owners(store: Store, items: list[dict], tracks: list[dict], more=()) -> dict:
    """Every client name the view uses: items, track leads and MORE (recurrence owners)."""
    names = set(more)
    for it in items:
        names.update({it["owner"], it["created_by"], it["updated_by"]})
    names.update(t["lead"] for t in tracks)
    return store.owners(names)


def _load(store: Store, items: dict[str, dict], ids) -> None:
    """Add the items of IDS that ITEMS doesn't have yet."""
    nums = [item_num(i) for i in ids if i not in items]
    for at in range(0, len(nums), 500):  # SQLite limits the parameters of one statement
        part = nums[at:at + 500]
        items.update((it["id"], it) for it in store.items(f"num IN ({','.join('?' * len(part))})", tuple(part)))


def _graph(c) -> dict[str, list[str]]:
    """What each item waits on, for every item: an item's depth counts finished and hidden ones too."""
    deps: dict[str, list[str]] = {}
    for r in c.execute("SELECT item, dep FROM conditions WHERE dep IS NOT NULL ORDER BY item, pos"):
        deps.setdefault(item_id(r["item"]), []).append(item_id(r["dep"]))
    return deps


_IS_OPEN = f"state IN ({','.join(repr(s) for s in OPEN)})"  # our own constants, no input


def _upcoming(store: Store, now: datetime, frm: datetime, to: datetime, shown: set[str]) -> list[dict]:
    """The coming occurrences of active recurrences in the shown tracks, within the window: computed,
    never stored (an occurrence becomes an item only when it falls due)."""
    out = []
    with store.read() as c:
        rows = c.execute("SELECT * FROM recurrences WHERE state = 'active'").fetchall()
    for r in rows:
        if r["track"] not in shown:
            continue
        start = max(now, frm)
        if r["next_at"] and parse_ts(r["next_at"]) > start:
            start = parse_ts(r["next_at"])  # one made early (a check-in's) is an item already
        after = start - timedelta(microseconds=1)  # the next one may be due right now
        for t in recur.between(json.loads(r["schedule"]), after, to, parse_ts(r["created_at"]), store.settings.tz,
                               limit=50):
            out.append({"recurrence": f"R-{r['num']}", "at": fmt(t), "owner": r["owner"], "track": r["track"],
                        "title": r["title"], "label": r["label"]})
    return sorted(out, key=lambda u: (u["at"], u["recurrence"]))


def timeline(store: Store, frm: datetime | None = None, to: datetime | None = None,
             track_ids: list[str] | None = None) -> dict:
    now = store.now()
    start, end = frm or store.done_cutoff(), to or now + timedelta(days=9)
    if end < start:  # also when only one was given and the other's default is on the wrong side of it
        raise ApiError("invalid", "to: before from", field="to") if to else ApiError(
            "invalid", "from: after the end of the window (to defaults to now plus 9 days)", field="from")
    frm, to = start, end
    tracks = store.tracks(archived=track_ids is not None, ids=None if track_ids is None else set(track_ids))
    shown = {t["id"] for t in tracks}
    items: dict[str, dict] = {}
    with store.read() as c:  # one look: no write comes between these reads
        ids = {item_id(r["num"]) for r in c.execute(
            f"SELECT num, track FROM items WHERE {_IS_OPEN} OR done_at >= ?", (fmt(frm),))  # nosec B608
            if r["track"] in shown}
        _load(store, items, ids)
        for i in list(ids):
            ids.update(_deps(items[i]))
        _load(store, items, ids)
        _add_risk_sources(items, ids)
        _load(store, items, ids)
        deps = _graph(c)
    track_order = {t["id"]: (t["order"], t["id"]) for t in store.tracks(archived=True)}
    order = _order(items, ids, track_order, deps)
    out_items = [items[i] for i in order]
    # tracks of items pulled in from other tracks (blockers) are listed too
    upcoming = _upcoming(store, now, frm, to, shown)
    extra = {it["track"] for it in out_items} - shown
    if extra:
        tracks = tracks + store.tracks(archived=True, ids=extra)
        tracks.sort(key=lambda t: (t["order"], t["id"]))
    return {
        "generated_at": fmt(now),
        "now": fmt(now),
        "tz": store.settings.tz,
        "window": {"from": fmt(frm), "to": fmt(to)},
        "done_days": store.settings.done_days,
        "tracks": tracks,
        "owners": _owners(store, out_items, tracks, (u["owner"] for u in upcoming)),
        "items": out_items,
        "edges": _edges(items, order),
        "upcoming": upcoming,
    }


def _chain(items: dict[str, dict], start: str, downstream: bool) -> list[dict]:
    out, seen, frontier, depth = [], {start}, [start], 0
    while frontier:
        depth += 1
        nxt = []
        for cur in frontier:
            if downstream:
                neigh = items[cur]["waited_on_by"]
            else:
                neigh = [c["item"] for c in items[cur]["waits_on"] if "item" in c and not c["met"]]
            for n in neigh:
                if n in seen or n not in items or items[n]["state"] not in OPEN:
                    continue
                seen.add(n)
                nxt.append(n)
                out.append({"id": n, "depth": depth})
        frontier = sorted(nxt, key=item_num)
    return out


def for_human(store: Store, human: str) -> dict:
    now = store.now()
    with store.read() as c:  # one look: no write comes between these reads
        items = {it["id"]: it for it in store.items(_IS_OPEN)}  # the chains go through open items only
        _load(store, items, {s["item"] for it in items.values() for s in it["at_risk_from"]})
        deps = _graph(c)
    entries = []
    for it in items.values():
        if it["owner"] != human or it["state"] not in OPEN:
            continue
        ready = it["state"] in ("next", "running")
        entries.append({
            "id": it["id"],
            "ready": ready,
            "since": it["state_since"] if ready else it["created_at"],
            "unblocks": _chain(items, it["id"], downstream=True),
            "on_the_way": [] if ready else _chain(items, it["id"], downstream=False),
        })
    entries.sort(key=lambda e: (not e["ready"], parse_ts(e["since"]), item_num(e["id"])))
    ids = set()
    for e in entries:
        ids.add(e["id"])
        ids.update(s["id"] for s in e["unblocks"] + e["on_the_way"])
    _add_risk_sources(items, ids)
    all_tracks = store.tracks(archived=True)
    track_order = {t["id"]: (t["order"], t["id"]) for t in all_tracks}
    order = _order(items, ids, track_order, deps)
    out_items = [items[i] for i in order]
    tracks = [t for t in all_tracks if t["id"] in {it["track"] for it in out_items}]
    recurrences = Recurrences.of(store).list(owner=human)
    return {
        "generated_at": fmt(now),
        "now": fmt(now),
        "tz": store.settings.tz,
        "human": human,
        "entries": entries,
        "tracks": tracks,
        "owners": _owners(store, out_items, tracks, (r[k] for r in recurrences
                                                     for k in ("owner", "checkin_by", "created_by", "updated_by"))),
        "items": out_items,
        "edges": _edges(items, order),
        "recurrences": recurrences,
    }
