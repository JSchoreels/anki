# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import enum
import logging
import time
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import TypeVar

import aqt
import aqt.forms
from anki.cards import CardId
from anki.collection import (
    CARD_TYPE_NEW,
    Collection,
    Config,
    OpChanges,
    OpChangesWithCount,
    OpChangesWithId,
    SearchNode,
)
from anki.decks import DeckId, FilteredDeckConfig
from anki.notes import NoteId
from anki.scheduler import CustomStudyRequest, FilteredDeckForUpdate, UnburyDeck
from anki.scheduler.base import ScheduleCardsAsNew
from anki.scheduler.v3 import CardAnswer, GradeNowCardOptions
from anki.scheduler.v3 import Scheduler as V3Scheduler
from aqt.operations import CollectionOp
from aqt.qt import *
from aqt.utils import disable_help_button, getText, tooltip, tr

_T = TypeVar("_T")
logger = logging.getLogger(__name__)


def _run_preserving_rwkv_state(
    col: Collection,
    mutation: Callable[[], _T],
    *,
    card_ids: Sequence[int] = (),
    note_ids: Sequence[int] = (),
    require_no_preset_overlay: bool = False,
) -> _T:
    from aqt import rwkv_scheduler

    return rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
        col,
        mutation,
        card_ids=card_ids,
        note_ids=note_ids,
        require_no_preset_overlay=require_no_preset_overlay,
    )


def set_due_date_dialog(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
    config_key: Config.String.V | None,
) -> CollectionOp[OpChanges] | None:
    assert aqt.mw
    if not card_ids:
        return None

    default_text = (
        aqt.mw.col.get_config_string(config_key) if config_key is not None else ""
    )
    prompt = "\n".join(
        [
            tr.scheduling_set_due_date_prompt(cards=len(card_ids)),
            tr.scheduling_set_due_date_prompt_hint(),
        ]
    )
    (days, success) = getText(
        prompt=prompt,
        parent=parent,
        default=default_text,
        title=tr.actions_set_due_date(),
    )
    if not success or not days.strip():
        return None
    else:
        return CollectionOp(
            parent,
            lambda col: _run_preserving_rwkv_state(
                col,
                lambda: col.sched.set_due_date(card_ids, days, config_key),
                card_ids=card_ids,
            ),
        ).success(
            lambda _: tooltip(
                tr.scheduling_set_due_date_done(cards=len(card_ids)),
                parent=parent,
            )
        )


def grade_now(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
    ease: int,
    card_options: Sequence[GradeNowCardOptions] | None = None,
) -> CollectionOp[OpChanges]:
    assert aqt.mw
    mw = aqt.mw
    card_ids = tuple(card_ids)
    card_options = tuple(card_options or ())
    if ease == 1:
        rating = CardAnswer.AGAIN
    elif ease == 2:
        rating = CardAnswer.HARD
    elif ease == 3:
        rating = CardAnswer.GOOD
    else:
        rating = CardAnswer.EASY

    def grade_now_v3(col: Collection) -> OpChanges:
        from aqt import rwkv_scheduler

        reviewer = getattr(mw, "reviewer", None)
        reconciliation = (
            rwkv_scheduler.prepare_grade_now_reconciliation(reviewer, card_ids)
            if reviewer is not None
            else None
        )
        changes = col._backend.grade_now(
            card_ids=card_ids,
            rating=rating,
            card_options=card_options,
        )
        rwkv_scheduler.record_grade_now_answers(reconciliation)
        return changes

    return CollectionOp(
        parent,
        grade_now_v3,
    ).success(
        lambda _: tooltip(
            tr.scheduling_graded_cards_done(cards=len(card_ids)), parent=parent
        )
    )


