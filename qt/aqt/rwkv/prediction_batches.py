# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Run batched predictions with backend access and staleness checks."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import TypeVar, cast

from aqt.rwkv import backend_access, common, constants, runtime_state, scheduling_states
from aqt.rwkv.backend_access import _BackendWaitBudget
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    _ReviewerBackendPredictionAborted,
    _ReviewerBackendPredictionStateToken,
)
from aqt.rwkv_types import (
    RwkvCachedReviewPredictions,
    RwkvReviewCandidate,
    RwkvReviewerBackend,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
)

_Result = TypeVar("_Result")
_Card = TypeVar("_Card")


def _with_current_backend(
    operation: Callable[[RwkvReviewerBackend], _Result],
    *,
    label: str,
    state_token: _ReviewerBackendPredictionStateToken | None,
    expected_backend: RwkvReviewerBackend | None = None,
    wait_for_access: bool = False,
    wait_budget: _BackendWaitBudget | None = None,
) -> _Result | None:
    """Check the same backend state before and after the entire prediction."""
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=expected_backend,
        expected_state_token=state_token,
        wait_for_access=wait_for_access,
        wait_budget=wait_budget,
    ) as backend:
        if backend is None:
            logger.debug("RWKV %s skipped: backend busy", label)
            if state_token is not None:
                backend_access._raise_reviewer_backend_prediction_unavailable(
                    state_token
                )
            return None
        generation = backend_access._reviewer_backend_state_generation(backend)
        result = operation(backend)
        if backend_access._reviewer_backend_prediction_access_is_current(
            backend,
            expected_state_generation=generation,
            expected_state_token=state_token,
        ):
            return result
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return None


