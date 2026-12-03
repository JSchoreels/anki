# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import importlib.util
import logging
import math
import struct
import sys
import threading
import time
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from anki import scheduler_pb2
from aqt.rwkv_answer_time import (
    ANSWER_TIME_THRESHOLDS_SECONDS,
    RwkvAnswerTimePrediction,
    answer_time_prediction_from_native,
)
from aqt.rwkv_history import NativeReviewInputs
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvButtonProbabilities,
    RwkvForecastCardInput,
    RwkvIntervalOverride,
    RwkvRecallPoint,
    RwkvReviewCandidate,
    RwkvReviewerBackend,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewTransition,
    RwkvStateCacheSnapshotCallback,
    RwkvStatefulReviewerBackend,
    RwkvWarmUpProgress,
    RwkvWarmUpProgressCallback,
    _rwkv_state_update_input,
    _RwkvWorkloadScheduling,
    interval_from_recall_curve,
    rwkv_review_identity,
    rwkv_review_input,
    unrounded_interval_from_recall_curve,
)

logger = logging.getLogger(__name__)

# Version 3 rows end with the show time (presence bit 13) for models with
# session inputs (SM179); the native runtime still reads version 2.
_PACKED_PREDICTION_REQUEST_MAGIC = b"ARWKVPR3"
_PACKED_WARM_UP_REVIEW_MAGIC = b"ARWKVWU3"
_PACKED_PREDICTION_REQUEST_HEADER = struct.Struct("<8sI")
_PACKED_PREDICTION_REQUEST_ROW = struct.Struct("<IqqqqBBqqqqqffffBq")
_PACKED_SHOW_MILLIS_PRESENT = 1 << 13
_RUST_WARMUP_CHUNK_SIZE = 16_384
_RUST_STATE_ONLY_WARMUP_CHUNK_SIZE = 16_384


