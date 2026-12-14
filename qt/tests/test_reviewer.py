# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

import aqt.reviewer as reviewer_module
import aqt.rwkv_scheduler
from anki.collection import Collection, OpChanges
from anki.consts import QUEUE_TYPE_NEW, QUEUE_TYPE_REV
from anki.deck_config_pb2 import DeckConfig
from anki.scheduler.v3 import QueuedCards
from aqt.reviewer import RefreshNeeded, Reviewer, SchedulingStates


def scheduling_states_with_review_current() -> SchedulingStates:
    states = SchedulingStates()
    states.current.normal.review.scheduled_days = 1
    states.good.normal.review.scheduled_days = 1
    return states


@pytest.mark.parametrize("review_limit", [2, 5])
def test_remaining_counts_include_selected_deck_uncapped_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, review_limit: int
) -> None:
    monkeypatch.setattr(
        reviewer_module.tr,
        "decks_review_limit_tooltip",
        lambda *, total, count: f'{total} due; limit allows {count} "reviews".',
    )
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        parent = col.decks.id("All")
        child = col.decks.id("All::Child")
        other = col.decks.id("Other")
        config = col.decks.get_config(1)
        config["rev"]["perDay"] = review_limit
        col.decks.update_config(config)
        today = col.sched._timing_today().days_elapsed
        for deck_id in [parent, parent, child, child, child, other]:
            note = col.new_note(col.models.current())
            note.fields[0] = str(col.card_count())
            col.add_note(note, deck_id)
            card = note.cards()[0]
            card.type = card.queue = QUEUE_TYPE_REV
            card.due = today
            card.ivl = 1
            col.update_card(card)
        col.decks.select(parent)

        reviewer = Reviewer.__new__(Reviewer)
        reviewer.mw = SimpleNamespace(col=col)
        queued = col.sched.get_queued_cards()
        reviewer._v3 = reviewer_module.V3CardInfo.from_queue(queued)
        remaining = reviewer._remaining()

        assert f"<u>{review_limit}</u>" in remaining
        assert (" (/5)" in remaining) == (review_limit == 2)
        if review_limit == 2:
            assert 'title="5 due; limit allows 2 &quot;reviews&quot;."' in remaining
        card = col.get_card(queued.cards[0].card.id)
        card.start_timer()
        col.sched.answer_card(
            col.sched.build_answer(card=card, states=queued.cards[0].states, rating=3)
        )
        reviewer._v3 = reviewer_module.V3CardInfo.from_queue(
            col.sched.get_queued_cards()
        )

        assert f"<u>{review_limit - 1}</u>" in reviewer._remaining()
        assert (" (/4)" in reviewer._remaining()) == (review_limit == 2)

        col.conf["dueCounts"] = False
        assert reviewer._remaining() == ""
    finally:
        col.close()


def stub_rwkv_review_potential_translations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        reviewer_module.tr,
        "decks_rwkv_review_potential_tooltip",
        lambda *, count, total: f"{count} due now; limit allows {total}.",
    )
    monkeypatch.setattr(
        reviewer_module.tr,
        "decks_rwkv_review_waiting_tooltip",
        lambda *, count: f"{count} waiting.",
    )
    monkeypatch.setattr(
        reviewer_module.tr,
        "decks_review_limit_tooltip",
        lambda *, total, count: f"{total} due; limit allows {count}.",
    )


def reviewer_showing_review_card(
    queued: QueuedCards, *, uncapped_reviews: int, due_counts: bool = True
) -> Reviewer:
    queued.cards.add(queue=QueuedCards.REVIEW)
    reviewer = Reviewer.__new__(Reviewer)
    reviewer._v3 = reviewer_module.V3CardInfo.from_queue_without_states(queued)
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            conf={"dueCounts": due_counts},
            decks=SimpleNamespace(get_current_id=lambda: 1),
            sched=SimpleNamespace(
                deck_due_tree=lambda _deck_id: SimpleNamespace(
                    review_uncapped_including_children=uncapped_reviews
                )
            ),
        )
    )
    return reviewer


@pytest.mark.parametrize(
    ("waiting", "expected_title"),
    [
        (0, "50 due now; limit allows 100."),
        (3, "50 due now; limit allows 100. 3 waiting."),
    ],
)
def test_remaining_shows_rwkv_review_potential_when_daily_limit_allows_more(
    monkeypatch: pytest.MonkeyPatch, waiting: int, expected_title: str
) -> None:
    stub_rwkv_review_potential_translations(monkeypatch)
    reviewer = reviewer_showing_review_card(
        QueuedCards(
            new_count=0,
            learning_count=2,
            review_count=50,
            rwkv_review_headroom=50,
            rwkv_waiting_review_count=waiting,
        ),
        uncapped_reviews=60,
    )

    remaining = reviewer._remaining()

    assert "<span class=review-count><u>50</u></span>" in remaining
    assert (
        f'<span class=review-limit title="{expected_title}"> (≤100)</span>' in remaining
    )


@pytest.mark.parametrize("headroom", [None, 0])
def test_remaining_keeps_review_limit_label_without_rwkv_headroom(
    monkeypatch: pytest.MonkeyPatch, headroom: int | None
) -> None:
    stub_rwkv_review_potential_translations(monkeypatch)
    reviewer = reviewer_showing_review_card(
        QueuedCards(
            new_count=0,
            learning_count=0,
            review_count=50,
            rwkv_review_headroom=headroom,
        ),
        uncapped_reviews=60,
    )

    remaining = reviewer._remaining()

    assert (
        '<span class=review-limit title="60 due; limit allows 50."> (/60)</span>'
        in remaining
    )


def test_rwkv_count_refresh_shows_potential_from_rebuilt_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_rwkv_review_potential_translations(monkeypatch)
    scripts: list[str] = []
    reviewer = reviewer_showing_review_card(
        QueuedCards(new_count=1, learning_count=2, review_count=9),
        uncapped_reviews=9,
    )
    reviewer.card = SimpleNamespace(id=333)
    reviewer.state = "question"
    reviewer._review_card_generation = 5
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: scripts.append(script))
    )

    reviewer._finish_rwkv_remaining_count_refresh(
        card_id=333,
        generation=5,
        counts=QueuedCards(
            new_count=5,
            learning_count=4,
            review_count=7,
            rwkv_review_headroom=13,
            rwkv_waiting_review_count=2,
        ),
    )

    assert scripts == [
        'setRemainingCounts(5, 4, 7, " (\\u226420)", '
        '"7 due now; limit allows 20. 2 waiting.");'
    ]
    remaining = reviewer._remaining()
    assert "<span class=review-count><u>7</u></span>" in remaining
    assert "> (≤20)</span>" in remaining


def test_rwkv_count_refresh_shows_no_limit_label_when_due_counts_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_rwkv_review_potential_translations(monkeypatch)
    scripts: list[str] = []
    reviewer = reviewer_showing_review_card(
        QueuedCards(new_count=1, learning_count=2, review_count=9),
        uncapped_reviews=9,
        due_counts=False,
    )
    reviewer.card = SimpleNamespace(id=333)
    reviewer.state = "question"
    reviewer._review_card_generation = 5
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: scripts.append(script))
    )

    reviewer._finish_rwkv_remaining_count_refresh(
        card_id=333,
        generation=5,
        counts=QueuedCards(
            new_count=5, learning_count=4, review_count=7, rwkv_review_headroom=13
        ),
    )

    assert scripts == ['setRemainingCounts(5, 4, 7, "", "");']


def test_timebox_elapsed_secs_uses_collection_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(conf={"timeLim": 120}, _startTime=100)
    )

    monkeypatch.setattr(reviewer_module.time, "time", lambda: 125.8)

    assert reviewer._timebox_elapsed_secs() == 25


def test_timebox_elapsed_secs_is_zero_when_disabled() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(conf={"timeLim": 0}, _startTime=100)
    )

    assert reviewer._timebox_elapsed_secs() == 0


def test_timebox_reps_uses_collection_start_reps() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            conf={"timeLim": 120}, _startReps=20, sched=SimpleNamespace(reps=27)
        )
    )

    assert reviewer._timebox_reps() == 7


def stub_bottom_html_translations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reviewer_module.tr, "studying_edit", lambda: "Edit")
    monkeypatch.setattr(reviewer_module.tr, "studying_more", lambda: "More")
    monkeypatch.setattr(
        reviewer_module.tr, "actions_shortcut_key", lambda val: str(val)
    )


def test_bottom_html_includes_timebox_progress_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_bottom_html_translations(monkeypatch)
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(time_taken=lambda: 1000)
    reviewer.mw = SimpleNamespace(col=SimpleNamespace(conf={"timeLim": 300}))

    html = reviewer._bottomHTML()

    assert "id=timebox-summary" in html
    assert "id=timebox-progress><div></div></div>" in html
    assert "timeboxLimit = 300;" in html


def test_bottom_html_hides_timebox_progress_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_bottom_html_translations(monkeypatch)
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(time_taken=lambda: 1000)
    reviewer.mw = SimpleNamespace(col=SimpleNamespace(conf={"timeLim": 0}))

    html = reviewer._bottomHTML()

    assert "id=timebox-summary" in html
    assert "id=timebox-progress hidden><div></div></div>" in html
    assert "timeboxLimit = 0;" in html


def test_typed_answer_callback_ignored_after_scheduler_state_cleared() -> None:
    class Card:
        def answer(self) -> str:
            raise AssertionError("stale callback should not render the answer")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.card = SimpleNamespace(id=123, answer=Card().answer)
    reviewer.state = "question"
    reviewer._v3 = None
    reviewer._question_update_id = 1
    reviewer._question_rendered = True

    reviewer._onTypedAnswer("typed", 123, 1)

    assert reviewer.typedAnswer == "typed"


def test_stale_typed_answer_callback_ignored_after_card_changes() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.card = SimpleNamespace(id=456)
    reviewer.state = "question"
    reviewer.typedAnswer = None
    reviewer._showAnswer = lambda: (_ for _ in ()).throw(
        AssertionError("stale callback should not show the answer")
    )

    reviewer._onTypedAnswer("typed", 123)

    assert reviewer.typedAnswer is None
    assert reviewer.state == "question"


