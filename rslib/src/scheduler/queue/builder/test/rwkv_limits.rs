// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use super::*;

#[test]
fn rwkv_minimum_pulls_lowest_retrievability_reviews() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_rwkv_minimum_reviews(deck.id, 2);

    let timing = col.timing_today()?;
    let mut scored_cards = Vec::new();
    for score in [0.90, 0.80, 0.95] {
        let card_id = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + 7,
            2 * 86_400,
            30.0,
        )?;
        scored_cards.push((card_id, score));
    }
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        scored_cards
            .iter()
            .map(|(card_id, score)| {
                (
                    *card_id,
                    RwkvReviewQueueScoreEntry {
                        retrievability: *score,
                        intervening_reviews: None,
                        target_retention: Some(0.75),
                    },
                )
            })
            .collect(),
    )?;

    scored_cards.sort_by(|(_, score_a), (_, score_b)| score_a.total_cmp(score_b));
    assert_eq!(
        col.queue_as_ids(deck.id),
        scored_cards[..2]
            .iter()
            .map(|(card_id, _)| *card_id)
            .collect::<Vec<_>>()
    );
    Ok(())
}

fn add_rwkv_scored_review_cards(
    col: &mut Collection,
    deck_id: DeckId,
    scores: &[f32],
) -> Result<Vec<CardId>> {
    let timing = col.timing_today()?;
    let mut card_ids = Vec::new();
    for _ in scores {
        card_ids.push(add_memory_state_card(
            col,
            deck_id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?);
    }
    col.set_rwkv_review_queue_scores(
        deck_id,
        card_ids
            .iter()
            .copied()
            .zip(scores.iter().copied())
            .collect(),
    )?;
    Ok(card_ids)
}

#[test]
fn rwkv_review_potential_reports_daily_limit_left_after_queued_and_studied_cards() -> Result<()> {
    // With "new cards ignore minimum reviews", gathering already reserves
    // the new card's review slot; it must not be subtracted twice.
    for new_cards_ignore_minimum_reviews in [false, true] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_rwkv_review_order_with_desired_retention(
            &mut deck,
            ReviewCardOrder::RetrievabilityAscending,
            0.75,
        );
        col.set_deck_review_limit(deck.id, 10);
        let mut config = col
            .get_deck_config(deck.config_id().unwrap(), false)?
            .unwrap();
        config.inner.rwkv_review_new_cards_ignore_minimum_reviews =
            new_cards_ignore_minimum_reviews;
        col.add_or_update_deck_config(&mut config)?;
        deck.common.last_day_studied = col.timing_today()?.days_elapsed;
        deck.common.review_studied = 2;
        col.add_or_update_deck(&mut deck)?;
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut new_note = nt.new_note();
        new_note.set_field(0, "new")?;
        col.add_note(&mut new_note, deck.id)?;
        add_rwkv_scored_review_cards(&mut col, deck.id, &[0.20, 0.30, 0.50, 0.95])?;

        let queued = col.get_queued_cards(1, false, true)?;

        assert_eq!((queued.new_count, queued.review_count), (1, 3));
        // 10 - 2 studied today - 3 queued reviews - 1 queued new card
        assert_eq!(
            queued.rwkv_review_potential,
            Some(RwkvReviewPotential {
                headroom: 4,
                waiting: 0,
            }),
            "new_cards_ignore_minimum_reviews = {new_cards_ignore_minimum_reviews}"
        );
    }
    Ok(())
}

#[test]
fn rwkv_review_potential_has_no_headroom_when_daily_limit_binds() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_review_limit(deck.id, 2);
    add_rwkv_scored_review_cards(&mut col, deck.id, &[0.20, 0.30, 0.50])?;

    let queued = col.get_queued_cards(1, false, true)?;

    assert_eq!(queued.review_count, 2);
    assert_eq!(
        queued.rwkv_review_potential,
        Some(RwkvReviewPotential {
            headroom: 0,
            waiting: 0,
        })
    );
    Ok(())
}

