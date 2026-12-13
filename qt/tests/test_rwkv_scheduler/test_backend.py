# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvIntervalOverride,
    RwkvReviewCandidate,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
    RwkvWarmUpProgress,
    current_reviewer_retrievability,
    record_collection_undo,
    record_reviewer_answer,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    _normal_review_state,
    _rwkv_cache_reviewer,
    _rwkv_card,
    _rwkv_review_input,
    _rwkv_reviewer,
    _warm_up_review_input,
)
from .runtimes import (
    _CacheRuntime,
    _FailingResetStashingRuntime,
    _ResidentCacheRuntime,
    _SharedReviewRuntime,
    _SpillingResidentCacheRuntime,
    _StashingResidentCacheRuntime,
    _undo_result,
    _UndoCounter,
)


def test_scheduler_module_tracks_backend_replacement() -> None:
    first = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    second = RwkvStatefulReviewerBackend(_SharedReviewRuntime())

    set_reviewer_backend(first)
    assert rwkv_scheduler._reviewer_backend is first
    assert set_reviewer_backend(second) is first
    assert rwkv_scheduler._reviewer_backend is second
    assert set_reviewer_backend(None) is second
    assert rwkv_scheduler._reviewer_backend is None


def test_stateful_reviewer_backend_batches_runtime_predictions() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_requests: list[RwkvReviewPredictionRequest] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_requests.extend(requests)
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                    interval_overrides=RwkvIntervalOverride(
                        again=7 + request.review_input.identity.card_id,
                        hard=8 + request.review_input.identity.card_id,
                        good=10 + request.review_input.identity.card_id,
                        easy=14 + request.review_input.identity.card_id,
                    ),
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    card_c = _rwkv_card(card_id=3, note_id=30, duration_millis=6789)
    backend.review_answered(reviewer=reviewer, card=card_a, ease=3)

    predictions = backend.predict_reviews(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_b),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ]
    )

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    first, second = [prediction for prediction in predictions if prediction]
    assert first.interval_overrides == RwkvIntervalOverride(
        again=9,
        hard=10,
        good=12,
        easy=16,
    )
    assert second.interval_overrides == RwkvIntervalOverride(
        again=10,
        hard=11,
        good=13,
        easy=17,
    )
    assert runtime.queries == []
    assert [
        (
            request.review_input.identity.card_id,
            request.review_input.is_query,
            request.global_state,
            request.deck_state,
        )
        for request in runtime.batch_requests
    ] == [
        (2, True, 1, ("deck", 100, 1)),
        (3, True, 1, ("deck", 100, 1)),
    ]


def test_stateful_reviewer_backend_caches_batch_query_predictions() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                    interval_overrides=RwkvIntervalOverride(
                        good=10 + request.review_input.identity.card_id
                    ),
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    candidates = [
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=2, note_id=20, duration_millis=5678),
        ),
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=3, note_id=30, duration_millis=6789),
        ),
    ]

    first = backend.predict_reviews(candidates)
    second = backend.predict_reviews(candidates)

    assert [prediction.retrievability for prediction in first if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert [prediction.retrievability for prediction in second if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert runtime.batch_card_ids == [[2, 3]]


def test_rwkv_review_scores_batches_only_prediction_cache_misses() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=2, note_id=20, duration_millis=2345)
    card_b = _rwkv_card(card_id=3, note_id=30, duration_millis=3456)
    card_c = _rwkv_card(card_id=4, note_id=40, duration_millis=4567)

    backend.predict_reviews(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_a),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ]
    )
    runtime.batch_card_ids.clear()

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_a),
            RwkvReviewCandidate(reviewer=reviewer, card=card_b),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ],
        batch_size=1,
    )

    assert scores == [
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
        (4, pytest.approx(0.40)),
    ]
    assert runtime.batch_card_ids == [[3]]


