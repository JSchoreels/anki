# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Refresh candidate scores and account for intervening reviews."""

from __future__ import annotations

import time
from collections.abc import Sequence

from aqt import rwkv_trace
from aqt.rwkv import (
    backend_access,
    common,
    constants,
    graph_inputs,
    input_batches,
    prediction_batches,
    presets,
    queue_context,
    runtime_state,
    settings,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewInputBatchBuild,
    RwkvReviewQueueContext,
    RwkvReviewQueueOrderAsyncWork,
    RwkvReviewQueuePartialRefresh,
    RwkvReviewQueueScoreResult,
    RwkvStatsGraphCard,
)
from aqt.rwkv_simulation import _rwkv_relative_overdueness
from aqt.rwkv_types import (
    RwkvReviewCandidate,
    RwkvReviewerBackend,
    RwkvReviewInput,
    RwkvReviewPredictionRequestByIndex,
)


def _candidate_refreshed_rwkv_review_queue_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    batch_size: int,
) -> tuple[list[tuple[int, float]], dict[int, float], int, int] | None:
    if not settings._rwkv_review_candidate_refresh_enabled(deck_config):
        return None

    existing_scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if not existing_scores:
        return None
    existing_target_retentions = _rwkv_review_queue_target_map_for_deck(
        reviewer,
        deck_id,
    )

    candidate_ids = _rwkv_reviewer_refresh_card_ids(
        reviewer,
        deck_config,
        existing_scores,
        existing_target_retentions,
        limit=batch_size,
    )
    if not candidate_ids:
        return None

    fresh_score_result = _rwkv_review_queue_score_result(
        reviewer=reviewer,
        card_ids=candidate_ids,
        batch_size=batch_size,
    )
    fresh_scores_by_card_id = dict(fresh_score_result.scores)
    merged_scores = dict(existing_scores)
    merged_target_retentions = (
        dict(existing_target_retentions)
        if existing_target_retentions is not None
        else {}
    )
    for card_id in candidate_ids:
        if card_id in fresh_scores_by_card_id:
            merged_scores[card_id] = fresh_scores_by_card_id[card_id]
            target_retention = fresh_score_result.target_retentions_by_card_id.get(
                card_id
            )
            if target_retention is not None:
                merged_target_retentions[card_id] = target_retention
        else:
            merged_scores.pop(card_id, None)
            merged_target_retentions.pop(card_id, None)

    return (
        sorted(merged_scores.items()),
        merged_target_retentions,
        len(candidate_ids),
        len(fresh_score_result.scores),
    )


def _rwkv_review_candidate_refresh_card_ids(
    deck_config: dict[str, object],
    scores: dict[int, float],
    target_retentions_by_card_id: dict[int, float] | None,
    *,
    limit: int,
    refresh_round: int = 0,
) -> list[int]:
    if limit <= 0:
        return []

    review_order = deck_config.get("reviewOrder", deck_config.get("review_order"))
    if review_order == constants._REVIEW_ORDER_RETRIEVABILITY_DESCENDING:
        return sorted(scores, key=lambda card: (-scores[card], card))[:limit]
    if review_order == constants._REVIEW_ORDER_RELATIVE_OVERDUENESS:
        targets = target_retentions_by_card_id or {}
        return sorted(
            scores,
            key=lambda card: (
                _rwkv_relative_overdueness(scores[card], targets.get(card)),
                card,
            ),
        )[:limit]

    ranked = sorted(scores, key=lambda card: (scores[card], card))
    probe = limit // 4
    if (
        review_order == constants._REVIEW_ORDER_RETRIEVABILITY_ASCENDING
        and len(ranked) > limit
        and probe
    ):
        # Keep the leaders and probe a different block of nearby ranks each update.
        # The Instant workload forecast applies the same window to its ranked cards.
        leaders = limit - probe
        blocks = min(8, (len(ranked) - leaders + probe - 1) // probe)
        start = min(leaders + (refresh_round % blocks) * probe, len(ranked) - probe)
        return ranked[:leaders] + ranked[start : start + probe]
    return ranked[:limit]


def _rwkv_reviewer_refresh_card_ids(
    reviewer: object,
    deck_config: dict[str, object],
    scores: dict[int, float],
    targets: dict[int, float] | None,
    *,
    limit: int,
) -> list[int]:
    answered_count = len(queue_context._session_answered_ids(reviewer))
    refresh_round = answered_count // settings._rwkv_review_refresh_interval(
        deck_config
    )
    card_ids = _rwkv_review_candidate_refresh_card_ids(
        deck_config, scores, targets, limit=limit, refresh_round=refresh_round
    )
    current_card_id = common._card_id(getattr(reviewer, "card", None))
    if current_card_id is not None:
        card_ids.append(current_card_id)
    return list(
        dict.fromkeys(
            card_id
            for card_id in card_ids
            if common._valid_card_id(card_id) is not None
        )
    )


