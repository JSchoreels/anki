// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::hash::Hasher;

use fnv::FnvHasher;

use super::*;

#[test]
fn fsrs_retrievability_order_ignores_stale_decay() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    col.set_deck_fsrs7_defaults(deck.id);

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note1 = nt.new_note();
    let mut note2 = nt.new_note();
    col.add_note(&mut note1, deck.id)?;
    col.add_note(&mut note2, deck.id)?;

    let mut ids = col.search_cards("", SortMode::NoOrder)?;
    ids.sort();
    let timing = col.timing_today()?;
    let mut card1 = col.storage.get_card(ids[0])?.unwrap();
    let mut card2 = col.storage.get_card(ids[1])?.unwrap();
    for card in [&mut card1, &mut card2] {
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.due = 0;
        card.interval = 20;
        card.memory_state = Some(FsrsMemoryState {
            stability: 30.0,
            stability_internal: 30.0,
            stability_fast: None,
            difficulty: 5.0,
        });
        card.desired_retention = Some(0.8);
        card.last_review_time = Some(timing.now.adding_secs(-20 * 86_400));
    }
    card1.decay = Some(0.1);
    card2.decay = Some(2.0);
    col.storage.update_card(&card1)?;
    col.storage.update_card(&card2)?;

    // Exact FSRS ordering should tie on identical state/elapsed/DR and use
    // the normal id/mtime hash tiebreaker, not stale per-card decay.
    let first_queue = col.queue_as_ids(deck.id);
    assert_eq!(first_queue.len(), 2);
    assert!(first_queue.contains(&card1.id));
    assert!(first_queue.contains(&card2.id));
    assert_eq!(col.queue_as_ids(deck.id), first_queue);
    Ok(())
}

fn fnvhash_card_and_mod(card: &Card) -> i64 {
    let mut hasher = FnvHasher::default();
    hasher.write_i64(card.id.0);
    hasher.write_i64(card.mtime.0);
    hasher.finish() as i64
}

#[test]
fn fsrs_retrievability_order_interleaves_due_non_new_queues() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let day_learning = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::DayLearn,
        CardType::Relearn,
        timing.days_elapsed as i32,
        4 * 86_400,
        30.0,
    )?;
    let intraday_learning = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Learn,
        CardType::Relearn,
        (timing.now.0 - 1) as i32,
        6 * 86_400,
        30.0,
    )?;

    assert_eq!(
        col.queue_as_ids(deck.id),
        vec![intraday_learning, day_learning, review]
    );
    assert_eq!(col.counts(), [0, 2, 1]);
    Ok(())
}

#[test]
fn fsrs_descending_retrievability_order_interleaves_due_non_new_queues() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityDescending);

    let timing = col.timing_today()?;
    let review = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        2 * 86_400,
        30.0,
    )?;
    let day_learning = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::DayLearn,
        CardType::Relearn,
        timing.days_elapsed as i32,
        4 * 86_400,
        30.0,
    )?;
    let intraday_learning = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Learn,
        CardType::Relearn,
        (timing.now.0 - 1) as i32,
        6 * 86_400,
        30.0,
    )?;

    assert_eq!(
        col.queue_as_ids(deck.id),
        vec![review, day_learning, intraday_learning]
    );
    assert_eq!(col.counts(), [0, 2, 1]);
    Ok(())
}

