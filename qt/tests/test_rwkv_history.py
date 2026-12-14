# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import json
import random
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from anki.collection import Collection
from anki.decks import DeckId, UpdateDeckConfigs
from anki.errors import Interrupted
from aqt import rwkv_scheduler as scheduler
from aqt.rwkv import presets
from aqt.rwkv_history import NativeReviewInputs
from aqt.rwkv_srs_benchmark import _packed_warm_up_reviews


@pytest.mark.parametrize("elapsed_source", list(scheduler.RwkvFirstReviewElapsedSource))
@pytest.mark.parametrize("legacy_marker", [False, True])
def test_native_full_history_preserves_replay_and_recovery_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    elapsed_source: scheduler.RwkvFirstReviewElapsedSource,
    legacy_marker: bool,
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    try:
        notetype = col.models.current()
        assert notetype is not None
        note = col.new_note(notetype)
        note.fields[0] = "replay history"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.start_timer()
        col.sched.answerCard(card, 4)
        col.sched.answerCard(card, 3)
        first_history = scheduler._historical_rwkv_review_inputs(reviewer)
        col.sched.reset_cards([card.id])
        card = col.get_card(card.id)
        card.start_timer()
        col.sched.answerCard(card, 1)
        col.sched.answerCard(card, 3)
        col.sched.answerCard(card, 4)
        if legacy_marker:
            cache_dir = tmp_path / scheduler._RWKV_STATE_CACHE_DIR
            cache_dir.mkdir(exist_ok=True)
            (cache_dir / "preserved-history-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "cards": {str(card.id): first_history.last_review_id},
                    }
                ),
                encoding="utf8",
            )
            reviewer.mw.pm = SimpleNamespace(profileFolder=lambda: str(tmp_path))
        options = dict(
            first_review_elapsed_source=elapsed_source,
            prepare_recovery_checkpoint=True,
        )
        native = scheduler._historical_rwkv_review_inputs(reviewer, **options)
        assert native.review_count == 3
        assert native.reviews[0].card_type == scheduler.RwkvReviewState.LEARN_START
        assert native.prepared_checkpoint_histories[1].review_count == 1

        # Supplying prefix maps selects the existing Python replay builder.
        python = scheduler._historical_rwkv_review_inputs(
            reviewer,
            previous_review_id_by_card={},
            previous_interval_days_by_card={},
            review_count_by_card={},
            **options,
        )
        assert native == python
        assert (
            native.prepared_checkpoint_histories == python.prepared_checkpoint_histories
        )
        replay = scheduler._historical_rwkv_review_inputs(
            reviewer, native_replay=True, **options
        )
        assert isinstance(replay.reviews, NativeReviewInputs)
        assert replay.reviews.encoded is not None
        assert replay.reviews[:1].encoded is None
        # State replay splits at the recovery checkpoint. Both sides must have
        # exactly the same wire representation as the original review inputs.
        for chunk in (slice(None, 1), slice(1, None)):
            assert _packed_warm_up_reviews(replay.reviews[chunk]) == (
                _packed_warm_up_reviews(python.reviews[chunk])
            )
        assert replay.reviews[-1] == python.reviews[-1]

        ignored = frozenset([native.review_ids[1]])
        native_ignored = scheduler._historical_rwkv_review_inputs(
            reviewer, ignored_review_ids=ignored, **options
        )
        python_ignored = scheduler._historical_rwkv_review_inputs(
            reviewer,
            previous_review_id_by_card={},
            previous_interval_days_by_card={},
            review_count_by_card={},
            ignored_review_ids=ignored,
            **options,
        )
        assert native_ignored == python_ignored
        assert (
            native_ignored.prepared_checkpoint_histories
            == python_ignored.prepared_checkpoint_histories
        )
        assert native_ignored.review_count == native.review_count - 1
        # Also compare with a backend that has neither native history operation.
        with monkeypatch.context() as legacy:
            legacy.setattr(col._backend, "rwkv_historical_review_inputs", None)
            legacy.setattr(col._backend, "rwkv_historical_review_rows", None)
            fallback = scheduler._historical_rwkv_review_inputs(
                reviewer, ignored_review_ids=ignored, **options
            )
        assert fallback == native_ignored
        assert (
            fallback.prepared_checkpoint_histories
            == native_ignored.prepared_checkpoint_histories
        )
        assert "using Python replay builder" not in caplog.text
    finally:
        col.close()


