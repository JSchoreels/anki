# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Simulate review workloads and compare scheduling policies."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

from anki import collection_pb2, scheduler_pb2
from anki.consts import CARD_TYPE_NEW, CARD_TYPE_REV
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    input_batches,
    models,
    prediction_batches,
    review_history,
    runtime_state,
    scheduling_states,
    state_cache,
    temporary_backend,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewInputBatchBuild,
    RwkvWorkloadJob,
    RwkvWorkloadProgress,
    RwkvWorkloadUnavailableError,
    _ReviewerBackendWarmupInvalidated,
)
from aqt.rwkv_recall import _whole_days
from aqt.rwkv_simulation import (
    _apply_rwkv_review_time_model,
    _apply_rwkv_workload_output,
    _rwkv_memorized_from_predictions,
    _rwkv_simulation_answer_input,
    _rwkv_simulation_card,
    _rwkv_simulation_grade,
    _rwkv_simulation_query_input,
    _rwkv_simulation_query_input_for_card,
    _rwkv_simulation_review_sort_key,
    _RwkvSimulationCard,
    _RwkvSimulationPoint,
    _RwkvSimulatorReviewModel,
    _RwkvWorkloadScheduling,
    _scale_rwkv_workload_response,
    _valid_retrievability_or_default,
    review_model_from_rows,
)
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvWorkloadProgressCallback,
)


def simulate_rwkv_workload_bytes(
    data: bytes,
    *,
    cancel_event: threading.Event | None = None,
) -> bytes:
    request = scheduler_pb2.SimulateFsrsReviewRequest()
    request.ParseFromString(data)
    response = (
        compare_rwkv_and_fsrs_workload(request, cancel_event=cancel_event)
        if request.HasField("rwkv_comparison")
        else simulate_rwkv_workload(request, cancel_event=cancel_event)
    )
    return response.SerializeToString()


def start_rwkv_workload_bytes(data: bytes) -> bytes:
    cancel_rwkv_workload()
    _require_rwkv_workload_curve()
    job = RwkvWorkloadJob(cancel_event=threading.Event())
    with runtime_state._rwkv_workload_job_lock:
        runtime_state._rwkv_workload_job = job
    _set_rwkv_workload_progress(0, 0)

    def run() -> None:
        try:
            job.result = simulate_rwkv_workload_bytes(
                bytes(data),
                cancel_event=job.cancel_event,
            )
        except Exception as exc:
            job.error = str(exc)
        finally:
            job.done = True

    threading.Thread(
        target=run,
        name="rwkv-workload-simulation",
        daemon=True,
    ).start()
    return b""


def rwkv_workload_result_bytes() -> bytes | None:
    with runtime_state._rwkv_workload_job_lock:
        job = runtime_state._rwkv_workload_job
    if job is None:
        raise ValueError("RWKV workload simulation has not been started")
    if not job.done:
        return None
    if job.error is not None:
        raise ValueError(job.error)
    return job.result or b""


def cancel_rwkv_workload() -> None:
    with runtime_state._rwkv_workload_job_lock:
        job = runtime_state._rwkv_workload_job
    if job is not None and not job.done:
        job.cancel_event.set()


def rwkv_workload_progress_bytes() -> bytes:
    with runtime_state._rwkv_workload_progress_lock:
        progress = runtime_state._rwkv_workload_progress
    return collection_pb2.ComputeRetentionProgress(
        current=max(0, int(progress.current)),
        total=max(0, int(progress.total)),
    ).SerializeToString()


def _set_rwkv_workload_progress(current: int, total: int) -> None:
    with runtime_state._rwkv_workload_progress_lock:
        runtime_state._rwkv_workload_progress = RwkvWorkloadProgress(
            current=max(0, int(current)),
            total=max(0, int(total)),
        )


def _check_rwkv_workload_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("RWKV workload simulation interrupted")


def _rwkv_workload_progress_total(min_dr: int, max_dr: int) -> int:
    return _rwkv_workload_progress_total_for_step(min_dr, max_dr, 1)


def _rwkv_workload_progress_total_for_step(
    min_dr: int,
    max_dr: int,
    target_dr_step: int,
) -> int:
    target_drs = _rwkv_workload_target_drs(min_dr, max_dr, target_dr_step)
    return len(target_drs) + 1 if target_drs else 0


