# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Reconcile collection mutations and Grade Now with the resident backend."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

from anki import collection_pb2
from anki.utils import ids2str
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    constants,
    presets,
    queue_publish,
    review_history,
    runtime_state,
    scheduling_states,
    warmup,
)
from aqt.rwkv.common import _T, logger
from aqt.rwkv.contracts import (
    RwkvCollectionMutationReconciliation,
    RwkvGradeNowReconciliation,
    _RwkvCollectionMutationRollbackEntry,
    _RwkvGradeNowCardHistory,
    _RwkvGradeNowReconciliationUnavailable,
    _RwkvReconciledCollectionChange,
)
from aqt.rwkv_backend import _RWKV_REVIEW_UNDO_LIMIT
from aqt.rwkv_history_rows import (
    _benchmark_retained_historical_review_starts,
    _benchmark_retained_historical_review_state,
    _historical_review_day_offset,
    _historical_review_queue,
    _historical_review_state,
    _historical_review_state_kinds,
)
from aqt.rwkv_types import RwkvReviewIdentity, RwkvReviewInput


def _reconciled_collection_change_owner(reviewer: object) -> object:
    return getattr(reviewer, "mw", None) or reviewer


def _mark_collection_change_reconciled(
    reviewer: object,
    *,
    card_ids: tuple[int, ...] = (),
    removed_card_ids: tuple[int, ...] = (),
) -> None:
    owner = _reconciled_collection_change_owner(reviewer)
    change = _RwkvReconciledCollectionChange(
        cache_metadata._rwkv_collection_modified(reviewer),
        card_ids=card_ids,
        removed_card_ids=removed_card_ids,
    )
    with runtime_state._reviewer_backend_state_lock:
        pending = getattr(
            owner, constants._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ()
        )
        pending = (*pending, change)[-64:]
        for target in (owner, reviewer, getattr(owner, "reviewer", None)):
            if target is not None:
                setattr(
                    target,
                    constants._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR,
                    pending,
                )


def _take_reconciled_collection_change(
    reviewer: object,
) -> _RwkvReconciledCollectionChange | None:
    owner = _reconciled_collection_change_owner(reviewer)
    if not getattr(
        owner, constants._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ()
    ):
        return None
    # Read the collection outside the lock shared with prediction access.
    current_mod = cache_metadata._rwkv_collection_modified(reviewer)
    with runtime_state._reviewer_backend_state_lock:
        pending = getattr(
            owner, constants._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ()
        )
        if not pending:
            return None
        newest_mod = pending[-1].collection_mod
        valid = newest_mod is None or current_mod is None or current_mod == newest_mod
        remaining = pending[1:] if valid else ()
        for target in (owner, reviewer, getattr(owner, "reviewer", None)):
            if target is not None:
                setattr(
                    target,
                    constants._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR,
                    remaining,
                )
        return pending[0] if valid else None


def run_collection_mutation_preserving_rwkv_state(
    col: object,
    mutation: Callable[[], _T],
    *,
    card_ids: Sequence[int] = (),
    note_ids: Sequence[int] = (),
    require_no_preset_overlay: bool = False,
    force_reconciliation: bool = False,
) -> _T:
    """Run a known non-review mutation and retain unchanged recurrent history."""

    import aqt

    mw = aqt.mw
    reviewer = (
        getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
        if mw is not None and getattr(mw, "col", None) is col
        else SimpleNamespace(mw=SimpleNamespace(col=col))
    )
    resolved_card_ids = _rwkv_collection_mutation_card_ids(
        reviewer,
        card_ids=card_ids,
        note_ids=note_ids,
    )
    reconciliation = (
        prepare_collection_mutation_reconciliation(
            reviewer,
            resolved_card_ids,
            require_no_preset_overlay=require_no_preset_overlay,
        )
        if resolved_card_ids is not None
        else None
    )
    result = mutation()
    changes = (
        result
        if isinstance(result, collection_pb2.OpChanges)
        else getattr(result, "changes", None)
    )
    if force_reconciliation or (
        isinstance(changes, collection_pb2.OpChanges)
        and _rwkv_operation_changes_require_reconciliation(changes)
    ):
        record_collection_mutation_reconciliation(reconciliation)
    return result


