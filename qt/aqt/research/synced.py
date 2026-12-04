# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Participation settings shared by the collection's devices, in the collection config (needs only anki).

One key holds the settings for the whole collection: every device running this version takes part while they are
on. Config syncs as a whole snapshot (the more recently modified side wins), so another device's older copy can
overwrite the value; each participating device keeps its own copy (store.py) and the newer of the two wins, written
back when the collection's is older or missing. The time of the last deletion of the history travels with the
settings, so it is never lost while one device remembers it.
"""

from __future__ import annotations

from dataclasses import replace

from anki.collection import Collection

from .store import CONSENT_VERSION, ResearchStore, Settings, now_ms

SETTINGS_KEY = "randomizedReviews"
# The answer to the one-time invitation, for every device of the collection: "joined" or "declined".
INVITATION_KEY = "randomizedReviewsInvitation"


def collection_settings(col: Collection) -> Settings | None:
    value = col.get_config(SETTINGS_KEY, None)
    return Settings.from_dict(value) if isinstance(value, dict) else None


def push(col: Collection, store: ResearchStore) -> None:
    """Write this device's settings to the collection."""
    value = store.settings.to_dict()
    if col.get_config(SETTINGS_KEY, None) != value:
        col.set_config(SETTINGS_KEY, value)


def wants_store(col: Collection) -> bool:
    """Whether a device without a history should start taking part: the collection's settings are on, with consent to
    the current terms (a new or reinstalled device)."""
    s = collection_settings(col)
    return bool(s and s.enabled and s.consent_version == CONSENT_VERSION)


def change(col: Collection, store: ResearchStore, settings: Settings) -> None:
    """The user changed the settings on this device: save them, newer than any other copy, and share them."""
    at = now_ms()
    settings.changed_ms = max(at, store.settings.changed_ms + 1)
    store.apply(settings, at)
    push(col, store)


def follow(col: Collection, store: ResearchStore) -> tuple[bool, int]:
    """Bring this device's settings and the collection's together: the newer copy wins, and this device's is written
    back when it is the newer one. The deletion time is the later of the two either way, so a change made on a
    device that had not seen a deletion yet never undoes it. Returns (whether this device's settings changed, the
    deletion time this device has not applied yet, or 0)."""
    theirs = collection_settings(col)
    mine = store.settings
    deleted = max(mine.deleted_ms, theirs.deleted_ms if theirs else 0)
    newly_deleted = deleted if deleted > mine.deleted_ms else 0
    if theirs is None or theirs.changed_ms <= mine.changed_ms:
        if newly_deleted:
            store.apply(replace(mine, deleted_ms=deleted), now_ms())
        if store.settings.changed_ms and (
            theirs is None
            or theirs.changed_ms < mine.changed_ms
            or theirs.deleted_ms < deleted
        ):
            push(col, store)
        return bool(newly_deleted), newly_deleted
    store.apply(replace(theirs, deleted_ms=deleted), now_ms())
    if theirs.deleted_ms < deleted:
        push(col, store)
    return True, newly_deleted