#[test]
fn fsrs_review_order_respects_learning_priorities() -> Result<()> {
    for version in [FsrsVersion::Six, FsrsVersion::Seven] {
        for order in [
            ReviewCardOrder::RetrievabilityAscending,
            ReviewCardOrder::RetrievabilityDescending,
            ReviewCardOrder::RelativeOverdueness,
        ] {
            for (mix, intraday_mix) in [
                (ReviewMix::BeforeReviews, ReviewMix::MixWithReviews),
                (ReviewMix::MixWithReviews, ReviewMix::MixWithReviews),
                (ReviewMix::AfterReviews, ReviewMix::MixWithReviews),
                (ReviewMix::BeforeReviews, ReviewMix::BeforeReviews),
                (ReviewMix::MixWithReviews, ReviewMix::BeforeReviews),
                (ReviewMix::AfterReviews, ReviewMix::BeforeReviews),
                (ReviewMix::BeforeReviews, ReviewMix::AfterReviews),
                (ReviewMix::MixWithReviews, ReviewMix::AfterReviews),
                (ReviewMix::AfterReviews, ReviewMix::AfterReviews),
            ] {
                let mut col = Collection::new();
                col.set_config_bool(BoolKey::Fsrs, true, true)?;
                let mut deck = col.get_or_create_normal_deck("Default")?;
                col.set_deck_review_order(&mut deck, order);
                let mut config = col
                    .get_deck_config(deck.config_id().unwrap(), false)?
                    .unwrap();
                config.inner.fsrs_version = version as i32;
                config.inner.interday_learning_mix = mix as i32;
                config.inner.other = serde_json::to_vec(&serde_json::json!({
                    "jschoreels.deckoptions": {
                        "intraday_learning_mix": intraday_mix as i32,
                    },
                }))?;
                col.add_or_update_deck_config(&mut config)?;
                let timing = col.timing_today()?;
                let mut ranked_cards = Vec::new();
                for (queue, ctype, elapsed_days) in [
                    (CardQueue::DayLearn, CardType::Learn, 6),
                    (CardQueue::Review, CardType::Review, 5),
                    (CardQueue::Learn, CardType::Relearn, 4),
                    (CardQueue::Learn, CardType::Learn, 3),
                    (CardQueue::Review, CardType::Review, 2),
                    (CardQueue::DayLearn, CardType::Relearn, 1),
                ] {
                    let due = if queue == CardQueue::Learn {
                        (timing.now.0 - 1) as i32
                    } else {
                        timing.days_elapsed as i32
                    };
                    let id = add_memory_state_card(
                        &mut col,
                        deck.id,
                        queue,
                        ctype,
                        due,
                        elapsed_days * 86_400,
                        30.0,
                    )?;
                    ranked_cards.push((id, queue));
                }
                if order == ReviewCardOrder::RetrievabilityDescending {
                    ranked_cards.reverse();
                }
                let interday = ranked_cards
                    .iter()
                    .filter(|(_, queue)| *queue == CardQueue::DayLearn)
                    .map(|(id, _)| *id);
                let other = ranked_cards
                    .iter()
                    .filter(|(_, queue)| {
                        *queue != CardQueue::DayLearn
                            && (intraday_mix == ReviewMix::MixWithReviews
                                || *queue != CardQueue::Learn)
                    })
                    .map(|(id, _)| *id);
                let mut expected = match mix {
                    ReviewMix::BeforeReviews => interday.chain(other).collect::<Vec<_>>(),
                    ReviewMix::AfterReviews => other.chain(interday).collect(),
                    ReviewMix::MixWithReviews => ranked_cards
                        .iter()
                        .filter(|(_, queue)| {
                            intraday_mix == ReviewMix::MixWithReviews || *queue != CardQueue::Learn
                        })
                        .map(|(id, _)| *id)
                        .collect(),
                };
                let intraday = ranked_cards
                    .iter()
                    .filter(|(_, queue)| *queue == CardQueue::Learn)
                    .map(|(id, _)| *id);
                expected = match intraday_mix {
                    ReviewMix::BeforeReviews => intraday.chain(expected).collect(),
                    ReviewMix::AfterReviews => expected.into_iter().chain(intraday).collect(),
                    ReviewMix::MixWithReviews => expected,
                };
                assert_eq!(
                    col.queue_as_ids(deck.id),
                    expected,
                    "{version:?}, {order:?}, interday={mix:?}, intraday={intraday_mix:?}"
                );
                assert_eq!(col.counts(), [0, 4, 2]);

                for current_queue in [CardQueue::DayLearn, CardQueue::Learn] {
                    let current_id = ranked_cards
                        .iter()
                        .find(|(_, queue)| *queue == current_queue)
                        .unwrap()
                        .0;
                    let current = col.storage.get_card(current_id)?.unwrap();
                    let mut queues = col.build_queues_with_current_card(deck.id, Some(&current))?;
                    let preserved_order = std::iter::once(current_id)
                        .chain(expected.iter().copied().filter(|id| *id != current_id))
                        .collect::<Vec<_>>();
                    assert_eq!(
                        queues
                            .iter()
                            .map(|entry| entry.card_id())
                            .collect::<Vec<_>>(),
                        preserved_order,
                        "preserved current card: {version:?}, {order:?}, interday={mix:?}, intraday={intraday_mix:?}"
                    );
                    let counts = queues.counts();
                    assert_eq!([counts.new, counts.learning, counts.review], [0, 4, 2]);
                }
            }
        }
    }
    Ok(())
}

