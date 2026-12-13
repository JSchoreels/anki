# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Build and reuse batches of review inputs for scoring."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace

from anki import scheduler_pb2
from anki.utils import ids2str
from aqt import rwkv_trace
from aqt.rwkv import (
    common,
    constants,
    graph_inputs,
    input_rows,
    presets,
    queue_context,
    runtime_state,
    settings,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedStateCacheKey,
    RwkvReviewInputBatchBuild,
    RwkvReviewInputBatchCacheKey,
    RwkvStatsGraphCardFields,
)
from aqt.rwkv_types import RwkvReviewInput


def _rwkv_review_input_batches_for_ids(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    timing: object,
    reason: str,
    include_suspended_review: bool,
    supported_state_filter: bool,
    include_new_cards: bool = False,
    batch_size_override: int | None = None,
    use_enabled_deck_filter: bool = True,
) -> RwkvReviewInputBatchBuild | None:
    backend_build = _rwkv_review_input_batches_from_backend_for_ids(
        reviewer=reviewer,
        card_ids=card_ids,
        include_suspended_review=include_suspended_review,
        include_new_cards=include_new_cards,
        batch_size_override=batch_size_override,
        use_enabled_deck_filter=use_enabled_deck_filter,
    )
    if backend_build is not None:
        return backend_build

    candidate_start = time.monotonic()
    load_start = time.monotonic()
    rows = graph_inputs._rwkv_card_rows_for_ids(
        reviewer,
        card_ids,
        reason=reason,
        supported_state_filter=supported_state_filter,
        enabled_deck_ids=(
            graph_inputs._rwkv_enabled_deck_id_filter(reviewer)
            if use_enabled_deck_filter
            else None
        ),
    )
    if rows is None:
        return None
    load_elapsed_ms = (time.monotonic() - load_start) * 1000

    parsed_cards = [
        fields
        for row in rows
        if (fields := graph_inputs._stats_graph_card_fields_from_row(row))
    ]
    missing_review_time_ids = [
        fields.id for fields in parsed_cards if fields.last_review_time is None
    ]
    latest_review_times = graph_inputs._latest_eligible_review_times_for_cards(
        reviewer,
        missing_review_time_ids,
        reason=reason,
    )
    if latest_review_times:
        parsed_cards = [
            fields._replace(last_review_time=latest_review_times[fields.id])
            if fields.last_review_time is None and fields.id in latest_review_times
            else fields
            for fields in parsed_cards
        ]

    deck_configs: dict[int, dict[str, object] | None] = {}
    eligible_fields: list[
        tuple[
            RwkvStatsGraphCardFields,
            dict[str, object],
            tuple[object, str | None, int | None, int | None],
            int,
        ]
    ] = []
    cards_with_state = 0
    disabled_config_cards = 0
    for fields in parsed_cards:
        state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_fields(
            fields,
            timing,
            include_suspended_review=include_suspended_review,
        )
        if state_fields[0] is graph_inputs._UNSUPPORTED_RWKV_STATE:
            continue
        cards_with_state += 1

        deck_id = fields.current_deck_id()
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
            disabled_config_cards += 1
            continue
        if settings._rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = graph_inputs._rwkv_state_fields_for_stats_graph_fields(
                fields,
                timing,
                include_suspended_review=include_suspended_review,
                first_review_elapsed_from_card_creation=True,
            )
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else settings._rwkv_review_batch_size(deck_config)
        )
        eligible_fields.append((fields, deck_config, state_fields, batch_size))

    preset_start = time.monotonic()
    preset_ids_by_card = presets._resolved_fsrs_preset_ids(
        reviewer,
        [fields.id for fields, _, _, _ in eligible_fields],
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000

    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    for fields, deck_config, state_fields, batch_size in eligible_fields:
        review_input = graph_inputs._rwkv_review_input_for_stats_graph_fields(
            fields=fields,
            deck_config=deck_config,
            timing=timing,
            resolved_preset_id=preset_ids_by_card.get(fields.id),
            state_fields=state_fields,
        )
        if review_input is not None:
            inputs_by_batch_size.setdefault(batch_size, []).append(
                (fields.id, review_input)
            )

    return RwkvReviewInputBatchBuild(
        inputs_by_batch_size=inputs_by_batch_size,
        loaded_rows=len(rows),
        parsed_cards=len(parsed_cards),
        cards_with_state=cards_with_state,
        disabled_config_cards=disabled_config_cards,
        eligible_cards=len(eligible_fields),
        deck_configs=len(deck_configs),
        preset_elapsed_ms=preset_elapsed_ms,
        load_elapsed_ms=load_elapsed_ms,
        candidate_elapsed_ms=(time.monotonic() - candidate_start) * 1000,
    )


def _rwkv_review_input_batches_from_backend_for_ids(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    include_suspended_review: bool,
    include_new_cards: bool,
    batch_size_override: int | None,
    use_enabled_deck_filter: bool,
    track_elapsed_since: bool = False,
) -> RwkvReviewInputBatchBuild | None:
    if not card_ids:
        return RwkvReviewInputBatchBuild(
            inputs_by_batch_size={},
            loaded_rows=0,
            parsed_cards=0,
            cards_with_state=0,
            disabled_config_cards=0,
            eligible_cards=0,
            deck_configs=0,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        )
    if not use_enabled_deck_filter:
        return None

    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = input_rows._rwkv_review_input_rows_backend_response(
        backend,
        card_ids=card_ids,
        include_suspended_review=include_suspended_review,
        include_new_cards=include_new_cards,
    )
    if response is None:
        return None

    return _rwkv_review_input_batch_build_from_backend_response(
        reviewer=reviewer,
        response=response,
        batch_size_override=batch_size_override,
        load_start=load_start,
        source_label="cards",
        source_size=len(card_ids),
        track_elapsed_since=track_elapsed_since,
    )


def _rwkv_review_input_batches_for_search(
    *,
    reviewer: object,
    search: str,
    include_suspended_review: bool,
    include_new_cards: bool = False,
    batch_size_override: int | None = None,
    use_enabled_deck_filter: bool = True,
    include_comparison_data: bool = False,
    include_disabled_decks: bool = False,
    track_elapsed_since: bool = False,
) -> RwkvReviewInputBatchBuild | None:
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "RWKV review input search requested: search=%r thread=%s caller=%s",
            search[:120],
            threading.current_thread().name,
            common.debug_caller_chain(traceback.extract_stack(limit=8)[:-1]),
        )
    if not use_enabled_deck_filter:
        return None

    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = input_rows._rwkv_review_input_rows_for_search_backend_response(
        backend,
        search=search,
        include_suspended_review=include_suspended_review,
        include_new_cards=include_new_cards,
        include_comparison_data=include_comparison_data,
        include_disabled_decks=include_disabled_decks,
    )
    if response is None:
        return None

    return _rwkv_review_input_batch_build_from_backend_response(
        reviewer=reviewer,
        response=response,
        batch_size_override=batch_size_override,
        load_start=load_start,
        source_label="search_cards",
        source_size=input_rows._rwkv_backend_uint(response, "searched_cards"),
        track_elapsed_since=track_elapsed_since,
    )