def _rwkv_operation_changes_require_reconciliation(
    changes: collection_pb2.OpChanges,
) -> bool:
    return any(
        (
            changes.study_queues,
            changes.card,
            changes.note,
            changes.deck,
            changes.tag,
            changes.notetype,
            changes.config,
            changes.deck_config,
        )
    )


def prepare_collection_mutation_reconciliation(
    reviewer: object,
    card_ids: Sequence[int] = (),
    *,
    require_no_preset_overlay: bool = False,
) -> RwkvCollectionMutationReconciliation | None:
    """Capture identity routing for a non-review collection mutation."""

    valid_card_ids = tuple(
        dict.fromkeys(
            card_id
            for value in card_ids
            if (card_id := common._valid_card_id(value)) is not None
        )
    )
    if require_no_preset_overlay and presets._fsrs_preset_overlay_has_routing_rules(
        reviewer
    ):
        return None

    mutation_context = backend_access._capture_reviewer_backend_mutation_context(
        reviewer
    )
    if mutation_context is None:
        return None
    warmup_key = backend_access._reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None
    with runtime_state._reviewer_backend_state_lock:
        if (
            not backend_access._reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            )
            or warmup_key in runtime_state._reviewer_backend_warmup_pending_generations
            or warmup_key not in runtime_state._reviewer_backend_warmup_states
        ):
            return None
        warmup_generation = runtime_state._reviewer_backend_warmup_generations.get(
            warmup_key, 0
        )

    historical_card_ids = review_history._historical_rwkv_card_ids(
        reviewer, valid_card_ids
    )
    if historical_card_ids is None:
        return None
    identities_by_card_id = _rwkv_identities_for_card_ids(
        reviewer,
        historical_card_ids,
    )
    if identities_by_card_id is None:
        return None

    return RwkvCollectionMutationReconciliation(
        reviewer=reviewer,
        mutation_context=mutation_context,
        warmup_key=warmup_key,
        warmup_generation=warmup_generation,
        card_ids=valid_card_ids,
        historical_card_ids=frozenset(historical_card_ids),
        identities_by_card_id=identities_by_card_id,
        require_no_preset_overlay=require_no_preset_overlay,
        previous_undo_counter=common._current_undo_counter(reviewer),
    )


def record_collection_mutation_reconciliation(
    reconciliation: RwkvCollectionMutationReconciliation | None,
) -> bool:
    """Preserve resident state when a non-review mutation kept history routing."""

    if reconciliation is None:
        return False

    reviewer = reconciliation.reviewer
    mutation_context = reconciliation.mutation_context
    try:
        removed_historical_card_ids = (
            _require_collection_mutation_reconciliation_current(reconciliation)
        )
        reconciliation = _retain_resident_state_after_historical_removal(
            reconciliation,
            removed_historical_card_ids,
        )
        _save_collection_mutation_rollback_entry(reconciliation)
        _mark_collection_change_reconciled(
            reviewer,
            card_ids=reconciliation.card_ids,
            removed_card_ids=_removed_card_ids(reviewer, reconciliation.card_ids),
        )
        logger.debug(
            "RWKV collection mutation reconciled: cards=%s historical=%s",
            len(reconciliation.card_ids),
            len(reconciliation.historical_card_ids),
        )
        return True
    except _RwkvGradeNowReconciliationUnavailable as error:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation requires canonical recovery",
            expected_mutation_context=mutation_context,
        )
        logger.debug("RWKV collection mutation reconciliation skipped: %s", error)
        return False
    except Exception:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation reconciliation failed",
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV collection mutation reconciliation failed")
        return False
    finally:
        for card_id in reconciliation.card_ids:
            try:
                queue_publish._set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    None,
                    collection_backend=mutation_context.collection_backend,
                )
            except Exception:
                logger.exception("failed to clear changed card RWKV info score")