def test_answer_card_ignored_until_answer_side_rendered() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.state = "answer"
    reviewer._answer_rendered = False

    reviewer._answerCard(3)

    assert reviewer.state == "answer"


def test_answer_rendered_updates_web_and_enables_answering() -> None:
    class Web:
        def __init__(self) -> None:
            self.update_count = 0

        def update(self) -> None:
            self.update_count += 1

    class MainWeb:
        def __init__(self) -> None:
            self.focused = False

        def setFocus(self) -> None:
            self.focused = True

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    main_web = MainWeb()
    reviewer.mw = SimpleNamespace(web=main_web)
    reviewer.state = "answer"
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answer_update_id = 12
    reviewer._answer_rendered = False
    reviewer._qa_transition_active = True
    calls: list[str] = []
    reviewer._showEaseButtons = lambda: calls.append("buttons")
    reviewer._auto_advance_to_question_if_enabled = lambda: calls.append("auto")

    reviewer._linkHandler("qaPresented:answer:11:123")

    assert reviewer.web.update_count == 0
    assert reviewer._answer_rendered is False
    assert calls == []

    reviewer._linkHandler("qaPresented:answer:12:123")

    assert reviewer.web.update_count == 1
    assert reviewer._answer_rendered is True
    assert reviewer._qa_transition_active is False
    assert main_web.focused is True
    assert calls == ["buttons", "auto"]


def test_question_rendered_updates_only_current_question() -> None:
    class Web:
        def __init__(self) -> None:
            self.update_count = 0

        def update(self) -> None:
            self.update_count += 1

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.state = "question"
    reviewer.card = SimpleNamespace(id=123)
    reviewer._question_update_id = 12
    reviewer._question_rendered = False
    reviewer._qa_transition_active = True
    reviewer.mw = SimpleNamespace(web=SimpleNamespace(setFocus=lambda: None))
    reviewer._showAnswerButton = lambda: None
    reviewer._auto_advance_to_answer_if_enabled = lambda: None
    reviewer._run_after_question_shown_callbacks = lambda: None

    reviewer._linkHandler("qaPresented:question:11:123")

    assert reviewer.web.update_count == 0
    assert reviewer._question_rendered is False

    reviewer._linkHandler("qaPresented:question:12:123")

    assert reviewer.web.update_count == 1
    assert reviewer._question_rendered is True
    assert reviewer._qa_transition_active is False


def test_paint_stall_keeps_transition_blocked_and_retries_current_repaint() -> None:
    class Web:
        def __init__(self) -> None:
            self.update_count = 0
            self.repaint_count = 0

        def update(self) -> None:
            self.update_count += 1

        def repaint(self) -> None:
            self.repaint_count += 1

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.state = "question"
    reviewer.card = SimpleNamespace(id=123)
    reviewer._question_update_id = 12
    reviewer._question_rendered = False
    reviewer._qa_transition_active = True

    reviewer._linkHandler("qaPaintPending:question:11:123")
    reviewer._linkHandler("qaPaintPending:question:12:456")
    reviewer._linkHandler("qaPaintRetry:question:11:123")
    reviewer._linkHandler("qaPaintRetry:question:12:456")

    assert reviewer.web.update_count == 0
    assert reviewer.web.repaint_count == 0
    assert reviewer._review_actions_are_blocked() is True

    reviewer._linkHandler("qaPaintPending:question:12:123")
    reviewer._linkHandler("qaPaintRetry:question:12:123")

    assert reviewer.web.update_count == 2
    assert reviewer.web.repaint_count == 2
    assert reviewer._question_rendered is False
    assert reviewer._review_actions_are_blocked() is True


def test_qa_transition_block_is_independent_of_operation_block() -> None:
    calls: list[str] = []
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = SimpleNamespace(update=lambda: calls.append("update"))
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: calls.append(script))
    )
    reviewer._review_actions_blocked = True

    reviewer._begin_qa_transition()
    reviewer._begin_qa_transition()
    reviewer.set_review_actions_blocked(False)

    assert reviewer._review_actions_are_blocked() is True

    reviewer._finish_qa_transition()

    assert reviewer._review_actions_are_blocked() is False
    assert calls == [
        "setReviewerTransitionActive(true);",
        "update",
        "setReviewerTransitionActive(false);",
    ]


def test_show_answer_ignored_until_current_question_rendered(monkeypatch) -> None:
    calls: list[str] = []

    class Card:
        id = 123

        def answer(self) -> str:
            return "back"

        def autoplay(self) -> bool:
            return False

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.web = SimpleNamespace(eval=lambda script: calls.append(script))
    reviewer.card = Card()
    reviewer.state = "question"
    reviewer._v3 = object()
    reviewer._qa_update_id = 1
    reviewer._question_update_id = 1
    reviewer._question_rendered = False
    reviewer._mungeQA = lambda text: text

    monkeypatch.setattr(reviewer_module.av_player, "play_tags", lambda sounds: None)

    reviewer._showAnswer()

    assert calls == []
    assert reviewer.state == "question"

    reviewer._question_rendered = True
    reviewer._showAnswer()

    assert reviewer.state == "answer"
    assert calls == [
        "_setQAInteractionEnabled(false);",
        '_showAnswer("back", null, "answer:2:123");',
    ]


def test_note_edit_redraws_answer_while_previous_redraw_is_rendering(
    monkeypatch,
) -> None:
    calls: list[str] = []
    stored_back = ["散歩[]"]

    class Card:
        id = 123

        def load(self) -> None:
            self.back = stored_back[0]

        def answer(self) -> str:
            return self.back

        def autoplay(self) -> bool:
            return False

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review", fade_in_webview=lambda: None)
    reviewer.web = SimpleNamespace(eval=lambda script: calls.append(script))
    reviewer.card = Card()
    reviewer.state = "answer"
    reviewer._v3 = object()
    reviewer._qa_update_id = 1
    reviewer._refresh_needed = None
    reviewer._mungeQA = lambda text: text
    monkeypatch.setattr(reviewer_module.av_player, "play_tags", lambda sounds: None)

    # Returning focus redraws from the note saved while typing...
    reviewer._refresh_needed = RefreshNeeded.NOTE_TEXT
    reviewer.refresh_if_needed()
    # ...and the editor's final save lands before that answer has painted.
    stored_back[0] = "散歩[さんぽ]"
    reviewer.op_executed(OpChanges(note_text=True), handler=None, focused=True)

    assert (
        calls[-1] == f'_showAnswer({json.dumps("散歩[さんぽ]")}, null, "answer:3:123");'
    )
    assert reviewer._answer_update_id == 3


def test_typed_answer_waits_for_current_question_rendered() -> None:
    calls: list[str] = []

    class Web:
        def evalWithCallback(
            self, script: str, callback: Callable[[str], None]
        ) -> None:
            calls.append(script)
            callback("typed")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.state = "question"
    reviewer.card = SimpleNamespace(id=123)
    reviewer.typedAnswer = None
    reviewer._question_update_id = 1
    reviewer._question_rendered = False
    reviewer._showAnswer = lambda: calls.append("show")

    reviewer._getTypedAnswer()

    assert calls == []
    assert reviewer.typedAnswer is None

    reviewer._question_rendered = True
    reviewer._getTypedAnswer()

    assert calls == ["getTypedAnswer();", "show"]
    assert reviewer.typedAnswer == "typed"


def test_stale_typed_answer_callback_ignored_after_question_update_changes() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.state = "question"
    reviewer.card = SimpleNamespace(id=123)
    reviewer.typedAnswer = None
    reviewer._question_update_id = 2
    reviewer._question_rendered = True
    reviewer._showAnswer = lambda: (_ for _ in ()).throw(
        AssertionError("stale callback should not show the answer")
    )

    reviewer._onTypedAnswer("typed", 123, 1)

    assert reviewer.typedAnswer is None


def test_blocked_review_actions_ignore_enter_and_answer_shortcuts() -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("review action should be blocked")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.web = SimpleNamespace(evalWithCallback=fail)
    reviewer.bottom = SimpleNamespace(web=SimpleNamespace(evalWithCallback=fail))
    reviewer.card = SimpleNamespace(id=123, answer=fail)
    reviewer._v3 = object()
    reviewer._answer_rendered = True
    reviewer.set_review_actions_blocked(True)

    reviewer.state = "question"
    reviewer.onEnterKey()
    reviewer._showAnswer()

    reviewer.state = "answer"
    reviewer.onEnterKey()
    reviewer._answerCard(3)

    assert reviewer.state == "answer"


def test_answer_only_block_allows_show_answer_but_not_rating() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.mw = SimpleNamespace(state="review")
    reviewer.state = "question"
    reviewer._review_actions_blocked = False
    reviewer._review_actions_block_id = 0
    reviewer._review_answer_actions_blocked = False
    reviewer._review_answer_actions_block_id = 0
    reviewer._v3 = object()
    calls: list[str] = []
    reviewer._getTypedAnswer = lambda: calls.append("show")

    reviewer._set_review_answer_actions_blocked(True)
    reviewer.onEnterKey()

    assert calls == ["show"]

    reviewer.state = "answer"
    reviewer._answer_rendered = True
    reviewer._answerCard(3)

    assert calls == ["show"]


