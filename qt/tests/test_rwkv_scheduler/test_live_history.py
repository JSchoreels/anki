# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from anki import scheduler_pb2
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, deck_counts, models, review_history
from aqt.rwkv_scheduler import (
    RwkvReviewState,
    RwkvStatefulReviewerBackend,
    record_collection_redo,
    record_collection_undo,
    record_reviewer_answer,
    set_reviewer_backend,
)

from .reviewers import _attach_progress_taskman
from .runtimes import _CacheRuntime


@contextmanager
def _reviewed_rwkv_pair(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    *,
    learning_only: bool = False,
) -> Iterator[
    tuple[
        SimpleNamespace,
        RwkvStatefulReviewerBackend,
        list[Callable[[], None]],
        Sequence[int],
    ]
]:
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        card_ids = []
        for name in ("Reset", "Keep"):
            notetype = col.models.current()
            assert notetype is not None
            note = col.new_note(notetype)
            note.fields[0] = name
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
            card_ids.append(card.id)
            ratings = (scheduler_pb2.CardAnswer.EASY,)
            if not learning_only:
                ratings += (scheduler_pb2.CardAnswer.GOOD,)
            for rating in ratings:
                # Grade Now uses the Rust test clock, as later mutations do.
                col._backend.grade_now(
                    card_ids=[card.id], rating=rating, card_options=[]
                )

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw, _v3=SimpleNamespace())
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            models, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            deck_counts,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(backend.cache_snapshot().card_states) == set(card_ids)
        yield reviewer, backend, timers, card_ids
    finally:
        col.close()