def _removed_card_ids(
    reviewer: object,
    card_ids: tuple[int, ...],
) -> tuple[int, ...]:
    """Return the mutation's cards when all of them were removed, else nothing."""

    if not card_ids:
        return ()
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return ()
    try:
        remaining = list_rows(f"select id from cards where id in {ids2str(card_ids)}")
    except Exception:
        logger.debug("failed to check RWKV mutation card removal", exc_info=True)
        return ()
    return () if remaining else card_ids


def _require_collection_mutation_reconciliation_current(
    reconciliation: RwkvCollectionMutationReconciliation,
) -> frozenset[int]:
    """Validate a reconciled mutation, returning historical cards it removed."""

    reviewer = reconciliation.reviewer
    if (
        reconciliation.require_no_preset_overlay
        and presets._fsrs_preset_overlay_has_routing_rules(reviewer)
    ):
        raise _RwkvGradeNowReconciliationUnavailable(
            "mutation routing became ambiguous"
        )

    current_historical_card_ids = review_history._historical_rwkv_card_ids(
        reviewer,
        reconciliation.card_ids,
    )
    if (
        current_historical_card_ids is None
        or frozenset(current_historical_card_ids) != reconciliation.historical_card_ids
    ):
        raise _RwkvGradeNowReconciliationUnavailable(
            "mutation changed canonical review membership"
        )

    presets._refresh_resolved_fsrs_preset_ids(reviewer, reconciliation.card_ids)
    current_identities = _rwkv_identities_for_card_ids(
        reviewer,
        current_historical_card_ids,
        allow_removed=True,
    )
    if current_identities is None:
        raise _RwkvGradeNowReconciliationUnavailable(
            "mutation RWKV identity routing is unavailable"
        )
    # Removed cards keep their review log; the resident state keeps their
    # reviews until the next canonical restore instead of replaying everything.
    removed_historical_card_ids = frozenset(
        reconciliation.historical_card_ids - current_identities.keys()
    )
    if current_identities != {
        card_id: identity
        for card_id, identity in reconciliation.identities_by_card_id.items()
        if card_id not in removed_historical_card_ids
    }:
        raise _RwkvGradeNowReconciliationUnavailable(
            "mutation changed RWKV identity routing"
        )

    if not reconciliation.historical_card_ids:
        if not _rwkv_collection_mutation_reconciliation_is_current(reconciliation):
            raise _RwkvGradeNowReconciliationUnavailable(
                "resident state changed during collection mutation"
            )
        return removed_historical_card_ids

    with runtime_state._reviewer_backend_execution_lock:
        if not _rwkv_collection_mutation_reconciliation_is_current(reconciliation):
            raise _RwkvGradeNowReconciliationUnavailable(
                "resident state changed during collection mutation"
            )
    return removed_historical_card_ids


def _retain_resident_state_after_historical_removal(
    reconciliation: RwkvCollectionMutationReconciliation,
    removed_historical_card_ids: frozenset[int],
) -> RwkvCollectionMutationReconciliation:
    """Keep resident state that still includes reviews of removed cards.

    The canonical history no longer contains those reviews, so the resident
    identity becomes unknown: it is neither persisted nor trusted as the cache
    identity, and the next canonical restore replays without them. Undo keeps
    working because the returned reconciliation records the new generation.
    """

    if not removed_historical_card_ids:
        return reconciliation
    warmup._mark_reviewer_backend_identity_unknown(
        reconciliation.reviewer,
        reason="historical cards removed",
        expected_mutation_context=reconciliation.mutation_context,
    )
    with runtime_state._reviewer_backend_state_lock:
        warmup_generation = runtime_state._reviewer_backend_warmup_generations.get(
            reconciliation.warmup_key,
            0,
        )
    logger.info(
        "RWKV resident state kept after removing cards with review history: "
        "cards=%s generation=%s",
        len(removed_historical_card_ids),
        warmup_generation,
    )
    return replace(reconciliation, warmup_generation=warmup_generation)


