// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use super::*;

pub struct PostAnswerState {
    pub card_id: CardId,
    pub new_state: CardState,
}

impl Collection {
    pub(crate) fn answer_again(&mut self) -> PostAnswerState {
        self.answer(|states| states.again, Rating::Again).unwrap()
    }

    #[allow(dead_code)]
    pub(crate) fn answer_hard(&mut self) -> PostAnswerState {
        self.answer(|states| states.hard, Rating::Hard).unwrap()
    }

    pub(crate) fn answer_good(&mut self) -> PostAnswerState {
        self.answer(|states| states.good, Rating::Good).unwrap()
    }

    pub(crate) fn answer_easy(&mut self) -> PostAnswerState {
        self.answer(|states| states.easy, Rating::Easy).unwrap()
    }

    fn answer<F>(&mut self, get_state: F, rating: Rating) -> Result<PostAnswerState>
    where
        F: FnOnce(&SchedulingStates) -> CardState,
    {
        let queued = self.get_next_card()?.unwrap();
        let states = queued.states.expect("queued card has scheduling states");
        let new_state = get_state(&states);
        self.answer_card(&mut CardAnswer {
            card_id: queued.card.id,
            current_state: states.current,
            new_state,
            rating,
            answered_at: TimestampMillis::now(),
            milliseconds_taken: 0,
            custom_data: None,
            desired_retention_override: None,
            desired_retention_override_is_final: false,
            rwkv_s90: None,
            rwkv_retrievability: None,
            rwkv_review_kind: None,
            from_queue: true,
        })?;
        Ok(PostAnswerState {
            card_id: queued.card.id,
            new_state,
        })
    }
}
