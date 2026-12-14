# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import anki.collection
from anki import scheduler_pb2
from anki.consts import (
    CARD_TYPE_LRN,
    CARD_TYPE_RELEARNING,
    CARD_TYPE_REV,
    QUEUE_TYPE_DAY_LEARN_RELEARN,
    QUEUE_TYPE_REV,
    QUEUE_TYPE_SUSPENDED,
    CardType,
)
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import constants, input_batches, input_rows, queue_context
from aqt.rwkv_scheduler import (
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewState,
    rwkv_review_input,
)

from .reviewers import _rwkv_card, _rwkv_review_input, _rwkv_reviewer


def test_rwkv_deck_inputs_apply_dynamic_targets_while_preserving_card_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = scheduler_pb2.RwkvReviewInputRowsForCardsResponse.Row
    response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse(
        rows=[
            row(
                card_id=1, note_id=11, target_retention=0.9, current_elapsed_seconds=45
            ),
            row(card_id=2, note_id=22, target_retention=0.8),
            row(card_id=3, note_id=33, target_retention=-0.1),
            row(card_id=4, note_id=44, target_retention=0.7),
        ]
    )
    col = SimpleNamespace(_backend=object())
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))

    def resolver(
        *,
        collection: object,
        card_ids: Sequence[int],
        current_desired_retentions: Mapping[int, float],
    ) -> dict[int, object]:
        assert collection is col
        assert card_ids == [1, 2, 3, 4]
        assert current_desired_retentions == pytest.approx(
            {1: 0.9, 2: 0.8, 3: 0.9, 4: 0.7}
        )
        return {
            1: SimpleNamespace(desired_retention=0.923456789),
            2: SimpleNamespace(desired_retention=0.80000001),
            3: SimpleNamespace(desired_retention=1.1),
        }

    monkeypatch.setattr(
        input_batches,
        "_rwkv_review_input_batch_cache_key",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        input_rows,
        "_rwkv_review_input_rows_for_deck_review_queue_backend_response",
        lambda *args, **kwargs: response,
    )
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: resolver,
    )

    result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
        reviewer=reviewer,
        deck_id=1,
        batch_size_override=512,
        include_new_cards=False,
        use_cache=False,
    )

    assert result is not None
    inputs = dict(result.inputs_by_batch_size[512])
    assert inputs[1].identity.note_id == 11
    assert inputs[1].current_elapsed_seconds == 45
    assert inputs[1].target_retentions == (0.923456789,) * 4
    assert inputs[2].target_retentions == (response.rows[1].target_retention,) * 4
    assert inputs[3].target_retentions == (0.9,) * 4
    assert inputs[4].target_retentions == (response.rows[3].target_retention,) * 4
    assert result.dynamic_desired_retentions_resolved


