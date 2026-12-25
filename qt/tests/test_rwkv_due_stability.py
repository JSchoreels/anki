# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import math
import struct
from array import array
from typing import Any

import pytest
from tools.rwkv_due_stability import (
    LIMITS,
    Replay,
    Review,
    check_model,
    failures,
    moments,
    summarize,
)

from aqt.rwkv_native_codec import (
    _PACKED_PREDICTION_REQUEST_HEADER,
    _PACKED_PREDICTION_REQUEST_ROW,
)

DAY = 86_400_000


def rows_of(packed: bytes) -> list[tuple]:
    header = _PACKED_PREDICTION_REQUEST_HEADER.size
    return list(_PACKED_PREDICTION_REQUEST_ROW.iter_unpack(packed[header:]))


class FakeModel:
    """Every answer moves all cards; `gap_drop` applies just after an answer."""

    def __init__(self, gap_drop: float = 0.0, answer_shift: float = 0.0) -> None:
        self.gap_drop = gap_drop
        self.answer_shift = answer_shift
        self.shared = 0.0
        self.last_answer = 0

    def warm_up_reviews_packed(self, packed: bytes, record: bool) -> None:
        for row in rows_of(packed):
            ease, show, duration = row[6], row[17], row[7]
            self.shared += self.answer_shift if ease > 1 else -self.answer_shift
            self.last_answer = show + duration

    def predict_retrievability_many_from_warm_up_packed(self, packed: bytes) -> bytes:
        values = array("f")
        for row in rows_of(packed):
            waited = row[17] - self.last_answer
            drop = self.gap_drop if 0 < waited <= 10_000 else 0.0
            recall = 0.9 + self.shared - drop
            values.append(recall if math.isnan(recall) else min(max(recall, 0), 1))
        return values.tobytes()

    def cache_state(self) -> bytes:
        return struct.pack("<dq", self.shared, self.last_answer)

    def restore_cache_state(self, state: bytes) -> None:
        self.shared, self.last_answer = struct.unpack("<dq", state)

    def warm_up_state(self, review: tuple) -> tuple:
        assert len(review) == 16
        return (None,) * 5

    def restore_warm_up_state(self, *state: Any) -> None:
        assert len(state) == 9


def history(days: int = 20) -> list[Any]:
    """One card is learned each day."""
    return [
        Review(
            review_id=day * DAY,
            card_id=day,
            note_id=day,
            deck_id=1,
            preset_id=1,
            ease=3 if day % 2 else 1,
            duration_millis=5_000,
            day_offset=day,
            elapsed_days=-1,
            elapsed_seconds=-1,
            show_millis=day * DAY - 5_000,
        )
        for day in range(1, days + 1)
    ]


def check(model: FakeModel) -> dict[str, float]:
    rows = history()
    targets = {row.card_id: 0.85 for row in rows}
    points = check_model(
        model, rows, targets, moments(rows, targets, 10, 2), (0, 5, 60)
    )
    return summarize(points)


def test_a_model_that_ignores_time_since_the_last_answer_passes() -> None:
    summary = check(FakeModel(answer_shift=0.01))

    assert summary["idle_recall"] == pytest.approx(0)
    assert summary["idle_due"] == 0
    assert summary["answer_recall"] == pytest.approx(1, abs=1e-3)
    assert summary["timed_batch_recall"] == pytest.approx(10, abs=1e-3)
    assert failures(summary, LIMITS) == []


def test_a_recall_drop_just_after_an_answer_fails() -> None:
    summary = check(FakeModel(gap_drop=0.2))

    # Recall falls 5 seconds after the answer and is back a minute later.
    assert summary["idle_recall"] == pytest.approx(20, abs=1e-3)
    assert summary["idle_due"] == 100
    assert {"idle_recall", "idle_due"} <= set(failures(summary, LIMITS))


def test_an_answer_that_moves_every_card_too_far_fails() -> None:
    summary = check(FakeModel(answer_shift=0.06))

    assert failures(summary, LIMITS) == ["answer_recall", "answer_due"]


def test_moments_are_recent_and_end_with_the_last_answer() -> None:
    rows = history()

    indexes = moments(rows, {row.card_id for row in rows}, days=10, count=2)

    assert [rows[index].day_offset for index in indexes] == [15, 20]


def test_too_few_recent_answers_are_refused() -> None:
    with pytest.raises(ValueError, match="not enough recent answers"):
        moments(history(), {1}, days=10, count=2)


def test_an_invalid_probability_is_refused() -> None:
    replay = Replay(FakeModel(answer_shift=math.nan), {1: 0.9})
    replay.apply(history(1))

    with pytest.raises(ValueError, match="invalid RWKV probability"):
        replay.recalls([1], DAY, 1)
