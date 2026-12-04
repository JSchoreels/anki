# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Desktop glue: the answer hook, the RWKV-Instant target filter, settings and history around profile and sync."""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

from anki.scheduler_pb2 import CardAnswer
from aqt import gui_hooks

from . import adapters, assignment, history, synced
from . import policy as pol
from .assignment import Assignment
from .store import ResearchStore, Settings, now_ms, store_path

if TYPE_CHECKING:
    from anki.cards import Card
    from anki.collection import OpChanges
    from aqt.main import AnkiQt
    from aqt.reviewer import Reviewer

logger = logging.getLogger(__name__)

_mw: AnkiQt | None = None
_store: ResearchStore | None = None
_store_profile: str | None = None
# Pending assignments of any device, by card: read from the cards when the profile opens, after a sync and after
# operations other than answers, and updated for the answered card after each answer. The target filter may run on
# a background thread, so they are guarded by a lock, as are the targets it last resolved and applied (Card Info).
_pending: dict[int, Assignment] = {}
_applied: dict[int, float] = {}
_resolved: dict[int, float] = {}
_lock = threading.Lock()
# cards answered since the last refresh (their assignment may have started or ended)
_answered: set[int] = set()


def profile_folder(mw: AnkiQt) -> str | None:
    try:
        return mw.pm.profileFolder() if mw.pm.profile is not None else None
    except Exception:
        return None


def current_store(mw: AnkiQt | None, create: bool = False) -> ResearchStore | None:
    """The open profile's history. Created only when taking part (create=True)."""
    global _store, _store_profile
    folder = profile_folder(mw) if mw is not None else None
    if folder is None:
        return None
    if _store_profile != folder:
        close_store()
        _store_profile = folder
    if _store is None:
        path = store_path(folder)
        try:
            _store = (
                ResearchStore(path) if create else ResearchStore.open_existing(path)
            )
        except Exception:
            logger.exception("randomized review history unavailable")
            _store = None
    return _store


def close_store() -> None:
    global _store, _store_profile
    if _store is not None:
        _store.close()
    _store, _store_profile = None, None
    _answered.clear()
    with _lock:
        _pending.clear()
        _applied.clear()
        _resolved.clear()
    _register_target_filter(False)


# --- pending assignments and the target filter --------------------------------------------------------------------


def _register_target_filter(active: bool) -> None:
    """Registered only while an assignment is pending, so RWKV's target resolution takes its unchanged path
    otherwise. When registered, it runs last."""
    hook = gui_hooks.rwkv_review_will_use_target_retentions
    hook.remove(on_target_retentions)
    if active:
        hook.append(on_target_retentions)


def on_target_retentions(target_retentions: dict[int, float]) -> dict[int, float]:
    """rwkv_review_will_use_target_retentions: move the normally resolved target of cards with a pending assignment.
    Never touches the collection."""
    with _lock:
        for cid, a in _pending.items():
            target = target_retentions.get(cid)
            if target is not None:
                _resolved[cid] = target
                target_retentions[cid] = _applied[cid] = pol.instant_target(target, a.m)
    return target_retentions


def _deleted_ms(col) -> int:  # type: ignore[no-untyped-def]
    s = synced.collection_settings(col)
    return max(s.deleted_ms if s else 0, _store.settings.deleted_ms if _store else 0)


def refresh(col, scan: bool) -> None:  # type: ignore[no-untyped-def]
    """Bring the pending assignments up to date: all cards carrying one (scan), else only those known to be pending
    and those answered since. When they changed, RWKV rebuilds its cached targets."""
    if col is None:
        return
    try:
        if scan:
            if (
                not _pending
                and _store is None
                and col.get_config(synced.SETTINGS_KEY, None) is None
            ):
                fresh: dict[int, Assignment] = {}  # this collection never took part
            else:
                fresh = assignment.pending_of(col, assignment.cards_with_field(col))
        else:
            with _lock:
                known = set(_pending)
            fresh = assignment.pending_of(
                col, assignment.fields_of(col, known | _answered)
            )
        deleted = _deleted_ms(col)
        fresh = {c: a for c, a in fresh.items() if a.at_ms >= deleted}
    except Exception:
        logger.exception("could not read pending randomized reviews")
        return
    _answered.clear()
    with _lock:
        if fresh == _pending:
            return
        _pending.clear()
        _pending.update(fresh)
        for cid in [c for c in _applied if c not in fresh]:
            del _applied[cid]
            _resolved.pop(cid, None)
    _register_target_filter(bool(fresh))
    if _mw is not None:
        try:
            from aqt import rwkv_scheduler

            rwkv_scheduler.target_retentions_did_change(_mw)
        except Exception:
            logger.exception("could not refresh RWKV targets")


