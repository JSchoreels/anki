# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import scheduler_pb2
from anki.consts import CARD_TYPE_REV, QUEUE_TYPE_REV
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    constants,
    input_batches,
    queue_publish,
    queue_scores,
    runtime_state,
    warmup,
)
from aqt.rwkv_scheduler import (
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvStatefulReviewerBackend,
    prepare_reviewer_queue_order,
    set_reviewer_backend,
)

from .reviewers import (
    _rwkv_async_test_work,
    _rwkv_queue_reviewer,
    _rwkv_resident_identity,
    _rwkv_review_input,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _SharedReviewRuntime


def test_async_reviewer_queue_result_rejects_changed_queue_context() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    context = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    assert context is not None
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=context,
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={},
            loaded_rows=0,
            parsed_cards=0,
            cards_with_state=0,
            disabled_config_cards=0,
            eligible_cards=0,
            deck_configs=0,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )

    reviewer.mw.col.sched._timing_today = lambda: SimpleNamespace(
        now=43 * 86_400 + 100,
        days_elapsed=43,
        next_day_at=44 * 86_400,
    )

    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        reviewer,
        result,
    )
    assert rpc.calls == []


def test_answered_card_queue_score_patch_can_remove_score() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )

    assert rwkv_scheduler._patch_answered_card_rwkv_review_queue_score(
        reviewer,
        100,
        1,
        None,
        target_retention=None,
    )

    assert not rpc.patch_calls[0].HasField("score")
    assert rpc.active_scores == {2: pytest.approx(0.75)}
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
        reviewer,
        100,
    ) == {2: pytest.approx(0.75)}


def test_invalidate_reviewer_queue_for_card_answer_preserves_queue_scores() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )
    rpc.calls.clear()

    rwkv_scheduler.invalidate_reviewer_queue_for_card_answer(
        reviewer,
        reviewer.cards[1],
    )

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.25)), (2, pytest.approx(0.75))]


def test_invalidate_reviewer_queue_for_child_card_preserves_current_deck_scores() -> (
    None
):
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.cards[1].did = 101

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )
    rpc.calls.clear()

    rwkv_scheduler.invalidate_reviewer_queue_for_card_answer(
        reviewer,
        reviewer.cards[1],
    )

    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    scores = rpc.calls[0]["scores"]
    assert isinstance(scores, list)
    assert [
        (getattr(score, "card_id"), getattr(score, "retrievability"))
        for score in scores
    ] == [(1, pytest.approx(0.25)), (2, pytest.approx(0.75))]


def test_update_reviewer_queue_intervening_reviews_patches_session_cards_only() -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        card_count=4,
        rwkv_min_intervening_reviews=1,
    )
    reviewer._answeredIds = [1, 3, 1, 2]

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (4, 0.50)],
    )
    rpc.calls.clear()

    rwkv_scheduler.update_reviewer_queue_intervening_reviews(
        reviewer,
        reviewer.cards[2],
    )

    assert rpc.calls == []
    assert len(rpc.intervening_calls) == 1
    request = rpc.intervening_calls[0]
    assert request.deck_id == 100
    assert [(item.card_id, item.intervening_reviews) for item in request.items] == [
        (1, 1),
        (2, 0),
    ]


def test_prepare_reviewer_queue_order_reuses_resolved_preset_ids() -> None:
    class Backend:
        def __init__(self) -> None:
            self.predicted_card_ids: list[int] = []

        def predict_review(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.predicted_card_ids.append(card.id)
            return RwkvReviewPrediction(retrievability=0.80)

        def review_answered(self, *, reviewer: object, card: object, ease: int) -> None:
            raise AssertionError("unexpected answer update")

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    previous_backend = set_reviewer_backend(backend)
    try:
        prepare_reviewer_queue_order(reviewer)
        prepare_reviewer_queue_order(reviewer)
    finally:
        set_reviewer_backend(previous_backend)

    assert backend.predicted_card_ids == [1, 2, 1, 2]
    assert rpc.preset_id_calls == [[1, 2]]


def test_set_rwkv_review_queue_scores_prefers_raw_backend() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

        def set_rwkv_review_queue_scores(
            self,
            *,
            deck_id: int,
            scores: list[object],
        ) -> None:
            raise AssertionError("raw queue score setter should be used")

    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
    )

    assert len(rpc.raw_calls) == 1
    request = rpc.raw_calls[0]
    assert request.deck_id == 100
    assert [(score.card_id, score.retrievability) for score in request.scores] == [
        (1, pytest.approx(0.25)),
        (2, pytest.approx(0.75)),
    ]


