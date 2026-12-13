# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from aqt.rwkv_scheduler import (
    RwkvBackendCacheSnapshot,
    RwkvIntervalOverride,
    RwkvReviewerStateSnapshot,
    RwkvReviewIdentity,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewTransition,
)


class _SharedReviewRuntime:
    def __init__(self) -> None:
        self.reviewed: list[tuple[int, int]] = []
        self.queries: list[tuple[int, object | None, object | None]] = []
        self.query_inputs: list[RwkvReviewInput] = []
        self.query_preset_states: list[object | None] = []
        self.answered_inputs: list[RwkvReviewInput] = []
        self.runtime_review_count = 0

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        identity = review_input.identity
        review_count = global_state if isinstance(global_state, int) else 0
        ease = review_input.ease
        if ease is None:
            self.query_inputs.append(review_input)
            self.query_preset_states.append(preset_state)
            self.queries.append((identity.card_id, global_state, deck_state))
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(
                    retrievability=0.45 + review_count * 0.10,
                    interval_overrides=RwkvIntervalOverride(
                        again=2 + review_count,
                        hard=3 + review_count,
                        good=5 + review_count,
                        easy=8 + review_count,
                    ),
                    s90_overrides=RwkvIntervalOverride(
                        again=3 + review_count,
                        hard=4 + review_count,
                        good=6 + review_count,
                        easy=9 + review_count,
                    ),
                ),
            )

        self.answered_inputs.append(review_input)
        self.reviewed.append((identity.card_id, ease))
        self.runtime_review_count += 1
        return RwkvReviewTransition(
            card_state=("card", identity.card_id, ease),
            note_state=("note", identity.note_id, ease),
            deck_state=("deck", identity.deck_id, review_count + 1),
            preset_state=("preset", identity.preset_id, review_count + 1),
            global_state=review_count + 1,
        )

    def snapshot(self, review_input: RwkvReviewInput) -> object:
        return self.runtime_review_count

    def restore(self, state: object | None) -> None:
        self.runtime_review_count = state if isinstance(state, int) else 0


class _CacheRuntime:
    def __init__(self) -> None:
        self.reviewed: list[tuple[int, int]] = []
        self.answered_inputs: list[RwkvReviewInput] = []
        self.restored_cache_states: list[bytes] = []

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        del card_state, note_state, deck_state, preset_state, global_state
        identity = review_input.identity
        ease = review_input.ease
        if ease is None:
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.45)
            )

        self.reviewed.append((identity.card_id, ease))
        self.answered_inputs.append(review_input)
        return RwkvReviewTransition(
            card_state=f"card-{identity.card_id}-{ease}".encode(),
            note_state=f"note-{identity.note_id}-{ease}".encode(),
            deck_state=f"deck-{identity.deck_id}-{ease}".encode(),
            preset_state=f"preset-{identity.preset_id}-{ease}".encode(),
            global_state=f"global-{len(self.reviewed)}".encode(),
        )

    def cache_state(self) -> bytes:
        return b"runtime-cache"

    def restore_cache_state(self, state: bytes) -> None:
        self.restored_cache_states.append(state)


