# Copyright: Anki Software, LLC and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import secrets
from dataclasses import dataclass

from anki.scheduler.v3 import (
    CardAnswer,
    QueuedCards,
    SchedulingContext,
    SchedulingStates,
    SchedulingStatesWithContext,
)


@dataclass
class V3CardInfo:
    """Stores the top of the card queue for the v3 scheduler.

    This includes current and potential next states of the displayed card,
    which may be mutated by a user's custom scheduling.
    """

    queued_cards: QueuedCards
    states: SchedulingStates
    context: SchedulingContext

    @staticmethod
    def from_queue(queued_cards: QueuedCards) -> V3CardInfo:
        top_card = queued_cards.cards[0]
        states = top_card.states
        states.current.custom_data = top_card.card.custom_data
        return V3CardInfo(
            queued_cards=queued_cards, states=states, context=top_card.context
        )

    @staticmethod
    def from_queue_without_states(queued_cards: QueuedCards) -> V3CardInfo:
        top_card = queued_cards.cards[0]
        return V3CardInfo(
            queued_cards=queued_cards,
            states=SchedulingStates(),
            context=top_card.context,
        )

    def top_card(self) -> QueuedCards.QueuedCard:
        return self.queued_cards.cards[0]

    def scheduling_snapshot(self) -> bytes:
        return SchedulingStatesWithContext(
            states=self.states, context=self.context
        ).SerializeToString()

    def counts(self) -> tuple[int, list[int]]:
        "Returns (idx, counts)."
        counts = [
            self.queued_cards.new_count,
            self.queued_cards.learning_count,
            self.queued_cards.review_count,
        ]
        card = self.top_card()
        if card.queue == QueuedCards.NEW:
            idx = 0
        elif card.queue == QueuedCards.LEARNING:
            idx = 1
        else:
            idx = 2
        return idx, counts

    @staticmethod
    def rating_from_ease(ease: int) -> CardAnswer.Rating.V:
        if ease == 1:
            return CardAnswer.AGAIN
        elif ease == 2:
            return CardAnswer.HARD
        elif ease == 3:
            return CardAnswer.GOOD
        else:
            return CardAnswer.EASY


@dataclass(frozen=True)
class StateMutation:
    """One custom scheduling invocation, with an immutable snapshot for HTTP readers."""

    key: str
    payload: bytes

    @classmethod
    def for_card(cls, info: V3CardInfo) -> StateMutation:
        return cls(key=secrets.token_hex(16), payload=info.scheduling_snapshot())


# The separate line after the user script protects against trailing JS comments.
# A successful write completes on the Qt thread. Only failures need a bridge
# message. Return a primitive so WebEngine can distinguish syntax errors.
RUN_STATE_MUTATION = """
anki.mutateNextCardStates('{key}', async (states, customData, ctx) => {{
    {js}
}}).catch(error => {{
    bridgeCommand('statesMutationFailed:{key}');
    throw error;
}});
true;
"""