def test_set_rwkv_review_queue_scores_includes_session_intervening_reviews() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    rpc = Rpc()
    reviewer = SimpleNamespace(
        _answeredIds=[1, 3, 1, 2],
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                decks=SimpleNamespace(
                    config_dict_for_deck_id=lambda deck_id: {
                        "rwkvReviewMinInterveningReviews": 2,
                    }
                ),
            )
        ),
    )

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (3, 0.60), (4, 0.50)],
    )

    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[1].intervening_reviews == 1
    assert scores_by_card_id[2].intervening_reviews == 0
    assert not scores_by_card_id[3].HasField("intervening_reviews")
    assert not scores_by_card_id[4].HasField("intervening_reviews")


def test_set_rwkv_review_queue_scores_includes_revlog_intervening_reviews_for_deck_tree() -> (
    None
):
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    class DB:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[object, ...]]] = []

        def all(self, sql: str, *args: object) -> list[tuple[int]]:
            self.calls.append((sql, args))
            assert "from revlog r" in sql
            assert "join cards c on c.id = r.cid" in sql
            assert (
                "(case when c.odid != 0 then c.odid else c.did end) in (100,101)"
            ) in sql
            assert args == (3,)
            return [(2,), (1,), (2,)]

    class Decks:
        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            assert deck_id == 100
            return [100, 101]

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {"rwkvReviewMinInterveningReviews": 3}

    rpc = Rpc()
    db = DB()
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=rpc,
                db=db,
                decks=Decks(),
            )
        )
    )

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75), (3, 0.50)],
    )

    assert len(db.calls) == 1
    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[2].intervening_reviews == 0
    assert scores_by_card_id[1].intervening_reviews == 1
    assert not scores_by_card_id[3].HasField("intervening_reviews")


def test_default_repeat_minimum_blocks_a_small_deck_only_until_the_next_day(
    tmp_path: Path,
) -> None:
    from anki.collection import Collection

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        # A saved preset reaches the reviewer through the legacy dictionary.
        config = col.decks.config_dict_for_deck_id(DeckId(1))
        config["rwkvReviewInstantOrderEnabled"] = True
        col.decks.update_config(config)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        day_start = col.sched._timing_today().next_day_at - 86_400

        card_ids = []
        for _ in range(3):
            notetype = col.models.by_name("Basic")
            assert notetype is not None
            note = col.new_note(notetype)
            note["Front"] = "question"
            col.add_note(note, DeckId(1))
            card_ids.append(note.cards()[0].id)

        def offered(answered_from: int) -> tuple[int, int]:
            col.db.execute("delete from revlog")
            for index, card_id in enumerate(card_ids):
                card = col.get_card(card_id)
                card.type = CARD_TYPE_REV
                card.queue = QUEUE_TYPE_REV
                card.ivl = card.due = 30
                card.last_review_time = answered_from + index
                col.update_card(card)
                col.db.execute(
                    "insert into revlog values (?, ?, 0, 4, 30, 0, 2500, 1000, 0)",
                    (answered_from + index) * 1000,
                    card_id,
                )
            scores = [(card_id, 0.4) for card_id in card_ids]
            assert queue_publish._set_rwkv_review_queue_scores(reviewer, 1, scores)
            assert queue_publish._set_rwkv_deck_count_scores(reviewer, 1, scores)
            queued = col._backend.get_queued_cards(
                fetch_limit=10,
                intraday_learning_only=False,
                skip_scheduling_states=True,
            )
            tree = col.sched.deck_due_tree(DeckId(1))
            assert tree is not None
            return len(queued.cards), tree.review_count

        # Answers 10 seconds before the rollover still count as the day before.
        assert offered(day_start - 10) == (3, 3)
        assert offered(day_start) == (0, 0)
    finally:
        col.close()


