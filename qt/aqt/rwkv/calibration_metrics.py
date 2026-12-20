# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Compare elapsed-time policies and compute calibration metrics."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Container, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, cast

from aqt.rwkv import (
    backend_access,
    calibration,
    common,
    constants,
    models,
    replay,
    review_history,
    runtime_state,
    temporary_backend,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvCalibrationMetricBin,
    RwkvCalibrationMetricPair,
    RwkvFirstReviewElapsedSource,
    _ReviewerBackendWarmupInvalidated,
)
from aqt.rwkv.reviewer_backend import RwkvStatefulReviewerBackend
from aqt.rwkv_backend import _callable_accepts_keyword, _callable_parameters
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import (
    RwkvHistoricalReviewInputs,
    RwkvStateCacheProgressCallback,
    RwkvWarmUpProgress,
)


def compare_rwkv_first_review_elapsed_metrics(
    mw: object,
    *,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> dict[str, object]:
    """Compare RWKV logloss with first-review elapsed time missing vs card creation."""

    models.configure_reviewer_backend_from_environment()
    backend = runtime_state._reviewer_backend
    if backend is None:
        return _rwkv_unavailable_metric_comparison("RWKV backend is not available.")

    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not (
        callable(cache_snapshot)
        and callable(restore_cache_snapshot)
        and callable(reset_cache_snapshot)
        and callable(warm_up)
    ):
        logger.debug(
            "RWKV first-review elapsed comparison skipped: backend does not support snapshots"
        )
        return _rwkv_unavailable_metric_comparison(
            "RWKV backend does not support comparison replay."
        )

    cache_snapshot, restore_cache_snapshot = (
        calibration._rwkv_temporary_replay_snapshot_callables(
            backend,
            cache_snapshot,
            restore_cache_snapshot,
        )
    )
    reviewer = SimpleNamespace(mw=mw)
    start = time.monotonic()
    try:
        with temporary_backend._temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
        ) as temporary:
            if temporary is None:
                return _rwkv_unavailable_metric_comparison(
                    "RWKV backend state is busy."
                )
            operation, _original_snapshot = temporary

            def current_progress(
                label: str,
                value: int | None = None,
                maximum: int | None = None,
            ) -> None:
                operation.require_current()
                common._report_rwkv_state_cache_progress(
                    progress,
                    label,
                    value,
                    maximum,
                )

            current_progress(
                "Loading RWKV review history with missing first-review elapsed time...",
            )
            missing_history = review_history._historical_rwkv_review_inputs(
                reviewer,
                deck_id=deck_id,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.MISSING,
                progress=current_progress,
            )
            operation.require_current()
            missing_predictions = _rwkv_calibration_predictions_for_history(
                backend,
                warm_up,
                reset_cache_snapshot,
                missing_history,
                progress=progress,
                label="Replaying RWKV history with missing first-review elapsed time",
                is_current=operation.is_current,
            )
            current_progress(
                "Loading RWKV review history with creation-based first-review elapsed time...",
            )
            card_creation_history = review_history._historical_rwkv_review_inputs(
                reviewer,
                deck_id=deck_id,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.CARD_CREATION,
                progress=current_progress,
            )
            operation.require_current()
            card_creation_predictions = _rwkv_calibration_predictions_for_history(
                backend,
                warm_up,
                reset_cache_snapshot,
                card_creation_history,
                progress=progress,
                label=(
                    "Replaying RWKV history with creation-based first-review elapsed time"
                ),
                is_current=operation.is_current,
            )
            current_progress(
                "Computing RWKV first-review elapsed comparison metrics...",
            )
            if missing_predictions.keys().isdisjoint(card_creation_predictions):
                return _rwkv_unavailable_metric_comparison(
                    "No reviews have predictions from both elapsed-time policies."
                )
            comparison = {
                "available": True,
                "deckId": deck_id or 0,
                "missing": _rwkv_calibration_metrics_for_history(
                    missing_history,
                    missing_predictions,
                    matched_ids=card_creation_predictions.keys(),
                ),
                "cardCreation": _rwkv_calibration_metrics_for_history(
                    card_creation_history,
                    card_creation_predictions,
                    matched_ids=missing_predictions.keys(),
                ),
            }
            operation.require_current()
            logger.debug(
                "RWKV first-review elapsed comparison finished: deck_id=%s "
                "missing_reviews=%s card_creation_reviews=%s missing_predictions=%s "
                "card_creation_predictions=%s elapsed_ms=%.1f",
                deck_id,
                len(missing_history.reviews),
                len(card_creation_history.reviews),
                len(missing_predictions),
                len(card_creation_predictions),
                (time.monotonic() - start) * 1000,
            )
            return comparison
    except _ReviewerBackendWarmupInvalidated:
        logger.debug("RWKV first-review elapsed comparison invalidated")
        return _rwkv_unavailable_metric_comparison(
            "RWKV backend state changed during comparison."
        )
    except Exception:
        logger.exception("RWKV first-review elapsed comparison failed")
        return _rwkv_unavailable_metric_comparison(
            "RWKV first-review elapsed comparison failed."
        )