def forget_cards(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
    context: ScheduleCardsAsNew.Context.V | None = None,
) -> CollectionOp[OpChanges] | None:
    assert aqt.mw

    dialog = QDialog(parent)
    disable_help_button(dialog)
    form = aqt.forms.forget.Ui_Dialog()
    form.setupUi(dialog)

    if context is not None:
        defaults = aqt.mw.col.sched.schedule_cards_as_new_defaults(context)
        form.restore_position.setChecked(defaults.restore_position)
        form.reset_counts.setChecked(defaults.reset_counts)

    if not dialog.exec():
        return None

    restore_position = form.restore_position.isChecked()
    reset_counts = form.reset_counts.isChecked()

    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                card_ids,
                restore_position=restore_position,
                reset_counts=reset_counts,
                context=context,
            ),
            card_ids=card_ids,
        ),
    ).success(
        lambda _: tooltip(
            tr.scheduling_forgot_cards(cards=len(card_ids)), parent=parent
        )
    )


def reposition_new_cards_dialog(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
) -> CollectionOp[OpChangesWithCount] | None:
    from aqt import mw

    assert mw
    assert mw.col.db

    row = mw.col.db.first(
        f"select min(due), max(due) from cards where type={CARD_TYPE_NEW} and odid=0"
    )
    assert row
    (min_position, max_position) = row
    min_position = max(min_position or 0, 0)
    max_position = max_position or 0

    dialog = QDialog(parent)
    disable_help_button(dialog)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    form = aqt.forms.reposition.Ui_Dialog()
    form.setupUi(dialog)

    txt = tr.browsing_queue_top(val=min_position)
    txt += "\n" + tr.browsing_queue_bottom(val=max_position)
    form.label.setText(txt)

    form.start.selectAll()

    defaults = mw.col.sched.reposition_defaults()
    form.randomize.setChecked(defaults.random)
    form.shift.setChecked(defaults.shift)

    if not dialog.exec():
        return None

    start = form.start.value()
    step = form.step.value()
    randomize = form.randomize.isChecked()
    shift = form.shift.isChecked()

    return reposition_new_cards(
        parent=parent,
        card_ids=card_ids,
        starting_from=start,
        step_size=step,
        randomize=randomize,
        shift_existing=shift,
    )


def reposition_new_cards(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
    starting_from: int,
    step_size: int,
    randomize: bool,
    shift_existing: bool,
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.reposition_new_cards(
                card_ids=card_ids,
                starting_from=starting_from,
                step_size=step_size,
                randomize=randomize,
                shift_existing=shift_existing,
            ),
            card_ids=card_ids,
            require_no_preset_overlay=shift_existing,
        ),
    ).success(
        lambda out: tooltip(
            tr.browsing_changed_new_position(count=out.count), parent=parent
        )
    )


def suspend_cards(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.suspend_cards(card_ids),
            card_ids=card_ids,
        ),
    )


def suspend_note(
    *,
    parent: QWidget,
    note_ids: Sequence[NoteId],
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.suspend_notes(note_ids),
            note_ids=note_ids,
        ),
    )


def unsuspend_cards(
    *, parent: QWidget, card_ids: Sequence[CardId]
) -> CollectionOp[OpChanges]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.unsuspend_cards(card_ids),
            card_ids=card_ids,
        ),
    )


def bury_cards(
    *,
    parent: QWidget,
    card_ids: Sequence[CardId],
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.bury_cards(card_ids),
            card_ids=card_ids,
        ),
    )


def bury_notes(
    *,
    parent: QWidget,
    note_ids: Sequence[NoteId],
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.bury_notes(note_ids),
            note_ids=note_ids,
        ),
    )


def unbury_cards(
    *, parent: QWidget, card_ids: Sequence[CardId]
) -> CollectionOp[OpChanges]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.unbury_cards(card_ids),
            card_ids=card_ids,
        ),
    )


class FilteredDeckRwkvPolicy(enum.Enum):
    WARM_UP = "warm_up"
    REQUIRE_STATE = "require_state"
    SKIP = "skip"


class RwkvFilteredDeckStateCold(Exception):
    def __init__(
        self,
        message: str = "RWKV state is not ready; build it before building this filtered deck.",
    ) -> None:
        super().__init__(message)