@pytest.mark.parametrize("cache_limit", [1, 3])
def test_exact_queue_refresh_observes_current_time_targets_and_card_changes(
    monkeypatch: pytest.MonkeyPatch,
    cache_limit: int,
) -> None:
    response = scheduler_pb2.RwkvReviewInputRowsForCardsResponse()
    response.rows.add(
        card_id=1,
        current_normal_state_kind="new",
        current_elapsed_since_secs=10,
        current_elapsed_seconds=86_395,
        current_elapsed_days=0,
    )
    response.rows.add(card_id=2, note_id=20, current_elapsed_seconds=17)
    response.rows.add(card_id=3)
    backend = SimpleNamespace(
        rwkv_review_input_rows_for_deck_review_queue=lambda **_: response
    )
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(_backend=backend))
    )
    now = 86_405
    targets = {1: 0.9}
    monkeypatch.setattr(constants, "_RWKV_EXACT_QUEUE_INPUT_CACHE_LIMIT", cache_limit)
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: now)
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_targets_for_current_retentions",
        lambda *_: targets,
    )

    def refresh() -> dict[int, RwkvReviewInput]:
        result = rwkv_scheduler._rwkv_review_input_batches_for_deck_review_queue(
            reviewer=reviewer,
            deck_id=1,
            batch_size_override=512,
            include_new_cards=True,
            use_cache=False,
        )
        assert result is not None
        return dict(result.inputs_by_batch_size[512])

    first = refresh()
    assert first[1].current_elapsed_days == 0
    assert first[1].current_elapsed_seconds == 86_395
    assert first[2].current_elapsed_seconds == 17
    assert first[3].current_elapsed_seconds is None

    now += 12
    aged = refresh()
    assert aged[1] == replace(
        first[1], current_elapsed_seconds=86_407, current_elapsed_days=1
    )
    assert aged[2] == first[2]

    targets[1] = 0.85
    response.rows[1].note_id = 21
    response.rows[1].enforce_grade_order = False
    response.rows[1].ClearField("current_elapsed_seconds")
    del response.rows[2]
    response.rows.add(card_id=4)
    edited = refresh()
    assert list(edited) == [1, 2, 4]
    assert edited[1] == replace(aged[1], target_retentions=(0.85,) * 4)
    assert edited[2].identity.note_id == 21
    assert edited[2].current_elapsed_seconds is None
    assert edited[2].enforce_grade_order is False


def test_rwkv_input_batch_applies_dynamic_desired_retention_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DynamicRetentionInfo:
        def __init__(self, desired_retention: float | None) -> None:
            self.desired_retention = desired_retention

    cards = {1: SimpleNamespace(id=1), 2: SimpleNamespace(id=2)}

    class Collection:
        def get_card(self, card_id: int) -> object:
            return cards[card_id]

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    first = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        target_retentions=(0.90, 0.90, 0.90, 0.90),
    )
    second = replace(
        _rwkv_review_input(card_id=2, note_id=20),
        target_retentions=(0.81, 0.82, 0.83, 0.84),
    )
    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
        inputs_by_batch_size={512: [(1, first), (2, second)]},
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

    def resolver(
        *,
        collection: object,
        cards: Sequence[object],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, DynamicRetentionInfo]:
        assert collection is col
        assert [card.id for card in cards] == [1, 2]
        assert set(current_desired_retentions) == {1, 2}
        assert current_desired_retentions[1] == pytest.approx(0.90)
        assert current_desired_retentions[2] == pytest.approx(0.83)
        return {
            1: DynamicRetentionInfo(0.50),
            2: DynamicRetentionInfo(0.83),
        }

    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: resolver,
    )

    resolved = rwkv_scheduler._resolve_dynamic_desired_retentions_for_input_build(
        reviewer,
        input_build,
    )

    resolved_inputs = dict(resolved.inputs_by_batch_size[512])
    assert resolved_inputs[1].target_retentions == pytest.approx(
        (0.50, 0.50, 0.50, 0.50)
    )
    assert resolved_inputs[2].target_retentions == pytest.approx(
        (0.81, 0.82, 0.83, 0.84)
    )
    assert resolved.dynamic_desired_retentions_resolved
    assert (
        rwkv_scheduler._resolve_dynamic_desired_retentions_for_input_build(
            reviewer,
            resolved,
        )
        is resolved
    )


def test_rwkv_dynamic_desired_retention_passes_card_ids_without_loading_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Collection:
        def get_card(self, card_id: int) -> object:
            raise AssertionError("card ids are passed to the provider")

    col = Collection()
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    inputs = [
        (
            1,
            replace(
                _rwkv_review_input(card_id=1, note_id=10), target_retentions=(0.9,) * 4
            ),
        ),
        (
            2,
            replace(
                _rwkv_review_input(card_id=2, note_id=20), target_retentions=(0.8,) * 4
            ),
        ),
    ]

    def info_for_card_ids(
        *,
        collection: object,
        card_ids: Sequence[int],
        current_desired_retentions: Mapping[int, float | None],
    ) -> dict[int, SimpleNamespace]:
        assert collection is col
        assert list(card_ids) == [1, 2]
        assert current_desired_retentions == {
            1: pytest.approx(0.9),
            2: pytest.approx(0.8),
        }
        return {1: SimpleNamespace(desired_retention=0.5)}

    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: info_for_card_ids,
    )
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_cards_resolver",
        lambda: pytest.fail("the card-id API is preferred"),
    )

    assert rwkv_scheduler._dynamic_desired_retention_targets_for_inputs(
        reviewer,
        inputs,
    ) == {1: pytest.approx(0.5)}


