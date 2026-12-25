# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvIntervalOverride,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvWarmUpProgress,
    configure_reviewer_backend_from_environment,
    current_reviewer_retrievability,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    _rwkv_card,
    _rwkv_review_input,
    _rwkv_reviewer,
    _warm_up_review_input,
)


def test_srs_benchmark_backend_builds_query_and_answer_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> None:
            self.answer_rows.append(row)

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    reviewer = _rwkv_reviewer()
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 7 * 86_400,
    )

    prediction = backend.predict_review(reviewer=reviewer, card=card)
    backend.review_answered(reviewer=reviewer, card=card, ease=3)

    assert prediction is not None
    assert prediction.retrievability == pytest.approx(0.72)
    assert process.query_rows == [
        {
            "card_id": 1,
            "note_id": 10,
            "deck_id": 100,
            "preset_id": 1000,
            "elapsed_days": 7,
            "elapsed_seconds": 604800,
            "day_offset": 42,
            "duration": 0.0,
            "state": 2,
            "rating": 1,
        }
    ]
    assert process.answer_rows[0]["duration"] == pytest.approx(1234.0)
    assert process.answer_rows[0]["rating"] == 3


def test_srs_benchmark_backend_warmup_processes_historical_rows() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def item(self) -> float:
            return 0.72

    class Process:
        def __init__(self) -> None:
            self.query_rows: list[dict[str, object]] = []
            self.answer_rows: list[dict[str, object]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            self.query_rows.append(row)
            return Probability()

        def process_row(self, row: dict[str, object]) -> object:
            self.answer_rows.append(row)
            return object()

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    recorded: list[tuple[int, float]] = []
    progress: list[RwkvWarmUpProgress] = []
    backend.warm_up(
        [
            RwkvReviewInput(
                identity=RwkvReviewIdentity(
                    card_id=1,
                    note_id=10,
                    deck_id=100,
                    preset_id=1000,
                ),
                is_query=False,
                ease=3,
                duration_millis=1234,
                card_type=2,
                card_queue=2,
                card_due=None,
                interval_days=4,
                ease_factor=2500,
                reps=None,
                lapses=None,
                day_offset=42,
                current_state_kind="normal",
                current_normal_state_kind="review",
                current_elapsed_days=7,
                current_elapsed_seconds=604800,
            )
        ],
        review_ids=[123],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        progress=progress.append,
    )

    assert recorded == [(123, pytest.approx(0.72))]
    assert progress == [
        RwkvWarmUpProgress(processed_reviews=0, total_reviews=1),
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=1),
    ]
    assert process.query_rows == [
        {
            "card_id": 1,
            "note_id": 10,
            "deck_id": 100,
            "preset_id": 1000,
            "elapsed_days": 7,
            "elapsed_seconds": 604800,
            "day_offset": 42,
            "duration": 0.0,
            "state": 2,
            "rating": 1,
        }
    ]
    assert len(process.answer_rows) == 1
    assert process.answer_rows[0]["card_id"] == 1
    assert process.answer_rows[0]["rating"] == 3
    assert process.answer_rows[0]["duration"] == pytest.approx(1234.0)


def test_srs_benchmark_backend_updates_other_card_retrievability() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def __init__(self) -> None:
            self.review_count = 0

        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.40 + 0.20 * self.review_count)

        def process_row(self, row: dict[str, object]) -> None:
            self.review_count += 1

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    before = backend.predict_review(reviewer=reviewer, card=card_b)
    backend.review_answered(reviewer=reviewer, card=card_a, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=card_b)

    assert before is not None
    assert after is not None
    assert before.retrievability == pytest.approx(0.40)
    assert after.retrievability == pytest.approx(0.60)


def test_srs_benchmark_backend_predict_review_retrievability_skips_curve() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.75)

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            raise AssertionError("RWKV-Curve should not be used for live grades")

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    prediction = backend.predict_review_retrievability(reviewer=reviewer, card=card)

    assert prediction is not None
    assert prediction.retrievability == pytest.approx(0.75)
    assert prediction.current_interval is None
    assert prediction.current_s90 is None
    assert prediction.interval_overrides == RwkvIntervalOverride()
    assert prediction.s90_overrides == RwkvIntervalOverride()