def test_show_question_preserves_existing_review_action_block(
    monkeypatch,
) -> None:
    calls: list[str] = []

    class Card:
        id = 123
        ord = 0

        def question(self) -> str:
            return "front"

        def answer(self) -> str:
            return "back"

        def autoplay(self) -> bool:
            return False

    class Web:
        def setPlaybackRequiresGesture(self, value: bool) -> None:
            calls.append(f"gesture:{value}")

        def eval(self, script: str) -> None:
            calls.append("eval")

        def evalWithCallback(
            self, script: str, callback: Callable[[str], None]
        ) -> None:
            callback("")

        def update(self) -> None:
            calls.append("update")

    monkeypatch.setattr(
        reviewer_module.theme_manager,
        "body_classes_for_card_ord",
        lambda _card_ord: "",
    )
    monkeypatch.setattr(
        reviewer_module.av_player,
        "play_tags",
        lambda sounds: calls.append("audio"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            media=SimpleNamespace(escape_media_filenames=lambda text: text)
        ),
        web=SimpleNamespace(setFocus=lambda: calls.append("focus")),
        state="review",
    )
    reviewer.card = Card()
    reviewer._reps = 0
    reviewer._qa_update_id = 0
    reviewer._v3 = object()
    reviewer.auto_advance_enabled = False
    reviewer._mungeQA = lambda text: text
    reviewer._run_state_mutation_hook = lambda: calls.append("mutation")
    reviewer._update_flag_icon = lambda: calls.append("flag")
    reviewer._update_mark_icon = lambda: calls.append("mark")
    reviewer._showAnswerButton = lambda: calls.append("button")
    reviewer._auto_advance_to_answer_if_enabled = lambda: calls.append("auto")
    reviewer._run_after_question_shown_callbacks = lambda: calls.append("after")
    reviewer.set_review_actions_blocked(True)

    reviewer._showQuestion()

    assert reviewer._review_actions_are_blocked() is True
    assert "button" not in calls

    reviewer._showAnswer = lambda: calls.append("answer")
    reviewer._linkHandler("ans")

    assert "answer" not in calls

    reviewer.set_review_actions_blocked(False)
    reviewer._linkHandler("qaPresented:question:1:123")
    assert "button" in calls
    reviewer._linkHandler("ans")

    assert calls[-1] == "answer"


def test_answer_buttons_wait_for_pending_scheduling_states() -> None:
    class Progress:
        def __init__(self) -> None:
            self.single_shots = 0

        def single_shot(self, delay: int, callback: Callable[[], None]) -> None:
            self.single_shots += 1

    reviewer = Reviewer.__new__(Reviewer)
    progress = Progress()
    reviewer.mw = SimpleNamespace(progress=progress)
    reviewer._scheduling_states_pending = True
    reviewer._v3 = SimpleNamespace(states=SchedulingStates())
    reviewer._answerButtons = lambda: (_ for _ in ()).throw(
        AssertionError("answer buttons should wait for scheduling states")
    )

    reviewer._showEaseButtons()

    assert progress.single_shots == 1


def test_answer_card_populates_empty_scheduling_states_before_answering(
    monkeypatch,
) -> None:
    populated_states = scheduling_states_with_review_current()
    built_with: list[SchedulingStates] = []

    class Scheduler:
        def get_scheduling_states(
            self, card_id: int, desired_retention_override: float | None = None
        ) -> SchedulingStates:
            assert card_id == 123
            assert desired_retention_override == 0.8
            return populated_states

        def build_answer(
            self,
            *,
            card: object,
            states: SchedulingStates,
            rating: int,
            desired_retention_override: float | None = None,
        ) -> object:
            built_with.append(states)
            return SimpleNamespace(new_state=states.good)

    class Operation:
        def __init__(self, after_answer: Callable[[], None]) -> None:
            self._after_answer = after_answer

        def failure(self, callback: Callable[[Exception], None]) -> Operation:
            return self

        def success(self, callback: Callable[[object], None]) -> Operation:
            return self

        def run_in_background(self, *, initiator: object) -> None:
            self._after_answer()

    captured_answers: list[object] = []

    def fake_answer_card(
        *,
        parent: object,
        answer: object,
        after_answer: Callable[[], None],
    ) -> Operation:
        captured_answers.append(answer)
        return Operation(after_answer)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123, custom_data='{"v":"reschedule"}')
    reviewer.mw = SimpleNamespace(
        state="review", col=SimpleNamespace(sched=Scheduler())
    )
    reviewer.state = "answer"
    reviewer._answer_rendered = True
    reviewer._desired_retention_override = 0.8
    reviewer._scheduling_states_pending = False
    reviewer._v3 = SimpleNamespace(
        states=SchedulingStates(), rating_from_ease=lambda ease: ease
    )

    monkeypatch.setattr("aqt.reviewer.answer_card", fake_answer_card)

    reviewer._answerCard(3)

    assert built_with == [populated_states]
    assert captured_answers
    assert reviewer._v3.states.current.custom_data == '{"v":"reschedule"}'


def test_answer_card_updates_rwkv_state_and_queue_score_before_advancing(
    monkeypatch,
) -> None:
    states = scheduling_states_with_review_current()
    calls: list[str] = []
    captured_answers: list[object] = []

    class Scheduler:
        def build_answer(
            self,
            *,
            card: object,
            states: SchedulingStates,
            rating: int,
            desired_retention_override: float | None = None,
        ) -> object:
            return SimpleNamespace(new_state=states.good)

        def state_is_leech(self, new_state: object) -> bool:
            return False

    class Operation:
        def __init__(self, after_answer: Callable[[], None]) -> None:
            self._after_answer = after_answer
            self._callback: Callable[[object], None] | None = None

        def failure(self, callback: Callable[[Exception], None]) -> Operation:
            return self

        def success(self, callback: Callable[[object], None]) -> Operation:
            self._callback = callback
            return self

        def run_in_background(self, *, initiator: object) -> None:
            assert self._callback is not None
            self._after_answer()
            self._callback(SimpleNamespace())

    def fake_answer_card(
        *,
        parent: object,
        answer: object,
        after_answer: Callable[[], None],
    ) -> Operation:
        captured_answers.append(answer)
        return Operation(after_answer)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123, custom_data="", queue=0)
    reviewer.mw = SimpleNamespace(
        state="review",
        col=SimpleNamespace(sched=Scheduler()),
        update_undo_actions=lambda: calls.append("undo"),
    )
    reviewer.state = "answer"
    reviewer._answer_rendered = True
    reviewer._desired_retention_override = 0.85
    reviewer._desired_retention_override_is_final = True
    reviewer._scheduling_states_pending = False
    reviewer._v3 = SimpleNamespace(
        states=states,
        rating_from_ease=lambda ease: ease,
    )
    reviewer._rwkv_review_prediction = aqt.rwkv_scheduler.RwkvReviewerPrediction(
        card_id=123,
        retrievability=0.62,
        review_enabled=True,
        interval_override_used=True,
        s90_overrides=aqt.rwkv_scheduler.RwkvIntervalOverride(good=10),
    )
    reviewer._after_answering = lambda ease: calls.append("after")

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "record_reviewer_answer",
        lambda reviewer, card, ease: calls.append("rwkv"),
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "refresh_answered_card_queue_score",
        lambda reviewer, card: calls.append(f"score:{card.id}"),
    )

    monkeypatch.setattr("aqt.reviewer.answer_card", fake_answer_card)

    def mark_grade_target(answer: tuple[bool, int], reviewer: Reviewer, card: object):
        # A previous blocked attempt cannot carry this flag into a new answer.
        assert reviewer._desired_retention_override_is_final is False
        reviewer._desired_retention_override_is_final = True
        return answer

    monkeypatch.setattr(
        reviewer_module.gui_hooks, "reviewer_will_answer_card", mark_grade_target
    )

    reviewer._answerCard(3)

    assert calls == ["rwkv", "score:123", "undo", "after"]
    assert captured_answers[0].rwkv_s90 == 10
    assert captured_answers[0].rwkv_retrievability == 0.62
    assert captured_answers[0].desired_retention_override_is_final is True


def test_after_answering_tracks_answered_card() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.check_timebox = lambda: True

    reviewer._after_answering(3)

    assert reviewer._answeredIds == [123]


@pytest.mark.parametrize("precompute", [True, False])
def test_after_answering_uses_precomputed_queue_or_waits_for_full_refresh(
    monkeypatch: pytest.MonkeyPatch, precompute: bool
) -> None:
    calls: list[str] = []
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.state = "transition"
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(new_count=0, learning_count=0, review_count=5)
    )
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = lambda *args, **kwargs: (
        calls.append("refresh-before-next")
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler, "reviewer_queue_order_enabled", lambda _: True
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler, "reviewer_queue_order_refresh_due", lambda _: precompute
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_before_next_card",
        lambda _: not precompute,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_needs_intervening_review_refresh",
        lambda _: False,
    )

    reviewer._after_answering(3)

    assert calls == (["next"] if precompute else ["refresh-before-next"])
    assert bool(getattr(reviewer, "_rwkv_deferred_queue_refresh", None)) is precompute


def test_after_answering_refreshes_rwkv_queue_order_after_next_card(
    monkeypatch,
) -> None:
    calls: list[str] = []
    budgets = []
    work = object()
    result = object()

    def prepare_reviewer_queue_order_async_work(reviewer: object, **kwargs) -> object:
        budgets.append(kwargs["wait_budget"])
        calls.append("build")
        return work

    def score_reviewer_queue_order_async_work(arg: object, **kwargs) -> object:
        assert arg is work
        budgets.append(kwargs["wait_budget"])
        calls.append("score")
        return result

    def install_reviewer_queue_order_async_result(
        reviewer: object, arg: object, **kwargs
    ) -> bool:
        assert arg is result
        budgets.append(kwargs["wait_budget"])
        calls.append("install")
        return True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], None],
            on_done: Callable[[Future[None]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            value = task()
            future: Future[object] = Future()
            future.set_result(value)
            on_done(future)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.state = "transition"
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )
    reviewer.check_timebox = lambda: False

    def next_card() -> None:
        calls.append("next")
        reviewer.card = SimpleNamespace(id=456)
        reviewer.state = "question"

    reviewer.nextCard = next_card

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install_reviewer_queue_order_async_result,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_needs_intervening_review_refresh",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "update_reviewer_queue_intervening_reviews",
        lambda reviewer, card: calls.append(f"intervening:{card.id}"),
    )

    reviewer._after_answering(3)

    assert calls == ["intervening:123", "next"]
    assert reviewer._answeredIds == [123]

    reviewer._run_after_question_shown_callbacks()

    assert len(budgets) == 3
    assert budgets[0] is budgets[1] is budgets[2]
    assert budgets[0].remaining_seconds > 0
    assert calls == [
        "intervening:123",
        "next",
        "collection",
        "build",
        "free",
        "score",
        "collection",
        "install",
        "undo",
    ]
    assert reviewer._answeredIds == [123]


