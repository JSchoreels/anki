# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Control backend access, ownership, generations and readiness."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import NoReturn

from aqt.rwkv import common, constants, input_rows, queue_context, runtime_state
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewQueueContext,
    _ReviewerBackendMutationContext,
    _ReviewerBackendPredictionAborted,
    _ReviewerBackendPredictionBusy,
    _ReviewerBackendPredictionStateToken,
    _ReviewerBackendWarmupInvalidated,
)
from aqt.rwkv_backend import _trace_resident_state_invalidated
from aqt.rwkv_types import RwkvResidentStateIdentity, RwkvReviewerBackend


@contextmanager
def _rwkv_exclusive_replay() -> Iterator[None]:
    """Give heavy replays priority over the isolated Memorised runtime."""

    with runtime_state._rwkv_heavy_replay_condition:
        runtime_state._rwkv_active_heavy_replays += 1
    try:
        yield
    finally:
        with runtime_state._rwkv_heavy_replay_condition:
            runtime_state._rwkv_active_heavy_replays -= 1
            runtime_state._rwkv_heavy_replay_condition.notify_all()


def _rwkv_heavy_replay_active() -> bool:
    with runtime_state._rwkv_heavy_replay_condition:
        return runtime_state._rwkv_active_heavy_replays > 0


def _request_rwkv_status_refresh(
    *, mw: object | None = None, key: tuple[int, int] | None = None
) -> None:
    """Queue a check, never run UI hooks under a scheduler lock or on a worker."""
    if mw is None:
        import aqt

        mw = aqt.mw
    if key is not None and key[1] != id(getattr(mw, "col", None)):
        return
    if monitor := getattr(mw, "rwkv_status", None):
        monitor.request_refresh()


def set_reviewer_backend(
    backend: RwkvReviewerBackend | None,
) -> RwkvReviewerBackend | None:
    with runtime_state.lifecycle.lock:
        previous = runtime_state._reviewer_backend
        _invalidate_all_reviewer_backend_runtime_state_locked("backend assignment")
        runtime_state._reviewer_backend = backend

    _request_rwkv_status_refresh()
    return previous


def _capture_reviewer_backend_mutation_context(
    reviewer: object,
) -> _ReviewerBackendMutationContext | None:
    collection_owner = getattr(reviewer, "mw", None)
    collection = common._collection(reviewer)
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        if backend is None:
            return None
        return _ReviewerBackendMutationContext(
            backend=backend,
            backend_assignment_generation=runtime_state._reviewer_backend_assignment_generation,
            collection_owner=collection_owner,
            collection=collection,
            collection_backend=getattr(collection, "_backend", None),
        )


def _reviewer_backend_mutation_context_is_current(
    context: _ReviewerBackendMutationContext,
    reviewer: object,
) -> bool:
    with runtime_state.lifecycle.lock:
        return (
            runtime_state._reviewer_backend is context.backend
            and runtime_state._reviewer_backend_assignment_generation
            == context.backend_assignment_generation
            and getattr(reviewer, "mw", None) is context.collection_owner
            and common._collection(reviewer) is context.collection
            and getattr(context.collection, "_backend", None)
            is context.collection_backend
        )


def _invalidate_all_reviewer_backend_runtime_state_locked(reason: str) -> None:
    count = runtime_state.lifecycle.reset()
    runtime_state._reviewer_backend_assignment_generation += 1
    runtime_state._resolved_preset_id_cache.clear()
    queue_context._clear_rwkv_review_queue_score_cache()
    input_rows._rwkv_review_input_batch_module_cache.clear()
    input_rows._cached_rwkv_queue_input.cache_clear()
    runtime_state._rwkv_review_queue_collection_key = None
    with runtime_state._rwkv_score_prewarm_lock:
        runtime_state._rwkv_score_prewarm_in_flight.clear()
    runtime_state._rwkv_collection_mutation_undo_entries.clear()
    runtime_state._rwkv_collection_mutation_redo_entries.clear()
    runtime_state._clear_rwkv_forecast_replay_cache()
    _trace_resident_state_invalidated("all runtime state", keys=count)
    if count:
        logger.info("RWKV runtime reset: reason=%s keys=%s", reason, count)


def end_rwkv_profile_session() -> None:
    """Retire the closed collection while keeping its model reusable."""
    with runtime_state.lifecycle.lock:
        _invalidate_all_reviewer_backend_runtime_state_locked("profile close")


