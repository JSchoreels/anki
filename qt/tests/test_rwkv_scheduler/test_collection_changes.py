# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki import collection_pb2
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, invalidation, models, presets, runtime_state
from aqt.rwkv_scheduler import (
    RwkvReviewState,
    RwkvStatefulReviewerBackend,
    record_collection_redo,
    record_collection_undo,
    rwkv_review_identity,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_card,
    _rwkv_queue_reviewer,
    _rwkv_resident_identity,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _CacheRuntime, _undo_result, _UndoCounter


@pytest.mark.parametrize(
    "nested_editor",
    [False, True],
    ids=["legacy-editor", "new-editor-window"],
)
def test_editor_change_keeps_resident_state_for_undo_restored_card(
    nested_editor: bool,
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    rwkv_scheduler._invalidate_reviewer_transient_scores_after_undo(reviewer, [1])
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {}

    identity = rwkv_review_identity(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
    )
    assert identity is not None
    assert identity.preset_id == 1000
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}

    editor = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))
    initiator = SimpleNamespace(editor=editor) if nested_editor else editor
    rwkv_scheduler.collection_content_did_change(reviewer.mw, initiator)

    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}
    assert runtime_state._dynamic_desired_retention_generation == 1


def test_successive_editor_changes_keep_reconciled_resident_state() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)

    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


@pytest.mark.parametrize("current_mod", [2, 3], ids=["latest-save", "stale-markers"])
def test_queued_editor_changes_check_latest_save_mod(
    current_mod: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    collection_mod = [1]
    monkeypatch.setattr(
        cache_metadata, "_rwkv_collection_modified", lambda _reviewer: collection_mod[0]
    )
    routing_checks: list[tuple[int, ...]] = []

    def check_routing(_reviewer: object, card_ids: Sequence[int]) -> bool:
        if current_mod == 2:
            pytest.fail("queued editor save took the unmarked path")
        routing_checks.append(tuple(card_ids))
        return True

    monkeypatch.setattr(
        invalidation, "_changed_cards_keep_rwkv_preset_routing", check_routing
    )
    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    collection_mod[0] = 2
    rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(1,))
    collection_mod[0] = current_mod
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    if current_mod == 2:
        rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
    assert routing_checks == ([] if current_mod == 2 else [(1,)])
    for target in (reviewer, reviewer.mw):
        assert not getattr(
            target, rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR
        )
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


def test_editor_change_keeps_resident_state_during_preset_refresh() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "1000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    warmup_generation = rwkv_scheduler._reviewer_backend_warmup_generations.get(
        warmup_key, 0
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}
    editor_initiator = SimpleNamespace(nid=10, card=SimpleNamespace(id=1))

    backend_calls: list[tuple[int, ...]] = []

    def get_preset_ids(card_ids: Sequence[int]) -> list[SimpleNamespace]:
        backend_calls.append(tuple(card_ids))
        if len(backend_calls) == 1:
            rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)
        return [SimpleNamespace(card_id=1, preset_id="1000")]

    reviewer.mw.col._backend = SimpleNamespace(
        get_fsrs_preset_ids_for_cards=get_preset_ids
    )
    rwkv_scheduler.collection_content_did_change(reviewer.mw, editor_initiator)

    assert backend_calls == [(1,), (1,)]
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert (
        rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0)
        == warmup_generation
    )
    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {1: "1000"}


def test_reconciled_editor_markers_are_bounded_and_consumed_oldest_first() -> None:
    reviewer = _rwkv_reviewer()
    active_reviewer = SimpleNamespace(mw=reviewer.mw)
    reviewer.mw.reviewer = active_reviewer
    for card_id in range(1, 66):
        rwkv_scheduler._mark_collection_change_reconciled(reviewer, card_ids=(card_id,))

    for card_id in range(2, 66):
        change = rwkv_scheduler._take_reconciled_collection_change(reviewer)
        assert change is not None
        assert change.card_ids == (card_id,)
        attr = rwkv_scheduler._RWKV_RECONCILED_COLLECTION_CHANGE_PENDING_ATTR
        assert getattr(reviewer, attr) == getattr(reviewer.mw, attr)
        assert getattr(active_reviewer, attr) == getattr(reviewer.mw, attr)
    assert not getattr(reviewer, attr)


