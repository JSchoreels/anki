// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use super::*;

#[test]
fn answered_card_score_patch_preserves_retained_queue() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let queued_card = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let answered_card = CardId(9_999_999_999);
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([
            (queued_card, RwkvReviewQueueScoreEntry::new(0.50)),
            (
                answered_card,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.20,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
        ]),
    )?;
    col.get_queued_cards(1, false, true)?;
    let build_time = col.state.card_queues.as_ref().unwrap().build_time;

    col.patch_answered_card_rwkv_review_queue_score_entry(
        deck.id,
        answered_card,
        Some(RwkvReviewQueueScoreEntry {
            retrievability: 0.80,
            intervening_reviews: Some(1),
            target_retention: Some(0.75),
        }),
    )?;

    assert_eq!(
        col.state.card_queues.as_ref().unwrap().build_time,
        build_time
    );
    let scores = col
        .rwkv_review_queue_scores(deck.id, timing.days_elapsed)
        .unwrap();
    assert_eq!(scores[&answered_card].retrievability, 0.80);
    assert!(col
        .patch_answered_card_rwkv_review_queue_score_entry(
            deck.id,
            queued_card,
            Some(RwkvReviewQueueScoreEntry::new(0.50)),
        )
        .is_err());
    Ok(())
}

#[test]
fn eligible_answered_card_score_patch_invalidates_retained_queue() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_options(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        true,
    );
    let timing = col.timing_today()?;
    let answered_card = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let remaining_card = add_memory_state_card(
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
        HashMap::from([(answered_card, 0.10), (remaining_card, 0.20)]),
    )?;
    assert_eq!(col.queued_card_ids(1)?, vec![answered_card]);
    col.state
        .card_queues
        .as_mut()
        .unwrap()
        .pop_entry(answered_card)?;
    let mut card = col.storage.get_card(answered_card)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;

    col.patch_answered_card_rwkv_review_queue_score_entry(
        deck.id,
        answered_card,
        Some(RwkvReviewQueueScoreEntry {
            retrievability: 0.10,
            intervening_reviews: Some(0),
            target_retention: Some(0.75),
        }),
    )?;

    assert!(col.state.card_queues.is_none());
    Ok(())
}

#[test]
fn deferred_answered_card_patch_rebuilds_when_repeat_guard_is_ready() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_repeat_guards(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        2,
        0,
    );
    let timing = col.timing_today()?;
    let answered_card = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let remaining_card = add_memory_state_card(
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
        HashMap::from([(answered_card, 0.10), (remaining_card, 0.20)]),
    )?;
    assert_eq!(col.queued_card_ids(1)?, vec![answered_card]);
    col.state
        .card_queues
        .as_mut()
        .unwrap()
        .pop_entry(answered_card)?;
    let mut card = col.storage.get_card(answered_card)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;

    col.patch_answered_card_rwkv_review_queue_score_entry(
        deck.id,
        answered_card,
        Some(RwkvReviewQueueScoreEntry {
            retrievability: 0.10,
            intervening_reviews: Some(0),
            target_retention: Some(0.75),
        }),
    )?;
    assert!(col.state.card_queues.is_some());

    col.update_rwkv_review_queue_intervening_reviews(deck.id, HashMap::from([(answered_card, 2)]))?;

    assert!(col.state.card_queues.is_none());
    Ok(())
}

