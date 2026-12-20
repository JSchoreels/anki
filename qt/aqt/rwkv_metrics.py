# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Read the same profile-local predictions as Search Stats Extended."""

from __future__ import annotations

import math
import time
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from anki.collection import Collection
from aqt.rwkv import review_history
from aqt.rwkv.daily_recall import Forecasts, SkippedDays

# Select one version per answer *before* checking roles. A later fit must
# suppress a former held-out prediction. For live answers prefer the captured
# prediction to an equivalent replay, as in Search Stats Extended.
_REVIEWS = """
select r.id, r.cid, r.ease, r.type = 3 and r.factor = 0,
       f.prediction, f.sample_role, f.fold_index,
       w.prediction, w.sample_role, w.fold_index,
       w.source = 'rwkv_calibration_recompute' and not exists (
         select 1 from retrievability_cache.search_stats_rwkv_review_retrievability
         where revlog_id = r.id and sample_role = 'final_fit'
           and source = 'rwkv_calibration_train'
       )
from revlog r
join cards c on c.id = r.cid
left join retrievability_cache.search_stats_fsrs_review_retrievability f
  on f.rowid = (
    select rowid from retrievability_cache.search_stats_fsrs_review_retrievability
    where revlog_id = r.id
    order by updated_at desc, rowid desc limit 1
  )
left join retrievability_cache.search_stats_rwkv_review_retrievability w
  on w.rowid = (
    select rowid from retrievability_cache.search_stats_rwkv_review_retrievability
    where revlog_id = r.id and (
      sample_role in ('test_fold','post_optimization')
      or (sample_role = 'final_fit' and source in
          ('rwkv_calibration_train','rwkv_calibration_recompute')
          and not (f.sample_role is 'post_optimization'
            and source = 'rwkv_calibration_recompute' and exists (
              select 1 from retrievability_cache.search_stats_rwkv_review_retrievability
              where revlog_id = r.id and sample_role = 'post_optimization'
                and source = 'rwkv_review'
            )))
    )
    order by updated_at desc, rowid desc limit 1
  )
where r.id > ? and r.id <= ? and r.ease between 1 and 4
order by r.id limit 10000
"""


@dataclass
class _Bin:
    count: int = 0
    first: float = 0
    second: float = 0

    def add(self, first: float, second: float) -> None:
        self.count += 1
        self.first += first
        self.second += second

    def summary(self) -> dict[str, float]:
        return {
            "count": self.count,
            "first": self.first / self.count,
            "second": self.second / self.count,
        }


