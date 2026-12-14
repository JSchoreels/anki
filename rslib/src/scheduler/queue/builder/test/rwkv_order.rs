// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use super::*;

#[test]
fn rwkv_descending_retrievability_gathers_new_cards() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_gather_order(&mut deck, NewCardGatherPriority::DescendingRetrievability);

    let first = CardAdder::new().add(&mut col)[0].id;
    let second = CardAdder::new().add(&mut col)[0].id;
    let unscored = CardAdder::new().add(&mut col)[0].id;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.10), (second, 0.80)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![second, first, unscored]);
    Ok(())
}

#[test]
fn rwkv_retrievability_gather_reuses_parent_scope_scores() -> Result<()> {
    let mut col = Collection::new();
    let parent = DeckAdder::new("Parent").add(&mut col);
    let mut child = DeckAdder::new("Parent::Child").add(&mut col);
    col.set_deck_gather_order(&mut child, NewCardGatherPriority::DescendingRetrievability);

    let first = CardAdder::new().deck(child.id).add(&mut col)[0].id;
    let second = CardAdder::new().deck(child.id).add(&mut col)[0].id;
    col.set_rwkv_review_queue_scores(parent.id, HashMap::from([(first, 0.10), (second, 0.80)]))?;

    assert_eq!(col.queue_as_ids(child.id), vec![second, first]);
    Ok(())
}

#[test]
fn rwkv_queue_rejects_scores_from_an_unrelated_scope() -> Result<()> {
    let mut col = Collection::new();
    let mut study_deck = DeckAdder::new("Study").add(&mut col);
    let prepared_deck = DeckAdder::new("Prepared").add(&mut col);
    col.set_deck_rwkv_instant_order(&mut study_deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let future_review = add_memory_state_card(
        &mut col,
        study_deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(prepared_deck.id, HashMap::from([(future_review, 0.10)]))?;

    assert!(col.queue_as_ids(study_deck.id).is_empty());
    Ok(())
}

#[test]
fn rwkv_retrievability_gather_is_not_overridden_by_new_card_sort_order() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    let mut conf = DeckConfig::default();
    conf.inner.new_card_gather_priority = NewCardGatherPriority::DescendingRetrievability as i32;
    conf.inner.new_card_sort_order = NewCardSortOrder::Template as i32;
    col.add_or_update_deck_config(&mut conf)?;
    deck.normal_mut().unwrap().config_id = conf.id.0;
    col.add_or_update_deck(&mut deck)?;

    let siblings = CardAdder::new().siblings(2).add(&mut col);
    let lower_template = siblings[0].id;
    let higher_template = siblings[1].id;
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(lower_template, 0.61), (higher_template, 0.83)]),
    )?;

    assert_eq!(
        col.queue_as_ids(deck.id),
        vec![higher_template, lower_template]
    );
    Ok(())
}

#[test]
fn rwkv_descending_retrievability_gathers_new_cards_across_child_decks() -> Result<()> {
    let mut col = Collection::new();
    let mut parent = DeckAdder::new("Parent").add(&mut col);
    let child1 = DeckAdder::new("Parent::Child 1").add(&mut col);
    let child2 = DeckAdder::new("Parent::Child 2").add(&mut col);
    let child3 = DeckAdder::new("Parent::Child 3").add(&mut col);
    col.set_deck_gather_order(&mut parent, NewCardGatherPriority::DescendingRetrievability);

    let card32 = CardAdder::new().deck(child1.id).add(&mut col)[0].id;
    let card33 = CardAdder::new().deck(child2.id).add(&mut col)[0].id;
    let card35 = CardAdder::new().deck(child3.id).add(&mut col)[0].id;
    col.set_rwkv_review_queue_scores(
        parent.id,
        HashMap::from([(card32, 0.32), (card33, 0.33), (card35, 0.35)]),
    )?;

    assert_eq!(col.queue_as_ids(parent.id), vec![card35, card33, card32]);
    Ok(())
}

#[test]
fn rwkv_ascending_retrievability_gathers_new_cards() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_gather_order(&mut deck, NewCardGatherPriority::AscendingRetrievability);

    let first = CardAdder::new().add(&mut col)[0].id;
    let second = CardAdder::new().add(&mut col)[0].id;
    let unscored = CardAdder::new().add(&mut col)[0].id;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.10), (second, 0.80)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![first, second, unscored]);
    Ok(())
}

#[test]
fn rwkv_instant_eligibility_applies_to_every_review_order() -> Result<()> {
    for order in [
        ReviewCardOrder::Day,
        ReviewCardOrder::DayThenDeck,
        ReviewCardOrder::DeckThenDay,
        ReviewCardOrder::IntervalsAscending,
        ReviewCardOrder::IntervalsDescending,
        ReviewCardOrder::EaseAscending,
        ReviewCardOrder::EaseDescending,
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::RetrievabilityDescending,
        ReviewCardOrder::RelativeOverdueness,
        ReviewCardOrder::Random,
        ReviewCardOrder::Added,
        ReviewCardOrder::ReverseAdded,
    ] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_rwkv_instant_order(&mut deck, order);

        let timing = col.timing_today()?;
        let _unscored_due = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 - 1,
            2 * 86_400,
            30.0,
        )?;
        let scored_due_above_target = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let scored_future_below_target = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + 7,
            2 * 86_400,
            30.0,
        )?;
        col.set_rwkv_review_queue_score_entries(
            deck.id,
            HashMap::from([
                (
                    scored_due_above_target,
                    RwkvReviewQueueScoreEntry {
                        retrievability: 0.80,
                        intervening_reviews: None,
                        target_retention: Some(0.75),
                    },
                ),
                (
                    scored_future_below_target,
                    RwkvReviewQueueScoreEntry {
                        retrievability: 0.20,
                        intervening_reviews: None,
                        target_retention: Some(0.75),
                    },
                ),
            ]),
        )?;

        assert_eq!(
            col.queue_as_ids(deck.id),
            vec![scored_future_below_target],
            "review order {order:?}"
        );
        assert_eq!(col.counts(), [0, 0, 1], "review order {order:?}");
    }
    Ok(())
}

