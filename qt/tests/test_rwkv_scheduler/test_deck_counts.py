# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from anki import scheduler_pb2
from anki.decks import DeckId, DeckTreeNode
from aqt import rwkv_scheduler
from aqt.rwkv import (
    backend_access,
    common,
    deck_counts,
    queue_context,
    queue_publish,
    review_queue,
    settings,
)
from aqt.rwkv_scheduler import (
    RwkvReviewPredictionRequest,
    RwkvStatefulReviewerBackend,
    prewarm_reviewer_queue_score_cache,
    set_reviewer_backend,
)

from .reviewers import _rwkv_card, _RwkvQueueScoreRpc
from .runtimes import _SharedReviewRuntime


def test_prewarm_reviewer_queue_score_cache_scores_parent_scope() -> None:
    class Runtime(_SharedReviewRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.retrievability_card_ids: list[list[int]] = []

        def predict_retrievability_many(
            self,
            requests: list[RwkvReviewPredictionRequest],
        ) -> list[float]:
            card_ids = [request.review_input.identity.card_id for request in requests]
            self.retrievability_card_ids.append(card_ids)
            return [0.10 * card_id for card_id in card_ids]

    cards = {
        1: _rwkv_card(card_id=1, note_id=10, duration_millis=1234),
        2: _rwkv_card(card_id=2, note_id=20, duration_millis=1234),
        3: _rwkv_card(card_id=3, note_id=30, duration_millis=1234),
    }
    cards[1].did = 100
    cards[2].did = 101
    cards[3].did = 200

    class DB:
        def list(self, sql: str, *args: object) -> list[int]:
            assert "queue = ?" in sql
            assert args == (2,)
            did_start = sql.index("did in (") + len("did in (")
            did_end = sql.index(")", did_start)
            deck_ids = {int(deck_id) for deck_id in sql[did_start:did_end].split(",")}
            return [
                card.id
                for card in cards.values()
                if card.did in deck_ids and card.queue == 2
            ]

        def all(self, sql: str, *args: object) -> list[tuple[object, ...]]:
            assert args == ()
            assert "from cards" in sql
            id_start = sql.index("id in (") + len("id in (")
            id_end = sql.index(")", id_start)
            card_ids = {int(card_id) for card_id in sql[id_start:id_end].split(",")}
            data = json.dumps({"lrt": 4 * 86_400})
            return [
                (
                    card.id,
                    card.nid,
                    card.did,
                    0,
                    card.type,
                    card.queue,
                    card.due,
                    0,
                    card.ivl,
                    card.factor,
                    card.reps,
                    card.lapses,
                    data,
                )
                for card in cards.values()
                if card.id in card_ids
            ]

    class Decks:
        def get_current_id(self) -> int:
            return 100

        def get(self, deck_id: int) -> dict[str, object]:
            names = {
                10: "Parent",
                100: "Parent::Child",
                101: "Parent::Child::Grandchild",
                200: "Parent::Sibling",
            }
            return {"id": deck_id, "name": names[deck_id]}

        def id_for_name(self, name: str, create: bool = True) -> int | None:
            return {"Parent": 10, "Parent::Child": 100}.get(name)

        def all_names_and_ids(self) -> list[SimpleNamespace]:
            return [SimpleNamespace(id=deck_id) for deck_id in (10, 100, 101, 200)]

        def deck_and_child_ids(self, deck_id: int) -> list[int]:
            if deck_id == 100:
                return [100, 101]
            if deck_id == 10:
                return [10, 100, 101, 200]
            raise AssertionError(f"unexpected deck {deck_id}")

        def config_dict_for_deck_id(self, deck_id: int) -> dict[str, object]:
            return {
                "id": deck_id * 10,
                "rwkvReviewEnabled": True,
                "rwkvReviewInstantOrderEnabled": True,
                "reviewOrder": 7,
            }

    class Scheduler:
        def _timing_today(self) -> SimpleNamespace:
            return SimpleNamespace(days_elapsed=42, next_day_at=43 * 86_400)

    runtime = Runtime()
    backend = RwkvStatefulReviewerBackend(runtime)
    col = SimpleNamespace(
        _backend=_RwkvQueueScoreRpc(),
        db=DB(),
        decks=Decks(),
        sched=Scheduler(),
    )
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=col))
    previous_backend = set_reviewer_backend(backend)
    try:
        rwkv_scheduler._reviewer_backend_warmup_states[(id(backend), id(col))] = None
        assert rwkv_scheduler._rwkv_score_prewarm_deck_ids(
            reviewer,
            include_parent_scope=False,
        ) == [100]
        prewarm_reviewer_queue_score_cache(reviewer, reason="test")
    finally:
        set_reviewer_backend(previous_backend)

    assert runtime.retrievability_card_ids == [[1, 2], [1, 2, 3]]
    assert rwkv_scheduler._rwkv_review_queue_score_maps == {}


