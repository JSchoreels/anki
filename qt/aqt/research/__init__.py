# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Randomized reviews (experimental, opt-in, off by default).

`policy` (draws), `assignment` (a pending randomization, kept in the card's custom data), `adapters` (apply a draw
to a built answer, cancel), `store` (this device's history), `history` (every device's history, copied to the
media folder) and `synced` (the settings, in the collection config); `hooks`, `ui` and `browser` are the desktop
glue. The scheduler is reached only through two hooks: `reviewer_will_commit_answer` and
`rwkv_review_will_use_target_retentions`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aqt.main import AnkiQt


def setup_research(mw: AnkiQt) -> None:
    from . import hooks

    hooks.install(mw)
