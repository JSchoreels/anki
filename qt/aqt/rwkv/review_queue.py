# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Prepare, score and install reviewer queue ordering work."""

from __future__ import annotations

import time
from types import SimpleNamespace

from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    input_batches,
    models,
    prediction_batches,
    queue_context,
    queue_publish,
    queue_scores,
    runtime_state,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewQueueOrderAsyncResult,
    RwkvReviewQueueOrderAsyncWork,
    _ReviewerBackendPredictionBusy,
)
from aqt.rwkv_types import RwkvReviewerBackend


def _prepare_current_deck_review_queue_scores(
    reviewer: object,
    *,
    reason: str,
    allow_historical_rebuild: bool = True,
) -> bool:
    deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        queue_publish._clear_rwkv_review_queue_scores(reviewer)
        return True

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and settings._rwkv_review_instant_order_enabled(deck_config)
    ):
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        return True

    return _prepare_rwkv_review_scores_for_deck(
        reviewer=reviewer,
        deck_id=deck_id,
        deck_config=deck_config,
        reason=reason,
        allow_historical_rebuild=allow_historical_rebuild,
    )


def prepare_current_deck_review_queue_scores(
    mw: object,
    *,
    reason: str = "deck counts",
) -> bool:
    """Prepare transient RWKV review scores before deck counts are queried.

    This path may restore a valid local cache, but historical recovery is
    scheduled separately so an ordinary count query cannot monopolize the
    collection worker for a full replay. Return False if scoring is busy and
    the caller should retry.
    """

    return _prepare_current_deck_review_queue_scores(
        SimpleNamespace(mw=mw),
        reason=reason,
        allow_historical_rebuild=False,
    )


def prepare_reviewer_queue_order(reviewer: object) -> None:
    """Prepare transient RWKV review ordering scores for the current deck."""

    required_generation = _reviewer_queue_order_refresh_required_generation(reviewer)
    settled = _prepare_current_deck_review_queue_scores(reviewer, reason="review queue")
    if settled and required_generation is not None:
        _clear_reviewer_queue_order_refresh_required(
            reviewer,
            through_generation=required_generation,
        )


def reviewer_queue_order_wait_budget() -> backend_access._BackendWaitBudget:
    """Share the existing install timeout across all stages of a background refresh."""
    return backend_access._BackendWaitBudget(
        constants._RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS
    )


def prepare_reviewer_queue_order_async_work(
    reviewer: object,
    *,
    reason: str = "review queue",
    wait_for_backend: bool = False,
    wait_budget: backend_access._BackendWaitBudget | None = None,
) -> RwkvReviewQueueOrderAsyncWork | None:
    """Build immutable RWKV queue scoring work while holding collection access.

    The returned work can be scored on a non-collection worker. Installation must
    still validate the backend state generation before replacing queue scores.
    """

    deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        queue_publish._clear_rwkv_review_queue_scores(reviewer)
        return None

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and settings._rwkv_review_instant_order_enabled(deck_config)
    ):
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None

    return _prepare_rwkv_queue_order_work_for_deck(
        reviewer,
        deck_id,
        deck_config,
        reason=reason,
        exact_order=not settings._rwkv_review_precompute_next_card(deck_config),
        wait_for_backend=wait_for_backend,
        wait_budget=wait_budget,
    )


