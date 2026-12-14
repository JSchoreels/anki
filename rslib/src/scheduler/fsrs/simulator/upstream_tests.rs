// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use anki_proto::scheduler::SimulateFsrsReviewRequest;

use super::*;

fn base_request() -> SimulateFsrsReviewRequest {
    SimulateFsrsReviewRequest {
        params: vec![], // leave empty so fsrs fills defaults in tests
        desired_retention: 0.85f32,
        deck_size: 50u32,
        days_to_simulate: 20u32,
        new_limit: 5u32,
        review_limit: 1000u32,
        max_interval: 365u32,
        search: "".to_string(),
        new_cards_ignore_review_limit: false,
        easy_days_percentages: vec![0.0f32, 0.0f32, 0.0f32, 0.0f32, 0.0f32, 0.0f32, 0.0f32],
        review_order: ReviewCardOrder::Random as i32,
        suspend_after_lapse_count: Some(3u32),
        historical_retention: 0.9f32,
        learning_step_count: 3u32,
        relearning_step_count: 2u32,
        ..Default::default()
    }
}

#[test]
fn simulator_does_not_crash_with_review_priority_functions() {
    let mut col = Collection::new();
    let review_orders = [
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
    ];

    let parameters = [
        &fsrs::DEFAULT_PARAMETERS[..21], /* FSRS-6 (Sliced due to the potential of more
                                          * parameters in the future) */
        &fsrs::DEFAULT_PARAMETERS[..19], // FSRS-5
        &fsrs::DEFAULT_PARAMETERS[..17], // FSRS-4
    ];

    for params in parameters {
        for review_order in review_orders {
            let req = SimulateFsrsReviewRequest {
                params: params.to_vec(),
                review_order: review_order as i32,
                ..base_request()
            };
            let _ = col.simulate_review(req).unwrap();
        }
    }
}

fn infer_ctype_from_queue(queue: CardQueue) -> CardType {
    // None of the code in this file references the card type but
    // this is included to match up with actual functionality in case it ever does.
    match queue {
        CardQueue::Learn | CardQueue::PreviewRepeat => CardType::Learn,
        CardQueue::DayLearn | CardQueue::Review => CardType::Review,
        CardQueue::New => CardType::New,
        CardQueue::Suspended | CardQueue::SchedBuried | CardQueue::UserBuried => CardType::Review,
    }
}

fn card_from_queue(queue: CardQueue) -> Card {
    Card {
        queue,
        ctype: infer_ctype_from_queue(queue),
        ..Default::default()
    }
}

fn convert(card: Card) -> Option<fsrs::Card> {
    let params = Arc::new(fsrs::check_and_fill_parameters(&[]).unwrap());
    let model = FSRS::new(&params).unwrap();
    let memory_state = FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 3.0,
    };
    Card::convert(card, 10, memory_state, 0.85, params.clone(), &model)
}

