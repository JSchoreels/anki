# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Scheduler defaults, attribute names and cache format constants."""

from __future__ import annotations

import re

from anki import deck_config_pb2
from anki.decks import FilteredDeckConfig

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
# Recall predictions that calibrate workload forecasts.
_RWKV_FORECAST_REPLAY_FILE = "forecast-replay-v1.bin"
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
# 8: answers logged with 0 ms or less, such as Grade Now, have an unknown duration.
_RWKV_PRESET_REPLAY_SEMANTICS_VERSION = 8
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

_RWKV_STATE_CACHE_RECOVERY_DEFERRED_ATTR = "_rwkv_state_cache_recovery_deferred"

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