def test_rwkv_review_scores_use_retrievability_only_batch_path() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.retrievability_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                0.10 * request.review_input.identity.card_id for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
            ),
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(card_id=3, note_id=30, duration_millis=3456),
            ),
        ],
        batch_size=512,
    )

    assert scores == [
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
    ]
    assert runtime.retrievability_card_ids == [[2, 3]]


def test_rwkv_review_input_scores_use_resident_state_and_cache() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    inputs = [
        (2, _rwkv_review_input(card_id=2, note_id=20)),
        (3, _rwkv_review_input(card_id=3, note_id=30)),
    ]

    first = rwkv_scheduler._rwkv_review_scores_for_inputs(inputs, batch_size=1)
    second = rwkv_scheduler._rwkv_review_scores_for_inputs(inputs, batch_size=1)

    assert first == [(2, pytest.approx(0.20)), (3, pytest.approx(0.30))]
    assert second == first
    assert runtime.resident_card_ids == [[2, 3]]


def test_rwkv_current_retrievability_requests_use_resident_state() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []
            self.serialized_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.serialized_card_ids.append(card_ids)
            return [0.20 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    review_input = _rwkv_review_input(card_id=2, note_id=20)
    request = backend._prediction_request(review_input.identity, review_input)

    current = backend.predict_retrievability_requests([request])
    snapshot = backend.predict_retrievability_requests(
        [replace(request, card_state=b"older-state")]
    )

    assert [prediction.retrievability for prediction in current] == [
        pytest.approx(0.20)
    ]
    assert [prediction.retrievability for prediction in snapshot] == [
        pytest.approx(0.40)
    ]
    assert runtime.resident_card_ids == [[2]]
    assert runtime.serialized_card_ids == [[2]]


def test_rwkv_review_scores_upscale_default_retrievability_batch_size() -> None:
    assert rwkv_scheduler._rwkv_retrievability_batch_size(512) == 2048
    assert rwkv_scheduler._rwkv_retrievability_batch_size(8192) == 8192

    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.retrievability_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [0.50 for _ in requests]

    def candidates(count: int) -> list[RwkvReviewCandidate]:
        reviewer = _rwkv_reviewer()
        return [
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(
                    card_id=card_id,
                    note_id=card_id * 10,
                    duration_millis=1000 + card_id,
                ),
            )
            for card_id in range(1, count + 1)
        ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates(600),
        batch_size=512,
    )

    assert len(scores) == 600
    assert runtime.retrievability_card_ids == [list(range(1, 601))]

    runtime.retrievability_card_ids.clear()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates(130),
        batch_size=64,
    )

    assert len(scores) == 130
    assert runtime.retrievability_card_ids == [
        list(range(1, 65)),
        list(range(65, 129)),
        [129, 130],
    ]


def test_rwkv_retrievability_batches_do_not_populate_prediction_cache() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    reviewer = _rwkv_reviewer()
    candidates = [
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
        ),
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=3, note_id=30, duration_millis=3456),
        ),
    ]
    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)

    first = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates,
        batch_size=512,
    )
    second = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates,
        batch_size=512,
    )

    assert first == [(2, pytest.approx(0.20)), (3, pytest.approx(0.30))]
    assert second == first
    assert runtime.retrievability_card_ids == [[2, 3], [2, 3]]


def test_rwkv_retrievability_batch_cache_does_not_hide_full_intervals() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.full_card_ids: list[list[int]] = []
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.full_card_ids.append(card_ids)
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * card_id,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=10 + card_id,
                        easy=20 + card_id,
                    ),
                )
                for card_id in card_ids
            ]

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    candidate = RwkvReviewCandidate(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
    )

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [candidate],
        batch_size=512,
    )
    prediction = backend.predict_reviews([candidate])[0]

    assert scores == [(2, pytest.approx(0.20))]
    assert prediction is not None
    assert prediction.interval_overrides.good == 12
    assert runtime.retrievability_card_ids == [[2]]
    assert runtime.full_card_ids == [[2]]