def _rwkv_unavailable_metric_comparison(reason: str) -> dict[str, object]:
    return {
        "available": False,
        "reason": reason,
        "baseline": _rwkv_empty_calibration_metrics(),
        "features": {},
        "split": {},
    }


def _rwkv_calibration_predictions_for_history(
    backend: object,
    warm_up: object,
    reset_cache_snapshot: Callable[[], object],
    history: RwkvHistoricalReviewInputs,
    *,
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    is_current: Callable[[], bool] | None = None,
) -> dict[int, float]:
    predictions: dict[int, float] = {}

    def require_current() -> None:
        if is_current is not None:
            backend_access._require_reviewer_backend_warmup_current(is_current)

    def record_prediction(review_id: int, retrievability: float) -> None:
        if review_id > 0 and _valid_probability(retrievability):
            predictions[review_id] = float(retrievability)

    require_current()
    reset_cache_snapshot()
    started_at = time.monotonic()

    def progress_callback(replay_progress: RwkvWarmUpProgress) -> None:
        require_current()
        common._report_rwkv_review_replay_progress(
            progress,
            label=label,
            replay_progress=replay_progress,
            elapsed_seconds=time.monotonic() - started_at,
        )

    if isinstance(backend, RwkvStatefulReviewerBackend):
        backend.warm_up(
            history.reviews,
            review_ids=history.review_ids,
            prediction_recorder=record_prediction,
            progress=progress_callback,
        )
        require_current()
        return predictions

    if not callable(warm_up):
        return predictions

    warm_up_callable = cast(Callable[..., Any], warm_up)
    warm_up_parameters = _callable_parameters(warm_up_callable)
    if not replay._supports_rwkv_warm_up_prediction_recorder(warm_up_parameters):
        return predictions

    kwargs: dict[str, object] = {
        "review_ids": history.review_ids,
        "prediction_recorder": record_prediction,
    }
    if _callable_accepts_keyword(warm_up_parameters, "progress"):
        kwargs["progress"] = progress_callback
    warm_up_callable(history.reviews, **kwargs)
    require_current()
    return predictions


