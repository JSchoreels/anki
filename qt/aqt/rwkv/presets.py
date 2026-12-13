# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Resolve preset identity and routing for live and historical reviews."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache

from aqt.rwkv import common, constants, runtime_state, settings
from aqt.rwkv.common import logger
from aqt.rwkv_cache_codec import _float_value, _int_value
from aqt.rwkv_history_rows import RwkvHistoricalPresetRule


def _preset_id(
    reviewer: object,
    card_id: int,
    deck_id: int | None,
) -> int | None:
    resolved_preset_id = _resolved_fsrs_preset_id(reviewer, card_id)
    if resolved_preset_id is not None:
        return _stable_preset_id(resolved_preset_id)

    deck_config = settings._deck_config_for_deck_id(reviewer, deck_id)
    if isinstance(deck_config, dict):
        value = deck_config.get("id")
        if isinstance(value, int):
            return value

    return None


def _preset_ids_for_card_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, int]:
    return {
        card_id: _stable_preset_id(preset_id)
        for card_id, preset_id in _resolved_fsrs_preset_ids(
            reviewer,
            card_ids,
        ).items()
    }


def _resolved_fsrs_preset_id(
    reviewer: object, card_id: int, *, refresh: bool = False
) -> str | None:
    resolved_preset_id = getattr(reviewer, "_rwkv_resolved_preset_id", None)
    if isinstance(resolved_preset_id, str) and resolved_preset_id:
        return resolved_preset_id

    cache = runtime_state._resolved_preset_id_cache.setdefault(
        _preset_id_cache_key(reviewer),
        {},
    )
    if not refresh and card_id in cache:
        return cache[card_id]

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    fsrs_preset_for_card = getattr(col, "fsrs_preset_for_card", None)
    if not callable(fsrs_preset_for_card):
        return None

    try:
        preset_id = getattr(fsrs_preset_for_card(card_id), "id", None)
    except Exception:
        logger.debug("failed to resolve FSRS preset for RWKV review input")
        return None

    if isinstance(preset_id, str) and preset_id:
        cache[card_id] = preset_id
        return preset_id

    return None


def _resolved_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, str]:
    return _resolve_fsrs_preset_ids(reviewer, card_ids, refresh=False)


def _refresh_resolved_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
) -> dict[int, str]:
    return _resolve_fsrs_preset_ids(reviewer, card_ids, refresh=True)


def _resolve_fsrs_preset_ids(
    reviewer: object,
    card_ids: Sequence[int],
    *,
    refresh: bool = False,
) -> dict[int, str]:
    if not card_ids:
        return {}

    collection_key = _preset_id_cache_key(reviewer)
    cache = runtime_state._resolved_preset_id_cache.setdefault(collection_key, {})
    # Keep validated entries visible while the backend resolves fresh assignments.
    resolved = (
        {}
        if refresh
        else {card_id: cache[card_id] for card_id in card_ids if card_id in cache}
    )
    missing_card_ids = [card_id for card_id in card_ids if card_id not in resolved]
    if not missing_card_ids:
        logger.debug(
            "RWKV FSRS preset ids resolved from cache: cards=%s",
            len(card_ids),
        )
        return resolved

    start = time.monotonic()
    col = common._collection(reviewer)
    backend = getattr(col, "_backend", None)
    get_preset_ids = getattr(backend, "get_fsrs_preset_ids_for_cards", None)
    if callable(get_preset_ids):
        try:
            logger.debug(
                "RWKV FSRS preset resolve started: cards=%s cached=%s missing=%s",
                len(card_ids),
                len(resolved),
                len(missing_card_ids),
            )
            response = get_preset_ids(missing_card_ids)
            batch_resolved = _fsrs_preset_ids_response_items(response)
            cache.update(batch_resolved)
            resolved.update(batch_resolved)
            if refresh:
                for card_id in card_ids:
                    if card_id not in resolved:
                        cache.pop(card_id, None)
            logger.debug(
                "RWKV FSRS preset resolve finished: cards=%s cached=%s "
                "missing=%s resolved=%s elapsed_ms=%.1f",
                len(card_ids),
                len(card_ids) - len(missing_card_ids),
                len(missing_card_ids),
                len(resolved),
                (time.monotonic() - start) * 1000,
            )
            return resolved
        except Exception:
            logger.debug("failed to batch-resolve FSRS presets for RWKV review input")

    for card_id in missing_card_ids:
        preset_id = _resolved_fsrs_preset_id(reviewer, card_id, refresh=refresh)
        if preset_id is not None:
            cache[card_id] = preset_id
            resolved[card_id] = preset_id
    if refresh:
        for card_id in card_ids:
            if card_id not in resolved:
                cache.pop(card_id, None)
    logger.debug(
        "RWKV FSRS preset per-card resolve finished: cards=%s cached=%s missing=%s "
        "resolved=%s elapsed_ms=%.1f",
        len(card_ids),
        len(card_ids) - len(missing_card_ids),
        len(missing_card_ids),
        len(resolved),
        (time.monotonic() - start) * 1000,
    )
    return resolved


