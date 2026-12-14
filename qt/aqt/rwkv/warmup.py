# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Prepare and revalidate the resident reviewer state."""

from __future__ import annotations

import time
from collections.abc import Callable, Generator
from types import SimpleNamespace

from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    cache_io,
    cache_metadata,
    cache_read,
    common,
    constants,
    models,
    queue_context,
    queue_publish,
    replay,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv.cache_io import _RwkvStateCacheCheckpointWriter
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedSource,
    _ReviewerBackendMutationContext,
    _ReviewerBackendWarmupInvalidated,
    _ReviewerBackendWarmupStart,
    _RwkvHistoryPrefixIdentity,
)
from aqt.rwkv_backend import _trace_resident_state_invalidated
from aqt.rwkv_types import (
    RwkvResidentStateIdentity,
    RwkvReviewerBackend,
    RwkvStateCacheProgressCallback,
)


def _prepare_reviewer_backend_for_stats(reviewer: object) -> bool:
    """Use cached RWKV state for stats without building it inside /graphs."""

    if runtime_state._reviewer_backend is None:
        return True
    if not backend_access._reviewer_backend_cacheable():
        return _warm_up_reviewer_backend(reviewer)

    return _prepare_reviewer_backend_from_cache(reviewer)


def _prepare_reviewer_backend_for_filtered_deck(
    reviewer: object, *, allow_full_replay: bool = True
) -> bool:
    """Ensure a filtered-deck rebuild does not race a cold RWKV backend."""

    if (
        runtime_state._reviewer_backend is None
        or backend_access._reviewer_backend_warmed_up(reviewer)
    ):
        return True
    if _reviewer_backend_warmup_pending(reviewer):
        return False
    if not allow_full_replay:
        return _prepare_reviewer_backend_from_cache(reviewer)
    return _warm_up_reviewer_backend(reviewer)


def _prepare_reviewer_backend_for_card_info(reviewer: object) -> bool:
    """Use an already-warmed or cached RWKV state for Card Info diagnostics."""

    if runtime_state._reviewer_backend is None:
        return True
    if backend_access._reviewer_backend_warmed_up(reviewer):
        return True
    return _prepare_reviewer_backend_from_cache(reviewer)


def _prepare_reviewer_backend_for_review(reviewer: object) -> bool:
    """Restore resident review state from collection/background work if needed."""

    if backend_access._reviewer_backend_ready_for_review(reviewer):
        return True
    if _reviewer_backend_warmup_pending(reviewer):
        return False
    return _prepare_reviewer_backend_from_cache(reviewer)


