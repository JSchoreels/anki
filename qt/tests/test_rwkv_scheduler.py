# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import sqlite3
import struct
import threading
import time
import traceback
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

import anki.collection  # Initialize collection before the cards/decks import cycle.
from anki import cards_pb2, collection_pb2, deck_config_pb2, scheduler_pb2
from anki.consts import CARD_TYPE_LRN, CARD_TYPE_RELEARNING, QUEUE_TYPE_REV, CardType
from anki.decks import DeckId, FilteredDeckConfig
from anki.scheduler.v3 import SchedulingState, SchedulingStates
from aqt import rwkv_answer_time, rwkv_scheduler
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvIntervalOverride,
    RwkvRecallPoint,
    RwkvReviewCandidate,
    RwkvReviewerPrediction,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewState,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
    RwkvWarmUpProgress,
    apply_review_interval_overrides,
    configure_reviewer_backend_from_environment,
    current_reviewer_diagnostics,
    current_reviewer_retrievability,
    interval_from_recall_curve,
    prepare_filtered_deck_retrievability_scores,
    prepare_reviewer_queue_order,
    prepare_stats_retrievability_scores,
    prewarm_reviewer_queue_score_cache,
    record_collection_redo,
    record_collection_undo,
    record_reviewer_answer,
    rwkv_card_info_rows,
    rwkv_curve_scheduling_states,
    rwkv_review_enabled,
    rwkv_review_identity,
    rwkv_review_input,
    set_reviewer_backend,
    unrounded_interval_from_recall_curve,
    update_reviewer_scheduling_states,
)
from aqt.rwkv_srs_benchmark import (
    _rust_warmup_chunk_size,
    _workload_snapshot_for_review_inputs,
)

RWKV_AFTER_REVIEW_UNAVAILABLE_ROW = (
    "RWKV : R After Review",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW = (
    "RWKV : R After 10min",
    "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
)
RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS = [
    RWKV_AFTER_REVIEW_UNAVAILABLE_ROW,
    RWKV_AFTER_TEN_MINUTES_UNAVAILABLE_ROW,
]
NEXT_S90_UNAVAILABLE_ROWS = [
    (
        "RWKV Curve Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
    (
        "FSRS Next S90",
        "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable",
    ),
]
RWKV_BUTTON_PROBABILITY_ROW = (
    "RWKV : Answer Button Probability",
    "Again:55% Hard:10% Good:20% Easy:15%",
)


@pytest.fixture(autouse=True)
def reset_rwkv_reviewer_backend() -> Iterator[None]:
    previous = set_reviewer_backend(None)
    previous_backend_assignment_generation = (
        rwkv_scheduler._reviewer_backend_assignment_generation
    )
    previous_warmup_states = dict(rwkv_scheduler._reviewer_backend_warmup_states)
    previous_warmup_generations = dict(
        rwkv_scheduler._reviewer_backend_warmup_generations
    )
    previous_revalidation_candidates = dict(
        rwkv_scheduler._reviewer_backend_revalidation_candidates
    )
    previous_prepared_restarts = dict(
        rwkv_scheduler._reviewer_backend_prepared_learning_restarts
    )
    previous_pending_generations = dict(
        rwkv_scheduler._reviewer_backend_warmup_pending_generations
    )
    previous_cold_fallback_generations = dict(
        rwkv_scheduler._reviewer_backend_cold_fallback_generations
    )
    previous_memorised_identity_cache = dict(
        rwkv_scheduler._rwkv_memorised_history_identity_cache
    )
    previous_preset_cache = dict(rwkv_scheduler._resolved_preset_id_cache)
    previous_queue_score_maps = dict(rwkv_scheduler._rwkv_review_queue_score_maps)
    previous_queue_target_maps = dict(rwkv_scheduler._rwkv_review_queue_target_maps)
    previous_queue_score_generations = dict(
        rwkv_scheduler._rwkv_review_queue_score_generations
    )
    previous_queue_score_config_keys = dict(
        rwkv_scheduler._rwkv_review_queue_score_config_keys
    )
    previous_queue_collection_key = rwkv_scheduler._rwkv_review_queue_collection_key
    previous_dynamic_dr_generation = (
        rwkv_scheduler._dynamic_desired_retention_generation
    )
    previous_study_queue_generation = rwkv_scheduler._rwkv_study_queue_generation
    previous_input_batch_cache = (
        rwkv_scheduler._rwkv_review_input_batch_module_cache.copy()
    )
    previous_stats_prepare = dict(rwkv_scheduler._rwkv_stats_prepare_in_flight)
    previous_score_prewarm = set(rwkv_scheduler._rwkv_score_prewarm_in_flight)
    previous_workload_job = rwkv_scheduler._rwkv_workload_job
    previous_memorised_job = rwkv_scheduler._rwkv_memorised_history_job
    previous_startup_prompt_shown = rwkv_scheduler._rwkv_startup_prompt_shown
    previous_model_cache_signature = rwkv_scheduler._rwkv_model_cache_signature
    previous_model_cache_value = rwkv_scheduler._rwkv_model_cache_value
    rwkv_scheduler._reviewer_backend_warmup_states.clear()
    rwkv_scheduler._reviewer_backend_revalidation_candidates.clear()
    rwkv_scheduler._reviewer_backend_assignment_generation = 0
    rwkv_scheduler._reviewer_backend_warmup_generations.clear()
    rwkv_scheduler._reviewer_backend_warmup_pending_generations.clear()
    rwkv_scheduler._reviewer_backend_temporary_operation_keys.clear()
    rwkv_scheduler._reviewer_backend_cold_fallback_generations.clear()
    rwkv_scheduler._rwkv_memorised_history_identity_cache.clear()
    rwkv_scheduler._resolved_preset_id_cache.clear()
    rwkv_scheduler._rwkv_review_queue_score_maps.clear()
    rwkv_scheduler._rwkv_review_queue_target_maps.clear()
    rwkv_scheduler._rwkv_review_queue_score_generations.clear()
    rwkv_scheduler._rwkv_review_queue_score_config_keys.clear()
    rwkv_scheduler._rwkv_review_queue_collection_key = None
    rwkv_scheduler._dynamic_desired_retention_generation = 0
    rwkv_scheduler._rwkv_study_queue_generation = 0
    rwkv_scheduler._rwkv_review_input_batch_module_cache.clear()
    rwkv_scheduler._rwkv_stats_prepare_in_flight.clear()
    rwkv_scheduler._rwkv_score_prewarm_in_flight.clear()
    rwkv_scheduler._rwkv_startup_prompt_shown = False
    rwkv_scheduler._rwkv_model_cache_signature = None
    rwkv_scheduler._rwkv_model_cache_value = None
    rwkv_scheduler.cancel_rwkv_workload()
    rwkv_scheduler._rwkv_workload_job = None
    rwkv_scheduler._rwkv_memorised_history_job = None
    try:
        yield
    finally:
        rwkv_scheduler.cancel_rwkv_workload()
        rwkv_scheduler._rwkv_workload_job = previous_workload_job
        rwkv_scheduler._rwkv_memorised_history_job = previous_memorised_job
        rwkv_scheduler._rwkv_model_cache_signature = previous_model_cache_signature
        rwkv_scheduler._rwkv_model_cache_value = previous_model_cache_value
        set_reviewer_backend(previous)
        rwkv_scheduler._reviewer_backend_assignment_generation = (
            previous_backend_assignment_generation
        )
        rwkv_scheduler._reviewer_backend_warmup_states.clear()
        rwkv_scheduler._reviewer_backend_warmup_states.update(previous_warmup_states)
        rwkv_scheduler._reviewer_backend_revalidation_candidates.clear()
        rwkv_scheduler._reviewer_backend_revalidation_candidates.update(
            previous_revalidation_candidates
        )
        rwkv_scheduler._reviewer_backend_prepared_learning_restarts.clear()
        rwkv_scheduler._reviewer_backend_prepared_learning_restarts.update(
            previous_prepared_restarts
        )
        rwkv_scheduler._reviewer_backend_warmup_generations.clear()
        rwkv_scheduler._reviewer_backend_warmup_generations.update(
            previous_warmup_generations
        )
        rwkv_scheduler._reviewer_backend_warmup_pending_generations.clear()
        rwkv_scheduler._reviewer_backend_warmup_pending_generations.update(
            previous_pending_generations
        )
        rwkv_scheduler._reviewer_backend_cold_fallback_generations.clear()
        rwkv_scheduler._reviewer_backend_cold_fallback_generations.update(
            previous_cold_fallback_generations
        )
        rwkv_scheduler._rwkv_memorised_history_identity_cache.clear()
        rwkv_scheduler._rwkv_memorised_history_identity_cache.update(
            previous_memorised_identity_cache
        )
        rwkv_scheduler._resolved_preset_id_cache.clear()
        rwkv_scheduler._resolved_preset_id_cache.update(previous_preset_cache)
        rwkv_scheduler._rwkv_review_queue_score_maps.clear()
        rwkv_scheduler._rwkv_review_queue_score_maps.update(previous_queue_score_maps)
        rwkv_scheduler._rwkv_review_queue_target_maps.clear()
        rwkv_scheduler._rwkv_review_queue_target_maps.update(previous_queue_target_maps)
        rwkv_scheduler._rwkv_review_queue_score_generations.clear()
        rwkv_scheduler._rwkv_review_queue_score_generations.update(
            previous_queue_score_generations
        )
        rwkv_scheduler._rwkv_review_queue_score_config_keys.clear()
        rwkv_scheduler._rwkv_review_queue_score_config_keys.update(
            previous_queue_score_config_keys
        )
        rwkv_scheduler._rwkv_review_queue_collection_key = previous_queue_collection_key
        rwkv_scheduler._dynamic_desired_retention_generation = (
            previous_dynamic_dr_generation
        )
        rwkv_scheduler._rwkv_study_queue_generation = previous_study_queue_generation
        rwkv_scheduler._rwkv_review_input_batch_module_cache.clear()
        rwkv_scheduler._rwkv_review_input_batch_module_cache.update(
            previous_input_batch_cache
        )
        rwkv_scheduler._rwkv_stats_prepare_in_flight.clear()
        rwkv_scheduler._rwkv_stats_prepare_in_flight.update(previous_stats_prepare)
        rwkv_scheduler._rwkv_score_prewarm_in_flight.clear()
        rwkv_scheduler._rwkv_score_prewarm_in_flight.update(previous_score_prewarm)
        rwkv_scheduler._rwkv_startup_prompt_shown = previous_startup_prompt_shown


def test_rwkv_queue_refresh_due_uses_nested_refresh_interval() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_interval": 3,
                    }
                },
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())),
        card=SimpleNamespace(id=1, did=100),
        _answeredIds=[1, 2],
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)

    reviewer._answeredIds.append(3)

    assert rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)


@pytest.mark.parametrize(
    ("review_order", "new_gather_priority", "precompute", "expected"),
    [
        (7, None, None, True),
        (7, None, True, False),
        (7, None, False, True),
        (11, None, False, True),  # Descending retrievability
        (8, None, False, True),  # Random
        (8, 7, True, False),
        (8, 7, False, True),
    ],
)
def test_precompute_setting_controls_refresh_before_next_card(
    review_order: int,
    new_gather_priority: int | None,
    precompute: bool | None,
    expected: bool,
) -> None:
    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(),
        review_order=review_order,
        new_gather_priority=new_gather_priority,
        precompute_next_card=precompute,
    )

    assert (
        rwkv_scheduler.reviewer_queue_order_refresh_before_next_card(reviewer)
        is expected
    )


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({"rwkvReviewPrecomputeNextCard": False}, False),
        ({"rwkv_review_precompute_next_card": False}, False),
        (
            {"other": {"jschoreels.rwkv": {"rwkv_review_precompute_next_card": False}}},
            False,
        ),
    ],
)
def test_precompute_setting_defaults_off_and_reads_saved_values(
    config: dict[str, object], expected: bool
) -> None:
    assert rwkv_scheduler._rwkv_review_precompute_next_card(config) is expected


def test_precompute_setting_roundtrips_through_deck_options(tmp_path: Path) -> None:
    col = anki.collection.Collection(str(tmp_path / "collection.anki2"))
    try:

        def options() -> Any:
            return col.decks.get_deck_configs_for_update(DeckId(1))

        assert (
            not options().all_config[0].config.config.rwkv_review_precompute_next_card
        )
        for enabled in [False, True]:
            current = options()
            preset = current.all_config[0].config
            preset.config.rwkv_review_precompute_next_card = enabled
            request = deck_config_pb2.UpdateDeckConfigsRequest(
                target_deck_id=1, configs=[preset]
            )
            request.limits.CopyFrom(current.current_deck.limits)
            col.decks.update_deck_configs(request)

            assert (
                options().all_config[0].config.config.rwkv_review_precompute_next_card
                is enabled
            )
            assert (
                rwkv_scheduler._rwkv_review_precompute_next_card(
                    col.decks.config_dict_for_deck_id(DeckId(1))
                )
                is enabled
            )
    finally:
        col.close()


def test_queue_refresh_preserves_newer_invalidation() -> None:
    reviewer = SimpleNamespace(_rwkv_review_queue_refresh_required=2)

    rwkv_scheduler._clear_reviewer_queue_order_refresh_required(
        reviewer,
        through_generation=1,
    )

    assert rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)

    rwkv_scheduler._clear_reviewer_queue_order_refresh_required(
        reviewer,
        through_generation=2,
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"rwkvReviewFirstReviewElapsedFromCardCreation": False},
        {
            "other": {
                "jschoreels.rwkv": {
                    "rwkv_review_first_review_elapsed_from_card_creation": False,
                }
            }
        },
    ],
)
def test_rwkv_first_review_always_uses_creation_time(config: dict[str, object]) -> None:
    assert rwkv_scheduler._rwkv_review_first_review_elapsed_from_card_creation(config)


@pytest.mark.parametrize("setting", [None, False, True])
@pytest.mark.parametrize("legacy_enabled", [False, True])
def test_rwkv_global_dynamic_preset_replay_overrides_legacy_setting(
    setting: bool | None, legacy_enabled: bool
) -> None:
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=legacy_enabled)
    reviewer.mw.col.get_config = lambda key: setting

    state = rwkv_scheduler._rwkv_collection_config_state(reviewer)

    assert state.review_enabled
    assert state.dynamic_preset_replay_enabled == (
        legacy_enabled if setting is None else setting
    )


def test_rwkv_min_intervening_reviews_defaults_to_five_and_allows_zero() -> None:
    assert rwkv_scheduler._rwkv_review_min_intervening_reviews({}) == 5
    assert (
        rwkv_scheduler._rwkv_review_min_intervening_reviews(
            {"rwkvReviewMinInterveningReviews": 0}
        )
        == 0
    )


def test_rwkv_review_batch_size_accepts_8192_and_rejects_larger_values() -> None:
    assert rwkv_scheduler._rwkv_review_batch_size({"rwkvReviewBatchSize": 8192}) == 8192
    assert rwkv_scheduler._rwkv_review_batch_size({"rwkvReviewBatchSize": 8193}) == 512


def test_rwkv_review_input_batch_cache_key_includes_first_review_elapsed_mode() -> None:
    missing_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=False
    )
    card_creation_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True
    )

    missing_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=missing_elapsed,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=True,
    )
    card_creation_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=card_creation_elapsed,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=True,
    )

    assert missing_key is not None
    assert card_creation_key is not None
    assert missing_key != card_creation_key


def test_rwkv_review_queue_score_config_key_includes_first_review_elapsed_mode() -> (
    None
):
    missing_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=False
    )
    card_creation_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True
    )

    assert rwkv_scheduler._rwkv_review_queue_score_config_key(
        missing_elapsed,
        100,
    ) != rwkv_scheduler._rwkv_review_queue_score_config_key(
        card_creation_elapsed,
        100,
    )


def test_rwkv_queue_caches_are_scoped_to_collection() -> None:
    first = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    second = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())

    first_input_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=first,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    second_input_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=second,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )

    assert first_input_key is not None
    assert second_input_key is not None
    assert first_input_key != second_input_key

    rwkv_scheduler._set_rwkv_review_queue_scores(first, 100, [(1, 0.25)])
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(first, 100) == {
        1: pytest.approx(0.25)
    }
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(second, 100) is None


def test_dynamic_desired_retention_change_invalidates_rwkv_and_resets_ui() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    resets: list[bool] = []
    reviewer.mw.reset = lambda: resets.append(True)

    context_before = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert context_before is not None
    assert cache_key is not None

    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.75}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90}
    rwkv_scheduler._rwkv_review_input_batch_module_cache[cache_key] = (
        rwkv_scheduler.RwkvReviewInputBatchBuild(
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
    )
    rwkv_scheduler._rwkv_score_prewarm_in_flight.add((1, 2, 3, 4, (100,)))

    rwkv_scheduler.dynamic_desired_retention_did_change(reviewer.mw)

    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {}
    assert rwkv_scheduler._rwkv_review_input_batch_module_cache == {}
    assert rwkv_scheduler._rwkv_score_prewarm_in_flight == set()
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert resets == [True]
    assert rwkv_scheduler._rwkv_review_queue_context(reviewer, 100) != context_before


def test_study_queue_change_invalidates_cached_and_async_rwkv_work() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.reviewer = SimpleNamespace()
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    reviewer.mw.col.db = SimpleNamespace()
    resident_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(resident_backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    context = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert context is not None
    assert cache_key is not None

    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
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
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=context,
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=input_build,
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90}
    rwkv_scheduler._rwkv_review_input_batch_module_cache[cache_key] = input_build
    rwkv_scheduler._rwkv_score_prewarm_in_flight.add((1, 2, 3, 4, (100,)))

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=object(),
        changes=collection_pb2.OpChanges(config=True, study_queues=True),
    )

    assert rwkv_scheduler._rwkv_study_queue_generation == 1
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {}
    assert rwkv_scheduler._rwkv_review_input_batch_module_cache == {}
    assert rwkv_scheduler._rwkv_score_prewarm_in_flight == set()
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[warmup_key] == (
        1,
        resident_identity,
    )
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        reviewer,
        result,
    )


def test_current_deck_change_preserves_resident_rwkv_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.reviewer = SimpleNamespace()
    reviewer.mw.deckBrowser = deck_browser = object()
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.db = SimpleNamespace()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}
    refreshed_markers: list[object] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    changes = collection_pb2.OpChanges(config=True, study_queues=True)
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=deck_browser,
        changes=changes,
    )

    assert rwkv_scheduler._rwkv_study_queue_generation == 1
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert refreshed_markers == [resident_identity]


def test_study_queue_change_invalidates_resolved_preset_ids() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        preset_id = "1000"

        def get_fsrs_preset_ids_for_cards(self, cids: list[int]) -> SimpleNamespace:
            self.preset_id_calls.append(list(cids))
            return SimpleNamespace(
                items=[
                    SimpleNamespace(card_id=card_id, preset_id=self.preset_id)
                    for card_id in cids
                ]
            )

    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.mw.reviewer = SimpleNamespace()

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1]) == {1: "1000"}
    rpc.preset_id = "2000"
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=object())

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1]) == {1: "2000"}
    assert rpc.preset_id_calls == [[1], [1]]


def test_preset_resolution_change_invalidates_resident_rwkv_state() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )

    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[warmup_key] == (
        1,
        resident_identity,
    )


@pytest.mark.parametrize("known_identity", [False, True])
@pytest.mark.parametrize("keep_candidate", [False, True])
def test_invalidation_only_retains_known_resident_identity(
    known_identity: bool, keep_candidate: bool
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = (
        identity if known_identity else None
    )
    rwkv_scheduler._reviewer_backend_revalidation_candidates[key] = (0, identity)

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer, reason="test mutation", keep_revalidation_candidate=keep_candidate
    )

    if known_identity and keep_candidate:
        assert rwkv_scheduler._reviewer_backend_revalidation_candidates[key] == (
            1,
            identity,
        )
    else:
        assert key not in rwkv_scheduler._reviewer_backend_revalidation_candidates


@pytest.fixture
def resident_revalidation(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    assert rwkv_scheduler._publish_reviewer_backend_state(
        key, identity, expected_generation=0
    )
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None)
    metadata = {
        "lastReviewId": identity.last_review_id,
        "reviewCount": identity.review_count,
        "historyHash": identity.history_hash,
        "replayKey": identity.replay_key,
        "ignoredReviewIds": [100],
    }
    fingerprint_identity = rwkv_scheduler._RwkvHistoryPrefixIdentity(
        identity.last_review_id, identity.review_count, identity.history_hash
    )
    state = SimpleNamespace(
        backend=backend,
        reviewer=reviewer,
        key=key,
        identity=identity,
        metadata=metadata,
        replay_key=identity.replay_key,
        compatible=True,
        fingerprint=rwkv_scheduler._RwkvHistoricalReviewFingerprint(
            fingerprint_identity, (100,), 2, True
        ),
        refreshed_markers=[],
    )

    def compatible(
        _reviewer: object, _metadata: object, *, dynamic_preset_replay_enabled: object
    ) -> bool:
        assert dynamic_preset_replay_enabled is None
        return state.compatible

    def fingerprint(
        _reviewer: object, *, ignored_review_ids: object, expected_identity: object
    ) -> object:
        assert ignored_review_ids == (100,)
        assert expected_identity == fingerprint_identity
        return state.fingerprint

    def replay_key(_reviewer: object, *, first_review_elapsed_source: object) -> str:
        assert (
            first_review_elapsed_source
            == rwkv_scheduler.RwkvFirstReviewElapsedSource.DECK_CONFIG
        )
        return state.replay_key

    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_metadata",
        lambda _reviewer: state.metadata,
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_state_cache_metadata_compatible", compatible
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_replay_semantics_key", replay_key)
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_historical_review_fingerprint", fingerprint
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: state.refreshed_markers.append(identity),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        lambda *_args, **_kwargs: pytest.fail("unexpected state cache restore"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: pytest.fail("unexpected state store read"),
    )
    return state


@pytest.mark.parametrize("revalidate_only", [False, True])
def test_warmup_reuses_exact_resident_state_after_repeated_invalidations(
    resident_revalidation: SimpleNamespace,
    revalidate_only: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_release_rwkv_free_memory",
        lambda: pytest.fail("revalidation should not release free memory"),
    )
    state = resident_revalidation
    rwkv_scheduler.fsrs_preset_resolution_did_change(state.reviewer.mw)
    rwkv_scheduler.study_queues_did_change(state.reviewer.mw, None)
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[state.key] == (
        3,
        state.identity,
    )

    assert rwkv_scheduler._warm_up_reviewer_backend(
        state.reviewer, revalidate_only=revalidate_only
    )

    assert rwkv_scheduler._reviewer_backend_warmup_states[state.key] == state.identity
    assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    assert state.refreshed_markers == [state.identity]


@pytest.mark.parametrize(
    "failure",
    [
        "fingerprint-invalid",
        "prefix-only",
        "fingerprint-identity",
        "fingerprint-missing",
        "exception",
        "replay-key",
        "lastReviewId",
        "reviewCount",
        "historyHash",
        "replayKey",
        "metadata-missing",
        "metadata-incompatible",
        "generation",
        "invalidation",
        "unknown-identity",
    ],
)
@pytest.mark.parametrize("revalidate_only", [False, True])
def test_warmup_rejects_changed_resident_state(
    resident_revalidation: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    revalidate_only: bool,
) -> None:
    state = resident_revalidation
    if failure in ("fingerprint-invalid", "prefix-only"):
        state.fingerprint = state.fingerprint._replace(
            history_is_valid=False, history_prefix_is_valid=failure == "prefix-only"
        )
    elif failure == "fingerprint-identity":
        state.fingerprint = state.fingerprint._replace(
            identity=state.fingerprint.identity._replace(review_count=3)
        )
    elif failure == "fingerprint-missing":
        state.fingerprint = None
    elif failure == "exception":

        def fingerprint(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("fingerprint unavailable")

        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_historical_review_fingerprint", fingerprint
        )
    elif failure == "replay-key":
        state.replay_key = "changed-replay"
    elif failure in ("lastReviewId", "reviewCount", "historyHash", "replayKey"):
        state.metadata[failure] = "changed"
    elif failure == "metadata-missing":
        state.metadata = {}
    elif failure == "metadata-incompatible":
        state.compatible = False
    elif failure == "generation":
        rwkv_scheduler._reviewer_backend_warmup_generations[state.key] += 1
    elif failure == "invalidation":
        rwkv_scheduler._invalidate_reviewer_backend_state(
            state.reviewer, reason="new mutation"
        )
    else:
        rwkv_scheduler._mark_reviewer_backend_identity_unknown(
            state.reviewer, reason="answer"
        )
    restored_identity = replace(state.identity, review_count=3)
    restores: list[object] = []

    def restore(
        _reviewer: object, **_kwargs: object
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
        restores.append(_reviewer)
        return restored_identity

    monkeypatch.setattr(rwkv_scheduler, "_restore_reviewer_backend_cache", restore)
    assert rwkv_scheduler._warm_up_reviewer_backend(
        state.reviewer, revalidate_only=revalidate_only
    ) is (not revalidate_only)
    assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert restores == ([] if revalidate_only else [state.reviewer])
    assert rwkv_scheduler._reviewer_backend_warmup_states.get(state.key) == (
        None if revalidate_only else restored_identity
    )
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_warmup_does_not_publish_candidate_invalidated_during_fingerprint(
    resident_revalidation: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = resident_revalidation

    def fingerprint(*_args: object, **_kwargs: object) -> object:
        rwkv_scheduler._invalidate_reviewer_backend_state(
            state.reviewer, reason="concurrent mutation"
        )
        return state.fingerprint

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_historical_review_fingerprint", fingerprint
    )
    assert not rwkv_scheduler._warm_up_reviewer_backend(
        state.reviewer, revalidate_only=True
    )
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates


@pytest.mark.parametrize(
    "prepare",
    [
        rwkv_scheduler._prepare_reviewer_backend_from_cache,
        rwkv_scheduler._prepare_reviewer_backend_for_stats,
    ],
)
def test_cache_prepare_reuses_exact_resident_state_without_restore(
    resident_revalidation: SimpleNamespace,
    prepare: Callable[[object], bool],
) -> None:
    state = resident_revalidation
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[state.key] == (
        1,
        state.identity,
    )

    assert prepare(state.reviewer)

    assert rwkv_scheduler._reviewer_backend_warmup_states[state.key] == state.identity
    assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    assert state.key not in rwkv_scheduler._reviewer_backend_cold_fallback_generations
    assert state.refreshed_markers == [state.identity]


@pytest.mark.parametrize(
    "failure",
    [
        "historyHash",
        "metadata-incompatible",
        "fingerprint-identity",
        "generation",
        "invalidation-during-fingerprint",
        "publication-superseded",
        "stale-claim",
    ],
)
def test_cache_prepare_restores_when_resident_state_changed(
    resident_revalidation: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    state = resident_revalidation
    if failure == "historyHash":
        state.metadata[failure] = "changed"
    elif failure == "metadata-incompatible":
        state.compatible = False
    elif failure == "fingerprint-identity":
        state.fingerprint = state.fingerprint._replace(
            identity=state.fingerprint.identity._replace(review_count=3)
        )
    elif failure == "generation":
        # The candidate's generation no longer matches the claimed one.
        generation, identity = rwkv_scheduler._reviewer_backend_revalidation_candidates[
            state.key
        ]
        rwkv_scheduler._reviewer_backend_revalidation_candidates[state.key] = (
            generation - 1,
            identity,
        )
    elif failure == "invalidation-during-fingerprint":

        def fingerprint(*_args: object, **_kwargs: object) -> object:
            rwkv_scheduler._invalidate_reviewer_backend_state(
                state.reviewer, reason="concurrent mutation"
            )
            return state.fingerprint

        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_historical_review_fingerprint", fingerprint
        )
    elif failure == "publication-superseded":

        def pending_restarts(*_args: object, **_kwargs: object) -> dict:
            rwkv_scheduler._reviewer_backend_warmup_generations[state.key] += 1
            return {}

        monkeypatch.setattr(
            rwkv_scheduler, "_pending_rwkv_learning_restarts", pending_restarts
        )
    else:
        monkeypatch.setattr(
            rwkv_scheduler,
            "_reviewer_backend_warmup_is_current",
            lambda *_args: False,
        )
    claim_invalidated = failure in (
        "invalidation-during-fingerprint",
        "publication-superseded",
        "stale-claim",
    )
    restored_identity = replace(state.identity, review_count=3)
    restores: list[object] = []

    def restore(
        _reviewer: object, **_kwargs: object
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
        restores.append(_reviewer)
        return restored_identity

    monkeypatch.setattr(rwkv_scheduler, "_restore_reviewer_backend_cache", restore)

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(state.reviewer) is (
        not claim_invalidated
    )

    # A stale claim is treated as invalidated without restoring; every other
    # failure falls through to exactly one restore.
    assert restores == ([] if failure == "stale-claim" else [state.reviewer])
    assert rwkv_scheduler._reviewer_backend_warmup_states.get(state.key) == (
        None if claim_invalidated else restored_identity
    )
    assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    assert state.refreshed_markers == []


def test_cache_prepare_clears_pending_generation_when_revalidation_raises(
    resident_revalidation: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = resident_revalidation

    def publish(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("publish failed")

    monkeypatch.setattr(rwkv_scheduler, "_publish_reviewer_backend_state", publish)

    assert not rwkv_scheduler._prepare_reviewer_backend_from_cache(state.reviewer)

    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    assert state.refreshed_markers == []


def test_debug_caller_chain_formats_most_recent_frame_first() -> None:
    frames = [
        traceback.FrameSummary("/x/addons21/123/__init__.py", 7, "outer"),
        traceback.FrameSummary("/x/aqt/deckbrowser.py", 42, "inner"),
    ]
    assert rwkv_scheduler.debug_caller_chain(frames) == (
        "aqt/deckbrowser.py:42:inner <- 123/__init__.py:7:outer"
    )


def test_stale_revalidation_keeps_candidate_rearmed_by_newer_reset(
    resident_revalidation: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = resident_revalidation
    fingerprints: list[object] = []

    def fingerprint(*_args: object, **_kwargs: object) -> object:
        if not fingerprints:
            rwkv_scheduler.study_queues_did_change(state.reviewer.mw, None)
        fingerprints.append(state.fingerprint)
        return state.fingerprint

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_historical_review_fingerprint", fingerprint
    )
    assert not rwkv_scheduler._warm_up_reviewer_backend(
        state.reviewer, revalidate_only=True
    )
    assert state.key in rwkv_scheduler._reviewer_backend_revalidation_candidates

    assert rwkv_scheduler._warm_up_reviewer_backend(
        state.reviewer, revalidate_only=True
    )
    assert rwkv_scheduler._reviewer_backend_warmup_states[state.key] == state.identity
    assert len(fingerprints) == 2


@pytest.mark.parametrize(
    "action", ["invalidate-all", "unknown-all", "profile-open", "backend-replaced"]
)
def test_backend_bookkeeping_drops_revalidation_candidates(
    resident_revalidation: SimpleNamespace, action: str
) -> None:
    state = resident_revalidation
    if action == "invalidate-all":
        rwkv_scheduler._invalidate_reviewer_backend_states(
            state.backend, reason="mutation"
        )
    elif action == "unknown-all":
        rwkv_scheduler._mark_reviewer_backend_identities_unknown(
            state.backend, reason="answer"
        )
    elif action == "profile-open":
        rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()
    else:
        set_reviewer_backend(state.backend)
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates == {}


@pytest.mark.parametrize("restore_fails", [False, True])
def test_temporary_replay_retains_candidate_only_when_original_state_restored(
    resident_revalidation: SimpleNamespace, restore_fails: bool
) -> None:
    state = resident_revalidation
    original = state.backend.cache_snapshot()

    def restore(snapshot: RwkvBackendCacheSnapshot) -> None:
        if restore_fails:
            raise RuntimeError("restore failed")
        state.backend.restore_cache_snapshot(snapshot)

    def replay() -> None:
        with rwkv_scheduler._temporary_reviewer_backend_operation(
            state.reviewer,
            state.backend,
            cache_snapshot=state.backend.cache_snapshot,
            restore_cache_snapshot=restore,
        ) as operation:
            assert operation is not None
            state.backend.reset_cache_snapshot()

    if restore_fails:
        with pytest.raises(RuntimeError, match="restore failed"):
            replay()
        assert state.key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    else:
        replay()
        assert state.backend.cache_snapshot() == original
        assert rwkv_scheduler._reviewer_backend_revalidation_candidates[state.key] == (
            1,
            state.identity,
        )


@pytest.mark.parametrize("view", ["deckBrowser", "review"])
def test_legacy_reset_revalidation_coalesces_and_refreshes_after_success(
    resident_revalidation: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    state = resident_revalidation
    mw = state.reviewer.mw
    mw.state = view
    scheduled: list[Callable[[], None]] = []
    tasks: list[tuple[Callable[[], bool], Callable[[Future[bool]], None]]] = []
    calls: list[str] = []

    def single_shot(
        ms: int, callback: Callable[[], None], *, requires_collection: bool
    ) -> None:
        assert ms == 500
        assert not requires_collection
        scheduled.append(callback)

    def run_in_background(
        task: Callable[[], bool],
        done: Callable[[Future[bool]], None],
        *,
        uses_collection: bool,
    ) -> None:
        assert uses_collection
        tasks.append((task, done))

    def refresh_review(
        changes: collection_pb2.OpChanges, initiator: object, *, focused: bool
    ) -> None:
        assert changes.study_queues and initiator is None and focused
        calls.append("review")

    mw.progress = SimpleNamespace(single_shot=single_shot)
    mw.taskman = SimpleNamespace(run_in_background=run_in_background)
    mw.onRefreshTimer = lambda: calls.append("counts")
    mw.reviewer = SimpleNamespace(op_executed=refresh_review)
    from aqt import gui_hooks

    monkeypatch.setattr(
        gui_hooks, "rwkv_state_did_prepare", lambda window: calls.append("prepared")
    )
    for _ in range(3):
        rwkv_scheduler.revalidate_rwkv_state_after_legacy_reset(mw)
    assert len(scheduled) == 1
    assert not getattr(mw, "_rwkv_state_cache_loading", False)
    scheduled[0]()
    assert len(tasks) == 1
    rwkv_scheduler.revalidate_rwkv_state_after_legacy_reset(mw)
    assert len(scheduled) == 1
    task, done = tasks[0]
    future: Future[bool] = Future()
    future.set_result(task())
    assert calls == []
    done(future)

    assert calls == (
        ["counts", "prepared"] if view == "deckBrowser" else ["prepared", "review"]
    )
    assert not mw._rwkv_legacy_reset_revalidation_scheduled
    assert not getattr(mw, "_rwkv_state_cache_loading", False)
    assert rwkv_scheduler._reviewer_backend_warmup_states[state.key] == state.identity


@pytest.mark.parametrize(
    "condition",
    ["no-candidate", "disabled", "loading", "no-backend", "collection-changed"],
)
@pytest.mark.parametrize("after_scheduling", [False, True])
def test_legacy_reset_revalidation_skips_when_preconditions_change(
    resident_revalidation: SimpleNamespace,
    condition: str,
    after_scheduling: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = resident_revalidation
    mw = state.reviewer.mw
    scheduled: list[Callable[[], None]] = []
    mw.progress = SimpleNamespace(
        single_shot=lambda _ms, callback, **_kwargs: scheduled.append(callback)
    )
    mw.taskman = SimpleNamespace(
        run_in_background=lambda *_args, **_kwargs: pytest.fail(
            "unexpected background task"
        )
    )
    if after_scheduling:
        rwkv_scheduler.revalidate_rwkv_state_after_legacy_reset(mw)
        assert len(scheduled) == 1
    if condition == "no-candidate":
        rwkv_scheduler._reviewer_backend_revalidation_candidates.clear()
    elif condition == "disabled":
        monkeypatch.setattr(
            rwkv_scheduler,
            "_rwkv_collection_config_state",
            lambda _reviewer: rwkv_scheduler._RwkvCollectionConfigState(False, False),
        )
    elif condition == "loading":
        mw._rwkv_state_cache_loading = True
    elif condition == "no-backend":
        set_reviewer_backend(None)
    else:
        mw.col = SimpleNamespace(db=SimpleNamespace())
    if after_scheduling:
        scheduled[0]()
        assert not mw._rwkv_legacy_reset_revalidation_scheduled
    else:
        rwkv_scheduler.revalidate_rwkv_state_after_legacy_reset(mw)
        assert scheduled == []


def test_legacy_reset_revalidation_failure_leaves_normal_recovery_available(
    resident_revalidation: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = resident_revalidation
    state.fingerprint = None
    mw = state.reviewer.mw
    mw.state = "overview"
    scheduled: list[Callable[[], None]] = []
    mw.progress = SimpleNamespace(
        single_shot=lambda _ms, callback, **_kwargs: scheduled.append(callback)
    )
    mw.onRefreshTimer = lambda: pytest.fail("unexpected refresh")

    def run_in_background(
        task: Callable[[], bool],
        done: Callable[[Future[bool]], None],
        *,
        uses_collection: bool,
    ) -> None:
        future: Future[bool] = Future()
        future.set_result(task())
        done(future)

    mw.taskman = SimpleNamespace(run_in_background=run_in_background)
    from aqt import gui_hooks

    monkeypatch.setattr(
        gui_hooks,
        "rwkv_state_did_prepare",
        lambda _mw: pytest.fail("unexpected prepare notification"),
    )
    rwkv_scheduler.revalidate_rwkv_state_after_legacy_reset(mw)
    scheduled[0]()
    assert not mw._rwkv_legacy_reset_revalidation_scheduled
    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)
    assert state.key not in rwkv_scheduler._reviewer_backend_warmup_states


@pytest.mark.parametrize(
    "nested_editor",
    [False, True],
    ids=["legacy-editor", "new-editor-window"],
)
def test_editor_change_keeps_resident_state_for_undo_restored_card(
    nested_editor: bool,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    rwkv_scheduler._invalidate_reviewer_transient_scores_after_undo(reviewer, [1])
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {}

    identity = rwkv_review_identity(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
    )
    assert identity is not None
    assert identity.preset_id == 1000
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}

    editor = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))
    initiator = SimpleNamespace(editor=editor) if nested_editor else editor
    rwkv_scheduler.collection_content_did_change(reviewer.mw, initiator)

    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}
    assert rwkv_scheduler._dynamic_desired_retention_generation == 1


def test_successive_editor_changes_keep_reconciled_resident_state() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)

    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


@pytest.mark.parametrize("current_mod", [2, 3], ids=["latest-save", "stale-markers"])
def test_queued_editor_changes_check_latest_save_mod(
    current_mod: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    collection_mod = [1]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_collection_modified", lambda _reviewer: collection_mod[0]
    )
    routing_checks: list[tuple[int, ...]] = []

    def check_routing(_reviewer: object, card_ids: Sequence[int]) -> bool:
        if current_mod == 2:
            pytest.fail("queued editor save took the unmarked path")
        routing_checks.append(tuple(card_ids))
        return True

    monkeypatch.setattr(
        rwkv_scheduler, "_changed_cards_keep_rwkv_preset_routing", check_routing
    )
    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    collection_mod[0] = 2
    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    collection_mod[0] = current_mod
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    if current_mod == 2:
        rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    assert routing_checks == ([] if current_mod == 2 else [(1,)])
    for target in (reviewer, reviewer.mw):
        assert not getattr(
            target, rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR
        )
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


def test_editor_change_keeps_resident_state_during_preset_refresh() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    backend_calls: list[tuple[int, ...]] = []

    def get_preset_ids(card_ids: Sequence[int]) -> list[SimpleNamespace]:
        backend_calls.append(tuple(card_ids))
        if len(backend_calls) == 1:
            rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
        return [SimpleNamespace(card_id=1, preset_id="1000")]

    reviewer.mw.col._backend = SimpleNamespace(
        get_fsrs_preset_ids_for_cards=get_preset_ids
    )
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)

    assert backend_calls == [(1,), (1,)]
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


def test_reconciled_editor_markers_are_bounded_and_consumed_oldest_first() -> None:
    reviewer = _rwkv_reviewer()
    active_reviewer = SimpleNamespace(mw=reviewer.mw)
    reviewer.mw.reviewer = active_reviewer
    for card_id in range(1, 66):
        rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(card_id,))

    for card_id in range(2, 66):
        change = rwkv_scheduler._take_reconciled_collection_change(reviewer)
        assert change is not None
        assert change.card_ids == (card_id,)
        attr = rwkv_scheduler._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR
        assert getattr(reviewer, attr) == getattr(reviewer.mw, attr)
        assert getattr(active_reviewer, attr) == getattr(reviewer.mw, attr)
    assert not getattr(reviewer, attr)


@pytest.mark.parametrize("batch", [False, True], ids=["per-card", "batch"])
def test_preset_refresh_replaces_cached_ids_and_removes_unresolved_cards(
    batch: bool,
) -> None:
    reviewer = _rwkv_reviewer()
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    cache = {1: "1000", 2: "1000", 3: "1000"}
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = cache
    reviewer.mw.col.fsrs_preset_for_card = lambda card_id: SimpleNamespace(
        id="2000" if card_id == 1 else None
    )
    if batch:
        reviewer.mw.col._backend = SimpleNamespace(
            get_fsrs_preset_ids_for_cards=lambda card_ids: [
                SimpleNamespace(card_id=1, preset_id="2000")
            ]
        )

    assert rwkv_scheduler._refresh_resolved_fsrs_preset_ids(reviewer, (1, 2)) == {
        1: "2000"
    }
    assert cache == {1: "2000", 3: "1000"}


def test_unscoped_reconciled_content_change_clears_entire_preset_cache() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {
        1: "1000",
        2: "1000",
    }

    rwkv_scheduler._mark_collection_change_reconciled(reviewer)
    rwkv_scheduler.collection_content_did_change(
        reviewer.mw, SimpleNamespace(nid=10, card=SimpleNamespace(id=1))
    )

    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {}


def test_collection_content_change_invalidates_state_when_preset_changes() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(resolved_preset_id="2000")
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "2000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}

    rwkv_scheduler.collection_content_did_change(
        reviewer.mw,
        SimpleNamespace(nid=10, card=SimpleNamespace(id=1)),
    )

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._dynamic_desired_retention_generation == 1


def test_reviewer_answer_does_not_invalidate_rwkv_queue_caches() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=reviewer)

    assert rwkv_scheduler._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.calls == []


def test_grade_now_reconciles_filtered_answer_and_preserves_resident_state() -> None:
    previous_review_id = (41 * 86_400 + 100) * 1000
    grade_now_review_id = (42 * 86_400 + 100) * 1000
    previous_rows = [
        (previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500),
    ]
    grade_now_rows = [
        (grade_now_review_id, 1, 10, 100, 3, 0, 3, 10, 2500),
    ]

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select max(id) from revlog"
            assert args == ()
            return previous_review_id

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "r.cid in (1)" in sql
            if args:
                assert args == (previous_review_id,)
                assert "where r.id > ?" in sql
                return grade_now_rows
            assert "where r.ease between 1 and 4" in sql
            return previous_rows

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.decks.get_current_id = lambda: 100
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=0, deck_id=999)
    card.odid = 100
    card.current_deck_id = lambda: card.odid or card.did
    reviewer.mw.col.get_card = lambda card_id: card

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(
            last_review_id=previous_review_id,
            review_count=1,
        )
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])

    assert reconciliation is not None
    assert rwkv_scheduler.record_grade_now_answers(reconciliation) is True
    assert len(runtime.answered_inputs) == 1
    review_input = runtime.answered_inputs[0]
    assert review_input.identity.deck_id == 100
    assert review_input.card_type == int(RwkvReviewState.FILTERED)
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 86_400
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=collection_pb2.OpChanges(card=True, study_queues=True),
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rwkv_scheduler._rwkv_study_queue_generation == 1
    assert not getattr(
        reviewer,
        rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR,
    )


def test_grade_now_falls_back_when_learning_replaces_retained_history() -> None:
    previous_review_id = (41 * 86_400 + 100) * 1000
    grade_now_review_id = (42 * 86_400 + 100) * 1000

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select max(id) from revlog"
            assert args == ()
            return previous_review_id

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            if args:
                return [(grade_now_review_id, 1, 10, 100, 3, 0, 0, -60, 2500)]
            return [(previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500)]

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_card = lambda card_id: _rwkv_card(
        card_id=card_id,
        note_id=10,
        duration_millis=0,
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(
            last_review_id=previous_review_id,
            review_count=1,
        )
    )

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])

    assert reconciliation is not None
    assert rwkv_scheduler.record_grade_now_answers(reconciliation) is False
    assert runtime.answered_inputs == []
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert not getattr(
        reviewer,
        rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR,
        False,
    )


@pytest.mark.parametrize("changed_deck", [False, True])
def test_collection_mutation_reconciliation_checks_historical_routing(
    monkeypatch: pytest.MonkeyPatch,
    changed_deck: bool,
) -> None:
    current_deck = 100

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, current_deck)]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer._rwkv_resolved_preset_id = "preset"
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
        [1],
    )
    assert reconciliation is not None
    if changed_deck:
        current_deck = 200

    reconciled = rwkv_scheduler.record_collection_mutation_reconciliation(
        reconciliation
    )

    assert reconciled is not changed_deck
    if changed_deck:
        assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    else:
        rwkv_scheduler.study_queues_did_change(
            reviewer.mw,
            initiator=None,
            changes=collection_pb2.OpChanges(card=True, study_queues=True),
        )
        assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


def test_collection_mutation_wrapper_preserves_metadata_only_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace(
        scalar=lambda sql: 123 if sql == "select mod from col" else None
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr("aqt.mw", reviewer.mw)

    changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: collection_pb2.OpChanges(config=True, study_queues=True),
    )
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=changes,
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._rwkv_study_queue_generation == 1


def test_new_card_mutation_does_not_wait_for_background_prediction() -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return []

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
    )
    assert reconciliation is not None

    result: Future[bool] = Future()
    completed = threading.Event()

    def reconcile() -> None:
        try:
            result.set_result(
                rwkv_scheduler.record_collection_mutation_reconciliation(reconciliation)
            )
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            completed.set()

    rwkv_scheduler._reviewer_backend_execution_lock.acquire()
    worker = threading.Thread(target=reconcile)
    try:
        worker.start()
        completed_while_prediction_busy = completed.wait(timeout=1)
    finally:
        rwkv_scheduler._reviewer_backend_execution_lock.release()
        worker.join(timeout=5)

    assert completed_while_prediction_busy
    assert not worker.is_alive()
    assert result.result(timeout=5) is True


@pytest.mark.parametrize("card_removed", [True, False])
def test_reconciled_card_removal_keeps_other_queue_scores(
    card_removed: bool,
) -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert args == ()
            if "select distinct r.cid" in sql:
                return []
            assert "select id from cards where id in (1)" in sql
            return [] if card_removed else [1]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            return 123

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
        target_retentions_by_card_id={1: 0.9, 2: 0.85},
    )
    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
        [1],
    )
    assert rwkv_scheduler.record_collection_mutation_reconciliation(reconciliation)

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=collection_pb2.OpChanges(card=True, note=True, study_queues=True),
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    if card_removed:
        assert rpc.active_scores == {2: pytest.approx(0.75)}
        assert rwkv_scheduler._rwkv_review_queue_target_map_for_deck(reviewer, 100) == {
            2: pytest.approx(0.85)
        }
        assert rwkv_scheduler.consume_reviewer_pruned_queue_scores(reviewer)
    else:
        assert rpc.active_scores == {}
        assert not rwkv_scheduler.consume_reviewer_pruned_queue_scores(reviewer)


def test_collection_mutation_wrapper_preserves_non_queue_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace(
        scalar=lambda sql: 123 if sql == "select mod from col" else None
    )
    reviewer.mw.col.get_config = lambda _key: None
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    refreshed_markers: list[object] = []
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: collection_pb2.OpChanges(config=True),
    )
    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._dynamic_desired_retention_generation == 1
    assert refreshed_markers == [resident_identity]


def test_collection_content_change_refreshes_preserved_cache_and_queue_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: None
    reviewer.mw.col.db = SimpleNamespace()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    refreshed_markers: list[object] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    rwkv_scheduler.collection_content_did_change(reviewer.mw, initiator=object())

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert refreshed_markers == [resident_identity]
    assert rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)


def test_reconciled_collection_mutation_survives_undo_and_redo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, 100)]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    counter = _UndoCounter(reviewer)
    counter.set(4)
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    changes = collection_pb2.OpChanges(card=True, study_queues=True)
    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: changes,
        card_ids=[1],
    )
    assert rwkv_scheduler._rwkv_collection_mutation_undo_entries == []

    def mutate() -> collection_pb2.OpChanges:
        counter.set(5)
        return changes

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        mutate,
        card_ids=[1],
    )
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)

    assert record_collection_undo(_undo_result(counter=5, next_counter=6)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    assert record_collection_redo(_undo_result(counter=6, next_counter=7)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0


def test_removing_reviewed_card_keeps_resident_state_until_next_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card_exists = True

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert args == ()
            if "select distinct r.cid" in sql:
                return [1]
            assert "select id from cards where id in (1)" in sql
            return [1] if card_exists else []

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, 100)] if card_exists else []

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    counter = _UndoCounter(reviewer)
    counter.set(4)
    refreshed_markers: list[object] = []
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    changes = collection_pb2.OpChanges(card=True, note=True, study_queues=True)

    def remove_card() -> collection_pb2.OpChanges:
        nonlocal card_exists
        card_exists = False
        counter.set(5)
        return changes

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        remove_card,
        card_ids=[1],
    )
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)

    # Still warm, but no longer vouched for as the canonical cache identity.
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert refreshed_markers == []

    card_exists = True
    assert record_collection_undo(_undo_result(counter=5, next_counter=6)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    card_exists = False
    assert record_collection_redo(_undo_result(counter=6, next_counter=7)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


@pytest.mark.parametrize(
    "deck_kind", ["reviewed", "new", "empty", "filtered", "reviewed-in-filtered"]
)
def test_deck_deletion_keeps_rwkv_state_through_undo_and_redo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deck_kind: str,
) -> None:
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt
    from aqt.operations.deck import remove_decks

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        parent = col.decks.add_normal_deck_with_name("Removed").id
        child = col.decks.add_normal_deck_with_name("Removed::Child").id

        def add_card(deck_id: int, *, reviewed: bool) -> int:
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = str(deck_id)
            col.add_note(note, DeckId(deck_id))
            card = note.cards()[0]
            if reviewed:
                card.start_timer()
                col.sched.answerCard(card, 4)
            return card.id

        kept_card = add_card(1, reviewed=True)
        selected_card = (
            add_card(child, reviewed=deck_kind != "new")
            if deck_kind != "empty"
            else None
        )
        selected_decks = [DeckId(parent), DeckId(child)]
        if deck_kind in ("filtered", "reviewed-in-filtered"):
            assert selected_card is not None
            filtered = col.decks.new_filtered("Temporary")
            deck = col.decks.get(filtered)
            deck["terms"] = [[f"cid:{selected_card}", 10, 0]]
            col.decks.update_dict(deck)
            assert col.sched.rebuild_filtered_deck(filtered).count == 1
            if deck_kind == "filtered":
                selected_decks = [filtered]

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
            progress=SimpleNamespace(
                single_shot=lambda _delay, callback: timers.append(callback)
            ),
        )
        reviewer = SimpleNamespace(mw=mw)
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr(
            rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert warmup_key is not None
        resident_identity = rwkv_scheduler._resident_state_identity(history)
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
        snapshot = backend.cache_snapshot()
        loses_history = deck_kind in ("reviewed", "reviewed-in-filtered")

        operation = remove_decks(
            parent=mw, deck_ids=selected_decks, deck_name="Removed"
        )
        result = operation._op(col)
        assert result.count == (
            1 if deck_kind in ("reviewed", "new", "reviewed-in-filtered") else 0
        )
        AnkiQt.on_operation_did_execute(mw, result.changes, None)

        def assert_resident_state_kept() -> None:
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert backend.cache_snapshot() == snapshot
            assert timers == []
            assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
                None if loses_history else resident_identity
            )

        assert_resident_state_kept()
        canonical = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        expected_cards = {kept_card}
        if deck_kind == "filtered":
            assert selected_card is not None
            expected_cards.add(selected_card)
            assert col.get_card(selected_card).did == child
        assert {
            review.identity.card_id for review in canonical.reviews
        } == expected_cards

        undone = col.undo()
        record_collection_undo(undone)
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert_resident_state_kept()
        assert col.decks.get(selected_decks[0], default=False) is not None
        if selected_card is not None:
            assert col.get_card(selected_card).id == selected_card

        redone = col.redo()
        record_collection_redo(redone)
        AnkiQt.on_operation_did_execute(mw, redone.changes, None)
        assert_resident_state_kept()

        restored_runtime = _CacheRuntime()
        restored_backend = RwkvStatefulReviewerBackend(restored_runtime)
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(restored_backend.cache_snapshot().card_states) == expected_cards
        if loses_history:
            assert {
                review.identity.card_id for review in restored_runtime.answered_inputs
            } == expected_cards
        else:
            assert restored_runtime.reviewed == []
            assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    finally:
        col.close()


@pytest.mark.parametrize(
    "boundary", ["absent", "prepared", "stale", "invalidated", "backend-replaced"]
)
def test_live_learning_restart_recovers_unless_its_boundary_was_prepared(
    boundary: str,
) -> None:
    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "r.cid in (1)" in sql
            assert args == ()
            return [
                (1_000, 1, 10, 100, 3, 100, 1, 4, 2500),
                (2_000, 1, 10, 100, 3, 100, 0, 1, 2500),
            ]

    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: {}
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    if boundary != "absent":
        rwkv_scheduler._reviewer_backend_prepared_learning_restarts[key] = {
            1: 500 if boundary == "stale" else 1_000
        }
    if boundary == "invalidated":
        rwkv_scheduler._invalidate_reviewer_backend_state(
            reviewer, reason="history changed after preparation"
        )
    elif boundary == "backend-replaced":
        set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        card_type=int(RwkvReviewState.LEARN_START),
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(
            1,
            3,
            int(RwkvReviewState.LEARN_START),
            int(RwkvReviewState.LEARN_START),
            2_000,
            review_input,
        ),
    )

    assert rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=0),
        3,
    ) == (
        None
        if boundary == "prepared"
        else "review answer replaced retained learning history"
    )


def _write_legacy_rwkv_preservation_marker(
    profile_folder: Path, cutoffs: dict[int, int]
) -> None:
    cache_dir = profile_folder / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "preserved-history-v1.json").write_text(
        json.dumps(
            {
                "version": 1,
                "cards": {str(card): cutoff for card, cutoff in cutoffs.items()},
            }
        ),
        encoding="utf8",
    )


def test_reset_card_learning_restart_ignores_legacy_preservation_markers(
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.new.SetInParent()
    _write_legacy_rwkv_preservation_marker(tmp_path, {1: 1_000})
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=0)
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=3,
    )

    assert review_input.card_type == int(RwkvReviewState.LEARN_START)
    assert review_input.current_normal_state_kind == "new"


def test_reset_card_answer_does_not_request_canonical_recovery(
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda *_args: None, all=lambda *_args: []
    )
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.new.SetInParent()
    _write_legacy_rwkv_preservation_marker(tmp_path, {1: 1_000})
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.type = 0
    card.queue = 0

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=2_000, milliseconds_taken=100),
        reviewer,
        card,
        3,
    )

    pending = getattr(reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR)
    assert pending.review_input.card_type == int(RwkvReviewState.LEARN_START)
    assert (
        rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
            reviewer,
            card,
            3,
        )
        is None
    )


def test_live_answer_rechecks_dynamic_preset_routing() -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.get_config = lambda _key: {"rules": [{}]}
    reviewer.mw.col.get_card = lambda _card_id: _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=0,
    )
    reviewer.mw.col.fsrs_preset_for_card = lambda _card_id: SimpleNamespace(
        id="new-preset"
    )
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=_expected_preset_hash("old-preset"),
        ),
        is_query=False,
        ease=3,
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(
            1,
            3,
            int(RwkvReviewState.REVIEW),
            int(RwkvReviewState.REVIEW),
            2_000,
            review_input,
        ),
    )

    assert (
        rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=0),
            3,
        )
        == "review answer changed RWKV identity routing"
    )


@pytest.mark.parametrize("use_pending_answer", [False, True])
def test_record_reviewer_answer_uses_replay_preset_when_live_routing_differs(
    use_pending_answer: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_dynamic_preset_replay=True,
        resolved_preset_id="young",
    )
    counter = _UndoCounter(reviewer)
    warmup_key = (id(backend), id(reviewer.mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.reps = 100
    reviewer.mw.col.get_card = lambda _card_id: card
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [
            {
                "preset_id": "mature",
                "search": "tag:eligible",
                "min_interval_days": 21,
                "min_reps": 2,
                "max_reps": 3,
            }
        ]
    }

    def find_cards(search: str, *, order: bool) -> list[int]:
        assert search == "(tag:eligible) cid:1"
        assert order is False
        return [1]

    rows = [
        (1_000, 1, 0, 0, 3, 0, 1, 99, 2500),
        (2_000, 1, 0, 0, 0, 0, 4, 0, 0),  # Forget without resetting reps.
        (3_000, 1, 0, 0, 3, 0, 0, 1, 0),
        (4_000, 1, 0, 0, 3, 0, 1, 30, 2500),
    ]

    class DB:
        def first(self, sql: str, *args: object) -> tuple[int, int] | None:
            if "select type, factor" in sql:
                assert args == (1,)
                return (rows[-1][6], rows[-1][8])
            return None

        def all(self, sql: str, *args: object) -> list[tuple[int, ...]]:
            assert args == (1, 1)
            assert "where cid = ?" in sql
            assert "type = 4 and ease = 0 and factor = 0" in sql
            assert rwkv_scheduler._rwkv_historical_answer_sql_condition() in sql
            reset_id = max(
                row[0] for row in rows if (row[6], row[4], row[8]) == (4, 0, 0)
            )
            return [row for row in rows if row[0] > reset_id and row[4] > 0]

    reviewer.mw.col.find_cards = find_cards
    reviewer.mw.col.db = DB()
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    replay_preset = _expected_preset_hash("mature")
    expected_backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    after_first = None
    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        for index, review_id in enumerate((5_000, 6_000), start=1):
            card.reps += 1
            live_input = rwkv_scheduler._rwkv_answer_input(reviewer, card, 3)
            assert live_input is not None
            assert live_input.identity.preset_id == _expected_preset_hash("young")
            if use_pending_answer:
                setattr(
                    reviewer,
                    rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
                    rwkv_scheduler._RwkvPendingAnswerState(
                        1,
                        3,
                        int(RwkvReviewState.REVIEW),
                        int(RwkvReviewState.REVIEW),
                        review_id,
                        live_input,
                    ),
                )
            rows.append((review_id, 1, 0, 0, 3, 0, 1, 30, 2500))
            counter.set(index)
            generation = backend.state_generation()

            record_reviewer_answer(reviewer, card, ease=3)

            assert backend.state_generation() == generation + 1
            assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
            assert not hasattr(
                reviewer, rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR
            )
            assert not hasattr(
                reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR
            )
            replay_input = replace(
                live_input,
                identity=replace(live_input.identity, preset_id=replay_preset),
            )
            assert runtime.answered_inputs[-1] == replay_input
            assert runtime.query_inputs[-1].identity == replay_input.identity
            expected_backend.review_input_answered(replay_input)
            state = backend._snapshot(replay_input.identity, replay_input)
            assert state == expected_backend._snapshot(
                replay_input.identity, replay_input
            )
            assert state.preset_state == ("preset", replay_preset, index)
            if index == 1:
                after_first = state

    assert runtime.reviewed == [(1, 3), (1, 3)]
    assert runtime.query_preset_states == [None, ("preset", replay_preset, 1)]
    assert "RWKV resident state invalidated" not in caplog.text
    assert backend.answer_undone(2, 3) == 1
    assert backend._snapshot(replay_input.identity, replay_input) == after_first
    assert backend.answer_redone(3, 4) == 1
    assert backend._snapshot(replay_input.identity, replay_input) == state


def test_record_reviewer_answer_recovers_when_replay_preset_inputs_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=True)
    warmup_key = (id(backend), id(reviewer.mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    reviewer.mw.col.get_card = lambda _card_id: card
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [{"preset_id": "mature", "max_reps": 3}]
    }

    def all_rows(sql: str, *args: object) -> list[tuple[int, ...]]:
        raise sqlite3.OperationalError("replay inputs unavailable")

    reviewer.mw.col.db = SimpleNamespace(first=lambda *_args: (1, 2500), all=all_rows)
    generation = backend.state_generation()

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        record_reviewer_answer(reviewer, card, ease=3)

    assert "reason=review answer preset routing cannot be verified" in caplog.text
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert backend.state_generation() == generation
    assert runtime.reviewed == []
    assert not hasattr(reviewer, rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR)


@pytest.mark.parametrize("matches_search", [False, True])
def test_live_answer_replay_preset_uses_live_preset_when_no_rule_matches(
    matches_search: bool,
) -> None:
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=True)
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [
            {"preset_id": "mature", "search": "tag:eligible", "max_reps": 0}
        ]
    }

    def find_cards(search: str, *, order: bool) -> list[int]:
        assert search == "(tag:eligible) cid:1"
        assert order is False
        return [1] if matches_search else []

    def all_rows(sql: str, *args: object) -> list[tuple[int, ...]]:
        assert matches_search, "a rule excluding this card needs no replay inputs"
        return [
            (1_000, 1, 0, 0, 3, 0, 1, 30, 2500),
            (2_000, 1, 0, 0, 3, 0, 1, 40, 2500),
        ]

    reviewer.mw.col.find_cards = find_cards
    reviewer.mw.col.db = SimpleNamespace(all=all_rows)

    assert rwkv_scheduler._rwkv_live_answer_replay_preset_id(reviewer, 1) is None


@pytest.mark.parametrize("use_pending_answer", [False, True])
@pytest.mark.parametrize(
    ("card_id", "ease", "expected_preset"),
    [(1, None, "young"), (1, 3, "mature"), (1, 4, "young"), (2, 3, "young")],
)
def test_rwkv_review_input_overrides_preset_only_for_matching_answer(
    use_pending_answer: bool,
    card_id: int,
    ease: int | None,
    expected_preset: str,
) -> None:
    reviewer = _rwkv_reviewer(resolved_preset_id="young")
    card = _rwkv_card(card_id=card_id, note_id=10, duration_millis=100)
    identity = rwkv_review_identity(reviewer, card)
    assert identity is not None
    pending_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        identity=replace(identity, card_id=1),
        is_query=False,
        ease=3,
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(1, 3, 2, 2, 5_000, pending_input),
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR,
        rwkv_scheduler._RwkvAnswerPresetOverride(1, 3, _expected_preset_hash("mature")),
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
        _use_pending_answer=use_pending_answer,
    )

    assert review_input.identity.preset_id == _expected_preset_hash(expected_preset)
    assert pending_input.identity.preset_id == _expected_preset_hash("young")


def test_grade_now_batch_can_be_undone_and_redone_incrementally() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    counter.set(7)
    inputs = [
        replace(
            _rwkv_review_input(card_id=1, note_id=10),
            is_query=False,
            ease=3,
        ),
        replace(
            _rwkv_review_input(card_id=2, note_id=20),
            is_query=False,
            ease=4,
        ),
    ]
    query_card = _rwkv_card(card_id=3, note_id=30, duration_millis=0)

    before = backend.predict_review(reviewer=reviewer, card=query_card)
    backend.review_inputs_answered(reviewer, inputs)
    after = backend.predict_review(reviewer=reviewer, card=query_card)
    undone = backend.answer_undone(7, 8)
    after_undo = backend.predict_review(reviewer=reviewer, card=query_card)
    redone = backend.answer_redone(8, 9)
    after_redo = backend.predict_review(reviewer=reviewer, card=query_card)

    assert before is not None
    assert after is not None
    assert after_undo is not None
    assert after_redo is not None
    assert after.retrievability == pytest.approx(0.65)
    assert undone == [1, 2]
    assert after_undo.retrievability == before.retrievability
    assert redone == [1, 2]
    assert after_redo.retrievability == after.retrievability


def test_grade_now_excluded_batch_preserves_undo_and_redo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_review_id = 1_000
    excluded_review_id = 2_000
    previous_row = (previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500)
    excluded_row = (excluded_review_id, 1, 10, 100, 3, 0, 3, 4, 0)

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert args == ()
            if sql == "select max(id) from revlog":
                return previous_review_id
            assert sql == "select mod from col"
            return 123

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            if "select id, nid" in sql:
                assert args == ()
                return [(1, 10, 100)]
            if "r.id > ?" in sql:
                assert args == (previous_review_id,)
                return [excluded_row]
            assert "from revlog r" in sql
            assert args == ()
            return [previous_row]

        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    reviewer.mw.col.get_card = lambda _card_id: _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=0,
        deck_id=100,
    )
    counter = _UndoCounter(reviewer)
    counter.set(6)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(last_review_id=previous_review_id, review_count=1)
    )

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])
    assert reconciliation is not None
    counter.set(7)
    assert rwkv_scheduler.record_grade_now_answers(reconciliation)
    assert runtime.answered_inputs == []

    changes = collection_pb2.OpChanges(card=True, study_queues=True)
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert record_collection_undo(_undo_result(counter=7, next_counter=8)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    assert record_collection_redo(_undo_result(counter=8, next_counter=9)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


def test_reviewer_undo_skips_its_queue_invalidation_once() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [1])
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert rwkv_scheduler._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.calls == []

    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert rwkv_scheduler._rwkv_study_queue_generation == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rpc.calls[-1]["scores"] == []


def test_reviewer_redo_skips_generic_invalidation_and_updates_session() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer._answeredIds = [1]
    setattr(reviewer, rwkv_scheduler._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, [3, 2])
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert reviewer._answeredIds == [1, 2]
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 3
    assert not rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.card_info_calls[-1] == {"card_id": 2, "retrievability": None}


def test_async_reviewer_queue_result_rejects_changed_queue_context() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    context = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    assert context is not None
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=context,
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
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
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )

    reviewer.mw.col.sched._timing_today = lambda: SimpleNamespace(
        now=43 * 86_400 + 100,
        days_elapsed=43,
        next_day_at=44 * 86_400,
    )

    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        reviewer,
        result,
    )
    assert rpc.calls == []


def test_rwkv_workload_fallback_grade_probabilities_shift_with_retrievability() -> None:
    low = rwkv_scheduler._fallback_rwkv_grade_probabilities(0.55)
    high = rwkv_scheduler._fallback_rwkv_grade_probabilities(0.95)

    assert math.isclose(sum(low), 1.0)
    assert math.isclose(sum(high), 1.0)
    assert low[0] > high[0]
    assert high[3] > low[3]


def test_comparison_input_preserves_fsrs_internal_memory() -> None:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(
        card_id=1,
        note_id=2,
        deck_id=3,
        fsrs_memory_state=cards_pb2.FsrsMemoryState(
            stability=11.0, difficulty=5.0, stability_internal=10.0, stability_fast=6.0
        ),
        fsrs_parameters=[1.0, 2.0],
        fsrs_historical_retention=0.85,
    )

    review = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(row)

    assert review.fsrs_memory_state == pytest.approx((10.0, 5.0, 6.0))
    assert review.fsrs_parameters == (1.0, 2.0)
    assert review.fsrs_historical_retention == pytest.approx(0.85)


def test_rwkv_workload_review_model_populates_time_matrix_from_cache() -> None:
    rows = [
        (retrievability, ease, int((base_seconds + ease) * 1000))
        for retrievability, base_seconds in [(0.95, 10), (0.85, 12), (0.75, 14)]
        for ease in (1, 2, 3, 4)
    ]

    class Db:
        def all(self, _query: str) -> list[tuple[float, int, int]]:
            return rows

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=Db())))

    model = rwkv_scheduler._rwkv_simulator_review_model(reviewer)
    response = scheduler_pb2.SimulateFsrsWorkloadResponse()
    rwkv_scheduler._apply_rwkv_review_time_model(response, model)
    high_r_bucket = rwkv_scheduler._rwkv_simulator_ui_bucket(0.95)

    assert response.review_time_r_bucket_count == 20
    assert response.review_time_s_bucket_count == 1
    assert len(response.review_time_again_seconds) == 20
    assert len(response.review_time_sample_counts) == 20
    assert sum(response.review_time_sample_counts) == len(rows)
    assert response.review_time_sample_counts[high_r_bucket] == 4
    assert list(response.review_time_again_coeffs) == pytest.approx(
        [10.0, 20.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_easy_coeffs) == pytest.approx(
        [13.0, 20.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_grade_weights) == pytest.approx(
        [0.25, 0.25, 0.25, 0.25]
    )
    assert len(response.review_time_success_grade_probs) == 60
    assert len(response.review_time_transition_probs) == 16


def test_rwkv_workload_simulation_inputs_include_new_and_eligible_review_cards() -> (
    None
):
    review = _rwkv_review_input(card_id=1, note_id=10)
    new = replace(
        _rwkv_review_input(card_id=4, note_id=40),
        card_type=0,
        current_elapsed_days=None,
    )
    learning = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        card_type=1,
    )
    missing_elapsed = replace(
        _rwkv_review_input(card_id=3, note_id=30),
        current_elapsed_days=None,
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, review), (2, learning), (4, new)],
            512: [(3, missing_elapsed)],
        },
        loaded_rows=4,
        parsed_cards=4,
        cards_with_state=4,
        disabled_config_cards=0,
        eligible_cards=4,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    assert rwkv_scheduler._rwkv_simulation_inputs(input_build) == [
        (1, review, 64),
        (4, new, 64),
    ]


def test_rwkv_workload_review_order_uses_shared_request_order() -> None:
    short = rwkv_scheduler._rwkv_simulation_card(
        replace(_rwkv_review_input(card_id=1, note_id=10), interval_days=3),
        RwkvReviewPrediction(retrievability=0.8),
        target_retention=0.9,
    )
    long = rwkv_scheduler._rwkv_simulation_card(
        replace(_rwkv_review_input(card_id=2, note_id=20), interval_days=30),
        RwkvReviewPrediction(retrievability=0.7),
        target_retention=0.9,
    )

    short_prediction = RwkvReviewPrediction(retrievability=0.8)
    long_prediction = RwkvReviewPrediction(retrievability=0.7)
    assert rwkv_scheduler._rwkv_simulation_review_sort_key(
        short, short_prediction, 3, 0.9
    ) < rwkv_scheduler._rwkv_simulation_review_sort_key(long, long_prediction, 3, 0.9)
    assert rwkv_scheduler._rwkv_simulation_review_sort_key(
        long, long_prediction, 7, 0.9
    ) < rwkv_scheduler._rwkv_simulation_review_sort_key(short, short_prediction, 7, 0.9)


@pytest.mark.parametrize("resident", [False, True])
def test_rwkv_workload_simulation_uses_embedded_runtime_fast_path(
    monkeypatch: pytest.MonkeyPatch,
    resident: bool,
) -> None:
    review = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={64: [(1, review)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )
    progress_updates: list[tuple[int, int]] = []
    real_set_progress = rwkv_scheduler._set_rwkv_workload_progress

    def record_progress(current: int, total: int) -> None:
        progress_updates.append((current, total))
        real_set_progress(current, total)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_set_rwkv_workload_progress",
        record_progress,
    )

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []
            self.restored: list[RwkvBackendCacheSnapshot] = []

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("fast path should not use Python prediction batches")

        def supports_resident_workload_simulation(self) -> bool:
            return resident

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            assert not resident, "resident simulation must not serialize the state"
            return snapshot

        def restore_cache_snapshot(self, restored: RwkvBackendCacheSnapshot) -> None:
            self.restored.append(restored)

        def simulate_workload(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(5, 71)
            self.calls.append(kwargs)
            return (
                1.25,
                2.5,
                [
                    (30, 3.0, 4.0, 5.0, 6),
                    (31, 7.0, 8.0, 9.0, 4),
                    (32, 11.0, 12.0, 13.0, 10),
                ],
            )

    backend = Backend()
    mw = SimpleNamespace(col=SimpleNamespace(db=SimpleNamespace()))
    review_model = rwkv_scheduler._RwkvSimulatorReviewModel(
        grade_seconds=(1.0, 2.0, 3.0, 4.0),
        bucket_probabilities={},
        review_time_r_bucket_count=2,
        review_time_s_bucket_count=1,
        review_time_again_seconds=(11.0, 12.0),
        review_time_hard_seconds=(21.0, 22.0),
        review_time_good_seconds=(31.0, 32.0),
        review_time_easy_seconds=(41.0, 42.0),
        review_time_sample_counts=(3, 4),
        review_time_again_coeffs=(10.0, 1.0, 0.0, 0.0, 0.0),
        review_time_hard_coeffs=(20.0, 2.0, 0.0, 0.0, 0.0),
        review_time_good_coeffs=(30.0, 3.0, 0.0, 0.0, 0.0),
        review_time_easy_coeffs=(40.0, 4.0, 0.0, 0.0, 0.0),
        review_time_grade_weights=(0.1, 0.2, 0.3, 0.4),
        review_time_transition_probs=(0.25,) * 16,
        review_time_transition_counts=(0,) * 16,
        review_time_success_grade_probs=(1 / 3,) * 6,
        review_time_success_grade_counts=(3, 4),
    )
    set_reviewer_backend(backend)
    key = (id(backend), id(mw.col))
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = resident_identity
    monkeypatch.setattr(
        rwkv_scheduler,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(rwkv_scheduler, "_reviewer_backend_warmed_up", lambda _: True)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **_: input_build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_simulator_review_model",
        lambda _: review_model,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_simulation_memorized",
        lambda *_: (_ for _ in ()).throw(
            AssertionError("fast path should not use Python simulation")
        ),
    )

    request = scheduler_pb2.SimulateFsrsReviewRequest(
        search="deck:current",
        days_to_simulate=12,
        review_limit=34,
        new_limit=7,
        new_cards_ignore_review_limit=True,
        max_interval=456,
        review_order=3,
        suspend_after_lapse_count=9,
    )
    response = rwkv_scheduler.simulate_rwkv_workload(request, mw=mw)

    assert response.reviewless_end_memorized == pytest.approx(1.25)
    assert response.reviewless_end_weighted_memorized == pytest.approx(2.5)
    assert dict(response.memorized) == {
        30: pytest.approx(3.0),
        31: pytest.approx(7.0),
        32: pytest.approx(11.0),
    }
    assert dict(response.weighted_memorized) == {
        30: pytest.approx(4.0),
        31: pytest.approx(8.0),
        32: pytest.approx(12.0),
    }
    assert dict(response.cost) == {
        30: pytest.approx(5.0),
        31: pytest.approx(9.0),
        32: pytest.approx(13.0),
    }
    # A higher target can produce fewer reviews in a particular simulation.
    # Report the actual counts, so they remain consistent with its costs.
    assert dict(response.review_count) == {30: 6, 31: 4, 32: 10}
    assert response.review_time_r_bucket_count == 2
    assert response.review_time_s_bucket_count == 1
    assert list(response.review_time_again_seconds) == pytest.approx([11.0, 12.0])
    assert list(response.review_time_hard_seconds) == pytest.approx([21.0, 22.0])
    assert list(response.review_time_good_seconds) == pytest.approx([31.0, 32.0])
    assert list(response.review_time_easy_seconds) == pytest.approx([41.0, 42.0])
    assert list(response.review_time_sample_counts) == [3, 4]
    assert list(response.review_time_again_coeffs) == pytest.approx(
        [10.0, 1.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_good_coeffs) == pytest.approx(
        [30.0, 3.0, 0.0, 0.0, 0.0]
    )
    assert list(response.review_time_grade_weights) == pytest.approx(
        [0.1, 0.2, 0.3, 0.4]
    )
    assert len(response.review_time_transition_probs) == 16
    assert len(response.review_time_success_grade_probs) == 6
    assert backend.restored == []
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == resident_identity
    assert backend.calls == [
        {
            "inputs": [(1, review, 64)],
            "snapshot": None if resident else snapshot,
            "min_dr": 30,
            "max_dr": 99,
            "target_dr_step": 1,
            "days_to_simulate": 12,
            "scheduling": rwkv_scheduler._RwkvWorkloadScheduling(
                review_limit=34,
                new_limit=7,
                new_cards_ignore_review_limit=True,
                max_interval=456,
                review_order=3,
                suspend_after_lapses=9,
            ),
            "state_update_interval": 1,
            "review_model": review_model,
        }
    ]
    assert progress_updates == [(0, 0), (0, 71), (5, 71), (71, 71)]
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


@pytest.mark.parametrize(
    ("learner", "both_learners"),
    [
        (scheduler_pb2.RwkvComparisonOptions.RWKV, False),
        (scheduler_pb2.RwkvComparisonOptions.FSRS, True),
        (scheduler_pb2.RwkvComparisonOptions.RWKV, True),
    ],
)
def test_comparison_returns_paired_results_for_the_same_sample(
    monkeypatch: pytest.MonkeyPatch,
    learner: int,
    both_learners: bool,
) -> None:
    reviews = [
        replace(
            _rwkv_review_input(card_id=card_id, note_id=card_id + 100),
            fsrs_memory_state=(12.0, 5.0, 8.0),
        )
        for card_id in (1, 2)
    ]
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(review.identity.card_id, review) for review in reviews]
        },
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def supports_resident_workload_simulation(self) -> bool:
            return True

        def restore_cache_snapshot(self, _snapshot: object) -> None:
            raise AssertionError("resident state must not be restored")

        def compare_workloads(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(3, 17)
            self.calls.append(kwargs)
            return (
                (1.0, 0.5, [(90, 1.5, 0.7, 20.0, 3)]),
                (1.0, 0.5, [(90, 1.7, 0.8, 18.0, 2)]),
                (0.8, 0.4, [(90, 1.2, 0.6, 20.0, 3)]),
                (0.8, 0.4, [(90, 1.4, 0.7, 18.0, 2)]),
                1,
            )

    backend = Backend()
    mw = SimpleNamespace(col=SimpleNamespace(db=SimpleNamespace()))
    set_reviewer_backend(backend)
    rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(mw.col))] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(rwkv_scheduler, "_reviewer_backend_warmed_up", lambda _: True)
    captured: list[dict[str, object]] = []

    def load_inputs(**kwargs: object) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        captured.append(kwargs)
        return input_build

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_review_input_batches_for_search", load_inputs
    )
    model = rwkv_scheduler._RwkvSimulatorReviewModel(
        grade_seconds=(1.0, 2.0, 3.0, 4.0), bucket_probabilities={}
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_simulator_review_model", lambda _: model)
    background = [(reviews[1], 0, 0, -1, -1)]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_comparison_background", lambda *_: background
    )
    progress_updates: list[tuple[int, int]] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_set_rwkv_workload_progress",
        lambda a, b: progress_updates.append((a, b)),
    )
    request = scheduler_pb2.SimulateFsrsReviewRequest(
        search="deck:current",
        days_to_simulate=9,
        review_limit=20,
        rwkv_workload_sample_limit=1,
        rwkv_workload_target_step=10,
        rwkv_comparison=scheduler_pb2.RwkvComparisonOptions(
            learner=learner,
            scenario=scheduler_pb2.RwkvComparisonOptions.TEMPORARY_DROP,
            repetitions=1,
            compare_both_learners=both_learners,
        ),
    )

    response = rwkv_scheduler.compare_rwkv_and_fsrs_workload(request, mw=mw)

    assert response.total_cards == 2
    assert response.sampled_cards == 1
    assert response.estimated_fsrs_states == 1
    assert dict(response.fsrs.review_count) == {90: 3}
    assert dict(response.rwkv.review_count) == {90: 2}
    assert dict(response.fsrs_scored_by_fsrs.memorized) == {90: pytest.approx(1.5)}
    assert dict(response.fsrs_scored_by_rwkv.memorized) == {90: pytest.approx(1.2)}
    primary_score = (
        response.fsrs_scored_by_rwkv
        if learner == scheduler_pb2.RwkvComparisonOptions.RWKV
        else response.fsrs_scored_by_fsrs
    )
    assert dict(response.fsrs.memorized) == dict(primary_score.memorized)
    assert (
        response.fsrs.reviewless_end_memorized == response.rwkv.reviewless_end_memorized
    )
    assert captured[0]["include_comparison_data"] is True
    assert backend.calls[0]["input_scale"] == 2.0
    assert len(cast(Sequence[object], backend.calls[0]["inputs"])) == 1
    assert response.background_reviews == 1
    assert len(backend.calls) == (2 if both_learners else 1)
    assert response.HasField("other_learner") is both_learners
    if both_learners:
        first, second = backend.calls
        assert first["inputs"] is second["inputs"]
        assert first["background"] is second["background"] is background
        assert first["review_model"] is second["review_model"] is model
        other_request = cast(scheduler_pb2.SimulateFsrsReviewRequest, second["request"])
        assert other_request.rwkv_comparison.learner != learner
        assert (
            other_request.rwkv_comparison.scenario == request.rwkv_comparison.scenario
        )
        assert not other_request.rwkv_comparison.compare_both_learners
        assert response.other_learner.background_reviews == 1
        assert dict(response.other_learner.fsrs_scored_by_fsrs.memorized) == {
            90: pytest.approx(1.5)
        }
    total = 34 if both_learners else 17
    assert progress_updates == (
        [(0, total), (3, total), (20, total), (total, total)]
        if both_learners
        else [(0, total), (3, total), (total, total)]
    )


def test_comparison_background_uses_recent_other_cards_and_current_elapsed_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_start = 1_000_000_000
    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda _: SimpleNamespace(days_elapsed=400, next_day_at=day_start + 86_400),
    )
    old = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=34)
    repeated = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=35)
    sampled = replace(_rwkv_review_input(card_id=1, note_id=10), day_offset=399)
    latest = replace(_rwkv_review_input(card_id=2, note_id=20), day_offset=400)
    review_ids = [
        (day_start - 366 * 86_400 + 100) * 1000,
        (day_start - 365 * 86_400 + 200) * 1000,
        (day_start - 86_400 + 300) * 1000,
        (day_start + 400) * 1000,
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda _: SimpleNamespace(
            reviews=[old, repeated, sampled, latest], review_ids=review_ids
        ),
    )

    background = rwkv_scheduler._rwkv_comparison_background(
        object(), [(1, sampled, 64)]
    )

    assert len(background) == 1
    review, pattern_day, second, last_day, last_second = background[0]
    assert review.identity.card_id == 2
    assert review.day_offset == 400
    assert (pattern_day, second, last_day, last_second) == (0, 200, 0, 400)


def test_reviewer_answer_during_workload_simulation_invalidates_temporary_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_temporary_state = threading.Event()
    release_simulation = threading.Event()
    review = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={64: [(1, review)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    class Backend:
        def __init__(self) -> None:
            self.state = "resident"
            self.answer_calls: list[tuple[object, object, int]] = []

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("Python simulation should use live prediction calls")

        def cache_snapshot(self) -> str:
            return self.state

        def restore_cache_snapshot(self, snapshot: str) -> None:
            self.state = snapshot

        def simulate_workload(self, **_kwargs: object) -> None:
            return None

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answer_calls.append((reviewer, card, ease))

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **_: input_build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_simulator_review_model",
        lambda _: rwkv_scheduler._RwkvSimulatorReviewModel(
            grade_seconds=(1.0, 2.0, 3.0, 4.0),
            bucket_probabilities={},
        ),
    )

    def block_in_temporary_state(*_args: object) -> tuple[float, float]:
        backend.state = "temporary"
        entered_temporary_state.set()
        assert release_simulation.wait(timeout=5)
        return 0.0, 0.0

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_simulation_memorized",
        block_in_temporary_state,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_simulate_rwkv_workload_for_target",
        lambda *_args, **_kwargs: rwkv_scheduler._RwkvSimulationPoint(
            memorized=0.0,
            weighted_memorized=0.0,
            cost=0.0,
            review_count=0,
        ),
    )

    errors: list[BaseException] = []

    def simulate() -> None:
        try:
            rwkv_scheduler.simulate_rwkv_workload(
                scheduler_pb2.SimulateFsrsReviewRequest(
                    days_to_simulate=1,
                    review_limit=1,
                    rwkv_workload_target_step=69,
                ),
                mw=reviewer.mw,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=simulate)
    thread.start()
    try:
        assert entered_temporary_state.wait(timeout=5)
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        assert backend.answer_calls == []
        assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    finally:
        release_simulation.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], InterruptedError)
    assert backend.state == "resident"
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_waiting_temporary_operation_does_not_hide_resident_state() -> None:
    backend = SimpleNamespace()
    set_reviewer_backend(cast(Any, backend))
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    release = threading.Event()
    holder = _start_multi_batch_execution_lock_holder(release)
    entered = threading.Event()
    completed = threading.Event()

    def run_temporary_operation() -> None:
        with rwkv_scheduler._temporary_reviewer_backend_operation(
            reviewer,
            cast(Any, backend),
            cache_snapshot=lambda: "snapshot",
            restore_cache_snapshot=lambda _snapshot: None,
        ) as temporary:
            assert temporary is not None
            entered.set()
        completed.set()

    worker = threading.Thread(target=run_temporary_operation)
    worker.start()
    try:
        assert not entered.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
        assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (0, identity)
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_rwkv_workload_background_job_can_be_polled_and_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    captured_cancel_event: list[threading.Event | None] = []

    def simulate(data: bytes, *, cancel_event: threading.Event | None = None) -> bytes:
        assert data == b"request"
        captured_cancel_event.append(cancel_event)
        started.set()
        release.wait(timeout=5)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("cancelled")
        response = scheduler_pb2.SimulateFsrsWorkloadResponse(
            reviewless_end_memorized=1.25,
        )
        return response.SerializeToString()

    monkeypatch.setattr(rwkv_scheduler, "simulate_rwkv_workload_bytes", simulate)

    rwkv_scheduler.start_rwkv_workload_bytes(b"request")
    assert started.wait(timeout=5)
    assert rwkv_scheduler.rwkv_workload_result_bytes() is None

    rwkv_scheduler.cancel_rwkv_workload()
    assert captured_cancel_event[0] is not None
    assert captured_cancel_event[0].is_set()
    release.set()
    for _ in range(100):
        try:
            rwkv_scheduler.rwkv_workload_result_bytes()
        except ValueError as exc:
            assert str(exc) == "cancelled"
            break
        time.sleep(0.01)
    else:
        raise AssertionError("RWKV workload job did not finish")


def test_rwkv_workload_background_job_returns_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = scheduler_pb2.SimulateFsrsWorkloadResponse(
        reviewless_end_memorized=2.5,
    )

    def simulate_done(
        data: bytes,
        *,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        assert data == b"request"
        assert cancel_event is not None
        return response.SerializeToString()

    monkeypatch.setattr(
        rwkv_scheduler,
        "simulate_rwkv_workload_bytes",
        simulate_done,
    )

    rwkv_scheduler.start_rwkv_workload_bytes(b"request")
    for _ in range(100):
        result = rwkv_scheduler.rwkv_workload_result_bytes()
        if result is not None:
            parsed = scheduler_pb2.SimulateFsrsWorkloadResponse()
            parsed.ParseFromString(result)
            assert parsed.reviewless_end_memorized == pytest.approx(2.5)
            break
        time.sleep(0.01)
    else:
        raise AssertionError("RWKV workload job did not finish")


def test_rwkv_workload_simulation_samples_evenly_by_card_id() -> None:
    inputs = [
        (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id + 100), 64)
        for card_id in [50, 10, 40, 20, 30]
    ]

    sampled = rwkv_scheduler._sample_rwkv_simulation_inputs(inputs, 3)

    assert [card_id for card_id, _, _ in sampled] == [10, 30, 50]


def test_rwkv_workload_sampling_scales_daily_review_limit() -> None:
    assert rwkv_scheduler._rwkv_sampled_review_limit(200, 25.0) == 8
    assert rwkv_scheduler._rwkv_sampled_review_limit(10, 25.0) == 1
    assert rwkv_scheduler._rwkv_sampled_review_limit(0, 25.0) == 0
    assert rwkv_scheduler._rwkv_sampled_review_limit(200, 1.0) == 200


def test_rwkv_workload_scaling_caps_review_count_to_daily_limit() -> None:
    response = scheduler_pb2.SimulateFsrsWorkloadResponse(
        reviewless_end_memorized=1.0,
        reviewless_end_weighted_memorized=2.0,
    )
    response.memorized[30] = 3.0
    response.weighted_memorized[30] = 4.0
    response.cost[30] = 5.0
    response.review_count[30] = 12

    rwkv_scheduler._scale_rwkv_workload_response(
        response,
        10.0,
        review_count_cap=50,
    )

    assert response.reviewless_end_memorized == pytest.approx(10.0)
    assert response.reviewless_end_weighted_memorized == pytest.approx(20.0)
    assert dict(response.memorized) == {30: pytest.approx(30.0)}
    assert dict(response.weighted_memorized) == {30: pytest.approx(40.0)}
    assert dict(response.cost) == {30: pytest.approx(50.0)}
    assert dict(response.review_count) == {30: 50}


def test_rwkv_workload_target_drs_include_max_endpoint() -> None:
    assert rwkv_scheduler._rwkv_workload_target_drs(30, 95, 10) == [
        30,
        40,
        50,
        60,
        70,
        80,
        90,
        95,
    ]
    assert rwkv_scheduler._rwkv_workload_progress_total_for_step(30, 95, 10) == 9


def test_rwkv_memorised_history_builds_progressive_daily_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt import rwkv_srs_benchmark

    review_one = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        duration_millis=1000,
        day_offset=10,
        current_elapsed_days=-1,
        current_elapsed_seconds=-1,
    )
    review_two = replace(
        _rwkv_review_input(card_id=2, note_id=102),
        is_query=False,
        ease=3,
        duration_millis=1000,
        day_offset=11,
        current_elapsed_days=-1,
        current_elapsed_seconds=-1,
    )
    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[review_one, review_two],
        review_ids=[1000, 2000],
        previous_review_id_by_card={1: 1000, 2: 2000},
        previous_interval_days_by_card={1: 4, 2: 4},
        review_count_by_card={1: 1, 2: 1},
        last_review_id=2000,
        review_count=2,
    )

    class Runtime:
        warmups: list[list[RwkvReviewInput]] = []

        def __init__(self, **_kwargs: object) -> None:
            pass

        def warm_up_reviews_in_place(self, reviews: Sequence[RwkvReviewInput]) -> None:
            self.warmups.append(list(reviews))

        def predict_retrievability_many_from_warm_up(
            self, reviews: Sequence[RwkvReviewInput]
        ) -> list[float]:
            return [
                1.0 - 0.1 * (review.current_elapsed_days or 0) for review in reviews
            ]

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=11, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_current_embedded_rwkv_model_path",
        lambda: Path("model.bin"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_deck_config_for_deck_id",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )
    job = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
    )

    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), job)

    assert job.current == 3
    assert job.total == 3
    assert job.completed_through_day == 11
    assert job.retrievability_by_day == pytest.approx([1.0, 1.9])
    assert job.note_retrievability_by_day == pytest.approx([1.0, 1.9])
    assert job.card_count_by_day == [1, 2]
    assert job.result is not None
    assert job.result.identity == "identity"
    assert [(card.card_id, card.start_day) for card in job.result.cards] == [
        (1, 10),
        (2, 11),
    ]
    assert [
        int.from_bytes(job.result.cards[0].values[offset : offset + 2], "little")
        for offset in (0, 2)
    ] == [65_535, round(0.9 * 65_535)]


def test_rwkv_memorised_day_prefers_packed_runtime() -> None:
    import struct

    previous = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        duration_millis=1_000,
        day_offset=10,
    )

    class Runtime:
        def predict_memorised_retrievability_from_warm_up(
            self,
            inputs: Sequence[RwkvReviewInput],
            *,
            day: int,
        ) -> bytes:
            assert list(inputs) == [previous]
            assert day == 12
            return struct.pack("<f", 0.75)

        def predict_retrievability_many_from_warm_up(
            self,
            _inputs: object,
        ) -> list[float]:
            raise AssertionError("tuple resident path should not be used")

    predictions = rwkv_scheduler._predict_rwkv_memorised_day(
        Runtime(),
        [previous],
        day=12,
    )

    assert list(predictions) == pytest.approx([0.75])


def test_release_rwkv_free_memory_skips_older_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anki import _rsbridge

    monkeypatch.delattr(_rsbridge, "rwkv_release_free_memory", raising=False)
    monkeypatch.setattr(
        rwkv_scheduler.threading,
        "Thread",
        lambda **_kwargs: pytest.fail("older bridge should not start a thread"),
    )

    rwkv_scheduler._release_rwkv_free_memory()


def test_release_rwkv_free_memory_does_not_wait_for_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anki import _rsbridge

    started = threading.Event()
    finish = threading.Event()
    done = threading.Event()
    daemon: list[bool] = []

    def release() -> None:
        daemon.append(threading.current_thread().daemon)
        started.set()
        try:
            assert finish.wait(5)
        finally:
            done.set()

    monkeypatch.setattr(_rsbridge, "rwkv_release_free_memory", release, raising=False)
    try:
        rwkv_scheduler._release_rwkv_free_memory()
        assert started.wait(5)
        assert not done.is_set()
        assert daemon == [True]
    finally:
        finish.set()
        assert done.wait(5)


@pytest.mark.parametrize("outcome", ["success", "cancelled", "failed"])
def test_memorised_job_releases_free_memory_after_runtime_is_freed(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    from anki import _rsbridge

    class Runtime:
        pass

    job = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(), display_card_ids=frozenset((1,))
    )
    runtime_refs: list[weakref.ReferenceType[Runtime]] = []
    releases: list[tuple[bool, bool]] = []
    released = threading.Event()

    def compute(_mw: object, _job: object) -> None:
        runtime = Runtime()
        runtime_refs.append(weakref.ref(runtime))
        if outcome == "cancelled":
            raise InterruptedError
        if outcome == "failed":
            raise ValueError("failed replay")

    def release() -> None:
        releases.append((job.done, runtime_refs[0]() is None))
        released.set()

    monkeypatch.setattr(rwkv_scheduler, "_compute_rwkv_memorised_history", compute)
    monkeypatch.setattr(_rsbridge, "rwkv_release_free_memory", release, raising=False)

    rwkv_scheduler._run_rwkv_memorised_history_job(SimpleNamespace(), job)

    assert released.wait(5)
    assert releases == [(True, True)]


def test_rwkv_memorised_start_reuses_identical_active_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = "identity-one"
    started_threads: list[object] = []

    class Thread:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def start(self) -> None:
            started_threads.append(self)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_memorised_history_job", None)
    monkeypatch.setattr(
        rwkv_scheduler,
        "rwkv_memorised_history_identity",
        lambda _mw: identity,
    )
    monkeypatch.setattr(rwkv_scheduler.threading, "Thread", Thread)

    mw = SimpleNamespace()
    rwkv_scheduler.start_rwkv_memorised_history(mw, [2, 1])
    first_job = rwkv_scheduler._rwkv_memorised_history_job
    assert first_job is not None
    assert len(started_threads) == 1

    rwkv_scheduler.start_rwkv_memorised_history(mw, [1, 2])
    assert rwkv_scheduler._rwkv_memorised_history_job is first_job
    assert len(started_threads) == 1
    assert not first_job.cancel_event.is_set()

    identity = "identity-two"
    rwkv_scheduler.start_rwkv_memorised_history(mw, [1, 2])
    second_job = rwkv_scheduler._rwkv_memorised_history_job
    assert second_job is not None
    assert second_job is not first_job
    assert len(started_threads) == 2
    assert first_job.cancel_event.is_set()
    assert second_job.request_identity == "identity-two"


def test_rwkv_memorised_identity_uses_resident_history_without_db_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def all(self, _sql: str) -> list[tuple[int, int]]:
            pytest.fail("resident Memorised identity must not query revlog")

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_ready_state_cache_history_identity",
        lambda _reviewer: _rwkv_resident_identity(
            last_review_id=5000,
            review_count=3,
            history_hash=rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
            replay_key="replay-key",
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: pytest.fail(
            "ready cache identity should avoid a history scan"
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: json.dumps(
            {
                "lastReviewId": values["last_review_id"],
                "reviewCount": values["review_count"],
                "historyHash": values["history_hash"],
                "replayKey": values["replay_key"],
            }
        ),
    )
    identity = json.loads(
        rwkv_scheduler.rwkv_memorised_history_identity(
            SimpleNamespace(col=SimpleNamespace(db=DB()))
        )
    )

    assert identity == {
        "lastReviewId": 5000,
        "reviewCount": 3,
        "historyHash": rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
        "replayKey": "replay-key",
    }


def test_rwkv_memorised_identity_falls_back_to_canonical_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def all(self, _sql: str) -> list[tuple[int, int]]:
            pytest.fail("fallback must use the canonical history builder directly")

    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card={},
        previous_interval_days_by_card={},
        review_count_by_card={},
        last_review_id=2000,
        review_count=2,
        history_hash="a" * 64,
        replay_key="canonical-replay",
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_ready_state_cache_history_identity",
        lambda _reviewer: None,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: json.dumps(values),
    )

    identity = json.loads(
        rwkv_scheduler.rwkv_memorised_history_identity(
            SimpleNamespace(col=SimpleNamespace(db=DB()))
        )
    )

    assert identity["last_review_id"] == 2000
    assert identity["review_count"] == 2
    assert identity["history_hash"] == "a" * 64
    assert identity["replay_key"] == "canonical-replay"


def test_rwkv_memorised_canonical_identity_is_cached_when_runtime_identity_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        return history

    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64
    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64

    assert scans == 1
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        rwkv_scheduler._resident_state_identity(history),
    )


def test_rwkv_memorised_canonical_scan_crossing_mutation_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0
    scan_started = threading.Event()
    resume_scan = threading.Event()

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        if scans == 1:
            scan_started.set()
            assert resume_scan.wait(timeout=5)
        return history

    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    identities: list[str] = []
    scan_thread = threading.Thread(
        target=lambda: identities.append(
            rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
        )
    )
    scan_thread.start()
    assert scan_started.wait(timeout=5)
    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="test mutation during canonical scan",
    )
    resume_scan.set()
    scan_thread.join(timeout=5)

    assert not scan_thread.is_alive()
    assert identities == ["d" * 64]
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache

    assert rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw) == "d" * 64
    assert scans == 2
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key][0] == 1


def test_rwkv_memorised_canonical_identity_is_invalidated_by_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    history = _rwkv_canonical_history()
    scans = 0

    def canonical_history(
        _reviewer: object,
    ) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
        nonlocal scans
        scans += 1
        return history

    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        canonical_history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda _reviewer, **values: cast(str, values["history_hash"]),
    )

    rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
    assert warmup_key in rwkv_scheduler._rwkv_memorised_history_identity_cache

    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    rwkv_scheduler.rwkv_memorised_history_identity(reviewer.mw)
    assert scans == 2


def test_rwkv_memorised_identity_includes_canonical_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_cache_key",
        lambda _reviewer: {"collection": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda _reviewer: False,
    )
    monkeypatch.setattr(rwkv_scheduler, "_day_offset", lambda _reviewer: 42)

    presets = [{"id": 1}]
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(decks=SimpleNamespace(all_config=lambda: presets))
        )
    )
    identity = json.loads(
        rwkv_scheduler._rwkv_memorised_history_identity(
            reviewer,
            last_review_id=2000,
            review_count=2,
            history_hash="b" * 64,
            replay_key="canonical-replay",
        )
    )

    assert identity["version"] == 4
    assert identity["historyHash"] == "b" * 64
    assert identity["replayKey"] == "canonical-replay"

    presets.append({"id": 2})
    assert (
        json.loads(
            rwkv_scheduler._rwkv_memorised_history_identity(
                reviewer,
                last_review_id=2000,
                review_count=2,
                history_hash="b" * 64,
                replay_key="canonical-replay",
            )
        )
        == identity
    )


def test_rwkv_memorised_identity_uses_only_resident_state_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace()
    warmup_key = (1, 2)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_warmup_key",
        lambda _reviewer: warmup_key,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_metadata",
        lambda _reviewer: pytest.fail(
            "Memorised must not infer resident identity from disk"
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_replay_semantics_key",
        lambda _reviewer, **_kwargs: pytest.fail(
            "resident identity must not recompute replay semantics"
        ),
    )
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None

    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity

    assert (
        rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer)
        is resident_identity
    )


def test_rwkv_memorised_unknown_resident_identity_is_not_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace()
    warmup_key = (1, 2)
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_warmup_key",
        lambda _reviewer: warmup_key,
    )

    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None


def test_cache_restore_does_not_publish_after_collection_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_unavailable_cache_restore_is_not_retried_for_same_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="unrelated collection mutation",
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 2


def test_failed_cache_restore_is_not_retried_for_same_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        raise RuntimeError("cache read failed")

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0


def test_cold_answer_does_not_retry_unavailable_cache_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = SimpleNamespace()
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert restore_calls == 1

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 1


def test_deleted_reviewer_card_defers_cache_restore_for_current_generation() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()

    rwkv_scheduler.defer_reviewer_backend_cache_restore(
        reviewer,
        reason="reviewer card deleted",
    )

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    assert rwkv_scheduler._reviewer_backend_cold_fallback_generations[warmup_key] == 0
    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False


def test_cache_publish_and_invalidation_are_atomic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    publish_write_started = threading.Event()
    allow_publish_write = threading.Event()

    class BlockingWarmupStates(
        dict[
            tuple[int, int],
            rwkv_scheduler.RwkvResidentStateIdentity | None,
        ]
    ):
        def __setitem__(
            self,
            key: tuple[int, int],
            value: rwkv_scheduler.RwkvResidentStateIdentity | None,
        ) -> None:
            publish_write_started.set()
            assert allow_publish_write.wait(timeout=5)
            super().__setitem__(key, value)

    states = BlockingWarmupStates()
    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_warmup_states",
        states,
    )
    publish_result: Future[bool] = Future()
    invalidation_result: Future[None] = Future()

    def publish() -> None:
        try:
            publish_result.set_result(
                rwkv_scheduler._publish_reviewer_backend_state(
                    warmup_key,
                    _rwkv_resident_identity(),
                    expected_generation=0,
                )
            )
        except BaseException as exc:
            publish_result.set_exception(exc)

    def invalidate() -> None:
        try:
            rwkv_scheduler._invalidate_reviewer_backend_state(
                reviewer,
                reason="concurrent mutation",
            )
            invalidation_result.set_result(None)
        except BaseException as exc:
            invalidation_result.set_exception(exc)

    publish_thread = threading.Thread(target=publish)
    invalidate_thread = threading.Thread(target=invalidate)
    publish_thread.start()
    assert publish_write_started.wait(timeout=5)
    invalidate_thread.start()
    try:
        assert not invalidation_result.done()
    finally:
        allow_publish_write.set()
    publish_thread.join(timeout=5)
    invalidate_thread.join(timeout=5)

    assert not publish_thread.is_alive()
    assert not invalidate_thread.is_alive()
    assert publish_result.result(timeout=5) is True
    assert invalidation_result.result(timeout=5) is None
    assert warmup_key not in states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_concurrent_cold_cache_prepare_starts_one_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    restore_started = threading.Event()
    release_restore = threading.Event()
    start = threading.Barrier(3)
    restore_calls = 0
    restore_calls_lock = threading.Lock()

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        nonlocal restore_calls
        with restore_calls_lock:
            restore_calls += 1
        restore_started.set()
        assert release_restore.wait(timeout=5)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )
    results = [Future[bool](), Future[bool]()]

    def prepare(result: Future[bool]) -> None:
        try:
            start.wait(timeout=5)
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    threads = [threading.Thread(target=prepare, args=(result,)) for result in results]
    for thread in threads:
        thread.start()
    start.wait(timeout=5)
    assert restore_started.wait(timeout=5)
    release_restore.set()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert restore_calls == 1
    assert any(result.result(timeout=5) for result in results)


def test_cache_prepare_clears_pending_before_releasing_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    pending_cleared = threading.Event()
    release_finish = threading.Event()
    original_finish = rwkv_scheduler._finish_reviewer_backend_warmup

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        lambda *_args, **_kwargs: identity,
    )

    def finish(warmup_key: tuple[int, int], generation: int) -> None:
        original_finish(warmup_key, generation)
        pending_cleared.set()
        assert release_finish.wait(timeout=5)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_finish_reviewer_backend_warmup",
        finish,
    )

    prepare_result: Future[bool] = Future()

    def prepare() -> None:
        prepare_result.set_result(
            rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
        )

    prepare_thread = threading.Thread(target=prepare)
    prepare_thread.start()
    assert pending_cleared.wait(timeout=5)
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations

    answer_completed = threading.Event()

    def answer() -> None:
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        answer_completed.set()

    answer_thread = threading.Thread(target=answer)
    answer_thread.start()
    try:
        assert not answer_completed.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
    finally:
        release_finish.set()
        prepare_thread.join(timeout=5)
        answer_thread.join(timeout=5)

    assert prepare_result.result(timeout=5) is True
    assert answer_completed.is_set()
    assert runtime.reviewed == [(1, 3)]


def test_force_rebuild_invalidates_an_in_flight_warmup() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    identity = _rwkv_resident_identity()
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = identity
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 4
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 4

    assert (
        rwkv_scheduler._warm_up_reviewer_backend(
            reviewer,
            force_rebuild=True,
        )
        is False
    )

    with rwkv_scheduler._reviewer_backend_state_lock:
        assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
        assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 5
        assert (
            rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] == 4
        )
    assert (
        rwkv_scheduler._publish_reviewer_backend_state(
            warmup_key,
            identity,
            expected_generation=4,
        )
        is False
    )


def test_published_state_is_not_ready_until_execution_pending_finishes() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    identity = _rwkv_resident_identity()
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = identity
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 3
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 3

    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer) is False
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is None

    rwkv_scheduler._finish_reviewer_backend_warmup(warmup_key, 3)

    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer) is True
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(reviewer) is identity


def test_profile_open_reset_preserves_in_flight_warmup_tombstone() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._rwkv_startup_prompt_shown = True
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] = 7
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 7

    rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()

    with rwkv_scheduler._reviewer_backend_state_lock:
        assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 8
        assert (
            warmup_key
            not in rwkv_scheduler._reviewer_backend_warmup_pending_generations
        )
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] = 8
    rwkv_scheduler._finish_reviewer_backend_warmup(warmup_key, 7)
    with rwkv_scheduler._reviewer_backend_state_lock:
        assert (
            rwkv_scheduler._reviewer_backend_warmup_pending_generations[warmup_key] == 8
        )
    assert rwkv_scheduler._rwkv_startup_prompt_shown is False


def test_cache_prepare_uses_the_backend_captured_at_begin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    replacement_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(original_backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    captured_backends: list[object] = []

    def restore(
        _reviewer: object,
        *,
        backend: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        captured_backends.append(backend)
        set_reviewer_backend(replacement_backend)
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert captured_backends == [original_backend]
    assert rwkv_scheduler._reviewer_backend is replacement_backend
    assert rwkv_scheduler._reviewer_backend_warmup_states == {}


def test_profile_warmups_serialize_backend_runtime_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    old_reviewer = _rwkv_reviewer()
    new_reviewer = _rwkv_reviewer()
    old_reviewer.mw.col.db = SimpleNamespace()
    new_reviewer.mw.col.db = SimpleNamespace()
    old_restore_started = threading.Event()
    release_old_restore = threading.Event()
    new_prepare_started = threading.Event()
    restore_order: list[str] = []
    runtime_profile: list[str] = []

    def restore(
        reviewer: object,
        *,
        backend: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        assert backend is rwkv_scheduler._reviewer_backend
        profile = "old" if reviewer is old_reviewer else "new"
        if profile == "old":
            old_restore_started.set()
            assert release_old_restore.wait(timeout=5)
        restore_order.append(profile)
        runtime_profile[:] = [profile]
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )
    old_result: Future[bool] = Future()
    new_result: Future[bool] = Future()

    def prepare(reviewer: object, result: Future[bool]) -> None:
        try:
            if reviewer is new_reviewer:
                new_prepare_started.set()
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    old_thread = threading.Thread(
        target=prepare,
        args=(old_reviewer, old_result),
    )
    new_thread = threading.Thread(
        target=prepare,
        args=(new_reviewer, new_result),
    )
    old_thread.start()
    assert old_restore_started.wait(timeout=5)
    rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()
    new_thread.start()
    restore_order_before_release: list[str] = []
    try:
        assert new_prepare_started.wait(timeout=5)
        assert not new_result.done()
        restore_order_before_release = list(restore_order)
    finally:
        release_old_restore.set()
    old_thread.join(timeout=5)
    new_thread.join(timeout=5)

    assert restore_order_before_release == []
    assert not old_thread.is_alive()
    assert not new_thread.is_alive()
    assert old_result.result(timeout=5) is False
    assert new_result.result(timeout=5) is True
    assert restore_order == ["old", "new"]
    assert runtime_profile == ["new"]


def test_queued_cache_prepare_claims_generation_after_profile_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    prepare_started = threading.Event()
    restore_calls: list[object] = []

    def restore(*args: object, **kwargs: object) -> object:
        restore_calls.append((args, kwargs))
        return _rwkv_resident_identity()

    monkeypatch.setattr(rwkv_scheduler, "_restore_reviewer_backend_cache", restore)
    result: Future[bool] = Future()

    def prepare() -> None:
        try:
            prepare_started.set()
            result.set_result(
                rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer)
            )
        except BaseException as exc:
            result.set_exception(exc)

    rwkv_scheduler._reviewer_backend_execution_lock.acquire()
    thread = threading.Thread(target=prepare)
    queued = False
    try:
        thread.start()
        queued = prepare_started.wait(timeout=5)
        assert not result.done()
        assert not rwkv_scheduler._reviewer_backend_warmup_pending(reviewer)
        rwkv_scheduler._invalidate_reviewer_backend_runtime_state_for_profile_open()
    finally:
        rwkv_scheduler._reviewer_backend_execution_lock.release()
    thread.join(timeout=5)

    assert queued
    assert not thread.is_alive()
    assert result.result(timeout=5) is True
    assert len(restore_calls) == 1


def test_rwkv_memorised_cancel_checkpoint_resumes_without_repredicting_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt import rwkv_srs_benchmark

    reviews = [
        replace(
            _rwkv_review_input(card_id=1, note_id=101),
            is_query=False,
            ease=3,
            duration_millis=1000,
            day_offset=10,
        ),
        replace(
            _rwkv_review_input(card_id=2, note_id=102),
            is_query=False,
            ease=3,
            duration_millis=1000,
            day_offset=11,
        ),
    ]
    history = rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=[1000, 2000],
        previous_review_id_by_card={1: 1000, 2: 2000},
        previous_interval_days_by_card={1: 4, 2: 4},
        review_count_by_card={1: 1, 2: 1},
        last_review_id=2000,
        review_count=2,
    )
    jobs: list[rwkv_scheduler.RwkvMemorisedHistoryJob] = []

    class Runtime:
        instances: list[Runtime] = []

        def __init__(self, **_kwargs: object) -> None:
            self.warmup_sizes: list[int] = []
            self.prediction_sizes: list[int] = []
            self.instances.append(self)

        def warm_up_reviews_in_place(self, inputs: Sequence[RwkvReviewInput]) -> None:
            self.warmup_sizes.append(len(inputs))

        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            self.prediction_sizes.append(len(inputs))
            if len(self.instances) == 1:
                jobs[0].cancel_event.set()
            return [0.8] * len(inputs)

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda _reviewer: history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=11, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_current_embedded_rwkv_model_path",
        lambda: Path("model.bin"),
    )
    monkeypatch.setattr(rwkv_scheduler, "_deck_config_for_deck_id", lambda *_args: None)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )

    cancelled = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
    )
    jobs.append(cancelled)
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), cancelled)

    checkpoint = cancelled.result
    assert checkpoint is not None
    assert not checkpoint.complete
    assert checkpoint.completed_through_day == 10
    assert cancelled.phase == "cancelled"

    resumed = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=frozenset((1, 2)),
        checkpoint=checkpoint,
    )
    jobs.append(resumed)
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), resumed)

    assert resumed.result is not None
    assert resumed.result.complete
    assert resumed.result.completed_through_day == 11
    assert Runtime.instances[1].warmup_sizes == [1, 1]
    assert Runtime.instances[1].prediction_sizes == [2]


@pytest.fixture
def memorised_replay(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    from aqt import rwkv_srs_benchmark

    history = _rwkv_checkpoint_test_history(4)
    history = replace(
        history,
        reviews=[
            replace(review, day_offset=10 + index)
            for index, review in enumerate(history.reviews)
        ],
    )
    state = SimpleNamespace(
        runtime_refs=[],
        warmups=[],
        prediction_sizes=[],
        on_prediction=lambda: None,
        waiting=threading.Event(),
        threads=[],
    )

    class Runtime:
        def __init__(self, **_kwargs: object) -> None:
            self.reviewed: dict[int, int] = {}
            self.warmup_sizes: list[int] = []
            state.runtime_refs.append(weakref.ref(self))
            state.warmups.append(self.warmup_sizes)

        def warm_up_reviews_in_place(self, inputs: Sequence[RwkvReviewInput]) -> None:
            self.warmup_sizes.append(len(inputs))
            for review in inputs:
                card_id = review.identity.card_id
                self.reviewed[card_id] = self.reviewed.get(card_id, 0) + (
                    review.ease or 0
                )

        def predict_retrievability_many_from_warm_up(
            self, inputs: Sequence[RwkvReviewInput]
        ) -> list[float]:
            state.prediction_sizes.append(len(inputs))
            state.on_prediction()
            return [
                0.5
                + 0.01 * self.reviewed[review.identity.card_id]
                - 0.02 * (review.current_elapsed_days or 0)
                for review in inputs
            ]

    monkeypatch.setattr(rwkv_srs_benchmark, "_RustRwkvRuntime", Runtime)
    monkeypatch.setattr(
        rwkv_scheduler, "_historical_rwkv_review_inputs", lambda _reviewer: history
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda _reviewer: SimpleNamespace(days_elapsed=13, next_day_at=1_000_000),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_current_embedded_rwkv_model_path", lambda: Path("model.bin")
    )
    monkeypatch.setattr(rwkv_scheduler, "_deck_config_for_deck_id", lambda *_args: None)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_memorised_history_identity",
        lambda *_args, **_kwargs: "identity",
    )
    monkeypatch.setattr(rwkv_scheduler, "_release_rwkv_free_memory", lambda: None)

    condition = rwkv_scheduler._rwkv_heavy_replay_condition
    original_wait = condition.wait

    def wait(timeout: float | None = None) -> bool:
        state.waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(condition, "wait", wait)
    original_thread = threading.Thread

    def thread(**kwargs: Any) -> threading.Thread:
        worker = original_thread(**kwargs)
        state.threads.append(worker)
        return worker

    monkeypatch.setattr(rwkv_scheduler.threading, "Thread", thread)
    baseline = rwkv_scheduler.RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(), display_card_ids=frozenset((1, 2))
    )
    rwkv_scheduler._compute_rwkv_memorised_history(SimpleNamespace(), baseline)
    assert baseline.result is not None
    state.expected = baseline.result
    state.expected_retrievability = baseline.retrievability_by_day
    state.expected_note_retrievability = baseline.note_retrievability_by_day
    state.runtime_refs.clear()
    state.warmups.clear()
    state.prediction_sizes.clear()
    try:
        yield state
    finally:
        rwkv_scheduler.cancel_rwkv_memorised_history()
        for worker in state.threads:
            worker.join(5)
            assert not worker.is_alive()


def test_rwkv_memorised_job_waits_for_active_heavy_replay(
    memorised_replay: SimpleNamespace,
) -> None:
    state = memorised_replay
    try:
        with rwkv_scheduler._rwkv_exclusive_replay():
            rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
            assert state.waiting.wait(5)
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            assert progress["phase"] == "waiting"
            assert progress["done"] is False
            assert rwkv_scheduler.rwkv_memorised_history_checkpoint() is None
            assert state.runtime_refs == []
    finally:
        state.threads[0].join(5)
    assert not state.threads[0].is_alive()
    assert rwkv_scheduler.rwkv_memorised_history_result() == state.expected
    assert rwkv_scheduler.rwkv_memorised_history_progress()["phase"] == "complete"


@pytest.mark.parametrize("preempt_after_days", [(1,), (2,), (1, 2)])
def test_rwkv_memorised_job_preemption_resumes_exact_card_values(
    memorised_replay: SimpleNamespace, preempt_after_days: tuple[int, ...]
) -> None:
    state = memorised_replay
    replay = ExitStack()

    def preempt() -> None:
        if len(state.prediction_sizes) in preempt_after_days:
            replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())

    state.on_prediction = preempt
    rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
    try:
        for days in preempt_after_days:
            assert state.waiting.wait(5)
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            checkpoint = rwkv_scheduler.rwkv_memorised_history_checkpoint()
            assert checkpoint is not None
            assert not checkpoint.complete
            assert checkpoint.completed_through_day == 9 + days
            assert progress["phase"] == "waiting"
            assert progress["done"] is False
            assert progress["completedThroughDay"] == 9 + days
            assert progress["cardCountByDay"] == [1] + [2] * (days - 1)
            assert progress["retrievabilityByDay"] == pytest.approx(
                state.expected_retrievability[:days], abs=2 / 65_535
            )
            assert progress["noteRetrievabilityByDay"] == pytest.approx(
                state.expected_note_retrievability[:days], abs=2 / 65_535
            )
            assert all(ref() is None for ref in state.runtime_refs)
            assert rwkv_scheduler.rwkv_memorised_history_result() is None
            for card in checkpoint.cards:
                expected = next(
                    c for c in state.expected.cards if c.card_id == card.card_id
                )
                assert card.values == expected.values[: len(card.values)]
            with rwkv_scheduler._rwkv_heavy_replay_condition:
                state.waiting.clear()
                replay.close()
    finally:
        replay.close()
        state.threads[0].join(5)
    assert not state.threads[0].is_alive()
    assert rwkv_scheduler.rwkv_memorised_history_result() == state.expected
    assert state.prediction_sizes == [1, 2, 2, 2]
    assert len(state.runtime_refs) == 1 + len(preempt_after_days)
    for index, days in enumerate(preempt_after_days, start=1):
        assert state.warmups[index][0] == days


@pytest.mark.parametrize("completed_days", [0, 2])
def test_rwkv_memorised_job_cancelled_while_waiting(
    memorised_replay: SimpleNamespace, completed_days: int
) -> None:
    state = memorised_replay
    with ExitStack() as replay:
        if completed_days == 0:
            replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())
        else:

            def preempt() -> None:
                if len(state.prediction_sizes) == completed_days:
                    replay.enter_context(rwkv_scheduler._rwkv_exclusive_replay())

            state.on_prediction = preempt
        rwkv_scheduler.start_rwkv_memorised_history(SimpleNamespace(), [1, 2])
        try:
            assert state.waiting.wait(5)
            rwkv_scheduler.cancel_rwkv_memorised_history()
            state.threads[0].join(5)
            assert not state.threads[0].is_alive()
            assert rwkv_scheduler._rwkv_heavy_replay_active()
            progress = rwkv_scheduler.rwkv_memorised_history_progress()
            assert progress["phase"] == "cancelled"
            assert progress["done"] is True
            result = rwkv_scheduler.rwkv_memorised_history_result()
            assert result == rwkv_scheduler.rwkv_memorised_history_checkpoint()
            if completed_days:
                assert result is not None
                assert not result.complete
                assert result.completed_through_day == 9 + completed_days
            else:
                assert result is None
            assert all(ref() is None for ref in state.runtime_refs)
        finally:
            rwkv_scheduler.cancel_rwkv_memorised_history()
    state.threads[0].join(5)


def test_rwkv_exclusive_replay_memorised_priority_unwinds_on_exception() -> None:
    assert not rwkv_scheduler._rwkv_heavy_replay_active()
    with rwkv_scheduler._rwkv_exclusive_replay():
        with pytest.raises(ValueError, match="failed replay"):
            with rwkv_scheduler._rwkv_exclusive_replay():
                assert rwkv_scheduler._rwkv_active_heavy_replays == 2
                raise ValueError("failed replay")
        assert rwkv_scheduler._rwkv_active_heavy_replays == 1
    assert not rwkv_scheduler._rwkv_heavy_replay_active()


def test_rwkv_memorised_completed_cache_reuses_days_before_new_review() -> None:
    reviews = [
        replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10),
        replace(_rwkv_review_input(card_id=2, note_id=102), day_offset=11),
    ]
    cached_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000],
        reviews=reviews[:1],
    )
    current_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000, 2000],
        reviews=reviews,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=cached_identity,
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=11,
        total=3,
        reviews=reviews,
        review_ids=[1000, 2000],
    )

    assert checkpoint is not None
    assert checkpoint.identity == current_identity
    assert checkpoint.completed_through_day == 10
    assert checkpoint.last_day == 11
    assert checkpoint.total == 3
    assert not checkpoint.complete
    assert checkpoint.cards == (
        replace(completed.cards[0], values=(50_000).to_bytes(2, "little")),
    )


def test_rwkv_memorised_completed_cache_rejects_changed_prefix_content() -> None:
    cached_review = replace(
        _rwkv_review_input(card_id=1, note_id=101),
        is_query=False,
        ease=3,
        day_offset=10,
    )
    changed_review = replace(cached_review, ease=1)
    appended_review = replace(
        _rwkv_review_input(card_id=2, note_id=102),
        is_query=False,
        ease=3,
        day_offset=11,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=_rwkv_memorised_test_identity(
            day_offset=11,
            review_ids=[1000],
            reviews=[cached_review],
        ),
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    reviews = [changed_review, appended_review]
    current_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000, 2000],
        reviews=reviews,
    )

    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=11,
        total=3,
        reviews=reviews,
        review_ids=[1000, 2000],
    )

    assert checkpoint is None


def test_rwkv_memorised_completed_cache_appends_new_scheduler_day() -> None:
    reviews = [replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10)]
    cached_identity = _rwkv_memorised_test_identity(
        day_offset=11,
        review_ids=[1000],
        reviews=reviews,
    )
    current_identity = _rwkv_memorised_test_identity(
        day_offset=12,
        review_ids=[1000],
        reviews=reviews,
    )
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=cached_identity,
        first_day=10,
        last_day=11,
        cards=(
            rwkv_scheduler.RwkvMemorisedCardSeries(
                card_id=1,
                note_id=101,
                start_day=10,
                values=(50_000).to_bytes(2, "little") + (40_000).to_bytes(2, "little"),
            ),
        ),
        completed_through_day=11,
        total=2,
        complete=True,
    )
    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=current_identity,
        first_day=10,
        last_day=12,
        total=3,
        reviews=reviews,
        review_ids=[1000],
    )

    assert checkpoint is not None
    assert checkpoint.completed_through_day == 11
    assert checkpoint.last_day == 12
    assert checkpoint.cards == completed.cards


def test_rwkv_memorised_completed_cache_rejects_model_change() -> None:
    reviews = [replace(_rwkv_review_input(card_id=1, note_id=101), day_offset=10)]
    completed = rwkv_scheduler.RwkvMemorisedHistoryResult(
        identity=_rwkv_memorised_test_identity(
            day_offset=11,
            review_ids=[1000],
            reviews=reviews,
            model="old",
        ),
        first_day=10,
        last_day=11,
        cards=(),
        completed_through_day=11,
        complete=True,
    )

    checkpoint = rwkv_scheduler._rwkv_memorised_completed_prefix_checkpoint(
        completed,
        identity=_rwkv_memorised_test_identity(
            day_offset=12,
            review_ids=[1000],
            reviews=reviews,
            model="new",
        ),
        first_day=10,
        last_day=12,
        total=3,
        reviews=reviews,
        review_ids=[1000],
    )

    assert checkpoint is None


def test_rust_rwkv_warm_up_in_place_skips_snapshot_serialization() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        calls: list[tuple[list[tuple[object, ...]], bool]] = []

        def warm_up_reviews(
            self,
            rows: list[tuple[object, ...]],
            record_predictions: bool,
        ) -> list[object]:
            self.calls.append((rows, record_predictions))
            return []

    runtime = object.__new__(_RustRwkvRuntime)
    runtime._process = Process()
    runtime._process_lock = threading.RLock()

    runtime.warm_up_reviews_in_place([_rwkv_review_input(card_id=1, note_id=101)])

    assert len(runtime._process.calls) == 1
    assert runtime._process.calls[0][1] is False


def test_rwkv_queue_refresh_on_exit_uses_nested_config() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_on_exit": True,
                    }
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))

    assert rwkv_scheduler.reviewer_queue_order_refresh_on_exit_enabled(reviewer)
    assert rwkv_scheduler.reviewer_queue_order_exit_refresh_needed(reviewer)


def test_rwkv_queue_exit_refresh_skips_current_queue_scores() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_on_exit": True,
                    }
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    previous_backend = set_reviewer_backend(SimpleNamespace(state_generation=lambda: 7))
    try:
        rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.9}
        rwkv_scheduler._rwkv_review_queue_score_generations[100] = 7

        assert not rwkv_scheduler.reviewer_queue_order_exit_refresh_needed(reviewer)
    finally:
        set_reviewer_backend(previous_backend)


def test_rwkv_queue_refresh_due_uses_direct_refresh_interval() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewRefreshInterval": 2,
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())),
        card=SimpleNamespace(id=1, did=100),
        _answeredIds=[1],
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)

    reviewer._answeredIds.append(2)

    assert rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)


def test_rwkv_queue_refresh_on_exit_uses_direct_config() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewRefreshOnExit": True,
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))

    assert rwkv_scheduler.reviewer_queue_order_refresh_on_exit_enabled(reviewer)


def test_interval_from_recall_curve_interpolates_target() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=6, retrievability=0.80),
            RwkvRecallPoint(elapsed_days=0, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=2, retrievability=0.90),
        ],
        target_retention=0.86,
        max_interval_days=36500,
    )

    assert interval == 4


def test_unrounded_interval_from_recall_curve_keeps_fractional_crossing() -> None:
    interval = unrounded_interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0.25, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=0.5, retrievability=0.85),
        ],
        target_retention=0.90,
        max_interval_days=36500,
    )

    assert interval == pytest.approx(0.375)


def test_interval_from_recall_curve_returns_max_when_target_not_reached() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0, retrievability=0.98),
            RwkvRecallPoint(elapsed_days=7, retrievability=0.93),
        ],
        target_retention=0.90,
        max_interval_days=365,
    )

    assert interval == 365


def test_interval_from_recall_curve_clamps_to_review_day_bounds() -> None:
    immediate_interval = interval_from_recall_curve(
        [RwkvRecallPoint(elapsed_days=0, retrievability=0.80)],
        target_retention=0.90,
        max_interval_days=36500,
    )
    max_interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=1, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=100, retrievability=0.50),
        ],
        target_retention=0.90,
        max_interval_days=5,
    )

    assert immediate_interval == 1
    assert max_interval == 5


def test_interval_from_recall_curve_returns_none_for_nonmonotonic_curve() -> None:
    interval = interval_from_recall_curve(
        [
            RwkvRecallPoint(elapsed_days=0, retrievability=0.95),
            RwkvRecallPoint(elapsed_days=2, retrievability=0.90),
            RwkvRecallPoint(elapsed_days=5, retrievability=0.92),
        ],
        target_retention=0.91,
        max_interval_days=36500,
    )

    assert interval is None


@pytest.mark.parametrize(
    "points",
    [
        [RwkvRecallPoint(elapsed_days=math.inf, retrievability=0.90)],
        [RwkvRecallPoint(elapsed_days=-1, retrievability=0.90)],
        [RwkvRecallPoint(elapsed_days=1, retrievability=1.01)],
        [
            RwkvRecallPoint(elapsed_days=1, retrievability=0.90),
            RwkvRecallPoint(elapsed_days=1, retrievability=0.80),
        ],
    ],
)
def test_interval_from_recall_curve_rejects_invalid_points(
    points: list[RwkvRecallPoint],
) -> None:
    with pytest.raises(ValueError):
        interval_from_recall_curve(
            points,
            target_retention=0.90,
            max_interval_days=36500,
        )


@pytest.mark.parametrize("target_retention", [math.nan, -0.01, 1.01])
def test_interval_from_recall_curve_rejects_invalid_target(
    target_retention: float,
) -> None:
    with pytest.raises(ValueError):
        interval_from_recall_curve(
            [RwkvRecallPoint(elapsed_days=1, retrievability=0.90)],
            target_retention=target_retention,
            max_interval_days=36500,
        )


def test_apply_review_interval_overrides_changes_only_answer_review_states() -> None:
    states = SchedulingStates()
    states.current.CopyFrom(_normal_review_state(interval=9, fuzz_delta=7))
    states.again.CopyFrom(_normal_review_state(interval=1, fuzz_delta=1))
    states.hard.CopyFrom(_normal_review_state(interval=2, fuzz_delta=2))
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    states.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=4))

    updated = apply_review_interval_overrides(
        states,
        RwkvIntervalOverride(again=10, hard=20, good=30, easy=40),
        RwkvIntervalOverride(again=11, hard=22, good=33, easy=44),
    )

    assert updated.current.normal.review.scheduled_days == 9
    assert updated.current.normal.review.fuzz_delta_days == 7
    assert updated.again.normal.review.scheduled_days == 10
    assert updated.hard.normal.review.scheduled_days == 20
    assert updated.good.normal.review.scheduled_days == 30
    assert updated.easy.normal.review.scheduled_days == 40
    assert updated.again.normal.review.fuzz_delta_days == 0
    assert updated.hard.normal.review.fuzz_delta_days == 0
    assert updated.good.normal.review.fuzz_delta_days == 0
    assert updated.easy.normal.review.fuzz_delta_days == 0
    assert updated.again.normal.review.memory_state.stability == pytest.approx(11)
    assert updated.hard.normal.review.memory_state.stability == pytest.approx(22)
    assert updated.good.normal.review.memory_state.stability == pytest.approx(33)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(44)
    assert not updated.good.normal.review.memory_state.HasField("stability_internal")
    assert updated.good.normal.review.memory_state.difficulty == pytest.approx(5.0)

    assert states.again.normal.review.scheduled_days == 1
    assert states.hard.normal.review.scheduled_days == 2
    assert states.good.normal.review.scheduled_days == 3
    assert states.easy.normal.review.scheduled_days == 4


def test_apply_review_interval_overrides_skips_non_review_states() -> None:
    states = SchedulingStates()
    states.again.CopyFrom(_learning_state())
    states.hard.CopyFrom(_relearning_state())
    states.good.CopyFrom(_filtered_preview_state())
    states.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=4))

    updated = apply_review_interval_overrides(
        states,
        RwkvIntervalOverride(again=10, hard=20, good=30, easy=40),
        RwkvIntervalOverride(again=11, hard=22, good=33, easy=44),
    )

    assert updated.again.normal.learning.scheduled_secs == 60
    assert updated.hard.normal.relearning.review.scheduled_days == 20
    assert updated.hard.normal.relearning.review.fuzz_delta_days == 0
    assert (
        updated.hard.normal.relearning.review.memory_state.stability
        == pytest.approx(22)
    )
    assert updated.hard.normal.relearning.learning.scheduled_secs == 120
    assert updated.good.filtered.preview.scheduled_secs == 180
    assert updated.easy.normal.review.scheduled_days == 40
    assert updated.easy.normal.review.fuzz_delta_days == 0
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(44)


def test_apply_review_interval_overrides_rejects_invalid_interval() -> None:
    with pytest.raises(ValueError):
        apply_review_interval_overrides(
            SchedulingStates(),
            RwkvIntervalOverride(good=0),
        )


def test_rwkv_curve_scheduling_states_passes_fractional_intervals_to_backend() -> None:
    rebuilt = SchedulingStates()
    rebuilt.again.CopyFrom(_learning_state())
    rebuilt.hard.CopyFrom(_learning_state())
    rebuilt.again.normal.learning.scheduled_secs = 900
    rebuilt.hard.normal.learning.scheduled_secs = 18_000
    rebuilt.good.CopyFrom(_normal_review_state(interval=2, fuzz_delta=0))
    rebuilt.easy.CopyFrom(_normal_review_state(interval=4, fuzz_delta=0))

    class Backend:
        request: scheduler_pb2.SchedulingStatesWithIntervalsRequest | None = None

        def scheduling_states_with_intervals(
            self,
            request: scheduler_pb2.SchedulingStatesWithIntervalsRequest,
        ) -> SchedulingStates:
            self.request = request
            return rebuilt

    backend = Backend()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    card = SimpleNamespace(id=123)

    updated = rwkv_curve_scheduling_states(
        reviewer,
        card,
        SchedulingStates(),
        RwkvIntervalOverride(again=0.125, hard=0.5, good=2.25, easy=4.75),
        RwkvIntervalOverride(again=0.2, hard=0.4, good=2.2, easy=4.4),
    )

    assert backend.request is not None
    assert backend.request.card_id == 123
    assert backend.request.again == pytest.approx(0.125)
    assert backend.request.hard == pytest.approx(0.5)
    assert backend.request.good == pytest.approx(2.25)
    assert backend.request.easy == pytest.approx(4.75)
    assert updated.again.normal.learning.scheduled_secs == 900
    assert updated.hard.normal.learning.scheduled_secs == 18_000
    assert updated.good.normal.review.scheduled_days == 2
    assert updated.easy.normal.review.scheduled_days == 4
    assert updated.good.normal.review.memory_state.stability == pytest.approx(2.2)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(4.4)


def test_reviewer_rwkv_prediction_uses_reviews_of_other_cards() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    before = update_reviewer_scheduling_states(states, reviewer, card_b)
    record_reviewer_answer(reviewer, card_a, ease=3)
    after = update_reviewer_scheduling_states(states, reviewer, card_b)

    assert before.good.normal.review.scheduled_days == 5
    assert after.good.normal.review.scheduled_days == 6
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.55)
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card_b,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.55)
    assert diagnostics.retrievability_source == "RWKV"
    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card_b,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "55%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:4d Hard:5d Good:7d Easy:10d",
        ),
        NEXT_S90_UNAVAILABLE_ROWS[1],
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.reviewed == [(1, 3)]
    assert runtime.queries == [
        (2, None, None),
        (2, 1, ("deck", 100, 1)),
    ]
    assert runtime.query_inputs[0].is_query is True
    assert runtime.query_inputs[0].ease is None
    assert runtime.query_inputs[0].duration_millis is None
    assert runtime.query_inputs[0].identity.preset_id == 1000
    assert runtime.query_inputs[0].day_offset == 42
    assert runtime.query_inputs[0].current_normal_state_kind == "review"
    assert runtime.query_inputs[0].current_elapsed_days is None
    assert runtime.answered_inputs[0].is_query is False
    assert runtime.answered_inputs[0].ease == 3
    assert runtime.answered_inputs[0].duration_millis == 1234
    assert runtime.answered_inputs[0].reps == 5
    assert runtime.answered_inputs[0].lapses == 1
    assert states.good.normal.review.scheduled_days == 3


def test_reviewer_rwkv_prediction_overrides_all_grade_intervals_and_s90() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=4,
                    good=9,
                    easy=18,
                ),
                s90_overrides=RwkvIntervalOverride(
                    again=2,
                    hard=5,
                    good=10,
                    easy=20,
                ),
            )

    set_reviewer_backend(Backend())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.again.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    states.hard.CopyFrom(_normal_review_state(interval=6, fuzz_delta=6))
    states.good.CopyFrom(_normal_review_state(interval=12, fuzz_delta=12))
    states.easy.CopyFrom(_normal_review_state(interval=24, fuzz_delta=24))
    states.again.normal.review.memory_state.stability = 30
    states.hard.normal.review.memory_state.stability = 60
    states.good.normal.review.memory_state.stability = 120
    states.easy.normal.review.memory_state.stability = 240

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated is not states
    assert updated.again.normal.review.scheduled_days == 1
    assert updated.hard.normal.review.scheduled_days == 4
    assert updated.good.normal.review.scheduled_days == 9
    assert updated.easy.normal.review.scheduled_days == 18
    assert updated.again.normal.review.memory_state.stability == pytest.approx(2)
    assert updated.hard.normal.review.memory_state.stability == pytest.approx(5)
    assert updated.good.normal.review.memory_state.stability == pytest.approx(10)
    assert updated.easy.normal.review.memory_state.stability == pytest.approx(20)
    assert states.again.normal.review.scheduled_days == 3
    assert states.hard.normal.review.scheduled_days == 6
    assert states.good.normal.review.scheduled_days == 12
    assert states.easy.normal.review.scheduled_days == 24
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"


def test_live_scheduling_skips_prediction_while_backend_execution_is_busy() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls = 0

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls += 1
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(good=30),
            )

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    thread = threading.Thread(target=hold_execution_lock)
    thread.start()
    try:
        assert lock_acquired.wait(timeout=5)
        updated = update_reviewer_scheduling_states(states, reviewer, card)
    finally:
        release_lock.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert updated is states
    assert backend.calls == 0
    assert states.good.normal.review.scheduled_days == 3


def test_live_scheduling_discards_prediction_after_backend_replacement() -> None:
    class Replacement:
        pass

    replacement = Replacement()

    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            set_reviewer_backend(cast(Any, replacement))
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(good=30),
            )

    set_reviewer_backend(cast(Any, Backend()))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated is states
    assert states.good.normal.review.scheduled_days == 3
    assert rwkv_scheduler._reviewer_backend is replacement


@pytest.mark.parametrize(
    "enforce_grade_order",
    [True, False],
)
def test_reviewer_rwkv_grade_order_setting_is_passed_to_the_curve_computation(
    enforce_grade_order: bool,
) -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=17,
                    hard=245,
                    good=2,
                    easy=1_035,
                ),
                s90_overrides=RwkvIntervalOverride(
                    again=14,
                    hard=60,
                    good=3,
                    easy=90,
                ),
            )

    set_reviewer_backend(Backend())
    reviewer = _rwkv_reviewer(
        rwkv_review_enforce_grade_order=enforce_grade_order,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    identity = rwkv_review_identity(reviewer, card)
    assert identity is not None
    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=None,
    )
    states = SchedulingStates()
    for rating in ("again", "hard", "good", "easy"):
        getattr(states, rating).CopyFrom(_normal_review_state(interval=1, fuzz_delta=0))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert review_input.enforce_grade_order is enforce_grade_order
    assert tuple(
        getattr(updated, rating).normal.review.scheduled_days
        for rating in ("again", "hard", "good", "easy")
    ) == (17, 245, 2, 1_035)
    assert tuple(
        round(getattr(updated, rating).normal.review.memory_state.stability)
        for rating in ("again", "hard", "good", "easy")
    ) == (14, 60, 3, 90)


def test_rwkv_review_input_uses_preset_desired_retention_for_all_grade_targets() -> (
    None
):
    reviewer = _rwkv_reviewer(preset_desired_retention=0.86)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.86, 0.86, 0.86, 0.86))


def test_rwkv_review_input_falls_back_to_deck_desired_retention() -> None:
    reviewer = _rwkv_reviewer(
        resolved_preset_id=None,
        deck_desired_retention=0.82,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.82, 0.82, 0.82, 0.82))


def test_rwkv_review_input_uses_dynamic_desired_retention_per_grade() -> None:
    reviewer = _rwkv_reviewer(preset_desired_retention=0.86)
    reviewer._v3.states.dynamic_desired_retention_enabled = True
    reviewer._v3.states.dynamic_desired_retentions.extend([0.81, 0.82, 0.83, 0.84])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.81, 0.82, 0.83, 0.84))


@pytest.mark.parametrize("native_dynamic_dr", [False, True])
def test_rwkv_curve_uses_addon_grade_targets_with_card_level_retention(
    monkeypatch: pytest.MonkeyPatch, native_dynamic_dr: bool
) -> None:
    reviewer = _rwkv_reviewer(preset_desired_retention=0.75)
    reviewer._desired_retention_override = 0.6
    if native_dynamic_dr:
        reviewer._v3.states.dynamic_desired_retention_enabled = True
        reviewer._v3.states.dynamic_desired_retentions.extend([0.61, 0.65, 0.70, 0.72])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    calls: list[float] = []

    def resolve(*, current_desired_retention: float) -> dict[str, float]:
        calls.append(current_desired_retention)
        return {"easy": 0.8}

    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_api_function",
        lambda name: resolve if name == "review_grade_retentions" else None,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert calls == [0.6]
    expected = (0.61, 0.65, 0.70, 0.8) if native_dynamic_dr else (0.6, 0.6, 0.6, 0.8)
    assert review_input.target_retentions == pytest.approx(expected)


def test_rwkv_instant_does_not_use_answer_grade_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
        preset_desired_retention=0.75,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_api_function",
        lambda name: pytest.fail(f"unexpected grade lookup: {name}"),
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.target_retentions == pytest.approx((0.75, 0.75, 0.75, 0.75))


def test_rwkv_curve_exposes_grade_targets_only_after_a_prediction_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        input: RwkvReviewInput | None = None

        def predict_review_curve(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            self.input = rwkv_review_input(
                reviewer=reviewer, card=card, identity=identity, ease=None
            )
            return RwkvReviewPrediction(
                interval_overrides=RwkvIntervalOverride(
                    again=1, hard=4, good=9, easy=18
                )
            )

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(preset_desired_retention=0.75)
    reviewer._desired_retention_override = 0.6
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_api_function",
        lambda name: (
            (lambda *, current_desired_retention: {"easy": 0.8})
            if name == "review_grade_retentions"
            else None
        ),
    )
    states = SchedulingStates()
    for grade in ("again", "hard", "good", "easy"):
        getattr(states, grade).CopyFrom(_normal_review_state(interval=3, fuzz_delta=0))

    assert (
        rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) is None
    )
    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert backend.input is not None
    assert backend.input.target_retentions == pytest.approx((0.6, 0.6, 0.6, 0.8))
    assert updated.easy.normal.review.scheduled_days == 18
    assert rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) == {
        "easy": 0.8
    }
    reviewer._review_card_generation = 2
    assert (
        rwkv_scheduler.current_reviewer_curve_grade_retentions(reviewer, card) is None
    )


def test_rwkv_review_input_encodes_filtered_state_like_training_data() -> None:
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.filtered.preview.scheduled_secs = 60
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=3,
    )

    assert review_input.current_state_kind == "filtered"
    assert review_input.card_type == int(rwkv_scheduler.RwkvReviewState.FILTERED)


@pytest.mark.parametrize(
    ("review_kind", "expected_state"),
    [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6)],
)
def test_historical_review_kind_maps_to_training_dataset_state(
    review_kind: int,
    expected_state: int,
) -> None:
    assert rwkv_scheduler._historical_review_state(review_kind) == expected_state


def test_historical_learning_start_resets_and_review_only_history_is_retained() -> None:
    rows = [
        (1_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (2_000, 1, 10, 100, 3, 100, 1, 2, 2500),
        (3_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (5_000, 1, 10, 100, 3, 100, 1, 3, 2500),
        (6_000, 2, 20, 100, 3, 100, 1, 3, 2500),
    ]

    retained = rwkv_scheduler._benchmark_retained_historical_review_rows(rows)

    assert [(row[0], state) for row, state in retained] == [
        (3_000, 0),
        (4_000, 1),
        (5_000, 2),
        (6_000, 2),
    ]


def test_explicit_benchmark_cutoffs_keep_learning_rows_append_only() -> None:
    rows = [
        (1_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (2_000, 1, 10, 100, 3, 100, 1, 2, 2500),
        (3_000, 1, 10, 100, 3, 100, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 100, 0, 1, 2500),
    ]

    retained = rwkv_scheduler._benchmark_retained_historical_review_rows(
        rows,
        preserved_learning_start_cutoffs={1: 2_000},
    )
    rebuilt = rwkv_scheduler._benchmark_retained_historical_review_rows(rows)

    assert [(row[0], state) for row, state in retained] == [
        (1_000, 0),
        (2_000, 2),
        (3_000, 1),
        (4_000, 1),
    ]
    assert [(row[0], state) for row, state in rebuilt] == [
        (3_000, 0),
        (4_000, 1),
    ]


@pytest.mark.parametrize(
    ("previous_kind", "previous_ease", "expected_state"),
    [
        (1, 1, RwkvReviewState.RELEARNING),
        (1, 3, RwkvReviewState.FILTERED),
        (2, 1, RwkvReviewState.RELEARNING),
        (2, 2, RwkvReviewState.RELEARNING),
        (2, 3, RwkvReviewState.FILTERED),
        (2, 4, RwkvReviewState.FILTERED),
        (0, 3, RwkvReviewState.FILTERED),
        (3, 3, RwkvReviewState.REVIEW),
    ],
)
def test_live_same_day_review_uses_scheduler_valid_synthetic_state(
    previous_kind: int,
    previous_ease: int,
    expected_state: RwkvReviewState,
) -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (
            previous_id,
            previous_ease,
            previous_kind,
        )
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(expected_state)


def test_live_interday_rwkv_answer_remains_review() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (41 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 1, 1)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(RwkvReviewState.REVIEW)


def test_live_review_after_explicit_filtered_answer_respects_scheduler_state() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 3)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_state = rwkv_scheduler._rwkv_review_state_for_live_context(
        reviewer,
        card,
        base_review_state=int(RwkvReviewState.REVIEW),
        answered_at_millis=(42 * 86_400 + 100) * 1000,
    )

    assert review_state == int(RwkvReviewState.REVIEW)


def test_rwkv_deck_inputs_apply_dynamic_targets_while_preserving_card_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row
    response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse(
        rows=[
            row(
                card_id=1, note_id=11, target_retention=0.9, current_elapsed_seconds=45
            ),
            row(card_id=2, note_id=22, target_retention=0.8),
            row(card_id=3, note_id=33, target_retention=-0.1),
            row(card_id=4, note_id=44, target_retention=0.7),
        ]
    )
    col = SimpleNamespace(_backend=object())
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))

    def resolver(
        *,
        collection: object,
        card_ids: Sequence[int],
        current_desired_retentions: Mapping[int, float],
    ) -> dict[int, object]:
        assert collection is col
        assert card_ids == [1, 2, 3, 4]
        assert current_desired_retentions == pytest.approx(
            {1: 0.9, 2: 0.8, 3: 0.9, 4: 0.7}
        )
        return {
            1: SimpleNamespace(desired_retention=0.923456789),
            2: SimpleNamespace(desired_retention=0.80000001),
            3: SimpleNamespace(desired_retention=1.1),
        }

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batch_cache_key",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_rows_for_deck_review_queue_backend_response",
        lambda *args, **kwargs: response,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: resolver,
    )

    result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=1,
        batch_size_override=512,
        include_new_cards=False,
        use_cache=False,
    )

    assert result is not None
    inputs = dict(result.inputs_by_batch_size[512])
    assert inputs[1].identity.note_id == 11
    assert inputs[1].current_elapsed_seconds == 45
    assert inputs[1].target_retentions == (0.923456789,) * 4
    assert inputs[2].target_retentions == (response.rows[1].target_retention,) * 4
    assert inputs[3].target_retentions == (0.9,) * 4
    assert inputs[4].target_retentions == (response.rows[3].target_retention,) * 4
    assert result.dynamic_desired_retentions_resolved


@pytest.mark.parametrize("cache_limit", [1, 3])
def test_exact_queue_refresh_observes_current_time_targets_and_card_changes(
    monkeypatch: pytest.MonkeyPatch,
    cache_limit: int,
) -> None:
    response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
    response.rows.add(
        card_id=1,
        current_normal_state_kind="new",
        current_elapsed_since_secs=10,
        current_elapsed_seconds=86_395,
        current_elapsed_days=0,
    )
    response.rows.add(card_id=2, note_id=20, current_elapsed_seconds=17)
    response.rows.add(card_id=3)
    backend = SimpleNamespace(
        rwkv_review_input_rows_for_deck_review_queue=lambda **_: response
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    now = 86_405
    targets = {1: 0.9}
    monkeypatch.setattr(
        rwkv_scheduler, "_RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT", cache_limit
    )
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_targets_for_current_retentions",
        lambda *_: targets,
    )

    def refresh() -> dict[int, RwkvReviewInput]:
        result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=1,
            batch_size_override=512,
            include_new_cards=True,
            use_cache=False,
        )
        assert result is not None
        return dict(result.inputs_by_batch_size[512])

    first = refresh()
    assert first[1].current_elapsed_days == 0
    assert first[1].current_elapsed_seconds == 86_395
    assert first[2].current_elapsed_seconds == 17
    assert first[3].current_elapsed_seconds is None

    now += 12
    aged = refresh()
    assert aged[1] == replace(
        first[1], current_elapsed_seconds=86_407, current_elapsed_days=1
    )
    assert aged[2] == first[2]

    targets[1] = 0.85
    response.rows[1].note_id = 21
    response.rows[1].enforce_grade_order = False
    response.rows[1].ClearField("current_elapsed_seconds")
    del response.rows[2]
    response.rows.add(card_id=4)
    edited = refresh()
    assert list(edited) == [1, 2, 4]
    assert edited[1] == replace(aged[1], target_retentions=(0.85,) * 4)
    assert edited[2].identity.note_id == 21
    assert edited[2].current_elapsed_seconds is None
    assert edited[2].enforce_grade_order is False


def test_rwkv_input_batch_applies_dynamic_desired_retention_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DynamicRetentionInfo:
        def __init__(self, desired_retention: float | None) -> None:
            self.desired_retention = desired_retention

    cards = {1: SimpleNamespace(id=1), 2: SimpleNamespace(id=2)}

    class Collection:
        def get_card(self, card_id: int) -> object:
            return cards[card_id]

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    first = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        target_retentions=(0.90, 0.90, 0.90, 0.90),
    )
    second = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        target_retentions=(0.81, 0.82, 0.83, 0.84),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, first), (2, second)]},
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )

    def resolver(
        *,
        collection: object,
        cards: Sequence[object],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, DynamicRetentionInfo]:
        assert collection is col
        assert [card.id for card in cards] == [1, 2]
        assert set(current_desired_retentions) == {1, 2}
        assert current_desired_retentions[1] == pytest.approx(0.90)
        assert current_desired_retentions[2] == pytest.approx(0.83)
        return {
            1: DynamicRetentionInfo(0.50),
            2: DynamicRetentionInfo(0.83),
        }

    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: resolver,
    )

    resolved = rwkv_scheduler._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )

    resolved_inputs = dict(resolved.inputs_by_batch_size[512])
    assert resolved_inputs[1].target_retentions == pytest.approx(
        (0.50, 0.50, 0.50, 0.50)
    )
    assert resolved_inputs[2].target_retentions == pytest.approx(
        (0.81, 0.82, 0.83, 0.84)
    )
    assert resolved.dynamic_desired_retentions_resolved
    assert (
        rwkv_scheduler._resolve_dynamic_desired_retentions_for_input_build(
            reviewer,
            resolved,
        )
        is resolved
    )


def test_rwkv_dynamic_desired_retention_passes_card_ids_without_loading_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Collection:
        def get_card(self, card_id: int) -> object:
            raise AssertionError("card ids are passed to the provider")

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    inputs = [
        (
            1,
            replace(
                _rwkv_review_input(card_id=1, note_id=10), target_retentions=(0.9,) * 4
            ),
        ),
        (
            2,
            replace(
                _rwkv_review_input(card_id=2, note_id=20), target_retentions=(0.8,) * 4
            ),
        ),
    ]

    def info_for_card_ids(
        *,
        collection: object,
        card_ids: Sequence[int],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, SimpleNamespace]:
        assert collection is col
        assert list(card_ids) == [1, 2]
        assert current_desired_retentions == {
            1: pytest.approx(0.9),
            2: pytest.approx(0.8),
        }
        return {1: SimpleNamespace(desired_retention=0.5)}

    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: info_for_card_ids,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: pytest.fail("the card-id API is preferred"),
    )

    assert rwkv_scheduler._dynamic_desired_retention_targets_for_inputs(
        reviewer,
        inputs,
    ) == {1: pytest.approx(0.5)}


@pytest.mark.parametrize("single_mode", ["available", "missing", "error", "invalid"])
def test_rwkv_single_card_dynamic_desired_retention_uses_single_card_api(
    monkeypatch: pytest.MonkeyPatch, single_mode: str
) -> None:
    card = SimpleNamespace(id=1)
    col = SimpleNamespace(get_card=lambda card_id: card)
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10), target_retentions=(0.9,) * 4
    )
    calls: list[str] = []

    def single(**kwargs: object) -> SimpleNamespace:
        calls.append("single")
        assert kwargs == {
            "collection": col,
            "card": card,
            "current_desired_retention": pytest.approx(0.9),
        }
        if single_mode == "error":
            raise ValueError("unavailable")
        return SimpleNamespace(
            desired_retention=None if single_mode == "invalid" else 0.6
        )

    def bulk(**kwargs: object) -> dict[int, SimpleNamespace]:
        calls.append("bulk")
        assert kwargs["collection"] is col
        assert kwargs["card_ids"] == [1]
        assert kwargs["current_desired_retentions"] == {1: pytest.approx(0.9)}
        return {1: SimpleNamespace(desired_retention=0.7)}

    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: bulk,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_api_function",
        lambda name: None if single_mode == "missing" else single,
    )

    resolved = rwkv_scheduler._resolve_dynamic_desired_retentions_for_inputs(
        reviewer, [(1, review_input)]
    )
    expected_target = 0.6 if single_mode == "available" else 0.7
    assert resolved[0][1].target_retentions == pytest.approx((expected_target,) * 4)
    assert (
        calls
        == {
            "available": ["single"],
            "missing": ["bulk"],
            "error": ["single", "bulk"],
            "invalid": ["single", "bulk"],
        }[single_mode]
    )


def test_rwkv_review_input_uses_exact_elapsed_for_review_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.current_elapsed_days == 0
    assert review_input.current_elapsed_seconds == 30


def test_rwkv_review_input_uses_exact_elapsed_for_filtered_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.filtered.rescheduling.original_state.review.elapsed_days = 7
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.card_type == 4
    assert review_input.current_state_kind == "filtered"
    assert review_input.current_normal_state_kind is None
    assert review_input.current_elapsed_days == 0
    assert review_input.current_elapsed_seconds == 30


@pytest.mark.parametrize(
    ("last_review_age", "state_elapsed_secs", "expected_days"),
    [
        # Same-day step: the state's elapsed time is rebuilt from the due time
        # and differs from the real time since the previous answer.
        (30, 600, 0),
        # Day-learning card shown on the next day, just after the rollover: the
        # state holds whole days times 86,400 seconds, the real interval is
        # about an hour.
        (4_000, 86_400, 1),
        # Real interval of 2 days and 5 seconds against 3 whole days.
        (2 * 86_400 + 5, 3 * 86_400, 2),
    ],
)
def test_rwkv_review_input_uses_exact_elapsed_for_learning_cards(
    monkeypatch: pytest.MonkeyPatch,
    last_review_age: int,
    state_elapsed_secs: int,
    expected_days: int,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.learning.elapsed_secs = state_elapsed_secs
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - last_review_age,
    )
    card.type = 1
    card.queue = 3

    for ease in (None, 3):
        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=RwkvReviewIdentity(
                card_id=1, note_id=10, deck_id=100, preset_id=1000
            ),
            ease=ease,
        )

        assert review_input.card_type == int(RwkvReviewState.LEARNING)
        assert review_input.current_state_kind == "normal"
        assert review_input.current_normal_state_kind == "learning"
        assert review_input.current_elapsed_days == expected_days
        assert review_input.current_elapsed_seconds == last_review_age


def test_rwkv_review_input_learning_elapsed_falls_back_to_latest_eligible_review() -> (
    None
):
    now = 42 * 86_400 + 100
    previous_review_time = 40 * 86_400 + 50

    class DB:
        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            return previous_review_time * 1000, 3, 0

    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.learning.elapsed_secs = 5 * 86_400
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.type = 1
    card.queue = 3

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=RwkvReviewIdentity(
                card_id=1, note_id=10, deck_id=100, preset_id=1000
            ),
            ease=None,
        )

    assert review_input.card_type == int(RwkvReviewState.LEARNING)
    assert review_input.current_elapsed_days == 2
    assert review_input.current_elapsed_seconds == 2 * 86_400 + 50


def test_rwkv_review_input_falls_back_to_latest_eligible_review_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    previous_review_time = 41 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()

    class DB:
        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            assert card_id == reset_card_id == 1
            return previous_review_time * 1000, 3, 1

    reviewer.mw.col.db = DB()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.card_type == 2
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 86_400


def test_rwkv_review_input_uses_card_creation_elapsed_for_new_cards() -> None:
    reviewer = _rwkv_reviewer(rwkv_review_first_review_elapsed_from_card_creation=True)
    reviewer._v3.states.current.normal.new.SetInParent()
    card = _rwkv_card(
        card_id=(42 * 86_400 + 100 - 90_000) * 1000,
        note_id=10,
        duration_millis=1234,
    )
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_rwkv_first_learning_answer_does_not_store_card_creation_elapsed() -> None:
    query = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=int(RwkvReviewState.LEARN_START),
        current_elapsed_days=3,
        current_elapsed_seconds=3 * 86_400,
    )
    answer = replace(query, is_query=False, ease=3, duration_millis=1234)

    state_update = rwkv_scheduler._rwkv_state_update_input(answer)

    assert query.current_elapsed_days == 3
    assert query.current_elapsed_seconds == 3 * 86_400
    assert state_update.current_elapsed_days == -1
    assert state_update.current_elapsed_seconds == -1


def test_rwkv_later_learning_answer_preserves_elapsed_time() -> None:
    answer = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=1234,
        card_type=int(RwkvReviewState.LEARNING),
        current_elapsed_days=0,
        current_elapsed_seconds=600,
    )

    assert rwkv_scheduler._rwkv_state_update_input(answer) is answer


def test_rwkv_review_input_uses_creation_time_with_legacy_flag_off() -> None:
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.normal.new.SetInParent()
    card = _rwkv_card(
        card_id=(42 * 86_400 + 100 - 90_000) * 1000,
        note_id=10,
        duration_millis=1234,
    )
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_rwkv_stats_graph_review_input_uses_exact_elapsed_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: 10_000.0)
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=1,
        nid=10,
        did=100,
        odid=0,
        type=2,
        queue=2,
        due=50,
        odue=0,
        ivl=4,
        factor=2500,
        reps=5,
        lapses=1,
        last_review_time=9_970,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={"id": 1000, "rwkvReviewEnabled": True},
        timing=SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
    )

    assert review_input is not None
    assert review_input.current_elapsed_seconds == 30


def test_rwkv_stats_graph_learning_input_uses_calendar_elapsed_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=1,
        nid=10,
        did=100,
        odid=0,
        type=1,
        queue=3,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=1,
        lapses=0,
        last_review_time=now - 4_000,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={"id": 1000, "rwkvReviewEnabled": True},
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_normal_state_kind == "learning"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 4_000


@pytest.mark.parametrize(
    ("card_type", "remaining_steps", "filtered", "timer", "phase"),
    [
        (CARD_TYPE_LRN, 0, False, None, "learning"),
        (CARD_TYPE_RELEARNING, 0, False, None, "relearning"),
        (CARD_TYPE_LRN, 1, False, 600, "learning"),
        (CARD_TYPE_RELEARNING, 1, False, None, None),
        (CARD_TYPE_LRN, 0, True, None, None),
    ],
)
def test_rwkv_scores_review_queue_steps(
    tmp_path: Path,
    card_type: CardType,
    remaining_steps: int,
    filtered: bool,
    timer: int | None,
    phase: str | None,
) -> None:
    col = anki.collection.Collection(str(tmp_path / "collection.anki2"))
    try:
        note = col.new_note(col.models.current())
        note["Front"] = "Review queue step"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.type = card_type
        card.queue = QUEUE_TYPE_REV
        card.left = remaining_steps
        if filtered:
            card.odid = card.did
            card.did = col.decks.new_filtered("Preview")
        card.last_review_time = int(time.time()) - 86_400
        card.review_step_secs = timer
        col.update_card(card)
        expected = [phase] if phase else []

        native = col._backend.rwkv_review_input_rows_for_search(
            search=f"cid:{card.id}",
            include_suspended_review=False,
            include_disabled_decks=True,
            include_new_cards=False,
            include_comparison_data=False,
        )
        assert [row.current_normal_state_kind for row in native.rows] == expected

        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        cards = rwkv_scheduler._rwkv_cards_for_ids(
            reviewer, [card.id], reason="stats graph", supported_state_filter=True
        )
        assert [
            rwkv_scheduler._rwkv_state_fields_for_stats_graph_card(
                row, col._backend.sched_timing_today(), include_suspended_review=False
            )[1]
            for row in cards
        ] == expected
    finally:
        col.close()


def test_rwkv_stats_graph_review_input_uses_card_creation_elapsed_by_default() -> None:
    now = 42 * 86_400 + 100
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=(now - 90_000) * 1000,
        nid=10,
        did=100,
        odid=0,
        type=0,
        queue=0,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=0,
        lapses=0,
        last_review_time=None,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={
            "id": 1000,
            "rwkvReviewEnabled": True,
        },
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_rwkv_stats_graph_uses_creation_time_with_legacy_flag_off() -> None:
    now = 42 * 86_400 + 100
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=(now - 90_000) * 1000,
        nid=10,
        did=100,
        odid=0,
        type=0,
        queue=0,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=0,
        lapses=0,
        last_review_time=None,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={
            "id": 1000,
            "rwkvReviewEnabled": True,
            "rwkvReviewFirstReviewElapsedFromCardCreation": False,
        },
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_record_reviewer_answer_skips_cramming_answer_without_undo_frame() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    counter.set(7)
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    def first(sql: str, *args: object) -> tuple[int, int] | None:
        if "select type, factor" in sql:
            assert args == (1,)
            return (3, 0)
        return None

    reviewer.mw.col.db = SimpleNamespace(first=first)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    before = backend.predict_review(reviewer=reviewer, card=card)
    generation = backend.state_generation()

    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == []
    assert backend.state_generation() == generation
    assert record_collection_undo(_undo_result(counter=7, next_counter=8)) == []
    assert record_collection_redo(_undo_result(counter=8, next_counter=9)) == []
    assert backend.state_generation() == generation
    assert backend.predict_review(reviewer=reviewer, card=card) == before


def test_record_reviewer_answer_does_not_write_card_s90_separately() -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((card.id, ease))

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    reviewer.mw.col.update_card = lambda card, skip_undo_entry=False: pytest.fail(
        "unexpected card update"
    )
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda *_args: (1, 2500),
        execute=lambda *args, **kwargs: pytest.fail("unexpected DB execute"),
        executemany=lambda *args, **kwargs: pytest.fail("unexpected DB executemany"),
        scalar=lambda *args, **kwargs: pytest.fail("unexpected DB scalar"),
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.load = lambda: pytest.fail("unexpected card reload")
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.62,
        review_enabled=True,
        interval_override_used=True,
        s90_overrides=RwkvIntervalOverride(
            again=2,
            hard=5,
            good=10,
            easy=20,
        ),
    )

    record_reviewer_answer(reviewer, card, ease=4)

    assert backend.answers == [(1, 4)]


def test_set_answer_rwkv_metadata_sets_retrievability_and_selected_s90() -> None:
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    answer = SimpleNamespace()
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.62,
        review_enabled=True,
        interval_override_used=True,
        s90_overrides=RwkvIntervalOverride(
            again=2,
            hard=5,
            good=10,
            easy=20,
        ),
    )

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=4)

    assert answer.rwkv_s90 == pytest.approx(20)
    assert answer.rwkv_retrievability == pytest.approx(0.62)
    assert answer.rwkv_review_kind == 1


def test_set_answer_rwkv_metadata_persists_same_day_relearning_kind() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (42 * 86_400 + 50) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 1, 1)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert answer.rwkv_review_kind == 2
    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=3,
    )
    assert review_input.card_type == int(RwkvReviewState.RELEARNING)
    assert review_input.card_queue == int(rwkv_scheduler.QUEUE_TYPE_DAY_LEARN_RELEARN)
    assert review_input.current_normal_state_kind == "relearning"


@pytest.mark.parametrize("original_kind", ["new", "learning"])
@pytest.mark.parametrize("has_memory_state", [False, True])
def test_set_answer_rwkv_metadata_keeps_learning_kind_for_rescheduled_learning_without_memory_state(
    original_kind: str,
    has_memory_state: bool,
) -> None:
    reviewer = _rwkv_reviewer()
    states = SchedulingStates()
    original = states.current.filtered.rescheduling.original_state
    getattr(original, original_kind).SetInParent()
    reviewer._v3.states = states
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.type = 0 if original_kind == "new" else 1
    next_state = SchedulingState()
    learning = next_state.filtered.rescheduling.original_state.learning
    learning.remaining_steps = 1
    if has_memory_state:
        learning.memory_state.stability = 1.0
        learning.memory_state.difficulty = 5.0
    answer = SimpleNamespace(new_state=next_state, answered_at_millis=2_000)

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert answer.rwkv_review_kind == (3 if has_memory_state else 0)
    pending = getattr(reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR)
    expected_state = (
        RwkvReviewState.FILTERED
        if has_memory_state
        else RwkvReviewState.LEARN_START
        if original_kind == "new"
        else RwkvReviewState.LEARNING
    )
    assert pending.review_input.card_type == int(expected_state)


def test_failed_answer_retry_replaces_pending_rwkv_input() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (40 * 86_400 + 100) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 0)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1_234)

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 50) * 1000),
        reviewer,
        card,
        ease=3,
    )

    # Simulate an answer operation failure followed by a retry after card changes.
    card.did = 200
    card.due = 75
    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000),
        reviewer,
        card,
        ease=3,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=200),
        ease=3,
    )
    assert review_input.identity.deck_id == 200
    assert review_input.card_due == 75


def test_ineligible_answer_retry_clears_pending_rwkv_input() -> None:
    reviewer = _rwkv_reviewer()
    previous_id = (40 * 86_400 + 100) * 1000
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: (previous_id, 3, 0)
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1_234)

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 50) * 1000),
        reviewer,
        card,
        ease=3,
    )

    card.did = 200
    card.due = 75
    reviewer.mw.col.decks.config_dict_for_deck_id = lambda deck_id: {
        "id": deck_id * 10,
        "rwkvReviewEnabled": deck_id == 100,
    }
    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000),
        reviewer,
        card,
        ease=3,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=200),
        ease=3,
    )
    assert review_input.identity.deck_id == 200
    assert review_input.card_due == 75


def test_live_answer_after_card_reload_matches_historical_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_review_id = (40 * 86_400 + 100) * 1000 + 123
    answered_at_millis = (42 * 86_400 + 100) * 1000 + 987
    raw_duration_millis = 9_000
    persisted_duration_millis = 5_000
    monkeypatch.setattr(
        rwkv_scheduler.time,
        "time",
        lambda: answered_at_millis / 1000,
    )
    rows: list[tuple[object, ...]] = [
        (
            previous_review_id,
            1,
            10,
            100,
            3,
            1_234,
            0,
            4,
            2_500,
        ),
    ]

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "from revlog r" in sql
            assert args == ()
            return list(rows)

        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            assert card_id == reset_card_id == 1
            row = rows[-1]
            return int(row[0]), int(row[4]), int(row[6])

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=raw_duration_millis,
        last_review_time=previous_review_id // 1000,
    )
    card.time_limit = lambda: persisted_duration_millis
    answer = SimpleNamespace(
        answered_at_millis=answered_at_millis,
        milliseconds_taken=raw_duration_millis,
    )

    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)

    assert runtime.answered_inputs == []
    rows.append(
        (
            answered_at_millis,
            1,
            10,
            100,
            3,
            persisted_duration_millis,
            1,
            5,
            2_400,
        )
    )
    # Simulate Card.load() after the answer operation has persisted the new row.
    card.last_review_time = answered_at_millis // 1000
    card.time_taken = lambda capped=True: raw_duration_millis + 2_000
    card.ivl = 5
    card.factor = 2_400
    card.reps = 6

    record_reviewer_answer(reviewer, card, ease=3)

    live = runtime.answered_inputs[-1]
    rebuilt = rwkv_scheduler._historical_rwkv_review_inputs(reviewer).reviews[-1]
    assert (
        live.identity,
        live.ease,
        live.duration_millis,
        live.card_type,
        live.day_offset,
        live.current_elapsed_days,
        live.current_elapsed_seconds,
    ) == (
        rebuilt.identity,
        rebuilt.ease,
        rebuilt.duration_millis,
        rebuilt.card_type,
        rebuilt.day_offset,
        rebuilt.current_elapsed_days,
        rebuilt.current_elapsed_seconds,
    )
    assert live.duration_millis == persisted_duration_millis
    assert (live.current_elapsed_days, live.current_elapsed_seconds) == (2, 172_800)


def test_live_synthetic_filtered_state_chains_within_reviewer_session() -> None:
    reviewer = _rwkv_reviewer()
    first_id = (42 * 86_400 + 50) * 1000
    second_id = (42 * 86_400 + 100) * 1000
    latest = [(first_id, 3, 1)]
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda sql, card_id, reset_card_id: latest[0]
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    first_answer = SimpleNamespace(answered_at_millis=second_id)

    rwkv_scheduler.set_answer_rwkv_metadata(first_answer, reviewer, card, ease=3)
    record_reviewer_answer(reviewer, card, ease=3)

    assert first_answer.rwkv_review_kind == 3
    latest[0] = (second_id, 3, 3)
    next_answer = SimpleNamespace(answered_at_millis=second_id + 1_000)
    rwkv_scheduler.set_answer_rwkv_metadata(next_answer, reviewer, card, ease=3)
    assert next_answer.rwkv_review_kind == 3


def test_stateful_reviewer_backend_batches_runtime_predictions() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_requests: list[RwkvReviewPredictionRequest] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_requests.extend(requests)
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                    interval_overrides=RwkvIntervalOverride(
                        again=7 + request.review_input.identity.card_id,
                        hard=8 + request.review_input.identity.card_id,
                        good=10 + request.review_input.identity.card_id,
                        easy=14 + request.review_input.identity.card_id,
                    ),
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    card_c = _rwkv_card(card_id=3, note_id=30, duration_millis=6789)
    backend.review_answered(reviewer=reviewer, card=card_a, ease=3)

    predictions = backend.predict_reviews(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_b),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ]
    )

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    first, second = [prediction for prediction in predictions if prediction]
    assert first.interval_overrides == RwkvIntervalOverride(
        again=9,
        hard=10,
        good=12,
        easy=16,
    )
    assert second.interval_overrides == RwkvIntervalOverride(
        again=10,
        hard=11,
        good=13,
        easy=17,
    )
    assert runtime.queries == []
    assert [
        (
            request.review_input.identity.card_id,
            request.review_input.is_query,
            request.global_state,
            request.deck_state,
        )
        for request in runtime.batch_requests
    ] == [
        (2, True, 1, ("deck", 100, 1)),
        (3, True, 1, ("deck", 100, 1)),
    ]


def test_stateful_reviewer_backend_caches_batch_query_predictions() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                    interval_overrides=RwkvIntervalOverride(
                        good=10 + request.review_input.identity.card_id
                    ),
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    candidates = [
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=2, note_id=20, duration_millis=5678),
        ),
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=3, note_id=30, duration_millis=6789),
        ),
    ]

    first = backend.predict_reviews(candidates)
    second = backend.predict_reviews(candidates)

    assert [prediction.retrievability for prediction in first if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert [prediction.retrievability for prediction in second if prediction] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert runtime.batch_card_ids == [[2, 3]]


def test_rwkv_review_scores_batches_only_prediction_cache_misses() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.batch_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * request.review_input.identity.card_id,
                )
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=2, note_id=20, duration_millis=2345)
    card_b = _rwkv_card(card_id=3, note_id=30, duration_millis=3456)
    card_c = _rwkv_card(card_id=4, note_id=40, duration_millis=4567)

    backend.predict_reviews(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_a),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ]
    )
    runtime.batch_card_ids.clear()

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [
            RwkvReviewCandidate(reviewer=reviewer, card=card_a),
            RwkvReviewCandidate(reviewer=reviewer, card=card_b),
            RwkvReviewCandidate(reviewer=reviewer, card=card_c),
        ],
        batch_size=1,
    )

    assert scores == [
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
        (4, pytest.approx(0.40)),
    ]
    assert runtime.batch_card_ids == [[3]]


def test_rwkv_review_scores_use_retrievability_only_batch_path() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.retrievability_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                0.10 * request.review_input.identity.card_id for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
            ),
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(card_id=3, note_id=30, duration_millis=3456),
            ),
        ],
        batch_size=512,
    )

    assert scores == [
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
    ]
    assert runtime.retrievability_card_ids == [[2, 3]]


def test_rwkv_review_input_scores_use_resident_state_and_cache() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    inputs = [
        (2, _rwkv_review_input(card_id=2, note_id=20)),
        (3, _rwkv_review_input(card_id=3, note_id=30)),
    ]

    first = rwkv_scheduler._rwkv_review_scores_for_inputs(inputs, batch_size=1)
    second = rwkv_scheduler._rwkv_review_scores_for_inputs(inputs, batch_size=1)

    assert first == [(2, pytest.approx(0.20)), (3, pytest.approx(0.30))]
    assert second == first
    assert runtime.resident_card_ids == [[2, 3]]


def test_rwkv_current_retrievability_requests_use_resident_state() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []
            self.serialized_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.serialized_card_ids.append(card_ids)
            return [0.20 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    review_input = _rwkv_review_input(card_id=2, note_id=20)
    request = backend._prediction_request(review_input.identity, review_input)

    current = backend.predict_retrievability_requests([request])
    snapshot = backend.predict_retrievability_requests(
        [replace(request, card_state=b"older-state")]
    )

    assert [prediction.retrievability for prediction in current] == [
        pytest.approx(0.20)
    ]
    assert [prediction.retrievability for prediction in snapshot] == [
        pytest.approx(0.40)
    ]
    assert runtime.resident_card_ids == [[2]]
    assert runtime.serialized_card_ids == [[2]]


def test_rwkv_review_scores_upscale_default_retrievability_batch_size() -> None:
    assert rwkv_scheduler._rwkv_retrievability_batch_size(512) == 2048
    assert rwkv_scheduler._rwkv_retrievability_batch_size(8192) == 8192

    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.retrievability_card_ids.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [0.50 for _ in requests]

    def candidates(count: int) -> list[RwkvReviewCandidate]:
        reviewer = _rwkv_reviewer()
        return [
            RwkvReviewCandidate(
                reviewer=reviewer,
                card=_rwkv_card(
                    card_id=card_id,
                    note_id=card_id * 10,
                    duration_millis=1000 + card_id,
                ),
            )
            for card_id in range(1, count + 1)
        ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates(600),
        batch_size=512,
    )

    assert len(scores) == 600
    assert runtime.retrievability_card_ids == [list(range(1, 601))]

    runtime.retrievability_card_ids.clear()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates(130),
        batch_size=64,
    )

    assert len(scores) == 130
    assert runtime.retrievability_card_ids == [
        list(range(1, 65)),
        list(range(65, 129)),
        [129, 130],
    ]


def test_rwkv_retrievability_batches_do_not_populate_prediction_cache() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            raise AssertionError("score-only batches should not use full predictions")

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    reviewer = _rwkv_reviewer()
    candidates = [
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
        ),
        RwkvReviewCandidate(
            reviewer=reviewer,
            card=_rwkv_card(card_id=3, note_id=30, duration_millis=3456),
        ),
    ]
    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)

    first = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates,
        batch_size=512,
    )
    second = rwkv_scheduler._rwkv_review_scores_for_candidates(
        candidates,
        batch_size=512,
    )

    assert first == [(2, pytest.approx(0.20)), (3, pytest.approx(0.30))]
    assert second == first
    assert runtime.retrievability_card_ids == [[2, 3], [2, 3]]


def test_rwkv_retrievability_batch_cache_does_not_hide_full_intervals() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.full_card_ids: list[list[int]] = []
            self.retrievability_card_ids: list[list[int]] = []

        def predict_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.full_card_ids.append(card_ids)
            return [
                RwkvReviewPrediction(
                    retrievability=0.10 * card_id,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=10 + card_id,
                        easy=20 + card_id,
                    ),
                )
                for card_id in card_ids
            ]

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    candidate = RwkvReviewCandidate(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
    )

    scores = rwkv_scheduler._rwkv_review_scores_for_candidates(
        [candidate],
        batch_size=512,
    )
    prediction = backend.predict_reviews([candidate])[0]

    assert scores == [(2, pytest.approx(0.20))]
    assert prediction is not None
    assert prediction.interval_overrides.good == 12
    assert runtime.retrievability_card_ids == [[2]]
    assert runtime.full_card_ids == [[2]]


def test_stateful_reviewer_backend_clears_prediction_cache_after_answer() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    reviewed_card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    queried_card = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    before = backend.predict_review(reviewer=reviewer, card=queried_card)
    cached_before = backend.predict_review(reviewer=reviewer, card=queried_card)
    backend.review_answered(reviewer=reviewer, card=reviewed_card, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=queried_card)

    assert before is not None
    assert cached_before is not None
    assert after is not None
    assert before.retrievability == pytest.approx(0.45)
    assert cached_before.retrievability == pytest.approx(0.45)
    assert after.retrievability == pytest.approx(0.55)
    assert runtime.queries == [
        (2, None, None),
        (2, 1, ("deck", 100, 1)),
    ]


def test_stateful_reviewer_backend_reuses_curve_prediction_after_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.full_prediction_batches: list[list[int]] = []

        def predict_many(
            self,
            requests: Sequence[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction | None]:
            self.full_prediction_batches.append(
                [request.review_input.identity.card_id for request in requests]
            )
            return [
                self.review(
                    review_input=request.review_input,
                    card_state=request.card_state,
                    note_state=request.note_state,
                    deck_state=request.deck_state,
                    preset_state=request.preset_state,
                    global_state=request.global_state,
                ).prediction
                for request in requests
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=900,
    )
    now = 1_000
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)

    first_states = SchedulingStates()
    first_states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    first = update_reviewer_scheduling_states(first_states, reviewer, card)

    counter.set(1)
    record_reviewer_answer(reviewer, card, ease=3)
    assert record_collection_undo(_undo_result(counter=1, next_counter=2)) == [1]
    now = 1_010

    restored_states = SchedulingStates()
    restored_states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    restored = update_reviewer_scheduling_states(restored_states, reviewer, card)

    assert first.good.normal.review.scheduled_days == 5
    assert restored.good.normal.review.scheduled_days == 5
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    assert runtime.full_prediction_batches == [[1]]


def test_reviewer_rwkv_warmup_replays_historical_reviews_once_before_prediction() -> (
    None
):
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
            (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
        ],
    )
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert runtime.queries == [(2, 2, ("deck", 100, 2))]
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.65)
    assert runtime.answered_inputs[0].day_offset == 40
    assert runtime.answered_inputs[0].current_elapsed_seconds == -1
    assert runtime.answered_inputs[1].current_elapsed_seconds == 90_000
    assert runtime.answered_inputs[1].current_elapsed_days == 1
    assert runtime.answered_inputs[1].card_type == 3
    assert runtime.answered_inputs[1].duration_millis == 2345


def test_historical_rwkv_inputs_can_use_card_creation_for_first_review_elapsed() -> (
    None
):
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500),
            (second_review, card_id, 10, 100, 3, 2345, 2, 5, 2400),
        ],
    )

    missing = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        first_review_elapsed_source=rwkv_scheduler.RwkvFirstReviewElapsedSource.MISSING,
    )
    card_creation = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        first_review_elapsed_source=rwkv_scheduler.RwkvFirstReviewElapsedSource.CARD_CREATION,
    )
    deck_config = rwkv_scheduler._historical_rwkv_review_inputs(
        _rwkv_reviewer(
            rwkv_review_first_review_elapsed_from_card_creation=True,
            historical_review_rows=[
                (first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500),
                (second_review, card_id, 10, 100, 3, 2345, 2, 5, 2400),
            ],
        )
    )

    assert missing.reviews[0].current_elapsed_seconds == -1
    assert missing.reviews[0].current_elapsed_days == -1
    assert card_creation.reviews[0].current_elapsed_seconds == 3 * 86_400
    assert card_creation.reviews[0].current_elapsed_days == 3
    assert card_creation.reviews[1].current_elapsed_seconds == 90_000
    assert card_creation.reviews[1].current_elapsed_days == 1
    assert deck_config.reviews[0].current_elapsed_seconds == 3 * 86_400
    assert deck_config.reviews[0].current_elapsed_days == 3


def test_historical_rwkv_inputs_do_not_use_creation_for_non_learning_start() -> None:
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    reviewer = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True,
    )
    rows = [(first_review, card_id, 10, 100, 3, 1234, 1, 3, 2500)]
    reviewer.mw.col.db = SimpleNamespace(all=lambda _sql, *_args: rows)

    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    assert history.reviews[0].card_type == int(RwkvReviewState.REVIEW)
    assert history.reviews[0].current_elapsed_days == -1
    assert history.reviews[0].current_elapsed_seconds == -1


def test_historical_rwkv_inputs_use_scheduler_days_for_elapsed_days() -> None:
    first_review = (40 * 86_400 + 86_300) * 1000
    second_review = (41 * 86_400 + 100) * 1000
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, 1, 10, 100, 3, 1234, 1, 3, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 5, 2500),
        ],
    )

    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    assert history.reviews[1].current_elapsed_seconds == 200
    assert history.reviews[1].current_elapsed_days == 1


def test_compare_rwkv_first_review_elapsed_metrics_reports_logloss_change() -> None:
    class ElapsedRuntime:
        def review(
            self,
            *,
            review_input: RwkvReviewInput,
            card_state: object | None,
            note_state: object | None,
            deck_state: object | None,
            preset_state: object | None,
            global_state: object | None,
        ) -> RwkvReviewTransition:
            del card_state, note_state, deck_state, preset_state, global_state
            if review_input.ease is None:
                return RwkvReviewTransition(
                    prediction=RwkvReviewPrediction(
                        retrievability=(
                            0.8 if review_input.current_elapsed_seconds == -1 else 0.2
                        ),
                    ),
                )

            return RwkvReviewTransition()

    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    set_reviewer_backend(RwkvStatefulReviewerBackend(ElapsedRuntime()))
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, card_id, 10, 100, 1, 1234, 0, 3, 2500),
        ],
    )

    comparison = rwkv_scheduler.compare_rwkv_first_review_elapsed_metrics(
        reviewer.mw,
    )

    assert comparison["available"] is True
    missing = comparison["missing"]
    card_creation = comparison["cardCreation"]
    assert isinstance(missing, dict)
    assert isinstance(card_creation, dict)
    assert missing["count"] == 1
    assert card_creation["count"] == 1
    assert missing["logLoss"] > card_creation["logLoss"]


def test_stateful_warmup_uses_creation_elapsed_only_for_initial_query() -> None:
    calls: list[RwkvReviewInput] = []

    class Runtime:
        def review(
            self,
            *,
            review_input: RwkvReviewInput,
            card_state: object | None,
            note_state: object | None,
            deck_state: object | None,
            preset_state: object | None,
            global_state: object | None,
        ) -> RwkvReviewTransition:
            del card_state, note_state, deck_state, preset_state, global_state
            calls.append(review_input)
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.5)
            )

    first_learning = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=1234,
        card_type=int(RwkvReviewState.LEARN_START),
        current_elapsed_days=3,
        current_elapsed_seconds=3 * 86_400,
    )
    backend = RwkvStatefulReviewerBackend(Runtime())

    backend.warm_up(
        [first_learning],
        review_ids=[123],
        prediction_recorder=lambda _review_id, _retrievability: None,
    )

    assert len(calls) == 2
    query, answer = calls
    assert query.is_query is True
    assert query.current_elapsed_days == 3
    assert query.current_elapsed_seconds == 3 * 86_400
    assert answer.is_query is False
    assert answer.current_elapsed_days == -1
    assert answer.current_elapsed_seconds == -1


def test_reviewer_rwkv_warmup_uses_historical_interval_split_rules() -> None:
    first_review = (39 * 86_400 + 100) * 1000
    second_review = (40 * 86_400 + 100) * 1000
    third_review = (41 * 86_400 + 100) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_dynamic_preset_replay=True,
        resolved_preset_id="addon:test:current",
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 20, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 30, 2400),
            (third_review, 1, 10, 100, 4, 3456, 1, 40, 2300),
        ],
    )
    reviewer.mw.col.get_config = lambda key: {
        "simulator_rules": [
            {
                "preset_id": "addon:test:young",
                "max_interval_days": 20.0,
            },
            {
                "preset_id": "addon:test:mature",
                "min_interval_days": 21.0,
            },
        ],
    }

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert [item.identity.preset_id for item in runtime.answered_inputs] == [
        _expected_preset_hash("addon:test:young"),
        _expected_preset_hash("addon:test:young"),
        _expected_preset_hash("addon:test:mature"),
    ]


def test_reviewer_rwkv_warmup_pins_resolved_preset_without_dynamic_replay() -> None:
    first_review = (39 * 86_400 + 100) * 1000
    second_review = (40 * 86_400 + 100) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        resolved_preset_id=None,
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 20, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 30, 2400),
        ],
    )
    resolved_card_ids: list[int] = []

    def resolve_preset(card_id: int) -> SimpleNamespace:
        resolved_card_ids.append(card_id)
        return SimpleNamespace(id="addon:test:current")

    reviewer.mw.col.fsrs_preset_for_card = resolve_preset
    reviewer.mw.col.get_config = lambda key: {
        "simulator_rules": [
            {
                "preset_id": "addon:test:young",
                "max_interval_days": 20.0,
            },
            {
                "preset_id": "addon:test:mature",
                "min_interval_days": 21.0,
            },
        ],
    }

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert [item.identity.preset_id for item in runtime.answered_inputs] == [
        _expected_preset_hash("addon:test:current"),
        _expected_preset_hash("addon:test:current"),
    ]
    assert resolved_card_ids == [1]


def test_reviewer_rwkv_prediction_skips_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated.good.normal.review.scheduled_days == 3
    assert runtime.reviewed == []
    assert runtime.queries == []
    assert current_reviewer_retrievability(reviewer, card) is None


def test_reviewer_prediction_does_not_restore_cache_during_card_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated.good.normal.review.scheduled_days == 3
    assert restore_calls == 0
    assert not rwkv_scheduler._reviewer_backend_warmup_pending(reviewer)


def test_reviewer_rwkv_answer_update_skips_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(historical_review_rows=[], rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == []
    assert rpc.card_info_calls == [{"card_id": 1, "retrievability": None}]

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == [(1, 3)]
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": None},
        {"card_id": 1, "retrievability": None},
    ]


def test_waiting_reviewer_answer_preserves_state_until_backend_is_available() -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((getattr(card, "id"), ease))

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    set_reviewer_backend(cast(Any, backend))
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)
    rwkv_scheduler._set_rwkv_card_info_score(reviewer, 1, 0.45)

    release = threading.Event()
    holder = _start_multi_batch_execution_lock_holder(release)
    completed = threading.Event()

    def record_answer() -> None:
        record_reviewer_answer(
            reviewer,
            card,
            ease=3,
        )
        completed.set()

    worker = threading.Thread(target=record_answer)
    worker.start()
    try:
        assert not completed.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert backend.answers == [(1, 3)]
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] is None
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1
    assert rpc.card_info_calls[-1] == {"card_id": 1, "retrievability": None}
    assert 1 not in rpc.active_scores


def test_waiting_reviewer_answer_preserves_replacement_backend_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((getattr(card, "id"), ease))

    original_backend = Backend()
    replacement_backend = Backend()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    set_reviewer_backend(cast(Any, original_backend))
    pending_check_started = threading.Event()
    release_pending_check = threading.Event()
    original_pending = rwkv_scheduler._reviewer_backend_warmup_pending
    first_check = True

    def pending(current_reviewer: object) -> bool:
        nonlocal first_check
        if first_check:
            first_check = False
            pending_check_started.set()
            assert release_pending_check.wait(timeout=5)
        return original_pending(current_reviewer)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_warmup_pending",
        pending,
    )
    completed = threading.Event()

    def record_answer() -> None:
        record_reviewer_answer(reviewer, card, ease=3)
        completed.set()

    worker = threading.Thread(target=record_answer)
    worker.start()
    try:
        assert pending_check_started.wait(timeout=5)
        set_reviewer_backend(cast(Any, replacement_backend))
        replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert replacement_key is not None
        identity = _rwkv_resident_identity()
        with rwkv_scheduler._reviewer_backend_state_lock:
            rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] = identity
            rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] = (
                0,
                identity,
            )
    finally:
        release_pending_check.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert completed.is_set()
    assert original_backend.answers == []
    assert replacement_backend.answers == []
    assert rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] == (
        0,
        identity,
    )


@pytest.mark.parametrize("fail_after_replacement", [False, True])
def test_reviewer_answer_callback_preserves_replacement_backend_state(
    fail_after_replacement: bool,
) -> None:
    class ReplacementBackend:
        pass

    replacement_backend = ReplacementBackend()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    identity = _rwkv_resident_identity()

    class ReplacingBackend:
        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            set_reviewer_backend(cast(Any, replacement_backend))
            replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
            assert replacement_key is not None
            with rwkv_scheduler._reviewer_backend_state_lock:
                rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] = (
                    identity
                )
                rwkv_scheduler._rwkv_memorised_history_identity_cache[
                    replacement_key
                ] = (0, identity)
            if fail_after_replacement:
                raise RuntimeError("simulated stale backend failure")

    set_reviewer_backend(cast(Any, ReplacingBackend()))

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert replacement_key is not None
    assert rwkv_scheduler._reviewer_backend is replacement_backend
    assert rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] == (
        0,
        identity,
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(
            replacement_key,
            0,
        )
        == 0
    )


def test_reviewer_answer_invalidates_in_flight_warmup_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert runtime.reviewed == []
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_reviewer_answer_failure_invalidates_resident_state() -> None:
    class Backend(RwkvStatefulReviewerBackend):
        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            raise RuntimeError("simulated review update failure")

    backend = Backend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_reviewer_answer_keeps_runtime_warm_but_clears_its_identity() -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    assert runtime.reviewed == [(1, 3)]
    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer)
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_reviewer_rwkv_answer_does_not_store_cache_after_answer(
    tmp_path,
) -> None:
    review_id = (42 * 86_400 + 1000) * 1000
    rows = [(review_id, 1, 10, 100, 3, 1234, 1, 5, 2500)]
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    update_reviewer_scheduling_states(states, reviewer, card)
    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == [(1, 3)]
    assert reviewer.mw.col.rwkv_retrievability_rows == []


def test_reviewer_rwkv_warmup_reports_review_progress() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    progress: list[RwkvWarmUpProgress] = []

    backend.warm_up(
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        progress=progress.append,
    )

    assert progress == [
        RwkvWarmUpProgress(processed_reviews=0, total_reviews=2),
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=2),
        RwkvWarmUpProgress(processed_reviews=2, total_reviews=2),
    ]


def test_rust_rwkv_warmup_chunk_size_fills_state_only_wavefront() -> None:
    assert _rust_warmup_chunk_size(0) == 1
    assert _rust_warmup_chunk_size(2) == 2
    assert _rust_warmup_chunk_size(4000) == 4000
    assert _rust_warmup_chunk_size(50000) == 16_384
    assert _rust_warmup_chunk_size(200000) == 16_384


def test_rust_rwkv_calibration_chunk_size_preserves_progress_chunks() -> None:
    assert _rust_warmup_chunk_size(0, record_predictions=True) == 1
    assert _rust_warmup_chunk_size(2, record_predictions=True) == 1
    assert _rust_warmup_chunk_size(4000, record_predictions=True) == 40
    assert _rust_warmup_chunk_size(50000, record_predictions=True) == 16_384


def test_reviewer_rwkv_warmup_progress_label_includes_elapsed_and_remaining() -> None:
    label = rwkv_scheduler._rwkv_replay_progress_label(
        "Building RWKV state cache",
        RwkvWarmUpProgress(processed_reviews=2, total_reviews=4),
        elapsed_seconds=6,
    )

    assert (
        label == "Building RWKV state cache: 2/4 reviews | elapsed: 6s | remaining: 6s"
    )


def test_reviewer_rwkv_warmup_progress_label_formats_long_times() -> None:
    label = rwkv_scheduler._rwkv_replay_progress_label(
        "Building RWKV state cache",
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=2),
        elapsed_seconds=3661,
    )

    assert (
        label == "Building RWKV state cache: 1/2 reviews | "
        "elapsed: 1h 01m 01s | remaining: 1h 01m 01s"
    )


def test_rwkv_state_cache_keeps_only_eight_day_recovery_checkpoint() -> None:
    review_ids = [(day * 86_400 + 100) * 1000 for day in (0, 8, 12, 14, 15, 16)]

    assert rwkv_scheduler._rwkv_recovery_checkpoint_review_counts(review_ids) == [2]


def test_historical_rwkv_inputs_prepare_checkpoint_without_rehashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review_ids = [(day * 86_400 + 100) * 1000 for day in (0, 8, 16)]
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (review_id, 1, 10, 100, 3, 1234, 1, 3, 2500) for review_id in review_ids
        ],
    )
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    history = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        prepare_recovery_checkpoint=True,
    )
    checkpoint = history.prepared_checkpoint_histories[2]
    cursor = rwkv_scheduler._RwkvCheckpointHistoryCursor(history)

    assert cursor.advance(2) == checkpoint
    final = cursor.advance(3)
    assert hashed_review_ids == review_ids
    assert checkpoint.last_review_id == review_ids[1]
    assert checkpoint.review_count == 2
    assert final.last_review_id == history.last_review_id
    assert final.review_count == history.review_count
    assert final.history_hash == history.history_hash


def test_rwkv_checkpoint_prefixes_are_built_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    prefixes = rwkv_scheduler._rwkv_history_prefixes(history, [2, 4, 2])

    assert hashed_review_ids == history.review_ids[:4]
    assert list(prefixes) == [2, 4]
    _assert_rwkv_checkpoint_history_matches(
        prefixes[2],
        _rwkv_checkpoint_test_history(2),
    )
    _assert_rwkv_checkpoint_history_matches(
        prefixes[4],
        _rwkv_checkpoint_test_history(4),
    )


def test_rwkv_checkpoint_suffix_prefixes_are_built_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    prefixes = rwkv_scheduler._rwkv_history_with_suffix_prefixes(
        base,
        suffix,
        [1, 3],
    )

    assert hashed_review_ids == history.review_ids[2:]
    _assert_rwkv_checkpoint_history_matches(
        prefixes[1],
        _rwkv_checkpoint_test_history(3),
    )
    _assert_rwkv_checkpoint_history_matches(prefixes[3], history)


def test_rwkv_checkpoint_writer_builds_histories_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []
    written_histories: list[RwkvHistoricalReviewInputs] = []
    history_map_ids: list[tuple[int, int, int]] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    def write_checkpoint(
        reviewer: object,
        context: object,
        checkpoint_history: RwkvHistoricalReviewInputs,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> rwkv_scheduler._RwkvStateCacheCheckpointEntry:
        history_map_ids.append(
            (
                id(checkpoint_history.previous_review_id_by_card),
                id(checkpoint_history.previous_interval_days_by_card),
                id(checkpoint_history.review_count_by_card),
            )
        )
        written_histories.append(
            replace(
                checkpoint_history,
                previous_review_id_by_card=dict(
                    checkpoint_history.previous_review_id_by_card
                ),
                previous_interval_days_by_card=dict(
                    checkpoint_history.previous_interval_days_by_card
                ),
                review_count_by_card=dict(checkpoint_history.review_count_by_card),
            )
        )
        return rwkv_scheduler._rwkv_state_cache_checkpoint_entry(checkpoint_history)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_write_context",
        lambda reviewer: object(),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_write_rwkv_state_cache_checkpoint",
        write_checkpoint,
    )
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        history,
        [2, 4],
    )
    snapshot = RwkvBackendCacheSnapshot({}, {}, {}, {}, None, None)

    assert hashed_review_ids == []
    writer(2, snapshot)
    assert hashed_review_ids == history.review_ids[:2]
    writer(4, snapshot)

    assert hashed_review_ids == history.review_ids[:4]
    assert history_map_ids[0] == history_map_ids[1]
    _assert_rwkv_checkpoint_history_matches(
        written_histories[0],
        _rwkv_checkpoint_test_history(2),
    )
    _assert_rwkv_checkpoint_history_matches(
        written_histories[1],
        _rwkv_checkpoint_test_history(4),
    )


def test_rwkv_checkpoint_writer_extends_base_history_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    written_histories: list[RwkvHistoricalReviewInputs] = []

    def write_checkpoint(
        reviewer: object,
        context: object,
        checkpoint_history: RwkvHistoricalReviewInputs,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> rwkv_scheduler._RwkvStateCacheCheckpointEntry:
        written_histories.append(
            replace(
                checkpoint_history,
                previous_review_id_by_card=dict(
                    checkpoint_history.previous_review_id_by_card
                ),
                previous_interval_days_by_card=dict(
                    checkpoint_history.previous_interval_days_by_card
                ),
                review_count_by_card=dict(checkpoint_history.review_count_by_card),
            )
        )
        return rwkv_scheduler._rwkv_state_cache_checkpoint_entry(checkpoint_history)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_write_context",
        lambda reviewer: object(),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_write_rwkv_state_cache_checkpoint",
        write_checkpoint,
    )
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        suffix,
        [1, 3],
        base_history=base,
    )
    snapshot = RwkvBackendCacheSnapshot({}, {}, {}, {}, None, None)

    writer(1, snapshot)
    writer(3, snapshot)

    _assert_rwkv_checkpoint_history_matches(
        written_histories[0],
        _rwkv_checkpoint_test_history(3),
    )
    _assert_rwkv_checkpoint_history_matches(written_histories[1], history)


def test_rwkv_checkpoint_writer_without_endpoints_does_not_copy_base_history() -> None:
    history = _rwkv_checkpoint_test_history(3)
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        history,
        [],
        base_history=replace(history, replay_key="different"),
    )

    assert writer.context is None
    assert writer.entries == []


def test_rwkv_history_prefix_identities_are_hashed_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    identities = rwkv_scheduler._rwkv_history_prefix_identities(
        history,
        [history.review_ids[0], history.review_ids[2], history.review_ids[-1]],
    )

    assert hashed_review_ids == history.review_ids[:3]
    assert identities[history.review_ids[0]].review_count == 1
    assert identities[history.review_ids[2]].review_count == 3
    assert identities[history.review_ids[-1]] == (
        history.last_review_id,
        history.review_count,
        history.history_hash,
    )


def test_rwkv_state_cache_save_computes_shared_metadata_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_histories = rwkv_scheduler._rwkv_history_prefixes(
        history,
        [1, 2],
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class Backend:
        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return snapshot

    calls = {"collection": 0, "model": 0, "dynamic": 0}

    def collection_key(_reviewer: object) -> dict[str, object]:
        calls["collection"] += 1
        return {"collection": "test"}

    def model_key() -> dict[str, object]:
        calls["model"] += 1
        return {"model": "test"}

    def dynamic_replay(_reviewer: object) -> bool:
        calls["dynamic"] += 1
        return False

    set_reviewer_backend(cast(Any, Backend()))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_cache_key",
        collection_key,
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_model_cache_key", model_key)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        dynamic_replay,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    checkpoint_writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        reviewer,
        history,
        [1, 2],
    )
    for review_count in (1, 2):
        checkpoint_writer(
            review_count,
            snapshot,
        )
    cache_dir = tmp_path / "rwkv-state-cache"
    assert all(
        (
            cache_dir
            / f"checkpoint-v1-{checkpoint_histories[review_count].last_review_id}.bin"
        ).exists()
        for review_count in (1, 2)
    )
    for filename in rwkv_scheduler._RWKV_STATE_CACHE_LEGACY_DATA_FILES:
        (cache_dir / filename).write_bytes(b"legacy")

    rwkv_scheduler._save_reviewer_backend_cache(
        reviewer,
        history,
        checkpoint_entries=checkpoint_writer.entries,
        write_context=checkpoint_writer.context,
    )

    assert calls == {"collection": 1, "model": 1, "dynamic": 1}
    assert (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).exists()
    assert all(
        not (cache_dir / filename).exists()
        for filename in rwkv_scheduler._RWKV_STATE_CACHE_LEGACY_DATA_FILES
    )


def test_rwkv_delta_store_full_checkpoint_starts_new_parent_chain(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    store_path = cache_dir / "state.sqlite3"
    store_path.write_bytes(b"existing-store")
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_histories = rwkv_scheduler._rwkv_history_prefixes(history, [1, 3])
    calls: list[tuple[Path, str, int | None, int, bool]] = []

    def write_checkpoint(
        path: Path,
        generation: str,
        parent_segment_id: int | None,
        last_review_id: int,
        _review_count: int,
        _history_hash: str,
        _replay_key: str,
        _previous_review_ids: bytes,
        _previous_intervals: bytes,
        _review_counts: bytes,
        full: bool,
        durable: bool,
    ) -> int:
        assert durable is True
        calls.append((path, generation, parent_segment_id, last_review_id, full))
        with path.open("ab") as file:
            file.write(b"segment")
        return len(calls)

    checkpoint_writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        history,
        [1, 3],
        full_review_counts=[1],
        state_store_path=store_path,
        state_store_generation="generation",
        parent_segment_id=99,
    )
    checkpoint_writer.write_runtime_checkpoint(
        1,
        write_checkpoint,
    )
    checkpoint_writer.write_runtime_checkpoint(
        3,
        write_checkpoint,
    )

    assert calls[0][2:] == (
        None,
        checkpoint_histories[1].last_review_id,
        True,
    )
    assert calls[1][2:] == (
        1,
        checkpoint_histories[3].last_review_id,
        False,
    )
    assert calls[0][0] == calls[1][0]
    assert calls[0][1] == calls[1][1]
    assert [entry["segmentId"] for entry in checkpoint_writer.entries] == [1, 2]
    assert checkpoint_writer.context is not None
    assert checkpoint_writer.context.state_store_head_segment_id == 2


def test_rwkv_delta_store_reuses_final_checkpoint_as_snapshot(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    temporary_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_TEMP_FILE
    temporary_store.write_bytes(b"delta-store")
    live_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    live_store.write_bytes(b"old-store")
    sidecars = [
        Path(f"{live_store}{suffix}") for suffix in ("-journal", "-wal", "-shm")
    ]
    for sidecar in sidecars:
        sidecar.write_bytes(b"stale-sidecar")
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_history = rwkv_scheduler._rwkv_history_prefix(history, 1)
    context = rwkv_scheduler._RwkvStateCacheWriteContext(
        cache_dir=cache_dir,
        metadata_base={
            "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
            "presetReplaySemantics": (
                rwkv_scheduler._RWKV_PRESET_REPLAY_SEMANTICS_VERSION
            ),
            "collection": {"test": True},
            "model": {"test": True},
            "dynamicPresetReplay": False,
        },
        state_store_path=temporary_store,
        state_store_generation="generation",
        state_store_temporary=True,
        state_store_head_segment_id=2,
    )

    finished_checkpoint_writes = False

    class Backend:
        def write_state_cache_checkpoint(
            self, *_args: object, **_kwargs: object
        ) -> int:
            raise AssertionError("the final checkpoint must be reused")

        def finish_state_cache_checkpoints(self) -> None:
            nonlocal finished_checkpoint_writes
            finished_checkpoint_writes = True

    checkpoint_entry = rwkv_scheduler._rwkv_state_cache_checkpoint_entry(
        checkpoint_history,
        segment_id=1,
    )
    final_entry = rwkv_scheduler._rwkv_state_cache_checkpoint_entry(
        history,
        segment_id=2,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])

    rwkv_scheduler._save_reviewer_backend_state_store(
        reviewer,
        history,
        backend=cast(Any, Backend()),
        checkpoint_entries=[checkpoint_entry, final_entry],
        context=context,
    )

    live_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    assert finished_checkpoint_writes
    assert live_store.read_bytes() == b"delta-store"
    assert all(not sidecar.exists() for sidecar in sidecars)
    assert not (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_SNAPSHOT_FILE).exists()
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["storage"] == rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND
    assert metadata["snapshotSegmentId"] == 2
    assert metadata["checkpoints"] == [checkpoint_entry]


def test_rwkv_delta_store_prune_removes_unreachable_state_chunks(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    with sqlite3.connect(store_path) as connection:
        connection.executescript(
            f"""
            pragma user_version = {rwkv_scheduler._RWKV_STATE_CACHE_STORE_SCHEMA_VERSION};
            create table store_metadata (
              key text primary key,
              value text not null
            );
            create table segments (
              id integer primary key,
              parent_id integer
            );
            create table segment_state_chunks (
              id integer primary key,
              segment_id integer not null,
              chunk_index integer not null,
              state_delta blob not null
            );
            insert into store_metadata values ('generation', 'generation');
            insert into segments values (1, null), (2, 1), (3, null);
            insert into segment_state_chunks values
              (1, 1, 0, X'01'),
              (2, 2, 0, X'02'),
              (3, 3, 0, X'03');
            """
        )

    rwkv_scheduler._prune_rwkv_state_cache_store(
        store_path,
        "generation",
        2,
    )

    with sqlite3.connect(store_path) as connection:
        assert connection.execute("select id from segments order by id").fetchall() == [
            (1,),
            (2,),
        ]
        assert connection.execute(
            "select segment_id from segment_state_chunks order by segment_id"
        ).fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("recovered_from_checkpoint", [False, True])
def test_rwkv_restore_writes_store_segment_only_when_recovery_adopts_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recovered_from_checkpoint: bool,
) -> None:
    stored_history = _rwkv_checkpoint_test_history(2)
    current_history = _rwkv_checkpoint_test_history(4)
    pending_history = rwkv_scheduler._rwkv_validated_history_suffix(
        current_history,
        stored_history,
    )
    store_path = tmp_path / "rwkv-state-cache" / "state.sqlite3"
    store_path.parent.mkdir()
    store_path.write_bytes(b"store")

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.restored: list[tuple[Path, str, int]] = []
            self.checkpoint_writes: list[tuple[object, ...]] = []
            self.replayed: list[int] = []

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(
            self,
            path: Path,
            generation: str,
            segment_id: int,
        ) -> None:
            self.restored.append((path, generation, segment_id))

        def write_warm_up_state_checkpoint(self, *args: object) -> int:
            self.checkpoint_writes.append(args)
            return 3

        def warm_up_reviews(
            self,
            reviews: Sequence[RwkvReviewInput],
            *,
            review_ids: Sequence[int] | None = None,
            prediction_recorder: object | None = None,
            progress: object | None = None,
            snapshot_after_reviews: Sequence[int] = (),
            snapshot_recorder: Any = None,
            return_snapshot: bool = True,
        ) -> None:
            del review_ids, prediction_recorder, progress, return_snapshot
            self.replayed.append(len(reviews))
            for endpoint in snapshot_after_reviews:
                snapshot_recorder.write_runtime_checkpoint(
                    endpoint,
                    self.write_warm_up_state_checkpoint,
                )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": stored_history.last_review_id},
        snapshot=None,
        history=replace(stored_history, reviews=[], review_ids=[]),
        pending_history=pending_history,
        recovered_from_checkpoint=recovered_from_checkpoint,
        state_store_path=store_path,
        state_store_generation="generation",
        state_store_segment_id=2,
    )
    appended: list[int] = []
    saved: list[int | None] = []
    cleaned: list[tuple[Path | None, str | None, int | None]] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_uses_current_model_key",
        lambda _metadata: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_append_rwkv_state_cache_deltas",
        lambda _reviewer, history, **_kwargs: appended.append(history.review_count),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_save_reviewer_backend_cache",
        lambda _reviewer, _history, **kwargs: saved.append(
            kwargs["write_context"].state_store_head_segment_id
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_remove_unreachable_rwkv_state_cache_segments",
        lambda path, generation, segment_id, **_kwargs: cleaned.append(
            (path, generation, segment_id)
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    assert identity is not None
    assert runtime.restored == [(store_path, "generation", 2)]
    assert runtime.replayed == [2]
    if recovered_from_checkpoint:
        assert len(runtime.checkpoint_writes) == 1
        # Delta child of the restored segment, adopted by the save below.
        assert runtime.checkpoint_writes[0][2] == 2
        assert runtime.checkpoint_writes[0][-2:] == (False, True)
        assert saved == [3]
        assert appended == []
        assert cleaned == []
    else:
        assert runtime.checkpoint_writes == []
        assert saved == []
        assert appended == [current_history.review_count]
        assert cleaned == [(store_path, "generation", 2)]


def test_rwkv_restore_keeps_already_restored_store_segment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": history.last_review_id},
        snapshot=None,
        history=replace(history, reviews=[], review_ids=[]),
        pending_history=rwkv_scheduler._rwkv_empty_history_suffix(history),
        state_store_path=tmp_path / "state.sqlite3",
        state_store_generation="generation",
        state_store_segment_id=2,
        state_store_restored=True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )
    backend = SimpleNamespace(
        restore_cache_snapshot=lambda _snapshot: pytest.fail("no snapshot restore"),
        warm_up=lambda _reviews: pytest.fail("no reviews to replay"),
        restore_state_cache_checkpoint=lambda *_args: pytest.fail(
            "segment was already restored"
        ),
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    assert identity is not None
    assert identity.history_hash == history.history_hash


def _rwkv_test_state_store(path: Path, segments: dict[int, int | None]) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("pragma page_size = 4096")
        connection.executescript(
            f"""
            pragma user_version = {rwkv_scheduler._RWKV_STATE_CACHE_STORE_SCHEMA_VERSION};
            create table store_metadata (
              key text primary key,
              value text not null
            );
            create table segments (
              id integer primary key,
              parent_id integer
            );
            create table segment_state_chunks (
              id integer primary key,
              segment_id integer not null,
              chunk_index integer not null,
              state_delta blob not null
            );
            insert into store_metadata values ('generation', 'generation');
            """
        )
        for segment_id, parent_id in segments.items():
            connection.execute(
                "insert into segments values (?, ?)",
                (segment_id, parent_id),
            )
            connection.execute(
                "insert into segment_state_chunks "
                "(segment_id, chunk_index, state_delta) values (?, 0, ?)",
                (segment_id, bytes([segment_id]) * 200_000),
            )
        connection.commit()
    finally:
        connection.close()


def test_rwkv_unreachable_store_segments_are_removed_and_compacted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    # Segments 3-5 are siblings of the manifest head (2) that nothing adopted.
    _rwkv_test_state_store(store_path, {1: None, 2: 1, 3: 2, 4: 2, 5: 2})
    monkeypatch.setattr(
        rwkv_scheduler,
        "_RWKV_STATE_CACHE_COMPACT_MIN_FREE_BYTES",
        1,
    )
    size_before = store_path.stat().st_size
    progress_labels: list[str] = []

    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "generation",
        2,
        progress=lambda label, _value, _maximum: progress_labels.append(label),
    )

    assert store_path.stat().st_size < size_before * 0.5
    assert progress_labels == ["Compacting RWKV state cache..."]
    assert not (tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_STORE_COMPACT_FILE).exists()
    assert rwkv_scheduler._rwkv_state_cache_store_segment_chain(
        store_path,
        "generation",
        2,
    ) == [2, 1]
    with sqlite3.connect(store_path) as connection:
        assert connection.execute("pragma page_size").fetchone() == (4096,)
        assert connection.execute("pragma freelist_count").fetchone() == (0,)
        assert connection.execute(
            "select segment_id, state_delta from segment_state_chunks order by id"
        ).fetchall() == [
            (1, b"\x01" * 200_000),
            (2, b"\x02" * 200_000),
        ]

    compacted_mtime = store_path.stat().st_mtime_ns
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "generation",
        2,
        progress=lambda label, _value, _maximum: progress_labels.append(label),
    )
    assert store_path.stat().st_mtime_ns == compacted_mtime
    assert progress_labels == ["Compacting RWKV state cache..."]


def test_rwkv_unreachable_store_segment_removal_is_best_effort(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    _rwkv_test_state_store(store_path, {1: None, 2: 1, 3: 2})

    # A generation mismatch must leave the store untouched without raising.
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "other-generation",
        2,
    )
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(None, None, None)

    with sqlite3.connect(store_path) as connection:
        assert connection.execute("select id from segments order by id").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]


def test_rwkv_state_cache_connection_always_closes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    real_connect = sqlite3.connect

    class TrackingConnection:
        def __init__(self, path: Path) -> None:
            self.connection = real_connect(path)
            self.closed = False

        def __enter__(self) -> TrackingConnection:
            self.connection.__enter__()
            return self

        def __exit__(self, *args: object) -> bool:
            return bool(self.connection.__exit__(*args))

        def __getattr__(self, name: str) -> object:
            return getattr(self.connection, name)

        def close(self) -> None:
            self.closed = True
            self.connection.close()

    connections: list[TrackingConnection] = []

    def connect(path: Path) -> TrackingConnection:
        connection = TrackingConnection(path)
        connections.append(connection)
        return connection

    monkeypatch.setattr(rwkv_scheduler.sqlite3, "connect", connect)
    store_path = tmp_path / "state.sqlite3"

    with rwkv_scheduler._rwkv_state_cache_connection(store_path) as connection:
        connection.execute("create table test (value integer)")
    assert connections[-1].closed

    with pytest.raises(RuntimeError):
        with rwkv_scheduler._rwkv_state_cache_connection(store_path):
            raise RuntimeError
    assert connections[-1].closed


def test_unchanged_rwkv_delta_store_reads_effective_segment_without_history_scan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(3)
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_DELTAS_FILE).write_bytes(
        rwkv_scheduler._rwkv_empty_deltas_log()
    )
    metadata: dict[str, object] = {
        "storage": rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND,
        "storeGeneration": "generation",
        "snapshotSegmentId": 2,
        "snapshotReviewId": history.last_review_id,
        "snapshotHistoryHash": history.history_hash,
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_store_segment_history",
        lambda _path, _generation, _segment_id: replace(
            history,
            reviews=[],
            review_ids=[],
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_store_segment_chain",
        lambda _path, _generation, _segment_id: [2],
    )

    stored = rwkv_scheduler._read_unchanged_rwkv_state_cache_store(
        backend=cast(
            Any,
            SimpleNamespace(restore_state_cache_checkpoint=lambda *_args: None),
        ),
        cache_dir=cache_dir,
        metadata=metadata,
    )

    assert stored is not None
    assert stored.history.last_review_id == history.last_review_id
    assert stored.history.history_hash == history.history_hash
    assert stored.pending_history is not None
    assert stored.pending_history.reviews == []
    assert stored.pending_history.review_ids == []
    assert stored.state_store_segment_id == 2


def test_rwkv_delta_store_recovers_when_manifest_is_ahead_of_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    current_history = _rwkv_checkpoint_test_history(3)
    snapshot_history = rwkv_scheduler._rwkv_history_prefix(current_history, 2)
    metadata: dict[str, object] = {
        "storeGeneration": "generation",
        "snapshotSegmentId": 2,
        "snapshotReviewId": current_history.last_review_id,
        "snapshotHistoryHash": current_history.history_hash,
        "lastReviewId": current_history.last_review_id,
        "reviewCount": current_history.review_count,
        "historyHash": current_history.history_hash,
        "checkpoints": [],
    }

    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_store_segment_history",
        lambda _path, _generation, segment_id: (
            snapshot_history
            if segment_id == 2
            else pytest.fail(f"unexpected segment: {segment_id}")
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_store_segment_chain",
        lambda _path, _generation, _segment_id: [2],
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_store(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(
            Any,
            SimpleNamespace(restore_state_cache_checkpoint=lambda *_args: None),
        ),
        cache_dir=tmp_path / "rwkv-state-cache",
        metadata=metadata,
        current_history=current_history,
        desired_checkpoint_review_counts=(),
        dynamic_preset_replay_enabled=False,
    )

    assert stored is not None
    assert stored.recovered_from_checkpoint is True
    assert stored.state_store_segment_id == 2
    _assert_rwkv_checkpoint_history_matches(stored.history, snapshot_history)
    assert stored.pending_history is not None
    assert stored.pending_history.review_ids == current_history.review_ids[2:]


@pytest.mark.parametrize(
    ("threshold", "manifest_matches", "epoch_current", "folded"),
    [
        (3, True, True, False),
        (2, True, True, True),
        (1, True, True, True),
        (2, True, False, True),
        (2, False, True, False),
    ],
)
def test_rwkv_delta_restore_folds_long_logs_and_preserves_only_current_calibration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    threshold: int,
    manifest_matches: bool,
    epoch_current: bool,
    folded: bool,
) -> None:
    current = _rwkv_checkpoint_test_history(5)
    snapshot = rwkv_scheduler._rwkv_history_prefix(current, 2)
    effective = rwkv_scheduler._rwkv_history_prefix(current, 4)
    cache_dir = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir()
    store_path = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    store_path.write_bytes(b"store")
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    base_metadata: dict[str, object] = {
        "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
        "presetReplaySemantics": rwkv_scheduler._RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "collection": {"test": True},
        "model": {"model": "test"},
        "dynamicPresetReplay": False,
    }
    metadata = rwkv_scheduler._rwkv_state_cache_metadata(
        reviewer,
        effective,
        snapshot_review_id=snapshot.last_review_id
        if manifest_matches
        else effective.last_review_id,
        snapshot_history_hash=snapshot.history_hash
        if manifest_matches
        else effective.history_hash,
        base_metadata=base_metadata,
        state_store_generation="generation",
        snapshot_segment_id=2,
    )
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
        json.dumps(metadata)
    )
    delta_path = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_DELTAS_FILE
    rwkv_scheduler._append_rwkv_delta_records(
        delta_path, current.review_ids[2:4], current.reviews[2:4]
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_RWKV_STATE_CACHE_DELTA_FOLD_REVIEW_COUNT", threshold
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: base_metadata,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_store_segment_history",
        lambda *_args: snapshot,
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_state_cache_store_segment_chain", lambda *_args: [2]
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_prune_rwkv_state_cache_store", lambda *_args: 0
    )
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, current)
    if not epoch_current:
        (cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE).unlink()
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is epoch_current

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.state = list(current.reviews[:2])
            self.writes = 0

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(self, *_args: object) -> None:
            self.state = list(current.reviews[:2])

        def write_warm_up_state_checkpoint(self, *_args: object) -> int:
            self.writes += 1
            return 2 + self.writes

        def warm_up_reviews(
            self,
            reviews: Sequence[RwkvReviewInput],
            *,
            snapshot_after_reviews: Sequence[int] = (),
            snapshot_recorder: Any = None,
            **_kwargs: object,
        ) -> None:
            for count, review in enumerate(reviews, 1):
                self.state.append(review)
                if count in snapshot_after_reviews:
                    snapshot_recorder.write_runtime_checkpoint(
                        count, self.write_warm_up_state_checkpoint
                    )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored_results: list[rwkv_scheduler.RwkvStoredStateCache] = []

    def read_store(
        *_args: object, **_kwargs: object
    ) -> rwkv_scheduler.RwkvStoredStateCache:
        stored = rwkv_scheduler._read_rwkv_state_cache_store(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
            current_history=current,
            desired_checkpoint_review_counts=(),
            dynamic_preset_replay_enabled=False,
        )
        assert stored is not None
        stored_results.append(stored)
        return stored

    monkeypatch.setattr(rwkv_scheduler, "_read_rwkv_state_cache", read_store)
    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        reviewer, backend=backend, is_current=lambda: True
    )

    recovered = folded or not manifest_matches
    assert identity == rwkv_scheduler._resident_state_identity(current)
    assert runtime.state == current.reviews
    assert stored_results[0].recovered_from_checkpoint is recovered
    assert stored_results[0].folded_delta_log is folded
    updated = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert updated is not None
    assert updated["historyHash"] == current.history_hash
    assert updated["reviewCount"] == current.review_count
    if recovered:
        assert runtime.writes == 1
        assert updated["snapshotSegmentId"] == 3
        assert delta_path.read_bytes() == rwkv_scheduler._rwkv_empty_deltas_log()
    else:
        assert runtime.writes == 0
        assert updated["snapshotSegmentId"] == 2
        assert rwkv_scheduler._read_rwkv_delta_records(
            delta_path,
            after_review_id=snapshot.last_review_id,
            until_review_id=current.last_review_id,
        ) == list(zip(current.review_ids[2:], current.reviews[2:]))
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is (
        epoch_current and (folded or not recovered)
    )


def test_rwkv_state_cache_file_replace_retries_windows_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "building.sqlite3"
    destination = tmp_path / "state.sqlite3"
    source.write_bytes(b"new")
    destination.write_bytes(b"old")
    original_replace = os.replace
    attempts = 0
    delays: list[float] = []

    def replace_after_transient_locks(source: Path, destination: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated Windows sharing violation")
        original_replace(source, destination)

    monkeypatch.setattr(rwkv_scheduler.sys, "platform", "win32")
    monkeypatch.setattr(rwkv_scheduler.os, "replace", replace_after_transient_locks)
    monkeypatch.setattr(rwkv_scheduler.time, "sleep", delays.append)

    rwkv_scheduler._replace_rwkv_state_cache_file(source, destination)

    assert attempts == 3
    assert delays == list(rwkv_scheduler._RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS[:2])
    assert destination.read_bytes() == b"new"
    assert not source.exists()


@pytest.mark.parametrize("value", [None, 0, -1, -(2**63), 2**63 - 1])
def test_rwkv_optional_integer_preserves_cache_bytes(value: int | None) -> None:
    expected = b"\0" if value is None else b"\1" + struct.pack("<q", value)
    buffer = bytearray()
    stream = io.BytesIO()
    for output in (buffer, stream):
        rwkv_scheduler._write_optional_i64(output, value)
    assert bytes(buffer) == stream.getvalue() == expected
    reader = rwkv_scheduler._RwkvBinaryReader(expected)
    assert rwkv_scheduler._read_optional_i64(reader) == value
    reader.expect_end()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, b"\0"), ("", b"\1\0\0\0\0"), ("é", b"\1\2\0\0\0\xc3\xa9")],
)
def test_rwkv_optional_string_preserves_cache_bytes(
    value: str | None, expected: bytes
) -> None:
    buffer = bytearray()
    stream = io.BytesIO()
    for output in (buffer, stream):
        rwkv_scheduler._write_optional_string(output, value)
    assert bytes(buffer) == stream.getvalue() == expected
    reader = rwkv_scheduler._RwkvBinaryReader(expected)
    assert rwkv_scheduler._read_optional_string(reader) == value
    reader.expect_end()


def test_rwkv_state_cache_stream_write_matches_binary_encoder(tmp_path: Path) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )
    metadata = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    path = tmp_path / "snapshot.bin"

    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot(
        path,
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )

    assert path.read_bytes() == rwkv_scheduler._encode_rwkv_state_cache_snapshot_file(
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )
    assert rwkv_scheduler._validate_rwkv_state_cache_snapshot_file(path) == metadata
    decoded_metadata, decoded_snapshot, decoded_history = (
        rwkv_scheduler._read_rwkv_state_cache_snapshot_file(path)
    )
    assert decoded_metadata == metadata
    assert decoded_snapshot == snapshot
    _assert_rwkv_checkpoint_history_matches(decoded_history, history)


def test_rwkv_state_cache_runtime_stream_matches_snapshot_writer(
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )
    metadata = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    expected_path = tmp_path / "expected.bin"
    streamed_path = tmp_path / "streamed.bin"

    def append_snapshot(path: Path) -> None:
        with path.open("ab") as file:
            rwkv_scheduler._write_cache_snapshot_binary(file, snapshot)

    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot(
        expected_path,
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )
    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot_from_runtime(
        streamed_path,
        metadata=metadata,
        append_snapshot=append_snapshot,
        history=history,
    )

    assert streamed_path.read_bytes() == expected_path.read_bytes()


def test_rwkv_state_cache_save_prefers_resident_runtime_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )

    class Backend:
        def __init__(self) -> None:
            self.stream_calls = 0

        def supports_streaming_cache_snapshot(self) -> bool:
            return True

        def append_cache_snapshot_binary(self, path: Path) -> None:
            self.stream_calls += 1
            with path.open("ab") as file:
                rwkv_scheduler._write_cache_snapshot_binary(file, snapshot)

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            raise AssertionError("streaming save must not build a Python snapshot")

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    backend = Backend()
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])

    rwkv_scheduler._save_reviewer_backend_cache(
        reviewer,
        history,
        backend=cast(Any, backend),
    )

    assert backend.stream_calls == 1
    _, decoded_snapshot, decoded_history = (
        rwkv_scheduler._read_rwkv_state_cache_snapshot_file(
            tmp_path
            / "rwkv-state-cache"
            / rwkv_scheduler._RWKV_STATE_CACHE_SNAPSHOT_FILE
        )
    )
    assert decoded_snapshot == snapshot
    _assert_rwkv_checkpoint_history_matches(decoded_history, history)


def test_reviewer_rwkv_warmup_saves_and_reuses_local_state_cache(
    monkeypatch,
    tmp_path,
) -> None:
    releases: list[bool] = []
    monkeypatch.setattr(
        rwkv_scheduler, "_release_rwkv_free_memory", lambda: releases.append(True)
    )
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert releases == [True]
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert (tmp_path / "rwkv-state-cache" / "snapshot-v1.bin").exists()
    assert (tmp_path / "rwkv-state-cache" / "deltas-v1.log").exists()
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata.get("checkpoints", []) == []
    assert (
        tmp_path / "rwkv-state-cache" / f"checkpoint-v1-{first_review}.bin"
    ).exists() is False

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert restored_runtime.reviewed == []
    assert releases == [True]
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    snapshot = rwkv_scheduler._reviewer_backend.cache_snapshot()
    assert snapshot.card_states[1] == b"card-1-3"
    assert snapshot.global_state == b"global-2"


def test_reviewer_rwkv_cache_skips_history_scan_when_collection_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500),
        ((41 * 86_400 + 3_700) * 1000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_modified",
        lambda _reviewer: 12345,
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        lambda *_args, **_kwargs: pytest.fail(
            "unchanged collection should not rebuild canonical history"
        ),
    )

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert restored_runtime.reviewed == []
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]


def test_rwkv_historical_fingerprint_passes_stable_addon_preset_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class Backend:
        def rwkv_historical_review_fingerprint(
            self,
            **kwargs: object,
        ) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                last_review_id=2_000,
                review_count=2,
                history_hash="a" * 64,
                active_ignored_review_ids=[1_000],
                queried_review_count=2,
                history_is_valid=True,
            )

    overlay = {
        "presets": [{"id": "addon:current"}],
        "rules": [{"preset_id": "addon:rule"}],
        "simulator_rules": [{"preset_id": "addon:simulator"}],
    }
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Backend(),
                get_config=lambda _key: overlay,
                decks=SimpleNamespace(
                    all_config=lambda: [
                        {
                            "id": 123,
                            "rwkvReviewFirstReviewElapsedFromCardCreation": False,
                        },
                        {
                            "id": 456,
                            "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                        },
                    ]
                ),
            )
        )
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda _reviewer: True,
    )

    fingerprint = rwkv_scheduler._rwkv_historical_review_fingerprint(
        reviewer,
        ignored_review_ids=(1_000, 3_000),
        expected_identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="a" * 64,
        ),
    )

    assert fingerprint == rwkv_scheduler._RwkvHistoricalReviewFingerprint(
        identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="a" * 64,
        ),
        active_ignored_review_ids=(1_000,),
        queried_review_count=2,
        history_is_valid=True,
    )
    assert calls == [
        {
            "ignored_review_ids": (1_000, 3_000),
            "dynamic_preset_replay": True,
            "stable_preset_ids": {
                preset_id: _expected_preset_hash(preset_id)
                for preset_id in (
                    "addon:current",
                    "addon:rule",
                    "addon:simulator",
                )
            },
            "first_review_uses_creation_by_config_id": {123: True, 456: True},
            "expected_identity": scheduler_pb2.RwkvHistoricalReviewIdentity(
                last_review_id=2_000,
                review_count=2,
                history_hash="a" * 64,
            ),
        }
    ]


def test_rwkv_state_cache_uses_matching_rust_history_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected = cast(Any, object())
    validation_calls: list[dict[str, object]] = []
    identity = rwkv_scheduler._RwkvHistoryPrefixIdentity(
        last_review_id=2_000,
        review_count=2,
        history_hash="b" * 64,
    )

    def validate_history(
        *_args: object,
        **kwargs: object,
    ) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
        validation_calls.append(kwargs)
        return rwkv_scheduler._RwkvHistoricalReviewFingerprint(
            identity=identity,
            active_ignored_review_ids=(1_000,),
            queried_review_count=2,
            history_is_valid=True,
        )

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_historical_review_fingerprint",
        validate_history,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: expected,
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, object()),
        cache_dir=tmp_path,
        metadata={
            "lastReviewId": identity.last_review_id,
            "reviewCount": identity.review_count,
            "historyHash": identity.history_hash,
            "replayKey": "replay-key",
        },
        ignored_review_ids=(1_000,),
    )

    assert stored is expected
    assert validation_calls == [
        {
            "ignored_review_ids": (1_000,),
            "expected_identity": identity,
        }
    ]


def test_rwkv_state_cache_rejects_mismatched_rust_history_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_historical_review_fingerprint",
        lambda *_args, **_kwargs: rwkv_scheduler._RwkvHistoricalReviewFingerprint(
            identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
                last_review_id=2_000,
                review_count=2,
                history_hash="b" * 64,
            ),
            active_ignored_review_ids=(),
            queried_review_count=2,
            history_is_valid=False,
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: pytest.fail(
            "mismatched fingerprint must not restore the cache"
        ),
    )

    assert (
        rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
            SimpleNamespace(),
            backend=cast(Any, object()),
            cache_dir=tmp_path,
            metadata={
                "lastReviewId": 2_000,
                "reviewCount": 2,
                "historyHash": "c" * 64,
                "replayKey": "replay-key",
            },
            ignored_review_ids=(),
        )
        is None
    )


class _SpeculativeRestoreBackend:
    def __init__(self) -> None:
        self.restored_targets: list[tuple[object, ...]] = []
        self.reset_count = 0
        self.restore_started = threading.Event()

    def supports_delta_state_store(self) -> bool:
        return True

    def has_resident_state(self) -> bool:
        return False

    def restore_state_cache_checkpoint(self, *target: object) -> None:
        self.restored_targets.append(target)
        self.restore_started.set()

    def reset_cache_snapshot(self) -> None:
        self.reset_count += 1


def _speculative_restore_metadata(history_hash: str) -> dict[str, object]:
    return {
        "lastReviewId": 2_000,
        "reviewCount": 2,
        "historyHash": history_hash,
        "replayKey": "replay-key",
        "storage": rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND,
        "storeGeneration": "generation-1",
        "snapshotSegmentId": 7,
    }


def _speculative_restore_fingerprint(
    history_is_valid: bool,
) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
    return rwkv_scheduler._RwkvHistoricalReviewFingerprint(
        identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="b" * 64,
        ),
        active_ignored_review_ids=(),
        queried_review_count=2,
        history_is_valid=history_is_valid,
    )


def test_rwkv_state_cache_restores_store_segment_while_validating_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend = _SpeculativeRestoreBackend()
    store_path = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE

    def validate_history(
        *_args: object,
        **_kwargs: object,
    ) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
        # The segment restore runs while the history is still being checked.
        assert backend.restore_started.wait(timeout=5)
        return _speculative_restore_fingerprint(history_is_valid=True)

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_historical_review_fingerprint", validate_history
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: rwkv_scheduler.RwkvStoredStateCache(
            metadata={},
            snapshot=None,
            history=cast(Any, object()),
            state_store_path=store_path,
            state_store_generation="generation-1",
            state_store_segment_id=7,
        ),
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, backend),
        cache_dir=tmp_path,
        metadata=_speculative_restore_metadata("b" * 64),
        ignored_review_ids=(),
    )

    assert stored is not None
    assert stored.state_store_restored
    assert backend.restored_targets == [(store_path, "generation-1", 7)]
    assert backend.reset_count == 0


def test_rwkv_state_cache_resets_speculative_restore_after_history_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend = _SpeculativeRestoreBackend()
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_historical_review_fingerprint",
        lambda *_args, **_kwargs: _speculative_restore_fingerprint(
            history_is_valid=False
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, backend),
        cache_dir=tmp_path,
        metadata=_speculative_restore_metadata("c" * 64),
        ignored_review_ids=(),
    )

    assert stored is None
    assert len(backend.restored_targets) == 1
    assert backend.reset_count == 1


def test_reviewer_rwkv_cache_adds_collection_marker_after_full_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows = [((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    collection_mod: list[int | None] = [None]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod[0],
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert "collectionMod" not in metadata

    collection_mod[0] = 12345
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["collectionMod"] == 12345


def test_reviewer_rwkv_cache_refreshes_collection_marker_from_resident_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    collection_mod = 2
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    identity = _rwkv_resident_identity()
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    rwkv_scheduler._atomic_write(
        cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE,
        json.dumps(
            {
                "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
                "lastReviewId": identity.last_review_id,
                "reviewCount": identity.review_count,
                "historyHash": identity.history_hash,
                "replayKey": identity.replay_key,
                "collectionMod": 1,
            }
        ).encode("utf8"),
    )

    rwkv_scheduler._refresh_rwkv_state_cache_collection_mod(reviewer, identity)

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["collectionMod"] == collection_mod


def test_reviewer_rwkv_cache_rebuilds_when_cached_prefix_contents_change(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    collection_mod = [12345]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod[0],
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows[0] = (first_review, 1, 10, 100, 1, 1234, 0, 3, 2500)
    collection_mod[0] += 1
    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert rebuilt_runtime.reviewed == [(1, 1), (1, 3)]


def test_reviewer_rwkv_cache_rebuilds_when_replay_semantics_change(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    global_setting = False
    rows = [(first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500)]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=rows,
    )
    reviewer.mw.col.get_config = lambda key: (
        global_setting if key == "rwkvDynamicPresetReplay" else None
    )
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    global_setting = True
    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert rebuilt_runtime.reviewed == [(card_id, 2)]
    assert rebuilt_runtime.answered_inputs[0].current_elapsed_seconds == -1


@pytest.mark.parametrize(
    "next_mode",
    [
        "f32",
        "cards_int4_notes_int8",
        "compact_cards_int8",
        "compact_lowrank_int8",
        "compact_lowrank",
    ],
)
def test_reviewer_rwkv_precision_change_replays_history_instead_of_upcasting(
    monkeypatch, tmp_path, next_mode
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 0, 3, 2500),
        (first_review + 86_400_000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    backend.state_precision = "int8"
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.state_precision = next_mode
    set_reviewer_backend(backend)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]


def test_rwkv_precision_saved_choice_waits_for_profile_reopen(monkeypatch):
    class Backend:
        state_precision = "int8"

    monkeypatch.setattr("aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend", Backend)
    backend = Backend()
    set_reviewer_backend(backend)
    mw = SimpleNamespace(pm=SimpleNamespace(profile={"rwkvStatePrecision": "f32"}))
    monkeypatch.setattr("aqt.mw", mw)
    assert rwkv_scheduler._rwkv_state_precision() == "int8"
    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert rwkv_scheduler._reviewer_backend is None
    assert rwkv_scheduler._rwkv_state_precision() == "f32"


def test_historical_rwkv_review_inputs_keeps_collection_scope_for_count(
    monkeypatch,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 0, 3, 2500),
        (second_review, 2, 20, 200, 3, 2345, 0, 5, 2400),
    ]
    count_calls: list[tuple[int, int | None]] = []

    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda reviewer: SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_rows",
        lambda reviewer, *, after_review_id=None, deck_id=None, card_ids=None, exclude_new=False: (
            rows
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_deck_config_ids_by_card",
        lambda reviewer, rows, deck_configs_by_deck_id=None: {1: 1000, 2: 2000},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolved_fsrs_preset_ids",
        lambda reviewer, card_ids: {},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_deck_config_for_deck_id",
        lambda reviewer, deck_id: {"id": deck_id * 10},
    )

    def count_through(
        reviewer: object,
        last_review_id: int,
        *,
        deck_id: int | None = None,
    ) -> int:
        count_calls.append((last_review_id, deck_id))
        return 2

    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_count_through",
        count_through,
    )

    history = rwkv_scheduler._historical_rwkv_review_inputs(SimpleNamespace())

    assert count_calls == []
    assert history.deck_id is None
    assert history.review_count == 2
    assert [review.identity.preset_id for review in history.reviews] == [1000, 2000]


def test_historical_rwkv_review_inputs_skips_full_scan_when_cache_is_current(
    monkeypatch,
) -> None:
    queries: list[tuple[str, tuple[object, ...]]] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            queries.append((sql, args))
            return []

    monkeypatch.setattr(
        rwkv_scheduler,
        "_timing_today",
        lambda reviewer: pytest.fail("unchanged history should return before timing"),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    history = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        after_review_id=1234,
        previous_review_id_by_card={1: 1234},
        previous_interval_days_by_card={1: 10},
        review_count_by_card={1: 3, 2: 2},
    )

    assert len(queries) == 1
    sql, args = queries[0]
    assert "r.id > ?" in sql
    assert args == (1234,)
    assert history.reviews == []
    assert history.review_ids == []
    assert history.last_review_id == 1234
    assert history.review_count == 5


def test_historical_rwkv_review_rows_do_not_repeat_note_payloads() -> None:
    captured_sql: list[str] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            captured_sql.append(sql)
            return []

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    assert rwkv_scheduler._historical_rwkv_review_rows(reviewer) == []

    sql = captured_sql[0].lower()
    assert "join cards" in sql
    assert "join notes" not in sql
    assert "n.tags" not in sql
    assert "n.flds" not in sql
    assert "case when c.odid != 0 then c.odid else c.did end" in sql


def test_historical_rwkv_review_rows_limits_reset_scan_to_requested_cards() -> None:
    captured_sql: list[str] = []
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
create table cards (id integer, nid integer, did integer, odid integer, data text default '');
create table config (key text primary key, val blob);
create table revlog (
  id integer, cid integer, ease integer, time integer,
  type integer, ivl integer, factor integer
);
insert into cards (id, nid, did, odid) values (1, 10, 100, 0), (2, 20, 100, 0), (3, 30, 100, 0);
insert into revlog values
  (10, 1, 3, 1000, 1, 5, 2500),
  (15, 3, 3, 1000, 1, 5, 2500),
  (20, 1, 0, 0, 4, 0, 0),
  (25, 2, 3, 1000, 1, 5, 2500),
  (30, 1, 3, 1000, 0, 1, 2500),
  (40, 2, 0, 0, 4, 0, 0),
  (50, 2, 3, 1000, 0, 1, 2500);
"""
        )

        class DB:
            def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
                captured_sql.append(sql)
                return connection.execute(sql, args).fetchall()

        reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

        rows = rwkv_scheduler._historical_rwkv_review_rows(reviewer, card_ids=[1, 3])
        unrestricted_rows = rwkv_scheduler._historical_rwkv_review_rows(reviewer)

        assert rows == [
            (15, 3, 30, 100, 3, 1000, 1, 5, 2500),
            (30, 1, 10, 100, 3, 1000, 0, 1, 2500),
        ]
        assert unrestricted_rows == [
            *rows,
            (50, 2, 20, 100, 3, 1000, 0, 1, 2500),
        ]
        reset_subquery = captured_sql[0].split("left join (")[1].split(") resets")[0]
        assert "where cid in (1,3)" in reset_subquery
        assert "and type = 4 and ease = 0 and factor = 0" in reset_subquery
        unrestricted_reset_subquery = (
            captured_sql[1].split("left join (")[1].split(") resets")[0]
        )
        assert (
            "where type = 4 and ease = 0 and factor = 0" in unrestricted_reset_subquery
        )

        # Card 1's reset (20) precedes the boundary but must still apply.
        appended_rows = rwkv_scheduler._historical_rwkv_review_rows(
            reviewer, after_review_id=25
        )
        assert appended_rows == [
            (30, 1, 10, 100, 3, 1000, 0, 1, 2500),
            (50, 2, 20, 100, 3, 1000, 0, 1, 2500),
        ]
        appended_reset_subquery = (
            captured_sql[2].split("left join (")[1].split(") resets")[0]
        )
        assert (
            "where cid in (select cid from revlog where id > ?1) and type = 4"
            in appended_reset_subquery
        )
        assert rwkv_scheduler._historical_rwkv_review_rows(
            reviewer, after_review_id=25, card_ids=[2]
        ) == [(50, 2, 20, 100, 3, 1000, 0, 1, 2500)]
    finally:
        connection.close()


def test_historical_rwkv_review_count_excludes_deleted_cards() -> None:
    captured_sql: list[str] = []

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            captured_sql.append(sql)
            assert args == (1234,)
            return 2

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    assert (
        rwkv_scheduler._historical_rwkv_review_count_through(
            reviewer,
            1234,
            deck_id=100,
        )
        == 2
    )

    sql = captured_sql[0].lower()
    assert "from revlog r" in sql
    assert "join cards c on c.id = r.cid" in sql
    assert "(case when c.odid != 0 then c.odid else c.did end) in (100)" in sql
    assert "e.id <= ?" in sql


def test_rwkv_state_cache_refuses_to_persist_deck_scoped_history(
    tmp_path,
    caplog,
) -> None:
    review_id = (40 * 86_400 + 100) * 1000
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[(review_id, 1, 10, 100, 2, 1234, 1, 3, 2500)],
    )
    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer, deck_id=100)

    with caplog.at_level("WARNING", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler._save_reviewer_backend_cache(reviewer, history)
        rwkv_scheduler._append_rwkv_state_cache_deltas(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
        )

    cache_dir = tmp_path / "rwkv-state-cache"
    assert not (cache_dir / "snapshot-v1.bin").exists()
    assert not (cache_dir / "deltas-v1.log").exists()
    assert (
        "refusing to save scoped RWKV state cache history: deck_id=100" in caplog.text
    )
    assert (
        "refusing to append deltas scoped RWKV state cache history: deck_id=100"
        in caplog.text
    )


def test_rwkv_delta_writer_batches_small_records(
    monkeypatch,
    tmp_path,
) -> None:
    class RecordingAppendFile:
        def __init__(self) -> None:
            self.writes: list[bytes] = []
            self.flushed = False

        def write(self, data: bytes | bytearray) -> int:
            self.writes.append(bytes(data))
            return len(data)

        def flush(self) -> None:
            self.flushed = True

        def fileno(self) -> int:
            return -1

        def __enter__(self) -> "RecordingAppendFile":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class RecordingAppendPath:
        def __init__(self) -> None:
            self.file = RecordingAppendFile()

        def exists(self) -> bool:
            return False

        def stat(self) -> SimpleNamespace:
            return SimpleNamespace(st_size=0)

        def open(self, mode: str) -> RecordingAppendFile:
            assert mode == "ab"
            return self.file

    fsynced: list[int] = []
    monkeypatch.setattr(
        rwkv_scheduler.os,
        "fsync",
        lambda fileno: fsynced.append(fileno),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_RWKV_STATE_CACHE_DELTA_WRITE_BUFFER_SIZE",
        1024 * 1024,
    )

    review_ids = [100, 200, 300]
    reviews = [
        _rwkv_review_input(card_id=card_id, note_id=card_id + 1000)
        for card_id in (1, 2, 3)
    ]
    path = RecordingAppendPath()

    rwkv_scheduler._append_rwkv_delta_records(cast(Any, path), review_ids, reviews)

    assert len(path.file.writes) == 1
    assert path.file.flushed
    assert fsynced == [-1]
    delta_path = tmp_path / "deltas-v1.log"
    delta_path.write_bytes(path.file.writes[0])
    assert rwkv_scheduler._read_rwkv_delta_records(
        delta_path,
        after_review_id=0,
        until_review_id=300,
    ) == list(zip(review_ids, reviews))


def test_reviewer_rwkv_warmup_preserves_rated_manual_review_state(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    manual_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (manual_review, 1, 10, 100, 1, 2345, 4, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 1)]
    manual_input = runtime.answered_inputs[1]
    assert manual_input.card_type == int(rwkv_scheduler.RwkvReviewState.MANUAL)
    assert manual_input.card_queue == int(rwkv_scheduler.QUEUE_TYPE_REV)
    assert manual_input.current_state_kind == "normal"
    assert manual_input.current_normal_state_kind == "review"
    assert manual_input.current_elapsed_seconds == 90_000
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == []


def test_rwkv_model_cache_key_uses_model_content_not_install_path(
    monkeypatch,
    tmp_path,
) -> None:
    first_model_path = tmp_path / "first-install" / "rwkv_inference" / "weights.f32.bin"
    second_model_path = (
        tmp_path / "second-install" / "rwkv_inference" / "weights.f32.bin"
    )
    first_model_path.parent.mkdir(parents=True)
    second_model_path.parent.mkdir(parents=True)
    first_model_path.write_bytes(b"same model")
    second_model_path.write_bytes(b"same model")

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: first_model_path,
    )
    first_key = rwkv_scheduler._rwkv_model_cache_key()
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: second_model_path,
    )
    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert first_key == second_key
    assert first_key is not None
    assert first_key["sha256"] == hashlib.sha256(b"same model").hexdigest()
    assert "path" not in first_key
    assert "mtimeNs" not in first_key


def test_rwkv_model_cache_key_changes_when_model_content_changes(
    monkeypatch,
    tmp_path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )

    model_path.write_bytes(b"model one")
    first_key = rwkv_scheduler._rwkv_model_cache_key()
    first_stat = model_path.stat()
    model_path.write_bytes(b"model two")
    # Windows may preserve timestamps across rapid same-size overwrites. Move
    # mtime forward explicitly so this tests cache invalidation instead of the
    # host filesystem's timestamp update behavior.
    os.utime(
        model_path,
        ns=(first_stat.st_atime_ns, first_stat.st_mtime_ns + 1_000_000_000),
    )
    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert first_key is not None
    assert second_key is not None
    assert first_key["size"] == second_key["size"]
    assert first_key["sha256"] != second_key["sha256"]


def test_rwkv_model_cache_key_memoizes_and_detects_replaced_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"
    model_path.write_bytes(b"model one")
    original_stat = model_path.stat()
    hash_file = rwkv_scheduler._sha256_file
    hashed_paths: list[Path] = []

    def count_hash(path: Path) -> str:
        hashed_paths.append(path)
        return hash_file(path)

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(rwkv_scheduler, "_sha256_file", count_hash)

    first_key = rwkv_scheduler._rwkv_model_cache_key()
    assert rwkv_scheduler._rwkv_model_cache_key() == first_key
    assert hashed_paths == [model_path]

    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"model two")
    os.utime(
        replacement,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    replacement.replace(model_path)
    assert model_path.stat().st_mtime_ns == original_stat.st_mtime_ns

    second_key = rwkv_scheduler._rwkv_model_cache_key()

    assert hashed_paths == [model_path, model_path]
    assert first_key is not None
    assert second_key is not None
    assert first_key["size"] == second_key["size"]
    assert first_key["sha256"] != second_key["sha256"]


def test_rwkv_model_cache_key_single_flights_concurrent_hash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model_path = tmp_path / "weights.f32.bin"
    model_path.write_bytes(b"shared model")
    hash_file = rwkv_scheduler._sha256_file
    hash_started = threading.Event()
    release_hash = threading.Event()
    second_lock_attempted = threading.Event()
    counter_lock = threading.Lock()
    hash_calls = 0

    class ObservedLock:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.counter_lock = threading.Lock()
            self.attempts = 0
            self.second_attempt_saw_locked: list[bool] = []

        def __enter__(self) -> None:
            with self.counter_lock:
                self.attempts += 1
                if self.attempts == 2:
                    self.second_attempt_saw_locked.append(self.lock.locked())
                    second_lock_attempted.set()
            self.lock.acquire()

        def __exit__(
            self,
            _exc_type: object,
            _exc: object,
            _traceback: object,
        ) -> None:
            self.lock.release()

    observed_lock = ObservedLock()

    def controlled_hash(path: Path) -> str:
        nonlocal hash_calls
        with counter_lock:
            hash_calls += 1
        hash_started.set()
        if not release_hash.wait(timeout=5):
            raise TimeoutError("timed out waiting to release model hash")
        return hash_file(path)

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(rwkv_scheduler, "_sha256_file", controlled_hash)
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_model_cache_lock", observed_lock)
    results: list[dict[str, object] | None] = []
    failures: list[BaseException] = []

    def compute_key() -> None:
        try:
            results.append(rwkv_scheduler._rwkv_model_cache_key())
        except BaseException as error:
            failures.append(error)

    first = threading.Thread(target=compute_key)
    second = threading.Thread(target=compute_key)
    first.start()
    try:
        assert hash_started.wait(timeout=5)
        second.start()
        assert second_lock_attempted.wait(timeout=5)
        assert observed_lock.second_attempt_saw_locked == [True]
    finally:
        release_hash.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert failures == []
    assert hash_calls == 1
    assert len(results) == 2
    assert results[0] == results[1]


def test_rwkv_state_cache_restores_legacy_embedded_model_key_after_reinstall(
    monkeypatch,
    tmp_path,
) -> None:
    model_bytes = b"same bundled model"
    first_model_path = tmp_path / "first-install" / "rwkv_inference" / "weights.f32.bin"
    second_model_path = (
        tmp_path / "second-install" / "rwkv_inference" / "weights.f32.bin"
    )
    first_model_path.parent.mkdir(parents=True)
    second_model_path.parent.mkdir(parents=True)
    first_model_path.write_bytes(model_bytes)
    second_model_path.write_bytes(model_bytes)
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500),
        ((41 * 86_400 + 3_700) * 1000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: first_model_path,
    )

    profile_folder = tmp_path / "profile"
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=profile_folder, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]

    cache_dir = profile_folder / "rwkv-state-cache"
    metadata_path = cache_dir / "state-v1.meta.json"
    snapshot_path = cache_dir / "snapshot-v1.bin"
    legacy_model_key = {
        "path": str(first_model_path),
        "size": first_model_path.stat().st_size,
        "mtimeNs": first_model_path.stat().st_mtime_ns,
    }
    current_metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert current_metadata is not None
    legacy_metadata = {**current_metadata, "model": legacy_model_key}
    snapshot_metadata, snapshot, history = (
        rwkv_scheduler._decode_rwkv_state_cache_snapshot_file(
            snapshot_path.read_bytes()
        )
    )
    assert snapshot_metadata["model"] == current_metadata["model"]
    snapshot_path.write_bytes(
        rwkv_scheduler._encode_rwkv_state_cache_snapshot_file(
            metadata=legacy_metadata,
            snapshot=snapshot,
            history=history,
        )
    )
    metadata_path.write_text(
        json.dumps(legacy_metadata, separators=(",", ":"), sort_keys=True),
        encoding="utf8",
    )

    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: second_model_path,
    )
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert restored_runtime.reviewed == []
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]

    compacted_metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert compacted_metadata is not None
    assert compacted_metadata["model"] == rwkv_scheduler._rwkv_model_cache_key()
    compacted_snapshot_metadata, _, _ = (
        rwkv_scheduler._decode_rwkv_state_cache_snapshot_file(
            snapshot_path.read_bytes()
        )
    )
    assert compacted_snapshot_metadata["model"] == compacted_metadata["model"]


def test_reviewer_rwkv_warmup_cache_replays_only_new_revlogs(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    snapshot_path = tmp_path / "rwkv-state-cache" / "snapshot-v1.bin"
    delta_path = tmp_path / "rwkv-state-cache" / "deltas-v1.log"
    snapshot_size = snapshot_path.stat().st_size
    delta_size = delta_path.stat().st_size

    rows.append((second_review, 1, 10, 100, 3, 2345, 2, 5, 2400))
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert restored_runtime.reviewed == [(1, 3)]
    assert restored_runtime.answered_inputs[0].current_elapsed_seconds == 90_000
    assert snapshot_path.stat().st_size == snapshot_size
    assert delta_path.stat().st_size > delta_size

    delta_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(delta_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert delta_runtime.reviewed == [(1, 3)]
    assert delta_runtime.answered_inputs[0].current_elapsed_seconds == 90_000


@pytest.mark.parametrize("failed_checkpoint_day", [None, 8])
def test_reviewer_rwkv_warmup_recovers_from_checkpoint_after_past_sync(
    monkeypatch,
    tmp_path,
    failed_checkpoint_day: int | None,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 12, 13, 14, 15, 16)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    fully_decoded_paths: list[str] = []
    read_snapshot = rwkv_scheduler._read_rwkv_state_cache_snapshot_file

    def track_full_snapshot_decode(
        path: Path,
    ) -> tuple[
        dict[str, object],
        RwkvBackendCacheSnapshot,
        rwkv_scheduler.RwkvHistoricalReviewInputs,
    ]:
        fully_decoded_paths.append(path.name)
        if (
            failed_checkpoint_day is not None
            and path.name == f"checkpoint-v1-{review_ids[failed_checkpoint_day]}.bin"
        ):
            raise ValueError("simulated unreadable RWKV checkpoint")
        return read_snapshot(path)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_snapshot_file",
        track_full_snapshot_decode,
    )
    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    if failed_checkpoint_day is None:
        assert fully_decoded_paths == [f"checkpoint-v1-{review_ids[8]}.bin"]
        assert restored_runtime.reviewed == [
            (1, 4),
            (1, 1),
            (1, 2),
            (1, 3),
            (1, 4),
        ]
    else:
        assert fully_decoded_paths == [f"checkpoint-v1-{review_ids[8]}.bin"]
        assert restored_runtime.reviewed == [
            (1, 2),
            (1, 3),
            (1, 4),
            (1, 1),
            (1, 2),
            (1, 3),
            (1, 4),
        ]
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["lastReviewId"] == review_ids[16]
    assert metadata["reviewCount"] == 7
    checkpoints = metadata["checkpoints"]
    assert isinstance(checkpoints, list)
    assert [
        {
            "lastReviewId": checkpoint["lastReviewId"],
            "reviewCount": checkpoint["reviewCount"],
        }
        for checkpoint in checkpoints
    ] == [
        {"lastReviewId": review_ids[8], "reviewCount": 2},
    ]
    assert all(
        rwkv_scheduler._rwkv_history_hash_is_valid(checkpoint["historyHash"])
        for checkpoint in checkpoints
    )


def test_reviewer_rwkv_successive_recoveries_reselect_exponential_checkpoints(
    monkeypatch,
    tmp_path,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 11, 12, 13, 14, 15, 16, 32)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows.extend(
        [
            (review_ids[11], 1, 10, 100, 2, 1234, 1, 12, 2450),
            (review_ids[32], 1, 10, 100, 3, 1234, 1, 33, 2350),
        ]
    )
    rows.sort()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    checkpoints = metadata["checkpoints"]
    assert isinstance(checkpoints, list)
    assert [
        (checkpoint["lastReviewId"], checkpoint["reviewCount"])
        for checkpoint in checkpoints
    ] == [
        (review_ids[16], 8),
    ]


def test_post_sync_refresh_replays_from_historical_checkpoint(
    monkeypatch,
    tmp_path,
) -> None:
    review_ids = {
        day: (day * 86_400 + 100) * 1000 for day in (0, 8, 12, 13, 14, 15, 16)
    }
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    runtime.reviewed.clear()

    rows.append((review_ids[13], 1, 10, 100, 1, 1234, 1, 14, 2400))
    rows.sort()
    taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)
    completed: list[bool] = []
    count_view_refreshes: list[bool] = []
    reviewer.mw.state = "deckBrowser"
    reviewer.mw.onRefreshTimer = lambda: count_view_refreshes.append(
        rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw)
    )

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert completed == [True]
    # Deck counts deferred during the refresh are rendered once it is ready.
    assert count_view_refreshes == [False]
    assert runtime.reviewed == [
        (1, 4),
        (1, 1),
        (1, 2),
        (1, 3),
        (1, 4),
    ]
    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Updating RWKV state after sync..."
    assert taskman.with_progress_kwargs["uses_collection"] is True


@pytest.mark.parametrize("close_collection", [True, False])
def test_post_sync_refresh_skips_view_refresh_when_collection_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    close_collection: bool,
) -> None:
    from aqt import gui_hooks

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[(100_000, 1, 10, 100, 3, 1234, 1, 1, 2500)],
    )
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    mw = reviewer.mw
    _attach_progress_taskman(mw)
    mw.state = "deckBrowser"
    completed: list[bool] = []
    refreshes: list[bool] = []
    notifications: list[object] = []

    def on_done() -> None:
        completed.append(True)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        if close_collection:
            mw.col = None

    mw.onRefreshTimer = lambda: refreshes.append(bool(completed))
    recorder = notifications.append
    gui_hooks.rwkv_state_did_prepare.append(recorder)
    try:
        rwkv_scheduler.refresh_rwkv_state_after_sync(mw, on_done)
        assert completed == [True]
        assert refreshes == ([] if close_collection else [True])
        assert notifications == ([] if close_collection else [mw])
    finally:
        gui_hooks.rwkv_state_did_prepare.remove(recorder)


def test_post_sync_refresh_replays_reviews_older_than_eight_days(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_ids = {day: (day * 86_400 + 100) * 1000 for day in (0, 7, 8, 12, 14, 15, 16)}
    rows = [
        (review_ids[day], 1, 10, 100, ease, 1234, 1, day + 1, 2500)
        for day, ease in zip(
            (0, 8, 12, 14, 15, 16),
            (2, 3, 4, 2, 3, 4),
            strict=True,
        )
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        "aqt.utils.show_warning",
        lambda message, **_kwargs: warnings.append(message),
    )

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    runtime.reviewed.clear()

    rows.append((review_ids[7], 1, 10, 100, 1, 1234, 1, 8, 2400))
    rows.sort()
    # A collection marker alone cannot prove that post-sync history is the
    # same, even if it happens to match the pre-sync marker.
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_state_cache_collection_unchanged", lambda *_args: True
    )
    _taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert completed == [True]
    assert runtime.reviewed == [(1, 2), (1, 1), (1, 3), (1, 4), (1, 2), (1, 3), (1, 4)]
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert "ignoredReviewIds" not in metadata
    assert warnings == []
    assert (
        rwkv_scheduler._read_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
        )
        is not None
    )


def test_old_cache_with_excluded_reviews_is_rebuilt_on_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_ids = {day: (day * 86_400 + 100) * 1000 for day in (0, 7, 8, 16)}
    rows = [
        (review_ids[0], 1, 10, 100, 2, 1234, 1, 1, 2500),
        (review_ids[8], 1, 10, 100, 3, 1234, 1, 9, 2500),
        (review_ids[16], 1, 10, 100, 4, 1234, 1, 17, 2500),
    ]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    # Recreate the previous version's cache: its state omits a synchronized
    # review even though that review now exists in the collection.
    rows.insert(1, (review_ids[7], 1, 10, 100, 1, 1234, 1, 8, 2400))
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    metadata["ignoredReviewIds"] = [review_ids[7]]
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
        json.dumps(metadata), encoding="utf8"
    )
    rwkv_scheduler._invalidate_reviewer_backend_state(reviewer, reason="test restart")
    runtime.reviewed.clear()

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert runtime.reviewed == [(1, 2), (1, 1), (1, 3), (1, 4)]
    rebuilt = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert rebuilt is not None
    assert "ignoredReviewIds" not in rebuilt


def test_rwkv_restore_writes_store_checkpoint_when_ignored_reviews_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stored_history = _rwkv_checkpoint_test_history(2)
    store_path = tmp_path / "rwkv-state-cache" / "state.sqlite3"
    store_path.parent.mkdir()
    store_path.write_bytes(b"store")

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.checkpoint_writes: list[tuple[object, ...]] = []
            self.replayed: list[int] = []

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(self, *_args: object) -> None:
            pass

        def write_warm_up_state_checkpoint(self, *args: object) -> int:
            self.checkpoint_writes.append(args)
            return 3

        def warm_up_reviews(
            self, reviews: Sequence[RwkvReviewInput], **_kwargs: object
        ) -> None:
            self.replayed.append(len(reviews))

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": 0},
        snapshot=None,
        history=stored_history,
        pending_history=replace(stored_history, reviews=[], review_ids=[]),
        state_store_path=store_path,
        state_store_generation="generation",
        state_store_segment_id=2,
        ignored_review_ids_changed=True,
    )
    saved: list[int | None] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_save_reviewer_backend_cache",
        lambda _reviewer, _history, **kwargs: saved.append(
            kwargs["write_context"].state_store_head_segment_id
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    # The backend writer takes the history, not the runtime writer's encoding.
    assert identity is not None
    assert runtime.replayed == [2]
    assert len(runtime.checkpoint_writes) == 1
    assert runtime.checkpoint_writes[0][2] == 2
    assert runtime.checkpoint_writes[0][3:7] == (
        stored_history.last_review_id,
        stored_history.review_count,
        stored_history.history_hash,
        stored_history.replay_key,
    )
    assert runtime.checkpoint_writes[0][-2:] == (False, True)
    assert saved == [3]


def test_rwkv_history_after_validated_prefix_reads_only_new_cards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    # (review_id, card_id, note_id, deck_id, ease, time, type, ivl, factor)
    prefix_rows = [
        (1_000, 1, 10, 100, 3, 1234, 0, 1, 2500),
        (2_000, 2, 20, 100, 3, 1234, 0, 1, 2500),
        (3_000, 3, 30, 100, 3, 1234, 0, 1, 2500),
        (4_000, 1, 10, 100, 3, 1234, 1, 3, 2500),
        (5_000, 2, 20, 100, 1, 1234, 1, 1, 2400),
        (6_000, 3, 30, 100, 3, 1234, 1, 4, 2500),
    ]
    appended_rows = [
        (7_000, 1, 10, 100, 1, 1234, 2, 1, 2300),
        (8_000, 4, 40, 100, 3, 1234, 0, 1, 2500),
        (9_000, 1, 10, 100, 3, 1234, 1, 2, 2300),
    ]
    ignored = frozenset({5_000})
    prefix = rwkv_scheduler._historical_rwkv_review_inputs(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=list(prefix_rows)),
        ignored_review_ids=ignored,
    )
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[*prefix_rows, *appended_rows],
    )
    full = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        ignored_review_ids=ignored,
    )
    queries: list[str] = []
    all_rows = reviewer.mw.col.db.all

    def recording_all(sql: str, *args: object) -> list[tuple[int, ...]]:
        queries.append(sql)
        return all_rows(sql, *args)

    reviewer.mw.col.db.all = recording_all

    suffix = rwkv_scheduler._historical_rwkv_review_inputs_after_prefix(
        reviewer,
        prefix,
    )

    assert suffix.review_ids == [7_000, 8_000, 9_000]
    assert suffix.reviews == full.reviews[-3:]
    assert (
        suffix.last_review_id,
        suffix.review_count,
        suffix.history_hash,
        suffix.ignored_review_ids,
        suffix.previous_review_id_by_card,
        suffix.review_count_by_card,
    ) == (
        full.last_review_id,
        full.review_count,
        full.history_hash,
        (5_000,),
        full.previous_review_id_by_card,
        full.review_count_by_card,
    )
    history_queries = [sql for sql in queries if "from revlog r" in sql]
    assert history_queries
    assert all("r.cid in (1,4)" in sql for sql in history_queries[1:])


def test_stale_post_sync_failure_does_not_clobber_newer_ready_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.state = "pre-sync"
            self.restored: list[str] = []

        def cache_snapshot(self) -> str:
            return self.state

        def restore_cache_snapshot(self, snapshot: str) -> None:
            self.restored.append(snapshot)
            self.state = snapshot

    class DeferredTaskman:
        def __init__(self) -> None:
            self.future: Future[bool] | None = None
            self.on_done: Callable[[Future[bool]], None] | None = None

        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            self.future = Future()
            self.future.set_result(task())
            self.on_done = on_done

        def finish(self) -> None:
            assert self.future is not None
            assert self.on_done is not None
            self.on_done(self.future)

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    monkeypatch.setattr(
        rwkv_scheduler,
        "_warm_up_reviewer_backend",
        lambda reviewer, **_kwargs: False,
    )
    taskman = DeferredTaskman()
    reviewer.mw.taskman = taskman
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is True
    assert completed == []

    backend.state = "newer-ready"
    generation = rwkv_scheduler._reviewer_backend_warmup_generations[key]
    newer_identity = replace(_rwkv_resident_identity(), last_review_id=123)
    assert rwkv_scheduler._publish_reviewer_backend_state(
        key,
        newer_identity,
        expected_generation=generation,
    )

    taskman.finish()

    assert backend.restored == []
    assert backend.state == "newer-ready"
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] == newer_identity
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert completed == [True]


def test_post_sync_refresh_cleans_up_when_with_progress_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    restored: list[RwkvBackendCacheSnapshot] = []
    original_restore = backend.restore_cache_snapshot

    def restore(snapshot: RwkvBackendCacheSnapshot) -> None:
        restored.append(snapshot)
        original_restore(snapshot)

    monkeypatch.setattr(backend, "restore_cache_snapshot", restore)

    class Taskman:
        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            future: Future[bool] = Future()
            future.set_exception(RuntimeError("failed to launch progress task"))
            on_done(future)
            raise RuntimeError("failed after callback")

    reviewer.mw.taskman = Taskman()
    completed: list[bool] = []

    rwkv_scheduler.refresh_rwkv_state_after_sync(
        reviewer.mw,
        lambda: completed.append(True),
    )

    assert restored == []
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert completed == [True]


def test_rwkv_state_cache_build_uses_modal_progress(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    prewarm_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda _reviewer, **kwargs: prewarm_calls.append(kwargs),
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    taskman, progress_updates = _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["immediate"] is True
    assert taskman.with_progress_kwargs["uses_collection"] is True
    assert taskman.with_progress_kwargs["title"] == "RWKV State Cache"
    assert prewarm_calls == [
        {
            "reason": "state cache build",
            "include_parent_scope": False,
        }
    ]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert any(
        update["value"] == 0
        and update["max"] == 2
        and str(update["label"]).startswith("Preparing RWKV review inputs: 0/2 reviews")
        for update in progress_updates
    )
    assert any(
        update["value"] == 2
        and update["max"] == 2
        and str(update["label"]).startswith("Preparing RWKV review inputs: 2/2 reviews")
        for update in progress_updates
    )
    assert any(
        update["value"] == 2
        and update["max"] == 2
        and str(update["label"]).startswith(
            "Building RWKV state cache: 2/2 reviews | elapsed: "
        )
        and str(update["label"]).endswith(" | remaining: 0s")
        for update in progress_updates
    )


@pytest.mark.parametrize("native_history", [True, False])
def test_reset_history_ignores_legacy_preservation_markers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from anki.collection import Collection

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        cards = []
        for name in ("Reset", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            for ease in (4, 3):
                card = col.get_card(card.id)
                card.start_timer()
                col.sched.answerCard(card, ease)
            cards.append(card.id)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        before = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        reset_card, kept_card = cards
        cutoff = before.previous_review_id_by_card[reset_card]
        col.sched.schedule_cards_as_new(
            [reset_card], restore_position=False, reset_counts=True
        )
        _write_legacy_rwkv_preservation_marker(tmp_path, {reset_card: cutoff})
        reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))

        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

        assert history.review_count_by_card == {kept_card: 2}
        assert [review.identity.card_id for review in history.reviews] == [
            kept_card,
            kept_card,
        ]
        col.undo()
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 4
        col.redo()
        assert rwkv_scheduler._historical_rwkv_review_inputs(
            reviewer
        ).review_count_by_card == {kept_card: 2}
    finally:
        col.close()


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("delete_cache", [False, True])
@pytest.mark.parametrize("force_rebuild", [False, True])
def test_reset_rebuild_and_relearn_keeps_rwkv_state_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    delete_cache: bool,
    force_rebuild: bool,
) -> None:
    import shutil

    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        card_ids = []
        for name in ("Reset A", "Reset B", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            card_ids.append(card.id)
            for ease in (4, 3):
                card = col.get_card(card.id)
                card.start_timer()
                col.sched.answerCard(card, ease)
        reset_cards = card_ids[:2]
        kept_card = card_ids[2]
        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw, _v3=SimpleNamespace())
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 6

        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                reset_cards, restore_position=False, reset_counts=True
            ),
            card_ids=reset_cards,
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 2
        while timers:
            timers.pop(0)()
        repositioned = col.sched.reposition_new_cards(
            reset_cards,
            starting_from=1,
            step_size=1,
            randomize=False,
            shift_existing=False,
        )
        rwkv_scheduler.study_queues_did_change(mw, None, repositioned.changes)
        if delete_cache:
            # Close the collection's attached retrievability database before
            # deleting the cache, as when removing it while Anki is shut down.
            col.close()
            shutil.rmtree(tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR)
            col = Collection(str(tmp_path / "collection.anki2"))
            mw.col = col
            if not native_history:
                monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)

        rwkv_scheduler.build_rwkv_state_cache_with_progress(
            mw, force_rebuild=force_rebuild
        )
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert set(backend.cache_snapshot().card_states) == {kept_card}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 2
        assert timers == []

        for card_id in reset_cards:
            card = col.get_card(card_id)
            card.start_timer()
            states = col.sched.get_scheduling_states(card_id)
            reviewer._v3.states = states
            answer = col.sched.build_answer(
                card=card, states=states, rating=scheduler_pb2.CardAnswer.AGAIN
            )
            rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, 1)
            changes = col.sched.answer_card(answer)
            record_reviewer_answer(reviewer, card, 1)
            AnkiQt.on_operation_did_execute(mw, changes, reviewer)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert card_id in backend.cache_snapshot().card_states
            assert timers == []

        restored_runtime = _CacheRuntime()
        set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert [
            review.identity.card_id for review in restored_runtime.answered_inputs
        ] == reset_cards
        assert [review.card_type for review in restored_runtime.answered_inputs] == [
            RwkvReviewState.LEARN_START,
            RwkvReviewState.LEARN_START,
        ]
        assert set(
            rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count_by_card
        ) == set(card_ids)
    finally:
        col.close()


@contextmanager
def _reviewed_rwkv_pair(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    *,
    learning_only: bool = False,
) -> Iterator[
    tuple[
        SimpleNamespace,
        RwkvStatefulReviewerBackend,
        list[Callable[[], None]],
        Sequence[int],
    ]
]:
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        card_ids = []
        for name in ("Reset", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            card_ids.append(card.id)
            ratings = (scheduler_pb2.CardAnswer.EASY,)
            if not learning_only:
                ratings += (scheduler_pb2.CardAnswer.GOOD,)
            for rating in ratings:
                # Grade Now uses the Rust test clock, as later mutations do.
                col._backend.grade_now(
                    card_ids=[card.id], rating=rating, card_options=[]
                )

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw, _v3=SimpleNamespace())
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(backend.cache_snapshot().card_states) == set(card_ids)
        yield reviewer, backend, timers, card_ids
    finally:
        col.close()


@pytest.mark.parametrize("ease", [1, 3])
def test_queued_reviewer_answers_keep_rwkv_state_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    ease: int,
) -> None:
    from aqt.main import AnkiQt
    from aqt.operations.scheduling import answer_card

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history=True) as setup:
        reviewer, backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        col.sched.set_due_date(card_ids, "0")
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        runtime = cast(_CacheRuntime, backend._runtime)
        previous_answers = len(runtime.answered_inputs)

        with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
            for index in range(2):
                queued = col.sched.get_queued_cards()
                assert queued is not None and queued.cards
                queued_card = queued.cards[0]
                card = col.get_card(queued_card.card.id)
                card.start_timer()
                reviewer._v3.states = queued_card.states
                answer = col.sched.build_answer(
                    card=card,
                    states=queued_card.states,
                    rating=(
                        scheduler_pb2.CardAnswer.AGAIN
                        if ease == 1
                        else scheduler_pb2.CardAnswer.GOOD
                    ),
                )
                rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
                changes = answer_card(
                    parent=mw,
                    answer=answer,
                    after_answer=lambda: record_reviewer_answer(reviewer, card, ease),
                )._op(col)

                assert changes.deck
                assert changes.study_queues
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert len(runtime.answered_inputs) == previous_answers + index + 1
                AnkiQt.on_operation_did_execute(mw, changes, reviewer)

                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert timers == []

        assert "RWKV resident state invalidated" not in caplog.text
        assert "RWKV state recovery scheduled" not in caplog.text


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize(
    ("learning_only", "force_rebuild"), [(False, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("ease", [1, 3])
def test_reimported_new_cards_do_not_recover_rwkv_after_each_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    learning_only: bool,
    force_rebuild: bool,
    ease: int,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=learning_only
    ) as setup:
        reviewer, _backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        package = tmp_path / "deck.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        assert set(col.find_cards("is:new")) == set(card_ids)
        # The old logs remain available, and the card stores a reset boundary.
        assert all(
            len(col.get_review_logs(card_id)) == (1 if learning_only else 2)
            and col.get_card(card_id).rwkv_history_reset_after is not None
            for card_id in card_ids
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(
            reviewer, force_rebuild=force_rebuild
        )
        if not force_rebuild:
            runtime = _CacheRuntime()
            backend = RwkvStatefulReviewerBackend(runtime)
            set_reviewer_backend(backend)
            assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
            assert runtime.restored_cache_states == [b"runtime-cache"]
        initial = backend.cache_snapshot()
        assert initial.card_states == {}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0

        for index, _ in enumerate(card_ids):
            queued = col.sched.get_queued_cards().cards[0]
            card = col.get_card(queued.card.id)
            card.start_timer()
            reviewer._v3.states = queued.states
            answer = col.sched.build_answer(
                card=card,
                states=queued.states,
                rating=(
                    scheduler_pb2.CardAnswer.AGAIN
                    if ease == 1
                    else scheduler_pb2.CardAnswer.GOOD
                ),
            )
            rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
            changes = col.sched.answer_card(answer)
            record_reviewer_answer(reviewer, card, ease)
            AnkiQt.on_operation_did_execute(mw, changes, reviewer)

            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert timers == []
            if index == 0:
                before_undo = backend.cache_snapshot()
                undone = col.undo()
                rwkv_scheduler.queue_reviewer_undo_card_ids(
                    reviewer, record_collection_undo(undone)
                )
                AnkiQt.on_operation_did_execute(mw, undone.changes, None)
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert backend.cache_snapshot().card_states.get(card.id) == (
                    initial.card_states.get(card.id)
                )
                redone = col.redo()
                rwkv_scheduler.apply_reviewer_redo_card_ids(
                    reviewer, record_collection_redo(redone)
                )
                AnkiQt.on_operation_did_execute(mw, redone.changes, None)
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert backend.cache_snapshot() == before_undo
                assert timers == []

        answers = runtime.answered_inputs[-len(card_ids) :]
        assert [review.identity.card_id for review in answers] == list(card_ids)
        assert [review.card_type for review in answers] == [
            RwkvReviewState.LEARN_START
        ] * len(card_ids)
        replay_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(
            reviewer, force_rebuild=learning_only
        )
        assert replay_backend.cache_snapshot() == backend.cache_snapshot()


def _answer_rwkv_test_card(reviewer: SimpleNamespace, card_id: int, ease: int) -> None:
    from aqt.main import AnkiQt

    col = reviewer.mw.col
    card = col.get_card(card_id)
    card.start_timer()
    states = col.sched.get_scheduling_states(card_id)
    reviewer._v3.states = states
    answer = col.sched.build_answer(
        card=card,
        states=states,
        rating=(
            scheduler_pb2.CardAnswer.AGAIN
            if ease == 1
            else scheduler_pb2.CardAnswer.GOOD
        ),
    )
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
    changes = col.sched.answer_card(answer)
    record_reviewer_answer(reviewer, card, ease)
    AnkiQt.on_operation_did_execute(reviewer.mw, changes, reviewer)


@pytest.mark.parametrize("first_answer", [True, False])
def test_template_edit_then_answer_restores_rwkv_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_answer: bool
) -> None:
    from aqt.main import AnkiQt
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history=True) as setup:
        reviewer, _old_backend, _timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        notetype = col.models.current()
        assert notetype is not None
        if first_answer:
            note = col.new_note(notetype)
            note.fields[0] = "New card after template edit"
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
        else:
            card = col.get_card(card_ids[0])

        model = Path(__file__).parents[1] / "aqt/rwkv_inference/sm72e25/weights.f32.bin"
        backend = EmbeddedRwkvReviewerBackend(
            model_path=model,
            state_precision="compact_cards_int8",
            model="sm72e25",
        )
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        before_answer = backend.cache_snapshot()
        mw.state = "review"
        reviewer.card = card
        reviewer.op_executed = lambda *_args: False

        notetype["tmpls"][0]["qfmt"] += "\n<!-- template edit -->"
        changes = col.models.update_dict(notetype)
        AnkiQt.on_operation_did_execute(mw, changes, None)
        assert not rwkv_scheduler._rwkv_resident_state_ready(mw)

        _answer_rwkv_test_card(reviewer, card.id, 3)
        assert rwkv_scheduler._prepare_reviewer_backend_for_review(reviewer)
        current_card = col.get_card(card.id)
        identity = rwkv_scheduler.rwkv_review_identity(reviewer, current_card)
        assert identity is not None
        query = rwkv_scheduler.rwkv_review_input(
            reviewer=reviewer, card=current_card, identity=identity, ease=None
        )
        predictions = backend.predict_retrievability_inputs_from_warm_up_uncached(
            [query]
        )
        assert len(predictions) == 1
        assert 0 <= predictions[0].retrievability <= 1

        after_answer = backend.cache_snapshot()
        rebuilt = EmbeddedRwkvReviewerBackend(
            model_path=model,
            state_precision="compact_cards_int8",
            model="sm72e25",
        )
        set_reviewer_backend(rebuilt)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert rebuilt.cache_snapshot() == after_answer

        undone = col.undo()
        assert rwkv_scheduler.record_collection_undo(undone) == []
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rebuilt.cache_snapshot() == before_answer

        redone = col.redo()
        assert rwkv_scheduler.record_collection_redo(redone) == []
        AnkiQt.on_operation_did_execute(mw, redone.changes, None)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rebuilt.cache_snapshot() == after_answer


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("already_imported", [True, False])
@pytest.mark.parametrize(
    "placement", ["normal", "suspended", "buried", "filtered", "preview"]
)
def test_old_learning_history_is_reset_for_new_cards_before_and_after_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    already_imported: bool,
    placement: str,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        card_id = card_ids[0]
        if already_imported:
            package = tmp_path / "new.apkg"
            col.export_anki_package(
                out_path=str(package),
                options=ExportAnkiPackageOptions(with_scheduling=False),
                limit=DeckIdLimit(DeckId(1)),
            )
            col.decks.remove([DeckId(1)])
            col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
            cutoff = col.get_card(card_id).rwkv_history_reset_after
            assert cutoff is not None
        else:
            # A previous import without a boundary is equivalent to an unlogged reset.
            col._backend.schedule_cards_as_new(
                scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
            )
            cutoff = None
        if placement == "suspended":
            col.sched.suspend_cards([card_id])
        elif placement == "buried":
            col.sched.bury_cards([card_id])
        elif placement in ("filtered", "preview"):
            filtered = col.decks.new_filtered("Temporary")
            deck = col.decks.get(filtered)
            deck["terms"] = [[f"cid:{card_id}", 10, 0]]
            deck["resched"] = placement == "filtered"
            col.decks.update_dict(deck)
            assert col.sched.rebuild_filtered_deck(filtered).count == 1
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff

        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert card_id not in backend.cache_snapshot().card_states
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
        assert len(col.get_review_logs(card_id)) == 1

        if placement == "suspended":
            col.sched.unsuspend_cards([card_id])
        elif placement == "buried":
            col.sched.unbury_cards([card_id])
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        if placement == "preview":
            _answer_rwkv_test_card(reviewer, card_id, 3)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert card_id not in backend.cache_snapshot().card_states
            # Previewing does not start learning or persist a reset yet.
            assert len(col.get_review_logs(card_id)) == 2
            assert col.get_card(card_id).rwkv_history_reset_after == cutoff

        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        logs = col.get_review_logs(card_id)
        assert len(logs) == (3 if placement == "preview" else 2)
        assert col.get_card(card_id).rwkv_history_reset_after is not None
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        live_snapshot = backend.cache_snapshot()

        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("already_imported", [True, False])
def test_old_learning_reset_can_be_undone_and_answered_with_another_grade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    already_imported: bool,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, (card_id, _other) = setup
        mw = reviewer.mw
        col = mw.col
        if already_imported:
            package = tmp_path / "new.apkg"
            col.export_anki_package(
                out_path=str(package),
                options=ExportAnkiPackageOptions(with_scheduling=False),
                limit=DeckIdLimit(DeckId(1)),
            )
            col.decks.remove([DeckId(1)])
            col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
            cutoff = col.get_card(card_id).rwkv_history_reset_after
            assert cutoff is not None
        else:
            col._backend.schedule_cards_as_new(
                scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
            )
            cutoff = None
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False

        _answer_rwkv_test_card(reviewer, card_id, 1)
        undone = col.undo()
        rwkv_scheduler.queue_reviewer_undo_card_ids(
            reviewer, record_collection_undo(undone)
        )
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert len(col.get_review_logs(card_id)) == 1
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert card_id not in backend.cache_snapshot().card_states
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        # The fake runtime's counter is not part of its undoable state.
        cast(_CacheRuntime, backend._runtime).reviewed.pop()

        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        assert len(col.get_review_logs(card_id)) == 2
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        live_snapshot = backend.cache_snapshot()
        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("learning_only", [True, False])
def test_reimport_with_scheduling_preserves_review_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    learning_only: bool,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=learning_only
    ) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        previous_logs = {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        }
        package = tmp_path / "scheduled.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        } == (previous_logs)
        assert all(col.get_card(card_id).type != 0 for card_id in card_ids)
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count == len(card_ids) * (1 if learning_only else 2)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert set(backend.cache_snapshot().card_states) == set(card_ids)


@pytest.mark.parametrize("native_history", [True, False])
def test_package_without_scheduling_resets_even_when_import_option_is_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert all(
            col.get_card(card_id).type == 0
            and col.get_card(card_id).rwkv_history_reset_after is not None
            and len(col.get_review_logs(card_id)) == 1
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0


def test_reimport_as_new_resets_warm_reviewer_and_remains_undoable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history=True, learning_only=True
    ) as setup:
        reviewer, backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        before = {card_id: list(col.get_review_logs(card_id)) for card_id in card_ids}
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        mw.state = "review"
        reviewer.op_executed = lambda *_args, **_kwargs: False
        deletion = col.decks.remove([DeckId(1)])
        AnkiQt.on_operation_did_execute(mw, deletion.changes, None)
        imported = col.import_anki_package(
            ImportAnkiPackageRequest(package_path=str(package))
        )
        AnkiQt.on_operation_did_execute(mw, imported.changes, None)
        while timers:
            timers.pop(0)()

        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert backend.cache_snapshot().card_states == {}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        for card_id in card_ids:
            _answer_rwkv_test_card(reviewer, card_id, 3)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert timers == []

        # Undo both answers and the import, then restore the deleted deck.
        for _ in card_ids:
            col.undo()
        col.undo()
        col.undo()
        assert {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        } == (before)
        col.redo()
        col.redo()
        assert all(
            len(col.get_review_logs(card_id)) == 1
            and col.get_card(card_id).rwkv_history_reset_after is not None
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_reimport_restores_history_after_a_previous_new_reimport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        scheduled = tmp_path / "scheduled.apkg"
        new = tmp_path / "new.apkg"
        for path, with_scheduling in ((scheduled, True), (new, False)):
            col.export_anki_package(
                out_path=str(path),
                options=ExportAnkiPackageOptions(with_scheduling=with_scheduling),
                limit=DeckIdLimit(DeckId(1)),
            )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new)))
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        previous = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(scheduled),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count_by_card == {card_id: 2 for card_id in card_ids}
        cleared = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        assert all(
            cleared[card_id]["after"] == 0
            and cleared[card_id]["updated"] > previous[card_id]["updated"]
            for card_id in card_ids
        )
        col.undo()
        undone = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        assert all(
            undone[card_id]["after"] == previous[card_id]["after"]
            and undone[card_id]["updated"] > cleared[card_id]["updated"]
            for card_id in card_ids
        )
        col.redo()
        assert all(
            col.get_config(f"rwkvHistoryReset_{card_id}")["after"] == 0
            and col.get_config(f"rwkvHistoryReset_{card_id}")["updated"]
            > undone[card_id]["updated"]
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(
            reviewer
        ).review_count_by_card == {card_id: 2 for card_id in card_ids}


@pytest.mark.parametrize("native_history", [True, False])
def test_older_client_card_edit_keeps_learning_reset_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, timers, (card_id, _other) = setup
        col = reviewer.mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        assert cutoff is not None
        card.start_timer()
        col.sched.answerCard(card, 1)

        # Older clients discard the unknown card-data field when saving a card.
        card = col.get_card(card_id)
        reps = card.reps
        card.rwkv_history_reset_after = None
        card.flags = 1
        col.update_card(card)

        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert col.get_card(card_id).reps == reps
        assert len(col.get_review_logs(card_id)) == 2
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        reviewer.mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert timers == []
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 2
        )


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_export_keeps_boundary_after_older_client_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import Collection, DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        new = tmp_path / "new.apkg"
        scheduled = tmp_path / "scheduled.apkg"
        col.export_anki_package(
            out_path=str(new),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        card.start_timer()
        col.sched.answerCard(card, 1)
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = None
        col.update_card(card)
        col.export_anki_package(
            out_path=str(scheduled),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )

        destination = Collection(str(tmp_path / "destination.anki2"))
        try:
            destination.import_anki_package(
                ImportAnkiPackageRequest(
                    package_path=str(scheduled),
                    options=ImportAnkiPackageOptions(with_scheduling=True),
                )
            )
            reviewer.mw.col = destination
            if not native_history:
                monkeypatch.setattr(
                    destination._backend, "rwkv_historical_review_inputs", None
                )
            assert cutoff is not None
            assert destination.get_card(card_id).rwkv_history_reset_after == cutoff
            assert len(destination.get_review_logs(card_id)) == 2
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(
                    reviewer
                ).review_count_by_card[card_id]
                == 1
            )
        finally:
            reviewer.mw.col = col
            destination.close()


@pytest.mark.parametrize("native_history", [True, False])
def test_existing_card_boundaries_are_mirrored_when_collection_is_reopened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import Collection

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, (card_id, other_card_id) = setup
        col = reviewer.mw.col
        latest = rwkv_scheduler._latest_eligible_review_for_card(reviewer, card_id)
        assert latest is not None
        cutoff = latest[0]
        # A collection can already contain a mirror when another card receives
        # a card-only boundary from an older build.
        col.set_config(
            f"rwkvHistoryReset_{other_card_id}", {"after": cutoff, "updated": 1}
        )
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = cutoff
        col.update_card(card)
        assert col.get_config(f"rwkvHistoryReset_{card_id}") is None

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        reviewer.mw.col = col
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        assert col.get_config(f"rwkvHistoryReset_{card_id}")["after"] == cutoff
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = None
        col.update_card(card)
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
    finally:
        col.close()


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_package_preserves_the_source_reset_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        new_package = tmp_path / "new.apkg"
        scheduled_package = tmp_path / "after-reset.apkg"
        col.export_anki_package(
            out_path=str(new_package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new_package)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        assert cutoff is not None
        assert (
            rwkv_scheduler._latest_eligible_review_times_for_cards(
                reviewer, [card_id], reason="test"
            )
            == {}
        )
        # A normal card edit must round-trip the private boundary.
        col.update_card(card)
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        card.start_timer()
        col.sched.answerCard(card, 4)
        assert rwkv_scheduler._rwkv_card_replay_preset_inputs(reviewer, card_id) == (
            0,
            0,
        )
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        col.export_anki_package(
            out_path=str(scheduled_package),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(scheduled_package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        assert len(col.get_review_logs(card_id)) == 3


@pytest.mark.parametrize("native_history", [True, False])
def test_reimported_new_cards_keep_reset_after_set_due_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        col.sched.set_due_date(card_ids, "0")
        for card_id in card_ids:
            card = col.get_card(card_id)
            assert card.rwkv_history_reset_after is not None
            card.last_review_time = card.rwkv_history_reset_after // 1000
            card.rwkv_history_reset_after = None
            col.update_card(card)
        assert all(col.get_card(card_id).type != 0 for card_id in card_ids)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        assert rwkv_scheduler._elapsed_since_card_last_review(
            reviewer, col.get_card(card_ids[0])
        ) == (None, None)
        rows = rwkv_scheduler._rwkv_card_rows_for_ids(reviewer, card_ids, reason="test")
        assert rows is not None
        assert all(
            (card := rwkv_scheduler._stats_graph_card_from_row(row)) is not None
            and card.last_review_time is None
            for row in rows
        )
        native_rows = col._backend.rwkv_review_input_rows_for_cards(
            card_ids=card_ids,
            include_suspended_review=False,
            include_disabled_decks=True,
            include_new_cards=True,
        )
        assert len(native_rows.rows) == len(card_ids)
        assert all(
            not row.HasField("current_elapsed_seconds") for row in native_rows.rows
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_ids[0], 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count_by_card == {card_ids[0]: 1}
        live = cast(_CacheRuntime, backend._runtime).answered_inputs[-1]
        assert (
            (live.current_elapsed_days, live.current_elapsed_seconds)
            == (
                history.reviews[-1].current_elapsed_days,
                history.reviews[-1].current_elapsed_seconds,
            )
            == (-1, -1)
        )


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("action", ["grade-now", "set-due-date"])
def test_external_scheduling_preserves_prepared_new_card_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    action: str,
) -> None:
    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=card_ids, log=False)
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        if action == "grade-now":
            reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
                reviewer, card_ids
            )
            assert reconciliation is not None
            col._backend.grade_now(
                card_ids=card_ids, rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
            )
            assert rwkv_scheduler.record_grade_now_answers(reconciliation)
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count
                == 2
            )
        else:
            mutation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
                reviewer, card_ids
            )
            assert mutation is not None
            col.sched.set_due_date(card_ids, "0")
            assert rwkv_scheduler.record_collection_mutation_reconciliation(mutation)
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count
                == 0
            )
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert set(backend.cache_snapshot().card_states) == (
            set(card_ids) if action == "grade-now" else set()
        )


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("python_clock_ahead", [False, True])
def test_grade_now_starts_fresh_after_unlogged_learning_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    python_clock_ahead: bool,
) -> None:
    if python_clock_ahead:
        # The Rust test clock can be two hours behind Python near rollover.
        monkeypatch.setattr(
            "anki.scheduler.v3.int_time",
            lambda scale=1: int((time.time() + 2 * 60 * 60) * scale),
        )
    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)

        reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
            reviewer, [card_id]
        )
        assert reconciliation is not None
        col._backend.grade_now(
            card_ids=[card_id], rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
        )
        assert rwkv_scheduler.record_grade_now_answers(reconciliation)
        live = runtime.answered_inputs[-1]
        assert live.card_type == int(RwkvReviewState.LEARN_START)
        assert (live.current_elapsed_days, live.current_elapsed_seconds) == (-1, -1)
        live_snapshot = backend.cache_snapshot()
        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


def test_history_excludes_new_cards_when_restart_lookup_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history=False, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, (card_id, _other) = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_pending_rwkv_learning_restarts", lambda *_a, **_kw: {}
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert card_id not in backend.cache_snapshot().card_states
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
        reviewer.mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert timers == []
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )


@pytest.mark.parametrize("native_history", [True, False])
def test_forget_discards_resident_rwkv_state_across_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, _timers, (reset, kept) = setup
        mw = reviewer.mw
        col = mw.col
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)

        assert (
            not rwkv_scheduler._rwkv_resident_state_ready(mw)
            or reset not in backend.cache_snapshot().card_states
        )
        restored_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(restored_backend.cache_snapshot().card_states) == {kept}


@pytest.mark.parametrize("native_history", [True, False])
def test_grade_now_after_forget_matches_canonical_rwkv_replay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, timers, (reset, _kept) = setup
        mw = reviewer.mw
        col = mw.col
        runtime = cast(_CacheRuntime, backend._runtime)
        # Keep the fake's review counter in step with actual backend resets.
        monkeypatch.setattr(
            runtime, "reset_warm_up_state", runtime.reviewed.clear, raising=False
        )
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
            reviewer, [reset]
        )
        changes = col._backend.grade_now(
            card_ids=[reset], rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
        )
        rwkv_scheduler.record_grade_now_answers(reconciliation)
        AnkiQt.on_operation_did_execute(mw, changes, None)
        while timers:
            timers.pop(0)()
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        live_snapshot = backend.cache_snapshot()

        replay_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay_backend)
        rwkv_scheduler.build_rwkv_state_cache_with_progress(mw, force_rebuild=True)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert live_snapshot == replay_backend.cache_snapshot()


@pytest.mark.parametrize("native_history", [True, False])
def test_answer_after_forget_and_set_due_date_matches_replayed_elapsed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, timers, (reset, _kept) = setup
        mw = reviewer.mw
        col = mw.col
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        # The minimal deck-browser stub does not request recovery itself.
        rwkv_scheduler.request_rwkv_state_cache_recovery(mw, reason="test Forget")
        while timers:
            timers.pop(0)()
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col, lambda: col.sched.set_due_date([reset], "0"), card_ids=[reset]
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)

        card = col.get_card(reset)
        card.start_timer()
        states = col.sched.get_scheduling_states(reset)
        reviewer._v3.states = states
        answer = col.sched.build_answer(
            card=card, states=states, rating=scheduler_pb2.CardAnswer.GOOD
        )
        rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, 3)
        changes = col.sched.answer_card(answer)
        record_reviewer_answer(reviewer, card, 3)
        AnkiQt.on_operation_did_execute(mw, changes, reviewer)

        live_input = cast(_CacheRuntime, backend._runtime).answered_inputs[-1]
        assert live_input.identity.card_id == reset
        replay_input = [
            review
            for review in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).reviews
            if review.identity.card_id == reset
        ][-1]
        assert (
            live_input.current_elapsed_days,
            live_input.current_elapsed_seconds,
        ) == (
            replay_input.current_elapsed_days,
            replay_input.current_elapsed_seconds,
        )
        assert (
            replay_input.current_elapsed_days,
            replay_input.current_elapsed_seconds,
        ) == (-1, -1)


@pytest.mark.parametrize(
    "edit",
    [
        "add_empty_deck",
        "add_preset",
        "switch_empty_deck_preset",
        "desired_retention",
        "switch_reviewed_deck_preset",
    ],
)
def test_deck_and_preset_edits_reuse_rwkv_state_cache_unless_review_routing_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    edit: str,
) -> None:
    from anki import deck_config_pb2
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        empty_deck = col.decks.add_normal_deck_with_name("Empty").id
        alternate = col.decks.add_config(
            "Alternate", clone_from=col.decks.config_dict_for_deck_id(DeckId(1))
        )
        alternate_config = next(
            entry.config
            for entry in col.decks.get_deck_configs_for_update(DeckId(1)).all_config
            if entry.config.id == alternate["id"]
        )
        notetype = col.models.current()
        assert notetype is not None
        note = col.new_note(notetype)
        note.fields[0] = "Reviewed"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.start_timer()
        col.sched.answerCard(card, 4)

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw)
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert runtime.reviewed == [(card.id, 4)]
        snapshot = backend.cache_snapshot()
        runtime.reviewed.clear()
        runtime.answered_inputs.clear()

        if edit == "add_empty_deck":
            changes = col.decks.add_normal_deck_with_name("Added").changes
        elif edit == "add_preset":
            new_config = deck_config_pb2.DeckConfig(name="Added")
            new_config.config.CopyFrom(config.config)
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(target_deck_id=1, configs=[new_config, config])
            )
        elif edit in ("switch_empty_deck_preset", "switch_reviewed_deck_preset"):
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(
                    target_deck_id=(
                        empty_deck if edit == "switch_empty_deck_preset" else 1
                    ),
                    configs=[alternate_config],
                )
            )
        else:
            assert edit == "desired_retention"
            config.config.desired_retention = 0.85
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(target_deck_id=1, configs=[config])
            )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        while timers:
            timers.pop(0)()

        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        if edit == "switch_reviewed_deck_preset":
            assert runtime.reviewed == [(card.id, 4)]
            assert runtime.answered_inputs[0].identity.preset_id == alternate_config.id
        else:
            assert runtime.reviewed == []
            assert backend.cache_snapshot() == snapshot

        restored_runtime = _CacheRuntime()
        restored_backend = RwkvStatefulReviewerBackend(restored_runtime)
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert restored_runtime.reviewed == []
        assert restored_runtime.restored_cache_states == [b"runtime-cache"]
        assert restored_backend.cache_snapshot() == backend.cache_snapshot()
    finally:
        col.close()


def test_warmup_rebuilds_legacy_preservation_cache_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[
            (1000, 1, 10, 100, 3, 100, 0, 1, 2500),
            (2000, 1, 10, 100, 3, 100, 1, 1, 2500),
        ],
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    metadata_path = (
        tmp_path
        / rwkv_scheduler._RWKV_STATE_CACHE_DIR
        / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE
    )
    metadata = json.loads(metadata_path.read_text(encoding="utf8"))
    metadata["presetReplaySemantics"] = 4
    metadata_path.write_text(json.dumps(metadata), encoding="utf8")

    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert len(rebuilt_runtime.answered_inputs) == 2

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    assert restored_runtime.answered_inputs == []


def test_rwkv_state_cache_recovery_is_coalesced_until_scheduled_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timers: list[Callable[[], None]] = []
    builds: list[str | None] = []
    mw = SimpleNamespace(
        state="deckBrowser",
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_resident_state_ready",
        lambda _mw: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: builds.append(kwargs.get("recovery_reason")),
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="reviewer exit",
    )
    assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="overview",
    )
    assert rwkv_scheduler.rwkv_state_cache_loading(mw)
    assert len(timers) == 1

    timers.pop()()

    assert builds == ["reviewer exit"]
    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)


@pytest.mark.parametrize("allow_during_review", [False, True])
def test_rwkv_state_cache_recovery_refreshes_review_only_when_requested(
    monkeypatch: pytest.MonkeyPatch, allow_during_review: bool
) -> None:
    timers: list[Callable[[], None]] = []
    builds: list[str] = []
    refreshed: list[bool] = []
    mw = SimpleNamespace(
        state="review",
        col=object(),
        reviewer=SimpleNamespace(
            op_executed=lambda changes, _handler, *, focused: refreshed.append(
                changes.study_queues and focused
            )
        ),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_resident_state_ready", lambda _mw: False)

    def build(_mw, *, recovery_reason, on_done) -> None:
        builds.append(recovery_reason)
        on_done(True)

    monkeypatch.setattr(rwkv_scheduler, "build_rwkv_state_cache_with_progress", build)

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="preset change",
        allow_during_review=allow_during_review,
    )
    timers.pop()()

    assert builds == (["preset change"] if allow_during_review else [])
    assert refreshed == ([True] if allow_during_review else [])


def _held_state_recovery_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    backend = SimpleNamespace()
    set_reviewer_backend(cast(Any, backend))
    harness = SimpleNamespace(
        backend=backend, timers=[], builds=[], refreshes=[], mw=None, key=None
    )
    harness.mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(db=object()),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: harness.timers.append(callback)
        ),
        onRefreshTimer=lambda: harness.refreshes.append(True),
    )
    harness.reviewer = SimpleNamespace(mw=harness.mw)
    harness.key = rwkv_scheduler._reviewer_backend_warmup_key(harness.reviewer)
    rwkv_scheduler._reviewer_backend_warmup_states[harness.key] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: harness.builds.append(kwargs["recovery_reason"]),
    )
    return harness


def _held_state_operation(
    harness: SimpleNamespace, *, restore_fails: bool = False
) -> Any:
    def restore(_snapshot: object) -> None:
        if restore_fails:
            raise RuntimeError("restore failed")

    return rwkv_scheduler._temporary_reviewer_backend_operation(
        harness.reviewer,
        cast(Any, harness.backend),
        cache_snapshot=lambda: "snapshot",
        restore_cache_snapshot=restore,
    )


@pytest.mark.parametrize("outcome", ["restored", "invalidated", "restore failed"])
def test_rwkv_state_recovery_is_deferred_while_temporary_operation_holds_state(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    harness = _held_state_recovery_harness(monkeypatch)
    mw = harness.mw

    def run_operation() -> None:
        with _held_state_operation(
            harness, restore_fails=outcome == "restore failed"
        ) as operation:
            assert operation is not None
            assert not rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
                mw, reason="overview"
            )
            assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
                mw, reason="deck or preset change", allow_during_review=True
            )
            assert harness.timers == []
            assert mw._rwkv_state_cache_recovery_deferred == (
                "deck or preset change",
                True,
            )
            if outcome == "invalidated":
                rwkv_scheduler._reviewer_backend_warmup_generations[harness.key] = 1

    if outcome == "restore failed":
        with pytest.raises(RuntimeError, match="restore failed"):
            run_operation()
    else:
        run_operation()

    assert rwkv_scheduler._reviewer_backend_temporary_operation_keys == set()
    assert mw._rwkv_state_cache_recovery_deferred is None
    assert len(harness.timers) == 1
    harness.timers.pop()()

    if outcome == "restored":
        assert harness.builds == []
        assert harness.refreshes == [True]
    else:
        assert harness.builds == ["deck or preset change"]


def test_scheduled_rwkv_state_recovery_is_deferred_when_operation_starts_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _held_state_recovery_harness(monkeypatch)
    rwkv_scheduler._reviewer_backend_warmup_states.pop(harness.key)
    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        harness.mw, reason="overview"
    )
    scheduled_start = harness.timers.pop()

    with _held_state_operation(harness) as operation:
        assert operation is not None
        scheduled_start()
        assert harness.builds == []
        assert harness.mw._rwkv_state_cache_recovery_deferred == ("overview", False)

    # Nothing was resident before the operation, so the re-run must recover.
    harness.timers.pop()()
    assert harness.builds == ["overview"]


def test_rwkv_state_cache_recovery_does_not_run_in_another_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timers: list[Callable[[], None]] = []
    mw = SimpleNamespace(
        state="overview",
        col=object(),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_resident_state_ready", lambda _mw: False)
    monkeypatch.setattr(
        rwkv_scheduler,
        "build_rwkv_state_cache_with_progress",
        lambda *_args, **_kwargs: pytest.fail("recovered a different collection"),
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(mw, reason="preset change")
    mw.col = object()
    timers.pop()()

    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)


def test_preset_switch_recovers_rwkv_card_info_during_review_without_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    overrides: dict[str, object] = {"rwkvReviewEnabled": False}
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 0, 3, 2500),
        ((41 * 86_400 + 3700) * 1000, 1, 10, 100, 3, 2345, 1, 5, 2400),
    ]
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path, rows=rows, deck_config_overrides=overrides
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    overrides.update(id=2000, rwkvReviewEnabled=True)
    reviewer.mw.col.fsrs_preset_for_card = lambda _card_id: SimpleNamespace(id="2000")
    reviewer.mw.state = "review"
    refreshed: list[bool] = []
    reviewer.op_executed = lambda changes, _handler, *, focused: refreshed.append(
        changes.study_queues and focused
    )
    reviewer.mw.reviewer = reviewer
    _attach_progress_taskman(reviewer.mw)
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw, None, collection_pb2.OpChanges(deck_config=True, study_queues=True)
    )
    assert (
        dict(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
            )
        )["RWKV computed R"]
        == "Unavailable"
    )

    assert rwkv_scheduler.request_rwkv_state_cache_recovery(
        reviewer.mw, reason="preset change", allow_during_review=True
    )

    assert (
        dict(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
            )
        )["Retrievability source"]
        == "RWKV"
    )
    assert refreshed == [True]
    assert runtime.answered_inputs[-1].identity.preset_id == 2000


def test_rwkv_state_cache_recovery_uses_explicit_progress_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: True,
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    mw = SimpleNamespace()
    taskman, _progress_updates = _attach_progress_taskman(mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        mw,
        recovery_reason="reviewer exit",
    )

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Recovering RWKV state..."


def test_failed_rwkv_state_recovery_is_not_immediately_requeued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: False,
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    mw = SimpleNamespace()
    _attach_progress_taskman(mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        mw,
        recovery_reason="reviewer exit",
    )

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "configure_reviewer_backend_from_environment",
        lambda: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_resident_state_ready",
        lambda _mw: False,
    )

    assert not rwkv_scheduler.request_rwkv_state_cache_recovery(
        mw,
        reason="overview",
    )


@pytest.mark.parametrize(
    "reason", ["deck or preset change", "overview", "reviewer exit"]
)
@pytest.mark.parametrize("declined_after_scheduling", [False, True])
def test_rwkv_state_recovery_is_suppressed_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    declined_after_scheduling: bool,
) -> None:
    timers: list[Callable[[], None]] = []
    during_review = reason == "deck or preset change"
    mw = SimpleNamespace(state="review" if during_review else "overview", col=object())
    _attach_progress_taskman(mw)
    mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: SimpleNamespace(review_enabled=True),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_resident_state_ready", lambda _mw: False)
    build = MagicMock()
    monkeypatch.setattr(rwkv_scheduler, "build_rwkv_state_cache_with_progress", build)
    if not declined_after_scheduling:
        rwkv_scheduler.mark_rwkv_state_declined(mw, source="startup prompt")

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        scheduled = rwkv_scheduler.request_rwkv_state_cache_recovery(
            mw, reason=reason, allow_during_review=during_review
        )
        assert scheduled is declined_after_scheduling
        if declined_after_scheduling:
            assert len(timers) == 1
            rwkv_scheduler.mark_rwkv_state_declined(mw, source="startup prompt")
            timers.pop()()

    assert timers == []
    assert not rwkv_scheduler.rwkv_state_cache_loading(mw)
    build.assert_not_called()
    assert (
        f"RWKV state recovery request suppressed after decline: reason={reason}"
        in caplog.messages
    )


def test_empty_queue_recovery_is_suppressed_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    monkeypatch.setattr(rwkv_scheduler, "reviewer_queue_order_enabled", lambda _: True)
    build = MagicMock()
    on_done = MagicMock()
    monkeypatch.setattr(rwkv_scheduler, "build_rwkv_state_cache_with_progress", build)

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        assert not rwkv_scheduler.recover_reviewer_queue_state(reviewer, on_done)

    build.assert_not_called()
    on_done.assert_not_called()
    assert (
        "RWKV empty review queue recovery suppressed after decline" in caplog.messages
    )


@pytest.mark.parametrize("resident_ready", [False, True])
def test_post_sync_refresh_skips_cold_state_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    resident_ready: bool,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_resident_state_ready", lambda _mw: resident_ready
    )
    invalidate = MagicMock()
    warm_up = MagicMock(return_value=False)
    on_done = MagicMock()
    monkeypatch.setattr(
        rwkv_scheduler, "_invalidate_reviewer_backend_state", invalidate
    )
    monkeypatch.setattr(rwkv_scheduler, "_warm_up_reviewer_backend", warm_up)

    rwkv_scheduler.refresh_rwkv_state_after_sync(reviewer.mw, on_done)

    on_done.assert_called_once_with()
    assert invalidate.call_count == int(resident_ready)
    assert warm_up.call_count == int(resident_ready)
    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw)


def test_review_scores_use_cache_only_when_declined(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")
    warm_up = MagicMock()
    prepare = MagicMock(return_value=False)
    monkeypatch.setattr(rwkv_scheduler, "_warm_up_reviewer_backend", warm_up)
    monkeypatch.setattr(rwkv_scheduler, "_prepare_reviewer_backend_for_review", prepare)

    rwkv_scheduler._prepare_rwkv_review_scores_for_deck(
        reviewer=reviewer,
        deck_id=100,
        deck_config={},
        reason="overview",
        allow_historical_rebuild=True,
    )

    prepare.assert_called_once_with(reviewer)
    warm_up.assert_not_called()


@pytest.mark.parametrize("recovery_reason", [None, "overview"])
@pytest.mark.parametrize("loading", [False, True])
def test_state_cache_build_clears_declined_only_for_explicit_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recovery_reason: str | None,
    loading: bool,
) -> None:
    mw = SimpleNamespace(_rwkv_state_declined=True, _rwkv_state_cache_loading=loading)
    _attach_progress_taskman(mw)
    warm_up = MagicMock(return_value=False)
    monkeypatch.setattr(rwkv_scheduler, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler.build_rwkv_state_cache_with_progress(
            mw, recovery_reason=recovery_reason
        )

    assert rwkv_scheduler.rwkv_state_declined(mw) is (recovery_reason is not None)
    assert caplog.messages.count(
        "RWKV state decline cleared: explicit build requested"
    ) == (1 if recovery_reason is None else 0)
    assert warm_up.call_count == (0 if loading else 1)


def test_backend_invalidation_preserves_declined(tmp_path: Path) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    reviewer.mw._rwkv_state_cache_recovery_failed = True
    rwkv_scheduler.mark_rwkv_state_declined(reviewer.mw, source="startup prompt")

    rwkv_scheduler._invalidate_reviewer_backend_state(reviewer, reason="deck change")

    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw)
    assert reviewer.mw._rwkv_state_cache_recovery_failed is False


def test_state_cache_restore_still_runs_when_declined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mw = SimpleNamespace(_rwkv_state_declined=True)
    _attach_progress_taskman(mw)
    load = MagicMock(return_value=False)
    monkeypatch.setattr(rwkv_scheduler, "load_rwkv_state_cache", load)

    rwkv_scheduler.load_rwkv_state_cache_with_progress(mw)

    load.assert_called_once()
    assert rwkv_scheduler.rwkv_state_declined(mw)


def test_rwkv_state_cache_build_coalesces_existing_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "warm_up_rwkv_state",
        lambda _mw, **_kwargs: pytest.fail("duplicate build started"),
    )
    mw = SimpleNamespace(_rwkv_state_cache_loading=True)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(mw)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw)


def test_rwkv_state_cache_build_skips_review_retrievability_cache_by_default(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert reviewer.mw.col.rwkv_retrievability_rows == []


@pytest.mark.parametrize("state_ready", [True, False])
def test_manual_cache_build_preserves_historical_predictions(
    monkeypatch, tmp_path, state_ready
) -> None:
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    epoch_path = cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE
    epoch_path.write_text("existing calibration")
    prediction_backend = SimpleNamespace(
        clear_review_retrievability_cache=MagicMock(),
        rebuild_fsrs_review_retrievability_cache=MagicMock(),
    )
    reviewer.mw.col._backend = prediction_backend
    warm_up = MagicMock(return_value=state_ready)
    recompute = MagicMock()
    monkeypatch.setattr(rwkv_scheduler, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(rwkv_scheduler, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda *args, **kwargs: None,
    )

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw, force_rebuild=True)

    assert warm_up.call_args.kwargs["force_rebuild"] is True
    assert warm_up.call_args.kwargs["record_retrievability_cache"] is False
    prediction_backend.clear_review_retrievability_cache.assert_not_called()
    prediction_backend.rebuild_fsrs_review_retrievability_cache.assert_not_called()
    recompute.assert_not_called()
    assert epoch_path.read_text() == "existing calibration"
    assert not rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw)
    assert reviewer.mw._rwkv_state_cache_recovery_failed is not state_ready


@pytest.mark.parametrize("calibration_ready", [True, False])
def test_calibration_preparation_refreshes_both_predictions_without_state_build(
    monkeypatch, tmp_path, calibration_ready
) -> None:
    steps: list[str] = []
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    taskman, progress = _attach_progress_taskman(reviewer.mw)
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    epoch_path = cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE
    epoch_path.write_text("stale")
    reviewer.mw.col._backend = SimpleNamespace(
        clear_review_retrievability_cache=lambda: steps.append("clear"),
        rebuild_fsrs_review_retrievability_cache=lambda: steps.append("fsrs"),
    )

    def recompute(_mw, **_kwargs):
        assert not epoch_path.exists()
        steps.append("rwkv")
        return calibration_ready

    warm_up = MagicMock()
    tooltips: list[str] = []
    monkeypatch.setattr(rwkv_scheduler, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(rwkv_scheduler, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr(
        "aqt.utils.tooltip", lambda text, **kwargs: tooltips.append(text)
    )

    rwkv_scheduler.prepare_rwkv_calibration_data_with_progress(reviewer.mw)

    assert steps == ["clear", "fsrs", "rwkv"]
    warm_up.assert_not_called()
    assert taskman.with_progress_kwargs["title"] == "Calibration Data"
    assert [update["label"] for update in progress] == [
        "Clearing historical prediction caches...",
        "Rebuilding FSRS calibration predictions...",
    ]
    assert tooltips == [
        "Calibration data prepared."
        if calibration_ready
        else "Calibration data could not be prepared."
    ]


def test_calibration_preparation_stops_when_fsrs_rebuild_fails(
    monkeypatch, tmp_path
) -> None:
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    reviewer.mw.col._backend = SimpleNamespace(
        clear_review_retrievability_cache=MagicMock(),
        rebuild_fsrs_review_retrievability_cache=MagicMock(
            side_effect=RuntimeError("FSRS failed")
        ),
    )
    recompute = MagicMock()
    tooltips: list[str] = []
    monkeypatch.setattr(rwkv_scheduler, "recompute_rwkv_calibration_data", recompute)
    monkeypatch.setattr(
        "aqt.utils.tooltip", lambda text, **kwargs: tooltips.append(text)
    )

    rwkv_scheduler.prepare_rwkv_calibration_data_with_progress(reviewer.mw)

    recompute.assert_not_called()
    assert tooltips == ["Calibration data preparation failed."]


def test_rwkv_state_cache_build_warns_when_only_session_state_is_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    tooltips: list[str] = []

    def warm_up(_mw: object, **kwargs: object) -> bool:
        on_error = kwargs.get("on_cache_persistence_error")
        assert callable(on_error)
        on_error(PermissionError("simulated locked cache file"))
        return True

    monkeypatch.setattr(rwkv_scheduler, "warm_up_rwkv_state", warm_up)
    monkeypatch.setattr(
        "aqt.utils.show_warning",
        lambda text, **_kwargs: warnings.append(text),
    )
    monkeypatch.setattr(
        "aqt.utils.tooltip",
        lambda text, **_kwargs: tooltips.append(text),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda *_args, **_kwargs: None,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(reviewer.mw)

    assert tooltips == []
    assert len(warnings) == 1
    assert "ready for this session" in warnings[0]
    assert "simulated locked cache file" in warnings[0]
    assert str(tmp_path / "rwkv-state-cache") in warnings[0]
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False


def test_warmup_keeps_resident_identity_when_cache_write_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    review_id = (42 * 86_400 + 1000) * 1000
    rows = [(review_id, 1, 10, 100, 3, 1234, 1, 5, 2500)]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    expected_history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    def fail_write(_path: Path, _data: bytes) -> None:
        raise OSError("simulated state-cache write failure")

    monkeypatch.setattr(rwkv_scheduler, "_atomic_write", fail_write)
    persistence_errors: list[Exception] = []

    assert (
        rwkv_scheduler._warm_up_reviewer_backend(
            reviewer,
            on_cache_persistence_error=persistence_errors.append,
        )
        is True
    )
    assert len(persistence_errors) == 1
    assert str(persistence_errors[0]) == "simulated state-cache write failure"

    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = rwkv_scheduler._reviewer_backend_warmup_states[warmup_key]
    assert resident_identity == rwkv_scheduler._resident_state_identity(
        expected_history
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0),
        resident_identity,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_read_rwkv_state_cache_metadata",
        lambda _reviewer: pytest.fail(
            "resident identity must not be recovered from stale disk metadata"
        ),
    )
    assert rwkv_scheduler._rwkv_ready_state_cache_history_identity(
        reviewer
    ) == rwkv_scheduler._resident_state_identity(expected_history)


def test_rwkv_state_cache_build_backfills_missing_review_retrievability_cache(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    reviewer.mw.col.rwkv_retrievability_rows.clear()
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        reviewer.mw,
        record_retrievability_cache=True,
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]


def test_rwkv_state_cache_build_backfills_missing_review_cache_when_already_warm(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    reviewer.mw.col.rwkv_retrievability_rows.clear()
    runtime.reviewed.clear()
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        reviewer.mw,
        record_retrievability_cache=True,
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]


@pytest.mark.parametrize("configured", [False, True])
def test_ensure_rwkv_calibration_data_releases_duplicate_history_and_restores_state(
    monkeypatch,
    tmp_path,
    configured,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend if configured else None)
    if not configured:

        def configure():
            if rwkv_scheduler._reviewer_backend is None:
                set_reviewer_backend(backend)
            return True

        monkeypatch.setattr(
            rwkv_scheduler, "configure_reviewer_backend_from_environment", configure
        )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    if configured:
        assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert rwkv_scheduler.rwkv_calibration_data_available(reviewer.mw) is False

    runtime.reviewed.clear()
    histories = []
    original = rwkv_scheduler._historical_rwkv_review_inputs

    def track_history(*args, **kwargs):
        history = original(*args, **kwargs)
        histories.append(weakref.ref(history))
        assert sum(ref() is not None for ref in histories) == 1
        return history

    monkeypatch.setattr(rwkv_scheduler, "_historical_rwkv_review_inputs", track_history)
    assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is True
    assert len(histories) == (1 if configured else 2)
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert backend.cache_snapshot() == before
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    # The availability API also requires the warmed resident-state metadata.
    assert rwkv_scheduler.rwkv_calibration_data_available(reviewer.mw) is configured
    assert {row[4] for row in reviewer.mw.col.rwkv_retrievability_rows} == {
        rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
        rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
    }

    if configured:
        runtime.reviewed.clear()
        assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is True
        assert runtime.reviewed == []


@pytest.mark.parametrize("change", ["generation", "replay", "history", "ignored"])
def test_rwkv_calibration_rejects_history_changed_after_preparation(
    monkeypatch,
    tmp_path,
    change,
) -> None:
    first = (40 * 86_400 + 100) * 1000
    second = (41 * 86_400 + 3700) * 1000
    rows = [
        (first, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw)
    before = backend.cache_snapshot()
    runtime.reviewed.clear()
    original = rwkv_scheduler._historical_rwkv_review_inputs

    def change_after_preparation(*args, **kwargs):
        history = original(*args, **kwargs)
        if change == "generation":
            key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
            with rwkv_scheduler._reviewer_backend_state_lock:
                rwkv_scheduler._reviewer_backend_warmup_generations[key] += 1
        elif change == "replay":
            monkeypatch.setattr(
                rwkv_scheduler,
                "_rwkv_replay_semantics_key",
                lambda *args, **kwargs: "changed",
            )
        else:
            identity = rwkv_scheduler._RwkvHistoryPrefixIdentity(
                history.last_review_id,
                history.review_count + (change == "history"),
                history.history_hash,
            )
            fingerprint = rwkv_scheduler._RwkvHistoricalReviewFingerprint(
                identity,
                (first,) if change == "ignored" else (),
                history.review_count,
                True,
            )
            monkeypatch.setattr(
                rwkv_scheduler,
                "_rwkv_historical_review_fingerprint",
                lambda *args, **kwargs: fingerprint,
            )
        return history

    monkeypatch.setattr(
        rwkv_scheduler, "_historical_rwkv_review_inputs", change_after_preparation
    )
    assert rwkv_scheduler.ensure_rwkv_calibration_data(reviewer.mw) is False
    assert runtime.reviewed == []
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert backend.cache_snapshot() == before


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_rwkv_calibration_recompute_stashes_resident_state_in_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spill_to_file: bool,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _StashingResidentCacheRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    snapshot_count = runtime.snapshot_count
    replay_count = len(runtime.return_snapshot_flags)
    releases: list[bool] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_release_rwkv_free_memory",
        lambda: releases.append(runtime.stashed is None),
    )

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True

    assert releases == [True]
    assert len(runtime.return_snapshot_flags) == replay_count + 1
    assert runtime.stash_count == 1
    assert runtime.stashed is None
    assert runtime.snapshot_count == snapshot_count
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before
    if spill_to_file:
        assert isinstance(runtime, _SpillingResidentCacheRuntime)
        cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
        assert cache_dir is not None
        assert runtime.spill_path == cache_dir / "stash-spill.bin"
        assert runtime.spill_path is not None
        assert not runtime.spill_path.exists()


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_rwkv_calibration_recompute_restores_stashed_state_when_replay_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spill_to_file: bool,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _FailingReplayStashingRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    before = backend.cache_snapshot()
    runtime.fail_replays = True
    releases: list[bool] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_release_rwkv_free_memory",
        lambda: releases.append(runtime.stashed is None),
    )

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is False

    assert releases == [True]
    assert runtime.stash_count == 1
    assert runtime.stashed is None
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before
    if spill_to_file:
        assert isinstance(runtime, _SpillingResidentCacheRuntime)
        assert runtime.spill_path is not None
        assert not runtime.spill_path.exists()


def test_rwkv_calibration_recovers_after_stash_restore_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [(first_review, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    runtime.fail_restores = True

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is False

    assert runtime.stashed is None
    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert runtime.spill_path is not None
    assert not runtime.spill_path.exists()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._reviewer_backend_revalidation_candidates
    assert key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations

    rows.append((second_review, 2, 20, 100, 3, 2345, 2, 5, 2400))
    runtime.fail_restores = False
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
    before = backend.cache_snapshot()
    assert before.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw)
    assert runtime.stash_count == 2
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not runtime.spill_path.exists()


def test_rwkv_calibration_recompute_uses_fsrs_validation_folds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_active_fsrs_validation_fold_indices",
        lambda _reviewer, *, last_review_id: {first_review: 3},
    )

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True
    cache_rows = {
        review_id: (sample_role, fold_index)
        for review_id, _prediction, _source, _updated_at, sample_role, fold_index in (
            reviewer.mw.col.rwkv_retrievability_rows
        )
    }
    assert cache_rows == {
        first_review: (
            rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
            3,
        ),
        second_review: (
            rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
            -1,
        ),
    }


def test_rwkv_calibration_recompute_prunes_superseded_rows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    deleted_review, legacy_review, answered_review = 7, 8, 9
    reviewer.mw.col.rwkv_retrievability_rows[:] = [
        (deleted_review, 0.4, "rwkv_calibration_recompute", 0, "test_fold", 1),
        (legacy_review, 0.5, "rwkv_calibration_train", 0, "final_fit", -1),
        (answered_review, 0.6, "rwkv_review", 0, "post_optimization", -1),
    ]

    assert rwkv_scheduler.recompute_rwkv_calibration_data(reviewer.mw) is True

    remaining = {
        review_id: source
        for review_id, _prediction, source, _updated_at, _role, _fold in (
            reviewer.mw.col.rwkv_retrievability_rows
        )
    }
    assert remaining == {
        answered_review: "rwkv_review",
        first_review: "rwkv_calibration_recompute",
        second_review: "rwkv_calibration_recompute",
    }


def test_rwkv_calibration_epoch_follows_state_cache_lineage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    cache_dir = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir()
    metadata: dict[str, object] = {
        "collection": {"created": 1},
        "model": {"model": "test"},
        "replayKey": "replay",
        "presetReplaySemantics": 3,
        "dynamicPresetReplay": False,
        "storeGeneration": "generation-1",
        "snapshotSegmentId": 2,
        "snapshotHistoryHash": "a" * 64,
        "lastReviewId": 5,
    }

    def write_metadata(**changes: object) -> None:
        (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
            json.dumps({**metadata, **changes})
        )

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)))
    )
    write_metadata()
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is True

    # New answers extend the delta log without changing the lineage.
    write_metadata(lastReviewId=9)
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is True
    # A recovery writes a new segment and a rebuild a new store.
    write_metadata(snapshotSegmentId=3)
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    write_metadata(storeGeneration="generation-2")
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    # Ignored reviews make the state differ from the full replayed history.
    write_metadata(ignoredReviewIds=[4])
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is False
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))
    assert not (cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE).exists()


def test_rwkv_calibration_availability_rejects_rebuilt_state_with_old_predictions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    metadata: dict[str, object] = {
        "storeGeneration": "original",
        "snapshotSegmentId": 2,
        "model": {"model": "test"},
        "lastReviewId": 3000,
        "reviewCount": 3,
    }
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_read_rwkv_state_cache_metadata", lambda _reviewer: metadata
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_retrievability_cache_complete",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_calibration_test_folds_match_fsrs",
        lambda *_args, **_kwargs: True,
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            col=SimpleNamespace(db=SimpleNamespace(scalar=lambda *_args: 1)),
        )
    )
    (tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR).mkdir()
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, cast(Any, None))

    assert rwkv_scheduler._rwkv_calibration_data_available(reviewer) is True
    metadata["storeGeneration"] = "rebuilt"
    assert rwkv_scheduler._rwkv_calibration_data_available(reviewer) is False


def test_rwkv_calibration_realign_relabels_existing_predictions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        (1, 0.5, "final_fit", -1),
        (2, 0.25, "final_fit", -1),
        (3, 0.75, "test_fold", 1),
    ]
    written: list[tuple[object, ...]] = []
    pruned: list[list[tuple[object, ...]]] = []

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self, *, source: str, rows: Sequence[Any]
        ) -> None:
            written.extend(
                (source, row.revlog_id, row.prediction, row.sample_role, row.fold_index)
                for row in rows
            )

        def prune_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            keep: Sequence[Any],
            superseded_sources: Sequence[str],
        ) -> int:
            pruned.append(
                sorted((key.revlog_id, key.sample_role, key.fold_index) for key in keep)
            )
            return 0

    collection = SimpleNamespace(
        _backend=Backend(),
        db=SimpleNamespace(all=lambda _sql, *_args: list(rows)),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    answer = SimpleNamespace(ease=3)
    history = SimpleNamespace(review_ids=[1, 2, 3], reviews=[answer, answer, answer])
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_calibration_data_available",
        lambda _reviewer, *, history: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_calibration_fold_role_maps",
        lambda _reviewer, _history: (
            {1: "test_fold", 2: "final_fit", 3: "test_fold"},
            {1: 0, 3: 1},
        ),
    )

    assert rwkv_scheduler._realign_rwkv_calibration_data(reviewer, cast(Any, history))
    # Only review 1 changed role; its prediction is reused, not replayed.
    assert written == [("rwkv_calibration_recompute", 1, 0.5, "test_fold", 0)]
    assert pruned == [[(1, "test_fold", 0), (2, "final_fit", -1), (3, "test_fold", 1)]]

    written.clear()
    pruned.clear()
    history.review_ids.append(4)
    history.reviews.append(answer)
    # An answer without a prediction needs the full recompute instead.
    assert not rwkv_scheduler._realign_rwkv_calibration_data(
        reviewer, cast(Any, history)
    )
    assert written == []
    assert pruned == []


def test_rwkv_answered_review_retrievability_queries_pre_answer_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=4000,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "rwkv_review_identity",
        lambda _reviewer, _card: review_input.identity,
    )
    monkeypatch.setattr(
        rwkv_scheduler, "rwkv_review_input", lambda **_kwargs: review_input
    )

    assert backend.answered_review_retrievability(
        reviewer=object(), card=object(), ease=3
    ) == pytest.approx(0.45)
    # Querying never applies the answer to the recurrent state.
    assert runtime.reviewed == []


def test_rwkv_answer_calibration_prediction_records_only_in_current_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[tuple[str, int, float]] = []

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self, *, source: str, rows: Sequence[Any]
        ) -> None:
            written.extend((source, row.revlog_id, row.prediction) for row in rows)

    collection = SimpleNamespace(
        _backend=Backend(),
        db=SimpleNamespace(scalar=lambda _sql, card_id: 70 + card_id),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    card = SimpleNamespace(id=7)
    predictor = SimpleNamespace(
        answered_review_retrievability=lambda **_kwargs: 0.5,
    )
    epoch_current = [False]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_calibration_epoch_current",
        lambda _reviewer: epoch_current[0],
    )

    assert (
        rwkv_scheduler._rwkv_answer_calibration_prediction(reviewer, predictor, card, 3)
        is None
    )
    epoch_current[0] = True
    prediction = rwkv_scheduler._rwkv_answer_calibration_prediction(
        reviewer, predictor, card, 3
    )
    assert prediction == 0.5
    rwkv_scheduler._record_rwkv_answer_calibration_prediction(reviewer, card, 0.5)
    # The answer's own revlog row, under the recompute source.
    assert written == [("rwkv_calibration_recompute", 77, 0.5)]


def test_rwkv_calibration_fold_roles_fall_back_to_chronological_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(10)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_active_fsrs_validation_fold_indices",
        lambda _reviewer, *, last_review_id: None,
    )

    sample_roles, fold_indices = rwkv_scheduler._rwkv_calibration_fold_role_maps(
        object(),
        history,
    )

    assert [sample_roles[review_id] for review_id in history.review_ids] == [
        *[rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT] * 7,
        *[rwkv_scheduler._RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD] * 3,
    ]
    assert [fold_indices[review_id] for review_id in history.review_ids] == [
        *[-1] * 7,
        *[0] * 3,
    ]


def test_rwkv_calibration_alignment_rejects_legacy_fold_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler,
        "_active_fsrs_validation_fold_indices",
        lambda _reviewer, *, last_review_id: {1_000: 3},
    )

    class DB:
        def all(self, _sql: str, _last_review_id: int) -> list[tuple[int, int]]:
            return [(1_000, 0)]

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    assert (
        rwkv_scheduler._rwkv_calibration_test_folds_match_fsrs(
            reviewer,
            last_review_id=1_000,
        )
        is False
    )


def test_active_fsrs_validation_folds_follow_graph_role_precedence() -> None:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
create table search_stats_fsrs_review_retrievability (
  revlog_id integer not null,
  prediction real not null,
  source text not null,
  updated_at integer not null,
  sample_role text not null,
  fold_index integer not null
)
"""
    )
    connection.executemany(
        """
insert into search_stats_fsrs_review_retrievability
  (revlog_id, prediction, source, updated_at, sample_role, fold_index)
values (?, 0.5, 'test', ?, ?, ?)
""",
        [
            (1_000, 10, "final_fit", -1),
            (1_000, 10, "validation_fold", 2),
            (2_000, 10, "validation_fold", 3),
            (2_000, 11, "post_optimization", -1),
            (3_000, 12, "validation_fold", 4),
            (4_000, 13, "validation_fold", 1),
        ],
    )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[int, int]]:
            return cast(list[tuple[int, int]], connection.execute(sql, args).fetchall())

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    assert rwkv_scheduler._active_fsrs_validation_fold_indices(
        reviewer,
        last_review_id=3_000,
    ) == {1_000: 2, 3_000: 4}


def test_rwkv_state_cache_build_satisfies_sse_explicit_revlog_contract(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
            require_retrievability_cache=True,
        )
        is True
    )

    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review],
    ) == {
        "column": "search_stats_rwkv_review_retrievability",
        "data": [
            (first_review, pytest.approx(0.45)),
            (second_review, pytest.approx(0.45)),
        ],
    }
    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review + 1],
    ) == {"column": None, "data": []}


def test_srs_benchmark_state_cache_build_satisfies_sse_explicit_revlog_contract(
    monkeypatch,
    tmp_path,
) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> object:
            self.answer_rows.append(row)
            return object()

    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    process = Process()
    set_reviewer_backend(SrsBenchmarkRwkvReviewerBackend(process=process))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
            require_retrievability_cache=True,
        )
        is True
    )

    assert [row["rating"] for row in process.query_rows] == [1, 1]
    assert [row["rating"] for row in process.answer_rows] == [2, 3]
    assert process.query_rows[0]["elapsed_seconds"] > 0
    assert process.answer_rows[0]["elapsed_days"] == -1
    assert process.answer_rows[0]["elapsed_seconds"] == -1
    assert _rwkv_sse_harness_review_retrievability(
        reviewer.mw.col,
        [first_review, second_review],
    ) == {
        "column": "search_stats_rwkv_review_retrievability",
        "data": [
            (first_review, pytest.approx(0.72)),
            (second_review, pytest.approx(0.72)),
        ],
    }


def test_rwkv_state_cache_force_rebuild_replays_full_history(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]

    runtime.reviewed.clear()
    assert rwkv_scheduler.warm_up_rwkv_state(reviewer.mw) is True
    assert runtime.reviewed == []

    assert (
        rwkv_scheduler.warm_up_rwkv_state(
            reviewer.mw,
            force_rebuild=True,
        )
        is True
    )

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert runtime.restored_cache_states[-1] == b"runtime-cache"
    assert reviewer.mw.col.rwkv_retrievability_rows == []


def test_stateful_backend_uses_runtime_bulk_warmup_for_empty_state() -> None:
    class BulkWarmUpRuntime:
        def __init__(self) -> None:
            self.reviews: list[RwkvReviewInput] = []

        def warm_up_reviews(
            self,
            reviews: list[RwkvReviewInput],
            *,
            review_ids: list[int] | None,
            prediction_recorder: Any,
            progress: Any,
        ) -> RwkvBackendCacheSnapshot:
            self.reviews = list(reviews)
            if prediction_recorder is not None and review_ids is not None:
                prediction_recorder(review_ids[0], 0.31)
                prediction_recorder(review_ids[1], 0.42)
            if progress is not None:
                progress(RwkvWarmUpProgress(processed_reviews=2, total_reviews=2))

            return RwkvBackendCacheSnapshot(
                card_states={1: b"card-1", 2: b"card-2"},
                note_states={10: b"note-10", 20: b"note-20"},
                deck_states={100: b"deck-100"},
                preset_states={1000: b"preset-1000"},
                global_state=b"global",
                runtime_state=b"runtime",
            )

        def review(self, **kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up should replace per-review replay")

    first = RwkvReviewInput(
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        is_query=False,
        ease=2,
        duration_millis=1234,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=4,
        ease_factor=2500,
        reps=5,
        lapses=1,
        day_offset=42,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=7,
        current_elapsed_seconds=604800,
    )
    second = RwkvReviewInput(
        identity=RwkvReviewIdentity(card_id=2, note_id=20, deck_id=100, preset_id=1000),
        is_query=False,
        ease=3,
        duration_millis=2345,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=5,
        ease_factor=2400,
        reps=6,
        lapses=1,
        day_offset=43,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=8,
        current_elapsed_seconds=691200,
    )
    runtime = BulkWarmUpRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    recorded: list[tuple[int, float]] = []
    progress_updates: list[RwkvWarmUpProgress] = []

    backend.warm_up(
        [first, second],
        review_ids=[101, 102],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        progress=progress_updates.append,
    )

    snapshot = backend.cache_snapshot()
    assert runtime.reviews == [first, second]
    assert recorded == [(101, 0.31), (102, 0.42)]
    assert snapshot.card_states == {1: b"card-1", 2: b"card-2"}
    assert snapshot.note_states == {10: b"note-10", 20: b"note-20"}
    assert snapshot.deck_states == {100: b"deck-100"}
    assert snapshot.preset_states == {1000: b"preset-1000"}
    assert snapshot.global_state == b"global"
    assert snapshot.runtime_state is None
    assert progress_updates[-1] == RwkvWarmUpProgress(
        processed_reviews=2,
        total_reviews=2,
    )


def test_stateful_backend_keeps_resident_runtime_state_out_of_python() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviews = [
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        _warm_up_review_input(card_id=2, note_id=20, ease=3),
    ]

    backend.warm_up(reviews)

    assert runtime.return_snapshot_flags == [False]
    assert backend._card_states == {}
    assert backend._note_states == {}
    assert backend._deck_states == {}
    assert backend._preset_states == {}
    assert backend._global_state is None
    snapshot = backend.cache_snapshot()
    assert snapshot.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert snapshot.note_states == {10: b"note-10-2", 20: b"note-20-3"}
    assert snapshot.global_state == b"global-2"


def test_stateful_backend_records_final_warmup_checkpoint() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviews = [
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        _warm_up_review_input(card_id=2, note_id=20, ease=3),
    ]
    recorded: list[int] = []

    backend.warm_up(
        reviews,
        snapshot_after_reviews=[1, len(reviews)],
        snapshot_recorder=lambda review_count, _snapshot: recorded.append(review_count),
    )

    assert recorded == [1, 2]


def test_stateful_backend_continues_resident_state_after_cache_restore() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    restored = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1-2"},
        note_states={10: b"note-10-2"},
        deck_states={100: b"deck-100-2"},
        preset_states={1000: b"preset-1000-2"},
        global_state=b"global-1",
        runtime_state=b"runtime",
    )

    backend.restore_cache_snapshot(restored)
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=3)])

    assert runtime.reset_count == 0
    snapshot = backend.cache_snapshot()
    assert snapshot.card_states == {1: b"card-1-2", 2: b"card-2-3"}
    assert snapshot.global_state == b"global-2"
    assert backend._card_states == {}


def test_stateful_backend_answer_and_undo_restore_resident_runtime_state() -> None:
    runtime = _ResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()

    counter.set(1)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    assert backend.cache_snapshot().card_states[1] == b"card-1-3"

    assert backend.answer_undone(1, 2) == 1
    assert backend.cache_snapshot() == before
    assert backend._card_states == {}


@pytest.mark.parametrize("spill_to_file", [False, True])
def test_stateful_backend_keeps_undo_history_across_state_stash(
    tmp_path: Path, spill_to_file: bool
) -> None:
    runtime = (
        _SpillingResidentCacheRuntime()
        if spill_to_file
        else _StashingResidentCacheRuntime()
    )
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    counter.set(1)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )
    answered = backend.cache_snapshot()

    counter.set(2)
    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=2345),
        ease=4,
    )
    second_answered = backend.cache_snapshot()
    assert backend.answer_undone(2, 3) == 2
    assert backend.cache_snapshot() == answered
    undo_frames = tuple(backend._undo_frames)
    redo_frames = tuple(backend._redo_frames)

    stashed = backend.stash_cache_snapshot(
        cache_dir=tmp_path if spill_to_file else None
    )
    assert backend.has_resident_state() is False
    assert backend.answer_undone(1, 2) is None
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    backend.restore_stashed_cache_snapshot(stashed)

    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == answered
    assert tuple(backend._undo_frames) == undo_frames
    assert tuple(backend._redo_frames) == redo_frames
    assert backend.answer_redone(3, 4) == 2
    assert backend.cache_snapshot() == second_answered
    assert backend.answer_undone(4, 5) == 2
    assert backend.cache_snapshot() == answered
    assert backend.answer_undone(1, 2) == 1
    assert backend.cache_snapshot() == before


def test_stateful_backend_stash_puts_state_back_when_reset_fails() -> None:
    runtime = _FailingResetStashingRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    runtime.fail_resets = True

    with pytest.raises(RuntimeError, match="reset failed"):
        backend.stash_cache_snapshot()

    assert runtime.stashed is None
    assert backend.has_resident_state() is True
    assert backend.cache_snapshot() == before


@pytest.mark.parametrize(
    "fallback", ["no_directory", "unsupported", "write_error", "unlink_error"]
)
def test_stateful_backend_stash_falls_back_to_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fallback: str,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    path = tmp_path / "stash-spill.bin"
    if fallback == "unsupported":
        monkeypatch.setattr(runtime, "supports_warm_up_state_spill", lambda: False)
    elif fallback == "write_error":
        runtime.fail_spills = True
    elif fallback == "unlink_error":
        path.mkdir()

    stashed = backend.stash_cache_snapshot(
        cache_dir=None if fallback == "no_directory" else tmp_path
    )
    assert runtime.spill_path is None
    assert runtime.stash_count == 1
    assert backend.has_resident_state() is False
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    if fallback in ("write_error", "unlink_error"):
        assert "using in-memory stash" in caplog.text


def test_stateful_backend_spill_stash_discards_state_when_restore_fails(
    tmp_path: Path,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    empty = RwkvStatefulReviewerBackend(_ResidentCacheRuntime()).cache_snapshot()
    path = tmp_path / "stash-spill.bin"
    path.write_bytes(b"stale")
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    assert path.read_bytes() == b"resident-state"
    assert runtime.spill_path == path
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    runtime.fail_restores = True

    with pytest.raises(RuntimeError, match="restore failed"):
        backend.restore_stashed_cache_snapshot(stashed)
    assert runtime.stashed is None
    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    assert not path.exists()

    runtime.fail_restores = False
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend._stashed_cache_snapshot is None
    assert not path.exists()


@pytest.mark.parametrize("restore_fails", [False, True])
def test_stateful_backend_spill_stash_restores_state_when_reset_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restore_fails: bool,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    runtime.fail_restores = restore_fails

    def fail_reset() -> None:
        raise RuntimeError("reset failed")

    monkeypatch.setattr(runtime, "reset_warm_up_state", fail_reset)
    with pytest.raises(
        RuntimeError, match="restore failed" if restore_fails else "reset failed"
    ):
        backend.stash_cache_snapshot(cache_dir=tmp_path)
    if restore_fails:
        assert backend._stashed_cache_snapshot is None
        assert backend.has_resident_state() is False
    else:
        assert backend.has_resident_state() is True
        assert backend.cache_snapshot() == before
    assert runtime.stashed is None
    assert not (tmp_path / "stash-spill.bin").exists()


def test_embedded_backend_spill_stash_round_trip(tmp_path: Path) -> None:
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    model = Path(__file__).parents[1] / "aqt/rwkv_inference/sm40v2/weights.f32.bin"
    backend = EmbeddedRwkvReviewerBackend(model_path=model)
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    path = tmp_path / "stash-spill.bin"
    assert path.exists()
    assert backend.has_resident_state() is False
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not path.exists()


@pytest.mark.parametrize("spill_failure", ["corrupt", "missing"])
def test_embedded_backend_discards_spill_stash_when_restore_fails(
    tmp_path: Path, spill_failure: str
) -> None:
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    model = Path(__file__).parents[1] / "aqt/rwkv_inference/sm40v2/weights.f32.bin"
    backend = EmbeddedRwkvReviewerBackend(model_path=model)
    empty = backend.cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    path = tmp_path / "stash-spill.bin"
    if spill_failure == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt")

    with pytest.raises(Exception):
        backend.restore_stashed_cache_snapshot(stashed)

    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    assert not path.exists()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    before = backend.cache_snapshot()
    stashed = backend.stash_cache_snapshot(cache_dir=tmp_path)
    backend.restore_stashed_cache_snapshot(stashed)
    assert backend.cache_snapshot() == before
    assert backend.has_resident_state() is True
    assert not path.exists()


@pytest.mark.parametrize("stash_active", [False, True])
@pytest.mark.parametrize("force_rebuild", [False, True])
def test_reviewer_warm_up_deletes_spill_only_without_active_stash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stash_active: bool,
    force_rebuild: bool,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    rows = [((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_ResidentCacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    backend = RwkvStatefulReviewerBackend(_SpillingResidentCacheRuntime())
    set_reviewer_backend(backend)
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    path = cache_dir / "stash-spill.bin"
    if stash_active:
        backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
        stashed = backend.stash_cache_snapshot(cache_dir=cache_dir)
    else:
        path.write_bytes(b"stale")

    assert rwkv_scheduler._warm_up_reviewer_backend(
        reviewer, force_rebuild=force_rebuild
    )

    assert path.exists() is stash_active
    if stash_active:
        assert path.read_bytes() == b"resident-state"
        backend.restore_stashed_cache_snapshot(stashed)


@pytest.mark.parametrize("discard", ["unavailable", "fails"])
def test_stateful_backend_invalidates_stash_when_discard_is_unavailable_or_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    discard: str,
) -> None:
    runtime = _SpillingResidentCacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    empty = backend.cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=1, note_id=10, ease=2)])
    stashed = backend.stash_cache_snapshot()
    backend.warm_up([_warm_up_review_input(card_id=2, note_id=20, ease=4)])
    runtime.fail_restores = True

    def fail_discard() -> None:
        raise RuntimeError("discard failed")

    monkeypatch.setattr(
        runtime,
        "discard_stashed_warm_up_state",
        None if discard == "unavailable" else fail_discard,
    )

    with pytest.raises(RuntimeError, match="restore failed"):
        backend.restore_stashed_cache_snapshot(stashed)

    assert backend._stashed_cache_snapshot is None
    assert backend.has_resident_state() is False
    assert backend.cache_snapshot() == empty
    if discard == "fails":
        assert "failed to discard RWKV resident state stash" in caplog.text


def test_reviewer_warm_up_logs_spill_delete_error_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    cache_dir = rwkv_scheduler._rwkv_state_cache_dir(reviewer)
    assert cache_dir is not None
    (cache_dir / "stash-spill.bin").mkdir(parents=True)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)

    assert "failed to delete stale RWKV state spill" in caplog.text


def test_warmup_capable_backend_records_review_retrievability_cache(tmp_path) -> None:
    class Backend:
        def warm_up(
            self,
            reviews: list[RwkvReviewInput],
            *,
            review_ids: list[int] | None = None,
            prediction_recorder: Any = None,
            progress: Any = None,
        ) -> None:
            assert [review.identity.card_id for review in reviews] == [1, 2]
            if prediction_recorder is not None and review_ids is not None:
                prediction_recorder(review_ids[0], 0.21)
                prediction_recorder(review_ids[1], 0.32)
            if progress is not None:
                progress(RwkvWarmUpProgress(processed_reviews=2, total_reviews=2))

    backend = Backend()
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    progress_labels: list[str] = []

    rwkv_scheduler._warm_up_rwkv_reviews(
        reviewer,
        backend,
        backend.warm_up,
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        review_ids=[101, 102],
        progress=lambda label, value, max_value: progress_labels.append(label),
        label="Building RWKV state cache",
    )

    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (101, pytest.approx(0.21), "rwkv_state_cache_build"),
        (102, pytest.approx(0.32), "rwkv_state_cache_build"),
    ]
    assert any(
        label.startswith("Building RWKV state cache: 2/2 reviews")
        for label in progress_labels
    )


def test_state_cache_build_skips_prediction_metadata_without_cache_rows(
    tmp_path,
) -> None:
    class Backend:
        def warm_up(
            self,
            reviews: list[RwkvReviewInput],
            **kwargs: object,
        ) -> None:
            assert len(reviews) == 2
            assert kwargs.get("prediction_recorder") is None

    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    backend = Backend()

    rwkv_scheduler._warm_up_rwkv_reviews(
        reviewer,
        backend,
        backend.warm_up,
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        review_ids=[101, 102],
        progress=None,
        label="Building RWKV state cache",
        record_retrievability_cache=False,
    )


def test_embedded_warmup_batches_prediction_recording() -> None:
    from aqt.rwkv_srs_benchmark import _record_warm_up_predictions

    class Recorder:
        def __call__(self, review_id: int, retrievability: float) -> None:
            pytest.fail("batch-capable recorder should not be called per prediction")

        def record_many(self, rows: list[tuple[int, float]]) -> None:
            self.rows.append(rows)

        def __init__(self) -> None:
            self.rows: list[list[tuple[int, float]]] = []

    recorder = Recorder()
    _record_warm_up_predictions(
        recorder,
        [101, 102, 103, 104],
        1,
        [(0, 0.21), (2, 0.43), (9, 0.99)],
    )

    assert recorder.rows == [[(102, 0.21), (104, 0.43)]]


def test_startup_loads_usable_rwkv_state_cache_with_progress(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    prewarm_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda _reviewer, **kwargs: prewarm_calls.append(kwargs),
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    taskman, progress_updates = _attach_progress_taskman(reviewer.mw)
    history_builds = 0
    build_history = rwkv_scheduler._historical_rwkv_review_inputs

    def counted_history_build(*args: object, **kwargs: object) -> object:
        nonlocal history_builds
        history_builds += 1
        return build_history(*args, **kwargs)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_historical_rwkv_review_inputs",
        counted_history_build,
    )

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert taskman.with_progress_kwargs is not None
    assert taskman.with_progress_kwargs["label"] == "Loading RWKV state cache..."
    assert taskman.with_progress_kwargs["immediate"] is True
    assert taskman.with_progress_kwargs["uses_collection"] is True
    assert taskman.with_progress_kwargs["title"] == "RWKV State Cache"
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    assert restored_runtime.reviewed == []
    assert prewarm_calls == [
        {
            "reason": "startup cache load",
            "include_parent_scope": False,
        }
    ]
    assert rwkv_scheduler.rwkv_state_cache_loading(reviewer.mw) is False
    assert history_builds == 1
    assert any(
        update["label"] == "Loading new RWKV reviews..." for update in progress_updates
    )


def test_deck_browser_counts_wait_for_startup_cache_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[tuple[int, object | None]] = []
    completed: list[bool] = []
    refreshes: list[str] = []
    timers: list[Callable[[], None]] = []
    prewarm_calls: list[int] = []

    class Taskman:
        progress_task: Callable[[], bool] | None = None
        progress_done: Callable[[Future[bool]], None] | None = None

        def run_on_main(self, callback: Callable[[], None]) -> None:
            callback()

        def with_progress(
            self,
            task: Callable[[], bool],
            on_done: Callable[[Future[bool]], None],
            **_kwargs: object,
        ) -> None:
            self.progress_task = task
            self.progress_done = on_done

        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as exc:
                future.set_exception(exc)
            on_done(future)

    taskman = Taskman()
    mw = SimpleNamespace(
        taskman=taskman,
        state="deckBrowser",
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
        onRefreshTimer=lambda: refreshes.append("refresh"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "load_rwkv_state_cache",
        lambda _mw, *, progress=None: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_score_prewarm_work_for_deck",
        lambda _reviewer, *, deck_id, **kwargs: prewarm_calls.append(deck_id),
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(mw)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: True,
        on_update=lambda deck_id, tree: updates.append((deck_id, tree)),
        on_done=completed.append,
    )
    assert updates == []
    assert completed == []
    assert len(timers) == 1
    assert prewarm_calls == []

    assert taskman.progress_task is not None
    assert taskman.progress_done is not None
    future: Future[bool] = Future()
    future.set_result(taskman.progress_task())
    taskman.progress_done(future)

    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False
    assert refreshes == ["refresh"]
    timers.pop()()
    assert prewarm_calls == [10]
    assert completed == [True]


def test_startup_load_skips_full_cache_preflight(monkeypatch) -> None:
    config_reads = 0
    load_calls: list[tuple[object, bool]] = []

    class Decks:
        def all_config(self) -> list[dict[str, object]]:
            nonlocal config_reads
            config_reads += 1
            return [
                {
                    "rwkvReviewEnabled": True,
                    "rwkvReviewDynamicPresetReplay": True,
                }
            ]

    monkeypatch.setattr(
        rwkv_scheduler,
        "rwkv_state_cache_usable",
        lambda *_args, **_kwargs: pytest.fail(
            "startup load must not run a separate full validation"
        ),
    )

    def load(
        mw: object,
        *,
        prompt_if_unavailable: bool = False,
    ) -> None:
        load_calls.append((mw, prompt_if_unavailable))

    monkeypatch.setattr(
        rwkv_scheduler,
        "load_rwkv_state_cache_with_progress",
        load,
    )
    mw = SimpleNamespace(col=SimpleNamespace(decks=Decks()))

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(mw)

    assert config_reads == 1
    assert load_calls == [(mw, True)]


def test_startup_cache_load_can_wait_until_after_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    mw = SimpleNamespace()

    monkeypatch.setattr(
        rwkv_scheduler,
        "_invalidate_reviewer_backend_runtime_state_for_profile_open",
        lambda: events.append("invalidate"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: rwkv_scheduler._RwkvCollectionConfigState(True, False),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "load_rwkv_state_cache_with_progress",
        lambda _mw, *, prompt_if_unavailable=False: events.append(
            f"load:{prompt_if_unavailable}"
        ),
    )

    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert events == ["invalidate"]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True

    events.append("sync")
    rwkv_scheduler.finish_rwkv_state_cache_startup(mw)

    assert events == ["invalidate", "sync", "load:True"]


def test_disabled_rwkv_clears_deferred_startup_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completions: list[bool] = []
    mw = SimpleNamespace(_rwkv_state_cache_completion_callbacks=[completions.append])
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_collection_config_state",
        lambda _reviewer: rwkv_scheduler._RwkvCollectionConfigState(False, False),
    )

    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is True

    rwkv_scheduler.finish_rwkv_state_cache_startup(mw)
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False
    assert completions == [False]


def test_startup_load_launch_failure_prompts_for_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[object] = []

    class Taskman:
        def run_on_main(self, callback: Callable[[], None]) -> None:
            callback()

        def with_progress(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated launch failure")

    mw = SimpleNamespace(taskman=Taskman())
    monkeypatch.setattr(
        rwkv_scheduler,
        "_show_rwkv_state_cache_prompt",
        prompts.append,
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )

    assert prompts == [mw]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False


def test_startup_cache_miss_prompts_before_refreshing_active_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    mw = SimpleNamespace(
        state="overview",
        onRefreshTimer=lambda: events.append("refresh"),
    )
    _attach_progress_taskman(mw)
    monkeypatch.setattr(
        rwkv_scheduler,
        "load_rwkv_state_cache",
        lambda _mw, *, progress=None: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_show_rwkv_state_cache_prompt",
        lambda _mw: events.append("prompt"),
    )

    rwkv_scheduler.load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )

    assert events == ["prompt"]
    assert rwkv_scheduler.rwkv_state_cache_loading(mw) is False


def test_stale_startup_prompt_choice_does_not_rebuild_ready_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    prompt_callbacks: list[Callable[[int], None]] = []
    build_calls: list[dict[str, object]] = []

    def ask_user_dialog(_text: str, **kwargs: object) -> None:
        callback = kwargs["callback"]
        assert callable(callback)
        prompt_callbacks.append(callback)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)
    monkeypatch.setattr(
        rwkv_scheduler,
        "build_rwkv_state_cache_with_progress",
        lambda _mw, **kwargs: build_calls.append(kwargs),
    )

    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler._show_rwkv_state_cache_prompt(reviewer.mw)

    assert len(prompt_callbacks) == 1
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    with rwkv_scheduler._reviewer_backend_state_lock:
        rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    prompt_callbacks[0](1)

    assert build_calls == []


@pytest.mark.parametrize(
    "choice,resident_ready", [(0, False), (1, False), (2, False), (2, True)]
)
def test_startup_prompt_records_declined_only_for_cold_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    choice: int,
    resident_ready: bool,
) -> None:
    prompt = MagicMock()
    build = MagicMock()
    monkeypatch.setattr("aqt.utils.ask_user_dialog", prompt)
    monkeypatch.setattr(rwkv_scheduler, "build_rwkv_state_cache_with_progress", build)
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    _attach_progress_taskman(reviewer.mw)
    assert not rwkv_scheduler.rwkv_state_declined(reviewer.mw)
    assert not rwkv_scheduler.rwkv_state_declined(None)
    rwkv_scheduler._show_rwkv_state_cache_prompt(reviewer.mw)
    callback = prompt.call_args.kwargs["callback"]
    if resident_ready:
        key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert key is not None
        rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        callback(choice)
        if choice == 2:
            callback(choice)

    declined = choice == 2 and not resident_ready
    assert rwkv_scheduler.rwkv_state_declined(reviewer.mw) is declined
    assert caplog.messages == (
        ["RWKV state declined for this session: source=startup prompt"]
        if declined
        else []
    )
    if choice in (0, 1):
        build.assert_called_once_with(
            reviewer.mw, record_retrievability_cache=choice == 1
        )
    else:
        build.assert_not_called()


def test_startup_resets_declined_silently(caplog: pytest.LogCaptureFixture) -> None:
    mw = SimpleNamespace(_rwkv_state_declined=True)

    with caplog.at_level("INFO", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler.begin_rwkv_state_cache_startup(mw)

    assert not rwkv_scheduler.rwkv_state_declined(mw)
    assert "RWKV state decline cleared: explicit build requested" not in caplog.messages


def test_startup_prompt_can_build_rwkv_state_cache_only(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    prompt_calls: list[dict[str, object]] = []

    def ask_user_dialog(text: str, **kwargs: object) -> None:
        assert "state cache" in text
        prompt_calls.append(kwargs)
        callback = kwargs["callback"]
        assert callable(callback)
        callback(0)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    taskman, _progress_updates = _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert len(prompt_calls) == 1
    assert prompt_calls[0]["default_button"] == 1
    assert prompt_calls[0]["title"] == "RWKV State Cache"
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert reviewer.mw.col.rwkv_retrievability_rows == []
    assert taskman.with_progress_kwargs is not None


def test_startup_prompt_can_build_rwkv_state_cache_with_calibration_data(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)

    def ask_user_dialog(text: str, **kwargs: object) -> None:
        assert "state cache" in text
        callback = kwargs["callback"]
        assert callable(callback)
        callback(1)

    monkeypatch.setattr("aqt.utils.ask_user_dialog", ask_user_dialog)

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    _attach_progress_taskman(reviewer.mw)

    rwkv_scheduler.prepare_rwkv_state_cache_on_startup(reviewer.mw)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == [
        (first_review, pytest.approx(0.45), "rwkv_state_cache_build"),
        (second_review, pytest.approx(0.45), "rwkv_state_cache_build"),
    ]


def test_reviewer_rwkv_undo_restores_previous_review_state() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    card_c = _rwkv_card(card_id=3, note_id=30, duration_millis=6789)

    counter.set(1)
    record_reviewer_answer(reviewer, card_a, ease=3)
    counter.set(2)
    record_reviewer_answer(reviewer, card_b, ease=4)
    assert update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.65)
    assert runtime.runtime_review_count == 2

    assert record_collection_undo(_undo_result(counter=2, next_counter=3)) == [2]
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.55)
    assert runtime.runtime_review_count == 1

    assert record_collection_undo(_undo_result(counter=1, next_counter=4)) == [1]
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.45)
    assert runtime.runtime_review_count == 0


def test_reviewer_rwkv_undo_restores_resident_runtime_state() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_restores: list[
                tuple[RwkvReviewIdentity, RwkvReviewerStateSnapshot]
            ] = []

        def restore_warm_up_state(
            self,
            identity: RwkvReviewIdentity,
            snapshot: RwkvReviewerStateSnapshot,
        ) -> None:
            self.resident_restores.append((identity, snapshot))

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    counter = _UndoCounter(reviewer)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    counter.set(1)
    record_reviewer_answer(reviewer, card, ease=3)
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key],
        resident_identity,
    )
    record_collection_undo(_undo_result(counter=1, next_counter=2))

    assert len(runtime.resident_restores) == 1
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 2
    identity, snapshot = runtime.resident_restores[0]
    assert identity == RwkvReviewIdentity(1, 10, 100, 1000)
    assert snapshot.card_state is None
    assert snapshot.note_state is None
    assert snapshot.deck_state is None
    assert snapshot.preset_state is None
    assert snapshot.global_state is None


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_skips_runtime_while_backend_state_is_pending(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            return 1

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            return 1

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._reviewer_backend_warmup_generations[key] = 7
    rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] = 7
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (7, identity)

    assert operation(_undo_result(counter=1, next_counter=2)) == []

    assert handler_name not in backend.calls
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 8
    assert rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] == 7


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_waits_for_backend_execution_without_losing_state(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            return 1

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            return 1

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    held = threading.Event()
    release = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            held.set()
            assert release.wait(timeout=5)

    holder = threading.Thread(target=hold_execution_lock)
    holder.start()
    assert held.wait(timeout=5)

    results: list[list[int]] = []
    completed = threading.Event()

    def invoke_operation() -> None:
        results.append(operation(_undo_result(counter=1, next_counter=2)))
        completed.set()

    worker = threading.Thread(target=invoke_operation)
    worker.start()
    try:
        assert not completed.wait(timeout=0.1)
        assert key in rwkv_scheduler._reviewer_backend_warmup_states
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert results == [[1]]
    assert backend.calls == [handler_name]
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] is None
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_handler_failure_invalidates_state_without_raising(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            raise RuntimeError("undo failed")

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            raise RuntimeError("redo failed")

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    assert operation(_undo_result(counter=1, next_counter=2)) == []

    assert backend.calls == [handler_name]
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1


def test_reviewer_rwkv_undo_queues_restored_cards_in_reverse_answer_order() -> None:
    reviewer = SimpleNamespace(_answeredIds=[1, 2, 3])

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [3, 2])

    assert reviewer._answeredIds == [1]
    assert rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 3
    assert rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 2
    assert not rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) is None


def test_reviewer_rwkv_undo_marks_queue_scores_stale_without_dropping_patch_base() -> (
    None
):
    runtime = _SharedReviewRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    rpc = _RwkvQueueScoreRpc()
    rpc.active_scores.update({1: 0.77, 2: 0.66})
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer._answeredIds = [1]
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.45,
        review_enabled=True,
        interval_override_used=False,
    )

    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.77, 2: 0.66}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90, 2: 0.90}
    rwkv_scheduler._rwkv_review_queue_score_generations[100] = 12
    rwkv_scheduler._rwkv_review_queue_score_config_keys[100] = (
        (),
        (),
    )
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = (
        rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={
                512: [(1, _rwkv_review_input(card_id=1, note_id=10))]
            },
            loaded_rows=1,
            parsed_cards=1,
            cards_with_state=1,
            disabled_config_cards=0,
            eligible_cards=1,
            deck_configs=1,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        )
    )

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [1])

    assert reviewer._answeredIds == []
    assert rpc.calls == []
    assert rpc.active_scores == {2: pytest.approx(0.66)}
    assert rpc.card_info_calls[-1] == {"card_id": 1, "retrievability": None}
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {
        100: {1: 0.77, 2: 0.66},
    }
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {
        100: {1: 0.90, 2: 0.90},
    }
    assert rwkv_scheduler._rwkv_review_queue_score_generations == {}
    assert rwkv_scheduler._rwkv_review_queue_score_config_keys == {
        100: ((), ()),
    }
    cached = rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key]
    assert cached.dirty_card_ids == (1,)
    assert cached.session_answered_ids == ()
    rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    )
    assert dict(rows)["RWKV computed R"] == "45%"
    assert runtime.queries == [(1, None, None)]
    assert rpc.active_score_calls == []


def test_reviewer_rwkv_undo_refreshes_only_dirty_cached_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [1, 2, 3]
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            512: [
                (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id * 10))
                for card_id in (1, 2, 3)
            ]
        },
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        session_answered_ids=(1, 2, 3),
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    refreshed_card_ids: list[list[int]] = []

    def refresh(**kwargs: object) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        card_ids = list(cast(Sequence[int], kwargs["card_ids"]))
        refreshed_card_ids.append(card_ids)
        return replace(
            cached,
            inputs_by_batch_size={
                512: [
                    (
                        3,
                        replace(
                            _rwkv_review_input(card_id=3, note_id=30),
                            current_elapsed_days=7,
                        ),
                    )
                ]
            },
        )

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_from_backend_for_ids",
        refresh,
    )

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [3])
    result = rwkv_scheduler._cached_rwkv_review_input_batch_build(
        reviewer,
        cache_key,
    )

    assert reviewer._answeredIds == [1, 2]
    assert refreshed_card_ids == [[3]]
    assert result is not None
    assert result.session_answered_ids == (1, 2)
    assert result.dirty_card_ids == ()
    assert {
        card_id
        for inputs in result.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1, 2, 3}


def test_reviewer_rwkv_record_undo_does_not_clear_scores_without_reviewer() -> None:
    class Backend:
        def __init__(self) -> None:
            self.undone: list[tuple[int, int | None]] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> bool:
            self.undone.append((counter, next_counter))
            return True

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col._backend = rpc
    previous_backend = set_reviewer_backend(Backend())
    try:
        record_collection_undo(_undo_result(counter=2, next_counter=3))
    finally:
        backend = set_reviewer_backend(previous_backend)

    assert isinstance(backend, Backend)
    assert backend.undone == [(2, 3)]
    assert rpc.calls == []


def test_reviewer_rwkv_redo_reapplies_review_state_with_new_counter() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    counter = _UndoCounter(reviewer)
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    counter.set(1)
    record_reviewer_answer(reviewer, card_a, ease=3)
    record_collection_undo(_undo_result(counter=1, next_counter=2))
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key],
        _rwkv_resident_identity(),
    )
    record_collection_redo(_undo_result(counter=2, next_counter=3))

    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.55)
    assert runtime.runtime_review_count == 1

    record_collection_undo(_undo_result(counter=3, next_counter=4))
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.45)
    assert runtime.runtime_review_count == 0


def test_reviewer_rwkv_disabled_keeps_intervals_but_reports_diagnostics() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rwkv_review_enabled=False)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is False
    assert updated.good.normal.review.scheduled_days == 3
    assert updated.good.normal.review.fuzz_delta_days == 3
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability_source == "FSRS (RWKV disabled)"
    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "FSRS (RWKV disabled)"),
    ]


def test_card_info_reports_disabled_after_preset_switch_with_old_prediction() -> None:
    reviewer = _rwkv_reviewer(rwkv_review_enabled=False)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PREDICTION_ATTR,
        RwkvReviewerPrediction(
            card_id=1,
            retrievability=0.67,
            review_enabled=True,
            interval_override_used=True,
        ),
    )

    assert dict(
        rwkv_card_info_rows(reviewer=reviewer, card=card, fallback_source="FSRS")
    ) == {
        "RWKV computed R": "67%",
        "Retrievability source": "FSRS (RWKV disabled)",
    }


def test_rwkv_review_enabled_reads_legacy_fsrs_other_key() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1,
                "other": {
                    "jschoreels.fsrs": {
                        "rwkv_review_enabled": True,
                    },
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_review_enabled(reviewer, card) is True


def test_rwkv_review_enabled_reads_top_level_rwkv_key() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1,
                "other": {},
                "jschoreels.rwkv": {
                    "rwkv_review_enabled": True,
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_review_enabled(reviewer, card) is True


def test_rwkv_grade_order_enforcement_defaults_on_and_reads_rwkv_key() -> None:
    assert rwkv_scheduler._rwkv_review_enforce_grade_order_config({}) is True
    assert (
        rwkv_scheduler._rwkv_review_enforce_grade_order_config(
            {
                "jschoreels.rwkv": {
                    "rwkv_review_enforce_grade_order": False,
                }
            }
        )
        is False
    )


def test_reviewer_rwkv_curve_only_uses_curve_prediction_for_grade_intervals() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def predict_review_retrievability(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Instant-only prediction should not be used")

        def predict_review_uncached(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls.append("curve")
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=4,
                    good=9,
                    easy=18,
                ),
            )

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is True
    assert updated.good.normal.review.scheduled_days == 9
    assert backend.calls == ["curve"]
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"


def test_reviewer_rwkv_instant_only_keeps_fsrs_intervals() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def predict_review_retrievability(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls.append("instant")
            return RwkvReviewPrediction(retrievability=0.62)

        def predict_review_uncached(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Curve prediction should not be used")

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is False
    assert rwkv_scheduler.rwkv_review_active(reviewer, card) is True
    assert updated.good.normal.review.scheduled_days == 3
    assert updated.good.normal.review.fuzz_delta_days == 3
    assert backend.calls == ["instant"]
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"


def test_prepare_reviewer_queue_order_works_with_rwkv_curve_disabled() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability={1: 0.80, 2: 0.20}[card.id])

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_curve_enabled=False,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 2]
    assert rpc.preset_id_calls == [[1, 2]]
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.80)), (2, pytest.approx(0.20))]


def test_prepare_reviewer_queue_order_uses_backend_deck_review_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.68 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewBatchSize": 64,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False}
    ]
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.68)),
    ]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]


@pytest.mark.parametrize(
    "new_gather_priority",
    [
        rwkv_scheduler._NEW_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY,
        rwkv_scheduler._NEW_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY,
    ],
)
def test_prepare_reviewer_queue_order_scores_new_gather_retrievability(
    monkeypatch: pytest.MonkeyPatch,
    new_gather_priority: int,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.74, 0.51]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=0,
                        card_queue=0,
                        card_due=50,
                        interval_days=0,
                        ease_factor=0,
                        reps=0,
                        lapses=0,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="new",
                        target_retention=0.86,
                        batch_size=512,
                    ),
                    SimpleNamespace(
                        card_id=2,
                        note_id=20,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=51,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    ),
                ],
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=0,
        new_gather_priority=new_gather_priority,
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_prepare_reviewer_backend_for_review", lambda reviewer: True
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rwkv_scheduler.reviewer_queue_order_enabled(reviewer)
    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": True}
    ]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in cast(list[object], rpc.calls[0]["scores"])
    ] == [(1, pytest.approx(0.74)), (2, pytest.approx(0.51))]
    assert runtime.query_inputs[0].current_normal_state_kind == "new"


def test_prepare_reviewer_queue_order_reuses_backend_deck_review_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        current_elapsed_seconds=39 * 86_400,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            raise AssertionError("queue scoring should use backend deck rows")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewBatchSize": 64,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
        backend.review_input_answered(
            replace(runtime.query_inputs[0], is_query=False, ease=3)
        )
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False},
    ]
    assert len(rpc.calls) == 3
    assert [
        getattr(cast(list[object], call["scores"])[0], "retrievability")
        for call in rpc.calls
    ] == [pytest.approx(0.45), pytest.approx(0.45), pytest.approx(0.55)]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1,
        1,
    ]


def test_prepare_reviewer_queue_order_refreshes_answered_cached_backend_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_row_calls: list[dict[str, object]] = []
            self.card_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[row(39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(
                {
                    "card_ids": list(card_ids),
                    "include_suspended_review": include_suspended_review,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[row(0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_min_intervening_reviews=2,
    )
    reviewer._answeredIds = []
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    dynamic_resolution_sizes: list[int] = []

    def resolve_dynamic_targets(
        reviewer: object,
        input_build: rwkv_scheduler.RwkvReviewInputBatchBuild,
    ) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        if input_build.dynamic_desired_retentions_resolved:
            return input_build
        dynamic_resolution_sizes.append(
            sum(len(inputs) for inputs in input_build.inputs_by_batch_size.values())
        )
        return replace(input_build, dynamic_desired_retentions_resolved=True)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolve_dynamic_desired_retentions_for_input_build",
        resolve_dynamic_targets,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
        reviewer._answeredIds.append(1)
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False},
    ]
    assert rpc.card_row_calls == [
        {
            "card_ids": [1],
            "include_suspended_review": False,
            "include_disabled_decks": False,
            "include_new_cards": False,
        }
    ]
    assert [
        review_input.current_elapsed_days for review_input in runtime.query_inputs
    ] == [
        39,
        0,
    ]
    assert dynamic_resolution_sizes == [1, 1]
    scores = cast(list[object], rpc.calls[-1]["scores"])
    assert scores[0].intervening_reviews == 0


def test_cached_queue_inputs_advance_elapsed_times_and_refresh_answered_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_000_000
    day = 0
    elapsed_since: dict[int, int | None] = {
        1: now - 100,
        2: now - 50,
        3: now - 86_395,
        4: None,
        5: now + 20,
    }
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))

    def row(card_id: int) -> SimpleNamespace:
        since = elapsed_since[card_id]
        elapsed = max(0, now - since) if since is not None else None
        is_new = card_id == 3
        return SimpleNamespace(
            card_id=card_id,
            note_id=card_id * 10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=0 if is_new else 2,
            card_queue=0 if is_new else 2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42 + day,
            current_state_kind="normal" if since is not None else "",
            current_normal_state_kind=("new" if is_new else "review")
            if since is not None
            else "",
            current_elapsed_days=(elapsed // 86_400 if is_new else 1 + day)
            if elapsed is not None
            else None,
            current_elapsed_seconds=elapsed,
            current_elapsed_since_secs=since,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_calls = 0
            self.card_calls: list[list[int]] = []
            self.fail_card_refresh = False

        def rwkv_review_input_rows_for_deck_review_queue(
            self, **_kwargs: object
        ) -> SimpleNamespace:
            self.deck_calls += 1
            return SimpleNamespace(rows=[row(card_id) for card_id in elapsed_since])

        def rwkv_review_input_rows_for_cards(self, **kwargs: object) -> SimpleNamespace:
            card_ids = list(cast(Sequence[int], kwargs["card_ids"]))
            self.card_calls.append(card_ids)
            if self.fail_card_refresh:
                raise RuntimeError("card refresh failed")
            return SimpleNamespace(rows=[row(card_id) for card_id in card_ids])

    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7, card_count=5)
    reviewer._answeredIds = []
    reviewer.mw.col.db.list = lambda *_args: [2]
    reviewer.mw.col.sched._timing_today = lambda: SimpleNamespace(
        days_elapsed=42 + day, next_day_at=(43 + day) * 86_400
    )

    def inputs() -> dict[int, RwkvReviewInput]:
        result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=100,
            batch_size_override=512,
            include_new_cards=True,
        )
        assert result is not None
        return dict(rwkv_scheduler._rwkv_review_input_build_inputs(result))

    initial = inputs()
    assert initial[1].current_elapsed_seconds == 100
    assert initial[3].current_elapsed_days == 0
    assert initial[4].current_elapsed_seconds is None

    now += 10
    aged = inputs()
    assert aged[1].current_elapsed_seconds == 110
    assert aged[1] == replace(initial[1], current_elapsed_seconds=110)
    assert aged[2].current_elapsed_seconds == 60
    assert aged[3].current_elapsed_seconds == 86_405
    assert aged[3].current_elapsed_days == 1
    assert aged[3] == replace(
        initial[3], current_elapsed_seconds=86_405, current_elapsed_days=1
    )
    assert aged[4].current_elapsed_seconds is None
    assert aged[5].current_elapsed_seconds == 0

    elapsed_since[2] = now
    reviewer._answeredIds.append(2)
    now += 7
    after_answer = inputs()
    assert after_answer[1].current_elapsed_seconds == 117
    assert after_answer[2].current_elapsed_seconds == 7
    assert after_answer[3].current_elapsed_seconds == 86_412

    now += 4
    later = inputs()
    assert later[2].current_elapsed_seconds == 11
    assert later[5].current_elapsed_seconds == 1
    assert rpc.deck_calls == 1
    assert rpc.card_calls == [[2]]

    day += 1
    now += 10
    after_rollover = inputs()
    assert after_rollover[1].current_elapsed_days == 2
    assert after_rollover[1].current_elapsed_seconds == 131
    assert rpc.deck_calls == 2

    elapsed_since[2] = now
    reviewer._answeredIds.append(2)
    rpc.fail_card_refresh = True
    after_failure = inputs()
    assert after_failure[2].current_elapsed_seconds == 0
    assert rpc.deck_calls == 3
    assert rpc.card_calls == [[2], [2]]


def test_cached_queue_inputs_add_newly_eligible_answered_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(card_id: int, elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=card_id,
            note_id=card_id * 10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.card_row_calls: list[list[int]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                rows=[row(1, 39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(list(card_ids))
            return SimpleNamespace(
                rows=[row(2, 0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_min_intervening_reviews=2,
    )
    reviewer._answeredIds = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_warm_up_reviewer_backend",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        reviewer._answeredIds.append(2)
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.card_row_calls == [[2]]
    assert set(rpc.active_scores) == {1, 2}


def test_cached_queue_input_refresh_retries_after_backend_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [2]
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, _rwkv_review_input(card_id=1, note_id=10))]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    refreshed = replace(
        cached,
        inputs_by_batch_size={512: [(2, _rwkv_review_input(card_id=2, note_id=20))]},
    )
    responses = iter([None, refreshed])
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_from_backend_for_ids",
        lambda **kwargs: next(responses),
    )

    first = rwkv_scheduler._cached_rwkv_review_input_batch_build(reviewer, cache_key)
    second = rwkv_scheduler._cached_rwkv_review_input_batch_build(reviewer, cache_key)

    assert first is None
    assert second is not None
    assert second.session_answered_ids == (2,)
    assert {
        card_id
        for inputs in second.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1, 2}


def test_cached_queue_input_refresh_excludes_cards_from_other_decks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [2]
    reviewer.mw.col.db = SimpleNamespace(
        list=lambda sql: [] if "from cards" in sql else pytest.fail(sql)
    )
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, _rwkv_review_input(card_id=1, note_id=10))]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    outside_input = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(
            card_id=2,
            note_id=20,
            deck_id=200,
            preset_id=2000,
        ),
    )
    refreshed = replace(
        cached,
        inputs_by_batch_size={512: [(2, outside_input)]},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_from_backend_for_ids",
        lambda **kwargs: refreshed,
    )

    result = rwkv_scheduler._cached_rwkv_review_input_batch_build(
        reviewer,
        cache_key,
    )

    assert result is not None
    assert {
        card_id
        for inputs in result.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1}
    assert result.session_answered_ids == (2,)


def test_current_deck_count_scoring_uses_active_reviewer_answered_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(elapsed_days: int) -> SimpleNamespace:
        return SimpleNamespace(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id="addon-preset",
            card_type=2,
            card_queue=2,
            card_due=50,
            interval_days=4,
            ease_factor=2500,
            reps=5,
            lapses=1,
            day_offset=42,
            current_state_kind="normal",
            current_normal_state_kind="review",
            current_elapsed_days=elapsed_days,
            current_elapsed_seconds=elapsed_days * 86_400,
            target_retention=0.86,
            batch_size=512,
        )

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.card_row_calls: list[list[int]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                rows=[row(39)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.card_row_calls.append(list(card_ids))
            return SimpleNamespace(
                rows=[row(0)],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer._answeredIds = [1]
    reviewer.mw.reviewer = reviewer
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_review",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        rwkv_scheduler.prepare_current_deck_review_queue_scores(
            reviewer.mw,
            reason="overview counts",
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.card_row_calls == [[1]]
    scores = cast(list[object], rpc.calls[-1]["scores"])
    assert scores[0].intervening_reviews == 0
    assert runtime.query_inputs[-1].current_elapsed_days == 0


def test_prepare_reviewer_queue_order_candidate_refresh_scores_stale_window() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability=card.id / 1000)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_candidate_refresh_enabled=True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        stale_scores = [(1, 0.99)] + [
            (card_id, card_id / 100) for card_id in range(2, 66)
        ]
        rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer,
            100,
            stale_scores,
            fresh_for_backend_state=False,
        )
        rpc.calls.clear()

        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == list(range(2, 66))
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    score_pairs = [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ]
    assert score_pairs[0] == (1, pytest.approx(0.99))
    assert score_pairs[1] == (2, pytest.approx(0.002))
    assert score_pairs[-1] == (65, pytest.approx(0.065))


def test_rwkv_candidate_refresh_relative_overdueness_uses_dynamic_dr() -> None:
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        {"reviewOrder": 12},
        {1: 0.90, 2: 0.79},
        {1: 0.95, 2: 0.80},
        limit=1,
    ) == [1]


def test_ascending_refresh_keeps_leaders_and_checks_beyond_the_stale_window() -> None:
    # Equal scores follow the scheduler's card-ID tie break.
    scores = dict.fromkeys(range(30, 0, -1), 0.8)
    config = {"reviewOrder": 7, "rwkvReviewRefreshInterval": 3}
    reviewer = SimpleNamespace(_answeredIds=[25, 24, 23], card=SimpleNamespace(id=30))
    assert rwkv_scheduler._rwkv_reviewer_refresh_card_ids(
        reviewer, config, scores, None, limit=8
    ) == [1, 2, 3, 4, 5, 6, 9, 10, 30]
    # The final block overlaps its predecessor when fewer than eight blocks fit.
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        config, dict.fromkeys(range(1, 12), 0.8), None, limit=8, refresh_round=2
    ) == [1, 2, 3, 4, 5, 6, 10, 11]
    assert rwkv_scheduler._rwkv_review_candidate_refresh_card_ids(
        config, scores, None, limit=8, refresh_round=8
    ) == list(range(1, 9))


@pytest.mark.parametrize("candidate_refresh", [False, True])
def test_busy_queue_refresh_preserves_installed_scores(candidate_refresh: bool) -> None:
    backend = SimpleNamespace(predict_review=MagicMock())
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_candidate_refresh_enabled=candidate_refresh,
    )
    scores = [(card_id, 0.7) for card_id in range(1, 66)]
    targets = {card_id: 0.8 for card_id, _ in scores}
    previous = set_reviewer_backend(backend)
    acquired = threading.Event()
    release = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            acquired.set()
            release.wait(timeout=5)

    worker = threading.Thread(target=hold_execution_lock)
    try:
        assert rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer, 100, scores, target_retentions_by_card_id=targets
        )
        rpc.calls.clear()
        worker.start()
        assert acquired.wait(timeout=5)

        settled = rwkv_scheduler.prepare_current_deck_review_queue_scores(reviewer.mw)

        assert rpc.calls == []
        assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
            reviewer, 100
        ) == dict(scores)
        assert (
            rwkv_scheduler._rwkv_review_queue_target_map_for_deck(reviewer, 100)
            == targets
        )
        assert settled is False
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(timeout=5)
        set_reviewer_backend(previous)


def test_prepare_reviewer_queue_order_skips_when_instant_order_disabled() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Instant scoring should be disabled")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        rwkv_instant_order_enabled=False,
    )
    previous_backend = set_reviewer_backend(Backend())
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert rpc.calls[0]["scores"] == []


@pytest.mark.parametrize(
    ("study_deck", "post_answer_r"),
    [(100, 0.95), (101, 0.95), (100, 0.55), (100, None)],
)
def test_refresh_answered_card_queue_score_replaces_or_removes_stale_score(
    study_deck: int,
    post_answer_r: float | None,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.retrievability_by_card_id: dict[int, float | None] = {1: 0.20, 2: 0.40}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=self.retrievability_by_card_id[card.id]
            )

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        reviewer.cards[1].did = 101
        prepare_reviewer_queue_order(reviewer)
        reviewer.mw.col.decks.get_current_id = lambda: study_deck
        backend.retrievability_by_card_id[1] = post_answer_r
        rwkv_scheduler.refresh_answered_card_queue_score(reviewer, reviewer.cards[1])
    finally:
        set_reviewer_backend(previous_backend)

    assert len(rpc.calls) == 1
    assert len(rpc.patch_calls) == 1
    patch = rpc.patch_calls[0]
    assert patch.deck_id == 100
    assert patch.card_id == 1
    expected_scores = {2: 0.40}
    if post_answer_r is not None:
        expected_scores[1] = post_answer_r
    assert rpc.active_scores == pytest.approx(expected_scores)


def test_answered_card_queue_score_patch_can_remove_score() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )

    assert rwkv_scheduler._patch_answered_card_rwkv_review_queue_score(
        reviewer,
        100,
        1,
        None,
        target_retention=None,
    )

    assert not rpc.patch_calls[0].HasField("score")
    assert rpc.active_scores == {2: pytest.approx(0.75)}
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
        reviewer,
        100,
    ) == {2: pytest.approx(0.75)}


def test_invalidate_reviewer_queue_for_card_answer_preserves_queue_scores() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )
    rpc.calls.clear()

    rwkv_scheduler.invalidate_reviewer_queue_for_card_answer(
        reviewer,
        reviewer.cards[1],
    )

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.25)), (2, pytest.approx(0.75))]


def test_invalidate_reviewer_queue_for_child_card_preserves_current_deck_scores() -> (
    None
):
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.cards[1].did = 101

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )
    rpc.calls.clear()

    rwkv_scheduler.invalidate_reviewer_queue_for_card_answer(
        reviewer,
        reviewer.cards[1],
    )

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.25)), (2, pytest.approx(0.75))]


def test_update_reviewer_queue_intervening_reviews_patches_session_cards_only() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        card_count=4,
        rwkv_min_intervening_reviews=1,
    )
    reviewer._answeredIds = [1, 3, 1, 2]

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (4, 0.50)],
    )
    rpc.calls.clear()

    rwkv_scheduler.update_reviewer_queue_intervening_reviews(
        reviewer,
        reviewer.cards[2],
    )

    assert rpc.calls == []
    assert len(rpc.intervening_calls) == 1
    request = rpc.intervening_calls[0]
    assert request.deck_id == 100
    assert [(item.card_id, item.intervening_reviews) for item in request.items] == [
        (1, 1),
        (2, 0),
    ]


def test_prepare_reviewer_queue_order_reuses_resolved_preset_ids() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability=0.80)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 2, 1, 2]
    assert rpc.preset_id_calls == [[1, 2]]


def test_set_rwkv_review_queue_scores_prefers_raw_backend() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

        def set_rwkv_review_queue_scores(
            self,
            *,
            deck_id: int,
            scores: list[object],
        ) -> None:
            raise AssertionError("raw queue score setter should be used")

    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )

    assert len(rpc.raw_calls) == 1
    request = rpc.raw_calls[0]
    assert request.deck_id == 100
    assert [(score.card_id, score.retrievability) for score in request.scores] == [
        (1, pytest.approx(0.25)),
        (2, pytest.approx(0.75)),
    ]


def test_set_rwkv_review_queue_scores_includes_session_intervening_reviews() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    rpc = Rpc()
    reviewer = SimpleNamespace(
        _answeredIds=[1, 3, 1, 2],
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                decks=SimpleNamespace(
                    config_dict_for_deck_id=lambda deck_id: {
                        "rwkvReviewMinInterveningReviews": 2,
                    }
                ),
            )
        ),
    )

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (3, 0.60), (4, 0.50)],
    )

    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[1].intervening_reviews == 1
    assert scores_by_card_id[2].intervening_reviews == 0
    assert not scores_by_card_id[3].HasField("intervening_reviews")
    assert not scores_by_card_id[4].HasField("intervening_reviews")


def test_set_rwkv_review_queue_scores_includes_revlog_intervening_reviews_for_deck_tree() -> (
    None
):
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    class DB:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[object, ...]]] = []

        def all(self, sql: str, *args: object) -> list[tuple[int]]:
            self.calls.append((sql, args))
            assert "from revlog r" in sql
            assert "join cards c on c.id = r.cid" in sql
            assert (
                "(case when c.odid != 0 then c.odid else c.did end) in (100,101)"
            ) in sql
            assert args == (3,)
            return [(2,), (1,), (2,)]

    class Decks:
        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"rwkvReviewMinInterveningReviews": 3}

    rpc = Rpc()
    db = DB()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=db,
                decks=Decks(),
            )
        )
    )

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (3, 0.50)],
    )

    assert len(db.calls) == 1
    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[2].intervening_reviews == 0
    assert scores_by_card_id[1].intervening_reviews == 1
    assert not scores_by_card_id[3].HasField("intervening_reviews")


def test_set_rwkv_review_queue_scores_includes_target_retention() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
        target_retentions_by_card_id={1: 0.50, 2: 1.25, 3: 0.40},
    )

    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[1].target_retention == pytest.approx(0.50)
    assert not scores_by_card_id[2].HasField("target_retention")
    target_map = rwkv_scheduler._rwkv_review_queue_target_map_for_deck(
        reviewer,
        100,
    )
    assert target_map is not None
    assert set(target_map) == {1}
    assert target_map[1] == pytest.approx(0.50)


def test_set_rwkv_review_queue_scores_replaces_cached_deck_scores() -> None:
    class Rpc:
        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            return b""

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=Rpc())))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        200,
        [(2, 0.75)],
    )

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 100) is None
    deck_scores = rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 200)
    assert deck_scores is not None
    assert deck_scores[2] == pytest.approx(0.75)
    fresh_scores = rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer)
    assert fresh_scores[2] == pytest.approx(0.75)
    assert list(fresh_scores) == [2]


def test_clear_rwkv_review_queue_scores_clears_cached_deck_scores() -> None:
    class Rpc:
        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            return b""

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=Rpc())))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    rwkv_scheduler._clear_rwkv_review_queue_scores(reviewer, deck_id=200)

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 100) is None
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}


def test_resident_invalidation_clears_scores_without_runtime_generation_change() -> (
    None
):
    class Backend:
        def state_generation(self) -> int:
            return 0

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    assert rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {
        1: pytest.approx(0.25)
    }

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="test resident loss",
    )

    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}
    assert rpc.calls[-1] == {"deck_id": 0, "scores": []}


def test_unknown_resident_identity_keeps_patch_map_but_marks_it_stale() -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    assert rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )

    rwkv_scheduler._mark_reviewer_backend_identity_unknown(
        reviewer,
        reason="test answer",
    )

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
        reviewer,
        100,
    ) == {1: pytest.approx(0.25)}
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}
    assert len(rpc.calls) == 1


def test_queue_score_install_aborts_if_collection_swaps_during_request_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rpc_a = _RwkvQueueScoreRpc()
    rpc_b = _RwkvQueueScoreRpc()
    col_a = SimpleNamespace(_backend=rpc_a)
    col_b = SimpleNamespace(_backend=rpc_b)
    mw = SimpleNamespace(col=col_a)
    reviewer = SimpleNamespace(mw=mw)
    original = rwkv_scheduler._rwkv_score_request

    def swap_collection(
        scoped_reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float] | None = None,
    ) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
        assert rwkv_scheduler._collection(scoped_reviewer) is col_a
        mw.col = col_b
        return original(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_request", swap_collection)

    installed = rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
        collection_backend=rpc_a,
        collection=col_a,
        collection_owner=mw,
    )

    assert not installed
    assert rpc_a.calls == []
    assert rpc_b.calls == []
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}


def test_deck_count_install_aborts_if_collection_swaps_during_request_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def set_rwkv_deck_count_scores(
            self,
            *,
            deck_id: int,
            scores: list[object],
        ) -> None:
            self.calls.append((deck_id, scores))

    rpc_a = Rpc()
    rpc_b = Rpc()
    col_a = SimpleNamespace(_backend=rpc_a)
    col_b = SimpleNamespace(_backend=rpc_b)
    mw = SimpleNamespace(col=col_a)
    reviewer = SimpleNamespace(mw=mw)
    original = rwkv_scheduler._rwkv_score_request

    def swap_collection(
        scoped_reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float] | None = None,
    ) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
        assert rwkv_scheduler._collection(scoped_reviewer) is col_a
        mw.col = col_b
        return original(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_request", swap_collection)

    installed = rwkv_scheduler._set_rwkv_deck_count_scores(
        reviewer,
        100,
        [(1, 0.25)],
        collection_backend=rpc_a,
        collection=col_a,
        collection_owner=mw,
    )

    assert not installed
    assert rpc_a.calls == []
    assert rpc_b.calls == []


def test_install_async_reviewer_queue_order_discards_stale_generation() -> None:
    class Backend:
        def state_generation(self) -> int:
            return 1

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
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
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    previous_backend = set_reviewer_backend(Backend())
    try:
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert installed is False
    assert rpc.calls == []


def _stale_queue_order_install_fixture() -> tuple[
    SimpleNamespace, rwkv_scheduler.RwkvReviewQueueOrderAsyncResult
]:
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=_RwkvQueueScoreRpc()))
    )
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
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
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    return reviewer, result


def _install_with_execution_lock_held(
    monkeypatch: pytest.MonkeyPatch,
    hold_seconds: float,
) -> tuple[bool, bool, list[bool]]:
    """Run a background install while another thread holds the backend lock.

    Returns the install result, whether the other thread still held the lock
    when the install returned, and the currency-check calls reached.
    """

    class Backend:
        def state_generation(self) -> int:
            return 1

    reached: list[bool] = []
    original = rwkv_scheduler._reviewer_backend_prediction_access_is_current

    def recording_is_current(*args: Any, **kwargs: Any) -> bool:
        reached.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_prediction_access_is_current",
        recording_is_current,
    )
    reviewer, result = _stale_queue_order_install_fixture()
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            release_lock.wait(timeout=hold_seconds)

    thread = threading.Thread(target=hold_execution_lock)
    previous_backend = set_reviewer_backend(Backend())
    try:
        thread.start()
        assert lock_acquired.wait(timeout=5)
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
            wait_for_backend=False,
        )
        still_held = thread.is_alive()
    finally:
        release_lock.set()
        thread.join(timeout=5)
        set_reviewer_backend(previous_backend)
    assert not thread.is_alive()
    return installed, still_held, reached


def test_background_install_waits_for_briefly_busy_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed, _, reached = _install_with_execution_lock_held(monkeypatch, 0.05)

    # The stale generation still rejects the result, but only after the lock
    # was acquired once the other thread released it.
    assert installed is False
    assert reached == [True]


def test_background_install_gives_up_after_wait_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS", 0.01)

    installed, still_held, reached = _install_with_execution_lock_held(monkeypatch, 0.1)

    assert installed is False
    assert still_held is True
    assert reached == []


def test_async_scoring_skips_runtime_while_backend_execution_is_busy() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = _rwkv_async_test_work(backend)
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    thread = threading.Thread(target=hold_execution_lock)
    thread.start()
    try:
        assert lock_acquired.wait(timeout=5)
        result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
    finally:
        release_lock.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert result.state_generation == -1
    assert result.scores == ()
    assert backend.runtime_calls == []


def test_required_async_scoring_waits_for_backend_execution() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = _rwkv_async_test_work(backend)
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    scoring_started = threading.Event()
    result: Future[rwkv_scheduler.RwkvReviewQueueOrderAsyncResult] = Future()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    def score() -> None:
        scoring_started.set()
        try:
            result.set_result(
                rwkv_scheduler.score_reviewer_queue_order_async_work(
                    work,
                    wait_for_backend=True,
                )
            )
        except BaseException as exc:
            result.set_exception(exc)

    lock_thread = threading.Thread(target=hold_execution_lock)
    lock_thread.start()
    assert lock_acquired.wait(timeout=5)
    score_thread = threading.Thread(target=score)
    score_thread.start()
    try:
        assert scoring_started.wait(timeout=5)
        assert not result.done()
    finally:
        release_lock.set()
    lock_thread.join(timeout=5)
    score_thread.join(timeout=5)

    assert not lock_thread.is_alive()
    assert not score_thread.is_alive()
    assert result.result(timeout=5).scores == ((1, pytest.approx(0.5)),)
    assert len(backend.runtime_calls) == 1


def test_async_scoring_discards_answer_epoch_invalidated_during_runtime() -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()

    class Backend:
        def __init__(self) -> None:
            self.runtime_calls = 0

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            assert review_inputs
            self.runtime_calls += 1
            rwkv_scheduler._invalidate_reviewer_backend_state(
                reviewer,
                reason="test answer",
            )
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = (
        _rwkv_resident_identity()
    )
    work = replace(
        _rwkv_async_test_work(backend),
        resident_state_key=resident_key,
        resident_state_generation=0,
    )

    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert backend.runtime_calls == 1
    assert result.state_generation == -1
    assert result.scores == ()
    assert resident_key not in rwkv_scheduler._reviewer_backend_warmup_states


def test_async_work_does_not_cross_backend_replacement_at_same_generation() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []
            self.cache_calls: list[object] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

        def cache_review_input_predictions(self, entries: object) -> None:
            self.cache_calls.append(entries)

    original = Backend()
    replacement = Backend()
    set_reviewer_backend(cast(Any, original))
    work = _rwkv_async_test_work(original)

    set_reviewer_backend(cast(Any, replacement))
    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert result.state_generation == -1
    assert result.backend is original
    assert original.runtime_calls == []
    assert replacement.runtime_calls == []
    assert not rwkv_scheduler._cache_reviewer_queue_order_async_result_predictions(
        result
    )
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        SimpleNamespace(),
        result,
    )
    assert original.cache_calls == []
    assert replacement.cache_calls == []


def test_async_work_does_not_cross_same_backend_reset() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls = 0

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            assert review_inputs
            self.runtime_calls += 1
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = replace(
        _rwkv_async_test_work(backend),
        backend_assignment_generation=(
            rwkv_scheduler._reviewer_backend_assignment_generation
        ),
    )

    set_reviewer_backend(cast(Any, backend))
    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert result.state_generation == -1
    assert backend.runtime_calls == 0


def test_async_prepare_rejects_backend_swap_after_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("swapped backend must not prepare cache work")

    original = Backend()
    replacement = Backend()
    set_reviewer_backend(cast(Any, original))
    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(),
        review_order=7,
    )

    def warm_up(_reviewer: object) -> bool:
        set_reviewer_backend(cast(Any, replacement))
        return True

    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_review",
        warm_up,
    )

    work = rwkv_scheduler.prepare_reviewer_queue_order_async_work(reviewer)

    assert work is None
    assert rwkv_scheduler._reviewer_backend is replacement


@pytest.mark.parametrize("precompute", [True, False])
def test_async_queue_order_supports_stateless_backend_without_warmup(
    monkeypatch: pytest.MonkeyPatch,
    precompute: bool,
) -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(
            self,
            inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
        ) -> tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewPredictionRequest]],
            int,
        ]:
            return (
                [
                    RwkvReviewPrediction(
                        retrievability=review_input.identity.card_id / 10,
                    )
                    for _, review_input in inputs_by_index
                ],
                [],
                len(inputs_by_index),
            )

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        card_count=1,
        rwkv_candidate_refresh_enabled=True,
        precompute_next_card=precompute,
    )
    review_input = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, review_input)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    candidate_attempts: list[bool] = []
    cache_choices: list[bool] = []
    monkeypatch.setattr(
        rwkv_scheduler,
        "_candidate_refreshed_rwkv_review_queue_async_work",
        lambda **kwargs: candidate_attempts.append(True) or None,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: cache_choices.append(kwargs["use_cache"]) or input_build,
    )

    backend = Backend()
    previous_backend = set_reviewer_backend(cast(Any, backend))
    try:
        rwkv_scheduler._dynamic_desired_retention_generation = 1
        reviewer._rwkv_review_queue_refresh_required = 1
        work = rwkv_scheduler.prepare_reviewer_queue_order_async_work(reviewer)
        assert work is not None
        assert work.resident_state_key is None
        assert work.collection is reviewer.mw.col
        assert work.collection_backend is rpc

        result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert installed
    assert result.scores == ((1, pytest.approx(0.1)),)
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert not rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)
    assert candidate_attempts == ([True] if precompute else [])
    assert cache_choices == [precompute]


def test_async_reviewer_queue_order_scores_resident_inputs() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    inputs = (
        (2, _rwkv_review_input(card_id=2, note_id=20)),
        (3, _rwkv_review_input(card_id=3, note_id=30)),
    )
    work = rwkv_scheduler.RwkvReviewQueueOrderAsyncWork(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        batch_size=512,
        state_generation=0,
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={512: list(inputs)},
            loaded_rows=2,
            parsed_cards=2,
            cards_with_state=2,
            disabled_config_cards=0,
            eligible_cards=2,
            deck_configs=1,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        ),
        inputs_by_card_id=inputs,
        predictions=(None, None),
        requests_by_index=(),
        resident_inputs_by_index=((0, inputs[0][1]), (1, inputs[1][1])),
        cache_hits=0,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
    )

    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
    backend.cache_review_input_predictions(result.prediction_cache_entries)
    cached = backend.cached_retrievability_inputs_from_warm_up(
        [(0, inputs[0][1]), (1, inputs[1][1])]
    )

    assert result.scores == ((2, pytest.approx(0.20)), (3, pytest.approx(0.30)))
    assert result.runtime_requests == 2
    assert cached is not None
    cached_predictions, misses, cache_hits = cached
    assert [
        prediction.retrievability for prediction in cached_predictions if prediction
    ] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert misses == []
    assert cache_hits == 2

    overlapping_inputs = (
        *inputs,
        (4, _rwkv_review_input(card_id=4, note_id=40)),
    )
    overlapping_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: list(overlapping_inputs)},
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    collection_backend = object()
    collection = SimpleNamespace(_backend=collection_backend)
    scoped_reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    overlapping_work = rwkv_scheduler._rwkv_review_queue_async_work_from_input_build(
        reviewer=scoped_reviewer,
        deck_id=10,
        reason="parent prewarm",
        batch_size=512,
        state_generation=0,
        context=replace(
            work.context,
            collection_key=(id(collection), id(collection_backend)),
            deck_id=10,
        ),
        input_build=overlapping_build,
        warmup_elapsed_ms=0.0,
        build_start=time.monotonic(),
        fresh_for_backend_state=False,
    )

    assert overlapping_work is not None
    assert overlapping_work.cache_hits == 2
    assert len(overlapping_work.resident_inputs_by_index) == 1
    overlapping_result = rwkv_scheduler.score_reviewer_queue_order_async_work(
        overlapping_work
    )
    assert overlapping_result.scores == (
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
        (4, pytest.approx(0.40)),
    )
    assert runtime.resident_card_ids == [[2, 3], [4]]

    incomplete = replace(
        work, resident_inputs_by_index=work.resident_inputs_by_index[:1]
    )
    partial = rwkv_scheduler.score_reviewer_queue_order_async_work(incomplete)
    assert partial.scores == ()
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        scoped_reviewer, partial
    )


def test_prewarm_reviewer_queue_score_cache_scores_parent_scope() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    cards = {
        1: _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        2: _rwkv_card(card_id=2, note_id=20, duration_millis=1234),
        3: _rwkv_card(card_id=3, note_id=30, duration_millis=1234),
    }
    cards[1].did = 100
    cards[2].did = 101
    cards[3].did = 200

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "queue = ?" in sql
            assert args == (2,)
            did_start = sql.index("did in (") + len("did in (")
            did_end = sql.index(")", did_start)
            deck_ids = {int(deck_id) for deck_id in sql[did_start:did_end].split(",")}
            return [
                card.id
                for card in cards.values()
                if card.did in deck_ids and card.queue == 2
            ]

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            id_start = sql.index("id in (") + len("id in (")
            id_end = sql.index(")", id_start)
            card_ids = {int(card_id) for card_id in sql[id_start:id_end].split(",")}
            data = json.dumps({"lrt": 4 * 86_400})
            return [
                (
                    card.id,
                    card.nid,
                    card.did,
                    0,
                    card.type,
                    card.queue,
                    card.due,
                    0,
                    card.ivl,
                    card.factor,
                    card.reps,
                    card.lapses,
                    data,
                )
                for card in cards.values()
                if card.id in card_ids
            ]

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def get(self, deck_id: int) -> dict[str, object]:
            names = {
                10: "Parent",
                100: "Parent::Child",
                101: "Parent::Child::Grandchild",
                200: "Parent::Sibling",
            }
            return {"id": deck_id, "name": names[deck_id]}

        def id_for_name(self, name: str, create: bool = True) -> int | None:
            return {"Parent": 10, "Parent::Child": 100}.get(name)

        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=deck_id) for deck_id in (10, 100, 101, 200)]

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            if deck_id == 100:
                return [100, 101]
            if deck_id == 10:
                return [10, 100, 101, 200]
            raise AssertionError(f"unexpected deck {deck_id}")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    col = SimpleNamespace(
        _backend=_RwkvQueueScoreRpc(),
        db=DB(),
        decks=Decks(),
        sched=Scheduler(),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    previous_backend = set_reviewer_backend(backend)
    try:
        rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(col))] = None
        assert rwkv_scheduler._rwkv_score_prewarm_deck_ids(
            reviewer,
            include_parent_scope=False,
        ) == [100]
        prewarm_reviewer_queue_score_cache(reviewer, reason="test")
    finally:
        set_reviewer_backend(previous_backend)

    assert runtime.retrievability_card_ids == [[1, 2], [1, 2, 3]]
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}


def test_async_score_prewarm_releases_collection_while_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, int]] = []
    collection_flags: list[bool] = []
    cached_deck_ids: list[int] = []
    finished: list[bool] = []

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
    ) -> SimpleNamespace | None:
        events.append(("prepare", deck_id))
        if deck_id == 100:
            return None
        return SimpleNamespace(
            deck_id=deck_id,
            input_build=SimpleNamespace(searched_rows=3),
        )

    def score(work: SimpleNamespace) -> SimpleNamespace:
        events.append(("score", work.deck_id))
        return SimpleNamespace(
            deck_id=work.deck_id,
            scores=((1, 0.5), (2, 0.6)),
        )

    def cache_predictions(
        reviewer: object,
        result: SimpleNamespace,
    ) -> bool:
        cached_deck_ids.append(result.deck_id)
        return True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            collection_flags.append(uses_collection)
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(rwkv_scheduler, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(
        rwkv_scheduler,
        "cache_reviewer_queue_order_async_result_predictions",
        cache_predictions,
    )

    rwkv_scheduler._prewarm_rwkv_review_scores_for_decks_async(
        SimpleNamespace(),
        [100, 10],
        reason="test",
        taskman=Taskman(),
        on_done=lambda: finished.append(True),
    )

    assert events == [("prepare", 100), ("prepare", 10), ("score", 10)]
    assert collection_flags == [True, True, False, True]
    assert cached_deck_ids == [10]
    assert finished == [True]


def test_deck_browser_count_scopes_are_disjoint_and_prioritize_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = SimpleNamespace(
        children=[
            SimpleNamespace(
                deck_id=10,
                children=[SimpleNamespace(deck_id=11, children=[])],
            ),
            SimpleNamespace(
                deck_id=20,
                children=[SimpleNamespace(deck_id=21, children=[])],
            ),
        ]
    )
    enabled_decks = {10, 21}
    monkeypatch.setattr(rwkv_scheduler, "_current_deck_id", lambda reviewer: 11)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_deck_config_for_deck_id",
        lambda reviewer, deck_id: {
            "rwkvReviewEnabled": deck_id in enabled_decks,
            "rwkvReviewInstantOrderEnabled": deck_id in enabled_decks,
            "reviewOrder": 0,
        },
    )

    assert rwkv_scheduler.deck_browser_rwkv_count_scope_ids(
        SimpleNamespace(),
        tree,
    ) == (10, 21)


def test_deck_browser_counts_score_off_collection_and_update_incrementally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, int]] = []
    collection_flags: list[bool] = []
    updates: list[tuple[int, int | None]] = []
    installed_scores: list[int] = []
    due_tree_calls = 0
    context = SimpleNamespace(
        dynamic_desired_retention_generation=0,
        study_queue_generation=0,
    )

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> SimpleNamespace | None:
        events.append(("prepare", deck_id))
        if deck_id == 20:
            return None
        return SimpleNamespace(deck_id=deck_id, context=context)

    def score(work: SimpleNamespace, *, raise_on_busy: bool) -> SimpleNamespace:
        events.append(("score", work.deck_id))
        return SimpleNamespace(
            deck_id=work.deck_id,
            context=work.context,
            state_generation=0,
            scores=((work.deck_id, 0.5),),
            target_retentions_by_card_id={},
        )

    def install(
        reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float],
        **_kwargs: object,
    ) -> bool:
        installed_scores.append(deck_id)
        return True

    class Scheduler:
        def deck_due_tree(self) -> SimpleNamespace:
            nonlocal due_tree_calls
            due_tree_calls += 1
            return SimpleNamespace(version=due_tree_calls)

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            collection_flags.append(uses_collection)
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_score_prewarm_applies", lambda reviewer, deck_id: False
    )
    monkeypatch.setattr(rwkv_scheduler, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(rwkv_scheduler, "_set_rwkv_deck_count_scores", install)
    monkeypatch.setattr(rwkv_scheduler, "_reviewer_backend_state_generation", lambda: 0)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_queue_context",
        lambda reviewer, deck_id: context,
    )
    mw = SimpleNamespace(
        col=SimpleNamespace(sched=Scheduler()),
        taskman=Taskman(),
    )

    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10, 20, 30],
        should_continue=lambda: True,
        on_update=lambda deck_id, tree: updates.append(
            (deck_id, tree.version if tree is not None else None)
        ),
    )

    assert events == [
        ("prepare", 10),
        ("score", 10),
        ("prepare", 20),
        ("prepare", 30),
        ("score", 30),
    ]
    assert collection_flags == [True, False, True, True, True, False, True]
    assert installed_scores == [10, 30]
    assert updates == [(10, 1), (20, None), (30, 2)]


def _run_deck_browser_counts(
    monkeypatch: pytest.MonkeyPatch,
    deck_ids: list[int],
    *,
    install_results: Mapping[int, Sequence[bool]],
    failing_decks: Sequence[int] = (),
    not_applicable: Sequence[int] = (),
    unprepared: Sequence[int] = (),
    busy_stage: str = "",
    leave_before_retry: bool = False,
) -> tuple[list[tuple[int, bool]], list[tuple[int, str]], list[int]]:
    """Run the incremental count flow synchronously with scripted outcomes."""

    updates: list[tuple[int, bool]] = []
    unavailable: list[tuple[int, str]] = []
    prepared: list[int] = []
    install_attempts: dict[int, int] = {}
    context = SimpleNamespace(
        dynamic_desired_retention_generation=0,
        study_queue_generation=0,
    )

    timers: list[Callable[[], None]] = []
    active = True

    def simulate_contention(stage: str) -> None:
        if stage == busy_stage and len(prepared) <= 3:
            raise rwkv_scheduler._ReviewerBackendPredictionBusy

    def prepare(reviewer: object, *, deck_id: int, **_kwargs: object) -> object | None:
        prepared.append(deck_id)
        simulate_contention("prepare")
        if deck_id in not_applicable or deck_id in unprepared:
            return None
        return SimpleNamespace(deck_id=deck_id, context=context)

    def score(work: SimpleNamespace, **_kwargs: object) -> SimpleNamespace:
        simulate_contention("score")
        if work.deck_id in failing_decks:
            raise RuntimeError("scoring failed")
        return SimpleNamespace(
            deck_id=work.deck_id,
            context=work.context,
            state_generation=0,
            scores=((work.deck_id, 0.5),),
            target_retentions_by_card_id={},
        )

    def install(
        reviewer: object, deck_id: int, *_args: object, **_kwargs: object
    ) -> bool:
        simulate_contention("install")
        attempt = install_attempts.get(deck_id, 0)
        install_attempts[deck_id] = attempt + 1
        return install_results[deck_id][attempt]

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_score_prewarm_applies",
        lambda reviewer, deck_id: deck_id not in not_applicable,
    )
    monkeypatch.setattr(rwkv_scheduler, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(rwkv_scheduler, "_set_rwkv_deck_count_scores", install)
    monkeypatch.setattr(rwkv_scheduler, "_reviewer_backend_state_generation", lambda: 0)
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_review_queue_context", lambda reviewer, deck_id: context
    )
    monkeypatch.setattr(rwkv_scheduler.logger, "exception", lambda *_a, **_k: None)
    mw = SimpleNamespace(
        col=SimpleNamespace(
            sched=SimpleNamespace(deck_due_tree=lambda: SimpleNamespace())
        ),
        taskman=Taskman(),
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
    )
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        deck_ids,
        should_continue=lambda: active,
        on_update=lambda deck_id, tree: updates.append((deck_id, tree is not None)),
        on_unavailable=lambda deck_id, reason: unavailable.append((deck_id, reason)),
    )
    while timers:
        assert len(timers) == 1
        assert not updates and not unavailable
        active = not leave_before_retry
        timers.pop()()
    return updates, unavailable, prepared


@pytest.mark.parametrize("stage", ["prepare", "score", "install"])
@pytest.mark.parametrize("leave", [False, True])
def test_deck_browser_retries_busy_counts_while_open(monkeypatch, stage, leave):
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch,
        [10],
        install_results={10: [True]},
        busy_stage=stage,
        leave_before_retry=leave,
    )
    assert prepared == ([10] if leave else [10, 10, 10, 10])
    assert updates == ([] if leave else [(10, True)])
    assert unavailable == []


def test_deck_browser_count_stale_result_is_retried_then_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch, [10], install_results={10: [False, False, True]}
    )

    assert prepared == [10, 10, 10]
    assert updates == [(10, True)]
    assert unavailable == []


def test_deck_browser_count_stale_three_times_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={10: [False, False, False], 20: [True]},
    )

    assert prepared == [10, 10, 10, 20]
    assert unavailable == [(10, "stale_after_retries")]
    assert updates == [(20, True)]


def test_deck_browser_count_error_in_one_scope_does_not_stop_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, _prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={20: [True]},
        failing_decks=[10],
    )

    assert unavailable == [(10, "error")]
    assert updates == [(20, True)]


def test_deck_browser_count_distinguishes_not_applicable_from_unprepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, _prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={},
        not_applicable=[10],
        unprepared=[20],
    )

    assert updates == [(10, False)]
    assert unavailable == [(20, "scores_not_prepared")]


def test_deck_browser_count_prepare_skips_work_cancelled_while_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[Callable[[], object], Callable[[Future[object]], None]]] = []
    prepared_deck_ids: list[int] = []
    finished: list[bool] = []
    active = True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            assert uses_collection
            queued.append((task, on_done))

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> None:
        prepared_deck_ids.append(deck_id)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_prewarm_work_for_deck", prepare)
    mw = SimpleNamespace(col=SimpleNamespace(), taskman=Taskman())
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: active,
        on_update=lambda _deck_id, _tree: pytest.fail("cancelled work was installed"),
        on_done=finished.append,
    )

    assert len(queued) == 1
    active = False
    task, on_done = queued.pop()
    future: Future[object] = Future()
    future.set_result(task())
    on_done(future)

    assert prepared_deck_ids == []
    assert finished == [True]


def test_deck_browser_count_prepare_failure_after_cancellation_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[Callable[[], object], Callable[[Future[object]], None]]] = []
    finished: list[bool] = []
    active = True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            assert uses_collection
            queued.append((task, on_done))

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> None:
        nonlocal active
        active = False
        raise RuntimeError("CollectionNotOpen")

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        rwkv_scheduler.logger,
        "exception",
        lambda *_args, **_kwargs: pytest.fail(
            "cancelled failure was logged as an error"
        ),
    )
    mw = SimpleNamespace(col=SimpleNamespace(), taskman=Taskman())
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: active,
        on_update=lambda _deck_id, _tree: pytest.fail("cancelled work was installed"),
        on_done=finished.append,
    )

    task, on_done = queued.pop()
    future: Future[object] = Future()
    try:
        future.set_result(task())
    except Exception as error:
        future.set_exception(error)
    on_done(future)

    assert finished == [True]


def test_selecting_deck_cancels_counts_and_defers_overview_until_after_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    from aqt.deckbrowser import DeckBrowser

    events: list[str] = []
    timers: list[Callable[[], None]] = []

    class Operation:
        def __init__(self) -> None:
            self.callback: Callable[[object], None] | None = None

        def success(self, callback: Callable[[object], None]) -> Operation:
            self.callback = callback
            return self

        def run_in_background(self, *, initiator: object) -> None:
            assert initiator is browser
            assert self.callback is not None
            self.callback(object())
            events.append("operation hooks")

    monkeypatch.setattr(
        "aqt.deckbrowser.set_current_deck",
        lambda *, parent, deck_id: Operation(),
    )
    browser = DeckBrowser.__new__(DeckBrowser)
    browser._rwkv_count_generation = 3
    browser.mw = SimpleNamespace(
        onOverview=lambda: events.append("overview"),
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
    )

    browser.set_current_deck(DeckId(10))

    assert browser._rwkv_count_generation == 4
    assert events == ["operation hooks"]
    assert len(timers) == 1
    timers.pop()()
    assert events == ["operation hooks", "overview"]


def test_deck_browser_pending_rwkv_scopes_render_review_counts_as_ellipsis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    from aqt.deckbrowser import DeckBrowser

    child = SimpleNamespace(
        deck_id=11,
        new_count=3,
        learn_count=4,
        review_count=5,
        review_uncapped=5,
        review_uncapped_including_children=5,
        children=[],
    )
    pending_scope = SimpleNamespace(
        deck_id=10,
        new_count=1,
        learn_count=2,
        review_count=60,
        review_uncapped=60,
        review_uncapped_including_children=65,
        children=[child],
    )
    ready_scope = SimpleNamespace(
        deck_id=20,
        new_count=6,
        learn_count=7,
        review_count=8,
        review_uncapped=8,
        review_uncapped_including_children=8,
        rwkv_review_headroom=0,
        children=[],
    )
    tree = SimpleNamespace(children=[pending_scope, ready_scope])
    scripts: list[str] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.web = SimpleNamespace(eval=scripts.append)
    browser._render_data = SimpleNamespace(tree=tree)
    browser._rwkv_pending_deck_ids = browser._deck_ids_in_rwkv_scopes(tree, [10])
    browser._rwkv_unavailable_deck_ids = set()

    browser._render_rwkv_deck_counts()

    assert browser._rwkv_pending_deck_ids == {10, 11}
    assert "[[10, 1, 2, null], [11, 3, 4, null], [20, 6, 7, 8]]" in scripts[0]


def test_deck_browser_renders_unavailable_rwkv_counts_as_question_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(
        tr,
        "decks_rwkv_count_unavailable_tooltip",
        lambda *, count: f"unavailable, due {count}",
        raising=False,
    )
    monkeypatch.setattr(tr, "decks_review_limit_tooltip", lambda **_kwargs: "limit")
    from aqt.deckbrowser import DeckBrowser, RenderDeckNodeContext

    child = SimpleNamespace(
        deck_id=11,
        new_count=0,
        learn_count=0,
        review_count=5,
        review_uncapped_including_children=5,
        children=[],
        collapsed=False,
        filtered=False,
        level=2,
        name="child",
    )
    scope = SimpleNamespace(
        deck_id=10,
        new_count=1,
        learn_count=2,
        review_count=60,
        review_uncapped_including_children=800,
        children=[child],
        collapsed=False,
        filtered=False,
        level=1,
        name="scope",
    )
    tree = SimpleNamespace(children=[scope])
    scripts: list[str] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.web = SimpleNamespace(eval=scripts.append)
    browser._render_data = SimpleNamespace(tree=tree)
    browser._rwkv_pending_deck_ids = browser._deck_ids_in_rwkv_scopes(tree, [10])
    browser._rwkv_unavailable_deck_ids = set()

    browser._mark_rwkv_scope_unavailable(10, "error")

    assert browser._rwkv_pending_deck_ids == set()
    assert browser._rwkv_unavailable_deck_ids == {10, 11}
    html_output = browser._render_deck_node(
        scope,
        RenderDeckNodeContext(
            current_deck_id=0,
            review_limit_labels=browser._review_limit_labels(tree),
        ),
    )
    assert ">?</span>" in html_output
    assert 'title="unavailable, due 800"' in html_output
    assert "(/800)" not in html_output
    assert ">60</span>" not in html_output
    assert "[[10, 1, 2, 60], [11, 0, 0, 5]]" in scripts[-1]
    assert '{"10": "unavailable, due 800", "11": "unavailable, due 5"}' in scripts[-1]
    assert '{"10": ["", ""], "11": ["", ""]}' in scripts[-1]


def test_deck_browser_keeps_pending_counts_when_cache_load_is_deferred() -> None:
    from aqt.deckbrowser import DeckBrowser

    renders: list[set[int]] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.mw = SimpleNamespace(state="deckBrowser")
    browser._rwkv_count_generation = 2
    browser._rwkv_pending_deck_ids = {10, 11}
    browser._render_rwkv_deck_counts = lambda: renders.append(
        set(browser._rwkv_pending_deck_ids)
    )

    browser._finish_rwkv_count_refresh(2, clear_pending=False)
    browser._finish_rwkv_count_refresh(2, clear_pending=True)

    assert renders == [{10, 11}, set()]


def test_deck_browser_reschedule_all_decks_uses_global_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.deckbrowser import DeckBrowser

    calls: list[tuple[object, int | None]] = []

    def reschedule(mw: object, *, deck_id: int | None = None) -> None:
        calls.append((mw, deck_id))

    monkeypatch.setattr(
        rwkv_scheduler,
        "reschedule_rwkv_review_cards_with_progress",
        reschedule,
    )
    mw = object()
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.mw = mw

    browser._reschedule_all_decks_with_rwkv_curve()

    assert calls == [(mw, None)]


def test_overview_renders_pending_rwkv_review_count_as_ellipsis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.overview import Overview
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    scheduler = SimpleNamespace(
        get_queued_cards_without_states=lambda *, fetch_limit: (
            scheduler_pb2.QueuedCards(
                new_count=1,
                learning_count=2,
                review_count=4_000,
                rwkv_review_headroom=10,
            )
        ),
        deck_due_tree=lambda _deck_id: SimpleNamespace(
            new_count=1,
            learn_count=2,
            review_count=4_000,
        ),
    )
    overview = Overview.__new__(Overview)
    overview.mw = SimpleNamespace(
        col=SimpleNamespace(
            sched=scheduler,
            decks=SimpleNamespace(get_current_id=lambda: 10),
            v3_scheduler=lambda: True,
        ),
        button=lambda *args, **kwargs: "",
    )
    overview._rwkv_counts_pending = True

    table = overview._table()

    assert "<span class=review-count>…</span>" in table
    assert "4000" not in table
    assert "review-limit" not in table


def test_overview_renders_before_requesting_rwkv_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.overview import Overview

    events: list[str] = []

    class ImmediateQueryOp:
        def __init__(self, *, parent: object, op: object, success: object) -> None:
            assert callable(op)
            assert callable(success)
            self.parent = parent
            self.op = op
            self.success = success

        def run_in_background(self) -> None:
            pending = self.op(self.parent.col)
            self.success(pending)

    scheduler = SimpleNamespace(counts=lambda: events.append("counts"))
    mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(sched=scheduler),
        web=SimpleNamespace(setFocus=lambda: events.append("focus")),
    )
    overview = Overview.__new__(Overview)
    overview.mw = mw
    overview._refresh_needed = True
    overview._rwkv_count_generation = 0
    overview._rwkv_counts_pending = False
    overview._renderPage = lambda: events.append("page")
    overview._renderBottom = lambda: events.append("bottom")
    monkeypatch.setattr("aqt.overview.QueryOp", ImmediateQueryOp)
    monkeypatch.setattr(
        "aqt.overview.gui_hooks.overview_did_refresh",
        lambda _overview: events.append("hook"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "rwkv_state_cache_loading",
        lambda _mw: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_current_deck_review_queue_scores",
        lambda _mw, **_kwargs: events.append("prepare") or True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "request_rwkv_state_cache_recovery",
        lambda _mw, **_kwargs: events.append("recover"),
    )

    overview.refresh()

    assert events == [
        "prepare",
        "counts",
        "page",
        "bottom",
        "focus",
        "hook",
        "recover",
    ]


def test_overview_count_scoring_does_not_replay_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(rwkv_scheduler, "_current_deck_id", lambda _reviewer: 10)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_deck_config_for_deck_id",
        lambda _reviewer, _deck_id: {},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_instant_order_enabled",
        lambda _config: True,
    )

    def prepare_scores(**kwargs: object) -> None:
        calls.append(bool(kwargs["allow_historical_rebuild"]))

    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_rwkv_review_scores_for_deck",
        prepare_scores,
    )

    rwkv_scheduler.prepare_current_deck_review_queue_scores(object())

    assert calls == [False]


@pytest.mark.parametrize("navigate_away", [False, True])
def test_overview_retries_busy_counts_while_current(
    monkeypatch: pytest.MonkeyPatch, navigate_away: bool
) -> None:
    from aqt.overview import Overview

    queries = []
    timers = []
    renders = []

    def query(*, parent, op, success):
        return SimpleNamespace(
            run_in_background=lambda: queries.append((lambda: op(parent.col), success))
        )

    def finish_query():
        collect, success = queries.pop()
        success(collect())

    ready = iter([False, False, True])
    monkeypatch.setattr("aqt.overview.QueryOp", query)
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_current_deck_review_queue_scores",
        lambda *a, **kw: next(ready),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "request_rwkv_state_cache_recovery", lambda *a, **kw: False
    )
    overview = Overview.__new__(Overview)
    overview.mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(sched=SimpleNamespace(counts=lambda: (0, 0, 2))),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
        web=SimpleNamespace(setFocus=lambda: None),
    )
    overview._rwkv_count_generation = 0
    overview._renderPage = lambda: renders.append(overview._rwkv_counts_pending)
    overview._renderBottom = lambda: None

    overview.refresh()
    finish_query()
    assert renders == [True]
    timers.pop()()
    finish_query()
    assert renders == [True]
    timers.pop()()
    collect, success = queries.pop()
    result = collect()
    if navigate_away:
        overview.mw.state = "review"
    success(result)

    assert renders == ([True] if navigate_away else [True, False])
    assert not timers


@pytest.mark.parametrize("enforce_grade_order", [True, False])
def test_backend_review_input_rows_preserve_grade_order(
    enforce_grade_order: bool,
) -> None:
    object_input = rwkv_scheduler._rwkv_review_input_from_backend_row(
        SimpleNamespace(card_id=1, enforce_grade_order=enforce_grade_order)
    )
    proto_input = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(
        scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(
            card_id=1,
            enforce_grade_order=enforce_grade_order,
        )
    )

    assert object_input is not None
    assert object_input.enforce_grade_order is enforce_grade_order
    assert proto_input.enforce_grade_order is enforce_grade_order


def test_backend_review_input_rows_default_to_enforced_grade_order() -> None:
    object_input = rwkv_scheduler._rwkv_review_input_from_backend_row(
        SimpleNamespace(card_id=1)
    )
    proto_input = rwkv_scheduler._rwkv_review_input_from_backend_proto_row(
        scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row(card_id=1)
    )

    assert object_input is not None
    assert object_input.enforce_grade_order is True
    assert proto_input.enforce_grade_order is True


def test_backend_row_failure_logs_exception_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Backend:
        def rwkv_review_input_rows_for_cards_raw(self, message: bytes) -> bytes:
            raise RuntimeError("backend row failure")

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        response = rwkv_scheduler._rwkv_review_input_rows_backend_response(
            Backend(),
            card_ids=[1],
            include_suspended_review=False,
            include_new_cards=False,
        )

    assert response is None
    record = next(
        record
        for record in caplog.records
        if record.message == "failed to load RWKV review input rows from backend"
    )
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError


def test_rwkv_resolved_preset_cache_invalidates_selected_cards() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }
    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }

    rwkv_scheduler._invalidate_resolved_preset_id_cache(reviewer, card_ids=[1])

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1, 2]) == {
        1: "1000",
        2: "1000",
    }
    assert rpc.preset_id_calls == [[1, 2], [1]]


def test_prepare_stats_retrievability_scores_ignores_review_order() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(
                retrievability={1: 0.75, 3: 0.25, 4: 0.55, 5: 0.71}[card.id]
            )

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            if deck_id == 100:
                return {"id": 1000, "rwkvReviewEnabled": True}
            if deck_id == 200:
                return {"id": 2000, "rwkvReviewEnabled": False}
            if deck_id == 300:
                return {
                    "id": 3000,
                    "other": {"jschoreels.fsrs": {"rwkv_review_enabled": True}},
                }
            if deck_id == 400:
                return {
                    "id": 4000,
                    "other": {"jschoreels.rwkv": {"rwkv_review_enabled": True}},
                }
            raise AssertionError(f"unexpected deck {deck_id}")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            raise AssertionError("stats graph scores should bulk-load card rows")

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                assert "ease between 1 and 4" in sql
                assert "type = 4" in sql
                return []
            assert "from cards" in sql
            assert "id in (1,2,3,4,5)" in sql
            assert "type = 2 and queue in (2, -1)" in sql
            assert "type = 1 and queue in (1, 3)" in sql
            assert "type = 3 and queue in (1, 3)" in sql
            return [
                (1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (2, 20, 200, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (3, 30, 300, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (4, 40, 400, 0, 2, 2, 50, 0, 4, 2500, 5, 1, ""),
                (5, 50, 100, 0, 2, -1, 50, 0, 4, 2500, 5, 1, ""),
            ]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1, 2, 3, 4, 5]

        def get_card(self, card_id: int) -> SimpleNamespace:
            raise AssertionError("stats graph scores should bulk-load card rows")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 3, 4, 5]
    assert rpc.preset_id_calls == [[1, 3, 4, 5]]
    assert rpc.calls == []
    assert len(rpc.stats_calls) == 1
    assert rpc.stats_calls[0]["search"] == "rated:7"
    scores = rpc.stats_calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.75)),
        (3, pytest.approx(0.25)),
        (4, pytest.approx(0.55)),
        (5, pytest.approx(0.71)),
    ]


@pytest.mark.parametrize(
    ("search", "instant_due", "curve_due"),
    [
        ("deck:current is:rwkv:due", True, False),
        ("deck:current -is:rwkv:due", True, False),
        ("deck:current IS:RWKV-CURVE:DUE", False, True),
        ("tag:prefix-is:rwkv:due", False, False),
    ],
)
def test_rwkv_due_search_detection(
    search: str,
    instant_due: bool,
    curve_due: bool,
) -> None:
    assert rwkv_scheduler._search_uses_rwkv_instant_due(search) is instant_due
    assert rwkv_scheduler._search_uses_rwkv_curve_due(search) is curve_due


@pytest.mark.parametrize(
    ("search", "expected"),
    [
        ("is:due", True),
        ("deck:current -is:due", True),
        ("(IS:DUE OR is:new)", True),
        ('"is:due"', True),
        ("is:fsrs:due", False),
        ("is:rwkv:due", False),
        ("is:rwkv-curve:due", False),
        ("tag:x-is:due", False),
        ("front:is:due", False),
        ("is:dues", False),
    ],
)
def test_smart_due_search_detection(search: str, expected: bool) -> None:
    assert rwkv_scheduler._search_uses_smart_due(search) is expected


@pytest.mark.parametrize(
    ("search", "instant_presets", "expected"),
    [
        ("deck:current is:due", True, True),
        # Without RWKV-Instant presets, `is:due` is the stored due date.
        ("deck:current is:due", False, False),
        ("deck:current is:fsrs:due", True, False),
        ("is:rwkv:due", False, True),
        ("is:rwkv-curve:due", False, True),
        ("prop:rwkv:r<0.9", False, True),
        ("prop:r<0.9", True, False),
    ],
)
def test_browser_search_needs_rwkv_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    instant_presets: bool,
    expected: bool,
) -> None:
    config_reads: list[object] = []

    def instant_due_enabled(reviewer: object) -> bool:
        config_reads.append(reviewer)
        return instant_presets

    monkeypatch.setattr(rwkv_scheduler, "rwkv_instant_due_enabled", instant_due_enabled)

    assert rwkv_scheduler.search_needs_rwkv_scores(object(), search) is expected
    if not rwkv_scheduler._search_uses_smart_due(search):
        assert config_reads == []


def test_rwkv_instant_due_enabled_reads_deck_presets() -> None:
    def collection(configs: list[dict[str, object]]) -> SimpleNamespace:
        return SimpleNamespace(
            mw=SimpleNamespace(
                col=SimpleNamespace(
                    decks=SimpleNamespace(all_config=lambda: configs),
                    get_config=lambda _key: None,
                )
            )
        )

    instant = {"rwkvReviewEnabled": False, "rwkvReviewInstantOrderEnabled": True}
    curve_only = {"rwkvReviewEnabled": True, "rwkvReviewInstantOrderEnabled": False}

    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([instant])) is True
    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([curve_only])) is False
    assert rwkv_scheduler.rwkv_instant_due_enabled(collection([])) is False


@pytest.mark.parametrize(
    "search",
    ["deck:current is:rwkv:due", "deck:current is:due"],
)
def test_prepare_stats_due_search_transports_dynamic_desired_retention(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(
            self,
            inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
        ) -> tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewPredictionRequest]],
            int,
        ]:
            return (
                [None] * len(inputs_by_index),
                [
                    (
                        index,
                        RwkvReviewPredictionRequest(review_input=review_input),
                    )
                    for index, review_input in inputs_by_index
                ],
                0,
            )

        def predict_review_requests(
            self,
            requests: Sequence[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.review_inputs.extend(request.review_input for request in requests)
            return [RwkvReviewPrediction(retrievability=0.60) for _request in requests]

    base_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        target_retentions=(0.90, 0.90, 0.90, 0.90),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, base_input)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    rpc = _RwkvQueueScoreRpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        sched=SimpleNamespace(
            _timing_today=lambda: SimpleNamespace(
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )
        ),
        get_card=lambda card_id: SimpleNamespace(id=card_id),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))

    def dynamic_desired_retention(
        *,
        collection: object,
        cards: Sequence[object],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, SimpleNamespace]:
        assert collection is col
        assert [getattr(card, "id") for card in cards] == [1]
        assert current_desired_retentions == {1: pytest.approx(0.90)}
        return {1: SimpleNamespace(desired_retention=0.40)}

    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda _reviewer: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **_kwargs: input_build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: dynamic_desired_retention,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_fresh_rwkv_review_queue_score_map",
        lambda _reviewer: {},
    )
    # A preset uses RWKV-Instant, so plain `is:due` needs eligibility inputs.
    monkeypatch.setattr(rwkv_scheduler, "rwkv_instant_due_enabled", lambda _r: True)

    backend = Backend()
    previous_backend = set_reviewer_backend(backend)
    try:
        status = prepare_stats_retrievability_scores(reviewer, search)
    finally:
        set_reviewer_backend(previous_backend)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert rpc.stats_calls[0]["instant_due"] is True
    assert len(backend.review_inputs) == 1
    assert backend.review_inputs[0].target_retentions == pytest.approx(
        (0.40, 0.40, 0.40, 0.40)
    )
    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert isinstance(scores, list)
    assert len(scores) == 1
    score = scores[0]
    assert getattr(score, "retrievability") == pytest.approx(0.60)
    assert score.HasField("target_retention")
    assert getattr(score, "target_retention") == pytest.approx(0.40)


@pytest.mark.parametrize(
    (
        "search",
        "order",
        "prepare_instant_due",
        "prepare_curve_due",
        "prepare_curve_retrievability",
    ),
    [
        (
            '"deck:Japan::1. Vocabulary" prop:rwkv:r<0.9',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" prop:rwkv-curve:r<0.9',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            False,
            True,
        ),
        (
            '"deck:Japan::1. Vocabulary"',
            FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            False,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" is:rwkv:due',
            FilteredDeckConfig.SearchTerm.DUE,
            True,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" is:rwkv-curve:due',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            True,
            False,
        ),
    ],
)
def test_filtered_deck_retrievability_prepares_rwkv_candidate_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    order: int,
    prepare_instant_due: bool,
    prepare_curve_due: bool,
    prepare_curve_retrievability: bool,
) -> None:
    class Collection:
        def __init__(self) -> None:
            self.build_calls: list[tuple[tuple[str, ...], str]] = []

        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            self.build_calls.append((searches, joiner))
            return "union search" if joiner == "OR" else "restricted search"

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=9999,
                order=order,
            )
        ]
    )
    prepared: list[tuple[object, str, bool, bool, bool]] = []

    def prepare(
        reviewer: object,
        search: str,
        *,
        warm_up_if_needed: bool = False,
        allow_full_replay: bool = True,
        prepare_instant_due: bool = False,
        prepare_curve_due: bool = False,
        prepare_curve_retrievability: bool = False,
        snapshot_key: str | None = None,
    ) -> rwkv_scheduler.RwkvStatsPreparationStatus:
        assert warm_up_if_needed
        assert allow_full_replay
        assert snapshot_key == rwkv_scheduler.RWKV_FILTERED_BUILD_SNAPSHOT_KEY
        prepared.append(
            (
                reviewer,
                search,
                prepare_instant_due,
                prepare_curve_due,
                prepare_curve_retrievability,
            )
        )
        return rwkv_scheduler.RwkvStatsPreparationStatus.READY

    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_stats_retrievability_scores",
        prepare,
    )

    status = prepare_filtered_deck_retrievability_scores(reviewer, config)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert col.build_calls == [
        ((search,), "OR"),
        (("union search", "-is:suspended"), "AND"),
    ]
    assert prepared == [
        (
            reviewer,
            "restricted search",
            prepare_instant_due,
            prepare_curve_due,
            prepare_curve_retrievability,
        )
    ]


def test_filtered_deck_candidate_scoring_excludes_suspended_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Collection:
        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            return f" {joiner} ".join(f"({search})" for search in searches)

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=100,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
            for search in ("deck:Japanese", "tag:vocabulary")
        ]
    )
    prepared: list[str] = []

    def prepare(
        reviewer: object, search: str, **kwargs: Any
    ) -> rwkv_scheduler.RwkvStatsPreparationStatus:
        prepared.append(search)
        return rwkv_scheduler.RwkvStatsPreparationStatus.READY

    monkeypatch.setattr(rwkv_scheduler, "prepare_stats_retrievability_scores", prepare)

    status = prepare_filtered_deck_retrievability_scores(reviewer, config)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert prepared == ["((deck:Japanese) OR (tag:vocabulary)) AND (-is:suspended)"]
    assert "is:buried" not in prepared[0]
    assert "deck:filtered" not in prepared[0]


def test_filtered_deck_invalid_search_reports_search_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo such as `is:rwkv:r<.95` shows Anki's search error, not an RWKV one."""

    from anki.errors import SearchError

    class Collection:
        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            raise SearchError("Invalid search", None, None, None)

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search='"deck:Japan::1. Vocabulary" is:rwkv:r<.95',
                limit=9999,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
        ]
    )
    prepare = MagicMock()
    monkeypatch.setattr(rwkv_scheduler, "prepare_stats_retrievability_scores", prepare)

    with pytest.raises(SearchError):
        prepare_filtered_deck_retrievability_scores(reviewer, config)
    prepare.assert_not_called()


def test_filtered_deck_fsrs_retrievability_does_not_prepare_rwkv_scores() -> None:
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=object()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search='"deck:Japan::1. Vocabulary" prop:r<0.9',
                limit=9999,
                order=FilteredDeckConfig.SearchTerm.DUE,
            )
        ]
    )

    assert prepare_filtered_deck_retrievability_scores(reviewer, config) is None


def test_filtered_deck_retrievability_warms_cold_rwkv_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(db=object())),
    )
    set_reviewer_backend(object())  # type: ignore[arg-type]
    warmups: list[object] = []

    def warm_up(candidate: object) -> bool:
        warmups.append(candidate)
        return True

    monkeypatch.setattr(rwkv_scheduler, "_warm_up_reviewer_backend", warm_up)

    assert rwkv_scheduler._prepare_reviewer_backend_for_filtered_deck(reviewer)
    assert warmups == [reviewer]


@pytest.fixture
def rwkv_filtered_deck_context(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SimpleNamespace, FilteredDeckConfig]:
    import aqt
    from aqt.operations import scheduling

    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(), review_order=0, card_count=1
    )
    col = reviewer.mw.col
    col.find_cards = lambda search, order=False: [1]
    col.build_search_string = lambda *searches, joiner="AND": f" {joiner} ".join(
        searches
    )
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search="deck:current",
                limit=100,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
        ]
    )
    monkeypatch.setattr(aqt, "mw", None)
    monkeypatch.setattr(
        scheduling,
        "_run_preserving_rwkv_state",
        lambda col, mutation, **kwargs: mutation(),
    )
    monkeypatch.setattr(
        scheduling.tr,
        "qt_misc_rwkv_filtered_deck_preparation_failed",
        lambda: "RWKV filtered-deck preparation failed",
    )
    return reviewer, config


@pytest.mark.parametrize("operation", ["rebuild", "update"])
@pytest.mark.parametrize("outcome", ["ready", "prediction_error", "state_advance"])
def test_filtered_deck_waits_for_busy_backend_before_mutating(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
    operation: str,
    outcome: str,
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    class Backend:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.generation = 7
            self.predict_calls = 0

        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=5)
                if outcome == "state_advance":
                    self.generation += 1
            elif outcome == "prediction_error":
                raise RuntimeError("prediction failed")
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def state_generation(self) -> int:
            return self.generation

    reviewer, config = rwkv_filtered_deck_context
    col = reviewer.mw.col
    deck = FilteredDeckForUpdate(id=200, name="Anatomie 🩺", config=config)
    col.sched.get_or_create_filtered_deck = lambda **kwargs: deck
    mutations: list[int] = []

    def rebuild(deck_id: int) -> collection_pb2.OpChangesWithCount:
        mutations.append(deck_id)
        return collection_pb2.OpChangesWithCount(count=1)

    def update(deck: FilteredDeckForUpdate) -> collection_pb2.OpChangesWithId:
        mutations.append(deck.id)
        return collection_pb2.OpChangesWithId(id=deck.id)

    col.sched.rebuild_filtered_deck = rebuild
    col.sched.add_or_update_filtered_deck = update
    backend = Backend()
    set_reviewer_backend(backend)
    attempted = threading.Event()
    errors: list[Exception] = []
    results: list[object] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    @contextmanager
    def observe_nonblocking_access(**kwargs: Any) -> Iterator[object]:
        # Observe the busy result before releasing the competing prediction.
        with original_access(**kwargs) as active_backend:
            attempted.set()
            yield active_backend

    def access(**kwargs: Any) -> Any:
        if threading.current_thread() is filtered:
            if not kwargs.get("wait_for_access"):
                return observe_nonblocking_access(**kwargs)
            attempted.set()
        return original_access(**kwargs)

    monkeypatch.setattr(
        rwkv_scheduler, "_try_reviewer_backend_prediction_access", access
    )

    def prepare_background() -> None:
        prepare_stats_retrievability_scores(reviewer, "deck:background")

    def prepare_filtered() -> None:
        try:
            results.append(
                scheduling._rebuild_filtered_deck(col, DeckId(200))
                if operation == "rebuild"
                else scheduling._add_or_update_filtered_deck(col, deck)
            )
        except Exception as exc:
            errors.append(exc)

    background = threading.Thread(target=prepare_background)
    filtered = threading.Thread(target=prepare_filtered)
    try:
        background.start()
        assert backend.started.wait(timeout=5)
        filtered.start()
        assert attempted.wait(timeout=5)
        assert mutations == []
    finally:
        backend.release.set()
        background.join(timeout=5)
        if filtered.ident is not None:
            filtered.join(timeout=5)

    assert not background.is_alive()
    assert not filtered.is_alive()
    if outcome == "ready":
        assert errors == []
        assert not any(
            record.message.startswith("RWKV filtered-deck preparation failed")
            for record in caplog.records
        )
        assert mutations == [200]
        assert results == [
            collection_pb2.OpChangesWithCount(count=1)
            if operation == "rebuild"
            else collection_pb2.OpChangesWithId(id=200)
        ]
        call = col._backend.stats_calls[-1]
        # Filtered builds read scores published under their reserved key.
        assert call["search"] == rwkv_scheduler.RWKV_FILTERED_BUILD_SNAPSHOT_KEY
        assert [score.retrievability for score in call["scores"]] == [
            pytest.approx(0.64)
        ]
    else:
        assert mutations == []
        assert results == []
        assert len(errors) == 1
        assert isinstance(errors[0], RuntimeError)
        assert str(errors[0]) == "RWKV filtered-deck preparation failed"
        message = next(
            record.message
            for record in caplog.records
            if record.message.startswith("RWKV filtered-deck preparation failed")
        )
        assert (
            f"operation={'rebuild' if operation == 'rebuild' else 'add_or_update'}"
            in message
        )
        assert "deck_id=200" in message
        assert "deck_name='Anatomie 🩺'" in message
        assert "status=failed" in message
        assert "'search': 'deck:current'" in message
        assert "'order': 'RETRIEVABILITY_ASCENDING'" in message
        reason = "exception" if outcome == "prediction_error" else "state_changed"
        assert any(
            record.message.startswith("RWKV filtered-deck scoring stopped")
            and f"reason={reason}" in record.message
            for record in caplog.records
        )
        if outcome == "prediction_error":
            record = next(
                record
                for record in caplog.records
                if record.message.startswith("RWKV stats retrievability scoring failed")
            )
            assert "phase=fallback_scoring" in record.message
            assert record.exc_info is not None
            assert str(record.exc_info[1]) == "prediction failed"


def test_filtered_deck_warmup_failure_logs_both_filters(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    reviewer, config = rwkv_filtered_deck_context
    config.search_terms.add(
        search="tag:inactive", limit=0, order=FilteredDeckConfig.SearchTerm.RANDOM
    )
    config.reschedule = True
    deck = FilteredDeckForUpdate(id=200, name="Anatomie", config=config)
    set_reviewer_backend(object())  # type: ignore[arg-type]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_filtered_deck",
        lambda reviewer: False,
    )

    with pytest.raises(RuntimeError, match="RWKV filtered-deck preparation failed"):
        scheduling._prepare_filtered_deck_retrievability_scores(
            reviewer.mw.col, deck, operation="rebuild"
        )

    messages = [record.message for record in caplog.records]
    assert any(
        "reason=warmup_not_ready phase=warmup status=failed" in message
        for message in messages
    )
    message = next(
        message
        for message in messages
        if message.startswith("RWKV filtered-deck preparation failed")
    )
    assert "reschedule=True" in message
    assert (
        "'filter': 1, 'search': 'deck:current', 'limit': 100, "
        "'order': 'RETRIEVABILITY_ASCENDING'" in message
    )
    assert (
        "'filter': 2, 'search': 'tag:inactive', 'limit': 0, 'order': 'RANDOM'"
        in message
    )


def test_filtered_deck_random_filters_log_scores_not_required(
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    reviewer, config = rwkv_filtered_deck_context
    config.search_terms[
        0
    ].search = '"deck:Medizin 🩺::Ankiphil - Vorklinik::Anatomie" is:due prop:due>-7'
    config.search_terms[0].order = FilteredDeckConfig.SearchTerm.RANDOM
    config.search_terms.add(
        search="(is:due OR is:new) tag:#Ankiphil_Vorklinik_v6.0::#Fächer::Anatomie::Blut",
        limit=100,
        order=FilteredDeckConfig.SearchTerm.RANDOM,
    )
    deck = FilteredDeckForUpdate(id=200, name="Anatomie", config=config)

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        scheduling._prepare_filtered_deck_retrievability_scores(
            reviewer.mw.col, deck, operation="rebuild"
        )

    assert any("status=not_required" in record.message for record in caplog.records)
    assert not any(
        record.levelname in {"WARNING", "ERROR"} for record in caplog.records
    )


def test_filtered_deck_prepares_scores_when_concurrent_stats_are_deferred(
    monkeypatch: pytest.MonkeyPatch,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    class Backend:
        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

    reviewer, config = rwkv_filtered_deck_context
    backend = Backend()
    set_reviewer_backend(backend)
    deferred = threading.Event()
    release = threading.Event()
    filtered_started = threading.Event()
    statuses: dict[str, rwkv_scheduler.RwkvStatsPreparationStatus | None] = {}
    original_finish = rwkv_scheduler._finish_rwkv_stats_prepare
    original_begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def finish(*args: Any) -> None:
        if threading.current_thread() is stats:
            deferred.set()
            assert release.wait(timeout=5)
        original_finish(*args)

    def begin(key: rwkv_scheduler.RwkvStatsPrepareKey) -> Any:
        result = original_begin(key)
        if threading.current_thread() is filtered:
            filtered_started.set()
        return result

    monkeypatch.setattr(rwkv_scheduler, "_finish_rwkv_stats_prepare", finish)
    monkeypatch.setattr(rwkv_scheduler, "_begin_rwkv_stats_prepare", begin)

    def prepare_stats() -> None:
        statuses["stats"] = prepare_stats_retrievability_scores(
            reviewer, "deck:current"
        )

    def prepare_filtered() -> None:
        statuses["filtered"] = prepare_filtered_deck_retrievability_scores(
            reviewer, config
        )

    stats = threading.Thread(target=prepare_stats)
    filtered = threading.Thread(target=prepare_filtered)
    try:
        with rwkv_scheduler._try_reviewer_backend_prediction_access(
            expected_backend=backend,
        ) as active_backend:
            assert active_backend is backend
            stats.start()
            assert deferred.wait(timeout=5)
            filtered.start()
            assert filtered_started.wait(timeout=5)
    finally:
        release.set()
        stats.join(timeout=5)
        if filtered.ident is not None:
            filtered.join(timeout=5)

    assert not stats.is_alive()
    assert not filtered.is_alive()
    assert statuses == {
        "stats": rwkv_scheduler.RwkvStatsPreparationStatus.PENDING,
        "filtered": rwkv_scheduler.RwkvStatsPreparationStatus.READY,
    }
    call = reviewer.mw.col._backend.stats_calls[-1]
    assert [score.retrievability for score in call["scores"]] == [pytest.approx(0.64)]


def test_filtered_deck_rebuild_waits_through_qt_background_tasks(
    monkeypatch: pytest.MonkeyPatch,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    import aqt
    from anki.scheduler import FilteredDeckForUpdate
    from aqt import operations
    from aqt.operations import scheduling
    from aqt.qt import QCoreApplication, QEventLoop, QTimer
    from aqt.taskman import TaskManager

    class Backend:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.predict_calls = 0

        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=5)
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

    app = QCoreApplication.instance() or QCoreApplication([])
    reviewer, config = rwkv_filtered_deck_context
    mw = reviewer.mw
    mw.reviewer = reviewer
    mw.weakref = lambda: mw
    progress_events: list[str] = []
    background_events: list[str] = []
    mw.progress = SimpleNamespace(
        start=lambda **kwargs: progress_events.append("started"),
        finish=lambda: progress_events.append("finished"),
    )
    mw._increase_background_ops = lambda: background_events.append("started")
    mw._decrease_background_ops = lambda: background_events.append("finished")
    taskman = TaskManager(mw)
    mw.taskman = taskman
    monkeypatch.setattr(aqt, "mw", mw)
    monkeypatch.setattr(operations, "on_op_finished", lambda *args: None)
    deck = FilteredDeckForUpdate(id=200, config=config)
    mw.col.sched.get_or_create_filtered_deck = lambda **kwargs: deck
    worker_threads: list[bool] = []

    def rebuild(deck_id: int) -> collection_pb2.OpChangesWithCount:
        assert deck_id == 200
        worker_threads.append(threading.current_thread() is not threading.main_thread())
        return collection_pb2.OpChangesWithCount(count=1)

    mw.col.sched.rebuild_filtered_deck = rebuild
    backend = Backend()
    set_reviewer_backend(backend)
    loop = QEventLoop()
    waiting: list[tuple[bool, list[bool], list[str]]] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    def observe_waiting() -> None:
        waiting.append(
            (
                threading.current_thread() is threading.main_thread(),
                list(worker_threads),
                list(background_events),
            )
        )
        backend.release.set()

    def access(**kwargs: Any) -> Any:
        if kwargs.get("wait_for_access"):
            taskman.run_on_main(observe_waiting)
        return original_access(**kwargs)

    monkeypatch.setattr(
        rwkv_scheduler, "_try_reviewer_backend_prediction_access", access
    )
    results: list[int] = []
    errors: list[Exception] = []

    def success(result: collection_pb2.OpChangesWithCount) -> None:
        assert threading.current_thread() is threading.main_thread()
        results.append(result.count)
        loop.quit()

    def failure(error: Exception) -> None:
        errors.append(error)
        loop.quit()

    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(5_000)
    holder = taskman.run_in_background(
        lambda: prepare_stats_retrievability_scores(reviewer, "deck:background"),
        uses_collection=False,
    )
    try:
        assert backend.started.wait(timeout=5)
        scheduling.rebuild_filtered_deck(parent=mw, deck_id=DeckId(200)).success(
            success
        ).failure(failure).run_in_background()
        loop.exec()
        assert errors == []
        assert waiting == [(True, [], ["started"])]
        assert results == [1]
        assert worker_threads == [True]
        assert background_events == ["started", "finished"]
        assert progress_events == ["started", "finished"]
        # Stats can defer publication while the filtered operation holds access.
        assert holder.result(timeout=5) in {
            rwkv_scheduler.RwkvStatsPreparationStatus.READY,
            rwkv_scheduler.RwkvStatsPreparationStatus.PENDING,
        }
    finally:
        timeout.stop()
        backend.release.set()
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()
        app.processEvents()


def test_filtered_deck_curve_due_uses_current_curve_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    due_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        current_elapsed_days=7,
        target_retentions=(0.8, 0.8, 0.8, 0.8),
    )
    future_input = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        current_elapsed_days=2,
        target_retentions=(0.9, 0.9, 0.9, 0.9),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, due_input), (2, future_input)]},
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **_kwargs: input_build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolve_dynamic_desired_retentions_for_input_build",
        lambda _reviewer, build: build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_curve_enabled_input_build",
        lambda _reviewer, build: build,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_predictions_for_inputs",
        lambda *_args, **_kwargs: [
            RwkvReviewPrediction(
                retrievability=0.7,
                curve_retrievability=0.6,
                current_interval=5,
            ),
            RwkvReviewPrediction(
                retrievability=0.9,
                curve_retrievability=0.8,
                current_interval=5,
            ),
        ],
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_fresh_rwkv_review_queue_score_map",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_filtered_deck_intervening_reviews_by_card_id",
        lambda _reviewer, _inputs: {1: 3},
    )

    backend = SimpleNamespace(cached_review_input_predictions=lambda _inputs: None)
    previous_backend = set_reviewer_backend(backend)  # type: ignore[arg-type]
    try:
        result = rwkv_scheduler._rwkv_stats_graph_scores_for_search(
            reviewer=SimpleNamespace(),
            search="is:rwkv-curve:due",
            prepare_instant_due=True,
            prepare_curve_due=True,
            prepare_curve_retrievability=True,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert result is not None
    assert result.scores == [(1, 0.7), (2, 0.9)]
    assert result.curve_scores == [(1, 0.6), (2, 0.8)]
    assert result.target_retentions_by_card_id == {1: 0.8, 2: 0.9}
    assert result.intervening_reviews_by_card_id == {1: 3}
    assert result.curve_due_card_ids == frozenset({1})


def test_stats_score_transport_includes_due_metadata() -> None:
    class Backend:
        def __init__(self) -> None:
            self.scores: list[object] = []
            self.instant_due: bool | None = None

        def set_rwkv_stats_graph_scores(
            self,
            *,
            search: str,
            scores: list[object],
            instant_due: bool,
        ) -> None:
            assert search == "is:rwkv:due"
            self.scores = scores
            self.instant_due = instant_due

    backend = Backend()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    rwkv_scheduler._set_rwkv_stats_graph_scores(
        reviewer,
        "is:rwkv:due",
        [(1, 0.7), (2, 0.9)],
        target_retentions_by_card_id={1: 0.8},
        intervening_reviews_by_card_id={1: 3},
        curve_due_card_ids={2},
        curve_retrievabilities_by_card_id={1: 0.6},
        instant_due=True,
    )
    assert backend.instant_due is True

    first, second = backend.scores
    assert getattr(first, "target_retention") == pytest.approx(0.8)
    assert getattr(first, "intervening_reviews") == 3
    assert getattr(first, "curve_retrievability") == pytest.approx(0.6)
    assert not first.HasField("curve_due")
    assert second.HasField("curve_due")
    assert getattr(second, "curve_due") is True


def test_stats_graph_scores_build_direct_review_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.64 for _ in requests]

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=SimpleNamespace(),
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_stats_graph_scheduling_states",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("stats scoring should build RWKV inputs directly")
        ),
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer, card_ids=[1]
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.64))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.identity == RwkvReviewIdentity(
        card_id=1,
        note_id=10,
        deck_id=100,
        preset_id=1000,
    )
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "review"
    assert review_input.current_elapsed_days == 39
    assert review_input.target_retentions == (0.86, 0.86, 0.86, 0.86)


def test_stats_graph_scores_build_direct_new_card_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    card_id = (now - 90_000) * 1000

    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.83 for _ in requests]

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1000,
                "rwkvReviewEnabled": True,
                "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=now,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            return [(card_id, 10, 100, 0, 0, 0, 50, 0, 0, 0, 0, 0, "")]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=SimpleNamespace(),
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[card_id],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(card_id, pytest.approx(0.83))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_stats_graph_scores_backend_card_rows_can_include_new_cards() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.83 for _ in requests]

    class Rpc:
        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            assert card_ids == [1]
            assert include_suspended_review is True
            assert include_disabled_decks is False
            assert include_new_cards is True
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=0,
                        card_queue=0,
                        card_due=50,
                        interval_days=0,
                        ease_factor=0,
                        reps=0,
                        lapses=0,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="new",
                        current_elapsed_days=1,
                        current_elapsed_seconds=90_000,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Rpc(),
                db=object(),
                sched=Scheduler(),
            )
        )
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1],
            include_new_cards=True,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.83))]
    assert len(runtime.query_inputs) == 1
    assert runtime.query_inputs[0].current_normal_state_kind == "new"


def test_stats_graph_scores_use_backend_review_input_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.71 for _ in requests]

    class Rpc:
        def rwkv_review_input_rows_for_cards(
            self,
            *,
            card_ids: list[int],
            include_suspended_review: bool,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            assert card_ids == [1]
            assert include_suspended_review is True
            assert include_disabled_decks is False
            assert include_new_cards is False
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            raise AssertionError("backend row path should not query cards directly")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Rpc(),
                db=DB(),
                sched=Scheduler(),
            )
        )
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_stats_graph_scheduling_states",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("backend rows should build RWKV inputs directly")
        ),
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.71))]
    assert len(runtime.query_inputs) == 1
    review_input = runtime.query_inputs[0]
    assert review_input.identity == RwkvReviewIdentity(
        card_id=1,
        note_id=10,
        deck_id=100,
        preset_id=rwkv_scheduler._stable_preset_id("addon-preset"),
    )
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "review"
    assert review_input.current_elapsed_days == 39
    assert review_input.current_elapsed_seconds is None
    assert review_input.target_retentions == (0.86, 0.86, 0.86, 0.86)


def test_prepare_stats_uses_backend_search_review_input_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.search_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
            self.search_row_calls.append(
                {
                    "search": search,
                    "include_suspended_review": include_suspended_review,
                    "include_disabled_decks": include_disabled_decks,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            raise AssertionError("stats graph should use backend search rows")

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.search_row_calls == [
        {
            "search": "rated:7",
            "include_suspended_review": True,
            "include_disabled_decks": False,
        }
    ]
    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.69)),
    ]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]


def test_prepare_stats_reuses_fresh_review_queue_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
            assert search == "rated:7"
            assert include_suspended_review is True
            assert include_disabled_decks is False
            rows = []
            for card_id in (1, 2):
                rows.append(
                    SimpleNamespace(
                        card_id=card_id,
                        note_id=card_id * 10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                )
            return SimpleNamespace(
                rows=rows,
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=2,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        rwkv_scheduler._set_rwkv_review_queue_scores(reviewer, 100, [(1, 0.42)])
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        2
    ]
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.42)),
        (2, pytest.approx(0.69)),
    ]


def test_prepare_stats_ignores_stale_review_queue_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.69 for _ in requests]

    class Rpc(_RwkvQueueScoreRpc):
        def rwkv_review_input_rows_for_search(
            self,
            *,
            search: str,
            include_suspended_review: bool,
            include_disabled_decks: bool,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="addon-preset",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=512,
                    )
                ],
                loaded_cards=1,
                cards_with_supported_state=1,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=1,
            )

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Collection:
        def __init__(self, rpc: Rpc) -> None:
            self._backend = rpc
            self.db = object()
            self.sched = Scheduler()

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        rwkv_scheduler._set_rwkv_review_queue_scores(
            reviewer,
            100,
            [(1, 0.42)],
            fresh_for_backend_state=False,
        )
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        set_reviewer_backend(previous_backend)

    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.69)),
    ]


def test_stats_graph_scores_filters_disabled_decks_in_sql() -> None:
    class Runtime(_SharedReviewRuntime):
        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            self.query_inputs.extend(request.review_input for request in requests)
            return [0.73 for _ in requests]

    class Decks:
        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=100), SimpleNamespace(id=200)]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": deck_id == 100,
                "desiredRetention": 0.86,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class Rpc:
        def __init__(self) -> None:
            self.preset_id_calls: list[list[int]] = []

        def get_fsrs_preset_ids_for_cards(
            self,
            card_ids: list[int],
        ) -> SimpleNamespace:
            self.preset_id_calls.append(card_ids)
            return SimpleNamespace(
                items=[
                    SimpleNamespace(card_id=card_id, preset_id="1000")
                    for card_id in card_ids
                ]
            )

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            assert "id in (1,2)" in sql
            assert "case when odid != 0 then odid else did end" in sql
            assert "in (100)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    rpc = Rpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=DB(),
                decks=Decks(),
                sched=Scheduler(),
            )
        )
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        scores = rwkv_scheduler._rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=[1, 2],
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert scores == [(1, pytest.approx(0.73))]
    assert [review_input.identity.card_id for review_input in runtime.query_inputs] == [
        1
    ]
    assert rpc.preset_id_calls == [[1]]


def test_rwkv_reschedule_items_use_current_interval_and_s90() -> None:
    class Backend:
        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("reschedule should batch predictions")

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            return [
                RwkvReviewPrediction(
                    retrievability=0.50,
                    current_interval=11 + candidate.card.id,
                    current_s90=21 + candidate.card.id,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=999,
                        easy=4,
                    ),
                    s90_overrides=RwkvIntervalOverride(
                        again=5,
                        hard=6,
                        good=999,
                        easy=8,
                    ),
                )
                for candidate in candidates
            ]

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            if deck_id == 100:
                return {
                    "id": 1000,
                    "rwkvReviewEnabled": True,
                    "rwkvReviewBatchSize": 64,
                }
            if deck_id == 200:
                return {
                    "id": 2000,
                    "rwkvReviewEnabled": False,
                    "rwkvReviewInstantOrderEnabled": True,
                }
            raise AssertionError(f"unexpected deck {deck_id}")

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                return []
            assert "from cards" in sql
            assert "id in (1,2,3)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [
                (1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
                (2, 20, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
                (3, 30, 200, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data),
            ]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(Backend())
    try:
        items = rwkv_scheduler._rwkv_review_reschedule_items(reviewer, [1, 2, 3])
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.preset_id_calls == [[1, 2, 3]]
    assert [
        (item.card_id, item.interval_days, item.elapsed_days, item.s90)
        for item in items
    ] == [
        (1, 12, 39, 22),
        (2, 13, 39, 23),
    ]


def test_rwkv_reschedule_uses_fixed_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = [
        (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id + 1000))
        for card_id in range(1, 130)
    ]
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={8192: inputs},
        loaded_rows=len(inputs),
        parsed_cards=len(inputs),
        cards_with_state=len(inputs),
        disabled_config_cards=0,
        eligible_cards=len(inputs),
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    prediction_batches: list[tuple[int, int]] = []

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
    ) -> list[RwkvReviewPrediction]:
        prediction_batches.append((len(inputs_by_card_id), batch_size))
        return [
            RwkvReviewPrediction(
                retrievability=0.5,
                current_interval=10,
                current_s90=20,
            )
            for _ in inputs_by_card_id
        ]

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_predictions_for_inputs",
        predict,
    )

    items = rwkv_scheduler._rwkv_review_reschedule_items_from_input_build(input_build)

    assert len(items) == 129
    assert prediction_batches == [(128, 128), (1, 128)]


def test_rwkv_reschedule_card_ids_use_requested_deck_tree() -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "did in (100,101)" in sql
            assert "queue = ?" in sql
            assert args == (2,)
            return [1, 2]

    class Decks:
        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

    mw = SimpleNamespace(col=SimpleNamespace(db=DB(), decks=Decks()))

    assert rwkv_scheduler._rwkv_review_reschedule_card_ids(mw, deck_id=100) == [
        1,
        2,
    ]


def test_rwkv_reschedule_items_use_backend_deck_review_rows() -> None:
    class Backend:
        def __init__(self) -> None:
            self.requests: list[RwkvReviewPredictionRequest] = []

        def cached_review_input_predictions(
            self,
            inputs_by_index: list[tuple[int, RwkvReviewInput]],
        ) -> tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewPredictionRequest]],
            int,
        ]:
            return (
                [None] * len(inputs_by_index),
                [
                    (
                        index,
                        RwkvReviewPredictionRequest(review_input=review_input),
                    )
                    for index, review_input in inputs_by_index
                ],
                0,
            )

        def predict_review_requests(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[RwkvReviewPrediction]:
            self.requests.extend(requests)
            return [
                RwkvReviewPrediction(
                    retrievability=0.50,
                    current_interval=10 + request.review_input.identity.card_id,
                    current_s90=20 + request.review_input.identity.card_id,
                )
                for request in requests
            ]

    class Rpc:
        def __init__(self) -> None:
            self.deck_row_calls: list[dict[str, object]] = []

        def rwkv_review_input_rows_for_deck_review_queue(
            self,
            *,
            deck_id: int,
            include_disabled_decks: bool,
            include_new_cards: bool,
        ) -> SimpleNamespace:
            self.deck_row_calls.append(
                {
                    "deck_id": deck_id,
                    "include_disabled_decks": include_disabled_decks,
                    "include_new_cards": include_new_cards,
                }
            )
            return SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        card_id=1,
                        note_id=10,
                        deck_id=100,
                        preset_id="1000",
                        card_type=2,
                        card_queue=2,
                        card_due=50,
                        interval_days=4,
                        ease_factor=2500,
                        reps=5,
                        lapses=1,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=39,
                        target_retention=0.86,
                        batch_size=64,
                    ),
                    SimpleNamespace(
                        card_id=2,
                        note_id=20,
                        deck_id=101,
                        preset_id="1000",
                        card_type=2,
                        card_queue=2,
                        card_due=52,
                        interval_days=6,
                        ease_factor=2400,
                        reps=7,
                        lapses=0,
                        day_offset=42,
                        current_state_kind="normal",
                        current_normal_state_kind="review",
                        current_elapsed_days=36,
                        target_retention=0.86,
                        batch_size=64,
                    ),
                ],
                loaded_cards=2,
                cards_with_supported_state=2,
                disabled_config_cards=0,
                deck_configs=1,
                searched_cards=3,
            )

    rpc = Rpc()

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": deck_id == 100,
                "rwkvReviewInstantOrderEnabled": deck_id == 101,
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc, decks=Decks()))
    )
    backend = Backend()
    previous_backend = set_reviewer_backend(backend)
    try:
        items = rwkv_scheduler._rwkv_review_reschedule_items_for_deck(
            reviewer,
            100,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert rpc.deck_row_calls == [
        {"deck_id": 100, "include_disabled_decks": True, "include_new_cards": False}
    ]
    assert [request.review_input.identity.card_id for request in backend.requests] == [
        1,
    ]
    assert [
        (
            item.card_id,
            item.interval_days,
            item.elapsed_days,
            item.s90,
            item.target_retention,
        )
        for item in items or []
    ] == [
        (1, 11, 39, 21, pytest.approx(0.86)),
    ]


def test_apply_rwkv_review_reschedule_includes_target_retention() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.requests: list[scheduler_pb2.RwkvReviewRescheduleRequest] = []

        def apply_rwkv_review_reschedule_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewRescheduleRequest()
            request.ParseFromString(message)
            self.requests.append(request)
            return b""

    rpc = Rpc()
    mw = SimpleNamespace(col=SimpleNamespace(_backend=rpc))

    rwkv_scheduler._apply_rwkv_review_reschedule(
        mw,
        [
            rwkv_scheduler.RwkvReviewRescheduleItem(
                card_id=1,
                interval_days=12,
                elapsed_days=4,
                s90=9.5,
                target_retention=0.50,
            )
        ],
    )

    item = rpc.requests[0].items[0]
    assert item.card_id == 1
    assert item.target_retention == pytest.approx(0.50)


def test_prepare_stats_retrievability_scores_waits_for_pending_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def cache_snapshot(self) -> object:
            return object()

        def restore_cache_snapshot(self, snapshot: object) -> None:
            pass

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("stats graph scores should use batch prediction")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            if "from revlog" in sql:
                assert "ease between 1 and 4" in sql
                assert "type = 4" in sql
                return []
            assert "from cards" in sql
            assert "id in (1)" in sql
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, "")]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1]

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(Backend())
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] = 0
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS", 1.0)
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS", 0.001)

    def finish_warmup() -> None:
        time.sleep(0.01)
        rwkv_scheduler._reviewer_backend_warmup_pending_generations.pop(key, None)
        rwkv_scheduler._reviewer_backend_warmup_states[key] = None

    thread = threading.Thread(target=finish_warmup)
    thread.start()
    try:
        prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        thread.join()
        set_reviewer_backend(previous_backend)

    assert len(rpc.stats_calls) == 1
    scores = rpc.stats_calls[0]["scores"]
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [
        (1, pytest.approx(0.64)),
    ]


@pytest.mark.parametrize(
    ("search", "wait_for_warmup", "expected_waits"),
    [
        ("rated:7", True, 1),
        ("rated:7", False, 0),
        ("prop:rwkv:r<0.9", False, 1),
        ("prop:rwkv-curve:r<0.9", False, 1),
        ("is:rwkv:due", False, 1),
        ("is:rwkv-curve:due", False, 1),
    ],
)
def test_prepare_stats_waits_only_when_requested_or_search_needs_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    wait_for_warmup: bool,
    expected_waits: int,
) -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))
    previous_backend = set_reviewer_backend(object())
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_reviewer_backend_warmup_pending",
        lambda reviewer: True,
    )
    waits: list[float | None] = []

    def wait(reviewer: object, *, timeout_secs: float | None) -> bool:
        waits.append(timeout_secs)
        return False

    monkeypatch.setattr(rwkv_scheduler, "_wait_for_reviewer_backend_warmup", wait)

    try:
        status = prepare_stats_retrievability_scores(
            reviewer, search, wait_for_warmup=wait_for_warmup
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert len(waits) == expected_waits
    assert len(rpc.stats_calls) == 1
    assert rpc.stats_calls[0]["search"] == search
    assert rpc.stats_calls[0]["scores"] == []


@pytest.mark.parametrize("warm_up_if_needed", [False, True])
@pytest.mark.parametrize(
    ("outcome", "expected_status"),
    [
        ("ready", rwkv_scheduler.RwkvStatsPreparationStatus.READY),
        ("error", rwkv_scheduler.RwkvStatsPreparationStatus.FAILED),
        ("state_advance", rwkv_scheduler.RwkvStatsPreparationStatus.FAILED),
    ],
)
def test_prepare_stats_retrievability_scores_shares_in_flight_status(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected_status: rwkv_scheduler.RwkvStatsPreparationStatus,
    warm_up_if_needed: bool,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.predict_calls = 0
            self.started = threading.Event()
            self.release = threading.Event()
            self.generation = 7

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            self.started.set()
            assert self.release.wait(timeout=2)
            if outcome == "error":
                raise RuntimeError("prediction failed")
            if outcome == "state_advance":
                self.generation += 1
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("stats graph scores should use batch prediction")

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

        def state_generation(self) -> int:
            return self.generation

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            assert "id in (1)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search == "rated:7"
            assert order is False
            return [1]

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    previous_backend = set_reviewer_backend(backend)
    errors: list[BaseException] = []
    statuses: list[rwkv_scheduler.RwkvStatsPreparationStatus] = []
    waiter_started = threading.Event()
    original_begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def begin(
        key: rwkv_scheduler.RwkvStatsPrepareKey,
    ) -> tuple[Future[rwkv_scheduler.RwkvStatsPreparationStatus], bool]:
        result = original_begin(key)
        if not result[1]:
            waiter_started.set()
        return result

    monkeypatch.setattr(rwkv_scheduler, "_begin_rwkv_stats_prepare", begin)

    def prepare() -> None:
        try:
            statuses.append(
                prepare_stats_retrievability_scores(
                    reviewer, "rated:7", warm_up_if_needed=warm_up_if_needed
                )
            )
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=prepare)
    second = threading.Thread(target=prepare)
    try:
        first.start()
        assert backend.started.wait(timeout=2)
        second.start()
        assert waiter_started.wait(timeout=2)
        backend.release.set()
        first.join(timeout=2)
        second.join(timeout=2)
    finally:
        backend.release.set()
        set_reviewer_backend(previous_backend)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert statuses == [expected_status, expected_status]
    assert backend.predict_calls == 1
    if outcome == "state_advance":
        assert rpc.stats_calls == []
    else:
        assert len(rpc.stats_calls) == 1
        scores = rpc.stats_calls[0]["scores"]
        assert [
            (getattr(score, "card_id"), getattr(score, "retrievability"))
            for score in scores
        ] == ([(1, pytest.approx(0.64))] if outcome == "ready" else [])


def test_concurrent_stats_search_retries_after_backend_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.predict_calls = 0
            self.started = threading.Event()
            self.release = threading.Event()

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=2)
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def state_generation(self) -> int:
            return 7

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            assert "id in (1)" in sql
            data = json.dumps({"lrt": 4 * 86_400})
            return [(1, 10, 100, 0, 2, 2, 50, 0, 4, 2500, 5, 1, data)]

    class Collection:
        def __init__(self, rpc: _RwkvQueueScoreRpc) -> None:
            self._backend = rpc
            self.db = DB()
            self.decks = Decks()
            self.sched = Scheduler()

        def find_cards(self, search: str, order: bool = False) -> list[int]:
            assert search in {"deck:current", "(deck:current) (-is:suspended)"}
            assert order is False
            return [1]

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection(rpc)))
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    previous_backend = set_reviewer_backend(backend)
    first_statuses: list[rwkv_scheduler.RwkvStatsPreparationStatus] = []

    def prepare_first_search() -> None:
        first_statuses.append(
            prepare_stats_retrievability_scores(reviewer, "deck:current")
        )

    first = threading.Thread(target=prepare_first_search)
    try:
        first.start()
        assert backend.started.wait(timeout=2)

        scoring_contended_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
        backend.release.set()
        first.join(timeout=2)

        original_publish = rwkv_scheduler._set_rwkv_stats_graph_scores_if_current
        publish_attempts = 0

        def publish(*args: Any, **kwargs: Any) -> bool:
            nonlocal publish_attempts
            publish_attempts += 1
            if publish_attempts == 1:
                return False
            return original_publish(*args, **kwargs)

        monkeypatch.setattr(
            rwkv_scheduler,
            "_set_rwkv_stats_graph_scores_if_current",
            publish,
        )
        publish_contended_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
        retry_status = prepare_stats_retrievability_scores(
            reviewer,
            "(deck:current) (-is:suspended)",
        )
    finally:
        backend.release.set()
        first.join(timeout=2)
        set_reviewer_backend(previous_backend)

    assert not first.is_alive()
    assert first_statuses == [rwkv_scheduler.RwkvStatsPreparationStatus.READY]
    assert scoring_contended_status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert publish_contended_status == rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
    assert retry_status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert backend.predict_calls == 3
    assert [call["search"] for call in rpc.stats_calls] == [
        "deck:current",
        "(deck:current) (-is:suspended)",
    ]


def test_prepare_reviewer_queue_order_batches_with_deck_option() -> None:
    class Backend:
        def __init__(self) -> None:
            self.batch_card_ids: list[list[int]] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("single-card prediction should not be used")

        def predict_reviews(self, candidates) -> list[RwkvReviewPrediction]:
            self.batch_card_ids.append(
                [getattr(getattr(candidate, "card"), "id") for candidate in candidates]
            )
            return [
                RwkvReviewPrediction(retrievability=0.50) for candidate in candidates
            ]

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_config_in_other=True,
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.batch_card_ids == [list(range(1, 65)), [65]]
    assert rpc.preset_id_calls == [list(range(1, 66))]
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert len(scores) == 65


def test_prepare_reviewer_queue_order_uses_per_card_scheduling_states() -> None:
    class Backend:
        def __init__(self) -> None:
            self.elapsed_by_card_id: dict[int, int | None] = {}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            review_input = rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=None,
            )
            self.elapsed_by_card_id[card.id] = review_input.current_elapsed_days
            return RwkvReviewPrediction(retrievability=0.50)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.elapsed_by_card_id == {1: 4, 2: 1}


def test_prepare_reviewer_queue_order_uses_unknown_elapsed_without_history() -> None:
    class Backend:
        def __init__(self) -> None:
            self.inputs_by_card_id: dict[int, RwkvReviewInput] = {}

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            identity = rwkv_review_identity(reviewer, card)
            assert identity is not None
            self.inputs_by_card_id[card.id] = rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=None,
            )
            return RwkvReviewPrediction(retrievability=0.50)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        latest_review_elapsed_days_by_card={},
    )
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert {
        card_id: review_input.current_elapsed_days
        for card_id, review_input in backend.inputs_by_card_id.items()
    } == {1: None, 2: None}
    assert {
        card_id: review_input.current_state_kind
        for card_id, review_input in backend.inputs_by_card_id.items()
    } == {1: None, 2: None}


def test_prepare_reviewer_queue_order_supports_due_day_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _SharedReviewRuntime()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=0)
    monkeypatch.setattr(
        rwkv_scheduler, "_warm_up_reviewer_backend", lambda reviewer: True
    )
    previous_backend = set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    try:
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert rwkv_scheduler.reviewer_queue_order_enabled(reviewer)
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in cast(list[object], rpc.calls[0]["scores"])
    ] == [(1, pytest.approx(0.45)), (2, pytest.approx(0.45))]


def test_reviewer_rwkv_uses_resolved_fsrs_preset_for_card() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(resolved_preset_id="addon:test:medical")
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)

    assert runtime.query_inputs[0].identity.preset_id == _expected_preset_hash(
        "addon:test:medical"
    )


def test_card_info_queries_rwkv_without_cached_reviewer_prediction() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    scheduler = reviewer.mw.col.sched
    original_get_scheduling_states = scheduler.get_scheduling_states
    scheduling_state_calls: list[int] = []

    def get_scheduling_states(card_id: int) -> SchedulingStates:
        scheduling_state_calls.append(card_id)
        return original_get_scheduling_states(card_id)

    scheduler.get_scheduling_states = get_scheduling_states

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:3d Hard:4d Good:6d Easy:9d",
        ),
        NEXT_S90_UNAVAILABLE_ROWS[1],
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.query_inputs[0].current_normal_state_kind == "review"
    assert runtime.query_inputs[0].current_elapsed_days is None
    assert scheduling_state_calls == [1]
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)}
    ]


@pytest.mark.parametrize("state_changes", [False, True])
def test_card_info_waits_for_prediction_access_and_rechecks_state(
    monkeypatch: pytest.MonkeyPatch, state_changes: bool
) -> None:
    backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    attempted = threading.Event()
    retries: list[bool] = []
    results: list[list[tuple[str, str]]] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    @contextmanager
    def observed_access(**kwargs: Any) -> Iterator[object]:
        if kwargs.get("wait_timeout_seconds") is not None:
            attempted.set()
        with original_access(**kwargs) as backend_access:
            yield backend_access

    monkeypatch.setattr(
        rwkv_scheduler, "_try_reviewer_backend_prediction_access", observed_access
    )
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS", 2.0)

    def query() -> None:
        results.append(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
                request_retry=lambda: retries.append(True),
                wait_for_backend=True,
            )
        )

    worker = threading.Thread(target=query)
    with rwkv_scheduler._reviewer_backend_execution_lock:
        worker.start()
        assert attempted.wait(2)
        if state_changes:
            monkeypatch.setattr(
                rwkv_scheduler,
                "_dynamic_desired_retention_generation",
                rwkv_scheduler._dynamic_desired_retention_generation + 1,
            )
    worker.join(timeout=2)

    assert not worker.is_alive()
    rows = dict(results[0])
    assert rows["RWKV computed R"] == ("Unavailable" if state_changes else "45%")
    assert bool(retries) is state_changes


def test_card_info_retries_when_prediction_access_stays_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_SharedReviewRuntime()))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    retries: list[bool] = []
    results: list[list[tuple[str, str]]] = []
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS", 0.0)

    worker = threading.Thread(
        target=lambda: results.append(
            rwkv_card_info_rows(
                reviewer=reviewer,
                card=card,
                fallback_source="FSRS",
                include_after_review=False,
                request_retry=lambda: retries.append(True),
                wait_for_backend=True,
            )
        )
    )
    with rwkv_scheduler._reviewer_backend_execution_lock:
        worker.start()
        worker.join(timeout=2)

    assert not worker.is_alive()
    assert dict(results[0])["RWKV computed R"] == "Unavailable"
    assert retries == [True]


def test_card_info_does_not_reinstall_score_after_answer_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    original = rwkv_scheduler._queried_card_info_diagnostics

    def query_then_answer(
        query_reviewer: object,
        query_card: object,
        *,
        fallback_source: str,
        _candidate: RwkvReviewCandidate | None = None,
        request_retry=None,
        wait_for_backend: bool = False,
    ) -> rwkv_scheduler.RwkvReviewerDiagnostics | None:
        diagnostics = original(
            query_reviewer,
            query_card,
            fallback_source=fallback_source,
            _candidate=_candidate,
            request_retry=request_retry,
            wait_for_backend=wait_for_backend,
        )
        record_reviewer_answer(reviewer, card, ease=3)
        return diagnostics

    monkeypatch.setattr(
        rwkv_scheduler,
        "_queried_card_info_diagnostics",
        query_then_answer,
    )

    rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)},
        {"card_id": 1, "retrievability": None},
    ]
    assert 1 not in rpc.active_scores


def test_card_info_reports_rwkv_retrievability_after_review() -> None:
    expected_snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class Backend:
        def __init__(self) -> None:
            self.answers: list[RwkvReviewInput] = []
            self.queries: list[RwkvReviewInput] = []
            self.call_count = 0

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.45,
                button_probabilities=(0.55, 0.10, 0.20, 0.15),
            )

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return expected_snapshot

        def predict_retrievability_after_reviews(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
            snapshot: RwkvBackendCacheSnapshot,
        ) -> list[list[tuple[int, float]]]:
            self.call_count += 1
            assert snapshot is expected_snapshot
            score_batches: list[list[tuple[int, float]]] = []
            for answer in answers:
                self.answers.append(answer)
                self.queries.extend(
                    review_input for _, review_input in inputs_by_card_id
                )
                assert answer.ease is not None
                score_batches.append(
                    [
                        (
                            card_id,
                            0.6
                            + answer.ease * 0.05
                            + (0.01 if review_input.current_elapsed_seconds else 0),
                        )
                        for card_id, review_input in inputs_by_card_id
                    ]
                )
            return score_batches

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.time_taken = lambda capped=True: (_ for _ in ()).throw(
        AssertionError("Card Info after-review predictions should not read answer time")
    )

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        RWKV_BUTTON_PROBABILITY_ROW,
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        (
            "RWKV : R After Review",
            "Again:65% Hard:70% Good:75% Easy:80%",
        ),
        (
            "RWKV : R After 10min",
            "Again:66% Hard:71% Good:76% Easy:81%",
        ),
    ]
    assert backend.call_count == 1
    assert [answer.ease for answer in backend.answers] == [1, 2, 3, 4]
    assert all(query.is_query for query in backend.queries)
    assert all(query.ease is None for query in backend.queries)
    assert [
        (query.current_elapsed_days, query.current_elapsed_seconds)
        for query in backend.queries
    ] == [(0, 0), (0, 600)] * 4


def test_card_info_uses_resident_after_review_prediction_without_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.future_answers: list[RwkvReviewInput] = []
            self.future_queries: list[RwkvReviewInput] = []

        def predict_retrievability_many_after_reviews_from_warm_up(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            query_inputs: Sequence[RwkvReviewInput],
        ) -> list[list[float]]:
            self.future_answers.extend(answers)
            self.future_queries.extend(query_inputs)
            return [
                [
                    0.6
                    + cast(int, answer.ease) * 0.05
                    + (0.01 if query.current_elapsed_seconds else 0)
                    for query in query_inputs
                ]
                for answer in answers
            ]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    monkeypatch.setattr(
        backend,
        "cache_snapshot",
        lambda: pytest.fail("Card Info should not build a full RWKV snapshot"),
    )

    rows = dict(
        rwkv_card_info_rows(
            reviewer=reviewer,
            card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            fallback_source="FSRS",
        )
    )

    assert rows["RWKV : R After Review"] == ("Again:65% Hard:70% Good:75% Easy:80%")
    assert rows["RWKV : R After 10min"] == ("Again:66% Hard:71% Good:76% Easy:81%")
    assert [answer.ease for answer in runtime.future_answers] == [1, 2, 3, 4]
    assert [
        (query.current_elapsed_days, query.current_elapsed_seconds)
        for query in runtime.future_queries
    ] == [(0, 0), (0, 600)]


def test_card_info_reports_rwkv_and_fsrs_next_s90_for_filtered_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            candidate = candidates[0]
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            assert identity is not None
            self.review_inputs.append(
                rwkv_review_input(
                    reviewer=candidate.reviewer,
                    card=candidate.card,
                    identity=identity,
                    ease=None,
                )
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.45,
                    s90_overrides=RwkvIntervalOverride(
                        again=2,
                        hard=5,
                        good=10,
                        easy=20,
                    ),
                )
            ]

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    states = reviewer.mw.col.sched.states
    states.current.filtered.rescheduling.original_state.review.elapsed_days = 7
    states.again.filtered.rescheduling.original_state.relearning.learning.memory_state.stability = 1.25
    states.hard.normal.learning.memory_state.stability = 2.5
    states.good.normal.review.memory_state.stability = 3.75
    states.easy.filtered.preview.scheduled_secs = 600
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        (
            "RWKV Curve Next S90",
            "Again:2d Hard:5d Good:10d Easy:20d",
        ),
        (
            "FSRS Next S90",
            "Again:1.25d Hard:2.5d Good:3.75d Easy:Unavailable",
        ),
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert len(backend.review_inputs) == 1
    assert backend.review_inputs[0].card_type == 4
    assert backend.review_inputs[0].current_state_kind == "filtered"
    assert backend.review_inputs[0].current_normal_state_kind is None
    assert backend.review_inputs[0].current_elapsed_days == 0
    assert backend.review_inputs[0].current_elapsed_seconds == 30


def test_future_prediction_snapshot_only_includes_referenced_states() -> None:
    first = _rwkv_review_input(card_id=1, note_id=10)
    second = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(
            card_id=2,
            note_id=20,
            deck_id=200,
            preset_id=2000,
        ),
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1", 2: b"card-2", 3: b"unused-card"},
        note_states={10: b"note-10", 20: b"note-20", 30: b"unused-note"},
        deck_states={100: b"deck-100", 200: b"deck-200", 300: b"unused-deck"},
        preset_states={
            1000: b"preset-1000",
            2000: b"preset-2000",
            3000: b"unused-preset",
        },
        global_state=b"global",
        runtime_state=b"runtime",
    )

    assert _workload_snapshot_for_review_inputs(snapshot, (first, second)) == (
        [(1, b"card-1"), (2, b"card-2")],
        [(10, b"note-10"), (20, b"note-20")],
        [(100, b"deck-100"), (200, b"deck-200")],
        [(1000, b"preset-1000"), (2000, b"preset-2000")],
        b"global",
        b"runtime",
    )


def test_bulk_card_load_qualifies_cards_data_column() -> None:
    queries: list[str] = []

    class DB:
        def all(self, sql: str) -> list[tuple[object, ...]]:
            queries.append(sql)
            return []

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(db=DB())),
    )

    assert (
        rwkv_scheduler._rwkv_card_rows_for_ids(
            reviewer,
            [1],
            reason="test",
        )
        == []
    )
    assert len(queries) == 1
    assert "cards.data" in queries[0]


def test_card_info_refreshes_after_global_rwkv_state_changes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    rpc.active_scores[1] = 0.67
    reviewer = _rwkv_reviewer(rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    first_rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    backend.review_answered(
        reviewer=reviewer,
        card=_rwkv_card(card_id=2, note_id=20, duration_millis=1234),
        ease=1,
    )
    second_rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    assert dict(first_rows)["RWKV computed R"] == "45%"
    assert dict(second_rows)["RWKV computed R"] == "55%"
    assert runtime.queries == [
        (1, None, None),
        (1, 1, ("deck", 100, 1)),
    ]
    assert rpc.active_score_calls == []
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": pytest.approx(0.45)},
        {"card_id": 1, "retrievability": pytest.approx(0.55)},
    ]


def test_card_info_uses_shared_card_row_context_for_rwkv_query() -> None:
    class Backend:
        def __init__(self) -> None:
            self.review_inputs: list[RwkvReviewInput] = []

        def predict_reviews(
            self,
            candidates: list[RwkvReviewCandidate],
        ) -> list[RwkvReviewPrediction]:
            candidate = candidates[0]
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            assert identity is not None
            self.review_inputs.append(
                rwkv_review_input(
                    reviewer=candidate.reviewer,
                    card=candidate.card,
                    identity=identity,
                    ease=None,
                )
            )
            return [
                RwkvReviewPrediction(
                    retrievability=0.61,
                    interval_overrides=RwkvIntervalOverride(
                        again=1,
                        hard=2,
                        good=4,
                        easy=8,
                    ),
                )
            ]

    backend = Backend()
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=reviewer.cards[2],
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "61%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert backend.review_inputs[0].current_normal_state_kind == "review"
    assert backend.review_inputs[0].current_elapsed_days == 1
    assert backend.review_inputs[0].card_due == 45
    assert rpc.card_info_calls == [
        {"card_id": 2, "retrievability": pytest.approx(0.61)}
    ]


def test_card_info_restores_local_state_cache_before_query(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    assert restored_runtime.reviewed == []


def test_card_info_skips_rwkv_query_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "Unavailable"),
        ("Retrievability source", "FSRS (RWKV unavailable)"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert runtime.queries == []


def test_card_info_configures_embedded_backend_for_rwkv_enabled_card(
    monkeypatch, tmp_path
) -> None:
    created: list[dict[str, object]] = []
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(
                retrievability=0.66,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=2,
                    good=4,
                    easy=8,
                ),
            )

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert rwkv_card_info_rows(
        reviewer=_rwkv_reviewer(),
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "66%"),
        ("Retrievability source", "RWKV"),
        *NEXT_S90_UNAVAILABLE_ROWS,
        *RWKV_AFTER_REVIEW_UNAVAILABLE_ROWS,
    ]
    assert created == [
        {
            "model_path": model_path,
            "device": "cpu",
            "dtype": "float",
            "state_precision": "compact_lowrank",
            # Small without RWKV-Instant uses its two-head model.
            "model": "sm118",
        }
    ]


def test_reviewer_rwkv_prediction_is_a_query_until_review_recorded() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = SimpleNamespace()
    card = SimpleNamespace(id=1)

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)

    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    assert runtime.reviewed == []


def test_srs_benchmark_backend_builds_query_and_answer_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> None:
            self.answer_rows.append(row)

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    reviewer = _rwkv_reviewer()
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 7 * 86_400,
    )

    prediction = backend.predict_review(reviewer=reviewer, card=card)
    backend.review_answered(reviewer=reviewer, card=card, ease=3)

    assert prediction is not None
    assert prediction.retrievability == pytest.approx(0.72)
    assert process.query_rows == [
        {
            "card_id": 1,
            "note_id": 10,
            "deck_id": 100,
            "preset_id": 1000,
            "elapsed_days": 7,
            "elapsed_seconds": 604800,
            "day_offset": 42,
            "duration": 0.0,
            "state": 2,
            "rating": 1,
        }
    ]
    assert process.answer_rows[0]["duration"] == pytest.approx(1234.0)
    assert process.answer_rows[0]["rating"] == 3


def test_srs_benchmark_backend_warmup_processes_historical_rows() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> object:
            self.answer_rows.append(row)
            return object()

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    recorded: list[tuple[int, float]] = []
    progress: list[RwkvWarmUpProgress] = []
    backend.warm_up(
        [
            RwkvReviewInput(
                identity=RwkvReviewIdentity(
                    card_id=1,
                    note_id=10,
                    deck_id=100,
                    preset_id=1000,
                ),
                is_query=False,
                ease=3,
                duration_millis=1234,
                card_type=2,
                card_queue=2,
                card_due=None,
                interval_days=4,
                ease_factor=2500,
                reps=None,
                lapses=None,
                day_offset=42,
                current_state_kind="normal",
                current_normal_state_kind="review",
                current_elapsed_days=7,
                current_elapsed_seconds=604800,
            )
        ],
        review_ids=[123],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        progress=progress.append,
    )

    assert recorded == [(123, pytest.approx(0.72))]
    assert progress == [
        RwkvWarmUpProgress(processed_reviews=0, total_reviews=1),
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=1),
    ]
    assert process.query_rows == [
        {
            "card_id": 1,
            "note_id": 10,
            "deck_id": 100,
            "preset_id": 1000,
            "elapsed_days": 7,
            "elapsed_seconds": 604800,
            "day_offset": 42,
            "duration": 0.0,
            "state": 2,
            "rating": 1,
        }
    ]
    assert len(process.answer_rows) == 1
    assert process.answer_rows[0]["card_id"] == 1
    assert process.answer_rows[0]["rating"] == 3
    assert process.answer_rows[0]["duration"] == pytest.approx(1234.0)


def test_srs_benchmark_backend_updates_other_card_retrievability() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def __init__(self) -> None:
            self.review_count = 0

        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.40 + 0.20 * self.review_count)

        def process_row(self, row: dict[str, object]) -> None:
            self.review_count += 1

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    before = backend.predict_review(reviewer=reviewer, card=card_b)
    backend.review_answered(reviewer=reviewer, card=card_a, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=card_b)

    assert before is not None
    assert after is not None
    assert before.retrievability == pytest.approx(0.40)
    assert after.retrievability == pytest.approx(0.60)


def test_srs_benchmark_backend_predict_review_retrievability_skips_curve() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.75)

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            raise AssertionError("RWKV-Curve should not be used for live grades")

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    prediction = backend.predict_review_retrievability(reviewer=reviewer, card=card)

    assert prediction is not None
    assert prediction.retrievability == pytest.approx(0.75)
    assert prediction.current_interval is None
    assert prediction.current_s90 is None
    assert prediction.interval_overrides == RwkvIntervalOverride()
    assert prediction.s90_overrides == RwkvIntervalOverride()


def test_srs_benchmark_backend_uses_ahead_curve_for_interval_overrides() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.80)

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            elapsed_days = elapsed_seconds // 86_400
            return Probability(1.0 - elapsed_days * 0.025)

    backend = SrsBenchmarkRwkvReviewerBackend(
        process=Process(),
        target_retention=0.90,
        max_interval_days=30,
    )
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    before = backend.predict_review(reviewer=reviewer, card=card)
    backend.review_answered(reviewer=reviewer, card=card, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=card)

    assert before is not None
    assert before.current_interval is None
    assert before.current_s90 is None
    assert before.interval_overrides == RwkvIntervalOverride()
    assert before.s90_overrides == RwkvIntervalOverride()
    assert after is not None
    assert after.retrievability == pytest.approx(0.80)
    assert after.current_interval == 4
    assert after.current_s90 == 4
    assert after.interval_overrides == RwkvIntervalOverride(
        again=4,
        hard=4,
        good=4,
        easy=4,
    )
    assert after.s90_overrides == RwkvIntervalOverride(
        again=4,
        hard=4,
        good=4,
        easy=4,
    )


@pytest.mark.parametrize("recall", [0.8, 0.9])
def test_srs_benchmark_curve_already_at_target_uses_one_second(recall: float) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Process:
        def imm_predict(self, row: dict[str, object]) -> float:
            return recall

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: float) -> float:
            return recall

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    backend.review_answered(reviewer=reviewer, card=card, ease=1)

    prediction = backend.predict_review(reviewer=reviewer, card=card)

    assert prediction is not None
    one_second = 1 / 86_400
    assert prediction.current_s90 == pytest.approx(one_second)
    assert prediction.interval_overrides == RwkvIntervalOverride(
        again=one_second, hard=one_second, good=one_second, easy=one_second
    )
    assert prediction.s90_overrides == prediction.interval_overrides


def test_srs_benchmark_backend_batches_predictions() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def __init__(self) -> None:
            self.rows: list[list[dict[str, object]]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            raise AssertionError("single-card prediction should not be used")

        def imm_predict_many(self, rows: list[dict[str, object]]) -> list[Probability]:
            self.rows.append(rows)
            return [Probability(0.10 * int(row["card_id"])) for row in rows]

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            return Probability(0.80)

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=2345)

    predictions = backend.predict_reviews(
        [
            SimpleNamespace(reviewer=reviewer, card=card_a),
            SimpleNamespace(reviewer=reviewer, card=card_b),
        ]
    )

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.10),
        pytest.approx(0.20),
    ]
    assert [[row["card_id"] for row in rows] for rows in process.rows] == [[1, 2]]


@pytest.mark.parametrize("resident", [False, True])
def test_embedded_rust_runtime_workload_bridge_sends_only_needed_state(
    resident: bool,
) -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime, _workload_input_row

    class Process:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[object, ...]]] = []

        def simulate_workload(self, *args: object) -> object:
            self.calls.append(("snapshot", args))
            return (1.0, 2.0, [])

        def simulate_workload_from_warm_up(self, *args: object) -> object:
            self.calls.append(("resident", args))
            return (1.0, 2.0, [])

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    review = _rwkv_review_input(card_id=1, note_id=10)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1", 2: b"card-2"},
        note_states={10: b"note-10", 20: b"note-20"},
        deck_states={100: b"deck-100", 200: b"deck-200"},
        preset_states={1000: b"preset-1000", 2000: b"preset-2000"},
        global_state=b"global",
        runtime_state=b"runtime",
    )

    output = runtime.simulate_workload(
        inputs=[(1, review, 64)],
        snapshot=None if resident else snapshot,
        min_dr=30,
        max_dr=99,
        target_dr_step=1,
        days_to_simulate=12,
        scheduling=rwkv_scheduler._RwkvWorkloadScheduling(
            review_limit=34,
            new_limit=7,
            new_cards_ignore_review_limit=True,
            max_interval=456,
            review_order=3,
            suspend_after_lapses=9,
        ),
        state_update_interval=10,
        review_model=SimpleNamespace(
            grade_seconds=(1.0, 2.0, 3.0, 4.0),
            bucket_probabilities={3: (0.1, 0.2, 0.3, 0.4)},
        ),
    )

    assert output == (1.0, 2.0, [])
    assert runtime.supports_resident_workload_simulation()
    settings = (
        30,
        99,
        1,
        12,
        34,
        7,
        True,
        456,
        3,
        9,
        10,
        (1.0, 2.0, 3.0, 4.0),
        [(3, 0.1, 0.2, 0.3, 0.4)],
        None,
    )
    rows = [_workload_input_row(review)]
    if resident:
        assert process.calls == [("resident", (rows, *settings))]
    else:
        filtered_snapshot = (
            [(1, b"card-1")],
            [(10, b"note-10")],
            [(100, b"deck-100")],
            [(1000, b"preset-1000")],
            b"global",
            b"runtime",
        )
        assert process.calls == [("snapshot", (rows, filtered_snapshot, *settings))]


def test_embedded_rust_runtime_batches_bridge_predictions() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[
            tuple[
                float,
                float | None,
                int | None,
                int | None,
                tuple[int | None, ...],
                tuple[int | None, ...],
                tuple[float, float, float, float],
            ]
        ]:
            self.requests.append(requests)
            return [
                (
                    0.25,
                    0.65,
                    9,
                    19,
                    (1, 3, 7, 14),
                    (2, 4, 17, 28),
                    (0.75, 0.05, 0.15, 0.05),
                ),
                (
                    0.75,
                    None,
                    None,
                    None,
                    (None, None, None, None),
                    (None, None, None, None),
                    (0.25, 0.10, 0.50, 0.15),
                ),
            ]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    predictions = runtime.predict_many(requests)

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.25),
        pytest.approx(0.75),
    ]
    first, second = predictions
    assert first is not None
    assert first.curve_retrievability == pytest.approx(0.65)
    assert first.current_interval == 9
    assert first.current_s90 == 19
    assert first.interval_overrides == RwkvIntervalOverride(
        again=1,
        hard=3,
        good=7,
        easy=14,
    )
    assert first.s90_overrides == RwkvIntervalOverride(
        again=2,
        hard=4,
        good=17,
        easy=28,
    )
    assert first.button_probabilities == pytest.approx((0.75, 0.05, 0.15, 0.05))
    assert second is not None
    assert second.curve_retrievability is None
    assert second.current_interval is None
    assert second.current_s90 is None
    assert second.interval_overrides == RwkvIntervalOverride()
    assert second.s90_overrides == RwkvIntervalOverride()
    assert second.button_probabilities == pytest.approx((0.25, 0.10, 0.50, 0.15))
    assert process.requests == [
        [
            (
                1,
                10,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-1",
                b"note-10",
                b"deck-100",
                b"preset-1000",
                b"global",
            ),
            (
                2,
                20,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-2",
                b"note-20",
                b"deck-100",
                b"preset-1000",
                b"global",
            ),
        ]
    ]


def test_embedded_rust_runtime_batches_retrievability_bridge_predictions() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            self.requests.append(requests)
            return [0.25, 0.75]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    retrievabilities = runtime.predict_retrievability_many(requests)

    assert retrievabilities == [pytest.approx(0.25), pytest.approx(0.75)]
    assert process.requests == [
        [
            (
                1,
                10,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-1",
                b"note-10",
                b"deck-100",
                b"preset-1000",
                b"global",
            ),
            (
                2,
                20,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-2",
                b"note-20",
                b"deck-100",
                b"preset-1000",
                b"global",
            ),
        ]
    ]


def test_embedded_rust_runtime_prefers_tuple_retrievability_bridge() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_retrievability_many_packed(
            self,
            requests: bytes,
            state_columns: tuple[
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
            ],
        ) -> list[float]:
            raise AssertionError("packed path should not be used")

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            self.requests.append(requests)
            return [0.25, 0.75]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    retrievabilities = runtime.predict_retrievability_many(requests)

    assert retrievabilities == [pytest.approx(0.25), pytest.approx(0.75)]
    assert len(process.requests) == 1
    assert [request[0] for request in process.requests[0]] == [1, 2]


def _warm_up_review_input(*, card_id: int, note_id: int, ease: int) -> RwkvReviewInput:
    return replace(
        _rwkv_review_input(card_id=card_id, note_id=note_id),
        is_query=False,
        ease=ease,
        duration_millis=1234,
    )


def test_embedded_rust_runtime_prefers_packed_warm_up_reviews() -> None:
    import struct

    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_HEADER,
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _RustRwkvRuntime,
    )

    class Process:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []
            self.record_flags: list[bool] = []

        def warm_up_reviews_packed(
            self,
            reviews: bytes,
            record_predictions: bool,
        ) -> list[tuple[int, float]]:
            self.payloads.append(reviews)
            self.record_flags.append(record_predictions)
            return [(0, 0.31 if len(self.payloads) == 1 else 0.42)]

        def warm_up_reviews(self, *args: object) -> list[tuple[int, float]]:
            raise AssertionError("packed warm-up path should be used")

        def warm_up_snapshot(
            self,
        ) -> tuple[object, object, object, object, bytes | None, bytes]:
            return (
                [(1, b"card-1"), (2, b"card-2")],
                [(10, b"note-10")],
                [(100, b"deck-100")],
                [(1000, b"preset-1000")],
                b"global",
                b"runtime",
            )

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    recorded: list[tuple[int, float]] = []
    checkpoint_snapshots: list[tuple[int, RwkvBackendCacheSnapshot]] = []

    snapshot = runtime.warm_up_reviews(
        [
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
        ],
        review_ids=[101, 102],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        snapshot_after_reviews=[1],
        snapshot_recorder=lambda review_count, state: checkpoint_snapshots.append(
            (review_count, state)
        ),
    )

    # Small histories chunk at the progress interval, so each review arrives
    # in its own packed call.
    assert process.record_flags == [True, True]
    assert recorded == [(101, pytest.approx(0.31)), (102, pytest.approx(0.42))]
    assert snapshot.card_states == {1: b"card-1", 2: b"card-2"}
    assert snapshot.runtime_state == b"runtime"
    assert checkpoint_snapshots == [(1, snapshot)]

    # note/deck/preset/ease/duration/card_type/day_offset/elapsed presence
    # bits 0-8 set, target retention bits 9-12 clear.
    presence = 0b1_1111_1111
    header = _PACKED_PREDICTION_REQUEST_HEADER.pack(_PACKED_WARM_UP_REVIEW_MAGIC, 1)
    assert process.payloads == [
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            1,
            10,
            100,
            1000,
            0,
            2,
            1234,
            2,
            42,
            7,
            604800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        ),
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            2,
            20,
            100,
            1000,
            0,
            3,
            1234,
            2,
            42,
            7,
            604800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        ),
    ]
    header_size = struct.calcsize("<8sI")
    assert len(process.payloads[0]) == header_size + _PACKED_PREDICTION_REQUEST_ROW.size


def test_packed_review_rows_carry_show_times() -> None:
    """Session-input models (SM179) read each answer's show time: bit 13 and
    the trailing i64 of a version-3 row; an unset show time packs as absent."""
    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _packed_review_input_row,
        _packed_warm_up_reviews,
    )

    assert _PACKED_WARM_UP_REVIEW_MAGIC == b"ARWKVWU3"
    review = replace(
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        show_millis=1_700_000_000_000 - 1234,
    )
    fields = _PACKED_PREDICTION_REQUEST_ROW.unpack(_packed_review_input_row(review))
    assert fields[0] & (1 << 13)
    assert fields[-1] == 1_700_000_000_000 - 1234
    unset = _PACKED_PREDICTION_REQUEST_ROW.unpack(
        _packed_review_input_row(_warm_up_review_input(card_id=1, note_id=10, ease=2))
    )
    assert not unset[0] & (1 << 13)
    assert unset[-1] == 0
    payload = _packed_warm_up_reviews([review])
    assert payload.startswith(b"ARWKVWU3")


def test_rwkv_delta_records_derive_show_times(tmp_path) -> None:
    """Delta records predate show times: an answer's show time is its review
    id minus its duration, as the full replay computes it."""
    from aqt.rwkv_scheduler import (
        _append_rwkv_delta_records,
        _read_rwkv_delta_records,
    )

    path = tmp_path / "deltas.bin"
    review = _warm_up_review_input(card_id=1, note_id=10, ease=3)
    _append_rwkv_delta_records(path, [5_000_000], [review])
    [(review_id, read)] = _read_rwkv_delta_records(
        path, after_review_id=0, until_review_id=10_000_000
    )
    assert review_id == 5_000_000
    assert read.show_millis == 5_000_000 - 1234
    assert read.identity.card_id == 1


def test_embedded_rust_runtime_packs_memorised_day_queries() -> None:
    import struct

    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_HEADER,
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _RustRwkvRuntime,
    )

    class Process:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []

        def predict_retrievability_many_from_warm_up_packed(
            self,
            inputs: bytes,
        ) -> bytes:
            self.payloads.append(inputs)
            return struct.pack("<2f", 0.25, 0.75)

        def predict_retrievability_many_from_warm_up(
            self,
            _inputs: object,
        ) -> list[float]:
            raise AssertionError("tuple resident path should not be used")

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    reviews = [
        replace(
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            day_offset=40,
        ),
        replace(
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
            day_offset=41,
        ),
    ]

    raw = runtime.predict_memorised_retrievability_from_warm_up(reviews, day=42)

    assert struct.unpack("<2f", raw) == pytest.approx((0.25, 0.75))
    # Query rows keep identity and state-shaping fields, while answer-only
    # ease/duration are absent. Bits: note/deck/preset/card_type/day/elapsed.
    presence = 0b1_1110_0111
    header = _PACKED_PREDICTION_REQUEST_HEADER.pack(
        _PACKED_WARM_UP_REVIEW_MAGIC,
        2,
    )
    assert process.payloads == [
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            1,
            10,
            100,
            1000,
            1,
            0,
            0,
            2,
            42,
            2,
            172_800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        )
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            2,
            20,
            100,
            1000,
            1,
            0,
            0,
            2,
            42,
            1,
            86_400,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        )
    ]


def test_embedded_rust_runtime_warm_up_falls_back_to_tuple_rows() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.calls: list[tuple[list[tuple[object, ...]], bool]] = []

        def warm_up_reviews(
            self,
            rows: list[tuple[object, ...]],
            record_predictions: bool,
        ) -> list[tuple[int, float]]:
            self.calls.append((list(rows), record_predictions))
            return []

        def warm_up_snapshot(
            self,
        ) -> tuple[object, object, object, object, bytes | None, bytes]:
            return ([], [], [], [], None, b"runtime")

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process

    runtime.warm_up_reviews(
        [
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
        ]
    )

    # State-only replay keeps a small history together so the native
    # wavefront can schedule all available review chunks.
    assert len(process.calls) == 1
    assert all(record_predictions is False for _, record_predictions in process.calls)
    rows = [row for chunk_rows, _ in process.calls for row in chunk_rows]
    assert [row[0] for row in rows] == [1, 2]
    assert [row[5] for row in rows] == [2, 3]


def test_embedded_rust_runtime_serializes_retrievability_bridge_calls() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.active = False
            self.entered = threading.Event()
            self.release = threading.Event()
            self.calls: list[list[int]] = []
            self.overlapped = False

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            if self.active:
                self.overlapped = True
                raise RuntimeError("Already borrowed")

            self.active = True
            self.calls.append([int(request[0]) for request in requests])
            try:
                if len(self.calls) == 1:
                    self.entered.set()
                    assert self.release.wait(2)
                return [0.25 for _ in requests]
            finally:
                self.active = False

    def request(card_id: int) -> RwkvReviewPredictionRequest:
        return RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=card_id, note_id=card_id * 10),
        )

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    errors: list[Exception] = []
    outputs: list[list[float]] = []

    def predict(card_id: int) -> None:
        try:
            outputs.append(
                list(runtime.predict_retrievability_many([request(card_id)]))
            )
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=lambda: predict(1))
    first.start()
    assert process.entered.wait(2)

    second = threading.Thread(target=lambda: predict(2))
    second.start()
    time.sleep(0.05)
    assert second.is_alive()

    process.release.set()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert outputs == [[pytest.approx(0.25)], [pytest.approx(0.25)]]
    assert process.calls == [[1], [2]]
    assert not process.overlapped


def test_configure_reviewer_backend_uses_srs_benchmark_override(monkeypatch) -> None:
    created: list[dict[str, object]] = []

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.61)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.setenv("ANKI_RWKV_BENCHMARK_PATH", "/tmp/srs-benchmark")
    monkeypatch.setenv("ANKI_RWKV_MODEL_PATH", "/tmp/rwkv.pth")
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "cpu")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "float")
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.SrsBenchmarkRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "benchmark_path": "/tmp/srs-benchmark",
            "model_path": "/tmp/rwkv.pth",
            "device": "cpu",
            "dtype": "float",
        }
    ]
    reviewer = SimpleNamespace()
    card = SimpleNamespace(id=1)
    update_reviewer_scheduling_states(
        SchedulingStates(),
        reviewer,
        card,
    )
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.61)


def test_configure_reviewer_backend_uses_embedded_default(
    monkeypatch, tmp_path
) -> None:
    created: list[dict[str, object]] = []
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.73)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "cpu")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "float")
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "model_path": model_path,
            "device": "cpu",
            "dtype": "float",
            "state_precision": "compact_lowrank",
            # Small without RWKV-Instant uses its two-head model.
            "model": "sm118",
        }
    ]


def test_configure_reviewer_backend_treats_missing_torch_as_unavailable(
    monkeypatch, tmp_path, caplog
) -> None:
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            raise ModuleNotFoundError("No module named 'torch'", name="torch")

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv_scheduler.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    with caplog.at_level("ERROR", logger="aqt.rwkv_scheduler"):
        assert configure_reviewer_backend_from_environment() is False

    assert "failed to configure RWKV scheduler backend" not in caplog.text


def test_configure_reviewer_backend_uses_model_env_with_embedded_runner(
    monkeypatch,
) -> None:
    created: list[dict[str, object]] = []

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.73)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.setenv("ANKI_RWKV_MODEL_PATH", "/tmp/custom-rwkv.pth")
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "mps")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "bfloat16")
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "model_path": Path("/tmp/custom-rwkv.pth"),
            "device": "mps",
            "dtype": "bfloat16",
            "state_precision": "compact_lowrank",
            # A custom checkpoint replaces Small's two-head model.
            "model": "sm118",
        }
    ]


class _SharedReviewRuntime:
    def __init__(self) -> None:
        self.reviewed: list[tuple[int, int]] = []
        self.queries: list[tuple[int, object | None, object | None]] = []
        self.query_inputs: list[RwkvReviewInput] = []
        self.query_preset_states: list[object | None] = []
        self.answered_inputs: list[RwkvReviewInput] = []
        self.runtime_review_count = 0

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        identity = review_input.identity
        review_count = global_state if isinstance(global_state, int) else 0
        ease = review_input.ease
        if ease is None:
            self.query_inputs.append(review_input)
            self.query_preset_states.append(preset_state)
            self.queries.append((identity.card_id, global_state, deck_state))
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(
                    retrievability=0.45 + review_count * 0.10,
                    interval_overrides=RwkvIntervalOverride(
                        again=2 + review_count,
                        hard=3 + review_count,
                        good=5 + review_count,
                        easy=8 + review_count,
                    ),
                    s90_overrides=RwkvIntervalOverride(
                        again=3 + review_count,
                        hard=4 + review_count,
                        good=6 + review_count,
                        easy=9 + review_count,
                    ),
                ),
            )

        self.answered_inputs.append(review_input)
        self.reviewed.append((identity.card_id, ease))
        self.runtime_review_count += 1
        return RwkvReviewTransition(
            card_state=("card", identity.card_id, ease),
            note_state=("note", identity.note_id, ease),
            deck_state=("deck", identity.deck_id, review_count + 1),
            preset_state=("preset", identity.preset_id, review_count + 1),
            global_state=review_count + 1,
        )

    def snapshot(self, review_input: RwkvReviewInput) -> object:
        return self.runtime_review_count

    def restore(self, state: object | None) -> None:
        self.runtime_review_count = state if isinstance(state, int) else 0


class _CacheRuntime:
    def __init__(self) -> None:
        self.reviewed: list[tuple[int, int]] = []
        self.answered_inputs: list[RwkvReviewInput] = []
        self.restored_cache_states: list[bytes] = []

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        del card_state, note_state, deck_state, preset_state, global_state
        identity = review_input.identity
        ease = review_input.ease
        if ease is None:
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.45)
            )

        self.reviewed.append((identity.card_id, ease))
        self.answered_inputs.append(review_input)
        return RwkvReviewTransition(
            card_state=f"card-{identity.card_id}-{ease}".encode(),
            note_state=f"note-{identity.note_id}-{ease}".encode(),
            deck_state=f"deck-{identity.deck_id}-{ease}".encode(),
            preset_state=f"preset-{identity.preset_id}-{ease}".encode(),
            global_state=f"global-{len(self.reviewed)}".encode(),
        )

    def cache_state(self) -> bytes:
        return b"runtime-cache"

    def restore_cache_state(self, state: bytes) -> None:
        self.restored_cache_states.append(state)


class _ResidentCacheRuntime:
    resident_warm_up_state = True

    def __init__(self) -> None:
        self.card_states: dict[int, bytes] = {}
        self.note_states: dict[int, bytes] = {}
        self.deck_states: dict[int, bytes] = {}
        self.preset_states: dict[int, bytes] = {}
        self.global_state: bytes | None = None
        self.return_snapshot_flags: list[bool] = []
        self.reset_count = 0

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        del card_state, note_state, deck_state, preset_state, global_state
        identity = review_input.identity
        ease = review_input.ease
        if ease is None:
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.45)
            )

        card = f"card-{identity.card_id}-{ease}".encode()
        note = f"note-{identity.note_id}-{ease}".encode()
        deck = f"deck-{identity.deck_id}-{ease}".encode()
        preset = f"preset-{identity.preset_id}-{ease}".encode()
        global_value = f"global-{len(self.card_states) + 1}".encode()
        self.card_states[identity.card_id] = card
        if identity.note_id is not None:
            self.note_states[identity.note_id] = note
        if identity.deck_id is not None:
            self.deck_states[identity.deck_id] = deck
        if identity.preset_id is not None:
            self.preset_states[identity.preset_id] = preset
        self.global_state = global_value
        return RwkvReviewTransition(
            card_state=card,
            note_state=note,
            deck_state=deck,
            preset_state=preset,
            global_state=global_value,
        )

    def warm_up_reviews(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: object | None = None,
        progress: object | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: object | None = None,
        return_snapshot: bool = True,
    ) -> RwkvBackendCacheSnapshot | None:
        del review_ids, prediction_recorder, progress
        endpoints = set(snapshot_after_reviews)
        for processed, review_input in enumerate(reviews, start=1):
            state = self.warm_up_state(review_input)
            self.review(
                review_input=review_input,
                card_state=state.card_state,
                note_state=state.note_state,
                deck_state=state.deck_state,
                preset_state=state.preset_state,
                global_state=state.global_state,
            )
            if processed in endpoints and callable(snapshot_recorder):
                snapshot_recorder(processed, self.warm_up_snapshot())
        self.return_snapshot_flags.append(return_snapshot)
        return self.warm_up_snapshot() if return_snapshot else None

    def warm_up_state(
        self,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewerStateSnapshot:
        identity = review_input.identity
        return RwkvReviewerStateSnapshot(
            card_state=self.card_states.get(identity.card_id),
            note_state=(
                self.note_states.get(identity.note_id)
                if identity.note_id is not None
                else None
            ),
            deck_state=(
                self.deck_states.get(identity.deck_id)
                if identity.deck_id is not None
                else None
            ),
            preset_state=(
                self.preset_states.get(identity.preset_id)
                if identity.preset_id is not None
                else None
            ),
            global_state=self.global_state,
        )

    def warm_up_snapshot(self) -> RwkvBackendCacheSnapshot:
        return RwkvBackendCacheSnapshot(
            card_states=dict(self.card_states),
            note_states=dict(self.note_states),
            deck_states=dict(self.deck_states),
            preset_states=dict(self.preset_states),
            global_state=self.global_state,
            runtime_state=b"runtime",
        )

    def restore_warm_up_snapshot(self, snapshot: RwkvBackendCacheSnapshot) -> None:
        self.card_states = dict(snapshot.card_states)
        self.note_states = dict(snapshot.note_states)
        self.deck_states = dict(snapshot.deck_states)
        self.preset_states = dict(snapshot.preset_states)
        self.global_state = snapshot.global_state

    def restore_warm_up_state(
        self,
        identity: RwkvReviewIdentity,
        snapshot: RwkvReviewerStateSnapshot,
    ) -> None:
        _set_or_remove_test_state(
            self.card_states,
            identity.card_id,
            snapshot.card_state,
        )
        _set_or_remove_test_state(
            self.note_states, identity.note_id, snapshot.note_state
        )
        _set_or_remove_test_state(
            self.deck_states, identity.deck_id, snapshot.deck_state
        )
        _set_or_remove_test_state(
            self.preset_states,
            identity.preset_id,
            snapshot.preset_state,
        )
        self.global_state = cast(bytes | None, snapshot.global_state)

    def reset_warm_up_state(self) -> None:
        self.reset_count += 1
        self.card_states.clear()
        self.note_states.clear()
        self.deck_states.clear()
        self.preset_states.clear()
        self.global_state = None

    def cache_state(self) -> bytes:
        return b"runtime"

    def restore_cache_state(self, state: bytes) -> None:
        assert state == b"runtime"


class _StashingResidentCacheRuntime(_ResidentCacheRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.stashed: tuple[object, ...] | None = None
        self.stash_count = 0
        self.snapshot_count = 0

    def warm_up_snapshot(self) -> RwkvBackendCacheSnapshot:
        self.snapshot_count += 1
        return super().warm_up_snapshot()

    def supports_warm_up_state_stash(self) -> bool:
        return True

    def stash_warm_up_state(self) -> None:
        assert self.stashed is None
        self.stash_count += 1
        self.stashed = (
            self.card_states,
            self.note_states,
            self.deck_states,
            self.preset_states,
            self.global_state,
        )
        self.card_states = {}
        self.note_states = {}
        self.deck_states = {}
        self.preset_states = {}
        self.global_state = None

    def restore_stashed_warm_up_state(self) -> None:
        assert self.stashed is not None
        (
            self.card_states,
            self.note_states,
            self.deck_states,
            self.preset_states,
            self.global_state,
        ) = cast(Any, self.stashed)
        self.stashed = None

    def discard_stashed_warm_up_state(self) -> None:
        self.stashed = None


class _FailingReplayStashingRuntime(_StashingResidentCacheRuntime):
    fail_replays = False

    def warm_up_reviews(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: object | None = None,
        progress: object | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: object | None = None,
        return_snapshot: bool = True,
    ) -> RwkvBackendCacheSnapshot | None:
        if self.fail_replays:
            # Leave partial replay state behind, as a real failure would.
            self.card_states[999] = b"partial-replay"
            raise RuntimeError("replay failed")
        return super().warm_up_reviews(
            reviews,
            review_ids=review_ids,
            prediction_recorder=prediction_recorder,
            progress=progress,
            snapshot_after_reviews=snapshot_after_reviews,
            snapshot_recorder=snapshot_recorder,
            return_snapshot=return_snapshot,
        )


class _FailingResetStashingRuntime(_StashingResidentCacheRuntime):
    fail_resets = False

    def reset_warm_up_state(self) -> None:
        if self.fail_resets:
            raise RuntimeError("reset failed")
        super().reset_warm_up_state()


class _SpillingResidentCacheRuntime(_FailingReplayStashingRuntime):
    fail_spills = False
    fail_restores = False

    def __init__(self) -> None:
        super().__init__()
        self.spill_path: Path | None = None

    def supports_warm_up_state_spill(self) -> bool:
        return True

    def stash_warm_up_state_to_file(self, path: str) -> None:
        if self.fail_spills:
            raise OSError("spill failed")
        target = Path(path)
        assert not target.exists()
        target.write_bytes(b"resident-state")
        self.stash_warm_up_state()
        self.spill_path = target

    def restore_stashed_warm_up_state(self) -> None:
        if self.fail_restores:
            raise RuntimeError("restore failed")
        if self.spill_path is not None:
            assert self.spill_path.read_bytes() == b"resident-state"
        super().restore_stashed_warm_up_state()
        if self.spill_path is not None:
            self.spill_path.unlink()

    def discard_stashed_warm_up_state(self) -> None:
        super().discard_stashed_warm_up_state()
        if self.spill_path is not None:
            self.spill_path.unlink(missing_ok=True)


def _set_or_remove_test_state(
    states: dict[int, bytes],
    identity: int | None,
    state: object | None,
) -> None:
    if identity is None:
        return
    if isinstance(state, bytes):
        states[identity] = state
    else:
        states.pop(identity, None)


class _UndoCounter:
    def __init__(self, reviewer: SimpleNamespace) -> None:
        self.value = 0
        reviewer.mw.col.undo_status = self.undo_status

    def set(self, value: int) -> None:
        self.value = value

    def undo_status(self) -> SimpleNamespace:
        return SimpleNamespace(last_step=self.value)


def _undo_result(*, counter: int, next_counter: int) -> SimpleNamespace:
    return SimpleNamespace(
        counter=counter,
        new_status=SimpleNamespace(last_step=next_counter),
    )


class _RwkvQueueScoreRpc:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.patch_calls: list[
            scheduler_pb2.RwkvAnsweredCardQueueScorePatchRequest
        ] = []
        self.intervening_calls: list[
            scheduler_pb2.RwkvReviewQueueInterveningReviewsRequest
        ] = []
        self.stats_calls: list[dict[str, object]] = []
        self.card_info_calls: list[dict[str, object]] = []
        self.preset_id_calls: list[list[int]] = []
        self.active_scores: dict[int, float] = {}
        self.active_score_calls: list[int] = []

    def set_rwkv_review_queue_scores(
        self,
        *,
        deck_id: int,
        scores: list[object],
    ) -> None:
        self.calls.append({"deck_id": deck_id, "scores": scores})
        if not scores:
            self.active_scores.clear()
        else:
            self.active_scores = {
                getattr(score, "card_id"): getattr(score, "retrievability")
                for score in scores
            }

    def patch_answered_card_rwkv_review_queue_score_raw(
        self,
        message: bytes,
    ) -> bytes:
        request = scheduler_pb2.RwkvAnsweredCardQueueScorePatchRequest()
        request.ParseFromString(message)
        self.patch_calls.append(request)
        if request.HasField("score"):
            self.active_scores[request.card_id] = request.score.retrievability
        else:
            self.active_scores.pop(request.card_id, None)
        return b""

    def update_rwkv_review_queue_intervening_reviews_raw(
        self,
        message: bytes,
    ) -> bytes:
        request = scheduler_pb2.RwkvReviewQueueInterveningReviewsRequest()
        request.ParseFromString(message)
        self.intervening_calls.append(request)
        return b""

    def set_rwkv_stats_graph_scores(
        self,
        *,
        search: str,
        scores: list[object],
        instant_due: bool = False,
    ) -> None:
        self.stats_calls.append(
            {"search": search, "scores": scores, "instant_due": instant_due}
        )

    def set_rwkv_card_info_score(self, message: Any) -> None:
        card_id = getattr(message, "card_id")
        retrievability = (
            getattr(message, "retrievability")
            if message.HasField("retrievability")
            else None
        )
        self.card_info_calls.append(
            {
                "card_id": card_id,
                "retrievability": retrievability,
            }
        )
        if retrievability is None:
            self.active_scores.pop(card_id, None)
        else:
            self.active_scores[card_id] = retrievability

    def _active_score_response(
        self,
        card_id: int,
    ) -> scheduler_pb2.RwkvRetrievabilityScoreResponse:
        self.active_score_calls.append(card_id)
        score = self.active_scores.get(card_id)
        response = scheduler_pb2.RwkvRetrievabilityScoreResponse()
        if score is not None:
            response.retrievability = score
        return response

    def get_rwkv_retrievability_score_raw(self, message: bytes) -> bytes:
        request = cards_pb2.CardId()
        request.ParseFromString(message)
        return self._active_score_response(request.cid).SerializeToString()

    def get_rwkv_retrievability_score(self, card_id: int) -> object:
        return self._active_score_response(card_id)

    def get_fsrs_preset_ids_for_cards(self, cids: list[int]) -> SimpleNamespace:
        self.preset_id_calls.append(list(cids))
        return SimpleNamespace(
            items=[
                SimpleNamespace(card_id=card_id, preset_id="1000") for card_id in cids
            ]
        )


def _rwkv_queue_reviewer(
    *,
    rpc: _RwkvQueueScoreRpc,
    review_order: int,
    new_gather_priority: int | None = None,
    batch_size: int | None = None,
    card_count: int = 2,
    rwkv_config_in_other: bool = False,
    rwkv_curve_enabled: bool = True,
    rwkv_instant_order_enabled: bool = True,
    rwkv_candidate_refresh_enabled: bool = False,
    precompute_next_card: bool | None = None,
    rwkv_min_intervening_reviews: int = 0,
    latest_review_elapsed_days_by_card: dict[int, int] | None = None,
) -> SimpleNamespace:
    cards = {
        card_id: _rwkv_card(
            card_id=card_id,
            note_id=card_id * 10,
            duration_millis=1234,
        )
        for card_id in range(1, card_count + 1)
    }
    if 1 in cards:
        cards[1].due = 42
    if 2 in cards:
        cards[2].due = 45

    if latest_review_elapsed_days_by_card is None:
        latest_review_elapsed_days_by_card = {1: 4, 2: 1}

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "did in (100,101)" in sql
            assert "queue = ?" in sql
            assert args == (2,)
            return list(cards)

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            id_prefix = "cid in (" if "from revlog" in sql else "id in ("
            requested_ids_start = sql.index(id_prefix) + len(id_prefix)
            requested_ids_end = sql.index(")", requested_ids_start)
            requested_ids = {
                int(card_id)
                for card_id in sql[requested_ids_start:requested_ids_end].split(",")
            }
            assert requested_ids <= set(cards)
            if "from revlog" in sql:
                assert rwkv_scheduler._rwkv_historical_answer_sql_condition("r") in sql
                return [
                    (
                        card_id,
                        (43 - elapsed_days) * 86_400 * 1000,
                    )
                    for card_id, elapsed_days in latest_review_elapsed_days_by_card.items()
                    if card_id in requested_ids
                ]

            assert "from cards" in sql
            return [
                (
                    card.id,
                    card.nid,
                    card.did,
                    0,
                    card.type,
                    card.queue,
                    card.due,
                    0,
                    card.ivl,
                    card.factor,
                    card.reps,
                    card.lapses,
                    "",
                )
                for card in cards.values()
                if card.id in requested_ids
            ]

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "reviewOrder": review_order,
            }
            if new_gather_priority is not None:
                config["newCardGatherPriority"] = new_gather_priority
            if rwkv_config_in_other:
                nested: dict[str, object] = {"rwkv_review_enabled": rwkv_curve_enabled}
                nested["rwkv_review_instant_order_enabled"] = rwkv_instant_order_enabled
                nested["rwkv_review_min_intervening_reviews"] = (
                    rwkv_min_intervening_reviews
                )
                nested["rwkv_review_min_elapsed_secs"] = 0
                if rwkv_candidate_refresh_enabled:
                    nested["rwkv_review_candidate_refresh_enabled"] = True
                if precompute_next_card is not None:
                    nested["rwkv_review_precompute_next_card"] = precompute_next_card
                if batch_size is not None:
                    nested["rwkv_review_batch_size"] = batch_size
                config["other"] = {"jschoreels.rwkv": nested}
            else:
                config["rwkvReviewEnabled"] = rwkv_curve_enabled
                config["rwkvReviewInstantOrderEnabled"] = rwkv_instant_order_enabled
                config["rwkvReviewMinInterveningReviews"] = rwkv_min_intervening_reviews
                config["rwkvReviewMinElapsedSecs"] = 0
                if rwkv_candidate_refresh_enabled:
                    config["rwkvReviewCandidateRefreshEnabled"] = True
                if precompute_next_card is not None:
                    config["rwkvReviewPrecomputeNextCard"] = precompute_next_card
                if batch_size is not None:
                    config["rwkvReviewBatchSize"] = batch_size
            return config

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            raise AssertionError("queue scores should bulk-load card rows")

    col = SimpleNamespace(
        _backend=rpc,
        db=DB(),
        decks=Decks(),
        sched=Scheduler(),
        get_card=lambda card_id: (_ for _ in ()).throw(
            AssertionError("queue scores should bulk-load card rows")
        ),
    )
    return SimpleNamespace(mw=SimpleNamespace(col=col), cards=cards)


def _rwkv_reviewer(
    *,
    rwkv_review_enabled: bool = True,
    rwkv_review_enforce_grade_order: bool = True,
    rwkv_review_instant_order_enabled: bool = False,
    rwkv_review_dynamic_preset_replay: bool = False,
    rwkv_review_first_review_elapsed_from_card_creation: bool = False,
    resolved_preset_id: str | None = "1000",
    preset_desired_retention: float | None = None,
    deck_desired_retention: float | None = None,
    rpc: _RwkvQueueScoreRpc | None = None,
    historical_review_rows: (list[tuple[object, ...]] | None) = None,
) -> SimpleNamespace:
    if historical_review_rows is not None:
        historical_review_rows = _benchmark_valid_historical_rows(
            historical_review_rows
        )
    states = SchedulingStates()
    states.current.normal.review.elapsed_days = 7

    class Scheduler:
        def __init__(self) -> None:
            self.states = states

        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(
                now=42 * 86_400 + 100,
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            return self.states

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return self._config(deck_id)

        def all_config(self) -> list[dict[str, object]]:
            return [self._config(10)]

        def _config(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "rwkvReviewEnabled": rwkv_review_enabled,
                "rwkvReviewEnforceGradeOrder": rwkv_review_enforce_grade_order,
                "rwkvReviewInstantOrderEnabled": (rwkv_review_instant_order_enabled),
                "rwkvReviewDynamicPresetReplay": rwkv_review_dynamic_preset_replay,
                "rwkvReviewFirstReviewElapsedFromCardCreation": (
                    rwkv_review_first_review_elapsed_from_card_creation
                ),
            }
            if deck_desired_retention is not None:
                config["desiredRetention"] = deck_desired_retention
            return config

    col = SimpleNamespace(
        sched=Scheduler(),
        decks=Decks(),
    )
    if rpc is not None:
        col._backend = rpc
    if historical_review_rows is not None:

        class DB:
            def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
                assert "from revlog r" in sql
                assert "join cards c" in sql
                assert args == ()
                return historical_review_rows

            def execute(self, sql: str) -> None:
                pytest.fail(f"unexpected DB execute: {sql}")

            def executemany(
                self,
                sql: str,
                rows: list[tuple[int, float, str, int, str, int]],
            ) -> None:
                pytest.fail(f"unexpected DB executemany: {sql}, {rows}")

        col.db = DB()
    if resolved_preset_id is not None:
        col.fsrs_preset_for_card = lambda card_id: SimpleNamespace(
            id=resolved_preset_id,
            desired_retention=preset_desired_retention,
        )

    return SimpleNamespace(
        _v3=SimpleNamespace(states=states),
        mw=SimpleNamespace(col=col),
    )


def _rwkv_cache_reviewer(
    *,
    profile_folder: Path,
    rows: list[tuple[int, ...]],
    deck_config_overrides: dict[str, object] | None = None,
) -> SimpleNamespace:
    rows[:] = cast(list[tuple[int, ...]], _benchmark_valid_historical_rows(rows))
    states = SchedulingStates()
    rwkv_retrievability_rows: list[tuple[int, float, str, int, str, int]] = []
    saved_deck_configs: list[dict[str, object]] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[int, ...]]:
            if "PRAGMA table_info" in sql:
                if "revlog" in sql:
                    return [
                        (0, "id"),
                        (1, "cid"),
                        (2, "ease"),
                        (3, "ivl"),
                        (4, "lastIvl"),
                        (5, "time"),
                        (6, "factor"),
                        (7, "type"),
                    ]
                return [
                    (0, "revlog_id"),
                    (1, "prediction"),
                    (2, "source"),
                    (3, "updated_at"),
                    (4, "sample_role"),
                    (5, "fold_index"),
                ]
            if "FROM search_stats_rwkv_review_retrievability cache" in sql:
                requested_ids = _sql_integers_inside_first_in_clause(sql)
                return [
                    (review_id, prediction)
                    for review_id, prediction, *_ in rwkv_retrievability_rows
                    if review_id in requested_ids
                ]
            assert "from revlog r" in sql
            assert "join cards c" in sql
            selected = list(rows)
            if "and r.cid in (" in sql:
                _, _, after_in = sql.partition("and r.cid in (")
                card_ids = {
                    int(value) for value in after_in.partition(")")[0].split(",")
                }
                selected = [row for row in selected if row[1] in card_ids]
            if args:
                assert len(args) == 1
                after_review_id = args[0]
                assert isinstance(after_review_id, int)
                return [row for row in selected if row[0] > after_review_id]
            return selected

        def scalar(self, sql: str, *args: object) -> int | None:
            if "select crt from col" in sql:
                assert args == ()
                return 12345
            if "sample_role =" in sql:
                assert len(args) == 2
                last_review_id, sample_role = args
                assert isinstance(last_review_id, int)
                return next(
                    (
                        1
                        for review_id, prediction, _, _, row_sample_role, _ in rwkv_retrievability_rows
                        if review_id <= last_review_id
                        and 0 <= prediction <= 1
                        and row_sample_role == sample_role
                    ),
                    None,
                )
            assert "from revlog" in sql
            assert len(args) == 1
            if "order by id desc" in sql:
                card_id = args[0]
                assert isinstance(card_id, int)
                review_ids = [
                    row[0]
                    for row in rows
                    if row[1] == card_id
                    and 1 <= row[4] <= 4
                    and (row[6] in (0, 1, 2, 3) or row[6] == 4)
                ]
                return max(review_ids, default=None)

            last_review_id = args[0]
            assert isinstance(last_review_id, int)
            if "search_stats_rwkv_review_retrievability" in sql:
                review_ids = {
                    row[0]
                    for row in rows
                    if row[0] <= last_review_id
                    and 1 <= row[4] <= 4
                    and (row[6] in (0, 1, 2, 3) or row[6] == 4)
                }
                return sum(
                    1
                    for review_id, prediction, *_ in rwkv_retrievability_rows
                    if review_id in review_ids and 0 <= prediction <= 1
                )
            return sum(1 for row in rows if row[0] <= last_review_id)

        def execute(self, sql: str) -> None:
            pytest.fail(f"unexpected DB execute: {sql}")

        def executemany(
            self,
            sql: str,
            cache_rows: list[tuple[int, float, str, int, str, int]],
        ) -> None:
            pytest.fail(f"unexpected DB executemany: {sql}, {cache_rows}")

    class Backend:
        def set_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            rows: Sequence[object],
        ) -> None:
            existing = {row[0]: row for row in rwkv_retrievability_rows}
            for row in rows:
                review_id = getattr(row, "revlog_id")
                prediction = getattr(row, "prediction")
                sample_role = getattr(row, "sample_role", "final_fit")
                fold_index = getattr(row, "fold_index", -1)
                existing[review_id] = (
                    review_id,
                    prediction,
                    source,
                    0,
                    sample_role,
                    fold_index,
                )
            rwkv_retrievability_rows[:] = [
                existing[review_id] for review_id in sorted(existing)
            ]

        def prune_rwkv_review_retrievability_cache_rows(
            self,
            *,
            source: str,
            keep: Sequence[object],
            superseded_sources: Sequence[str],
        ) -> int:
            kept = {
                (
                    getattr(key, "revlog_id"),
                    getattr(key, "sample_role"),
                    getattr(key, "fold_index"),
                )
                for key in keep
            }
            before = len(rwkv_retrievability_rows)
            rwkv_retrievability_rows[:] = [
                row
                for row in rwkv_retrievability_rows
                if row[2] not in superseded_sources
                and (row[2] != source or (row[0], row[4], row[5]) in kept)
            ]
            return before - len(rwkv_retrievability_rows)

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

        def get_scheduling_states(self, card_id: int) -> SchedulingStates:
            return states

    class Decks:
        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=100)]

        def all_config(self) -> list[dict[str, object]]:
            return [self.config_dict_for_deck_id(100)]

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100]

        def get_config(self, config_id: int) -> dict[str, object] | None:
            if config_id == 1000:
                return self.config_dict_for_deck_id(100)
            return None

        def update_config(self, config: dict[str, object]) -> None:
            saved_deck_configs.append(config)

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            config: dict[str, object] = {
                "id": deck_id * 10,
                "rwkvReviewEnabled": True,
            }
            if deck_config_overrides is not None:
                config.update(deck_config_overrides)
            return config

    col = SimpleNamespace(
        db=DB(),
        sched=Scheduler(),
        decks=Decks(),
        _backend=Backend(),
        path=str(profile_folder / "collection.anki2"),
        fsrs_preset_for_card=lambda card_id: SimpleNamespace(id="1000"),
        rwkv_retrievability_rows=rwkv_retrievability_rows,
        saved_deck_configs=saved_deck_configs,
    )
    mw = SimpleNamespace(
        col=col,
        pm=SimpleNamespace(profileFolder=lambda: str(profile_folder)),
    )
    return SimpleNamespace(_v3=SimpleNamespace(states=states), mw=mw)


def _benchmark_valid_historical_rows(
    rows: Sequence[tuple[object, ...]],
) -> list[tuple[object, ...]]:
    seen_cards: set[int] = set()
    normalized: list[tuple[object, ...]] = []
    for row in rows:
        if len(row) < 7 or not isinstance(row[1], int):
            normalized.append(row)
            continue
        card_id = row[1]
        if card_id in seen_cards:
            normalized.append(row)
            continue
        seen_cards.add(card_id)
        normalized.append((*row[:6], 0, *row[7:]))
    return normalized


def _rwkv_sse_harness_review_retrievability(
    col: SimpleNamespace,
    revlog_ids: list[int],
) -> dict[str, object]:
    requested_review_ids = list(dict.fromkeys(revlog_ids))
    if not requested_review_ids:
        return {"column": None, "data": []}

    table = "search_stats_rwkv_review_retrievability"
    reviews = ",".join(str(revlog_id) for revlog_id in requested_review_ids)
    predictions_by_revlog_id = {
        row[0]: row[1]
        for row in col.db.all(f"""
        SELECT cache.revlog_id, cache.prediction
        FROM {table} cache
        WHERE cache.revlog_id IN ({reviews})
        ORDER BY cache.revlog_id
        """)
        if row[0] in requested_review_ids
        and _rwkv_sse_harness_valid_probability(row[1])
    }

    if set(requested_review_ids) - set(predictions_by_revlog_id):
        return {"column": None, "data": []}

    return {
        "column": table,
        "data": sorted(predictions_by_revlog_id.items()),
    }


def _rwkv_sse_harness_valid_probability(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value <= 1
    )


def _sql_integers_inside_first_in_clause(sql: str) -> set[int]:
    _, _, after_in = sql.partition(" IN (")
    inside, _, _ = after_in.partition(")")
    return {int(value.strip()) for value in inside.split(",") if value.strip()}


def _attach_progress_taskman(
    mw: SimpleNamespace,
) -> tuple[Any, list[dict[str, object]]]:
    progress_updates: list[dict[str, object]] = []

    class Progress:
        def update(self, **kwargs: object) -> None:
            progress_updates.append(kwargs)

    class Taskman:
        def __init__(self) -> None:
            self.with_progress_kwargs: dict[str, object] | None = None

        def run_on_main(self, callback: object) -> None:
            assert callable(callback)
            callback()

        def with_progress(
            self,
            task: object,
            on_done: object,
            **kwargs: object,
        ) -> None:
            assert callable(task)
            assert callable(on_done)
            self.with_progress_kwargs = kwargs
            future: Future[bool] = Future()
            try:
                future.set_result(task())
            except Exception as exc:
                future.set_exception(exc)
            on_done(future)

    taskman = Taskman()
    mw.taskman = taskman
    mw.progress = Progress()
    mw.inMainThread = lambda: True
    return taskman, progress_updates


def _expected_preset_hash(preset_id: str) -> int:
    digest = hashlib.blake2b(preset_id.encode("utf8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 63) - 1)


def _rwkv_card(
    *,
    card_id: int,
    note_id: int,
    duration_millis: int,
    deck_id: int = 100,
    last_review_time: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=card_id,
        nid=note_id,
        did=deck_id,
        type=2,
        queue=2,
        due=50,
        ivl=4,
        factor=2500,
        reps=5,
        lapses=1,
        last_review_time=last_review_time,
        time_taken=lambda capped=True: duration_millis,
    )


def _rwkv_review_input(*, card_id: int, note_id: int) -> RwkvReviewInput:
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card_id,
            note_id=note_id,
            deck_id=100,
            preset_id=1000,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=2,
        card_queue=2,
        card_due=50,
        interval_days=4,
        ease_factor=2500,
        reps=5,
        lapses=1,
        day_offset=42,
        current_state_kind="normal",
        current_normal_state_kind="review",
        current_elapsed_days=7,
        current_elapsed_seconds=604800,
    )


class _MultiBatchStateTokenBackend:
    def __init__(self) -> None:
        self.generation = 0
        self.prediction_calls: list[list[int]] = []

    def warm_up(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("test warm-up is pre-seeded")

    def state_generation(self) -> int:
        return self.generation

    def cached_review_input_predictions(
        self,
        inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    ) -> tuple[
        list[RwkvReviewPrediction | None],
        list[tuple[int, RwkvReviewPredictionRequest]],
        int,
    ]:
        return (
            [None] * len(inputs_by_index),
            [
                (
                    index,
                    RwkvReviewPredictionRequest(review_input=review_input),
                )
                for index, review_input in inputs_by_index
            ],
            0,
        )

    def predict_review_requests(
        self,
        requests: Sequence[RwkvReviewPredictionRequest],
    ) -> list[RwkvReviewPrediction]:
        self.prediction_calls.append(
            [request.review_input.identity.card_id for request in requests]
        )
        return [
            RwkvReviewPrediction(
                retrievability=0.60,
                current_interval=10,
                current_s90=20,
            )
            for _ in requests
        ]


def _mutate_multi_batch_prediction_state(
    mutation: str,
    *,
    reviewer: object,
    backend_a: _MultiBatchStateTokenBackend,
    backend_b: _MultiBatchStateTokenBackend,
) -> None:
    if mutation == "backend_swap":
        set_reviewer_backend(backend_b)
    elif mutation == "same_backend_reset":
        set_reviewer_backend(backend_a)
    elif mutation == "backend_aba":
        set_reviewer_backend(backend_b)
        set_reviewer_backend(backend_a)
    elif mutation == "runtime_generation":
        backend_a.generation += 1
    elif mutation == "dynamic_epoch":
        with rwkv_scheduler._reviewer_backend_state_lock:
            rwkv_scheduler._dynamic_desired_retention_generation += 1
    elif mutation == "study_epoch":
        with rwkv_scheduler._reviewer_backend_state_lock:
            rwkv_scheduler._rwkv_study_queue_generation += 1
    else:
        assert mutation == "resident_invalidation"
        rwkv_scheduler._invalidate_reviewer_backend_state(
            reviewer,
            reason="multi-batch test",
        )


def _start_multi_batch_execution_lock_holder(
    release: threading.Event,
) -> threading.Thread:
    acquired = threading.Event()

    def hold() -> None:
        rwkv_scheduler._reviewer_backend_execution_lock.acquire()
        try:
            acquired.set()
            assert release.wait(timeout=5)
        finally:
            rwkv_scheduler._reviewer_backend_execution_lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    assert acquired.wait(timeout=5)
    return thread


@pytest.mark.parametrize(
    "mutation",
    (
        "backend_swap",
        "same_backend_reset",
        "backend_aba",
        "runtime_generation",
        "dynamic_epoch",
        "study_epoch",
        "resident_invalidation",
        "collection_swap",
        "collection_backend_swap",
        "contention",
    ),
)
def test_stats_multi_batch_discards_scores_after_prediction_state_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    backend_a = _MultiBatchStateTokenBackend()
    backend_b = _MultiBatchStateTokenBackend()
    rpc = _RwkvQueueScoreRpc()
    replacement_rpc = _RwkvQueueScoreRpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        sched=SimpleNamespace(
            _timing_today=lambda: SimpleNamespace(
                days_elapsed=42,
                next_day_at=43 * 86_400,
            )
        ),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, _rwkv_review_input(card_id=1, note_id=101))],
            128: [(2, _rwkv_review_input(card_id=2, note_id=102))],
        },
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_prepare_reviewer_backend_for_stats",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **kwargs: input_build,
    )

    original_predict = rwkv_scheduler._rwkv_review_scores_for_inputs
    predict_calls = 0
    lock_release = threading.Event()
    lock_thread: threading.Thread | None = None

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
        state_token: (
            rwkv_scheduler._ReviewerBackendPredictionStateToken | None
        ) = None,
    ) -> list[tuple[int, float]] | None:
        nonlocal lock_thread, predict_calls
        second_contended_batch = mutation == "contention" and predict_calls == 1
        try:
            result = original_predict(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
            )
        finally:
            if second_contended_batch:
                lock_release.set()
                assert lock_thread is not None
                lock_thread.join(timeout=5)
                assert not lock_thread.is_alive()
        predict_calls += 1
        if predict_calls == 1:
            if mutation == "contention":
                lock_thread = _start_multi_batch_execution_lock_holder(lock_release)
            elif mutation == "collection_swap":
                reviewer.mw.col = SimpleNamespace(
                    _backend=replacement_rpc,
                    db=object(),
                    sched=col.sched,
                )
            elif mutation == "collection_backend_swap":
                col._backend = replacement_rpc
            else:
                _mutate_multi_batch_prediction_state(
                    mutation,
                    reviewer=reviewer,
                    backend_a=backend_a,
                    backend_b=backend_b,
                )
        return result

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_scores_for_inputs",
        predict,
    )

    previous_backend = set_reviewer_backend(backend_a)
    resident_key = (id(backend_a), id(col))
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        status = prepare_stats_retrievability_scores(reviewer, "rated:7")
    finally:
        lock_release.set()
        if lock_thread is not None:
            lock_thread.join(timeout=5)
            assert not lock_thread.is_alive()
        set_reviewer_backend(previous_backend)

    expected_status = (
        rwkv_scheduler.RwkvStatsPreparationStatus.PENDING
        if mutation == "contention"
        else rwkv_scheduler.RwkvStatsPreparationStatus.FAILED
    )
    assert status == expected_status
    assert rpc.stats_calls == []
    assert replacement_rpc.stats_calls == []
    assert backend_a.prediction_calls == [[1]]
    assert backend_b.prediction_calls == []


def test_stats_single_flight_key_changes_after_same_backend_reset() -> None:
    backend = cast(Any, SimpleNamespace(state_generation=lambda: 0))
    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=object(),
                sched=SimpleNamespace(
                    _timing_today=lambda: SimpleNamespace(
                        days_elapsed=42,
                        next_day_at=43 * 86_400,
                    )
                ),
            )
        )
    )

    set_reviewer_backend(backend)
    first_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert first_token is not None
    first_key = rwkv_scheduler._rwkv_stats_prepare_key(
        reviewer,
        "rated:7",
        state_token=first_token,
    )

    set_reviewer_backend(backend)
    second_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert second_token is not None
    second_key = rwkv_scheduler._rwkv_stats_prepare_key(
        reviewer,
        "rated:7",
        state_token=second_token,
    )

    assert first_key is not None
    assert second_key is not None
    assert first_key != second_key
    assert not rwkv_scheduler._reviewer_backend_prediction_state_token_is_current(
        first_token
    )


def test_tokenized_candidate_prediction_aborts_on_contention() -> None:
    prediction_calls = 0

    def predict_reviews(
        candidates: Sequence[RwkvReviewCandidate],
    ) -> list[RwkvReviewPrediction]:
        nonlocal prediction_calls
        prediction_calls += 1
        return [RwkvReviewPrediction(retrievability=0.5) for _ in candidates]

    backend = cast(
        Any,
        SimpleNamespace(
            predict_reviews=predict_reviews,
            state_generation=lambda: 0,
        ),
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=_RwkvQueueScoreRpc(),
                db=object(),
            )
        )
    )
    set_reviewer_backend(backend)
    state_token = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    assert state_token is not None

    release = threading.Event()
    thread = _start_multi_batch_execution_lock_holder(release)
    try:
        with pytest.raises(rwkv_scheduler._ReviewerBackendPredictionAborted):
            rwkv_scheduler._predict_review_batch(
                [
                    RwkvReviewCandidate(
                        reviewer=reviewer,
                        card=SimpleNamespace(id=1),
                    )
                ],
                state_token=state_token,
            )
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert prediction_calls == 0


@pytest.mark.parametrize(
    "mutation",
    (
        "backend_swap",
        "same_backend_reset",
        "backend_aba",
        "runtime_generation",
        "dynamic_epoch",
        "study_epoch",
        "resident_invalidation",
        "collection_swap",
        "collection_backend_swap",
        "contention",
    ),
)
def test_reschedule_multi_batch_discards_items_after_prediction_state_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    class Rpc:
        def __init__(self) -> None:
            self.apply_calls: list[bytes] = []

        def apply_rwkv_review_reschedule_raw(self, message: bytes) -> bytes:
            self.apply_calls.append(message)
            return b""

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"id": 1000, "rwkvReviewEnabled": True}

    backend_a = _MultiBatchStateTokenBackend()
    backend_b = _MultiBatchStateTokenBackend()
    rpc = Rpc()
    replacement_rpc = Rpc()
    col = SimpleNamespace(
        _backend=rpc,
        db=object(),
        decks=Decks(),
    )
    mw = SimpleNamespace(col=col)
    reviewer = SimpleNamespace(mw=mw)
    inputs = [
        (
            card_id,
            _rwkv_review_input(card_id=card_id, note_id=card_id + 1000),
        )
        for card_id in range(1, 130)
    ]
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={8192: inputs},
        loaded_rows=len(inputs),
        parsed_cards=len(inputs),
        cards_with_state=len(inputs),
        disabled_config_cards=0,
        eligible_cards=len(inputs),
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "warm_up_rwkv_state",
        lambda mw, *, progress=None: True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: input_build,
    )

    original_predict = rwkv_scheduler._rwkv_review_predictions_for_inputs
    predict_calls = 0
    lock_release = threading.Event()
    lock_thread: threading.Thread | None = None

    def predict(
        inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
        *,
        batch_size: int,
        state_token: (
            rwkv_scheduler._ReviewerBackendPredictionStateToken | None
        ) = None,
    ) -> list[RwkvReviewPrediction | None] | None:
        nonlocal lock_thread, predict_calls
        second_contended_batch = mutation == "contention" and predict_calls == 1
        try:
            result = original_predict(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
            )
        finally:
            if second_contended_batch:
                lock_release.set()
                assert lock_thread is not None
                lock_thread.join(timeout=5)
                assert not lock_thread.is_alive()
        predict_calls += 1
        if predict_calls == 1:
            if mutation == "contention":
                lock_thread = _start_multi_batch_execution_lock_holder(lock_release)
            elif mutation == "collection_swap":
                mw.col = SimpleNamespace(
                    _backend=replacement_rpc,
                    db=object(),
                    decks=Decks(),
                )
            elif mutation == "collection_backend_swap":
                col._backend = replacement_rpc
            else:
                _mutate_multi_batch_prediction_state(
                    mutation,
                    reviewer=reviewer,
                    backend_a=backend_a,
                    backend_b=backend_b,
                )
        return result

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_predictions_for_inputs",
        predict,
    )

    previous_backend = set_reviewer_backend(backend_a)
    resident_key = (id(backend_a), id(col))
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    try:
        result = rwkv_scheduler.reschedule_rwkv_review_cards(mw, deck_id=100)
    finally:
        lock_release.set()
        if lock_thread is not None:
            lock_thread.join(timeout=5)
            assert not lock_thread.is_alive()
        set_reviewer_backend(previous_backend)

    assert result.built is False
    assert result.changes is None
    assert rpc.apply_calls == []
    assert replacement_rpc.apply_calls == []
    assert backend_a.prediction_calls == [list(range(1, 129))]
    assert backend_b.prediction_calls == []


def _rwkv_async_test_work(
    backend: object,
    *,
    state_generation: int = 0,
) -> rwkv_scheduler.RwkvReviewQueueOrderAsyncWork:
    review_input = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, review_input)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    return rwkv_scheduler.RwkvReviewQueueOrderAsyncWork(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        batch_size=512,
        state_generation=state_generation,
        input_build=input_build,
        inputs_by_card_id=((1, review_input),),
        predictions=(None,),
        requests_by_index=(),
        resident_inputs_by_index=((0, review_input),),
        cache_hits=0,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        backend=cast(Any, backend),
    )


def _rwkv_checkpoint_test_history(
    review_count: int,
) -> rwkv_scheduler.RwkvHistoricalReviewInputs:
    reviews = [
        replace(
            _rwkv_review_input(
                card_id=(index % 2) + 1,
                note_id=10 + (index % 2),
            ),
            is_query=False,
            ease=(index % 4) + 1,
            interval_days=index + 1,
        )
        for index in range(review_count)
    ]
    review_ids = [1_000 + index * 1_000 for index in range(review_count)]
    previous_ids: dict[int, int] = {}
    previous_intervals: dict[int, int] = {}
    review_counts: dict[int, int] = {}
    history_hash = rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        review_counts[card_id] = review_counts.get(card_id, 0) + 1
        history_hash = rwkv_scheduler._rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

    return rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=review_ids[-1],
        review_count=review_count,
        history_hash=history_hash,
        replay_key="checkpoint-replay",
    )


def _assert_rwkv_checkpoint_history_matches(
    actual: rwkv_scheduler.RwkvHistoricalReviewInputs,
    expected: rwkv_scheduler.RwkvHistoricalReviewInputs,
) -> None:
    assert actual.reviews == []
    assert actual.review_ids == []
    assert actual.previous_review_id_by_card == expected.previous_review_id_by_card
    assert (
        actual.previous_interval_days_by_card == expected.previous_interval_days_by_card
    )
    assert actual.review_count_by_card == expected.review_count_by_card
    assert actual.last_review_id == expected.last_review_id
    assert actual.review_count == expected.review_count
    assert actual.history_hash == expected.history_hash
    assert actual.replay_key == expected.replay_key


def _rwkv_resident_identity(
    *,
    last_review_id: int = 2000,
    review_count: int = 2,
    history_hash: str = "c" * 64,
    replay_key: str = "canonical-replay",
) -> rwkv_scheduler.RwkvResidentStateIdentity:
    return rwkv_scheduler.RwkvResidentStateIdentity(
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=history_hash,
        replay_key=replay_key,
    )


def _rwkv_canonical_history() -> rwkv_scheduler.RwkvHistoricalReviewInputs:
    return rwkv_scheduler.RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card={},
        previous_interval_days_by_card={},
        review_count_by_card={},
        last_review_id=2000,
        review_count=2,
        history_hash="d" * 64,
        replay_key="canonical-replay",
    )


def _rwkv_memorised_test_identity(
    *,
    day_offset: int,
    review_ids: Sequence[int],
    reviews: Sequence[RwkvReviewInput],
    model: str = "same",
    replay_key: str = "same-replay",
) -> str:
    history_hash = rwkv_scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        history_hash = rwkv_scheduler._rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )
    return json.dumps(
        {
            "version": 3,
            "model": model,
            "replayKey": replay_key,
            "historyHash": history_hash,
            "dayOffset": day_offset,
            "lastReviewId": review_ids[-1] if review_ids else 0,
            "reviewCount": len(review_ids),
        },
        sort_keys=True,
    )


def _normal_review_state(interval: int, fuzz_delta: int) -> SchedulingState:
    state = SchedulingState()
    state.normal.review.scheduled_days = interval
    state.normal.review.fuzz_delta_days = fuzz_delta
    return state


def _learning_state() -> SchedulingState:
    state = SchedulingState()
    state.normal.learning.scheduled_secs = 60
    return state


def _relearning_state() -> SchedulingState:
    state = SchedulingState()
    state.normal.relearning.review.scheduled_days = 2
    state.normal.relearning.learning.scheduled_secs = 120
    return state


def _filtered_preview_state() -> SchedulingState:
    state = SchedulingState()
    state.filtered.preview.scheduled_secs = 180
    return state


def test_redo_of_the_undo_restored_card_on_screen_lets_it_leave() -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer.card = SimpleNamespace(id=2)
    reviewer._rwkv_undo_restored_card_active = True

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])

    assert reviewer._rwkv_undo_restored_card_active is False


def test_redo_of_another_card_keeps_the_undo_restored_card_on_screen() -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer.card = SimpleNamespace(id=5)
    reviewer._rwkv_undo_restored_card_active = True

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])

    assert reviewer._rwkv_undo_restored_card_active is True


@pytest.mark.parametrize(
    "failure",
    ["no_backend", "not_ready", "busy", "no_prediction", "error", "states_error"],
)
def test_failed_prediction_does_not_reuse_old_answer_metadata(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer._review_card_generation = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=2, good=3, easy=4),
        s90_overrides=RwkvIntervalOverride(again=5, hard=6, good=7, easy=8),
    )
    rwkv_scheduler._store_reviewer_prediction(
        reviewer, card, prediction, review_enabled=True, interval_override_used=True
    )
    assert rwkv_scheduler.has_reviewer_prediction(reviewer)
    # The same card has been presented again after an answer or undo.
    reviewer._review_card_generation = 2
    assert rwkv_scheduler._current_reviewer_prediction(reviewer, card) is None
    assert not rwkv_scheduler.has_reviewer_prediction(reviewer)

    if failure != "no_backend":

        class Backend:
            def predict_review_curve(
                self, *, reviewer: object, card: object
            ) -> RwkvReviewPrediction | None:
                if failure == "error":
                    raise RuntimeError("prediction failed")
                if failure == "states_error":
                    return prediction
                return None

        backend = Backend()
        set_reviewer_backend(backend)
        monkeypatch.setattr(
            rwkv_scheduler,
            "_reviewer_backend_ready_for_review",
            lambda _: failure != "not_ready",
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_reviewer_backend_warmed_up", lambda _: True
        )

        @contextmanager
        def access(**_kwargs: object) -> Iterator[object | None]:
            yield None if failure == "busy" else backend

        monkeypatch.setattr(
            rwkv_scheduler, "_try_reviewer_backend_prediction_access", access
        )
        if failure == "states_error":

            def fail_to_build_states(*_args: object) -> SchedulingStates:
                raise RuntimeError("could not build scheduling states")

            monkeypatch.setattr(
                rwkv_scheduler, "rwkv_curve_scheduling_states", fail_to_build_states
            )

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert rwkv_scheduler._current_reviewer_prediction(reviewer, card) is None
    assert not hasattr(answer, "rwkv_s90")
    assert not hasattr(answer, "rwkv_retrievability")


@pytest.mark.parametrize("failure", ["no_prediction", "states_error"])
def test_answer_redraw_keeps_metadata_for_already_displayed_states(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=4, good=9, easy=18),
        s90_overrides=RwkvIntervalOverride(again=2, hard=5, good=10, easy=20),
    )

    class Backend:
        failed = False

        def predict_review(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction | None:
            if self.failed and failure == "no_prediction":
                return None
            return prediction

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer._review_card_generation = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=0))
    displayed = update_reviewer_scheduling_states(states, reviewer, card)
    assert displayed.good.normal.review.scheduled_days == 9
    reviewer._v3.states = displayed

    backend.failed = True
    if failure == "states_error":

        def fail_to_build_states(*_args: object) -> SchedulingStates:
            raise RuntimeError("could not build scheduling states")

        monkeypatch.setattr(
            rwkv_scheduler, "rwkv_curve_scheduling_states", fail_to_build_states
        )
    redrawn = update_reviewer_scheduling_states(displayed, reviewer, card)
    assert redrawn == displayed
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert answer.rwkv_s90 == pytest.approx(10)
    assert answer.rwkv_retrievability == pytest.approx(0.62)


def test_repeated_card_does_not_inherit_previous_reviewer_prediction() -> None:
    from aqt.reviewer import Reviewer

    template = _rwkv_reviewer()
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = template.mw
    reviewer.mw.reviewer = reviewer
    reviewer._v3 = template._v3
    reviewer._review_card_generation = 0
    reviewer._reps = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    reviewer.card = card
    reviewer._previous_card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer._card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer._get_rwkv_undo_restored_card = lambda: False

    def fetch_same_card() -> None:
        reviewer.card = card
        reviewer._v3 = template._v3

    reviewer._get_next_v3_card = fetch_same_card
    reviewer._showQuestion = lambda: None
    reviewer.set_review_actions_blocked = lambda _blocked: None
    reviewer._set_review_answer_actions_blocked = lambda _blocked: None
    reviewer.nextCard()

    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=2, good=3, easy=4),
        s90_overrides=RwkvIntervalOverride(again=5, hard=6, good=7, easy=8),
    )

    class Backend:
        def predict_review(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction:
            return prediction

    set_reviewer_backend(Backend())
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=2, fuzz_delta=0))
    update_reviewer_scheduling_states(states, reviewer, card)
    before = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(before, reviewer, card, ease=3)
    assert before.rwkv_s90 == 7

    reviewer.nextCard()
    assert reviewer.card is card
    set_reviewer_backend(None)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert not hasattr(answer, "rwkv_s90")
    assert not hasattr(answer, "rwkv_retrievability")


def test_rwkv_workload_forecast_builds_cards_and_returns_plain_bands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rwkv_deck_review = _rwkv_review_input(card_id=1, note_id=10)
    fsrs_review = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        identity=RwkvReviewIdentity(card_id=2, note_id=20, deck_id=200, preset_id=2),
        target_retentions=(0.8, 0.8, 0.8, 0.8),
        card_queue=1,
    )
    new_card = replace(
        _rwkv_review_input(card_id=3, note_id=30),
        card_type=0,
        card_queue=0,
        current_elapsed_days=None,
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            64: [(1, rwkv_deck_review), (2, fsrs_review), (3, new_card)]
        },
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=2,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    band = (2.0, 1.0, 1.0, 2.0, 3.0, 4.0)

    class Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def supports_resident_workload_simulation(self) -> bool:
            return True

        def restore_cache_snapshot(self, _snapshot: object) -> None:
            raise AssertionError("the forecast must not restore any state")

        def forecast_workload(self, **kwargs: object) -> object:
            progress = cast(Callable[[int, int], None], kwargs.pop("progress"))
            progress(1, 2)
            self.calls.append(kwargs)
            return (
                2,
                [(0, band, band, band, band, band), (1, band, band, band, band, band)],
                [(100, [1.0, 2.0], [1.0, 1.5], [0.0, 1.0])],
                1,
            )

    decks = {
        100: {"id": 100, "revToday": [42, 5], "newToday": [41, 3]},
        200: {"id": 200},
    }
    configs = {
        100: {
            "rev": {"perDay": 50},
            "new": {"perDay": 4},
            "desiredRetention": 0.85,
            "other": {"jschoreels.rwkv": {"rwkv_review_enabled": True}},
        },
        200: {"rev": {"perDay": 30}, "new": {"perDay": 0}, "desiredRetention": 0.9},
    }
    col_config = {"fsrs": True, "newCardsIgnoreReviewLimit": True}
    mw = SimpleNamespace(
        col=SimpleNamespace(
            db=SimpleNamespace(),
            sched=SimpleNamespace(today=42),
            decks=SimpleNamespace(
                get=lambda deck_id, default=False: decks.get(deck_id, default),
                config_dict_for_deck_id=lambda deck_id: configs[deck_id],
            ),
            get_config=lambda key, default=None: col_config.get(key, default),
        )
    )
    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    key = (id(backend), id(mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[key] = _rwkv_resident_identity()
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: True
    )
    monkeypatch.setattr(rwkv_scheduler, "_reviewer_backend_warmed_up", lambda _: True)
    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_review_input_batches_for_search",
        lambda **kwargs: (
            input_build
            if kwargs["include_comparison_data"] and kwargs["include_disabled_decks"]
            else None
        ),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "_resolve_dynamic_desired_retentions_for_input_build",
        lambda _reviewer, build: build,
    )
    review_model = SimpleNamespace(grade_seconds=(1.0, 2.0, 3.0, 4.0))
    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_simulator_review_model", lambda _: review_model
    )
    progress: list[tuple[int, int]] = []

    result = rwkv_scheduler.forecast_rwkv_workload(
        mw=mw,
        search="deck:current",
        days=2,
        paths=2,
        seed=5,
        progress=lambda current, total: progress.append((current, total)),
    )

    assert progress == [(1, 2)]
    (call,) = backend.calls
    cards = cast(list[rwkv_scheduler.RwkvForecastCardInput], call["cards"])
    assert [card.scheduler for card in cards] == [
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_RWKV,
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_FSRS,
        rwkv_scheduler.RWKV_FORECAST_SCHEDULER_RWKV,
    ]
    # Preset DR unless the input already carries a (Dynamic DR) target.
    assert [card.desired_retention for card in cards] == pytest.approx(
        [0.85, 0.8, 0.85]
    )
    # Review due 50 - today 42; learning and new cards are due today.
    assert [card.due_day for card in cards] == [8, 0, 0]
    assert [card.group for card in cards] == [100, 200, 100]
    assert call["groups"] == [(100, 50, 4, 5, 0), (200, 30, 0, 0, 0)]
    assert call["new_cards_ignore_review_limit"] is True
    assert call["days"] == 2 and call["paths"] == 2 and call["seed"] == 5
    assert call["single_step_answers"] is False
    assert result["cards"] == 3
    assert result["cards_by_scheduler"] == {"rwkv": 2, "fsrs": 1}
    assert result["estimated_fsrs_states"] == 1
    daily = cast(list[dict[str, Any]], result["daily"])
    assert [day["day"] for day in daily] == [0, 1]
    assert daily[1]["due"] == {
        "mean": 2.0,
        "p1": 1.0,
        "p5": 1.0,
        "p50": 2.0,
        "p95": 3.0,
        "p99": 4.0,
    }
    assert set(daily[0]) == {"day", "due", "done", "new", "lapses", "seconds"}
    assert result["groups"] == [
        {
            "deck_id": 100,
            "due_mean": [1.0, 2.0],
            "done_mean": [1.0, 1.5],
            "new_mean": [0.0, 1.0],
        }
    ]
    with pytest.raises(ValueError):
        rwkv_scheduler.forecast_rwkv_workload(mw=mw, days=0)


def test_rwkv_workload_forecast_job_reports_progress_and_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def forecast(**kwargs: object) -> dict[str, object]:
        progress = cast(Callable[[int, int], None], kwargs["progress"])
        progress(3, 4)
        calls.append(kwargs)
        return {"version": 1, "daily": []}

    monkeypatch.setattr(rwkv_scheduler, "forecast_rwkv_workload", forecast)
    mw = SimpleNamespace()
    started = rwkv_scheduler.start_rwkv_workload_forecast(mw, search="cid:1", days=7)
    job_id = cast(int, started["job_id"])
    deadline = time.monotonic() + 5
    state = started
    while not state["done"] and time.monotonic() < deadline:
        time.sleep(0.01)
        state = rwkv_scheduler.rwkv_workload_forecast_progress(job_id)
    assert state["phase"] == "complete"
    assert state["result"] == {"version": 1, "daily": []}
    assert (state["current"], state["total"]) == (3, 4)
    assert calls[0]["search"] == "cid:1" and calls[0]["days"] == 7
    assert calls[0]["mw"] is mw
    assert rwkv_scheduler.rwkv_workload_forecast_progress(job_id + 100)["phase"] == (
        "missing"
    )


@pytest.mark.parametrize("answer_time_head", [False, True])
@pytest.mark.parametrize("curve_preset", [False, True])
def test_card_info_without_curve_model_omits_curve_rows(
    curve_preset: bool,
    monkeypatch: pytest.MonkeyPatch,
    answer_time_head: bool,
) -> None:
    """An Instant-Only model alone (the longer Small Instant-Only model
    (SM113)): RWKV-Instant's recall, buttons and after-review rows, and the
    answer-time rows only when the runtime has an answer-time head (an
    instant-only model alone answers with its own head since the time heads
    for the family (SM117)). No RWKV-Curve S90 rows, even for a preset that
    turned on RWKV-Curve before the runtime is reopened; FSRS rows come from
    the card's own stats."""

    expected_snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class InstantOnlyBackend:
        model_name = "sm113"
        instant_model_name = None

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            # The native instant-only runtime has no curve outputs.
            return RwkvReviewPrediction(
                retrievability=0.45,
                button_probabilities=(0.55, 0.10, 0.20, 0.15),
            )

        def has_answer_time_head(self) -> bool:
            return answer_time_head

        def predict_answer_time(self, *_args: object) -> object:
            if not answer_time_head:
                raise AssertionError("no answer time without a head")
            return rwkv_answer_time.RwkvAnswerTimePrediction(
                median_seconds=(9.0, 7.0, 5.0, 3.0),
                fast_probabilities=(0.1, 0.2, 0.3, 0.4),
                mixed_median_seconds=6.0,
            )

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return expected_snapshot

        def predict_retrievability_after_reviews(
            self,
            *,
            answers: Sequence[RwkvReviewInput],
            inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
            snapshot: RwkvBackendCacheSnapshot,
        ) -> list[list[tuple[int, float]]]:
            return [
                [
                    (
                        card_id,
                        0.6
                        + (answer.ease or 0) * 0.05
                        + (0.01 if review_input.current_elapsed_seconds else 0),
                    )
                    for card_id, review_input in inputs_by_card_id
                ]
                for answer in answers
            ]

    monkeypatch.setattr(
        rwkv_scheduler,
        "_rwkv_answer_time_history_features",
        lambda _reviewer, _card_id: [0.0] * 26,
    )
    backend = InstantOnlyBackend()
    set_reviewer_backend(backend)
    assert not rwkv_scheduler.rwkv_workload_simulation_available()
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=curve_preset,
        rwkv_review_instant_order_enabled=True,
    )
    rwkv_scheduler._reviewer_backend_warmup_states[
        (id(backend), id(reviewer.mw.col))
    ] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    )

    answer_time_rows = (
        [
            (
                "RWKV : Answer Time by Button",
                "Again:9.0s Hard:7.0s Good:5.0s Easy:3.0s",
            ),
            ("RWKV : Expected Answer Time", "6.0s (under 3.9s if Good: 30%)"),
        ]
        if answer_time_head
        else []
    )
    assert rows == [
        ("RWKV computed R", "45%"),
        RWKV_BUTTON_PROBABILITY_ROW,
        ("Retrievability source", "RWKV"),
        *answer_time_rows,
        ("RWKV : R After Review", "Again:65% Hard:70% Good:75% Easy:80%"),
        ("RWKV : R After 10min", "Again:66% Hard:71% Good:76% Easy:81%"),
    ]
    labels = {label for label, _ in rows}
    assert not labels & {"RWKV Curve Next S90", "FSRS Next S90"}
    assert any("answer time" in label.lower() for label in labels) == answer_time_head


def test_instant_only_prediction_keeps_fsrs_scheduling_states() -> None:
    """RWKV-Instant with an FSRS fallback on SM98 alone: no interval
    overrides, so the answer buttons keep FSRS's states."""

    class InstantOnlyBackend:
        model_name = "sm98"
        instant_model_name = None

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.45)

    set_reviewer_backend(InstantOnlyBackend())
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated == states


class _RecallProjectionBackend:
    """Resident fake: recall falls with the query's elapsed time and day."""

    def __init__(self) -> None:
        self.generation = 0
        self.calls: list[list[int]] = []
        self.unscored_card_ids: set[int] = set()

    def warm_up(self, *_args: object, **_kwargs: object) -> None:
        raise AssertionError("recall projection must not warm up")

    def state_generation(self) -> int:
        return self.generation

    def predict_retrievability_inputs_from_warm_up(
        self,
        inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    ) -> list[RwkvReviewPrediction | None]:
        self.calls.append(
            [review_input.identity.card_id for _, review_input in inputs_by_index]
        )
        return [
            None
            if review_input.identity.card_id in self.unscored_card_ids
            else RwkvReviewPrediction(
                retrievability=1.0
                / (
                    1.0
                    + (review_input.current_elapsed_seconds or 0) / 86_400
                    + (review_input.day_offset or 0) / 1_000
                    + review_input.identity.card_id / 100
                )
            )
            for _, review_input in inputs_by_index
        ]


_RECALL_PROJECTION_CUTOFF = 1_800_000_000


def _recall_projection_input(
    card_id: int, *, target: float | None = 0.9
) -> RwkvReviewInput:
    return replace(
        _rwkv_review_input(card_id=card_id, note_id=card_id * 10),
        target_retentions=(target, target, target, target),
    )


def _recall_projection_harness(
    monkeypatch: pytest.MonkeyPatch,
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]],
    *,
    now: float = _RECALL_PROJECTION_CUTOFF - 7_200,
    warmed_up: bool = True,
) -> tuple[_RecallProjectionBackend, SimpleNamespace, list[int]]:
    backend = _RecallProjectionBackend()
    col = SimpleNamespace(
        _backend=_RwkvQueueScoreRpc(),
        db=object(),
        sched=SimpleNamespace(
            day_cutoff=_RECALL_PROJECTION_CUTOFF,
            _timing_today=lambda: SimpleNamespace(
                days_elapsed=42,
                next_day_at=_RECALL_PROJECTION_CUTOFF,
            ),
        ),
    )
    mw = SimpleNamespace(col=col)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size=inputs_by_batch_size,
        loaded_rows=0,
        parsed_cards=0,
        cards_with_state=0,
        disabled_config_cards=0,
        eligible_cards=0,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    input_loads: list[int] = []

    def load_inputs(**kwargs: object) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        assert kwargs["include_suspended_review"] is False
        input_loads.append(1)
        return input_build

    monkeypatch.setattr(
        rwkv_scheduler, "_rwkv_review_input_batches_for_search", load_inputs
    )
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)
    set_reviewer_backend(cast(Any, backend))
    if warmed_up:
        rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(col))] = None
    return backend, mw, input_loads


def _off_main_thread(target: Callable[[], object]) -> object:
    outcome: list[object] = []

    def run() -> None:
        try:
            outcome.append(target())
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


def test_rwkv_review_input_shift_moves_clock_and_keeps_missing_fields() -> None:
    review_input = _rwkv_review_input(card_id=1, note_id=10)

    assert rwkv_scheduler._rwkv_review_input_shifted(review_input, 0, 0) is review_input
    shifted = rwkv_scheduler._rwkv_review_input_shifted(review_input, 90_000, 2)
    assert shifted == replace(
        review_input,
        current_elapsed_seconds=604_800 + 90_000,
        current_elapsed_days=9,
        day_offset=44,
    )
    missing = replace(
        review_input,
        current_elapsed_seconds=None,
        current_elapsed_days=None,
        day_offset=None,
    )
    assert rwkv_scheduler._rwkv_review_input_shifted(missing, 3_600, 1) == missing

    cutoff = _RECALL_PROJECTION_CUTOFF
    rollovers = rwkv_scheduler._rwkv_recall_projection_rollovers
    assert rollovers(cutoff - 2, cutoff) == 0
    assert rollovers(cutoff - 1, cutoff) == 0
    assert rollovers(cutoff - 0.1, cutoff) == 0
    assert rollovers(cutoff, cutoff) == 1
    assert rollovers(cutoff + 86_399, cutoff) == 1
    assert rollovers(cutoff + 86_400, cutoff) == 2


@pytest.mark.parametrize(
    "offsets",
    ((), (0,) * 17, (-1,), (True,), (1.5,), (0x1_0000_0000,)),
)
def test_project_rwkv_recall_rejects_invalid_offsets(offsets: tuple[Any, ...]) -> None:
    with pytest.raises(ValueError):
        _off_main_thread(
            lambda: rwkv_scheduler.project_rwkv_recall(
                SimpleNamespace(), offsets_seconds=offsets
            )
        )


def test_project_rwkv_recall_matches_input_scores_on_shifted_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _RECALL_PROJECTION_CUTOFF - 7_200
    inputs = {
        64: [(card_id, _recall_projection_input(card_id)) for card_id in (1, 2, 3)],
        128: [(4, _recall_projection_input(4, target=None))],
    }
    backend, mw, input_loads = _recall_projection_harness(monkeypatch, inputs, now=now)
    backend.unscored_card_ids.add(3)
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE", 2)

    result = cast(
        dict[str, Any],
        _off_main_thread(
            lambda: rwkv_scheduler.project_rwkv_recall(
                mw, offsets_seconds=(0, 3_600, None)
            )
        ),
    )

    assert result["status"] == "ready"
    assert result["taken"] == now
    assert result["offsets_seconds"] == [0, 3_600, 7_200]
    assert input_loads == [1]
    assert all(len(call) <= 2 for call in backend.calls)
    # Offsets 0 and 3600 stay before the rollover; None lands on it.
    shifted_fields = (
        {},
        {"current_elapsed_seconds": 604_800 + 3_600},
        {
            "current_elapsed_seconds": 604_800 + 7_200,
            "current_elapsed_days": 8,
            "day_offset": 43,
        },
    )
    expected_recall: dict[int, list[float | None]] = {1: [], 2: []}
    for fields in shifted_fields:
        scores = dict(
            rwkv_scheduler._rwkv_review_scores_for_inputs(
                [
                    (card_id, replace(review_input, **fields))
                    for card_id, review_input in inputs[64]
                ],
                batch_size=64,
            )
            or []
        )
        for card_id, recall in expected_recall.items():
            recall.append(scores[card_id])
    assert result["cards"] == [
        {
            "card_id": card_id,
            "deck_id": 100,
            "target_retention": 0.9,
            "recall": expected_recall[card_id],
        }
        for card_id in (1, 2)
    ]
    assert result["elapsed_ms"] >= 0


def test_project_rwkv_recall_next_day_reaches_fractional_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _RECALL_PROJECTION_CUTOFF - 7_200.25
    _, mw, _ = _recall_projection_harness(
        monkeypatch, {64: [(1, _recall_projection_input(1))]}, now=now
    )

    result = cast(
        dict[str, Any],
        _off_main_thread(
            lambda: rwkv_scheduler.project_rwkv_recall(mw, offsets_seconds=(None,))
        ),
    )

    assert result["status"] == "ready"
    assert result["offsets_seconds"] == [7_201]
    assert now + result["offsets_seconds"][0] >= _RECALL_PROJECTION_CUTOFF


@pytest.mark.parametrize("pending", (True, False))
def test_project_rwkv_recall_reports_pending_without_warm_up(
    monkeypatch: pytest.MonkeyPatch,
    pending: bool,
) -> None:
    backend, mw, input_loads = _recall_projection_harness(
        monkeypatch,
        {64: [(1, _recall_projection_input(1))]},
        warmed_up=False,
    )
    if pending:
        rwkv_scheduler._reviewer_backend_warmup_pending_generations[
            (id(backend), id(mw.col))
        ] = 0

    result = _off_main_thread(lambda: rwkv_scheduler.project_rwkv_recall(mw))

    assert result == {
        "status": "pending",
        "reason": "warmup_pending" if pending else "state_cold",
    }
    assert input_loads == []
    assert backend.calls == []


def test_project_rwkv_recall_is_unavailable_without_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rwkv_scheduler, "configure_reviewer_backend_from_environment", lambda: False
    )

    assert not rwkv_scheduler.rwkv_recall_projection_available(SimpleNamespace())
    assert _off_main_thread(
        lambda: rwkv_scheduler.project_rwkv_recall(SimpleNamespace())
    ) == {"status": "unavailable", "reason": "backend_unavailable"}


def test_project_rwkv_recall_refuses_the_main_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, mw, input_loads = _recall_projection_harness(
        monkeypatch, {64: [(1, _recall_projection_input(1))]}
    )

    assert rwkv_scheduler.rwkv_recall_projection_available(mw)
    with pytest.raises(RuntimeError):
        rwkv_scheduler.project_rwkv_recall(mw)
    assert input_loads == []
    assert backend.calls == []


def test_project_rwkv_recall_waits_for_busy_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, mw, _ = _recall_projection_harness(
        monkeypatch, {64: [(1, _recall_projection_input(1))]}
    )
    original_scores = rwkv_scheduler._rwkv_review_scores_for_inputs
    waiting = threading.Event()
    wait_flags: list[bool] = []

    def scores(*args: Any, **kwargs: Any) -> list[tuple[int, float]] | None:
        wait_flags.append(kwargs.get("wait_for_access", False))
        if kwargs.get("wait_for_access"):
            waiting.set()
        return original_scores(*args, **kwargs)

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_review_scores_for_inputs", scores)
    release = threading.Event()
    holder = _start_multi_batch_execution_lock_holder(release)
    outcome: list[object] = []
    thread = threading.Thread(
        target=lambda: outcome.append(rwkv_scheduler.project_rwkv_recall(mw))
    )
    thread.start()
    try:
        assert waiting.wait(timeout=5)
        assert backend.calls == []
    finally:
        release.set()
        holder.join(timeout=5)
    thread.join(timeout=5)

    assert not thread.is_alive()
    result = cast(dict[str, Any], outcome[0])
    assert result["status"] == "ready"
    assert [card["card_id"] for card in result["cards"]] == [1]
    assert wait_flags == [False, True]
    assert backend.calls == [[1]]


@pytest.mark.parametrize("interruption", ("stale", "cancelled"))
def test_project_rwkv_recall_stops_on_stale_state_or_cancel(
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    backend, mw, _ = _recall_projection_harness(
        monkeypatch,
        {64: [(card_id, _recall_projection_input(card_id)) for card_id in (1, 2)]},
    )
    monkeypatch.setattr(rwkv_scheduler, "_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE", 1)
    cancel_event = threading.Event()
    original_scores = rwkv_scheduler._rwkv_review_scores_for_inputs

    def scores(*args: Any, **kwargs: Any) -> list[tuple[int, float]] | None:
        result = original_scores(*args, **kwargs)
        if interruption == "stale":
            backend.generation += 1
        else:
            cancel_event.set()
        return result

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_review_scores_for_inputs", scores)

    result = _off_main_thread(
        lambda: rwkv_scheduler.project_rwkv_recall(
            mw, offsets_seconds=(0, 3_600), cancel_event=cancel_event
        )
    )

    assert result == (
        {"status": "stale", "reason": "state_changed"}
        if interruption == "stale"
        else {"status": "cancelled"}
    )
    # A stale token is refused before the next chunk reaches the model.
    assert backend.calls == [[1]]
    assert rwkv_scheduler._rwkv_recall_projection_in_flight == {}


@pytest.mark.parametrize("interruption", ("stale", "cancelled"))
def test_project_rwkv_recall_checks_the_last_batch(
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    backend, mw, _ = _recall_projection_harness(
        monkeypatch, {64: [(1, _recall_projection_input(1))]}
    )
    cancel_event = threading.Event()
    original_scores = rwkv_scheduler._rwkv_review_scores_for_inputs

    def scores(*args: Any, **kwargs: Any) -> list[tuple[int, float]] | None:
        result = original_scores(*args, **kwargs)
        if interruption == "stale":
            backend.generation += 1
        else:
            cancel_event.set()
        return result

    monkeypatch.setattr(rwkv_scheduler, "_rwkv_review_scores_for_inputs", scores)
    result = _off_main_thread(
        lambda: rwkv_scheduler.project_rwkv_recall(mw, cancel_event=cancel_event)
    )

    assert result == (
        {"status": "stale", "reason": "state_changed"}
        if interruption == "stale"
        else {"status": "cancelled"}
    )


def test_project_rwkv_recall_uses_real_collection_on_background_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anki.decks import UpdateDeckConfigs

    col = anki.collection.Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        notetype = col.models.current()
        assert notetype is not None
        note = col.new_note(notetype)
        note.fields[0] = "Synthetic recall projection"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.start_timer()
        col.sched.answerCard(card, 4)
        before = col.get_card(card.id)
        before_state = (
            before.queue,
            before.due,
            before.ivl,
            before.reps,
            before.lapses,
        )

        backend = _RecallProjectionBackend()
        mw = SimpleNamespace(col=col)
        set_reviewer_backend(cast(Any, backend))
        rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(col))] = None
        monkeypatch.setattr("aqt.mw", mw)

        result = cast(
            dict[str, Any],
            _off_main_thread(
                lambda: rwkv_scheduler.project_rwkv_recall(
                    mw, offsets_seconds=(0, 3_600)
                )
            ),
        )

        assert result["status"] == "ready"
        assert result["offsets_seconds"] == [0, 3_600]
        assert len(result["cards"]) == 1
        projected = result["cards"][0]
        assert projected["card_id"] == card.id
        assert projected["deck_id"] == 1
        assert projected["target_retention"] is not None
        assert projected["recall"][1] < projected["recall"][0]
        after = col.get_card(card.id)
        assert (
            after.queue,
            after.due,
            after.ivl,
            after.reps,
            after.lapses,
        ) == before_state
    finally:
        col.close()


def test_project_rwkv_recall_coalesces_identical_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, mw, input_loads = _recall_projection_harness(
        monkeypatch,
        {64: [(card_id, _recall_projection_input(card_id)) for card_id in (1, 2)]},
    )
    original_begin = rwkv_scheduler._begin_rwkv_recall_projection
    original_scores = rwkv_scheduler._rwkv_review_scores_for_inputs
    owner_scoring = threading.Event()
    follower_joined = threading.Event()

    def begin(key: Any) -> Any:
        future, owns = original_begin(key)
        if not owns:
            follower_joined.set()
        return future, owns

    def scores(*args: Any, **kwargs: Any) -> list[tuple[int, float]] | None:
        owner_scoring.set()
        assert follower_joined.wait(timeout=5)
        return original_scores(*args, **kwargs)

    monkeypatch.setattr(rwkv_scheduler, "_begin_rwkv_recall_projection", begin)
    monkeypatch.setattr(rwkv_scheduler, "_rwkv_review_scores_for_inputs", scores)
    outcomes: list[object] = []

    def project() -> None:
        outcomes.append(
            rwkv_scheduler.project_rwkv_recall(mw, offsets_seconds=(0, None))
        )

    owner = threading.Thread(target=project)
    owner.start()
    assert owner_scoring.wait(timeout=5)
    follower = threading.Thread(target=project)
    follower.start()
    owner.join(timeout=5)
    follower.join(timeout=5)

    assert not owner.is_alive() and not follower.is_alive()
    first, second = cast(list[dict[str, Any]], outcomes)
    assert first["status"] == "ready"
    assert second == first
    assert second["cards"] is not first["cards"]
    assert input_loads == [1]
    assert backend.calls == [[1, 2], [1, 2]]
    assert rwkv_scheduler._rwkv_recall_projection_in_flight == {}


class TestReviewQueueScoresForSessionPreview:
    def _setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        current_deck_id: int | None,
        cached_scores: dict[int, float] | None = None,
        prepare_error: Exception | None = None,
    ) -> tuple[list[tuple[str, object]], SimpleNamespace]:
        events: list[tuple[str, object]] = []
        mw = SimpleNamespace(col=object())
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_resident_state_ready", lambda mw: True
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "_try_reviewer_backend_prediction_access",
            lambda **kwargs: nullcontext(object()),
        )

        def fake_prepare(reviewer, deck_id, config, **kwargs):
            assert kwargs["exact_order"] and kwargs["wait_for_backend"]
            events.append(("prepare", deck_id))
            if prepare_error is not None:
                raise prepare_error
            return True

        def fake_set(
            reviewer: object,
            deck_id: int,
            scores: list[tuple[int, float]],
            **kwargs: Any,
        ) -> bool:
            events.append(("set", (deck_id, scores, kwargs)))
            return True

        monkeypatch.setattr(
            rwkv_scheduler, "_current_deck_id", lambda reviewer: current_deck_id
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "_deck_config_for_deck_id",
            lambda reviewer, deck_id: {"id": deck_id},
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_prepare_rwkv_queue_order_work_for_deck", fake_prepare
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "score_reviewer_queue_order_async_work",
            lambda work, **kwargs: work,
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "install_reviewer_queue_order_async_result",
            lambda reviewer, result, **kwargs: bool(result),
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "_rwkv_review_queue_score_map_for_deck",
            lambda reviewer, deck_id: (
                cached_scores if deck_id == current_deck_id else None
            ),
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "_rwkv_review_queue_target_map_for_deck",
            lambda reviewer, deck_id: {1: 0.9},
        )
        monkeypatch.setattr(rwkv_scheduler, "_set_rwkv_review_queue_scores", fake_set)
        return events, mw

    def test_skips_preparation_without_instant_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=1)

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=False
        ):
            pass

        assert events == []

    def test_cold_previews_return_promptly_and_share_one_listener(
        self, monkeypatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=2)
        callbacks = []
        state = {"ready": False}
        mw.taskman = SimpleNamespace(run_on_main=lambda callback: callback())
        mw.rwkv_preview_state_finished = SimpleNamespace(
            emit=lambda: events.append(("ready", 2))
        )
        monkeypatch.setattr(
            rwkv_scheduler, "_rwkv_resident_state_ready", lambda mw: state["ready"]
        )
        monkeypatch.setattr(
            rwkv_scheduler,
            "build_rwkv_state_cache_with_progress",
            lambda mw, *, on_done, recovery_reason: callbacks.append(on_done),
        )
        for _ in range(2):
            with rwkv_scheduler.review_queue_scores_for_session_preview(
                mw, 2, instant_order=True
            ) as ready:
                assert not ready
        assert not events
        assert len(callbacks) == 1
        state["ready"] = True
        callbacks[0](True)
        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ) as ready:
            assert ready
        assert events == [("ready", 2), ("prepare", 2)]

    def test_same_deck_prepares_without_restore(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=2, cached_scores={1: 0.5})

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            assert events == [("prepare", 2)]

        assert events == [("prepare", 2)]

    def test_other_deck_restores_current_deck_scores(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(
            monkeypatch, current_deck_id=1, cached_scores={3: 0.7, 1: 0.5}
        )

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            assert events == [("prepare", 2)]

        assert events[1] == (
            "set",
            (
                1,
                [(1, 0.5), (3, 0.7)],
                {
                    "target_retentions_by_card_id": {1: 0.9},
                    "fresh_for_backend_state": False,
                },
            ),
        )
        assert len(events) == 2

    def test_other_deck_without_cached_scores_leaves_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=1, cached_scores=None)

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            pass

        assert events == [("prepare", 2)]

    def test_preparation_error_does_not_publish_preview(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(
            monkeypatch, current_deck_id=2, prepare_error=RuntimeError("boom")
        )
        with (
            pytest.raises(RuntimeError, match="boom"),
            rwkv_scheduler.review_queue_scores_for_session_preview(
                mw, 2, instant_order=True
            ),
        ):
            pytest.fail("unscored preview")