@pytest.mark.parametrize("single_mode", ["available", "missing", "error", "invalid"])
def test_rwkv_single_card_dynamic_desired_retention_uses_single_card_api(
    monkeypatch: pytest.MonkeyPatch, single_mode: str
) -> None:
    card = SimpleNamespace(id=1)
    col = SimpleNamespace(get_card=lambda card_id: card)
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    review_input = replace(
        _rwkv_review_input(card_id=1, note_id=10), target_retentions=(0.9,) * 4
    )
    calls: list[str] = []

    def single(**kwargs: object) -> SimpleNamespace:
        calls.append("single")
        assert kwargs == {
            "collection": col,
            "card": card,
            "current_desired_retention": pytest.approx(0.9),
        }
        if single_mode == "error":
            raise ValueError("unavailable")
        return SimpleNamespace(
            desired_retention=None if single_mode == "invalid" else 0.6
        )

    def bulk(**kwargs: object) -> dict[int, SimpleNamespace]:
        calls.append("bulk")
        assert kwargs["collection"] is col
        assert kwargs["card_ids"] == [1]
        assert kwargs["current_desired_retentions"] == {1: pytest.approx(0.9)}
        return {1: SimpleNamespace(desired_retention=0.7)}

    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_info_for_card_ids_resolver",
        lambda: bulk,
    )
    monkeypatch.setattr(
        queue_context,
        "_dynamic_desired_retention_api_function",
        lambda name: None if single_mode == "missing" else single,
    )

    resolved = rwkv_scheduler._resolve_dynamic_desired_retentions_for_inputs(
        reviewer, [(1, review_input)]
    )
    expected_target = 0.6 if single_mode == "available" else 0.7
    assert resolved[0][1].target_retentions == pytest.approx((expected_target,) * 4)
    assert (
        calls
        == {
            "available": ["single"],
            "missing": ["bulk"],
            "error": ["single", "bulk"],
            "invalid": ["single", "bulk"],
        }[single_mode]
    )


def test_rwkv_review_input_uses_exact_elapsed_for_review_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(card_id=1, note_id=10, deck_id=100, preset_id=1000),
        ease=None,
    )

    assert review_input.current_elapsed_days == 0
    assert review_input.current_elapsed_seconds == 30


def test_rwkv_review_input_uses_exact_elapsed_for_filtered_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.filtered.rescheduling.original_state.review.elapsed_days = 7
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - 30,
    )

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.card_type == 4
    assert review_input.current_state_kind == "filtered"
    assert review_input.current_normal_state_kind is None
    assert review_input.current_elapsed_days == 0
    assert review_input.current_elapsed_seconds == 30


@pytest.mark.parametrize(
    ("last_review_age", "state_elapsed_secs", "expected_days"),
    [
        # Same-day step: the state's elapsed time is rebuilt from the due time
        # and differs from the real time since the previous answer.
        (30, 600, 0),
        # Day-learning card shown on the next day, just after the rollover: the
        # state holds whole days times 86,400 seconds, the real interval is
        # about an hour.
        (4_000, 86_400, 1),
        # Real interval of 2 days and 5 seconds against 3 whole days.
        (2 * 86_400 + 5, 3 * 86_400, 2),
    ],
)
def test_rwkv_review_input_uses_exact_elapsed_for_learning_cards(
    monkeypatch: pytest.MonkeyPatch,
    last_review_age: int,
    state_elapsed_secs: int,
    expected_days: int,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.learning.elapsed_secs = state_elapsed_secs
    card = _rwkv_card(
        card_id=1,
        note_id=10,
        duration_millis=1234,
        last_review_time=now - last_review_age,
    )
    card.type = 1
    card.queue = 3

    for ease in (None, 3):
        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=RwkvReviewIdentity(
                card_id=1, note_id=10, deck_id=100, preset_id=1000
            ),
            ease=ease,
        )

        assert review_input.card_type == int(RwkvReviewState.LEARNING)
        assert review_input.current_state_kind == "normal"
        assert review_input.current_normal_state_kind == "learning"
        assert review_input.current_elapsed_days == expected_days
        assert review_input.current_elapsed_seconds == last_review_age


