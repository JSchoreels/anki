# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import aqt
import aqt.rwkv_scheduler
from anki.collection import Progress
from anki.decks import UpdateDeckConfigs, UpdateDeckConfigsMode
from aqt.deckoptions import DeckOptionsDialog
from aqt.operations import CollectionSession
from aqt.progress import ProgressBarUpdate, ProgressUpdate
from aqt.utils import show_warning, tr


def _validate_rwkv_profile_settings(input: UpdateDeckConfigs) -> None:
    from aqt.rwkv_model import RWKV_MODELS
    from aqt.rwkv_precision import RWKV_STATE_PRECISIONS

    if input.HasField("rwkv_profile_settings"):
        settings = input.rwkv_profile_settings
        if settings.model not in RWKV_MODELS:
            raise ValueError("Unsupported RWKV prediction model")
        if settings.state_precision not in RWKV_STATE_PRECISIONS:
            raise ValueError("Unsupported RWKV storage precision")


def _save_profile_settings(input: UpdateDeckConfigs) -> dict[str, Any] | None:
    """Return the old profile if the active models need refreshing."""
    if not input.HasField("rwkv_profile_settings"):
        return None

    from aqt.rwkv_model import (
        RWKV_MODEL_KEY,
        RWKV_OLD_SPECIALIZED_INSTANT_MODEL_KEY,
        RWKV_SINGLE_MODEL_KEY,
        model_for_profile,
        single_model_for_profile,
    )
    from aqt.rwkv_precision import RWKV_STATE_PRECISION_KEY

    profile = aqt.mw.pm.profile
    assert profile is not None
    previous_profile = dict(profile)
    models_changed = (
        model_for_profile(profile) != input.rwkv_profile_settings.model
        or single_model_for_profile(profile) != input.rwkv_profile_settings.single_model
    )
    profile[RWKV_MODEL_KEY] = input.rwkv_profile_settings.model
    profile[RWKV_STATE_PRECISION_KEY] = input.rwkv_profile_settings.state_precision
    profile[RWKV_SINGLE_MODEL_KEY] = input.rwkv_profile_settings.single_model
    # The former opt-in toggle meant the opposite: never read again.
    profile.pop(RWKV_OLD_SPECIALIZED_INSTANT_MODEL_KEY, None)
    try:
        aqt.mw.pm.save()
    except Exception:
        profile.clear()
        profile.update(previous_profile)
        raise
    return previous_profile if models_changed else None


def _on_update_deck_configs_success(
    input: UpdateDeckConfigs,
    *,
    close_on_success: bool,
    window: DeckOptionsDialog | None = None,
    after_save: Callable[[int], object] | None = None,
) -> None:
    if input.mode == UpdateDeckConfigsMode.UPDATE_DECK_CONFIGS_MODE_COMPUTE_ALL_PARAMS:
        return

    session = CollectionSession(aqt.mw)
    try:
        previous_profile = _save_profile_settings(input)
    except Exception as exc:
        # The collection has committed. Refresh its generated preset IDs and
        # one-time options while preserving the unsaved profile selections.
        if window and window.web:
            window.web.eval("anki.deckOptionsSaved(true);")
        show_warning(
            f"{tr.profiles_deck_options_partial_save()}\n\n{exc}",
            parent=window or aqt.mw,
        )
        return

    if previous_profile is not None:
        aqt.rwkv_scheduler.rwkv_profile_models_did_change(
            aqt.mw, previous_profile=previous_profile
        )

    # The model change prompt can run a nested event loop.
    if not session.is_current():
        return
    if window and window.web:
        if close_on_success:
            window.reject()
        else:
            window.web.eval("anki.deckOptionsSaved();")
    if after_save:
        after_save(input.target_deck_id)


