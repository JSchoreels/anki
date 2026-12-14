# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from anki import scheduler_pb2
from aqt import rwkv_scheduler
from aqt.rwkv import (
    cache_metadata,
    cache_read,
    common,
    constants,
    models,
    presets,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv_scheduler import RwkvStatefulReviewerBackend, set_reviewer_backend

from .reviewers import (
    _expected_preset_hash,
    _rwkv_cache_reviewer,
    _rwkv_resident_identity,
    _rwkv_review_input,
)
from .runtimes import _CacheRuntime


def test_reviewer_rwkv_warmup_saves_and_reuses_local_state_cache(
    monkeypatch,
    tmp_path,
) -> None:
    releases: list[bool] = []
    monkeypatch.setattr(
        common, "_release_rwkv_free_memory", lambda: releases.append(True)
    )
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert releases == [True]
    assert runtime.reviewed == [(1, 2), (1, 3)]
    assert rwkv_scheduler.rwkv_state_cache_usable(reviewer.mw) is True
    assert (tmp_path / "rwkv-state-cache" / "snapshot-v1.bin").exists()
    assert (tmp_path / "rwkv-state-cache" / "deltas-v1.log").exists()
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata.get("checkpoints", []) == []
    assert (
        tmp_path / "rwkv-state-cache" / f"checkpoint-v1-{first_review}.bin"
    ).exists() is False

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    assert restored_runtime.reviewed == []
    assert releases == [True]
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]
    snapshot = runtime_state._reviewer_backend.cache_snapshot()
    assert snapshot.card_states[1] == b"card-1-3"
    assert snapshot.global_state == b"global-2"


def test_reviewer_rwkv_cache_skips_history_scan_when_collection_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows = [
        ((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500),
        ((41 * 86_400 + 3_700) * 1000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_modified",
        lambda _reviewer: 12345,
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    restored_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(restored_runtime))
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_inputs",
        lambda *_args, **_kwargs: pytest.fail(
            "unchanged collection should not rebuild canonical history"
        ),
    )

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert restored_runtime.reviewed == []
    assert restored_runtime.restored_cache_states == [b"runtime-cache"]


def test_unchanged_collection_marker_requires_matching_last_review(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows = [(1000, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    monkeypatch.setattr(
        cache_metadata, "_rwkv_collection_modified", lambda _reviewer: 45
    )
    monkeypatch.setattr(
        models, "_rwkv_replay_semantics_key", lambda *_args, **_kwargs: "key"
    )
    unchanged = cache_metadata._rwkv_state_cache_collection_unchanged
    metadata = {"collectionMod": 45, "replayKey": "key", "lastReviewId": 1000}
    assert unchanged(reviewer, metadata)
    rows.clear()
    assert not unchanged(reviewer, metadata)
    metadata["lastReviewId"] = 0
    assert unchanged(reviewer, metadata)
    rows.append((2000, 1, 10, 100, 2, 1234, 1, 3, 2500))
    assert not unchanged(reviewer, metadata)


def test_rwkv_historical_fingerprint_passes_stable_addon_preset_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class Backend:
        def rwkv_historical_review_fingerprint(
            self,
            **kwargs: object,
        ) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                last_review_id=2_000,
                review_count=2,
                history_hash="a" * 64,
                active_ignored_review_ids=[1_000],
                queried_review_count=2,
                history_is_valid=True,
            )

    overlay = {
        "presets": [{"id": "addon:current"}],
        "rules": [{"preset_id": "addon:rule"}],
        "simulator_rules": [{"preset_id": "addon:simulator"}],
    }
    reviewer = SimpleNamespace(
        mw=SimpleNamespace(
            col=SimpleNamespace(
                _backend=Backend(),
                get_config=lambda _key: overlay,
                decks=SimpleNamespace(
                    all_config=lambda: [
                        {
                            "id": 123,
                            "rwkvReviewFirstReviewElapsedFromCardCreation": False,
                        },
                        {
                            "id": 456,
                            "rwkvReviewFirstReviewElapsedFromCardCreation": True,
                        },
                    ]
                ),
            )
        )
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda _reviewer: True,
    )

    fingerprint = rwkv_scheduler._rwkv_historical_review_fingerprint(
        reviewer,
        ignored_review_ids=(1_000, 3_000),
        expected_identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="a" * 64,
        ),
    )

    assert fingerprint == rwkv_scheduler._RwkvHistoricalReviewFingerprint(
        identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="a" * 64,
        ),
        active_ignored_review_ids=(1_000,),
        queried_review_count=2,
        history_is_valid=True,
    )
    assert calls == [
        {
            "ignored_review_ids": (1_000, 3_000),
            "dynamic_preset_replay": True,
            "stable_preset_ids": {
                preset_id: _expected_preset_hash(preset_id)
                for preset_id in (
                    "addon:current",
                    "addon:rule",
                    "addon:simulator",
                )
            },
            "first_review_uses_creation_by_config_id": {123: True, 456: True},
            "expected_identity": scheduler_pb2.RwkvHistoricalReviewIdentity(
                last_review_id=2_000,
                review_count=2,
                history_hash="a" * 64,
            ),
        }
    ]


def test_rwkv_state_cache_uses_matching_rust_history_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected = cast(Any, object())
    validation_calls: list[dict[str, object]] = []
    identity = rwkv_scheduler._RwkvHistoryPrefixIdentity(
        last_review_id=2_000,
        review_count=2,
        history_hash="b" * 64,
    )

    def validate_history(
        *_args: object,
        **kwargs: object,
    ) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
        validation_calls.append(kwargs)
        return rwkv_scheduler._RwkvHistoricalReviewFingerprint(
            identity=identity,
            active_ignored_review_ids=(1_000,),
            queried_review_count=2,
            history_is_valid=True,
        )

    monkeypatch.setattr(
        review_history,
        "_rwkv_historical_review_fingerprint",
        validate_history,
    )
    monkeypatch.setattr(
        models,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        cache_read,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: expected,
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, object()),
        cache_dir=tmp_path,
        metadata={
            "lastReviewId": identity.last_review_id,
            "reviewCount": identity.review_count,
            "historyHash": identity.history_hash,
            "replayKey": "replay-key",
        },
        ignored_review_ids=(1_000,),
    )

    assert stored is expected
    assert validation_calls == [
        {
            "ignored_review_ids": (1_000,),
            "expected_identity": identity,
        }
    ]