def test_srs_benchmark_backend_uses_ahead_curve_for_interval_overrides() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def imm_predict(self, row: dict[str, object]) -> Probability:
            return Probability(0.80)

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            elapsed_days = elapsed_seconds // 86_400
            return Probability(1.0 - elapsed_days * 0.025)

    backend = SrsBenchmarkRwkvReviewerBackend(
        process=Process(),
        target_retention=0.90,
        max_interval_days=30,
    )
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    before = backend.predict_review(reviewer=reviewer, card=card)
    backend.review_answered(reviewer=reviewer, card=card, ease=3)
    after = backend.predict_review(reviewer=reviewer, card=card)

    assert before is not None
    assert before.current_interval is None
    assert before.current_s90 is None
    assert before.interval_overrides == RwkvIntervalOverride()
    assert before.s90_overrides == RwkvIntervalOverride()
    assert after is not None
    assert after.retrievability == pytest.approx(0.80)
    assert after.current_interval == 4
    assert after.current_s90 == 4
    assert after.interval_overrides == RwkvIntervalOverride(
        again=4,
        hard=4,
        good=4,
        easy=4,
    )
    assert after.s90_overrides == RwkvIntervalOverride(
        again=4,
        hard=4,
        good=4,
        easy=4,
    )


@pytest.mark.parametrize("recall", [0.8, 0.9])
def test_srs_benchmark_curve_already_at_target_uses_one_second(recall: float) -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Process:
        def imm_predict(self, row: dict[str, object]) -> float:
            return recall

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: float) -> float:
            return recall

    backend = SrsBenchmarkRwkvReviewerBackend(process=Process())
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    backend.review_answered(reviewer=reviewer, card=card, ease=1)

    prediction = backend.predict_review(reviewer=reviewer, card=card)

    assert prediction is not None
    one_second = 1 / 86_400
    assert prediction.current_s90 == pytest.approx(one_second)
    assert prediction.interval_overrides == RwkvIntervalOverride(
        again=one_second, hard=one_second, good=one_second, easy=one_second
    )
    assert prediction.s90_overrides == prediction.interval_overrides


def test_srs_benchmark_backend_batches_predictions() -> None:
    from aqt.rwkv_srs_benchmark import SrsBenchmarkRwkvReviewerBackend

    class Probability:
        def __init__(self, value: float) -> None:
            self.value = value

        def item(self) -> float:
            return self.value

    class Process:
        def __init__(self) -> None:
            self.rows: list[list[dict[str, object]]] = []

        def imm_predict(self, row: dict[str, object]) -> Probability:
            raise AssertionError("single-card prediction should not be used")

        def imm_predict_many(self, rows: list[dict[str, object]]) -> list[Probability]:
            self.rows.append(rows)
            return [Probability(0.10 * int(row["card_id"])) for row in rows]

        def process_row(self, row: dict[str, object]) -> object:
            return object()

        def predict_func(self, curve: object, elapsed_seconds: int) -> Probability:
            return Probability(0.80)

    process = Process()
    backend = SrsBenchmarkRwkvReviewerBackend(process=process)
    reviewer = _rwkv_reviewer()
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=2345)

    predictions = backend.predict_reviews(
        [
            SimpleNamespace(reviewer=reviewer, card=card_a),
            SimpleNamespace(reviewer=reviewer, card=card_b),
        ]
    )

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.10),
        pytest.approx(0.20),
    ]
    assert [[row["card_id"] for row in rows] for rows in process.rows] == [[1, 2]]


