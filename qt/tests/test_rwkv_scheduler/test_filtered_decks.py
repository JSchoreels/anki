# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from anki import collection_pb2
from anki.decks import DeckId, FilteredDeckConfig
from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    input_batches,
    prediction_batches,
    queue_context,
    queue_scores,
    settings,
    statistics,
    warmup,
)
from aqt.rwkv_scheduler import (
    RwkvReviewCandidate,
    RwkvReviewPrediction,
    prepare_filtered_deck_retrievability_scores,
    prepare_stats_retrievability_scores,
    set_reviewer_backend,
)

from .reviewers import _rwkv_queue_reviewer, _rwkv_review_input, _RwkvQueueScoreRpc


@pytest.mark.parametrize(
    (
        "search",
        "order",
        "prepare_instant_due",
        "prepare_curve_due",
        "prepare_curve_retrievability",
    ),
    [
        (
            '"deck:Japan::1. Vocabulary" prop:rwkv:r<0.9',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" prop:rwkv-curve:r<0.9',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            False,
            True,
        ),
        (
            '"deck:Japan::1. Vocabulary"',
            FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            False,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" is:rwkv:due',
            FilteredDeckConfig.SearchTerm.DUE,
            True,
            False,
            False,
        ),
        (
            '"deck:Japan::1. Vocabulary" is:rwkv-curve:due',
            FilteredDeckConfig.SearchTerm.DUE,
            False,
            True,
            False,
        ),
    ],
)
def test_filtered_deck_retrievability_prepares_rwkv_candidate_scores(
    monkeypatch: pytest.MonkeyPatch,
    search: str,
    order: int,
    prepare_instant_due: bool,
    prepare_curve_due: bool,
    prepare_curve_retrievability: bool,
) -> None:
    class Collection:
        def __init__(self) -> None:
            self.build_calls: list[tuple[tuple[str, ...], str]] = []

        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            self.build_calls.append((searches, joiner))
            return "union search" if joiner == "OR" else "restricted search"

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=9999,
                order=order,
            )
        ]
    )
    prepared: list[tuple[object, str, bool, bool, bool]] = []

    def prepare(
        reviewer: object,
        search: str,
        *,
        warm_up_if_needed: bool = False,
        allow_full_replay: bool = True,
        prepare_instant_due: bool = False,
        prepare_curve_due: bool = False,
        prepare_curve_retrievability: bool = False,
        snapshot_key: str | None = None,
    ) -> rwkv_scheduler.RwkvStatsPreparationStatus:
        assert warm_up_if_needed
        assert allow_full_replay
        assert snapshot_key == rwkv_scheduler.RWKV_FILTERED_BUILD_SNAPSHOT_KEY
        prepared.append(
            (
                reviewer,
                search,
                prepare_instant_due,
                prepare_curve_due,
                prepare_curve_retrievability,
            )
        )
        return rwkv_scheduler.RwkvStatsPreparationStatus.READY

    monkeypatch.setattr(
        statistics,
        "prepare_stats_retrievability_scores",
        prepare,
    )

    status = prepare_filtered_deck_retrievability_scores(reviewer, config)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert col.build_calls == [
        ((search,), "OR"),
        (("union search", "-is:suspended"), "AND"),
    ]
    assert prepared == [
        (
            reviewer,
            "restricted search",
            prepare_instant_due,
            prepare_curve_due,
            prepare_curve_retrievability,
        )
    ]


def test_filtered_deck_candidate_scoring_excludes_suspended_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Collection:
        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            return f" {joiner} ".join(f"({search})" for search in searches)

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=100,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
            for search in ("deck:Japanese", "tag:vocabulary")
        ]
    )
    prepared: list[str] = []

    def prepare(
        reviewer: object, search: str, **kwargs: Any
    ) -> rwkv_scheduler.RwkvStatsPreparationStatus:
        prepared.append(search)
        return rwkv_scheduler.RwkvStatsPreparationStatus.READY

    monkeypatch.setattr(statistics, "prepare_stats_retrievability_scores", prepare)

    status = prepare_filtered_deck_retrievability_scores(reviewer, config)

    assert status == rwkv_scheduler.RwkvStatsPreparationStatus.READY
    assert prepared == ["((deck:Japanese) OR (tag:vocabulary)) AND (-is:suspended)"]
    assert "is:buried" not in prepared[0]
    assert "deck:filtered" not in prepared[0]


