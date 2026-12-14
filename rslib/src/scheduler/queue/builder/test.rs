// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

mod fsrs_order;
mod rwkv_limits;
mod rwkv_order;
mod rwkv_scores;

use std::collections::HashMap;
use std::collections::HashSet;

use anki_proto::deck_config::deck_config::config::NewCardGatherPriority;
use anki_proto::deck_config::deck_config::config::NewCardSortOrder;
use fsrs::DEFAULT_PARAMETERS;

use super::*;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::deckconfig::FsrsVersion;
use crate::revlog::RevlogEntry;
use crate::revlog::RevlogReviewKind;
use crate::scheduler::queue::RwkvReviewPotential;
use crate::search::SortMode;

impl Collection {
    fn add_review_log_today(&mut self, card_id: CardId, timing: SchedTimingToday) -> Result<()> {
        self.storage.add_revlog_entry(
            &RevlogEntry {
                id: timing.now.as_millis().into(),
                cid: card_id,
                button_chosen: 3,
                interval: 1,
                review_kind: RevlogReviewKind::Review,
                ..Default::default()
            },
            true,
        )?;
        Ok(())
    }

    fn set_deck_gather_order(&mut self, deck: &mut Deck, order: NewCardGatherPriority) {
        let mut conf = DeckConfig::default();
        conf.inner.new_card_gather_priority = order as i32;
        conf.inner.new_card_sort_order = NewCardSortOrder::NoSort as i32;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_new_limit(&mut self, deck: &mut Deck, new_limit: u32) {
        let mut conf = DeckConfig::default();
        conf.inner.new_per_day = new_limit;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_review_limit(&mut self, deck: DeckId, limit: u32) {
        let dcid = self.get_deck(deck).unwrap().unwrap().config_id().unwrap();
        let mut conf = self.get_deck_config(dcid, false).unwrap().unwrap();
        conf.inner.reviews_per_day = limit;
        self.add_or_update_deck_config(&mut conf).unwrap();
    }

    fn set_deck_fsrs7_defaults(&mut self, deck: DeckId) {
        let config_id = self.get_deck(deck).unwrap().unwrap().config_id().unwrap();
        let mut config = self.get_deck_config(config_id, false).unwrap().unwrap();
        config.inner.fsrs_version = FsrsVersion::Seven as i32;
        config.inner.fsrs_params_7 = DEFAULT_PARAMETERS.to_vec();
        self.add_or_update_deck_config(&mut config).unwrap();
    }

    fn queue_as_deck_and_template(&mut self, deck_id: DeckId) -> Vec<(DeckId, u16)> {
        self.build_queues(deck_id)
            .unwrap()
            .iter()
            .map(|entry| {
                let card = self.storage.get_card(entry.card_id()).unwrap().unwrap();
                (card.deck_id, card.template_idx)
            })
            .collect()
    }

    fn set_deck_review_order(&mut self, deck: &mut Deck, order: ReviewCardOrder) {
        let mut conf = DeckConfig::default();
        conf.inner.review_order = order as i32;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_rwkv_instant_order(&mut self, deck: &mut Deck, order: ReviewCardOrder) {
        let mut conf = DeckConfig::default();
        conf.inner.review_order = order as i32;
        conf.inner.rwkv_review_enabled = false;
        conf.inner.rwkv_review_instant_order_enabled = true;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_rwkv_review_order_with_desired_retention(
        &mut self,
        deck: &mut Deck,
        order: ReviewCardOrder,
        desired_retention: f32,
    ) {
        self.set_deck_rwkv_review_order_with_options(deck, order, desired_retention, false);
    }

    fn set_deck_rwkv_review_order_with_options(
        &mut self,
        deck: &mut Deck,
        order: ReviewCardOrder,
        desired_retention: f32,
        allow_same_day_review: bool,
    ) {
        let mut conf = DeckConfig::default();
        conf.inner.review_order = order as i32;
        conf.inner.rwkv_review_enabled = true;
        conf.inner.rwkv_review_instant_order_enabled = true;
        conf.inner.desired_retention = desired_retention;
        self.set_config_bool(
            BoolKey::FsrsShortTermWithStepsEnabled,
            allow_same_day_review,
            false,
        )
        .unwrap();
        conf.inner.rwkv_review_min_intervening_reviews = 0;
        conf.inner.rwkv_review_min_elapsed_secs = 0;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_rwkv_review_order_with_repeat_guards(
        &mut self,
        deck: &mut Deck,
        order: ReviewCardOrder,
        desired_retention: f32,
        min_intervening_reviews: u32,
        min_elapsed_secs: u32,
    ) {
        let mut conf = DeckConfig::default();
        conf.inner.review_order = order as i32;
        conf.inner.rwkv_review_enabled = true;
        conf.inner.rwkv_review_instant_order_enabled = true;
        conf.inner.desired_retention = desired_retention;
        self.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)
            .unwrap();
        conf.inner.rwkv_review_min_intervening_reviews = min_intervening_reviews;
        conf.inner.rwkv_review_min_elapsed_secs = min_elapsed_secs;
        self.add_or_update_deck_config(&mut conf).unwrap();
        deck.normal_mut().unwrap().config_id = conf.id.0;
        self.add_or_update_deck(deck).unwrap();
    }

    fn set_deck_rwkv_minimum_reviews(&mut self, deck: DeckId, minimum: u32) {
        let config_id = self.get_deck(deck).unwrap().unwrap().config_id().unwrap();
        let mut config = self.get_deck_config(config_id, false).unwrap().unwrap();
        config.inner.rwkv_review_minimum_reviews_per_day = minimum;
        self.add_or_update_deck_config(&mut config).unwrap();
    }

    fn set_deck_same_day_reviews_ignore_review_limit(&mut self, deck: DeckId, enabled: bool) {
        let config_id = self.get_deck(deck).unwrap().unwrap().config_id().unwrap();
        let mut config = self.get_deck_config(config_id, false).unwrap().unwrap();
        config.inner.same_day_reviews_ignore_review_limit = enabled;
        self.add_or_update_deck_config(&mut config).unwrap();
    }

    fn queue_as_due_and_ivl(&mut self, deck_id: DeckId) -> Vec<(i32, u32)> {
        self.build_queues(deck_id)
            .unwrap()
            .iter()
            .map(|entry| {
                let card = self.storage.get_card(entry.card_id()).unwrap().unwrap();
                (card.due, card.interval)
            })
            .collect()
    }

    fn queue_as_ids(&mut self, deck_id: DeckId) -> Vec<CardId> {
        self.build_queues(deck_id)
            .unwrap()
            .iter()
            .map(|entry| entry.card_id())
            .collect()
    }

    fn queued_card_ids(&mut self, fetch_limit: usize) -> Result<Vec<CardId>> {
        Ok(self
            .get_queued_cards(fetch_limit, false, true)?
            .cards
            .into_iter()
            .map(|queued| queued.card.id)
            .collect())
    }
}

fn add_memory_state_card(
    col: &mut Collection,
    deck_id: DeckId,
    queue: CardQueue,
    ctype: CardType,
    due: i32,
    elapsed_secs: i64,
    stability: f32,
) -> Result<CardId> {
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    note.set_field(0, "foo")?;
    col.add_note(&mut note, deck_id)?;
    let mut card = col.storage.get_card_by_ordinal(note.id, 0)?.unwrap();
    card.ctype = ctype;
    card.queue = queue;
    card.due = due;
    card.interval = 1;
    card.memory_state = Some(FsrsMemoryState {
        stability,
        stability_internal: stability,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.desired_retention = Some(0.9);
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-elapsed_secs));
    col.storage.update_card(&card)?;
    Ok(card.id)
}

#[test]
fn queued_cards_can_skip_scheduling_states() {
    let mut col = Collection::new();
    CardAdder::new().add(&mut col);

    let queued = col.get_queued_cards(1, false, true).unwrap();
    assert_eq!(queued.cards.len(), 1);
    assert!(queued.cards[0].states.is_none());

    let queued = col.get_queued_cards(1, false, false).unwrap();
    assert_eq!(queued.cards.len(), 1);
    assert!(queued.cards[0].states.is_some());
}

#[test]
fn preserved_current_card_reuses_rebuilt_rwkv_queue() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let current = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let next = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let last = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(current, 0.10), (next, 0.20), (last, 0.30)]),
    )?;
    assert_eq!(col.queued_card_ids(1)?, vec![current]);

    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(current, 0.80), (next, 0.10), (last, 0.20)]),
    )?;
    let counts = col.rebuild_queued_cards_preserving_current_card(current)?;
    assert!(counts.cards.is_empty());
    assert_eq!(
        (counts.new_count, counts.learning_count, counts.review_count),
        (0, 0, 3)
    );

    let cached = col.state.card_queues.as_ref().unwrap();
    let build_time = cached.build_time;
    assert_eq!(cached.shown_top_card, Some(current));
    assert_eq!(cached.main.front().unwrap().id, current);

    let restored = col.get_queued_cards(1, false, true)?;
    assert_eq!(restored.cards[0].card.id, current);
    assert_eq!(restored.review_count, 3);

    col.answer_good();
    let next_card = col.get_queued_cards(1, false, true)?;
    assert_eq!(next_card.cards[0].card.id, next);
    assert_eq!(
        col.state.card_queues.as_ref().unwrap().build_time,
        build_time
    );
    Ok(())
}

