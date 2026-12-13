# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Read collection and deck settings for review and scoring."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import cast

from aqt.rwkv import common, constants, runtime_state
from aqt.rwkv.common import logger
from aqt.rwkv.contracts import RwkvReviewInputBatchBuild, _RwkvCollectionConfigState
from aqt.rwkv_types import RwkvReviewInput


def rwkv_review_enabled(
    reviewer: object,
    card: object,
) -> bool:
    deck_config = _deck_config_for_deck_id(reviewer, common._deck_id(card))
    return isinstance(deck_config, dict) and _rwkv_review_config_enabled(deck_config)


def rwkv_review_active(
    reviewer: object,
    card: object,
) -> bool:
    return _rwkv_review_active_deck_config(reviewer, card) is not None


def _rwkv_collection_config_state(
    reviewer: object,
) -> _RwkvCollectionConfigState:
    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    all_config = getattr(decks, "all_config", None)
    if not callable(all_config):
        return _RwkvCollectionConfigState(False, False)

    try:
        configs = all_config()
    except Exception:
        logger.debug("failed to read deck configs for RWKV collection state")
        return _RwkvCollectionConfigState(False, False)

    review_enabled = False
    dynamic_preset_replay_enabled = False
    curve_enabled = False
    instant_enabled = False
    for config in configs:
        if not isinstance(config, dict) or not _rwkv_review_config_active(config):
            continue
        review_enabled = True
        curve_enabled = curve_enabled or _rwkv_review_config_enabled(config)
        instant_enabled = instant_enabled or _rwkv_review_instant_order_enabled(config)
        if _rwkv_review_dynamic_preset_replay(config):
            dynamic_preset_replay_enabled = True

    get_config = getattr(col, "get_config", None)
    if callable(get_config):
        try:
            setting = get_config("rwkvDynamicPresetReplay")
            if isinstance(setting, bool):
                dynamic_preset_replay_enabled = setting
        except Exception:
            logger.debug("failed to read global RWKV dynamic preset replay setting")

    return _RwkvCollectionConfigState(
        review_enabled=review_enabled,
        dynamic_preset_replay_enabled=dynamic_preset_replay_enabled,
        curve_enabled=curve_enabled,
        instant_enabled=instant_enabled,
    )


def _rwkv_review_active_deck_config(
    reviewer: object,
    card: object,
) -> dict[str, object] | None:
    deck_id = common._deck_id(card)
    deck_config = _deck_config_for_deck_id(reviewer, deck_id)
    if not isinstance(deck_config, dict):
        return None

    return deck_config if _rwkv_review_config_active(deck_config) else None


def _deck_config_for_deck_id(
    reviewer: object,
    deck_id: int | None,
) -> object | None:
    if deck_id is None:
        return None

    mw = getattr(reviewer, "mw", None)
    col = getattr(mw, "col", None)
    decks = getattr(col, "decks", None)
    config_dict_for_deck_id = getattr(decks, "config_dict_for_deck_id", None)
    if not callable(config_dict_for_deck_id):
        return None

    try:
        return config_dict_for_deck_id(deck_id)
    except Exception:
        logger.debug("failed to read deck config for RWKV review input")
        return None


def _rwkv_review_config_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewEnabled", "rwkv_review_enabled"
    )
    if isinstance(value, bool):
        return value

    return False


def _rwkv_review_enforce_grade_order_config(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_enforce_grade_order")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewEnforceGradeOrder",
        "rwkv_review_enforce_grade_order",
    )
    return value if isinstance(value, bool) else True


def _rwkv_review_config_active(deck_config: dict[str, object]) -> bool:
    return _rwkv_review_config_enabled(
        deck_config
    ) or _rwkv_review_instant_order_enabled(deck_config)


def _rwkv_dynamic_preset_replay_enabled_for_collection(reviewer: object) -> bool:
    return _rwkv_collection_config_state(reviewer).dynamic_preset_replay_enabled


def _rwkv_first_review_elapsed_config_key(
    reviewer: object,
) -> list[list[object]]:
    col = common._collection(reviewer)
    decks = getattr(col, "decks", None)
    all_config = getattr(decks, "all_config", None)
    if not callable(all_config):
        return []

    try:
        configs = all_config()
    except Exception:
        logger.debug("failed to read deck configs for RWKV first review elapsed")
        return []

    key: list[list[object]] = []
    for index, config in enumerate(configs):
        if not isinstance(config, dict):
            continue
        config_id = config.get("id")
        key.append(
            [
                config_id if isinstance(config_id, int) else f"index:{index}",
                _rwkv_review_first_review_elapsed_from_card_creation(config),
            ]
        )

    return sorted(key, key=lambda item: str(item[0]))


def _rwkv_state_precision() -> str:
    # Background jobs share the running backend's precision until it is replaced.
    precision = getattr(runtime_state._reviewer_backend, "state_precision", None)
    if isinstance(precision, str):
        return precision
    from aqt import mw
    from aqt.rwkv_precision import state_precision_for_profile

    return state_precision_for_profile(
        getattr(getattr(mw, "pm", None), "profile", None)
    )


