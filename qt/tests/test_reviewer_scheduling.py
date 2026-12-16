# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

import aqt
from anki import generic_pb2
from anki.collection import Collection
from anki.errors import NotFoundError
from anki.scheduler.v3 import (
    CardAnswer,
    SchedulingStates,
    SchedulingStatesWithContext,
    SetSchedulingStatesRequest,
)
from aqt import mediasrv, operations, reviewer, rwkv_scheduler
from aqt.reviewer import Reviewer


@pytest.fixture
def review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Reviewer]:
    col = Collection(str(tmp_path / "review.anki2"))
    try:
        mw = SimpleNamespace(
            col=col,
            state="review",
            web=Mock(),
            bottomWeb=Mock(),
            taskman=Mock(),
            moveToState=Mock(),
            _increase_background_ops=Mock(),
            _decrease_background_ops=Mock(),
            update_undo_actions=Mock(),
        )
        monkeypatch.setattr(aqt, "mw", mw)
        monkeypatch.setattr(reviewer, "BottomBar", Mock())
        monkeypatch.setattr(reviewer, "ReviewerCardInfo", Mock())
        monkeypatch.setattr(reviewer, "PreviousReviewerCardInfo", Mock())
        monkeypatch.setattr(reviewer.gui_hooks, "av_player_did_end_playing", Mock())
        mw.reviewer = ui = Reviewer(mw)
        ui._reps = 0

        def display_question() -> None:
            ui.state = "question"
            ui._run_state_mutation_hook()
            ui._finish_qa_transition()

        ui._showQuestion = display_question
        yield ui
    finally:
        col.close()


def test_addon_answer_buttons_can_read_legacy_states_mutated(review: Reviewer) -> None:
    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    assert review._states_mutated is True

    review._state_mutation_js = "customData.good.source = 'test'"
    review.nextCard()
    review.state = "answer"
    review._answer_update_id = 1
    ready: list[bool] = []
    review._showEaseButtons = lambda: ready.append(review._states_mutated)
    review._linkHandler(f"qaPresented:answer:1:{review.card.id}")
    assert ready == [False]

    review.set_scheduling_states(
        SetSchedulingStatesRequest(
            key=review._state_mutation.key, states=review.get_scheduling_states()
        )
    )
    assert ready == [False, True]


def test_legacy_scheduling_reads_follow_the_display_but_cannot_write_without_a_key(
    review: Reviewer,
) -> None:
    app = Flask(__name__)

    def read() -> SchedulingStatesWithContext:
        with app.test_request_context(method="POST", data=b""):
            return SchedulingStatesWithContext.FromString(
                mediasrv.get_scheduling_states_with_context()
            )

    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    review.nextCard()
    initial = read()
    assert initial.states == review.get_scheduling_states()
    assert initial.context == review.get_scheduling_context()

    review._state_mutation_js = "customData.good.source = 'addon'"
    review._run_state_mutation_hook()
    key = review._state_mutation_key
    assert key and key in review.web.evalWithCallback.call_args.args[0]
    request = SetSchedulingStatesRequest(states=read().states)
    request.states.good.custom_data = '{"source":"addon"}'
    review.set_scheduling_states(request)
    assert not review._states_mutated
    assert review.get_scheduling_states() == initial.states

    request.key = key
    review.set_scheduling_states(request)
    assert review._states_mutated
    assert not review._state_mutation_key
    assert not review.scheduling_states_for_mutation(key)
    assert read().states.good.custom_data == '{"source":"addon"}'
    review.cleanup()
    assert not read().HasField("states")


def test_delayed_transform_cannot_read_or_change_a_sibling(review: Reviewer) -> None:
    col = review.mw.col
    # Stock names are localized. The reversed model has two fields and two cards.
    reversed_model = next(
        model
        for model in col.models.all()
        if len(model["flds"]) == 2 and len(model["tmpls"]) == 2
    )
    note = col.new_note(reversed_model)
    note.fields[:] = ["one", "two"]
    col.add_note(note, 1)
    review._state_mutation_js = "customData.good.source = 'first'"
    review.nextCard()
    first = review.card.id
    key = review._state_mutation_key
    on_eval = review.web.evalWithCallback.call_args.args[1]
    app = Flask(__name__)

    def read(key: str) -> SchedulingStatesWithContext:
        body = generic_pb2.String(val=key).SerializeToString()
        with app.test_request_context(method="POST", data=body):
            return SchedulingStatesWithContext.FromString(
                mediasrv.get_scheduling_states_with_context()
            )

    def queue_write(key: str, data: SchedulingStatesWithContext) -> Callable[[], None]:
        body = SetSchedulingStatesRequest(
            key=key, states=data.states
        ).SerializeToString()
        with app.test_request_context(method="POST", data=body):
            mediasrv.set_scheduling_states()
        return review.mw.taskman.run_on_main.call_args.args[0]

    pending = read(key)
    pending.states.good.custom_data = '{"source":"first"}'
    delayed_write = queue_write(key, pending)
    col.sched.bury_cards([first])
    review.nextCard()
    second = review.card.id
    assert first != second
    assert pending.states.current == review.get_scheduling_states().current
    assert not read(key).HasField("states")

    review.state = "answer"
    review._answer_rendered = True
    review._showEaseButtons = Mock()
    delayed_write()
    on_eval(None)
    review._linkHandler(f"statesMutationFailed:{key}")
    review._answerCard(3)
    review._showEaseButtons.assert_not_called()
    review.mw.taskman.with_progress.assert_not_called()
    assert not review.get_scheduling_states().good.custom_data

    current_key = review._state_mutation_key
    assert current_key != key
    current = read(current_key)
    current.states.current.Clear()
    current.states.good.custom_data = '{"source":"second"}'
    write = queue_write(current_key, current)
    write()
    write()
    review._showEaseButtons.assert_called_once()
    assert review.get_scheduling_states().current == pending.states.current
    col.sched.answer_card(
        col.sched.build_answer(
            card=review.card,
            states=review.get_scheduling_states(),
            rating=CardAnswer.GOOD,
        )
    )
    col.close()
    col.reopen()
    assert col.get_card(second).custom_data == '{"source":"second"}'