#[test]
fn rwkv_relative_overdueness_uses_score_target_before_review_limit() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RelativeOverdueness,
        0.90,
    );
    col.set_deck_review_limit(deck.id, 1);

    let timing = col.timing_today()?;
    let higher_target = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let lower_target = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([
            (
                higher_target,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.90,
                    intervening_reviews: None,
                    target_retention: Some(0.95),
                },
            ),
            (
                lower_target,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.79,
                    intervening_reviews: None,
                    target_retention: Some(0.80),
                },
            ),
        ]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![higher_target]);
    Ok(())
}

#[test]
fn rwkv_same_day_reviews_may_ignore_review_limit() -> Result<()> {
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
        let first_due = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let second_due = add_memory_state_card(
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
            timing.days_elapsed as i32 + 1,
            2 * 86_400,
            30.0,
        )?;
        let mut card = col.storage.get_card(same_day)?.unwrap();
        card.last_review_time = Some(timing.now);
        col.storage.update_card(&card)?;
        col.add_review_log_today(same_day, timing)?;
        col.set_rwkv_review_queue_scores(
            deck.id,
            HashMap::from([(first_due, 0.20), (second_due, 0.30), (same_day, 0.10)]),
        )?;

        let queue = col.queue_as_ids(deck.id);
        assert_eq!(queue.len(), 2, "review order {order:?}");
        assert!(queue.contains(&same_day), "review order {order:?}");
        assert_eq!(
            queue.iter().filter(|card| **card != same_day).count(),
            1,
            "review order {order:?}"
        );

        col.set_deck_review_limit(deck.id, 0);
        assert_eq!(col.queue_as_ids(deck.id), vec![same_day]);

        col.set_deck_same_day_reviews_ignore_review_limit(deck.id, false);
        assert!(col.queue_as_ids(deck.id).is_empty());
    }
    Ok(())
}

#[test]
fn rwkv_instant_due_day_order_requires_scores() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::Day);

    let timing = col.timing_today()?;
    let _unscored_due = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 - 1,
        2 * 86_400,
        30.0,
    )?;
    let scored_future = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([(
            scored_future,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.20,
                intervening_reviews: None,
                target_retention: Some(0.75),
            },
        )]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![scored_future]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_can_include_future_review_cards() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    let other_deck = col.get_or_create_normal_deck("Other")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let due_review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let future_review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let inactive_deck_review = add_memory_state_card(
        &mut col,
        other_deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([
            (due_review, 0.90),
            (future_review, 0.10),
            (inactive_deck_review, 0.01),
        ]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![future_review, due_review]);
    assert_eq!(col.counts(), [0, 0, 2]);
    Ok(())
}

#[test]
fn instant_distinguishes_custom_steps_from_legacy_generated_timers() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.70,
    );
    let timing = col.timing_today()?;
    for queue in [CardQueue::Learn, CardQueue::DayLearn, CardQueue::Review] {
        let mut card = Card::new(NoteId(1), 0, deck.id, 0);
        card.ctype = CardType::Relearn;
        card.queue = queue;
        card.last_review_time = Some(timing.now);
        card.review_step_secs = (queue == CardQueue::Review).then_some(3241);
        card.due = if queue == CardQueue::Learn {
            timing.now.adding_secs(3241).0 as i32
        } else {
            timing.days_elapsed as i32 + 1
        };
        card.remaining_steps = 1000;
        col.add_card(&mut card)?;
        col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card.id, 0.41)]))?;
        assert_eq!(col.queue_as_ids(deck.id), vec![card.id]);
        col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card.id, 0.83)]))?;
        assert!(col.queue_as_ids(deck.id).is_empty());
        card.remaining_steps = 1001;
        col.storage.update_card(&card)?;
        col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card.id, 0.41)]))?;
        assert!(col.queue_as_ids(deck.id).is_empty());
    }
    Ok(())
}

#[test]
fn rwkv_retrievability_order_skips_due_reviews_without_scores() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let _due_review_without_score = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let future_review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(future_review, 0.10)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![future_review]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_continues_after_an_ineligible_ranked_chunk() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.90,
    );
    col.set_deck_review_limit(deck.id, 1);

    let timing = col.timing_today()?;
    let mut scores = HashMap::new();
    for index in 0..=gathering::RWKV_REVIEW_GATHER_MIN_CHUNK_SIZE {
        let card_id = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let in_first_chunk = index < gathering::RWKV_REVIEW_GATHER_MIN_CHUNK_SIZE;
        scores.insert(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: if in_first_chunk { 0.10 } else { 0.20 },
                intervening_reviews: None,
                target_retention: Some(if in_first_chunk { 0.05 } else { 0.50 }),
            },
        );
    }
    let expected = *scores.keys().max().unwrap();
    col.set_rwkv_review_queue_score_entries(deck.id, scores)?;

    assert_eq!(col.queue_as_ids(deck.id), vec![expected]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_excludes_scores_above_desired_retention() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );

    let timing = col.timing_today()?;
    let due_high_rwkv_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let future_low_rwkv_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    for card_id in [due_high_rwkv_r, future_low_rwkv_r] {
        let mut card = col.storage.get_card(card_id)?.unwrap();
        card.desired_retention = None;
        col.storage.update_card(&card)?;
    }
    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(due_high_rwkv_r, 0.80), (future_low_rwkv_r, 0.20)]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![future_low_rwkv_r]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}