def _save_collection_mutation_rollback_entry(
    reconciliation: RwkvCollectionMutationReconciliation,
) -> None:
    counter = common._current_undo_counter(reconciliation.reviewer)
    if (
        counter is None
        or reconciliation.previous_undo_counter is None
        or counter == reconciliation.previous_undo_counter
    ):
        return
    runtime_state._rwkv_collection_mutation_redo_entries.clear()
    _append_bounded_collection_mutation_entry(
        runtime_state._rwkv_collection_mutation_undo_entries,
        _RwkvCollectionMutationRollbackEntry(
            counter=counter,
            reconciliation=reconciliation,
        ),
    )


def _append_bounded_collection_mutation_entry(
    entries: list[_RwkvCollectionMutationRollbackEntry],
    entry: _RwkvCollectionMutationRollbackEntry,
) -> None:
    entries.append(entry)
    del entries[:-_RWKV_REVIEW_UNDO_LIMIT]


def _rwkv_collection_mutation_reconciliation_is_current(
    reconciliation: RwkvCollectionMutationReconciliation,
) -> bool:
    reviewer = reconciliation.reviewer
    with runtime_state._reviewer_backend_state_lock:
        return (
            backend_access._reviewer_backend_mutation_context_is_current(
                reconciliation.mutation_context,
                reviewer,
            )
            and backend_access._reviewer_backend_warmup_key(reviewer)
            == reconciliation.warmup_key
            and runtime_state._reviewer_backend_warmup_generations.get(
                reconciliation.warmup_key,
                0,
            )
            == reconciliation.warmup_generation
            and reconciliation.warmup_key
            not in runtime_state._reviewer_backend_warmup_pending_generations
            and reconciliation.warmup_key
            in runtime_state._reviewer_backend_warmup_states
        )


def _rwkv_collection_mutation_card_ids(
    reviewer: object,
    *,
    card_ids: Sequence[int],
    note_ids: Sequence[int],
) -> tuple[int, ...] | None:
    valid_card_ids = [
        card_id
        for value in card_ids
        if (card_id := common._valid_card_id(value)) is not None
    ]
    valid_note_ids = [
        note_id
        for value in note_ids
        if (note_id := common._valid_card_id(value)) is not None
    ]
    if valid_note_ids:
        col = common._collection(reviewer)
        db = getattr(col, "db", None)
        list_rows = getattr(db, "list", None)
        if not callable(list_rows):
            return None
        try:
            valid_card_ids.extend(
                card_id
                for value in list_rows(
                    f"select id from cards where nid in {ids2str(valid_note_ids)}"
                )
                if (card_id := common._valid_card_id(value)) is not None
            )
        except Exception:
            logger.debug(
                "failed to resolve note cards for RWKV collection mutation",
                exc_info=True,
            )
            return None
    return tuple(dict.fromkeys(valid_card_ids))


def _rwkv_identities_for_card_ids(
    reviewer: object,
    card_ids: Iterable[int],
    *,
    allow_removed: bool = False,
) -> dict[int, RwkvReviewIdentity] | None:
    valid_card_ids = tuple(dict.fromkeys(card_ids))
    if not valid_card_ids:
        return {}

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return None
    try:
        rows = all_rows(
            f"""
select id, nid, case when odid != 0 then odid else did end
from cards
where id in {ids2str(valid_card_ids)}
"""
        )
        presets._resolved_fsrs_preset_ids(reviewer, valid_card_ids)
    except Exception:
        logger.debug(
            "failed to resolve RWKV identities for collection mutation",
            exc_info=True,
        )
        return None

    identities: dict[int, RwkvReviewIdentity] = {}
    for row in rows:
        if len(row) < 3:
            return None
        card_id, note_id, deck_id = row[:3]
        if not (
            isinstance(card_id, int)
            and not isinstance(card_id, bool)
            and isinstance(note_id, int)
            and not isinstance(note_id, bool)
            and isinstance(deck_id, int)
            and not isinstance(deck_id, bool)
        ):
            return None
        identities[card_id] = RwkvReviewIdentity(
            card_id=card_id,
            note_id=note_id,
            deck_id=deck_id,
            preset_id=presets._preset_id(reviewer, card_id, deck_id),
        )
    return (
        identities if allow_removed or set(identities) == set(valid_card_ids) else None
    )