@pytest.mark.parametrize("resident", [False, True])
def test_embedded_rust_runtime_workload_bridge_sends_only_needed_state(
    resident: bool,
) -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime, _workload_input_row

    class Process:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[object, ...]]] = []

        def simulate_workload(self, *args: object) -> object:
            self.calls.append(("snapshot", args))
            return (1.0, 2.0, [])

        def simulate_workload_from_warm_up(self, *args: object) -> object:
            self.calls.append(("resident", args))
            return (1.0, 2.0, [])

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    review = _rwkv_review_input(card_id=1, note_id=10)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card-1", 2: b"card-2"},
        note_states={10: b"note-10", 20: b"note-20"},
        deck_states={100: b"deck-100", 200: b"deck-200"},
        preset_states={1000: b"preset-1000", 2000: b"preset-2000"},
        global_state=b"global",
        runtime_state=b"runtime",
    )

    output = runtime.simulate_workload(
        inputs=[(1, review, 64)],
        snapshot=None if resident else snapshot,
        min_dr=30,
        max_dr=99,
        target_dr_step=1,
        days_to_simulate=12,
        scheduling=rwkv_scheduler._RwkvWorkloadScheduling(
            review_limit=34,
            new_limit=7,
            new_cards_ignore_review_limit=True,
            max_interval=456,
            review_order=3,
            suspend_after_lapses=9,
        ),
        state_update_interval=10,
        review_model=SimpleNamespace(
            grade_seconds=(1.0, 2.0, 3.0, 4.0),
            bucket_probabilities={3: (0.1, 0.2, 0.3, 0.4)},
        ),
    )

    assert output == (1.0, 2.0, [])
    assert runtime.supports_resident_workload_simulation()
    settings = (
        30,
        99,
        1,
        12,
        34,
        7,
        True,
        456,
        3,
        9,
        10,
        (1.0, 2.0, 3.0, 4.0),
        [(3, 0.1, 0.2, 0.3, 0.4)],
        None,
    )
    rows = [_workload_input_row(review)]
    if resident:
        assert process.calls == [("resident", (rows, *settings))]
    else:
        filtered_snapshot = (
            [(1, b"card-1")],
            [(10, b"note-10")],
            [(100, b"deck-100")],
            [(1000, b"preset-1000")],
            b"global",
            b"runtime",
        )
        assert process.calls == [("snapshot", (rows, filtered_snapshot, *settings))]


def test_embedded_rust_runtime_batches_bridge_predictions() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[
            tuple[
                float,
                float | None,
                int | None,
                int | None,
                tuple[int | None, ...],
                tuple[int | None, ...],
                tuple[float, float, float, float],
            ]
        ]:
            self.requests.append(requests)
            return [
                (
                    0.25,
                    0.65,
                    9,
                    19,
                    (1, 3, 7, 14),
                    (2, 4, 17, 28),
                    (0.75, 0.05, 0.15, 0.05),
                ),
                (
                    0.75,
                    None,
                    None,
                    None,
                    (None, None, None, None),
                    (None, None, None, None),
                    (0.25, 0.10, 0.50, 0.15),
                ),
            ]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    predictions = runtime.predict_many(requests)

    assert [prediction.retrievability for prediction in predictions if prediction] == [
        pytest.approx(0.25),
        pytest.approx(0.75),
    ]
    first, second = predictions
    assert first is not None
    assert first.curve_retrievability == pytest.approx(0.65)
    assert first.current_interval == 9
    assert first.current_s90 == 19
    assert first.interval_overrides == RwkvIntervalOverride(
        again=1,
        hard=3,
        good=7,
        easy=14,
    )
    assert first.s90_overrides == RwkvIntervalOverride(
        again=2,
        hard=4,
        good=17,
        easy=28,
    )
    assert first.button_probabilities == pytest.approx((0.75, 0.05, 0.15, 0.05))
    assert second is not None
    assert second.curve_retrievability is None
    assert second.current_interval is None
    assert second.current_s90 is None
    assert second.interval_overrides == RwkvIntervalOverride()
    assert second.s90_overrides == RwkvIntervalOverride()
    assert second.button_probabilities == pytest.approx((0.25, 0.10, 0.50, 0.15))
    assert process.requests == [
        [
            (
                1,
                10,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-1",
                b"note-10",
                b"deck-100",
                b"preset-1000",
                b"global",
                None,
            ),
            (
                2,
                20,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-2",
                b"note-20",
                b"deck-100",
                b"preset-1000",
                b"global",
                None,
            ),
        ]
    ]


