# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import math
import struct
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

_RWKV_MODEL_FILENAME = "sm40v2/weights.f32.bin"
# The resident and per-review paths round differently on aarch64 (2.6e-6 seen on macOS CI).
_RWKV_ABS_TOL = 1e-5

_SMALL_AND_BIG = [
    ("sm40", _RWKV_MODEL_FILENAME),
    ("legacy", "RWKV_trained_on_5000_10000.bin"),
]
_STATE_PRECISIONS = [
    "f32",
    "int8",
    "cards_int4_notes_int8",
    "compact_cards_int8",
    "compact_cards_int4",
    "compact_lowrank_int8",
    "compact_lowrank_int6",
    "compact_lowrank",
]

_RWKV_REVIEWS = [
    {
        "card_id": 1549775725972,
        "note_id": 1549775724800,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 26482,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725972,
        "note_id": 1549775724800,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 35675,
        "elapsed_days": 0,
        "elapsed_seconds": 137,
    },
    {
        "card_id": 1549775725973,
        "note_id": 1549775724801,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 25048,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725972,
        "note_id": 1549775724800,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 10872,
        "elapsed_days": 0,
        "elapsed_seconds": 80,
    },
    {
        "card_id": 1549775725974,
        "note_id": 1549775724802,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 22485,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725973,
        "note_id": 1549775724801,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 32352,
        "elapsed_days": 0,
        "elapsed_seconds": 110,
    },
    {
        "card_id": 1549775725975,
        "note_id": 1549775724803,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 21382,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725974,
        "note_id": 1549775724802,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 11606,
        "elapsed_days": 0,
        "elapsed_seconds": 88,
    },
    {
        "card_id": 1549775725973,
        "note_id": 1549775724801,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 26787,
        "elapsed_days": 0,
        "elapsed_seconds": 103,
    },
    {
        "card_id": 1549775725975,
        "note_id": 1549775724803,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 57171,
        "elapsed_days": 0,
        "elapsed_seconds": 149,
    },
    {
        "card_id": 1549775725974,
        "note_id": 1549775724802,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 5987,
        "elapsed_days": 0,
        "elapsed_seconds": 143,
    },
    {
        "card_id": 1549775725973,
        "note_id": 1549775724801,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 5574,
        "elapsed_days": 0,
        "elapsed_seconds": 201,
    },
    {
        "card_id": 1549775725975,
        "note_id": 1549775724803,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 21440,
        "elapsed_days": 0,
        "elapsed_seconds": 162,
    },
    {
        "card_id": 1549775725976,
        "note_id": 1549775724804,
        "deck_id": 1707669702331,
        "preset_id": 3366177995109454929,
        "day_offset": 0,
        "rating": 3,
        "state": 0,
        "duration": 24599,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725977,
        "note_id": 1549775724805,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 23181,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725978,
        "note_id": 1549775724806,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 19847,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725977,
        "note_id": 1549775724805,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 4618,
        "elapsed_days": 0,
        "elapsed_seconds": 77,
    },
    {
        "card_id": 1549775725978,
        "note_id": 1549775724806,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 4532,
        "elapsed_days": 0,
        "elapsed_seconds": 72,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 0,
        "duration": 19777,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    },
    {
        "card_id": 1549775725972,
        "note_id": 1549775724800,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 15541,
        "elapsed_days": 0,
        "elapsed_seconds": 769,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 11288,
        "elapsed_days": 0,
        "elapsed_seconds": 116,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 20926,
        "elapsed_days": 0,
        "elapsed_seconds": 162,
    },
    {
        "card_id": 1549775725974,
        "note_id": 1549775724802,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 8272,
        "elapsed_days": 0,
        "elapsed_seconds": 761,
    },
    {
        "card_id": 1549775725975,
        "note_id": 1549775724803,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 38156,
        "elapsed_days": 0,
        "elapsed_seconds": 662,
    },
    {
        "card_id": 1549775725973,
        "note_id": 1549775724801,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 12531,
        "elapsed_days": 0,
        "elapsed_seconds": 744,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 7253,
        "elapsed_days": 0,
        "elapsed_seconds": 104,
    },
    {
        "card_id": 1549775725976,
        "note_id": 1549775724804,
        "deck_id": 1707669702331,
        "preset_id": 3366177995109454929,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 27585,
        "elapsed_days": 0,
        "elapsed_seconds": 688,
    },
    {
        "card_id": 1549775725976,
        "note_id": 1549775724804,
        "deck_id": 1707669702331,
        "preset_id": 3366177995109454929,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 10236,
        "elapsed_days": 0,
        "elapsed_seconds": 44,
    },
    {
        "card_id": 1549775725977,
        "note_id": 1549775724805,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 12253,
        "elapsed_days": 0,
        "elapsed_seconds": 592,
    },
    {
        "card_id": 1549775725978,
        "note_id": 1549775724806,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 1,
        "state": 5,
        "duration": 42842,
        "elapsed_days": 0,
        "elapsed_seconds": 600,
    },
    {
        "card_id": 1549775725978,
        "note_id": 1549775724806,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 5,
        "duration": 4968,
        "elapsed_days": 0,
        "elapsed_seconds": 11,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 6986,
        "elapsed_days": 0,
        "elapsed_seconds": 333,
    },
    {
        "card_id": 1549775725976,
        "note_id": 1549775724804,
        "deck_id": 1707669702331,
        "preset_id": 3366177995109454929,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 8396,
        "elapsed_days": 0,
        "elapsed_seconds": 253,
    },
    {
        "card_id": 1549775725978,
        "note_id": 1549775724806,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 0,
        "rating": 3,
        "state": 4,
        "duration": 14451,
        "elapsed_days": 0,
        "elapsed_seconds": 199,
    },
    {
        "card_id": 1549775725979,
        "note_id": 1549775724807,
        "deck_id": 1707669702331,
        "preset_id": 8169090998413644153,
        "day_offset": 1,
        "rating": 1,
        "state": 2,
        "duration": 25616,
        "elapsed_days": 1,
        "elapsed_seconds": 76039,
    },
]


def _rwkv_review_args(
    review: dict[str, int],
    *,
    is_query: bool,
    card_state: bytes | None,
    note_state: bytes | None,
    deck_state: bytes | None,
    preset_state: bytes | None,
    global_state: bytes | None,
) -> tuple[object, ...]:
    return (
        review["card_id"],
        review["note_id"],
        review["deck_id"],
        review["preset_id"],
        is_query,
        None if is_query else review["rating"],
        None if is_query else review["duration"],
        review["state"],
        review["day_offset"],
        review["elapsed_days"],
        review["elapsed_seconds"],
        None,
        None,
        None,
        None,
        card_state,
        note_state,
        deck_state,
        preset_state,
        global_state,
        True,
    )