#[test]
fn preserved_current_card_outside_selected_deck_is_ignored() -> Result<()> {
    let mut col = Collection::new();
    let selected_deck = col.get_or_create_normal_deck("Selected")?;
    let other_deck = col.get_or_create_normal_deck("Other")?;
    col.set_current_deck(selected_deck.id)?;
    let selected_card = CardAdder::new().deck(selected_deck.id).add(&mut col)[0].id;
    let other_card = CardAdder::new().deck(other_deck.id).add(&mut col)[0].id;

    let counts = col.rebuild_queued_cards_preserving_current_card(other_card)?;

    assert_eq!(counts.new_count, 1);
    assert_eq!(col.queued_card_ids(10)?, vec![selected_card]);
    Ok(())
}

#[test]
fn queue_tolerates_missing_intermediate_parent_deck() -> Result<()> {
    let mut col = Collection::new();
    let root = col.get_or_create_normal_deck("Root")?;
    let missing_parent = col.get_or_create_normal_deck("Root::Missing")?;
    let leaf = col.get_or_create_normal_deck("Root::Missing::Leaf")?;
    col.storage.remove_deck(missing_parent.id)?;
    col.set_current_deck(root.id)?;
    let card_id = CardAdder::new().deck(leaf.id).add(&mut col)[0].id;

    assert_eq!(col.queued_card_ids(10)?, vec![card_id]);
    Ok(())
}

