# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Identify and validate cache metadata, models and calibration epochs."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from aqt.rwkv import (
    backend_access,
    cache_files,
    common,
    constants,
    models,
    review_history,
    runtime_state,
    settings,
)
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import (
    RwkvFirstReviewElapsedSource,
    RwkvStoredStateCheckpoint,
    _RwkvHistoryPrefixIdentity,
    _RwkvStateCacheCheckpointEntry,
)
from aqt.rwkv_cache_codec import (
    _int_value,
    _rwkv_history_hash_after_review,
    _rwkv_history_hash_is_valid,
)
from aqt.rwkv_types import (
    _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH,
    RwkvHistoricalReviewInputs,
    RwkvResidentStateIdentity,
    RwkvReviewInput,
)


def _rwkv_calibration_epoch_from_metadata(
    metadata: Mapping[str, object] | None,
) -> dict[str, object] | None:
    """Lineage fields that calibration predictions made on this state share.

    A rebuild changes the store generation and a recovery writes a new segment;
    both can change what every later answer would predict. Ignored reviews make
    the state differ from the full history a recompute replays.
    """

    if metadata is None or _rwkv_state_cache_ignored_review_ids(metadata):
        return None
    epoch = {key: metadata.get(key) for key in constants._RWKV_CALIBRATION_EPOCH_KEYS}
    if (
        not isinstance(epoch["storeGeneration"], str)
        or _int_value(epoch["snapshotSegmentId"]) is None
        or not _rwkv_state_cache_model_usable(epoch["model"])
    ):
        return None
    return epoch


def _write_rwkv_calibration_epoch(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
) -> None:
    """Record the lineage a completed recompute matches.

    Later answers on that lineage add their predictions to the same rows, and
    a change of FSRS folds can then relabel them instead of replaying history.
    """

    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return
    path = cache_dir / constants._RWKV_CALIBRATION_EPOCH_FILE
    metadata = _read_rwkv_state_cache_metadata(reviewer)
    epoch = _rwkv_calibration_epoch_from_metadata(metadata)
    try:
        if epoch is None or not _rwkv_state_cache_metadata_usable(
            reviewer,
            metadata,
            current_history=history,
        ):
            path.unlink(missing_ok=True)
            return
        cache_files._atomic_write(
            path, json.dumps(epoch, sort_keys=True).encode("utf8")
        )
    except Exception:
        logger.exception("failed to record RWKV calibration epoch")


def _carry_forward_rwkv_calibration_epoch(reviewer: object) -> None:
    """Preserve current predictions after folding the same history into a segment."""

    try:
        cache_dir = _rwkv_state_cache_dir(reviewer)
        epoch = _rwkv_calibration_epoch_from_metadata(
            _read_rwkv_state_cache_metadata(reviewer)
        )
        if cache_dir is not None and epoch is not None:
            cache_files._atomic_write(
                cache_dir / constants._RWKV_CALIBRATION_EPOCH_FILE,
                json.dumps(epoch, sort_keys=True).encode("utf8"),
            )
    except Exception:
        logger.exception("failed to carry forward RWKV calibration epoch")


def _rwkv_calibration_epoch_current(reviewer: object) -> bool:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return False
    try:
        stored = json.loads(
            (cache_dir / constants._RWKV_CALIBRATION_EPOCH_FILE).read_text(
                encoding="utf8"
            )
        )
    except FileNotFoundError:
        return False
    except Exception:
        logger.debug("failed to read RWKV calibration epoch", exc_info=True)
        return False
    current = _rwkv_calibration_epoch_from_metadata(
        _read_rwkv_state_cache_metadata(reviewer)
    )
    return current is not None and stored == current


def _read_rwkv_state_cache_metadata(reviewer: object) -> dict[str, object] | None:
    cache_dir = _rwkv_state_cache_dir(reviewer)
    if cache_dir is None:
        return None

    path = cache_dir / constants._RWKV_STATE_CACHE_META_FILE
    try:
        value = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        return None
    except Exception:
        logger.exception("failed to read RWKV state cache metadata")
        return None

    return value if isinstance(value, dict) else None


