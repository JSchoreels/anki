# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki import collection_pb2
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, presets, runtime_state
from aqt.rwkv_scheduler import (
    RwkvReviewIdentity,
    RwkvReviewState,
    RwkvStatefulReviewerBackend,
    record_collection_redo,
    record_collection_undo,
    record_reviewer_answer,
    rwkv_review_identity,
    rwkv_review_input,
    set_reviewer_backend,
)

from .reviewers import (
    _expected_preset_hash,
    _rwkv_card,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
    _write_legacy_rwkv_preservation_marker,
)
from .runtimes import _CacheRuntime, _SharedReviewRuntime, _undo_result, _UndoCounter


@pytest.mark.parametrize(
    "boundary", ["absent", "prepared", "stale", "invalidated", "backend-replaced"]
)
def test_live_learning_restart_recovers_unless_its_boundary_was_prepared(
    boundary: str,
) -> None:
    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert "r.cid in (1)" in sql
            assert args == ()
            return [
                (1_000, 1, 10, 100, 3, 100, 1, 4, 2500),
                (2_000, 1, 10, 100, 3, 100, 0, 1, 2500),
            ]

    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: {}
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    if boundary != "absent":
        rwkv_scheduler._reviewer_backend_prepared_learning_restarts[key] = {
            1: 500 if boundary == "stale" else 1_000
        }
    if boundary == "invalidated":
        rwkv_scheduler._invalidate_reviewer_backend_state(
            reviewer, reason="history changed after preparation"
        )
    elif boundary == "backend-replaced":
        set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        card_type=int(RwkvReviewState.LEARN_START),
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(
            1,
            3,
            int(RwkvReviewState.LEARN_START),
            int(RwkvReviewState.LEARN_START),
            2_000,
            review_input,
        ),
    )

    assert rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
        reviewer,
        _rwkv_card(card_id=1, note_id=10, duration_millis=0),
        3,
    ) == (
        None
        if boundary == "prepared"
        else "review answer replaced retained learning history"
    )


def test_reset_card_learning_restart_ignores_legacy_preservation_markers(
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.new.SetInParent()
    _write_legacy_rwkv_preservation_marker(tmp_path, {1: 1_000})
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=0)
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=3,
    )

    assert review_input.card_type == int(RwkvReviewState.LEARN_START)
    assert review_input.current_normal_state_kind == "new"


def test_reset_card_answer_does_not_request_canonical_recovery(
    tmp_path: Path,
) -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))
    reviewer.mw.col.db = SimpleNamespace(
        first=lambda *_args: None, all=lambda *_args: []
    )
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.new.SetInParent()
    _write_legacy_rwkv_preservation_marker(tmp_path, {1: 1_000})
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.type = 0
    card.queue = 0

    rwkv_scheduler.set_answer_rwkv_metadata(
        SimpleNamespace(answered_at_millis=2_000, milliseconds_taken=100),
        reviewer,
        card,
        3,
    )

    pending = getattr(reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR)
    assert pending.review_input.card_type == int(RwkvReviewState.LEARN_START)
    assert (
        rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
            reviewer,
            card,
            3,
        )
        is None
    )


def test_live_answer_rechecks_dynamic_preset_routing() -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.get_config = lambda _key: {"rules": [{}]}
    reviewer.mw.col.get_card = lambda _card_id: _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=0,
    )
    reviewer.mw.col.fsrs_preset_for_card = lambda _card_id: SimpleNamespace(
        id="new-preset"
    )
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=_expected_preset_hash("old-preset"),
        ),
        is_query=False,
        ease=3,
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(
            1,
            3,
            int(RwkvReviewState.REVIEW),
            int(RwkvReviewState.REVIEW),
            2_000,
            review_input,
        ),
    )

    assert (
        rwkv_scheduler._rwkv_live_answer_canonical_recovery_reason(
            reviewer,
            _rwkv_card(card_id=1, note_id=10, duration_millis=0),
            3,
        )
        == "review answer changed RWKV identity routing"
    )


