# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Process-wide scheduler state and the locks protecting it."""

from __future__ import annotations

import threading
from collections import OrderedDict
from concurrent.futures import Future

from aqt.rwkv.contracts import (
    RwkvMemorisedHistoryJob,
    RwkvReviewQueueCollectionKey,
    RwkvReviewQueueScoreConfigKey,
    RwkvScorePrewarmKey,
    RwkvStatsPreparationStatus,
    RwkvStatsPrepareKey,
    RwkvStatsResultMemoKey,
    RwkvWorkloadJob,
    RwkvWorkloadProgress,
    _RwkvCollectionMutationRollbackEntry,
    _RwkvStatsMemoEntry,
    _RwkvWorkloadForecastJob,
)
from aqt.rwkv_forecast import _RwkvForecastReplayPredictions
from aqt.rwkv_types import RwkvResidentStateIdentity, RwkvReviewerBackend

_reviewer_backend_state_lock = threading.RLock()
_reviewer_backend_execution_lock = threading.RLock()
_reviewer_backend_prediction_local = threading.local()

_reviewer_backend: RwkvReviewerBackend | None = None
_reviewer_backend_assignment_generation = 0

_reviewer_backend_warmup_states: dict[
    tuple[int, int],
    RwkvResidentStateIdentity | None,
] = {}
_reviewer_backend_warmup_generations: dict[tuple[int, int], int] = {}
_reviewer_backend_revalidation_candidates: dict[
    tuple[int, int], tuple[int, RwkvResidentStateIdentity]
] = {}
_reviewer_backend_prepared_learning_restarts: dict[tuple[int, int], dict[int, int]] = {}
_reviewer_backend_warmup_pending_generations: dict[tuple[int, int], int] = {}

# Keys whose resident state a temporary operation (forecast, simulation,
# calibration) has taken out. Each operation removes its own key when it ends,
# so runtime resets leave this set alone.
_reviewer_backend_temporary_operation_keys: set[tuple[int, int]] = set()
_reviewer_backend_cold_fallback_generations: dict[tuple[int, int], int] = {}

_rwkv_memorised_history_identity_cache: dict[
    tuple[int, int],
    tuple[int, RwkvResidentStateIdentity],
] = {}
_resolved_preset_id_cache: dict[tuple[int, str | None], dict[int, str]] = {}

_rwkv_review_queue_score_maps: dict[int, dict[int, float]] = {}
_rwkv_review_queue_target_maps: dict[int, dict[int, float]] = {}
_rwkv_review_queue_score_generations: dict[int, int] = {}
_rwkv_review_queue_score_config_keys: dict[int, RwkvReviewQueueScoreConfigKey] = {}
_rwkv_review_queue_collection_key: RwkvReviewQueueCollectionKey | None = None
_dynamic_desired_retention_generation = 0
_rwkv_study_queue_generation = 0

_rwkv_stats_prepare_lock = threading.Lock()
_rwkv_stats_prepare_in_flight: dict[
    RwkvStatsPrepareKey,
    Future[RwkvStatsPreparationStatus],
] = {}

# Leaf lock: nothing else is acquired while it is held.
_rwkv_stats_result_memo_lock = threading.Lock()
_rwkv_stats_result_memo: OrderedDict[
    RwkvStatsResultMemoKey,
    _RwkvStatsMemoEntry,
] = OrderedDict()

_rwkv_score_prewarm_lock = threading.Lock()
_rwkv_score_prewarm_in_flight: set[RwkvScorePrewarmKey] = set()
_rwkv_startup_prompt_shown = False

_rwkv_model_cache_lock = threading.Lock()
_rwkv_model_cache_signature: tuple[str, str, int, int, int, int, int] | None = None
_rwkv_model_cache_value: dict[str, object] | None = None

_rwkv_collection_mutation_undo_entries: list[_RwkvCollectionMutationRollbackEntry] = []
_rwkv_collection_mutation_redo_entries: list[_RwkvCollectionMutationRollbackEntry] = []

_rwkv_workload_progress_lock = threading.Lock()
_rwkv_workload_progress = RwkvWorkloadProgress(current=0, total=0)
_rwkv_workload_job_lock = threading.Lock()
_rwkv_workload_job: RwkvWorkloadJob | None = None

_rwkv_memorised_history_job_lock = threading.Lock()
_rwkv_memorised_history_job: RwkvMemorisedHistoryJob | None = None

_rwkv_heavy_replay_condition = threading.Condition()
_rwkv_active_heavy_replays = 0


def _clear_rwkv_stats_result_memo() -> None:
    with _rwkv_stats_result_memo_lock:
        _rwkv_stats_result_memo.clear()


# Replay predictions that calibration can use, by review. They depend only on the
# history, the model and the profile (not the search or horizon), so a later
# forecast skips the whole-history replay. Two entries cover a profile switch.
_RWKV_FORECAST_REPLAY_CACHE_SIZE = 2
_rwkv_forecast_replay_cache: OrderedDict[
    tuple[object, ...], _RwkvForecastReplayPredictions
] = OrderedDict()
_rwkv_forecast_replay_cache_lock = threading.Lock()


def _clear_rwkv_forecast_replay_cache() -> None:
    with _rwkv_forecast_replay_cache_lock:
        _rwkv_forecast_replay_cache.clear()


_rwkv_workload_forecast_jobs_lock = threading.Lock()
_rwkv_workload_forecast_jobs: dict[int, _RwkvWorkloadForecastJob] = {}
_rwkv_workload_forecast_next_job_id = 1
