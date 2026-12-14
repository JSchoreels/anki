# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import anki.collection
from anki import collection_pb2, deck_config_pb2
from anki.decks import DeckId
from anki.scheduler.v3 import SchedulingStates
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, runtime_state
from aqt.rwkv_scheduler import (
    RwkvIntervalOverride,
    RwkvReviewerPrediction,
    RwkvReviewPrediction,
    RwkvStatefulReviewerBackend,
    current_reviewer_diagnostics,
    current_reviewer_retrievability,
    rwkv_card_info_rows,
    rwkv_review_enabled,
    set_reviewer_backend,
    update_reviewer_scheduling_states,
)

from .reviewers import (
    _normal_review_state,
    _rwkv_card,
    _rwkv_queue_reviewer,
    _rwkv_resident_identity,
    _rwkv_reviewer,
    _RwkvQueueScoreRpc,
)
from .runtimes import _CacheRuntime, _SharedReviewRuntime


@pytest.mark.parametrize("other", ["{", "[]", b"null"])
def test_malformed_legacy_settings_fall_back_to_direct_values(
    other: str | bytes,
) -> None:
    config = {"other": other, "rwkvReviewEnabled": True, "rwkvReviewBatchSize": 128}
    assert rwkv_scheduler._rwkv_review_config_enabled(config)
    assert rwkv_scheduler._rwkv_review_batch_size(config) == 128


def test_valid_nested_options_win_and_invalid_values_use_direct_settings() -> None:
    config = {
        "jschoreels.fsrs": {
            "rwkv_review_enabled": False,
            "rwkv_review_batch_size": True,
            "rwkv_review_refresh_interval": 0,
            "rwkv_review_min_intervening_reviews": 0,
        },
        "rwkvReviewEnabled": True,
        "rwkvReviewBatchSize": 128,
        "rwkv_review_refresh_interval": 9,
        "rwkvReviewMinInterveningReviews": 5,
    }
    assert not rwkv_scheduler._rwkv_review_config_enabled(config)
    assert rwkv_scheduler._rwkv_review_batch_size(config) == 128
    assert rwkv_scheduler._rwkv_review_refresh_interval(config) == 9
    assert rwkv_scheduler._rwkv_review_min_intervening_reviews(config) == 0


def test_invalid_rwkv_entry_still_shadows_superseded_fsrs_settings() -> None:
    options = {
        "jschoreels.rwkv": None,
        "jschoreels.fsrs": {"rwkv_review_enabled": True},
    }
    assert not rwkv_scheduler._rwkv_review_config_enabled(options)
    assert not rwkv_scheduler._rwkv_review_config_enabled({"other": options})
    assert rwkv_scheduler._rwkv_existing_other_config_key(options) == "jschoreels.fsrs"


def test_elapsed_settings_keep_legacy_keys_out_of_native_preset_map() -> None:
    decks = SimpleNamespace(all_config=lambda: [{"id": 9}, {}, {"id": 5}])
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=decks)))
    assert rwkv_scheduler._rwkv_first_review_elapsed_config_key(reviewer) == [
        [5, True],
        [9, True],
        ["index:1", True],
    ]
    assert rwkv_scheduler._rwkv_first_review_uses_creation_by_config_id(reviewer) == {
        5: True,
        9: True,
    }


def test_rwkv_queue_refresh_due_uses_nested_refresh_interval() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_interval": 3,
                    }
                },
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())),
        card=SimpleNamespace(id=1, did=100),
        _answeredIds=[1, 2],
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)

    reviewer._answeredIds.append(3)

    assert rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)


