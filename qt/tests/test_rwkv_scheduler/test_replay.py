# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import cache_read, runtime_state, warmup
from aqt.rwkv_scheduler import (
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewState,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
    RwkvWarmUpProgress,
    current_reviewer_retrievability,
    record_reviewer_answer,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)
from aqt.rwkv_srs_benchmark import _rust_warmup_chunk_size

from .reviewers import (
    _expected_preset_hash,
    _normal_review_state,
    _rwkv_cache_reviewer,
    _rwkv_card,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
    _start_multi_batch_execution_lock_holder,
)
from .runtimes import _CacheRuntime, _SharedReviewRuntime


def test_rust_rwkv_warm_up_in_place_skips_snapshot_serialization() -> None:
    from aqt.rwkv_srs_benchmark import _RustRwkvRuntime

    class Process:
        calls: list[tuple[list[tuple[object, ...]], bool]] = []

        def warm_up_reviews(
            self,
            rows: list[tuple[object, ...]],
            record_predictions: bool,
        ) -> list[object]:
            self.calls.append((rows, record_predictions))
            return []

    runtime = object.__new__(_RustRwkvRuntime)
    runtime._process = Process()
    runtime._process_lock = threading.RLock()

    runtime.warm_up_reviews_in_place([_rwkv_review_input(card_id=1, note_id=101)])

    assert len(runtime._process.calls) == 1
    assert runtime._process.calls[0][1] is False


def test_reviewer_rwkv_warmup_replays_historical_reviews_once_before_prediction() -> (
    None
):
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
            (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
        ],
    )
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)

    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert runtime.queries == [(2, 2, ("deck", 100, 2))]
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.65)
    assert runtime.answered_inputs[0].day_offset == 40
    assert runtime.answered_inputs[0].current_elapsed_seconds == -1
    assert runtime.answered_inputs[1].current_elapsed_seconds == 90_000
    assert runtime.answered_inputs[1].current_elapsed_days == 1
    assert runtime.answered_inputs[1].card_type == 3
    assert runtime.answered_inputs[1].duration_millis == 2345


def test_historical_rwkv_inputs_can_use_card_creation_for_first_review_elapsed() -> (
    None
):
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500),
            (second_review, card_id, 10, 100, 3, 2345, 2, 5, 2400),
        ],
    )

    missing = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        first_review_elapsed_source=rwkv_scheduler.RwkvFirstReviewElapsedSource.MISSING,
    )
    card_creation = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        first_review_elapsed_source=rwkv_scheduler.RwkvFirstReviewElapsedSource.CARD_CREATION,
    )
    deck_config = rwkv_scheduler._historical_rwkv_review_inputs(
        _rwkv_reviewer(
            rwkv_review_first_review_elapsed_from_card_creation=True,
            historical_review_rows=[
                (first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500),
                (second_review, card_id, 10, 100, 3, 2345, 2, 5, 2400),
            ],
        )
    )

    assert missing.reviews[0].current_elapsed_seconds == -1
    assert missing.reviews[0].current_elapsed_days == -1
    assert card_creation.reviews[0].current_elapsed_seconds == 3 * 86_400
    assert card_creation.reviews[0].current_elapsed_days == 3
    assert card_creation.reviews[1].current_elapsed_seconds == 90_000
    assert card_creation.reviews[1].current_elapsed_days == 1
    assert deck_config.reviews[0].current_elapsed_seconds == 3 * 86_400
    assert deck_config.reviews[0].current_elapsed_days == 3


def test_historical_rwkv_inputs_do_not_use_creation_for_non_learning_start() -> None:
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    reviewer = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True,
    )
    rows = [(first_review, card_id, 10, 100, 3, 1234, 1, 3, 2500)]
    reviewer.mw.col.db = SimpleNamespace(all=lambda _sql, *_args: rows)

    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    assert history.reviews[0].card_type == int(RwkvReviewState.REVIEW)
    assert history.reviews[0].current_elapsed_days == -1
    assert history.reviews[0].current_elapsed_seconds == -1


def test_historical_rwkv_inputs_use_scheduler_days_for_elapsed_days() -> None:
    first_review = (40 * 86_400 + 86_300) * 1000
    second_review = (41 * 86_400 + 100) * 1000
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, 1, 10, 100, 3, 1234, 1, 3, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 5, 2500),
        ],
    )

    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)

    assert history.reviews[1].current_elapsed_seconds == 200
    assert history.reviews[1].current_elapsed_days == 1