def _rwkv_review_input_batches_for_deck_review_queue(
    *,
    reviewer: object,
    deck_id: int,
    batch_size_override: int | None,
    include_new_cards: bool,
    use_cache: bool = True,
) -> RwkvReviewInputBatchBuild | None:
    cache_key = _rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=batch_size_override,
        include_new_cards=include_new_cards,
    )
    rwkv_trace.annotate(row_source="cache_miss" if use_cache else "full")
    if cache_key is not None and use_cache:
        cached = _cached_rwkv_review_input_batch_build(reviewer, cache_key)
        if cached is not None:
            rwkv_trace.annotate(row_source="cache")
            return _rwkv_review_input_batch_with_current_elapsed(cached)
        cache = _rwkv_review_input_batch_cache(reviewer)
        if cache:
            logger.debug(
                "RWKV review input batch cache miss: deck_id=%s "
                "batch_size=%s cache_size=%s stored_keys=%s",
                deck_id,
                batch_size_override,
                len(cache),
                [(k[0], k[1]) for k in cache],
            )

    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = (
        input_rows._rwkv_review_input_rows_for_deck_review_queue_backend_response(
            backend,
            deck_id=deck_id,
            include_new_cards=include_new_cards,
        )
    )
    if response is None:
        return None

    input_build = _rwkv_review_input_batch_build_from_backend_response(
        reviewer=reviewer,
        response=response,
        batch_size_override=batch_size_override,
        load_start=load_start,
        source_label="deck_review_queue_cards",
        source_size=input_rows._rwkv_backend_uint(response, "searched_cards"),
        resolve_dynamic_desired_retentions=True,
        track_elapsed_since=True,
        reuse_queue_rows=not use_cache,
    )
    dynamic_dr_start = time.perf_counter()
    input_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    rwkv_trace.annotate_add("dynamic_dr_ms", rwkv_trace.ms_since(dynamic_dr_start))
    input_build = _rwkv_review_input_batch_with_current_elapsed(input_build)
    if cache_key is not None:
        _cache_rwkv_review_input_batch_build(reviewer, cache_key, input_build)
    return input_build