def _rwkv_review_dynamic_preset_replay(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_dynamic_preset_replay")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewDynamicPresetReplay",
        "rwkv_review_dynamic_preset_replay",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_first_review_elapsed_from_card_creation(
    _deck_config: dict[str, object],
) -> bool:
    # Retain legacy storage, but creation time is now always used for queries.
    return True


def _new_gather_uses_retrievability(deck_config: dict[str, object]) -> bool:
    value = deck_config.get(
        "newCardGatherPriority",
        deck_config.get("new_card_gather_priority"),
    )
    return value in (
        constants._NEW_GATHER_PRIORITY_ASCENDING_RETRIEVABILITY,
        constants._NEW_GATHER_PRIORITY_DESCENDING_RETRIEVABILITY,
    )


def _search_text_explicitly_includes_new_cards(search: str) -> bool:
    return re.search(r"(?<![-\w:])is:new(?![\w:])", search, re.IGNORECASE) is not None


def _rwkv_review_batch_size(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_batch_size")
        if _valid_rwkv_review_batch_size(value):
            return cast(int, value)

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewBatchSize", "rwkv_review_batch_size"
    )
    if _valid_rwkv_review_batch_size(value):
        return cast(int, value)

    return constants._DEFAULT_RWKV_REVIEW_BATCH_SIZE


def _rwkv_review_refresh_interval(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_refresh_interval")
        if _valid_rwkv_review_refresh_interval(value):
            return cast(int, value)

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewRefreshInterval", "rwkv_review_refresh_interval"
    )
    if _valid_rwkv_review_refresh_interval(value):
        return cast(int, value)

    return constants._DEFAULT_RWKV_REVIEW_REFRESH_INTERVAL


def _rwkv_review_refresh_on_exit(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_refresh_on_exit")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config, "rwkvReviewRefreshOnExit", "rwkv_review_refresh_on_exit"
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_instant_order_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_instant_order_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewInstantOrderEnabled",
        "rwkv_review_instant_order_enabled",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_candidate_refresh_enabled(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_candidate_refresh_enabled")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewCandidateRefreshEnabled",
        "rwkv_review_candidate_refresh_enabled",
    )
    return value if isinstance(value, bool) else False


def _rwkv_review_precompute_next_card(deck_config: dict[str, object]) -> bool:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_precompute_next_card")
        if isinstance(value, bool):
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewPrecomputeNextCard",
        "rwkv_review_precompute_next_card",
    )
    return value if isinstance(value, bool) else False


def _rwkv_config_direct_value(
    deck_config: dict[str, object],
    camel_key: str,
    snake_key: str,
) -> object | None:
    return deck_config.get(camel_key, deck_config.get(snake_key))


def _valid_rwkv_review_batch_size(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and constants._MIN_RWKV_REVIEW_BATCH_SIZE
        <= value
        <= constants._MAX_RWKV_REVIEW_BATCH_SIZE
    )


def _valid_rwkv_review_refresh_interval(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and constants._MIN_RWKV_REVIEW_REFRESH_INTERVAL
        <= value
        <= constants._MAX_RWKV_REVIEW_REFRESH_INTERVAL
    )


def _rwkv_existing_other_config_key(root: Mapping[str, object]) -> str | None:
    if isinstance(root.get("jschoreels.rwkv"), dict):
        return "jschoreels.rwkv"
    if isinstance(root.get("jschoreels.fsrs"), dict):
        return "jschoreels.fsrs"
    return None


def _rwkv_other_config(deck_config: dict[str, object]) -> dict[str, object] | None:
    direct = deck_config.get("jschoreels.rwkv", deck_config.get("jschoreels.fsrs"))
    if isinstance(direct, dict):
        return direct

    other = deck_config.get("other")
    if isinstance(other, dict):
        root = other
    elif isinstance(other, (bytes, bytearray)):
        root = _json_object_from_text(other.decode("utf8", errors="ignore"))
    elif isinstance(other, str):
        root = _json_object_from_text(other)
    else:
        return None

    value = root.get("jschoreels.rwkv", root.get("jschoreels.fsrs"))
    return value if isinstance(value, dict) else None


def _json_object_from_text(text: str) -> dict[str, object] | None:
    try:
        value = json.loads(text)
    except Exception:
        return None

    return value if isinstance(value, dict) else None


def _rwkv_review_min_intervening_reviews(deck_config: dict[str, object]) -> int:
    nested = _rwkv_other_config(deck_config)
    if nested is not None:
        value = nested.get("rwkv_review_min_intervening_reviews")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value

    value = _rwkv_config_direct_value(
        deck_config,
        "rwkvReviewMinInterveningReviews",
        "rwkv_review_min_intervening_reviews",
    )
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return constants._DEFAULT_RWKV_REVIEW_MIN_INTERVENING_REVIEWS


def _rwkv_curve_enabled_input_build(
    reviewer: object,
    input_build: RwkvReviewInputBatchBuild,
) -> RwkvReviewInputBatchBuild:
    curve_enabled_by_deck_id: dict[int | None, bool] = {}
    inputs_by_batch_size: dict[int, list[tuple[int, RwkvReviewInput]]] = {}

    for batch_size, inputs in input_build.inputs_by_batch_size.items():
        enabled_inputs: list[tuple[int, RwkvReviewInput]] = []
        for card_id, review_input in inputs:
            deck_id = review_input.identity.deck_id
            if deck_id not in curve_enabled_by_deck_id:
                deck_config = _deck_config_for_deck_id(reviewer, deck_id)
                curve_enabled_by_deck_id[deck_id] = isinstance(
                    deck_config, dict
                ) and _rwkv_review_config_enabled(deck_config)
            if curve_enabled_by_deck_id[deck_id]:
                enabled_inputs.append((card_id, review_input))
        if enabled_inputs:
            inputs_by_batch_size[batch_size] = enabled_inputs

    eligible_cards = sum(len(inputs) for inputs in inputs_by_batch_size.values())
    removed_cards = max(0, input_build.eligible_cards - eligible_cards)
    return replace(
        input_build,
        inputs_by_batch_size=inputs_by_batch_size,
        disabled_config_cards=input_build.disabled_config_cards + removed_cards,
        eligible_cards=eligible_cards,
    )
