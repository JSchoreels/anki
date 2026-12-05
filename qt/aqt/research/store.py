# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""This device's history of randomized reviews (stdlib sqlite3; no Anki imports).

A small file in the profile folder. It holds the participation settings, the salt of this device's draws and its
device id, when this device took part and at which rates, one row per randomized answer made here, and the
cancellations made here: what the review log cannot tell later (that the answer was randomized, the multiplier, the
interval and target the scheduler gave). What happened next is read from the review log. history.py copies it to
the media folder so it survives the loss of this device. Pending assignments live on the cards (assignment.py),
independently of both.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass

from . import policy as pol

# Taking part covers randomizing reviews and keeping their history. Participants who consented to other terms are asked
# again.
CONSENT_VERSION = "rr-consent-lean-1"

_SCHEMA = """
create table if not exists meta (key text primary key, value text not null) without rowid;
-- When this device took part, and how: the rate of each kind of answer taking part, and the policy versions.
create table if not exists periods (start_ms integer not null, end_ms integer, rates text not null);
-- One row per randomized answer made here, keyed by its draw (card, previous answer): undo and answering again
-- reuse it. A row whose answer never reached the review log is ignored.
create table if not exists assignments (
  id integer primary key, cid integer not null, prev_rid integer not null, at_ms integer not null,
  population text not null, policy text not null, version integer not null, scheduler integer,
  grade integer not null, base_ivl integer not null, assigned_ivl integer not null, m real not null,
  base_target real, unique (cid, prev_rid));
-- Pending assignments cancelled here (made on any device), by the review log id of the answer that made them.
create table if not exists cancellations (
  rid integer primary key, cid integer not null, at_ms integer not null, restored integer not null);
"""
_COLS = (
    "id cid prev_rid at_ms population policy version scheduler grade base_ivl assigned_ivl m base_target"
).split()


def now_ms() -> int:
    return int(time.time() * 1000)


def store_path(profile_folder: str) -> str:
    return os.path.join(profile_folder, "randomized-reviews.sqlite")


@dataclass
class Settings:
    enabled: bool = False
    consent_version: str = ""
    exclude_search: str = ""  # an Anki search; matching cards are never randomized
    changed_ms: int = (
        0  # when the settings last changed, on any device: the newer copy wins
    )
    deleted_ms: int = 0  # when the history was last deleted, on any device: older history is ignored and removed
    # each kind of answer (pol.POPULATIONS): taking part, and its rate
    reviews: bool = True
    q: float = pol.DEFAULT_RATE
    learn: bool = False
    q_learn: float = pol.DEFAULT_RATE
    relearn: bool = False
    q_relearn: float = pol.DEFAULT_RATE

    def takes_part(self, population: str) -> bool:
        return self.enabled and bool(
            {"review": self.reviews, "learn": self.learn, "relearn": self.relearn}.get(
                population
            )
        )

    def rate(self, population: str) -> float:
        return {"learn": self.q_learn, "relearn": self.q_relearn}.get(
            population, self.q
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "consent": self.consent_version,
            "exclude": self.exclude_search,
            "changed_ms": self.changed_ms,
            "deleted_ms": self.deleted_ms,
            "reviews": self.reviews,
            "q": self.q,
            "learn": self.learn,
            "q_learn": self.q_learn,
            "relearn": self.relearn,
            "q_relearn": self.q_relearn,
        }

    @classmethod
    def from_dict(cls, v: dict) -> Settings:
        def rate(key: str) -> float:
            x = v.get(key)
            if isinstance(x, (int, float)) and not isinstance(x, bool):
                return min(max(float(x), 0.0), pol.MAX_RATE)
            return pol.DEFAULT_RATE

        return cls(
            enabled=bool(v.get("enabled")),
            consent_version=str(v.get("consent") or ""),
            exclude_search=str(v.get("exclude") or ""),
            changed_ms=int(v.get("changed_ms") or 0),
            deleted_ms=int(v.get("deleted_ms") or 0),
            reviews=bool(v.get("reviews", True)),
            q=rate("q"),
            learn=bool(v.get("learn", False)),
            q_learn=rate("q_learn"),
            relearn=bool(v.get("relearn", False)),
            q_relearn=rate("q_relearn"),
        )

    def rates(self) -> dict:
        """The rate of each kind of answer taking part, and the policies that apply."""
        return {
            population: {
                "q": self.rate(population),
                "policies": [f"{p.name} v{p.version}" for p in pol.ACTIVE[population]],
            }
            for population in pol.POPULATIONS
            if self.takes_part(population)
        }