def test_after_answering_deferred_refresh_skips_queue_rewrite_without_intervening_guard(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_before_next_card",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_needs_intervening_review_refresh",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "update_reviewer_queue_intervening_reviews",
        lambda reviewer, card: calls.append("intervening"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.state = "transition"
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")

    reviewer._after_answering(3)

    assert calls == ["next"]
    assert reviewer._answeredIds == [123]


def test_after_answering_refreshes_invalidated_rwkv_queue_before_next_card(
    monkeypatch,
) -> None:
    calls: list[str] = []
    work = object()
    result = object()

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda reviewer, **kwargs: calls.append("build") or work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        lambda queued_work, *, wait_for_backend=False, wait_budget=None: (
            calls.append(f"score:{wait_for_backend}") or result
        ),
    )

    def install(reviewer: object, scored_result: object, **kwargs) -> bool:
        assert scored_result is result
        calls.append("install")
        aqt.rwkv_scheduler._clear_reviewer_queue_order_refresh_required(
            reviewer,
            through_generation=1,
        )
        return True

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_before_next_card",
        lambda reviewer: False,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer._rwkv_review_queue_refresh_required = 1
    reviewer.state = "transition"
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(
            new_count=0,
            learning_count=0,
            review_count=10,
        )
    )
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")

    reviewer._after_answering(3)

    assert calls == [
        "collection",
        "build",
        "free",
        "score:True",
        "collection",
        "install",
        "undo",
        "next",
    ]
    assert reviewer._answeredIds == [123]
    assert not aqt.rwkv_scheduler.reviewer_queue_order_refresh_required(reviewer)


def test_after_answering_refreshes_rwkv_queue_before_closing_last_card(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: False,
    )

    def prepare_then_next(
        queued_at: float | None = None,
        *,
        answered_card_id: int | None = None,
        fade_after: bool = False,
        show_next_card: bool = False,
    ) -> None:
        assert queued_at is not None
        assert fade_after is False
        calls.append(f"prepare:{answered_card_id}:{show_next_card}")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(
            new_count=0,
            learning_count=0,
            review_count=1,
        )
    )
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next

    reviewer._after_answering(3)

    assert calls == ["prepare:123:True"]
    assert reviewer._answeredIds == [123]


@pytest.mark.parametrize(
    ("new_count", "learning_count"),
    [(10, 0), (0, 10)],
    ids=["new-cards-after-reviews", "relearning-after-reviews"],
)
def test_after_answering_refreshes_rwkv_queue_before_leaving_reviews(
    monkeypatch,
    new_count: int,
    learning_count: int,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: False,
    )

    def prepare_then_next(
        queued_at: float | None = None,
        *,
        answered_card_id: int | None = None,
        fade_after: bool = False,
        show_next_card: bool = False,
    ) -> None:
        assert queued_at is not None
        assert fade_after is False
        calls.append(f"prepare:{answered_card_id}:{show_next_card}")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(
            new_count=new_count,
            learning_count=learning_count,
            review_count=1,
        ),
        top_card=lambda: SimpleNamespace(queue=reviewer_module.QueuedCards.REVIEW),
    )
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next

    reviewer._after_answering(1)

    assert calls == ["prepare:123:True"]
    assert reviewer._answeredIds == [123]


def test_last_queued_card_leaves_review_when_scoring_is_unavailable(
    monkeypatch,
) -> None:
    calls: list[str] = []

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda reviewer, **kwargs: calls.append("build") or None,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: pytest.fail("last-card refresh must not use legacy fallback"),
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda *args, **kwargs: pytest.fail("failed snapshot must not prewarm"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "transition"
    reviewer._review_card_generation = 7
    reviewer.mw = SimpleNamespace(
        state="review",
        moveToState=calls.append,
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )

    def next_card() -> None:
        calls.append("next")
        reviewer.card = None
        reviewer.state = "overview"

    reviewer.nextCard = next_card

    reviewer._prepare_rwkv_queue_order_then_next_card(
        answered_card_id=123,
        show_next_card=True,
    )

    assert calls == ["collection", "build", "undo", "overview"]


def test_required_rwkv_queue_refresh_waits_and_retries_stale_install(
    monkeypatch,
) -> None:
    calls: list[str] = []
    first_work = object()
    second_work = object()
    first_result = object()
    second_result = object()
    works = iter((first_work, second_work))

    def prepare_reviewer_queue_order_async_work(reviewer: object, **kwargs) -> object:
        work = next(works)
        calls.append("build:first" if work is first_work else "build:second")
        return work

    def score_reviewer_queue_order_async_work(
        work: object,
        *,
        wait_for_backend: bool = False,
        wait_budget=None,
    ) -> object:
        assert wait_for_backend is True
        assert wait_budget is None
        if work is first_work:
            calls.append("score:first")
            return first_result
        assert work is second_work
        calls.append("score:second")
        return second_result

    def install_reviewer_queue_order_async_result(
        reviewer: object,
        result: object,
        **kwargs,
    ) -> bool:
        if result is first_result:
            calls.append("install:first")
            return False
        assert result is second_result
        calls.append("install:second")
        return True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install_reviewer_queue_order_async_result,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "transition"
    reviewer._review_card_generation = 7
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )

    def next_card() -> None:
        calls.append("next")
        reviewer.card = SimpleNamespace(id=456)
        reviewer.state = "question"

    reviewer.nextCard = next_card

    reviewer._prepare_rwkv_queue_order_then_next_card(
        answered_card_id=123,
        show_next_card=True,
    )

    assert calls == [
        "collection",
        "build:first",
        "free",
        "score:first",
        "collection",
        "install:first",
        "collection",
        "build:second",
        "free",
        "score:second",
        "collection",
        "install:second",
        "undo",
        "next",
    ]


def test_rwkv_queue_refresh_coalesces_overlapping_requests(monkeypatch) -> None:
    jobs: list[
        tuple[
            Callable[[], object],
            Callable[[Future[object]], None],
            bool,
        ]
    ] = []
    calls: list[str] = []
    completed: list[str] = []
    build_count = 0

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            jobs.append((task, on_done, uses_collection))

    def prepare(reviewer: object, **kwargs) -> object:
        nonlocal build_count
        build_count += 1
        calls.append(f"build:{build_count}")
        return SimpleNamespace(number=build_count)

    def score(work: object, **kwargs) -> object:
        number = getattr(work, "number")
        calls.append(f"score:{number}")
        return SimpleNamespace(number=number)

    def install(reviewer: object, result: object, **kwargs) -> bool:
        calls.append(f"install:{getattr(result, 'number')}")
        return True

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._review_card_generation = 1
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )

    reviewer._prepare_rwkv_queue_order_async(
        on_finished=lambda installed: completed.append("first"),
    )
    reviewer._prepare_rwkv_queue_order_async(
        on_finished=lambda installed: completed.append("second"),
    )
    reviewer._prepare_rwkv_queue_order_async(
        on_finished=lambda installed: completed.append("third"),
    )

    assert len(jobs) == 1
    while jobs:
        task, on_done, _uses_collection = jobs.pop(0)
        future: Future[object] = Future()
        future.set_result(task())
        on_done(future)

    assert calls == [
        "build:1",
        "score:1",
        "install:1",
        "undo",
        "build:2",
        "score:2",
        "install:2",
        "undo",
    ]
    assert completed == ["first", "second", "third"]
    assert reviewer._rwkv_queue_refresh_in_flight is False
    assert not hasattr(reviewer, "_rwkv_queue_refresh_pending")


def test_after_answering_interval_refresh_prefetches_during_next_question(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        reviewer_module.tr,
        "decks_review_limit_tooltip",
        lambda *, total, count: f"{total} due; limit allows {count} reviews.",
    )
    calls: list[str] = []
    bottom_scripts: list[str] = []
    work = object()
    result = SimpleNamespace(deck_id=123)
    queued_cards = QueuedCards(
        new_count=2,
        learning_count=1,
        review_count=9,
    )

    def prepare_reviewer_queue_order_async_work(reviewer: object, **kwargs) -> object:
        assert reviewer.card.id == 333
        assert reviewer.state == "question"
        calls.append("build")
        return work

    def score_reviewer_queue_order_async_work(arg: object, **kwargs) -> object:
        assert arg is work
        calls.append("score")
        return result

    def install_reviewer_queue_order_async_result(
        reviewer: object, arg: object, **kwargs
    ) -> bool:
        assert arg is result
        calls.append("install")
        return True

    class Scheduler:
        def deck_due_tree(self, deck_id: int) -> object:
            assert deck_id == 123
            return SimpleNamespace(review_uncapped_including_children=20)

        def rebuild_queued_cards_preserving_current_card(
            self,
            current_card_id: int,
        ) -> object:
            assert current_card_id == 333
            calls.append("counts")
            return QueuedCards(
                new_count=5,
                learning_count=4,
                review_count=7,
            )

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], None],
            on_done: Callable[[Future[None]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            value = task()
            future: Future[object] = Future()
            future.set_result(value)
            on_done(future)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=222)
    reviewer._answeredIds = [111]
    reviewer.state = "transition"
    reviewer._review_card_generation = 4
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            conf={"dueCounts": True},
            sched=Scheduler(),
            decks=SimpleNamespace(get_current_id=lambda: 123),
        ),
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: bottom_scripts.append(script))
    )
    reviewer.check_timebox = lambda: False

    def next_card() -> None:
        calls.append("next:333")
        reviewer._review_card_generation += 1
        reviewer.card = SimpleNamespace(id=333)
        reviewer.state = "question"
        reviewer._v3 = SimpleNamespace(
            queued_cards=queued_cards,
            counts=lambda: (
                2,
                [
                    queued_cards.new_count,
                    queued_cards.learning_count,
                    queued_cards.review_count,
                ],
            ),
        )

    reviewer.nextCard = next_card

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install_reviewer_queue_order_async_result,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: len(reviewer._answeredIds) % 2 == 0,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_needs_intervening_review_refresh",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "update_reviewer_queue_intervening_reviews",
        lambda reviewer, card: calls.append(f"intervening:{card.id}"),
    )

    reviewer._after_answering(3)

    assert calls == ["intervening:222", "next:333"]
    assert reviewer._answeredIds == [111, 222]
    assert "<u>…</u>" in reviewer._remaining()
    assert " (/20)" not in reviewer._remaining()

    reviewer._run_after_question_shown_callbacks()

    assert calls == [
        "intervening:222",
        "next:333",
        "collection",
        "build",
        "free",
        "score",
        "collection",
        "install",
        "counts",
        "undo",
    ]
    assert reviewer._answeredIds == [111, 222]
    assert queued_cards.review_count == 9
    assert "<span class=new-count>5</span>" in reviewer._remaining()
    assert "<span class=learn-count>4</span>" in reviewer._remaining()
    assert "<u>7</u>" in reviewer._remaining()
    assert " (/20)" in reviewer._remaining()
    assert len(bottom_scripts) == 1
    assert 'setRemainingCounts(5, 4, 7, " (/20)",' in bottom_scripts[0]