#[test]
fn preserved_current_card_applies_sibling_burying_first() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    let config_id = deck.config_id().unwrap();
    let mut config = col.get_deck_config(config_id, false)?.unwrap();
    config.inner.bury_reviews = true;
    col.add_or_update_deck_config(&mut config)?;

    let siblings = CardAdder::new()
        .siblings(2)
        .deck(deck.id)
        .due_dates(["0", "0"])
        .add(&mut col);
    let current = siblings[0].id;
    let sibling = siblings[1].id;
    let unrelated = CardAdder::new()
        .deck(deck.id)
        .due_dates(["0"])
        .add(&mut col)[0]
        .id;
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(current, 0.10), (sibling, 0.20), (unrelated, 0.30)]),
    )?;
    assert_eq!(col.queued_card_ids(1)?, vec![current]);

    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(current, 0.80), (sibling, 0.10), (unrelated, 0.20)]),
    )?;
    let counts = col.rebuild_queued_cards_preserving_current_card(current)?;
    assert_eq!(counts.review_count, 2);
    assert_eq!(col.queued_card_ids(10)?, vec![current, unrelated]);
    Ok(())
}

#[test]
fn preserved_current_new_card_reserves_review_capacity() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    let config_id = deck.config_id().unwrap();
    let mut config = col.get_deck_config(config_id, false)?.unwrap();
    config.inner.new_mix = ReviewMix::BeforeReviews as i32;
    config.inner.new_per_day = 1;
    config.inner.reviews_per_day = 2;
    col.add_or_update_deck_config(&mut config)?;

    let current = CardAdder::new().deck(deck.id).add(&mut col)[0].id;
    let timing = col.timing_today()?;
    let first_review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let second_review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(first_review, 0.95), (second_review, 0.95)]),
    )?;
    assert_eq!(col.queued_card_ids(1)?, vec![current]);

    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(first_review, 0.10), (second_review, 0.20)]),
    )?;
    let counts = col.rebuild_queued_cards_preserving_current_card(current)?;
    assert_eq!(
        (counts.new_count, counts.learning_count, counts.review_count),
        (1, 0, 1)
    );

    col.answer_good();
    let next_card = col.get_queued_cards(1, false, true)?;
    assert_eq!(next_card.cards[0].card.id, first_review);
    Ok(())
}

#[test]
fn should_build_empty_queue_if_limit_is_reached() {
    let mut col = Collection::new();
    CardAdder::new().due_dates(["0"]).add(&mut col);
    col.set_deck_review_limit(DeckId(1), 0);
    assert_eq!(col.queue_as_deck_and_template(DeckId(1)), vec![]);
}