def _rwkv_state_cache_ignored_review_ids(
    metadata: Mapping[str, object] | None,
) -> tuple[int, ...]:
    if metadata is None:
        return ()
    raw_review_ids = metadata.get(constants._RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY)
    if not isinstance(raw_review_ids, list):
        return ()
    return tuple(
        sorted(
            {
                review_id
                for review_id in raw_review_ids
                if isinstance(review_id, int)
                and not isinstance(review_id, bool)
                and review_id > 0
            }
        )
    )


def _rwkv_state_cache_metadata(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    snapshot_review_id: int,
    snapshot_history_hash: str | None = None,
    checkpoints: Sequence[RwkvStoredStateCheckpoint] = (),
    checkpoint_entries: Sequence[_RwkvStateCacheCheckpointEntry] = (),
    base_metadata: Mapping[str, object] | None = None,
    state_store_generation: str | None = None,
    snapshot_segment_id: int | None = None,
) -> dict[str, object]:
    if checkpoints and checkpoint_entries:
        raise ValueError("RWKV checkpoint snapshots and entries are mutually exclusive")
    if not _rwkv_history_hash_is_valid(history.history_hash):
        raise ValueError("missing RWKV history identity")
    if not history.replay_key:
        raise ValueError("missing RWKV replay semantics identity")
    if snapshot_history_hash is None:
        if snapshot_review_id != history.last_review_id:
            raise ValueError("missing RWKV snapshot prefix identity")
        snapshot_history_hash = history.history_hash
    if not _rwkv_history_hash_is_valid(snapshot_history_hash):
        raise ValueError("invalid RWKV snapshot prefix identity")
    entries: list[_RwkvStateCacheCheckpointEntry]
    if checkpoints:
        entries = [
            _RwkvStateCacheCheckpointEntry(
                lastReviewId=checkpoint.history.last_review_id,
                reviewCount=checkpoint.history.review_count,
                historyHash=checkpoint.history.history_hash,
            )
            for checkpoint in checkpoints
        ]
    else:
        entries = list(checkpoint_entries)
    metadata = dict(
        base_metadata
        if base_metadata is not None
        else _rwkv_state_cache_metadata_base(reviewer)
    )
    metadata.update(
        {
            "snapshotReviewId": snapshot_review_id,
            "snapshotHistoryHash": snapshot_history_hash,
            "lastReviewId": history.last_review_id,
            "reviewCount": history.review_count,
            "historyHash": history.history_hash,
            "replayKey": history.replay_key,
        }
    )
    if state_store_generation is not None or snapshot_segment_id is not None:
        if not state_store_generation or snapshot_segment_id is None:
            raise ValueError("incomplete RWKV state-cache store identity")
        metadata.update(
            {
                "storage": constants._RWKV_STATE_CACHE_STORE_KIND,
                "storeGeneration": state_store_generation,
                "snapshotSegmentId": snapshot_segment_id,
            }
        )
    if entries:
        metadata["checkpoints"] = entries
    if history.ignored_review_ids:
        metadata[constants._RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY] = list(
            history.ignored_review_ids
        )
    else:
        metadata.pop(constants._RWKV_STATE_CACHE_IGNORED_REVIEW_IDS_KEY, None)
    return metadata


def _rwkv_state_cache_metadata_base(
    reviewer: object,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "version": constants._RWKV_STATE_CACHE_VERSION,
        "presetReplaySemantics": constants._RWKV_PRESET_REPLAY_SEMANTICS_VERSION,
        "collection": _rwkv_collection_cache_key(reviewer),
        "model": _rwkv_model_cache_key(),
        "dynamicPresetReplay": settings._rwkv_dynamic_preset_replay_enabled_for_collection(
            reviewer
        ),
    }
    if (collection_mod := _rwkv_collection_modified(reviewer)) is not None:
        metadata[constants._RWKV_STATE_CACHE_COLLECTION_MOD_KEY] = collection_mod
    return metadata


