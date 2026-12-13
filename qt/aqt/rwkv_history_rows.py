# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Map historical review rows to RWKV inputs and identify each card's replay start."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import overload

from anki import scheduler_pb2
from anki.consts import QUEUE_TYPE_DAY_LEARN_RELEARN, QUEUE_TYPE_LRN, QUEUE_TYPE_REV
from aqt.rwkv_types import RwkvReviewIdentity, RwkvReviewInput

_RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS = 8 * 86_400_000


class NativeReviewInputs(Sequence[RwkvReviewInput]):
    """Keep the original RPC for a full rebuild and canonical rows for slices."""

    def __init__(
        self,
        rows: Sequence[scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review],
        *,
        encoded: bytes | None = None,
    ) -> None:
        # Only a complete, unsliced history can reuse the original RPC payload.
        self.encoded = encoded
        self._count = len(rows)
        self._rows = rows if encoded is None else None

    @property
    def rows(self) -> Sequence[scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review]:
        # A full native build needs only the bytes. Materialize Python rows
        # on demand for slices, prediction recording or an older runtime.
        if self._rows is None:
            assert self.encoded is not None
            self._rows = scheduler_pb2.RwkvHistoricalReviewInputsResponse.FromString(
                self.encoded
            ).reviews
        return self._rows

    def __len__(self) -> int:
        return self._count

    @overload
    def __getitem__(self, index: int) -> RwkvReviewInput: ...

    @overload
    def __getitem__(self, index: slice) -> NativeReviewInputs: ...

    def __getitem__(self, index: int | slice) -> RwkvReviewInput | NativeReviewInputs:
        if isinstance(index, slice):
            return NativeReviewInputs(self.rows[index])
        return review_input_from_row(self.rows[index])


def review_input_from_row(
    row: scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review,
) -> RwkvReviewInput:
    """Convert one canonical history row for replay."""
    state_kind, normal_state_kind = _historical_review_state_kinds(row.review_kind)
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=row.card_id,
            note_id=row.note_id,
            deck_id=row.deck_id,
            preset_id=row.preset_id,
        ),
        is_query=False,
        ease=row.ease,
        duration_millis=row.duration_millis,
        card_type=row.card_type,
        card_queue=_historical_review_queue(row.review_kind),
        card_due=None,
        interval_days=row.interval_days,
        ease_factor=row.ease_factor,
        reps=None,
        lapses=None,
        day_offset=row.day_offset,
        current_state_kind=state_kind,
        current_normal_state_kind=normal_state_kind,
        current_elapsed_days=row.elapsed_days,
        current_elapsed_seconds=row.elapsed_seconds,
        show_millis=row.show_millis,
    )


@dataclass(frozen=True)
class RwkvHistoricalPresetRule:
    preset_id: str
    search: str | None
    card_ids: frozenset[int] | None
    min_reps: int | None
    max_reps: int | None
    min_interval_days: float | None
    max_interval_days: float | None


def _historical_preset_id_for_review(
    rules: Sequence[RwkvHistoricalPresetRule],
    *,
    card_id: int,
    interval_days: int,
    review_count: int,
) -> str | None:
    for rule in rules:
        if rule.card_ids is not None and card_id not in rule.card_ids:
            continue
        if rule.min_reps is not None and review_count < rule.min_reps:
            continue
        if rule.max_reps is not None and review_count > rule.max_reps:
            continue
        if (
            rule.min_interval_days is not None
            and interval_days < rule.min_interval_days
        ):
            continue
        if (
            rule.max_interval_days is not None
            and interval_days > rule.max_interval_days
        ):
            continue

        return rule.preset_id

    return None


def _historical_rwkv_review_card_ids(rows: Iterable[Sequence[object]]) -> list[int]:
    card_ids: list[int] = []
    seen: set[int] = set()
    for row in rows:
        if len(row) < 2:
            continue
        card_id = row[1]
        if isinstance(card_id, int) and card_id not in seen:
            seen.add(card_id)
            card_ids.append(card_id)
    return card_ids


