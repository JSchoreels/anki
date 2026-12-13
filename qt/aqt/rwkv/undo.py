# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Reconcile scheduler history and queue state after undo and redo."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    input_batches,
    mutations,
    presets,
    queue_context,
    queue_publish,
    runtime_state,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import _RwkvGradeNowReconciliationUnavailable
from aqt.rwkv_types import RwkvReviewerBackend


def record_collection_undo(changes: object) -> list[int]:
    """Reconcile RWKV state after Anki undoes a collection operation.

    Answered reviews restore a recurrent-state snapshot; known non-review
    mutations verify that canonical history routing remains unchanged.
    """

    return _record_collection_undo_or_redo(changes, redo=False)


def record_collection_redo(changes: object) -> list[int]:
    """Reconcile RWKV state after Anki redoes a collection operation.

    Answered reviews restore a recurrent-state snapshot; known non-review
    mutations verify that canonical history routing remains unchanged.
    """

    return _record_collection_undo_or_redo(changes, redo=True)


def _record_collection_undo_or_redo(changes: object, *, redo: bool) -> list[int]:
    backend = runtime_state._reviewer_backend
    if backend is None:
        return []

    operation = "review redo" if redo else "review undo"
    try:
        return _record_collection_undo_or_redo_with_backend(
            changes,
            redo=redo,
            backend=backend,
            operation=operation,
        )
    except Exception:
        warmup._invalidate_reviewer_backend_states(
            backend,
            reason=f"{operation} failed",
        )
        logger.exception("RWKV %s failed", operation)
        return []


def _record_collection_undo_or_redo_with_backend(
    changes: object,
    *,
    redo: bool,
    backend: RwkvReviewerBackend,
    operation: str,
) -> list[int]:
    counter = _undo_result_counter(changes)
    if counter is None:
        rwkv_trace.event("rewind_fallback", counter=None, reason="no undo counter")
        return []

    with runtime_state._reviewer_backend_state_lock:
        pending = any(
            key[0] == id(backend)
            for key in runtime_state._reviewer_backend_warmup_pending_generations
        )
        backend_changed = runtime_state._reviewer_backend is not backend
    if pending or backend_changed:
        warmup._invalidate_reviewer_backend_states(
            backend,
            reason=f"{operation} while RWKV state was pending",
        )
        logger.debug(
            "RWKV %s skipped: pending=%s backend_changed=%s",
            operation,
            pending,
            backend_changed,
        )
        rwkv_trace.event(
            "rewind_fallback",
            counter=counter,
            reason="state pending" if pending else "backend changed",
            handled=False,
        )
        return []

    next_counter = _undo_result_next_counter(changes)
    with runtime_state._reviewer_backend_execution_lock:
        with runtime_state._reviewer_backend_state_lock:
            pending = any(
                key[0] == id(backend)
                for key in runtime_state._reviewer_backend_warmup_pending_generations
            )
            backend_changed = runtime_state._reviewer_backend is not backend
        if pending or backend_changed:
            warmup._invalidate_reviewer_backend_states(
                backend,
                reason=f"{operation} while RWKV state was pending",
            )
            logger.debug(
                "RWKV %s skipped: pending=%s backend_changed=%s",
                operation,
                pending,
                backend_changed,
            )
            rwkv_trace.event(
                "rewind_fallback",
                counter=counter,
                reason="state pending" if pending else "backend changed",
                handled=False,
            )
            return []

        handler_name = "answer_redone" if redo else "answer_undone"
        handler = getattr(backend, handler_name, None)
        if callable(handler):
            backend_access._drop_reviewer_backend_revalidation_candidates(backend)
            restored = handler(counter, next_counter)
            if card_id := common._valid_card_id(restored):
                restored_card_ids = [card_id]
            elif isinstance(restored, Sequence) and not isinstance(restored, str):
                restored_card_ids = [
                    card_id
                    for value in restored
                    if (card_id := common._valid_card_id(value)) is not None
                ]
            else:
                restored_card_ids = []
            if restored_card_ids:
                warmup._mark_reviewer_backend_identities_unknown(
                    backend,
                    reason="review redone" if redo else "review undone",
                )
                return restored_card_ids

    handled = _record_collection_mutation_undo_or_redo(changes, redo=redo)
    rwkv_trace.event(
        "rewind_fallback",
        counter=counter,
        reason="no rollback frame" if callable(handler) else "no handler",
        handled=handled,
    )
    return []