#[test]
fn rwkv_review_potential_is_unset_without_rwkv_instant() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::Day);
    add_rwkv_scored_review_cards(&mut col, deck.id, &[0.20])?;

    let queued = col.get_queued_cards(1, false, true)?;

    assert_eq!(queued.review_count, 1);
    assert_eq!(queued.rwkv_review_potential, None);
    Ok(())
}

#[test]
fn rwkv_review_potential_is_unset_when_daily_limit_is_unlimited() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_review_limit(deck.id, 9999);
    add_rwkv_scored_review_cards(&mut col, deck.id, &[0.20, 0.95])?;

    let queued = col.get_queued_cards(1, false, true)?;

    assert_eq!(queued.review_count, 1);
    assert_eq!(queued.rwkv_review_potential, None);
    Ok(())
}

#[test]
fn rwkv_review_potential_uses_limited_parent_of_unlimited_deck() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::ApplyAllParentLimits, true, false)?;
    let mut parent = DeckAdder::new("Parent").add(&mut col);
    let mut child = DeckAdder::new("Parent::Child").add(&mut col);
    for deck in [&mut parent, &mut child] {
        col.set_deck_rwkv_review_order_with_desired_retention(
            deck,
            ReviewCardOrder::RetrievabilityAscending,
            0.75,
        );
    }
    col.set_deck_review_limit(parent.id, 10);
    col.set_deck_review_limit(child.id, 9999);
    add_rwkv_scored_review_cards(&mut col, child.id, &[0.20, 0.95])?;
    col.set_current_deck(child.id)?;

    let queued = col.get_queued_cards(1, false, true)?;

    assert_eq!(queued.review_count, 1);
    assert_eq!(
        queued.rwkv_review_potential,
        Some(RwkvReviewPotential {
            headroom: 9,
            waiting: 0,
        })
    );
    Ok(())
}

#[test]
fn rwkv_review_potential_counts_spacing_held_reviews_as_waiting_up_to_headroom() -> Result<()> {
    for (review_limit, expected) in [
        (
            200,
            RwkvReviewPotential {
                headroom: 199,
                waiting: 1,
            },
        ),
        (
            1,
            RwkvReviewPotential {
                headroom: 0,
                waiting: 0,
            },
        ),
    ] {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_rwkv_review_order_with_repeat_guards(
            &mut deck,
            ReviewCardOrder::RetrievabilityAscending,
            0.75,
            2,
            0,
        );
        col.set_deck_review_limit(deck.id, review_limit);
        let card_ids = add_rwkv_scored_review_cards(&mut col, deck.id, &[0.10, 0.20])?;
        let held_card_id = card_ids[0];
        let mut held_card = col.storage.get_card(held_card_id)?.unwrap();
        held_card.last_review_time = Some(col.timing_today()?.now);
        col.storage.update_card(&held_card)?;
        col.set_rwkv_review_queue_score_entries(
            deck.id,
            HashMap::from([
                (
                    held_card_id,
                    RwkvReviewQueueScoreEntry {
                        retrievability: 0.10,
                        intervening_reviews: Some(1),
                        target_retention: None,
                    },
                ),
                (
                    card_ids[1],
                    RwkvReviewQueueScoreEntry {
                        retrievability: 0.20,
                        intervening_reviews: None,
                        target_retention: None,
                    },
                ),
            ]),
        )?;

        let queued = col.get_queued_cards(1, false, true)?;

        assert_eq!(queued.review_count, 1, "limit {review_limit}");
        assert_eq!(
            queued.rwkv_review_potential,
            Some(expected),
            "limit {review_limit}"
        );
    }
    Ok(())
}

