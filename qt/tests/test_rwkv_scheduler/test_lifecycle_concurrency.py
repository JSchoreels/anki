# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import scheduling_states, warmup

from .live_collection import _answer_rwkv_test_card, _reviewed_rwkv_pair

_TIMEOUT = 10
_T = TypeVar("_T")


@contextmanager
def _worker(task: Callable[[], _T]) -> Iterator[Future[_T]]:
    result: Future[_T] = Future()

    def run() -> None:
        try:
            result.set_result(task())
        except BaseException as exc:
            result.set_exception(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        yield result
    finally:
        worker.join(_TIMEOUT)
        assert not worker.is_alive(), "RWKV worker did not finish"
    result.result(timeout=0)


@contextmanager
def _interrupt_publication(
    monkeypatch: pytest.MonkeyPatch,
    mw: SimpleNamespace,
    start: Callable[[], None],
) -> Iterator[None]:
    """Run the real collection task, pausing between replay and publication."""
    jobs: list[tuple[Callable[[], Any], Callable[[Future[Any]], None]]] = []

    def submit(
        task: Callable[[], Any],
        done: Callable[[Future[Any]], None],
        **_kwargs: object,
    ) -> None:
        jobs.append((task, done))

    publishing = threading.Event()
    resume = threading.Event()
    published: list[bool] = []
    publish = warmup._publish_reviewer_backend_state

    def pause(*args: Any, **kwargs: Any) -> bool:
        publishing.set()
        if not resume.wait(_TIMEOUT):
            raise TimeoutError("mutation blocked behind pending RWKV publication")
        published.append(publish(*args, **kwargs))
        return published[-1]

    with monkeypatch.context() as patch:
        patch.setattr(mw.taskman, "with_progress", submit)
        patch.setattr(mw.taskman, "run_in_background", submit, raising=False)
        patch.setattr(warmup, "_publish_reviewer_backend_state", pause)
        start()
        ((task, done),) = jobs
        with _worker(task) as result:
            # Wake the test promptly if the job fails or skips publication.
            result.add_done_callback(lambda _future: publishing.set())
            try:
                assert publishing.wait(_TIMEOUT), (
                    "RWKV worker never reached publication"
                )
                if result.done():
                    pytest.fail(
                        f"worker finished before publication: {result.result()!r}"
                    )
                assert rwkv_scheduler.rwkv_state_cache_loading(mw)
                yield
            finally:
                resume.set()
        done(result)
        assert published == [False]
        assert not rwkv_scheduler.rwkv_state_cache_loading(mw)
        assert not rwkv_scheduler._rwkv_resident_state_ready(mw)


@pytest.mark.parametrize("native_history", [True, False])
def test_review_during_post_sync_then_undo_during_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, _timers, card_ids = setup
        mw = reviewer.mw
        mw.state = "review"
        reviewer.op_executed = lambda *_args, **_kwargs: False
        initial = backend.cache_snapshot().card_states
        sync_finished: list[bool] = []
        recovery_finished: list[bool] = []

        def sync() -> None:
            rwkv_scheduler.refresh_rwkv_state_after_sync(
                mw,
                lambda: sync_finished.append(
                    rwkv_scheduler._rwkv_resident_state_ready(mw)
                ),
            )

        def recover() -> None:
            rwkv_scheduler.build_rwkv_state_cache_with_progress(
                mw,
                recovery_reason="review history changed",
                on_done=recovery_finished.append,
            )

        # Reuse the collection and backend to expose leaked claims across rounds.
        for card_id in (*card_ids, *card_ids):
            sync_finished.clear()
            recovery_finished.clear()
            with _interrupt_publication(monkeypatch, mw, sync):
                _answer_rwkv_test_card(reviewer, card_id, ease=1)
            assert sync_finished == [False]

            with _interrupt_publication(monkeypatch, mw, recover):
                # The recovery has replayed the answer that is about to be undone.
                assert backend.cache_snapshot().card_states[card_id] != initial[card_id]
                undone = mw.col.undo()
                assert rwkv_scheduler.record_collection_undo(undone) == []
            assert recovery_finished == [False]

            recover()
            assert recovery_finished == [False, True]
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert backend.cache_snapshot().card_states == initial


def test_predictions_during_and_after_live_answer_and_undo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history=True) as setup:
        reviewer, backend, _timers, (answered, queried) = setup
        col = reviewer.mw.col
        reviewer._v3.states = col.sched.get_scheduling_states(queried)
        query = scheduling_states._review_input_for_card(
            reviewer, col.get_card(queried)
        )
        assert query is not None
        inputs = [(queried, query)]
        initial = backend.cache_snapshot().card_states
        reads: list[list[tuple[int, float]] | None] = []

        def score(
            token: rwkv_scheduler._ReviewerBackendPredictionStateToken | None = None,
        ) -> list[tuple[int, float]] | None:
            return rwkv_scheduler._rwkv_review_scores_for_inputs(
                inputs, batch_size=1, state_token=token
            )

        def probe_during(update: Callable[..., Any]) -> Callable[..., Any]:
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                result = update(*args, **kwargs)
                # The runtime changed, but bookkeeping is still in progress.
                with _worker(score) as reading:
                    reads.append(reading.result(timeout=_TIMEOUT))
                return result

            return wrapped

        for name in ("review_answered", "answer_undone"):
            monkeypatch.setattr(backend, name, probe_during(getattr(backend, name)))

        for _ in range(4):
            reads.clear()
            before = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
                reviewer
            )
            assert before is not None
            assert score(before) == [(queried, 0.45)]
            _answer_rwkv_test_card(reviewer, answered, ease=1)
            assert reads == [None]
            with pytest.raises(rwkv_scheduler._ReviewerBackendPredictionAborted):
                score(before)

            after = rwkv_scheduler._capture_reviewer_backend_prediction_state_token(
                reviewer
            )
            assert after is not None
            assert score(after) == [(queried, 0.45)]
            assert rwkv_scheduler.record_collection_undo(col.undo()) == [answered]
            assert reads == [None, None]
            with pytest.raises(rwkv_scheduler._ReviewerBackendPredictionAborted):
                score(after)
            assert backend.cache_snapshot().card_states == initial