def test_filtered_deck_invalid_search_reports_search_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo such as `is:rwkv:r<.95` shows Anki's search error, not an RWKV one."""

    from anki.errors import SearchError

    class Collection:
        def build_search_string(self, *searches: str, joiner: str = "AND") -> str:
            raise SearchError("Invalid search", None, None, None)

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=Collection()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search='"deck:Japan::1. Vocabulary" is:rwkv:r<.95',
                limit=9999,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
        ]
    )
    prepare = MagicMock()
    monkeypatch.setattr(statistics, "prepare_stats_retrievability_scores", prepare)

    with pytest.raises(SearchError):
        prepare_filtered_deck_retrievability_scores(reviewer, config)
    prepare.assert_not_called()


def test_filtered_deck_fsrs_retrievability_does_not_prepare_rwkv_scores() -> None:
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=object()))
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search='"deck:Japan::1. Vocabulary" prop:r<0.9',
                limit=9999,
                order=FilteredDeckConfig.SearchTerm.DUE,
            )
        ]
    )

    assert prepare_filtered_deck_retrievability_scores(reviewer, config) is None


def test_filtered_deck_retrievability_warms_cold_rwkv_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(db=object())),
    )
    set_reviewer_backend(object())  # type: ignore[arg-type]
    warmups: list[object] = []

    def warm_up(candidate: object) -> bool:
        warmups.append(candidate)
        return True

    monkeypatch.setattr(warmup, "_warm_up_reviewer_backend", warm_up)

    assert rwkv_scheduler._prepare_reviewer_backend_for_filtered_deck(reviewer)
    assert warmups == [reviewer]


@pytest.fixture
def rwkv_filtered_deck_context(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SimpleNamespace, FilteredDeckConfig]:
    import aqt
    from aqt.operations import scheduling

    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(), review_order=0, card_count=1
    )
    col = reviewer.mw.col
    col.find_cards = lambda search, order=False: [1]
    col.build_search_string = lambda *searches, joiner="AND": f" {joiner} ".join(
        searches
    )
    config = FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search="deck:current",
                limit=100,
                order=FilteredDeckConfig.SearchTerm.RETRIEVABILITY_ASCENDING,
            )
        ]
    )
    monkeypatch.setattr(aqt, "mw", None)
    monkeypatch.setattr(
        scheduling,
        "_run_preserving_rwkv_state",
        lambda col, mutation, **kwargs: mutation(),
    )
    monkeypatch.setattr(
        scheduling.tr,
        "qt_misc_rwkv_filtered_deck_preparation_failed",
        lambda: "RWKV filtered-deck preparation failed",
    )
    return reviewer, config


