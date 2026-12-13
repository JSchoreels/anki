# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import bisect
import enum
import gzip
import hashlib
import importlib
import inspect
import json
import logging
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import zlib
from array import array
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, NoReturn, TypedDict, TypeVar, cast

from typing_extensions import NotRequired

from anki import collection_pb2, deck_config_pb2, scheduler_pb2
from anki.consts import (
    CARD_TYPE_LRN,
    CARD_TYPE_NEW,
    CARD_TYPE_RELEARNING,
    CARD_TYPE_REV,
    QUEUE_TYPE_DAY_LEARN_RELEARN,
    QUEUE_TYPE_LRN,
    QUEUE_TYPE_NEW,
    QUEUE_TYPE_REV,
    QUEUE_TYPE_SUSPENDED,
)
from anki.decks import DeckTreeNode, FilteredDeckConfig
from anki.scheduler.v3 import SchedulingState, SchedulingStates
from anki.utils import ids2str
from aqt import rwkv_trace
from aqt.qt import QMessageBox, QTimer, QWidget
from aqt.rwkv_answer_time import (
    ANSWER_TIME_FEATURES,
    RwkvAnswerTimePrediction,
    answer_time_card_info_rows,
    answer_time_recall_curve,
)

# Keep the original scheduler imports available to add-ons and benchmark scripts.
from aqt.rwkv_backend import (  # noqa: F401
    _RWKV_REVIEW_PREDICTION_CACHE_LIMIT,
    _RWKV_REVIEW_UNDO_LIMIT,
    RwkvBackendState,
    _append_bounded,
    _cacheable_state_bytes,
    _cacheable_state_map,
    _callable_accepts_keyword,
    _callable_parameters,
    _entity_state,
    _prediction_request_state_digest,
    _report_rwkv_warmup_progress,
    _restore_runtime_state,
    _restore_runtime_warm_up_snapshot,
    _restore_runtime_warm_up_state,
    _rollback_entry_frames,
    _rollback_frame_index,
    _runtime_state,
    _rwkv_warmup_progress_interval,
    _set_entity_state,
    _trace_resident_state_invalidated,
)
from aqt.rwkv_cache_codec import (  # noqa: F401
    _RWKV_STATE_CACHE_DELTAS_MAGIC,
    _RWKV_STATE_CACHE_SNAPSHOT_MAGIC,
    _decode_int_map,
    _decode_int_map_binary,
    _decode_optional_bytes,
    _decode_rwkv_cache_snapshot,
    _decode_rwkv_delta_record,
    _decode_rwkv_state_cache_snapshot_file,
    _decode_state_map,
    _encode_bytes,
    _encode_int_map_binary,
    _encode_rwkv_cache_snapshot,
    _encode_rwkv_delta_record,
    _encode_rwkv_state_cache_history_maps,
    _encode_rwkv_state_cache_snapshot_file,
    _encode_state_map,
    _float_value,
    _int_value,
    _mmap_rwkv_state_cache_file,
    _read_bytes,
    _read_cache_snapshot_binary,
    _read_int_map_binary,
    _read_json,
    _read_optional_bytes,
    _read_optional_i64,
    _read_optional_string,
    _read_review_input,
    _read_rwkv_state_cache_snapshot_file,
    _read_state_map,
    _rwkv_empty_deltas_log,
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
    _RwkvBinaryOutput,
    _RwkvBinaryReader,
    _RwkvBinaryStream,
    _skip_cache_snapshot_binary,
    _skip_int_map_binary,
    _skip_optional_bytes,
    _skip_state_map,
    _validate_rwkv_state_cache_snapshot_file,
    _write_bytes,
    _write_cache_snapshot_binary,
    _write_i64,
    _write_int_map,
    _write_json,
    _write_optional_bytes,
    _write_optional_i64,
    _write_optional_string,
    _write_raw,
    _write_review_input,
    _write_rwkv_delta_record_frame,
    _write_rwkv_state_cache_snapshot_file,
    _write_state_map,
    _write_u8,
    _write_u32,
)
from aqt.rwkv_forecast import (  # noqa: F401
    _RWKV_FORECAST_BAND_KEYS,
    _RWKV_FORECAST_DURATION_PRIOR,
    _RWKV_FORECAST_METRICS,
    _RWKV_FORECAST_POOL_MIN_ANSWERS,
    _RWKV_FORECAST_POOL_MIN_DAYS,
    _RWKV_FORECAST_SCHEDULER_NAMES,
    _RWKV_FORECAST_SHARE_PRIOR,
    _RWKV_FORECAST_STRATIFIED_PATHS,
    _RWKV_FORECAST_TIMING_DAYS,
    RWKV_FORECAST_SCHEDULER_FSRS,
    RWKV_FORECAST_SCHEDULER_RWKV,
    RWKV_FORECAST_SCHEDULER_SM2,
    _rwkv_forecast_bias_sd,
    _rwkv_forecast_col_config,
    _rwkv_forecast_due_day,
    _rwkv_forecast_group,
    _rwkv_forecast_history_calibration,
    _rwkv_forecast_result,
    _rwkv_forecast_retention_valid,
    _rwkv_forecast_review_time_model,
    _rwkv_instant_forecast_rebase_cards,
    _rwkv_instant_forecast_scope,
    _rwkv_partial_forecast_result,
    _RwkvForecastCalibration,
    _RwkvForecastPartial,
    _RwkvForecastReplayPredictions,
    _RwkvForecastReplaySource,
    _RwkvForecastReviewTimeModel,
    _RwkvInstantForecastHistory,
    _RwkvInstantForecastScope,
    forecast_history_from_reviews,
)
from aqt.rwkv_history_rows import (
    _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS,
    RwkvHistoricalPresetRule,
    _benchmark_retained_historical_review_rows,
    _benchmark_retained_historical_review_starts,
    _benchmark_retained_historical_review_state,
    _historical_preset_id_for_review,
    _historical_review_day_offset,
    _historical_review_queue,
    _historical_review_state,
    _historical_review_state_kinds,
    _historical_rwkv_recovery_cutoff,
    _historical_rwkv_review_card_ids,
    review_input_from_row,
)
from aqt.rwkv_model import RwkvRuntimeModels
from aqt.rwkv_recall import (  # noqa: F401
    _clamped_interval,
    _has_interval_overrides,
    _interpolated_elapsed_days,
    _recall_curve_is_monotonic,
    _valid_probability,
    _validate_recall_points,
    _validated_interval,
    _validated_unrounded_interval,
    _whole_days,
    interval_from_recall_curve,
    unrounded_interval_from_recall_curve,
)
from aqt.rwkv_simulation import (  # noqa: F401
    _RWKV_SIMULATOR_BUCKET_COUNT,
    _RWKV_SIMULATOR_DEFAULT_GRADE_SECONDS,
    _RWKV_SIMULATOR_MAX_TAKEN_MILLIS,
    _RWKV_SIMULATOR_PRIOR_WEIGHT,
    _apply_rwkv_review_time_model,
    _apply_rwkv_workload_output,
    _fallback_rwkv_grade_probabilities,
    _replace_repeated,
    _rwkv_input_elapsed_days,
    _rwkv_memorized_from_predictions,
    _rwkv_relative_overdueness,
    _rwkv_s90_weight,
    _rwkv_simulation_answer_input,
    _rwkv_simulation_card,
    _rwkv_simulation_grade,
    _rwkv_simulation_input,
    _rwkv_simulation_query_input,
    _rwkv_simulation_query_input_for_card,
    _rwkv_simulation_review_sort_key,
    _rwkv_simulation_unit_hash,
    _rwkv_simulator_bucket,
    _rwkv_simulator_grade_weights,
    _rwkv_simulator_review_time_coeffs,
    _rwkv_simulator_review_time_fields,
    _rwkv_simulator_review_time_for_bucket,
    _rwkv_simulator_success_grade_probabilities,
    _rwkv_simulator_ui_bucket,
    _RwkvSimulationCard,
    _RwkvSimulationPoint,
    _RwkvSimulatorReviewModel,
    _RwkvSimulatorReviewTimeFields,
    _RwkvWorkloadScheduling,
    _scale_rwkv_workload_response,
    _valid_retrievability_or_default,
    review_model_from_rows,
)
from aqt.rwkv_types import (  # noqa: F401
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    _RWKV_STATE_CACHE_HISTORY_HASH_DOMAIN,
    RwkvBackendCacheSnapshot,
    RwkvButtonProbabilities,
    RwkvCachedReviewPredictions,
    RwkvForecastCardInput,
    RwkvHistoricalReviewInputs,
    RwkvIntervalOverride,
    RwkvRecallPoint,
    RwkvResidentStateIdentity,
    RwkvReviewCandidate,
    RwkvReviewerBackend,
    RwkvReviewerDiagnostics,
    RwkvReviewerPrediction,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewPredictionRequestByIndex,
    RwkvReviewRollbackBatch,
    RwkvReviewRollbackEntry,
    RwkvReviewRollbackFrame,
    RwkvReviewRuntime,
    RwkvReviewState,
    RwkvReviewTransition,
    RwkvStashedCacheSnapshot,
    RwkvStateCacheProgressCallback,
    RwkvStateCacheSnapshotCallback,
    RwkvWarmUpProgress,
    RwkvWarmUpProgressCallback,
    RwkvWorkloadOutput,
    RwkvWorkloadProgressCallback,
    _rwkv_state_update_input,
)

logger = logging.getLogger(__name__)


def debug_caller_chain(frames: Sequence[traceback.FrameSummary]) -> str:
    """Format frames as `parentdir/file.py:line:func`, most recent first.

    Meant for DEBUG logs that need to name who triggered expensive work
    (often an add-on under `addons21/<id>/`). Pass
    `traceback.extract_stack(limit=N)[:-1]` to skip the logging frame.
    """

    return " <- ".join(
        f"{os.path.basename(os.path.dirname(frame.filename))}/"
        f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}"
        for frame in reversed(frames)
    )


_T = TypeVar("_T")


def _release_rwkv_free_memory() -> None:
    from anki import _rsbridge

    release = getattr(_rsbridge, "rwkv_release_free_memory", None)
    if not callable(release):
        return

    def run() -> None:
        try:
            release()
        except Exception:
            logger.debug("failed to release RWKV free memory", exc_info=True)

    try:
        threading.Thread(target=run, name="rwkv-memory-release", daemon=True).start()
    except Exception:
        logger.debug("failed to start RWKV memory release", exc_info=True)


class RwkvStatsPreparationStatus(enum.Enum):
    READY = "ready"
    PENDING = "pending"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    COLD = "cold"  # No usable state; preparing it requires a full historical replay.


class FilteredDeckRwkvNeed(enum.Enum):
    NONE = "none"
    ORDER = "order"
    SEARCH = "search"


class RwkvFirstReviewElapsedSource(enum.Enum):
    DECK_CONFIG = "deck_config"
    MISSING = "missing"
    CARD_CREATION = "card_creation"


class _RwkvCollectionConfigState(NamedTuple):
    review_enabled: bool
    dynamic_preset_replay_enabled: bool
    # Some preset uses RWKV-Curve intervals / RWKV-Instant queue selection.
    curve_enabled: bool = False
    instant_enabled: bool = False


class _RwkvStateCacheCheckpointEntry(TypedDict):
    lastReviewId: int
    reviewCount: int
    historyHash: str
    segmentId: NotRequired[int]


class _RwkvHistoryPrefixIdentity(NamedTuple):
    last_review_id: int
    review_count: int
    history_hash: str


class _RwkvHistoricalReviewFingerprint(NamedTuple):
    identity: _RwkvHistoryPrefixIdentity
    active_ignored_review_ids: tuple[int, ...]
    queried_review_count: int
    history_is_valid: bool
    history_prefix_is_valid: bool = False


_REVIEWER_PREDICTION_ATTR = "_rwkv_review_prediction"
_REVIEWER_PENDING_ANSWER_STATE_ATTR = "_rwkv_pending_answer_state"
_REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR = "_rwkv_answer_preset_override"
_REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR = "_rwkv_synthetic_answer_states"
_REVIEW_ORDER_RETRIEVABILITY_ASCENDING = (
    deck_config_pb2.DeckConfig.Config.REVIEW_CARD_ORDER_RETRIEVABILITY_ASCENDING
)
_REVIEW_ORDER_RETRIEVABILITY_DESCENDING = (
    deck_config_pb2.DeckConfig.Config.REVIEW_CARD_ORDER_RETRIEVABILITY_DESCENDING
)
_REVIEW_ORDER_RELATIVE_OVERDUENESS = (
    deck_config_pb2.DeckConfig.Config.REVIEW_CARD_ORDER_RELATIVE_OVERDUENESS
)
_NEW_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY = getattr(
    deck_config_pb2.DeckConfig.Config,
    "NEW_CARD_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY",
    6,
)
_NEW_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY = getattr(
    deck_config_pb2.DeckConfig.Config,
    "NEW_CARD_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY",
    7,
)
_DEFAULT_RWKV_REVIEW_BATCH_SIZE = 512
_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE = 128
_DEFAULT_RWKV_REVIEW_REFRESH_INTERVAL = 1
_DEFAULT_RWKV_REVIEW_MIN_INTERVENING_REVIEWS = 5
_MIN_RWKV_REVIEW_BATCH_SIZE = 64
_MAX_RWKV_REVIEW_BATCH_SIZE = 8192
_AUTO_RWKV_RETRIEVABILITY_BATCH_SIZE = 2048
_RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS = 0.1
# A background queue refresh waits this long for Card Info or the answer
# buttons to release the backend, rather than discarding its scores.
_RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS = 0.25
_MIN_RWKV_REVIEW_REFRESH_INTERVAL = 1
_MAX_RWKV_REVIEW_REFRESH_INTERVAL = 10_000

_RWKV_REVIEW_INPUT_BATCH_CACHE_ATTR = "_rwkv_review_input_batch_cache"
# The deck browser count refresh scans every top-level deck in the same order;
# an LRU smaller than that scan evicts each entry just before it is needed, so
# keep room for the scopes plus the reviewer's deck. Entries are per deck, so
# memory follows the review cards in those decks, not this limit.
_RWKV_REVIEW_INPUT_BATCH_CACHE_LIMIT = 16
_RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT = 32_768
# Retained for existing imports. Calibration queries now live in Rust.
_FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE = "search_stats_fsrs_review_retrievability"
_RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE = "search_stats_rwkv_review_retrievability"

_RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS = 120.0
# Stats scoring and publication wait this long for a busy backend before
# answering PENDING, so a short queue/answer claim does not cost a 2 s retry.
_RWKV_STATS_BACKEND_WAIT_SECS = 0.5
# One stats open scores the same search more than once (core graphs, add-ons);
# READY results stay reusable this long while every key generation is unchanged.
_RWKV_STATS_RESULT_MEMO_TTL_SECS = 30.0
_RWKV_STATS_RESULT_MEMO_LIMIT = 2
_RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS = 0.05
_RWKV_INSTANT_R_SEARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])prop:rwkv:r(?=[<>=!])",
    re.IGNORECASE,
)
_RWKV_CURVE_R_SEARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])prop:rwkv-curve:r(?=[<>=!])",
    re.IGNORECASE,
)
_RWKV_INSTANT_DUE_SEARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_:-])-?is:rwkv:due(?![A-Za-z0-9_:-])",
    re.IGNORECASE,
)
_RWKV_CURVE_DUE_SEARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_:-])-?is:rwkv-curve:due(?![A-Za-z0-9_:-])",
    re.IGNORECASE,
)
# Plain `is:due`, which follows RWKV-Instant for cards whose preset uses it.
_SMART_DUE_SEARCH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_:-])-?is:due(?![A-Za-z0-9_:-])",
    re.IGNORECASE,
)
# Mirrors rslib's RWKV_FILTERED_BUILD_SNAPSHOT_KEY: scores published under it
# serve the next filtered deck build only.
RWKV_FILTERED_BUILD_SNAPSHOT_KEY = "rwkv:filtered-deck-build"
_FILTERED_DECK_RETRIEVABILITY_ORDERS = frozenset(
    (
        FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
        FilteredDeckConfig.SearchTerm.RETRIEVABILITY_DESCENDING,
    )
)
_RWKV_WORKLOAD_MIN_DR = 30
_RWKV_WORKLOAD_MAX_DR = 99


_RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT = "final_fit"
_RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD = "test_fold"
_RWKV_RETRIEVABILITY_SAMPLE_ROLE_POST_OPTIMIZATION = "post_optimization"
_RWKV_CALIBRATION_METRIC_EPSILON = 1e-6
_RWKV_CALIBRATION_TRAIN_FRACTION = 0.70
_RWKV_CALIBRATION_RECOMPUTE_SOURCE = "rwkv_calibration_recompute"
# State-cache lineage a complete set of calibration predictions was made on.
_RWKV_CALIBRATION_EPOCH_FILE = "calibration-epoch-v1.json"
_RWKV_CALIBRATION_EPOCH_KEYS = (
    "collection",
    "model",
    "replayKey",
    "presetReplaySemantics",
    "dynamicPresetReplay",
    "storeGeneration",
    "snapshotSegmentId",
    "snapshotHistoryHash",
)
_EMBEDDED_RWKV_MODEL_FILENAME = "weights.f32.bin"
_RWKV_MODEL_KEY_HASH_CHUNK_SIZE = 1024 * 1024
# 14: the compact card / note state (compact_cards_int8) became the default.
# 15: the low-rank card / note state (compact_lowrank_int8) became the default.
# 16: the default low-rank state (compact_lowrank) stores int6 factors for Big
#     and Small (precision byte 0x26), int8 factors for Tiny.
_RWKV_STATE_CACHE_VERSION = 16
_RWKV_STATE_CACHE_LEGACY_JSON_VERSION = 2
_RWKV_PRESET_REPLAY_SEMANTICS_VERSION = 7
_RWKV_STATE_CACHE_DIR = "rwkv-state-cache"
_RWKV_STATE_CACHE_DATA_FILE = "state-v1.json.gz"
_RWKV_STATE_CACHE_LEGACY_DATA_FILES = (
    "state-v1.json",
    _RWKV_STATE_CACHE_DATA_FILE,
)
_RWKV_STATE_CACHE_SNAPSHOT_FILE = "snapshot-v1.bin"
_RWKV_STATE_CACHE_STORE_FILE = "state-v12.sqlite3"
_RWKV_STATE_CACHE_STORE_TEMP_FILE = ".state-v12-building.sqlite3"
_RWKV_STATE_CACHE_STORE_COMPACT_FILE = ".state-v12-compacting.sqlite3"
_RWKV_STATE_CACHE_COMPACT_MIN_FREE_BYTES = 64 * 1024 * 1024
_RWKV_STATE_CACHE_STORE_KIND = "delta-sqlite-v1"
_RWKV_STATE_CACHE_STORE_SCHEMA_VERSION = 5
_RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS = (0.1, 0.25, 0.5, 1.0)
_RWKV_STATE_CACHE_DELTAS_FILE = "deltas-v1.log"
_RWKV_STATE_CACHE_META_FILE = "state-v1.meta.json"
_RWKV_STATE_CACHE_CHECKPOINT_PREFIX = "checkpoint-v1-"
_RWKV_STATE_CACHE_CHECKPOINT_SUFFIX = ".bin"


_RWKV_STATE_CACHE_DELTA_WRITE_BUFFER_SIZE = 1024 * 1024
# Replay costs ~70 µs/review at every startup; recovery rewrites segments and empties the log.
_RWKV_STATE_CACHE_DELTA_FOLD_REVIEW_COUNT = 10_000

_RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY = "ignoredReviewIds"
_RWKV_STATE_CACHE_COLLECTION_MOD_KEY = "collectionMod"


_FSRS_PRESET_OVERLAY_CONFIG_KEY = "fsrsPresetOverlay"
_RWKV_DEFAULT_TARGET_RETENTION = 0.9
_RWKV_RATING_FIELDS = ("again", "hard", "good", "easy")
_RWKV_AFTER_REVIEW_HORIZONS = (
    ("RWKV : R After Review", 0),
    ("RWKV : R After 10min", 600),
)
_RWKV_MEMORISED_CHECKPOINT_INTERVAL_SECONDS = 30.0
_RWKV_MEMORISED_TIMING_LOG_INTERVAL_SECONDS = 5.0


def _rwkv_historical_answer_sql_condition(alias: str | None = None) -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}ease between 1 and 4 "
        f"and {prefix}type in (0, 1, 2, 3, 4, 5) "
        f"and not ({prefix}type = 3 and {prefix}factor = 0)"
    )


def _rwkv_history_reset_after_sql(card_alias: str = "c") -> str:
    data = f"{card_alias}.data"
    return (
        # Read the reset keys once in a non-flattenable subquery (`limit -1`): a
        # per-card lookup in `config` reads the overflow pages of large add-on
        # values next to the missing key. The backtick follows `_`, so the range
        # is exactly the key prefix.
        "coalesce((select case when json_valid(cast(rwkv_resets.val as text)) then "
        "case when json_type(cast(rwkv_resets.val as text), '$.after') = 'integer' "
        "then max(json_extract(cast(rwkv_resets.val as text), '$.after'), 0) end end "
        "from (select key, val from config "
        "where key >= 'rwkvHistoryReset_' and key < 'rwkvHistoryReset`' limit -1) "
        "rwkv_resets "
        f"where rwkv_resets.key = 'rwkvHistoryReset_' || {card_alias}.id), "
        f"case when json_valid({data}) then "
        f"case when json_type({data}, '$.rwkv_reset_after') = 'integer' "
        f"then max(json_extract({data}, '$.rwkv_reset_after'), 0) "
        "else 0 end else 0 end)"
    )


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
_RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR = "_rwkv_state_cache_recovery_deferred"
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
_RWKV_REVIEW_UNDO_CARD_IDS_ATTR = "_rwkv_review_undo_card_ids"
_RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR = (
    "_rwkv_review_handled_queue_change_pending"
)
_RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR = "_rwkv_review_queue_refresh_required"
_RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR = "_rwkv_review_queue_scores_pruned"
_RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR = (
    "_rwkv_reconciled_collection_change_pending"
)
# Kept as internal aliases for existing tests/callers of the old private names.
_RWKV_RECONCILED_QUEUE_CHANGE_PENDING_ATTR = (
    _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR
)
_RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR = (
    _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR
)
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


@dataclass(frozen=True)
class RwkvStatsGraphCard:
    id: int
    nid: int
    did: int
    odid: int
    type: int
    queue: int
    due: int
    odue: int
    ivl: int
    factor: int
    reps: int
    lapses: int
    last_review_time: int | None
    review_queue_step: bool = False

    def current_deck_id(self) -> int:
        return self.odid or self.did


class RwkvStatsGraphCardFields(NamedTuple):
    id: int
    nid: int
    did: int
    odid: int
    type: int
    queue: int
    due: int
    odue: int
    ivl: int
    factor: int
    reps: int
    lapses: int
    last_review_time: int | None
    review_queue_step: bool = False

    def current_deck_id(self) -> int:
        return self.odid or self.did


@dataclass(frozen=True)
class RwkvReviewInputBatchBuild:
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]]
    loaded_rows: int
    parsed_cards: int
    cards_with_state: int
    disabled_config_cards: int
    eligible_cards: int
    deck_configs: int
    preset_elapsed_ms: float
    load_elapsed_ms: float
    candidate_elapsed_ms: float
    searched_rows: int = 0
    dynamic_desired_retentions_resolved: bool = False
    session_answered_ids: tuple[int, ...] = ()
    dirty_card_ids: tuple[int, ...] = ()
    elapsed_since_secs_by_card_id: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RwkvReviewQueueScoreResult:
    scores: list[tuple[int, float]]
    target_retentions_by_card_id: dict[int, float] = field(default_factory=dict)


@dataclass(frozen=True)
class RwkvStatsSearchScoreResult:
    scores: list[tuple[int, float]]
    curve_scores: list[tuple[int, float]]
    input_build: RwkvReviewInputBatchBuild
    target_retentions_by_card_id: dict[int, float] = field(default_factory=dict)
    intervening_reviews_by_card_id: dict[int, int] = field(default_factory=dict)
    curve_due_card_ids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class _RwkvStatsMemoEntry:
    result: RwkvStatsSearchScoreResult
    generation: int
    stored_at: float


@dataclass(frozen=True)
class RwkvReviewQueueContext:
    collection_key: RwkvReviewQueueCollectionKey
    selected_deck_id: int
    deck_id: int
    deck_scope: tuple[int, ...]
    days_elapsed: int
    next_day_at: int
    config_key: str
    dynamic_desired_retention_generation: int
    study_queue_generation: int


@dataclass(frozen=True)
class RwkvReviewQueuePartialRefresh:
    existing_scores: tuple[tuple[int, float], ...]
    existing_target_retentions: tuple[tuple[int, float], ...] | None
    candidate_card_ids: tuple[int, ...]


@dataclass(frozen=True)
class RwkvReviewQueueOrderAsyncWork:
    context: RwkvReviewQueueContext
    deck_id: int
    reason: str
    batch_size: int
    state_generation: int
    input_build: RwkvReviewInputBatchBuild
    inputs_by_card_id: tuple[tuple[int, RwkvReviewInput], ...]
    predictions: tuple[RwkvReviewPrediction | None, ...]
    requests_by_index: tuple[RwkvReviewPredictionRequestByIndex, ...]
    resident_inputs_by_index: tuple[tuple[int, RwkvReviewInput], ...]
    cache_hits: int
    warmup_elapsed_ms: float
    build_elapsed_ms: float
    existing_scores: tuple[tuple[int, float], ...] | None = None
    existing_target_retentions: tuple[tuple[int, float], ...] | None = None
    candidate_card_ids: tuple[int, ...] = ()
    fresh_for_backend_state: bool = True
    backend: RwkvReviewerBackend | None = None
    backend_assignment_generation: int | None = None
    collection_owner: object | None = None
    collection: object | None = None
    collection_backend: object | None = None
    resident_state_key: tuple[int, int] | None = None
    resident_state_generation: int | None = None


@dataclass(frozen=True)
class RwkvReviewQueueOrderAsyncResult:
    context: RwkvReviewQueueContext
    deck_id: int
    reason: str
    state_generation: int
    scores: tuple[tuple[int, float], ...]
    input_build: RwkvReviewInputBatchBuild
    cache_hits: int
    runtime_requests: int
    warmup_elapsed_ms: float
    build_elapsed_ms: float
    score_elapsed_ms: float
    prediction_cache_entries: tuple[
        tuple[RwkvReviewInput, RwkvReviewPrediction | None], ...
    ] = ()
    target_retentions_by_card_id: dict[int, float] = field(default_factory=dict)
    existing_scores: tuple[tuple[int, float], ...] | None = None
    existing_target_retentions: tuple[tuple[int, float], ...] | None = None
    candidate_card_ids: tuple[int, ...] = ()
    fresh_for_backend_state: bool = True
    backend: RwkvReviewerBackend | None = None
    backend_assignment_generation: int | None = None
    collection_owner: object | None = None
    collection: object | None = None
    collection_backend: object | None = None
    resident_state_key: tuple[int, int] | None = None
    resident_state_generation: int | None = None


@dataclass(frozen=True)
class RwkvReviewRescheduleItem:
    card_id: int
    interval_days: int
    elapsed_days: int
    s90: float
    target_retention: float | None = None


@dataclass(frozen=True)
class RwkvReviewRescheduleResult:
    built: bool
    changes: object | None
    predicted: int = 0
    updated: int = 0


@dataclass(frozen=True)
class _ReviewerBackendPredictionStateToken:
    backend: RwkvReviewerBackend
    backend_assignment_generation: int
    collection_owner: object | None
    collection: object | None
    collection_backend: object | None
    state_generation: int
    resident_state_key: tuple[int, int] | None
    resident_state_generation: int | None
    resident_state_ready: bool
    dynamic_desired_retention_generation: int
    study_queue_generation: int


@dataclass(frozen=True)
class _ReviewerBackendMutationContext:
    backend: RwkvReviewerBackend
    backend_assignment_generation: int
    collection_owner: object | None
    collection: object | None
    collection_backend: object | None


@dataclass(frozen=True)
class _RwkvGradeNowCardHistory:
    last_review_id: int | None = None
    last_review_kind: int | None = None
    review_count: int = 0


@dataclass(frozen=True)
class RwkvGradeNowReconciliation:
    reviewer: object
    mutation_context: _ReviewerBackendMutationContext
    warmup_key: tuple[int, int]
    warmup_generation: int
    previous_last_review_id: int
    card_ids: tuple[int, ...]
    identities_by_card_id: dict[int, RwkvReviewIdentity]
    histories_by_card_id: dict[int, _RwkvGradeNowCardHistory]
    previous_undo_counter: int | None


@dataclass(frozen=True)
class RwkvCollectionMutationReconciliation:
    reviewer: object
    mutation_context: _ReviewerBackendMutationContext
    warmup_key: tuple[int, int]
    warmup_generation: int
    card_ids: tuple[int, ...]
    historical_card_ids: frozenset[int]
    identities_by_card_id: dict[int, RwkvReviewIdentity]
    require_no_preset_overlay: bool
    previous_undo_counter: int | None


@dataclass(frozen=True)
class _RwkvReconciledCollectionChange:
    collection_mod: int | None
    card_ids: tuple[int, ...] = ()
    removed_card_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class _RwkvCollectionMutationRollbackEntry:
    counter: int
    reconciliation: RwkvCollectionMutationReconciliation


_rwkv_collection_mutation_undo_entries: list[_RwkvCollectionMutationRollbackEntry] = []
_rwkv_collection_mutation_redo_entries: list[_RwkvCollectionMutationRollbackEntry] = []


class _RwkvPendingAnswerState(NamedTuple):
    card_id: int
    ease: int
    review_state: int
    base_review_state: int | None
    answered_at_millis: int
    review_input: RwkvReviewInput


class _RwkvAnswerPresetOverride(NamedTuple):
    card_id: int
    ease: int
    preset_id: int


class _ReviewerBackendWarmupStart(NamedTuple):
    generation: int | None
    ready: bool


@dataclass(frozen=True)
class _ReviewerBackendTemporaryOperation:
    reviewer: object
    backend: RwkvReviewerBackend
    key: tuple[int, int]
    generation: int
    previous_state_present: bool
    previous_identity: RwkvResidentStateIdentity | None

    def is_current(self) -> bool:
        return _reviewer_backend_warmup_is_current(
            self.reviewer,
            self.backend,
            self.key,
            self.generation,
        )

    def require_current(self) -> None:
        _require_reviewer_backend_warmup_current(self.is_current)


class _ReviewerBackendWarmupInvalidated(Exception):
    # Callers convert this to InterruptedError; the message covers any that
    # escapes so a UI never shows only the class name.
    def __init__(self, message: str = "RWKV state changed; run it again") -> None:
        super().__init__(message)


class _RwkvGradeNowReconciliationUnavailable(Exception):
    pass


class _RwkvLiveAnswerReplayPresetUnavailable(Exception):
    pass


class _ReviewerBackendPredictionAborted(Exception):
    pass


class _ReviewerBackendPredictionBusy(_ReviewerBackendPredictionAborted):
    pass


class _RwkvSyntheticAnswerState(NamedTuple):
    ease: int
    review_state: int
    answered_at_millis: int


@dataclass(frozen=True)
class RwkvStoredStateCache:
    metadata: dict[str, object]
    snapshot: RwkvBackendCacheSnapshot | None
    history: RwkvHistoricalReviewInputs
    pending_history: RwkvHistoricalReviewInputs | None = None
    reusable_checkpoint_entries: tuple[_RwkvStateCacheCheckpointEntry, ...] = ()
    recovered_from_checkpoint: bool = False
    folded_delta_log: bool = False
    desired_checkpoint_review_counts: tuple[int, ...] = ()
    state_store_path: Path | None = None
    state_store_generation: str | None = None
    state_store_segment_id: int | None = None
    ignored_review_ids_changed: bool = False
    # The backend already holds this store segment's state.
    state_store_restored: bool = False


@dataclass(frozen=True)
class RwkvStoredStateCheckpoint:
    snapshot: RwkvBackendCacheSnapshot
    history: RwkvHistoricalReviewInputs


@dataclass
class _RwkvStateCacheWriteContext:
    cache_dir: Path
    metadata_base: dict[str, object]
    state_store_path: Path | None = None
    state_store_generation: str | None = None
    state_store_temporary: bool = False
    state_store_head_segment_id: int | None = None


@dataclass(frozen=True)
class _RwkvStateCacheBuildResult:
    ready: bool
    persistence_error: Exception | None = None


@dataclass(frozen=True)
class RwkvWorkloadProgress:
    current: int
    total: int


@dataclass
class RwkvWorkloadJob:
    cancel_event: threading.Event
    done: bool = False
    result: bytes | None = None
    error: str | None = None


@dataclass(frozen=True)
class RwkvMemorisedCardSeries:
    card_id: int
    note_id: int | None
    start_day: int
    values: bytes


@dataclass(frozen=True)
class RwkvMemorisedHistoryResult:
    identity: str
    first_day: int
    last_day: int
    cards: tuple[RwkvMemorisedCardSeries, ...]
    completed_through_day: int | None = None
    total: int = 0
    complete: bool = True


@dataclass
class RwkvMemorisedHistoryJob:
    cancel_event: threading.Event
    display_card_ids: frozenset[int]
    request_identity: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    phase: str = "loading"
    current: int = 0
    total: int = 0
    first_day: int | None = None
    completed_through_day: int | None = None
    retrievability_by_day: list[float] = field(default_factory=list)
    note_retrievability_by_day: list[float] = field(default_factory=list)
    card_count_by_day: list[int] = field(default_factory=list)
    result: RwkvMemorisedHistoryResult | None = None
    checkpoint: RwkvMemorisedHistoryResult | None = None
    done: bool = False
    error: str | None = None


@dataclass
class _RwkvMemorisedTimings:
    started_at: float = field(default_factory=time.monotonic)
    last_log_at: float = field(init=False)
    warm_up_elapsed_seconds: float = 0.0
    prediction_elapsed_seconds: float = 0.0
    aggregate_elapsed_seconds: float = 0.0
    checkpoint_elapsed_seconds: float = 0.0
    processed_days: int = 0
    prediction_count: int = 0

    def __post_init__(self) -> None:
        self.last_log_at = self.started_at

    def log(
        self,
        *,
        phase: str,
        current: int,
        total: int,
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        if (
            not force
            and now - self.last_log_at < _RWKV_MEMORISED_TIMING_LOG_INTERVAL_SECONDS
        ):
            return
        logger.debug(
            "RWKV Memorised history timing: phase=%s days=%s requests=%s "
            "current=%s total=%s warm_up_elapsed_ms=%.1f "
            "prediction_elapsed_ms=%.1f aggregate_elapsed_ms=%.1f "
            "checkpoint_elapsed_ms=%.1f elapsed_ms=%.1f",
            phase,
            self.processed_days,
            self.prediction_count,
            current,
            total,
            self.warm_up_elapsed_seconds * 1000,
            self.prediction_elapsed_seconds * 1000,
            self.aggregate_elapsed_seconds * 1000,
            self.checkpoint_elapsed_seconds * 1000,
            (now - self.started_at) * 1000,
        )
        self.last_log_at = now


_rwkv_workload_progress_lock = threading.Lock()
_rwkv_workload_progress = RwkvWorkloadProgress(current=0, total=0)
_rwkv_workload_job_lock = threading.Lock()
_rwkv_workload_job: RwkvWorkloadJob | None = None
_rwkv_memorised_history_job_lock = threading.Lock()
_rwkv_memorised_history_job: RwkvMemorisedHistoryJob | None = None
_rwkv_heavy_replay_condition = threading.Condition()
_rwkv_active_heavy_replays = 0


@contextmanager
def _rwkv_exclusive_replay() -> Iterator[None]:
    """Give heavy replays priority over the isolated Memorised runtime."""
    global _rwkv_active_heavy_replays

    with _rwkv_heavy_replay_condition:
        _rwkv_active_heavy_replays += 1
    try:
        yield
    finally:
        with _rwkv_heavy_replay_condition:
            _rwkv_active_heavy_replays -= 1
            _rwkv_heavy_replay_condition.notify_all()


def _rwkv_heavy_replay_active() -> bool:
    with _rwkv_heavy_replay_condition:
        return _rwkv_active_heavy_replays > 0


class _RwkvMemorisedPreempted(Exception):
    pass


RwkvStatsPrepareKey = tuple[
    int,
    int,
    int,
    int,
    int,
    int,
    int,
    bool,
    int,
    int,
    str,
    bool,
    bool,
    bool,
    bool,
]
# (prepare key, publish key, collection mod)
RwkvStatsResultMemoKey = tuple[RwkvStatsPrepareKey, str, int]
RwkvScorePrewarmKey = tuple[int, int, int, int, tuple[int, ...]]
RwkvFirstReviewElapsedStateCacheKey = tuple[tuple[object, bool], ...]
RwkvReviewQueueCollectionKey = tuple[int, int]
RwkvReviewQueueScoreConfigKey = tuple[
    RwkvReviewQueueCollectionKey,
    int,
    int,
    str,
    tuple[int, ...],
    int,
    int,
]
RwkvCalibrationMetricBin = tuple[int, int, int]
RwkvCalibrationMetricPair = tuple[float, int, RwkvCalibrationMetricBin]
RwkvReviewInputBatchCacheKey = tuple[
    int,
    int | None,
    bool,
    int,
    int,
    RwkvReviewQueueCollectionKey,
    str,
    tuple[int, ...],
    int,
    int,
]


class RwkvStatefulReviewerBackend(RwkvBackendState):
    """Adapt live reviewer and card objects to the runtime's review inputs."""

    def predict_review(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        cached, prediction = self._cached_prediction(review_input)
        if cached:
            logger.debug(
                "RWKV stateful prediction cache hit: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        request = self._prediction_request(identity, review_input)
        prediction = self._runtime.review(
            review_input=request.review_input,
            card_state=request.card_state,
            note_state=request.note_state,
            deck_state=request.deck_state,
            preset_state=request.preset_state,
            global_state=request.global_state,
        ).prediction
        self._cache_prediction(review_input, prediction)
        self._cache_curve_prediction(review_input, prediction)
        return prediction

    def predict_review_curve(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        cached, prediction = self._cached_curve_prediction(review_input)
        if cached:
            self._restored_curve_predictions.pop(identity.card_id, None)
            logger.debug(
                "RWKV stateful curve prediction cache hit: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        if identity.card_id in self._restored_curve_predictions:
            prediction = self._restored_curve_predictions.pop(identity.card_id)
            self._cache_prediction(review_input, prediction)
            self._cache_curve_prediction(review_input, prediction)
            logger.debug(
                "RWKV stateful rollback curve prediction reused: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        return self.predict_review_uncached(reviewer=reviewer, card=card)

    def predict_review_uncached(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        request = self._prediction_request(identity, review_input)
        prediction = self.predict_review_requests_uncached([request])[0]
        self._cache_prediction(review_input, prediction)
        self._cache_curve_prediction(review_input, prediction)
        return prediction

    def predict_review_retrievability(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        request = self._prediction_request(identity, review_input)
        return self.predict_retrievability_requests_uncached([request])[0]

    def predict_reviews(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> Sequence[RwkvReviewPrediction | None]:
        start = time.monotonic()
        predictions: list[RwkvReviewPrediction | None] = [None] * len(candidates)
        requests_by_index: list[tuple[int, RwkvReviewPredictionRequest]] = []
        cache_hits = 0

        for index, candidate in enumerate(candidates):
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            if identity is None:
                continue

            review_input = rwkv_review_input(
                reviewer=candidate.reviewer,
                card=candidate.card,
                identity=identity,
                ease=None,
            )
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[index] = prediction
                continue

            requests_by_index.append(
                (index, self._prediction_request(identity, review_input))
            )

        if not requests_by_index:
            if cache_hits:
                logger.debug(
                    "RWKV stateful batch predicted from cache: candidates=%s "
                    "cache_hits=%s runtime=%s elapsed_ms=%.1f",
                    len(candidates),
                    cache_hits,
                    type(self._runtime).__name__,
                    (time.monotonic() - start) * 1000,
                )
            return predictions

        request_elapsed_ms = (time.monotonic() - start) * 1000
        predict_many = getattr(self._runtime, "predict_many", None)
        if callable(predict_many):
            predict_start = time.monotonic()
            logger.debug(
                "RWKV stateful batch predict_many started: candidates=%s requests=%s "
                "cache_hits=%s runtime=%s build_elapsed_ms=%.1f",
                len(candidates),
                len(requests_by_index),
                cache_hits,
                type(self._runtime).__name__,
                request_elapsed_ms,
            )
            batch_predictions = predict_many(
                [request for _, request in requests_by_index]
            )
            predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
            if len(batch_predictions) != len(requests_by_index):
                raise ValueError("RWKV batch prediction count mismatch")

            for (index, request), prediction in zip(
                requests_by_index,
                batch_predictions,
                strict=True,
            ):
                predictions[index] = prediction
                self._cache_prediction(request.review_input, prediction)
                self._cache_curve_prediction(request.review_input, prediction)
            logger.debug(
                "RWKV stateful batch predicted: candidates=%s requests=%s "
                "cache_hits=%s runtime=%s build_elapsed_ms=%.1f "
                "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
                len(candidates),
                len(requests_by_index),
                cache_hits,
                type(self._runtime).__name__,
                request_elapsed_ms,
                predict_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return predictions

        predict_start = time.monotonic()
        for index, request in requests_by_index:
            predictions[index] = self._runtime.review(
                review_input=request.review_input,
                card_state=request.card_state,
                note_state=request.note_state,
                deck_state=request.deck_state,
                preset_state=request.preset_state,
                global_state=request.global_state,
            ).prediction
            self._cache_prediction(request.review_input, predictions[index])
            self._cache_curve_prediction(request.review_input, predictions[index])
        logger.debug(
            "RWKV stateful batch predicted via per-card fallback: candidates=%s "
            "requests=%s cache_hits=%s runtime=%s build_elapsed_ms=%.1f "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(candidates),
            len(requests_by_index),
            cache_hits,
            type(self._runtime).__name__,
            request_elapsed_ms,
            (time.monotonic() - predict_start) * 1000,
            (time.monotonic() - start) * 1000,
        )

        return predictions

    def cached_review_predictions(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> RwkvCachedReviewPredictions:
        start = time.monotonic()
        predictions: list[RwkvReviewPrediction | None] = [None] * len(candidates)
        requests_by_index: list[RwkvReviewPredictionRequestByIndex] = []
        cache_hits = 0

        for index, candidate in enumerate(candidates):
            identity = rwkv_review_identity(candidate.reviewer, candidate.card)
            if identity is None:
                continue

            review_input = rwkv_review_input(
                reviewer=candidate.reviewer,
                card=candidate.card,
                identity=identity,
                ease=None,
            )
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[index] = prediction
            else:
                requests_by_index.append(
                    (index, self._prediction_request(identity, review_input))
                )

        if cache_hits:
            logger.debug(
                "RWKV stateful prediction cache split: candidates=%s cache_hits=%s "
                "misses=%s runtime=%s elapsed_ms=%.1f",
                len(candidates),
                cache_hits,
                len(requests_by_index),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )

        return predictions, requests_by_index, cache_hits

    def review_answered(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> None:
        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return

        review_input = _rwkv_state_update_input(
            rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=ease,
            )
        )
        gen_before = self._state_generation
        frame = self._apply_answered_review_input(review_input)
        undo_counter = _current_undo_counter(reviewer)
        self._save_rollback_frame(
            reviewer,
            frame,
        )
        rwkv_trace.annotate(
            gen_before=gen_before,
            gen_after=self._state_generation,
            undo_counter=undo_counter,
            rollback_frame_saved=undo_counter is not None,
        )

    def answered_review_retrievability(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> float | None:
        """Pre-answer retrievability, queried as historical replay records it.

        Call before `review_answered()` applies the same answer.
        """

        identity = rwkv_review_identity(reviewer, card)
        if identity is None:
            return None
        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=ease,
        )
        if review_input.ease is None:
            return None
        state = self._review_state_snapshot(review_input.identity, review_input)
        transition = self._runtime.review(
            review_input=replace(
                review_input,
                is_query=True,
                ease=None,
                duration_millis=None,
            ),
            card_state=state.card_state,
            note_state=state.note_state,
            deck_state=state.deck_state,
            preset_state=state.preset_state,
            global_state=state.global_state,
        )
        retrievability = getattr(
            getattr(transition, "prediction", None),
            "retrievability",
            None,
        )
        return float(retrievability) if _valid_probability(retrievability) else None

    def review_inputs_answered(
        self,
        reviewer: object,
        review_inputs: Sequence[RwkvReviewInput],
    ) -> None:
        frames = tuple(
            self._apply_answered_review_input(review_input)
            for review_input in review_inputs
            if review_input.ease is not None
        )
        if frames:
            self._save_rollback_frame(
                reviewer,
                RwkvReviewRollbackBatch(counter=0, frames=frames),
            )

    def _save_rollback_frame(
        self,
        reviewer: object,
        frame: RwkvReviewRollbackEntry,
    ) -> None:
        self._redo_frames.clear()
        counter = _current_undo_counter(reviewer)
        if counter is None:
            return

        _append_bounded(self._undo_frames, replace(frame, counter=counter))

    def predict_answer_time(
        self,
        candidate: RwkvReviewCandidate,
        history_features: Sequence[float],
    ) -> RwkvAnswerTimePrediction | None:
        """The optional answer-time head's prediction for the card's next
        answer; scheduling never reads it."""
        predict = getattr(self._runtime, "predict_answer_times", None)
        if not callable(predict) or not self.has_answer_time_head():
            return None
        identity = rwkv_review_identity(candidate.reviewer, candidate.card)
        if identity is None:
            return None
        review_input = rwkv_review_input(
            reviewer=candidate.reviewer,
            card=candidate.card,
            identity=identity,
            ease=None,
        )
        predictions = predict(
            [self._prediction_request(identity, review_input)],
            [history_features],
        )
        return predictions[0] if predictions else None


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
    backend = _reviewer_backend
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
        _invalidate_reviewer_backend_states(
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

    with _reviewer_backend_state_lock:
        pending = any(
            key[0] == id(backend)
            for key in _reviewer_backend_warmup_pending_generations
        )
        backend_changed = _reviewer_backend is not backend
    if pending or backend_changed:
        _invalidate_reviewer_backend_states(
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
    with _reviewer_backend_execution_lock:
        with _reviewer_backend_state_lock:
            pending = any(
                key[0] == id(backend)
                for key in _reviewer_backend_warmup_pending_generations
            )
            backend_changed = _reviewer_backend is not backend
        if pending or backend_changed:
            _invalidate_reviewer_backend_states(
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
            _drop_reviewer_backend_revalidation_candidates(backend)
            restored = handler(counter, next_counter)
            if card_id := _valid_card_id(restored):
                restored_card_ids = [card_id]
            elif isinstance(restored, Sequence) and not isinstance(restored, str):
                restored_card_ids = [
                    card_id
                    for value in restored
                    if (card_id := _valid_card_id(value)) is not None
                ]
            else:
                restored_card_ids = []
            if restored_card_ids:
                _mark_reviewer_backend_identities_unknown(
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
        _rwkv_collection_mutation_redo_entries
        if redo
        else _rwkv_collection_mutation_undo_entries
    )
    destination = (
        _rwkv_collection_mutation_undo_entries
        if redo
        else _rwkv_collection_mutation_redo_entries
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
            _require_collection_mutation_reconciliation_current(reconciliation)
        )
        reconciliation = _retain_resident_state_after_historical_removal(
            reconciliation,
            removed_historical_card_ids,
        )
    except _RwkvGradeNowReconciliationUnavailable as error:
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation undo/redo requires canonical recovery",
            expected_mutation_context=reconciliation.mutation_context,
        )
        logger.debug("RWKV collection mutation undo/redo skipped: %s", error)
        return False
    except Exception:
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation undo/redo reconciliation failed",
            expected_mutation_context=reconciliation.mutation_context,
        )
        logger.exception("RWKV collection mutation undo/redo reconciliation failed")
        return False

    next_counter = _undo_result_next_counter(changes)
    _append_bounded_collection_mutation_entry(
        destination,
        replace(
            entry,
            counter=next_counter if next_counter is not None else counter,
            reconciliation=reconciliation,
        ),
    )
    _mark_collection_change_reconciled(reviewer)
    for card_id in reconciliation.card_ids:
        try:
            _set_rwkv_card_info_score(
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
        card_id for value in card_ids if (card_id := _valid_card_id(value)) is not None
    ]
    if not valid_card_ids:
        return

    rwkv_trace.event("undo_cards_queued", card_ids=valid_card_ids[:20])
    _invalidate_reviewer_transient_scores_after_undo(reviewer, valid_card_ids)
    synthetic_states = getattr(
        reviewer,
        _REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
        None,
    )
    if isinstance(synthetic_states, dict):
        for card_id in valid_card_ids:
            synthetic_states.pop(card_id, None)

    queue = getattr(reviewer, _RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    if not isinstance(queue, list):
        queue = []
        setattr(reviewer, _RWKV_REVIEW_UNDO_CARD_IDS_ATTR, queue)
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
        card_id for value in card_ids if (card_id := _valid_card_id(value)) is not None
    ]
    if not valid_card_ids:
        return

    _invalidate_reviewer_transient_scores_after_redo(reviewer, valid_card_ids)
    if getattr(getattr(reviewer, "card", None), "id", None) in valid_card_ids:
        # Redo answered the visible card again, so allow the queue refresh
        # to move on instead of preserving it as an undo-restored card.
        setattr(reviewer, "_rwkv_undo_restored_card_active", False)
    queue = getattr(reviewer, _RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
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
    _rwkv_review_queue_score_generations.clear()
    _mark_rwkv_review_input_cards_dirty_after_undo(reviewer, card_ids)
    _invalidate_resolved_preset_id_cache(reviewer, card_ids=card_ids)
    for card_id in card_ids:
        _set_rwkv_card_info_score(reviewer, card_id, None)


def _invalidate_reviewer_transient_scores_after_redo(
    reviewer: object,
    card_ids: Sequence[int],
) -> None:
    _rwkv_review_queue_score_generations.clear()
    cache = _rwkv_review_input_batch_cache(reviewer)
    collection_key = _rwkv_review_collection_key(reviewer)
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
    _invalidate_resolved_preset_id_cache(reviewer, card_ids=card_ids)
    for card_id in card_ids:
        _set_rwkv_card_info_score(reviewer, card_id, None)


def _mark_rwkv_review_input_cards_dirty_after_undo(
    reviewer: object,
    card_ids: Sequence[int],
) -> None:
    cache = _rwkv_review_input_batch_cache(reviewer)
    collection_key = _rwkv_review_collection_key(reviewer)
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
    queue = getattr(reviewer, _RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    if not isinstance(queue, list):
        return None

    while queue:
        if card_id := _valid_card_id(queue.pop(0)):
            return card_id
    return None


def reviewer_has_undo_card_ids(reviewer: object) -> bool:
    queue = getattr(reviewer, _RWKV_REVIEW_UNDO_CARD_IDS_ATTR, None)
    return isinstance(queue, list) and any(
        _valid_card_id(value) is not None for value in queue
    )


def mark_reviewer_study_queue_change_handled(reviewer: object) -> None:
    """Keep the generic change hook from invalidating an applied RWKV mutation."""

    setattr(reviewer, _RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, True)


def _consume_reviewer_handled_study_queue_change(reviewer: object) -> bool:
    if not bool(
        getattr(reviewer, _RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, False)
    ):
        return False
    setattr(reviewer, _RWKV_REVIEW_HANDLED_QUEUE_CHANGE_PENDING_ATTR, False)
    return True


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
        _rwkv_collection_modified(reviewer),
        card_ids=card_ids,
        removed_card_ids=removed_card_ids,
    )
    with _reviewer_backend_state_lock:
        pending = getattr(owner, _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ())
        pending = (*pending, change)[-64:]
        for target in (owner, reviewer, getattr(owner, "reviewer", None)):
            if target is not None:
                setattr(
                    target, _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, pending
                )


def _take_reconciled_collection_change(
    reviewer: object,
) -> _RwkvReconciledCollectionChange | None:
    owner = _reconciled_collection_change_owner(reviewer)
    if not getattr(owner, _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ()):
        return None
    # Read the collection outside the lock shared with prediction access.
    current_mod = _rwkv_collection_modified(reviewer)
    with _reviewer_backend_state_lock:
        pending = getattr(owner, _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, ())
        if not pending:
            return None
        newest_mod = pending[-1].collection_mod
        valid = newest_mod is None or current_mod is None or current_mod == newest_mod
        remaining = pending[1:] if valid else ()
        for target in (owner, reviewer, getattr(owner, "reviewer", None)):
            if target is not None:
                setattr(
                    target, _RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR, remaining
                )
        return pending[0] if valid else None


def _current_undo_counter(reviewer: object) -> int | None:
    col = _collection(reviewer)
    undo_status = getattr(col, "undo_status", None)
    if not callable(undo_status):
        return None

    try:
        status = undo_status()
    except Exception:
        logger.debug("failed to read undo status for RWKV rollback")
        return None

    return _valid_counter(getattr(status, "last_step", None))


def _undo_result_counter(changes: object) -> int | None:
    return _valid_counter(getattr(changes, "counter", None))


def _undo_result_next_counter(changes: object) -> int | None:
    return _valid_counter(
        getattr(getattr(changes, "new_status", None), "last_step", None)
    )


def _valid_counter(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _valid_card_id(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
        else None
    )


class _RwkvReviewRetrievabilityCacheWriter:
    def __init__(
        self,
        reviewer: object,
        *,
        source: str = "rwkv_state_cache_build",
        default_sample_role: str = _RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
        default_fold_index: int = -1,
        sample_role_by_review_id: Mapping[int, str] | None = None,
        fold_index_by_review_id: Mapping[int, int] | None = None,
    ) -> None:
        self._col: Any | None = _collection(reviewer)
        self._source = source
        self._default_sample_role = default_sample_role
        self._default_fold_index = default_fold_index
        self._sample_role_by_review_id = sample_role_by_review_id or {}
        self._fold_index_by_review_id = fold_index_by_review_id or {}
        self._rows: list[tuple[int, float, str, int]] = []

    def __call__(self, review_id: int, retrievability: float) -> None:
        self.record(review_id, retrievability)

    def record(self, review_id: int, retrievability: float) -> None:
        self.record_many([(review_id, retrievability)])

    def record_many(self, rows: Sequence[tuple[int, float]]) -> None:
        if self._col is None:
            return

        for review_id, retrievability in rows:
            if (
                review_id <= 0
                or not math.isfinite(retrievability)
                or retrievability < 0
                or retrievability > 1
            ):
                continue

            self._rows.append(
                (
                    review_id,
                    retrievability,
                    self._sample_role_by_review_id.get(
                        review_id,
                        self._default_sample_role,
                    ),
                    self._fold_index_by_review_id.get(
                        review_id,
                        self._default_fold_index,
                    ),
                )
            )
            if len(self._rows) >= 1000:
                self.flush()

    def flush(self) -> None:
        if self._col is None or not self._rows:
            return

        rows = self._rows
        self._rows = []
        backend = getattr(self._col, "_backend", None)
        store_rows = getattr(backend, "set_rwkv_review_retrievability_cache_rows", None)
        if not callable(store_rows):
            logger.debug(
                "RWKV review retrievability cache skipped: backend unavailable"
            )
            return

        try:
            store_rows(
                source=self._source,
                rows=[
                    scheduler_pb2.RwkvReviewRetrievabilityCacheRowsRequest.Row(
                        revlog_id=review_id,
                        prediction=prediction,
                        sample_role=sample_role,
                        fold_index=fold_index,
                    )
                    for review_id, prediction, sample_role, fold_index in rows
                ],
            )
        except Exception:
            logger.exception("failed to store RWKV review retrievability cache")


def _request_rwkv_status_refresh(
    *, mw: object | None = None, key: tuple[int, int] | None = None
) -> None:
    """Queue a check, never run UI hooks under a scheduler lock or on a worker."""
    if mw is None:
        import aqt

        mw = aqt.mw
    if key is not None and key[1] != id(getattr(mw, "col", None)):
        return
    if monitor := getattr(mw, "rwkv_status", None):
        monitor.request_refresh()


def set_reviewer_backend(
    backend: RwkvReviewerBackend | None,
) -> RwkvReviewerBackend | None:
    global _reviewer_backend, _rwkv_review_queue_collection_key
    global _reviewer_backend_assignment_generation

    with _reviewer_backend_state_lock:
        previous = _reviewer_backend
        _invalidate_all_reviewer_backend_runtime_state_locked()
        _resolved_preset_id_cache.clear()
        _rwkv_review_queue_score_maps.clear()
        _rwkv_review_queue_target_maps.clear()
        _rwkv_review_queue_score_generations.clear()
        _rwkv_review_queue_score_config_keys.clear()
        _rwkv_review_input_batch_module_cache.clear()
        _cached_rwkv_queue_input.cache_clear()
        _rwkv_review_queue_collection_key = None
        _reviewer_backend = backend
        _reviewer_backend_assignment_generation += 1
    _rwkv_score_prewarm_in_flight.clear()
    _clear_rwkv_stats_result_memo()
    _request_rwkv_status_refresh()
    return previous


def _capture_reviewer_backend_mutation_context(
    reviewer: object,
) -> _ReviewerBackendMutationContext | None:
    collection_owner = getattr(reviewer, "mw", None)
    collection = _collection(reviewer)
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        if backend is None:
            return None
        return _ReviewerBackendMutationContext(
            backend=backend,
            backend_assignment_generation=_reviewer_backend_assignment_generation,
            collection_owner=collection_owner,
            collection=collection,
            collection_backend=getattr(collection, "_backend", None),
        )


def _reviewer_backend_mutation_context_is_current(
    context: _ReviewerBackendMutationContext,
    reviewer: object,
) -> bool:
    with _reviewer_backend_state_lock:
        return (
            _reviewer_backend is context.backend
            and _reviewer_backend_assignment_generation
            == context.backend_assignment_generation
            and getattr(reviewer, "mw", None) is context.collection_owner
            and _collection(reviewer) is context.collection
            and getattr(context.collection, "_backend", None)
            is context.collection_backend
        )


def _invalidate_all_reviewer_backend_runtime_state_locked() -> None:
    keys = (
        _reviewer_backend_warmup_states.keys()
        | _reviewer_backend_warmup_generations.keys()
        | _reviewer_backend_warmup_pending_generations.keys()
        | _reviewer_backend_cold_fallback_generations.keys()
        | _reviewer_backend_revalidation_candidates.keys()
        | _rwkv_memorised_history_identity_cache.keys()
    )
    for key in keys:
        _reviewer_backend_warmup_generations[key] = (
            _reviewer_backend_warmup_generations.get(key, 0) + 1
        )
    _reviewer_backend_warmup_states.clear()
    _reviewer_backend_prepared_learning_restarts.clear()
    _reviewer_backend_revalidation_candidates.clear()
    _reviewer_backend_warmup_pending_generations.clear()
    _reviewer_backend_cold_fallback_generations.clear()
    _rwkv_memorised_history_identity_cache.clear()
    _rwkv_collection_mutation_undo_entries.clear()
    _rwkv_collection_mutation_redo_entries.clear()
    _clear_rwkv_forecast_replay_cache()
    _trace_resident_state_invalidated("all runtime state", keys=len(keys))


def _invalidate_reviewer_backend_runtime_state_for_profile_open() -> None:
    global _rwkv_startup_prompt_shown

    with _reviewer_backend_state_lock:
        _invalidate_all_reviewer_backend_runtime_state_locked()
        _rwkv_startup_prompt_shown = False


def _mark_reviewer_backend_warmup_pending(
    key: tuple[int, int], generation: int
) -> None:
    """The caller holds the state lock and has claimed this generation."""
    _reviewer_backend_warmup_pending_generations[key] = generation
    _request_rwkv_status_refresh(key=key)


def _finish_reviewer_backend_warmup(
    key: tuple[int, int],
    generation: int,
) -> None:
    with _reviewer_backend_state_lock:
        if _reviewer_backend_warmup_pending_generations.get(key) == generation:
            _reviewer_backend_warmup_pending_generations.pop(key, None)
            _request_rwkv_status_refresh(key=key)


def _reviewer_backend_warmup_is_current(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    generation: int,
) -> bool:
    with _reviewer_backend_state_lock:
        col = _collection(reviewer)
        return (
            _reviewer_backend is backend
            and col is not None
            and getattr(col, "db", None) is not None
            and key == (id(backend), id(col))
            and _reviewer_backend_warmup_generations.get(key, 0) == generation
            and _reviewer_backend_warmup_pending_generations.get(key) == generation
        )


def _require_reviewer_backend_warmup_current(
    is_current: Callable[[], bool],
) -> None:
    if not is_current():
        raise _ReviewerBackendWarmupInvalidated


@dataclass
class _BackendWaitBudget:
    """Share a limit on execution lock contention across one request."""

    remaining_seconds: float

    def acquire_execution_lock(self) -> bool:
        lock = _reviewer_backend_execution_lock
        if lock.acquire(blocking=False):
            return True
        if self.remaining_seconds <= 0:
            return False
        start = time.monotonic()
        acquired = lock.acquire(timeout=self.remaining_seconds)
        waited = time.monotonic() - start
        self.remaining_seconds = max(0.0, self.remaining_seconds - waited)
        return acquired


@contextmanager
def _try_reviewer_backend_prediction_access(
    *,
    expected_backend: RwkvReviewerBackend | None = None,
    expected_backend_assignment_generation: int | None = None,
    expected_state_generation: int | None = None,
    expected_resident_state_key: tuple[int, int] | None = None,
    expected_resident_state_generation: int | None = None,
    expected_state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_access: bool = False,
    raise_on_busy: bool = False,
    wait_timeout_seconds: float | None = None,
    wait_budget: _BackendWaitBudget | None = None,
) -> Iterator[RwkvReviewerBackend | None]:
    """Claim access to resident backend state for prediction."""

    inherited_backend = getattr(
        _reviewer_backend_prediction_local,
        "backend",
        None,
    )
    if expected_state_token is not None:
        expected_backend = expected_state_token.backend
    requested_backend = (
        expected_backend if expected_backend is not None else inherited_backend
    )
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
    if backend is None or (
        requested_backend is not None and backend is not requested_backend
    ):
        yield None
        return
    if wait_budget is not None:
        acquired = wait_budget.acquire_execution_lock()
    elif wait_timeout_seconds is not None:
        acquired = _reviewer_backend_execution_lock.acquire(
            timeout=wait_timeout_seconds
        )
    else:
        acquired = _reviewer_backend_execution_lock.acquire(blocking=wait_for_access)
    if not acquired:
        if raise_on_busy:
            raise _ReviewerBackendPredictionBusy
        yield None
        return

    try:
        if not _reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(
                expected_backend_assignment_generation
            ),
            expected_state_generation=expected_state_generation,
            expected_resident_state_key=expected_resident_state_key,
            expected_resident_state_generation=expected_resident_state_generation,
            expected_state_token=expected_state_token,
        ):
            yield None
            return
        previous_backend = inherited_backend
        _reviewer_backend_prediction_local.backend = backend
        try:
            yield backend
        finally:
            if previous_backend is None:
                delattr(_reviewer_backend_prediction_local, "backend")
            else:
                _reviewer_backend_prediction_local.backend = previous_backend
    finally:
        _reviewer_backend_execution_lock.release()


def _reviewer_backend_prediction_access_is_current(
    backend: RwkvReviewerBackend,
    *,
    expected_backend_assignment_generation: int | None = None,
    expected_state_generation: int | None = None,
    expected_resident_state_key: tuple[int, int] | None = None,
    expected_resident_state_generation: int | None = None,
    expected_state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> bool:
    if expected_state_token is not None:
        if backend is not expected_state_token.backend:
            return False
        expected_state_generation = expected_state_token.state_generation
        expected_backend_assignment_generation = (
            expected_state_token.backend_assignment_generation
        )
        expected_resident_state_key = expected_state_token.resident_state_key
        expected_resident_state_generation = (
            expected_state_token.resident_state_generation
        )

    with _reviewer_backend_state_lock:
        backend_is_current = _reviewer_backend is backend and (
            expected_state_generation is None
            or _reviewer_backend_state_generation(backend) == expected_state_generation
        )
        if not backend_is_current:
            return False
        if (
            expected_backend_assignment_generation is not None
            and _reviewer_backend_assignment_generation
            != expected_backend_assignment_generation
        ):
            return False
        if expected_state_token is not None and (
            _reviewer_backend_assignment_generation
            != expected_state_token.backend_assignment_generation
            or (
                expected_state_token.collection_owner is not None
                and getattr(
                    expected_state_token.collection_owner,
                    "col",
                    None,
                )
                is not expected_state_token.collection
                or (
                    expected_state_token.collection is not None
                    and getattr(
                        expected_state_token.collection,
                        "_backend",
                        None,
                    )
                    is not expected_state_token.collection_backend
                )
            )
        ):
            return False
        if (
            expected_state_token is not None
            and not _rwkv_review_queue_context_epochs_are_current(expected_state_token)
        ):
            return False
        if (
            expected_resident_state_key is None
            or expected_resident_state_generation is None
        ):
            return True
        resident_state_ready = (
            expected_resident_state_key in _reviewer_backend_warmup_states
            and expected_resident_state_key
            not in _reviewer_backend_warmup_pending_generations
        )
        expected_resident_state_ready = (
            expected_state_token.resident_state_ready
            if expected_state_token is not None
            else True
        )
        return (
            resident_state_ready == expected_resident_state_ready
            and _reviewer_backend_warmup_generations.get(
                expected_resident_state_key,
                0,
            )
            == expected_resident_state_generation
        )


def _capture_reviewer_backend_prediction_state_token(
    reviewer: object,
    *,
    expected_backend: RwkvReviewerBackend | None = None,
) -> _ReviewerBackendPredictionStateToken | None:
    """Capture the complete resident state identity used by multi-batch work."""

    collection_owner = getattr(reviewer, "mw", None)
    col = _collection(reviewer)
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        if backend is None or (
            expected_backend is not None and backend is not expected_backend
        ):
            return None

        resident_state_key = (
            (id(backend), id(col))
            if (
                callable(getattr(backend, "warm_up", None))
                and col is not None
                and getattr(col, "db", None) is not None
            )
            else None
        )
        resident_state_generation = (
            _reviewer_backend_warmup_generations.get(
                resident_state_key,
                0,
            )
            if resident_state_key is not None
            else None
        )
        resident_state_ready = resident_state_key is None or (
            resident_state_key in _reviewer_backend_warmup_states
            and resident_state_key not in _reviewer_backend_warmup_pending_generations
        )
        if not resident_state_ready:
            return None
        return _ReviewerBackendPredictionStateToken(
            backend=backend,
            backend_assignment_generation=_reviewer_backend_assignment_generation,
            collection_owner=collection_owner,
            collection=col,
            collection_backend=getattr(col, "_backend", None),
            state_generation=_reviewer_backend_state_generation(backend),
            resident_state_key=resident_state_key,
            resident_state_generation=resident_state_generation,
            resident_state_ready=resident_state_ready,
            dynamic_desired_retention_generation=(
                _dynamic_desired_retention_generation
            ),
            study_queue_generation=_rwkv_study_queue_generation,
        )


def _reviewer_backend_prediction_state_token_is_current(
    state_token: _ReviewerBackendPredictionStateToken,
) -> bool:
    return _reviewer_backend_prediction_access_is_current(
        state_token.backend,
        expected_state_token=state_token,
    )


def _raise_reviewer_backend_prediction_unavailable(
    state_token: _ReviewerBackendPredictionStateToken,
) -> NoReturn:
    if _reviewer_backend_prediction_state_token_is_current(state_token):
        raise _ReviewerBackendPredictionBusy
    raise _ReviewerBackendPredictionAborted


def _reviewer_backend_resident_state_token(
    reviewer: object,
    backend: RwkvReviewerBackend,
) -> tuple[tuple[int, int], int] | None:
    col = _collection(reviewer)
    if col is None or getattr(col, "db", None) is None:
        return None
    key = (id(backend), id(col))
    with _reviewer_backend_state_lock:
        if (
            _reviewer_backend is not backend
            or key not in _reviewer_backend_warmup_states
            or key in _reviewer_backend_warmup_pending_generations
        ):
            return None
        return key, _reviewer_backend_warmup_generations.get(key, 0)


def _claim_reviewer_backend_temporary_operation(
    reviewer: object,
    backend: RwkvReviewerBackend,
) -> _ReviewerBackendTemporaryOperation | None:
    context = _reviewer_backend_warmup_context(reviewer)
    if context is None or context[0] is not backend:
        return None
    key = context[1]

    with _reviewer_backend_state_lock:
        if (
            _reviewer_backend is not backend
            or key in _reviewer_backend_warmup_pending_generations
        ):
            return None

    _reviewer_backend_execution_lock.acquire()
    claimed = False
    try:
        with _reviewer_backend_state_lock:
            col = _collection(reviewer)
            if (
                _reviewer_backend is not backend
                or col is None
                or getattr(col, "db", None) is None
                or key != (id(backend), id(col))
                or key in _reviewer_backend_warmup_pending_generations
            ):
                return None
            generation = _reviewer_backend_warmup_generations.get(key, 0)
            previous_state_present = key in _reviewer_backend_warmup_states
            previous_identity = _reviewer_backend_warmup_states.pop(key, None)
            _rwkv_memorised_history_identity_cache.pop(key, None)
            _mark_reviewer_backend_warmup_pending(key, generation)
            _reviewer_backend_temporary_operation_keys.add(key)

        claimed = True
        return _ReviewerBackendTemporaryOperation(
            reviewer=reviewer,
            backend=backend,
            key=key,
            generation=generation,
            previous_state_present=previous_state_present,
            previous_identity=previous_identity,
        )
    finally:
        if not claimed:
            _reviewer_backend_execution_lock.release()


def _finish_reviewer_backend_temporary_operation(
    operation: _ReviewerBackendTemporaryOperation,
    *,
    restored: bool,
) -> None:
    discard_queue_scores = False
    with _reviewer_backend_state_lock:
        if not restored:
            _drop_reviewer_backend_revalidation_candidates(operation.backend)
        col = _collection(operation.reviewer)
        current = (
            _reviewer_backend is operation.backend
            and col is not None
            and getattr(col, "db", None) is not None
            and operation.key == (id(operation.backend), id(col))
            and _reviewer_backend_warmup_generations.get(operation.key, 0)
            == operation.generation
            and _reviewer_backend_warmup_pending_generations.get(operation.key)
            == operation.generation
        )
        if current and restored and operation.previous_state_present:
            _reviewer_backend_warmup_states[operation.key] = operation.previous_identity
            if operation.previous_identity is not None:
                _rwkv_memorised_history_identity_cache[operation.key] = (
                    operation.generation,
                    operation.previous_identity,
                )
            else:
                _rwkv_memorised_history_identity_cache.pop(operation.key, None)
        elif current:
            _reviewer_backend_warmup_states.pop(operation.key, None)
            _rwkv_memorised_history_identity_cache.pop(operation.key, None)
            _clear_rwkv_review_queue_score_cache()
            discard_queue_scores = True
        _finish_reviewer_backend_warmup(operation.key, operation.generation)
    if discard_queue_scores:
        try:
            _clear_rwkv_review_queue_scores(operation.reviewer)
        except Exception:
            logger.exception(
                "failed to clear RWKV queue scores after temporary state loss"
            )


def _end_reviewer_backend_temporary_operation_hold(
    operation: _ReviewerBackendTemporaryOperation,
) -> tuple[object, str, bool] | None:
    """Release the operation's key; return a recovery deferred meanwhile."""

    mw = getattr(operation.reviewer, "mw", None)
    with _reviewer_backend_state_lock:
        _reviewer_backend_temporary_operation_keys.discard(operation.key)
        deferred = getattr(mw, _RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
        if deferred is None:
            return None
        setattr(mw, _RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
    reason, allow_during_review = deferred
    return mw, reason, allow_during_review


def _defer_rwkv_state_recovery_while_held(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool,
) -> bool:
    """Remember a recovery request while a temporary operation holds the state.

    Recovering now would show a modal dialog whose worker waits on the
    execution lock until the operation ends, then usually finds the state
    restored. The operation re-issues the request when it ends instead.
    """

    with _reviewer_backend_state_lock:
        key = _reviewer_backend_warmup_key(SimpleNamespace(mw=mw))
        if key is None or key not in _reviewer_backend_temporary_operation_keys:
            return False
        previous = getattr(mw, _RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR, None)
        if previous is not None:
            allow_during_review = allow_during_review or previous[1]
        setattr(
            mw,
            _RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR,
            (reason, allow_during_review),
        )
    logger.debug(
        "RWKV state recovery deferred while a temporary operation holds the state: reason=%s",
        reason,
    )
    return True


def _reissue_deferred_rwkv_state_recovery(
    mw: object,
    reason: str,
    allow_during_review: bool,
) -> None:
    def reissue() -> None:
        logger.info(
            "RWKV state recovery re-requested after temporary operation: reason=%s",
            reason,
        )
        _request_rwkv_state_cache_recovery(
            mw,
            reason=reason,
            allow_during_review=allow_during_review,
            refresh_when_ready=True,
        )

    try:
        _run_on_main(mw, reissue)
    except Exception:
        logger.exception(
            "failed to re-request deferred RWKV state recovery: reason=%s", reason
        )


@contextmanager
def _temporary_reviewer_backend_operation(
    reviewer: object,
    backend: RwkvReviewerBackend,
    *,
    cache_snapshot: Callable[[], _T],
    restore_cache_snapshot: Callable[[_T], object],
    restore_required: Callable[[], bool] | None = None,
) -> Iterator[tuple[_ReviewerBackendTemporaryOperation, _T] | None]:
    operation = _claim_reviewer_backend_temporary_operation(reviewer, backend)
    if operation is None:
        yield None
        return

    snapshots: list[_T] = []
    state_safe = False
    previous_prediction_backend = getattr(
        _reviewer_backend_prediction_local,
        "backend",
        None,
    )
    _reviewer_backend_prediction_local.backend = backend
    try:
        operation.require_current()
        snapshots.append(cache_snapshot())
        operation.require_current()
        yield operation, snapshots[0]
    finally:
        try:
            should_restore = restore_required is None or restore_required()
            if snapshots and should_restore:
                restore_cache_snapshot(snapshots[0])
                state_safe = True
            elif snapshots:
                state_safe = True
        finally:
            try:
                _finish_reviewer_backend_temporary_operation(
                    operation,
                    restored=state_safe,
                )
            finally:
                deferred_recovery = None
                try:
                    deferred_recovery = _end_reviewer_backend_temporary_operation_hold(
                        operation
                    )
                finally:
                    try:
                        _reviewer_backend_execution_lock.release()
                    finally:
                        if previous_prediction_backend is None:
                            delattr(_reviewer_backend_prediction_local, "backend")
                        else:
                            _reviewer_backend_prediction_local.backend = (
                                previous_prediction_backend
                            )
                        if deferred_recovery is not None:
                            _reissue_deferred_rwkv_state_recovery(*deferred_recovery)


def configure_reviewer_backend_from_environment() -> bool:
    import aqt

    with _reviewer_backend_state_lock:
        pending = getattr(aqt.mw, "_rwkv_model_change_pending", None) is not None
        if pending or _reviewer_backend is not None:
            return not pending and _reviewer_backend is not None
        assignment_generation = _reviewer_backend_assignment_generation

    def install_backend(backend: RwkvReviewerBackend) -> bool:
        with _reviewer_backend_state_lock:
            if getattr(aqt.mw, "_rwkv_model_change_pending", None) is not None:
                return False
            if assignment_generation != _reviewer_backend_assignment_generation:
                return _reviewer_backend is not None
            set_reviewer_backend(backend)
            return True

    start = time.monotonic()
    benchmark_path = os.environ.get("ANKI_RWKV_BENCHMARK_PATH")
    model_path = os.environ.get("ANKI_RWKV_MODEL_PATH")
    device = os.environ.get("ANKI_RWKV_DEVICE", "cpu")
    dtype = os.environ.get("ANKI_RWKV_DTYPE", "float")
    logger.debug(
        "RWKV scheduler backend configure started: benchmark_path=%s model_path=%s "
        "device=%s dtype=%s",
        bool(benchmark_path),
        str(model_path or embedded_rwkv_model_path()),
        device,
        dtype,
    )

    if benchmark_path and not model_path:
        logger.warning(
            "RWKV scheduler requires ANKI_RWKV_MODEL_PATH when ANKI_RWKV_BENCHMARK_PATH is set"
        )
        return False

    try:
        if benchmark_path:
            from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

            benchmark_backend = SrsBenchmarkRwkvReviewerBackend(
                benchmark_path=benchmark_path,
                model_path=model_path,
                device=device,
                dtype=dtype,
            )
            if not install_backend(benchmark_backend):
                return False
            logger.debug(
                "RWKV scheduler backend configured: backend=%s elapsed_ms=%.1f",
                type(_reviewer_backend).__name__,
                (time.monotonic() - start) * 1000,
            )
            return True

        resolved_model_path = _current_embedded_rwkv_model_path()
        if resolved_model_path is None:
            return False

        from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

        runtime_models = _rwkv_runtime_models()
        instant_model_path = (
            _embedded_rwkv_model_file(runtime_models.instant_model)
            if runtime_models.instant_model is not None
            else None
        )
        if runtime_models.instant_model is not None and instant_model_path is None:
            logger.warning(
                "RWKV instant model %s is missing; RWKV-Instant uses %s",
                runtime_models.instant_model,
                runtime_models.model,
            )
        state_precision = _rwkv_state_precision()
        if instant_model_path is None or runtime_models.instant_model is None:
            # A single-model profile creates its backend exactly as before.
            backend = EmbeddedRwkvReviewerBackend(
                model_path=resolved_model_path,
                device=device,
                dtype=dtype,
                state_precision=state_precision,
                model=runtime_models.model,
            )
        else:
            backend = EmbeddedRwkvReviewerBackend(
                model_path=resolved_model_path,
                device=device,
                dtype=dtype,
                state_precision=state_precision,
                model=runtime_models.model,
                instant_model_path=instant_model_path,
                instant_model=runtime_models.instant_model,
            )
        if not install_backend(backend):
            return False
        logger.debug(
            "RWKV scheduler backend configured: backend=%s elapsed_ms=%.1f",
            type(_reviewer_backend).__name__,
            (time.monotonic() - start) * 1000,
        )
        return True
    except ModuleNotFoundError as exc:
        if exc.name == "torch":
            logger.debug("RWKV scheduler backend unavailable: PyTorch is not installed")
            return False

        logger.exception("failed to configure RWKV scheduler backend")
        return False
    except Exception:
        logger.exception("failed to configure RWKV scheduler backend")
        return False


def embedded_rwkv_model_path() -> Path | None:
    return _embedded_rwkv_model_file(_rwkv_model())


def _embedded_rwkv_model_file(model: str) -> Path | None:
    from aqt.rwkv_model import RWKV_MODEL_FILES

    path = Path(__file__).parent / "rwkv_inference" / RWKV_MODEL_FILES[model]
    return path if path.exists() else None


def update_reviewer_scheduling_states(
    states: SchedulingStates,
    reviewer: object,
    card: object,
) -> SchedulingStates:
    """Apply desktop RWKV predictions before answer buttons are rendered."""

    with rwkv_trace.span(
        "scheduling_states",
        card_id=_card_id(card),
        gen=_reviewer_backend_state_generation(),
        uncached_requests=0,
    ):
        return _update_reviewer_scheduling_states(states, reviewer, card)


def _update_reviewer_scheduling_states(
    states: SchedulingStates,
    reviewer: object,
    card: object,
) -> SchedulingStates:

    # A card may be presented again after answering or undoing it. A redraw of
    # the same presentation, however, can retain its already-rendered states.
    if _current_reviewer_prediction(reviewer, card) is None and hasattr(
        reviewer, _REVIEWER_PREDICTION_ATTR
    ):
        delattr(reviewer, _REVIEWER_PREDICTION_ATTR)

    backend = _reviewer_backend
    if backend is None:
        return states

    try:
        curve_enabled = rwkv_review_enabled(reviewer, card)
        review_active = rwkv_review_active(reviewer, card)
        if review_active and not _reviewer_backend_ready_for_review(reviewer):
            logger.debug(
                "RWKV scheduling prediction skipped: resident state unavailable"
            )
            return states

        with _try_reviewer_backend_prediction_access(
            expected_backend=backend,
        ) as current_backend:
            if current_backend is None:
                logger.debug("RWKV scheduling prediction skipped: backend busy")
                return states
            if review_active and not _reviewer_backend_warmed_up(reviewer):
                logger.debug(
                    "RWKV scheduling prediction skipped: state changed before access"
                )
                return states
            state_generation = _reviewer_backend_state_generation(current_backend)
            if curve_enabled:
                predict_curve = getattr(
                    current_backend,
                    "predict_review_curve",
                    None,
                )
                predict_curve_uncached = getattr(
                    current_backend,
                    "predict_review_uncached",
                    None,
                )
                prediction = (
                    predict_curve(reviewer=reviewer, card=card)
                    if callable(predict_curve)
                    else (
                        predict_curve_uncached(reviewer=reviewer, card=card)
                        if callable(predict_curve_uncached)
                        else current_backend.predict_review(
                            reviewer=reviewer,
                            card=card,
                        )
                    )
                )
            else:
                predict_retrievability = getattr(
                    current_backend,
                    "predict_review_retrievability",
                    None,
                )
                prediction = (
                    predict_retrievability(reviewer=reviewer, card=card)
                    if callable(predict_retrievability)
                    else current_backend.predict_review(reviewer=reviewer, card=card)
                )
            if prediction is None:
                return states

            with _reviewer_backend_state_lock:
                if (
                    _reviewer_backend is not current_backend
                    or _reviewer_backend_state_generation(current_backend)
                    != state_generation
                    or review_active
                    and not _reviewer_backend_warmed_up(reviewer)
                ):
                    logger.debug(
                        "RWKV scheduling prediction discarded: backend state changed"
                    )
                    return states
                _validate_prediction(prediction)
                has_interval_overrides = _has_interval_overrides(
                    prediction.interval_overrides
                )
                updated_states = states
                if curve_enabled and has_interval_overrides:
                    updated_states = rwkv_curve_scheduling_states(
                        reviewer,
                        card,
                        states,
                        prediction.interval_overrides,
                        prediction.s90_overrides,
                    )
                _store_reviewer_prediction(
                    reviewer,
                    card,
                    prediction,
                    review_enabled=review_active,
                    interval_override_used=curve_enabled and has_interval_overrides,
                )
                return updated_states
    except Exception:
        logger.exception("RWKV scheduling prediction failed")

    return states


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
            if (card_id := _valid_card_id(value)) is not None
        )
    )
    if require_no_preset_overlay and _fsrs_preset_overlay_has_routing_rules(reviewer):
        return None

    mutation_context = _capture_reviewer_backend_mutation_context(reviewer)
    if mutation_context is None:
        return None
    warmup_key = _reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None
    with _reviewer_backend_state_lock:
        if (
            not _reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            )
            or warmup_key in _reviewer_backend_warmup_pending_generations
            or warmup_key not in _reviewer_backend_warmup_states
        ):
            return None
        warmup_generation = _reviewer_backend_warmup_generations.get(warmup_key, 0)

    historical_card_ids = _historical_rwkv_card_ids(reviewer, valid_card_ids)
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
        previous_undo_counter=_current_undo_counter(reviewer),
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
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation requires canonical recovery",
            expected_mutation_context=mutation_context,
        )
        logger.debug("RWKV collection mutation reconciliation skipped: %s", error)
        return False
    except Exception:
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="collection mutation reconciliation failed",
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV collection mutation reconciliation failed")
        return False
    finally:
        for card_id in reconciliation.card_ids:
            try:
                _set_rwkv_card_info_score(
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
    col = _collection(reviewer)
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
        and _fsrs_preset_overlay_has_routing_rules(reviewer)
    ):
        raise _RwkvGradeNowReconciliationUnavailable(
            "mutation routing became ambiguous"
        )

    current_historical_card_ids = _historical_rwkv_card_ids(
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

    _refresh_resolved_fsrs_preset_ids(reviewer, reconciliation.card_ids)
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

    with _reviewer_backend_execution_lock:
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
    _mark_reviewer_backend_identity_unknown(
        reconciliation.reviewer,
        reason="historical cards removed",
        expected_mutation_context=reconciliation.mutation_context,
    )
    with _reviewer_backend_state_lock:
        warmup_generation = _reviewer_backend_warmup_generations.get(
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
    counter = _current_undo_counter(reconciliation.reviewer)
    if (
        counter is None
        or reconciliation.previous_undo_counter is None
        or counter == reconciliation.previous_undo_counter
    ):
        return
    _rwkv_collection_mutation_redo_entries.clear()
    _append_bounded_collection_mutation_entry(
        _rwkv_collection_mutation_undo_entries,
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
    with _reviewer_backend_state_lock:
        return (
            _reviewer_backend_mutation_context_is_current(
                reconciliation.mutation_context,
                reviewer,
            )
            and _reviewer_backend_warmup_key(reviewer) == reconciliation.warmup_key
            and _reviewer_backend_warmup_generations.get(
                reconciliation.warmup_key,
                0,
            )
            == reconciliation.warmup_generation
            and reconciliation.warmup_key
            not in _reviewer_backend_warmup_pending_generations
            and reconciliation.warmup_key in _reviewer_backend_warmup_states
        )


def _rwkv_collection_mutation_card_ids(
    reviewer: object,
    *,
    card_ids: Sequence[int],
    note_ids: Sequence[int],
) -> tuple[int, ...] | None:
    valid_card_ids = [
        card_id for value in card_ids if (card_id := _valid_card_id(value)) is not None
    ]
    valid_note_ids = [
        note_id for value in note_ids if (note_id := _valid_card_id(value)) is not None
    ]
    if valid_note_ids:
        col = _collection(reviewer)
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
                if (card_id := _valid_card_id(value)) is not None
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

    col = _collection(reviewer)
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
        _resolved_fsrs_preset_ids(reviewer, valid_card_ids)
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
            preset_id=_preset_id(reviewer, card_id, deck_id),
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
            if (card_id := _valid_card_id(value)) is not None
        )
    )
    if not valid_card_ids:
        return None

    mutation_context = _capture_reviewer_backend_mutation_context(reviewer)
    if mutation_context is None:
        return None
    backend = mutation_context.backend
    if not any(
        callable(getattr(backend, method, None))
        for method in ("review_inputs_answered", "review_input_answered")
    ):
        return None

    warmup_key = _reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None
    with _reviewer_backend_state_lock:
        if (
            not _reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            )
            or warmup_key in _reviewer_backend_warmup_pending_generations
            or warmup_key not in _reviewer_backend_warmup_states
        ):
            return None
        warmup_generation = _reviewer_backend_warmup_generations.get(warmup_key, 0)

    col = _collection(reviewer)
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

        history_rows, _ignored = _historical_rwkv_replay_rows(
            reviewer,
            deck_id=None,
            card_ids=valid_card_ids,
            ignored_review_ids=frozenset(
                _rwkv_state_cache_ignored_review_ids(
                    _read_rwkv_state_cache_metadata(reviewer)
                )
            ),
        )
        histories_by_card_id = _rwkv_grade_now_card_histories(history_rows)
        identities_by_card_id: dict[int, RwkvReviewIdentity] = {}
        for card_id in valid_card_ids:
            identity = rwkv_review_identity(reviewer, get_card(card_id))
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
            previous_undo_counter=_current_undo_counter(reviewer),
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
        with _reviewer_backend_execution_lock:
            if not _rwkv_grade_now_reconciliation_is_current(reconciliation):
                raise _RwkvGradeNowReconciliationUnavailable(
                    "resident state changed while grading"
                )
            review_inputs_answered = getattr(
                mutation_context.backend,
                "review_inputs_answered",
                None,
            )
            _drop_reviewer_backend_revalidation_candidates(mutation_context.backend)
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
                _mark_reviewer_backend_identity_unknown(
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
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="Grade Now requires canonical recovery",
            expected_mutation_context=mutation_context,
        )
        logger.debug("RWKV Grade Now reconciliation skipped: %s", error)
        return False
    except Exception:
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="Grade Now reconciliation failed",
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV Grade Now reconciliation failed")
        return False
    finally:
        for card_id in reconciliation.card_ids:
            try:
                _set_rwkv_card_info_score(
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
    with _reviewer_backend_state_lock:
        return (
            _reviewer_backend_mutation_context_is_current(
                reconciliation.mutation_context,
                reviewer,
            )
            and _reviewer_backend_warmup_key(reviewer) == reconciliation.warmup_key
            and _reviewer_backend_warmup_generations.get(
                reconciliation.warmup_key,
                0,
            )
            == reconciliation.warmup_generation
            and reconciliation.warmup_key
            not in _reviewer_backend_warmup_pending_generations
            and reconciliation.warmup_key in _reviewer_backend_warmup_states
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
    col = _collection(reviewer)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        raise _RwkvGradeNowReconciliationUnavailable("graded cards cannot be reloaded")

    _invalidate_resolved_preset_id_cache(
        reviewer,
        card_ids=reconciliation.card_ids,
    )
    identities_by_card_id: dict[int, RwkvReviewIdentity] = {}
    for card_id in reconciliation.card_ids:
        identity = rwkv_review_identity(reviewer, get_card(card_id))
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

    timing = _timing_today(reconciliation.reviewer)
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
        db = getattr(_collection(reviewer), "db", None)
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


def invalidate_reviewer_answer_state(reviewer: object) -> None:
    """Discard derived data after an interrupted post-commit answer update."""

    _invalidate_reviewer_backend_state(reviewer, reason="answer update failed")
    # Reject in-flight scores based on the old state and require a rebuild
    # before the next selection, even with precomputation enabled.
    _invalidate_rwkv_review_input_caches(getattr(reviewer, "mw"))


def record_reviewer_answer(
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    """Update desktop RWKV state after a real review has been answered.

    This serializes with prediction work and must run on a background worker.
    """

    with rwkv_trace.span("state_advance", card_id=_card_id(card)):
        _record_reviewer_answer(reviewer, card, ease)


def _record_reviewer_answer(
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    card_id = _card_id(card)
    collection_backend = getattr(_collection(reviewer), "_backend", None)
    mutation_context: _ReviewerBackendMutationContext | None = None
    try:
        mutation_context = _capture_reviewer_backend_mutation_context(reviewer)
        if mutation_context is None:
            rwkv_trace.event(
                "state_advance_skipped", card_id=card_id, reason="no mutation context"
            )
            return
        backend = mutation_context.backend
        collection_backend = mutation_context.collection_backend
        if not _reviewer_backend_mutation_context_is_current(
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

        if _reviewer_backend_warmup_pending(reviewer):
            _invalidate_reviewer_backend_state(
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
        with _reviewer_backend_execution_lock:
            rwkv_trace.annotate(lock_wait_ms=rwkv_trace.ms_since(lock_wait_start))
            if not _reviewer_backend_mutation_context_is_current(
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
            if _reviewer_backend_warmup_pending(reviewer):
                _invalidate_reviewer_backend_state(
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
            if rwkv_review_active(
                reviewer, card
            ) and not _reviewer_backend_ready_for_review(reviewer):
                # The answer is already in the collection. Restoring now can
                # replay it from the review log, so applying it again below
                # would advance the recurrent state twice. Leave the state
                # cold and let the next cache preparation replay it once.
                _invalidate_reviewer_backend_state(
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
            if not _reviewer_backend_mutation_context_is_current(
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
            if card_id is not None and _latest_answer_excluded_from_rwkv_replay(
                reviewer, card_id
            ):
                _mark_reviewer_backend_identity_unknown(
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
                _invalidate_reviewer_backend_state(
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
            _drop_reviewer_backend_revalidation_candidates(backend)
            if card_id is not None and replay_preset_id is not None:
                live_identity = rwkv_review_identity(reviewer, card)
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
                    _REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR,
                    _RwkvAnswerPresetOverride(card_id, ease, replay_preset_id),
                )
            calibration_start = time.perf_counter()
            calibration_prediction = _rwkv_answer_calibration_prediction(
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
            if not _reviewer_backend_mutation_context_is_current(
                mutation_context,
                reviewer,
            ):
                rwkv_trace.annotate(bookkeeping_skipped="backend context changed")
                logger.debug("RWKV answer bookkeeping skipped: backend context changed")
                return
            if calibration_prediction is not None:
                _record_rwkv_answer_calibration_prediction(
                    reviewer,
                    card,
                    calibration_prediction,
                )
            _mark_reviewer_backend_identity_unknown(
                reviewer,
                reason="review answered",
                expected_mutation_context=mutation_context,
            )
            if card_id is not None:
                _invalidate_resolved_preset_id_cache(reviewer, card_ids=[card_id])
    except Exception:
        _invalidate_reviewer_backend_state(
            reviewer,
            reason="review answer update failed",
            preserve_cold_fallback=True,
            expected_mutation_context=mutation_context,
        )
        logger.exception("RWKV review state update failed")
    finally:
        if hasattr(reviewer, _REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR):
            delattr(reviewer, _REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR)
        if card_id is not None:
            try:
                _set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    None,
                    collection_backend=collection_backend,
                )
            except Exception:
                logger.exception("failed to clear answered card RWKV info score")
        pending = getattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
        if isinstance(pending, _RwkvPendingAnswerState) and pending.card_id == _card_id(
            card
        ):
            if pending.ease == ease:
                synthetic_states = getattr(
                    reviewer,
                    _REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
                    None,
                )
                if not isinstance(synthetic_states, dict):
                    synthetic_states = {}
                    setattr(
                        reviewer,
                        _REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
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
            delattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR)


def _rwkv_live_answer_canonical_recovery_reason(
    reviewer: object,
    card: object,
    ease: int,
) -> str | None:
    card_id = _card_id(card)
    if card_id is None:
        return "review answer card identity is unavailable"

    pending = getattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    review_input = (
        pending.review_input
        if isinstance(pending, _RwkvPendingAnswerState)
        and pending.card_id == card_id
        and pending.ease == ease
        else _rwkv_answer_input(reviewer, card, ease)
    )
    if review_input is None:
        return "review answer input is unavailable"

    if review_input.card_type == int(RwkvReviewState.LEARN_START):
        db = getattr(_collection(reviewer), "db", None)
        if not callable(getattr(db, "all", None)):
            return "review answer history cannot be verified"
        rows = _historical_rwkv_review_rows(reviewer, card_ids=[card_id])
        if len(rows) > 1:
            key = _reviewer_backend_warmup_key(reviewer)
            with _reviewer_backend_state_lock:
                prepared_after = (
                    _reviewer_backend_prepared_learning_restarts.get(key, {}).get(
                        card_id
                    )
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

    if not _fsrs_preset_overlay_has_known_routing_rules(reviewer):
        return None

    col = _collection(reviewer)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        return "review answer identity cannot be reloaded"
    _invalidate_resolved_preset_id_cache(reviewer, card_ids=[card_id])
    try:
        current_identity = rwkv_review_identity(reviewer, get_card(card_id))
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
    if not _fsrs_preset_overlay_has_known_routing_rules(
        reviewer
    ) or not _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer):
        return None

    started = time.monotonic()
    try:
        rules = [
            rule
            for rule in _historical_preset_rules(reviewer, card_id=card_id)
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
                return _stable_preset_id(str(replay_preset))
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
    db = getattr(_collection(reviewer), "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return None
    try:
        rows = all_rows(
            f"""
select id, cid, 0, 0, ease, 0, type, cast(ivl as integer), cast(factor as integer)
from revlog
where cid = ?1
  and {_rwkv_historical_answer_sql_condition()}
  and id > coalesce((select max(id) from revlog where cid = ?2 and type = 4 and ease = 0 and factor = 0), 0)
  and id > coalesce((select {_rwkv_history_reset_after_sql()} from cards c where c.id = ?1), 0)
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

    with rwkv_trace.span("answered_card_queue_patch", card_id=_card_id(card)):
        _refresh_answered_card_queue_score(reviewer, card)


def _refresh_answered_card_queue_score(
    reviewer: object,
    card: object,
) -> None:
    # The native queue keeps one score map and can reuse it in a subdeck.
    deck_id = next(iter(_rwkv_review_queue_score_maps), None)
    card_id = _card_id(card)
    if deck_id is None or card_id is None:
        return
    selected_deck_id = _current_deck_id(reviewer)
    if (
        selected_deck_id != deck_id
        and selected_deck_id not in _rwkv_review_deck_scope_key(reviewer, deck_id)
    ):
        return

    existing_scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if existing_scores is None:
        return

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and _rwkv_review_instant_order_enabled(deck_config)
    ):
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return

    try:
        score_result = _rwkv_review_queue_score_result(
            reviewer=reviewer,
            card_ids=[card_id],
            batch_size=_rwkv_review_batch_size(deck_config),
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

    if _patch_answered_card_rwkv_review_queue_score(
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
    existing_target_retentions = _rwkv_review_queue_target_map_for_deck(
        reviewer,
        deck_id,
    )
    updated_target_retentions = dict(existing_target_retentions or {})
    if updated_target_retention is None:
        updated_target_retentions.pop(card_id, None)
    else:
        updated_target_retentions[card_id] = updated_target_retention
    _set_rwkv_review_queue_scores(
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

    deck_id = _deck_id(card)
    current_deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        deck_id = current_deck_id
    if deck_id is None:
        deck_id = 0

    existing_scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if (
        existing_scores is None
        and current_deck_id is not None
        and current_deck_id != deck_id
    ):
        current_deck_scores = _rwkv_review_queue_score_map_for_deck(
            reviewer,
            current_deck_id,
        )
        if current_deck_scores is not None:
            deck_id = current_deck_id
            existing_scores = current_deck_scores
    scores = sorted(existing_scores.items()) if existing_scores is not None else []
    _set_rwkv_review_queue_scores(
        reviewer,
        deck_id,
        scores,
        target_retentions_by_card_id=_rwkv_review_queue_target_map_for_deck(
            reviewer,
            deck_id,
        ),
    )


def _prepare_current_deck_review_queue_scores(
    reviewer: object,
    *,
    reason: str,
    allow_historical_rebuild: bool = True,
) -> bool:
    deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        _clear_rwkv_review_queue_scores(reviewer)
        return True

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and _rwkv_review_instant_order_enabled(deck_config)
    ):
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return True

    return _prepare_rwkv_review_scores_for_deck(
        reviewer=reviewer,
        deck_id=deck_id,
        deck_config=deck_config,
        reason=reason,
        allow_historical_rebuild=allow_historical_rebuild,
    )


def prepare_current_deck_review_queue_scores(
    mw: object,
    *,
    reason: str = "deck counts",
) -> bool:
    """Prepare transient RWKV review scores before deck counts are queried.

    This path may restore a valid local cache, but historical recovery is
    scheduled separately so an ordinary count query cannot monopolize the
    collection worker for a full replay. Return False if scoring is busy and
    the caller should retry.
    """

    return _prepare_current_deck_review_queue_scores(
        SimpleNamespace(mw=mw),
        reason=reason,
        allow_historical_rebuild=False,
    )


@contextmanager
def review_queue_scores_for_session_preview(
    mw: object,
    deck_id: int,
    *,
    instant_order: bool,
    new_gather_priority: int | None = None,
) -> Iterator[bool]:
    """Install RWKV review scores for ``deck_id`` while a Session Preview runs.

    The Rust queue builder reads one in-memory score slot, normally filled by
    the reviewer or overview. Wait for resident state before scoring the deck
    and hold prediction access until the preview has consumed the scores.
    """

    if not instant_order:
        yield True
        return

    reviewer = SimpleNamespace(mw=mw)
    collection = _collection(reviewer)
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict) or collection is None:
        raise RuntimeError("RWKV preview deck is unavailable")

    if new_gather_priority is not None:
        deck_config = {**deck_config, "newCardGatherPriority": new_gather_priority}

    if not _rwkv_resident_state_ready(mw):
        if rwkv_state_declined(mw) or getattr(
            mw, "_rwkv_state_cache_recovery_failed", False
        ):
            raise RuntimeError("RWKV state is unavailable")

        def notify(ready: bool) -> None:
            if _collection(reviewer) is collection:
                setattr(mw, "_rwkv_preview_waiting_for_collection", None)
                getattr(mw, "rwkv_preview_state_finished").emit()

        def prepare() -> None:
            if _collection(reviewer) is not collection:
                return
            if _rwkv_resident_state_ready(mw) or rwkv_state_declined(mw):
                notify(True)
            elif (
                getattr(mw, "_rwkv_preview_waiting_for_collection", None)
                is not collection
            ):
                setattr(mw, "_rwkv_preview_waiting_for_collection", collection)
                build_rwkv_state_cache_with_progress(
                    mw, recovery_reason="session preview", on_done=notify
                )

        # Return the HTTP worker immediately. Open previews subscribe on mount,
        # so completing a shared build can wake every dialog without polling.
        getattr(mw, "taskman").run_on_main(prepare)
        yield False
        return

    with _try_reviewer_backend_prediction_access(wait_for_access=True) as backend:
        if backend is None or _collection(reviewer) is not collection:
            raise RuntimeError("RWKV preview state is unavailable")
        try:
            work = _prepare_rwkv_queue_order_work_for_deck(
                reviewer,
                deck_id,
                deck_config,
                reason="session preview",
                exact_order=True,
                wait_for_backend=True,
            )
            if work is None:
                raise RuntimeError("RWKV preview inputs are unavailable")
            result = score_reviewer_queue_order_async_work(work, wait_for_backend=True)
            if not install_reviewer_queue_order_async_result(
                reviewer, result, wait_for_backend=True
            ):
                raise RuntimeError("RWKV preview scores are no longer current")
            yield True
        finally:
            current_deck_id = _current_deck_id(reviewer)
            if (
                _collection(reviewer) is collection
                and current_deck_id is not None
                and current_deck_id != deck_id
            ):
                try:
                    scores = _rwkv_review_queue_score_map_for_deck(
                        reviewer, current_deck_id
                    )
                    if scores is not None:
                        _set_rwkv_review_queue_scores(
                            reviewer,
                            current_deck_id,
                            sorted(scores.items()),
                            target_retentions_by_card_id=(
                                _rwkv_review_queue_target_map_for_deck(
                                    reviewer, current_deck_id
                                )
                            ),
                            fresh_for_backend_state=False,
                        )
                except Exception:
                    logger.exception("RWKV session preview score restore failed")


def prepare_reviewer_queue_order(reviewer: object) -> None:
    """Prepare transient RWKV review ordering scores for the current deck."""

    required_generation = _reviewer_queue_order_refresh_required_generation(reviewer)
    settled = _prepare_current_deck_review_queue_scores(reviewer, reason="review queue")
    if settled and required_generation is not None:
        _clear_reviewer_queue_order_refresh_required(
            reviewer,
            through_generation=required_generation,
        )


def prepare_reviewer_queue_order_async_work(
    reviewer: object,
    *,
    reason: str = "review queue",
    wait_for_backend: bool = False,
) -> RwkvReviewQueueOrderAsyncWork | None:
    """Build immutable RWKV queue scoring work while holding collection access.

    The returned work can be scored on a non-collection worker. Installation must
    still validate the backend state generation before replacing queue scores.
    """

    deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        _clear_rwkv_review_queue_scores(reviewer)
        return None

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and _rwkv_review_instant_order_enabled(deck_config)
    ):
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None

    return _prepare_rwkv_queue_order_work_for_deck(
        reviewer,
        deck_id,
        deck_config,
        reason=reason,
        exact_order=not _rwkv_review_precompute_next_card(deck_config),
        wait_for_backend=wait_for_backend,
    )


def _prepare_rwkv_queue_order_work_for_deck(
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    *,
    reason: str,
    exact_order: bool,
    wait_for_backend: bool,
) -> RwkvReviewQueueOrderAsyncWork | None:
    start = time.monotonic()
    rwkv_trace.annotate(deck_id=deck_id, exact_order=exact_order)
    if _reviewer_backend is None:
        configure_start = time.monotonic()
        configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV async %s backend configure finished: deck_id=%s backend=%s "
            "elapsed_ms=%.1f",
            reason,
            deck_id,
            type(_reviewer_backend).__name__ if _reviewer_backend is not None else None,
            (time.monotonic() - configure_start) * 1000,
        )
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        backend_assignment_generation = _reviewer_backend_assignment_generation
    if backend is None:
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None

    if not callable(getattr(backend, "cached_review_input_predictions", None)):
        logger.debug(
            "RWKV async %s scoring skipped: deck_id=%s input_scoring=False",
            reason,
            deck_id,
        )
        return None

    try:
        warmup_start = time.monotonic()
        warmed_up = _prepare_reviewer_backend_for_review(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        with _reviewer_backend_state_lock:
            backend_is_current = (
                _reviewer_backend is backend
                and _reviewer_backend_assignment_generation
                == backend_assignment_generation
            )
        if not warmed_up or not backend_is_current:
            _clear_rwkv_review_queue_scores(reviewer, deck_id)
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s warmed_up=%s "
                "backend_current=%s warmup_elapsed_ms=%.1f",
                reason,
                deck_id,
                warmed_up,
                backend_is_current,
                warmup_elapsed_ms,
            )
            return None

        batch_size = _rwkv_review_batch_size(deck_config)
        state_generation = _reviewer_backend_state_generation(backend)
        context = _rwkv_review_queue_context(reviewer, deck_id)
        if context is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s queue_context=False",
                reason,
                deck_id,
            )
            return None
        if not exact_order:
            candidate_work = _candidate_refreshed_rwkv_review_queue_async_work(
                reviewer=reviewer,
                deck_id=deck_id,
                deck_config=deck_config,
                reason=reason,
                batch_size=batch_size,
                state_generation=state_generation,
                backend_assignment_generation=backend_assignment_generation,
                context=context,
                warmup_elapsed_ms=warmup_elapsed_ms,
                start=start,
                expected_backend=backend,
                wait_for_backend=wait_for_backend,
            )
            if candidate_work is not None:
                rwkv_trace.annotate(row_source="candidate_refresh")
                return candidate_work

        input_build = _rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size_override=batch_size,
            include_new_cards=_new_gather_uses_retrievability(deck_config),
            use_cache=not exact_order,
        )
        if input_build is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s deck_input_build=False",
                reason,
                deck_id,
            )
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
            fresh_for_backend_state=True,
            expected_backend=backend,
            wait_for_backend=wait_for_backend,
        )
    except Exception:
        logger.exception("RWKV async %s scoring preparation failed", reason)
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return None


def score_reviewer_queue_order_async_work(
    work: RwkvReviewQueueOrderAsyncWork,
    *,
    wait_for_backend: bool = False,
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncResult:
    if not _rwkv_review_queue_async_collection_is_current(work):
        return _aborted_reviewer_queue_order_async_result(work)
    with _try_reviewer_backend_prediction_access(
        expected_backend=work.backend,
        expected_backend_assignment_generation=(work.backend_assignment_generation),
        expected_state_generation=work.state_generation,
        expected_resident_state_key=work.resident_state_key,
        expected_resident_state_generation=work.resident_state_generation,
        wait_for_access=wait_for_backend,
        raise_on_busy=raise_on_busy,
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s scoring skipped: deck_id=%s backend busy or stale",
                work.reason,
                work.deck_id,
            )
            return _aborted_reviewer_queue_order_async_result(work)
        result = _score_reviewer_queue_order_async_work_with_backend(work, backend)
        if not _reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(work.backend_assignment_generation),
            expected_state_generation=work.state_generation,
            expected_resident_state_key=work.resident_state_key,
            expected_resident_state_generation=work.resident_state_generation,
        ) or not _rwkv_review_queue_async_collection_is_current(work):
            return _aborted_reviewer_queue_order_async_result(work)
        return result


def _rwkv_review_queue_async_collection_is_current(
    work: RwkvReviewQueueOrderAsyncWork | RwkvReviewQueueOrderAsyncResult,
) -> bool:
    collection_owner = getattr(work, "collection_owner", None)
    collection = getattr(work, "collection", None)
    collection_backend = getattr(work, "collection_backend", None)
    if collection_owner is None and collection is None and collection_backend is None:
        return True
    return (
        collection_owner is not None
        and getattr(collection_owner, "col", None) is collection
        and getattr(collection, "_backend", None) is collection_backend
    )


def _score_reviewer_queue_order_async_work_with_backend(
    work: RwkvReviewQueueOrderAsyncWork,
    backend: RwkvReviewerBackend,
) -> RwkvReviewQueueOrderAsyncResult:
    def work_is_current() -> bool:
        return _reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=(work.backend_assignment_generation),
            expected_state_generation=work.state_generation,
            expected_resident_state_key=work.resident_state_key,
            expected_resident_state_generation=work.resident_state_generation,
        ) and _rwkv_review_queue_async_collection_is_current(work)

    start = time.monotonic()
    predictions = list(work.predictions)
    requests_by_index = list(work.requests_by_index)
    resident_inputs_by_index = list(work.resident_inputs_by_index)
    if resident_inputs_by_index:
        if _reviewer_backend_state_generation(backend) == work.state_generation:
            resident_predictions = _predict_retrievability_inputs_from_warm_up_uncached(
                [review_input for _, review_input in resident_inputs_by_index],
                backend=backend,
            )
            if not work_is_current():
                return _aborted_reviewer_queue_order_async_result(work)
            if len(resident_predictions) != len(resident_inputs_by_index):
                raise ValueError("RWKV resident prediction count mismatch")
            for (index, _), prediction in zip(
                resident_inputs_by_index,
                resident_predictions,
                strict=True,
            ):
                predictions[index] = prediction
        else:
            logger.debug(
                "RWKV async %s resident scoring aborted after state advance: "
                "deck_id=%s state_generation=%s current_generation=%s",
                work.reason,
                work.deck_id,
                work.state_generation,
                _reviewer_backend_state_generation(backend),
            )

    runtime_batch_size = min(
        _rwkv_retrievability_batch_size(work.batch_size),
        _MIN_RWKV_REVIEW_BATCH_SIZE,
    )
    for missing_offset in range(0, len(requests_by_index), runtime_batch_size):
        if _reviewer_backend_state_generation(backend) != work.state_generation:
            logger.debug(
                "RWKV async %s scoring aborted after state advance: deck_id=%s "
                "missing_offset=%s state_generation=%s current_generation=%s",
                work.reason,
                work.deck_id,
                missing_offset,
                work.state_generation,
                _reviewer_backend_state_generation(backend),
            )
            break

        batch_requests_by_index = requests_by_index[
            missing_offset : missing_offset + runtime_batch_size
        ]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV async review input runtime batch started: deck_id=%s "
            "missing_offset=%s size=%s batch_size=%s configured_batch_size=%s "
            "cache_hits=%s",
            work.deck_id,
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            work.batch_size,
            work.cache_hits,
        )
        batch_predictions = _predict_retrievability_requests_uncached(
            [request for _, request in batch_requests_by_index],
            backend=backend,
        )
        if not work_is_current():
            return _aborted_reviewer_queue_order_async_result(work)
        batch_predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        if len(batch_predictions) != len(batch_requests_by_index):
            raise ValueError("RWKV batch prediction count mismatch")

        for (index, _), prediction in zip(
            batch_requests_by_index,
            batch_predictions,
            strict=True,
        ):
            predictions[index] = prediction
        logger.debug(
            "RWKV async review input runtime batch processed: deck_id=%s "
            "missing_offset=%s size=%s batch_size=%s configured_batch_size=%s "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            work.deck_id,
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            work.batch_size,
            batch_predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    scores = _scores_from_input_predictions(
        work.inputs_by_card_id,
        predictions,
    )
    if work.fresh_for_backend_state and len(scores) != len(work.inputs_by_card_id):
        logger.warning(
            "RWKV %s scores incomplete: deck_id=%s scored=%s expected=%s",
            work.reason,
            work.deck_id,
            len(scores),
            len(work.inputs_by_card_id),
        )
        return _aborted_reviewer_queue_order_async_result(work)
    target_retentions_by_card_id = (
        _rwkv_review_input_build_target_retentions_by_card_id(work.input_build)
    )
    if work.existing_scores is not None:
        fresh_scores_by_card_id = dict(scores)
        merged_scores = dict(work.existing_scores)
        for card_id in work.candidate_card_ids:
            if card_id in fresh_scores_by_card_id:
                merged_scores[card_id] = fresh_scores_by_card_id[card_id]
            else:
                merged_scores.pop(card_id, None)
        scores = sorted(merged_scores.items())

        merged_target_retentions = (
            dict(work.existing_target_retentions)
            if work.existing_target_retentions is not None
            else {}
        )
        for card_id in work.candidate_card_ids:
            target_retention = target_retentions_by_card_id.get(card_id)
            if target_retention is not None and card_id in fresh_scores_by_card_id:
                merged_target_retentions[card_id] = target_retention
            else:
                merged_target_retentions.pop(card_id, None)
        target_retentions_by_card_id = merged_target_retentions

    score_elapsed_ms = (time.monotonic() - start) * 1000
    logger.debug(
        "RWKV async %s inputs scored: deck_id=%s searched=%s loaded=%s "
        "with_state=%s enabled=%s inputs=%s scored=%s deck_configs=%s "
        "batch_size=%s cache_hits=%s runtime_requests=%s load_elapsed_ms=%.1f "
        "candidate_elapsed_ms=%.1f prediction_elapsed_ms=%.1f",
        work.reason,
        work.deck_id,
        work.input_build.searched_rows,
        work.input_build.parsed_cards,
        work.input_build.cards_with_state,
        work.input_build.eligible_cards,
        len(work.inputs_by_card_id),
        len(scores),
        work.input_build.deck_configs,
        work.batch_size,
        work.cache_hits,
        len(work.requests_by_index) + len(work.resident_inputs_by_index),
        work.input_build.load_elapsed_ms,
        work.input_build.candidate_elapsed_ms,
        score_elapsed_ms,
    )
    return RwkvReviewQueueOrderAsyncResult(
        context=work.context,
        deck_id=work.deck_id,
        reason=work.reason,
        state_generation=work.state_generation,
        scores=tuple(scores),
        input_build=work.input_build,
        cache_hits=work.cache_hits,
        runtime_requests=len(work.requests_by_index)
        + len(work.resident_inputs_by_index),
        warmup_elapsed_ms=work.warmup_elapsed_ms,
        build_elapsed_ms=work.build_elapsed_ms,
        score_elapsed_ms=score_elapsed_ms,
        prediction_cache_entries=tuple(
            (review_input, prediction)
            for (_, review_input), prediction in zip(
                work.inputs_by_card_id,
                predictions,
                strict=True,
            )
        ),
        target_retentions_by_card_id=target_retentions_by_card_id,
        existing_scores=work.existing_scores,
        existing_target_retentions=work.existing_target_retentions,
        candidate_card_ids=work.candidate_card_ids,
        fresh_for_backend_state=work.fresh_for_backend_state,
        backend=backend,
        backend_assignment_generation=work.backend_assignment_generation,
        collection_owner=work.collection_owner,
        collection=work.collection,
        collection_backend=work.collection_backend,
        resident_state_key=work.resident_state_key,
        resident_state_generation=work.resident_state_generation,
    )


def _aborted_reviewer_queue_order_async_result(
    work: RwkvReviewQueueOrderAsyncWork,
) -> RwkvReviewQueueOrderAsyncResult:
    return RwkvReviewQueueOrderAsyncResult(
        context=work.context,
        deck_id=work.deck_id,
        reason=work.reason,
        state_generation=-1,
        scores=(),
        input_build=work.input_build,
        cache_hits=work.cache_hits,
        runtime_requests=0,
        warmup_elapsed_ms=work.warmup_elapsed_ms,
        build_elapsed_ms=work.build_elapsed_ms,
        score_elapsed_ms=0.0,
        existing_scores=work.existing_scores,
        existing_target_retentions=work.existing_target_retentions,
        candidate_card_ids=work.candidate_card_ids,
        fresh_for_backend_state=work.fresh_for_backend_state,
        backend=work.backend,
        backend_assignment_generation=work.backend_assignment_generation,
        collection_owner=work.collection_owner,
        collection=work.collection,
        collection_backend=work.collection_backend,
        resident_state_key=work.resident_state_key,
        resident_state_generation=work.resident_state_generation,
    )


def install_reviewer_queue_order_async_result(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
    *,
    wait_for_backend: bool = False,
) -> bool:
    if not _rwkv_review_queue_async_collection_is_current(result):
        rwkv_trace.annotate(reject_reason="collection changed")
        return False
    with _try_reviewer_backend_prediction_access(
        expected_backend=result.backend,
        expected_backend_assignment_generation=(result.backend_assignment_generation),
        expected_state_generation=result.state_generation,
        expected_resident_state_key=result.resident_state_key,
        expected_resident_state_generation=result.resident_state_generation,
        wait_for_access=wait_for_backend,
        wait_timeout_seconds=(
            None if wait_for_backend else _RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS
        ),
    ) as backend:
        if backend is None:
            rwkv_trace.annotate(reject_reason="backend busy or stale")
            return False
        if not _rwkv_review_queue_order_async_result_is_current(
            reviewer,
            result,
        ):
            return False

        if not _cache_reviewer_queue_order_async_result_predictions(result):
            rwkv_trace.annotate(reject_reason="prediction cache install failed")
            return False
        if _rwkv_review_queue_context(reviewer, result.deck_id) != result.context:
            logger.debug(
                "RWKV async %s scores discarded after queue context changed "
                "during cache install: deck_id=%s",
                result.reason,
                result.deck_id,
            )
            rwkv_trace.annotate(reject_reason="queue context changed")
            return False

        def result_is_current() -> bool:
            return (
                _reviewer_backend_prediction_access_is_current(
                    backend,
                    expected_backend_assignment_generation=(
                        result.backend_assignment_generation
                    ),
                    expected_state_generation=result.state_generation,
                    expected_resident_state_key=result.resident_state_key,
                    expected_resident_state_generation=(
                        result.resident_state_generation
                    ),
                )
                and _rwkv_review_queue_context_epochs_are_current(result.context)
                and _rwkv_review_queue_async_collection_is_current(result)
            )

        set_start = time.monotonic()
        set_trace_start = time.perf_counter()
        if not result_is_current():
            rwkv_trace.annotate(reject_reason="not current before set")
            return False
        if not _set_rwkv_review_queue_scores(
            reviewer,
            result.deck_id,
            result.scores,
            target_retentions_by_card_id=result.target_retentions_by_card_id,
            fresh_for_backend_state=result.fresh_for_backend_state,
            collection_backend=result.collection_backend,
            collection=result.collection,
            collection_owner=result.collection_owner,
            score_config_key=(
                _rwkv_review_queue_score_config_key_from_context(result.context)
            ),
            is_current=result_is_current,
        ):
            rwkv_trace.annotate(reject_reason="set scores rejected")
            return False
        rwkv_trace.annotate(set_ms=rwkv_trace.ms_since(set_trace_start))
        _clear_reviewer_queue_order_refresh_required(
            reviewer,
            through_generation=result.context.dynamic_desired_retention_generation,
        )
        logger.debug(
            "installed RWKV async %s scores: deck_id=%s scored=%s "
            "warmup_elapsed_ms=%.1f build_elapsed_ms=%.1f score_elapsed_ms=%.1f "
            "set_elapsed_ms=%.1f total_elapsed_ms=%.1f",
            result.reason,
            result.deck_id,
            len(result.scores),
            result.warmup_elapsed_ms,
            result.build_elapsed_ms,
            result.score_elapsed_ms,
            (time.monotonic() - set_start) * 1000,
            result.build_elapsed_ms + result.score_elapsed_ms,
        )
        return True


def cache_reviewer_queue_order_async_result_predictions(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    if not _rwkv_review_queue_order_async_result_is_current(reviewer, result):
        return False

    return _cache_reviewer_queue_order_async_result_predictions(result)


def _rwkv_review_queue_order_async_result_is_current(
    reviewer: object,
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    if not _rwkv_review_queue_async_collection_is_current(result):
        logger.debug(
            "RWKV async %s scores discarded after collection changed: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="collection changed")
        return False
    result_backend = getattr(result, "backend", None)
    if result_backend is not None and _reviewer_backend is not result_backend:
        logger.debug(
            "RWKV async %s scores discarded after backend changed: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="backend changed")
        return False

    result_backend_assignment_generation = getattr(
        result,
        "backend_assignment_generation",
        None,
    )
    if (
        result_backend_assignment_generation is not None
        and result_backend_assignment_generation
        != _reviewer_backend_assignment_generation
    ):
        logger.debug(
            "RWKV async %s scores discarded after backend reset: deck_id=%s",
            result.reason,
            result.deck_id,
        )
        rwkv_trace.annotate(reject_reason="warm-up generation changed")
        return False

    current_context = _rwkv_review_queue_context(reviewer, result.deck_id)
    if current_context != result.context:
        logger.debug(
            "RWKV async %s scores discarded after queue context changed: "
            "deck_id=%s prepared_context=%s current_context=%s scored=%s",
            result.reason,
            result.deck_id,
            result.context,
            current_context,
            len(result.scores),
        )
        rwkv_trace.annotate(reject_reason="queue context changed")
        return False

    current_generation = _reviewer_backend_state_generation()
    if current_generation != result.state_generation:
        logger.debug(
            "RWKV async %s scores discarded after state advance: deck_id=%s "
            "state_generation=%s current_generation=%s scored=%s",
            result.reason,
            result.deck_id,
            result.state_generation,
            current_generation,
            len(result.scores),
        )
        rwkv_trace.annotate(
            reject_reason="state generation changed",
            result_generation=result.state_generation,
            current_generation=current_generation,
        )
        return False

    return True


def _cache_reviewer_queue_order_async_result_predictions(
    result: RwkvReviewQueueOrderAsyncResult,
) -> bool:
    result_backend = getattr(result, "backend", None)
    prediction_cache_entries = getattr(result, "prediction_cache_entries", ())
    if result_backend is None and _reviewer_backend is None:
        return True
    with _try_reviewer_backend_prediction_access(
        expected_backend=result_backend,
        expected_backend_assignment_generation=getattr(
            result,
            "backend_assignment_generation",
            None,
        ),
        expected_state_generation=result.state_generation,
        expected_resident_state_key=getattr(result, "resident_state_key", None),
        expected_resident_state_generation=getattr(
            result,
            "resident_state_generation",
            None,
        ),
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s prediction cache skipped: deck_id=%s "
                "backend busy or stale",
                result.reason,
                result.deck_id,
            )
            return False
        cache_predictions = getattr(
            backend,
            "cache_review_input_predictions",
            None,
        )
        if not callable(cache_predictions) or not prediction_cache_entries:
            return True

        cache_predictions(prediction_cache_entries)
        if not _reviewer_backend_prediction_access_is_current(
            backend,
            expected_backend_assignment_generation=getattr(
                result,
                "backend_assignment_generation",
                None,
            ),
            expected_state_generation=result.state_generation,
            expected_resident_state_key=getattr(result, "resident_state_key", None),
            expected_resident_state_generation=getattr(
                result,
                "resident_state_generation",
                None,
            ),
        ):
            return False
        logger.debug(
            "cached RWKV async %s predictions: deck_id=%s entries=%s",
            result.reason,
            result.deck_id,
            len(prediction_cache_entries),
        )
        return True


def reviewer_queue_order_enabled(reviewer: object) -> bool:
    deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        return False

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    return isinstance(deck_config, dict) and _rwkv_review_instant_order_enabled(
        deck_config
    )


def reviewer_queue_order_refresh_required(reviewer: object) -> bool:
    """Return whether invalidation requires a refresh before the next queue fetch."""

    return _reviewer_queue_order_refresh_required_generation(reviewer) is not None


def consume_reviewer_pruned_queue_scores(reviewer: object) -> bool:
    """Return whether the last queue change kept installed scores by pruning."""

    pruned = bool(getattr(reviewer, _RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False))
    setattr(reviewer, _RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False)
    if not pruned or reviewer_queue_order_refresh_required(reviewer):
        return False
    deck_id = _current_deck_id(reviewer)
    return (
        deck_id is not None
        and _rwkv_review_queue_score_map_for_deck(reviewer, deck_id) is not None
    )


def _reviewer_queue_order_refresh_required_generation(
    reviewer: object,
) -> int | None:
    generation = getattr(reviewer, _RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR, None)
    return (
        generation
        if isinstance(generation, int) and not isinstance(generation, bool)
        else None
    )


def _clear_reviewer_queue_order_refresh_required(
    reviewer: object,
    *,
    through_generation: int,
) -> None:
    required_generation = _reviewer_queue_order_refresh_required_generation(reviewer)
    if required_generation is None or required_generation <= through_generation:
        setattr(reviewer, _RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR, None)


def reviewer_queue_order_refresh_due(reviewer: object) -> bool:
    card = getattr(reviewer, "card", None)
    deck_config = _rwkv_review_active_deck_config(reviewer, card)
    if deck_config is None or not _rwkv_review_instant_order_enabled(deck_config):
        return False

    answered_count = len(_session_answered_ids(reviewer))
    interval = _rwkv_review_refresh_interval(deck_config)
    return answered_count > 0 and answered_count % interval == 0


def reviewer_queue_order_refresh_before_next_card(reviewer: object) -> bool:
    deck_config = _deck_config_for_deck_id(reviewer, _current_deck_id(reviewer))
    return isinstance(deck_config, dict) and not _rwkv_review_precompute_next_card(
        deck_config
    )


def reviewer_queue_order_refresh_on_exit_enabled(reviewer: object) -> bool:
    deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        return False

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    return (
        isinstance(deck_config, dict)
        and _rwkv_review_instant_order_enabled(deck_config)
        and _rwkv_review_refresh_on_exit(deck_config)
    )


def reviewer_queue_order_exit_refresh_needed(reviewer: object) -> bool:
    """Return whether an enabled exit refresh lacks a current queue-score map."""

    if not reviewer_queue_order_refresh_on_exit_enabled(reviewer):
        return False

    deck_id = _current_deck_id(reviewer)
    return (
        deck_id is not None
        and _rwkv_review_queue_score_generations.get(deck_id)
        != _reviewer_backend_state_generation()
    )


def _search_uses_rwkv_instant_due(search: str) -> bool:
    return _RWKV_INSTANT_DUE_SEARCH_PATTERN.search(search) is not None


def _search_uses_rwkv_curve_due(search: str) -> bool:
    return _RWKV_CURVE_DUE_SEARCH_PATTERN.search(search) is not None


def _search_uses_rwkv_curve_retrievability(search: str) -> bool:
    return _RWKV_CURVE_R_SEARCH_PATTERN.search(search) is not None


def _search_uses_smart_due(search: str) -> bool:
    return _SMART_DUE_SEARCH_PATTERN.search(search) is not None


def rwkv_instant_due_enabled(reviewer: object) -> bool:
    """Return whether some preset uses RWKV-Instant, so `is:due` needs scores."""

    return _rwkv_collection_config_state(reviewer).instant_enabled


def _search_needs_smart_due_scores(reviewer: object, search: str) -> bool:
    # Read deck configs only for searches that use `is:due`.
    return _search_uses_smart_due(search) and rwkv_instant_due_enabled(reviewer)


def search_uses_rwkv_retrievability(search: str) -> bool:
    """Return whether a search uses an RWKV retrievability property."""

    return bool(
        _RWKV_INSTANT_R_SEARCH_PATTERN.search(search)
        or _RWKV_CURVE_R_SEARCH_PATTERN.search(search)
    )


def search_needs_rwkv_scores(mw: object, search: str) -> bool:
    """Return whether a Browser search needs RWKV scores prepared for it."""

    if (
        search_uses_rwkv_retrievability(search)
        or _search_uses_rwkv_instant_due(search)
        or _search_uses_rwkv_curve_due(search)
    ):
        return True
    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    return _search_needs_smart_due_scores(reviewer, search)


# Initial search of the Statistics page (ts/routes/graphs/+page.svelte).
STATS_PAGE_INITIAL_SEARCH = "deck:current"


def prepare_browser_retrievability_scores(
    mw: object,
    search: str,
) -> RwkvStatsPreparationStatus:
    """Prepare fresh, search-scoped scores before a Browser query runs."""

    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    return prepare_stats_retrievability_scores(reviewer, search)


def prewarm_stats_page_scores(mw: object) -> RwkvStatsPreparationStatus:
    """Prepare the scores the Statistics page's first graphs request will ask for."""

    start = time.monotonic()
    reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    status = prepare_stats_retrievability_scores(
        reviewer,
        STATS_PAGE_INITIAL_SEARCH,
        wait_for_warmup=False,
    )
    logger.debug(
        "RWKV stats page prewarm finished: status=%s elapsed_ms=%.1f",
        status,
        (time.monotonic() - start) * 1000,
    )
    return status


def prepare_stats_retrievability_scores(
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool = False,
    allow_full_replay: bool = True,
    wait_for_warmup: bool = True,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    snapshot_key: str | None = None,
) -> RwkvStatsPreparationStatus:
    """Prepare transient RWKV scores, waiting for backend access for filtered decks.

    Scores are published under `snapshot_key`, or under `search` by default.
    """

    status, _result = _prepare_stats_retrievability_score_result(
        reviewer,
        search,
        warm_up_if_needed=warm_up_if_needed,
        allow_full_replay=allow_full_replay,
        wait_for_warmup=wait_for_warmup,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=snapshot_key,
    )
    return status


def stats_retrievability_score_result(
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool = False,
    allow_full_replay: bool = True,
    wait_for_warmup: bool = True,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    snapshot_key: str | None = None,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:
    """Prepare and publish scores like `prepare_stats_retrievability_scores`,
    and also return them, so callers must not score the search again.

    The result is None unless the status is READY and the scores came from
    search scoring; the card-id fallback path publishes scores but returns
    None. A result reused from a recent identical preparation carries the
    input counters but not the per-card inputs. Treat it as read-only: it may
    be shared with other callers.
    """

    return _prepare_stats_retrievability_score_result(
        reviewer,
        search,
        warm_up_if_needed=warm_up_if_needed,
        allow_full_replay=allow_full_replay,
        wait_for_warmup=wait_for_warmup,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=snapshot_key,
    )


def _stats_status_after_warmup_miss(
    reviewer: object, publish_key: str
) -> RwkvStatsPreparationStatus:
    # A prewarm can finish after the initial readiness check. Decide whether
    # to clear and retry under the lock used by warmup completion and publication.
    with _reviewer_backend_state_lock:
        if _reviewer_backend_warmup_pending(reviewer):
            status = RwkvStatsPreparationStatus.PENDING
        elif _reviewer_backend_warmup_key(reviewer) in _reviewer_backend_warmup_states:
            # Deleting a reviewer card defers cache restore, but the reviewer
            # and Statistics can still use the state already in memory.
            return RwkvStatsPreparationStatus.READY
        else:
            status = RwkvStatsPreparationStatus.UNAVAILABLE
        _set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        return status


def _prepare_stats_retrievability_score_result(  # noqa: PLR0911
    reviewer: object,
    search: str,
    *,
    warm_up_if_needed: bool,
    allow_full_replay: bool,
    wait_for_warmup: bool,
    prepare_instant_due: bool,
    prepare_curve_due: bool,
    prepare_curve_retrievability: bool,
    snapshot_key: str | None,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:

    prepare_instant_due = (
        prepare_instant_due
        or _search_uses_rwkv_instant_due(search)
        or _search_needs_smart_due_scores(reviewer, search)
    )
    publish_key = search if snapshot_key is None else snapshot_key
    prepare_curve_due = prepare_curve_due or _search_uses_rwkv_curve_due(search)
    prepare_curve_retrievability = (
        prepare_curve_retrievability or _search_uses_rwkv_curve_retrievability(search)
    )

    if _reviewer_backend is None:
        configure_start = time.monotonic()
        configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV stats backend configure finished: search=%r backend=%s elapsed_ms=%.1f",
            search,
            type(_reviewer_backend).__name__ if _reviewer_backend is not None else None,
            (time.monotonic() - configure_start) * 1000,
        )
    if _reviewer_backend is None:
        _set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        return RwkvStatsPreparationStatus.UNAVAILABLE, None

    start = time.monotonic()
    prepare_key: RwkvStatsPrepareKey | None = None
    prepare_future: Future[RwkvStatsPreparationStatus] | None = None
    prepare_generation: int | None = None
    state_token: _ReviewerBackendPredictionStateToken | None = None
    owns_prepare = False
    prepare_status = RwkvStatsPreparationStatus.FAILED
    memo_key: RwkvStatsResultMemoKey | None = None
    prediction_access = ExitStack()
    phase = "warmup"

    def stopped(
        reason: str,
        status: RwkvStatsPreparationStatus = RwkvStatsPreparationStatus.FAILED,
    ) -> RwkvStatsPreparationStatus:
        if warm_up_if_needed and status in {
            RwkvStatsPreparationStatus.PENDING,
            RwkvStatsPreparationStatus.FAILED,
        }:
            logger.warning(
                "RWKV filtered-deck scoring stopped: reason=%s phase=%s status=%s "
                "search=%r backend=%s warmup_pending=%s expected_generation=%s "
                "current_generation=%s elapsed_ms=%.1f",
                reason,
                phase,
                status.value,
                search,
                type(_reviewer_backend).__name__,
                _reviewer_backend_warmup_pending(reviewer),
                state_token.state_generation if state_token is not None else None,
                _reviewer_backend_state_generation(),
                (time.monotonic() - start) * 1000,
            )
        return status

    try:
        logger.debug("RWKV stats preparation started: search=%r", search)
        warmup_start = time.monotonic()
        prepare_backend = (
            (
                _prepare_reviewer_backend_for_filtered_deck
                if allow_full_replay
                else partial(
                    _prepare_reviewer_backend_for_filtered_deck,
                    allow_full_replay=False,
                )
            )
            if warm_up_if_needed
            else _prepare_reviewer_backend_for_stats
        )
        warmed_up = prepare_backend(reviewer)
        # Ordinary graphs can render while RWKV warms up. Searches whose card
        # membership depends on RWKV scores must still wait for those scores.
        needs_scores = (
            warm_up_if_needed
            or prepare_instant_due
            or prepare_curve_due
            or prepare_curve_retrievability
            or search_uses_rwkv_retrievability(search)
        )
        if (
            not warmed_up
            and (wait_for_warmup or needs_scores)
            and _reviewer_backend_warmup_pending(reviewer)
        ):
            phase = "warmup_wait"
            warmed_up = _wait_for_reviewer_backend_warmup(
                reviewer,
                timeout_secs=(
                    None if warm_up_if_needed else _RWKV_STATS_WARMUP_WAIT_TIMEOUT_SECS
                ),
            )
            if warmed_up:
                warmed_up = prepare_backend(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        logger.debug(
            "RWKV stats warm-up finished: search=%r warmed_up=%s elapsed_ms=%.1f",
            search,
            warmed_up,
            warmup_elapsed_ms,
        )
        warmup_status = (
            RwkvStatsPreparationStatus.READY
            if warmed_up
            else _stats_status_after_warmup_miss(reviewer, publish_key)
        )
        if warmup_status != RwkvStatsPreparationStatus.READY:
            logger.debug(
                "RWKV stats retrievability scoring skipped: status=%s search=%r",
                warmup_status.value,
                search,
            )
            if (
                warm_up_if_needed
                and not allow_full_replay
                and warmup_status == RwkvStatsPreparationStatus.UNAVAILABLE
            ):
                return stopped("state_cold", RwkvStatsPreparationStatus.COLD), None
            if warm_up_if_needed and _reviewer_backend is not None:
                return stopped("warmup_not_ready"), None
            return stopped("warmup_not_ready", warmup_status), None
        phase = "state_capture"
        state_token = _capture_reviewer_backend_prediction_state_token(reviewer)
        if state_token is None:
            logger.debug(
                "RWKV stats retrievability scoring skipped: "
                "backend state unavailable search=%r",
                search,
            )
            return stopped("state_unavailable"), None
        prepare_key = _rwkv_stats_prepare_key(
            reviewer,
            search if snapshot_key is None else f"{snapshot_key}\n{search}",
            state_token=state_token,
            prepare_instant_due=prepare_instant_due,
            prepare_curve_due=prepare_curve_due,
            prepare_curve_retrievability=prepare_curve_retrievability,
            wait_for_backend=warm_up_if_needed,
        )
        prepare_generation = state_token.state_generation
        memo_key = (
            _rwkv_stats_result_memo_key(reviewer, prepare_key, publish_key)
            if prepare_key is not None
            else None
        )
        # Register before looking in the memo. An owner that finishes just
        # before this claim will already have left its result there.
        if prepare_key is not None:
            prepare_future, owns_prepare = _begin_rwkv_stats_prepare(prepare_key)
            if not owns_prepare:
                phase = "shared_preparation"
                shared = _await_in_flight_rwkv_stats_prepare(
                    prepare_future,
                    memo_key,
                    search=search,
                )
                if not _reviewer_backend_prediction_state_token_is_current(state_token):
                    return stopped("state_changed"), None
                return shared
        if warm_up_if_needed:
            phase = "backend_access"
            # Claim access after coalescing: an existing owner may need this
            # lock to finish. Keep it through scoring and publication so a
            # competing reader cannot turn a filtered rebuild into PENDING.
            logger.debug(
                "RWKV filtered-deck scoring waiting for backend: search=%r", search
            )
            backend = prediction_access.enter_context(
                _try_reviewer_backend_prediction_access(
                    expected_state_token=state_token,
                    wait_for_access=True,
                )
            )
            if backend is None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
        # Filtered-deck builds already hold the execution lock. For Statistics,
        # only time waiting for that lock counts against the shared budget.
        wait_budget = (
            None
            if warm_up_if_needed
            else _BackendWaitBudget(_RWKV_STATS_BACKEND_WAIT_SECS)
        )
        phase = "search_scoring"
        search_score_start = time.monotonic()
        recent = _recent_rwkv_stats_result(memo_key) if memo_key is not None else None
        if recent is not None:
            search_score_result = recent.result
        else:
            search_score_result = _rwkv_stats_graph_scores_for_search(
                reviewer=reviewer,
                search=search,
                state_token=state_token,
                prepare_instant_due=prepare_instant_due,
                prepare_curve_due=prepare_curve_due,
                prepare_curve_retrievability=prepare_curve_retrievability,
                wait_budget=wait_budget,
            )
        search_score_elapsed_ms = (time.monotonic() - search_score_start) * 1000
        if search_score_result is not None:
            scores = search_score_result.scores
            input_build = search_score_result.input_build
            phase = "publication"
            set_start = time.monotonic()
            generation = _set_rwkv_stats_graph_scores_if_current(
                reviewer,
                publish_key,
                scores,
                state_token=state_token,
                instant_due=prepare_instant_due,
                target_retentions_by_card_id=(
                    search_score_result.target_retentions_by_card_id
                ),
                intervening_reviews_by_card_id=(
                    search_score_result.intervening_reviews_by_card_id
                ),
                curve_due_card_ids=search_score_result.curve_due_card_ids,
                curve_scores=search_score_result.curve_scores,
                reuse_generation=recent.generation if recent is not None else 0,
                wait_budget=wait_budget,
            )
            if generation is None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV stats retrievability scores from backend search: "
                "search=%r memo_hit=%s loaded=%s scored=%s warmup_elapsed_ms=%.1f "
                "score_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                search,
                recent is not None,
                input_build.parsed_cards,
                len(scores),
                warmup_elapsed_ms,
                search_score_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            if memo_key is not None:
                # Before the finally block resolves the in-flight future.
                _remember_rwkv_stats_result(
                    memo_key, search_score_result, generation, recent
                )
            prepare_status = RwkvStatsPreparationStatus.READY
            return prepare_status, search_score_result
        if not _reviewer_backend_prediction_state_token_is_current(state_token):
            logger.debug(
                "discarded RWKV stats search fallback after state change: search=%r",
                search,
            )
            return stopped("state_changed"), None
        phase = "candidate_search"
        card_ids_start = time.monotonic()
        card_ids = _stats_graph_card_ids(reviewer, search)
        card_ids_elapsed_ms = (time.monotonic() - card_ids_start) * 1000
        logger.debug(
            "RWKV stats card search finished: search=%r candidates=%s elapsed_ms=%.1f",
            search,
            len(card_ids),
            card_ids_elapsed_ms,
        )
        phase = "fallback_scoring"
        score_start = time.monotonic()
        scores = _rwkv_stats_graph_scores(
            reviewer=reviewer,
            card_ids=card_ids,
            include_new_cards=_search_text_explicitly_includes_new_cards(search),
            state_token=state_token,
        )
        score_elapsed_ms = (time.monotonic() - score_start) * 1000
        phase = "publication"
        set_start = time.monotonic()
        generation = _set_rwkv_stats_graph_scores_if_current(
            reviewer,
            publish_key,
            scores,
            state_token=state_token,
            instant_due=prepare_instant_due,
            wait_budget=wait_budget,
        )
        if generation is None:
            _raise_reviewer_backend_prediction_unavailable(state_token)
        set_elapsed_ms = (time.monotonic() - set_start) * 1000
        logger.debug(
            "prepared RWKV stats retrievability scores: search=%r candidates=%s scored=%s "
            "warmup_elapsed_ms=%.1f card_ids_elapsed_ms=%.1f score_elapsed_ms=%.1f "
            "set_elapsed_ms=%.1f elapsed_ms=%.1f",
            search,
            len(card_ids),
            len(scores),
            warmup_elapsed_ms,
            card_ids_elapsed_ms,
            score_elapsed_ms,
            set_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
        prepare_status = RwkvStatsPreparationStatus.READY
        return prepare_status, None
    except _ReviewerBackendPredictionBusy:
        prepare_status = RwkvStatsPreparationStatus.PENDING
        logger.debug("RWKV stats retrievability scoring deferred: backend busy")
        return stopped("backend_busy", prepare_status), None
    except _ReviewerBackendPredictionAborted:
        logger.debug("RWKV stats retrievability scoring aborted: backend stale")
        return stopped("state_changed"), None
    except Exception:
        logger.exception(
            "RWKV stats retrievability scoring failed: phase=%s search=%r",
            phase,
            search,
        )
        if state_token is None:
            if _rwkv_stats_prepare_generation_is_current(prepare_generation):
                _set_rwkv_stats_graph_scores(reviewer, publish_key, [])
        else:
            _set_rwkv_stats_graph_scores_if_current(
                reviewer,
                publish_key,
                [],
                state_token=state_token,
            )
        return stopped("exception"), None
    finally:
        try:
            prediction_access.close()
        finally:
            if owns_prepare and prepare_key is not None and prepare_future is not None:
                _finish_rwkv_stats_prepare(
                    prepare_key,
                    prepare_future,
                    prepare_status,
                )


def filtered_deck_rwkv_need(
    config: FilteredDeckConfig,
    *,
    instant_due_enabled: bool = False,
) -> FilteredDeckRwkvNeed:
    """Classify RWKV use in the active filters, with membership taking priority.

    With `instant_due_enabled` (some preset uses RWKV-Instant), `is:due` needs
    RWKV scores too.
    """

    terms = [term for term in config.search_terms[:2] if term.limit > 0]
    if any(
        search_uses_rwkv_retrievability(term.search)
        or _search_uses_rwkv_instant_due(term.search)
        or _search_uses_rwkv_curve_due(term.search)
        or (instant_due_enabled and _search_uses_smart_due(term.search))
        for term in terms
    ):
        return FilteredDeckRwkvNeed.SEARCH
    if any(term.order in _FILTERED_DECK_RETRIEVABILITY_ORDERS for term in terms):
        return FilteredDeckRwkvNeed.ORDER
    return FilteredDeckRwkvNeed.NONE


def prepare_filtered_deck_retrievability_scores(
    reviewer: object,
    config: FilteredDeckConfig,
    *,
    allow_full_replay: bool = True,
) -> RwkvStatsPreparationStatus | None:
    """Prepare RWKV scores needed by a filtered deck's filters and ordering."""

    terms = [term for term in config.search_terms[:2] if term.limit > 0]
    smart_due = any(
        _search_uses_smart_due(term.search) for term in terms
    ) and rwkv_instant_due_enabled(reviewer)
    prepare_instant_due = smart_due or any(
        _search_uses_rwkv_instant_due(term.search) for term in terms
    )
    prepare_curve_due = any(_search_uses_rwkv_curve_due(term.search) for term in terms)
    prepare_curve_retrievability = any(
        _search_uses_rwkv_curve_retrievability(term.search) for term in terms
    )
    if (
        filtered_deck_rwkv_need(config, instant_due_enabled=smart_due)
        is FilteredDeckRwkvNeed.NONE
    ):
        return None

    col = _collection(reviewer)
    build_search_string = getattr(col, "build_search_string", None)
    if not callable(build_search_string):
        return RwkvStatsPreparationStatus.UNAVAILABLE

    from anki.errors import SearchError

    try:
        search = build_search_string(
            *(term.search for term in terms),
            joiner="OR",
        )
        # The filtered-deck build never includes suspended cards.
        search = build_search_string(search, "-is:suspended")
    except SearchError:
        # A typo in a filter is not an RWKV failure: let Anki report the
        # invalid search as it does for any filtered deck.
        logger.info(
            "RWKV filtered-deck scoring stopped: reason=invalid_search searches=%r",
            [term.search for term in terms],
        )
        raise
    except Exception:
        logger.warning(
            "RWKV filtered-deck scoring stopped: reason=candidate_search_failed "
            "phase=candidate_search status=failed searches=%r",
            [term.search for term in terms],
            exc_info=True,
        )
        return RwkvStatsPreparationStatus.FAILED

    return prepare_stats_retrievability_scores(
        reviewer,
        search,
        warm_up_if_needed=True,
        allow_full_replay=allow_full_replay,
        prepare_instant_due=prepare_instant_due,
        prepare_curve_due=prepare_curve_due,
        prepare_curve_retrievability=prepare_curve_retrievability,
        snapshot_key=RWKV_FILTERED_BUILD_SNAPSHOT_KEY,
    )


def _prepare_reviewer_backend_for_stats(reviewer: object) -> bool:
    """Use cached RWKV state for stats without building it inside /graphs."""

    if _reviewer_backend is None:
        return True
    if not _reviewer_backend_cacheable():
        return _warm_up_reviewer_backend(reviewer)

    return _prepare_reviewer_backend_from_cache(reviewer)


def _prepare_reviewer_backend_for_filtered_deck(
    reviewer: object, *, allow_full_replay: bool = True
) -> bool:
    """Ensure a filtered-deck rebuild does not race a cold RWKV backend."""

    if _reviewer_backend is None or _reviewer_backend_warmed_up(reviewer):
        return True
    if _reviewer_backend_warmup_pending(reviewer):
        return False
    if not allow_full_replay:
        return _prepare_reviewer_backend_from_cache(reviewer)
    return _warm_up_reviewer_backend(reviewer)


def _prepare_reviewer_backend_for_card_info(reviewer: object) -> bool:
    """Use an already-warmed or cached RWKV state for Card Info diagnostics."""

    if _reviewer_backend is None:
        return True
    if _reviewer_backend_warmed_up(reviewer):
        return True
    return _prepare_reviewer_backend_from_cache(reviewer)


def _reviewer_backend_ready_for_review(reviewer: object) -> bool:
    """Check resident review state without restoring cache on the caller."""

    if _reviewer_backend is None or not callable(
        getattr(_reviewer_backend, "warm_up", None)
    ):
        return True
    return _reviewer_backend_warmed_up(reviewer)


def _prepare_reviewer_backend_for_review(reviewer: object) -> bool:
    """Restore resident review state from collection/background work if needed."""

    if _reviewer_backend_ready_for_review(reviewer):
        return True
    if _reviewer_backend_warmup_pending(reviewer):
        return False
    return _prepare_reviewer_backend_from_cache(reviewer)


def _prepare_reviewer_backend_from_cache(  # noqa: PLR0911
    reviewer: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Restore cached RWKV state without starting a full historical rebuild."""

    context = _reviewer_backend_warmup_context(reviewer)
    if context is None:
        return True
    backend, key = context
    if not _reviewer_backend_cacheable(backend):
        return False

    with _reviewer_backend_state_lock:
        observed_generation = _reviewer_backend_warmup_generations.get(key, 0)
        if (
            _reviewer_backend is not backend
            or key in _reviewer_backend_warmup_pending_generations
            or _reviewer_backend_cold_fallback_generations.get(key)
            == observed_generation
        ):
            return False
        if key in _reviewer_backend_warmup_states:
            return True

    _reviewer_backend_execution_lock.acquire()
    claimed = False
    revalidated = False
    try:
        with _reviewer_backend_state_lock:
            col = _collection(reviewer)
            warmup_generation = _reviewer_backend_warmup_generations.get(key, 0)
            if (
                _reviewer_backend is not backend
                or col is None
                or getattr(col, "db", None) is None
                or key != (id(backend), id(col))
                or key in _reviewer_backend_warmup_pending_generations
                or _reviewer_backend_cold_fallback_generations.get(key)
                == warmup_generation
            ):
                return False
            if key in _reviewer_backend_warmup_states:
                return True
            _mark_reviewer_backend_warmup_pending(key, warmup_generation)
            claimed = True

        def is_current() -> bool:
            return _reviewer_backend_warmup_is_current(
                reviewer,
                backend,
                key,
                warmup_generation,
            )

        def remember_cold_fallback() -> None:
            with _reviewer_backend_state_lock:
                if (
                    _reviewer_backend_warmup_generations.get(key, 0)
                    == warmup_generation
                    and _reviewer_backend_warmup_pending_generations.get(key)
                    == warmup_generation
                ):
                    _reviewer_backend_cold_fallback_generations[key] = warmup_generation

        start = time.monotonic()
        try:
            if _publish_revalidated_resident_reviewer_backend_state(
                reviewer,
                key,
                warmup_generation,
                is_current=is_current,
                source="cache-prepare",
            ):
                revalidated = True
                return True
            restored_identity = _restore_reviewer_backend_cache(
                reviewer,
                backend=backend,
                is_current=is_current,
                progress=progress,
            )
            if not is_current():
                return False
            if restored_identity is not None and _publish_reviewer_backend_state(
                key,
                restored_identity,
                expected_generation=warmup_generation,
                reviewer=reviewer,
            ):
                logger.debug(
                    "restored RWKV reviewer state cache: elapsed_ms=%.1f",
                    (time.monotonic() - start) * 1000,
                )
                return True

            logger.debug(
                "RWKV state cache unavailable: elapsed_ms=%.1f",
                (time.monotonic() - start) * 1000,
            )
            remember_cold_fallback()
            return False
        except _ReviewerBackendWarmupInvalidated:
            pass
        except Exception:
            remember_cold_fallback()
            logger.exception("RWKV state cache preparation failed")
        return False
    finally:
        try:
            if claimed:
                _finish_rwkv_state_cache_checkpoint_writes_safely(backend)
        finally:
            try:
                if claimed:
                    _finish_reviewer_backend_warmup(key, warmup_generation)
                if revalidated:
                    # The restore path records the collection marker itself;
                    # the in-place path does it once the claim is released.
                    _refresh_ready_rwkv_state_cache_collection_mod(reviewer)
            finally:
                _reviewer_backend_execution_lock.release()


def _reviewer_backend_warmup_pending(reviewer: object) -> bool:
    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        return False
    with _reviewer_backend_state_lock:
        return key in _reviewer_backend_warmup_pending_generations


def _wait_for_reviewer_backend_warmup(
    reviewer: object,
    *,
    timeout_secs: float | None,
) -> bool:
    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        return True

    start = time.monotonic()
    deadline = start + timeout_secs if timeout_secs is not None else None
    while True:
        with _reviewer_backend_state_lock:
            pending = key in _reviewer_backend_warmup_pending_generations
        if not pending:
            break
        if deadline is None:
            time.sleep(_RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS)
        else:
            remaining_secs = deadline - time.monotonic()
            if remaining_secs <= 0:
                logger.debug(
                    "timed out waiting for RWKV warm-up before stats: elapsed_ms=%.1f",
                    (time.monotonic() - start) * 1000,
                )
                return False
            time.sleep(min(_RWKV_STATS_WARMUP_WAIT_INTERVAL_SECS, remaining_secs))

    with _reviewer_backend_state_lock:
        warmed_up = key in _reviewer_backend_warmup_states
    logger.debug(
        "waited for RWKV warm-up before stats: warmed_up=%s elapsed_ms=%.1f",
        warmed_up,
        (time.monotonic() - start) * 1000,
    )
    return warmed_up


def _rwkv_stats_prepare_key(
    reviewer: object,
    search: str,
    *,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    wait_for_backend: bool = False,
) -> RwkvStatsPrepareKey | None:
    warmup_key = _reviewer_backend_warmup_key(reviewer)
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    if warmup_key is None or not isinstance(days_elapsed, int):
        return None

    backend_id, collection_id = warmup_key
    if state_token is not None:
        if backend_id != id(state_token.backend):
            return None
        if _collection(reviewer) is not state_token.collection:
            return None
        if (
            state_token.resident_state_key is not None
            and warmup_key != state_token.resident_state_key
        ):
            return None
    return (
        backend_id,
        collection_id,
        (
            id(state_token.collection_backend)
            if state_token is not None
            else id(getattr(_collection(reviewer), "_backend", None))
        ),
        days_elapsed,
        (
            state_token.backend_assignment_generation
            if state_token is not None
            else _reviewer_backend_assignment_generation
        ),
        (
            state_token.state_generation
            if state_token is not None
            else _reviewer_backend_state_generation()
        ),
        (
            state_token.resident_state_generation
            if state_token is not None
            and state_token.resident_state_generation is not None
            else -1
        ),
        state_token.resident_state_ready if state_token is not None else False,
        (
            state_token.dynamic_desired_retention_generation
            if state_token is not None
            else _dynamic_desired_retention_generation
        ),
        (
            state_token.study_queue_generation
            if state_token is not None
            else _rwkv_study_queue_generation
        ),
        search,
        prepare_instant_due,
        prepare_curve_due,
        prepare_curve_retrievability,
        wait_for_backend,
    )


def _reviewer_backend_state_generation(backend: object | None = None) -> int:
    if backend is None:
        backend = _reviewer_backend
    state_generation = getattr(backend, "state_generation", None)
    if not callable(state_generation):
        return 0

    try:
        value = state_generation()
    except Exception:
        logger.debug("failed to read RWKV backend state generation")
        return 0

    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _begin_rwkv_stats_prepare(
    key: RwkvStatsPrepareKey,
) -> tuple[Future[RwkvStatsPreparationStatus], bool]:
    with _rwkv_stats_prepare_lock:
        future = _rwkv_stats_prepare_in_flight.get(key)
        if future is not None:
            return future, False

        future = Future()
        _rwkv_stats_prepare_in_flight[key] = future
        return future, True


def _finish_rwkv_stats_prepare(
    key: RwkvStatsPrepareKey,
    future: Future[RwkvStatsPreparationStatus],
    status: RwkvStatsPreparationStatus,
) -> None:
    if not future.done():
        future.set_result(status)
    with _rwkv_stats_prepare_lock:
        if _rwkv_stats_prepare_in_flight.get(key) is future:
            del _rwkv_stats_prepare_in_flight[key]


def _rwkv_stats_result_memo_key(
    reviewer: object,
    prepare_key: RwkvStatsPrepareKey,
    publish_key: str,
) -> RwkvStatsResultMemoKey | None:
    collection_mod = _rwkv_collection_modified(reviewer)
    if collection_mod is None:
        return None
    return (prepare_key, publish_key, collection_mod)


def _purge_expired_rwkv_stats_results_locked(now: float) -> None:
    expired = [
        key
        for key, entry in _rwkv_stats_result_memo.items()
        if now - entry.stored_at >= _RWKV_STATS_RESULT_MEMO_TTL_SECS
    ]
    for key in expired:
        del _rwkv_stats_result_memo[key]


def _remember_rwkv_stats_result(
    key: RwkvStatsResultMemoKey,
    result: RwkvStatsSearchScoreResult,
    generation: int,
    recent: _RwkvStatsMemoEntry | None,
) -> None:
    if recent is not None:
        # A reinstallation after eviction must not extend the expiry time or
        # resurrect an invalidated memo entry.
        if generation != recent.generation:
            with _rwkv_stats_result_memo_lock:
                if _rwkv_stats_result_memo.get(key) is recent:
                    _rwkv_stats_result_memo[key] = replace(
                        recent, generation=generation
                    )
        return
    # Keep the counters only: the per-card inputs are large and no reader of
    # a reused result needs them.
    slim_result = replace(
        result,
        input_build=replace(
            result.input_build,
            inputs_by_batch_size={},
            elapsed_since_secs_by_card_id={},
        ),
    )
    now = time.monotonic()
    with _rwkv_stats_result_memo_lock:
        _purge_expired_rwkv_stats_results_locked(now)
        _rwkv_stats_result_memo[key] = _RwkvStatsMemoEntry(slim_result, generation, now)
        _rwkv_stats_result_memo.move_to_end(key)
        while len(_rwkv_stats_result_memo) > _RWKV_STATS_RESULT_MEMO_LIMIT:
            _rwkv_stats_result_memo.popitem(last=False)


def _recent_rwkv_stats_result(
    key: RwkvStatsResultMemoKey,
) -> _RwkvStatsMemoEntry | None:
    """Return a remembered READY result and its Rust snapshot generation."""

    now = time.monotonic()
    with _rwkv_stats_result_memo_lock:
        _purge_expired_rwkv_stats_results_locked(now)
        entry = _rwkv_stats_result_memo.get(key)
        if entry is None:
            return None
        _rwkv_stats_result_memo.move_to_end(key)
    return entry


def _await_in_flight_rwkv_stats_prepare(
    future: Future[RwkvStatsPreparationStatus],
    memo_key: RwkvStatsResultMemoKey | None,
    *,
    search: str,
) -> tuple[RwkvStatsPreparationStatus, RwkvStatsSearchScoreResult | None]:
    wait_start = time.monotonic()
    logger.debug(
        "RWKV stats preparation waiting for in-flight result: search=%r",
        search,
    )
    status = future.result()
    logger.debug(
        "RWKV stats preparation reused in-flight result: search=%r "
        "status=%s elapsed_ms=%.1f",
        search,
        status.value,
        (time.monotonic() - wait_start) * 1000,
    )
    if status != RwkvStatsPreparationStatus.READY or memo_key is None:
        return status, None
    # The owner remembers a READY result before it resolves the future.
    recent = _recent_rwkv_stats_result(memo_key)
    return status, recent.result if recent is not None else None


def _clear_rwkv_stats_result_memo() -> None:
    with _rwkv_stats_result_memo_lock:
        _rwkv_stats_result_memo.clear()


def _rwkv_stats_prepare_generation_is_current(
    expected_generation: int | None,
) -> bool:
    return (
        expected_generation is None
        or expected_generation == _reviewer_backend_state_generation()
    )


def prewarm_reviewer_queue_score_cache(
    reviewer: object,
    *,
    reason: str = "reviewer",
    include_parent_scope: bool = True,
) -> None:
    """Opportunistically pre-score likely queue scopes into the RWKV memo."""

    deck_ids = _rwkv_score_prewarm_deck_ids(
        reviewer,
        include_parent_scope=include_parent_scope,
    )
    if not deck_ids:
        return

    key = _rwkv_score_prewarm_key(reviewer, deck_ids)
    if key is not None and not _begin_rwkv_score_prewarm(key):
        logger.debug(
            "RWKV score prewarm skipped: reason=%s deck_ids=%s already_in_flight=True",
            reason,
            deck_ids,
        )
        return

    start = time.monotonic()

    def finish() -> None:
        if key is not None:
            _finish_rwkv_score_prewarm(key)
        logger.debug(
            "RWKV score prewarm finished: reason=%s deck_ids=%s elapsed_ms=%.1f",
            reason,
            deck_ids,
            (time.monotonic() - start) * 1000,
        )

    taskman = getattr(getattr(reviewer, "mw", None), "taskman", None)
    run_in_background = getattr(taskman, "run_in_background", None)
    if callable(run_in_background):
        _prewarm_rwkv_review_scores_for_decks_async(
            reviewer,
            deck_ids,
            reason=reason,
            taskman=taskman,
            on_done=finish,
        )
        return

    try:
        _prewarm_rwkv_review_scores_for_decks(
            reviewer,
            deck_ids,
            reason=reason,
        )
    except Exception:
        if key is not None:
            _finish_rwkv_score_prewarm(key)
        raise
    finish()


def deck_browser_rwkv_count_scope_ids(
    mw: object,
    tree: DeckTreeNode,
) -> tuple[int, ...]:
    """Return disjoint RWKV-enabled deck scopes, prioritizing the current one."""

    reviewer = SimpleNamespace(mw=mw)
    current_deck_id = _current_deck_id(reviewer)

    def contains_deck(node: DeckTreeNode, deck_id: int | None) -> bool:
        return deck_id is not None and (
            getattr(node, "deck_id", None) == deck_id
            or any(
                contains_deck(child, deck_id) for child in getattr(node, "children", ())
            )
        )

    scopes: list[tuple[int, bool]] = []

    def collect(node: DeckTreeNode) -> None:
        deck_id = getattr(node, "deck_id", None)
        if not isinstance(deck_id, int):
            return
        deck_config = _deck_config_for_deck_id(reviewer, deck_id)
        enabled = isinstance(deck_config, dict) and _rwkv_review_instant_order_enabled(
            deck_config
        )
        if enabled:
            scopes.append((deck_id, contains_deck(node, current_deck_id)))
            return
        for child in getattr(node, "children", ()):
            collect(child)

    for child in getattr(tree, "children", ()):
        collect(child)
    scopes.sort(key=lambda scope: not scope[1])
    return tuple(deck_id for deck_id, _ in scopes)


def clear_deck_browser_rwkv_count_scores(mw: object) -> None:
    backend = getattr(getattr(mw, "col", None), "_backend", None)
    clear_scores = getattr(backend, "clear_rwkv_deck_count_scores", None)
    if callable(clear_scores):
        clear_scores()


_RWKV_DECK_BROWSER_STALE_RETRIES = 2


def prepare_deck_browser_rwkv_counts_incrementally(
    mw: object,
    deck_ids: Sequence[int],
    *,
    should_continue: Callable[[], bool],
    on_update: Callable[[int, DeckTreeNode | None], None],
    on_done: Callable[[bool], None] | None = None,
    on_unavailable: Callable[[int, str], None] | None = None,
) -> None:
    """Score deck scopes, reporting if unresolved loading state may be cleared.

    ``on_update(deck_id, None)`` means RWKV does not apply to the scope, so the
    due-date count is correct. ``on_unavailable(deck_id, reason)`` means RWKV
    should apply but its count could not be computed.
    """

    reviewer = SimpleNamespace(mw=mw)
    taskman = getattr(mw, "taskman", None)
    run_in_background = getattr(taskman, "run_in_background", None)
    if not callable(run_in_background) or not deck_ids:
        if on_done is not None:
            on_done(True)
        return

    remaining_deck_ids = iter(deck_ids)
    start = time.monotonic()
    first_update_elapsed_ms: float | None = None
    updated_scopes = 0

    def finish() -> None:
        logger.debug(
            "RWKV deck browser incremental counts finished: scopes=%s updated=%s "
            "first_update_elapsed_ms=%s elapsed_ms=%.1f",
            len(deck_ids),
            updated_scopes,
            (
                f"{first_update_elapsed_ms:.1f}"
                if first_update_elapsed_ms is not None
                else None
            ),
            (time.monotonic() - start) * 1000,
        )
        if on_done is not None:
            on_done(True)

    def mark_unavailable(deck_id: int, reason: str) -> None:
        logger.info(
            "RWKV deck browser count unavailable: deck_id=%s reason=%s",
            deck_id,
            reason,
        )
        if on_unavailable is not None:
            on_unavailable(deck_id, reason)

    def fail(stage: str, deck_id: int) -> None:
        if not should_continue():
            logger.debug("RWKV deck browser count %s cancelled", stage)
            finish()
            return
        logger.exception("RWKV deck browser count %s failed", stage)
        mark_unavailable(deck_id, "error")
        prepare_next_deck()

    def prepare_next_deck() -> None:
        if not should_continue():
            finish()
            return
        deck_id = next(remaining_deck_ids, None)
        if deck_id is None:
            finish()
            return
        prepare_deck(deck_id, _RWKV_DECK_BROWSER_STALE_RETRIES)

    def prepare_deck(deck_id: int, retries_left: int) -> None:
        if not should_continue():
            finish()
            return

        def retry_when_idle() -> None:
            getattr(mw, "progress").single_shot(
                250, partial(prepare_deck, deck_id, retries_left)
            )

        def prepare() -> RwkvReviewQueueOrderAsyncWork | None:
            if not should_continue():
                return None
            if rwkv_state_cache_loading(mw):
                raise _ReviewerBackendPredictionBusy
            work = _rwkv_score_prewarm_work_for_deck(
                reviewer,
                deck_id=deck_id,
                reason="deck browser counts",
                raise_on_busy=True,
            )
            if work is None and rwkv_state_cache_loading(mw):
                raise _ReviewerBackendPredictionBusy
            return work

        def prepared(future: Future[RwkvReviewQueueOrderAsyncWork | None]) -> None:
            try:
                work = future.result()
            except _ReviewerBackendPredictionBusy:
                retry_when_idle()
                return
            except Exception:
                fail("preparation", deck_id)
                return
            if work is None:
                if should_continue():
                    if _rwkv_score_prewarm_applies(reviewer, deck_id):
                        mark_unavailable(deck_id, "scores_not_prepared")
                    else:
                        on_update(deck_id, None)
                prepare_next_deck()
                return
            if not should_continue():
                prepare_next_deck()
                return

            def score() -> RwkvReviewQueueOrderAsyncResult:
                return score_reviewer_queue_order_async_work(work, raise_on_busy=True)

            def scored(future: Future[RwkvReviewQueueOrderAsyncResult]) -> None:
                try:
                    result = future.result()
                except _ReviewerBackendPredictionBusy:
                    retry_when_idle()
                    return
                except Exception:
                    fail("scoring", deck_id)
                    return
                if not should_continue():
                    finish()
                    return

                def install() -> DeckTreeNode | None:
                    if not _rwkv_review_queue_async_collection_is_current(result):
                        return None
                    result_backend = getattr(result, "backend", None)
                    resident_state_key = getattr(
                        result,
                        "resident_state_key",
                        None,
                    )
                    resident_state_generation = getattr(
                        result,
                        "resident_state_generation",
                        None,
                    )
                    install_start = time.monotonic()
                    if result_backend is None and _reviewer_backend is None:
                        current_context = _rwkv_review_queue_context(
                            reviewer,
                            result.deck_id,
                        )

                        def stateless_result_is_current() -> bool:
                            return (
                                _rwkv_review_queue_async_collection_is_current(result)
                                and result.state_generation
                                == _reviewer_backend_state_generation()
                                and _rwkv_review_queue_context_epochs_are_current(
                                    result.context
                                )
                                and _rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                == result.context
                            )

                        if (
                            result.state_generation
                            != _reviewer_backend_state_generation()
                            or current_context != result.context
                            or not _rwkv_review_queue_context_epochs_are_current(
                                result.context
                            )
                            or not _rwkv_review_queue_async_collection_is_current(
                                result
                            )
                        ):
                            return None
                        if not _set_rwkv_deck_count_scores(
                            reviewer,
                            result.deck_id,
                            result.scores,
                            target_retentions_by_card_id=(
                                result.target_retentions_by_card_id
                            ),
                            collection_backend=getattr(
                                result,
                                "collection_backend",
                                None,
                            ),
                            collection=getattr(result, "collection", None),
                            collection_owner=getattr(
                                result,
                                "collection_owner",
                                None,
                            ),
                            is_current=stateless_result_is_current,
                        ):
                            return None
                    else:
                        with _try_reviewer_backend_prediction_access(
                            expected_backend=result_backend,
                            raise_on_busy=True,
                            expected_backend_assignment_generation=getattr(
                                result,
                                "backend_assignment_generation",
                                None,
                            ),
                            expected_state_generation=result.state_generation,
                            expected_resident_state_key=resident_state_key,
                            expected_resident_state_generation=(
                                resident_state_generation
                            ),
                        ) as backend:
                            if (
                                backend is None
                                or _rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                != result.context
                                or not _cache_reviewer_queue_order_async_result_predictions(
                                    result
                                )
                                or _rwkv_review_queue_context(
                                    reviewer,
                                    result.deck_id,
                                )
                                != result.context
                            ):
                                return None

                            def stateful_result_is_current() -> bool:
                                return (
                                    _reviewer_backend_prediction_access_is_current(
                                        backend,
                                        expected_backend_assignment_generation=getattr(
                                            result,
                                            "backend_assignment_generation",
                                            None,
                                        ),
                                        expected_state_generation=(
                                            result.state_generation
                                        ),
                                        expected_resident_state_key=(
                                            resident_state_key
                                        ),
                                        expected_resident_state_generation=(
                                            resident_state_generation
                                        ),
                                    )
                                    and _rwkv_review_queue_context_epochs_are_current(
                                        result.context
                                    )
                                    and _rwkv_review_queue_async_collection_is_current(
                                        result
                                    )
                                    and _rwkv_review_queue_context(
                                        reviewer,
                                        result.deck_id,
                                    )
                                    == result.context
                                )

                            if not stateful_result_is_current():
                                return None
                            if not _set_rwkv_deck_count_scores(
                                reviewer,
                                result.deck_id,
                                result.scores,
                                target_retentions_by_card_id=(
                                    result.target_retentions_by_card_id
                                ),
                                collection_backend=getattr(
                                    result,
                                    "collection_backend",
                                    None,
                                ),
                                collection=getattr(result, "collection", None),
                                collection_owner=getattr(
                                    result,
                                    "collection_owner",
                                    None,
                                ),
                                is_current=stateful_result_is_current,
                            ):
                                return None
                    set_elapsed_ms = (time.monotonic() - install_start) * 1000
                    if not _rwkv_review_queue_async_collection_is_current(result):
                        return None
                    result_collection_value = getattr(result, "collection", None)
                    result_collection = (
                        result_collection_value
                        if result_collection_value is not None
                        else getattr(mw, "col")
                    )
                    tree = getattr(result_collection, "sched").deck_due_tree()
                    logger.debug(
                        "RWKV deck browser count scope installed: deck_id=%s "
                        "scored=%s set_elapsed_ms=%.1f tree_elapsed_ms=%.1f",
                        result.deck_id,
                        len(result.scores),
                        set_elapsed_ms,
                        (time.monotonic() - install_start) * 1000 - set_elapsed_ms,
                    )
                    return tree

                def installed(future: Future[DeckTreeNode | None]) -> None:
                    nonlocal first_update_elapsed_ms, updated_scopes
                    try:
                        tree = future.result()
                    except _ReviewerBackendPredictionBusy:
                        retry_when_idle()
                        return
                    except Exception:
                        fail("installation", deck_id)
                        return
                    if not should_continue():
                        prepare_next_deck()
                        return
                    if tree is None:
                        if retries_left > 0:
                            prepare_deck(deck_id, retries_left - 1)
                            return
                        mark_unavailable(deck_id, "stale_after_retries")
                    else:
                        updated_scopes += 1
                        if first_update_elapsed_ms is None:
                            first_update_elapsed_ms = (time.monotonic() - start) * 1000
                        on_update(result.deck_id, tree)
                    prepare_next_deck()

                run_in_background(install, installed, uses_collection=True)

            run_in_background(score, scored, uses_collection=False)

        run_in_background(prepare, prepared, uses_collection=True)

    prepare_next_deck()


def _rwkv_score_prewarm_applies(reviewer: object, deck_id: int) -> bool:
    """Whether RWKV counts are expected for this scope (backend and preset)."""

    if _reviewer_backend is None:
        configure_reviewer_backend_from_environment()
    backend = _reviewer_backend
    if backend is None or not callable(
        getattr(backend, "cached_review_input_predictions", None)
    ):
        return False
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    return isinstance(deck_config, dict) and _rwkv_review_instant_order_enabled(
        deck_config
    )


def _begin_rwkv_score_prewarm(key: RwkvScorePrewarmKey) -> bool:
    with _rwkv_score_prewarm_lock:
        if key in _rwkv_score_prewarm_in_flight:
            return False
        _rwkv_score_prewarm_in_flight.add(key)
        return True


def _finish_rwkv_score_prewarm(key: RwkvScorePrewarmKey) -> None:
    with _rwkv_score_prewarm_lock:
        _rwkv_score_prewarm_in_flight.discard(key)


def _rwkv_score_prewarm_key(
    reviewer: object,
    deck_ids: Sequence[int],
) -> RwkvScorePrewarmKey | None:
    warmup_key = _reviewer_backend_warmup_key(reviewer)
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    if warmup_key is None or not isinstance(days_elapsed, int):
        return None

    backend_id, collection_id = warmup_key
    return (
        backend_id,
        collection_id,
        days_elapsed,
        _reviewer_backend_state_generation(),
        tuple(deck_ids),
    )


def _rwkv_score_prewarm_deck_ids(
    reviewer: object,
    *,
    include_parent_scope: bool = True,
) -> list[int]:
    current_deck_id = _current_deck_id(reviewer)
    if current_deck_id is None:
        return []

    deck_ids = [current_deck_id]
    if not include_parent_scope:
        return deck_ids

    parent_deck_id = _immediate_parent_deck_id(reviewer, current_deck_id)
    if parent_deck_id is not None and parent_deck_id != current_deck_id:
        deck_ids.append(parent_deck_id)
    return deck_ids


def _immediate_parent_deck_id(reviewer: object, deck_id: int) -> int | None:
    decks = getattr(_collection(reviewer), "decks", None)
    get_deck = getattr(decks, "get", None)
    id_for_name = getattr(decks, "id_for_name", None)
    if not callable(get_deck) or not callable(id_for_name):
        return None

    try:
        deck = get_deck(deck_id)
    except Exception:
        logger.debug("failed to read deck for RWKV score prewarm")
        return None

    if not isinstance(deck, dict):
        return None
    name = deck.get("name")
    if not isinstance(name, str) or "::" not in name:
        return None

    parent_name = name.rsplit("::", 1)[0]
    try:
        parent_deck_id = id_for_name(parent_name, create=False)
    except TypeError:
        try:
            parent_deck_id = id_for_name(parent_name)
        except Exception:
            logger.debug("failed to resolve parent deck for RWKV score prewarm")
            return None
    except Exception:
        logger.debug("failed to resolve parent deck for RWKV score prewarm")
        return None

    return (
        parent_deck_id
        if isinstance(parent_deck_id, int) and not isinstance(parent_deck_id, bool)
        else None
    )


def _prewarm_rwkv_review_scores_for_decks(
    reviewer: object,
    deck_ids: Sequence[int],
    *,
    reason: str,
) -> None:
    if _reviewer_backend is None:
        configure_reviewer_backend_from_environment()
    if _reviewer_backend is None:
        return

    if not _prepare_reviewer_backend_for_stats(reviewer):
        logger.debug(
            "RWKV score prewarm skipped: reason=%s deck_ids=%s warmed_up=False",
            reason,
            list(deck_ids),
        )
        return

    total_candidates = 0
    total_scored = 0
    start = time.monotonic()
    for deck_id in deck_ids:
        deck_config = _deck_config_for_deck_id(reviewer, deck_id)
        if not (
            isinstance(deck_config, dict)
            and _rwkv_review_instant_order_enabled(deck_config)
        ):
            continue

        deck_scores = _rwkv_review_queue_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size=_rwkv_review_batch_size(deck_config),
            include_new_cards=_new_gather_uses_retrievability(deck_config),
        )
        if deck_scores is not None:
            scores, input_build = deck_scores
            total_candidates += input_build.searched_rows
            total_scored += len(scores)
            continue

        card_ids = _review_card_ids_in_deck_tree(reviewer, deck_id)
        if not card_ids:
            continue

        scores = _rwkv_review_queue_scores(
            reviewer=reviewer,
            card_ids=card_ids,
            batch_size=_rwkv_review_batch_size(deck_config),
        )
        total_candidates += len(card_ids)
        total_scored += len(scores)

    logger.debug(
        "RWKV score prewarm scored: reason=%s deck_ids=%s candidates=%s scored=%s "
        "elapsed_ms=%.1f",
        reason,
        list(deck_ids),
        total_candidates,
        total_scored,
        (time.monotonic() - start) * 1000,
    )


def _prewarm_rwkv_review_scores_for_decks_async(
    reviewer: object,
    deck_ids: Sequence[int],
    *,
    reason: str,
    taskman: object,
    on_done: Callable[[], None],
) -> None:
    """Prewarm one deck scope at a time without holding collection access while scoring."""

    run_in_background = getattr(taskman, "run_in_background")
    remaining_deck_ids = iter(deck_ids)
    total_candidates = 0
    total_scored = 0
    start = time.monotonic()

    def fail(stage: str) -> None:
        logger.exception(
            "RWKV score prewarm %s failed: reason=%s deck_ids=%s",
            stage,
            reason,
            list(deck_ids),
        )
        on_done()

    def prepare_next_deck() -> None:
        nonlocal total_candidates, total_scored
        deck_id = next(remaining_deck_ids, None)
        if deck_id is None:
            logger.debug(
                "RWKV score prewarm scored: reason=%s deck_ids=%s "
                "candidates=%s scored=%s elapsed_ms=%.1f",
                reason,
                list(deck_ids),
                total_candidates,
                total_scored,
                (time.monotonic() - start) * 1000,
            )
            on_done()
            return

        def prepare() -> RwkvReviewQueueOrderAsyncWork | None:
            return _rwkv_score_prewarm_work_for_deck(
                reviewer,
                deck_id=deck_id,
                reason=reason,
            )

        def prepared(future: Future[RwkvReviewQueueOrderAsyncWork | None]) -> None:
            nonlocal total_candidates
            try:
                work = future.result()
            except Exception:
                fail("preparation")
                return
            if work is None:
                prepare_next_deck()
                return

            total_candidates += work.input_build.searched_rows

            def score() -> RwkvReviewQueueOrderAsyncResult:
                return score_reviewer_queue_order_async_work(work)

            def scored(future: Future[RwkvReviewQueueOrderAsyncResult]) -> None:
                nonlocal total_scored
                try:
                    result = future.result()
                except Exception:
                    fail("scoring")
                    return

                def cache_predictions() -> bool:
                    return cache_reviewer_queue_order_async_result_predictions(
                        reviewer,
                        result,
                    )

                def predictions_cached(future: Future[bool]) -> None:
                    nonlocal total_scored
                    try:
                        future.result()
                    except Exception:
                        fail("prediction caching")
                        return
                    total_scored += len(result.scores)
                    prepare_next_deck()

                run_in_background(
                    cache_predictions,
                    predictions_cached,
                    uses_collection=True,
                )

            run_in_background(score, scored, uses_collection=False)

        run_in_background(prepare, prepared, uses_collection=True)

    prepare_next_deck()


def _rwkv_score_prewarm_work_for_deck(
    reviewer: object,
    *,
    deck_id: int,
    reason: str,
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncWork | None:
    """Snapshot optional prewarm work; backend failures intentionally skip fallback."""

    if _reviewer_backend is None:
        configure_reviewer_backend_from_environment()
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        backend_assignment_generation = _reviewer_backend_assignment_generation
    if backend is None or not callable(
        getattr(backend, "cached_review_input_predictions", None)
    ):
        return None
    if not _prepare_reviewer_backend_for_stats(reviewer):
        logger.debug(
            "RWKV score prewarm skipped: reason=%s deck_id=%s warmed_up=False",
            reason,
            deck_id,
        )
        return None
    with _reviewer_backend_state_lock:
        if (
            _reviewer_backend is not backend
            or _reviewer_backend_assignment_generation != backend_assignment_generation
        ):
            return None
        state_generation = _reviewer_backend_state_generation(backend)

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not (
        isinstance(deck_config, dict)
        and _rwkv_review_instant_order_enabled(deck_config)
    ):
        return None

    start = time.monotonic()
    batch_size = _rwkv_review_batch_size(deck_config)
    input_build = _rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=batch_size,
        include_new_cards=_new_gather_uses_retrievability(deck_config),
    )
    if input_build is None:
        logger.debug(
            "RWKV score prewarm skipped after backend input failure: "
            "reason=%s deck_id=%s",
            reason,
            deck_id,
        )
        return None

    context = _rwkv_review_queue_context(reviewer, deck_id)
    if context is None:
        return None

    return _rwkv_review_queue_async_work_from_input_build(
        reviewer=reviewer,
        deck_id=deck_id,
        reason=f"score prewarm ({reason})",
        batch_size=batch_size,
        state_generation=state_generation,
        backend_assignment_generation=backend_assignment_generation,
        context=context,
        input_build=input_build,
        warmup_elapsed_ms=0.0,
        build_start=start,
        fresh_for_backend_state=False,
        expected_backend=backend,
        raise_on_busy=raise_on_busy,
    )


def _reviewer_backend_cacheable(
    backend: RwkvReviewerBackend | None = None,
) -> bool:
    if backend is None:
        with _reviewer_backend_state_lock:
            backend = _reviewer_backend
    return callable(getattr(backend, "cache_snapshot", None)) and callable(
        getattr(backend, "restore_cache_snapshot", None)
    )


def _prepare_rwkv_review_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    reason: str,
    allow_historical_rebuild: bool,
) -> bool:
    if _reviewer_backend is None:
        configure_start = time.monotonic()
        configure_reviewer_backend_from_environment()
        logger.debug(
            "RWKV %s backend configure finished: deck_id=%s backend=%s elapsed_ms=%.1f",
            reason,
            deck_id,
            type(_reviewer_backend).__name__ if _reviewer_backend is not None else None,
            (time.monotonic() - configure_start) * 1000,
        )
    if _reviewer_backend is None:
        _clear_rwkv_review_queue_scores(reviewer, deck_id)
        return True

    # The nested prediction helpers reuse this lock. Without holding it
    # throughout the refresh, contention can be mistaken for a valid empty
    # prediction batch and discard installed scores.
    with _try_reviewer_backend_prediction_access() as backend:
        if backend is None:
            return False
        _refresh_rwkv_review_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            deck_config=deck_config,
            reason=reason,
            allow_historical_rebuild=allow_historical_rebuild,
        )
    return True


def _refresh_rwkv_review_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    reason: str,
    allow_historical_rebuild: bool,
) -> None:
    start = time.monotonic()
    try:
        warmup_start = time.monotonic()
        if allow_historical_rebuild and not rwkv_state_declined(
            getattr(reviewer, "mw", None)
        ):
            warmed_up = _warm_up_reviewer_backend(reviewer)
        else:
            warmed_up = _prepare_reviewer_backend_for_review(reviewer)
        warmup_elapsed_ms = (time.monotonic() - warmup_start) * 1000
        if not warmed_up:
            _clear_rwkv_review_queue_scores(reviewer, deck_id)
            logger.debug(
                "RWKV %s scoring skipped: deck_id=%s warmup_elapsed_ms=%.1f",
                reason,
                deck_id,
                warmup_elapsed_ms,
            )
            return
        deck_scores_start = time.monotonic()
        batch_size = _rwkv_review_batch_size(deck_config)
        candidate_scores = _candidate_refreshed_rwkv_review_queue_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            deck_config=deck_config,
            batch_size=batch_size,
        )
        deck_scores_elapsed_ms = (time.monotonic() - deck_scores_start) * 1000
        if candidate_scores is not None:
            scores, target_retentions_by_card_id, candidates, scored = candidate_scores
            set_start = time.monotonic()
            _set_rwkv_review_queue_scores(
                reviewer,
                deck_id,
                scores,
                target_retentions_by_card_id=target_retentions_by_card_id,
                fresh_for_backend_state=False,
            )
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV %s scores from candidate refresh: deck_id=%s "
                "candidates=%s scored=%s retained=%s warmup_elapsed_ms=%.1f "
                "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                reason,
                deck_id,
                candidates,
                scored,
                len(scores),
                warmup_elapsed_ms,
                deck_scores_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return

        deck_scores_start = time.monotonic()
        deck_scores = _rwkv_review_queue_scores_for_deck(
            reviewer=reviewer,
            deck_id=deck_id,
            batch_size=batch_size,
            include_new_cards=_new_gather_uses_retrievability(deck_config),
        )
        deck_scores_elapsed_ms = (time.monotonic() - deck_scores_start) * 1000
        if deck_scores is not None:
            scores, input_build = deck_scores
            set_start = time.monotonic()
            _set_rwkv_review_queue_scores(
                reviewer,
                deck_id,
                scores,
                target_retentions_by_card_id=_rwkv_review_input_build_target_retentions_by_card_id(
                    input_build
                ),
            )
            set_elapsed_ms = (time.monotonic() - set_start) * 1000
            logger.debug(
                "prepared RWKV %s scores from backend deck queue: deck_id=%s "
                "candidates=%s scored=%s warmup_elapsed_ms=%.1f "
                "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
                reason,
                deck_id,
                input_build.searched_rows,
                len(scores),
                warmup_elapsed_ms,
                deck_scores_elapsed_ms,
                set_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return
        card_ids_start = time.monotonic()
        card_ids = _review_card_ids_in_deck_tree(reviewer, deck_id)
        card_ids_elapsed_ms = (time.monotonic() - card_ids_start) * 1000
        scores_start = time.monotonic()
        score_result = _rwkv_review_queue_score_result(
            reviewer=reviewer,
            card_ids=card_ids,
            batch_size=batch_size,
        )
        scores_elapsed_ms = (time.monotonic() - scores_start) * 1000

        set_start = time.monotonic()
        _set_rwkv_review_queue_scores(
            reviewer,
            deck_id,
            score_result.scores,
            target_retentions_by_card_id=score_result.target_retentions_by_card_id,
        )
        set_elapsed_ms = (time.monotonic() - set_start) * 1000
        logger.debug(
            "prepared RWKV %s scores: deck_id=%s candidates=%s scored=%s "
            "warmup_elapsed_ms=%.1f card_ids_elapsed_ms=%.1f "
            "scores_elapsed_ms=%.1f set_elapsed_ms=%.1f elapsed_ms=%.1f",
            reason,
            deck_id,
            len(card_ids),
            len(score_result.scores),
            warmup_elapsed_ms,
            card_ids_elapsed_ms,
            scores_elapsed_ms,
            set_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.exception("RWKV %s scoring failed", reason)
        _clear_rwkv_review_queue_scores(reviewer, deck_id)


def current_reviewer_retrievability(
    reviewer: object,
    card: object,
) -> float | None:
    prediction = _current_reviewer_prediction(reviewer, card)
    return prediction.retrievability if prediction else None


def current_reviewer_diagnostics(
    reviewer: object,
    card: object,
    *,
    fallback_source: str,
) -> RwkvReviewerDiagnostics | None:
    prediction = _current_reviewer_prediction(reviewer, card)
    if prediction is None:
        return None

    prediction = replace(
        prediction,
        review_enabled=rwkv_review_active(reviewer, card),
    )
    return RwkvReviewerDiagnostics(
        retrievability=prediction.retrievability,
        retrievability_source=_retrievability_source(prediction, fallback_source),
        button_probabilities=prediction.button_probabilities,
        s90_overrides=prediction.s90_overrides,
    )


def has_reviewer_prediction(reviewer: object) -> bool:
    prediction = getattr(reviewer, _REVIEWER_PREDICTION_ATTR, None)
    return isinstance(prediction, RwkvReviewerPrediction) and (
        prediction.review_card_generation
        == getattr(reviewer, "_review_card_generation", None)
    )


def has_reviewer_backend() -> bool:
    return configure_reviewer_backend_from_environment()


@dataclass(frozen=True)
class RwkvCardInfo:
    rows: list[tuple[str, str]]
    answer_time_recall: list[tuple[int, float, float, float]] = field(
        default_factory=list
    )


def rwkv_card_info_rows(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> list[tuple[str, str]]:
    return rwkv_card_info(
        reviewer=reviewer,
        card=card,
        fallback_source=fallback_source,
        include_after_review=include_after_review,
        request_retry=request_retry,
        wait_for_backend=wait_for_backend,
    ).rows


def rwkv_card_info(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvCardInfo:
    with rwkv_trace.span("card_info", card_id=_card_id(card)) as trace:
        try:
            trace["gen"] = _reviewer_backend_state_generation(_reviewer_backend)
        except Exception:
            pass
        return _rwkv_card_info(
            reviewer=reviewer,
            card=card,
            fallback_source=fallback_source,
            include_after_review=include_after_review,
            request_retry=request_retry,
            wait_for_backend=wait_for_backend,
        )


def _rwkv_card_info(
    *,
    reviewer: object,
    card: object,
    fallback_source: str,
    include_after_review: bool = True,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvCardInfo:
    card_id = _card_id(card)
    if not rwkv_review_active(reviewer, card):
        diagnostics = current_reviewer_diagnostics(
            reviewer,
            card,
            fallback_source=fallback_source,
        )
        if diagnostics is not None:
            if card_id is not None:
                _set_rwkv_card_info_score(reviewer, card_id, None)
            return RwkvCardInfo(_card_info_diagnostic_rows(diagnostics))
        if card_id is not None:
            _set_rwkv_card_info_score(reviewer, card_id, None)
        return RwkvCardInfo([])

    if _reviewer_backend is None:
        configure_reviewer_backend_from_environment()
    candidate = _card_info_review_candidate(reviewer, card)
    diagnostics_start = time.perf_counter()
    queried_diagnostics = _queried_card_info_diagnostics(
        reviewer,
        card,
        fallback_source=fallback_source,
        _candidate=candidate,
        request_retry=request_retry,
        wait_for_backend=wait_for_backend,
    )
    rwkv_trace.annotate(diagnostics_ms=rwkv_trace.ms_since(diagnostics_start))
    if queried_diagnostics is None:
        diagnostics = RwkvReviewerDiagnostics(
            retrievability=None,
            retrievability_source=_unavailable_retrievability_source(fallback_source),
        )
        if card_id is not None:
            _set_rwkv_card_info_score(reviewer, card_id, None)
    else:
        diagnostics = queried_diagnostics

    diagnostics = _with_card_info_prediction_details(diagnostics)

    rows = _card_info_diagnostic_rows(diagnostics)
    answer_time = None
    if queried_diagnostics is not None and diagnostics.retrievability is not None:
        answer_time_start = time.perf_counter()
        answer_time = _rwkv_card_info_answer_time_prediction(
            reviewer,
            card,
            candidate=candidate,
            wait_for_backend=wait_for_backend,
        )
        rwkv_trace.annotate(answer_time_ms=rwkv_trace.ms_since(answer_time_start))
        rows.extend(answer_time_card_info_rows(answer_time))
    if rwkv_review_enabled(reviewer, card) and _rwkv_runtime_has_curve():
        rows.extend(
            _rwkv_card_info_next_s90_rows(
                states=_scheduling_states(candidate.reviewer),
                rwkv_s90_overrides=diagnostics.s90_overrides,
            )
        )
    if include_after_review and rwkv_review_active(reviewer, card):
        after_review_start = time.perf_counter()
        rows.extend(
            rwkv_card_info_after_review_rows(
                reviewer,
                card,
                _candidate=candidate,
                request_retry=request_retry,
                wait_for_backend=wait_for_backend,
            )
        )
        rwkv_trace.annotate(after_review_ms=rwkv_trace.ms_since(after_review_start))
    return RwkvCardInfo(
        rows,
        answer_time_recall_curve(answer_time, diagnostics.button_probabilities),
    )


def _rwkv_card_info_answer_time_prediction(
    reviewer: object,
    card: object,
    *,
    candidate: RwkvReviewCandidate,
    wait_for_backend: bool,
) -> RwkvAnswerTimePrediction | None:
    """Predicted answer times from the runtime's optional answer-time head
    (an instant-only model alone uses its own head; a pair uses its instant
    model's head when it has one, else its two-head model's); no rows
    without a head or for a new card, and with an older head (format 1) for
    a card last reviewed today. The answer time is front + back: question
    shown -> grade press, capped at the preset's maximum answer seconds."""
    backend = _reviewer_backend
    card_id = _card_id(card)
    has_head = getattr(backend, "has_answer_time_head", None)
    predict = getattr(backend, "predict_answer_time", None)
    if card_id is None or not callable(has_head) or not callable(predict):
        return None
    try:
        if not has_head() or not _prepare_reviewer_backend_for_card_info(reviewer):
            return None
        try:
            _refresh_rwkv_answer_time_recalibration(reviewer, backend)
        except Exception:
            logger.debug("RWKV answer-time recalibration not started", exc_info=True)
        features = _rwkv_answer_time_history_features(reviewer, card_id)
        if features is None:
            return None
        state_token = _capture_reviewer_backend_prediction_state_token(
            reviewer,
            expected_backend=backend,
        )
        if state_token is None:
            return None
        access_start = time.perf_counter()
        with _try_reviewer_backend_prediction_access(
            expected_state_token=state_token,
            wait_timeout_seconds=(
                _RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS if wait_for_backend else None
            ),
        ) as current_backend:
            rwkv_trace.annotate(access_wait_ms=rwkv_trace.ms_since(access_start))
            if current_backend is not backend:
                return None
            predict_start = time.perf_counter()
            prediction = predict(candidate, features)
            rwkv_trace.annotate(head_predict_ms=rwkv_trace.ms_since(predict_start))
    except Exception:
        logger.debug("RWKV card info answer time unavailable", exc_info=True)
        return None
    return prediction


_rwkv_answer_time_recalibration_lock = threading.Lock()
# (backend, collection) -> the Anki day from which the fit must be redone
# (the next 7-day block, or tomorrow after a short history or a failure);
# None while a fit runs.
_rwkv_answer_time_recalibration_until: dict[tuple[int, int], int | None] = {}


def _refresh_rwkv_answer_time_recalibration(reviewer: object, backend: object) -> None:
    """Start the background fit of the rolling recalibration of the timed
    answer-time probabilities (SM175) when the backend has none for today's
    7-day block. It replays the canonical history on a private copy of the
    model; until it is set, Card Info shows the raw values."""
    from aqt.rwkv_history import history_fingerprint_request

    fit = getattr(backend, "fit_answer_time_recalibration", None)
    collection = _collection(reviewer)
    build = getattr(
        getattr(collection, "_backend", None), "rwkv_historical_review_inputs", None
    )
    today = getattr(_timing_today(reviewer), "days_elapsed", None)
    if not callable(fit) or not callable(build) or not isinstance(today, int):
        return
    key = (id(backend), id(collection))
    with _rwkv_answer_time_recalibration_lock:
        if key in _rwkv_answer_time_recalibration_until:
            until = _rwkv_answer_time_recalibration_until[key]
            if until is None or today < until:
                return
        _rwkv_answer_time_recalibration_until[key] = None
    try:
        ignored = frozenset(
            _rwkv_state_cache_ignored_review_ids(
                _read_rwkv_state_cache_metadata(reviewer)
            )
        )
        request = scheduler_pb2.RwkvHistoricalReviewInputsRequest(
            history=history_fingerprint_request(reviewer, ignored)
        )
    except Exception:
        with _rwkv_answer_time_recalibration_lock:
            _rwkv_answer_time_recalibration_until[key] = today + 1
        raise

    def run() -> None:
        until = today + 1
        try:
            history = build(request)
            reviews = [review_input_from_row(row) for row in history.reviews]
            encoded = fit(reviews, today)
            del reviews
            if encoded is not None:
                # The fit holds for its block: refit from the next one.
                until = int(encoded[2])
        except Exception:
            logger.debug("RWKV answer-time recalibration unavailable", exc_info=True)
        finally:
            with _rwkv_answer_time_recalibration_lock:
                _rwkv_answer_time_recalibration_until[key] = until

    threading.Thread(
        target=run, name="rwkv-answer-time-recalibration", daemon=True
    ).start()


def _rwkv_answer_time_history_features(
    reviewer: object,
    card_id: int,
) -> list[float] | None:
    """The answer-time head's 26 history features for one card after the
    collection's whole canonical RWKV history. The backend keeps the history
    cached and updates it incrementally, so no key is checked here."""
    collection = _collection(reviewer)
    build = getattr(
        getattr(collection, "_backend", None),
        "rwkv_answer_time_history_features",
        None,
    )
    db = getattr(collection, "db", None)
    if not callable(build) or db is None:
        return None
    metadata_start = time.perf_counter()
    ignored = frozenset(
        _rwkv_state_cache_ignored_review_ids(_read_rwkv_state_cache_metadata(reviewer))
    )
    rwkv_trace.annotate(metadata_read_ms=rwkv_trace.ms_since(metadata_start))

    from aqt.rwkv_history import history_fingerprint_request

    request_start = time.perf_counter()
    history = history_fingerprint_request(reviewer, ignored)
    rwkv_trace.annotate(history_request_ms=rwkv_trace.ms_since(request_start))
    features_start = time.perf_counter()
    response = build(history=history, card_ids=[card_id])
    rwkv_trace.annotate(features_native_ms=rwkv_trace.ms_since(features_start))
    for row in response.cards:
        if row.card_id == card_id and len(row.features) == ANSWER_TIME_FEATURES:
            return [float(value) for value in row.features]
    return None


def _card_info_diagnostic_rows(
    diagnostics: RwkvReviewerDiagnostics,
) -> list[tuple[str, str]]:
    rows = [
        ("RWKV computed R", _format_retrievability(diagnostics.retrievability)),
    ]
    if diagnostics.button_probabilities is not None:
        rows.append(
            (
                "RWKV : Answer Button Probability",
                _format_button_probabilities(diagnostics.button_probabilities),
            )
        )
    rows.append(("Retrievability source", diagnostics.retrievability_source))
    return rows


def _with_card_info_prediction_details(
    diagnostics: RwkvReviewerDiagnostics,
) -> RwkvReviewerDiagnostics:
    button_probabilities = diagnostics.button_probabilities
    if button_probabilities is not None and diagnostics.retrievability is not None:
        button_probabilities = _rwkv_button_probabilities_with_retrievability(
            button_probabilities,
            diagnostics.retrievability,
        )

    return RwkvReviewerDiagnostics(
        retrievability=diagnostics.retrievability,
        retrievability_source=diagnostics.retrievability_source,
        button_probabilities=button_probabilities,
        s90_overrides=diagnostics.s90_overrides,
    )


def _rwkv_card_info_next_s90_rows(
    *,
    states: SchedulingStates | None,
    rwkv_s90_overrides: RwkvIntervalOverride,
) -> list[tuple[str, str]]:
    rwkv_values = tuple(
        getattr(rwkv_s90_overrides, rating) for rating in _RWKV_RATING_FIELDS
    )
    fsrs_values = (
        tuple(
            _s90_for_scheduling_state(getattr(states, rating))
            for rating in _RWKV_RATING_FIELDS
        )
        if states is not None
        else (None, None, None, None)
    )
    return [
        ("RWKV Curve Next S90", _format_next_s90_values(rwkv_values)),
        ("FSRS Next S90", _format_next_s90_values(fsrs_values)),
    ]


def _s90_for_scheduling_state(state: SchedulingState) -> float | None:
    state_kind = state.WhichOneof("kind")
    if state_kind == "normal":
        return _s90_for_normal_scheduling_state(state.normal)
    if state_kind == "filtered" and state.filtered.WhichOneof("kind") == "rescheduling":
        return _s90_for_normal_scheduling_state(
            state.filtered.rescheduling.original_state
        )
    return None


def _s90_for_normal_scheduling_state(normal: Any) -> float | None:
    normal_kind = normal.WhichOneof("kind")
    if normal_kind == "learning":
        return _s90_from_memory_state(normal.learning.memory_state)
    if normal_kind == "review":
        return _s90_from_memory_state(normal.review.memory_state)
    if normal_kind == "relearning":
        return _s90_from_memory_state(
            normal.relearning.learning.memory_state
        ) or _s90_from_memory_state(normal.relearning.review.memory_state)
    return None


def _s90_from_memory_state(memory_state: object) -> float | None:
    value = getattr(memory_state, "stability", None)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    ):
        return float(value)
    return None


def _format_next_s90_values(values: Sequence[float | int | None]) -> str:
    return " ".join(
        f"{label}:{_format_s90_days(value)}"
        for label, value in zip(
            ("Again", "Hard", "Good", "Easy"),
            values,
            strict=True,
        )
    )


def _format_s90_days(value: float | int | None) -> str:
    if value is None or not math.isfinite(value) or value <= 0:
        return "Unavailable"
    amount = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{amount}d"


def rwkv_card_info_after_review_row(
    reviewer: object,
    card: object,
) -> tuple[str, str]:
    """Return the immediate post-review row for compatibility with callers."""

    return rwkv_card_info_after_review_rows(reviewer, card)[0]


def rwkv_card_info_after_review_rows(
    reviewer: object,
    card: object,
    *,
    _candidate: RwkvReviewCandidate | None = None,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> list[tuple[str, str]]:
    try:
        backend = _reviewer_backend
        if backend is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        candidate = _candidate or _card_info_review_candidate(reviewer, card)
        if not rwkv_review_active(candidate.reviewer, candidate.card):
            return _unavailable_rwkv_card_info_after_review_rows()
        if not _prepare_reviewer_backend_for_card_info(reviewer):
            logger.debug(
                "RWKV card info after-review prediction skipped: warm-up pending"
            )
            if request_retry is not None:
                request_retry()
            return _unavailable_rwkv_card_info_after_review_rows()

        state_token = _capture_reviewer_backend_prediction_state_token(
            reviewer, expected_backend=backend
        )
        if state_token is None:
            if request_retry is not None:
                request_retry()
            return _unavailable_rwkv_card_info_after_review_rows()

        card_id = _card_id(candidate.card)
        if card_id is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        identity = rwkv_review_identity(candidate.reviewer, candidate.card)
        if identity is None:
            return _unavailable_rwkv_card_info_after_review_rows()

        query_input = rwkv_review_input(
            reviewer=candidate.reviewer,
            card=candidate.card,
            identity=identity,
            ease=None,
        )
        labeled_eases = (
            ("Again", 1),
            ("Hard", 2),
            ("Good", 3),
            ("Easy", 4),
        )
        answer_inputs = [
            replace(
                query_input,
                is_query=False,
                ease=ease,
                duration_millis=None,
            )
            for _, ease in labeled_eases
        ]
        horizon_inputs = [
            (
                horizon_index,
                replace(
                    query_input,
                    current_elapsed_days=0,
                    current_elapsed_seconds=elapsed_seconds,
                ),
            )
            for horizon_index, (_, elapsed_seconds) in enumerate(
                _RWKV_AFTER_REVIEW_HORIZONS
            )
        ]
        score_batches = _rwkv_card_info_after_review_score_batches(
            reviewer=reviewer,
            backend=backend,
            answer_inputs=answer_inputs,
            horizon_inputs=horizon_inputs,
            request_retry=request_retry,
            state_token=state_token,
            wait_for_backend=wait_for_backend,
        )
        if score_batches is None or len(score_batches) != len(labeled_eases):
            return _unavailable_rwkv_card_info_after_review_rows()

        rows: list[tuple[str, str]] = []
        for horizon_index, (row_label, _) in enumerate(_RWKV_AFTER_REVIEW_HORIZONS):
            values: list[str] = []
            have_prediction = False
            for (rating_label, _), scores in zip(
                labeled_eases,
                score_batches,
                strict=True,
            ):
                score_by_horizon = dict(scores or [])
                retrievability = score_by_horizon.get(horizon_index)
                have_prediction = have_prediction or retrievability is not None
                values.append(
                    f"{rating_label}:{_format_retrievability(retrievability)}"
                )

            rows.append(
                (
                    row_label,
                    " ".join(values)
                    if have_prediction
                    else _unavailable_rwkv_card_info_after_review_value(),
                )
            )

        return rows
    except Exception:
        logger.exception("RWKV card info after-review prediction failed")
        return _unavailable_rwkv_card_info_after_review_rows()


def _rwkv_card_info_after_review_score_batches(
    *,
    reviewer: object,
    backend: RwkvReviewerBackend,
    answer_inputs: Sequence[RwkvReviewInput],
    horizon_inputs: Sequence[tuple[int, RwkvReviewInput]],
    request_retry: Callable[[], None] | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_backend: bool = False,
) -> Sequence[Sequence[tuple[int, float]]] | None:
    with _try_reviewer_backend_prediction_access(
        expected_backend=backend,
        expected_state_token=state_token,
        wait_timeout_seconds=(
            _RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS if wait_for_backend else None
        ),
    ) as current_backend:
        if current_backend is None or not _reviewer_backend_warmed_up(reviewer):
            logger.debug(
                "RWKV card info after-review prediction skipped: backend busy "
                "or state changed"
            )
            if request_retry is not None:
                request_retry()
            return None
        predict_from_warm_up = getattr(
            current_backend,
            "predict_retrievability_after_reviews_from_warm_up",
            None,
        )
        state_generation = _reviewer_backend_state_generation(current_backend)
        if callable(predict_from_warm_up):
            score_batches = cast(
                Sequence[Sequence[tuple[int, float]]] | None,
                predict_from_warm_up(
                    answers=answer_inputs,
                    inputs_by_card_id=horizon_inputs,
                ),
            )
            if score_batches is not None:
                if not _reviewer_backend_prediction_access_is_current(
                    current_backend,
                    expected_state_generation=state_generation,
                    expected_state_token=state_token,
                ) or not _reviewer_backend_warmed_up(reviewer):
                    if request_retry is not None:
                        request_retry()
                    return None
                return score_batches

        cache_snapshot = getattr(current_backend, "cache_snapshot", None)
        predict_after_reviews = getattr(
            current_backend,
            "predict_retrievability_after_reviews",
            None,
        )
        if not callable(cache_snapshot) or not callable(predict_after_reviews):
            return None

        snapshot = cache_snapshot()
        score_batches = cast(
            Sequence[Sequence[tuple[int, float]]] | None,
            predict_after_reviews(
                answers=answer_inputs,
                inputs_by_card_id=horizon_inputs,
                snapshot=snapshot,
            ),
        )
        if not _reviewer_backend_prediction_access_is_current(
            current_backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ) or not _reviewer_backend_warmed_up(reviewer):
            if request_retry is not None:
                request_retry()
            return None
        return score_batches


def _unavailable_rwkv_card_info_after_review_value() -> str:
    return "Again:Unavailable Hard:Unavailable Good:Unavailable Easy:Unavailable"


def _unavailable_rwkv_card_info_after_review_rows() -> list[tuple[str, str]]:
    return [
        (label, _unavailable_rwkv_card_info_after_review_value())
        for label, _ in _RWKV_AFTER_REVIEW_HORIZONS
    ]


def _unavailable_rwkv_card_info_after_review_row() -> tuple[str, str]:
    return _unavailable_rwkv_card_info_after_review_rows()[0]


def rwkv_review_enabled(
    reviewer: object,
    card: object,
) -> bool:
    deck_config = _deck_config_for_deck_id(reviewer, _deck_id(card))
    return isinstance(deck_config, dict) and _rwkv_review_config_enabled(deck_config)


def rwkv_review_active(
    reviewer: object,
    card: object,
) -> bool:
    return _rwkv_review_active_deck_config(reviewer, card) is not None


def _rwkv_collection_config_state(
    reviewer: object,
) -> _RwkvCollectionConfigState:
    col = _collection(reviewer)
    decks = getattr(col, "decks", None)
    all_config = getattr(decks, "all_config", None)
    if not callable(all_config):
        return _RwkvCollectionConfigState(False, False)

    try:
        configs = all_config()
    except Exception:
        logger.debug("failed to read deck configs for RWKV collection state")
        return _RwkvCollectionConfigState(False, False)

    review_enabled = False
    dynamic_preset_replay_enabled = False
    curve_enabled = False
    instant_enabled = False
    for config in configs:
        if not isinstance(config, dict) or not _rwkv_review_config_active(config):
            continue
        review_enabled = True
        curve_enabled = curve_enabled or _rwkv_review_config_enabled(config)
        instant_enabled = instant_enabled or _rwkv_review_instant_order_enabled(config)
        if _rwkv_review_dynamic_preset_replay(config):
            dynamic_preset_replay_enabled = True

    get_config = getattr(col, "get_config", None)
    if callable(get_config):
        try:
            setting = get_config("rwkvDynamicPresetReplay")
            if isinstance(setting, bool):
                dynamic_preset_replay_enabled = setting
        except Exception:
            logger.debug("failed to read global RWKV dynamic preset replay setting")

    return _RwkvCollectionConfigState(
        review_enabled=review_enabled,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        curve_enabled=curve_enabled,
        instant_enabled=instant_enabled,
    )


def _rwkv_review_active_deck_config(
    reviewer: object,
    card: object,
) -> dict[str, object] | None:
    deck_id = _deck_id(card)
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict):
        return None

    return deck_config if _rwkv_review_config_active(deck_config) else None


def rwkv_review_identity(
    reviewer: object,
    card: object,
) -> RwkvReviewIdentity | None:
    card_id = _int_attr(card, "id")
    if card_id is None:
        return None
    deck_id = _deck_id(card)

    return RwkvReviewIdentity(
        card_id=card_id,
        note_id=_int_attr(card, "nid"),
        deck_id=deck_id,
        preset_id=_preset_id(reviewer, card_id, deck_id),
    )


def rwkv_review_input(
    *,
    reviewer: object,
    card: object,
    identity: RwkvReviewIdentity,
    ease: int | None,
    _use_pending_answer: bool = True,
) -> RwkvReviewInput:
    override = getattr(reviewer, _REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR, None)
    if (
        ease is None
        or not isinstance(override, _RwkvAnswerPresetOverride)
        or override.card_id != identity.card_id
        or override.ease != ease
    ):
        override = None

    pending = getattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    if (
        _use_pending_answer
        and ease is not None
        and isinstance(pending, _RwkvPendingAnswerState)
        and pending.card_id == identity.card_id
        and pending.ease == ease
    ):
        if override is not None:
            return replace(
                pending.review_input,
                identity=replace(
                    pending.review_input.identity, preset_id=override.preset_id
                ),
            )
        return pending.review_input

    if override is not None:
        identity = replace(identity, preset_id=override.preset_id)

    current_state = _current_scheduling_state(reviewer)
    state_kind, normal_state_kind = _scheduling_state_kinds(current_state)
    elapsed_days, elapsed_seconds = _scheduling_state_elapsed(current_state)
    deck_config = _rwkv_review_active_deck_config(reviewer, card)
    if (
        normal_state_kind == "new"
        and elapsed_seconds is None
        and isinstance(deck_config, dict)
        and _rwkv_review_first_review_elapsed_from_card_creation(deck_config)
    ):
        elapsed_seconds = _elapsed_seconds_since_card_created(reviewer, card)
        elapsed_days = (
            elapsed_seconds // 86_400 if elapsed_seconds is not None else None
        )

    base_review_state = _rwkv_review_state_for_scheduling_state(
        state_kind=state_kind,
        normal_state_kind=normal_state_kind,
        card_type=_int_attr(card, "type"),
    )
    review_state = base_review_state
    if isinstance(deck_config, dict):
        review_state = _rwkv_review_state_for_live_context(
            reviewer,
            card,
            base_review_state=base_review_state,
        )

    if review_state in (
        int(RwkvReviewState.LEARNING),
        int(RwkvReviewState.REVIEW),
        int(RwkvReviewState.RELEARNING),
        int(RwkvReviewState.FILTERED),
    ):
        elapsed_days, elapsed_seconds = _elapsed_since_card_last_review(
            reviewer,
            card,
        )

    if review_state != base_review_state:
        state_kind, normal_state_kind = _rwkv_review_state_kinds(review_state)
    card_queue = _int_attr(card, "queue")
    if ease is not None or review_state != base_review_state:
        card_queue = _rwkv_review_queue_for_state(review_state, card_queue)

    return RwkvReviewInput(
        identity=identity,
        is_query=ease is None,
        ease=ease,
        duration_millis=_duration_millis(card, ease),
        card_type=review_state,
        card_queue=card_queue,
        card_due=_int_attr(card, "due"),
        interval_days=_int_attr(card, "ivl"),
        ease_factor=_int_attr(card, "factor"),
        reps=_int_attr(card, "reps"),
        lapses=_int_attr(card, "lapses"),
        day_offset=_day_offset(reviewer),
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=_rwkv_target_retentions(
            reviewer=reviewer,
            card=card,
            states=_scheduling_states(reviewer),
            apply_grade_rules=(
                ease is None
                and isinstance(deck_config, dict)
                and _rwkv_review_config_enabled(deck_config)
            ),
        ),
        enforce_grade_order=(
            not isinstance(deck_config, dict)
            or _rwkv_review_enforce_grade_order_config(deck_config)
        ),
    )


def _rwkv_review_state_for_scheduling_state(
    *,
    state_kind: str | None,
    normal_state_kind: str | None,
    card_type: int | None,
) -> int | None:
    if state_kind == "filtered":
        return int(RwkvReviewState.FILTERED)

    normal_states = {
        "new": RwkvReviewState.LEARN_START,
        "learning": RwkvReviewState.LEARNING,
        "review": RwkvReviewState.REVIEW,
        "relearning": RwkvReviewState.RELEARNING,
    }
    if (state := normal_states.get(normal_state_kind)) is not None:
        return int(state)

    # Anki's persistent card types happen to match dataset states 0 through 3.
    return card_type


def _rwkv_review_state_for_live_context(
    reviewer: object,
    card: object,
    *,
    base_review_state: int | None,
    answered_at_millis: int | None = None,
) -> int | None:
    if base_review_state != int(RwkvReviewState.REVIEW):
        return base_review_state

    card_id = _card_id(card)
    previous = (
        _latest_eligible_review_for_card(reviewer, card_id)
        if card_id is not None
        else None
    )
    if previous is None:
        return base_review_state
    previous_id, previous_ease, previous_kind = previous
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(days_elapsed, int) or not isinstance(next_day_at, int):
        return base_review_state

    if answered_at_millis is None or answered_at_millis <= 0:
        now = getattr(timing, "now", None)
        answered_at_millis = (
            now * 1000 if isinstance(now, int) else int(time.time() * 1000)
        )
    if _historical_review_day_offset(
        previous_id,
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
    ) != _historical_review_day_offset(
        answered_at_millis,
        days_elapsed=days_elapsed,
        next_day_at=next_day_at,
    ):
        return base_review_state

    if previous_kind == 1:
        return int(
            RwkvReviewState.RELEARNING
            if previous_ease == 1
            else RwkvReviewState.FILTERED
        )
    if previous_kind == 2:
        return int(
            RwkvReviewState.RELEARNING
            if previous_ease in (1, 2)
            else RwkvReviewState.FILTERED
        )
    if previous_kind == 0:
        return int(RwkvReviewState.FILTERED)
    if previous_kind == 3:
        synthetic_states = getattr(
            reviewer,
            _REVIEWER_SYNTHETIC_ANSWER_STATES_ATTR,
            None,
        )
        synthetic = (
            synthetic_states.get(card_id)
            if isinstance(synthetic_states, dict)
            else None
        )
        if (
            isinstance(synthetic, _RwkvSyntheticAnswerState)
            and synthetic.review_state == int(RwkvReviewState.FILTERED)
            and abs(synthetic.answered_at_millis - previous_id) <= 1_000
        ):
            return int(RwkvReviewState.FILTERED)
    return base_review_state


def _latest_eligible_review_for_card(
    reviewer: object,
    card_id: int,
) -> tuple[int, int, int] | None:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    first = getattr(db, "first", None)
    if not callable(first):
        return None

    try:
        row = first(
            f"""
select id, ease, type
from revlog
where cid = ?1
  and {_rwkv_historical_answer_sql_condition()}
  and id > coalesce((select max(id) from revlog where cid = ?2 and type = 4 and ease = 0 and factor = 0), 0)
  and id > coalesce((select {_rwkv_history_reset_after_sql()} from cards c where c.id = ?1), 0)
order by id desc
limit 1
""",
            card_id,
            card_id,
        )
    except Exception:
        logger.debug("failed to load latest eligible RWKV review for card %s", card_id)
        return None
    if not isinstance(row, Sequence) or len(row) != 3:
        return None
    review_id, ease, review_kind = row
    if not all(isinstance(value, int) for value in row):
        return None
    return review_id, ease, review_kind


def _rwkv_review_state_kinds(review_state: int | None) -> tuple[str | None, str | None]:
    if review_state == int(RwkvReviewState.LEARN_START):
        return "normal", "new"
    if review_state == int(RwkvReviewState.LEARNING):
        return "normal", "learning"
    if review_state == int(RwkvReviewState.REVIEW):
        return "normal", "review"
    if review_state == int(RwkvReviewState.RELEARNING):
        return "normal", "relearning"
    if review_state == int(RwkvReviewState.FILTERED):
        return "filtered", None
    return None, None


def _rwkv_review_queue_for_state(
    review_state: int | None,
    fallback: int | None,
) -> int | None:
    if review_state in (
        int(RwkvReviewState.LEARN_START),
        int(RwkvReviewState.LEARNING),
    ):
        return int(QUEUE_TYPE_LRN)
    if review_state == int(RwkvReviewState.RELEARNING):
        return int(QUEUE_TYPE_DAY_LEARN_RELEARN)
    if review_state in (
        int(RwkvReviewState.REVIEW),
        int(RwkvReviewState.FILTERED),
    ):
        return int(QUEUE_TYPE_REV)
    return fallback


def _rwkv_raw_review_kind(review_state: int | None) -> int | None:
    if review_state in (
        int(RwkvReviewState.LEARN_START),
        int(RwkvReviewState.LEARNING),
    ):
        return 0
    if review_state == int(RwkvReviewState.REVIEW):
        return 1
    if review_state == int(RwkvReviewState.RELEARNING):
        return 2
    if review_state == int(RwkvReviewState.FILTERED):
        return 3
    return None


def _rwkv_answer_input(
    reviewer: object,
    card: object,
    ease: int,
) -> RwkvReviewInput | None:
    identity = rwkv_review_identity(reviewer, card)
    if identity is None:
        return None
    return rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
    )


def _rwkv_target_retentions(
    *,
    reviewer: object,
    card: object,
    states: SchedulingStates | None,
    apply_grade_rules: bool,
) -> tuple[float | None, float | None, float | None, float | None]:
    desired_retention = _rwkv_base_target_retention(reviewer, card)
    retentions: tuple[float, ...] = (desired_retention,) * 4
    if states is not None and getattr(
        states, "dynamic_desired_retention_enabled", False
    ):
        dynamic_retentions = tuple(
            value
            for value in getattr(states, "dynamic_desired_retentions", [])
            if _valid_probability(value)
        )
        if len(dynamic_retentions) == 4:
            retentions = dynamic_retentions

    if apply_grade_rules:
        grade_retentions = _rwkv_grade_retentions(desired_retention)
        retentions = tuple(
            grade_retentions.get(grade, retention)
            for grade, retention in zip(_RWKV_RATING_FIELDS, retentions, strict=True)
        )
    return cast(tuple[float, float, float, float], retentions)


def _rwkv_base_target_retention(reviewer: object, card: object) -> float:
    desired_retention = _reviewer_desired_retention_override(reviewer)
    if desired_retention is None:
        desired_retention = _desired_retention_for_card(reviewer, card)
    if desired_retention is None:
        desired_retention = _RWKV_DEFAULT_TARGET_RETENTION
    return desired_retention


def _rwkv_grade_retentions(desired_retention: float) -> dict[str, float]:
    resolver = _dynamic_desired_retention_api_function("review_grade_retentions")
    if resolver is None:
        return {}
    resolved = resolver(current_desired_retention=desired_retention)
    if not isinstance(resolved, Mapping):
        return {}
    return {
        grade: float(value)
        for grade in _RWKV_RATING_FIELDS
        if _valid_probability(value := resolved.get(grade))
    }


def current_reviewer_curve_grade_retentions(
    reviewer: object, card: object
) -> dict[str, float] | None:
    """Return grade targets used for the current Curve prediction, if applied."""
    prediction = _current_reviewer_prediction(reviewer, card)
    if (
        prediction is None
        or not prediction.interval_override_used
        or not rwkv_review_enabled(reviewer, card)
    ):
        return None
    return _rwkv_grade_retentions(_rwkv_base_target_retention(reviewer, card))


def _reviewer_desired_retention_override(reviewer: object) -> float | None:
    value = getattr(reviewer, "_desired_retention_override", None)
    return value if _valid_probability(value) else None


def _desired_retention_for_card(reviewer: object, card: object) -> float | None:
    card_id = _card_id(card)
    if card_id is not None:
        mw = getattr(reviewer, "mw", None)
        col = getattr(mw, "col", None)
        fsrs_preset_for_card = getattr(col, "fsrs_preset_for_card", None)
        if callable(fsrs_preset_for_card):
            try:
                value = getattr(
                    fsrs_preset_for_card(card_id), "desired_retention", None
                )
            except Exception:
                logger.debug("failed to read FSRS preset desired retention for RWKV")
            else:
                if _valid_probability(value):
                    return cast(float, value)

    deck_config = _deck_config_for_deck_id(reviewer, _deck_id(card))
    if isinstance(deck_config, dict):
        value = deck_config.get(
            "desiredRetention", deck_config.get("desired_retention")
        )
        if _valid_probability(value):
            return cast(float, value)

    return None


def rwkv_curve_scheduling_states(
    reviewer: object,
    card: object,
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride(),
) -> SchedulingStates:
    """Build answer states from RWKV-Curve's unrounded intervals."""

    backend = getattr(_collection(reviewer), "_backend", None)
    build = getattr(backend, "scheduling_states_with_intervals", None)
    card_id = _card_id(card)
    if not callable(build) or card_id is None:
        whole_days = RwkvIntervalOverride(
            **{
                rating: _whole_days(getattr(overrides, rating))
                for rating in _RWKV_RATING_FIELDS
            }
        )
        return apply_review_interval_overrides(states, whole_days, s90_overrides)

    request = scheduler_pb2.SchedulingStatesWithIntervalsRequest(card_id=card_id)
    for rating in _RWKV_RATING_FIELDS:
        interval = getattr(overrides, rating)
        if interval is not None:
            setattr(request, rating, _validated_unrounded_interval(interval))
    rebuilt = SchedulingStates()
    rebuilt.CopyFrom(build(request))
    return apply_review_s90_overrides(rebuilt, overrides, s90_overrides)


def apply_review_s90_overrides(
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride,
) -> SchedulingStates:
    updated_states = SchedulingStates()
    updated_states.CopyFrom(states)
    for rating in _RWKV_RATING_FIELDS:
        if getattr(overrides, rating) is None:
            continue
        s90 = getattr(s90_overrides, rating)
        if s90 is not None:
            _set_review_s90_if_present(
                getattr(updated_states, rating),
                _validated_unrounded_interval(s90),
            )
    return updated_states


def apply_review_interval_overrides(
    states: SchedulingStates,
    overrides: RwkvIntervalOverride,
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride(),
) -> SchedulingStates:
    """Apply RWKV day intervals to review answers without mutating input states."""

    updated_states = SchedulingStates()
    updated_states.CopyFrom(states)

    for rating, interval in (
        ("again", overrides.again),
        ("hard", overrides.hard),
        ("good", overrides.good),
        ("easy", overrides.easy),
    ):
        if interval is None:
            continue
        whole_days = _whole_days(interval)
        assert whole_days is not None
        _set_review_interval_if_present(
            getattr(updated_states, rating),
            whole_days,
        )
        s90 = getattr(s90_overrides, rating)
        if s90 is not None:
            _set_review_s90_if_present(
                getattr(updated_states, rating),
                _validated_unrounded_interval(s90),
            )

    return updated_states


def _validate_prediction(prediction: RwkvReviewPrediction) -> None:
    if prediction.retrievability is not None and not _valid_probability(
        prediction.retrievability
    ):
        raise ValueError("retrievability must be between 0 and 1")
    if prediction.curve_retrievability is not None and not _valid_probability(
        prediction.curve_retrievability
    ):
        raise ValueError("curve retrievability must be between 0 and 1")
    if prediction.button_probabilities is not None and not _valid_button_probabilities(
        prediction.button_probabilities
    ):
        raise ValueError("button probabilities must be four values between 0 and 1")
    if prediction.current_interval is not None:
        _validated_interval(prediction.current_interval)
    if prediction.current_s90 is not None:
        _validated_unrounded_interval(prediction.current_s90)
    for rating in _RWKV_RATING_FIELDS:
        interval = getattr(prediction.interval_overrides, rating)
        if interval is not None:
            _validated_unrounded_interval(interval)
        s90 = getattr(prediction.s90_overrides, rating)
        if s90 is not None:
            _validated_unrounded_interval(s90)


def _store_reviewer_prediction(
    reviewer: object,
    card: object,
    prediction: RwkvReviewPrediction,
    *,
    review_enabled: bool,
    interval_override_used: bool,
) -> None:
    card_id = _card_id(card)
    if card_id is None:
        return

    setattr(
        reviewer,
        _REVIEWER_PREDICTION_ATTR,
        RwkvReviewerPrediction(
            card_id=card_id,
            retrievability=prediction.retrievability,
            review_enabled=review_enabled,
            interval_override_used=interval_override_used,
            s90_overrides=prediction.s90_overrides,
            button_probabilities=prediction.button_probabilities,
            review_card_generation=getattr(reviewer, "_review_card_generation", None),
        ),
    )


def _current_reviewer_prediction(
    reviewer: object,
    card: object,
) -> RwkvReviewerPrediction | None:
    prediction = getattr(reviewer, _REVIEWER_PREDICTION_ATTR, None)
    if not isinstance(prediction, RwkvReviewerPrediction):
        return None
    if prediction.card_id != _card_id(card):
        return None
    if prediction.review_card_generation != getattr(
        reviewer, "_review_card_generation", None
    ):
        return None

    return prediction


def _rwkv_pending_answer_review_input(
    *,
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
    review_state: int,
    answered_at_millis: int,
) -> RwkvReviewInput | None:
    identity = rwkv_review_identity(reviewer, card)
    if identity is None:
        return None

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
        _use_pending_answer=False,
    )
    day_offset, elapsed_days, elapsed_seconds = _rwkv_answer_elapsed(
        reviewer=reviewer,
        card=card,
        review_state=review_state,
        answered_at_millis=answered_at_millis,
    )
    state_kind, normal_state_kind = _rwkv_review_state_kinds(review_state)
    return replace(
        review_input,
        duration_millis=_rwkv_answer_duration_millis(answer, card, ease),
        card_type=review_state,
        card_queue=_rwkv_review_queue_for_state(
            review_state,
            _int_attr(card, "queue"),
        ),
        day_offset=day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
    )


def _rwkv_answer_elapsed(
    *,
    reviewer: object,
    card: object,
    review_state: int,
    answered_at_millis: int,
) -> tuple[int | None, int | None, int | None]:
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    have_scheduler_days = isinstance(days_elapsed, int) and isinstance(next_day_at, int)
    day_offset = (
        _historical_review_day_offset(
            answered_at_millis,
            days_elapsed=days_elapsed,
            next_day_at=next_day_at,
        )
        if have_scheduler_days
        else _day_offset(reviewer)
    )

    card_id = _card_id(card)
    previous = (
        _latest_eligible_review_for_card(reviewer, card_id)
        if card_id is not None and review_state != int(RwkvReviewState.LEARN_START)
        else None
    )
    if previous is not None:
        previous_review_id = previous[0]
        elapsed_seconds = max(
            0,
            (answered_at_millis - previous_review_id) // 1000,
        )
        elapsed_days = (
            max(
                0,
                day_offset
                - _historical_review_day_offset(
                    previous_review_id,
                    days_elapsed=days_elapsed,
                    next_day_at=next_day_at,
                ),
            )
            if have_scheduler_days and day_offset is not None
            else None
        )
        return day_offset, elapsed_days, elapsed_seconds

    return day_offset, -1, -1


def _rwkv_answer_duration_millis(
    answer: object,
    card: object,
    ease: int,
) -> int | None:
    duration_millis = _int_value(getattr(answer, "milliseconds_taken", None))
    if duration_millis is None:
        return _duration_millis(card, ease)

    duration_millis = max(0, duration_millis)
    time_limit = getattr(card, "time_limit", None)
    if not callable(time_limit):
        return duration_millis

    try:
        limit_millis = _int_value(time_limit())
    except Exception:
        logger.debug("failed to read answer time limit for RWKV review input")
        return duration_millis

    return (
        min(duration_millis, max(0, limit_millis))
        if limit_millis is not None
        else duration_millis
    )


def _rwkv_factor_zero_rescheduled_learning_kind(
    current_state: SchedulingState | None,
    answer: object,
) -> str | None:
    next_state = getattr(answer, "new_state", None)
    if not isinstance(current_state, SchedulingState) or not isinstance(
        next_state, SchedulingState
    ):
        return None
    for state in (current_state, next_state):
        if (
            state.WhichOneof("kind") != "filtered"
            or state.filtered.WhichOneof("kind") != "rescheduling"
        ):
            return None
    original_kind = current_state.filtered.rescheduling.original_state.WhichOneof(
        "kind"
    )
    next_original = next_state.filtered.rescheduling.original_state
    if (
        original_kind in ("new", "learning")
        and next_original.WhichOneof("kind") == "learning"
        and not next_original.learning.HasField("memory_state")
    ):
        return original_kind
    return None


def set_answer_rwkv_metadata(
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    pending = getattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR, None)
    if isinstance(pending, _RwkvPendingAnswerState):
        delattr(reviewer, _REVIEWER_PENDING_ANSWER_STATE_ATTR)

    deck_config = _rwkv_review_active_deck_config(reviewer, card)
    if deck_config is not None:
        current_state = _current_scheduling_state(reviewer)
        state_kind, normal_state_kind = _scheduling_state_kinds(current_state)
        base_review_state = _rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=_int_attr(card, "type"),
        )
        if state_kind == "filtered" and (
            original_kind := _rwkv_factor_zero_rescheduled_learning_kind(
                current_state, answer
            )
        ):
            # A factor-0 Filtered row is cramming and would disappear from replay.
            base_review_state = _rwkv_review_state_for_scheduling_state(
                state_kind="normal",
                normal_state_kind=original_kind,
                card_type=_int_attr(card, "type"),
            )
        answered_at_millis = _int_attr(answer, "answered_at_millis")
        if answered_at_millis is None or answered_at_millis <= 0:
            timing = _timing_today(reviewer)
            now = getattr(timing, "now", None)
            answered_at_millis = (
                now * 1000 if isinstance(now, int) else int(time.time() * 1000)
            )
        review_state = _rwkv_review_state_for_live_context(
            reviewer,
            card,
            base_review_state=base_review_state,
            answered_at_millis=answered_at_millis,
        )
        card_id = _card_id(card)
        review_kind = _rwkv_raw_review_kind(review_state)
        if (
            review_kind is not None
            and card_id is not None
            and isinstance(review_state, int)
        ):
            review_input = _rwkv_pending_answer_review_input(
                answer=answer,
                reviewer=reviewer,
                card=card,
                ease=ease,
                review_state=review_state,
                answered_at_millis=answered_at_millis,
            )
            setattr(answer, "rwkv_review_kind", review_kind)
            if review_input is not None:
                setattr(
                    reviewer,
                    _REVIEWER_PENDING_ANSWER_STATE_ATTR,
                    _RwkvPendingAnswerState(
                        card_id,
                        ease,
                        review_state,
                        base_review_state,
                        answered_at_millis,
                        review_input,
                    ),
                )

    prediction = _current_reviewer_prediction(reviewer, card)
    if prediction is None or not prediction.review_enabled:
        return

    if _valid_probability(prediction.retrievability):
        setattr(answer, "rwkv_retrievability", float(prediction.retrievability))

    if not prediction.interval_override_used:
        return

    s90 = _s90_for_ease(prediction.s90_overrides, ease)
    if s90 is None:
        return
    if not math.isfinite(s90) or s90 <= 0:
        logger.debug("invalid RWKV S90 ignored for answer: %s", s90)
        return

    setattr(answer, "rwkv_s90", float(s90))


def set_answer_rwkv_s90(
    answer: object,
    reviewer: object,
    card: object,
    ease: int,
) -> None:
    set_answer_rwkv_metadata(answer, reviewer, card, ease)


def _s90_for_ease(overrides: RwkvIntervalOverride, ease: int) -> float | None:
    if 1 <= ease <= len(_RWKV_RATING_FIELDS):
        return cast(float | None, getattr(overrides, _RWKV_RATING_FIELDS[ease - 1]))
    return None


def _queried_card_info_diagnostics(
    reviewer: object,
    card: object,
    *,
    fallback_source: str,
    _candidate: RwkvReviewCandidate | None = None,
    request_retry: Callable[[], None] | None = None,
    wait_for_backend: bool = False,
) -> RwkvReviewerDiagnostics | None:
    backend = _reviewer_backend
    if backend is None:
        return None

    card_id = _card_id(card)
    if card_id is None:
        return None

    try:
        review_enabled = rwkv_review_active(reviewer, card)
        if review_enabled and not _prepare_reviewer_backend_for_card_info(reviewer):
            logger.debug("RWKV card info prediction skipped: warm-up pending")
            if request_retry is not None:
                request_retry()
            return None
        state_token = _capture_reviewer_backend_prediction_state_token(
            reviewer,
            expected_backend=backend,
        )
        if state_token is None:
            if request_retry is not None:
                request_retry()
            return None
        with _try_reviewer_backend_prediction_access(
            expected_state_token=state_token,
            wait_timeout_seconds=(
                _RWKV_CARD_INFO_PREDICTION_WAIT_SECONDS if wait_for_backend else None
            ),
        ) as current_backend:
            if current_backend is None:
                if request_retry is not None:
                    request_retry()
                return None
            candidate = _candidate or _card_info_review_candidate(reviewer, card)
            review_enabled = rwkv_review_active(candidate.reviewer, candidate.card)
            predictions = _predict_review_batch_with_backend(
                [candidate],
                current_backend,
            )
            prediction = predictions[0] if predictions else None
            if prediction is None:
                return None

            _validate_prediction(prediction)
            reviewer_prediction = RwkvReviewerPrediction(
                card_id=card_id,
                retrievability=prediction.retrievability,
                review_enabled=review_enabled,
                interval_override_used=(
                    review_enabled
                    and _has_interval_overrides(prediction.interval_overrides)
                ),
                s90_overrides=prediction.s90_overrides,
                button_probabilities=prediction.button_probabilities,
            )
            diagnostics = RwkvReviewerDiagnostics(
                retrievability=reviewer_prediction.retrievability,
                retrievability_source=_retrievability_source(
                    reviewer_prediction,
                    fallback_source,
                ),
                button_probabilities=reviewer_prediction.button_probabilities,
                s90_overrides=reviewer_prediction.s90_overrides,
            )
            with _reviewer_backend_state_lock:
                if not _reviewer_backend_prediction_access_is_current(
                    current_backend,
                    expected_state_token=state_token,
                ):
                    if request_retry is not None:
                        request_retry()
                    return None
                _set_rwkv_card_info_score(
                    reviewer,
                    card_id,
                    diagnostics.retrievability,
                    prediction.curve_retrievability,
                    collection_backend=state_token.collection_backend,
                )
            return diagnostics
    except Exception:
        logger.exception("RWKV card info prediction failed")
        return None


def _card_info_review_candidate(reviewer: object, card: object) -> RwkvReviewCandidate:
    states = _scheduling_states_for_card(reviewer, card)
    if states is not None:
        context = SimpleNamespace(
            mw=getattr(reviewer, "mw", None),
            _v3=SimpleNamespace(states=states),
        )
        return RwkvReviewCandidate(reviewer=context, card=card)

    candidate = _shared_card_info_review_candidate(reviewer, card)
    if candidate is not None:
        return candidate

    return RwkvReviewCandidate(reviewer=reviewer, card=card)


def _shared_card_info_review_candidate(
    reviewer: object,
    card: object,
) -> RwkvReviewCandidate | None:
    card_id = _card_id(card)
    if card_id is None:
        return None

    timing = _timing_today(reviewer)
    if timing is None:
        return None

    loaded_cards = _rwkv_cards_for_ids(reviewer, [card_id], reason="card info")
    if len(loaded_cards) != 1:
        return None

    loaded_card = loaded_cards[0]
    states = _stats_graph_scheduling_states(
        loaded_card,
        timing,
        include_suspended_review=True,
    )
    if states is None:
        return None

    deck_config = _deck_config_for_deck_id(reviewer, loaded_card.current_deck_id())
    if not isinstance(deck_config, dict):
        return None

    context = _stats_graph_reviewer_context(
        deck_config=deck_config,
        states=states,
        timing=timing,
        resolved_preset_id=_resolved_fsrs_preset_ids(reviewer, [card_id]).get(card_id),
    )
    return RwkvReviewCandidate(reviewer=context, card=loaded_card)


def _scheduling_states_for_card(
    reviewer: object,
    card: object,
) -> SchedulingStates | None:
    card_id = _card_id(card)
    if card_id is None:
        return None

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    sched = getattr(col, "sched", None)
    get_scheduling_states = getattr(sched, "get_scheduling_states", None)
    if not callable(get_scheduling_states):
        return None

    try:
        states = get_scheduling_states(card_id)
    except Exception:
        logger.debug("failed to read scheduling states for RWKV card info")
        return None

    return states if isinstance(states, SchedulingStates) else None


def _retrievability_source(
    prediction: RwkvReviewerPrediction,
    fallback_source: str,
) -> str:
    if prediction.review_enabled and _valid_probability(prediction.retrievability):
        return "RWKV"
    if prediction.review_enabled:
        return f"{fallback_source} (RWKV unavailable)"
    return f"{fallback_source} (RWKV disabled)"


def _unavailable_retrievability_source(fallback_source: str) -> str:
    if _reviewer_backend is None:
        return f"{fallback_source} (RWKV backend unavailable)"
    return f"{fallback_source} (RWKV unavailable)"


def _format_retrievability(retrievability: float | None) -> str:
    if retrievability is None:
        return "Unavailable"

    return f"{retrievability * 100:.0f}%"


def _format_button_probabilities(probabilities: RwkvButtonProbabilities) -> str:
    return " ".join(
        f"{label}:{_format_retrievability(probability)}"
        for label, probability in zip(
            ("Again", "Hard", "Good", "Easy"),
            probabilities,
            strict=True,
        )
    )


def _rwkv_button_probabilities_with_retrievability(
    probabilities: RwkvButtonProbabilities | None,
    retrievability: float,
) -> RwkvButtonProbabilities | None:
    if probabilities is None or not _valid_probability(retrievability):
        return probabilities

    successful = probabilities[1] + probabilities[2] + probabilities[3]
    if successful <= 0:
        return probabilities

    scale = retrievability / successful
    return (
        1.0 - retrievability,
        probabilities[1] * scale,
        probabilities[2] * scale,
        probabilities[3] * scale,
    )


def _valid_button_probabilities(value: object) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        return False
    if len(value) != 4:
        return False

    total = 0.0
    for probability in value:
        if not _valid_probability(probability):
            return False
        total += float(probability)

    return math.isclose(total, 1.0, abs_tol=0.01)


def _card_id(card: object) -> int | None:
    return _int_attr(card, "id")


def _deck_id(card: object) -> int | None:
    current_deck_id = getattr(card, "current_deck_id", None)
    if callable(current_deck_id):
        try:
            value = current_deck_id()
            if isinstance(value, int):
                return value
        except Exception:
            logger.debug("failed to read current deck id for RWKV review input")

    return _int_attr(card, "did")


def _preset_id(
    reviewer: object,
    card_id: int,
    deck_id: int | None,
) -> int | None:
    resolved_preset_id = _resolved_fsrs_preset_id(reviewer, card_id)
    if resolved_preset_id is not None:
        return _stable_preset_id(resolved_preset_id)

    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if isinstance(deck_config, dict):
        value = deck_config.get("id")
        if isinstance(value, int):
            return value

    return None


def _preset_ids_for_card_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, int]:
    return {
        card_id: _stable_preset_id(preset_id)
        for card_id, preset_id in _resolved_fsrs_preset_ids(
            reviewer,
            card_ids,
        ).items()
    }


def _resolved_fsrs_preset_id(
    reviewer: object, card_id: int, *, refresh: bool = False
) -> str | None:
    resolved_preset_id = getattr(reviewer, "_rwkv_resolved_preset_id", None)
    if isinstance(resolved_preset_id, str) and resolved_preset_id:
        return resolved_preset_id

    cache = _resolved_preset_id_cache.setdefault(
        _preset_id_cache_key(reviewer),
        {},
    )
    if not refresh and card_id in cache:
        return cache[card_id]

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    fsrs_preset_for_card = getattr(col, "fsrs_preset_for_card", None)
    if not callable(fsrs_preset_for_card):
        return None

    try:
        preset_id = getattr(fsrs_preset_for_card(card_id), "id", None)
    except Exception:
        logger.debug("failed to resolve FSRS preset for RWKV review input")
        return None

    if isinstance(preset_id, str) and preset_id:
        cache[card_id] = preset_id
        return preset_id

    return None


def _resolved_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, str]:
    return _resolve_fsrs_preset_ids(reviewer, card_ids, refresh=False)


def _refresh_resolved_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, str]:
    return _resolve_fsrs_preset_ids(reviewer, card_ids, refresh=True)


def _resolve_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    refresh: bool = False,
) -> dict[int, str]:
    if not card_ids:
        return {}

    collection_key = _preset_id_cache_key(reviewer)
    cache = _resolved_preset_id_cache.setdefault(collection_key, {})
    # Keep validated entries visible while the backend resolves fresh assignments.
    resolved = (
        {}
        if refresh
        else {card_id: cache[card_id] for card_id in card_ids if card_id in cache}
    )
    missing_card_ids = [card_id for card_id in card_ids if card_id not in resolved]
    if not missing_card_ids:
        logger.debug(
            "RWKV FSRS preset ids resolved from cache: cards=%s",
            len(card_ids),
        )
        return resolved

    start = time.monotonic()
    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    get_preset_ids = getattr(backend, "get_fsrs_preset_ids_for_cards", None)
    if callable(get_preset_ids):
        try:
            logger.debug(
                "RWKV FSRS preset resolve started: cards=%s cached=%s missing=%s",
                len(card_ids),
                len(resolved),
                len(missing_card_ids),
            )
            response = get_preset_ids(missing_card_ids)
            batch_resolved = _fsrs_preset_ids_response_items(response)
            cache.update(batch_resolved)
            resolved.update(batch_resolved)
            if refresh:
                for card_id in card_ids:
                    if card_id not in resolved:
                        cache.pop(card_id, None)
            logger.debug(
                "RWKV FSRS preset resolve finished: cards=%s cached=%s "
                "missing=%s resolved=%s elapsed_ms=%.1f",
                len(card_ids),
                len(card_ids) - len(missing_card_ids),
                len(missing_card_ids),
                len(resolved),
                (time.monotonic() - start) * 1000,
            )
            return resolved
        except Exception:
            logger.debug("failed to batch-resolve FSRS presets for RWKV review input")

    for card_id in missing_card_ids:
        preset_id = _resolved_fsrs_preset_id(reviewer, card_id, refresh=refresh)
        if preset_id is not None:
            cache[card_id] = preset_id
            resolved[card_id] = preset_id
    if refresh:
        for card_id in card_ids:
            if card_id not in resolved:
                cache.pop(card_id, None)
    logger.debug(
        "RWKV FSRS preset per-card resolve finished: cards=%s cached=%s missing=%s "
        "resolved=%s elapsed_ms=%.1f",
        len(card_ids),
        len(card_ids) - len(missing_card_ids),
        len(missing_card_ids),
        len(resolved),
        (time.monotonic() - start) * 1000,
    )
    return resolved


def _preset_id_cache_key(reviewer: object) -> tuple[int, str | None]:
    col = _collection(reviewer)
    path = getattr(col, "path", None)
    return (id(col), path if isinstance(path, str) else None)


def _invalidate_resolved_preset_id_cache(
    reviewer: object,
    *,
    card_ids: Sequence[int] | None = None,
) -> None:
    cache = _resolved_preset_id_cache.get(_preset_id_cache_key(reviewer))
    if cache is None:
        return
    if card_ids is None:
        cache.clear()
    else:
        for card_id in card_ids:
            cache.pop(card_id, None)


def _fsrs_preset_ids_response_items(response: object) -> dict[int, str]:
    resolved: dict[int, str] = {}
    items = getattr(response, "items", None)
    if items is None or callable(items):
        items = response

    try:
        iterator = iter(items)
    except TypeError:
        return resolved

    for item in iterator:
        card_id = getattr(item, "card_id", None)
        preset_id = getattr(item, "preset_id", None)
        if isinstance(card_id, int) and isinstance(preset_id, str) and preset_id:
            resolved[card_id] = preset_id
    return resolved


@lru_cache(maxsize=256)
def _stable_preset_id(preset_id: str) -> int:
    if preset_id.isdecimal():
        return int(preset_id)

    digest = hashlib.blake2b(preset_id.encode("utf8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 63) - 1)


def _deck_config_for_deck_id(
    reviewer: object,
    deck_id: int | None,
) -> object | None:
    if deck_id is None:
        return None

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    decks = getattr(col, "decks", None)
    config_dict_for_deck_id = getattr(decks, "config_dict_for_deck_id", None)
    if not callable(config_dict_for_deck_id):
        return None

    try:
        return config_dict_for_deck_id(deck_id)
    except Exception:
        logger.debug("failed to read deck config for RWKV review input")
        return None


def _reviewer_backend_warmed_up(reviewer: object) -> bool:
    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        return True
    with _reviewer_backend_state_lock:
        return (
            key in _reviewer_backend_warmup_states
            and key not in _reviewer_backend_warmup_pending_generations
        )


def defer_reviewer_backend_cache_restore(
    reviewer: object,
    *,
    reason: str,
) -> None:
    """Keep review-time prediction readers from restoring a known-stale cache."""

    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        return
    with _reviewer_backend_state_lock:
        if _reviewer_backend is None or id(_reviewer_backend) != key[0]:
            return
        generation = _reviewer_backend_warmup_generations.get(key, 0)
        _reviewer_backend_cold_fallback_generations[key] = generation
    logger.debug(
        "RWKV review-time cache restore deferred: reason=%s generation=%s",
        reason,
        generation,
    )


def _resident_state_identity(
    history: RwkvHistoricalReviewInputs,
) -> RwkvResidentStateIdentity:
    if not _rwkv_history_hash_is_valid(history.history_hash):
        raise ValueError("missing resident RWKV history identity")
    if not history.replay_key:
        raise ValueError("missing resident RWKV replay identity")
    return RwkvResidentStateIdentity(
        last_review_id=history.last_review_id,
        review_count=history.review_count,
        history_hash=history.history_hash,
        replay_key=history.replay_key,
    )


def _invalidate_reviewer_backend_state(
    reviewer: object,
    *,
    reason: str,
    preserve_cold_fallback: bool = False,
    keep_revalidation_candidate: bool = False,
    expected_mutation_context: _ReviewerBackendMutationContext | None = None,
) -> None:
    invalidated = False
    was_warm = False
    generation = 0
    with _reviewer_backend_state_lock:
        if expected_mutation_context is not None and not (
            _reviewer_backend_mutation_context_is_current(
                expected_mutation_context,
                reviewer,
            )
        ):
            return
        mw = getattr(reviewer, "mw", None)
        if mw is not None:
            _set_rwkv_state_cache_recovery_failed(mw, False)
        key = _reviewer_backend_warmup_key(reviewer)
        _clear_rwkv_review_queue_score_cache()
        _clear_rwkv_forecast_replay_cache()
        if (
            key is not None
            and _reviewer_backend is not None
            and id(_reviewer_backend) == key[0]
        ):
            invalidated = True
            was_warm = key in _reviewer_backend_warmup_states
            previous_generation = _reviewer_backend_warmup_generations.get(key, 0)
            cold_fallback = (
                _reviewer_backend_cold_fallback_generations.get(key)
                == previous_generation
            )
            identity = _reviewer_backend_warmup_states.pop(key, None)
            _reviewer_backend_prepared_learning_restarts.pop(key, None)
            _rwkv_memorised_history_identity_cache.pop(key, None)
            generation = previous_generation + 1
            _reviewer_backend_warmup_generations[key] = generation
            candidate = _reviewer_backend_revalidation_candidates.get(key)
            if keep_revalidation_candidate and identity is not None:
                _reviewer_backend_revalidation_candidates[key] = (generation, identity)
            elif keep_revalidation_candidate and not was_warm and candidate is not None:
                _reviewer_backend_revalidation_candidates[key] = (
                    generation,
                    candidate[1],
                )
            else:
                _reviewer_backend_revalidation_candidates.pop(key, None)
            if preserve_cold_fallback and cold_fallback:
                _reviewer_backend_cold_fallback_generations[key] = generation
            else:
                _reviewer_backend_cold_fallback_generations.pop(key, None)
            _rwkv_collection_mutation_undo_entries.clear()
            _rwkv_collection_mutation_redo_entries.clear()
        elif key is not None:
            _reviewer_backend_revalidation_candidates.pop(key, None)
    if was_warm:
        _request_rwkv_status_refresh(key=key)
    try:
        _clear_rwkv_review_queue_scores(reviewer)
    except Exception:
        logger.exception(
            "failed to clear RWKV queue scores after resident state invalidation"
        )
    if not invalidated:
        return
    _trace_resident_state_invalidated(reason, was_warm=was_warm, generation=generation)
    logger.debug(
        "RWKV resident state invalidated: reason=%s was_warm=%s generation=%s",
        reason,
        was_warm,
        generation,
    )


def _publish_reviewer_backend_state(
    key: tuple[int, int],
    identity: RwkvResidentStateIdentity,
    *,
    expected_generation: int,
    reviewer: object | None = None,
) -> bool:
    prepared_restarts = (
        _pending_rwkv_learning_restarts(
            reviewer,
            ignored_review_ids=_rwkv_state_cache_ignored_review_ids(
                _read_rwkv_state_cache_metadata(reviewer)
            ),
        )
        if reviewer is not None
        else {}
    )
    with _reviewer_backend_state_lock:
        current_generation = _reviewer_backend_warmup_generations.get(key, 0)
        current_backend_id = (
            id(_reviewer_backend) if _reviewer_backend is not None else None
        )
        backend_changed = current_backend_id != key[0]
        if current_generation == expected_generation and not backend_changed:
            _reviewer_backend_warmup_states[key] = identity
            _reviewer_backend_prepared_learning_restarts[key] = prepared_restarts
            _reviewer_backend_revalidation_candidates.pop(key, None)
            _reviewer_backend_cold_fallback_generations.pop(key, None)
            _rwkv_memorised_history_identity_cache[key] = (
                current_generation,
                identity,
            )
            return True
    logger.debug(
        "discarding invalidated RWKV warm-up result: "
        "expected_generation=%s current_generation=%s backend_changed=%s",
        expected_generation,
        current_generation,
        backend_changed,
    )
    return False


def _mark_reviewer_backend_identity_unknown(
    reviewer: object,
    *,
    reason: str,
    expected_mutation_context: _ReviewerBackendMutationContext | None = None,
) -> None:
    with _reviewer_backend_state_lock:
        if expected_mutation_context is not None and not (
            _reviewer_backend_mutation_context_is_current(
                expected_mutation_context,
                reviewer,
            )
        ):
            return
        key = _reviewer_backend_warmup_key(reviewer)
        if key is None:
            return
        if _reviewer_backend is None or id(_reviewer_backend) != key[0]:
            return
        previous_generation = _reviewer_backend_warmup_generations.get(key, 0)
        cold_fallback = (
            _reviewer_backend_cold_fallback_generations.get(key) == previous_generation
        )
        if key in _reviewer_backend_warmup_states:
            _reviewer_backend_warmup_states[key] = None
        _reviewer_backend_revalidation_candidates.pop(key, None)
        _rwkv_memorised_history_identity_cache.pop(key, None)
        generation = previous_generation + 1
        _reviewer_backend_warmup_generations[key] = generation
        if cold_fallback:
            _reviewer_backend_cold_fallback_generations[key] = generation
        else:
            _reviewer_backend_cold_fallback_generations.pop(key, None)
        _rwkv_review_queue_score_generations.clear()
        _clear_rwkv_forecast_replay_cache()
    rwkv_trace.event("identity_cleared", reason=reason, generation=generation)
    logger.debug(
        "RWKV resident identity cleared: reason=%s generation=%s",
        reason,
        generation,
    )


def _invalidate_reviewer_backend_states(
    backend: object,
    *,
    reason: str,
) -> None:
    backend_id = id(backend)
    with _reviewer_backend_state_lock:
        matching_keys = [
            key
            for key in (
                _reviewer_backend_warmup_states.keys()
                | _reviewer_backend_warmup_generations.keys()
                | _reviewer_backend_warmup_pending_generations.keys()
                | _reviewer_backend_cold_fallback_generations.keys()
                | _reviewer_backend_revalidation_candidates.keys()
                | _rwkv_memorised_history_identity_cache.keys()
            )
            if key[0] == backend_id
        ]
        for key in matching_keys:
            _reviewer_backend_warmup_states.pop(key, None)
            _reviewer_backend_prepared_learning_restarts.pop(key, None)
            _reviewer_backend_revalidation_candidates.pop(key, None)
            _reviewer_backend_cold_fallback_generations.pop(key, None)
            _rwkv_memorised_history_identity_cache.pop(key, None)
            _reviewer_backend_warmup_generations[key] = (
                _reviewer_backend_warmup_generations.get(key, 0) + 1
            )
        if matching_keys:
            _clear_rwkv_review_queue_score_cache()
            _clear_rwkv_forecast_replay_cache()
    if matching_keys:
        _request_rwkv_status_refresh()
        _trace_resident_state_invalidated(reason, collections=len(matching_keys))
        logger.debug(
            "RWKV resident states invalidated: reason=%s collections=%s",
            reason,
            len(matching_keys),
        )


def _mark_reviewer_backend_identities_unknown(
    backend: object,
    *,
    reason: str,
) -> None:
    backend_id = id(backend)
    with _reviewer_backend_state_lock:
        matching_keys = [
            key
            for key in (
                _reviewer_backend_warmup_states.keys()
                | _reviewer_backend_warmup_generations.keys()
                | _reviewer_backend_warmup_pending_generations.keys()
                | _reviewer_backend_cold_fallback_generations.keys()
                | _reviewer_backend_revalidation_candidates.keys()
                | _rwkv_memorised_history_identity_cache.keys()
            )
            if key[0] == backend_id
        ]
        for key in matching_keys:
            if key in _reviewer_backend_warmup_states:
                _reviewer_backend_warmup_states[key] = None
            _reviewer_backend_revalidation_candidates.pop(key, None)
            _reviewer_backend_cold_fallback_generations.pop(key, None)
            _rwkv_memorised_history_identity_cache.pop(key, None)
            _reviewer_backend_warmup_generations[key] = (
                _reviewer_backend_warmup_generations.get(key, 0) + 1
            )
        if matching_keys:
            _rwkv_review_queue_score_generations.clear()
    if matching_keys:
        rwkv_trace.event(
            "identity_cleared", reason=reason, collections=len(matching_keys)
        )
        logger.debug(
            "RWKV resident identities cleared: reason=%s collections=%s",
            reason,
            len(matching_keys),
        )


def _begin_forced_reviewer_backend_warmup_with_execution_locked(
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
) -> _ReviewerBackendWarmupStart:
    with _reviewer_backend_state_lock:
        if _reviewer_backend is not backend:
            return _ReviewerBackendWarmupStart(None, False)
        _reviewer_backend_warmup_states.pop(key, None)
        _reviewer_backend_revalidation_candidates.pop(key, None)
        _reviewer_backend_cold_fallback_generations.pop(key, None)
        _rwkv_memorised_history_identity_cache.pop(key, None)
        generation = _reviewer_backend_warmup_generations.get(key, 0) + 1
        _reviewer_backend_warmup_generations[key] = generation
        if key in _reviewer_backend_warmup_pending_generations:
            return _ReviewerBackendWarmupStart(None, False)
        _mark_reviewer_backend_warmup_pending(key, generation)
        return _ReviewerBackendWarmupStart(generation, False)


def _begin_reviewer_backend_warmup_state_with_execution_locked(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    *,
    force_rebuild: bool,
    require_retrievability_cache: bool,
) -> _ReviewerBackendWarmupStart:
    if force_rebuild:
        return _begin_forced_reviewer_backend_warmup_with_execution_locked(
            backend,
            key,
        )

    while True:
        with _reviewer_backend_state_lock:
            if _reviewer_backend is not backend:
                return _ReviewerBackendWarmupStart(None, False)
            if key in _reviewer_backend_warmup_pending_generations:
                return _ReviewerBackendWarmupStart(None, False)
            if key not in _reviewer_backend_warmup_states:
                generation = _reviewer_backend_warmup_generations.get(key, 0)
                _mark_reviewer_backend_warmup_pending(key, generation)
                return _ReviewerBackendWarmupStart(generation, False)
            if not require_retrievability_cache:
                return _ReviewerBackendWarmupStart(None, True)
            observed_generation = _reviewer_backend_warmup_generations.get(key, 0)

        retrievability_cache_complete = (
            _existing_rwkv_review_retrievability_cache_complete(reviewer)
        )
        with _reviewer_backend_state_lock:
            if _reviewer_backend is not backend:
                return _ReviewerBackendWarmupStart(None, False)
            if (
                _reviewer_backend_warmup_generations.get(key, 0) != observed_generation
                or key not in _reviewer_backend_warmup_states
            ):
                continue
            if retrievability_cache_complete:
                return _ReviewerBackendWarmupStart(None, True)
            _reviewer_backend_warmup_states.pop(key, None)
            if key in _reviewer_backend_warmup_pending_generations:
                return _ReviewerBackendWarmupStart(None, False)
            _mark_reviewer_backend_warmup_pending(key, observed_generation)
            return _ReviewerBackendWarmupStart(observed_generation, False)


def _begin_reviewer_backend_warmup(
    reviewer: object,
    backend: RwkvReviewerBackend,
    key: tuple[int, int],
    *,
    force_rebuild: bool,
    require_retrievability_cache: bool,
) -> _ReviewerBackendWarmupStart:
    """Claim warm-up state only after owning backend execution.

    A returned generation means the execution lock remains held for the caller.
    """

    _reviewer_backend_execution_lock.acquire()
    execution_claimed = False
    try:
        start = _begin_reviewer_backend_warmup_state_with_execution_locked(
            reviewer,
            backend,
            key,
            force_rebuild=force_rebuild,
            require_retrievability_cache=require_retrievability_cache,
        )
        if start.generation is None:
            return start
        if not _reviewer_backend_warmup_is_current(
            reviewer,
            backend,
            key,
            start.generation,
        ):
            _finish_reviewer_backend_warmup(key, start.generation)
            return _ReviewerBackendWarmupStart(None, False)
        execution_claimed = True
        return start
    finally:
        if not execution_claimed:
            _reviewer_backend_execution_lock.release()


def _drop_reviewer_backend_revalidation_candidates(backend: object) -> None:
    with _reviewer_backend_state_lock:
        for key in list(_reviewer_backend_revalidation_candidates):
            if key[0] == id(backend):
                _reviewer_backend_revalidation_candidates.pop(key, None)


def _revalidate_resident_reviewer_backend_state(
    reviewer: object,
    key: tuple[int, int],
    warmup_generation: int,
) -> RwkvResidentStateIdentity | None:
    with _reviewer_backend_state_lock:
        candidate = _reviewer_backend_revalidation_candidates.get(key)
    if candidate is None:
        return None

    try:
        generation, identity = candidate
        if generation != warmup_generation:
            raise ValueError("candidate generation changed")
        metadata = _read_rwkv_state_cache_metadata(reviewer)
        if not metadata or not _rwkv_state_cache_metadata_compatible(
            reviewer,
            metadata,
            dynamic_preset_replay_enabled=None,
        ):
            raise ValueError("cache metadata incompatible or missing")
        if (
            metadata.get("lastReviewId") != identity.last_review_id
            or metadata.get("reviewCount") != identity.review_count
            or metadata.get("historyHash") != identity.history_hash
            or metadata.get("replayKey") != identity.replay_key
        ):
            raise ValueError("cache metadata identity changed")
        if (
            _rwkv_replay_semantics_key(
                reviewer,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
            )
            != identity.replay_key
        ):
            raise ValueError("replay semantics changed")
        expected_identity = _RwkvHistoryPrefixIdentity(
            identity.last_review_id,
            identity.review_count,
            identity.history_hash,
        )
        fingerprint = _rwkv_historical_review_fingerprint(
            reviewer,
            ignored_review_ids=_rwkv_state_cache_ignored_review_ids(metadata),
            expected_identity=expected_identity,
        )
        if (
            fingerprint is None
            or not fingerprint.history_is_valid
            or fingerprint.identity != expected_identity
        ):
            raise ValueError("history fingerprint does not match exactly")
        with _reviewer_backend_state_lock:
            if (
                _reviewer_backend_revalidation_candidates.get(key) != candidate
                or _reviewer_backend_warmup_generations.get(key, 0) != generation
            ):
                raise ValueError("candidate invalidated during validation")
        return identity
    except Exception as error:
        with _reviewer_backend_state_lock:
            # A newer invalidation may have re-armed the candidate for the
            # same resident state; leave that one for its own check.
            if _reviewer_backend_revalidation_candidates.get(key) == candidate:
                _reviewer_backend_revalidation_candidates.pop(key, None)
        logger.debug("RWKV resident state revalidation skipped: reason=%s", error)
        return None


def _publish_revalidated_resident_reviewer_backend_state(
    reviewer: object,
    key: tuple[int, int],
    warmup_generation: int,
    *,
    is_current: Callable[[], bool],
    source: str,
) -> bool:
    """Publish the resident state in place when its candidate is still exact.

    The caller holds the execution lock and has claimed `warmup_generation`.
    Returns False (with the candidate dropped) when there is nothing to reuse
    or publication was superseded, so the caller falls back to its restore.
    Raises `_ReviewerBackendWarmupInvalidated` when the claim went stale.
    """

    start = time.monotonic()
    identity = _revalidate_resident_reviewer_backend_state(
        reviewer, key, warmup_generation
    )
    if identity is None:
        return False
    if not is_current():
        with _reviewer_backend_state_lock:
            _reviewer_backend_revalidation_candidates.pop(key, None)
        raise _ReviewerBackendWarmupInvalidated
    if _publish_reviewer_backend_state(
        key,
        identity,
        expected_generation=warmup_generation,
        reviewer=reviewer,
    ):
        logger.debug(
            "RWKV resident state revalidated in place: source=%s elapsed_ms=%.1f",
            source,
            (time.monotonic() - start) * 1000,
        )
        return True
    with _reviewer_backend_state_lock:
        _reviewer_backend_revalidation_candidates.pop(key, None)
    logger.debug(
        "RWKV resident state revalidation skipped: reason=publication superseded "
        "source=%s",
        source,
    )
    return False


def _warm_up_reviewer_backend(  # noqa: PLR0911
    reviewer: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
    discard_resident_state: bool = False,
    revalidate_only: bool = False,
) -> bool:
    steps = _reviewer_backend_warmup_steps(
        reviewer,
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
        record_retrievability_cache=record_retrievability_cache,
        progress=progress,
        on_cache_persistence_error=on_cache_persistence_error,
        discard_resident_state=discard_resident_state,
        revalidate_only=revalidate_only,
    )
    try:
        next(steps)
    except StopIteration as finished:
        return bool(finished.value)
    raise AssertionError("synchronous warm-up unexpectedly yielded")


def _reviewer_backend_warmup_steps(  # noqa: PLR0911
    reviewer: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
    discard_resident_state: bool = False,
    revalidate_only: bool = False,
    background_replay: bool = False,
) -> Generator[Callable[[], None], None, bool]:
    if revalidate_only and (force_rebuild or discard_resident_state):
        return False
    context = _reviewer_backend_warmup_context(reviewer)
    if context is None:
        return not revalidate_only
    backend, key = context

    warm_up = getattr(backend, "warm_up", None)
    if not callable(warm_up):
        return not revalidate_only

    warmup_start = _begin_reviewer_backend_warmup(
        reviewer,
        backend,
        key,
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
    )
    if warmup_start.generation is None:
        return warmup_start.ready
    warmup_generation = warmup_start.generation
    _clear_rwkv_review_queue_score_cache()
    try:
        _clear_rwkv_review_queue_scores(reviewer)
    except Exception:
        logger.exception("failed to clear RWKV queue scores before warm-up")

    def is_current() -> bool:
        return _reviewer_backend_warmup_is_current(
            reviewer,
            backend,
            key,
            warmup_generation,
        )

    start = time.monotonic()
    revalidated = False
    full_warm_up_completed = False
    try:
        if (
            not force_rebuild
            and not discard_resident_state
            and _publish_revalidated_resident_reviewer_backend_state(
                reviewer,
                key,
                warmup_generation,
                is_current=is_current,
                source="warm-up",
            )
        ):
            revalidated = True
            return True
        if revalidate_only:
            return False
        _drop_reviewer_backend_revalidation_candidates(backend)
        if getattr(backend, "_stashed_cache_snapshot", None) is None:
            cache_dir = _rwkv_state_cache_dir(reviewer)
            if cache_dir is not None:
                try:
                    (cache_dir / "stash-spill.bin").unlink(missing_ok=True)
                    (cache_dir / "stash-spill.bin.instant").unlink(missing_ok=True)
                except OSError:
                    logger.debug(
                        "failed to delete stale RWKV state spill", exc_info=True
                    )
        logger.debug("RWKV historical warm-up started")
        _report_rwkv_state_cache_progress(
            progress,
            "Checking RWKV state cache...",
        )
        restore_start = time.monotonic()
        if force_rebuild:
            _require_reviewer_backend_warmup_current(is_current)
            reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
            if callable(reset_cache_snapshot):
                reset_cache_snapshot()
            _report_rwkv_state_cache_progress(
                progress,
                "Forcing RWKV state cache rebuild...",
            )
            restore_elapsed_ms = 0.0
        else:
            if discard_resident_state:
                # The invalidated state is replaced either way. Dropping it
                # first lets the state-store read overlap history validation
                # and avoids holding two copies of the state.
                reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
                if callable(reset_cache_snapshot):
                    reset_cache_snapshot()
            restored_identity = _restore_reviewer_backend_cache(
                reviewer,
                backend=backend,
                is_current=is_current,
                require_retrievability_cache=require_retrievability_cache,
                record_retrievability_cache=record_retrievability_cache,
                progress=progress,
                force_history_validation=discard_resident_state,
            )
            restore_elapsed_ms = (time.monotonic() - restore_start) * 1000
            _require_reviewer_backend_warmup_current(is_current)
            if restored_identity is not None:
                if _publish_reviewer_backend_state(
                    key,
                    restored_identity,
                    expected_generation=warmup_generation,
                    reviewer=reviewer,
                ):
                    logger.debug(
                        "restored RWKV reviewer state cache: elapsed_ms=%.1f",
                        restore_elapsed_ms,
                    )
                    return True
                return False
            reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
            if callable(reset_cache_snapshot):
                reset_cache_snapshot()

        _report_rwkv_state_cache_progress(
            progress,
            "Loading RWKV review history...",
        )
        from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

        state_cache_available = _rwkv_state_cache_dir(reviewer) is not None
        history_start = time.monotonic()
        history = _historical_rwkv_review_inputs(
            reviewer,
            progress=progress,
            prepare_recovery_checkpoint=state_cache_available,
            native_replay=isinstance(backend, EmbeddedRwkvReviewerBackend),
        )
        history_elapsed_ms = (time.monotonic() - history_start) * 1000
        _require_reviewer_backend_warmup_current(is_current)
        logger.debug(
            "RWKV historical warm-up inputs prepared: reviews=%s review_count=%s "
            "last_review_id=%s elapsed_ms=%.1f",
            len(history.reviews),
            history.review_count,
            history.last_review_id,
            history_elapsed_ms,
        )
        checkpoint_review_counts = (
            _rwkv_recovery_checkpoint_review_counts(history.review_ids)
            if state_cache_available
            else []
        )
        supports_delta_state_store_fn = getattr(
            backend,
            "supports_delta_state_store",
            None,
        )
        supports_delta_state_store = (
            callable(supports_delta_state_store_fn) and supports_delta_state_store_fn()
        )
        snapshot_review_counts = list(checkpoint_review_counts)
        if supports_delta_state_store and history.reviews:
            snapshot_review_counts.append(len(history.reviews))
        checkpoint_writer = _RwkvStateCacheCheckpointWriter(
            reviewer,
            history,
            snapshot_review_counts,
            full_review_counts=checkpoint_review_counts,
        )
        warm_up_start = time.monotonic()
        _require_reviewer_backend_warmup_current(is_current)

        def replay() -> None:
            _require_reviewer_backend_warmup_current(is_current)
            _warm_up_rwkv_reviews(
                reviewer,
                backend,
                warm_up,
                history.reviews,
                review_ids=history.review_ids,
                progress=progress,
                label="Building RWKV state cache",
                record_retrievability_cache=record_retrievability_cache,
                snapshot_after_reviews=snapshot_review_counts,
                snapshot_recorder=checkpoint_writer,
                is_current=is_current,
            )

        with _rwkv_exclusive_replay():
            if (
                background_replay
                and supports_delta_state_store
                and not record_retrievability_cache
            ):
                # The replay only needs the captured history and local checkpoint writer.
                # Release the collection worker until it is time to publish the result.
                def replay_snapshot() -> None:
                    with _reviewer_backend_execution_lock:
                        replay()

                _reviewer_backend_execution_lock.release()
                try:
                    yield replay_snapshot
                finally:
                    _reviewer_backend_execution_lock.acquire()
            else:
                replay()
            warm_up_elapsed_ms = (time.monotonic() - warm_up_start) * 1000
            _require_reviewer_backend_warmup_current(is_current)
            _report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            save_start = time.monotonic()
            _require_reviewer_backend_warmup_current(is_current)
            persistence_error = _save_reviewer_backend_cache(
                reviewer,
                history,
                backend=backend,
                checkpoint_entries=checkpoint_writer.entries,
                write_context=checkpoint_writer.context,
            )
            if persistence_error is not None and on_cache_persistence_error is not None:
                on_cache_persistence_error(persistence_error)
            save_elapsed_ms = (time.monotonic() - save_start) * 1000
            _require_reviewer_backend_warmup_current(is_current)
        if not _publish_reviewer_backend_state(
            key,
            _resident_state_identity(history),
            expected_generation=warmup_generation,
            reviewer=reviewer,
        ):
            return False
        logger.debug(
            "warmed RWKV reviewer state: reviews=%s model=%s state_precision=%s "
            "restore_elapsed_ms=%.1f "
            "history_elapsed_ms=%.1f warm_up_elapsed_ms=%.1f "
            "save_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(history.reviews),
            _rwkv_model(),
            _rwkv_state_precision(),
            restore_elapsed_ms,
            history_elapsed_ms,
            warm_up_elapsed_ms,
            save_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
        full_warm_up_completed = True
        return True
    except _ReviewerBackendWarmupInvalidated:
        return False
    except Exception:
        logger.exception("RWKV historical warm-up failed")
        return False
    finally:
        try:
            _finish_rwkv_state_cache_checkpoint_writes_safely(backend)
        finally:
            try:
                _finish_reviewer_backend_warmup(key, warmup_generation)
                if revalidated:
                    _refresh_ready_rwkv_state_cache_collection_mod(reviewer)
            finally:
                _reviewer_backend_execution_lock.release()
                if full_warm_up_completed:
                    # Drop the history and checkpoint prefixes before trimming;
                    # the state-store connection has also been closed above.
                    del checkpoint_writer, history
                    _release_rwkv_free_memory()


def _reviewer_backend_warmup_context(
    reviewer: object,
) -> tuple[RwkvReviewerBackend, tuple[int, int]] | None:
    col = _collection(reviewer)
    if col is None or getattr(col, "db", None) is None:
        return None
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        if backend is None:
            return None
        return backend, (id(backend), id(col))


def _reviewer_backend_warmup_key(reviewer: object) -> tuple[int, int] | None:
    context = _reviewer_backend_warmup_context(reviewer)
    return context[1] if context is not None else None


def _rwkv_recovery_checkpoint_review_counts(
    review_ids: Sequence[int],
) -> list[int]:
    if len(review_ids) < 2:
        return []

    first_review_id = review_ids[0]
    last_review_id = review_ids[-1]
    cutoff = last_review_id - _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS
    if cutoff < first_review_id:
        return []
    review_count = bisect.bisect_right(review_ids, cutoff)
    return [review_count] if 0 < review_count < len(review_ids) else []


def _rwkv_history_prefix(
    history: RwkvHistoricalReviewInputs,
    review_count: int,
) -> RwkvHistoricalReviewInputs:
    return _rwkv_history_prefixes(history, [review_count])[review_count]


def _rwkv_history_prefixes(
    history: RwkvHistoricalReviewInputs,
    review_counts: Sequence[int],
) -> dict[int, RwkvHistoricalReviewInputs]:
    requested_counts = sorted(set(review_counts))
    if any(
        not 0 < review_count <= len(history.reviews)
        for review_count in requested_counts
    ):
        raise ValueError("invalid RWKV history checkpoint review count")
    if not requested_counts:
        return {}

    results: dict[int, RwkvHistoricalReviewInputs] = {}
    previous_ids: dict[int, int] = {}
    previous_intervals: dict[int, int] = {}
    counts_by_card: dict[int, int] = {}
    history_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    next_requested_index = 0
    for review_count, (review_id, review) in enumerate(
        zip(history.review_ids, history.reviews, strict=True),
        start=1,
    ):
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        counts_by_card[card_id] = counts_by_card.get(card_id, 0) + 1
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

        if review_count != requested_counts[next_requested_index]:
            continue
        results[review_count] = RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            previous_review_id_by_card=dict(previous_ids),
            previous_interval_days_by_card=dict(previous_intervals),
            review_count_by_card=dict(counts_by_card),
            last_review_id=review_id,
            review_count=review_count,
            history_hash=history_hash,
            replay_key=history.replay_key,
            ignored_review_ids=history.ignored_review_ids,
        )
        next_requested_index += 1
        if next_requested_index == len(requested_counts):
            break

    return results


def _rwkv_history_with_suffix_prefix(
    base: RwkvHistoricalReviewInputs,
    suffix: RwkvHistoricalReviewInputs,
    suffix_review_count: int,
) -> RwkvHistoricalReviewInputs:
    return _rwkv_history_with_suffix_prefixes(
        base,
        suffix,
        [suffix_review_count],
    )[suffix_review_count]


def _rwkv_history_with_suffix_prefixes(
    base: RwkvHistoricalReviewInputs,
    suffix: RwkvHistoricalReviewInputs,
    suffix_review_counts: Sequence[int],
) -> dict[int, RwkvHistoricalReviewInputs]:
    requested_counts = sorted(set(suffix_review_counts))
    if any(
        not 0 < review_count <= len(suffix.reviews) for review_count in requested_counts
    ):
        raise ValueError("invalid RWKV checkpoint suffix review count")
    if not requested_counts:
        return {}
    previous_ids = dict(base.previous_review_id_by_card)
    previous_intervals = dict(base.previous_interval_days_by_card)
    review_counts = dict(base.review_count_by_card)
    if base.replay_key != suffix.replay_key:
        raise ValueError("RWKV checkpoint histories use different replay semantics")
    if base.ignored_review_ids != suffix.ignored_review_ids:
        raise ValueError("RWKV checkpoint histories ignore different reviews")

    results: dict[int, RwkvHistoricalReviewInputs] = {}
    history_hash = base.history_hash
    next_requested_index = 0
    for suffix_review_count, (review_id, review) in enumerate(
        zip(suffix.review_ids, suffix.reviews, strict=True),
        start=1,
    ):
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        review_counts[card_id] = review_counts.get(card_id, 0) + 1
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

        if suffix_review_count != requested_counts[next_requested_index]:
            continue
        results[suffix_review_count] = RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            previous_review_id_by_card=dict(previous_ids),
            previous_interval_days_by_card=dict(previous_intervals),
            review_count_by_card=dict(review_counts),
            last_review_id=review_id,
            review_count=base.review_count + suffix_review_count,
            history_hash=history_hash,
            replay_key=base.replay_key,
            ignored_review_ids=base.ignored_review_ids,
        )
        next_requested_index += 1
        if next_requested_index == len(requested_counts):
            break

    return results


def _rwkv_validated_history_suffix(
    current_history: RwkvHistoricalReviewInputs,
    base_history: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs:
    suffix_start = bisect.bisect_right(
        current_history.review_ids,
        base_history.last_review_id,
    )
    if base_history.last_review_id and (
        suffix_start == 0
        or current_history.review_ids[suffix_start - 1] != base_history.last_review_id
    ):
        raise ValueError("RWKV cache base is not a current history prefix")

    return RwkvHistoricalReviewInputs(
        reviews=current_history.reviews[suffix_start:],
        review_ids=current_history.review_ids[suffix_start:],
        previous_review_id_by_card=dict(current_history.previous_review_id_by_card),
        previous_interval_days_by_card=dict(
            current_history.previous_interval_days_by_card
        ),
        review_count_by_card=dict(current_history.review_count_by_card),
        last_review_id=current_history.last_review_id,
        review_count=current_history.review_count,
        deck_id=current_history.deck_id,
        history_hash=current_history.history_hash,
        replay_key=current_history.replay_key,
        ignored_review_ids=current_history.ignored_review_ids,
    )


def _warm_up_rwkv_reviews(
    reviewer: object,
    backend: object,
    warm_up: object,
    reviews: Sequence[RwkvReviewInput],
    *,
    review_ids: Sequence[int] | None = None,
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    record_retrievability_cache: bool = True,
    snapshot_after_reviews: Sequence[int] = (),
    snapshot_recorder: RwkvStateCacheSnapshotCallback | None = None,
    is_current: Callable[[], bool] | None = None,
) -> None:
    started_at = time.monotonic()

    def progress_reporter(replay_progress: RwkvWarmUpProgress) -> None:
        if is_current is not None:
            _require_reviewer_backend_warmup_current(is_current)
        _report_rwkv_review_replay_progress(
            progress,
            label=label,
            replay_progress=replay_progress,
            elapsed_seconds=time.monotonic() - started_at,
        )

    if isinstance(backend, RwkvStatefulReviewerBackend):
        if not record_retrievability_cache:
            backend.warm_up(
                reviews,
                review_ids=review_ids,
                progress=progress_reporter,
                snapshot_after_reviews=snapshot_after_reviews,
                snapshot_recorder=snapshot_recorder,
            )
        else:
            writer = _RwkvReviewRetrievabilityCacheWriter(reviewer)
            try:
                backend.warm_up(
                    reviews,
                    review_ids=review_ids,
                    prediction_recorder=writer,
                    progress=progress_reporter,
                    snapshot_after_reviews=snapshot_after_reviews,
                    snapshot_recorder=snapshot_recorder,
                )
            finally:
                writer.flush()
        return

    if callable(warm_up):
        warm_up_callable = cast(Callable[..., Any], warm_up)
        warm_up_parameters = _callable_parameters(warm_up_callable)
        kwargs: dict[str, object] = {}
        if _callable_accepts_keyword(warm_up_parameters, "review_ids"):
            kwargs["review_ids"] = review_ids
        if _callable_accepts_keyword(warm_up_parameters, "progress"):
            kwargs["progress"] = progress_reporter
        if record_retrievability_cache and _supports_rwkv_warm_up_prediction_recorder(
            warm_up_parameters
        ):
            writer = _RwkvReviewRetrievabilityCacheWriter(reviewer)
            kwargs["prediction_recorder"] = writer
            try:
                warm_up_callable(reviews, **kwargs)
            finally:
                writer.flush()
            return

        warm_up_callable(reviews, **kwargs)


def _supports_rwkv_warm_up_prediction_recorder(
    parameters: dict[str, inspect.Parameter],
) -> bool:
    return _callable_accepts_keyword(
        parameters,
        "review_ids",
    ) and _callable_accepts_keyword(parameters, "prediction_recorder")


def _report_rwkv_review_replay_progress(
    progress_callback: RwkvStateCacheProgressCallback | None,
    *,
    label: str,
    replay_progress: RwkvWarmUpProgress,
    elapsed_seconds: float,
) -> None:
    total = replay_progress.total_reviews
    processed = min(replay_progress.processed_reviews, total)
    _report_rwkv_state_cache_progress(
        progress=progress_callback,
        label=_rwkv_replay_progress_label(
            label,
            replay_progress,
            elapsed_seconds=elapsed_seconds,
        ),
        value=processed,
        maximum=total,
    )


def _rwkv_replay_progress_label(
    label: str,
    replay_progress: RwkvWarmUpProgress,
    *,
    elapsed_seconds: float,
) -> str:
    total = max(replay_progress.total_reviews, 0)
    processed = min(max(replay_progress.processed_reviews, 0), total)
    parts = [
        f"{label}: {processed:,}/{total:,} reviews",
        f"elapsed: {_format_rwkv_progress_time(elapsed_seconds)}",
    ]
    if processed > 0:
        remaining = (
            0
            if processed >= total
            else elapsed_seconds * (total - processed) / processed
        )
        parts.append(f"remaining: {_format_rwkv_progress_time(remaining)}")
    return " | ".join(parts)


def _format_rwkv_progress_time(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _report_rwkv_state_cache_progress(
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    value: int | None = None,
    maximum: int | None = None,
) -> None:
    if progress is not None:
        progress(label, value, maximum)


def _run_on_main(mw: object, callback: Callable[[], None]) -> None:
    in_main_thread = getattr(mw, "inMainThread", None)
    if callable(in_main_thread) and in_main_thread():
        callback()
        return

    taskman = getattr(mw, "taskman", None)
    run_on_main = getattr(taskman, "run_on_main", None)
    if callable(run_on_main):
        run_on_main(callback)
    else:
        callback()


def warm_up_rwkv_state(
    mw: object,
    *,
    force_rebuild: bool = False,
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    on_cache_persistence_error: Callable[[Exception], None] | None = None,
) -> bool:
    """Warm and persist RWKV state for the current desktop collection."""

    configure_reviewer_backend_from_environment()
    if _reviewer_backend is None:
        return False

    record_retrievability_cache = (
        record_retrievability_cache or require_retrievability_cache
    )
    return _warm_up_reviewer_backend(
        SimpleNamespace(mw=mw),
        force_rebuild=force_rebuild,
        require_retrievability_cache=require_retrievability_cache,
        record_retrievability_cache=record_retrievability_cache,
        progress=progress,
        on_cache_persistence_error=on_cache_persistence_error,
    )


def _rwkv_temporary_replay_snapshot_callables(
    backend: object,
    cache_snapshot: Callable[[], Any],
    restore_cache_snapshot: Callable[[Any], object],
    *,
    reviewer: object | None = None,
) -> tuple[Callable[[], Any], Callable[[Any], object]]:
    """Prefer moving resident state aside in the runtime over serializing it.

    A replay that resets the state only needs the original back afterwards, so
    the runtime can keep it instead of copying every state through Python.
    """
    supports_stash = getattr(backend, "supports_cache_snapshot_stash", None)
    stash = getattr(backend, "stash_cache_snapshot", None)
    restore_stashed = getattr(backend, "restore_stashed_cache_snapshot", None)
    if (
        callable(supports_stash)
        and supports_stash()
        and callable(stash)
        and callable(restore_stashed)
    ):
        if isinstance(backend, RwkvStatefulReviewerBackend) and reviewer is not None:
            return (
                lambda: stash(cache_dir=_rwkv_state_cache_dir(reviewer)),
                restore_stashed,
            )
        return stash, restore_stashed
    return cache_snapshot, restore_cache_snapshot


def recompute_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Rewrite historical RWKV calibration rows without replacing active state."""

    return _recompute_rwkv_calibration_data(mw, progress=progress)


def _recompute_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    history: RwkvHistoricalReviewInputs | None = None,
    history_context: tuple[RwkvReviewerBackend, tuple[int, int], int] | None = None,
) -> bool:
    configure_reviewer_backend_from_environment()
    backend = _reviewer_backend
    if backend is None:
        return False

    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not (
        callable(cache_snapshot)
        and callable(restore_cache_snapshot)
        and callable(reset_cache_snapshot)
        and callable(warm_up)
    ):
        logger.debug(
            "RWKV calibration data recompute skipped: backend does not support snapshots"
        )
        return False

    reviewer = SimpleNamespace(mw=mw)
    cache_snapshot, restore_cache_snapshot = _rwkv_temporary_replay_snapshot_callables(
        backend,
        cache_snapshot,
        restore_cache_snapshot,
        reviewer=reviewer,
    )
    start = time.monotonic()
    writer = None
    temporary = None
    _original_snapshot = None
    sample_role_by_review_id: Mapping[int, str] = {}
    fold_index_by_review_id: Mapping[int, int] = {}
    try:
        with _temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
        ) as temporary:
            if temporary is None:
                logger.debug(
                    "RWKV calibration data recompute skipped: backend state busy"
                )
                return False
            operation, _original_snapshot = temporary

            operation.require_current()
            if history is not None:
                if history_context != (backend, operation.key, operation.generation):
                    raise _ReviewerBackendWarmupInvalidated
                if history.replay_key != _rwkv_replay_semantics_key(
                    reviewer,
                    first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
                ):
                    raise _ReviewerBackendWarmupInvalidated

            def current_progress(
                label: str,
                value: int | None = None,
                maximum: int | None = None,
            ) -> None:
                operation.require_current()
                _report_rwkv_state_cache_progress(
                    progress,
                    label,
                    value,
                    maximum,
                )

            current_progress(
                "Loading RWKV review history...",
            )
            if history is None:
                history = _historical_rwkv_review_inputs(
                    reviewer,
                    progress=current_progress,
                )
            else:
                fingerprint = _rwkv_historical_review_fingerprint(
                    reviewer,
                    ignored_review_ids=history.ignored_review_ids,
                    expected_identity=_RwkvHistoryPrefixIdentity(
                        history.last_review_id,
                        history.review_count,
                        history.history_hash,
                    ),
                )
                if fingerprint is not None and (
                    not fingerprint.history_is_valid
                    or fingerprint.identity
                    != _RwkvHistoryPrefixIdentity(
                        history.last_review_id,
                        history.review_count,
                        history.history_hash,
                    )
                    or fingerprint.active_ignored_review_ids
                    != history.ignored_review_ids
                ):
                    raise _ReviewerBackendWarmupInvalidated
            operation.require_current()
            logger.debug(
                "RWKV calibration recompute inputs prepared: reviews=%s "
                "model=%s state_precision=%s",
                len(history.reviews),
                _rwkv_model(),
                _rwkv_state_precision(),
            )
            with _rwkv_exclusive_replay():
                reset_cache_snapshot()
                sample_role_by_review_id, fold_index_by_review_id = (
                    _rwkv_calibration_fold_role_maps(reviewer, history)
                )
                writer = _RwkvReviewRetrievabilityCacheWriter(
                    reviewer,
                    source=_RWKV_CALIBRATION_RECOMPUTE_SOURCE,
                    sample_role_by_review_id=sample_role_by_review_id,
                    fold_index_by_review_id=fold_index_by_review_id,
                )
                started_at = time.monotonic()

                def replay_progress(replay_progress: RwkvWarmUpProgress) -> None:
                    operation.require_current()
                    _report_rwkv_review_replay_progress(
                        progress,
                        label="Recomputing RWKV calibration data",
                        replay_progress=replay_progress,
                        elapsed_seconds=time.monotonic() - started_at,
                    )

                try:
                    cast(Callable[..., object], warm_up)(
                        history.reviews,
                        review_ids=history.review_ids,
                        prediction_recorder=writer.record,
                        progress=replay_progress,
                    )
                    operation.require_current()
                finally:
                    writer.flush()
            _prune_superseded_rwkv_calibration_rows(
                reviewer,
                history,
                sample_role_by_review_id,
                fold_index_by_review_id,
            )
            _write_rwkv_calibration_epoch(reviewer, history)
            logger.debug(
                "RWKV calibration data recomputed: reviews=%s elapsed_ms=%.1f",
                len(history.reviews),
                (time.monotonic() - start) * 1000,
            )
            return True
    except _ReviewerBackendWarmupInvalidated:
        logger.debug("RWKV calibration data recompute invalidated")
        return False
    except Exception:
        logger.exception("RWKV calibration data recompute failed")
        return False
    finally:
        # Rust trims the replay state after its background drop. The Python
        # history and per-review role maps can also be large on long histories.
        del history, writer, sample_role_by_review_id, fold_index_by_review_id
        del temporary, _original_snapshot
        _release_rwkv_free_memory()


def _prune_superseded_rwkv_calibration_rows(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    sample_role_by_review_id: Mapping[int, str],
    fold_index_by_review_id: Mapping[int, int],
) -> None:
    """Delete calibration rows that the completed recompute replaced.

    Earlier runs leave rows under roles and folds the current FSRS alignment no
    longer assigns, plus legacy `rwkv_calibration_train` rows. Answer-time and
    state-cache rows are other sources and stay untouched.
    """

    backend = getattr(_collection(reviewer), "_backend", None)
    prune = getattr(backend, "prune_rwkv_review_retrievability_cache_rows", None)
    if not callable(prune):
        return
    keep = [
        scheduler_pb2.PruneRwkvReviewRetrievabilityCacheRowsRequest.Key(
            revlog_id=review_id,
            sample_role=sample_role_by_review_id.get(
                review_id, _RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
            ),
            fold_index=fold_index_by_review_id.get(review_id, -1),
        )
        for review_id in history.review_ids
    ]
    try:
        deleted = prune(
            source=_RWKV_CALIBRATION_RECOMPUTE_SOURCE,
            keep=keep,
            superseded_sources=["rwkv_calibration_train"],
        )
    except Exception:
        # The new rows are complete; stale ones only cost space until next run.
        logger.exception("failed to prune superseded RWKV calibration rows")
        return
    logger.debug("pruned superseded RWKV calibration rows: deleted=%s", deleted)


def _rwkv_calibration_epoch_from_metadata(
    metadata: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Lineage fields that calibration predictions made on this state share.

    A rebuild changes the store generation and a recovery writes a new segment;
    both can change what every later answer would predict. Ignored reviews make
    the state differ from the full history a recompute replays.
    """

    if metadata is None or _rwkv_state_cache_ignored_review_ids(metadata):
        return None
    epoch = {key: metadata.get(key) for key in _RWKV_CALIBRATION_EPOCH_KEYS}
    if (
        not isinstance(epoch["storeGeneration"], str)
        or _int_value(epoch["snapshotSegmentId"]) is None
        or not _rwkv_state_cache_model_usable(epoch["model"])
    ):
        return None
    return epoch


def _write_rwkv_calibration_epoch(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> None:
    """Record the lineage a completed recompute matches.

    Later answers on that lineage add their predictions to the same rows, and
    a change of FSRS folds can then relabel them instead of replaying history.
    """

    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return
    path = cache_dir / _RWKV_CALIBRATION_EPOCH_FILE
    metadata = _read_rwkv_state_cache_metadata(reviewer)
    epoch = _rwkv_calibration_epoch_from_metadata(metadata)
    try:
        if epoch is None or not _rwkv_state_cache_metadata_usable(
            reviewer,
            metadata,
            current_history=history,
        ):
            path.unlink(missing_ok=True)
            return
        _atomic_write(path, json.dumps(epoch, sort_keys=True).encode("utf8"))
    except Exception:
        logger.exception("failed to record RWKV calibration epoch")


def _carry_forward_rwkv_calibration_epoch(reviewer: object) -> None:
    """Preserve current predictions after folding the same history into a segment."""

    try:
        cache_dir = _rwkv_state_cache_dir(reviewer)
        epoch = _rwkv_calibration_epoch_from_metadata(
            _read_rwkv_state_cache_metadata(reviewer)
        )
        if cache_dir is not None and epoch is not None:
            _atomic_write(
                cache_dir / _RWKV_CALIBRATION_EPOCH_FILE,
                json.dumps(epoch, sort_keys=True).encode("utf8"),
            )
    except Exception:
        logger.exception("failed to carry forward RWKV calibration epoch")


def _rwkv_calibration_epoch_current(reviewer: object) -> bool:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return False
    try:
        stored = json.loads(
            (cache_dir / _RWKV_CALIBRATION_EPOCH_FILE).read_text(encoding="utf8")
        )
    except FileNotFoundError:
        return False
    except Exception:
        logger.debug("failed to read RWKV calibration epoch", exc_info=True)
        return False
    current = _rwkv_calibration_epoch_from_metadata(
        _read_rwkv_state_cache_metadata(reviewer)
    )
    return current is not None and stored == current


def _rwkv_answer_calibration_prediction(
    reviewer: object,
    backend: object,
    card: object,
    ease: int,
) -> float | None:
    """Pre-answer prediction for an answer about to update the current epoch."""

    predict = getattr(backend, "answered_review_retrievability", None)
    if not callable(predict):
        return None
    try:
        if not _rwkv_calibration_epoch_current(reviewer):
            return None
        return cast(float | None, predict(reviewer=reviewer, card=card, ease=ease))
    except Exception:
        logger.debug("RWKV answer calibration prediction failed", exc_info=True)
        return None


def _record_rwkv_answer_calibration_prediction(
    reviewer: object,
    card: object,
    prediction: float,
) -> None:
    # A missing row only makes the next calibration refresh replay history, so
    # recording must never fail the state update that already happened.
    card_id = _card_id(card)
    scalar = getattr(getattr(_collection(reviewer), "db", None), "scalar", None)
    if card_id is None or not callable(scalar):
        return
    try:
        review_id = scalar("select max(id) from revlog where cid = ?", card_id)
        if not isinstance(review_id, int) or isinstance(review_id, bool):
            return
        writer = _RwkvReviewRetrievabilityCacheWriter(
            reviewer,
            source=_RWKV_CALIBRATION_RECOMPUTE_SOURCE,
        )
        writer.record(review_id, prediction)
        writer.flush()
    except Exception:
        logger.exception("failed to record RWKV answer calibration prediction")


def _realign_rwkv_calibration_data(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> bool:
    """Assign the active FSRS folds to existing calibration predictions.

    A prediction does not depend on its role, so when every historical answer
    already has one from the current epoch, only the roles need rewriting.
    """

    try:
        all_rows = getattr(getattr(_collection(reviewer), "db", None), "all", None)
        if not callable(all_rows) or not _rwkv_calibration_epoch_current(reviewer):
            return False
        rows = all_rows(
            f"""
select revlog_id, prediction, sample_role, fold_index
from {_RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
where source = ?
  and prediction between 0 and 1
""",
            _RWKV_CALIBRATION_RECOMPUTE_SOURCE,
        )
        predictions = {row[0]: row[1] for row in rows}
        existing_keys = {(row[0], row[2], row[3]) for row in rows}
        answered = [
            review_id
            for review_id, review_input in zip(
                history.review_ids,
                history.reviews,
                strict=True,
            )
            if review_input.ease is not None
        ]
        if any(review_id not in predictions for review_id in answered):
            return False

        sample_role_by_review_id, fold_index_by_review_id = (
            _rwkv_calibration_fold_role_maps(reviewer, history)
        )
        writer = _RwkvReviewRetrievabilityCacheWriter(
            reviewer,
            source=_RWKV_CALIBRATION_RECOMPUTE_SOURCE,
            sample_role_by_review_id=sample_role_by_review_id,
            fold_index_by_review_id=fold_index_by_review_id,
        )
        for review_id in answered:
            key = (
                review_id,
                sample_role_by_review_id.get(
                    review_id, _RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
                ),
                fold_index_by_review_id.get(review_id, -1),
            )
            if key not in existing_keys:
                writer.record(review_id, predictions[review_id])
        writer.flush()
        _prune_superseded_rwkv_calibration_rows(
            reviewer,
            history,
            sample_role_by_review_id,
            fold_index_by_review_id,
        )
    except Exception:
        logger.exception("RWKV calibration relabel failed")
        return False
    # Also confirms the state lineage still matches the current history.
    return _rwkv_calibration_data_available(reviewer, history=history)


def rwkv_calibration_data_available(mw: object) -> bool:
    """Return whether current, role-aware historical RWKV predictions exist."""

    return _rwkv_calibration_data_available(SimpleNamespace(mw=mw))


def _rwkv_calibration_data_available(
    reviewer: object,
    *,
    history: RwkvHistoricalReviewInputs | None = None,
) -> bool:
    metadata = _read_rwkv_state_cache_metadata(reviewer)
    if metadata is None or not _rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        current_history=history,
    ):
        return False
    if not _rwkv_calibration_epoch_current(reviewer):
        return False

    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    if last_review_id is None or review_count is None:
        return False
    if not _rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=last_review_id,
        review_count=review_count,
    ):
        return False
    if review_count < 2:
        return True

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    if not callable(scalar):
        return False
    try:
        available = scalar(
            f"""
select 1
from {_RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
where revlog_id <= ?
  and prediction between 0 and 1
  and sample_role = ?
limit 1
""",
            last_review_id,
            _RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD,
        )
    except Exception:
        logger.debug("failed to check RWKV calibration-data availability")
        return False
    return available == 1 and _rwkv_calibration_test_folds_match_fsrs(
        reviewer,
        last_review_id=last_review_id,
    )


def ensure_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Generate role-aware historical RWKV predictions when they are missing.

    This synchronous API is intended for add-ons running in a background task.
    Existing complete data is a fast no-op, and changed FSRS folds only relabel
    predictions that already exist. Otherwise the active reviewer state is
    snapshotted and restored by `recompute_rwkv_calibration_data()`.
    """

    reviewer = SimpleNamespace(mw=mw)
    context = _reviewer_backend_warmup_context(reviewer)
    history_context = None
    if context is not None:
        backend, key = context
        with _reviewer_backend_state_lock:
            history_context = (
                backend,
                key,
                _reviewer_backend_warmup_generations.get(key, 0),
            )
    try:
        history = _historical_rwkv_review_inputs(reviewer, progress=progress)
    except Exception:
        logger.debug("RWKV calibration history unavailable", exc_info=True)
        return recompute_rwkv_calibration_data(mw, progress=progress)
    if _rwkv_calibration_data_available(reviewer, history=history):
        return True
    if _realign_rwkv_calibration_data(reviewer, history):
        return True
    if history_context is None:
        # A cold backend must be configured by recompute. Drop this history
        # before loading under the newly configured backend's generation.
        del history
        return recompute_rwkv_calibration_data(mw, progress=progress)
    try:
        return _recompute_rwkv_calibration_data(
            mw,
            progress=progress,
            history=history,
            history_context=history_context,
        )
    finally:
        del history
        _release_rwkv_free_memory()


def prepare_rwkv_calibration_data(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Refresh both calibration datasets without rebuilding active RWKV state."""

    reviewer = SimpleNamespace(mw=mw)
    col = _collection(reviewer)
    if col is None:
        return False
    backend = getattr(col, "_backend")
    _report_rwkv_state_cache_progress(
        progress, "Clearing historical prediction caches..."
    )
    backend.clear_review_retrievability_cache()
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is not None:
        (cache_dir / _RWKV_CALIBRATION_EPOCH_FILE).unlink(missing_ok=True)
    _report_rwkv_state_cache_progress(
        progress, "Rebuilding FSRS calibration predictions..."
    )
    backend.rebuild_fsrs_review_retrievability_cache()
    return recompute_rwkv_calibration_data(mw, progress=progress)


def prepare_rwkv_calibration_data_with_progress(mw: object) -> None:
    """Prepare FSRS and RWKV historical predictions with a progress dialog."""

    from aqt.utils import tooltip

    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        prepare_rwkv_calibration_data(mw)
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_preparation() -> None:
        if not operation.is_current():
            return
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            _run_on_main(mw, update)

        def prepare() -> bool:
            return prepare_rwkv_calibration_data(mw, progress=progress)

        def done(future: Future[bool]) -> None:
            try:
                prepared = future.result()
            except Exception:
                logger.exception("Calibration data preparation failed")
                tooltip("Calibration data preparation failed.", parent=parent)
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            if prepared:
                tooltip("Calibration data prepared.", parent=parent)
                logger.debug(
                    "Calibration data preparation finished: elapsed_ms=%.1f",
                    elapsed_ms,
                )
            else:
                tooltip(
                    "Calibration data could not be prepared.",
                    parent=parent,
                )

        operation.with_progress(
            prepare,
            done,
            parent=parent,
            label="Preparing calibration data...",
            immediate=True,
            uses_collection=True,
            title="Calibration Data",
        )

    _run_on_main(mw, start_preparation)


def compare_rwkv_first_review_elapsed_metrics(
    mw: object,
    *,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> dict[str, object]:
    """Compare RWKV logloss with first-review elapsed time missing vs card creation."""

    configure_reviewer_backend_from_environment()
    backend = _reviewer_backend
    if backend is None:
        return _rwkv_unavailable_metric_comparison("RWKV backend is not available.")

    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    reset_cache_snapshot = getattr(backend, "reset_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not (
        callable(cache_snapshot)
        and callable(restore_cache_snapshot)
        and callable(reset_cache_snapshot)
        and callable(warm_up)
    ):
        logger.debug(
            "RWKV first-review elapsed comparison skipped: backend does not support snapshots"
        )
        return _rwkv_unavailable_metric_comparison(
            "RWKV backend does not support comparison replay."
        )

    cache_snapshot, restore_cache_snapshot = _rwkv_temporary_replay_snapshot_callables(
        backend,
        cache_snapshot,
        restore_cache_snapshot,
    )
    reviewer = SimpleNamespace(mw=mw)
    start = time.monotonic()
    try:
        with _temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
        ) as temporary:
            if temporary is None:
                return _rwkv_unavailable_metric_comparison(
                    "RWKV backend state is busy."
                )
            operation, _original_snapshot = temporary

            def current_progress(
                label: str,
                value: int | None = None,
                maximum: int | None = None,
            ) -> None:
                operation.require_current()
                _report_rwkv_state_cache_progress(
                    progress,
                    label,
                    value,
                    maximum,
                )

            current_progress(
                "Loading RWKV review history with missing first-review elapsed time...",
            )
            missing_history = _historical_rwkv_review_inputs(
                reviewer,
                deck_id=deck_id,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.MISSING,
                progress=current_progress,
            )
            operation.require_current()
            missing_predictions = _rwkv_calibration_predictions_for_history(
                backend,
                warm_up,
                reset_cache_snapshot,
                missing_history,
                progress=progress,
                label="Replaying RWKV history with missing first-review elapsed time",
                is_current=operation.is_current,
            )
            current_progress(
                "Loading RWKV review history with creation-based first-review elapsed time...",
            )
            card_creation_history = _historical_rwkv_review_inputs(
                reviewer,
                deck_id=deck_id,
                first_review_elapsed_source=RwkvFirstReviewElapsedSource.CARD_CREATION,
                progress=current_progress,
            )
            operation.require_current()
            card_creation_predictions = _rwkv_calibration_predictions_for_history(
                backend,
                warm_up,
                reset_cache_snapshot,
                card_creation_history,
                progress=progress,
                label=(
                    "Replaying RWKV history with creation-based first-review elapsed time"
                ),
                is_current=operation.is_current,
            )
            current_progress(
                "Computing RWKV first-review elapsed comparison metrics...",
            )
            comparison = {
                "available": True,
                "deckId": deck_id or 0,
                "missing": _rwkv_calibration_metrics_for_history(
                    missing_history,
                    missing_predictions,
                ),
                "cardCreation": _rwkv_calibration_metrics_for_history(
                    card_creation_history,
                    card_creation_predictions,
                ),
            }
            operation.require_current()
            logger.debug(
                "RWKV first-review elapsed comparison finished: deck_id=%s "
                "missing_reviews=%s card_creation_reviews=%s missing_predictions=%s "
                "card_creation_predictions=%s elapsed_ms=%.1f",
                deck_id,
                len(missing_history.reviews),
                len(card_creation_history.reviews),
                len(missing_predictions),
                len(card_creation_predictions),
                (time.monotonic() - start) * 1000,
            )
            return comparison
    except _ReviewerBackendWarmupInvalidated:
        logger.debug("RWKV first-review elapsed comparison invalidated")
        return _rwkv_unavailable_metric_comparison(
            "RWKV backend state changed during comparison."
        )
    except Exception:
        logger.exception("RWKV first-review elapsed comparison failed")
        return _rwkv_unavailable_metric_comparison(
            "RWKV first-review elapsed comparison failed."
        )


def _rwkv_unavailable_metric_comparison(reason: str) -> dict[str, object]:
    return {
        "available": False,
        "reason": reason,
        "baseline": _rwkv_empty_calibration_metrics(),
        "features": {},
        "split": {},
    }


def _rwkv_calibration_fold_role_maps(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> tuple[dict[int, str], dict[int, int]]:
    review_ids = [
        review_id
        for review_id, review_input in zip(
            history.review_ids,
            history.reviews,
            strict=True,
        )
        if review_input.ease is not None
    ]
    if len(review_ids) < 2:
        return {}, {}

    fsrs_validation_folds = _active_fsrs_validation_fold_indices(
        reviewer,
        last_review_id=history.last_review_id,
    )
    if fsrs_validation_folds:
        sample_role_by_review_id = {
            review_id: (
                _RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD
                if review_id in fsrs_validation_folds
                else _RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
            )
            for review_id in review_ids
        }
        fold_index_by_review_id = {
            review_id: fsrs_validation_folds.get(review_id, -1)
            for review_id in review_ids
        }
        aligned_reviews = sum(
            review_id in fsrs_validation_folds for review_id in review_ids
        )
        logger.debug(
            "aligned RWKV calibration samples with FSRS validation folds: "
            "reviews=%s validation_reviews=%s",
            len(review_ids),
            aligned_reviews,
        )
        return sample_role_by_review_id, fold_index_by_review_id

    train_end = max(1, int(len(review_ids) * _RWKV_CALIBRATION_TRAIN_FRACTION))
    train_end = min(train_end, len(review_ids) - 1)
    sample_role_by_review_id = {
        review_id: _RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT
        for review_id in review_ids[:train_end]
    }
    fold_index_by_review_id = {review_id: -1 for review_id in review_ids[:train_end]}
    sample_role_by_review_id.update(
        {
            review_id: _RWKV_RETRIEVABILITY_SAMPLE_ROLE_TEST_FOLD
            for review_id in review_ids[train_end:]
        }
    )
    fold_index_by_review_id.update(
        {review_id: 0 for review_id in review_ids[train_end:]}
    )
    return sample_role_by_review_id, fold_index_by_review_id


def _active_fsrs_validation_fold_indices(
    reviewer: object,
    *,
    last_review_id: int,
) -> dict[int, int] | None:
    """Return the FSRS validation rows currently visible to calibration graphs."""

    backend = getattr(_collection(reviewer), "_backend", None)
    if backend is None:
        return None
    try:
        return dict(backend.active_fsrs_validation_folds(last_review_id))
    except Exception:
        logger.debug(
            "FSRS validation folds unavailable for RWKV calibration alignment",
            exc_info=True,
        )
        return None


def _rwkv_calibration_test_folds_match_fsrs(
    reviewer: object,
    *,
    last_review_id: int,
) -> bool:
    fsrs_validation_folds = _active_fsrs_validation_fold_indices(
        reviewer,
        last_review_id=last_review_id,
    )
    if not fsrs_validation_folds:
        return True

    backend = getattr(_collection(reviewer), "_backend", None)
    if backend is None:
        return False
    try:
        active_test_folds = backend.active_rwkv_test_folds(last_review_id)
    except Exception:
        logger.debug(
            "failed to verify RWKV calibration alignment with FSRS folds",
            exc_info=True,
        )
        return False

    return bool(active_test_folds) and all(
        fsrs_validation_folds.get(review_id) == fold_index
        for review_id, fold_index in active_test_folds.items()
    )


def _rwkv_calibration_predictions_for_history(
    backend: object,
    warm_up: object,
    reset_cache_snapshot: Callable[[], object],
    history: RwkvHistoricalReviewInputs,
    *,
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    is_current: Callable[[], bool] | None = None,
) -> dict[int, float]:
    predictions: dict[int, float] = {}

    def require_current() -> None:
        if is_current is not None:
            _require_reviewer_backend_warmup_current(is_current)

    def record_prediction(review_id: int, retrievability: float) -> None:
        if review_id > 0 and _valid_probability(retrievability):
            predictions[review_id] = float(retrievability)

    require_current()
    reset_cache_snapshot()
    started_at = time.monotonic()

    def progress_callback(replay_progress: RwkvWarmUpProgress) -> None:
        require_current()
        _report_rwkv_review_replay_progress(
            progress,
            label=label,
            replay_progress=replay_progress,
            elapsed_seconds=time.monotonic() - started_at,
        )

    if isinstance(backend, RwkvStatefulReviewerBackend):
        backend.warm_up(
            history.reviews,
            review_ids=history.review_ids,
            prediction_recorder=record_prediction,
            progress=progress_callback,
        )
        require_current()
        return predictions

    if not callable(warm_up):
        return predictions

    warm_up_callable = cast(Callable[..., Any], warm_up)
    warm_up_parameters = _callable_parameters(warm_up_callable)
    if not _supports_rwkv_warm_up_prediction_recorder(warm_up_parameters):
        return predictions

    kwargs: dict[str, object] = {
        "review_ids": history.review_ids,
        "prediction_recorder": record_prediction,
    }
    if _callable_accepts_keyword(warm_up_parameters, "progress"):
        kwargs["progress"] = progress_callback
    warm_up_callable(history.reviews, **kwargs)
    require_current()
    return predictions


def _rwkv_calibration_metrics_for_history(
    history: RwkvHistoricalReviewInputs,
    predictions_by_review_id: Mapping[int, float],
) -> dict[str, float | int]:
    prior_long_term_reviews_by_card: dict[int, int] = {}
    prior_lapses_by_card: dict[int, int] = {}
    pairs: list[RwkvCalibrationMetricPair] = []

    for review_id, review_input in zip(
        history.review_ids,
        history.reviews,
        strict=True,
    ):
        prediction = predictions_by_review_id.get(review_id)
        if prediction is None or review_input.ease is None:
            continue

        card_id = review_input.identity.card_id
        elapsed_days = review_input.current_elapsed_days
        is_long_term_review = (
            isinstance(elapsed_days, int)
            and not isinstance(elapsed_days, bool)
            and elapsed_days >= 1
        )
        prior_long_term_reviews = prior_long_term_reviews_by_card.get(card_id, 0)
        prior_lapses = prior_lapses_by_card.get(card_id, 0)
        long_term_reviews = prior_long_term_reviews + int(is_long_term_review)

        pairs.append(
            (
                prediction,
                0 if review_input.ease == 1 else 1,
                (
                    _rwkv_calibration_metric_delta_t_bin(
                        elapsed_days if isinstance(elapsed_days, int) else -1
                    ),
                    _rwkv_calibration_metric_count_bin(
                        long_term_reviews + 1.0,
                        1.99,
                        1.89,
                    ),
                    (
                        0
                        if prior_lapses == 0
                        else _rwkv_calibration_metric_count_bin(
                            prior_lapses,
                            1.65,
                            1.73,
                        )
                    ),
                ),
            )
        )

        prior_long_term_reviews_by_card[card_id] = long_term_reviews
        if review_input.ease == 1:
            prior_lapses_by_card[card_id] = prior_lapses + 1

    return _rwkv_calibration_metrics(pairs)


def _rwkv_empty_calibration_metrics() -> dict[str, float | int]:
    return {
        "count": 0,
        "positives": 0,
        "recallRate": 0.0,
        "logLoss": 0.0,
        "brier": 0.0,
        "rmse": 0.0,
        "bins": 0,
        "rmseBins": 0.0,
    }


def _rwkv_calibration_metrics(
    pairs: Sequence[RwkvCalibrationMetricPair],
) -> dict[str, float | int]:
    count = 0
    positives = 0
    log_loss = 0.0
    brier = 0.0
    bin_totals: dict[RwkvCalibrationMetricBin, list[float]] = {}
    for prediction, outcome, recall_bin in pairs:
        prediction = _rwkv_calibration_metric_probability(prediction)
        count += 1
        positives += outcome
        log_loss -= outcome * math.log(prediction) + (1 - outcome) * math.log(
            1 - prediction
        )
        brier += (prediction - outcome) ** 2
        value = bin_totals.setdefault(recall_bin, [0.0, 0.0, 0.0])
        value[0] += prediction
        value[1] += outcome
        value[2] += 1.0

    if count == 0:
        return _rwkv_empty_calibration_metrics()

    return {
        "count": count,
        "positives": positives,
        "recallRate": positives / count,
        "logLoss": log_loss / count,
        "brier": brier / count,
        "rmse": math.sqrt(brier / count),
        "bins": len(bin_totals),
        "rmseBins": _rwkv_calibration_metric_rmse_bins(bin_totals),
    }


def _rwkv_calibration_metric_probability(value: float) -> float:
    return min(
        max(float(value), _RWKV_CALIBRATION_METRIC_EPSILON),
        1.0 - _RWKV_CALIBRATION_METRIC_EPSILON,
    )


def _rwkv_calibration_metric_rmse_bins(
    bin_totals: Mapping[RwkvCalibrationMetricBin, Sequence[float]],
) -> float:
    weight_sum = sum(value[2] for value in bin_totals.values())
    if weight_sum == 0:
        return 0.0

    squared_error_sum = 0.0
    for predicted_sum, actual_sum, count in bin_totals.values():
        predicted = predicted_sum / count
        actual = actual_sum / count
        squared_error_sum += (predicted - actual) ** 2 * count
    return math.sqrt(squared_error_sum / weight_sum)


def _rwkv_calibration_metric_delta_t_bin(delta_t: int) -> int:
    if delta_t <= 0:
        return 0
    return _rwkv_calibration_metric_count_bin(delta_t, 248.0, 3.62)


def _rwkv_calibration_metric_count_bin(
    value: float,
    multiplier: float,
    base: float,
) -> int:
    if value <= 0:
        return 0
    binned = multiplier * base ** math.floor(math.log(value, base))
    return round(binned) if math.isfinite(binned) and binned >= 0 else 0


def load_rwkv_state_cache(
    mw: object,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> bool:
    """Restore a usable RWKV state cache without starting a full rebuild."""

    configure_reviewer_backend_from_environment()
    if _reviewer_backend is None:
        return False

    return _prepare_reviewer_backend_from_cache(
        SimpleNamespace(mw=mw),
        progress=progress,
    )


def rwkv_state_cache_usable(
    mw: object,
    *,
    dynamic_preset_replay_enabled: bool | None = None,
) -> bool:
    """Return true when the current collection has a usable local RWKV cache."""

    context = SimpleNamespace(mw=mw)
    metadata = _read_rwkv_state_cache_metadata(context)
    if metadata is None:
        return False

    if metadata.get("version") == _RWKV_STATE_CACHE_VERSION:
        with _reviewer_backend_state_lock:
            backend = _reviewer_backend
        return (
            _read_rwkv_state_cache_binary(
                context,
                backend=backend,
                dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
            )
            is not None
        )
    return _rwkv_state_cache_metadata_usable(
        context,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
    )


def prepare_rwkv_state_cache_on_startup(mw: object) -> None:
    """Restore or prompt for RWKV state cache preparation after profile open."""

    begin_rwkv_state_cache_startup(mw)
    finish_rwkv_state_cache_startup(mw)


def rwkv_profile_models_did_change(
    mw: object, *, previous_profile: Mapping[str, object]
) -> None:
    """Offer to rebuild when saved profile settings select different models."""
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    target = _rwkv_runtime_models_for_profile(mw)
    config_state = _rwkv_collection_config_state(SimpleNamespace(mw=mw))
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
        if backend is not None and not isinstance(backend, EmbeddedRwkvReviewerBackend):
            return
        if backend is None:
            active = _rwkv_runtime_models_for_profile(mw, profile=previous_profile)
        else:
            active = RwkvRuntimeModels(backend.model_name, backend.instant_model_name)
        if active == target:
            return
        if not config_state.review_enabled:
            if backend is not None:
                set_reviewer_backend(None)
            return

        pending = object()
        _set_rwkv_status_value(mw, "_rwkv_model_change_pending", pending)
        set_reviewer_backend(None)

    collection = _collection(SimpleNamespace(mw=mw))
    decision_made = False

    def is_current() -> bool:
        return (
            getattr(mw, "_rwkv_model_change_pending", None) is pending
            and _collection(SimpleNamespace(mw=mw)) is collection
        )

    def on_choice(choice: int, *, resume: bool = False) -> None:
        nonlocal decision_made
        if not is_current():
            return
        if not resume:
            if decision_made:
                return
            decision_made = True
        if choice not in (0, 1):
            _set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)
            mark_rwkv_state_declined(mw, source="model change prompt")
            if not getattr(mw, "_rwkv_state_cache_loading", False):
                _finish_rwkv_state_cache_operation(
                    mw, ready=False, prewarm_reason="model change declined"
                )
            return
        if getattr(mw, "_rwkv_state_cache_loading", False):
            callbacks: list[Callable[[bool], None]] = getattr(
                mw, "_rwkv_state_cache_completion_callbacks", []
            )
            callbacks.append(lambda _ready: on_choice(choice, resume=True))
            setattr(mw, "_rwkv_state_cache_completion_callbacks", callbacks)
            return

        _set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)

        def refresh_review(ready: bool) -> None:
            if (
                ready
                and getattr(mw, "state", None) == "review"
                and _collection(SimpleNamespace(mw=mw)) is collection
            ):
                getattr(mw, "reviewer").op_executed(
                    collection_pb2.OpChanges(study_queues=True), None, focused=True
                )

        build_rwkv_state_cache_with_progress(
            mw,
            force_rebuild=True,
            record_retrievability_cache=choice == 1,
            on_done=refresh_review,
        )

    def prompt() -> None:
        if not is_current():
            if getattr(mw, "_rwkv_model_change_pending", None) is pending:
                _set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)
            return
        from aqt.utils import ask_user_dialog

        app = getattr(mw, "app", None)
        active_modal = getattr(app, "activeModalWidget", lambda: None)()
        parent = cast(QWidget, active_modal or mw)
        dialog = ask_user_dialog(
            "The RWKV model has changed. Build its state from review history now?\n\n"
            "If you cancel, RWKV state will be unavailable until "
            "you build it, for example with Build Cache in Deck Options.",
            callback=on_choice,
            buttons=[
                "Build State Only",
                "Build State + Calibration Data",
                QMessageBox.StandardButton.Cancel,
            ],
            default_button=0,
            parent=parent,
            title="RWKV State Cache",
        )
        dialog.setEscapeButton(QMessageBox.StandardButton.Cancel)
        # Button callbacks can run after finished; defer the close fallback so
        # it does not override a selected build option.
        dialog.finished.connect(
            lambda _result: QTimer.singleShot(0, lambda: on_choice(2))
        )

    # The save operation must finish closing or updating Deck Options first.
    QTimer.singleShot(0, prompt)


def begin_rwkv_state_cache_startup(mw: object) -> None:
    """Invalidate resident state before startup sync can change the collection."""

    _invalidate_reviewer_backend_runtime_state_for_profile_open()
    _set_rwkv_status_value(mw, "_rwkv_state_write_error", None)
    _set_rwkv_status_value(mw, "_rwkv_model_change_pending", None)
    from aqt.rwkv_precision import state_precision_for_profile
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    profile = getattr(getattr(mw, "pm", None), "profile", None)
    if isinstance(_reviewer_backend, EmbeddedRwkvReviewerBackend) and (
        _reviewer_backend.state_precision != state_precision_for_profile(profile)
        or (
            _reviewer_backend.model_name,
            getattr(_reviewer_backend, "instant_model_name", None),
        )
        != tuple(_rwkv_runtime_models_for_profile(mw))
    ):
        set_reviewer_backend(None)
    _set_rwkv_state_cache_recovery_failed(mw, False)
    _set_rwkv_status_value(mw, "_rwkv_state_declined", False)
    _set_rwkv_state_cache_loading(mw, True)


def finish_rwkv_state_cache_startup(mw: object) -> None:
    """Restore or prompt after any automatic startup sync has completed."""

    config_state = _rwkv_collection_config_state(SimpleNamespace(mw=mw))
    if not config_state.review_enabled:
        _set_rwkv_state_cache_loading(mw, False)
        _notify_rwkv_state_cache_completion(mw, False)
        return

    load_rwkv_state_cache_with_progress(
        mw,
        prompt_if_unavailable=True,
    )


def maybe_prompt_for_rwkv_state_cache(mw: object) -> None:
    """Prompt once per session to build the local RWKV state cache if needed."""

    if _rwkv_startup_prompt_shown:
        return
    config_state = _rwkv_collection_config_state(SimpleNamespace(mw=mw))
    if not config_state.review_enabled:
        return
    if rwkv_state_cache_usable(
        mw,
        dynamic_preset_replay_enabled=config_state.dynamic_preset_replay_enabled,
    ):
        return

    _show_rwkv_state_cache_prompt(mw)


def _rwkv_resident_state_ready(mw: object) -> bool:
    reviewer = SimpleNamespace(mw=mw)
    return _reviewer_backend_warmup_key(
        reviewer
    ) is not None and _reviewer_backend_warmed_up(reviewer)


def filtered_deck_rwkv_state_cold(mw: object) -> bool:
    """Cheap GUI preflight; leave history validation and cache restore to the worker."""

    if not configure_reviewer_backend_from_environment():
        return False
    if _rwkv_resident_state_ready(mw) or rwkv_state_cache_loading(mw):
        return False
    reviewer = SimpleNamespace(mw=mw)
    metadata = _read_rwkv_state_cache_metadata(reviewer)
    return metadata is None or not _rwkv_state_cache_metadata_compatible(
        reviewer, metadata
    )


def _show_rwkv_state_cache_prompt(mw: object) -> None:
    global _rwkv_startup_prompt_shown

    if _rwkv_startup_prompt_shown:
        return
    if not configure_reviewer_backend_from_environment():
        return
    if _rwkv_resident_state_ready(mw):
        return

    _rwkv_startup_prompt_shown = True
    parent = cast(QWidget | None, mw)

    def prompt() -> None:
        if _rwkv_resident_state_ready(mw):
            return

        from aqt.utils import ask_user_dialog

        def on_choice(choice: int) -> None:
            if choice not in (0, 1):
                if not _rwkv_resident_state_ready(mw):
                    mark_rwkv_state_declined(mw, source="startup prompt")
                return
            if _rwkv_resident_state_ready(mw):
                return
            if choice == 0:
                build_rwkv_state_cache_with_progress(
                    mw,
                    record_retrievability_cache=False,
                )
            elif choice == 1:
                build_rwkv_state_cache_with_progress(
                    mw,
                    record_retrievability_cache=True,
                )

        ask_user_dialog(
            "RWKV review is enabled, but the local RWKV state cache is not ready.\n\n"
            "Build the state cache only to start reviewing sooner. Build with "
            "calibration data if you also want historical RWKV predictions prepared "
            "for calibration/stat features.",
            callback=on_choice,
            buttons=[
                "Build State Only",
                "Build State + Calibration Data",
                QMessageBox.StandardButton.Cancel,
            ],
            default_button=1,
            parent=parent,
            title="RWKV State Cache",
        )

    taskman = getattr(mw, "taskman", None)
    run_on_main = getattr(taskman, "run_on_main", None)
    if callable(run_on_main):
        run_on_main(prompt)
    else:
        prompt()


def rwkv_state_cache_loading(mw: object) -> bool:
    """Return whether count preparation must wait for RWKV state restoration."""

    if (
        getattr(mw, "_rwkv_model_change_pending", None) is not None
        or getattr(mw, "_rwkv_state_cache_loading", False)
        or getattr(mw, "_rwkv_state_cache_recovery_scheduled", False)
    ):
        return True
    return _reviewer_backend_warmup_pending(SimpleNamespace(mw=mw))


def _set_rwkv_status_value(mw: object, name: str, value: object) -> None:
    previous = getattr(mw, name, None)
    setattr(mw, name, value)
    if previous != value:
        _request_rwkv_status_refresh(mw=mw)


def _set_rwkv_state_cache_loading(mw: object, loading: bool) -> None:
    _set_rwkv_status_value(mw, "_rwkv_state_cache_loading", loading)


def _set_rwkv_state_cache_recovery_scheduled(mw: object, scheduled: bool) -> None:
    _set_rwkv_status_value(mw, "_rwkv_state_cache_recovery_scheduled", scheduled)


def _set_rwkv_state_cache_recovery_failed(mw: object, failed: bool) -> None:
    _set_rwkv_status_value(mw, "_rwkv_state_cache_recovery_failed", failed)


def rwkv_state_declined(mw: object) -> bool:
    return bool(getattr(mw, "_rwkv_state_declined", False))


def mark_rwkv_state_declined(mw: object, *, source: str) -> None:
    was_declined = rwkv_state_declined(mw)
    _set_rwkv_status_value(mw, "_rwkv_state_declined", True)
    if not was_declined:
        logger.info("RWKV state declined for this session: source=%s", source)


def _clear_rwkv_state_declined(mw: object) -> None:
    was_declined = rwkv_state_declined(mw)
    _set_rwkv_status_value(mw, "_rwkv_state_declined", False)
    if was_declined:
        logger.info("RWKV state decline cleared: explicit build requested")


def request_rwkv_state_cache_recovery(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool = False,
) -> bool:
    """Schedule one visible canonical recovery when resident RWKV state is cold."""

    return _request_rwkv_state_cache_recovery(
        mw,
        reason=reason,
        allow_during_review=allow_during_review,
        refresh_when_ready=False,
    )


def _request_rwkv_state_cache_recovery(
    mw: object,
    *,
    reason: str,
    allow_during_review: bool,
    refresh_when_ready: bool,
) -> bool:
    """refresh_when_ready schedules the ready-state view refresh, for a request
    deferred while a temporary operation held the state."""

    if getattr(mw, "_rwkv_model_change_pending", None) is not None:
        return False
    reviewer = SimpleNamespace(mw=mw)
    collection = _collection(reviewer)
    if not _rwkv_collection_config_state(reviewer).review_enabled:
        return False
    if not configure_reviewer_backend_from_environment():
        return False
    if _rwkv_resident_state_ready(mw) and not refresh_when_ready:
        return False
    if getattr(mw, "_rwkv_state_cache_recovery_failed", False):
        logger.debug(
            "RWKV state recovery request suppressed after failure: reason=%s",
            reason,
        )
        return False
    if rwkv_state_declined(mw):
        logger.debug(
            "RWKV state recovery request suppressed after decline: reason=%s",
            reason,
        )
        return False
    if _defer_rwkv_state_recovery_while_held(
        mw, reason=reason, allow_during_review=allow_during_review
    ):
        return False
    if getattr(mw, "_rwkv_state_cache_loading", False) or getattr(
        mw,
        "_rwkv_state_cache_recovery_scheduled",
        False,
    ):
        logger.debug(
            "RWKV state recovery request coalesced: reason=%s",
            reason,
        )
        return False

    _set_rwkv_state_cache_recovery_scheduled(mw, True)
    logger.info("RWKV state recovery scheduled: reason=%s", reason)

    def refresh_review(ready: bool) -> None:
        if (
            ready
            and getattr(mw, "state", None) == "review"
            and _collection(reviewer) is collection
        ):
            getattr(mw, "reviewer").op_executed(
                collection_pb2.OpChanges(study_queues=True),
                None,
                focused=True,
            )

    def start_recovery() -> None:
        _set_rwkv_state_cache_recovery_scheduled(mw, False)
        if getattr(mw, "_rwkv_model_change_pending", None) is not None:
            return
        allowed_states: tuple[str, ...] = ("deckBrowser", "overview")
        if allow_during_review:
            allowed_states += ("review",)
        if (
            _collection(reviewer) is not collection
            or getattr(mw, "state", None) not in allowed_states
        ):
            logger.debug(
                "RWKV state recovery cancelled outside its collection or view: reason=%s state=%s",
                reason,
                getattr(mw, "state", None),
            )
            return
        if not _rwkv_collection_config_state(reviewer).review_enabled:
            _refresh_active_rwkv_count_view(mw)
            return
        if _rwkv_resident_state_ready(mw):
            _refresh_active_rwkv_count_view(mw)
            from aqt import gui_hooks

            gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
            if allow_during_review:
                refresh_review(True)
            return

        if rwkv_state_declined(mw):
            logger.debug(
                "RWKV state recovery request suppressed after decline: reason=%s",
                reason,
            )
            return
        if _defer_rwkv_state_recovery_while_held(
            mw, reason=reason, allow_during_review=allow_during_review
        ):
            return
        logger.info("RWKV state recovery starting: reason=%s", reason)
        try:
            build_rwkv_state_cache_with_progress(
                mw,
                recovery_reason=reason,
                on_done=refresh_review if allow_during_review else None,
            )
        except Exception:
            _set_rwkv_state_cache_recovery_failed(mw, True)
            logger.exception("failed to start RWKV state recovery: reason=%s", reason)

    progress_manager = getattr(mw, "progress", None)
    single_shot = getattr(progress_manager, "single_shot", None)
    if callable(single_shot):
        single_shot(0, start_recovery)
    else:
        _run_on_main(mw, start_recovery)
    return True


def _refresh_active_rwkv_count_view(mw: object) -> bool:
    if getattr(mw, "state", None) not in ("deckBrowser", "overview"):
        return False
    refresh = getattr(mw, "onRefreshTimer", None)
    if not callable(refresh):
        return False
    logger.debug("refreshing active count view after RWKV state cache operation")
    refresh()
    return True


def _notify_rwkv_state_cache_completion(mw: object, ready: bool) -> bool:
    callbacks: list[Callable[[bool], None]] = getattr(
        mw, "_rwkv_state_cache_completion_callbacks", []
    )
    setattr(mw, "_rwkv_state_cache_completion_callbacks", [])
    for callback in callbacks:
        try:
            callback(ready)
        except Exception:
            logger.exception("RWKV state cache completion callback failed")
    if ready:
        from aqt import gui_hooks

        gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
    return bool(callbacks)


def _finish_rwkv_state_cache_operation(
    mw: object,
    *,
    ready: bool,
    prewarm_reason: str,
) -> None:
    _set_rwkv_state_cache_recovery_scheduled(mw, False)
    _set_rwkv_state_cache_loading(mw, False)
    refreshed_counts = _refresh_active_rwkv_count_view(mw)
    notified = _notify_rwkv_state_cache_completion(mw, ready)
    # A waiting reviewer prepares its required queue before fetching another card.
    if notified or refreshed_counts or not ready:
        return
    prewarm_reviewer_queue_score_cache(
        SimpleNamespace(mw=mw),
        reason=prewarm_reason,
        include_parent_scope=False,
    )


def load_rwkv_state_cache_with_progress(
    mw: object,
    *,
    prompt_if_unavailable: bool = False,
) -> None:
    """Restore the local RWKV state cache with a lightweight progress dialog."""

    background = (
        prompt_if_unavailable
        and _rwkv_collection_config_state(SimpleNamespace(mw=mw)).instant_enabled
    )

    def finish(loaded: bool) -> None:
        if prompt_if_unavailable and not loaded:
            _set_rwkv_state_cache_loading(mw, False)
            if background or getattr(mw, "_rwkv_state_cache_completion_callbacks", []):
                build_rwkv_state_cache_with_progress(mw, recovery_reason="startup")
                return
            _show_rwkv_state_cache_prompt(mw)
            return
        _finish_rwkv_state_cache_operation(
            mw,
            ready=loaded,
            prewarm_reason="startup cache load",
        )

    _set_rwkv_state_cache_loading(mw, True)
    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        try:
            loaded = load_rwkv_state_cache(mw)
        except Exception:
            finish(False)
            if prompt_if_unavailable:
                logger.exception("RWKV state cache startup load failed")
                return
            raise
        finish(loaded)
        return

    def start_load() -> None:
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            _run_on_main(mw, update)

        def load() -> bool:
            return load_rwkv_state_cache(mw, progress=progress)

        def done(future: Future[bool]) -> None:
            try:
                loaded = future.result()
            except Exception:
                finish(False)
                logger.exception("RWKV state cache startup load failed")
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            if loaded:
                logger.debug(
                    "RWKV state cache startup load finished: elapsed_ms=%.1f",
                    elapsed_ms,
                )
            else:
                logger.debug(
                    "RWKV state cache startup load skipped: elapsed_ms=%.1f",
                    elapsed_ms,
                )
            finish(loaded)

        try:
            if background and callable(
                run := getattr(taskman, "run_in_background", None)
            ):
                run(lambda: load_rwkv_state_cache(mw), done)
                return
            with_progress(
                load,
                done,
                parent=parent,
                label="Loading RWKV state cache...",
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception:
            finish(False)
            if prompt_if_unavailable:
                logger.exception("failed to start RWKV state cache load")
                return
            raise

    _run_on_main(mw, start_load)


def revalidate_rwkv_state_after_legacy_reset(mw: object) -> None:
    """Coalesce legacy resets into one silent check of the retained state."""

    reviewer = SimpleNamespace(mw=mw)
    collection = _collection(reviewer)
    key = _reviewer_backend_warmup_key(reviewer)

    def can_revalidate() -> bool:
        if (
            key is None
            or _collection(reviewer) is not collection
            or _reviewer_backend_warmup_key(reviewer) != key
            or not _rwkv_collection_config_state(reviewer).review_enabled
            or rwkv_state_cache_loading(mw)
        ):
            return False
        with _reviewer_backend_state_lock:
            return key in _reviewer_backend_revalidation_candidates

    if not can_revalidate() or getattr(
        mw, "_rwkv_legacy_reset_revalidation_scheduled", False
    ):
        return

    progress = getattr(mw, "progress", None)
    single_shot = getattr(progress, "single_shot", None)
    run_in_background = getattr(getattr(mw, "taskman", None), "run_in_background", None)
    if not callable(single_shot) or not callable(run_in_background):
        return
    setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", True)

    def revalidate() -> bool:
        return can_revalidate() and _warm_up_reviewer_backend(
            reviewer, revalidate_only=True
        )

    def done(future: Future[bool]) -> None:
        setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
        try:
            ready = future.result()
        except Exception:
            logger.debug("RWKV legacy reset revalidation failed", exc_info=True)
            return
        logger.debug("RWKV legacy reset revalidation finished: ready=%s", ready)
        if not ready:
            # Another reset during the check re-armed a newer candidate.
            revalidate_rwkv_state_after_legacy_reset(mw)
            return
        if (
            _collection(reviewer) is not collection
            or _reviewer_backend_warmup_key(reviewer) != key
            or not _rwkv_resident_state_ready(mw)
        ):
            return
        _refresh_active_rwkv_count_view(mw)
        from aqt import gui_hooks

        gui_hooks.rwkv_state_did_prepare(cast(Any, mw))
        if getattr(mw, "state", None) == "review":
            getattr(mw, "reviewer").op_executed(
                collection_pb2.OpChanges(study_queues=True), None, focused=True
            )

    def start_revalidation() -> None:
        if not can_revalidate():
            setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
            return
        try:
            run_in_background(revalidate, done, uses_collection=True)
        except Exception:
            setattr(mw, "_rwkv_legacy_reset_revalidation_scheduled", False)
            logger.debug(
                "failed to start RWKV legacy reset revalidation", exc_info=True
            )

    single_shot(500, start_revalidation, requires_collection=False)


def refresh_rwkv_state_after_sync(
    mw: object,
    on_done: Callable[[], None],
) -> None:
    """Reconcile resident RWKV state with the merged review history."""

    col = getattr(mw, "col", None)
    if col is not None:
        col._rwkv_sync_changes_pending = False
    reviewer = SimpleNamespace(mw=mw)
    if not _rwkv_collection_config_state(reviewer).review_enabled:
        on_done()
        return
    if not configure_reviewer_backend_from_environment():
        on_done()
        return

    key = _reviewer_backend_warmup_key(reviewer)
    if key is None:
        on_done()
        return

    if rwkv_state_declined(mw) and not _rwkv_resident_state_ready(mw):
        logger.debug("RWKV post-sync state refresh skipped after decline")
        on_done()
        return

    _invalidate_reviewer_backend_state(
        reviewer,
        reason="post-sync refresh",
    )
    _set_rwkv_state_cache_loading(mw, True)

    start = time.monotonic()

    def progress(
        label: str,
        value: int | None,
        maximum: int | None,
    ) -> None:
        def update() -> None:
            progress_manager = getattr(mw, "progress", None)
            update_progress = getattr(progress_manager, "update", None)
            if callable(update_progress):
                update_progress(label=label, value=value, max=maximum)

        _run_on_main(mw, update)

    def refresh() -> bool:
        return _warm_up_reviewer_backend(
            reviewer,
            progress=progress,
            discard_resident_state=True,
        )

    completion_lock = threading.Lock()
    completed = False

    def done(future: Future[bool]) -> None:
        nonlocal completed
        with completion_lock:
            if completed:
                return
            completed = True
        try:
            ready = future.result()
        except Exception:
            logger.exception("RWKV post-sync state refresh failed")
            ready = False

        _set_rwkv_state_cache_loading(mw, False)

        logger.info(
            "RWKV post-sync state refresh finished: ready=%s elapsed_ms=%.1f",
            ready,
            (time.monotonic() - start) * 1000,
        )
        on_done()
        if col is None or getattr(mw, "col", None) is not col:
            logger.debug(
                "RWKV post-sync refresh skipped view refresh: collection closed"
            )
            return
        # The view rendered when the sync finished deferred its RWKV counts
        # while the state was reloading.
        _refresh_active_rwkv_count_view(mw)
        _notify_rwkv_state_cache_completion(mw, ready)

    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if callable(with_progress):
        try:
            with_progress(
                refresh,
                done,
                parent=cast(QWidget | None, mw),
                label="Updating RWKV state after sync...",
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception as exc:
            launch_future: Future[bool] = Future()
            launch_future.set_exception(exc)
            done(launch_future)
        return

    direct_future: Future[bool] = Future()
    try:
        direct_future.set_result(refresh())
    except Exception as exc:
        direct_future.set_exception(exc)
    done(direct_future)


def recover_reviewer_queue_state(
    reviewer: object,
    on_done: Callable[[bool], None],
) -> bool:
    """Recover cold RWKV state before an empty review queue ends the session."""

    mw = getattr(reviewer, "mw")
    if (
        _reviewer_backend is None
        or not reviewer_queue_order_enabled(reviewer)
        or _rwkv_resident_state_ready(mw)
        or getattr(mw, "_rwkv_state_cache_recovery_failed", False)
        or rwkv_state_declined(mw)
    ):
        if rwkv_state_declined(mw):
            logger.debug("RWKV empty review queue recovery suppressed after decline")
        return False
    try:
        build_rwkv_state_cache_with_progress(
            mw,
            recovery_reason="empty review queue",
            on_done=on_done,
        )
    except Exception:
        # The build's failure path has already notified the waiting reviewer.
        logger.exception("failed to start RWKV empty review queue recovery")
    return True


def _run_background_rwkv_recovery(
    mw: object,
    run: Callable[..., Any],
    done: Callable[[Future[_RwkvStateCacheBuildResult]], None],
    progress: RwkvStateCacheProgressCallback,
) -> None:
    """Read and publish on Anki's collection worker, replay the snapshot separately."""
    persistence_error: Exception | None = None
    collection = _collection(SimpleNamespace(mw=mw))

    def remember_error(error: Exception) -> None:
        nonlocal persistence_error
        persistence_error = error

    def stages() -> Generator[Callable[[], None], None, bool]:
        if (
            _collection(SimpleNamespace(mw=mw)) is not collection
            or not configure_reviewer_backend_from_environment()
        ):
            return False
        return (
            yield from _reviewer_backend_warmup_steps(
                SimpleNamespace(mw=mw),
                record_retrievability_cache=False,
                progress=progress,
                on_cache_persistence_error=remember_error,
                background_replay=True,
            )
        )

    steps = stages()

    def advance(
        error: Exception | None = None,
    ) -> Callable[[], None] | _RwkvStateCacheBuildResult:
        try:
            return steps.throw(error) if error else next(steps)
        except StopIteration as finished:
            return _RwkvStateCacheBuildResult(bool(finished.value), persistence_error)

    def advanced(future: Future) -> None:
        try:
            result = future.result()
        except Exception:
            done(future)
            return
        if isinstance(result, _RwkvStateCacheBuildResult):
            done(future)
            return

        def replayed(replay_future: Future) -> None:
            try:
                replay_future.result()
            except Exception as exc:
                run(partial(advance, exc), advanced)
            else:
                run(advance, advanced)

        try:
            run(result, replayed, uses_collection=False)
        except Exception as exc:
            run(partial(advance, exc), advanced)

    run(advance, advanced)


def build_rwkv_state_cache_with_progress(
    mw: object,
    *,
    force_rebuild: bool = False,
    record_retrievability_cache: bool = False,
    recovery_reason: str | None = None,
    on_done: Callable[[bool], None] | None = None,
) -> None:
    """Build local RWKV state without rebuilding historical calibration data."""

    if recovery_reason is None:
        _clear_rwkv_state_declined(mw)

    from aqt.utils import show_warning, tooltip

    if on_done is not None:
        callbacks: list[Callable[[bool], None]] = getattr(
            mw, "_rwkv_state_cache_completion_callbacks", []
        )
        callbacks.append(on_done)
        setattr(mw, "_rwkv_state_cache_completion_callbacks", callbacks)

    if getattr(mw, "_rwkv_state_cache_loading", False):
        logger.debug(
            "RWKV state cache operation coalesced: recovery_reason=%s",
            recovery_reason,
        )
        return

    _set_rwkv_state_cache_recovery_failed(mw, False)

    operation_reason = (
        "state cache recovery" if recovery_reason is not None else "state cache build"
    )
    progress_label = (
        "Recovering RWKV state..."
        if recovery_reason is not None
        else "Building RWKV state cache..."
    )

    def build(
        progress: RwkvStateCacheProgressCallback | None = None,
    ) -> _RwkvStateCacheBuildResult:
        persistence_error: Exception | None = None

        def remember_persistence_error(error: Exception) -> None:
            nonlocal persistence_error
            persistence_error = error

        ready = warm_up_rwkv_state(
            mw,
            force_rebuild=force_rebuild,
            require_retrievability_cache=record_retrievability_cache,
            record_retrievability_cache=record_retrievability_cache,
            progress=progress,
            on_cache_persistence_error=remember_persistence_error,
        )
        return _RwkvStateCacheBuildResult(
            ready=ready,
            persistence_error=persistence_error,
        )

    def finish(
        result: _RwkvStateCacheBuildResult,
        *,
        parent: QWidget | None,
        elapsed_ms: float,
    ) -> None:
        _set_rwkv_status_value(
            mw,
            "_rwkv_state_write_error",
            type(result.persistence_error).__name__
            if result.persistence_error
            else None,
        )
        if result.ready and result.persistence_error is not None:
            cache_dir = _rwkv_state_cache_dir(SimpleNamespace(mw=mw))
            error_text = (
                str(result.persistence_error) or type(result.persistence_error).__name__
            )
            show_warning(
                "RWKV state is ready for this session, but Anki could not save "
                "the local state cache. You may be asked to rebuild it again "
                "after restarting.\n\n"
                "Close Anki, check available disk space, and make sure antivirus "
                "or sync software is not locking the cache folder. If the problem "
                "continues, rename the cache folder before rebuilding.\n\n"
                f"Cache folder: {cache_dir or 'Unavailable'}\n"
                f"Error: {error_text}",
                parent=parent,
            )
            logger.warning(
                "RWKV state cache build only ready for current session: "
                "cache_dir=%s error=%s elapsed_ms=%.1f",
                cache_dir,
                result.persistence_error,
                elapsed_ms,
            )
        elif result.ready:
            tooltip(
                "RWKV review state recovered."
                if recovery_reason is not None
                else "RWKV state cache ready.",
                parent=parent,
            )
            logger.debug(
                "RWKV %s finished: recovery_reason=%s elapsed_ms=%.1f",
                operation_reason,
                recovery_reason,
                elapsed_ms,
            )
        else:
            tooltip(
                "RWKV state recovery failed."
                if recovery_reason is not None
                else "RWKV state cache could not be built.",
                parent=parent,
            )
        _set_rwkv_state_cache_recovery_failed(mw, not result.ready)
        _finish_rwkv_state_cache_operation(
            mw,
            ready=result.ready,
            prewarm_reason=operation_reason,
        )

    _set_rwkv_state_cache_loading(mw, True)
    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        start = time.monotonic()
        try:
            result = build()
        except Exception:
            _set_rwkv_state_cache_recovery_failed(mw, True)
            _finish_rwkv_state_cache_operation(
                mw,
                ready=False,
                prewarm_reason=operation_reason,
            )
            raise
        finish(
            result,
            parent=cast(QWidget | None, mw),
            elapsed_ms=(time.monotonic() - start) * 1000,
        )
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_build() -> None:
        if not operation.is_current():
            return
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                if signal := getattr(mw, "rwkv_state_progress", None):
                    signal.emit(label, value or 0, maximum or 0)
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            _run_on_main(mw, update)

        def background_progress(
            label: str, value: int | None, maximum: int | None
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                if signal := getattr(mw, "rwkv_state_progress", None):
                    signal.emit(label, value or 0, maximum or 0)

            _run_on_main(mw, update)

        def build_with_progress() -> _RwkvStateCacheBuildResult:
            return build(progress)

        def done(future: Future[_RwkvStateCacheBuildResult]) -> None:
            try:
                result = future.result()
            except Exception:
                _set_rwkv_state_cache_recovery_failed(mw, True)
                _finish_rwkv_state_cache_operation(
                    mw,
                    ready=False,
                    prewarm_reason=operation_reason,
                )
                logger.exception(
                    "RWKV %s failed: recovery_reason=%s",
                    operation_reason,
                    recovery_reason,
                )
                tooltip(
                    "RWKV state recovery failed."
                    if recovery_reason is not None
                    else "RWKV state cache build failed.",
                    parent=parent,
                )
                return

            finish(
                result,
                parent=parent,
                elapsed_ms=(time.monotonic() - start) * 1000,
            )

        try:
            if recovery_reason is not None and callable(
                run := getattr(taskman, "run_in_background", None)
            ):
                _run_background_rwkv_recovery(mw, run, done, background_progress)
                return
            operation.with_progress(
                build_with_progress,
                done,
                parent=parent,
                label=progress_label,
                immediate=True,
                uses_collection=True,
                title="RWKV State Cache",
            )
        except Exception:
            _set_rwkv_state_cache_recovery_failed(mw, True)
            _finish_rwkv_state_cache_operation(
                mw,
                ready=False,
                prewarm_reason=operation_reason,
            )
            raise

    _run_on_main(mw, start_build)


def simulate_rwkv_workload_bytes(
    data: bytes,
    *,
    cancel_event: threading.Event | None = None,
) -> bytes:
    request = scheduler_pb2.SimulateFsrsReviewRequest()
    request.ParseFromString(data)
    response = (
        compare_rwkv_and_fsrs_workload(request, cancel_event=cancel_event)
        if request.HasField("rwkv_comparison")
        else simulate_rwkv_workload(request, cancel_event=cancel_event)
    )
    return response.SerializeToString()


def rwkv_memorised_history_identity(mw: object) -> str:
    """Return the stable producer identity used by the local daily-R cache."""

    reviewer = SimpleNamespace(mw=mw)
    ready_identity = _rwkv_ready_state_cache_history_identity(
        reviewer,
    )
    warmup_key: tuple[int, int] | None = None
    observed_generation: int | None = None
    if ready_identity is None:
        warmup_key = _reviewer_backend_warmup_key(reviewer)
        if warmup_key is not None:
            with _reviewer_backend_state_lock:
                if _reviewer_backend_warmup_key(reviewer) == warmup_key:
                    observed_generation = (
                        _reviewer_backend_warmup_generations.setdefault(
                            warmup_key,
                            0,
                        )
                    )
                    cached = _rwkv_memorised_history_identity_cache.get(warmup_key)
                    if cached is not None:
                        cached_generation, cached_identity = cached
                        if cached_generation == observed_generation:
                            ready_identity = cached_identity
                        else:
                            _rwkv_memorised_history_identity_cache.pop(
                                warmup_key,
                                None,
                            )
    if ready_identity is None:
        history = _historical_rwkv_review_inputs(reviewer)
        ready_identity = _resident_state_identity(history)
        if warmup_key is not None and observed_generation is not None:
            with _reviewer_backend_state_lock:
                if (
                    _reviewer_backend_warmup_key(reviewer) == warmup_key
                    and _reviewer_backend_warmup_generations.get(warmup_key, 0)
                    == observed_generation
                ):
                    _rwkv_memorised_history_identity_cache[warmup_key] = (
                        observed_generation,
                        ready_identity,
                    )
    return _rwkv_memorised_history_identity(
        reviewer,
        last_review_id=ready_identity.last_review_id,
        review_count=ready_identity.review_count,
        history_hash=ready_identity.history_hash,
        replay_key=ready_identity.replay_key,
    )


def _rwkv_ready_state_cache_history_identity(
    reviewer: object,
) -> RwkvResidentStateIdentity | None:
    warmup_key = _reviewer_backend_warmup_key(reviewer)
    if warmup_key is None:
        return None

    with _reviewer_backend_state_lock:
        if warmup_key in _reviewer_backend_warmup_pending_generations:
            return None
        return _reviewer_backend_warmup_states.get(warmup_key)


def _rwkv_memorised_history_identity(
    reviewer: object,
    *,
    last_review_id: int,
    review_count: int,
    history_hash: str,
    replay_key: str,
) -> str:
    if not _rwkv_history_hash_is_valid(history_hash) or not replay_key:
        raise ValueError("invalid RWKV Memorised history identity")
    value = {
        "version": 4,
        "collection": _rwkv_collection_cache_key(reviewer),
        "model": _rwkv_model_cache_key(),
        "dynamicPresetReplay": _rwkv_dynamic_preset_replay_enabled_for_collection(
            reviewer
        ),
        "lastReviewId": last_review_id,
        "reviewCount": review_count,
        "historyHash": history_hash,
        "replayKey": replay_key,
        "dayOffset": _day_offset(reviewer),
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def start_rwkv_memorised_history(
    mw: object,
    display_card_ids: Sequence[int],
    resume: RwkvMemorisedHistoryResult | None = None,
) -> None:
    """Start an isolated, progressively readable daily RWKV history build."""

    global _rwkv_memorised_history_job

    selected = frozenset(
        card_id
        for card_id in display_card_ids
        if isinstance(card_id, int) and not isinstance(card_id, bool) and card_id > 0
    )
    request_identity = rwkv_memorised_history_identity(mw)
    job = RwkvMemorisedHistoryJob(
        cancel_event=threading.Event(),
        display_card_ids=selected,
        request_identity=request_identity,
    )
    if resume is not None:
        job.phase = "resuming"
        job.checkpoint = resume
        if not resume.complete:
            (
                job.retrievability_by_day,
                job.note_retrievability_by_day,
                job.card_count_by_day,
            ) = _rwkv_memorised_aggregate_series(resume, selected)
            job.current = sum(len(card.values) // 2 for card in resume.cards)
            job.total = resume.total
            job.first_day = resume.first_day
            job.completed_through_day = resume.completed_through_day
    with _rwkv_memorised_history_job_lock:
        current_job = _rwkv_memorised_history_job
        if current_job is not None:
            with current_job.lock:
                current_is_active = not current_job.done
            if (
                current_is_active
                and current_job.display_card_ids == selected
                and current_job.request_identity == request_identity
            ):
                logger.debug(
                    "reusing active RWKV Memorised history build: cards=%s",
                    len(selected),
                )
                return
            if current_is_active:
                current_job.cancel_event.set()
        _rwkv_memorised_history_job = job

    threading.Thread(
        target=_run_rwkv_memorised_history_job,
        args=(mw, job),
        name="rwkv-memorised-history",
        daemon=True,
    ).start()


def rwkv_memorised_history_progress() -> dict[str, object]:
    with _rwkv_memorised_history_job_lock:
        job = _rwkv_memorised_history_job
    if job is None:
        return {"phase": "idle", "current": 0, "total": 0, "done": False}

    with job.lock:
        return {
            "phase": job.phase,
            "current": job.current,
            "total": job.total,
            "firstDay": job.first_day,
            "completedThroughDay": job.completed_through_day,
            "retrievabilityByDay": list(job.retrievability_by_day),
            "noteRetrievabilityByDay": list(job.note_retrievability_by_day),
            "cardCountByDay": list(job.card_count_by_day),
            "done": job.done,
            "error": job.error,
        }


def rwkv_memorised_history_result() -> RwkvMemorisedHistoryResult | None:
    with _rwkv_memorised_history_job_lock:
        job = _rwkv_memorised_history_job
    if job is None:
        return None
    with job.lock:
        if not job.done:
            return None
        if job.error is not None:
            raise ValueError(job.error)
        return job.result


def rwkv_memorised_history_checkpoint() -> RwkvMemorisedHistoryResult | None:
    with _rwkv_memorised_history_job_lock:
        job = _rwkv_memorised_history_job
    if job is None:
        return None
    with job.lock:
        return job.checkpoint


def cancel_rwkv_memorised_history() -> None:
    with _rwkv_memorised_history_job_lock:
        job = _rwkv_memorised_history_job
    if job is not None and not job.done:
        job.cancel_event.set()


def _run_rwkv_memorised_history_job(
    mw: object,
    job: RwkvMemorisedHistoryJob,
) -> None:
    try:
        while True:
            try:
                _compute_rwkv_memorised_history(mw, job)
                break
            except _RwkvMemorisedPreempted as exc:
                # The traceback retains the compute frame and its full runtime.
                traceback.clear_frames(exc.__traceback__)
                with job.lock:
                    job.phase = "waiting"
                    completed_day = job.completed_through_day
            _release_rwkv_free_memory()
            logger.debug(
                "RWKV Memorised history yielded: completed_day=%s", completed_day
            )
            with _rwkv_heavy_replay_condition:
                while _rwkv_active_heavy_replays and not job.cancel_event.is_set():
                    # Callers can set the cancellation event directly.
                    _rwkv_heavy_replay_condition.wait(timeout=0.1)
            with job.lock:
                if job.cancel_event.is_set():
                    job.phase = "cancelled"
                    job.result = job.checkpoint
                    return
                job.phase = "resuming"
            logger.debug(
                "RWKV Memorised history resuming: completed_day=%s", completed_day
            )
    except InterruptedError as exc:
        traceback.clear_frames(exc.__traceback__)
        with job.lock:
            job.phase = "cancelled"
    except Exception as exc:
        # Logging handlers may retain the traceback. Keep its stack locations,
        # but free the completed compute frame's runtime and replay objects.
        traceback.clear_frames(exc.__traceback__)
        logger.exception("RWKV Memorised history build failed")
        with job.lock:
            job.phase = "failed"
            job.error = str(exc)
    finally:
        with job.lock:
            job.done = True
        # The compute frame (and its private runtime) has finished unwinding.
        _release_rwkv_free_memory()


def _predict_rwkv_memorised_day(
    runtime: object,
    previous_inputs: Sequence[RwkvReviewInput],
    *,
    day: int,
) -> Sequence[float]:
    packed_predict = getattr(
        runtime,
        "predict_memorised_retrievability_from_warm_up",
        None,
    )
    if callable(packed_predict):
        return _f32_array_from_little_endian_bytes(
            packed_predict(previous_inputs, day=day)
        )

    query_inputs = []
    for previous in previous_inputs:
        assert previous.day_offset is not None
        elapsed_days = max(0, day - previous.day_offset)
        query_inputs.append(
            replace(
                previous,
                is_query=True,
                ease=None,
                duration_millis=None,
                day_offset=day,
                current_elapsed_days=elapsed_days,
                current_elapsed_seconds=elapsed_days * 86_400,
            )
        )
    predict = getattr(runtime, "predict_retrievability_many_from_warm_up", None)
    if not callable(predict):
        raise ValueError("RWKV resident-state prediction is unavailable")
    return cast(Sequence[float], predict(query_inputs))


def _compute_rwkv_memorised_history(
    mw: object,
    job: RwkvMemorisedHistoryJob,
) -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    reviewer = SimpleNamespace(mw=mw)
    timing = _timing_today(reviewer)
    last_day = getattr(timing, "days_elapsed", None)
    if not isinstance(last_day, int):
        raise ValueError("RWKV scheduler timing is unavailable")

    history = _historical_rwkv_review_inputs(reviewer)
    review_pairs = [
        (review_id, review)
        for review_id, review in zip(history.review_ids, history.reviews, strict=True)
        if isinstance(review.day_offset, int)
    ]
    review_ids = [review_id for review_id, _review in review_pairs]
    reviews = [review for _review_id, review in review_pairs]
    identity = _rwkv_memorised_history_identity(
        reviewer,
        last_review_id=history.last_review_id,
        review_count=history.review_count,
        history_hash=history.history_hash,
        replay_key=history.replay_key,
    )
    if not reviews:
        with job.lock:
            job.phase = "complete"
            job.current = 0
            job.total = 0
            job.completed_through_day = last_day
            job.result = RwkvMemorisedHistoryResult(
                identity=identity,
                first_day=last_day,
                last_day=last_day,
                cards=(),
                completed_through_day=last_day,
            )
        return

    model_path = _current_embedded_rwkv_model_path()
    if model_path is None:
        raise ValueError("RWKV model is unavailable")

    first_day_by_card: dict[int, int] = {}
    note_id_by_card: dict[int, int | None] = {}
    for review in reviews:
        day = review.day_offset
        card_id = review.identity.card_id
        first_day_by_card.setdefault(card_id, day)
        note_id_by_card[card_id] = review.identity.note_id
    first_day = min(first_day_by_card.values())
    total = sum(last_day - day + 1 for day in first_day_by_card.values())

    selected_note_counts: dict[int, int] = {}
    for card_id in job.display_card_ids:
        note_id = note_id_by_card.get(card_id)
        if note_id is not None:
            selected_note_counts[note_id] = selected_note_counts.get(note_id, 0) + 1

    if _rwkv_heavy_replay_active():
        raise _RwkvMemorisedPreempted

    runtime = _RustRwkvRuntime(
        model_path=model_path,
        target_retention=_RWKV_DEFAULT_TARGET_RETENTION,
        max_interval_days=36_500,
        state_precision=_rwkv_state_precision(),
        model=_rwkv_model(),
    )
    (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
        display_retrievability,
        display_note_retrievability,
        display_card_count,
        current,
        loop_first_day,
        resumed,
    ) = _initial_rwkv_memorised_computation_state(
        job,
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        total=total,
        reviews=reviews,
        review_ids=review_ids,
        runtime=runtime,
    )
    timings = _RwkvMemorisedTimings()
    last_checkpoint_at = timings.started_at
    card_ids = sorted(active_inputs)

    with job.lock:
        job.phase = "computing"
        job.current = current
        job.total = total
        job.first_day = first_day
        job.completed_through_day = loop_first_day - 1 if resumed else None
        job.retrievability_by_day = list(display_retrievability)
        job.note_retrievability_by_day = list(display_note_retrievability)
        job.card_count_by_day = list(display_card_count)

    for day in range(loop_first_day, last_day + 1):
        if job.cancel_event.is_set():
            timings.log(
                phase="cancelled",
                current=current,
                total=total,
                force=True,
            )
            _finish_cancelled_rwkv_memorised_job(
                job,
                identity=identity,
                first_day=first_day,
                last_day=last_day,
                total=total,
                note_id_by_card=note_id_by_card,
                start_day_by_card=start_day_by_card,
                values_by_card=values_by_card,
            )
            return

        if _rwkv_heavy_replay_active():
            completed_day = job.completed_through_day
            if completed_day is not None:
                checkpoint = _rwkv_memorised_result_from_values(
                    identity=identity,
                    first_day=first_day,
                    last_day=last_day,
                    completed_through_day=completed_day,
                    total=total,
                    note_id_by_card=note_id_by_card,
                    start_day_by_card=start_day_by_card,
                    values_by_card=values_by_card,
                    complete=False,
                )
                with job.lock:
                    job.checkpoint = checkpoint
            raise _RwkvMemorisedPreempted

        day_start = review_index
        while review_index < len(reviews) and reviews[review_index].day_offset == day:
            review_index += 1
        day_reviews = reviews[day_start:review_index]
        warm_up_started_at = time.monotonic()
        runtime.warm_up_reviews_in_place(day_reviews)
        timings.warm_up_elapsed_seconds += time.monotonic() - warm_up_started_at

        active_card_added = False
        for review in day_reviews:
            card_id = review.identity.card_id
            if card_id not in active_inputs:
                active_card_added = True
            active_inputs[card_id] = review
            start_day_by_card.setdefault(card_id, day)
            values_by_card.setdefault(card_id, array("H"))

        if active_card_added:
            card_ids = sorted(active_inputs)

        prediction_started_at = time.monotonic()
        previous_inputs = [active_inputs[card_id] for card_id in card_ids]
        predictions = _predict_rwkv_memorised_day(
            runtime,
            previous_inputs,
            day=day,
        )
        timings.prediction_elapsed_seconds += time.monotonic() - prediction_started_at
        timings.prediction_count += len(card_ids)

        aggregate_started_at = time.monotonic()
        selected_sum = 0.0
        selected_note_sum = 0.0
        selected_count = 0
        for card_id, raw_prediction in zip(
            card_ids,
            predictions,
            strict=True,
        ):
            prediction = float(raw_prediction)
            prediction = min(max(prediction, 0.0), 1.0)
            values_by_card[card_id].append(round(prediction * 65_535))

            if card_id in job.display_card_ids:
                selected_sum += prediction
                selected_count += 1
                note_id = note_id_by_card.get(card_id)
                note_count = (
                    selected_note_counts.get(note_id, 0) if note_id is not None else 0
                )
                if note_count:
                    selected_note_sum += prediction / note_count

        display_retrievability.append(selected_sum)
        display_note_retrievability.append(selected_note_sum)
        display_card_count.append(selected_count)
        current += len(card_ids)
        with job.lock:
            job.current = current
            job.completed_through_day = day
            job.retrievability_by_day = list(display_retrievability)
            job.note_retrievability_by_day = list(display_note_retrievability)
            job.card_count_by_day = list(display_card_count)
        timings.aggregate_elapsed_seconds += time.monotonic() - aggregate_started_at
        timings.processed_days += 1

        now = time.monotonic()
        if now - last_checkpoint_at >= _RWKV_MEMORISED_CHECKPOINT_INTERVAL_SECONDS:
            checkpoint_started_at = time.monotonic()
            checkpoint = _rwkv_memorised_result_from_values(
                identity=identity,
                first_day=first_day,
                last_day=last_day,
                completed_through_day=day,
                total=total,
                note_id_by_card=note_id_by_card,
                start_day_by_card=start_day_by_card,
                values_by_card=values_by_card,
                complete=False,
            )
            with job.lock:
                job.checkpoint = checkpoint
            checkpoint_finished_at = time.monotonic()
            timings.checkpoint_elapsed_seconds += (
                checkpoint_finished_at - checkpoint_started_at
            )
            last_checkpoint_at = checkpoint_finished_at
        timings.log(phase="computing", current=current, total=total)

    result = _rwkv_memorised_result_from_values(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        completed_through_day=last_day,
        total=total,
        note_id_by_card=note_id_by_card,
        start_day_by_card=start_day_by_card,
        values_by_card=values_by_card,
        complete=True,
    )
    with job.lock:
        job.phase = "complete"
        job.current = total
        job.completed_through_day = last_day
        job.result = result
        job.checkpoint = None
    timings.log(phase="complete", current=total, total=total, force=True)


def _initial_rwkv_memorised_computation_state(
    job: RwkvMemorisedHistoryJob,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    reviews: Sequence[RwkvReviewInput],
    review_ids: Sequence[int],
    runtime: object,
) -> tuple[
    int,
    dict[int, RwkvReviewInput],
    dict[int, int],
    dict[int, array[int]],
    list[float],
    list[float],
    list[int],
    int,
    int,
    bool,
]:
    resume = job.checkpoint
    if resume is not None and resume.complete:
        resume = _rwkv_memorised_completed_prefix_checkpoint(
            resume,
            identity=identity,
            first_day=first_day,
            last_day=last_day,
            total=total,
            reviews=reviews,
            review_ids=review_ids,
        )
    resumed = _restore_rwkv_memorised_checkpoint(
        resume,
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        reviews=reviews,
        runtime=runtime,
    )
    if resumed is None:
        if job.checkpoint is not None:
            logger.warning("ignored stale or invalid RWKV Memorised checkpoint")
            with job.lock:
                job.checkpoint = None
        return 0, {}, {}, {}, [], [], [], 0, first_day, False

    (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
    ) = resumed
    assert resume is not None
    completed_day = resume.completed_through_day
    assert completed_day is not None
    retrievability, note_retrievability, card_count = _rwkv_memorised_aggregate_series(
        resume, job.display_card_ids
    )
    current = sum(len(values) for values in values_by_card.values())
    logger.debug(
        "resumed RWKV Memorised history: completed_day=%s current=%s total=%s",
        completed_day,
        current,
        total,
    )
    return (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
        retrievability,
        note_retrievability,
        card_count,
        current,
        completed_day + 1,
        True,
    )


def _rwkv_memorised_completed_prefix_checkpoint(
    completed: RwkvMemorisedHistoryResult,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    reviews: Sequence[RwkvReviewInput],
    review_ids: Sequence[int],
) -> RwkvMemorisedHistoryResult | None:
    """Reuse the unaffected day prefix of a completed Memorised cache."""

    if (
        not completed.complete
        or completed.completed_through_day != completed.last_day
        or completed.first_day != first_day
        or completed.last_day > last_day
        or len(reviews) != len(review_ids)
    ):
        return None

    try:
        cached_identity = json.loads(completed.identity)
        current_identity = json.loads(identity)
    except (TypeError, ValueError):
        return None
    if not isinstance(cached_identity, dict) or not isinstance(current_identity, dict):
        return None

    cached_last_review_id = cached_identity.pop("lastReviewId", None)
    cached_review_count = cached_identity.pop("reviewCount", None)
    cached_history_hash = cached_identity.pop("historyHash", None)
    cached_day = cached_identity.pop("dayOffset", None)
    current_last_review_id = current_identity.pop("lastReviewId", None)
    current_review_count = current_identity.pop("reviewCount", None)
    current_history_hash = current_identity.pop("historyHash", None)
    current_day = current_identity.pop("dayOffset", None)
    if (
        cached_identity != current_identity
        or not isinstance(cached_last_review_id, int)
        or not isinstance(cached_review_count, int)
        or not _rwkv_history_hash_is_valid(cached_history_hash)
        or not isinstance(cached_day, int)
        or not isinstance(current_last_review_id, int)
        or not isinstance(current_review_count, int)
        or not _rwkv_history_hash_is_valid(current_history_hash)
        or not isinstance(current_day, int)
        or cached_day != completed.last_day
        or current_day != last_day
        or cached_day > current_day
        or cached_last_review_id > current_last_review_id
        or cached_review_count > current_review_count
    ):
        return None

    unchanged_prefix_count = 0
    prefix_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    full_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    for review_id, review in zip(review_ids, reviews, strict=True):
        full_hash = _rwkv_history_hash_after_review(full_hash, review_id, review)
        if review_id <= cached_last_review_id:
            unchanged_prefix_count += 1
            prefix_hash = _rwkv_history_hash_after_review(
                prefix_hash,
                review_id,
                review,
            )
    if (
        unchanged_prefix_count != cached_review_count
        or prefix_hash != cached_history_hash
        or full_hash != current_history_hash
    ):
        return None

    new_review_days = [
        review.day_offset
        for review_id, review in zip(review_ids, reviews, strict=True)
        if review_id > cached_last_review_id and isinstance(review.day_offset, int)
    ]
    if current_last_review_id > cached_last_review_id and not new_review_days:
        return None

    affected_day = min(new_review_days) if new_review_days else completed.last_day + 1
    reusable_through_day = min(completed.last_day, affected_day - 1)
    if reusable_through_day < first_day or reusable_through_day >= last_day:
        return None

    cards: list[RwkvMemorisedCardSeries] = []
    for card in completed.cards:
        if card.start_day > reusable_through_day:
            continue
        value_count = reusable_through_day - card.start_day + 1
        byte_count = value_count * 2
        if len(card.values) < byte_count or len(card.values) % 2:
            return None
        cards.append(replace(card, values=card.values[:byte_count]))

    logger.debug(
        "reusing completed RWKV Memorised cache prefix: cached_day=%s "
        "affected_day=%s reusable_through_day=%s cached_reviews=%s "
        "current_reviews=%s",
        completed.last_day,
        affected_day,
        reusable_through_day,
        cached_review_count,
        current_review_count,
    )
    return RwkvMemorisedHistoryResult(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        cards=tuple(cards),
        completed_through_day=reusable_through_day,
        total=total,
        complete=False,
    )


def _restore_rwkv_memorised_checkpoint(
    checkpoint: RwkvMemorisedHistoryResult | None,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    reviews: Sequence[RwkvReviewInput],
    runtime: object,
) -> (
    tuple[
        int,
        dict[int, RwkvReviewInput],
        dict[int, int],
        dict[int, array[int]],
    ]
    | None
):
    if (
        checkpoint is None
        or checkpoint.complete
        or checkpoint.identity != identity
        or checkpoint.first_day != first_day
        or checkpoint.last_day != last_day
        or checkpoint.completed_through_day is None
        or not first_day <= checkpoint.completed_through_day < last_day
    ):
        return None

    completed_day = checkpoint.completed_through_day
    review_index = 0
    active_inputs: dict[int, RwkvReviewInput] = {}
    start_day_by_card: dict[int, int] = {}
    while (
        review_index < len(reviews)
        and reviews[review_index].day_offset is not None
        and reviews[review_index].day_offset <= completed_day
    ):
        review = reviews[review_index]
        card_id = review.identity.card_id
        active_inputs[card_id] = review
        assert review.day_offset is not None
        start_day_by_card.setdefault(card_id, review.day_offset)
        review_index += 1

    checkpoint_cards = {card.card_id: card for card in checkpoint.cards}
    values_by_card = {
        card_id: _u16_array_from_little_endian_bytes(card.values)
        for card_id, card in checkpoint_cards.items()
    }
    if set(values_by_card) != set(active_inputs):
        return None
    for card_id, values in values_by_card.items():
        expected_start = start_day_by_card[card_id]
        card = checkpoint_cards[card_id]
        if (
            card.start_day != expected_start
            or len(values) != completed_day - expected_start + 1
        ):
            return None

    warm_up = getattr(runtime, "warm_up_reviews_in_place", None)
    if not callable(warm_up):
        return None
    warm_up(reviews[:review_index])
    return (
        review_index,
        active_inputs,
        start_day_by_card,
        values_by_card,
    )


def _finish_cancelled_rwkv_memorised_job(
    job: RwkvMemorisedHistoryJob,
    *,
    identity: str,
    first_day: int,
    last_day: int,
    total: int,
    note_id_by_card: dict[int, int | None],
    start_day_by_card: dict[int, int],
    values_by_card: dict[int, array[int]],
) -> None:
    completed_day = job.completed_through_day
    checkpoint = (
        _rwkv_memorised_result_from_values(
            identity=identity,
            first_day=first_day,
            last_day=last_day,
            completed_through_day=completed_day,
            total=total,
            note_id_by_card=note_id_by_card,
            start_day_by_card=start_day_by_card,
            values_by_card=values_by_card,
            complete=False,
        )
        if completed_day is not None
        else None
    )
    with job.lock:
        job.phase = "cancelled"
        job.checkpoint = checkpoint
        job.result = checkpoint


def _rwkv_memorised_result_from_values(
    *,
    identity: str,
    first_day: int,
    last_day: int,
    completed_through_day: int,
    total: int,
    note_id_by_card: dict[int, int | None],
    start_day_by_card: dict[int, int],
    values_by_card: dict[int, array[int]],
    complete: bool,
) -> RwkvMemorisedHistoryResult:
    return RwkvMemorisedHistoryResult(
        identity=identity,
        first_day=first_day,
        last_day=last_day,
        cards=tuple(
            RwkvMemorisedCardSeries(
                card_id=card_id,
                note_id=note_id_by_card.get(card_id),
                start_day=start_day_by_card[card_id],
                values=_little_endian_u16_bytes(values),
            )
            for card_id, values in sorted(values_by_card.items())
        ),
        completed_through_day=completed_through_day,
        total=total,
        complete=complete,
    )


def _rwkv_memorised_aggregate_series(
    result: RwkvMemorisedHistoryResult,
    display_card_ids: frozenset[int],
) -> tuple[list[float], list[float], list[int]]:
    completed_day = result.completed_through_day
    if completed_day is None:
        return [], [], []
    length = max(0, completed_day - result.first_day + 1)
    retrievability = [0.0] * length
    note_retrievability = [0.0] * length
    card_count = [0] * length
    note_counts: dict[int, int] = {}
    for card in result.cards:
        if card.card_id in display_card_ids and card.note_id is not None:
            note_counts[card.note_id] = note_counts.get(card.note_id, 0) + 1
    for card in result.cards:
        if card.card_id not in display_card_ids:
            continue
        values = _u16_array_from_little_endian_bytes(card.values)
        offset = card.start_day - result.first_day
        note_count = note_counts.get(card.note_id, 0) if card.note_id is not None else 0
        for index, encoded in enumerate(values):
            day_index = offset + index
            if not 0 <= day_index < length:
                continue
            prediction = encoded / 65_535
            retrievability[day_index] += prediction
            card_count[day_index] += 1
            if note_count:
                note_retrievability[day_index] += prediction / note_count
    return retrievability, note_retrievability, card_count


def _u16_array_from_little_endian_bytes(raw: bytes) -> array[int]:
    if len(raw) % 2:
        raise ValueError("invalid RWKV Memorised UInt16 series")
    values = array("H")
    values.frombytes(raw)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _f32_array_from_little_endian_bytes(raw: bytes) -> array[float]:
    if len(raw) % 4:
        raise ValueError("invalid packed RWKV f32 predictions")
    values = array("f")
    values.frombytes(raw)
    if values.itemsize != 4:
        raise ValueError("unsupported native float size")
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _little_endian_u16_bytes(values: array[int]) -> bytes:
    if sys.byteorder == "little":
        return values.tobytes()
    copied = array("H", values)
    copied.byteswap()
    return copied.tobytes()


def start_rwkv_workload_bytes(data: bytes) -> bytes:
    global _rwkv_workload_job

    cancel_rwkv_workload()
    _require_rwkv_workload_curve()
    job = RwkvWorkloadJob(cancel_event=threading.Event())
    with _rwkv_workload_job_lock:
        _rwkv_workload_job = job
    _set_rwkv_workload_progress(0, 0)

    def run() -> None:
        try:
            job.result = simulate_rwkv_workload_bytes(
                bytes(data),
                cancel_event=job.cancel_event,
            )
        except Exception as exc:
            job.error = str(exc)
        finally:
            job.done = True

    threading.Thread(
        target=run,
        name="rwkv-workload-simulation",
        daemon=True,
    ).start()
    return b""


def rwkv_workload_result_bytes() -> bytes | None:
    with _rwkv_workload_job_lock:
        job = _rwkv_workload_job
    if job is None:
        raise ValueError("RWKV workload simulation has not been started")
    if not job.done:
        return None
    if job.error is not None:
        raise ValueError(job.error)
    return job.result or b""


def cancel_rwkv_workload() -> None:
    with _rwkv_workload_job_lock:
        job = _rwkv_workload_job
    if job is not None and not job.done:
        job.cancel_event.set()


def rwkv_workload_progress_bytes() -> bytes:
    with _rwkv_workload_progress_lock:
        progress = _rwkv_workload_progress
    return collection_pb2.ComputeRetentionProgress(
        current=max(0, int(progress.current)),
        total=max(0, int(progress.total)),
    ).SerializeToString()


def _set_rwkv_workload_progress(current: int, total: int) -> None:
    global _rwkv_workload_progress
    with _rwkv_workload_progress_lock:
        _rwkv_workload_progress = RwkvWorkloadProgress(
            current=max(0, int(current)),
            total=max(0, int(total)),
        )


def _check_rwkv_workload_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("RWKV workload simulation interrupted")


def _rwkv_workload_progress_total(min_dr: int, max_dr: int) -> int:
    return _rwkv_workload_progress_total_for_step(min_dr, max_dr, 1)


def _rwkv_workload_progress_total_for_step(
    min_dr: int,
    max_dr: int,
    target_dr_step: int,
) -> int:
    target_drs = _rwkv_workload_target_drs(min_dr, max_dr, target_dr_step)
    return len(target_drs) + 1 if target_drs else 0


def _rwkv_workload_target_drs(
    min_dr: int,
    max_dr: int,
    target_dr_step: int,
) -> list[int]:
    if min_dr > max_dr:
        return []
    step = max(1, int(target_dr_step))
    values = list(range(min_dr, max_dr + 1, step))
    if values[-1] != max_dr:
        values.append(max_dr)
    return values


def _rwkv_workload_target_dr_step(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
) -> int:
    return max(1, int(request.rwkv_workload_target_step or 1))


def _rwkv_workload_state_update_interval(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
) -> int:
    return max(1, int(request.rwkv_workload_state_update_interval or 1))


def _rwkv_sampled_review_limit(review_limit: int, input_scale: float) -> int:
    if review_limit <= 0:
        return 0
    if input_scale <= 1.0:
        return review_limit
    return max(1, int(round(review_limit / input_scale)))


def _rwkv_workload_review_count_cap(
    review_limit: int,
    additional_new_limit: int,
    days_to_simulate: int,
) -> int:
    return min(
        2**32 - 1,
        (max(0, int(review_limit)) + max(0, int(additional_new_limit)))
        * max(0, int(days_to_simulate)),
    )


def _sample_rwkv_simulation_inputs(
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    sample_limit: int,
) -> list[tuple[int, RwkvReviewInput, int]]:
    if sample_limit <= 0 or len(inputs) <= sample_limit:
        return list(inputs)

    sorted_inputs = sorted(inputs, key=lambda item: item[0])
    total = len(sorted_inputs)
    if sample_limit == 1:
        return [sorted_inputs[total // 2]]
    return [
        sorted_inputs[round(index * (total - 1) / (sample_limit - 1))]
        for index in range(sample_limit)
    ]


def _rwkv_comparison_background(
    reviewer: object,
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
) -> list[tuple[RwkvReviewInput, int, int, int, int]]:
    """Repeat the last 365 complete days, excluding simulated cards.

    The replay begins from the resident state, so the first elapsed time for
    each background card is measured from its latest real answer, not from the
    old answer that preceded the pattern being replayed.
    """
    timing = _timing_today(reviewer)
    today = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(today, int) or not isinstance(next_day_at, int):
        raise ValueError("Unable to determine the comparison's starting day")
    history = _historical_rwkv_review_inputs(reviewer)
    sampled = {card_id for card_id, _, _ in inputs}
    latest: dict[int, tuple[int, int, RwkvReviewIdentity]] = {}
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        if review.day_offset is not None:
            latest[review.identity.card_id] = (
                review.day_offset - today,
                review_id // 1000,
                review.identity,
            )
    start = today - 365
    day_start_seconds = next_day_at - 86_400
    background: list[tuple[RwkvReviewInput, int, int, int, int]] = []
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        day = review.day_offset
        if (
            review.identity.card_id in sampled
            or day is None
            or day < start
            or day >= today
        ):
            continue
        last_day, last_seconds, identity = latest[review.identity.card_id]
        background.append(
            (
                replace(review, identity=identity, day_offset=today),
                day - start,
                (review_id // 1000 - day_start_seconds) % 86_400,
                last_day,
                last_seconds - day_start_seconds,
            )
        )
    return background


def compare_rwkv_and_fsrs_workload(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
    mw: object | None = None,
    cancel_event: threading.Event | None = None,
) -> scheduler_pb2.RwkvComparisonResponse:
    """Compare both schedulers against the same simulated learner and cards."""
    if mw is None:
        import aqt

        mw = aqt.mw
    reviewer = SimpleNamespace(mw=mw)
    if not configure_reviewer_backend_from_environment() or _reviewer_backend is None:
        raise ValueError("RWKV backend is not available")
    _require_rwkv_workload_curve()
    if not _reviewer_backend_warmed_up(reviewer) and not load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    backend = _reviewer_backend
    compare = getattr(backend, "compare_workloads", None)
    restore = getattr(backend, "restore_cache_snapshot", None)
    supports = getattr(backend, "supports_resident_workload_simulation", None)
    if (
        not callable(compare)
        or not callable(restore)
        or not callable(supports)
        or not supports()
    ):
        raise ValueError("RWKV backend does not support shared-learner comparisons")

    input_build = _rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=request.search,
        include_suspended_review=False,
        include_new_cards=request.new_limit > 0,
        include_comparison_data=True,
    )
    if input_build is None:
        raise ValueError("Unable to load comparison inputs for the requested search")
    all_inputs = _rwkv_simulation_inputs(input_build)
    inputs = _sample_rwkv_simulation_inputs(
        all_inputs, max(0, int(request.rwkv_workload_sample_limit))
    )
    response = scheduler_pb2.RwkvComparisonResponse(
        total_cards=len(all_inputs), sampled_cards=len(inputs)
    )
    comparisons = [(request, response)]
    if request.rwkv_comparison.compare_both_learners:
        other_request = scheduler_pb2.SimulateFsrsReviewRequest()
        other_request.CopyFrom(request)
        other_request.rwkv_comparison.learner = (
            scheduler_pb2.RwkvComparisonOptions.FSRS
            if request.rwkv_comparison.learner
            == scheduler_pb2.RwkvComparisonOptions.RWKV
            else scheduler_pb2.RwkvComparisonOptions.RWKV
        )
        other_request.rwkv_comparison.compare_both_learners = False
        other_response = response.other_learner
        other_response.total_cards = len(all_inputs)
        other_response.sampled_cards = len(inputs)
        comparisons.append((other_request, other_response))
    if not inputs:
        for _, result in comparisons:
            result.fsrs.SetInParent()
            result.rwkv.SetInParent()
            result.fsrs_scored_by_fsrs.SetInParent()
            result.rwkv_scored_by_fsrs.SetInParent()
            result.fsrs_scored_by_rwkv.SetInParent()
            result.rwkv_scored_by_rwkv.SetInParent()
        return response
    input_scale = len(all_inputs) / len(inputs)
    review_model = _rwkv_simulator_review_model(reviewer)
    repetitions = max(1, int(request.rwkv_comparison.repetitions))
    if repetitions > 100:
        raise ValueError("Comparison repetitions must be between 1 and 100")
    target_count = len(
        _rwkv_workload_target_drs(
            _RWKV_WORKLOAD_MIN_DR,
            _RWKV_WORKLOAD_MAX_DR,
            _rwkv_workload_target_dr_step(request),
        )
    )
    progress_per_learner = 1 + target_count * repetitions * 2
    progress_total = progress_per_learner * len(comparisons)
    _set_rwkv_workload_progress(0, progress_total)
    try:
        _check_rwkv_workload_cancel(cancel_event)
        with _temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=_no_rwkv_cache_snapshot,
            restore_cache_snapshot=restore,
            restore_required=lambda: False,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, _ = temporary

            operation.require_current()
            background = _rwkv_comparison_background(reviewer, inputs)
            operation.require_current()
            for index, (learner_request, result) in enumerate(comparisons):

                def report_progress(current: int, _total: int) -> None:
                    _check_rwkv_workload_cancel(cancel_event)
                    operation.require_current()
                    _set_rwkv_workload_progress(
                        index * progress_per_learner + current, progress_total
                    )

                fsrs_by_fsrs, rwkv_by_fsrs, fsrs_by_rwkv, rwkv_by_rwkv, estimated = (
                    compare(
                        inputs=inputs,
                        background=background,
                        request=learner_request,
                        input_scale=input_scale,
                        review_model=review_model,
                        progress=report_progress,
                    )
                )
                operation.require_current()
                _check_rwkv_workload_cancel(cancel_event)
                for target, output in (
                    (result.fsrs_scored_by_fsrs, fsrs_by_fsrs),
                    (result.rwkv_scored_by_fsrs, rwkv_by_fsrs),
                    (result.fsrs_scored_by_rwkv, fsrs_by_rwkv),
                    (result.rwkv_scored_by_rwkv, rwkv_by_rwkv),
                ):
                    _apply_rwkv_workload_output(target, output)
                if (
                    learner_request.rwkv_comparison.learner
                    == scheduler_pb2.RwkvComparisonOptions.RWKV
                ):
                    result.fsrs.CopyFrom(result.fsrs_scored_by_rwkv)
                    result.rwkv.CopyFrom(result.rwkv_scored_by_rwkv)
                else:
                    result.fsrs.CopyFrom(result.fsrs_scored_by_fsrs)
                    result.rwkv.CopyFrom(result.rwkv_scored_by_fsrs)
                result.estimated_fsrs_states = estimated
                result.background_reviews = len(background)
    except _ReviewerBackendWarmupInvalidated as exc:
        raise InterruptedError("RWKV comparison invalidated by state change") from exc
    finally:
        if cancel_event is None or not cancel_event.is_set():
            _set_rwkv_workload_progress(progress_total, progress_total)
    return response


def simulate_rwkv_workload(
    request: scheduler_pb2.SimulateFsrsReviewRequest,
    mw: object | None = None,
    cancel_event: threading.Event | None = None,
) -> scheduler_pb2.SimulateFsrsWorkloadResponse:
    """Simulate a fixed-DR workload using the current desktop RWKV state cache."""

    if mw is None:
        import aqt

        mw = aqt.mw

    reviewer = SimpleNamespace(mw=mw)
    if not configure_reviewer_backend_from_environment() or _reviewer_backend is None:
        raise ValueError("RWKV backend is not available")
    _require_rwkv_workload_curve()
    if not _reviewer_backend_warmed_up(reviewer) and not load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    if not _reviewer_backend_accepts_review_inputs():
        raise ValueError("RWKV backend does not support workload simulation")

    input_build = _rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=request.search,
        include_suspended_review=False,
        include_new_cards=request.new_limit > 0,
        batch_size_override=None,
    )
    if input_build is None:
        raise ValueError("Unable to load RWKV review inputs for the requested search")

    all_simulation_inputs = _rwkv_simulation_inputs(input_build)
    sample_limit = max(0, int(request.rwkv_workload_sample_limit or 0))
    simulation_inputs = _sample_rwkv_simulation_inputs(
        all_simulation_inputs,
        sample_limit,
    )
    input_scale = (
        len(all_simulation_inputs) / len(simulation_inputs)
        if simulation_inputs
        else 1.0
    )
    response = scheduler_pb2.SimulateFsrsWorkloadResponse()
    response.reviewless_end_memorized = 0.0
    response.reviewless_end_weighted_memorized = 0.0
    _set_rwkv_workload_progress(0, 0)
    if not simulation_inputs:
        return response

    backend = _reviewer_backend
    cache_snapshot = getattr(backend, "cache_snapshot", None)
    restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
    if not callable(cache_snapshot) or not callable(restore_cache_snapshot):
        raise ValueError("RWKV backend does not support simulator snapshots")
    supports_resident_simulation = getattr(
        backend,
        "supports_resident_workload_simulation",
        None,
    )
    if callable(supports_resident_simulation) and supports_resident_simulation():
        # The embedded runtime simulates from its resident state without
        # changing it, so the operation needs no serialized copy of that state.
        cache_snapshot = _no_rwkv_cache_snapshot

    review_model = _rwkv_simulator_review_model(reviewer)
    _apply_rwkv_review_time_model(response, review_model)
    days_to_simulate = max(0, int(request.days_to_simulate))
    review_limit = max(0, int(request.review_limit))
    new_limit = max(0, int(request.new_limit))
    sampled_review_limit = _rwkv_sampled_review_limit(review_limit, input_scale)
    sampled_new_limit = _rwkv_sampled_review_limit(new_limit, input_scale)
    scheduling = _RwkvWorkloadScheduling(
        review_limit=sampled_review_limit,
        new_limit=sampled_new_limit,
        new_cards_ignore_review_limit=request.new_cards_ignore_review_limit,
        max_interval=max(1, int(request.max_interval)),
        review_order=int(request.review_order),
        suspend_after_lapses=request.suspend_after_lapse_count,
    )
    review_count_cap = _rwkv_workload_review_count_cap(
        review_limit,
        new_limit if request.new_cards_ignore_review_limit else 0,
        days_to_simulate,
    )
    target_dr_step = _rwkv_workload_target_dr_step(request)
    state_update_interval = _rwkv_workload_state_update_interval(request)
    progress_total = _rwkv_workload_progress_total_for_step(
        _RWKV_WORKLOAD_MIN_DR,
        _RWKV_WORKLOAD_MAX_DR,
        target_dr_step,
    )
    _set_rwkv_workload_progress(0, progress_total)
    restore_required = False

    try:
        _check_rwkv_workload_cancel(cancel_event)
        with _temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot,
            restore_required=lambda: restore_required,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, original_snapshot = temporary

            def report_progress(current: int, total: int) -> None:
                _check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                _set_rwkv_workload_progress(current, total)

            operation.require_current()
            start = time.monotonic()
            fast_output = _simulate_rwkv_workload_with_embedded_runtime(
                backend=backend,
                simulation_inputs=simulation_inputs,
                snapshot=original_snapshot,
                days_to_simulate=days_to_simulate,
                scheduling=scheduling,
                target_dr_step=target_dr_step,
                state_update_interval=state_update_interval,
                review_model=review_model,
                progress=report_progress,
            )
            operation.require_current()
            if fast_output is not None:
                _check_rwkv_workload_cancel(cancel_event)
                _apply_rwkv_workload_output(response, fast_output)
                _scale_rwkv_workload_response(
                    response,
                    input_scale,
                    review_count_cap=review_count_cap,
                )
                operation.require_current()
                logger.debug(
                    "RWKV workload simulation finished: search=%r inputs=%s days=%s "
                    "sampled_inputs=%s sample_limit=%s input_scale=%.3f dr_step=%s "
                    "review_limit=%s sampled_review_limit=%s "
                    "state_update_interval=%s path=embedded elapsed_ms=%.1f",
                    request.search,
                    len(all_simulation_inputs),
                    days_to_simulate,
                    len(simulation_inputs),
                    sample_limit,
                    input_scale,
                    target_dr_step,
                    review_limit,
                    sampled_review_limit,
                    state_update_interval,
                    (time.monotonic() - start) * 1000,
                )
                return response

            if original_snapshot is None:
                raise ValueError("RWKV resident workload simulation is unavailable")
            restore_required = True
            restore_cache_snapshot(original_snapshot)
            operation.require_current()
            _check_rwkv_workload_cancel(cancel_event)
            reviewless_memorized, reviewless_weighted = _rwkv_simulation_memorized(
                simulation_inputs,
                days_to_simulate,
            )
            operation.require_current()
            response.reviewless_end_memorized = reviewless_memorized
            response.reviewless_end_weighted_memorized = reviewless_weighted
            report_progress(1, progress_total)

            start = time.monotonic()
            for offset, dr in enumerate(
                _rwkv_workload_target_drs(
                    _RWKV_WORKLOAD_MIN_DR,
                    _RWKV_WORKLOAD_MAX_DR,
                    target_dr_step,
                ),
                start=2,
            ):
                _check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                target_retention = dr / 100.0
                restore_cache_snapshot(original_snapshot)
                operation.require_current()
                point = _simulate_rwkv_workload_for_target(
                    simulation_inputs,
                    target_retention=target_retention,
                    days_to_simulate=days_to_simulate,
                    scheduling=scheduling,
                    state_update_interval=state_update_interval,
                    review_model=review_model,
                )
                operation.require_current()
                response.memorized[dr] = point.memorized
                response.weighted_memorized[dr] = point.weighted_memorized
                response.cost[dr] = point.cost
                response.review_count[dr] = point.review_count
                report_progress(offset, progress_total)

            _check_rwkv_workload_cancel(cancel_event)
            operation.require_current()
            _scale_rwkv_workload_response(
                response,
                input_scale,
                review_count_cap=review_count_cap,
            )
            logger.debug(
                "RWKV workload simulation finished: search=%r inputs=%s days=%s "
                "sampled_inputs=%s sample_limit=%s input_scale=%.3f dr_step=%s "
                "review_limit=%s sampled_review_limit=%s state_update_interval=%s "
                "path=python elapsed_ms=%.1f",
                request.search,
                len(all_simulation_inputs),
                days_to_simulate,
                len(simulation_inputs),
                sample_limit,
                input_scale,
                target_dr_step,
                review_limit,
                sampled_review_limit,
                state_update_interval,
                (time.monotonic() - start) * 1000,
            )
    except _ReviewerBackendWarmupInvalidated as exc:
        raise InterruptedError(
            "RWKV workload simulation invalidated by state change"
        ) from exc
    finally:
        if cancel_event is None or not cancel_event.is_set():
            _set_rwkv_workload_progress(progress_total, progress_total)

    return response


def _rwkv_forecast_review_history(
    reviewer: object,
    *,
    deck_ids: set[int],
    recent_count: int,
    include_calibration: bool = False,
) -> _RwkvInstantForecastHistory:
    """Use Anki's canonical history API to capture real review timing."""

    from aqt.rwkv_history import history_fingerprint_request

    timing = _timing_today(reviewer)
    today = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(today, int) or not isinstance(next_day_at, int):
        raise ValueError("Unable to determine the forecast's scheduler day")
    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    build = getattr(backend, "rwkv_historical_review_inputs", None)
    if not callable(build):
        raise ValueError("RWKV review history is unavailable for the forecast")
    # Read before the history so that a later state change is never missed.
    state_key = (id(_reviewer_backend), id(col))
    with _reviewer_backend_state_lock:
        state_generation = _reviewer_backend_warmup_generations.get(state_key, 0)
    history_request = history_fingerprint_request(reviewer, frozenset())
    history = build(
        scheduler_pb2.RwkvHistoricalReviewInputsRequest(history=history_request)
    )

    def replay_source() -> _RwkvForecastReplaySource:
        return _RwkvForecastReplaySource(
            _rwkv_forecast_history_key(history_request, history),
            (id(col), str(getattr(col, "path", None))),
            state_key,
            state_generation,
            today - 365,
            history.reviews,
        )

    return forecast_history_from_reviews(
        history.reviews,
        deck_ids=deck_ids,
        recent_count=recent_count,
        today=today,
        next_day_at=next_day_at,
        replay_source=replay_source if include_calibration else None,
    )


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


def _rwkv_forecast_history_key(
    request: object, history: object
) -> tuple[object, ...] | None:
    """Identify the replayed history: selection, size, last review and a digest.

    The digest covers every field of every row (and so every field the replay
    reads), not only the review, card, ease and kind. None means unidentifiable.
    """
    try:
        reviews = getattr(history, "reviews")
        serialize = getattr(history, "SerializeToString", None)
        digest = hashlib.blake2b(digest_size=16)
        if callable(serialize):
            digest.update(serialize(deterministic=True))
        else:
            for row in reviews:
                digest.update(row.SerializeToString())
        request_digest = hashlib.blake2b(
            request.SerializeToString(deterministic=True),  # type: ignore[attr-defined]
            digest_size=16,
        ).hexdigest()
        return (
            len(reviews),
            max((int(row.review_id) for row in reviews), default=0),
            request_digest,
            digest.hexdigest(),
        )
    except Exception:
        logger.debug("unable to identify the forecast history", exc_info=True)
        return None


def _rwkv_forecast_runtime_identity(backend: object) -> tuple[object, ...] | None:
    """What decides a replayed prediction besides the history; None if unknown."""
    model = getattr(backend, "model_name", None)
    precision = getattr(backend, "state_precision", None)
    if not isinstance(model, str) or not isinstance(precision, str):
        return None
    return (
        id(backend),
        type(backend).__qualname__,
        model,
        getattr(backend, "instant_model_name", None),
        precision,
        os.environ.get("ANKI_RWKV_MODEL_PATH"),
    )


def _rwkv_forecast_replay_cache_key(
    backend: object, source: _RwkvForecastReplaySource
) -> tuple[object, ...] | None:
    runtime = _rwkv_forecast_runtime_identity(backend)
    if runtime is None or source.history_key is None:
        return None
    with _reviewer_backend_state_lock:
        # A state change since the history was read (template edit, sync,
        # history edit, profile switch, model change) bumps the generation.
        if (
            _reviewer_backend_warmup_generations.get(source.state_key, 0)
            != source.state_generation
        ):
            return None
    return (
        source.profile,
        source.state_key,
        source.state_generation,
        source.history_key,
        runtime,
    )


def _rwkv_forecast_replay_predictions(
    backend: object,
    replay: Callable[..., Sequence[tuple[int, float]]],
    source: _RwkvForecastReplaySource,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
) -> _RwkvForecastReplayPredictions:
    """Replay the whole history, keeping only the predictions calibration reads."""

    started = time.monotonic()
    key = _rwkv_forecast_replay_cache_key(backend, source)
    if key is not None:
        with _rwkv_forecast_replay_cache_lock:
            cached = _rwkv_forecast_replay_cache.get(key)
            # Targets are the last 365 days: a window not older than the cached
            # one is covered (the clock moving backwards is not).
            if cached is not None and cached.window_start <= source.window_start:
                _rwkv_forecast_replay_cache.move_to_end(key)
                logger.debug(
                    "RWKV Instant forecast replay cache hit: reviews=%s "
                    "kept=%s saved_ms=%.1f lookup_ms=%.1f",
                    len(source.rows),
                    len(cached.review_ids),
                    cached.elapsed_ms,
                    (time.monotonic() - started) * 1000,
                )
                return cached
    reviews = [review_input_from_row(row) for row in source.rows]
    predictions = replay(
        reviews=reviews,
        progress=lambda _current, _total: report_progress(0, paths),
    )
    del reviews
    review_ids = array("q")
    kept = array("d")
    for index, prediction in predictions:
        if 0 <= index < len(source.rows) and (
            int(source.rows[index].day_offset) >= source.window_start
        ):
            review_ids.append(int(source.rows[index].review_id))
            kept.append(float(prediction))
    result = _RwkvForecastReplayPredictions(
        source.window_start,
        review_ids,
        kept,
        (time.monotonic() - started) * 1000,
    )
    stored = False
    if key is not None:
        with _reviewer_backend_state_lock:
            # Skip the store if the state changed while the replay ran.
            current = (
                _reviewer_backend_warmup_generations.get(source.state_key, 0)
                == source.state_generation
            )
        if current:
            with _rwkv_forecast_replay_cache_lock:
                _rwkv_forecast_replay_cache[key] = result
                _rwkv_forecast_replay_cache.move_to_end(key)
                while (
                    len(_rwkv_forecast_replay_cache) > _RWKV_FORECAST_REPLAY_CACHE_SIZE
                ):
                    _rwkv_forecast_replay_cache.popitem(last=False)
            stored = True
    logger.debug(
        "RWKV Instant forecast replay cache miss: reviews=%s kept=%s stored=%s "
        "spent_ms=%.1f",
        len(source.rows),
        len(kept),
        stored,
        result.elapsed_ms,
    )
    return result


def _rwkv_forecast_calibration(
    backend: object,
    history: _RwkvInstantForecastHistory,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
    replayed: _RwkvForecastReplayPredictions | None = None,
) -> _RwkvForecastCalibration | None:
    replay = getattr(backend, "forecast_history_predictions", None)
    source = history.calibration_replay
    if source is None or not source.rows or not callable(replay):
        return None
    report_progress(0, paths)
    if replayed is None:
        replayed = _rwkv_forecast_replay_predictions(
            backend, replay, source, report_progress, paths
        )
    # Recomputed on every run: the targets depend on today.
    return _rwkv_forecast_history_calibration(
        history.calibration_targets,
        replayed.review_ids,
        enumerate(replayed.predictions),
    )


def _rwkv_forecast_prepare_review_time(
    backend: object,
    history: _RwkvInstantForecastHistory,
    report_progress: RwkvWorkloadProgressCallback,
    paths: int,
) -> tuple[_RwkvForecastReviewTimeModel | None, _RwkvForecastCalibration | None]:
    replayed = None
    replay = getattr(backend, "forecast_history_predictions", None)
    if history.calibration_replay is not None and callable(replay):
        report_progress(0, paths)
        replayed = _rwkv_forecast_replay_predictions(
            backend, replay, history.calibration_replay, report_progress, paths
        )
    model = _rwkv_forecast_review_time_model(history, replayed)
    logger.debug(
        "RWKV Instant forecast review-time model: samples=%s grades=%s",
        model.samples if model else 0,
        sum(grade is not None for grade in model.grades) if model else 0,
    )
    calibration = None
    if paths in _RWKV_FORECAST_STRATIFIED_PATHS:
        calibration_started = time.monotonic()
        calibration = _rwkv_forecast_calibration(
            backend, history, report_progress, paths, replayed
        )
        logger.debug(
            "RWKV Instant forecast answer calibration: days=%s "
            "observed_sigma=%s modeled_sigma=%s scale=%s elapsed_ms=%.1f",
            calibration.days if calibration else 0,
            calibration.observed_sigma if calibration else None,
            calibration.modeled_sigma if calibration else None,
            calibration.scale if calibration else None,
            (time.monotonic() - calibration_started) * 1000,
        )
    return model, calibration


def forecast_rwkv_workload(
    *,
    mw: object | None = None,
    search: str = "",
    days: int = 30,
    paths: int = 200,
    seed: int = 0,
    state_update_interval: int = 1,
    fast: bool = False,
    max_interval: int = 36500,
    progress: RwkvWorkloadProgressCallback | None = None,
    partial_progress: Callable[[dict[str, object], int, int, Sequence[float]], None]
    | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    """Forecast the daily workload of the cards matched by `search`.

    Add-on API (see docs/rwkv.MD, "Workload forecast"). Simulates `paths`
    seeded answer paths of `days` days from the current RWKV state, each
    preset at its own desired retention (Dynamic DR included), scheduler and
    per-deck limits, and returns plain data: per day, mean/p1/p5/p50/p95/p99
    of reviews due, reviews done, new cards, lapses and answer seconds.
    """

    if mw is None:
        import aqt

        mw = aqt.mw
    days = int(days)
    paths = int(paths)
    if not 1 <= days <= 365:
        raise ValueError("forecast days must be 1..365")
    if not 1 <= paths <= 2000:
        raise ValueError("forecast paths must be 1..2000")
    reviewer = SimpleNamespace(mw=mw)
    if not configure_reviewer_backend_from_environment() or _reviewer_backend is None:
        raise ValueError("RWKV backend is not available")
    if not _reviewer_backend_warmed_up(reviewer) and not load_rwkv_state_cache(mw):
        raise ValueError("RWKV state cache is not ready. Build it first.")
    backend = _reviewer_backend
    supports_resident = getattr(backend, "supports_resident_workload_simulation", None)
    forecast = getattr(backend, "forecast_workload", None)
    if (
        not callable(supports_resident)
        or not supports_resident()
        or not callable(forecast)
    ):
        raise ValueError("RWKV backend does not support workload forecasts")

    input_build = _rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=search,
        include_suspended_review=False,
        include_new_cards=True,
        batch_size_override=None,
        include_comparison_data=True,
        track_elapsed_since=True,
        # FSRS and SM-2 presets are forecast with their own schedulers.
        include_disabled_decks=True,
    )
    if input_build is None:
        raise ValueError("Unable to load RWKV review inputs for the requested search")
    input_build = _resolve_dynamic_desired_retentions_for_input_build(
        reviewer, input_build
    )
    col = _collection(reviewer)
    all_inputs = [
        review_input
        for batch in input_build.inputs_by_batch_size.values()
        for _, review_input in batch
        if review_input.card_type
        in (CARD_TYPE_NEW, CARD_TYPE_LRN, CARD_TYPE_REV, CARD_TYPE_RELEARNING)
        and not review_input.in_filtered_deck
    ]
    # Keep the existing Curve forecast unchanged. Instant includes cards in
    # learning because their next answer can affect the shared model state.
    all_cards, groups, new_cards_ignore_review_limit = _rwkv_forecast_cards_and_groups(
        col, all_inputs
    )
    scope = None
    if (
        all_cards
        and col is not None
        and _rwkv_collection_config_state(reviewer).instant_enabled
    ):
        scope = _rwkv_instant_forecast_scope(col, all_cards)
    instant_used = bool(
        scope and (scope.instant_decks or _rwkv_runtime_models().curve_model is None)
    )
    if instant_used:
        cards = all_cards
    else:
        cards, groups, new_cards_ignore_review_limit = _rwkv_forecast_cards_and_groups(
            col,
            [
                review_input
                for _, review_input, _ in _rwkv_simulation_inputs(input_build)
            ],
        )
    review_model = None if instant_used else _rwkv_simulator_review_model(reviewer)
    start = time.monotonic()
    output: object = (paths, [], [], 0)
    calibration: _RwkvForecastCalibration | None = None
    review_time_model: _RwkvForecastReviewTimeModel | None = None
    if cards:
        restore_cache_snapshot = getattr(backend, "restore_cache_snapshot", None)
        with _temporary_reviewer_backend_operation(
            reviewer,
            backend,
            cache_snapshot=_no_rwkv_cache_snapshot,
            restore_cache_snapshot=restore_cache_snapshot or _no_rwkv_cache_restore,
            restore_required=lambda: False,
        ) as temporary:
            if temporary is None:
                raise ValueError("RWKV backend state is busy")
            operation, _snapshot = temporary

            def report_progress(current: int, total: int) -> None:
                _check_rwkv_workload_cancel(cancel_event)
                operation.require_current()
                if progress is not None:
                    progress(current, total)

            try:
                if instant_used:
                    instant_forecast = getattr(
                        backend, "forecast_instant_workload", None
                    )
                    if not callable(instant_forecast):
                        raise ValueError(
                            "RWKV backend does not support Instant forecasts"
                        )
                    if col is None:
                        raise ValueError("Anki collection is unavailable")
                    if scope is None:
                        raise ValueError(
                            "Unable to determine the Instant forecast's study deck"
                        )
                    if scope.curve_decks:
                        raise ValueError(
                            "Instant forecasts do not yet support cards scheduled with RWKV-Curve"
                        )
                    timing = _timing_today(reviewer)
                    today = getattr(timing, "days_elapsed", None)
                    next_day_at = getattr(timing, "next_day_at", None)
                    if not isinstance(today, int) or not isinstance(next_day_at, int):
                        raise ValueError(
                            "Unable to determine the forecast's scheduler day"
                        )
                    min_intervening = int(
                        scope.study_config.rwkv_review_min_intervening_reviews
                    )
                    history = _rwkv_forecast_review_history(
                        reviewer,
                        deck_ids={card.group for card in cards},
                        recent_count=min_intervening,
                        include_calibration=True,
                    )
                    review_time_model, calibration = _rwkv_forecast_prepare_review_time(
                        backend, history, report_progress, paths
                    )
                    history = history._replace(
                        calibration_targets={}, calibration_replay=None
                    )
                    intervening: dict[int, int] = {}
                    for count, card_id in enumerate(history.recent_card_ids):
                        intervening.setdefault(card_id, count)
                    day_start = next_day_at - 86_400
                    now_millis = int(time.time() * 1000)
                    cards = _rwkv_instant_forecast_rebase_cards(
                        cards,
                        getattr(input_build, "elapsed_since_secs_by_card_id", {}),
                        now=now_millis // 1000,
                        today=today,
                        next_day_at=next_day_at,
                    )
                    short_term = bool(
                        _rwkv_forecast_col_config(
                            col, "fsrsShortTermWithStepsEnabled", True
                        )
                    )
                    root_config = getattr(col, "decks").config_dict_for_deck_id(
                        scope.study_deck_id
                    )
                    refresh_interval = _rwkv_review_refresh_interval(root_config)
                    precompute = _rwkv_review_precompute_next_card(root_config)
                    candidate_refresh = _rwkv_review_candidate_refresh_enabled(
                        root_config
                    )
                    order = int(scope.study_config.review_order)
                    if not precompute:
                        refresh_interval = 1
                        candidate_refresh = False
                    learn_ahead = _rwkv_forecast_col_config(col, "learnAheadSecs", 1200)
                    if not isinstance(learn_ahead, int):
                        learn_ahead = 1200
                    partial_metadata: dict[str, object] = {
                        "version": 1,
                        "days": days,
                        "paths": paths,
                        "seed": int(seed),
                        "cards": len(cards),
                        "model": "instant",
                    }
                    if paths in _RWKV_FORECAST_STRATIFIED_PATHS:
                        partial_metadata["scenario_kind"] = "stratified"
                        if calibration:
                            partial_metadata["scenario_history_days"] = calibration.days
                            partial_metadata["scenario_bias_sd"] = calibration.bias_sd
                        else:
                            partial_metadata["scenario_calibration"] = (
                                "insufficient_history"
                            )

                    def report_day(
                        path: int, day: int, values: Sequence[float]
                    ) -> None:
                        _check_rwkv_workload_cancel(cancel_event)
                        operation.require_current()
                        if partial_progress is not None:
                            partial_progress(partial_metadata, path, day, values)

                    output = instant_forecast(
                        cards=cards,
                        decks=scope.decks,
                        deck_configs=scope.deck_configs,
                        study_deck_id=scope.study_deck_id,
                        instant_decks=scope.instant_decks,
                        timing_patterns=[events for _, events in history.patterns],
                        timing_pattern_success_shares=[
                            history.success_shares_by_day[day]
                            for day, _ in history.patterns
                        ],
                        intervening_reviews=intervening,
                        latest_answers_today=history.latest_answers_today,
                        days=days,
                        paths=paths,
                        seed=int(seed) & 0xFFFFFFFF,
                        today=today,
                        new_cards_ignore_review_limit=new_cards_ignore_review_limit,
                        fsrs_enabled=bool(
                            _rwkv_forecast_col_config(col, "fsrs", False)
                        ),
                        fsrs_learning_queues_disabled=bool(
                            _rwkv_forecast_col_config(
                                col, "fsrsLearningQueuesDisabled", False
                            )
                        ),
                        fsrs_short_term_with_steps_enabled=short_term,
                        learn_ahead_secs=max(0, learn_ahead),
                        day_start_secs=day_start,
                        now_millis=max(
                            0, min(86_399_999, now_millis - day_start * 1000)
                        ),
                        same_day_allowed=short_term,
                        min_intervening_reviews=min_intervening,
                        min_elapsed_secs=int(
                            scope.study_config.rwkv_review_min_elapsed_secs
                        ),
                        refresh_interval=refresh_interval,
                        candidate_refresh_enabled=candidate_refresh,
                        candidate_refresh_limit=_rwkv_review_batch_size(root_config),
                        precompute_next_card=precompute,
                        review_order=order,
                        review_model=history.review_model,
                        progress=report_progress,
                        **(
                            {
                                "review_time_model": (
                                    review_time_model.reference_seconds,
                                    review_time_model.grades,
                                )
                            }
                            if review_time_model
                            else {}
                        ),
                        **(
                            {
                                "stratified_answers": True,
                                "stratified_scale": calibration.scale
                                if calibration
                                else 1.0,
                                "stratified_bias_sd": calibration.bias_sd
                                if calibration
                                else 0.0,
                                "stratified_review_variance": (
                                    calibration.review_variance if calibration else 0.0
                                ),
                            }
                            if paths in _RWKV_FORECAST_STRATIFIED_PATHS
                            else {}
                        ),
                        **({"day_progress": report_day} if partial_progress else {}),
                    )
                else:
                    output = forecast(
                        cards=cards,
                        groups=groups,
                        days=days,
                        paths=paths,
                        seed=int(seed) & 0xFFFFFFFF,
                        default_review_limit=9999,
                        default_new_limit=0,
                        new_cards_ignore_review_limit=new_cards_ignore_review_limit,
                        max_interval=max_interval,
                        review_order=0,
                        suspend_after_lapses=None,
                        state_update_interval=state_update_interval,
                        single_step_answers=bool(fast),
                        review_model=review_model,
                        progress=report_progress,
                    )
                operation.require_current()
            except _ReviewerBackendWarmupInvalidated as exc:
                raise InterruptedError(
                    "RWKV workload forecast invalidated by state change"
                ) from exc
    result = _rwkv_forecast_result(output, cards, days=days, seed=seed)
    if instant_used:
        result["review_time_model"] = (
            "r_and_grade" if review_time_model else "historical"
        )
        if review_time_model:
            result["review_time_samples"] = review_time_model.samples
    if instant_used and paths in _RWKV_FORECAST_STRATIFIED_PATHS:
        result["scenario_kind"] = "stratified"
        if calibration:
            result["scenario_history_days"] = calibration.days
            result["scenario_bias_sd"] = calibration.bias_sd
        else:
            result["scenario_calibration"] = "insufficient_history"
    result["elapsed_ms"] = (time.monotonic() - start) * 1000
    result["state_update_interval"] = (
        1 if instant_used else max(1, int(state_update_interval))
    )
    result["fast"] = bool(fast) and not instant_used
    result["model"] = "instant" if instant_used else "curve"
    logger.debug(
        "RWKV workload forecast finished: search=%r cards=%s days=%s paths=%s "
        "elapsed_ms=%.1f",
        search,
        len(cards),
        days,
        paths,
        result["elapsed_ms"],
    )
    return result


def _no_rwkv_cache_restore(_snapshot: object) -> None:
    return None


def _rwkv_forecast_cards_and_groups(
    col: object | None,
    review_inputs: Sequence[RwkvReviewInput],
) -> tuple[list[RwkvForecastCardInput], list[tuple[int, int, int, int, int]], bool]:
    """Per card: scheduler, desired retention, due day and deck limit group."""

    decks = getattr(col, "decks", None)
    today = getattr(getattr(col, "sched", None), "today", None)
    fsrs_enabled = bool(_rwkv_forecast_col_config(col, "fsrs", False))
    ignore_review_limit = bool(
        _rwkv_forecast_col_config(col, "newCardsIgnoreReviewLimit", False)
    )
    config_by_deck: dict[int, dict[str, object]] = {}
    groups: dict[int, tuple[int, int, int, int, int]] = {}

    def deck_config(deck_id: int) -> dict[str, object]:
        if deck_id not in config_by_deck:
            config: object = {}
            getter = getattr(decks, "config_dict_for_deck_id", None)
            if callable(getter):
                try:
                    config = getter(deck_id)
                except Exception:
                    logger.debug("forecast: no deck config for deck %s", deck_id)
            config_by_deck[deck_id] = config if isinstance(config, dict) else {}
            groups[deck_id] = _rwkv_forecast_group(
                decks, deck_id, config_by_deck[deck_id], today
            )
        return config_by_deck[deck_id]

    cards = []
    for review_input in review_inputs:
        deck_id = int(review_input.identity.deck_id or 0)
        config = deck_config(deck_id)
        if _rwkv_review_config_active(config):
            scheduler = RWKV_FORECAST_SCHEDULER_RWKV
        elif fsrs_enabled:
            scheduler = RWKV_FORECAST_SCHEDULER_FSRS
        else:
            scheduler = RWKV_FORECAST_SCHEDULER_SM2
        retention: object = review_input.target_retentions[2]
        if not _rwkv_forecast_retention_valid(retention):
            retention = config.get("desiredRetention")
        if not _rwkv_forecast_retention_valid(retention):
            retention = 0.9
        cards.append(
            RwkvForecastCardInput(
                review_input=review_input,
                due_day=_rwkv_forecast_due_day(review_input),
                group=deck_id,
                desired_retention=float(cast(float, retention)),
                scheduler=scheduler,
            )
        )
    return cards, list(groups.values()), ignore_review_limit


def rwkv_workload_forecast_available(mw: object | None = None) -> bool:
    """Capability check for add-ons: True when this build and the current
    RWKV backend can run `forecast_rwkv_workload`."""

    del mw
    if not configure_reviewer_backend_from_environment() or _reviewer_backend is None:
        return False
    supports_resident = getattr(
        _reviewer_backend, "supports_resident_workload_simulation", None
    )
    runtime = getattr(_reviewer_backend, "_runtime", None)
    process = getattr(runtime, "_process", None)
    return (
        callable(supports_resident)
        and bool(supports_resident())
        and callable(getattr(_reviewer_backend, "forecast_workload", None))
        and callable(getattr(process, "forecast_workload_from_warm_up", None))
    )


@dataclass
class _RwkvWorkloadForecastJob:
    job_id: int
    cancel: threading.Event
    current: int = 0
    total: int = 0
    unit: str = "paths"
    done: bool = False
    error: str | None = None
    result: dict[str, object] | None = None
    partial: _RwkvForecastPartial | None = None


_rwkv_workload_forecast_jobs_lock = threading.Lock()
_rwkv_workload_forecast_jobs: dict[int, _RwkvWorkloadForecastJob] = {}
_rwkv_workload_forecast_next_job_id = 1


def start_rwkv_workload_forecast(
    mw: object | None = None, **kwargs: Any
) -> dict[str, object]:
    """Start `forecast_rwkv_workload(**kwargs)` on a background thread and
    return its first progress dict; poll `rwkv_workload_forecast_progress`.
    Starting a new forecast cancels the running one."""

    global _rwkv_workload_forecast_next_job_id
    if mw is None:
        import aqt

        mw = aqt.mw
    with _rwkv_workload_forecast_jobs_lock:
        for previous in _rwkv_workload_forecast_jobs.values():
            previous.cancel.set()
        _rwkv_workload_forecast_jobs.clear()
        job = _RwkvWorkloadForecastJob(
            job_id=_rwkv_workload_forecast_next_job_id,
            cancel=threading.Event(),
        )
        _rwkv_workload_forecast_next_job_id += 1
        _rwkv_workload_forecast_jobs[job.job_id] = job

    def report(current: int, total: int) -> None:
        with _rwkv_workload_forecast_jobs_lock:
            if job.unit == "paths":
                job.current, job.total = current, total

    def report_day(
        metadata: dict[str, object], path: int, day: int, values: Sequence[float]
    ) -> None:
        with _rwkv_workload_forecast_jobs_lock:
            if job.partial is None:
                job.partial = _RwkvForecastPartial(metadata=metadata)
            rows = job.partial.rows.setdefault(day, {})
            if path not in rows:
                job.partial.completed += 1
            rows[path] = tuple(values)
            job.current = job.partial.completed
            job.total = cast(int, metadata["paths"]) * cast(int, metadata["days"])
            job.unit = "days"

    def run() -> None:
        try:
            result = forecast_rwkv_workload(
                mw=mw,
                progress=report,
                partial_progress=report_day,
                cancel_event=job.cancel,
                **kwargs,
            )
            with _rwkv_workload_forecast_jobs_lock:
                job.result = result
        except Exception as exc:
            with _rwkv_workload_forecast_jobs_lock:
                job.error = (
                    "cancelled"
                    if job.cancel.is_set()
                    else str(exc) or type(exc).__name__
                )
        finally:
            with _rwkv_workload_forecast_jobs_lock:
                job.partial = None
                job.done = True

    threading.Thread(target=run, name="rwkv-workload-forecast", daemon=True).start()
    return rwkv_workload_forecast_progress(job.job_id)


def rwkv_workload_forecast_progress(job_id: int) -> dict[str, object]:
    """JSON-able job state; `result` is set once `phase` is "complete"."""

    with _rwkv_workload_forecast_jobs_lock:
        job = _rwkv_workload_forecast_jobs.get(int(job_id))
        if job is None:
            return {"job_id": job_id, "phase": "missing", "done": True, "error": None}
        phase = (
            "running"
            if not job.done
            else "failed"
            if job.error is not None
            else "complete"
        )
        partial = (
            _RwkvForecastPartial(
                metadata=dict(job.partial.metadata),
                rows={day: dict(rows) for day, rows in job.partial.rows.items()},
                completed=job.partial.completed,
            )
            if phase == "running" and job.partial is not None
            else None
        )
        current, total, unit, done, error, result = (
            job.current,
            job.total,
            job.unit,
            job.done,
            job.error,
            job.result,
        )
    return {
        "job_id": job.job_id,
        "phase": phase,
        "current": current,
        "total": total,
        "unit": unit,
        "done": done,
        "error": error,
        "result": result if phase == "complete" else None,
        "partial_result": _rwkv_partial_forecast_result(partial) if partial else None,
    }


def cancel_rwkv_workload_forecast(job_id: int) -> None:
    with _rwkv_workload_forecast_jobs_lock:
        job = _rwkv_workload_forecast_jobs.get(int(job_id))
    if job is not None:
        job.cancel.set()


_RWKV_RECALL_PROJECTION_DEFAULT_SEARCH = "is:review -is:learn -is:suspended -is:buried"
_RWKV_RECALL_PROJECTION_MAX_OFFSETS = 16
_RWKV_RECALL_PROJECTION_MAX_OFFSET_SECONDS = 0xFFFF_FFFF
_RWKV_RECALL_PROJECTION_CANCEL_POLL_SECS = 0.05
_rwkv_recall_projection_lock = threading.Lock()
_rwkv_recall_projection_in_flight: dict[
    tuple[object, ...], Future[dict[str, object]]
] = {}


def rwkv_recall_projection_available(mw: object | None = None) -> bool:
    """Capability check for add-ons: True when this build and the current
    RWKV backend can run `project_rwkv_recall`."""

    del mw
    return (
        configure_reviewer_backend_from_environment() and _reviewer_backend is not None
    )


def _rwkv_recall_projection_offsets(
    offsets_seconds: Sequence[int | None],
) -> tuple[int | None, ...]:
    offsets = tuple(offsets_seconds)
    if not 1 <= len(offsets) <= _RWKV_RECALL_PROJECTION_MAX_OFFSETS:
        raise ValueError(
            f"recall projection needs 1..{_RWKV_RECALL_PROJECTION_MAX_OFFSETS} offsets"
        )
    for offset in offsets:
        if offset is not None and (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or not 0 <= offset <= _RWKV_RECALL_PROJECTION_MAX_OFFSET_SECONDS
        ):
            raise ValueError(
                "recall projection offsets must be None or integer seconds "
                f"in 0..{_RWKV_RECALL_PROJECTION_MAX_OFFSET_SECONDS}"
            )
    return offsets


def _rwkv_recall_projection_rollovers(at: float, day_cutoff: int) -> int:
    """Day rollovers between now and `at`, `day_cutoff` being the next one."""

    if at < day_cutoff:
        return 0
    return 1 + int(max(0.0, at - day_cutoff) // 86_400)


def _rwkv_review_input_shifted(
    review_input: RwkvReviewInput,
    seconds: int,
    rollovers: int,
) -> RwkvReviewInput:
    """The same query `seconds` later, `rollovers` scheduler days ahead."""

    if not seconds:
        return review_input
    elapsed_seconds = review_input.current_elapsed_seconds
    elapsed_days = review_input.current_elapsed_days
    day_offset = review_input.day_offset
    # All attributes are constructor fields (see the current-elapsed refresh).
    return type(review_input)(
        **(
            vars(review_input)
            | {
                "current_elapsed_seconds": (
                    None
                    if elapsed_seconds is None
                    else min(elapsed_seconds + seconds, 0xFFFF_FFFF)
                ),
                "current_elapsed_days": (
                    None if elapsed_days is None else elapsed_days + rollovers
                ),
                "day_offset": None if day_offset is None else day_offset + rollovers,
            }
        )
    )


def _begin_rwkv_recall_projection(
    key: tuple[object, ...] | None,
) -> tuple[Future[dict[str, object]], bool]:
    future: Future[dict[str, object]] = Future()
    if key is None:
        return future, True
    with _rwkv_recall_projection_lock:
        existing = _rwkv_recall_projection_in_flight.get(key)
        if existing is not None:
            return existing, False
        _rwkv_recall_projection_in_flight[key] = future
        return future, True


def _finish_rwkv_recall_projection(
    key: tuple[object, ...] | None,
    future: Future[dict[str, object]],
) -> None:
    if key is None:
        return
    with _rwkv_recall_projection_lock:
        if _rwkv_recall_projection_in_flight.get(key) is future:
            del _rwkv_recall_projection_in_flight[key]


def _rwkv_recall_projection_result_copy(
    result: dict[str, object],
) -> dict[str, object]:
    """Give each coalesced caller its own mutable result."""

    copied = dict(result)
    if "offsets_seconds" in result:
        copied["offsets_seconds"] = list(cast(Sequence[int], result["offsets_seconds"]))
    if "cards" in result:
        copied["cards"] = [
            {**card, "recall": list(cast(Sequence[float | None], card["recall"]))}
            for card in cast(Sequence[dict[str, object]], result["cards"])
        ]
    return copied


@dataclass
class _RwkvRecallProjectionStats:
    chunks: int = 0
    waits: int = 0


def _project_rwkv_recall_with_state(
    reviewer: object,
    *,
    search: str,
    offsets: Sequence[int | None],
    day_cutoff: int,
    state_token: _ReviewerBackendPredictionStateToken,
    cancel_event: threading.Event | None,
    stats: _RwkvRecallProjectionStats,
) -> dict[str, object]:
    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    input_build = _rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=search,
        include_suspended_review=False,
    )
    if input_build is None:
        return {"status": "unavailable", "reason": "inputs_unavailable"}
    input_build = _resolve_dynamic_desired_retentions_for_input_build(
        reviewer, input_build
    )
    taken = time.time()
    resolved_offsets = [
        max(1, math.ceil(day_cutoff - taken)) if offset is None else offset
        for offset in offsets
    ]
    rows: dict[int, dict[str, object]] = {}
    recalls: dict[int, list[float | None]] = {}
    for card_id, review_input in _rwkv_review_input_build_inputs(input_build):
        recall: list[float | None] = [None] * len(resolved_offsets)
        recalls[card_id] = recall
        rows[card_id] = {
            "card_id": card_id,
            "deck_id": review_input.identity.deck_id,
            "target_retention": _rwkv_review_input_target_retention(review_input),
            "recall": recall,
        }

    for offset_index, seconds in enumerate(resolved_offsets):
        rollovers = _rwkv_recall_projection_rollovers(taken + seconds, day_cutoff)
        for batch_size, items in input_build.inputs_by_batch_size.items():
            for chunk_start in range(0, len(items), _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE):
                if cancelled():
                    return {"status": "cancelled"}
                chunk = [
                    (
                        card_id,
                        _rwkv_review_input_shifted(review_input, seconds, rollovers),
                    )
                    for card_id, review_input in items[
                        chunk_start : chunk_start + _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE
                    ]
                ]
                try:
                    try:
                        scores = _rwkv_review_scores_for_inputs(
                            chunk, batch_size=batch_size, state_token=state_token
                        )
                    except _ReviewerBackendPredictionBusy:
                        # Queue behind the reviewer instead of failing the run.
                        stats.waits += 1
                        scores = _rwkv_review_scores_for_inputs(
                            chunk,
                            batch_size=batch_size,
                            state_token=state_token,
                            wait_for_access=True,
                        )
                except _ReviewerBackendPredictionAborted:
                    return {"status": "stale", "reason": "state_changed"}
                if scores is None:
                    return {"status": "unavailable", "reason": "scores_unavailable"}
                if cancelled():
                    return {"status": "cancelled"}
                stats.chunks += 1
                for card_id, score in scores:
                    card_recall = recalls.get(card_id)
                    if card_recall is not None:
                        card_recall[offset_index] = float(score)

    if not _reviewer_backend_prediction_state_token_is_current(state_token):
        return {"status": "stale", "reason": "state_changed"}
    return {
        "status": "ready",
        "taken": taken,
        "offsets_seconds": resolved_offsets,
        "cards": [
            row
            for card_id, row in rows.items()
            if recalls[card_id][0] is not None and row["target_retention"] is not None
        ],
    }


def project_rwkv_recall(
    mw: object | None = None,
    *,
    search: str = _RWKV_RECALL_PROJECTION_DEFAULT_SEARCH,
    offsets_seconds: Sequence[int | None] = (0,),
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    """Project each matched card's RWKV recall at future times.

    Add-on API (see docs/rwkv.MD, "Recall Projection"). The recall is what the
    current model state predicts if the user stopped reviewing now; nothing is
    written and no warm-up is started. Blocking: call it from a background
    thread that does not hold the collection executor (a plain thread or
    `run_in_background(..., uses_collection=False)`). `offsets_seconds` are
    seconds after now; None is the next day rollover. Returns plain data with
    `status` "ready", "pending", "unavailable", "stale" or "cancelled".
    """

    if threading.current_thread() is threading.main_thread():
        raise RuntimeError("project_rwkv_recall blocks; call it off the main thread")
    offsets = _rwkv_recall_projection_offsets(offsets_seconds)
    if mw is None:
        import aqt

        mw = aqt.mw
    start = time.monotonic()
    reviewer = SimpleNamespace(mw=mw)

    def stopped(status: str, reason: str | None = None) -> dict[str, object]:
        logger.debug(
            "RWKV recall projection %s: reason=%s search=%r offsets=%s elapsed_ms=%.1f",
            status,
            reason,
            search[:120],
            list(offsets),
            (time.monotonic() - start) * 1000,
        )
        return (
            {"status": status}
            if reason is None
            else {"status": status, "reason": reason}
        )

    if not configure_reviewer_backend_from_environment() or _reviewer_backend is None:
        return stopped("unavailable", "backend_unavailable")
    day_cutoff = getattr(
        getattr(_collection(reviewer), "sched", None), "day_cutoff", None
    )
    if not isinstance(day_cutoff, int) or isinstance(day_cutoff, bool):
        return stopped("unavailable", "collection_unavailable")
    # Cache-only readiness: a cold state is reported, never replayed here.
    if not _prepare_reviewer_backend_for_review(reviewer):
        return stopped(
            "pending",
            "warmup_pending"
            if _reviewer_backend_warmup_pending(reviewer)
            else "state_cold",
        )
    state_token = _capture_reviewer_backend_prediction_state_token(reviewer)
    if state_token is None:
        return stopped("pending", "state_unavailable")
    state_key = _rwkv_stats_prepare_key(reviewer, search, state_token=state_token)
    key = (
        None
        if state_key is None
        else (
            "recall_projection",
            state_key,
            tuple(
                ("rollover", day_cutoff) if offset is None else offset
                for offset in offsets
            ),
        )
    )

    while True:
        if cancel_event is not None and cancel_event.is_set():
            return stopped("cancelled")
        future, owns = _begin_rwkv_recall_projection(key)
        if owns:
            break
        while True:
            try:
                shared = future.result(timeout=_RWKV_RECALL_PROJECTION_CANCEL_POLL_SECS)
                break
            except FutureTimeoutError:
                if cancel_event is not None and cancel_event.is_set():
                    return stopped("cancelled")
        if shared.get("status") == "cancelled":
            # Another caller cancelled the shared run; this one still wants it.
            continue
        logger.debug(
            "RWKV recall projection reused in-flight result: status=%s cards=%s "
            "offsets=%s search=%r elapsed_ms=%.1f",
            shared.get("status"),
            len(cast(Sequence[object], shared.get("cards", ()))),
            list(offsets),
            search[:120],
            (time.monotonic() - start) * 1000,
        )
        return _rwkv_recall_projection_result_copy(shared)

    stats = _RwkvRecallProjectionStats()
    try:
        result = _project_rwkv_recall_with_state(
            reviewer,
            search=search,
            offsets=offsets,
            day_cutoff=day_cutoff,
            state_token=state_token,
            cancel_event=cancel_event,
            stats=stats,
        )
        elapsed_ms = (time.monotonic() - start) * 1000
        if result["status"] == "ready":
            result["elapsed_ms"] = elapsed_ms
        future.set_result(result)
    except BaseException as exc:
        if not future.done():
            future.set_exception(exc)
        raise
    finally:
        _finish_rwkv_recall_projection(key, future)
    logger.debug(
        "RWKV recall projection finished: status=%s reason=%s cards=%s offsets=%s "
        "chunks=%s waits=%s coalesced=False search=%r elapsed_ms=%.1f",
        result["status"],
        result.get("reason"),
        len(cast(Sequence[object], result.get("cards", ()))),
        result.get("offsets_seconds", list(offsets)),
        stats.chunks,
        stats.waits,
        search[:120],
        elapsed_ms,
    )
    return _rwkv_recall_projection_result_copy(result) if key is not None else result


def _rwkv_simulation_inputs(
    input_build: RwkvReviewInputBatchBuild,
) -> list[tuple[int, RwkvReviewInput, int]]:
    inputs: list[tuple[int, RwkvReviewInput, int]] = []
    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        for card_id, review_input in inputs_by_card_id:
            if review_input.card_type not in (CARD_TYPE_NEW, CARD_TYPE_REV):
                continue
            if (
                review_input.card_type == CARD_TYPE_REV
                and review_input.current_elapsed_days is None
            ):
                continue
            inputs.append((card_id, review_input, batch_size))
    return inputs


def _no_rwkv_cache_snapshot() -> None:
    return None


def _simulate_rwkv_workload_with_embedded_runtime(
    *,
    backend: object,
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    snapshot: RwkvBackendCacheSnapshot | None,
    days_to_simulate: int,
    scheduling: _RwkvWorkloadScheduling,
    target_dr_step: int,
    state_update_interval: int,
    review_model: _RwkvSimulatorReviewModel,
    progress: RwkvWorkloadProgressCallback | None,
) -> object | None:
    simulate_workload = getattr(backend, "simulate_workload", None)
    if not callable(simulate_workload):
        return None
    return simulate_workload(
        inputs=simulation_inputs,
        snapshot=snapshot,
        min_dr=_RWKV_WORKLOAD_MIN_DR,
        max_dr=_RWKV_WORKLOAD_MAX_DR,
        target_dr_step=target_dr_step,
        days_to_simulate=days_to_simulate,
        scheduling=scheduling,
        state_update_interval=state_update_interval,
        review_model=review_model,
        progress=progress,
    )


def _simulate_rwkv_workload_for_target(
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    *,
    target_retention: float,
    days_to_simulate: int,
    scheduling: _RwkvWorkloadScheduling,
    state_update_interval: int,
    review_model: _RwkvSimulatorReviewModel,
) -> _RwkvSimulationPoint:
    predictions = _rwkv_simulation_predictions(
        [
            (
                card_id,
                _rwkv_simulation_query_input(review_input, target_retention, 0),
                batch_size,
            )
            for card_id, review_input, batch_size in simulation_inputs
        ]
    )
    cards = [
        _rwkv_simulation_card(
            review_input,
            prediction,
            target_retention=target_retention,
        )
        for (_, review_input, _), prediction in zip(
            simulation_inputs,
            predictions,
            strict=True,
        )
        if prediction is not None
    ]

    total_cost = 0.0
    review_count = 0
    for day in range(days_to_simulate):
        due_reviews = [
            card
            for card in cards
            if not card.is_new and not card.suspended and card.due_day <= day
        ]
        review_predictions = [
            _rwkv_simulation_prediction_for_card(
                card,
                target_retention=target_retention,
                day=day,
            )
            for card in due_reviews
        ]
        due_reviews = [
            card
            for card, _ in sorted(
                zip(due_reviews, review_predictions, strict=True),
                key=lambda item: _rwkv_simulation_review_sort_key(
                    item[0], item[1], scheduling.review_order, target_retention
                ),
            )
        ]
        due_reviews = (
            due_reviews[: scheduling.review_limit] if scheduling.review_limit else []
        )

        due_new = sorted(
            (
                card
                for card in cards
                if card.is_new and not card.suspended and card.due_day <= day
            ),
            key=lambda card: card.review_input.identity.card_id,
        )[: scheduling.new_limit]
        if not scheduling.new_cards_ignore_review_limit:
            due_new = due_new[: max(0, scheduling.review_limit - len(due_reviews))]
        due_cards = [*due_reviews, *due_new]

        for card in due_cards:
            prediction = _rwkv_simulation_prediction_for_card(
                card,
                target_retention=target_retention,
                day=day,
            )
            if prediction is None:
                card.due_day = day + 1
                continue

            retrievability = _valid_retrievability_or_default(
                prediction.retrievability,
                target_retention,
            )
            ease = _rwkv_simulation_grade(
                review_model.probabilities_for(retrievability),
                card.review_input.identity.card_id,
                day,
                card.reps,
            )
            grade_seconds = review_model.grade_seconds[ease - 1]
            total_cost += grade_seconds
            review_count += 1

            answer_input = _rwkv_simulation_answer_input(
                card,
                target_retention=target_retention,
                day=day,
                ease=ease,
                duration_millis=max(1, round(grade_seconds * 1000)),
            )
            if review_count % state_update_interval == 0:
                _rwkv_simulation_store_answer(answer_input)

            interval = _whole_days(_s90_for_ease(prediction.interval_overrides, ease))
            interval = min(scheduling.max_interval, interval or 1)
            card.interval_days = interval
            card.last_review_day = day
            card.due_day = day + interval
            card.reps += 1
            if card.is_new:
                card.is_new = False
                card.review_input = replace(card.review_input, card_type=CARD_TYPE_REV)
            if ease == 1:
                card.lapses += 1
                if (
                    scheduling.suspend_after_lapses is not None
                    and card.lapses >= scheduling.suspend_after_lapses
                ):
                    card.suspended = True

    memorized, weighted_memorized = _rwkv_simulation_memorized_from_cards(
        cards,
        target_retention=target_retention,
        day=days_to_simulate,
    )
    return _RwkvSimulationPoint(
        memorized=memorized,
        weighted_memorized=weighted_memorized,
        cost=total_cost,
        review_count=review_count,
    )


def _rwkv_simulation_memorized(
    simulation_inputs: Sequence[tuple[int, RwkvReviewInput, int]],
    day: int,
) -> tuple[float, float]:
    introduced_inputs = [
        item for item in simulation_inputs if item[1].card_type != CARD_TYPE_NEW
    ]
    predictions = _rwkv_simulation_predictions(
        [
            (card_id, _rwkv_simulation_query_input(review_input, 0.9, day), batch_size)
            for card_id, review_input, batch_size in introduced_inputs
        ]
    )
    return _rwkv_memorized_from_predictions(predictions)


def _rwkv_simulation_memorized_from_cards(
    cards: Sequence[_RwkvSimulationCard],
    *,
    target_retention: float,
    day: int,
) -> tuple[float, float]:
    predictions = [
        _rwkv_simulation_prediction_for_card(
            card,
            target_retention=target_retention,
            day=day,
        )
        for card in cards
        if not card.is_new
    ]
    return _rwkv_memorized_from_predictions(predictions)


def _rwkv_simulation_prediction_for_card(
    card: _RwkvSimulationCard,
    *,
    target_retention: float,
    day: int,
) -> RwkvReviewPrediction | None:
    predictions = _rwkv_simulation_predictions(
        [
            (
                card.review_input.identity.card_id,
                _rwkv_simulation_query_input_for_card(
                    card,
                    target_retention=target_retention,
                    day=day,
                ),
                _DEFAULT_RWKV_REVIEW_BATCH_SIZE,
            )
        ]
    )
    return predictions[0] if predictions else None


def _rwkv_simulation_predictions(
    inputs: Sequence[tuple[int, RwkvReviewInput, int]],
) -> list[RwkvReviewPrediction | None]:
    predictions: list[RwkvReviewPrediction | None] = [None] * len(inputs)
    indexes_by_batch_size: dict[int, list[int]] = {}
    for index, (_, _, batch_size) in enumerate(inputs):
        indexes_by_batch_size.setdefault(batch_size, []).append(index)

    for batch_size, indexes in indexes_by_batch_size.items():
        batch = [(inputs[index][0], inputs[index][1]) for index in indexes]
        batch_predictions = _rwkv_review_predictions_for_inputs(
            batch,
            batch_size=batch_size,
        )
        if batch_predictions is None:
            continue
        for index, prediction in zip(indexes, batch_predictions, strict=True):
            predictions[index] = prediction

    return predictions


def _rwkv_simulation_store_answer(review_input: RwkvReviewInput) -> None:
    backend = getattr(
        _reviewer_backend_prediction_local,
        "backend",
        None,
    )
    review_input_answered = getattr(backend, "review_input_answered", None)
    if not callable(review_input_answered):
        raise ValueError("RWKV backend does not support simulator state updates")
    review_input_answered(review_input)


def _rwkv_simulator_review_model(reviewer: object) -> _RwkvSimulatorReviewModel:
    return review_model_from_rows(_rwkv_simulator_review_model_rows(reviewer))


def _rwkv_simulator_review_model_rows(
    reviewer: object,
) -> list[tuple[object, object, object]]:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return []

    try:
        return cast(
            list[tuple[object, object, object]],
            all_rows(
                f"""
select cache.prediction, r.ease, r.time
from {_RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} cache
join revlog r on r.id = cache.revlog_id
where cache.prediction between 0 and 1
  and {_rwkv_historical_answer_sql_condition("r")}
"""
            ),
        )
    except Exception:
        logger.debug("failed to load RWKV simulator review-time samples")
        return []


def reschedule_rwkv_review_cards_with_progress(
    mw: object,
    *,
    deck_id: int | None = None,
) -> None:
    """Reschedule RWKV-enabled review cards and persist current RWKV S90."""

    from aqt.operations import on_op_finished
    from aqt.utils import tooltip

    taskman = getattr(mw, "taskman", None)
    with_progress = getattr(taskman, "with_progress", None)
    if not callable(with_progress):
        result = reschedule_rwkv_review_cards(mw, deck_id=deck_id)
        if result.changes is not None:
            on_op_finished(cast(Any, mw), cast(Any, result.changes), None)
        return

    from aqt.operations import CollectionSession

    operation = CollectionSession(cast(Any, mw))

    def start_reschedule() -> None:
        if not operation.is_current():
            return
        parent = cast(QWidget | None, mw)
        start = time.monotonic()

        def progress(
            label: str,
            value: int | None,
            maximum: int | None,
        ) -> None:
            def update() -> None:
                if not operation.is_current():
                    return
                progress_manager = getattr(mw, "progress", None)
                update_progress = getattr(progress_manager, "update", None)
                if callable(update_progress):
                    update_progress(label=label, value=value, max=maximum)

            _run_on_main(mw, update)

        def reschedule() -> RwkvReviewRescheduleResult:
            return reschedule_rwkv_review_cards(
                mw,
                deck_id=deck_id,
                progress=progress,
            )

        def done(future: Future[RwkvReviewRescheduleResult]) -> None:
            try:
                result = future.result()
            except Exception:
                logger.exception("RWKV review reschedule failed")
                tooltip("RWKV reschedule failed.", parent=parent)
                return

            elapsed_ms = (time.monotonic() - start) * 1000
            if result.changes is not None:
                on_op_finished(cast(Any, mw), cast(Any, result.changes), None)
            if result.built:
                tooltip(
                    f"RWKV rescheduled {result.updated} cards.",
                    parent=parent,
                )
                logger.debug(
                    "RWKV review reschedule finished: predicted=%s updated=%s "
                    "elapsed_ms=%.1f",
                    result.predicted,
                    result.updated,
                    elapsed_ms,
                )
            else:
                tooltip("RWKV reschedule could not be started.", parent=parent)

        operation.with_progress(
            reschedule,
            done,
            parent=parent,
            label="Preparing RWKV reschedule...",
            immediate=True,
            uses_collection=True,
            title="RWKV Reschedule",
        )

    _run_on_main(mw, start_reschedule)


def reschedule_rwkv_review_cards(
    mw: object,
    *,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> RwkvReviewRescheduleResult:
    """Compute current RWKV intervals/S90s and apply them to review cards."""

    _report_rwkv_state_cache_progress(
        progress,
        "Preparing RWKV state...",
    )
    if not warm_up_rwkv_state(mw, progress=progress):
        return RwkvReviewRescheduleResult(built=False, changes=None)

    reviewer = SimpleNamespace(mw=mw)
    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
    state_token = _capture_reviewer_backend_prediction_state_token(
        reviewer,
        expected_backend=backend,
    )
    if state_token is None:
        return RwkvReviewRescheduleResult(built=False, changes=None)

    items: list[RwkvReviewRescheduleItem] | None = None
    if deck_id is not None:
        try:
            items = _rwkv_review_reschedule_items_for_deck(
                reviewer,
                deck_id,
                progress=progress,
                state_token=state_token,
            )
        except _ReviewerBackendPredictionAborted:
            return RwkvReviewRescheduleResult(built=False, changes=None)

    if items is None:
        if not _reviewer_backend_prediction_state_token_is_current(state_token):
            return RwkvReviewRescheduleResult(built=False, changes=None)
        _report_rwkv_state_cache_progress(
            progress,
            "Finding RWKV review cards...",
        )
        card_ids = _rwkv_review_reschedule_card_ids(mw, deck_id=deck_id)
        if not card_ids:
            return RwkvReviewRescheduleResult(built=True, changes=None)

        try:
            items = _rwkv_review_reschedule_items(
                reviewer,
                card_ids,
                progress=progress,
                state_token=state_token,
            )
        except _ReviewerBackendPredictionAborted:
            return RwkvReviewRescheduleResult(built=False, changes=None)
        if items is None:
            return RwkvReviewRescheduleResult(built=False, changes=None)
    if not items:
        return RwkvReviewRescheduleResult(
            built=_reviewer_backend_prediction_state_token_is_current(state_token),
            changes=None,
        )

    _report_rwkv_state_cache_progress(
        progress,
        "Saving RWKV reschedule...",
        len(items),
        len(items),
    )
    changes = _apply_rwkv_review_reschedule_if_current(
        mw,
        items,
        state_token=state_token,
    )
    if changes is None:
        logger.debug("RWKV review reschedule discarded after backend state change")
        return RwkvReviewRescheduleResult(built=False, changes=None)
    updated = getattr(changes, "count", 0)
    return RwkvReviewRescheduleResult(
        built=True,
        changes=getattr(changes, "changes", None),
        predicted=len(items),
        updated=updated if isinstance(updated, int) else 0,
    )


def _restore_reviewer_backend_cache(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend,
    is_current: Callable[[], bool],
    require_retrievability_cache: bool = False,
    record_retrievability_cache: bool = False,
    progress: RwkvStateCacheProgressCallback | None = None,
    force_history_validation: bool = False,
) -> RwkvResidentStateIdentity | None:
    restore_snapshot = getattr(backend, "restore_cache_snapshot", None)
    warm_up = getattr(backend, "warm_up", None)
    if not callable(restore_snapshot) or not callable(warm_up):
        return None

    _drop_reviewer_backend_revalidation_candidates(backend)
    stored = _read_rwkv_state_cache(
        reviewer,
        backend=backend,
        force_history_validation=force_history_validation,
    )
    if stored is None:
        return None
    stored_history = stored.history
    if require_retrievability_cache and not _rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=stored_history.last_review_id,
        review_count=stored_history.review_count,
    ):
        logger.debug(
            "RWKV state cache restore skipped: retrievability cache incomplete"
        )
        return None

    stored_snapshot = stored.snapshot
    stored_metadata = stored.metadata
    pending_history = stored.pending_history
    reusable_checkpoint_entries = stored.reusable_checkpoint_entries
    recovered_from_checkpoint = stored.recovered_from_checkpoint
    folded_delta_log = stored.folded_delta_log
    desired_checkpoint_review_counts = stored.desired_checkpoint_review_counts
    state_store_path = stored.state_store_path
    state_store_generation = stored.state_store_generation
    state_store_segment_id = stored.state_store_segment_id
    ignored_review_ids_changed = stored.ignored_review_ids_changed
    state_store_restored = stored.state_store_restored
    del stored
    try:
        _require_reviewer_backend_warmup_current(is_current)
        if (
            state_store_path is not None
            and state_store_generation is not None
            and state_store_segment_id is not None
        ):
            restore_state_store = getattr(
                backend, "restore_state_cache_checkpoint", None
            )
            if not callable(restore_state_store):
                return None
            if not state_store_restored:
                restore_state_store(
                    state_store_path,
                    state_store_generation,
                    state_store_segment_id,
                )
        elif stored_snapshot is not None:
            restore_snapshot(stored_snapshot)
        else:
            return None
        del stored_snapshot
        if stored_history.reviews:
            _require_reviewer_backend_warmup_current(is_current)
            _report_rwkv_state_cache_progress(
                progress,
                "Loading RWKV cache deltas...",
            )
            _replay_rwkv_cache_reviews(
                backend,
                warm_up,
                stored_history.reviews,
                progress=progress,
                label="Loading RWKV cache deltas",
                is_current=is_current,
            )
            _require_reviewer_backend_warmup_current(is_current)

        _report_rwkv_state_cache_progress(
            progress,
            "Loading new RWKV reviews...",
        )
        history = pending_history
        if history is None:
            history = _historical_rwkv_review_inputs(
                reviewer,
                after_review_id=stored_history.last_review_id,
                progress=progress,
                previous_review_id_by_card=stored_history.previous_review_id_by_card,
                previous_interval_days_by_card=(
                    stored_history.previous_interval_days_by_card
                ),
                review_count_by_card=stored_history.review_count_by_card,
                previous_history_hash=stored_history.history_hash,
                previous_replay_key=stored_history.replay_key,
            )
        _require_reviewer_backend_warmup_current(is_current)
        if history.reviews:
            checkpoint_review_counts = []
            if recovered_from_checkpoint:
                checkpoint_review_counts = [
                    suffix_review_count
                    for target_review_count in desired_checkpoint_review_counts
                    if 0
                    < (
                        suffix_review_count := target_review_count
                        - stored_history.review_count
                    )
                    <= len(history.reviews)
                ]
            # Only recovery adopts the final segment as the effective state. An
            # ordinary restore keeps the manifest's segment and appends these
            # reviews to the delta log, so a segment written here would be
            # unreachable.
            snapshot_review_counts = [
                *checkpoint_review_counts,
                *(
                    [len(history.reviews)]
                    if recovered_from_checkpoint and state_store_path is not None
                    else []
                ),
            ]
            checkpoint_writer = _RwkvStateCacheCheckpointWriter(
                reviewer,
                history,
                snapshot_review_counts,
                full_review_counts=checkpoint_review_counts,
                base_history=stored_history,
                state_store_path=state_store_path,
                state_store_generation=state_store_generation,
                parent_segment_id=state_store_segment_id,
            )
            _require_reviewer_backend_warmup_current(is_current)
            _warm_up_rwkv_reviews(
                reviewer,
                backend,
                warm_up,
                history.reviews,
                review_ids=history.review_ids,
                progress=progress,
                label="Updating RWKV state cache",
                record_retrievability_cache=record_retrievability_cache,
                snapshot_after_reviews=snapshot_review_counts,
                snapshot_recorder=checkpoint_writer,
                is_current=is_current,
            )
            _require_reviewer_backend_warmup_current(is_current)
            _report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            if recovered_from_checkpoint:
                desired_checkpoint_review_count_set = set(
                    desired_checkpoint_review_counts
                )
                _require_reviewer_backend_warmup_current(is_current)
                preserve_calibration_epoch = (
                    folded_delta_log and _rwkv_calibration_epoch_current(reviewer)
                )
                _save_reviewer_backend_cache(
                    reviewer,
                    history,
                    backend=backend,
                    checkpoint_entries=[
                        *[
                            entry
                            for entry in reusable_checkpoint_entries
                            if entry["reviewCount"]
                            in desired_checkpoint_review_count_set
                        ],
                        *checkpoint_writer.entries,
                    ],
                    write_context=checkpoint_writer.context,
                )
                if preserve_calibration_epoch:
                    _carry_forward_rwkv_calibration_epoch(reviewer)
            elif _rwkv_state_cache_uses_current_model_key(stored_metadata):
                _require_reviewer_backend_warmup_current(is_current)
                _append_rwkv_state_cache_deltas(
                    reviewer,
                    history,
                    snapshot_review_id=_int_value(
                        stored_metadata.get("snapshotReviewId")
                    )
                    or stored_history.last_review_id,
                )
                _remove_unreachable_rwkv_state_cache_segments(
                    state_store_path,
                    state_store_generation,
                    state_store_segment_id,
                    progress=progress,
                )
            else:
                _require_reviewer_backend_warmup_current(is_current)
                _save_reviewer_backend_cache(
                    reviewer,
                    history,
                    backend=backend,
                )
        elif recovered_from_checkpoint or ignored_review_ids_changed:
            _report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            _require_reviewer_backend_warmup_current(is_current)
            existing_store_context = (
                _rwkv_state_cache_write_context(
                    reviewer,
                    state_store_path=state_store_path,
                    state_store_generation=state_store_generation,
                    parent_segment_id=state_store_segment_id,
                )
                if state_store_path is not None
                else None
            )
            if (
                ignored_review_ids_changed
                and stored_history.reviews
                and existing_store_context is not None
            ):
                write_state_cache_checkpoint = getattr(
                    backend,
                    "write_state_cache_checkpoint",
                    None,
                )
                if not callable(write_state_cache_checkpoint):
                    raise TypeError("RWKV state-store writer is unavailable")

                # The store helper passes the runtime writer's positional
                # arguments; the backend writer takes the history instead.
                def write_checkpoint(
                    path: Path,
                    store_generation: str,
                    parent_segment_id: int | None,
                    *runtime_args: object,
                ) -> int:
                    full, durable = runtime_args[-2:]
                    return cast(
                        int,
                        write_state_cache_checkpoint(
                            path,
                            store_generation,
                            parent_segment_id,
                            stored_history,
                            full=full,
                            durable=durable,
                        ),
                    )

                _write_rwkv_state_cache_store_checkpoint(
                    existing_store_context,
                    stored_history,
                    write_checkpoint,
                    full=False,
                )
            _save_reviewer_backend_cache(
                reviewer,
                stored_history,
                backend=backend,
                checkpoint_entries=[
                    entry
                    for entry in (
                        reusable_checkpoint_entries
                        if recovered_from_checkpoint
                        else _rwkv_state_cache_checkpoint_entries(stored_metadata)
                    )
                    if entry["reviewCount"] in set(desired_checkpoint_review_counts)
                ],
                write_context=existing_store_context,
            )
        elif not _rwkv_state_cache_uses_current_model_key(stored_metadata):
            _report_rwkv_state_cache_progress(
                progress,
                "Saving RWKV state cache...",
            )
            _require_reviewer_backend_warmup_current(is_current)
            _save_reviewer_backend_cache(
                reviewer,
                stored_history,
                backend=backend,
            )
        else:
            _require_reviewer_backend_warmup_current(is_current)
            _remove_unreachable_rwkv_state_cache_segments(
                state_store_path,
                state_store_generation,
                state_store_segment_id,
                progress=progress,
            )
        _require_reviewer_backend_warmup_current(is_current)
        _refresh_rwkv_state_cache_collection_mod(reviewer, history)
        logger.debug(
            "loaded RWKV state cache: cached_delta_reviews=%s "
            "incremental_reviews=%s last_review_id=%s",
            len(stored_history.reviews),
            len(history.reviews),
            history.last_review_id,
        )
        return _resident_state_identity(history)
    except _ReviewerBackendWarmupInvalidated:
        raise
    except Exception:
        logger.exception("failed to restore RWKV state cache")
        return None


def _existing_rwkv_review_retrievability_cache_complete(reviewer: object) -> bool:
    metadata = _read_rwkv_state_cache_metadata(reviewer)
    if metadata is None or not _rwkv_state_cache_metadata_usable(reviewer, metadata):
        return False

    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    if last_review_id is None or review_count is None:
        return False

    return _rwkv_review_retrievability_cache_complete(
        reviewer,
        last_review_id=last_review_id,
        review_count=review_count,
    )


def _rwkv_review_retrievability_cache_complete(
    reviewer: object,
    *,
    last_review_id: int,
    review_count: int,
) -> bool:
    if review_count <= 0:
        return True

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    if not callable(scalar):
        return False

    try:
        cached = scalar(
            f"""
select count(distinct r.id)
from revlog r
join {_RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} cache
  on cache.revlog_id = r.id
where {_rwkv_historical_answer_sql_condition("r")}
  and r.id <= ?
  and cache.prediction between 0 and 1
""",
            last_review_id,
        )
    except Exception:
        logger.debug("failed to check RWKV review retrievability cache completeness")
        return False

    return isinstance(cached, int) and cached >= review_count


class _RwkvCheckpointHistoryCursor:
    def __init__(
        self,
        history: RwkvHistoricalReviewInputs,
        *,
        base_history: RwkvHistoricalReviewInputs | None = None,
    ) -> None:
        if base_history is not None and base_history.replay_key != history.replay_key:
            raise ValueError("RWKV checkpoint histories use different replay semantics")
        if (
            base_history is not None
            and base_history.ignored_review_ids != history.ignored_review_ids
        ):
            raise ValueError("RWKV checkpoint histories ignore different reviews")
        self._history = history
        self._processed_reviews = 0
        self._has_base_history = base_history is not None
        self._base_review_count = base_history.review_count if base_history else 0
        self._previous_ids = (
            dict(base_history.previous_review_id_by_card) if base_history else {}
        )
        self._previous_intervals = (
            dict(base_history.previous_interval_days_by_card) if base_history else {}
        )
        self._review_counts = (
            dict(base_history.review_count_by_card) if base_history else {}
        )
        self._history_hash = (
            base_history.history_hash
            if base_history
            else _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
        )

    def advance(self, review_count: int) -> RwkvHistoricalReviewInputs:
        if not self._processed_reviews < review_count <= len(self._history.reviews):
            raise ValueError("invalid RWKV history checkpoint review count")

        if not self._has_base_history:
            if prepared := self._history.prepared_checkpoint_histories.get(
                review_count
            ):
                self._processed_reviews = review_count
                self._previous_ids = dict(prepared.previous_review_id_by_card)
                self._previous_intervals = dict(prepared.previous_interval_days_by_card)
                self._review_counts = dict(prepared.review_count_by_card)
                self._history_hash = prepared.history_hash
                return prepared
            if review_count == len(self._history.reviews):
                self._processed_reviews = review_count
                return replace(
                    self._history,
                    reviews=[],
                    review_ids=[],
                    prepared_checkpoint_histories={},
                )

        for index in range(self._processed_reviews, review_count):
            review_id = self._history.review_ids[index]
            review = self._history.reviews[index]
            card_id = review.identity.card_id
            self._previous_ids[card_id] = review_id
            if review.interval_days is not None:
                self._previous_intervals[card_id] = review.interval_days
            self._review_counts[card_id] = self._review_counts.get(card_id, 0) + 1
            self._history_hash = _rwkv_history_hash_after_review(
                self._history_hash,
                review_id,
                review,
            )

        self._processed_reviews = review_count
        return RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            # The checkpoint writer consumes these mappings synchronously before
            # the cursor advances again, so retaining copies is unnecessary.
            previous_review_id_by_card=self._previous_ids,
            previous_interval_days_by_card=self._previous_intervals,
            review_count_by_card=self._review_counts,
            last_review_id=self._history.review_ids[review_count - 1],
            review_count=self._base_review_count + review_count,
            deck_id=self._history.deck_id,
            history_hash=self._history_hash,
            replay_key=self._history.replay_key,
            ignored_review_ids=self._history.ignored_review_ids,
        )


class _RwkvStateCacheCheckpointWriter:
    def __init__(
        self,
        reviewer: object,
        history: RwkvHistoricalReviewInputs,
        review_counts: Sequence[int],
        *,
        full_review_counts: Sequence[int] = (),
        base_history: RwkvHistoricalReviewInputs | None = None,
        state_store_path: Path | None = None,
        state_store_generation: str | None = None,
        parent_segment_id: int | None = None,
    ) -> None:
        self._reviewer = reviewer
        self._remaining_review_counts = set(review_counts)
        self._full_review_counts = set(full_review_counts)
        if not self._full_review_counts <= self._remaining_review_counts:
            raise ValueError("full RWKV checkpoints must be snapshot endpoints")
        self._history_cursor = (
            _RwkvCheckpointHistoryCursor(
                history,
                base_history=base_history,
            )
            if self._remaining_review_counts
            else None
        )
        self._entries: dict[int, _RwkvStateCacheCheckpointEntry] = {}
        if not self._remaining_review_counts:
            self.context = None
        elif (
            state_store_path is None
            and state_store_generation is None
            and parent_segment_id is None
        ):
            self.context = _rwkv_state_cache_write_context(reviewer)
        else:
            self.context = _rwkv_state_cache_write_context(
                reviewer,
                state_store_path=state_store_path,
                state_store_generation=state_store_generation,
                parent_segment_id=parent_segment_id,
            )

    @property
    def entries(self) -> list[_RwkvStateCacheCheckpointEntry]:
        return [self._entries[review_id] for review_id in sorted(self._entries)]

    def __call__(
        self,
        review_count: int,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_checkpoint(
            self._reviewer,
            self.context,
            history,
            snapshot,
        )
        self._store_entry(entry)

    def write_runtime_snapshot(
        self,
        review_count: int,
        append_snapshot: Callable[[Path], None],
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_checkpoint_from_runtime(
            self._reviewer,
            self.context,
            history,
            append_snapshot,
        )
        self._store_entry(entry)

    def write_runtime_checkpoint(
        self,
        review_count: int,
        write_checkpoint: Callable[..., int],
    ) -> None:
        history = self._history_at(review_count)
        if self.context is None:
            return
        entry = _write_rwkv_state_cache_store_checkpoint(
            self.context,
            history,
            write_checkpoint,
            full=review_count in self._full_review_counts,
        )
        self._store_entry(entry)

    def _history_at(self, review_count: int) -> RwkvHistoricalReviewInputs:
        if review_count not in self._remaining_review_counts:
            raise ValueError("unexpected RWKV state checkpoint review count")
        self._remaining_review_counts.remove(review_count)
        if self._history_cursor is None:
            raise ValueError("RWKV state checkpoint history is unavailable")
        return self._history_cursor.advance(review_count)

    def _store_entry(
        self,
        entry: _RwkvStateCacheCheckpointEntry | None,
    ) -> None:
        if entry is not None:
            self._entries[entry["lastReviewId"]] = entry


def _rwkv_state_cache_write_context(
    reviewer: object,
    *,
    state_store_path: Path | None = None,
    state_store_generation: str | None = None,
    parent_segment_id: int | None = None,
) -> _RwkvStateCacheWriteContext | None:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    return _RwkvStateCacheWriteContext(
        cache_dir=cache_dir,
        metadata_base=_rwkv_state_cache_metadata_base(reviewer),
        state_store_path=state_store_path,
        state_store_generation=state_store_generation,
        state_store_head_segment_id=parent_segment_id,
    )


def _rwkv_state_cache_checkpoint_entry(
    history: RwkvHistoricalReviewInputs,
    *,
    segment_id: int | None = None,
) -> _RwkvStateCacheCheckpointEntry:
    entry: _RwkvStateCacheCheckpointEntry = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
    }
    if segment_id is not None:
        entry["segmentId"] = segment_id
    return entry


def _write_rwkv_state_cache_store_checkpoint(
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    write_checkpoint: Callable[..., int],
    *,
    full: bool,
) -> _RwkvStateCacheCheckpointEntry:
    _prepare_rwkv_state_cache_store_context(context)
    if context.state_store_path is None or context.state_store_generation is None:
        raise ValueError("RWKV state-cache store context is unavailable")
    started_at = time.monotonic()
    size_before = (
        context.state_store_path.stat().st_size
        if context.state_store_path.exists()
        else 0
    )
    parent_segment_id = None if full else context.state_store_head_segment_id
    segment_id = write_checkpoint(
        context.state_store_path,
        context.state_store_generation,
        parent_segment_id,
        history.last_review_id,
        history.review_count,
        history.history_hash,
        history.replay_key,
        *_encode_rwkv_state_cache_history_maps(history),
        full,
        not context.state_store_temporary,
    )
    context.state_store_head_segment_id = segment_id
    size_after = context.state_store_path.stat().st_size
    logger.debug(
        "saved RWKV delta state checkpoint: reviews=%s last_review_id=%s "
        "segment=%s parent=%s bytes_delta=%s elapsed_ms=%.1f",
        history.review_count,
        history.last_review_id,
        segment_id,
        parent_segment_id,
        max(0, size_after - size_before),
        (time.monotonic() - started_at) * 1000,
    )
    return _rwkv_state_cache_checkpoint_entry(history, segment_id=segment_id)


def _prepare_rwkv_state_cache_store_context(
    context: _RwkvStateCacheWriteContext,
) -> None:
    if context.state_store_path is not None:
        if not context.state_store_generation:
            raise ValueError("missing RWKV state-cache store generation")
        return
    store_path = context.cache_dir / _RWKV_STATE_CACHE_STORE_TEMP_FILE
    _remove_rwkv_state_cache_store_files(store_path)
    context.state_store_path = store_path
    context.state_store_generation = os.urandom(16).hex()
    context.state_store_temporary = True


def _write_rwkv_state_cache_checkpoint(
    reviewer: object,
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    snapshot: RwkvBackendCacheSnapshot,
) -> _RwkvStateCacheCheckpointEntry | None:
    try:
        metadata = _rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            base_metadata=context.metadata_base,
        )
        checkpoint_path = _rwkv_state_cache_checkpoint_path(
            context.cache_dir,
            history.last_review_id,
        )
        _atomic_write_rwkv_state_cache_snapshot(
            checkpoint_path,
            metadata=metadata,
            snapshot=snapshot,
            history=history,
        )
        return _rwkv_state_cache_checkpoint_entry(history)
    except Exception:
        logger.exception(
            "failed to save RWKV state checkpoint: last_review_id=%s",
            history.last_review_id,
        )
        return None


def _write_rwkv_state_cache_checkpoint_from_runtime(
    reviewer: object,
    context: _RwkvStateCacheWriteContext,
    history: RwkvHistoricalReviewInputs,
    append_snapshot: Callable[[Path], None],
) -> _RwkvStateCacheCheckpointEntry | None:
    try:
        metadata = _rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            base_metadata=context.metadata_base,
        )
        checkpoint_path = _rwkv_state_cache_checkpoint_path(
            context.cache_dir,
            history.last_review_id,
        )
        _atomic_write_rwkv_state_cache_snapshot_from_runtime(
            checkpoint_path,
            metadata=metadata,
            append_snapshot=append_snapshot,
            history=history,
        )
        return _rwkv_state_cache_checkpoint_entry(history)
    except Exception:
        logger.exception(
            "failed to save RWKV state checkpoint from resident runtime: "
            "last_review_id=%s",
            history.last_review_id,
        )
        return None


def _remove_legacy_rwkv_state_cache_files(cache_dir: Path) -> None:
    for filename in _RWKV_STATE_CACHE_LEGACY_DATA_FILES:
        try:
            (cache_dir / filename).unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "failed to remove legacy RWKV state cache: path=%s",
                cache_dir / filename,
                exc_info=True,
            )


def _remove_legacy_rwkv_state_cache_checkpoint_files(cache_dir: Path) -> None:
    for checkpoint_path in cache_dir.glob(
        f"{_RWKV_STATE_CACHE_CHECKPOINT_PREFIX}*{_RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
    ):
        try:
            checkpoint_path.unlink()
        except OSError:
            logger.warning(
                "failed to remove legacy RWKV state checkpoint: path=%s",
                checkpoint_path,
                exc_info=True,
            )


def _save_reviewer_backend_cache(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    backend: RwkvReviewerBackend | None = None,
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry] = (),
    write_context: _RwkvStateCacheWriteContext | None = None,
) -> Exception | None:
    if history.deck_id is not None:
        _log_scoped_rwkv_state_cache_write_skip("save", history)
        return None

    if backend is None:
        with _reviewer_backend_state_lock:
            backend = _reviewer_backend
    cache_snapshot = getattr(backend, "cache_snapshot", None)
    append_snapshot = getattr(backend, "append_cache_snapshot_binary", None)
    supports_streaming = getattr(backend, "supports_streaming_cache_snapshot", None)
    stream_snapshot = (
        callable(append_snapshot)
        and callable(supports_streaming)
        and supports_streaming()
    )
    if not stream_snapshot and not callable(cache_snapshot):
        return None

    context = write_context or _rwkv_state_cache_write_context(reviewer)
    if context is None:
        return None
    cache_dir = context.cache_dir

    try:
        supports_delta_state_store_fn = getattr(
            backend,
            "supports_delta_state_store",
            None,
        )
        supports_delta_state_store = (
            callable(supports_delta_state_store_fn) and supports_delta_state_store_fn()
        )
        if context.state_store_head_segment_id is not None or (
            supports_delta_state_store
            and callable(getattr(backend, "write_state_cache_checkpoint", None))
        ):
            _save_reviewer_backend_state_store(
                reviewer,
                history,
                backend=backend,
                checkpoint_entries=checkpoint_entries,
                context=context,
            )
            return None

        entries_by_review_id = {
            entry["lastReviewId"]: entry
            for entry in checkpoint_entries
            if 0 < entry["lastReviewId"] < history.last_review_id
        }
        retained_checkpoint_entries = [
            entries_by_review_id[review_id]
            for review_id in sorted(entries_by_review_id)
        ]
        metadata = _rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
            checkpoint_entries=retained_checkpoint_entries,
            base_metadata=context.metadata_base,
        )
        snapshot_path = cache_dir / _RWKV_STATE_CACHE_SNAPSHOT_FILE
        if stream_snapshot:
            _atomic_write_rwkv_state_cache_snapshot_from_runtime(
                snapshot_path,
                metadata=metadata,
                append_snapshot=cast(Callable[[Path], None], append_snapshot),
                history=history,
            )
        else:
            snapshot = cast(Callable[[], RwkvBackendCacheSnapshot], cache_snapshot)()
            _atomic_write_rwkv_state_cache_snapshot(
                snapshot_path,
                metadata=metadata,
                snapshot=snapshot,
                history=history,
            )
        retained_checkpoint_paths = {
            _rwkv_state_cache_checkpoint_path(
                cache_dir,
                entry["lastReviewId"],
            )
            for entry in retained_checkpoint_entries
        }
        for checkpoint_path in cache_dir.glob(
            f"{_RWKV_STATE_CACHE_CHECKPOINT_PREFIX}*"
            f"{_RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
        ):
            if checkpoint_path not in retained_checkpoint_paths:
                checkpoint_path.unlink()
        _atomic_write(
            cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE, _rwkv_empty_deltas_log()
        )
        _atomic_write(
            cache_dir / _RWKV_STATE_CACHE_META_FILE,
            json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        _remove_legacy_rwkv_state_cache_files(cache_dir)
        logger.debug(
            "saved RWKV state cache snapshot: reviews=%s last_review_id=%s "
            "checkpoints=%s bytes=%s",
            history.review_count,
            history.last_review_id,
            len(retained_checkpoint_entries),
            snapshot_path.stat().st_size,
        )
    except Exception as error:
        logger.exception("failed to save RWKV state cache")
        return error
    return None


def _save_reviewer_backend_state_store(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    backend: RwkvReviewerBackend,
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry],
    context: _RwkvStateCacheWriteContext,
) -> None:
    write_checkpoint = getattr(backend, "write_state_cache_checkpoint", None)
    if context.state_store_head_segment_id is None:
        if not callable(write_checkpoint):
            raise TypeError("RWKV state-cache store writer is unavailable")
        _prepare_rwkv_state_cache_store_context(context)
        if context.state_store_path is None or context.state_store_generation is None:
            raise ValueError("RWKV state-cache store context is unavailable")
        context.state_store_head_segment_id = write_checkpoint(
            context.state_store_path,
            context.state_store_generation,
            None,
            history,
            full=True,
            durable=not context.state_store_temporary,
        )

    _finish_rwkv_state_cache_checkpoint_writes(backend)
    snapshot_segment_id = context.state_store_head_segment_id
    if snapshot_segment_id is None or context.state_store_generation is None:
        raise ValueError("missing RWKV state-cache head segment")
    entries_by_review_id = {
        entry["lastReviewId"]: entry
        for entry in checkpoint_entries
        if 0 < entry["lastReviewId"] < history.last_review_id
        and _int_value(entry.get("segmentId")) is not None
    }
    retained_checkpoint_entries = [
        entries_by_review_id[review_id] for review_id in sorted(entries_by_review_id)
    ]
    metadata = _rwkv_state_cache_metadata(
        reviewer,
        history,
        snapshot_review_id=history.last_review_id,
        checkpoint_entries=retained_checkpoint_entries,
        base_metadata=context.metadata_base,
        state_store_generation=context.state_store_generation,
        snapshot_segment_id=snapshot_segment_id,
    )
    store_path = context.state_store_path
    if store_path is None:
        raise ValueError("missing RWKV state-cache store path")
    live_store_path = context.cache_dir / _RWKV_STATE_CACHE_STORE_FILE
    if context.state_store_temporary:
        _remove_rwkv_state_cache_store_sidecar_files(live_store_path)
        _replace_rwkv_state_cache_file(store_path, live_store_path)
        context.state_store_path = live_store_path
        context.state_store_temporary = False
    elif store_path != live_store_path:
        raise ValueError("unexpected RWKV state-cache store path")
    _atomic_write(
        context.cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE,
        _rwkv_empty_deltas_log(),
    )
    _atomic_write(
        context.cache_dir / _RWKV_STATE_CACHE_META_FILE,
        json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
    )
    (context.cache_dir / _RWKV_STATE_CACHE_SNAPSHOT_FILE).unlink(missing_ok=True)
    _remove_legacy_rwkv_state_cache_files(context.cache_dir)
    _remove_legacy_rwkv_state_cache_checkpoint_files(context.cache_dir)
    try:
        _prune_rwkv_state_cache_store(
            live_store_path,
            context.state_store_generation,
            snapshot_segment_id,
        )
    except Exception:
        logger.warning(
            "failed to prune obsolete RWKV state-cache branches",
            exc_info=True,
        )
    logger.debug(
        "saved RWKV delta state store: reviews=%s last_review_id=%s "
        "checkpoints=%s segments_head=%s bytes=%s",
        history.review_count,
        history.last_review_id,
        len(retained_checkpoint_entries),
        snapshot_segment_id,
        live_store_path.stat().st_size,
    )


def _finish_rwkv_state_cache_checkpoint_writes(backend: object) -> None:
    finish = getattr(backend, "finish_state_cache_checkpoints", None)
    if callable(finish):
        finish()


def _finish_rwkv_state_cache_checkpoint_writes_safely(backend: object) -> None:
    try:
        _finish_rwkv_state_cache_checkpoint_writes(backend)
    except Exception:
        logger.warning(
            "failed to close RWKV state-cache checkpoint writer",
            exc_info=True,
        )


@contextmanager
def _rwkv_state_cache_connection(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _prune_rwkv_state_cache_store(
    path: Path,
    store_generation: str,
    head_segment_id: int,
) -> int:
    """Delete segments outside the head's parent chain; return how many."""
    reachable_segment_ids = _rwkv_state_cache_store_segment_chain(
        path,
        store_generation,
        head_segment_id,
    )
    placeholders = ",".join("?" for _ in reachable_segment_ids)
    with _rwkv_state_cache_connection(path) as connection:
        (unreachable_segments,) = connection.execute(
            f"select count(*) from segments where id not in ({placeholders})",
            reachable_segment_ids,
        ).fetchone()
        (unreachable_chunks,) = connection.execute(
            "select count(*) from segment_state_chunks "
            f"where segment_id not in ({placeholders})",
            reachable_segment_ids,
        ).fetchone()
        if not unreachable_segments and not unreachable_chunks:
            return 0
        connection.execute(
            f"delete from segment_state_chunks where segment_id not in ({placeholders})",
            reachable_segment_ids,
        )
        connection.execute(
            f"delete from segments where id not in ({placeholders})",
            reachable_segment_ids,
        )
    return int(unreachable_segments)


def _remove_unreachable_rwkv_state_cache_segments(
    path: Path | None,
    store_generation: str | None,
    head_segment_id: int | None,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
) -> None:
    """Remove store segments the manifest cannot reach and reclaim their space.

    Earlier versions wrote a delta segment on every incremental restore without
    adopting it, so existing stores can hold many unreachable segments. This is
    best-effort: the restored state never depends on those segments.
    """
    if path is None or store_generation is None or head_segment_id is None:
        return
    try:
        removed_segments = _prune_rwkv_state_cache_store(
            path,
            store_generation,
            head_segment_id,
        )
        if not removed_segments:
            return
        free_bytes = _rwkv_state_cache_store_free_bytes(path)
        logger.info(
            "removed unreachable RWKV state-cache segments: segments=%s free_bytes=%s",
            removed_segments,
            free_bytes,
        )
        if free_bytes >= _RWKV_STATE_CACHE_COMPACT_MIN_FREE_BYTES:
            _report_rwkv_state_cache_progress(
                progress,
                "Compacting RWKV state cache...",
            )
            started_at = time.monotonic()
            size_before = path.stat().st_size
            _compact_rwkv_state_cache_store(path)
            logger.info(
                "compacted RWKV state-cache store: bytes_before=%s bytes_after=%s "
                "elapsed_ms=%.1f",
                size_before,
                path.stat().st_size,
                (time.monotonic() - started_at) * 1000,
            )
    except Exception:
        logger.warning(
            "failed to remove unreachable RWKV state-cache segments",
            exc_info=True,
        )


def _rwkv_state_cache_store_free_bytes(path: Path) -> int:
    with _rwkv_state_cache_connection(path) as connection:
        (page_size,) = connection.execute("pragma page_size").fetchone()
        (free_pages,) = connection.execute("pragma freelist_count").fetchone()
    return int(page_size) * int(free_pages)


def _compact_rwkv_state_cache_store(path: Path) -> None:
    compacted_path = path.with_name(_RWKV_STATE_CACHE_STORE_COMPACT_FILE)
    _remove_rwkv_state_cache_store_files(compacted_path)
    try:
        connection = sqlite3.connect(path)
        try:
            connection.execute("vacuum into ?", (str(compacted_path),))
        finally:
            connection.close()
        # VACUUM INTO does not sync its output before the replacement.
        with compacted_path.open("r+b") as file:
            os.fsync(file.fileno())
        _replace_rwkv_state_cache_file(compacted_path, path)
    finally:
        _remove_rwkv_state_cache_store_files(compacted_path)


def _append_rwkv_state_cache_deltas(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    snapshot_review_id: int,
) -> None:
    if history.deck_id is not None:
        _log_scoped_rwkv_state_cache_write_skip("append deltas", history)
        return

    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        existing_metadata = _read_rwkv_state_cache_metadata(reviewer)
        snapshot_history_hash = (
            existing_metadata.get("snapshotHistoryHash")
            if isinstance(existing_metadata, dict)
            else None
        )
        if not _rwkv_history_hash_is_valid(snapshot_history_hash):
            raise ValueError("missing RWKV snapshot history identity")
        delta_path = cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE
        _append_rwkv_delta_records(delta_path, history.review_ids, history.reviews)
        metadata = _rwkv_state_cache_metadata(
            reviewer,
            history,
            snapshot_review_id=snapshot_review_id,
            snapshot_history_hash=cast(str, snapshot_history_hash),
            checkpoint_entries=_rwkv_state_cache_checkpoint_entries(
                existing_metadata,
            ),
            state_store_generation=(
                cast(str, existing_metadata.get("storeGeneration"))
                if existing_metadata.get("storage") == _RWKV_STATE_CACHE_STORE_KIND
                and isinstance(existing_metadata.get("storeGeneration"), str)
                else None
            ),
            snapshot_segment_id=(
                _int_value(existing_metadata.get("snapshotSegmentId"))
                if existing_metadata.get("storage") == _RWKV_STATE_CACHE_STORE_KIND
                else None
            ),
        )
        _atomic_write(
            cache_dir / _RWKV_STATE_CACHE_META_FILE,
            json.dumps(metadata, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        logger.debug(
            "appended RWKV state cache deltas: reviews=%s last_review_id=%s",
            len(history.reviews),
            history.last_review_id,
        )
    except Exception:
        logger.exception("failed to append RWKV state cache deltas")


def _log_scoped_rwkv_state_cache_write_skip(
    action: str,
    history: RwkvHistoricalReviewInputs,
) -> None:
    logger.warning(
        "refusing to %s scoped RWKV state cache history: deck_id=%s reviews=%s "
        "last_review_id=%s review_count=%s",
        action,
        history.deck_id,
        len(history.reviews),
        history.last_review_id,
        history.review_count,
    )


def _read_rwkv_state_cache(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None = None,
    force_history_validation: bool = False,
) -> RwkvStoredStateCache | None:
    stored = _read_rwkv_state_cache_binary(
        reviewer,
        backend=backend,
        force_history_validation=force_history_validation,
    )
    if stored is not None:
        return stored

    return _read_rwkv_state_cache_legacy_json(reviewer)


def _read_rwkv_state_cache_binary(  # noqa: PLR0911
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None = None,
    dynamic_preset_replay_enabled: bool | None = None,
    force_history_validation: bool = False,
) -> RwkvStoredStateCache | None:
    location = _rwkv_state_cache_binary_location(reviewer)
    if location is None:
        return None
    cache_dir, metadata = location
    if not _rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
    ):
        return None
    # A sync can change history even when the collection modification marker
    # is unchanged. Validate its actual fingerprint before restoring state.
    if not force_history_validation and _rwkv_state_cache_collection_unchanged(
        reviewer,
        metadata,
    ):
        stored = _read_unchanged_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
        )
        if stored is not None:
            logger.debug("validated RWKV state cache from unchanged collection marker")
            return stored
    existing_ignored_review_ids = _rwkv_state_cache_ignored_review_ids(metadata)
    stored = _read_rwkv_state_cache_from_rust_fingerprint(
        reviewer,
        backend=backend,
        cache_dir=cache_dir,
        metadata=metadata,
        ignored_review_ids=existing_ignored_review_ids,
    )
    if stored is not None:
        return stored
    try:
        current_history = _historical_rwkv_review_inputs(reviewer)
    except Exception:
        logger.exception("failed to validate current RWKV replay history")
        return None
    ignored_review_ids_changed = (
        current_history.ignored_review_ids != existing_ignored_review_ids
    )
    desired_checkpoint_review_counts = tuple(
        _rwkv_recovery_checkpoint_review_counts(current_history.review_ids)
    )
    if not _rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        replay_key=current_history.replay_key,
    ):
        return None
    if metadata.get("storage") == _RWKV_STATE_CACHE_STORE_KIND:
        stored = _read_rwkv_state_cache_store(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
            current_history=current_history,
            desired_checkpoint_review_counts=desired_checkpoint_review_counts,
            dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        )
        return (
            replace(
                stored,
                ignored_review_ids_changed=ignored_review_ids_changed,
            )
            if stored is not None
            else None
        )

    snapshot_path = cache_dir / _RWKV_STATE_CACHE_SNAPSHOT_FILE
    if not snapshot_path.exists():
        return None

    try:
        snapshot_metadata = _validate_rwkv_state_cache_snapshot_file(snapshot_path)
    except Exception:
        logger.exception("failed to validate binary RWKV state cache")
        return None
    if not _rwkv_state_cache_metadata_matches_manifest(
        snapshot_metadata,
        metadata,
    ):
        return None

    checkpoint_entries = _rwkv_state_cache_checkpoint_entries(metadata)
    prefix_review_ids = [
        _int_value(snapshot_metadata.get("lastReviewId")) or 0,
        *[entry["lastReviewId"] for entry in checkpoint_entries],
    ]
    metadata_last_review_id = _int_value(metadata.get("lastReviewId"))
    if metadata_last_review_id is not None:
        prefix_review_ids.append(metadata_last_review_id)
    current_prefix_identities = _rwkv_history_prefix_identities(
        current_history,
        prefix_review_ids,
    )

    snapshot: RwkvBackendCacheSnapshot | None = None
    snapshot_history: RwkvHistoricalReviewInputs | None = None
    snapshot_decode_failed = False
    if _rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    ):
        try:
            decoded_metadata, snapshot, snapshot_history = (
                _read_rwkv_state_cache_snapshot_file(snapshot_path)
            )
            if not _rwkv_state_cache_metadata_matches_manifest(
                decoded_metadata,
                metadata,
            ):
                raise ValueError("RWKV snapshot metadata changed while reading")
        except Exception:
            snapshot = None
            snapshot_history = None
            snapshot_decode_failed = True
            logger.warning(
                "failed to decode effective RWKV state snapshot; "
                "trying an earlier checkpoint",
                exc_info=True,
            )
        else:
            try:
                snapshot_history = replace(
                    snapshot_history,
                    ignored_review_ids=current_history.ignored_review_ids,
                )
                delta_reviews = _read_rwkv_delta_records(
                    cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE,
                    after_review_id=snapshot_history.last_review_id,
                    until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
                )
                history = _rwkv_history_after_delta_reviews(
                    snapshot_history,
                    delta_reviews,
                )
                if (
                    history.last_review_id
                    == (_int_value(metadata.get("lastReviewId")) or 0)
                    and history.review_count
                    == (_int_value(metadata.get("reviewCount")) or 0)
                    and history.history_hash == metadata.get("historyHash")
                ):
                    return RwkvStoredStateCache(
                        metadata=metadata,
                        snapshot=snapshot,
                        history=history,
                        pending_history=_rwkv_validated_history_suffix(
                            current_history,
                            history,
                        ),
                        desired_checkpoint_review_counts=(
                            desired_checkpoint_review_counts
                        ),
                        ignored_review_ids_changed=ignored_review_ids_changed,
                    )
            except Exception:
                logger.warning(
                    "failed to restore effective RWKV delta state; "
                    "trying an earlier checkpoint",
                    exc_info=True,
                )

    base_snapshot_usable = _rwkv_state_cache_metadata_usable(
        reviewer,
        snapshot_metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    )
    if snapshot_decode_failed:
        base_snapshot_usable = False
    if base_snapshot_usable and snapshot is None and snapshot_history is None:
        try:
            decoded_metadata, snapshot, snapshot_history = (
                _read_rwkv_state_cache_snapshot_file(snapshot_path)
            )
            if not _rwkv_state_cache_metadata_matches_manifest(
                decoded_metadata,
                metadata,
            ):
                raise ValueError("RWKV snapshot metadata changed while reading")
            snapshot_history = replace(
                snapshot_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
        except Exception:
            logger.warning(
                "failed to read base RWKV state snapshot; trying an earlier checkpoint",
                exc_info=True,
            )
            snapshot = None
            snapshot_history = None
            base_snapshot_usable = False

    reusable_checkpoint_entries: list[_RwkvStateCacheCheckpointEntry] = []
    for entry in checkpoint_entries:
        identity = current_prefix_identities.get(entry["lastReviewId"])
        if identity != _RwkvHistoryPrefixIdentity(
            last_review_id=entry["lastReviewId"],
            review_count=entry["reviewCount"],
            history_hash=entry["historyHash"],
        ):
            continue
        checkpoint_path = _rwkv_state_cache_checkpoint_path(
            cache_dir,
            entry["lastReviewId"],
        )
        try:
            checkpoint_metadata = _validate_rwkv_state_cache_snapshot_file(
                checkpoint_path
            )
        except FileNotFoundError:
            continue
        except Exception:
            logger.warning(
                "failed to validate RWKV state checkpoint: path=%s",
                checkpoint_path,
                exc_info=True,
            )
            continue
        if _rwkv_state_cache_checkpoint_metadata_matches_manifest(
            checkpoint_metadata,
            metadata,
            entry,
        ):
            reusable_checkpoint_entries.append(entry)

    selected_snapshot = snapshot if base_snapshot_usable else None
    selected_history = snapshot_history if base_snapshot_usable else None
    if not base_snapshot_usable:
        while reusable_checkpoint_entries:
            selected_entry = reusable_checkpoint_entries[-1]
            checkpoint_path = _rwkv_state_cache_checkpoint_path(
                cache_dir,
                selected_entry["lastReviewId"],
            )
            try:
                (
                    checkpoint_metadata,
                    checkpoint_snapshot,
                    checkpoint_history,
                ) = _read_rwkv_state_cache_snapshot_file(checkpoint_path)
            except Exception:
                logger.warning(
                    "failed to read RWKV state checkpoint: path=%s",
                    checkpoint_path,
                    exc_info=True,
                )
                reusable_checkpoint_entries.pop()
                continue
            checkpoint_history = replace(
                checkpoint_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
            if not _rwkv_state_cache_checkpoint_metadata_matches_manifest(
                checkpoint_metadata,
                metadata,
                selected_entry,
            ) or not _rwkv_state_cache_history_prefix_matches(
                reviewer,
                checkpoint_history,
                current_history=current_history,
                current_prefix_identities=current_prefix_identities,
            ):
                reusable_checkpoint_entries.pop()
                continue
            selected_snapshot = checkpoint_snapshot
            selected_history = checkpoint_history
            break

    if selected_snapshot is None or selected_history is None:
        return None

    logger.info(
        "recovering RWKV state from historical checkpoint: last_review_id=%s "
        "review_count=%s available_checkpoints=%s",
        selected_history.last_review_id,
        selected_history.review_count,
        len(reusable_checkpoint_entries) + int(base_snapshot_usable),
    )
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=selected_snapshot,
        history=selected_history,
        pending_history=_rwkv_validated_history_suffix(
            current_history,
            selected_history,
        ),
        reusable_checkpoint_entries=tuple(reusable_checkpoint_entries),
        recovered_from_checkpoint=True,
        desired_checkpoint_review_counts=desired_checkpoint_review_counts,
        ignored_review_ids_changed=ignored_review_ids_changed,
    )


def _read_rwkv_state_cache_from_rust_fingerprint(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
    ignored_review_ids: tuple[int, ...],
) -> RwkvStoredStateCache | None:
    try:
        replay_key = _rwkv_replay_semantics_key(
            reviewer,
            first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
        )
    except Exception:
        logger.debug(
            "failed to build replay key for Rust RWKV history validation",
            exc_info=True,
        )
        return None

    history_hash = metadata.get("historyHash")
    if replay_key != metadata.get("replayKey") or not _rwkv_history_hash_is_valid(
        history_hash
    ):
        return None
    expected_identity = _RwkvHistoryPrefixIdentity(
        last_review_id=_int_value(metadata.get("lastReviewId")) or 0,
        review_count=_int_value(metadata.get("reviewCount")) or 0,
        history_hash=cast(str, history_hash),
    )
    speculative_restore = _SpeculativeRwkvStateStoreRestore.start(
        backend,
        cache_dir=cache_dir,
        metadata=metadata,
    )
    try:
        fingerprint = _rwkv_historical_review_fingerprint(
            reviewer,
            ignored_review_ids=ignored_review_ids,
            expected_identity=expected_identity,
        )
    except BaseException:
        if speculative_restore is not None and speculative_restore.finish():
            speculative_restore.discard()
        raise
    restored_target = (
        speculative_restore.finish() if speculative_restore is not None else None
    )
    stored = None
    if fingerprint is not None and (
        fingerprint.history_is_valid or fingerprint.history_prefix_is_valid
    ):
        stored = _read_unchanged_rwkv_state_cache_binary(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
        )
    if (
        stored is not None
        and fingerprint is not None
        and not fingerprint.history_is_valid
    ):
        # Reviews were appended after the cached history (typically downloaded
        # by a sync), so only they need loading.
        try:
            stored = replace(
                stored,
                pending_history=_historical_rwkv_review_inputs_after_prefix(
                    reviewer,
                    stored.history,
                ),
            )
        except Exception:
            logger.warning(
                "failed to load RWKV reviews appended after the cached history",
                exc_info=True,
            )
            stored = None
    if stored is not None and restored_target is not None:
        if restored_target == (
            stored.state_store_path,
            stored.state_store_generation,
            stored.state_store_segment_id,
        ):
            stored = replace(stored, state_store_restored=True)
            restored_target = None
    if speculative_restore is not None and restored_target is not None:
        speculative_restore.discard()
    if stored is not None:
        logger.debug(
            "validated RWKV state cache from Rust history fingerprint: reviews=%s",
            fingerprint.queried_review_count if fingerprint is not None else None,
        )
    return stored


def _historical_rwkv_review_inputs_after_prefix(
    reviewer: object,
    prefix: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs:
    """Load the reviews after a prefix the Rust fingerprint has validated."""

    return _historical_rwkv_review_inputs(
        reviewer,
        after_review_id=prefix.last_review_id,
        previous_review_id_by_card=prefix.previous_review_id_by_card,
        previous_interval_days_by_card=prefix.previous_interval_days_by_card,
        review_count_by_card=prefix.review_count_by_card,
        previous_history_hash=prefix.history_hash,
        previous_replay_key=prefix.replay_key,
        ignored_review_ids=frozenset(prefix.ignored_review_ids),
    )


class _SpeculativeRwkvStateStoreRestore:
    """Restore the manifest's state-store segment while its history is checked.

    Validating the history and reading the segment are independent and each
    take a few hundred milliseconds on large collections, so they overlap. Only
    a backend without resident state is used, so a rejected restore can be
    undone by resetting it.
    """

    def __init__(
        self,
        backend: RwkvReviewerBackend,
        target: tuple[Path, str, int],
    ) -> None:
        self._backend = backend
        self._target = target
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="rwkv-state-store-restore",
            daemon=True,
        )

    @classmethod
    def start(
        cls,
        backend: RwkvReviewerBackend | None,
        *,
        cache_dir: Path,
        metadata: Mapping[str, object],
    ) -> _SpeculativeRwkvStateStoreRestore | None:
        supports_store = getattr(backend, "supports_delta_state_store", None)
        has_resident_state = getattr(backend, "has_resident_state", None)
        store_generation = metadata.get("storeGeneration")
        segment_id = _int_value(metadata.get("snapshotSegmentId"))
        if (
            backend is None
            or metadata.get("storage") != _RWKV_STATE_CACHE_STORE_KIND
            or not callable(supports_store)
            or not supports_store()
            or not callable(has_resident_state)
            or has_resident_state()
            or not callable(getattr(backend, "reset_cache_snapshot", None))
            or not isinstance(store_generation, str)
            or not store_generation
            or segment_id is None
            or segment_id <= 0
        ):
            return None
        restore = cls(
            backend,
            (cache_dir / _RWKV_STATE_CACHE_STORE_FILE, store_generation, segment_id),
        )
        _drop_reviewer_backend_revalidation_candidates(backend)
        restore._thread.start()
        return restore

    def _run(self) -> None:
        try:
            cast(Any, self._backend).restore_state_cache_checkpoint(*self._target)
        except BaseException as exc:
            self._error = exc

    def finish(self) -> tuple[Path, str, int] | None:
        """Wait for the restore; return its target if it succeeded."""

        self._thread.join()
        if self._error is not None:
            logger.debug(
                "speculative RWKV state-store restore failed",
                exc_info=self._error,
            )
            self.discard()
            return None
        return self._target

    def discard(self) -> None:
        cast(Any, self._backend).reset_cache_snapshot()


def _read_rwkv_state_cache_store(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
    current_history: RwkvHistoricalReviewInputs,
    desired_checkpoint_review_counts: tuple[int, ...],
    dynamic_preset_replay_enabled: bool | None,
) -> RwkvStoredStateCache | None:
    if not callable(getattr(backend, "restore_state_cache_checkpoint", None)):
        return None
    store_generation = metadata.get("storeGeneration")
    snapshot_segment_id = _int_value(metadata.get("snapshotSegmentId"))
    if (
        not isinstance(store_generation, str)
        or not store_generation
        or snapshot_segment_id is None
        or snapshot_segment_id <= 0
    ):
        return None
    store_path = cache_dir / _RWKV_STATE_CACHE_STORE_FILE
    try:
        snapshot_history = _read_rwkv_state_cache_store_segment_history(
            store_path,
            store_generation,
            snapshot_segment_id,
        )
        state_store_segment_chain = set(
            _rwkv_state_cache_store_segment_chain(
                store_path,
                store_generation,
                snapshot_segment_id,
            )
        )
    except Exception:
        logger.exception("failed to validate RWKV delta state store")
        return None
    snapshot_history = replace(
        snapshot_history,
        ignored_review_ids=current_history.ignored_review_ids,
    )
    if snapshot_history.replay_key != current_history.replay_key:
        return None
    manifest_matches_snapshot = snapshot_history.last_review_id == (
        _int_value(metadata.get("snapshotReviewId")) or 0
    ) and snapshot_history.history_hash == metadata.get("snapshotHistoryHash")

    checkpoint_entries = _rwkv_state_cache_checkpoint_entries(metadata)
    prefix_review_ids = [
        snapshot_history.last_review_id,
        *[entry["lastReviewId"] for entry in checkpoint_entries],
    ]
    metadata_last_review_id = _int_value(metadata.get("lastReviewId"))
    if metadata_last_review_id is not None:
        prefix_review_ids.append(metadata_last_review_id)
    current_prefix_identities = _rwkv_history_prefix_identities(
        current_history,
        prefix_review_ids,
    )

    folded_delta_log = False
    if manifest_matches_snapshot and _rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        current_history=current_history,
        current_prefix_identities=current_prefix_identities,
    ):
        try:
            delta_reviews = _read_rwkv_delta_records(
                cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE,
                after_review_id=snapshot_history.last_review_id,
                until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
            )
            history = _rwkv_history_after_delta_reviews(
                snapshot_history,
                delta_reviews,
            )
            effective_history_valid = (
                history.last_review_id
                == (_int_value(metadata.get("lastReviewId")) or 0)
                and history.review_count
                == (_int_value(metadata.get("reviewCount")) or 0)
                and history.history_hash == metadata.get("historyHash")
            )
            # Only a validated log folds: recovery then replays the same
            # history, so calibration predictions stay valid.
            if (
                effective_history_valid
                and len(delta_reviews) >= _RWKV_STATE_CACHE_DELTA_FOLD_REVIEW_COUNT
            ):
                folded_delta_log = True
                logger.info(
                    "folding RWKV delta log through checkpoint recovery: "
                    "delta_reviews=%s",
                    len(delta_reviews),
                )
            elif effective_history_valid:
                return RwkvStoredStateCache(
                    metadata=metadata,
                    snapshot=None,
                    history=history,
                    pending_history=_rwkv_validated_history_suffix(
                        current_history,
                        history,
                    ),
                    desired_checkpoint_review_counts=(desired_checkpoint_review_counts),
                    state_store_path=store_path,
                    state_store_generation=store_generation,
                    state_store_segment_id=snapshot_segment_id,
                )
        except Exception:
            logger.warning(
                "failed to restore effective RWKV state-store deltas; "
                "trying an earlier segment",
                exc_info=True,
            )

    valid_checkpoints: list[
        tuple[_RwkvStateCacheCheckpointEntry, RwkvHistoricalReviewInputs, int]
    ] = []
    for entry in checkpoint_entries:
        segment_id = _int_value(entry.get("segmentId"))
        identity = current_prefix_identities.get(entry["lastReviewId"])
        if (
            segment_id is None
            or segment_id <= 0
            or segment_id not in state_store_segment_chain
            or identity
            != _RwkvHistoryPrefixIdentity(
                last_review_id=entry["lastReviewId"],
                review_count=entry["reviewCount"],
                history_hash=entry["historyHash"],
            )
        ):
            continue
        try:
            checkpoint_history = _read_rwkv_state_cache_store_segment_history(
                store_path,
                store_generation,
                segment_id,
            )
            checkpoint_history = replace(
                checkpoint_history,
                ignored_review_ids=current_history.ignored_review_ids,
            )
        except Exception:
            logger.warning(
                "failed to validate RWKV state-store checkpoint: segment=%s",
                segment_id,
                exc_info=True,
            )
            continue
        if (
            checkpoint_history.last_review_id == entry["lastReviewId"]
            and checkpoint_history.review_count == entry["reviewCount"]
            and checkpoint_history.history_hash == entry["historyHash"]
            and checkpoint_history.replay_key == current_history.replay_key
        ):
            valid_checkpoints.append((entry, checkpoint_history, segment_id))

    candidates = list(valid_checkpoints)
    snapshot_identity = current_prefix_identities.get(snapshot_history.last_review_id)
    if snapshot_identity == _RwkvHistoryPrefixIdentity(
        last_review_id=snapshot_history.last_review_id,
        review_count=snapshot_history.review_count,
        history_hash=snapshot_history.history_hash,
    ):
        candidates.append(
            (
                _rwkv_state_cache_checkpoint_entry(
                    snapshot_history,
                    segment_id=snapshot_segment_id,
                ),
                snapshot_history,
                snapshot_segment_id,
            )
        )
    if not candidates:
        return None
    _selected_entry, selected_history, selected_segment_id = max(
        candidates,
        key=lambda candidate: candidate[1].review_count,
    )
    reusable_checkpoint_entries = tuple(
        entry
        for entry, checkpoint_history, _segment_id in valid_checkpoints
        if checkpoint_history.review_count <= selected_history.review_count
    )
    logger.info(
        "recovering RWKV state from delta-store checkpoint: last_review_id=%s "
        "review_count=%s available_checkpoints=%s",
        selected_history.last_review_id,
        selected_history.review_count,
        len(reusable_checkpoint_entries),
    )
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=None,
        history=selected_history,
        pending_history=_rwkv_validated_history_suffix(
            current_history,
            selected_history,
        ),
        reusable_checkpoint_entries=reusable_checkpoint_entries,
        recovered_from_checkpoint=True,
        folded_delta_log=(
            folded_delta_log and selected_segment_id == snapshot_segment_id
        ),
        desired_checkpoint_review_counts=desired_checkpoint_review_counts,
        state_store_path=store_path,
        state_store_generation=store_generation,
        state_store_segment_id=selected_segment_id,
    )


def _read_unchanged_rwkv_state_cache_binary(
    reviewer: object,
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
) -> RwkvStoredStateCache | None:
    """Read the effective cache state after collection identity validation.

    The caller has matched either the collection marker or the canonical
    history fingerprint. The persisted files are still checked against the
    manifest before their state is accepted.
    """

    try:
        if metadata.get("storage") == _RWKV_STATE_CACHE_STORE_KIND:
            return _read_unchanged_rwkv_state_cache_store(
                backend=backend,
                cache_dir=cache_dir,
                metadata=metadata,
            )

        snapshot_path = cache_dir / _RWKV_STATE_CACHE_SNAPSHOT_FILE
        snapshot_metadata = _validate_rwkv_state_cache_snapshot_file(snapshot_path)
        if not _rwkv_state_cache_metadata_matches_manifest(
            snapshot_metadata,
            metadata,
        ):
            return None
        decoded_metadata, snapshot, snapshot_history = (
            _read_rwkv_state_cache_snapshot_file(snapshot_path)
        )
        if not _rwkv_state_cache_metadata_matches_manifest(
            decoded_metadata,
            metadata,
        ):
            return None
        snapshot_history = replace(
            snapshot_history,
            ignored_review_ids=_rwkv_state_cache_ignored_review_ids(metadata),
        )
        history = _rwkv_effective_cached_history(
            cache_dir,
            metadata,
            snapshot_history,
        )
        if history is None:
            return None
        return RwkvStoredStateCache(
            metadata=metadata,
            snapshot=snapshot,
            history=history,
            pending_history=_rwkv_empty_history_suffix(history),
        )
    except Exception:
        logger.warning(
            "failed to read RWKV cache through validated-history fast path; "
            "falling back to canonical validation",
            exc_info=True,
        )
        return None


def _read_unchanged_rwkv_state_cache_store(
    *,
    backend: RwkvReviewerBackend | None,
    cache_dir: Path,
    metadata: dict[str, object],
) -> RwkvStoredStateCache | None:
    if not callable(getattr(backend, "restore_state_cache_checkpoint", None)):
        return None
    store_generation = metadata.get("storeGeneration")
    snapshot_segment_id = _int_value(metadata.get("snapshotSegmentId"))
    if (
        not isinstance(store_generation, str)
        or not store_generation
        or snapshot_segment_id is None
        or snapshot_segment_id <= 0
    ):
        return None

    store_path = cache_dir / _RWKV_STATE_CACHE_STORE_FILE
    snapshot_history = _read_rwkv_state_cache_store_segment_history(
        store_path,
        store_generation,
        snapshot_segment_id,
    )
    _rwkv_state_cache_store_segment_chain(
        store_path,
        store_generation,
        snapshot_segment_id,
    )
    snapshot_history = replace(
        snapshot_history,
        ignored_review_ids=_rwkv_state_cache_ignored_review_ids(metadata),
    )
    history = _rwkv_effective_cached_history(
        cache_dir,
        metadata,
        snapshot_history,
    )
    if history is None:
        return None
    return RwkvStoredStateCache(
        metadata=metadata,
        snapshot=None,
        history=history,
        pending_history=_rwkv_empty_history_suffix(history),
        state_store_path=store_path,
        state_store_generation=store_generation,
        state_store_segment_id=snapshot_segment_id,
    )


def _rwkv_effective_cached_history(
    cache_dir: Path,
    metadata: Mapping[str, object],
    snapshot_history: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs | None:
    if (
        snapshot_history.last_review_id
        != (_int_value(metadata.get("snapshotReviewId")) or 0)
        or snapshot_history.history_hash != metadata.get("snapshotHistoryHash")
        or snapshot_history.replay_key != metadata.get("replayKey")
    ):
        return None
    history = _rwkv_history_after_delta_reviews(
        snapshot_history,
        _read_rwkv_delta_records(
            cache_dir / _RWKV_STATE_CACHE_DELTAS_FILE,
            after_review_id=snapshot_history.last_review_id,
            until_review_id=_int_value(metadata.get("lastReviewId")) or 0,
        ),
    )
    if (
        history.last_review_id != (_int_value(metadata.get("lastReviewId")) or 0)
        or history.review_count != (_int_value(metadata.get("reviewCount")) or 0)
        or history.history_hash != metadata.get("historyHash")
    ):
        return None
    return history


def _rwkv_empty_history_suffix(
    history: RwkvHistoricalReviewInputs,
) -> RwkvHistoricalReviewInputs:
    return replace(history, reviews=[], review_ids=[])


def _read_rwkv_state_cache_store_segment_history(
    path: Path,
    store_generation: str,
    segment_id: int,
) -> RwkvHistoricalReviewInputs:
    if not path.is_file():
        raise FileNotFoundError(path)
    with _rwkv_state_cache_connection(path) as connection:
        schema_version = connection.execute("pragma user_version").fetchone()
        if schema_version != (_RWKV_STATE_CACHE_STORE_SCHEMA_VERSION,):
            raise ValueError("unsupported RWKV state-cache store schema")
        generation_row = connection.execute(
            "select value from store_metadata where key = 'generation'"
        ).fetchone()
        if generation_row != (store_generation,):
            raise ValueError("RWKV state-cache store generation mismatch")
        row = connection.execute(
            """
select
  last_review_id,
  review_count,
  history_hash,
  replay_key,
  previous_review_ids,
  previous_intervals,
  review_counts
from segments
where id = ?
""",
            (segment_id,),
        ).fetchone()
    if row is None:
        raise ValueError("missing RWKV state-cache segment")
    (
        last_review_id,
        review_count,
        history_hash,
        replay_key,
        previous_review_ids,
        previous_intervals,
        review_counts,
    ) = row
    if (
        not isinstance(last_review_id, int)
        or not isinstance(review_count, int)
        or not _rwkv_history_hash_is_valid(history_hash)
        or not isinstance(replay_key, str)
        or not replay_key
        or not all(
            isinstance(value, bytes)
            for value in (
                previous_review_ids,
                previous_intervals,
                review_counts,
            )
        )
    ):
        raise ValueError("invalid RWKV state-cache segment metadata")
    return RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card=_decode_int_map_binary(previous_review_ids),
        previous_interval_days_by_card=_decode_int_map_binary(previous_intervals),
        review_count_by_card=_decode_int_map_binary(review_counts),
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=cast(str, history_hash),
        replay_key=replay_key,
    )


def _rwkv_state_cache_store_segment_chain(
    path: Path,
    store_generation: str,
    segment_id: int,
) -> list[int]:
    if not path.is_file():
        raise FileNotFoundError(path)
    chain: list[int] = []
    seen: set[int] = set()
    with _rwkv_state_cache_connection(path) as connection:
        schema_version = connection.execute("pragma user_version").fetchone()
        generation_row = connection.execute(
            "select value from store_metadata where key = 'generation'"
        ).fetchone()
        if schema_version != (
            _RWKV_STATE_CACHE_STORE_SCHEMA_VERSION,
        ) or generation_row != (store_generation,):
            raise ValueError("RWKV state-cache store identity mismatch")
        current_segment_id: int | None = segment_id
        while current_segment_id is not None:
            if current_segment_id in seen:
                raise ValueError("cyclic RWKV state-cache segment chain")
            seen.add(current_segment_id)
            row = connection.execute(
                "select parent_id from segments where id = ?",
                (current_segment_id,),
            ).fetchone()
            if row is None:
                raise ValueError("missing RWKV state-cache segment")
            parent_segment_id = row[0]
            if parent_segment_id is not None and not isinstance(
                parent_segment_id,
                int,
            ):
                raise ValueError("invalid RWKV state-cache parent segment")
            chain.append(current_segment_id)
            current_segment_id = parent_segment_id
    return chain


def _rwkv_state_cache_binary_location(
    reviewer: object,
) -> tuple[Path, dict[str, object]] | None:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    metadata = _read_rwkv_state_cache_metadata(reviewer)
    if metadata is None or metadata.get("version") != _RWKV_STATE_CACHE_VERSION:
        return None
    return cache_dir, metadata


def _read_rwkv_state_cache_legacy_json(
    reviewer: object,
) -> RwkvStoredStateCache | None:
    payload = _read_rwkv_state_cache_payload(reviewer)
    if payload is None:
        return None

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict) or not _rwkv_state_cache_metadata_usable(
        reviewer,
        metadata,
    ):
        return None

    try:
        return RwkvStoredStateCache(
            metadata={
                **metadata,
                "snapshotReviewId": metadata.get("lastReviewId"),
            },
            snapshot=_decode_rwkv_cache_snapshot(payload),
            history=RwkvHistoricalReviewInputs(
                reviews=[],
                review_ids=[],
                previous_review_id_by_card=_decode_int_map(
                    payload.get("previousReviewIdByCard")
                ),
                previous_interval_days_by_card=_decode_int_map(
                    payload.get("previousIntervalDaysByCard")
                ),
                review_count_by_card=_decode_int_map(payload.get("reviewCountByCard")),
                last_review_id=_int_value(metadata.get("lastReviewId")) or 0,
                review_count=_int_value(metadata.get("reviewCount")) or 0,
            ),
        )
    except Exception:
        logger.exception("failed to read legacy RWKV state cache")
        return None


def _read_rwkv_state_cache_payload(reviewer: object) -> dict[str, object] | None:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    path = cache_dir / _RWKV_STATE_CACHE_DATA_FILE
    try:
        return json.loads(gzip.decompress(path.read_bytes()).decode("utf8"))
    except FileNotFoundError:
        return None
    except Exception:
        logger.exception("failed to read RWKV state cache")
        return None


def _read_rwkv_state_cache_metadata(reviewer: object) -> dict[str, object] | None:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    path = cache_dir / _RWKV_STATE_CACHE_META_FILE
    try:
        value = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        return None
    except Exception:
        logger.exception("failed to read RWKV state cache metadata")
        return None

    return value if isinstance(value, dict) else None


def _rwkv_state_cache_ignored_review_ids(
    metadata: Mapping[str, object] | None,
) -> tuple[int, ...]:
    if metadata is None:
        return ()
    raw_review_ids = metadata.get(_RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY)
    if not isinstance(raw_review_ids, list):
        return ()
    return tuple(
        sorted(
            {
                review_id
                for review_id in raw_review_ids
                if isinstance(review_id, int)
                and not isinstance(review_id, bool)
                and review_id > 0
            }
        )
    )


def _rwkv_state_cache_metadata(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    snapshot_review_id: int,
    snapshot_history_hash: str | None = None,
    checkpoints: Sequence[RwkvStoredStateCheckpoint] = (),
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry] = (),
    base_metadata: Mapping[str, object] | None = None,
    state_store_generation: str | None = None,
    snapshot_segment_id: int | None = None,
) -> dict[str, object]:
    if checkpoints and checkpoint_entries:
        raise ValueError("RWKV checkpoint snapshots and entries are mutually exclusive")
    if not _rwkv_history_hash_is_valid(history.history_hash):
        raise ValueError("missing RWKV history identity")
    if not history.replay_key:
        raise ValueError("missing RWKV replay semantics identity")
    if snapshot_history_hash is None:
        if snapshot_review_id != history.last_review_id:
            raise ValueError("missing RWKV snapshot prefix identity")
        snapshot_history_hash = history.history_hash
    if not _rwkv_history_hash_is_valid(snapshot_history_hash):
        raise ValueError("invalid RWKV snapshot prefix identity")
    entries: list[_RwkvStateCacheCheckpointEntry]
    if checkpoints:
        entries = [
            _RwkvStateCacheCheckpointEntry(
                lastReviewId=checkpoint.history.last_review_id,
                reviewCount=checkpoint.history.review_count,
                historyHash=checkpoint.history.history_hash,
            )
            for checkpoint in checkpoints
        ]
    else:
        entries = list(checkpoint_entries)
    metadata = dict(
        base_metadata
        if base_metadata is not None
        else _rwkv_state_cache_metadata_base(reviewer)
    )
    metadata.update(
        {
            "snapshotReviewId": snapshot_review_id,
            "snapshotHistoryHash": snapshot_history_hash,
            "lastReviewId": history.last_review_id,
            "reviewCount": history.review_count,
            "historyHash": history.history_hash,
            "replayKey": history.replay_key,
        }
    )
    if state_store_generation is not None or snapshot_segment_id is not None:
        if not state_store_generation or snapshot_segment_id is None:
            raise ValueError("incomplete RWKV state-cache store identity")
        metadata.update(
            {
                "storage": _RWKV_STATE_CACHE_STORE_KIND,
                "storeGeneration": state_store_generation,
                "snapshotSegmentId": snapshot_segment_id,
            }
        )
    if entries:
        metadata["checkpoints"] = entries
    if history.ignored_review_ids:
        metadata[_RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY] = list(
            history.ignored_review_ids
        )
    else:
        metadata.pop(_RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY, None)
    return metadata


def _rwkv_state_cache_metadata_base(
    reviewer: object,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "version": _RWKV_STATE_CACHE_VERSION,
        "presetReplaySemantics": _RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "collection": _rwkv_collection_cache_key(reviewer),
        "model": _rwkv_model_cache_key(),
        "dynamicPresetReplay": _rwkv_dynamic_preset_replay_enabled_for_collection(
            reviewer
        ),
    }
    if (collection_mod := _rwkv_collection_modified(reviewer)) is not None:
        metadata[_RWKV_STATE_CACHE_COLLECTION_MOD_KEY] = collection_mod
    return metadata


def _refresh_rwkv_state_cache_collection_mod(
    reviewer: object,
    history: RwkvHistoricalReviewInputs | RwkvResidentStateIdentity,
) -> None:
    """Record the collection marker after confirming the cache history identity."""

    try:
        collection_mod = _rwkv_collection_modified(reviewer)
        if collection_mod is None:
            return
        metadata = _read_rwkv_state_cache_metadata(reviewer)
        if (
            metadata is None
            or metadata.get("version") != _RWKV_STATE_CACHE_VERSION
            or (_int_value(metadata.get("lastReviewId")) or 0) != history.last_review_id
            or (_int_value(metadata.get("reviewCount")) or 0) != history.review_count
            or metadata.get("historyHash") != history.history_hash
            or metadata.get("replayKey") != history.replay_key
            or metadata.get(_RWKV_STATE_CACHE_COLLECTION_MOD_KEY) == collection_mod
        ):
            return
        cache_dir = _rwkv_state_cache_dir(reviewer)
        if cache_dir is None:
            return
        updated = {
            **metadata,
            _RWKV_STATE_CACHE_COLLECTION_MOD_KEY: collection_mod,
        }
        _atomic_write(
            cache_dir / _RWKV_STATE_CACHE_META_FILE,
            json.dumps(updated, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        logger.debug("updated RWKV state cache collection marker")
    except Exception:
        logger.warning(
            "failed to update RWKV state cache collection marker",
            exc_info=True,
        )


def _rwkv_state_cache_checkpoint_entries(
    metadata: dict[str, object] | None,
) -> list[_RwkvStateCacheCheckpointEntry]:
    if not isinstance(metadata, dict):
        return []
    raw_entries = metadata.get("checkpoints")
    if not isinstance(raw_entries, list):
        return []

    entries: dict[int, _RwkvStateCacheCheckpointEntry] = {}
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            continue
        last_review_id = _int_value(raw_entry.get("lastReviewId"))
        review_count = _int_value(raw_entry.get("reviewCount"))
        history_hash = raw_entry.get("historyHash")
        segment_id = _int_value(raw_entry.get("segmentId"))
        if (
            last_review_id is None
            or last_review_id <= 0
            or review_count is None
            or review_count <= 0
            or not _rwkv_history_hash_is_valid(history_hash)
        ):
            continue
        entry: _RwkvStateCacheCheckpointEntry = {
            "lastReviewId": last_review_id,
            "reviewCount": review_count,
            "historyHash": history_hash,
        }
        if segment_id is not None and segment_id > 0:
            entry["segmentId"] = segment_id
        entries[last_review_id] = entry
    return [entries[review_id] for review_id in sorted(entries)]


def _rwkv_state_cache_checkpoint_path(
    cache_dir: Path,
    last_review_id: int,
) -> Path:
    return cache_dir / (
        f"{_RWKV_STATE_CACHE_CHECKPOINT_PREFIX}{last_review_id}"
        f"{_RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
    )


def _rwkv_state_cache_supported_format(metadata: dict[str, object]) -> bool:
    # Older versions could persist state that omitted synchronized reviews.
    # None of its stored prefixes is guaranteed complete, so rebuild from the
    # retained history once rather than continuing that divergent state.
    return metadata.get("version") in (
        _RWKV_STATE_CACHE_VERSION,
        _RWKV_STATE_CACHE_LEGACY_JSON_VERSION,
    ) and not _rwkv_state_cache_ignored_review_ids(metadata)


def _rwkv_state_cache_metadata_compatible(
    reviewer: object,
    metadata: dict[str, object],
    *,
    dynamic_preset_replay_enabled: bool | None = None,
    replay_key: str | None = None,
) -> bool:
    if not _rwkv_state_cache_supported_format(metadata):
        return False
    if metadata.get("presetReplaySemantics") != _RWKV_PRESET_REPLAY_SEMANTICS_VERSION:
        return False
    if metadata.get("collection") != _rwkv_collection_cache_key(reviewer):
        return False
    if not _rwkv_state_cache_model_usable(metadata.get("model")):
        return False
    if dynamic_preset_replay_enabled is None:
        dynamic_preset_replay_enabled = (
            _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer)
        )
    if (
        metadata.get("version") == _RWKV_STATE_CACHE_VERSION
        and metadata.get("dynamicPresetReplay") != dynamic_preset_replay_enabled
    ):
        return False
    if metadata.get("version") == _RWKV_STATE_CACHE_VERSION:
        if metadata.get("storage") not in (None, _RWKV_STATE_CACHE_STORE_KIND):
            return False
        if (
            not _rwkv_history_hash_is_valid(metadata.get("historyHash"))
            or not _rwkv_history_hash_is_valid(metadata.get("snapshotHistoryHash"))
            or not isinstance(metadata.get("replayKey"), str)
            or not metadata.get("replayKey")
        ):
            return False
        if replay_key is not None and metadata.get("replayKey") != replay_key:
            return False
        if metadata.get("storage") == _RWKV_STATE_CACHE_STORE_KIND and (
            not isinstance(metadata.get("storeGeneration"), str)
            or not metadata.get("storeGeneration")
            or (_int_value(metadata.get("snapshotSegmentId")) or 0) <= 0
        ):
            return False
    return True


def _rwkv_state_cache_metadata_usable(
    reviewer: object,
    metadata: dict[str, object],
    *,
    dynamic_preset_replay_enabled: bool | None = None,
    current_history: RwkvHistoricalReviewInputs | None = None,
    current_prefix_identities: Mapping[
        int,
        _RwkvHistoryPrefixIdentity,
    ]
    | None = None,
) -> bool:
    if current_history is None:
        try:
            current_history = _historical_rwkv_review_inputs(reviewer)
        except Exception:
            logger.debug(
                "failed to build current history for RWKV cache validation",
                exc_info=True,
            )
            return False
    if not current_history.ignored_review_ids and (
        ignored_review_ids := _rwkv_state_cache_ignored_review_ids(metadata)
    ):
        try:
            current_history = _historical_rwkv_review_inputs(
                reviewer,
                ignored_review_ids=frozenset(ignored_review_ids),
            )
        except Exception:
            return False
    if not _rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        replay_key=current_history.replay_key,
    ):
        return False
    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    history_hash = metadata.get("historyHash")
    if (
        last_review_id is None
        or review_count is None
        or not _rwkv_history_hash_is_valid(history_hash)
    ):
        return False

    identity = (
        current_prefix_identities.get(last_review_id)
        if current_prefix_identities is not None
        else _rwkv_history_prefix_identity(current_history, last_review_id)
    )
    return identity == _RwkvHistoryPrefixIdentity(
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=cast(str, history_hash),
    )


def _rwkv_state_cache_history_prefix_matches(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    current_history: RwkvHistoricalReviewInputs | None = None,
    current_prefix_identities: Mapping[
        int,
        _RwkvHistoryPrefixIdentity,
    ]
    | None = None,
) -> bool:
    if not _rwkv_history_hash_is_valid(history.history_hash) or not history.replay_key:
        return False
    if current_history is None:
        try:
            current_history = _historical_rwkv_review_inputs(reviewer)
        except Exception:
            logger.debug(
                "failed to build current history for RWKV prefix validation",
                exc_info=True,
            )
            return False
    if current_history.ignored_review_ids != history.ignored_review_ids:
        try:
            current_history = _historical_rwkv_review_inputs(
                reviewer,
                ignored_review_ids=frozenset(history.ignored_review_ids),
            )
        except Exception:
            return False
    if history.replay_key != current_history.replay_key:
        return False

    identity = (
        current_prefix_identities.get(history.last_review_id)
        if current_prefix_identities is not None
        else _rwkv_history_prefix_identity(
            current_history,
            history.last_review_id,
        )
    )
    return identity == _RwkvHistoryPrefixIdentity(
        last_review_id=history.last_review_id,
        review_count=history.review_count,
        history_hash=history.history_hash,
    )


def _rwkv_history_prefix_identity(
    history: RwkvHistoricalReviewInputs,
    last_review_id: int,
) -> _RwkvHistoryPrefixIdentity:
    return _rwkv_history_prefix_identities(history, [last_review_id])[last_review_id]


def _rwkv_history_prefix_identities(
    history: RwkvHistoricalReviewInputs,
    last_review_ids: Sequence[int],
) -> dict[int, _RwkvHistoryPrefixIdentity]:
    requested_ids = sorted(set(last_review_ids))
    if not requested_ids:
        return {}

    results: dict[int, _RwkvHistoryPrefixIdentity] = {}
    if history.last_review_id in requested_ids:
        results[history.last_review_id] = _RwkvHistoryPrefixIdentity(
            last_review_id=history.last_review_id,
            review_count=history.review_count,
            history_hash=history.history_hash,
        )
        requested_ids.remove(history.last_review_id)
    if not requested_ids:
        return results

    history_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    review_count = 0
    actual_last_review_id = 0
    next_requested_index = 0
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        while (
            next_requested_index < len(requested_ids)
            and requested_ids[next_requested_index] < review_id
        ):
            results[requested_ids[next_requested_index]] = _RwkvHistoryPrefixIdentity(
                last_review_id=actual_last_review_id,
                review_count=review_count,
                history_hash=history_hash,
            )
            next_requested_index += 1
        if next_requested_index == len(requested_ids):
            break
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )
        review_count += 1
        actual_last_review_id = review_id

    while next_requested_index < len(requested_ids):
        results[requested_ids[next_requested_index]] = _RwkvHistoryPrefixIdentity(
            last_review_id=actual_last_review_id,
            review_count=review_count,
            history_hash=history_hash,
        )
        next_requested_index += 1

    return results


def _rwkv_state_cache_dir(reviewer: object) -> Path | None:
    mw = getattr(reviewer, "mw", None)
    pm = getattr(mw, "pm", None)
    profile_folder = getattr(pm, "profileFolder", None)
    if not callable(profile_folder):
        return None

    return Path(profile_folder()) / _RWKV_STATE_CACHE_DIR


def _rwkv_collection_cache_key(reviewer: object) -> dict[str, object]:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    collection_created = scalar("select crt from col") if callable(scalar) else None
    collection_path = getattr(col, "path", "")
    return {
        "created": collection_created if isinstance(collection_created, int) else None,
        "path": hashlib.sha256(str(collection_path).encode("utf8")).hexdigest(),
    }


def _rwkv_collection_modified(reviewer: object) -> int | None:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    try:
        value = scalar("select mod from col") if callable(scalar) else None
    except Exception:
        logger.debug("failed to read RWKV collection modification marker")
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rwkv_state_cache_collection_unchanged(
    reviewer: object,
    metadata: Mapping[str, object],
) -> bool:
    cached_mod = _int_value(metadata.get(_RWKV_STATE_CACHE_COLLECTION_MOD_KEY))
    if cached_mod is None or cached_mod != _rwkv_collection_modified(reviewer):
        return False
    replay_key = metadata.get("replayKey")
    try:
        current_replay_key = _rwkv_replay_semantics_key(
            reviewer,
            first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
        )
    except Exception:
        logger.debug("failed to build RWKV replay key for collection marker")
        return False
    return isinstance(replay_key, str) and replay_key == current_replay_key


def _rwkv_model_cache_key() -> dict[str, object] | None:
    global _rwkv_model_cache_signature
    global _rwkv_model_cache_value

    model_path = _current_embedded_rwkv_model_path()
    if model_path is None:
        return None

    source = "custom" if os.environ.get("ANKI_RWKV_MODEL_PATH") else "embedded"
    with _rwkv_model_cache_lock:
        for _attempt in range(2):
            try:
                stat = model_path.stat()
            except OSError:
                return None
            signature = (
                source,
                str(model_path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
            if (
                signature == _rwkv_model_cache_signature
                and _rwkv_model_cache_value is not None
            ):
                return dict(_rwkv_model_cache_value)

            try:
                digest = _sha256_file(model_path)
                final_stat = model_path.stat()
            except OSError:
                return None
            final_signature = (
                source,
                str(model_path),
                final_stat.st_dev,
                final_stat.st_ino,
                final_stat.st_size,
                final_stat.st_mtime_ns,
                final_stat.st_ctime_ns,
            )
            if final_signature != signature:
                continue

            value: dict[str, object] = {
                "source": source,
                "name": model_path.name,
                "size": stat.st_size,
                "sha256": digest,
            }
            _rwkv_model_cache_signature = signature
            _rwkv_model_cache_value = value
            return dict(value)

    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_RWKV_MODEL_KEY_HASH_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _rwkv_state_cache_uses_current_model_key(metadata: dict[str, object]) -> bool:
    return (
        metadata.get("version") == _RWKV_STATE_CACHE_VERSION
        and metadata.get("model") == _rwkv_model_cache_key()
    )


def _rwkv_state_cache_model_usable(stored_model: object) -> bool:
    current_model = _rwkv_model_cache_key()
    return stored_model == current_model or _rwkv_legacy_embedded_model_key_matches(
        stored_model,
        current_model,
    )


def _rwkv_legacy_embedded_model_key_matches(
    stored_model: object,
    current_model: object,
) -> bool:
    if not isinstance(stored_model, dict) or not isinstance(current_model, dict):
        return False
    if current_model.get("source") != "embedded":
        return False

    stored_path = stored_model.get("path")
    if not isinstance(stored_path, str):
        return False
    if Path(stored_path).name != _EMBEDDED_RWKV_MODEL_FILENAME:
        return False
    if current_model.get("name") != _EMBEDDED_RWKV_MODEL_FILENAME:
        return False
    if _int_value(stored_model.get("mtimeNs")) is None:
        return False

    stored_size = _int_value(stored_model.get("size"))
    current_size = _int_value(current_model.get("size"))
    return stored_size is not None and stored_size == current_size


def _current_embedded_rwkv_model_path() -> Path | None:
    if os.environ.get("ANKI_RWKV_BENCHMARK_PATH"):
        return None

    model_path = os.environ.get("ANKI_RWKV_MODEL_PATH")
    return Path(model_path) if model_path else embedded_rwkv_model_path()


def _atomic_write_stream(
    path: Path,
    write: Callable[[_RwkvBinaryStream], None],
) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary_path = Path(file.name)
            write(file)
        _replace_rwkv_state_cache_file(temporary_path, path)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _replace_rwkv_state_cache_file(source: Path, destination: Path) -> None:
    for retry_index in range(len(_RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS) + 1):
        try:
            os.replace(source, destination)
            return
        except OSError as error:
            retryable = sys.platform == "win32" and (
                isinstance(error, PermissionError)
                or getattr(error, "winerror", None) in (5, 32, 33)
            )
            if not retryable or retry_index == len(
                _RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS
            ):
                raise
            delay = _RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS[retry_index]
            logger.warning(
                "RWKV state cache file replacement blocked; retrying: "
                "source=%s destination=%s attempt=%s delay=%.2f error=%s",
                source,
                destination,
                retry_index + 1,
                delay,
                error,
            )
            time.sleep(delay)


def _atomic_write(path: Path, data: bytes) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        file.write(data)

    _atomic_write_stream(path, write)


def _remove_rwkv_state_cache_store_files(path: Path) -> None:
    path.unlink(missing_ok=True)
    _remove_rwkv_state_cache_store_sidecar_files(path)


def _remove_rwkv_state_cache_store_sidecar_files(path: Path) -> None:
    for candidate in (
        Path(f"{path}-journal"),
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
    ):
        candidate.unlink(missing_ok=True)


def _atomic_write_rwkv_state_cache_snapshot(
    path: Path,
    *,
    metadata: dict[str, object],
    snapshot: RwkvBackendCacheSnapshot,
    history: RwkvHistoricalReviewInputs,
) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        _write_rwkv_state_cache_snapshot_file(
            file,
            metadata=metadata,
            snapshot=snapshot,
            history=history,
        )

    _atomic_write_stream(path, write)


def _atomic_write_rwkv_state_cache_snapshot_from_runtime(
    path: Path,
    *,
    metadata: dict[str, object],
    append_snapshot: Callable[[Path], None],
    history: RwkvHistoricalReviewInputs,
) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        _write_raw(file, _RWKV_STATE_CACHE_SNAPSHOT_MAGIC)
        _write_json(file, metadata)
        concrete_file = cast(Any, file)
        concrete_file.flush()
        append_snapshot(Path(concrete_file.name))
        concrete_file.seek(0, os.SEEK_END)
        _write_int_map(file, history.previous_review_id_by_card)
        _write_int_map(file, history.previous_interval_days_by_card)
        _write_int_map(file, history.review_count_by_card)

    _atomic_write_stream(path, write)


def _append_rwkv_delta_records(
    path: Path,
    review_ids: Sequence[int],
    reviews: Sequence[RwkvReviewInput],
) -> None:
    if len(review_ids) != len(reviews):
        raise ValueError("RWKV delta review id count mismatch")

    needs_header = not path.exists() or path.stat().st_size == 0
    with path.open("ab") as file:
        pending = bytearray()
        if needs_header:
            pending.extend(_RWKV_STATE_CACHE_DELTAS_MAGIC)
        for review_id, review in zip(review_ids, reviews):
            _write_rwkv_delta_record_frame(pending, review_id, review)
            if len(pending) >= _RWKV_STATE_CACHE_DELTA_WRITE_BUFFER_SIZE:
                file.write(pending)
                pending.clear()
        if pending:
            file.write(pending)
        file.flush()
        os.fsync(file.fileno())


def _read_rwkv_delta_records(
    path: Path,
    *,
    after_review_id: int,
    until_review_id: int,
) -> list[tuple[int, RwkvReviewInput]]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []

    reader = _RwkvBinaryReader(data)
    if (
        reader.bytes(len(_RWKV_STATE_CACHE_DELTAS_MAGIC))
        != _RWKV_STATE_CACHE_DELTAS_MAGIC
    ):
        raise ValueError("invalid RWKV state cache delta header")

    records: list[tuple[int, RwkvReviewInput]] = []
    while reader.remaining():
        if reader.remaining() < 8:
            break
        length = reader.u32()
        if reader.remaining() < length + 4:
            break
        payload = reader.bytes(length)
        checksum = reader.u32()
        if checksum != (zlib.crc32(payload) & 0xFFFFFFFF):
            raise ValueError("invalid RWKV state cache delta checksum")
        review_id, review_input = _decode_rwkv_delta_record(payload)
        if after_review_id < review_id <= until_review_id:
            # The record format (and the history hash over it) predates show
            # times; an answer's show time is its id minus its duration.
            if review_input.duration_millis is not None:
                review_input = replace(
                    review_input,
                    show_millis=review_id - review_input.duration_millis,
                )
            records.append((review_id, review_input))
    return records


def _rwkv_history_after_delta_reviews(
    base: RwkvHistoricalReviewInputs,
    delta_reviews: Sequence[tuple[int, RwkvReviewInput]],
) -> RwkvHistoricalReviewInputs:
    previous_ids = dict(base.previous_review_id_by_card)
    previous_intervals = dict(base.previous_interval_days_by_card)
    review_counts = dict(base.review_count_by_card)
    reviews: list[RwkvReviewInput] = []
    review_ids: list[int] = []
    last_review_id = base.last_review_id
    review_count = base.review_count
    history_hash = base.history_hash

    for review_id, review in delta_reviews:
        if review_id <= last_review_id:
            continue
        reviews.append(review)
        review_ids.append(review_id)
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        review_counts[card_id] = review_counts.get(card_id, 0) + 1
        last_review_id = max(last_review_id, review_id)
        review_count += 1
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

    return RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=last_review_id,
        review_count=review_count,
        deck_id=base.deck_id,
        history_hash=history_hash,
        replay_key=base.replay_key,
        ignored_review_ids=base.ignored_review_ids,
    )


def _rwkv_state_cache_metadata_matches_manifest(
    snapshot_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
) -> bool:
    snapshot_review_id = _int_value(manifest_metadata.get("snapshotReviewId"))
    return (
        _rwkv_state_cache_snapshot_metadata_matches_manifest(
            snapshot_metadata,
            manifest_metadata,
        )
        and _int_value(snapshot_metadata.get("lastReviewId")) == snapshot_review_id
        and snapshot_metadata.get("historyHash")
        == manifest_metadata.get("snapshotHistoryHash")
    )


def _rwkv_state_cache_checkpoint_metadata_matches_manifest(
    checkpoint_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
    checkpoint_entry: _RwkvStateCacheCheckpointEntry,
) -> bool:
    return (
        _rwkv_state_cache_snapshot_metadata_matches_manifest(
            checkpoint_metadata,
            manifest_metadata,
        )
        and _int_value(checkpoint_metadata.get("lastReviewId"))
        == checkpoint_entry["lastReviewId"]
        and _int_value(checkpoint_metadata.get("reviewCount"))
        == checkpoint_entry["reviewCount"]
        and checkpoint_metadata.get("historyHash") == checkpoint_entry["historyHash"]
    )


def _rwkv_state_cache_snapshot_metadata_matches_manifest(
    snapshot_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
) -> bool:
    return (
        snapshot_metadata.get("version") == _RWKV_STATE_CACHE_VERSION
        and snapshot_metadata.get("presetReplaySemantics")
        == manifest_metadata.get("presetReplaySemantics")
        and snapshot_metadata.get("collection") == manifest_metadata.get("collection")
        and snapshot_metadata.get("model") == manifest_metadata.get("model")
        and snapshot_metadata.get("dynamicPresetReplay")
        == manifest_metadata.get("dynamicPresetReplay")
        and snapshot_metadata.get("replayKey") == manifest_metadata.get("replayKey")
    )


def _replay_rwkv_cache_reviews(
    backend: object,
    warm_up: object,
    reviews: Sequence[RwkvReviewInput],
    *,
    progress: RwkvStateCacheProgressCallback | None,
    label: str,
    is_current: Callable[[], bool],
) -> None:
    if isinstance(backend, RwkvStatefulReviewerBackend):
        started_at = time.monotonic()

        def progress_reporter(replay_progress: RwkvWarmUpProgress) -> None:
            _require_reviewer_backend_warmup_current(is_current)
            _report_rwkv_review_replay_progress(
                progress,
                label=label,
                replay_progress=replay_progress,
                elapsed_seconds=time.monotonic() - started_at,
            )

        backend.warm_up(
            reviews,
            progress=progress_reporter,
        )
        return

    if callable(warm_up):
        _require_reviewer_backend_warmup_current(is_current)
        warm_up(reviews)


def _rwkv_history_stable_preset_ids(reviewer: object) -> dict[str, int]:
    stable_preset_ids: dict[str, int] = {}
    overlay = _fsrs_preset_overlay_config(reviewer)
    if overlay is not None:
        for key in ("presets", "rules", "simulator_rules"):
            items = overlay.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                preset_id = (
                    item.get("id" if key == "presets" else "preset_id")
                    if isinstance(item, dict)
                    else None
                )
                if isinstance(preset_id, str) and preset_id:
                    stable_preset_ids[preset_id] = _stable_preset_id(preset_id)
    return stable_preset_ids


def _rwkv_first_review_uses_creation_by_config_id(reviewer: object) -> dict[int, bool]:
    # Both native validation and preparation need Python's effective policy,
    # including legacy settings absent from Rust's structured deck config.
    return {
        config_id: uses_creation
        for config_id, uses_creation in _rwkv_first_review_elapsed_config_key(reviewer)
        if isinstance(config_id, int) and isinstance(uses_creation, bool)
    }


def _rwkv_historical_review_fingerprint(
    reviewer: object,
    *,
    ignored_review_ids: Sequence[int] = (),
    expected_identity: _RwkvHistoryPrefixIdentity | None = None,
) -> _RwkvHistoricalReviewFingerprint | None:
    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    fingerprint = getattr(backend, "rwkv_historical_review_fingerprint", None)
    if not callable(fingerprint):
        return None

    start = time.monotonic()
    try:
        response = fingerprint(
            ignored_review_ids=ignored_review_ids,
            dynamic_preset_replay=(
                _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer)
            ),
            stable_preset_ids=_rwkv_history_stable_preset_ids(reviewer),
            first_review_uses_creation_by_config_id=(
                _rwkv_first_review_uses_creation_by_config_id(reviewer)
            ),
            expected_identity=(
                scheduler_pb2.RwkvHistoricalReviewIdentity(
                    last_review_id=expected_identity.last_review_id,
                    review_count=expected_identity.review_count,
                    history_hash=expected_identity.history_hash,
                )
                if expected_identity is not None
                else None
            ),
        )
    except Exception:
        logger.debug(
            "Rust RWKV historical fingerprint unavailable",
            exc_info=True,
        )
        return None

    last_review_id = getattr(response, "last_review_id", None)
    review_count = getattr(response, "review_count", None)
    history_hash = getattr(response, "history_hash", None)
    queried_review_count = getattr(response, "queried_review_count", None)
    history_is_valid = getattr(
        response,
        "history_is_valid",
        None,
    )
    history_prefix_is_valid = getattr(response, "history_prefix_is_valid", False)
    if not (
        isinstance(last_review_id, int)
        and not isinstance(last_review_id, bool)
        and last_review_id >= 0
        and isinstance(review_count, int)
        and not isinstance(review_count, bool)
        and review_count >= 0
        and _rwkv_history_hash_is_valid(history_hash)
        and isinstance(queried_review_count, int)
        and not isinstance(queried_review_count, bool)
        and queried_review_count >= 0
        and isinstance(history_is_valid, bool)
        and isinstance(history_prefix_is_valid, bool)
    ):
        return None
    active_ignored_review_ids = tuple(
        sorted(
            {
                review_id
                for value in getattr(response, "active_ignored_review_ids", ())
                if (review_id := _valid_card_id(value)) is not None
            }
        )
    )
    logger.debug(
        "Rust RWKV historical fingerprint built: reviews=%s elapsed_ms=%.1f",
        queried_review_count,
        (time.monotonic() - start) * 1000,
    )
    return _RwkvHistoricalReviewFingerprint(
        identity=_RwkvHistoryPrefixIdentity(
            last_review_id=last_review_id,
            review_count=review_count,
            history_hash=cast(str, history_hash),
        ),
        active_ignored_review_ids=active_ignored_review_ids,
        queried_review_count=queried_review_count,
        history_is_valid=history_is_valid,
        history_prefix_is_valid=history_prefix_is_valid,
    )


def _historical_rwkv_review_inputs(  # noqa: PLR0913
    reviewer: object,
    *,
    after_review_id: int | None = None,
    deck_id: int | None = None,
    progress: RwkvStateCacheProgressCallback | None = None,
    previous_review_id_by_card: dict[int, int] | None = None,
    previous_interval_days_by_card: dict[int, int] | None = None,
    review_count_by_card: dict[int, int] | None = None,
    previous_history_hash: str | None = None,
    previous_replay_key: str | None = None,
    first_review_elapsed_source: RwkvFirstReviewElapsedSource = RwkvFirstReviewElapsedSource.DECK_CONFIG,
    ignored_review_ids: AbstractSet[int] = frozenset(),
    prepare_recovery_checkpoint: bool = False,
    native_replay: bool = False,
) -> RwkvHistoricalReviewInputs:
    """Build replay inputs for the canonical history, or its suffix.

    With `after_review_id` and the previous per-card maps, only the reviews
    after that id are returned. The history through that id must still match
    those maps and `ignored_review_ids`, so only the cards reviewed since are
    read.
    """
    start = time.monotonic()
    requested_deck_id = deck_id
    previous_ids = dict(previous_review_id_by_card or {})
    previous_intervals = dict(previous_interval_days_by_card or {})
    review_counts = dict(review_count_by_card or {})
    replay_key = _rwkv_replay_semantics_key(
        reviewer,
        first_review_elapsed_source=first_review_elapsed_source,
    )
    if previous_replay_key and previous_replay_key != replay_key:
        raise ValueError("RWKV replay semantics changed during incremental replay")
    if previous_history_hash is not None and not _rwkv_history_hash_is_valid(
        previous_history_hash
    ):
        raise ValueError("invalid previous RWKV history identity")

    # Full collection rebuilds share Rust's canonical fingerprint traversal.
    # Keep scoped/suffix replay here: it consumes caller-supplied prefix maps.
    if all(
        value is None
        for value in (
            after_review_id,
            deck_id,
            previous_review_id_by_card,
            previous_interval_days_by_card,
            review_count_by_card,
            previous_history_hash,
        )
    ):
        backend = getattr(_collection(reviewer), "_backend", None)
        build_history = getattr(backend, "rwkv_historical_review_inputs", None)
        if callable(build_history):
            from aqt.rwkv_history import full_review_inputs

            native_history = full_review_inputs(
                reviewer,
                build_history,
                replay_key=replay_key,
                first_review_elapsed_source=first_review_elapsed_source,
                ignored_review_ids=ignored_review_ids,
                prepare_recovery_checkpoint=prepare_recovery_checkpoint,
                native_replay=native_replay,
                build_raw=getattr(backend, "rwkv_historical_review_inputs_raw", None),
                progress=progress,
            )
            if native_history is not None:
                return native_history
    history_hash = (
        previous_history_hash
        if previous_history_hash is not None
        else _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    )

    have_previous_state = all(
        value is not None
        for value in (
            previous_review_id_by_card,
            previous_interval_days_by_card,
            review_count_by_card,
        )
    )
    suffix_card_ids: list[int] | None = None
    if after_review_id is not None and have_previous_state:
        incremental_rows = _historical_rwkv_review_rows(
            reviewer,
            after_review_id=after_review_id,
            deck_id=deck_id,
        )
        if not incremental_rows:
            review_count = sum(review_counts.values())
            logger.debug(
                "RWKV historical review inputs unchanged: "
                "last_review_id=%s review_count=%s deck_id=%s elapsed_ms=%.1f",
                after_review_id,
                review_count,
                requested_deck_id,
                (time.monotonic() - start) * 1000,
            )
            return RwkvHistoricalReviewInputs(
                reviews=[],
                review_ids=[],
                previous_review_id_by_card=previous_ids,
                previous_interval_days_by_card=previous_intervals,
                review_count_by_card=review_counts,
                last_review_id=after_review_id,
                review_count=review_count,
                deck_id=requested_deck_id,
                history_hash=history_hash,
                replay_key=replay_key,
                ignored_review_ids=tuple(sorted(ignored_review_ids)),
            )
        suffix_card_ids = _historical_rwkv_review_card_ids(incremental_rows)

    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if not isinstance(days_elapsed, int) or not isinstance(next_day_at, int):
        return RwkvHistoricalReviewInputs(
            reviews=[],
            review_ids=[],
            previous_review_id_by_card=previous_ids,
            previous_interval_days_by_card=previous_intervals,
            review_count_by_card=review_counts,
            last_review_id=after_review_id or 0,
            review_count=sum(review_counts.values()),
            deck_id=requested_deck_id,
            history_hash=history_hash,
            replay_key=replay_key,
        )

    rows_start = time.monotonic()
    raw_rows, active_ignored_review_ids = _historical_rwkv_replay_rows(
        reviewer,
        deck_id=deck_id,
        card_ids=suffix_card_ids,
        ignored_review_ids=ignored_review_ids,
    )
    retained_start_by_card = _benchmark_retained_historical_review_starts(
        raw_rows,
    )
    recovery_cutoff_review_id = (
        _historical_rwkv_recovery_cutoff(
            raw_rows, retained_start_by_card, after_review_id
        )
        if prepare_recovery_checkpoint
        else None
    )

    def retained_rows() -> Iterator[tuple[int, Sequence[object], int]]:
        for index, row in enumerate(raw_rows):
            historical_state = _benchmark_retained_historical_review_state(
                index,
                row,
                retained_start_by_card,
            )
            if historical_state is None:
                continue
            if after_review_id is not None and (
                not isinstance(row[0], int) or row[0] <= after_review_id
            ):
                continue
            yield index, row, historical_state

    row_count = sum(1 for _ in retained_rows())
    rows_elapsed_ms = (time.monotonic() - rows_start) * 1000
    dynamic_preset_replay = _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer)
    historical_preset_rules_start = time.monotonic()
    historical_preset_rules = (
        _historical_preset_rules(reviewer) if dynamic_preset_replay else []
    )
    historical_preset_rules_elapsed_ms = (
        time.monotonic() - historical_preset_rules_start
    ) * 1000
    deck_config_start = time.monotonic()
    deck_configs_by_deck_id = _historical_deck_configs_by_deck_id(
        reviewer,
        (row for _index, row, _state in retained_rows()),
    )
    deck_config_elapsed_ms = (time.monotonic() - deck_config_start) * 1000
    preset_start = time.monotonic()
    preset_id_by_card = _historical_deck_config_ids_by_card(
        reviewer,
        (row for _index, row, _state in retained_rows()),
        deck_configs_by_deck_id=deck_configs_by_deck_id,
    )
    preset_id_by_card.update(
        _resolved_fsrs_preset_ids(
            reviewer,
            _historical_rwkv_review_card_ids(
                row for _index, row, _state in retained_rows()
            ),
        )
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000
    reviews: list[RwkvReviewInput] = []
    review_ids: list[int] = []
    last_review_id = after_review_id or 0
    retained_review_count = 0
    review_count = 0
    historical_preset_rule_matches = 0
    prepared_checkpoint_histories: dict[int, RwkvHistoricalReviewInputs] = {}
    prepare_started_at = time.monotonic()
    prepare_report_every = _rwkv_warmup_progress_interval(row_count)
    _report_rwkv_review_input_prepare_progress(
        progress,
        processed=0,
        total=row_count,
        started_at=prepare_started_at,
    )

    prepared_row_count = 0
    for raw_row_index, row in enumerate(raw_rows):
        historical_state = _benchmark_retained_historical_review_state(
            raw_row_index,
            row,
            retained_start_by_card,
        )
        if historical_state is None:
            raw_rows[raw_row_index] = ()
            continue
        review_id_value = row[0] if row else None
        if isinstance(review_id_value, int):
            retained_review_count += 1
            if review_id_value <= last_review_id:
                review_count = retained_review_count
        if after_review_id is not None and (
            not isinstance(review_id_value, int) or review_id_value <= after_review_id
        ):
            raw_rows[raw_row_index] = ()
            continue
        prepared_row_count += 1
        raw_rows[raw_row_index] = ()
        if len(row) < 9:
            continue
        (
            review_id,
            card_id,
            note_id,
            row_deck_id,
            ease,
            duration_millis,
            review_kind,
            interval_days,
            ease_factor,
        ) = row[:9]
        if not (
            isinstance(review_id, int)
            and isinstance(card_id, int)
            and isinstance(note_id, int)
            and isinstance(row_deck_id, int)
            and isinstance(ease, int)
            and isinstance(duration_millis, int)
            and isinstance(review_kind, int)
            and isinstance(interval_days, int)
            and isinstance(ease_factor, int)
        ):
            continue

        if (
            recovery_cutoff_review_id is not None
            and review_id > recovery_cutoff_review_id
            and reviews
            and not prepared_checkpoint_histories
        ):
            checkpoint_review_count = len(reviews)
            prepared_checkpoint_histories[checkpoint_review_count] = (
                RwkvHistoricalReviewInputs(
                    reviews=[],
                    review_ids=[],
                    previous_review_id_by_card=dict(previous_ids),
                    previous_interval_days_by_card=dict(previous_intervals),
                    review_count_by_card=dict(review_counts),
                    last_review_id=review_ids[-1],
                    review_count=checkpoint_review_count,
                    deck_id=requested_deck_id,
                    history_hash=history_hash,
                    replay_key=replay_key,
                    ignored_review_ids=active_ignored_review_ids,
                )
            )

        day_offset = _historical_review_day_offset(
            review_id,
            days_elapsed=days_elapsed,
            next_day_at=next_day_at,
        )
        previous_review_id = previous_ids.get(card_id)
        if previous_review_id is not None:
            elapsed_seconds = max(0, (review_id - previous_review_id) // 1000)
            elapsed_days = max(
                0,
                day_offset
                - _historical_review_day_offset(
                    previous_review_id,
                    days_elapsed=days_elapsed,
                    next_day_at=next_day_at,
                ),
            )
        else:
            deck_config = deck_configs_by_deck_id.get(row_deck_id)
            elapsed_source = first_review_elapsed_source
            if elapsed_source == RwkvFirstReviewElapsedSource.DECK_CONFIG:
                elapsed_source = (
                    RwkvFirstReviewElapsedSource.CARD_CREATION
                    if isinstance(deck_config, dict)
                    and _rwkv_review_first_review_elapsed_from_card_creation(
                        deck_config
                    )
                    else RwkvFirstReviewElapsedSource.MISSING
                )
            elapsed_seconds = (
                max(0, (review_id - card_id) // 1000)
                if elapsed_source == RwkvFirstReviewElapsedSource.CARD_CREATION
                and historical_state == int(RwkvReviewState.LEARN_START)
                else -1
            )
            elapsed_days = elapsed_seconds // 86_400 if elapsed_seconds >= 0 else -1
        review_count_so_far = review_counts.get(card_id, 0)
        historical_interval_days = previous_intervals.get(card_id, 0)
        historical_preset_id = _historical_preset_id_for_review(
            historical_preset_rules,
            card_id=card_id,
            interval_days=historical_interval_days,
            review_count=review_count_so_far,
        )
        if historical_preset_id is not None:
            base_preset_id: int | str | None = historical_preset_id
            historical_preset_rule_matches += 1
        else:
            base_preset_id = preset_id_by_card[card_id]
        preset_id = (
            _stable_preset_id(str(base_preset_id))
            if base_preset_id is not None
            else None
        )
        previous_ids[card_id] = review_id
        previous_intervals[card_id] = interval_days
        review_counts[card_id] = review_count_so_far + 1
        last_review_id = max(last_review_id, review_id)
        review_count = retained_review_count

        state_kind, normal_state_kind = _historical_review_state_kinds(review_kind)
        review_input = RwkvReviewInput(
            identity=RwkvReviewIdentity(
                card_id=card_id,
                note_id=note_id,
                deck_id=row_deck_id,
                preset_id=preset_id,
            ),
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
            show_millis=(
                review_id - duration_millis if duration_millis is not None else None
            ),
        )
        review_ids.append(review_id)
        reviews.append(review_input)
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review_input,
        )
        if (
            prepared_row_count == row_count
            or prepared_row_count % prepare_report_every == 0
        ):
            _report_rwkv_review_input_prepare_progress(
                progress,
                processed=prepared_row_count,
                total=row_count,
                started_at=prepare_started_at,
            )
    if suffix_card_ids is not None:
        # Cards without new reviews were not read; the prefix counts them.
        review_count = sum(review_counts.values())
    logger.debug(
        "RWKV historical review inputs built: rows=%s reviews=%s "
        "dynamic_preset_replay=%s historical_preset_rules=%s "
        "historical_preset_rule_matches=%s "
        "rows_elapsed_ms=%.1f historical_preset_rules_elapsed_ms=%.1f "
        "deck_config_elapsed_ms=%.1f "
        "preset_elapsed_ms=%.1f elapsed_ms=%.1f "
        "deck_id=%s",
        row_count,
        len(reviews),
        dynamic_preset_replay,
        len(historical_preset_rules),
        historical_preset_rule_matches,
        rows_elapsed_ms,
        historical_preset_rules_elapsed_ms,
        deck_config_elapsed_ms,
        preset_elapsed_ms,
        (time.monotonic() - start) * 1000,
        requested_deck_id,
    )
    return RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=last_review_id,
        review_count=review_count,
        deck_id=requested_deck_id,
        history_hash=history_hash,
        replay_key=replay_key,
        ignored_review_ids=active_ignored_review_ids,
        prepared_checkpoint_histories=prepared_checkpoint_histories,
    )


def _historical_rwkv_replay_rows(
    reviewer: object,
    *,
    deck_id: int | None,
    card_ids: Sequence[int] | None,
    ignored_review_ids: AbstractSet[int],
) -> tuple[list[Sequence[object]], tuple[int, ...]]:
    """Load history rows without ignored reviews, and the ignored ids found.

    Rows restricted to `card_ids` continue a known history prefix, which holds
    the ignored reviews of the other cards, so all ignored ids stay active.
    """

    raw_rows = list(
        _historical_rwkv_review_rows(
            reviewer, deck_id=deck_id, card_ids=card_ids, exclude_new=True
        )
    )
    active_ignored_review_ids = tuple(
        sorted(
            ignored_review_ids
            if card_ids is not None
            else {
                review_id
                for row in raw_rows
                if row
                and isinstance((review_id := row[0]), int)
                and review_id in ignored_review_ids
            }
        )
    )
    active_ignored_review_id_set = set(active_ignored_review_ids)
    return [
        row
        for row in raw_rows
        if not (
            row and isinstance(row[0], int) and row[0] in active_ignored_review_id_set
        )
    ], active_ignored_review_ids


def _pending_rwkv_learning_restarts(
    reviewer: object,
    *,
    ignored_review_ids: Iterable[int] = (),
    card_ids: Sequence[int] | None = None,
) -> dict[int, int]:
    """Find new cards that still have an unrecorded history reset."""

    db = getattr(_collection(reviewer), "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return {}
    if card_ids is not None and not card_ids:
        return {}
    card_clause = f"and c.id in {ids2str(card_ids)}" if card_ids is not None else ""
    ignored_ids = sorted(set(ignored_review_ids))
    ignored_clause = (
        f"and latest.id not in {ids2str(ignored_ids)}" if ignored_ids else ""
    )
    try:
        rows = all_rows(
            f"""
select c.id, r.id
from cards c
join revlog r on r.id = (
  select latest.id from revlog latest
  where latest.cid = c.id
    and {_rwkv_historical_answer_sql_condition("latest")}
    and latest.id > coalesce((select max(id) from revlog where cid = c.id and type = 4 and ease = 0 and factor = 0), 0)
    and latest.id > ({_rwkv_history_reset_after_sql()})
    {ignored_clause}
  order by latest.id desc limit 1
)
where c.type = 0
  {card_clause}
"""
        )
        return {int(card_id): int(review_id) for card_id, review_id in rows}
    except Exception:
        logger.debug(
            "failed to prepare RWKV learning restart boundaries", exc_info=True
        )
        return {}


def _report_rwkv_review_input_prepare_progress(
    progress: RwkvStateCacheProgressCallback | None,
    *,
    processed: int,
    total: int,
    started_at: float,
) -> None:
    if progress is None:
        return

    replay_progress = RwkvWarmUpProgress(
        processed_reviews=processed,
        total_reviews=total,
    )
    _report_rwkv_state_cache_progress(
        progress,
        _rwkv_replay_progress_label(
            "Preparing RWKV review inputs",
            replay_progress,
            elapsed_seconds=time.monotonic() - started_at,
        ),
        min(processed, total),
        total,
    )


def _historical_deck_configs_by_deck_id(
    reviewer: object,
    rows: Iterable[Sequence[object]],
) -> dict[int, object | None]:
    deck_ids = sorted(
        {
            deck_id
            for row in rows
            if len(row) >= 4
            and isinstance((deck_id := row[3]), int)
            and not isinstance(deck_id, bool)
        }
    )
    return {
        deck_id: _deck_config_for_deck_id(reviewer, deck_id) for deck_id in deck_ids
    }


def _historical_deck_config_ids_by_card(
    reviewer: object,
    rows: Iterable[Sequence[object]],
    *,
    deck_configs_by_deck_id: Mapping[int, object | None] | None = None,
) -> dict[int, int | str | None]:
    preset_ids: dict[int, int | str | None] = {}
    deck_config_ids: dict[int, int | None] = {}
    for row in rows:
        if len(row) < 4:
            continue
        card_id = row[1]
        deck_id = row[3]
        if not isinstance(card_id, int) or not isinstance(deck_id, int):
            continue
        if deck_id not in deck_config_ids:
            deck_config = (
                deck_configs_by_deck_id[deck_id]
                if deck_configs_by_deck_id is not None
                and deck_id in deck_configs_by_deck_id
                else _deck_config_for_deck_id(reviewer, deck_id)
            )
            config_id = deck_config.get("id") if isinstance(deck_config, dict) else None
            deck_config_ids[deck_id] = config_id if isinstance(config_id, int) else None
        preset_ids.setdefault(card_id, deck_config_ids[deck_id])
    return preset_ids


def _historical_preset_rules(
    reviewer: object,
    *,
    card_id: int | None = None,
) -> list[RwkvHistoricalPresetRule]:
    overlay = _fsrs_preset_overlay_config(reviewer)
    if overlay is None:
        return []

    simulator_rules = overlay.get("simulator_rules")
    if not isinstance(simulator_rules, list):
        return []

    rules: list[RwkvHistoricalPresetRule] = []
    for raw_rule in simulator_rules:
        if not isinstance(raw_rule, dict):
            continue
        preset_id = raw_rule.get("preset_id")
        if not isinstance(preset_id, str) or not preset_id:
            continue

        search = raw_rule.get("search")
        search_text = (
            search.strip() if isinstance(search, str) and search.strip() else None
        )
        card_ids = _historical_preset_rule_card_ids(
            reviewer, search_text, card_id=card_id
        )
        if search_text is not None and card_ids is None:
            continue

        min_reps = _int_value(raw_rule.get("min_reps"))
        max_reps = _int_value(raw_rule.get("max_reps"))
        min_interval_days = _float_value(raw_rule.get("min_interval_days"))
        max_interval_days = _float_value(raw_rule.get("max_interval_days"))
        if (
            min_reps is None
            and max_reps is None
            and min_interval_days is None
            and max_interval_days is None
        ):
            continue

        rules.append(
            RwkvHistoricalPresetRule(
                preset_id=preset_id,
                search=search_text,
                card_ids=card_ids,
                min_reps=min_reps,
                max_reps=max_reps,
                min_interval_days=min_interval_days,
                max_interval_days=max_interval_days,
            )
        )

    return rules


def _fsrs_preset_overlay_config(reviewer: object) -> dict[str, object] | None:
    col = _collection(reviewer)
    get_config = getattr(col, "get_config", None)
    if not callable(get_config):
        return None

    try:
        overlay = get_config(_FSRS_PRESET_OVERLAY_CONFIG_KEY)
    except Exception:
        logger.debug("failed to read FSRS preset overlay for RWKV historical replay")
        return None

    return overlay if isinstance(overlay, dict) else None


def _historical_preset_rule_card_ids(
    reviewer: object,
    search: str | None,
    *,
    card_id: int | None = None,
) -> frozenset[int] | None:
    if search is None:
        return None

    col = _collection(reviewer)
    find_cards = getattr(col, "find_cards", None)
    if not callable(find_cards):
        return None

    try:
        card_ids = find_cards(
            f"({search}) cid:{card_id}" if card_id is not None else search,
            order=False,
        )
    except Exception:
        logger.debug(
            "failed to evaluate RWKV historical preset rule search: search=%r",
            search,
        )
        return None

    return frozenset(card_id for card_id in card_ids if isinstance(card_id, int))


def _historical_rwkv_review_rows(
    reviewer: object,
    *,
    after_review_id: int | None = None,
    deck_id: int | None = None,
    card_ids: Sequence[int] | None = None,
    limit: int | None = None,
    exclude_new: bool = False,
) -> list[Sequence[object]]:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return []

    if after_review_id is not None:
        after_clause = "and r.id > ?1"
        # Only cards reviewed after the boundary can return rows, so read the
        # reset markers of those cards instead of grouping the whole revlog
        # (~90 ms on 228K reviews, even when one review was appended).
        reset_card_clause = "cid in (select cid from revlog where id > ?1) and "
    else:
        after_clause = ""
        reset_card_clause = ""
    deck_ids = _deck_tree_ids(reviewer, deck_id)
    effective_deck_sql = "(case when c.odid != 0 then c.odid else c.did end)"
    deck_clause = f"and {effective_deck_sql} in {ids2str(deck_ids)}" if deck_ids else ""
    if card_ids is not None:
        valid_card_ids = [
            card_id
            for value in card_ids
            if (card_id := _valid_card_id(value)) is not None
        ]
        if not valid_card_ids:
            return []
        card_clause = f"and r.cid in {ids2str(valid_card_ids)}"
        reset_card_clause += f"cid in {ids2str(valid_card_ids)} and "
    else:
        card_clause = ""
    limit_clause = f"limit {max(0, limit)}" if limit is not None else ""
    new_clause = "and c.type != 0" if exclude_new else ""
    # Start with SELECT so DBProxy treats this history read as read-only and
    # preserves Anki's undo history.
    sql = f"""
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
left join (
  select cid, max(id) as reset_id
  from revlog
  where {reset_card_clause}type = 4 and ease = 0 and factor = 0
  group by cid
) resets on resets.cid = r.cid
where {_rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce(resets.reset_id, 0)
  and r.id > ({_rwkv_history_reset_after_sql()})
  {new_clause}
  {after_clause}
  {deck_clause}
  {card_clause}
order by r.id, r.cid
{limit_clause}
"""
    start = time.monotonic()
    logger.debug(
        "RWKV historical review rows query started: after_review_id=%s deck_id=%s",
        after_review_id,
        deck_id,
    )
    if after_review_id is not None:
        rows = all_rows(sql, after_review_id)
    else:
        rows = all_rows(sql)

    logger.debug(
        "RWKV historical review rows query finished: rows=%s elapsed_ms=%.1f",
        len(rows),
        (time.monotonic() - start) * 1000,
    )
    return rows


def _rwkv_grade_now_review_rows(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    after_review_id: int,
) -> list[Sequence[object]]:
    col = _collection(reviewer)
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


def _historical_rwkv_review_count_through(
    reviewer: object,
    last_review_id: int,
    *,
    deck_id: int | None = None,
) -> int:
    backend = getattr(_collection(reviewer), "_backend", None)
    count = getattr(backend, "rwkv_historical_review_count", None)
    if not callable(count):
        return 0
    return count(
        last_review_id=last_review_id, deck_ids=_deck_tree_ids(reviewer, deck_id)
    )


def _deck_tree_ids(reviewer: object, deck_id: int | None) -> list[int]:
    if deck_id is None:
        return []

    col = _collection(reviewer)
    decks = getattr(col, "decks", None)
    deck_and_child_ids = getattr(decks, "deck_and_child_ids", None)
    if not callable(deck_and_child_ids):
        return [deck_id]

    try:
        deck_ids = deck_and_child_ids(deck_id)
    except Exception:
        logger.debug("failed to read deck tree for RWKV historical replay")
        return [deck_id]

    valid_ids = [
        int(value)
        for value in deck_ids
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    return valid_ids or [deck_id]


def _rwkv_review_config_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewEnabled", "rwkv_review_enabled"
    )
    if isinstance(value, bool):
        return value

    return False


def _rwkv_review_enforce_grade_order_config(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_enforce_grade_order")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewEnforceGradeOrder",
        "rwkv_review_enforce_grade_order",
    )
    return value if isinstance(value, bool) else True


def _rwkv_review_config_active(deck_config: dict[str, object]) -> bool:
    return _rwkv_review_config_enabled(
        deck_config
    ) or _rwkv_review_instant_order_enabled(deck_config)


def _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer: object) -> bool:
    return _rwkv_collection_config_state(reviewer).dynamic_preset_replay_enabled


def _rwkv_first_review_elapsed_config_key(
    reviewer: object,
) -> list[list[object]]:
    col = _collection(reviewer)
    decks = getattr(col, "decks", None)
    all_config = getattr(decks, "all_config", None)
    if not callable(all_config):
        return []

    try:
        configs = all_config()
    except Exception:
        logger.debug("failed to read deck configs for RWKV first review elapsed")
        return []

    key: list[list[object]] = []
    for index, config in enumerate(configs):
        if not isinstance(config, dict):
            continue
        config_id = config.get("id")
        key.append(
            [
                config_id if isinstance(config_id, int) else f"index:{index}",
                _rwkv_review_first_review_elapsed_from_card_creation(config),
            ]
        )

    return sorted(key, key=lambda item: str(item[0]))


def _rwkv_model() -> str:
    # Keep cache identity and background jobs on the current resident backend.
    return _rwkv_runtime_models().model


def _rwkv_instant_model() -> str | None:
    """RWKV-Instant's model running beside the main model, if any."""
    return _rwkv_runtime_models().instant_model


def _rwkv_runtime_models() -> RwkvRuntimeModels:
    model = getattr(_reviewer_backend, "model_name", None)
    if isinstance(model, str):
        instant_model = getattr(_reviewer_backend, "instant_model_name", None)
        return RwkvRuntimeModels(
            model, instant_model if isinstance(instant_model, str) else None
        )
    from aqt import mw

    return _rwkv_runtime_models_for_profile(mw)


def _rwkv_runtime_models_for_profile(
    mw: object, *, profile: Mapping[str, object] | None = None
) -> RwkvRuntimeModels:
    """The runtime models for the open profile and the schedulers its presets use.

    Read when the backend is created. Saving a different model configuration
    can replace the backend; a preset enabling RWKV-Curve can also do so.
    """
    from aqt.rwkv_model import (
        curve_model_for_choice,
        model_for_profile,
        runtime_models,
        single_model_for_profile,
    )

    if profile is None:
        profile = getattr(getattr(mw, "pm", None), "profile", None)
    model = model_for_profile(profile)
    if os.environ.get("ANKI_RWKV_MODEL_PATH"):
        # A custom checkpoint serves both schedulers, in place of the
        # choice's full model (a size's two-head model).
        return RwkvRuntimeModels(curve_model_for_choice(model))
    config_state = _rwkv_collection_config_state(SimpleNamespace(mw=mw))
    return runtime_models(
        model,
        instant_used=config_state.instant_enabled,
        curve_used=config_state.curve_enabled,
        single_model=single_model_for_profile(profile),
    )


def _rwkv_runtime_has_curve() -> bool:
    """Whether the runtime has a trained curve (not an instant-only model alone).

    Without one there are no RWKV curve recall, intervals, S90 or workload
    simulations. RWKV-Instant still predicts recall, button probabilities
    and answer time. Due dates come from the presets' FSRS fallback.
    """
    return _rwkv_runtime_models().curve_model is not None


def rwkv_workload_simulation_available() -> bool:
    """Whether Deck Options can run an RWKV workload simulation."""
    return _rwkv_runtime_has_curve()


class RwkvWorkloadUnavailableError(ValueError):
    """An RWKV workload simulation on a runtime without RWKV-Curve's model."""


def _require_rwkv_workload_curve() -> None:
    if not _rwkv_runtime_has_curve():
        from aqt.utils import tr

        raise RwkvWorkloadUnavailableError(tr.deck_config_rwkv_workload_needs_curve())


def refresh_rwkv_runtime_models_after_preset_change(mw: object) -> bool:
    """Drop an instant-only runtime once a preset uses RWKV-Curve.

    A size's Instant-Only model alone has no curve, so
    an RWKV-Curve preset (as scheduler or as RWKV-Instant's fallback) saved
    while it runs would otherwise get FSRS intervals until the next profile
    open. The next backend use creates the runtime the profile now needs
    (the pair, or the size's two-head model alone with the opt-out), whose
    replay key differs, so state rebuilds once. Other preset scheduler changes
    wait for the next profile open. Returns whether the backend was dropped.
    """
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    with _reviewer_backend_state_lock:
        backend = _reviewer_backend
    if not isinstance(backend, EmbeddedRwkvReviewerBackend):
        return False
    instant_model = getattr(backend, "instant_model_name", None)
    resident = RwkvRuntimeModels(
        backend.model_name,
        instant_model if isinstance(instant_model, str) else None,
    )
    if resident.curve_model is not None:
        return False
    if not _rwkv_collection_config_state(SimpleNamespace(mw=mw)).curve_enabled:
        return False
    if _rwkv_runtime_models_for_profile(mw).curve_model is None:
        return False
    with _reviewer_backend_state_lock:
        if _reviewer_backend is not backend:
            return False
        set_reviewer_backend(None)
    logger.info(
        "RWKV runtime reopened with a curve model: a preset now uses RWKV-Curve"
    )
    return True


def _rwkv_state_precision() -> str:
    # Background jobs share the running backend's precision until it is replaced.
    precision = getattr(_reviewer_backend, "state_precision", None)
    if isinstance(precision, str):
        return precision
    from aqt import mw
    from aqt.rwkv_precision import state_precision_for_profile

    return state_precision_for_profile(
        getattr(getattr(mw, "pm", None), "profile", None)
    )


def _rwkv_replay_semantics_key(
    reviewer: object,
    *,
    first_review_elapsed_source: RwkvFirstReviewElapsedSource,
) -> str:
    dynamic_preset_replay = _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer)
    runtime_models = _rwkv_runtime_models()
    payload: dict[str, object] = {
        "version": _RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "statePrecision": _rwkv_state_precision(),
        "model": runtime_models.model,
        "firstReviewElapsedSource": first_review_elapsed_source.value,
        "dynamicPresetReplay": dynamic_preset_replay,
        "presetOverlay": (
            _fsrs_preset_overlay_config(reviewer) if dynamic_preset_replay else None
        ),
    }
    if runtime_models.instant_model is not None:
        # Paired states hold both models' states: never reuse single ones.
        payload["instantModel"] = runtime_models.instant_model
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf8")
    return hashlib.sha256(encoded).hexdigest()


def _rwkv_review_dynamic_preset_replay(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_dynamic_preset_replay")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewDynamicPresetReplay",
        "rwkv_review_dynamic_preset_replay",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_first_review_elapsed_from_card_creation(
    _deck_config: dict[str, object],
) -> bool:
    # Retain legacy storage, but creation time is now always used for queries.
    return True


def _new_gather_uses_retrievability(deck_config: dict[str, object]) -> bool:
    value = deck_config.get(
        "newCardGatherPriority",
        deck_config.get("new_card_gather_priority"),
    )
    return value in (
        _NEW_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY,
        _NEW_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY,
    )


def _search_text_explicitly_includes_new_cards(search: str) -> bool:
    return re.search(r"(?<![-\w:])is:new(?![\w:])", search, re.IGNORECASE) is not None


def _rwkv_review_batch_size(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_batch_size")
        if _valid_rwkv_review_batch_size(value):
            return cast(int, value)

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewBatchSize", "rwkv_review_batch_size"
    )
    if _valid_rwkv_review_batch_size(value):
        return cast(int, value)

    return _DEFAULT_RWKV_REVIEW_BATCH_SIZE


def _rwkv_review_refresh_interval(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_refresh_interval")
        if _valid_rwkv_review_refresh_interval(value):
            return cast(int, value)

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewRefreshInterval", "rwkv_review_refresh_interval"
    )
    if _valid_rwkv_review_refresh_interval(value):
        return cast(int, value)

    return _DEFAULT_RWKV_REVIEW_REFRESH_INTERVAL


def _rwkv_review_refresh_on_exit(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_refresh_on_exit")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewRefreshOnExit", "rwkv_review_refresh_on_exit"
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_instant_order_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_instant_order_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewInstantOrderEnabled",
        "rwkv_review_instant_order_enabled",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_candidate_refresh_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_candidate_refresh_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewCandidateRefreshEnabled",
        "rwkv_review_candidate_refresh_enabled",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_precompute_next_card(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_precompute_next_card")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewPrecomputeNextCard",
        "rwkv_review_precompute_next_card",
    )
    return value if isinstance(value, bool) else False


def _rwkv_config_direct_value(
    deck_config: dict[str, object],
    camel_key: str,
    snake_key: str,
) -> object | None:
    return deck_config.get(camel_key, deck_config.get(snake_key))


def _valid_rwkv_review_batch_size(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and _MIN_RWKV_REVIEW_BATCH_SIZE <= value <= _MAX_RWKV_REVIEW_BATCH_SIZE
    )


def _valid_rwkv_review_refresh_interval(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and _MIN_RWKV_REVIEW_REFRESH_INTERVAL
        <= value
        <= _MAX_RWKV_REVIEW_REFRESH_INTERVAL
    )


def _rwkv_existing_other_config_key(root: Mapping[str, object]) -> str | None:
    if isinstance(root.get("jschoreels.rwkv"), dict):
        return "jschoreels.rwkv"
    if isinstance(root.get("jschoreels.fsrs"), dict):
        return "jschoreels.fsrs"
    return None


def _rwkv_other_config(deck_config: dict[str, object]) -> dict[str, object] | None:
    direct = deck_config.get("jschoreels.rwkv", deck_config.get("jschoreels.fsrs"))
    if isinstance(direct, dict):
        return direct

    other = deck_config.get("other")
    if isinstance(other, dict):
        root = other
    elif isinstance(other, (bytes, bytearray)):
        root = _json_object_from_text(other.decode("utf8", errors="ignore"))
    elif isinstance(other, str):
        root = _json_object_from_text(other)
    else:
        return None

    value = root.get("jschoreels.rwkv", root.get("jschoreels.fsrs"))
    return value if isinstance(value, dict) else None


def _json_object_from_text(text: str) -> dict[str, object] | None:
    try:
        value = json.loads(text)
    except Exception:
        return None

    return value if isinstance(value, dict) else None


def _current_deck_id(reviewer: object) -> int | None:
    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    decks = getattr(col, "decks", None)
    get_current_id = getattr(decks, "get_current_id", None)
    if not callable(get_current_id):
        return None

    try:
        deck_id = get_current_id()
    except Exception:
        logger.debug("failed to read current deck for RWKV queue ordering")
        return None

    return deck_id if isinstance(deck_id, int) else None


def _collection(reviewer: object) -> object | None:
    mw = getattr(reviewer, "mw", None)
    return getattr(mw, "col", None)


def _reviewer_scoped_to_collection(
    reviewer: object,
    collection: object | None,
) -> object:
    """Keep request construction pinned to the collection captured by async work."""

    if collection is None or _collection(reviewer) is collection:
        return reviewer

    original_mw = getattr(reviewer, "mw", None)
    scoped_reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=collection,
            reviewer=getattr(original_mw, "reviewer", None),
        )
    )
    answered_ids = getattr(reviewer, "_answeredIds", None)
    if isinstance(answered_ids, list):
        scoped_reviewer._answeredIds = answered_ids
    return scoped_reviewer


def _rwkv_collection_identity_is_current(
    *,
    collection_owner: object | None,
    collection: object | None,
    collection_backend: object | None,
) -> bool:
    if collection_owner is None:
        return True
    if getattr(collection_owner, "col", None) is not collection:
        return False
    if collection is None:
        return collection_backend is None
    return getattr(collection, "_backend", None) is collection_backend


def _rwkv_review_collection_key(
    reviewer: object,
) -> RwkvReviewQueueCollectionKey | None:
    col = _collection(reviewer)
    if col is None:
        return None

    return (id(col), id(getattr(col, "_backend", None)))


def _clear_rwkv_review_queue_score_cache() -> None:
    _rwkv_review_queue_score_maps.clear()
    _rwkv_review_queue_target_maps.clear()
    _rwkv_review_queue_score_generations.clear()
    _rwkv_review_queue_score_config_keys.clear()
    _clear_rwkv_stats_result_memo()


def _ensure_rwkv_review_collection_scope(
    reviewer: object,
) -> RwkvReviewQueueCollectionKey | None:
    global _rwkv_review_queue_collection_key

    collection_key = _rwkv_review_collection_key(reviewer)
    if collection_key is None:
        return None

    if _rwkv_review_queue_collection_key is None:
        _rwkv_review_queue_collection_key = collection_key
    elif _rwkv_review_queue_collection_key != collection_key:
        logger.debug(
            "RWKV queue collection changed; clearing transient caches: "
            "previous=%s current=%s",
            _rwkv_review_queue_collection_key,
            collection_key,
        )
        _clear_rwkv_review_queue_score_cache()
        _rwkv_review_input_batch_module_cache.clear()
        _cached_rwkv_queue_input.cache_clear()
        _rwkv_review_queue_collection_key = collection_key

    return collection_key


def _rwkv_review_deck_scope_key(
    reviewer: object,
    deck_id: int,
) -> tuple[int, ...]:
    col = _collection(reviewer)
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
    col = _collection(reviewer)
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
    selected_deck_id = _current_deck_id(reviewer)
    if selected_deck_id is None:
        return None

    collection_key = _ensure_rwkv_review_collection_scope(reviewer)
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    next_day_at = getattr(timing, "next_day_at", None)
    if (
        collection_key is None
        or not isinstance(days_elapsed, int)
        or not isinstance(next_day_at, int)
    ):
        return None

    with _reviewer_backend_state_lock:
        dynamic_desired_retention_generation = _dynamic_desired_retention_generation
        study_queue_generation = _rwkv_study_queue_generation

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


def _rwkv_review_queue_context_epochs_are_current(
    context: RwkvReviewQueueContext | _ReviewerBackendPredictionStateToken,
) -> bool:
    """Validate queue-wide epochs while the caller holds the state lock."""

    return (
        context.dynamic_desired_retention_generation
        == _dynamic_desired_retention_generation
        and context.study_queue_generation == _rwkv_study_queue_generation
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


def _invalidate_rwkv_review_input_caches(mw: object) -> int:
    global _dynamic_desired_retention_generation

    with _reviewer_backend_state_lock:
        _dynamic_desired_retention_generation += 1
        generation = _dynamic_desired_retention_generation
    _clear_rwkv_review_queue_score_cache()
    _rwkv_review_input_batch_module_cache.clear()
    with _rwkv_score_prewarm_lock:
        _rwkv_score_prewarm_in_flight.clear()

    reviewer = SimpleNamespace(mw=mw)
    _clear_rwkv_review_queue_scores(reviewer)
    active_reviewer = getattr(mw, "reviewer", None)
    if active_reviewer is not None:
        setattr(
            active_reviewer,
            _RWKV_REVIEW_QUEUE_REFRESH_REQUIRED_ATTR,
            generation,
        )
    clear_deck_browser_rwkv_count_scores(mw)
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

    _clear_rwkv_stats_result_memo()
    reviewer = SimpleNamespace(mw=mw)
    reconciled_change = _take_reconciled_collection_change(reviewer)
    if reconciled_change is not None:
        _preserve_reconciled_non_queue_collection_change(
            reviewer,
            reconciled_change,
            reason="collection content mutation",
        )
        return

    changed_card_ids = _collection_content_change_card_ids(reviewer, initiator)
    if _fsrs_preset_overlay_has_routing_rules(reviewer) and not (
        changed_card_ids
        and _changed_cards_keep_rwkv_preset_routing(reviewer, changed_card_ids)
    ):
        fsrs_preset_resolution_did_change(mw)
        _invalidate_rwkv_review_input_caches(mw)
        return

    generation = _invalidate_rwkv_review_input_caches(mw)
    _refresh_ready_rwkv_state_cache_collection_mod(reviewer)
    logger.debug(
        "RWKV resident state retained after collection content mutation: "
        "cards=%s generation=%s",
        len(changed_card_ids),
        generation,
    )


def _fsrs_preset_overlay_has_routing_rules(reviewer: object) -> bool:
    return _fsrs_preset_overlay_routing_rules_active(
        reviewer,
        unavailable=True,
        reason="collection content mutation",
    )


def _fsrs_preset_overlay_has_known_routing_rules(reviewer: object) -> bool:
    """Return true only when the collection explicitly reports routing rules."""

    return _fsrs_preset_overlay_routing_rules_active(
        reviewer,
        unavailable=False,
        reason="review answer",
    )


def _fsrs_preset_overlay_routing_rules_active(
    reviewer: object,
    *,
    unavailable: bool,
    reason: str,
) -> bool:
    col = _collection(reviewer)
    get_config = getattr(col, "get_config", None)
    if not callable(get_config):
        return unavailable

    try:
        overlay = get_config(_FSRS_PRESET_OVERLAY_CONFIG_KEY)
    except Exception:
        logger.debug(
            "failed to inspect FSRS preset overlay after %s",
            reason,
            exc_info=True,
        )
        return unavailable

    if not isinstance(overlay, dict):
        return False
    return any(
        isinstance(rules, list) and bool(rules)
        for rules in (
            overlay.get("rules"),
            overlay.get("simulator_rules"),
        )
    )


def _collection_content_change_card_ids(
    reviewer: object,
    initiator: object | None,
) -> tuple[int, ...]:
    nested_editor = getattr(initiator, "editor", None)
    card = getattr(initiator, "card", None)
    if card is None:
        card = getattr(nested_editor, "card", None)
    card_id = _valid_card_id(getattr(card, "id", None))
    note_id = _valid_card_id(getattr(initiator, "nid", None))
    if note_id is None:
        note_id = _valid_card_id(getattr(nested_editor, "nid", None))
    if note_id is None:
        note = getattr(initiator, "note", None)
        if note is None:
            note = getattr(nested_editor, "note", None)
        note_id = _valid_card_id(getattr(note, "id", None))

    if note_id is None:
        return (card_id,) if card_id is not None else ()

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return ()

    try:
        card_ids = [
            valid_card_id
            for value in list_rows("select id from cards where nid = ?", note_id)
            if (valid_card_id := _valid_card_id(value)) is not None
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
    historical_card_ids = _historical_rwkv_card_ids(reviewer, card_ids)
    if historical_card_ids is None:
        return False

    cache = _resolved_preset_id_cache.get(_preset_id_cache_key(reviewer), {})
    if any(card_id not in cache for card_id in historical_card_ids):
        return False
    previous_preset_ids = {card_id: cache[card_id] for card_id in historical_card_ids}

    current_preset_ids = _refresh_resolved_fsrs_preset_ids(reviewer, card_ids)
    return all(
        current_preset_ids.get(card_id) == previous_preset_id
        for card_id, previous_preset_id in previous_preset_ids.items()
    )


def _historical_rwkv_card_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> set[int] | None:
    if not card_ids:
        return set()

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return None

    try:
        values = list_rows(
            f"""
select distinct r.cid
from revlog r
left join cards c on c.id = r.cid
left join (
  select cid, max(id) as reset_id
  from revlog
  where cid in {ids2str(card_ids)}
    and type = 4 and ease = 0 and factor = 0
  group by cid
) resets on resets.cid = r.cid
where r.cid in {ids2str(card_ids)}
  and {_rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce(resets.reset_id, 0)
  and r.id > ({_rwkv_history_reset_after_sql()})
  and (c.id is null or c.type != 0)
"""
        )
    except Exception:
        logger.debug(
            "failed to resolve changed cards with RWKV history",
            exc_info=True,
        )
        return None

    return {
        card_id for value in values if (card_id := _valid_card_id(value)) is not None
    }


def fsrs_preset_resolution_did_change(mw: object) -> None:
    """Discard resident state and preset assignments after collection changes."""

    _clear_rwkv_stats_result_memo()
    reviewer = SimpleNamespace(mw=mw)
    reconciled_change = _take_reconciled_collection_change(reviewer)
    if reconciled_change is not None:
        _preserve_reconciled_non_queue_collection_change(
            reviewer,
            reconciled_change,
            reason="collection routing mutation",
        )
        return

    _invalidate_reviewer_backend_state(
        reviewer,
        reason="collection routing mutation",
        keep_revalidation_candidate=True,
    )
    _invalidate_resolved_preset_id_cache(reviewer)


def _prune_removed_cards_from_review_queue_scores(
    reviewer: object,
    removed_card_ids: tuple[int, ...],
) -> bool:
    """Keep installed queue scores after a reconciled removal of cards.

    The resident state is unchanged by the removal, so every other card's
    score is still current and only the removed cards' scores are dropped
    instead of rescoring the whole deck.
    """

    global _rwkv_study_queue_generation

    start = time.monotonic()
    deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        return False
    scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if scores is None:
        return False
    targets = _rwkv_review_queue_target_map_for_deck(reviewer, deck_id) or {}
    removed = set(removed_card_ids)

    with _reviewer_backend_state_lock:
        fresh_for_backend_state = (
            _rwkv_review_queue_score_generations.get(deck_id)
            == _reviewer_backend_state_generation()
        )
        # Stale in-flight scoring must not reinstall removed cards.
        _rwkv_study_queue_generation += 1
        generation = _rwkv_study_queue_generation
    with _rwkv_score_prewarm_lock:
        _rwkv_score_prewarm_in_flight.clear()

    retained_scores = sorted(
        (card_id, score) for card_id, score in scores.items() if card_id not in removed
    )
    if not _set_rwkv_review_queue_scores(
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

    _invalidate_resolved_preset_id_cache(reviewer, card_ids=removed_card_ids)
    clear_deck_browser_rwkv_count_scores(getattr(reviewer, "mw", None))
    _refresh_ready_rwkv_state_cache_collection_mod(reviewer)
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
        _invalidate_resolved_preset_id_cache(reviewer)
    _refresh_ready_rwkv_state_cache_collection_mod(reviewer)
    logger.debug(
        "RWKV resident state retained after reconciled %s: generation=%s",
        reason,
        generation,
    )


def _refresh_ready_rwkv_state_cache_collection_mod(reviewer: object) -> None:
    resident_identity = _rwkv_ready_state_cache_history_identity(reviewer)
    if resident_identity is not None:
        _refresh_rwkv_state_cache_collection_mod(reviewer, resident_identity)


def study_queues_did_change(
    mw: object,
    initiator: object | None,
    changes: collection_pb2.OpChanges | None = None,
) -> None:
    """Discard RWKV queue work after a non-answer study-queue mutation."""

    global _rwkv_study_queue_generation

    # Undo does not bump the collection modification time used by its key.
    _clear_rwkv_stats_result_memo()
    reviewer = getattr(mw, "reviewer", None)
    if reviewer is not None:
        setattr(reviewer, _RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, False)
    if reviewer is not None and (
        initiator is reviewer or _consume_reviewer_handled_study_queue_change(reviewer)
    ):
        return

    transient_reviewer = SimpleNamespace(mw=mw)
    reconciled_change = _take_reconciled_collection_change(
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
            setattr(reviewer, _RWKV_REVIEW_QUEUE_SCORES_PRUNED_ATTR, True)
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
            _clear_rwkv_review_queue_scores(transient_reviewer)
        except Exception:
            logger.exception(
                "failed to clear RWKV queue scores after queue-only mutation"
            )
        _refresh_ready_rwkv_state_cache_collection_mod(transient_reviewer)
    else:
        _invalidate_reviewer_backend_state(
            transient_reviewer,
            reason="study queue mutation",
            keep_revalidation_candidate=True,
        )
    with _reviewer_backend_state_lock:
        _rwkv_study_queue_generation += 1
        generation = _rwkv_study_queue_generation
    _clear_rwkv_review_queue_score_cache()
    _rwkv_review_input_batch_module_cache.clear()
    with _rwkv_score_prewarm_lock:
        _rwkv_score_prewarm_in_flight.clear()

    _invalidate_resolved_preset_id_cache(transient_reviewer)
    clear_deck_browser_rwkv_count_scores(mw)
    _trace_resident_state_invalidated(
        "study queue caches",
        generation=generation,
        initiator=type(initiator).__name__ if initiator is not None else None,
        resident_state_preserved=bool(resident_state_preserved),
        mutation_reconciled=mutation_reconciled,
        changes=(
            [field.name for field, value in changes.ListFields() if value is True]
            if changes is not None
            else None
        ),
    )
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "RWKV study queue caches invalidated: generation=%s initiator=%s "
            "resident_state_preserved=%s mutation_reconciled=%s changes=%s",
            generation,
            type(initiator).__name__ if initiator is not None else None,
            resident_state_preserved,
            mutation_reconciled,
            (
                [field.name for field, value in changes.ListFields() if value is True]
                if changes is not None
                else None
            ),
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

    col = _collection(reviewer)
    if len(current_desired_retentions) == 1:
        info_for_card = _dynamic_desired_retention_api_function(
            "effective_desired_retention_info"
        )
        get_card = getattr(col, "get_card", None)
        if info_for_card is not None and callable(get_card):
            card_id, current_target = next(iter(current_desired_retentions.items()))
            try:
                card = get_card(card_id)
                if _card_id(card) == card_id:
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
        if _card_id(card) == card_id:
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
        [card_id for card in cards if (card_id := _card_id(card)) is not None],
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


def _candidate_refreshed_rwkv_review_queue_scores_for_deck(
    *,
    reviewer: object,
    deck_id: int,
    deck_config: dict[str, object],
    batch_size: int,
) -> tuple[list[tuple[int, float]], dict[int, float], int, int] | None:
    if not _rwkv_review_candidate_refresh_enabled(deck_config):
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
    if review_order == _REVIEW_ORDER_RETRIEVABILITY_DESCENDING:
        return sorted(scores, key=lambda card: (-scores[card], card))[:limit]
    if review_order == _REVIEW_ORDER_RELATIVE_OVERDUENESS:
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
        review_order == _REVIEW_ORDER_RETRIEVABILITY_ASCENDING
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
    answered_count = len(_session_answered_ids(reviewer))
    refresh_round = answered_count // _rwkv_review_refresh_interval(deck_config)
    card_ids = _rwkv_review_candidate_refresh_card_ids(
        deck_config, scores, targets, limit=limit, refresh_round=refresh_round
    )
    current_card_id = _card_id(getattr(reviewer, "card", None))
    if current_card_id is not None:
        card_ids.append(current_card_id)
    return list(
        dict.fromkeys(
            card_id for card_id in card_ids if _valid_card_id(card_id) is not None
        )
    )


def _candidate_refreshed_rwkv_review_queue_async_work(
    *,
    reviewer: object,
    deck_id: int,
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
) -> RwkvReviewQueueOrderAsyncWork | None:
    if not _rwkv_review_candidate_refresh_enabled(deck_config):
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

    timing = _timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return None

    input_build = _rwkv_review_input_batches_for_ids(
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
    raise_on_busy: bool = False,
) -> RwkvReviewQueueOrderAsyncWork | None:
    collection_owner = getattr(reviewer, "mw", None)
    collection = _collection(reviewer)
    collection_backend = getattr(collection, "_backend", None)
    if context.collection_key != (id(collection), id(collection_backend)):
        return None

    dynamic_dr_start = time.perf_counter()
    input_build = _resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    rwkv_trace.annotate_add("dynamic_dr_ms", rwkv_trace.ms_since(dynamic_dr_start))
    inputs_by_card_id = tuple(_rwkv_review_input_build_inputs(input_build))
    indexed_inputs = [
        (index, review_input)
        for index, (_, review_input) in enumerate(inputs_by_card_id)
    ]
    with _try_reviewer_backend_prediction_access(
        expected_backend=expected_backend,
        expected_backend_assignment_generation=backend_assignment_generation,
        expected_state_generation=state_generation,
        wait_for_access=wait_for_backend,
        raise_on_busy=raise_on_busy,
    ) as backend:
        if backend is None:
            logger.debug(
                "RWKV async %s work preparation skipped: backend busy or stale",
                reason,
            )
            return None
        resident_state_token = _reviewer_backend_resident_state_token(
            reviewer,
            backend,
        )
        if (
            callable(getattr(backend, "warm_up", None))
            and _reviewer_backend_warmup_key(reviewer) is not None
            and resident_state_token is None
        ):
            logger.debug(
                "RWKV async %s work preparation skipped: resident state changed",
                reason,
            )
            return None
        resident_cached = _cached_retrievability_inputs_from_warm_up(
            indexed_inputs,
            backend=backend,
        )
        if resident_cached is not None:
            predictions, resident_inputs_by_index, cache_hits = resident_cached
            requests_by_index: Sequence[RwkvReviewPredictionRequestByIndex] = []
        else:
            cached = _cached_review_input_predictions_for_inputs(
                indexed_inputs,
                backend=backend,
            )
            if cached is None:
                return None
            predictions, requests_by_index, cache_hits = cached
            resident_inputs_by_index = []
        if not _reviewer_backend_prediction_access_is_current(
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
    if not _reviewer_backend_accepts_review_inputs():
        return None

    start = time.monotonic()
    input_build = _rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=batch_size,
        include_new_cards=include_new_cards,
    )
    if input_build is None:
        return None

    input_build = _resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    score_start = time.monotonic()
    scores: list[tuple[int, float]] = []
    for input_batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        input_scores = _rwkv_review_scores_for_inputs(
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
    timing = _timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return RwkvReviewQueueScoreResult(scores=[])

    use_input_scoring = _reviewer_backend_accepts_review_inputs()
    if use_input_scoring:
        input_build = _rwkv_review_input_batches_for_ids(
            reviewer=reviewer,
            card_ids=card_ids,
            timing=timing,
            reason="review queue",
            include_suspended_review=False,
            supported_state_filter=True,
            batch_size_override=batch_size,
        )
        if input_build is not None:
            input_build = _resolve_dynamic_desired_retentions_for_input_build(
                reviewer,
                input_build,
            )
            score_start = time.monotonic()
            scores: list[tuple[int, float]] = []
            for (
                input_batch_size,
                batch_inputs_by_card_id,
            ) in input_build.inputs_by_batch_size.items():
                input_scores = _rwkv_review_scores_for_inputs(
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
                    target_retentions_by_card_id=_rwkv_review_input_build_target_retentions_by_card_id(
                        input_build
                    ),
                )

    inputs_by_card_id: list[tuple[int, RwkvReviewInput]] = []
    candidates: list[RwkvReviewCandidate] = []
    deck_configs: dict[int, dict[str, object] | None] = {}
    loaded_cards = _rwkv_cards_for_ids(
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
        state_fields = _rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=False,
        )
        if state_fields[0] is _UNSUPPORTED_RWKV_STATE:
            continue
        cards_with_state += 1

        deck_id = card.current_deck_id()
        if deck_id not in deck_configs:
            deck_config = _deck_config_for_deck_id(reviewer, deck_id)
            deck_configs[deck_id] = (
                deck_config
                if isinstance(deck_config, dict)
                and _rwkv_review_config_active(deck_config)
                else None
            )

        deck_config = deck_configs[deck_id]
        if deck_config is None:
            continue
        if _rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = _rwkv_state_fields_for_stats_graph_card(
                card,
                timing,
                include_suspended_review=False,
                first_review_elapsed_from_card_creation=True,
            )
        eligible_cards.append((card, deck_config, state_fields))

    preset_ids_by_card = _resolved_fsrs_preset_ids(
        reviewer,
        [card.id for card, _, _ in eligible_cards],
    )
    for card, deck_config, state_fields in eligible_cards:
        if use_input_scoring:
            review_input = _rwkv_review_input_for_stats_graph_card(
                card=card,
                deck_config=deck_config,
                timing=timing,
                resolved_preset_id=preset_ids_by_card.get(card.id),
                state_fields=state_fields,
            )
            if review_input is not None:
                inputs_by_card_id.append((card.id, review_input))
            continue

        states = _stats_graph_scheduling_states(card, timing)
        if states is None:
            continue
        candidates.append(
            RwkvReviewCandidate(
                reviewer=_stats_graph_reviewer_context(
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
        _resolve_dynamic_desired_retentions_for_inputs(
            reviewer,
            inputs_by_card_id,
        )
    )
    scores = (
        _rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
        )
        if use_input_scoring
        else None
    )
    if scores is None:
        scores = _rwkv_review_scores_for_candidates(candidates, batch_size=batch_size)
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
        target_retentions_by_card_id=_rwkv_review_input_target_retentions_by_card_id(
            inputs_by_card_id
        ),
    )


def _rwkv_stats_graph_prebuilt_input_scores(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    include_new_cards: bool,
    timing: object,
    start: float,
    use_input_scoring: bool,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> tuple[list[tuple[int, float]] | None, bool]:
    if not use_input_scoring:
        return None, False

    input_build = _rwkv_review_input_batches_for_ids(
        reviewer=reviewer,
        card_ids=card_ids,
        timing=timing,
        reason="stats graph",
        include_suspended_review=True,
        supported_state_filter=True,
        include_new_cards=include_new_cards,
    )
    if input_build is None:
        return None, True

    input_scores_accum: list[tuple[int, float]] = []
    queue_score_cache = _fresh_rwkv_review_queue_score_map(reviewer)
    queue_score_hits = 0
    score_start = time.monotonic()
    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        cached_scores, inputs_by_card_id = _split_rwkv_queue_score_hits(
            inputs_by_card_id,
            queue_score_cache,
        )
        queue_score_hits += len(cached_scores)
        input_scores_accum.extend(cached_scores)
        if not inputs_by_card_id:
            continue

        input_scores = _rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
            state_token=state_token,
        )
        if input_scores is None:
            return None, False
        input_scores_accum.extend(input_scores)

    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    logger.debug(
        "RWKV stats graph inputs scored: card_ids=%s loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s "
        "enabled=%s scored=%s queue_score_hits=%s deck_configs=%s batches=%s "
        "preset_elapsed_ms=%.1f load_elapsed_ms=%.1f "
        "candidate_elapsed_ms=%.1f score_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        len(card_ids),
        input_build.parsed_cards,
        input_build.parsed_cards - input_build.cards_with_state,
        input_build.cards_with_state,
        input_build.disabled_config_cards,
        input_build.eligible_cards,
        len(input_scores_accum),
        queue_score_hits,
        input_build.deck_configs,
        {
            batch_size: len(inputs_by_card_id)
            for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items()
        },
        input_build.preset_elapsed_ms,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return input_scores_accum, True


def _rwkv_stats_graph_scores(
    *,
    reviewer: object,
    card_ids: Sequence[int],
    include_new_cards: bool = False,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[tuple[int, float]]:
    start = time.monotonic()
    timing = _timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return []

    use_input_scoring = _reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    )
    input_scores, use_input_scoring = _rwkv_stats_graph_prebuilt_input_scores(
        reviewer=reviewer,
        card_ids=card_ids,
        include_new_cards=include_new_cards,
        timing=timing,
        start=start,
        use_input_scoring=use_input_scoring,
        state_token=state_token,
    )
    if input_scores is not None:
        return input_scores

    deck_configs: dict[int, dict[str, object] | None] = {}
    candidates_by_batch_size: dict[int, list[RwkvReviewCandidate]] = {}
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    preset_elapsed_ms = 0.0
    load_start = time.monotonic()
    loaded_cards = _stats_graph_cards_for_ids(reviewer, card_ids)
    load_elapsed_ms = (time.monotonic() - load_start) * 1000
    candidate_start = time.monotonic()
    unsupported_state_cards = 0
    disabled_config_cards = 0
    cards_with_state = 0
    eligible_cards: list[
        tuple[
            RwkvStatsGraphCard,
            dict[str, object],
            tuple[object, str | None, int | None, int | None],
            int,
        ]
    ] = []
    for card in loaded_cards:
        state_fields = _rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=True,
        )
        if state_fields[0] is _UNSUPPORTED_RWKV_STATE:
            unsupported_state_cards += 1
            continue
        cards_with_state += 1

        deck_id = card.current_deck_id()
        if deck_id not in deck_configs:
            deck_config = _deck_config_for_deck_id(reviewer, deck_id)
            deck_configs[deck_id] = (
                deck_config
                if isinstance(deck_config, dict)
                and _rwkv_review_config_active(deck_config)
                else None
            )

        deck_config = deck_configs[deck_id]
        if deck_config is None:
            disabled_config_cards += 1
            continue

        if _rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = _rwkv_state_fields_for_stats_graph_card(
                card,
                timing,
                include_suspended_review=True,
                first_review_elapsed_from_card_creation=True,
            )
        batch_size = _rwkv_review_batch_size(deck_config)
        eligible_cards.append((card, deck_config, state_fields, batch_size))

    preset_start = time.monotonic()
    preset_ids_by_card = _resolved_fsrs_preset_ids(
        reviewer,
        [card.id for card, _, _, _ in eligible_cards],
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000
    for card, deck_config, state_fields, batch_size in eligible_cards:
        if use_input_scoring:
            review_input = _rwkv_review_input_for_stats_graph_card(
                card=card,
                deck_config=deck_config,
                timing=timing,
                resolved_preset_id=preset_ids_by_card.get(card.id),
                include_suspended_review=True,
                state_fields=state_fields,
            )
            if review_input is not None:
                inputs_by_batch_size.setdefault(batch_size, []).append(
                    (card.id, review_input)
                )
            continue

        states = _stats_graph_scheduling_states(
            card,
            timing,
            include_suspended_review=True,
        )
        if states is None:
            unsupported_state_cards += 1
            continue

        context = _stats_graph_reviewer_context(
            deck_config=deck_config,
            states=states,
            timing=timing,
            resolved_preset_id=preset_ids_by_card.get(card.id),
        )
        candidates_by_batch_size.setdefault(batch_size, []).append(
            RwkvReviewCandidate(reviewer=context, card=card)
        )

    scores: list[tuple[int, float]] = []
    score_start = time.monotonic()
    if use_input_scoring:
        for batch_size, inputs_by_card_id in inputs_by_batch_size.items():
            input_scores = _rwkv_review_scores_for_inputs(
                inputs_by_card_id,
                batch_size=batch_size,
                state_token=state_token,
            )
            if input_scores is None:
                use_input_scoring = False
                break
            scores.extend(input_scores)

    if not use_input_scoring:
        for batch_size, candidates in candidates_by_batch_size.items():
            scores.extend(
                _rwkv_review_scores_for_candidates(
                    candidates,
                    batch_size=batch_size,
                    state_token=state_token,
                )
            )
    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    candidate_elapsed_ms = (time.monotonic() - candidate_start) * 1000
    logger.debug(
        "RWKV stats graph candidates scored: card_ids=%s loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s enabled=%s "
        "scored=%s deck_configs=%s batches=%s "
        "preset_elapsed_ms=%.1f load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "score_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(card_ids),
        len(loaded_cards),
        unsupported_state_cards,
        cards_with_state,
        disabled_config_cards,
        len(eligible_cards),
        len(scores),
        len(deck_configs),
        (
            {
                batch_size: len(inputs_by_card_id)
                for batch_size, inputs_by_card_id in inputs_by_batch_size.items()
            }
            if use_input_scoring
            else {
                batch_size: len(candidates)
                for batch_size, candidates in candidates_by_batch_size.items()
            }
        ),
        preset_elapsed_ms,
        load_elapsed_ms,
        candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return scores


def update_reviewer_queue_intervening_reviews(
    reviewer: object,
    card: object,
) -> None:
    """Update session-local RWKV repeat-spacing metadata without replacing scores."""

    min_intervening_reviews = reviewer_queue_order_min_intervening_reviews(
        reviewer,
        card,
    )
    if min_intervening_reviews <= 0:
        return

    deck_id = _deck_id(card)
    current_deck_id = _current_deck_id(reviewer)
    if deck_id is None:
        deck_id = current_deck_id
    if deck_id is None:
        return

    existing_scores = _rwkv_review_queue_score_map_for_deck(reviewer, deck_id)
    if (
        existing_scores is None
        and current_deck_id is not None
        and current_deck_id != deck_id
    ):
        current_deck_scores = _rwkv_review_queue_score_map_for_deck(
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
        for card_id, intervening_reviews in _session_intervening_reviews_by_card_id(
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


def reviewer_queue_order_needs_intervening_review_refresh(reviewer: object) -> bool:
    return reviewer_queue_order_min_intervening_reviews(reviewer) > 0


def reviewer_queue_order_min_intervening_reviews(
    reviewer: object,
    card: object | None = None,
) -> int:
    if card is None:
        card = getattr(reviewer, "card", None)
    deck_config = _rwkv_review_active_deck_config(reviewer, card)
    return _rwkv_review_min_intervening_reviews(deck_config) if deck_config else 0


def _rwkv_review_min_intervening_reviews(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_min_intervening_reviews")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewMinInterveningReviews",
        "rwkv_review_min_intervening_reviews",
    )
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return _DEFAULT_RWKV_REVIEW_MIN_INTERVENING_REVIEWS


def _rwkv_stats_graph_scores_for_search(
    *,
    reviewer: object,
    search: str,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    prepare_instant_due: bool = False,
    prepare_curve_due: bool = False,
    prepare_curve_retrievability: bool = False,
    wait_budget: _BackendWaitBudget | None = None,
) -> RwkvStatsSearchScoreResult | None:
    start = time.monotonic()
    if not _reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        return None

    input_build = _rwkv_review_input_batches_for_search(
        reviewer=reviewer,
        search=search,
        include_suspended_review=True,
    )
    if input_build is None:
        return None
    if prepare_instant_due or prepare_curve_due:
        input_build = _resolve_dynamic_desired_retentions_for_input_build(
            reviewer,
            input_build,
        )

    scores: list[tuple[int, float]] = []
    curve_scores: list[tuple[int, float]] = []
    fully_predicted_card_ids: set[int] = set()
    curve_due_card_ids: set[int] = set()
    queue_score_cache = _fresh_rwkv_review_queue_score_map(reviewer)
    queue_score_hits = 0
    score_start = time.monotonic()

    if prepare_curve_due or prepare_curve_retrievability:
        curve_input_build = _rwkv_curve_enabled_input_build(reviewer, input_build)
        for inputs_by_card_id in curve_input_build.inputs_by_batch_size.values():
            for batch in _chunks(
                inputs_by_card_id,
                _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
            ):
                predictions = _rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                    wait_budget=wait_budget,
                )
                if predictions is None:
                    return None
                for (card_id, review_input), prediction in zip(
                    batch,
                    predictions,
                    strict=True,
                ):
                    retrievability = (
                        prediction.retrievability if prediction is not None else None
                    )
                    if not _valid_probability(retrievability):
                        continue
                    scores.append((card_id, retrievability))
                    fully_predicted_card_ids.add(card_id)
                    curve_retrievability = (
                        prediction.curve_retrievability
                        if prediction is not None
                        else None
                    )
                    if _valid_probability(curve_retrievability):
                        curve_scores.append((card_id, curve_retrievability))
                    elapsed_days = review_input.current_elapsed_days
                    current_interval = prediction.current_interval
                    if (
                        review_input.card_type == CARD_TYPE_REV
                        and review_input.card_queue == QUEUE_TYPE_REV
                        and isinstance(elapsed_days, int)
                        and isinstance(current_interval, int)
                        and elapsed_days >= current_interval
                    ):
                        curve_due_card_ids.add(card_id)

    for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items():
        inputs_by_card_id = [
            item
            for item in inputs_by_card_id
            if item[0] not in fully_predicted_card_ids
        ]
        cached_scores, inputs_by_card_id = _split_rwkv_queue_score_hits(
            inputs_by_card_id,
            queue_score_cache,
        )
        queue_score_hits += len(cached_scores)
        scores.extend(cached_scores)
        if not inputs_by_card_id:
            continue

        input_scores = _rwkv_review_scores_for_inputs(
            inputs_by_card_id,
            batch_size=batch_size,
            state_token=state_token,
            wait_budget=wait_budget,
        )
        if input_scores is None:
            return None
        scores.extend(input_scores)

    score_elapsed_ms = (time.monotonic() - score_start) * 1000
    logger.debug(
        "RWKV stats graph search inputs scored: search=%r loaded=%s "
        "unsupported_state=%s with_state=%s disabled_config=%s enabled=%s "
        "scored=%s queue_score_hits=%s deck_configs=%s batches=%s "
        "load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "score_elapsed_ms=%.1f elapsed_ms=%.1f",
        search,
        input_build.parsed_cards,
        input_build.parsed_cards - input_build.cards_with_state,
        input_build.cards_with_state,
        input_build.disabled_config_cards,
        input_build.eligible_cards,
        len(scores),
        queue_score_hits,
        input_build.deck_configs,
        {
            batch_size: len(inputs_by_card_id)
            for batch_size, inputs_by_card_id in input_build.inputs_by_batch_size.items()
        },
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        score_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    prepare_due = prepare_instant_due or prepare_curve_due
    return RwkvStatsSearchScoreResult(
        scores=scores,
        curve_scores=curve_scores,
        input_build=input_build,
        target_retentions_by_card_id=(
            _rwkv_review_input_build_target_retentions_by_card_id(input_build)
            if prepare_due
            else {}
        ),
        intervening_reviews_by_card_id=(
            _rwkv_filtered_deck_intervening_reviews_by_card_id(
                reviewer,
                _rwkv_review_input_build_inputs(input_build),
            )
            if prepare_instant_due
            else {}
        ),
        curve_due_card_ids=frozenset(curve_due_card_ids),
    )


def _rwkv_filtered_deck_intervening_reviews_by_card_id(
    reviewer: object,
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
) -> dict[int, int]:
    card_ids_by_deck_id: dict[int, set[int]] = {}
    for card_id, review_input in inputs_by_card_id:
        deck_id = review_input.identity.deck_id
        if isinstance(deck_id, int):
            card_ids_by_deck_id.setdefault(deck_id, set()).add(card_id)

    intervening_reviews_by_card_id: dict[int, int] = {}
    for deck_id, card_ids in card_ids_by_deck_id.items():
        intervening_reviews_by_card_id.update(
            (card_id, intervening_reviews)
            for card_id, intervening_reviews in _queue_intervening_reviews_by_card_id(
                reviewer,
                deck_id,
            ).items()
            if card_id in card_ids
        )
    return intervening_reviews_by_card_id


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
    _ensure_rwkv_review_collection_scope(reviewer)
    scores = _rwkv_review_queue_score_maps.get(deck_id)
    if scores is None:
        return None

    if _rwkv_review_queue_score_config_keys.get(
        deck_id
    ) != _rwkv_review_queue_score_config_key(reviewer, deck_id):
        return None

    return scores


def _rwkv_review_queue_target_map_for_deck(
    reviewer: object,
    deck_id: int,
) -> dict[int, float] | None:
    _ensure_rwkv_review_collection_scope(reviewer)
    targets = _rwkv_review_queue_target_maps.get(deck_id)
    if targets is None:
        return None

    if _rwkv_review_queue_score_config_keys.get(
        deck_id
    ) != _rwkv_review_queue_score_config_key(reviewer, deck_id):
        return None

    return targets


def _fresh_rwkv_review_queue_score_map(reviewer: object) -> dict[int, float]:
    with _reviewer_backend_state_lock:
        _ensure_rwkv_review_collection_scope(reviewer)
        state_generation = _reviewer_backend_state_generation()
        scores: dict[int, float] = {}
        for deck_id, deck_scores in _rwkv_review_queue_score_maps.items():
            if _rwkv_review_queue_score_generations.get(
                deck_id
            ) == state_generation and _rwkv_review_queue_score_config_keys.get(
                deck_id
            ) == _rwkv_review_queue_score_config_key(reviewer, deck_id):
                scores.update(deck_scores)
        return scores


def _rwkv_review_reschedule_card_ids(
    mw: object,
    *,
    deck_id: int | None = None,
) -> list[int]:
    if deck_id is not None:
        return _review_card_ids_in_deck_tree(SimpleNamespace(mw=mw), deck_id)

    col = getattr(mw, "col", None)
    db = getattr(col, "db", None)
    list_rows = getattr(db, "list", None)
    if not callable(list_rows):
        return []

    try:
        rows = list_rows(
            """
select id
from cards
where type = ?
  and queue = ?
""",
            int(CARD_TYPE_REV),
            int(QUEUE_TYPE_REV),
        )
    except Exception:
        logger.debug("failed to load RWKV reschedule card ids")
        return []

    return [card_id for card_id in rows if isinstance(card_id, int)]


def _rwkv_review_reschedule_items_for_deck(
    reviewer: object,
    deck_id: int,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    if not _reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        return None

    _report_rwkv_state_cache_progress(
        progress,
        "Finding RWKV review cards...",
    )
    input_build = _rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=deck_id,
        batch_size_override=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        include_new_cards=False,
    )
    if input_build is None:
        return None

    input_build = _rwkv_curve_enabled_input_build(reviewer, input_build)
    input_build = _resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )
    total_inputs = sum(
        len(inputs) for inputs in input_build.inputs_by_batch_size.values()
    )
    if not total_inputs:
        logger.debug(
            "RWKV review reschedule deck inputs loaded: deck_id=%s searched=%s "
            "loaded=%s with_state=%s enabled=%s items=0",
            deck_id,
            input_build.searched_rows,
            input_build.parsed_cards,
            input_build.cards_with_state,
            input_build.eligible_cards,
        )
        return []

    items: list[RwkvReviewRescheduleItem] = []
    processed_inputs = 0
    start = time.monotonic()
    for inputs_by_card_id in input_build.inputs_by_batch_size.values():
        for batch in _chunks(
            inputs_by_card_id,
            _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        ):
            if state_token is None:
                predictions = _rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                )
            else:
                predictions = _rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                )
            if predictions is None:
                return None

            items.extend(
                _rwkv_review_reschedule_items_from_input_predictions(
                    batch,
                    predictions,
                )
            )
            processed_inputs += len(batch)
            _report_rwkv_state_cache_progress(
                progress,
                "Predicting RWKV reschedule intervals...",
                processed_inputs,
                total_inputs,
            )

    logger.debug(
        "RWKV review reschedule deck inputs predicted: deck_id=%s searched=%s "
        "loaded=%s with_state=%s enabled=%s inputs=%s items=%s deck_configs=%s "
        "batch_size=%s load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        deck_id,
        input_build.searched_rows,
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        total_inputs,
        len(items),
        input_build.deck_configs,
        _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return items


def _rwkv_review_reschedule_items(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    timing = _timing_today(reviewer)
    if not isinstance(getattr(timing, "days_elapsed", None), int):
        return []

    if _reviewer_backend_accepts_review_inputs(
        state_token.backend if state_token is not None else None
    ):
        input_build = _rwkv_review_input_batches_for_ids(
            reviewer=reviewer,
            card_ids=card_ids,
            timing=timing,
            reason="RWKV reschedule",
            include_suspended_review=False,
            supported_state_filter=True,
            batch_size_override=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
            use_enabled_deck_filter=True,
        )
        if input_build is not None:
            input_build = _rwkv_curve_enabled_input_build(reviewer, input_build)
            input_build = _resolve_dynamic_desired_retentions_for_input_build(
                reviewer,
                input_build,
            )
            return _rwkv_review_reschedule_items_from_input_build(
                input_build,
                progress=progress,
                state_token=state_token,
            )

    items: list[RwkvReviewRescheduleItem] = []
    processed_cards = 0
    total_cards = len(card_ids)
    for chunk in _chunks(list(card_ids), 5000):
        deck_configs: dict[int, dict[str, object] | None] = {}
        candidates: list[RwkvReviewCandidate] = []
        elapsed_days_by_card_id: dict[int, int] = {}
        preset_ids_by_card = _resolved_fsrs_preset_ids(reviewer, chunk)
        loaded_cards = _rwkv_cards_for_ids(
            reviewer,
            chunk,
            reason="RWKV reschedule",
        )

        for card in loaded_cards:
            states = _stats_graph_scheduling_states(card, timing)
            if states is None:
                continue
            current = states.current
            if (
                current.WhichOneof("kind") != "normal"
                or current.normal.WhichOneof("kind") != "review"
            ):
                continue

            deck_id = card.current_deck_id()
            if deck_id not in deck_configs:
                deck_config = _deck_config_for_deck_id(reviewer, deck_id)
                deck_configs[deck_id] = (
                    deck_config
                    if isinstance(deck_config, dict)
                    and _rwkv_review_config_enabled(deck_config)
                    else None
                )

            deck_config = deck_configs[deck_id]
            if deck_config is None:
                continue

            elapsed_days_by_card_id[card.id] = current.normal.review.elapsed_days
            candidates.append(
                RwkvReviewCandidate(
                    reviewer=_stats_graph_reviewer_context(
                        deck_config=deck_config,
                        states=states,
                        timing=timing,
                        resolved_preset_id=preset_ids_by_card.get(card.id),
                    ),
                    card=card,
                )
            )

        for batch in _chunks(candidates, _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE):
            predictions = _predict_review_batch(
                batch,
                state_token=state_token,
            )
            if (
                state_token is not None
                and not _reviewer_backend_prediction_state_token_is_current(state_token)
            ):
                return None
            for candidate, prediction in zip(batch, predictions, strict=True):
                item = _rwkv_review_reschedule_item(
                    candidate,
                    prediction,
                    elapsed_days_by_card_id,
                )
                if item is not None:
                    items.append(item)

        processed_cards += len(chunk)
        _report_rwkv_state_cache_progress(
            progress,
            "Predicting RWKV reschedule intervals...",
            processed_cards,
            total_cards,
        )

    logger.debug(
        "RWKV review reschedule items built: cards=%s items=%s batch_size=%s",
        len(card_ids),
        len(items),
        _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
    )
    return items


def _rwkv_curve_enabled_input_build(
    reviewer: object,
    input_build: RwkvReviewInputBatchBuild,
) -> RwkvReviewInputBatchBuild:
    curve_enabled_by_deck_id: dict[int | None, bool] = {}
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}

    for batch_size, inputs in input_build.inputs_by_batch_size.items():
        enabled_inputs: list[tuple[int, RwkvReviewInput]] = []
        for card_id, review_input in inputs:
            deck_id = review_input.identity.deck_id
            if deck_id not in curve_enabled_by_deck_id:
                deck_config = _deck_config_for_deck_id(reviewer, deck_id)
                curve_enabled_by_deck_id[deck_id] = isinstance(
                    deck_config, dict
                ) and _rwkv_review_config_enabled(deck_config)
            if curve_enabled_by_deck_id[deck_id]:
                enabled_inputs.append((card_id, review_input))
        if enabled_inputs:
            inputs_by_batch_size[batch_size] = enabled_inputs

    eligible_cards = sum(len(inputs) for inputs in inputs_by_batch_size.values())
    removed_cards = max(0, input_build.eligible_cards - eligible_cards)
    return replace(
        input_build,
        inputs_by_batch_size=inputs_by_batch_size,
        disabled_config_cards=input_build.disabled_config_cards + removed_cards,
        eligible_cards=eligible_cards,
    )


def _rwkv_review_reschedule_items_from_input_predictions(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[RwkvReviewRescheduleItem]:
    if len(predictions) != len(inputs_by_card_id):
        raise ValueError("RWKV batch prediction count mismatch")

    items: list[RwkvReviewRescheduleItem] = []
    for (card_id, review_input), prediction in zip(
        inputs_by_card_id,
        predictions,
        strict=True,
    ):
        if prediction is None:
            continue

        try:
            _validate_prediction(prediction)
        except ValueError:
            logger.debug("invalid RWKV reschedule prediction", exc_info=True)
            continue

        elapsed_days = review_input.current_elapsed_days
        if not isinstance(elapsed_days, int) or isinstance(elapsed_days, bool):
            continue
        if prediction.current_interval is None or prediction.current_s90 is None:
            continue

        items.append(
            RwkvReviewRescheduleItem(
                card_id=card_id,
                interval_days=prediction.current_interval,
                elapsed_days=elapsed_days,
                s90=prediction.current_s90,
                target_retention=_rwkv_review_input_target_retention(review_input),
            )
        )

    return items


def _rwkv_review_reschedule_items_from_input_build(
    input_build: RwkvReviewInputBatchBuild,
    *,
    progress: RwkvStateCacheProgressCallback | None = None,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[RwkvReviewRescheduleItem] | None:
    total_inputs = sum(
        len(inputs) for inputs in input_build.inputs_by_batch_size.values()
    )
    if not total_inputs:
        return []

    items: list[RwkvReviewRescheduleItem] = []
    processed_inputs = 0
    start = time.monotonic()
    for inputs_by_card_id in input_build.inputs_by_batch_size.values():
        for batch in _chunks(
            inputs_by_card_id,
            _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        ):
            if state_token is None:
                predictions = _rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                )
            else:
                predictions = _rwkv_review_predictions_for_inputs(
                    batch,
                    batch_size=_RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
                    state_token=state_token,
                )
            if predictions is None:
                return None if state_token is not None else []

            items.extend(
                _rwkv_review_reschedule_items_from_input_predictions(
                    batch,
                    predictions,
                )
            )
            processed_inputs += len(batch)
            _report_rwkv_state_cache_progress(
                progress,
                "Predicting RWKV reschedule intervals...",
                processed_inputs,
                total_inputs,
            )

    logger.debug(
        "RWKV review reschedule inputs predicted: loaded=%s with_state=%s "
        "enabled=%s inputs=%s items=%s deck_configs=%s batch_size=%s "
        "load_elapsed_ms=%.1f candidate_elapsed_ms=%.1f elapsed_ms=%.1f",
        input_build.parsed_cards,
        input_build.cards_with_state,
        input_build.eligible_cards,
        total_inputs,
        len(items),
        input_build.deck_configs,
        _RWKV_REVIEW_RESCHEDULE_BATCH_SIZE,
        input_build.load_elapsed_ms,
        input_build.candidate_elapsed_ms,
        (time.monotonic() - start) * 1000,
    )
    return items


def _rwkv_review_reschedule_item(
    candidate: RwkvReviewCandidate,
    prediction: RwkvReviewPrediction | None,
    elapsed_days_by_card_id: dict[int, int],
) -> RwkvReviewRescheduleItem | None:
    if prediction is None:
        return None

    try:
        _validate_prediction(prediction)
    except ValueError:
        logger.debug("invalid RWKV reschedule prediction", exc_info=True)
        return None

    card_id = _card_id(candidate.card)
    if card_id is None:
        return None
    elapsed_days = elapsed_days_by_card_id.get(card_id)
    if elapsed_days is None:
        return None
    if prediction.current_interval is None or prediction.current_s90 is None:
        return None

    return RwkvReviewRescheduleItem(
        card_id=card_id,
        interval_days=prediction.current_interval,
        elapsed_days=elapsed_days,
        s90=prediction.current_s90,
    )


def _apply_rwkv_review_reschedule(
    mw: object,
    items: Sequence[RwkvReviewRescheduleItem],
    *,
    collection_backend: object | None = None,
) -> object:
    from anki.collection import OpChangesWithCount

    if collection_backend is None:
        col = getattr(mw, "col", None)
        collection_backend = getattr(col, "_backend", None)
    apply_raw = getattr(
        collection_backend,
        "apply_rwkv_review_reschedule_raw",
        None,
    )
    if not callable(apply_raw):
        raise ValueError("RWKV reschedule backend API is unavailable")

    request = scheduler_pb2.RwkvReviewRescheduleRequest()
    for item in items:
        request_item = request.items.add(
            card_id=item.card_id,
            interval_days=item.interval_days,
            elapsed_days=item.elapsed_days,
            s90=float(item.s90),
        )
        if _valid_probability(item.target_retention):
            request_item.target_retention = item.target_retention

    response = OpChangesWithCount()
    response.ParseFromString(apply_raw(request.SerializeToString()))
    return response


def _apply_rwkv_review_reschedule_if_current(
    mw: object,
    items: Sequence[RwkvReviewRescheduleItem],
    *,
    state_token: _ReviewerBackendPredictionStateToken,
) -> object | None:
    """Atomically validate prediction state before applying reschedule output."""

    if mw is not state_token.collection_owner or state_token.collection_backend is None:
        return None
    reconciliation = prepare_collection_mutation_reconciliation(
        SimpleNamespace(mw=mw),
        [item.card_id for item in items],
    )
    result: object | None = None
    with _try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
    ) as backend:
        if backend is None:
            return None
        with _reviewer_backend_state_lock:
            if not _reviewer_backend_prediction_access_is_current(
                backend,
                expected_state_token=state_token,
            ):
                return None
            result = _apply_rwkv_review_reschedule(
                mw,
                items,
                collection_backend=state_token.collection_backend,
            )
    changes = getattr(result, "changes", None)
    if isinstance(changes, collection_pb2.OpChanges) and changes.study_queues:
        record_collection_mutation_reconciliation(reconciliation)
    return result


def _rwkv_review_scores_for_candidates(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> list[tuple[int, float]]:
    with _try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
    ) as backend:
        if backend is None:
            logger.debug("RWKV candidate scoring skipped: backend busy")
            if state_token is not None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
            return []
        state_generation = _reviewer_backend_state_generation(backend)
        scores = _rwkv_review_scores_for_candidates_with_backend(
            candidates,
            batch_size=batch_size,
            backend=backend,
        )
        if _reviewer_backend_prediction_access_is_current(
            backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ):
            return scores
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return []


def _rwkv_review_scores_for_candidates_with_backend(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]]:
    start = time.monotonic()
    cached = _cached_review_predictions_for_candidates(candidates, backend=backend)
    if cached is None:
        return _rwkv_review_scores_for_candidates_without_cache_split(
            candidates,
            batch_size=batch_size,
            start=start,
            backend=backend,
        )
    else:
        predictions, requests_by_index, cache_hits = cached

    if not requests_by_index:
        scores = _scores_from_review_predictions(candidates, predictions)
        logger.debug(
            "RWKV review prediction candidates scored from cache: candidates=%s "
            "cache_hits=%s scored=%s elapsed_ms=%.1f",
            len(candidates),
            cache_hits,
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    predict_start = time.monotonic()
    runtime_batch_size = _rwkv_retrievability_batch_size(batch_size)
    for missing_offset in range(0, len(requests_by_index), runtime_batch_size):
        batch_requests_by_index = requests_by_index[
            missing_offset : missing_offset + runtime_batch_size
        ]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV review prediction runtime batch started: missing_offset=%s "
            "size=%s batch_size=%s configured_batch_size=%s cache_hits=%s",
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            batch_size,
            cache_hits,
        )
        batch_predictions = _predict_retrievability_requests(
            [request for _, request in batch_requests_by_index],
            backend=backend,
        )
        batch_predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        if len(batch_predictions) != len(batch_requests_by_index):
            raise ValueError("RWKV batch prediction count mismatch")

        for (index, _), prediction in zip(
            batch_requests_by_index,
            batch_predictions,
            strict=True,
        ):
            predictions[index] = prediction
        logger.debug(
            "RWKV review prediction runtime batch processed: missing_offset=%s "
            "size=%s batch_size=%s configured_batch_size=%s "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            batch_size,
            batch_predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    scores = _scores_from_review_predictions(candidates, predictions)
    logger.debug(
        "RWKV review prediction candidates scored: candidates=%s cache_hits=%s "
        "runtime_requests=%s scored=%s batch_size=%s predict_elapsed_ms=%.1f "
        "elapsed_ms=%.1f",
        len(candidates),
        cache_hits,
        len(requests_by_index),
        len(scores),
        runtime_batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _rwkv_review_scores_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_for_access: bool = False,
    wait_budget: _BackendWaitBudget | None = None,
) -> list[tuple[int, float]] | None:
    with _try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
        wait_for_access=wait_for_access,
        wait_budget=wait_budget,
    ) as backend:
        if backend is None:
            logger.debug("RWKV input scoring skipped: backend busy")
            if state_token is not None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
            return None
        state_generation = _reviewer_backend_state_generation(backend)
        scores = _rwkv_review_scores_for_inputs_with_backend(
            inputs_by_card_id,
            batch_size=batch_size,
            backend=backend,
        )
        if _reviewer_backend_prediction_access_is_current(
            backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ):
            return scores
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return None


def _rwkv_review_scores_for_inputs_with_backend(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]] | None:
    start = time.monotonic()
    resident_predictions = _resident_retrievability_predictions_for_inputs(
        inputs_by_card_id,
        backend=backend,
    )
    if resident_predictions is not None:
        scores = _scores_from_input_predictions(
            inputs_by_card_id,
            resident_predictions,
        )
        logger.debug(
            "RWKV review inputs scored from resident state: inputs=%s scored=%s "
            "elapsed_ms=%.1f",
            len(inputs_by_card_id),
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    cached = _cached_review_input_predictions_for_inputs(
        [
            (index, review_input)
            for index, (_, review_input) in enumerate(inputs_by_card_id)
        ],
        backend=backend,
    )
    if cached is None:
        return None

    predictions, requests_by_index, cache_hits = cached
    if not requests_by_index:
        scores = _scores_from_input_predictions(
            inputs_by_card_id,
            predictions,
        )
        logger.debug(
            "RWKV review inputs scored from cache: inputs=%s cache_hits=%s "
            "scored=%s elapsed_ms=%.1f",
            len(inputs_by_card_id),
            cache_hits,
            len(scores),
            (time.monotonic() - start) * 1000,
        )
        return scores

    predict_start = time.monotonic()
    runtime_batch_size = _rwkv_retrievability_batch_size(batch_size)
    for missing_offset in range(0, len(requests_by_index), runtime_batch_size):
        batch_requests_by_index = requests_by_index[
            missing_offset : missing_offset + runtime_batch_size
        ]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV review input runtime batch started: missing_offset=%s "
            "size=%s batch_size=%s configured_batch_size=%s cache_hits=%s",
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            batch_size,
            cache_hits,
        )
        batch_predictions = _predict_retrievability_requests(
            [request for _, request in batch_requests_by_index],
            backend=backend,
        )
        batch_predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        if len(batch_predictions) != len(batch_requests_by_index):
            raise ValueError("RWKV batch prediction count mismatch")

        for (index, _), prediction in zip(
            batch_requests_by_index,
            batch_predictions,
            strict=True,
        ):
            predictions[index] = prediction
        logger.debug(
            "RWKV review input runtime batch processed: missing_offset=%s "
            "size=%s batch_size=%s configured_batch_size=%s "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            missing_offset,
            len(batch_requests_by_index),
            runtime_batch_size,
            batch_size,
            batch_predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    scores = _scores_from_input_predictions(
        inputs_by_card_id,
        predictions,
    )
    logger.debug(
        "RWKV review inputs scored: inputs=%s cache_hits=%s runtime_requests=%s "
        "scored=%s batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(inputs_by_card_id),
        cache_hits,
        len(requests_by_index),
        len(scores),
        runtime_batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _resident_retrievability_predictions_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None] | None:
    if backend is None:
        backend = _reviewer_backend
    predict = getattr(
        backend,
        "predict_retrievability_inputs_from_warm_up",
        None,
    )
    if not callable(predict):
        return None
    return cast(
        Sequence[RwkvReviewPrediction | None] | None,
        predict(
            [
                (index, review_input)
                for index, (_, review_input) in enumerate(inputs_by_card_id)
            ]
        ),
    )


def _cached_retrievability_inputs_from_warm_up(
    inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> (
    tuple[
        list[RwkvReviewPrediction | None],
        list[tuple[int, RwkvReviewInput]],
        int,
    ]
    | None
):
    if backend is None:
        backend = _reviewer_backend
    cached = getattr(
        backend,
        "cached_retrievability_inputs_from_warm_up",
        None,
    )
    if not callable(cached):
        return None
    return cast(
        tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewInput]],
            int,
        ]
        | None,
        cached(inputs_by_index),
    )


def _predict_retrievability_inputs_from_warm_up_uncached(
    review_inputs: Sequence[RwkvReviewInput],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = _reviewer_backend
    predict = getattr(
        backend,
        "predict_retrievability_inputs_from_warm_up_uncached",
        None,
    )
    if not callable(predict):
        raise ValueError("RWKV resident retrievability prediction is unavailable")
    return cast(Sequence[RwkvReviewPrediction | None], predict(review_inputs))


def _rwkv_review_predictions_for_inputs(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
    wait_budget: _BackendWaitBudget | None = None,
) -> list[RwkvReviewPrediction | None] | None:
    with _try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
        wait_budget=wait_budget,
    ) as backend:
        if backend is None:
            logger.debug("RWKV input prediction skipped: backend busy")
            if state_token is not None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
            return None
        state_generation = _reviewer_backend_state_generation(backend)
        predictions = _rwkv_review_predictions_for_inputs_with_backend(
            inputs_by_card_id,
            batch_size=batch_size,
            backend=backend,
        )
        if _reviewer_backend_prediction_access_is_current(
            backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ):
            return predictions
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return None


def _rwkv_review_predictions_for_inputs_with_backend(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    *,
    batch_size: int,
    backend: RwkvReviewerBackend,
) -> list[RwkvReviewPrediction | None] | None:
    start = time.monotonic()
    cached = _cached_review_input_predictions_for_inputs(
        [
            (index, review_input)
            for index, (_, review_input) in enumerate(inputs_by_card_id)
        ],
        backend=backend,
    )
    if cached is None:
        return None

    predictions, requests_by_index, cache_hits = cached
    if not requests_by_index:
        logger.debug(
            "RWKV review inputs predicted from cache: inputs=%s cache_hits=%s "
            "elapsed_ms=%.1f",
            len(inputs_by_card_id),
            cache_hits,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    predict_start = time.monotonic()
    for missing_offset in range(0, len(requests_by_index), batch_size):
        batch_requests_by_index = requests_by_index[
            missing_offset : missing_offset + batch_size
        ]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV review input full prediction batch started: missing_offset=%s "
            "size=%s batch_size=%s cache_hits=%s",
            missing_offset,
            len(batch_requests_by_index),
            batch_size,
            cache_hits,
        )
        batch_predictions = _predict_review_requests(
            [request for _, request in batch_requests_by_index],
            backend=backend,
        )
        batch_predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        if len(batch_predictions) != len(batch_requests_by_index):
            raise ValueError("RWKV batch prediction count mismatch")

        for (index, _), prediction in zip(
            batch_requests_by_index,
            batch_predictions,
            strict=True,
        ):
            predictions[index] = prediction
        logger.debug(
            "RWKV review input full prediction batch processed: missing_offset=%s "
            "size=%s batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            missing_offset,
            len(batch_requests_by_index),
            batch_size,
            batch_predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    logger.debug(
        "RWKV review inputs predicted: inputs=%s cache_hits=%s runtime_requests=%s "
        "batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
        len(inputs_by_card_id),
        cache_hits,
        len(requests_by_index),
        batch_size,
        (time.monotonic() - predict_start) * 1000,
        (time.monotonic() - start) * 1000,
    )
    return predictions


def _cached_review_input_predictions_for_inputs(
    inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> RwkvCachedReviewPredictions | None:
    if backend is None:
        backend = _reviewer_backend
    cached_review_input_predictions = getattr(
        backend,
        "cached_review_input_predictions",
        None,
    )
    if not callable(cached_review_input_predictions):
        return None

    return cast(
        RwkvCachedReviewPredictions,
        cached_review_input_predictions(inputs_by_index),
    )


def _reviewer_backend_accepts_review_inputs(
    backend: RwkvReviewerBackend | None = None,
) -> bool:
    if backend is None:
        backend = _reviewer_backend
    return callable(
        getattr(
            backend,
            "cached_review_input_predictions",
            None,
        )
    )


def _scores_from_input_predictions(
    inputs_by_card_id: Sequence[tuple[int, RwkvReviewInput]],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[tuple[int, float]]:
    if len(predictions) != len(inputs_by_card_id):
        raise ValueError("RWKV batch prediction count mismatch")

    scores: list[tuple[int, float]] = []
    for (card_id, _), prediction in zip(inputs_by_card_id, predictions, strict=True):
        if prediction is None or prediction.retrievability is None:
            continue

        _validate_prediction(prediction)
        scores.append((card_id, prediction.retrievability))

    return scores


def _rwkv_retrievability_batch_size(batch_size: int) -> int:
    if batch_size == _DEFAULT_RWKV_REVIEW_BATCH_SIZE:
        return _AUTO_RWKV_RETRIEVABILITY_BATCH_SIZE
    return batch_size


def _rwkv_review_scores_for_candidates_without_cache_split(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    batch_size: int,
    start: float,
    backend: RwkvReviewerBackend,
) -> list[tuple[int, float]]:
    scores: list[tuple[int, float]] = []
    for batch_offset in range(0, len(candidates), batch_size):
        batch = candidates[batch_offset : batch_offset + batch_size]
        batch_start = time.monotonic()
        logger.debug(
            "RWKV review prediction batch started: offset=%s size=%s batch_size=%s",
            batch_offset,
            len(batch),
            batch_size,
        )
        predictions = _predict_review_batch_with_backend(batch, backend)
        predict_elapsed_ms = (time.monotonic() - batch_start) * 1000
        scored_before = len(scores)
        scores.extend(_scores_from_review_predictions(batch, predictions))
        logger.debug(
            "RWKV review prediction batch processed: offset=%s size=%s scored=%s "
            "batch_size=%s predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            batch_offset,
            len(batch),
            len(scores) - scored_before,
            batch_size,
            predict_elapsed_ms,
            (time.monotonic() - batch_start) * 1000,
        )

    logger.debug(
        "RWKV review prediction candidates scored without cache split: "
        "candidates=%s scored=%s batch_size=%s elapsed_ms=%.1f",
        len(candidates),
        len(scores),
        batch_size,
        (time.monotonic() - start) * 1000,
    )
    return scores


def _cached_review_predictions_for_candidates(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> RwkvCachedReviewPredictions | None:
    if backend is None:
        backend = _reviewer_backend
    cached_review_predictions = getattr(backend, "cached_review_predictions", None)
    if not callable(cached_review_predictions):
        return None

    return cast(RwkvCachedReviewPredictions, cached_review_predictions(candidates))


def _predict_review_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = _reviewer_backend
    predict_review_requests = getattr(backend, "predict_review_requests", None)
    if not callable(predict_review_requests):
        raise ValueError("RWKV backend does not support request batch prediction")

    return cast(
        Sequence[RwkvReviewPrediction | None], predict_review_requests(requests)
    )


def _predict_retrievability_requests(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = _reviewer_backend
    predict_retrievability_requests = getattr(
        backend,
        "predict_retrievability_requests",
        None,
    )
    if callable(predict_retrievability_requests):
        return cast(
            Sequence[RwkvReviewPrediction | None],
            predict_retrievability_requests(requests),
        )

    return _predict_review_requests(requests, backend=backend)


def _predict_retrievability_requests_uncached(
    requests: Sequence[RwkvReviewPredictionRequest],
    *,
    backend: RwkvReviewerBackend | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    if backend is None:
        backend = _reviewer_backend
    predict_retrievability_requests_uncached = getattr(
        backend,
        "predict_retrievability_requests_uncached",
        None,
    )
    if callable(predict_retrievability_requests_uncached):
        return cast(
            Sequence[RwkvReviewPrediction | None],
            predict_retrievability_requests_uncached(requests),
        )

    return _predict_retrievability_requests(requests, backend=backend)


def _scores_from_review_predictions(
    candidates: Sequence[RwkvReviewCandidate],
    predictions: Sequence[RwkvReviewPrediction | None],
) -> list[tuple[int, float]]:
    if len(predictions) != len(candidates):
        raise ValueError("RWKV batch prediction count mismatch")

    scores: list[tuple[int, float]] = []
    for candidate, prediction in zip(candidates, predictions, strict=True):
        if prediction is None or prediction.retrievability is None:
            continue

        _validate_prediction(prediction)
        card_id = _card_id(candidate.card)
        if card_id is not None:
            scores.append((card_id, prediction.retrievability))

    return scores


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
    rows = _rwkv_card_rows_for_ids(
        reviewer,
        card_ids,
        reason=reason,
        supported_state_filter=supported_state_filter,
        enabled_deck_ids=(
            _rwkv_enabled_deck_id_filter(reviewer) if use_enabled_deck_filter else None
        ),
    )
    if rows is None:
        return None
    load_elapsed_ms = (time.monotonic() - load_start) * 1000

    parsed_cards = [
        fields for row in rows if (fields := _stats_graph_card_fields_from_row(row))
    ]
    missing_review_time_ids = [
        fields.id for fields in parsed_cards if fields.last_review_time is None
    ]
    latest_review_times = _latest_eligible_review_times_for_cards(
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
        state_fields = _rwkv_state_fields_for_stats_graph_fields(
            fields,
            timing,
            include_suspended_review=include_suspended_review,
        )
        if state_fields[0] is _UNSUPPORTED_RWKV_STATE:
            continue
        cards_with_state += 1

        deck_id = fields.current_deck_id()
        if deck_id not in deck_configs:
            deck_config = _deck_config_for_deck_id(reviewer, deck_id)
            deck_configs[deck_id] = (
                deck_config
                if isinstance(deck_config, dict)
                and _rwkv_review_config_active(deck_config)
                else None
            )

        deck_config = deck_configs[deck_id]
        if deck_config is None:
            disabled_config_cards += 1
            continue
        if _rwkv_review_first_review_elapsed_from_card_creation(deck_config):
            state_fields = _rwkv_state_fields_for_stats_graph_fields(
                fields,
                timing,
                include_suspended_review=include_suspended_review,
                first_review_elapsed_from_card_creation=True,
            )
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else _rwkv_review_batch_size(deck_config)
        )
        eligible_fields.append((fields, deck_config, state_fields, batch_size))

    preset_start = time.monotonic()
    preset_ids_by_card = _resolved_fsrs_preset_ids(
        reviewer,
        [fields.id for fields, _, _, _ in eligible_fields],
    )
    preset_elapsed_ms = (time.monotonic() - preset_start) * 1000

    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}
    for fields, deck_config, state_fields, batch_size in eligible_fields:
        review_input = _rwkv_review_input_for_stats_graph_fields(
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

    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = _rwkv_review_input_rows_backend_response(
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
            debug_caller_chain(traceback.extract_stack(limit=8)[:-1]),
        )
    if not use_enabled_deck_filter:
        return None

    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = _rwkv_review_input_rows_for_search_backend_response(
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
        source_size=_rwkv_backend_uint(response, "searched_cards"),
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

    col = _collection(reviewer)
    backend = getattr(col, "_backend", None)
    if backend is None:
        return None

    load_start = time.monotonic()
    response = _rwkv_review_input_rows_for_deck_review_queue_backend_response(
        backend,
        deck_id=deck_id,
        include_new_cards=include_new_cards,
    )
    if response is None:
        return None

    input_build = _rwkv_review_input_batch_build_from_backend_response(
        reviewer=reviewer,
        response=response,
        batch_size_override=batch_size_override,
        load_start=load_start,
        source_label="deck_review_queue_cards",
        source_size=_rwkv_backend_uint(response, "searched_cards"),
        resolve_dynamic_desired_retentions=True,
        track_elapsed_since=True,
        reuse_queue_rows=not use_cache,
    )
    dynamic_dr_start = time.perf_counter()
    input_build = _resolve_dynamic_desired_retentions_for_input_build(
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
    collection_key = _ensure_rwkv_review_collection_scope(reviewer)
    timing = _timing_today(reviewer)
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
        _rwkv_review_queue_configuration_key(reviewer),
        _rwkv_review_deck_scope_key(reviewer, deck_id),
        _dynamic_desired_retention_generation,
        _rwkv_study_queue_generation,
    )


def _rwkv_first_review_elapsed_state_cache_key(
    reviewer: object,
) -> RwkvFirstReviewElapsedStateCacheKey:
    return tuple(
        (item[0], bool(item[1]))
        for item in _rwkv_first_review_elapsed_config_key(reviewer)
    )


def _rwkv_review_queue_score_config_key(
    reviewer: object,
    deck_id: int,
) -> RwkvReviewQueueScoreConfigKey:
    collection_key = _ensure_rwkv_review_collection_scope(reviewer)
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", -1)
    next_day_at = getattr(timing, "next_day_at", -1)
    return (
        collection_key or (0, 0),
        days_elapsed if isinstance(days_elapsed, int) else -1,
        next_day_at if isinstance(next_day_at, int) else -1,
        _rwkv_review_queue_configuration_key(reviewer),
        _rwkv_review_deck_scope_key(reviewer, deck_id),
        _dynamic_desired_retention_generation,
        _rwkv_study_queue_generation,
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


_rwkv_review_input_batch_module_cache: OrderedDict[
    RwkvReviewInputBatchCacheKey, RwkvReviewInputBatchBuild
] = OrderedDict()


def _rwkv_review_input_batch_cache(
    reviewer: object,
) -> OrderedDict[RwkvReviewInputBatchCacheKey, RwkvReviewInputBatchBuild]:
    _ensure_rwkv_review_collection_scope(reviewer)
    return _rwkv_review_input_batch_module_cache


def _rwkv_review_card_ids_in_deck_scope(
    reviewer: object,
    card_ids: Sequence[int],
    deck_ids: Sequence[int],
) -> set[int] | None:
    col = _collection(reviewer)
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

    return {card_id for value in rows if (card_id := _valid_card_id(value)) is not None}


def _cached_rwkv_review_input_batch_build(
    reviewer: object,
    cache_key: RwkvReviewInputBatchCacheKey,
) -> RwkvReviewInputBatchBuild | None:
    cache = _rwkv_review_input_batch_cache(reviewer)
    cached = cache.get(cache_key)
    if cached is None:
        return None

    cache.move_to_end(cache_key)

    session_answered_ids = tuple(_session_answered_ids(reviewer))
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
    refreshed_build = _resolve_dynamic_desired_retentions_for_input_build(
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
    while len(cache) > _RWKV_REVIEW_INPUT_BATCH_CACHE_LIMIT:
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
        review_input = _rwkv_review_input_from_backend_row(row)
        if review_input is None:
            continue

        card_id = review_input.identity.card_id
        if card_id is None:
            continue
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else _rwkv_backend_row_batch_size(row)
        )
        inputs_by_batch_size.setdefault(batch_size, []).append((card_id, review_input))
        if track_elapsed_since:
            elapsed_since = _rwkv_backend_optional_int(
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
        _rwkv_backend_uint(response, "loaded_cards"),
        eligible_cards,
        elapsed_ms,
    )
    return RwkvReviewInputBatchBuild(
        inputs_by_batch_size=inputs_by_batch_size,
        loaded_rows=_rwkv_backend_uint(response, "loaded_cards"),
        parsed_cards=parsed_cards,
        cards_with_state=_rwkv_backend_uint(response, "cards_with_supported_state"),
        disabled_config_cards=_rwkv_backend_uint(response, "disabled_config_cards"),
        eligible_cards=eligible_cards,
        deck_configs=_rwkv_backend_uint(response, "deck_configs"),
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
        _dynamic_desired_retention_targets_for_current_retentions(
            reviewer,
            (
                (row.card_id, _rwkv_backend_proto_target_retention(row))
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
    reusable_rows = _RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT if reuse_queue_rows else 0
    for row in response.rows:
        convert = (
            _rwkv_queue_input_from_proto_row
            if parsed_cards < reusable_rows
            else _rwkv_review_input_from_backend_proto_row
        )
        parsed_cards += 1
        review_input = convert(row, target_retentions_by_card_id.get(row.card_id))
        card_id = review_input.identity.card_id
        batch_size = (
            batch_size_override
            if batch_size_override is not None
            else (
                row.batch_size
                if _valid_rwkv_review_batch_size(row.batch_size)
                else _DEFAULT_RWKV_REVIEW_BATCH_SIZE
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


def _rwkv_review_input_rows_backend_response(
    backend: object,
    *,
    card_ids: Sequence[int],
    include_suspended_review: bool,
    include_new_cards: bool,
) -> object | None:
    get_rows_raw = getattr(backend, "rwkv_review_input_rows_for_cards_raw", None)
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForCardsRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForCardsRequest(
                card_ids=card_ids,
                include_suspended_review=include_suspended_review,
                include_new_cards=include_new_cards,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_cards", None)
    if not callable(get_rows):
        return None

    try:
        return get_rows(
            card_ids=card_ids,
            include_suspended_review=include_suspended_review,
            include_disabled_decks=False,
            include_new_cards=include_new_cards,
        )
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_rows_for_search_backend_response(
    backend: object,
    *,
    search: str,
    include_suspended_review: bool,
    include_new_cards: bool = False,
    include_comparison_data: bool = False,
    include_disabled_decks: bool = False,
) -> object | None:
    get_rows_raw = getattr(backend, "rwkv_review_input_rows_for_search_raw", None)
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForSearchRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForSearchRequest(
                search=search,
                include_suspended_review=include_suspended_review,
                include_new_cards=include_new_cards,
                include_comparison_data=include_comparison_data,
                include_disabled_decks=include_disabled_decks,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows for search from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_search", None)
    if not callable(get_rows):
        return None

    try:
        kwargs: dict[str, object] = dict(
            search=search,
            include_suspended_review=include_suspended_review,
            include_disabled_decks=include_disabled_decks,
        )
        if include_new_cards:
            kwargs["include_new_cards"] = True
        if include_comparison_data:
            kwargs["include_comparison_data"] = True
        return get_rows(**kwargs)
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows for search from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_rows_for_deck_review_queue_backend_response(
    backend: object,
    *,
    deck_id: int,
    include_new_cards: bool,
) -> object | None:
    get_rows_raw = getattr(
        backend,
        "rwkv_review_input_rows_for_deck_review_queue_raw",
        None,
    )
    if callable(get_rows_raw) and hasattr(
        scheduler_pb2,
        "RwkvReviewInputRowsForDeckReviewQueueRequest",
    ):
        try:
            request = scheduler_pb2.RwkvReviewInputRowsForDeckReviewQueueRequest(
                deck_id=deck_id,
                include_disabled_decks=True,
                include_new_cards=include_new_cards,
            )
            raw = get_rows_raw(request.SerializeToString())
            response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
            response.ParseFromString(raw)
            return response
        except Exception:
            logger.debug(
                "failed to load RWKV review input rows for deck review queue from backend",
                exc_info=True,
            )
            return None

    get_rows = getattr(backend, "rwkv_review_input_rows_for_deck_review_queue", None)
    if not callable(get_rows):
        return None

    try:
        return get_rows(
            deck_id=deck_id,
            include_disabled_decks=True,
            include_new_cards=include_new_cards,
        )
    except Exception:
        logger.debug(
            "failed to load RWKV review input rows for deck review queue from backend",
            exc_info=True,
        )
        return None


def _rwkv_review_input_from_backend_row(row: object) -> RwkvReviewInput | None:
    card_id = _rwkv_backend_int(row, "card_id")
    if card_id is None:
        return None
    note_id = _rwkv_backend_int(row, "note_id")
    deck_id = _rwkv_backend_int(row, "deck_id")
    preset_id = _rwkv_backend_preset_id(row)
    target_retention = _rwkv_backend_probability(
        row,
        "target_retention",
        _RWKV_DEFAULT_TARGET_RETENTION,
    )
    state_kind = _rwkv_backend_non_empty_str(row, "current_state_kind")
    normal_state_kind = _rwkv_backend_non_empty_str(
        row,
        "current_normal_state_kind",
    )

    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card_id,
            note_id=note_id,
            deck_id=deck_id,
            preset_id=preset_id,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=_rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=_rwkv_backend_int(row, "card_type"),
        ),
        card_queue=_rwkv_backend_int(row, "card_queue"),
        card_due=_rwkv_backend_int(row, "card_due"),
        interval_days=_rwkv_backend_int(row, "interval_days"),
        ease_factor=_rwkv_backend_int(row, "ease_factor"),
        reps=_rwkv_backend_int(row, "reps"),
        lapses=_rwkv_backend_int(row, "lapses"),
        remaining_steps=_rwkv_backend_optional_int(row, "remaining_steps"),
        review_step_due_secs=_rwkv_backend_optional_int(row, "review_step_due_secs"),
        in_filtered_deck=_rwkv_backend_bool(row, "in_filtered_deck", False),
        day_offset=_rwkv_backend_int(row, "day_offset"),
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=_rwkv_backend_optional_int(row, "current_elapsed_days"),
        current_elapsed_seconds=_rwkv_backend_optional_int(
            row,
            "current_elapsed_seconds",
        ),
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_backend_bool(
            row,
            "enforce_grade_order",
            True,
        ),
    )


def _rwkv_backend_proto_target_retention(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
) -> float:
    return (
        row.target_retention
        if _valid_probability(row.target_retention)
        else _RWKV_DEFAULT_TARGET_RETENTION
    )


def _rwkv_queue_input_from_proto_row(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
    dynamic_target_retention: float | None,
) -> RwkvReviewInput:
    if row.HasField("current_elapsed_since_secs"):
        # The queue recalculates elapsed time from this timestamp after
        # preparation. Keep every other field in the cache key.
        static_row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row()
        static_row.CopyFrom(row)
        static_row.ClearField("current_elapsed_seconds")
        row = static_row
    return _cached_rwkv_queue_input(row.SerializeToString(), dynamic_target_retention)


@lru_cache(maxsize=_RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT)
def _cached_rwkv_queue_input(
    row_bytes: bytes, dynamic_target_retention: float | None
) -> RwkvReviewInput:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row.FromString(row_bytes)
    return _rwkv_review_input_from_backend_proto_row(row, dynamic_target_retention)


def _rwkv_review_input_from_backend_proto_row(
    row: scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row,
    dynamic_target_retention: float | None = None,
) -> RwkvReviewInput:
    preset_id = _stable_preset_id(row.preset_id) if row.preset_id else None
    target_retention = _rwkv_backend_proto_target_retention(row)
    if dynamic_target_retention is not None and not math.isclose(
        target_retention, dynamic_target_retention, rel_tol=0.0, abs_tol=1e-6
    ):
        target_retention = dynamic_target_retention
    state_kind = row.current_state_kind or None
    normal_state_kind = row.current_normal_state_kind or None
    memory = row.fsrs_memory_state if row.HasField("fsrs_memory_state") else None
    stability = (
        memory.stability_internal
        if memory is not None and memory.HasField("stability_internal")
        else memory.stability
        if memory is not None
        else 0.0
    )
    fsrs_memory_state = (
        (
            float(stability),
            float(memory.difficulty),
            float(memory.stability_fast)
            if memory.HasField("stability_fast")
            else float(stability),
        )
        if memory is not None
        else None
    )

    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=row.card_id,
            note_id=row.note_id,
            deck_id=row.deck_id,
            preset_id=preset_id,
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=_rwkv_review_state_for_scheduling_state(
            state_kind=state_kind,
            normal_state_kind=normal_state_kind,
            card_type=row.card_type,
        ),
        card_queue=row.card_queue,
        card_due=row.card_due,
        interval_days=row.interval_days,
        ease_factor=row.ease_factor,
        reps=row.reps,
        lapses=row.lapses,
        remaining_steps=row.remaining_steps
        if row.HasField("remaining_steps")
        else None,
        review_step_due_secs=row.review_step_due_secs
        if row.HasField("review_step_due_secs")
        else None,
        in_filtered_deck=row.in_filtered_deck,
        day_offset=row.day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=(
            row.current_elapsed_days if row.HasField("current_elapsed_days") else None
        ),
        current_elapsed_seconds=(
            row.current_elapsed_seconds
            if row.HasField("current_elapsed_seconds")
            else None
        ),
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_backend_bool(
            row,
            "enforce_grade_order",
            True,
        ),
        fsrs_memory_state=fsrs_memory_state,
        fsrs_parameters=tuple(row.fsrs_parameters),
        fsrs_historical_retention=(
            row.fsrs_historical_retention
            if row.HasField("fsrs_historical_retention")
            else None
        ),
    )


def _rwkv_backend_preset_id(row: object) -> int | None:
    preset_id = _rwkv_backend_non_empty_str(row, "preset_id")
    return _stable_preset_id(preset_id) if preset_id is not None else None


def _rwkv_backend_row_batch_size(row: object) -> int:
    batch_size = _rwkv_backend_int(row, "batch_size")
    return (
        batch_size
        if batch_size is not None and _valid_rwkv_review_batch_size(batch_size)
        else _DEFAULT_RWKV_REVIEW_BATCH_SIZE
    )


def _rwkv_backend_probability(row: object, name: str, default: float) -> float:
    value = getattr(row, name, None)
    return cast(float, value) if _valid_probability(value) else default


def _rwkv_backend_bool(row: object, name: str, default: bool) -> bool:
    has_field = getattr(row, "HasField", None)
    if callable(has_field):
        try:
            if not has_field(name):
                return default
        except ValueError:
            pass
    value = getattr(row, name, None)
    return value if isinstance(value, bool) else default


def _rwkv_backend_uint(row: object, name: str) -> int:
    value = _rwkv_backend_int(row, name)
    return value if value is not None and value >= 0 else 0


def _rwkv_backend_int(row: object, name: str) -> int | None:
    value = getattr(row, name, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rwkv_backend_optional_int(row: object, name: str) -> int | None:
    has_field = getattr(row, "HasField", None)
    if callable(has_field):
        try:
            if not has_field(name):
                return None
        except ValueError:
            pass
    return _rwkv_backend_int(row, name)


def _rwkv_backend_non_empty_str(row: object, name: str) -> str | None:
    value = getattr(row, name, None)
    return value if isinstance(value, str) and value else None


def _stats_graph_cards_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> list[RwkvStatsGraphCard]:
    return _rwkv_cards_for_ids(
        reviewer,
        card_ids,
        reason="stats graph",
        supported_state_filter=True,
        use_enabled_deck_filter=True,
    )


def _rwkv_cards_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
    supported_state_filter: bool = False,
    use_enabled_deck_filter: bool = False,
) -> list[RwkvStatsGraphCard]:
    rows = _rwkv_card_rows_for_ids(
        reviewer,
        card_ids,
        reason=reason,
        supported_state_filter=supported_state_filter,
        enabled_deck_ids=(
            _rwkv_enabled_deck_id_filter(reviewer) if use_enabled_deck_filter else None
        ),
    )
    if rows is None:
        return []

    card_order = {card_id: index for index, card_id in enumerate(card_ids)}
    cards = [card for row in rows if (card := _stats_graph_card_from_row(row))]
    missing_review_time_ids = [
        card.id for card in cards if card.last_review_time is None
    ]
    latest_review_times = _latest_eligible_review_times_for_cards(
        reviewer,
        missing_review_time_ids,
        reason=reason,
    )
    if latest_review_times:
        cards = [
            replace(card, last_review_time=latest_review_times[card.id])
            if card.last_review_time is None and card.id in latest_review_times
            else card
            for card in cards
        ]

    return sorted(
        cards,
        key=lambda card: card_order.get(card.id, len(card_order)),
    )


def _rwkv_card_rows_for_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
    supported_state_filter: bool = False,
    enabled_deck_ids: set[int] | None = None,
) -> list[Sequence[object]] | None:
    if not card_ids:
        return []
    if enabled_deck_ids is not None and not enabled_deck_ids:
        return []

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return []

    try:
        start = time.monotonic()
        logger.debug(
            "RWKV %s card bulk load started: cards=%s",
            reason,
            len(card_ids),
        )
        rows = all_rows(
            f"""
select cards.id, cards.nid, did, odid, type, queue, due, odue, ivl, factor, reps, lapses, cards.data,
       ({_rwkv_history_reset_after_sql("cards")}),
       case when type in ({int(CARD_TYPE_LRN)}, {int(CARD_TYPE_RELEARNING)}) and queue = {int(QUEUE_TYPE_REV)} then
         (odid = 0 and left % 1000 = 0) or
         (case when json_valid(cards.data) then json_type(cards.data, '$.review_step_secs') = 'integer' end)
       end as review_queue_step
from cards
where cards.id in {ids2str(card_ids)}
{_rwkv_supported_state_sql_filter() if supported_state_filter else ""}
{_rwkv_enabled_deck_sql_filter(enabled_deck_ids)}
"""
        )
        logger.debug(
            "RWKV %s card bulk load finished: cards=%s rows=%s elapsed_ms=%.1f",
            reason,
            len(card_ids),
            len(rows),
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.debug("failed to bulk-load cards for RWKV %s", reason)
        return None

    return cast(list[Sequence[object]], rows)


def _rwkv_supported_state_sql_filter() -> str:
    return f"""
  and (
    (type = {int(CARD_TYPE_NEW)} and queue = {int(QUEUE_TYPE_NEW)})
    or
    (type = {int(CARD_TYPE_REV)} and queue in ({int(QUEUE_TYPE_REV)}, {int(QUEUE_TYPE_SUSPENDED)}))
    or (type = {int(CARD_TYPE_LRN)} and queue in ({int(QUEUE_TYPE_LRN)}, {int(QUEUE_TYPE_DAY_LEARN_RELEARN)}))
    or (type = {int(CARD_TYPE_RELEARNING)} and queue in ({int(QUEUE_TYPE_LRN)}, {int(QUEUE_TYPE_DAY_LEARN_RELEARN)}))
    or review_queue_step
  )
"""


def _rwkv_enabled_deck_sql_filter(enabled_deck_ids: set[int] | None) -> str:
    if enabled_deck_ids is None:
        return ""

    return (
        "\n  and (case when odid != 0 then odid else did end) "
        f"in {ids2str(sorted(enabled_deck_ids))}"
    )


def _rwkv_enabled_deck_id_filter(reviewer: object) -> set[int] | None:
    all_deck_ids = _all_deck_ids(reviewer)
    if all_deck_ids is None:
        return None

    enabled_deck_ids = {
        deck_id for deck_id in all_deck_ids if _rwkv_deck_id_enabled(reviewer, deck_id)
    }
    if len(enabled_deck_ids) == len(all_deck_ids):
        return None

    return enabled_deck_ids


def _all_deck_ids(reviewer: object) -> set[int] | None:
    col = _collection(reviewer)
    decks = getattr(col, "decks", None)
    all_names_and_ids = getattr(decks, "all_names_and_ids", None)
    if callable(all_names_and_ids):
        try:
            values = all_names_and_ids()
        except Exception:
            logger.debug("failed to read deck ids for RWKV deck SQL filter")
        else:
            deck_ids = {
                deck_id
                for value in values
                if isinstance((deck_id := getattr(value, "id", None)), int)
                and not isinstance(deck_id, bool)
            }
            if deck_ids:
                return deck_ids

    all_decks = getattr(decks, "all", None)
    if not callable(all_decks):
        return None

    try:
        values = all_decks()
    except Exception:
        logger.debug("failed to read decks for RWKV deck SQL filter")
        return None

    deck_ids = {
        deck_id
        for value in values
        if isinstance(value, dict)
        and isinstance((deck_id := value.get("id")), int)
        and not isinstance(deck_id, bool)
    }
    return deck_ids if deck_ids else None


def _rwkv_deck_id_enabled(reviewer: object, deck_id: int) -> bool:
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    return isinstance(deck_config, dict) and _rwkv_review_config_active(deck_config)


def _latest_eligible_review_times_for_cards(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    reason: str,
) -> dict[int, int]:
    if not card_ids:
        return {}

    col = _collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows):
        return {}

    try:
        start = time.monotonic()
        logger.debug(
            "RWKV %s latest eligible revlog load started: cards=%s",
            reason,
            len(card_ids),
        )
        rows = all_rows(
            f"""
select r.cid, max(r.id)
from revlog r
join cards c on c.id = r.cid
where r.cid in {ids2str(card_ids)}
  and c.type != 0
  and {_rwkv_historical_answer_sql_condition("r")}
  and r.id > coalesce((select max(id) from revlog where cid = r.cid and type = 4 and ease = 0 and factor = 0), 0)
  and r.id > ({_rwkv_history_reset_after_sql()})
group by r.cid
"""
        )
        logger.debug(
            "RWKV %s latest eligible revlog load finished: cards=%s rows=%s "
            "elapsed_ms=%.1f",
            reason,
            len(card_ids),
            len(rows),
            (time.monotonic() - start) * 1000,
        )
    except Exception:
        logger.debug("failed to load latest eligible revlogs for RWKV %s", reason)
        return {}

    review_times: dict[int, int] = {}
    for row in rows:
        if len(row) != 2:
            continue
        card_id, revlog_id = row
        if (
            isinstance(card_id, int)
            and not isinstance(card_id, bool)
            and isinstance(revlog_id, int)
            and not isinstance(revlog_id, bool)
        ):
            review_times[card_id] = max(0, revlog_id // 1000)

    return review_times


def _stats_graph_card_fields_from_row(
    row: Sequence[object],
) -> RwkvStatsGraphCardFields | None:
    if len(row) not in (13, 14, 15):
        return None

    (
        card_id,
        note_id,
        deck_id,
        original_deck_id,
        card_type,
        queue,
        due,
        original_due,
        interval_days,
        ease_factor,
        reps,
        lapses,
        data,
    ) = row[:13]
    reset_after = row[13] if len(row) >= 14 else None
    int_values = (
        card_id,
        note_id,
        deck_id,
        original_deck_id,
        card_type,
        queue,
        due,
        original_due,
        interval_days,
        ease_factor,
        reps,
        lapses,
    )
    if not all(isinstance(value, int) for value in int_values):
        return None

    return RwkvStatsGraphCardFields(
        id=cast(int, card_id),
        nid=cast(int, note_id),
        did=cast(int, deck_id),
        odid=cast(int, original_deck_id),
        type=cast(int, card_type),
        queue=cast(int, queue),
        due=cast(int, due),
        odue=cast(int, original_due),
        ivl=cast(int, interval_days),
        factor=cast(int, ease_factor),
        reps=cast(int, reps),
        lapses=cast(int, lapses),
        last_review_time=_stats_graph_last_review_time(data, reset_after),
        review_queue_step=len(row) == 15 and bool(row[14]),
    )


def _stats_graph_card_from_row(row: Sequence[object]) -> RwkvStatsGraphCard | None:
    fields = _stats_graph_card_fields_from_row(row)
    if fields is None:
        return None

    return RwkvStatsGraphCard(
        id=fields.id,
        nid=fields.nid,
        did=fields.did,
        odid=fields.odid,
        type=fields.type,
        queue=fields.queue,
        due=fields.due,
        odue=fields.odue,
        ivl=fields.ivl,
        factor=fields.factor,
        reps=fields.reps,
        lapses=fields.lapses,
        last_review_time=fields.last_review_time,
        review_queue_step=fields.review_queue_step,
    )


def _stats_graph_last_review_time(
    data: object, effective_reset_after: object = None
) -> int | None:
    if not isinstance(data, str) or not data:
        return None

    try:
        card_data = json.loads(data)
        value = card_data.get("lrt")
        reset_after = (
            effective_reset_after
            if effective_reset_after is not None
            else card_data.get("rwkv_reset_after")
        )
    except (AttributeError, json.JSONDecodeError, TypeError):
        return None

    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and isinstance(reset_after, int)
        and not isinstance(reset_after, bool)
        and value * 1000 <= reset_after
    ):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _stats_graph_scheduling_states(
    card: RwkvStatsGraphCard,
    timing: object,
    *,
    include_suspended_review: bool = False,
) -> SchedulingStates | None:
    states = SchedulingStates()

    if card.type == int(CARD_TYPE_NEW) and card.queue == int(QUEUE_TYPE_NEW):
        states.current.normal.new.SetInParent()
        return states

    if card.type == int(CARD_TYPE_REV) and card.queue in (
        int(QUEUE_TYPE_REV),
        int(QUEUE_TYPE_SUSPENDED),
    ):
        if card.queue == int(QUEUE_TYPE_SUSPENDED) and not include_suspended_review:
            return None
        elapsed_days = _stats_graph_elapsed_days(card, timing)
        if elapsed_days is None:
            return states
        review = states.current.normal.review
        review.scheduled_days = max(0, card.ivl)
        review.elapsed_days = elapsed_days
        review.ease_factor = card.factor / 1000
        review.lapses = max(0, card.lapses)
        return states

    if card.type == int(CARD_TYPE_LRN) and card.queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_seconds = _stats_graph_elapsed_seconds(card, timing)
        if elapsed_seconds is None:
            return states
        learning = states.current.normal.learning
        learning.elapsed_secs = elapsed_seconds
        return states

    if card.type == int(CARD_TYPE_RELEARNING) and card.queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = _stats_graph_elapsed_days(card, timing)
        elapsed_seconds = _stats_graph_elapsed_seconds(card, timing)
        if elapsed_days is None or elapsed_seconds is None:
            return states
        relearning = states.current.normal.relearning
        relearning.review.scheduled_days = max(0, card.ivl)
        relearning.review.elapsed_days = elapsed_days
        relearning.review.ease_factor = card.factor / 1000
        relearning.review.lapses = max(0, card.lapses)
        relearning.learning.elapsed_secs = elapsed_seconds
        return states

    return None


def _rwkv_review_input_for_stats_graph_card(
    *,
    card: RwkvStatsGraphCard,
    deck_config: dict[str, object],
    timing: object,
    resolved_preset_id: str | None = None,
    include_suspended_review: bool = False,
    state_fields: tuple[object, str | None, int | None, int | None] | None = None,
) -> RwkvReviewInput | None:
    state_kind, normal_state_kind, elapsed_days, elapsed_seconds = (
        state_fields
        or _rwkv_state_fields_for_stats_graph_card(
            card,
            timing,
            include_suspended_review=include_suspended_review,
            first_review_elapsed_from_card_creation=(
                _rwkv_review_first_review_elapsed_from_card_creation(deck_config)
            ),
        )
    )
    if state_kind is _UNSUPPORTED_RWKV_STATE:
        return None

    deck_id = card.current_deck_id()
    target_retention = _rwkv_target_retention_for_deck_config(deck_config)
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=card.nid,
            deck_id=deck_id,
            preset_id=_rwkv_preset_id_for_stats_graph_card(
                deck_config,
                resolved_preset_id,
            ),
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=_rwkv_review_state_for_scheduling_state(
            state_kind=cast(str | None, state_kind),
            normal_state_kind=normal_state_kind,
            card_type=card.type,
        ),
        card_queue=card.queue,
        card_due=card.due,
        interval_days=card.ivl,
        ease_factor=card.factor,
        reps=card.reps,
        lapses=card.lapses,
        day_offset=_day_offset_from_timing(timing),
        current_state_kind=cast(str | None, state_kind),
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_review_enforce_grade_order_config(deck_config),
    )


def _rwkv_review_input_for_stats_graph_fields(
    *,
    fields: RwkvStatsGraphCardFields,
    deck_config: dict[str, object],
    timing: object,
    resolved_preset_id: str | None = None,
    state_fields: tuple[object, str | None, int | None, int | None] | None = None,
) -> RwkvReviewInput | None:
    state_kind, normal_state_kind, elapsed_days, elapsed_seconds = (
        state_fields
        or _rwkv_state_fields_for_stats_graph_fields(
            fields,
            timing,
            include_suspended_review=True,
            first_review_elapsed_from_card_creation=(
                _rwkv_review_first_review_elapsed_from_card_creation(deck_config)
            ),
        )
    )
    if state_kind is _UNSUPPORTED_RWKV_STATE:
        return None

    deck_id = fields.current_deck_id()
    target_retention = _rwkv_target_retention_for_deck_config(deck_config)
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=fields.id,
            note_id=fields.nid,
            deck_id=deck_id,
            preset_id=_rwkv_preset_id_for_stats_graph_card(
                deck_config,
                resolved_preset_id,
            ),
        ),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=_rwkv_review_state_for_scheduling_state(
            state_kind=cast(str | None, state_kind),
            normal_state_kind=normal_state_kind,
            card_type=fields.type,
        ),
        card_queue=fields.queue,
        card_due=fields.due,
        interval_days=fields.ivl,
        ease_factor=fields.factor,
        reps=fields.reps,
        lapses=fields.lapses,
        day_offset=_day_offset_from_timing(timing),
        current_state_kind=cast(str | None, state_kind),
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=elapsed_days,
        current_elapsed_seconds=elapsed_seconds,
        target_retentions=(
            target_retention,
            target_retention,
            target_retention,
            target_retention,
        ),
        enforce_grade_order=_rwkv_review_enforce_grade_order_config(deck_config),
    )


_UNSUPPORTED_RWKV_STATE = object()


def _rwkv_state_fields_for_stats_graph_card(
    card: RwkvStatsGraphCard,
    timing: object,
    *,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool = False,
) -> tuple[object, str | None, int | None, int | None]:
    return _rwkv_state_fields_for_stats_graph_values(
        card_id=card.id,
        card_type=card.type,
        queue=QUEUE_TYPE_LRN if card.review_queue_step else card.queue,
        last_review_time=card.last_review_time,
        timing=timing,
        include_suspended_review=include_suspended_review,
        first_review_elapsed_from_card_creation=(
            first_review_elapsed_from_card_creation
        ),
    )


def _rwkv_state_fields_for_stats_graph_fields(
    fields: RwkvStatsGraphCardFields,
    timing: object,
    *,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool = False,
) -> tuple[object, str | None, int | None, int | None]:
    return _rwkv_state_fields_for_stats_graph_values(
        card_id=fields.id,
        card_type=fields.type,
        queue=QUEUE_TYPE_LRN if fields.review_queue_step else fields.queue,
        last_review_time=fields.last_review_time,
        timing=timing,
        include_suspended_review=include_suspended_review,
        first_review_elapsed_from_card_creation=(
            first_review_elapsed_from_card_creation
        ),
    )


def _rwkv_state_fields_for_stats_graph_values(
    *,
    card_id: int,
    card_type: int,
    queue: int,
    last_review_time: int | None,
    timing: object,
    include_suspended_review: bool,
    first_review_elapsed_from_card_creation: bool,
) -> tuple[object, str | None, int | None, int | None]:
    if card_type == int(CARD_TYPE_NEW) and queue == int(QUEUE_TYPE_NEW):
        elapsed_seconds = (
            _elapsed_seconds_since_card_created_for_timing(
                timing,
                card_id,
            )
            if first_review_elapsed_from_card_creation
            else None
        )
        if first_review_elapsed_from_card_creation and elapsed_seconds is None:
            return None, None, None, None
        elapsed_days = (
            elapsed_seconds // 86_400 if elapsed_seconds is not None else None
        )
        return "normal", "new", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_REV) and queue in (
        int(QUEUE_TYPE_REV),
        int(QUEUE_TYPE_SUSPENDED),
    ):
        if queue == int(QUEUE_TYPE_SUSPENDED) and not include_suspended_review:
            return _UNSUPPORTED_RWKV_STATE, None, None, None
        elapsed_days = _stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "review", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_LRN) and queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = _stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "learning", elapsed_days, elapsed_seconds

    if card_type == int(CARD_TYPE_RELEARNING) and queue in (
        int(QUEUE_TYPE_LRN),
        int(QUEUE_TYPE_DAY_LEARN_RELEARN),
    ):
        elapsed_days = _stats_graph_elapsed_days_for_review_time(
            last_review_time,
            timing,
        )
        elapsed_seconds = _stats_graph_elapsed_seconds_for_review_time(last_review_time)
        if elapsed_days is None or elapsed_seconds is None:
            return None, None, None, None
        return "normal", "relearning", elapsed_days, elapsed_seconds

    return _UNSUPPORTED_RWKV_STATE, None, None, None


def _rwkv_target_retention_for_deck_config(deck_config: dict[str, object]) -> float:
    value = deck_config.get("desiredRetention", deck_config.get("desired_retention"))
    return (
        cast(float, value)
        if _valid_probability(value)
        else _RWKV_DEFAULT_TARGET_RETENTION
    )


def _rwkv_preset_id_for_stats_graph_card(
    deck_config: dict[str, object],
    resolved_preset_id: str | None,
) -> int | None:
    if resolved_preset_id is not None:
        return _stable_preset_id(resolved_preset_id)

    value = deck_config.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _day_offset_from_timing(timing: object) -> int | None:
    days_elapsed = getattr(timing, "days_elapsed", None)
    return days_elapsed if isinstance(days_elapsed, int) else None


def _stats_graph_elapsed_days(card: RwkvStatsGraphCard, timing: object) -> int | None:
    return _stats_graph_elapsed_days_for_review_time(card.last_review_time, timing)


def _stats_graph_elapsed_days_for_review_time(
    last_review_time: int | None,
    timing: object,
) -> int | None:
    next_day_at = getattr(timing, "next_day_at", None)
    if isinstance(last_review_time, int) and isinstance(next_day_at, int):
        return max(0, next_day_at - last_review_time) // 86_400

    return None


def _stats_graph_elapsed_seconds(
    card: RwkvStatsGraphCard, timing: object
) -> int | None:
    return _stats_graph_elapsed_seconds_for_review_time(card.last_review_time)


def _stats_graph_elapsed_seconds_for_review_time(
    last_review_time: int | None,
) -> int | None:
    return _elapsed_seconds_since_review_time(last_review_time)


def _elapsed_since_card_last_review(
    reviewer: object,
    card: object,
) -> tuple[int | None, int | None]:
    last_review_time = getattr(card, "last_review_time", None)
    reset_after = getattr(card, "rwkv_history_reset_after", None)
    if (
        isinstance(last_review_time, int)
        and not isinstance(last_review_time, bool)
        and isinstance(reset_after, int)
        and not isinstance(reset_after, bool)
        and last_review_time * 1000 <= reset_after
    ):
        last_review_time = None
    if not isinstance(last_review_time, int) or isinstance(last_review_time, bool):
        card_id = _card_id(card)
        previous = (
            _latest_eligible_review_for_card(reviewer, card_id)
            if card_id is not None
            else None
        )
        last_review_time = previous[0] // 1000 if previous is not None else None

    return (
        _stats_graph_elapsed_days_for_review_time(
            last_review_time,
            _timing_today(reviewer),
        ),
        _elapsed_seconds_since_review_time(last_review_time),
    )


def _elapsed_seconds_since_review_time(last_review_time: object) -> int | None:
    if not isinstance(last_review_time, int) or isinstance(last_review_time, bool):
        return None

    now = int(time.time())
    return max(0, now - last_review_time)


def _stats_graph_reviewer_context(
    *,
    deck_config: dict[str, object],
    states: SchedulingStates,
    timing: object,
    resolved_preset_id: str | None = None,
) -> object:
    return SimpleNamespace(
        _rwkv_resolved_preset_id=resolved_preset_id,
        _v3=SimpleNamespace(states=states),
        mw=SimpleNamespace(
            col=SimpleNamespace(
                decks=SimpleNamespace(
                    config_dict_for_deck_id=lambda deck_id: deck_config
                ),
                sched=SimpleNamespace(_timing_today=lambda: timing),
            )
        ),
    )


def _stats_graph_card_ids(reviewer: object, search: str) -> list[int]:
    col = _collection(reviewer)
    find_cards = getattr(col, "find_cards", None)
    if not callable(find_cards):
        return []

    try:
        start = time.monotonic()
        logger.debug("RWKV stats card search started: search=%r", search)
        card_ids = [
            int(card_id)
            for card_id in find_cards(search, order=False)
            if isinstance(card_id, int)
        ]
        logger.debug(
            "RWKV stats card search finished: search=%r cards=%s elapsed_ms=%.1f",
            search,
            len(card_ids),
            (time.monotonic() - start) * 1000,
        )
        return card_ids
    except Exception:
        logger.debug("failed to search cards for RWKV stats graph")
        return []


def _predict_review_batch(
    candidates: Sequence[RwkvReviewCandidate],
    *,
    state_token: _ReviewerBackendPredictionStateToken | None = None,
) -> Sequence[RwkvReviewPrediction | None]:
    backend = state_token.backend if state_token is not None else _reviewer_backend
    if backend is None:
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return [None] * len(candidates)

    with _try_reviewer_backend_prediction_access(
        expected_backend=backend,
        expected_state_token=state_token,
    ) as current_backend:
        if current_backend is None:
            logger.debug("RWKV review batch prediction skipped: backend busy")
            if state_token is not None:
                _raise_reviewer_backend_prediction_unavailable(state_token)
            return [None] * len(candidates)
        state_generation = _reviewer_backend_state_generation(current_backend)
        predictions = _predict_review_batch_with_backend(candidates, current_backend)
        if _reviewer_backend_prediction_access_is_current(
            current_backend,
            expected_state_generation=state_generation,
            expected_state_token=state_token,
        ):
            return predictions
        if state_token is not None:
            raise _ReviewerBackendPredictionAborted
        return [None] * len(candidates)


def _predict_review_batch_with_backend(
    candidates: Sequence[RwkvReviewCandidate],
    backend: RwkvReviewerBackend,
) -> Sequence[RwkvReviewPrediction | None]:
    predict_reviews = getattr(backend, "predict_reviews", None)
    if callable(predict_reviews):
        start = time.monotonic()
        predictions = predict_reviews(candidates)
        logger.debug(
            "RWKV review batch predicted: size=%s backend=%s path=batch "
            "elapsed_ms=%.1f",
            len(candidates),
            type(backend).__name__,
            (time.monotonic() - start) * 1000,
        )
        return predictions

    start = time.monotonic()
    predictions = [
        backend.predict_review(
            reviewer=candidate.reviewer,
            card=candidate.card,
        )
        for candidate in candidates
    ]
    logger.debug(
        "RWKV review batch predicted: size=%s backend=%s path=per-card elapsed_ms=%.1f",
        len(candidates),
        type(backend).__name__,
        (time.monotonic() - start) * 1000,
    )
    return predictions


def _card_for_id(reviewer: object, card_id: int) -> object | None:
    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    get_card = getattr(col, "get_card", None)
    if not callable(get_card):
        return None

    try:
        return get_card(card_id)
    except Exception:
        logger.debug("failed to load card for RWKV queue ordering: card_id=%s", card_id)
        return None


def _set_rwkv_review_queue_scores(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    fresh_for_backend_state: bool = True,
    collection_backend: object | None = None,
    collection: object | None = None,
    collection_owner: object | None = None,
    score_config_key: RwkvReviewQueueScoreConfigKey | None = None,
    is_current: Callable[[], bool] | None = None,
) -> bool:
    if collection is None:
        collection = _collection(reviewer)
    scoped_reviewer = _reviewer_scoped_to_collection(reviewer, collection)
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(collection, "_backend", None)
    )
    request = _rwkv_score_request(
        scoped_reviewer,
        deck_id,
        scores,
        target_retentions_by_card_id=target_retentions_by_card_id,
    )
    if scores and score_config_key is None:
        score_config_key = _rwkv_review_queue_score_config_key(
            scoped_reviewer,
            deck_id,
        )
    if not _rwkv_collection_identity_is_current(
        collection_owner=collection_owner,
        collection=collection,
        collection_backend=backend,
    ):
        return False

    target_retentions_by_card_id = target_retentions_by_card_id or {}
    with _reviewer_backend_state_lock:
        if (
            not _rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        set_scores_raw = getattr(backend, "set_rwkv_review_queue_scores_raw", None)
        if callable(set_scores_raw):
            set_scores_raw(request.SerializeToString())
        else:
            set_scores = getattr(backend, "set_rwkv_review_queue_scores", None)
            if not callable(set_scores):
                return False

            set_scores(
                deck_id=deck_id,
                scores=list(request.scores),
            )
        if (
            not _rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        _ensure_rwkv_review_collection_scope(scoped_reviewer)
        _clear_rwkv_review_queue_score_cache()
        if scores:
            assert score_config_key is not None
            _rwkv_review_queue_score_maps[deck_id] = {
                card_id: retrievability for card_id, retrievability in scores
            }
            targets_for_scores = {
                card_id: target_retention
                for card_id, _ in scores
                if (target_retention := target_retentions_by_card_id.get(card_id))
                is not None
                and _valid_probability(target_retention)
            }
            if targets_for_scores:
                _rwkv_review_queue_target_maps[deck_id] = targets_for_scores
            _rwkv_review_queue_score_config_keys[deck_id] = score_config_key
            if fresh_for_backend_state:
                _rwkv_review_queue_score_generations[deck_id] = (
                    _reviewer_backend_state_generation()
                )
    return True


def _patch_answered_card_rwkv_review_queue_score(
    reviewer: object,
    deck_id: int,
    card_id: int,
    retrievability: float | None,
    *,
    target_retention: float | None,
) -> bool:
    backend = getattr(_collection(reviewer), "_backend", None)
    request_type = getattr(
        scheduler_pb2,
        "RwkvAnsweredCardQueueScorePatchRequest",
        None,
    )
    if request_type is None:
        return False

    request = request_type(deck_id=deck_id, card_id=card_id)
    if retrievability is not None:
        score_request = _rwkv_score_request(
            reviewer,
            deck_id,
            [(card_id, retrievability)],
            target_retentions_by_card_id=(
                {card_id: target_retention} if target_retention is not None else None
            ),
        )
        request.score.CopyFrom(score_request.scores[0])

    patch_raw = getattr(
        backend,
        "patch_answered_card_rwkv_review_queue_score_raw",
        None,
    )
    if callable(patch_raw):
        patch_raw(request.SerializeToString())
    else:
        patch = getattr(
            backend,
            "patch_answered_card_rwkv_review_queue_score",
            None,
        )
        if not callable(patch):
            return False
        patch(
            deck_id=deck_id,
            card_id=card_id,
            score=request.score if request.HasField("score") else None,
        )

    scores = _rwkv_review_queue_score_maps.get(deck_id)
    if scores is not None:
        if retrievability is None:
            scores.pop(card_id, None)
        else:
            scores[card_id] = retrievability
        if not scores:
            _rwkv_review_queue_score_maps.pop(deck_id, None)
            _rwkv_review_queue_score_config_keys.pop(deck_id, None)

    targets = _rwkv_review_queue_target_maps.get(deck_id)
    if target_retention is None:
        if targets is not None:
            targets.pop(card_id, None)
            if not targets:
                _rwkv_review_queue_target_maps.pop(deck_id, None)
    else:
        _rwkv_review_queue_target_maps.setdefault(deck_id, {})[card_id] = (
            target_retention
        )
    _rwkv_review_queue_score_generations.pop(deck_id, None)
    return True


def _rwkv_score_request(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
    request = scheduler_pb2.RwkvReviewQueueScoresRequest(deck_id=deck_id)
    intervening_reviews_by_card_id = (
        _queue_intervening_reviews_by_card_id(reviewer, deck_id) if scores else {}
    )
    target_retentions_by_card_id = target_retentions_by_card_id or {}
    for card_id, retrievability in scores:
        score = request.scores.add(card_id=card_id, retrievability=retrievability)
        intervening_reviews = intervening_reviews_by_card_id.get(card_id)
        if intervening_reviews is not None:
            score.intervening_reviews = intervening_reviews
        target_retention = target_retentions_by_card_id.get(card_id)
        if _valid_probability(target_retention):
            score.target_retention = target_retention
    return request


def _set_rwkv_deck_count_scores(
    reviewer: object,
    deck_id: int,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    collection_backend: object | None = None,
    collection: object | None = None,
    collection_owner: object | None = None,
    is_current: Callable[[], bool] | None = None,
) -> bool:
    if collection is None:
        collection = _collection(reviewer)
    scoped_reviewer = _reviewer_scoped_to_collection(reviewer, collection)
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(collection, "_backend", None)
    )
    requests = [
        _rwkv_score_request(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )
    ]
    child_ids = [
        child_id
        for child_id in _deck_tree_ids(scoped_reviewer, deck_id)
        if child_id != deck_id
    ]
    if child_ids:
        # Predictions are shared, but repeat spacing uses the same history as
        # opening each deck. Passing the parent's intervening counts to a child
        # would incorrectly include answers from its siblings.
        card_decks = (
            dict(
                getattr(collection, "db").all(
                    f"select id, did from cards where id in {ids2str([card_id for card_id, _ in scores])}"
                )
            )
            if scores
            else {}
        )
        for child_id in child_ids:
            scope = set(_deck_tree_ids(scoped_reviewer, child_id))
            child_scores = [
                (card_id, score)
                for card_id, score in scores
                if card_decks.get(card_id) in scope
            ]
            requests.append(
                _rwkv_score_request(
                    scoped_reviewer,
                    child_id,
                    child_scores,
                    target_retentions_by_card_id=target_retentions_by_card_id,
                )
            )
    if not _rwkv_collection_identity_is_current(
        collection_owner=collection_owner,
        collection=collection,
        collection_backend=backend,
    ):
        return False

    with _reviewer_backend_state_lock:
        if (
            not _rwkv_collection_identity_is_current(
                collection_owner=collection_owner,
                collection=collection,
                collection_backend=backend,
            )
            or is_current is not None
            and not is_current()
        ):
            return False
        set_scores_raw = getattr(backend, "set_rwkv_deck_count_scores_raw", None)
        set_scores = getattr(backend, "set_rwkv_deck_count_scores", None)
        if not callable(set_scores_raw) and not callable(set_scores):
            return False
        for request in requests:
            if callable(set_scores_raw):
                set_scores_raw(request.SerializeToString())
            else:
                assert callable(set_scores)
                set_scores(deck_id=request.deck_id, scores=list(request.scores))
        return _rwkv_collection_identity_is_current(
            collection_owner=collection_owner,
            collection=collection,
            collection_backend=backend,
        ) and (is_current is None or is_current())


def _queue_intervening_reviews_by_card_id(
    reviewer: object,
    deck_id: int,
) -> dict[int, int]:
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict):
        return {}

    min_intervening_reviews = _rwkv_review_min_intervening_reviews(deck_config)
    if min_intervening_reviews <= 0:
        return {}

    intervening_reviews = {
        card_id: reviews
        for card_id, reviews in _session_intervening_reviews_by_card_id(
            reviewer,
            max_intervening_reviews=min_intervening_reviews - 1,
        ).items()
        if reviews < min_intervening_reviews
    }
    intervening_reviews.update(
        _revlog_intervening_reviews_by_card_id(
            reviewer,
            deck_id,
            min_intervening_reviews,
        )
    )
    return intervening_reviews


def _revlog_intervening_reviews_by_card_id(
    reviewer: object,
    deck_id: int,
    review_count: int,
) -> dict[int, int]:
    col = _collection(reviewer)
    db = getattr(col, "db", None)
    all_rows = getattr(db, "all", None)
    if not callable(all_rows) or review_count <= 0:
        return {}

    deck_ids = _deck_tree_ids(reviewer, deck_id)
    effective_deck_sql = "(case when c.odid != 0 then c.odid else c.did end)"
    deck_clause = f"and {effective_deck_sql} in {ids2str(deck_ids)}" if deck_ids else ""
    try:
        rows = all_rows(
            f"""
select r.cid
from revlog r
join cards c on c.id = r.cid
where {_rwkv_historical_answer_sql_condition("r")}
  {deck_clause}
order by r.id desc, r.cid desc
limit ?
""",
            review_count,
        )
    except Exception:
        logger.debug(
            "failed to read recent RWKV review cards: deck_id=%s review_count=%s",
            deck_id,
            review_count,
        )
        return {}

    intervening_reviews: dict[int, int] = {}
    for index, row in enumerate(rows):
        card_id = _valid_card_id(row[0] if isinstance(row, Sequence) else row)
        if card_id is not None and card_id not in intervening_reviews:
            intervening_reviews[card_id] = index
    return intervening_reviews


def _session_intervening_reviews_by_card_id(
    reviewer: object,
    *,
    max_intervening_reviews: int | None = None,
) -> dict[int, int]:
    answered_ids = _session_answered_ids(
        reviewer,
        max_items=(
            max_intervening_reviews + 1 if max_intervening_reviews is not None else None
        ),
    )
    if not answered_ids:
        return {}

    last_answer_index_by_card_id: dict[int, int] = {}
    for index, card_id in enumerate(answered_ids):
        last_answer_index_by_card_id[card_id] = index

    answered_count = len(answered_ids)
    return {
        card_id: max(0, answered_count - answer_index - 1)
        for card_id, answer_index in last_answer_index_by_card_id.items()
    }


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
        if (card_id := _valid_card_id(value)) is not None
    ]


def _set_rwkv_stats_graph_scores(
    reviewer: object,
    search: str,
    scores: Sequence[tuple[int, float]],
    *,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    intervening_reviews_by_card_id: Mapping[int, int] | None = None,
    curve_due_card_ids: AbstractSet[int] = frozenset(),
    curve_retrievabilities_by_card_id: Mapping[int, float] | None = None,
    instant_due: bool = False,
    collection_backend: object | None = None,
) -> int:
    if collection_backend is None:
        mw = getattr(reviewer, "mw", None)
        col = getattr(mw, "col", None)
        collection_backend = getattr(col, "_backend", None)
    set_scores = getattr(
        collection_backend,
        "set_rwkv_stats_graph_scores",
        None,
    )
    if not callable(set_scores):
        return 0

    target_retentions_by_card_id = target_retentions_by_card_id or {}
    intervening_reviews_by_card_id = intervening_reviews_by_card_id or {}
    curve_retrievabilities_by_card_id = curve_retrievabilities_by_card_id or {}
    score_messages: list[scheduler_pb2.RwkvStatsGraphScoresRequest.Score] = []
    for card_id, retrievability in scores:
        score = scheduler_pb2.RwkvStatsGraphScoresRequest.Score(
            card_id=card_id,
            retrievability=retrievability,
        )
        target_retention = target_retentions_by_card_id.get(card_id)
        if _valid_probability(target_retention):
            score.target_retention = target_retention
        intervening_reviews = intervening_reviews_by_card_id.get(card_id)
        if isinstance(intervening_reviews, int) and intervening_reviews >= 0:
            score.intervening_reviews = intervening_reviews
        if card_id in curve_due_card_ids:
            score.curve_due = True
        curve_retrievability = curve_retrievabilities_by_card_id.get(card_id)
        if _valid_probability(curve_retrievability):
            score.curve_retrievability = curve_retrievability
        score_messages.append(score)

    return set_scores(
        search=search,
        scores=score_messages,
        instant_due=instant_due,
    )


def _set_rwkv_stats_graph_scores_if_current(
    reviewer: object,
    search: str,
    scores: Sequence[tuple[int, float]],
    *,
    state_token: _ReviewerBackendPredictionStateToken,
    target_retentions_by_card_id: Mapping[int, float] | None = None,
    intervening_reviews_by_card_id: Mapping[int, int] | None = None,
    curve_due_card_ids: AbstractSet[int] = frozenset(),
    curve_scores: Sequence[tuple[int, float]] = (),
    instant_due: bool = False,
    reuse_generation: int = 0,
    wait_budget: _BackendWaitBudget | None = None,
) -> int | None:
    """Return the installed generation, or None if publication was unsafe.

    Without a wait budget, a busy backend fails publication immediately.
    """

    if (
        getattr(reviewer, "mw", None) is not state_token.collection_owner
        or state_token.collection_backend is None
    ):
        return None
    with _try_reviewer_backend_prediction_access(
        expected_state_token=state_token,
        wait_budget=wait_budget,
    ) as backend:
        if backend is None:
            return None
        with _reviewer_backend_state_lock:
            if not _reviewer_backend_prediction_access_is_current(
                backend,
                expected_state_token=state_token,
            ) or not _rwkv_review_queue_context_epochs_are_current(state_token):
                return None
            reuse = getattr(
                state_token.collection_backend, "reuse_rwkv_stats_graph_scores", None
            )
            if reuse_generation and callable(reuse) and reuse(reuse_generation):
                return reuse_generation
            return _set_rwkv_stats_graph_scores(
                reviewer,
                search,
                scores,
                target_retentions_by_card_id=target_retentions_by_card_id,
                intervening_reviews_by_card_id=intervening_reviews_by_card_id,
                curve_due_card_ids=curve_due_card_ids,
                curve_retrievabilities_by_card_id=dict(curve_scores),
                instant_due=instant_due,
                collection_backend=state_token.collection_backend,
            )


def _set_rwkv_card_info_score(
    reviewer: object,
    card_id: int,
    retrievability: float | None,
    curve_retrievability: float | None = None,
    *,
    collection_backend: object | None = None,
) -> None:
    backend = (
        collection_backend
        if collection_backend is not None
        else getattr(_collection(reviewer), "_backend", None)
    )
    set_score = getattr(backend, "set_rwkv_card_info_score", None)
    if not callable(set_score):
        return

    request = scheduler_pb2.RwkvCardInfoScoreRequest(card_id=card_id)
    if retrievability is not None:
        request.retrievability = retrievability
    if curve_retrievability is not None:
        request.curve_retrievability = curve_retrievability
    set_score(request)


def _clear_rwkv_review_queue_scores(
    reviewer: object,
    deck_id: int | None = None,
) -> None:
    if deck_id is None:
        deck_id = _current_deck_id(reviewer) or 0
    _set_rwkv_review_queue_scores(reviewer, deck_id, [])


def _duration_millis(card: object, ease: int | None) -> int | None:
    if ease is None:
        return None

    time_taken = getattr(card, "time_taken", None)
    if not callable(time_taken):
        return None

    try:
        value = time_taken(capped=False)
    except TypeError:
        value = time_taken(False)
    except Exception:
        logger.debug("failed to read answer duration for RWKV review input")
        return None

    return value if isinstance(value, int) else None


def _day_offset(reviewer: object) -> int | None:
    timing = _timing_today(reviewer)
    days_elapsed = getattr(timing, "days_elapsed", None)
    return days_elapsed if isinstance(days_elapsed, int) else None


def _elapsed_seconds_since_card_created(
    reviewer: object,
    card: object,
) -> int | None:
    card_id = _int_attr(card, "id")
    if card_id is None:
        return None

    timing = _timing_today(reviewer)
    return _elapsed_seconds_since_card_created_for_timing(timing, card_id)


def _elapsed_seconds_since_card_created_for_timing(
    timing: object,
    card_id: int,
) -> int | None:
    now = getattr(timing, "now", None)
    now_secs = now if isinstance(now, int) else int(time.time())
    return max(0, now_secs - card_id // 1000)


def _timing_today(reviewer: object) -> object | None:
    col = _collection(reviewer)
    sched = getattr(col, "sched", None)
    timing_today = getattr(sched, "_timing_today", None)
    if not callable(timing_today):
        return None

    try:
        return timing_today()
    except Exception:
        logger.debug("failed to read scheduler timing for RWKV review input")
        return None


def _current_scheduling_state(reviewer: object) -> SchedulingState | None:
    states = _scheduling_states(reviewer)
    current = getattr(states, "current", None)
    return current if isinstance(current, SchedulingState) else None


def _scheduling_states(reviewer: object) -> SchedulingStates | None:
    v3 = getattr(reviewer, "_v3", None)
    states = getattr(v3, "states", None)
    return states if isinstance(states, SchedulingStates) else None


def _scheduling_state_kinds(
    state: SchedulingState | None,
) -> tuple[str | None, str | None]:
    if state is None:
        return None, None

    state_kind = state.WhichOneof("kind")
    normal_state_kind = (
        state.normal.WhichOneof("kind") if state_kind == "normal" else None
    )
    return state_kind, normal_state_kind


def _scheduling_state_elapsed(
    state: SchedulingState | None,
) -> tuple[int | None, int | None]:
    if state is None or state.WhichOneof("kind") != "normal":
        return None, None

    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        return state.normal.review.elapsed_days, None
    if normal_kind == "learning":
        return None, state.normal.learning.elapsed_secs
    if normal_kind == "relearning":
        return (
            state.normal.relearning.review.elapsed_days,
            state.normal.relearning.learning.elapsed_secs,
        )

    return None, None


def _int_attr(instance: object, attr: str) -> int | None:
    value = getattr(instance, attr, None)
    return value if isinstance(value, int) else None


def _chunks(items: Sequence[_T], size: int) -> Iterator[Sequence[_T]]:
    if size < 1:
        raise ValueError("chunk size must be positive")

    for offset in range(0, len(items), size):
        yield items[offset : offset + size]


def _set_review_interval_if_present(
    state: SchedulingState,
    interval: int,
) -> None:
    if state.WhichOneof("kind") != "normal":
        return
    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        state.normal.review.scheduled_days = interval
        state.normal.review.fuzz_delta_days = 0
    elif normal_kind == "relearning":
        state.normal.relearning.review.scheduled_days = interval
        state.normal.relearning.review.fuzz_delta_days = 0


def _set_review_s90_if_present(
    state: SchedulingState,
    s90: float,
) -> None:
    review = _review_state_for_interval_override(state)
    if review is None:
        return

    memory_state = review.memory_state
    if memory_state.difficulty <= 0:
        memory_state.difficulty = 5.0
    memory_state.stability = float(s90)


def _review_state_for_interval_override(state: SchedulingState) -> Any | None:
    if state.WhichOneof("kind") != "normal":
        return None
    normal_kind = state.normal.WhichOneof("kind")
    if normal_kind == "review":
        return state.normal.review
    if normal_kind == "relearning":
        return state.normal.relearning.review
    return None