def _invalidate_reviewer_backend_runtime_state_for_profile_open() -> None:
    with runtime_state.lifecycle.lock:
        _invalidate_all_reviewer_backend_runtime_state_locked("profile open")
        runtime_state._rwkv_startup_prompt_shown = False


def _mark_reviewer_backend_warmup_pending(
    key: tuple[int, int], generation: int
) -> None:
    """The caller holds the state lock and has claimed this generation."""
    runtime_state.lifecycle.begin(key, generation)
    _request_rwkv_status_refresh(key=key)


def _finish_reviewer_backend_warmup(
    key: tuple[int, int],
    generation: int,
) -> None:
    if runtime_state.lifecycle.finish(key, generation):
        _request_rwkv_status_refresh(key=key)


def _reviewer_backend_warmup_is_current(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    generation: int,
) -> bool:
    with runtime_state.lifecycle.lock:
        col = common._collection(reviewer)
        return (
            runtime_state._reviewer_backend is backend
            and col is not None
            and getattr(col, "db", None) is not None
            and key == (id(backend), id(col))
            and runtime_state.lifecycle.owns_claim(key, generation)
        )


def _require_reviewer_backend_warmup_current(
    is_current: Callable[[], bool],
) -> None:
    if not is_current():
        raise _ReviewerBackendWarmupInvalidated


@dataclass
class _BackendWaitBudget:
    """Share a limit on execution lock contention across one request."""

    remaining_seconds: float

    def acquire_execution_lock(self) -> bool:
        lock = runtime_state.lifecycle.execution_lock
        if lock.acquire(blocking=False):
            return True
        if self.remaining_seconds <= 0:
            return False
        start = time.monotonic()
        acquired = lock.acquire(timeout=self.remaining_seconds)
        waited = time.monotonic() - start
        self.remaining_seconds = max(0.0, self.remaining_seconds - waited)
        return acquired


@contextmanager
def _try_reviewer_backend_prediction_access(
    *,
    expected_backend: RwkvReviewerBackend | None = None,
    expected_backend_assignment_generation: int | None = None,
    expected_state_generation: int | None = None,
    expected_resident_state_key: tuple[int, int] | None = None,
    expected_resident_state_generation: int | None = None,
    expected_state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_access: bool = False,
    raise_on_busy: bool = False,
    wait_timeout_seconds: float | None = None,
    wait_budget: _BackendWaitBudget | None = None,
) -> Iterator[RwkvReviewerBackend | None]:
    """Claim access to resident backend state for prediction."""

    inherited_backend = getattr(
        runtime_state._reviewer_backend_prediction_local,
        "backend",
        None,
    )
    if expected_state_token is not None:
        expected_backend = expected_state_token.backend
    requested_backend = (
        expected_backend if expected_backend is not None else inherited_backend
    )
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
    if backend is None or (
        requested_backend is not None and backend is not requested_backend
    ):
        yield None
        return
    if wait_budget is not None:
        acquired = wait_budget.acquire_execution_lock()
    elif wait_timeout_seconds is not None:
        acquired = runtime_state.lifecycle.execution_lock.acquire(
            timeout=wait_timeout_seconds
        )
    else:
        acquired = runtime_state.lifecycle.execution_lock.acquire(
            blocking=wait_for_access
        )
    if not acquired:
        if raise_on_busy:
            raise _ReviewerBackendPredictionBusy
        yield None
        return

    try:
        if not _reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(
                expected_backend_assignment_generation
            ),
            expected_state_generation=expected_state_generation,
            expected_resident_state_key=expected_resident_state_key,
            expected_resident_state_generation=expected_resident_state_generation,
            expected_state_token=expected_state_token,
        ):
            yield None
            return
        previous_backend = inherited_backend
        runtime_state._reviewer_backend_prediction_local.backend = backend
        try:
            yield backend
        finally:
            if previous_backend is None:
                delattr(runtime_state._reviewer_backend_prediction_local, "backend")
            else:
                runtime_state._reviewer_backend_prediction_local.backend = (
                    previous_backend
                )
    finally:
        runtime_state.lifecycle.execution_lock.release()