def test_deferred_rwkv_count_update_ignores_stale_card_generation() -> None:
    scripts: list[str] = []
    queued_cards = QueuedCards(
        new_count=1,
        learning_count=2,
        review_count=9,
    )
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=456)
    reviewer.state = "question"
    reviewer._review_card_generation = 6
    reviewer._rwkv_remaining_count_override = (5, None)
    reviewer._v3 = SimpleNamespace(queued_cards=queued_cards)
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: scripts.append(script))
    )

    reviewer._finish_rwkv_remaining_count_refresh(
        card_id=333,
        generation=5,
        counts=QueuedCards(new_count=3, learning_count=4, review_count=7),
    )

    assert (
        queued_cards.new_count,
        queued_cards.learning_count,
        queued_cards.review_count,
    ) == (1, 2, 9)
    assert scripts == []


def test_failed_deferred_rwkv_count_refresh_restores_queued_count() -> None:
    scripts: list[str] = []
    queued_cards = QueuedCards(
        new_count=1,
        learning_count=2,
        review_count=9,
    )
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=333)
    reviewer.state = "question"
    reviewer._review_card_generation = 5
    reviewer._rwkv_remaining_count_override = (5, None)
    reviewer._v3 = SimpleNamespace(queued_cards=queued_cards)
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            conf={"dueCounts": True},
            decks=SimpleNamespace(get_current_id=lambda: 123),
            sched=SimpleNamespace(deck_due_tree=lambda _deck_id: None),
        )
    )
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: scripts.append(script))
    )

    reviewer._finish_rwkv_remaining_count_refresh(
        card_id=333,
        generation=5,
        counts=None,
    )

    assert reviewer._rwkv_remaining_count_override is None
    assert scripts == ['setRemainingCounts(1, 2, 9, "", "");']


def test_after_answering_rwkv_new_gather_refreshes_before_next_card(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_before_next_card",
        lambda reviewer: True,
    )

    def prepare_then_next(
        queued_at: float | None = None,
        *,
        answered_card_id: int | None = None,
        fade_after: bool = False,
        show_next_card: bool = False,
    ) -> None:
        assert queued_at is not None
        assert fade_after is False
        calls.append(f"prepare:{answered_card_id}:{show_next_card}")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=222)
    reviewer._answeredIds = [111]
    reviewer._v3 = SimpleNamespace(
        queued_cards=SimpleNamespace(
            new_count=2,
            learning_count=0,
            review_count=0,
        )
    )
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next

    reviewer._after_answering(3)

    assert calls == ["prepare:222:True"]
    assert reviewer._answeredIds == [111, 222]


def test_after_answering_skips_rwkv_queue_order_until_refresh_due(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: False,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")

    reviewer._after_answering(3)

    assert calls == ["next"]
    assert reviewer._answeredIds == [123]


def test_after_answering_updates_repeat_guards_between_full_refreshes(
    monkeypatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_refresh_due",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_needs_intervening_review_refresh",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "update_reviewer_queue_intervening_reviews",
        lambda reviewer, card: calls.append("guards"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")

    reviewer._after_answering(3)

    assert calls == ["guards", "next"]


def test_after_answering_without_rwkv_queue_order_fetches_next_immediately(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: False,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.check_timebox = lambda: False
    reviewer.nextCard = lambda: calls.append("next")

    reviewer._after_answering(3)

    assert calls == ["prepare", "next"]


def test_after_answering_preserves_mixed_fsrs_queue_with_rwkv_disabled(
    tmp_path: Path,
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        col.set_config("fsrs", True)
        deck_id = col.decks.get_current_id()
        config = col.decks.config_dict_for_deck_id(deck_id)
        config.update(
            fsrsVersion=DeckConfig.Config.FSRS_VERSION_SEVEN,
            newMix=DeckConfig.Config.REVIEW_MIX_MIX_WITH_REVIEWS,
            rwkvReviewEnabled=False,
            rwkvReviewInstantOrderEnabled=False,
        )
        col.decks.update_config(config)
        notetype = col.models.current()
        assert notetype is not None
        for index in range(8):
            note = col.new_note(notetype)
            note.fields[0] = str(index)
            col.add_note(note, deck_id)
            if index >= 6:
                col.sched.set_due_date([note.cards()[0].id], "0")

        reviewer = Reviewer.__new__(Reviewer)
        reviewer.mw = SimpleNamespace(col=col)
        reviewer._answeredIds = []
        reviewer.check_timebox = lambda: False
        reviewer.nextCard = lambda: setattr(reviewer, "card", col.sched.getCard())
        reviewer.nextCard()
        shown_queues: list[int] = []
        for _ in range(8):
            assert reviewer.card is not None
            shown_queues.append(reviewer.card.queue)
            col.sched.answerCard(reviewer.card, 4)
            reviewer._after_answering(4)

        assert shown_queues == [
            QUEUE_TYPE_NEW,
            QUEUE_TYPE_NEW,
            QUEUE_TYPE_REV,
            QUEUE_TYPE_NEW,
            QUEUE_TYPE_NEW,
            QUEUE_TYPE_REV,
            QUEUE_TYPE_NEW,
            QUEUE_TYPE_NEW,
        ]
        assert reviewer.card is None
    finally:
        col.close()


def test_cleanup_triggers_rwkv_queue_order_exit_refresh(monkeypatch) -> None:
    calls: list[str] = []
    work = object()
    result = object()

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            value = task()
            future: Future[object] = Future()
            future.set_result(value)
            on_done(future)

    def prepare_reviewer_queue_order_async_work(
        reviewer: object,
        *,
        reason: str = "review queue",
        wait_for_backend: bool = False,
        wait_budget=None,
    ) -> object:
        calls.append(f"build:{reason}")
        return work

    def score_reviewer_queue_order_async_work(arg: object, **kwargs) -> object:
        assert arg is work
        calls.append("score")
        return result

    def install_reviewer_queue_order_async_result(
        reviewer: object,
        arg: object,
        **kwargs,
    ) -> bool:
        assert arg is result
        calls.append("install")
        return True

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_exit_refresh_needed",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score_reviewer_queue_order_async_work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install_reviewer_queue_order_async_result,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "request_rwkv_state_cache_recovery",
        lambda _mw, **_kwargs: calls.append("recover"),
    )
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = [123]
    reviewer.auto_advance_enabled = True
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
    )

    reviewer.cleanup()

    assert calls == [
        "collection",
        "build:review queue exit refresh",
        "free",
        "score",
        "collection",
        "install",
        "undo",
        "recover",
    ]
    assert reviewer.card is None
    assert reviewer.auto_advance_enabled is False


def test_cleanup_skips_rwkv_queue_order_exit_refresh_without_answers(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_exit_refresh_needed",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "request_rwkv_state_cache_recovery",
        lambda _mw, **_kwargs: calls.append("recover"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer._answeredIds = []
    reviewer.auto_advance_enabled = True
    reviewer._rwkv_deferred_queue_refresh = object()
    reviewer._rwkv_empty_queue_refresh = object()
    reviewer._rwkv_after_question_shown_callbacks = [lambda: calls.append("stale")]
    reviewer.mw = object()

    reviewer.cleanup()

    assert calls == ["recover"]
    assert reviewer.card is None
    assert reviewer.auto_advance_enabled is False
    assert reviewer._rwkv_deferred_queue_refresh is None
    assert reviewer._rwkv_empty_queue_refresh is None
    assert reviewer._rwkv_after_question_shown_callbacks == []


def test_refresh_queues_with_rwkv_queue_order_prepares_before_first_card(
    monkeypatch,
) -> None:
    calls: list[str] = []
    work = object()
    result = object()

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], None],
            on_done: Callable[[Future[None]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    def next_card() -> None:
        calls.append("next")
        reviewer.card = SimpleNamespace(id=123)
        reviewer.state = "question"

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda reviewer, **kwargs: calls.append("prepare") or work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        lambda value, **kwargs: calls.append("score") or result,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        lambda reviewer, value, **kwargs: calls.append("install") or True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prewarm_reviewer_queue_score_cache",
        lambda *args, **kwargs: pytest.fail(
            "installed queue scores must not trigger a redundant prewarm"
        ),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = None
    reviewer.state = "overview"
    reviewer._refresh_needed = RefreshNeeded.QUEUES
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        fade_in_webview=lambda: calls.append("fade"),
    )
    reviewer.nextCard = next_card

    reviewer.refresh_if_needed()

    assert calls == [
        "collection",
        "prepare",
        "free",
        "score",
        "collection",
        "install",
        "next",
        "fade",
    ]
    assert reviewer._refresh_needed is None


def test_study_queue_refresh_with_rwkv_queue_order_prepares_before_replacing_current_card(
    monkeypatch,
) -> None:
    calls: list[str] = []
    work = object()
    result = object()

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], None],
            on_done: Callable[[Future[None]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    def next_card() -> None:
        calls.append("next")
        reviewer.card = SimpleNamespace(id=456)
        reviewer.state = "question"

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda reviewer, **kwargs: calls.append("prepare") or work,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        lambda value, **kwargs: calls.append("score") or result,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        lambda reviewer, value, **kwargs: calls.append("install") or True,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123, load=lambda: None)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer.mw = SimpleNamespace(
        taskman=Taskman(),
        fade_in_webview=lambda: calls.append("fade"),
    )
    reviewer.nextCard = next_card

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=True)

    assert calls == [
        "collection",
        "prepare",
        "free",
        "score",
        "collection",
        "install",
        "next",
        "fade",
    ]
    assert reviewer.card.id == 456
    assert reviewer._refresh_needed is None
    assert dirty is False


def test_bury_current_rwkv_undo_restored_card_refreshes_queue(monkeypatch) -> None:
    calls: list[str] = []

    class Operation:
        def success(self, callback: Callable[[object], None]) -> Operation:
            self.callback = callback
            return self

        def run_in_background(self) -> None:
            assert reviewer._rwkv_undo_restored_card_active
            self.callback(SimpleNamespace(count=1))
            calls.append("operation-succeeded")
            changes = OpChanges()
            changes.study_queues = True
            reviewer.op_executed(changes, handler=None, focused=True)

    def bury_cards(*, parent: object, card_ids: list[int]) -> Operation:
        assert parent is reviewer.mw
        assert card_ids == [123]
        return Operation()

    def prepare_then_next(*args: object, **kwargs: object) -> None:
        assert not args
        assert kwargs == {"fade_after": True, "show_next_card": True}
        calls.append("prepare")

    monkeypatch.setattr(reviewer_module, "bury_cards", bury_cards)
    monkeypatch.setattr(reviewer_module, "tooltip", calls.append)
    monkeypatch.setattr(
        reviewer_module.tr,
        "studying_cards_buried",
        lambda *, count: f"buried:{count}",
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123, load=lambda: None)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._rwkv_undo_restored_card_active = True
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next
    reviewer.mw = SimpleNamespace()

    reviewer.bury_current_card()

    assert not reviewer._rwkv_undo_restored_card_active
    assert calls == ["buried:1", "operation-succeeded", "prepare"]
    assert reviewer._refresh_needed is None


def test_study_queue_refresh_with_rwkv_undo_card_skips_queue_order_prepare(
    monkeypatch,
) -> None:
    calls: list[str] = []

    def next_card() -> None:
        calls.append("next")
        assert aqt.rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 456
        reviewer.card = SimpleNamespace(id=456)
        reviewer.state = "question"

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer.mw = SimpleNamespace(fade_in_webview=lambda: calls.append("fade"))
    reviewer.nextCard = next_card
    aqt.rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [456])

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=True)

    assert calls == ["next", "fade"]
    assert reviewer.card.id == 456
    assert reviewer._refresh_needed is None
    assert dirty is False