@pytest.mark.parametrize("batch", [False, True], ids=["per-card", "batch"])
def test_preset_refresh_replaces_cached_ids_and_removes_unresolved_cards(
    batch: bool,
) -> None:
    reviewer = _rwkv_reviewer()
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    cache = {1: "1000", 2: "1000", 3: "1000"}
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = cache
    reviewer.mw.col.fsrs_preset_for_card = lambda card_id: SimpleNamespace(
        id="2000" if card_id == 1 else None
    )
    if batch:
        reviewer.mw.col._backend = SimpleNamespace(
            get_fsrs_preset_ids_for_cards=lambda card_ids: [
                SimpleNamespace(card_id=1, preset_id="2000")
            ]
        )

    assert rwkv_scheduler._refresh_resolved_fsrs_preset_ids(reviewer, (1, 2)) == {
        1: "2000"
    }
    assert cache == {1: "2000", 3: "1000"}


def test_unscoped_reconciled_content_change_clears_entire_preset_cache() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    reviewer.mw.reviewer = reviewer
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {
        1: "1000",
        2: "1000",
    }

    rwkv_scheduler._mark_collection_change_reconciled(reviewer)
    rwkv_scheduler.collection_content_did_change(
        reviewer.mw, SimpleNamespace(nid=10, card=SimpleNamespace(id=1))
    )

    assert rwkv_scheduler._resolved_preset_id_cache[cache_key] == {}


def test_collection_content_change_invalidates_state_when_preset_changes() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(resolved_preset_id="2000")
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: {
        "rules": [{"search": "Front:foo", "preset_id": "2000"}]
    }

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            if "from cards" in sql:
                assert args == (10,)
                return [1]
            assert "from revlog" in sql
            assert args == ()
            return [1]

    reviewer.mw.col.db = DB()
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    cache_key = rwkv_scheduler._preset_id_cache_key(reviewer)
    rwkv_scheduler._resolved_preset_id_cache[cache_key] = {1: "1000"}

    rwkv_scheduler.collection_content_did_change(
        reviewer.mw,
        SimpleNamespace(nid=10, card=SimpleNamespace(id=1)),
    )

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert runtime_state._dynamic_desired_retention_generation == 1


def test_reviewer_answer_does_not_invalidate_rwkv_queue_caches() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=reviewer)

    assert runtime_state._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.calls == []


def test_grade_now_reconciles_filtered_answer_and_preserves_resident_state() -> None:
    previous_review_id = (41 * 86_400 + 100) * 1000
    grade_now_review_id = (42 * 86_400 + 100) * 1000
    previous_rows = [
        (previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500),
    ]
    grade_now_rows = [
        (grade_now_review_id, 1, 10, 100, 3, 0, 3, 10, 2500),
    ]

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select max(id) from revlog"
            assert args == ()
            return previous_review_id

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "r.cid in (1)" in sql
            if args:
                assert args == (previous_review_id,)
                assert "where r.id > ?" in sql
                return grade_now_rows
            assert "where r.ease between 1 and 4" in sql
            return previous_rows

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.decks.get_current_id = lambda: 100
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=0, deck_id=999)
    card.odid = 100
    card.current_deck_id = lambda: card.odid or card.did
    reviewer.mw.col.get_card = lambda card_id: card

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(
            last_review_id=previous_review_id,
            review_count=1,
        )
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])

    assert reconciliation is not None
    assert rwkv_scheduler.record_grade_now_answers(reconciliation) is True
    assert len(runtime.answered_inputs) == 1
    review_input = runtime.answered_inputs[0]
    assert review_input.identity.deck_id == 100
    assert review_input.card_type == int(RwkvReviewState.FILTERED)
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 86_400
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=collection_pb2.OpChanges(card=True, study_queues=True),
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert runtime_state._rwkv_study_queue_generation == 1
    assert not getattr(
        reviewer,
        rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR,
    )


def test_grade_now_falls_back_when_learning_replaces_retained_history() -> None:
    previous_review_id = (41 * 86_400 + 100) * 1000
    grade_now_review_id = (42 * 86_400 + 100) * 1000

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select max(id) from revlog"
            assert args == ()
            return previous_review_id

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            if args:
                return [(grade_now_review_id, 1, 10, 100, 3, 0, 0, -60, 2500)]
            return [(previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500)]

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_card = lambda card_id: _rwkv_card(
        card_id=card_id,
        note_id=10,
        duration_millis=0,
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(
            last_review_id=previous_review_id,
            review_count=1,
        )
    )

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])

    assert reconciliation is not None
    assert rwkv_scheduler.record_grade_now_answers(reconciliation) is False
    assert runtime.answered_inputs == []
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert not getattr(
        reviewer,
        rwkv_scheduler._RWKV_GRADE_NOW_RECONCILED_QUEUE_CHANGE_PENDING_ATTR,
        False,
    )