@pytest.mark.parametrize("use_pending_answer", [False, True])
def test_record_reviewer_answer_uses_replay_preset_when_live_routing_differs(
    use_pending_answer: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_dynamic_preset_replay=True,
        resolved_preset_id="young",
    )
    counter = _UndoCounter(reviewer)
    warmup_key = (id(backend), id(reviewer.mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    card.reps = 100
    reviewer.mw.col.get_card = lambda _card_id: card
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [
            {
                "preset_id": "mature",
                "search": "tag:eligible",
                "min_interval_days": 21,
                "min_reps": 2,
                "max_reps": 3,
            }
        ]
    }

    def find_cards(search: str, *, order: bool) -> list[int]:
        assert search == "(tag:eligible) cid:1"
        assert order is False
        return [1]

    rows = [
        (1_000, 1, 0, 0, 3, 0, 1, 99, 2500),
        (2_000, 1, 0, 0, 0, 0, 4, 0, 0),  # Forget without resetting reps.
        (3_000, 1, 0, 0, 3, 0, 0, 1, 0),
        (4_000, 1, 0, 0, 3, 0, 1, 30, 2500),
    ]

    class DB:
        def first(self, sql: str, *args: object) -> tuple[int, int] | None:
            if "select type, factor" in sql:
                assert args == (1,)
                return (rows[-1][6], rows[-1][8])
            return None

        def all(self, sql: str, *args: object) -> list[tuple[int, ...]]:
            assert args == ()
            assert "and r.cid in (1)" in sql
            assert "where cid in (1) and type = 4 and ease = 0 and factor = 0" in sql
            assert rwkv_scheduler._rwkv_historical_answer_sql_condition("r") in sql
            reset_id = max(
                row[0] for row in rows if (row[6], row[4], row[8]) == (4, 0, 0)
            )
            return [row for row in rows if row[0] > reset_id and row[4] > 0]

    reviewer.mw.col.find_cards = find_cards
    reviewer.mw.col.db = DB()
    monkeypatch.setattr(
        cache_metadata, "_rwkv_calibration_epoch_current", lambda _reviewer: True
    )
    replay_preset = _expected_preset_hash("mature")
    expected_backend = RwkvStatefulReviewerBackend(_SharedReviewRuntime())
    after_first = None
    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        for index, review_id in enumerate((5_000, 6_000), start=1):
            card.reps += 1
            live_input = rwkv_scheduler._rwkv_answer_input(reviewer, card, 3)
            assert live_input is not None
            assert live_input.identity.preset_id == _expected_preset_hash("young")
            if use_pending_answer:
                setattr(
                    reviewer,
                    rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
                    rwkv_scheduler._RwkvPendingAnswerState(
                        1,
                        3,
                        int(RwkvReviewState.REVIEW),
                        int(RwkvReviewState.REVIEW),
                        review_id,
                        live_input,
                    ),
                )
            rows.append((review_id, 1, 0, 0, 3, 0, 1, 30, 2500))
            counter.set(index)
            generation = backend.state_generation()

            record_reviewer_answer(reviewer, card, ease=3)

            assert backend.state_generation() == generation + 1
            assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states
            assert not hasattr(
                reviewer, rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR
            )
            assert not hasattr(
                reviewer, rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR
            )
            replay_input = replace(
                live_input,
                identity=replace(live_input.identity, preset_id=replay_preset),
            )
            assert runtime.answered_inputs[-1] == replay_input
            assert runtime.query_inputs[-1].identity == replay_input.identity
            expected_backend.review_input_answered(replay_input)
            state = backend._snapshot(replay_input.identity, replay_input)
            assert state == expected_backend._snapshot(
                replay_input.identity, replay_input
            )
            assert state.preset_state == ("preset", replay_preset, index)
            if index == 1:
                after_first = state

    assert runtime.reviewed == [(1, 3), (1, 3)]
    assert runtime.query_preset_states == [None, ("preset", replay_preset, 1)]
    assert "RWKV resident state invalidated" not in caplog.text
    assert backend.answer_undone(2, 3) == 1
    assert backend._snapshot(replay_input.identity, replay_input) == after_first
    assert backend.answer_redone(3, 4) == 1
    assert backend._snapshot(replay_input.identity, replay_input) == state


def test_record_reviewer_answer_recovers_when_replay_preset_inputs_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=True)
    warmup_key = (id(backend), id(reviewer.mw.col))
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = None
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=100)
    reviewer.mw.col.get_card = lambda _card_id: card
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [{"preset_id": "mature", "max_reps": 3}]
    }

    def all_rows(sql: str, *args: object) -> list[tuple[int, ...]]:
        raise sqlite3.OperationalError("replay inputs unavailable")

    reviewer.mw.col.db = SimpleNamespace(first=lambda *_args: (1, 2500), all=all_rows)
    generation = backend.state_generation()

    with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
        record_reviewer_answer(reviewer, card, ease=3)

    assert "reason=review answer preset routing cannot be verified" in caplog.text
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert backend.state_generation() == generation
    assert runtime.reviewed == []
    assert not hasattr(reviewer, rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR)