#[test]
fn rwkv_retrievability_order_uses_card_desired_retention_override() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.desired_retention = Some(0.85);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.80)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_excludes_scores_above_card_desired_retention() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.90,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.desired_retention = Some(0.90);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.60,
                intervening_reviews: None,
                target_retention: Some(0.50),
            },
        )]),
    )?;

    assert!(col.queue_as_ids(deck.id).is_empty());
    assert_eq!(col.counts(), [0, 0, 0]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_ignores_fsrs_same_day_toggle() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.20)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_can_allow_same_day_reviews() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_options(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        true,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.20)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_instant_is_independent_of_fsrs_same_day_settings() -> Result<()> {
    for order in [
        ReviewCardOrder::Day,
        ReviewCardOrder::RetrievabilityAscending,
    ] {
        for (fsrs_enabled, legacy_allow_same_day) in
            [(false, false), (false, true), (true, false), (true, true)]
        {
            for skip_learning_queues in [false, true] {
                for allow_same_day in [false, true] {
                    let mut col = Collection::new();
                    col.set_config_bool(BoolKey::Fsrs, fsrs_enabled, false)?;
                    col.set_config_bool(
                        BoolKey::FsrsLearningQueuesDisabled,
                        skip_learning_queues,
                        false,
                    )?;
                    let mut deck = col.get_or_create_normal_deck("Default")?;
                    col.set_deck_rwkv_review_order_with_options(
                        &mut deck,
                        order,
                        0.75,
                        allow_same_day,
                    );
                    let mut config = col
                        .get_deck_config(deck.config_id().unwrap(), false)?
                        .unwrap();
                    config.inner.rwkv_review_allow_same_day_review = legacy_allow_same_day;
                    col.add_or_update_deck_config(&mut config)?;
                    // Daily minimums must not pull a blocked repeat back into the queue.
                    col.set_deck_rwkv_minimum_reviews(deck.id, 10);

                    let timing = col.timing_today()?;
                    let card_id = add_memory_state_card(
                        &mut col,
                        deck.id,
                        CardQueue::Review,
                        CardType::Review,
                        timing.days_elapsed as i32 + 1,
                        0,
                        1.0,
                    )?;
                    let mut card = col.storage.get_card(card_id)?.unwrap();
                    card.last_review_time = Some(timing.now);
                    col.storage.update_card(&card)?;
                    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.20)]))?;
                    col.set_rwkv_stats_graph_score_entries(
                        "is:rwkv:due".into(),
                        HashMap::from([(
                            card_id,
                            crate::collection::RwkvStatsGraphScoreEntry {
                                retrievability: 0.20,
                                curve_retrievability: None,
                                intervening_reviews: None,
                                target_retention: None,
                                curve_due: false,
                            },
                        )]),
                        true,
                    )?;

                    let expected = vec![card_id];
                    assert_eq!(col.queue_as_ids(deck.id), expected);
                    assert_eq!(col.counts(), [0, 0, 1]);
                    let tree = col.deck_tree(Some(timing.now))?;
                    assert_eq!(tree.children[0].review_count, 1);
                    assert_eq!(
                        col.search_cards("is:rwkv:due", SortMode::NoOrder)?,
                        expected
                    );

                    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.95)]))?;
                    assert_eq!(col.queue_as_ids(deck.id), expected);

                    // The day begins at the configured rollover, not midnight.
                    card.last_review_time = Some(timing.next_day_at.adding_secs(-86_401));
                    col.storage.update_card(&card)?;
                    col.clear_study_queues();
                    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
                }
            }
        }
    }
    Ok(())
}

#[test]
fn rwkv_retrievability_order_requires_min_intervening_reviews() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_repeat_guards(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        2,
        0,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.20,
                intervening_reviews: Some(1),
                target_retention: None,
            },
        )]),
    )?;

    assert!(col.queue_as_ids(deck.id).is_empty());
    assert_eq!(col.counts(), [0, 0, 0]);

    // The same published count stops applying once the answer is from an
    // earlier study day.
    let day_start = timing.next_day_at.adding_secs(-86_400);
    for (last_review, expected) in [
        (day_start, vec![]),
        (day_start.adding_secs(-1), vec![card_id]),
    ] {
        card.last_review_time = Some(last_review);
        col.storage.update_card(&card)?;
        col.clear_study_queues();
        assert_eq!(col.queue_as_ids(deck.id), expected);
    }
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;

    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.20,
                intervening_reviews: Some(2),
                target_retention: None,
            },
        )]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_intervening_review_update_patches_existing_queue_score() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_repeat_guards(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        2,
        0,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.last_review_time = Some(timing.now);
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.20,
                intervening_reviews: Some(1),
                target_retention: None,
            },
        )]),
    )?;

    assert!(col.queued_card_ids(1)?.is_empty());
    assert!(col.state.card_queues.is_some());

    col.update_rwkv_review_queue_intervening_reviews(deck.id, HashMap::from([(card_id, 2)]))?;

    assert!(col.state.card_queues.is_none());
    assert_eq!(col.queued_card_ids(1)?, vec![card_id]);
    Ok(())
}

