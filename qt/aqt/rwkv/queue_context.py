# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Scope queue caches and resolve desired retention for review inputs."""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace

from anki.consts import QUEUE_TYPE_REV
from anki.utils import ids2str
from aqt.rwkv import common, input_rows, runtime_state
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvReviewInputBatchBuild,
    RwkvReviewQueueCollectionKey,
    RwkvReviewQueueContext,
    RwkvReviewQueueScoreConfigKey,
)
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import RwkvReviewInput


def _rwkv_review_collection_key(
    reviewer: object,
) -> RwkvReviewQueueCollectionKey | None:
    col = common._collection(reviewer)
    if col is None:
        return None

    return (id(col), id(getattr(col, "_backend", None)))


def _clear_rwkv_review_queue_score_cache() -> None:
    runtime_state._rwkv_review_queue_score_maps.clear()
    runtime_state._rwkv_review_queue_target_maps.clear()
    runtime_state._rwkv_review_queue_score_generations.clear()
    runtime_state._rwkv_review_queue_score_config_keys.clear()
    runtime_state._clear_rwkv_stats_result_memo()


def _ensure_rwkv_review_collection_scope(
    reviewer: object,
) -> RwkvReviewQueueCollectionKey | None:
    collection_key = _rwkv_review_collection_key(reviewer)
    if collection_key is None:
        return None

    if runtime_state._rwkv_review_queue_collection_key is None:
        runtime_state._rwkv_review_queue_collection_key = collection_key
    elif runtime_state._rwkv_review_queue_collection_key != collection_key:
        logger.debug(
            "RWKV queue collection changed; clearing transient caches: "
            "previous=%s current=%s",
            runtime_state._rwkv_review_queue_collection_key,
            collection_key,
        )
        _clear_rwkv_review_queue_score_cache()
        input_rows._rwkv_review_input_batch_module_cache.clear()
        input_rows._cached_rwkv_queue_input.cache_clear()
        runtime_state._rwkv_review_queue_collection_key = collection_key

    return collection_key


def _rwkv_review_deck_scope_key(
    reviewer: object,
    deck_id: int,
) -> tuple[int, ...]:
    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    deck_and_child_ids = getattr(decks, "deck_and_child_ids", None)
    if callable(deck_and_child_ids):
        try:
            deck_ids = deck_and_child_ids(deck_id)
        except Exception:
            logger.debug(
                "failed to read deck scope for RWKV queue context: deck_id=%s",
                deck_id,
            )
        else:
            return tuple(
                sorted(
                    value
                    for value in deck_ids
                    if isinstance(value, int) and not isinstance(value, bool)
                )
            )

    return (deck_id,)


def _rwkv_review_queue_configuration_key(reviewer: object) -> str:
    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    all_config = getattr(decks, "all_config", None)
    if not callable(all_config):
        return ""

    try:
        configs = all_config()
        payload = json.dumps(
            configs,
            sort_keys=True,
            separators=(",", ":"),
            default=repr,
        )
    except Exception:
        logger.debug("failed to fingerprint deck configs for RWKV queue context")
        return ""

    return hashlib.sha256(payload.encode("utf8")).hexdigest()


def _rwkv_review_queue_context(
    reviewer: object,
    deck_id: int,
) -> RwkvReviewQueueContext | None:
    selected_deck_id = common._current_deck_id(reviewer)
    if selected_deck_id is None:
        return None

    collection_key = _ensure_rwkv_review_collection_scope(reviewer)
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if (
        collection_key is None
        or not isinstance(days_elapsed, int)
        or not isinstance(next_day_at, int)
    ):
        return None

    with runtime_state._reviewer_backend_state_lock:
        dynamic_desired_retention_generation = (
            runtime_state._dynamic_desired_retention_generation
        )
        study_queue_generation = runtime_state._rwkv_study_queue_generation

    return RwkvReviewQueueContext(
        collection_key=collection_key,
        selected_deck_id=selected_deck_id,
        deck_id=deck_id,
        deck_scope=_rwkv_review_deck_scope_key(reviewer, deck_id),
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
        config_key=_rwkv_review_queue_configuration_key(reviewer),
        dynamic_desired_retention_generation=(dynamic_desired_retention_generation),
        study_queue_generation=study_queue_generation,
    )