@pytest.mark.parametrize("matches_search", [False, True])
def test_live_answer_replay_preset_uses_live_preset_when_no_rule_matches(
    matches_search: bool,
) -> None:
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=True)
    reviewer.mw.col.get_config = lambda _key: {
        "simulator_rules": [
            {"preset_id": "mature", "search": "tag:eligible", "max_reps": 0}
        ]
    }

    def find_cards(search: str, *, order: bool) -> list[int]:
        assert search == "(tag:eligible) cid:1"
        assert order is False
        return [1] if matches_search else []

    def all_rows(sql: str, *args: object) -> list[tuple[int, ...]]:
        assert matches_search, "a rule excluding this card needs no replay inputs"
        return [
            (1_000, 1, 0, 0, 3, 0, 1, 30, 2500),
            (2_000, 1, 0, 0, 3, 0, 1, 40, 2500),
        ]

    reviewer.mw.col.find_cards = find_cards
    reviewer.mw.col.db = SimpleNamespace(all=all_rows)

    assert rwkv_scheduler._rwkv_live_answer_replay_preset_id(reviewer, 1) is None


@pytest.mark.parametrize("use_pending_answer", [False, True])
@pytest.mark.parametrize(
    ("card_id", "ease", "expected_preset"),
    [(1, None, "young"), (1, 3, "mature"), (1, 4, "young"), (2, 3, "young")],
)
def test_rwkv_review_input_overrides_preset_only_for_matching_answer(
    use_pending_answer: bool,
    card_id: int,
    ease: int | None,
    expected_preset: str,
) -> None:
    reviewer = _rwkv_reviewer(resolved_preset_id="young")
    card = _rwkv_card(card_id=card_id, note_id=10, duration_millis=100)
    identity = rwkv_review_identity(reviewer, card)
    assert identity is not None
    pending_input = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        identity=replace(identity, card_id=1),
        is_query=False,
        ease=3,
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PENDING_ANSWER_STATE_ATTR,
        rwkv_scheduler._RwkvPendingAnswerState(1, 3, 2, 2, 5_000, pending_input),
    )
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_ANSWER_PRESET_OVERRIDE_ATTR,
        rwkv_scheduler._RwkvAnswerPresetOverride(1, 3, _expected_preset_hash("mature")),
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=identity,
        ease=ease,
        _use_pending_answer=use_pending_answer,
    )

    assert review_input.identity.preset_id == _expected_preset_hash(expected_preset)
    assert pending_input.identity.preset_id == _expected_preset_hash("young")