def _warm_up_input(review: dict[str, int], *, is_query: bool) -> tuple[object, ...]:
    args = _rwkv_review_args(
        review,
        is_query=is_query,
        card_state=None,
        note_state=None,
        deck_state=None,
        preset_state=None,
        global_state=None,
    )
    return (*args[:15], True)


def _import_rsbridge(root: Path) -> object:
    extension_dir = root / "out/pylib/anki"
    extension_path = next(
        (
            extension_dir / f"_rsbridge{suffix}"
            for suffix in importlib.machinery.EXTENSION_SUFFIXES
            if (extension_dir / f"_rsbridge{suffix}").exists()
        ),
        None,
    )
    if extension_path is None:
        pytest.skip("built _rsbridge extension is unavailable; run `just build` first")

    spec = importlib.util.spec_from_file_location("_rsbridge", extension_path)
    if spec is None or spec.loader is None:
        pytest.skip(f"unable to load _rsbridge from {extension_path}")

    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        pytest.skip(f"unable to import built _rsbridge: {exc}")
    return module


def test_rsbridge_rwkv_queue_scoring_returns_an_exception_for_invalid_state(
    monkeypatch, caplog
) -> None:
    from aqt import rwkv_scheduler
    from aqt.reviewer import Reviewer

    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)
    model_path = root / "qt/aqt/rwkv_inference" / _RWKV_MODEL_FILENAME
    runtime = rsbridge.RwkvInference(
        str(model_path),
        0.9,
        36500,
        state_precision="cards_int4_notes_int8",
        model="sm40",
    )
    answer = _RWKV_REVIEWS[0]

    runtime.warm_up_reviews([_warm_up_input(answer, is_query=False)], False)

    # A damaged state holds a non-finite shift: overwrite the first f16 shift
    # value of the packed card state with NaN (magic, precision byte, layer
    # count, shift count, then the value). The bridge reports it as an
    # exception, not a panic.
    card_state, *other_states = runtime.warm_up_state(
        _warm_up_input(answer, is_query=True)
    )
    damaged = bytearray(card_state)
    offset = len(b"ARWKVMODSTATE2") + 1 + 4 + 4
    damaged[offset : offset + 2] = (0x7E00).to_bytes(2, "little")
    with pytest.raises(Exception, match="non-finite shift") as invalid_state:
        runtime.restore_warm_up_state(
            *_warm_up_input(answer, is_query=True)[:4], bytes(damaged), *other_states
        )

    class Taskman:
        def run_in_background(self, task, on_done, **_kwargs):
            future = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    completed = []
    reviewer = Reviewer.__new__(Reviewer)
    reviewer.card = SimpleNamespace(id=answer["card_id"])
    reviewer.mw = SimpleNamespace(taskman=Taskman())
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_reviewer_queue_order_async_work",
        lambda *_args, **_kwargs: object(),
    )

    def score_with_invalid_state(*_args, **_kwargs):
        raise invalid_state.value

    monkeypatch.setattr(
        rwkv_scheduler,
        "score_reviewer_queue_order_async_work",
        score_with_invalid_state,
    )

    reviewer._prepare_rwkv_queue_order_async(on_finished=completed.append)

    assert completed == [False]
    assert reviewer._rwkv_queue_refresh_in_flight is False
    assert "invalid RWKV compact state: non-finite shift" in caplog.text


def _load_rsbridge_runtime(
    rsbridge: object, root: Path, model_name: str, filename: str, state_precision: str
) -> object:
    """`model+instant` loads the instant-only model beside `model`."""
    folder = root / "qt/aqt/rwkv_inference"
    model, _, instant = model_name.partition("+")
    if not instant:
        return rsbridge.RwkvInference(
            str(folder / filename),
            0.9,
            36500,
            state_precision=state_precision,
            model=model,
        )
    return rsbridge.RwkvInference(
        str(folder / filename),
        0.9,
        36500,
        state_precision=state_precision,
        model=model,
        instant_model_path=str(folder / instant / "weights.f32.bin"),
        instant_model=instant,
    )


@pytest.mark.parametrize(
    "model_name,filename",
    [
        ("sm40", "sm40v2/weights.f32.bin"),
        ("legacy", "RWKV_trained_on_5000_10000.bin"),
        ("sm36", "sm36/weights.f32.bin"),
        ("sm55", "sm55/weights.f32.bin"),
        ("sm56", "sm56/weights.f32.bin"),
        ("sm72", "sm72/weights.f32.bin"),
        ("sm72e20", "sm72e20/weights.f32.bin"),
        ("sm72e25", "sm72e25/weights.f32.bin"),
        ("sm92", "sm92/weights.f32.bin"),
        # The instant-only small model (SM57) alone, and beside the release.
        ("sm57", "sm57/weights.f32.bin"),
        ("sm72e25+sm57", "sm72e25/weights.f32.bin"),
        # The show-time retrain of the release (SM92) beside the release.
        ("sm72e25+sm92", "sm72e25/weights.f32.bin"),
        # The specialized RWKV-Instant model beside the release: the show-time
        # instant-only model, stage 2 (SM98), alone only as instant-only.
        ("sm98", "sm98/weights.f32.bin"),
        ("sm72e25+sm98", "sm72e25/weights.f32.bin"),
        # Tiny's RWKV-Instant model, the smaller instant-only model (SM101, one
        # card layer): alone only as instant-only, and beside the release.
        ("sm101", "sm101/weights.f32.bin"),
        ("sm72e25+sm101", "sm72e25/weights.f32.bin"),
        # Tiny's one model under the opt-out, the Tiny two-head model (SM106,
        # one card layer, both heads): a full model alone.
        ("sm106", "sm106/weights.f32.bin"),
        # The family pairs (SM114): Small's show-time retrain (SM92) beside the
        # Small Instant-Only model (SM98), Tiny's two-head model (SM106)
        # beside the Tiny Instant-Only model (SM101).
        ("sm92+sm98", "sm92/weights.f32.bin"),
        ("sm106+sm101", "sm106/weights.f32.bin"),
        # The Instant-Only models since 2026-11-16, alone (instant-only) and
        # in their family pairs: the longer Small Instant-Only model (SM113)
        # and the longer cool-down for Tiny (SM115, one card layer).
        ("sm113", "sm113/weights.f32.bin"),
        ("sm115", "sm115/weights.f32.bin"),
        ("sm92+sm113", "sm92/weights.f32.bin"),
        ("sm106+sm115", "sm106/weights.f32.bin"),
        # The release candidate's Small and Tiny (2026-11): the show-time
        # two-head cool-down for Small (SM118) and the six-layer Tiny (SM130,
        # arch w64-c1-d2p1u1), alone and in their family pairs.
        ("sm118", "sm118/weights.f32.bin"),
        ("sm130th", "sm130th/weights.f32.bin"),
        ("sm130io", "sm130io/weights.f32.bin"),
        ("sm118+sm113", "sm118/weights.f32.bin"),
        ("sm130th+sm130io", "sm130th/weights.f32.bin"),
        # Instant-Only without session inputs (SM242, SM243).
        ("sm242io", "sm242io/weights.f32.bin"),
        ("sm243io", "sm243io/weights.f32.bin"),
        ("sm118+sm242io", "sm118/weights.f32.bin"),
        ("sm130th+sm243io", "sm130th/weights.f32.bin"),
        # Big's RWKV-Instant model, the show-time instant-only big model
        # (SM99): alone only as instant-only, and beside the show-time big
        # model (SM91s2) on the big engine.
        ("sm99", "sm99/weights.f32.bin"),
        ("legacy+sm99", "RWKV_trained_on_5000_10000.bin"),
    ],
)
def test_rsbridge_loads_selected_model(model_name, filename) -> None:
    root = Path(__file__).resolve().parents[2]
    runtime = _load_rsbridge_runtime(
        _import_rsbridge(root), root, model_name, filename, "f32"
    )
    assert runtime.is_paired() == ("+" in model_name)