def rebuild_filtered_deck(
    *,
    parent: QWidget,
    deck_id: DeckId,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> CollectionOp[OpChangesWithCount]:
    return CollectionOp(
        parent, lambda col: _rebuild_filtered_deck(col, deck_id, rwkv_policy)
    )


def empty_filtered_deck(*, parent: QWidget, deck_id: DeckId) -> CollectionOp[OpChanges]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.empty_filtered_deck(deck_id),
            require_no_preset_overlay=True,
        ),
    )


def add_or_update_filtered_deck(
    *,
    parent: QWidget,
    deck: FilteredDeckForUpdate,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> CollectionOp[OpChangesWithId]:
    return CollectionOp(
        parent, lambda col: _add_or_update_filtered_deck(col, deck, rwkv_policy)
    )


def _rebuild_filtered_deck(
    col: Collection,
    deck_id: DeckId,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> OpChangesWithCount:
    deck = col.sched.get_or_create_filtered_deck(deck_id=deck_id)
    if rwkv_policy is FilteredDeckRwkvPolicy.SKIP:
        _log_filtered_deck_rwkv_skip(deck, operation="rebuild")
    else:
        _prepare_filtered_deck_retrievability_scores(
            col, deck, operation="rebuild", rwkv_policy=rwkv_policy
        )
    return _run_preserving_rwkv_state(
        col,
        lambda: col.sched.rebuild_filtered_deck(deck_id),
        require_no_preset_overlay=True,
    )


def _add_or_update_filtered_deck(
    col: Collection,
    deck: FilteredDeckForUpdate,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> OpChangesWithId:
    if rwkv_policy is FilteredDeckRwkvPolicy.SKIP:
        _log_filtered_deck_rwkv_skip(deck, operation="add_or_update")
    else:
        _prepare_filtered_deck_retrievability_scores(
            col, deck, operation="add_or_update", rwkv_policy=rwkv_policy
        )
    return _run_preserving_rwkv_state(
        col,
        lambda: col.sched.add_or_update_filtered_deck(deck),
        require_no_preset_overlay=True,
    )


def _filtered_deck_log_context(deck: FilteredDeckForUpdate, *, operation: str) -> str:
    order_names = {
        value: name for name, value in FilteredDeckConfig.SearchTerm.Order.items()
    }
    filters = [
        {
            "filter": index,
            "search": term.search,
            "limit": term.limit,
            "order": order_names.get(term.order, term.order),
        }
        for index, term in enumerate(deck.config.search_terms[:2], start=1)
    ]
    return (
        f"operation={operation} deck_id={deck.id} deck_name={deck.name!r} "
        f"reschedule={deck.config.reschedule} filters={filters!r}"
    )


def _log_filtered_deck_rwkv_skip(
    deck: FilteredDeckForUpdate, *, operation: str
) -> None:
    from aqt import rwkv_scheduler

    rwkv_scheduler.logger.info(
        "RWKV preparation skipped by user choice; FSRS retrievability order is used: %s",
        _filtered_deck_log_context(deck, operation=operation),
    )


def _prepare_filtered_deck_retrievability_scores(
    col: Collection,
    deck: FilteredDeckForUpdate,
    *,
    operation: str,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> None:
    from aqt import rwkv_scheduler

    logger = rwkv_scheduler.logger
    log_context = _filtered_deck_log_context(deck, operation=operation)
    logger.debug(
        "RWKV filtered-deck preparation started: %s",
        log_context,
    )
    start = time.monotonic()
    mw = aqt.mw
    if mw is not None and mw.col is col:
        reviewer = getattr(mw, "reviewer", None) or SimpleNamespace(mw=mw)
    else:
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    try:
        status = rwkv_scheduler.prepare_filtered_deck_retrievability_scores(
            reviewer,
            deck.config,
            allow_full_replay=rwkv_policy is FilteredDeckRwkvPolicy.WARM_UP,
        )
    except Exception:
        logger.exception(
            "RWKV filtered-deck preparation raised: %s elapsed_ms=%.1f",
            log_context,
            (time.monotonic() - start) * 1000,
        )
        raise
    if status is rwkv_scheduler.RwkvStatsPreparationStatus.COLD:
        logger.info(
            "RWKV filtered-deck preparation needs state: %s status=cold elapsed_ms=%.1f",
            log_context,
            (time.monotonic() - start) * 1000,
        )
        raise RwkvFilteredDeckStateCold()
    if status in {
        rwkv_scheduler.RwkvStatsPreparationStatus.PENDING,
        rwkv_scheduler.RwkvStatsPreparationStatus.FAILED,
    }:
        logger.warning(
            "RWKV filtered-deck preparation failed: %s status=%s elapsed_ms=%.1f",
            log_context,
            status.value,
            (time.monotonic() - start) * 1000,
        )
        raise RuntimeError(tr.qt_misc_rwkv_filtered_deck_preparation_failed())
    logger.debug(
        "RWKV filtered-deck preparation finished: %s status=%s elapsed_ms=%.1f",
        log_context,
        status.value if status is not None else "not_required",
        (time.monotonic() - start) * 1000,
    )


def unbury_deck(
    *,
    parent: QWidget,
    deck_id: DeckId,
    mode: UnburyDeck.Mode.V = UnburyDeck.ALL,
) -> CollectionOp[OpChanges]:
    return CollectionOp(
        parent,
        lambda col: _run_preserving_rwkv_state(
            col,
            lambda: col.sched.unbury_deck(deck_id=deck_id, mode=mode),
            require_no_preset_overlay=True,
        ),
    )


def answer_card(
    *,
    parent: QWidget,
    answer: CardAnswer,
    after_answer: Callable[[], None] | None = None,
) -> CollectionOp[OpChanges]:
    def answer_v3(col: Collection) -> OpChanges:
        assert isinstance(col.sched, V3Scheduler)
        changes = col.sched.answer_card(answer)
        if after_answer is not None:
            # The review is already committed. A failed cache update must
            # never turn this into a rejected answer or hide its changes.
            try:
                after_answer()
            except Exception:
                logger.exception(
                    "Post-commit update failed for card %s", answer.card_id
                )
        return changes

    return CollectionOp(parent, answer_v3)


def custom_study(
    *,
    parent: QWidget,
    request: CustomStudyRequest,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> CollectionOp[OpChanges]:
    return CollectionOp(
        parent, lambda col: _custom_study(col, request, rwkv_policy=rwkv_policy)
    )


def custom_study_rwkv_config(
    col: Collection, request: CustomStudyRequest
) -> FilteredDeckConfig | None:
    """Return the filter to prepare RWKV scores for, if the session uses `is:due`.

    Only "Review due cards" (cram kind Due) searches `is:due`. The deck and
    state are enough: tags only narrow the cards the build picks.
    """

    if (
        request.WhichOneof("value") != "cram"
        or request.cram.kind != CustomStudyRequest.Cram.CRAM_KIND_DUE
    ):
        return None
    search = col.build_search_string(
        SearchNode(card_state=SearchNode.CARD_STATE_DUE),
        SearchNode(deck=col.decks.name(DeckId(request.deck_id))),
    )
    return FilteredDeckConfig(
        search_terms=[
            FilteredDeckConfig.SearchTerm(
                search=search,
                limit=request.cram.card_limit,
                order=FilteredDeckConfig.SearchTerm.DUE,
            )
        ]
    )


def _custom_study(
    col: Collection,
    request: CustomStudyRequest,
    *,
    rwkv_policy: FilteredDeckRwkvPolicy = FilteredDeckRwkvPolicy.WARM_UP,
) -> OpChanges:
    config = custom_study_rwkv_config(col, request)
    if config is not None and rwkv_policy is not FilteredDeckRwkvPolicy.SKIP:
        _prepare_filtered_deck_retrievability_scores(
            col,
            # The name only labels the preparation logs.
            FilteredDeckForUpdate(id=DeckId(0), name="custom study", config=config),
            operation="custom_study",
            rwkv_policy=rwkv_policy,
        )
    return _run_preserving_rwkv_state(
        col,
        lambda: col.sched.custom_study(request),
        require_no_preset_overlay=True,
    )