class _ResidentCacheRuntime:
    resident_warm_up_state = True

    def __init__(self) -> None:
        self.card_states: dict[int, bytes] = {}
        self.note_states: dict[int, bytes] = {}
        self.deck_states: dict[int, bytes] = {}
        self.preset_states: dict[int, bytes] = {}
        self.global_state: bytes | None = None
        self.return_snapshot_flags: list[bool] = []
        self.reset_count = 0

    def review(
        self,
        *,
        review_input: RwkvReviewInput,
        card_state: object | None,
        note_state: object | None,
        deck_state: object | None,
        preset_state: object | None,
        global_state: object | None,
    ) -> RwkvReviewTransition:
        del card_state, note_state, deck_state, preset_state, global_state
        identity = review_input.identity
        ease = review_input.ease
        if ease is None:
            return RwkvReviewTransition(
                prediction=RwkvReviewPrediction(retrievability=0.45)
            )

        card = f"card-{identity.card_id}-{ease}".encode()
        note = f"note-{identity.note_id}-{ease}".encode()
        deck = f"deck-{identity.deck_id}-{ease}".encode()
        preset = f"preset-{identity.preset_id}-{ease}".encode()
        global_value = f"global-{len(self.card_states) + 1}".encode()
        self.card_states[identity.card_id] = card
        if identity.note_id is not None:
            self.note_states[identity.note_id] = note
        if identity.deck_id is not None:
            self.deck_states[identity.deck_id] = deck
        if identity.preset_id is not None:
            self.preset_states[identity.preset_id] = preset
        self.global_state = global_value
        return RwkvReviewTransition(
            card_state=card,
            note_state=note,
            deck_state=deck,
            preset_state=preset,
            global_state=global_value,
        )

    def warm_up_reviews(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: object | None = None,
        progress: object | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: object | None = None,
        return_snapshot: bool = True,
    ) -> RwkvBackendCacheSnapshot | None:
        del review_ids, prediction_recorder, progress
        endpoints = set(snapshot_after_reviews)
        for processed, review_input in enumerate(reviews, start=1):
            state = self.warm_up_state(review_input)
            self.review(
                review_input=review_input,
                card_state=state.card_state,
                note_state=state.note_state,
                deck_state=state.deck_state,
                preset_state=state.preset_state,
                global_state=state.global_state,
            )
            if processed in endpoints and callable(snapshot_recorder):
                snapshot_recorder(processed, self.warm_up_snapshot())
        self.return_snapshot_flags.append(return_snapshot)
        return self.warm_up_snapshot() if return_snapshot else None

    def warm_up_state(
        self,
        review_input: RwkvReviewInput,
    ) -> RwkvReviewerStateSnapshot:
        identity = review_input.identity
        return RwkvReviewerStateSnapshot(
            card_state=self.card_states.get(identity.card_id),
            note_state=(
                self.note_states.get(identity.note_id)
                if identity.note_id is not None
                else None
            ),
            deck_state=(
                self.deck_states.get(identity.deck_id)
                if identity.deck_id is not None
                else None
            ),
            preset_state=(
                self.preset_states.get(identity.preset_id)
                if identity.preset_id is not None
                else None
            ),
            global_state=self.global_state,
        )

    def warm_up_snapshot(self) -> RwkvBackendCacheSnapshot:
        return RwkvBackendCacheSnapshot(
            card_states=dict(self.card_states),
            note_states=dict(self.note_states),
            deck_states=dict(self.deck_states),
            preset_states=dict(self.preset_states),
            global_state=self.global_state,
            runtime_state=b"runtime",
        )

    def restore_warm_up_snapshot(self, snapshot: RwkvBackendCacheSnapshot) -> None:
        self.card_states = dict(snapshot.card_states)
        self.note_states = dict(snapshot.note_states)
        self.deck_states = dict(snapshot.deck_states)
        self.preset_states = dict(snapshot.preset_states)
        self.global_state = snapshot.global_state

    def restore_warm_up_state(
        self,
        identity: RwkvReviewIdentity,
        snapshot: RwkvReviewerStateSnapshot,
    ) -> None:
        _set_or_remove_test_state(
            self.card_states,
            identity.card_id,
            snapshot.card_state,
        )
        _set_or_remove_test_state(
            self.note_states, identity.note_id, snapshot.note_state
        )
        _set_or_remove_test_state(
            self.deck_states, identity.deck_id, snapshot.deck_state
        )
        _set_or_remove_test_state(
            self.preset_states,
            identity.preset_id,
            snapshot.preset_state,
        )
        self.global_state = cast(bytes | None, snapshot.global_state)

    def reset_warm_up_state(self) -> None:
        self.reset_count += 1
        self.card_states.clear()
        self.note_states.clear()
        self.deck_states.clear()
        self.preset_states.clear()
        self.global_state = None

    def cache_state(self) -> bytes:
        return b"runtime"

    def restore_cache_state(self, state: bytes) -> None:
        assert state == b"runtime"