@pytest.mark.parametrize("ease", [1, 3])
def test_queued_reviewer_answers_keep_rwkv_state_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    ease: int,
) -> None:
    from aqt.main import AnkiQt
    from aqt.operations.scheduling import answer_card

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history=True) as setup:
        reviewer, backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        col.sched.set_due_date(card_ids, "0")
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        runtime = cast(_CacheRuntime, backend._runtime)
        previous_answers = len(runtime.answered_inputs)

        with caplog.at_level("DEBUG", logger="aqt.rwkv_scheduler"):
            for index in range(2):
                queued = col.sched.get_queued_cards()
                assert queued is not None and queued.cards
                queued_card = queued.cards[0]
                card = col.get_card(queued_card.card.id)
                card.start_timer()
                reviewer._v3.states = queued_card.states
                answer = col.sched.build_answer(
                    card=card,
                    states=queued_card.states,
                    rating=(
                        scheduler_pb2.CardAnswer.AGAIN
                        if ease == 1
                        else scheduler_pb2.CardAnswer.GOOD
                    ),
                )
                rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
                changes = answer_card(
                    parent=mw,
                    answer=answer,
                    after_answer=lambda: record_reviewer_answer(reviewer, card, ease),
                )._op(col)

                assert changes.deck
                assert changes.study_queues
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert len(runtime.answered_inputs) == previous_answers + index + 1
                AnkiQt.on_operation_did_execute(mw, changes, reviewer)

                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert timers == []

        assert "RWKV resident state invalidated" not in caplog.text
        assert "RWKV state recovery scheduled" not in caplog.text


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize(
    ("learning_only", "force_rebuild"), [(False, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("ease", [1, 3])
def test_reimported_new_cards_do_not_recover_rwkv_after_each_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    learning_only: bool,
    force_rebuild: bool,
    ease: int,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=learning_only
    ) as setup:
        reviewer, _backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        package = tmp_path / "deck.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        assert set(col.find_cards("is:new")) == set(card_ids)
        # The old logs remain available, and the card stores a reset boundary.
        assert all(
            len(col.get_review_logs(card_id)) == (1 if learning_only else 2)
            and col.get_card(card_id).rwkv_history_reset_after is not None
            for card_id in card_ids
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(
            reviewer, force_rebuild=force_rebuild
        )
        if not force_rebuild:
            runtime = _CacheRuntime()
            backend = RwkvStatefulReviewerBackend(runtime)
            set_reviewer_backend(backend)
            assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
            assert runtime.restored_cache_states == [b"runtime-cache"]
        initial = backend.cache_snapshot()
        assert initial.card_states == {}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0

        for index, _ in enumerate(card_ids):
            queued = col.sched.get_queued_cards().cards[0]
            card = col.get_card(queued.card.id)
            card.start_timer()
            reviewer._v3.states = queued.states
            answer = col.sched.build_answer(
                card=card,
                states=queued.states,
                rating=(
                    scheduler_pb2.CardAnswer.AGAIN
                    if ease == 1
                    else scheduler_pb2.CardAnswer.GOOD
                ),
            )
            rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
            changes = col.sched.answer_card(answer)
            record_reviewer_answer(reviewer, card, ease)
            AnkiQt.on_operation_did_execute(mw, changes, reviewer)

            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert timers == []
            if index == 0:
                before_undo = backend.cache_snapshot()
                undone = col.undo()
                rwkv_scheduler.queue_reviewer_undo_card_ids(
                    reviewer, record_collection_undo(undone)
                )
                AnkiQt.on_operation_did_execute(mw, undone.changes, None)
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert backend.cache_snapshot().card_states.get(card.id) == (
                    initial.card_states.get(card.id)
                )
                redone = col.redo()
                rwkv_scheduler.apply_reviewer_redo_card_ids(
                    reviewer, record_collection_redo(redone)
                )
                AnkiQt.on_operation_did_execute(mw, redone.changes, None)
                assert rwkv_scheduler._rwkv_resident_state_ready(mw)
                assert backend.cache_snapshot() == before_undo
                assert timers == []

        answers = runtime.answered_inputs[-len(card_ids) :]
        assert [review.identity.card_id for review in answers] == list(card_ids)
        assert [review.card_type for review in answers] == [
            RwkvReviewState.LEARN_START
        ] * len(card_ids)
        replay_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(
            reviewer, force_rebuild=learning_only
        )
        assert replay_backend.cache_snapshot() == backend.cache_snapshot()


def _answer_rwkv_test_card(reviewer: SimpleNamespace, card_id: int, ease: int) -> None:
    from aqt.main import AnkiQt

    col = reviewer.mw.col
    card = col.get_card(card_id)
    card.start_timer()
    states = col.sched.get_scheduling_states(card_id)
    reviewer._v3.states = states
    answer = col.sched.build_answer(
        card=card,
        states=states,
        rating=(
            scheduler_pb2.CardAnswer.AGAIN
            if ease == 1
            else scheduler_pb2.CardAnswer.GOOD
        ),
    )
    rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, ease)
    changes = col.sched.answer_card(answer)
    record_reviewer_answer(reviewer, card, ease)
    AnkiQt.on_operation_did_execute(reviewer.mw, changes, reviewer)


@pytest.mark.parametrize("first_answer", [True, False])
def test_template_edit_then_answer_restores_rwkv_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_answer: bool
) -> None:
    from aqt.main import AnkiQt
    from aqt.rwkv_srs_benchmark import EmbeddedRwkvReviewerBackend

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history=True) as setup:
        reviewer, _old_backend, _timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        notetype = col.models.current()
        assert notetype is not None
        if first_answer:
            note = col.new_note(notetype)
            note.fields[0] = "New card after template edit"
            col.add_note(note, DeckId(1))
            card = note.cards()[0]
        else:
            card = col.get_card(card_ids[0])

        model = Path(__file__).parents[2] / "aqt/rwkv_inference/sm72e25/weights.f32.bin"
        backend = EmbeddedRwkvReviewerBackend(
            model_path=model,
            state_precision="compact_cards_int8",
            model="sm72e25",
        )
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        before_answer = backend.cache_snapshot()
        mw.state = "review"
        reviewer.card = card
        reviewer.op_executed = lambda *_args: False

        notetype["tmpls"][0]["qfmt"] += "\n<!-- template edit -->"
        changes = col.models.update_dict(notetype)
        AnkiQt.on_operation_did_execute(mw, changes, None)
        assert not rwkv_scheduler._rwkv_resident_state_ready(mw)

        _answer_rwkv_test_card(reviewer, card.id, 3)
        assert rwkv_scheduler._prepare_reviewer_backend_for_review(reviewer)
        current_card = col.get_card(card.id)
        identity = rwkv_scheduler.rwkv_review_identity(reviewer, current_card)
        assert identity is not None
        query = rwkv_scheduler.rwkv_review_input(
            reviewer=reviewer, card=current_card, identity=identity, ease=None
        )
        predictions = backend.predict_retrievability_inputs_from_warm_up_uncached(
            [query]
        )
        assert len(predictions) == 1
        assert 0 <= predictions[0].retrievability <= 1

        after_answer = backend.cache_snapshot()
        rebuilt = EmbeddedRwkvReviewerBackend(
            model_path=model,
            state_precision="compact_cards_int8",
            model="sm72e25",
        )
        set_reviewer_backend(rebuilt)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert rebuilt.cache_snapshot() == after_answer

        # Undo can leave the collection marker unchanged. A rejected resident
        # fingerprint must prevent both restore paths from trusting it again.
        monkeypatch.setattr(
            cache_metadata,
            "_rwkv_state_cache_collection_unchanged",
            lambda *_args: True,
        )
        undone = col.undo()
        assert rwkv_scheduler.record_collection_undo(undone) == []
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rebuilt.cache_snapshot() == before_answer

        redone = col.redo()
        assert rwkv_scheduler.record_collection_redo(redone) == []
        AnkiQt.on_operation_did_execute(mw, redone.changes, None)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert rebuilt.cache_snapshot() == after_answer


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("already_imported", [True, False])
@pytest.mark.parametrize(
    "placement", ["normal", "suspended", "buried", "filtered", "preview"]
)
def test_old_learning_history_is_reset_for_new_cards_before_and_after_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    already_imported: bool,
    placement: str,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        card_id = card_ids[0]
        if already_imported:
            package = tmp_path / "new.apkg"
            col.export_anki_package(
                out_path=str(package),
                options=ExportAnkiPackageOptions(with_scheduling=False),
                limit=DeckIdLimit(DeckId(1)),
            )
            col.decks.remove([DeckId(1)])
            col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
            cutoff = col.get_card(card_id).rwkv_history_reset_after
            assert cutoff is not None
        else:
            # A previous import without a boundary is equivalent to an unlogged reset.
            col._backend.schedule_cards_as_new(
                scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
            )
            cutoff = None
        if placement == "suspended":
            col.sched.suspend_cards([card_id])
        elif placement == "buried":
            col.sched.bury_cards([card_id])
        elif placement in ("filtered", "preview"):
            filtered = col.decks.new_filtered("Temporary")
            deck = col.decks.get(filtered)
            deck["terms"] = [[f"cid:{card_id}", 10, 0]]
            deck["resched"] = placement == "filtered"
            col.decks.update_dict(deck)
            assert col.sched.rebuild_filtered_deck(filtered).count == 1
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff

        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert card_id not in backend.cache_snapshot().card_states
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
        assert len(col.get_review_logs(card_id)) == 1

        if placement == "suspended":
            col.sched.unsuspend_cards([card_id])
        elif placement == "buried":
            col.sched.unbury_cards([card_id])
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        if placement == "preview":
            _answer_rwkv_test_card(reviewer, card_id, 3)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert card_id not in backend.cache_snapshot().card_states
            # Previewing does not start learning or persist a reset yet.
            assert len(col.get_review_logs(card_id)) == 2
            assert col.get_card(card_id).rwkv_history_reset_after == cutoff

        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        logs = col.get_review_logs(card_id)
        assert len(logs) == (3 if placement == "preview" else 2)
        assert col.get_card(card_id).rwkv_history_reset_after is not None
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        live_snapshot = backend.cache_snapshot()

        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("already_imported", [True, False])
