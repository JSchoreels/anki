# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Randomized reviews: policy vectors, answers on a real collection (FSRS, RWKV-Curve, RWKV-Instant, Dynamic Desired
Retention), the assignment in card custom data, undo, cancellation, the history files and the commit hook."""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki.collection import Collection  # isort: skip (import before anki.cards)
from anki.cards import CardId, FSRSMemoryState
from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV
from anki.decks import DeckId
from anki.scheduler_pb2 import CardAnswer
from aqt.research import adapters, assignment, history, hooks, synced
from aqt.research import policy as pol
from aqt.research.store import CONSENT_VERSION, ResearchStore, Settings

# reference vectors from an independent implementation (anki-rwkv: scripts/rr01_policy.py --client-vectors)
VECTORS = Path(__file__).parent / "support" / "research"


@pytest.fixture
def col(tmp_path):
    c = Collection(str(tmp_path / "collection.anki2"))
    c.set_config("fsrs", True)
    yield c
    c.close(downgrade=False)


@pytest.fixture(autouse=True)
def _clean_hooks(monkeypatch):
    """No pending assignment (and so no registered target filter) outlives a test."""
    monkeypatch.setattr(hooks, "_mw", None)
    yield
    hooks.close_store()


def participate(
    col: Collection | None, q: float = 1.0, path: str | None = None, **kw
) -> ResearchStore:
    """A device taking part with consent, its settings shared with the collection."""
    st = ResearchStore(path)
    settings = Settings(enabled=True, consent_version=CONSENT_VERSION, q=q, **kw)
    if col is None:
        st.apply(settings, 0)
    else:
        synced.change(col, st, settings)
    return st


def reopen(path: Path) -> ResearchStore:
    """A store file opened again, at the tests' rate of 1 (a stored rate is read back capped at MAX_RATE)."""
    st = ResearchStore(str(path))
    st.settings.q = 1.0  # in memory only: the history is as it was
    return st


def review_card(col: Collection, ivl: int = 20, deck_id: int = 1) -> int:
    note = col.newNote()
    note.fields[0] = (
        f"q{time.time_ns()}"  # by position: field names follow the UI language
    )
    col.add_note(note, DeckId(deck_id))
    card = note.cards()[0]
    card.type, card.queue, card.ivl, card.due, card.reps = (
        CARD_TYPE_REV,
        QUEUE_TYPE_REV,
        ivl,
        col.sched.today,
        3,
    )
    card.memory_state = FSRSMemoryState(stability=float(ivl), difficulty=5.0)
    card.last_review_time = int(time.time()) - ivl * 86400
    col.update_card(card)
    rid = (int(time.time()) - ivl * 86400) * 1000 + card.id % 1000
    col.db.execute(
        "insert into revlog values (?, ?, -1, 3, ?, ?, 2500, 1000, 1)",
        rid,
        card.id,
        ivl,
        ivl,
    )
    return card.id


def answer(
    col: Collection,
    st: ResearchStore | None,
    cid: int,
    rating=CardAnswer.GOOD,
    dynamic=None,
    custom_data: str | None = None,
    hook: bool = True,
):
    """Answer as the reviewer does, through the commit hook's adapter (unless `hook` is off: a client without this
    feature). Returns (the interval the scheduler gave, the built answer, the assignment)."""
    card = col.get_card(CardId(cid))
    card.start_timer()
    states = col.sched.get_scheduling_states(CardId(cid))
    built = col.sched.build_answer(card=card, states=states, rating=rating)
    if custom_data is not None:  # custom scheduling's custom data for the grade
        built.new_state.custom_data = custom_data
    shown = (
        built.new_state.normal.review.scheduled_days
        if built.new_state.normal.WhichOneof("kind") == "review"
        else 0
    )
    made = adapters.apply(col, st, card, built, dynamic) if hook else None
    col.sched.answer_card(built)
    return shown, built, made


def due_again(col: Collection, cid: int) -> None:
    col.db.execute("update cards set due = ? where id = ?", col.sched.today, cid)


def new_card(col: Collection, deck_id: int = 1) -> int:
    note = col.newNote()
    note.fields[0] = f"q{time.time_ns()}"
    col.add_note(note, DeckId(deck_id))
    return note.cards()[0].id


def graduate(
    col: Collection, st: ResearchStore | None, cid: int, days: int | None = None
):
    """Answer Good through the learning or relearning steps; the graduating answer's interval set to `days` if
    given (as FSRS gives at a high desired retention). Returns answer()'s result for the graduating answer."""
    for _ in range(10):
        states = col.sched.get_scheduling_states(CardId(cid))
        if states.good.normal.WhichOneof("kind") == "review":
            break
        answer(col, st, cid)
        col.db.execute("update cards set due = 0 where id = ?", cid)
    else:
        raise AssertionError("never graduated")
    card = col.get_card(CardId(cid))
    card.start_timer()
    built = col.sched.build_answer(card=card, states=states, rating=CardAnswer.GOOD)
    if days is not None:
        built.new_state.normal.review.scheduled_days = days
        built.new_state.normal.review.fuzz_delta_days = 0
    shown = built.new_state.normal.review.scheduled_days
    made = adapters.apply(col, st, card, built)
    col.sched.answer_card(built)
    return shown, built, made


def lapse(col: Collection, ivl: int = 20) -> int:
    cid = review_card(col, ivl=ivl)
    answer(col, None, cid, CardAnswer.AGAIN)
    # The fork's FSRS keeps a card in relearning while its stability is below a day; a few days makes the
    # next Good graduate it.
    card = col.get_card(CardId(cid))
    card.memory_state = FSRSMemoryState(stability=4.0, difficulty=5.0)
    card.due = 0
    col.update_card(card)
    return cid


def instant_preset(col: Collection, deck_id: int = 1) -> None:
    """Turn on RWKV-Instant the way the fork's deck options save it: nested under "jschoreels.rwkv"."""
    conf = col.decks.config_dict_for_deck_id(DeckId(deck_id))
    conf["jschoreels.rwkv"] = {
        "rwkv_review_enabled": True,
        "rwkv_review_instant_order_enabled": True,
    }
    col.decks.update_config(conf)


def custom(col: Collection, cid: int) -> dict:
    return json.loads(col.get_card(CardId(cid)).custom_data or "{}")


def field(col: Collection, cid: int) -> assignment.Assignment | None:
    return assignment.read(col.get_card(CardId(cid)).custom_data)


def pending(col: Collection) -> dict[int, assignment.Assignment]:
    return assignment.pending_of(col, assignment.cards_with_field(col))