def test_set_rwkv_review_queue_scores_includes_target_retention() -> None:
    class Rpc:
        def __init__(self) -> None:
            self.raw_calls: list[scheduler_pb2.RwkvReviewQueueScoresRequest] = []

        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            request = scheduler_pb2.RwkvReviewQueueScoresRequest()
            request.ParseFromString(message)
            self.raw_calls.append(request)
            return b""

    rpc = Rpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25), (2, 0.75)],
        target_retentions_by_card_id={1: 0.50, 2: 1.25, 3: 0.40},
    )

    request = rpc.raw_calls[0]
    scores_by_card_id = {score.card_id: score for score in request.scores}
    assert scores_by_card_id[1].target_retention == pytest.approx(0.50)
    assert not scores_by_card_id[2].HasField("target_retention")
    target_map = rwkv_scheduler._rwkv_review_queue_target_map_for_deck(
        reviewer,
        100,
    )
    assert target_map is not None
    assert set(target_map) == {1}
    assert target_map[1] == pytest.approx(0.50)


def test_set_rwkv_review_queue_scores_replaces_cached_deck_scores() -> None:
    class Rpc:
        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            return b""

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=Rpc())))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        200,
        [(2, 0.75)],
    )

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 100) is None
    deck_scores = rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 200)
    assert deck_scores is not None
    assert deck_scores[2] == pytest.approx(0.75)
    fresh_scores = rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer)
    assert fresh_scores[2] == pytest.approx(0.75)
    assert list(fresh_scores) == [2]


def test_clear_rwkv_review_queue_scores_clears_cached_deck_scores() -> None:
    class Rpc:
        def set_rwkv_review_queue_scores_raw(self, message: bytes) -> bytes:
            return b""

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=Rpc())))

    rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    rwkv_scheduler._clear_rwkv_review_queue_scores(reviewer, deck_id=200)

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 100) is None
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}


def test_resident_invalidation_clears_scores_without_runtime_generation_change() -> (
    None
):
    class Backend:
        def state_generation(self) -> int:
            return 0

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    assert rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {
        1: pytest.approx(0.25)
    }

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer,
        reason="test resident loss",
    )

    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}
    assert rpc.calls[-1] == {"deck_id": 0, "scores": []}


def test_unknown_resident_identity_keeps_patch_map_but_marks_it_stale() -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

    backend = Backend()
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_reviewer(rpc=rpc)
    reviewer.mw.col.db = object()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = None
    assert rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
    )

    rwkv_scheduler._mark_reviewer_backend_identity_unknown(
        reviewer,
        reason="test answer",
    )

    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(
        reviewer,
        100,
    ) == {1: pytest.approx(0.25)}
    assert rwkv_scheduler._fresh_rwkv_review_queue_score_map(reviewer) == {}
    assert len(rpc.calls) == 1


def test_queue_score_install_aborts_if_collection_swaps_during_request_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rpc_a = _RwkvQueueScoreRpc()
    rpc_b = _RwkvQueueScoreRpc()
    col_a = SimpleNamespace(_backend=rpc_a)
    col_b = SimpleNamespace(_backend=rpc_b)
    mw = SimpleNamespace(col=col_a)
    reviewer = SimpleNamespace(mw=mw)
    original = rwkv_scheduler._rwkv_score_request

    def swap_collection(
        scoped_reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float] | None = None,
    ) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
        assert rwkv_scheduler._collection(scoped_reviewer) is col_a
        mw.col = col_b
        return original(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )

    monkeypatch.setattr(queue_publish, "_rwkv_score_request", swap_collection)

    installed = rwkv_scheduler._set_rwkv_review_queue_scores(
        reviewer,
        100,
        [(1, 0.25)],
        collection_backend=rpc_a,
        collection=col_a,
        collection_owner=mw,
    )

    assert not installed
    assert rpc_a.calls == []
    assert rpc_b.calls == []
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}