def _rwkv_calibration_metrics_for_history(
    history: RwkvHistoricalReviewInputs,
    predictions_by_review_id: Mapping[int, float],
    *,
    matched_ids: Container[int] | None = None,
) -> dict[str, float | int]:
    prior_long_term_reviews_by_card: dict[int, int] = {}
    prior_lapses_by_card: dict[int, int] = {}
    pairs: list[RwkvCalibrationMetricPair] = []

    for review_id, review_input in zip(
        history.review_ids,
        history.reviews,
        strict=True,
    ):
        prediction = predictions_by_review_id.get(review_id)
        if (
            prediction is None
            or review_input.ease is None
            or (matched_ids is not None and review_id not in matched_ids)
        ):
            continue

        card_id = review_input.identity.card_id
        elapsed_days = review_input.current_elapsed_days
        is_long_term_review = (
            isinstance(elapsed_days, int)
            and not isinstance(elapsed_days, bool)
            and elapsed_days >= 1
        )
        prior_long_term_reviews = prior_long_term_reviews_by_card.get(card_id, 0)
        prior_lapses = prior_lapses_by_card.get(card_id, 0)
        long_term_reviews = prior_long_term_reviews + int(is_long_term_review)

        pairs.append(
            (
                prediction,
                0 if review_input.ease == 1 else 1,
                (
                    _rwkv_calibration_metric_delta_t_bin(
                        elapsed_days if isinstance(elapsed_days, int) else -1
                    ),
                    _rwkv_calibration_metric_count_bin(
                        long_term_reviews + 1.0,
                        1.99,
                        1.89,
                    ),
                    (
                        0
                        if prior_lapses == 0
                        else _rwkv_calibration_metric_count_bin(
                            prior_lapses,
                            1.65,
                            1.73,
                        )
                    ),
                ),
            )
        )

        prior_long_term_reviews_by_card[card_id] = long_term_reviews
        if review_input.ease == 1:
            prior_lapses_by_card[card_id] = prior_lapses + 1

    return _rwkv_calibration_metrics(pairs)


def _rwkv_empty_calibration_metrics() -> dict[str, float | int]:
    return {
        "count": 0,
        "positives": 0,
        "recallRate": 0.0,
        "logLoss": 0.0,
        "brier": 0.0,
        "rmse": 0.0,
        "bins": 0,
        "rmseBins": 0.0,
    }


def _rwkv_calibration_metrics(
    pairs: Sequence[RwkvCalibrationMetricPair],
) -> dict[str, float | int]:
    count = 0
    positives = 0
    log_loss = 0.0
    brier = 0.0
    bin_totals: dict[RwkvCalibrationMetricBin, list[float]] = {}
    for prediction, outcome, recall_bin in pairs:
        prediction = _rwkv_calibration_metric_probability(prediction)
        count += 1
        positives += outcome
        log_loss -= outcome * math.log(prediction) + (1 - outcome) * math.log(
            1 - prediction
        )
        brier += (prediction - outcome) ** 2
        value = bin_totals.setdefault(recall_bin, [0.0, 0.0, 0.0])
        value[0] += prediction
        value[1] += outcome
        value[2] += 1.0

    if count == 0:
        return _rwkv_empty_calibration_metrics()

    return {
        "count": count,
        "positives": positives,
        "recallRate": positives / count,
        "logLoss": log_loss / count,
        "brier": brier / count,
        "rmse": math.sqrt(brier / count),
        "bins": len(bin_totals),
        "rmseBins": _rwkv_calibration_metric_rmse_bins(bin_totals),
    }


def _rwkv_calibration_metric_probability(value: float) -> float:
    return min(
        max(float(value), constants._RWKV_CALIBRATION_METRIC_EPSILON),
        1.0 - constants._RWKV_CALIBRATION_METRIC_EPSILON,
    )


def _rwkv_calibration_metric_rmse_bins(
    bin_totals: Mapping[RwkvCalibrationMetricBin, Sequence[float]],
) -> float:
    weight_sum = sum(value[2] for value in bin_totals.values())
    if weight_sum == 0:
        return 0.0

    squared_error_sum = 0.0
    for predicted_sum, actual_sum, count in bin_totals.values():
        predicted = predicted_sum / count
        actual = actual_sum / count
        squared_error_sum += (predicted - actual) ** 2 * count
    return math.sqrt(squared_error_sum / weight_sum)


def _rwkv_calibration_metric_delta_t_bin(delta_t: int) -> int:
    if delta_t <= 0:
        return 0
    return _rwkv_calibration_metric_count_bin(delta_t, 248.0, 3.62)


def _rwkv_calibration_metric_count_bin(
    value: float,
    multiplier: float,
    base: float,
) -> int:
    if value <= 0:
        return 0
    binned = multiplier * base ** math.floor(math.log(value, base))
    return round(binned) if math.isfinite(binned) and binned >= 0 else 0
