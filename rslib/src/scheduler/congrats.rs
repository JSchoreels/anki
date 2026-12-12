// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use crate::decks::tree::get_deck_in_tree;
use crate::prelude::*;
use crate::storage::card::learnable::learnable_suspended_filter;

#[derive(Debug)]
pub(crate) struct CongratsInfo {
    pub learn_count: u32,
    pub next_learn_due: u32,
    pub review_remaining: bool,
    pub new_remaining: bool,
    pub have_sched_buried: bool,
    pub have_user_buried: bool,
}

impl Collection {
    pub fn congrats_info(&mut self) -> Result<anki_proto::scheduler::CongratsInfoResponse> {
        let deck = self.get_current_deck()?;
        let timing = self.timing_today()?;
        let mut info = self
            .storage
            .congrats_info(&deck, timing.days_elapsed, timing.now)?;
        if !info.new_remaining {
            let configs = self.storage.get_deck_config_map()?;
            if configs
                .values()
                .any(|c| c.inner.include_suspended_cards_in_learnable_pool)
            {
                let decks = self.storage.get_decks_map()?;
                let scope = self.storage.deck_id_with_children(&deck)?;
                if let Some(filter) =
                    learnable_suspended_filter(scope.into_iter(), &decks, &configs, timing)
                {
                    info.new_remaining = self.storage.have_learnable_suspended_cards(&filter)?;
                }
            }
        }
        if let Some(held_back) = self.rwkv_instant_reviews_held_back(&deck, timing.now)? {
            info.review_remaining = held_back;
        }
        let is_filtered_deck = deck.is_filtered();
        let deck_description = deck.rendered_description();
        let secs_until_next_learn = if info.next_learn_due == 0 {
            // signal to the frontend that no learning cards are due later
            86_400
        } else {
            ((info.next_learn_due as i64) - self.learn_ahead_secs() as i64 - TimestampSecs::now().0)
                .max(60) as u32
        };
        Ok(anki_proto::scheduler::CongratsInfoResponse {
            learn_remaining: info.learn_count,
            review_remaining: info.review_remaining,
            new_remaining: info.new_remaining,
            have_sched_buried: info.have_sched_buried,
            have_user_buried: info.have_user_buried,
            is_filtered_deck,
            secs_until_next_learn,
            bridge_commands_supported: true,
            deck_description,
        })
    }

    /// For a deck studied with RWKV-Instant, whether the review limit is
    /// holding back reviews: RWKV-Instant, not the FSRS due date, decides which
    /// reviews are due there (anki-rwkv issue #7). Uses the deck list's counts,
    /// as Custom study's available review count does. None for other decks.
    fn rwkv_instant_reviews_held_back(
        &mut self,
        deck: &Deck,
        now: TimestampSecs,
    ) -> Result<Option<bool>> {
        let Some(config_id) = deck.config_id() else {
            return Ok(None);
        };
        let instant = self
            .storage
            .get_deck_config(config_id)?
            .is_some_and(|config| config.inner.rwkv_review_instant_order_enabled);
        if !instant {
            return Ok(None);
        }
        Ok(get_deck_in_tree(self.deck_tree(Some(now))?, deck.id)
            .map(|node| node.review_uncapped_including_children > node.review_count))
    }
}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn empty() {
        let mut col = Collection::new();
        let info = col.congrats_info().unwrap();
        assert_eq!(
            info,
            anki_proto::scheduler::CongratsInfoResponse {
                learn_remaining: 0,
                review_remaining: false,
                new_remaining: false,
                have_sched_buried: false,
                have_user_buried: false,
                is_filtered_deck: false,
                secs_until_next_learn: 86_400,
                bridge_commands_supported: true,
                deck_description: "".to_string()
            }
        )
    }
}