def _candidate_refreshed_rwkv_review_queue_async_work(
    *,
    reviewer: object,
    deck_config: dict[str, object],
    reason: str,
    batch_size: int,
    state_generation: int,
    backend_assignment_generation: int | None = None,
    context: RwkvReviewQueueContext,
    warmup_elapsed_ms: float,
    start: float,
    expected_backend: RwkvReviewerBackend,
    wait_for_backend: bool = False,
    wait_budget: backend_access._BackendWaitBudget | None = None,
) -> RwkvReviewQueueOrderAsyncWork | None:
    if not settings._rwkv_review_candidate_refresh_enabled(deck_config):
        return None

    deck_id = context.deck_id
    existing_scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if not existing_scores:
        return None
    existing_target_retentions = _rwkv_review_queue_target_map_for_deck(
        reviewer,
        deck_id,
    )

    candidate_ids = _rwkv_reviewer_refresh_card_ids(
        reviewer,
        deck_config,
        existing_scores,
        existing_target_retentions,
        limit=batch_size,
    )
    if not candidate_ids:
        return None

    timing = common._timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return None

    input_build = input_batches._rwkv_review_input_batches_for_ids(
        reviewer=reviewer,
        card_ids=candidate_ids,
        timing=timing,
        reason=reason,
        include_suspended_review=False,
        supported_state_filter=True,
        batch_size_override=batch_size,
    )
    if input_build is None:
        return None

    return _rwkv_review_queue_async_work_from_input_build(
        reviewer=reviewer,
        deck_id=deck_id,
        reason=reason,
        batch_size=batch_size,
        state_generation=state_generation,
        backend_assignment_generation=backend_assignment_generation,
        context=context,
        input_build=input_build,
        warmup_elapsed_ms=warmup_elapsed_ms,
        build_start=start,
        partial_refresh=RwkvReviewQueuePartialRefresh(
            existing_scores=tuple(sorted(existing_scores.items())),
            existing_target_retentions=(
                tuple(sorted(existing_target_retentions.items()))
                if existing_target_retentions is not None
                else None
            ),
            candidate_card_ids=tuple(candidate_ids),
        ),
        fresh_for_backend_state=False,
        expected_backend=expected_backend,
        wait_for_backend=wait_for_backend,
        wait_budget=wait_budget,
        raise_on_busy=wait_budget is not None,
    )