def _refresh_rwkv_state_cache_collection_mod(
    reviewer: object,
    history: RwkvHistoricalReviewInputs | RwkvResidentStateIdentity,
) -> None:
    """Record the collection marker after confirming the cache history identity."""

    try:
        collection_mod = _rwkv_collection_modified(reviewer)
        if collection_mod is None:
            return
        metadata = _read_rwkv_state_cache_metadata(reviewer)
        if (
            metadata is None
            or metadata.get("version") != constants._RWKV_STATE_CACHE_VERSION
            or (_int_value(metadata.get("lastReviewId")) or 0) != history.last_review_id
            or (_int_value(metadata.get("reviewCount")) or 0) != history.review_count
            or metadata.get("historyHash") != history.history_hash
            or metadata.get("replayKey") != history.replay_key
            or metadata.get(constants._RWKV_STATE_CACHE_COLLECTION_MOD_KEY)
            == collection_mod
        ):
            return
        cache_dir = _rwkv_state_cache_dir(reviewer)
        if cache_dir is None:
            return
        updated = {
            **metadata,
            constants._RWKV_STATE_CACHE_COLLECTION_MOD_KEY: collection_mod,
        }
        cache_files._atomic_write(
            cache_dir / constants._RWKV_STATE_CACHE_META_FILE,
            json.dumps(updated, separators=(",", ":"), sort_keys=True).encode("utf8"),
        )
        logger.debug("updated RWKV state cache collection marker")
    except Exception:
        logger.warning(
            "failed to update RWKV state cache collection marker",
            exc_info=True,
        )


def _rwkv_state_cache_checkpoint_entries(
    metadata: dict[str, object] | None,
) -> list[_RwkvStateCacheCheckpointEntry]:
    if not isinstance(metadata, dict):
        return []
    raw_entries = metadata.get("checkpoints")
    if not isinstance(raw_entries, list):
        return []

    entries: dict[int, _RwkvStateCacheCheckpointEntry] = {}
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            continue
        last_review_id = _int_value(raw_entry.get("lastReviewId"))
        review_count = _int_value(raw_entry.get("reviewCount"))
        history_hash = raw_entry.get("historyHash")
        segment_id = _int_value(raw_entry.get("segmentId"))
        if (
            last_review_id is None
            or last_review_id <= 0
            or review_count is None
            or review_count <= 0
            or not _rwkv_history_hash_is_valid(history_hash)
        ):
            continue
        entry: _RwkvStateCacheCheckpointEntry = {
            "lastReviewId": last_review_id,
            "reviewCount": review_count,
            "historyHash": history_hash,
        }
        if segment_id is not None and segment_id > 0:
            entry["segmentId"] = segment_id
        entries[last_review_id] = entry
    return [entries[review_id] for review_id in sorted(entries)]


def _rwkv_state_cache_checkpoint_path(
    cache_dir: Path,
    last_review_id: int,
) -> Path:
    return cache_dir / (
        f"{constants._RWKV_STATE_CACHE_CHECKPOINT_PREFIX}{last_review_id}"
        f"{constants._RWKV_STATE_CACHE_CHECKPOINT_SUFFIX}"
    )


def _rwkv_state_cache_supported_format(metadata: dict[str, object]) -> bool:
    # Older versions could persist state that omitted synchronized reviews.
    # None of its stored prefixes is guaranteed complete, so rebuild from the
    # retained history once rather than continuing that divergent state.
    return metadata.get("version") in (
        constants._RWKV_STATE_CACHE_VERSION,
        constants._RWKV_STATE_CACHE_LEGACY_JSON_VERSION,
    ) and not _rwkv_state_cache_ignored_review_ids(metadata)