def test_grade_now_batch_can_be_undone_and_redone_incrementally() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    reviewer = _rwkv_reviewer()
    counter = _UndoCounter(reviewer)
    counter.set(7)
    inputs = [
        replace(
            _rwkv_review_input(card_id=1, note_id=10),
            is_query=False,
            ease=3,
        ),
        replace(
            _rwkv_review_input(card_id=2, note_id=20),
            is_query=False,
            ease=4,
        ),
    ]
    query_card = _rwkv_card(card_id=3, note_id=30, duration_millis=0)

    before = backend.predict_review(reviewer=reviewer, card=query_card)
    backend.review_inputs_answered(reviewer, inputs)
    after = backend.predict_review(reviewer=reviewer, card=query_card)
    undone = backend.answer_undone(7, 8)
    after_undo = backend.predict_review(reviewer=reviewer, card=query_card)
    redone = backend.answer_redone(8, 9)
    after_redo = backend.predict_review(reviewer=reviewer, card=query_card)

    assert before is not None
    assert after is not None
    assert after_undo is not None
    assert after_redo is not None
    assert after.retrievability == pytest.approx(0.65)
    assert undone == [1, 2]
    assert after_undo.retrievability == before.retrievability
    assert redone == [1, 2]
    assert after_redo.retrievability == after.retrievability


def test_grade_now_excluded_batch_preserves_undo_and_redo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_review_id = 1_000
    excluded_review_id = 2_000
    previous_row = (previous_review_id, 1, 10, 100, 3, 500, 1, 4, 2500)
    excluded_row = (excluded_review_id, 1, 10, 100, 3, 0, 3, 4, 0)

    class DB:
        def scalar(self, sql: str, *args: object) -> int:
            assert args == ()
            if sql == "select max(id) from revlog":
                return previous_review_id
            assert sql == "select mod from col"
            return 123

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            if "select id, nid" in sql:
                assert args == ()
                return [(1, 10, 100)]
            if "r.id > ?" in sql:
                assert args == (previous_review_id,)
                return [excluded_row]
            assert "from revlog r" in sql
            assert args == ()
            return [previous_row]

        def list(self, sql: str, *args: object) -> list[int]:
            assert "select distinct r.cid" in sql
            assert args == ()
            return [1]

    reviewer = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = DB()
    reviewer.mw.col.get_config = lambda _key: None
    reviewer.mw.col.get_card = lambda _card_id: _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=0,
        deck_id=100,
    )
    counter = _UndoCounter(reviewer)
    counter.set(6)
    monkeypatch.setattr(
        presets,
        "_resolved_fsrs_preset_ids",
        lambda _reviewer, card_ids: {card_id: "preset" for card_id in card_ids},
    )
    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = (
        _rwkv_resident_identity(last_review_id=previous_review_id, review_count=1)
    )

    reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, [1])
    assert reconciliation is not None
    counter.set(7)
    assert rwkv_scheduler.record_grade_now_answers(reconciliation)
    assert runtime.answered_inputs == []

    changes = collection_pb2.OpChanges(card=True, study_queues=True)
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert record_collection_undo(_undo_result(counter=7, next_counter=8)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states

    assert record_collection_redo(_undo_result(counter=8, next_counter=9)) == []
    rwkv_scheduler.study_queues_did_change(reviewer.mw, None, changes)
    assert warmup_key in rwkv_scheduler._reviewer_backend_warmup_states


def test_reviewer_undo_skips_its_queue_invalidation_once() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [1])
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert runtime_state._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.calls == []

    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert runtime_state._rwkv_study_queue_generation == 1
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rpc.calls[-1]["scores"] == []


def test_reviewer_redo_skips_generic_invalidation_and_updates_session() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.reviewer = reviewer
    reviewer.mw.col.db = SimpleNamespace()
    reviewer._answeredIds = [1]
    setattr(reviewer, rwkv_scheduler._RWKV_REVIEW_UNDO_CARD_IDS_ATTR, [3, 2])
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] = (
        0,
        resident_identity,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}

    rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [2])
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=None)

    assert reviewer._answeredIds == [1, 2]
    assert rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 3
    assert not rwkv_scheduler.reviewer_has_undo_card_ids(reviewer)
    assert runtime_state._rwkv_study_queue_generation == 0
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {100: {1: 0.25}}
    assert rpc.card_info_calls[-1] == {"card_id": 2, "retrievability": None}