def test_embedded_rust_runtime_batches_retrievability_bridge_predictions() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            self.requests.append(requests)
            return [0.25, 0.75]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    retrievabilities = runtime.predict_retrievability_many(requests)

    assert retrievabilities == [pytest.approx(0.25), pytest.approx(0.75)]
    assert process.requests == [
        [
            (
                1,
                10,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-1",
                b"note-10",
                b"deck-100",
                b"preset-1000",
                b"global",
                None,
            ),
            (
                2,
                20,
                100,
                1000,
                True,
                None,
                None,
                2,
                42,
                7,
                604800,
                None,
                None,
                None,
                None,
                True,
                b"card-2",
                b"note-20",
                b"deck-100",
                b"preset-1000",
                b"global",
                None,
            ),
        ]
    ]


def test_embedded_rust_runtime_prefers_tuple_retrievability_bridge() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.requests: list[list[tuple[object, ...]]] = []

        def predict_retrievability_many_packed(
            self,
            requests: bytes,
            state_columns: tuple[
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
                list[bytes | None],
            ],
        ) -> list[float]:
            raise AssertionError("packed path should not be used")

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            self.requests.append(requests)
            return [0.25, 0.75]

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    requests = [
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=1, note_id=10),
            card_state=b"card-1",
            note_state=b"note-10",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
        RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=2, note_id=20),
            card_state=b"card-2",
            note_state=b"note-20",
            deck_state=b"deck-100",
            preset_state=b"preset-1000",
            global_state=b"global",
        ),
    ]

    retrievabilities = runtime.predict_retrievability_many(requests)

    assert retrievabilities == [pytest.approx(0.25), pytest.approx(0.75)]
    assert len(process.requests) == 1
    assert [request[0] for request in process.requests[0]] == [1, 2]


def test_embedded_rust_runtime_prefers_packed_warm_up_reviews() -> None:
    import struct

    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_HEADER,
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _RustRwkvRuntime,
    )

    class Process:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []
            self.record_flags: list[bool] = []

        def warm_up_reviews_packed(
            self,
            reviews: bytes,
            record_predictions: bool,
        ) -> list[tuple[int, float]]:
            self.payloads.append(reviews)
            self.record_flags.append(record_predictions)
            return [(0, 0.31 if len(self.payloads) == 1 else 0.42)]

        def warm_up_reviews(self, *args: object) -> list[tuple[int, float]]:
            raise AssertionError("packed warm-up path should be used")

        def warm_up_snapshot(
            self,
        ) -> tuple[object, object, object, object, bytes | None, bytes]:
            return (
                [(1, b"card-1"), (2, b"card-2")],
                [(10, b"note-10")],
                [(100, b"deck-100")],
                [(1000, b"preset-1000")],
                b"global",
                b"runtime",
            )

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    recorded: list[tuple[int, float]] = []
    checkpoint_snapshots: list[tuple[int, RwkvBackendCacheSnapshot]] = []

    snapshot = runtime.warm_up_reviews(
        [
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
        ],
        review_ids=[101, 102],
        prediction_recorder=lambda review_id, retrievability: recorded.append(
            (review_id, retrievability)
        ),
        snapshot_after_reviews=[1],
        snapshot_recorder=lambda review_count, state: checkpoint_snapshots.append(
            (review_count, state)
        ),
    )

    # Small histories chunk at the progress interval, so each review arrives
    # in its own packed call.
    assert process.record_flags == [True, True]
    assert recorded == [(101, pytest.approx(0.31)), (102, pytest.approx(0.42))]
    assert snapshot.card_states == {1: b"card-1", 2: b"card-2"}
    assert snapshot.runtime_state == b"runtime"
    assert checkpoint_snapshots == [(1, snapshot)]

    # note/deck/preset/ease/duration/card_type/day_offset/elapsed presence
    # bits 0-8 set, target retention bits 9-12 clear.
    presence = 0b1_1111_1111
    header = _PACKED_PREDICTION_REQUEST_HEADER.pack(_PACKED_WARM_UP_REVIEW_MAGIC, 1)
    assert process.payloads == [
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            1,
            10,
            100,
            1000,
            0,
            2,
            1234,
            2,
            42,
            7,
            604800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        ),
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            2,
            20,
            100,
            1000,
            0,
            3,
            1234,
            2,
            42,
            7,
            604800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        ),
    ]
    header_size = struct.calcsize("<8sI")
    assert len(process.payloads[0]) == header_size + _PACKED_PREDICTION_REQUEST_ROW.size