#[test]
fn rwkv_minimum_counts_normally_eligible_reviews() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_rwkv_minimum_reviews(deck.id, 2);

    let timing = col.timing_today()?;
    let mut cards = Vec::new();
    for score in [0.20, 0.80, 0.90] {
        let card_id = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + 7,
            2 * 86_400,
            30.0,
        )?;
        cards.push((card_id, score));
    }
    col.set_rwkv_review_queue_score_entries(
        deck.id,
        cards
            .iter()
            .map(|(card_id, score)| {
                (
                    *card_id,
                    RwkvReviewQueueScoreEntry {
                        retrievability: *score,
                        intervening_reviews: None,
                        target_retention: Some(0.75),
                    },
                )
            })
            .collect(),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![cards[0].0, cards[1].0]);
    Ok(())
}

#[test]
fn rwkv_minimum_uses_selected_deck_across_subdecks() -> Result<()> {
    let mut col = Collection::new();
    let mut parent = DeckAdder::new("parent").add(&mut col);
    let mut lower = DeckAdder::new("parent::lower").add(&mut col);
    let mut higher = DeckAdder::new("parent::higher").add(&mut col);
    for deck in [&mut parent, &mut lower, &mut higher] {
        col.set_deck_rwkv_review_order_with_desired_retention(
            deck,
            ReviewCardOrder::RetrievabilityAscending,
            0.75,
        );
        col.set_deck_rwkv_minimum_reviews(deck.id, 2);
    }
    col.set_deck_rwkv_minimum_reviews(lower.id, 1);
    col.set_deck_rwkv_minimum_reviews(higher.id, 1);

    let timing = col.timing_today()?;
    let mut add_card = |deck_id| {
        add_memory_state_card(
            &mut col,
            deck_id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + 7,
            2 * 86_400,
            30.0,
        )
    };
    let first = add_card(lower.id)?;
    let second = add_card(lower.id)?;
    let high = add_card(higher.id)?;
    col.set_rwkv_review_queue_score_entries(
        parent.id,
        [(first, 0.80), (second, 0.85), (high, 0.95)]
            .into_iter()
            .map(|(card_id, retrievability)| {
                (
                    card_id,
                    RwkvReviewQueueScoreEntry {
                        retrievability,
                        target_retention: Some(0.75),
                        intervening_reviews: None,
                    },
                )
            })
            .collect(),
    )?;

    assert_eq!(col.queue_as_ids(parent.id), vec![first, second]);

    parent.set_rwkv_respect_subdeck_minimums(true)?;
    col.add_or_update_deck(&mut parent)?;
    assert_eq!(col.queue_as_ids(parent.id), vec![first, high]);
    parent.set_rwkv_respect_subdeck_minimums(false)?;
    col.add_or_update_deck(&mut parent)?;

    let usn = col.usn()?;
    col.update_deck_stats(
        timing.days_elapsed,
        usn,
        anki_proto::scheduler::UpdateStatsRequest {
            deck_id: parent.id.0,
            review_delta: 2,
            ..Default::default()
        },
    )?;
    assert!(col.queue_as_ids(parent.id).is_empty());
    assert_eq!(col.queue_as_ids(higher.id), vec![high]);

    col.set_deck_rwkv_minimum_reviews(higher.id, 0);
    col.update_deck_stats(
        timing.days_elapsed,
        usn,
        anki_proto::scheduler::UpdateStatsRequest {
            deck_id: parent.id.0,
            review_delta: -2,
            ..Default::default()
        },
    )?;
    col.set_config_bool(BoolKey::ApplyAllParentLimits, true, false)?;
    assert!(col.queue_as_ids(higher.id).is_empty());
    Ok(())
}

