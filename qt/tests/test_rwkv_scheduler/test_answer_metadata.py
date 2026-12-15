# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from types import SimpleNamespace

import pytest

from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv_scheduler import (
    RwkvIntervalOverride,
    RwkvReviewerPrediction,
    RwkvReviewIdentity,
    RwkvReviewState,
    RwkvStatefulReviewerBackend,
    record_collection_redo,
    record_collection_undo,
    record_reviewer_answer,
    rwkv_review_input,
    set_reviewer_backend,
)

from .reviewers import _rwkv_card, _rwkv_reviewer
from .runtimes import _SharedReviewRuntime, _undo_result, _UndoCounter


@pytest.mark.parametrize("curve_enabled", [False, True])
@pytest.mark.parametrize("duration", [5_000, 75_000])
def test_delayed_answer_keeps_question_time_for_both_live_predictions(
    monkeypatch: pytest.MonkeyPatch, duration: int, curve_enabled: bool
) -> None:
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=curve_enabled, rwkv_review_instant_order_enabled=True
    )
    shown = 42 * 86_400 + 100
    reviewer.card = card = _rwkv_card(
        card_id=1, note_id=10, duration_millis=duration, last_review_time=shown - 120
    )
    card.timer_started = shown + 0.125
    card.time_limit = lambda: 60_000
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: shown + 4)
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rwkv_scheduler.update_reviewer_scheduling_states(
        reviewer._v3.states, reviewer, card
    )
    shown_ms = shown * 1000 + 125
    answer = SimpleNamespace(
        answered_at_millis=shown_ms + duration, milliseconds_taken=duration
    )
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert answer.rwkv_retrievability == pytest.approx(0.45)
    # The answer callback may run after the displayed card has changed.
    reviewer.card = None
    backend.answered_review_retrievability(reviewer=reviewer, card=card, ease=3)
    backend.review_answered(reviewer=reviewer, card=card, ease=3)

    assert [query.show_millis for query in runtime.query_inputs] == [shown_ms, shown_ms]
    assert runtime.query_inputs[0].current_elapsed_seconds == 120
    [update] = runtime.answered_inputs
    assert update.duration_millis == min(duration, 60_000)
    assert update.show_millis == answer.answered_at_millis - update.duration_millis


def test_review_timer_is_scoped_to_the_current_presentation() -> None:
    reviewer = _rwkv_reviewer()
    reviewer.card = card = _rwkv_card(card_id=1, note_id=10, duration_millis=500)
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    for started in (None, 100.25, 105.5):
        card.timer_started = started
        backend.predict_review(reviewer=reviewer, card=card)
    reviewer.card = None
    backend.predict_review_uncached(reviewer=reviewer, card=card)
    assert [query.show_millis for query in runtime.query_inputs] == [
        None,
        100_250,
        105_500,
        None,
    ]


def test_record_reviewer_answer_skips_cramming_answer_without_undo_frame() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    counter.set(7)
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    def first(sql: str, *args: object) -> tuple[int, int] | None:
        if "select type, factor" in sql:
            assert args == (1,)
            return (3, 0)
        return None

    reviewer.mw.col.db = SimpleNamespace(first=first)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    before = backend.predict_review(reviewer=reviewer, card=card)
    generation = backend.state_generation()

    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == []
    assert backend.state_generation() == generation
    assert record_collection_undo(_undo_result(counter=7, next_counter=8)) == []
    assert record_collection_redo(_undo_result(counter=8, next_counter=9)) == []
    assert backend.state_generation() == generation
    assert backend.predict_review(reviewer=reviewer, card=card) == before


def test_record_reviewer_answer_does_not_write_card_s90_separately() -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((card.id, ease))

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    reviewer.mw.col.update_card = lambda card, skip_undo_entry=False: pytest.fail(
        "unexpected card update"
    )
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda *_args: (1, 2500),
        execute=lambda *args, **kwargs: pytest.fail("unexpected DB execute"),
        executemany=lambda *args, **kwargs: pytest.fail("unexpected DB executemany"),
        scalar=lambda *args, **kwargs: pytest.fail("unexpected DB scalar"),
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.load = lambda: pytest.fail("unexpected card reload")
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.62,
        review_enabled=True,
        interval_override_used=True,
        s90_overrides=RwkvIntervalOverride(
            again=2,
            hard=5,
            good=10,
            easy=20,
        ),
    )

    record_reviewer_answer(reviewer, card, ease=4)

    assert backend.answers == [(1, 4)]


def test_set_answer_rwkv_metadata_sets_retrievability_and_selected_s90() -> None:
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    answer = SimpleNamespace()
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.62,
        review_enabled=True,
        interval_override_used=True,
        s90_overrides=RwkvIntervalOverride(
            again=2,
            hard=5,
            good=10,
            easy=20,
        ),
    )

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=4)

    assert answer.rwkv_s90 == pytest.approx(20)
    assert answer.rwkv_retrievability == pytest.approx(0.62)
    assert answer.rwkv_review_kind == 1


def test_set_answer_rwkv_metadata_persists_same_day_relearning_kind() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 1, 1)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert answer.rwkv_review_kind == 2
    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=3,
    )
    assert review_input.card_type == int(RwkvReviewState.RELEARNING)
    assert review_input.card_queue == int(rwkv_scheduler.QUEUE_TYPE_DAY_LEARN_RELEARN)
    assert review_input.current_normal_state_kind == "relearning"