def test_async_score_prewarm_releases_collection_while_scoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, int]] = []
    collection_flags: list[bool] = []
    cached_deck_ids: list[int] = []
    finished: list[bool] = []

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
    ) -> SimpleNamespace | None:
        events.append(("prepare", deck_id))
        if deck_id == 100:
            return None
        return SimpleNamespace(
            deck_id=deck_id,
            input_build=SimpleNamespace(searched_rows=3),
        )

    def score(work: SimpleNamespace) -> SimpleNamespace:
        events.append(("score", work.deck_id))
        return SimpleNamespace(
            deck_id=work.deck_id,
            scores=((1, 0.5), (2, 0.6)),
        )

    def cache_predictions(
        reviewer: object,
        result: SimpleNamespace,
    ) -> bool:
        cached_deck_ids.append(result.deck_id)
        return True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            collection_flags.append(uses_collection)
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(deck_counts, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(review_queue, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(
        review_queue,
        "cache_reviewer_queue_order_async_result_predictions",
        cache_predictions,
    )

    rwkv_scheduler._prewarm_rwkv_review_scores_for_decks_async(
        SimpleNamespace(),
        [100, 10],
        reason="test",
        taskman=Taskman(),
        on_done=lambda: finished.append(True),
    )

    assert events == [("prepare", 100), ("prepare", 10), ("score", 10)]
    assert collection_flags == [True, True, False, True]
    assert cached_deck_ids == [10]
    assert finished == [True]


def test_deck_browser_count_scopes_are_disjoint_and_prioritize_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = SimpleNamespace(
        children=[
            SimpleNamespace(
                deck_id=10,
                children=[SimpleNamespace(deck_id=11, children=[])],
            ),
            SimpleNamespace(
                deck_id=20,
                children=[SimpleNamespace(deck_id=21, children=[])],
            ),
        ]
    )
    enabled_decks = {10, 21}
    monkeypatch.setattr(common, "_current_deck_id", lambda reviewer: 11)
    monkeypatch.setattr(
        settings,
        "_deck_config_for_deck_id",
        lambda reviewer, deck_id: {
            "rwkvReviewEnabled": deck_id in enabled_decks,
            "rwkvReviewInstantOrderEnabled": deck_id in enabled_decks,
            "reviewOrder": 0,
        },
    )

    assert rwkv_scheduler.deck_browser_rwkv_count_scope_ids(
        SimpleNamespace(),
        tree,
    ) == (10, 21)


def test_deck_browser_counts_score_off_collection_and_update_incrementally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, int]] = []
    collection_flags: list[bool] = []
    updates: list[tuple[int, int | None]] = []
    installed_scores: list[int] = []
    due_tree_calls = 0
    context = SimpleNamespace(
        dynamic_desired_retention_generation=0,
        study_queue_generation=0,
    )

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> SimpleNamespace | None:
        events.append(("prepare", deck_id))
        if deck_id == 20:
            return None
        return SimpleNamespace(deck_id=deck_id, context=context)

    def score(work: SimpleNamespace, *, raise_on_busy: bool) -> SimpleNamespace:
        events.append(("score", work.deck_id))
        return SimpleNamespace(
            deck_id=work.deck_id,
            context=work.context,
            state_generation=0,
            scores=((work.deck_id, 0.5),),
            target_retentions_by_card_id={},
        )

    def install(
        reviewer: object,
        deck_id: int,
        scores: Sequence[tuple[int, float]],
        *,
        target_retentions_by_card_id: Mapping[int, float],
        **_kwargs: object,
    ) -> bool:
        installed_scores.append(deck_id)
        return True

    class Scheduler:
        def deck_due_tree(self) -> SimpleNamespace:
            nonlocal due_tree_calls
            due_tree_calls += 1
            return SimpleNamespace(version=due_tree_calls)

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            collection_flags.append(uses_collection)
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(deck_counts, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        deck_counts, "_rwkv_score_prewarm_applies", lambda reviewer, deck_id: False
    )
    monkeypatch.setattr(review_queue, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(queue_publish, "_set_rwkv_deck_count_scores", install)
    monkeypatch.setattr(backend_access, "_reviewer_backend_state_generation", lambda: 0)
    monkeypatch.setattr(
        queue_context,
        "_rwkv_review_queue_context",
        lambda reviewer, deck_id: context,
    )
    mw = SimpleNamespace(
        col=SimpleNamespace(sched=Scheduler()),
        taskman=Taskman(),
    )

    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10, 20, 30],
        should_continue=lambda: True,
        on_update=lambda deck_id, tree: updates.append(
            (deck_id, tree.version if tree is not None else None)
        ),
    )

    assert events == [
        ("prepare", 10),
        ("score", 10),
        ("prepare", 20),
        ("prepare", 30),
        ("score", 30),
    ]
    assert collection_flags == [True, False, True, True, True, False, True]
    assert installed_scores == [10, 30]
    assert updates == [(10, 1), (20, None), (30, 2)]


