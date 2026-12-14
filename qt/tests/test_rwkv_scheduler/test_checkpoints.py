# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import (
    cache_io,
    cache_metadata,
    cache_read,
    replay,
    review_history,
    settings,
)
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvReviewInput,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
    set_reviewer_backend,
)

from .reviewers import (
    _assert_rwkv_checkpoint_history_matches,
    _rwkv_cache_reviewer,
    _rwkv_checkpoint_test_history,
    _rwkv_reviewer,
)


def test_rwkv_state_cache_keeps_only_eight_day_recovery_checkpoint() -> None:
    review_ids = [(day * 86_400 + 100) * 1000 for day in (0, 8, 12, 14, 15, 16)]

    assert rwkv_scheduler._rwkv_recovery_checkpoint_review_counts(review_ids) == [2]


def test_historical_rwkv_inputs_prepare_checkpoint_without_rehashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review_ids = [(day * 86_400 + 100) * 1000 for day in (0, 8, 16)]
    reviewer = _rwkv_reviewer(
        historical_review_rows=[
            (review_id, 1, 10, 100, 3, 1234, 1, 3, 2500) for review_id in review_ids
        ],
    )
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        review_history,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )
    monkeypatch.setattr(replay, "_rwkv_history_hash_after_review", count_hashes)

    history = rwkv_scheduler._historical_rwkv_review_inputs(
        reviewer,
        prepare_recovery_checkpoint=True,
    )
    checkpoint = history.prepared_checkpoint_histories[2]
    cursor = rwkv_scheduler._RwkvCheckpointHistoryCursor(history)

    assert cursor.advance(2) == checkpoint
    final = cursor.advance(3)
    assert hashed_review_ids == review_ids
    assert checkpoint.last_review_id == review_ids[1]
    assert checkpoint.review_count == 2
    assert final.last_review_id == history.last_review_id
    assert final.review_count == history.review_count
    assert final.history_hash == history.history_hash


def test_checkpoint_continues_from_prepared_maps_without_changing_them() -> None:
    history = replace(_rwkv_checkpoint_test_history(5), deck_id=42)
    prepared = replace(rwkv_scheduler._rwkv_history_prefix(history, 2), deck_id=42)
    history = replace(history, prepared_checkpoint_histories={2: prepared})
    cursor = cache_io._RwkvCheckpointHistoryCursor(history)

    assert cursor.advance(2) is prepared
    extended = cursor.advance(4)

    _assert_rwkv_checkpoint_history_matches(prepared, _rwkv_checkpoint_test_history(2))
    _assert_rwkv_checkpoint_history_matches(extended, _rwkv_checkpoint_test_history(4))
    assert extended.deck_id == 42
    with pytest.raises(ValueError, match="review count"):
        cursor.advance(4)


def test_checkpoint_snapshots_own_their_maps_and_only_count_supplied_rows() -> None:
    history = replace(
        _rwkv_checkpoint_test_history(5), deck_id=42, ignored_review_ids=(17,)
    )
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    # A validated suffix still carries final metadata for the whole history.
    standalone = rwkv_scheduler._rwkv_history_prefix(suffix, 3)
    assert standalone.review_count == 3
    assert standalone.review_count_by_card == {1: 2, 2: 1}
    assert standalone.deck_id is None
    assert standalone.ignored_review_ids == (17,)

    prefixes = rwkv_scheduler._rwkv_history_with_suffix_prefixes(base, suffix, [3, 1])
    assert prefixes[1].review_count_by_card == {1: 2, 2: 1}
    assert prefixes[3].review_count_by_card == {1: 3, 2: 2}
    prefixes[1].previous_interval_days_by_card.clear()
    prefixes[1].previous_review_id_by_card.clear()
    prefixes[1].review_count_by_card.clear()
    _assert_rwkv_checkpoint_history_matches(prefixes[3], history)
    _assert_rwkv_checkpoint_history_matches(base, _rwkv_checkpoint_test_history(2))