def _rwkv_review_queue_async_work_from_input_build(  # noqa: PLR0913
    *,
    reviewer: object,
    deck_id: int,
    reason: str,
    batch_size: int,
    state_generation: int,
    backend_assignment_generation: int | None = None,
    context: RwkvReviewQueueContext,
    input_build: RwkvReviewInputBatchBuild,
    warmup_elapsed_ms: float,
    build_start: float,
    partial_refresh: RwkvReviewQueuePartialRefresh | None = None,
    fresh_for_backend_state: bool,
    expected_backend: RwkvReviewerBackend | None = None,
    wait_for_backend: bool = False,
    wait_budget: backend_access._BackendWaitBudget | None = None,
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncWork | None:
    collection_owner = getattr(reviewer, "mw", None)
    collection = common._collection(reviewer)
    collection_backend = getattr(collection, "_backend", None)
    if context.collection_key != (id(collection), id(collection_backend)):
        return None

    dynamic_dr_start = time.perf_counter()
    input_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    rwkv_trace.annotate_add("dynamic_dr_ms", rwkv_trace.ms_since(dynamic_dr_start))
    inputs_by_card_id = tuple(
        queue_context._rwkv_review_input_build_inputs(input_build)
    )
    indexed_inputs = [
        (index, review_input)
        for index, (_, review_input) in enumerate(inputs_by_card_id)
    ]
    with backend_access._try_reviewer_backend_prediction_access(
        expected_backend=expected_backend,
        expected_backend_assignment_generation=backend_assignment_generation,
        expected_state_generation=state_generation,
        wait_for_access=wait_for_backend,
        wait_budget=wait_budget,
        raise_on_busy=raise_on_busy,
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s work preparation skipped: backend busy or stale",
                reason,
            )
            return None
        resident_state_token = backend_access._reviewer_backend_resident_state_token(
            reviewer,
            backend,
        )
        if (
            callable(getattr(backend, "warm_up", None))
            and backend_access._reviewer_backend_warmup_key(reviewer) is not None
            and resident_state_token is None
        ):
            logger.debug(
                "RWKV async %s work preparation skipped: resident state changed",
                reason,
            )
            return None
        resident_cached = prediction_batches._cached_retrievability_inputs_from_warm_up(
            indexed_inputs,
            backend=backend,
        )
        if resident_cached is not None:
            predictions, resident_inputs_by_index, cache_hits = resident_cached
            requests_by_index: Sequence[RwkvReviewPredictionRequestByIndex] = []
        else:
            cached = prediction_batches._cached_review_input_predictions_for_inputs(
                indexed_inputs,
                backend=backend,
            )
            if cached is None:
                return None
            predictions, requests_by_index, cache_hits = cached
            resident_inputs_by_index = []
        if not backend_access._reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(backend_assignment_generation),
            expected_state_generation=state_generation,
            expected_resident_state_key=(
                resident_state_token[0] if resident_state_token is not None else None
            ),
            expected_resident_state_generation=(
                resident_state_token[1] if resident_state_token is not None else None
            ),
        ):
            return None
        if (
            getattr(reviewer, "mw", None) is not collection_owner
            or getattr(collection_owner, "col", None) is not collection
            or getattr(collection, "_backend", None) is not collection_backend
        ):
            return None
    build_elapsed_ms = (time.monotonic() - build_start) * 1000
    rwkv_trace.annotate(
        rows=len(inputs_by_card_id),
        loaded_rows=input_build.loaded_rows,
        warmup_ms=round(warmup_elapsed_ms, 2),
    )
    logger.debug(
        "RWKV async %s work prepared: deck_id=%s searched=%s loaded=%s "
        "with_state=%s enabled=%s inputs=%s cache_hits=%s runtime_requests=%s "
        "deck_configs=%s batch_size=%s warmup_elapsed_ms=%.1f "
        "load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f build_elapsed_ms=%.1f",
        reason,
        deck_id,
        input_build.searched_rows,
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        len(inputs_by_card_id),
        cache_hits,
        len(requests_by_index) + len(resident_inputs_by_index),
        input_build.deck_configs,
        batch_size,
        warmup_elapsed_ms,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        build_elapsed_ms,
    )
    return RwkvReviewQueueOrderAsyncWork(
        context=context,
        deck_id=deck_id,
        reason=reason,
        batch_size=batch_size,
        state_generation=state_generation,
        input_build=input_build,
        inputs_by_card_id=inputs_by_card_id,
        predictions=tuple(predictions),
        requests_by_index=tuple(requests_by_index),
        resident_inputs_by_index=tuple(resident_inputs_by_index),
        cache_hits=cache_hits,
        warmup_elapsed_ms=warmup_elapsed_ms,
        build_elapsed_ms=build_elapsed_ms,
        existing_scores=(
            partial_refresh.existing_scores if partial_refresh is not None else None
        ),
        existing_target_retentions=(
            partial_refresh.existing_target_retentions
            if partial_refresh is not None
            else None
        ),
        candidate_card_ids=(
            partial_refresh.candidate_card_ids if partial_refresh is not None else ()
        ),
        fresh_for_backend_state=fresh_for_backend_state,
        backend=backend,
        backend_assignment_generation=backend_assignment_generation,
        collection_owner=collection_owner,
        collection=collection,
        collection_backend=collection_backend,
        resident_state_key=(
            resident_state_token[0] if resident_state_token is not None else None
        ),
        resident_state_generation=(
            resident_state_token[1] if resident_state_token is not None else None
        ),
    )