def _prepare_reviewer_backend_from_cache(  # noqa: PLR0911
    reviewer: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Restore cached RWKV state without starting a full historical rebuild."""

    context = backend_access._reviewer_backend_warmup_context(reviewer)
    if context is None:
        return True
    backend, key = context
    if not backend_access._reviewer_backend_cacheable(backend):
        return False

    with runtime_state._reviewer_backend_state_lock:
        observed_generation = runtime_state._reviewer_backend_warmup_generations.get(
            key, 0
        )
        if (
            runtime_state._reviewer_backend is not backend
            or key in runtime_state._reviewer_backend_warmup_pending_generations
            or runtime_state._reviewer_backend_cold_fallback_generations.get(key)
            == observed_generation
        ):
            return False
        if key in runtime_state._reviewer_backend_warmup_states:
            return True

    runtime_state._reviewer_backend_execution_lock.acquire()
    claimed = False
    revalidated = False
    try:
        with runtime_state._reviewer_backend_state_lock:
            col = common._collection(reviewer)
            warmup_generation = runtime_state._reviewer_backend_warmup_generations.get(
                key, 0
            )
            if (
                runtime_state._reviewer_backend is not backend
                or col is None
                or getattr(col, "db", None) is None
                or key != (id(backend), id(col))
                or key in runtime_state._reviewer_backend_warmup_pending_generations
                or runtime_state._reviewer_backend_cold_fallback_generations.get(key)
                == warmup_generation
            ):
                return False
            if key in runtime_state._reviewer_backend_warmup_states:
                return True
            backend_access._mark_reviewer_backend_warmup_pending(key, warmup_generation)
            claimed = True

        def is_current() -> bool:
            return backend_access._reviewer_backend_warmup_is_current(
                reviewer,
                backend,
                key,
                warmup_generation,
            )

        def remember_cold_fallback() -> None:
            with runtime_state._reviewer_backend_state_lock:
                if (
                    runtime_state._reviewer_backend_warmup_generations.get(key, 0)
                    == warmup_generation
                    and runtime_state._reviewer_backend_warmup_pending_generations.get(
                        key
                    )
                    == warmup_generation
                ):
                    runtime_state._reviewer_backend_cold_fallback_generations[key] = (
                        warmup_generation
                    )

        start = time.monotonic()
        try:
            if _publish_revalidated_resident_reviewer_backend_state(
                reviewer,
                key,
                warmup_generation,
                is_current=is_current,
                source="cache-prepare",
            ):
                revalidated = True
                return True
            restored_identity = cache_read._restore_reviewer_backend_cache(
                reviewer,
                backend=backend,
                is_current=is_current,
                progress=progress,
                force_history_validation=warmup_generation != 0,
            )
            if not is_current():
                return False
            if restored_identity is not None and _publish_reviewer_backend_state(
                key,
                restored_identity,
                expected_generation=warmup_generation,
                reviewer=reviewer,
            ):
                logger.debug(
                    "restored RWKV reviewer state cache: elapsed_ms=%.1f",
                    (time.monotonic() - start) * 1000,
                )
                return True

            logger.debug(
                "RWKV state cache unavailable: elapsed_ms=%.1f",
                (time.monotonic() - start) * 1000,
            )
            remember_cold_fallback()
            return False
        except _ReviewerBackendWarmupInvalidated:
            pass
        except Exception:
            remember_cold_fallback()
            logger.exception("RWKV state cache preparation failed")
        return False
    finally:
        try:
            if claimed:
                cache_io._finish_rwkv_state_cache_checkpoint_writes_safely(backend)
        finally:
            try:
                if claimed:
                    backend_access._finish_reviewer_backend_warmup(
                        key, warmup_generation
                    )
                if revalidated:
                    # The restore path records the collection marker itself;
                    # the in-place path does it once the claim is released.
                    cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(
                        reviewer
                    )
            finally:
                runtime_state._reviewer_backend_execution_lock.release()


def _reviewer_backend_warmup_pending(reviewer: object) -> bool:
    key = backend_access._reviewer_backend_warmup_key(reviewer)
    if key is None:
        return False
    with runtime_state._reviewer_backend_state_lock:
        return key in runtime_state._reviewer_backend_warmup_pending_generations


def _wait_for_reviewer_backend_warmup(
    reviewer: object,
    *,
    timeout_secs: float | None,
) -> bool:
    key = backend_access._reviewer_backend_warmup_key(reviewer)
    if key is None:
        return True

    start = time.monotonic()
    deadline = start + timeout_secs if timeout_secs is not None else None
    while True:
        with runtime_state._reviewer_backend_state_lock:
            pending = key in runtime_state._reviewer_backend_warmup_pending_generations
        if not pending:
            break
        if deadline is None:
            time.sleep(constants._RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS)
        else:
            remaining_secs = deadline - time.monotonic()
            if remaining_secs <= 0:
                logger.debug(
                    "timed out waiting for RWKV warm-up before stats: elapsed_ms=%.1f",
                    (time.monotonic() - start) * 1000,
                )
                return False
            time.sleep(
                min(constants._RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS, remaining_secs)
            )

    with runtime_state._reviewer_backend_state_lock:
        warmed_up = key in runtime_state._reviewer_backend_warmup_states
    logger.debug(
        "waited for RWKV warm-up before stats: warmed_up=%s elapsed_ms=%.1f",
        warmed_up,
        (time.monotonic() - start) * 1000,
    )
    return warmed_up


def defer_reviewer_backend_cache_restore(
    reviewer: object,
    *,
    reason: str,
) -> None:
    """Keep review-time prediction readers from restoring a known-stale cache."""

    key = backend_access._reviewer_backend_warmup_key(reviewer)
    if key is None:
        return
    with runtime_state._reviewer_backend_state_lock:
        if (
            runtime_state._reviewer_backend is None
            or id(runtime_state._reviewer_backend) != key[0]
        ):
            return
        generation = runtime_state._reviewer_backend_warmup_generations.get(key, 0)
        runtime_state._reviewer_backend_cold_fallback_generations[key] = generation
    logger.debug(
        "RWKV review-time cache restore deferred: reason=%s generation=%s",
        reason,
        generation,
    )


def _invalidate_reviewer_backend_state(
    reviewer: object,
    *,
    reason: str,
    preserve_cold_fallback: bool = False,
    keep_revalidation_candidate: bool = False,
    expected_mutation_context: _ReviewerBackendMutationContext | None = None,
) -> None:
    invalidated = False
    was_warm = False
    generation = 0
    with runtime_state._reviewer_backend_state_lock:
        if expected_mutation_context is not None and not (
            backend_access._reviewer_backend_mutation_context_is_current(
                expected_mutation_context,
                reviewer,
            )
        ):
            return
        mw = getattr(reviewer, "mw", None)
        if mw is not None:
            backend_access._set_rwkv_state_cache_recovery_failed(mw, False)
        key = backend_access._reviewer_backend_warmup_key(reviewer)
        queue_context._clear_rwkv_review_queue_score_cache()
        runtime_state._clear_rwkv_forecast_replay_cache()
        if (
            key is not None
            and runtime_state._reviewer_backend is not None
            and id(runtime_state._reviewer_backend) == key[0]
        ):
            invalidated = True
            was_warm = key in runtime_state._reviewer_backend_warmup_states
            previous_generation = (
                runtime_state._reviewer_backend_warmup_generations.get(key, 0)
            )
            cold_fallback = (
                runtime_state._reviewer_backend_cold_fallback_generations.get(key)
                == previous_generation
            )
            identity = runtime_state._reviewer_backend_warmup_states.pop(key, None)
            runtime_state._reviewer_backend_prepared_learning_restarts.pop(key, None)
            runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
            generation = previous_generation + 1
            runtime_state._reviewer_backend_warmup_generations[key] = generation
            candidate = runtime_state._reviewer_backend_revalidation_candidates.get(key)
            if keep_revalidation_candidate and identity is not None:
                runtime_state._reviewer_backend_revalidation_candidates[key] = (
                    generation,
                    identity,
                )
            elif keep_revalidation_candidate and not was_warm and candidate is not None:
                runtime_state._reviewer_backend_revalidation_candidates[key] = (
                    generation,
                    candidate[1],
                )
            else:
                runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
            if preserve_cold_fallback and cold_fallback:
                runtime_state._reviewer_backend_cold_fallback_generations[key] = (
                    generation
                )
            else:
                runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
            runtime_state._rwkv_collection_mutation_undo_entries.clear()
            runtime_state._rwkv_collection_mutation_redo_entries.clear()
        elif key is not None:
            runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
    if was_warm:
        backend_access._request_rwkv_status_refresh(key=key)
    try:
        queue_publish._clear_rwkv_review_queue_scores(reviewer)
    except Exception:
        logger.exception(
            "failed to clear RWKV queue scores after resident state invalidation"
        )
    if not invalidated:
        return
    _trace_resident_state_invalidated(reason, was_warm=was_warm, generation=generation)
    logger.debug(
        "RWKV resident state invalidated: reason=%s was_warm=%s generation=%s",
        reason,
        was_warm,
        generation,
    )


def _publish_reviewer_backend_state(
    key: tuple[int, int],
    identity: RwkvResidentStateIdentity,
    *,
    expected_generation: int,
    reviewer: object | None = None,
) -> bool:
    prepared_restarts = (
        review_history._pending_rwkv_learning_restarts(
            reviewer,
            ignored_review_ids=cache_metadata._rwkv_state_cache_ignored_review_ids(
                cache_metadata._read_rwkv_state_cache_metadata(reviewer)
            ),
        )
        if reviewer is not None
        else {}
    )
    with runtime_state._reviewer_backend_state_lock:
        current_generation = runtime_state._reviewer_backend_warmup_generations.get(
            key, 0
        )
        current_backend_id = (
            id(runtime_state._reviewer_backend)
            if runtime_state._reviewer_backend is not None
            else None
        )
        backend_changed = current_backend_id != key[0]
        if current_generation == expected_generation and not backend_changed:
            runtime_state._reviewer_backend_warmup_states[key] = identity
            runtime_state._reviewer_backend_prepared_learning_restarts[key] = (
                prepared_restarts
            )
            runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
            runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
            runtime_state._rwkv_memorised_history_identity_cache[key] = (
                current_generation,
                identity,
            )
            return True
    logger.debug(
        "discarding invalidated RWKV warm-up result: "
        "expected_generation=%s current_generation=%s backend_changed=%s",
        expected_generation,
        current_generation,
        backend_changed,
    )
    return False


def _mark_reviewer_backend_identity_unknown(
    reviewer: object,
    *,
    reason: str,
    expected_mutation_context: _ReviewerBackendMutationContext | None = None,
) -> None:
    with runtime_state._reviewer_backend_state_lock:
        if expected_mutation_context is not None and not (
            backend_access._reviewer_backend_mutation_context_is_current(
                expected_mutation_context,
                reviewer,
            )
        ):
            return
        key = backend_access._reviewer_backend_warmup_key(reviewer)
        if key is None:
            return
        if (
            runtime_state._reviewer_backend is None
            or id(runtime_state._reviewer_backend) != key[0]
        ):
            return
        previous_generation = runtime_state._reviewer_backend_warmup_generations.get(
            key, 0
        )
        cold_fallback = (
            runtime_state._reviewer_backend_cold_fallback_generations.get(key)
            == previous_generation
        )
        if key in runtime_state._reviewer_backend_warmup_states:
            runtime_state._reviewer_backend_warmup_states[key] = None
        runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
        runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
        generation = previous_generation + 1
        runtime_state._reviewer_backend_warmup_generations[key] = generation
        if cold_fallback:
            runtime_state._reviewer_backend_cold_fallback_generations[key] = generation
        else:
            runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
        runtime_state._rwkv_review_queue_score_generations.clear()
        runtime_state._clear_rwkv_forecast_replay_cache()
    rwkv_trace.event("identity_cleared", reason=reason, generation=generation)
    logger.debug(
        "RWKV resident identity cleared: reason=%s generation=%s",
        reason,
        generation,
    )


def _invalidate_reviewer_backend_states(
    backend: object,
    *,
    reason: str,
) -> None:
    backend_id = id(backend)
    with runtime_state._reviewer_backend_state_lock:
        matching_keys = [
            key
            for key in (
                runtime_state._reviewer_backend_warmup_states.keys()
                | runtime_state._reviewer_backend_warmup_generations.keys()
                | runtime_state._reviewer_backend_warmup_pending_generations.keys()
                | runtime_state._reviewer_backend_cold_fallback_generations.keys()
                | runtime_state._reviewer_backend_revalidation_candidates.keys()
                | runtime_state._rwkv_memorised_history_identity_cache.keys()
            )
            if key[0] == backend_id
        ]
        for key in matching_keys:
            runtime_state._reviewer_backend_warmup_states.pop(key, None)
            runtime_state._reviewer_backend_prepared_learning_restarts.pop(key, None)
            runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
            runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
            runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
            runtime_state._reviewer_backend_warmup_generations[key] = (
                runtime_state._reviewer_backend_warmup_generations.get(key, 0) + 1
            )
        if matching_keys:
            queue_context._clear_rwkv_review_queue_score_cache()
            runtime_state._clear_rwkv_forecast_replay_cache()
    if matching_keys:
        backend_access._request_rwkv_status_refresh()
        _trace_resident_state_invalidated(reason, collections=len(matching_keys))
        logger.debug(
            "RWKV resident states invalidated: reason=%s collections=%s",
            reason,
            len(matching_keys),
        )


def _mark_reviewer_backend_identities_unknown(
    backend: object,
    *,
    reason: str,
) -> None:
    backend_id = id(backend)
    with runtime_state._reviewer_backend_state_lock:
        matching_keys = [
            key
            for key in (
                runtime_state._reviewer_backend_warmup_states.keys()
                | runtime_state._reviewer_backend_warmup_generations.keys()
                | runtime_state._reviewer_backend_warmup_pending_generations.keys()
                | runtime_state._reviewer_backend_cold_fallback_generations.keys()
                | runtime_state._reviewer_backend_revalidation_candidates.keys()
                | runtime_state._rwkv_memorised_history_identity_cache.keys()
            )
            if key[0] == backend_id
        ]
        for key in matching_keys:
            if key in runtime_state._reviewer_backend_warmup_states:
                runtime_state._reviewer_backend_warmup_states[key] = None
            runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
            runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
            runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
            runtime_state._reviewer_backend_warmup_generations[key] = (
                runtime_state._reviewer_backend_warmup_generations.get(key, 0) + 1
            )
        if matching_keys:
            runtime_state._rwkv_review_queue_score_generations.clear()
    if matching_keys:
        rwkv_trace.event(
            "identity_cleared", reason=reason, collections=len(matching_keys)
        )
        logger.debug(
            "RWKV resident identities cleared: reason=%s collections=%s",
            reason,
            len(matching_keys),
        )


def _begin_forced_reviewer_backend_warmup_with_execution_locked(
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
) -> _ReviewerBackendWarmupStart:
    with runtime_state._reviewer_backend_state_lock:
        if runtime_state._reviewer_backend is not backend:
            return _ReviewerBackendWarmupStart(None, False)
        runtime_state._reviewer_backend_warmup_states.pop(key, None)
        runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
        runtime_state._reviewer_backend_cold_fallback_generations.pop(key, None)
        runtime_state._rwkv_memorised_history_identity_cache.pop(key, None)
        generation = runtime_state._reviewer_backend_warmup_generations.get(key, 0) + 1
        runtime_state._reviewer_backend_warmup_generations[key] = generation
        if key in runtime_state._reviewer_backend_warmup_pending_generations:
            return _ReviewerBackendWarmupStart(None, False)
        backend_access._mark_reviewer_backend_warmup_pending(key, generation)
        return _ReviewerBackendWarmupStart(generation, False)


def _begin_reviewer_backend_warmup_state_with_execution_locked(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    *,
    force_rebuild: bool,
    require_retrievability_cache: bool,
) -> _ReviewerBackendWarmupStart:
    if force_rebuild:
        return _begin_forced_reviewer_backend_warmup_with_execution_locked(
            backend,
            key,
        )

    while True:
        with runtime_state._reviewer_backend_state_lock:
            if runtime_state._reviewer_backend is not backend:
                return _ReviewerBackendWarmupStart(None, False)
            if key in runtime_state._reviewer_backend_warmup_pending_generations:
                return _ReviewerBackendWarmupStart(None, False)
            if key not in runtime_state._reviewer_backend_warmup_states:
                generation = runtime_state._reviewer_backend_warmup_generations.get(
                    key, 0
                )
                backend_access._mark_reviewer_backend_warmup_pending(key, generation)
                return _ReviewerBackendWarmupStart(generation, False)
            if not require_retrievability_cache:
                return _ReviewerBackendWarmupStart(None, True)
            observed_generation = (
                runtime_state._reviewer_backend_warmup_generations.get(key, 0)
            )

        retrievability_cache_complete = (
            cache_read._existing_rwkv_review_retrievability_cache_complete(reviewer)
        )
        with runtime_state._reviewer_backend_state_lock:
            if runtime_state._reviewer_backend is not backend:
                return _ReviewerBackendWarmupStart(None, False)
            if (
                runtime_state._reviewer_backend_warmup_generations.get(key, 0)
                != observed_generation
                or key not in runtime_state._reviewer_backend_warmup_states
            ):
                continue
            if retrievability_cache_complete:
                return _ReviewerBackendWarmupStart(None, True)
            runtime_state._reviewer_backend_warmup_states.pop(key, None)
            if key in runtime_state._reviewer_backend_warmup_pending_generations:
                return _ReviewerBackendWarmupStart(None, False)
            backend_access._mark_reviewer_backend_warmup_pending(
                key, observed_generation
            )
            return _ReviewerBackendWarmupStart(observed_generation, False)


def _begin_reviewer_backend_warmup(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    *,
    force_rebuild: bool,
    require_retrievability_cache: bool,
) -> _ReviewerBackendWarmupStart:
    """Claim warm-up state only after owning backend execution.

    A returned generation means the execution lock remains held for the caller.
    """

    runtime_state._reviewer_backend_execution_lock.acquire()
    execution_claimed = False
    try:
        start = _begin_reviewer_backend_warmup_state_with_execution_locked(
            reviewer,
            backend,
            key,
            force_rebuild=force_rebuild,
            require_retrievability_cache=require_retrievability_cache,
        )
        if start.generation is None:
            return start
        if not backend_access._reviewer_backend_warmup_is_current(
            reviewer,
            backend,
            key,
            start.generation,
        ):
            backend_access._finish_reviewer_backend_warmup(key, start.generation)
            return _ReviewerBackendWarmupStart(None, False)
        execution_claimed = True
        return start
    finally:
        if not execution_claimed:
            runtime_state._reviewer_backend_execution_lock.release()


def _revalidate_resident_reviewer_backend_state(
    reviewer: object,
    key: tuple[int, int],
    warmup_generation: int,
) -> RwkvResidentStateIdentity | None:
    with runtime_state._reviewer_backend_state_lock:
        candidate = runtime_state._reviewer_backend_revalidation_candidates.get(key)
    if candidate is None:
        return None

    try:
        generation, identity = candidate
        if generation != warmup_generation:
            raise ValueError("candidate generation changed")
        metadata = cache_metadata._read_rwkv_state_cache_metadata(reviewer)
        if not metadata or not cache_metadata._rwkv_state_cache_metadata_compatible(
            reviewer,
            metadata,
            dynamic_preset_replay_enabled=None,
        ):
            raise ValueError("cache metadata incompatible or missing")
        if (
            metadata.get("lastReviewId") != identity.last_review_id
            or metadata.get("reviewCount") != identity.review_count
            or metadata.get("historyHash") != identity.history_hash
            or metadata.get("replayKey") != identity.replay_key
        ):
            raise ValueError("cache metadata identity changed")
        if (
            models._rwkv_replay_semantics_key(
                reviewer,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
            )
            != identity.replay_key
        ):
            raise ValueError("replay semantics changed")
        expected_identity = _RwkvHistoryPrefixIdentity(
            identity.last_review_id,
            identity.review_count,
            identity.history_hash,
        )
        fingerprint = review_history._rwkv_historical_review_fingerprint(
            reviewer,
            ignored_review_ids=cache_metadata._rwkv_state_cache_ignored_review_ids(
                metadata
            ),
            expected_identity=expected_identity,
        )
        if (
            fingerprint is None
            or not fingerprint.history_is_valid
            or fingerprint.identity != expected_identity
        ):
            raise ValueError("history fingerprint does not match exactly")
        with runtime_state._reviewer_backend_state_lock:
            if (
                runtime_state._reviewer_backend_revalidation_candidates.get(key)
                != candidate
                or runtime_state._reviewer_backend_warmup_generations.get(key, 0)
                != generation
            ):
                raise ValueError("candidate invalidated during validation")
        return identity
    except Exception as error:
        with runtime_state._reviewer_backend_state_lock:
            # A newer invalidation may have re-armed the candidate for the
            # same resident state; leave that one for its own check.
            if (
                runtime_state._reviewer_backend_revalidation_candidates.get(key)
                == candidate
            ):
                runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
        logger.debug("RWKV resident state revalidation skipped: reason=%s", error)
        return None


def _publish_revalidated_resident_reviewer_backend_state(
    reviewer: object,
    key: tuple[int, int],
    warmup_generation: int,
    *,
    is_current: Callable[[], bool],
    source: str,
) -> bool:
    """Publish the resident state in place when its candidate is still exact.

    The caller holds the execution lock and has claimed `warmup_generation`.
    Returns False (with the candidate dropped) when there is nothing to reuse
    or publication was superseded, so the caller falls back to its restore.
    Raises `_ReviewerBackendWarmupInvalidated` when the claim went stale.
    """

    start = time.monotonic()
    identity = _revalidate_resident_reviewer_backend_state(
        reviewer, key, warmup_generation
    )
    if identity is None:
        return False
    if not is_current():
        with runtime_state._reviewer_backend_state_lock:
            runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
        raise _ReviewerBackendWarmupInvalidated
    if _publish_reviewer_backend_state(
        key,
        identity,
        expected_generation=warmup_generation,
        reviewer=reviewer,
    ):
        logger.debug(
            "RWKV resident state revalidated in place: source=%s elapsed_ms=%.1f",
            source,
            (time.monotonic() - start) * 1000,
        )
        return True
    with runtime_state._reviewer_backend_state_lock:
        runtime_state._reviewer_backend_revalidation_candidates.pop(key, None)
    logger.debug(
        "RWKV resident state revalidation skipped: reason=publication superseded "
        "source=%s",
        source,
    )
    return False


def _warm_up_reviewer_backend(  # noqa: PLR0911
    reviewer: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
    discard_resident_state: bool = False,
    revalidate_only: bool = False,
) -> bool:
    steps = _reviewer_backend_warmup_steps(
        reviewer,
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
        record_retrievability_cache=record_retrievability_cache,
        progress=progress,
        on_cache_persistence_error=on_cache_persistence_error,
        discard_resident_state=discard_resident_state,
        revalidate_only=revalidate_only,
    )
    try:
        next(steps)
    except StopIteration as finished:
        return bool(finished.value)
    raise AssertionError("synchronous warm-up unexpectedly yielded")


def _reviewer_backend_warmup_steps(  # noqa: PLR0911
    reviewer: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
    discard_resident_state: bool = False,
    revalidate_only: bool = False,
    background_replay: bool = False,
) -> Generator[Callable[[], None], None, bool]:
    if revalidate_only and (force_rebuild or discard_resident_state):
        return False
    context = backend_access._reviewer_backend_warmup_context(reviewer)
    if context is None:
        return not revalidate_only
    backend, key = context

    warm_up = getattr(backend, "warm_up", None)
    if not callable(warm_up):
        return not revalidate_only

    warmup_start = _begin_reviewer_backend_warmup(
        reviewer,
        backend,
        key,
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
    )
    if warmup_start.generation is None:
        return warmup_start.ready
    warmup_generation = warmup_start.generation
    queue_context._clear_rwkv_review_queue_score_cache()
    try:
        queue_publish._clear_rwkv_review_queue_scores(reviewer)
    except Exception:
        logger.exception("failed to clear RWKV queue scores before warm-up")

    def is_current() -> bool:
        return backend_access._reviewer_backend_warmup_is_current(
            reviewer,
            backend,
            key,
            warmup_generation,
        )

    start = time.monotonic()
    revalidated = False
    full_warm_up_completed = False
    try:
        if (
            not force_rebuild
            and not discard_resident_state
            and _publish_revalidated_resident_reviewer_backend_state(
                reviewer,
                key,
                warmup_generation,
                is_current=is_current,
                source="warm-up",
            )
        ):
            revalidated = True
            return True
        if revalidate_only:
            return False
        backend_access._drop_reviewer_backend_revalidation_candidates(backend)
        if getattr(backend, "_stashed_cache_snapshot", None) is None:
            cache_dir = cache_metadata._rwkv_state_cache_dir(reviewer)
            if cache_dir is not None:
                try:
                    (cache_dir / "stash-spill.bin").unlink(missing_ok=True)
                    (cache_dir / "stash-spill.bin.instant").unlink(missing_ok=True)
                except OSError:
                    logger.debug(
                        "failed to delete stale RWKV state spill", exc_info=True
                    )
        logger.debug("RWKV historical warm-up started")
        common._report_rwkv_state_cache_progress(
            progress,
            "Checking RWKV state cache...",
        )
        restore_start = time.monotonic()
        if force_rebuild:
            backend_access._require_reviewer_backend_warmup_current(is_current)
            reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
            if callable(reset_cache_snapshot):
                reset_cache_snapshot()
            common._report_rwkv_state_cache_progress(
                progress,
                "Forcing RWKV state cache rebuild...",
            )
            restore_elapsed_ms = 0.0
        else:
            if discard_resident_state:
                # The invalidated state is replaced either way. Dropping it
                # first lets the state-store read overlap history validation
                # and avoids holding two copies of the state.
                reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
                if callable(reset_cache_snapshot):
                    reset_cache_snapshot()
            restored_identity = cache_read._restore_reviewer_backend_cache(
                reviewer,
                backend=backend,
                is_current=is_current,
                require_retrievability_cache=require_retrievability_cache,
                record_retrievability_cache=record_retrievability_cache,
                progress=progress,
                force_history_validation=discard_resident_state
                or warmup_generation != 0,
            )
            restore_elapsed_ms = (time.monotonic() - restore_start) * 1000
            backend_access._require_reviewer_backend_warmup_current(is_current)
            if restored_identity is not None:
                if _publish_reviewer_backend_state(
                    key,
                    restored_identity,
                    expected_generation=warmup_generation,
                    reviewer=reviewer,
                ):
                    logger.debug(
                        "restored RWKV reviewer state cache: elapsed_ms=%.1f",
                        restore_elapsed_ms,
                    )
                    return True
                return False
            reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
            if callable(reset_cache_snapshot):
                reset_cache_snapshot()

        common._report_rwkv_state_cache_progress(
            progress,
            "Loading RWKV review history...",
        )
        from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

        state_cache_available = (
            cache_metadata._rwkv_state_cache_dir(reviewer) is not None
        )
        history_start = time.monotonic()
        history = review_history._historical_rwkv_review_inputs(
            reviewer,
            progress=progress,
            prepare_recovery_checkpoint=state_cache_available,
            native_replay=isinstance(backend, EmbeddedRwkvReviewerBackend),
        )
        history_elapsed_ms = (time.monotonic() - history_start) * 1000
        backend_access._require_reviewer_backend_warmup_current(is_current)
        logger.debug(
            "RWKV historical warm-up inputs prepared: reviews=%s review_count=%s "
            "last_review_id=%s elapsed_ms=%.1f",
            len(history.reviews),
            history.review_count,
            history.last_review_id,
            history_elapsed_ms,
        )
        checkpoint_review_counts = (
            replay._rwkv_recovery_checkpoint_review_counts(history.review_ids)
            if state_cache_available
            else []
        )
        supports_delta_state_store_fn = getattr(
            backend,
            "supports_delta_state_store",
            None,
        )
        supports_delta_state_store = (
            callable(supports_delta_state_store_fn) and supports_delta_state_store_fn()
        )
        snapshot_review_counts = list(checkpoint_review_counts)
        if supports_delta_state_store and history.reviews:
            snapshot_review_counts.append(len(history.reviews))
        checkpoint_writer = _RwkvStateCacheCheckpointWriter(
            reviewer,
            history,
            snapshot_review_counts,
            full_review_counts=checkpoint_review_counts,
        )
        warm_up_start = time.monotonic()
        backend_access._require_reviewer_backend_warmup_current(is_current)

        def replay_history() -> None:
            backend_access._require_reviewer_backend_warmup_current(is_current)
            replay._warm_up_rwkv_reviews(
                reviewer,
                backend,
                warm_up,
                history.reviews,
                review_ids=history.review_ids,
                progress=progress,
                label="Building RWKV state cache",
                record_retrievability_cache=record_retrievability_cache,
                snapshot_after_reviews=snapshot_review_counts,
                snapshot_recorder=checkpoint_writer,
                is_current=is_current,
            )

        with backend_access._rwkv_exclusive_replay():
            if (
                background_replay
                and supports_delta_state_store
                and not record_retrievability_cache
            ):
                # The replay only needs the captured history and local checkpoint writer.
                # Release the collection worker until it is time to publish the result.
                def replay_snapshot() -> None:
                    with runtime_state._reviewer_backend_execution_lock:
                        replay_history()

                runtime_state._reviewer_backend_execution_lock.release()
                try:
                    yield replay_snapshot
                finally:
                    runtime_state._reviewer_backend_execution_lock.acquire()
            else:
                replay_history()
            warm_up_elapsed_ms = (time.monotonic() - warm_up_start) * 1000
            backend_access._require_reviewer_backend_warmup_current(is_current)
            common._report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            save_start = time.monotonic()
            backend_access._require_reviewer_backend_warmup_current(is_current)
            persistence_error = cache_io._save_reviewer_backend_cache(
                reviewer,
                history,
                backend=backend,
                checkpoint_entries=checkpoint_writer.entries,
                write_context=checkpoint_writer.context,
            )
            if persistence_error is not None and on_cache_persistence_error is not None:
                on_cache_persistence_error(persistence_error)
            save_elapsed_ms = (time.monotonic() - save_start) * 1000
            backend_access._require_reviewer_backend_warmup_current(is_current)
        if not _publish_reviewer_backend_state(
            key,
            replay._resident_state_identity(history),
            expected_generation=warmup_generation,
            reviewer=reviewer,
        ):
            return False
        logger.debug(
            "warmed RWKV reviewer state: reviews=%s model=%s state_precision=%s "
            "restore_elapsed_ms=%.1f "
            "history_elapsed_ms=%.1f warm_up_elapsed_ms=%.1f "
            "save_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(history.reviews),
            models._rwkv_model(),
            settings._rwkv_state_precision(),
            restore_elapsed_ms,
            history_elapsed_ms,
            warm_up_elapsed_ms,
            save_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
        full_warm_up_completed = True
        return True
    except _ReviewerBackendWarmupInvalidated:
        return False
    except Exception:
        logger.exception("RWKV historical warm-up failed")
        return False
    finally:
        try:
            cache_io._finish_rwkv_state_cache_checkpoint_writes_safely(backend)
        finally:
            try:
                backend_access._finish_reviewer_backend_warmup(key, warmup_generation)
                if revalidated:
                    cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(
                        reviewer
                    )
            finally:
                runtime_state._reviewer_backend_execution_lock.release()
                if full_warm_up_completed:
                    # Drop the history and checkpoint prefixes before trimming;
                    # the state-store connection has also been closed above.
                    del checkpoint_writer, history
                    common._release_rwkv_free_memory()


def warm_up_rwkv_state(
    mw: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
) -> bool:
    """Warm and persist RWKV state for the current desktop collection."""

    models.configure_reviewer_backend_from_environment()
    if runtime_state._reviewer_backend is None:
        return False

    record_retrievability_cache = (
        record_retrievability_cache or require_retrievability_cache
    )
    return _warm_up_reviewer_backend(
        SimpleNamespace(mw=mw),
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
        record_retrievability_cache=record_retrievability_cache,
        progress=progress,
        on_cache_persistence_error=on_cache_persistence_error,
    )


def rwkv_state_cache_loading(mw: object) -> bool:
    """Return whether count preparation must wait for RWKV state restoration."""

    if (
        getattr(mw, "_rwkv_model_change_pending", None) is not None
        or getattr(mw, "_rwkv_state_cache_loading", False)
        or getattr(mw, "_rwkv_state_cache_recovery_scheduled", False)
    ):
        return True
    return _reviewer_backend_warmup_pending(SimpleNamespace(mw=mw))


def rwkv_state_declined(mw: object) -> bool:
    return bool(getattr(mw, "_rwkv_state_declined", False))