@pytest.mark.parametrize("shared_prediction", [True, False])
def test_first_review_elapsed_metrics_compare_only_shared_predictions(
    shared_prediction: bool,
) -> None:
    class ElapsedRuntime:
        def review(
            self,
            *,
            review_input: RwkvReviewInput,
            card_state: object | None,
            note_state: object | None,
            deck_state: object | None,
            preset_state: object | None,
            global_state: object | None,
        ) -> RwkvReviewTransition:
            del card_state, note_state, deck_state, preset_state, global_state
            if review_input.ease is None:
                if review_input.current_elapsed_seconds != -1 and (
                    not shared_prediction or review_input.identity.card_id != card_id
                ):
                    return RwkvReviewTransition()
                return RwkvReviewTransition(
                    prediction=RwkvReviewPrediction(
                        retrievability=(
                            0.8 if review_input.current_elapsed_seconds == -1 else 0.2
                        ),
                    ),
                )

            return RwkvReviewTransition()

    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    set_reviewer_backend(RwkvStatefulReviewerBackend(ElapsedRuntime()))
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (first_review, card_id, 10, 100, 1, 1234, 0, 3, 2500),
            (first_review + 1, card_id + 1, 11, 100, 3, 1234, 0, 3, 2500),
        ],
    )

    comparison = rwkv_scheduler.compare_rwkv_first_review_elapsed_metrics(
        reviewer.mw,
    )

    assert comparison["available"] is shared_prediction
    if not shared_prediction:
        return
    missing = comparison["missing"]
    card_creation = comparison["cardCreation"]
    assert isinstance(missing, dict)
    assert isinstance(card_creation, dict)
    assert missing["count"] == 1
    assert card_creation["count"] == 1
    assert missing["recallRate"] == card_creation["recallRate"] == 0
    assert missing["logLoss"] > card_creation["logLoss"]


def test_stateful_warmup_uses_creation_elapsed_only_for_initial_query() -> None:
    calls: list[RwkvReviewInput] = []

    class Runtime:
        def review(
            self,
            *,
            review_input: RwkvReviewInput,
            card_state: object | None,
            note_state: object | None,
            deck_state: object | None,
            preset_state: object | None,
            global_state: object | None,
        ) -> RwkvReviewTransition:
            del card_state, note_state, deck_state, preset_state, global_state
            calls.append(review_input)
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.5)
            )

    first_learning = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=1234,
        card_type=int(RwkvReviewState.LEARN_START),
        current_elapsed_days=3,
        current_elapsed_seconds=3 * 86_400,
    )
    backend = RwkvStatefulReviewerBackend(Runtime())

    backend.warm_up(
        [first_learning],
        review_ids=[123],
        prediction_recorder=lambda _review_id, _retrievability: None,
    )

    assert len(calls) == 2
    query, answer = calls
    assert query.is_query is True
    assert query.current_elapsed_days == 3
    assert query.current_elapsed_seconds == 3 * 86_400
    assert answer.is_query is False
    assert answer.current_elapsed_days == -1
    assert answer.current_elapsed_seconds == -1


def test_reviewer_rwkv_warmup_uses_historical_interval_split_rules() -> None:
    first_review = (39 * 86_400 + 100) * 1000
    second_review = (40 * 86_400 + 100) * 1000
    third_review = (41 * 86_400 + 100) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_dynamic_preset_replay=True,
        resolved_preset_id="addon:test:current",
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 20, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 30, 2400),
            (third_review, 1, 10, 100, 4, 3456, 1, 40, 2300),
        ],
    )
    reviewer.mw.col.get_config = lambda key: {
        "simulator_rules": [
            {
                "preset_id": "addon:test:young",
                "max_interval_days": 20.0,
            },
            {
                "preset_id": "addon:test:mature",
                "min_interval_days": 21.0,
            },
        ],
    }

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert [item.identity.preset_id for item in runtime.answered_inputs] == [
        _expected_preset_hash("addon:test:young"),
        _expected_preset_hash("addon:test:young"),
        _expected_preset_hash("addon:test:mature"),
    ]