def test_rwkv_review_input_learning_elapsed_falls_back_to_latest_eligible_review() -> (
    None
):
    now = 42 * 86_400 + 100
    previous_review_time = 40 * 86_400 + 50

    class DB:
        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            return previous_review_time * 1000, 3, 0

    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = DB()
    reviewer._v3.states.current.Clear()
    reviewer._v3.states.current.normal.learning.elapsed_secs = 5 * 86_400
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    card.type = 1
    card.queue = 3

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
        review_input = rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=RwkvReviewIdentity(
                card_id=1, note_id=10, deck_id=100, preset_id=1000
            ),
            ease=None,
        )

    assert review_input.card_type == int(RwkvReviewState.LEARNING)
    assert review_input.current_elapsed_days == 2
    assert review_input.current_elapsed_seconds == 2 * 86_400 + 50


def test_rwkv_review_input_falls_back_to_latest_eligible_review_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    previous_review_time = 41 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    reviewer = _rwkv_reviewer()

    class DB:
        def first(
            self, sql: str, card_id: int, reset_card_id: int
        ) -> tuple[int, int, int]:
            assert "from revlog" in sql
            assert card_id == reset_card_id == 1
            return previous_review_time * 1000, 3, 1

    reviewer.mw.col.db = DB()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=1,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.card_type == 2
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 86_400


def test_rwkv_review_input_uses_card_creation_elapsed_for_new_cards() -> None:
    reviewer = _rwkv_reviewer(rwkv_review_first_review_elapsed_from_card_creation=True)
    reviewer._v3.states.current.normal.new.SetInParent()
    card = _rwkv_card(
        card_id=(42 * 86_400 + 100 - 90_000) * 1000,
        note_id=10,
        duration_millis=1234,
    )
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_rwkv_first_learning_answer_does_not_store_card_creation_elapsed() -> None:
    query = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=True,
        ease=None,
        duration_millis=None,
        card_type=int(RwkvReviewState.LEARN_START),
        current_elapsed_days=3,
        current_elapsed_seconds=3 * 86_400,
    )
    answer = replace(query, is_query=False, ease=3, duration_millis=1234)

    state_update = rwkv_scheduler._rwkv_state_update_input(answer)

    assert query.current_elapsed_days == 3
    assert query.current_elapsed_seconds == 3 * 86_400
    assert state_update.current_elapsed_days == -1
    assert state_update.current_elapsed_seconds == -1


def test_rwkv_later_learning_answer_preserves_elapsed_time() -> None:
    answer = replace(
        _rwkv_review_input(card_id=1, note_id=10),
        is_query=False,
        ease=3,
        duration_millis=1234,
        card_type=int(RwkvReviewState.LEARNING),
        current_elapsed_days=0,
        current_elapsed_seconds=600,
    )

    assert rwkv_scheduler._rwkv_state_update_input(answer) is answer


def test_rwkv_review_input_uses_creation_time_with_legacy_flag_off() -> None:
    reviewer = _rwkv_reviewer()
    reviewer._v3.states.current.normal.new.SetInParent()
    card = _rwkv_card(
        card_id=(42 * 86_400 + 100 - 90_000) * 1000,
        note_id=10,
        duration_millis=1234,
    )
    card.type = 0
    card.queue = 0

    review_input = rwkv_review_input(
        reviewer=reviewer,
        card=card,
        identity=RwkvReviewIdentity(
            card_id=card.id,
            note_id=10,
            deck_id=100,
            preset_id=1000,
        ),
        ease=None,
    )

    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