def test_suffix_checkpoint_keeps_the_previous_interval_when_one_is_missing() -> None:
    history = _rwkv_checkpoint_test_history(4)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    suffix = replace(
        suffix,
        reviews=[replace(suffix.reviews[0], interval_days=None), suffix.reviews[1]],
    )
    snapshot = rwkv_scheduler._rwkv_history_with_suffix_prefix(base, suffix, 1)
    cursor = rwkv_scheduler._RwkvCheckpointHistoryCursor(suffix, base_history=base)

    assert snapshot.previous_interval_days_by_card == {1: 1, 2: 2}
    assert snapshot.previous_review_id_by_card == {1: 3000, 2: 2000}
    assert snapshot.review_count_by_card == {1: 2, 2: 1}
    assert cursor.advance(1) == snapshot


@pytest.mark.parametrize("mismatch", ["key", "ignored reviews"])
def test_suffix_and_writer_require_matching_replay_history(mismatch: str) -> None:
    history = _rwkv_checkpoint_test_history(3)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    if mismatch == "key":
        suffix = replace(suffix, replay_key="different")
    else:
        suffix = replace(suffix, ignored_review_ids=(17,))

    with pytest.raises(ValueError, match="different"):
        rwkv_scheduler._rwkv_history_with_suffix_prefix(base, suffix, 1)
    with pytest.raises(ValueError, match="different"):
        rwkv_scheduler._RwkvCheckpointHistoryCursor(suffix, base_history=base)


def test_rwkv_checkpoint_prefixes_are_built_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        replay,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    prefixes = rwkv_scheduler._rwkv_history_prefixes(history, [2, 4, 2])

    assert hashed_review_ids == history.review_ids[:4]
    assert list(prefixes) == [2, 4]
    _assert_rwkv_checkpoint_history_matches(
        prefixes[2],
        _rwkv_checkpoint_test_history(2),
    )
    _assert_rwkv_checkpoint_history_matches(
        prefixes[4],
        _rwkv_checkpoint_test_history(4),
    )


def test_rwkv_checkpoint_suffix_prefixes_are_built_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        replay,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    prefixes = rwkv_scheduler._rwkv_history_with_suffix_prefixes(
        base,
        suffix,
        [1, 3],
    )

    assert hashed_review_ids == history.review_ids[2:]
    _assert_rwkv_checkpoint_history_matches(
        prefixes[1],
        _rwkv_checkpoint_test_history(3),
    )
    _assert_rwkv_checkpoint_history_matches(prefixes[3], history)


def test_rwkv_checkpoint_writer_builds_histories_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []
    written_histories: list[RwkvHistoricalReviewInputs] = []
    history_map_ids: list[tuple[int, int, int]] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    def write_checkpoint(
        reviewer: object,
        context: object,
        checkpoint_history: RwkvHistoricalReviewInputs,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> rwkv_scheduler._RwkvStateCacheCheckpointEntry:
        history_map_ids.append(
            (
                id(checkpoint_history.previous_review_id_by_card),
                id(checkpoint_history.previous_interval_days_by_card),
                id(checkpoint_history.review_count_by_card),
            )
        )
        written_histories.append(
            replace(
                checkpoint_history,
                previous_review_id_by_card=dict(
                    checkpoint_history.previous_review_id_by_card
                ),
                previous_interval_days_by_card=dict(
                    checkpoint_history.previous_interval_days_by_card
                ),
                review_count_by_card=dict(checkpoint_history.review_count_by_card),
            )
        )
        return rwkv_scheduler._rwkv_state_cache_checkpoint_entry(checkpoint_history)

    monkeypatch.setattr(
        replay,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )
    monkeypatch.setattr(
        cache_io,
        "_rwkv_state_cache_write_context",
        lambda reviewer: object(),
    )
    monkeypatch.setattr(
        cache_io,
        "_write_rwkv_state_cache_checkpoint",
        write_checkpoint,
    )
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        history,
        [2, 4],
    )
    snapshot = RwkvBackendCacheSnapshot({}, {}, {}, {}, None, None)

    assert hashed_review_ids == []
    writer(2, snapshot)
    assert hashed_review_ids == history.review_ids[:2]
    writer(4, snapshot)

    assert hashed_review_ids == history.review_ids[:4]
    assert history_map_ids[0] == history_map_ids[1]
    _assert_rwkv_checkpoint_history_matches(
        written_histories[0],
        _rwkv_checkpoint_test_history(2),
    )
    _assert_rwkv_checkpoint_history_matches(
        written_histories[1],
        _rwkv_checkpoint_test_history(4),
    )