class ResearchStore:
    def __init__(self, path: str | None):
        self.path = path
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path or ":memory:", isolation_level=None)
        self.db.execute("pragma busy_timeout = 2000")
        self.db.executescript(_SCHEMA)
        self.salt = self._ensure("salt", lambda: secrets.token_hex(16))
        # names this device's history files; random, so devices never share one (a copied profile folder shares it,
        # which history.py tolerates: files are only ever added, never changed or replaced)
        self.device = self._ensure("device", lambda: secrets.token_hex(8))
        self.created_ms = int(self._ensure("created_ms", lambda: str(now_ms())))
        settings = self._meta("settings")
        self.settings = Settings.from_dict(json.loads(settings) if settings else {})

    @classmethod
    def open_existing(cls, path: str) -> ResearchStore | None:
        return cls(path) if os.path.isfile(path) else None

    def close(self) -> None:
        self.db.close()

    def _meta(self, key: str) -> str | None:
        row = self.db.execute("select value from meta where key = ?", (key,)).fetchone()
        return row[0] if row else None

    def get_meta(self, key: str) -> str | None:
        return self._meta(key)

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("insert or replace into meta values (?, ?)", (key, value))

    def _ensure(self, key: str, make) -> str:  # type: ignore[no-untyped-def]
        value = self._meta(key)
        if value is None:
            value = make()
            self.db.execute("insert into meta values (?, ?)", (key, value))
        return value

    def apply(self, settings: Settings, at_ms: int) -> None:
        """Save new settings. `at_ms`: when this device starts or stops randomizing under them; a change of what
        takes part or of a rate ends the current period and starts a new one."""
        old = self.settings
        with self.db:
            self.db.execute("begin")
            if settings.rates() != old.rates():
                self.db.execute(
                    "update periods set end_ms = ? where end_ms is null", (at_ms,)
                )
                if settings.rates():
                    self.db.execute(
                        "insert into periods (start_ms, rates) values (?, ?)",
                        (at_ms, json.dumps(settings.rates())),
                    )
            self.db.execute(
                "insert or replace into meta values ('settings', ?)",
                (json.dumps(settings.to_dict()),),
            )
        self.settings = settings

    def consent_current(self) -> bool:
        return self.settings.consent_version == CONSENT_VERSION

    def periods(self) -> list[dict]:
        return [
            {"start_ms": a, "end_ms": b, "rates": json.loads(c)}
            for a, b, c in self.db.execute(
                "select start_ms, end_ms, rates from periods order by start_ms"
            )
        ]

    def add(self, row: dict) -> None:
        """Record a randomized answer, before it is committed. Undo and answering again give the same draw, so the
        row of that draw is replaced. A row whose answer never reached the review log is ignored by readers."""
        cols = [c for c in _COLS if c != "id" and c in row]
        self.db.execute(
            f"insert or replace into assignments ({', '.join(cols)}) values ({', '.join('?' * len(cols))})",
            [row[c] for c in cols],
        )

    def rows(self, cid: int | None = None) -> list[dict]:
        cols = ", ".join(_COLS)
        if cid is None:
            cur = self.db.execute(f"select {cols} from assignments order by at_ms")
        else:
            cur = self.db.execute(
                f"select {cols} from assignments where cid = ? order by at_ms", (cid,)
            )
        return [dict(zip(_COLS, r)) for r in cur]

    def add_cancellation(self, rid: int, cid: int, at_ms: int, restored: bool) -> None:
        self.db.execute(
            "insert or ignore into cancellations values (?, ?, ?, ?)",
            (rid, cid, at_ms, int(restored)),
        )

    def cancellations(self) -> list[tuple[int, int, int, bool]]:
        """(rid, cid, at_ms, restored)"""
        return [
            (a, b, c, bool(d))
            for a, b, c, d in self.db.execute(
                "select rid, cid, at_ms, restored from cancellations"
            )
        ]

    def delete_before(self, at_ms: int) -> None:
        """Delete the history made before `at_ms` (the participation periods that started before it included)."""
        with self.db:
            self.db.execute("begin")
            self.db.execute("delete from assignments where at_ms < ?", (at_ms,))
            self.db.execute("delete from cancellations where at_ms < ?", (at_ms,))
            self.db.execute("delete from periods where start_ms < ?", (at_ms,))

    def size_bytes(self) -> int:
        return (
            os.path.getsize(self.path) if self.path and os.path.exists(self.path) else 0
        )
