# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest

from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import backend_access, input_batches, scheduling_states
from aqt.rwkv_scheduler import (
    RwkvIntervalOverride,
    RwkvReviewerPrediction,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewPrediction,
    RwkvStatefulReviewerBackend,
    current_reviewer_retrievability,
    record_collection_redo,
    record_collection_undo,
    record_reviewer_answer,
    rwkv_card_info_rows,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    _normal_review_state,
    _rwkv_card,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _SharedReviewRuntime, _undo_result, _UndoCounter


def test_reviewer_rwkv_undo_restores_previous_review_state() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    card_c = _rwkv_card(card_id=3, note_id=30, duration_millis=6789)

    counter.set(1)
    record_reviewer_answer(reviewer, card_a, ease=3)
    counter.set(2)
    record_reviewer_answer(reviewer, card_b, ease=4)
    assert update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.65)
    assert runtime.runtime_review_count == 2

    assert record_collection_undo(_undo_result(counter=2, next_counter=3)) == [2]
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.55)
    assert runtime.runtime_review_count == 1

    assert record_collection_undo(_undo_result(counter=1, next_counter=4)) == [1]
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_c)
    assert current_reviewer_retrievability(reviewer, card_c) == pytest.approx(0.45)
    assert runtime.runtime_review_count == 0


def test_reviewer_rwkv_undo_restores_resident_runtime_state() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_restores: list[
                tuple[RwkvReviewIdentity, RwkvReviewerStateSnapshot]
            ] = []

        def restore_warm_up_state(
            self,
            identity: RwkvReviewIdentity,
            snapshot: RwkvReviewerStateSnapshot,
        ) -> None:
            self.resident_restores.append((identity, snapshot))

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    counter = _UndoCounter(reviewer)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    counter.set(1)
    record_reviewer_answer(reviewer, card, ease=3)
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key],
        resident_identity,
    )
    record_collection_undo(_undo_result(counter=1, next_counter=2))

    assert len(runtime.resident_restores) == 1
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 2
    identity, snapshot = runtime.resident_restores[0]
    assert identity == RwkvReviewIdentity(1, 10, 100, 1000)
    assert snapshot.card_state is None
    assert snapshot.note_state is None
    assert snapshot.deck_state is None
    assert snapshot.preset_state is None
    assert snapshot.global_state is None


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_skips_runtime_while_backend_state_is_pending(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            return 1

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            return 1

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._reviewer_backend_warmup_generations[key] = 7
    rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] = 7
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (7, identity)

    assert operation(_undo_result(counter=1, next_counter=2)) == []

    assert handler_name not in backend.calls
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 8
    assert rwkv_scheduler._reviewer_backend_warmup_pending_generations[key] == 7


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_waits_for_backend_execution_without_losing_state(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            return 1

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            return 1

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    held = threading.Event()
    release = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            held.set()
            assert release.wait(timeout=5)

    holder = threading.Thread(target=hold_execution_lock)
    holder.start()
    assert held.wait(timeout=5)

    results: list[list[int]] = []
    completed = threading.Event()

    def invoke_operation() -> None:
        results.append(operation(_undo_result(counter=1, next_counter=2)))
        completed.set()

    worker = threading.Thread(target=invoke_operation)
    worker.start()
    try:
        assert not completed.wait(timeout=0.1)
        assert key in rwkv_scheduler._reviewer_backend_warmup_states
        assert rwkv_scheduler._rwkv_memorised_history_identity_cache[key] == (
            0,
            identity,
        )
    finally:
        release.set()
        holder.join(timeout=5)
        worker.join(timeout=5)

    assert completed.is_set()
    assert results == [[1]]
    assert backend.calls == [handler_name]
    assert rwkv_scheduler._reviewer_backend_warmup_states[key] is None
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1


@pytest.mark.parametrize(
    ("operation", "handler_name"),
    [
        (record_collection_undo, "answer_undone"),
        (record_collection_redo, "answer_redone"),
    ],
)
def test_collection_undo_redo_handler_failure_invalidates_state_without_raising(
    operation: Callable[[object], list[int]],
    handler_name: str,
) -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_undone")
            raise RuntimeError("undo failed")

        def answer_redone(self, counter: int, next_counter: int | None) -> int:
            self.calls.append("answer_redone")
            raise RuntimeError("redo failed")

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(historical_review_rows=[])
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[key] = (0, identity)

    assert operation(_undo_result(counter=1, next_counter=2)) == []

    assert backend.calls == [handler_name]
    assert key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[key] == 1


def test_reviewer_rwkv_undo_queues_restored_cards_in_reverse_answer_order() -> None:
    reviewer = SimpleNamespace(_answeredIds=[1, 2, 3])

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [3, 2])

    assert reviewer._answeredIds == [1]
    assert rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 3
    assert rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 2
    assert not rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) is None


