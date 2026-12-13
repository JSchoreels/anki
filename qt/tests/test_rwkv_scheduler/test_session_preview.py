# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    common,
    queue_publish,
    queue_scores,
    review_queue,
    settings,
    state_cache,
)


class TestReviewQueueScoresForSessionPreview:
    def _setup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        current_deck_id: int | None,
        cached_scores: dict[int, float] | None = None,
        prepare_error: Exception | None = None,
    ) -> tuple[list[tuple[str, object]], SimpleNamespace]:
        events: list[tuple[str, object]] = []
        mw = SimpleNamespace(col=object())
        monkeypatch.setattr(state_cache, "_rwkv_resident_state_ready", lambda mw: True)
        monkeypatch.setattr(
            backend_access,
            "_try_reviewer_backend_prediction_access",
            lambda **kwargs: nullcontext(object()),
        )

        def fake_prepare(reviewer, deck_id, config, **kwargs):
            assert kwargs["exact_order"] and kwargs["wait_for_backend"]
            events.append(("prepare", deck_id))
            if prepare_error is not None:
                raise prepare_error
            return True

        def fake_set(
            reviewer: object,
            deck_id: int,
            scores: list[tuple[int, float]],
            **kwargs: Any,
        ) -> bool:
            events.append(("set", (deck_id, scores, kwargs)))
            return True

        monkeypatch.setattr(
            common, "_current_deck_id", lambda reviewer: current_deck_id
        )
        monkeypatch.setattr(
            settings,
            "_deck_config_for_deck_id",
            lambda reviewer, deck_id: {"id": deck_id},
        )
        monkeypatch.setattr(
            review_queue, "_prepare_rwkv_queue_order_work_for_deck", fake_prepare
        )
        monkeypatch.setattr(
            review_queue,
            "score_reviewer_queue_order_async_work",
            lambda work, **kwargs: work,
        )
        monkeypatch.setattr(
            review_queue,
            "install_reviewer_queue_order_async_result",
            lambda reviewer, result, **kwargs: bool(result),
        )
        monkeypatch.setattr(
            queue_scores,
            "_rwkv_review_queue_score_map_for_deck",
            lambda reviewer, deck_id: (
                cached_scores if deck_id == current_deck_id else None
            ),
        )
        monkeypatch.setattr(
            queue_scores,
            "_rwkv_review_queue_target_map_for_deck",
            lambda reviewer, deck_id: {1: 0.9},
        )
        monkeypatch.setattr(queue_publish, "_set_rwkv_review_queue_scores", fake_set)
        return events, mw

    def test_skips_preparation_without_instant_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=1)

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=False
        ):
            pass

        assert events == []

    def test_cold_previews_return_promptly_and_share_one_listener(
        self, monkeypatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=2)
        callbacks = []
        state = {"ready": False}
        mw.taskman = SimpleNamespace(run_on_main=lambda callback: callback())
        mw.rwkv_preview_state_finished = SimpleNamespace(
            emit=lambda: events.append(("ready", 2))
        )
        monkeypatch.setattr(
            state_cache, "_rwkv_resident_state_ready", lambda mw: state["ready"]
        )
        monkeypatch.setattr(
            state_cache,
            "build_rwkv_state_cache_with_progress",
            lambda mw, *, on_done, recovery_reason: callbacks.append(on_done),
        )
        for _ in range(2):
            with rwkv_scheduler.review_queue_scores_for_session_preview(
                mw, 2, instant_order=True
            ) as ready:
                assert not ready
        assert not events
        assert len(callbacks) == 1
        state["ready"] = True
        callbacks[0](True)
        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ) as ready:
            assert ready
        assert events == [("ready", 2), ("prepare", 2)]

    def test_same_deck_prepares_without_restore(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=2, cached_scores={1: 0.5})

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            assert events == [("prepare", 2)]

        assert events == [("prepare", 2)]

    def test_other_deck_restores_current_deck_scores(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(
            monkeypatch, current_deck_id=1, cached_scores={3: 0.7, 1: 0.5}
        )

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            assert events == [("prepare", 2)]

        assert events[1] == (
            "set",
            (
                1,
                [(1, 0.5), (3, 0.7)],
                {
                    "target_retentions_by_card_id": {1: 0.9},
                    "fresh_for_backend_state": False,
                },
            ),
        )
        assert len(events) == 2

    def test_other_deck_without_cached_scores_leaves_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(monkeypatch, current_deck_id=1, cached_scores=None)

        with rwkv_scheduler.review_queue_scores_for_session_preview(
            mw, 2, instant_order=True
        ):
            pass

        assert events == [("prepare", 2)]

    def test_preparation_error_does_not_publish_preview(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events, mw = self._setup(
            monkeypatch, current_deck_id=2, prepare_error=RuntimeError("boom")
        )
        with (
            pytest.raises(RuntimeError, match="boom"),
            rwkv_scheduler.review_queue_scores_for_session_preview(
                mw, 2, instant_order=True
            ),
        ):
            pytest.fail("unscored preview")
