# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import cards_pb2, scheduler_pb2
from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    common,
    input_batches,
    models,
    queue_context,
    review_history,
    workload,
    workload_forecast,
)
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvReviewIdentity,
    RwkvReviewPrediction,
    record_reviewer_answer,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_card,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
    _start_multi_batch_execution_lock_holder,
)


def test_rwkv_workload_fallback_grade_probabilities_shift_with_retrievability() -> None:
    low = rwkv_scheduler._fallback_rwkv_grade_probabilities(0.55)
    high = rwkv_scheduler._fallback_rwkv_grade_probabilities(0.95)

    assert math.isclose(sum(low), 1.0)
    assert math.isclose(sum(high), 1.0)
    assert low[0] > high[0]
    assert high[3] > low[3]


def test_comparison_input_preserves_fsrs_internal_memory() -> None:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(
        card_id=1,
        note_id=2,
        deck_id=3,
        fsrs_memory_state=cards_pb2.FsrsMemoryState(
            stability=11.0, difficulty=5.0, stability_internal=10.0, stability_fast=6.0
        ),
        fsrs_parameters=[1.0, 2.0],
        fsrs_historical_retention=0.85,
    )

    review = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(row)

    assert review.fsrs_memory_state == pytest.approx((10.0, 5.0, 6.0))
    assert review.fsrs_parameters == (1.0, 2.0)
    assert review.fsrs_historical_retention == pytest.approx(0.85)


def test_rwkv_workload_review_model_populates_time_matrix_from_cache() -> None:
    rows = [
        (retrievability, ease, int((base_seconds + ease) * 1000))
        for retrievability, base_seconds in [(0.95, 10), (0.85, 12), (0.75, 14)]
        for ease in (1, 2, 3, 4)
    ]

    class Db:
        def all(self, _query: str) -> list[tuple[float, int, int]]:
            return rows

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=Db())))

    model = rwkv_scheduler._rwkv_simulator_review_model(reviewer)
    response = scheduler_pb2.SimulateFsrsWorkloadResponse()
    rwkv_scheduler._apply_rwkv_review_time_model(response, model)
    high_r_bucket = rwkv_scheduler._rwkv_simulator_ui_bucket(0.95)

    assert response.review_time_r_bucket_count == 20
    assert response.review_time_s_bucket_count == 1
    assert len(response.review_time_again_seconds) == 20
    assert len(response.review_time_sample_counts) == 20
    assert sum(response.review_time_sample_counts) == len(rows)
    assert response.review_time_sample_counts[high_r_bucket] == 4
    assert list(response.review_time_again_coeffs) == pytest.approx(
        [10.0, 20.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_easy_coeffs) == pytest.approx(
        [13.0, 20.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_grade_weights) == pytest.approx(
        [0.25, 0.25, 0.25, 0.25]
    )
    assert len(response.review_time_success_grade_probs) == 60
    assert len(response.review_time_transition_probs) == 16


def test_rwkv_workload_simulation_inputs_include_new_and_eligible_review_cards() -> (
    None
):
    review = _rwkv_review_input(card_id=1, note_id=10)
    new = replace(
        _rwkv_review_input(card_id=4, note_id=40),
        card_type=0,
        current_elapsed_days=None,
    )
    learning = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        card_type=1,
    )
    missing_elapsed = replace(
        _rwkv_review_input(card_id=3, note_id=30),
        current_elapsed_days=None,
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, review), (2, learning), (4, new)],
            512: [(3, missing_elapsed)],
        },
        loaded_rows=4,
        parsed_cards=4,
        cards_with_state=4,
        disabled_config_cards=0,
        eligible_cards=4,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    assert rwkv_scheduler._rwkv_simulation_inputs(input_build) == [
        (1, review, 64),
        (4, new, 64),
    ]