#[test]
fn fsrs_learning_priorities_preserve_review_limit_selection() -> Result<()> {
    for (mix, intraday_mix) in [
        (ReviewMix::BeforeReviews, ReviewMix::MixWithReviews),
        (ReviewMix::MixWithReviews, ReviewMix::MixWithReviews),
        (ReviewMix::AfterReviews, ReviewMix::MixWithReviews),
        (ReviewMix::BeforeReviews, ReviewMix::BeforeReviews),
        (ReviewMix::MixWithReviews, ReviewMix::BeforeReviews),
        (ReviewMix::AfterReviews, ReviewMix::BeforeReviews),
        (ReviewMix::BeforeReviews, ReviewMix::AfterReviews),
        (ReviewMix::MixWithReviews, ReviewMix::AfterReviews),
        (ReviewMix::AfterReviews, ReviewMix::AfterReviews),
    ] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, true)?;
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityDescending);
        col.set_deck_review_limit(deck.id, 1);
        let mut config = col
            .get_deck_config(deck.config_id().unwrap(), false)?
            .unwrap();
        config.inner.interday_learning_mix = mix as i32;
        config.inner.other = serde_json::to_vec(&serde_json::json!({
            "jschoreels.deckoptions": {
                "intraday_learning_mix": intraday_mix as i32,
            },
        }))?;
        col.add_or_update_deck_config(&mut config)?;
        let timing = col.timing_today()?;
        let review = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            86_400,
            30.0,
        )?;
        add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::DayLearn,
            CardType::Learn,
            timing.days_elapsed as i32,
            2 * 86_400,
            30.0,
        )?;
        let intraday = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Learn,
            CardType::Relearn,
            (timing.now.0 - 1) as i32,
            3 * 86_400,
            30.0,
        )?;
        let expected = if intraday_mix == ReviewMix::BeforeReviews {
            vec![intraday, review]
        } else {
            vec![review, intraday]
        };
        assert_eq!(
            col.queue_as_ids(deck.id),
            expected,
            "interday={mix:?}, intraday={intraday_mix:?}"
        );
        assert_eq!(col.counts(), [0, 1, 1]);
    }
    Ok(())
}

#[test]
fn fsrs_retrievability_order_uses_both_stabilities_and_difficulty() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    col.set_deck_fsrs7_defaults(deck.id);

    let timing = col.timing_today()?;
    let first = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        10.0,
    )?;
    let second = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        10.0,
    )?;

    let first_card = col.storage.get_card(first)?.unwrap();
    let second_card = col.storage.get_card(second)?.unwrap();
    let state_a = FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: Some(20.0),
        difficulty: 5.0,
    };
    let state_b = FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: Some(5.0),
        difficulty: 8.0,
    };
    let key_a = col.fsrs_current_retrievability_for_card_state(first, state_a, 20.0)?;
    let key_b = col.fsrs_current_retrievability_for_card_state(first, state_b, 20.0)?;
    assert_ne!(key_a, key_b);
    let (low_state, high_state) = if key_a < key_b {
        (state_a, state_b)
    } else {
        (state_b, state_a)
    };

    // Put the lower-R state second in the scalar helper's hash tie order,
    // so this test would fail if only slow stability were considered.
    let (high_r_id, low_r_id) =
        if fnvhash_card_and_mod(&first_card) < fnvhash_card_and_mod(&second_card) {
            (first, second)
        } else {
            (second, first)
        };

    let mut high_r = col.storage.get_card(high_r_id)?.unwrap();
    high_r.memory_state = Some(high_state);
    col.storage.update_card(&high_r)?;

    let mut low_r = col.storage.get_card(low_r_id)?.unwrap();
    low_r.memory_state = Some(low_state);
    col.storage.update_card(&low_r)?;

    let high_key = col.fsrs_current_retrievability_for_card_state(
        high_r.id,
        high_r.memory_state.unwrap(),
        20.0,
    )?;
    let low_key = col.fsrs_current_retrievability_for_card_state(
        low_r.id,
        low_r.memory_state.unwrap(),
        20.0,
    )?;
    assert!(low_key < high_key);
    assert_eq!(col.queue_as_ids(deck.id), vec![low_r_id, high_r_id]);
    Ok(())
}