def _rwkv_review_queue_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    batch_size: int,
    include_new_cards: bool,
) -> tuple[list[tuple[int, float]], RwkvReviewInputBatchBuild] | None:
    if not prediction_batches._reviewer_backend_accepts_review_inputs():
        return None

    start = time.monotonic()
    input_build = input_batches._rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=batch_size,
        include_new_cards=include_new_cards,
    )
    if input_build is None:
        return None

    input_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    score_start = time.monotonic()
    scores: list[tuple[int, float]] = []
    for input_batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        input_scores = prediction_batches._rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=input_batch_size,
        )
        if input_scores is None:
            return None
        scores.extend(input_scores)

    logger.debug(
        "RWKV review queue deck inputs scored: deck_id=%s searched=%s loaded=%s "
        "with_state=%s enabled=%s inputs=%s scored=%s deck_configs=%s "
        "batch_size=%s load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "prediction_elapsed_ms=%.1f elapsed_ms=%.1f",
        deck_id,
        input_build.searched_rows,
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        sum(len(inputs) for inputs in input_build.inputs_by_batch_size.values()),
        len(scores),
        input_build.deck_configs,
        batch_size,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        (time.monotonic() - score_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return scores, input_build


def _rwkv_review_queue_scores(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    batch_size: int,
) -> list[tuple[int, float]]:
    return _rwkv_review_queue_score_result(
        reviewer=reviewer,
        card_ids=card_ids,
        batch_size=batch_size,
    ).scores


def _rwkv_review_queue_score_result(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    batch_size: int,
) -> RwkvReviewQueueScoreResult:
    start = time.monotonic()
    timing = common._timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return RwkvReviewQueueScoreResult(scores=[])

    use_input_scoring = prediction_batches._reviewer_backend_accepts_review_inputs()
    if use_input_scoring:
        input_build = input_batches._rwkv_review_input_batches_for_ids(
            reviewer=reviewer,
            card_ids=card_ids,
            timing=timing,
            reason="review queue",
            include_suspended_review=False,
            supported_state_filter=True,
            batch_size_override=batch_size,
        )
        if input_build is not None:
            input_build = (
                queue_context._resolve_dynamic_desired_retentions_for_input_build(
                    reviewer,
                    input_build,
                )
            )
            score_start = time.monotonic()
            scores: list[tuple[int, float]] = []
            for (
                input_batch_size,
                batch_inputs_by_card_id,
            ) in input_build.inputs_by_batch_size.items():
                input_scores = prediction_batches._rwkv_review_scores_for_inputs(
                    batch_inputs_by_card_id,
                    batch_size=input_batch_size,
                )
                if input_scores is None:
                    scores = []
                    use_input_scoring = False
                    break
                scores.extend(input_scores)
            if use_input_scoring:
                logger.debug(
                    "RWKV review queue inputs scored: card_ids=%s loaded=%s "
                    "with_state=%s enabled=%s inputs=%s scored=%s deck_configs=%s "
                    "batch_size=%s preset_elapsed_ms=%.1f load_elapsed_ms=%.1f "
                    "candidate_elapsed_ms=%.1f prediction_elapsed_ms=%.1f "
                    "elapsed_ms=%.1f",
                    len(card_ids),
                    input_build.parsed_cards,
                    input_build.cards_with_state,
                    input_build.eligible_cards,
                    sum(
                        len(inputs)
                        for inputs in input_build.inputs_by_batch_size.values()
                    ),
                    len(scores),
                    input_build.deck_configs,
                    batch_size,
                    input_build.preset_elapsed_ms,
                    input_build.load_elapsed_ms,
                    input_build.candidate_elapsed_ms,
                    (time.monotonic() - score_start) * 1000,
                    (time.monotonic() - start) * 1000,
                )
                return RwkvReviewQueueScoreResult(
                    scores=scores,
                    target_retentions_by_card_id=queue_context._rwkv_review_input_build_target_retentions_by_card_id(
                        input_build
                    ),
                )

    inputs_by_card_id: list[tuple[int, RwkvReviewInput]] = []
    candidates: list[RwkvReviewCandidate] = []
    deck_configs: dict[int, dict[str, object] | None] = {}
    loaded_cards = graph_inputs._rwkv_cards_for_ids(
        reviewer,
        card_ids,
        reason="review queue",
        use_enabled_deck_filter=True,
    )
    cards_with_state = 0
    eligible_cards: list[
        tuple[
            RwkvStatsGraphCard,
            dict[str, object],
            tuple[object, str | None, int | None, int | None],
        ]
    ] = []
    for card in loaded_cards:
        state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=False,
        )
        if state_fields[0] is graph_inputs._UNSUPPORTED_RWKV_STATE:
            continue
        cards_with_state += 1

        deck_id = card.current_deck_id()
        if deck_id not in deck_configs:
            deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
            deck_configs[deck_id] = (
                deck_config
                if isinstance(deck_config, dict)
                and settings._rwkv_review_config_active(deck_config)
                else None
            )

        deck_config = deck_configs[deck_id]
        if deck_config is None:
            continue
        if settings._rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_card(
                card,
                timing,
                include_suspended_review=False,
                first_review_elapsed_from_card_creation=True,
            )
        eligible_cards.append((card, deck_config, state_fields))

    preset_ids_by_card = presets._resolved_fsrs_preset_ids(
        reviewer,
        [card.id for card, _, _ in eligible_cards],
    )
    for card, deck_config, state_fields in eligible_cards:
        if use_input_scoring:
            review_input = graph_inputs._rwkv_review_input_for_stats_graph_card(
                card=card,
                deck_config=deck_config,
                timing=timing,
                resolved_preset_id=preset_ids_by_card.get(card.id),
                state_fields=state_fields,
            )
            if review_input is not None:
                inputs_by_card_id.append((card.id, review_input))
            continue

        states = graph_inputs._stats_graph_scheduling_states(card, timing)
        if states is None:
            continue
        candidates.append(
            RwkvReviewCandidate(
                reviewer=graph_inputs._stats_graph_reviewer_context(
                    deck_config=deck_config,
                    states=states,
                    timing=timing,
                    resolved_preset_id=preset_ids_by_card.get(card.id),
                ),
                card=card,
            )
        )

    candidate_elapsed_ms = (time.monotonic() - start) * 1000
    score_start = time.monotonic()
    inputs_by_card_id = list(
        queue_context._resolve_dynamic_desired_retentions_for_inputs(
            reviewer,
            inputs_by_card_id,
        )
    )
    scores = (
        prediction_batches._rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
        )
        if use_input_scoring
        else None
    )
    if scores is None:
        scores = prediction_batches._rwkv_review_scores_for_candidates(
            candidates, batch_size=batch_size
        )
    logger.debug(
        "RWKV review queue candidates scored: card_ids=%s loaded=%s "
        "with_state=%s enabled=%s inputs=%s scored=%s deck_configs=%s batch_size=%s "
        "candidate_elapsed_ms=%.1f prediction_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(card_ids),
        len(loaded_cards),
        cards_with_state,
        len(inputs_by_card_id) if use_input_scoring else len(candidates),
        len(inputs_by_card_id),
        len(scores),
        len(deck_configs),
        batch_size,
        candidate_elapsed_ms,
        (time.monotonic() - score_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return RwkvReviewQueueScoreResult(
        scores=scores,
        target_retentions_by_card_id=queue_context._rwkv_review_input_target_retentions_by_card_id(
            inputs_by_card_id
        ),
    )


def reviewer_queue_order_needs_intervening_review_refresh(reviewer: object) -> bool:
    return reviewer_queue_order_min_intervening_reviews(reviewer) > 0


def reviewer_queue_order_min_intervening_reviews(
    reviewer: object,
    card: object | None = None,
) -> int:
    if card is None:
        card = getattr(reviewer, "card", None)
    deck_config = settings._rwkv_review_active_deck_config(reviewer, card)
    return (
        settings._rwkv_review_min_intervening_reviews(deck_config) if deck_config else 0
    )


def _split_rwkv_queue_score_hits(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    queue_score_cache: dict[int, float],
) -> tuple[list[tuple[int, float]], list[tuple[int, RwkvReviewInput]]]:
    if not queue_score_cache:
        return [], list(inputs_by_card_id)

    cached_scores: list[tuple[int, float]] = []
    missing_inputs: list[tuple[int, RwkvReviewInput]] = []
    for card_id, review_input in inputs_by_card_id:
        score = queue_score_cache.get(card_id)
        if score is None:
            missing_inputs.append((card_id, review_input))
        else:
            cached_scores.append((card_id, score))

    return cached_scores, missing_inputs


def _rwkv_review_queue_score_map_for_deck(
    reviewer: object,
    deck_id: int,
) -> dict[int, float] | None:
    queue_context._ensure_rwkv_review_collection_scope(reviewer)
    scores = runtime_state._rwkv_review_queue_score_maps.get(deck_id)
    if scores is None:
        return None

    if runtime_state._rwkv_review_queue_score_config_keys.get(
        deck_id
    ) != queue_context._rwkv_review_queue_score_config_key(reviewer, deck_id):
        return None

    return scores


def _rwkv_review_queue_target_map_for_deck(
    reviewer: object,
    deck_id: int,
) -> dict[int, float] | None:
    queue_context._ensure_rwkv_review_collection_scope(reviewer)
    targets = runtime_state._rwkv_review_queue_target_maps.get(deck_id)
    if targets is None:
        return None

    if runtime_state._rwkv_review_queue_score_config_keys.get(
        deck_id
    ) != queue_context._rwkv_review_queue_score_config_key(reviewer, deck_id):
        return None

    return targets


def _fresh_rwkv_review_queue_score_map(reviewer: object) -> dict[int, float]:
    with runtime_state.lifecycle.lock:
        queue_context._ensure_rwkv_review_collection_scope(reviewer)
        state_generation = backend_access._reviewer_backend_state_generation()
        scores: dict[int, float] = {}
        for deck_id, deck_scores in runtime_state._rwkv_review_queue_score_maps.items():
            if (
                runtime_state._rwkv_review_queue_score_generations.get(deck_id)
                == state_generation
                and runtime_state._rwkv_review_queue_score_config_keys.get(deck_id)
                == queue_context._rwkv_review_queue_score_config_key(reviewer, deck_id)
            ):
                scores.update(deck_scores)
        return scores
