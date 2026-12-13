# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Review inputs, predictions, snapshots and runtime contracts shared by RWKV backends."""

from __future__ import annotations

import enum
import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol


class RwkvReviewState(enum.IntEnum):
    """State values stored in the training dataset before `scaled_state`."""

    LEARN_START = 0
    LEARNING = 1
    REVIEW = 2
    RELEARNING = 3
    FILTERED = 4
    MANUAL = 5
    RESCHEDULED = 6


_RWKV_STATE_CACHE_HISTORY_HASH_DOMAIN = b"anki-rwkv-state-cache-history-v1\0"
_RWKV_STATE_CACHE_EMPTY_HISTORY_HASH = hashlib.sha256(
    _RWKV_STATE_CACHE_HISTORY_HASH_DOMAIN
).hexdigest()


@dataclass(frozen=True)
class RwkvRecallPoint:
    elapsed_days: float
    retrievability: float


@dataclass(frozen=True)
class RwkvIntervalOverride:
    again: float | None = None
    hard: float | None = None
    good: float | None = None
    easy: float | None = None


RwkvButtonProbabilities = tuple[float, float, float, float]


@dataclass(frozen=True)
class RwkvReviewPrediction:
    retrievability: float | None = None
    curve_retrievability: float | None = None
    current_interval: int | None = None
    current_s90: float | None = None
    interval_overrides: RwkvIntervalOverride = RwkvIntervalOverride()
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride()
    button_probabilities: RwkvButtonProbabilities | None = None


@dataclass(frozen=True)
class RwkvReviewerPrediction:
    card_id: int
    retrievability: float | None
    review_enabled: bool = False
    interval_override_used: bool = False
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride()
    button_probabilities: RwkvButtonProbabilities | None = None
    review_card_generation: int | None = None


@dataclass(frozen=True)
class RwkvReviewerDiagnostics:
    retrievability: float | None
    retrievability_source: str
    button_probabilities: RwkvButtonProbabilities | None = None
    s90_overrides: RwkvIntervalOverride = RwkvIntervalOverride()


@dataclass(frozen=True)
class RwkvReviewIdentity:
    card_id: int
    note_id: int | None = None
    deck_id: int | None = None
    preset_id: int | None = None


@dataclass(frozen=True)
class RwkvReviewInput:
    identity: RwkvReviewIdentity
    is_query: bool
    ease: int | None
    duration_millis: int | None
    # Legacy field name: answered inputs carry RwkvReviewState, not Anki CardType.
    card_type: int | None
    card_queue: int | None
    card_due: int | None
    interval_days: int | None
    ease_factor: int | None
    reps: int | None
    lapses: int | None
    day_offset: int | None
    current_state_kind: str | None
    current_normal_state_kind: str | None
    current_elapsed_days: int | None
    current_elapsed_seconds: int | None
    target_retentions: tuple[
        float | None,
        float | None,
        float | None,
        float | None,
    ] = (None, None, None, None)
    enforce_grade_order: bool = True
    fsrs_memory_state: tuple[float, float, float] | None = None
    fsrs_parameters: tuple[float, ...] = ()
    fsrs_historical_retention: float | None = None
    remaining_steps: int | None = None
    in_filtered_deck: bool = False
    review_step_due_secs: int | None = None
    # Show time in Unix milliseconds for models with session inputs (SM179):
    # the review id minus the revlog duration for replayed answers. Live
    # queries and answers leave it unset; the native runtime then uses the
    # current time (minus the duration for an answer).
    show_millis: int | None = None


@dataclass(frozen=True)
class RwkvForecastCardInput:
    """One card of a workload forecast (see `forecast_rwkv_workload`)."""

    review_input: RwkvReviewInput
    due_day: int | None
    group: int
    desired_retention: float
    scheduler: int


def _rwkv_state_update_input(review_input: RwkvReviewInput) -> RwkvReviewInput:
    """Keep new-card creation age on the query, not in recurrent state."""

    if (
        review_input.is_query
        or review_input.ease is None
        or review_input.card_type != int(RwkvReviewState.LEARN_START)
    ):
        return review_input

    return replace(
        review_input,
        current_elapsed_days=-1,
        current_elapsed_seconds=-1,
    )


