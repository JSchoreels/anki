# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from aqt.rwkv import prediction_batches
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvReviewCandidate,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
)
from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

from .reviewers import _rwkv_card, _rwkv_review_input, _rwkv_reviewer
from .runtimes import _SharedReviewRuntime


def _candidate(card_id: int) -> RwkvReviewCandidate:
    return RwkvReviewCandidate(
        reviewer=_rwkv_reviewer(),
        card=_rwkv_card(card_id=card_id, note_id=10 * card_id, duration_millis=1000),
    )


def test_missing_identity_and_cached_none_keep_their_positions() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    first, second = _candidate(1), _candidate(2)
    invalid = RwkvReviewCandidate(reviewer=first.reviewer, card=object())
    _, [(_, request)], _ = backend.cached_review_predictions([first])
    backend.cache_review_input_predictions([(request.review_input, None)])

    candidates = [first, invalid, second, first]
    cached, misses, hits = backend.cached_review_predictions(candidates)
    assert cached == [None] * 4
    assert hits == 2
    assert [index for index, _ in misses] == [2]
    predictions = backend.predict_reviews(candidates)
    assert [p.retrievability if p else None for p in predictions] == [
        None,
        None,
        0.45,
        None,
    ]
    assert [query.identity.card_id for query in runtime.query_inputs] == [2]


def test_scalar_failure_keeps_finished_candidates_but_no_partial_request_batch() -> (
    None
):
    class Runtime(_SharedReviewRuntime):
        def review(self, **kwargs: Any) -> RwkvReviewTransition:
            if kwargs["review_input"].identity.card_id == 2:
                raise RuntimeError("second prediction failed")
            return super().review(**kwargs)

    backend = RwkvStatefulReviewerBackend(Runtime())
    candidates = [_candidate(1), _candidate(2)]
    _, misses, _ = backend.cached_review_predictions(candidates)
    with pytest.raises(RuntimeError, match="second prediction"):
        backend.predict_review_requests([request for _, request in misses])
    assert backend.cached_review_predictions(candidates)[2] == 0

    with pytest.raises(RuntimeError, match="second prediction"):
        backend.predict_reviews(candidates)
    cached, misses, hits = backend.cached_review_predictions(candidates)
    assert hits == 1
    assert cached[0] is not None
    assert [index for index, _ in misses] == [1]


def test_request_results_go_to_the_correct_caches() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            return [0.8] * len(inputs)

    backend = RwkvStatefulReviewerBackend(Runtime())
    review = _rwkv_review_input(card_id=1, note_id=10)
    _, [(index, request)], _ = backend.cached_review_input_predictions([(7, review)])
    assert index == 7
    full = backend.predict_review_requests_uncached([request])[0]
    resident = backend.predict_retrievability_requests_uncached([request])[0]
    assert full is not None and full.retrievability == 0.45
    assert resident == RwkvReviewPrediction(retrievability=0.8)
    assert backend._cached_prediction(review) == (False, None)
    assert backend._cached_curve_prediction(review) == (False, None)

    backend.predict_retrievability_requests([request])
    assert backend._cached_prediction(review) == (True, resident)
    assert backend._cached_curve_prediction(review) == (False, None)
    backend.predict_review_requests([request])
    assert backend._cached_prediction(review) == (True, full)
    assert backend._cached_curve_prediction(review) == (True, full)


def test_short_runtime_batch_never_publishes_partial_results() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_many(
            self, requests: Sequence[RwkvReviewPredictionRequest]
        ) -> list[RwkvReviewPrediction]:
            return [RwkvReviewPrediction(retrievability=0.6)]

    backend = RwkvStatefulReviewerBackend(Runtime())
    candidates = [_candidate(1), _candidate(2)]
    inputs = [(i, _rwkv_review_input(card_id=i, note_id=10 * i)) for i in (1, 2)]
    with pytest.raises(ValueError, match="prediction count mismatch"):
        backend.predict_reviews(candidates)
    for predict in (
        prediction_batches._rwkv_review_scores_for_inputs_with_backend,
        prediction_batches._rwkv_review_predictions_for_inputs_with_backend,
    ):
        with pytest.raises(ValueError, match="prediction count mismatch"):
            predict(inputs, batch_size=2, backend=backend)
    assert backend.cached_review_predictions(candidates)[2] == 0
    assert backend.cached_review_input_predictions(inputs)[2] == 0


@pytest.mark.parametrize("size", [1, 3])
def test_wrong_resident_batch_size_leaves_cache_untouched(size: int) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            return [0.8] * size

    backend = RwkvStatefulReviewerBackend(Runtime())
    inputs = [(i, _rwkv_review_input(card_id=i, note_id=10 * i)) for i in (1, 2)]
    _, misses, _ = backend.cached_review_input_predictions(inputs)
    requests = [request for _, request in misses]
    for predict in (
        backend.predict_retrievability_requests,
        backend.predict_retrievability_requests_uncached,
    ):
        with pytest.raises(
            ValueError, match="resident retrievability prediction count mismatch"
        ):
            predict(requests)
        assert backend.cached_review_input_predictions(inputs)[2] == 0


def test_future_queries_use_the_requested_state_and_filter_invalid_probabilities() -> (
    None
):
    class Process:
        def cache_state(self) -> bytes:
            return b""

        def predict_retrievability_many_after_reviews(
            self, answers: list[tuple], queries: list[tuple], snapshot: tuple
        ) -> list[list[float]]:
            assert snapshot[0] == [(1, b"card")]
            return [[0.35, float("nan")], [2.0, 0.6]]

        def predict_retrievability_many_after_reviews_from_warm_up(
            self, answers: list[tuple], queries: list[tuple]
        ) -> list[list[float]]:
            return [[0.5, 0.2], [0.85, 0.7]]

    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = Process()
    backend = RwkvStatefulReviewerBackend(runtime)
    snapshot = RwkvBackendCacheSnapshot({1: b"card"}, {}, {}, {}, None, None)
    inputs = [(i, _rwkv_review_input(card_id=i, note_id=10 * i)) for i in (1, 2)]
    answers = [replace(inputs[0][1], is_query=False, ease=ease) for ease in (1, 3)]

    assert backend.predict_retrievability_after_reviews(
        answers=answers, inputs_by_card_id=inputs, snapshot=snapshot
    ) == [[(1, 0.35)], [(2, 0.6)]]
    assert backend.predict_retrievability_after_reviews_from_warm_up(
        answers=answers, inputs_by_card_id=inputs
    ) == [[(1, 0.5), (2, 0.2)], [(1, 0.85), (2, 0.7)]]