def test_old_learning_reset_can_be_undone_and_answered_with_another_grade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    already_imported: bool,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, (card_id, _other) = setup
        mw = reviewer.mw
        col = mw.col
        if already_imported:
            package = tmp_path / "new.apkg"
            col.export_anki_package(
                out_path=str(package),
                options=ExportAnkiPackageOptions(with_scheduling=False),
                limit=DeckIdLimit(DeckId(1)),
            )
            col.decks.remove([DeckId(1)])
            col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
            cutoff = col.get_card(card_id).rwkv_history_reset_after
            assert cutoff is not None
        else:
            col._backend.schedule_cards_as_new(
                scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
            )
            cutoff = None
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False

        _answer_rwkv_test_card(reviewer, card_id, 1)
        undone = col.undo()
        rwkv_scheduler.queue_reviewer_undo_card_ids(
            reviewer, record_collection_undo(undone)
        )
        AnkiQt.on_operation_did_execute(mw, undone.changes, None)
        assert len(col.get_review_logs(card_id)) == 1
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert card_id not in backend.cache_snapshot().card_states
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        # The fake runtime's counter is not part of its undoable state.
        cast(_CacheRuntime, backend._runtime).reviewed.pop()

        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        assert len(col.get_review_logs(card_id)) == 2
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        live_snapshot = backend.cache_snapshot()
        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("learning_only", [True, False])