def test_deck_count_install_aborts_if_collection_swaps_during_request_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc:
        def __init__(self) -> None:
            self.calls: list[object] = []

        def set_rwkv_deck_count_scores(
            self,
            *,
            deck_id: int,
            scores: list[object],
        ) -> None:
            self.calls.append((deck_id, scores))

    rpc_a = Rpc()
    rpc_b = Rpc()
    col_a = SimpleNamespace(_backend=rpc_a)
    col_b = SimpleNamespace(_backend=rpc_b)
    mw = SimpleNamespace(col=col_a)
    reviewer = SimpleNamespace(mw=mw)
    original = rwkv_scheduler._rwkv_score_request

    def swap_collection(
        scoped_reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float] | None = None,
    ) -> scheduler_pb2.RwkvReviewQueueScoresRequest:
        assert rwkv_scheduler._collection(scoped_reviewer) is col_a
        mw.col = col_b
        return original(
            scoped_reviewer,
            deck_id,
            scores,
            target_retentions_by_card_id=target_retentions_by_card_id,
        )

    monkeypatch.setattr(queue_publish, "_rwkv_score_request", swap_collection)

    installed = rwkv_scheduler._set_rwkv_deck_count_scores(
        reviewer,
        100,
        [(1, 0.25)],
        collection_backend=rpc_a,
        collection=col_a,
        collection_owner=mw,
    )

    assert not installed
    assert rpc_a.calls == []
    assert rpc_b.calls == []


def test_install_async_reviewer_queue_order_discards_stale_generation() -> None:
    class Backend:
        def state_generation(self) -> int:
            return 1

    rpc = _RwkvQueueScoreRpc()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(_backend=rpc)))
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={},
            loaded_rows=0,
            parsed_cards=0,
            cards_with_state=0,
            disabled_config_cards=0,
            eligible_cards=0,
            deck_configs=0,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    previous_backend = set_reviewer_backend(Backend())
    try:
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert installed is False
    assert rpc.calls == []


def _stale_queue_order_install_fixture() -> tuple[
    SimpleNamespace, rwkv_scheduler.RwkvReviewQueueOrderAsyncResult
]:
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=_RwkvQueueScoreRpc()))
    )
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={},
            loaded_rows=0,
            parsed_cards=0,
            cards_with_state=0,
            disabled_config_cards=0,
            eligible_cards=0,
            deck_configs=0,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        ),
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    return reviewer, result


def _install_with_execution_lock_held(
    monkeypatch: pytest.MonkeyPatch,
    hold_seconds: float,
) -> tuple[bool, bool, list[bool]]:
    """Run a background install while another thread holds the backend lock.

    Returns the install result, whether the other thread still held the lock
    when the install returned, and the currency-check calls reached.
    """

    class Backend:
        def state_generation(self) -> int:
            return 1

    reached: list[bool] = []
    original = rwkv_scheduler._reviewer_backend_prediction_access_is_current

    def recording_is_current(*args: Any, **kwargs: Any) -> bool:
        reached.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        backend_access,
        "_reviewer_backend_prediction_access_is_current",
        recording_is_current,
    )
    reviewer, result = _stale_queue_order_install_fixture()
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            release_lock.wait(timeout=hold_seconds)

    thread = threading.Thread(target=hold_execution_lock)
    previous_backend = set_reviewer_backend(Backend())
    try:
        thread.start()
        assert lock_acquired.wait(timeout=5)
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
            wait_for_backend=False,
        )
        still_held = thread.is_alive()
    finally:
        release_lock.set()
        thread.join(timeout=5)
        set_reviewer_backend(previous_backend)
    assert not thread.is_alive()
    return installed, still_held, reached


def test_background_install_waits_for_briefly_busy_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed, _, reached = _install_with_execution_lock_held(monkeypatch, 0.05)

    # The stale generation still rejects the result, but only after the lock
    # was acquired once the other thread released it.
    assert installed is False
    assert reached == [True]


def test_background_install_gives_up_after_wait_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, "_RWKV_REVIEW_QUEUE_INSTALL_WAIT_SECONDS", 0.01)

    installed, still_held, reached = _install_with_execution_lock_held(monkeypatch, 0.1)

    assert installed is False
    assert still_held is True
    assert reached == []