#[test]
fn rwkv_retrievability_order_requires_min_elapsed_secs() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_repeat_guards(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        0,
        300,
    );

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    // Leave enough margin that a slow CI runner cannot cross the eligibility
    // boundary between storing the card and rebuilding the queue.
    card.last_review_time = Some(timing.now.adding_secs(-250));
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.20)]))?;

    assert!(col.queue_as_ids(deck.id).is_empty());
    assert_eq!(col.counts(), [0, 0, 0]);

    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.last_review_time = Some(timing.now.adding_secs(-350));
    col.storage.update_card(&card)?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(card_id, 0.20)]))?;

    assert_eq!(col.queue_as_ids(deck.id), vec![card_id]);
    assert_eq!(col.counts(), [0, 0, 1]);
    Ok(())
}

#[test]
fn rwkv_unscored_due_reviews_do_not_use_fsrs_retrievability_order() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let older_due_high_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 - 10,
        10 * 86_400,
        1000.0,
    )?;
    let later_due_low_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        86_400,
        0.1,
    )?;
    let future_scored = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(future_scored, 0.10)]))?;

    let older_retrievability =
        col.fsrs_current_retrievability_for_card(older_due_high_r, 1000.0, 10.0)?;
    let later_retrievability =
        col.fsrs_current_retrievability_for_card(later_due_low_r, 0.1, 1.0)?;
    assert!(older_retrievability > later_retrievability);
    assert_eq!(col.queue_as_ids(deck.id), vec![future_scored]);
    Ok(())
}

#[test]
fn rwkv_review_order_with_empty_scores_does_not_use_fsrs_retrievability_order() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let older_due_high_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 - 10,
        10 * 86_400,
        1000.0,
    )?;
    let later_due_low_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        86_400,
        0.1,
    )?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::new())?;

    let older_retrievability =
        col.fsrs_current_retrievability_for_card(older_due_high_r, 1000.0, 10.0)?;
    let later_retrievability =
        col.fsrs_current_retrievability_for_card(later_due_low_r, 0.1, 1.0)?;
    assert!(older_retrievability > later_retrievability);
    assert!(col.queue_as_ids(deck.id).is_empty());
    Ok(())
}

#[test]
fn rwkv_review_without_instant_order_does_not_use_fsrs_retrievability_order() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    let mut conf = DeckConfig::default();
    conf.inner.review_order = ReviewCardOrder::RetrievabilityAscending as i32;
    conf.inner.rwkv_review_enabled = true;
    conf.inner.rwkv_review_instant_order_enabled = false;
    col.add_or_update_deck_config(&mut conf)?;
    deck.normal_mut().unwrap().config_id = conf.id.0;
    col.add_or_update_deck(&mut deck)?;

    let timing = col.timing_today()?;
    let older_due_high_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 - 10,
        10 * 86_400,
        1000.0,
    )?;
    let later_due_low_r = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        86_400,
        0.1,
    )?;

    let older_retrievability =
        col.fsrs_current_retrievability_for_card(older_due_high_r, 1000.0, 10.0)?;
    let later_retrievability =
        col.fsrs_current_retrievability_for_card(later_due_low_r, 0.1, 1.0)?;
    assert!(older_retrievability > later_retrievability);
    assert_eq!(
        col.queue_as_ids(deck.id),
        vec![older_due_high_r, later_due_low_r]
    );
    Ok(())
}