def _rwkv_workload_target_drs(
    min_dr: int,
    max_dr: int,
    target_dr_step: int,
) -> list[int]:
    if min_dr > max_dr:
        return []
    step = max(1, int(target_dr_step))
    values = list(range(min_dr, max_dr + 1, step))
    if values[-1] != max_dr:
        values.append(max_dr)
    return values


def _rwkv_workload_target_dr_step(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
) -> int:
    return max(1, int(request.rwkv_workload_target_step or 1))


def _rwkv_workload_state_update_interval(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
) -> int:
    return max(1, int(request.rwkv_workload_state_update_interval or 1))


def _rwkv_sampled_review_limit(review_limit: int, input_scale: float) -> int:
    if review_limit <= 0:
        return 0
    if input_scale <= 1.0:
        return review_limit
    return max(1, int(round(review_limit / input_scale)))


def _rwkv_workload_review_count_cap(
    review_limit: int,
    additional_new_limit: int,
    days_to_simulate: int,
) -> int:
    return min(
        2**32 - 1,
        (max(0, int(review_limit)) + max(0, int(additional_new_limit)))
        * max(0, int(days_to_simulate)),
    )


def _sample_rwkv_simulation_inputs(
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    sample_limit: int,
) -> list[tuple[int, RwkvReviewInput, int]]:
    if sample_limit <= 0 or len(inputs) <= sample_limit:
        return list(inputs)

    sorted_inputs = sorted(inputs, key=lambda item: item[0])
    total = len(sorted_inputs)
    if sample_limit == 1:
        return [sorted_inputs[total // 2]]
    return [
        sorted_inputs[round(index * (total - 1) / (sample_limit - 1))]
        for index in range(sample_limit)
    ]


def _rwkv_comparison_background(
    reviewer: object,
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
) -> list[tuple[RwkvReviewInput, int, int, int, int]]:
    """Repeat the last 365 complete days, excluding simulated cards.

    The replay begins from the resident state, so the first elapsed time for
    each background card is measured from its latest real answer, not from the
    old answer that preceded the pattern being replayed.
    """
    timing = common._timing_today(reviewer)
    today = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(today, int) or not isinstance(next_day_at, int):
        raise ValueError("Unable to determine the comparison's starting day")
    history = review_history._historical_rwkv_review_inputs(reviewer)
    sampled = {card_id for card_id, _, _ in inputs}
    latest: dict[int, tuple[int, int, RwkvReviewIdentity]] = {}
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        if review.day_offset is not None:
            latest[review.identity.card_id] = (
                review.day_offset - today,
                review_id // 1000,
                review.identity,
            )
    start = today - 365
    day_start_seconds = next_day_at - 86_400
    background: list[tuple[RwkvReviewInput, int, int, int, int]] = []
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        day = review.day_offset
        if (
            review.identity.card_id in sampled
            or day is None
            or day < start
            or day >= today
        ):
            continue
        last_day, last_seconds, identity = latest[review.identity.card_id]
        background.append(
            (
                replace(review, identity=identity, day_offset=today),
                day - start,
                (review_id // 1000 - day_start_seconds) % 86_400,
                last_day,
                last_seconds - day_start_seconds,
            )
        )
    return background


def compare_rwkv_and_fsrs_workload(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
    mw: object | None = None,
    cancel_event: threading.Event | None = None,
) -> scheduler_pb2.RwkvComparisonResponse:
    """Compare both schedulers against the same simulated learner and cards."""
    if mw is None:
        import aqt

        mw = aqt.mw
    reviewer = SimpleNamespace(mw=mw)
    if (
        not models.configure_reviewer_backend_from_environment()
        or runtime_state._reviewer_backend is None
    ):
        raise ValueError("RWKV backend is not available")
    _require_rwkv_workload_curve()
    if not backend_access._reviewer_backend_warmed_up(
        reviewer
    ) and not state_cache.load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    backend = runtime_state._reviewer_backend
    compare = getattr(backend, "compare_workloads", None)
    restore = getattr(backend, "restore_cache_snapshot", None)
    supports = getattr(backend, "supports_resident_workload_simulation", None)
    if (
        not callable(compare)
        or not callable(restore)
        or not callable(supports)
        or not supports()
    ):
        raise ValueError("RWKV backend does not support shared-learner comparisons")

    input_build = input_batches._rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=request.search,
        include_suspended_review=False,
        include_new_cards=request.new_limit > 0,
        include_comparison_data=True,
    )
    if input_build is None:
        raise ValueError("Unable to load comparison inputs for the requested search")
    all_inputs = _rwkv_simulation_inputs(input_build)
    inputs = _sample_rwkv_simulation_inputs(
        all_inputs, max(0, int(request.rwkv_workload_sample_limit))
    )
    response = scheduler_pb2.RwkvComparisonResponse(
        total_cards=len(all_inputs), sampled_cards=len(inputs)
    )
    comparisons = [(request, response)]
    if request.rwkv_comparison.compare_both_learners:
        other_request = scheduler_pb2.SimulateFsrsReviewRequest()
        other_request.CopyFrom(request)
        other_request.rwkv_comparison.learner = (
            scheduler_pb2.RwkvComparisonOptions.FSRS
            if request.rwkv_comparison.learner
            == scheduler_pb2.RwkvComparisonOptions.RWKV
            else scheduler_pb2.RwkvComparisonOptions.RWKV
        )
        other_request.rwkv_comparison.compare_both_learners = False
        other_response = response.other_learner
        other_response.total_cards = len(all_inputs)
        other_response.sampled_cards = len(inputs)
        comparisons.append((other_request, other_response))
    if not inputs:
        for _, result in comparisons:
            result.fsrs.SetInParent()
            result.rwkv.SetInParent()
            result.fsrs_scored_by_fsrs.SetInParent()
            result.rwkv_scored_by_fsrs.SetInParent()
            result.fsrs_scored_by_rwkv.SetInParent()
            result.rwkv_scored_by_rwkv.SetInParent()
        return response
    input_scale = len(all_inputs) / len(inputs)
    review_model = _rwkv_simulator_review_model(reviewer)
    repetitions = max(1, int(request.rwkv_comparison.repetitions))
    if repetitions > 100:
        raise ValueError("Comparison repetitions must be between 1 and 100")
    target_count = len(
        _rwkv_workload_target_drs(
            constants._RWKV_WORKLOAD_MIN_DR,
            constants._RWKV_WORKLOAD_MAX_DR,
            _rwkv_workload_target_dr_step(request),
        )
    )
    progress_per_learner = 1 + target_count * repetitions * 2
    progress_total = progress_per_learner * len(comparisons)
    _set_rwkv_workload_progress(0, progress_total)
    try:
        _check_rwkv_workload_cancel(cancel_event)
        with temporary_backend._temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=_no_rwkv_cache_snapshot,
            restore_cache_snapshot=restore,
            restore_required=lambda: False,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, _ = temporary

            operation.require_current()
            background = _rwkv_comparison_background(reviewer, inputs)
            operation.require_current()
            for index, (learner_request, result) in enumerate(comparisons):

                def report_progress(current: int, _total: int) -> None:
                    _check_rwkv_workload_cancel(cancel_event)
                    operation.require_current()
                    _set_rwkv_workload_progress(
                        index * progress_per_learner + current, progress_total
                    )

                fsrs_by_fsrs, rwkv_by_fsrs, fsrs_by_rwkv, rwkv_by_rwkv, estimated = (
                    compare(
                        inputs=inputs,
                        background=background,
                        request=learner_request,
                        input_scale=input_scale,
                        review_model=review_model,
                        progress=report_progress,
                    )
                )
                operation.require_current()
                _check_rwkv_workload_cancel(cancel_event)
                for target, output in (
                    (result.fsrs_scored_by_fsrs, fsrs_by_fsrs),
                    (result.rwkv_scored_by_fsrs, rwkv_by_fsrs),
                    (result.fsrs_scored_by_rwkv, fsrs_by_rwkv),
                    (result.rwkv_scored_by_rwkv, rwkv_by_rwkv),
                ):
                    _apply_rwkv_workload_output(target, output)
                if (
                    learner_request.rwkv_comparison.learner
                    == scheduler_pb2.RwkvComparisonOptions.RWKV
                ):
                    result.fsrs.CopyFrom(result.fsrs_scored_by_rwkv)
                    result.rwkv.CopyFrom(result.rwkv_scored_by_rwkv)
                else:
                    result.fsrs.CopyFrom(result.fsrs_scored_by_fsrs)
                    result.rwkv.CopyFrom(result.rwkv_scored_by_fsrs)
                result.estimated_fsrs_states = estimated
                result.background_reviews = len(background)
    except _ReviewerBackendWarmupInvalidated as exc:
        raise InterruptedError("RWKV comparison invalidated by state change") from exc
    finally:
        if cancel_event is None or not cancel_event.is_set():
            _set_rwkv_workload_progress(progress_total, progress_total)
    return response


def simulate_rwkv_workload(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
    mw: object | None = None,
    cancel_event: threading.Event | None = None,
) -> scheduler_pb2.SimulateFsrsWorkloadResponse:
    """Simulate a fixed-DR workload using the current desktop RWKV state cache."""

    if mw is None:
        import aqt

        mw = aqt.mw

    reviewer = SimpleNamespace(mw=mw)
    if (
        not models.configure_reviewer_backend_from_environment()
        or runtime_state._reviewer_backend is None
    ):
        raise ValueError("RWKV backend is not available")
    _require_rwkv_workload_curve()
    if not backend_access._reviewer_backend_warmed_up(
        reviewer
    ) and not state_cache.load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    if not prediction_batches._reviewer_backend_accepts_review_inputs():
        raise ValueError("RWKV backend does not support workload simulation")

    input_build = input_batches._rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=request.search,
        include_suspended_review=False,
        include_new_cards=request.new_limit > 0,
        batch_size_override=None,
    )
    if input_build is None:
        raise ValueError("Unable to load RWKV review inputs for the requested search")

    all_simulation_inputs = _rwkv_simulation_inputs(input_build)
    sample_limit = max(0, int(request.rwkv_workload_sample_limit or 0))
    simulation_inputs = _sample_rwkv_simulation_inputs(
        all_simulation_inputs,
        sample_limit,
    )
    input_scale = (
        len(all_simulation_inputs) / len(simulation_inputs)
        if simulation_inputs
        else 1.0
    )
    response = scheduler_pb2.SimulateFsrsWorkloadResponse()
    response.reviewless_end_memorized = 0.0
    response.reviewless_end_weighted_memorized = 0.0
    _set_rwkv_workload_progress(0, 0)
    if not simulation_inputs:
        return response

    backend = runtime_state._reviewer_backend
    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    if not callable(cache_snapshot) or not callable(restore_cache_snapshot):
        raise ValueError("RWKV backend does not support simulator snapshots")
    supports_resident_simulation = getattr(
        backend,
        "supports_resident_workload_simulation",
        None,
    )
    if callable(supports_resident_simulation) and supports_resident_simulation():
        # The embedded runtime simulates from its resident state without
        # changing it, so the operation needs no serialized copy of that state.
        cache_snapshot = _no_rwkv_cache_snapshot

    review_model = _rwkv_simulator_review_model(reviewer)
    _apply_rwkv_review_time_model(response, review_model)
    days_to_simulate = max(0, int(request.days_to_simulate))
    review_limit = max(0, int(request.review_limit))
    new_limit = max(0, int(request.new_limit))
    sampled_review_limit = _rwkv_sampled_review_limit(review_limit, input_scale)
    sampled_new_limit = _rwkv_sampled_review_limit(new_limit, input_scale)
    scheduling = _RwkvWorkloadScheduling(
        review_limit=sampled_review_limit,
        new_limit=sampled_new_limit,
        new_cards_ignore_review_limit=request.new_cards_ignore_review_limit,
        max_interval=max(1, int(request.max_interval)),
        review_order=int(request.review_order),
        suspend_after_lapses=request.suspend_after_lapse_count,
    )
    review_count_cap = _rwkv_workload_review_count_cap(
        review_limit,
        new_limit if request.new_cards_ignore_review_limit else 0,
        days_to_simulate,
    )
    target_dr_step = _rwkv_workload_target_dr_step(request)
    state_update_interval = _rwkv_workload_state_update_interval(request)
    progress_total = _rwkv_workload_progress_total_for_step(
        constants._RWKV_WORKLOAD_MIN_DR,
        constants._RWKV_WORKLOAD_MAX_DR,
        target_dr_step,
    )
    _set_rwkv_workload_progress(0, progress_total)
    restore_required = False

    try:
        _check_rwkv_workload_cancel(cancel_event)
        with temporary_backend._temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
            restore_required=lambda: restore_required,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, original_snapshot = temporary

            def report_progress(current: int, total: int) -> None:
                _check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                _set_rwkv_workload_progress(current, total)

            operation.require_current()
            start = time.monotonic()
            fast_output = _simulate_rwkv_workload_with_embedded_runtime(
                backend=backend,
                simulation_inputs=simulation_inputs,
                snapshot=original_snapshot,
                days_to_simulate=days_to_simulate,
                scheduling=scheduling,
                target_dr_step=target_dr_step,
                state_update_interval=state_update_interval,
                review_model=review_model,
                progress=report_progress,
            )
            operation.require_current()
            if fast_output is not None:
                _check_rwkv_workload_cancel(cancel_event)
                _apply_rwkv_workload_output(response, fast_output)
                _scale_rwkv_workload_response(
                    response,
                    input_scale,
                    review_count_cap=review_count_cap,
                )
                operation.require_current()
                logger.debug(
                    "RWKV workload simulation finished: search=%r inputs=%s days=%s "
                    "sampled_inputs=%s sample_limit=%s input_scale=%.3f dr_step=%s "
                    "review_limit=%s sampled_review_limit=%s "
                    "state_update_interval=%s path=embedded elapsed_ms=%.1f",
                    request.search,
                    len(all_simulation_inputs),
                    days_to_simulate,
                    len(simulation_inputs),
                    sample_limit,
                    input_scale,
                    target_dr_step,
                    review_limit,
                    sampled_review_limit,
                    state_update_interval,
                    (time.monotonic() - start) * 1000,
                )
                return response

            if original_snapshot is None:
                raise ValueError("RWKV resident workload simulation is unavailable")
            restore_required = True
            restore_cache_snapshot(original_snapshot)
            operation.require_current()
            _check_rwkv_workload_cancel(cancel_event)
            reviewless_memorized, reviewless_weighted = _rwkv_simulation_memorized(
                simulation_inputs,
                days_to_simulate,
            )
            operation.require_current()
            response.reviewless_end_memorized = reviewless_memorized
            response.reviewless_end_weighted_memorized = reviewless_weighted
            report_progress(1, progress_total)

            start = time.monotonic()
            for offset, dr in enumerate(
                _rwkv_workload_target_drs(
                    constants._RWKV_WORKLOAD_MIN_DR,
                    constants._RWKV_WORKLOAD_MAX_DR,
                    target_dr_step,
                ),
                start=2,
            ):
                _check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                target_retention = dr / 100.0
                restore_cache_snapshot(original_snapshot)
                operation.require_current()
                point = _simulate_rwkv_workload_for_target(
                    simulation_inputs,
                    target_retention=target_retention,
                    days_to_simulate=days_to_simulate,
                    scheduling=scheduling,
                    state_update_interval=state_update_interval,
                    review_model=review_model,
                )
                operation.require_current()
                response.memorized[dr] = point.memorized
                response.weighted_memorized[dr] = point.weighted_memorized
                response.cost[dr] = point.cost
                response.review_count[dr] = point.review_count
                report_progress(offset, progress_total)

            _check_rwkv_workload_cancel(cancel_event)
            operation.require_current()
            _scale_rwkv_workload_response(
                response,
                input_scale,
                review_count_cap=review_count_cap,
            )
            logger.debug(
                "RWKV workload simulation finished: search=%r inputs=%s days=%s "
                "sampled_inputs=%s sample_limit=%s input_scale=%.3f dr_step=%s "
                "review_limit=%s sampled_review_limit=%s state_update_interval=%s "
                "path=python elapsed_ms=%.1f",
                request.search,
                len(all_simulation_inputs),
                days_to_simulate,
                len(simulation_inputs),
                sample_limit,
                input_scale,
                target_dr_step,
                review_limit,
                sampled_review_limit,
                state_update_interval,
                (time.monotonic() - start) * 1000,
            )
    except _ReviewerBackendWarmupInvalidated as exc:
        raise InterruptedError(
            "RWKV workload simulation invalidated by state change"
        ) from exc
    finally:
        if cancel_event is None or not cancel_event.is_set():
            _set_rwkv_workload_progress(progress_total, progress_total)

    return response


def _rwkv_simulation_inputs(
    input_build: RwkvReviewInputBatchBuild,
) -> list[tuple[int, RwkvReviewInput, int]]:
    inputs: list[tuple[int, RwkvReviewInput, int]] = []
    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        for card_id, review_input in inputs_by_card_id:
            if review_input.card_type not in (CARD_TYPE_NEW, CARD_TYPE_REV):
                continue
            if (
                review_input.card_type == CARD_TYPE_REV
                and review_input.current_elapsed_days is None
            ):
                continue
            inputs.append((card_id, review_input, batch_size))
    return inputs


def _no_rwkv_cache_snapshot() -> None:
    return None


def _simulate_rwkv_workload_with_embedded_runtime(
    *,
    backend: object,
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    snapshot: RwkvBackendCacheSnapshot | None,
    days_to_simulate: int,
    scheduling: _RwkvWorkloadScheduling,
    target_dr_step: int,
    state_update_interval: int,
    review_model: _RwkvSimulatorReviewModel,
    progress: RwkvWorkloadProgressCallback | None,
) -> object | None:
    simulate_workload = getattr(backend, "simulate_workload", None)
    if not callable(simulate_workload):
        return None
    return simulate_workload(
        inputs=simulation_inputs,
        snapshot=snapshot,
        min_dr=constants._RWKV_WORKLOAD_MIN_DR,
        max_dr=constants._RWKV_WORKLOAD_MAX_DR,
        target_dr_step=target_dr_step,
        days_to_simulate=days_to_simulate,
        scheduling=scheduling,
        state_update_interval=state_update_interval,
        review_model=review_model,
        progress=progress,
    )


def _simulate_rwkv_workload_for_target(
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    *,
    target_retention: float,
    days_to_simulate: int,
    scheduling: _RwkvWorkloadScheduling,
    state_update_interval: int,
    review_model: _RwkvSimulatorReviewModel,
) -> _RwkvSimulationPoint:
    predictions = _rwkv_simulation_predictions(
        [
            (
                card_id,
                _rwkv_simulation_query_input(review_input, target_retention, 0),
                batch_size,
            )
            for card_id, review_input, batch_size in simulation_inputs
        ]
    )
    cards = [
        _rwkv_simulation_card(
            review_input,
            prediction,
            target_retention=target_retention,
        )
        for (_, review_input, _), prediction in zip(
            simulation_inputs,
            predictions,
            strict=True,
        )
        if prediction is not None
    ]

    total_cost = 0.0
    review_count = 0
    for day in range(days_to_simulate):
        due_reviews = [
            card
            for card in cards
            if not card.is_new and not card.suspended and card.due_day <= day
        ]
        review_predictions = [
            _rwkv_simulation_prediction_for_card(
                card,
                target_retention=target_retention,
                day=day,
            )
            for card in due_reviews
        ]
        due_reviews = [
            card
            for card, _ in sorted(
                zip(due_reviews, review_predictions, strict=True),
                key=lambda item: _rwkv_simulation_review_sort_key(
                    item[0], item[1], scheduling.review_order, target_retention
                ),
            )
        ]
        due_reviews = (
            due_reviews[: scheduling.review_limit] if scheduling.review_limit else []
        )

        due_new = sorted(
            (
                card
                for card in cards
                if card.is_new and not card.suspended and card.due_day <= day
            ),
            key=lambda card: card.review_input.identity.card_id,
        )[: scheduling.new_limit]
        if not scheduling.new_cards_ignore_review_limit:
            due_new = due_new[: max(0, scheduling.review_limit - len(due_reviews))]
        due_cards = [*due_reviews, *due_new]

        for card in due_cards:
            prediction = _rwkv_simulation_prediction_for_card(
                card,
                target_retention=target_retention,
                day=day,
            )
            if prediction is None:
                card.due_day = day + 1
                continue

            retrievability = _valid_retrievability_or_default(
                prediction.retrievability,
                target_retention,
            )
            ease = _rwkv_simulation_grade(
                review_model.probabilities_for(retrievability),
                card.review_input.identity.card_id,
                day,
                card.reps,
            )
            grade_seconds = review_model.grade_seconds[ease - 1]
            total_cost += grade_seconds
            review_count += 1

            answer_input = _rwkv_simulation_answer_input(
                card,
                target_retention=target_retention,
                day=day,
                ease=ease,
                duration_millis=max(1, round(grade_seconds * 1000)),
            )
            if review_count % state_update_interval == 0:
                _rwkv_simulation_store_answer(answer_input)

            interval = _whole_days(
                scheduling_states._s90_for_ease(prediction.interval_overrides, ease)
            )
            interval = min(scheduling.max_interval, interval or 1)
            card.interval_days = interval
            card.last_review_day = day
            card.due_day = day + interval
            card.reps += 1
            if card.is_new:
                card.is_new = False
                card.review_input = replace(card.review_input, card_type=CARD_TYPE_REV)
            if ease == 1:
                card.lapses += 1
                if (
                    scheduling.suspend_after_lapses is not None
                    and card.lapses >= scheduling.suspend_after_lapses
                ):
                    card.suspended = True

    memorized, weighted_memorized = _rwkv_simulation_memorized_from_cards(
        cards,
        target_retention=target_retention,
        day=days_to_simulate,
    )
    return _RwkvSimulationPoint(
        memorized=memorized,
        weighted_memorized=weighted_memorized,
        cost=total_cost,
        review_count=review_count,
    )


def _rwkv_simulation_memorized(
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    day: int,
) -> tuple[float, float]:
    introduced_inputs = [
        item for item in simulation_inputs if item[1].card_type != CARD_TYPE_NEW
    ]
    predictions = _rwkv_simulation_predictions(
        [
            (card_id, _rwkv_simulation_query_input(review_input, 0.9, day), batch_size)
            for card_id, review_input, batch_size in introduced_inputs
        ]
    )
    return _rwkv_memorized_from_predictions(predictions)


def _rwkv_simulation_memorized_from_cards(
    cards: Sequence[_RwkvSimulationCard],
    *,
    target_retention: float,
    day: int,
) -> tuple[float, float]:
    predictions = [
        _rwkv_simulation_prediction_for_card(
            card,
            target_retention=target_retention,
            day=day,
        )
        for card in cards
        if not card.is_new
    ]
    return _rwkv_memorized_from_predictions(predictions)


def _rwkv_simulation_prediction_for_card(
    card: _RwkvSimulationCard,
    *,
    target_retention: float,
    day: int,
) -> RwkvReviewPrediction | None:
    predictions = _rwkv_simulation_predictions(
        [
            (
                card.review_input.identity.card_id,
                _rwkv_simulation_query_input_for_card(
                    card,
                    target_retention=target_retention,
                    day=day,
                ),
                constants._DEFAULT_RWKV_REVIEW_BATCH_SIZE,
            )
        ]
    )
    return predictions[0] if predictions else None


def _rwkv_simulation_predictions(
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
) -> list[RwkvReviewPrediction | None]:
    predictions: list[RwkvReviewPrediction | None] = [None] * len(inputs)
    indexes_by_batch_size: dict[int, list[int]] = {}
    for index, (_, _, batch_size) in enumerate(inputs):
        indexes_by_batch_size.setdefault(batch_size, []).append(index)

    for batch_size, indexes in indexes_by_batch_size.items():
        batch = [(inputs[index][0], inputs[index][1]) for index in indexes]
        batch_predictions = prediction_batches._rwkv_review_predictions_for_inputs(
            batch,
            batch_size=batch_size,
        )
        if batch_predictions is None:
            continue
        for index, prediction in zip(indexes, batch_predictions, strict=True):
            predictions[index] = prediction

    return predictions


def _rwkv_simulation_store_answer(review_input: RwkvReviewInput) -> None:
    backend = getattr(
        runtime_state._reviewer_backend_prediction_local,
        "backend",
        None,
    )
    review_input_answered = getattr(backend, "review_input_answered", None)
    if not callable(review_input_answered):
        raise ValueError("RWKV backend does not support simulator state updates")
    review_input_answered(review_input)


def _rwkv_simulator_review_model(reviewer: object) -> _RwkvSimulatorReviewModel:
    return review_model_from_rows(_rwkv_simulator_review_model_rows(reviewer))


def _rwkv_simulator_review_model_rows(
    reviewer: object,
) -> list[tuple[object, object, object]]:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return []

    try:
        return cast(
            list[tuple[object, object, object]],
            all_rows(
                f"""
select cache.prediction, r.ease, r.time
from {constants._RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} cache
join revlog r on r.id = cache.revlog_id
where cache.prediction between 0 and 1
  and {review_history._rwkv_historical_answer_sql_condition("r")}
"""
            ),
        )
    except Exception:
        logger.debug("failed to load RWKV simulator review-time samples")
        return []


def rwkv_workload_simulation_available() -> bool:
    """Whether Deck Options can run an RWKV workload simulation."""
    return models._rwkv_runtime_has_curve()


def _require_rwkv_workload_curve() -> None:
    if not models._rwkv_runtime_has_curve():
        from aqt.utils import tr

        raise RwkvWorkloadUnavailableError(tr.deck_config_rwkv_workload_needs_curve())