def _rwkv_state_cache_metadata_compatible(
    reviewer: object,
    metadata: dict[str, object],
    *,
    dynamic_preset_replay_enabled: bool | None = None,
    replay_key: str | None = None,
) -> bool:
    if not _rwkv_state_cache_supported_format(metadata):
        return False
    if (
        metadata.get("presetReplaySemantics")
        != constants._RWKV_PRESET_REPLAY_SEMANTICS_VERSION
    ):
        return False
    if metadata.get("collection") != _rwkv_collection_cache_key(reviewer):
        return False
    if not _rwkv_state_cache_model_usable(metadata.get("model")):
        return False
    if dynamic_preset_replay_enabled is None:
        dynamic_preset_replay_enabled = (
            settings._rwkv_dynamic_preset_replay_enabled_for_collection(reviewer)
        )
    if (
        metadata.get("version") == constants._RWKV_STATE_CACHE_VERSION
        and metadata.get("dynamicPresetReplay") != dynamic_preset_replay_enabled
    ):
        return False
    if metadata.get("version") == constants._RWKV_STATE_CACHE_VERSION:
        if metadata.get("storage") not in (
            None,
            constants._RWKV_STATE_CACHE_STORE_KIND,
        ):
            return False
        if (
            not _rwkv_history_hash_is_valid(metadata.get("historyHash"))
            or not _rwkv_history_hash_is_valid(metadata.get("snapshotHistoryHash"))
            or not isinstance(metadata.get("replayKey"), str)
            or not metadata.get("replayKey")
        ):
            return False
        if replay_key is not None and metadata.get("replayKey") != replay_key:
            return False
        if metadata.get("storage") == constants._RWKV_STATE_CACHE_STORE_KIND and (
            not isinstance(metadata.get("storeGeneration"), str)
            or not metadata.get("storeGeneration")
            or (_int_value(metadata.get("snapshotSegmentId")) or 0) <= 0
        ):
            return False
    return True


def _rwkv_state_cache_metadata_usable(
    reviewer: object,
    metadata: dict[str, object],
    *,
    dynamic_preset_replay_enabled: bool | None = None,
    current_history: RwkvHistoricalReviewInputs | None = None,
    current_prefix_identities: Mapping[
        int,
        _RwkvHistoryPrefixIdentity,
    ]
    | None = None,
) -> bool:
    if current_history is None:
        try:
            current_history = review_history._historical_rwkv_review_inputs(reviewer)
        except Exception:
            logger.debug(
                "failed to build current history for RWKV cache validation",
                exc_info=True,
            )
            return False
    if not current_history.ignored_review_ids and (
        ignored_review_ids := _rwkv_state_cache_ignored_review_ids(metadata)
    ):
        try:
            current_history = review_history._historical_rwkv_review_inputs(
                reviewer,
                ignored_review_ids=frozenset(ignored_review_ids),
            )
        except Exception:
            return False
    if not _rwkv_state_cache_metadata_compatible(
        reviewer,
        metadata,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        replay_key=current_history.replay_key,
    ):
        return False
    last_review_id = _int_value(metadata.get("lastReviewId"))
    review_count = _int_value(metadata.get("reviewCount"))
    history_hash = metadata.get("historyHash")
    if (
        last_review_id is None
        or review_count is None
        or not _rwkv_history_hash_is_valid(history_hash)
    ):
        return False

    identity = (
        current_prefix_identities.get(last_review_id)
        if current_prefix_identities is not None
        else _rwkv_history_prefix_identity(current_history, last_review_id)
    )
    return identity == _RwkvHistoryPrefixIdentity(
        last_review_id=last_review_id,
        review_count=review_count,
        history_hash=cast(str, history_hash),
    )


