# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import weakref
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

import aqt
from anki._backend import RustBackend, Translations
from anki.collection import OpChanges, Progress
from anki.decks import UpdateDeckConfigs
from anki.errors import Interrupted
from aqt import deckoptions_save, mediasrv, operations, rwkv_scheduler
from aqt.deckoptions import DeckOptionsDialog
from aqt.profiles import ProfileManager
from aqt.progress import ProgressBarUpdate, ProgressUpdate


@pytest.fixture
def desktop(monkeypatch):
    window = Mock(spec=DeckOptionsDialog)
    window.web = Mock()
    update = Mock(return_value=OpChanges(deck_config=True))
    mw = SimpleNamespace(
        col=SimpleNamespace(
            decks=SimpleNamespace(update_deck_configs=update),
            _session_id=object(),
        ),
        app=SimpleNamespace(activeModalWidget=lambda: window),
        pm=SimpleNamespace(profile={"rwkvModel": "legacy"}, save=Mock()),
        taskman=Mock(),
        _increase_background_ops=Mock(),
        _decrease_background_ops=Mock(),
    )
    monkeypatch.setattr(aqt, "mw", mw)
    monkeypatch.setattr(operations, "on_op_finished", Mock())
    monkeypatch.setattr(operations, "show_exception", Mock())
    monkeypatch.setattr(deckoptions_save, "show_warning", Mock())
    return mw


def queue_save(action="RescheduleRwkvCards"):
    request = UpdateDeckConfigs(target_deck_id=27)
    request.configs.add(id=1)
    request.rwkv_profile_settings.model = "legacy"
    request.rwkv_profile_settings.state_precision = "f32"
    with mediasrv.app.test_request_context(
        method="POST", data=request.SerializeToString()
    ):
        submit = mediasrv._extract_collection_post_request(
            "updateDeckConfigsAnd" + action
        )
        assert submit().status_code == 202


def complete_save(desktop):
    desktop.taskman.run_on_main.call_args.args[0]()
    op = desktop.taskman.with_backend_progress.call_args
    future = Future()
    try:
        future.set_result(op.args[0]())
    except Exception as exc:
        future.set_exception(exc)
    op.kwargs["on_done"](future)


@pytest.mark.parametrize(
    "error", [ValueError("rejected"), Interrupted("cancelled", None, None, None)]
)
def test_rejected_save_keeps_draft_and_skips_rescheduling(desktop, monkeypatch, error):
    reschedule = Mock()
    monkeypatch.setattr(
        rwkv_scheduler, "reschedule_rwkv_review_cards_with_progress", reschedule
    )
    desktop.col.decks.update_deck_configs.side_effect = error

    queue_save()
    complete_save(desktop)

    operations.show_exception.assert_called_once_with(parent=desktop, exception=error)
    desktop.pm.save.assert_not_called()
    desktop.app.activeModalWidget().web.eval.assert_not_called()
    reschedule.assert_not_called()


@pytest.mark.parametrize(
    "action,method,kwargs",
    [
        (
            "BuildRwkvStateCache",
            "build_rwkv_state_cache_with_progress",
            {"force_rebuild": True, "record_retrievability_cache": False},
        ),
        (
            "PrepareRwkvCalibration",
            "prepare_rwkv_calibration_data_with_progress",
            {},
        ),
        (
            "RescheduleRwkvCards",
            "reschedule_rwkv_review_cards_with_progress",
            {"deck_id": 27},
        ),
    ],
)
def test_action_waits_for_collection_and_profile(
    desktop, monkeypatch, action, method, kwargs
):
    events = Mock()
    events.attach_mock(desktop.col.decks.update_deck_configs, "collection")
    events.attach_mock(desktop.pm.save, "profile")
    monkeypatch.setattr(rwkv_scheduler, method, events.follow_up)

    queue_save(action)
    assert not events.mock_calls
    complete_save(desktop)

    request = desktop.col.decks.update_deck_configs.call_args.args[0]
    assert request.target_deck_id == 27
    assert events.mock_calls == [
        call.collection(request),
        call.profile(),
        call.follow_up(desktop, **kwargs),
    ]
    desktop.app.activeModalWidget().web.eval.assert_called_once_with(
        "anki.deckOptionsSaved();"
    )


def test_failed_profile_commit_restores_choices_and_reports_partial_save(
    desktop, monkeypatch
):
    backend = RustBackend(langs=["en"])
    monkeypatch.setattr(deckoptions_save, "tr", Translations(weakref.ref(backend)))
    reschedule = Mock()
    monkeypatch.setattr(
        rwkv_scheduler, "reschedule_rwkv_review_cards_with_progress", reschedule
    )
    desktop.pm.save.side_effect = OSError("disk full")

    queue_save()
    complete_save(desktop)

    assert desktop.pm.profile == {"rwkvModel": "legacy"}
    reschedule.assert_not_called()
    operations.on_op_finished.assert_called_once()
    warning = deckoptions_save.show_warning.call_args.args[0]
    assert "Deck settings were saved" in warning and "disk full" in warning
    desktop.app.activeModalWidget().web.eval.assert_called_once_with(
        "anki.deckOptionsSaved(true);"
    )


def test_failed_profile_write_discards_uncommitted_changes():
    manager = ProfileManager.__new__(ProfileManager)
    manager.profile = {}
    manager.meta = {}
    manager.name = "test"
    manager.db = Mock()
    manager.db.execute.side_effect = [None, OSError("disk full")]

    with pytest.raises(OSError, match="disk full"):
        manager.save()

    manager.db.rollback.assert_called_once()
    manager.db.commit.assert_not_called()


def test_save_submitted_before_reopen_cannot_start_on_new_collection(desktop):
    queue_save()
    desktop.col._session_id = object()
    desktop.taskman.run_on_main.call_args.args[0]()
    desktop.taskman.with_backend_progress.assert_not_called()


def test_standalone_web_action_cannot_bypass_a_failed_save(desktop):
    for action in (
        "forceBuildRwkvStateCache",
        "recomputeRwkvCalibrationData",
        "rescheduleRwkvReviewCards",
    ):
        assert isinstance(
            mediasrv._extract_collection_post_request(action), mediasrv.NotFound
        )


def test_queued_reschedule_cannot_run_after_profile_switch(desktop, monkeypatch):
    reschedule = Mock()
    monkeypatch.setattr(rwkv_scheduler, "reschedule_rwkv_review_cards", reschedule)
    desktop.inMainThread = lambda: True

    queue_save()
    complete_save(desktop)
    task, done = desktop.taskman.with_progress.call_args.args
    desktop.col = object()
    future = Future()
    future.set_result(task())
    done(future)

    reschedule.assert_not_called()
    assert desktop._increase_background_ops.call_count == 2
    assert desktop._decrease_background_ops.call_count == 2


def test_optimize_all_reports_active_preset_and_forwards_cancellation():
    progress = Progress()
    progress.compute_all_params.total = 1
    progress.compute_all_params.presets.add(
        name="French", reviews=50, current=2, total=5
    )
    update = ProgressUpdate(user_wants_abort=True)
    deckoptions_save.deck_options_progress()(progress, update)
    assert update.bars == [
        ProgressBarUpdate(label="French (50 reviews)", value=2, max=5)
    ]
    assert update.abort