@pytest.mark.parametrize(
    ("review_order", "new_gather_priority", "precompute", "expected"),
    [
        (7, None, None, True),
        (7, None, True, False),
        (7, None, False, True),
        (11, None, False, True),  # Descending retrievability
        (8, None, False, True),  # Random
        (8, 7, True, False),
        (8, 7, False, True),
    ],
)
def test_precompute_setting_controls_refresh_before_next_card(
    review_order: int,
    new_gather_priority: int | None,
    precompute: bool | None,
    expected: bool,
) -> None:
    reviewer = _rwkv_queue_reviewer(
        rpc=_RwkvQueueScoreRpc(),
        review_order=review_order,
        new_gather_priority=new_gather_priority,
        precompute_next_card=precompute,
    )

    assert (
        rwkv_scheduler.reviewer_queue_order_refresh_before_next_card(reviewer)
        is expected
    )


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, False),
        ({"rwkvReviewPrecomputeNextCard": False}, False),
        ({"rwkv_review_precompute_next_card": False}, False),
        (
            {"other": {"jschoreels.rwkv": {"rwkv_review_precompute_next_card": False}}},
            False,
        ),
    ],
)
def test_precompute_setting_defaults_off_and_reads_saved_values(
    config: dict[str, object], expected: bool
) -> None:
    assert rwkv_scheduler._rwkv_review_precompute_next_card(config) is expected


def test_precompute_setting_roundtrips_through_deck_options(tmp_path: Path) -> None:
    col = anki.collection.Collection(str(tmp_path / "collection.anki2"))
    try:

        def options() -> Any:
            return col.decks.get_deck_configs_for_update(DeckId(1))

        assert (
            not options().all_config[0].config.config.rwkv_review_precompute_next_card
        )
        for enabled in [False, True]:
            current = options()
            preset = current.all_config[0].config
            preset.config.rwkv_review_precompute_next_card = enabled
            request = deck_config_pb2.UpdateDeckConfigsRequest(
                target_deck_id=1, configs=[preset]
            )
            request.limits.CopyFrom(current.current_deck.limits)
            col.decks.update_deck_configs(request)

            assert (
                options().all_config[0].config.config.rwkv_review_precompute_next_card
                is enabled
            )
            assert (
                rwkv_scheduler._rwkv_review_precompute_next_card(
                    col.decks.config_dict_for_deck_id(DeckId(1))
                )
                is enabled
            )
    finally:
        col.close()


def test_queue_refresh_preserves_newer_invalidation() -> None:
    reviewer = SimpleNamespace(_rwkv_review_queue_refresh_required=2)

    rwkv_scheduler._clear_reviewer_queue_order_refresh_required(
        reviewer,
        through_generation=1,
    )

    assert rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)

    rwkv_scheduler._clear_reviewer_queue_order_refresh_required(
        reviewer,
        through_generation=2,
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"rwkvReviewFirstReviewElapsedFromCardCreation": False},
        {
            "other": {
                "jschoreels.rwkv": {
                    "rwkv_review_first_review_elapsed_from_card_creation": False,
                }
            }
        },
    ],
)
def test_rwkv_first_review_always_uses_creation_time(config: dict[str, object]) -> None:
    assert rwkv_scheduler._rwkv_review_first_review_elapsed_from_card_creation(config)


@pytest.mark.parametrize("setting", [None, False, True])
@pytest.mark.parametrize("legacy_enabled", [False, True])
def test_rwkv_global_dynamic_preset_replay_overrides_legacy_setting(
    setting: bool | None, legacy_enabled: bool
) -> None:
    reviewer = _rwkv_reviewer(rwkv_review_dynamic_preset_replay=legacy_enabled)
    reviewer.mw.col.get_config = lambda key: setting

    state = rwkv_scheduler._rwkv_collection_config_state(reviewer)

    assert state.review_enabled
    assert state.dynamic_preset_replay_enabled == (
        legacy_enabled if setting is None else setting
    )


def test_rwkv_min_intervening_reviews_defaults_to_five_and_allows_zero() -> None:
    assert rwkv_scheduler._rwkv_review_min_intervening_reviews({}) == 5
    assert (
        rwkv_scheduler._rwkv_review_min_intervening_reviews(
            {"rwkvReviewMinInterveningReviews": 0}
        )
        == 0
    )


