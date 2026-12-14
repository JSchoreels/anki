# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Validate review history prefixes and replay reviews into the backend."""

from __future__ import annotations

import bisect
import inspect
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

from anki import scheduler_pb2
from aqt.rwkv import backend_access, common, constants
from aqt.rwkv.common import logger
from aqt.rwkv.reviewer_backend import RwkvStatefulReviewerBackend
from aqt.rwkv_backend import _callable_accepts_keyword, _callable_parameters
from aqt.rwkv_cache_codec import (
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
)
from aqt.rwkv_history_rows import _RWKV_STATE_CACHE_CHECKPOINT_MAX_AGE_MILLIS
from aqt.rwkv_types import (
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    RwkvHistoricalReviewInputs,
    RwkvResidentStateIdentity,
    RwkvReviewInput,
    RwkvStateCacheProgressCallback,
    RwkvStateCacheSnapshotCallback,
    RwkvWarmUpProgress,
)


class _RwkvReviewRetrievabilityCacheWriter:
    def __init__(
        self,
        reviewer: object,
        *,
        source: str = "rwkv_state_cache_build",
        default_sample_role: str = constants._RWKV_RETRIEVABILITY_SAMPLE_ROLE_FINAL_FIT,
        default_fold_index: int = -1,
        sample_role_by_review_id: Mapping[int, str] | None = None,
        fold_index_by_review_id: Mapping[int, int] | None = None,
    ) -> None:
        self._col: Any | None = common._collection(reviewer)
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


class _RwkvCheckpointHistoryCursor:
    """Accumulate per-card state and the rolling hash once, in review order."""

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
        self._load_history(base_history)

    def _load_history(self, base_history: RwkvHistoricalReviewInputs | None) -> None:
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

    def snapshot(self, review_count: int) -> RwkvHistoricalReviewInputs:
        """Return an independent prefix of the supplied rows, even for a suffix."""
        prefix = self._advance(review_count, use_prepared=False)
        return replace(
            prefix,
            previous_review_id_by_card=dict(prefix.previous_review_id_by_card),
            previous_interval_days_by_card=dict(prefix.previous_interval_days_by_card),
            review_count_by_card=dict(prefix.review_count_by_card),
            deck_id=None,
        )

    def advance(self, review_count: int) -> RwkvHistoricalReviewInputs:
        """Lend the synchronous checkpoint writer maps until its next advance."""
        return self._advance(review_count, use_prepared=True)

    def _advance(
        self, review_count: int, *, use_prepared: bool
    ) -> RwkvHistoricalReviewInputs:
        if not self._processed_reviews < review_count <= len(self._history.reviews):
            raise ValueError("invalid RWKV history checkpoint review count")

        if use_prepared and not self._has_base_history:
            if prepared := self._history.prepared_checkpoint_histories.get(
                review_count
            ):
                self._processed_reviews = review_count
                self._load_history(prepared)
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


def _rwkv_history_prefix(
    history: RwkvHistoricalReviewInputs,
    review_count: int,
) -> RwkvHistoricalReviewInputs:
    return _rwkv_history_prefixes(history, [review_count])[review_count]


def _rwkv_history_prefixes(
    history: RwkvHistoricalReviewInputs,
    review_counts: Sequence[int],
) -> dict[int, RwkvHistoricalReviewInputs]:
    return _checkpoint_prefixes(history, review_counts)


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
    return _checkpoint_prefixes(suffix, suffix_review_counts, base_history=base)


def _checkpoint_prefixes(
    history: RwkvHistoricalReviewInputs,
    review_counts: Sequence[int],
    *,
    base_history: RwkvHistoricalReviewInputs | None = None,
) -> dict[int, RwkvHistoricalReviewInputs]:
    counts = sorted(set(review_counts))
    if not counts:
        return {}
    if counts[0] <= 0 or counts[-1] > len(history.reviews):
        if base_history is not None:
            raise ValueError("invalid RWKV checkpoint suffix review count")
        raise ValueError("invalid RWKV history checkpoint review count")
    if counts[-1] > len(history.review_ids):
        raise ValueError("missing RWKV checkpoint review IDs")

    cursor = _RwkvCheckpointHistoryCursor(history, base_history=base_history)
    return {count: cursor.snapshot(count) for count in counts}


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
            backend_access._require_reviewer_backend_warmup_current(is_current)
        common._report_rwkv_review_replay_progress(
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