# Exercise each checkpoint layout through both ends of the desktop bridge.
@pytest.mark.parametrize(
    "model_name,filename",
    [
        *_SMALL_AND_BIG,
        ("sm130io", "sm130io/weights.f32.bin"),
        ("sm118+sm113", "sm118/weights.f32.bin"),
        ("sm130th+sm130io", "sm130th/weights.f32.bin"),
        ("sm118+sm242io", "sm118/weights.f32.bin"),
        ("sm130th+sm243io", "sm130th/weights.f32.bin"),
        ("legacy+sm99", "RWKV_trained_on_5000_10000.bin"),
    ],
)
@pytest.mark.parametrize("state_precision", _STATE_PRECISIONS)
def test_rsbridge_rwkv_checkpoint_is_readable_and_prunable_by_desktop(
    tmp_path, model_name, filename, state_precision
) -> None:
    from aqt import rwkv_scheduler

    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)
    runtime = _load_rsbridge_runtime(
        rsbridge, root, model_name, filename, state_precision
    )
    reviews = [_warm_up_input(review, is_query=False) for review in _RWKV_REVIEWS[:3]]
    runtime.warm_up_reviews(reviews, False)
    query = _warm_up_input(_RWKV_REVIEWS[3], is_query=True)
    expected = runtime.predict_retrievability_many_from_warm_up([query])
    path = tmp_path / "state.sqlite3"
    encoded_map = rwkv_scheduler._encode_int_map_binary({})

    def checkpoint(parent, full):
        return runtime.write_warm_up_state_checkpoint(
            str(path),
            "generation",
            parent,
            3000,
            len(reviews),
            "a" * 64,
            "replay",
            encoded_map,
            encoded_map,
            encoded_map,
            full,
            True,
        )

    base = checkpoint(None, True)
    orphan = checkpoint(None, True)
    head = checkpoint(base, False)
    runtime.finish_warm_up_state_checkpoints()

    history = rwkv_scheduler._read_rwkv_state_cache_store_segment_history(
        path, "generation", head
    )
    assert history.review_count == len(reviews)
    assert history.last_review_id == 3000
    assert history.history_hash == "a" * 64
    assert history.replay_key == "replay"
    assert rwkv_scheduler._rwkv_state_cache_store_segment_chain(
        path, "generation", head
    ) == [head, base]
    assert rwkv_scheduler._prune_rwkv_state_cache_store(path, "generation", head) == 1
    with pytest.raises(ValueError, match="missing RWKV state-cache segment"):
        rwkv_scheduler._read_rwkv_state_cache_store_segment_history(
            path, "generation", orphan
        )
    restored = _load_rsbridge_runtime(
        rsbridge, root, model_name, filename, state_precision
    )
    restored.restore_warm_up_state_checkpoint(str(path), "generation", head)
    assert restored.predict_retrievability_many_from_warm_up([query]) == expected