@pytest.mark.parametrize("operation", ["rebuild", "update"])
@pytest.mark.parametrize("outcome", ["ready", "prediction_error", "state_advance"])
def test_filtered_deck_waits_for_busy_backend_before_mutating(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
    operation: str,
    outcome: str,
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    class Backend:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.generation = 7
            self.predict_calls = 0

        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=5)
                if outcome == "state_advance":
                    self.generation += 1
            elif outcome == "prediction_error":
                raise RuntimeError("prediction failed")
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

        def state_generation(self) -> int:
            return self.generation

    reviewer, config = rwkv_filtered_deck_context
    col = reviewer.mw.col
    deck = FilteredDeckForUpdate(id=200, name="Anatomie 🩺", config=config)
    col.sched.get_or_create_filtered_deck = lambda **kwargs: deck
    mutations: list[int] = []

    def rebuild(deck_id: int) -> collection_pb2.OpChangesWithCount:
        mutations.append(deck_id)
        return collection_pb2.OpChangesWithCount(count=1)

    def update(deck: FilteredDeckForUpdate) -> collection_pb2.OpChangesWithId:
        mutations.append(deck.id)
        return collection_pb2.OpChangesWithId(id=deck.id)

    col.sched.rebuild_filtered_deck = rebuild
    col.sched.add_or_update_filtered_deck = update
    backend = Backend()
    set_reviewer_backend(backend)
    attempted = threading.Event()
    errors: list[Exception] = []
    results: list[object] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    @contextmanager
    def observe_nonblocking_access(**kwargs: Any) -> Iterator[object]:
        # Observe the busy result before releasing the competing prediction.
        with original_access(**kwargs) as active_backend:
            attempted.set()
            yield active_backend

    def access(**kwargs: Any) -> Any:
        if threading.current_thread() is filtered:
            if not kwargs.get("wait_for_access"):
                return observe_nonblocking_access(**kwargs)
            attempted.set()
        return original_access(**kwargs)

    monkeypatch.setattr(
        backend_access, "_try_reviewer_backend_prediction_access", access
    )

    def prepare_background() -> None:
        prepare_stats_retrievability_scores(reviewer, "deck:background")

    def prepare_filtered() -> None:
        try:
            results.append(
                scheduling._rebuild_filtered_deck(col, DeckId(200))
                if operation == "rebuild"
                else scheduling._add_or_update_filtered_deck(col, deck)
            )
        except Exception as exc:
            errors.append(exc)

    background = threading.Thread(target=prepare_background)
    filtered = threading.Thread(target=prepare_filtered)
    try:
        background.start()
        assert backend.started.wait(timeout=5)
        filtered.start()
        assert attempted.wait(timeout=5)
        assert mutations == []
    finally:
        backend.release.set()
        background.join(timeout=5)
        if filtered.ident is not None:
            filtered.join(timeout=5)

    assert not background.is_alive()
    assert not filtered.is_alive()
    if outcome == "ready":
        assert errors == []
        assert not any(
            record.message.startswith("RWKV filtered-deck preparation failed")
            for record in caplog.records
        )
        assert mutations == [200]
        assert results == [
            collection_pb2.OpChangesWithCount(count=1)
            if operation == "rebuild"
            else collection_pb2.OpChangesWithId(id=200)
        ]
        # Filtered builds read scores published under their reserved key. The
        # background stats publication waits briefly for the backend, so it
        # may land after the filtered build's under its own search.
        filtered_calls = [
            call
            for call in col._backend.stats_calls
            if call["search"] == rwkv_scheduler.RWKV_FILTERED_BUILD_SNAPSHOT_KEY
        ]
        assert filtered_calls
        call = filtered_calls[-1]
        assert [score.retrievability for score in call["scores"]] == [
            pytest.approx(0.64)
        ]
    else:
        assert mutations == []
        assert results == []
        assert len(errors) == 1
        assert isinstance(errors[0], RuntimeError)
        assert str(errors[0]) == "RWKV filtered-deck preparation failed"
        message = next(
            record.message
            for record in caplog.records
            if record.message.startswith("RWKV filtered-deck preparation failed")
        )
        assert (
            f"operation={'rebuild' if operation == 'rebuild' else 'add_or_update'}"
            in message
        )
        assert "deck_id=200" in message
        assert "deck_name='Anatomie 🩺'" in message
        assert "status=failed" in message
        assert "'search': 'deck:current'" in message
        assert "'order': 'RETRIEVABILITY_ASCENDING'" in message
        reason = "exception" if outcome == "prediction_error" else "state_changed"
        assert any(
            record.message.startswith("RWKV filtered-deck scoring stopped")
            and f"reason={reason}" in record.message
            for record in caplog.records
        )
        if outcome == "prediction_error":
            record = next(
                record
                for record in caplog.records
                if record.message.startswith("RWKV stats retrievability scoring failed")
            )
            assert "phase=fallback_scoring" in record.message
            assert record.exc_info is not None
            assert str(record.exc_info[1]) == "prediction failed"