def _record_collection_mutation_undo_or_redo(
    changes: object,
    *,
    redo: bool,
) -> bool:
    counter = _undo_result_counter(changes)
    if counter is None:
        return False

    source = (
        runtime_state._rwkv_collection_mutation_redo_entries
        if redo
        else runtime_state._rwkv_collection_mutation_undo_entries
    )
    destination = (
        runtime_state._rwkv_collection_mutation_undo_entries
        if redo
        else runtime_state._rwkv_collection_mutation_redo_entries
    )
    entry_index = next(
        (
            index
            for index in range(len(source) - 1, -1, -1)
            if source[index].counter == counter
        ),
        None,
    )
    if entry_index is None:
        return False

    entry = source.pop(entry_index)
    reconciliation = entry.reconciliation
    reviewer = reconciliation.reviewer
    try:
        removed_historical_card_ids = (
            mutations._require_collection_mutation_reconciliation_current(
                reconciliation
            )
        )
        reconciliation = mutations._retain_resident_state_after_historical_removal(
            reconciliation,
            removed_historical_card_ids,
        )
    except _RwkvGradeNowReconciliationUnavailable as error:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation undo/redo requires canonical recovery",
            expected_mutation_context=reconciliation.mutation_context,
        )
        logger.debug("RWKV collection mutation undo/redo skipped: %s", error)
        return False
    except Exception:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation undo/redo reconciliation failed",
            expected_mutation_context=reconciliation.mutation_context,
        )
        logger.exception("RWKV collection mutation undo/redo reconciliation failed")
        return False

    next_counter = _undo_result_next_counter(changes)
    mutations._append_bounded_collection_mutation_entry(
        destination,
        replace(
            entry,
            counter=next_counter if next_counter is not None else counter,
            reconciliation=reconciliation,
        ),
    )
    mutations._mark_collection_change_reconciled(reviewer)
    for card_id in reconciliation.card_ids:
        try:
            queue_publish._set_rwkv_card_info_score(
                reviewer,
                card_id,
                None,
                collection_backend=reconciliation.mutation_context.collection_backend,
            )
        except Exception:
            logger.exception("failed to clear undo/redo card RWKV info score")
    logger.debug(
        "RWKV collection mutation %s reconciled: cards=%s historical=%s",
        "redo" if redo else "undo",
        len(reconciliation.card_ids),
        len(reconciliation.historical_card_ids),
    )
    return True