#[test]
fn new_queue_building() -> Result<()> {
    let mut col = Collection::new();

    // parent
    // ┣━━child━━grandchild
    // ┗━━child_2
    let mut parent = DeckAdder::new("parent").add(&mut col);
    let mut child = DeckAdder::new("parent::child").add(&mut col);
    let child_2 = DeckAdder::new("parent::child_2").add(&mut col);
    let grandchild = DeckAdder::new("parent::child::grandchild").add(&mut col);

    // add 2 new cards to each deck
    for deck in [&parent, &child, &child_2, &grandchild] {
        CardAdder::new().siblings(2).deck(deck.id).add(&mut col);
    }

    // set child's new limit to 3, which should affect grandchild
    col.set_deck_new_limit(&mut child, 3);

    // depth-first tree order
    col.set_deck_gather_order(&mut parent, NewCardGatherPriority::Deck);
    let cards = vec![
        (parent.id, 0),
        (parent.id, 1),
        (child.id, 0),
        (child.id, 1),
        (grandchild.id, 0),
        (child_2.id, 0),
        (child_2.id, 1),
    ];
    assert_eq!(col.queue_as_deck_and_template(parent.id), cards);

    // insertion order
    col.set_deck_gather_order(&mut parent, NewCardGatherPriority::LowestPosition);
    let cards = vec![
        (parent.id, 0),
        (parent.id, 1),
        (child.id, 0),
        (child.id, 1),
        (child_2.id, 0),
        (child_2.id, 1),
        (grandchild.id, 0),
    ];
    assert_eq!(col.queue_as_deck_and_template(parent.id), cards);

    // inverted insertion order, but sibling order is preserved
    col.set_deck_gather_order(&mut parent, NewCardGatherPriority::HighestPosition);
    let cards = vec![
        (grandchild.id, 0),
        (grandchild.id, 1),
        (child_2.id, 0),
        (child_2.id, 1),
        (child.id, 0),
        (parent.id, 0),
        (parent.id, 1),
    ];
    assert_eq!(col.queue_as_deck_and_template(parent.id), cards);

    Ok(())
}

#[test]
fn review_queue_building() -> Result<()> {
    let mut col = Collection::new();

    let mut deck = col.get_or_create_normal_deck("Default").unwrap();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut cards = vec![];

    // relative overdueness
    let expected_queue = vec![
        (-150, 1),
        (-100, 1),
        (-50, 1),
        (-150, 5),
        (-100, 5),
        (-50, 5),
        (-150, 20),
        (-150, 20),
        (-100, 20),
        (-50, 20),
        (-150, 100),
        (-100, 100),
        (-50, 100),
        (0, 1),
        (0, 5),
        (0, 20),
        (0, 100),
    ];
    for t in expected_queue.iter() {
        let mut note = nt.new_note();
        note.set_field(0, "foo")?;
        note.id.0 = 0;
        col.add_note(&mut note, deck.id)?;
        let mut card = col.storage.get_card_by_ordinal(note.id, 0)?.unwrap();
        card.interval = t.1;
        card.due = t.0;
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        cards.push(card);
    }
    col.update_cards_maybe_undoable(cards, false)?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RelativeOverdueness);
    assert_eq!(col.queue_as_due_and_ivl(deck.id), expected_queue);

    Ok(())
}

#[test]
fn random_reviews_resample_full_pool_before_parent_limit() -> Result<()> {
    for rwkv in [false, true] {
        let mut col = Collection::new();
        let mut parent = DeckAdder::new("Parent").add(&mut col);
        let children = [
            DeckAdder::new("Parent::A").add(&mut col),
            DeckAdder::new("Parent::B").add(&mut col),
        ];
        if rwkv {
            col.set_deck_rwkv_instant_order(&mut parent, ReviewCardOrder::Random);
        } else {
            col.set_deck_review_order(&mut parent, ReviewCardOrder::Random);
        }
        col.set_deck_review_limit(parent.id, 1);
        let today = col.timing_today()?.days_elapsed as i32;
        let mut eligible = HashSet::new();
        let mut scores = HashMap::new();
        for child in &children {
            for index in 0..4 {
                let id = add_memory_state_card(
                    &mut col,
                    child.id,
                    CardQueue::Review,
                    CardType::Review,
                    today,
                    2 * 86_400,
                    30.0,
                )?;
                if !rwkv || index != 0 {
                    eligible.insert(id);
                }
                scores.insert(id, if index == 0 { 0.99 } else { 0.20 });
            }
        }
        if rwkv {
            col.set_rwkv_review_queue_scores(parent.id, scores)?;
        }
        let mut seen = HashSet::new();
        // No card data changes between builds: the old hash order always
        // returned the same card. The generous sample avoids flaky tests
        // without attempting to certify a statistical distribution.
        for _ in 0..256 {
            let ids = col.queue_as_ids(parent.id);
            assert_eq!(ids.len(), 1);
            assert!(eligible.contains(&ids[0]));
            seen.insert(ids[0]);
        }
        assert_eq!(seen, eligible, "RWKV enabled: {rwkv}");
    }
    Ok(())
}