def _rwkv_state_cache_history_prefix_matches(
    reviewer: object,
    history: RwkvHistoricalReviewInputs,
    *,
    current_history: RwkvHistoricalReviewInputs | None = None,
    current_prefix_identities: Mapping[
        int,
        _RwkvHistoryPrefixIdentity,
    ]
    | None = None,
) -> bool:
    if not _rwkv_history_hash_is_valid(history.history_hash) or not history.replay_key:
        return False
    if current_history is None:
        try:
            current_history = review_history._historical_rwkv_review_inputs(reviewer)
        except Exception:
            logger.debug(
                "failed to build current history for RWKV prefix validation",
                exc_info=True,
            )
            return False
    if current_history.ignored_review_ids != history.ignored_review_ids:
        try:
            current_history = review_history._historical_rwkv_review_inputs(
                reviewer,
                ignored_review_ids=frozenset(history.ignored_review_ids),
            )
        except Exception:
            return False
    if history.replay_key != current_history.replay_key:
        return False

    identity = (
        current_prefix_identities.get(history.last_review_id)
        if current_prefix_identities is not None
        else _rwkv_history_prefix_identity(
            current_history,
            history.last_review_id,
        )
    )
    return identity == _RwkvHistoryPrefixIdentity(
        last_review_id=history.last_review_id,
        review_count=history.review_count,
        history_hash=history.history_hash,
    )


def _rwkv_history_prefix_identity(
    history: RwkvHistoricalReviewInputs,
    last_review_id: int,
) -> _RwkvHistoryPrefixIdentity:
    return _rwkv_history_prefix_identities(history, [last_review_id])[last_review_id]


def _rwkv_history_prefix_identities(
    history: RwkvHistoricalReviewInputs,
    last_review_ids: Sequence[int],
) -> dict[int, _RwkvHistoryPrefixIdentity]:
    requested_ids = sorted(set(last_review_ids))
    if not requested_ids:
        return {}

    results: dict[int, _RwkvHistoryPrefixIdentity] = {}
    if history.last_review_id in requested_ids:
        results[history.last_review_id] = _RwkvHistoryPrefixIdentity(
            last_review_id=history.last_review_id,
            review_count=history.review_count,
            history_hash=history.history_hash,
        )
        requested_ids.remove(history.last_review_id)
    if not requested_ids:
        return results

    history_hash = _RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
    review_count = 0
    actual_last_review_id = 0
    next_requested_index = 0
    for review_id, review in zip(history.review_ids, history.reviews, strict=True):
        while (
            next_requested_index < len(requested_ids)
            and requested_ids[next_requested_index] < review_id
        ):
            results[requested_ids[next_requested_index]] = _RwkvHistoryPrefixIdentity(
                last_review_id=actual_last_review_id,
                review_count=review_count,
                history_hash=history_hash,
            )
            next_requested_index += 1
        if next_requested_index == len(requested_ids):
            break
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )
        review_count += 1
        actual_last_review_id = review_id

    while next_requested_index < len(requested_ids):
        results[requested_ids[next_requested_index]] = _RwkvHistoryPrefixIdentity(
            last_review_id=actual_last_review_id,
            review_count=review_count,
            history_hash=history_hash,
        )
        next_requested_index += 1

    return results


def _rwkv_state_cache_dir(reviewer: object) -> Path | None:
    mw = getattr(reviewer, "mw", None)
    pm = getattr(mw, "pm", None)
    profile_folder = getattr(pm, "profileFolder", None)
    if not callable(profile_folder):
        return None

    return Path(profile_folder()) / constants._RWKV_STATE_CACHE_DIR


def _rwkv_collection_cache_key(reviewer: object) -> dict[str, object]:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    collection_created = scalar("select crt from col") if callable(scalar) else None
    collection_path = getattr(col, "path", "")
    return {
        "created": collection_created if isinstance(collection_created, int) else None,
        "path": hashlib.sha256(str(collection_path).encode("utf8")).hexdigest(),
    }