def test_rwkv_workload_review_order_uses_shared_request_order() -> None:
    short = rwkv_scheduler._rwkv_simulation_card(
        replace(_rwkv_review_input(card_id=1, note_id=10), interval_days=3),
        RwkvReviewPrediction(retrievability=0.8),
        target_retention=0.9,
    )
    long = rwkv_scheduler._rwkv_simulation_card(
        replace(_rwkv_review_input(card_id=2, note_id=20), interval_days=30),
        RwkvReviewPrediction(retrievability=0.7),
        target_retention=0.9,
    )

    short_prediction = RwkvReviewPrediction(retrievability=0.8)
    long_prediction = RwkvReviewPrediction(retrievability=0.7)
    assert rwkv_scheduler._rwkv_simulation_review_sort_key(
        short, short_prediction, 3, 0.9
    ) < rwkv_scheduler._rwkv_simulation_review_sort_key(long, long_prediction, 3, 0.9)
    assert rwkv_scheduler._rwkv_simulation_review_sort_key(
        long, long_prediction, 7, 0.9
    ) < rwkv_scheduler._rwkv_simulation_review_sort_key(short, short_prediction, 7, 0.9)


@pytest.mark.parametrize("resident", [False, True])
def test_rwkv_workload_simulation_uses_embedded_runtime_fast_path(
    monkeypatch: pytest.MonkeyPatch,
    resident: bool,
) -> None:
    review = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={64: [(1, review)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )
    progress_updates: list[tuple[int, int]] = []
    real_set_progress = rwkv_scheduler._set_rwkv_workload_progress

    def record_progress(current: int, total: int) -> None:
        progress_updates.append((current, total))
        real_set_progress(current, total)

    monkeypatch.setattr(
        workload,
        "_set_rwkv_workload_progress",
        record_progress,
    )

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []
            self.restored: list[RwkvBackendCacheSnapshot] = []

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("fast path should not use Python prediction batches")

        def supports_resident_workload_simulation(self) -> bool:
            return resident

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            assert not resident, "resident simulation must not serialize the state"
            return snapshot

        def restore_cache_snapshot(self, restored: RwkvBackendCacheSnapshot) -> None:
            self.restored.append(restored)

        def simulate_workload(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(5, 71)
            self.calls.append(kwargs)
            return (
                1.25,
                2.5,
                [
                    (30, 3.0, 4.0, 5.0, 6),
                    (31, 7.0, 8.0, 9.0, 4),
                    (32, 11.0, 12.0, 13.0, 10),
                ],
            )

    backend = Backend()
    mw = SimpleNamespace(col=SimpleNamespace(db=SimpleNamespace()))
    review_model = rwkv_scheduler._RwkvSimulatorReviewModel(
        grade_seconds=(1.0, 2.0, 3.0, 4.0),
        bucket_probabilities={},
        review_time_r_bucket_count=2,
        review_time_s_bucket_count=1,
        review_time_again_seconds=(11.0, 12.0),
        review_time_hard_seconds=(21.0, 22.0),
        review_time_good_seconds=(31.0, 32.0),
        review_time_easy_seconds=(41.0, 42.0),
        review_time_sample_counts=(3, 4),
        review_time_again_coeffs=(10.0, 1.0, 0.0, 0.0, 0.0),
        review_time_hard_coeffs=(20.0, 2.0, 0.0, 0.0, 0.0),
        review_time_good_coeffs=(30.0, 3.0, 0.0, 0.0, 0.0),
        review_time_easy_coeffs=(40.0, 4.0, 0.0, 0.0, 0.0),
        review_time_grade_weights=(0.1, 0.2, 0.3, 0.4),
        review_time_transition_probs=(0.25,) * 16,
        review_time_transition_counts=(0,) * 16,
        review_time_success_grade_probs=(1 / 3,) * 6,
        review_time_success_grade_counts=(3, 4),
    )
    set_reviewer_backend(backend)
    key = (id(backend), id(mw.col))
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = resident_identity
    monkeypatch.setattr(
        models,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(backend_access, "_reviewer_backend_warmed_up", lambda _: True)
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **_: input_build,
    )
    monkeypatch.setattr(
        workload,
        "_rwkv_simulator_review_model",
        lambda _: review_model,
    )
    monkeypatch.setattr(
        workload,
        "_rwkv_simulation_memorized",
        lambda *_: (_ for _ in ()).throw(
            AssertionError("fast path should not use Python simulation")
        ),
    )

    request = scheduler_pb2.SimulateFsrsReviewRequest(
        search="deck:current",
        days_to_simulate=12,
        review_limit=34,
        new_limit=7,
        new_cards_ignore_review_limit=True,
        max_interval=456,
        review_order=3,
        suspend_after_lapse_count=9,
    )
    response = rwkv_scheduler.simulate_rwkv_workload(request, mw=mw)

    assert response.reviewless_end_memorized == pytest.approx(1.25)
    assert response.reviewless_end_weighted_memorized == pytest.approx(2.5)
    assert dict(response.memorized) == {
        30: pytest.approx(3.0),
        31: pytest.approx(7.0),
        32: pytest.approx(11.0),
    }
    assert dict(response.weighted_memorized) == {
        30: pytest.approx(4.0),
        31: pytest.approx(8.0),
        32: pytest.approx(12.0),
    }
    assert dict(response.cost) == {
        30: pytest.approx(5.0),
        31: pytest.approx(9.0),
        32: pytest.approx(13.0),
    }
    # A higher target can produce fewer reviews in a particular simulation.
    # Report the actual counts, so they remain consistent with its costs.
    assert dict(response.review_count) == {30: 6, 31: 4, 32: 10}
    assert response.review_time_r_bucket_count == 2
    assert response.review_time_s_bucket_count == 1
    assert list(response.review_time_again_seconds) == pytest.approx([11.0, 12.0])
    assert list(response.review_time_hard_seconds) == pytest.approx([21.0, 22.0])
    assert list(response.review_time_good_seconds) == pytest.approx([31.0, 32.0])
    assert list(response.review_time_easy_seconds) == pytest.approx([41.0, 42.0])
    assert list(response.review_time_sample_counts) == [3, 4]
    assert list(response.review_time_again_coeffs) == pytest.approx(
        [10.0, 1.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_good_coeffs) == pytest.approx(
        [30.0, 3.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_grade_weights) == pytest.approx(
        [0.1, 0.2, 0.3, 0.4]
    )
    assert len(response.review_time_transition_probs) == 16
    assert len(response.review_time_success_grade_probs) == 6
    assert backend.restored == []
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == resident_identity
    assert backend.calls == [
        {
            "inputs": [(1, review, 64)],
            "snapshot": None if resident else snapshot,
            "min_dr": 30,
            "max_dr": 99,
            "target_dr_step": 1,
            "days_to_simulate": 12,
            "scheduling": rwkv_scheduler._RwkvWorkloadScheduling(
                review_limit=34,
                new_limit=7,
                new_cards_ignore_review_limit=True,
                max_interval=456,
                review_order=3,
                suspend_after_lapses=9,
            ),
            "state_update_interval": 1,
            "review_model": review_model,
        }
    ]
    assert progress_updates == [(0, 0), (0, 71), (5, 71), (71, 71)]
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


@pytest.mark.parametrize(
    ("learner", "both_learners"),
    [
        (scheduler_pb2.RwkvComparisonOptions.RWKV, False),
        (scheduler_pb2.RwkvComparisonOptions.FSRS, True),
        (scheduler_pb2.RwkvComparisonOptions.RWKV, True),
    ],
)
def test_comparison_returns_paired_results_for_the_same_sample(
    monkeypatch: pytest.MonkeyPatch,
    learner: int,
    both_learners: bool,
) -> None:
    reviews = [
        replace(
            _rwkv_review_input(card_id=card_id, note_id=card_id + 100),
            fsrs_memory_state=(12.0, 5.0, 8.0),
        )
        for card_id in (1, 2)
    ]
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(review.identity.card_id, review) for review in reviews]
        },
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def supports_resident_workload_simulation(self) -> bool:
            return True

        def restore_cache_snapshot(self, _snapshot: object) -> None:
            raise AssertionError("resident state must not be restored")

        def compare_workloads(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(3, 17)
            self.calls.append(kwargs)
            return (
                (1.0, 0.5, [(90, 1.5, 0.7, 20.0, 3)]),
                (1.0, 0.5, [(90, 1.7, 0.8, 18.0, 2)]),
                (0.8, 0.4, [(90, 1.2, 0.6, 20.0, 3)]),
                (0.8, 0.4, [(90, 1.4, 0.7, 18.0, 2)]),
                1,
            )

    backend = Backend()
    mw = SimpleNamespace(col=SimpleNamespace(db=SimpleNamespace()))
    set_reviewer_backend(backend)
    rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(mw.col))] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr(
        models, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(backend_access, "_reviewer_backend_warmed_up", lambda _: True)
    captured: list[dict[str, object]] = []

    def load_inputs(**kwargs: object) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        captured.append(kwargs)
        return input_build

    monkeypatch.setattr(
        input_batches, "_rwkv_review_input_batches_for_search", load_inputs
    )
    model = rwkv_scheduler._RwkvSimulatorReviewModel(
        grade_seconds=(1.0, 2.0, 3.0, 4.0), bucket_probabilities={}
    )
    monkeypatch.setattr(workload, "_rwkv_simulator_review_model", lambda _: model)
    background = [(reviews[1], 0, 0, -1, -1)]
    monkeypatch.setattr(workload, "_rwkv_comparison_background", lambda *_: background)
    progress_updates: list[tuple[int, int]] = []
    monkeypatch.setattr(
        workload,
        "_set_rwkv_workload_progress",
        lambda a, b: progress_updates.append((a, b)),
    )
    request = scheduler_pb2.SimulateFsrsReviewRequest(
        search="deck:current",
        days_to_simulate=9,
        review_limit=20,
        rwkv_workload_sample_limit=1,
        rwkv_workload_target_step=10,
        rwkv_comparison=scheduler_pb2.RwkvComparisonOptions(
            learner=learner,
            scenario=scheduler_pb2.RwkvComparisonOptions.TEMPORARY_DROP,
            repetitions=1,
            compare_both_learners=both_learners,
        ),
    )

    response = rwkv_scheduler.compare_rwkv_and_fsrs_workload(request, mw=mw)

    assert response.total_cards == 2
    assert response.sampled_cards == 1
    assert response.estimated_fsrs_states == 1
    assert dict(response.fsrs.review_count) == {90: 3}
    assert dict(response.rwkv.review_count) == {90: 2}
    assert dict(response.fsrs_scored_by_fsrs.memorized) == {90: pytest.approx(1.5)}
    assert dict(response.fsrs_scored_by_rwkv.memorized) == {90: pytest.approx(1.2)}
    primary_score = (
        response.fsrs_scored_by_rwkv
        if learner == scheduler_pb2.RwkvComparisonOptions.RWKV
        else response.fsrs_scored_by_fsrs
    )
    assert dict(response.fsrs.memorized) == dict(primary_score.memorized)
    assert (
        response.fsrs.reviewless_end_memorized == response.rwkv.reviewless_end_memorized
    )
    assert captured[0]["include_comparison_data"] is True
    assert backend.calls[0]["input_scale"] == 2.0
    assert len(cast(Sequence[object], backend.calls[0]["inputs"])) == 1
    assert response.background_reviews == 1
    assert len(backend.calls) == (2 if both_learners else 1)
    assert response.HasField("other_learner") is both_learners
    if both_learners:
        first, second = backend.calls
        assert first["inputs"] is second["inputs"]
        assert first["background"] is second["background"] is background
        assert first["review_model"] is second["review_model"] is model
        other_request = cast(scheduler_pb2.SimulateFsrsReviewRequest, second["request"])
        assert other_request.rwkv_comparison.learner != learner
        assert (
            other_request.rwkv_comparison.scenario == request.rwkv_comparison.scenario
        )
        assert not other_request.rwkv_comparison.compare_both_learners
        assert response.other_learner.background_reviews == 1
        assert dict(response.other_learner.fsrs_scored_by_fsrs.memorized) == {
            90: pytest.approx(1.5)
        }
    total = 34 if both_learners else 17
    assert progress_updates == (
        [(0, total), (3, total), (20, total), (total, total)]
        if both_learners
        else [(0, total), (3, total), (total, total)]
    )


def test_comparison_background_uses_recent_other_cards_and_current_elapsed_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_start = 1_000_000_000
    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda _: SimpleNamespace(days_elapsed=400, next_day_at=day_start + 86_400),
    )
    old = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=34)
    repeated = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=35)
    sampled = replace(_rwkv_review_input(card_id=1, note_id=10), day_offset=399)
    latest = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=400)
    review_ids = [
        (day_start - 366 * 86_400 + 100) * 1000,
        (day_start - 365 * 86_400 + 200) * 1000,
        (day_start - 86_400 + 300) * 1000,
        (day_start + 400) * 1000,
    ]
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda _: SimpleNamespace(
            reviews=[old, repeated, sampled, latest], review_ids=review_ids
        ),
    )

    background = rwkv_scheduler._rwkv_comparison_background(
        object(), [(1, sampled, 64)]
    )

    assert len(background) == 1
    review, pattern_day, second, last_day, last_second = background[0]
    assert review.identity.card_id == 2
    assert review.day_offset == 400
    assert (pattern_day, second, last_day, last_second) == (0, 200, 0, 400)


