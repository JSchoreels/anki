# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Validate review history prefixes and replay reviews into the backend."""

from __future__ import annotations

import bisect
import inspect
import math
import time
from collections.abc import Callable, Mapping, Sequence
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
