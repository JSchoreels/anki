# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import math
import threading
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import scheduler_pb2
from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import queue_context, runtime_state
from aqt.rwkv_scheduler import (
    RwkvIntervalOverride,
    RwkvRecallPoint,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewState,
    RwkvStatefulReviewerBackend,
    apply_review_interval_overrides,
    current_reviewer_diagnostics,
    current_reviewer_retrievability,
    interval_from_recall_curve,
    record_reviewer_answer,
    rwkv_card_info_rows,
    rwkv_curve_scheduling_states,
    rwkv_review_identity,
    rwkv_review_input,
    set_reviewer_backend,
    unrounded_interval_from_recall_curve,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    NEXT_S90_UNAVAILABLE_ROWS,
    RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    _filtered_preview_state,
    _learning_state,
    _normal_review_state,
    _relearning_state,
    _rwkv_card,
    _rwkv_reviewer,
)
from .runtimes import _SharedReviewRuntime


def test_interval_from_recall_curve_interpolates_target() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=6, retrievability=0.80),
            RwkvRecallPoint(elapsed_days=0, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=2, retrievability=0.90),
        ],
        target_retention=0.86,
        max_interval_days=36500,
    )

    assert interval == 4


def test_unrounded_interval_from_recall_curve_keeps_fractional_crossing() -> None:
    interval = unrounded_interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0.25, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=0.5, retrievability=0.85),
        ],
        target_retention=0.90,
        max_interval_days=36500,
    )

    assert interval == pytest.approx(0.375)


def test_interval_from_recall_curve_returns_max_when_target_not_reached() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0, retrievability=0.98),
            RwkvRecallPoint(elapsed_days=7, retrievability=0.93),
        ],
        target_retention=0.90,
        max_interval_days=365,
    )

    assert interval == 365


def test_interval_from_recall_curve_clamps_to_review_day_bounds() -> None:
    immediate_interval = interval_from_recall_curve(
        [RwkvRecallPoint(elapsed_days=0, retrievability=0.80)],
        target_retention=0.90,
        max_interval_days=36500,
    )
    max_interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=1, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=100, retrievability=0.50),
        ],
        target_retention=0.90,
        max_interval_days=5,
    )

    assert immediate_interval == 1
    assert max_interval == 5


def test_interval_from_recall_curve_returns_none_for_nonmonotonic_curve() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=2, retrievability=0.90),
            RwkvRecallPoint(elapsed_days=5, retrievability=0.92),
        ],
        target_retention=0.91,
        max_interval_days=36500,
    )

    assert interval is None


@pytest.mark.parametrize(
    "points",
    [
        [RwkvRecallPoint(elapsed_days=math.inf, retrievability=0.90)],
        [RwkvRecallPoint(elapsed_days=-1, retrievability=0.90)],
        [RwkvRecallPoint(elapsed_days=1, retrievability=1.01)],
        [
            RwkvRecallPoint(elapsed_days=1, retrievability=0.90),
            RwkvRecallPoint(elapsed_days=1, retrievability=0.80),
        ],
    ],
)
def test_interval_from_recall_curve_rejects_invalid_points(
    points: list[RwkvRecallPoint],
) -> None:
    with pytest.raises(ValueError):
        interval_from_recall_curve(
            points,
            target_retention=0.90,
            max_interval_days=36500,
        )


@pytest.mark.parametrize("target_retention", [math.nan, -0.01, 1.01])
def test_interval_from_recall_curve_rejects_invalid_target(
    target_retention: float,
) -> None:
    with pytest.raises(ValueError):
        interval_from_recall_curve(
            [RwkvRecallPoint(elapsed_days=1, retrievability=0.90)],
            target_retention=target_retention,
            max_interval_days=36500,
        )


