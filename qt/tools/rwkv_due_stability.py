# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Check that RWKV-Instant due counts stay stable on a copied backup.

Replays the recorded history to several recent moments. At each one, it waits
without answering, then gives one or ten answers, and measures how far the
predicted recall of the other cards moves. See docs/rwkv-due-stability.MD.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, median
from types import SimpleNamespace
from typing import Any

from anki import _rsbridge, scheduler_pb2
from anki._backend import RustBackend
from anki.collection import Collection
from anki.decks import DeckId
from aqt import rwkv_scheduler as scheduler
from aqt.rwkv_history import NativeReviewInputs
from aqt.rwkv_model import (
    RWKV_BIG_INSTANT_MODEL_SM99,
    RWKV_MODEL_FILES,
    RWKV_SMALL_INSTANT_MODEL_SM113,
    RWKV_TINY_INSTANT_MODEL_SM130,
)
from aqt.rwkv_native_codec import _packed_warm_up_reviews
from aqt.rwkv_precision import RWKV_STATE_PRECISION_DEFAULT
from aqt.rwkv_types import RwkvReviewIdentity, RwkvReviewInput

Review = scheduler_pb2.RwkvHistoricalReviewInputsResponse.Review
State = scheduler.RwkvReviewState

SHIPPED_MODELS = (
    RWKV_BIG_INSTANT_MODEL_SM99,
    RWKV_SMALL_INSTANT_MODEL_SM113,
    RWKV_TINY_INSTANT_MODEL_SM130,
)
WAITS = (0, 2, 5, 10, 30, 60, 300, 600)
# Synthetic answers come this long after the last recorded one.
ANSWER_DELAY_MILLIS = 10_000
WARM_UP_CHUNK = 20_000
GRADES = {"again": 1, "good": 3}
BATCH = 10


@dataclass(frozen=True)
class Limits:
    """The largest accepted change, in points of recall or percent of cards."""

    idle_recall: float
    idle_due: float
    answer_recall: float
    answer_due: float


# Set from the shipped models on one collection: see docs/rwkv-due-stability.MD.
LIMITS = Limits(idle_recall=0.5, idle_due=1.0, answer_recall=4.0, answer_due=15.0)


@dataclass(frozen=True)
class Scores:
    recall: float
    due: int


def spread(values: Iterable[float]) -> float:
    values = list(values)
    return max(values) - min(values)