def _run_deck_browser_counts(
    monkeypatch: pytest.MonkeyPatch,
    deck_ids: list[int],
    *,
    install_results: Mapping[int, Sequence[bool]],
    failing_decks: Sequence[int] = (),
    not_applicable: Sequence[int] = (),
    unprepared: Sequence[int] = (),
    busy_stage: str = "",
    leave_before_retry: bool = False,
) -> tuple[list[tuple[int, bool]], list[tuple[int, str]], list[int]]:
    """Run the incremental count flow synchronously with scripted outcomes."""

    updates: list[tuple[int, bool]] = []
    unavailable: list[tuple[int, str]] = []
    prepared: list[int] = []
    install_attempts: dict[int, int] = {}
    context = SimpleNamespace(
        dynamic_desired_retention_generation=0,
        study_queue_generation=0,
    )

    timers: list[Callable[[], None]] = []
    active = True

    def simulate_contention(stage: str) -> None:
        if stage == busy_stage and len(prepared) <= 3:
            raise rwkv_scheduler._ReviewerBackendPredictionBusy

    def prepare(reviewer: object, *, deck_id: int, **_kwargs: object) -> object | None:
        prepared.append(deck_id)
        simulate_contention("prepare")
        if deck_id in not_applicable or deck_id in unprepared:
            return None
        return SimpleNamespace(deck_id=deck_id, context=context)

    def score(work: SimpleNamespace, **_kwargs: object) -> SimpleNamespace:
        simulate_contention("score")
        if work.deck_id in failing_decks:
            raise RuntimeError("scoring failed")
        return SimpleNamespace(
            deck_id=work.deck_id,
            context=work.context,
            state_generation=0,
            scores=((work.deck_id, 0.5),),
            target_retentions_by_card_id={},
        )

    def install(
        reviewer: object, deck_id: int, *_args: object, **_kwargs: object
    ) -> bool:
        simulate_contention("install")
        attempt = install_attempts.get(deck_id, 0)
        install_attempts[deck_id] = attempt + 1
        return install_results[deck_id][attempt]

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            future: Future[object] = Future()
            try:
                future.set_result(task())
            except Exception as error:
                future.set_exception(error)
            on_done(future)

    monkeypatch.setattr(deck_counts, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        deck_counts,
        "_rwkv_score_prewarm_applies",
        lambda reviewer, deck_id: deck_id not in not_applicable,
    )
    monkeypatch.setattr(review_queue, "score_reviewer_queue_order_async_work", score)
    monkeypatch.setattr(queue_publish, "_set_rwkv_deck_count_scores", install)
    monkeypatch.setattr(backend_access, "_reviewer_backend_state_generation", lambda: 0)
    monkeypatch.setattr(
        queue_context, "_rwkv_review_queue_context", lambda reviewer, deck_id: context
    )
    monkeypatch.setattr(rwkv_scheduler.logger, "exception", lambda *_a, **_k: None)
    mw = SimpleNamespace(
        col=SimpleNamespace(
            sched=SimpleNamespace(deck_due_tree=lambda: SimpleNamespace())
        ),
        taskman=Taskman(),
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
    )
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        deck_ids,
        should_continue=lambda: active,
        on_update=lambda deck_id, tree: updates.append((deck_id, tree is not None)),
        on_unavailable=lambda deck_id, reason: unavailable.append((deck_id, reason)),
    )
    while timers:
        assert len(timers) == 1
        assert not updates and not unavailable
        active = not leave_before_retry
        timers.pop()()
    return updates, unavailable, prepared