@pytest.mark.parametrize("changed_deck", [False, True])
def test_collection_mutation_reconciliation_checks_historical_routing(
    monkeypatch: pytest.MonkeyPatch,
    changed_deck: bool,
) -> None:
    current_deck = 100

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, current_deck)]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer._rwkv_resolved_preset_id = "preset"
    monkeypatch.setattr(
        presets,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
        [1],
    )
    assert reconciliation is not None
    if changed_deck:
        current_deck = 200

    reconciled = rwkv_scheduler.record_collection_mutation_reconciliation(
        reconciliation
    )

    assert reconciled is not changed_deck
    if changed_deck:
        assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    else:
        rwkv_scheduler.study_queues_did_change(
            reviewer.mw,
            initiator=None,
            changes=collection_pb2.OpChanges(card=True, study_queues=True),
        )
        assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


def test_collection_mutation_wrapper_preserves_metadata_only_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace(
        scalar=lambda sql: 123 if sql == "select mod from col" else None
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    monkeypatch.setattr("aqt.mw", reviewer.mw)

    changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: collection_pb2.OpChanges(config=True, study_queues=True),
    )
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=changes,
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert runtime_state._rwkv_study_queue_generation == 1


def test_new_card_mutation_does_not_wait_for_background_prediction() -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return []

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
    )
    assert reconciliation is not None

    result: Future[bool] = Future()
    completed = threading.Event()

    def reconcile() -> None:
        try:
            result.set_result(
                rwkv_scheduler.record_collection_mutation_reconciliation(reconciliation)
            )
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            completed.set()

    rwkv_scheduler._reviewer_backend_execution_lock.acquire()
    worker = threading.Thread(target=reconcile)
    try:
        worker.start()
        completed_while_prediction_busy = completed.wait(timeout=1)
    finally:
        rwkv_scheduler._reviewer_backend_execution_lock.release()
        worker.join(timeout=5)

    assert completed_while_prediction_busy
    assert not worker.is_alive()
    assert result.result(timeout=5) is True


@pytest.mark.parametrize("card_removed", [True, False])
def test_reconciled_card_removal_keeps_other_queue_scores(
    card_removed: bool,
) -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert args == ()
            if "select distinct r.cid" in sql:
                return []
            assert "select id from cards where id in (1)" in sql
            return [] if card_removed else [1]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            return 123

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
        target_retentions_by_card_id={1: 0.9, 2: 0.85},
    )
    reconciliation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
        reviewer,
        [1],
    )
    assert rwkv_scheduler.record_collection_mutation_reconciliation(reconciliation)

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=None,
        changes=collection_pb2.OpChanges(card=True, note=True, study_queues=True),
    )

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    if card_removed:
        assert rpc.active_scores == {2: pytest.approx(0.75)}
        assert rwkv_scheduler._rwkv_review_queue_target_map_for_deck(reviewer, 100) == {
            2: pytest.approx(0.85)
        }
        assert rwkv_scheduler.consume_reviewer_pruned_queue_scores(reviewer)
    else:
        assert rpc.active_scores == {}
        assert not rwkv_scheduler.consume_reviewer_pruned_queue_scores(reviewer)


def test_collection_mutation_wrapper_preserves_non_queue_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace(
        scalar=lambda sql: 123 if sql == "select mod from col" else None
    )
    reviewer.mw.col.get_config = lambda _key: None
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    refreshed_markers: list[object] = []
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: collection_pb2.OpChanges(config=True),
    )
    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert runtime_state._dynamic_desired_retention_generation == 1
    assert refreshed_markers == [resident_identity]


def test_collection_content_change_refreshes_preserved_cache_and_queue_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.get_config = lambda _key: None
    reviewer.mw.col.db = SimpleNamespace()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    refreshed_markers: list[object] = []
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    rwkv_scheduler.collection_content_did_change(reviewer.mw, initiator=object())

    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert refreshed_markers == [resident_identity]
    assert rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)