def test_rwkv_checkpoint_writer_extends_base_history_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    base = rwkv_scheduler._rwkv_history_prefix(history, 2)
    suffix = rwkv_scheduler._rwkv_validated_history_suffix(history, base)
    written_histories: list[RwkvHistoricalReviewInputs] = []

    def write_checkpoint(
        reviewer: object,
        context: object,
        checkpoint_history: RwkvHistoricalReviewInputs,
        snapshot: RwkvBackendCacheSnapshot,
    ) -> rwkv_scheduler._RwkvStateCacheCheckpointEntry:
        written_histories.append(
            replace(
                checkpoint_history,
                previous_review_id_by_card=dict(
                    checkpoint_history.previous_review_id_by_card
                ),
                previous_interval_days_by_card=dict(
                    checkpoint_history.previous_interval_days_by_card
                ),
                review_count_by_card=dict(checkpoint_history.review_count_by_card),
            )
        )
        return rwkv_scheduler._rwkv_state_cache_checkpoint_entry(checkpoint_history)

    monkeypatch.setattr(
        cache_io,
        "_rwkv_state_cache_write_context",
        lambda reviewer: object(),
    )
    monkeypatch.setattr(
        cache_io,
        "_write_rwkv_state_cache_checkpoint",
        write_checkpoint,
    )
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        suffix,
        [1, 3],
        base_history=base,
    )
    snapshot = RwkvBackendCacheSnapshot({}, {}, {}, {}, None, None)

    writer(1, snapshot)
    writer(3, snapshot)

    _assert_rwkv_checkpoint_history_matches(
        written_histories[0],
        _rwkv_checkpoint_test_history(3),
    )
    _assert_rwkv_checkpoint_history_matches(written_histories[1], history)


def test_rwkv_checkpoint_writer_without_endpoints_does_not_copy_base_history() -> None:
    history = _rwkv_checkpoint_test_history(3)
    writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        SimpleNamespace(),
        history,
        [],
        base_history=replace(history, replay_key="different"),
    )

    assert writer.context is None
    assert writer.entries == []


def test_rwkv_history_prefix_identities_are_hashed_in_one_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _rwkv_checkpoint_test_history(5)
    hash_review = rwkv_scheduler._rwkv_history_hash_after_review
    hashed_review_ids: list[int] = []

    def count_hashes(
        previous_hash: str,
        review_id: int,
        review: RwkvReviewInput,
    ) -> str:
        hashed_review_ids.append(review_id)
        return hash_review(previous_hash, review_id, review)

    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_history_hash_after_review",
        count_hashes,
    )

    identities = rwkv_scheduler._rwkv_history_prefix_identities(
        history,
        [history.review_ids[0], history.review_ids[2], history.review_ids[-1]],
    )

    assert hashed_review_ids == history.review_ids[:3]
    assert identities[history.review_ids[0]].review_count == 1
    assert identities[history.review_ids[2]].review_count == 3
    assert identities[history.review_ids[-1]] == (
        history.last_review_id,
        history.review_count,
        history.history_hash,
    )


