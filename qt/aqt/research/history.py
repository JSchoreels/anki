# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""The history of randomized reviews across devices (no aqt imports).

Each device keeps its own history (store.py) and copies it into the collection's media folder, so it syncs with the
media and outlives the device. The files are append-only: a device writes, at most once a day, one new file holding
the lines of its history that no readable file holds yet, `_rrh-<device>-<yyyymmdd>-<hash>.txt` (the day it was
written, and its content's hash). A file is never changed, replaced or removed, except when the user deletes the
history. So an interrupted sync, or an older copy of a profile or media folder, can only add files. Readers take the
union of every file and this device's history, one record per review log id, and ignore lines whose answer is not in
the review log (undone, or the card was deleted).

Best effort, and separate from scheduling: pending assignments and reviewing never read these files. Missing, late or
unreadable files are skipped, and an unreadable file is left alone (its lines are written again in a new file). They
need media sync. Automatic backups contain the collection only, so not these files. Campaign donations contain
neither media nor card custom data.

A line is one of:
  a <rid> <cid> <kind> <scheduler> <policy> <version> <grade> <m> <base ivl> <assigned ivl> <base target or ->
  c <rid> <cid> <cancelled at> <1 restored, 0 left as it was>
  p <start> <end or -> <rates>
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass

from anki.collection import Collection

from . import assignment
from .store import ResearchStore

logger = logging.getLogger(__name__)

HEADER = "# randomized reviews 1"
PREFIX = "_rrh-"
_NAME = re.compile(r"^_rrh-([0-9a-f]{4,32})-(\d{8})-([0-9a-f]{12})\.txt$")
# the local day this device last wrote a file (store meta)
_WRITTEN_DAY = "history_written_day"
_LETTER = {"review": "r", "learn": "l", "relearn": "R"}
_KIND = {v: k for k, v in _LETTER.items()}
# file contents by (folder, name): a name never changes its content
_cache: dict[tuple[str, str], frozenset[str] | None] = {}


@dataclass
class Record:
    """A randomized answer, from any device."""

    rid: int
    cid: int
    population: str
    scheduler: int
    policy: str
    version: int
    grade: int
    m: float
    base_ivl: int
    assigned_ivl: int
    base_target: float | None
    cancelled_ms: int | None = None
    restored: bool = False


def _time(line: str) -> int:
    """The time a line belongs to: its answer, its cancellation, or its period's start."""
    parts = line.split(" ")
    return int(parts[3] if parts[0] == "c" else parts[1])


# --- this device's lines -----------------------------------------------------------------------------------------


def own_lines(col: Collection, store: ResearchStore) -> set[str]:
    """This device's history as file lines. An answer not (yet) in the review log is left out; once it is there,
    the next update adds it."""
    lines: set[str] = set()
    for r in store.rows():
        rid = assignment.answer_rid(col, r["cid"], r["at_ms"])
        if rid is None:
            continue
        target = r["base_target"]
        lines.add(
            " ".join(
                (
                    "a",
                    str(rid),
                    str(r["cid"]),
                    _LETTER[r["population"]],
                    str(r["scheduler"] or 0),
                    r["policy"],
                    str(r["version"]),
                    str(r["grade"]),
                    f"{r['m']:.6f}",
                    str(r["base_ivl"]),
                    str(r["assigned_ivl"]),
                    f"{target:.6f}" if target is not None else "-",
                )
            )
        )
    for rid, cid, at_ms, restored in store.cancellations():
        lines.add(f"c {rid} {cid} {at_ms} {int(restored)}")
    for p in store.periods():
        end = p["end_ms"] if p["end_ms"] is not None else "-"
        rates = json.dumps(p["rates"], separators=(",", ":"), sort_keys=True)
        lines.add(f"p {p['start_ms']} {end} {rates}")
    deleted = store.settings.deleted_ms
    return {line for line in lines if _time(line) >= deleted}


# --- files ---------------------------------------------------------------------------------------------------------


def _files(col: Collection) -> list[tuple[str, str, str]]:
    """(name, device, day written) of every history file."""
    out = []
    try:
        names = os.listdir(col.media.dir())
    except OSError:
        return []
    for name in names:
        if name.startswith(PREFIX) and (m := _NAME.match(name)):
            out.append((name, m.group(1), m.group(2)))
    return out


def _read(col: Collection, name: str) -> frozenset[str] | None:
    """A file's lines, or None when it cannot be read or is of an unknown format."""
    folder = col.media.dir()
    key = (folder, name)
    if key not in _cache:
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                text = f.read()
            head, _, body = text.partition("\n")
            _cache[key] = (
                frozenset(line for line in body.split("\n") if line)
                if head == HEADER
                else None
            )
        except (OSError, UnicodeDecodeError):
            _cache[key] = None
    return _cache[key]


def _trash(col: Collection, names: list[str]) -> None:
    """Remove files (the removal syncs), and their copies in the media trash."""
    if not names:
        return
    col.media.trash_files(names)
    trash = os.path.join(os.path.dirname(col.media.dir()), "media.trash")
    for name in names:
        try:
            os.remove(os.path.join(trash, name))
        except OSError:
            pass


def update(col: Collection, store: ResearchStore, force: bool = False) -> int:
    """Copy the lines of this device's history that no readable file holds yet into one new file. At most once a
    local day, unless `force` (participation stopped, or the history deleted). Returns the number of files written.
    Before each sync; cheap when nothing is new."""
    today = time.strftime("%Y%m%d")
    if not force and store.get_meta(_WRITTEN_DAY) == today:
        return 0
    present: set[str] = set()
    for name, _, _ in _files(col):
        present |= _read(col, name) or frozenset()
    new = own_lines(col, store) - present
    if not new:
        return 0
    body = "\n".join(sorted(new, key=lambda x: (_time(x), x)))
    data = f"{HEADER}\n{body}\n".encode()
    name = _free_name(col, store.device, data)
    if col.media.write_data(name, data) != name:
        return 0  # not expected: the name was checked to be free
    _cache[(col.media.dir(), name)] = frozenset(new)
    store.set_meta(_WRITTEN_DAY, today)
    return 1


def _free_name(col: Collection, device: str, data: bytes) -> str:
    """The file's name: the device, the day (UTC) and the content's hash. If a different file has that name (a
    damaged copy, whose lines are written again), the hash of the content and a counter."""
    day = time.strftime("%Y%m%d", time.gmtime())
    folder = col.media.dir()
    for n in range(100):
        digest = hashlib.sha256(data + (f"\n{n}".encode() if n else b"")).hexdigest()
        name = f"{PREFIX}{device}-{day}-{digest[:12]}.txt"
        try:
            with open(os.path.join(folder, name), "rb") as f:
                if f.read() == data:
                    return name
        except FileNotFoundError:
            return name
        except OSError:
            pass
    raise RuntimeError("no free history file name")


def remove_deleted(col: Collection, deleted_ms: int, device: str | None) -> int:
    """After the user deleted the history (on any device): remove every file holding nothing newer than the
    deletion, and this device's files holding anything older. This device's newer lines are still in its own
    history, so the next update (forced) writes them again; other devices do the same with theirs."""
    old = []
    for name, owner, _ in _files(col):
        lines = _read(col, name)
        if lines is None:
            continue
        before = [_time(line) < deleted_ms for line in lines]
        if all(before) or (owner == device and any(before)):
            old.append(name)
    _trash(col, old)
    return len(old)


# --- reading -------------------------------------------------------------------------------------------------------


def _lines(col: Collection, store: ResearchStore | None) -> set[str]:
    lines: set[str] = set(own_lines(col, store)) if store is not None else set()
    for name, _, _ in _files(col):
        lines |= _read(col, name) or frozenset()
    return lines


def records(
    col: Collection, store: ResearchStore | None, card_ids: Iterable[int] | None = None
) -> list[Record]:
    """Every device's randomized answers still in the review log, oldest first, with their cancellations."""
    deleted = store.settings.deleted_ms if store is not None else 0
    wanted = {int(c) for c in card_ids} if card_ids is not None else None
    found: dict[int, Record] = {}
    cancels: dict[int, tuple[int, bool]] = {}
    for line in _lines(col, store):
        p = line.split(" ")
        try:
            if p[0] == "a" and len(p) == 12:
                rec = Record(
                    int(p[1]),
                    int(p[2]),
                    _KIND[p[3]],
                    int(p[4]),
                    p[5],
                    int(p[6]),
                    int(p[7]),
                    float(p[8]),
                    int(p[9]),
                    int(p[10]),
                    None if p[11] == "-" else float(p[11]),
                )
                if rec.rid >= deleted and (wanted is None or rec.cid in wanted):
                    # one record per answer: identical lines from several files are the same record
                    found.setdefault(rec.rid, rec)
            elif p[0] == "c" and len(p) == 5:
                rid, at = int(p[1]), int(p[3])
                if at >= deleted and (rid not in cancels or at < cancels[rid][0]):
                    cancels[rid] = (at, p[4] == "1")
        except (KeyError, ValueError, IndexError):
            continue  # a line this version cannot read
    present = _in_revlog(col, found)
    out = [r for rid, r in found.items() if present.get(rid) == r.cid]
    for r in out:
        if r.rid in cancels:
            r.cancelled_ms, r.restored = cancels[r.rid]
    out.sort(key=lambda r: r.rid)
    return out


def _in_revlog(col: Collection, recs: dict[int, Record]) -> dict[int, int]:
    rids = list(recs)
    out: dict[int, int] = {}
    for i in range(0, len(rids), 500):
        chunk = ",".join(str(r) for r in rids[i : i + 500])
        for rid, cid in col.db.all(
            f"select id, cid from revlog where id in ({chunk}) and ease between 1 and 4"
        ):
            out[int(rid)] = int(cid)
    return out


@dataclass
class Outcome:
    """What followed a randomized answer, from the review log."""

    status: str  # "pending", "completed", "ended"
    rid: int | None = None  # the next review
    grade: int | None = None
    days: float | None = None


def outcome(col: Collection, r: Record) -> Outcome:
    row = col.db.first(
        "select id, ease from revlog where cid = ? and id > ? order by id limit 1",
        r.cid,
        r.rid,
    )
    if row is None:
        exists = col.db.scalar("select 1 from cards where id = ?", r.cid)
        return Outcome("pending" if exists else "ended")
    rid, ease = int(row[0]), int(row[1])
    if 1 <= ease <= 4:
        return Outcome("completed", rid, ease, (rid - r.rid) / 86_400_000)
    return Outcome("ended", rid)  # rescheduled, Set Due Date, reset


@dataclass
class Entry:
    record: Record
    outcome: Outcome


def entries(
    col: Collection, store: ResearchStore | None, card_ids: Iterable[int] | None = None
) -> list[Entry]:
    """Randomized answers with what followed, oldest first: the history of every device, and pending assignments
    whose device's history has not arrived yet (from the cards)."""
    recs = records(col, store, card_ids)
    have = {r.rid for r in recs}
    fields = (
        assignment.fields_of(col, card_ids)
        if card_ids is not None
        else assignment.cards_with_field(col)
    )
    deleted = store.settings.deleted_ms if store is not None else 0
    for cid, a in assignment.pending_of(col, fields).items():
        rid = assignment.answer_rid(col, cid, a.at_ms)
        if rid is None or rid in have or rid < deleted:
            continue
        ease = col.db.scalar("select ease from revlog where id = ?", rid)
        recs.append(
            Record(
                rid,
                cid,
                a.population,
                0,
                "",
                0,
                int(ease or 0),
                a.m,
                a.base_ivl,
                a.assigned_ivl,
                None,
            )
        )
    recs.sort(key=lambda r: r.rid)
    return [Entry(r, outcome(col, r)) for r in recs]


def _date(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def grade_text(col: Collection, grade: int | None) -> str:
    tr = col.tr
    return {
        1: tr.studying_again(),
        2: tr.studying_hard(),
        3: tr.studying_good(),
        4: tr.studying_easy(),
    }.get(grade or 0, "?")


def kind_text(col: Collection, population: str) -> str:
    tr = col.tr
    return {
        "review": tr.qt_misc_research_kind_review(),
        "learn": tr.qt_misc_research_kind_learn(),
        "relearn": tr.qt_misc_research_kind_relearn(),
    }.get(population, population)


def entry_text(col: Collection, e: Entry) -> str:
    """One randomized answer for Card Info: what was assigned, and what followed."""
    from .adapters import target_text
    from .policy import instant_target

    tr = col.tr
    r, o = e.record, e.outcome
    kind, grade = kind_text(col, r.population), grade_text(col, r.grade)
    if r.base_target is not None:
        # under RWKV-Instant: the target retention first, the stored interval with it
        parts = [
            tr.qt_misc_research_card_target(
                date=_date(r.rid),
                kind=kind,
                grade=grade,
                base=target_text(r.base_target),
                assigned=target_text(instant_target(r.base_target, r.m)),
                multiplier=f"{r.m:.2f}",
            ),
            tr.qt_misc_research_card_fallback(
                days_start=r.base_ivl, days=r.assigned_ivl
            ),
        ]
    else:
        parts = [
            tr.qt_misc_research_card_interval(
                date=_date(r.rid),
                kind=kind,
                grade=grade,
                base=str(r.base_ivl),
                assigned=str(r.assigned_ivl),
                multiplier=f"{r.m:.2f}",
            )
        ]
    if r.cancelled_ms is not None:
        parts.append(
            tr.qt_misc_research_card_cancelled_restored(date=_date(r.cancelled_ms))
            if r.restored
            else tr.qt_misc_research_card_cancelled_left(date=_date(r.cancelled_ms))
        )
    if o.status == "completed" and o.rid is not None and o.days is not None:
        parts.append(
            tr.qt_misc_research_card_outcome(
                date=_date(o.rid), grade=grade_text(col, o.grade), days=round(o.days)
            )
        )
    elif o.status == "pending":
        parts.append(tr.qt_misc_research_card_waiting())
    else:
        parts.append(tr.qt_misc_research_card_ended())
    return " · ".join(parts)


def size_bytes(col: Collection) -> int:
    total = 0
    for name, _, _ in _files(col):
        try:
            total += os.path.getsize(os.path.join(col.media.dir(), name))
        except OSError:
            pass
    return total