def last_rev(col: Collection, cid: int):
    return col.db.first(
        "select id, ivl, lastIvl, type, ease from revlog where cid = ? order by id desc limit 1",
        cid,
    )


# --- policy --------------------------------------------------------------------------------------------------------


def _tsv(name: str) -> list[dict]:
    with open(VECTORS / name, encoding="utf-8") as f:
        head, *lines = f.read().splitlines()
    return [dict(zip(head.split("\t"), line.split("\t"))) for line in lines]


def test_draws_match_the_reference_implementation():
    """Every policy against vectors from an independent implementation (anki-rwkv, `scripts/rr01_policy.py
    --client-vectors`): eligibility, the RWKV-Instant graduation rule, selection, the multiplier's support, the
    assigned interval and the fallback note. E2R v4 is defined as E2L v4."""
    policies = {(p.name, p.version): p for ps in pol.ACTIVE.values() for p in ps}
    assert pol.E2R_V4 == pol.E2L_V4.__class__(**{**pol.E2L_V4.__dict__, "name": "E2R"})
    seen = set()
    for c in _tsv("policy-draws.tsv"):
        p = policies[(c["policy"], int(c["version"]))]
        d = pol.assign(
            p,
            float(c["q"]),
            c["salt"],
            int(c["cid"]),
            int(c["prev_rid"]),
            int(c["base"]),
            int(c["max_ivl"]),
            int(c["min_ivl"]),
            c["instant"] == "1",
        )
        assert (d.u_select, d.u_m, d.u_round) == tuple(
            float(c[k]) for k in ("u_select", "u_m", "u_round")
        ), c
        assert d.opportunity == (c["opportunity"] == "1"), c
        assert d.instant == (c["support"] == "instant"), c
        if not d.opportunity:
            continue
        assert d.arm == int(c["arm"])
        for k in ("m", "a_eff", "m_lo"):
            assert getattr(d, k) == pytest.approx(float(c[k]), abs=1e-12), (k, c)
        assert (d.counterfactual_ivl, d.assigned_ivl) == (
            int(c["counterfactual_ivl"]),
            int(c["assigned_ivl"]),
        )
        assert d.fallback_note == (c["fallback_note"] or None), c
        seen.add((p.name, d.arm, d.fallback_note))
    assert {("E2", 1, None), ("E2S", 1, None), ("E2L", 1, "unchanged")} <= seen
    assert any(note == "clamped" for _, _, note in seen)


def test_target_mapping_matches_the_reference_implementation():
    for c in _tsv("policy-targets.tsv"):
        target, m = float(c["target"]), float(c["m"])
        assert pol.instant_target(target, m) == pytest.approx(
            float(c["expected"]), abs=1e-12
        ), c
        assert pol.instant_target_note(target, m) == (c["note"] or None), c


def test_target_change_never_stretches_realized_timing_beyond_m():
    # On a power forgetting curve with any decay in FSRS-6's range, the time to reach the research target is at
    # most m times (and at least 1/m times) the time to reach the usual one, so the interval caps carry over.
    def time_ratio(r0, r, d):
        return (r ** (-1 / d) - 1) / (r0 ** (-1 / d) - 1)

    for r0 in (0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 0.98):
        for d in (0.1, 0.1542, 0.25, 0.5, 0.8):
            for m in (1.2, 1.5, 2.0):
                assert time_ratio(r0, pol.instant_target(r0, m), d) <= m + 1e-9
                assert time_ratio(r0, pol.instant_target(r0, 1 / m), d) >= 1 / m - 1e-9


def test_instant_target_is_unrounded_and_one_sided_at_the_research_bounds():
    """The reference-curve target for m, not rounded, kept inside the research range on the side the draw would
    cross. A target on a bound still moves the other way; one outside the range is never moved."""
    lo, hi = pol.TARGET_BOUNDS
    x = lambda r: r ** (-1 / pol.REFERENCE_DECAY) - 1  # noqa: E731
    for r0, m in ((0.9, 1.1), (0.9, 0.93), (0.85, 1.7), (0.97, 0.6)):
        r = pol.instant_target(r0, m)
        assert x(r) / x(r0) == pytest.approx(m)
        assert pol.instant_target_note(r0, m) is None
    vals = [pol.instant_target(0.9, m) for m in (0.5, 0.8, 1.0, 1.25, 2.0)]
    assert vals == sorted(vals, reverse=True) and vals[2] == pytest.approx(0.9)
    assert pol.instant_target(hi, 0.7) == hi and pol.instant_target(hi, 1.5) < hi
    assert pol.instant_target(lo, 1.5) == lo and pol.instant_target(lo, 0.7) > lo
    assert pol.instant_target(0.985, 0.5) == hi
    assert pol.instant_target_note(0.985, 0.5) == "clamped"
    for r0 in (0.995, 0.45):
        for m in (0.5, 0.9, 1.1, 2.0):
            assert pol.instant_target(r0, m) == r0
            assert pol.instant_target_note(r0, m) == "outside"


def test_interval_bounds_shrink_the_range_symmetrically():
    p = pol.E2_V4
    assert pol.m_range(p, 30, 36500, 20)[1] == pytest.approx(1.5)
    assert pol.m_range(p, 30, 40, 1)[1] == pytest.approx(40 / 30)
    assert not pol.is_opportunity(p, 30, 32, 1)  # too little room above
    assert not pol.is_opportunity(p, 30, 36500, 29)  # too little room below
    for prev in range(1712000000000, 1712000000400):
        d = pol.assign(p, 1.0, "s", 7, prev, 30, 45, 20)
        assert 20 <= d.assigned_ivl <= 45


def test_populations_are_disjoint_and_cover_short_intervals():
    for b in (1, 2, 3):
        assert pol.policy_for("review", b) is pol.E2S_V3
    for b in (4, 30, 400):
        assert pol.policy_for("review", b) is pol.E2_V4
    for b in (2, 3, 4, 30, 400):
        for instant in (False, True):
            assert pol.policy_for("learn", b, instant) is pol.E2L_V4
            assert pol.policy_for("relearn", b, instant) is pol.E2R_V4
    assert pol.policy_for("learn", 1) is None
    assert pol.policy_for("learn", 1, instant=True) is pol.E2L_V4
    assert pol.policy_for("review", 1, instant=True) is pol.E2S_V3
    assert pol.policy_for("review", 0) is None