def test_reconciled_collection_mutation_survives_undo_and_redo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, 100)]

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            assert args == ()
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    counter = _UndoCounter(reviewer)
    counter.set(4)
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        presets,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )

    changes = collection_pb2.OpChanges(card=True, study_queues=True)
    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        lambda: changes,
        card_ids=[1],
    )
    assert rwkv_scheduler._rwkv_collection_mutation_undo_entries == []

    def mutate() -> collection_pb2.OpChanges:
        counter.set(5)
        return changes

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        mutate,
        card_ids=[1],
    )
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)

    assert record_collection_undo(_undo_result(counter=5, next_counter=6)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    assert record_collection_redo(_undo_result(counter=6, next_counter=7)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0


def test_removing_reviewed_card_keeps_resident_state_until_next_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card_exists = True

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert args == ()
            if "select distinct r.cid" in sql:
                return [1]
            assert "select id from cards where id in (1)" in sql
            return [1] if card_exists else []

        def all(self, sql: str, *args: object) -> list[tuple[int, int, int]]:
            assert "select id, nid" in sql
            assert args == ()
            return [(1, 10, 100)] if card_exists else []

        def scalar(self, sql: str, *args: object) -> int:
            assert sql == "select mod from col"
            return 123

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    counter = _UndoCounter(reviewer)
    counter.set(4)
    refreshed_markers: list[object] = []
    monkeypatch.setattr("aqt.mw", reviewer.mw)
    monkeypatch.setattr(
        presets,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity()
    )
    changes = collection_pb2.OpChanges(card=True, note=True, study_queues=True)

    def remove_card() -> collection_pb2.OpChanges:
        nonlocal card_exists
        card_exists = False
        counter.set(5)
        return changes

    rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        reviewer.mw.col,
        remove_card,
        card_ids=[1],
    )
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)

    # Still warm, but no longer vouched for as the canonical cache identity.
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] is None
    assert refreshed_markers == []

    card_exists = True
    assert record_collection_undo(_undo_result(counter=5, next_counter=6)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    card_exists = False
    assert record_collection_redo(_undo_result(counter=6, next_counter=7)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


@pytest.mark.parametrize(
    "deck_kind", ["reviewed", "new", "empty", "filtered", "reviewed-in-filtered"]
)
def test_deck_deletion_keeps_rwkv_state_through_undo_and_redo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deck_kind: str,
) -> None:
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt
    from aqt.operations.deck import remove_decks

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        parent = col.decks.add_normal_deck_with_name("Removed").id
        child = col.decks.add_normal_deck_with_name("Removed::Child").id

        def add_card(deck_id: int, *, reviewed: bool) -> int:
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = str(deck_id)
            col.add_note(note, DeckId(deck_id))
            card = note.cards()[0]
            if reviewed:
                card.start_timer()
                col.sched.answerCard(card, 4)
            return card.id

        kept_card = add_card(1, reviewed=True)
        selected_card = (
            add_card(child, reviewed=deck_kind != "new")
            if deck_kind != "empty"
            else None
        )
        selected_decks = [DeckId(parent), DeckId(child)]
        if deck_kind in ("filtered", "reviewed-in-filtered"):
            assert selected_card is not None
            filtered = col.decks.new_filtered("Temporary")
            deck = col.decks.get(filtered)
            deck["terms"] = [[f"cid:{selected_card}", 10, 0]]
            col.decks.update_dict(deck)
            assert col.sched.rebuild_filtered_deck(filtered).count == 1
            if deck_kind == "filtered":
                selected_decks = [filtered]

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
            progress=SimpleNamespace(
                single_shot=lambda _delay, callback: timers.append(callback)
            ),
        )
        reviewer = SimpleNamespace(mw=mw)
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr(
            models, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
        assert warmup_key is not None
        resident_identity = rwkv_scheduler._resident_state_identity(history)
        rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
        snapshot = backend.cache_snapshot()
        loses_history = deck_kind in ("reviewed", "reviewed-in-filtered")

        operation = remove_decks(
            parent=mw, deck_ids=selected_decks, deck_name="Removed"
        )
        result = operation._op(col)
        assert result.count == (
            1 if deck_kind in ("reviewed", "new", "reviewed-in-filtered") else 0
        )
        AnkiQt.on_operation_did_execute(mw, result.changes, None)

        def assert_resident_state_kept() -> None:
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert backend.cache_snapshot() == snapshot
            assert timers == []
            assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
                None if loses_history else resident_identity
            )

        assert_resident_state_kept()
        canonical = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        expected_cards = {kept_card}
        if deck_kind == "filtered":
            assert selected_card is not None
            expected_cards.add(selected_card)
            assert col.get_card(selected_card).did == child
        assert {
            review.identity.card_id for review in canonical.reviews
        } == expected_cards

        undone = col.undo()
        record_collection_undo(undone)
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert_resident_state_kept()
        assert col.decks.get(selected_decks[0], default=False) is not None
        if selected_card is not None:
            assert col.get_card(selected_card).id == selected_card

        redone = col.redo()
        record_collection_redo(redone)
        AnkiQt.on_operation_did_execute(mw, redone.changes, None)
        assert_resident_state_kept()

        restored_runtime = _CacheRuntime()
        restored_backend = RwkvStatefulReviewerBackend(restored_runtime)
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(restored_backend.cache_snapshot().card_states) == expected_cards
        if loses_history:
            assert {
                review.identity.card_id for review in restored_runtime.answered_inputs
            } == expected_cards
        else:
            assert restored_runtime.reviewed == []
            assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    finally:
        col.close()