class SrsBenchmarkRwkvReviewerBackend(RwkvReviewerBackend):
    """Optional bridge to the RWKV RNN runner from srs-benchmark."""

    def __init__(
        self,
        *,
        benchmark_path: str | Path | None = None,
        model_path: str | Path | None = None,
        device: str = "cpu",
        dtype: str = "float",
        target_retention: float = 0.9,
        max_interval_days: int = 36500,
        process: object | None = None,
        row_factory: Callable[[dict[str, object]], object] | None = None,
    ) -> None:
        if process is None:
            if benchmark_path is None or model_path is None:
                raise ValueError("benchmark_path and model_path are required")
            process, row_factory = _load_srs_benchmark_process(
                benchmark_path=Path(benchmark_path),
                model_path=Path(model_path),
                device=device,
                dtype=dtype,
            )

        self._process: Any = process
        self._row_builder = SrsBenchmarkReviewRowBuilder(row_factory or dict)
        self._target_retention = target_retention
        self._max_interval_days = max_interval_days
        self._curves: dict[int, object] = {}

    def warm_up(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: Callable[[int, float], None] | None = None,
        progress: RwkvWarmUpProgressCallback | None = None,
    ) -> None:
        total = len(reviews)
        report_every = _warmup_progress_interval(total)
        _report_warmup_progress(progress, processed=0, total=total)

        for processed, review_input in enumerate(reviews, start=1):
            if review_input.ease is None:
                if processed == total or processed % report_every == 0:
                    _report_warmup_progress(
                        progress,
                        processed=processed,
                        total=total,
                    )
                continue

            if prediction_recorder is not None and review_ids is not None:
                review_id = (
                    review_ids[processed - 1]
                    if processed - 1 < len(review_ids)
                    else None
                )
                if isinstance(review_id, int):
                    probability = self._process.imm_predict(
                        self._row_builder.row_for(
                            replace(
                                review_input,
                                is_query=True,
                                ease=None,
                                duration_millis=None,
                            )
                        )
                    )
                    prediction_recorder(review_id, _probability_as_float(probability))

            curve = self._process.process_row(
                self._row_builder.row_for(_rwkv_state_update_input(review_input))
            )
            if curve is not None:
                self._curves[review_input.identity.card_id] = curve

            if processed == total or processed % report_every == 0:
                _report_warmup_progress(progress, processed=processed, total=total)

    def predict_review(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        probability = self._process.imm_predict(self._row_builder.row_for(review_input))
        intervals = self._interval_overrides(review_input)
        s90s = self._s90_overrides(review_input)
        return RwkvReviewPrediction(
            retrievability=_probability_as_float(probability),
            curve_retrievability=self._curve_retrievability(review_input),
            current_interval=_whole_interval(intervals.good),
            current_s90=s90s.good,
            interval_overrides=intervals,
            s90_overrides=s90s,
        )

    def predict_review_retrievability(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        probability = self._process.imm_predict(self._row_builder.row_for(review_input))
        return RwkvReviewPrediction(retrievability=_probability_as_float(probability))

    def predict_reviews(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> Sequence[RwkvReviewPrediction | None]:
        inputs_by_index: list[tuple[int, RwkvReviewInput]] = []
        rows = []
        predictions: list[RwkvReviewPrediction | None] = [None] * len(candidates)

        for index, candidate in enumerate(candidates):
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            if identity is None:
                continue

            review_input = rwkv_review_input(
                reviewer=candidate.reviewer,
                card=candidate.card,
                identity=identity,
                ease=None,
            )
            inputs_by_index.append((index, review_input))
            rows.append(self._row_builder.row_for(review_input))

        if not rows:
            return predictions

        imm_predict_many = getattr(self._process, "imm_predict_many", None)
        probabilities = (
            imm_predict_many(rows)
            if callable(imm_predict_many)
            else [self._process.imm_predict(row) for row in rows]
        )

        for (index, review_input), probability in zip(
            inputs_by_index, probabilities, strict=True
        ):
            intervals = self._interval_overrides(review_input)
            s90s = self._s90_overrides(review_input)
            predictions[index] = RwkvReviewPrediction(
                retrievability=_probability_as_float(probability),
                curve_retrievability=self._curve_retrievability(review_input),
                current_interval=_whole_interval(intervals.good),
                current_s90=s90s.good,
                interval_overrides=intervals,
                s90_overrides=s90s,
            )

        return predictions

    def review_answered(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=ease,
        )
        curve = self._process.process_row(
            self._row_builder.row_for(_rwkv_state_update_input(review_input))
        )
        if curve is not None:
            self._curves[identity.card_id] = curve

    def _interval_overrides(
        self, review_input: RwkvReviewInput
    ) -> RwkvIntervalOverride:
        return self._curve_interval_overrides(
            review_input,
            review_input.target_retentions,
            unrounded=True,
        )

    def _s90_overrides(self, review_input: RwkvReviewInput) -> RwkvIntervalOverride:
        return self._curve_interval_overrides(
            review_input,
            (0.9, 0.9, 0.9, 0.9),
            unrounded=True,
        )

    def _curve_retrievability(self, review_input: RwkvReviewInput) -> float | None:
        curve = self._curves.get(review_input.identity.card_id)
        if curve is None:
            return None

        elapsed_seconds = review_input.current_elapsed_seconds
        if elapsed_seconds is None or elapsed_seconds < 0:
            elapsed_days = review_input.current_elapsed_days
            if elapsed_days is None or elapsed_days < 0:
                return None
            elapsed_seconds = elapsed_days * 86_400

        return _probability_as_float(self._process.predict_func(curve, elapsed_seconds))

    def _curve_interval_overrides(
        self,
        review_input: RwkvReviewInput,
        target_retentions: tuple[float | None, ...],
        *,
        unrounded: bool = False,
    ) -> RwkvIntervalOverride:
        curve = self._curves.get(review_input.identity.card_id)
        if curve is None:
            return RwkvIntervalOverride()

        search_days: list[float] = list(_interval_search_days(self._max_interval_days))
        if unrounded:
            search_days = list(_SUB_DAY_SEARCH_POINTS) + search_days
        points = [
            RwkvRecallPoint(
                elapsed_days=day,
                retrievability=_probability_as_float(
                    self._process.predict_func(curve, day * 86_400)
                ),
            )
            for day in search_days
        ]

        find_interval = (
            unrounded_interval_from_recall_curve
            if unrounded
            else interval_from_recall_curve
        )
        intervals = [
            find_interval(
                points,
                target_retention=_valid_target_retention(
                    target_retention,
                    fallback=self._target_retention,
                ),
                max_interval_days=self._max_interval_days,
            )
            for target_retention in target_retentions
        ]
        return RwkvIntervalOverride(
            again=intervals[0],
            hard=intervals[1],
            good=intervals[2],
            easy=intervals[3],
        )


def _valid_target_retention(value: object, *, fallback: float) -> float:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value <= 1
    ):
        return float(value)
    return fallback


class EmbeddedRwkvReviewerBackend(RwkvStatefulReviewerBackend):
    """RWKV backend using Anki's embedded Rust inference-only runner."""

    def __init__(
        self,
        *,
        model_path: str | Path,
        device: str = "cpu",
        dtype: str = "float",
        target_retention: float = 0.9,
        max_interval_days: int = 36500,
        state_precision: str = "f32",
        model: str = "sm40",
        instant_model_path: str | Path | None = None,
        instant_model: str | None = None,
    ) -> None:
        del device, dtype
        self.state_precision = state_precision
        self.model_name = model
        # A second small model beside `model` (RWKV-Instant's outputs).
        self.instant_model_name = instant_model
        super().__init__(
            _RustRwkvRuntime(
                model_path=Path(model_path),
                target_retention=target_retention,
                max_interval_days=max_interval_days,
                state_precision=state_precision,
                model=model,
                instant_model_path=(
                    Path(instant_model_path) if instant_model_path is not None else None
                ),
                instant_model=instant_model,
            ),
        )


class _RustRwkvRuntime:
    resident_warm_up_state = True

    def __init__(
        self,
        *,
        model_path: Path,
        target_retention: float,
        max_interval_days: int,
        state_precision: str = "f32",
        model: str = "sm40",
        instant_model_path: Path | None = None,
        instant_model: str | None = None,
    ) -> None:
        from anki import _rsbridge

        rwkv_inference = getattr(_rsbridge, "RwkvInference")
        if (instant_model_path is None) != (instant_model is None):
            raise ValueError("the instant RWKV model needs both a path and a name")
        if instant_model_path is None:
            self._process = rwkv_inference(
                str(model_path),
                target_retention,
                max_interval_days,
                state_precision,
                model,
            )
        else:
            self._process = rwkv_inference(
                str(model_path),
                target_retention,
                max_interval_days,
                state_precision,
                model,
                str(instant_model_path),
                instant_model,
            )
        self._process_lock = threading.RLock()

    def _locked_process(self) -> Any:
        lock = getattr(self, "_process_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._process_lock = lock
        return lock

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        identity = review_input.identity
        with self._locked_process():
            (
                retrievability,
                curve_retrievability,
                current_interval,
                current_s90,
                intervals,
                s90s,
                button_probabilities,
                next_card_state,
                next_note_state,
                next_deck_state,
                next_preset_state,
                next_global_state,
            ) = self._process.review(
                identity.card_id,
                identity.note_id,
                identity.deck_id,
                identity.preset_id,
                review_input.is_query,
                review_input.ease,
                review_input.duration_millis,
                review_input.card_type,
                review_input.day_offset,
                review_input.current_elapsed_days,
                review_input.current_elapsed_seconds,
                *review_input.target_retentions,
                _state_bytes(card_state),
                _state_bytes(note_state),
                _state_bytes(deck_state),
                _state_bytes(preset_state),
                _state_bytes(global_state),
                review_input.enforce_grade_order,
            )

        return RwkvReviewTransition(
            prediction=RwkvReviewPrediction(
                retrievability=float(retrievability),
                curve_retrievability=(
                    float(curve_retrievability)
                    if curve_retrievability is not None
                    else None
                ),
                current_interval=_optional_interval(current_interval),
                current_s90=_optional_unrounded_interval(current_s90),
                interval_overrides=_unrounded_interval_override_from_tuple(intervals),
                s90_overrides=_unrounded_interval_override_from_tuple(s90s),
                button_probabilities=_button_probabilities_from_tuple(
                    button_probabilities
                ),
            ),
            card_state=next_card_state,
            note_state=next_note_state,
            deck_state=next_deck_state,
            preset_state=next_preset_state,
            global_state=next_global_state,
        )

    def warm_up_reviews(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: Callable[[int, float], None] | None = None,
        progress: RwkvWarmUpProgressCallback | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: RwkvStateCacheSnapshotCallback | None = None,
        return_snapshot: bool = True,
    ) -> RwkvBackendCacheSnapshot | None:
        total = len(reviews)
        snapshot_endpoints = sorted(
            {endpoint for endpoint in snapshot_after_reviews if 0 < endpoint <= total}
        )
        record_predictions = prediction_recorder is not None and review_ids is not None
        backend_chunk_size = _rust_warmup_chunk_size(
            total,
            record_predictions=record_predictions,
        )
        _report_warmup_progress(progress, processed=0, total=total)
        processed = 0
        endpoint_index = 0
        warm_up_packed = getattr(self._process, "warm_up_reviews_packed", None)

        with self._locked_process():
            while processed < total:
                chunk_end = min(processed + backend_chunk_size, total)
                if endpoint_index < len(snapshot_endpoints):
                    chunk_end = min(chunk_end, snapshot_endpoints[endpoint_index])
                chunk = reviews[processed:chunk_end]
                if callable(warm_up_packed):
                    predictions = warm_up_packed(
                        _packed_warm_up_reviews(chunk),
                        record_predictions,
                    )
                else:
                    predictions = self._process.warm_up_reviews(
                        [_review_input_row(review_input) for review_input in chunk],
                        record_predictions,
                    )
                if (
                    record_predictions
                    and review_ids is not None
                    and prediction_recorder is not None
                ):
                    _record_warm_up_predictions(
                        prediction_recorder,
                        review_ids,
                        processed,
                        predictions,
                    )

                processed += len(chunk)
                if (
                    endpoint_index < len(snapshot_endpoints)
                    and processed == snapshot_endpoints[endpoint_index]
                ):
                    if snapshot_recorder is not None:
                        write_runtime_checkpoint = getattr(
                            snapshot_recorder,
                            "write_runtime_checkpoint",
                            None,
                        )
                        write_runtime_snapshot = getattr(
                            snapshot_recorder,
                            "write_runtime_snapshot",
                            None,
                        )
                        if callable(write_runtime_checkpoint):
                            write_runtime_checkpoint(
                                processed,
                                self.write_warm_up_state_checkpoint,
                            )
                        elif callable(write_runtime_snapshot):
                            write_runtime_snapshot(
                                processed,
                                self.append_warm_up_snapshot_binary,
                            )
                        else:
                            snapshot_recorder(
                                processed,
                                self._warm_up_snapshot_locked(),
                            )
                    endpoint_index += 1
                _report_warmup_progress(progress, processed=processed, total=total)

            return self._warm_up_snapshot_locked() if return_snapshot else None

    def _warm_up_snapshot_locked(self) -> RwkvBackendCacheSnapshot:
        (
            card_states,
            note_states,
            deck_states,
            preset_states,
            global_state,
            runtime_state,
        ) = self._process.warm_up_snapshot()
        return RwkvBackendCacheSnapshot(
            card_states=dict(card_states),
            note_states=dict(note_states),
            deck_states=dict(deck_states),
            preset_states=dict(preset_states),
            global_state=global_state,
            runtime_state=runtime_state,
        )

    def warm_up_snapshot(self) -> RwkvBackendCacheSnapshot:
        with self._locked_process():
            return self._warm_up_snapshot_locked()

    def append_warm_up_snapshot_binary(self, path: Path) -> None:
        with self._locked_process():
            self._process.append_warm_up_snapshot_binary(str(path))

    def write_warm_up_state_checkpoint(
        self,
        path: Path,
        store_generation: str,
        parent_segment_id: int | None,
        last_review_id: int,
        review_count: int,
        history_hash: str,
        replay_key: str,
        previous_review_ids: bytes,
        previous_intervals: bytes,
        review_counts: bytes,
        full: bool,
        durable: bool,
    ) -> int:
        with self._locked_process():
            return cast(
                int,
                self._process.write_warm_up_state_checkpoint(
                    str(path),
                    store_generation,
                    parent_segment_id,
                    last_review_id,
                    review_count,
                    history_hash,
                    replay_key,
                    previous_review_ids,
                    previous_intervals,
                    review_counts,
                    full,
                    durable,
                ),
            )

    def finish_warm_up_state_checkpoints(self) -> None:
        finish = getattr(self._process, "finish_warm_up_state_checkpoints", None)
        if callable(finish):
            with self._locked_process():
                finish()

    def restore_warm_up_state_checkpoint(
        self,
        path: Path,
        store_generation: str,
        segment_id: int,
    ) -> None:
        with self._locked_process():
            self._process.restore_warm_up_state_checkpoint(
                str(path),
                store_generation,
                segment_id,
            )

    def warm_up_state(
        self,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewerStateSnapshot:
        with self._locked_process():
            card, note, deck, preset, global_state = self._process.warm_up_state(
                _review_input_row(review_input)
            )
        return RwkvReviewerStateSnapshot(
            card_state=card,
            note_state=note,
            deck_state=deck,
            preset_state=preset,
            global_state=global_state,
        )

    def warm_up_reviews_in_place(
        self,
        reviews: Sequence[RwkvReviewInput],
    ) -> None:
        """Advance resident historical state without serializing a snapshot."""

        total = len(reviews)
        if total == 0:
            return
        backend_chunk_size = _rust_warmup_chunk_size(
            total,
            record_predictions=False,
        )
        warm_up_packed = getattr(self._process, "warm_up_reviews_packed", None)
        processed = 0
        with self._locked_process():
            while processed < total:
                chunk = reviews[processed : processed + backend_chunk_size]
                if callable(warm_up_packed):
                    warm_up_packed(_packed_warm_up_reviews(chunk), False)
                else:
                    self._process.warm_up_reviews(
                        [_review_input_row(review_input) for review_input in chunk],
                        False,
                    )
                processed += len(chunk)

    def reset_warm_up_state(self) -> None:
        reset = getattr(self._process, "reset_warm_up_state", None)
        if callable(reset):
            with self._locked_process():
                reset()

    def supports_warm_up_state_stash(self) -> bool:
        return callable(
            getattr(self._process, "stash_warm_up_state", None)
        ) and callable(getattr(self._process, "restore_stashed_warm_up_state", None))

    def stash_warm_up_state(self) -> None:
        with self._locked_process():
            self._process.stash_warm_up_state()

    def restore_stashed_warm_up_state(self) -> None:
        with self._locked_process():
            self._process.restore_stashed_warm_up_state()

    def predict_many(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[RwkvReviewPrediction | None]:
        predict_many = getattr(self._process, "predict_many", None)
        if not callable(predict_many):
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

        build_start = time.monotonic()
        rows = [_rust_prediction_row(request) for request in requests]
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust batch bridge started: requests=%s build_elapsed_ms=%.1f",
            len(requests),
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = predict_many(rows)
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(requests):
            raise ValueError("RWKV Rust batch prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust batch predicted: requests=%s "
            "build_elapsed_ms=%.1f bridge_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(requests),
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )

        return [
            RwkvReviewPrediction(
                retrievability=float(retrievability),
                curve_retrievability=(
                    float(curve_retrievability)
                    if curve_retrievability is not None
                    else None
                ),
                current_interval=_optional_interval(current_interval),
                current_s90=_optional_unrounded_interval(current_s90),
                interval_overrides=_unrounded_interval_override_from_tuple(intervals),
                s90_overrides=_unrounded_interval_override_from_tuple(s90s),
                button_probabilities=_button_probabilities_from_tuple(
                    button_probabilities
                ),
            )
            for (
                retrievability,
                curve_retrievability,
                current_interval,
                current_s90,
                intervals,
                s90s,
                button_probabilities,
            ) in outputs
        ]

    def has_answer_time_head(self) -> bool:
        has_head = getattr(self._process, "has_answer_time_head", None)
        return bool(has_head()) if callable(has_head) else False

    def predict_answer_times(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
        history_features: Sequence[Sequence[float]],
    ) -> Sequence[RwkvAnswerTimePrediction | None]:
        """Answer times of query requests from the optional answer-time head;
        None without the head or for a query on the card's last review day."""
        predict = getattr(self._process, "predict_answer_times_with_thresholds", None)
        with_thresholds = callable(predict)
        if not with_thresholds:
            predict = getattr(self._process, "predict_answer_times", None)
        if not callable(predict) or not self.has_answer_time_head():
            return [None] * len(requests)
        rows = [_rust_prediction_row(request) for request in requests]
        with self._locked_process():
            history = [list(row) for row in history_features]
            outputs = (
                predict(rows, history, list(ANSWER_TIME_THRESHOLDS_SECONDS))
                if with_thresholds
                else predict(rows, history)
            )
        if len(outputs) != len(requests):
            raise ValueError("RWKV Rust answer-time prediction count mismatch")
        return [answer_time_prediction_from_native(output) for output in outputs]

    def fit_answer_time_recalibration(
        self,
        reviews: Sequence[RwkvReviewInput],
        today: int,
    ) -> tuple[float, ...] | None:
        """Fit the rolling recalibration of the timed answer-time
        probabilities (SM175) for today's 7-day block from the whole
        canonical history and use it for later answer-time predictions.
        The replay runs on a private copy of the model, outside the process
        lock, so the reviewer keeps its predictions meanwhile. Returns the
        encoded fit (`None`: too little history, the raw values are kept)."""
        make = getattr(self._process, "answer_time_recalibrator", None)
        if not callable(make):
            return None
        with self._locked_process():
            # A fit holds for its own block only.
            self._process.set_answer_time_recalibration(None)
            recalibrator = make()
        if recalibrator is None:
            return None
        fit = recalibrator.fit_packed(_packed_warm_up_reviews(reviews), int(today))
        with self._locked_process():
            self._process.set_answer_time_recalibration(fit)
        return None if fit is None else tuple(float(value) for value in fit)

    def predict_retrievability_many(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[float]:
        predict_many_packed = getattr(
            self._process,
            "predict_retrievability_many_packed",
            None,
        )
        predict_many_tuple = getattr(self._process, "predict_retrievability_many", None)
        if not callable(predict_many_packed) and not callable(predict_many_tuple):
            return [
                float(prediction.retrievability)
                if prediction is not None and prediction.retrievability is not None
                else float("nan")
                for prediction in self.predict_many(requests)
            ]

        build_start = time.monotonic()
        use_packed = not callable(predict_many_tuple) and callable(predict_many_packed)
        payload = (
            _packed_prediction_requests(requests)
            if use_packed
            else [_prediction_request_row(request) for request in requests]
        )
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust retrievability batch bridge started: "
            "requests=%s packed=%s build_elapsed_ms=%.1f",
            len(requests),
            use_packed,
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = (
                predict_many_packed(*payload)
                if use_packed
                else predict_many_tuple(payload)
            )
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(requests):
            raise ValueError("RWKV Rust retrievability prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust retrievability batch predicted: requests=%s "
            "packed=%s build_elapsed_ms=%.1f bridge_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(requests),
            use_packed,
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )

        return [float(retrievability) for retrievability in outputs]

    def predict_retrievability_many_from_warm_up(
        self,
        review_inputs: Sequence[RwkvReviewInput],
    ) -> Sequence[float]:
        predict_many = getattr(
            self._process,
            "predict_retrievability_many_from_warm_up",
            None,
        )
        if not callable(predict_many):
            raise ValueError("RWKV resident-state prediction is unavailable")

        build_start = time.monotonic()
        rows = [_review_input_row(review_input) for review_input in review_inputs]
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust resident retrievability batch started: "
            "requests=%s build_elapsed_ms=%.1f",
            len(rows),
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = predict_many(rows)
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(review_inputs):
            raise ValueError("RWKV Rust resident prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust resident retrievability batch predicted: "
            "requests=%s build_elapsed_ms=%.1f bridge_elapsed_ms=%.1f "
            "elapsed_ms=%.1f",
            len(rows),
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )
        return [float(retrievability) for retrievability in outputs]

    def predict_memorised_retrievability_from_warm_up(
        self,
        review_inputs: Sequence[RwkvReviewInput],
        *,
        day: int,
    ) -> bytes:
        """Predict one Memorised day with packed inputs and packed f32 output."""

        predict_many = getattr(
            self._process,
            "predict_retrievability_many_from_warm_up_packed",
            None,
        )
        if not callable(predict_many):
            raise ValueError("RWKV packed resident-state prediction is unavailable")

        payload = _packed_memorised_query_inputs(review_inputs, day=day)
        with self._locked_process():
            outputs = bytes(predict_many(payload))
        if len(outputs) != len(review_inputs) * 4:
            raise ValueError("RWKV packed resident prediction count mismatch")
        return outputs

    def predict_retrievability_many_after_review(
        self,
        *,
        answer: RwkvReviewInput,
        query_inputs: Sequence[RwkvReviewInput],
        snapshot: RwkvBackendCacheSnapshot,
    ) -> Sequence[float]:
        predict_many = getattr(
            self._process,
            "predict_retrievability_many_after_review",
            None,
        )
        if not callable(predict_many):
            raise ValueError("RWKV future retrievability prediction is unavailable")

        build_start = time.monotonic()
        answer_row = _review_input_row(answer)
        query_rows = [_review_input_row(review_input) for review_input in query_inputs]
        snapshot_row = _workload_snapshot_for_review_inputs(
            snapshot,
            (answer, *query_inputs),
        )
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust future retrievability batch bridge started: "
            "requests=%s build_elapsed_ms=%.1f",
            len(query_rows),
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = predict_many(answer_row, query_rows, snapshot_row)
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(query_inputs):
            raise ValueError("RWKV future retrievability prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust future retrievability batch predicted: "
            "requests=%s build_elapsed_ms=%.1f bridge_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(query_rows),
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )
        return [float(retrievability) for retrievability in outputs]

    def predict_retrievability_many_after_reviews(
        self,
        *,
        answers: Sequence[RwkvReviewInput],
        query_inputs: Sequence[RwkvReviewInput],
        snapshot: RwkvBackendCacheSnapshot,
    ) -> Sequence[Sequence[float]]:
        predict_many = getattr(
            self._process,
            "predict_retrievability_many_after_reviews",
            None,
        )
        if not callable(predict_many):
            raise ValueError("RWKV future retrievability prediction is unavailable")

        build_start = time.monotonic()
        answer_rows = [_review_input_row(answer) for answer in answers]
        query_rows = [_review_input_row(review_input) for review_input in query_inputs]
        snapshot_row = _workload_snapshot_for_review_inputs(
            snapshot,
            (*answers, *query_inputs),
        )
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust future retrievability multi-answer batch bridge "
            "started: answers=%s requests=%s build_elapsed_ms=%.1f",
            len(answer_rows),
            len(query_rows),
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = predict_many(answer_rows, query_rows, snapshot_row)
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(answers):
            raise ValueError("RWKV future retrievability answer count mismatch")
        if any(len(answer_outputs) != len(query_inputs) for answer_outputs in outputs):
            raise ValueError("RWKV future retrievability prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust future retrievability multi-answer batch predicted: "
            "answers=%s requests=%s build_elapsed_ms=%.1f bridge_elapsed_ms=%.1f "
            "elapsed_ms=%.1f",
            len(answer_rows),
            len(query_rows),
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )
        return [
            [float(retrievability) for retrievability in answer_outputs]
            for answer_outputs in outputs
        ]

    def predict_retrievability_many_after_reviews_from_warm_up(
        self,
        *,
        answers: Sequence[RwkvReviewInput],
        query_inputs: Sequence[RwkvReviewInput],
    ) -> Sequence[Sequence[float]]:
        predict_many = getattr(
            self._process,
            "predict_retrievability_many_after_reviews_from_warm_up",
            None,
        )
        if not callable(predict_many):
            raise ValueError(
                "RWKV resident future retrievability prediction is unavailable"
            )

        build_start = time.monotonic()
        answer_rows = [_review_input_row(answer) for answer in answers]
        query_rows = [_review_input_row(review_input) for review_input in query_inputs]
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust resident future retrievability multi-answer batch "
            "started: answers=%s requests=%s build_elapsed_ms=%.1f",
            len(answer_rows),
            len(query_rows),
            build_elapsed_ms,
        )
        with self._locked_process():
            outputs = predict_many(answer_rows, query_rows)
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        if len(outputs) != len(answers):
            raise ValueError("RWKV resident future prediction answer count mismatch")
        if any(len(answer_outputs) != len(query_inputs) for answer_outputs in outputs):
            raise ValueError("RWKV resident future prediction count mismatch")

        logger.debug(
            "RWKV embedded Rust resident future retrievability multi-answer batch "
            "predicted: answers=%s requests=%s build_elapsed_ms=%.1f "
            "bridge_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(answer_rows),
            len(query_rows),
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )
        return [
            [float(retrievability) for retrievability in answer_outputs]
            for answer_outputs in outputs
        ]

    def supports_resident_workload_simulation(self) -> bool:
        return callable(getattr(self._process, "simulate_workload_from_warm_up", None))

    def simulate_workload(
        self,
        *,
        inputs: Sequence[tuple[int, RwkvReviewInput, int]],
        snapshot: RwkvBackendCacheSnapshot | None,
        min_dr: int,
        max_dr: int,
        target_dr_step: int,
        days_to_simulate: int,
        scheduling: _RwkvWorkloadScheduling,
        state_update_interval: int,
        review_model: object,
        progress: Callable[[int, int], None] | None = None,
    ) -> object:
        """Simulate from `snapshot`, or from the resident state when it is None."""
        simulate_workload = getattr(
            self._process,
            "simulate_workload_from_warm_up"
            if snapshot is None
            else "simulate_workload",
            None,
        )
        if not callable(simulate_workload):
            raise ValueError("RWKV Rust runtime does not support workload simulation")

        build_start = time.monotonic()
        review_inputs = [review_input for _, review_input, _ in inputs]
        rows = [_workload_input_row(review_input) for review_input in review_inputs]
        # The simulation only reads the inputs' own streams and the global state.
        snapshot_args = (
            ()
            if snapshot is None
            else (_workload_snapshot_for_review_inputs(snapshot, review_inputs),)
        )
        grade_seconds = tuple(getattr(review_model, "grade_seconds"))
        bucket_probabilities = _workload_bucket_probabilities(review_model)
        build_elapsed_ms = (time.monotonic() - build_start) * 1000
        predict_start = time.monotonic()
        logger.debug(
            "RWKV embedded Rust workload simulation bridge started: "
            "inputs=%s dr=%s..%s step=%s days=%s state_update_interval=%s "
            "build_elapsed_ms=%.1f",
            len(rows),
            min_dr,
            max_dr,
            target_dr_step,
            days_to_simulate,
            state_update_interval,
            build_elapsed_ms,
        )
        with self._locked_process():
            output = simulate_workload(
                rows,
                *snapshot_args,
                int(min_dr),
                int(max_dr),
                int(target_dr_step),
                int(days_to_simulate),
                int(scheduling.review_limit),
                int(scheduling.new_limit),
                bool(scheduling.new_cards_ignore_review_limit),
                int(scheduling.max_interval),
                int(scheduling.review_order),
                scheduling.suspend_after_lapses,
                int(state_update_interval),
                grade_seconds,
                bucket_probabilities,
                progress,
            )
        predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
        logger.debug(
            "RWKV embedded Rust workload simulation bridge finished: "
            "inputs=%s dr=%s..%s step=%s days=%s state_update_interval=%s "
            "build_elapsed_ms=%.1f "
            "bridge_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(rows),
            min_dr,
            max_dr,
            target_dr_step,
            days_to_simulate,
            state_update_interval,
            build_elapsed_ms,
            predict_elapsed_ms,
            build_elapsed_ms + predict_elapsed_ms,
        )
        return output

    def compare_workloads(
        self,
        *,
        inputs: Sequence[tuple[int, RwkvReviewInput, int]],
        background: Sequence[tuple[RwkvReviewInput, int, int, int, int]],
        request: scheduler_pb2.SimulateFsrsReviewRequest,
        input_scale: float,
        review_model: object,
        progress: Callable[[int, int], None] | None = None,
    ) -> object:
        compare = getattr(self._process, "compare_workloads_from_warm_up", None)
        if not callable(compare):
            raise ValueError(
                "RWKV Rust runtime does not support shared-learner comparisons"
            )
        rows = [
            (
                _workload_input_row(review),
                (review.card_due or 0) - (review.day_offset or 0),
                review.fsrs_memory_state,
                review.fsrs_parameters or tuple(request.params),
                review.fsrs_historical_retention or request.historical_retention or 0.9,
            )
            for _, review, _ in inputs
        ]
        with self._locked_process():
            return compare(
                rows,
                30,
                99,
                max(1, int(request.rwkv_workload_target_step)),
                int(request.days_to_simulate),
                float(request.review_limit) / input_scale,
                float(request.new_limit) / input_scale,
                bool(request.new_cards_ignore_review_limit),
                max(1, int(request.max_interval)),
                int(request.review_order),
                request.suspend_after_lapse_count
                if request.HasField("suspend_after_lapse_count")
                else None,
                int(request.rwkv_comparison.learner),
                int(request.rwkv_comparison.scenario),
                max(1, int(request.rwkv_comparison.repetitions)),
                input_scale,
                tuple(getattr(review_model, "grade_seconds")),
                _workload_bucket_probabilities(review_model),
                [
                    (_review_input_row(review), day, second, last_day, last_second)
                    for review, day, second, last_day, last_second in background
                ],
                progress,
            )

    def forecast_workload(  # noqa: PLR0913
        self,
        *,
        cards: Sequence[RwkvForecastCardInput],
        groups: Sequence[tuple[int, int, int, int, int]],
        days: int,
        paths: int,
        seed: int,
        default_review_limit: int,
        default_new_limit: int,
        new_cards_ignore_review_limit: bool,
        max_interval: int,
        review_order: int,
        suspend_after_lapses: int | None,
        state_update_interval: int,
        review_model: object,
        single_step_answers: bool = False,
        progress: Callable[[int, int], None] | None = None,
    ) -> object:
        """Forecast daily workload bands from the resident warmed state."""
        forecast = getattr(self._process, "forecast_workload_from_warm_up", None)
        if not callable(forecast):
            raise ValueError("RWKV Rust runtime does not support workload forecasts")
        rows = [
            (
                _workload_input_row(card.review_input),
                card.due_day,
                int(card.group),
                float(card.desired_retention),
                int(card.scheduler),
                card.review_input.fsrs_memory_state,
                tuple(card.review_input.fsrs_parameters),
                float(card.review_input.fsrs_historical_retention or 0.9),
            )
            for card in cards
        ]
        with self._locked_process():
            return forecast(
                rows,
                list(groups),
                int(days),
                int(paths),
                int(seed),
                int(default_review_limit),
                int(default_new_limit),
                bool(new_cards_ignore_review_limit),
                max(1, int(max_interval)),
                int(review_order),
                suspend_after_lapses,
                max(1, int(state_update_interval)),
                bool(single_step_answers),
                tuple(getattr(review_model, "grade_seconds")),
                _workload_bucket_probabilities(review_model),
                progress,
            )

    def forecast_history_predictions(
        self,
        reviews: Sequence[RwkvReviewInput],
        progress: Callable[[int, int], None] | None = None,
    ) -> list[tuple[int, float]]:
        replay = getattr(self._process, "forecast_history_predictions_packed", None)
        if not callable(replay):
            raise ValueError("RWKV runtime does not support forecast calibration")
        with self._locked_process():
            return cast(
                list[tuple[int, float]],
                replay(_packed_warm_up_reviews(reviews), progress),
            )

    def forecast_instant_workload(  # noqa: PLR0913
        self,
        *,
        cards: Sequence[RwkvForecastCardInput],
        decks: Sequence[bytes],
        deck_configs: Sequence[bytes],
        study_deck_id: int,
        instant_decks: set[int],
        timing_patterns: Sequence[Sequence[tuple[int, int]]],
        timing_pattern_success_shares: Sequence[tuple[float, float, float]],
        intervening_reviews: Mapping[int, int],
        latest_answers_today: Mapping[int, tuple[int, int]],
        days: int,
        paths: int,
        seed: int,
        today: int,
        new_cards_ignore_review_limit: bool,
        fsrs_enabled: bool,
        fsrs_learning_queues_disabled: bool,
        fsrs_short_term_with_steps_enabled: bool,
        learn_ahead_secs: int,
        day_start_secs: int,
        now_millis: int,
        same_day_allowed: bool,
        min_intervening_reviews: int,
        min_elapsed_secs: int,
        refresh_interval: int,
        candidate_refresh_enabled: bool,
        candidate_refresh_limit: int,
        precompute_next_card: bool,
        review_order: int,
        review_model: object,
        progress: Callable[[int, int], None] | None = None,
        scenario_sigma: float | None = None,
        day_progress: Callable[[int, int, Sequence[float]], None] | None = None,
        stratified_answers: bool = False,
        stratified_scale: float = 1.0,
        stratified_bias_sd: float = 0.0,
        stratified_review_variance: float = 0.0,
        review_time_model: tuple[
            float, Sequence[tuple[float, float, float, float, float] | None]
        ]
        | None = None,
    ) -> object:
        forecast = getattr(
            self._process, "forecast_instant_workload_from_warm_up", None
        )
        if not callable(forecast):
            raise ValueError("RWKV Rust runtime does not support Instant forecasts")

        def step_due_millis(card: RwkvForecastCardInput) -> int:
            review_input = card.review_input
            if review_input.review_step_due_secs is not None:
                return (review_input.review_step_due_secs - day_start_secs) * 1000
            if review_input.card_queue == 1:
                return (int(review_input.card_due or 0) - day_start_secs) * 1000
            return int(card.due_day or 0) * 86_400_000

        rows = [
            (
                _workload_input_row(card.review_input),
                int(card.due_day or 0),
                int(card.group),
                float(card.desired_retention),
                intervening_reviews.get(card.review_input.identity.card_id),
                int(card.review_input.card_queue or 0),
                step_due_millis(card),
                int(card.review_input.remaining_steps or 0),
                max(0, int(card.review_input.card_due or 0)),
                card.review_input.fsrs_memory_state,
                tuple(card.review_input.fsrs_parameters),
                bool(fsrs_enabled),
                card.group in instant_decks,
                latest_answers_today.get(card.review_input.identity.card_id),
                float(card.review_input.fsrs_historical_retention or 0.9),
            )
            for card in cards
        ]
        with self._locked_process():
            args = (
                rows,
                list(decks),
                list(deck_configs),
                int(study_deck_id),
                [list(pattern) for pattern in timing_patterns],
                list(timing_pattern_success_shares),
                int(days),
                int(paths),
                int(seed),
                int(today),
                bool(new_cards_ignore_review_limit),
                bool(fsrs_learning_queues_disabled),
                bool(fsrs_short_term_with_steps_enabled),
                int(learn_ahead_secs),
                int(now_millis),
                bool(same_day_allowed),
                int(min_intervening_reviews),
                int(min_elapsed_secs),
                int(refresh_interval),
                bool(candidate_refresh_enabled),
                int(candidate_refresh_limit),
                bool(precompute_next_card),
                int(review_order),
                tuple(getattr(review_model, "grade_seconds")),
                _workload_bucket_probabilities(review_model),
                progress,
            )
            if review_time_model is not None:
                return forecast(
                    *args,
                    scenario_sigma,
                    day_progress,
                    stratified_answers,
                    stratified_scale,
                    stratified_bias_sd,
                    stratified_review_variance,
                    review_time_model,
                )
            if stratified_answers:
                return forecast(
                    *args,
                    scenario_sigma,
                    day_progress,
                    True,
                    stratified_scale,
                    stratified_bias_sd,
                    stratified_review_variance,
                )
            if day_progress is not None:
                return forecast(*args, scenario_sigma, day_progress)
            return (
                forecast(*args, scenario_sigma)
                if scenario_sigma is not None
                else forecast(*args)
            )

    def snapshot(self, review_input: RwkvReviewInput) -> object:
        identity = review_input.identity
        with self._locked_process():
            return self._process.state_for_review(
                identity.card_id, identity.note_id, identity.deck_id, identity.preset_id
            )

    def restore(self, state: object | None) -> None:
        if state is not None:
            with self._locked_process():
                self._process.restore_state(state)

    def cache_state(self) -> bytes:
        with self._locked_process():
            return bytes(self._process.cache_state())

    def restore_cache_state(self, state: bytes) -> None:
        with self._locked_process():
            self._process.restore_cache_state(state)

    def restore_warm_up_snapshot(self, snapshot: RwkvBackendCacheSnapshot) -> None:
        restore = getattr(self._process, "restore_warm_up_snapshot", None)
        if not callable(restore):
            raise ValueError("RWKV resident-state snapshot restore is unavailable")
        with self._locked_process():
            restore(_workload_snapshot(snapshot))

    def restore_warm_up_state(
        self,
        identity: RwkvReviewIdentity,
        snapshot: RwkvReviewerStateSnapshot,
    ) -> None:
        restore = getattr(self._process, "restore_warm_up_state", None)
        if not callable(restore):
            raise ValueError("RWKV resident-state restore is unavailable")
        with self._locked_process():
            restore(
                identity.card_id,
                identity.note_id,
                identity.deck_id,
                identity.preset_id,
                _state_bytes(snapshot.card_state),
                _state_bytes(snapshot.note_state),
                _state_bytes(snapshot.deck_state),
                _state_bytes(snapshot.preset_state),
                _state_bytes(snapshot.global_state),
            )


def _review_input_row(
    review_input: RwkvReviewInput,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
]:
    identity = review_input.identity
    return (
        identity.card_id,
        identity.note_id,
        identity.deck_id,
        identity.preset_id,
        review_input.is_query,
        review_input.ease,
        review_input.duration_millis,
        review_input.card_type,
        review_input.day_offset,
        review_input.current_elapsed_days,
        review_input.current_elapsed_seconds,
        *review_input.target_retentions,
        review_input.enforce_grade_order,
    )


def _workload_input_row(
    review_input: RwkvReviewInput,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
]:
    return (
        *_review_input_row(review_input),
        review_input.interval_days,
        review_input.ease_factor,
        review_input.reps,
        review_input.lapses,
    )


def _workload_snapshot(
    snapshot: RwkvBackendCacheSnapshot,
) -> tuple[
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    bytes | None,
    bytes | None,
]:
    return (
        sorted(snapshot.card_states.items()),
        sorted(snapshot.note_states.items()),
        sorted(snapshot.deck_states.items()),
        sorted(snapshot.preset_states.items()),
        snapshot.global_state,
        snapshot.runtime_state,
    )


def _workload_snapshot_for_review_inputs(
    snapshot: RwkvBackendCacheSnapshot,
    review_inputs: Sequence[RwkvReviewInput],
) -> tuple[
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    list[tuple[int, bytes]],
    bytes | None,
    bytes | None,
]:
    card_ids = {review_input.identity.card_id for review_input in review_inputs}
    note_ids = {
        note_id
        for review_input in review_inputs
        if (note_id := review_input.identity.note_id) is not None
    }
    deck_ids = {
        deck_id
        for review_input in review_inputs
        if (deck_id := review_input.identity.deck_id) is not None
    }
    preset_ids = {
        preset_id
        for review_input in review_inputs
        if (preset_id := review_input.identity.preset_id) is not None
    }
    return (
        _selected_state_items(snapshot.card_states, card_ids),
        _selected_state_items(snapshot.note_states, note_ids),
        _selected_state_items(snapshot.deck_states, deck_ids),
        _selected_state_items(snapshot.preset_states, preset_ids),
        snapshot.global_state,
        snapshot.runtime_state,
    )


def _selected_state_items(
    states: dict[int, bytes],
    selected_ids: set[int],
) -> list[tuple[int, bytes]]:
    return [
        (state_id, states[state_id])
        for state_id in sorted(selected_ids)
        if state_id in states
    ]


def _workload_bucket_probabilities(
    review_model: object,
) -> list[tuple[int, float, float, float, float]]:
    probabilities = getattr(review_model, "bucket_probabilities")
    return [
        (int(bucket), float(again), float(hard), float(good), float(easy))
        for bucket, (again, hard, good, easy) in sorted(probabilities.items())
    ]


def _record_warm_up_predictions(
    prediction_recorder: Callable[[int, float], None],
    review_ids: Sequence[int],
    processed: int,
    predictions: Sequence[tuple[int, float]],
) -> None:
    rows = [
        (review_ids[review_index], float(retrievability))
        for index, retrievability in predictions
        if 0 <= (review_index := processed + int(index)) < len(review_ids)
    ]
    if not rows:
        return

    record_many = getattr(prediction_recorder, "record_many", None)
    if callable(record_many):
        record_many(rows)
    else:
        for review_id, retrievability in rows:
            prediction_recorder(review_id, retrievability)


def _prediction_request_row(
    request: RwkvReviewPredictionRequest,
) -> tuple[
    int,
    int | None,
    int | None,
    int | None,
    bool,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
    bytes | None,
    bytes | None,
    bytes | None,
    bytes | None,
    bytes | None,
]:
    return (
        *_review_input_row(request.review_input),
        _state_bytes(request.card_state),
        _state_bytes(request.note_state),
        _state_bytes(request.deck_state),
        _state_bytes(request.preset_state),
        _state_bytes(request.global_state),
    )


def _packed_prediction_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
) -> tuple[
    bytes,
    tuple[
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
        list[bytes | None],
    ],
]:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_PREDICTION_REQUEST_MAGIC,
            len(requests),
        )
    )
    card_states: list[bytes | None] = []
    note_states: list[bytes | None] = []
    deck_states: list[bytes | None] = []
    preset_states: list[bytes | None] = []
    global_states: list[bytes | None] = []

    for request in requests:
        payload.extend(_packed_review_input_row(request.review_input))

        card_states.append(_state_bytes(request.card_state))
        note_states.append(_state_bytes(request.note_state))
        deck_states.append(_state_bytes(request.deck_state))
        preset_states.append(_state_bytes(request.preset_state))
        global_states.append(_state_bytes(request.global_state))

    return (
        bytes(payload),
        (card_states, note_states, deck_states, preset_states, global_states),
    )


def _packed_review_input_row(
    review_input: RwkvReviewInput,
    *,
    query_day: int | None = None,
) -> bytes:
    identity = review_input.identity
    presence = 0

    def optional_i64(value: int | None, bit: int) -> int:
        nonlocal presence
        if value is None:
            return 0
        presence |= 1 << bit
        return int(value)

    def optional_f32(value: float | None, bit: int) -> float:
        nonlocal presence
        if value is None:
            return 0.0
        presence |= 1 << bit
        return float(value)

    note_id = optional_i64(identity.note_id, 0)
    deck_id = optional_i64(identity.deck_id, 1)
    preset_id = optional_i64(identity.preset_id, 2)
    if query_day is None:
        is_query = review_input.is_query
        ease_value = review_input.ease
        duration_millis_value = review_input.duration_millis
        day_offset_value = review_input.day_offset
        current_elapsed_days_value = review_input.current_elapsed_days
        current_elapsed_seconds_value = review_input.current_elapsed_seconds
        show_millis_value = review_input.show_millis
    else:
        if review_input.day_offset is None:
            raise ValueError("RWKV Memorised query input has no review day")
        elapsed_days = max(0, query_day - review_input.day_offset)
        is_query = True
        ease_value = None
        duration_millis_value = None
        day_offset_value = query_day
        current_elapsed_days_value = elapsed_days
        current_elapsed_seconds_value = elapsed_days * 86_400
        # A hypothetical query on a scheduler day has no show time of its own.
        show_millis_value = None

    ease = optional_i64(ease_value, 3)
    duration_millis = optional_i64(duration_millis_value, 4)
    card_type = optional_i64(review_input.card_type, 5)
    day_offset = optional_i64(day_offset_value, 6)
    current_elapsed_days = optional_i64(current_elapsed_days_value, 7)
    current_elapsed_seconds = optional_i64(current_elapsed_seconds_value, 8)
    target_retention_again = optional_f32(review_input.target_retentions[0], 9)
    target_retention_hard = optional_f32(review_input.target_retentions[1], 10)
    target_retention_good = optional_f32(review_input.target_retentions[2], 11)
    target_retention_easy = optional_f32(review_input.target_retentions[3], 12)
    show_millis = optional_i64(show_millis_value, 13)

    return _PACKED_PREDICTION_REQUEST_ROW.pack(
        presence,
        identity.card_id,
        note_id,
        deck_id,
        preset_id,
        1 if is_query else 0,
        ease,
        duration_millis,
        card_type,
        day_offset,
        current_elapsed_days,
        current_elapsed_seconds,
        target_retention_again,
        target_retention_hard,
        target_retention_good,
        target_retention_easy,
        1 if review_input.enforce_grade_order else 0,
        show_millis,
    )


def _packed_warm_up_reviews(reviews: Sequence[RwkvReviewInput]) -> bytes:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_WARM_UP_REVIEW_MAGIC,
            len(reviews),
        )
    )
    if isinstance(reviews, NativeReviewInputs):
        # Canonical answers carry every optional integer (bits 0–8), including
        # the -1 elapsed sentinel for a first review, no retention targets,
        # and the show time Rust computed from the revlog (bit 13).
        pack = _PACKED_PREDICTION_REQUEST_ROW.pack
        presence = 0x1FF | _PACKED_SHOW_MILLIS_PRESENT
        for row in reviews.rows:
            payload.extend(
                pack(
                    presence,
                    row.card_id,
                    row.note_id,
                    row.deck_id,
                    row.preset_id,
                    False,
                    row.ease,
                    row.duration_millis,
                    row.card_type,
                    row.day_offset,
                    row.elapsed_days,
                    row.elapsed_seconds,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    True,
                    row.show_millis,
                )
            )
    else:
        for review_input in reviews:
            payload.extend(_packed_review_input_row(review_input))
    return bytes(payload)