#[test]
fn rwkv_subdeck_minimums_follow_each_level_option() -> Result<()> {
    let mut col = Collection::new();
    let mut language = DeckAdder::new("Language").add(&mut col);
    let mut japanese = DeckAdder::new("Language::Japanese").add(&mut col);
    let mut english = DeckAdder::new("Language::English").add(&mut col);
    let mut japanese_vocab = DeckAdder::new("Language::Japanese::Vocab").add(&mut col);
    let mut japanese_sentences = DeckAdder::new("Language::Japanese::Sentences").add(&mut col);
    let mut english_vocab = DeckAdder::new("Language::English::Vocab").add(&mut col);
    let mut english_sentences = DeckAdder::new("Language::English::Sentences").add(&mut col);
    for deck in [
        &mut language,
        &mut japanese,
        &mut english,
        &mut japanese_vocab,
        &mut japanese_sentences,
        &mut english_vocab,
        &mut english_sentences,
    ] {
        col.set_deck_rwkv_review_order_with_desired_retention(
            deck,
            ReviewCardOrder::RetrievabilityAscending,
            0.75,
        );
        col.set_deck_rwkv_minimum_reviews(deck.id, 1);
    }
    col.set_deck_rwkv_minimum_reviews(language.id, 2);
    language.set_rwkv_respect_subdeck_minimums(true)?;
    col.add_or_update_deck(&mut language)?;
    let timing = col.timing_today()?;
    let mut add_card = |deck_id| {
        add_memory_state_card(
            &mut col,
            deck_id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + 7,
            2 * 86_400,
            30.0,
        )
    };
    let japanese_low = add_card(japanese_vocab.id)?;
    let japanese_high = add_card(japanese_sentences.id)?;
    let english_low = add_card(english_vocab.id)?;
    let english_high = add_card(english_sentences.id)?;
    col.set_rwkv_review_queue_score_entries(
        language.id,
        [
            (japanese_low, 0.80),
            (japanese_high, 0.96),
            (english_low, 0.85),
            (english_high, 0.97),
        ]
        .into_iter()
        .map(|(card_id, retrievability)| {
            (
                card_id,
                RwkvReviewQueueScoreEntry {
                    retrievability,
                    target_retention: Some(0.75),
                    intervening_reviews: None,
                },
            )
        })
        .collect(),
    )?;

    assert_eq!(
        col.queue_as_ids(language.id),
        vec![japanese_low, english_low]
    );

    japanese.set_rwkv_respect_subdeck_minimums(true)?;
    col.add_or_update_deck(&mut japanese)?;
    assert_eq!(
        col.queue_as_ids(language.id),
        vec![japanese_low, english_low, japanese_high]
    );
    Ok(())
}

#[test]
fn rwkv_minimum_uses_lowest_recall_with_relative_overdueness() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = DeckAdder::new("parent").add(&mut col);
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::RelativeOverdueness);
    col.set_deck_rwkv_minimum_reviews(deck.id, 1);
    let timing = col.timing_today()?;
    let lower_recall = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let higher_recall = add_memory_state_card(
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
                lower_recall,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.80,
                    target_retention: Some(0.75),
                    intervening_reviews: None,
                },
            ),
            (
                higher_recall,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.90,
                    target_retention: Some(0.89),
                    intervening_reviews: None,
                },
            ),
        ]),
    )?;

    assert_eq!(col.queue_as_ids(deck.id), vec![lower_recall]);
    Ok(())
}

