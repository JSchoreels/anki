# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Record reviewer answers and update the affected queue scores."""

from __future__ import annotations

import time
from typing import cast

from anki import scheduler_pb2
from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    calibration,
    common,
    constants,
    invalidation,
    mutations,
    presets,
    queue_context,
    queue_publish,
    queue_scores,
    review_history,
    runtime_state,
    scheduling_states,
    settings,
    warmup,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewQueueScoreResult,
    _ReviewerBackendMutationContext,
    _RwkvAnswerPresetOverride,
    _RwkvLiveAnswerReplayPresetUnavailable,
    _RwkvPendingAnswerState,
    _RwkvSyntheticAnswerState,
)
from aqt.rwkv_history_rows import (
    _benchmark_retained_historical_review_rows,
    _historical_preset_id_for_review,
)
from aqt.rwkv_types import RwkvReviewState


def invalidate_reviewer_answer_state(reviewer: object) -> None:
    """Discard derived data after an interrupted post-commit answer update."""

    warmup._invalidate_reviewer_backend_state(reviewer, reason="answer update failed")
    # Reject in-flight scores based on the old state and require a rebuild
    # before the next selection, even with precomputation enabled.
    invalidation._invalidate_rwkv_review_input_caches(getattr(reviewer, "mw"))


def record_reviewer_answer(
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    """Update desktop RWKV state after a real review has been answered.

    This serializes with prediction work and must run on a background worker.
    """

    with rwkv_trace.span("state_advance", card_id=common._card_id(card)):
        _record_reviewer_answer(reviewer, card, ease)


def _record_reviewer_answer(
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    card_id = common._card_id(card)
    collection_backend = getattr(common._collection(reviewer), "_backend", None)
    mutation_context: _ReviewerBackendMutationContext | None = None
    try:
        mutation_context = backend_access._capture_reviewer_backend_mutation_context(
            reviewer
        )
        if mutation_context is None:
            rwkv_trace.event(
                "state_advance_skipped", card_id=card_id, reason="no mutation context"
            )
            return
        backend = mutation_context.backend
        collection_backend = mutation_context.collection_backend
        if not backend_access._reviewer_backend_mutation_context_is_current(
            mutation_context,
            reviewer,
        ):
            rwkv_trace.event(
                "state_advance_skipped",
                card_id=card_id,
                reason="backend context changed",
            )
            logger.debug("RWKV answer update skipped: backend context changed")
            return

        if warmup._reviewer_backend_warmup_pending(reviewer):
            warmup._invalidate_reviewer_backend_state(
                reviewer,
                reason="review answered while RWKV state was pending",
                preserve_cold_fallback=True,
                expected_mutation_context=mutation_context,
            )
            rwkv_trace.event(
                "state_advance_skipped", card_id=card_id, reason="state pending"
            )
            logger.debug("RWKV answer update skipped: state pending")
            return

        lock_wait_start = time.perf_counter()
        with runtime_state._reviewer_backend_execution_lock:
            rwkv_trace.annotate(lock_wait_ms=rwkv_trace.ms_since(lock_wait_start))
            if not backend_access._reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            ):
                rwkv_trace.event(
                    "state_advance_skipped",
                    card_id=card_id,
                    reason="backend context changed",
                )
                logger.debug("RWKV answer update skipped: backend context changed")
                return
            if warmup._reviewer_backend_warmup_pending(reviewer):
                warmup._invalidate_reviewer_backend_state(
                    reviewer,
                    reason="review answered while RWKV state was pending",
                    preserve_cold_fallback=True,
                    expected_mutation_context=mutation_context,
                )
                rwkv_trace.event(
                    "state_advance_skipped", card_id=card_id, reason="state pending"
                )
                logger.debug("RWKV answer update skipped: state pending")
                return
            if settings.rwkv_review_active(
                reviewer, card
            ) and not backend_access._reviewer_backend_ready_for_review(reviewer):
                # The answer is already in the collection. Restoring now can
                # replay it from the review log, so applying it again below
                # would advance the recurrent state twice. Leave the state
                # cold and let the next cache preparation replay it once.
                warmup._invalidate_reviewer_backend_state(
                    reviewer,
                    reason="review answered while RWKV state was cold",
                    preserve_cold_fallback=True,
                    expected_mutation_context=mutation_context,
                )
                rwkv_trace.event(
                    "state_advance_skipped", card_id=card_id, reason="state cold"
                )
                logger.debug("RWKV answer update deferred: state is cold")
                return
            if not backend_access._reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            ):
                rwkv_trace.event(
                    "state_advance_skipped",
                    card_id=card_id,
                    reason="backend context changed",
                )
                logger.debug("RWKV answer update skipped: backend context changed")
                return
            if (
                card_id is not None
                and mutations._latest_answer_excluded_from_rwkv_replay(
                    reviewer, card_id
                )
            ):
                warmup._mark_reviewer_backend_identity_unknown(
                    reviewer,
                    reason="cramming answer recorded",
                    expected_mutation_context=mutation_context,
                )
                rwkv_trace.event(
                    "state_advance_skipped", card_id=card_id, reason="cramming"
                )
                logger.debug(
                    "RWKV answer update skipped: cramming answer is excluded from replay"
                )
                return
            recovery_reason = _rwkv_live_answer_canonical_recovery_reason(
                reviewer,
                card,
                ease,
            )
            replay_preset_id = None
            if recovery_reason is None and card_id is not None:
                try:
                    replay_preset_id = _rwkv_live_answer_replay_preset_id(
                        reviewer, card_id
                    )
                except _RwkvLiveAnswerReplayPresetUnavailable:
                    recovery_reason = "review answer preset routing cannot be verified"
            if recovery_reason:
                warmup._invalidate_reviewer_backend_state(
                    reviewer,
                    reason=recovery_reason,
                    expected_mutation_context=mutation_context,
                )
                rwkv_trace.event(
                    "state_advance_skipped",
                    card_id=card_id,
                    reason=f"recovery: {recovery_reason}",
                )
                logger.debug("RWKV answer update deferred: %s", recovery_reason)
                return
            backend_access._drop_reviewer_backend_revalidation_candidates(backend)
            if card_id is not None and replay_preset_id is not None:
                live_identity = scheduling_states.rwkv_review_identity(reviewer, card)
                if (
                    live_identity is not None
                    and live_identity.preset_id != replay_preset_id
                ):
                    logger.debug(
                        "RWKV answer uses historical preset: "
                        "card_id=%s live_preset=%s replay_preset=%s",
                        card_id,
                        live_identity.preset_id,
                        replay_preset_id,
                    )
                setattr(
                    reviewer,
                    constants._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR,
                    _RwkvAnswerPresetOverride(card_id, ease, replay_preset_id),
                )
            calibration_start = time.perf_counter()
            calibration_prediction = calibration._rwkv_answer_calibration_prediction(
                reviewer,
                backend,
                card,
                ease,
            )
            rwkv_trace.annotate(calibration_ms=rwkv_trace.ms_since(calibration_start))
            backend.review_answered(
                reviewer=reviewer,
                card=card,
                ease=ease,
            )
            if not backend_access._reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            ):
                rwkv_trace.annotate(bookkeeping_skipped="backend context changed")
                logger.debug("RWKV answer bookkeeping skipped: backend context changed")
                return
            if calibration_prediction is not None:
                calibration._record_rwkv_answer_calibration_prediction(
                    reviewer,
                    card,
                    calibration_prediction,
                )
            warmup._mark_reviewer_backend_identity_unknown(
                reviewer,
                reason="review answered",
                expected_mutation_context=mutation_context,
            )
            if card_id is not None:
                presets._invalidate_resolved_preset_id_cache(
                    reviewer, card_ids=[card_id]
                )
    except Exception:
        warmup._invalidate_reviewer_backend_state(
            reviewer,
            reason="review answer update failed",
            preserve_cold_fallback=True,
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV review state update failed")
    finally:
        if hasattr(reviewer, constants._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR):
            delattr(reviewer, constants._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR)
        if card_id is not None:
            try:
                queue_publish._set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    None,
                    collection_backend=collection_backend,
                )
            except Exception:
                logger.exception("failed to clear answered card RWKV info score")
        pending = getattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
        if isinstance(
            pending, _RwkvPendingAnswerState
        ) and pending.card_id == common._card_id(card):
            if pending.ease == ease:
                synthetic_states = getattr(
                    reviewer,
                    constants._REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
                    None,
                )
                if not isinstance(synthetic_states, dict):
                    synthetic_states = {}
                    setattr(
                        reviewer,
                        constants._REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
                        synthetic_states,
                    )
                if pending.review_state != pending.base_review_state:
                    synthetic_states[pending.card_id] = _RwkvSyntheticAnswerState(
                        ease=pending.ease,
                        review_state=pending.review_state,
                        answered_at_millis=pending.answered_at_millis,
                    )
                else:
                    synthetic_states.pop(pending.card_id, None)
            delattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR)