#[test]
fn rwkv_empty_score_updates_preserve_new_review_mix() -> Result<()> {
    for with_card_info_score in [false, true] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, true)?;
        let deck = col.get_or_create_normal_deck("Default")?;
        col.set_current_deck(deck.id)?;
        col.update_default_deck_config(|config| {
            config.fsrs_version = FsrsVersion::Seven as i32;
            config.new_mix = ReviewMix::MixWithReviews as i32;
            config.rwkv_review_enabled = false;
            config.rwkv_review_instant_order_enabled = false;
        });
        for _ in 0..6 {
            CardAdder::new().add(&mut col);
        }
        for _ in 0..2 {
            CardAdder::new().due_dates(["0"]).add(&mut col);
        }
        if with_card_info_score {
            let card_id = col.get_next_card()?.unwrap().card.id;
            col.set_rwkv_card_info_score(card_id, Some(0.5))?;
        }

        let mut shown_queues = vec![];
        for _ in 0..8 {
            col.set_rwkv_review_queue_scores(deck.id, HashMap::new())?;
            shown_queues.push(col.get_next_card()?.unwrap().card.queue);
            col.answer_easy();
        }

        assert_eq!(
            shown_queues,
            vec![
                CardQueue::New,
                CardQueue::New,
                CardQueue::Review,
                CardQueue::New,
                CardQueue::New,
                CardQueue::Review,
                CardQueue::New,
                CardQueue::New,
            ],
            "Card Info score installed: {with_card_info_score}"
        );
        assert!(col.get_next_card()?.is_none());
    }
    Ok(())
}

#[test]
fn rwkv_score_refresh_preserves_minimum_new_review_mix() -> Result<()> {
    for (mode, new_count, expected) in [
        (ReviewMix::MixWithReviews, 1, "RRRRRRRRRRNRRRRRRRRRR"),
        (ReviewMix::MixWithReviews, 4, "RRRRNRRRRNRRRRNRRRRNRRRR"),
        (ReviewMix::BeforeReviews, 4, "NNNNRRRRRRRRRRRRRRRRRRRR"),
        (ReviewMix::AfterReviews, 4, "RRRRRRRRRRRRRRRRRRRRNNNN"),
    ] {
        for preserve_current_card in [false, true] {
            let mut col = Collection::new();
            let mut deck = col.get_or_create_normal_deck("Default")?;
            col.set_current_deck(deck.id)?;
            col.set_deck_rwkv_review_order_with_desired_retention(
                &mut deck,
                ReviewCardOrder::RetrievabilityAscending,
                0.9,
            );
            let mut config = col
                .get_deck_config(deck.config_id().unwrap(), false)?
                .unwrap();
            config.inner.new_mix = mode as i32;
            config.inner.rwkv_review_minimum_reviews_per_day = 20;
            col.add_or_update_deck_config(&mut config)?;
            for _ in 0..new_count {
                CardAdder::new().add(&mut col);
            }
            let timing = col.timing_today()?;
            let mut scores = HashMap::new();
            for _ in 0..20 {
                let card_id = add_memory_state_card(
                    &mut col,
                    deck.id,
                    CardQueue::Review,
                    CardType::Review,
                    timing.days_elapsed as i32 + 7,
                    2 * 86_400,
                    30.0,
                )?;
                scores.insert(card_id, 0.95);
            }
            col.set_rwkv_review_queue_scores(deck.id, scores.clone())?;
            assert_eq!(col.counts(), [new_count, 0, 20]);

            let mut shown = String::new();
            for _ in 0..20 + new_count {
                let card = col.get_next_card()?.unwrap().card;
                shown.push(if card.queue == CardQueue::New {
                    'N'
                } else {
                    'R'
                });
                col.answer_easy();
                scores.remove(&card.id);
                let current_card = if preserve_current_card {
                    col.get_next_card()?.map(|queued| queued.card.id)
                } else {
                    None
                };
                col.set_rwkv_review_queue_scores(deck.id, scores.clone())?;
                if let Some(card_id) = current_card {
                    col.rebuild_queued_cards_preserving_current_card(card_id)?;
                    assert_eq!(col.get_next_card()?.unwrap().card.id, card_id);
                }
            }

            assert_eq!(
                shown, expected,
                "{mode:?}, preserve current: {preserve_current_card}"
            );
            assert!(col.get_next_card()?.is_none());
        }
    }
    Ok(())
}