@pytest.mark.parametrize(
    ("card_type", "queue", "review_step", "kind"),
    [
        (CARD_TYPE_REV, QUEUE_TYPE_SUSPENDED, False, "review"),
        (CARD_TYPE_LRN, QUEUE_TYPE_DAY_LEARN_RELEARN, False, "learning"),
        (CARD_TYPE_RELEARNING, QUEUE_TYPE_REV, True, "relearning"),
    ],
)
def test_graph_inputs_preserve_filtered_deck_and_review_timing(
    monkeypatch, card_type, queue, review_step, kind
):
    now = 42 * 86_400 + 100
    monkeypatch.setattr(time, "time", lambda: float(now))
    row = (
        1,
        2,
        3,
        4,
        card_type,
        queue,
        7,
        8,
        9,
        2500,
        11,
        12,
        f'{{"lrt": {now - 4000}}}',
        None,
        review_step,
    )
    fields = rwkv_scheduler._stats_graph_card_fields_from_row(row)
    card = rwkv_scheduler._stats_graph_card_from_row(row)
    assert isinstance(fields, tuple)
    assert card == rwkv_scheduler.RwkvStatsGraphCard(
        id=1,
        nid=2,
        did=3,
        odid=4,
        type=card_type,
        queue=queue,
        due=7,
        odue=8,
        ivl=9,
        factor=2500,
        reps=11,
        lapses=12,
        last_review_time=now - 4000,
        review_queue_step=review_step,
    )
    options = dict(
        deck_config={"id": 1000, "desiredRetention": 0.83},
        timing=SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
        resolved_preset_id="999",
    )
    compact = rwkv_scheduler._rwkv_review_input_for_stats_graph_fields(
        fields=fields, **options
    )
    assert compact == rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card, include_suspended_review=True, **options
    )
    assert compact.identity == RwkvReviewIdentity(
        card_id=1, note_id=2, deck_id=4, preset_id=999
    )
    assert compact.card_queue == queue
    assert compact.current_normal_state_kind == kind
    assert compact.current_elapsed_days == 1
    assert compact.current_elapsed_seconds == 4000
    assert compact.target_retentions == (0.83,) * 4
    if queue == QUEUE_TYPE_SUSPENDED:
        assert (
            rwkv_scheduler._rwkv_review_input_for_stats_graph_card(card=card, **options)
            is None
        )


def test_graph_input_accepts_precomputed_missing_timing_without_recalculating():
    row = (
        1,
        2,
        3,
        0,
        CARD_TYPE_REV,
        QUEUE_TYPE_SUSPENDED,
        7,
        0,
        9,
        2500,
        5,
        1,
        '{"lrt": 20}',
    )
    card = rwkv_scheduler._stats_graph_card_from_row(row)
    fields = rwkv_scheduler._stats_graph_card_fields_from_row(row)
    options = dict(
        deck_config={"id": 1000},
        timing=SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
        state_fields=(None, None, None, None),
    )
    compact = rwkv_scheduler._rwkv_review_input_for_stats_graph_fields(
        fields=fields, **options
    )
    assert compact == rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card, **options
    )
    assert compact.current_state_kind is None
    assert compact.current_elapsed_days is None
    assert compact.current_elapsed_seconds is None


def test_rwkv_stats_graph_review_input_uses_exact_elapsed_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: 10_000.0)
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=1,
        nid=10,
        did=100,
        odid=0,
        type=2,
        queue=2,
        due=50,
        odue=0,
        ivl=4,
        factor=2500,
        reps=5,
        lapses=1,
        last_review_time=9_970,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={"id": 1000, "rwkvReviewEnabled": True},
        timing=SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
    )

    assert review_input is not None
    assert review_input.current_elapsed_seconds == 30