@pytest.mark.parametrize("model_name,filename", _SMALL_AND_BIG)
@pytest.mark.parametrize("state_precision", _STATE_PRECISIONS)
def test_rsbridge_rwkv_predictions_survive_state_roundtrips(
    model_name, filename, state_precision
) -> None:
    root = Path(__file__).resolve().parents[2]
    model_path = root / "qt/aqt/rwkv_inference" / filename
    if not model_path.exists():
        pytest.skip(f"RWKV model is unavailable: {model_path}")

    rsbridge = _import_rsbridge(root)
    runtime = rsbridge.RwkvInference(
        str(model_path), 0.9, 36500, state_precision=state_precision, model=model_name
    )
    card_states: dict[int, bytes] = {}
    note_states: dict[int, bytes] = {}
    deck_states: dict[int, bytes] = {}
    preset_states: dict[int, bytes] = {}
    global_state: bytes | None = None

    for index, review in enumerate(_RWKV_REVIEWS):
        card_state = card_states.get(review["card_id"])
        note_state = note_states.get(review["note_id"])
        deck_state = deck_states.get(review["deck_id"])
        preset_state = preset_states.get(review["preset_id"])

        query_output = runtime.review(
            *_rwkv_review_args(
                review,
                is_query=True,
                card_state=card_state,
                note_state=note_state,
                deck_state=deck_state,
                preset_state=preset_state,
                global_state=global_state,
            )
        )
        query_input = _warm_up_input(review, is_query=True)
        resident_output = runtime.predict_retrievability_many_from_warm_up(
            [query_input]
        )
        assert resident_output == pytest.approx([query_output[0]], abs=_RWKV_ABS_TOL)
        if index == 0:
            packed_query = struct.pack("<8sI", b"ARWKVWU2", 1) + struct.pack(
                "<IqqqqBBqqqqqffffB",
                0b1_1110_0111,
                *query_input[:5],
                0,
                0,
                query_input[7],
                query_input[8],
                query_input[9],
                query_input[10],
                0.0,
                0.0,
                0.0,
                0.0,
                query_input[15],
            )
            packed_resident_output = (
                runtime.predict_retrievability_many_from_warm_up_packed(packed_query)
            )
            assert struct.unpack("<f", packed_resident_output) == pytest.approx(
                [query_output[0]], abs=_RWKV_ABS_TOL
            )
        curve_retrievability = query_output[1]
        if review["elapsed_seconds"] >= 0 or review["elapsed_days"] >= 0:
            assert curve_retrievability is not None
            assert 0.0 <= curve_retrievability <= 1.0
        else:
            assert curve_retrievability is None
        button_probabilities = query_output[6]
        assert math.isclose(sum(button_probabilities), 1.0, abs_tol=_RWKV_ABS_TOL)
        assert math.isclose(
            button_probabilities[0],
            1.0 - query_output[0],
            abs_tol=_RWKV_ABS_TOL,
        )

        update_output = runtime.review(
            *_rwkv_review_args(
                review,
                is_query=False,
                card_state=card_state,
                note_state=note_state,
                deck_state=deck_state,
                preset_state=preset_state,
                global_state=global_state,
            )
        )
        card_states[review["card_id"]] = update_output[7]
        note_states[review["note_id"]] = update_output[8]
        deck_states[review["deck_id"]] = update_output[9]
        preset_states[review["preset_id"]] = update_output[10]
        global_state = update_output[11]

    snapshot = runtime.warm_up_snapshot()
    answer_inputs = []
    for ease in (1, 2, 3, 4):
        answer_input = list(query_input)
        answer_input[4] = False
        answer_input[5] = ease
        answer_input[6] = None
        answer_inputs.append(tuple(answer_input))
    snapshot_future = runtime.predict_retrievability_many_after_reviews(
        answer_inputs,
        [query_input],
        snapshot,
    )
    resident_state_before = runtime.cache_state()
    resident_future = runtime.predict_retrievability_many_after_reviews_from_warm_up(
        answer_inputs,
        [query_input],
    )
    assert len(resident_future) == len(snapshot_future)
    for resident_batch, snapshot_batch in zip(
        resident_future,
        snapshot_future,
        strict=True,
    ):
        assert resident_batch == pytest.approx(snapshot_batch, abs=_RWKV_ABS_TOL)
    assert runtime.cache_state() == resident_state_before

    undo_context = runtime.state_for_review(*query_input[:4])
    undo_modules = runtime.warm_up_state(query_input)
    runtime.warm_up_reviews([answer_inputs[2]], False)
    assert runtime.cache_state() != resident_state_before
    runtime.restore_state(undo_context)
    runtime.restore_warm_up_state(*query_input[:4], *undo_modules)
    assert runtime.warm_up_snapshot() == snapshot

    batch_inputs: list[tuple[object, ...]] = []
    batch_expected: list[float] = []
    for review in _RWKV_REVIEWS[-9:]:
        batch_expected.append(
            runtime.review(
                *_rwkv_review_args(
                    review,
                    is_query=True,
                    card_state=card_states.get(review["card_id"]),
                    note_state=note_states.get(review["note_id"]),
                    deck_state=deck_states.get(review["deck_id"]),
                    preset_state=preset_states.get(review["preset_id"]),
                    global_state=global_state,
                )
            )[0]
        )
        batch_inputs.append(_warm_up_input(review, is_query=True))
    assert runtime.predict_retrievability_many_from_warm_up(
        batch_inputs
    ) == pytest.approx(batch_expected, abs=_RWKV_ABS_TOL)

    restored = rsbridge.RwkvInference(
        str(model_path), 0.9, 36500, state_precision=state_precision, model=model_name
    )
    restored.restore_warm_up_snapshot(snapshot)
    restored.restore_cache_state(snapshot[5])
    assert restored.predict_retrievability_many_from_warm_up(
        [query_input]
    ) == pytest.approx(
        runtime.predict_retrievability_many_from_warm_up([query_input]),
        abs=_RWKV_ABS_TOL,
    )


@pytest.mark.parametrize("model_name,filename", _SMALL_AND_BIG)
def test_rsbridge_workload_and_forecast_use_the_warmed_state(
    model_name, filename
) -> None:
    from anki import deck_config_pb2, decks_pb2

    root = Path(__file__).resolve().parents[2]
    runtime = _load_rsbridge_runtime(
        _import_rsbridge(root), root, model_name, filename, "f32"
    )
    runtime.warm_up_reviews(
        [_warm_up_input(review, is_query=False) for review in _RWKV_REVIEWS], False
    )
    query_input = _warm_up_input(_RWKV_REVIEWS[-1], is_query=True)
    snapshot = runtime.warm_up_snapshot()
    workload_inputs = [(*query_input, 4, 2500, 5, 1)]
    workload_settings = (
        70,
        90,
        10,
        5,
        10,
        0,
        False,
        36500,
        0,
        None,
        1,
        (8.0, 8.0, 8.0, 8.0),
        [],
        None,
    )
    simulated = runtime.simulate_workload_from_warm_up(
        workload_inputs, *workload_settings
    )
    assert simulated == runtime.simulate_workload(
        workload_inputs, snapshot, *workload_settings
    )
    # One seed-0 forecast path at 90% retention replays the DR simulation's
    # 90% target: the same answers, review count and cost.
    forecast_inputs = [(workload_inputs[0], None, 7, 0.9, 0, None, (), 0.9)]
    forecast_settings = (
        [(7, 10, 0, 0, 0)],
        5,
        1,
        0,
        9999,
        0,
        False,
        36500,
        0,
        None,
        1,
        False,
        (8.0, 8.0, 8.0, 8.0),
        [],
        None,
    )
    simulated_points = simulated[2]
    paths, days, groups, estimated = runtime.forecast_workload_from_warm_up(
        forecast_inputs, *forecast_settings
    )
    assert paths == 1 and estimated == 0 and len(days) == 5
    point_90 = next(point for point in simulated_points if point[0] == 90)
    assert sum(day[2][0] + day[3][0] for day in days) == point_90[4]
    assert sum(day[5][0] for day in days) == pytest.approx(point_90[3])
    assert groups[0][0] == 7 and len(groups[0][1]) == 5
    # Siblings share the study deck's maximum. Three slots today minus
    # one new card and one completed review leaves one, then two tomorrow.
    deck = decks_pb2.Deck
    parent = deck(id=1, name="Study", normal=deck.Normal(config_id=1, review_limit=2))
    parent.normal.review_limit_today.CopyFrom(deck.Normal.DayLimit(today=100, limit=3))
    parent.common.last_day_studied = 100
    parent.common.new_studied = parent.common.review_studied = 1
    children = [
        deck(id=i, name=f"Study::{i}", normal=deck.Normal(config_id=1)) for i in (7, 8)
    ]
    preset = deck_config_pb2.DeckConfig(id=1)
    preset.config.reviews_per_day = 10
    inputs = [
        ((i, *workload_inputs[0][1:]), 0, 7 + i % 2, 0.9, 0, None, (), 0.9)
        for i in range(1, 7)
    ]
    limited = runtime.forecast_workload_from_warm_up(
        inputs,
        *forecast_settings,
        deck_limits=(
            [d.SerializeToString() for d in [parent, *children]],
            [preset.SerializeToString()],
            100,
        ),
    )
    assert limited[1][0][1][0] == 6
    assert [day[2][0] for day in limited[1][:2]] == [1, 2]
    banded = runtime.forecast_workload_from_warm_up(
        forecast_inputs, forecast_settings[0], 5, 9, *forecast_settings[3:]
    )
    assert banded[0] == 9
    for day in banded[1]:
        # Recall is missing on days without reviews, and memorized by default.
        assert (day[6] is None) == (day[2][5] == 0) and day[7] is None
        for band in filter(None, day[1:]):
            mean, p1, p5, p50, p95, p99 = band
            assert p1 <= p5 <= p50 <= p95 <= p99
            assert p1 <= mean <= p99