def prepare_grade_now_reconciliation(
    reviewer: object,
    card_ids: Sequence[int],
) -> RwkvGradeNowReconciliation | None:
    """Capture the append-only history needed to apply Grade Now incrementally."""

    valid_card_ids = tuple(
        dict.fromkeys(
            card_id
            for value in card_ids
            if (card_id := common._valid_card_id(value)) is not None
        )
    )
    if not valid_card_ids:
        return None

    mutation_context = backend_access._capture_reviewer_backend_mutation_context(
        reviewer
    )
    if mutation_context is None:
        return None
    backend = mutation_context.backend
    if not any(
        callable(getattr(backend, method, None))
        for method in ("review_inputs_answered", "review_input_answered")
    ):
        return None

    warmup_key = backend_access._reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None
    with runtime_state._reviewer_backend_state_lock:
        if (
            not backend_access._reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            )
            or warmup_key in runtime_state._reviewer_backend_warmup_pending_generations
            or warmup_key not in runtime_state._reviewer_backend_warmup_states
        ):
            return None
        warmup_generation = runtime_state._reviewer_backend_warmup_generations.get(
            warmup_key, 0
        )

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    get_card = getattr(col, "get_card", None)
    if not callable(scalar) or not callable(get_card):
        return None

    try:
        previous_last_review_id = scalar("select max(id) from revlog")
        if previous_last_review_id is None:
            previous_last_review_id = 0
        if not isinstance(previous_last_review_id, int) or isinstance(
            previous_last_review_id,
            bool,
        ):
            return None

        history_rows, _ignored = review_history._historical_rwkv_replay_rows(
            reviewer,
            deck_id=None,
            card_ids=valid_card_ids,
            ignored_review_ids=frozenset(
                cache_metadata._rwkv_state_cache_ignored_review_ids(
                    cache_metadata._read_rwkv_state_cache_metadata(reviewer)
                )
            ),
        )
        histories_by_card_id = _rwkv_grade_now_card_histories(history_rows)
        identities_by_card_id: dict[int, RwkvReviewIdentity] = {}
        for card_id in valid_card_ids:
            identity = scheduling_states.rwkv_review_identity(
                reviewer, get_card(card_id)
            )
            if identity is None:
                return None
            identities_by_card_id[card_id] = identity

        return RwkvGradeNowReconciliation(
            reviewer=reviewer,
            mutation_context=mutation_context,
            warmup_key=warmup_key,
            warmup_generation=warmup_generation,
            previous_last_review_id=previous_last_review_id,
            card_ids=valid_card_ids,
            identities_by_card_id=identities_by_card_id,
            histories_by_card_id=histories_by_card_id,
            previous_undo_counter=common._current_undo_counter(reviewer),
        )
    except Exception:
        logger.debug("RWKV Grade Now preparation failed", exc_info=True)
        return None