def test_reviewer_answer_during_workload_simulation_invalidates_temporary_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_temporary_state = threading.Event()
    release_simulation = threading.Event()
    review = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={64: [(1, review)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    class Backend:
        def __init__(self) -> None:
            self.state = "resident"
            self.answer_calls: list[tuple[object, object, int]] = []

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("Python simulation should use live prediction calls")

        def cache_snapshot(self) -> str:
            return self.state

        def restore_cache_snapshot(self, snapshot: str) -> None:
            self.state = snapshot

        def simulate_workload(self, **_kwargs: object) -> None:
            return None

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answer_calls.append((reviewer, card, ease))

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    monkeypatch.setattr(
        models,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **_: input_build,
    )
    monkeypatch.setattr(
        workload,
        "_rwkv_simulator_review_model",
        lambda _: rwkv_scheduler._RwkvSimulatorReviewModel(
            grade_seconds=(1.0, 2.0, 3.0, 4.0),
            bucket_probabilities={},
        ),
    )

    def block_in_temporary_state(*_args: object) -> tuple[float, float]:
        backend.state = "temporary"
        entered_temporary_state.set()
        assert release_simulation.wait(timeout=5)
        return 0.0, 0.0

    monkeypatch.setattr(
        workload,
        "_rwkv_simulation_memorized",
        block_in_temporary_state,
    )
    monkeypatch.setattr(
        workload,
        "_simulate_rwkv_workload_for_target",
        lambda *_args, **_kwargs: rwkv_scheduler._RwkvSimulationPoint(
            memorized=0.0,
            weighted_memorized=0.0,
            cost=0.0,
            review_count=0,
        ),
    )

    errors: list[BaseException] = []

    def simulate() -> None:
        try:
            rwkv_scheduler.simulate_rwkv_workload(
                scheduler_pb2.SimulateFsrsReviewRequest(
                    days_to_simulate=1,
                    review_limit=1,
                    rwkv_workload_target_step=69,
                ),
                mw=reviewer.mw,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=simulate)
    thread.start()
    try:
        assert entered_temporary_state.wait(timeout=5)
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        assert backend.answer_calls == []
        assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    finally:
        release_simulation.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], InterruptedError)
    assert backend.state == "resident"
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_waiting_temporary_operation_does_not_hide_resident_state() -> None:
    backend = SimpleNamespace()
    set_reviewer_backend(cast(Any, backend))
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    release = threading.Event()
    holder = _start_multi_batch_execution_lock_holder(release)
    entered = threading.Event()
    completed = threading.Event()

    def run_temporary_operation() -> None:
        with rwkv_scheduler._temporary_reviewer_backend_operation(
            reviewer,
            cast(Any, backend),
            cache_snapshot=lambda: "snapshot",
            restore_cache_snapshot=lambda _snapshot: None,
        ) as temporary:
            assert temporary is not None
            entered.set()
        completed.set()

    worker = threading.Thread(target=run_temporary_operation)
    worker.start()
    try:
        assert not entered.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
        assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (0, identity)
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_rwkv_workload_background_job_can_be_polled_and_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    captured_cancel_event: list[threading.Event | None] = []

    def simulate(data: bytes, *, cancel_event: threading.Event | None = None) -> bytes:
        assert data == b"request"
        captured_cancel_event.append(cancel_event)
        started.set()
        release.wait(timeout=5)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("cancelled")
        response = scheduler_pb2.SimulateFsrsWorkloadResponse(
            reviewless_end_memorized=1.25,
        )
        return response.SerializeToString()

    monkeypatch.setattr(workload, "simulate_rwkv_workload_bytes", simulate)

    rwkv_scheduler.start_rwkv_workload_bytes(b"request")
    assert started.wait(timeout=5)
    assert rwkv_scheduler.rwkv_workload_result_bytes() is None

    rwkv_scheduler.cancel_rwkv_workload()
    assert captured_cancel_event[0] is not None
    assert captured_cancel_event[0].is_set()
    release.set()
    for _ in range(100):
        try:
            rwkv_scheduler.rwkv_workload_result_bytes()
        except ValueError as exc:
            assert str(exc) == "cancelled"
            break
        time.sleep(0.01)
    else:
        raise AssertionError("RWKV workload job did not finish")