@pytest.mark.parametrize("stage", ["prepare", "score", "install"])
@pytest.mark.parametrize("leave", [False, True])
def test_deck_browser_retries_busy_counts_while_open(monkeypatch, stage, leave):
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch,
        [10],
        install_results={10: [True]},
        busy_stage=stage,
        leave_before_retry=leave,
    )
    assert prepared == ([10] if leave else [10, 10, 10, 10])
    assert updates == ([] if leave else [(10, True)])
    assert unavailable == []


def test_deck_browser_count_stale_result_is_retried_then_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch, [10], install_results={10: [False, False, True]}
    )

    assert prepared == [10, 10, 10]
    assert updates == [(10, True)]
    assert unavailable == []


def test_deck_browser_count_stale_three_times_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={10: [False, False, False], 20: [True]},
    )

    assert prepared == [10, 10, 10, 20]
    assert unavailable == [(10, "stale_after_retries")]
    assert updates == [(20, True)]


def test_deck_browser_count_error_in_one_scope_does_not_stop_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, _prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={20: [True]},
        failing_decks=[10],
    )

    assert unavailable == [(10, "error")]
    assert updates == [(20, True)]


def test_deck_browser_count_distinguishes_not_applicable_from_unprepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates, unavailable, _prepared = _run_deck_browser_counts(
        monkeypatch,
        [10, 20],
        install_results={},
        not_applicable=[10],
        unprepared=[20],
    )

    assert updates == [(10, False)]
    assert unavailable == [(20, "scores_not_prepared")]


def test_deck_browser_count_prepare_skips_work_cancelled_while_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[Callable[[], object], Callable[[Future[object]], None]]] = []
    prepared_deck_ids: list[int] = []
    finished: list[bool] = []
    active = True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            assert uses_collection
            queued.append((task, on_done))

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> None:
        prepared_deck_ids.append(deck_id)

    monkeypatch.setattr(deck_counts, "_rwkv_score_prewarm_work_for_deck", prepare)
    mw = SimpleNamespace(col=SimpleNamespace(), taskman=Taskman())
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: active,
        on_update=lambda _deck_id, _tree: pytest.fail("cancelled work was installed"),
        on_done=finished.append,
    )

    assert len(queued) == 1
    active = False
    task, on_done = queued.pop()
    future: Future[object] = Future()
    future.set_result(task())
    on_done(future)

    assert prepared_deck_ids == []
    assert finished == [True]