def record_grade_now_answers(
    reconciliation: RwkvGradeNowReconciliation | None,
) -> bool:
    """Apply a completed Grade Now operation to the resident RWKV state."""

    if reconciliation is None:
        return False

    reviewer = reconciliation.reviewer
    mutation_context = reconciliation.mutation_context
    collection_backend = mutation_context.collection_backend
    try:
        review_inputs = _rwkv_grade_now_review_inputs(reconciliation)
        with runtime_state._reviewer_backend_execution_lock:
            if not _rwkv_grade_now_reconciliation_is_current(reconciliation):
                raise _RwkvGradeNowReconciliationUnavailable(
                    "resident state changed while grading"
                )
            review_inputs_answered = getattr(
                mutation_context.backend,
                "review_inputs_answered",
                None,
            )
            backend_access._drop_reviewer_backend_revalidation_candidates(
                mutation_context.backend
            )
            if callable(review_inputs_answered):
                review_inputs_answered(reviewer, review_inputs)
            else:
                review_input_answered = getattr(
                    mutation_context.backend,
                    "review_input_answered",
                    None,
                )
                if not callable(review_input_answered):
                    raise _RwkvGradeNowReconciliationUnavailable(
                        "backend cannot apply external answers"
                    )
                for review_input in review_inputs:
                    review_input_answered(review_input)

            if review_inputs:
                warmup._mark_reviewer_backend_identity_unknown(
                    reviewer,
                    reason="Grade Now answered",
                    expected_mutation_context=mutation_context,
                )
            else:
                _save_collection_mutation_rollback_entry(
                    _grade_now_no_state_change_reconciliation(reconciliation)
                )

        _mark_collection_change_reconciled(reviewer)
        logger.debug(
            "RWKV Grade Now state reconciled: cards=%s reviews=%s",
            len(reconciliation.card_ids),
            len(review_inputs),
        )
        return True
    except _RwkvGradeNowReconciliationUnavailable as error:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="Grade Now requires canonical recovery",
            expected_mutation_context=mutation_context,
        )
        logger.debug("RWKV Grade Now reconciliation skipped: %s", error)
        return False
    except Exception:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="Grade Now reconciliation failed",
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV Grade Now reconciliation failed")
        return False
    finally:
        for card_id in reconciliation.card_ids:
            try:
                queue_publish._set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    None,
                    collection_backend=collection_backend,
                )
            except Exception:
                logger.exception("failed to clear graded card RWKV info score")


def _grade_now_no_state_change_reconciliation(
    reconciliation: RwkvGradeNowReconciliation,
) -> RwkvCollectionMutationReconciliation:
    historical_card_ids = frozenset(
        card_id
        for card_id, history in reconciliation.histories_by_card_id.items()
        if history.review_count
    )
    return RwkvCollectionMutationReconciliation(
        reviewer=reconciliation.reviewer,
        mutation_context=reconciliation.mutation_context,
        warmup_key=reconciliation.warmup_key,
        warmup_generation=reconciliation.warmup_generation,
        card_ids=reconciliation.card_ids,
        historical_card_ids=historical_card_ids,
        identities_by_card_id={
            card_id: reconciliation.identities_by_card_id[card_id]
            for card_id in historical_card_ids
        },
        require_no_preset_overlay=False,
        previous_undo_counter=reconciliation.previous_undo_counter,
    )


def _rwkv_grade_now_reconciliation_is_current(
    reconciliation: RwkvGradeNowReconciliation,
) -> bool:
    reviewer = reconciliation.reviewer
    with runtime_state._reviewer_backend_state_lock:
        return (
            backend_access._reviewer_backend_mutation_context_is_current(
                reconciliation.mutation_context,
                reviewer,
            )
            and backend_access._reviewer_backend_warmup_key(reviewer)
            == reconciliation.warmup_key
            and runtime_state._reviewer_backend_warmup_generations.get(
                reconciliation.warmup_key,
                0,
            )
            == reconciliation.warmup_generation
            and reconciliation.warmup_key
            not in runtime_state._reviewer_backend_warmup_pending_generations
            and reconciliation.warmup_key
            in runtime_state._reviewer_backend_warmup_states
        )


def _rwkv_grade_now_review_inputs(
    reconciliation: RwkvGradeNowReconciliation,
) -> list[RwkvReviewInput]:
    reconciliation = _rwkv_grade_now_reconciliation_with_current_identities(
        reconciliation
    )
    rows = _rwkv_grade_now_review_rows(
        reconciliation.reviewer,
        reconciliation.card_ids,
        after_review_id=reconciliation.previous_last_review_id,
    )
    rows_by_card_id: dict[int, Sequence[object]] = {}
    for row in rows:
        card_id = row[1] if len(row) > 1 else None
        if not isinstance(card_id, int) or isinstance(card_id, bool):
            raise _RwkvGradeNowReconciliationUnavailable(
                "Grade Now produced an invalid review row"
            )
        if card_id in rows_by_card_id:
            raise _RwkvGradeNowReconciliationUnavailable(
                "Grade Now produced multiple reviews for one card"
            )
        rows_by_card_id[card_id] = row

    if set(rows_by_card_id) != set(reconciliation.card_ids):
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now reviews were not an append-only suffix"
        )

    return [
        review_input
        for row in rows
        if (
            review_input := _rwkv_grade_now_review_input(
                reconciliation,
                row,
            )
        )
        is not None
    ]