def pending(card_id: int) -> Assignment | None:
    with _lock:
        return _pending.get(card_id)


def target_now(card_id: int) -> tuple[float, float] | None:
    """The target RWKV-Instant last resolved for the card, and the one it used instead."""
    with _lock:
        if card_id in _pending and card_id in _applied:
            return _resolved[card_id], _applied[card_id]
    return None


def pending_ids() -> list[int]:
    with _lock:
        return list(_pending)


# --- answers and operations -----------------------------------------------------------------------------------------


def _dynamic_targets(reviewer: Reviewer) -> list[float] | None:
    states = getattr(getattr(reviewer, "_v3", None), "states", None)
    if states is not None and getattr(
        states, "dynamic_desired_retention_enabled", False
    ):
        return list(states.dynamic_desired_retentions)
    return None


def on_commit_answer(answer: CardAnswer, reviewer: Reviewer, card: Card) -> CardAnswer:
    mw = getattr(reviewer, "mw", None)
    if mw is None or getattr(mw, "col", None) is None:
        return answer
    store = current_store(mw)
    try:
        adapters.apply(mw.col, store, card, answer, _dynamic_targets(reviewer))
    except Exception:
        logger.exception("randomized reviews failed; answer left ordinary")
    _answered.add(card.id)
    return answer


def on_operation_did_execute(changes: OpChanges, initiator: object | None) -> None:
    """After an answer, only the answered card can have changed; after anything else that changes cards (undo,
    redo, Set Due Date, Browser edits), any card can."""
    if not getattr(changes, "card", False) or _mw is None:
        return
    from aqt.reviewer import Reviewer

    refresh(getattr(_mw, "col", None), scan=not isinstance(initiator, Reviewer))


def ensure_last() -> None:
    """Run after every other answer filter, so the baseline is the fully customized answer (add-ons register
    their filters while loading, before the profile opens)."""
    hook = gui_hooks.reviewer_will_commit_answer
    hook.remove(on_commit_answer)
    hook.append(on_commit_answer)


# --- settings, history, profile and sync --------------------------------------------------------------------------


def follow_collection(mw: AnkiQt) -> ResearchStore | None:
    """Apply the collection's settings on this device: start taking part when they are on (a new or reinstalled
    device), follow changes made on other devices, and delete history the user deleted on another device."""
    col = mw.col
    store = current_store(mw)
    try:
        if store is None:
            if not synced.wants_store(col):
                return None
            store = current_store(mw, create=True)
            if store is None:
                return None
            follow(col, store)
            _joined_later()
            return store
        follow(col, store)
    except Exception:
        logger.exception("randomized review settings could not be applied")
    return store


def follow(col, store: ResearchStore) -> None:  # type: ignore[no-untyped-def]
    """Follow the collection's settings. A deletion seen for the first time deletes the history made before it: this
    device's, and the files holding it. When participation stopped, the history not yet in a file is written now."""
    was_enabled = store.settings.enabled
    _, deleted = synced.follow(col, store)
    if deleted:
        store.delete_before(deleted)
        try:
            history.remove_deleted(col, deleted, store.device)
        except Exception:
            logger.exception("randomized review history files could not be removed")
    if deleted or (was_enabled and not store.settings.enabled):
        update_history(col, store, force=True)