def test_rwkv_review_batch_size_accepts_8192_and_rejects_larger_values() -> None:
    assert rwkv_scheduler._rwkv_review_batch_size({"rwkvReviewBatchSize": 8192}) == 8192
    assert rwkv_scheduler._rwkv_review_batch_size({"rwkvReviewBatchSize": 8193}) == 512


def test_rwkv_review_input_batch_cache_key_includes_first_review_elapsed_mode() -> None:
    missing_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=False
    )
    card_creation_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True
    )

    missing_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=missing_elapsed,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=True,
    )
    card_creation_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=card_creation_elapsed,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=True,
    )

    assert missing_key is not None
    assert card_creation_key is not None
    assert missing_key != card_creation_key


def test_rwkv_review_queue_score_config_key_includes_first_review_elapsed_mode() -> (
    None
):
    missing_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=False
    )
    card_creation_elapsed = _rwkv_reviewer(
        rwkv_review_first_review_elapsed_from_card_creation=True
    )

    assert rwkv_scheduler._rwkv_review_queue_score_config_key(
        missing_elapsed,
        100,
    ) != rwkv_scheduler._rwkv_review_queue_score_config_key(
        card_creation_elapsed,
        100,
    )


def test_rwkv_queue_caches_are_scoped_to_collection() -> None:
    first = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())
    second = _rwkv_reviewer(rpc=_RwkvQueueScoreRpc())

    first_input_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=first,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    second_input_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=second,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )

    assert first_input_key is not None
    assert second_input_key is not None
    assert first_input_key != second_input_key

    rwkv_scheduler._set_rwkv_review_queue_scores(first, 100, [(1, 0.25)])
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(first, 100) == {
        1: pytest.approx(0.25)
    }
    assert rwkv_scheduler._rwkv_review_queue_score_map_for_deck(second, 100) is None


def test_dynamic_desired_retention_change_invalidates_rwkv_and_resets_ui() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    resets: list[bool] = []
    reviewer.mw.reset = lambda: resets.append(True)

    context_before = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert context_before is not None
    assert cache_key is not None

    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.75}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90}
    rwkv_scheduler._rwkv_review_input_batch_module_cache[cache_key] = (
        rwkv_scheduler.RwkvReviewInputBatchBuild(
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
        )
    )
    rwkv_scheduler._rwkv_score_prewarm_in_flight.add((1, 2, 3, 4, (100,)))

    rwkv_scheduler.dynamic_desired_retention_did_change(reviewer.mw)

    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {}
    assert rwkv_scheduler._rwkv_review_input_batch_module_cache == {}
    assert rwkv_scheduler._rwkv_score_prewarm_in_flight == set()
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert resets == [True]
    assert rwkv_scheduler._rwkv_review_queue_context(reviewer, 100) != context_before


