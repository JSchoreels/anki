# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import aqt
from anki.collection import Collection, OpChanges
from aqt import main, operations, profiles, rwkv_scheduler, sync


@pytest.fixture
def col(tmp_path):
    collection = Collection(str(tmp_path / "synthetic.anki2"))
    try:
        yield collection
    finally:
        collection.close()


@pytest.mark.parametrize("mutating", [False, True])
@pytest.mark.parametrize("already_ran", [False, True])
def test_operation_and_callbacks_are_bound_to_one_open(
    col, monkeypatch, mutating, already_ran
):
    jobs = []
    owner = Mock(col=col)
    owner.taskman.with_progress.side_effect = lambda op, done, **kwargs: jobs.append(
        (op, done)
    )
    monkeypatch.setattr(aqt, "mw", owner)
    success = Mock()
    failure = Mock()
    work = Mock(return_value=OpChanges())
    if mutating:
        op = operations.CollectionOp(owner, work).success(success)
    else:
        op = operations.QueryOp(parent=owner, op=work, success=success).with_progress()
    op.failure(failure).run_in_background()
    run, done = jobs.pop()
    future = Future()
    if already_ran:
        future.set_result(run())
    col.close()
    col.reopen()
    if not already_ran:
        future.set_result(run())
    done(future)

    assert work.call_count == int(already_ran)
    owner._decrease_background_ops.assert_called_once()
    owner.update_undo_actions.assert_not_called()
    success.assert_not_called()
    failure.assert_not_called()


def test_rejected_submission_does_not_leave_shutdown_waiting(col, monkeypatch):
    owner = Mock(col=col)
    owner.taskman.with_progress.side_effect = RuntimeError("shutting down")
    monkeypatch.setattr(aqt, "mw", owner)
    with pytest.raises(RuntimeError, match="shutting down"):
        operations.CollectionOp(owner, Mock()).run_in_background()
    owner._increase_background_ops.assert_called_once()
    owner._decrease_background_ops.assert_called_once()


def test_detaching_for_export_does_not_discard_its_reopen_callback(col, monkeypatch):
    owner = Mock(col=col)
    monkeypatch.setattr(aqt, "mw", owner)
    delivered = Mock()
    operations.QueryOp(
        parent=owner,
        op=lambda target: target.close_for_full_sync(),
        success=delivered,
    ).run_in_background()
    run, done = owner.taskman.run_in_background.call_args.args
    future = Future()
    future.set_result(run())
    done(future)
    delivered.assert_called_once_with(None)
    col.reopen(after_full_sync=True)


def test_calibration_queries_keep_redo_and_undo(col):
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    for text in ("first", "second"):
        note = col.new_note(col.models.current())
        note.fields[0] = text
        col.add_note(note, 1)
    col.undo()
    before = col.undo_status()
    assert before.undo and before.redo
    assert (
        rwkv_scheduler._active_fsrs_validation_fold_indices(reviewer, last_review_id=1)
        == {}
    )
    assert rwkv_scheduler._historical_rwkv_review_count_through(reviewer, 1) == 0
    assert col.undo_status() == before


def test_failed_download_backup_keeps_collection_open_and_finishes_once(
    col, tmp_path, monkeypatch
):
    destination = tmp_path / "not_a_folder"
    destination.write_text("test")
    owner = Mock(col=col)
    owner.pm.backupFolder.return_value = str(destination)
    owner.create_backup_now.side_effect = lambda: main.AnkiQt.create_backup_now(owner)
    monkeypatch.setattr(sync, "QTimer", Mock())
    monkeypatch.setattr(sync, "qconnect", Mock())
    monkeypatch.setattr(sync, "tr", Mock())
    monkeypatch.setattr(sync, "gui_hooks", Mock())
    monkeypatch.setattr(sync, "handle_sync_error", Mock())
    monkeypatch.setattr(col, "full_upload_or_download", Mock())
    finished = Mock()

    sync.full_download(owner, None, finished)
    transfer, complete = owner.taskman.with_progress.call_args.args
    with pytest.raises(Exception, match="not_a_folder") as error:
        transfer()
    future = Future()
    future.set_exception(error.value)
    complete(future)

    col.full_upload_or_download.assert_not_called()
    owner.reopen.assert_not_called()
    assert col.note_count() == 0
    sync.gui_hooks.collection_will_temporarily_close.assert_called_once_with(col)
    sync.gui_hooks.collection_did_temporarily_close.assert_called_once_with(col)
    sync.handle_sync_error.assert_called_once_with(owner, error.value)
    finished.assert_called_once_with(False)


def test_failed_async_backup_is_reported_before_teardown(col, tmp_path, monkeypatch):
    destination = tmp_path / "not_a_folder"
    destination.write_text("test")
    assert col.create_backup(
        backup_folder=str(destination), force=True, wait_for_completion=False
    )
    col.close()
    owner = Mock(backend=col._backend, _exit_cleanup_started=False)
    owner._finish_exit = lambda: main.AnkiQt._finish_exit(owner)
    monkeypatch.setattr(
        main, "tr", Mock(profiles_backup_creation_failed=lambda reason: reason)
    )
    warnings = []

    def warn(message):
        owner.errorHandler.unload.assert_not_called()
        warnings.append(message)

    monkeypatch.setattr(main, "showWarning", warn)
    main.AnkiQt.cleanupAndExit(owner)
    assert not warnings
    owner.errorHandler.unload.assert_not_called()
    wait, done = owner.taskman.run_in_background.call_args.args
    future = Future()
    with pytest.raises(Exception, match="not_a_folder") as error:
        wait()
    future.set_exception(error.value)
    done(future)
    assert len(warnings) == 1
    assert "not_a_folder" in warnings[0]
    owner.mediaServer.shutdown.assert_called_once()
    owner.pm.close.assert_called_once()
    owner.progress.single_shot.assert_called_once()


def test_downgrade_reports_unverified_profiles_and_continues(tmp_path, monkeypatch):
    for name in ("failed", "ok"):
        folder = tmp_path / name
        folder.mkdir()
        Collection(str(folder / "collection.anki2")).close()
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "collection.anki2").write_text("invalid database")
    real_close = Collection.close

    def close(self, downgrade=False):
        real_close(
            self,
            downgrade=downgrade
            and self.path != str(tmp_path / "failed" / "collection.anki2"),
        )

    monkeypatch.setattr(Collection, "close", close)
    manager = SimpleNamespace(base=str(tmp_path))
    assert profiles.ProfileManager.downgrade(manager, ["broken", "failed", "ok"]) == [
        "broken",
        "failed",
    ]
