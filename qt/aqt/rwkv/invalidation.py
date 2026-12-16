# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Invalidate scheduler state in response to collection and queue changes."""

from __future__ import annotations

import time
from collections.abc import Sequence
from types import SimpleNamespace

from anki import collection_pb2
from aqt.rwkv import (
    backend_access,
    cache_metadata,
    common,
    constants,
    deck_counts,
    input_rows,
    mutations,
    presets,
    queue_context,
    queue_publish,
    queue_scores,
    review_history,
    runtime_state,
    undo,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import _RwkvReconciledCollectionChange
from aqt.rwkv_backend import _trace_resident_state_invalidated


def _invalidate_rwkv_review_input_caches(mw: object) -> int:
    with runtime_state.lifecycle.lock:
        runtime_state._dynamic_desired_retention_generation += 1
        generation = runtime_state._dynamic_desired_retention_generation
    queue_context._clear_rwkv_review_queue_score_cache()
    input_rows._rwkv_review_input_batch_module_cache.clear()
    with runtime_state._rwkv_score_prewarm_lock:
        runtime_state._rwkv_score_prewarm_in_flight.clear()

    reviewer = SimpleNamespace(mw=mw)
    queue_publish._clear_rwkv_review_queue_scores(reviewer)
    active_reviewer = getattr(mw, "reviewer", None)
    if active_reviewer is not None:
        setattr(
            active_reviewer,
            constants._RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR,
            generation,
        )
    deck_counts.clear_deck_browser_rwkv_count_scores(mw)
    return generation


def dynamic_desired_retention_did_change(mw: object) -> None:
    """Invalidate RWKV targets and refresh study queues after provider changes."""

    generation = _invalidate_rwkv_review_input_caches(mw)

    reset = getattr(mw, "reset", None)
    if callable(reset):
        reset()

    logger.debug(
        "RWKV Dynamic DR caches invalidated: generation=%s",
        generation,
    )


def collection_content_did_change(mw: object, initiator: object | None) -> None:
    """Refresh content-dependent inputs without discarding unchanged RWKV state."""

    runtime_state._clear_rwkv_stats_result_memo()
    reviewer = SimpleNamespace(mw=mw)
    reconciled_change = mutations._take_reconciled_collection_change(reviewer)
    if reconciled_change is not None:
        _preserve_reconciled_non_queue_collection_change(
            reviewer,
            reconciled_change,
            reason="collection content mutation",
        )
        return

    changed_card_ids = _collection_content_change_card_ids(reviewer, initiator)
    if presets._fsrs_preset_overlay_has_routing_rules(reviewer) and not (
        changed_card_ids
        and _changed_cards_keep_rwkv_preset_routing(reviewer, changed_card_ids)
    ):
        fsrs_preset_resolution_did_change(mw, initiator=initiator)
        _invalidate_rwkv_review_input_caches(mw)
        return

    generation = _invalidate_rwkv_review_input_caches(mw)
    cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(reviewer)
    logger.debug(
        "RWKV resident state retained after collection content mutation: "
        "cards=%s generation=%s",
        len(changed_card_ids),
        generation,
    )


def _collection_content_change_card_ids(
    reviewer: object,
    initiator: object | None,
) -> tuple[int, ...]:
    nested_editor = getattr(initiator, "editor", None)
    card = getattr(initiator, "card", None)
    if card is None:
        card = getattr(nested_editor, "card", None)
    card_id = common._valid_card_id(getattr(card, "id", None))
    note_id = common._valid_card_id(getattr(initiator, "nid", None))
    if note_id is None:
        note_id = common._valid_card_id(getattr(nested_editor, "nid", None))
    if note_id is None:
        note = getattr(initiator, "note", None)
        if note is None:
            note = getattr(nested_editor, "note", None)
        note_id = common._valid_card_id(getattr(note, "id", None))

    if note_id is None:
        return (card_id,) if card_id is not None else ()

    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return ()

    try:
        card_ids = [
            valid_card_id
            for value in list_rows("select id from cards where nid = ?", note_id)
            if (valid_card_id := common._valid_card_id(value)) is not None
        ]
    except Exception:
        logger.debug(
            "failed to resolve changed note cards for RWKV preset comparison",
            exc_info=True,
        )
        return ()

    return tuple(dict.fromkeys(card_ids))


def _changed_cards_keep_rwkv_preset_routing(
    reviewer: object,
    card_ids: Sequence[int],
) -> bool:
    historical_card_ids = review_history._historical_rwkv_card_ids(reviewer, card_ids)
    if historical_card_ids is None:
        return False

    cache = runtime_state._resolved_preset_id_cache.get(
        presets._preset_id_cache_key(reviewer), {}
    )
    if any(card_id not in cache for card_id in historical_card_ids):
        return False
    previous_preset_ids = {card_id: cache[card_id] for card_id in historical_card_ids}

    current_preset_ids = presets._refresh_resolved_fsrs_preset_ids(reviewer, card_ids)
    return all(
        current_preset_ids.get(card_id) == previous_preset_id
        for card_id, previous_preset_id in previous_preset_ids.items()
    )


def _mutation_reason(
    reason: str,
    mw: object,
    initiator: object | None,
    changes: collection_pb2.OpChanges | None,
) -> str:
    if getattr(mw, "_legacy_reset_in_progress", False):
        return f"{reason} (legacy reset)"
    flags = ",".join(_changed_fields(changes)) if changes is not None else "unknown"
    source = type(initiator).__name__ if initiator is not None else "unknown"
    return f"{reason} changes={flags} initiator={source}"


def _changed_fields(changes: collection_pb2.OpChanges) -> list[str]:
    return [field.name for field, value in changes.ListFields() if value is True]


def fsrs_preset_resolution_did_change(
    mw: object,
    *,
    initiator: object | None = None,
    changes: collection_pb2.OpChanges | None = None,
) -> None:
    """Discard resident state and preset assignments after collection changes."""

    runtime_state._clear_rwkv_stats_result_memo()
    reviewer = SimpleNamespace(mw=mw)
    reconciled_change = mutations._take_reconciled_collection_change(reviewer)
    if reconciled_change is not None:
        _preserve_reconciled_non_queue_collection_change(
            reviewer,
            reconciled_change,
            reason="collection routing mutation",
        )
        return

    warmup._invalidate_reviewer_backend_state(
        reviewer,
        reason=_mutation_reason("collection routing mutation", mw, initiator, changes),
        keep_revalidation_candidate=True,
    )
    presets._invalidate_resolved_preset_id_cache(reviewer)


def _prune_removed_cards_from_review_queue_scores(
    reviewer: object,
    removed_card_ids: tuple[int, ...],
) -> bool:
    """Keep installed queue scores after a reconciled removal of cards.

    The resident state is unchanged by the removal, so every other card's
    score is still current and only the removed cards' scores are dropped
    instead of rescoring the whole deck.
    """

    start = time.monotonic()
    deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        return False
    scores = queue_scores._rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if scores is None:
        return False
    targets = (
        queue_scores._rwkv_review_queue_target_map_for_deck(reviewer, deck_id) or {}
    )
    removed = set(removed_card_ids)

    with runtime_state.lifecycle.lock:
        fresh_for_backend_state = (
            runtime_state._rwkv_review_queue_score_generations.get(deck_id)
            == backend_access._reviewer_backend_state_generation()
        )
        # Stale in-flight scoring must not reinstall removed cards.
        runtime_state._rwkv_study_queue_generation += 1
        generation = runtime_state._rwkv_study_queue_generation
    with runtime_state._rwkv_score_prewarm_lock:
        runtime_state._rwkv_score_prewarm_in_flight.clear()

    retained_scores = sorted(
        (card_id, score) for card_id, score in scores.items() if card_id not in removed
    )
    if not queue_publish._set_rwkv_review_queue_scores(
        reviewer,
        deck_id,
        retained_scores,
        target_retentions_by_card_id={
            card_id: target
            for card_id, target in targets.items()
            if card_id not in removed
        },
        fresh_for_backend_state=fresh_for_backend_state,
    ):
        return False

    presets._invalidate_resolved_preset_id_cache(reviewer, card_ids=removed_card_ids)
    deck_counts.clear_deck_browser_rwkv_count_scores(getattr(reviewer, "mw", None))
    cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(reviewer)
    logger.debug(
        "RWKV queue scores pruned after reconciled card removal: deck_id=%s "
        "removed=%s retained=%s generation=%s elapsed_ms=%.1f",
        deck_id,
        len(removed),
        len(retained_scores),
        generation,
        (time.monotonic() - start) * 1000,
    )
    return True


def _preserve_reconciled_non_queue_collection_change(
    reviewer: object,
    reconciled_change: _RwkvReconciledCollectionChange,
    *,
    reason: str,
) -> None:
    mw = getattr(reviewer, "mw", None)
    generation = _invalidate_rwkv_review_input_caches(mw)
    if not reconciled_change.card_ids:
        presets._invalidate_resolved_preset_id_cache(reviewer)
    cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(reviewer)
    logger.debug(
        "RWKV resident state retained after reconciled %s: generation=%s",
        reason,
        generation,
    )


def study_queues_did_change(
    mw: object,
    initiator: object | None,
    changes: collection_pb2.OpChanges | None = None,
) -> None:
    """Discard RWKV queue work after a non-answer study-queue mutation."""

    # Undo does not bump the collection modification time used by its key.
    runtime_state._clear_rwkv_stats_result_memo()
    reviewer = getattr(mw, "reviewer", None)
    if reviewer is not None:
        setattr(reviewer, constants._RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False)
    if reviewer is not None and (
        initiator is reviewer
        or undo._consume_reviewer_handled_study_queue_change(reviewer)
    ):
        return

    transient_reviewer = SimpleNamespace(mw=mw)
    reconciled_change = mutations._take_reconciled_collection_change(
        reviewer or transient_reviewer
    )
    if (
        reconciled_change is not None
        and reconciled_change.removed_card_ids
        and _prune_removed_cards_from_review_queue_scores(
            transient_reviewer,
            reconciled_change.removed_card_ids,
        )
    ):
        if reviewer is not None:
            setattr(reviewer, constants._RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, True)
        return
    mutation_reconciled = reconciled_change is not None
    deck_browser = getattr(mw, "deckBrowser", None)
    resident_state_preserved = mutation_reconciled or (
        changes is not None
        and changes.config
        and deck_browser is not None
        and initiator is deck_browser
        and not any(
            (
                changes.card,
                changes.note,
                changes.deck,
                changes.tag,
                changes.notetype,
                changes.deck_config,
            )
        )
    )
    if resident_state_preserved:
        try:
            queue_publish._clear_rwkv_review_queue_scores(transient_reviewer)
        except Exception:
            logger.exception(
                "failed to clear RWKV queue scores after queue-only mutation"
            )
        cache_metadata._refresh_ready_rwkv_state_cache_collection_mod(
            transient_reviewer
        )
    else:
        warmup._invalidate_reviewer_backend_state(
            transient_reviewer,
            reason=_mutation_reason("study queue mutation", mw, initiator, changes),
            keep_revalidation_candidate=True,
        )
    with runtime_state.lifecycle.lock:
        runtime_state._rwkv_study_queue_generation += 1
        generation = runtime_state._rwkv_study_queue_generation
    queue_context._clear_rwkv_review_queue_score_cache()
    input_rows._rwkv_review_input_batch_module_cache.clear()
    with runtime_state._rwkv_score_prewarm_lock:
        runtime_state._rwkv_score_prewarm_in_flight.clear()

    presets._invalidate_resolved_preset_id_cache(transient_reviewer)
    deck_counts.clear_deck_browser_rwkv_count_scores(mw)
    fields = _changed_fields(changes) if changes is not None else None
    source = type(initiator).__name__ if initiator is not None else None
    _trace_resident_state_invalidated(
        "study queue caches",
        generation=generation,
        initiator=source,
        resident_state_preserved=bool(resident_state_preserved),
        mutation_reconciled=mutation_reconciled,
        changes=fields,
    )
    logger.debug(
        "RWKV study queue caches invalidated: generation=%s initiator=%s "
        "resident_state_preserved=%s mutation_reconciled=%s changes=%s",
        generation,
        source,
        resident_state_preserved,
        mutation_reconciled,
        fields,
    )