def test_rwkv_state_cache_save_computes_shared_metadata_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_histories = rwkv_scheduler._rwkv_history_prefixes(
        history,
        [1, 2],
    )
    snapshot = RwkvBackendCacheSnapshot(
        card_states={},
        note_states={},
        deck_states={},
        preset_states={},
        global_state=None,
        runtime_state=b"runtime",
    )

    class Backend:
        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            return snapshot

    calls = {"collection": 0, "model": 0, "dynamic": 0}

    def collection_key(_reviewer: object) -> dict[str, object]:
        calls["collection"] += 1
        return {"collection": "test"}

    def model_key() -> dict[str, object]:
        calls["model"] += 1
        return {"model": "test"}

    def dynamic_replay(_reviewer: object) -> bool:
        calls["dynamic"] += 1
        return False

    set_reviewer_backend(cast(Any, Backend()))
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_collection_cache_key",
        collection_key,
    )
    monkeypatch.setattr(cache_metadata, "_rwkv_model_cache_key", model_key)
    monkeypatch.setattr(
        settings,
        "_rwkv_dynamic_preset_replay_enabled_for_collection",
        dynamic_replay,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    checkpoint_writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        reviewer,
        history,
        [1, 2],
    )
    for review_count in (1, 2):
        checkpoint_writer(
            review_count,
            snapshot,
        )
    cache_dir = tmp_path / "rwkv-state-cache"
    assert all(
        (
            cache_dir
            / f"checkpoint-v1-{checkpoint_histories[review_count].last_review_id}.bin"
        ).exists()
        for review_count in (1, 2)
    )
    for filename in rwkv_scheduler._RWKV_STATE_CACHE_LEGACY_DATA_FILES:
        (cache_dir / filename).write_bytes(b"legacy")

    rwkv_scheduler._save_reviewer_backend_cache(
        reviewer,
        history,
        checkpoint_entries=checkpoint_writer.entries,
        write_context=checkpoint_writer.context,
    )

    assert calls == {"collection": 1, "model": 1, "dynamic": 1}
    assert (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).exists()
    assert all(
        not (cache_dir / filename).exists()
        for filename in rwkv_scheduler._RWKV_STATE_CACHE_LEGACY_DATA_FILES
    )


def test_rwkv_delta_store_full_checkpoint_starts_new_parent_chain(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    store_path = cache_dir / "state.sqlite3"
    store_path.write_bytes(b"existing-store")
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_histories = rwkv_scheduler._rwkv_history_prefixes(history, [1, 3])
    calls: list[tuple[Path, str, int | None, int, bool]] = []

    def write_checkpoint(
        path: Path,
        generation: str,
        parent_segment_id: int | None,
        last_review_id: int,
        _review_count: int,
        _history_hash: str,
        _replay_key: str,
        _previous_review_ids: bytes,
        _previous_intervals: bytes,
        _review_counts: bytes,
        full: bool,
        durable: bool,
    ) -> int:
        assert durable is True
        calls.append((path, generation, parent_segment_id, last_review_id, full))
        with path.open("ab") as file:
            file.write(b"segment")
        return len(calls)

    checkpoint_writer = rwkv_scheduler._RwkvStateCacheCheckpointWriter(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        history,
        [1, 3],
        full_review_counts=[1],
        state_store_path=store_path,
        state_store_generation="generation",
        parent_segment_id=99,
    )
    checkpoint_writer.write_runtime_checkpoint(
        1,
        write_checkpoint,
    )
    checkpoint_writer.write_runtime_checkpoint(
        3,
        write_checkpoint,
    )

    assert calls[0][2:] == (
        None,
        checkpoint_histories[1].last_review_id,
        True,
    )
    assert calls[1][2:] == (
        1,
        checkpoint_histories[3].last_review_id,
        False,
    )
    assert calls[0][0] == calls[1][0]
    assert calls[0][1] == calls[1][1]
    assert [entry["segmentId"] for entry in checkpoint_writer.entries] == [1, 2]
    assert checkpoint_writer.context is not None
    assert checkpoint_writer.context.state_store_head_segment_id == 2


def test_rwkv_delta_store_reuses_final_checkpoint_as_snapshot(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    temporary_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_TEMP_FILE
    temporary_store.write_bytes(b"delta-store")
    live_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    live_store.write_bytes(b"old-store")
    sidecars = [
        Path(f"{live_store}{suffix}") for suffix in ("-journal", "-wal", "-shm")
    ]
    for sidecar in sidecars:
        sidecar.write_bytes(b"stale-sidecar")
    history = _rwkv_checkpoint_test_history(3)
    checkpoint_history = rwkv_scheduler._rwkv_history_prefix(history, 1)
    context = rwkv_scheduler._RwkvStateCacheWriteContext(
        cache_dir=cache_dir,
        metadata_base={
            "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
            "presetReplaySemantics": (
                rwkv_scheduler._RWKV_PRESET_REPLAY_SEMANTICS_VERSION
            ),
            "collection": {"test": True},
            "model": {"test": True},
            "dynamicPresetReplay": False,
        },
        state_store_path=temporary_store,
        state_store_generation="generation",
        state_store_temporary=True,
        state_store_head_segment_id=2,
    )

    finished_checkpoint_writes = False

    class Backend:
        def write_state_cache_checkpoint(
            self, *_args: object, **_kwargs: object
        ) -> int:
            raise AssertionError("the final checkpoint must be reused")

        def finish_state_cache_checkpoints(self) -> None:
            nonlocal finished_checkpoint_writes
            finished_checkpoint_writes = True

    checkpoint_entry = rwkv_scheduler._rwkv_state_cache_checkpoint_entry(
        checkpoint_history,
        segment_id=1,
    )
    final_entry = rwkv_scheduler._rwkv_state_cache_checkpoint_entry(
        history,
        segment_id=2,
    )
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])

    rwkv_scheduler._save_reviewer_backend_state_store(
        reviewer,
        history,
        backend=cast(Any, Backend()),
        checkpoint_entries=[checkpoint_entry, final_entry],
        context=context,
    )

    live_store = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    assert finished_checkpoint_writes
    assert live_store.read_bytes() == b"delta-store"
    assert all(not sidecar.exists() for sidecar in sidecars)
    assert not (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_SNAPSHOT_FILE).exists()
    metadata = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert metadata is not None
    assert metadata["storage"] == rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND
    assert metadata["snapshotSegmentId"] == 2
    assert metadata["checkpoints"] == [checkpoint_entry]


