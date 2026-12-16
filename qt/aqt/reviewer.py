# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from html import escape
from typing import Any, Literal, Match, Union, cast

import aqt
import aqt.browser
import aqt.operations
import aqt.rwkv_scheduler
import aqt.rwkv_trace
from anki.cards import Card, CardId
from anki.collection import Config, OpChanges, OpChangesWithCount
from anki.errors import NotFoundError
from anki.lang import with_collapsed_whitespace
from anki.scheduler.base import ScheduleCardsAsNew
from anki.scheduler.v3 import (
    CardAnswer,  # noqa: F401 - retained for add-ons
    QueuedCards,
    SchedulingContext,
    SchedulingState,
    SchedulingStates,
    SetSchedulingStatesRequest,
)
from anki.scheduler.v3 import Scheduler as V3Scheduler
from anki.tags import MARKED_TAG
from anki.types import assert_exhaustive
from anki.utils import is_mac
from aqt import AnkiQt, gui_hooks
from aqt.browser.card_info import PreviousReviewerCardInfo, ReviewerCardInfo
from aqt.deckoptions import confirm_deck_then_display_options
from aqt.operations.card import set_card_flag
from aqt.operations.note import remove_notes
from aqt.operations.scheduling import (
    answer_card,
    bury_cards,
    bury_notes,
    forget_cards,
    set_due_date_dialog,
    suspend_cards,
    suspend_note,
)
from aqt.operations.tag import add_tags_to_notes, remove_tags_from_notes
from aqt.profiles import VideoDriver
from aqt.qt import *
from aqt.reviewer_scheduling import RUN_STATE_MUTATION, StateMutation, V3CardInfo
from aqt.rwkv_review_potential import rwkv_review_potential_label
from aqt.sound import av_player, play_clicked_audio, record_audio
from aqt.theme import theme_manager
from aqt.toolbar import BottomBar
from aqt.utils import (
    askUserDialog,
    downArrow,
    qtMenuShortcutWorkaround,
    show_warning,
    tooltip,
    tr,
)

logger = logging.getLogger(__name__)
UNDO_RESTORED_CARD_ANSWER_UNBLOCK_DELAY_MS = 100


def _card_scheduling_state(card: Card) -> tuple[int | None, ...]:
    return tuple(
        getattr(card, name, None)
        for name in ("did", "odid", "queue", "type", "due", "odue", "ivl", "left")
    )


class RefreshNeeded(Enum):
    NOTE_TEXT = auto()
    QUEUES = auto()
    FLAG = auto()


class ReviewerBottomBar:
    def __init__(self, reviewer: Reviewer) -> None:
        self.reviewer = reviewer


def replay_audio(card: Card, question_side: bool) -> None:
    if question_side:
        av_player.play_tags(card.question_av_tags())
    else:
        tags = card.answer_av_tags()
        if card.replay_question_audio_on_answer_side():
            tags = card.question_av_tags() + tags
        av_player.play_tags(tags)


# Counts from the rebuilt queue; its cards list is empty.
_RwkvQueueRefreshCounts = QueuedCards | None
_RwkvQueueRefreshFinisher = Callable[
    [bool | None, _RwkvQueueRefreshCounts],
    None,
]


def _queue_work_trace_fields(work: object, *, deck: bool = True) -> dict[str, Any]:
    "Cheap scalars describing queue scoring work, for the RWKV trace."
    fields: dict[str, Any] = {
        "cache_hits": getattr(work, "cache_hits", None),
        "requests": len(getattr(work, "requests_by_index", ()))
        + len(getattr(work, "resident_inputs_by_index", ())),
    }
    if deck:
        fields["deck_id"] = getattr(work, "deck_id", None)
        fields["runtime_requests"] = fields["requests"]
        fields["state_generation"] = getattr(work, "state_generation", None)
        del fields["requests"]
    return fields


@dataclass
class _RwkvQueueRefreshRequest:
    queued_at: float | None
    answered_card_id: CardId | None
    reason: str
    wait_for_backend: bool
    refresh_remaining_counts: bool
    count_card_id: CardId | None
    count_generation: int | None
    finishers: list[_RwkvQueueRefreshFinisher]

    def coalesce(self, newer: _RwkvQueueRefreshRequest) -> None:
        self.queued_at = newer.queued_at
        self.answered_card_id = newer.answered_card_id
        self.reason = newer.reason
        self.wait_for_backend = self.wait_for_backend or newer.wait_for_backend
        self.refresh_remaining_counts = (
            self.refresh_remaining_counts or newer.refresh_remaining_counts
        )
        self.count_card_id = newer.count_card_id
        self.count_generation = newer.count_generation
        self.finishers.extend(newer.finishers)


@dataclass(frozen=True)
class _RwkvDeferredQueueRefresh:
    queued_at: float
    answered_card_id: CardId


class AnswerAction(Enum):
    BURY_CARD = 0
    ANSWER_AGAIN = 1
    ANSWER_GOOD = 2
    ANSWER_HARD = 3
    SHOW_REMINDER = 4


class QuestionAction(Enum):
    SHOW_ANSWER = 0
    SHOW_REMINDER = 1