def test_rwkv_workload_background_job_returns_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = scheduler_pb2.SimulateFsrsWorkloadResponse(
        reviewless_end_memorized=2.5,
    )

    def simulate_done(
        data: bytes,
        *,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        assert data == b"request"
        assert cancel_event is not None
        return response.SerializeToString()

    monkeypatch.setattr(
        workload,
        "simulate_rwkv_workload_bytes",
        simulate_done,
    )

    rwkv_scheduler.start_rwkv_workload_bytes(b"request")
    for _ in range(100):
        result = rwkv_scheduler.rwkv_workload_result_bytes()
        if result is not None:
            parsed = scheduler_pb2.SimulateFsrsWorkloadResponse()
            parsed.ParseFromString(result)
            assert parsed.reviewless_end_memorized == pytest.approx(2.5)
            break
        time.sleep(0.01)
    else:
        raise AssertionError("RWKV workload job did not finish")


def test_rwkv_workload_simulation_samples_evenly_by_card_id() -> None:
    inputs = [
        (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id + 100), 64)
        for card_id in [50, 10, 40, 20, 30]
    ]

    sampled = rwkv_scheduler._sample_rwkv_simulation_inputs(inputs, 3)

    assert [card_id for card_id, _, _ in sampled] == [10, 30, 50]