def _prepare_rwkv_queue_order_work_for_deck(
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    *,
    reason: str,
    exact_order: bool,
    wait_for_backend: bool,
    wait_budget: backend_access._BackendWaitBudget | None = None,
) -> RwkvReviewQueueOrderAsyncWork | None:
    start = time.monotonic()
    rwkv_trace.annotate(deck_id=deck_id, exact_order=exact_order)
    if runtime_state._reviewer_backend is None:
        configure_start = time.monotonic()
        models.configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV async %s backend configure finished: deck_id=%s backend=%s "
            "elapsed_ms=%.1f",
            reason,
            deck_id,
            type(runtime_state._reviewer_backend).__name__
            if runtime_state._reviewer_backend is not None
            else None,
            (time.monotonic() - configure_start) * 1000,
        )
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        backend_assignment_generation = (
            runtime_state._reviewer_backend_assignment_generation
        )
    if backend is None:
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None

    if not callable(getattr(backend, "cached_review_input_predictions", None)):
        logger.debug(
            "RWKV async %s scoring skipped: deck_id=%s input_scoring=False",
            reason,
            deck_id,
        )
        return None

    try:
        warmup_start = time.monotonic()
        warmed_up = warmup._prepare_reviewer_backend_for_review(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        with runtime_state.lifecycle.lock:
            backend_is_current = (
                runtime_state._reviewer_backend is backend
                and runtime_state._reviewer_backend_assignment_generation
                == backend_assignment_generation
            )
        if not warmed_up or not backend_is_current:
            queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s warmed_up=%s "
                "backend_current=%s warmup_elapsed_ms=%.1f",
                reason,
                deck_id,
                warmed_up,
                backend_is_current,
                warmup_elapsed_ms,
            )
            return None

        batch_size = settings._rwkv_review_batch_size(deck_config)
        state_generation = backend_access._reviewer_backend_state_generation(backend)
        context = queue_context._rwkv_review_queue_context(reviewer, deck_id)
        if context is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s queue_context=False",
                reason,
                deck_id,
            )
            return None
        if not exact_order:
            candidate_work = (
                queue_scores._candidate_refreshed_rwkv_review_queue_async_work(
                    reviewer=reviewer,
                    deck_config=deck_config,
                    reason=reason,
                    batch_size=batch_size,
                    state_generation=state_generation,
                    backend_assignment_generation=backend_assignment_generation,
                    context=context,
                    warmup_elapsed_ms=warmup_elapsed_ms,
                    start=start,
                    expected_backend=backend,
                    wait_for_backend=wait_for_backend,
                    wait_budget=wait_budget,
                )
            )
            if candidate_work is not None:
                rwkv_trace.annotate(row_source="candidate_refresh")
                return candidate_work

        input_build = input_batches._rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size_override=batch_size,
            include_new_cards=settings._new_gather_uses_retrievability(deck_config),
            use_cache=not exact_order,
        )
        if input_build is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s deck_input_build=False",
                reason,
                deck_id,
            )
            return None

        return queue_scores._rwkv_review_queue_async_work_from_input_build(
            reviewer=reviewer,
            deck_id=deck_id,
            reason=reason,
            batch_size=batch_size,
            state_generation=state_generation,
            backend_assignment_generation=backend_assignment_generation,
            context=context,
            input_build=input_build,
            warmup_elapsed_ms=warmup_elapsed_ms,
            build_start=start,
            fresh_for_backend_state=True,
            expected_backend=backend,
            wait_for_backend=wait_for_backend,
            wait_budget=wait_budget,
        )
    except _ReviewerBackendPredictionBusy:
        # A full scan cannot resolve a busy backend. Keep the existing scores.
        rwkv_trace.annotate(reject_reason="backend wait expired")
        return None
    except Exception:
        logger.exception("RWKV async %s scoring preparation failed", reason)
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None


def score_reviewer_queue_order_async_work(
    work: RwkvReviewQueueOrderAsyncWork,
    *,
    wait_for_backend: bool = False,
    wait_budget: backend_access._BackendWaitBudget | None = None,
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncResult:
    if not _rwkv_review_queue_async_collection_is_current(work):
        return _aborted_reviewer_queue_order_async_result(work)
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=work.backend,
        expected_backend_assignment_generation=(work.backend_assignment_generation),
        expected_state_generation=work.state_generation,
        expected_resident_state_key=work.resident_state_key,
        expected_resident_state_generation=work.resident_state_generation,
        wait_for_access=wait_for_backend,
        wait_budget=wait_budget,
        raise_on_busy=raise_on_busy,
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s backend busy or stale",
                work.reason,
                work.deck_id,
            )
            return _aborted_reviewer_queue_order_async_result(work)
        result = _score_reviewer_queue_order_async_work_with_backend(work, backend)
        if not backend_access._reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(work.backend_assignment_generation),
            expected_state_generation=work.state_generation,
            expected_resident_state_key=work.resident_state_key,
            expected_resident_state_generation=work.resident_state_generation,
        ) or not _rwkv_review_queue_async_collection_is_current(work):
            return _aborted_reviewer_queue_order_async_result(work)
        return result


