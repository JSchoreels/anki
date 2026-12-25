# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Keep the forecast's calibration replay on disk between launches.

The file only saves time. Anything unexpected in it is treated as a miss, and
failing to write it never affects a forecast.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from array import array
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from anki.buildinfo import buildhash
from aqt.rwkv import cache_files, constants
from aqt.rwkv.common import logger
from aqt.rwkv_forecast import (
    _RwkvForecastReplayPredictions,
    _RwkvForecastReplaySource,
)

_VERSION = 1
_CHECKSUM_BYTES = 16
# Answers of up to this many finished days may be missing from a reused replay.
# Three of about 335 days changed the answer calibration by less than 0.1%.
_MAX_MISSING_DAYS = 3


def rows_digest(rows: Sequence[Any]) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for row in rows:
        encoded = row.SerializeToString(deterministic=True)
        digest.update(len(encoded).to_bytes(4, "little"))
        digest.update(encoded)
    return digest.digest()


def replay_covers(
    cached: _RwkvForecastReplayPredictions, source: _RwkvForecastReplaySource
) -> bool:
    """Whether the cached predictions can calibrate a forecast of `source`.

    The history must start with the cached one, because an earlier change
    affects every later prediction. Later answers do not change earlier
    predictions. Calibration skips answers without one, so those of the last
    few days may be missing. It does not read today's answers.
    """
    if (
        cached.window_start > source.window_start
        or cached.row_count > len(source.rows)
        or not 0 <= source.today - cached.today
    ):
        return False
    added = source.rows[cached.row_count :]
    if added and source.today - cached.today > _MAX_MISSING_DAYS:
        return False
    return (
        all(int(row.day_offset) >= cached.today for row in added)
        and rows_digest(source.rows[: cached.row_count]) == cached.rows_digest
    )


def _identity(runtime: Sequence[object]) -> dict[str, object] | None:
    """What decides a prediction besides the history, across launches."""
    # The build stands for the bundled model weights and the engine. The
    # contents of a custom model file are unknown.
    if os.environ.get("ANKI_RWKV_MODEL_PATH"):
        return None
    return {
        "version": _VERSION,
        "build": buildhash,
        "byteorder": sys.byteorder,
        "runtime": [None if value is None else str(value) for value in runtime],
    }


def load(
    folder: Path, runtime: Sequence[object]
) -> _RwkvForecastReplayPredictions | None:
    """The stored replay of this build and runtime, if it is intact."""
    identity = _identity(runtime)
    if identity is None:
        return None
    try:
        data = (folder / constants._RWKV_FORECAST_REPLAY_FILE).read_bytes()
        checksum, content = data[:_CHECKSUM_BYTES], data[_CHECKSUM_BYTES:]
        if hashlib.blake2b(content, digest_size=_CHECKSUM_BYTES).digest() != checksum:
            raise ValueError("checksum mismatch")
        header_line, _, values = content.partition(b"\n")
        header = json.loads(header_line)
        if header["identity"] != identity:
            return None
        review_ids, predictions = array("q"), array("d")
        middle = int(header["count"]) * review_ids.itemsize
        review_ids.frombytes(values[:middle])
        predictions.frombytes(values[middle:])
        if len(review_ids) != len(predictions):
            raise ValueError("size mismatch")
        return _RwkvForecastReplayPredictions(
            row_count=int(header["row_count"]),
            rows_digest=bytes.fromhex(header["rows_digest"]),
            window_start=int(header["window_start"]),
            today=int(header["today"]),
            review_ids=review_ids,
            predictions=predictions,
            elapsed_ms=float(header["elapsed_ms"]),
        )
    except FileNotFoundError:
        return None
    except Exception:
        logger.warning("ignoring an unreadable RWKV forecast replay", exc_info=True)
        return None


def save(
    folder: Path, runtime: Sequence[object], replay: _RwkvForecastReplayPredictions
) -> None:
    identity = _identity(runtime)
    # The state cache owns the folder; without it there is nothing to go with.
    if identity is None or not folder.is_dir():
        return
    header = {
        "identity": identity,
        "count": len(replay.review_ids),
        "row_count": replay.row_count,
        "rows_digest": replay.rows_digest.hex(),
        "window_start": replay.window_start,
        "today": replay.today,
        "elapsed_ms": replay.elapsed_ms,
    }
    content = b"".join(
        (
            json.dumps(header, sort_keys=True).encode("utf8"),
            b"\n",
            replay.review_ids.tobytes(),
            replay.predictions.tobytes(),
        )
    )
    checksum = hashlib.blake2b(content, digest_size=_CHECKSUM_BYTES).digest()
    try:
        cache_files._atomic_write(
            folder / constants._RWKV_FORECAST_REPLAY_FILE, checksum + content
        )
    except OSError:
        logger.warning("failed to save the RWKV forecast replay", exc_info=True)