def test_rwkv_state_cache_rejects_mismatched_rust_history_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        review_history,
        "_rwkv_historical_review_fingerprint",
        lambda *_args, **_kwargs: rwkv_scheduler._RwkvHistoricalReviewFingerprint(
            identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
                last_review_id=2_000,
                review_count=2,
                history_hash="b" * 64,
            ),
            active_ignored_review_ids=(),
            queried_review_count=2,
            history_is_valid=False,
        ),
    )
    monkeypatch.setattr(
        models,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        cache_read,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: pytest.fail(
            "mismatched fingerprint must not restore the cache"
        ),
    )

    assert (
        rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
            SimpleNamespace(),
            backend=cast(Any, object()),
            cache_dir=tmp_path,
            metadata={
                "lastReviewId": 2_000,
                "reviewCount": 2,
                "historyHash": "c" * 64,
                "replayKey": "replay-key",
            },
            ignored_review_ids=(),
        )
        is None
    )


class _SpeculativeRestoreBackend:
    def __init__(self) -> None:
        self.restored_targets: list[tuple[object, ...]] = []
        self.reset_count = 0
        self.restore_started = threading.Event()

    def supports_delta_state_store(self) -> bool:
        return True

    def has_resident_state(self) -> bool:
        return False

    def restore_state_cache_checkpoint(self, *target: object) -> None:
        self.restored_targets.append(target)
        self.restore_started.set()

    def reset_cache_snapshot(self) -> None:
        self.reset_count += 1


def _speculative_restore_metadata(history_hash: str) -> dict[str, object]:
    return {
        "lastReviewId": 2_000,
        "reviewCount": 2,
        "historyHash": history_hash,
        "replayKey": "replay-key",
        "storage": rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND,
        "storeGeneration": "generation-1",
        "snapshotSegmentId": 7,
    }


def _speculative_restore_fingerprint(
    history_is_valid: bool,
) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
    return rwkv_scheduler._RwkvHistoricalReviewFingerprint(
        identity=rwkv_scheduler._RwkvHistoryPrefixIdentity(
            last_review_id=2_000,
            review_count=2,
            history_hash="b" * 64,
        ),
        active_ignored_review_ids=(),
        queried_review_count=2,
        history_is_valid=history_is_valid,
    )