def test_stateful_reviewer_backend_clears_prediction_cache_after_answer() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    reviewed_card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    queried_card = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    before = backend.predict_review(reviewer=reviewer, card=queried_card)
    cached_before = backend.predict_review(reviewer=reviewer, card=queried_card)
    backend.review_answered(reviewer=reviewer, card=reviewed_card, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=queried_card)

    assert before is not None
    assert cached_before is not None
    assert after is not None
    assert before.retrievability == pytest.approx(0.45)
    assert cached_before.retrievability == pytest.approx(0.45)
    assert after.retrievability == pytest.approx(0.55)
    assert runtime.queries == [
        (2, None, None),
        (2, 1, ("deck", 100, 1)),
    ]


def test_stateful_reviewer_backend_reuses_curve_prediction_after_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.full_prediction_batches: list[list[int]] = []

        def predict_many(
            self,
            requests: Sequence[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction | None]:
            self.full_prediction_batches.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                self.review(
                    review_input=request.review_input,
                    card_state=request.card_state,
                    note_state=request.note_state,
                    deck_state=request.deck_state,
                    preset_state=request.preset_state,
                    global_state=request.global_state,
                ).prediction
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=900,
    )
    now = 1_000
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)

    first_states = SchedulingStates()
    first_states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    first = update_reviewer_scheduling_states(first_states, reviewer, card)

    counter.set(1)
    record_reviewer_answer(reviewer, card, ease=3)
    assert record_collection_undo(_undo_result(counter=1, next_counter=2)) == [1]
    now = 1_010

    restored_states = SchedulingStates()
    restored_states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    restored = update_reviewer_scheduling_states(restored_states, reviewer, card)

    assert first.good.normal.review.scheduled_days == 5
    assert restored.good.normal.review.scheduled_days == 5
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    assert runtime.full_prediction_batches == [[1]]


def test_stateful_backend_uses_runtime_bulk_warmup_for_empty_state() -> None:
    class BulkWarmUpRuntime:
        def __init__(self) -> None:
            self.reviews: list[RwkvReviewInput] = []

        def warm_up_reviews(
            self,
            reviews: list[RwkvReviewInput],
            *,
            review_ids: list[int] | None,
            prediction_recorder: Any,
            progress: Any,
        ) -> RwkvBackendCacheSnapshot:
            self.reviews = list(reviews)
            if prediction_recorder is not None and review_ids is not None:
                prediction_recorder(review_ids[0], 0.31)
                prediction_recorder(review_ids[1], 0.42)
            if progress is not None:
                progress(RwkvWarmUpProgress(processed_reviews=2, total_reviews=2))

            return RwkvBackendCacheSnapshot(
                card_states={1: b"card-1", 2: b"card-2"},
                note_states={10: b"note-10", 20: b"note-20"},
                deck_states={100: b"deck-100"},
                preset_states={1000: b"preset-1000"},
                global_state=b"global",
                runtime_state=b"runtime",
            )

        def review(self, **kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up should replace per-review replay")

    first = RwkvReviewInput(
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        is_query=False,
        ease=2,
        duration_millis=1234,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=4,
        ease_factor=2500,
        reps=5,
        lapses=1,
        day_offset=42,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=7,
        current_elapsed_seconds=604800,
    )
    second = RwkvReviewInput(
        identity=RwkvReviewIdentity(card_id=2, note_id=20, deck_id=100, preset_id=1000),
        is_query=False,
        ease=3,
        duration_millis=2345,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=5,
        ease_factor=2400,
        reps=6,
        lapses=1,
        day_offset=43,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=8,
        current_elapsed_seconds=691200,
    )
    runtime = BulkWarmUpRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    recorded: list[tuple[int, float]] = []
    progress_updates: list[RwkvWarmUpProgress] = []

    backend.warm_up(
        [first, second],
        review_ids=[101, 102],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        progress=progress_updates.append,
    )

    snapshot = backend.cache_snapshot()
    assert runtime.reviews == [first, second]
    assert recorded == [(101, 0.31), (102, 0.42)]
    assert snapshot.card_states == {1: b"card-1", 2: b"card-2"}
    assert snapshot.note_states == {10: b"note-10", 20: b"note-20"}
    assert snapshot.deck_states == {100: b"deck-100"}
    assert snapshot.preset_states == {1000: b"preset-1000"}
    assert snapshot.global_state == b"global"
    assert snapshot.runtime_state is None
    assert progress_updates[-1] == RwkvWarmUpProgress(
        processed_reviews=2,
        total_reviews=2,
    )


def test_stateful_backend_keeps_resident_runtime_state_out_of_python() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviews = [
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        _warm_up_review_input(card_id=2, note_id=20, ease=3),
    ]

    backend.warm_up(reviews)

    assert runtime.return_snapshot_flags == [False]
    assert backend._card_states == {}
    assert backend._note_states == {}
    assert backend._deck_states == {}
    assert backend._preset_states == {}
    assert backend._global_state is None
    snapshot = backend.cache_snapshot()
    assert snapshot.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert snapshot.note_states == {10: b"note-10-2", 20: b"note-20-3"}
    assert snapshot.global_state == b"global-2"


def test_stateful_backend_records_final_warmup_checkpoint() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviews = [
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        _warm_up_review_input(card_id=2, note_id=20, ease=3),
    ]
    recorded: list[int] = []

    backend.warm_up(
        reviews,
        snapshot_after_reviews=[1, len(reviews)],
        snapshot_recorder=lambda review_count, _snapshot: recorded.append(review_count),
    )

    assert recorded == [1, 2]


def test_stateful_backend_continues_resident_state_after_cache_restore() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    restored = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1-2"},
        note_states={10: b"note-10-2"},
        deck_states={100: b"deck-100-2"},
        preset_states={1000: b"preset-1000-2"},
        global_state=b"global-1",
        runtime_state=b"runtime",
    )

    backend.restore_cache_snapshot(restored)
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=3)])

    assert runtime.reset_count == 0
    snapshot = backend.cache_snapshot()
    assert snapshot.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert snapshot.global_state == b"global-2"
    assert backend._card_states == {}