def _exact_distribution(policy, b, max_ivl=36500, min_ivl=1, n=20000):
    """P(assigned interval) over a fine grid of the multiplier and rounding draws."""
    lo, hi = pol.m_range(policy, b, max_ivl, min_ivl)
    out: dict[int, float] = {}
    for i in range(n):
        m = pol._multiplier(policy, (i + 0.5) / n, lo, hi)
        x = m * b
        f = math.floor(x)
        p_hi = 0.0 if x <= f else math.log(x / f) / math.log((f + 1) / f)
        for t, p in ((f, 1 - p_hi), (f + 1, p_hi)):
            if p > 0:
                t = max(1, min_ivl, min(t, max_ivl))
                out[t] = out.get(t, 0.0) + p / n
    return out


def test_short_interval_distributions():
    """The realized distribution at 1-3 days, with whole days and the minimum interval (see policy docstring)."""
    p = pol.E2S_V3
    assert not pol.is_opportunity(pol.E2_V4, 1)
    d1 = _exact_distribution(p, 1)
    assert set(d1) == {1, 2} and d1[2] == pytest.approx(0.5, abs=1e-3)
    d2 = _exact_distribution(p, 2)
    assert {t: round(v, 3) for t, v in d2.items()} == {
        1: 0.25,
        2: 0.396,
        3: 0.25,
        4: 0.104,
    }
    d3 = _exact_distribution(p, 3)
    for d, b in ((d2, 2), (d3, 3)):  # unbiased on the log scale
        assert sum(v * math.log(t / b) for t, v in d.items()) == pytest.approx(
            0, abs=1e-3
        )
    d = _exact_distribution(pol.E2R_V4, 2, min_ivl=2)
    assert min(d) == 2 and max(d) == 4
    seen = {
        pol.assign(p, 1.0, "salt", cid, 7, 3, 36500).assigned_ivl for cid in range(4000)
    }
    assert seen == set(d3)


# --- the assignment in card custom data ------------------------------------------------------------------------------


def test_the_field_is_compact_precise_and_round_trips():
    a = assignment.Assignment("relearn", 1.2345678, 12, 15, 1_790_000_123_456)
    b = assignment.Assignment.decode(a.encode())
    assert b is not None and (b.population, b.base_ivl, b.assigned_ivl, b.at_ms) == (
        "relearn",
        12,
        15,
        1_790_000_123_456,
    )
    assert abs(b.m - a.m) < 1e-6  # the target follows m to far below a percent
    assert abs(pol.instant_target(0.9, b.m) - pol.instant_target(0.9, a.m)) < 1e-6
    # the longest possible field leaves most of the card's 100 bytes to others
    longest = assignment.size({assignment.KEY: assignment._LONGEST})
    assert longest <= 45
    assert assignment.fits({"x": "y" * (100 - longest - 8)})
    assert not assignment.fits({"x": "y" * (100 - longest)})
    for bad in ("", "x 1 2 3 4", "r 1.0 2 3", "r a 2 3 4", None, 5):
        assert assignment.Assignment.decode(bad) is None