def test_deck_browser_count_prepare_failure_after_cancellation_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[tuple[Callable[[], object], Callable[[Future[object]], None]]] = []
    finished: list[bool] = []
    active = True

    class Taskman:
        def run_in_background(
            self,
            task: Callable[[], object],
            on_done: Callable[[Future[object]], None],
            *,
            uses_collection: bool,
        ) -> None:
            assert uses_collection
            queued.append((task, on_done))

    def prepare(
        reviewer: object,
        *,
        deck_id: int,
        reason: str,
        raise_on_busy: bool,
    ) -> None:
        nonlocal active
        active = False
        raise RuntimeError("CollectionNotOpen")

    monkeypatch.setattr(deck_counts, "_rwkv_score_prewarm_work_for_deck", prepare)
    monkeypatch.setattr(
        rwkv_scheduler.logger,
        "exception",
        lambda *_args, **_kwargs: pytest.fail(
            "cancelled failure was logged as an error"
        ),
    )
    mw = SimpleNamespace(col=SimpleNamespace(), taskman=Taskman())
    rwkv_scheduler.prepare_deck_browser_rwkv_counts_incrementally(
        mw,
        [10],
        should_continue=lambda: active,
        on_update=lambda _deck_id, _tree: pytest.fail("cancelled work was installed"),
        on_done=finished.append,
    )

    task, on_done = queued.pop()
    future: Future[object] = Future()
    try:
        future.set_result(task())
    except Exception as error:
        future.set_exception(error)
    on_done(future)

    assert finished == [True]


def test_selecting_deck_cancels_counts_and_defers_overview_until_after_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    from aqt.deckbrowser import DeckBrowser

    events: list[str] = []
    timers: list[Callable[[], None]] = []

    class Operation:
        def __init__(self) -> None:
            self.callback: Callable[[object], None] | None = None

        def success(self, callback: Callable[[object], None]) -> Operation:
            self.callback = callback
            return self

        def run_in_background(self, *, initiator: object) -> None:
            assert initiator is browser
            assert self.callback is not None
            self.callback(object())
            events.append("operation hooks")

    monkeypatch.setattr(
        "aqt.deckbrowser.set_current_deck",
        lambda *, parent, deck_id: Operation(),
    )
    browser = DeckBrowser.__new__(DeckBrowser)
    browser._rwkv_count_generation = 3
    browser.mw = SimpleNamespace(
        onOverview=lambda: events.append("overview"),
        progress=SimpleNamespace(
            single_shot=lambda delay, callback: timers.append(callback)
        ),
    )

    browser.set_current_deck(DeckId(10))

    assert browser._rwkv_count_generation == 4
    assert events == ["operation hooks"]
    assert len(timers) == 1
    timers.pop()()
    assert events == ["operation hooks", "overview"]


def test_deck_browser_pending_rwkv_scopes_render_review_counts_as_ellipsis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    from aqt.deckbrowser import DeckBrowser

    child = SimpleNamespace(
        deck_id=11,
        new_count=3,
        learn_count=4,
        review_count=5,
        review_uncapped=5,
        review_uncapped_including_children=5,
        children=[],
    )
    pending_scope = SimpleNamespace(
        deck_id=10,
        new_count=1,
        learn_count=2,
        review_count=60,
        review_uncapped=60,
        review_uncapped_including_children=65,
        children=[child],
    )
    ready_scope = SimpleNamespace(
        deck_id=20,
        new_count=6,
        learn_count=7,
        review_count=8,
        review_uncapped=8,
        review_uncapped_including_children=8,
        rwkv_review_headroom=0,
        children=[],
    )
    tree = SimpleNamespace(children=[pending_scope, ready_scope])
    scripts: list[str] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.web = SimpleNamespace(eval=scripts.append)
    browser._render_data = SimpleNamespace(tree=tree)
    browser._rwkv_pending_deck_ids = browser._deck_ids_in_rwkv_scopes(tree, [10])
    browser._rwkv_unavailable_deck_ids = set()

    browser._render_rwkv_deck_counts()

    assert browser._rwkv_pending_deck_ids == {10, 11}
    assert "[[10, 1, 2, null], [11, 3, 4, null], [20, 6, 7, 8]]" in scripts[0]