def _packed_memorised_query_inputs(
    review_inputs: Sequence[RwkvReviewInput],
    *,
    day: int,
) -> bytes:
    payload = bytearray(
        _PACKED_PREDICTION_REQUEST_HEADER.pack(
            _PACKED_WARM_UP_REVIEW_MAGIC,
            len(review_inputs),
        )
    )
    for review_input in review_inputs:
        payload.extend(_packed_review_input_row(review_input, query_day=day))
    return bytes(payload)


def _warmup_progress_interval(total: int) -> int:
    if total <= 0:
        return 1
    return max(1, min(1000, total // 100 or 1))


def _rust_warmup_chunk_size(total: int, *, record_predictions: bool = False) -> int:
    if not record_predictions:
        return max(1, min(total, _RUST_STATE_ONLY_WARMUP_CHUNK_SIZE))

    progress_interval = _warmup_progress_interval(total)
    if total <= _RUST_WARMUP_CHUNK_SIZE:
        return progress_interval
    return max(progress_interval, _RUST_WARMUP_CHUNK_SIZE)


def _report_warmup_progress(
    progress: RwkvWarmUpProgressCallback | None,
    *,
    processed: int,
    total: int,
) -> None:
    if progress is not None:
        progress(RwkvWarmUpProgress(processed_reviews=processed, total_reviews=total))


def _rust_prediction_row(request: RwkvReviewPredictionRequest) -> tuple:
    review_input = request.review_input
    return (
        review_input.identity.card_id,
        review_input.identity.note_id,
        review_input.identity.deck_id,
        review_input.identity.preset_id,
        review_input.is_query,
        review_input.ease,
        review_input.duration_millis,
        review_input.card_type,
        review_input.day_offset,
        review_input.current_elapsed_days,
        review_input.current_elapsed_seconds,
        *review_input.target_retentions,
        review_input.enforce_grade_order,
        _state_bytes(request.card_state),
        _state_bytes(request.note_state),
        _state_bytes(request.deck_state),
        _state_bytes(request.preset_state),
        _state_bytes(request.global_state),
    )


def _state_bytes(state: object | None) -> bytes | None:
    if state is None:
        return None
    if isinstance(state, bytes):
        return state
    raise TypeError("RWKV Rust state must be bytes")


def _whole_interval(value: float | None) -> int | None:
    return None if value is None else max(1, math.ceil(value))


def _unrounded_interval_override_from_tuple(values: object) -> RwkvIntervalOverride:
    if not isinstance(values, tuple) or len(values) != 4:
        return RwkvIntervalOverride()

    return RwkvIntervalOverride(
        again=_optional_unrounded_interval(values[0]),
        hard=_optional_unrounded_interval(values[1]),
        good=_optional_unrounded_interval(values[2]),
        easy=_optional_unrounded_interval(values[3]),
    )


def _optional_unrounded_interval(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def _button_probabilities_from_tuple(
    values: object,
) -> RwkvButtonProbabilities | None:
    if not isinstance(values, tuple) or len(values) != 4:
        return None

    probabilities = []
    for value in values:
        if not isinstance(value, int | float) or isinstance(value, bool):
            return None
        probabilities.append(float(value))

    return cast(RwkvButtonProbabilities, tuple(probabilities))


def _optional_interval(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class SrsBenchmarkReviewRowBuilder:
    def __init__(self, row_factory: Callable[[dict[str, object]], object]) -> None:
        self._row_factory = row_factory

    def row_for(self, review_input: RwkvReviewInput) -> object:
        identity = review_input.identity
        elapsed_seconds = _elapsed_seconds(review_input)
        elapsed_days = _elapsed_days(review_input, elapsed_seconds)

        return self._row_factory(
            {
                "card_id": identity.card_id,
                "note_id": identity.note_id,
                "deck_id": identity.deck_id,
                "preset_id": identity.preset_id,
                "elapsed_days": elapsed_days,
                "elapsed_seconds": elapsed_seconds,
                "day_offset": review_input.day_offset or 0,
                "duration": _duration_millis(review_input),
                "state": review_input.card_type or 0,
                "rating": review_input.ease or 1,
            }
        )


def _load_srs_benchmark_process(
    *,
    benchmark_path: Path,
    model_path: Path,
    device: str,
    dtype: str,
) -> tuple[object, Callable[[dict[str, object]], object]]:
    sys.path.insert(0, str(benchmark_path))
    _install_srs_benchmark_import_shims()
    import pandas as pd  # type: ignore[import-untyped, import-not-found]
    import torch  # type: ignore[import-not-found]
    from rwkv.run_as_rnn import RNNProcess  # type: ignore[import-not-found]

    torch_dtype = _torch_dtype(torch, dtype)
    process = RNNProcess(
        path=model_path,
        device=torch.device(device),
        dtype=torch_dtype,
    )
    process.rnn.eval()
    return (
        _SrsBenchmarkProcessAdapter(process, torch),
        lambda row: pd.Series(row, dtype="float64"),
    )


class _SrsBenchmarkProcessAdapter:
    """Keep the optional upstream runner within Anki's inference contract."""

    def __init__(self, process: object, torch: Any) -> None:
        self._process: Any = process
        self._torch = torch

    def __getattr__(self, name: str) -> Any:
        return getattr(self._process, name)

    def predict_func(self, curve: tuple[Any, Any], elapsed_seconds: int) -> Any:
        elapsed_seconds_tensor = self._torch.tensor(
            elapsed_seconds,
            device=self._process.device,
        ).view(1, 1)
        out_ahead_logits, out_w = curve
        curve_probs_raw = self._process.rnn.forgetting_curve(
            out_w, elapsed_seconds_tensor
        )
        curve_logits_raw = self._torch.log(curve_probs_raw / (1 - curve_probs_raw))
        ahead_logit_residual = _safe_srs_benchmark_interp(
            self._torch,
            self._process.rnn,
            out_ahead_logits,
            elapsed_seconds_tensor,
        )
        return self._torch.sigmoid(curve_logits_raw + ahead_logit_residual)


def _safe_srs_benchmark_interp(
    torch: Any,
    rnn: Any,
    out_ahead_logits: Any,
    elapsed_seconds: Any,
) -> Any:
    elapsed_seconds = torch.clamp(elapsed_seconds.contiguous(), min=1)
    point_space_raw = torch.exp(
        torch.linspace(
            0,
            rnn.point_spread,
            rnn.num_points,
            device=out_ahead_logits.device,
        )
    )
    point_space = 0.5 + (point_space_raw - 1) * (
        math.e ** (rnn.max_e - rnn.point_spread)
    )
    # The upstream interpolation indexes past this grid for Anki's 36,500-day
    # maximum. Clamp only the ahead residual; the forgetting curve still uses
    # the actual elapsed time.
    interpolation_elapsed_seconds = torch.minimum(elapsed_seconds, point_space[-1])
    right_idx = torch.searchsorted(point_space, interpolation_elapsed_seconds)
    right_idx = torch.clamp(right_idx, min=1, max=rnn.num_points - 1)
    left_idx = right_idx - 1
    xl, xr = point_space[left_idx], point_space[right_idx]
    yl = torch.gather(out_ahead_logits, dim=-1, index=left_idx)
    yr = torch.gather(out_ahead_logits, dim=-1, index=right_idx)
    result = 1e-5 + (1 - 2 * 1e-5) * (
        yl + (yr - yl) * (interpolation_elapsed_seconds - xl) / (xr - xl)
    )
    return result.squeeze(-1)


def _torch_dtype(torch: Any, dtype: str) -> Any:
    return {
        "float": torch.float32,
        "float32": torch.float32,
        "bfloat16": torch.bfloat16,
        "float16": torch.float16,
    }[dtype]


def _install_srs_benchmark_import_shims() -> None:
    if not _module_available("tomli"):
        try:
            import tomllib  # type: ignore[import-not-found]
        except ModuleNotFoundError:
            pass
        else:
            sys.modules["tomli"] = tomllib
    if not _module_available("lmdb"):
        sys.modules["lmdb"] = types.ModuleType("lmdb")


def _module_available(module_name: str) -> bool:
    return (
        module_name in sys.modules or importlib.util.find_spec(module_name) is not None
    )


def _elapsed_seconds(review_input: RwkvReviewInput) -> int:
    if review_input.current_elapsed_seconds is not None:
        return review_input.current_elapsed_seconds
    if review_input.current_elapsed_days is not None:
        return review_input.current_elapsed_days * 86_400
    return -1


def _elapsed_days(review_input: RwkvReviewInput, elapsed_seconds: int) -> int:
    if review_input.current_elapsed_days is not None:
        return review_input.current_elapsed_days
    if elapsed_seconds >= 0:
        return elapsed_seconds // 86_400
    return -1


def _duration_millis(review_input: RwkvReviewInput) -> float:
    if review_input.duration_millis is None:
        return 0.0
    return float(review_input.duration_millis)


_SUB_DAY_SEARCH_POINTS = (
    1 / 86_400,
    1 / 1440,
    5 / 1440,
    10 / 1440,
    20 / 1440,
    30 / 1440,
    1 / 24,
    2 / 24,
    3 / 24,
    4 / 24,
    6 / 24,
    8 / 24,
    12 / 24,
    16 / 24,
    20 / 24,
)


def _interval_search_days(max_interval_days: int) -> list[int]:
    if max_interval_days <= 30:
        return list(range(1, max_interval_days + 1))

    days = list(range(1, 31))
    day = 45
    while day < max_interval_days:
        days.append(day)
        day = int(day * 1.5)
    days.append(max_interval_days)
    return days


def _probability_as_float(probability: object) -> float:
    detach = getattr(probability, "detach", None)
    if callable(detach):
        probability = detach()

    cpu = getattr(probability, "cpu", None)
    if callable(cpu):
        probability = cpu()

    item = getattr(probability, "item", None)
    if callable(item):
        return float(item())

    return float(cast(Any, probability))