@pytest.mark.parametrize(
    "model",
    [
        "legacy",
        "sm99",
        "sm118",
        "sm242io",
        "sm113",
        "sm130th",
        "sm243io",
        "sm130io",
        "sm195th",
    ],
)
def test_native_live_queries_use_the_same_show_time_as_replay(model: str) -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    weights = rwkv_scheduler._embedded_rwkv_model_file(model)
    assert weights is not None
    runtime = _RustRwkvRuntime(
        model_path=weights,
        model=model,
        target_retention=0.9,
        max_interval_days=36500,
    )
    shown = 1_700_000_000_000
    previous = replace(
        _warm_up_review_input(card_id=1, note_id=10, ease=3), show_millis=shown
    )
    query = replace(_rwkv_review_input(card_id=2, note_id=20), show_millis=shown + 1300)
    runtime.warm_up_reviews_in_place([previous])
    state = runtime.warm_up_state(query)
    request = RwkvReviewPredictionRequest(
        review_input=query,
        global_state=state.global_state,
        deck_state=state.deck_state,
        preset_state=state.preset_state,
    )
    scalar = runtime.review(
        review_input=query,
        card_state=None,
        note_state=None,
        deck_state=request.deck_state,
        preset_state=request.preset_state,
        global_state=request.global_state,
    ).prediction
    [batch] = runtime.predict_many([request])
    [instant] = runtime.predict_retrievability_many([request])
    resident, delayed = runtime.predict_retrievability_many_from_warm_up(
        [query, replace(query, show_millis=shown + 4300)]
    )
    replay: dict[int, float] = {}
    runtime.warm_up_reviews(
        [replace(query, is_query=False, ease=1, duration_millis=6000)],
        review_ids=[2],
        prediction_recorder=replay.__setitem__,
        return_snapshot=False,
    )
    assert scalar is not None and batch is not None
    # Only the session-input control should react to the extra three seconds
    # between cards when the reviewed card's own elapsed time is unchanged.
    if model == "sm195th":
        assert delayed != pytest.approx(replay[2], abs=1e-5)
    else:
        assert delayed == pytest.approx(replay[2], abs=1e-5)
    predictions = [scalar.retrievability, batch.retrievability, instant, resident]
    assert predictions == pytest.approx([replay[2]] * 4, abs=1e-5)


def test_packed_review_rows_carry_show_times() -> None:
    """Session-input models (SM179) read each answer's show time: bit 13 and
    the trailing i64 of a version-3 row; an unset show time packs as absent."""
    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _packed_review_input_row,
        _packed_warm_up_reviews,
    )

    assert _PACKED_WARM_UP_REVIEW_MAGIC == b"ARWKVWU3"
    review = replace(
        _warm_up_review_input(card_id=1, note_id=10, ease=2),
        show_millis=1_700_000_000_000 - 1234,
    )
    fields = _PACKED_PREDICTION_REQUEST_ROW.unpack(_packed_review_input_row(review))
    assert fields[0] & (1 << 13)
    assert fields[-1] == 1_700_000_000_000 - 1234
    unset = _PACKED_PREDICTION_REQUEST_ROW.unpack(
        _packed_review_input_row(_warm_up_review_input(card_id=1, note_id=10, ease=2))
    )
    assert not unset[0] & (1 << 13)
    assert unset[-1] == 0
    payload = _packed_warm_up_reviews([review])
    assert payload.startswith(b"ARWKVWU3")


def test_rwkv_delta_records_derive_show_times(tmp_path) -> None:
    """Delta records predate show times: an answer's show time is its review
    id minus its duration, as the full replay computes it."""
    from aqt.rwkv_scheduler import (
        _append_rwkv_delta_records,
        _read_rwkv_delta_records,
    )

    path = tmp_path / "deltas.bin"
    review = _warm_up_review_input(card_id=1, note_id=10, ease=3)
    _append_rwkv_delta_records(path, [5_000_000], [review])
    [(review_id, read)] = _read_rwkv_delta_records(
        path, after_review_id=0, until_review_id=10_000_000
    )
    assert review_id == 5_000_000
    assert read.show_millis == 5_000_000 - 1234
    assert read.identity.card_id == 1