def test_reimport_with_scheduling_preserves_review_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    learning_only: bool,
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=learning_only
    ) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        previous_logs = {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        }
        package = tmp_path / "scheduled.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        } == (previous_logs)
        assert all(col.get_card(card_id).type != 0 for card_id in card_ids)
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count == len(card_ids) * (1 if learning_only else 2)
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert set(backend.cache_snapshot().card_states) == set(card_ids)


@pytest.mark.parametrize("native_history", [True, False])
def test_package_without_scheduling_resets_even_when_import_option_is_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert all(
            col.get_card(card_id).type == 0
            and col.get_card(card_id).rwkv_history_reset_after is not None
            and len(col.get_review_logs(card_id)) == 1
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0


def test_reimport_as_new_resets_warm_reviewer_and_remains_undoable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history=True, learning_only=True
    ) as setup:
        reviewer, backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        before = {card_id: list(col.get_review_logs(card_id)) for card_id in card_ids}
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        mw.state = "review"
        reviewer.op_executed = lambda *_args, **_kwargs: False
        deletion = col.decks.remove([DeckId(1)])
        AnkiQt.on_operation_did_execute(mw, deletion.changes, None)
        imported = col.import_anki_package(
            ImportAnkiPackageRequest(package_path=str(package))
        )
        AnkiQt.on_operation_did_execute(mw, imported.changes, None)
        while timers:
            timers.pop(0)()

        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert backend.cache_snapshot().card_states == {}
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        for card_id in card_ids:
            _answer_rwkv_test_card(reviewer, card_id, 3)
            assert rwkv_scheduler._rwkv_resident_state_ready(mw)
            assert timers == []

        # Undo both answers and the import, then restore the deleted deck.
        for _ in card_ids:
            col.undo()
        col.undo()
        col.undo()
        assert {
            card_id: list(col.get_review_logs(card_id)) for card_id in card_ids
        } == (before)
        col.redo()
        col.redo()
        assert all(
            len(col.get_review_logs(card_id)) == 1
            and col.get_card(card_id).rwkv_history_reset_after is not None
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_reimport_restores_history_after_a_previous_new_reimport(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        scheduled = tmp_path / "scheduled.apkg"
        new = tmp_path / "new.apkg"
        for path, with_scheduling in ((scheduled, True), (new, False)):
            col.export_anki_package(
                out_path=str(path),
                options=ExportAnkiPackageOptions(with_scheduling=with_scheduling),
                limit=DeckIdLimit(DeckId(1)),
            )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new)))
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        previous = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(scheduled),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count_by_card == {card_id: 2 for card_id in card_ids}
        cleared = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        assert all(
            cleared[card_id]["after"] == 0
            and cleared[card_id]["updated"] > previous[card_id]["updated"]
            for card_id in card_ids
        )
        col.undo()
        undone = {
            card_id: col.get_config(f"rwkvHistoryReset_{card_id}")
            for card_id in card_ids
        }
        assert all(
            undone[card_id]["after"] == previous[card_id]["after"]
            and undone[card_id]["updated"] > cleared[card_id]["updated"]
            for card_id in card_ids
        )
        col.redo()
        assert all(
            col.get_config(f"rwkvHistoryReset_{card_id}")["after"] == 0
            and col.get_config(f"rwkvHistoryReset_{card_id}")["updated"]
            > undone[card_id]["updated"]
            for card_id in card_ids
        )
        assert rwkv_scheduler._historical_rwkv_review_inputs(
            reviewer
        ).review_count_by_card == {card_id: 2 for card_id in card_ids}


