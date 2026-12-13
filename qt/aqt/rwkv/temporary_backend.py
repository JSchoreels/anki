# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Claim and restore the reviewer backend for isolated operations."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from aqt.rwkv import (
    backend_access,
    common,
    constants,
    queue_context,
    queue_publish,
    runtime_state,
    state_cache,
)
from aqt.rwkv.common import _T, logger
from aqt.rwkv_types import RwkvResidentStateIdentity, RwkvReviewerBackend


@dataclass(frozen=True)
class _ReviewerBackendTemporaryOperation:
    reviewer: object
    backend: RwkvReviewerBackend
    key: tuple[int, int]
    generation: int
    previous_state_present: bool
    previous_identity: RwkvResidentStateIdentity | None

    def is_current(self) -> bool:
        return backend_access._reviewer_backend_warmup_is_current(
            self.reviewer,
            self.backend,
            self.key,
            self.generation,
        )

    def require_current(self) -> None:
        backend_access._require_reviewer_backend_warmup_current(self.is_current)


def _claim_reviewer_backend_temporary_operation(
    reviewer: object,
    backend: RwkvReviewerBackend,
) -> _ReviewerBackendTemporaryOperation | None:
    context = backend_access._reviewer_backend_warmup_context(reviewer)
    if context is None or context[0] is not backend:
        return None
    key = context[1]

    with runtime_state._reviewer_backend_state_lock:
        if (
            runtime_state._reviewer_backend is not backend
            or key in runtime_state._reviewer_backend_warmup_pending_generations
        ):
            return None

    runtime_state._reviewer_backend_execution_lock.acquire()
    claimed = False
    try:
        with runtime_state._reviewer_backend_state_lock:
            col = common._collection(reviewer)
            if (
                runtime_state._reviewer_backend is not backend
                or col is None
                or getattr(col, "db", None) is None
                or key != (id(backend), id(col))
                or key in runtime_state._reviewer_backend_warmup_pending_generations
            ):
                return None
            generation = runtime_state._reviewer_backend_warmup_generations.get(key, 0)
            previous_state_present = (
                key in runtime_state._reviewer_backend_warmup_states
            )
            previous_identity = runtime_state._reviewer_backend_warmup_states.pop(
                key, None
            )
            runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
            backend_access._mark_reviewer_backend_warmup_pending(key, generation)
            runtime_state._reviewer_backend_temporary_operation_keys.add(key)

        claimed = True
        return _ReviewerBackendTemporaryOperation(
            reviewer=reviewer,
            backend=backend,
            key=key,
            generation=generation,
            previous_state_present=previous_state_present,
            previous_identity=previous_identity,
        )
    finally:
        if not claimed:
            runtime_state._reviewer_backend_execution_lock.release()


def _finish_reviewer_backend_temporary_operation(
    operation: _ReviewerBackendTemporaryOperation,
    *,
    restored: bool,
) -> None:
    discard_queue_scores = False
    with runtime_state._reviewer_backend_state_lock:
        if not restored:
            backend_access._drop_reviewer_backend_revalidation_candidates(
                operation.backend
            )
        col = common._collection(operation.reviewer)
        current = (
            runtime_state._reviewer_backend is operation.backend
            and col is not None
            and getattr(col, "db", None) is not None
            and operation.key == (id(operation.backend), id(col))
            and runtime_state._reviewer_backend_warmup_generations.get(operation.key, 0)
            == operation.generation
            and runtime_state._reviewer_backend_warmup_pending_generations.get(
                operation.key
            )
            == operation.generation
        )
        if current and restored and operation.previous_state_present:
            runtime_state._reviewer_backend_warmup_states[operation.key] = (
                operation.previous_identity
            )
            if operation.previous_identity is not None:
                runtime_state._rwkv_memorised_history_identity_cache[operation.key] = (
                    operation.generation,
                    operation.previous_identity,
                )
            else:
                runtime_state._rwkv_memorised_history_identity_cache.pop(
                    operation.key, None
                )
        elif current:
            runtime_state._reviewer_backend_warmup_states.pop(operation.key, None)
            runtime_state._rwkv_memorised_history_identity_cache.pop(
                operation.key, None
            )
            queue_context._clear_rwkv_review_queue_score_cache()
            discard_queue_scores = True
        backend_access._finish_reviewer_backend_warmup(
            operation.key, operation.generation
        )
    if discard_queue_scores:
        try:
            queue_publish._clear_rwkv_review_queue_scores(operation.reviewer)
        except Exception:
            logger.exception(
                "failed to clear RWKV queue scores after temporary state loss"
            )


def _end_reviewer_backend_temporary_operation_hold(
    operation: _ReviewerBackendTemporaryOperation,
) -> tuple[object, str, bool] | None:
    """Release the operation's key; return a recovery deferred meanwhile."""

    mw = getattr(operation.reviewer, "mw", None)
    with runtime_state._reviewer_backend_state_lock:
        runtime_state._reviewer_backend_temporary_operation_keys.discard(operation.key)
        deferred = getattr(mw, constants._RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
        if deferred is None:
            return None
        setattr(mw, constants._RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
    reason, allow_during_review = deferred
    return mw, reason, allow_during_review


def _reissue_deferred_rwkv_state_recovery(
    mw: object,
    reason: str,
    allow_during_review: bool,
) -> None:
    def reissue() -> None:
        logger.info(
            "RWKV state recovery re-requested after temporary operation: reason=%s",
            reason,
        )
        state_cache._request_rwkv_state_cache_recovery(
            mw,
            reason=reason,
            allow_during_review=allow_during_review,
            refresh_when_ready=True,
        )

    try:
        common._run_on_main(mw, reissue)
    except Exception:
        logger.exception(
            "failed to re-request deferred RWKV state recovery: reason=%s", reason
        )


@contextmanager
def _temporary_reviewer_backend_operation(
    reviewer: object,
    backend: RwkvReviewerBackend,
    *,
    cache_snapshot: Callable[[], _T],
    restore_cache_snapshot: Callable[[_T], object],
    restore_required: Callable[[], bool] | None = None,
) -> Iterator[tuple[_ReviewerBackendTemporaryOperation, _T] | None]:
    operation = _claim_reviewer_backend_temporary_operation(reviewer, backend)
    if operation is None:
        yield None
        return

    snapshots: list[_T] = []
    state_safe = False
    previous_prediction_backend = getattr(
        runtime_state._reviewer_backend_prediction_local,
        "backend",
        None,
    )
    runtime_state._reviewer_backend_prediction_local.backend = backend
    try:
        operation.require_current()
        snapshots.append(cache_snapshot())
        operation.require_current()
        yield operation, snapshots[0]
    finally:
        try:
            should_restore = restore_required is None or restore_required()
            if snapshots and should_restore:
                restore_cache_snapshot(snapshots[0])
                state_safe = True
            elif snapshots:
                state_safe = True
        finally:
            try:
                _finish_reviewer_backend_temporary_operation(
                    operation,
                    restored=state_safe,
                )
            finally:
                deferred_recovery = None
                try:
                    deferred_recovery = _end_reviewer_backend_temporary_operation_hold(
                        operation
                    )
                finally:
                    try:
                        runtime_state._reviewer_backend_execution_lock.release()
                    finally:
                        if previous_prediction_backend is None:
                            delattr(
                                runtime_state._reviewer_backend_prediction_local,
                                "backend",
                            )
                        else:
                            runtime_state._reviewer_backend_prediction_local.backend = (
                                previous_prediction_backend
                            )
                        if deferred_recovery is not None:
                            _reissue_deferred_rwkv_state_recovery(*deferred_recovery)