#[test]
fn card_convert_clamps_last_date() {
    let future = convert(Card {
        queue: CardQueue::Review,
        ctype: CardType::Review,
        due: 20,
        original_due: 20,
        interval: 5,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(future.last_date, 0.0);
    assert_eq!(future.due, 10.0);

    let past = convert(Card {
        queue: CardQueue::Review,
        ctype: CardType::Review,
        due: 20,
        original_due: 20,
        interval: 30,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(past.last_date, -20.0);

    let filtered = convert(Card {
        queue: CardQueue::Review,
        ctype: CardType::Review,
        due: 7,
        original_due: 42,
        original_deck_id: DeckId(1),
        interval: 15,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(filtered.due, 32.0);
}

#[test]
fn card_convert_handles_learning_cards() {
    let learn = convert(Card {
        queue: CardQueue::Learn,
        ctype: CardType::Learn,
        interval: 10,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(learn.last_date, 0.0);
    assert_eq!(learn.due, 0.0);
}

#[test]
fn card_convert_resets_due_and_last_date_for_learn_and_buried_cards() {
    // Non-trivial due and interval, so that treating these queues like review
    // cards (due = 10, last_date = -5 here) would fail the assertions.
    for queue in [
        CardQueue::Learn,
        CardQueue::SchedBuried,
        CardQueue::UserBuried,
    ] {
        let converted = convert(Card {
            due: 20,
            original_due: 20,
            interval: 15,
            lapses: 2,
            ..card_from_queue(queue)
        })
        .unwrap();
        assert_eq!(converted.due, 0.0, "due for {queue:?}");
        assert_eq!(converted.last_date, 0.0, "last_date for {queue:?}");
        assert_eq!(converted.interval, 15.0, "interval for {queue:?}");
        assert_eq!(converted.lapses, 2, "lapses for {queue:?}");
    }
}

#[test]
fn card_convert_handles_day_learn_cards() {
    // Cards in the day learning queue are converted like review cards: relative
    // due and interval are kept, unlike intraday learning cards.
    let day_learn = convert(Card {
        queue: CardQueue::DayLearn,
        ctype: CardType::Relearn,
        due: 20,
        original_due: 20,
        interval: 15,
        lapses: 2,
        ..Default::default()
    })
    .unwrap();
    assert_eq!(day_learn.due, 10.0);
    assert_eq!(day_learn.last_date, -5.0);
    assert_eq!(day_learn.interval, 15.0);
    assert_eq!(day_learn.lapses, 2);
}

#[test]
fn card_convert_handles_queues() {
    for queue in [
        CardQueue::Review,
        CardQueue::DayLearn,
        CardQueue::Learn,
        CardQueue::SchedBuried,
        CardQueue::UserBuried,
    ] {
        assert!(convert(card_from_queue(queue)).is_some());
    }

    for queue in [
        CardQueue::New,
        CardQueue::PreviewRepeat,
        CardQueue::Suspended,
    ] {
        assert!(convert(card_from_queue(queue)).is_none());
    }
}

/// Adds a review card that has no memory state, as happens when its revlog
/// is truncated or ignored, so the simulator has to fall back to SM-2.
fn col_with_review_card_without_memory_state() -> Result<(Collection, Card)> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    let mut card = col
        .storage
        .all_cards_of_note(note.id)?
        .into_iter()
        .next()
        .unwrap();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.due = 25;
    card.original_due = 25;
    card.interval = 20;
    card.ease_factor = 2500;
    card.memory_state = None;
    card.desired_retention = None;
    card.decay = None;
    col.storage.update_card(&card)?;
    Ok((col, card))
}

#[test]
fn request_config_uses_sm2_fallback_and_fills_fsrs_values() -> Result<()> {
    let (mut col, card) = col_with_review_card_without_memory_state()?;

    // Use a decay that differs from the default so we can tell that it comes from
    // the request's params and not from a fallback.
    let mut params = fsrs::DEFAULT_PARAMETERS.to_vec();
    params[20] = 0.3;

    let req = SimulateFsrsReviewRequest {
        params: params.clone(),
        desired_retention: 0.91,
        deck_size: 1,
        new_limit: 0,
        ..base_request()
    };

    let (_, cards) = col.simulate_request_to_config(&req)?;

    assert_eq!(cards.len(), 1);
    // Make sure that the cards desired rentetion is filled in automatically
    assert!(
        (cards[0].desired_retention - 0.91).abs() < 1e-6,
        "expected desired retention to be 0.91, got {}",
        cards[0].desired_retention
    );
    // Parameter 20 controls decay, so this also checks that the decay comes from
    // the request.
    assert_eq!(
        *cards[0].parameters, params,
        "expected the converted card to carry the requested params"
    );
    // The memory state must be the one derived from the card's ease and interval.
    // The fork starts FSRS-7 cards at the state's 90% recall interval, so the
    // expected stability goes through the same conversion as the simulator.
    let model = FSRS::new(&req.params)?;
    let expected: FsrsMemoryState = memory_state_from_sm2_with_params(
        &model,
        &req.params,
        card.ease_factor(),
        card.interval as f32,
        req.historical_retention,
    )?
    .into();
    assert_eq!(
        cards[0].stability,
        simulation_stability(&model, expected, &req.params)
    );
    assert_eq!(cards[0].difficulty, expected.difficulty);
    assert!(
        cards[0].stability > 0.0,
        "expected stability to be positive, got {}",
        cards[0].stability
    );
    assert!(
        cards[0].difficulty.is_finite(),
        "expected difficulty to be finite, got {}",
        cards[0].difficulty
    );
    assert!(
        cards[0].last_date <= 0.0,
        "expected last_date to be <= 0, got {}",
        cards[0].last_date
    );

    let card_1 = cards[0].clone();

    // Reset the card
    col.storage.update_card(&card)?;

    let req = SimulateFsrsReviewRequest {
        historical_retention: 0.80,
        ..req
    };

    let (_, cards) = col.simulate_request_to_config(&req)?;

    // If this errors then sm2 was not used as a fallback as it is the only part to
    // use historical_retention
    assert_ne!(
        card_1.stability, cards[0].stability,
        "expected stability to change with historical retention"
    );

    Ok(())
}

#[test]
fn request_config_drops_cards_when_sm2_fallback_fails() -> Result<()> {
    let (mut col, _) = col_with_review_card_without_memory_state()?;

    let req = SimulateFsrsReviewRequest {
        deck_size: 1,
        new_limit: 0,
        ..base_request()
    };
    let (_, cards) = col.simulate_request_to_config(&req)?;
    assert_eq!(cards.len(), 1, "the card converts with a valid retention");

    // A historical retention of 1.0 makes the SM-2 conversion return an error
    // (infinite stability), so the card must be skipped instead of failing the
    // whole simulation.
    let req = SimulateFsrsReviewRequest {
        historical_retention: 1.0,
        ..req
    };
    let (config, cards) = col.simulate_request_to_config(&req)?;
    assert!(cards.is_empty(), "expected the card to be dropped");
    assert_eq!(config.deck_size, 0);

    Ok(())
}

#[test]
fn request_config_keeps_requested_step_counts() -> Result<()> {
    let mut col = Collection::new();

    // Different from each other and from the base request (3 and 2), so that
    // swapping them or falling back to a default would be noticed.
    let req = SimulateFsrsReviewRequest {
        learning_step_count: 4,
        relearning_step_count: 5,
        ..base_request()
    };
    let (config, _) = col.simulate_request_to_config(&req)?;
    assert_eq!(config.learning_step_count, 4);
    assert_eq!(config.relearning_step_count, 5);

    // No steps at all must be preserved too, not replaced by a default.
    let req = SimulateFsrsReviewRequest {
        learning_step_count: 0,
        relearning_step_count: 0,
        ..base_request()
    };
    let (config, _) = col.simulate_request_to_config(&req)?;
    assert_eq!(config.learning_step_count, 0);
    assert_eq!(config.relearning_step_count, 0);

    Ok(())
}

#[test]
fn simulate_request_to_config_counts_already_introduced_cards() -> Result<()> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    col.set_config_bool(BoolKey::Fsrs, true, false).unwrap();

    // Answer one card so one card is introduced today, and then simulate with
    // three new cards to be introduced
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;
    col.answer_easy();

    let req = SimulateFsrsReviewRequest {
        desired_retention: 0.9,
        deck_size: 3, // 3 additional new cards to be introduced
        new_limit: 3,
        days_to_simulate: 1,
        search: "*".to_string(),
        ..base_request()
    };

    let (_, cards) = col.simulate_request_to_config(&req)?;

    // New cards are the only ones without a previous review.
    let new_card_dues = cards
        .iter()
        .filter(|c| c.last_date == f32::NEG_INFINITY)
        .map(|c| c.due)
        .collect_vec();

    // With a limit of 3 per day and 1 card already introduced today, only 2 of the
    // new cards fit in the first day. Ignoring the already introduced card would
    // give [0.0, 0.0, 0.0] instead.
    assert_eq!(new_card_dues, vec![0.0, 0.0, 1.0]);
    // The already introduced card is also part of the simulation.
    assert_eq!(cards.len(), 4);

    Ok(())
}