class Reviewer:
    _state_mutation: StateMutation | None = None
    _legacy_scheduling_snapshot: bytes = b""

    def __init__(self, mw: AnkiQt) -> None:
        self.mw = mw
        self.web = mw.web
        self.card: Card | None = None
        self.previous_card: Card | None = None
        self._answeredIds: list[CardId] = []
        self._recordedAudio: str | None = None
        self._combining: bool = True
        self._ignore_case: bool = False
        self.typeCorrect: str | None = None  # web init happens before this is set
        self.state: Literal["question", "answer", "transition"] | None = None
        self._refresh_needed: RefreshNeeded | None = None
        self._v3: V3CardInfo | None = None
        self._desired_retention_override: float | None = None
        self._desired_retention_override_is_final = False
        self._qa_update_id = 0
        self._question_update_id: int | None = None
        self._question_rendered = False
        self._answer_update_id: int | None = None
        self._answer_rendered = False
        self._review_actions_blocked = False
        self._review_actions_block_id = 0
        self._qa_transition_active = False
        self._review_answer_actions_blocked = False
        self._review_answer_actions_block_id = 0
        self._review_card_generation = 0
        self._rwkv_remaining_count_override: tuple[int, QueuedCards | None] | None = (
            None
        )
        self._rwkv_deferred_queue_refresh: _RwkvDeferredQueueRefresh | None = None
        self._deferred_deck_count_refresh: Callable[[], None] | None = None
        self._rwkv_empty_queue_refresh: _RwkvDeferredQueueRefresh | None = None
        self._rwkv_empty_queue_recovery_generation: int | None = None
        self._rwkv_empty_queue_recovery_attempted = False
        self._rwkv_after_question_shown_callbacks: list[Callable[[], None]] = []
        self._rwkv_undo_restored_card_active = False
        self._rwkv_undo_restored_card_state: tuple[int | None, ...] | None = None
        self._scheduling_states_pending = False
        self.bottom = BottomBar(mw, mw.bottomWeb)
        self._card_info = ReviewerCardInfo(self.mw)
        self._previous_card_info = PreviousReviewerCardInfo(self.mw)
        self._state_mutation_js = None
        self._reps: int | None = None
        self._show_question_timer: QTimer | None = None
        self._show_answer_timer: QTimer | None = None
        self.auto_advance_enabled = False
        gui_hooks.av_player_did_end_playing.append(self._on_av_player_did_end_playing)

    def _advance_card_generation(self) -> None:
        self._state_mutation = None
        self._legacy_scheduling_snapshot = b""
        self._review_card_generation = getattr(self, "_review_card_generation", 0) + 1

    def show(self) -> None:
        if self.mw.col.sched_ver() == 1 or not self.mw.col.v3_scheduler():
            self.mw.moveToState("deckBrowser")
            show_warning(tr.scheduling_update_required().replace("V2", "v3"))
            return
        self.set_review_actions_blocked(False)
        self._set_review_answer_actions_blocked(False)
        self.mw.setStateShortcuts(self._shortcutKeys())  # type: ignore
        self.web.set_bridge_command(self._linkHandler, self)
        self.bottom.web.set_bridge_command(self._linkHandler, ReviewerBottomBar(self))
        self._state_mutation_js = self.mw.col.get_config("cardStateCustomizer")
        aqt.rwkv_scheduler.configure_reviewer_backend_from_environment()
        self._reps = None
        self._advance_card_generation()
        self._refresh_needed = RefreshNeeded.QUEUES
        self.refresh_if_needed()

    # this is only used by add-ons
    def lastCard(self) -> Card | None:
        if self._answeredIds:
            if not self.card or self._answeredIds[-1] != self.card.id:
                try:
                    return self.mw.col.get_card(self._answeredIds[-1])
                except TypeError:
                    # id was deleted
                    return None
        return None

    def cleanup(self) -> None:
        self._advance_card_generation()
        gui_hooks.reviewer_will_end()
        if (
            self._answeredIds
            and aqt.rwkv_scheduler.reviewer_queue_order_exit_refresh_needed(self)
        ):
            self._prepare_rwkv_queue_order_on_exit()
        self._cancel_qa_transition()
        self.card = None
        self.auto_advance_enabled = False
        self._question_update_id = None
        self._question_rendered = False
        self._answer_update_id = None
        self._answer_rendered = False
        self._rwkv_deferred_queue_refresh = None
        self._rwkv_empty_queue_refresh = None
        self._rwkv_empty_queue_recovery_generation = None
        self._rwkv_empty_queue_recovery_attempted = False
        self._rwkv_after_question_shown_callbacks = []
        self.set_review_actions_blocked(False)
        self._set_review_answer_actions_blocked(False)
        aqt.rwkv_scheduler.request_rwkv_state_cache_recovery(
            self.mw,
            reason="reviewer exit",
        )

    def refresh_if_needed(self) -> None:
        if self._refresh_needed is RefreshNeeded.QUEUES:
            if getattr(
                self, "_undo_refresh_pending", False
            ) or aqt.rwkv_scheduler.reviewer_has_undo_card_ids(self):
                self._undo_refresh_pending = False
                self.nextCard()
                self.mw.fade_in_webview()
                self._refresh_needed = None
            else:
                undo_restored_card = self._current_card_is_rwkv_undo_restored()
                current_card_invalidated = False
                if undo_restored_card and self.card is not None:
                    current_card_invalidated = self._current_card_was_deleted()
                    restored_state = getattr(
                        self, "_rwkv_undo_restored_card_state", None
                    )
                    if (
                        not current_card_invalidated
                        and restored_state is not None
                        and restored_state != _card_scheduling_state(self.card)
                    ):
                        current_card_invalidated = True
                        logger.debug(
                            "advancing past modified RWKV undo-restored card: card_id=%s",
                            self.card.id,
                        )
                    if current_card_invalidated:
                        self._rwkv_undo_restored_card_active = False

                if undo_restored_card and not current_card_invalidated:
                    logger.debug(
                        "ignored study queue refresh while RWKV undo-restored card is active: card_id=%s",
                        self.card.id if self.card else None,
                    )
                    self._refresh_needed = None
                elif aqt.rwkv_scheduler.reviewer_queue_order_enabled(self):
                    if self.card is not None and not current_card_invalidated:
                        current_card_invalidated = self._current_card_was_deleted()
                    if current_card_invalidated:
                        self._begin_deleted_card_transition()
                    self._refresh_needed = None
                    if aqt.rwkv_scheduler.consume_reviewer_pruned_queue_scores(self):
                        self.nextCard()
                        self.mw.fade_in_webview()
                    else:
                        self._prepare_rwkv_queue_order_then_next_card(
                            fade_after=True,
                            show_next_card=True,
                        )
                else:
                    aqt.rwkv_scheduler.prepare_reviewer_queue_order(self)
                    self.nextCard()
                    self.mw.fade_in_webview()
                    self._refresh_needed = None
        elif self._refresh_needed is RefreshNeeded.NOTE_TEXT:
            self._redraw_current_card()
            self.mw.fade_in_webview()
            self._refresh_needed = None
        elif self._refresh_needed is RefreshNeeded.FLAG:
            self.card.load()
            self._update_flag_icon()
            # for when modified in browser
            self.mw.fade_in_webview()
            self._refresh_needed = None
        elif self._refresh_needed:
            assert_exhaustive(self._refresh_needed)

    def op_executed(
        self, changes: OpChanges, handler: object | None, focused: bool
    ) -> bool:
        if handler is not self:
            if changes.study_queues:
                self._refresh_needed = RefreshNeeded.QUEUES
            elif changes.note_text:
                self._refresh_needed = RefreshNeeded.NOTE_TEXT
            elif changes.card:
                self._refresh_needed = RefreshNeeded.FLAG

        should_refresh = focused or (
            self._refresh_needed is RefreshNeeded.QUEUES
            and (
                getattr(self, "_undo_refresh_pending", False)
                or aqt.rwkv_scheduler.reviewer_has_undo_card_ids(self)
                or self._current_card_is_rwkv_undo_restored()
            )
        )
        if should_refresh and self._refresh_needed:
            self.refresh_if_needed()

        return bool(self._refresh_needed)

    def _current_card_is_rwkv_undo_restored(self) -> bool:
        return bool(
            self.card is not None
            and getattr(
                self,
                "_rwkv_undo_restored_card_active",
                False,
            )
        )

    def _current_card_was_deleted(self) -> bool:
        assert self.card is not None
        try:
            self.card.load()
        except NotFoundError:
            aqt.rwkv_scheduler.defer_reviewer_backend_cache_restore(
                self,
                reason="reviewer card deleted",
            )
            logger.debug(
                "advancing past deleted reviewer card: card_id=%s",
                self.card.id,
            )
            return True
        return False

    def _begin_deleted_card_transition(self) -> None:
        assert self.card is not None
        self.state = "transition"
        self._clear_auto_advance_timers()
        self._begin_qa_transition()
        update_context = self._next_qa_update_context("transition")
        self.web.eval(f"_clearQAForTransition({json.dumps(update_context)});")

    def _redraw_current_card(self) -> None:
        self.card.load()
        if self.state == "answer":
            # Supersede any answer render still in flight: the show-answer
            # guard would drop this redraw and leave stale note text visible.
            self._render_answer()
        else:
            self._showQuestion()

    def _next_qa_update_context(self, kind: str) -> str:
        assert self.card is not None
        self._qa_update_id += 1
        return f"{kind}:{self._qa_update_id}:{self.card.id}"

    def _begin_qa_transition(self) -> None:
        if getattr(self, "_qa_transition_active", False):
            return
        self._qa_transition_active = True
        self._set_qa_interaction_enabled(False)
        self._set_bottom_transition_active(True)

    def _set_qa_interaction_enabled(self, enabled: bool) -> None:
        web = getattr(self, "web", None)
        if callable(eval_js := getattr(web, "eval", None)):
            eval_js(f"_setQAInteractionEnabled({json.dumps(enabled)});")

    def _set_bottom_transition_active(self, active: bool) -> None:
        bottom = getattr(self, "bottom", None)
        bottom_web = getattr(bottom, "web", None)
        if callable(eval_js := getattr(bottom_web, "eval", None)):
            eval_js(f"setReviewerTransitionActive({json.dumps(active)});")

    def _finish_qa_transition(self) -> None:
        self.web.update()
        if callable(repaint := getattr(self.web, "repaint", None)):
            repaint()
        self._set_bottom_transition_active(False)
        self._qa_transition_active = False

    def _cancel_qa_transition(self) -> None:
        self._set_qa_interaction_enabled(True)
        self._set_bottom_transition_active(False)
        self._qa_transition_active = False

    def set_review_actions_blocked(self, blocked: bool) -> None:
        self._review_actions_block_id = getattr(self, "_review_actions_block_id", 0) + 1
        self._review_actions_blocked = blocked

    def begin_undo(self) -> None:
        self._undo_operation_pending = True
        self._clear_auto_advance_timers()
        self.set_review_actions_blocked(True)
        self._set_qa_interaction_enabled(False)
        self._set_bottom_transition_active(True)

    def finish_undo(self, changes: OpChanges | None) -> None:
        self._undo_operation_pending = False
        self._undo_refresh_pending = bool(
            changes and changes.study_queues and self.mw.state == "review"
        )
        self.set_review_actions_blocked(self._undo_refresh_pending)
        if self._undo_refresh_pending:
            self._begin_qa_transition()
        elif not getattr(self, "_qa_transition_active", False):
            self._set_qa_interaction_enabled(True)
            self._set_bottom_transition_active(False)

    def _review_actions_are_blocked(self) -> bool:
        return (
            getattr(self, "_undo_operation_pending", False)
            or getattr(self, "_undo_refresh_pending", False)
            or getattr(self, "_review_actions_blocked", False)
            or getattr(self, "_qa_transition_active", False)
        )

    def _set_review_answer_actions_blocked(self, blocked: bool) -> None:
        self._review_answer_actions_block_id = (
            getattr(self, "_review_answer_actions_block_id", 0) + 1
        )
        self._review_answer_actions_blocked = blocked

    def _answer_actions_are_blocked(self) -> bool:
        return self._review_actions_are_blocked() or getattr(
            self, "_review_answer_actions_blocked", False
        )

    def _block_answer_actions_after_undo_redraw(self) -> None:
        self._set_review_answer_actions_blocked(True)
        block_id = getattr(self, "_review_answer_actions_block_id", 0)

        def unblock_if_current() -> None:
            if getattr(self, "_review_answer_actions_block_id", 0) == block_id:
                self._set_review_answer_actions_blocked(False)

        self.mw.progress.single_shot(
            UNDO_RESTORED_CARD_ANSWER_UNBLOCK_DELAY_MS, unblock_if_current
        )

    # Fetching a card
    ##########################################################################

    def nextCard(self) -> None:
        if getattr(self, "_rwkv_empty_queue_recovery_generation", None) == getattr(
            self, "_review_card_generation", 0
        ):
            return
        start = time.monotonic()
        self._advance_card_generation()
        count_override = getattr(self, "_rwkv_remaining_count_override", None)
        if (
            count_override is not None
            and count_override[0] != self._review_card_generation
        ):
            self._rwkv_remaining_count_override = None
        self.previous_card = self.card
        self.card = None
        self._v3 = None
        self._scheduling_states_pending = False
        self._desired_retention_override = None
        self._desired_retention_override_is_final = False
        self._question_update_id = None
        self._question_rendered = False
        self._answer_update_id = None
        self._answer_rendered = False
        self._rwkv_undo_restored_card_active = False
        restored_undo_card = self._get_rwkv_undo_restored_card()
        if not restored_undo_card:
            self._get_next_v3_card()

        self._previous_card_info.set_card(self.previous_card)
        self._card_info.set_card(self.card)

        if not self.card:
            if self._retry_deferred_rwkv_queue_refresh():
                return
            if self._retry_rwkv_state_recovery():
                return
            self._cancel_qa_transition()
            self.set_review_actions_blocked(False)
            self._set_review_answer_actions_blocked(False)
            self.mw.moveToState("overview")
            return

        self._rwkv_empty_queue_recovery_attempted = False
        if self._reps is None:
            self._initWeb()

        self._showQuestion()
        self.set_review_actions_blocked(False)
        if restored_undo_card:
            self._block_answer_actions_after_undo_redraw()
        else:
            self._set_review_answer_actions_blocked(False)
        logger.debug(
            "reviewer nextCard displayed question: previous_card_id=%s card_id=%s elapsed_ms=%.1f",
            self.previous_card.id if self.previous_card else None,
            self.card.id if self.card else None,
            (time.monotonic() - start) * 1000,
        )

    def _get_next_v3_card(self) -> None:
        start = time.monotonic()
        assert isinstance(self.mw.col.sched, V3Scheduler)
        queue_hook_count = gui_hooks.reviewer_will_compute_desired_retention.count()
        queue_start = time.monotonic()
        if queue_hook_count > 0:
            output = self.mw.col.sched.get_queued_cards_without_states()
        else:
            output = self.mw.col.sched.get_queued_cards()
        queue_elapsed_ms = (time.monotonic() - queue_start) * 1000
        if not output.cards:
            logger.debug(
                "reviewer fetched no queued cards: desired_retention_hooks=%s elapsed_ms=%.1f",
                queue_hook_count,
                (time.monotonic() - start) * 1000,
            )
            return
        init_hook_count = gui_hooks.reviewer_will_compute_desired_retention.count()
        self._v3 = (
            V3CardInfo.from_queue_without_states(output)
            if init_hook_count > 0
            else V3CardInfo.from_queue(output)
        )
        self._scheduling_states_pending = init_hook_count > 0
        self.card = Card(self.mw.col, backend_card=self._v3.top_card().card)
        fill_hook_count = gui_hooks.reviewer_will_compute_desired_retention.count()
        desired_retention_elapsed_ms = 0.0
        scheduling_states_elapsed_ms = 0.0
        if fill_hook_count > 0:
            desired_retention_start = time.monotonic()
            self._desired_retention_override = (
                gui_hooks.reviewer_will_compute_desired_retention(None, self, self.card)
            )
            desired_retention_elapsed_ms = (
                time.monotonic() - desired_retention_start
            ) * 1000
            scheduling_states_start = time.monotonic()
            self._v3.states = self.mw.col.sched.get_scheduling_states(
                self.card.id,
                desired_retention_override=self._desired_retention_override,
            )
            scheduling_states_elapsed_ms = (
                time.monotonic() - scheduling_states_start
            ) * 1000
            self._v3.states.current.custom_data = self.card.custom_data
            self._scheduling_states_pending = False
        else:
            self._scheduling_states_pending = False
        aqt.rwkv_trace.event(
            "next_card_fetched",
            card_id=self.card.id,
            queue_ms=round(queue_elapsed_ms, 2),
        )
        logger.debug(
            "reviewer fetched queued card: card_id=%s desired_retention_hooks=(queue:%s init:%s fill:%s) "
            "queue_elapsed_ms=%.1f desired_retention_elapsed_ms=%.1f scheduling_states_elapsed_ms=%.1f "
            "elapsed_ms=%.1f",
            self.card.id,
            queue_hook_count,
            init_hook_count,
            fill_hook_count,
            queue_elapsed_ms,
            desired_retention_elapsed_ms,
            scheduling_states_elapsed_ms,
            (time.monotonic() - start) * 1000,
        )
        if self._v3.states.current.WhichOneof("kind") is None:
            logger.warning(
                "reviewer fetched queued card with empty scheduling states: "
                "card_id=%s card_type=%s queue=%s due=%s interval=%s reps=%s lapses=%s "
                "desired_retention_hooks=(queue:%s init:%s fill:%s) update_state_hooks=%s "
                "desired_retention_override=%s states=%r",
                self.card.id,
                self.card.type,
                self.card.queue,
                self.card.due,
                self.card.ivl,
                self.card.reps,
                self.card.lapses,
                queue_hook_count,
                init_hook_count,
                fill_hook_count,
                gui_hooks.reviewer_will_update_scheduling_states.count(),
                self._desired_retention_override,
                self._v3.states,
            )
        self.card.start_timer()

    def _get_rwkv_undo_restored_card(self) -> bool:
        while card_id := aqt.rwkv_scheduler.pop_reviewer_undo_card_id(self):
            try:
                sched = cast(V3Scheduler, self.mw.col.sched)
                sched.rebuild_queued_cards_preserving_current_card(CardId(card_id))
                self._get_next_v3_card()
            except Exception:
                logger.exception(
                    "failed to rebuild queue for RWKV undo-restored card: card_id=%s",
                    card_id,
                )
                self.card = None
                self._v3 = None
                continue

            if self.card is None or self.card.id != card_id:
                logger.warning(
                    "rebuilt queue did not restore expected RWKV undone card: "
                    "expected_card_id=%s actual_card_id=%s",
                    card_id,
                    self.card.id if self.card else None,
                )
                self.card = None
                self._v3 = None
                continue

            self._rwkv_undo_restored_card_active = True
            self._rwkv_undo_restored_card_state = _card_scheduling_state(self.card)
            logger.debug(
                "reviewer restored RWKV undone card on rebuilt queue: "
                "card_id=%s counts=(new:%s learning:%s review:%s)",
                card_id,
                self._v3.queued_cards.new_count,
                self._v3.queued_cards.learning_count,
                self._v3.queued_cards.review_count,
            )
            return True

        return False

    def get_scheduling_states(self) -> SchedulingStates:
        return self._v3.states

    def get_scheduling_context(self) -> SchedulingContext:
        return self._v3.context

    @property
    def _states_mutated(self) -> bool:
        """Legacy flag for add-ons that wait for custom scheduling to finish."""
        return self._state_mutation is None

    @property
    def _state_mutation_key(self) -> str:
        """Expose only the active invocation's key to legacy add-ons."""
        pending = self._state_mutation
        return pending.key if pending else ""

    def scheduling_states_for_mutation(self, key: str) -> bytes:
        # Called on the HTTP thread. Read one immutable snapshot, never the
        # reviewer's live card or its mutable protobuf fields.
        if not key:
            # Older clients sent an empty protobuf for a read. Writes still
            # require a nonempty key matching the pending invocation.
            return self._legacy_scheduling_snapshot
        pending = self._state_mutation
        return pending.payload if pending and pending.key == key else b""

    def set_scheduling_states(self, request: SetSchedulingStatesRequest) -> None:
        self._finish_state_mutation(request.key, request.states)

    def _finish_state_mutation(
        self, key: str, states: SchedulingStates | None = None
    ) -> None:
        # Runs on the Qt thread, serialized with card changes and cleanup.
        if not self._state_mutation or self._state_mutation.key != key:
            return
        if states is not None:
            # Only the choices may change. The backend compares the original
            # current state against the card when committing.
            states.current.CopyFrom(self._v3.states.current)
            self._v3.states = states
            self._legacy_scheduling_snapshot = self._v3.scheduling_snapshot()
        self._state_mutation = None
        if self.state == "answer" and self._answer_rendered:
            self._showEaseButtons()

    def _scheduling_states_are_populated(self) -> bool:
        return (
            self._v3 is not None
            and self._v3.states.current.WhichOneof("kind") is not None
        )

    def _populate_scheduling_states(self, reason: str) -> bool:
        if self.card is None or self._v3 is None:
            return False

        start = time.monotonic()
        try:
            sched = cast(V3Scheduler, self.mw.col.sched)
            states = sched.get_scheduling_states(
                self.card.id,
                desired_retention_override=self._desired_retention_override,
            )
        except Exception:
            logger.exception(
                "failed to populate scheduling states for card %s before %s",
                self.card.id,
                reason,
            )
            return False

        states.current.custom_data = self.card.custom_data
        self._v3.states = states
        self._scheduling_states_pending = False
        logger.warning(
            "populated empty reviewer scheduling states for card %s before %s elapsed_ms=%.1f",
            self.card.id,
            reason,
            (time.monotonic() - start) * 1000,
        )
        return True

    def _ensure_scheduling_states_ready(self, reason: str) -> bool:
        if self._scheduling_states_are_populated():
            return True
        if self._scheduling_states_pending:
            return False
        return self._populate_scheduling_states(reason)

    def _run_state_mutation_hook(self) -> None:
        if not (js := self._state_mutation_js):
            self._state_mutation = None
            self._legacy_scheduling_snapshot = self._v3.scheduling_snapshot()
            return
        pending = self._state_mutation = StateMutation.for_card(self._v3)
        self._legacy_scheduling_snapshot = pending.payload

        def on_eval(result: Any) -> None:
            if result is None:
                # The script failed to parse before the promise was created.
                self._finish_state_mutation(pending.key)

        self.web.evalWithCallback(
            RUN_STATE_MUTATION.format(key=pending.key, js=js), on_eval
        )

    # Audio
    ##########################################################################

    def replayAudio(self) -> None:
        if self.state == "question":
            replay_audio(self.card, True)
        elif self.state == "answer":
            replay_audio(self.card, False)
        gui_hooks.audio_will_replay(self.web, self.card, self.state == "question")

    def _on_av_player_did_end_playing(self, *args) -> None:
        def task() -> None:
            if av_player.queue_is_empty():
                if (
                    self._show_question_timer
                    and self._show_question_timer.remainingTime() <= 0
                ):
                    self._on_show_question_timeout()
                elif (
                    self._show_answer_timer
                    and self._show_answer_timer.remainingTime() <= 0
                ):
                    self._on_show_answer_timeout()

        # Allow time for audio queue to update
        self.mw.taskman.run_on_main(lambda: self.mw.progress.single_shot(100, task))

    # Initializing the webview
    ##########################################################################

    def revHtml(self) -> str:
        extra = self.mw.col.conf.get("reviewExtra", "")
        fade = ""
        if self.mw.pm.video_driver() == VideoDriver.Software:
            fade = "<script>qFade=0;</script>"
        return f"""
<div id="_mark" hidden>&#x2605;</div>
<div id="_flag" hidden>&#x2691;</div>
{fade}
<div id="qa" dir="auto"></div>
{extra}
"""

    def _initWeb(self) -> None:
        self._reps = 0
        # main window
        self.web.stdHtml(
            self.revHtml(),
            css=["css/reviewer.css"],
            js=[
                "js/reviewer.js",
            ],
            context=self,
        )
        # block default drag & drop behavior while allowing drop events to be received by JS handlers
        self.web.allow_drops = True
        self.web.eval("_blockDefaultDragDropBehavior();")
        # show answer / ease buttons
        self.bottom.web.stdHtml(
            self._bottomHTML(),
            css=["css/toolbar-bottom.css", "css/reviewer-bottom.css"],
            js=["js/vendor/jquery.min.js", "js/reviewer-bottom.js"],
            context=ReviewerBottomBar(self),
        )

    # Showing the question
    ##########################################################################

    def _mungeQA(self, buf: str) -> str:
        return self.typeAnsFilter(self.mw.prepare_card_text_for_display(buf))

    def _showQuestion(self) -> None:
        start = time.monotonic()
        self._begin_qa_transition()
        self._reps += 1
        self.state = "question"
        self.typedAnswer: str | None = None
        self._question_rendered = False
        self._answer_update_id = None
        self._answer_rendered = False
        c = self.card
        # grab the question and play audio
        q = c.question()
        # play audio?
        if c.autoplay():
            self.web.setPlaybackRequiresGesture(False)
            sounds = c.question_av_tags()
            gui_hooks.reviewer_will_play_question_sounds(c, sounds)
        else:
            self.web.setPlaybackRequiresGesture(True)
            sounds = []
            gui_hooks.reviewer_will_play_question_sounds(c, sounds)
        gui_hooks.av_player_will_play_tags(sounds, self.state, self)
        av_player.play_tags(sounds)
        # render & update bottom
        q = self._mungeQA(q)
        q = gui_hooks.card_will_show(q, c, "reviewQuestion")
        self._run_state_mutation_hook()

        bodyclass = theme_manager.body_classes_for_card_ord(c.ord)
        a = self.mw.col.media.escape_media_filenames(c.answer())
        update_context = self._next_qa_update_context("question")
        self._question_update_id = self._qa_update_id

        self.web.eval(
            f"_showQuestion({json.dumps(q)}, {json.dumps(a)}, "
            f"{json.dumps(bodyclass)}, {json.dumps(update_context)});"
        )
        aqt.rwkv_trace.event("question_shown", card_id=c.id)
        logger.debug(
            "reviewer handed question to webview: card_id=%s update_context=%s elapsed_ms=%.1f",
            c.id,
            update_context,
            (time.monotonic() - start) * 1000,
        )
        self._update_flag_icon()
        self._update_mark_icon()

    def _current_question_is_rendered(self, update_id: int | None = None) -> bool:
        if self.state != "question" or self.card is None:
            return False
        if not getattr(self, "_question_rendered", False):
            return False
        if update_id is not None and update_id != getattr(
            self, "_question_update_id", None
        ):
            return False
        return True

    def _on_question_rendered(self, update_id: int, card_id: CardId) -> None:
        if self.state != "question" or self.card is None or self.card.id != card_id:
            return
        if self._question_update_id != update_id:
            self._question_rendered = False
            logger.debug(
                "ignored stale question render: current_update_id=%s rendered_update_id=%s card_id=%s",
                self._question_update_id,
                update_id,
                self.card.id,
            )
            return

        self._question_rendered = True
        self._finish_qa_transition()
        self._showAnswerButton()
        self.mw.web.setFocus()
        gui_hooks.reviewer_did_show_question(self.card)
        self._auto_advance_to_answer_if_enabled()
        self._run_after_question_shown_callbacks()

    def _auto_advance_to_answer_if_enabled(self) -> None:
        self._clear_auto_advance_timers()
        if self.auto_advance_enabled:
            conf = self.mw.col.decks.config_dict_for_deck_id(
                self.card.current_deck_id()
            )
            if conf["secondsToShowQuestion"]:
                self._show_answer_timer = self.mw.progress.timer(
                    int(conf["secondsToShowQuestion"] * 1000),
                    self._on_show_answer_timeout,
                    repeat=False,
                    parent=self.mw,
                )

    def _on_show_answer_timeout(self) -> None:
        if self.card is None:
            return
        conf = self.mw.col.decks.config_dict_for_deck_id(self.card.current_deck_id())
        if conf["waitForAudio"] and av_player.current_player:
            return
        if (
            not self.auto_advance_enabled
            or not self.mw.app.focusWidget()
            or self.mw.app.focusWidget().window() != self.mw
        ):
            self.auto_advance_enabled = False
            return
        try:
            question_action = list(QuestionAction)[conf["questionAction"]]
        except IndexError:
            question_action = QuestionAction.SHOW_ANSWER

        if question_action == QuestionAction.SHOW_ANSWER:
            self._showAnswer()
        else:
            tooltip(tr.studying_question_time_elapsed())

    def autoplay(self, card: Card) -> bool:
        print("use card.autoplay() instead of reviewer.autoplay(card)")
        return card.autoplay()

    def _update_flag_icon(self) -> None:
        self.web.eval(f"_drawFlag({self.card.user_flag()});")

    def _update_mark_icon(self) -> None:
        self.web.eval(f"_drawMark({json.dumps(self.card.note().has_tag(MARKED_TAG))});")

    _drawMark = _update_mark_icon
    _drawFlag = _update_flag_icon

    # Showing the answer
    ##########################################################################

    def _showAnswer(self) -> None:
        if self.mw.state != "review":
            # showing resetRequired screen; ignore space
            return
        if self._review_actions_are_blocked():
            return
        if self.card is None or self._v3 is None:
            return
        if self.state == "question" and not self._current_question_is_rendered():
            logger.debug(
                "ignored show answer before current question rendered: card_id=%s update_id=%s",
                self.card.id,
                self._question_update_id,
            )
            return
        self._render_answer()

    def _render_answer(self) -> None:
        self._begin_qa_transition()
        self.state = "answer"
        c = self.card
        a = c.answer()
        # play audio?
        if c.autoplay():
            sounds = c.answer_av_tags()
            gui_hooks.reviewer_will_play_answer_sounds(c, sounds)
        else:
            sounds = []
            gui_hooks.reviewer_will_play_answer_sounds(c, sounds)
        gui_hooks.av_player_will_play_tags(sounds, self.state, self)
        av_player.play_tags(sounds)
        a = self._mungeQA(a)
        a = gui_hooks.card_will_show(a, c, "reviewAnswer")
        self._answer_rendered = False
        update_context = self._next_qa_update_context("answer")
        self._answer_update_id = self._qa_update_id
        self.web.eval(
            f"_showAnswer({json.dumps(a)}, null, {json.dumps(update_context)});"
        )

    def _on_answer_rendered(self, update_id: int, card_id: CardId) -> None:
        if (
            self.state != "answer"
            or self.card is None
            or self.card.id != card_id
            or self._answer_update_id != update_id
        ):
            return
        self._answer_rendered = True
        self._finish_qa_transition()
        self._showEaseButtons()
        self.mw.web.setFocus()
        gui_hooks.reviewer_did_show_answer(self.card)
        self._auto_advance_to_question_if_enabled()

    def _auto_advance_to_question_if_enabled(self) -> None:
        self._clear_auto_advance_timers()
        if self.auto_advance_enabled:
            conf = self.mw.col.decks.config_dict_for_deck_id(
                self.card.current_deck_id()
            )
            if conf["secondsToShowAnswer"]:
                self._show_question_timer = self.mw.progress.timer(
                    int(conf["secondsToShowAnswer"] * 1000),
                    self._on_show_question_timeout,
                    repeat=False,
                    parent=self.mw,
                )

    def _on_show_question_timeout(self) -> None:
        if self.card is None:
            return
        conf = self.mw.col.decks.config_dict_for_deck_id(self.card.current_deck_id())
        if conf["waitForAudio"] and av_player.current_player:
            return
        if (
            not self.auto_advance_enabled
            or not self.mw.app.focusWidget()
            or self.mw.app.focusWidget().window() != self.mw
        ):
            self.auto_advance_enabled = False
            return
        try:
            answer_action = list(AnswerAction)[conf["answerAction"]]
        except IndexError:
            answer_action = AnswerAction.BURY_CARD
        if answer_action == AnswerAction.ANSWER_AGAIN:
            self._answerCard(1)
        elif answer_action == AnswerAction.ANSWER_HARD:
            self._answerCard(2)
        elif answer_action == AnswerAction.ANSWER_GOOD:
            self._answerCard(3)
        elif answer_action == AnswerAction.SHOW_REMINDER:
            tooltip(tr.studying_answer_time_elapsed())
        else:
            self.bury_current_card()

    # Answering a card
    ############################################################

    def _answerCard(self, ease: Literal[1, 2, 3, 4]) -> None:
        "Reschedule card and show next."
        start = time.monotonic()
        if self.mw.state != "review":
            # showing resetRequired screen; ignore key
            return
        if self._answer_actions_are_blocked():
            return
        if self.state != "answer" or not self._answer_rendered or self._state_mutation:
            return
        self._desired_retention_override_is_final = False
        proceed, ease = gui_hooks.reviewer_will_answer_card(
            (True, ease), self, self.card
        )
        if not proceed:
            return

        answered_card = self.card
        aqt.rwkv_trace.begin_cycle(
            "answer", card_id=answered_card.id if answered_card else None, ease=ease
        )
        sched = cast(V3Scheduler, self.mw.col.sched)
        if not self._ensure_scheduling_states_ready("answering"):
            logger.warning(
                "ignored answer while scheduling states are not ready for card %s",
                self.card.id if self.card else None,
            )
            return
        build_start = time.monotonic()
        answer = sched.build_answer(
            card=self.card,
            states=self._v3.states,
            rating=self._v3.rating_from_ease(ease),
            desired_retention_override=self._desired_retention_override,
        )
        answer.desired_retention_override_is_final = getattr(
            self, "_desired_retention_override_is_final", False
        )
        aqt.rwkv_scheduler.set_answer_rwkv_metadata(answer, self, self.card, ease)
        aqt.rwkv_trace.event(
            "answer_built",
            card_id=self.card.id,
            build_ms=aqt.rwkv_trace.ms_since(build_start),
        )
        logger.debug(
            "reviewer built answer: card_id=%s ease=%s build_elapsed_ms=%.1f elapsed_ms=%.1f",
            self.card.id,
            ease,
            (time.monotonic() - build_start) * 1000,
            (time.monotonic() - start) * 1000,
        )

        generation = getattr(self, "_review_card_generation", 0)
        rwkv_update_failed = False

        def is_current() -> bool:
            return (
                self.mw.state == "review"
                and self._rwkv_queue_refresh_target_is_current(
                    answered_card.id, "transition", generation
                )
            )

        def update_rwkv_after_answer() -> None:
            nonlocal rwkv_update_failed
            try:
                aqt.rwkv_scheduler.record_reviewer_answer(self, answered_card, ease)
                # The next fetch can use the existing queue even if its refresh is skipped.
                aqt.rwkv_scheduler.refresh_answered_card_queue_score(
                    self, answered_card
                )
            except Exception:
                rwkv_update_failed = True
                aqt.rwkv_scheduler.invalidate_reviewer_answer_state(self)
                raise

        def on_failure(exception: Exception) -> None:
            if not is_current():
                return
            self._cancel_qa_transition()
            self._answer_rendered = False
            self._rwkv_undo_restored_card_active = False
            aqt.operations.show_exception(parent=self.mw, exception=exception)
            self.nextCard()

        def after_answer(changes: OpChanges) -> None:
            if not is_current():
                return
            if (
                rwkv_update_failed
                and not aqt.rwkv_scheduler.reviewer_queue_order_enabled(self)
            ):
                aqt.rwkv_scheduler.request_rwkv_state_cache_recovery(
                    self.mw, reason="answer update failed", allow_during_review=True
                )
            after_answer_start = time.monotonic()
            answered_card_id = self.card.id if self.card else None
            update_undo_actions = getattr(self.mw, "update_undo_actions", None)
            if callable(update_undo_actions):
                update_undo_actions()
            leeched = sched.state_is_leech(answer.new_state)
            if gui_hooks.reviewer_did_answer_card.count() > 0 or leeched:
                self.card.load()
            # The leech action can change the card's suspension on this answer.
            suspended = self.card is not None and self.card.queue < 0
            self._rwkv_undo_restored_card_active = False
            self._after_answering(ease)
            logger.debug(
                "reviewer answer operation finished: card_id=%s ease=%s operation_elapsed_ms=%.1f "
                "after_answer_elapsed_ms=%.1f",
                answered_card_id,
                ease,
                (time.monotonic() - start) * 1000,
                (time.monotonic() - after_answer_start) * 1000,
            )
            if leeched:
                self.onLeech(suspended)

        self.state = "transition"
        self._begin_qa_transition()
        answer_card(
            parent=self.mw,
            answer=answer,
            after_answer=update_rwkv_after_answer,
        ).success(after_answer).failure(on_failure).run_in_background(initiator=self)

    def _after_answering(self, ease: Literal[1, 2, 3, 4]) -> None:
        gui_hooks.reviewer_did_answer_card(self, self.card, ease)
        self._answeredIds.append(self.card.id)
        if self.check_timebox():
            return

        rwkv_queue_order_enabled = aqt.rwkv_scheduler.reviewer_queue_order_enabled(self)
        rwkv_queue_order_refresh_required = (
            rwkv_queue_order_enabled
            and aqt.rwkv_scheduler.reviewer_queue_order_refresh_required(self)
        )
        rwkv_queue_order_refresh_due = (
            rwkv_queue_order_enabled
            and aqt.rwkv_scheduler.reviewer_queue_order_refresh_due(self)
        )
        refresh_before_next_card = rwkv_queue_order_enabled and (
            rwkv_queue_order_refresh_required
            or aqt.rwkv_scheduler.reviewer_queue_order_refresh_before_next_card(self)
        )
        rwkv_last_queued_card = (
            rwkv_queue_order_enabled and self._answered_card_was_last_queued_card()
        )
        rwkv_last_queued_review = (
            rwkv_queue_order_enabled
            and not rwkv_last_queued_card
            and self._answered_card_was_last_queued_review()
        )
        if (
            rwkv_queue_order_refresh_due
            or refresh_before_next_card
            or rwkv_last_queued_card
            or rwkv_last_queued_review
        ):
            queued_at = time.monotonic()
            answered_card_id = self.card.id
            if (
                rwkv_last_queued_card
                or rwkv_last_queued_review
                or refresh_before_next_card
            ):
                self._prepare_rwkv_queue_order_then_next_card(
                    queued_at,
                    answered_card_id=answered_card_id,
                    show_next_card=True,
                )
            else:
                if aqt.rwkv_scheduler.reviewer_queue_order_needs_intervening_review_refresh(
                    self
                ):
                    aqt.rwkv_scheduler.update_reviewer_queue_intervening_reviews(
                        self, self.card
                    )
                self._rwkv_remaining_count_override = (
                    getattr(self, "_review_card_generation", 0) + 1,
                    None,
                )
                self._defer_rwkv_queue_order_refresh(
                    queued_at=queued_at,
                    answered_card_id=answered_card_id,
                )
                self.nextCard()
        elif rwkv_queue_order_enabled:
            if aqt.rwkv_scheduler.reviewer_queue_order_needs_intervening_review_refresh(
                self
            ):
                aqt.rwkv_scheduler.update_reviewer_queue_intervening_reviews(
                    self, self.card
                )
            self.nextCard()
        else:
            aqt.rwkv_scheduler.prepare_reviewer_queue_order(self)
            self.nextCard()

    def _answered_card_was_last_queued_card(self) -> bool:
        v3 = getattr(self, "_v3", None)
        if v3 is None:
            return False

        queued_cards = v3.queued_cards
        queued_count = (
            queued_cards.new_count
            + queued_cards.learning_count
            + queued_cards.review_count
        )
        return queued_count <= 1

    def _answered_card_was_last_queued_review(self) -> bool:
        v3 = getattr(self, "_v3", None)
        if v3 is None or v3.queued_cards.review_count != 1:
            return False

        return v3.top_card().queue == QueuedCards.REVIEW

    def _prepare_rwkv_queue_order_then_next_card(
        self,
        queued_at: float | None = None,
        *,
        answered_card_id: CardId | None = None,
        fade_after: bool = False,
        show_next_card: bool = False,
        refresh_remaining_counts: bool = False,
    ) -> None:
        if not show_next_card:
            self._prepare_rwkv_queue_order_async(
                queued_at,
                answered_card_id=answered_card_id,
                refresh_remaining_counts=refresh_remaining_counts,
            )
            return

        if answered_card_id is None:
            answered_card_id = self.card.id if self.card else None
        initial_state = self.state
        initial_generation = getattr(self, "_review_card_generation", 0)

        def is_current() -> bool:
            state = "transition" if self.state == "transition" else initial_state
            return self._rwkv_queue_refresh_target_is_current(
                answered_card_id, state, initial_generation
            )

        def show_next(installed: bool | None) -> None:
            if not is_current():
                return
            if installed:
                self.nextCard()
                if fade_after:
                    self.mw.fade_in_webview()
                return

            def recovered(ready: bool) -> None:
                if not is_current() or self.mw.state != "review":
                    return
                if ready:
                    self._prepare_rwkv_queue_order_then_next_card(
                        answered_card_id=answered_card_id,
                        fade_after=fade_after,
                        show_next_card=True,
                    )
                else:
                    self.mw.moveToState("overview")

            if (
                self.mw.state == "review"
                and not aqt.rwkv_scheduler.recover_reviewer_queue_state(self, recovered)
            ):
                self.mw.moveToState("overview")

        self._prepare_rwkv_queue_order_async(
            queued_at,
            answered_card_id=answered_card_id,
            on_finished=show_next,
            wait_for_backend=True,
        )

    def _prepare_rwkv_queue_order_async(
        self,
        queued_at: float | None = None,
        *,
        answered_card_id: CardId | None = None,
        reason: str = "review queue",
        on_finished: Callable[[bool | None], None] | None = None,
        wait_for_backend: bool = False,
        refresh_remaining_counts: bool = False,
    ) -> None:
        if answered_card_id is None:
            answered_card_id = self.card.id if self.card else None
        count_card_id = self.card.id if self.card is not None else None
        count_generation = (
            getattr(self, "_review_card_generation", 0)
            if count_card_id is not None
            else None
        )
        requested_at = time.monotonic()

        def finish_request(
            installed: bool | None,
            counts: _RwkvQueueRefreshCounts,
        ) -> None:
            logger.debug(
                "reviewer RWKV queue order async request finished: reason=%s "
                "answered_card_id=%s installed=%s elapsed_ms=%.1f",
                reason,
                answered_card_id,
                installed,
                (time.monotonic() - requested_at) * 1000,
            )
            if (
                refresh_remaining_counts
                and count_card_id is not None
                and count_generation is not None
            ):
                self._finish_rwkv_remaining_count_refresh(
                    card_id=count_card_id,
                    generation=count_generation,
                    counts=counts if installed else None,
                )
            if on_finished is not None:
                on_finished(installed)

        request = _RwkvQueueRefreshRequest(
            queued_at=queued_at,
            answered_card_id=answered_card_id,
            reason=reason,
            wait_for_backend=wait_for_backend,
            refresh_remaining_counts=refresh_remaining_counts,
            count_card_id=count_card_id,
            count_generation=count_generation,
            finishers=[finish_request],
        )
        if getattr(self, "_rwkv_queue_refresh_in_flight", False):
            pending = getattr(self, "_rwkv_queue_refresh_pending", None)
            if isinstance(pending, _RwkvQueueRefreshRequest):
                pending.coalesce(request)
            else:
                self._rwkv_queue_refresh_pending = request
            logger.debug(
                "reviewer RWKV queue order async refresh coalesced: reason=%s "
                "answered_card_id=%s",
                reason,
                answered_card_id,
            )
            return

        self._rwkv_queue_refresh_in_flight = True
        self._start_rwkv_queue_order_async(request)

    def run_deck_count_refresh(self, refresh: Callable[[], None]) -> None:
        # Publishing reviewer scores clears the deck browser's count scores.
        if getattr(self, "_rwkv_queue_refresh_in_flight", False):
            self._deferred_deck_count_refresh = refresh
        else:
            refresh()

    def _start_rwkv_queue_order_async(
        self,
        request: _RwkvQueueRefreshRequest,
    ) -> None:
        answered_card_id = request.answered_card_id
        reason = request.reason
        remaining_count_card_id = (
            request.count_card_id if request.refresh_remaining_counts else None
        )
        start = time.monotonic()
        trace_start = time.perf_counter()
        finished = False
        stale_retry_available = request.wait_for_backend
        # Required work already waits for the backend. A speculative refresh
        # gets one bounded wait across its three consecutive worker jobs.
        wait_budget = (
            None
            if request.wait_for_backend
            else aqt.rwkv_scheduler.reviewer_queue_order_wait_budget()
        )
        logger.debug(
            "reviewer RWKV queue order async refresh starting: reason=%s "
            "answered_card_id=%s waiters=%s main_delay_ms=%.1f",
            reason,
            answered_card_id,
            len(request.finishers),
            (
                (start - request.queued_at) * 1000
                if request.queued_at is not None
                else 0.0
            ),
        )

        def finish(
            *,
            installed: bool | None = None,
            counts: _RwkvQueueRefreshCounts = None,
        ) -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            aqt.rwkv_trace.event(
                "queue_refresh.finished",
                reason=reason,
                answered_card_id=answered_card_id,
                installed=installed,
                waiters=len(request.finishers),
                total_ms=aqt.rwkv_trace.ms_since(trace_start),
            )
            logger.debug(
                "reviewer RWKV queue order async refresh finished: reason=%s "
                "answered_card_id=%s installed=%s waiters=%s elapsed_ms=%.1f",
                reason,
                answered_card_id,
                installed,
                len(request.finishers),
                (time.monotonic() - start) * 1000,
            )

            update_undo_actions = getattr(self.mw, "update_undo_actions", None)
            if callable(update_undo_actions):
                update_undo_actions()

            for finisher in request.finishers:
                try:
                    finisher(installed, counts)
                except Exception:
                    logger.exception("RWKV queue refresh completion callback failed")

            pending = getattr(self, "_rwkv_queue_refresh_pending", None)
            if hasattr(self, "_rwkv_queue_refresh_pending"):
                del self._rwkv_queue_refresh_pending
            if isinstance(pending, _RwkvQueueRefreshRequest):
                self._start_rwkv_queue_order_async(pending)
            else:
                self._rwkv_queue_refresh_in_flight = False
                if refresh := getattr(self, "_deferred_deck_count_refresh", None):
                    self._deferred_deck_count_refresh = None
                    refresh()

        # perf_counter() readings taken when each hop is scheduled, for queued_ms.
        scheduled_at = {"build": 0.0, "score": 0.0, "install": 0.0}

        def build_work() -> aqt.rwkv_scheduler.RwkvReviewQueueOrderAsyncWork | None:
            build_start = time.monotonic()
            with aqt.rwkv_trace.span(
                "queue_refresh.build",
                queued_ms=aqt.rwkv_trace.ms_since(scheduled_at["build"]),
                reason=reason,
                answered_card_id=answered_card_id,
            ) as trace:
                work = aqt.rwkv_scheduler.prepare_reviewer_queue_order_async_work(
                    self,
                    reason=reason,
                    wait_for_backend=request.wait_for_backend,
                    wait_budget=wait_budget,
                )
                trace["work"] = work is not None
                if work is not None:
                    trace.update(_queue_work_trace_fields(work))
            logger.debug(
                "reviewer RWKV queue order async work prepared: "
                "reason=%s answered_card_id=%s work=%s elapsed_ms=%.1f",
                reason,
                answered_card_id,
                work is not None,
                (time.monotonic() - build_start) * 1000,
            )
            return work

        def build_done(
            future: Future[aqt.rwkv_scheduler.RwkvReviewQueueOrderAsyncWork | None],
        ) -> None:
            try:
                work = future.result()
            except Exception:
                logger.exception("RWKV review queue async work preparation failed")
                finish(installed=False)
                return
            if work is None:
                finish(installed=False)
                return

            def score() -> aqt.rwkv_scheduler.RwkvReviewQueueOrderAsyncResult:
                with aqt.rwkv_trace.span(
                    "queue_refresh.score",
                    queued_ms=aqt.rwkv_trace.ms_since(scheduled_at["score"]),
                    **_queue_work_trace_fields(work, deck=False),
                ):
                    return aqt.rwkv_scheduler.score_reviewer_queue_order_async_work(
                        work,
                        wait_for_backend=request.wait_for_backend,
                        wait_budget=wait_budget,
                    )

            def score_done(
                score_future: Future[
                    aqt.rwkv_scheduler.RwkvReviewQueueOrderAsyncResult
                ],
            ) -> None:
                try:
                    result = score_future.result()
                except Exception:
                    logger.exception("RWKV review queue async scoring failed")
                    finish(installed=False)
                    return

                def install() -> tuple[bool, _RwkvQueueRefreshCounts]:
                    with aqt.rwkv_trace.span(
                        "queue_refresh.install",
                        queued_ms=aqt.rwkv_trace.ms_since(scheduled_at["install"]),
                        cached_predictions=len(
                            getattr(result, "prediction_cache_entries", ())
                        ),
                    ) as trace:
                        installed = aqt.rwkv_scheduler.install_reviewer_queue_order_async_result(
                            self,
                            result,
                            wait_for_backend=request.wait_for_backend,
                            wait_budget=wait_budget,
                        )
                        trace["installed"] = installed
                    if not installed or remaining_count_card_id is None:
                        return installed, None

                    try:
                        counts: _RwkvQueueRefreshCounts = cast(
                            V3Scheduler,
                            self.mw.col.sched,
                        ).rebuild_queued_cards_preserving_current_card(
                            remaining_count_card_id
                        )
                    except Exception:
                        logger.exception("RWKV reviewer remaining-count refresh failed")
                        counts = None
                    return installed, counts

                def install_done(
                    install_future: Future[tuple[bool, _RwkvQueueRefreshCounts]],
                ) -> None:
                    nonlocal stale_retry_available
                    try:
                        installed, counts = install_future.result()
                    except Exception:
                        logger.exception("RWKV review queue async install failed")
                        finish(installed=False)
                        return
                    if not installed and stale_retry_available:
                        stale_retry_available = False
                        aqt.rwkv_trace.event(
                            "queue_refresh.retry",
                            reason=reason,
                            answered_card_id=answered_card_id,
                        )
                        logger.debug(
                            "retrying required RWKV queue refresh after stale install: "
                            "reason=%s answered_card_id=%s",
                            reason,
                            answered_card_id,
                        )
                        start_build()
                        return
                    finish(
                        installed=installed,
                        counts=counts,
                    )

                scheduled_at["install"] = time.perf_counter()
                self.mw.taskman.run_in_background(
                    install,
                    install_done,
                    uses_collection=True,
                )

            scheduled_at["score"] = time.perf_counter()
            self.mw.taskman.run_in_background(
                score,
                score_done,
                uses_collection=False,
            )

        def start_build() -> None:
            scheduled_at["build"] = time.perf_counter()
            self.mw.taskman.run_in_background(
                build_work,
                build_done,
                uses_collection=True,
            )

        start_build()

    def _finish_rwkv_remaining_count_refresh(
        self,
        *,
        card_id: CardId,
        generation: int,
        counts: _RwkvQueueRefreshCounts,
    ) -> None:
        if generation != getattr(self, "_review_card_generation", 0):
            return
        if self.card is None or self.card.id != card_id:
            return

        self._rwkv_remaining_count_override = (
            (generation, counts) if counts is not None else None
        )
        if self.state != "question":
            return

        queued = counts
        if queued is None:
            v3 = getattr(self, "_v3", None)
            if v3 is None:
                return
            queued = v3.queued_cards
        review_limit, review_limit_title = self._review_limit_label(
            queued.review_count, queued
        )
        self.bottom.web.eval(
            f"setRemainingCounts({queued.new_count}, {queued.learning_count}, "
            f"{queued.review_count}, "
            f"{json.dumps(review_limit)}, {json.dumps(review_limit_title)});"
        )

    def _run_after_next_question_shown(self, callback: Callable[[], None]) -> None:
        callbacks = getattr(self, "_rwkv_after_question_shown_callbacks", None)
        if not isinstance(callbacks, list):
            callbacks = []
            self._rwkv_after_question_shown_callbacks = callbacks
        callbacks.append(callback)

    def _defer_rwkv_queue_order_refresh(
        self,
        *,
        queued_at: float,
        answered_card_id: CardId,
    ) -> None:
        request = _RwkvDeferredQueueRefresh(
            queued_at=queued_at,
            answered_card_id=answered_card_id,
        )
        self._rwkv_deferred_queue_refresh = request

        def refresh_after_question_shown() -> None:
            self._run_deferred_rwkv_queue_refresh(
                request,
                show_next_card=False,
            )

        self._run_after_next_question_shown(refresh_after_question_shown)

    def _retry_rwkv_state_recovery(self) -> bool:
        if getattr(self, "_rwkv_empty_queue_recovery_attempted", False):
            return False
        if getattr(self.mw, "state", None) != "review":
            return False

        generation = self._review_card_generation
        initial_state = self.state
        collection = self.mw.col
        self._rwkv_empty_queue_recovery_attempted = True
        self._rwkv_empty_queue_recovery_generation = generation

        def is_current() -> bool:
            return (
                self._rwkv_empty_queue_recovery_generation == generation
                and self.mw.state == "review"
                and self.mw.col is collection
                and self._rwkv_queue_refresh_target_is_current(
                    None, initial_state, generation
                )
            )

        def show_next(installed: bool | None) -> None:
            if is_current():
                self._rwkv_empty_queue_recovery_generation = None
                if installed:
                    self.nextCard()
                else:
                    self._cancel_qa_transition()
                    self.set_review_actions_blocked(False)
                    self._set_review_answer_actions_blocked(False)
                    self.mw.moveToState("overview")

        def recovered(ready: bool) -> None:
            if not is_current():
                return
            if ready:
                self._prepare_rwkv_queue_order_async(
                    on_finished=show_next,
                    wait_for_backend=True,
                )
            else:
                show_next(False)

        self.set_review_actions_blocked(True)
        if aqt.rwkv_scheduler.recover_reviewer_queue_state(self, recovered):
            logger.debug("reviewer waiting for RWKV state recovery before ending")
            return True
        self._rwkv_empty_queue_recovery_generation = None
        return False

    def _retry_deferred_rwkv_queue_refresh(self) -> bool:
        request = getattr(self, "_rwkv_deferred_queue_refresh", None)
        if not isinstance(request, _RwkvDeferredQueueRefresh):
            return False

        logger.debug(
            "reviewer fetched no queued card; retrying after deferred RWKV refresh: "
            "answered_card_id=%s",
            request.answered_card_id,
        )
        return self._run_deferred_rwkv_queue_refresh(request, show_next_card=True)

    def _run_deferred_rwkv_queue_refresh(
        self,
        request: _RwkvDeferredQueueRefresh,
        *,
        show_next_card: bool,
    ) -> bool:
        if getattr(self, "_rwkv_deferred_queue_refresh", None) is not request:
            return False

        self._rwkv_deferred_queue_refresh = None
        if show_next_card:
            self._prepare_empty_rwkv_queue_refresh_then_next_card(request)
            return True

        self._prepare_rwkv_queue_order_then_next_card(
            request.queued_at,
            answered_card_id=request.answered_card_id,
            refresh_remaining_counts=True,
        )
        return True

    def _prepare_empty_rwkv_queue_refresh_then_next_card(
        self,
        request: _RwkvDeferredQueueRefresh,
    ) -> None:
        initial_state = self.state
        initial_generation = getattr(self, "_review_card_generation", 0)
        self._rwkv_empty_queue_refresh = request

        def show_next(_installed: bool | None) -> None:
            if getattr(self, "_rwkv_empty_queue_refresh", None) is not request:
                return
            self._rwkv_empty_queue_refresh = None
            if self._rwkv_queue_refresh_target_is_current(
                None,
                initial_state,
                initial_generation,
            ):
                self.nextCard()

        self._prepare_rwkv_queue_order_async(
            request.queued_at,
            answered_card_id=request.answered_card_id,
            on_finished=show_next,
            wait_for_backend=True,
        )

    def _run_after_question_shown_callbacks(self) -> None:
        callbacks = getattr(self, "_rwkv_after_question_shown_callbacks", None)
        if not isinstance(callbacks, list) or not callbacks:
            return

        self._rwkv_after_question_shown_callbacks = []
        for callback in callbacks:
            callback()

    def _rwkv_queue_refresh_target_is_current(
        self,
        card_id: CardId | None,
        state: Literal["question", "answer", "transition"] | None,
        generation: int | None = None,
    ) -> bool:
        if generation is not None and generation != getattr(
            self, "_review_card_generation", 0
        ):
            return False
        if self.state != state:
            return False
        if card_id is None:
            return self.card is None
        return self.card is not None and self.card.id == card_id

    def _prepare_rwkv_queue_order_on_exit(self) -> None:
        start = time.monotonic()
        answered_count = len(self._answeredIds)
        logger.debug(
            "reviewer RWKV queue order exit refresh starting: answered_count=%s",
            answered_count,
        )
        self._prepare_rwkv_queue_order_async(
            answered_card_id=self._answeredIds[-1],
            reason="review queue exit refresh",
        )
        logger.debug(
            "reviewer RWKV queue order exit refresh queued: "
            "answered_count=%s elapsed_ms=%.1f",
            answered_count,
            (time.monotonic() - start) * 1000,
        )

    # Handlers
    ############################################################

    def korean_shortcuts(
        self,
    ) -> Sequence[tuple[str, Callable] | tuple[Qt.Key, Callable]]:
        return [
            ("ㄷ", self.mw.onEditCurrent),
            ("ㅡ", self.showContextMenu),
            ("ㄱ", self.replayAudio),
            ("Ctrl+Alt+ㅜ", self.forget_current_card),
            # does not work
            # ("Ctrl+Alt+ㄷ", self.on_create_copy),
            # does not work
            # ("Ctrl+Shift+ㅇ", self.on_set_due),
            ("ㅍ", self.onReplayRecorded),
            ("Shift+ㅍ", self.onRecordVoice),
            ("ㅐ", self.onOptions),
            ("ㅑ", self.on_card_info),
            ("Ctrl+Alt+ㅑ", self.on_previous_card_info),
            ("ㅕ", self.mw.undo),
        ]

    def _shortcutKeys(
        self,
    ) -> Sequence[tuple[str, Callable] | tuple[Qt.Key, Callable]]:
        def generate_default_answer_keys() -> Generator[
            tuple[str, partial], None, None
        ]:
            for ease in aqt.mw.pm.default_answer_keys:
                key = aqt.mw.pm.get_answer_key(ease)
                if not key:
                    continue
                ease = cast(Literal[1, 2, 3, 4], ease)
                answer_card_according_to_pressed_key = partial(self._answerCard, ease)
                yield (key, answer_card_according_to_pressed_key)

        return [
            ("e", self.mw.onEditCurrent),
            (" ", self.onEnterKey),
            (Qt.Key.Key_Return, self.onEnterKey),
            (Qt.Key.Key_Enter, self.onEnterKey),
            ("m", self.showContextMenu),
            ("r", self.replayAudio),
            (Qt.Key.Key_F5, self.replayAudio),
            *(
                (f"Ctrl+{flag.index}", self.set_flag_func(flag.index))
                for flag in self.mw.flags.all()
            ),
            ("*", self.toggle_mark_on_current_note),
            ("=", self.bury_current_note),
            ("-", self.bury_current_card),
            ("!", self.suspend_current_note),
            ("@", self.suspend_current_card),
            ("Ctrl+Alt+N", self.forget_current_card),
            ("Ctrl+Alt+E", self.on_create_copy),
            ("Ctrl+Backspace" if is_mac else "Ctrl+Delete", self.delete_current_note),
            ("Ctrl+Shift+D", self.on_set_due),
            ("v", self.onReplayRecorded),
            ("Shift+v", self.onRecordVoice),
            ("o", self.onOptions),
            ("i", self.on_card_info),
            ("Ctrl+Alt+i", self.on_previous_card_info),
            *generate_default_answer_keys(),
            ("u", self.mw.undo),
            ("5", self.on_pause_audio),
            ("6", self.on_seek_backward),
            ("7", self.on_seek_forward),
            ("Shift+A", self.toggle_auto_advance),
            *self.korean_shortcuts(),
        ]

    def on_pause_audio(self) -> None:
        av_player.toggle_pause()
        gui_hooks.audio_did_pause_or_unpause(self.web)

    seek_secs = 5

    def on_seek_backward(self) -> None:
        av_player.seek_relative(-self.seek_secs)
        gui_hooks.audio_did_seek_relative(self.web, -self.seek_secs)

    def on_seek_forward(self) -> None:
        av_player.seek_relative(self.seek_secs)
        gui_hooks.audio_did_seek_relative(self.web, self.seek_secs)

    def onEnterKey(self) -> None:
        if self._review_actions_are_blocked():
            return
        if self.state == "question":
            self._getTypedAnswer()
        elif self.state == "answer" and aqt.mw.pm.spacebar_rates_card():
            self.bottom.web.evalWithCallback(
                "selectedAnswerButton()", self._onAnswerButton
            )

    def _onAnswerButton(self, val: str) -> None:
        # button selected?
        if val and val in "1234":
            val2: Literal[1, 2, 3, 4] = int(val)  # type: ignore
            self._answerCard(val2)
        else:
            self._answerCard(self._defaultEase())

    def _qa_bridge_context(
        self, url: str, command: str
    ) -> tuple[Literal["question", "answer"], int, CardId] | None:
        try:
            kind, update_id, card_id = url.removeprefix(f"{command}:").split(":")
            if kind not in ("question", "answer"):
                return None
            return cast(
                tuple[Literal["question", "answer"], int, CardId],
                (kind, int(update_id), CardId(int(card_id))),
            )
        except ValueError:
            return None

    def _qa_context_is_current(
        self,
        kind: Literal["question", "answer"],
        update_id: int,
        card_id: CardId,
    ) -> bool:
        if self.state != kind or self.card is None or self.card.id != card_id:
            return False
        current_update_id = (
            self._question_update_id if kind == "question" else self._answer_update_id
        )
        return current_update_id == update_id

    def _on_qa_paint_pending(
        self,
        kind: Literal["question", "answer"],
        update_id: int,
        card_id: CardId,
    ) -> None:
        if not self._qa_context_is_current(kind, update_id, card_id):
            return
        logger.warning(
            "reviewer paint is pending: card_id=%s side=%s update_id=%s",
            card_id,
            kind,
            update_id,
        )
        self.web.update()
        if callable(repaint := getattr(self.web, "repaint", None)):
            repaint()

    def _on_qa_paint_retry(
        self,
        kind: Literal["question", "answer"],
        update_id: int,
        card_id: CardId,
    ) -> None:
        if not self._qa_context_is_current(kind, update_id, card_id):
            return
        logger.debug(
            "retrying reviewer paint: card_id=%s side=%s update_id=%s",
            card_id,
            kind,
            update_id,
        )
        self.web.update()
        if callable(repaint := getattr(self.web, "repaint", None)):
            repaint()

    def _linkHandler(self, url: str) -> None:
        if url == "ans":
            self._getTypedAnswer()
        elif url.startswith("ease"):
            val: Literal[1, 2, 3, 4] = int(url[4:])  # type: ignore
            self._answerCard(val)
        elif url == "edit":
            self.mw.onEditCurrent()
        elif url == "more":
            self.showContextMenu()
        elif url.startswith("play:"):
            play_clicked_audio(url, self.card)
        elif url.startswith("updateToolbar"):
            self.mw.toolbarWeb.update_background_image()
        elif url == "repaintNeeded":
            # Ensure stale frames showing previous or corrupt content are not displayed (#3668)
            self.web.update()
        elif url.startswith("statesMutationFailed:"):
            self._finish_state_mutation(url.removeprefix("statesMutationFailed:"))
        elif url.startswith("qaPaintPending:"):
            if context := self._qa_bridge_context(url, "qaPaintPending"):
                self._on_qa_paint_pending(*context)
        elif url.startswith("qaPaintRetry:"):
            if context := self._qa_bridge_context(url, "qaPaintRetry"):
                self._on_qa_paint_retry(*context)
        elif url.startswith("qaPresented:"):
            if context := self._qa_bridge_context(url, "qaPresented"):
                kind, update_id, card_id = context
                if kind == "question":
                    self._on_question_rendered(update_id, card_id)
                else:
                    self._on_answer_rendered(update_id, card_id)
        else:
            print("unrecognized anki link:", url)

    # Type in the answer
    ##########################################################################

    typeAnsPat = r"\[\[type:(.+?)\]\]"

    def typeAnsFilter(self, buf: str) -> str:
        if self.state == "question":
            return self.typeAnsQuestionFilter(buf)
        else:
            return self.typeAnsAnswerFilter(buf)

    def typeAnsQuestionFilter(self, buf: str) -> str:
        self._combining = True
        self._ignore_case = False
        self.typeCorrect = None
        clozeIdx = None
        m = re.search(self.typeAnsPat, buf)
        if not m:
            return buf
        fld = m.group(1)
        # strip any modifiers preceding the field name (field names can't
        # contain a colon, so anything before the last one is a modifier)
        modifiers, _, fld = fld.rpartition(":")
        for modifier in modifiers.split(":"):
            if modifier == "cloze":
                # get cloze position
                clozeIdx = self.card.ord + 1
            elif modifier == "nc":
                self._combining = False
            elif modifier == "ci":
                self._ignore_case = True
        # loop through fields for a match
        for f in self.card.note_type()["flds"]:
            if f["name"] == fld:
                self.typeCorrect = self.card.note()[f["name"]]
                if clozeIdx:
                    # narrow to cloze
                    self.typeCorrect = self._contentForCloze(self.typeCorrect, clozeIdx)
                self.typeFont = f["font"]
                self.typeSize = f["size"]
                break
        if not self.typeCorrect:
            if self.typeCorrect is None:
                if clozeIdx:
                    warn = tr.studying_please_run_toolsempty_cards()
                else:
                    warn = tr.studying_type_answer_unknown_field(val=fld)
                return re.sub(self.typeAnsPat, warn, buf)
            else:
                # empty field, remove type answer pattern
                return re.sub(self.typeAnsPat, "", buf)
        return re.sub(
            self.typeAnsPat,
            f"""
<center>
<input type=text id=typeans onkeypress="_typeAnsPress();"
   style="font-family: '{self.typeFont}'; font-size: {self.typeSize}px;">
</center>
""",
            buf,
        )

    def typeAnsAnswerFilter(self, buf: str) -> str:
        if not self.typeCorrect:
            return re.sub(self.typeAnsPat, "", buf)
        m = re.search(self.typeAnsPat, buf)
        type_pattern = m.group(1) if m else ""
        orig = buf
        origSize = len(buf)
        buf = buf.replace("<hr id=answer>", "")
        hadHR = len(buf) != origSize
        initial_expected = self.typeCorrect
        initial_provided = self.typedAnswer
        expected, provided = gui_hooks.reviewer_will_compare_answer(
            (initial_expected, initial_provided), type_pattern
        )

        output = self.mw.col.compare_answer(
            expected, provided, self._combining, self._ignore_case
        )
        output = gui_hooks.reviewer_will_render_compared_answer(
            output,
            initial_expected,
            initial_provided,
            type_pattern,
        )

        # and update the type answer area
        def repl(match: Match) -> str:
            # can't pass a string in directly, and can't use re.escape as it
            # escapes too much
            s = """
<div style="font-family: '{}'; font-size: {}px">{}</div>""".format(
                self.typeFont,
                self.typeSize,
                output,
            )
            if hadHR:
                # a hack to ensure the q/a separator falls before the answer
                # comparison when user is using {{FrontSide}}
                s = f"<hr id=answer>{s}"
            return s

        if hadHR and not re.search(self.typeAnsPat, buf):
            return orig

        return re.sub(self.typeAnsPat, repl, buf)

    def _contentForCloze(self, txt: str, idx: int) -> str | None:
        return self.mw.col.extract_cloze_for_typing(txt, idx) or None

    def _getTypedAnswer(self) -> None:
        if self._review_actions_are_blocked():
            return
        if not self._current_question_is_rendered():
            return
        card_id = self.card.id if self.card else None
        question_update_id = self._question_update_id
        self.web.evalWithCallback(
            "getTypedAnswer();",
            lambda val: self._onTypedAnswer(val, card_id, question_update_id),
        )

    def _onTypedAnswer(
        self,
        val: str | None,
        card_id: CardId | None = None,
        question_update_id: int | None = None,
    ) -> None:
        if self.state != "question" or self.card is None:
            return
        if card_id is None:
            card_id = self.card.id
        if self.card.id != card_id:
            return
        if question_update_id is not None and not self._current_question_is_rendered(
            question_update_id
        ):
            return
        self.typedAnswer = val or ""
        self._showAnswer()

    # Bottom bar
    ##########################################################################

    def _bottomHTML(self) -> str:
        return """
<center id=outer>
<table id=innertable width=100%% cellspacing=0 cellpadding=0>
<tr>
<td align=start valign=top class=stat>
<button title="%(editkey)s" onclick="pycmd('edit');">%(edit)s<span id=timebox-summary class=stattxt></span></button></td>
<td align=center valign=top id=middle>
</td>
<td align=end valign=top class=stat>
<button title="%(morekey)s" onclick="pycmd('more');">
%(more)s %(downArrow)s
<span id=time class=stattxt></span>
</button>
</td>
</tr>
</table>
<div id=timebox-progress%(timebox_hidden)s><div></div></div>
</center>
<script>
time = %(time)d;
timerStopped = false;
timeboxElapsed = 0;
timeboxLimit = %(timebox_limit)d;
timeboxReps = 0;
</script>
""" % dict(
            edit=tr.studying_edit(),
            editkey=tr.actions_shortcut_key(val="E"),
            more=tr.studying_more(),
            morekey=tr.actions_shortcut_key(val="M"),
            downArrow=downArrow(),
            time=self.card.time_taken() // 1000,
            timebox_limit=self.mw.col.conf["timeLim"],
            timebox_hidden=" hidden" if not self.mw.col.conf["timeLim"] else "",
        )

    def _showAnswerButton(self) -> None:
        middle = """
<button title="{}" id="ansbut" onclick='pycmd("ans");'>{}<span class=stattxt>{}</span></button>""".format(
            tr.actions_shortcut_key(val=tr.studying_space()),
            tr.studying_show_answer(),
            self._remaining(),
        )
        # wrap it in a table so it has the same top margin as the ease buttons
        middle = (
            "<table cellpadding=0><tr><td class=stat2 align=center>%s</td></tr></table>"
            % middle
        )
        if self.card.should_show_timer():
            maxTime = self.card.time_limit() / 1000
        else:
            maxTime = 0
        self.bottom.web.eval("showQuestion(%s,%d);" % (json.dumps(middle), maxTime))
        self.bottom.web.eval(
            "setTimeboxProgress(%d, %d, %d);"
            % (
                self._timebox_elapsed_secs(),
                self.mw.col.conf["timeLim"],
                self._timebox_reps(),
            )
        )

    def _timebox_elapsed_secs(self) -> int:
        if not self.mw.col.conf["timeLim"]:
            return 0
        start = getattr(self.mw.col, "_startTime", None)
        if start is None:
            return 0
        return max(0, int(time.time() - start))

    def _timebox_reps(self) -> int:
        if not self.mw.col.conf["timeLim"]:
            return 0
        reps = self.mw.col.sched.reps
        start_reps = getattr(self.mw.col, "_startReps", reps)
        return max(0, reps - start_reps)

    def _showEaseButtons(self) -> None:
        if self._state_mutation:
            return
        if not self._ensure_scheduling_states_ready("answer button rendering"):
            self.mw.progress.single_shot(50, self._showEaseButtons)
            return
        middle = self._answerButtons()
        conf = self.mw.col.decks.config_dict_for_deck_id(self.card.current_deck_id())
        self.bottom.web.eval(
            f"showAnswer({json.dumps(middle)}, {json.dumps(conf['stopTimerOnAnswer'])});"
        )

    def _remaining(self) -> str:
        if not self.mw.col.conf["dueCounts"]:
            return ""

        counts: list[int | str]
        idx, counts_ = self._v3.counts()
        counts = cast(list[Union[int, str]], counts_)
        queued = self._v3.queued_cards
        count_override = getattr(self, "_rwkv_remaining_count_override", None)
        if count_override is not None and count_override[0] == getattr(
            self, "_review_card_generation", 0
        ):
            if count_override[1] is None:
                counts[2] = "…"
            else:
                queued = count_override[1]
                counts[:] = [
                    queued.new_count,
                    queued.learning_count,
                    queued.review_count,
                ]
        review_limit, review_limit_title = self._review_limit_label(counts[2], queued)
        counts[idx] = f"<u>{counts[idx]}</u>"

        return f"""
<span class=new-count>{counts[0]}</span> +
<span class=learn-count>{counts[1]}</span> +
<span class=review-count>{counts[2]}</span><span class=review-limit title="{escape(review_limit_title, quote=True)}">{review_limit}</span>
"""

    def _review_limit_label(
        self, review_count: int | str, queued: QueuedCards
    ) -> tuple[str, str]:
        if not self.mw.col.conf["dueCounts"] or not isinstance(review_count, int):
            return "", ""
        if label := rwkv_review_potential_label(
            review_count,
            queued.rwkv_review_headroom,
            queued.rwkv_waiting_review_count,
        ):
            return label
        deck = self.mw.col.sched.deck_due_tree(self.mw.col.decks.get_current_id())
        if deck is None or deck.review_uncapped_including_children <= review_count:
            return "", ""
        total = deck.review_uncapped_including_children
        return (
            f" (/{total})",
            tr.decks_review_limit_tooltip(total=total, count=review_count),
        )

    def _defaultEase(self) -> Literal[2, 3]:
        return 3

    def _answerButtonList(self) -> tuple[tuple[int, str], ...]:
        button_count = self.mw.col.sched.answerButtons(self.card)
        if button_count == 2:
            buttons_tuple: tuple[tuple[int, str], ...] = (
                (1, tr.studying_again()),
                (2, tr.studying_good()),
            )
        elif button_count == 3:
            buttons_tuple = (
                (1, tr.studying_again()),
                (2, tr.studying_good()),
                (3, tr.studying_easy()),
            )
        else:
            buttons_tuple = (
                (1, tr.studying_again()),
                (2, tr.studying_hard()),
                (3, tr.studying_good()),
                (4, tr.studying_easy()),
            )
        buttons_tuple = gui_hooks.reviewer_will_init_answer_buttons(
            buttons_tuple, self, self.card
        )
        return buttons_tuple

    def _answerButtons(self) -> str:
        default = self._defaultEase()

        assert isinstance(self.mw.col.sched, V3Scheduler)
        current_before_hooks = SchedulingState()
        current_before_hooks.CopyFrom(self._v3.states.current)
        self._v3.states = aqt.rwkv_scheduler.update_reviewer_scheduling_states(
            self._v3.states, self, self.card
        )
        self._v3.states = gui_hooks.reviewer_will_update_scheduling_states(
            self._v3.states, self, self.card
        )
        if self._v3.states.current != current_before_hooks:
            logger.warning(
                "reviewer_will_update_scheduling_states changed current state for card %s: %s -> %s",
                self.card.id,
                with_collapsed_whitespace(repr(current_before_hooks)),
                with_collapsed_whitespace(repr(self._v3.states.current)),
            )
            self._v3.states.current.CopyFrom(current_before_hooks)
        self._legacy_scheduling_snapshot = self._v3.scheduling_snapshot()
        labels = self.mw.col.sched.describe_next_states(self._v3.states)

        def but(i: int, label: str) -> str:
            if i == default:
                extra = """id="defease" """
            else:
                extra = ""
            due = self._buttonTime(i, v3_labels=labels)
            key = (
                tr.actions_shortcut_key(val=aqt.mw.pm.get_answer_key(i))
                if aqt.mw.pm.get_answer_key(i)
                else ""
            )
            return """
<td align=center><button %s title="%s" data-ease="%s" onclick='pycmd("ease%d");'>\
%s%s</button></td>""" % (
                extra,
                key,
                i,
                i,
                label,
                due,
            )

        buf = "<center><table cellpadding=0 cellspacing=0><tr>"
        for ease, label in self._answerButtonList():
            buf += but(ease, label)
        buf += "</tr></table>"
        return buf

    def _buttonTime(self, i: int, v3_labels: Sequence[str]) -> str:
        if self.mw.col.conf["estTimes"]:
            txt = v3_labels[i - 1]
            txt = re.sub(
                r" (\([+-]\d+d\))$",
                r' <span class="fuzz-delta">\1</span>',
                txt,
            )
            return f"""<span class="nobold">{txt}</span>"""
        else:
            return ""

    # Leeches
    ##########################################################################

    def onLeech(self, suspended: bool = False) -> None:
        # for now
        s = tr.studying_card_was_a_leech()
        if suspended:
            s += f" {tr.studying_it_has_been_suspended()}"
        tooltip(s)

    # Timebox
    ##########################################################################

    def check_timebox(self) -> bool:
        "True if answering should be aborted."
        elapsed = self.mw.col.timeboxReached()
        if elapsed:
            assert not isinstance(elapsed, bool)
            cards_val = elapsed[1]
            minutes_val = int(round(elapsed[0] / 60))
            message = with_collapsed_whitespace(
                tr.studying_card_studied_in_minute(
                    cards=cards_val, minutes=str(minutes_val)
                )
            )
            fin = tr.studying_finish()
            diag = askUserDialog(message, [tr.studying_continue(), fin])
            diag.setIcon(QMessageBox.Icon.Information)
            if diag.run() == fin:
                self.mw.moveToState("deckBrowser")
                return True
            self.mw.col.startTimebox()
            self.bottom.web.eval(
                "setTimeboxProgress(0, %d, 0);" % self.mw.col.conf["timeLim"]
            )
        return False

    # Context menu
    ##########################################################################

    # note the shortcuts listed here also need to be defined above
    def _contextMenu(self) -> list[Any]:
        currentFlag = self.card and self.card.user_flag()
        opts = [
            [
                tr.studying_flag_card(),
                [
                    [
                        flag.label,
                        f"Ctrl+{flag.index}",
                        self.set_flag_func(flag.index),
                        dict(checked=currentFlag == flag.index),
                    ]
                    for flag in self.mw.flags.all()
                ],
            ],
            [tr.studying_bury_card(), "-", self.bury_current_card],
            [
                tr.actions_with_ellipsis(action=tr.actions_forget_card()),
                "Ctrl+Alt+N",
                self.forget_current_card,
            ],
            [
                tr.actions_with_ellipsis(action=tr.actions_set_due_date()),
                "Ctrl+Shift+D",
                self.on_set_due,
            ],
            [tr.actions_suspend_card(), "@", self.suspend_current_card],
            [tr.actions_options(), "O", self.onOptions],
            [tr.actions_card_info(), "I", self.on_card_info],
            [tr.actions_previous_card_info(), "Ctrl+Alt+I", self.on_previous_card_info],
            None,
            [tr.studying_mark_note(), "*", self.toggle_mark_on_current_note],
            [tr.studying_bury_note(), "=", self.bury_current_note],
            [tr.studying_suspend_note(), "!", self.suspend_current_note],
            [
                tr.actions_with_ellipsis(action=tr.actions_create_copy()),
                "Ctrl+Alt+E",
                self.on_create_copy,
            ],
            [
                tr.studying_delete_note(),
                "Ctrl+Backspace" if is_mac else "Ctrl+Delete",
                self.delete_current_note,
            ],
            None,
            [tr.actions_replay_audio(), "R", self.replayAudio],
            [tr.studying_pause_audio(), "5", self.on_pause_audio],
            [tr.studying_audio_5s(), "6", self.on_seek_backward],
            [tr.studying_audio_and5s(), "7", self.on_seek_forward],
            [tr.studying_record_own_voice(), "Shift+V", self.onRecordVoice],
            [tr.studying_replay_own_voice(), "V", self.onReplayRecorded],
            [
                tr.actions_auto_advance(),
                "Shift+A",
                self.toggle_auto_advance,
                dict(checked=self.auto_advance_enabled),
            ],
        ]
        return opts

    def showContextMenu(self) -> None:
        opts = self._contextMenu()
        m = QMenu(self.mw)
        self._addMenuItems(m, opts)

        gui_hooks.reviewer_will_show_context_menu(self, m)
        qtMenuShortcutWorkaround(m)
        m.popup(QCursor.pos())

    def _addMenuItems(self, m: QMenu, rows: Sequence) -> None:
        for row in rows:
            if not row:
                m.addSeparator()
                continue
            if len(row) == 2:
                subm = m.addMenu(row[0])
                self._addMenuItems(subm, row[1])
                continue
            if len(row) == 4:
                label, scut, func, opts = row
            else:
                label, scut, func = row
                opts = {}
            a = m.addAction(label)
            if scut:
                a.setShortcut(QKeySequence(scut))
            if opts.get("checked"):
                a.setCheckable(True)
                a.setChecked(True)
            qconnect(a.triggered, func)

    def onOptions(self) -> None:
        confirm_deck_then_display_options(self.card)

    def on_previous_card_info(self) -> None:
        self._previous_card_info.show()

    def on_card_info(self) -> None:
        self._card_info.show()

    def set_flag_on_current_card(self, desired_flag: int) -> None:
        # need to toggle off?
        if self.card.user_flag() == desired_flag:
            flag = 0
        else:
            flag = desired_flag

        set_card_flag(parent=self.mw, card_ids=[self.card.id], flag=flag).success(
            lambda _: None
        ).run_in_background()

    def set_flag_func(self, desired_flag: int) -> Callable:
        return lambda: self.set_flag_on_current_card(desired_flag)

    def toggle_mark_on_current_note(self) -> None:
        def redraw_mark(out: OpChangesWithCount) -> None:
            self.card.load()
            self._update_mark_icon()

        note = self.card.note()
        if note.has_tag(MARKED_TAG):
            remove_tags_from_notes(
                parent=self.mw, note_ids=[note.id], space_separated_tags=MARKED_TAG
            ).success(redraw_mark).run_in_background(initiator=self)
        else:
            add_tags_to_notes(
                parent=self.mw,
                note_ids=[note.id],
                space_separated_tags=MARKED_TAG,
            ).success(redraw_mark).run_in_background(initiator=self)

    def on_set_due(self) -> None:
        if self.mw.state != "review" or not self.card:
            return

        if op := set_due_date_dialog(
            parent=self.mw,
            card_ids=[self.card.id],
            config_key=Config.String.SET_DUE_REVIEWER,
        ):
            op.run_in_background()

    def suspend_current_note(self) -> None:
        gui_hooks.reviewer_will_suspend_note(self.card.nid)
        suspend_note(
            parent=self.mw,
            note_ids=[self.card.nid],
        ).success(lambda _: tooltip(tr.studying_note_suspended())).run_in_background()

    def suspend_current_card(self) -> None:
        gui_hooks.reviewer_will_suspend_card(self.card.id)
        suspend_cards(
            parent=self.mw,
            card_ids=[self.card.id],
        ).success(lambda _: tooltip(tr.studying_card_suspended())).run_in_background()

    def bury_current_note(self) -> None:
        gui_hooks.reviewer_will_bury_note(self.card.nid)
        bury_notes(
            parent=self.mw,
            note_ids=[self.card.nid],
        ).success(self._on_bury_current_succeeded).run_in_background()

    def bury_current_card(self) -> None:
        gui_hooks.reviewer_will_bury_card(self.card.id)
        bury_cards(
            parent=self.mw,
            card_ids=[self.card.id],
        ).success(self._on_bury_current_succeeded).run_in_background()

    def _on_bury_current_succeeded(self, result: OpChangesWithCount) -> None:
        # The operation hook runs after this callback. Allow its queue refresh to
        # advance past a card restored by RWKV-aware undo.
        self._rwkv_undo_restored_card_active = False
        tooltip(tr.studying_cards_buried(count=result.count))

    def forget_current_card(self) -> None:
        if op := forget_cards(
            parent=self.mw,
            card_ids=[self.card.id],
            context=ScheduleCardsAsNew.Context.REVIEWER,
        ):
            op.run_in_background()

    def on_create_copy(self) -> None:
        if self.card:
            self.mw._open_new_or_legacy_dialog("AddCards").set_note(
                self.card.note(), self.card.current_deck_id()
            )

    def delete_current_note(self) -> None:
        # need to check state because the shortcut is global to the main
        # window
        if self.mw.state != "review" or not self.card:
            return

        remove_notes(parent=self.mw, note_ids=[self.card.nid]).run_in_background()

    def onRecordVoice(self) -> None:
        def after_record(path: str) -> None:
            self._recordedAudio = path
            self.onReplayRecorded()

        record_audio(self.mw, self.mw, False, after_record)

    def onReplayRecorded(self) -> None:
        self._recordedAudio = gui_hooks.reviewer_will_replay_recording(
            self._recordedAudio
        )
        if not self._recordedAudio:
            tooltip(tr.studying_you_havent_recorded_your_voice_yet())
            return
        av_player.play_file(self._recordedAudio)

    def _clear_auto_advance_timers(self) -> None:
        if self._show_answer_timer:
            self._show_answer_timer.deleteLater()
            self._show_answer_timer = None
        if self._show_question_timer:
            self._show_question_timer.deleteLater()
            self._show_question_timer = None

    def toggle_auto_advance(self) -> None:
        self.auto_advance_enabled = not self.auto_advance_enabled
        if self.auto_advance_enabled:
            tooltip(tr.actions_auto_advance_activated())
        else:
            tooltip(tr.actions_auto_advance_deactivated())
        self.auto_advance_if_enabled()

    def auto_advance_if_enabled(self) -> None:
        if self.state == "question":
            self._auto_advance_to_answer_if_enabled()
        elif self.state == "answer":
            self._auto_advance_to_question_if_enabled()

    # legacy

    onBuryCard = bury_current_card
    onBuryNote = bury_current_note
    onSuspend = suspend_current_note
    onSuspendCard = suspend_current_card
    onDelete = delete_current_note
    onMark = toggle_mark_on_current_note
    setFlag = set_flag_on_current_card