def _rwkv_collection_modified(reviewer: object) -> int | None:
    col = common._collection(reviewer)
    db = getattr(col, "db", None)
    scalar = getattr(db, "scalar", None)
    try:
        value = scalar("select mod from col") if callable(scalar) else None
    except Exception:
        logger.debug("failed to read RWKV collection modification marker")
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rwkv_state_cache_collection_unchanged(
    reviewer: object,
    metadata: Mapping[str, object],
) -> bool:
    cached_mod = _int_value(
        metadata.get(constants._RWKV_STATE_CACHE_COLLECTION_MOD_KEY)
    )
    if cached_mod is None or cached_mod != _rwkv_collection_modified(reviewer):
        return False
    # Undo can leave the collection timestamp unchanged even across a restart.
    # An indexed look at the revlog tail also catches a newly appended answer.
    # A later non-answer conservatively falls back to fingerprint validation.
    db = getattr(common._collection(reviewer), "db", None)
    scalar = getattr(db, "scalar", None)
    if not callable(scalar):
        return False
    try:
        latest = scalar("select max(id) from revlog")
    except Exception:
        logger.debug("failed to read the last review for RWKV cache validation")
        return False
    if _int_value(metadata.get("lastReviewId")) != (0 if latest is None else latest):
        return False
    replay_key = metadata.get("replayKey")
    try:
        current_replay_key = models._rwkv_replay_semantics_key(
            reviewer,
            first_review_elapsed_source=RwkvFirstReviewElapsedSource.DECK_CONFIG,
        )
    except Exception:
        logger.debug("failed to build RWKV replay key for collection marker")
        return False
    return isinstance(replay_key, str) and replay_key == current_replay_key