def test_expired_candidate_refresh_keeps_scores_without_reloading_the_deck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        batch_size=64,
        card_count=65,
        rwkv_candidate_refresh_enabled=True,
        precompute_next_card=True,
    )
    backend = SimpleNamespace(
        state_generation=lambda: 0,
        cached_review_input_predictions=lambda _: pytest.fail("busy backend used"),
    )
    set_reviewer_backend(cast(Any, backend))
    scores = [(cid, 0.7) for cid in range(1, 66)]
    assert rwkv_scheduler._set_rwkv_review_queue_scores(reviewer, 100, scores)
    rpc.calls.clear()
    budget = rwkv_scheduler.reviewer_queue_order_wait_budget()
    monkeypatch.setattr(budget, "acquire_execution_lock", lambda: False)
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: pytest.fail("contention triggered a full deck reload"),
    )

    assert (
        rwkv_scheduler.prepare_reviewer_queue_order_async_work(
            reviewer, wait_budget=budget
        )
        is None
    )
    assert rpc.calls == []
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(reviewer, 100) == dict(
        scores
    )


def test_async_scoring_skips_runtime_while_backend_execution_is_busy() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = _rwkv_async_test_work(backend)
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    thread = threading.Thread(target=hold_execution_lock)
    thread.start()
    try:
        assert lock_acquired.wait(timeout=5)
        result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
    finally:
        release_lock.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert result.state_generation == -1
    assert result.scores == ()
    assert backend.runtime_calls == []


@pytest.mark.parametrize("required", [True, False])
def test_async_scoring_waits_for_brief_card_info_access(required: bool) -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = _rwkv_async_test_work(backend)
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    scoring_started = threading.Event()
    result: Future[rwkv_scheduler.RwkvReviewQueueOrderAsyncResult] = Future()

    def hold_execution_lock() -> None:
        with rwkv_scheduler._reviewer_backend_execution_lock:
            lock_acquired.set()
            assert release_lock.wait(timeout=5)

    def score() -> None:
        scoring_started.set()
        try:
            result.set_result(
                rwkv_scheduler.score_reviewer_queue_order_async_work(
                    work,
                    wait_for_backend=required,
                    wait_budget=(
                        None
                        if required
                        else rwkv_scheduler.reviewer_queue_order_wait_budget()
                    ),
                )
            )
        except BaseException as exc:
            result.set_exception(exc)

    lock_thread = threading.Thread(target=hold_execution_lock)
    lock_thread.start()
    assert lock_acquired.wait(timeout=5)
    score_thread = threading.Thread(target=score)
    score_thread.start()
    try:
        assert scoring_started.wait(timeout=5)
        assert not result.done()
    finally:
        release_lock.set()
    lock_thread.join(timeout=5)
    score_thread.join(timeout=5)

    assert not lock_thread.is_alive()
    assert not score_thread.is_alive()
    assert result.result(timeout=5).scores == ((1, pytest.approx(0.5)),)
    assert len(backend.runtime_calls) == 1


def test_async_scoring_discards_answer_epoch_invalidated_during_runtime() -> None:
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()

    class Backend:
        def __init__(self) -> None:
            self.runtime_calls = 0

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            assert review_inputs
            self.runtime_calls += 1
            rwkv_scheduler._invalidate_reviewer_backend_state(
                reviewer,
                reason="test answer",
            )
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    resident_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert resident_key is not None
    rwkv_scheduler._reviewer_backend_warmup_states[resident_key] = (
        _rwkv_resident_identity()
    )
    work = replace(
        _rwkv_async_test_work(backend),
        resident_state_key=resident_key,
        resident_state_generation=0,
    )

    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert backend.runtime_calls == 1
    assert result.state_generation == -1
    assert result.scores == ()
    assert resident_key not in rwkv_scheduler._reviewer_backend_warmup_states


def test_async_work_does_not_cross_backend_replacement_at_same_generation() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls: list[list[RwkvReviewInput]] = []
            self.cache_calls: list[object] = []

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            self.runtime_calls.append(review_inputs)
            return [RwkvReviewPrediction(retrievability=0.5)]

        def cache_review_input_predictions(self, entries: object) -> None:
            self.cache_calls.append(entries)

    original = Backend()
    replacement = Backend()
    set_reviewer_backend(cast(Any, original))
    work = _rwkv_async_test_work(original)

    set_reviewer_backend(cast(Any, replacement))
    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert result.state_generation == -1
    assert result.backend is original
    assert original.runtime_calls == []
    assert replacement.runtime_calls == []
    assert not rwkv_scheduler._cache_reviewer_queue_order_async_result_predictions(
        result
    )
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        SimpleNamespace(),
        result,
    )
    assert original.cache_calls == []
    assert replacement.cache_calls == []