def test_reviewer_rwkv_warmup_pins_resolved_preset_without_dynamic_replay() -> None:
    first_review = (39 * 86_400 + 100) * 1000
    second_review = (40 * 86_400 + 100) * 1000
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        resolved_preset_id=None,
        historical_review_rows=[
            (first_review, 1, 10, 100, 2, 1234, 1, 20, 2500),
            (second_review, 1, 10, 100, 3, 2345, 1, 30, 2400),
        ],
    )
    resolved_card_ids: list[int] = []

    def resolve_preset(card_id: int) -> SimpleNamespace:
        resolved_card_ids.append(card_id)
        return SimpleNamespace(id="addon:test:current")

    reviewer.mw.col.fsrs_preset_for_card = resolve_preset
    reviewer.mw.col.get_config = lambda key: {
        "simulator_rules": [
            {
                "preset_id": "addon:test:young",
                "max_interval_days": 20.0,
            },
            {
                "preset_id": "addon:test:mature",
                "min_interval_days": 21.0,
            },
        ],
    }

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert [item.identity.preset_id for item in runtime.answered_inputs] == [
        _expected_preset_hash("addon:test:current"),
        _expected_preset_hash("addon:test:current"),
    ]
    assert resolved_card_ids == [1]


def test_reviewer_rwkv_prediction_skips_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated.good.normal.review.scheduled_days == 3
    assert runtime.reviewed == []
    assert runtime.queries == []
    assert current_reviewer_retrievability(reviewer, card) is None


def test_reviewer_prediction_does_not_restore_cache_during_card_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))
    restore_calls = 0

    def restore(_reviewer: object, **_kwargs: object) -> None:
        nonlocal restore_calls
        restore_calls += 1
        return None

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert updated.good.normal.review.scheduled_days == 3
    assert restore_calls == 0
    assert not rwkv_scheduler._reviewer_backend_warmup_pending(reviewer)


def test_reviewer_rwkv_answer_update_skips_until_background_warmup_finishes() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(historical_review_rows=[], rpc=rpc)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == []
    assert rpc.card_info_calls == [{"card_id": 1, "retrievability": None}]

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == [(1, 3)]
    assert rpc.card_info_calls == [
        {"card_id": 1, "retrievability": None},
        {"card_id": 1, "retrievability": None},
    ]


def test_waiting_reviewer_answer_preserves_state_until_backend_is_available() -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((getattr(card, "id"), ease))

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    set_reviewer_backend(cast(Any, backend))
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)
    rwkv_scheduler._set_rwkv_card_info_score(reviewer, 1, 0.45)

    release = threading.Event()
    holder = _start_multi_batch_execution_lock_holder(release)
    completed = threading.Event()

    def record_answer() -> None:
        record_reviewer_answer(
            reviewer,
            card,
            ease=3,
        )
        completed.set()

    worker = threading.Thread(target=record_answer)
    worker.start()
    try:
        assert not completed.wait(timeout=0.1)
        assert rwkv_scheduler._reviewer_backend_warmup_states[key] == identity
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert backend.answers == [(1, 3)]
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] is None
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1
    assert rpc.card_info_calls[-1] == {"card_id": 1, "retrievability": None}
    assert 1 not in rpc.active_scores


def test_waiting_reviewer_answer_preserves_replacement_backend_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.answers: list[tuple[int, int]] = []

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            self.answers.append((getattr(card, "id"), ease))

    original_backend = Backend()
    replacement_backend = Backend()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    set_reviewer_backend(cast(Any, original_backend))
    pending_check_started = threading.Event()
    release_pending_check = threading.Event()
    original_pending = rwkv_scheduler._reviewer_backend_warmup_pending
    first_check = True

    def pending(current_reviewer: object) -> bool:
        nonlocal first_check
        if first_check:
            first_check = False
            pending_check_started.set()
            assert release_pending_check.wait(timeout=5)
        return original_pending(current_reviewer)

    monkeypatch.setattr(
        warmup,
        "_reviewer_backend_warmup_pending",
        pending,
    )
    completed = threading.Event()

    def record_answer() -> None:
        record_reviewer_answer(reviewer, card, ease=3)
        completed.set()

    worker = threading.Thread(target=record_answer)
    worker.start()
    try:
        assert pending_check_started.wait(timeout=5)
        set_reviewer_backend(cast(Any, replacement_backend))
        replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert replacement_key is not None
        identity = _rwkv_resident_identity()
        with rwkv_scheduler._reviewer_backend_state_lock:
            rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] = identity
            rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] = (
                0,
                identity,
            )
    finally:
        release_pending_check.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert completed.is_set()
    assert original_backend.answers == []
    assert replacement_backend.answers == []
    assert rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] == (
        0,
        identity,
    )