@pytest.mark.parametrize("native_history", [True, False])
def test_older_client_card_edit_keeps_learning_reset_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, timers, (card_id, _other) = setup
        col = reviewer.mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        assert cutoff is not None
        card.start_timer()
        col.sched.answerCard(card, 1)

        # Older clients discard the unknown card-data field when saving a card.
        card = col.get_card(card_id)
        reps = card.reps
        card.rwkv_history_reset_after = None
        card.flags = 1
        col.update_card(card)

        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert col.get_card(card_id).reps == reps
        assert len(col.get_review_logs(card_id)) == 2
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        reviewer.mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert timers == []
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 2
        )


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_export_keeps_boundary_after_older_client_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import Collection, DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        new = tmp_path / "new.apkg"
        scheduled = tmp_path / "scheduled.apkg"
        col.export_anki_package(
            out_path=str(new),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        card.start_timer()
        col.sched.answerCard(card, 1)
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = None
        col.update_card(card)
        col.export_anki_package(
            out_path=str(scheduled),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )

        destination = Collection(str(tmp_path / "destination.anki2"))
        try:
            destination.import_anki_package(
                ImportAnkiPackageRequest(
                    package_path=str(scheduled),
                    options=ImportAnkiPackageOptions(with_scheduling=True),
                )
            )
            reviewer.mw.col = destination
            if not native_history:
                monkeypatch.setattr(
                    destination._backend, "rwkv_historical_review_inputs", None
                )
            assert cutoff is not None
            assert destination.get_card(card_id).rwkv_history_reset_after == cutoff
            assert len(destination.get_review_logs(card_id)) == 2
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(
                    reviewer
                ).review_count_by_card[card_id]
                == 1
            )
        finally:
            reviewer.mw.col = col
            destination.close()


@pytest.mark.parametrize("native_history", [True, False])
def test_existing_card_boundaries_are_mirrored_when_collection_is_reopened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import Collection

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _backend, _timers, (card_id, other_card_id) = setup
        col = reviewer.mw.col
        latest = rwkv_scheduler._latest_eligible_review_for_card(reviewer, card_id)
        assert latest is not None
        cutoff = latest[0]
        # A collection can already contain a mirror when another card receives
        # a card-only boundary from an older build.
        col.set_config(
            f"rwkvHistoryReset_{other_card_id}", {"after": cutoff, "updated": 1}
        )
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = cutoff
        col.update_card(card)
        assert col.get_config(f"rwkvHistoryReset_{card_id}") is None

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        reviewer.mw.col = col
        if not native_history:
            monkeypatch.setattr(col._backend, "rwkv_historical_review_inputs", None)
        assert col.get_config(f"rwkvHistoryReset_{card_id}")["after"] == cutoff
        card = col.get_card(card_id)
        card.rwkv_history_reset_after = None
        col.update_card(card)
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
    finally:
        col.close()


@pytest.mark.parametrize("native_history", [True, False])
def test_scheduled_package_preserves_the_source_reset_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        new_package = tmp_path / "new.apkg"
        scheduled_package = tmp_path / "after-reset.apkg"
        col.export_anki_package(
            out_path=str(new_package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(new_package)))
        card = col.get_card(card_id)
        cutoff = card.rwkv_history_reset_after
        assert cutoff is not None
        assert (
            rwkv_scheduler._latest_eligible_review_times_for_cards(
                reviewer, [card_id], reason="test"
            )
            == {}
        )
        # A normal card edit must round-trip the private boundary.
        col.update_card(card)
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        card.start_timer()
        col.sched.answerCard(card, 4)
        assert rwkv_scheduler._rwkv_card_replay_preset_inputs(reviewer, card_id) == (
            0,
            0,
        )
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        col.export_anki_package(
            out_path=str(scheduled_package),
            options=ExportAnkiPackageOptions(with_scheduling=True),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(
            ImportAnkiPackageRequest(
                package_path=str(scheduled_package),
                options=ImportAnkiPackageOptions(with_scheduling=True),
            )
        )
        assert col.get_card(card_id).rwkv_history_reset_after == cutoff
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )
        assert len(col.get_review_logs(card_id)) == 3