def change_settings(col, store: ResearchStore, settings: Settings) -> None:  # type: ignore[no-untyped-def]
    """The user changed the settings on this device: save and share them. Pausing writes the history not yet in a
    file."""
    was_enabled = store.settings.enabled
    synced.change(col, store, settings)
    if was_enabled and not settings.enabled:
        update_history(col, store, force=True)


def leave(col, store: ResearchStore, delete: bool) -> None:  # type: ignore[no-untyped-def]
    """Stop taking part on every device (the settings are the collection's), and withdraw consent: taking part again
    asks for it again. Pending assignments run until each card's next review. Deleting also removes the history:
    this device's, every device's files in the media folder (each other device deletes its own when it next sees
    the change), and every pending assignment, which ends changed RWKV-Instant targets (intervals already given keep
    their due dates)."""
    from dataclasses import replace

    at = now_ms()
    settings = replace(store.settings, enabled=False, consent_version="")
    if delete:
        settings.deleted_ms = at
    synced.change(col, store, settings)
    if delete:
        store.delete_before(settings.deleted_ms)
        try:
            history.remove_deleted(col, settings.deleted_ms, store.device)
        except Exception:
            logger.exception("randomized review history files could not be removed")
        adapters.clear_all(col)
    # leaving: the history not yet in a file is written now (after a deletion, the part made after it)
    update_history(col, store, force=True)
    refresh(col, scan=True)


def update_history(col, store: ResearchStore | None, force: bool = False) -> None:  # type: ignore[no-untyped-def]
    """Copy this device's history not yet in a file into the media folder (best effort). Before each sync, whether or
    not this device still takes part, so nothing made here is left out."""
    if store is None or col is None or getattr(col, "db", None) is None:
        return
    try:
        history.update(col, store, force)
    except Exception:
        logger.exception("randomized review history could not be written")


def on_profile_open() -> None:
    ensure_last()
    if _mw is None or getattr(_mw, "col", None) is None:
        return
    store = follow_collection(_mw)
    refresh(_mw.col, scan=True)
    if store is None:
        _invite_later()
    elif store.settings.enabled and not store.consent_current():
        _ask_consent_later()


def on_sync_will_start() -> None:
    if _mw is not None and getattr(_mw, "col", None) is not None:
        update_history(_mw.col, current_store(_mw))


def on_sync_did_finish() -> None:
    """A sync can bring other devices' settings, assignments and answers, or replace the collection."""
    global _sync_finished
    _sync_finished = True
    on_profile_open()


def on_profile_will_close() -> None:
    global _invitation, _sync_finished, _consent_asked
    _invitation = ""
    _sync_finished = False
    _consent_asked = False
    close_store()


# Whether a sync finished in this profile session (successful or not: Anki's hook does not say).
_sync_finished = False


def synced_this_session(mw: AnkiQt) -> bool:
    """For the invitation: a profile that syncs is invited only after a sync this session, so the answer given on
    another device is known first."""
    sync_auth = getattr(mw.pm, "sync_auth", None)
    return _sync_finished or sync_auth is None or sync_auth() is None


# --- Card Info ------------------------------------------------------------------------------------------------------


def _question_showing(card_id: int) -> bool:
    """The reviewer is showing this card's question: research details stay hidden until it is graded."""
    mw = _mw
    reviewer = getattr(mw, "reviewer", None)
    current = getattr(reviewer, "card", None)
    return (
        getattr(mw, "state", None) == "review"
        and current is not None
        and current.id == card_id
        and getattr(reviewer, "state", None) == "question"
    )