def _review_card_ids_in_deck_tree(reviewer: object, deck_id: int) -> list[int]:
    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    decks = getattr(col, "decks", None)
    deck_and_child_ids = getattr(decks, "deck_and_child_ids", None)
    db = getattr(col, "db", None)
    db_list = getattr(db, "list", None)
    if not callable(deck_and_child_ids) or not callable(db_list):
        return []

    deck_ids = deck_and_child_ids(deck_id)
    if not deck_ids:
        return []

    return [
        int(card_id)
        for card_id in db_list(
            f"select id from cards where did in {ids2str(deck_ids)} and queue = ?",
            int(QUEUE_TYPE_REV),
        )
        if isinstance(card_id, int)
    ]


def _rwkv_review_input_build_inputs(
    input_build: RwkvReviewInputBatchBuild,
) -> list[tuple[int, RwkvReviewInput]]:
    return [
        item
        for inputs_by_card_id in input_build.inputs_by_batch_size.values()
        for item in inputs_by_card_id
    ]


def _resolve_dynamic_desired_retentions_for_input_build(
    reviewer: object,
    input_build: RwkvReviewInputBatchBuild,
) -> RwkvReviewInputBatchBuild:
    if input_build.dynamic_desired_retentions_resolved:
        return input_build

    inputs_by_card_id = _rwkv_review_input_build_inputs(input_build)
    resolved_inputs_by_card_id = _resolve_dynamic_desired_retentions_for_inputs(
        reviewer,
        inputs_by_card_id,
    )
    if resolved_inputs_by_card_id is inputs_by_card_id:
        return replace(input_build, dynamic_desired_retentions_resolved=True)

    remaining_by_card_id = dict(resolved_inputs_by_card_id)
    resolved_inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    for batch_size, batch_inputs in input_build.inputs_by_batch_size.items():
        resolved_batch = [
            (card_id, remaining_by_card_id.pop(card_id, review_input))
            for card_id, review_input in batch_inputs
        ]
        if resolved_batch:
            resolved_inputs_by_batch_size[batch_size] = resolved_batch

    return replace(
        input_build,
        inputs_by_batch_size=resolved_inputs_by_batch_size,
        dynamic_desired_retentions_resolved=True,
    )


