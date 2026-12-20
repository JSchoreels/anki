# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Estimate a skipped study day using the next session's eligible cards."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from statistics import fmean

from aqt.rwkv import models, review_history, settings
from aqt.rwkv_srs_benchmark import _RustRwkvRuntime
from aqt.rwkv_types import (
    RwkvHistoricalReviewInputs,
    RwkvReviewInput,
    RwkvWarmUpProgress,
)


@dataclass
class SkippedDays:
    session: date
    first_review_id: int
    days: int
    eligible: list[int] = field(default_factory=list)


def _earlier_query(review: RwkvReviewInput, days: int) -> RwkvReviewInput | None:
    if (
        review.day_offset is None
        or review.current_elapsed_days is None
        or review.current_elapsed_days <= days
        or review.current_elapsed_seconds is None
        or review.show_millis is None
    ):
        return None
    # Keep the local time of day, including across daylight saving changes.
    shown = datetime.fromtimestamp(review.show_millis / 1000)
    earlier = round((shown - timedelta(days=days)).timestamp() * 1000)
    elapsed = review.current_elapsed_seconds - (review.show_millis - earlier) // 1000
    if elapsed < 0:
        return None
    return replace(
        review,
        is_query=True,
        ease=None,
        duration_millis=None,
        day_offset=review.day_offset - days,
        current_elapsed_days=review.current_elapsed_days - days,
        current_elapsed_seconds=elapsed,
        show_millis=earlier,
    )


Forecasts = dict[date, tuple[int, float]]


@dataclass
class DailyReplay:
    history: RwkvHistoricalReviewInputs
    runtime: _RustRwkvRuntime

    @classmethod
    def prepare(cls, reviewer: object) -> DailyReplay | None:
        path = models._current_embedded_rwkv_model_path()
        if path is None:
            return None
        pair = models._rwkv_runtime_models()
        runtime = _RustRwkvRuntime(
            model_path=path,
            model=pair.model,
            instant_model_path=models._embedded_rwkv_model_file(pair.instant_model)
            if pair.instant_model
            else None,
            instant_model=pair.instant_model,
            state_precision=settings._rwkv_state_precision(),
            target_retention=0.9,
            max_interval_days=36500,
        )
        history = review_history._historical_rwkv_review_inputs(
            reviewer, native_replay=True
        )
        return cls(history, runtime)

    def forecast(
        self, gaps: list[SkippedDays], cancelled: Callable[[], bool]
    ) -> Forecasts:
        ids = self.history.review_ids
        stops = {bisect_left(ids, gap.first_review_id): gap for gap in gaps}
        forecasts: Forecasts = {}

        def at_boundary(progress: RwkvWarmUpProgress) -> None:
            if cancelled():
                raise CancelledError
            gap = stops.get(progress.processed_reviews)
            if not gap:
                return
            # Stop before *any* answers in the next session, including new cards.
            # Querying the resident state does not advance it between days.
            reviews = []
            for rid in gap.eligible:
                i = bisect_left(ids, rid)
                if i < len(ids) and ids[i] == rid:
                    reviews.append(self.history.reviews[i])
            for days in range(gap.days, 0, -1):
                if cancelled():
                    raise CancelledError
                queries = [
                    query
                    for review in reviews
                    if (query := _earlier_query(review, days)) is not None
                ]
                if queries:
                    scores = self.runtime.predict_retrievability_many_from_warm_up(
                        queries
                    )
                    forecasts[gap.session - timedelta(days=days)] = (
                        len(scores),
                        fmean(scores),
                    )

        self.runtime.warm_up_reviews(
            self.history.reviews,
            snapshot_after_reviews=sorted(stops),
            progress=at_boundary,
            return_snapshot=False,
        )
        return forecasts