def test_rwkv_delta_store_prune_removes_unreachable_state_chunks(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    with sqlite3.connect(store_path) as connection:
        connection.executescript(
            f"""
            pragma user_version = {rwkv_scheduler._RWKV_STATE_CACHE_STORE_SCHEMA_VERSION};
            create table store_metadata (
              key text primary key,
              value text not null
            );
            create table segments (
              id integer primary key,
              parent_id integer
            );
            create table segment_state_chunks (
              id integer primary key,
              segment_id integer not null,
              chunk_index integer not null,
              state_delta blob not null
            );
            insert into store_metadata values ('generation', 'generation');
            insert into segments values (1, null), (2, 1), (3, null);
            insert into segment_state_chunks values
              (1, 1, 0, X'01'),
              (2, 2, 0, X'02'),
              (3, 3, 0, X'03');
            """
        )

    rwkv_scheduler._prune_rwkv_state_cache_store(
        store_path,
        "generation",
        2,
    )

    with sqlite3.connect(store_path) as connection:
        assert connection.execute("select id from segments order by id").fetchall() == [
            (1,),
            (2,),
        ]
        assert connection.execute(
            "select segment_id from segment_state_chunks order by segment_id"
        ).fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("recovered_from_checkpoint", [False, True])
def test_rwkv_restore_writes_store_segment_only_when_recovery_adopts_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recovered_from_checkpoint: bool,
) -> None:
    stored_history = _rwkv_checkpoint_test_history(2)
    current_history = _rwkv_checkpoint_test_history(4)
    pending_history = rwkv_scheduler._rwkv_validated_history_suffix(
        current_history,
        stored_history,
    )
    store_path = tmp_path / "rwkv-state-cache" / "state.sqlite3"
    store_path.parent.mkdir()
    store_path.write_bytes(b"store")

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.restored: list[tuple[Path, str, int]] = []
            self.checkpoint_writes: list[tuple[object, ...]] = []
            self.replayed: list[int] = []

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(
            self,
            path: Path,
            generation: str,
            segment_id: int,
        ) -> None:
            self.restored.append((path, generation, segment_id))

        def write_warm_up_state_checkpoint(self, *args: object) -> int:
            self.checkpoint_writes.append(args)
            return 3

        def warm_up_reviews(
            self,
            reviews: Sequence[RwkvReviewInput],
            *,
            review_ids: Sequence[int] | None = None,
            prediction_recorder: object | None = None,
            progress: object | None = None,
            snapshot_after_reviews: Sequence[int] = (),
            snapshot_recorder: Any = None,
            return_snapshot: bool = True,
        ) -> None:
            del review_ids, prediction_recorder, progress, return_snapshot
            self.replayed.append(len(reviews))
            for endpoint in snapshot_after_reviews:
                snapshot_recorder.write_runtime_checkpoint(
                    endpoint,
                    self.write_warm_up_state_checkpoint,
                )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": stored_history.last_review_id},
        snapshot=None,
        history=replace(stored_history, reviews=[], review_ids=[]),
        pending_history=pending_history,
        recovered_from_checkpoint=recovered_from_checkpoint,
        state_store_path=store_path,
        state_store_generation="generation",
        state_store_segment_id=2,
    )
    appended: list[int] = []
    saved: list[int | None] = []
    cleaned: list[tuple[Path | None, str | None, int | None]] = []
    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_uses_current_model_key",
        lambda _metadata: True,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: {},
    )
    monkeypatch.setattr(
        cache_io,
        "_append_rwkv_state_cache_deltas",
        lambda _reviewer, history, **_kwargs: appended.append(history.review_count),
    )
    monkeypatch.setattr(
        cache_io,
        "_save_reviewer_backend_cache",
        lambda _reviewer, _history, **kwargs: saved.append(
            kwargs["write_context"].state_store_head_segment_id
        ),
    )
    monkeypatch.setattr(
        cache_io,
        "_remove_unreachable_rwkv_state_cache_segments",
        lambda path, generation, segment_id, **_kwargs: cleaned.append(
            (path, generation, segment_id)
        ),
    )
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    assert identity is not None
    assert runtime.restored == [(store_path, "generation", 2)]
    assert runtime.replayed == [2]
    if recovered_from_checkpoint:
        assert len(runtime.checkpoint_writes) == 1
        # Delta child of the restored segment, adopted by the save below.
        assert runtime.checkpoint_writes[0][2] == 2
        assert runtime.checkpoint_writes[0][-2:] == (False, True)
        assert saved == [3]
        assert appended == []
        assert cleaned == []
    else:
        assert runtime.checkpoint_writes == []
        assert saved == []
        assert appended == [current_history.review_count]
        assert cleaned == [(store_path, "generation", 2)]


def test_rwkv_restore_keeps_already_restored_store_segment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    stored = rwkv_scheduler.RwkvStoredStateCache(
        metadata={"snapshotReviewId": history.last_review_id},
        snapshot=None,
        history=replace(history, reviews=[], review_ids=[]),
        pending_history=rwkv_scheduler._rwkv_empty_history_suffix(history),
        state_store_path=tmp_path / "state.sqlite3",
        state_store_generation="generation",
        state_store_segment_id=2,
        state_store_restored=True,
    )
    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache",
        lambda *_args, **_kwargs: stored,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_refresh_rwkv_state_cache_collection_mod",
        lambda _reviewer, _history: None,
    )
    backend = SimpleNamespace(
        restore_cache_snapshot=lambda _snapshot: pytest.fail("no snapshot restore"),
        warm_up=lambda _reviews: pytest.fail("no reviews to replay"),
        restore_state_cache_checkpoint=lambda *_args: pytest.fail(
            "segment was already restored"
        ),
    )

    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(Any, backend),
        is_current=lambda: True,
    )

    assert identity is not None
    assert identity.history_hash == history.history_hash
