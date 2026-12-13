# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Compute memorised card history with a preemptible replay."""

from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import cast

from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    constants,
    models,
    replay,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvMemorisedCardSeries,
    RwkvMemorisedHistoryJob,
    RwkvMemorisedHistoryResult,
)
from aqt.rwkv_cache_codec import (
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
)
from aqt.rwkv_types import _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH, RwkvReviewInput


@dataclass
class _RwkvMemorisedTimings:
    started_at: float = field(default_factory=time.monotonic)
    last_log_at: float = field(init=False)
    warm_up_elapsed_seconds: float = 0.0
    prediction_elapsed_seconds: float = 0.0
    aggregate_elapsed_seconds: float = 0.0
    checkpoint_elapsed_seconds: float = 0.0
    processed_days: int = 0
    prediction_count: int = 0

    def __post_init__(self) -> None:
        self.last_log_at = self.started_at

    def log(
        self,
        *,
        phase: str,
        current: int,
        total: int,
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        if (
            not force
            and now - self.last_log_at
            < constants._RWKV_MEMORISED_TIMING_LOG_INTERVAL_SECONDS
        ):
            return
        logger.debug(
            "RWKV Memorised history timing: phase=%s days=%s requests=%s "
            "current=%s total=%s warm_up_elapsed_ms=%.1f "
            "prediction_elapsed_ms=%.1f aggregate_elapsed_ms=%.1f "
            "checkpoint_elapsed_ms=%.1f elapsed_ms=%.1f",
            phase,
            self.processed_days,
            self.prediction_count,
            current,
            total,
            self.warm_up_elapsed_seconds * 1000,
            self.prediction_elapsed_seconds * 1000,
            self.aggregate_elapsed_seconds * 1000,
            self.checkpoint_elapsed_seconds * 1000,
            (now - self.started_at) * 1000,
        )
        self.last_log_at = now


class _RwkvMemorisedPreempted(Exception):
    pass


def rwkv_memorised_history_identity(mw: object) -> str:
    """Return the stable producer identity used by the local daily-R cache."""

    reviewer = SimpleNamespace(mw=mw)
    ready_identity = backend_access._rwkv_ready_state_cache_history_identity(
        reviewer,
    )
    warmup_key: tuple[int, int] | None = None
    observed_generation: int | None = None
    if ready_identity is None:
        warmup_key = backend_access._reviewer_backend_warmup_key(reviewer)
        if warmup_key is not None:
            with runtime_state._reviewer_backend_state_lock:
                if backend_access._reviewer_backend_warmup_key(reviewer) == warmup_key:
                    observed_generation = (
                        runtime_state._reviewer_backend_warmup_generations.setdefault(
                            warmup_key,
                            0,
                        )
                    )
                    cached = runtime_state._rwkv_memorised_history_identity_cache.get(
                        warmup_key
                    )
                    if cached is not None:
                        cached_generation, cached_identity = cached
                        if cached_generation == observed_generation:
                            ready_identity = cached_identity
                        else:
                            runtime_state._rwkv_memorised_history_identity_cache.pop(
                                warmup_key,
                                None,
                            )
    if ready_identity is None:
        history = review_history._historical_rwkv_review_inputs(reviewer)
        ready_identity = replay._resident_state_identity(history)
        if warmup_key is not None and observed_generation is not None:
            with runtime_state._reviewer_backend_state_lock:
                if (
                    backend_access._reviewer_backend_warmup_key(reviewer) == warmup_key
                    and runtime_state._reviewer_backend_warmup_generations.get(
                        warmup_key, 0
                    )
                    == observed_generation
                ):
                    runtime_state._rwkv_memorised_history_identity_cache[warmup_key] = (
                        observed_generation,
                        ready_identity,
                    )
    return _rwkv_memorised_history_identity(
        reviewer,
        last_review_id=ready_identity.last_review_id,
        review_count=ready_identity.review_count,
        history_hash=ready_identity.history_hash,
        replay_key=ready_identity.replay_key,
    )


def _rwkv_memorised_history_identity(
    reviewer: object,
    *,
    last_review_id: int,
    review_count: int,
    history_hash: str,
    replay_key: str,
) -> str:
    if not _rwkv_history_hash_is_valid(history_hash) or not replay_key:
        raise ValueError("invalid RWKV Memorised history identity")
    value = {
        "version": 4,
        "collection": cache_metadata._rwkv_collection_cache_key(reviewer),
        "model": cache_metadata._rwkv_model_cache_key(),
        "dynamicPresetReplay": settings._rwkv_dynamic_preset_replay_enabled_for_collection(
            reviewer
        ),
        "lastReviewId": last_review_id,
        "reviewCount": review_count,
        "historyHash": history_hash,
        "replayKey": replay_key,
        "dayOffset": common._day_offset(reviewer),
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def start_rwkv_memorised_history(
    mw: object,
    display_card_ids: Sequence[int],
    resume: RwkvMemorisedHistoryResult | None = None,
) -> None:
    """Start an isolated, progressively readable daily RWKV history build."""

    selected = frozenset(
        card_id
        for card_id in display_card_ids
        if isinstance(card_id, int) and not isinstance(card_id, bool) and card_id > 0
    )
    request_identity = rwkv_memorised_history_identity(mw)
    job = RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=selected,
        request_identity=request_identity,
    )
    if resume is not None:
        job.phase = "resuming"
        job.checkpoint = resume
        if not resume.complete:
            (
                job.retrievability_by_day,
                job.note_retrievability_by_day,
                job.card_count_by_day,
            ) = _rwkv_memorised_aggregate_series(resume, selected)
            job.current = sum(len(card.values) // 2 for card in resume.cards)
            job.total = resume.total
            job.first_day = resume.first_day
            job.completed_through_day = resume.completed_through_day
    with runtime_state._rwkv_memorised_history_job_lock:
        current_job = runtime_state._rwkv_memorised_history_job
        if current_job is not None:
            with current_job.lock:
                current_is_active = not current_job.done
            if (
                current_is_active
                and current_job.display_card_ids == selected
                and current_job.request_identity == request_identity
            ):
                logger.debug(
                    "reusing active RWKV Memorised history build: cards=%s",
                    len(selected),
                )
                return
            if current_is_active:
                current_job.cancel_event.set()
        runtime_state._rwkv_memorised_history_job = job

    threading.Thread(
        target=_run_rwkv_memorised_history_job,
        args=(mw, job),
        name="rwkv-memorised-history",
        daemon=True,
    ).start()


def rwkv_memorised_history_progress() -> dict[str, object]:
    with runtime_state._rwkv_memorised_history_job_lock:
        job = runtime_state._rwkv_memorised_history_job
    if job is None:
        return {"phase": "idle", "current": 0, "total": 0, "done": False}

    with job.lock:
        return {
            "phase": job.phase,
            "current": job.current,
            "total": job.total,
            "firstDay": job.first_day,
            "completedThroughDay": job.completed_through_day,
            "retrievabilityByDay": list(job.retrievability_by_day),
            "noteRetrievabilityByDay": list(job.note_retrievability_by_day),
            "cardCountByDay": list(job.card_count_by_day),
            "done": job.done,
            "error": job.error,
        }


def rwkv_memorised_history_result() -> RwkvMemorisedHistoryResult | None:
    with runtime_state._rwkv_memorised_history_job_lock:
        job = runtime_state._rwkv_memorised_history_job
    if job is None:
        return None
    with job.lock:
        if not job.done:
            return None
        if job.error is not None:
            raise ValueError(job.error)
        return job.result


def rwkv_memorised_history_checkpoint() -> RwkvMemorisedHistoryResult | None:
    with runtime_state._rwkv_memorised_history_job_lock:
        job = runtime_state._rwkv_memorised_history_job
    if job is None:
        return None
    with job.lock:
        return job.checkpoint


def cancel_rwkv_memorised_history() -> None:
    with runtime_state._rwkv_memorised_history_job_lock:
        job = runtime_state._rwkv_memorised_history_job
    if job is not None and not job.done:
        job.cancel_event.set()


def _run_rwkv_memorised_history_job(
    mw: object,
    job: RwkvMemorisedHistoryJob,
) -> None:
    try:
        while True:
            try:
                _compute_rwkv_memorised_history(mw, job)
                break
            except _RwkvMemorisedPreempted as exc:
                # The traceback retains the compute frame and its full runtime.
                traceback.clear_frames(exc.__traceback__)
                with job.lock:
                    job.phase = "waiting"
                    completed_day = job.completed_through_day
            common._release_rwkv_free_memory()
            logger.debug(
                "RWKV Memorised history yielded: completed_day=%s", completed_day
            )
            with runtime_state._rwkv_heavy_replay_condition:
                while (
                    runtime_state._rwkv_active_heavy_replays
                    and not job.cancel_event.is_set()
                ):
                    # Callers can set the cancellation event directly.
                    runtime_state._rwkv_heavy_replay_condition.wait(timeout=0.1)
            with job.lock:
                if job.cancel_event.is_set():
                    job.phase = "cancelled"
                    job.result = job.checkpoint
                    return
                job.phase = "resuming"
            logger.debug(
                "RWKV Memorised history resuming: completed_day=%s", completed_day
            )
    except InterruptedError as exc:
        traceback.clear_frames(exc.__traceback__)
        with job.lock:
            job.phase = "cancelled"
    except Exception as exc:
        # Logging handlers may retain the traceback. Keep its stack locations,
        # but free the completed compute frame's runtime and replay objects.
        traceback.clear_frames(exc.__traceback__)
        logger.exception("RWKV Memorised history build failed")
        with job.lock:
            job.phase = "failed"
            job.error = str(exc)
    finally:
        with job.lock:
            job.done = True
        # The compute frame (and its private runtime) has finished unwinding.
        common._release_rwkv_free_memory()


def _predict_rwkv_memorised_day(
    runtime: object,
    previous_inputs: Sequence[RwkvReviewInput],
    *,
    day: int,
) -> Sequence[float]:
    packed_predict = getattr(
        runtime,
        "predict_memorised_retrievability_from_warm_up",
        None,
    )
    if callable(packed_predict):
        return _f32_array_from_little_endian_bytes(
            packed_predict(previous_inputs, day=day)
        )

    query_inputs = []
    for previous in previous_inputs:
        assert previous.day_offset is not None
        elapsed_days = max(0, day - previous.day_offset)
        query_inputs.append(
            replace(
                previous,
                is_query=True,
                ease=None,
                duration_millis=None,
                day_offset=day,
                current_elapsed_days=elapsed_days,
                current_elapsed_seconds=elapsed_days * 86_400,
            )
        )
    predict = getattr(runtime, "predict_retrievability_many_from_warm_up", None)
    if not callable(predict):
        raise ValueError("RWKV resident-state prediction is unavailable")
    return cast(Sequence[float], predict(query_inputs))


def _compute_rwkv_memorised_history(
    mw: object,
    job: RwkvMemorisedHistoryJob,
) -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    reviewer = SimpleNamespace(mw=mw)
    timing = common._timing_today(reviewer)
    last_day = getattr(timing, "days_elapsed", None)
    if not isinstance(last_day, int):
        raise ValueError("RWKV scheduler timing is unavailable")

    history = review_history._historical_rwkv_review_inputs(reviewer)
    review_pairs = [
        (review_id, review)
        for review_id, review in zip(history.review_ids, history.reviews, strict=True)
        if isinstance(review.day_offset, int)
    ]
    review_ids = [review_id for review_id, _review in review_pairs]
    reviews = [review for _review_id, review in review_pairs]
    identity = _rwkv_memorised_history_identity(
        reviewer,
        last_review_id=history.last_review_id,
        review_count=history.review_count,
        history_hash=history.history_hash,
        replay_key=history.replay_key,
    )
    if not reviews:
        with job.lock:
            job.phase = "complete"
            job.current = 0
            job.total = 0
            job.completed_through_day = last_day
            job.result = RwkvMemorisedHistoryResult(
                identity=identity,
                first_day=last_day,
                last_day=last_day,
                cards=(),
                completed_through_day=last_day,
            )
        return

    model_path = models._current_embedded_rwkv_model_path()
    if model_path is None:
        raise ValueError("RWKV model is unavailable")

    first_day_by_card: dict[int, int] = {}
    note_id_by_card: dict[int, int | None] = {}
    for review in reviews:
        day = review.day_offset
        card_id = review.identity.card_id
        first_day_by_card.setdefault(card_id, day)
        note_id_by_card[card_id] = review.identity.note_id
    first_day = min(first_day_by_card.values())
    total = sum(last_day - day + 1 for day in first_day_by_card.values())

    selected_note_counts: dict[int, int] = {}
    for card_id in job.display_card_ids:
        note_id = note_id_by_card.get(card_id)
        if note_id is not None:
            selected_note_counts[note_id] = selected_note_counts.get(note_id, 0) + 1

    if backend_access._rwkv_heavy_replay_active():
        raise _RwkvMemorisedPreempted

    runtime = _RustRwkvRuntime(
        model_path=model_path,
        target_retention=constants._RWKV_DEFAULT_TARGET_RETENTION,
        max_interval_days=36_500,
        state_precision=settings._rwkv_state_precision(),
        model=models._rwkv_model(),
    )
    (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
        display_retrievability,
        display_note_retrievability,
        display_card_count,
        current,
        loop_first_day,
        resumed,
    ) = _initial_rwkv_memorised_computation_state(
        job,
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        total=total,
        reviews=reviews,
        review_ids=review_ids,
        runtime=runtime,
    )
    timings = _RwkvMemorisedTimings()
    last_checkpoint_at = timings.started_at
    card_ids = sorted(active_inputs)

    with job.lock:
        job.phase = "computing"
        job.current = current
        job.total = total
        job.first_day = first_day
        job.completed_through_day = loop_first_day - 1 if resumed else None
        job.retrievability_by_day = list(display_retrievability)
        job.note_retrievability_by_day = list(display_note_retrievability)
        job.card_count_by_day = list(display_card_count)

    for day in range(loop_first_day, last_day + 1):
        if job.cancel_event.is_set():
            timings.log(
                phase="cancelled",
                current=current,
                total=total,
                force=True,
            )
            _finish_cancelled_rwkv_memorised_job(
                job,
                identity=identity,
                first_day=first_day,
                last_day=last_day,
                total=total,
                note_id_by_card=note_id_by_card,
                start_day_by_card=start_day_by_card,
                values_by_card=values_by_card,
            )
            return

        if backend_access._rwkv_heavy_replay_active():
            completed_day = job.completed_through_day
            if completed_day is not None:
                checkpoint = _rwkv_memorised_result_from_values(
                    identity=identity,
                    first_day=first_day,
                    last_day=last_day,
                    completed_through_day=completed_day,
                    total=total,
                    note_id_by_card=note_id_by_card,
                    start_day_by_card=start_day_by_card,
                    values_by_card=values_by_card,
                    complete=False,
                )
                with job.lock:
                    job.checkpoint = checkpoint
            raise _RwkvMemorisedPreempted

        day_start = review_index
        while review_index < len(reviews) and reviews[review_index].day_offset == day:
            review_index += 1
        day_reviews = reviews[day_start:review_index]
        warm_up_started_at = time.monotonic()
        runtime.warm_up_reviews_in_place(day_reviews)
        timings.warm_up_elapsed_seconds += time.monotonic() - warm_up_started_at

        active_card_added = False
        for review in day_reviews:
            card_id = review.identity.card_id
            if card_id not in active_inputs:
                active_card_added = True
            active_inputs[card_id] = review
            start_day_by_card.setdefault(card_id, day)
            values_by_card.setdefault(card_id, array("H"))

        if active_card_added:
            card_ids = sorted(active_inputs)

        prediction_started_at = time.monotonic()
        previous_inputs = [active_inputs[card_id] for card_id in card_ids]
        predictions = _predict_rwkv_memorised_day(
            runtime,
            previous_inputs,
            day=day,
        )
        timings.prediction_elapsed_seconds += time.monotonic() - prediction_started_at
        timings.prediction_count += len(card_ids)

        aggregate_started_at = time.monotonic()
        selected_sum = 0.0
        selected_note_sum = 0.0
        selected_count = 0
        for card_id, raw_prediction in zip(
            card_ids,
            predictions,
            strict=True,
        ):
            prediction = float(raw_prediction)
            prediction = min(max(prediction, 0.0), 1.0)
            values_by_card[card_id].append(round(prediction * 65_535))

            if card_id in job.display_card_ids:
                selected_sum += prediction
                selected_count += 1
                note_id = note_id_by_card.get(card_id)
                note_count = (
                    selected_note_counts.get(note_id, 0) if note_id is not None else 0
                )
                if note_count:
                    selected_note_sum += prediction / note_count

        display_retrievability.append(selected_sum)
        display_note_retrievability.append(selected_note_sum)
        display_card_count.append(selected_count)
        current += len(card_ids)
        with job.lock:
            job.current = current
            job.completed_through_day = day
            job.retrievability_by_day = list(display_retrievability)
            job.note_retrievability_by_day = list(display_note_retrievability)
            job.card_count_by_day = list(display_card_count)
        timings.aggregate_elapsed_seconds += time.monotonic() - aggregate_started_at
        timings.processed_days += 1

        now = time.monotonic()
        if (
            now - last_checkpoint_at
            >= constants._RWKV_MEMORISED_CHECKPOINT_INTERVAL_SECONDS
        ):
            checkpoint_started_at = time.monotonic()
            checkpoint = _rwkv_memorised_result_from_values(
                identity=identity,
                first_day=first_day,
                last_day=last_day,
                completed_through_day=day,
                total=total,
                note_id_by_card=note_id_by_card,
                start_day_by_card=start_day_by_card,
                values_by_card=values_by_card,
                complete=False,
            )
            with job.lock:
                job.checkpoint = checkpoint
            checkpoint_finished_at = time.monotonic()
            timings.checkpoint_elapsed_seconds += (
                checkpoint_finished_at - checkpoint_started_at
            )
            last_checkpoint_at = checkpoint_finished_at
        timings.log(phase="computing", current=current, total=total)

    result = _rwkv_memorised_result_from_values(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        completed_through_day=last_day,
        total=total,
        note_id_by_card=note_id_by_card,
        start_day_by_card=start_day_by_card,
        values_by_card=values_by_card,
        complete=True,
    )
    with job.lock:
        job.phase = "complete"
        job.current = total
        job.completed_through_day = last_day
        job.result = result
        job.checkpoint = None
    timings.log(phase="complete", current=total, total=total, force=True)


def _initial_rwkv_memorised_computation_state(
    job: RwkvMemorisedHistoryJob,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    reviews: Sequence[RwkvReviewInput],
    review_ids: Sequence[int],
    runtime: object,
) -> tuple[
    int,
    dict[int, RwkvReviewInput],
    dict[int, int],
    dict[int, array[int]],
    list[float],
    list[float],
    list[int],
    int,
    int,
    bool,
]:
    resume = job.checkpoint
    if resume is not None and resume.complete:
        resume = _rwkv_memorised_completed_prefix_checkpoint(
            resume,
            identity=identity,
            first_day=first_day,
            last_day=last_day,
            total=total,
            reviews=reviews,
            review_ids=review_ids,
        )
    resumed = _restore_rwkv_memorised_checkpoint(
        resume,
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        reviews=reviews,
        runtime=runtime,
    )
    if resumed is None:
        if job.checkpoint is not None:
            logger.warning("ignored stale or invalid RWKV Memorised checkpoint")
            with job.lock:
                job.checkpoint = None
        return 0, {}, {}, {}, [], [], [], 0, first_day, False

    (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
    ) = resumed
    assert resume is not None
    completed_day = resume.completed_through_day
    assert completed_day is not None
    retrievability, note_retrievability, card_count = _rwkv_memorised_aggregate_series(
        resume, job.display_card_ids
    )
    current = sum(len(values) for values in values_by_card.values())
    logger.debug(
        "resumed RWKV Memorised history: completed_day=%s current=%s total=%s",
        completed_day,
        current,
        total,
    )
    return (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
        retrievability,
        note_retrievability,
        card_count,
        current,
        completed_day + 1,
        True,
    )


def _rwkv_memorised_completed_prefix_checkpoint(
    completed: RwkvMemorisedHistoryResult,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    reviews: Sequence[RwkvReviewInput],
    review_ids: Sequence[int],
) -> RwkvMemorisedHistoryResult | None:
    """Reuse the unaffected day prefix of a completed Memorised cache."""

    if (
        not completed.complete
        or completed.completed_through_day != completed.last_day
        or completed.first_day != first_day
        or completed.last_day > last_day
        or len(reviews) != len(review_ids)
    ):
        return None

    try:
        cached_identity = json.loads(completed.identity)
        current_identity = json.loads(identity)
    except (TypeError, ValueError):
        return None
    if not isinstance(cached_identity, dict) or not isinstance(current_identity, dict):
        return None

    cached_last_review_id = cached_identity.pop("lastReviewId", None)
    cached_review_count = cached_identity.pop("reviewCount", None)
    cached_history_hash = cached_identity.pop("historyHash", None)
    cached_day = cached_identity.pop("dayOffset", None)
    current_last_review_id = current_identity.pop("lastReviewId", None)
    current_review_count = current_identity.pop("reviewCount", None)
    current_history_hash = current_identity.pop("historyHash", None)
    current_day = current_identity.pop("dayOffset", None)
    if (
        cached_identity != current_identity
        or not isinstance(cached_last_review_id, int)
        or not isinstance(cached_review_count, int)
        or not _rwkv_history_hash_is_valid(cached_history_hash)
        or not isinstance(cached_day, int)
        or not isinstance(current_last_review_id, int)
        or not isinstance(current_review_count, int)
        or not _rwkv_history_hash_is_valid(current_history_hash)
        or not isinstance(current_day, int)
        or cached_day != completed.last_day
        or current_day != last_day
        or cached_day > current_day
        or cached_last_review_id > current_last_review_id
        or cached_review_count > current_review_count
    ):
        return None

    unchanged_prefix_count = 0
    prefix_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    full_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        full_hash = _rwkv_history_hash_after_review(full_hash, review_id, review)
        if review_id <= cached_last_review_id:
            unchanged_prefix_count += 1
            prefix_hash = _rwkv_history_hash_after_review(
                prefix_hash,
                review_id,
                review,
            )
    if (
        unchanged_prefix_count != cached_review_count
        or prefix_hash != cached_history_hash
        or full_hash != current_history_hash
    ):
        return None

    new_review_days = [
        review.day_offset
        for review_id, review in zip(review_ids, reviews, strict=True)
        if review_id > cached_last_review_id and isinstance(review.day_offset, int)
    ]
    if current_last_review_id > cached_last_review_id and not new_review_days:
        return None

    affected_day = min(new_review_days) if new_review_days else completed.last_day + 1
    reusable_through_day = min(completed.last_day, affected_day - 1)
    if reusable_through_day < first_day or reusable_through_day >= last_day:
        return None

    cards: list[RwkvMemorisedCardSeries] = []
    for card in completed.cards:
        if card.start_day > reusable_through_day:
            continue
        value_count = reusable_through_day - card.start_day + 1
        byte_count = value_count * 2
        if len(card.values) < byte_count or len(card.values) % 2:
            return None
        cards.append(replace(card, values=card.values[:byte_count]))

    logger.debug(
        "reusing completed RWKV Memorised cache prefix: cached_day=%s "
        "affected_day=%s reusable_through_day=%s cached_reviews=%s "
        "current_reviews=%s",
        completed.last_day,
        affected_day,
        reusable_through_day,
        cached_review_count,
        current_review_count,
    )
    return RwkvMemorisedHistoryResult(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        cards=tuple(cards),
        completed_through_day=reusable_through_day,
        total=total,
        complete=False,
    )


def _restore_rwkv_memorised_checkpoint(
    checkpoint: RwkvMemorisedHistoryResult | None,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    reviews: Sequence[RwkvReviewInput],
    runtime: object,
) -> (
    tuple[
        int,
        dict[int, RwkvReviewInput],
        dict[int, int],
        dict[int, array[int]],
    ]
    | None
):
    if (
        checkpoint is None
        or checkpoint.complete
        or checkpoint.identity != identity
        or checkpoint.first_day != first_day
        or checkpoint.last_day != last_day
        or checkpoint.completed_through_day is None
        or not first_day <= checkpoint.completed_through_day < last_day
    ):
        return None

    completed_day = checkpoint.completed_through_day
    review_index = 0
    active_inputs: dict[int, RwkvReviewInput] = {}
    start_day_by_card: dict[int, int] = {}
    while (
        review_index < len(reviews)
        and reviews[review_index].day_offset is not None
        and reviews[review_index].day_offset <= completed_day
    ):
        review = reviews[review_index]
        card_id = review.identity.card_id
        active_inputs[card_id] = review
        assert review.day_offset is not None
        start_day_by_card.setdefault(card_id, review.day_offset)
        review_index += 1

    checkpoint_cards = {card.card_id: card for card in checkpoint.cards}
    values_by_card = {
        card_id: _u16_array_from_little_endian_bytes(card.values)
        for card_id, card in checkpoint_cards.items()
    }
    if set(values_by_card) != set(active_inputs):
        return None
    for card_id, values in values_by_card.items():
        expected_start = start_day_by_card[card_id]
        card = checkpoint_cards[card_id]
        if (
            card.start_day != expected_start
            or len(values) != completed_day - expected_start + 1
        ):
            return None

    warm_up = getattr(runtime, "warm_up_reviews_in_place", None)
    if not callable(warm_up):
        return None
    warm_up(reviews[:review_index])
    return (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
    )


def _finish_cancelled_rwkv_memorised_job(
    job: RwkvMemorisedHistoryJob,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    note_id_by_card: dict[int, int | None],
    start_day_by_card: dict[int, int],
    values_by_card: dict[int, array[int]],
) -> None:
    completed_day = job.completed_through_day
    checkpoint = (
        _rwkv_memorised_result_from_values(
            identity=identity,
            first_day=first_day,
            last_day=last_day,
            completed_through_day=completed_day,
            total=total,
            note_id_by_card=note_id_by_card,
            start_day_by_card=start_day_by_card,
            values_by_card=values_by_card,
            complete=False,
        )
        if completed_day is not None
        else None
    )
    with job.lock:
        job.phase = "cancelled"
        job.checkpoint = checkpoint
        job.result = checkpoint


def _rwkv_memorised_result_from_values(
    *,
    identity: str,
    first_day: int,
    last_day: int,
    completed_through_day: int,
    total: int,
    note_id_by_card: dict[int, int | None],
    start_day_by_card: dict[int, int],
    values_by_card: dict[int, array[int]],
    complete: bool,
) -> RwkvMemorisedHistoryResult:
    return RwkvMemorisedHistoryResult(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        cards=tuple(
            RwkvMemorisedCardSeries(
                card_id=card_id,
                note_id=note_id_by_card.get(card_id),
                start_day=start_day_by_card[card_id],
                values=_little_endian_u16_bytes(values),
            )
            for card_id, values in sorted(values_by_card.items())
        ),
        completed_through_day=completed_through_day,
        total=total,
        complete=complete,
    )


def _rwkv_memorised_aggregate_series(
    result: RwkvMemorisedHistoryResult,
    display_card_ids: frozenset[int],
) -> tuple[list[float], list[float], list[int]]:
    completed_day = result.completed_through_day
    if completed_day is None:
        return [], [], []
    length = max(0, completed_day - result.first_day + 1)
    retrievability = [0.0] * length
    note_retrievability = [0.0] * length
    card_count = [0] * length
    note_counts: dict[int, int] = {}
    for card in result.cards:
        if card.card_id in display_card_ids and card.note_id is not None:
            note_counts[card.note_id] = note_counts.get(card.note_id, 0) + 1
    for card in result.cards:
        if card.card_id not in display_card_ids:
            continue
        values = _u16_array_from_little_endian_bytes(card.values)
        offset = card.start_day - result.first_day
        note_count = note_counts.get(card.note_id, 0) if card.note_id is not None else 0
        for index, encoded in enumerate(values):
            day_index = offset + index
            if not 0 <= day_index < length:
                continue
            prediction = encoded / 65_535
            retrievability[day_index] += prediction
            card_count[day_index] += 1
            if note_count:
                note_retrievability[day_index] += prediction / note_count
    return retrievability, note_retrievability, card_count


def _u16_array_from_little_endian_bytes(raw: bytes) -> array[int]:
    if len(raw) % 2:
        raise ValueError("invalid RWKV Memorised UInt16 series")
    values = array("H")
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _f32_array_from_little_endian_bytes(raw: bytes) -> array[float]:
    if len(raw) % 4:
        raise ValueError("invalid packed RWKV f32 predictions")
    values = array("f")
    values.frombytes(raw)
    if values.itemsize != 4:
        raise ValueError("unsupported native float size")
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _little_endian_u16_bytes(values: array[int]) -> bytes:
    if sys.byteorder == "little":
        return values.tobytes()
    copied = array("H", values)
    copied.byteswap()
    return copied.tobytes()