class Replay:
    """A model's state after part of the history, and each card's last answer."""

    def __init__(self, inference: Any, targets: Mapping[int, float]) -> None:
        self.inference = inference
        # Target retention of each card to score.
        self.targets = targets
        self.last: dict[int, Any] = {}

    def apply(self, rows: Sequence[Any]) -> None:
        self.inference.warm_up_reviews_packed(
            _packed_warm_up_reviews(NativeReviewInputs(rows)), False
        )
        self.last.update((row.card_id, row) for row in rows)

    def pool(self) -> list[int]:
        return [card for card in self.last if card in self.targets]

    def recalls(self, cards: Sequence[int], now: int, day: int) -> array[float]:
        """Predicted recall of cards shown at `now`, in Unix milliseconds."""
        queries = [self._query(self.last[card], now, day) for card in cards]
        values = array("f")
        values.frombytes(
            self.inference.predict_retrievability_many_from_warm_up_packed(
                _packed_warm_up_reviews(queries)
            )
        )
        if len(values) != len(cards) or not all(0 <= value <= 1 for value in values):
            raise ValueError("invalid RWKV probability")
        return values

    def score(self, cards: Sequence[int], now: int, day: int) -> Scores:
        recalls = self.recalls(cards, now, day)
        return Scores(
            fmean(recalls),
            sum(recall <= self.targets[card] for card, recall in zip(cards, recalls)),
        )

    def after(self, answers: Sequence[Any], measure: Callable[[], Scores]) -> Scores:
        """Measure with these extra answers, then restore the state before them."""
        identities = [
            (answer.card_id, answer.note_id, answer.deck_id, answer.preset_id)
            for answer in answers
        ]
        features = self.inference.cache_state()
        # Only the identity is read; the rest completes the bridge's row.
        unused = (True, *[None] * 10, True)
        states = [
            self.inference.warm_up_state((*identity, *unused))
            for identity in identities
        ]
        self.inference.warm_up_reviews_packed(
            _packed_warm_up_reviews(NativeReviewInputs(answers)), False
        )
        try:
            return measure()
        finally:
            for identity, state in zip(identities, states):
                self.inference.restore_warm_up_state(*identity, *state)
            self.inference.restore_cache_state(features)

    def _query(self, last: Any, now: int, day: int) -> RwkvReviewInput:
        return RwkvReviewInput(
            identity=RwkvReviewIdentity(
                last.card_id, last.note_id, last.deck_id, last.preset_id
            ),
            is_query=True,
            ease=None,
            duration_millis=None,
            card_type=int(State.REVIEW),
            card_queue=None,
            card_due=None,
            interval_days=None,
            ease_factor=None,
            reps=None,
            lapses=None,
            day_offset=day,
            current_state_kind=None,
            current_normal_state_kind=None,
            current_elapsed_days=day - last.day_offset,
            current_elapsed_seconds=max(0, now // 1000 - last.review_id // 1000),
            show_millis=now,
        )


def new_card_answer(last: Any, unused_id: int, ease: int, millis: int) -> Any:
    """The first answer of an unseen card, in the deck of the last answer."""
    now = last.review_id + ANSWER_DELAY_MILLIS
    return Review(
        review_id=now,
        card_id=unused_id,
        note_id=unused_id,
        deck_id=last.deck_id,
        preset_id=last.preset_id,
        ease=ease,
        duration_millis=millis,
        card_type=int(State.LEARN_START),
        day_offset=last.day_offset,
        elapsed_days=-1,
        elapsed_seconds=-1,
        show_millis=now - millis,
    )


def review_answer(last: Any, previous: Any, ease: int, millis: int) -> Any:
    """Another answer of an already studied card."""
    now = last.review_id + ANSWER_DELAY_MILLIS
    return Review(
        review_id=now,
        card_id=previous.card_id,
        note_id=previous.note_id,
        deck_id=previous.deck_id,
        preset_id=previous.preset_id,
        ease=ease,
        duration_millis=millis,
        card_type=int(State.REVIEW),
        day_offset=last.day_offset,
        elapsed_days=last.day_offset - previous.day_offset,
        elapsed_seconds=max(0, now // 1000 - previous.review_id // 1000),
        show_millis=now - millis,
    )


def measure_point(
    replay: Replay, last: Any, unused_id: int, millis: int, waits: Sequence[int]
) -> dict[str, Any]:
    """Measure waiting and answering from the moment `last` was answered."""
    day = last.day_offset
    cards = replay.pool()
    idle = [replay.score(cards, last.review_id + wait * 1000, day) for wait in waits]

    # Answer the review closest to its target, as RWKV-Instant would.
    now = last.review_id + ANSWER_DELAY_MILLIS
    recalls = replay.recalls(cards, now, day)
    answered, _ = min(
        (
            (card, abs(recall - replay.targets[card]))
            for card, recall in zip(cards, recalls)
            if replay.last[card].day_offset != day
        ),
        key=lambda pair: (pair[1], pair[0]),
    )
    others = [card for card in cards if card != answered]
    before = replay.score(others, now, day)
    changes = {}
    for grade, ease in GRADES.items():
        for timing, duration in (("timed", millis), ("grade-now", 0)):
            new = [
                new_card_answer(last, unused_id + index, ease, duration)
                for index in range(BATCH)
            ]
            review = review_answer(last, replay.last[answered], ease, duration)
            for name, answers in (
                (f"1 {timing} {grade}, new", new[:1]),
                (f"1 {timing} {grade}, review", [review]),
                (f"{BATCH} {timing} {grade}, new", new),
            ):
                after = replay.after(answers, lambda: replay.score(others, now, day))
                changes[name] = {
                    "answers": len(answers),
                    "timed": duration > 0,
                    "recall": 100 * (after.recall - before.recall),
                    "due": after.due - before.due,
                }
    if replay.score(others, now, day) != before:
        raise ValueError("the RWKV state was not restored after a synthetic answer")
    return {
        "cards": len(cards),
        "recall": [100 * scores.recall for scores in idle],
        "due": [scores.due for scores in idle],
        "changes": changes,
    }


def summarize(points: Sequence[dict[str, Any]]) -> dict[str, float]:
    """The largest change at any moment, in recall points and percent of cards."""

    def largest(selected: Callable[[dict[str, Any]], bool]) -> tuple[float, float]:
        changes = [
            (abs(change["recall"]), 100 * abs(change["due"]) / point["cards"])
            for point in points
            for change in point["changes"].values()
            if selected(change)
        ]
        return max(recall for recall, _ in changes), max(due for _, due in changes)

    answer = largest(lambda change: change["answers"] == 1)
    timed = largest(lambda change: change["answers"] > 1 and change["timed"])
    grade_now = largest(lambda change: change["answers"] > 1 and not change["timed"])
    return {
        "idle_recall": max(spread(point["recall"]) for point in points),
        "idle_due": max(
            100 * spread(point["due"]) / point["cards"] for point in points
        ),
        "answer_recall": answer[0],
        "answer_due": answer[1],
        "timed_batch_recall": timed[0],
        "timed_batch_due": timed[1],
        "grade_now_batch_recall": grade_now[0],
        "grade_now_batch_due": grade_now[1],
    }


def failures(summary: Mapping[str, float], limits: Limits) -> list[str]:
    return [name for name, limit in vars(limits).items() if summary[name] > limit]


def moments(
    rows: Sequence[Any], cards: Iterable[int], days: int, count: int
) -> list[int]:
    """Indexes of `count` answers spread over the last `days`."""
    cards = set(cards)
    start = rows[-1].day_offset - days
    recent = [
        index
        for index, row in enumerate(rows)
        if row.day_offset > start and row.card_id in cards
    ]
    if len(recent) < count:
        raise ValueError("not enough recent answers in the selected cards")
    return [recent[(index + 1) * len(recent) // count - 1] for index in range(count)]


def check_model(
    inference: Any,
    rows: Sequence[Any],
    targets: Mapping[int, float],
    indexes: Sequence[int],
    waits: Sequence[int],
) -> list[dict[str, Any]]:
    replay = Replay(inference, targets)
    recent = [row.duration_millis for row in rows[-10_000:] if row.duration_millis > 0]
    millis = round(median(recent))
    unused_id = max(max(row.card_id, row.note_id) for row in rows) + 1
    points = []
    applied = 0
    for index in indexes:
        while applied <= index:
            chunk = min(applied + WARM_UP_CHUNK, index + 1)
            replay.apply(rows[applied:chunk])
            applied = chunk
        points.append(measure_point(replay, rows[index], unused_id, millis, waits))
    return points


def load_targets(col: Collection, deck: str | None, target: float | None) -> dict:
    """The desired retention of each review card that isn't suspended."""
    if deck is None:
        decks = [DeckId(entry.id) for entry in col.decks.all_names_and_ids()]
    else:
        deck_id = col.decks.id_for_name(deck)
        if deck_id is None:
            raise ValueError(f"unknown deck {deck!r}")
        decks = col.decks.deck_and_child_ids(deck_id)
    targets = {}
    for did in decks:
        entry = col._backend.get_deck(did)
        if entry.HasField("filtered"):
            continue
        config = col._backend.get_deck_config(entry.normal.config_id).config
        retention = target or (
            entry.normal.desired_retention
            if entry.normal.HasField("desired_retention")
            else config.desired_retention
        )
        for card in col.db.list(
            "select id from cards where type = 2 and queue != -1 "
            "and (case odid when 0 then did else odid end) = ?",
            did,
        ):
            targets[card] = retention
    return targets


def report(result: Mapping[str, Any]) -> str:
    waits = result["waits"]
    lines = []
    for model, entry in result["models"].items():
        points = entry["points"]
        summary = entry["summary"]
        lines += [
            f"{model}: {'FAIL ' + ', '.join(entry['failed']) if entry['failed'] else 'ok'}",
            "  wait (s)      " + "".join(f"{wait:>9}" for wait in waits),
            "  mean recall % "
            + "".join(
                f"{fmean(point['recall'][index] for point in points):>9.2f}"
                for index in range(len(waits))
            ),
            "  mean due      "
            + "".join(
                f"{fmean(point['due'][index] for point in points):>9.0f}"
                for index in range(len(waits))
            ),
            f"  {'after answering':<28}{'recall':>10}{'due':>8}",
        ]
        for name in points[0]["changes"]:
            changes = [point["changes"][name] for point in points]
            lines.append(
                f"  {name:<28}{fmean(c['recall'] for c in changes):>+8.2f}pp"
                f"{fmean(c['due'] for c in changes):>+8.0f}"
            )
        lines += [
            "  worst moment  "
            + ", ".join(f"{name} {value:.2f}" for name, value in summary.items()),
            "",
        ]
    return "\n".join(lines).rstrip()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-copy", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="also save the result as JSON")
    parser.add_argument("--deck", help="full deck name; default: every deck")
    parser.add_argument(
        "--target", type=float, help="retention for every card; default: the presets'"
    )
    parser.add_argument(
        "--models",
        nargs="+",
        choices=sorted(RWKV_MODEL_FILES),
        default=SHIPPED_MODELS,
        metavar="KEY",
        help="model keys; default: the shipped Instant-Only models",
    )
    parser.add_argument("--points", type=int, default=6, help="moments to measure")
    parser.add_argument("--days", type=int, default=30, help="recent days they cover")
    args = parser.parse_args()
    if min(args.points, args.days) < 1:
        parser.error("--points and --days must be positive")
    if args.target is not None and not 0 < args.target < 1:
        parser.error("--target must be between 0 and 1")
    if args.backup_copy.suffix != ".colpkg":
        parser.error("supply a copied .colpkg backup")
    return args


def check(col: Collection, args: argparse.Namespace) -> dict[str, Any]:
    history = scheduler._historical_rwkv_review_inputs(
        SimpleNamespace(mw=SimpleNamespace(col=col)), native_replay=True
    )
    if not isinstance(history.reviews, NativeReviewInputs) or not history.reviews:
        raise ValueError("the check requires canonical native review history")
    rows = list(history.reviews.rows)
    targets = load_targets(col, args.deck, args.target)
    indexes = moments(rows, targets, args.days, args.points)
    models = {}
    for key in args.models:
        path = scheduler._embedded_rwkv_model_file(key)
        if path is None:
            raise ValueError(f"missing bundled model {key!r}")
        print(f"checking {key}", file=sys.stderr, flush=True)
        inference = getattr(_rsbridge, "RwkvInference")(
            str(path), 0.9, 36500, RWKV_STATE_PRECISION_DEFAULT, key
        )
        points = check_model(inference, rows, targets, indexes, WAITS)
        summary = summarize(points)
        models[key] = {
            "weights_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "summary": summary,
            "failed": failures(summary, LIMITS),
            "points": points,
        }
    return {
        "backup_sha256": hashlib.sha256(args.backup_copy.read_bytes()).hexdigest(),
        "state_precision": RWKV_STATE_PRECISION_DEFAULT,
        "reviews": len(rows),
        "waits": WAITS,
        "limits": vars(LIMITS),
        "models": models,
    }


def main() -> int:
    args = parse_args()
    with tempfile.TemporaryDirectory(prefix="rwkv-due-stability-") as directory:
        root = Path(directory)
        collection = root / "collection.anki2"
        RustBackend(langs=["en"]).import_collection_package(
            col_path=str(collection),
            backup_path=str(args.backup_copy.resolve(strict=True)),
            media_folder=str(root / "collection.media"),
            media_db=str(root / "collection.media.db2"),
        )
        col = Collection(str(collection))
        try:
            result = check(col, args)
        finally:
            col.close()
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(report(result))
    return int(any(entry["failed"] for entry in result["models"].values()))


if __name__ == "__main__":
    sys.exit(main())