def _historical_rwkv_recovery_cutoff(
    rows: Sequence[Sequence[object]],
    retained_start_by_card: Mapping[int, tuple[int, bool]],
    after_review_id: int | None,
) -> int | None:
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if (
            _benchmark_retained_historical_review_state(
                index, row, retained_start_by_card
            )
            is None
            or len(row) < 9
            or not isinstance(row[0], int)
            or (after_review_id is not None and row[0] <= after_review_id)
        ):
            continue
        return row[0] - _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS
    return None


def _historical_review_day_offset(
    review_id: int,
    *,
    days_elapsed: int,
    next_day_at: int,
) -> int:
    review_secs = review_id // 1000
    days_before_today = max(0, next_day_at - 1 - review_secs) // 86_400
    return max(0, days_elapsed - days_before_today)


def _benchmark_retained_historical_review_rows(
    rows: Sequence[Sequence[object]],
    *,
    preserved_learning_start_cutoffs: Mapping[int, int] | None = None,
) -> list[tuple[Sequence[object], int]]:
    retained_start_by_card = _benchmark_retained_historical_review_starts(
        rows,
        preserved_learning_start_cutoffs=preserved_learning_start_cutoffs,
    )
    return [
        (row, historical_state)
        for index, row in enumerate(rows)
        if (
            historical_state := _benchmark_retained_historical_review_state(
                index,
                row,
                retained_start_by_card,
            )
        )
        is not None
    ]


def _benchmark_retained_historical_review_starts(
    rows: Sequence[Sequence[object]],
    *,
    preserved_learning_start_cutoffs: Mapping[int, int] | None = None,
) -> dict[int, tuple[int, bool]]:
    retained_start_by_card: dict[int, tuple[int, bool]] = {}
    previous_kind_by_card: dict[int, int] = {}
    preserved_learning_start_cutoffs = preserved_learning_start_cutoffs or {}

    for index, row in enumerate(rows):
        if len(row) < 7:
            continue
        review_id = row[0]
        card_id = row[1]
        review_kind = row[6]
        if (
            not isinstance(review_id, int)
            or not isinstance(card_id, int)
            or not isinstance(review_kind, int)
        ):
            continue
        retained_start_by_card.setdefault(card_id, (index, False))
        previous_kind = previous_kind_by_card.get(card_id)
        preserved_after = preserved_learning_start_cutoffs.get(card_id)
        preserve_learning_start = (
            isinstance(preserved_after, int) and review_id > preserved_after
        )
        if review_kind == 0 and previous_kind != 0 and not preserve_learning_start:
            retained_start_by_card[card_id] = (index, True)
        previous_kind_by_card[card_id] = review_kind

    return retained_start_by_card


def _benchmark_retained_historical_review_state(
    index: int,
    row: Sequence[object],
    retained_start_by_card: Mapping[int, tuple[int, bool]],
) -> int | None:
    if len(row) < 7:
        return None
    card_id = row[1]
    review_kind = row[6]
    if not isinstance(card_id, int) or not isinstance(review_kind, int):
        return None
    start_index, starts_with_learning = retained_start_by_card[card_id]
    if index < start_index:
        return None
    return _historical_review_state(
        review_kind,
        is_learning_start=starts_with_learning and index == start_index,
    )


def _historical_review_state(
    review_kind: int,
    *,
    is_learning_start: bool = False,
) -> int:
    # The dataset builder increments raw revlog kinds before RWKV scales them.
    return 0 if is_learning_start else review_kind + 1


def _historical_review_queue(review_kind: int) -> int:
    if review_kind == 0:
        return int(QUEUE_TYPE_LRN)
    if review_kind == 2:
        return int(QUEUE_TYPE_DAY_LEARN_RELEARN)
    return int(QUEUE_TYPE_REV)


def _historical_review_state_kinds(review_kind: int) -> tuple[str | None, str | None]:
    if review_kind == 0:
        return "normal", "learning"
    if review_kind == 2:
        return "normal", "relearning"
    if review_kind == 3:
        return "filtered", None
    return "normal", "review"