def _rwkv_review_queue_async_collection_is_current(
    work: RwkvReviewQueueOrderAsyncWork | RwkvReviewQueueOrderAsyncResult,
) -> bool:
    collection_owner = getattr(work, "collection_owner", None)
    collection = getattr(work, "collection", None)
    collection_backend = getattr(work, "collection_backend", None)
    if collection_owner is None and collection is None and collection_backend is None:
        return True
    return (
        collection_owner is not None
        and getattr(collection_owner, "col", None) is collection
        and getattr(collection, "_backend", None) is collection_backend
    )


def _score_reviewer_queue_order_async_work_with_backend(
    work: RwkvReviewQueueOrderAsyncWork,
    backend: RwkvReviewerBackend,
) -> RwkvReviewQueueOrderAsyncResult:
    def work_is_current() -> bool:
        return backend_access._reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(work.backend_assignment_generation),
            expected_state_generation=work.state_generation,
            expected_resident_state_key=work.resident_state_key,
            expected_resident_state_generation=work.resident_state_generation,
        ) and _rwkv_review_queue_async_collection_is_current(work)

    start = time.monotonic()
    predictions = list(work.predictions)
    requests_by_index = list(work.requests_by_index)
    resident_inputs_by_index = list(work.resident_inputs_by_index)
    if resident_inputs_by_index:
        if (
            backend_access._reviewer_backend_state_generation(backend)
            == work.state_generation
        ):
            resident_predictions = (
                prediction_batches._predict_retrievability_inputs_from_warm_up_uncached(
                    [review_input for _, review_input in resident_inputs_by_index],
                    backend=backend,
                )
            )
            if not work_is_current():
                return _aborted_reviewer_queue_order_async_result(work)
            if len(resident_predictions) != len(resident_inputs_by_index):
                raise ValueError("RWKV resident prediction count mismatch")
            for (index, _), prediction in zip(
                resident_inputs_by_index,
                resident_predictions,
                strict=True,
            ):
                predictions[index] = prediction
        else:
            logger.debug(
                "RWKV async %s resident scoring aborted after state advance: "
                "deck_id=%s state_generation=%s current_generation=%s",
                work.reason,
                work.deck_id,
                work.state_generation,
                backend_access._reviewer_backend_state_generation(backend),
            )

    runtime_batch_size = min(
        prediction_batches._rwkv_retrievability_batch_size(work.batch_size),
        constants._MIN_RWKV_REVIEW_BATCH_SIZE,
    )
    for missing_offset in range(0, len(requests_by_index), runtime_batch_size):
        if (
            backend_access._reviewer_backend_state_generation(backend)
            != work.state_generation
        ):
            logger.debug(
                "RWKV async %s scoring aborted after state advance: deck_id=%s "
                "missing_offset=%s state_generation=%s current_generation=%s",
                work.reason,
                work.deck_id,
                missing_offset,
                work.state_generation,
                backend_access._reviewer_backend_state_generation(backend),
            )
            break

        batch_requests_by_index = requests_by_index[
            missing_offset : missing_offset + runtime_batch_size
        ]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV async review input runtime batch started: deck_id=%s "
            "missing_offset=%s size=%s batch_size=%s configured_batch_size=%s "
            "cache_hits=%s",
            work.deck_id,
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            work.batch_size,
            work.cache_hits,
        )
        batch_predictions = (
            prediction_batches._predict_retrievability_requests_uncached(
                [request for _, request in batch_requests_by_index],
                backend=backend,
            )
        )
        if not work_is_current():
            return _aborted_reviewer_queue_order_async_result(work)
        batch_predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        if len(batch_predictions) != len(batch_requests_by_index):
            raise ValueError("RWKV batch prediction count mismatch")

        for (index, _), prediction in zip(
            batch_requests_by_index,
            batch_predictions,
            strict=True,
        ):
            predictions[index] = prediction
        logger.debug(
            "RWKV async review input runtime batch processed: deck_id=%s "
            "missing_offset=%s size=%s batch_size=%s configured_batch_size=%s "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            work.deck_id,
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            work.batch_size,
            batch_predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    scores = prediction_batches._scores_from_input_predictions(
        work.inputs_by_card_id,
        predictions,
    )
    if work.fresh_for_backend_state and len(scores) != len(work.inputs_by_card_id):
        logger.warning(
            "RWKV %s scores incomplete: deck_id=%s scored=%s expected=%s",
            work.reason,
            work.deck_id,
            len(scores),
            len(work.inputs_by_card_id),
        )
        return _aborted_reviewer_queue_order_async_result(work)
    target_retentions_by_card_id = (
        queue_context._rwkv_review_input_build_target_retentions_by_card_id(
            work.input_build
        )
    )
    if work.existing_scores is not None:
        fresh_scores_by_card_id = dict(scores)
        merged_scores = dict(work.existing_scores)
        for card_id in work.candidate_card_ids:
            if card_id in fresh_scores_by_card_id:
                merged_scores[card_id] = fresh_scores_by_card_id[card_id]
            else:
                merged_scores.pop(card_id, None)
        scores = sorted(merged_scores.items())

        merged_target_retentions = (
            dict(work.existing_target_retentions)
            if work.existing_target_retentions is not None
            else {}
        )
        for card_id in work.candidate_card_ids:
            target_retention = target_retentions_by_card_id.get(card_id)
            if target_retention is not None and card_id in fresh_scores_by_card_id:
                merged_target_retentions[card_id] = target_retention
            else:
                merged_target_retentions.pop(card_id, None)
        target_retentions_by_card_id = merged_target_retentions

    score_elapsed_ms = (time.monotonic() - start) * 1000
    logger.debug(
        "RWKV async %s inputs scored: deck_id=%s searched=%s loaded=%s "
        "with_state=%s enabled=%s inputs=%s scored=%s deck_configs=%s "
        "batch_size=%s cache_hits=%s runtime_requests=%s load_elapsed_ms=%.1f "
        "candidate_elapsed_ms=%.1f prediction_elapsed_ms=%.1f",
        work.reason,
        work.deck_id,
        work.input_build.searched_rows,
        work.input_build.parsed_cards,
        work.input_build.cards_with_state,
        work.input_build.eligible_cards,
        len(work.inputs_by_card_id),
        len(scores),
        work.input_build.deck_configs,
        work.batch_size,
        work.cache_hits,
        len(work.requests_by_index) + len(work.resident_inputs_by_index),
        work.input_build.load_elapsed_ms,
        work.input_build.candidate_elapsed_ms,
        score_elapsed_ms,
    )
    return RwkvReviewQueueOrderAsyncResult(
        context=work.context,
        deck_id=work.deck_id,
        reason=work.reason,
        state_generation=work.state_generation,
        scores=tuple(scores),
        input_build=work.input_build,
        cache_hits=work.cache_hits,
        runtime_requests=len(work.requests_by_index)
        + len(work.resident_inputs_by_index),
        warmup_elapsed_ms=work.warmup_elapsed_ms,
        build_elapsed_ms=work.build_elapsed_ms,
        score_elapsed_ms=score_elapsed_ms,
        prediction_cache_entries=tuple(
            (review_input, prediction)
            for (_, review_input), prediction in zip(
                work.inputs_by_card_id,
                predictions,
                strict=True,
            )
        ),
        target_retentions_by_card_id=target_retentions_by_card_id,
        existing_scores=work.existing_scores,
        existing_target_retentions=work.existing_target_retentions,
        candidate_card_ids=work.candidate_card_ids,
        fresh_for_backend_state=work.fresh_for_backend_state,
        backend=backend,
        backend_assignment_generation=work.backend_assignment_generation,
        collection_owner=work.collection_owner,
        collection=work.collection,
        collection_backend=work.collection_backend,
        resident_state_key=work.resident_state_key,
        resident_state_generation=work.resident_state_generation,
    )


def _aborted_reviewer_queue_order_async_result(
    work: RwkvReviewQueueOrderAsyncWork,
) -> RwkvReviewQueueOrderAsyncResult:
    return RwkvReviewQueueOrderAsyncResult(
        context=work.context,
        deck_id=work.deck_id,
        reason=work.reason,
        state_generation=-1,
        scores=(),
        input_build=work.input_build,
        cache_hits=work.cache_hits,
        runtime_requests=0,
        warmup_elapsed_ms=work.warmup_elapsed_ms,
        build_elapsed_ms=work.build_elapsed_ms,
        score_elapsed_ms=0.0,
        existing_scores=work.existing_scores,
        existing_target_retentions=work.existing_target_retentions,
        candidate_card_ids=work.candidate_card_ids,
        fresh_for_backend_state=work.fresh_for_backend_state,
        backend=work.backend,
        backend_assignment_generation=work.backend_assignment_generation,
        collection_owner=work.collection_owner,
        collection=work.collection,
        collection_backend=work.collection_backend,
        resident_state_key=work.resident_state_key,
        resident_state_generation=work.resident_state_generation,
    )


def install_reviewer_queue_order_async_result(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
    *,
    wait_for_backend: bool = False,
    wait_budget: backend_access._BackendWaitBudget | None = None,
) -> bool:
    if not _rwkv_review_queue_async_collection_is_current(result):
        rwkv_trace.annotate(reject_reason="collection changed")
        return False
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=result.backend,
        expected_backend_assignment_generation=(result.backend_assignment_generation),
        expected_state_generation=result.state_generation,
        expected_resident_state_key=result.resident_state_key,
        expected_resident_state_generation=result.resident_state_generation,
        wait_for_access=wait_for_backend,
        wait_budget=wait_budget,
        wait_timeout_seconds=(
            None
            if wait_for_backend or wait_budget is not None
            else constants._RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS
        ),
    ) as backend:
        if backend is None:
            rwkv_trace.annotate(reject_reason="backend busy or stale")
            return False
        if not _rwkv_review_queue_order_async_result_is_current(
            reviewer,
            result,
        ):
            return False

        if not _cache_reviewer_queue_order_async_result_predictions(result):
            rwkv_trace.annotate(reject_reason="prediction cache install failed")
            return False
        if (
            queue_context._rwkv_review_queue_context(reviewer, result.deck_id)
            != result.context
        ):
            logger.debug(
                "RWKV async %s scores discarded after queue context changed "
                "during cache install: deck_id=%s",
                result.reason,
                result.deck_id,
            )
            rwkv_trace.annotate(reject_reason="queue context changed")
            return False

        def result_is_current() -> bool:
            return (
                backend_access._reviewer_backend_prediction_access_is_current(
                    backend,
                    expected_backend_assignment_generation=(
                        result.backend_assignment_generation
                    ),
                    expected_state_generation=result.state_generation,
                    expected_resident_state_key=result.resident_state_key,
                    expected_resident_state_generation=(
                        result.resident_state_generation
                    ),
                )
                and backend_access._rwkv_review_queue_context_epochs_are_current(
                    result.context
                )
                and _rwkv_review_queue_async_collection_is_current(result)
            )

        set_start = time.monotonic()
        set_trace_start = time.perf_counter()
        if not result_is_current():
            rwkv_trace.annotate(reject_reason="not current before set")
            return False
        if not queue_publish._set_rwkv_review_queue_scores(
            reviewer,
            result.deck_id,
            result.scores,
            target_retentions_by_card_id=result.target_retentions_by_card_id,
            fresh_for_backend_state=result.fresh_for_backend_state,
            collection_backend=result.collection_backend,
            collection=result.collection,
            collection_owner=result.collection_owner,
            score_config_key=(
                queue_context._rwkv_review_queue_score_config_key_from_context(
                    result.context
                )
            ),
            is_current=result_is_current,
        ):
            rwkv_trace.annotate(reject_reason="set scores rejected")
            return False
        rwkv_trace.annotate(set_ms=rwkv_trace.ms_since(set_trace_start))
        _clear_reviewer_queue_order_refresh_required(
            reviewer,
            through_generation=result.context.dynamic_desired_retention_generation,
        )
        logger.debug(
            "installed RWKV async %s scores: deck_id=%s scored=%s "
            "warmup_elapsed_ms=%.1f build_elapsed_ms=%.1f score_elapsed_ms=%.1f "
            "set_elapsed_ms=%.1f total_elapsed_ms=%.1f",
            result.reason,
            result.deck_id,
            len(result.scores),
            result.warmup_elapsed_ms,
            result.build_elapsed_ms,
            result.score_elapsed_ms,
            (time.monotonic() - set_start) * 1000,
            result.build_elapsed_ms + result.score_elapsed_ms,
        )
        return True