@pytest.mark.parametrize("fail_after_replacement", [False, True])
def test_reviewer_answer_callback_preserves_replacement_backend_state(
    fail_after_replacement: bool,
) -> None:
    class ReplacementBackend:
        pass

    replacement_backend = ReplacementBackend()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = object()
    identity = _rwkv_resident_identity()

    class ReplacingBackend:
        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            set_reviewer_backend(cast(Any, replacement_backend))
            replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
            assert replacement_key is not None
            with rwkv_scheduler._reviewer_backend_state_lock:
                rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] = (
                    identity
                )
                rwkv_scheduler._rwkv_memorised_history_identity_cache[
                    replacement_key
                ] = (0, identity)
            if fail_after_replacement:
                raise RuntimeError("simulated stale backend failure")

    set_reviewer_backend(cast(Any, ReplacingBackend()))

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    replacement_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert replacement_key is not None
    assert runtime_state._reviewer_backend is replacement_backend
    assert rwkv_scheduler._reviewer_backend_warmup_states[replacement_key] == identity
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[replacement_key] == (
        0,
        identity,
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(
            replacement_key,
            0,
        )
        == 0
    )


def test_reviewer_answer_invalidates_in_flight_warmup_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None

    def restore(
        _reviewer: object,
        **_kwargs: object,
    ) -> rwkv_scheduler.RwkvResidentStateIdentity:
        record_reviewer_answer(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
            ease=3,
        )
        return _rwkv_resident_identity()

    monkeypatch.setattr(
        cache_read,
        "_restore_reviewer_backend_cache",
        restore,
    )

    assert rwkv_scheduler._prepare_reviewer_backend_from_cache(reviewer) is False
    assert runtime.reviewed == []
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_pending_generations


def test_reviewer_answer_failure_invalidates_resident_state() -> None:
    class Backend(RwkvStatefulReviewerBackend):
        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            raise RuntimeError("simulated review update failure")

    backend = Backend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_reviewer_answer_keeps_runtime_warm_but_clears_its_identity() -> None:
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )

    record_reviewer_answer(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        ease=3,
    )

    assert runtime.reviewed == [(1, 3)]
    assert rwkv_scheduler._reviewer_backend_warmed_up(reviewer)
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1


def test_reviewer_rwkv_answer_does_not_store_cache_after_answer(
    tmp_path,
) -> None:
    review_id = (42 * 86_400 + 1000) * 1000
    rows = [(review_id, 1, 10, 100, 3, 1234, 1, 5, 2500)]
    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    update_reviewer_scheduling_states(states, reviewer, card)
    record_reviewer_answer(reviewer, card, ease=3)

    assert runtime.reviewed == [(1, 3)]
    assert reviewer.mw.col.rwkv_retrievability_rows == []


def test_reviewer_rwkv_warmup_reports_review_progress() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    progress: list[RwkvWarmUpProgress] = []

    backend.warm_up(
        [
            _rwkv_review_input(card_id=1, note_id=10),
            _rwkv_review_input(card_id=2, note_id=20),
        ],
        progress=progress.append,
    )

    assert progress == [
        RwkvWarmUpProgress(processed_reviews=0, total_reviews=2),
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=2),
        RwkvWarmUpProgress(processed_reviews=2, total_reviews=2),
    ]


def test_rust_rwkv_warmup_chunk_size_fills_state_only_wavefront() -> None:
    assert _rust_warmup_chunk_size(0) == 1
    assert _rust_warmup_chunk_size(2) == 2
    assert _rust_warmup_chunk_size(4000) == 4000
    assert _rust_warmup_chunk_size(50000) == 16_384
    assert _rust_warmup_chunk_size(200000) == 16_384


def test_rust_rwkv_calibration_chunk_size_preserves_progress_chunks() -> None:
    assert _rust_warmup_chunk_size(0, record_predictions=True) == 1
    assert _rust_warmup_chunk_size(2, record_predictions=True) == 1
    assert _rust_warmup_chunk_size(4000, record_predictions=True) == 40
    assert _rust_warmup_chunk_size(50000, record_predictions=True) == 16_384


def test_reviewer_rwkv_warmup_progress_label_includes_elapsed_and_remaining() -> None:
    label = rwkv_scheduler._rwkv_replay_progress_label(
        "Building RWKV state cache",
        RwkvWarmUpProgress(processed_reviews=2, total_reviews=4),
        elapsed_seconds=6,
    )

    assert (
        label == "Building RWKV state cache: 2/4 reviews | elapsed: 6s | remaining: 6s"
    )


def test_reviewer_rwkv_warmup_progress_label_formats_long_times() -> None:
    label = rwkv_scheduler._rwkv_replay_progress_label(
        "Building RWKV state cache",
        RwkvWarmUpProgress(processed_reviews=1, total_reviews=2),
        elapsed_seconds=3661,
    )

    assert (
        label == "Building RWKV state cache: 1/2 reviews | "
        "elapsed: 1h 01m 01s | remaining: 1h 01m 01s"
    )