def test_rwkv_inference_process_uses_eval_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    torch = pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")

    created: list[FakeRnn] = []

    class FakeRnn:
        def __init__(self, config: object) -> None:
            self.config = config
            self.eval_called = False
            created.append(self)

        def to(self, device: object) -> FakeRnn:
            self.device = device
            return self

        def load_state_dict(self, state_dict: object) -> None:
            self.state_dict = state_dict

        def selective_cast(self, dtype: object) -> FakeRnn:
            self.dtype = dtype
            return self

        def eval(self) -> FakeRnn:
            self.eval_called = True
            return self

    monkeypatch.setattr(process_module, "SrsRWKVRnn", FakeRnn)
    monkeypatch.setattr(process_module.torch, "load", lambda *args, **kwargs: {})

    process = process_module.RwkvInferenceProcess(
        model_path=Path("unused.pth"),
        device=torch.device("cpu"),
        dtype=torch.float32,
    )

    assert process.rnn is created[0]
    assert created[0].eval_called


def test_rwkv_inference_process_keeps_creation_elapsed_out_of_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")
    initial_learning = {
        "state": 0,
        "elapsed_days": 3,
        "elapsed_seconds": 259_200,
    }
    later_learning = {
        "state": 1,
        "elapsed_days": 3,
        "elapsed_seconds": 259_200,
    }

    assert process_module._state_update_row(initial_learning) == {
        "state": 0,
        "elapsed_days": -1,
        "elapsed_seconds": -1,
    }
    assert process_module._state_update_row(later_learning) == later_learning


@pytest.mark.parametrize("duration", [0, -2605])
def test_rwkv_inference_process_treats_untimed_answers_as_unknown_duration(
    monkeypatch: pytest.MonkeyPatch, duration: int
) -> None:
    pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")
    features: list[dict[str, float]] = []

    def run(prepared: dict[str, float], *, skip: bool) -> tuple[None, None]:
        features.append(prepared)
        return None, None

    process = object.__new__(process_module.RwkvInferenceProcess)
    process._add_same = lambda row: {**row, "_raw_day_offset": row["day_offset"]}
    process._run = run
    process.card2elapsed_days_cumulative = {}
    process.card2elapsed_seconds_cumulative = {}
    process.card2first_day_offset = {}
    process.card_set = set()
    process.last_i = {}
    process.last_new_cards = {}
    process.first_day_offset = None
    process.today = -1
    process.i = 0
    answer = {
        "card_id": 1,
        "state": 1,
        "rating": 3,
        "day_offset": 0,
        "elapsed_days": 1,
        "elapsed_seconds": 86_400,
    }

    process.process_row({**answer, "duration": duration})
    process.process_row({**answer, "duration": 1})

    untimed, timed = features
    assert untimed["scaled_duration"] == 0
    assert timed["scaled_duration"] == process_module.scale_duration(1)


def test_rwkv_inference_process_encodes_day_offsets_before_bfloat16_cast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    torch = pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")
    process = object.__new__(process_module.RwkvInferenceProcess)
    process.device = torch.device("cpu")
    process.dtype = torch.bfloat16
    features = torch.zeros(1, dtype=torch.bfloat16)
    row = {
        "day_offset": 7_301,
        "day_offset_first": 7_299,
    }

    encoded = process._add_day_offset_encoding(features, row)

    expected_parts = [features]
    for period in process_module.DAY_OFFSET_ENCODE_PERIODS:
        frequency = 2 * math.pi / period
        for day_offset in (7_301, 7_299):
            day = torch.tensor([day_offset], dtype=torch.float32)
            expected_parts.append(
                torch.cat(
                    (
                        torch.sin(frequency * (day % period)),
                        torch.cos(frequency * (day % period)),
                    )
                ).to(torch.bfloat16)
            )
    assert torch.equal(encoded, torch.cat(expected_parts))


def test_rwkv_inference_process_preserves_large_elapsed_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    torch = pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")
    elapsed_tensors = []

    class FakeRnn:
        def forgetting_curve(self, weights: object, elapsed_seconds: object) -> object:
            elapsed_tensors.append(elapsed_seconds)
            return torch.full((elapsed_seconds.shape[0],), 0.8)

    process = object.__new__(process_module.RwkvInferenceProcess)
    process.device = torch.device("cpu")
    process.dtype = torch.bfloat16
    process.rnn = FakeRnn()
    elapsed_seconds = 15_000 * 86_400
    curve = (
        torch.zeros((1, 128), dtype=torch.bfloat16),
        torch.zeros((1, 128), dtype=torch.bfloat16),
    )

    prediction = process.predict_func(curve, elapsed_seconds)

    assert torch.isfinite(prediction).all()
    assert elapsed_tensors[0].dtype == torch.int64
    assert elapsed_tensors[0].item() == elapsed_seconds