def _rwkv_review_input_batch_with_current_elapsed(
    input_build: RwkvReviewInputBatchBuild,
) -> RwkvReviewInputBatchBuild:
    """Recalculate time-sensitive fields without changing cached card data."""
    elapsed_since = input_build.elapsed_since_secs_by_card_id
    if not elapsed_since:
        return input_build

    now = int(time.time())
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    for batch_size, inputs in input_build.inputs_by_batch_size.items():
        updated_inputs = []
        for card_id, review_input in inputs:
            since = elapsed_since.get(card_id)
            if since is not None:
                seconds = min(max(now - since, 0), 0xFFFF_FFFF)
                days = (
                    seconds // 86_400
                    if review_input.current_normal_state_kind == "new"
                    else review_input.current_elapsed_days
                )
                if (
                    seconds != review_input.current_elapsed_seconds
                    or days != review_input.current_elapsed_days
                ):
                    # All attributes are constructor fields. Copying them directly
                    # avoids dataclass field introspection for every cached card.
                    review_input = type(review_input)(
                        **(
                            vars(review_input)
                            | {
                                "current_elapsed_seconds": seconds,
                                "current_elapsed_days": days,
                            }
                        )
                    )
            updated_inputs.append((card_id, review_input))
        inputs_by_batch_size[batch_size] = updated_inputs

    return replace(input_build, inputs_by_batch_size=inputs_by_batch_size)


def _rwkv_review_input_batch_cache_key(
    *,
    reviewer: object,
    deck_id: int,
    batch_size_override: int | None,
    include_new_cards: bool,
) -> RwkvReviewInputBatchCacheKey | None:
    collection_key = queue_context._ensure_rwkv_review_collection_scope(reviewer)
    timing = common._timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if (
        collection_key is None
        or not isinstance(days_elapsed, int)
        or not isinstance(next_day_at, int)
    ):
        return None

    return (
        deck_id,
        batch_size_override,
        include_new_cards,
        days_elapsed,
        next_day_at,
        collection_key,
        queue_context._rwkv_review_queue_configuration_key(reviewer),
        queue_context._rwkv_review_deck_scope_key(reviewer, deck_id),
        runtime_state._dynamic_desired_retention_generation,
        runtime_state._rwkv_study_queue_generation,
    )


def _rwkv_first_review_elapsed_state_cache_key(
    reviewer: object,
) -> RwkvFirstReviewElapsedStateCacheKey:
    return tuple(
        (item[0], bool(item[1]))
        for item in settings._rwkv_first_review_elapsed_config_key(reviewer)
    )


def _rwkv_review_input_batch_cache(
    reviewer: object,
) -> OrderedDict[RwkvReviewInputBatchCacheKey, RwkvReviewInputBatchBuild]:
    queue_context._ensure_rwkv_review_collection_scope(reviewer)
    return input_rows._rwkv_review_input_batch_module_cache