def _reviewer_backend_prediction_access_is_current(
    backend: RwkvReviewerBackend,
    *,
    expected_backend_assignment_generation: int | None = None,
    expected_state_generation: int | None = None,
    expected_resident_state_key: tuple[int, int] | None = None,
    expected_resident_state_generation: int | None = None,
    expected_state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> bool:
    if expected_state_token is not None:
        if backend is not expected_state_token.backend:
            return False
        expected_state_generation = expected_state_token.state_generation
        expected_backend_assignment_generation = (
            expected_state_token.backend_assignment_generation
        )
        expected_resident_state_key = expected_state_token.resident_state_key
        expected_resident_state_generation = (
            expected_state_token.resident_state_generation
        )

    with runtime_state.lifecycle.lock:
        backend_is_current = runtime_state._reviewer_backend is backend and (
            expected_state_generation is None
            or _reviewer_backend_state_generation(backend) == expected_state_generation
        )
        if not backend_is_current:
            return False
        if (
            expected_backend_assignment_generation is not None
            and runtime_state._reviewer_backend_assignment_generation
            != expected_backend_assignment_generation
        ):
            return False
        if expected_state_token is not None and (
            runtime_state._reviewer_backend_assignment_generation
            != expected_state_token.backend_assignment_generation
            or (
                expected_state_token.collection_owner is not None
                and getattr(
                    expected_state_token.collection_owner,
                    "col",
                    None,
                )
                is not expected_state_token.collection
                or (
                    expected_state_token.collection is not None
                    and getattr(
                        expected_state_token.collection,
                        "_backend",
                        None,
                    )
                    is not expected_state_token.collection_backend
                )
            )
        ):
            return False
        if (
            expected_state_token is not None
            and not _rwkv_review_queue_context_epochs_are_current(expected_state_token)
        ):
            return False
        if (
            expected_resident_state_key is None
            or expected_resident_state_generation is None
        ):
            return True
        resident_state_ready = runtime_state.lifecycle.is_ready(
            expected_resident_state_key
        )
        expected_resident_state_ready = (
            expected_state_token.resident_state_ready
            if expected_state_token is not None
            else True
        )
        return (
            resident_state_ready == expected_resident_state_ready
            and runtime_state.lifecycle.generation(expected_resident_state_key)
            == expected_resident_state_generation
        )


def _capture_reviewer_backend_prediction_state_token(
    reviewer: object,
    *,
    expected_backend: RwkvReviewerBackend | None = None,
) -> _ReviewerBackendPredictionStateToken | None:
    """Capture the complete resident state identity used by multi-batch work."""

    collection_owner = getattr(reviewer, "mw", None)
    col = common._collection(reviewer)
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        if backend is None or (
            expected_backend is not None and backend is not expected_backend
        ):
            return None

        resident_state_key = (
            (id(backend), id(col))
            if (
                callable(getattr(backend, "warm_up", None))
                and col is not None
                and getattr(col, "db", None) is not None
            )
            else None
        )
        resident_state_generation = (
            runtime_state.lifecycle.generation(resident_state_key)
            if resident_state_key is not None
            else None
        )
        resident_state_ready = (
            resident_state_key is None
            or runtime_state.lifecycle.is_ready(resident_state_key)
        )
        if not resident_state_ready:
            return None
        return _ReviewerBackendPredictionStateToken(
            backend=backend,
            backend_assignment_generation=runtime_state._reviewer_backend_assignment_generation,
            collection_owner=collection_owner,
            collection=col,
            collection_backend=getattr(col, "_backend", None),
            state_generation=_reviewer_backend_state_generation(backend),
            resident_state_key=resident_state_key,
            resident_state_generation=resident_state_generation,
            resident_state_ready=resident_state_ready,
            dynamic_desired_retention_generation=(
                runtime_state._dynamic_desired_retention_generation
            ),
            study_queue_generation=runtime_state._rwkv_study_queue_generation,
        )


def _reviewer_backend_prediction_state_token_is_current(
    state_token: _ReviewerBackendPredictionStateToken,
) -> bool:
    return _reviewer_backend_prediction_access_is_current(
        state_token.backend,
        expected_state_token=state_token,
    )


def _raise_reviewer_backend_prediction_unavailable(
    state_token: _ReviewerBackendPredictionStateToken,
) -> NoReturn:
    if _reviewer_backend_prediction_state_token_is_current(state_token):
        raise _ReviewerBackendPredictionBusy
    raise _ReviewerBackendPredictionAborted


def _reviewer_backend_resident_state_token(
    reviewer: object,
    backend: RwkvReviewerBackend,
) -> tuple[tuple[int, int], int] | None:
    col = common._collection(reviewer)
    if col is None or getattr(col, "db", None) is None:
        return None
    key = (id(backend), id(col))
    with runtime_state.lifecycle.lock:
        if (
            runtime_state._reviewer_backend is not backend
            or not runtime_state.lifecycle.is_ready(key)
        ):
            return None
        return key, runtime_state.lifecycle.generation(key)


def _defer_rwkv_state_recovery_while_held(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool,
) -> bool:
    """Remember a recovery request while a temporary operation holds the state.

    Recovering now would show a modal dialog whose worker waits on the
    execution lock until the operation ends, then usually finds the state
    restored. The operation re-issues the request when it ends instead.
    """

    with runtime_state.lifecycle.lock:
        key = _reviewer_backend_warmup_key(SimpleNamespace(mw=mw))
        if key is None or not runtime_state.lifecycle.is_borrowed(key):
            return False
        previous = getattr(mw, constants._RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
        if previous is not None:
            allow_during_review = allow_during_review or previous[1]
        setattr(
            mw,
            constants._RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR,
            (reason, allow_during_review),
        )
    logger.info(
        "RWKV state recovery deferred while a temporary operation holds the state: reason=%s",
        reason,
    )
    return True


def _reviewer_backend_ready_for_review(reviewer: object) -> bool:
    """Check resident review state without restoring cache on the caller."""

    if runtime_state._reviewer_backend is None or not callable(
        getattr(runtime_state._reviewer_backend, "warm_up", None)
    ):
        return True
    return _reviewer_backend_warmed_up(reviewer)


def _reviewer_backend_state_generation(backend: object | None = None) -> int:
    if backend is None:
        backend = runtime_state._reviewer_backend
    state_generation = getattr(backend, "state_generation", None)
    if not callable(state_generation):
        return 0

    try:
        value = state_generation()
    except Exception:
        logger.debug("failed to read RWKV backend state generation")
        return 0

    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _reviewer_backend_cacheable(
    backend: RwkvReviewerBackend | None = None,
) -> bool:
    if backend is None:
        with runtime_state.lifecycle.lock:
            backend = runtime_state._reviewer_backend
    return callable(getattr(backend, "cache_snapshot", None)) and callable(
        getattr(backend, "restore_cache_snapshot", None)
    )


def _reviewer_backend_warmed_up(reviewer: object) -> bool:
    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        return True
    return runtime_state.lifecycle.is_ready(key)


def _drop_reviewer_backend_revalidation_candidates(backend: object) -> None:
    runtime_state.lifecycle.drop_backend_candidates(backend)


def _reviewer_backend_warmup_context(
    reviewer: object,
) -> tuple[RwkvReviewerBackend, tuple[int, int]] | None:
    col = common._collection(reviewer)
    if col is None or getattr(col, "db", None) is None:
        return None
    with runtime_state.lifecycle.lock:
        backend = runtime_state._reviewer_backend
        if backend is None:
            return None
        return backend, (id(backend), id(col))


def _reviewer_backend_warmup_key(reviewer: object) -> tuple[int, int] | None:
    context = _reviewer_backend_warmup_context(reviewer)
    return context[1] if context is not None else None


def _set_rwkv_status_value(mw: object, name: str, value: object) -> None:
    previous = getattr(mw, name, None)
    setattr(mw, name, value)
    if previous != value:
        _request_rwkv_status_refresh(mw=mw)


def _set_rwkv_state_cache_recovery_failed(mw: object, failed: bool) -> None:
    _set_rwkv_status_value(mw, "_rwkv_state_cache_recovery_failed", failed)


def _rwkv_ready_state_cache_history_identity(
    reviewer: object,
) -> RwkvResidentStateIdentity | None:
    warmup_key = _reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None

    return runtime_state.lifecycle.ready_identity(warmup_key)


def _rwkv_review_queue_context_epochs_are_current(
    context: RwkvReviewQueueContext | _ReviewerBackendPredictionStateToken,
) -> bool:
    """Validate queue-wide epochs while the caller holds the state lock."""

    return (
        context.dynamic_desired_retention_generation
        == runtime_state._dynamic_desired_retention_generation
        and context.study_queue_generation == runtime_state._rwkv_study_queue_generation
    )