def test_apply_review_interval_overrides_changes_only_answer_review_states() -> None:
    states = SchedulingStates()
    states.current.CopyFrom(_normal_review_state(interval=9, fuzz_delta=7))
    states.again.CopyFrom(_normal_review_state(interval=1, fuzz_delta=1))
    states.hard.CopyFrom(_normal_review_state(interval=2, fuzz_delta=2))
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    states.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=4))

    updated = apply_review_interval_overrides(
        states,
        RwkvIntervalOverride(again=10, hard=20, good=30, easy=40),
        RwkvIntervalOverride(again=11, hard=22, good=33, easy=44),
    )

    assert updated.current.normal.review.scheduled_days == 9
    assert updated.current.normal.review.fuzz_delta_days == 7
    assert updated.again.normal.review.scheduled_days == 10
    assert updated.hard.normal.review.scheduled_days == 20
    assert updated.good.normal.review.scheduled_days == 30
    assert updated.easy.normal.review.scheduled_days == 40
    assert updated.again.normal.review.fuzz_delta_days == 0
    assert updated.hard.normal.review.fuzz_delta_days == 0
    assert updated.good.normal.review.fuzz_delta_days == 0
    assert updated.easy.normal.review.fuzz_delta_days == 0
    assert updated.again.normal.review.memory_state.stability == pytest.approx(11)
    assert updated.hard.normal.review.memory_state.stability == pytest.approx(22)
    assert updated.good.normal.review.memory_state.stability == pytest.approx(33)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(44)
    assert not updated.good.normal.review.memory_state.HasField("stability_internal")
    assert updated.good.normal.review.memory_state.difficulty == pytest.approx(5.0)

    assert states.again.normal.review.scheduled_days == 1
    assert states.hard.normal.review.scheduled_days == 2
    assert states.good.normal.review.scheduled_days == 3
    assert states.easy.normal.review.scheduled_days == 4


def test_apply_review_interval_overrides_skips_non_review_states() -> None:
    states = SchedulingStates()
    states.again.CopyFrom(_learning_state())
    states.hard.CopyFrom(_relearning_state())
    states.good.CopyFrom(_filtered_preview_state())
    states.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=4))

    updated = apply_review_interval_overrides(
        states,
        RwkvIntervalOverride(again=10, hard=20, good=30, easy=40),
        RwkvIntervalOverride(again=11, hard=22, good=33, easy=44),
    )

    assert updated.again.normal.learning.scheduled_secs == 60
    assert updated.hard.normal.relearning.review.scheduled_days == 20
    assert updated.hard.normal.relearning.review.fuzz_delta_days == 0
    assert (
        updated.hard.normal.relearning.review.memory_state.stability
        == pytest.approx(22)
    )
    assert updated.hard.normal.relearning.learning.scheduled_secs == 120
    assert updated.good.filtered.preview.scheduled_secs == 180
    assert updated.easy.normal.review.scheduled_days == 40
    assert updated.easy.normal.review.fuzz_delta_days == 0
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(44)


def test_apply_review_interval_overrides_rejects_invalid_interval() -> None:
    with pytest.raises(ValueError):
        apply_review_interval_overrides(
            SchedulingStates(),
            RwkvIntervalOverride(good=0),
        )


@pytest.mark.parametrize("custom_data", ["", '{"v":"reschedule"}'])
def test_rwkv_curve_rebuilds_only_the_answer_choices(custom_data: str) -> None:
    original = SchedulingStates()
    original.current.CopyFrom(_relearning_state())
    original.current.custom_data = custom_data
    original.current.normal.relearning.learning.elapsed_secs = 32
    rebuilt = SchedulingStates()
    rebuilt.current.CopyFrom(_relearning_state())
    rebuilt.current.normal.relearning.learning.elapsed_secs = 35
    rebuilt.again.CopyFrom(_learning_state())
    rebuilt.hard.CopyFrom(_learning_state())
    rebuilt.again.normal.learning.scheduled_secs = 900
    rebuilt.hard.normal.learning.scheduled_secs = 18_000
    rebuilt.good.CopyFrom(_normal_review_state(interval=2, fuzz_delta=0))
    rebuilt.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=0))

    class Backend:
        request: scheduler_pb2.SchedulingStatesWithIntervalsRequest | None = None

        def scheduling_states_with_intervals(
            self,
            request: scheduler_pb2.SchedulingStatesWithIntervalsRequest,
        ) -> SchedulingStates:
            self.request = request
            return rebuilt

    backend = Backend()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    card = SimpleNamespace(id=123)

    updated = rwkv_curve_scheduling_states(
        reviewer,
        card,
        original,
        RwkvIntervalOverride(again=0.125, hard=0.5, good=2.25, easy=4.75),
        RwkvIntervalOverride(again=0.2, hard=0.4, good=2.2, easy=4.4),
    )

    assert updated.current == original.current
    assert updated.current.HasField("custom_data")
    assert updated.current.normal.relearning.learning.elapsed_secs == 32
    assert backend.request is not None
    assert backend.request.card_id == 123
    assert backend.request.again == pytest.approx(0.125)
    assert backend.request.hard == pytest.approx(0.5)
    assert backend.request.good == pytest.approx(2.25)
    assert backend.request.easy == pytest.approx(4.75)
    assert updated.again.normal.learning.scheduled_secs == 900
    assert updated.hard.normal.learning.scheduled_secs == 18_000
    assert updated.good.normal.review.scheduled_days == 2
    assert updated.easy.normal.review.scheduled_days == 4
    assert updated.good.normal.review.memory_state.stability == pytest.approx(2.2)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(4.4)