def test_async_work_does_not_cross_same_backend_reset() -> None:
    class Backend:
        def __init__(self) -> None:
            self.runtime_calls = 0

        def state_generation(self) -> int:
            return 0

        def predict_retrievability_inputs_from_warm_up_uncached(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[RwkvReviewPrediction]:
            assert review_inputs
            self.runtime_calls += 1
            return [RwkvReviewPrediction(retrievability=0.5)]

    backend = Backend()
    set_reviewer_backend(cast(Any, backend))
    work = replace(
        _rwkv_async_test_work(backend),
        backend_assignment_generation=(
            runtime_state._reviewer_backend_assignment_generation
        ),
    )

    set_reviewer_backend(cast(Any, backend))
    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)

    assert result.state_generation == -1
    assert backend.runtime_calls == 0


def test_async_prepare_rejects_backend_swap_after_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(self, inputs: object) -> object:
            raise AssertionError("swapped backend must not prepare cache work")

    original = Backend()
    replacement = Backend()
    set_reviewer_backend(cast(Any, original))
    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(),
        review_order=7,
    )

    def warm_up(_reviewer: object) -> bool:
        set_reviewer_backend(cast(Any, replacement))
        return True

    monkeypatch.setattr(
        warmup,
        "_prepare_reviewer_backend_for_review",
        warm_up,
    )

    work = rwkv_scheduler.prepare_reviewer_queue_order_async_work(reviewer)

    assert work is None
    assert runtime_state._reviewer_backend is replacement


@pytest.mark.parametrize("precompute", [True, False])
def test_async_queue_order_supports_stateless_backend_without_warmup(
    monkeypatch: pytest.MonkeyPatch,
    precompute: bool,
) -> None:
    class Backend:
        def state_generation(self) -> int:
            return 0

        def cached_review_input_predictions(
            self,
            inputs_by_index: Sequence[tuple[int, RwkvReviewInput]],
        ) -> tuple[
            list[RwkvReviewPrediction | None],
            list[tuple[int, RwkvReviewPredictionRequest]],
            int,
        ]:
            return (
                [
                    RwkvReviewPrediction(
                        retrievability=review_input.identity.card_id / 10,
                    )
                    for _, review_input in inputs_by_index
                ],
                [],
                len(inputs_by_index),
            )

    rpc = _RwkvQueueScoreRpc()
    reviewer = _rwkv_queue_reviewer(
        rpc=rpc,
        review_order=7,
        card_count=1,
        rwkv_candidate_refresh_enabled=True,
        precompute_next_card=precompute,
    )
    review_input = _rwkv_review_input(card_id=1, note_id=10)
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, review_input)]},
        loaded_rows=1,
        parsed_cards=1,
        cards_with_state=1,
        disabled_config_cards=0,
        eligible_cards=1,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    candidate_attempts: list[bool] = []
    cache_choices: list[bool] = []
    monkeypatch.setattr(
        queue_scores,
        "_candidate_refreshed_rwkv_review_queue_async_work",
        lambda **kwargs: candidate_attempts.append(True) or None,
    )
    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batches_for_deck_review_queue",
        lambda **kwargs: cache_choices.append(kwargs["use_cache"]) or input_build,
    )

    backend = Backend()
    previous_backend = set_reviewer_backend(cast(Any, backend))
    try:
        runtime_state._dynamic_desired_retention_generation = 1
        reviewer._rwkv_review_queue_refresh_required = 1
        work = rwkv_scheduler.prepare_reviewer_queue_order_async_work(reviewer)
        assert work is not None
        assert work.resident_state_key is None
        assert work.collection is reviewer.mw.col
        assert work.collection_backend is rpc

        result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
        installed = rwkv_scheduler.install_reviewer_queue_order_async_result(
            reviewer,
            result,
        )
    finally:
        set_reviewer_backend(previous_backend)

    assert installed
    assert result.scores == ((1, pytest.approx(0.1)),)
    assert len(rpc.calls) == 1
    assert rpc.calls[0]["deck_id"] == 100
    assert not rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)
    assert candidate_attempts == ([True] if precompute else [])
    assert cache_choices == [precompute]