def test_study_queue_refresh_with_rwkv_undo_card_runs_when_unfocused(
    monkeypatch,
) -> None:
    calls: list[str] = []

    def next_card() -> None:
        calls.append("next")
        assert aqt.rwkv_scheduler.pop_reviewer_undo_card_id(reviewer) == 456
        reviewer.card = SimpleNamespace(id=456)
        reviewer.state = "question"

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer.mw = SimpleNamespace(fade_in_webview=lambda: calls.append("fade"))
    reviewer.nextCard = next_card
    reviewer._prepare_rwkv_queue_order_then_next_card = lambda *args, **kwargs: (
        _ for _ in ()
    ).throw(AssertionError("undo-restored card should not wait for ascending order"))
    aqt.rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [456])

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=False)

    assert calls == ["next", "fade"]
    assert reviewer.card.id == 456
    assert reviewer._refresh_needed is None
    assert dirty is False


@pytest.mark.parametrize("focused", [True, False])
def test_study_queue_refresh_while_rwkv_undo_restored_card_is_active_is_ignored(
    monkeypatch,
    focused: bool,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "undo-restored card should not be replaced by queue refresh"
        )

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        fail,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=456, load=lambda: None)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._rwkv_undo_restored_card_active = True
    reviewer.nextCard = fail
    reviewer._prepare_rwkv_queue_order_then_next_card = fail
    reviewer.mw = SimpleNamespace(fade_in_webview=fail)

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=focused)

    assert reviewer.card.id == 456
    assert reviewer._refresh_needed is None
    assert dirty is False


@pytest.mark.parametrize(("field", "value"), [("queue", -1), ("due", 20), ("did", 2)])
def test_study_queue_refresh_advances_when_rwkv_undo_restored_card_schedule_changes(
    monkeypatch, field: str, value: int
) -> None:
    calls: list[str] = []

    def prepare_then_next(*args: object, **kwargs: object) -> None:
        assert kwargs == {"fade_after": True, "show_next_card": True}
        calls.append("prepare")
        reviewer.nextCard()
        reviewer.mw.fade_in_webview()

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(
        id=456, did=1, odid=0, queue=2, type=2, due=10, odue=0, ivl=1, left=0
    )
    reviewer.card.load = lambda: setattr(reviewer.card, field, value)
    reviewer._rwkv_undo_restored_card_state = (1, 0, 2, 2, 10, 0, 1, 0)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._qa_transition_active = False
    reviewer._qa_update_id = 0
    reviewer._review_card_generation = 1
    reviewer._rwkv_undo_restored_card_active = True
    reviewer._show_answer_timer = None
    reviewer._show_question_timer = None
    reviewer.web = SimpleNamespace(eval=lambda script: calls.append(f"main:{script}"))
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: calls.append(f"bottom:{script}"))
    )
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next
    reviewer.mw = SimpleNamespace(fade_in_webview=lambda: calls.append("fade"))

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=False)

    assert calls == [
        "main:_setQAInteractionEnabled(false);",
        "bottom:setReviewerTransitionActive(true);",
        'main:_clearQAForTransition("transition:1:456");',
        "prepare",
        "next",
        "fade",
    ]
    assert reviewer.state == "transition"
    assert reviewer._rwkv_undo_restored_card_active is False
    assert reviewer._refresh_needed is None
    assert dirty is False


def test_study_queue_refresh_is_ignored_when_rwkv_undo_restored_card_only_mod_changes(
    monkeypatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("a flag change should not advance the undo-restored card")

    monkeypatch.setattr(aqt.rwkv_scheduler, "reviewer_queue_order_enabled", fail)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(
        id=456, did=1, odid=0, queue=2, type=2, due=10, odue=0, ivl=1, left=0, mod=1
    )
    reviewer.card.load = lambda: setattr(reviewer.card, "mod", 2)
    reviewer._rwkv_undo_restored_card_state = (1, 0, 2, 2, 10, 0, 1, 0)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._rwkv_undo_restored_card_active = True
    reviewer.nextCard = fail
    reviewer._begin_deleted_card_transition = fail
    reviewer._prepare_rwkv_queue_order_then_next_card = fail
    reviewer.mw = SimpleNamespace(fade_in_webview=fail)

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=False)

    assert reviewer.card.mod == 2
    assert reviewer.card.id == 456
    assert reviewer.state == "question"
    assert reviewer._rwkv_undo_restored_card_active is True
    assert reviewer._refresh_needed is None
    assert dirty is False


def test_study_queue_refresh_advances_past_deleted_rwkv_undo_restored_card(
    monkeypatch,
) -> None:
    calls: list[str] = []

    class DeletedCard:
        id = 456

        def load(self) -> None:
            raise reviewer_module.NotFoundError("No such card", None, None, None)

    def prepare_then_next(*args: object, **kwargs: object) -> None:
        assert kwargs == {"fade_after": True, "show_next_card": True}
        calls.append("prepare")
        reviewer.nextCard()
        reviewer.mw.fade_in_webview()

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = DeletedCard()
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._qa_transition_active = False
    reviewer._qa_update_id = 0
    reviewer._review_card_generation = 1
    reviewer._rwkv_undo_restored_card_active = True
    reviewer._show_answer_timer = None
    reviewer._show_question_timer = None
    reviewer.web = SimpleNamespace(eval=lambda script: calls.append(f"main:{script}"))
    reviewer.bottom = SimpleNamespace(
        web=SimpleNamespace(eval=lambda script: calls.append(f"bottom:{script}"))
    )
    reviewer.nextCard = lambda: calls.append("next")
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next
    reviewer.mw = SimpleNamespace(fade_in_webview=lambda: calls.append("fade"))

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=False)

    assert calls == [
        "main:_setQAInteractionEnabled(false);",
        "bottom:setReviewerTransitionActive(true);",
        'main:_clearQAForTransition("transition:1:456");',
        "prepare",
        "next",
        "fade",
    ]
    assert reviewer.state == "transition"
    assert reviewer._refresh_needed is None
    assert dirty is False


def test_deleted_card_is_cleared_and_blocked_while_rwkv_queue_refreshes(
    monkeypatch,
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[Future[object]], None], bool]] = []
    main_scripts: list[str] = []
    bottom_scripts: list[str] = []
    calls: list[str] = []
    deferred_cache_restores: list[str] = []

    class DeletedCard:
        id = 456

        def load(self) -> None:
            raise reviewer_module.NotFoundError("No such card", None, None, None)

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            jobs.append((task, on_done, uses_collection))

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda reviewer, **kwargs: None,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "defer_reviewer_backend_cache_restore",
        lambda reviewer, *, reason: deferred_cache_restores.append(reason),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = DeletedCard()
    reviewer.state = "question"
    reviewer._v3 = object()
    reviewer._refresh_needed = None
    reviewer._qa_transition_active = False
    reviewer._qa_update_id = 4
    reviewer._review_card_generation = 7
    reviewer._rwkv_undo_restored_card_active = False
    reviewer._show_answer_timer = None
    reviewer._show_question_timer = None
    reviewer.web = SimpleNamespace(eval=main_scripts.append)
    reviewer.bottom = SimpleNamespace(web=SimpleNamespace(eval=bottom_scripts.append))

    def next_card() -> None:
        calls.append("next")
        reviewer._review_card_generation += 1
        reviewer.card = SimpleNamespace(id=789)
        reviewer.state = "question"

    reviewer.nextCard = next_card
    reviewer.mw = SimpleNamespace(
        state="review",
        moveToState=calls.append,
        taskman=Taskman(),
        fade_in_webview=lambda: calls.append("fade"),
        update_undo_actions=lambda: calls.append("undo"),
    )

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=True)

    assert dirty is False
    assert reviewer.state == "transition"
    assert reviewer._review_actions_are_blocked()
    assert main_scripts == [
        "_setQAInteractionEnabled(false);",
        '_clearQAForTransition("transition:5:456");',
    ]
    assert bottom_scripts == ["setReviewerTransitionActive(true);"]
    assert deferred_cache_restores == ["reviewer card deleted"]
    assert calls == []
    assert len(jobs) == 1

    reviewer._showAnswer()

    assert calls == []

    task, on_done, uses_collection = jobs.pop()
    assert uses_collection is True
    future: Future[object] = Future()
    future.set_result(task())
    on_done(future)

    assert calls == ["undo", "overview"]
    assert reviewer.card.id == 456