def test_reviewer_rwkv_prediction_uses_reviews_of_other_cards() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    before = update_reviewer_scheduling_states(states, reviewer, card_b)
    record_reviewer_answer(reviewer, card_a, ease=3)
    after = update_reviewer_scheduling_states(states, reviewer, card_b)

    assert before.good.normal.review.scheduled_days == 5
    assert after.good.normal.review.scheduled_days == 6
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.55)
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card_b,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.55)
    assert diagnostics.retrievability_source == "RWKV"
    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card_b,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "55%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:4d Hard:5d Good:7d Easy:10d",
        ),
        NEXT_S90_UNAVAILABLE_ROWS[1],
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.reviewed == [(1, 3)]
    assert runtime.queries == [
        (2, None, None),
        (2, 1, ("deck", 100, 1)),
    ]
    assert runtime.query_inputs[0].is_query is True
    assert runtime.query_inputs[0].ease is None
    assert runtime.query_inputs[0].duration_millis is None
    assert runtime.query_inputs[0].identity.preset_id == 1000
    assert runtime.query_inputs[0].day_offset == 42
    assert runtime.query_inputs[0].current_normal_state_kind == "review"
    assert runtime.query_inputs[0].current_elapsed_days is None
    assert runtime.answered_inputs[0].is_query is False
    assert runtime.answered_inputs[0].ease == 3
    assert runtime.answered_inputs[0].duration_millis == 1234
    assert runtime.answered_inputs[0].reps == 5
    assert runtime.answered_inputs[0].lapses == 1
    assert states.good.normal.review.scheduled_days == 3


def test_reviewer_rwkv_prediction_overrides_all_grade_intervals_and_s90() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=4,
                    good=9,
                    easy=18,
                ),
                s90_overrides=RwkvIntervalOverride(
                    again=2,
                    hard=5,
                    good=10,
                    easy=20,
                ),
            )

    set_reviewer_backend(Backend())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.again.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    states.hard.CopyFrom(_normal_review_state(interval=6, fuzz_delta=6))
    states.good.CopyFrom(_normal_review_state(interval=12, fuzz_delta=12))
    states.easy.CopyFrom(_normal_review_state(interval=24, fuzz_delta=24))
    states.again.normal.review.memory_state.stability = 30
    states.hard.normal.review.memory_state.stability = 60
    states.good.normal.review.memory_state.stability = 120
    states.easy.normal.review.memory_state.stability = 240

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated is not states
    assert updated.again.normal.review.scheduled_days == 1
    assert updated.hard.normal.review.scheduled_days == 4
    assert updated.good.normal.review.scheduled_days == 9
    assert updated.easy.normal.review.scheduled_days == 18
    assert updated.again.normal.review.memory_state.stability == pytest.approx(2)
    assert updated.hard.normal.review.memory_state.stability == pytest.approx(5)
    assert updated.good.normal.review.memory_state.stability == pytest.approx(10)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(20)
    assert states.again.normal.review.scheduled_days == 3
    assert states.hard.normal.review.scheduled_days == 6
    assert states.good.normal.review.scheduled_days == 12
    assert states.easy.normal.review.scheduled_days == 24
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"