#[test]
fn rwkv_minimum_counts_reviews_moved_to_filtered_decks() -> Result<()> {
    let mut col = Collection::new();
    let mut source = DeckAdder::new("Source").add(&mut col);
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut source,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_rwkv_minimum_reviews(source.id, 1);

    let mut filtered = Deck::new_filtered();
    filtered.name = NativeDeckName::from_native_str("Filtered");
    col.add_or_update_deck(&mut filtered)?;

    let timing = col.timing_today()?;
    let moved = add_memory_state_card(
        &mut col,
        source.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let mut moved_card = col.storage.get_card(moved)?.unwrap();
    moved_card.original_deck_id = moved_card.deck_id;
    moved_card.original_due = moved_card.due;
    moved_card.deck_id = filtered.id;
    moved_card.due = -100_000;
    col.storage.update_card(&moved_card)?;

    let pull_candidate = add_memory_state_card(
        &mut col,
        source.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_score_entries(
        source.id,
        HashMap::from([(
            pull_candidate,
            RwkvReviewQueueScoreEntry {
                retrievability: 0.90,
                intervening_reviews: None,
                target_retention: Some(0.75),
            },
        )]),
    )?;

    assert_eq!(
        col.storage.filtered_review_counts_by_original_deck()?,
        vec![(source.id, 1)]
    );
    assert!(col.queue_as_ids(source.id).is_empty());
    Ok(())
}

#[test]
fn rwkv_minimum_uses_lowest_scores_with_configured_review_order() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_instant_order(&mut deck, ReviewCardOrder::Day);
    col.set_deck_rwkv_minimum_reviews(deck.id, 2);

    let timing = col.timing_today()?;
    let mut add_review_card = |due_offset: i32| -> Result<CardId> {
        add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32 + due_offset,
            2 * 86_400,
            30.0,
        )
    };
    let later_lowest = add_review_card(3)?;
    let earliest_highest = add_review_card(1)?;
    let earlier_second = add_review_card(2)?;

    col.set_rwkv_review_queue_score_entries(
        deck.id,
        HashMap::from([
            (
                later_lowest,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.80,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
            (
                earliest_highest,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.90,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
            (
                earlier_second,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.85,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
        ]),
    )?;

    assert_eq!(
        col.queue_as_ids(deck.id),
        vec![earlier_second, later_lowest]
    );
    Ok(())
}

#[test]
fn rwkv_minimum_does_not_bypass_minimum_elapsed_seconds() -> Result<()> {
    let mut col = Collection::new();
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_rwkv_review_order_with_repeat_guards(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
        0,
        90,
    );
    col.set_deck_rwkv_minimum_reviews(deck.id, 1);

    let timing = col.timing_today()?;
    let card_id = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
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
                retrievability: 0.80,
                intervening_reviews: Some(0),
                target_retention: Some(0.75),
            },
        )]),
    )?;

    assert!(col.queue_as_ids(deck.id).is_empty());
    Ok(())
}