def test_deck_browser_renders_unavailable_rwkv_counts_as_question_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.utils import tr

    monkeypatch.setattr(
        tr,
        "decks_rwkv_count_unavailable_tooltip",
        lambda *, count: f"unavailable, due {count}",
        raising=False,
    )
    monkeypatch.setattr(tr, "decks_review_limit_tooltip", lambda **_kwargs: "limit")
    from aqt.deckbrowser import DeckBrowser, RenderDeckNodeContext

    child = SimpleNamespace(
        deck_id=11,
        new_count=0,
        learn_count=0,
        review_count=5,
        review_uncapped_including_children=5,
        children=[],
        collapsed=False,
        filtered=False,
        level=2,
        name="child",
    )
    scope = SimpleNamespace(
        deck_id=10,
        new_count=1,
        learn_count=2,
        review_count=60,
        review_uncapped_including_children=800,
        children=[child],
        collapsed=False,
        filtered=False,
        level=1,
        name="scope",
    )
    tree = SimpleNamespace(children=[scope])
    scripts: list[str] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.web = SimpleNamespace(eval=scripts.append)
    browser._render_data = SimpleNamespace(tree=tree)
    browser._rwkv_pending_deck_ids = browser._deck_ids_in_rwkv_scopes(tree, [10])
    browser._rwkv_unavailable_deck_ids = set()

    browser._mark_rwkv_scope_unavailable(10, "error")

    assert browser._rwkv_pending_deck_ids == set()
    assert browser._rwkv_unavailable_deck_ids == {10, 11}
    html_output = browser._render_deck_node(
        scope,
        RenderDeckNodeContext(
            current_deck_id=0,
            review_limit_labels=browser._review_limit_labels(tree),
        ),
    )
    assert ">?</span>" in html_output
    assert 'title="unavailable, due 800"' in html_output
    assert "(/800)" not in html_output
    assert ">60</span>" not in html_output
    assert "[[10, 1, 2, 60], [11, 0, 0, 5]]" in scripts[-1]
    assert '{"10": "unavailable, due 800", "11": "unavailable, due 5"}' in scripts[-1]
    assert '{"10": ["", ""], "11": ["", ""]}' in scripts[-1]


def test_only_final_unscored_deck_scopes_log_due_date_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from aqt.deckbrowser import DeckBrowser

    caplog.set_level("INFO", logger="aqt.rwkv_scheduler")
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.mw = SimpleNamespace(state="deckBrowser")
    browser._rwkv_count_generation = 2
    browser._rwkv_pending_deck_ids = {10, 20, 30}
    browser._rwkv_unavailable_deck_ids = {30}
    tree = DeckTreeNode(
        children=[
            DeckTreeNode(deck_id=10, review_count=3, rwkv_instant_count=True),
            DeckTreeNode(deck_id=20, review_count=3),
            DeckTreeNode(
                deck_id=30, review_count=2, review_uncapped_including_children=7
            ),
            DeckTreeNode(deck_id=40, review_count=5),
        ]
    )
    browser._render_data = SimpleNamespace(tree=tree, rwkv_count_scope_ids=(10, 20, 30))
    monkeypatch.setattr(browser, "_render_rwkv_deck_counts", lambda: None)
    monkeypatch.setattr(browser, "_notify_deck_counts", lambda: None)

    browser._finish_rwkv_count_refresh(1, clear_pending=True)
    browser._finish_rwkv_count_refresh(2, clear_pending=False)
    assert "due count fallback" not in caplog.text
    browser._finish_rwkv_count_refresh(2, clear_pending=True)
    entries = [m for m in caplog.messages if "due count fallback" in m]
    assert len(entries) == 2
    assert "deck_id=20" in entries[0] and "display=number count=3" in entries[0]
    assert "deck_id=30" in entries[1] and "display=tooltip" in entries[1]
    assert "uncapped=7" in entries[1]