def test_a_randomized_answer_writes_the_field_and_keeps_other_custom_data(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    other = {"rwkv": "abc", "ddr": 0.92, "s": [1, 2]}
    card = col.get_card(CardId(cid))
    card.custom_data = json.dumps(other)
    col.update_card(card)
    shown, _, a = answer(col, st, cid)
    assert a is not None
    data = custom(col, cid)
    assert {k: v for k, v in data.items() if k != assignment.KEY} == other
    assert field(col, cid) == assignment.Assignment.decode(a.encode())
    assert len(col.get_card(CardId(cid)).custom_data.encode()) <= 100
    # the interval is the assigned one, for every client; the revlog row records it as usual
    card = col.get_card(CardId(cid))
    assert card.ivl == a.assigned_ivl == last_rev(col, cid)[1] and a.base_ivl == shown
    assert set(pending(col)) == {cid}
    # stored in the card's data with the key escaped, as the scan expects
    raw = col.db.scalar("select data from cards where id = ?", cid)
    assert '\\"rr\\"' in raw


def test_custom_scheduling_custom_data_for_the_grade_is_kept(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid, custom_data='{"v":"good"}')
    assert a is not None and custom(col, cid)["v"] == "good"


def test_no_room_in_custom_data_skips_randomization_and_answers_normally(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    full = {"pad": "x" * 70}
    card = col.get_card(CardId(cid))
    card.custom_data = json.dumps(full)
    col.update_card(card)
    shown, _, a = answer(col, st, cid)
    assert a is None and st.rows() == []
    assert custom(col, cid) == full
    assert col.get_card(CardId(cid)).ivl == shown


def test_not_taking_part_changes_nothing(col):
    paused = participate(col)
    synced.change(
        col, paused, Settings(enabled=False, consent_version=CONSENT_VERSION, q=1.0)
    )
    a, b = review_card(col), review_card(col)
    assert answer(col, paused, a)[2] is None
    answer(col, None, b)
    assert last_rev(col, a)[1:] == last_rev(col, b)[1:]
    assert col.get_card(CardId(a)).custom_data == "" and paused.rows() == []


def test_ineligible_answers(col):
    st = participate(col, learn=False)
    cid = review_card(col)
    assert answer(col, st, cid, CardAnswer.AGAIN)[2] is None  # Again: never
    assert graduate(col, st, new_card(col))[2] is None  # graduations: off by default
    col.set_config("fsrs", False)
    assert answer(col, st, review_card(col))[2] is None  # SM-2
    assert st.rows() == []


def test_a_later_review_ends_the_assignment_even_where_the_field_survives(col):
    """A client without this feature keeps custom data as it is: the stale field is ended by the review log, and
    dropped at the card's next answer on a device with this feature."""
    st = participate(col)
    cid = review_card(col, ivl=30)
    answer(col, st, cid)
    due_again(col, cid)
    answer(col, None, cid, hook=False)  # stock client
    assert field(col, cid) is not None and pending(col) == {}
    due_again(col, cid)
    assert answer(col, None, cid)[2] is None  # this feature, not taking part
    assert assignment.KEY not in custom(col, cid)


@pytest.mark.parametrize("how", ["set due date", "forget", "fsrs reschedule"])
def test_rescheduling_ends_the_assignment(col, how):
    st = participate(col)
    cid = review_card(col, ivl=30)
    answer(col, st, cid)
    assert set(pending(col)) == {cid}
    if how == "set due date":
        col.sched.set_due_date([CardId(cid)], "3")
    elif how == "forget":
        col.sched.schedule_cards_as_new(
            [CardId(cid)], restore_position=True, reset_counts=False
        )
    else:
        resave_preset(col, reschedule=True)
    assert pending(col) == {}


def resave_preset(col: Collection, reschedule: bool) -> None:
    """Save the preset with a new desired retention, as the deck options do: FSRS recomputes the memory states of
    its cards, and reschedules them if asked."""
    from anki.decks import UpdateDeckConfigs

    current = col.decks.get_deck_configs_for_update(DeckId(1))
    config = current.all_config[0].config
    config.config.desired_retention = 0.85
    col.decks.update_deck_configs(
        UpdateDeckConfigs(
            target_deck_id=1,
            configs=[config],
            limits=current.current_deck.limits,
            fsrs=True,
            fsrs_reschedule=reschedule,
        )
    )


def test_recomputing_memory_states_neither_ends_nor_changes_the_assignment(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    before = col.get_card(CardId(cid))
    resave_preset(col, reschedule=False)
    after = col.get_card(CardId(cid))
    assert pending(col) == {cid: assignment.Assignment.decode(a.encode())}
    assert (after.ivl, after.due, after.custom_data) == (
        before.ivl,
        before.due,
        before.custom_data,
    )


def test_undo_restores_the_field_and_answering_again_gives_the_same_assignment(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    col.undo()
    assert field(col, cid) is None and pending(col) == {}
    _, _, again = answer(col, st, cid)
    assert again is not None
    assert (again.m, again.base_ivl, again.assigned_ivl) == (
        a.m,
        a.base_ivl,
        a.assigned_ivl,
    )
    assert len(st.rows()) == 1 and st.rows()[0]["at_ms"] == again.at_ms
    # undoing the answer that ended it makes it pending again; redoing ends it again
    due_again(col, cid)
    answer(col, None, cid, hook=False)
    assert pending(col) == {}
    col.undo()
    assert set(pending(col)) == {cid}
    col.redo()
    assert pending(col) == {}


def _move_back(
    col: Collection, st: ResearchStore, cid: int, a: assignment.Assignment, days: int
) -> assignment.Assignment:
    """As if the randomized answer had been given `days` days ago."""
    shift = days * 86_400_000
    col.db.execute(
        "update revlog set id = id - ? where cid = ? and id >= ?", shift, cid, a.at_ms
    )
    st.db.execute(
        "update assignments set at_ms = at_ms - ? where cid = ?", (shift, cid)
    )
    moved = assignment.Assignment(
        a.population, a.m, a.base_ivl, a.assigned_ivl, a.at_ms - shift
    )
    card = col.get_card(CardId(cid))
    card.due -= days
    data = custom(col, cid) | {assignment.KEY: moved.encode()}
    card.custom_data = json.dumps(data, separators=(",", ":"))
    col.update_card(card)
    return moved


def test_cancel_restores_the_schedule_from_the_day_of_the_answer(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    a = _move_back(col, st, cid, a, 3)
    n, _ = adapters.cancel(col, st, [cid], 99)
    card = col.get_card(CardId(cid))
    assert n == 1 and card.ivl == a.base_ivl
    assert (
        card.due == col.sched.today - 3 + a.base_ivl
    )  # not a fresh interval from today
    assert field(col, cid) is None and pending(col) == {}
    rid = last_rev(col, cid)[0]
    assert st.cancellations() == [(rid, cid, 99, True)]
    (e,) = history.entries(col, st)
    assert (e.record.cancelled_ms, e.record.restored, e.outcome.status) == (
        99,
        True,
        "pending",
    )


def test_cancel_leaves_a_card_that_changed_since(col):
    st = participate(col)
    rescheduled, edited = review_card(col, ivl=30), review_card(col, ivl=30)
    answer(col, st, rescheduled)
    answer(col, st, edited)
    col.sched.set_due_date(
        [CardId(rescheduled)], "7"
    )  # ends the assignment: nothing to cancel
    before = col.get_card(CardId(rescheduled))
    card = col.get_card(
        CardId(edited)
    )  # changed without a review log entry (an add-on)
    card.due += 2
    col.update_card(card)
    n, _ = adapters.cancel(col, st, [rescheduled, edited], 5)
    assert n == 1
    after = col.get_card(CardId(rescheduled))
    assert (after.due, after.ivl, after.custom_data) == (
        before.due,
        before.ivl,
        before.custom_data,
    )
    card2 = col.get_card(CardId(edited))
    assert card2.due == card.due and field(col, edited) is None
    assert [c[3] for c in st.cancellations()] == [False]


def test_cancel_from_a_device_without_history(col):
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    n, _ = adapters.cancel(col, None, [cid], 5)
    assert n == 1 and col.get_card(CardId(cid)).ivl == a.base_ivl


# --- schedulers -------------------------------------------------------------------------------------------------------


def test_scheduler_kind_follows_the_preset():
    """Read with RWKV's own preset readers; FSRS otherwise, and SM-2 (None) without FSRS."""

    def fake(conf, fsrs):
        return SimpleNamespace(
            decks=SimpleNamespace(config_dict_for_deck_id=lambda did: conf),
            get_config=lambda key, default=None: fsrs,
        )

    card = SimpleNamespace(odid=0, did=1)
    on = {"rwkv_review_enabled": True, "rwkv_review_instant_order_enabled": True}
    curve = {"rwkv_review_enabled": True, "rwkv_review_instant_order_enabled": False}
    for conf, kind in (
        ({"jschoreels.rwkv": on}, adapters.INSTANT),
        ({"jschoreels.rwkv": curve}, adapters.CURVE),
        ({"other": "not json"}, adapters.FSRS),
        ({}, adapters.FSRS),
    ):
        assert adapters.scheduler_kind(fake(conf, True), card) == kind, conf
    assert adapters.scheduler_kind(fake({}, False), card) is None


def test_rwkv_curve_gets_the_interval_only(col):
    conf = col.decks.config_dict_for_deck_id(DeckId(1))
    conf["jschoreels.rwkv"] = {"rwkv_review_enabled": True}
    col.decks.update_config(conf)
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    (row,) = st.rows()
    assert row["scheduler"] == adapters.CURVE and row["base_target"] is None
    assert col.get_card(CardId(cid)).ivl == a.assigned_ivl


def test_instant_moves_the_interval_and_the_scored_target(col):
    """One draw sets the stored interval (other clients) and, while pending, the target RWKV-Instant scores the
    card with. Nothing is saved as the card's own target."""
    instant_preset(col)
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, built, a = answer(col, st, cid)
    (row,) = st.rows()
    assert row["scheduler"] == adapters.INSTANT and row["base_target"] == pytest.approx(
        0.9, abs=1e-6
    )
    assert not built.desired_retention_override_is_final
    assert col.get_card(CardId(cid)).desired_retention == pytest.approx(0.9, abs=1e-6)
    hooks.refresh(col, scan=True)
    other = review_card(col, ivl=30)
    out = hooks.on_target_retentions({cid: 0.9, other: 0.9})
    assert out[cid] == pytest.approx(pol.instant_target(0.9, a.m), abs=1e-6)
    assert out[other] == 0.9
    assert hooks.target_now(cid) == (0.9, out[cid])
    # a per-grade dynamic target is the base when present
    answer(col, st, review_card(col, ivl=30), dynamic=[0.7, 0.8, 0.85, 0.95])
    assert st.rows()[1]["base_target"] == pytest.approx(0.85)


def test_the_target_filter_is_registered_only_while_an_assignment_is_pending(
    col, monkeypatch
):
    from aqt import gui_hooks

    calls = []
    fake = SimpleNamespace(target_retentions_did_change=calls.append)
    monkeypatch.setitem(sys.modules, "aqt.rwkv_scheduler", fake)
    monkeypatch.setattr(sys.modules["aqt"], "rwkv_scheduler", fake, raising=False)
    monkeypatch.setattr(hooks, "_mw", "mw")
    hook = gui_hooks.rwkv_review_will_use_target_retentions

    def registered() -> bool:
        return hooks.on_target_retentions in hook._hooks

    st = participate(col)
    hooks.refresh(col, scan=True)
    assert not registered() and calls == []
    cid = review_card(col, ivl=30)
    answer(col, st, cid)
    hooks._answered.add(cid)  # as the commit hook does
    hooks.refresh(col, scan=False)
    assert registered() and calls == ["mw"]
    hooks.refresh(col, scan=False)
    assert calls == ["mw"]  # unchanged: no cache refresh
    due_again(col, cid)
    answer(col, None, cid, hook=False)
    hooks.refresh(
        col, scan=False
    )  # known pending cards are checked after every operation
    assert not registered() and calls == ["mw", "mw"]


def test_nothing_is_read_in_a_collection_that_never_took_part(col, monkeypatch):
    monkeypatch.setattr(
        assignment, "cards_with_field", lambda col: pytest.fail("scanned")
    )
    hooks.refresh(col, scan=True)
    assert hooks.pending_ids() == []


class Provider:
    """A desired-retention provider module (the interface Dynamic Desired Retention publishes)."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def effective_desired_retention_info(
        self, *, collection, card, current_desired_retention, answer_grade=None
    ):
        self.calls.append(card.id)
        dr, lo, hi = self.rules.get(card.id, (None, None, None))
        return SimpleNamespace(
            desired_retention=dr, minimum_interval=lo, maximum_interval=hi
        )


@pytest.fixture
def provider(monkeypatch):
    p = Provider({})
    monkeypatch.setitem(sys.modules, adapters.PROVIDER_MODULE, p)
    return p


def test_a_rule_owned_target_is_the_base_and_a_rule_edit_is_followed(col, provider):
    instant_preset(col)
    st = participate(col)
    cid = review_card(col, ivl=30)
    provider.rules[cid] = (0.95, None, None)
    _, _, a = answer(col, st, cid)
    assert st.rows()[0]["base_target"] == pytest.approx(0.95)
    hooks.refresh(col, scan=True)
    assert hooks.on_target_retentions({cid: 0.95})[cid] == pytest.approx(
        pol.instant_target(0.95, a.m)
    )
    # the rule changed while the assignment waits: the change applies to the target it gives now
    assert hooks.on_target_retentions({cid: 0.8})[cid] == pytest.approx(
        pol.instant_target(0.8, a.m)
    )


def test_provider_interval_bounds_are_respected(col, provider):
    st = participate(col)
    reference = review_card(col, ivl=40)
    shown = answer(col, None, reference)[0]
    lo, hi = shown * 3 // 4, shown * 13 // 10
    floored, capped, tight = (review_card(col, ivl=40) for _ in range(3))
    provider.rules[floored] = (None, lo, None)
    provider.rules[capped] = (None, None, hi)
    provider.rules[tight] = (None, shown - 1, shown + 1)  # too little room
    results = {cid: answer(col, st, cid) for cid in (floored, capped, tight)}
    assert all(r[0] == shown for r in results.values())
    assert results[floored][2].assigned_ivl >= lo
    assert results[capped][2].assigned_ivl <= hi
    assert results[tight][2] is None


def test_the_baseline_is_the_final_customized_answer(col):
    instant_preset(col)
    st = participate(col)
    cid = review_card(col, ivl=30)
    card = col.get_card(CardId(cid))
    card.start_timer()
    states = col.sched.get_scheduling_states(CardId(cid))
    states.good.normal.review.scheduled_days = 33  # another add-on's grade rule
    built = col.sched.build_answer(
        card=card,
        states=states,
        rating=CardAnswer.GOOD,
        desired_retention_override=0.84,
    )
    built.desired_retention_override_is_final = True
    a = adapters.apply(col, st, card, built)
    row = st.rows()[0]
    assert a is not None and (row["base_ivl"], row["base_target"]) == (
        33,
        pytest.approx(0.84),
    )


def test_learning_and_relearning_have_their_own_opt_ins(col):
    st = participate(
        col, learn=True, q_learn=1.0, relearn=True, q_relearn=1.0, reviews=False
    )
    new = new_card(col)
    shown, _, a = graduate(col, st, new, days=4)
    assert a is not None and a.population == "learn" and a.base_ivl == shown == 4
    (row,) = st.rows()
    assert (row["policy"], row["version"]) == ("E2L", 4)
    lapsed = lapse(col)
    _, _, b = graduate(col, st, lapsed, days=4)
    assert b is not None and b.population == "relearn"
    assert st.rows()[1]["policy"] == "E2R"
    assert answer(col, st, review_card(col))[2] is None  # reviews off
    # a 1-day graduation only where RWKV-Instant applies the draw to the target
    assert graduate(col, st, new_card(col), days=1)[2] is None
    instant_preset(col)
    _, _, c = graduate(col, st, new_card(col), days=1)
    assert c is not None and c.base_ivl == 1 and c.assigned_ivl >= 1


def test_relearning_respects_the_minimum_lapse_interval(col):
    conf = col.decks.config_dict_for_deck_id(DeckId(1))
    conf["lapse"]["minInt"] = 3
    col.decks.update_config(conf)
    st = participate(col, reviews=False, relearn=True, q_relearn=1.0)
    made = [graduate(col, st, lapse(col), days=4)[2] for _ in range(12)]
    assert any(made) and all(a.assigned_ivl >= 3 for a in made if a)


def test_exclusions(col):
    st = participate(col, exclude_search="tag:skip")
    tagged, searched, ok = review_card(col), review_card(col), review_card(col)
    col.tags.bulk_add([col.get_card(CardId(tagged)).nid], adapters.EXCLUDE_TAG)
    col.tags.bulk_add([col.get_card(CardId(searched)).nid], "skip")
    assert answer(col, st, tagged)[2] is None
    assert answer(col, st, searched)[2] is None
    assert answer(col, st, ok)[2] is not None
    assert adapters.exclusion(col, st.settings, tagged) == "tag"
    st.apply(Settings(**{**st.settings.__dict__, "exclude_search": "("}), 1)
    assert adapters.exclusion(col, st.settings, ok) == "invalid"
    due_again(col, ok)
    assert (
        answer(col, st, ok)[2] is None
    )  # nothing is randomized until the search is fixed


# --- the commit hook --------------------------------------------------------------------------------------------------


def test_commit_filter_runs_last():
    from aqt import gui_hooks

    hook = gui_hooks.reviewer_will_commit_answer
    other = lambda *a: a[0]  # noqa: E731
    hooks.ensure_last()
    hook.append(other)
    try:
        hooks.ensure_last()
        assert hook._hooks[-1] is hooks.on_commit_answer
        assert hook._hooks.count(hooks.on_commit_answer) == 1
    finally:
        hook.remove(other)
        hook.remove(hooks.on_commit_answer)


def test_reviewer_runs_the_commit_hook_after_building_the_answer(monkeypatch):
    pytest.importorskip("aqt.qt")
    from aqt import gui_hooks
    from aqt.reviewer import Reviewer

    seen = []

    def hook(answer, reviewer, card):
        seen.append(answer.rating)
        answer.new_state.normal.review.scheduled_days = 99
        return answer

    captured = []

    class Op:
        def success(self, cb):
            return self

        def run_in_background(self, initiator):
            pass

    monkeypatch.setattr(
        "aqt.reviewer.answer_card",
        lambda parent, answer, after_answer: captured.append(answer) or Op(),
    )
    monkeypatch.setattr("aqt.rwkv_scheduler.set_answer_rwkv_metadata", lambda *a: None)
    gui_hooks.reviewer_will_commit_answer.append(hook)
    try:
        from anki.scheduler.v3 import SchedulingStates

        states = SchedulingStates()
        states.current.normal.review.scheduled_days = 10
        states.good.normal.review.scheduled_days = 12

        class Sched:
            def build_answer(
                self, *, card, states, rating, desired_retention_override=None
            ):
                a = CardAnswer(rating=rating)
                a.new_state.CopyFrom(states.good)
                return a

        reviewer = Reviewer.__new__(Reviewer)
        reviewer.card = SimpleNamespace(id=1)
        reviewer.mw = SimpleNamespace(
            state="review", col=SimpleNamespace(sched=Sched())
        )
        reviewer.state, reviewer._answer_rendered = "answer", True
        reviewer._desired_retention_override = None
        reviewer._scheduling_states_pending = False
        reviewer._v3 = SimpleNamespace(
            states=states, rating_from_ease=lambda ease: ease - 1
        )
        monkeypatch.setattr(Reviewer, "_answer_actions_are_blocked", lambda self: False)
        monkeypatch.setattr(
            Reviewer, "_ensure_scheduling_states_ready", lambda self, why: True
        )
        monkeypatch.setattr(Reviewer, "_begin_qa_transition", lambda self: None)
        reviewer._answerCard(3)
    finally:
        gui_hooks.reviewer_will_commit_answer.remove(hook)
    assert seen == [2] and captured[0].new_state.normal.review.scheduled_days == 99


def test_the_hook_and_operations_keep_the_pending_set_without_scanning_after_answers(
    col, monkeypatch
):
    """The commit hook randomizes and notes the card; after an answer only that card and the known pending ones
    are read, after any other operation the cards are scanned (undo, redo, Browser edits)."""
    from aqt.reviewer import Reviewer

    st = participate(col)
    monkeypatch.setattr(hooks, "current_store", lambda mw, create=False: st)
    monkeypatch.setattr(hooks, "_mw", SimpleNamespace(col=col))
    fake = SimpleNamespace(target_retentions_did_change=lambda mw: None)
    monkeypatch.setitem(sys.modules, "aqt.rwkv_scheduler", fake)
    monkeypatch.setattr(sys.modules["aqt"], "rwkv_scheduler", fake, raising=False)
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(col=col)
    reviewer._v3 = None
    scans = []
    real = assignment.cards_with_field
    monkeypatch.setattr(
        assignment, "cards_with_field", lambda c: scans.append(1) or real(c)
    )
    cid = review_card(col, ivl=30)
    card = col.get_card(CardId(cid))
    card.start_timer()
    built = col.sched.build_answer(
        card=card,
        states=col.sched.get_scheduling_states(CardId(cid)),
        rating=CardAnswer.GOOD,
    )
    col.sched.answer_card(hooks.on_commit_answer(built, reviewer, card))
    hooks.on_operation_did_execute(SimpleNamespace(card=True), reviewer)
    assert hooks.pending_ids() == [cid] and scans == []
    col.undo()
    hooks.on_operation_did_execute(SimpleNamespace(card=True), None)
    assert hooks.pending_ids() == [] and scans == [1]
    hooks.on_operation_did_execute(SimpleNamespace(card=False), None)
    assert scans == [1]


def _clean(text: str) -> str:
    "Without Fluent's directional isolation marks around placeholders."
    return text.replace("\u2068", "").replace("\u2069", "")


def test_card_info_shows_the_assignment_from_the_card_and_its_history(col, monkeypatch):
    instant_preset(col)
    st = participate(col)
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    hooks.refresh(col, scan=True)
    hooks.on_target_retentions({cid: 0.9})
    rows = {_clean(k): _clean(v) for k, v in hooks.card_info_rows(col, st, cid)}
    assert _clean(col.tr.qt_misc_research_card_target_now()) in rows
    entry = rows[_clean(col.tr.qt_misc_research_card_change_active(number=1))]
    assert f"×{a.m:.2f}" in entry and col.tr.qt_misc_research_card_waiting() in entry
    # another device without this one's history still sees the pending assignment, from the card
    other = ResearchStore(None)
    rows = {_clean(k): v for k, v in hooks.card_info_rows(col, other, cid)}
    assert _clean(col.tr.qt_misc_research_card_change_active(number=1)) in rows
    # hidden while the card's question is shown
    monkeypatch.setattr(hooks, "_question_showing", lambda card_id: True)
    assert [label for label, _ in hooks.card_info_rows(col, st, cid)] == [
        col.tr.qt_misc_research_card_hidden_label()
    ]


# --- history files ----------------------------------------------------------------------------------------------------


def files(col: Collection) -> list[str]:
    return sorted(
        n for n in os.listdir(col.media.dir()) if n.startswith(history.PREFIX)
    )


def _contents(col: Collection) -> dict[str, bytes]:
    return {n: (Path(col.media.dir()) / n).read_bytes() for n in files(col)}


def _next_day(st: ResearchStore) -> None:
    """As if this device last wrote a file on an earlier day."""
    st.set_meta(history._WRITTEN_DAY, "19700101")


def test_history_files_are_append_only_and_read_back(col, tmp_path):
    """One new file per write, holding only what no file holds yet: lines from any month, read back without the
    local history (as another device does). Existing files are never changed or removed."""
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    cids = [review_card(col, ivl=30) for _ in range(3)]
    made = [answer(col, st, c)[2] for c in cids[:2]]
    # the first answer a month earlier, before midnight UTC: months and days don't split anything
    rid = last_rev(col, cids[0])[0]
    month = 31 * 86_400_000 + 1
    col.db.execute("update revlog set id = ? where id = ?", rid - month, rid)
    st.db.execute(
        "update assignments set at_ms = at_ms - ? where cid = ?", (month, cids[0])
    )
    assert history.update(col, st) == 1
    (first,) = files(col)
    assert first.startswith(f"{history.PREFIX}{st.device}-")
    before = _contents(col)
    assert history.update(col, st, force=True) == 0  # nothing new: nothing written
    # a new answer the same day waits for the next day's write, unless forced
    made.append(answer(col, st, cids[2])[2])
    assert history.update(col, st) == 0
    _next_day(st)
    assert history.update(col, st) == 1
    second = (set(files(col)) - {first}).pop()
    assert _contents(col)[first] == before[first]  # unchanged
    assert history._read(col, second) == {
        line for line in history.own_lines(col, st) if f" {cids[2]} " in line
    }
    recs = history.records(col, None)
    assert [r.cid for r in recs] == cids
    assert [r.m for r in recs] == pytest.approx([a.m for a in made])
    assert all(r.policy == "E2" and r.version == 4 and r.grade == 3 for r in recs)


def test_a_restored_or_copied_profile_only_adds_files(col, tmp_path):
    """A copy of the profile folder (the same device id) with an older history writes only what it has that no file
    holds; nothing it lacks is removed or replaced."""
    path = tmp_path / "a.sqlite"
    st = participate(col, path=str(path))
    first = review_card(col, ivl=30)
    answer(col, st, first)
    history.update(col, st)
    st.close()
    shutil.copy(path, tmp_path / "old.sqlite")
    st = reopen(path)
    second = review_card(col, ivl=30)
    answer(col, st, second)
    history.update(col, st, force=True)
    complete = _contents(col)
    assert len(complete) == 2
    # the old copy, restored: nothing to write, nothing removed
    old = reopen(tmp_path / "old.sqlite")
    assert old.device == st.device and len(old.rows()) == 1
    assert history.update(col, old, force=True) == 0 and _contents(col) == complete
    # the old copy randomizes on: one more file, the others unchanged
    third = review_card(col, ivl=30)
    answer(col, old, third)
    assert history.update(col, old, force=True) == 1
    now = _contents(col)
    assert len(now) == 3 and all(now[n] == b for n, b in complete.items())
    assert {r.cid for r in history.records(col, None)} == {first, second, third}


def test_records_are_deduplicated_and_lines_without_their_answer_ignored(col, tmp_path):
    a = participate(col, path=str(tmp_path / "a.sqlite"))
    cid = review_card(col, ivl=30)
    answer(col, a, cid)
    history.update(col, a)
    (name,) = files(col)
    # the same line in another device's file
    other = name.replace(a.device, "0" * 16)
    shutil.copy(Path(col.media.dir()) / name, Path(col.media.dir()) / other)
    assert len(history.records(col, a)) == 1
    # an undone answer: its line stays in the file, but is not a record
    col.undo()
    assert history.records(col, a) == [] and history.records(col, None) == []
    # answered again: a new record, written in a new file
    _, _, again = answer(col, a, cid)
    assert history.update(col, a, force=True) == 1
    (rec,) = history.records(col, None)
    assert rec.rid == again.at_ms
    # an unreadable or unknown file is skipped and left alone
    bad = f"{history.PREFIX}{'1' * 16}-20260101-{'a' * 12}.txt"
    (Path(col.media.dir()) / bad).write_bytes(b"\xff\xfe not text")
    unknown = f"{history.PREFIX}{'2' * 16}-20260101-{'b' * 12}.txt"
    (Path(col.media.dir()) / unknown).write_text("# some later format\na 1 2 3\n")
    history._cache.clear()
    assert len(history.records(col, a)) == 1
    history.update(col, a, force=True)
    assert bad in files(col) and unknown in files(col)


def test_lines_of_an_unreadable_own_file_are_written_again(col, tmp_path):
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    cid = review_card(col, ivl=30)
    answer(col, st, cid)
    history.update(col, st)
    (name,) = files(col)
    (Path(col.media.dir()) / name).write_bytes(b"\xff damaged")
    history._cache.clear()
    assert history.update(col, st, force=True) == 1
    assert name in files(col)  # left alone
    assert [r.cid for r in history.records(col, None)] == [cid]


def test_an_answer_not_yet_in_the_review_log_is_written_later(col, tmp_path):
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    cid = review_card(col, ivl=30)
    card = col.get_card(CardId(cid))
    card.start_timer()
    built = col.sched.build_answer(
        card=card,
        states=col.sched.get_scheduling_states(CardId(cid)),
        rating=CardAnswer.GOOD,
    )
    history.update(col, st)  # the participation period
    adapters.apply(col, st, card, built)
    # recorded before the commit; not committed yet
    assert history.update(col, st, force=True) == 0
    col.sched.answer_card(built)
    assert history.update(col, st, force=True) == 1
    assert [r.cid for r in history.records(col, None)] == [cid]


def test_pausing_writes_the_history_not_yet_in_a_file(col, tmp_path):
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    one, two = review_card(col, ivl=30), review_card(col, ivl=30)
    answer(col, st, one)
    history.update(col, st)
    answer(col, st, two)
    assert history.update(col, st) == 0  # already written today
    hooks.change_settings(
        col, st, Settings(**{**st.settings.__dict__, "enabled": False})
    )
    assert {r.cid for r in history.records(col, None)} == {one, two}
    # and before each later sync, whether or not this device takes part
    st.add_cancellation(last_rev(col, two)[0], two, 5, False)
    _next_day(st)
    hooks.update_history(col, st)
    assert history.records(col, None)[1].cancelled_ms == 5


def test_leaving_and_deleting_the_history(col, tmp_path):
    instant_preset(col)
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    cid = review_card(col, ivl=30)
    _, _, a = answer(col, st, cid)
    history.update(col, st)
    # another device's file from before the deletion
    other = files(col)[0].replace(st.device, "f" * 16)
    shutil.copy(Path(col.media.dir()) / files(col)[0], Path(col.media.dir()) / other)
    kept = _contents(col)
    # leaving, keeping the history: pending assignments run their course; the end of participation is written now
    hooks.leave(col, st, delete=False)
    assert not st.settings.enabled and st.settings.consent_version == ""
    assert len(st.rows()) == 1 and field(col, cid) is not None
    now = _contents(col)
    assert len(now) == 3 and all(now[n] == b for n, b in kept.items())
    # deleting: the history everywhere, and the pending assignments (the due date stays)
    due = col.get_card(CardId(cid)).due
    hooks.leave(col, st, delete=True)
    assert st.rows() == [] and st.periods() == [] and files(col) == []
    assert field(col, cid) is None and col.get_card(CardId(cid)).due == due
    assert synced.collection_settings(col).deleted_ms == st.settings.deleted_ms > 0
    assert history.records(col, st) == []
    # a line written before the deletion, arriving late from a device that had not seen it, is ignored
    stale = Path(col.media.dir()) / other
    stale.write_text(
        f"{history.HEADER}\na {last_rev(col, cid)[0]} {cid} r 3 E2 4 3 1.5 30 45 -\n"
    )
    history._cache.clear()
    assert history.records(col, st) == []
    assert history.remove_deleted(col, st.settings.deleted_ms, st.device) == 1


def test_a_deletion_removes_this_devices_files_with_older_lines_and_rewrites_the_rest(
    col, tmp_path
):
    """A device that randomized after another deleted the history, before it saw the deletion: when it does, its
    file holding older and newer lines is removed and the newer ones written again. Another device's such file is
    left to that device; its older lines are ignored."""
    st = participate(col, path=str(tmp_path / "a.sqlite"))
    old, new = review_card(col, ivl=30), review_card(col, ivl=30)
    answer(col, st, old)
    deleted = int(time.time() * 1000)
    time.sleep(0.01)
    answer(col, st, new)
    history.update(col, st)
    (mixed,) = files(col)
    old_line = next(line for line in history._read(col, mixed) if f" {old} " in line)
    # another device's file: the same older line, and a newer one of its own
    foreign = f"{history.PREFIX}{'e' * 16}-20261204-{'c' * 12}.txt"
    (Path(col.media.dir()) / foreign).write_text(
        f"{history.HEADER}\n{old_line}\nc {deleted + 5} 1 {deleted + 5} 0\n"
    )
    # another device's deletion arrives with the settings
    col.set_config(
        synced.SETTINGS_KEY,
        {**st.settings.to_dict(), "deleted_ms": deleted},
    )
    hooks.follow(col, st)
    assert st.settings.deleted_ms == deleted
    names = files(col)
    assert mixed not in names and foreign in names and len(names) == 2
    assert [r.cid for r in history.records(col, st)] == [new]


def test_campaign_exports_contain_neither_custom_data_nor_history_files(col, tmp_path):
    from anki._backend import RustBackend
    from aqt.donation_sharing import current_choices, export_campaign

    st = participate(col, path=str(tmp_path / "a.sqlite"))
    cid = review_card(col, ivl=30)
    answer(col, st, cid)
    history.update(col, st)
    assert field(col, cid) is not None and files(col)
    path = str(tmp_path / "campaign.colpkg")
    export_campaign(col, path, current_choices(col.models.all(), None), [1], "id")
    with zipfile.ZipFile(path) as z:
        assert not any(history.PREFIX in n for n in z.namelist())
    folder = tmp_path / "copy"
    folder.mkdir()
    db = str(folder / "copy.anki2")
    RustBackend().import_collection_package(
        backup_path=path,
        col_path=db,
        media_folder=str(folder / "media"),
        media_db=str(folder / "media.db"),
    )
    copy = Collection(db)
    try:
        assert copy.get_card(CardId(cid)).custom_data == ""
        assert copy.get_config(synced.SETTINGS_KEY, None) is None
        assert copy.db.scalar("select count() from revlog where cid = ?", cid) == 2
    finally:
        copy.close()


# --- settings -----------------------------------------------------------------------------------------------------


def test_settings_newer_wins_and_a_deletion_is_never_undone(col):
    a, b = ResearchStore(None), ResearchStore(None)
    synced.change(
        col, a, Settings(enabled=True, consent_version=CONSENT_VERSION, q=0.05)
    )
    assert synced.follow(col, b) == (True, 0) and b.settings.q == 0.05
    # an older copy of the config (another device's snapshot) is overwritten by the newer settings
    col.set_config(synced.SETTINGS_KEY, {"enabled": False, "changed_ms": 1})
    assert synced.follow(col, a) == (False, 0)
    assert synced.collection_settings(col).q == 0.05
    # b deletes; a, which had not seen it, changes a rate later: the deletion stays
    deleted = int(time.time() * 1000)
    synced.change(
        col,
        b,
        Settings(**{**b.settings.__dict__, "enabled": False, "deleted_ms": deleted}),
    )
    col.set_config(
        synced.SETTINGS_KEY, a.settings.to_dict()
    )  # a's older snapshot wins the config
    synced.change(col, a, Settings(**{**a.settings.__dict__, "q": 0.03}))
    assert synced.collection_settings(col).deleted_ms == 0  # a had not seen it yet
    # b follows a's newer change, but keeps its deletion and writes it back
    assert synced.follow(col, b) == (True, 0) and b.settings.q == 0.03
    assert synced.collection_settings(col).deleted_ms == deleted
    assert synced.follow(col, a) == (True, deleted)  # a now deletes its history too
    assert a.settings.deleted_ms == deleted and a.settings.q == 0.03
