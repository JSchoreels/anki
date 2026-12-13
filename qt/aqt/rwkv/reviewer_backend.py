# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

"""Adapt a stateful inference runtime to the reviewer backend protocol."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace

from aqt import rwkv_trace
from aqt.rwkv import common, constants, scheduling_states
from aqt.rwkv.common import logger
from aqt.rwkv_answer_time import RwkvAnswerTimePrediction
from aqt.rwkv_backend import RwkvBackendState, _append_bounded
from aqt.rwkv_recall import _valid_probability
from aqt.rwkv_types import (
    RwkvCachedReviewPredictions,
    RwkvReviewCandidate,
    RwkvReviewerPrediction,
    RwkvReviewInput,
    RwkvReviewPrediction,
    RwkvReviewPredictionRequest,
    RwkvReviewPredictionRequestByIndex,
    RwkvReviewRollbackBatch,
    RwkvReviewRollbackEntry,
    _rwkv_state_update_input,
)


class RwkvStatefulReviewerBackend(RwkvBackendState):
    """Adapt live reviewer and card objects to the runtime's review inputs."""

    def predict_review(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = scheduling_states.rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        cached, prediction = self._cached_prediction(review_input)
        if cached:
            logger.debug(
                "RWKV stateful prediction cache hit: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        request = self._prediction_request(identity, review_input)
        prediction = self._runtime.review(
            review_input=request.review_input,
            card_state=request.card_state,
            note_state=request.note_state,
            deck_state=request.deck_state,
            preset_state=request.preset_state,
            global_state=request.global_state,
        ).prediction
        self._cache_prediction(review_input, prediction)
        self._cache_curve_prediction(review_input, prediction)
        return prediction

    def predict_review_curve(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = scheduling_states.rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        cached, prediction = self._cached_curve_prediction(review_input)
        if cached:
            self._restored_curve_predictions.pop(identity.card_id, None)
            logger.debug(
                "RWKV stateful curve prediction cache hit: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        if identity.card_id in self._restored_curve_predictions:
            prediction = self._restored_curve_predictions.pop(identity.card_id)
            self._cache_prediction(review_input, prediction)
            self._cache_curve_prediction(review_input, prediction)
            logger.debug(
                "RWKV stateful rollback curve prediction reused: card_id=%s runtime=%s",
                identity.card_id,
                type(self._runtime).__name__,
            )
            return prediction

        return self.predict_review_uncached(reviewer=reviewer, card=card)

    def predict_review_uncached(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = scheduling_states.rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        request = self._prediction_request(identity, review_input)
        prediction = self.predict_review_requests_uncached([request])[0]
        self._cache_prediction(review_input, prediction)
        self._cache_curve_prediction(review_input, prediction)
        return prediction

    def predict_review_retrievability(
        self,
        *,
        reviewer: object,
        card: object,
    ) -> RwkvReviewPrediction | None:
        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return None

        review_input = scheduling_states.rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=None,
        )
        request = self._prediction_request(identity, review_input)
        return self.predict_retrievability_requests_uncached([request])[0]

    def predict_reviews(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> Sequence[RwkvReviewPrediction | None]:
        start = time.monotonic()
        predictions: list[RwkvReviewPrediction | None] = [None] * len(candidates)
        requests_by_index: list[tuple[int, RwkvReviewPredictionRequest]] = []
        cache_hits = 0

        for index, candidate in enumerate(candidates):
            identity = scheduling_states.rwkv_review_identity(
                candidate.reviewer, candidate.card
            )
            if identity is None:
                continue

            review_input = scheduling_states.rwkv_review_input(
                reviewer=candidate.reviewer,
                card=candidate.card,
                identity=identity,
                ease=None,
            )
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[index] = prediction
                continue

            requests_by_index.append(
                (index, self._prediction_request(identity, review_input))
            )

        if not requests_by_index:
            if cache_hits:
                logger.debug(
                    "RWKV stateful batch predicted from cache: candidates=%s "
                    "cache_hits=%s runtime=%s elapsed_ms=%.1f",
                    len(candidates),
                    cache_hits,
                    type(self._runtime).__name__,
                    (time.monotonic() - start) * 1000,
                )
            return predictions

        request_elapsed_ms = (time.monotonic() - start) * 1000
        predict_many = getattr(self._runtime, "predict_many", None)
        if callable(predict_many):
            predict_start = time.monotonic()
            logger.debug(
                "RWKV stateful batch predict_many started: candidates=%s requests=%s "
                "cache_hits=%s runtime=%s build_elapsed_ms=%.1f",
                len(candidates),
                len(requests_by_index),
                cache_hits,
                type(self._runtime).__name__,
                request_elapsed_ms,
            )
            batch_predictions = predict_many(
                [request for _, request in requests_by_index]
            )
            predict_elapsed_ms = (time.monotonic() - predict_start) * 1000
            if len(batch_predictions) != len(requests_by_index):
                raise ValueError("RWKV batch prediction count mismatch")

            for (index, request), prediction in zip(
                requests_by_index,
                batch_predictions,
                strict=True,
            ):
                predictions[index] = prediction
                self._cache_prediction(request.review_input, prediction)
                self._cache_curve_prediction(request.review_input, prediction)
            logger.debug(
                "RWKV stateful batch predicted: candidates=%s requests=%s "
                "cache_hits=%s runtime=%s build_elapsed_ms=%.1f "
                "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
                len(candidates),
                len(requests_by_index),
                cache_hits,
                type(self._runtime).__name__,
                request_elapsed_ms,
                predict_elapsed_ms,
                (time.monotonic() - start) * 1000,
            )
            return predictions

        predict_start = time.monotonic()
        for index, request in requests_by_index:
            predictions[index] = self._runtime.review(
                review_input=request.review_input,
                card_state=request.card_state,
                note_state=request.note_state,
                deck_state=request.deck_state,
                preset_state=request.preset_state,
                global_state=request.global_state,
            ).prediction
            self._cache_prediction(request.review_input, predictions[index])
            self._cache_curve_prediction(request.review_input, predictions[index])
        logger.debug(
            "RWKV stateful batch predicted via per-card fallback: candidates=%s "
            "requests=%s cache_hits=%s runtime=%s build_elapsed_ms=%.1f "
            "predict_elapsed_ms=%.1f elapsed_ms=%.1f",
            len(candidates),
            len(requests_by_index),
            cache_hits,
            type(self._runtime).__name__,
            request_elapsed_ms,
            (time.monotonic() - predict_start) * 1000,
            (time.monotonic() - start) * 1000,
        )

        return predictions

    def cached_review_predictions(
        self,
        candidates: Sequence[RwkvReviewCandidate],
    ) -> RwkvCachedReviewPredictions:
        start = time.monotonic()
        predictions: list[RwkvReviewPrediction | None] = [None] * len(candidates)
        requests_by_index: list[RwkvReviewPredictionRequestByIndex] = []
        cache_hits = 0

        for index, candidate in enumerate(candidates):
            identity = scheduling_states.rwkv_review_identity(
                candidate.reviewer, candidate.card
            )
            if identity is None:
                continue

            review_input = scheduling_states.rwkv_review_input(
                reviewer=candidate.reviewer,
                card=candidate.card,
                identity=identity,
                ease=None,
            )
            cached, prediction = self._cached_prediction(review_input)
            if cached:
                cache_hits += 1
                predictions[index] = prediction
            else:
                requests_by_index.append(
                    (index, self._prediction_request(identity, review_input))
                )

        if cache_hits:
            logger.debug(
                "RWKV stateful prediction cache split: candidates=%s cache_hits=%s "
                "misses=%s runtime=%s elapsed_ms=%.1f",
                len(candidates),
                cache_hits,
                len(requests_by_index),
                type(self._runtime).__name__,
                (time.monotonic() - start) * 1000,
            )

        return predictions, requests_by_index, cache_hits

    def review_answered(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> None:
        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return

        review_input = _rwkv_state_update_input(
            scheduling_states.rwkv_review_input(
                reviewer=reviewer,
                card=card,
                identity=identity,
                ease=ease,
            )
        )
        gen_before = self._state_generation
        frame = self._apply_answered_review_input(review_input)
        undo_counter = common._current_undo_counter(reviewer)
        self._save_rollback_frame(
            reviewer,
            frame,
        )
        rwkv_trace.annotate(
            gen_before=gen_before,
            gen_after=self._state_generation,
            undo_counter=undo_counter,
            rollback_frame_saved=undo_counter is not None,
        )

    def answered_review_retrievability(
        self,
        *,
        reviewer: object,
        card: object,
        ease: int,
    ) -> float | None:
        """Pre-answer retrievability, queried as historical replay records it.

        Call before `review_answered()` applies the same answer.
        """

        identity = scheduling_states.rwkv_review_identity(reviewer, card)
        if identity is None:
            return None
        review_input = scheduling_states.rwkv_review_input(
            reviewer=reviewer,
            card=card,
            identity=identity,
            ease=ease,
        )
        if review_input.ease is None:
            return None
        state = self._review_state_snapshot(review_input.identity, review_input)
        transition = self._runtime.review(
            review_input=replace(
                review_input,
                is_query=True,
                ease=None,
                duration_millis=None,
            ),
            card_state=state.card_state,
            note_state=state.note_state,
            deck_state=state.deck_state,
            preset_state=state.preset_state,
            global_state=state.global_state,
        )
        retrievability = getattr(
            getattr(transition, "prediction", None),
            "retrievability",
            None,
        )
        return float(retrievability) if _valid_probability(retrievability) else None

    def review_inputs_answered(
        self,
        reviewer: object,
        review_inputs: Sequence[RwkvReviewInput],
    ) -> None:
        frames = tuple(
            self._apply_answered_review_input(review_input)
            for review_input in review_inputs
            if review_input.ease is not None
        )
        if frames:
            self._save_rollback_frame(
                reviewer,
                RwkvReviewRollbackBatch(counter=0, frames=frames),
            )

    def _save_rollback_frame(
        self,
        reviewer: object,
        frame: RwkvReviewRollbackEntry,
    ) -> None:
        self._redo_frames.clear()
        counter = common._current_undo_counter(reviewer)
        if counter is None:
            return

        _append_bounded(self._undo_frames, replace(frame, counter=counter))

    def predict_answer_time(
        self,
        candidate: RwkvReviewCandidate,
        history_features: Sequence[float],
    ) -> RwkvAnswerTimePrediction | None:
        """The optional answer-time head's prediction for the card's next
        answer; scheduling never reads it."""
        predict = getattr(self._runtime, "predict_answer_times", None)
        if not callable(predict) or not self.has_answer_time_head():
            return None
        identity = scheduling_states.rwkv_review_identity(
            candidate.reviewer, candidate.card
        )
        if identity is None:
            return None
        review_input = scheduling_states.rwkv_review_input(
            reviewer=candidate.reviewer,
            card=candidate.card,
            identity=identity,
            ease=None,
        )
        predictions = predict(
            [self._prediction_request(identity, review_input)],
            [history_features],
        )
        return predictions[0] if predictions else None


def has_reviewer_prediction(reviewer: object) -> bool:
    prediction = getattr(reviewer, constants._REVIEWER_PREDICTION_ATTR, None)
    return isinstance(prediction, RwkvReviewerPrediction) and (
        prediction.review_card_generation
        == getattr(reviewer, "_review_card_generation", None)
    )