@pytest.mark.parametrize("native_history", [True, False])
def test_reimported_new_cards_keep_reset_after_set_due_date(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, native_history: bool
) -> None:
    from anki.collection import DeckIdLimit
    from anki.import_export_pb2 import (
        ExportAnkiPackageOptions,
        ImportAnkiPackageRequest,
    )

    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, card_ids = setup
        mw = reviewer.mw
        col = mw.col
        package = tmp_path / "new.apkg"
        col.export_anki_package(
            out_path=str(package),
            options=ExportAnkiPackageOptions(with_scheduling=False),
            limit=DeckIdLimit(DeckId(1)),
        )
        col.decks.remove([DeckId(1)])
        col.import_anki_package(ImportAnkiPackageRequest(package_path=str(package)))
        col.sched.set_due_date(card_ids, "0")
        for card_id in card_ids:
            card = col.get_card(card_id)
            assert card.rwkv_history_reset_after is not None
            card.last_review_time = card.rwkv_history_reset_after // 1000
            card.rwkv_history_reset_after = None
            col.update_card(card)
        assert all(col.get_card(card_id).type != 0 for card_id in card_ids)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        assert rwkv_scheduler._elapsed_since_card_last_review(
            reviewer, col.get_card(card_ids[0])
        ) == (None, None)
        rows = rwkv_scheduler._rwkv_card_rows_for_ids(reviewer, card_ids, reason="test")
        assert rows is not None
        assert all(
            (card := rwkv_scheduler._stats_graph_card_from_row(row)) is not None
            and card.last_review_time is None
            for row in rows
        )
        native_rows = col._backend.rwkv_review_input_rows_for_cards(
            card_ids=card_ids,
            include_suspended_review=False,
            include_disabled_decks=True,
            include_new_cards=True,
        )
        assert len(native_rows.rows) == len(card_ids)
        assert all(
            not row.HasField("current_elapsed_seconds") for row in native_rows.rows
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_ids[0], 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert timers == []
        history = rwkv_scheduler._historical_rwkv_review_inputs(reviewer)
        assert history.review_count_by_card == {card_ids[0]: 1}
        live = cast(_CacheRuntime, backend._runtime).answered_inputs[-1]
        assert (
            (live.current_elapsed_days, live.current_elapsed_seconds)
            == (
                history.reviews[-1].current_elapsed_days,
                history.reviews[-1].current_elapsed_seconds,
            )
            == (-1, -1)
        )


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("action", ["grade-now", "set-due-date"])
def test_external_scheduling_preserves_prepared_new_card_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    action: str,
) -> None:
    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, _backend, _timers, card_ids = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=card_ids, log=False)
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count == 0
        if action == "grade-now":
            reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
                reviewer, card_ids
            )
            assert reconciliation is not None
            col._backend.grade_now(
                card_ids=card_ids, rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
            )
            assert rwkv_scheduler.record_grade_now_answers(reconciliation)
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count
                == 2
            )
        else:
            mutation = rwkv_scheduler.prepare_collection_mutation_reconciliation(
                reviewer, card_ids
            )
            assert mutation is not None
            col.sched.set_due_date(card_ids, "0")
            assert rwkv_scheduler.record_collection_mutation_reconciliation(mutation)
            assert (
                rwkv_scheduler._historical_rwkv_review_inputs(reviewer).review_count
                == 0
            )
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert set(backend.cache_snapshot().card_states) == (
            set(card_ids) if action == "grade-now" else set()
        )


@pytest.mark.parametrize("native_history", [True, False])
@pytest.mark.parametrize("python_clock_ahead", [False, True])
def test_grade_now_starts_fresh_after_unlogged_learning_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
    python_clock_ahead: bool,
) -> None:
    if python_clock_ahead:
        # The Rust test clock can be two hours behind Python near rollover.
        monkeypatch.setattr(
            "anki.scheduler.v3.int_time",
            lambda scale=1: int((time.time() + 2 * 60 * 60) * scale),
        )
    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history, learning_only=True
    ) as setup:
        reviewer, _old_backend, _timers, (card_id, _other) = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
        )
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)

        reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
            reviewer, [card_id]
        )
        assert reconciliation is not None
        col._backend.grade_now(
            card_ids=[card_id], rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
        )
        assert rwkv_scheduler.record_grade_now_answers(reconciliation)
        live = runtime.answered_inputs[-1]
        assert live.card_type == int(RwkvReviewState.LEARN_START)
        assert (live.current_elapsed_days, live.current_elapsed_seconds) == (-1, -1)
        live_snapshot = backend.cache_snapshot()
        replay = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert replay.cache_snapshot() == live_snapshot


def test_history_excludes_new_cards_when_restart_lookup_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _reviewed_rwkv_pair(
        monkeypatch, tmp_path, native_history=False, learning_only=True
    ) as setup:
        reviewer, _old_backend, timers, (card_id, _other) = setup
        col = reviewer.mw.col
        col._backend.schedule_cards_as_new(
            scheduler_pb2.ScheduleCardsAsNewRequest(card_ids=[card_id], log=False)
        )
        monkeypatch.setattr(
            review_history, "_pending_rwkv_learning_restarts", lambda *_a, **_kw: {}
        )
        backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer, force_rebuild=True)
        assert card_id not in backend.cache_snapshot().card_states
        assert (
            card_id
            not in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card
        )
        reviewer.mw.state = "review"
        reviewer.op_executed = lambda *_args: False
        _answer_rwkv_test_card(reviewer, card_id, 3)
        assert rwkv_scheduler._rwkv_resident_state_ready(reviewer.mw)
        assert timers == []
        assert (
            rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).review_count_by_card[card_id]
            == 1
        )


