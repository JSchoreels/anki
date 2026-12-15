# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Records, cache keys and exceptions shared by scheduler modules."""

from __future__ import annotations

import enum
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, TypedDict

from typing_extensions import NotRequired

from aqt.rwkv_forecast import _RwkvForecastPartial
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvHistoricalReviewInputs,
    RwkvReviewerBackend,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequestByIndex,
)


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


# Both graph representations follow the same positional row layout. Keep
# the add-on dataclass and the compact batch tuple independently constructible.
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


_StatsGraphCard = RwkvStatsGraphCard | RwkvStatsGraphCardFields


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


class _RwkvPendingAnswerState(NamedTuple):
    card_id: int
    ease: int
    review_state: int
    base_review_state: int | None
    answered_at_millis: int
    review_input: RwkvReviewInput
    question_shown_millis: int | None = None


class _RwkvAnswerPresetOverride(NamedTuple):
    card_id: int
    ease: int
    preset_id: int


class _ReviewerBackendWarmupStart(NamedTuple):
    generation: int | None
    ready: bool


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


class RwkvWorkloadUnavailableError(ValueError):
    """An RWKV workload simulation on a runtime without RWKV-Curve's model."""