def queue_reviewer_undo_card_ids(reviewer: object, card_ids: Sequence[int]) -> None:
    valid_card_ids = [
        card_id
        for value in card_ids
        if (card_id := common._valid_card_id(value)) is not None
    ]
    if not valid_card_ids:
        return

    rwkv_trace.event("undo_cards_queued", card_ids=valid_card_ids[:20])
    _invalidate_reviewer_transient_scores_after_undo(reviewer, valid_card_ids)
    synthetic_states = getattr(
        reviewer,
        constants._REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
        None,
    )
    if isinstance(synthetic_states, dict):
        for card_id in valid_card_ids:
            synthetic_states.pop(card_id, None)

    queue = getattr(reviewer, constants._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    if not isinstance(queue, list):
        queue = []
        setattr(reviewer, constants._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, queue)
    queue.extend(valid_card_ids)
    mark_reviewer_study_queue_change_handled(reviewer)

    answered_ids = getattr(reviewer, "_answeredIds", None)
    if not isinstance(answered_ids, list):
        return

    for card_id in valid_card_ids:
        for index in range(len(answered_ids) - 1, -1, -1):
            if answered_ids[index] == card_id:
                del answered_ids[index]
                break


def apply_reviewer_redo_card_ids(reviewer: object, card_ids: Sequence[int]) -> None:
    """Update reviewer-local caches after RWKV state has applied a review redo."""

    valid_card_ids = [
        card_id
        for value in card_ids
        if (card_id := common._valid_card_id(value)) is not None
    ]
    if not valid_card_ids:
        return

    _invalidate_reviewer_transient_scores_after_redo(reviewer, valid_card_ids)
    if getattr(getattr(reviewer, "card", None), "id", None) in valid_card_ids:
        # Redo answered the visible card again, so allow the queue refresh
        # to move on instead of preserving it as an undo-restored card.
        setattr(reviewer, "_rwkv_undo_restored_card_active", False)
    queue = getattr(reviewer, constants._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    if isinstance(queue, list):
        for card_id in valid_card_ids:
            for index in range(len(queue) - 1, -1, -1):
                if queue[index] == card_id:
                    del queue[index]
                    break

    answered_ids = getattr(reviewer, "_answeredIds", None)
    if isinstance(answered_ids, list):
        answered_ids.extend(valid_card_ids)
    mark_reviewer_study_queue_change_handled(reviewer)


def _invalidate_reviewer_transient_scores_after_undo(
    reviewer: object,
    card_ids: Sequence[int],
) -> None:
    runtime_state._rwkv_review_queue_score_generations.clear()
    _mark_rwkv_review_input_cards_dirty_after_undo(reviewer, card_ids)
    presets._invalidate_resolved_preset_id_cache(reviewer, card_ids=card_ids)
    for card_id in card_ids:
        queue_publish._set_rwkv_card_info_score(reviewer, card_id, None)


def _invalidate_reviewer_transient_scores_after_redo(
    reviewer: object,
    card_ids: Sequence[int],
) -> None:
    runtime_state._rwkv_review_queue_score_generations.clear()
    cache = input_batches._rwkv_review_input_batch_cache(reviewer)
    collection_key = queue_context._rwkv_review_collection_key(reviewer)
    if collection_key is not None:
        for cache_key, cached in list(cache.items()):
            if cache_key[5] != collection_key:
                continue
            cache[cache_key] = replace(
                cached,
                session_answered_ids=tuple((*cached.session_answered_ids, *card_ids)),
                dirty_card_ids=tuple(
                    dict.fromkeys((*cached.dirty_card_ids, *card_ids))
                ),
            )
    presets._invalidate_resolved_preset_id_cache(reviewer, card_ids=card_ids)
    for card_id in card_ids:
        queue_publish._set_rwkv_card_info_score(reviewer, card_id, None)


def _mark_rwkv_review_input_cards_dirty_after_undo(
    reviewer: object,
    card_ids: Sequence[int],
) -> None:
    cache = input_batches._rwkv_review_input_batch_cache(reviewer)
    collection_key = queue_context._rwkv_review_collection_key(reviewer)
    if collection_key is None:
        return

    for cache_key, cached in list(cache.items()):
        if cache_key[5] != collection_key:
            continue

        processed_answered_ids = list(cached.session_answered_ids)
        for card_id in card_ids:
            for index in range(len(processed_answered_ids) - 1, -1, -1):
                if processed_answered_ids[index] == card_id:
                    del processed_answered_ids[index]
                    break

        cache[cache_key] = replace(
            cached,
            session_answered_ids=tuple(processed_answered_ids),
            dirty_card_ids=tuple(dict.fromkeys((*cached.dirty_card_ids, *card_ids))),
        )


def pop_reviewer_undo_card_id(reviewer: object) -> int | None:
    queue = getattr(reviewer, constants._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    if not isinstance(queue, list):
        return None

    while queue:
        if card_id := common._valid_card_id(queue.pop(0)):
            return card_id
    return None


def reviewer_has_undo_card_ids(reviewer: object) -> bool:
    queue = getattr(reviewer, constants._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    return isinstance(queue, list) and any(
        common._valid_card_id(value) is not None for value in queue
    )


def mark_reviewer_study_queue_change_handled(reviewer: object) -> None:
    """Keep the generic change hook from invalidating an applied RWKV mutation."""

    setattr(reviewer, constants._RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, True)


def _consume_reviewer_handled_study_queue_change(reviewer: object) -> bool:
    if not bool(
        getattr(
            reviewer, constants._RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, False
        )
    ):
        return False
    setattr(reviewer, constants._RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, False)
    return True


def _undo_result_counter(changes: object) -> int | None:
    return common._valid_counter(getattr(changes, "counter", None))


def _undo_result_next_counter(changes: object) -> int | None:
    return common._valid_counter(
        getattr(getattr(changes, "new_status", None), "last_step", None)
    )