def test_reviewer_rwkv_undo_marks_queue_scores_stale_without_dropping_patch_base() -> (
    None
):
    runtime = _SharedReviewRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    rpc = _RwkvQueueScoreRpc()
    rpc.active_scores.update({1: 0.77, 2: 0.66})
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer._answeredIds = [1]
    reviewer._rwkv_review_prediction = RwkvReviewerPrediction(
        card_id=1,
        retrievability=0.45,
        review_enabled=True,
        interval_override_used=False,
    )

    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.77, 2: 0.66}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90, 2: 0.90}
    rwkv_scheduler._rwkv_review_queue_score_generations[100] = 12
    rwkv_scheduler._rwkv_review_queue_score_config_keys[100] = (
        (),
        (),
    )
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = (
        rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={
                512: [(1, _rwkv_review_input(card_id=1, note_id=10))]
            },
            loaded_rows=1,
            parsed_cards=1,
            cards_with_state=1,
            disabled_config_cards=0,
            eligible_cards=1,
            deck_configs=1,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        )
    )

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [1])

    assert reviewer._answeredIds == []
    assert rpc.calls == []
    assert rpc.active_scores == {2: pytest.approx(0.66)}
    assert rpc.card_info_calls[-1] == {"card_id": 1, "retrievability": None}
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {
        100: {1: 0.77, 2: 0.66},
    }
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {
        100: {1: 0.90, 2: 0.90},
    }
    assert rwkv_scheduler._rwkv_review_queue_score_generations == {}
    assert rwkv_scheduler._rwkv_review_queue_score_config_keys == {
        100: ((), ()),
    }
    cached = rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key]
    assert cached.dirty_card_ids == (1,)
    assert cached.session_answered_ids == ()
    rows = rwkv_card_info_rows(
        reviewer=reviewer,
        card=_rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        fallback_source="FSRS",
    )
    assert dict(rows)["RWKV computed R"] == "45%"
    assert runtime.queries == [(1, None, None)]
    assert rpc.active_score_calls == []


def test_reviewer_rwkv_undo_refreshes_only_dirty_cached_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer._answeredIds = [1, 2, 3]
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert cache_key is not None
    cached = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={
            512: [
                (card_id, _rwkv_review_input(card_id=card_id, note_id=card_id * 10))
                for card_id in (1, 2, 3)
            ]
        },
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        session_answered_ids=(1, 2, 3),
    )
    rwkv_scheduler._rwkv_review_input_batch_cache(reviewer)[cache_key] = cached
    refreshed_card_ids: list[list[int]] = []

    def refresh(**kwargs: object) -> rwkv_scheduler.RwkvReviewInputBatchBuild:
        card_ids = list(cast(Sequence[int], kwargs["card_ids"]))
        refreshed_card_ids.append(card_ids)
        return replace(
            cached,
            inputs_by_batch_size={
                512: [
                    (
                        3,
                        replace(
                            _rwkv_review_input(card_id=3, note_id=30),
                            current_elapsed_days=7,
                        ),
                    )
                ]
            },
        )

    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_from_backend_for_ids",
        refresh,
    )

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [3])
    result = rwkv_scheduler._cached_rwkv_review_input_batch_build(
        reviewer,
        cache_key,
    )

    assert reviewer._answeredIds == [1, 2]
    assert refreshed_card_ids == [[3]]
    assert result is not None
    assert result.session_answered_ids == (1, 2)
    assert result.dirty_card_ids == ()
    assert {
        card_id
        for inputs in result.inputs_by_batch_size.values()
        for card_id, _ in inputs
    } == {1, 2, 3}