def _rwkv_review_card_ids_in_deck_scope(
    reviewer: object,
    card_ids: Sequence[int],
    deck_ids: Sequence[int],
) -> set[int] | None:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return None

    try:
        rows = list_rows(
            f"select id from cards where id in {ids2str(card_ids)} "
            f"and did in {ids2str(deck_ids)}"
        )
    except Exception:
        logger.debug(
            "failed to filter answered RWKV cards by deck scope",
            exc_info=True,
        )
        return None

    return {
        card_id
        for value in rows
        if (card_id := common._valid_card_id(value)) is not None
    }


def _cached_rwkv_review_input_batch_build(
    reviewer: object,
    cache_key: RwkvReviewInputBatchCacheKey,
) -> RwkvReviewInputBatchBuild | None:
    cache = _rwkv_review_input_batch_cache(reviewer)
    cached = cache.get(cache_key)
    if cached is None:
        return None

    cache.move_to_end(cache_key)

    session_answered_ids = tuple(queue_context._session_answered_ids(reviewer))
    processed_answered_ids = cached.session_answered_ids
    if session_answered_ids[: len(processed_answered_ids)] == processed_answered_ids:
        newly_answered_ids = session_answered_ids[len(processed_answered_ids) :]
    else:
        newly_answered_ids = session_answered_ids

    dirty_card_ids = cached.dirty_card_ids
    refresh_ids = list(dict.fromkeys((*newly_answered_ids, *dirty_card_ids)))
    if not refresh_ids:
        if session_answered_ids != processed_answered_ids:
            cached = replace(
                cached,
                session_answered_ids=session_answered_ids,
            )
            cache[cache_key] = cached
            cache.move_to_end(cache_key)
        input_count = sum(
            len(inputs) for inputs in cached.inputs_by_batch_size.values()
        )
        logger.debug(
            "RWKV review input backend rows reused from cache: deck_id=%s rows=%s "
            "eligible=%s inputs=%s refreshed=0 excluded=0",
            cache_key[0],
            cached.loaded_rows,
            input_count,
            input_count,
        )
        return replace(
            cached,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        )

    refreshed_build = _rwkv_review_input_batches_from_backend_for_ids(
        reviewer=reviewer,
        card_ids=refresh_ids,
        include_suspended_review=False,
        include_new_cards=cache_key[2],
        batch_size_override=cache_key[1],
        use_enabled_deck_filter=True,
        track_elapsed_since=True,
    )
    if refreshed_build is None:
        logger.debug(
            "RWKV review input cache refresh failed; reloading deck: "
            "deck_id=%s refresh_ids=%s",
            cache_key[0],
            len(refresh_ids),
        )
        return None

    cached_input_card_ids = {
        card_id
        for inputs in cached.inputs_by_batch_size.values()
        for card_id, _ in inputs
    }
    deck_scope = set(cache_key[7])
    scoped_refresh_ids = _rwkv_review_card_ids_in_deck_scope(
        reviewer,
        refresh_ids,
        cache_key[7],
    )
    refreshed_inputs_by_batch_size: dict[
        int,
        list[tuple[int, RwkvReviewInput]],
    ] = {}
    for batch_size, inputs in refreshed_build.inputs_by_batch_size.items():
        scoped_inputs = [
            (card_id, review_input)
            for card_id, review_input in inputs
            if (
                card_id in scoped_refresh_ids
                if scoped_refresh_ids is not None
                else card_id in cached_input_card_ids
                or review_input.identity.deck_id in deck_scope
            )
        ]
        if scoped_inputs:
            refreshed_inputs_by_batch_size[batch_size] = scoped_inputs
    refreshed_build = replace(
        refreshed_build,
        inputs_by_batch_size=refreshed_inputs_by_batch_size,
        eligible_cards=sum(
            len(inputs) for inputs in refreshed_inputs_by_batch_size.values()
        ),
    )
    refreshed_build = queue_context._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        refreshed_build,
    )
    refresh_id_set = set(refresh_ids)
    merged_inputs_by_batch_size = {
        batch_size: [
            (card_id, review_input)
            for card_id, review_input in inputs
            if card_id not in refresh_id_set
        ]
        for batch_size, inputs in cached.inputs_by_batch_size.items()
    }
    merged_inputs_by_batch_size = {
        key: inputs for key, inputs in merged_inputs_by_batch_size.items() if inputs
    }
    refreshed_input_count = 0
    for batch_size, inputs in refreshed_build.inputs_by_batch_size.items():
        if not inputs:
            continue
        merged_inputs_by_batch_size.setdefault(batch_size, []).extend(inputs)
        refreshed_input_count += len(inputs)

    input_count = sum(len(inputs) for inputs in merged_inputs_by_batch_size.values())
    refreshed_card_ids = {
        card_id
        for inputs in refreshed_inputs_by_batch_size.values()
        for card_id, _ in inputs
    }
    elapsed_since_secs_by_card_id = {
        card_id: since
        for card_id, since in cached.elapsed_since_secs_by_card_id.items()
        if card_id not in refresh_id_set
    }
    elapsed_since_secs_by_card_id.update(
        (card_id, since)
        for card_id, since in refreshed_build.elapsed_since_secs_by_card_id.items()
        if card_id in refreshed_card_ids
    )
    updated = replace(
        cached,
        inputs_by_batch_size=merged_inputs_by_batch_size,
        eligible_cards=input_count,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        session_answered_ids=session_answered_ids,
        dirty_card_ids=tuple(
            card_id for card_id in dirty_card_ids if card_id not in refresh_id_set
        ),
        elapsed_since_secs_by_card_id=elapsed_since_secs_by_card_id,
    )
    cache[cache_key] = updated
    cache.move_to_end(cache_key)
    logger.debug(
        "RWKV review input backend rows reused from cache: deck_id=%s rows=%s "
        "eligible=%s inputs=%s refreshed=%s dirty=%s excluded=%s",
        cache_key[0],
        cached.loaded_rows,
        input_count,
        input_count,
        refreshed_input_count,
        len(dirty_card_ids),
        len(refresh_ids) - refreshed_input_count,
    )
    return updated