def test_async_reviewer_queue_order_scores_resident_inputs() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.resident_card_ids: list[list[int]] = []

        def predict_retrievability_many_from_warm_up(
            self,
            review_inputs: list[RwkvReviewInput],
        ) -> list[float]:
            card_ids = [review_input.identity.card_id for review_input in review_inputs]
            self.resident_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    inputs = (
        (2, _rwkv_review_input(card_id=2, note_id=20)),
        (3, _rwkv_review_input(card_id=3, note_id=30)),
    )
    work = rwkv_scheduler.RwkvReviewQueueOrderAsyncWork(
        context=rwkv_scheduler.RwkvReviewQueueContext(
            collection_key=(1, 2),
            selected_deck_id=100,
            deck_id=100,
            deck_scope=(100,),
            days_elapsed=42,
            next_day_at=43 * 86_400,
            config_key="",
            dynamic_desired_retention_generation=0,
            study_queue_generation=0,
        ),
        deck_id=100,
        reason="review queue",
        batch_size=512,
        state_generation=0,
        input_build=rwkv_scheduler.RwkvReviewInputBatchBuild(
            inputs_by_batch_size={512: list(inputs)},
            loaded_rows=2,
            parsed_cards=2,
            cards_with_state=2,
            disabled_config_cards=0,
            eligible_cards=2,
            deck_configs=1,
            preset_elapsed_ms=0.0,
            load_elapsed_ms=0.0,
            candidate_elapsed_ms=0.0,
        ),
        inputs_by_card_id=inputs,
        predictions=(None, None),
        requests_by_index=(),
        resident_inputs_by_index=((0, inputs[0][1]), (1, inputs[1][1])),
        cache_hits=0,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
    )

    result = rwkv_scheduler.score_reviewer_queue_order_async_work(work)
    backend.cache_review_input_predictions(result.prediction_cache_entries)
    cached = backend.cached_retrievability_inputs_from_warm_up(
        [(0, inputs[0][1]), (1, inputs[1][1])]
    )

    assert result.scores == ((2, pytest.approx(0.20)), (3, pytest.approx(0.30)))
    assert result.runtime_requests == 2
    assert cached is not None
    cached_predictions, misses, cache_hits = cached
    assert [
        prediction.retrievability for prediction in cached_predictions if prediction
    ] == [
        pytest.approx(0.20),
        pytest.approx(0.30),
    ]
    assert misses == []
    assert cache_hits == 2

    overlapping_inputs = (
        *inputs,
        (4, _rwkv_review_input(card_id=4, note_id=40)),
    )
    overlapping_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: list(overlapping_inputs)},
        loaded_rows=3,
        parsed_cards=3,
        cards_with_state=3,
        disabled_config_cards=0,
        eligible_cards=3,
        deck_configs=1,
        preset_elapsed_ms=0.0,
        load_elapsed_ms=0.0,
        candidate_elapsed_ms=0.0,
        dynamic_desired_retentions_resolved=True,
    )
    collection_backend = object()
    collection = SimpleNamespace(_backend=collection_backend)
    scoped_reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    overlapping_work = rwkv_scheduler._rwkv_review_queue_async_work_from_input_build(
        reviewer=scoped_reviewer,
        deck_id=10,
        reason="parent prewarm",
        batch_size=512,
        state_generation=0,
        context=replace(
            work.context,
            collection_key=(id(collection), id(collection_backend)),
            deck_id=10,
        ),
        input_build=overlapping_build,
        warmup_elapsed_ms=0.0,
        build_start=time.monotonic(),
        fresh_for_backend_state=False,
    )

    assert overlapping_work is not None
    assert overlapping_work.cache_hits == 2
    assert len(overlapping_work.resident_inputs_by_index) == 1
    overlapping_result = rwkv_scheduler.score_reviewer_queue_order_async_work(
        overlapping_work
    )
    assert overlapping_result.scores == (
        (2, pytest.approx(0.20)),
        (3, pytest.approx(0.30)),
        (4, pytest.approx(0.40)),
    )
    assert runtime.resident_card_ids == [[2, 3], [4]]

    incomplete = replace(
        work, resident_inputs_by_index=work.resident_inputs_by_index[:1]
    )
    partial = rwkv_scheduler.score_reviewer_queue_order_async_work(incomplete)
    assert partial.scores == ()
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        scoped_reviewer, partial
    )