def test_embedded_rust_runtime_packs_memorised_day_queries() -> None:
    import struct

    from aqt.rwkv_srs_benchmark import (
        _PACKED_PREDICTION_REQUEST_HEADER,
        _PACKED_PREDICTION_REQUEST_ROW,
        _PACKED_WARM_UP_REVIEW_MAGIC,
        _RustRwkvRuntime,
    )

    class Process:
        def __init__(self) -> None:
            self.payloads: list[bytes] = []

        def predict_retrievability_many_from_warm_up_packed(
            self,
            inputs: bytes,
        ) -> bytes:
            self.payloads.append(inputs)
            return struct.pack("<2f", 0.25, 0.75)

        def predict_retrievability_many_from_warm_up(
            self,
            _inputs: object,
        ) -> list[float]:
            raise AssertionError("tuple resident path should not be used")

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    reviews = [
        replace(
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            day_offset=40,
        ),
        replace(
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
            day_offset=41,
        ),
    ]

    raw = runtime.predict_memorised_retrievability_from_warm_up(reviews, day=42)

    assert struct.unpack("<2f", raw) == pytest.approx((0.25, 0.75))
    # Query rows keep identity and state-shaping fields, while answer-only
    # ease/duration are absent. Bits: note/deck/preset/card_type/day/elapsed.
    presence = 0b1_1110_0111
    header = _PACKED_PREDICTION_REQUEST_HEADER.pack(
        _PACKED_WARM_UP_REVIEW_MAGIC,
        2,
    )
    assert process.payloads == [
        header
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            1,
            10,
            100,
            1000,
            1,
            0,
            0,
            2,
            42,
            2,
            172_800,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        )
        + _PACKED_PREDICTION_REQUEST_ROW.pack(
            presence,
            2,
            20,
            100,
            1000,
            1,
            0,
            0,
            2,
            42,
            1,
            86_400,
            0.0,
            0.0,
            0.0,
            0.0,
            1,
            0,
        )
    ]


def test_embedded_rust_runtime_warm_up_falls_back_to_tuple_rows() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.calls: list[tuple[list[tuple[object, ...]], bool]] = []

        def warm_up_reviews(
            self,
            rows: list[tuple[object, ...]],
            record_predictions: bool,
        ) -> list[tuple[int, float]]:
            self.calls.append((list(rows), record_predictions))
            return []

        def warm_up_snapshot(
            self,
        ) -> tuple[object, object, object, object, bytes | None, bytes]:
            return ([], [], [], [], None, b"runtime")

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process

    runtime.warm_up_reviews(
        [
            _warm_up_review_input(card_id=1, note_id=10, ease=2),
            _warm_up_review_input(card_id=2, note_id=20, ease=3),
        ]
    )

    # State-only replay keeps a small history together so the native
    # wavefront can schedule all available review chunks.
    assert len(process.calls) == 1
    assert all(record_predictions is False for _, record_predictions in process.calls)
    rows = [row for chunk_rows, _ in process.calls for row in chunk_rows]
    assert [row[0] for row in rows] == [1, 2]
    assert [row[5] for row in rows] == [2, 3]


