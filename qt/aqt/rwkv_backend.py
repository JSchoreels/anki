# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""State, prediction caches and rollback for an RWKV runtime operating on review inputs."""

from __future__ import annotations

import hashlib
import inspect
import logging
import math
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from anki import scheduler_pb2
from aqt import rwkv_trace
from aqt.rwkv_cache_codec import _encode_rwkv_state_cache_history_maps
from aqt.rwkv_simulation import _RwkvSimulatorReviewModel, _RwkvWorkloadScheduling
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvCachedReviewPredictions,
    RwkvHistoricalReviewInputs,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewPredictionRequestByIndex,
    RwkvReviewRollbackBatch,
    RwkvReviewRollbackEntry,
    RwkvReviewRollbackFrame,
    RwkvReviewRuntime,
    RwkvReviewTransition,
    RwkvStashedCacheSnapshot,
    RwkvStateCacheSnapshotCallback,
    RwkvWarmUpProgress,
    RwkvWarmUpProgressCallback,
    RwkvWorkloadProgressCallback,
    _rwkv_state_update_input,
)

logger = logging.getLogger("aqt.rwkv_scheduler")


def _trace_resident_state_invalidated(reason: str, **fields: object) -> None:
    """Trace a resident-state reset. `caller` is "function<-its caller"."""
    try:
        frame = sys._getframe(1)
        parent = frame.f_back
        caller = frame.f_code.co_name
        if parent is not None:
            caller = f"{caller}<-{parent.f_code.co_name}"
        rwkv_trace.event(
            "resident_state_invalidated", reason=reason, caller=caller, **fields
        )
    except Exception:
        pass


_RWKV_REVIEW_PREDICTION_CACHE_LIMIT = 32768
_RWKV_REVIEW_UNDO_LIMIT = 30


def _rollback_frame_index(
    frames: Sequence[RwkvReviewRollbackEntry],
    counter: int,
) -> int | None:
    for index in range(len(frames) - 1, -1, -1):
        if frames[index].counter == counter:
            return index
    return None


def _rollback_entry_frames(
    entry: RwkvReviewRollbackEntry,
) -> tuple[RwkvReviewRollbackFrame, ...]:
    return entry.frames if isinstance(entry, RwkvReviewRollbackBatch) else (entry,)


def _append_bounded(
    frames: list[RwkvReviewRollbackEntry],
    frame: RwkvReviewRollbackEntry,
) -> None:
    frames.append(frame)
    del frames[:-_RWKV_REVIEW_UNDO_LIMIT]


def _runtime_state(
    runtime: RwkvReviewRuntime,
    review_input: RwkvReviewInput,
) -> object | None:
    snapshot = getattr(runtime, "snapshot", None)
    if not callable(snapshot):
        return None
    return snapshot(review_input)


def _restore_runtime_state(runtime: RwkvReviewRuntime, state: object | None) -> None:
    restore = getattr(runtime, "restore", None)
    if callable(restore):
        restore(state)


def _restore_runtime_warm_up_snapshot(
    runtime: RwkvReviewRuntime,
    snapshot: RwkvBackendCacheSnapshot,
) -> None:
    restore = getattr(runtime, "restore_warm_up_snapshot", None)
    if callable(restore):
        restore(snapshot)


def _restore_runtime_warm_up_state(
    runtime: RwkvReviewRuntime,
    identity: RwkvReviewIdentity,
    snapshot: RwkvReviewerStateSnapshot,
) -> None:
    restore = getattr(runtime, "restore_warm_up_state", None)
    if callable(restore):
        restore(identity, snapshot)


def _cacheable_state_map(states: dict[int, object | None]) -> dict[int, bytes]:
    return {
        key: state_bytes
        for key, state in states.items()
        if (state_bytes := _cacheable_state_bytes(state)) is not None
    }


def _cacheable_state_bytes(state: object | None) -> bytes | None:
    if state is None:
        return None
    if isinstance(state, bytes):
        return state
    raise TypeError(f"RWKV state cache only supports bytes, got {type(state).__name__}")


def _prediction_request_state_digest(
    request: RwkvReviewPredictionRequest,
) -> bytes | None:
    digest = hashlib.blake2b(digest_size=16)
    for state in (
        request.card_state,
        request.note_state,
        request.deck_state,
        request.preset_state,
        request.global_state,
    ):
        if state is None:
            digest.update(b"\0")
        elif isinstance(state, bytes):
            digest.update(b"\1")
            digest.update(len(state).to_bytes(8, "little"))
            digest.update(state)
        else:
            return None
    return digest.digest()