class ReviewMetrics:
    """Keep compact prefix sums locally so changing N never re-queries history."""

    def __init__(self, today: date) -> None:
        self.today = today
        self.first_day = today - timedelta(days=29)
        self.gaps: list[SkippedDays] = []
        self.forecasts: Forecasts | None = None
        self._days: list[date] = []
        self._ends: list[int] = []
        self._matched_successes = array("I", [0])
        self._predictions = array("I", [0])
        self._probabilities = array("d", [0])
        self._rwkv = [_Bin() for _ in range(20)]
        self._fsrs = [_Bin() for _ in range(20)]
        self._um = [_Bin() for _ in range(41)]

    def add(
        self, day: date, remembered: bool, rwkv: float | None, fsrs: float | None
    ) -> None:
        if not self._days or day != self._days[-1]:
            self._days.append(day)
            self._ends.append(0)
        # Every answer advances the window, but both rates use the same matches.
        self._ends[-1] = len(self._predictions)
        matched = rwkv is not None
        self._matched_successes.append(
            self._matched_successes[-1] + (matched and remembered)
        )
        self._predictions.append(self._predictions[-1] + matched)
        self._probabilities.append(self._probabilities[-1] + (rwkv or 0))
        if rwkv is None or fsrs is None:
            return

        # SSE uses 20 logarithmically spaced calibration bins, and rounds
        # signed disagreements to 5 points (JS rounds half ties towards +∞).
        for bins, forecast in ((self._rwkv, rwkv), (self._fsrs, fsrs)):
            index = min(19, math.floor(math.exp(math.log(21) * forecast)) - 1)
            bins[index].add(forecast, remembered)
        self._um[20 + math.floor((rwkv - fsrs) * 20 + 0.5)].add(
            rwkv - remembered, fsrs - remembered
        )

    def comparison(self) -> dict[str, Any]:
        return {
            "rwkv": [b.summary() if b.count else None for b in self._rwkv],
            "fsrs": [b.summary() if b.count else None for b in self._fsrs],
            "um": [b.summary() for b in self._um if b.count],
        }

    def daily(self, window: int = 0) -> list[dict[str, Any]]:
        result = []
        first = bisect_left(self._days, self.first_day)
        if first == len(self._days):
            return []
        end = self._ends[first - 1] if first else 0
        first_offset = (self._days[first] - self.today).days
        last_offset = 0 if window else (self._days[-1] - self.today).days
        for offset in range(first_offset, last_offset + 1):
            day = self.today + timedelta(days=offset)
            start = end
            i = bisect_right(self._days, day) - 1
            end = self._ends[i]
            if window:
                start = max(0, end - window)
            predictions = self._predictions[end] - self._predictions[start]
            actual = None
            forecast = None
            if predictions:
                actual = (
                    self._matched_successes[end] - self._matched_successes[start]
                ) / predictions
                forecast = (
                    self._probabilities[end] - self._probabilities[start]
                ) / predictions
            elif start == end and self.forecasts and day in self.forecasts:
                predictions, forecast = self.forecasts[day]
            result.append(
                {
                    "day": offset,
                    "date": day.isoformat(),
                    "start": (
                        self._days[bisect_right(self._ends, start)] if window else day
                    ).isoformat(),
                    "count": end - start,
                    "actual": actual,
                    "predictions": predictions,
                    "forecast": forecast,
                }
            )
            if start == end and self.forecasts is None and self.gaps:
                result[-1]["pending"] = True
        return result


def read_metrics(
    col: Collection, *, cancelled: Callable[[], bool] | None = None
) -> ReviewMetrics:
    now = int(time.time() * 1000)
    rollover = timedelta(hours=col.get_config("rollover", 4))

    def study_day(timestamp: int) -> date:
        return (datetime.fromtimestamp(timestamp / 1000) - rollover).date()

    result = ReviewMetrics(study_day(now))
    # Pre-reset answers still count towards the review window.
    resets = {
        cid: rid
        for cid, rid in col.db.all(
            f"""
            select cid, max(reset_id) from (
              select cid, id as reset_id from revlog
              where {review_history._FORGET_MARKER_SQL} and id <= ?
              union all
              select c.id, {review_history._rwkv_history_reset_after_sql()} from cards c
            ) where reset_id > 0 group by cid
            """,
            now,
        )
    }
    previous: dict[int, date] = {}
    last_day: date | None = None
    gap = None
    cursor = 0
    while rows := col.db.all(_REVIEWS, cursor, now):
        # Release the collection worker promptly when the dialog was closed.
        if cancelled and cancelled():
            break
        for rid, cid, ease, cram, f, fr, fi, w, wr, wi, replayable in rows:
            day = study_day(rid)
            if day != last_day:
                gap = None
                if last_day and last_day >= result.first_day:
                    skipped = (day - last_day).days - 1
                    if skipped > 0:
                        gap = SkippedDays(day, rid, skipped)
                        result.gaps.append(gap)
                last_day = day
            interday = False
            if not cram and rid > resets.get(cid, 0):
                interday = cid in previous and previous[cid] < day
                previous[cid] = day
            # Only the current FSRS post-optimization cohort may use a
            # replayed final_fit prediction. Never expose training rows.
            post = fr == "post_optimization"
            replay = post and wr == "final_fit" and replayable
            if not interday or not (wr in ("test_fold", "post_optimization") or replay):
                w = None
            if gap and w is not None:
                gap.eligible.append(rid)
            if not (
                post or (fr == "validation_fold" and wr == "test_fold" and fi == wi)
            ):
                f = None
            result.add(day, ease > 1, w, f)
        cursor = rows[-1][0]
    result.gaps = [gap for gap in result.gaps if gap.eligible]
    return result