def test_study_queue_change_invalidates_cached_and_async_rwkv_work() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.reviewer = SimpleNamespace()
    reviewer.mw.col.decks.get_current_id = lambda: 100
    reviewer.mw.col.decks.deck_and_child_ids = lambda deck_id: [deck_id]
    reviewer.mw.col.db = SimpleNamespace()
    resident_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    set_reviewer_backend(resident_backend)
    warmup_key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert warmup_key is not None
    resident_identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] = resident_identity
    context = rwkv_scheduler._rwkv_review_queue_context(reviewer, 100)
    cache_key = rwkv_scheduler._rwkv_review_input_batch_cache_key(
        reviewer=reviewer,
        deck_id=100,
        batch_size_override=512,
        include_new_cards=False,
    )
    assert context is not None
    assert cache_key is not None

    input_build = rwkv_scheduler.RwkvReviewInputBatchBuild(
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
    )
    result = rwkv_scheduler.RwkvReviewQueueOrderAsyncResult(
        context=context,
        deck_id=100,
        reason="review queue",
        state_generation=0,
        scores=((1, 0.25),),
        input_build=input_build,
        cache_hits=0,
        runtime_requests=1,
        warmup_elapsed_ms=0.0,
        build_elapsed_ms=0.0,
        score_elapsed_ms=0.0,
    )
    rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.25}
    rwkv_scheduler._rwkv_review_queue_target_maps[100] = {1: 0.90}
    rwkv_scheduler._rwkv_review_input_batch_module_cache[cache_key] = input_build
    rwkv_scheduler._rwkv_score_prewarm_in_flight.add((1, 2, 3, 4, (100,)))

    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=object(),
        changes=collection_pb2.OpChanges(config=True, study_queues=True),
    )

    assert runtime_state._rwkv_study_queue_generation == 1
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rwkv_scheduler._rwkv_review_queue_target_maps == {}
    assert rwkv_scheduler._rwkv_review_input_batch_module_cache == {}
    assert rwkv_scheduler._rwkv_score_prewarm_in_flight == set()
    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[warmup_key] == (
        1,
        resident_identity,
    )
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert not rwkv_scheduler.install_reviewer_queue_order_async_result(
        reviewer,
        result,
    )


def test_current_deck_change_preserves_resident_rwkv_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rpc(_RwkvQueueScoreRpc):
        def __init__(self) -> None:
            super().__init__()
            self.deck_count_clears = 0

        def clear_rwkv_deck_count_scores(self) -> None:
            self.deck_count_clears += 1

    rpc = Rpc()
    reviewer = _rwkv_reviewer(
        rpc=rpc,
        rwkv_review_instant_order_enabled=True,
    )
    reviewer.mw.reviewer = SimpleNamespace()
    reviewer.mw.deckBrowser = deck_browser = object()
    reviewer.mw.col.decks.get_current_id = lambda: 100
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
    refreshed_markers: list[object] = []
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, identity: refreshed_markers.append(identity),
    )

    changes = collection_pb2.OpChanges(config=True, study_queues=True)
    rwkv_scheduler.study_queues_did_change(
        reviewer.mw,
        initiator=deck_browser,
        changes=changes,
    )

    assert runtime_state._rwkv_study_queue_generation == 1
    assert rwkv_scheduler._reviewer_backend_warmup_states[warmup_key] == (
        resident_identity
    )
    assert rwkv_scheduler._rwkv_memorised_history_identity_cache[warmup_key] == (
        0,
        resident_identity,
    )
    assert rwkv_scheduler._reviewer_backend_warmup_generations.get(warmup_key, 0) == 0
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}
    assert rpc.calls[-1] == {"deck_id": 100, "scores": []}
    assert rpc.deck_count_clears == 1
    assert refreshed_markers == [resident_identity]


def test_study_queue_change_invalidates_resolved_preset_ids() -> None:
    class Rpc(_RwkvQueueScoreRpc):
        preset_id = "1000"

        def get_fsrs_preset_ids_for_cards(self, cids: list[int]) -> SimpleNamespace:
            self.preset_id_calls.append(list(cids))
            return SimpleNamespace(
                items=[
                    SimpleNamespace(card_id=card_id, preset_id=self.preset_id)
                    for card_id in cids
                ]
            )

    rpc = Rpc()
    reviewer = _rwkv_queue_reviewer(rpc=rpc, review_order=7)
    reviewer.mw.reviewer = SimpleNamespace()

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1]) == {1: "1000"}
    rpc.preset_id = "2000"
    rwkv_scheduler.study_queues_did_change(reviewer.mw, initiator=object())

    assert rwkv_scheduler._resolved_fsrs_preset_ids(reviewer, [1]) == {1: "2000"}
    assert rpc.preset_id_calls == [[1], [1]]


