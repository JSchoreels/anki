# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Format card details and expose current reviewer predictions."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, cast

from anki import scheduler_pb2
from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    constants,
    graph_inputs,
    models,
    prediction_batches,
    presets,
    queue_publish,
    runtime_state,
    scheduling_states,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import _ReviewerBackendPredictionStateToken
from aqt.rwkv_answer_time import (
    ANSWER_TIME_FEATURES,
    RwkvAnswerTimePrediction,
    answer_time_card_info_rows,
    answer_time_recall_curve,
)
from aqt.rwkv_history_rows import review_input_from_row
from aqt.rwkv_recall import _has_interval_overrides, _valid_probability
from aqt.rwkv_types import (
    RwkvButtonProbabilities,
    RwkvIntervalOverride,
    RwkvReviewCandidate,
    RwkvReviewerBackend,
    RwkvReviewerDiagnostics,
    RwkvReviewerPrediction,
    RwkvReviewInput,
)


def current_reviewer_retrievability(
    reviewer: object,
    card: object,
) -> float | None:
    prediction = scheduling_states._current_reviewer_prediction(reviewer, card)
    return prediction.retrievability if prediction else None


def current_reviewer_diagnostics(
    reviewer: object,
    card: object,
    *,
    fallback_source: str,
) -> RwkvReviewerDiagnostics | None:
    prediction = scheduling_states._current_reviewer_prediction(reviewer, card)
    if prediction is None:
        return None

    prediction = replace(
        prediction,
        review_enabled=settings.rwkv_review_active(reviewer, card),
    )
    return RwkvReviewerDiagnostics(
        retrievability=prediction.retrievability,
        retrievability_source=_retrievability_source(prediction, fallback_source),
        button_probabilities=prediction.button_probabilities,
        s90_overrides=prediction.s90_overrides,
    )


def has_reviewer_backend() -> bool:
    return models.configure_reviewer_backend_from_environment()


@dataclass(frozen=True)
class RwkvCardInfo:
    rows: list[tuple[str, str]]
    answer_time_recall: list[tuple[int, float, float, float]] = field(
        default_factory=list
    )