def _cache_rwkv_review_input_batch_build(
    reviewer: object,
    cache_key: RwkvReviewInputBatchCacheKey,
    input_build: RwkvReviewInputBatchBuild,
) -> None:
    cache = _rwkv_review_input_batch_cache(reviewer)
    cache[cache_key] = replace(
        input_build,
        session_answered_ids=(),
    )
    cache.move_to_end(cache_key)
    while len(cache) > constants._RWKV_REVIEW_INPUT_BATCH_CACHE_LIMIT:
        cache.popitem(last=False)


def _rwkv_review_input_batch_build_from_backend_response(
    *,
    reviewer: object,
    response: object,
    batch_size_override: int | None,
    load_start: float,
    source_label: str,
    source_size: int,
    resolve_dynamic_desired_retentions: bool = False,
    track_elapsed_since: bool = False,
    reuse_queue_rows: bool = False,
) -> RwkvReviewInputBatchBuild:
    if isinstance(response, scheduler_pb2.RwkvReviewInputRowsForCardsResponse):
        return _rwkv_review_input_batch_build_from_backend_proto_response(
            reviewer=reviewer,
            response=response,
            batch_size_override=batch_size_override,
            load_start=load_start,
            source_label=source_label,
            source_size=source_size,
            resolve_dynamic_desired_retentions=resolve_dynamic_desired_retentions,
            track_elapsed_since=track_elapsed_since,
            reuse_queue_rows=reuse_queue_rows,
        )

    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    elapsed_since_secs_by_card_id: dict[int, int] = {}
    parsed_cards = 0
    eligible_cards = 0
    rows = getattr(response, "rows", ())
    for row in rows:
        parsed_cards += 1
        review_input = input_rows._rwkv_review_input_from_backend_row(row)
        if review_input is None:
            continue

        card_id = review_input.identity.card_id
        if card_id is None:
            continue
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else input_rows._rwkv_backend_row_batch_size(row)
        )
        inputs_by_batch_size.setdefault(batch_size, []).append((card_id, review_input))
        if track_elapsed_since:
            elapsed_since = input_rows._rwkv_backend_optional_int(
                row, "current_elapsed_since_secs"
            )
            if elapsed_since is not None:
                elapsed_since_secs_by_card_id[card_id] = elapsed_since
        eligible_cards += 1

    elapsed_ms = (time.monotonic() - load_start) * 1000
    logger.debug(
        "RWKV review input backend rows loaded: %s=%s rows=%s eligible=%s "
        "elapsed_ms=%.1f",
        source_label,
        source_size,
        input_rows._rwkv_backend_uint(response, "loaded_cards"),
        eligible_cards,
        elapsed_ms,
    )
    return RwkvReviewInputBatchBuild(
        inputs_by_batch_size=inputs_by_batch_size,
        loaded_rows=input_rows._rwkv_backend_uint(response, "loaded_cards"),
        parsed_cards=parsed_cards,
        cards_with_state=input_rows._rwkv_backend_uint(
            response, "cards_with_supported_state"
        ),
        disabled_config_cards=input_rows._rwkv_backend_uint(
            response, "disabled_config_cards"
        ),
        eligible_cards=eligible_cards,
        deck_configs=input_rows._rwkv_backend_uint(response, "deck_configs"),
        preset_elapsed_ms=0.0,
        load_elapsed_ms=elapsed_ms,
        candidate_elapsed_ms=elapsed_ms,
        searched_rows=source_size,
        elapsed_since_secs_by_card_id=elapsed_since_secs_by_card_id,
    )