def cache_reviewer_queue_order_async_result_predictions(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    if not _rwkv_review_queue_order_async_result_is_current(reviewer, result):
        return False

    return _cache_reviewer_queue_order_async_result_predictions(result)


def _rwkv_review_queue_order_async_result_is_current(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    if not _rwkv_review_queue_async_collection_is_current(result):
        logger.debug(
            "RWKV async %s scores discarded after collection changed: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="collection changed")
        return False
    result_backend = getattr(result, "backend", None)
    if (
        result_backend is not None
        and runtime_state._reviewer_backend is not result_backend
    ):
        logger.debug(
            "RWKV async %s scores discarded after backend changed: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="backend changed")
        return False

    result_backend_assignment_generation = getattr(
        result,
        "backend_assignment_generation",
        None,
    )
    if (
        result_backend_assignment_generation is not None
        and result_backend_assignment_generation
        != runtime_state._reviewer_backend_assignment_generation
    ):
        logger.debug(
            "RWKV async %s scores discarded after backend reset: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="warm-up generation changed")
        return False

    current_context = queue_context._rwkv_review_queue_context(reviewer, result.deck_id)
    if current_context != result.context:
        logger.debug(
            "RWKV async %s scores discarded after queue context changed: "
            "deck_id=%s prepared_context=%s current_context=%s scored=%s",
            result.reason,
            result.deck_id,
            result.context,
            current_context,
            len(result.scores),
        )
        rwkv_trace.annotate(reject_reason="queue context changed")
        return False

    current_generation = backend_access._reviewer_backend_state_generation()
    if current_generation != result.state_generation:
        logger.debug(
            "RWKV async %s scores discarded after state advance: deck_id=%s "
            "state_generation=%s current_generation=%s scored=%s",
            result.reason,
            result.deck_id,
            result.state_generation,
            current_generation,
            len(result.scores),
        )
        rwkv_trace.annotate(
            reject_reason="state generation changed",
            result_generation=result.state_generation,
            current_generation=current_generation,
        )
        return False

    return True


def _cache_reviewer_queue_order_async_result_predictions(
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    result_backend = getattr(result, "backend", None)
    prediction_cache_entries = getattr(result, "prediction_cache_entries", ())
    if result_backend is None and runtime_state._reviewer_backend is None:
        return True
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=result_backend,
        expected_backend_assignment_generation=getattr(
            result,
            "backend_assignment_generation",
            None,
        ),
        expected_state_generation=result.state_generation,
        expected_resident_state_key=getattr(result, "resident_state_key", None),
        expected_resident_state_generation=getattr(
            result,
            "resident_state_generation",
            None,
        ),
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s prediction cache skipped: deck_id=%s "
                "backend busy or stale",
                result.reason,
                result.deck_id,
            )
            return False
        cache_predictions = getattr(
            backend,
            "cache_review_input_predictions",
            None,
        )
        if not callable(cache_predictions) or not prediction_cache_entries:
            return True

        cache_predictions(prediction_cache_entries)
        if not backend_access._reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=getattr(
                result,
                "backend_assignment_generation",
                None,
            ),
            expected_state_generation=result.state_generation,
            expected_resident_state_key=getattr(result, "resident_state_key", None),
            expected_resident_state_generation=getattr(
                result,
                "resident_state_generation",
                None,
            ),
        ):
            return False
        logger.debug(
            "cached RWKV async %s predictions: deck_id=%s entries=%s",
            result.reason,
            result.deck_id,
            len(prediction_cache_entries),
        )
        return True


def reviewer_queue_order_enabled(reviewer: object) -> bool:
    deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        return False

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    return isinstance(
        deck_config, dict
    ) and settings._rwkv_review_instant_order_enabled(deck_config)


def reviewer_queue_order_refresh_required(reviewer: object) -> bool:
    """Return whether invalidation requires a refresh before the next queue fetch."""

    return _reviewer_queue_order_refresh_required_generation(reviewer) is not None


def consume_reviewer_pruned_queue_scores(reviewer: object) -> bool:
    """Return whether the last queue change kept installed scores by pruning."""

    pruned = bool(
        getattr(reviewer, constants._RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False)
    )
    setattr(reviewer, constants._RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False)
    if not pruned or reviewer_queue_order_refresh_required(reviewer):
        return False
    deck_id = common._current_deck_id(reviewer)
    return (
        deck_id is not None
        and queue_scores._rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
        is not None
    )


def _reviewer_queue_order_refresh_required_generation(
    reviewer: object,
) -> int | None:
    generation = getattr(
        reviewer, constants._RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR, None
    )
    return (
        generation
        if isinstance(generation, int) and not isinstance(generation, bool)
        else None
    )


def _clear_reviewer_queue_order_refresh_required(
    reviewer: object,
    *,
    through_generation: int,
) -> None:
    required_generation = _reviewer_queue_order_refresh_required_generation(reviewer)
    if required_generation is None or required_generation <= through_generation:
        setattr(reviewer, constants._RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR, None)


def reviewer_queue_order_refresh_due(reviewer: object) -> bool:
    card = getattr(reviewer, "card", None)
    deck_config = settings._rwkv_review_active_deck_config(reviewer, card)
    if deck_config is None or not settings._rwkv_review_instant_order_enabled(
        deck_config
    ):
        return False

    answered_count = len(queue_context._session_answered_ids(reviewer))
    interval = settings._rwkv_review_refresh_interval(deck_config)
    return answered_count > 0 and answered_count % interval == 0


def reviewer_queue_order_refresh_before_next_card(reviewer: object) -> bool:
    deck_config = settings._deck_config_for_deck_id(
        reviewer, common._current_deck_id(reviewer)
    )
    return isinstance(
        deck_config, dict
    ) and not settings._rwkv_review_precompute_next_card(deck_config)


def reviewer_queue_order_refresh_on_exit_enabled(reviewer: object) -> bool:
    deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        return False

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    return (
        isinstance(deck_config, dict)
        and settings._rwkv_review_instant_order_enabled(deck_config)
        and settings._rwkv_review_refresh_on_exit(deck_config)
    )


def reviewer_queue_order_exit_refresh_needed(reviewer: object) -> bool:
    """Return whether an enabled exit refresh lacks a current queue-score map."""

    if not reviewer_queue_order_refresh_on_exit_enabled(reviewer):
        return False

    deck_id = common._current_deck_id(reviewer)
    return (
        deck_id is not None
        and runtime_state._rwkv_review_queue_score_generations.get(deck_id)
        != backend_access._reviewer_backend_state_generation()
    )


def _prepare_rwkv_review_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    reason: str,
    allow_historical_rebuild: bool,
) -> bool:
    if runtime_state._reviewer_backend is None:
        configure_start = time.monotonic()
        models.configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV %s backend configure finished: deck_id=%s backend=%s elapsed_ms=%.1f",
            reason,
            deck_id,
            type(runtime_state._reviewer_backend).__name__
            if runtime_state._reviewer_backend is not None
            else None,
            (time.monotonic() - configure_start) * 1000,
        )
    if runtime_state._reviewer_backend is None:
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        logger.info(
            "RWKV %s scoring skipped: deck_id=%s reason=backend_unavailable",
            reason,
            deck_id,
        )
        return True

    # The nested prediction helpers reuse this lock. Without holding it
    # throughout the refresh, contention can be mistaken for a valid empty
    # prediction batch and discard installed scores.
    with backend_access._try_reviewer_backend_prediction_access() as backend:
        if backend is None:
            return False
        _refresh_rwkv_review_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            deck_config=deck_config,
            reason=reason,
            allow_historical_rebuild=allow_historical_rebuild,
        )
    return True


def _refresh_rwkv_review_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    reason: str,
    allow_historical_rebuild: bool,
) -> None:
    start = time.monotonic()
    try:
        warmup_start = time.monotonic()
        if allow_historical_rebuild and not warmup.rwkv_state_declined(
            getattr(reviewer, "mw", None)
        ):
            warmed_up = warmup._warm_up_reviewer_backend(reviewer)
        else:
            warmed_up = warmup._prepare_reviewer_backend_for_review(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        if not warmed_up:
            queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
            logger.info(
                "RWKV %s scoring skipped: deck_id=%s reason=state_not_ready warmup_elapsed_ms=%.1f",
                reason,
                deck_id,
                warmup_elapsed_ms,
            )
            return
        deck_scores_start = time.monotonic()
        batch_size = settings._rwkv_review_batch_size(deck_config)
        candidate_scores = (
            queue_scores._candidate_refreshed_rwkv_review_queue_scores_for_deck(
                reviewer=reviewer,
                deck_id=deck_id,
                deck_config=deck_config,
                batch_size=batch_size,
            )
        )
        deck_scores_elapsed_ms = (time.monotonic() - deck_scores_start) * 1000
        if candidate_scores is not None:
            scores, target_retentions_by_card_id, candidates, scored = candidate_scores
            set_start = time.monotonic()
            queue_publish._set_rwkv_review_queue_scores(
                reviewer,
                deck_id,
                scores,
                target_retentions_by_card_id=target_retentions_by_card_id,
                fresh_for_backend_state=False,
            )
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV %s scores from candidate refresh: deck_id=%s "
                "candidates=%s scored=%s retained=%s warmup_elapsed_ms=%.1f "
                "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                reason,
                deck_id,
                candidates,
                scored,
                len(scores),
                warmup_elapsed_ms,
                deck_scores_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return

        deck_scores_start = time.monotonic()
        deck_scores = queue_scores._rwkv_review_queue_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size=batch_size,
            include_new_cards=settings._new_gather_uses_retrievability(deck_config),
        )
        deck_scores_elapsed_ms = (time.monotonic() - deck_scores_start) * 1000
        if deck_scores is not None:
            scores, input_build = deck_scores
            set_start = time.monotonic()
            queue_publish._set_rwkv_review_queue_scores(
                reviewer,
                deck_id,
                scores,
                target_retentions_by_card_id=queue_context._rwkv_review_input_build_target_retentions_by_card_id(
                    input_build
                ),
            )
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV %s scores from backend deck queue: deck_id=%s "
                "candidates=%s scored=%s warmup_elapsed_ms=%.1f "
                "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                reason,
                deck_id,
                input_build.searched_rows,
                len(scores),
                warmup_elapsed_ms,
                deck_scores_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return
        card_ids_start = time.monotonic()
        card_ids = queue_context._review_card_ids_in_deck_tree(reviewer, deck_id)
        card_ids_elapsed_ms = (time.monotonic() - card_ids_start) * 1000
        scores_start = time.monotonic()
        score_result = queue_scores._rwkv_review_queue_score_result(
            reviewer=reviewer,
            card_ids=card_ids,
            batch_size=batch_size,
        )
        scores_elapsed_ms = (time.monotonic() - scores_start) * 1000

        set_start = time.monotonic()
        queue_publish._set_rwkv_review_queue_scores(
            reviewer,
            deck_id,
            score_result.scores,
            target_retentions_by_card_id=score_result.target_retentions_by_card_id,
        )
        set_elapsed_ms = (time.monotonic() - set_start) * 1000
        logger.debug(
            "prepared RWKV %s scores: deck_id=%s candidates=%s scored=%s "
            "warmup_elapsed_ms=%.1f card_ids_elapsed_ms=%.1f "
            "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
            reason,
            deck_id,
            len(card_ids),
            len(score_result.scores),
            warmup_elapsed_ms,
            card_ids_elapsed_ms,
            scores_elapsed_ms,
            set_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.exception("RWKV %s scoring failed", reason)
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