@pytest.mark.parametrize("native_history", [True, False])
def test_forget_discards_resident_rwkv_state_across_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, _timers, (reset, kept) = setup
        mw = reviewer.mw
        col = mw.col
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)

        assert (
            not rwkv_scheduler._rwkv_resident_state_ready(mw)
            or reset not in backend.cache_snapshot().card_states
        )
        restored_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert set(restored_backend.cache_snapshot().card_states) == {kept}


@pytest.mark.parametrize("native_history", [True, False])
def test_grade_now_after_forget_matches_canonical_rwkv_replay(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, timers, (reset, _kept) = setup
        mw = reviewer.mw
        col = mw.col
        runtime = cast(_CacheRuntime, backend._runtime)
        # Keep the fake's review counter in step with actual backend resets.
        monkeypatch.setattr(
            runtime, "reset_warm_up_state", runtime.reviewed.clear, raising=False
        )
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        reconciliation = rwkv_scheduler.prepare_grade_now_reconciliation(
            reviewer, [reset]
        )
        changes = col._backend.grade_now(
            card_ids=[reset], rating=scheduler_pb2.CardAnswer.GOOD, card_options=[]
        )
        rwkv_scheduler.record_grade_now_answers(reconciliation)
        AnkiQt.on_operation_did_execute(mw, changes, None)
        while timers:
            timers.pop(0)()
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        live_snapshot = backend.cache_snapshot()

        replay_backend = RwkvStatefulReviewerBackend(_CacheRuntime())
        set_reviewer_backend(replay_backend)
        rwkv_scheduler.build_rwkv_state_cache_with_progress(mw, force_rebuild=True)
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        assert live_snapshot == replay_backend.cache_snapshot()


@pytest.mark.parametrize("native_history", [True, False])
def test_answer_after_forget_and_set_due_date_matches_replayed_elapsed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    native_history: bool,
) -> None:
    from aqt.main import AnkiQt

    with _reviewed_rwkv_pair(monkeypatch, tmp_path, native_history) as setup:
        reviewer, backend, timers, (reset, _kept) = setup
        mw = reviewer.mw
        col = mw.col
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col,
            lambda: col.sched.schedule_cards_as_new(
                [reset], restore_position=False, reset_counts=True
            ),
            card_ids=[reset],
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        # The minimal deck-browser stub does not request recovery itself.
        rwkv_scheduler.request_rwkv_state_cache_recovery(mw, reason="test Forget")
        while timers:
            timers.pop(0)()
        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        changes = rwkv_scheduler.run_collection_mutation_preserving_rwkv_state(
            col, lambda: col.sched.set_due_date([reset], "0"), card_ids=[reset]
        )
        AnkiQt.on_operation_did_execute(mw, changes, None)

        card = col.get_card(reset)
        card.start_timer()
        states = col.sched.get_scheduling_states(reset)
        reviewer._v3.states = states
        answer = col.sched.build_answer(
            card=card, states=states, rating=scheduler_pb2.CardAnswer.GOOD
        )
        rwkv_scheduler.set_answer_rwkv_metadata(answer, reviewer, card, 3)
        changes = col.sched.answer_card(answer)
        record_reviewer_answer(reviewer, card, 3)
        AnkiQt.on_operation_did_execute(mw, changes, reviewer)

        live_input = cast(_CacheRuntime, backend._runtime).answered_inputs[-1]
        assert live_input.identity.card_id == reset
        replay_input = [
            review
            for review in rwkv_scheduler._historical_rwkv_review_inputs(
                reviewer
            ).reviews
            if review.identity.card_id == reset
        ][-1]
        assert (
            live_input.current_elapsed_days,
            live_input.current_elapsed_seconds,
        ) == (
            replay_input.current_elapsed_days,
            replay_input.current_elapsed_seconds,
        )
        assert (
            replay_input.current_elapsed_days,
            replay_input.current_elapsed_seconds,
        ) == (-1, -1)