def test_rwkv_state_cache_restores_store_segment_while_validating_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend = _SpeculativeRestoreBackend()
    store_path = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE

    def validate_history(
        *_args: object,
        **_kwargs: object,
    ) -> rwkv_scheduler._RwkvHistoricalReviewFingerprint:
        # The segment restore runs while the history is still being checked.
        assert backend.restore_started.wait(timeout=5)
        return _speculative_restore_fingerprint(history_is_valid=True)

    monkeypatch.setattr(
        review_history, "_rwkv_historical_review_fingerprint", validate_history
    )
    monkeypatch.setattr(
        models,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )
    monkeypatch.setattr(
        cache_read,
        "_read_unchanged_rwkv_state_cache_binary",
        lambda *_args, **_kwargs: rwkv_scheduler.RwkvStoredStateCache(
            metadata={},
            snapshot=None,
            history=cast(Any, object()),
            state_store_path=store_path,
            state_store_generation="generation-1",
            state_store_segment_id=7,
        ),
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, backend),
        cache_dir=tmp_path,
        metadata=_speculative_restore_metadata("b" * 64),
        ignored_review_ids=(),
    )

    assert stored is not None
    assert stored.state_store_restored
    assert backend.restored_targets == [(store_path, "generation-1", 7)]
    assert backend.reset_count == 0


def test_rwkv_state_cache_resets_speculative_restore_after_history_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend = _SpeculativeRestoreBackend()
    monkeypatch.setattr(
        review_history,
        "_rwkv_historical_review_fingerprint",
        lambda *_args, **_kwargs: _speculative_restore_fingerprint(
            history_is_valid=False
        ),
    )
    monkeypatch.setattr(
        models,
        "_rwkv_replay_semantics_key",
        lambda *_args, **_kwargs: "replay-key",
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_from_rust_fingerprint(
        SimpleNamespace(),
        backend=cast(Any, backend),
        cache_dir=tmp_path,
        metadata=_speculative_restore_metadata("c" * 64),
        ignored_review_ids=(),
    )

    assert stored is None
    assert len(backend.restored_targets) == 1
    assert backend.reset_count == 1


def test_reviewer_rwkv_cache_adds_collection_marker_after_full_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows = [((40 * 86_400 + 100) * 1000, 1, 10, 100, 2, 1234, 1, 3, 2500)]
    collection_mod: list[int | None] = [None]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod[0],
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert "collectionMod" not in metadata

    collection_mod[0] = 12345
    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["collectionMod"] == 12345


def test_reviewer_rwkv_cache_refreshes_collection_marker_from_resident_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    collection_mod = 2
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    identity = _rwkv_resident_identity()
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    rwkv_scheduler._atomic_write(
        cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE,
        json.dumps(
            {
                "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
                "lastReviewId": identity.last_review_id,
                "reviewCount": identity.review_count,
                "historyHash": identity.history_hash,
                "replayKey": identity.replay_key,
                "collectionMod": 1,
            }
        ).encode("utf8"),
    )

    rwkv_scheduler._refresh_rwkv_state_cache_collection_mod(reviewer, identity)

    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["collectionMod"] == collection_mod


def test_reviewer_rwkv_cache_rebuilds_when_cached_prefix_contents_change(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (second_review, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    collection_mod = [12345]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_modified",
        lambda _reviewer: collection_mod[0],
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    rows[0] = (first_review, 1, 10, 100, 1, 1234, 0, 3, 2500)
    collection_mod[0] += 1
    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert rebuilt_runtime.reviewed == [(1, 1), (1, 3)]


def test_reviewer_rwkv_cache_rebuilds_when_replay_semantics_change(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    card_id = first_review - 3 * 86_400 * 1000
    global_setting = False
    rows = [(first_review, card_id, 10, 100, 2, 1234, 0, 3, 2500)]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    set_reviewer_backend(RwkvStatefulReviewerBackend(_CacheRuntime()))
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=rows,
    )
    reviewer.mw.col.get_config = lambda key: (
        global_setting if key == "rwkvDynamicPresetReplay" else None
    )
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    global_setting = True
    rebuilt_runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(rebuilt_runtime))

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert rebuilt_runtime.reviewed == [(card_id, 2)]
    assert rebuilt_runtime.answered_inputs[0].current_elapsed_seconds == -1


@pytest.mark.parametrize(
    "next_mode",
    [
        "f32",
        "cards_int4_notes_int8",
        "compact_cards_int8",
        "compact_lowrank_int8",
        "compact_lowrank",
    ],
)
def test_reviewer_rwkv_precision_change_replays_history_instead_of_upcasting(
    monkeypatch, tmp_path, next_mode
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 0, 3, 2500),
        (first_review + 86_400_000, 1, 10, 100, 3, 2345, 2, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    backend = RwkvStatefulReviewerBackend(_CacheRuntime())
    backend.state_precision = "int8"
    set_reviewer_backend(backend)
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True

    runtime = _CacheRuntime()
    backend = RwkvStatefulReviewerBackend(runtime)
    backend.state_precision = next_mode
    set_reviewer_backend(backend)
    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 3)]


def test_rwkv_precision_saved_choice_waits_for_profile_reopen(monkeypatch):
    class Backend:
        state_precision = "int8"

    monkeypatch.setattr("aqt.rwkv_srs_benchmark.EmbeddedRwkvReviewerBackend", Backend)
    backend = Backend()
    set_reviewer_backend(backend)
    mw = SimpleNamespace(pm=SimpleNamespace(profile={"rwkvStatePrecision": "f32"}))
    monkeypatch.setattr("aqt.mw", mw)
    assert rwkv_scheduler._rwkv_state_precision() == "int8"
    rwkv_scheduler.begin_rwkv_state_cache_startup(mw)
    assert runtime_state._reviewer_backend is None
    assert rwkv_scheduler._rwkv_state_precision() == "f32"


def test_historical_rwkv_review_inputs_keeps_collection_scope_for_count(
    monkeypatch,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    second_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 0, 3, 2500),
        (second_review, 2, 20, 200, 3, 2345, 0, 5, 2400),
    ]
    count_calls: list[tuple[int, int | None]] = []

    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda reviewer: SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400),
    )
    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_rows",
        lambda reviewer, *, after_review_id=None, deck_id=None, card_ids=None, exclude_new=False: (
            rows
        ),
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        presets,
        "_historical_deck_config_ids_by_card",
        lambda reviewer, rows, deck_configs_by_deck_id=None: {1: 1000, 2: 2000},
    )
    monkeypatch.setattr(
        presets,
        "_resolved_fsrs_preset_ids",
        lambda reviewer, card_ids: {},
    )
    monkeypatch.setattr(
        settings,
        "_deck_config_for_deck_id",
        lambda reviewer, deck_id: {"id": deck_id * 10},
    )

    def count_through(
        reviewer: object,
        last_review_id: int,
        *,
        deck_id: int | None = None,
    ) -> int:
        count_calls.append((last_review_id, deck_id))
        return 2

    monkeypatch.setattr(
        review_history,
        "_historical_rwkv_review_count_through",
        count_through,
    )

    history = rwkv_scheduler._historical_rwkv_review_inputs(SimpleNamespace())

    assert count_calls == []
    assert history.deck_id is None
    assert history.review_count == 2
    assert [review.identity.preset_id for review in history.reviews] == [1000, 2000]