def test_rwkv_stats_graph_learning_input_uses_calendar_elapsed_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 42 * 86_400 + 100
    monkeypatch.setattr(rwkv_scheduler.time, "time", lambda: float(now))
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=1,
        nid=10,
        did=100,
        odid=0,
        type=1,
        queue=3,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=1,
        lapses=0,
        last_review_time=now - 4_000,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={"id": 1000, "rwkvReviewEnabled": True},
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_normal_state_kind == "learning"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 4_000


@pytest.mark.parametrize(
    ("card_type", "remaining_steps", "filtered", "timer", "phase"),
    [
        (CARD_TYPE_LRN, 0, False, None, "learning"),
        (CARD_TYPE_RELEARNING, 0, False, None, "relearning"),
        (CARD_TYPE_LRN, 1, False, 600, "learning"),
        (CARD_TYPE_RELEARNING, 1, False, None, None),
        (CARD_TYPE_LRN, 0, True, None, None),
    ],
)
def test_rwkv_scores_review_queue_steps(
    tmp_path: Path,
    card_type: CardType,
    remaining_steps: int,
    filtered: bool,
    timer: int | None,
    phase: str | None,
) -> None:
    col = anki.collection.Collection(str(tmp_path / "collection.anki2"))
    try:
        note = col.new_note(col.models.current())
        note["Front"] = "Review queue step"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.type = card_type
        card.queue = QUEUE_TYPE_REV
        card.left = remaining_steps
        if filtered:
            card.odid = card.did
            card.did = col.decks.new_filtered("Preview")
        card.last_review_time = int(time.time()) - 86_400
        card.review_step_secs = timer
        col.update_card(card)
        expected = [phase] if phase else []

        native = col._backend.rwkv_review_input_rows_for_search(
            search=f"cid:{card.id}",
            include_suspended_review=False,
            include_disabled_decks=True,
            include_new_cards=False,
            include_comparison_data=False,
        )
        assert [row.current_normal_state_kind for row in native.rows] == expected

        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        cards = rwkv_scheduler._rwkv_cards_for_ids(
            reviewer, [card.id], reason="stats graph", supported_state_filter=True
        )
        assert [
            rwkv_scheduler._rwkv_state_fields_for_stats_graph_card(
                row, col._backend.sched_timing_today(), include_suspended_review=False
            )[1]
            for row in cards
        ] == expected
    finally:
        col.close()


def test_rwkv_stats_graph_review_input_uses_card_creation_elapsed_by_default() -> None:
    now = 42 * 86_400 + 100
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=(now - 90_000) * 1000,
        nid=10,
        did=100,
        odid=0,
        type=0,
        queue=0,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=0,
        lapses=0,
        last_review_time=None,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={
            "id": 1000,
            "rwkvReviewEnabled": True,
        },
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000


def test_rwkv_stats_graph_uses_creation_time_with_legacy_flag_off() -> None:
    now = 42 * 86_400 + 100
    card = rwkv_scheduler.RwkvStatsGraphCard(
        id=(now - 90_000) * 1000,
        nid=10,
        did=100,
        odid=0,
        type=0,
        queue=0,
        due=50,
        odue=0,
        ivl=0,
        factor=0,
        reps=0,
        lapses=0,
        last_review_time=None,
    )

    review_input = rwkv_scheduler._rwkv_review_input_for_stats_graph_card(
        card=card,
        deck_config={
            "id": 1000,
            "rwkvReviewEnabled": True,
            "rwkvReviewFirstReviewElapsedFromCardCreation": False,
        },
        timing=SimpleNamespace(
            now=now,
            days_elapsed=42,
            next_day_at=43 * 86_400,
        ),
    )

    assert review_input is not None
    assert review_input.current_state_kind == "normal"
    assert review_input.current_normal_state_kind == "new"
    assert review_input.current_elapsed_days == 1
    assert review_input.current_elapsed_seconds == 90_000