def _rwkv_warmup_progress_interval(total: int) -> int:
    if total <= 0:
        return 1
    return max(1, min(1000, total // 100 or 1))


def _report_rwkv_warmup_progress(
    progress: RwkvWarmUpProgressCallback | None,
    *,
    processed: int,
    total: int,
) -> None:
    if progress is not None:
        progress(
            RwkvWarmUpProgress(
                processed_reviews=processed,
                total_reviews=total,
            )
        )


def _callable_parameters(
    callable_object: Callable[..., Any],
) -> dict[str, inspect.Parameter]:
    try:
        return dict(inspect.signature(callable_object).parameters)
    except (TypeError, ValueError):
        return {}


def _callable_accepts_keyword(
    parameters: dict[str, inspect.Parameter],
    keyword: str,
) -> bool:
    return keyword in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _entity_state(states: dict[int, object | None], key: int | None) -> object | None:
    return states.get(key) if key is not None else None


def _set_entity_state(
    states: dict[int, object | None],
    key: int | None,
    state: object | None,
) -> None:
    if key is not None:
        states[key] = state


class RwkvBackendState:
    """Manage a single runtime independently of the reviewer and collection."""

    # Prediction cache lookups since the last clear, for the RWKV trace.
    _cache_hits = 0
    _cache_misses = 0

    def __init__(self, runtime: RwkvReviewRuntime) -> None:
        self._runtime = runtime
        self._card_states: dict[int, object | None] = {}
        self._note_states: dict[int, object | None] = {}
        self._deck_states: dict[int, object | None] = {}
        self._preset_states: dict[int, object | None] = {}
        self._global_state: object | None = None
        self._resident_state_populated = False
        self._stashed_cache_snapshot: RwkvStashedCacheSnapshot | None = None
        self._state_generation = 0
        self._undo_frames: list[RwkvReviewRollbackEntry] = []
        self._redo_frames: list[RwkvReviewRollbackEntry] = []
        self._prediction_cache: OrderedDict[
            RwkvReviewInput,
            RwkvReviewPrediction | None,
        ] = OrderedDict()
        self._curve_prediction_cache: OrderedDict[
            RwkvReviewInput,
            RwkvReviewPrediction | None,
        ] = OrderedDict()
        self._restored_curve_predictions: dict[
            int,
            RwkvReviewPrediction | None,
        ] = {}
        initial_runtime_cache_state = getattr(self._runtime, "cache_state", None)
        self._initial_runtime_state = (
            _cacheable_state_bytes(initial_runtime_cache_state())
            if callable(initial_runtime_cache_state)
            else None
        )

    def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
        if self._runtime_owns_warm_up_state():
            runtime_snapshot = getattr(self._runtime, "warm_up_snapshot", None)
            if not callable(runtime_snapshot):
                raise TypeError("RWKV resident runtime snapshot is unavailable")
            return cast(RwkvBackendCacheSnapshot, runtime_snapshot())

        runtime_cache_state = getattr(self._runtime, "cache_state", None)
        runtime_state = runtime_cache_state() if callable(runtime_cache_state) else None
        return RwkvBackendCacheSnapshot(
            card_states=_cacheable_state_map(self._card_states),
            note_states=_cacheable_state_map(self._note_states),
            deck_states=_cacheable_state_map(self._deck_states),
            preset_states=_cacheable_state_map(self._preset_states),
            global_state=_cacheable_state_bytes(self._global_state),
            runtime_state=_cacheable_state_bytes(runtime_state),
        )

    def append_cache_snapshot_binary(self, path: Path) -> None:
        append_snapshot = getattr(
            self._runtime,
            "append_warm_up_snapshot_binary",
            None,
        )
        if not self._runtime_owns_warm_up_state() or not callable(append_snapshot):
            raise TypeError("RWKV resident runtime snapshot writer is unavailable")
        append_snapshot(path)

    def supports_streaming_cache_snapshot(self) -> bool:
        return self._runtime_owns_warm_up_state() and callable(
            getattr(self._runtime, "append_warm_up_snapshot_binary", None)
        )

    def has_resident_state(self) -> bool:
        return self._resident_state_populated

    def supports_delta_state_store(self) -> bool:
        return self._runtime_owns_warm_up_state() and all(
            callable(getattr(self._runtime, method, None))
            for method in (
                "write_warm_up_state_checkpoint",
                "restore_warm_up_state_checkpoint",
            )
        )

    def write_state_cache_checkpoint(
        self,
        path: Path,
        store_generation: str,
        parent_segment_id: int | None,
        history: RwkvHistoricalReviewInputs,
        *,
        full: bool,
        durable: bool,
    ) -> int:
        writer = getattr(self._runtime, "write_warm_up_state_checkpoint", None)
        if not self.supports_delta_state_store() or not callable(writer):
            raise TypeError("RWKV resident runtime state-store writer is unavailable")
        previous_ids, previous_intervals, review_counts = (
            _encode_rwkv_state_cache_history_maps(history)
        )
        return cast(
            int,
            writer(
                path,
                store_generation,
                parent_segment_id,
                history.last_review_id,
                history.review_count,
                history.history_hash,
                history.replay_key,
                previous_ids,
                previous_intervals,
                review_counts,
                full,
                durable,
            ),
        )

    def finish_state_cache_checkpoints(self) -> None:
        finish = getattr(self._runtime, "finish_warm_up_state_checkpoints", None)
        if callable(finish):
            finish()

    def restore_state_cache_checkpoint(
        self,
        path: Path,
        store_generation: str,
        segment_id: int,
    ) -> None:
        restore = getattr(self._runtime, "restore_warm_up_state_checkpoint", None)
        if not self.supports_delta_state_store() or not callable(restore):
            raise TypeError("RWKV resident runtime state-store reader is unavailable")
        restore(path, store_generation, segment_id)
        self._clear_python_state_cache()
        self._resident_state_populated = True
        self._advance_state_generation()
        self._undo_frames.clear()
        self._redo_frames.clear()
        _trace_resident_state_invalidated("state cache restored")
        self._clear_prediction_cache("state cache restored")

    def restore_cache_snapshot(self, snapshot: RwkvBackendCacheSnapshot) -> None:
        _restore_runtime_warm_up_snapshot(self._runtime, snapshot)
        if self._runtime_owns_warm_up_state():
            self._clear_python_state_cache()
            self._resident_state_populated = bool(
                snapshot.card_states
                or snapshot.note_states
                or snapshot.deck_states
                or snapshot.preset_states
                or snapshot.global_state is not None
            )
        else:
            self._card_states = dict(snapshot.card_states)
            self._note_states = dict(snapshot.note_states)
            self._deck_states = dict(snapshot.deck_states)
            self._preset_states = dict(snapshot.preset_states)
            self._global_state = snapshot.global_state
        self._advance_state_generation()
        self._undo_frames.clear()
        self._redo_frames.clear()
        _trace_resident_state_invalidated("state cache restored")
        self._clear_prediction_cache("state cache restored")

        if snapshot.runtime_state is not None:
            restore_cache_state = getattr(self._runtime, "restore_cache_state", None)
            if callable(restore_cache_state):
                restore_cache_state(snapshot.runtime_state)

    def reset_cache_snapshot(self) -> None:
        self._clear_python_state_cache()
        self._resident_state_populated = False
        self._advance_state_generation()
        self._undo_frames.clear()
        self._redo_frames.clear()
        _trace_resident_state_invalidated("state cache reset")
        self._clear_prediction_cache("state cache reset")

        if self._initial_runtime_state is not None:
            restore_cache_state = getattr(self._runtime, "restore_cache_state", None)
            if callable(restore_cache_state):
                restore_cache_state(self._initial_runtime_state)
        reset_warm_up_state = getattr(self._runtime, "reset_warm_up_state", None)
        if callable(reset_warm_up_state):
            reset_warm_up_state()

    def supports_cache_snapshot_stash(self) -> bool:
        supports = getattr(self._runtime, "supports_warm_up_state_stash", None)
        return (
            self._runtime_owns_warm_up_state()
            and callable(supports)
            and supports() is True
        )

    def stash_cache_snapshot(
        self, *, cache_dir: Path | None = None
    ) -> RwkvStashedCacheSnapshot:
        """Move the resident state aside and reset, spilling when available.

        This replaces `cache_snapshot()` + `reset_cache_snapshot()` for
        temporary replays; `restore_stashed_cache_snapshot()` undoes it.
        """
        if not self.supports_cache_snapshot_stash():
            raise TypeError("RWKV resident runtime stash is unavailable")
        if self._stashed_cache_snapshot is not None:
            raise RuntimeError("RWKV resident state is already stashed")
        stashed = RwkvStashedCacheSnapshot(
            resident_state_populated=self._resident_state_populated,
            undo_frames=tuple(self._undo_frames),
            redo_frames=tuple(self._redo_frames),
        )
        if not self._stash_cache_snapshot_to_file(cache_dir):
            cast(Any, self._runtime).stash_warm_up_state()
        self._stashed_cache_snapshot = stashed
        try:
            self.reset_cache_snapshot()
        except BaseException:
            # The caller never receives the stash, so nothing else would put
            # the state back, and the runtime would refuse every later stash.
            self.restore_stashed_cache_snapshot(stashed)
            raise
        return stashed

    def _stash_cache_snapshot_to_file(self, cache_dir: Path | None) -> bool:
        if cache_dir is None:
            return False
        try:
            runtime = self._runtime
            locked_process = getattr(runtime, "_locked_process", None)
            with ExitStack() as stack:
                # The embedded runtime wraps rsbridge behind this process lock.
                # Older wrappers do not forward the optional spill methods.
                if callable(locked_process):
                    stack.enter_context(locked_process())
                    runtime = getattr(runtime, "_process", runtime)
                supports = getattr(runtime, "supports_warm_up_state_spill", None)
                spill = getattr(runtime, "stash_warm_up_state_to_file", None)
                if not (callable(supports) and supports() is True and callable(spill)):
                    return False
                cache_dir.mkdir(parents=True, exist_ok=True)
                path = cache_dir / "stash-spill.bin"
                path.unlink(missing_ok=True)
                spill(str(path))
            return True
        except Exception:
            logger.warning(
                "failed to spill RWKV resident state; using in-memory stash",
                exc_info=True,
            )
            return False

    def restore_stashed_cache_snapshot(
        self,
        stashed: RwkvStashedCacheSnapshot,
    ) -> None:
        try:
            cast(Any, self._runtime).restore_stashed_warm_up_state()
        except BaseException:
            try:
                runtime = self._runtime
                locked_process = getattr(runtime, "_locked_process", None)
                with ExitStack() as stack:
                    if callable(locked_process):
                        stack.enter_context(locked_process())
                        runtime = getattr(runtime, "_process", runtime)
                    discard = getattr(runtime, "discard_stashed_warm_up_state", None)
                    if callable(discard):
                        discard()
            except Exception:
                logger.warning(
                    "failed to discard RWKV resident state stash", exc_info=True
                )
            self._stashed_cache_snapshot = None
            try:
                self.reset_cache_snapshot()
            except Exception:
                logger.warning(
                    "failed to reset RWKV state after stash restore failure",
                    exc_info=True,
                )
            raise
        self._clear_python_state_cache()
        self._resident_state_populated = stashed.resident_state_populated
        self._advance_state_generation()
        self._undo_frames[:] = stashed.undo_frames
        self._redo_frames[:] = stashed.redo_frames
        _trace_resident_state_invalidated("state cache restored")
        self._clear_prediction_cache("state cache restored")
        self._stashed_cache_snapshot = None

    def warm_up(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: Callable[[int, float], None] | None = None,
        progress: RwkvWarmUpProgressCallback | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: RwkvStateCacheSnapshotCallback | None = None,
    ) -> None:
        total = len(reviews)
        snapshot_endpoints = {
            endpoint for endpoint in snapshot_after_reviews if 0 < endpoint <= total
        }
        report_every = _rwkv_warmup_progress_interval(total)
        _report_rwkv_warmup_progress(progress, processed=0, total=total)
        bulk_warm_up = getattr(self._runtime, "warm_up_reviews", None)
        bulk_parameters = (
            _callable_parameters(bulk_warm_up) if callable(bulk_warm_up) else {}
        )
        bulk_supports_snapshots = (
            snapshot_recorder is not None
            and _callable_accepts_keyword(
                bulk_parameters,
                "snapshot_after_reviews",
            )
            and _callable_accepts_keyword(bulk_parameters, "snapshot_recorder")
        )
        if (
            callable(bulk_warm_up)
            and self._can_use_runtime_bulk_warm_up()
            and (not snapshot_endpoints or bulk_supports_snapshots)
        ):
            continuing_resident_state = (
                self._runtime_owns_warm_up_state() and self._resident_state_populated
            )
            if not continuing_resident_state:
                self.reset_cache_snapshot()
            kwargs: dict[str, object] = {
                "review_ids": review_ids,
                "prediction_recorder": prediction_recorder,
                "progress": progress,
            }
            if bulk_supports_snapshots:
                kwargs["snapshot_after_reviews"] = sorted(snapshot_endpoints)
                kwargs["snapshot_recorder"] = snapshot_recorder
            if self._runtime_owns_warm_up_state() and _callable_accepts_keyword(
                bulk_parameters,
                "return_snapshot",
            ):
                kwargs["return_snapshot"] = False
            snapshot = bulk_warm_up(reviews, **kwargs)
            self._install_cache_snapshot(
                snapshot,
                resident_state_populated=continuing_resident_state or bool(reviews),
            )
            return

        for processed, review_input in enumerate(reviews, start=1):
            identity = review_input.identity
            if review_input.ease is not None:
                state = self._review_state_snapshot(
                    identity,
                    review_input,
                )
                if prediction_recorder is not None and review_ids is not None:
                    review_id = (
                        review_ids[processed - 1]
                        if processed - 1 < len(review_ids)
                        else None
                    )
                    if isinstance(review_id, int):
                        query_transition = self._runtime.review(
                            review_input=replace(
                                review_input,
                                is_query=True,
                                ease=None,
                                duration_millis=None,
                            ),
                            card_state=state.card_state,
                            note_state=state.note_state,
                            deck_state=state.deck_state,
                            preset_state=state.preset_state,
                            global_state=state.global_state,
                        )
                        prediction = getattr(query_transition, "prediction", None)
                        retrievability = getattr(
                            prediction,
                            "retrievability",
                            None,
                        )
                        if isinstance(retrievability, (int, float)) and math.isfinite(
                            retrievability
                        ):
                            prediction_recorder(review_id, retrievability)

                transition = self._runtime.review(
                    review_input=_rwkv_state_update_input(review_input),
                    card_state=state.card_state,
                    note_state=state.note_state,
                    deck_state=state.deck_state,
                    preset_state=state.preset_state,
                    global_state=state.global_state,
                )
                self._store_transition(identity, transition)

            if processed in snapshot_endpoints and snapshot_recorder is not None:
                try:
                    snapshot = self.cache_snapshot()
                except TypeError:
                    logger.debug(
                        "RWKV historical checkpoints skipped: "
                        "runtime state is not cacheable",
                    )
                    snapshot_endpoints.clear()
                else:
                    snapshot_recorder(processed, snapshot)

            if processed == total or processed % report_every == 0:
                _report_rwkv_warmup_progress(
                    progress,
                    processed=processed,
                    total=total,
                )

    def _can_use_runtime_bulk_warm_up(self) -> bool:
        if self._runtime_owns_warm_up_state():
            return True
        return (
            not self._card_states
            and not self._note_states
            and not self._deck_states
            and not self._preset_states
            and self._global_state is None
        )

    def _install_cache_snapshot(
        self,
        snapshot: RwkvBackendCacheSnapshot | None,
        *,
        resident_state_populated: bool,
    ) -> None:
        if self._runtime_owns_warm_up_state():
            self._clear_python_state_cache()
            self._resident_state_populated = resident_state_populated
        elif snapshot is None:
            raise ValueError("RWKV bulk warm-up did not return a state snapshot")
        else:
            self._card_states = dict(snapshot.card_states)
            self._note_states = dict(snapshot.note_states)
            self._deck_states = dict(snapshot.deck_states)
            self._preset_states = dict(snapshot.preset_states)
            self._global_state = snapshot.global_state
        self._advance_state_generation()
        self._undo_frames.clear()
        self._redo_frames.clear()
        _trace_resident_state_invalidated("state cache built")
        self._clear_prediction_cache("state cache built")

    def cached_review_input_predictions(
        self,
        inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    ) -> RwkvCachedReviewPredictions:
        start = time.monotonic()
        predictions: list[RwkvReviewPrediction | None] = [None] * len(inputs_by_index)
        requests_by_index: list[RwkvReviewPredictionRequestByIndex] = []
        cache_hits = 0

        for position, (index, review_input) in enumerate(inputs_by_index):
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[position] = prediction
            else:
                requests_by_index.append(
                    (
                        index,
                        self._prediction_request(
                            review_input.identity,
                            review_input,
                        ),
                    )
                )

        if cache_hits:
            logger.debug(
                "RWKV stateful input prediction cache split: inputs=%s cache_hits=%s "
                "misses=%s runtime=%s elapsed_ms=%.1f",
                len(inputs_by_index),
                cache_hits,
                len(requests_by_index),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )

        return predictions, requests_by_index, cache_hits

    def cache_review_input_predictions(
        self,
        entries: Sequence[tuple[RwkvReviewInput, RwkvReviewPrediction | None]],
    ) -> None:
        for review_input, prediction in entries:
            self._cache_prediction(review_input, prediction)

    def predict_review_requests(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[RwkvReviewPrediction | None]:
        if not requests:
            return []

        start = time.monotonic()
        predict_many = getattr(self._runtime, "predict_many", None)
        if callable(predict_many):
            logger.debug(
                "RWKV stateful request batch predict_many started: requests=%s "
                "runtime=%s",
                len(requests),
                type(self._runtime).__name__,
            )
            predictions = predict_many(requests)
            if len(predictions) != len(requests):
                raise ValueError("RWKV batch prediction count mismatch")

            for request, prediction in zip(requests, predictions, strict=True):
                self._cache_prediction(request.review_input, prediction)
                self._cache_curve_prediction(request.review_input, prediction)
            logger.debug(
                "RWKV stateful request batch predicted: requests=%s runtime=%s "
                "elapsed_ms=%.1f",
                len(requests),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )
            return predictions

        predictions = [
            self._runtime.review(
                review_input=request.review_input,
                card_state=request.card_state,
                note_state=request.note_state,
                deck_state=request.deck_state,
                preset_state=request.preset_state,
                global_state=request.global_state,
            ).prediction
            for request in requests
        ]
        for request, prediction in zip(requests, predictions, strict=True):
            self._cache_prediction(request.review_input, prediction)
            self._cache_curve_prediction(request.review_input, prediction)
        logger.debug(
            "RWKV stateful request batch predicted via per-card fallback: "
            "requests=%s runtime=%s elapsed_ms=%.1f",
            len(requests),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    def predict_retrievability_requests(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[RwkvReviewPrediction | None]:
        if not requests:
            return []

        start = time.monotonic()
        resident_predictions = self._resident_retrievability_predictions_for_requests(
            requests,
            cache_predictions=True,
        )
        if resident_predictions is not None:
            logger.debug(
                "RWKV stateful request batch predicted from resident state: "
                "requests=%s runtime=%s elapsed_ms=%.1f",
                len(requests),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )
            return resident_predictions

        predict_retrievability_many = getattr(
            self._runtime,
            "predict_retrievability_many",
            None,
        )
        if not callable(predict_retrievability_many):
            return self.predict_review_requests(requests)

        retrievabilities = predict_retrievability_many(requests)
        if len(retrievabilities) != len(requests):
            raise ValueError("RWKV retrievability batch prediction count mismatch")

        logger.debug(
            "RWKV stateful request batch predict_retrievability_many predicted: "
            "requests=%s runtime=%s elapsed_ms=%.1f",
            len(requests),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        predictions = [
            RwkvReviewPrediction(retrievability=float(retrievability))
            for retrievability in retrievabilities
        ]
        return predictions

    def predict_retrievability_inputs_from_warm_up(
        self,
        inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    ) -> Sequence[RwkvReviewPrediction | None] | None:
        cached = self.cached_retrievability_inputs_from_warm_up(inputs_by_index)
        if cached is None:
            return None

        start = time.monotonic()
        predictions, misses, cache_hits = cached
        if misses:
            batch_predictions = (
                self.predict_retrievability_inputs_from_warm_up_uncached(
                    [review_input for _, review_input in misses]
                )
            )
            if len(batch_predictions) != len(misses):
                raise ValueError(
                    "RWKV resident retrievability prediction count mismatch"
                )
            for (index, review_input), prediction in zip(
                misses,
                batch_predictions,
                strict=True,
            ):
                predictions[index] = prediction
                self._cache_prediction(review_input, prediction)

        logger.debug(
            "RWKV stateful resident retrievability inputs predicted: inputs=%s "
            "cache_hits=%s runtime_requests=%s runtime=%s elapsed_ms=%.1f",
            len(inputs_by_index),
            cache_hits,
            len(misses),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    def cached_retrievability_inputs_from_warm_up(
        self,
        inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    ) -> (
        tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewInput]],
            int,
        ]
        | None
    ):
        predict_many = getattr(
            self._runtime,
            "predict_retrievability_many_from_warm_up",
            None,
        )
        if not callable(predict_many):
            return None

        predictions: list[RwkvReviewPrediction | None] = [None] * len(inputs_by_index)
        misses: list[tuple[int, RwkvReviewInput]] = []
        cache_hits = 0
        for position, (index, review_input) in enumerate(inputs_by_index):
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[position] = prediction
            else:
                misses.append((index, review_input))

        return predictions, misses, cache_hits

    def predict_retrievability_inputs_from_warm_up_uncached(
        self,
        review_inputs: Sequence[RwkvReviewInput],
    ) -> Sequence[RwkvReviewPrediction | None]:
        if not review_inputs:
            return []

        predict_many = getattr(
            self._runtime,
            "predict_retrievability_many_from_warm_up",
            None,
        )
        if not callable(predict_many):
            raise ValueError("RWKV resident retrievability prediction is unavailable")
        retrievabilities = predict_many(review_inputs)
        return [
            RwkvReviewPrediction(retrievability=float(retrievability))
            for retrievability in retrievabilities
        ]

    def predict_review_requests_uncached(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[RwkvReviewPrediction | None]:
        if not requests:
            return []
        rwkv_trace.annotate_add("uncached_requests", len(requests))

        start = time.monotonic()
        predict_many = getattr(self._runtime, "predict_many", None)
        if callable(predict_many):
            logger.debug(
                "RWKV stateful uncached request batch predict_many started: "
                "requests=%s runtime=%s",
                len(requests),
                type(self._runtime).__name__,
            )
            predictions = predict_many(requests)
            if len(predictions) != len(requests):
                raise ValueError("RWKV batch prediction count mismatch")

            logger.debug(
                "RWKV stateful uncached request batch predicted: requests=%s "
                "runtime=%s elapsed_ms=%.1f",
                len(requests),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )
            return predictions

        predictions = [
            self._runtime.review(
                review_input=request.review_input,
                card_state=request.card_state,
                note_state=request.note_state,
                deck_state=request.deck_state,
                preset_state=request.preset_state,
                global_state=request.global_state,
            ).prediction
            for request in requests
        ]
        logger.debug(
            "RWKV stateful uncached request batch predicted via per-card fallback: "
            "requests=%s runtime=%s elapsed_ms=%.1f",
            len(requests),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    def predict_retrievability_requests_uncached(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> Sequence[RwkvReviewPrediction | None]:
        if not requests:
            return []
        rwkv_trace.annotate_add("uncached_requests", len(requests))

        start = time.monotonic()
        resident_predictions = self._resident_retrievability_predictions_for_requests(
            requests,
            cache_predictions=False,
        )
        if resident_predictions is not None:
            logger.debug(
                "RWKV stateful uncached request batch predicted from resident state: "
                "requests=%s runtime=%s elapsed_ms=%.1f",
                len(requests),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )
            return resident_predictions

        predict_retrievability_many = getattr(
            self._runtime,
            "predict_retrievability_many",
            None,
        )
        if not callable(predict_retrievability_many):
            return self.predict_review_requests_uncached(requests)

        retrievabilities = predict_retrievability_many(requests)
        if len(retrievabilities) != len(requests):
            raise ValueError("RWKV retrievability batch prediction count mismatch")

        logger.debug(
            "RWKV stateful uncached request batch predict_retrievability_many "
            "predicted: requests=%s runtime=%s elapsed_ms=%.1f",
            len(requests),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return [
            RwkvReviewPrediction(retrievability=float(retrievability))
            for retrievability in retrievabilities
        ]

    def _resident_retrievability_predictions_for_requests(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
        *,
        cache_predictions: bool,
    ) -> Sequence[RwkvReviewPrediction | None] | None:
        if not callable(
            getattr(self._runtime, "predict_retrievability_many_from_warm_up", None)
        ):
            return None
        if any(not request.review_input.is_query for request in requests):
            return None

        state_generation = self._state_generation
        for request in requests:
            if request.state_generation is not None:
                if (
                    request.state_generation != state_generation
                    or request.resident_state_digest
                    != _prediction_request_state_digest(request)
                ):
                    return None
                continue
            current_request = self._prediction_request(
                request.review_input.identity,
                request.review_input,
            )
            if request != current_request:
                return None

        predictions = self.predict_retrievability_inputs_from_warm_up_uncached(
            [request.review_input for request in requests]
        )
        if self._state_generation != state_generation:
            return None
        if cache_predictions:
            for request, prediction in zip(requests, predictions, strict=True):
                self._cache_prediction(request.review_input, prediction)
        return predictions

    def predict_retrievability_after_review(
        self,
        *,
        answer: RwkvReviewInput,
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        snapshot: RwkvBackendCacheSnapshot,
    ) -> list[tuple[int, float]] | None:
        predict_future = getattr(
            self._runtime,
            "predict_retrievability_many_after_review",
            None,
        )
        if not callable(predict_future):
            return None
        if not inputs_by_card_id:
            return []

        start = time.monotonic()
        retrievabilities = predict_future(
            answer=_rwkv_state_update_input(answer),
            query_inputs=[review_input for _, review_input in inputs_by_card_id],
            snapshot=snapshot,
        )
        if len(retrievabilities) != len(inputs_by_card_id):
            raise ValueError("RWKV future retrievability prediction count mismatch")

        scores: list[tuple[int, float]] = []
        for (card_id, _), retrievability in zip(
            inputs_by_card_id,
            retrievabilities,
            strict=True,
        ):
            value = float(retrievability)
            if not math.isfinite(value) or not 0 <= value <= 1:
                continue
            scores.append((card_id, value))

        logger.debug(
            "RWKV stateful future retrievability predicted: inputs=%s scored=%s "
            "runtime=%s elapsed_ms=%.1f",
            len(inputs_by_card_id),
            len(scores),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return scores

    def predict_retrievability_after_reviews(
        self,
        *,
        answers: Sequence[RwkvReviewInput],
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        snapshot: RwkvBackendCacheSnapshot,
    ) -> list[list[tuple[int, float]]] | None:
        predict_future = getattr(
            self._runtime,
            "predict_retrievability_many_after_reviews",
            None,
        )
        if not callable(predict_future):
            return None
        if not answers:
            return []
        if not inputs_by_card_id:
            return [[] for _ in answers]

        start = time.monotonic()
        retrievability_batches = predict_future(
            answers=[_rwkv_state_update_input(answer) for answer in answers],
            query_inputs=[review_input for _, review_input in inputs_by_card_id],
            snapshot=snapshot,
        )
        score_batches = self._future_retrievability_score_batches(
            retrievability_batches,
            answer_count=len(answers),
            inputs_by_card_id=inputs_by_card_id,
        )

        logger.debug(
            "RWKV stateful future retrievability multi-answer predicted: "
            "answers=%s inputs=%s scored=%s runtime=%s elapsed_ms=%.1f",
            len(answers),
            len(inputs_by_card_id),
            sum(len(scores) for scores in score_batches),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return score_batches

    def predict_retrievability_after_reviews_from_warm_up(
        self,
        *,
        answers: Sequence[RwkvReviewInput],
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    ) -> list[list[tuple[int, float]]] | None:
        predict_future = getattr(
            self._runtime,
            "predict_retrievability_many_after_reviews_from_warm_up",
            None,
        )
        if not callable(predict_future):
            return None
        if not answers:
            return []
        if not inputs_by_card_id:
            return [[] for _ in answers]

        start = time.monotonic()
        retrievability_batches = predict_future(
            answers=[_rwkv_state_update_input(answer) for answer in answers],
            query_inputs=[review_input for _, review_input in inputs_by_card_id],
        )
        score_batches = self._future_retrievability_score_batches(
            retrievability_batches,
            answer_count=len(answers),
            inputs_by_card_id=inputs_by_card_id,
        )
        logger.debug(
            "RWKV stateful resident future retrievability multi-answer predicted: "
            "answers=%s inputs=%s scored=%s runtime=%s elapsed_ms=%.1f",
            len(answers),
            len(inputs_by_card_id),
            sum(len(scores) for scores in score_batches),
            type(self._runtime).__name__,
            (time.monotonic() - start) * 1000,
        )
        return score_batches

    @staticmethod
    def _future_retrievability_score_batches(
        retrievability_batches: Sequence[Sequence[float]],
        *,
        answer_count: int,
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    ) -> list[list[tuple[int, float]]]:
        if len(retrievability_batches) != answer_count:
            raise ValueError("RWKV future retrievability answer count mismatch")
        if any(
            len(retrievabilities) != len(inputs_by_card_id)
            for retrievabilities in retrievability_batches
        ):
            raise ValueError("RWKV future retrievability prediction count mismatch")

        score_batches: list[list[tuple[int, float]]] = []
        for retrievabilities in retrievability_batches:
            scores: list[tuple[int, float]] = []
            for (card_id, _), retrievability in zip(
                inputs_by_card_id,
                retrievabilities,
                strict=True,
            ):
                value = float(retrievability)
                if math.isfinite(value) and 0 <= value <= 1:
                    scores.append((card_id, value))
            score_batches.append(scores)
        return score_batches

    def supports_resident_workload_simulation(self) -> bool:
        supports = getattr(self._runtime, "supports_resident_workload_simulation", None)
        return (
            self._runtime_owns_warm_up_state()
            and callable(supports)
            and bool(supports())
        )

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
        review_model: _RwkvSimulatorReviewModel,
        progress: RwkvWorkloadProgressCallback | None = None,
    ) -> object | None:
        """Simulate from `snapshot`, or from the resident state when it is None."""
        simulate_workload = getattr(self._runtime, "simulate_workload", None)
        if not callable(simulate_workload):
            return None
        return simulate_workload(
            inputs=inputs,
            snapshot=snapshot,
            min_dr=min_dr,
            max_dr=max_dr,
            target_dr_step=target_dr_step,
            days_to_simulate=days_to_simulate,
            scheduling=scheduling,
            state_update_interval=state_update_interval,
            review_model=review_model,
            progress=progress,
        )

    def forecast_workload(self, **kwargs: Any) -> object:
        """Forecast daily workload bands from the resident warmed state."""
        forecast = getattr(self._runtime, "forecast_workload", None)
        if not self._runtime_owns_warm_up_state() or not callable(forecast):
            raise ValueError("RWKV backend does not support workload forecasts")
        return forecast(**kwargs)

    def forecast_instant_workload(self, **kwargs: Any) -> object:
        """Forecast with the Instant model and recorded review timing."""
        forecast = getattr(self._runtime, "forecast_instant_workload", None)
        if not self._runtime_owns_warm_up_state() or not callable(forecast):
            raise ValueError("RWKV backend does not support Instant forecasts")
        return forecast(**kwargs)

    def forecast_history_predictions(self, **kwargs: Any) -> list[tuple[int, float]]:
        """Replay calibration history without changing the resident state."""
        replay = getattr(self._runtime, "forecast_history_predictions", None)
        if not self._runtime_owns_warm_up_state() or not callable(replay):
            raise ValueError("RWKV backend does not support forecast calibration")
        return cast(list[tuple[int, float]], replay(**kwargs))

    def compare_workloads(
        self,
        *,
        inputs: Sequence[tuple[int, RwkvReviewInput, int]],
        background: Sequence[tuple[RwkvReviewInput, int, int, int, int]],
        request: scheduler_pb2.SimulateFsrsReviewRequest,
        input_scale: float,
        review_model: _RwkvSimulatorReviewModel,
        progress: RwkvWorkloadProgressCallback | None = None,
    ) -> object:
        compare = getattr(self._runtime, "compare_workloads", None)
        if not self._runtime_owns_warm_up_state() or not callable(compare):
            raise ValueError("RWKV backend does not support shared-learner comparisons")
        return compare(
            inputs=inputs,
            background=background,
            request=request,
            input_scale=input_scale,
            review_model=review_model,
            progress=progress,
        )

    def review_input_answered(self, review_input: RwkvReviewInput) -> None:
        if review_input.ease is None:
            return

        self._apply_answered_review_input(review_input)

    def _apply_answered_review_input(
        self,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewRollbackFrame:
        if review_input.ease is None:
            raise ValueError("answered RWKV input is missing an ease")

        review_input = _rwkv_state_update_input(review_input)
        identity = review_input.identity
        snapshot_start = time.perf_counter()
        before = self._snapshot(identity, review_input)
        snapshot_ms = rwkv_trace.ms_since(snapshot_start)
        before_curve_prediction = self._curve_prediction_for_card(identity.card_id)
        review_start = time.perf_counter()
        transition = self._runtime.review(
            review_input=review_input,
            card_state=before.card_state,
            note_state=before.note_state,
            deck_state=before.deck_state,
            preset_state=before.preset_state,
            global_state=before.global_state,
        )
        review_ms = rwkv_trace.ms_since(review_start)
        self._store_transition(identity, transition)
        snapshot_start = time.perf_counter()
        after = self._snapshot(identity, review_input)
        rwkv_trace.annotate(
            review_ms=review_ms,
            snapshot_ms=round(snapshot_ms + rwkv_trace.ms_since(snapshot_start), 2),
        )
        return RwkvReviewRollbackFrame(
            counter=0,
            identity=identity,
            before=before,
            after=after,
            before_curve_prediction=before_curve_prediction,
        )

    def answer_undone(
        self,
        counter: int,
        next_counter: int | None,
    ) -> int | list[int] | None:
        return self._traced_rewind(
            "state_rewind", self._answer_undone, counter, next_counter
        )

    def answer_redone(
        self,
        counter: int,
        next_counter: int | None,
    ) -> int | list[int] | None:
        return self._traced_rewind(
            "state_replay", self._answer_redone, counter, next_counter
        )

    def _traced_rewind(
        self,
        name: str,
        handler: Callable[[int, int | None], int | list[int] | None],
        counter: int,
        next_counter: int | None,
    ) -> int | list[int] | None:
        with rwkv_trace.span(
            name, counter=counter, gen_before=self._state_generation
        ) as trace:
            result = handler(counter, next_counter)
            trace["frame_found"] = result is not None
            trace["gen_after"] = self._state_generation
            trace["card_ids"] = (
                []
                if result is None
                else (result[:20] if isinstance(result, list) else [result])
            )
            return result

    def _answer_undone(
        self,
        counter: int,
        next_counter: int | None,
    ) -> int | list[int] | None:
        index = _rollback_frame_index(self._undo_frames, counter)
        if index is None:
            return None

        entry = self._undo_frames.pop(index)
        frames = _rollback_entry_frames(entry)
        for frame in reversed(frames):
            self._restore_snapshot(frame.identity, frame.before)
        for frame in frames:
            self._restore_curve_prediction(frame.before_curve_prediction)
        _append_bounded(
            self._redo_frames,
            replace(
                entry, counter=next_counter if next_counter is not None else counter
            ),
        )
        card_ids = [frame.identity.card_id for frame in frames]
        return card_ids if isinstance(entry, RwkvReviewRollbackBatch) else card_ids[0]

    def _answer_redone(
        self,
        counter: int,
        next_counter: int | None,
    ) -> int | list[int] | None:
        index = _rollback_frame_index(self._redo_frames, counter)
        if index is None:
            return None

        entry = self._redo_frames.pop(index)
        frames = _rollback_entry_frames(entry)
        for frame in frames:
            self._restore_snapshot(frame.identity, frame.after)
        _append_bounded(
            self._undo_frames,
            replace(
                entry, counter=next_counter if next_counter is not None else counter
            ),
        )
        card_ids = [frame.identity.card_id for frame in frames]
        return card_ids if isinstance(entry, RwkvReviewRollbackBatch) else card_ids[0]

    def _store_transition(
        self,
        identity: RwkvReviewIdentity,
        transition: RwkvReviewTransition,
    ) -> None:
        if self._runtime_owns_warm_up_state():
            self._resident_state_populated = True
        else:
            self._card_states[identity.card_id] = transition.card_state
            _set_entity_state(
                self._note_states, identity.note_id, transition.note_state
            )
            _set_entity_state(
                self._deck_states, identity.deck_id, transition.deck_state
            )
            _set_entity_state(
                self._preset_states,
                identity.preset_id,
                transition.preset_state,
            )
            self._global_state = transition.global_state
        self._advance_state_generation()
        self._clear_prediction_cache("review state advanced")

    def _snapshot(
        self,
        identity: RwkvReviewIdentity,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewerStateSnapshot:
        return replace(
            self._review_state_snapshot(identity, review_input),
            runtime_state=_runtime_state(self._runtime, review_input),
        )

    def _restore_snapshot(
        self,
        identity: RwkvReviewIdentity,
        snapshot: RwkvReviewerStateSnapshot,
    ) -> None:
        if self._runtime_owns_warm_up_state():
            self._resident_state_populated = True
        else:
            self._card_states[identity.card_id] = snapshot.card_state
            _set_entity_state(self._note_states, identity.note_id, snapshot.note_state)
            _set_entity_state(self._deck_states, identity.deck_id, snapshot.deck_state)
            _set_entity_state(
                self._preset_states,
                identity.preset_id,
                snapshot.preset_state,
            )
            self._global_state = snapshot.global_state
        _restore_runtime_state(self._runtime, snapshot.runtime_state)
        _restore_runtime_warm_up_state(self._runtime, identity, snapshot)
        self._advance_state_generation()
        self._clear_prediction_cache("review state restored")

    def state_generation(self) -> int:
        return self._state_generation

    def _advance_state_generation(self) -> None:
        self._state_generation += 1

    def has_answer_time_head(self) -> bool:
        has_head = getattr(self._runtime, "has_answer_time_head", None)
        return bool(has_head()) if callable(has_head) else False

    def fit_answer_time_recalibration(
        self,
        reviews: Sequence[RwkvReviewInput],
        today: int,
    ) -> tuple[float, ...] | None:
        """Fit the rolling recalibration of the timed answer-time
        probabilities (SM175) on a private replay of `reviews` (the whole
        canonical history) for today's 7-day block; later answer-time
        predictions use it. Never changes the reviewer's state."""
        fit = getattr(self._runtime, "fit_answer_time_recalibration", None)
        if not callable(fit) or not self.has_answer_time_head():
            return None
        encoded = fit(reviews, today)
        return None if encoded is None else tuple(float(value) for value in encoded)

    def _prediction_request(
        self,
        identity: RwkvReviewIdentity,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewPredictionRequest:
        state = self._review_state_snapshot(identity, review_input)
        resident_state = self._runtime_owns_warm_up_state()
        request = RwkvReviewPredictionRequest(
            review_input=review_input,
            card_state=state.card_state,
            note_state=state.note_state,
            deck_state=state.deck_state,
            preset_state=state.preset_state,
            global_state=state.global_state,
            state_generation=self._state_generation if resident_state else None,
        )
        if not resident_state:
            return request
        return replace(
            request,
            resident_state_digest=_prediction_request_state_digest(request),
        )

    def _review_state_snapshot(
        self,
        identity: RwkvReviewIdentity,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewerStateSnapshot:
        if self._runtime_owns_warm_up_state():
            runtime_state = getattr(self._runtime, "warm_up_state", None)
            if not callable(runtime_state):
                raise TypeError("RWKV resident runtime state is unavailable")
            return cast(RwkvReviewerStateSnapshot, runtime_state(review_input))

        return RwkvReviewerStateSnapshot(
            card_state=self._card_states.get(identity.card_id),
            note_state=_entity_state(self._note_states, identity.note_id),
            deck_state=_entity_state(self._deck_states, identity.deck_id),
            preset_state=_entity_state(self._preset_states, identity.preset_id),
            global_state=self._global_state,
        )

    def _runtime_owns_warm_up_state(self) -> bool:
        return getattr(self._runtime, "resident_warm_up_state", False) is True

    def _clear_python_state_cache(self) -> None:
        self._card_states.clear()
        self._note_states.clear()
        self._deck_states.clear()
        self._preset_states.clear()
        self._global_state = None

    def _cached_prediction(
        self,
        review_input: RwkvReviewInput,
    ) -> tuple[bool, RwkvReviewPrediction | None]:
        try:
            prediction = self._prediction_cache[review_input]
        except KeyError:
            self._cache_misses += 1
            return False, None

        self._cache_hits += 1

        self._prediction_cache.move_to_end(review_input)
        return True, prediction

    def _cached_curve_prediction(
        self,
        review_input: RwkvReviewInput,
    ) -> tuple[bool, RwkvReviewPrediction | None]:
        try:
            prediction = self._curve_prediction_cache[review_input]
        except KeyError:
            self._cache_misses += 1
            return False, None

        self._cache_hits += 1

        self._curve_prediction_cache.move_to_end(review_input)
        return True, prediction

    def _cache_prediction(
        self,
        review_input: RwkvReviewInput,
        prediction: RwkvReviewPrediction | None,
    ) -> None:
        self._prediction_cache[review_input] = prediction
        self._prediction_cache.move_to_end(review_input)
        while len(self._prediction_cache) > _RWKV_REVIEW_PREDICTION_CACHE_LIMIT:
            self._prediction_cache.popitem(last=False)

    def _cache_curve_prediction(
        self,
        review_input: RwkvReviewInput,
        prediction: RwkvReviewPrediction | None,
    ) -> None:
        self._curve_prediction_cache[review_input] = prediction
        self._curve_prediction_cache.move_to_end(review_input)
        while len(self._curve_prediction_cache) > _RWKV_REVIEW_PREDICTION_CACHE_LIMIT:
            self._curve_prediction_cache.popitem(last=False)

    def _curve_prediction_for_card(
        self,
        card_id: int,
    ) -> tuple[RwkvReviewInput, RwkvReviewPrediction | None] | None:
        for review_input, prediction in reversed(self._curve_prediction_cache.items()):
            if review_input.identity.card_id == card_id:
                return review_input, prediction
        return None

    def _restore_curve_prediction(
        self,
        entry: tuple[RwkvReviewInput, RwkvReviewPrediction | None] | None,
    ) -> None:
        if entry is None:
            return
        review_input, prediction = entry
        self._cache_prediction(review_input, prediction)
        self._cache_curve_prediction(review_input, prediction)
        self._restored_curve_predictions[review_input.identity.card_id] = prediction

    def _clear_prediction_cache(self, reason: str) -> None:
        cached_entries = (
            len(self._prediction_cache)
            + len(self._curve_prediction_cache)
            + len(self._restored_curve_predictions)
        )
        if cached_entries:
            logger.debug(
                "RWKV stateful prediction cache cleared: reason=%s entries=%s "
                "runtime=%s",
                reason,
                cached_entries,
                type(self._runtime).__name__,
            )
        rwkv_trace.event(
            "prediction_cache_cleared",
            reason=reason,
            entries=cached_entries,
            hits=self._cache_hits,
            misses=self._cache_misses,
        )
        self._cache_hits = 0
        self._cache_misses = 0
        self._prediction_cache.clear()
        self._curve_prediction_cache.clear()
        self._restored_curve_predictions.clear()