def rwkv_card_info_rows(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> list[tuple[str, str]]:
    return rwkv_card_info(
        reviewer=reviewer,
        card=card,
        fallback_source=fallback_source,
        include_after_review=include_after_review,
        request_retry=request_retry,
        wait_for_backend=wait_for_backend,
    ).rows


def rwkv_card_info(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvCardInfo:
    with rwkv_trace.span("card_info", card_id=common._card_id(card)) as trace:
        try:
            trace["gen"] = backend_access._reviewer_backend_state_generation(
                runtime_state._reviewer_backend
            )
        except Exception:
            pass
        return _rwkv_card_info(
            reviewer=reviewer,
            card=card,
            fallback_source=fallback_source,
            include_after_review=include_after_review,
            request_retry=request_retry,
            wait_for_backend=wait_for_backend,
        )


def _rwkv_card_info(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvCardInfo:
    card_id = common._card_id(card)
    if not settings.rwkv_review_active(reviewer, card):
        diagnostics = current_reviewer_diagnostics(
            reviewer,
            card,
            fallback_source=fallback_source,
        )
        if diagnostics is not None:
            if card_id is not None:
                queue_publish._set_rwkv_card_info_score(reviewer, card_id, None)
            return RwkvCardInfo(_card_info_diagnostic_rows(diagnostics))
        if card_id is not None:
            queue_publish._set_rwkv_card_info_score(reviewer, card_id, None)
        return RwkvCardInfo([])

    if runtime_state._reviewer_backend is None:
        models.configure_reviewer_backend_from_environment()
    candidate = _card_info_review_candidate(reviewer, card)
    diagnostics_start = time.perf_counter()
    queried_diagnostics = _queried_card_info_diagnostics(
        reviewer,
        card,
        fallback_source=fallback_source,
        _candidate=candidate,
        request_retry=request_retry,
        wait_for_backend=wait_for_backend,
    )
    rwkv_trace.annotate(diagnostics_ms=rwkv_trace.ms_since(diagnostics_start))
    if queried_diagnostics is None:
        diagnostics = RwkvReviewerDiagnostics(
            retrievability=None,
            retrievability_source=_unavailable_retrievability_source(fallback_source),
        )
        if card_id is not None:
            queue_publish._set_rwkv_card_info_score(reviewer, card_id, None)
    else:
        diagnostics = queried_diagnostics

    diagnostics = _with_card_info_prediction_details(diagnostics)

    rows = _card_info_diagnostic_rows(diagnostics)
    answer_time = None
    if queried_diagnostics is not None and diagnostics.retrievability is not None:
        answer_time_start = time.perf_counter()
        answer_time = _rwkv_card_info_answer_time_prediction(
            reviewer,
            card,
            candidate=candidate,
            wait_for_backend=wait_for_backend,
        )
        rwkv_trace.annotate(answer_time_ms=rwkv_trace.ms_since(answer_time_start))
        rows.extend(answer_time_card_info_rows(answer_time))
    if (
        settings.rwkv_review_enabled(reviewer, card)
        and models._rwkv_runtime_has_curve()
    ):
        rows.extend(
            _rwkv_card_info_next_s90_rows(
                states=common._scheduling_states(candidate.reviewer),
                rwkv_s90_overrides=diagnostics.s90_overrides,
            )
        )
    if include_after_review and settings.rwkv_review_active(reviewer, card):
        after_review_start = time.perf_counter()
        rows.extend(
            rwkv_card_info_after_review_rows(
                reviewer,
                card,
                _candidate=candidate,
                request_retry=request_retry,
                wait_for_backend=wait_for_backend,
            )
        )
        rwkv_trace.annotate(after_review_ms=rwkv_trace.ms_since(after_review_start))
    return RwkvCardInfo(
        rows,
        answer_time_recall_curve(answer_time, diagnostics.button_probabilities),
    )


def _rwkv_card_info_answer_time_prediction(
    reviewer: object,
    card: object,
    *,
    candidate: RwkvReviewCandidate,
    wait_for_backend: bool,
) -> RwkvAnswerTimePrediction | None:
    """Predicted answer times from the runtime's optional answer-time head
    (an instant-only model alone uses its own head; a pair uses its instant
    model's head when it has one, else its two-head model's); no rows
    without a head or for a new card, and with an older head (format 1) for
    a card last reviewed today. The answer time is front + back: question
    shown -> grade press, capped at the preset's maximum answer seconds."""
    backend = runtime_state._reviewer_backend
    card_id = common._card_id(card)
    has_head = getattr(backend, "has_answer_time_head", None)
    predict = getattr(backend, "predict_answer_time", None)
    if card_id is None or not callable(has_head) or not callable(predict):
        return None
    try:
        if not has_head() or not warmup._prepare_reviewer_backend_for_card_info(
            reviewer
        ):
            return None
        try:
            _refresh_rwkv_answer_time_recalibration(reviewer, backend)
        except Exception:
            logger.debug("RWKV answer-time recalibration not started", exc_info=True)
        features = _rwkv_answer_time_history_features(reviewer, card_id)
        if features is None:
            return None
        state_token = backend_access._capture_reviewer_backend_prediction_state_token(
            reviewer,
            expected_backend=backend,
        )
        if state_token is None:
            return None
        access_start = time.perf_counter()
        with backend_access._try_reviewer_backend_prediction_access(
            expected_state_token=state_token,
            wait_timeout_seconds=(
                constants._RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS
                if wait_for_backend
                else None
            ),
        ) as current_backend:
            rwkv_trace.annotate(access_wait_ms=rwkv_trace.ms_since(access_start))
            if current_backend is not backend:
                return None
            predict_start = time.perf_counter()
            prediction = predict(candidate, features)
            rwkv_trace.annotate(head_predict_ms=rwkv_trace.ms_since(predict_start))
    except Exception:
        logger.debug("RWKV card info answer time unavailable", exc_info=True)
        return None
    return prediction


_rwkv_answer_time_recalibration_lock = threading.Lock()

# (backend, collection) -> the Anki day from which the fit must be redone
# (the next 7-day block, or tomorrow after a short history or a failure);
# None while a fit runs.
_rwkv_answer_time_recalibration_until: dict[tuple[int, int], int | None] = {}


def _refresh_rwkv_answer_time_recalibration(reviewer: object, backend: object) -> None:
    """Start the background fit of the rolling recalibration of the timed
    answer-time probabilities (SM175) when the backend has none for today's
    7-day block. It replays the canonical history on a private copy of the
    model; until it is set, Card Info shows the raw values."""
    from aqt.rwkv_history import history_fingerprint_request

    fit = getattr(backend, "fit_answer_time_recalibration", None)
    collection = common._collection(reviewer)
    build = getattr(
        getattr(collection, "_backend", None), "rwkv_historical_review_inputs", None
    )
    today = getattr(common._timing_today(reviewer), "days_elapsed", None)
    if not callable(fit) or not callable(build) or not isinstance(today, int):
        return
    key = (id(backend), id(collection))
    with _rwkv_answer_time_recalibration_lock:
        if key in _rwkv_answer_time_recalibration_until:
            until = _rwkv_answer_time_recalibration_until[key]
            if until is None or today < until:
                return
        _rwkv_answer_time_recalibration_until[key] = None
    try:
        ignored = frozenset(
            cache_metadata._rwkv_state_cache_ignored_review_ids(
                cache_metadata._read_rwkv_state_cache_metadata(reviewer)
            )
        )
        request = scheduler_pb2.RwkvHistoricalReviewInputsRequest(
            history=history_fingerprint_request(reviewer, ignored)
        )
    except Exception:
        with _rwkv_answer_time_recalibration_lock:
            _rwkv_answer_time_recalibration_until[key] = today + 1
        raise

    def run() -> None:
        until = today + 1
        try:
            history = build(request)
            reviews = [review_input_from_row(row) for row in history.reviews]
            encoded = fit(reviews, today)
            del reviews
            if encoded is not None:
                # The fit holds for its block: refit from the next one.
                until = int(encoded[2])
        except Exception:
            logger.debug("RWKV answer-time recalibration unavailable", exc_info=True)
        finally:
            with _rwkv_answer_time_recalibration_lock:
                _rwkv_answer_time_recalibration_until[key] = until

    threading.Thread(
        target=run, name="rwkv-answer-time-recalibration", daemon=True
    ).start()


def _rwkv_answer_time_history_features(
    reviewer: object,
    card_id: int,
) -> list[float] | None:
    """The answer-time head's 26 history features for one card after the
    collection's whole canonical RWKV history. The backend keeps the history
    cached and updates it incrementally, so no key is checked here."""
    collection = common._collection(reviewer)
    build = getattr(
        getattr(collection, "_backend", None),
        "rwkv_answer_time_history_features",
        None,
    )
    db = getattr(collection, "db", None)
    if not callable(build) or db is None:
        return None
    metadata_start = time.perf_counter()
    ignored = frozenset(
        cache_metadata._rwkv_state_cache_ignored_review_ids(
            cache_metadata._read_rwkv_state_cache_metadata(reviewer)
        )
    )
    rwkv_trace.annotate(metadata_read_ms=rwkv_trace.ms_since(metadata_start))

    from aqt.rwkv_history import history_fingerprint_request

    request_start = time.perf_counter()
    history = history_fingerprint_request(reviewer, ignored)
    rwkv_trace.annotate(history_request_ms=rwkv_trace.ms_since(request_start))
    features_start = time.perf_counter()
    response = build(history=history, card_ids=[card_id])
    rwkv_trace.annotate(features_native_ms=rwkv_trace.ms_since(features_start))
    for row in response.cards:
        if row.card_id == card_id and len(row.features) == ANSWER_TIME_FEATURES:
            return [float(value) for value in row.features]
    return None


def _card_info_diagnostic_rows(
    diagnostics: RwkvReviewerDiagnostics,
) -> list[tuple[str, str]]:
    rows = [
        ("RWKV computed R", _format_retrievability(diagnostics.retrievability)),
    ]
    if diagnostics.button_probabilities is not None:
        rows.append(
            (
                "RWKV : Answer Button Probability",
                _format_button_probabilities(diagnostics.button_probabilities),
            )
        )
    rows.append(("Retrievability source", diagnostics.retrievability_source))
    return rows


def _with_card_info_prediction_details(
    diagnostics: RwkvReviewerDiagnostics,
) -> RwkvReviewerDiagnostics:
    button_probabilities = diagnostics.button_probabilities
    if button_probabilities is not None and diagnostics.retrievability is not None:
        button_probabilities = _rwkv_button_probabilities_with_retrievability(
            button_probabilities,
            diagnostics.retrievability,
        )

    return RwkvReviewerDiagnostics(
        retrievability=diagnostics.retrievability,
        retrievability_source=diagnostics.retrievability_source,
        button_probabilities=button_probabilities,
        s90_overrides=diagnostics.s90_overrides,
    )


def _rwkv_card_info_next_s90_rows(
    *,
    states: SchedulingStates | None,
    rwkv_s90_overrides: RwkvIntervalOverride,
) -> list[tuple[str, str]]:
    rwkv_values = tuple(
        getattr(rwkv_s90_overrides, rating) for rating in constants._RWKV_RATING_FIELDS
    )
    fsrs_values = (
        tuple(
            _s90_for_scheduling_state(getattr(states, rating))
            for rating in constants._RWKV_RATING_FIELDS
        )
        if states is not None
        else (None, None, None, None)
    )
    return [
        ("RWKV Curve Next S90", _format_next_s90_values(rwkv_values)),
        ("FSRS Next S90", _format_next_s90_values(fsrs_values)),
    ]


def _s90_for_scheduling_state(state: SchedulingState) -> float | None:
    state_kind = state.WhichOneof("kind")
    if state_kind == "normal":
        return _s90_for_normal_scheduling_state(state.normal)
    if state_kind == "filtered" and state.filtered.WhichOneof("kind") == "rescheduling":
        return _s90_for_normal_scheduling_state(
            state.filtered.rescheduling.original_state
        )
    return None


def _s90_for_normal_scheduling_state(normal: Any) -> float | None:
    normal_kind = normal.WhichOneof("kind")
    if normal_kind == "learning":
        return _s90_from_memory_state(normal.learning.memory_state)
    if normal_kind == "review":
        return _s90_from_memory_state(normal.review.memory_state)
    if normal_kind == "relearning":
        return _s90_from_memory_state(
            normal.relearning.learning.memory_state
        ) or _s90_from_memory_state(normal.relearning.review.memory_state)
    return None


def _s90_from_memory_state(memory_state: object) -> float | None:
    value = getattr(memory_state, "stability", None)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    ):
        return float(value)
    return None


def _format_next_s90_values(values: Sequence[float | int | None]) -> str:
    return " ".join(
        f"{label}:{_format_s90_days(value)}"
        for label, value in zip(
            ("Again", "Hard", "Good", "Easy"),
            values,
            strict=True,
        )
    )


def _format_s90_days(value: float | int | None) -> str:
    if value is None or not math.isfinite(value) or value <= 0:
        return "Unavailable"
    amount = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{amount}d"


def rwkv_card_info_after_review_row(
    reviewer: object,
    card: object,
) -> tuple[str, str]:
    """Return the immediate post-review row for compatibility with callers."""

    return rwkv_card_info_after_review_rows(reviewer, card)[0]


def rwkv_card_info_after_review_rows(
    reviewer: object,
    card: object,
    *,
    _candidate: RwkvReviewCandidate | None = None,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> list[tuple[str, str]]:
    try:
        backend = runtime_state._reviewer_backend
        if backend is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        candidate = _candidate or _card_info_review_candidate(reviewer, card)
        if not settings.rwkv_review_active(candidate.reviewer, candidate.card):
            return _unavailable_rwkv_card_info_after_review_rows()
        if not warmup._prepare_reviewer_backend_for_card_info(reviewer):
            logger.debug(
                "RWKV card info after-review prediction skipped: warm-up pending"
            )
            if request_retry is not None:
                request_retry()
            return _unavailable_rwkv_card_info_after_review_rows()

        state_token = backend_access._capture_reviewer_backend_prediction_state_token(
            reviewer, expected_backend=backend
        )
        if state_token is None:
            if request_retry is not None:
                request_retry()
            return _unavailable_rwkv_card_info_after_review_rows()

        card_id = common._card_id(candidate.card)
        if card_id is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        identity = scheduling_states.rwkv_review_identity(
            candidate.reviewer, candidate.card
        )
        if identity is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        query_input = scheduling_states.rwkv_review_input(
            reviewer=candidate.reviewer,
            card=candidate.card,
            identity=identity,
            ease=None,
        )
        labeled_eases = (
            ("Again", 1),
            ("Hard", 2),
            ("Good", 3),
            ("Easy", 4),
        )
        answer_inputs = [
            replace(
                query_input,
                is_query=False,
                ease=ease,
                duration_millis=None,
            )
            for _, ease in labeled_eases
        ]
        horizon_inputs = [
            (
                horizon_index,
                replace(
                    query_input,
                    current_elapsed_days=0,
                    current_elapsed_seconds=elapsed_seconds,
                ),
            )
            for horizon_index, (_, elapsed_seconds) in enumerate(
                constants._RWKV_AFTER_REVIEW_HORIZONS
            )
        ]
        score_batches = _rwkv_card_info_after_review_score_batches(
            reviewer=reviewer,
            backend=backend,
            answer_inputs=answer_inputs,
            horizon_inputs=horizon_inputs,
            request_retry=request_retry,
            state_token=state_token,
            wait_for_backend=wait_for_backend,
        )
        if score_batches is None or len(score_batches) != len(labeled_eases):
            return _unavailable_rwkv_card_info_after_review_rows()

        rows: list[tuple[str, str]] = []
        for horizon_index, (row_label, _) in enumerate(
            constants._RWKV_AFTER_REVIEW_HORIZONS
        ):
            values: list[str] = []
            have_prediction = False
            for (rating_label, _), scores in zip(
                labeled_eases,
                score_batches,
                strict=True,
            ):
                score_by_horizon = dict(scores or [])
                retrievability = score_by_horizon.get(horizon_index)
                have_prediction = have_prediction or retrievability is not None
                values.append(
                    f"{rating_label}:{_format_retrievability(retrievability)}"
                )

            rows.append(
                (
                    row_label,
                    " ".join(values)
                    if have_prediction
                    else _unavailable_rwkv_card_info_after_review_value(),
                )
            )

        return rows
    except Exception:
        logger.exception("RWKV card info after-review prediction failed")
        return _unavailable_rwkv_card_info_after_review_rows()


def _rwkv_card_info_after_review_score_batches(
    *,
    reviewer: object,
    backend: RwkvReviewerBackend,
    answer_inputs: Sequence[RwkvReviewInput],
    horizon_inputs: Sequence[tuple[int, RwkvReviewInput]],
    request_retry: Callable[[], None] | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_backend: bool = False,
) -> Sequence[Sequence[tuple[int, float]]] | None:
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=backend,
        expected_state_token=state_token,
        wait_timeout_seconds=(
            constants._RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS
            if wait_for_backend
            else None
        ),
    ) as current_backend:
        if current_backend is None or not backend_access._reviewer_backend_warmed_up(
            reviewer
        ):
            logger.debug(
                "RWKV card info after-review prediction skipped: backend busy "
                "or state changed"
            )
            if request_retry is not None:
                request_retry()
            return None
        predict_from_warm_up = getattr(
            current_backend,
            "predict_retrievability_after_reviews_from_warm_up",
            None,
        )
        state_generation = backend_access._reviewer_backend_state_generation(
            current_backend
        )
        if callable(predict_from_warm_up):
            score_batches = cast(
                Sequence[Sequence[tuple[int, float]]] | None,
                predict_from_warm_up(
                    answers=answer_inputs,
                    inputs_by_card_id=horizon_inputs,
                ),
            )
            if score_batches is not None:
                if not backend_access._reviewer_backend_prediction_access_is_current(
                    current_backend,
                    expected_state_generation=state_generation,
                    expected_state_token=state_token,
                ) or not backend_access._reviewer_backend_warmed_up(reviewer):
                    if request_retry is not None:
                        request_retry()
                    return None
                return score_batches

        cache_snapshot = getattr(current_backend, "cache_snapshot", None)
        predict_after_reviews = getattr(
            current_backend,
            "predict_retrievability_after_reviews",
            None,
        )
        if not callable(cache_snapshot) or not callable(predict_after_reviews):
            return None

        snapshot = cache_snapshot()
        score_batches = cast(
            Sequence[Sequence[tuple[int, float]]] | None,
            predict_after_reviews(
                answers=answer_inputs,
                inputs_by_card_id=horizon_inputs,
                snapshot=snapshot,
            ),
        )
        if not backend_access._reviewer_backend_prediction_access_is_current(
            current_backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ) or not backend_access._reviewer_backend_warmed_up(reviewer):
            if request_retry is not None:
                request_retry()
            return None
        return score_batches


def _unavailable_rwkv_card_info_after_review_value() -> str:
    return "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable"


def _unavailable_rwkv_card_info_after_review_rows() -> list[tuple[str, str]]:
    return [
        (label, _unavailable_rwkv_card_info_after_review_value())
        for label, _ in constants._RWKV_AFTER_REVIEW_HORIZONS
    ]


def _unavailable_rwkv_card_info_after_review_row() -> tuple[str, str]:
    return _unavailable_rwkv_card_info_after_review_rows()[0]


def _queried_card_info_diagnostics(
    reviewer: object,
    card: object,
    *,
    fallback_source: str,
    _candidate: RwkvReviewCandidate | None = None,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvReviewerDiagnostics | None:
    backend = runtime_state._reviewer_backend
    if backend is None:
        return None

    card_id = common._card_id(card)
    if card_id is None:
        return None

    try:
        review_enabled = settings.rwkv_review_active(reviewer, card)
        if review_enabled and not warmup._prepare_reviewer_backend_for_card_info(
            reviewer
        ):
            logger.debug("RWKV card info prediction skipped: warm-up pending")
            if request_retry is not None:
                request_retry()
            return None
        state_token = backend_access._capture_reviewer_backend_prediction_state_token(
            reviewer,
            expected_backend=backend,
        )
        if state_token is None:
            if request_retry is not None:
                request_retry()
            return None
        with backend_access._try_reviewer_backend_prediction_access(
            expected_state_token=state_token,
            wait_timeout_seconds=(
                constants._RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS
                if wait_for_backend
                else None
            ),
        ) as current_backend:
            if current_backend is None:
                if request_retry is not None:
                    request_retry()
                return None
            candidate = _candidate or _card_info_review_candidate(reviewer, card)
            review_enabled = settings.rwkv_review_active(
                candidate.reviewer, candidate.card
            )
            predictions = prediction_batches._predict_review_batch_with_backend(
                [candidate],
                current_backend,
            )
            prediction = predictions[0] if predictions else None
            if prediction is None:
                return None

            scheduling_states._validate_prediction(prediction)
            reviewer_prediction = RwkvReviewerPrediction(
                card_id=card_id,
                retrievability=prediction.retrievability,
                review_enabled=review_enabled,
                interval_override_used=(
                    review_enabled
                    and _has_interval_overrides(prediction.interval_overrides)
                ),
                s90_overrides=prediction.s90_overrides,
                button_probabilities=prediction.button_probabilities,
            )
            diagnostics = RwkvReviewerDiagnostics(
                retrievability=reviewer_prediction.retrievability,
                retrievability_source=_retrievability_source(
                    reviewer_prediction,
                    fallback_source,
                ),
                button_probabilities=reviewer_prediction.button_probabilities,
                s90_overrides=reviewer_prediction.s90_overrides,
            )
            with runtime_state._reviewer_backend_state_lock:
                if not backend_access._reviewer_backend_prediction_access_is_current(
                    current_backend,
                    expected_state_token=state_token,
                ):
                    if request_retry is not None:
                        request_retry()
                    return None
                queue_publish._set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    diagnostics.retrievability,
                    prediction.curve_retrievability,
                    collection_backend=state_token.collection_backend,
                )
            return diagnostics
    except Exception:
        logger.exception("RWKV card info prediction failed")
        return None


def _card_info_review_candidate(reviewer: object, card: object) -> RwkvReviewCandidate:
    states = _scheduling_states_for_card(reviewer, card)
    if states is not None:
        context = SimpleNamespace(
            mw=getattr(reviewer, "mw", None),
            _v3=SimpleNamespace(states=states),
        )
        return RwkvReviewCandidate(reviewer=context, card=card)

    candidate = _shared_card_info_review_candidate(reviewer, card)
    if candidate is not None:
        return candidate

    return RwkvReviewCandidate(reviewer=reviewer, card=card)


def _shared_card_info_review_candidate(
    reviewer: object,
    card: object,
) -> RwkvReviewCandidate | None:
    card_id = common._card_id(card)
    if card_id is None:
        return None

    timing = common._timing_today(reviewer)
    if timing is None:
        return None

    loaded_cards = graph_inputs._rwkv_cards_for_ids(
        reviewer, [card_id], reason="card info"
    )
    if len(loaded_cards) != 1:
        return None

    loaded_card = loaded_cards[0]
    states = graph_inputs._stats_graph_scheduling_states(
        loaded_card,
        timing,
        include_suspended_review=True,
    )
    if states is None:
        return None

    deck_config = settings._deck_config_for_deck_id(
        reviewer, loaded_card.current_deck_id()
    )
    if not isinstance(deck_config, dict):
        return None

    context = graph_inputs._stats_graph_reviewer_context(
        deck_config=deck_config,
        states=states,
        timing=timing,
        resolved_preset_id=presets._resolved_fsrs_preset_ids(reviewer, [card_id]).get(
            card_id
        ),
    )
    return RwkvReviewCandidate(reviewer=context, card=loaded_card)


def _scheduling_states_for_card(
    reviewer: object,
    card: object,
) -> SchedulingStates | None:
    card_id = common._card_id(card)
    if card_id is None:
        return None

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    sched = getattr(col, "sched", None)
    get_scheduling_states = getattr(sched, "get_scheduling_states", None)
    if not callable(get_scheduling_states):
        return None

    try:
        states = get_scheduling_states(card_id)
    except Exception:
        logger.debug("failed to read scheduling states for RWKV card info")
        return None

    return states if isinstance(states, SchedulingStates) else None


def _retrievability_source(
    prediction: RwkvReviewerPrediction,
    fallback_source: str,
) -> str:
    if prediction.review_enabled and _valid_probability(prediction.retrievability):
        return "RWKV"
    if prediction.review_enabled:
        return f"{fallback_source} (RWKV unavailable)"
    return f"{fallback_source} (RWKV disabled)"


def _unavailable_retrievability_source(fallback_source: str) -> str:
    if runtime_state._reviewer_backend is None:
        return f"{fallback_source} (RWKV backend unavailable)"
    return f"{fallback_source} (RWKV unavailable)"


def _format_retrievability(retrievability: float | None) -> str:
    if retrievability is None:
        return "Unavailable"

    return f"{retrievability * 100:.0f}%"


def _format_button_probabilities(probabilities: RwkvButtonProbabilities) -> str:
    return " ".join(
        f"{label}:{_format_retrievability(probability)}"
        for label, probability in zip(
            ("Again", "Hard", "Good", "Easy"),
            probabilities,
            strict=True,
        )
    )


def _rwkv_button_probabilities_with_retrievability(
    probabilities: RwkvButtonProbabilities | None,
    retrievability: float,
) -> RwkvButtonProbabilities | None:
    if probabilities is None or not _valid_probability(retrievability):
        return probabilities

    successful = probabilities[1] + probabilities[2] + probabilities[3]
    if successful <= 0:
        return probabilities

    scale = retrievability / successful
    return (
        1.0 - retrievability,
        probabilities[1] * scale,
        probabilities[2] * scale,
        probabilities[3] * scale,
    )
