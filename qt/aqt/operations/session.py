# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from aqt.main import AnkiQt

T = TypeVar("T")


class CollectionSession:
    """Bind work and completion to one open, including reopens of the same file."""

    def __init__(self, mw: AnkiQt) -> None:
        self.mw = mw
        self.col = mw.col
        self._session_id = getattr(self.col, "_session_id", None)

    def is_current(self) -> bool:
        return (
            self.mw.col is self.col
            and getattr(self.col, "_session_id", None) is self._session_id
        )

    def submit(
        self,
        schedule: Callable[[Callable[[], T | None], Callable[[Future], None]], None],
        task: Callable[[], T],
        done: Callable[[Future[T]], None],
        *,
        uses_collection: bool = True,
    ) -> None:
        # Standalone runtimes can supply a progress host without an AnkiQt
        # lifecycle. On desktop keep the profile open for the entire job.
        tracked = hasattr(self.mw, "_increase_background_ops")

        def run() -> T | None:
            return task() if not uses_collection or self.is_current() else None

        def finish_tracking() -> None:
            nonlocal tracked
            if tracked:
                tracked = False
                self.mw._decrease_background_ops()

        def finished(future: Future[T]) -> None:
            finish_tracking()
            if not uses_collection or self.is_current():
                done(future)

        if tracked:
            self.mw._increase_background_ops()
        try:
            schedule(run, finished)
        except BaseException:
            finish_tracking()
            raise

    def with_progress(
        self,
        task: Callable[[], T],
        done: Callable[[Future[T]], None],
        **kwargs: Any,
    ) -> None:
        self.submit(
            lambda run, finished: self.mw.taskman.with_progress(
                run, finished, **kwargs
            ),
            task,
            done,
        )