#[test]
fn rwkv_minimum_child_reviews_count_toward_parent_target() -> Result<()> {
    let mut col = Collection::new();
    let mut parent = DeckAdder::new("parent").add(&mut col);
    let mut child = DeckAdder::new("parent::child").add(&mut col);
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut parent,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut child,
        ReviewCardOrder::RetrievabilityAscending,
        0.75,
    );
    col.set_deck_rwkv_minimum_reviews(parent.id, 3);
    col.set_deck_rwkv_minimum_reviews(child.id, 2);

    let timing = col.timing_today()?;
    let usn = col.usn()?;
    col.update_deck_stats(
        timing.days_elapsed,
        usn,
        anki_proto::scheduler::UpdateStatsRequest {
            deck_id: child.id.0,
            review_delta: 1,
            ..Default::default()
        },
    )?;

    let child_first = add_memory_state_card(
        &mut col,
        child.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let parent_second = add_memory_state_card(
        &mut col,
        parent.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    let child_last = add_memory_state_card(
        &mut col,
        child.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32 + 7,
        2 * 86_400,
        30.0,
    )?;
    col.set_rwkv_review_queue_score_entries(
        parent.id,
        HashMap::from([
            (
                child_first,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.80,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
            (
                parent_second,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.90,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
            (
                child_last,
                RwkvReviewQueueScoreEntry {
                    retrievability: 0.95,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            ),
        ]),
    )?;

    assert_eq!(
        col.queue_as_ids(parent.id),
        vec![child_first, parent_second]
    );
    Ok(())
}

struct MinimumAndNewCards {
    review_order: ReviewCardOrder,
    new_mix: ReviewMix,
    reviews_per_day: u32,
    minimum: u32,
    due_reviews: usize,
    blocked_reviews: usize,
    new_cards: usize,
    new_cards_ignore_minimum_reviews: bool,
}

impl MinimumAndNewCards {
    /// Builds the queue and returns it as letters (D = review RWKV
    /// considers due, M = review only the daily minimum pulls, N =
    /// new card) with the queue's [new, learning, review] counts.
    fn queue(&self) -> Result<(String, [usize; 3])> {
        let mut col = Collection::new();
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_current_deck(deck.id)?;
        col.set_deck_rwkv_review_order_with_desired_retention(&mut deck, self.review_order, 0.75);
        let mut config = col
            .get_deck_config(deck.config_id().unwrap(), false)?
            .unwrap();
        config.inner.new_mix = self.new_mix as i32;
        config.inner.new_per_day = self.new_cards as u32;
        config.inner.reviews_per_day = self.reviews_per_day;
        config.inner.rwkv_review_minimum_reviews_per_day = self.minimum;
        config.inner.rwkv_review_new_cards_ignore_minimum_reviews =
            self.new_cards_ignore_minimum_reviews;
        col.add_or_update_deck_config(&mut config)?;

        let timing = col.timing_today()?;
        let mut scores = HashMap::new();
        for (index, retrievability) in std::iter::repeat_n(0.20, self.due_reviews)
            .chain(std::iter::repeat_n(0.95, self.blocked_reviews))
            .enumerate()
        {
            let card_id = add_memory_state_card(
                &mut col,
                deck.id,
                CardQueue::Review,
                CardType::Review,
                timing.days_elapsed as i32 + 1 + index as i32,
                2 * 86_400,
                30.0,
            )?;
            scores.insert(
                card_id,
                RwkvReviewQueueScoreEntry {
                    retrievability,
                    intervening_reviews: None,
                    target_retention: Some(0.75),
                },
            );
        }
        let new_ids: HashSet<_> = (0..self.new_cards)
            .map(|_| CardAdder::new().deck(deck.id).add(&mut col)[0].id)
            .collect();
        col.set_rwkv_review_queue_score_entries(deck.id, scores.clone())?;

        let letters = col
            .queue_as_ids(deck.id)
            .into_iter()
            .map(|card_id| {
                if new_ids.contains(&card_id) {
                    'N'
                } else if scores[&card_id].retrievability < 0.75 {
                    'D'
                } else {
                    'M'
                }
            })
            .collect();
        Ok((letters, col.counts()))
    }
}

#[test]
fn rwkv_minimum_leaves_review_limit_to_new_cards_when_new_cards_ignore_minimum() -> Result<()> {
    for review_order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::Day,
    ] {
        for (reviews_per_day, ignore, expected) in [
            // Off: minimum pulls use the review limit, so new cards get
            // only what is left after them.
            (3, false, "DMM"),
            (4, false, "DMMN"),
            // On: new cards take their share first; the minimum only
            // fills the capacity that remains.
            (3, true, "DNN"),
            (4, true, "DNNM"),
        ] {
            let (queue, counts) = MinimumAndNewCards {
                review_order,
                new_mix: ReviewMix::AfterReviews,
                reviews_per_day,
                minimum: 3,
                due_reviews: 1,
                blocked_reviews: 4,
                new_cards: 2,
                new_cards_ignore_minimum_reviews: ignore,
            }
            .queue()?;
            let case = format!("{review_order:?} limit {reviews_per_day} ignore {ignore}");
            assert_eq!(queue, expected, "{case}");
            assert!(queue.len() <= reviews_per_day as usize, "{case}");
            let new_count = queue.matches('N').count();
            assert_eq!(counts, [new_count, 0, queue.len() - new_count], "{case}");
        }
    }
    Ok(())
}

#[test]
fn rwkv_minimum_reviews_follow_mixed_new_cards_when_new_cards_ignore_minimum() -> Result<()> {
    for review_order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::Day,
    ] {
        for ignore in [false, true] {
            let (queue, counts) = MinimumAndNewCards {
                review_order,
                new_mix: ReviewMix::MixWithReviews,
                reviews_per_day: 100,
                minimum: 8,
                due_reviews: 4,
                blocked_reviews: 4,
                new_cards: 2,
                new_cards_ignore_minimum_reviews: ignore,
            }
            .queue()?;
            let case = format!("{review_order:?} ignore {ignore}: {queue}");
            assert_eq!(counts, [2, 0, 8], "{case}");
            let last_new = queue.rfind('N').unwrap();
            let first_minimum = queue.find('M').unwrap();
            assert_eq!(first_minimum > last_new, ignore, "{case}");
            if ignore {
                assert!(queue.ends_with("MMMM"), "{case}");
            }
        }
    }
    Ok(())
}

#[test]
fn rwkv_minimum_reviews_follow_new_cards_shown_before_reviews_when_new_cards_ignore_minimum(
) -> Result<()> {
    for review_order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::Day,
    ] {
        let (queue, counts) = MinimumAndNewCards {
            review_order,
            new_mix: ReviewMix::BeforeReviews,
            reviews_per_day: 100,
            minimum: 8,
            due_reviews: 4,
            blocked_reviews: 4,
            new_cards: 2,
            new_cards_ignore_minimum_reviews: true,
        }
        .queue()?;
        assert_eq!(queue, "NNDDDDMMMM", "{review_order:?}");
        assert_eq!(counts, [2, 0, 8], "{review_order:?}");
    }
    Ok(())
}

/// An RWKV-Instant deck for the issue #7 tests (JSchoreels/anki-rwkv):
/// review limit `review_limit`, daily minimum `minimum`, and one review
/// card per score, all due by FSRS today, so only the RWKV scores decide
/// which are due. Returns the card ids in score order.
fn issue7_instant_deck(
    col: &mut Collection,
    review_limit: u32,
    minimum: u32,
    scores: &[f32],
) -> Result<(DeckId, Vec<CardId>)> {
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_current_deck(deck.id)?;
    col.set_deck_rwkv_review_order_with_desired_retention(
        &mut deck,
        ReviewCardOrder::RetrievabilityAscending,
        0.9,
    );
    col.set_deck_review_limit(deck.id, review_limit);
    col.set_deck_rwkv_minimum_reviews(deck.id, minimum);
    let timing = col.timing_today()?;
    let mut cards = Vec::new();
    let mut entries = HashMap::new();
    for &score in scores {
        let card_id = add_memory_state_card(
            col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        cards.push(card_id);
        entries.insert(
            card_id,
            RwkvReviewQueueScoreEntry {
                retrievability: score,
                intervening_reviews: None,
                target_retention: Some(0.9),
            },
        );
    }
    col.set_rwkv_review_queue_score_entries(deck.id, entries)?;
    Ok((deck.id, cards))
}

fn issue7_extend_review_limit(col: &mut Collection, deck_id: DeckId, delta: i32) -> Result<()> {
    col.custom_study(anki_proto::scheduler::CustomStudyRequest {
        deck_id: deck_id.0,
        value: Some(anki_proto::scheduler::custom_study_request::Value::ReviewLimitDelta(delta)),
    })?;
    Ok(())
}

fn issue7_record_reviews_today(col: &mut Collection, deck_id: DeckId, reviews: i32) -> Result<()> {
    let today = col.timing_today()?.days_elapsed;
    let usn = col.usn()?;
    col.update_deck_stats(
        today,
        usn,
        anki_proto::scheduler::UpdateStatsRequest {
            deck_id: deck_id.0,
            review_delta: reviews,
            ..Default::default()
        },
    )
}

#[test]
fn issue7_increasing_the_review_limit_does_not_pull_every_review_card() -> Result<()> {
    let mut col = Collection::new();
    let (deck_id, cards) = issue7_instant_deck(&mut col, 9999, 0, &[0.50, 0.95, 0.96, 0.97])?;
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0]]);

    issue7_extend_review_limit(&mut col, deck_id, 9999)?;

    // Only the card RWKV-Instant considers due; the extension raises the
    // cap and must not become a 9,999-review daily minimum.
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0]]);
    Ok(())
}