def _rwkv_grade_now_reconciliation_with_current_identities(
    reconciliation: RwkvGradeNowReconciliation,
) -> RwkvGradeNowReconciliation:
    reviewer = reconciliation.reviewer
    col = common._collection(reviewer)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        raise _RwkvGradeNowReconciliationUnavailable("graded cards cannot be reloaded")

    presets._invalidate_resolved_preset_id_cache(
        reviewer,
        card_ids=reconciliation.card_ids,
    )
    identities_by_card_id: dict[int, RwkvReviewIdentity] = {}
    for card_id in reconciliation.card_ids:
        identity = scheduling_states.rwkv_review_identity(reviewer, get_card(card_id))
        if identity is None:
            raise _RwkvGradeNowReconciliationUnavailable(
                "graded card identity is unavailable"
            )
        previous_identity = reconciliation.identities_by_card_id[card_id]
        history = reconciliation.histories_by_card_id.get(
            card_id,
            _RwkvGradeNowCardHistory(),
        )
        if history.review_count and identity != previous_identity:
            raise _RwkvGradeNowReconciliationUnavailable(
                "Grade Now changed existing RWKV identity routing"
            )
        identities_by_card_id[card_id] = (
            previous_identity if history.review_count else identity
        )

    return replace(
        reconciliation,
        identities_by_card_id=identities_by_card_id,
    )