def _rwkv_live_answer_canonical_recovery_reason(
    reviewer: object,
    card: object,
    ease: int,
) -> str | None:
    card_id = common._card_id(card)
    if card_id is None:
        return "review answer card identity is unavailable"

    pending = getattr(reviewer, constants._REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    review_input = (
        pending.review_input
        if isinstance(pending, _RwkvPendingAnswerState)
        and pending.card_id == card_id
        and pending.ease == ease
        else scheduling_states._rwkv_answer_input(reviewer, card, ease)
    )
    if review_input is None:
        return "review answer input is unavailable"

    if review_input.card_type == int(RwkvReviewState.LEARN_START):
        db = getattr(common._collection(reviewer), "db", None)
        if not callable(getattr(db, "all", None)):
            return "review answer history cannot be verified"
        rows = review_history._historical_rwkv_review_rows(reviewer, card_ids=[card_id])
        if len(rows) > 1:
            key = backend_access._reviewer_backend_warmup_key(reviewer)
            with runtime_state._reviewer_backend_state_lock:
                prepared_after = (
                    runtime_state._reviewer_backend_prepared_learning_restarts.get(
                        key, {}
                    ).get(card_id)
                    if key is not None
                    else None
                )
            if not (
                prepared_after == rows[-2][0] and rows[-1][6] == 0 and rows[-2][6] != 0
            ):
                return "review answer replaced retained learning history"
            logger.debug(
                "RWKV answer uses prepared learning restart: card_id=%s after_review_id=%s",
                card_id,
                prepared_after,
            )

    if not presets._fsrs_preset_overlay_has_known_routing_rules(reviewer):
        return None

    col = common._collection(reviewer)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        return "review answer identity cannot be reloaded"
    presets._invalidate_resolved_preset_id_cache(reviewer, card_ids=[card_id])
    try:
        current_identity = scheduling_states.rwkv_review_identity(
            reviewer, get_card(card_id)
        )
    except Exception:
        logger.debug("failed to reload answered card identity", exc_info=True)
        return "review answer identity cannot be reloaded"
    if current_identity != review_input.identity:
        return "review answer changed RWKV identity routing"
    return None


def _rwkv_live_answer_replay_preset_id(
    reviewer: object,
    card_id: int,
) -> int | None:
    # The overlay check is a single config read; the replay flag reads every
    # deck config, so only pay for it when routing rules exist.
    if not presets._fsrs_preset_overlay_has_known_routing_rules(
        reviewer
    ) or not settings._rwkv_dynamic_preset_replay_enabled_for_collection(reviewer):
        return None

    started = time.monotonic()
    try:
        rules = [
            rule
            for rule in presets._historical_preset_rules(reviewer, card_id=card_id)
            if rule.card_ids is None or card_id in rule.card_ids
        ]
        if rules:
            inputs = _rwkv_card_replay_preset_inputs(reviewer, card_id)
            if inputs is None:
                raise _RwkvLiveAnswerReplayPresetUnavailable
            previous_interval_days, retained_count_before = inputs
            replay_preset = _historical_preset_id_for_review(
                rules,
                card_id=card_id,
                interval_days=previous_interval_days,
                review_count=retained_count_before,
            )
            if replay_preset is not None:
                return presets._stable_preset_id(str(replay_preset))
    finally:
        logger.debug(
            "RWKV answer historical preset check: card_id=%s elapsed_ms=%.3f",
            card_id,
            (time.monotonic() - started) * 1000,
        )
    return None


def _rwkv_card_replay_preset_inputs(
    reviewer: object, card_id: int
) -> tuple[int, int] | None:
    db = getattr(common._collection(reviewer), "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return None
    try:
        rows = all_rows(
            f"""
select id, cid, 0, 0, ease, 0, type, cast(ivl as integer), cast(factor as integer)
from revlog
where cid = ?1
  and {review_history._rwkv_historical_answer_sql_condition()}
  and id > coalesce((select max(id) from revlog where cid = ?2 and type = 4 and ease = 0 and factor = 0), 0)
  and id > coalesce((select {review_history._rwkv_history_reset_after_sql()} from cards c where c.id = ?1), 0)
order by id
""",
            card_id,
            card_id,
        )
        retained = _benchmark_retained_historical_review_rows(rows)
    except Exception:
        logger.debug(
            "failed to load RWKV replay preset inputs for card %s",
            card_id,
            exc_info=True,
        )
        return None
    if not retained:
        return None
    # The final retained row is the answer that was just committed.
    previous = [row for row, _state in retained[:-1]]
    return (cast(int, previous[-1][7]) if previous else 0, len(previous))


def refresh_answered_card_queue_score(
    reviewer: object,
    card: object,
) -> None:
    """Refresh the answered card's installed RWKV queue score after state changes."""

    with rwkv_trace.span("answered_card_queue_patch", card_id=common._card_id(card)):
        _refresh_answered_card_queue_score(reviewer, card)


def _refresh_answered_card_queue_score(
    reviewer: object,
    card: object,
) -> None:
    # The native queue keeps one score map and can reuse it in a subdeck.
    deck_id = next(iter(runtime_state._rwkv_review_queue_score_maps), None)
    card_id = common._card_id(card)
    if deck_id is None or card_id is None:
        return
    selected_deck_id = common._current_deck_id(reviewer)
    if (
        selected_deck_id != deck_id
        and selected_deck_id
        not in queue_context._rwkv_review_deck_scope_key(reviewer, deck_id)
    ):
        return

    existing_scores = queue_scores._rwkv_review_queue_score_map_for_deck(
        reviewer, deck_id
    )
    if existing_scores is None:
        return

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and settings._rwkv_review_instant_order_enabled(deck_config)
    ):
        queue_publish._clear_rwkv_review_queue_scores(reviewer, deck_id)
        return

    try:
        score_result = queue_scores._rwkv_review_queue_score_result(
            reviewer=reviewer,
            card_ids=[card_id],
            batch_size=settings._rwkv_review_batch_size(deck_config),
        )
    except Exception:
        logger.exception("RWKV answered-card queue score refresh failed")
        score_result = RwkvReviewQueueScoreResult(scores=[])

    updated_score: float | None = None
    updated_target_retention: float | None = None
    for scored_card_id, retrievability in score_result.scores:
        if scored_card_id == card_id:
            updated_score = retrievability
            updated_target_retention = score_result.target_retentions_by_card_id.get(
                card_id
            )
            break

    if queue_publish._patch_answered_card_rwkv_review_queue_score(
        reviewer,
        deck_id,
        card_id,
        updated_score,
        target_retention=updated_target_retention,
    ):
        return

    updated_scores = dict(existing_scores)
    if updated_score is None:
        updated_scores.pop(card_id, None)
    else:
        updated_scores[card_id] = updated_score
    existing_target_retentions = queue_scores._rwkv_review_queue_target_map_for_deck(
        reviewer,
        deck_id,
    )
    updated_target_retentions = dict(existing_target_retentions or {})
    if updated_target_retention is None:
        updated_target_retentions.pop(card_id, None)
    else:
        updated_target_retentions[card_id] = updated_target_retention
    queue_publish._set_rwkv_review_queue_scores(
        reviewer,
        deck_id,
        sorted(updated_scores.items()),
        target_retentions_by_card_id=updated_target_retentions,
        fresh_for_backend_state=False,
    )


def invalidate_reviewer_queue_for_card_answer(
    reviewer: object,
    card: object,
) -> None:
    """Drop the in-memory study queue before answering a non-queued reviewer card."""

    deck_id = common._deck_id(card)
    current_deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        deck_id = current_deck_id
    if deck_id is None:
        deck_id = 0

    existing_scores = queue_scores._rwkv_review_queue_score_map_for_deck(
        reviewer, deck_id
    )
    if (
        existing_scores is None
        and current_deck_id is not None
        and current_deck_id != deck_id
    ):
        current_deck_scores = queue_scores._rwkv_review_queue_score_map_for_deck(
            reviewer,
            current_deck_id,
        )
        if current_deck_scores is not None:
            deck_id = current_deck_id
            existing_scores = current_deck_scores
    scores = sorted(existing_scores.items()) if existing_scores is not None else []
    queue_publish._set_rwkv_review_queue_scores(
        reviewer,
        deck_id,
        scores,
        target_retentions_by_card_id=queue_scores._rwkv_review_queue_target_map_for_deck(
            reviewer,
            deck_id,
        ),
    )


def update_reviewer_queue_intervening_reviews(
    reviewer: object,
    card: object,
) -> None:
    """Update session-local RWKV repeat-spacing metadata without replacing scores."""

    min_intervening_reviews = queue_scores.reviewer_queue_order_min_intervening_reviews(
        reviewer,
        card,
    )
    if min_intervening_reviews <= 0:
        return

    deck_id = common._deck_id(card)
    current_deck_id = common._current_deck_id(reviewer)
    if deck_id is None:
        deck_id = current_deck_id
    if deck_id is None:
        return

    existing_scores = queue_scores._rwkv_review_queue_score_map_for_deck(
        reviewer, deck_id
    )
    if (
        existing_scores is None
        and current_deck_id is not None
        and current_deck_id != deck_id
    ):
        current_deck_scores = queue_scores._rwkv_review_queue_score_map_for_deck(
            reviewer,
            current_deck_id,
        )
        if current_deck_scores is not None:
            deck_id = current_deck_id
            existing_scores = current_deck_scores
    if existing_scores is None:
        return

    intervening_reviews_by_card_id = {
        card_id: min(intervening_reviews, min_intervening_reviews)
        for card_id, intervening_reviews in queue_publish._session_intervening_reviews_by_card_id(
            reviewer,
            max_intervening_reviews=min_intervening_reviews,
        ).items()
        if card_id in existing_scores and intervening_reviews <= min_intervening_reviews
    }
    if not intervening_reviews_by_card_id:
        return

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    backend = getattr(col, "_backend", None)
    request_type = getattr(
        scheduler_pb2,
        "RwkvReviewQueueInterveningReviewsRequest",
        None,
    )
    if request_type is None:
        invalidate_reviewer_queue_for_card_answer(reviewer, card)
        return

    request = request_type(deck_id=deck_id)
    for card_id, intervening_reviews in sorted(intervening_reviews_by_card_id.items()):
        request.items.add(
            card_id=card_id,
            intervening_reviews=intervening_reviews,
        )

    update_raw = getattr(
        backend,
        "update_rwkv_review_queue_intervening_reviews_raw",
        None,
    )
    if callable(update_raw):
        update_raw(request.SerializeToString())
        return

    update = getattr(backend, "update_rwkv_review_queue_intervening_reviews", None)
    if callable(update):
        update(deck_id=deck_id, items=list(request.items))
        return

    invalidate_reviewer_queue_for_card_answer(reviewer, card)
