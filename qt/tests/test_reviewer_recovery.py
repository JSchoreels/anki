# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from aqt import rwkv_scheduler
from aqt.reviewer import Reviewer
from aqt.rwkv import deck_counts, review_queue, runtime_state, state_cache, warmup


@pytest.fixture
def cold_reviewer(monkeypatch: pytest.MonkeyPatch) -> tuple[Reviewer, SimpleNamespace]:
    state = SimpleNamespace(ready=False, queued=False, builds=[], shown=[], exits=[])

    class Taskman:
        def with_progress(self, task, on_done, **kwargs) -> None:
            state.builds.append((task, on_done, kwargs))

        def run_in_background(self, task, on_done, **kwargs) -> None:
            if on_done.__name__ == "advanced":
                state.builds.append((task, on_done, kwargs))
                return
            future = Future()
            future.set_result(task())
            on_done(future)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "transition"
    reviewer._reps = 1
    reviewer._previous_card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer._card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer.mw = SimpleNamespace(state="review", col=object(), taskman=Taskman())

    def move_to_state(target: str) -> None:
        reviewer.mw.state = target
        state.exits.append(target)

    def fetch() -> None:
        if state.queued:
            reviewer.card = SimpleNamespace(id=456)

    def show_question() -> None:
        reviewer.state = "question"
        state.shown.append(reviewer.card.id)

    def install(*args, **kwargs) -> bool:
        state.queued = True
        return True

    reviewer.mw.moveToState = move_to_state
    reviewer._get_rwkv_undo_restored_card = lambda: False
    reviewer._get_next_v3_card = fetch
    reviewer._showQuestion = show_question
    reviewer._cancel_qa_transition = lambda: None
    monkeypatch.setattr(runtime_state, "_reviewer_backend", object())
    monkeypatch.setattr(rwkv_scheduler, "reviewer_queue_order_enabled", lambda _: True)
    monkeypatch.setattr(review_queue, "reviewer_queue_order_enabled", lambda _: True)
    monkeypatch.setattr(
        state_cache, "_rwkv_resident_state_ready", lambda _: state.ready
    )
    monkeypatch.setattr(
        warmup, "warm_up_rwkv_state", lambda *args, **kwargs: state.ready
    )

    def warmup_steps(*args, **kwargs):
        yield from ()
        return state.ready

    monkeypatch.setattr(warmup, "_reviewer_backend_warmup_steps", warmup_steps)
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda _, **kwargs: object(),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "install_reviewer_queue_order_async_result", install
    )
    monkeypatch.setattr(
        deck_counts,
        "prewarm_reviewer_queue_score_cache",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr("aqt.utils.tooltip", lambda *args, **kwargs: None)
    return reviewer, state


def test_next_card_recovers_cold_rwkv_state_before_ending(cold_reviewer) -> None:
    reviewer, state = cold_reviewer

    reviewer.nextCard()

    assert state.exits == []
    assert state.shown == []
    assert reviewer._review_actions_are_blocked()
    task, on_done, options = state.builds.pop()
    assert "label" not in options
    state.ready = True
    future = Future()
    future.set_result(task())
    on_done(future)

    assert state.shown == [456]
    assert state.exits == []
    assert not reviewer._review_actions_are_blocked()


def test_next_card_waits_for_existing_rwkv_recovery(cold_reviewer) -> None:
    reviewer, state = cold_reviewer
    completed = []
    rwkv_scheduler.build_rwkv_state_cache_with_progress(
        reviewer.mw, on_done=completed.append
    )

    reviewer.nextCard()
    reviewer.nextCard()

    assert state.exits == []
    assert len(state.builds) == 1
    task, on_done, _options = state.builds.pop()
    state.ready = True
    future = Future()
    future.set_result(task())
    on_done(future)

    assert state.shown == [456]
    assert completed == [True]
    assert state.exits == []


def test_next_card_waits_for_rebuild_after_existing_cache_misses(
    cold_reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewer, state = cold_reviewer
    monkeypatch.setattr(
        state_cache, "load_rwkv_state_cache", lambda *args, **kwargs: False
    )
    prompts = []
    monkeypatch.setattr(
        state_cache,
        "_show_rwkv_state_cache_prompt",
        lambda _mw: prompts.append(True),
    )
    rwkv_scheduler.load_rwkv_state_cache_with_progress(
        reviewer.mw, prompt_if_unavailable=True
    )
    reviewer.nextCard()
    assert state.exits == []
    assert len(state.builds) == 1
    task, on_done, _options = state.builds.pop()
    future = Future()
    future.set_result(task())
    on_done(future)

    assert state.exits == []
    task, on_done, _options = state.builds.pop()
    state.ready = True
    future = Future()
    future.set_result(task())
    on_done(future)
    assert state.shown == [456]
    assert not reviewer._review_actions_are_blocked()
    assert prompts == []


@pytest.mark.parametrize("failure", [False, RuntimeError("recovery failed")])
def test_next_card_stops_retrying_when_rwkv_recovery_fails(
    cold_reviewer, failure
) -> None:
    reviewer, state = cold_reviewer
    reviewer.nextCard()
    task, on_done, _options = state.builds.pop()
    future = Future()
    if isinstance(failure, Exception):
        future.set_exception(failure)
    else:
        future.set_result(task())
    on_done(future)

    assert state.exits == ["overview"]
    assert state.shown == []
    assert state.builds == []
    assert not reviewer._review_actions_are_blocked()


@pytest.mark.parametrize("changed_target", ["overview", "collection", "generation"])
def test_next_card_ignores_stale_rwkv_recovery(cold_reviewer, changed_target) -> None:
    reviewer, state = cold_reviewer
    reviewer.nextCard()
    task, on_done, _options = state.builds.pop()
    if changed_target == "overview":
        reviewer.mw.state = "overview"
    elif changed_target == "collection":
        reviewer.mw.col = object()
    else:
        reviewer._review_card_generation += 1
    state.ready = True
    future = Future()
    future.set_result(task())
    on_done(future)

    assert state.shown == []
    assert state.exits == []
    assert not state.queued


def test_next_card_ends_normally_when_rwkv_state_is_ready(cold_reviewer) -> None:
    reviewer, state = cold_reviewer
    state.ready = True

    reviewer.nextCard()

    assert state.exits == ["overview"]
    assert state.builds == []


def test_next_card_ends_when_recovered_rwkv_queue_is_empty(
    cold_reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewer, state = cold_reviewer
    monkeypatch.setattr(
        rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        lambda *args, **kwargs: True,
    )
    reviewer.nextCard()
    task, on_done, _options = state.builds.pop()
    state.ready = True
    future = Future()
    future.set_result(task())
    on_done(future)

    assert state.exits == ["overview"]
    assert state.builds == []


def test_next_card_recovers_through_qt_background_tasks(
    cold_reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event, current_thread, main_thread

    from aqt.qt import QCoreApplication, QEventLoop, QTimer
    from aqt.taskman import TaskManager

    app = QCoreApplication.instance() or QCoreApplication([])
    reviewer, state = cold_reviewer
    reviewer.mw.weakref = lambda: reviewer.mw
    taskman = TaskManager(reviewer.mw)
    reviewer.mw.taskman = taskman
    progress_events = []
    reviewer.mw.progress = SimpleNamespace(
        start=lambda **kwargs: progress_events.append(kwargs["label"]),
        finish=lambda: progress_events.append("finished"),
    )
    loop = QEventLoop()
    release = Event()
    waiting_states = []
    worker_threads = []

    def observe_waiting() -> None:
        waiting_states.append(
            (reviewer.mw.state, reviewer.card, reviewer._review_actions_are_blocked())
        )
        # A normal collection operation can finish while replay is still waiting.
        taskman.run_in_background(lambda: True, lambda future: release.set())

    def recover(*args, **kwargs) -> bool:
        worker_threads.append(current_thread() is not main_thread())
        taskman.run_on_main(observe_waiting)
        if not release.wait(10):
            raise TimeoutError("Qt did not deliver the recovery progress callback")
        state.ready = True
        return True

    def warmup_steps(*args, **kwargs):
        yield recover
        return state.ready

    monkeypatch.setattr(warmup, "_reviewer_backend_warmup_steps", warmup_steps)
    show_question = reviewer._showQuestion

    def show_and_finish() -> None:
        show_question()
        loop.quit()

    reviewer._showQuestion = show_and_finish
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(10_000)
    QTimer.singleShot(0, reviewer.nextCard)
    try:
        loop.exec()
        assert waiting_states == [("review", None, True)]
        assert worker_threads == [True]
        assert progress_events == []
        assert state.shown == [456]
        assert state.exits == []
        assert not reviewer._review_actions_are_blocked()
    finally:
        timeout.stop()
        release.set()
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()
        app.processEvents()


def test_post_answer_queue_refresh_finishes_before_next_question(
    cold_reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event, current_thread, main_thread

    from aqt.qt import QCoreApplication, QEventLoop, QTimer
    from aqt.taskman import TaskManager

    app = QCoreApplication.instance() or QCoreApplication([])
    reviewer, _state = cold_reviewer
    reviewer.mw.weakref = lambda: reviewer.mw
    taskman = TaskManager(reviewer.mw)
    reviewer.mw.taskman = taskman
    reviewer._answeredIds = []
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(new_count=0, learning_count=0, review_count=5)
    )
    reviewer.check_timebox = lambda: False
    loop = QEventLoop()
    release = Event()
    events = []

    def observe_waiting() -> None:
        events.append(("waiting", reviewer.state, reviewer.card.id))
        release.set()

    def score(*args, **kwargs) -> object:
        events.append(("worker", current_thread() is not main_thread()))
        taskman.run_on_main(observe_waiting)
        if not release.wait(10):
            raise TimeoutError("Qt did not deliver the waiting-state callback")
        return object()

    def install(*args, **kwargs) -> bool:
        events.append(("installed",))
        return True

    def next_card() -> None:
        events.append(("next",))
        loop.quit()

    reviewer.nextCard = next_card
    monkeypatch.setattr(
        rwkv_scheduler, "reviewer_queue_order_refresh_due", lambda _: False
    )
    monkeypatch.setattr(
        rwkv_scheduler, "reviewer_queue_order_refresh_before_next_card", lambda _: True
    )
    monkeypatch.setattr(rwkv_scheduler, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(
        rwkv_scheduler, "install_reviewer_queue_order_async_result", install
    )
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(10_000)
    QTimer.singleShot(0, lambda: reviewer._after_answering(3))
    try:
        loop.exec()
        assert events == [
            ("worker", True),
            ("waiting", "transition", 123),
            ("installed",),
            ("next",),
        ]
    finally:
        timeout.stop()
        release.set()
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()
        app.processEvents()