def _rwkv_review_input_batch_build_from_backend_proto_response(
    *,
    reviewer: object,
    response: scheduler_pb2.RwkvReviewInputRowsForCardsResponse,
    batch_size_override: int | None,
    load_start: float,
    source_label: str,
    source_size: int,
    resolve_dynamic_desired_retentions: bool = False,
    track_elapsed_since: bool = False,
    reuse_queue_rows: bool = False,
) -> RwkvReviewInputBatchBuild:
    target_retentions_by_card_id = (
        queue_context._dynamic_desired_retention_targets_for_current_retentions(
            reviewer,
            (
                (row.card_id, input_rows._rwkv_backend_proto_target_retention(row))
                for row in response.rows
            ),
        )
        if resolve_dynamic_desired_retentions
        else {}
    )
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    elapsed_since_secs_by_card_id: dict[int, int] = {}
    parsed_cards = 0
    eligible_cards = 0
    # Limit admission as well as storage so a large queue cannot evict its
    # entire working set on every sequential scan.
    reusable_rows = (
        constants._RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT if reuse_queue_rows else 0
    )
    for row in response.rows:
        convert = (
            input_rows._rwkv_queue_input_from_proto_row
            if parsed_cards < reusable_rows
            else input_rows._rwkv_review_input_from_backend_proto_row
        )
        parsed_cards += 1
        review_input = convert(row, target_retentions_by_card_id.get(row.card_id))
        card_id = review_input.identity.card_id
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else (
                row.batch_size
                if settings._valid_rwkv_review_batch_size(row.batch_size)
                else constants._DEFAULT_RWKV_REVIEW_BATCH_SIZE
            )
        )
        inputs_by_batch_size.setdefault(batch_size, []).append((card_id, review_input))
        if track_elapsed_since and row.HasField("current_elapsed_since_secs"):
            elapsed_since_secs_by_card_id[card_id] = row.current_elapsed_since_secs
        eligible_cards += 1

    elapsed_ms = (time.monotonic() - load_start) * 1000
    logger.debug(
        "RWKV review input backend rows loaded: %s=%s rows=%s eligible=%s "
        "elapsed_ms=%.1f",
        source_label,
        source_size,
        response.loaded_cards,
        eligible_cards,
        elapsed_ms,
    )
    return RwkvReviewInputBatchBuild(
        inputs_by_batch_size=inputs_by_batch_size,
        loaded_rows=response.loaded_cards,
        parsed_cards=parsed_cards,
        cards_with_state=response.cards_with_supported_state,
        disabled_config_cards=response.disabled_config_cards,
        eligible_cards=eligible_cards,
        deck_configs=response.deck_configs,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=elapsed_ms,
        candidate_elapsed_ms=elapsed_ms,
        searched_rows=source_size,
        dynamic_desired_retentions_resolved=resolve_dynamic_desired_retentions,
        elapsed_since_secs_by_card_id=elapsed_since_secs_by_card_id,
    )