def test_reviewer_rwkv_record_undo_does_not_clear_scores_without_reviewer() -> None:
    class Backend:
        def __init__(self) -> None:
            self.undone: list[tuple[int, int | None]] = []

        def answer_undone(self, counter: int, next_counter: int | None) -> bool:
            self.undone.append((counter, next_counter))
            return True

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer()
    reviewer.mw.col._backend = rpc
    previous_backend = set_reviewer_backend(Backend())
    try:
        record_collection_undo(_undo_result(counter=2, next_counter=3))
    finally:
        backend = set_reviewer_backend(previous_backend)

    assert isinstance(backend, Backend)
    assert backend.undone == [(2, 3)]
    assert rpc.calls == []


def test_reviewer_rwkv_redo_reapplies_review_state_with_new_counter() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    counter = _UndoCounter(reviewer)
    card_a = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card_b = _rwkv_card(card_id=2, note_id=20, duration_millis=5678)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    counter.set(1)
    record_reviewer_answer(reviewer, card_a, ease=3)
    record_collection_undo(_undo_result(counter=1, next_counter=2))
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key],
        _rwkv_resident_identity(),
    )
    record_collection_redo(_undo_result(counter=2, next_counter=3))

    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.55)
    assert runtime.runtime_review_count == 1

    record_collection_undo(_undo_result(counter=3, next_counter=4))
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card_b)
    assert current_reviewer_retrievability(reviewer, card_b) == pytest.approx(0.45)
    assert runtime.runtime_review_count == 0


def test_redo_of_the_undo_restored_card_on_screen_lets_it_leave() -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer.card = SimpleNamespace(id=2)
    reviewer._rwkv_undo_restored_card_active = True

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])

    assert reviewer._rwkv_undo_restored_card_active is False


def test_redo_of_another_card_keeps_the_undo_restored_card_on_screen() -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer.card = SimpleNamespace(id=5)
    reviewer._rwkv_undo_restored_card_active = True

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])

    assert reviewer._rwkv_undo_restored_card_active is True


@pytest.mark.parametrize(
    "failure",
    ["no_backend", "not_ready", "busy", "no_prediction", "error", "states_error"],
)
def test_failed_prediction_does_not_reuse_old_answer_metadata(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer._review_card_generation = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=2, good=3, easy=4),
        s90_overrides=RwkvIntervalOverride(again=5, hard=6, good=7, easy=8),
    )
    rwkv_scheduler._store_reviewer_prediction(
        reviewer, card, prediction, review_enabled=True, interval_override_used=True
    )
    assert rwkv_scheduler.has_reviewer_prediction(reviewer)
    # The same card has been presented again after an answer or undo.
    reviewer._review_card_generation = 2
    assert rwkv_scheduler._current_reviewer_prediction(reviewer, card) is None
    assert not rwkv_scheduler.has_reviewer_prediction(reviewer)

    if failure != "no_backend":

        class Backend:
            def predict_review_curve(
                self, *, reviewer: object, card: object
            ) -> RwkvReviewPrediction | None:
                if failure == "error":
                    raise RuntimeError("prediction failed")
                if failure == "states_error":
                    return prediction
                return None

        backend = Backend()
        set_reviewer_backend(backend)
        monkeypatch.setattr(
            backend_access,
            "_reviewer_backend_ready_for_review",
            lambda _: failure != "not_ready",
        )
        monkeypatch.setattr(
            backend_access, "_reviewer_backend_warmed_up", lambda _: True
        )

        @contextmanager
        def access(**_kwargs: object) -> Iterator[object | None]:
            yield None if failure == "busy" else backend

        monkeypatch.setattr(
            backend_access, "_try_reviewer_backend_prediction_access", access
        )
        if failure == "states_error":

            def fail_to_build_states(*_args: object) -> SchedulingStates:
                raise RuntimeError("could not build scheduling states")

            monkeypatch.setattr(
                scheduling_states, "rwkv_curve_scheduling_states", fail_to_build_states
            )

    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert rwkv_scheduler._current_reviewer_prediction(reviewer, card) is None
    assert not hasattr(answer, "rwkv_s90")
    assert not hasattr(answer, "rwkv_retrievability")