def deck_options_progress() -> Callable[[Progress, ProgressUpdate], None]:
    completed_preset_names: set[str] = set()
    preset_log: list[str] = []
    zero_review_skip_logged = False
    first_progress_at: float | None = None
    smoothed_remaining: float | None = None
    preset_started_at: dict[str, float] = {}

    def format_elapsed_time(seconds: float) -> str:
        seconds = int(max(seconds, 0))
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}h {minutes:02d}m {seconds:02d}s"
        if minutes:
            return f"{minutes}m {seconds:02d}s"
        return f"{seconds}s"

    def review_weighted_progress(progress: Any) -> tuple[int, float]:
        total_reviews = sum(
            preset.reviews for preset in progress.presets if not preset.skipped
        )
        completed_reviews = 0.0
        for preset in progress.presets:
            if preset.skipped:
                continue
            if preset.finished:
                completed_reviews += preset.reviews
            elif preset.total:
                completed_reviews += preset.reviews * preset.current / preset.total
        return total_reviews, completed_reviews

    def on_progress(progress: Progress, update: ProgressUpdate) -> None:
        nonlocal first_progress_at, smoothed_remaining, zero_review_skip_logged
        if progress.HasField("compute_memory"):
            val = progress.compute_memory
            update.max = val.total_cards
            update.value = val.current_cards
            update.label = val.label
        elif progress.HasField("compute_params"):
            val2 = progress.compute_params
            # prevent an indeterminate progress bar from appearing at the start of each preset
            update.max = max(val2.total, 1)
            update.value = val2.current
            pct = str(int(val2.current / val2.total * 100) if val2.total > 0 else 0)
            label = tr.deck_config_optimizing_preset(
                current_count=val2.current_preset, total_count=val2.total_presets
            )
            if val2.reviews:
                reviews = tr.deck_config_percent_of_reviews(
                    pct=pct, reviews=val2.reviews
                )
                reviews += (
                    f" (long-term: {val2.long_term_reviews}, "
                    f"same-day: {val2.short_term_reviews})"
                )
            else:
                reviews = tr.qt_misc_processing()

            update.label = label + "\n" + reviews
        elif progress.HasField("compute_all_params"):
            val3 = progress.compute_all_params
            now = time.monotonic()
            if first_progress_at is None:
                first_progress_at = now
            update.max = max(val3.total, 1)
            update.value = val3.current
            pct = str(int(val3.current / val3.total * 100) if val3.total > 0 else 0)
            total_reviews, completed_reviews = review_weighted_progress(val3)
            elapsed = now - first_progress_at
            label_parts = [
                f"Optimizing presets: {val3.current}/{val3.total} ({pct}%)",
                f"elapsed: {format_elapsed_time(elapsed)}",
            ]
            if 0 < completed_reviews < total_reviews:
                remaining = (
                    elapsed * (total_reviews - completed_reviews) / completed_reviews
                )
                if smoothed_remaining is None:
                    smoothed_remaining = remaining
                else:
                    smoothed_remaining = smoothed_remaining * 0.85 + remaining * 0.15
                label_parts.append(
                    f"remaining: {format_elapsed_time(smoothed_remaining)}"
                )
            update.label = " | ".join(label_parts)
            skipped_count = sum(1 for preset in val3.presets if preset.skipped)
            if skipped_count and not zero_review_skip_logged:
                preset_log.append(f"[SKIP] {skipped_count} Presets with 0 reviews")
                zero_review_skip_logged = True
            for preset in val3.presets:
                if not preset.finished and not preset.skipped and preset.total > 0:
                    preset_started_at.setdefault(preset.name, now)
                if preset.name in completed_preset_names:
                    continue
                if preset.skipped:
                    completed_preset_names.add(preset.name)
                elif preset.finished:
                    started_at = preset_started_at.get(preset.name, first_progress_at)
                    duration = format_elapsed_time(now - started_at)
                    preset_log.append(
                        f"[DONE] {preset.name} - {duration} "
                        f"({preset.reviews} reviews, "
                        f"long-term: {preset.long_term_reviews}, "
                        f"same-day: {preset.short_term_reviews})"
                    )
                    completed_preset_names.add(preset.name)
            update.details = "\n".join(preset_log[-12:]) if preset_log else None
            update.bars = [
                ProgressBarUpdate(
                    label=f"{preset.name} ({preset.reviews} reviews)",
                    value=preset.current if preset.total else int(preset.finished),
                    max=max(preset.total, 1),
                )
                for preset in sorted(
                    (
                        preset
                        for preset in val3.presets
                        if not preset.finished and preset.total > 0
                    ),
                    key=lambda preset: preset.reviews,
                    reverse=True,
                )
            ]
        else:
            return
        if update.user_wants_abort:
            update.abort = True

    return on_progress