#[test]
fn fsrs_batch_queue_order_matches_exact_scores_across_presets() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    col.set_deck_fsrs7_defaults(deck.id);
    let mut child = col.get_or_create_normal_deck("Default::Child")?;
    child.normal_mut()?.desired_retention = Some(0.95);
    col.add_or_update_deck(&mut child)?;
    let mut home = col.get_or_create_normal_deck("Home")?;
    home.normal_mut()?.desired_retention = Some(0.8);
    col.add_or_update_deck(&mut home)?;
    let timing = col.timing_today()?;
    assert_eq!(timing.days_elapsed, 0);
    // Exceed the preset resolver's small-batch threshold, and mix model
    // families so accidentally sharing a model across presets changes order.
    for index in 0..140 {
        let id = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Review,
            CardType::Review,
            timing.days_elapsed as i32,
            (index % 7 + 1) * 86_400,
            30.0,
        )?;
        let mut card = col.storage.get_card(id)?.unwrap();
        if index % 4 == 1 {
            card.deck_id = child.id;
        } else if index % 4 == 3 {
            card.original_deck_id = home.id;
            card.original_due = card.due;
        }
        if index == 0 {
            card.memory_state = None;
        } else {
            let state = card.memory_state.as_mut().unwrap();
            state.stability_fast = Some((index % 5 + 1) as f32);
            state.difficulty = (index % 9 + 1) as f32;
        }
        card.desired_retention = (index % 3 == 0).then_some(0.8);
        col.update_cards_maybe_undoable(vec![card.clone()], false)?;
        if index % 2 == 0 {
            col.add_tags_to_notes(&[card.note_id], "legacy-model")?;
        }
    }
    col.set_config(
        "fsrsPresetOverlay",
        &serde_json::json!({
            "presets": [{
                "id": "addon:test:legacy", "name": "Legacy", "fsrs_version": "six",
                "params": fsrs::FSRS6_DEFAULT_PARAMETERS, "desired_retention": 0.85,
                "historical_retention": 0.9, "ignore_revlogs_before_date": ""
            }],
            "rules": [{"search": "tag:legacy-model", "preset_id": "addon:test:legacy"}]
        }),
    )?;
    let cards = col.storage.get_all_cards();
    for order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::RetrievabilityDescending,
        ReviewCardOrder::RelativeOverdueness,
    ] {
        let mut config = col
            .get_deck_config(deck.config_id().unwrap(), false)?
            .unwrap();
        config.inner.review_order = order as i32;
        col.add_or_update_deck_config(&mut config)?;
        let mut builder = QueueBuilder::new(&mut col, deck.id)?;
        builder.context.timing = timing;
        col.storage
            .update_active_decks(&builder.context.root_deck)?;
        let mut expected = Vec::new();
        for card in &cards {
            let key = if let Some(state) = card.memory_state {
                let elapsed = (timing.now.0 - card.last_review_time.unwrap().0) as f32 / 86_400.0;
                if order == ReviewCardOrder::RelativeOverdueness {
                    col.fsrs_relative_overdueness_for_card_state(card, state, elapsed)?
                } else {
                    col.fsrs_current_retrievability_for_card_state(card.id, state, elapsed)?
                }
            } else {
                // Due on collection day zero: the legacy elapsed-day
                // calculation clamps a review before creation to zero.
                -0.001
            };
            expected.push((card.id, key, fnvhash_card_and_mod(card)));
        }
        expected.sort_by(|a, b| {
            let order_by_key = a.1.total_cmp(&b.1);
            let order_by_key = if order == ReviewCardOrder::RetrievabilityDescending {
                order_by_key.reverse()
            } else {
                order_by_key
            };
            order_by_key
                .then_with(|| a.2.cmp(&b.2))
                .then_with(|| a.0.cmp(&b.0))
        });
        // Exercise uncached overlay matching in the batched path.
        col.state.fsrs_preset_overlay_cache = None;
        builder.gather_cards(&mut col)?;
        assert_eq!(
            builder
                .r_sorted_non_new
                .iter()
                .map(|card| card.id)
                .collect::<Vec<_>>(),
            expected
                .into_iter()
                .map(|entry| entry.0)
                .collect::<Vec<_>>(),
            "{order:?}"
        );
    }
    Ok(())
}