def _resolve_dynamic_desired_retentions_for_inputs(
    reviewer: object,
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> Sequence[tuple[int, RwkvReviewInput]]:
    start = time.monotonic()
    target_retentions_by_card_id = _dynamic_desired_retention_targets_for_inputs(
        reviewer,
        inputs_by_card_id,
    )
    if not target_retentions_by_card_id:
        return inputs_by_card_id

    resolved_inputs: list[tuple[int, RwkvReviewInput]] = []
    updated = 0
    for card_id, review_input in inputs_by_card_id:
        target_retention = target_retentions_by_card_id.get(card_id)
        if target_retention is None:
            resolved_inputs.append((card_id, review_input))
            continue

        resolved_input = _rwkv_review_input_with_target_retention(
            review_input,
            target_retention,
        )
        if resolved_input is not review_input:
            updated += 1
        resolved_inputs.append((card_id, resolved_input))

    if not updated:
        return inputs_by_card_id

    logger.debug(
        "RWKV Dynamic DR targets resolved: inputs=%s targets=%s updated=%s "
        "elapsed_ms=%.1f",
        len(inputs_by_card_id),
        len(target_retentions_by_card_id),
        updated,
        (time.monotonic() - start) * 1000,
    )
    return resolved_inputs


def _dynamic_desired_retention_targets_for_inputs(
    reviewer: object,
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> dict[int, float]:
    return _dynamic_desired_retention_targets_for_current_retentions(
        reviewer,
        (
            (card_id, _rwkv_review_input_target_retention(review_input))
            for card_id, review_input in inputs_by_card_id
        ),
    )


def _dynamic_desired_retention_targets_for_current_retentions(
    reviewer: object,
    current_retentions: Iterable[tuple[int, float | None]],
) -> dict[int, float]:
    info_for_card_ids = _dynamic_desired_retention_info_for_card_ids_resolver()
    info_for_cards = (
        _dynamic_desired_retention_info_for_cards_resolver()
        if info_for_card_ids is None
        else None
    )
    if info_for_card_ids is None and info_for_cards is None:
        return {}

    current_desired_retentions = {
        card_id: target_retention
        for card_id, target_retention in current_retentions
        if target_retention is not None
    }
    if not current_desired_retentions:
        return {}

    col = common._collection(reviewer)
    if len(current_desired_retentions) == 1:
        info_for_card = _dynamic_desired_retention_api_function(
            "effective_desired_retention_info"
        )
        get_card = getattr(col, "get_card", None)
        if info_for_card is not None and callable(get_card):
            card_id, current_target = next(iter(current_desired_retentions.items()))
            try:
                card = get_card(card_id)
                if common._card_id(card) == card_id:
                    info = info_for_card(
                        collection=col,
                        card=card,
                        current_desired_retention=current_target,
                    )
                    target = getattr(info, "desired_retention", None)
                    if _valid_probability(target):
                        return {card_id: float(target)}
            except Exception:
                logger.debug(
                    "failed to resolve single-card Dynamic DR target for RWKV",
                    exc_info=True,
                )

    if info_for_card_ids is not None:
        # Passing ids spares a backend round trip per card; the provider reads
        # only the note fields its rules need.
        info_by_card_id = _dynamic_desired_retention_info_for_card_ids(
            collection=col,
            card_ids=list(current_desired_retentions),
            current_desired_retentions=current_desired_retentions,
            info_for_card_ids=info_for_card_ids,
        )
        return _dynamic_desired_retention_targets_from_info(
            info_by_card_id,
            current_desired_retentions,
        )

    assert info_for_cards is not None
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        return {}

    cards = []
    for card_id in current_desired_retentions:
        try:
            card = get_card(card_id)
        except Exception:
            logger.debug("failed to load card for RWKV Dynamic DR: card_id=%s", card_id)
            continue
        if common._card_id(card) == card_id:
            cards.append(card)

    if not cards:
        return {}

    info_by_card_id = _dynamic_desired_retention_info_for_cards(
        collection=col,
        cards=cards,
        current_desired_retentions=current_desired_retentions,
        info_for_cards=info_for_cards,
    )
    return _dynamic_desired_retention_targets_from_info(
        info_by_card_id,
        [card_id for card in cards if (card_id := common._card_id(card)) is not None],
    )


def _dynamic_desired_retention_targets_from_info(
    info_by_card_id: object | None,
    card_ids: Iterable[int],
) -> dict[int, float]:
    if not isinstance(info_by_card_id, Mapping):
        return {}

    target_retentions_by_card_id: dict[int, float] = {}
    for card_id in card_ids:
        info = info_by_card_id.get(card_id)
        target_retention = getattr(info, "desired_retention", None)
        if _valid_probability(target_retention):
            target_retentions_by_card_id[card_id] = float(target_retention)

    return target_retentions_by_card_id


def _dynamic_desired_retention_info_for_cards_resolver() -> (
    Callable[..., object] | None
):
    return _dynamic_desired_retention_api_function(
        "effective_desired_retention_info_for_cards"
    )


def _dynamic_desired_retention_info_for_card_ids_resolver() -> (
    Callable[..., object] | None
):
    return _dynamic_desired_retention_api_function(
        "effective_desired_retention_info_for_card_ids"
    )


def _dynamic_desired_retention_api_function(name: str) -> Callable[..., object] | None:
    try:
        dynamic_desired_retention = importlib.import_module("dynamic_desired_retention")
    except ImportError:
        return None
    except Exception:
        logger.debug("failed to import Dynamic DR provider for RWKV", exc_info=True)
        return None

    function = getattr(dynamic_desired_retention, name, None)
    return function if callable(function) else None


def _dynamic_desired_retention_info_for_card_ids(
    *,
    collection: object,
    card_ids: Sequence[int],
    current_desired_retentions: Mapping[int, float | None],
    info_for_card_ids: Callable[..., object],
) -> object | None:
    try:
        return info_for_card_ids(
            collection=collection,
            card_ids=card_ids,
            current_desired_retentions=current_desired_retentions,
        )
    except Exception:
        logger.debug("failed to resolve Dynamic DR targets for RWKV", exc_info=True)
        return None


def _dynamic_desired_retention_info_for_cards(
    *,
    collection: object,
    cards: Sequence[object],
    current_desired_retentions: Mapping[int, float | None],
    info_for_cards: Callable[..., object],
) -> object | None:
    try:
        return info_for_cards(
            collection=collection,
            cards=cards,
            current_desired_retentions=current_desired_retentions,
        )
    except Exception:
        logger.debug("failed to resolve Dynamic DR targets for RWKV", exc_info=True)
        return None


def _rwkv_review_input_with_target_retention(
    review_input: RwkvReviewInput,
    target_retention: float,
) -> RwkvReviewInput:
    current_target_retention = _rwkv_review_input_target_retention(review_input)
    if current_target_retention is not None and math.isclose(
        current_target_retention,
        target_retention,
        rel_tol=0.0,
        abs_tol=1e-6,
    ):
        return review_input

    return replace(
        review_input,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
    )


def _rwkv_review_input_build_target_retentions_by_card_id(
    input_build: RwkvReviewInputBatchBuild,
) -> dict[int, float]:
    return _rwkv_review_input_target_retentions_by_card_id(
        _rwkv_review_input_build_inputs(input_build)
    )


def _rwkv_review_input_target_retentions_by_card_id(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> dict[int, float]:
    return {
        card_id: target_retention
        for card_id, review_input in inputs_by_card_id
        if (target_retention := _rwkv_review_input_target_retention(review_input))
        is not None
    }


def _rwkv_review_input_target_retention(
    review_input: RwkvReviewInput,
) -> float | None:
    if len(review_input.target_retentions) < 3:
        return None
    target_retention = review_input.target_retentions[2]
    return target_retention if _valid_probability(target_retention) else None


def _rwkv_review_queue_score_config_key(
    reviewer: object,
    deck_id: int,
) -> RwkvReviewQueueScoreConfigKey:
    collection_key = _ensure_rwkv_review_collection_scope(reviewer)
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", -1)
    next_day_at = getattr(timing, "next_day_at", -1)
    return (
        collection_key or (0, 0),
        days_elapsed if isinstance(days_elapsed, int) else -1,
        next_day_at if isinstance(next_day_at, int) else -1,
        _rwkv_review_queue_configuration_key(reviewer),
        _rwkv_review_deck_scope_key(reviewer, deck_id),
        runtime_state._dynamic_desired_retention_generation,
        runtime_state._rwkv_study_queue_generation,
    )


def _rwkv_review_queue_score_config_key_from_context(
    context: RwkvReviewQueueContext,
) -> RwkvReviewQueueScoreConfigKey:
    return (
        context.collection_key,
        context.days_elapsed,
        context.next_day_at,
        context.config_key,
        context.deck_scope,
        context.dynamic_desired_retention_generation,
        context.study_queue_generation,
    )


def _session_answered_ids(
    reviewer: object,
    *,
    max_items: int | None = None,
) -> list[int]:
    answered_ids = getattr(reviewer, "_answeredIds", None)
    if not isinstance(answered_ids, list):
        mw = getattr(reviewer, "mw", None)
        active_reviewer = getattr(mw, "reviewer", None)
        answered_ids = getattr(active_reviewer, "_answeredIds", None)

    if not isinstance(answered_ids, list):
        return []

    if max_items is not None:
        if max_items <= 0:
            return []
        answered_ids = answered_ids[-max_items:]

    return [
        card_id
        for value in answered_ids
        if (card_id := common._valid_card_id(value)) is not None
    ]