@pytest.mark.parametrize("original_kind", ["new", "learning"])
@pytest.mark.parametrize("has_memory_state", [False, True])
def test_set_answer_rwkv_metadata_keeps_learning_kind_for_rescheduled_learning_without_memory_state(
    original_kind: str,
    has_memory_state: bool,
) -> None:
    reviewer = _rwkv_reviewer()
    states = SchedulingStates()
    original = states.current.filtered.rescheduling.original_state
    getattr(original, original_kind).SetInParent()
    reviewer._v3.states = states
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.type = 0 if original_kind == "new" else 1
    next_state = SchedulingState()
    learning = next_state.filtered.rescheduling.original_state.learning
    learning.remaining_steps = 1
    if has_memory_state:
        learning.memory_state.stability = 1.0
        learning.memory_state.difficulty = 5.0
    answer = SimpleNamespace(new_state=next_state, answered_at_millis=2_000)

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert answer.rwkv_review_kind == (3 if has_memory_state else 0)
    pending = getattr(reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR)
    expected_state = (
        RwkvReviewState.FILTERED
        if has_memory_state
        else RwkvReviewState.LEARN_START
        if original_kind == "new"
        else RwkvReviewState.LEARNING
    )
    assert pending.review_input.card_type == int(expected_state)


def test_failed_answer_retry_replaces_pending_rwkv_input() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (40 * 86_400 + 100) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 0)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1_234)

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 50) * 1000),
        reviewer,
        card,
        ease=3,
    )

    # Simulate an answer operation failure followed by a retry after card changes.
    card.did = 200
    card.due = 75
    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000),
        reviewer,
        card,
        ease=3,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=200),
        ease=3,
    )
    assert review_input.identity.deck_id == 200
    assert review_input.card_due == 75


def test_ineligible_answer_retry_clears_pending_rwkv_input() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (40 * 86_400 + 100) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 0)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1_234)

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 50) * 1000),
        reviewer,
        card,
        ease=3,
    )

    card.did = 200
    card.due = 75
    reviewer.mw.col.decks.config_dict_for_deck_id = lambda deck_id: {
        "id": deck_id * 10,
        "rwkvReviewEnabled": deck_id == 100,
    }
    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000),
        reviewer,
        card,
        ease=3,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=200),
        ease=3,
    )
    assert review_input.identity.deck_id == 200
    assert review_input.card_due == 75


def test_live_answer_after_card_reload_matches_historical_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_review_id = (40 * 86_400 + 100) * 1000 + 123
    answered_at_millis = (42 * 86_400 + 100) * 1000 + 987
    raw_duration_millis = 9_000
    persisted_duration_millis = 5_000
    monkeypatch.setattr(
        rwkv_scheduler.time,
        "time",
        lambda: answered_at_millis / 1000,
    )
    rows: list[tuple[object, ...]] = [
        (
            previous_review_id,
            1,
            10,
            100,
            3,
            1_234,
            0,
            4,
            2_500,
        ),
    ]

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "from revlog r" in sql
            assert args == ()
            return list(rows)

        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            assert card_id == reset_card_id == 1
            row = rows[-1]
            return int(row[0]), int(row[4]), int(row[6])

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=raw_duration_millis,
        last_review_time=previous_review_id // 1000,
    )
    card.time_limit = lambda: persisted_duration_millis
    answer = SimpleNamespace(
        answered_at_millis=answered_at_millis,
        milliseconds_taken=raw_duration_millis,
    )

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert runtime.answered_inputs == []
    rows.append(
        (
            answered_at_millis,
            1,
            10,
            100,
            3,
            persisted_duration_millis,
            1,
            5,
            2_400,
        )
    )
    # Simulate Card.load() after the answer operation has persisted the new row.
    card.last_review_time = answered_at_millis // 1000
    card.time_taken = lambda capped=True: raw_duration_millis + 2_000
    card.ivl = 5
    card.factor = 2_400
    card.reps = 6

    record_reviewer_answer(reviewer, card, ease=3)

    live = runtime.answered_inputs[-1]
    rebuilt = rwkv_scheduler._historical_rwkv_review_inputs(reviewer).reviews[-1]
    assert (
        live.identity,
        live.ease,
        live.duration_millis,
        live.card_type,
        live.day_offset,
        live.current_elapsed_days,
        live.current_elapsed_seconds,
    ) == (
        rebuilt.identity,
        rebuilt.ease,
        rebuilt.duration_millis,
        rebuilt.card_type,
        rebuilt.day_offset,
        rebuilt.current_elapsed_days,
        rebuilt.current_elapsed_seconds,
    )
    assert live.duration_millis == persisted_duration_millis
    assert (
        live.show_millis
        == rebuilt.show_millis
        == answered_at_millis - persisted_duration_millis
    )
    assert (live.current_elapsed_days, live.current_elapsed_seconds) == (2, 172_800)


def test_live_synthetic_filtered_state_chains_within_reviewer_session() -> None:
    reviewer = _rwkv_reviewer()
    first_id = (42 * 86_400 + 50) * 1000
    second_id = (42 * 86_400 + 100) * 1000
    latest = [(first_id, 3, 1)]
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: latest[0]
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    first_answer = SimpleNamespace(answered_at_millis=second_id)

    rwkv_scheduler.set_answer_rwkv_metadata(first_answer, reviewer, card, ease=3)
    record_reviewer_answer(reviewer, card, ease=3)

    assert first_answer.rwkv_review_kind == 3
    latest[0] = (second_id, 3, 3)
    next_answer = SimpleNamespace(answered_at_millis=second_id + 1_000)
    rwkv_scheduler.set_answer_rwkv_metadata(next_answer, reviewer, card, ease=3)
    assert next_answer.rwkv_review_kind == 3