def test_stateful_backend_answer_and_undo_restore_resident_runtime_state() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()

    counter.set(1)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    assert backend.cache_snapshot().card_states[1] == b"card-1-3"

    assert backend.answer_undone(1, 2) == 1
    assert backend.cache_snapshot() == before
    assert backend._card_states == {}


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_stateful_backend_keeps_undo_history_across_state_stash(
    tmp_path: Path, spill_to_file: bool
) -> None:
    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _StashingResidentCacheRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    counter.set(1)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    answered = backend.cache_snapshot()

    counter.set(2)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
        ease=4,
    )
    second_answered = backend.cache_snapshot()
    assert backend.answer_undone(2, 3) == 2
    assert backend.cache_snapshot() == answered
    undo_frames = tuple(backend._undo_frames)
    redo_frames = tuple(backend._redo_frames)

    stashed = backend.stash_cache_snapshot(
        cache_dir=tmp_path if spill_to_file else None
    )
    assert backend.has_resident_state() is False
    assert backend.answer_undone(1, 2) is None
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    backend.restore_stashed_cache_snapshot(stashed)

    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == answered
    assert tuple(backend._undo_frames) == undo_frames
    assert tuple(backend._redo_frames) == redo_frames
    assert backend.answer_redone(3, 4) == 2
    assert backend.cache_snapshot() == second_answered
    assert backend.answer_undone(4, 5) == 2
    assert backend.cache_snapshot() == answered
    assert backend.answer_undone(1, 2) == 1
    assert backend.cache_snapshot() == before


def test_stateful_backend_stash_puts_state_back_when_reset_fails() -> None:
    runtime = _FailingResetStashingRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    runtime.fail_resets = True

    with pytest.raises(RuntimeError, match="reset failed"):
        backend.stash_cache_snapshot()

    assert runtime.stashed is None
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before


