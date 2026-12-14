# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki import scheduler_pb2
from anki.decks import DeckId
from aqt import rwkv_scheduler
from aqt.rwkv import cache_metadata, deck_counts, models
from aqt.rwkv_scheduler import (
    RwkvStatefulReviewerBackend,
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