def _rwkv_model_cache_key() -> dict[str, object] | None:
    model_path = models._current_embedded_rwkv_model_path()
    if model_path is None:
        return None

    source = "custom" if os.environ.get("ANKI_RWKV_MODEL_PATH") else "embedded"
    with runtime_state._rwkv_model_cache_lock:
        for _attempt in range(2):
            try:
                stat = model_path.stat()
            except OSError:
                return None
            signature = (
                source,
                str(model_path),
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
            if (
                signature == runtime_state._rwkv_model_cache_signature
                and runtime_state._rwkv_model_cache_value is not None
            ):
                return dict(runtime_state._rwkv_model_cache_value)

            try:
                digest = _sha256_file(model_path)
                final_stat = model_path.stat()
            except OSError:
                return None
            final_signature = (
                source,
                str(model_path),
                final_stat.st_dev,
                final_stat.st_ino,
                final_stat.st_size,
                final_stat.st_mtime_ns,
                final_stat.st_ctime_ns,
            )
            if final_signature != signature:
                continue

            value: dict[str, object] = {
                "source": source,
                "name": model_path.name,
                "size": stat.st_size,
                "sha256": digest,
            }
            runtime_state._rwkv_model_cache_signature = signature
            runtime_state._rwkv_model_cache_value = value
            return dict(value)

    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(constants._RWKV_MODEL_KEY_HASH_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _rwkv_state_cache_uses_current_model_key(metadata: dict[str, object]) -> bool:
    return (
        metadata.get("version") == constants._RWKV_STATE_CACHE_VERSION
        and metadata.get("model") == _rwkv_model_cache_key()
    )


def _rwkv_state_cache_model_usable(stored_model: object) -> bool:
    current_model = _rwkv_model_cache_key()
    return stored_model == current_model or _rwkv_legacy_embedded_model_key_matches(
        stored_model,
        current_model,
    )


def _rwkv_legacy_embedded_model_key_matches(
    stored_model: object,
    current_model: object,
) -> bool:
    if not isinstance(stored_model, dict) or not isinstance(current_model, dict):
        return False
    if current_model.get("source") != "embedded":
        return False

    stored_path = stored_model.get("path")
    if not isinstance(stored_path, str):
        return False
    if Path(stored_path).name != constants._EMBEDDED_RWKV_MODEL_FILENAME:
        return False
    if current_model.get("name") != constants._EMBEDDED_RWKV_MODEL_FILENAME:
        return False
    if _int_value(stored_model.get("mtimeNs")) is None:
        return False

    stored_size = _int_value(stored_model.get("size"))
    current_size = _int_value(current_model.get("size"))
    return stored_size is not None and stored_size == current_size


def _rwkv_history_after_delta_reviews(
    base: RwkvHistoricalReviewInputs,
    delta_reviews: Sequence[tuple[int, RwkvReviewInput]],
) -> RwkvHistoricalReviewInputs:
    previous_ids = dict(base.previous_review_id_by_card)
    previous_intervals = dict(base.previous_interval_days_by_card)
    review_counts = dict(base.review_count_by_card)
    reviews: list[RwkvReviewInput] = []
    review_ids: list[int] = []
    last_review_id = base.last_review_id
    review_count = base.review_count
    history_hash = base.history_hash

    for review_id, review in delta_reviews:
        if review_id <= last_review_id:
            continue
        reviews.append(review)
        review_ids.append(review_id)
        card_id = review.identity.card_id
        previous_ids[card_id] = review_id
        if review.interval_days is not None:
            previous_intervals[card_id] = review.interval_days
        review_counts[card_id] = review_counts.get(card_id, 0) + 1
        last_review_id = max(last_review_id, review_id)
        review_count += 1
        history_hash = _rwkv_history_hash_after_review(
            history_hash,
            review_id,
            review,
        )

    return RwkvHistoricalReviewInputs(
        reviews=reviews,
        review_ids=review_ids,
        previous_review_id_by_card=previous_ids,
        previous_interval_days_by_card=previous_intervals,
        review_count_by_card=review_counts,
        last_review_id=last_review_id,
        review_count=review_count,
        deck_id=base.deck_id,
        history_hash=history_hash,
        replay_key=base.replay_key,
        ignored_review_ids=base.ignored_review_ids,
    )


def _rwkv_state_cache_metadata_matches_manifest(
    snapshot_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
) -> bool:
    snapshot_review_id = _int_value(manifest_metadata.get("snapshotReviewId"))
    return (
        _rwkv_state_cache_snapshot_metadata_matches_manifest(
            snapshot_metadata,
            manifest_metadata,
        )
        and _int_value(snapshot_metadata.get("lastReviewId")) == snapshot_review_id
        and snapshot_metadata.get("historyHash")
        == manifest_metadata.get("snapshotHistoryHash")
    )


def _rwkv_state_cache_checkpoint_metadata_matches_manifest(
    checkpoint_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
    checkpoint_entry: _RwkvStateCacheCheckpointEntry,
) -> bool:
    return (
        _rwkv_state_cache_snapshot_metadata_matches_manifest(
            checkpoint_metadata,
            manifest_metadata,
        )
        and _int_value(checkpoint_metadata.get("lastReviewId"))
        == checkpoint_entry["lastReviewId"]
        and _int_value(checkpoint_metadata.get("reviewCount"))
        == checkpoint_entry["reviewCount"]
        and checkpoint_metadata.get("historyHash") == checkpoint_entry["historyHash"]
    )


def _rwkv_state_cache_snapshot_metadata_matches_manifest(
    snapshot_metadata: dict[str, object],
    manifest_metadata: dict[str, object],
) -> bool:
    return (
        snapshot_metadata.get("version") == constants._RWKV_STATE_CACHE_VERSION
        and snapshot_metadata.get("presetReplaySemantics")
        == manifest_metadata.get("presetReplaySemantics")
        and snapshot_metadata.get("collection") == manifest_metadata.get("collection")
        and snapshot_metadata.get("model") == manifest_metadata.get("model")
        and snapshot_metadata.get("dynamicPresetReplay")
        == manifest_metadata.get("dynamicPresetReplay")
        and snapshot_metadata.get("replayKey") == manifest_metadata.get("replayKey")
    )


def _refresh_ready_rwkv_state_cache_collection_mod(reviewer: object) -> None:
    resident_identity = backend_access._rwkv_ready_state_cache_history_identity(
        reviewer
    )
    if resident_identity is not None:
        _refresh_rwkv_state_cache_collection_mod(reviewer, resident_identity)