#[test]
fn fsrs_relative_overdueness_uses_the_card_target_interval() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RelativeOverdueness);
    col.set_deck_fsrs7_defaults(deck.id);

    let timing = col.timing_today()?;
    let first = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        10.0,
    )?;
    let second = add_memory_state_card(
        &mut col,
        deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        10.0,
    )?;
    let first_card = col.storage.get_card(first)?.unwrap();
    let second_card = col.storage.get_card(second)?.unwrap();
    let (low_hash_id, high_hash_id) =
        if fnvhash_card_and_mod(&first_card) < fnvhash_card_and_mod(&second_card) {
            (first, second)
        } else {
            (second, first)
        };

    let state = first_card.memory_state.unwrap();
    let mut target_a_card = first_card.clone();
    target_a_card.desired_retention = Some(0.8);
    let target_a_key = col.fsrs_relative_overdueness_for_card_state(&target_a_card, state, 20.0)?;
    let mut target_b_card = first_card;
    target_b_card.desired_retention = Some(0.95);
    let target_b_key = col.fsrs_relative_overdueness_for_card_state(&target_b_card, state, 20.0)?;
    assert_ne!(target_a_key, target_b_key);
    let (lower_key_target, higher_key_target) = if target_a_key < target_b_key {
        (0.8, 0.95)
    } else {
        (0.95, 0.8)
    };

    // Exact R is identical for both cards, so assign the lower relative-
    // overdueness key against the normal hash order to catch an R-only sort.
    let mut low_hash_card = col.storage.get_card(low_hash_id)?.unwrap();
    low_hash_card.desired_retention = Some(higher_key_target);
    col.storage.update_card(&low_hash_card)?;
    let mut high_hash_card = col.storage.get_card(high_hash_id)?.unwrap();
    high_hash_card.desired_retention = Some(lower_key_target);
    col.storage.update_card(&high_hash_card)?;

    assert_eq!(col.queue_as_ids(deck.id), vec![high_hash_id, low_hash_id]);
    Ok(())
}

#[test]
fn fsrs_retrievability_order_applies_limits_after_sorting_filtered_child_cards() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;

    let mut parent = DeckAdder::new("Parent").add(&mut col);
    let study = DeckAdder::new("Parent::Study").add(&mut col);
    let filtered = DeckAdder::new("Parent::Filtered")
        .filtered(true)
        .add(&mut col);
    col.set_deck_review_order(&mut parent, ReviewCardOrder::RetrievabilityAscending);
    col.set_deck_review_limit(parent.id, 1);

    let timing = col.timing_today()?;
    let lower_retrievability_card = add_memory_state_card(
        &mut col,
        study.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        30.0,
    )?;
    let filtered_card = add_memory_state_card(
        &mut col,
        study.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        86_400,
        30.0,
    )?;

    let mut card = col.storage.get_card(filtered_card)?.unwrap();
    card.original_deck_id = card.deck_id;
    card.deck_id = filtered.id;
    card.original_due = card.due;
    card.due = -100_000;
    col.storage.update_card(&card)?;

    assert_eq!(col.queue_as_ids(parent.id), vec![lower_retrievability_card]);
    Ok(())
}