def _fill_prediction_misses(
    cached: RwkvCachedReviewPredictions,
    *,
    backend: RwkvReviewerBackend,
    batch_size: int,
    label: str,
    full_predictions: bool = False,
) -> int:
    """Fill just the missing positions and return the runtime batch size."""
    predictions, requests_by_index, cache_hits = cached
    if full_predictions:
        predict = _predict_review_requests
        runtime_batch_size = batch_size
        configured = ""
    else:
        predict = _predict_retrievability_requests
        runtime_batch_size = _rwkv_retrievability_batch_size(batch_size)
        configured = f" configured_batch_size={batch_size}"

    for offset in range(0, len(requests_by_index), runtime_batch_size):
        batch = requests_by_index[offset : offset + runtime_batch_size]
        start = time.monotonic()
        logger.debug(
            "RWKV review %s batch started: missing_offset=%s size=%s batch_size=%s%s cache_hits=%s",
            label,
            offset,
            len(batch),
            runtime_batch_size,
            configured,
            cache_hits,
        )
        results = predict([request for _, request in batch], backend=backend)
        predict_elapsed_ms = (time.monotonic() - start) * 1000
        if len(results) != len(batch):
            raise ValueError("RWKV batch prediction count mismatch")
        for (index, _), prediction in zip(batch, results, strict=True):
            predictions[index] = prediction
        logger.debug(
            "RWKV review %s batch processed: missing_offset=%s size=%s batch_size=%s%s "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            label,
            offset,
            len(batch),
            runtime_batch_size,
            configured,
            predict_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
    return runtime_batch_size


def _rwkv_review_scores_for_candidates(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[tuple[int, float]]:
    scores = _with_current_backend(
        lambda backend: _rwkv_review_scores_for_candidates_with_backend(
            candidates, batch_size=batch_size, backend=backend
        ),
        label="candidate scoring",
        state_token=state_token,
    )
    return scores if scores is not None else []


def _rwkv_review_scores_for_candidates_with_backend(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]]:
    start = time.monotonic()
    cached = _cached_review_predictions_for_candidates(candidates, backend=backend)
    if cached is None:
        return _rwkv_review_scores_for_candidates_without_cache_split(
            candidates,
            batch_size=batch_size,
            start=start,
            backend=backend,
        )
    predictions, requests_by_index, cache_hits = cached

    if not requests_by_index:
        scores = _scores_from_review_predictions(candidates, predictions)
        logger.debug(
            "RWKV review prediction candidates scored from cache: candidates=%s "
            "cache_hits=%s scored=%s elapsed_ms=%.1f",
            len(candidates),
            cache_hits,
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    predict_start = time.monotonic()
    runtime_batch_size = _fill_prediction_misses(
        cached,
        backend=backend,
        batch_size=batch_size,
        label="prediction runtime",
    )
    scores = _scores_from_review_predictions(candidates, predictions)
    logger.debug(
        "RWKV review prediction candidates scored: candidates=%s cache_hits=%s "
        "runtime_requests=%s scored=%s batch_size=%s predict_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        len(candidates),
        cache_hits,
        len(requests_by_index),
        len(scores),
        runtime_batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _rwkv_review_scores_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_access: bool = False,
    wait_budget: _BackendWaitBudget | None = None,
) -> list[tuple[int, float]] | None:
    return _with_current_backend(
        lambda backend: _rwkv_review_scores_for_inputs_with_backend(
            inputs_by_card_id, batch_size=batch_size, backend=backend
        ),
        label="input scoring",
        state_token=state_token,
        wait_for_access=wait_for_access,
        wait_budget=wait_budget,
    )


def _indexed_review_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> list[tuple[int, RwkvReviewInput]]:
    return [
        (index, review_input)
        for index, (_, review_input) in enumerate(inputs_by_card_id)
    ]


def _rwkv_review_scores_for_inputs_with_backend(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]] | None:
    start = time.monotonic()
    resident_predictions = _resident_retrievability_predictions_for_inputs(
        inputs_by_card_id,
        backend=backend,
    )
    if resident_predictions is not None:
        scores = _scores_from_input_predictions(
            inputs_by_card_id,
            resident_predictions,
        )
        logger.debug(
            "RWKV review inputs scored from resident state: inputs=%s scored=%s "
            "elapsed_ms=%.1f",
            len(inputs_by_card_id),
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    cached = _cached_review_input_predictions_for_inputs(
        _indexed_review_inputs(inputs_by_card_id),
        backend=backend,
    )
    if cached is None:
        return None

    predictions, requests_by_index, cache_hits = cached
    if not requests_by_index:
        scores = _scores_from_input_predictions(
            inputs_by_card_id,
            predictions,
        )
        logger.debug(
            "RWKV review inputs scored from cache: inputs=%s cache_hits=%s "
            "scored=%s elapsed_ms=%.1f",
            len(inputs_by_card_id),
            cache_hits,
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    predict_start = time.monotonic()
    runtime_batch_size = _fill_prediction_misses(
        cached,
        backend=backend,
        batch_size=batch_size,
        label="input runtime",
    )
    scores = _scores_from_input_predictions(
        inputs_by_card_id,
        predictions,
    )
    logger.debug(
        "RWKV review inputs scored: inputs=%s cache_hits=%s runtime_requests=%s "
        "scored=%s batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(inputs_by_card_id),
        cache_hits,
        len(requests_by_index),
        len(scores),
        runtime_batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _resident_retrievability_predictions_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None] | None:
    if backend is None:
        backend = runtime_state._reviewer_backend
    predict = getattr(
        backend,
        "predict_retrievability_inputs_from_warm_up",
        None,
    )
    if not callable(predict):
        return None
    return cast(
        Sequence[RwkvReviewPrediction | None] | None,
        predict(_indexed_review_inputs(inputs_by_card_id)),
    )


def _cached_retrievability_inputs_from_warm_up(
    inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> (
    tuple[
        list[RwkvReviewPrediction | None],
        list[tuple[int, RwkvReviewInput]],
        int,
    ]
    | None
):
    if backend is None:
        backend = runtime_state._reviewer_backend
    cached = getattr(
        backend,
        "cached_retrievability_inputs_from_warm_up",
        None,
    )
    if not callable(cached):
        return None
    return cast(
        tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewInput]],
            int,
        ]
        | None,
        cached(inputs_by_index),
    )


def _predict_retrievability_inputs_from_warm_up_uncached(
    review_inputs: Sequence[RwkvReviewInput],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = runtime_state._reviewer_backend
    predict = getattr(
        backend,
        "predict_retrievability_inputs_from_warm_up_uncached",
        None,
    )
    if not callable(predict):
        raise ValueError("RWKV resident retrievability prediction is unavailable")
    return cast(Sequence[RwkvReviewPrediction | None], predict(review_inputs))


def _rwkv_review_predictions_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_budget: _BackendWaitBudget | None = None,
) -> list[RwkvReviewPrediction | None] | None:
    return _with_current_backend(
        lambda backend: _rwkv_review_predictions_for_inputs_with_backend(
            inputs_by_card_id, batch_size=batch_size, backend=backend
        ),
        label="input prediction",
        state_token=state_token,
        wait_budget=wait_budget,
    )


def _rwkv_review_predictions_for_inputs_with_backend(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[RwkvReviewPrediction | None] | None:
    start = time.monotonic()
    cached = _cached_review_input_predictions_for_inputs(
        _indexed_review_inputs(inputs_by_card_id),
        backend=backend,
    )
    if cached is None:
        return None

    predictions, requests_by_index, cache_hits = cached
    if not requests_by_index:
        logger.debug(
            "RWKV review inputs predicted from cache: inputs=%s cache_hits=%s "
            "elapsed_ms=%.1f",
            len(inputs_by_card_id),
            cache_hits,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    predict_start = time.monotonic()
    _fill_prediction_misses(
        cached,
        backend=backend,
        batch_size=batch_size,
        label="input full prediction",
        full_predictions=True,
    )
    logger.debug(
        "RWKV review inputs predicted: inputs=%s cache_hits=%s runtime_requests=%s "
        "batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(inputs_by_card_id),
        cache_hits,
        len(requests_by_index),
        batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return predictions


def _cached_review_input_predictions_for_inputs(
    inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> RwkvCachedReviewPredictions | None:
    if backend is None:
        backend = runtime_state._reviewer_backend
    cached_review_input_predictions = getattr(
        backend,
        "cached_review_input_predictions",
        None,
    )
    if not callable(cached_review_input_predictions):
        return None

    return cast(
        RwkvCachedReviewPredictions,
        cached_review_input_predictions(inputs_by_index),
    )


def _reviewer_backend_accepts_review_inputs(
    backend: RwkvReviewerBackend | None = None,
) -> bool:
    if backend is None:
        backend = runtime_state._reviewer_backend
    return callable(
        getattr(
            backend,
            "cached_review_input_predictions",
            None,
        )
    )


def _scores_from_input_predictions(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[tuple[int, float]]:
    return _validated_scores(inputs_by_card_id, predictions, lambda item: item[0])


def _validated_scores(
    cards: Sequence[_Card],
    predictions: Sequence[RwkvReviewPrediction | None],
    card_id: Callable[[_Card], int | None],
) -> list[tuple[int, float]]:
    if len(predictions) != len(cards):
        raise ValueError("RWKV batch prediction count mismatch")
    scores: list[tuple[int, float]] = []
    for card, prediction in zip(cards, predictions, strict=True):
        if prediction is None or prediction.retrievability is None:
            continue
        scheduling_states._validate_prediction(prediction)
        if (cid := card_id(card)) is not None:
            scores.append((cid, prediction.retrievability))
    return scores


def _rwkv_retrievability_batch_size(batch_size: int) -> int:
    if batch_size == constants._DEFAULT_RWKV_REVIEW_BATCH_SIZE:
        return constants._AUTO_RWKV_RETRIEVABILITY_BATCH_SIZE
    return batch_size


def _rwkv_review_scores_for_candidates_without_cache_split(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    start: float,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]]:
    scores: list[tuple[int, float]] = []
    for batch_offset in range(0, len(candidates), batch_size):
        batch = candidates[batch_offset : batch_offset + batch_size]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV review prediction batch started: offset=%s size=%s batch_size=%s",
            batch_offset,
            len(batch),
            batch_size,
        )
        predictions = _predict_review_batch_with_backend(batch, backend)
        predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        scored_before = len(scores)
        scores.extend(_scores_from_review_predictions(batch, predictions))
        logger.debug(
            "RWKV review prediction batch processed: offset=%s size=%s scored=%s "
            "batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            batch_offset,
            len(batch),
            len(scores) - scored_before,
            batch_size,
            predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    logger.debug(
        "RWKV review prediction candidates scored without cache split: "
        "candidates=%s scored=%s batch_size=%s elapsed_ms=%.1f",
        len(candidates),
        len(scores),
        batch_size,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _cached_review_predictions_for_candidates(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> RwkvCachedReviewPredictions | None:
    if backend is None:
        backend = runtime_state._reviewer_backend
    cached_review_predictions = getattr(backend, "cached_review_predictions", None)
    if not callable(cached_review_predictions):
        return None

    return cast(RwkvCachedReviewPredictions, cached_review_predictions(candidates))


def _predict_review_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = runtime_state._reviewer_backend
    predict_review_requests = getattr(backend, "predict_review_requests", None)
    if not callable(predict_review_requests):
        raise ValueError("RWKV backend does not support request batch prediction")

    return cast(
        Sequence[RwkvReviewPrediction | None], predict_review_requests(requests)
    )


def _predict_retrievability_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = runtime_state._reviewer_backend
    predict_retrievability_requests = getattr(
        backend,
        "predict_retrievability_requests",
        None,
    )
    if callable(predict_retrievability_requests):
        return cast(
            Sequence[RwkvReviewPrediction | None],
            predict_retrievability_requests(requests),
        )

    return _predict_review_requests(requests, backend=backend)


def _predict_retrievability_requests_uncached(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = runtime_state._reviewer_backend
    predict_retrievability_requests_uncached = getattr(
        backend,
        "predict_retrievability_requests_uncached",
        None,
    )
    if callable(predict_retrievability_requests_uncached):
        return cast(
            Sequence[RwkvReviewPrediction | None],
            predict_retrievability_requests_uncached(requests),
        )

    return _predict_retrievability_requests(requests, backend=backend)


def _scores_from_review_predictions(
    candidates: Sequence[RwkvReviewCandidate],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[tuple[int, float]]:
    return _validated_scores(
        candidates, predictions, lambda candidate: common._card_id(candidate.card)
    )


def _predict_review_batch(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    backend = (
        state_token.backend
        if state_token is not None
        else runtime_state._reviewer_backend
    )
    if backend is None:
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return [None] * len(candidates)

    predictions = _with_current_backend(
        lambda current: _predict_review_batch_with_backend(candidates, current),
        label="review batch prediction",
        state_token=state_token,
        expected_backend=backend,
    )
    return predictions if predictions is not None else [None] * len(candidates)


def _predict_review_batch_with_backend(
    candidates: Sequence[RwkvReviewCandidate],
    backend: RwkvReviewerBackend,
) -> Sequence[RwkvReviewPrediction | None]:
    predict_reviews = getattr(backend, "predict_reviews", None)
    if callable(predict_reviews):
        start = time.monotonic()
        predictions = predict_reviews(candidates)
        logger.debug(
            "RWKV review batch predicted: size=%s backend=%s path=batch "
            "elapsed_ms=%.1f",
            len(candidates),
            type(backend).__name__,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    start = time.monotonic()
    predictions = [
        backend.predict_review(
            reviewer=candidate.reviewer,
            card=candidate.card,
        )
        for candidate in candidates
    ]
    logger.debug(
        "RWKV review batch predicted: size=%s backend=%s path=per-card elapsed_ms=%.1f",
        len(candidates),
        type(backend).__name__,
        (time.monotonic() - start) * 1000,
    )
    return predictions