def test_preset_resolution_change_invalidates_resident_rwkv_state() -> None:
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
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

    rwkv_scheduler.fsrs_preset_resolution_did_change(reviewer.mw)

    assert warmup_key not in rwkv_scheduler._reviewer_backend_warmup_states
    assert warmup_key not in rwkv_scheduler._rwkv_memorised_history_identity_cache
    assert rwkv_scheduler._reviewer_backend_warmup_generations[warmup_key] == 1
    assert rwkv_scheduler._reviewer_backend_revalidation_candidates[warmup_key] == (
        1,
        resident_identity,
    )


@pytest.mark.parametrize("known_identity", [False, True])
@pytest.mark.parametrize("keep_candidate", [False, True])
def test_invalidation_only_retains_known_resident_identity(
    known_identity: bool, keep_candidate: bool
) -> None:
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_reviewer()
    reviewer.mw.col.db = SimpleNamespace()
    key = rwkv_scheduler._reviewer_backend_warmup_key(reviewer)
    assert key is not None
    identity = _rwkv_resident_identity()
    rwkv_scheduler._reviewer_backend_warmup_states[key] = (
        identity if known_identity else None
    )
    rwkv_scheduler._reviewer_backend_revalidation_candidates[key] = (0, identity)

    rwkv_scheduler._invalidate_reviewer_backend_state(
        reviewer, reason="test mutation", keep_revalidation_candidate=keep_candidate
    )

    if known_identity and keep_candidate:
        assert rwkv_scheduler._reviewer_backend_revalidation_candidates[key] == (
            1,
            identity,
        )
    else:
        assert key not in rwkv_scheduler._reviewer_backend_revalidation_candidates


def test_rwkv_queue_refresh_on_exit_uses_nested_config() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_on_exit": True,
                    }
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))

    assert rwkv_scheduler.reviewer_queue_order_refresh_on_exit_enabled(reviewer)
    assert rwkv_scheduler.reviewer_queue_order_exit_refresh_needed(reviewer)


def test_rwkv_queue_exit_refresh_skips_current_queue_scores() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "other": {
                    "jschoreels.rwkv": {
                        "rwkv_review_enabled": True,
                        "rwkv_review_instant_order_enabled": True,
                        "rwkv_review_refresh_on_exit": True,
                    }
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    previous_backend = set_reviewer_backend(SimpleNamespace(state_generation=lambda: 7))
    try:
        rwkv_scheduler._rwkv_review_queue_score_maps[100] = {1: 0.9}
        rwkv_scheduler._rwkv_review_queue_score_generations[100] = 7

        assert not rwkv_scheduler.reviewer_queue_order_exit_refresh_needed(reviewer)
    finally:
        set_reviewer_backend(previous_backend)


def test_rwkv_queue_refresh_due_uses_direct_refresh_interval() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewRefreshInterval": 2,
            }

    reviewer = SimpleNamespace(
        mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())),
        card=SimpleNamespace(id=1, did=100),
        _answeredIds=[1],
    )

    assert not rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)

    reviewer._answeredIds.append(2)

    assert rwkv_scheduler.reviewer_queue_order_refresh_due(reviewer)


def test_rwkv_queue_refresh_on_exit_uses_direct_config() -> None:
    class Decks:
        def get_current_id(self) -> int:
            return 100

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "reviewOrder": 7,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "rwkvReviewRefreshOnExit": True,
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))

    assert rwkv_scheduler.reviewer_queue_order_refresh_on_exit_enabled(reviewer)


def test_reviewer_rwkv_disabled_keeps_intervals_but_reports_diagnostics() -> None:
    runtime = _SharedReviewRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(rwkv_review_enabled=False)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is False
    assert updated.good.normal.review.scheduled_days == 3
    assert updated.good.normal.review.fuzz_delta_days == 3
    assert current_reviewer_retrievability(reviewer, card) == pytest.approx(0.45)
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability_source == "FSRS (RWKV disabled)"
    assert rwkv_card_info_rows(
        reviewer=reviewer,
        card=card,
        fallback_source="FSRS",
    ) == [
        ("RWKV computed R", "45%"),
        ("Retrievability source", "FSRS (RWKV disabled)"),
    ]