#[test]
fn fsrs_retrievability_order_uses_actual_r_across_child_decks() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;

    let mut parent = DeckAdder::new("Parent").add(&mut col);
    let low_r_deck = DeckAdder::new("Parent::LowR").add(&mut col);
    let high_r_deck = DeckAdder::new("Parent::HighR").add(&mut col);
    col.set_deck_review_order(&mut parent, ReviewCardOrder::RetrievabilityAscending);

    let timing = col.timing_today()?;
    let low_r_card = add_memory_state_card(
        &mut col,
        low_r_deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        20 * 86_400,
        30.0,
    )?;
    let high_r_card = add_memory_state_card(
        &mut col,
        high_r_deck.id,
        CardQueue::Review,
        CardType::Review,
        timing.days_elapsed as i32,
        86_400,
        30.0,
    )?;

    let mut low_r = col.storage.get_card(low_r_card)?.unwrap();
    low_r.desired_retention = Some(0.1);
    col.storage.update_card(&low_r)?;
    let mut high_r = col.storage.get_card(high_r_card)?.unwrap();
    high_r.desired_retention = Some(0.9999);
    col.storage.update_card(&high_r)?;

    let low_retrievability = col.fsrs_current_retrievability_for_card(low_r_card, 30.0, 20.0)?;
    let high_retrievability = col.fsrs_current_retrievability_for_card(high_r_card, 30.0, 1.0)?;
    assert!(low_retrievability < high_retrievability);
    assert_eq!(col.queue_as_ids(parent.id), vec![low_r_card, high_r_card]);
    Ok(())
}

#[test]
fn fsrs_review_orders_respect_learn_ahead_after_due_and_new_cards() -> Result<()> {
    for version in [FsrsVersion::Six, FsrsVersion::Seven] {
        for order in [
            ReviewCardOrder::RetrievabilityAscending,
            ReviewCardOrder::RetrievabilityDescending,
            ReviewCardOrder::RelativeOverdueness,
        ] {
            for intraday_mix in [
                ReviewMix::BeforeReviews,
                ReviewMix::MixWithReviews,
                ReviewMix::AfterReviews,
            ] {
                let mut col = Collection::new();
                col.set_config_bool(BoolKey::Fsrs, true, true)?;
                let mut deck = col.get_or_create_normal_deck("Default")?;
                col.set_deck_review_order(&mut deck, order);
                let mut config = col
                    .get_deck_config(deck.config_id().unwrap(), false)?
                    .unwrap();
                config.inner.fsrs_version = version as i32;
                config.inner.new_mix = ReviewMix::AfterReviews as i32;
                config.inner.other = serde_json::to_vec(&serde_json::json!({
                    "jschoreels.deckoptions": {
                        "intraday_learning_mix": intraday_mix as i32,
                    },
                }))?;
                col.add_or_update_deck_config(&mut config)?;
                let timing = col.timing_today()?;
                let review = add_memory_state_card(
                    &mut col,
                    deck.id,
                    CardQueue::Review,
                    CardType::Review,
                    timing.days_elapsed as i32,
                    2 * 86_400,
                    30.0,
                )?;
                let new_card = CardAdder::new().deck(deck.id).add(&mut col)[0].id;
                let relearning = add_memory_state_card(
                    &mut col,
                    deck.id,
                    CardQueue::Learn,
                    CardType::Relearn,
                    (timing.now.0 + 60) as i32,
                    6 * 86_400,
                    30.0,
                )?;
                let learning = add_memory_state_card(
                    &mut col,
                    deck.id,
                    CardQueue::Learn,
                    CardType::Learn,
                    (timing.now.0 + 90) as i32,
                    86_400,
                    30.0,
                )?;

                for (ahead_secs, early) in [(0, false), (30, false), (240 * 60, true)] {
                    col.set_learn_ahead_secs(ahead_secs)?;
                    let mut builder = QueueBuilder::new(&mut col, deck.id)?;
                    col.storage
                        .update_active_decks(&builder.context.root_deck)?;
                    // Keep both future cards intraday, even just before rollover.
                    builder.context.timing.next_day_at = timing.now.adding_secs(86_400);
                    builder.gather_cards(&mut col)?;
                    let mut queues = builder.build(ahead_secs.into());
                    let expected = if early {
                        vec![review, new_card, relearning, learning]
                    } else {
                        vec![review, new_card]
                    };
                    assert_eq!(
                        queues
                            .iter()
                            .map(|entry| entry.card_id())
                            .collect::<Vec<_>>(),
                        expected,
                        "{version:?}, {order:?}, {intraday_mix:?}, ahead={ahead_secs}"
                    );
                    let counts = queues.counts();
                    assert_eq!(
                        [counts.new, counts.learning, counts.review],
                        [1, if early { 2 } else { 0 }, 1],
                        "{version:?}, {order:?}, {intraday_mix:?}, ahead={ahead_secs}"
                    );
                }
            }
        }
    }
    Ok(())
}