def _big_app_curve_vectors() -> dict[str, object]:
    import gzip
    import json

    path = (
        Path(__file__).resolve().parents[2]
        / "rslib/src/rwkv/testdata/big-app-curve-vectors.json.gz"
    )
    with gzip.open(path, "rt", encoding="utf-8") as file:
        return json.load(file)


def _big_mixture() -> object:
    from functools import partial

    srs_model_rnn = importlib.import_module("rwkv_inference.srs_model_rnn")
    # The model's own `forgetting_curve` (it reads only these three constants).
    return partial(
        srs_model_rnn.SrsRWKVRnn.forgetting_curve,
        SimpleNamespace(s_point_spread=18.5, num_curves=128, s_max=22),
    )


def test_rwkv_inference_process_big_curve_matches_app_curve_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PyTorch runner schedules on the Big app curve (anki-rwkv issue #5,
    reported by mcgrizzz): the trained ahead residual, never rising after
    1 day. Same synthetic vectors as the Rust `predict_curve` test
    (anki-rwkv release/package/big/reference/app_curve.py)."""
    torch = pytest.importorskip("torch")

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "aqt"))
    process_module = importlib.import_module("rwkv_inference.process")
    app_curve = importlib.import_module("rwkv_inference.app_curve")
    vectors = _big_app_curve_vectors()
    grid, first_knot = app_curve.app_curve_grid()
    assert first_knot == vectors["first_knot"]
    assert grid.tolist() == pytest.approx(vectors["grid"], rel=2e-6)

    process = object.__new__(process_module.RwkvInferenceProcess)
    process.device = torch.device("cpu")
    process.dtype = torch.float32
    process.rnn = SimpleNamespace(forgetting_curve=_big_mixture())
    times = vectors["times"]
    worst = 0.0
    changed = 0
    for curve in vectors["curves"]:
        weights = torch.tensor(curve["weights"], dtype=torch.float32).view(1, -1)
        ahead = torch.tensor(curve["ahead"], dtype=torch.float32).view(1, -1)
        after_one_day = []
        for elapsed, app, scored in zip(
            times, curve["app"], curve["scored"], strict=True
        ):
            seconds = int(elapsed) if float(elapsed).is_integer() else elapsed
            predicted = process.predict_func((ahead, weights), seconds)
            assert predicted.shape == (1,)
            value = predicted.item()
            worst = max(worst, abs(value - app))
            if elapsed <= app_curve.DAY_SECONDS:
                assert app == scored
            else:
                after_one_day.append(value)
                changed += app != scored
        # Never rising after 1 day (the float sums of the grid and of a single
        # time may round apart by an ulp).
        rises = [b - a for a, b in zip(after_one_day, after_one_day[1:]) if b > a]
        assert max(rises, default=0.0) <= 1e-7
    # Knots from torch's float32 exp sit up to 1.1e-6 (relative) from the
    # reference's numpy knots.
    assert worst <= 5e-6
    # The synthetic curves are shaped to make the residual rise after 1 day.
    assert changed > 0


def test_rsbridge_rwkv_answer_time_head_is_optional() -> None:
    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)

    def load(filename: str, model: str):
        path = root / "qt/aqt/rwkv_inference" / filename
        return rsbridge.RwkvInference(str(path), 0.9, 36500, model=model)

    def request(review: dict[str, int]) -> tuple[object, ...]:
        args = _rwkv_review_args(
            review,
            is_query=True,
            card_state=None,
            note_state=None,
            deck_state=None,
            preset_state=None,
            global_state=None,
        )
        return (*args[:15], True, *args[15:20])

    with_head = load("sm72e25/weights.f32.bin", "sm72e25")
    without_head = load("sm72e20/weights.f32.bin", "sm72e20")
    assert with_head.has_answer_time_head()
    # The time heads for the family (SM117): every two-head model and the
    # show-time instant-only big model (SM99) alone.
    for filename, model in (
        ("sm92/weights.f32.bin", "sm92"),
        ("sm106/weights.f32.bin", "sm106"),
        ("sm113/weights.f32.bin", "sm113"),
        ("sm115/weights.f32.bin", "sm115"),
        ("sm118/weights.f32.bin", "sm118"),
        ("sm130th/weights.f32.bin", "sm130th"),
        ("sm130io/weights.f32.bin", "sm130io"),
        ("sm242io/weights.f32.bin", "sm242io"),
        ("sm243io/weights.f32.bin", "sm243io"),
        ("RWKV_trained_on_5000_10000.bin", "legacy"),
        ("sm99/weights.f32.bin", "sm99"),
        # The next family (session inputs): heads from SM200.
        ("sm187/weights.f32.bin", "sm187"),
        ("sm188/weights.f32.bin", "sm188"),
        ("sm195th/weights.f32.bin", "sm195th"),
        ("sm197sio/weights.f32.bin", "sm197sio"),
        ("sm197tth/weights.f32.bin", "sm197tth"),
        ("sm189tio/weights.f32.bin", "sm189tio"),
        ("sm205sio/weights.f32.bin", "sm205sio"),
        ("sm204tio/weights.f32.bin", "sm204tio"),
        ("sm209tth/weights.f32.bin", "sm209tth"),
        ("sm217tth/weights.f32.bin", "sm217tth"),
        ("sm217tio/weights.f32.bin", "sm217tio"),
    ):
        assert load(filename, model).has_answer_time_head(), model
    assert not without_head.has_answer_time_head()
    later_day = request(dict(_RWKV_REVIEWS[3], elapsed_days=3, elapsed_seconds=259200))
    same_day = request(dict(_RWKV_REVIEWS[3], elapsed_days=0, elapsed_seconds=600))
    history = [[0.0] * 26]
    ((medians, fast, mixed, buttons),) = with_head.predict_answer_times(
        [later_day], history
    )
    assert all(0.25 < value <= 60 for value in (*medians, mixed))
    assert all(0 <= value <= 1 for value in fast)
    assert abs(sum(buttons) - 1) < 1e-5
    thresholds = [2.0, 3.890878606256521, 4.0, 6.0, 8.0, 10.0, 15.0, 20.0, 30.0]
    (detailed,) = with_head.predict_answer_times_with_thresholds(
        [later_day], history, thresholds
    )
    detailed_medians, detailed_fast, detailed_mixed, detailed_buttons = detailed[:4]
    under, recalibrated = detailed[4:]
    assert recalibrated is None
    assert (detailed_medians, detailed_fast, detailed_mixed, detailed_buttons) == (
        medians,
        fast,
        mixed,
        buttons,
    )
    assert len(under) == len(thresholds)
    assert all(
        abs(actual - expected) < 1e-6
        for actual, expected in zip(under[1], fast, strict=True)
    )
    assert all(
        before[grade] <= after[grade]
        for before, after in zip(under, under[1:], strict=False)
        for grade in range(4)
    )
    assert with_head.predict_answer_times_with_thresholds(
        [same_day], history, thresholds
    ) == [None]
    assert without_head.predict_answer_times_with_thresholds(
        [later_day], history, thresholds
    ) == [None]
    with pytest.raises(Exception, match="thresholds"):
        with_head.predict_answer_times_with_thresholds([later_day], history, [0.4])
    # The answer-time recalibration (SM175): with an identity fit the
    # recalibrated events are the raw joint ones (the instant head's grade
    # probabilities times P(within S | grade)); an off-grid threshold has none.
    assert with_head.answer_time_recalibrator() is not None
    assert without_head.answer_time_recalibrator() is None
    identity = [1.0, 2000.0, 2007.0, 1000.0, 60000.0] + [1.0, 0.0, 1.0, 0.0] * 30
    with_head.set_answer_time_recalibration(identity)
    assert with_head.answer_time_recalibration() == identity
    grid = [2.0, 4.0, 6.0, 8.0, 10.0, 15.0, 20.0, 30.0]
    ((*_, grid_under, within),) = with_head.predict_answer_times_with_thresholds(
        [later_day], history, grid
    )
    assert within is not None and len(within) == len(grid)
    for (recalled, good_or_easy, easy), row in zip(within, grid_under, strict=True):
        assert abs(easy - buttons[3] * row[3]) < 1e-5
        assert abs(good_or_easy - buttons[2] * row[2] - buttons[3] * row[3]) < 1e-5
        assert abs(recalled - sum(buttons[g] * row[g] for g in (1, 2, 3))) < 1e-5
    ((*_, off_grid),) = with_head.predict_answer_times_with_thresholds(
        [later_day], history, thresholds
    )
    assert off_grid is None
    with pytest.raises(Exception, match="recalibration"):
        with_head.set_answer_time_recalibration([1.0])
    with_head.set_answer_time_recalibration(None)
    assert with_head.answer_time_recalibration() is None
    assert with_head.predict_answer_times([same_day], history) == [None]
    assert without_head.predict_answer_times([later_day], history) == [None]
    # The SM117 heads (format 2) also answer a same-day query.
    (same_day_time,) = load("sm92/weights.f32.bin", "sm92").predict_answer_times(
        [same_day], history
    )
    assert same_day_time is not None
    with pytest.raises(Exception, match="26 values"):
        with_head.predict_answer_times([later_day], [[0.0] * 25])


@pytest.mark.parametrize("instant_model", ["sm98", "sm101", "sm92", "sm57"])
def test_rsbridge_rwkv_instant_model_serves_instant_and_release_keeps_curve(
    instant_model: str,
) -> None:
    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)

    def load(model_name: str, filename: str):
        return _load_rsbridge_runtime(rsbridge, root, model_name, filename, "f32")

    release = load("sm72e25", "sm72e25/weights.f32.bin")
    instant = load(instant_model, f"{instant_model}/weights.f32.bin")
    paired = load(f"sm72e25+{instant_model}", "sm72e25/weights.f32.bin")
    assert paired.is_paired() and not release.is_paired() and not instant.is_paired()
    assert paired.has_answer_time_head() and release.has_answer_time_head()
    # Only the instant-only models (SM57, SM98, SM101) have no answer-time head.
    assert instant.has_answer_time_head() == (instant_model == "sm92")
    with pytest.raises(Exception, match="path and a name"):
        rsbridge.RwkvInference(
            str(root / "qt/aqt/rwkv_inference/sm72e25/weights.f32.bin"),
            0.9,
            36500,
            model="sm72e25",
            instant_model="sm57",
        )

    reviews = [_warm_up_input(review, is_query=False) for review in _RWKV_REVIEWS[:3]]
    query = _warm_up_input(
        dict(_RWKV_REVIEWS[3], elapsed_days=3, elapsed_seconds=259200), is_query=True
    )
    for runtime in (release, instant, paired):
        runtime.warm_up_reviews(reviews, False)
    paired_r = paired.predict_retrievability_many_from_warm_up([query])
    assert paired_r == instant.predict_retrievability_many_from_warm_up([query])
    assert paired_r != release.predict_retrievability_many_from_warm_up([query])
    # Snapshots and caches never cross between paired and single runtimes.
    with pytest.raises(Exception):
        release.restore_cache_state(paired.cache_state())
    with pytest.raises(Exception):
        paired.restore_cache_state(release.cache_state())


@pytest.mark.parametrize(
    "two_head,instant_model",
    [
        ("sm118", "sm242io"),
        ("sm130th", "sm243io"),
        ("sm118", "sm113"),
        ("sm130th", "sm130io"),
        ("sm92", "sm113"),
        ("sm106", "sm115"),
        ("sm92", "sm98"),
        ("sm106", "sm101"),
    ],
)
@pytest.mark.parametrize("state_precision", _STATE_PRECISIONS)
def test_rsbridge_rwkv_family_pair_serves_instant_and_two_head_keeps_curve(
    two_head: str, instant_model: str, state_precision: str
) -> None:
    # The release candidate (2026-11): Small pairs the show-time two-head
    # cool-down for Small (SM118) with SM113, Tiny the six-layer Tiny two-head
    # model (SM130) with the six-layer Tiny Instant-Only model (SM130, both
    # with 346-input heads). Earlier pairs, still checked:
    # the family wiring (SM114): Small pairs the show-time retrain (SM92) with
    # the longer Small Instant-Only model (SM113), Tiny the Tiny two-head
    # model (SM106) with the longer cool-down for Tiny (SM115) (until
    # 2026-11-16: SM98 and SM101). The six-layer Tiny pair combines both
    # instant heads (SM170). Other pairs use the Instant-Only model for recall
    # and buttons. The two-head model provides curve recall, intervals and S90.
    # The longer Instant-Only models (SM113, SM115) have
    # their own answer-time head (SM119), the older ones (SM98, SM101) not.
    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)

    def load(model_name: str, filename: str):
        return _load_rsbridge_runtime(
            rsbridge, root, model_name, filename, state_precision
        )

    alone = load(two_head, f"{two_head}/weights.f32.bin")
    instant = load(instant_model, f"{instant_model}/weights.f32.bin")
    paired = load(f"{two_head}+{instant_model}", f"{two_head}/weights.f32.bin")
    assert paired.is_paired() and not alone.is_paired() and not instant.is_paired()
    assert paired.has_answer_time_head() and alone.has_answer_time_head()
    assert instant.has_answer_time_head() == (
        instant_model in ("sm113", "sm115", "sm130io", "sm242io", "sm243io")
    )

    def replay_and_query(runtime) -> tuple[object, ...]:
        """Three answers, then a query 3 days later, through `review` with the
        runtime's own explicit states."""
        cards: dict[int, bytes] = {}
        notes: dict[int, bytes] = {}
        decks: dict[int, bytes] = {}
        presets: dict[int, bytes] = {}
        global_state: bytes | None = None
        reviews = [
            *((review, False) for review in _RWKV_REVIEWS[:3]),
            (dict(_RWKV_REVIEWS[3], elapsed_days=3, elapsed_seconds=259200), True),
        ]
        for review, is_query in reviews:
            output = runtime.review(
                *_rwkv_review_args(
                    review,
                    is_query=is_query,
                    card_state=cards.get(review["card_id"]),
                    note_state=notes.get(review["note_id"]),
                    deck_state=decks.get(review["deck_id"]),
                    preset_state=presets.get(review["preset_id"]),
                    global_state=global_state,
                )
            )
            if not is_query:
                cards[review["card_id"]] = output[7]
                notes[review["note_id"]] = output[8]
                decks[review["deck_id"]] = output[9]
                presets[review["preset_id"]] = output[10]
                global_state = output[11]
        return output

    # Fresh runtimes: the warm-up checks below replay the same answers.
    pair_out = replay_and_query(
        load(f"{two_head}+{instant_model}", f"{two_head}/weights.f32.bin")
    )
    alone_out = replay_and_query(load(two_head, f"{two_head}/weights.f32.bin"))
    instant_out = replay_and_query(
        load(instant_model, f"{instant_model}/weights.f32.bin")
    )
    # Tiny blends both instant heads on the logit.
    instant_weight = {
        ("sm130th", "sm243io"): 0.74,
        ("sm130th", "sm130io"): 0.69,
    }.get((two_head, instant_model))

    def ensemble_recall(instant_recall: float, two_head_recall: float) -> float:
        instant_odds = instant_recall / (1 - instant_recall)
        two_head_odds = two_head_recall / (1 - two_head_recall)
        combined_odds = instant_odds**instant_weight * two_head_odds ** (
            1 - instant_weight
        )
        return combined_odds / (1 + combined_odds)

    if instant_weight is not None:
        expected_recall = ensemble_recall(instant_out[0], alone_out[0])
        assert pair_out[0] == pytest.approx(expected_recall)
        successful_buttons = instant_out[6][1:]
        scale = expected_recall / sum(successful_buttons)
        assert pair_out[6] == pytest.approx(
            (1 - expected_recall, *(p * scale for p in successful_buttons))
        )
    else:
        assert (pair_out[0], pair_out[6]) == (instant_out[0], instant_out[6])
    assert pair_out[1:6] == alone_out[1:6]
    assert pair_out[1] is not None and instant_out[1] is None
    reviews = [_warm_up_input(review, is_query=False) for review in _RWKV_REVIEWS[:3]]
    query = _warm_up_input(
        dict(_RWKV_REVIEWS[3], elapsed_days=3, elapsed_seconds=259200), is_query=True
    )
    for runtime in (alone, instant, paired):
        runtime.warm_up_reviews(reviews, False)
    paired_r = paired.predict_retrievability_many_from_warm_up([query])
    instant_r = instant.predict_retrievability_many_from_warm_up([query])
    alone_r = alone.predict_retrievability_many_from_warm_up([query])
    if instant_weight is not None:
        assert paired_r == pytest.approx([ensemble_recall(instant_r[0], alone_r[0])])
    else:
        assert paired_r == instant_r
        assert paired_r != alone_r
    with pytest.raises(Exception):
        alone.restore_cache_state(paired.cache_state())
    with pytest.raises(Exception):
        paired.restore_cache_state(alone.cache_state())