#[test]
fn issue7_daily_minimum_counts_real_reviews_after_a_review_limit_increase() -> Result<()> {
    let mut col = Collection::new();
    let (deck_id, cards) = issue7_instant_deck(&mut col, 9999, 3, &[0.50, 0.95, 0.96, 0.97])?;
    issue7_record_reviews_today(&mut col, deck_id, 1)?;
    // Minimum 3, one review done: the due card and one pulled card.
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0], cards[1]]);

    issue7_extend_review_limit(&mut col, deck_id, 50)?;
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0], cards[1]]);

    // A later review still counts toward the minimum.
    issue7_record_reviews_today(&mut col, deck_id, 1)?;
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0]]);

    // Lowering the limit through Custom study does not count as reviews.
    issue7_extend_review_limit(&mut col, deck_id, -5)?;
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0]]);
    Ok(())
}

#[test]
fn rwkv_deck_minimum_still_counts_completed_reviews_after_a_limit_increase() -> Result<()> {
    let mut col = Collection::new();
    let (deck_id, cards) = issue7_instant_deck(&mut col, 10, 0, &[0.50, 0.95, 0.96])?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    deck.set_rwkv_review_minimum(Some(3))?;
    col.add_or_update_deck(&mut deck)?;
    issue7_record_reviews_today(&mut col, deck_id, 1)?;

    issue7_extend_review_limit(&mut col, deck_id, 50)?;

    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0], cards[1]]);
    Ok(())
}

