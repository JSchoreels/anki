# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Iterator

import pytest

import anki.collection  # noqa: F401 - Initialize before the cards/decks import cycle.
from aqt.rwkv import input_rows, runtime_state, workload
from aqt.rwkv_scheduler import set_reviewer_backend


@pytest.fixture(autouse=True)
def reset_rwkv_reviewer_backend() -> Iterator[None]:
    previous = set_reviewer_backend(None)
    previous_backend_assignment_generation = (
        runtime_state._reviewer_backend_assignment_generation
    )
    previous_warmup_states = dict(runtime_state._reviewer_backend_warmup_states)
    previous_warmup_generations = dict(
        runtime_state._reviewer_backend_warmup_generations
    )
    previous_revalidation_candidates = dict(
        runtime_state._reviewer_backend_revalidation_candidates
    )
    previous_prepared_restarts = dict(
        runtime_state._reviewer_backend_prepared_learning_restarts
    )
    previous_pending_generations = dict(
        runtime_state._reviewer_backend_warmup_pending_generations
    )
    previous_cold_fallback_generations = dict(
        runtime_state._reviewer_backend_cold_fallback_generations
    )
    previous_memorised_identity_cache = dict(
        runtime_state._rwkv_memorised_history_identity_cache
    )
    previous_preset_cache = dict(runtime_state._resolved_preset_id_cache)
    previous_queue_score_maps = dict(runtime_state._rwkv_review_queue_score_maps)
    previous_queue_target_maps = dict(runtime_state._rwkv_review_queue_target_maps)
    previous_queue_score_generations = dict(
        runtime_state._rwkv_review_queue_score_generations
    )
    previous_queue_score_config_keys = dict(
        runtime_state._rwkv_review_queue_score_config_keys
    )
    previous_queue_collection_key = runtime_state._rwkv_review_queue_collection_key
    previous_dynamic_dr_generation = runtime_state._dynamic_desired_retention_generation
    previous_study_queue_generation = runtime_state._rwkv_study_queue_generation
    previous_input_batch_cache = input_rows._rwkv_review_input_batch_module_cache.copy()
    previous_stats_prepare = dict(runtime_state._rwkv_stats_prepare_in_flight)
    previous_score_prewarm = set(runtime_state._rwkv_score_prewarm_in_flight)
    previous_workload_job = runtime_state._rwkv_workload_job
    previous_memorised_job = runtime_state._rwkv_memorised_history_job
    previous_startup_prompt_shown = runtime_state._rwkv_startup_prompt_shown
    previous_model_cache_signature = runtime_state._rwkv_model_cache_signature
    previous_model_cache_value = runtime_state._rwkv_model_cache_value
    runtime_state._reviewer_backend_warmup_states.clear()
    runtime_state._reviewer_backend_revalidation_candidates.clear()
    runtime_state._reviewer_backend_assignment_generation = 0
    runtime_state._reviewer_backend_warmup_generations.clear()
    runtime_state._reviewer_backend_warmup_pending_generations.clear()
    runtime_state._reviewer_backend_temporary_operation_keys.clear()
    runtime_state._reviewer_backend_cold_fallback_generations.clear()
    runtime_state._rwkv_memorised_history_identity_cache.clear()
    runtime_state._resolved_preset_id_cache.clear()
    runtime_state._rwkv_review_queue_score_maps.clear()
    runtime_state._rwkv_review_queue_target_maps.clear()
    runtime_state._rwkv_review_queue_score_generations.clear()
    runtime_state._rwkv_review_queue_score_config_keys.clear()
    runtime_state._rwkv_review_queue_collection_key = None
    runtime_state._dynamic_desired_retention_generation = 0
    runtime_state._rwkv_study_queue_generation = 0
    input_rows._rwkv_review_input_batch_module_cache.clear()
    runtime_state._rwkv_stats_prepare_in_flight.clear()
    runtime_state._rwkv_score_prewarm_in_flight.clear()
    runtime_state._rwkv_startup_prompt_shown = False
    runtime_state._rwkv_model_cache_signature = None
    runtime_state._rwkv_model_cache_value = None
    workload.cancel_rwkv_workload()
    runtime_state._rwkv_workload_job = None
    runtime_state._rwkv_memorised_history_job = None
    try:
        yield
    finally:
        workload.cancel_rwkv_workload()
        runtime_state._rwkv_workload_job = previous_workload_job
        runtime_state._rwkv_memorised_history_job = previous_memorised_job
        runtime_state._rwkv_model_cache_signature = previous_model_cache_signature
        runtime_state._rwkv_model_cache_value = previous_model_cache_value
        set_reviewer_backend(previous)
        runtime_state._reviewer_backend_assignment_generation = (
            previous_backend_assignment_generation
        )
        runtime_state._reviewer_backend_warmup_states.clear()
        runtime_state._reviewer_backend_warmup_states.update(previous_warmup_states)
        runtime_state._reviewer_backend_revalidation_candidates.clear()
        runtime_state._reviewer_backend_revalidation_candidates.update(
            previous_revalidation_candidates
        )
        runtime_state._reviewer_backend_prepared_learning_restarts.clear()
        runtime_state._reviewer_backend_prepared_learning_restarts.update(
            previous_prepared_restarts
        )
        runtime_state._reviewer_backend_warmup_generations.clear()
        runtime_state._reviewer_backend_warmup_generations.update(
            previous_warmup_generations
        )
        runtime_state._reviewer_backend_warmup_pending_generations.clear()
        runtime_state._reviewer_backend_warmup_pending_generations.update(
            previous_pending_generations
        )
        runtime_state._reviewer_backend_cold_fallback_generations.clear()
        runtime_state._reviewer_backend_cold_fallback_generations.update(
            previous_cold_fallback_generations
        )
        runtime_state._rwkv_memorised_history_identity_cache.clear()
        runtime_state._rwkv_memorised_history_identity_cache.update(
            previous_memorised_identity_cache
        )
        runtime_state._resolved_preset_id_cache.clear()
        runtime_state._resolved_preset_id_cache.update(previous_preset_cache)
        runtime_state._rwkv_review_queue_score_maps.clear()
        runtime_state._rwkv_review_queue_score_maps.update(previous_queue_score_maps)
        runtime_state._rwkv_review_queue_target_maps.clear()
        runtime_state._rwkv_review_queue_target_maps.update(previous_queue_target_maps)
        runtime_state._rwkv_review_queue_score_generations.clear()
        runtime_state._rwkv_review_queue_score_generations.update(
            previous_queue_score_generations
        )
        runtime_state._rwkv_review_queue_score_config_keys.clear()
        runtime_state._rwkv_review_queue_score_config_keys.update(
            previous_queue_score_config_keys
        )
        runtime_state._rwkv_review_queue_collection_key = previous_queue_collection_key
        runtime_state._dynamic_desired_retention_generation = (
            previous_dynamic_dr_generation
        )
        runtime_state._rwkv_study_queue_generation = previous_study_queue_generation
        input_rows._rwkv_review_input_batch_module_cache.clear()
        input_rows._rwkv_review_input_batch_module_cache.update(
            previous_input_batch_cache
        )
        runtime_state._rwkv_stats_prepare_in_flight.clear()
        runtime_state._rwkv_stats_prepare_in_flight.update(previous_stats_prepare)
        runtime_state._rwkv_score_prewarm_in_flight.clear()
        runtime_state._rwkv_score_prewarm_in_flight.update(previous_score_prewarm)
        runtime_state._rwkv_startup_prompt_shown = previous_startup_prompt_shown