def test_deleted_card_shows_next_card_without_rescoring_pruned_rwkv_queue(
    monkeypatch,
) -> None:
    calls: list[str] = []

    class DeletedCard:
        id = 456

        def load(self) -> None:
            raise reviewer_module.NotFoundError("No such card", None, None, None)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("pruned RWKV scores should not be rebuilt")

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "consume_reviewer_pruned_queue_scores",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "defer_reviewer_backend_cache_restore",
        lambda reviewer, *, reason: None,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = DeletedCard()
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._qa_transition_active = False
    reviewer._qa_update_id = 4
    reviewer._review_card_generation = 7
    reviewer._rwkv_undo_restored_card_active = False
    reviewer._show_answer_timer = None
    reviewer._show_question_timer = None
    reviewer.web = SimpleNamespace(eval=lambda script: None)
    reviewer.bottom = SimpleNamespace(web=SimpleNamespace(eval=lambda script: None))
    reviewer._prepare_rwkv_queue_order_then_next_card = fail

    def next_card() -> None:
        calls.append("next")
        reviewer.card = SimpleNamespace(id=789)
        reviewer.state = "question"

    reviewer.nextCard = next_card
    reviewer.mw = SimpleNamespace(
        state="review",
        fade_in_webview=lambda: calls.append("fade"),
    )

    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=True)

    assert dirty is False
    assert calls == ["next", "fade"]
    assert reviewer.card.id == 789


def test_enter_on_rwkv_undo_restored_card_with_pending_refresh_shows_answer() -> None:
    calls: list[str] = []

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "pending queue refresh should not replace undo-restored card on Enter"
        )

    class Web:
        def evalWithCallback(
            self, script: str, callback: Callable[[str | None], None]
        ) -> None:
            calls.append(script)
            callback("")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.card = SimpleNamespace(id=456)
    reviewer.state = "question"
    reviewer._refresh_needed = RefreshNeeded.QUEUES
    reviewer._question_update_id = 7
    reviewer._question_rendered = True
    reviewer._rwkv_undo_restored_card_active = True
    reviewer._showAnswer = lambda: calls.append(f"answer:{reviewer.card.id}")
    reviewer.nextCard = fail
    reviewer._prepare_rwkv_queue_order_then_next_card = fail

    reviewer.onEnterKey()

    assert calls == ["getTypedAnswer();", "answer:456"]
    assert reviewer.card.id == 456
    assert reviewer._refresh_needed is RefreshNeeded.QUEUES


def test_rwkv_undo_stale_previous_front_cannot_trigger_show_answer() -> None:
    calls: list[str] = []

    class Web:
        def update(self) -> None:
            calls.append("update")

        def evalWithCallback(
            self, script: str, callback: Callable[[str | None], None]
        ) -> None:
            calls.append(script)
            callback("")

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.web = Web()
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "question"
    reviewer._v3 = object()
    reviewer._question_update_id = 2
    reviewer._question_rendered = False
    reviewer._showAnswer = lambda: calls.append(f"answer:{reviewer.card.id}")
    reviewer.mw = SimpleNamespace(web=SimpleNamespace(setFocus=lambda: None))
    reviewer._showAnswerButton = lambda: None
    reviewer._auto_advance_to_answer_if_enabled = lambda: None
    reviewer._run_after_question_shown_callbacks = lambda: None

    reviewer._linkHandler("qaPresented:question:1:123")
    reviewer._linkHandler("ans")

    assert calls == []

    reviewer._linkHandler("qaPresented:question:2:123")
    reviewer._linkHandler("ans")

    assert calls == ["update", "getTypedAnswer();", "answer:123"]


def test_next_card_restores_rwkv_undone_card_before_normal_queue() -> None:
    calls: list[str] = []
    states = scheduling_states_with_review_current()
    queued_cards = reviewer_module.QueuedCards(
        new_count=2,
        learning_count=3,
        review_count=17,
    )
    queued_card = queued_cards.cards.add()
    queued_card.card.id = 123
    queued_card.queue = reviewer_module.QueuedCards.REVIEW

    class RestoredCard:
        id = 123
        started = False

        def start_timer(self) -> None:
            self.started = True
            calls.append("start")

    restored_card = RestoredCard()

    class Scheduler:
        rebuilt = False

        def deck_due_tree(self, _deck_id: int) -> object:
            return SimpleNamespace(review_uncapped_including_children=17)

        def rebuild_queued_cards_preserving_current_card(self, card_id: int) -> object:
            assert card_id == restored_card.id
            self.rebuilt = True
            calls.append("rebuild")
            return SimpleNamespace(
                new_count=queued_cards.new_count,
                learning_count=queued_cards.learning_count,
                review_count=queued_cards.review_count,
            )

    class Progress:
        def __init__(self) -> None:
            self.delay: int | None = None
            self.callback: Callable[[], None] | None = None

        def single_shot(self, delay: int, callback: Callable[[], None]) -> None:
            self.delay = delay
            self.callback = callback

    progress = Progress()
    scheduler = Scheduler()
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=999)
    reviewer._v3 = None
    reviewer._scheduling_states_pending = False
    reviewer._desired_retention_override = None
    reviewer._reps = 1
    reviewer._previous_card_info = SimpleNamespace(
        set_card=lambda card: calls.append(f"previous:{card.id}")
    )
    reviewer._card_info = SimpleNamespace(
        set_card=lambda card: calls.append(f"current:{card.id}")
    )
    reviewer.mw = SimpleNamespace(
        col=SimpleNamespace(
            sched=scheduler,
            conf={"dueCounts": True},
            decks=SimpleNamespace(get_current_id=lambda: 1),
        ),
        progress=progress,
        moveToState=lambda state: calls.append(f"state:{state}"),
    )

    def get_next_card() -> None:
        assert scheduler.rebuilt is True
        calls.append("fetch")
        restored_card.start_timer()
        reviewer.card = restored_card
        reviewer._v3 = reviewer_module.V3CardInfo(
            queued_cards=queued_cards,
            states=states,
            context=reviewer_module.SchedulingContext(deck_name="Default"),
        )

    reviewer._get_next_v3_card = get_next_card

    def show_question() -> None:
        calls.append("question")
        reviewer.state = "question"
        reviewer._question_update_id = 1
        reviewer._question_rendered = True

    reviewer._showQuestion = show_question
    aqt.rwkv_scheduler.queue_reviewer_undo_card_ids(reviewer, [restored_card.id])
    reviewer.set_review_actions_blocked(True)

    reviewer.nextCard()

    assert reviewer.card is restored_card
    assert reviewer._rwkv_undo_restored_card_active is True
    assert reviewer._v3.states is states
    assert reviewer._v3.context.deck_name == "Default"
    assert reviewer._v3.counts() == (2, [2, 3, 17])
    assert "<span class=review-count><u>17</u></span>" in reviewer._remaining()
    assert restored_card.started is True
    assert reviewer._review_actions_are_blocked() is False
    assert reviewer._answer_actions_are_blocked() is True
    assert progress.delay == reviewer_module.UNDO_RESTORED_CARD_ANSWER_UNBLOCK_DELAY_MS
    assert progress.callback is not None
    assert calls == [
        "rebuild",
        "fetch",
        "start",
        "previous:999",
        "current:123",
        "question",
    ]

    reviewer.web = SimpleNamespace(
        evalWithCallback=lambda script, callback: callback("")
    )
    reviewer._showAnswer = lambda: calls.append("answer")
    reviewer._linkHandler("ans")

    assert calls[-1] == "answer"

    progress.callback()
    assert reviewer._answer_actions_are_blocked() is False

    reviewer._linkHandler("ans")

    assert calls[-1] == "answer"