def test_rsbridge_rwkv_big_pair_serves_sm99_instant_and_big_model_keeps_curve() -> None:
    # The Big pair: the show-time instant-only big model (SM99) gives
    # RWKV-Instant's recall, the show-time big model (SM91s2) the curve.
    root = Path(__file__).resolve().parents[2]
    rsbridge = _import_rsbridge(root)

    def load(model_name: str, filename: str):
        return _load_rsbridge_runtime(rsbridge, root, model_name, filename, "f32")

    release = load("legacy", "RWKV_trained_on_5000_10000.bin")
    instant = load("sm99", "sm99/weights.f32.bin")
    paired = load("legacy+sm99", "RWKV_trained_on_5000_10000.bin")
    assert paired.is_paired() and not release.is_paired() and not instant.is_paired()
    # Both big models have an answer-time head (SM117); the pair answers with
    # the instant model's.
    assert paired.has_answer_time_head() and instant.has_answer_time_head()
    with pytest.raises(Exception):
        # A big model never pairs with a small one.
        rsbridge.RwkvInference(
            str(root / "qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin"),
            0.9,
            36500,
            model="legacy",
            instant_model_path=str(root / "qt/aqt/rwkv_inference/sm98/weights.f32.bin"),
            instant_model="sm98",
        )

    reviews = [_warm_up_input(review, is_query=False) for review in _RWKV_REVIEWS[:3]]
    query = _warm_up_input(
        dict(_RWKV_REVIEWS[3], elapsed_days=3, elapsed_seconds=259200), is_query=True
    )
    for runtime in (release, instant, paired):
        runtime.warm_up_reviews(reviews, False)
    paired_r = paired.predict_retrievability_many_from_warm_up([query])
    assert paired_r == instant.predict_retrievability_many_from_warm_up([query])
    assert paired_r != release.predict_retrievability_many_from_warm_up([query])
    with pytest.raises(Exception):
        release.restore_cache_state(paired.cache_state())
    with pytest.raises(Exception):
        paired.restore_cache_state(release.cache_state())