def _date(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def card_info_rows(
    col, store: ResearchStore | None, card_id: int
) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    """(label, value) rows: the card's randomized reviews from every device, newest first."""
    tr = col.tr
    if _question_showing(card_id):
        return [
            (tr.qt_misc_research_card_hidden_label(), tr.qt_misc_research_card_hidden())
        ]
    rows: list[tuple[str, str]] = []
    if store is not None and adapters.exclusion(col, store.settings, card_id):
        rows.append(
            (tr.qt_misc_research_card_record(), tr.qt_misc_research_card_excluded())
        )
    entries = history.entries(col, store, [card_id])
    shown = 5
    for number, e in reversed(list(enumerate(entries, start=1))[-shown:]):
        label = (
            tr.qt_misc_research_card_change_active(number=number)
            if e.outcome.status == "pending" and e.record.cancelled_ms is None
            else tr.qt_misc_research_card_change(number=number)
        )
        rows.append((label, history.entry_text(col, e)))
    if len(entries) > shown:
        rows.append(
            (
                tr.qt_misc_research_card_earlier_label(),
                tr.qt_misc_research_card_earlier(count=len(entries) - shown),
            )
        )
    now = target_now(card_id)
    if now is not None:
        rows.insert(
            0,
            (
                tr.qt_misc_research_card_target_now(),
                tr.qt_misc_research_card_target_now_value(
                    rule=adapters.target_text(now[0]),
                    current=adapters.target_text(now[1]),
                ),
            ),
        )
    return rows


def on_card_info_rows(rows: list, card: Card) -> None:  # type: ignore[type-arg]
    try:
        store = current_store(_mw)
        if (
            store is None
            and pending(card.id) is None
            and assignment.KEY not in card.custom_data
        ):
            return
        from aqt.browser.card_info import CardInfoRow

        for label, value in card_info_rows(card.col, store, card.id):
            rows.append(CardInfoRow(label, value))
    except Exception:
        logger.exception("randomized review card info failed")


# --- invitation and consent -----------------------------------------------------------------------------------------

# The invitation for campaign donors this profile session: "" not yet shown, "waiting" to be shown, "done" shown
# or left for a later startup.
_invitation = ""


def _invite_later() -> None:
    """Invite a campaign donor who has never answered, once (ui.invite), when the deck browser is shown and nothing
    else is. Not at a startup where the campaign's own reminder is due."""
    global _invitation
    if _invitation or _mw is None or not hasattr(_mw, "progress"):
        return
    from . import ui

    if not ui.invitation_due(_mw) or not synced_this_session(_mw):
        return
    if ui.campaign_prompt_due(_mw):
        _invitation = "done"
        return
    _invitation = "waiting"

    def show() -> None:
        global _invitation
        _invitation = "done" if _mw is not None and ui.invite(_mw) else ""

    _mw.progress.single_shot(1500, show)


def on_state_did_change(new_state: str, _old_state: str) -> None:
    if new_state == "deckBrowser":
        _invite_later()


_consent_asked = False


def _ask_consent_later() -> None:
    """Participants who consented to other terms are asked once per session to consent to the current ones. Until
    they do, nothing is randomized; declining pauses participation."""
    global _consent_asked
    if _consent_asked or _mw is None or not hasattr(_mw, "progress"):
        return
    _consent_asked = True

    def ask() -> None:
        from . import ui

        ui.ask_consent(_mw)

    _mw.progress.single_shot(500, ask)


def _joined_later() -> None:
    """Tell the user once that this device now takes part, as their other devices do."""
    if _mw is None or not hasattr(_mw, "progress"):
        return

    def tell() -> None:
        from aqt.utils import tooltip

        if _mw is not None and getattr(_mw, "col", None) is not None:
            tooltip(_mw.col.tr.qt_misc_research_joined(), period=6000, parent=_mw)

    _mw.progress.single_shot(1500, tell)


def install(mw: AnkiQt) -> None:
    global _mw
    _mw = mw
    ensure_last()
    gui_hooks.profile_did_open.append(on_profile_open)
    gui_hooks.profile_will_close.append(on_profile_will_close)
    gui_hooks.sync_will_start.append(on_sync_will_start)
    gui_hooks.sync_did_finish.append(on_sync_did_finish)
    gui_hooks.operation_did_execute.append(on_operation_did_execute)
    gui_hooks.state_did_change.append(on_state_did_change)
    gui_hooks.card_info_will_add_rows.append(on_card_info_rows)
    from . import browser

    gui_hooks.browser_menus_did_init.append(browser.on_browser_menus)