def _preset_id_cache_key(reviewer: object) -> tuple[int, str | None]:
    col = common._collection(reviewer)
    path = getattr(col, "path", None)
    return (id(col), path if isinstance(path, str) else None)


def _invalidate_resolved_preset_id_cache(
    reviewer: object,
    *,
    card_ids: Sequence[int] | None = None,
) -> None:
    cache = runtime_state._resolved_preset_id_cache.get(_preset_id_cache_key(reviewer))
    if cache is None:
        return
    if card_ids is None:
        cache.clear()
    else:
        for card_id in card_ids:
            cache.pop(card_id, None)


def _fsrs_preset_ids_response_items(response: object) -> dict[int, str]:
    resolved: dict[int, str] = {}
    items = getattr(response, "items", None)
    if items is None or callable(items):
        items = response

    try:
        iterator = iter(items)
    except TypeError:
        return resolved

    for item in iterator:
        card_id = getattr(item, "card_id", None)
        preset_id = getattr(item, "preset_id", None)
        if isinstance(card_id, int) and isinstance(preset_id, str) and preset_id:
            resolved[card_id] = preset_id
    return resolved


@lru_cache(maxsize=256)
def _stable_preset_id(preset_id: str) -> int:
    if preset_id.isdecimal():
        return int(preset_id)

    digest = hashlib.blake2b(preset_id.encode("utf8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") & ((1 << 63) - 1)


def _rwkv_history_stable_preset_ids(reviewer: object) -> dict[str, int]:
    stable_preset_ids: dict[str, int] = {}
    overlay = _fsrs_preset_overlay_config(reviewer)
    if overlay is not None:
        for key in ("presets", "rules", "simulator_rules"):
            items = overlay.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                preset_id = (
                    item.get("id" if key == "presets" else "preset_id")
                    if isinstance(item, dict)
                    else None
                )
                if isinstance(preset_id, str) and preset_id:
                    stable_preset_ids[preset_id] = _stable_preset_id(preset_id)
    return stable_preset_ids


def _rwkv_first_review_uses_creation_by_config_id(reviewer: object) -> dict[int, bool]:
    # Both native validation and preparation need Python's effective policy,
    # including legacy settings absent from Rust's structured deck config.
    return {
        config_id: uses_creation
        for config_id, uses_creation in settings._rwkv_first_review_elapsed_config_key(
            reviewer
        )
        if isinstance(config_id, int) and isinstance(uses_creation, bool)
    }


def _historical_deck_configs_by_deck_id(
    reviewer: object,
    rows: Iterable[Sequence[object]],
) -> dict[int, object | None]:
    deck_ids = sorted(
        {
            deck_id
            for row in rows
            if len(row) >= 4
            and isinstance((deck_id := row[3]), int)
            and not isinstance(deck_id, bool)
        }
    )
    return {
        deck_id: settings._deck_config_for_deck_id(reviewer, deck_id)
        for deck_id in deck_ids
    }


def _historical_deck_config_ids_by_card(
    reviewer: object,
    rows: Iterable[Sequence[object]],
    *,
    deck_configs_by_deck_id: Mapping[int, object | None] | None = None,
) -> dict[int, int | str | None]:
    preset_ids: dict[int, int | str | None] = {}
    deck_config_ids: dict[int, int | None] = {}
    for row in rows:
        if len(row) < 4:
            continue
        card_id = row[1]
        deck_id = row[3]
        if not isinstance(card_id, int) or not isinstance(deck_id, int):
            continue
        if deck_id not in deck_config_ids:
            deck_config = (
                deck_configs_by_deck_id[deck_id]
                if deck_configs_by_deck_id is not None
                and deck_id in deck_configs_by_deck_id
                else settings._deck_config_for_deck_id(reviewer, deck_id)
            )
            config_id = deck_config.get("id") if isinstance(deck_config, dict) else None
            deck_config_ids[deck_id] = config_id if isinstance(config_id, int) else None
        preset_ids.setdefault(card_id, deck_config_ids[deck_id])
    return preset_ids


def _historical_preset_rules(
    reviewer: object,
    *,
    card_id: int | None = None,
) -> list[RwkvHistoricalPresetRule]:
    overlay = _fsrs_preset_overlay_config(reviewer)
    if overlay is None:
        return []

    simulator_rules = overlay.get("simulator_rules")
    if not isinstance(simulator_rules, list):
        return []

    rules: list[RwkvHistoricalPresetRule] = []
    for raw_rule in simulator_rules:
        if not isinstance(raw_rule, dict):
            continue
        preset_id = raw_rule.get("preset_id")
        if not isinstance(preset_id, str) or not preset_id:
            continue

        search = raw_rule.get("search")
        search_text = (
            search.strip() if isinstance(search, str) and search.strip() else None
        )
        card_ids = _historical_preset_rule_card_ids(
            reviewer, search_text, card_id=card_id
        )
        if search_text is not None and card_ids is None:
            continue

        min_reps = _int_value(raw_rule.get("min_reps"))
        max_reps = _int_value(raw_rule.get("max_reps"))
        min_interval_days = _float_value(raw_rule.get("min_interval_days"))
        max_interval_days = _float_value(raw_rule.get("max_interval_days"))
        if (
            min_reps is None
            and max_reps is None
            and min_interval_days is None
            and max_interval_days is None
        ):
            continue

        rules.append(
            RwkvHistoricalPresetRule(
                preset_id=preset_id,
                search=search_text,
                card_ids=card_ids,
                min_reps=min_reps,
                max_reps=max_reps,
                min_interval_days=min_interval_days,
                max_interval_days=max_interval_days,
            )
        )

    return rules


def _fsrs_preset_overlay_config(reviewer: object) -> dict[str, object] | None:
    col = common._collection(reviewer)
    get_config = getattr(col, "get_config", None)
    if not callable(get_config):
        return None

    try:
        overlay = get_config(constants._FSRS_PRESET_OVERLAY_CONFIG_KEY)
    except Exception:
        logger.debug("failed to read FSRS preset overlay for RWKV historical replay")
        return None

    return overlay if isinstance(overlay, dict) else None


def _historical_preset_rule_card_ids(
    reviewer: object,
    search: str | None,
    *,
    card_id: int | None = None,
) -> frozenset[int] | None:
    if search is None:
        return None

    col = common._collection(reviewer)
    find_cards = getattr(col, "find_cards", None)
    if not callable(find_cards):
        return None

    try:
        card_ids = find_cards(
            f"({search}) cid:{card_id}" if card_id is not None else search,
            order=False,
        )
    except Exception:
        logger.debug(
            "failed to evaluate RWKV historical preset rule search: search=%r",
            search,
        )
        return None

    return frozenset(card_id for card_id in card_ids if isinstance(card_id, int))


def _fsrs_preset_overlay_has_routing_rules(reviewer: object) -> bool:
    return _fsrs_preset_overlay_routing_rules_active(
        reviewer,
        unavailable=True,
        reason="collection content mutation",
    )


def _fsrs_preset_overlay_has_known_routing_rules(reviewer: object) -> bool:
    """Return true only when the collection explicitly reports routing rules."""

    return _fsrs_preset_overlay_routing_rules_active(
        reviewer,
        unavailable=False,
        reason="review answer",
    )


def _fsrs_preset_overlay_routing_rules_active(
    reviewer: object,
    *,
    unavailable: bool,
    reason: str,
) -> bool:
    col = common._collection(reviewer)
    get_config = getattr(col, "get_config", None)
    if not callable(get_config):
        return unavailable

    try:
        overlay = get_config(constants._FSRS_PRESET_OVERLAY_CONFIG_KEY)
    except Exception:
        logger.debug(
            "failed to inspect FSRS preset overlay after %s",
            reason,
            exc_info=True,
        )
        return unavailable

    if not isinstance(overlay, dict):
        return False
    return any(
        isinstance(rules, list) and bool(rules)
        for rules in (
            overlay.get("rules"),
            overlay.get("simulator_rules"),
        )
    )