def test_filtered_deck_warmup_failure_logs_both_filters(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    reviewer, config = rwkv_filtered_deck_context
    config.search_terms.add(
        search="tag:inactive", limit=0, order=FilteredDeckConfig.SearchTerm.RANDOM
    )
    config.reschedule = True
    deck = FilteredDeckForUpdate(id=200, name="Anatomie", config=config)
    set_reviewer_backend(object())  # type: ignore[arg-type]
    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_filtered_deck",
        lambda reviewer: False,
    )

    with pytest.raises(RuntimeError, match="RWKV filtered-deck preparation failed"):
        scheduling._prepare_filtered_deck_retrievability_scores(
            reviewer.mw.col, deck, operation="rebuild"
        )

    messages = [record.message for record in caplog.records]
    assert any(
        "reason=warmup_not_ready phase=warmup status=failed" in message
        for message in messages
    )
    message = next(
        message
        for message in messages
        if message.startswith("RWKV filtered-deck preparation failed")
    )
    assert "reschedule=True" in message
    assert (
        "'filter': 1, 'search': 'deck:current', 'limit': 100, "
        "'order': 'RETRIEVABILITY_ASCENDING'" in message
    )
    assert (
        "'filter': 2, 'search': 'tag:inactive', 'limit': 0, 'order': 'RANDOM'"
        in message
    )


