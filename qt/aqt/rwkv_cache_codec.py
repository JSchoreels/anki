# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Encode and validate RWKV cache snapshots, historical maps and delta records."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import mmap
import re
import struct
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from aqt.rwkv_types import (
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    _RWKV_STATE_CACHE_HISTORY_HASH_DOMAIN,
    RwkvBackendCacheSnapshot,
    RwkvHistoricalReviewInputs,
    RwkvReviewIdentity,
    RwkvReviewInput,
)

_RWKV_STATE_CACHE_SNAPSHOT_MAGIC = b"ARWKVSNAPSHOT12\0"
_RWKV_STATE_CACHE_DELTAS_MAGIC = b"ARWKVDELTAS12\0"


def _encode_rwkv_cache_snapshot(
    snapshot: RwkvBackendCacheSnapshot,
) -> dict[str, object]:
    return {
        "cardStates": _encode_state_map(snapshot.card_states),
        "noteStates": _encode_state_map(snapshot.note_states),
        "deckStates": _encode_state_map(snapshot.deck_states),
        "presetStates": _encode_state_map(snapshot.preset_states),
        "globalState": _encode_bytes(snapshot.global_state),
        "runtimeState": _encode_bytes(snapshot.runtime_state),
    }


def _decode_rwkv_cache_snapshot(
    payload: dict[str, object],
) -> RwkvBackendCacheSnapshot:
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ValueError("missing RWKV cache snapshot")

    return RwkvBackendCacheSnapshot(
        card_states=_decode_state_map(snapshot.get("cardStates")),
        note_states=_decode_state_map(snapshot.get("noteStates")),
        deck_states=_decode_state_map(snapshot.get("deckStates")),
        preset_states=_decode_state_map(snapshot.get("presetStates")),
        global_state=_decode_optional_bytes(snapshot.get("globalState")),
        runtime_state=_decode_optional_bytes(snapshot.get("runtimeState")),
    )


def _encode_state_map(states: dict[int, bytes]) -> dict[str, str]:
    return {str(key): _encode_bytes(value) or "" for key, value in states.items()}


def _decode_state_map(value: object) -> dict[int, bytes]:
    if not isinstance(value, dict):
        return {}

    states: dict[int, bytes] = {}
    for key, state in value.items():
        if isinstance(key, str) and isinstance(state, str):
            states[int(key)] = base64.b64decode(state.encode("ascii"))
    return states


def _encode_bytes(value: bytes | None) -> str | None:
    if value is None:
        return None
    return base64.b64encode(value).decode("ascii")