def test_historical_rwkv_review_inputs_skips_full_scan_when_cache_is_current(
    monkeypatch,
) -> None:
    queries: list[tuple[str, tuple[object, ...]]] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            queries.append((sql, args))
            return []

    monkeypatch.setattr(
        common,
        "_timing_today",
        lambda reviewer: pytest.fail("unchanged history should return before timing"),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    history = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        after_review_id=1234,
        previous_review_id_by_card={1: 1234},
        previous_interval_days_by_card={1: 10},
        review_count_by_card={1: 3, 2: 2},
    )

    assert len(queries) == 1
    sql, args = queries[0]
    assert "r.id > ?" in sql
    assert args == (1234,)
    assert history.reviews == []
    assert history.review_ids == []
    assert history.last_review_id == 1234
    assert history.review_count == 5


def test_historical_rwkv_review_rows_do_not_repeat_note_payloads() -> None:
    captured_sql: list[str] = []

    class DB:
        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            captured_sql.append(sql)
            return []

    reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

    assert rwkv_scheduler._historical_rwkv_review_rows(reviewer) == []

    sql = captured_sql[0].lower()
    assert "join cards" in sql
    assert "join notes" not in sql
    assert "n.tags" not in sql
    assert "n.flds" not in sql
    assert "case when c.odid != 0 then c.odid else c.did end" in sql