#[test]
fn intraday_learning_only_includes_sorted_due_cards_and_learn_ahead() -> Result<()> {
    use anki_proto::scheduler::GetQueuedCardsRequest;

    use crate::services::SchedulerService;

    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, true)?;
    let mut deck = col.get_or_create_normal_deck("Default")?;
    col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
    let timing = col.timing_today()?;
    let now = timing.now.0 as i32;
    let today = timing.days_elapsed as i32;
    let mut add = |queue, ctype, due| {
        add_memory_state_card(&mut col, deck.id, queue, ctype, due, 86_400, 30.0)
    };
    let due = add(CardQueue::Learn, CardType::Relearn, now - 60)?;
    let ahead = add(CardQueue::Learn, CardType::Learn, now + 60)?;
    add(CardQueue::Learn, CardType::Learn, now + 600)?;
    add(CardQueue::DayLearn, CardType::Learn, today)?;
    add(CardQueue::Review, CardType::Review, today)?;
    CardAdder::new().deck(deck.id).add(&mut col);

    let mut builder = QueueBuilder::new(&mut col, deck.id)?;
    col.storage.update_active_decks(&deck)?;
    // Keep the future cards in today's queue even when run near rollover.
    builder.context.timing.next_day_at = timing.now.adding_secs(86_400);
    builder.gather_cards(&mut col)?;
    col.state.card_queues = Some(builder.build(120));
    for skip_scheduling_states in [false, true] {
        let queued = SchedulerService::get_queued_cards(
            &mut col,
            GetQueuedCardsRequest {
                fetch_limit: 1,
                intraday_learning_only: true,
                skip_scheduling_states,
            },
        )?;
        let cards: Vec<_> = queued
            .cards
            .iter()
            .map(|entry| (entry.card.as_ref().unwrap().id, entry.states.is_some()))
            .collect();
        assert_eq!(
            cards,
            [
                (due.0, !skip_scheduling_states),
                (ahead.0, !skip_scheduling_states)
            ]
        );
        assert_eq!(
            [queued.new_count, queued.learning_count, queued.review_count],
            [1, 3, 1]
        );
    }
    Ok(())
}

#[test]
fn fsrs_learn_ahead_refreshes_empty_queue_counts() -> Result<()> {
    for order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::RetrievabilityDescending,
        ReviewCardOrder::RelativeOverdueness,
    ] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, true)?;
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_review_order(&mut deck, order);
        let now = TimestampSecs::now();
        let learning = add_memory_state_card(
            &mut col,
            deck.id,
            CardQueue::Learn,
            CardType::Learn,
            now.adding_secs(60).0 as i32,
            60,
            30.0,
        )?;
        let mut builder = QueueBuilder::new(&mut col, deck.id)?;
        col.storage
            .update_active_decks(&builder.context.root_deck)?;
        builder.context.timing.next_day_at = now.adding_secs(86_400);
        builder.gather_cards(&mut col)?;
        let mut queues = builder.build(0);
        assert_eq!(queues.counts.learning, 0);

        let due = queues.intraday_learning[0].due;
        queues.learn_ahead_secs = 30;
        queues.current_learning_cutoff = due.adding_secs(-31);
        assert!(queues.iter().next().is_none());
        queues.current_learning_cutoff = due.adding_secs(-30);
        assert_eq!(queues.iter().next().unwrap().card_id(), learning);

        // Simulate an empty queue whose cutoff predates the card entering
        // the learn-ahead window. Refreshing counts must also make it selectable.
        queues.current_learning_cutoff = now.adding_secs(-120);
        queues.learn_ahead_secs = 120;
        assert_eq!(queues.counts().learning, 1);
        assert_eq!(queues.iter().next().unwrap().card_id(), learning);
    }
    Ok(())
}