def test_live_scheduling_skips_prediction_while_backend_execution_is_busy() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls = 0

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls += 1
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(good=30),
            )

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    thread = threading.Thread(target=hold_execution_lock)
    thread.start()
    try:
        assert lock_acquired.wait(timeout=5)
        updated = update_reviewer_scheduling_states(states, reviewer, card)
    finally:
        release_lock.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert updated is states
    assert backend.calls == 0
    assert states.good.normal.review.scheduled_days == 3


def test_live_scheduling_discards_prediction_after_backend_replacement() -> None:
    class Replacement:
        pass

    replacement = Replacement()

    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            set_reviewer_backend(cast(Any, replacement))
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(good=30),
            )

    set_reviewer_backend(cast(Any, Backend()))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated is states
    assert states.good.normal.review.scheduled_days == 3
    assert runtime_state._reviewer_backend is replacement


@pytest.mark.parametrize(
    "enforce_grade_order",
    [True, False],
)
def test_reviewer_rwkv_grade_order_setting_is_passed_to_the_curve_computation(
    enforce_grade_order: bool,
) -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=17,
                    hard=245,
                    good=2,
                    easy=1_035,
                ),
                s90_overrides=RwkvIntervalOverride(
                    again=14,
                    hard=60,
                    good=3,
                    easy=90,
                ),
            )

    set_reviewer_backend(Backend())
    reviewer = _rwkv_reviewer(
        rwkv_review_enforce_grade_order=enforce_grade_order,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    identity = rwkv_review_identity(reviewer, card)
    assert identity is not None
    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=None,
    )
    states = SchedulingStates()
    for rating in ("again", "hard", "good", "easy"):
        getattr(states, rating).CopyFrom(_normal_review_state(interval=1, fuzz_delta=0))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert review_input.enforce_grade_order is enforce_grade_order
    assert tuple(
        getattr(updated, rating).normal.review.scheduled_days
        for rating in ("again", "hard", "good", "easy")
    ) == (17, 245, 2, 1_035)
    assert tuple(
        round(getattr(updated, rating).normal.review.memory_state.stability)
        for rating in ("again", "hard", "good", "easy")
    ) == (14, 60, 3, 90)


def test_rwkv_review_input_uses_preset_desired_retention_for_all_grade_targets() -> (
    None
):
    reviewer = _rwkv_reviewer(preset_desired_retention=0.86)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.86, 0.86, 0.86, 0.86))


def test_rwkv_review_input_falls_back_to_deck_desired_retention() -> None:
    reviewer = _rwkv_reviewer(
        resolved_preset_id=None,
        deck_desired_retention=0.82,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.82, 0.82, 0.82, 0.82))


def test_rwkv_review_input_uses_dynamic_desired_retention_per_grade() -> None:
    reviewer = _rwkv_reviewer(preset_desired_retention=0.86)
    reviewer._v3.states.dynamic_desired_retention_enabled = True
    reviewer._v3.states.dynamic_desired_retentions.extend([0.81, 0.82, 0.83, 0.84])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.81, 0.82, 0.83, 0.84))


@pytest.mark.parametrize("native_dynamic_dr", [False, True])
def test_rwkv_curve_uses_addon_grade_targets_with_card_level_retention(
    monkeypatch: pytest.MonkeyPatch, native_dynamic_dr: bool
) -> None:
    reviewer = _rwkv_reviewer(preset_desired_retention=0.75)
    reviewer._desired_retention_override = 0.6
    if native_dynamic_dr:
        reviewer._v3.states.dynamic_desired_retention_enabled = True
        reviewer._v3.states.dynamic_desired_retentions.extend([0.61, 0.65, 0.70, 0.72])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    calls: list[float] = []

    def resolve(*, current_desired_retention: float) -> dict[str, float]:
        calls.append(current_desired_retention)
        return {"easy": 0.8}

    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_api_function",
        lambda name: resolve if name == "review_grade_retentions" else None,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert calls == [0.6]
    expected = (0.61, 0.65, 0.70, 0.8) if native_dynamic_dr else (0.6, 0.6, 0.6, 0.8)
    assert review_input.target_retentions == pytest.approx(expected)


def test_rwkv_instant_does_not_use_answer_grade_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
        preset_desired_retention=0.75,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_api_function",
        lambda name: pytest.fail(f"unexpected grade lookup: {name}"),
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.75, 0.75, 0.75, 0.75))