#[test]
fn issue7_increasing_the_review_limit_still_raises_the_cap() -> Result<()> {
    let mut col = Collection::new();
    let (deck_id, cards) = issue7_instant_deck(&mut col, 1, 0, &[0.50, 0.60, 0.97])?;
    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0]]);

    issue7_extend_review_limit(&mut col, deck_id, 1)?;

    assert_eq!(col.queue_as_ids(deck_id), vec![cards[0], cards[1]]);
    Ok(())
}

#[test]
fn issue7_congrats_review_limit_message_follows_rwkv_instant() -> Result<()> {
    let mut col = Collection::new();
    // Both cards are due by FSRS, neither by RWKV-Instant.
    let (deck_id, _) = issue7_instant_deck(&mut col, 9999, 0, &[0.95, 0.97])?;
    assert!(col.queue_as_ids(deck_id).is_empty());
    assert!(!col.congrats_info()?.review_remaining);
    // Custom study offers no extra reviews either.
    assert_eq!(col.custom_study_defaults(deck_id)?.available_review, 0);
    Ok(())
}

#[test]
fn issue7_congrats_reports_rwkv_due_reviews_held_back_by_the_limit() -> Result<()> {
    let mut col = Collection::new();
    let (deck_id, cards) = issue7_instant_deck(&mut col, 2, 0, &[0.40, 0.50, 0.95])?;
    // Two reviews done today use up the limit of 2.
    issue7_record_reviews_today(&mut col, deck_id, 2)?;
    assert!(col.queue_as_ids(deck_id).is_empty());
    assert!(col.congrats_info()?.review_remaining);
    assert_eq!(col.custom_study_defaults(deck_id)?.available_review, 2);

    // Once the RWKV-due cards are no longer due, nothing is held back,
    // even though the FSRS due date says otherwise.
    col.set_rwkv_review_queue_score_entries(
        deck_id,
        cards
            .iter()
            .map(|&card_id| {
                (
                    card_id,
                    RwkvReviewQueueScoreEntry {
                        retrievability: 0.95,
                        intervening_reviews: None,
                        target_retention: Some(0.9),
                    },
                )
            })
            .collect(),
    )?;
    assert!(!col.congrats_info()?.review_remaining);
    Ok(())
}