@pytest.mark.parametrize("failure", ["syntax", "promise"])
def test_failed_transform_only_unblocks_its_own_display(
    review: Reviewer, failure: str
) -> None:
    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    review._state_mutation_js = "throw Error()"
    review.nextCard()
    old_key = review._state_mutation.key
    review._run_state_mutation_hook()
    review.state = "answer"
    review._answer_rendered = True
    review._showEaseButtons = Mock()
    review._linkHandler(f"statesMutationFailed:{old_key}")
    review._showEaseButtons.assert_not_called()
    if failure == "syntax":
        review.web.evalWithCallback.call_args.args[1](None)
    else:
        review._linkHandler(f"statesMutationFailed:{review._state_mutation.key}")
    review._showEaseButtons.assert_called_once()


def test_scheduling_hook_can_only_change_answer_choices(
    review: Reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    review.nextCard()
    current = review.get_scheduling_states().current.SerializeToString()

    def customize(states: SchedulingStates, *args: object) -> SchedulingStates:
        states.current.Clear()
        states.good.custom_data = '{"choice":"good"}'
        return states

    monkeypatch.setattr(
        reviewer.gui_hooks, "reviewer_will_update_scheduling_states", customize
    )
    review._answerButtonList = lambda: ()
    review._answerButtons()
    assert review.get_scheduling_states().current.SerializeToString() == current
    assert review.get_scheduling_states().good.custom_data == '{"choice":"good"}'
    snapshot = SchedulingStatesWithContext.FromString(
        review.scheduling_states_for_mutation("")
    )
    assert snapshot.states == review.get_scheduling_states()


def test_late_answer_callback_preserves_newer_transition(
    review: Reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    review.nextCard()
    card_id = review.card.id
    published = Mock()
    monkeypatch.setattr(operations, "on_op_finished", published)
    review.state = "answer"
    review._answer_rendered = True
    review._answerCard(3)
    task, done = review.mw.taskman.with_progress.call_args.args
    future = Future()
    future.set_result(task())

    # The learning queue brings back the same card before the UI callback.
    review.nextCard()
    assert review.card.id == card_id
    review.state = "transition"
    review._begin_qa_transition()
    review._after_answering = Mock()
    done(future)
    published.assert_called_once_with(review.mw, future.result(), review)
    assert review._answer_actions_are_blocked()
    review._after_answering.assert_not_called()


@pytest.mark.parametrize("stage", ["rejected", "record", "score", "normal"])
def test_only_committed_answers_advance_and_publish_changes(
    review: Reviewer, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    col = review.mw.col
    note = col.new_note(col.models.current())
    note.fields[0] = "question"
    col.add_note(note, 1)
    review.nextCard()
    review.state = "answer"
    review._answer_rendered = True
    review.check_timebox = lambda: False
    published, error = Mock(), Mock()
    monkeypatch.setattr(operations, "on_op_finished", published)
    monkeypatch.setattr(operations, "show_exception", error)
    if stage in ("record", "score"):
        target = (
            "record_reviewer_answer"
            if stage == "record"
            else "refresh_answered_card_queue_score"
        )
        monkeypatch.setattr(
            rwkv_scheduler, target, Mock(side_effect=RuntimeError(stage))
        )
    recovery = Mock()
    monkeypatch.setattr(rwkv_scheduler, "request_rwkv_state_cache_recovery", recovery)

    review._answerCard(3)
    assert review._answer_actions_are_blocked()
    task, done = review.mw.taskman.with_progress.call_args.args
    if stage == "rejected":
        col.remove_notes([note.id])
    future = Future()
    try:
        future.set_result(task())
    except Exception as exc:
        future.set_exception(exc)
    if stage in ("record", "score"):
        assert rwkv_scheduler.reviewer_queue_order_refresh_required(review)
    done(future)

    assert not review._answer_actions_are_blocked()
    if stage == "rejected":
        review.mw.moveToState.assert_called_once_with("overview")
        assert isinstance(error.call_args.kwargs["exception"], NotFoundError)
        published.assert_not_called()
        assert not review._answeredIds
    else:
        assert review.state == "question"
        error.assert_not_called()
        published.assert_called_once_with(review.mw, future.result(), review)
        assert len(review._answeredIds) == 1
    assert recovery.call_count == int(stage in ("record", "score"))
    expected = int(stage != "rejected")
    assert col.sched.reps == expected
    col.close()
    col.reopen()
    assert col.db.scalar("select count(*) from revlog") == expected