def test_card_info_reports_disabled_after_preset_switch_with_old_prediction() -> None:
    reviewer = _rwkv_reviewer(rwkv_review_enabled=False)
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    setattr(
        reviewer,
        rwkv_scheduler._REVIEWER_PREDICTION_ATTR,
        RwkvReviewerPrediction(
            card_id=1,
            retrievability=0.67,
            review_enabled=True,
            interval_override_used=True,
        ),
    )

    assert dict(
        rwkv_card_info_rows(reviewer=reviewer, card=card, fallback_source="FSRS")
    ) == {
        "RWKV computed R": "67%",
        "Retrievability source": "FSRS (RWKV disabled)",
    }


def test_rwkv_review_enabled_reads_legacy_fsrs_other_key() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1,
                "other": {
                    "jschoreels.fsrs": {
                        "rwkv_review_enabled": True,
                    },
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_review_enabled(reviewer, card) is True


def test_rwkv_review_enabled_reads_top_level_rwkv_key() -> None:
    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            assert deck_id == 100
            return {
                "id": 1,
                "other": {},
                "jschoreels.rwkv": {
                    "rwkv_review_enabled": True,
                },
            }

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(decks=Decks())))
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)

    assert rwkv_review_enabled(reviewer, card) is True


def test_rwkv_grade_order_enforcement_defaults_on_and_reads_rwkv_key() -> None:
    assert rwkv_scheduler._rwkv_review_enforce_grade_order_config({}) is True
    assert (
        rwkv_scheduler._rwkv_review_enforce_grade_order_config(
            {
                "jschoreels.rwkv": {
                    "rwkv_review_enforce_grade_order": False,
                }
            }
        )
        is False
    )


def test_reviewer_rwkv_curve_only_uses_curve_prediction_for_grade_intervals() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def predict_review_retrievability(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Instant-only prediction should not be used")

        def predict_review_uncached(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls.append("curve")
            return RwkvReviewPrediction(
                retrievability=0.62,
                interval_overrides=RwkvIntervalOverride(
                    again=1,
                    hard=4,
                    good=9,
                    easy=18,
                ),
            )

        def review_answered(
            self,
            *,
            reviewer: object,
            card: object,
            ease: int,
        ) -> None:
            pass

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer()
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is True
    assert updated.good.normal.review.scheduled_days == 9
    assert backend.calls == ["curve"]
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"


def test_reviewer_rwkv_instant_only_keeps_fsrs_intervals() -> None:
    class Backend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def predict_review_retrievability(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            self.calls.append("instant")
            return RwkvReviewPrediction(retrievability=0.62)

        def predict_review_uncached(
            self,
            *,
            reviewer: object,
            card: object,
        ) -> RwkvReviewPrediction:
            raise AssertionError("RWKV-Curve prediction should not be used")

    backend = Backend()
    set_reviewer_backend(backend)
    reviewer = _rwkv_reviewer(
        rwkv_review_enabled=False,
        rwkv_review_instant_order_enabled=True,
    )
    card = _rwkv_card(card_id=1, note_id=10, duration_millis=1234)
    states = SchedulingStates()
    states.good.CopyFrom(_normal_review_state(interval=3, fuzz_delta=3))

    updated = update_reviewer_scheduling_states(states, reviewer, card)

    assert rwkv_review_enabled(reviewer, card) is False
    assert rwkv_scheduler.rwkv_review_active(reviewer, card) is True
    assert updated.good.normal.review.scheduled_days == 3
    assert updated.good.normal.review.fuzz_delta_days == 3
    assert backend.calls == ["instant"]
    diagnostics = current_reviewer_diagnostics(
        reviewer,
        card,
        fallback_source="FSRS",
    )
    assert diagnostics is not None
    assert diagnostics.retrievability == pytest.approx(0.62)
    assert diagnostics.retrievability_source == "RWKV"