def _decode_optional_bytes(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("invalid RWKV cache byte value")
    return base64.b64decode(value.encode("ascii"))


def _decode_int_map(value: object) -> dict[int, int]:
    if not isinstance(value, dict):
        return {}
    return {
        int(key): int(item)
        for key, item in value.items()
        if isinstance(key, str) and isinstance(item, int)
    }


def _int_value(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float_value(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if math.isfinite(value) else None
    return None


class _RwkvBinaryReader:
    def __init__(self, data: bytes | mmap.mmap) -> None:
        self._data = data
        self._offset = 0

    def remaining(self) -> int:
        return len(self._data) - self._offset

    def bytes(self, size: int) -> bytes:
        if size < 0 or self._offset + size > len(self._data):
            raise ValueError("truncated RWKV cache binary data")
        value = self._data[self._offset : self._offset + size]
        self._offset += size
        return value

    def skip(self, size: int) -> None:
        if size < 0 or self._offset + size > len(self._data):
            raise ValueError("truncated RWKV cache binary data")
        self._offset += size

    def u8(self) -> int:
        return self.bytes(1)[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.bytes(4))[0]

    def i64(self) -> int:
        return struct.unpack("<q", self.bytes(8))[0]

    def expect_end(self) -> None:
        if self.remaining():
            raise ValueError("trailing RWKV cache binary data")


class _RwkvBinaryStream(Protocol):
    def write(self, data: bytes, /) -> int: ...


_RwkvBinaryOutput = bytearray | _RwkvBinaryStream


def _write_raw(out: _RwkvBinaryOutput, value: bytes) -> None:
    if isinstance(out, bytearray):
        out.extend(value)
        return
    written = out.write(value)
    if written != len(value):
        raise OSError(f"short RWKV cache write: {written} of {len(value)} bytes")


def _write_u8(out: _RwkvBinaryOutput, value: int) -> None:
    _write_raw(out, bytes((value & 0xFF,)))


def _write_u32(out: _RwkvBinaryOutput, value: int) -> None:
    _write_raw(out, struct.pack("<I", value))


def _write_i64(out: _RwkvBinaryOutput, value: int) -> None:
    _write_raw(out, struct.pack("<q", value))


def _write_bytes(out: _RwkvBinaryOutput, value: bytes) -> None:
    _write_u32(out, len(value))
    _write_raw(out, value)


def _read_bytes(reader: _RwkvBinaryReader) -> bytes:
    return reader.bytes(reader.u32())


def _write_optional_bytes(out: _RwkvBinaryOutput, value: bytes | None) -> None:
    if value is None:
        _write_u8(out, 0)
    else:
        _write_u8(out, 1)
        _write_bytes(out, value)


def _read_optional_bytes(reader: _RwkvBinaryReader) -> bytes | None:
    marker = reader.u8()
    if marker == 0:
        return None
    if marker != 1:
        raise ValueError("invalid optional bytes marker")
    return _read_bytes(reader)


def _write_optional_i64(out: _RwkvBinaryOutput, value: int | None) -> None:
    _write_raw(out, b"\0" if value is None else struct.pack("<Bq", 1, value))


def _read_optional_i64(reader: _RwkvBinaryReader) -> int | None:
    marker = reader.u8()
    if marker == 0:
        return None
    if marker != 1:
        raise ValueError("invalid optional integer marker")
    return reader.i64()


def _write_optional_string(out: _RwkvBinaryOutput, value: str | None) -> None:
    if value is None:
        _write_raw(out, b"\0")
    else:
        encoded = value.encode("utf8")
        _write_raw(out, struct.pack("<BI", 1, len(encoded)) + encoded)


def _read_optional_string(reader: _RwkvBinaryReader) -> str | None:
    marker = reader.u8()
    if marker == 0:
        return None
    if marker != 1:
        raise ValueError("invalid optional string marker")
    return _read_bytes(reader).decode("utf8")


def _write_json(out: _RwkvBinaryOutput, value: dict[str, object]) -> None:
    _write_bytes(
        out,
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf8"),
    )


def _read_json(reader: _RwkvBinaryReader) -> dict[str, object]:
    value = json.loads(_read_bytes(reader).decode("utf8"))
    if not isinstance(value, dict):
        raise ValueError("invalid RWKV cache JSON payload")
    return value


def _write_state_map(
    out: _RwkvBinaryOutput,
    states: dict[int, bytes],
) -> None:
    _write_u32(out, len(states))
    for key, state in sorted(states.items()):
        _write_i64(out, key)
        _write_bytes(out, state)


def _read_state_map(reader: _RwkvBinaryReader) -> dict[int, bytes]:
    states: dict[int, bytes] = {}
    for _ in range(reader.u32()):
        key = reader.i64()
        states[key] = _read_bytes(reader)
    return states


def _skip_state_map(reader: _RwkvBinaryReader) -> None:
    for _ in range(reader.u32()):
        reader.i64()
        reader.skip(reader.u32())


def _write_int_map(out: _RwkvBinaryOutput, values: dict[int, int]) -> None:
    _write_u32(out, len(values))
    for key, value in sorted(values.items()):
        _write_i64(out, key)
        _write_i64(out, value)


def _read_int_map_binary(reader: _RwkvBinaryReader) -> dict[int, int]:
    values: dict[int, int] = {}
    for _ in range(reader.u32()):
        key = reader.i64()
        values[key] = reader.i64()
    return values


def _skip_int_map_binary(reader: _RwkvBinaryReader) -> None:
    reader.skip(reader.u32() * 16)


def _encode_int_map_binary(values: dict[int, int]) -> bytes:
    out = bytearray()
    _write_int_map(out, values)
    return bytes(out)


def _decode_int_map_binary(data: bytes) -> dict[int, int]:
    reader = _RwkvBinaryReader(data)
    values = _read_int_map_binary(reader)
    reader.expect_end()
    return values


def _encode_rwkv_state_cache_history_maps(
    history: RwkvHistoricalReviewInputs,
) -> tuple[bytes, bytes, bytes]:
    return (
        _encode_int_map_binary(history.previous_review_id_by_card),
        _encode_int_map_binary(history.previous_interval_days_by_card),
        _encode_int_map_binary(history.review_count_by_card),
    )


def _write_cache_snapshot_binary(
    out: _RwkvBinaryOutput,
    snapshot: RwkvBackendCacheSnapshot,
) -> None:
    _write_state_map(out, snapshot.card_states)
    _write_state_map(out, snapshot.note_states)
    _write_state_map(out, snapshot.deck_states)
    _write_state_map(out, snapshot.preset_states)
    _write_optional_bytes(out, snapshot.global_state)
    _write_optional_bytes(out, snapshot.runtime_state)


def _read_cache_snapshot_binary(
    reader: _RwkvBinaryReader,
) -> RwkvBackendCacheSnapshot:
    return RwkvBackendCacheSnapshot(
        card_states=_read_state_map(reader),
        note_states=_read_state_map(reader),
        deck_states=_read_state_map(reader),
        preset_states=_read_state_map(reader),
        global_state=_read_optional_bytes(reader),
        runtime_state=_read_optional_bytes(reader),
    )


def _skip_optional_bytes(reader: _RwkvBinaryReader) -> None:
    marker = reader.u8()
    if marker == 0:
        return
    if marker != 1:
        raise ValueError("invalid optional bytes marker")
    reader.skip(reader.u32())


def _skip_cache_snapshot_binary(reader: _RwkvBinaryReader) -> None:
    _skip_state_map(reader)
    _skip_state_map(reader)
    _skip_state_map(reader)
    _skip_state_map(reader)
    _skip_optional_bytes(reader)
    _skip_optional_bytes(reader)


def _encode_rwkv_state_cache_snapshot_file(
    *,
    metadata: dict[str, object],
    snapshot: RwkvBackendCacheSnapshot,
    history: RwkvHistoricalReviewInputs,
) -> bytes:
    out = bytearray()
    _write_rwkv_state_cache_snapshot_file(
        out,
        metadata=metadata,
        snapshot=snapshot,
        history=history,
    )
    return bytes(out)


def _write_rwkv_state_cache_snapshot_file(
    out: _RwkvBinaryOutput,
    *,
    metadata: dict[str, object],
    snapshot: RwkvBackendCacheSnapshot,
    history: RwkvHistoricalReviewInputs,
) -> None:
    _write_raw(out, _RWKV_STATE_CACHE_SNAPSHOT_MAGIC)
    _write_json(out, metadata)
    _write_cache_snapshot_binary(out, snapshot)
    _write_int_map(out, history.previous_review_id_by_card)
    _write_int_map(out, history.previous_interval_days_by_card)
    _write_int_map(out, history.review_count_by_card)


def _decode_rwkv_state_cache_snapshot_file(
    data: bytes | mmap.mmap,
) -> tuple[dict[str, object], RwkvBackendCacheSnapshot, RwkvHistoricalReviewInputs]:
    reader = _RwkvBinaryReader(data)
    if (
        reader.bytes(len(_RWKV_STATE_CACHE_SNAPSHOT_MAGIC))
        != _RWKV_STATE_CACHE_SNAPSHOT_MAGIC
    ):
        raise ValueError("invalid RWKV state cache snapshot header")
    metadata = _read_json(reader)
    snapshot = _read_cache_snapshot_binary(reader)
    previous_ids = _read_int_map_binary(reader)
    previous_intervals = _read_int_map_binary(reader)
    review_counts = _read_int_map_binary(reader)
    reader.expect_end()
    history = RwkvHistoricalReviewInputs(
        reviews=[],
        review_ids=[],
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=_int_value(metadata.get("lastReviewId")) or 0,
        review_count=_int_value(metadata.get("reviewCount")) or 0,
        history_hash=str(
            metadata.get("historyHash", _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH)
        ),
        replay_key=str(metadata.get("replayKey", "")),
    )
    return metadata, snapshot, history


@contextmanager
def _mmap_rwkv_state_cache_file(path: Path) -> Iterator[mmap.mmap]:
    with path.open("rb") as file:
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            yield data


def _read_rwkv_state_cache_snapshot_file(
    path: Path,
) -> tuple[dict[str, object], RwkvBackendCacheSnapshot, RwkvHistoricalReviewInputs]:
    with _mmap_rwkv_state_cache_file(path) as data:
        return _decode_rwkv_state_cache_snapshot_file(data)


def _validate_rwkv_state_cache_snapshot_file(path: Path) -> dict[str, object]:
    with _mmap_rwkv_state_cache_file(path) as data:
        reader = _RwkvBinaryReader(data)
        if (
            reader.bytes(len(_RWKV_STATE_CACHE_SNAPSHOT_MAGIC))
            != _RWKV_STATE_CACHE_SNAPSHOT_MAGIC
        ):
            raise ValueError("invalid RWKV state cache snapshot header")
        metadata = _read_json(reader)
        _skip_cache_snapshot_binary(reader)
        _skip_int_map_binary(reader)
        _skip_int_map_binary(reader)
        _skip_int_map_binary(reader)
        reader.expect_end()
        return metadata


def _rwkv_empty_deltas_log() -> bytes:
    return _RWKV_STATE_CACHE_DELTAS_MAGIC


def _write_review_input(out: bytearray, review_input: RwkvReviewInput) -> None:
    identity = review_input.identity
    _write_i64(out, identity.card_id)
    _write_optional_i64(out, identity.note_id)
    _write_optional_i64(out, identity.deck_id)
    _write_optional_i64(out, identity.preset_id)
    _write_u8(out, 1 if review_input.is_query else 0)
    _write_optional_i64(out, review_input.ease)
    _write_optional_i64(out, review_input.duration_millis)
    _write_optional_i64(out, review_input.card_type)
    _write_optional_i64(out, review_input.card_queue)
    _write_optional_i64(out, review_input.card_due)
    _write_optional_i64(out, review_input.interval_days)
    _write_optional_i64(out, review_input.ease_factor)
    _write_optional_i64(out, review_input.reps)
    _write_optional_i64(out, review_input.lapses)
    _write_optional_i64(out, review_input.day_offset)
    _write_optional_string(out, review_input.current_state_kind)
    _write_optional_string(out, review_input.current_normal_state_kind)
    _write_optional_i64(out, review_input.current_elapsed_days)
    _write_optional_i64(out, review_input.current_elapsed_seconds)


def _read_review_input(reader: _RwkvBinaryReader) -> RwkvReviewInput:
    return RwkvReviewInput(
        identity=RwkvReviewIdentity(
            card_id=reader.i64(),
            note_id=_read_optional_i64(reader),
            deck_id=_read_optional_i64(reader),
            preset_id=_read_optional_i64(reader),
        ),
        is_query=bool(reader.u8()),
        ease=_read_optional_i64(reader),
        duration_millis=_read_optional_i64(reader),
        card_type=_read_optional_i64(reader),
        card_queue=_read_optional_i64(reader),
        card_due=_read_optional_i64(reader),
        interval_days=_read_optional_i64(reader),
        ease_factor=_read_optional_i64(reader),
        reps=_read_optional_i64(reader),
        lapses=_read_optional_i64(reader),
        day_offset=_read_optional_i64(reader),
        current_state_kind=_read_optional_string(reader),
        current_normal_state_kind=_read_optional_string(reader),
        current_elapsed_days=_read_optional_i64(reader),
        current_elapsed_seconds=_read_optional_i64(reader),
    )


def _encode_rwkv_delta_record(review_id: int, review_input: RwkvReviewInput) -> bytes:
    out = bytearray()
    _write_i64(out, review_id)
    _write_review_input(out, review_input)
    return bytes(out)


def _rwkv_history_hash_is_valid(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    )


def _rwkv_history_hash_after_review(
    previous_hash: str,
    review_id: int,
    review_input: RwkvReviewInput,
) -> str:
    if not _rwkv_history_hash_is_valid(previous_hash):
        raise ValueError("invalid RWKV history hash")

    digest = hashlib.sha256()
    digest.update(_RWKV_STATE_CACHE_HISTORY_HASH_DOMAIN)
    digest.update(bytes.fromhex(previous_hash))
    digest.update(_encode_rwkv_delta_record(review_id, review_input))
    return digest.hexdigest()


def _write_rwkv_delta_record_frame(
    out: bytearray,
    review_id: int,
    review_input: RwkvReviewInput,
) -> None:
    payload = _encode_rwkv_delta_record(review_id, review_input)
    _write_u32(out, len(payload))
    out.extend(payload)
    _write_u32(out, zlib.crc32(payload) & 0xFFFFFFFF)


def _decode_rwkv_delta_record(data: bytes) -> tuple[int, RwkvReviewInput]:
    reader = _RwkvBinaryReader(data)
    review_id = reader.i64()
    review_input = _read_review_input(reader)
    reader.expect_end()
    return review_id, review_input
