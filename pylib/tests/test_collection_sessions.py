# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from concurrent.futures import ThreadPoolExecutor

import pytest

from anki._backend import RustBackend
from anki.collection import Collection
from anki.errors import BackendError, DBError


@pytest.fixture
def col(tmp_path):
    collection = Collection(str(tmp_path / "test.anki2"))
    try:
        yield collection
    finally:
        collection.close()


@pytest.mark.parametrize("same_path", [False, True])
def test_closed_handles_cannot_reach_the_next_collection(tmp_path, same_path):
    backend = RustBackend()
    first = Collection(str(tmp_path / "a.anki2"), backend=backend)
    db = first.db
    first.close()
    second = Collection(
        first.path if same_path else str(tmp_path / "b.anki2"), backend=backend
    )
    try:
        with pytest.raises(BackendError):
            first.set_config("test_marker", True)
        with pytest.raises(BackendError):
            db.scalar("select 1")
        with pytest.raises(BackendError):
            first._backend.close_collection(downgrade_to_schema11=False)
        assert second.get_config("test_marker") is None
        assert second.note_count() == 0
    finally:
        second.close()


def test_only_transaction_owner_can_access_collection(col):
    with ThreadPoolExecutor(max_workers=1) as pool:

        def operation():
            col.set_config("owner", 1)
            for request in (
                lambda: col.set_config("worker", 1),
                lambda: col.db.scalar("select 1"),
                col.close,
            ):
                with pytest.raises(DBError, match="Another thread"):
                    pool.submit(request).result(timeout=5)
            assert col.get_config("worker") is None

        col.db.transact(operation)
        pool.submit(col.set_config, "worker", 2).result(timeout=5)
    col.close()
    col.reopen()
    assert col.get_config("owner") == 1
    assert col.get_config("worker") == 2


def test_nested_begin_and_close_leave_outer_transaction_intact(col):
    def operation():
        col.set_config("before", True)
        with pytest.raises(DBError, match="Nested"):
            col.db.transact(lambda: pytest.fail("nested callback ran"))
        with pytest.raises(DBError, match="active collection transaction"):
            col.close(downgrade=True)
        col.set_config("after", True)
        raise ValueError("abort outer")

    with pytest.raises(ValueError, match="abort outer"):
        col.db.transact(operation)

    assert col.get_config("before") is None
    assert col.get_config("after") is None


def test_rejected_export_keeps_the_transaction_owner_connected(col, tmp_path):
    output = tmp_path / "rejected.colpkg"

    def operation():
        with pytest.raises(DBError, match="active collection transaction"):
            col.export_collection_package(
                str(output), include_media=False, legacy=False
            )
        assert col.db.scalar("select 1") == 1

    col.db.transact(operation)
    assert not output.exists()


def test_rollback_restores_existing_undo_and_redo(col):
    def add_note(text):
        note = col.new_note(col.models.current())
        note.fields[0] = text
        col.add_note(note, 1)

    add_note("first")
    add_note("second")
    col.undo()
    before = col.undo_status()
    assert before.undo and before.redo

    def operation():
        add_note("rolled back")
        raise ValueError("abort")

    with pytest.raises(ValueError, match="abort"):
        col.db.transact(operation)
    assert col.note_count() == 1
    assert col.undo_status() == before
    col.redo()
    assert col.note_count() == 2
    col.undo()
    col.undo()
    assert col.note_count() == 0


def test_close_error_after_handle_consumed_disconnects_proxy(col, monkeypatch):
    close = col._backend.close_collection

    def fail_after_close(*, downgrade_to_schema11):
        close(downgrade_to_schema11=False)
        raise RuntimeError("downgrade failed")

    monkeypatch.setattr(col._backend, "close_collection", fail_after_close)
    with pytest.raises(RuntimeError, match="downgrade failed"):
        col.close(downgrade=True)
    assert col.db is None
    col.reopen()
    assert col.note_count() == 0