@pytest.mark.parametrize(
    "edit",
    [
        "add_empty_deck",
        "add_preset",
        "switch_empty_deck_preset",
        "desired_retention",
        "switch_reviewed_deck_preset",
    ],
)
def test_deck_and_preset_edits_reuse_rwkv_state_cache_unless_review_routing_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    edit: str,
) -> None:
    from anki import deck_config_pb2
    from anki.collection import Collection
    from anki.decks import UpdateDeckConfigs
    from aqt.main import AnkiQt

    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        empty_deck = col.decks.add_normal_deck_with_name("Empty").id
        alternate = col.decks.add_config(
            "Alternate", clone_from=col.decks.config_dict_for_deck_id(DeckId(1))
        )
        alternate_config = next(
            entry.config
            for entry in col.decks.get_deck_configs_for_update(DeckId(1)).all_config
            if entry.config.id == alternate["id"]
        )
        notetype = col.models.current()
        assert notetype is not None
        note = col.new_note(notetype)
        note.fields[0] = "Reviewed"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.start_timer()
        col.sched.answerCard(card, 4)

        timers: list[Callable[[], None]] = []
        mw = SimpleNamespace(
            col=col,
            pm=SimpleNamespace(profileFolder=lambda: str(tmp_path)),
            state="deckBrowser",
            _legacy_reset_in_progress=False,
            deckBrowser=SimpleNamespace(op_executed=lambda *_args: False),
            toolbar=SimpleNamespace(update_sync_status=lambda: None),
        )
        reviewer = SimpleNamespace(mw=mw)
        mw.reviewer = reviewer
        monkeypatch.setattr("aqt.mw", mw)
        monkeypatch.setattr("aqt.main.current_window", lambda: mw)
        monkeypatch.setattr("aqt.utils.tooltip", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            models, "configure_reviewer_backend_from_environment", lambda: True
        )
        monkeypatch.setattr(
            cache_metadata, "_rwkv_model_cache_key", lambda: {"model": "test"}
        )
        monkeypatch.setattr(
            deck_counts,
            "prewarm_reviewer_queue_score_cache",
            lambda *_args, **_kwargs: None,
        )
        _attach_progress_taskman(mw)
        mw.progress.single_shot = lambda _delay, callback: timers.append(callback)
        runtime = _CacheRuntime()
        backend = RwkvStatefulReviewerBackend(runtime)
        set_reviewer_backend(backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert runtime.reviewed == [(card.id, 4)]
        snapshot = backend.cache_snapshot()
        runtime.reviewed.clear()
        runtime.answered_inputs.clear()

        if edit == "add_empty_deck":
            changes = col.decks.add_normal_deck_with_name("Added").changes
        elif edit == "add_preset":
            new_config = deck_config_pb2.DeckConfig(name="Added")
            new_config.config.CopyFrom(config.config)
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(target_deck_id=1, configs=[new_config, config])
            )
        elif edit in ("switch_empty_deck_preset", "switch_reviewed_deck_preset"):
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(
                    target_deck_id=(
                        empty_deck if edit == "switch_empty_deck_preset" else 1
                    ),
                    configs=[alternate_config],
                )
            )
        else:
            assert edit == "desired_retention"
            config.config.desired_retention = 0.85
            changes = col.decks.update_deck_configs(
                UpdateDeckConfigs(target_deck_id=1, configs=[config])
            )
        AnkiQt.on_operation_did_execute(mw, changes, None)
        while timers:
            timers.pop(0)()

        assert rwkv_scheduler._rwkv_resident_state_ready(mw)
        if edit == "switch_reviewed_deck_preset":
            assert runtime.reviewed == [(card.id, 4)]
            assert runtime.answered_inputs[0].identity.preset_id == alternate_config.id
        else:
            assert runtime.reviewed == []
            assert backend.cache_snapshot() == snapshot

        restored_runtime = _CacheRuntime()
        restored_backend = RwkvStatefulReviewerBackend(restored_runtime)
        set_reviewer_backend(restored_backend)
        assert rwkv_scheduler._warm_up_reviewer_backend(reviewer)
        assert restored_runtime.reviewed == []
        assert restored_runtime.restored_cache_states == [b"runtime-cache"]
        assert restored_backend.cache_snapshot() == backend.cache_snapshot()
    finally:
        col.close()