def test_deck_browser_keeps_pending_counts_when_cache_load_is_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt import gui_hooks
    from aqt.deckbrowser import DeckBrowser

    totals = []
    monkeypatch.setattr(
        gui_hooks, "deck_browser_did_update_counts", lambda *args: totals.append(args)
    )
    renders: list[set[int]] = []
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.mw = SimpleNamespace(state="deckBrowser")
    browser._render_data = SimpleNamespace(
        tree=DeckTreeNode(new_count=3, learn_count=4, review_count=20),
        rwkv_count_scope_ids=(10,),
    )
    browser._rwkv_count_generation = 2
    browser._rwkv_pending_deck_ids = {10, 11}
    browser._render_rwkv_deck_counts = lambda: renders.append(
        set(browser._rwkv_pending_deck_ids)
    )

    browser._finish_rwkv_count_refresh(1, clear_pending=True)
    browser._finish_rwkv_count_refresh(2, clear_pending=False)
    assert not totals
    browser._finish_rwkv_count_refresh(2, clear_pending=True)

    assert renders == [{10, 11}, set()]
    assert totals == [(browser, 3, 4, 20)]


def test_deck_browser_reschedule_all_decks_uses_global_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.deckbrowser import DeckBrowser

    calls: list[tuple[object, int | None]] = []

    def reschedule(mw: object, *, deck_id: int | None = None) -> None:
        calls.append((mw, deck_id))

    monkeypatch.setattr(
        rwkv_scheduler,
        "reschedule_rwkv_review_cards_with_progress",
        reschedule,
    )
    mw = object()
    browser = DeckBrowser.__new__(DeckBrowser)
    browser.mw = mw

    browser._reschedule_all_decks_with_rwkv_curve()

    assert calls == [(mw, None)]


def test_overview_renders_pending_rwkv_review_count_as_ellipsis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.overview import Overview
    from aqt.utils import tr

    monkeypatch.setattr(tr, "_translate", lambda *args, **kwargs: "")
    scheduler = SimpleNamespace(
        get_queued_cards_without_states=lambda *, fetch_limit: (
            scheduler_pb2.QueuedCards(
                new_count=1,
                learning_count=2,
                review_count=4_000,
                rwkv_review_headroom=10,
            )
        ),
        deck_due_tree=lambda _deck_id: SimpleNamespace(
            new_count=1,
            learn_count=2,
            review_count=4_000,
        ),
    )
    overview = Overview.__new__(Overview)
    overview.mw = SimpleNamespace(
        col=SimpleNamespace(
            sched=scheduler,
            decks=SimpleNamespace(get_current_id=lambda: 10),
            v3_scheduler=lambda: True,
        ),
        button=lambda *args, **kwargs: "",
    )
    overview._rwkv_counts_pending = True

    table = overview._table()

    assert "<span class=review-count>…</span>" in table
    assert "4000" not in table
    assert "review-limit" not in table