def test_scoped_history_matches_sql_fallback(tmp_path: Path) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        # Card 1 is in a filtered deck. The mirror overrides its card data.
        # Card 2 has a Forget marker, and card 3 is new again.
        col.db.execute(
            """insert into cards (id, nid, did, ord, mod, usn, type, queue, due,
                 ivl, factor, reps, lapses, left, odue, odid, flags, data) values
               (1, 10, 99, 0, 0, 0, 2, 2, 0, 0, 0, 0, 0, 0, 0, 1, 0, '{"rwkv_reset_after":40}'),
               (2, 20, 2, 0, 0, 0, 2, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, ''),
               (3, 30, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '')"""
        )
        col.set_config("rwkvHistoryReset_1", {"after": 10})
        col.db.execute(
            """insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) values
               (10, 1, 0, 3, 1, 0, 2500, 5, 0),
               (20, 2, 0, 2, 2, 1, 2500, 6, 1),
               (30, 1, 0, 4, 3, 1, 2500, 7, 4),
               (40, 2, 0, 0, 0, 0, 0, 0, 4),
               (50, 2, 0, 1, -60, 0, 2500, 8, 0),
               (60, 1, 0, 2, 0, 0, 0, 9, 3),
               (70, 3, 0, 3, 4, 0, 2500, 10, 1)"""
        )

        # The native reviewer deliberately has no DB proxy, and vice versa.
        def reviewer(**kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(mw=SimpleNamespace(col=SimpleNamespace(**kwargs)))

        native = reviewer(_backend=col._backend)
        legacy = reviewer(db=col.db)
        for options, expected in (
            ({}, [30, 50, 70]),
            ({"exclude_new": True}, [30, 50]),
            ({"after_review_id": 10, "card_ids": [2]}, [50]),
            ({"after_review_id": 30, "limit": 1}, [50]),
            ({"deck_id": 1}, [30, 70]),
            ({"deck_id": 99}, []),
            ({"deck_id": 1, "card_ids": [2]}, []),
            ({"card_ids": []}, []),
            ({"card_ids": [False, 0, -1]}, []),
            ({"limit": 0}, []),
        ):
            rows = scheduler._historical_rwkv_review_rows(native, **options)
            fallback = scheduler._historical_rwkv_review_rows(legacy, **options)
            assert [row[0] for row in rows] == expected
            assert rows == [tuple(row) for row in fallback]
    finally:
        col.close()


def _mixed_history(col: Collection, seed: int) -> tuple[DeckId, set[int]]:
    """Interleave answers across decks, including cards with discarded history."""
    rng = random.Random(seed)
    home = col.decks.id("Language")
    child = col.decks.id("Language::Grammar")
    assert home and child
    start = 1_700_000_000_000
    day = 86_400_000
    card_ids = [start + i for i in range(12)]
    for i, card_id in enumerate(card_ids):
        deck_id = (home, child, 1)[i % 3]
        # Some cards are temporarily in another deck. One is new again.
        did, odid = (99, deck_id) if i % 4 == 0 else (deck_id, 0)
        card_type = 0 if i == 11 else 2
        data = {}
        if i % 4 == 1:
            data["rwkv_reset_after"] = start + rng.randint(8, 15) * day
        if i % 3 == 1:
            col.set_config(
                f"rwkvHistoryReset_{card_id}",
                {"after": start + rng.randint(2, 7) * day},
            )
        col.db.execute(
            """insert into cards (id, nid, did, odid, ord, mod, usn, type, queue,
                    due, ivl, factor, reps, lapses, left, odue, flags, data)
               values (?, ?, ?, ?, 0, 0, 0, ?, ?, 0, 0, 0, 0, 0, 0, 0, 0, ?)""",
            card_id,
            card_id - 1_000,
            did,
            odid,
            card_type,
            card_type,
            json.dumps(data),
        )

    rows = []
    for i in range(160):
        review_id = start + (i + 1) * day // 5 + rng.randrange(60_000)
        cid = rng.choice(card_ids)
        kind = rng.choice((0, 0, 1, 1, 1, 2, 3, 4, 5))
        ease = rng.randint(1, 4)
        factor = rng.choice((0, 2_500)) if kind == 3 else 2_500
        interval = rng.choice((-600, -60, 1, 5, 30))
        if i % 17 == 0:
            kind, ease, factor, interval = 4, 0, 0, 0  # Forget
        rows.append(
            (review_id, cid, ease, interval, factor, rng.randrange(60_000), kind)
        )
    col.db.executemany(
        """insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)
           values (?, ?, 0, ?, ?, 0, ?, ?, ?)""",
        rows,
    )
    return home, {row[0] for row in rng.sample(rows, 16)}


@pytest.mark.parametrize("seed", [7, 42, 71, 103])
def test_mixed_history_replays_identically_from_rust_sql_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    with closing(Collection(str(tmp_path / "collection.anki2"))) as col:
        deck_id, ignored = _mixed_history(col, seed)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        history = scheduler._historical_rwkv_review_inputs
        native = history(
            reviewer,
            ignored_review_ids=ignored,
            prepare_recovery_checkpoint=True,
            native_replay=True,
        )
        # A silent fallback would compare the Python builder with itself.
        assert isinstance(native.reviews, NativeReviewInputs)
        assert native.ignored_review_ids
        assert ignored.isdisjoint(native.review_ids)
        native = replace(native, reviews=list(native.reviews))
        (prefix,) = native.prepared_checkpoint_histories.values()
        assert 1 < prefix.review_count < native.review_count
        fingerprint = scheduler._rwkv_historical_review_fingerprint(
            reviewer,
            ignored_review_ids=prefix.ignored_review_ids,
            expected_identity=scheduler._RwkvHistoryPrefixIdentity(
                prefix.last_review_id, prefix.review_count, prefix.history_hash
            ),
        )
        assert fingerprint is not None and fingerprint.history_prefix_is_valid
        assert fingerprint.identity.history_hash == native.history_hash

        def resume() -> scheduler.RwkvHistoricalReviewInputs:
            return history(
                reviewer,
                after_review_id=prefix.last_review_id,
                previous_review_id_by_card=prefix.previous_review_id_by_card,
                previous_interval_days_by_card=prefix.previous_interval_days_by_card,
                review_count_by_card=prefix.review_count_by_card,
                previous_history_hash=prefix.history_hash,
                previous_replay_key=prefix.replay_key,
                ignored_review_ids=frozenset(prefix.ignored_review_ids),
            )

        suffix = resume()
        scoped = history(reviewer, deck_id=deck_id, ignored_review_ids=ignored)
        # Both home and child cards are in scope, including filtered cards.
        assert scoped.reviews == [
            review for review in native.reviews if review.identity.deck_id != 1
        ]
        assert suffix == replace(
            native,
            reviews=native.reviews[prefix.review_count :],
            review_ids=native.review_ids[prefix.review_count :],
        )
        with monkeypatch.context() as legacy:
            legacy.setattr(col._backend, "rwkv_historical_review_inputs", None)
            legacy.setattr(col._backend, "rwkv_historical_review_rows", None)
            fallback = history(
                reviewer, ignored_review_ids=ignored, prepare_recovery_checkpoint=True
            )
            assert fallback == native
            assert (
                fallback.prepared_checkpoint_histories
                == native.prepared_checkpoint_histories
            )
            assert resume() == suffix
            assert (
                history(reviewer, deck_id=deck_id, ignored_review_ids=ignored) == scoped
            )


def test_native_full_history_handles_empty_collection(tmp_path: Path) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        history = scheduler._historical_rwkv_review_inputs(
            SimpleNamespace(mw=SimpleNamespace(col=col)),
            prepare_recovery_checkpoint=True,
        )
        assert history.reviews == []
        assert history.review_count == 0
        assert history.history_hash == scheduler._RWKV_STATE_CACHE_EMPTY_HISTORY_HASH
        assert history.prepared_checkpoint_histories == {}
    finally:
        col.close()


@pytest.mark.parametrize("missing_stable_id", [False, True])
def test_full_history_preserves_dynamic_presets_and_legacy_elapsed_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing_stable_id: bool,
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:
        config = col.decks.get_deck_configs_for_update(DeckId(1)).all_config[0].config
        config.config.rwkv_review_enabled = True
        config.config.rwkv_review_dynamic_preset_replay = True
        col.decks.update_deck_configs(
            UpdateDeckConfigs(target_deck_id=1, configs=[config])
        )
        # The desktop also understands legacy policy values that the native
        # deck-config field alone cannot represent. Pass its effective value.
        legacy_config = col.decks.config_dict_for_deck_id(DeckId(1))
        legacy_config["rwkvReviewFirstReviewElapsedFromCardCreation"] = True
        monkeypatch.setattr(col.decks, "all_config", lambda: [legacy_config])
        monkeypatch.setattr(
            col.decks, "config_dict_for_deck_id", lambda _: legacy_config
        )
        col.set_config(
            "fsrsPresetOverlay",
            {
                "presets": [
                    {
                        "id": name,
                        "name": name,
                        "fsrs_version": "seven",
                        "params": [],
                        "desired_retention": 0.9,
                        "historical_retention": 0.9,
                        "ignore_revlogs_before_date": "",
                    }
                    for name in ["addon:test:young", "addon:test:mature"]
                ],
                "rules": [{"preset_id": "addon:test:mature", "search": ""}],
                "simulator_rules": [
                    {"preset_id": "addon:test:young", "max_reps": 0},
                    {"preset_id": "addon:test:mature", "min_reps": 1},
                ],
            },
        )
        notetype = col.models.current()
        assert notetype is not None
        note = col.new_note(notetype)
        note.fields[0] = "dynamic replay"
        col.add_note(note, DeckId(1))
        card = note.cards()[0]
        card.start_timer()
        col.sched.answerCard(card, 4)
        col.sched.answerCard(card, 3)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        if missing_stable_id:
            # Exercise the real Rust error when an add-on preset has no supplied
            # stable id. Python can still derive the id from its string value.
            monkeypatch.setattr(
                presets, "_rwkv_history_stable_preset_ids", lambda _: {}
            )
        native = scheduler._historical_rwkv_review_inputs(reviewer)
        assert [review.identity.preset_id for review in native.reviews] == [
            scheduler._stable_preset_id("addon:test:young"),
            scheduler._stable_preset_id("addon:test:mature"),
        ]
        assert native.reviews[0].current_elapsed_seconds >= 0
        python = scheduler._historical_rwkv_review_inputs(
            reviewer,
            previous_review_id_by_card={},
            previous_interval_days_by_card={},
            review_count_by_card={},
        )
        assert native == python
        if missing_stable_id:
            assert "using Python replay builder" in caplog.text
        else:
            assert "using Python replay builder" not in caplog.text
            fingerprint = scheduler._rwkv_historical_review_fingerprint(reviewer)
            assert fingerprint is not None
            assert fingerprint.identity.history_hash == native.history_hash
    finally:
        col.close()


@pytest.mark.parametrize("scoped", [False, True])
def test_history_does_not_retry_cancelled_native_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    col = Collection(str(tmp_path / "collection.anki2"))
    try:

        def interrupted(_request: object) -> None:
            raise Interrupted("cancelled", None, None, None)

        method = (
            "rwkv_historical_review_rows" if scoped else "rwkv_historical_review_inputs"
        )
        monkeypatch.setattr(col._backend, method, interrupted)
        reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
        with pytest.raises(Interrupted, match="cancelled"):
            if scoped:
                scheduler._historical_rwkv_review_rows(reviewer, deck_id=1)
            else:
                scheduler._historical_rwkv_review_inputs(reviewer)
    finally:
        col.close()
