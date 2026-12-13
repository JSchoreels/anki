# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import io
import json
import os
import sqlite3
import struct
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import cache_files, cache_io, cache_metadata, cache_read, constants
from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvReviewInput,
    RwkvReviewTransition,
    RwkvStatefulReviewerBackend,
)

from .reviewers import (
    _assert_rwkv_checkpoint_history_matches,
    _rwkv_cache_reviewer,
    _rwkv_checkpoint_test_history,
)


def _rwkv_test_state_store(path: Path, segments: dict[int, int | None]) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("pragma page_size = 4096")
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
            """
        )
        for segment_id, parent_id in segments.items():
            connection.execute(
                "insert into segments values (?, ?)",
                (segment_id, parent_id),
            )
            connection.execute(
                "insert into segment_state_chunks "
                "(segment_id, chunk_index, state_delta) values (?, 0, ?)",
                (segment_id, bytes([segment_id]) * 200_000),
            )
        connection.commit()
    finally:
        connection.close()


def test_rwkv_unreachable_store_segments_are_removed_and_compacted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    # Segments 3-5 are siblings of the manifest head (2) that nothing adopted.
    _rwkv_test_state_store(store_path, {1: None, 2: 1, 3: 2, 4: 2, 5: 2})
    monkeypatch.setattr(
        constants,
        "_RWKV_STATE_CACHE_COMPACT_MIN_FREE_BYTES",
        1,
    )
    size_before = store_path.stat().st_size
    progress_labels: list[str] = []

    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "generation",
        2,
        progress=lambda label, _value, _maximum: progress_labels.append(label),
    )

    assert store_path.stat().st_size < size_before * 0.5
    assert progress_labels == ["Compacting RWKV state cache..."]
    assert not (tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_STORE_COMPACT_FILE).exists()
    assert rwkv_scheduler._rwkv_state_cache_store_segment_chain(
        store_path,
        "generation",
        2,
    ) == [2, 1]
    with sqlite3.connect(store_path) as connection:
        assert connection.execute("pragma page_size").fetchone() == (4096,)
        assert connection.execute("pragma freelist_count").fetchone() == (0,)
        assert connection.execute(
            "select segment_id, state_delta from segment_state_chunks order by id"
        ).fetchall() == [
            (1, b"\x01" * 200_000),
            (2, b"\x02" * 200_000),
        ]

    compacted_mtime = store_path.stat().st_mtime_ns
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "generation",
        2,
        progress=lambda label, _value, _maximum: progress_labels.append(label),
    )
    assert store_path.stat().st_mtime_ns == compacted_mtime
    assert progress_labels == ["Compacting RWKV state cache..."]


def test_rwkv_unreachable_store_segment_removal_is_best_effort(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "state.sqlite3"
    _rwkv_test_state_store(store_path, {1: None, 2: 1, 3: 2})

    # A generation mismatch must leave the store untouched without raising.
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(
        store_path,
        "other-generation",
        2,
    )
    rwkv_scheduler._remove_unreachable_rwkv_state_cache_segments(None, None, None)

    with sqlite3.connect(store_path) as connection:
        assert connection.execute("select id from segments order by id").fetchall() == [
            (1,),
            (2,),
            (3,),
        ]


def test_rwkv_state_cache_connection_always_closes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    real_connect = sqlite3.connect

    class TrackingConnection:
        def __init__(self, path: Path) -> None:
            self.connection = real_connect(path)
            self.closed = False

        def __enter__(self) -> TrackingConnection:
            self.connection.__enter__()
            return self

        def __exit__(self, *args: object) -> bool:
            return bool(self.connection.__exit__(*args))

        def __getattr__(self, name: str) -> object:
            return getattr(self.connection, name)

        def close(self) -> None:
            self.closed = True
            self.connection.close()

    connections: list[TrackingConnection] = []

    def connect(path: Path) -> TrackingConnection:
        connection = TrackingConnection(path)
        connections.append(connection)
        return connection

    monkeypatch.setattr(rwkv_scheduler.sqlite3, "connect", connect)
    store_path = tmp_path / "state.sqlite3"

    with rwkv_scheduler._rwkv_state_cache_connection(store_path) as connection:
        connection.execute("create table test (value integer)")
    assert connections[-1].closed

    with pytest.raises(RuntimeError):
        with rwkv_scheduler._rwkv_state_cache_connection(store_path):
            raise RuntimeError
    assert connections[-1].closed


def test_unchanged_rwkv_delta_store_reads_effective_segment_without_history_scan(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(3)
    cache_dir = tmp_path / "rwkv-state-cache"
    cache_dir.mkdir()
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_DELTAS_FILE).write_bytes(
        rwkv_scheduler._rwkv_empty_deltas_log()
    )
    metadata: dict[str, object] = {
        "storage": rwkv_scheduler._RWKV_STATE_CACHE_STORE_KIND,
        "storeGeneration": "generation",
        "snapshotSegmentId": 2,
        "snapshotReviewId": history.last_review_id,
        "snapshotHistoryHash": history.history_hash,
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache_store_segment_history",
        lambda _path, _generation, _segment_id: replace(
            history,
            reviews=[],
            review_ids=[],
        ),
    )
    monkeypatch.setattr(
        cache_files,
        "_rwkv_state_cache_store_segment_chain",
        lambda _path, _generation, _segment_id: [2],
    )

    stored = rwkv_scheduler._read_unchanged_rwkv_state_cache_store(
        backend=cast(
            Any,
            SimpleNamespace(restore_state_cache_checkpoint=lambda *_args: None),
        ),
        cache_dir=cache_dir,
        metadata=metadata,
    )

    assert stored is not None
    assert stored.history.last_review_id == history.last_review_id
    assert stored.history.history_hash == history.history_hash
    assert stored.pending_history is not None
    assert stored.pending_history.reviews == []
    assert stored.pending_history.review_ids == []
    assert stored.state_store_segment_id == 2


def test_rwkv_delta_store_recovers_when_manifest_is_ahead_of_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    current_history = _rwkv_checkpoint_test_history(3)
    snapshot_history = rwkv_scheduler._rwkv_history_prefix(current_history, 2)
    metadata: dict[str, object] = {
        "storeGeneration": "generation",
        "snapshotSegmentId": 2,
        "snapshotReviewId": current_history.last_review_id,
        "snapshotHistoryHash": current_history.history_hash,
        "lastReviewId": current_history.last_review_id,
        "reviewCount": current_history.review_count,
        "historyHash": current_history.history_hash,
        "checkpoints": [],
    }

    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache_store_segment_history",
        lambda _path, _generation, segment_id: (
            snapshot_history
            if segment_id == 2
            else pytest.fail(f"unexpected segment: {segment_id}")
        ),
    )
    monkeypatch.setattr(
        cache_files,
        "_rwkv_state_cache_store_segment_chain",
        lambda _path, _generation, _segment_id: [2],
    )

    stored = rwkv_scheduler._read_rwkv_state_cache_store(
        _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[]),
        backend=cast(
            Any,
            SimpleNamespace(restore_state_cache_checkpoint=lambda *_args: None),
        ),
        cache_dir=tmp_path / "rwkv-state-cache",
        metadata=metadata,
        current_history=current_history,
        desired_checkpoint_review_counts=(),
        dynamic_preset_replay_enabled=False,
    )

    assert stored is not None
    assert stored.recovered_from_checkpoint is True
    assert stored.state_store_segment_id == 2
    _assert_rwkv_checkpoint_history_matches(stored.history, snapshot_history)
    assert stored.pending_history is not None
    assert stored.pending_history.review_ids == current_history.review_ids[2:]


@pytest.mark.parametrize(
    ("threshold", "manifest_matches", "epoch_current", "folded"),
    [
        (3, True, True, False),
        (2, True, True, True),
        (1, True, True, True),
        (2, True, False, True),
        (2, False, True, False),
    ],
)
def test_rwkv_delta_restore_folds_long_logs_and_preserves_only_current_calibration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    threshold: int,
    manifest_matches: bool,
    epoch_current: bool,
    folded: bool,
) -> None:
    current = _rwkv_checkpoint_test_history(5)
    snapshot = rwkv_scheduler._rwkv_history_prefix(current, 2)
    effective = rwkv_scheduler._rwkv_history_prefix(current, 4)
    cache_dir = tmp_path / rwkv_scheduler._RWKV_STATE_CACHE_DIR
    cache_dir.mkdir()
    store_path = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_STORE_FILE
    store_path.write_bytes(b"store")
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])
    base_metadata: dict[str, object] = {
        "version": rwkv_scheduler._RWKV_STATE_CACHE_VERSION,
        "presetReplaySemantics": rwkv_scheduler._RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "collection": {"test": True},
        "model": {"model": "test"},
        "dynamicPresetReplay": False,
    }
    metadata = rwkv_scheduler._rwkv_state_cache_metadata(
        reviewer,
        effective,
        snapshot_review_id=snapshot.last_review_id
        if manifest_matches
        else effective.last_review_id,
        snapshot_history_hash=snapshot.history_hash
        if manifest_matches
        else effective.history_hash,
        base_metadata=base_metadata,
        state_store_generation="generation",
        snapshot_segment_id=2,
    )
    (cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_META_FILE).write_text(
        json.dumps(metadata)
    )
    delta_path = cache_dir / rwkv_scheduler._RWKV_STATE_CACHE_DELTAS_FILE
    rwkv_scheduler._append_rwkv_delta_records(
        delta_path, current.review_ids[2:4], current.reviews[2:4]
    )
    monkeypatch.setattr(
        constants, "_RWKV_STATE_CACHE_DELTA_FOLD_REVIEW_COUNT", threshold
    )
    monkeypatch.setattr(
        cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_base",
        lambda _reviewer: base_metadata,
    )
    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_state_cache_metadata_usable",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        cache_read,
        "_read_rwkv_state_cache_store_segment_history",
        lambda *_args: snapshot,
    )
    monkeypatch.setattr(
        cache_files, "_rwkv_state_cache_store_segment_chain", lambda *_args: [2]
    )
    monkeypatch.setattr(cache_io, "_prune_rwkv_state_cache_store", lambda *_args: 0)
    rwkv_scheduler._write_rwkv_calibration_epoch(reviewer, current)
    if not epoch_current:
        (cache_dir / rwkv_scheduler._RWKV_CALIBRATION_EPOCH_FILE).unlink()
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is epoch_current

    class Runtime:
        resident_warm_up_state = True

        def __init__(self) -> None:
            self.state = list(current.reviews[:2])
            self.writes = 0

        def review(self, **_kwargs: object) -> RwkvReviewTransition:
            raise AssertionError("bulk warm-up expected")

        def restore_warm_up_state_checkpoint(self, *_args: object) -> None:
            self.state = list(current.reviews[:2])

        def write_warm_up_state_checkpoint(self, *_args: object) -> int:
            self.writes += 1
            return 2 + self.writes

        def warm_up_reviews(
            self,
            reviews: Sequence[RwkvReviewInput],
            *,
            snapshot_after_reviews: Sequence[int] = (),
            snapshot_recorder: Any = None,
            **_kwargs: object,
        ) -> None:
            for count, review in enumerate(reviews, 1):
                self.state.append(review)
                if count in snapshot_after_reviews:
                    snapshot_recorder.write_runtime_checkpoint(
                        count, self.write_warm_up_state_checkpoint
                    )

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(cast(Any, runtime))
    stored_results: list[rwkv_scheduler.RwkvStoredStateCache] = []

    def read_store(
        *_args: object, **_kwargs: object
    ) -> rwkv_scheduler.RwkvStoredStateCache:
        stored = rwkv_scheduler._read_rwkv_state_cache_store(
            reviewer,
            backend=backend,
            cache_dir=cache_dir,
            metadata=metadata,
            current_history=current,
            desired_checkpoint_review_counts=(),
            dynamic_preset_replay_enabled=False,
        )
        assert stored is not None
        stored_results.append(stored)
        return stored

    monkeypatch.setattr(cache_read, "_read_rwkv_state_cache", read_store)
    identity = rwkv_scheduler._restore_reviewer_backend_cache(
        reviewer, backend=backend, is_current=lambda: True
    )

    recovered = folded or not manifest_matches
    assert identity == rwkv_scheduler._resident_state_identity(current)
    assert runtime.state == current.reviews
    assert stored_results[0].recovered_from_checkpoint is recovered
    assert stored_results[0].folded_delta_log is folded
    updated = rwkv_scheduler._read_rwkv_state_cache_metadata(reviewer)
    assert updated is not None
    assert updated["historyHash"] == current.history_hash
    assert updated["reviewCount"] == current.review_count
    if recovered:
        assert runtime.writes == 1
        assert updated["snapshotSegmentId"] == 3
        assert delta_path.read_bytes() == rwkv_scheduler._rwkv_empty_deltas_log()
    else:
        assert runtime.writes == 0
        assert updated["snapshotSegmentId"] == 2
        assert rwkv_scheduler._read_rwkv_delta_records(
            delta_path,
            after_review_id=snapshot.last_review_id,
            until_review_id=current.last_review_id,
        ) == list(zip(current.review_ids[2:], current.reviews[2:]))
    assert rwkv_scheduler._rwkv_calibration_epoch_current(reviewer) is (
        epoch_current and (folded or not recovered)
    )


def test_rwkv_state_cache_file_replace_retries_windows_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "building.sqlite3"
    destination = tmp_path / "state.sqlite3"
    source.write_bytes(b"new")
    destination.write_bytes(b"old")
    original_replace = os.replace
    attempts = 0
    delays: list[float] = []

    def replace_after_transient_locks(source: Path, destination: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated Windows sharing violation")
        original_replace(source, destination)

    monkeypatch.setattr(rwkv_scheduler.sys, "platform", "win32")
    monkeypatch.setattr(rwkv_scheduler.os, "replace", replace_after_transient_locks)
    monkeypatch.setattr(rwkv_scheduler.time, "sleep", delays.append)

    rwkv_scheduler._replace_rwkv_state_cache_file(source, destination)

    assert attempts == 3
    assert delays == list(rwkv_scheduler._RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS[:2])
    assert destination.read_bytes() == b"new"
    assert not source.exists()


@pytest.mark.parametrize("value", [None, 0, -1, -(2**63), 2**63 - 1])
def test_rwkv_optional_integer_preserves_cache_bytes(value: int | None) -> None:
    expected = b"\0" if value is None else b"\1" + struct.pack("<q", value)
    buffer = bytearray()
    stream = io.BytesIO()
    for output in (buffer, stream):
        rwkv_scheduler._write_optional_i64(output, value)
    assert bytes(buffer) == stream.getvalue() == expected
    reader = rwkv_scheduler._RwkvBinaryReader(expected)
    assert rwkv_scheduler._read_optional_i64(reader) == value
    reader.expect_end()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, b"\0"), ("", b"\1\0\0\0\0"), ("é", b"\1\2\0\0\0\xc3\xa9")],
)
def test_rwkv_optional_string_preserves_cache_bytes(
    value: str | None, expected: bytes
) -> None:
    buffer = bytearray()
    stream = io.BytesIO()
    for output in (buffer, stream):
        rwkv_scheduler._write_optional_string(output, value)
    assert bytes(buffer) == stream.getvalue() == expected
    reader = rwkv_scheduler._RwkvBinaryReader(expected)
    assert rwkv_scheduler._read_optional_string(reader) == value
    reader.expect_end()


def test_rwkv_state_cache_stream_write_matches_binary_encoder(tmp_path: Path) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )
    metadata = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    path = tmp_path / "snapshot.bin"

    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot(
        path,
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )

    assert path.read_bytes() == rwkv_scheduler._encode_rwkv_state_cache_snapshot_file(
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )
    assert rwkv_scheduler._validate_rwkv_state_cache_snapshot_file(path) == metadata
    decoded_metadata, decoded_snapshot, decoded_history = (
        rwkv_scheduler._read_rwkv_state_cache_snapshot_file(path)
    )
    assert decoded_metadata == metadata
    assert decoded_snapshot == snapshot
    _assert_rwkv_checkpoint_history_matches(decoded_history, history)


def test_rwkv_state_cache_runtime_stream_matches_snapshot_writer(
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )
    metadata = {
        "lastReviewId": history.last_review_id,
        "reviewCount": history.review_count,
        "historyHash": history.history_hash,
        "replayKey": history.replay_key,
    }
    expected_path = tmp_path / "expected.bin"
    streamed_path = tmp_path / "streamed.bin"

    def append_snapshot(path: Path) -> None:
        with path.open("ab") as file:
            rwkv_scheduler._write_cache_snapshot_binary(file, snapshot)

    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot(
        expected_path,
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )
    rwkv_scheduler._atomic_write_rwkv_state_cache_snapshot_from_runtime(
        streamed_path,
        metadata=metadata,
        append_snapshot=append_snapshot,
        history=history,
    )

    assert streamed_path.read_bytes() == expected_path.read_bytes()


def test_rwkv_state_cache_save_prefers_resident_runtime_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    history = _rwkv_checkpoint_test_history(2)
    snapshot = RwkvBackendCacheSnapshot(
        card_states={1: b"card"},
        note_states={10: b"note"},
        deck_states={100: b"deck"},
        preset_states={1000: b"preset"},
        global_state=b"global",
        runtime_state=b"runtime",
    )

    class Backend:
        def __init__(self) -> None:
            self.stream_calls = 0

        def supports_streaming_cache_snapshot(self) -> bool:
            return True

        def append_cache_snapshot_binary(self, path: Path) -> None:
            self.stream_calls += 1
            with path.open("ab") as file:
                rwkv_scheduler._write_cache_snapshot_binary(file, snapshot)

        def cache_snapshot(self) -> RwkvBackendCacheSnapshot:
            raise AssertionError("streaming save must not build a Python snapshot")

    monkeypatch.setattr(
        cache_metadata,
        "_rwkv_model_cache_key",
        lambda: {"model": "test"},
    )
    backend = Backend()
    reviewer = _rwkv_cache_reviewer(profile_folder=tmp_path, rows=[])

    rwkv_scheduler._save_reviewer_backend_cache(
        reviewer,
        history,
        backend=cast(Any, backend),
    )

    assert backend.stream_calls == 1
    _, decoded_snapshot, decoded_history = (
        rwkv_scheduler._read_rwkv_state_cache_snapshot_file(
            tmp_path
            / "rwkv-state-cache"
            / rwkv_scheduler._RWKV_STATE_CACHE_SNAPSHOT_FILE
        )
    )
    assert decoded_snapshot == snapshot
    _assert_rwkv_checkpoint_history_matches(decoded_history, history)