def test_rwkv_curve_exposes_grade_targets_only_after_a_prediction_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        input: RwkvReviewInput | None = None

        def predict_review_curve(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            self.input = rwkv_review_input(
                reviewer=reviewer, card=card, identity=identity, ease=None
            )
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(
                    again=1, hard=4, good=9, easy=18
                )
            )

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(preset_desired_retention=0.75)
    reviewer._desired_retention_override = 0.6
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_api_function",
        lambda name: (
            (lambda *, current_desired_retention: {"easy": 0.8})
            if name == "review_grade_retentions"
            else None
        ),
    )
    states = SchedulingStates()
    for grade in ("again", "hard", "good", "easy"):
        getattr(states, grade).CopyFrom(_normal_review_state(interval=3, fuzz_delta=0))

    assert (
        rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) is None
    )
    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert backend.input is not None
    assert backend.input.target_retentions == pytest.approx((0.6, 0.6, 0.6, 0.8))
    assert updated.easy.normal.review.scheduled_days == 18
    assert rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) == {
        "easy": 0.8
    }
    reviewer._review_card_generation = 2
    assert (
        rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) is None
    )


def test_rwkv_review_input_encodes_filtered_state_like_training_data() -> None:
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.filtered.preview.scheduled_secs = 60
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=3,
    )

    assert review_input.current_state_kind == "filtered"
    assert review_input.card_type == int(rwkv_scheduler.RwkvReviewState.FILTERED)


@pytest.mark.parametrize(
    ("review_kind", "expected_state"),
    [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6)],
)
def test_historical_review_kind_maps_to_training_dataset_state(
    review_kind: int,
    expected_state: int,
) -> None:
    assert rwkv_scheduler._historical_review_state(review_kind) == expected_state


def test_historical_learning_start_resets_and_review_only_history_is_retained() -> None:
    rows = [
        (1_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (2_000, 1, 10, 100, 3, 100, 1, 2, 2500),
        (3_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (5_000, 1, 10, 100, 3, 100, 1, 3, 2500),
        (6_000, 2, 20, 100, 3, 100, 1, 3, 2500),
    ]

    retained = rwkv_scheduler._benchmark_retained_historical_review_rows(rows)

    assert [(row[0], state) for row, state in retained] == [
        (3_000, 0),
        (4_000, 1),
        (5_000, 2),
        (6_000, 2),
    ]


def test_explicit_benchmark_cutoffs_keep_learning_rows_append_only() -> None:
    rows = [
        (1_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (2_000, 1, 10, 100, 3, 100, 1, 2, 2500),
        (3_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 100, 0, 1, 2500),
    ]

    retained = rwkv_scheduler._benchmark_retained_historical_review_rows(
        rows,
        preserved_learning_start_cutoffs={1: 2_000},
    )
    rebuilt = rwkv_scheduler._benchmark_retained_historical_review_rows(rows)

    assert [(row[0], state) for row, state in retained] == [
        (1_000, 0),
        (2_000, 2),
        (3_000, 1),
        (4_000, 1),
    ]
    assert [(row[0], state) for row, state in rebuilt] == [
        (3_000, 0),
        (4_000, 1),
    ]


@pytest.mark.parametrize(
    ("previous_kind", "previous_ease", "expected_state"),
    [
        (1, 1, RwkvReviewState.RELEARNING),
        (1, 3, RwkvReviewState.FILTERED),
        (2, 1, RwkvReviewState.RELEARNING),
        (2, 2, RwkvReviewState.RELEARNING),
        (2, 3, RwkvReviewState.FILTERED),
        (2, 4, RwkvReviewState.FILTERED),
        (0, 3, RwkvReviewState.FILTERED),
        (3, 3, RwkvReviewState.REVIEW),
    ],
)
def test_live_same_day_review_uses_scheduler_valid_synthetic_state(
    previous_kind: int,
    previous_ease: int,
    expected_state: RwkvReviewState,
) -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (
            previous_id,
            previous_ease,
            previous_kind,
        )
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(expected_state)


def test_live_interday_rwkv_answer_remains_review() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (41 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 1, 1)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(RwkvReviewState.REVIEW)


def test_live_review_after_explicit_filtered_answer_respects_scheduler_state() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 3)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(RwkvReviewState.REVIEW)
