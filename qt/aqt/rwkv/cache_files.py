# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Low-level atomic file operations and state store access."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from aqt.rwkv import constants
from aqt.rwkv.common import logger
from aqt.rwkv_cache_codec import (
    _RWKV_STATE_CACHE_DELTAS_MAGIC,
    _RWKV_STATE_CACHE_SNAPSHOT_MAGIC,
    _decode_rwkv_delta_record,
    _RwkvBinaryReader,
    _RwkvBinaryStream,
    _write_int_map,
    _write_json,
    _write_raw,
    _write_rwkv_delta_record_frame,
    _write_rwkv_state_cache_snapshot_file,
)
from aqt.rwkv_types import (
    RwkvBackendCacheSnapshot,
    RwkvHistoricalReviewInputs,
    RwkvReviewInput,
)


@contextmanager
def _rwkv_state_cache_connection(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _rwkv_state_cache_store_segment_chain(
    path: Path,
    store_generation: str,
    segment_id: int,
) -> list[int]:
    if not path.is_file():
        raise FileNotFoundError(path)
    chain: list[int] = []
    seen: set[int] = set()
    with _rwkv_state_cache_connection(path) as connection:
        schema_version = connection.execute("pragma user_version").fetchone()
        generation_row = connection.execute(
            "select value from store_metadata where key = 'generation'"
        ).fetchone()
        if schema_version != (
            constants._RWKV_STATE_CACHE_STORE_SCHEMA_VERSION,
        ) or generation_row != (store_generation,):
            raise ValueError("RWKV state-cache store identity mismatch")
        current_segment_id: int | None = segment_id
        while current_segment_id is not None:
            if current_segment_id in seen:
                raise ValueError("cyclic RWKV state-cache segment chain")
            seen.add(current_segment_id)
            row = connection.execute(
                "select parent_id from segments where id = ?",
                (current_segment_id,),
            ).fetchone()
            if row is None:
                raise ValueError("missing RWKV state-cache segment")
            parent_segment_id = row[0]
            if parent_segment_id is not None and not isinstance(
                parent_segment_id,
                int,
            ):
                raise ValueError("invalid RWKV state-cache parent segment")
            chain.append(current_segment_id)
            current_segment_id = parent_segment_id
    return chain


def _atomic_write_stream(
    path: Path,
    write: Callable[[_RwkvBinaryStream], None],
) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary_path = Path(file.name)
            write(file)
        _replace_rwkv_state_cache_file(temporary_path, path)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _replace_rwkv_state_cache_file(source: Path, destination: Path) -> None:
    for retry_index in range(len(constants._RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS) + 1):
        try:
            os.replace(source, destination)
            return
        except OSError as error:
            retryable = sys.platform == "win32" and (
                isinstance(error, PermissionError)
                or getattr(error, "winerror", None) in (5, 32, 33)
            )
            if not retryable or retry_index == len(
                constants._RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS
            ):
                raise
            delay = constants._RWKV_STATE_CACHE_REPLACE_RETRY_DELAYS[retry_index]
            logger.warning(
                "RWKV state cache file replacement blocked; retrying: "
                "source=%s destination=%s attempt=%s delay=%.2f error=%s",
                source,
                destination,
                retry_index + 1,
                delay,
                error,
            )
            time.sleep(delay)


def _atomic_write(path: Path, data: bytes) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        file.write(data)

    _atomic_write_stream(path, write)


def _remove_rwkv_state_cache_store_files(path: Path) -> None:
    path.unlink(missing_ok=True)
    _remove_rwkv_state_cache_store_sidecar_files(path)


def _remove_rwkv_state_cache_store_sidecar_files(path: Path) -> None:
    for candidate in (
        Path(f"{path}-journal"),
        Path(f"{path}-wal"),
        Path(f"{path}-shm"),
    ):
        candidate.unlink(missing_ok=True)


def _atomic_write_rwkv_state_cache_snapshot(
    path: Path,
    *,
    metadata: dict[str, object],
    snapshot: RwkvBackendCacheSnapshot,
    history: RwkvHistoricalReviewInputs,
) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        _write_rwkv_state_cache_snapshot_file(
            file,
            metadata=metadata,
            snapshot=snapshot,
            history=history,
        )

    _atomic_write_stream(path, write)


def _atomic_write_rwkv_state_cache_snapshot_from_runtime(
    path: Path,
    *,
    metadata: dict[str, object],
    append_snapshot: Callable[[Path], None],
    history: RwkvHistoricalReviewInputs,
) -> None:
    def write(file: _RwkvBinaryStream) -> None:
        _write_raw(file, _RWKV_STATE_CACHE_SNAPSHOT_MAGIC)
        _write_json(file, metadata)
        concrete_file = cast(Any, file)
        concrete_file.flush()
        append_snapshot(Path(concrete_file.name))
        concrete_file.seek(0, os.SEEK_END)
        _write_int_map(file, history.previous_review_id_by_card)
        _write_int_map(file, history.previous_interval_days_by_card)
        _write_int_map(file, history.review_count_by_card)

    _atomic_write_stream(path, write)


def _append_rwkv_delta_records(
    path: Path,
    review_ids: Sequence[int],
    reviews: Sequence[RwkvReviewInput],
) -> None:
    if len(review_ids) != len(reviews):
        raise ValueError("RWKV delta review id count mismatch")

    needs_header = not path.exists() or path.stat().st_size == 0
    with path.open("ab") as file:
        pending = bytearray()
        if needs_header:
            pending.extend(_RWKV_STATE_CACHE_DELTAS_MAGIC)
        for review_id, review in zip(review_ids, reviews):
            _write_rwkv_delta_record_frame(pending, review_id, review)
            if len(pending) >= constants._RWKV_STATE_CACHE_DELTA_WRITE_BUFFER_SIZE:
                file.write(pending)
                pending.clear()
        if pending:
            file.write(pending)
        file.flush()
        os.fsync(file.fileno())


def _read_rwkv_delta_records(
    path: Path,
    *,
    after_review_id: int,
    until_review_id: int,
) -> list[tuple[int, RwkvReviewInput]]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []

    reader = _RwkvBinaryReader(data)
    if (
        reader.bytes(len(_RWKV_STATE_CACHE_DELTAS_MAGIC))
        != _RWKV_STATE_CACHE_DELTAS_MAGIC
    ):
        raise ValueError("invalid RWKV state cache delta header")

    records: list[tuple[int, RwkvReviewInput]] = []
    while reader.remaining():
        if reader.remaining() < 8:
            break
        length = reader.u32()
        if reader.remaining() < length + 4:
            break
        payload = reader.bytes(length)
        checksum = reader.u32()
        if checksum != (zlib.crc32(payload) & 0xFFFFFFFF):
            raise ValueError("invalid RWKV state cache delta checksum")
        review_id, review_input = _decode_rwkv_delta_record(payload)
        if after_review_id < review_id <= until_review_id:
            # The record format (and the history hash over it) predates show
            # times; an answer's show time is its id minus its duration.
            if review_input.duration_millis is not None:
                review_input = replace(
                    review_input,
                    show_millis=review_id - review_input.duration_millis,
                )
            records.append((review_id, review_input))
    return records