class _StashingResidentCacheRuntime(_ResidentCacheRuntime):
    def __init__(self) -> None:
        super().__init__()
        self.stashed: tuple[object, ...] | None = None
        self.stash_count = 0
        self.snapshot_count = 0

    def warm_up_snapshot(self) -> RwkvBackendCacheSnapshot:
        self.snapshot_count += 1
        return super().warm_up_snapshot()

    def supports_warm_up_state_stash(self) -> bool:
        return True

    def stash_warm_up_state(self) -> None:
        assert self.stashed is None
        self.stash_count += 1
        self.stashed = (
            self.card_states,
            self.note_states,
            self.deck_states,
            self.preset_states,
            self.global_state,
        )
        self.card_states = {}
        self.note_states = {}
        self.deck_states = {}
        self.preset_states = {}
        self.global_state = None

    def restore_stashed_warm_up_state(self) -> None:
        assert self.stashed is not None
        (
            self.card_states,
            self.note_states,
            self.deck_states,
            self.preset_states,
            self.global_state,
        ) = cast(Any, self.stashed)
        self.stashed = None

    def discard_stashed_warm_up_state(self) -> None:
        self.stashed = None


class _FailingReplayStashingRuntime(_StashingResidentCacheRuntime):
    fail_replays = False

    def warm_up_reviews(
        self,
        reviews: Sequence[RwkvReviewInput],
        *,
        review_ids: Sequence[int] | None = None,
        prediction_recorder: object | None = None,
        progress: object | None = None,
        snapshot_after_reviews: Sequence[int] = (),
        snapshot_recorder: object | None = None,
        return_snapshot: bool = True,
    ) -> RwkvBackendCacheSnapshot | None:
        if self.fail_replays:
            # Leave partial replay state behind, as a real failure would.
            self.card_states[999] = b"partial-replay"
            raise RuntimeError("replay failed")
        return super().warm_up_reviews(
            reviews,
            review_ids=review_ids,
            prediction_recorder=prediction_recorder,
            progress=progress,
            snapshot_after_reviews=snapshot_after_reviews,
            snapshot_recorder=snapshot_recorder,
            return_snapshot=return_snapshot,
        )


class _FailingResetStashingRuntime(_StashingResidentCacheRuntime):
    fail_resets = False

    def reset_warm_up_state(self) -> None:
        if self.fail_resets:
            raise RuntimeError("reset failed")
        super().reset_warm_up_state()


class _SpillingResidentCacheRuntime(_FailingReplayStashingRuntime):
    fail_spills = False
    fail_restores = False

    def __init__(self) -> None:
        super().__init__()
        self.spill_path: Path | None = None

    def supports_warm_up_state_spill(self) -> bool:
        return True

    def stash_warm_up_state_to_file(self, path: str) -> None:
        if self.fail_spills:
            raise OSError("spill failed")
        target = Path(path)
        assert not target.exists()
        target.write_bytes(b"resident-state")
        self.stash_warm_up_state()
        self.spill_path = target

    def restore_stashed_warm_up_state(self) -> None:
        if self.fail_restores:
            raise RuntimeError("restore failed")
        if self.spill_path is not None:
            assert self.spill_path.read_bytes() == b"resident-state"
        super().restore_stashed_warm_up_state()
        if self.spill_path is not None:
            self.spill_path.unlink()

    def discard_stashed_warm_up_state(self) -> None:
        super().discard_stashed_warm_up_state()
        if self.spill_path is not None:
            self.spill_path.unlink(missing_ok=True)


def _set_or_remove_test_state(
    states: dict[int, bytes],
    identity: int | None,
    state: object | None,
) -> None:
    if identity is None:
        return
    if isinstance(state, bytes):
        states[identity] = state
    else:
        states.pop(identity, None)


class _UndoCounter:
    def __init__(self, reviewer: SimpleNamespace) -> None:
        self.value = 0
        reviewer.mw.col.undo_status = self.undo_status

    def set(self, value: int) -> None:
        self.value = value

    def undo_status(self) -> SimpleNamespace:
        return SimpleNamespace(last_step=self.value)


def _undo_result(*, counter: int, next_counter: int) -> SimpleNamespace:
    return SimpleNamespace(
        counter=counter,
        new_status=SimpleNamespace(last_step=next_counter),
    )