def test_rwkv_workload_sampling_scales_daily_review_limit() -> None:
    assert rwkv_scheduler._rwkv_sampled_review_limit(200, 25.0) == 8
    assert rwkv_scheduler._rwkv_sampled_review_limit(10, 25.0) == 1
    assert rwkv_scheduler._rwkv_sampled_review_limit(0, 25.0) == 0
    assert rwkv_scheduler._rwkv_sampled_review_limit(200, 1.0) == 200


def test_rwkv_workload_scaling_caps_review_count_to_daily_limit() -> None:
    response = scheduler_pb2.SimulateFsrsWorkloadResponse(
        reviewless_end_memorized=1.0,
        reviewless_end_weighted_memorized=2.0,
    )
    response.memorized[30] = 3.0
    response.weighted_memorized[30] = 4.0
    response.cost[30] = 5.0
    response.review_count[30] = 12

    rwkv_scheduler._scale_rwkv_workload_response(
        response,
        10.0,
        review_count_cap=50,
    )

    assert response.reviewless_end_memorized == pytest.approx(10.0)
    assert response.reviewless_end_weighted_memorized == pytest.approx(20.0)
    assert dict(response.memorized) == {30: pytest.approx(30.0)}
    assert dict(response.weighted_memorized) == {30: pytest.approx(40.0)}
    assert dict(response.cost) == {30: pytest.approx(50.0)}
    assert dict(response.review_count) == {30: 50}


