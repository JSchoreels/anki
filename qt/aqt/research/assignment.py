# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""A pending randomized review, kept on the card itself in its custom data (no aqt imports).

The answer that makes an assignment also writes it into the card's custom data, in the same commit, under one
short key. It syncs with the card like any other card data (the newer card wins, as a whole), so every device sees
the assignments of every other device, on any sync server.

An assignment is pending while the card's latest review log entry is the answer that made it: the entry whose id is
the answer's time (adapters.apply randomizes only answers whose time is a free review log id, which Anki then uses
as the id). Any later entry ends
it, whatever wrote it and whether or not the key survives: an answer on any client (stock Anki and the mobile apps
keep custom data unchanged), Set Due Date, rescheduling, a reset. Undo restores the card and removes the later entry,
so it restores the assignment's state too. Nothing here depends on the history files (history.py).

The value holds what applying or cancelling it needs: the kind of answer (one letter), the multiplier m, the interval
the scheduler gave and the assigned one, and the time of the answer (base 36).
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass

KEY = "rr"
# Anki's limit for a card's whole custom data (rslib storage/card/data.rs); exceeding it makes the answer fail.
CUSTOM_DATA_LIMIT = 100
_POPULATION = {"review": "r", "learn": "l", "relearn": "R"}
_FROM_LETTER = {v: k for k, v in _POPULATION.items()}
# The longest value: the multiplier to 6 decimals, intervals of up to 6 digits, an answer time in base 36.
_LONGEST = f"r {9.999999:.6f} 999999 999999 {'z' * 9}"


@dataclass(frozen=True)
class Assignment:
    population: str  # "review", "learn", "relearn"
    m: float
    base_ivl: int
    assigned_ivl: int
    at_ms: int  # when the answer that made it was given

    def encode(self) -> str:
        return " ".join(
            (
                _POPULATION[self.population],
                f"{self.m:.6f}",
                str(int(self.base_ivl)),
                str(int(self.assigned_ivl)),
                _base36(int(self.at_ms)),
            )
        )

    @classmethod
    def decode(cls, value: object) -> Assignment | None:
        try:
            letter, m, base, assigned, at = str(value).split(" ")
            return cls(
                _FROM_LETTER[letter], float(m), int(base), int(assigned), int(at, 36)
            )
        except (KeyError, ValueError):
            return None


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if not n:
            return out


def parse(custom_data: str) -> dict | None:
    """The card's custom data as an object (empty for none), or None when it is not an object: then it is left
    alone and the answer is not randomized."""
    if not custom_data.strip():
        return {}
    try:
        value = json.loads(custom_data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def serialize(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False) if data else ""


def size(data: dict) -> int:
    return len(serialize(data).encode("utf-8"))


def fits(other: dict) -> bool:
    """Whether the longest possible assignment fits beside the card's other custom data. Decided before the draw
    and independent of it, so skipping a card for lack of room never depends on the draw."""
    return size(other | {KEY: _LONGEST}) <= CUSTOM_DATA_LIMIT


def read(custom_data: str) -> Assignment | None:
    data = parse(custom_data)
    return Assignment.decode(data.get(KEY)) if data else None


def is_pending(a: Assignment, latest: tuple[int, int] | None) -> bool:
    """Whether the card's latest review log entry (id, ease) is the graded answer that made the assignment. A later
    entry of any kind ends it."""
    return latest is not None and latest[0] == a.at_ms and 1 <= latest[1] <= 4


def answer_rid(col, cid: int, at_ms: int) -> int | None:  # type: ignore[no-untyped-def]
    """The review log id of the card's graded answer given at `at_ms`, if it is in the review log."""
    found = col.db.scalar(
        "select 1 from revlog where id = ? and cid = ? and ease between 1 and 4",
        int(at_ms),
        int(cid),
    )
    return int(at_ms) if found else None


def answer_day(today: int, day_cutoff: int, at_ms: int) -> int:
    """The scheduler's day number when the answer at `at_ms` was given (day_cutoff: the end of today, in seconds)."""
    today_start = day_cutoff - 86400
    at = at_ms / 1000
    return today - (0 if at >= today_start else math.ceil((today_start - at) / 86400))


def _latest(col, card_ids: list[int]) -> dict[int, tuple[int, int]]:  # type: ignore[no-untyped-def]
    """Each card's latest review log entry: (id, ease)."""
    out: dict[int, tuple[int, int]] = {}
    for i in range(0, len(card_ids), 500):
        chunk = ",".join(str(int(c)) for c in card_ids[i : i + 500])
        # SQLite takes the bare column (ease) from the row holding max(id)
        for cid, rid, ease in col.db.all(
            f"select cid, max(id), ease from revlog where cid in ({chunk}) group by cid"
        ):
            out[int(cid)] = (int(rid), int(ease))
    return out


def _fields(col, where: str, *args: object) -> dict[int, Assignment]:  # type: ignore[no-untyped-def]
    out: dict[int, Assignment] = {}
    for cid, data in col.db.all(f"select id, data from cards where {where}", *args):
        try:
            custom = json.loads(data or "{}").get("cd") or ""
        except (ValueError, AttributeError):
            continue
        a = read(custom)
        if a is not None:
            out[int(cid)] = a
    return out


def cards_with_field(col) -> dict[int, Assignment]:  # type: ignore[no-untyped-def]
    """Every card carrying an assignment, pending or not. Scans the card table: only when the profile opens, after a
    sync, and after operations other than answers (undo, redo, Browser edits)."""
    # the custom data is a JSON string inside the card's data, so its key appears escaped: \"rr\"
    return _fields(col, "data like ?", '%\\"' + KEY + '\\"%')


def fields_of(col, card_ids: Iterable[int]) -> dict[int, Assignment]:  # type: ignore[no-untyped-def]
    ids = sorted({int(c) for c in card_ids})
    out: dict[int, Assignment] = {}
    for i in range(0, len(ids), 500):
        chunk = ",".join(str(c) for c in ids[i : i + 500])
        out.update(_fields(col, f"id in ({chunk})"))
    return out


def pending_of(col, candidates: dict[int, Assignment]) -> dict[int, Assignment]:  # type: ignore[no-untyped-def]
    """The candidates that are still pending."""
    latest = _latest(col, list(candidates))
    return {cid: a for cid, a in candidates.items() if is_pending(a, latest.get(cid))}