def test_filtered_deck_random_filters_log_scores_not_required(
    caplog: pytest.LogCaptureFixture,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    from anki.scheduler import FilteredDeckForUpdate
    from aqt.operations import scheduling

    reviewer, config = rwkv_filtered_deck_context
    config.search_terms[
        0
    ].search = '"deck:Medizin 🩺::Ankiphil - Vorklinik::Anatomie" is:due prop:due>-7'
    config.search_terms[0].order = FilteredDeckConfig.SearchTerm.RANDOM
    config.search_terms.add(
        search="(is:due OR is:new) tag:#Ankiphil_Vorklinik_v6.0::#Fächer::Anatomie::Blut",
        limit=100,
        order=FilteredDeckConfig.SearchTerm.RANDOM,
    )
    deck = FilteredDeckForUpdate(id=200, name="Anatomie", config=config)

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        scheduling._prepare_filtered_deck_retrievability_scores(
            reviewer.mw.col, deck, operation="rebuild"
        )

    assert any("status=not_required" in record.message for record in caplog.records)
    assert not any(
        record.levelname in {"WARNING", "ERROR"} for record in caplog.records
    )


def test_filtered_deck_prepares_scores_when_concurrent_stats_are_deferred(
    monkeypatch: pytest.MonkeyPatch,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    class Backend:
        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

    reviewer, config = rwkv_filtered_deck_context
    backend = Backend()
    set_reviewer_backend(backend)
    deferred = threading.Event()
    release = threading.Event()
    filtered_started = threading.Event()
    statuses: dict[str, rwkv_scheduler.RwkvStatsPreparationStatus | None] = {}
    original_finish = rwkv_scheduler._finish_rwkv_stats_prepare
    original_begin = rwkv_scheduler._begin_rwkv_stats_prepare

    def finish(*args: Any) -> None:
        if threading.current_thread() is stats:
            deferred.set()
            assert release.wait(timeout=5)
        original_finish(*args)

    def begin(key: rwkv_scheduler.RwkvStatsPrepareKey) -> Any:
        result = original_begin(key)
        if threading.current_thread() is filtered:
            filtered_started.set()
        return result

    monkeypatch.setattr(statistics, "_finish_rwkv_stats_prepare", finish)
    monkeypatch.setattr(statistics, "_begin_rwkv_stats_prepare", begin)

    def prepare_stats() -> None:
        statuses["stats"] = prepare_stats_retrievability_scores(
            reviewer, "deck:current"
        )

    def prepare_filtered() -> None:
        statuses["filtered"] = prepare_filtered_deck_retrievability_scores(
            reviewer, config
        )

    stats = threading.Thread(target=prepare_stats)
    filtered = threading.Thread(target=prepare_filtered)
    try:
        with rwkv_scheduler._try_reviewer_backend_prediction_access(
            expected_backend=backend,
        ) as active_backend:
            assert active_backend is backend
            stats.start()
            assert deferred.wait(timeout=5)
            filtered.start()
            assert filtered_started.wait(timeout=5)
    finally:
        release.set()
        stats.join(timeout=5)
        if filtered.ident is not None:
            filtered.join(timeout=5)

    assert not stats.is_alive()
    assert not filtered.is_alive()
    assert statuses == {
        "stats": rwkv_scheduler.RwkvStatsPreparationStatus.PENDING,
        "filtered": rwkv_scheduler.RwkvStatsPreparationStatus.READY,
    }
    call = reviewer.mw.col._backend.stats_calls[-1]
    assert [score.retrievability for score in call["scores"]] == [pytest.approx(0.64)]


def test_filtered_deck_rebuild_waits_through_qt_background_tasks(
    monkeypatch: pytest.MonkeyPatch,
    rwkv_filtered_deck_context: tuple[SimpleNamespace, FilteredDeckConfig],
) -> None:
    import aqt
    from anki.scheduler import FilteredDeckForUpdate
    from aqt import operations
    from aqt.operations import scheduling
    from aqt.qt import QCoreApplication, QEventLoop, QTimer
    from aqt.taskman import TaskManager

    class Backend:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.predict_calls = 0

        def predict_reviews(
            self, candidates: list[RwkvReviewCandidate]
        ) -> list[RwkvReviewPrediction]:
            self.predict_calls += 1
            if self.predict_calls == 1:
                self.started.set()
                assert self.release.wait(timeout=5)
            return [RwkvReviewPrediction(retrievability=0.64) for _ in candidates]

    app = QCoreApplication.instance() or QCoreApplication([])
    reviewer, config = rwkv_filtered_deck_context
    mw = reviewer.mw
    mw.reviewer = reviewer
    mw.weakref = lambda: mw
    progress_events: list[str] = []
    background_events: list[str] = []
    mw.progress = SimpleNamespace(
        start=lambda **kwargs: progress_events.append("started"),
        finish=lambda: progress_events.append("finished"),
    )
    mw._increase_background_ops = lambda: background_events.append("started")
    mw._decrease_background_ops = lambda: background_events.append("finished")
    taskman = TaskManager(mw)
    mw.taskman = taskman
    monkeypatch.setattr(aqt, "mw", mw)
    monkeypatch.setattr(operations, "on_op_finished", lambda *args: None)
    deck = FilteredDeckForUpdate(id=200, config=config)
    mw.col.sched.get_or_create_filtered_deck = lambda **kwargs: deck
    worker_threads: list[bool] = []

    def rebuild(deck_id: int) -> collection_pb2.OpChangesWithCount:
        assert deck_id == 200
        worker_threads.append(threading.current_thread() is not threading.main_thread())
        return collection_pb2.OpChangesWithCount(count=1)

    mw.col.sched.rebuild_filtered_deck = rebuild
    backend = Backend()
    set_reviewer_backend(backend)
    loop = QEventLoop()
    waiting: list[tuple[bool, list[bool], list[str]]] = []
    original_access = rwkv_scheduler._try_reviewer_backend_prediction_access

    def observe_waiting() -> None:
        waiting.append(
            (
                threading.current_thread() is threading.main_thread(),
                list(worker_threads),
                list(background_events),
            )
        )
        backend.release.set()

    def access(**kwargs: Any) -> Any:
        if kwargs.get("wait_for_access"):
            taskman.run_on_main(observe_waiting)
        return original_access(**kwargs)

    monkeypatch.setattr(
        backend_access, "_try_reviewer_backend_prediction_access", access
    )
    results: list[int] = []
    errors: list[Exception] = []

    def success(result: collection_pb2.OpChangesWithCount) -> None:
        assert threading.current_thread() is threading.main_thread()
        results.append(result.count)
        loop.quit()

    def failure(error: Exception) -> None:
        errors.append(error)
        loop.quit()

    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(loop.quit)
    timeout.start(5_000)
    holder = taskman.run_in_background(
        lambda: prepare_stats_retrievability_scores(reviewer, "deck:background"),
        uses_collection=False,
    )
    try:
        assert backend.started.wait(timeout=5)
        scheduling.rebuild_filtered_deck(parent=mw, deck_id=DeckId(200)).success(
            success
        ).failure(failure).run_in_background()
        loop.exec()
        assert errors == []
        assert waiting == [(True, [], ["started"])]
        assert results == [1]
        assert worker_threads == [True]
        assert background_events == ["started", "finished"]
        assert progress_events == ["started", "finished"]
        # Stats can defer publication while the filtered operation holds access.
        assert holder.result(timeout=5) in {
            rwkv_scheduler.RwkvStatsPreparationStatus.READY,
            rwkv_scheduler.RwkvStatsPreparationStatus.PENDING,
        }
    finally:
        timeout.stop()
        backend.release.set()
        taskman._collection_executor.shutdown()
        taskman._no_collection_executor.shutdown()
        app.processEvents()


def test_filtered_deck_curve_due_uses_current_curve_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    due_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        current_elapsed_days=7,
        target_retentions=(0.8, 0.8, 0.8, 0.8),
    )
    future_input = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        current_elapsed_days=2,
        target_retentions=(0.9, 0.9, 0.9, 0.9),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, due_input), (2, future_input)]},
        loaded_rows=2,
        parsed_cards=2,
        cards_with_state=2,
        disabled_config_cards=0,
        eligible_cards=2,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_search",
        lambda **_kwargs: input_build,
    )
    monkeypatch.setattr(
        queue_context,
        "_resolve_dynamic_desired_retentions_for_input_build",
        lambda _reviewer, build: build,
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_curve_enabled_input_build",
        lambda _reviewer, build: build,
    )
    monkeypatch.setattr(
        prediction_batches,
        "_rwkv_review_predictions_for_inputs",
        lambda *_args, **_kwargs: [
            RwkvReviewPrediction(
                retrievability=0.7,
                curve_retrievability=0.6,
                current_interval=5,
            ),
            RwkvReviewPrediction(
                retrievability=0.9,
                curve_retrievability=0.8,
                current_interval=5,
            ),
        ],
    )
    monkeypatch.setattr(
        queue_scores,
        "_fresh_rwkv_review_queue_score_map",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        statistics,
        "_rwkv_filtered_deck_intervening_reviews_by_card_id",
        lambda _reviewer, _inputs: {1: 3},
    )

    backend = SimpleNamespace(cached_review_input_predictions=lambda _inputs: None)
    previous_backend = set_reviewer_backend(backend)  # type: ignore[arg-type]
    try:
        result = rwkv_scheduler._rwkv_stats_graph_scores_for_search(
            reviewer=SimpleNamespace(),
            search="is:rwkv-curve:due",
            prepare_instant_due=True,
            prepare_curve_due=True,
            prepare_curve_retrievability=True,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert result is not None
    assert result.scores == [(1, 0.7), (2, 0.9)]
    assert result.curve_scores == [(1, 0.6), (2, 0.8)]
    assert result.target_retentions_by_card_id == {1: 0.8, 2: 0.9}
    assert result.intervening_reviews_by_card_id == {1: 3}
    assert result.curve_due_card_ids == frozenset({1})