def test_next_card_retries_after_deferred_rwkv_refresh_before_ending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    work = object()
    result = object()
    fetch_count = 0

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            uses_collection: bool = True,
        ) -> None:
            calls.append("collection" if uses_collection else "free")
            future: Future[object] = Future()
            future.set_result(task())
            on_done(future)

    def prepare(reviewer: object, **kwargs) -> object:
        assert reviewer is reviewer_instance
        calls.append("build")
        return work

    def score(
        arg: object, *, wait_for_backend: bool = False, wait_budget=None
    ) -> object:
        assert arg is work
        assert wait_for_backend is True
        calls.append("score")
        return result

    def install(reviewer: object, arg: object, **kwargs) -> bool:
        assert reviewer is reviewer_instance
        assert arg is result
        calls.append("install")
        return True

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        prepare,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "install_reviewer_queue_order_async_result",
        install,
    )

    reviewer_instance = Reviewer.__new__(Reviewer)
    reviewer_instance.card = SimpleNamespace(id=123)
    reviewer_instance.state = "transition"
    reviewer_instance._review_card_generation = 0
    reviewer_instance._rwkv_remaining_count_override = None
    reviewer_instance._reps = 1
    reviewer_instance._previous_card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer_instance._card_info = SimpleNamespace(set_card=lambda _card: None)
    reviewer_instance.mw = SimpleNamespace(
        taskman=Taskman(),
        update_undo_actions=lambda: calls.append("undo"),
        moveToState=lambda state: calls.append(f"state:{state}"),
    )
    reviewer_instance._get_rwkv_undo_restored_card = lambda: False
    reviewer_instance.set_review_actions_blocked = lambda _blocked: None
    reviewer_instance._set_review_answer_actions_blocked = lambda _blocked: None

    def get_next_card() -> None:
        nonlocal fetch_count
        fetch_count += 1
        calls.append(f"fetch:{fetch_count}")
        if fetch_count == 2:
            reviewer_instance.card = SimpleNamespace(id=456)

    def show_question() -> None:
        reviewer_instance.state = "question"
        calls.append("question:456")

    reviewer_instance._get_next_v3_card = get_next_card
    reviewer_instance._showQuestion = show_question
    reviewer_instance._defer_rwkv_queue_order_refresh(
        queued_at=123.0,
        answered_card_id=123,
    )

    reviewer_instance.nextCard()
    reviewer_instance._run_after_question_shown_callbacks()

    assert reviewer_instance.card.id == 456
    assert fetch_count == 2
    assert calls.count("build") == 1
    assert calls.count("install") == 1
    assert "question:456" in calls
    assert "state:overview" not in calls


def test_answer_rwkv_undo_restored_card_uses_rebuilt_queue(
    monkeypatch,
) -> None:
    states = scheduling_states_with_review_current()
    calls: list[str] = []

    class Scheduler:
        def build_answer(
            self,
            *,
            card: object,
            states: SchedulingStates,
            rating: int,
            desired_retention_override: float | None = None,
        ) -> object:
            calls.append("build")
            return SimpleNamespace(new_state=states.good)

        def state_is_leech(self, new_state: object) -> bool:
            return False

    class Operation:
        callback: Callable[[object], None] | None = None

        def __init__(self, after_answer: Callable[[], None]) -> None:
            self._after_answer = after_answer

        def failure(self, callback: Callable[[Exception], None]) -> Operation:
            return self

        def success(self, callback: Callable[[object], None]) -> Operation:
            self.callback = callback
            return self

        def run_in_background(self, *, initiator: object) -> None:
            calls.append("run")
            assert self.callback is not None
            self._after_answer()
            self.callback(SimpleNamespace())

    def fake_answer_card(
        *,
        parent: object,
        answer: object,
        after_answer: Callable[[], None],
    ) -> Operation:
        calls.append("answer")
        return Operation(after_answer)

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123, custom_data="", queue=0)
    reviewer.mw = SimpleNamespace(
        state="review", col=SimpleNamespace(sched=Scheduler())
    )
    reviewer.state = "answer"
    reviewer._answer_rendered = True
    reviewer._desired_retention_override = None
    reviewer._scheduling_states_pending = False
    reviewer._rwkv_undo_restored_card_active = True
    reviewer._v3 = SimpleNamespace(
        states=states,
        rating_from_ease=lambda ease: ease,
    )
    reviewer._after_answering = lambda ease: calls.append(f"after:{ease}")

    monkeypatch.setattr("aqt.reviewer.answer_card", fake_answer_card)
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "invalidate_reviewer_queue_for_card_answer",
        lambda *args, **kwargs: pytest.fail(
            "a restored card on the real queue must not invalidate it before answer"
        ),
    )

    reviewer._answerCard(3)

    assert calls == [
        "build",
        "answer",
        "run",
        "after:3",
    ]
    assert reviewer._rwkv_undo_restored_card_active is False


def test_rwkv_queue_refresh_does_not_replace_card_after_generation_changes() -> None:
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=123)
    reviewer.state = "question"
    reviewer._review_card_generation = 1

    assert reviewer._rwkv_queue_refresh_target_is_current(123, "question", 1)

    reviewer._review_card_generation = 2

    assert not reviewer._rwkv_queue_refresh_target_is_current(123, "question", 1)


def test_refresh_queues_without_rwkv_queue_order_prepares_before_next_card(
    monkeypatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: False,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "prepare_reviewer_queue_order",
        lambda reviewer: calls.append("prepare"),
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = None
    reviewer._refresh_needed = RefreshNeeded.QUEUES
    reviewer.mw = SimpleNamespace(fade_in_webview=lambda: calls.append("fade"))
    reviewer.nextCard = lambda: calls.append("next")

    reviewer.refresh_if_needed()

    assert calls == ["prepare", "next", "fade"]
    assert reviewer._refresh_needed is None


def test_answer_card_updates_rwkv_state_used_by_other_card(
    monkeypatch,
) -> None:
    class Scheduler:
        def build_answer(
            self,
            *,
            card: object,
            states: SchedulingStates,
            rating: int,
            desired_retention_override: float | None = None,
        ) -> object:
            return SimpleNamespace(new_state=states.good)

        def state_is_leech(self, new_state: object) -> bool:
            return False

    class Decks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {"id": deck_id * 10, "rwkvReviewEnabled": True}

    class Operation:
        def __init__(self, after_answer: Callable[[], None]) -> None:
            self._after_answer = after_answer
            self._callback: Callable[[object], None] | None = None

        def failure(self, callback: Callable[[Exception], None]) -> Operation:
            return self

        def success(self, callback: Callable[[object], None]) -> Operation:
            self._callback = callback
            return self

        def run_in_background(self, *, initiator: object) -> None:
            assert self._callback is not None
            self._after_answer()
            self._callback(SimpleNamespace())

    class RwkvRuntime:
        def review(
            self,
            *,
            review_input: aqt.rwkv_scheduler.RwkvReviewInput,
            card_state: object | None,
            note_state: object | None,
            deck_state: object | None,
            preset_state: object | None,
            global_state: object | None,
        ) -> aqt.rwkv_scheduler.RwkvReviewTransition:
            review_count = global_state if isinstance(global_state, int) else 0
            if review_input.is_query:
                return aqt.rwkv_scheduler.RwkvReviewTransition(
                    prediction=aqt.rwkv_scheduler.RwkvReviewPrediction(
                        retrievability=0.40 + 0.20 * review_count,
                        interval_overrides=aqt.rwkv_scheduler.RwkvIntervalOverride(
                            again=2 + review_count,
                            hard=3 + review_count,
                            good=5 + review_count,
                            easy=8 + review_count,
                        ),
                    )
                )

            return aqt.rwkv_scheduler.RwkvReviewTransition(
                card_state=("card", review_input.identity.card_id),
                note_state=("note", review_input.identity.note_id),
                deck_state=("deck", review_input.identity.deck_id),
                preset_state=("preset", review_input.identity.preset_id),
                global_state=review_count + 1,
            )

    def fake_answer_card(
        *,
        parent: object,
        answer: object,
        after_answer: Callable[[], None],
    ) -> Operation:
        return Operation(after_answer)

    previous_backend = aqt.rwkv_scheduler.set_reviewer_backend(
        aqt.rwkv_scheduler.RwkvStatefulReviewerBackend(RwkvRuntime())
    )
    states = SchedulingStates()
    states.current.normal.review.elapsed_days = 7
    states.good.normal.review.scheduled_days = 3

    card_a = SimpleNamespace(
        id=1,
        nid=10,
        did=100,
        queue=2,
        custom_data="",
        time_taken=lambda capped=True: 1234,
    )
    card_b = SimpleNamespace(id=2, nid=20, did=100)
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = card_a
    reviewer.mw = SimpleNamespace(
        state="review",
        col=SimpleNamespace(sched=Scheduler(), decks=Decks()),
    )
    reviewer.state = "answer"
    reviewer._answer_rendered = True
    reviewer._desired_retention_override = None
    reviewer._scheduling_states_pending = False
    reviewer._answeredIds = []
    reviewer.check_timebox = lambda: True
    reviewer._v3 = SimpleNamespace(
        states=states,
        rating_from_ease=lambda ease: ease,
    )

    monkeypatch.setattr("aqt.reviewer.answer_card", fake_answer_card)

    try:
        before = aqt.rwkv_scheduler.update_reviewer_scheduling_states(
            states,
            reviewer,
            card_b,
        )
        reviewer._answerCard(3)
        after = aqt.rwkv_scheduler.update_reviewer_scheduling_states(
            states,
            reviewer,
            card_b,
        )
    finally:
        aqt.rwkv_scheduler.set_reviewer_backend(previous_backend)

    assert before is not states
    assert after is not states
    assert before.good.normal.review.scheduled_days == 5
    assert after.good.normal.review.scheduled_days == 6
    assert states.good.normal.review.scheduled_days == 3
    assert aqt.rwkv_scheduler.current_reviewer_retrievability(
        reviewer, card_b
    ) == pytest.approx(0.60)
    assert reviewer._answeredIds == [1]


def test_redo_of_the_undo_restored_card_shows_the_next_card(monkeypatch) -> None:
    calls: list[str] = []

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the redone card must not stay on screen")

    def prepare_then_next(*args: object, **kwargs: object) -> None:
        assert kwargs == {"fade_after": True, "show_next_card": True}
        calls.append("prepare")

    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "reviewer_queue_order_enabled",
        lambda reviewer: True,
    )
    monkeypatch.setattr(
        aqt.rwkv_scheduler,
        "_invalidate_reviewer_transient_scores_after_redo",
        lambda reviewer, card_ids: None,
    )

    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=456, load=lambda: None)
    reviewer.state = "question"
    reviewer._refresh_needed = None
    reviewer._rwkv_undo_restored_card_active = True
    reviewer.nextCard = fail
    reviewer._prepare_rwkv_queue_order_then_next_card = prepare_then_next
    reviewer.mw = SimpleNamespace(fade_in_webview=fail)

    aqt.rwkv_scheduler.apply_reviewer_redo_card_ids(reviewer, [456])
    changes = OpChanges()
    changes.study_queues = True
    dirty = reviewer.op_executed(changes, handler=None, focused=True)

    assert calls == ["prepare"]
    assert reviewer._refresh_needed is None
    assert dirty is False