def test_rwkv_workload_target_drs_include_max_endpoint() -> None:
    assert rwkv_scheduler._rwkv_workload_target_drs(30, 95, 10) == [
        30,
        40,
        50,
        60,
        70,
        80,
        90,
        95,
    ]
    assert rwkv_scheduler._rwkv_workload_progress_total_for_step(30, 95, 10) == 9


def test_rwkv_workload_forecast_builds_cards_and_returns_plain_bands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rwkv_deck_review = _rwkv_review_input(card_id=1, note_id=10)
    fsrs_review = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(card_id=2, note_id=20, deck_id=200, preset_id=2),
        target_retentions=(0.8, 0.8, 0.8, 0.8),
        card_queue=1,
    )
    new_card = replace(
        _rwkv_review_input(card_id=3, note_id=30),
        card_type=0,
        card_queue=0,
        current_elapsed_days=None,
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, rwkv_deck_review), (2, fsrs_review), (3, new_card)]
        },
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=2,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    band = (2.0, 1.0, 1.0, 2.0, 3.0, 4.0)

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def supports_resident_workload_simulation(self) -> bool:
            return True

        def restore_cache_snapshot(self, _snapshot: object) -> None:
            raise AssertionError("the forecast must not restore any state")

        def forecast_workload(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(1, 2)
            self.calls.append(kwargs)
            return (
                2,
                [(0, band, band, band, band, band), (1, band, band, band, band, band)],
                [(100, [1.0, 2.0], [1.0, 1.5], [0.0, 1.0])],
                1,
            )

    decks = {
        100: {"id": 100, "revToday": [42, 5], "newToday": [41, 3]},
        200: {"id": 200},
    }
    configs = {
        100: {
            "rev": {"perDay": 50},
            "new": {"perDay": 4},
            "desiredRetention": 0.85,
            "other": {"jschoreels.rwkv": {"rwkv_review_enabled": True}},
        },
        200: {"rev": {"perDay": 30}, "new": {"perDay": 0}, "desiredRetention": 0.9},
    }
    col_config = {"fsrs": True, "newCardsIgnoreReviewLimit": True}
    mw = SimpleNamespace(
        col=SimpleNamespace(
            db=SimpleNamespace(),
            sched=SimpleNamespace(today=42),
            decks=SimpleNamespace(
                get=lambda deck_id, default=False: decks.get(deck_id, default),
                config_dict_for_deck_id=lambda deck_id: configs[deck_id],
            ),
            get_config=lambda key, default=None: col_config.get(key, default),
        )
    )
    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    key = (id(backend), id(mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()
    monkeypatch.setattr(
        models, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(backend_access, "_reviewer_backend_warmed_up", lambda _: True)
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **kwargs: (
            input_build
            if kwargs["include_comparison_data"] and kwargs["include_disabled_decks"]
            else None
        ),
    )
    monkeypatch.setattr(
        queue_context,
        "_resolve_dynamic_desired_retentions_for_input_build",
        lambda _reviewer, build: build,
    )
    review_model = SimpleNamespace(grade_seconds=(1.0, 2.0, 3.0, 4.0))
    monkeypatch.setattr(
        workload, "_rwkv_simulator_review_model", lambda _: review_model
    )
    progress: list[tuple[int, int]] = []

    result = rwkv_scheduler.forecast_rwkv_workload(
        mw=mw,
        search="deck:current",
        days=2,
        paths=2,
        seed=5,
        progress=lambda current, total: progress.append((current, total)),
    )

    assert progress == [(1, 2)]
    (call,) = backend.calls
    cards = cast(list[rwkv_scheduler.RwkvForecastCardInput], call["cards"])
    assert [card.scheduler for card in cards] == [
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_RWKV,
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_FSRS,
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_RWKV,
    ]
    # Preset DR unless the input already carries a (Dynamic DR) target.
    assert [card.desired_retention for card in cards] == pytest.approx(
        [0.85, 0.8, 0.85]
    )
    # Review due 50 - today 42; learning and new cards are due today.
    assert [card.due_day for card in cards] == [8, 0, 0]
    assert [card.group for card in cards] == [100, 200, 100]
    assert call["groups"] == [(100, 50, 4, 5, 0), (200, 30, 0, 0, 0)]
    assert call["new_cards_ignore_review_limit"] is True
    assert call["days"] == 2 and call["paths"] == 2 and call["seed"] == 5
    assert call["single_step_answers"] is False
    assert result["cards"] == 3
    assert result["cards_by_scheduler"] == {"rwkv": 2, "fsrs": 1}
    assert result["estimated_fsrs_states"] == 1
    daily = cast(list[dict[str, Any]], result["daily"])
    assert [day["day"] for day in daily] == [0, 1]
    assert daily[1]["due"] == {
        "mean": 2.0,
        "p1": 1.0,
        "p5": 1.0,
        "p50": 2.0,
        "p95": 3.0,
        "p99": 4.0,
    }
    assert set(daily[0]) == {"day", "due", "done", "new", "lapses", "seconds"}
    assert result["groups"] == [
        {
            "deck_id": 100,
            "due_mean": [1.0, 2.0],
            "done_mean": [1.0, 1.5],
            "new_mean": [0.0, 1.0],
        }
    ]
    with pytest.raises(ValueError):
        rwkv_scheduler.forecast_rwkv_workload(mw=mw, days=0)


def test_rwkv_workload_forecast_job_reports_progress_and_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def forecast(**kwargs: object) -> dict[str, object]:
        progress = cast(Callable[[int, int], None], kwargs["progress"])
        progress(3, 4)
        calls.append(kwargs)
        return {"version": 1, "daily": []}

    monkeypatch.setattr(workload_forecast, "forecast_rwkv_workload", forecast)
    mw = SimpleNamespace()
    started = rwkv_scheduler.start_rwkv_workload_forecast(mw, search="cid:1", days=7)
    job_id = cast(int, started["job_id"])
    deadline = time.monotonic() + 5
    state = started
    while not state["done"] and time.monotonic() < deadline:
        time.sleep(0.01)
        state = rwkv_scheduler.rwkv_workload_forecast_progress(job_id)
    assert state["phase"] == "complete"
    assert state["result"] == {"version": 1, "daily": []}
    assert (state["current"], state["total"]) == (3, 4)
    assert calls[0]["search"] == "cid:1" and calls[0]["days"] == 7
    assert calls[0]["mw"] is mw
    assert rwkv_scheduler.rwkv_workload_forecast_progress(job_id + 100)["phase"] == (
        "missing"
    )