#[test]
fn fsrs_learn_ahead_survives_answers_and_undo_redo() -> Result<()> {
    for order in [
        ReviewCardOrder::RetrievabilityAscending,
        ReviewCardOrder::RetrievabilityDescending,
        ReviewCardOrder::RelativeOverdueness,
    ] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, true)?;
        col.set_learn_ahead_secs(240 * 60)?;
        let mut deck = col.get_or_create_normal_deck("Default")?;
        col.set_deck_review_order(&mut deck, order);
        col.set_deck_fsrs7_defaults(deck.id);
        let card = CardAdder::new().deck(deck.id).add(&mut col)[0].id;

        assert_eq!(col.answer_again().card_id, card);
        assert_eq!(col.counts(), [0, 1, 0]);
        assert_eq!(col.get_next_card()?.unwrap().card.id, card);
        assert_eq!(col.answer_again().card_id, card);
        assert_eq!(col.counts(), [0, 1, 0]);
        assert_eq!(col.get_next_card()?.unwrap().card.reps, 2);

        col.undo()?;
        assert_eq!(col.counts(), [0, 1, 0]);
        let restored = col.get_next_card()?.unwrap().card;
        assert_eq!((restored.id, restored.reps), (card, 1));
        col.redo()?;
        assert_eq!(col.counts(), [0, 1, 0]);
        let restored = col.get_next_card()?.unwrap().card;
        assert_eq!((restored.id, restored.reps), (card, 2));
    }
    Ok(())
}

#[test]
fn fsrs_retrievability_order_preserves_new_card_mix() -> Result<()> {
    for (new_mix, intraday_mix) in [
        (ReviewMix::BeforeReviews, ReviewMix::BeforeReviews),
        (ReviewMix::AfterReviews, ReviewMix::BeforeReviews),
        (ReviewMix::BeforeReviews, ReviewMix::AfterReviews),
        (ReviewMix::AfterReviews, ReviewMix::AfterReviews),
        (ReviewMix::BeforeReviews, ReviewMix::MixWithReviews),
        (ReviewMix::AfterReviews, ReviewMix::MixWithReviews),
    ] {
        for interday_mix in [
            ReviewMix::BeforeReviews,
            ReviewMix::MixWithReviews,
            ReviewMix::AfterReviews,
        ] {
            let mut col = Collection::new();
            col.set_config_bool(BoolKey::Fsrs, true, true)?;
            let mut deck = col.get_or_create_normal_deck("Default")?;
            col.set_deck_review_order(&mut deck, ReviewCardOrder::RetrievabilityAscending);
            let deck_config_id = deck.config_id().unwrap();
            let mut config = col.get_deck_config(deck_config_id, false)?.unwrap();
            config.inner.new_mix = new_mix as i32;
            config.inner.interday_learning_mix = interday_mix as i32;
            config.inner.other = serde_json::to_vec(&serde_json::json!({
                "jschoreels.deckoptions": {
                    "intraday_learning_mix": intraday_mix as i32,
                },
            }))?;
            col.add_or_update_deck_config(&mut config)?;

            let new_card = CardAdder::new().add(&mut col)[0].id;
            let timing = col.timing_today()?;
            let review = add_memory_state_card(
                &mut col,
                deck.id,
                CardQueue::Review,
                CardType::Review,
                timing.days_elapsed as i32,
                2 * 86_400,
                30.0,
            )?;
            let interday = add_memory_state_card(
                &mut col,
                deck.id,
                CardQueue::DayLearn,
                CardType::Learn,
                timing.days_elapsed as i32,
                4 * 86_400,
                30.0,
            )?;

            let intraday = add_memory_state_card(
                &mut col,
                deck.id,
                CardQueue::Learn,
                CardType::Relearn,
                (timing.now.0 - 1) as i32,
                86_400,
                30.0,
            )?;

            let mut expected = if interday_mix == ReviewMix::AfterReviews {
                vec![review, interday]
            } else {
                vec![interday, review]
            };
            if intraday_mix == ReviewMix::MixWithReviews {
                let position = if interday_mix == ReviewMix::AfterReviews {
                    1
                } else {
                    2
                };
                expected.insert(position, intraday);
            }
            if new_mix == ReviewMix::BeforeReviews {
                expected.insert(0, new_card);
            } else {
                expected.push(new_card);
            }
            match intraday_mix {
                ReviewMix::BeforeReviews => expected.insert(0, intraday),
                ReviewMix::AfterReviews => expected.push(intraday),
                ReviewMix::MixWithReviews => {}
            }
            assert_eq!(
                col.queue_as_ids(deck.id),
                expected,
                "new: {new_mix:?}, interday: {interday_mix:?}, intraday: {intraday_mix:?}"
            );
            assert_eq!(col.counts(), [1, 2, 1]);
        }
    }
    Ok(())
}