def test_embedded_rust_runtime_serializes_retrievability_bridge_calls() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        def __init__(self) -> None:
            self.active = False
            self.entered = threading.Event()
            self.release = threading.Event()
            self.calls: list[list[int]] = []
            self.overlapped = False

        def predict_retrievability_many(
            self,
            requests: list[tuple[object, ...]],
        ) -> list[float]:
            if self.active:
                self.overlapped = True
                raise RuntimeError("Already borrowed")

            self.active = True
            self.calls.append([int(request[0]) for request in requests])
            try:
                if len(self.calls) == 1:
                    self.entered.set()
                    assert self.release.wait(2)
                return [0.25 for _ in requests]
            finally:
                self.active = False

    def request(card_id: int) -> RwkvReviewPredictionRequest:
        return RwkvReviewPredictionRequest(
            review_input=_rwkv_review_input(card_id=card_id, note_id=card_id * 10),
        )

    process = Process()
    runtime = _RustRwkvRuntime.__new__(_RustRwkvRuntime)
    runtime._process = process
    errors: list[Exception] = []
    outputs: list[list[float]] = []

    def predict(card_id: int) -> None:
        try:
            outputs.append(
                list(runtime.predict_retrievability_many([request(card_id)]))
            )
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=lambda: predict(1))
    first.start()
    assert process.entered.wait(2)

    second = threading.Thread(target=lambda: predict(2))
    second.start()
    time.sleep(0.05)
    assert second.is_alive()

    process.release.set()
    first.join(2)
    second.join(2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert outputs == [[pytest.approx(0.25)], [pytest.approx(0.25)]]
    assert process.calls == [[1], [2]]
    assert not process.overlapped


def test_configure_reviewer_backend_uses_srs_benchmark_override(monkeypatch) -> None:
    created: list[dict[str, object]] = []

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.61)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.setenv("ANKI_RWKV_BENCHMARK_PATH", "/tmp/srs-benchmark")
    monkeypatch.setenv("ANKI_RWKV_MODEL_PATH", "/tmp/rwkv.pth")
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "cpu")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "float")
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.SrsBenchmarkRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "benchmark_path": "/tmp/srs-benchmark",
            "model_path": "/tmp/rwkv.pth",
            "device": "cpu",
            "dtype": "float",
        }
    ]
    reviewer = SimpleNamespace()
    card = SimpleNamespace(id=1)
    update_reviewer_scheduling_states(
        SchedulingStates(),
        reviewer,
        card,
    )
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.61)


def test_configure_reviewer_backend_uses_embedded_default(
    monkeypatch, tmp_path
) -> None:
    created: list[dict[str, object]] = []
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.73)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "cpu")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "float")
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "model_path": model_path,
            "device": "cpu",
            "dtype": "float",
            "state_precision": "compact_lowrank",
            # Small without RWKV-Instant uses its two-head model.
            "model": "sm118",
        }
    ]


def test_configure_reviewer_backend_treats_missing_torch_as_unavailable(
    monkeypatch, tmp_path, caplog
) -> None:
    model_path = tmp_path / "rwkv.pth"
    model_path.write_bytes(b"model")

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            raise ModuleNotFoundError("No module named 'torch'", name="torch")

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.delenv("ANKI_RWKV_MODEL_PATH", raising=False)
    monkeypatch.setattr(
        "aqt.rwkv.models.embedded_rwkv_model_path",
        lambda: model_path,
    )
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    with caplog.at_level("ERROR", logger="aqt.rwkv_scheduler"):
        assert configure_reviewer_backend_from_environment() is False

    assert "failed to configure RWKV scheduler backend" not in caplog.text


def test_configure_reviewer_backend_uses_model_env_with_embedded_runner(
    monkeypatch,
) -> None:
    created: list[dict[str, object]] = []

    class Backend:
        def __init__(self, **kwargs: object) -> None:
            created.append(kwargs)

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            return RwkvReviewPrediction(retrievability=0.73)

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    monkeypatch.delenv("ANKI_RWKV_BENCHMARK_PATH", raising=False)
    monkeypatch.setenv("ANKI_RWKV_MODEL_PATH", "/tmp/custom-rwkv.pth")
    monkeypatch.setenv("ANKI_RWKV_DEVICE", "mps")
    monkeypatch.setenv("ANKI_RWKV_DTYPE", "bfloat16")
    monkeypatch.setattr(
        "aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend",
        Backend,
    )

    assert configure_reviewer_backend_from_environment() is True
    assert created == [
        {
            "model_path": Path("/tmp/custom-rwkv.pth"),
            "device": "mps",
            "dtype": "bfloat16",
            "state_precision": "compact_lowrank",
            # A custom checkpoint replaces Small's two-head model.
            "model": "sm118",
        }
    ]