@pytest.mark.parametrize("failure", ["no_prediction", "states_error"])
def test_answer_redraw_keeps_metadata_for_already_displayed_states(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=4, good=9, easy=18),
        s90_overrides=RwkvIntervalOverride(again=2, hard=5, good=10, easy=20),
    )

    class Backend:
        failed = False

        def predict_review(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction | None:
            if self.failed and failure == "no_prediction":
                return None
            return prediction

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer._review_card_generation = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=0))
    displayed = update_reviewer_scheduling_states(states, reviewer, card)
    assert displayed.good.normal.review.scheduled_days == 9
    reviewer._v3.states = displayed

    backend.failed = True
    if failure == "states_error":

        def fail_to_build_states(*_args: object) -> SchedulingStates:
            raise RuntimeError("could not build scheduling states")

        monkeypatch.setattr(
            scheduling_states, "rwkv_curve_scheduling_states", fail_to_build_states
        )
    redrawn = update_reviewer_scheduling_states(displayed, reviewer, card)
    assert redrawn == displayed
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert answer.rwkv_s90 == pytest.approx(10)
    assert answer.rwkv_retrievability == pytest.approx(0.62)


def test_repeated_card_does_not_inherit_previous_reviewer_prediction() -> None:
    from aqt.reviewer import Reviewer

    template = _rwkv_reviewer()
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = template.mw
    reviewer.mw.reviewer = reviewer
    reviewer._v3 = template._v3
    reviewer._review_card_generation = 0
    reviewer._reps = 1
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    reviewer.card = card
    reviewer._previous_card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer._card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer._get_rwkv_undo_restored_card = lambda: False

    def fetch_same_card() -> None:
        reviewer.card = card
        reviewer._v3 = template._v3

    reviewer._get_next_v3_card = fetch_same_card
    reviewer._showQuestion = lambda: None
    reviewer.set_review_actions_blocked = lambda _blocked: None
    reviewer._set_review_answer_actions_blocked = lambda _blocked: None
    reviewer.nextCard()

    prediction = RwkvReviewPrediction(
        retrievability=0.62,
        interval_overrides=RwkvIntervalOverride(again=1, hard=2, good=3, easy=4),
        s90_overrides=RwkvIntervalOverride(again=5, hard=6, good=7, easy=8),
    )

    class Backend:
        def predict_review(
            self, *, reviewer: object, card: object
        ) -> RwkvReviewPrediction:
            return prediction

    set_reviewer_backend(Backend())
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=2, fuzz_delta=0))
    update_reviewer_scheduling_states(states, reviewer, card)
    before = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(before, reviewer, card, ease=3)
    assert before.rwkv_s90 == 7

    reviewer.nextCard()
    assert reviewer.card is card
    set_reviewer_backend(None)
    update_reviewer_scheduling_states(SchedulingStates(), reviewer, card)
    answer = SimpleNamespace(answered_at_millis=(42 * 86_400 + 100) * 1000)
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease=3)
    assert not hasattr(answer, "rwkv_s90")
    assert not hasattr(answer, "rwkv_retrievability")