@pytest.mark.parametrize(
    "fallback", ["no_directory", "unsupported", "write_error", "unlink_error"]
)
def test_stateful_backend_stash_falls_back_to_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fallback: str,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    path = tmp_path / "stash-spill.bin"
    if fallback == "unsupported":
        monkeypatch.setattr(runtime, "supports_warm_up_state_spill", lambda: False)
    elif fallback == "write_error":
        runtime.fail_spills = True
    elif fallback == "unlink_error":
        path.mkdir()

    stashed = backend.stash_cache_snapshot(
        cache_dir=None if fallback == "no_directory" else tmp_path
    )
    assert runtime.spill_path is None
    assert runtime.stash_count == 1
    assert backend.has_resident_state() is False
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    if fallback in ("write_error", "unlink_error"):
        assert "using in-memory stash" in caplog.text


def test_stateful_backend_spill_stash_discards_state_when_restore_fails(
    tmp_path: Path,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    empty = RwkvStatefulReviewerBackend(_ResidentCacheRuntime()).cache_snapshot()
    path = tmp_path / "stash-spill.bin"
    path.write_bytes(b"stale")
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    assert path.read_bytes() == b"resident-state"
    assert runtime.spill_path == path
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    runtime.fail_restores = True

    with pytest.raises(RuntimeError, match="restore failed"):
        backend.restore_stashed_cache_snapshot(stashed)
    assert runtime.stashed is None
    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    assert not path.exists()

    runtime.fail_restores = False
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend._stashed_cache_snapshot is None
    assert not path.exists()


@pytest.mark.parametrize("restore_fails", [False, True])
def test_stateful_backend_spill_stash_restores_state_when_reset_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restore_fails: bool,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    runtime.fail_restores = restore_fails

    def fail_reset() -> None:
        raise RuntimeError("reset failed")

    monkeypatch.setattr(runtime, "reset_warm_up_state", fail_reset)
    with pytest.raises(
        RuntimeError, match="restore failed" if restore_fails else "reset failed"
    ):
        backend.stash_cache_snapshot(cache_dir=tmp_path)
    if restore_fails:
        assert backend._stashed_cache_snapshot is None
        assert backend.has_resident_state() is False
    else:
        assert backend.has_resident_state() is True
        assert backend.cache_snapshot() == before
    assert runtime.stashed is None
    assert not (tmp_path / "stash-spill.bin").exists()


def test_embedded_backend_spill_stash_round_trip(tmp_path: Path) -> None:
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    model = Path(__file__).parents[2] / "aqt/rwkv_inference/sm40v2/weights.f32.bin"
    backend = EmbeddedRwkvReviewerBackend(model_path=model)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    path = tmp_path / "stash-spill.bin"
    assert path.exists()
    assert backend.has_resident_state() is False
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not path.exists()


@pytest.mark.parametrize("spill_failure", ["corrupt", "missing"])
def test_embedded_backend_discards_spill_stash_when_restore_fails(
    tmp_path: Path, spill_failure: str
) -> None:
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    model = Path(__file__).parents[2] / "aqt/rwkv_inference/sm40v2/weights.f32.bin"
    backend = EmbeddedRwkvReviewerBackend(model_path=model)
    empty = backend.cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    path = tmp_path / "stash-spill.bin"
    if spill_failure == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")

    with pytest.raises(Exception):
        backend.restore_stashed_cache_snapshot(stashed)

    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    assert not path.exists()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not path.exists()


@pytest.mark.parametrize("stash_active", [False, True])
@pytest.mark.parametrize("force_rebuild", [False, True])
def test_reviewer_warm_up_deletes_spill_only_without_active_stash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stash_active: bool,
    force_rebuild: bool,
) -> None:
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    rows = [((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_ResidentCacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    backend = RwkvStatefulReviewerBackend(_SpillingResidentCacheRuntime())
    set_reviewer_backend(backend)
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    path = cache_dir / "stash-spill.bin"
    if stash_active:
        backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
        stashed = backend.stash_cache_snapshot(cache_dir=cache_dir)
    else:
        path.write_bytes(b"stale")

    assert rwkv_scheduler._warm_up_reviewer_backend(
        reviewer, force_rebuild=force_rebuild
    )

    assert path.exists() is stash_active
    if stash_active:
        assert path.read_bytes() == b"resident-state"
        backend.restore_stashed_cache_snapshot(stashed)


@pytest.mark.parametrize("discard", ["unavailable", "fails"])
def test_stateful_backend_invalidates_stash_when_discard_is_unavailable_or_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    discard: str,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    empty = backend.cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    stashed = backend.stash_cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    runtime.fail_restores = True

    def fail_discard() -> None:
        raise RuntimeError("discard failed")

    monkeypatch.setattr(
        runtime,
        "discard_stashed_warm_up_state",
        None if discard == "unavailable" else fail_discard,
    )

    with pytest.raises(RuntimeError, match="restore failed"):
        backend.restore_stashed_cache_snapshot(stashed)

    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    if discard == "fails":
        assert "failed to discard RWKV resident state stash" in caplog.text


def test_reviewer_warm_up_logs_spill_delete_error_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    (cache_dir / "stash-spill.bin").mkdir(parents=True)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    assert "failed to delete stale RWKV state spill" in caplog.text


def test_warmup_capable_backend_records_review_retrievability_cache(tmp_path) -> None:
    class Backend:
        def warm_up(
            self,
            reviews: list[RwkvReviewInput],
            *,
            review_ids: list[int] | None = None,
            prediction_recorder: Any = None,
            progress: Any = None,
        ) -> None:
            assert [review.identity.card_id for review in reviews] == [1, 2]
            if prediction_recorder is not None and review_ids is not None:
                prediction_recorder(review_ids[0], 0.21)
                prediction_recorder(review_ids[1], 0.32)
            if progress is not None:
                progress(RwkvWarmUpProgress(processed_reviews=2, total_reviews=2))

    backend = Backend()
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    progress_labels: list[str] = []

    rwkv_scheduler._warm_up_rwkv_reviews(
        reviewer,
        backend,
        backend.warm_up,
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        review_ids=[101, 102],
        progress=lambda label, value, max_value: progress_labels.append(label),
        label="Building RWKV state cache",
    )

    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (101, pytest.approx(0.21), "rwkv_state_cache_build"),
        (102, pytest.approx(0.32), "rwkv_state_cache_build"),
    ]
    assert any(
        label.startswith("Building RWKV state cache: 2/2 reviews")
        for label in progress_labels
    )


def test_state_cache_build_skips_prediction_metadata_without_cache_rows(
    tmp_path,
) -> None:
    class Backend:
        def warm_up(
            self,
            reviews: list[RwkvReviewInput],
            **kwargs: object,
        ) -> None:
            assert len(reviews) == 2
            assert kwargs.get("prediction_recorder") is None

    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    backend = Backend()

    rwkv_scheduler._warm_up_rwkv_reviews(
        reviewer,
        backend,
        backend.warm_up,
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        review_ids=[101, 102],
        progress=None,
        label="Building RWKV state cache",
        record_retrievability_cache=False,
    )


def test_embedded_warmup_batches_prediction_recording() -> None:
    from aqt.rwkv_srs_benchmark import _record_warm_up_predictions

    class Recorder:
        def __call__(self, review_id: int, retrievability: float) -> None:
            pytest.fail("batch-capable recorder should not be called per prediction")

        def record_many(self, rows: list[tuple[int, float]]) -> None:
            self.rows.append(rows)

        def __init__(self) -> None:
            self.rows: list[list[tuple[int, float]]] = []

    recorder = Recorder()
    _record_warm_up_predictions(
        recorder,
        [101, 102, 103, 104],
        1,
        [(0, 0.21), (2, 0.43), (9, 0.99)],
    )

    assert recorder.rows == [[(102, 0.21), (104, 0.43)]]