@dataclass(frozen=True)
class RwkvReviewCandidate:
    reviewer: object
    card: object


@dataclass(frozen=True)
class RwkvReviewTransition:
    prediction: RwkvReviewPrediction | None = None
    card_state: object | None = None
    note_state: object | None = None
    deck_state: object | None = None
    preset_state: object | None = None
    global_state: object | None = None


@dataclass(frozen=True)
class RwkvReviewerStateSnapshot:
    card_state: object | None = None
    note_state: object | None = None
    deck_state: object | None = None
    preset_state: object | None = None
    global_state: object | None = None
    runtime_state: object | None = None


@dataclass(frozen=True)
class RwkvReviewRollbackFrame:
    counter: int
    identity: RwkvReviewIdentity
    before: RwkvReviewerStateSnapshot
    after: RwkvReviewerStateSnapshot
    before_curve_prediction: (
        tuple[RwkvReviewInput, RwkvReviewPrediction | None] | None
    ) = None


@dataclass(frozen=True)
class RwkvReviewRollbackBatch:
    counter: int
    frames: tuple[RwkvReviewRollbackFrame, ...]


RwkvReviewRollbackEntry = RwkvReviewRollbackFrame | RwkvReviewRollbackBatch


@dataclass(frozen=True)
class RwkvReviewPredictionRequest:
    review_input: RwkvReviewInput
    card_state: object | None = None
    note_state: object | None = None
    deck_state: object | None = None
    preset_state: object | None = None
    global_state: object | None = None
    state_generation: int | None = field(default=None, compare=False)
    resident_state_digest: bytes | None = field(
        default=None,
        compare=False,
        repr=False,
    )


@dataclass(frozen=True)
class RwkvBackendCacheSnapshot:
    card_states: dict[int, bytes]
    note_states: dict[int, bytes]
    deck_states: dict[int, bytes]
    preset_states: dict[int, bytes]
    global_state: bytes | None
    runtime_state: bytes | None


@dataclass(frozen=True)
class RwkvStashedCacheSnapshot:
    """Marks resident state moved aside in the runtime, optionally spilled."""

    resident_state_populated: bool
    # The stash restores the state bit for bit, so its undo history stays valid.
    undo_frames: tuple[RwkvReviewRollbackEntry, ...] = ()
    redo_frames: tuple[RwkvReviewRollbackEntry, ...] = ()


@dataclass(frozen=True)
class RwkvHistoricalReviewInputs:
    reviews: Sequence[RwkvReviewInput]
    review_ids: list[int]
    previous_review_id_by_card: dict[int, int]
    previous_interval_days_by_card: dict[int, int]
    review_count_by_card: dict[int, int]
    last_review_id: int
    review_count: int
    deck_id: int | None = None
    history_hash: str = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    replay_key: str = ""
    ignored_review_ids: tuple[int, ...] = ()
    prepared_checkpoint_histories: dict[int, RwkvHistoricalReviewInputs] = field(
        default_factory=dict,
        compare=False,
        repr=False,
    )


@dataclass(frozen=True)
class RwkvResidentStateIdentity:
    last_review_id: int
    review_count: int
    history_hash: str
    replay_key: str


@dataclass(frozen=True)
class RwkvWarmUpProgress:
    processed_reviews: int
    total_reviews: int


RwkvWarmUpProgressCallback = Callable[[RwkvWarmUpProgress], None]
RwkvStateCacheProgressCallback = Callable[[str, int | None, int | None], None]
RwkvStateCacheSnapshotCallback = Callable[[int, RwkvBackendCacheSnapshot], None]
RwkvWorkloadProgressCallback = Callable[[int, int], None]
RwkvReviewPredictionRequestByIndex = tuple[int, RwkvReviewPredictionRequest]
RwkvCachedReviewPredictions = tuple[
    list[RwkvReviewPrediction | None],
    list[RwkvReviewPredictionRequestByIndex],
    int,
]
RwkvWorkloadOutput = tuple[
    float,
    float,
    Sequence[tuple[int, float, float, float, int]],
]


class RwkvReviewerBackend(Protocol):
    def predict_review(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None: ...

    def predict_reviews(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> Sequence[RwkvReviewPrediction | None]: ...

    def review_answered(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> None: ...


class RwkvReviewRuntime(Protocol):
    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition: ...