#[test]
fn rwkv_new_review_mix_preserves_progress_after_undo_and_redo() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::Day);
    for _ in 0..2 {
        CardAdder::new().add(&mut col);
    }
    let mut scores = HashMap::new();
    for _ in 0..6 {
        let id = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
        scores.insert(id, 0.5);
    }
    col.set_rwkv_review_queue_scores(deck.id, scores.clone())?;
    let expected = col.queued_card_ids(20)?;

    for answered in 1..=expected.len() {
        col.answer_easy();
        col.undo()?;
        col.redo()?;
        scores.remove(&expected[answered - 1]);
        col.set_rwkv_review_queue_scores(deck.id, scores.clone())?;
        col.invalidate_rwkv_review_queue();

        assert_eq!(col.queued_card_ids(20)?, expected[answered..]);
    }
    Ok(())
}

#[test]
fn rwkv_new_review_mix_resets_after_normal_queue_invalidation() -> Result<()> {
    for switch_deck in [false, true] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        let other = col.get_or_create_normal_deck("Other")?;
        col.set_current_deck(deck.id)?;
        col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::Day);
        for _ in 0..2 {
            CardAdder::new().add(&mut col);
        }
        let mut scores = HashMap::new();
        for _ in 0..6 {
            let id = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
            scores.insert(id, 0.5);
        }
        col.set_rwkv_review_queue_scores(deck.id, scores.clone())?;
        let answered = col.get_next_card()?.unwrap().card.id;
        col.answer_easy();
        scores.remove(&answered);
        col.set_rwkv_review_queue_scores(deck.id, scores)?;
        col.invalidate_rwkv_review_queue();
        if switch_deck {
            col.set_current_deck(other.id)?;
            col.set_current_deck(deck.id)?;
        } else {
            col.clear_study_queues();
        }

        let shown: String = col
            .get_queued_cards(20, false, true)?
            .cards
            .iter()
            .map(|queued| {
                if queued.card.queue == CardQueue::New {
                    'N'
                } else {
                    'R'
                }
            })
            .collect();
        assert_eq!(shown, "RRNRRNR", "switch deck: {switch_deck}");
    }
    Ok(())
}

#[test]
fn rwkv_score_clear_removes_scored_reviews() -> Result<()> {
    for clear_from_other_deck in [false, true] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_current_deck(deck.id)?;
        col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
        let other_deck = col.get_or_create_normal_deck("Other")?;
        let due = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
        let future = CardAdder::new().due_dates(["7"]).add(&mut col)[0].id;
        col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(due, 0.2), (future, 0.1)]))?;
        assert_eq!(col.queued_card_ids(10)?, vec![future, due]);

        col.set_rwkv_review_queue_scores(
            if clear_from_other_deck {
                other_deck.id
            } else {
                deck.id
            },
            HashMap::new(),
        )?;

        assert!(col.queued_card_ids(10)?.is_empty());
        assert_eq!(col.counts(), [0, 0, 0]);
    }
    Ok(())
}

#[test]
fn rwkv_score_update_rebuilds_review_queue_with_new_scores() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let first = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let second = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let future = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.10), (second, 0.20)]))?;

    assert_eq!(col.queued_card_ids(10)?, vec![first, second]);

    col.set_rwkv_review_queue_scores(
        deck.id,
        HashMap::from([(first, 0.90), (second, 0.05), (future, 0.01)]),
    )?;

    assert_eq!(col.queued_card_ids(10)?, vec![future, second, first]);
    assert_eq!(col.counts(), [0, 0, 3]);
    Ok(())
}

#[test]
fn rwkv_score_update_rebuilds_displayed_review_queue_head() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let first = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let second = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.10), (second, 0.20)]))?;

    assert_eq!(col.queued_card_ids(1)?, vec![first]);

    col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.90), (second, 0.05)]))?;

    assert_eq!(col.queued_card_ids(10)?, vec![second, first]);
    Ok(())
}