def test_historical_rwkv_review_rows_limits_reset_scan_to_requested_cards() -> None:
    captured_sql: list[str] = []
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
create table cards (id integer, nid integer, did integer, odid integer, data text default '');
create table config (key text primary key, val blob);
create table revlog (
  id integer, cid integer, ease integer, time integer,
  type integer, ivl integer, factor integer
);
insert into cards (id, nid, did, odid) values (1, 10, 100, 0), (2, 20, 100, 0), (3, 30, 100, 0);
insert into revlog values
  (10, 1, 3, 1000, 1, 5, 2500),
  (15, 3, 3, 1000, 1, 5, 2500),
  (20, 1, 0, 0, 4, 0, 0),
  (25, 2, 3, 1000, 1, 5, 2500),
  (30, 1, 3, 1000, 0, 1, 2500),
  (40, 2, 0, 0, 4, 0, 0),
  (50, 2, 3, 1000, 0, 1, 2500);
"""
        )

        class DB:
            def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
                captured_sql.append(sql)
                return connection.execute(sql, args).fetchall()

        reviewer = SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(db=DB())))

        rows = rwkv_scheduler._historical_rwkv_review_rows(reviewer, card_ids=[1, 3])
        unrestricted_rows = rwkv_scheduler._historical_rwkv_review_rows(reviewer)

        assert rows == [
            (15, 3, 30, 100, 3, 1000, 1, 5, 2500),
            (30, 1, 10, 100, 3, 1000, 0, 1, 2500),
        ]
        assert unrestricted_rows == [
            *rows,
            (50, 2, 20, 100, 3, 1000, 0, 1, 2500),
        ]
        reset_subquery = captured_sql[0].split("left join (")[1].split(") resets")[0]
        assert "where cid in (1,3)" in reset_subquery
        assert "and type = 4 and ease = 0 and factor = 0" in reset_subquery
        unrestricted_reset_subquery = (
            captured_sql[1].split("left join (")[1].split(") resets")[0]
        )
        assert (
            "where type = 4 and ease = 0 and factor = 0" in unrestricted_reset_subquery
        )

        # Card 1's reset (20) precedes the boundary but must still apply.
        appended_rows = rwkv_scheduler._historical_rwkv_review_rows(
            reviewer, after_review_id=25
        )
        assert appended_rows == [
            (30, 1, 10, 100, 3, 1000, 0, 1, 2500),
            (50, 2, 20, 100, 3, 1000, 0, 1, 2500),
        ]
        appended_reset_subquery = (
            captured_sql[2].split("left join (")[1].split(") resets")[0]
        )
        assert (
            "where cid in (select cid from revlog where id > ?1) and type = 4"
            in appended_reset_subquery
        )
        assert rwkv_scheduler._historical_rwkv_review_rows(
            reviewer, after_review_id=25, card_ids=[2]
        ) == [(50, 2, 20, 100, 3, 1000, 0, 1, 2500)]
    finally:
        connection.close()


def test_addons_can_import_shared_rwkv_types_from_the_scheduler() -> None:
    from aqt import rwkv_types

    assert rwkv_scheduler.RwkvReviewRuntime is rwkv_types.RwkvReviewRuntime
    assert rwkv_scheduler.RwkvReviewerBackend is rwkv_types.RwkvReviewerBackend
    assert rwkv_scheduler.RwkvRecallPoint is rwkv_types.RwkvRecallPoint
    assert rwkv_scheduler.RwkvReviewTransition is rwkv_types.RwkvReviewTransition
    assert rwkv_scheduler.RwkvReviewRollbackFrame is rwkv_types.RwkvReviewRollbackFrame
    assert (
        rwkv_scheduler.RwkvReviewerStateSnapshot is rwkv_types.RwkvReviewerStateSnapshot
    )


def test_historical_rwkv_review_count_includes_child_decks() -> None:
    def count(*, last_review_id: int, deck_ids: list[int]) -> int:
        assert last_review_id == 1234
        assert deck_ids == [100, 101]
        return 2

    col = SimpleNamespace(
        _backend=SimpleNamespace(rwkv_historical_review_count=count),
        decks=SimpleNamespace(deck_and_child_ids=lambda did: [did, 101]),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    assert (
        rwkv_scheduler._historical_rwkv_review_count_through(
            reviewer, 1234, deck_id=100
        )
        == 2
    )


def test_rwkv_state_cache_refuses_to_persist_deck_scoped_history(
    tmp_path,
    caplog,
) -> None:
    review_id = (40 * 86_400 + 100) * 1000
    reviewer = _rwkv_cache_reviewer(
        profile_folder=tmp_path,
        rows=[(review_id, 1, 10, 100, 2, 1234, 1, 3, 2500)],
    )
    history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer, deck_id=100)

    with caplog.at_level("WARNING", logger="aqt.rwkv_scheduler"):
        rwkv_scheduler._save_reviewer_backend_cache(reviewer, history)
        rwkv_scheduler._append_rwkv_state_cache_deltas(
            reviewer,
            history,
            snapshot_review_id=history.last_review_id,
        )

    cache_dir = tmp_path / "rwkv-state-cache"
    assert not (cache_dir / "snapshot-v1.bin").exists()
    assert not (cache_dir / "deltas-v1.log").exists()
    assert (
        "refusing to save scoped RWKV state cache history: deck_id=100" in caplog.text
    )
    assert (
        "refusing to append deltas scoped RWKV state cache history: deck_id=100"
        in caplog.text
    )


def test_rwkv_delta_writer_batches_small_records(
    monkeypatch,
    tmp_path,
) -> None:
    class RecordingAppendFile:
        def __init__(self) -> None:
            self.writes: list[bytes] = []
            self.flushed = False

        def write(self, data: bytes | bytearray) -> int:
            self.writes.append(bytes(data))
            return len(data)

        def flush(self) -> None:
            self.flushed = True

        def fileno(self) -> int:
            return -1

        def __enter__(self) -> "RecordingAppendFile":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    class RecordingAppendPath:
        def __init__(self) -> None:
            self.file = RecordingAppendFile()

        def exists(self) -> bool:
            return False

        def stat(self) -> SimpleNamespace:
            return SimpleNamespace(st_size=0)

        def open(self, mode: str) -> RecordingAppendFile:
            assert mode == "ab"
            return self.file

    fsynced: list[int] = []
    monkeypatch.setattr(
        rwkv_scheduler.os,
        "fsync",
        lambda fileno: fsynced.append(fileno),
    )
    monkeypatch.setattr(
        constants,
        "_RWKV_STATE_CACHE_DELTA_WRITE_BUFFER_SIZE",
        1024 * 1024,
    )

    review_ids = [100, 200, 300]
    reviews = [
        _rwkv_review_input(card_id=card_id, note_id=card_id + 1000)
        for card_id in (1, 2, 3)
    ]
    path = RecordingAppendPath()

    rwkv_scheduler._append_rwkv_delta_records(cast(Any, path), review_ids, reviews)

    assert len(path.file.writes) == 1
    assert path.file.flushed
    assert fsynced == [-1]
    delta_path = tmp_path / "deltas-v1.log"
    delta_path.write_bytes(path.file.writes[0])
    assert rwkv_scheduler._read_rwkv_delta_records(
        delta_path,
        after_review_id=0,
        until_review_id=300,
    ) == list(zip(review_ids, reviews))


def test_reviewer_rwkv_warmup_preserves_rated_manual_review_state(
    monkeypatch,
    tmp_path,
) -> None:
    first_review = (40 * 86_400 + 100) * 1000
    manual_review = (41 * 86_400 + 3_700) * 1000
    rows = [
        (first_review, 1, 10, 100, 2, 1234, 1, 3, 2500),
        (manual_review, 1, 10, 100, 1, 2345, 4, 5, 2400),
    ]
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )

    runtime = _CacheRuntime()
    set_reviewer_backend(RwkvStatefulReviewerBackend(runtime))
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=rows)

    assert rwkv_scheduler._warm_up_reviewer_backend(reviewer) is True
    assert runtime.reviewed == [(1, 2), (1, 1)]
    manual_input = runtime.answered_inputs[1]
    assert manual_input.card_type == int(rwkv_scheduler.RwkvReviewState.MANUAL)
    assert manual_input.card_queue == int(rwkv_scheduler.QUEUE_TYPE_REV)
    assert manual_input.current_state_kind == "normal"
    assert manual_input.current_normal_state_kind == "review"
    assert manual_input.current_elapsed_seconds == 90_000
    assert [
        (review_id, prediction, source)
        for review_id, prediction, source, *_ in reviewer.mw.col.rwkv_retrievability_rows
    ] == []