def _rwkv_grade_now_review_input(
    reconciliation: RwkvGradeNowReconciliation,
    row: Sequence[object],
) -> RwkvReviewInput | None:
    if len(row) < 9:
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now review row is incomplete"
        )
    (
        review_id,
        card_id,
        note_id,
        deck_id,
        ease,
        duration_millis,
        review_kind,
        interval_days,
        ease_factor,
    ) = row[:9]
    if not (
        isinstance(review_id, int)
        and not isinstance(review_id, bool)
        and isinstance(card_id, int)
        and not isinstance(card_id, bool)
        and isinstance(note_id, int)
        and not isinstance(note_id, bool)
        and isinstance(deck_id, int)
        and not isinstance(deck_id, bool)
        and isinstance(ease, int)
        and not isinstance(ease, bool)
        and isinstance(duration_millis, int)
        and not isinstance(duration_millis, bool)
        and isinstance(review_kind, int)
        and not isinstance(review_kind, bool)
        and isinstance(interval_days, int)
        and not isinstance(interval_days, bool)
        and isinstance(ease_factor, int)
        and not isinstance(ease_factor, bool)
    ):
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now review row has invalid fields"
        )
    if not 1 <= ease <= 4 or review_kind not in (0, 1, 2, 3, 4, 5):
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now review row has unsupported answer data"
        )
    if review_kind == 3 and ease_factor == 0:
        return None

    identity = reconciliation.identities_by_card_id.get(card_id)
    if identity is None or identity.note_id != note_id or identity.deck_id != deck_id:
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now changed RWKV identity routing"
        )

    history = reconciliation.histories_by_card_id.get(
        card_id,
        _RwkvGradeNowCardHistory(),
    )
    is_learning_start = review_kind == 0 and history.last_review_kind != 0
    if is_learning_start and history.review_count:
        raise _RwkvGradeNowReconciliationUnavailable(
            "Grade Now replaced an older retained learning sequence"
        )

    timing = common._timing_today(reconciliation.reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(days_elapsed, int) or not isinstance(next_day_at, int):
        raise _RwkvGradeNowReconciliationUnavailable("scheduler timing is unavailable")
    day_offset = _historical_review_day_offset(
        review_id,
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
    )
    if history.last_review_id is None:
        elapsed_days = -1
        elapsed_seconds = -1
    else:
        elapsed_seconds = max(0, (review_id - history.last_review_id) // 1000)
        elapsed_days = max(
            0,
            day_offset
            - _historical_review_day_offset(
                history.last_review_id,
                days_elapsed=days_elapsed,
                next_day_at=next_day_at,
            ),
        )

    historical_state = _historical_review_state(
        review_kind,
        is_learning_start=is_learning_start,
    )
    state_kind, normal_state_kind = _historical_review_state_kinds(review_kind)
    return RwkvReviewInput(
        identity=identity,
        is_query=False,
        ease=ease,
        duration_millis=duration_millis,
        card_type=historical_state,
        card_queue=_historical_review_queue(review_kind),
        card_due=None,
        interval_days=interval_days,
        ease_factor=ease_factor,
        reps=None,
        lapses=None,
        day_offset=day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
    )


def _rwkv_grade_now_card_histories(
    rows: Sequence[Sequence[object]],
    *,
    preserved_learning_start_cutoffs: Mapping[int, int] | None = None,
) -> dict[int, _RwkvGradeNowCardHistory]:
    retained_start_by_card = _benchmark_retained_historical_review_starts(
        rows,
        preserved_learning_start_cutoffs=preserved_learning_start_cutoffs,
    )
    histories: dict[int, _RwkvGradeNowCardHistory] = {}
    for index, row in enumerate(rows):
        if (
            _benchmark_retained_historical_review_state(
                index,
                row,
                retained_start_by_card,
            )
            is None
        ):
            continue
        if len(row) < 8:
            raise _RwkvGradeNowReconciliationUnavailable(
                "existing review row is incomplete"
            )
        review_id, card_id, review_kind = row[0], row[1], row[6]
        if not (
            isinstance(review_id, int)
            and not isinstance(review_id, bool)
            and isinstance(card_id, int)
            and not isinstance(card_id, bool)
            and isinstance(review_kind, int)
            and not isinstance(review_kind, bool)
        ):
            raise _RwkvGradeNowReconciliationUnavailable(
                "existing review row has invalid fields"
            )
        previous = histories.get(card_id, _RwkvGradeNowCardHistory())
        histories[card_id] = _RwkvGradeNowCardHistory(
            last_review_id=review_id,
            last_review_kind=review_kind,
            review_count=previous.review_count + 1,
        )
    return histories


def _latest_answer_excluded_from_rwkv_replay(reviewer: object, card_id: int) -> bool:
    try:
        db = getattr(common._collection(reviewer), "db", None)
        first = getattr(db, "first", None)
        if not callable(first):
            logger.debug("cannot check latest RWKV answer: database unavailable")
            return False
        row = first(
            "select type, factor from revlog where cid = ? order by id desc limit 1",
            card_id,
        )
        if (
            not isinstance(row, Sequence)
            or len(row) != 2
            or not all(type(value) is int for value in row)
        ):
            logger.debug("cannot check latest RWKV answer: unexpected revlog row")
            return False
        return tuple(row) == (3, 0)
    except Exception:
        logger.debug(
            "failed to check latest RWKV answer for card %s", card_id, exc_info=True
        )
        return False


def _rwkv_grade_now_review_rows(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    after_review_id: int,
) -> list[Sequence[object]]:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        raise _RwkvGradeNowReconciliationUnavailable("review database is unavailable")

    effective_deck_sql = "(case when c.odid != 0 then c.odid else c.did end)"
    return cast(
        list[Sequence[object]],
        all_rows(
            f"""
select
  r.id,
  r.cid,
  c.nid,
  {effective_deck_sql},
  r.ease,
  r.time,
  r.type,
  cast(r.ivl as integer),
  cast(r.factor as integer)
from revlog r
join cards c on c.id = r.cid
where r.id > ?
  and r.cid in {ids2str(card_ids)}
order by r.id, r.cid
""",
            after_review_id,
        ),
    )