def test_overview_renders_before_requesting_rwkv_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aqt.overview import Overview

    events: list[str] = []

    class ImmediateQueryOp:
        def __init__(self, *, parent: object, op: object, success: object) -> None:
            assert callable(op)
            assert callable(success)
            self.parent = parent
            self.op = op
            self.success = success

        def run_in_background(self) -> None:
            pending = self.op(self.parent.col)
            self.success(pending)

    scheduler = SimpleNamespace(counts=lambda: events.append("counts"))
    mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(sched=scheduler),
        web=SimpleNamespace(setFocus=lambda: events.append("focus")),
    )
    overview = Overview.__new__(Overview)
    overview.mw = mw
    overview._refresh_needed = True
    overview._rwkv_count_generation = 0
    overview._rwkv_counts_pending = False
    overview._renderPage = lambda: events.append("page")
    overview._renderBottom = lambda: events.append("bottom")
    monkeypatch.setattr("aqt.overview.QueryOp", ImmediateQueryOp)
    monkeypatch.setattr(
        "aqt.overview.gui_hooks.overview_did_refresh",
        lambda _overview: events.append("hook"),
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "rwkv_state_cache_loading",
        lambda _mw: False,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_current_deck_review_queue_scores",
        lambda _mw, **_kwargs: events.append("prepare") or True,
    )
    monkeypatch.setattr(
        rwkv_scheduler,
        "request_rwkv_state_cache_recovery",
        lambda _mw, **_kwargs: events.append("recover"),
    )

    overview.refresh()

    assert events == [
        "prepare",
        "counts",
        "page",
        "bottom",
        "focus",
        "hook",
        "recover",
    ]


def test_overview_count_scoring_does_not_replay_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(common, "_current_deck_id", lambda _reviewer: 10)
    monkeypatch.setattr(
        settings,
        "_deck_config_for_deck_id",
        lambda _reviewer, _deck_id: {},
    )
    monkeypatch.setattr(
        settings,
        "_rwkv_review_instant_order_enabled",
        lambda _config: True,
    )

    def prepare_scores(**kwargs: object) -> None:
        calls.append(bool(kwargs["allow_historical_rebuild"]))

    monkeypatch.setattr(
        review_queue,
        "_prepare_rwkv_review_scores_for_deck",
        prepare_scores,
    )

    rwkv_scheduler.prepare_current_deck_review_queue_scores(object())

    assert calls == [False]


@pytest.mark.parametrize("navigate_away", [False, True])
def test_overview_retries_busy_counts_while_current(
    monkeypatch: pytest.MonkeyPatch, navigate_away: bool
) -> None:
    from aqt.overview import Overview

    queries = []
    timers = []
    renders = []

    def query(*, parent, op, success):
        return SimpleNamespace(
            run_in_background=lambda: queries.append((lambda: op(parent.col), success))
        )

    def finish_query():
        collect, success = queries.pop()
        success(collect())

    ready = iter([False, False, True])
    monkeypatch.setattr("aqt.overview.QueryOp", query)
    monkeypatch.setattr(
        rwkv_scheduler,
        "prepare_current_deck_review_queue_scores",
        lambda *a, **kw: next(ready),
    )
    monkeypatch.setattr(
        rwkv_scheduler, "request_rwkv_state_cache_recovery", lambda *a, **kw: False
    )
    overview = Overview.__new__(Overview)
    overview.mw = SimpleNamespace(
        state="overview",
        col=SimpleNamespace(sched=SimpleNamespace(counts=lambda: (0, 0, 2))),
        progress=SimpleNamespace(
            single_shot=lambda _delay, callback: timers.append(callback)
        ),
        web=SimpleNamespace(setFocus=lambda: None),
    )
    overview._rwkv_count_generation = 0
    overview._renderPage = lambda: renders.append(overview._rwkv_counts_pending)
    overview._renderBottom = lambda: None

    overview.refresh()
    finish_query()
    assert renders == [True]
    timers.pop()()
    finish_query()
    assert renders == [True]
    timers.pop()()
    collect, success = queries.pop()
    result = collect()
    if navigate_away:
        overview.mw.state = "review"
    success(result)

    assert renders == ([True] if navigate_away else [True, False])
    assert not timers