#[test]
fn preserved_same_day_review_does_not_use_review_limit() -> Result<()> {
    for order in [
        ReviewCardOrder::Day,
        ReviewCardOrder::RetrievabilityAscending,
    ] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_rwkv_review_order_with_options(&mut deck, order, 0.75, true);
        col.set_deck_same_day_reviews_ignore_review_limit(deck.id, true);
        col.set_deck_review_limit(deck.id, 1);

        let timing = col.timing_today()?;
        let interday = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let same_day = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let mut card = col.storage.get_card(same_day)?.unwrap();
        card.last_review_time = Some(timing.now);
        col.storage.update_card(&card)?;
        col.add_review_log_today(same_day, timing)?;
        col.set_rwkv_review_queue_scores(
            deck.id,
            HashMap::from([(interday, 0.20), (same_day, 0.30)]),
        )?;

        let current = col.storage.get_card(same_day)?.unwrap();
        let queue: Vec<_> = col
            .build_queues_with_current_card(deck.id, Some(&current))?
            .iter()
            .map(|entry| entry.card_id())
            .collect();
        assert_eq!(queue, vec![same_day, interday], "review order {order:?}");
    }
    Ok(())
}

#[test]
fn fsrs_same_day_reviews_may_ignore_review_limit() -> Result<()> {
    for order in [
        ReviewCardOrder::Day,
        ReviewCardOrder::RetrievabilityAscending,
    ] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_review_order(&mut deck, order);
        col.set_deck_same_day_reviews_ignore_review_limit(deck.id, true);
        col.set_deck_review_limit(deck.id, 0);

        let timing = col.timing_today()?;
        let same_day = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        col.add_review_log_today(same_day, timing)?;

        assert_eq!(col.queue_as_ids(deck.id), vec![same_day], "{order:?}");

        col.set_deck_same_day_reviews_ignore_review_limit(deck.id, false);
        assert!(col.queue_as_ids(deck.id).is_empty(), "{order:?}");
    }
    Ok(())
}

impl Collection {
    fn card_queue_len(&mut self) -> usize {
        self.get_queued_cards(5, false, false).unwrap().cards.len()
    }
}

#[test]
fn new_card_potentially_burying_review_card() {
    let mut col = Collection::new();
    // add one new and one review card
    CardAdder::new().siblings(2).due_dates(["0"]).add(&mut col);
    // Potentially problematic config: New cards are shown first and would bury
    // review siblings. This poses a problem because we gather review cards first.
    col.update_default_deck_config(|config| {
        config.new_mix = ReviewMix::BeforeReviews as i32;
        config.bury_new = false;
        config.bury_reviews = true;
    });

    let old_queue_len = col.card_queue_len();
    col.answer_easy();
    col.clear_study_queues();

    // The number of cards in the queue must decrease by exactly 1, either because
    // no burying was performed, or the first built queue anticipated it and didn't
    // include the buried card.
    assert_eq!(col.card_queue_len(), old_queue_len - 1);
}

#[test]
fn new_cards_may_ignore_review_limit() {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::NewCardsIgnoreReviewLimit, true, false)
        .unwrap();
    col.update_default_deck_config(|config| {
        config.reviews_per_day = 0;
    });
    CardAdder::new().add(&mut col);

    // review limit doesn't apply to new card
    assert_eq!(col.card_queue_len(), 1);
}

#[test]
fn reviews_dont_affect_new_limit_before_review_limit_is_reached() {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.new_per_day = 1;
    });
    CardAdder::new().siblings(2).due_dates(["0"]).add(&mut col);
    assert_eq!(col.card_queue_len(), 2);
}

#[test]
fn may_apply_parent_limits() {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::ApplyAllParentLimits, true, false)
        .unwrap();
    col.update_default_deck_config(|config| {
        config.new_per_day = 0;
    });
    let child = DeckAdder::new("Default::child")
        .with_config(|_| ())
        .add(&mut col);
    CardAdder::new().deck(child.id).add(&mut col);
    col.set_current_deck(child.id).unwrap();
    assert_eq!(col.card_queue_len(), 0);
}
