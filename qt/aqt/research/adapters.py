# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Apply a draw to a built answer, after the grade is chosen and before it is committed; cancel pending ones.

An assignment is one multiplier m for the card's next review, whatever scheduler presents it:

- The chosen grade's stored interval, which FSRS, RWKV-Curve and every other client use, becomes the assigned one.
  The answer is otherwise untouched, so the revlog row and memory state are the ordinary ones.
- The assignment is written into the card's custom data in the same answer (assignment.py). While it is pending,
  RWKV-Instant on any device moves the target retention the card is scored with (its own, or a Dynamic Desired
  Retention rule's, as resolved at scoring time) by policy.instant_target, in memory only.
- Learning and relearning steps, filtered decks and SM-2 are never randomized.

The baseline is the chosen grade's final interval and target after every scheduling customization that ran before
the answer is saved (add-on hooks, custom scheduling, Dynamic Desired Retention rules). Interval bounds that a
desired-retention provider sets for the card are respected; research targets are limited only by
policy.TARGET_BOUNDS.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

from anki.collection import (  # isort: skip (import before anki.cards)
    Collection,
    OpChanges,
)
from anki.cards import Card, CardId
from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV
from anki.scheduler_pb2 import CardAnswer

from . import assignment
from . import policy as pol
from .assignment import Assignment
from .store import ResearchStore, Settings

FSRS, CURVE, INSTANT = 1, 2, 3
# Desired-retention providers publish this module (the interface RWKV-Instant consults; Dynamic Desired Retention
# implements it). Used only if already loaded: no import, no dependency.
PROVIDER_MODULE = "dynamic_desired_retention"
# Notes with this tag are never randomized (on top of the user's optional exclusion search).
EXCLUDE_TAG = "research::exclude"


def target_text(x: float) -> str:
    """A target retention for display: whole percent when it is one, else one decimal (research targets are not
    rounded, so a small change still shows)."""
    pct = round(float(x) * 100, 1)
    return f"{pct:.0f}%" if pct == round(pct) else f"{pct:.1f}%"


def exclusion(col: Collection, settings: Settings, card_id: int) -> str | None:
    """Why the card is excluded from randomization, or None: "tag" (its note has EXCLUDE_TAG), "search" (it
    matches the user's exclusion search) or "invalid" (the search cannot be run: nothing is randomized until it is
    fixed). Depends only on the card and the settings, never on a draw."""
    if col.find_cards(f'cid:{int(card_id)} "tag:{EXCLUDE_TAG}"'):
        return "tag"
    search = settings.exclude_search.strip()
    if not search:
        return None
    try:
        return "search" if col.find_cards(f"cid:{int(card_id)} ({search})") else None
    except Exception:
        return "invalid"


def scheduler_kind(col: Collection, card: Card) -> int | None:
    """The scheduler that presents the card: RWKV-Instant, RWKV-Curve, FSRS, or None (SM-2), read from its preset
    exactly as RWKV's scheduler reads it."""
    from aqt import rwkv_scheduler as rs

    conf = col.decks.config_dict_for_deck_id(card.odid or card.did)
    try:
        if rs._rwkv_review_instant_order_enabled(conf):
            return INSTANT
        if rs._rwkv_review_config_enabled(conf):
            return CURVE
    except Exception:
        pass  # a malformed preset is not read as RWKV
    if col.get_config("fsrs", False):
        return FSRS
    return None


def previous_graded_answer(col: Collection, cid: int) -> int:
    return int(
        col.db.scalar(
            "select coalesce(max(id), 0) from revlog where cid = ? and ease between 1 and 4",
            cid,
        )
    )


def provider_info(col: Collection, card: Card) -> Any | None:
    """What a loaded desired-retention provider resolves for the card, independent of the card's own target:
    `.desired_retention` (None unless one of its rules owns the card's target) and optional
    `.minimum_interval` / `.maximum_interval`."""
    module = sys.modules.get(PROVIDER_MODULE)
    info_fn = getattr(module, "effective_desired_retention_info", None)
    if not callable(info_fn):
        return None
    try:
        return info_fn(collection=col, card=card, current_desired_retention=None)
    except Exception:
        return None


def core_target(col: Collection, card: Card, conf: dict) -> float:
    """The target the core resolves for the card when the answer carries none (preset, search-based preset
    overlays, per-deck target): what an ordinary answer saves on the card."""
    try:
        value = float(col.compute_memory_state(card.id).desired_retention)
        if 0 < value < 1:
            return value
    except Exception:
        pass
    return float(conf.get("desiredRetention", 0.9))


def base_target(
    col: Collection,
    card: Card,
    answer: CardAnswer,
    dynamic: list[float] | None,
    conf: dict,
) -> tuple[float, str]:
    """The target an ordinary commit of this answer saves on the card, and where it comes from (mirrors the
    core's answer path: a final override, else native Dynamic DR's value for the grade, else the override, else
    the core's resolution)."""
    if answer.desired_retention_override_is_final and answer.HasField(
        "desired_retention_override"
    ):
        return float(answer.desired_retention_override), "final"
    if dynamic and len(dynamic) == 4:
        return float(dynamic[int(answer.rating)]), "dynamic"
    if answer.HasField("desired_retention_override"):
        return float(answer.desired_retention_override), "override"
    return core_target(col, card, conf), "core"


def answer_population(card: Card, answer: CardAnswer) -> str | None:
    """Which opt-in an answer belongs to, from the card's state before it ("review", "learn" or "relearn"), or
    None when no policy can apply: Again, a same-day or interday learning step, a filtered deck, a new state that is
    not a review."""
    cur, new = answer.current_state, answer.new_state
    if (
        answer.rating == CardAnswer.AGAIN
        or card.odid
        or cur.WhichOneof("kind") != "normal"
        or new.WhichOneof("kind") != "normal"
        or new.normal.WhichOneof("kind") != "review"
    ):
        return None
    before = cur.normal.WhichOneof("kind")
    if before == "review":
        if card.type != CARD_TYPE_REV or card.queue != QUEUE_TYPE_REV:
            return None
        return "review"
    if before in ("new", "learning"):
        return "learn"
    if before == "relearning":
        return "relearn"
    return None


def _custom_data(card: Card, answer: CardAnswer) -> str:
    """The custom data this answer saves on the card: custom scheduling's for the grade, else the card's own."""
    new = answer.new_state
    return new.custom_data if new.HasField("custom_data") else card.custom_data


def apply(
    col: Collection,
    store: ResearchStore | None,
    card: Card,
    answer: CardAnswer,
    dynamic_targets: list[float] | None = None,
) -> Assignment | None:
    """Randomize an eligible answer when its draw says so: mutates `answer` and records it in this device's history
    before it is committed. Returns the assignment, or None (the answer is left as it was, except that an earlier
    assignment's key, which this answer ends, is removed from the card; also on devices not taking part)."""
    current = _custom_data(card, answer)
    if store is None and f'"{assignment.KEY}"' not in current:
        return None
    data = assignment.parse(current)
    if data is None:
        return None  # custom data that is not an object: left alone, and not randomized
    other = {k: v for k, v in data.items() if k != assignment.KEY}
    if assignment.KEY in data:
        answer.new_state.custom_data = assignment.serialize(other)
    if store is None or not store.consent_current():
        return None
    population = answer_population(card, answer)
    if population is None or not store.settings.takes_part(population):
        return None
    if not assignment.fits(other):
        # decided before the draw, and the same whatever it would be: the card's custom data has no room left
        return None
    if col.db.scalar("select 1 from revlog where id = ?", answer.answered_at_millis):
        # the answer's time is taken as a review log id, so Anki would give the answer another one, and the card
        # could not tell its assignment's answer apart (practically never)
        return None
    return _randomize(col, store, card, answer, population, other, dynamic_targets)


def _interval_bounds(
    col: Collection, card: Card, population: str, conf: dict, info: Any | None
) -> tuple[int, int]:
    """(maximum, minimum) interval: the preset's, and a desired-retention provider's for the card."""
    max_ivl = max(1, int(conf["rev"].get("maxIvl", 36500)))
    min_ivl = 1
    if population == "relearn":
        # the deck's minimum interval after a lapse also bounds FSRS's relearning graduation
        min_ivl = max(1, int((conf.get("lapse") or {}).get("minInt", 1) or 1))
    if info is not None:
        lo_i = getattr(info, "minimum_interval", None)
        hi_i = getattr(info, "maximum_interval", None)
        if isinstance(hi_i, int) and hi_i > 0:
            max_ivl = min(max_ivl, hi_i)
        if isinstance(lo_i, int) and lo_i > min_ivl:
            min_ivl = lo_i
    return max_ivl, min_ivl


def _randomize(
    col: Collection,
    store: ResearchStore,
    card: Card,
    answer: CardAnswer,
    population: str,
    other: dict,
    dynamic_targets: list[float] | None,
) -> Assignment | None:
    s = store.settings
    kind = scheduler_kind(col, card)
    new = answer.new_state
    base = int(new.normal.review.scheduled_days)
    instant = kind == INSTANT
    policy = pol.policy_for(population, base, instant) if kind is not None else None
    if policy is None or exclusion(col, s, card.id):
        # exclusion before any draw, so it never depends on one
        return None
    conf = col.decks.config_dict_for_deck_id(card.did)
    info = provider_info(col, card)
    max_ivl, min_ivl = _interval_bounds(col, card, population, conf, info)
    prev_rid = previous_graded_answer(col, card.id)
    d = pol.assign(
        policy,
        s.rate(population),
        store.salt,
        card.id,
        prev_rid,
        base,
        max_ivl,
        min_ivl,
        instant,
    )
    if not d.opportunity or d.arm != 1:
        return None
    r0 = None
    if instant:
        # the target the card is scored with until its next answer, as it resolves now: a provider rule's when one
        # owns it, else the one an ordinary commit of this answer saves on the card
        owned = getattr(info, "desired_retention", None) if info is not None else None
        r0 = (
            float(owned)
            if owned is not None
            else base_target(col, card, answer, dynamic_targets, conf)[0]
        )
    a = Assignment(population, d.m, base, d.assigned_ivl, answer.answered_at_millis)
    value = assignment.serialize(other | {assignment.KEY: a.encode()})
    if len(value.encode("utf-8")) > assignment.CUSTOM_DATA_LIMIT:
        return (
            None  # cannot happen after fits(), but an answer must never fail validation
        )
    try:
        store.add(
            {
                "cid": card.id,
                "prev_rid": prev_rid,
                "at_ms": answer.answered_at_millis,
                "population": population,
                "policy": policy.name,
                "version": policy.version,
                "scheduler": kind,
                "grade": int(answer.rating) + 1,
                "base_ivl": base,
                "assigned_ivl": d.assigned_ivl,
                "m": d.m,
                "base_target": r0,
            }
        )
    except Exception:
        return None  # a randomization this device cannot record is not made
    new.normal.review.scheduled_days = d.assigned_ivl
    new.normal.review.fuzz_delta_days = 0
    new.custom_data = value
    return a


def cancel(
    col: Collection, store: ResearchStore | None, card_ids: Sequence[int], at_ms: int
) -> tuple[int, OpChanges]:
    """Cancel the cards' pending assignments, made on any device: return each card to the schedule its answer would
    have given, counted from the day of that answer, unless something has changed it since (a reschedule, Set Due
    Date, a filtered deck, another device); then it is left as it is. Either way the key is removed, which ends a
    changed RWKV-Instant target. No undo entry. Returns the number cancelled and the collection changes."""
    fields = assignment.pending_of(col, assignment.fields_of(col, card_ids))
    changed: list[Card] = []
    for card_id, a in fields.items():
        card = col.get_card(CardId(card_id))
        restored = _restore(col, card, a)
        data = assignment.parse(card.custom_data) or {}
        data.pop(assignment.KEY, None)
        card.custom_data = assignment.serialize(data)
        changed.append(card)
        if store is not None:
            rid = assignment.answer_rid(col, card_id, a.at_ms)
            if rid is not None:
                store.add_cancellation(rid, card_id, at_ms, restored)
    changes = (
        col.update_cards(changed, skip_undo_entry=True) if changed else OpChanges()
    )
    return len(changed), changes


def _restore(col: Collection, card: Card, a: Assignment) -> bool:
    """Put the card back to what its answer would have given without the assignment, if it is still as the
    assignment left it. Mutates `card` only when it returns True."""
    if card.odid or card.type != CARD_TYPE_REV or card.queue != QUEUE_TYPE_REV:
        return False
    day = assignment.answer_day(col.sched.today, col.sched.day_cutoff, a.at_ms)
    if card.ivl != a.assigned_ivl or card.due != day + a.assigned_ivl:
        return False
    card.ivl = a.base_ivl
    card.due = day + a.base_ivl
    return True


def clear_all(col: Collection) -> OpChanges:
    """Remove every assignment key (when the history is deleted): ends every changed RWKV-Instant target. Intervals
    already given keep their due dates."""
    cards = []
    for card_id in assignment.cards_with_field(col):
        card = col.get_card(CardId(card_id))
        data = assignment.parse(card.custom_data) or {}
        data.pop(assignment.KEY, None)
        card.custom_data = assignment.serialize(data)
        cards.append(card)
    return col.update_cards(cards, skip_undo_entry=True) if cards else OpChanges()
