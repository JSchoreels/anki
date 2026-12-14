// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use super::*;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::config::BoolKey;
use crate::deckconfig::FsrsVersion;
use crate::deckconfig::LeechAction;
use crate::deckconfig::ReviewCardOrder;
use crate::deckconfig::ReviewMix;
use crate::ops::Op;
use crate::scheduler::fsrs::preset::AddonFsrsPreset;
use crate::scheduler::fsrs::preset::AddonFsrsVersion;
use crate::scheduler::fsrs::preset::FsrsPresetOverlay;
use crate::scheduler::fsrs::preset::FsrsPresetRule;
use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;
use crate::scheduler::states::IntervalKind;
use crate::scheduler::states::LearnState;
use crate::scheduler::states::NewState;
use crate::scheduler::states::NormalState;
use crate::scheduler::states::ReviewState;
use crate::search::SortMode;
use crate::tests::NoteAdder;

fn current_state(col: &mut Collection, card_id: CardId) -> CardState {
    col.get_scheduling_states(card_id).unwrap().current
}

fn low_retention_fsrs7_params() -> Vec<f32> {
    vec![
        0.0113, 0.7801, 2.2056, 17.8287, 5.7900, 0.4527, 3.1686, 2.1464, 0.2876, 1.2004, 0.4385,
        0.0057, 0.8110, 0.2112, 0.5439, 1.7069, 0.9438, 0.3588, 3.6203, 0.3262, 0.0060, 0.2524,
        2.6739, 0.5529, 1.3967, 2.5000, 0.9966, 0.0630, 0.2528, 0.6248, 0.9734, 0.1204, 0.6260,
        0.1575,
    ]
}

const SHORT_TERM_RELEARNING_RETENTION: f32 = 0.85;

#[test]
fn fsrs7_next_states_carry_the_s90_as_stability() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    let note = crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
    let fsrs = FSRS::new(&fsrs::DEFAULT_PARAMETERS)?;
    let states = col.get_scheduling_states(cid)?;
    let CardState::Normal(NormalState::Learning(good)) = states.good else {
        panic!("a new card stays in learning on Good: {:?}", states.good);
    };
    let state = good.memory_state.unwrap();
    assert_ne!(state.stability, state.stability_internal);
    assert_eq!(
        state.stability,
        fsrs.interval_at_retrievability(state.into(), 0.9)
    );
    Ok(())
}

#[test]
fn fsrs7_uses_fractional_elapsed_time_for_review_cards() {
    const HOUR: i64 = 3_600;
    const DAY: i64 = 86_400;
    let monday = 1_000 * DAY;
    let last_review = TimestampSecs(monday + 23 * HOUR);
    let now = TimestampSecs(monday + 2 * DAY + 5 * HOUR);
    let mut card = Card::new(NoteId(1), 0, DeckId(1), 0);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;

    assert_eq!(fsrs_elapsed_days(&card, last_review, now, now, true), 1.25);
    assert_eq!(fsrs_elapsed_days(&card, now, now, last_review, true), 0.0);
}

fn add_due_review_card(
    col: &mut Collection,
    interval: u32,
    lapses: u32,
    memory_state: Option<FsrsMemoryState>,
) -> Result<CardId> {
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = interval;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.lapses = lapses;
    card.memory_state = memory_state;
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-(interval as i64) * 86_400));
    col.storage.update_card(&card)?;
    col.clear_study_queues();

    Ok(card.id)
}

#[test]
fn rwkv_s90_answer_preserves_undo_and_internal_fsrs_stability() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    let cid = add_due_review_card(
        &mut col,
        10,
        0,
        Some(FsrsMemoryState {
            stability: 10.0,
            stability_internal: 10.0,
            stability_fast: None,
            difficulty: 5.0,
        }),
    )?;

    let states = col.get_scheduling_states(cid)?;
    let mut new_state = states.good;
    let CardState::Normal(NormalState::Review(review)) = &mut new_state else {
        panic!("expected Good to be a review state");
    };
    review.memory_state = Some(FsrsMemoryState {
        stability: 1.0,
        stability_internal: 7.0,
        stability_fast: None,
        difficulty: 5.0,
    });

    col.answer_card(&mut CardAnswer {
        card_id: cid,
        current_state: states.current,
        new_state,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: None,
        desired_retention_override_is_final: false,
        rwkv_s90: Some(20.0),
        rwkv_retrievability: Some(0.62),
        rwkv_review_kind: None,
        from_queue: true,
    })?;

    let card = col.storage.get_card(cid)?.unwrap();
    let memory_state = card.memory_state.unwrap();
    assert_eq!(memory_state.stability, 20.0);
    assert_eq!(memory_state.stability_internal, 7.0);
    let cached_retrievability: f32 = col.storage.db.query_row(
        "select prediction from search_stats_rwkv_review_retrievability",
        [],
        |row| row.get(0),
    )?;
    assert!((cached_retrievability - 0.62).abs() < 1e-6);
    assert_eq!(col.can_undo(), Some(&Op::AnswerCard));

    Ok(())
}

#[test]
fn rwkv_s90_answer_without_memory_state_stores_matching_fsrs7_state() -> Result<()> {
    let mut col = Collection::new();
    let cid = add_due_review_card(&mut col, 10, 0, None)?;
    let states = col.get_scheduling_states(cid)?;

    col.answer_card(&mut CardAnswer {
        card_id: cid,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: None,
        desired_retention_override_is_final: false,
        rwkv_s90: Some(20.0),
        rwkv_retrievability: None,
        rwkv_review_kind: None,
        from_queue: true,
    })?;

    let memory_state = col.storage.get_card(cid)?.unwrap().memory_state.unwrap();
    let fsrs = FSRS::new(&fsrs::DEFAULT_PARAMETERS)?;
    let s90 = fsrs.interval_at_retrievability(memory_state.into(), 0.9);
    assert_eq!(memory_state.stability, 20.0);
    assert!((s90 - 20.0).abs() < 0.01, "{s90}");
    Ok(())
}

#[test]
fn rwkv_review_kind_is_written_in_answer_transaction() -> Result<()> {
    let mut col = Collection::new();
    let cid = add_due_review_card(&mut col, 10, 0, None)?;
    let states = col.get_scheduling_states(cid)?;

    col.answer_card(&mut CardAnswer {
        card_id: cid,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: None,
        desired_retention_override_is_final: false,
        rwkv_s90: None,
        rwkv_retrievability: None,
        rwkv_review_kind: Some(RevlogReviewKind::Relearning as u32),
        from_queue: true,
    })?;

    let revlogs = col.storage.get_revlog_entries_for_card(cid)?;
    assert_eq!(revlogs.len(), 1);
    assert_eq!(revlogs[0].review_kind, RevlogReviewKind::Relearning);
    assert_eq!(col.can_undo(), Some(&Op::AnswerCard));

    Ok(())
}

#[test]
fn same_day_review_does_not_consume_another_daily_limit_credit() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
    col.update_default_deck_config(|config| {
        config.same_day_reviews_ignore_review_limit = true;
    });
    let card_id = add_due_review_card(&mut col, 10, 0, None)?;
    let states = col.get_scheduling_states(card_id)?;

    col.answer_card(&mut CardAnswer {
        card_id,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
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

    let timing = col.timing_today()?;
    let mut card = col.storage.get_card(card_id)?.unwrap();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.due = timing.days_elapsed as i32;
    col.storage.update_card(&card)?;
    let states = col.get_scheduling_states(card_id)?;
    col.answer_card(&mut CardAnswer {
        card_id,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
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

    let deck = col.get_deck(DeckId(1))?.unwrap();
    assert_eq!(deck.common.review_studied, 1);
    Ok(())
}

#[test]
fn review_does_not_count_same_day_lapses() -> Result<()> {
    for (fsrs_enabled, skip_queues, reviewed_today, stored_review_time, expected_lapses) in [
        (true, true, true, true, 7),
        (true, true, true, false, 7),
        (true, true, false, true, 8),
        (true, false, true, true, 7),
        (true, false, false, true, 8),
        (false, true, true, true, 7),
        (false, false, true, true, 7),
        (false, false, true, false, 7),
        (false, false, false, true, 8),
        (false, false, false, false, 8),
    ] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, fsrs_enabled, false)?;
        col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, skip_queues, false)?;
        col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)?;
        col.update_default_deck_config(|config| {
            config.leech_threshold = 8;
            config.leech_action = LeechAction::Suspend as i32;
        });
        let card_id = add_due_review_card(
            &mut col,
            1,
            7,
            Some(FsrsMemoryState {
                stability: 1.0,
                stability_internal: 1.0,
                stability_fast: None,
                difficulty: 5.0,
            }),
        )?;
        let timing = col.timing_today()?;
        let mut card = col.storage.get_card(card_id)?.unwrap();
        let last_review_time = if reviewed_today {
            timing.now
        } else {
            timing.next_day_at.adding_secs(-86_401)
        };
        card.last_review_time = stored_review_time.then_some(last_review_time);
        col.storage.update_card(&card)?;
        if !stored_review_time {
            col.storage.add_revlog_entry(
                &crate::revlog::RevlogEntry {
                    id: last_review_time.as_millis().into(),
                    cid: card_id,
                    button_chosen: 1,
                    interval: 1,
                    ease_factor: 2500,
                    review_kind: RevlogReviewKind::Review,
                    ..Default::default()
                },
                true,
            )?;
        }
        let states = col.get_scheduling_states(card_id)?;
        assert_eq!(states.again.review_state().unwrap().lapses, expected_lapses);
        assert_eq!(states.again.leeched(), expected_lapses == 8);

        col.answer_card(&mut CardAnswer {
            card_id,
            current_state: states.current,
            new_state: states.again,
            rating: Rating::Again,
            answered_at: TimestampMillis::now(),
            milliseconds_taken: 0,
            custom_data: None,
            desired_retention_override: None,
            desired_retention_override_is_final: false,
            rwkv_s90: None,
            rwkv_retrievability: None,
            rwkv_review_kind: None,
            from_queue: false,
        })?;

        let card = col.storage.get_card(card_id)?.unwrap();
        assert_eq!(card.lapses, expected_lapses);
        assert_eq!(card.queue == CardQueue::Suspended, expected_lapses == 8);
        let note = col.storage.get_note(card.note_id)?.unwrap();
        assert_eq!(
            note.tags.iter().any(|tag| tag == LEECH_TAG),
            expected_lapses == 8
        );
        assert_eq!(
            col.storage.get_revlog_entries_for_card(card_id)?.len(),
            if stored_review_time { 1 } else { 2 }
        );
        col.undo()?;
        assert_eq!(col.storage.get_card(card_id)?.unwrap().lapses, 7);
        col.redo()?;
        assert_eq!(
            col.storage.get_card(card_id)?.unwrap().lapses,
            expected_lapses
        );
    }
    Ok(())
}

#[test]
fn grade_now_does_not_count_same_day_lapse_after_successful_review() -> Result<()> {
    for fsrs_enabled in [false, true] {
        for filtered in [false, true] {
            let mut col = Collection::new();
            col.set_config_bool(BoolKey::Fsrs, fsrs_enabled, false)?;
            col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, false, false)?;
            col.update_default_deck_config(|config| {
                config.leech_threshold = 8;
                config.leech_action = LeechAction::Suspend as i32;
            });
            let card_id = add_due_review_card(&mut col, 10, 7, None)?;
            col.grade_now(anki_proto::scheduler::GradeNowRequest {
                card_ids: vec![card_id.into()],
                rating: anki_proto::scheduler::card_answer::Rating::Good as i32,
                card_options: vec![],
            })?;

            if filtered {
                let mut deck = Deck::new_filtered();
                deck.filtered_mut()?.search_terms[0].search = format!("cid:{card_id}");
                col.add_or_update_deck(&mut deck)?;
                assert_eq!(col.rebuild_filtered_deck(deck.id)?.output, 1);
                assert!(matches!(
                    col.get_scheduling_states(card_id)?.current,
                    CardState::Filtered(FilteredState::Rescheduling(_))
                ));
            }

            col.grade_now(anki_proto::scheduler::GradeNowRequest {
                card_ids: vec![card_id.into()],
                rating: anki_proto::scheduler::card_answer::Rating::Again as i32,
                card_options: vec![],
            })?;

            let card = col.storage.get_card(card_id)?.unwrap();
            assert_eq!(card.lapses, 7);
            assert_ne!(card.queue, CardQueue::Suspended);
            let note = col.storage.get_note(card.note_id)?.unwrap();
            assert!(!note.tags.iter().any(|tag| tag == LEECH_TAG));
            assert_eq!(col.storage.get_revlog_entries_for_card(card_id)?.len(), 2);
        }
    }
    Ok(())
}

#[test]
fn rwkv_instant_lapse_ignores_model_delays_and_preserves_leech_handling() -> Result<()> {
    for allow_same_day in [false, true] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
        col.set_config_bool(
            BoolKey::FsrsShortTermWithStepsEnabled,
            allow_same_day,
            false,
        )?;
        col.update_default_deck_config(|config| {
            // Keep the first FSRS interval in Review so Instant can select the repeat.
            config.desired_retention = 0.75;
            config.relearn_steps.clear();
            config.rwkv_review_instant_order_enabled = true;
            config.rwkv_review_allow_same_day_review = true;
            config.rwkv_review_min_intervening_reviews = 0;
            config.rwkv_review_min_elapsed_secs = 0;
            config.leech_threshold = 2;
            config.leech_action = LeechAction::Suspend as i32;
        });
        let card_id = add_due_review_card(
            &mut col,
            10,
            0,
            Some(FsrsMemoryState {
                stability: 10.0,
                stability_internal: 10.0,
                stability_fast: None,
                difficulty: 5.0,
            }),
        )?;
        col.set_rwkv_review_queue_scores(
            DeckId(1),
            std::collections::HashMap::from([(card_id, 0.1)]),
        )?;
        assert_eq!(col.answer_again().card_id, card_id);
        let card = col.storage.get_card(card_id)?.unwrap();
        assert_eq!(card.queue, CardQueue::Review);
        assert_eq!(card.lapses, 1);
        assert!(card.due > col.timing_today()?.days_elapsed as i32);

        col.set_rwkv_review_queue_scores(
            DeckId(1),
            std::collections::HashMap::from([(card_id, 0.1)]),
        )?;
        assert_eq!(col.answer_again().card_id, card_id);
        let card = col.storage.get_card(card_id)?.unwrap();
        assert_eq!(card.queue, CardQueue::Review);
        assert_eq!(card.lapses, 1);
        assert_eq!(col.storage.get_revlog_entries_for_card(card_id)?.len(), 2);
        if allow_same_day {
            assert_eq!(card.ctype, CardType::Relearn);
            assert!(card.review_step_secs.is_some());
            assert_eq!(card.remaining_steps(), 0);
        }
        col.set_rwkv_review_queue_scores(
            DeckId(1),
            std::collections::HashMap::from([(card_id, 0.1)]),
        )?;
        assert_eq!(col.get_next_card()?.unwrap().card.id, card_id);
        col.set_rwkv_review_queue_scores(
            DeckId(1),
            std::collections::HashMap::from([(card_id, 0.99)]),
        )?;
        assert!(col.get_next_card()?.is_none());
    }
    Ok(())
}

#[test]
fn describe_next_states_includes_fuzz_delta() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::ShowFuzzDeltaAboveAnswerButtons, true, false)?;
    let states = SchedulingStates {
        current: NewState::default().into(),
        again: ReviewState {
            scheduled_days: 4,
            fuzz_delta_days: 1,
            ..Default::default()
        }
        .into(),
        hard: ReviewState {
            scheduled_days: 3,
            ..Default::default()
        }
        .into(),
        good: ReviewState {
            scheduled_days: 5,
            fuzz_delta_days: -1,
            ..Default::default()
        }
        .into(),
        easy: LearnState {
            scheduled_secs: 600,
            elapsed_secs: 0,
            remaining_steps: 1,
            memory_state: None,
        }
        .into(),
        dynamic_desired_retentions: None,
        dynamic_desired_retention_enabled: false,
    };

    let labels = col.describe_next_states(&states)?;

    assert_eq!(labels[0], "4d (+1d)");
    assert_eq!(labels[1], "3d");
    assert_eq!(labels[2], "5d (-1d)");
    assert_eq!(labels[3], "<10m");

    Ok(())
}

// Test that deck-specific desired retention is used when available
#[test]
fn deck_specific_desired_retention() -> Result<()> {
    let mut col = Collection::new();

    // Enable FSRS
    col.set_config_bool(BoolKey::Fsrs, true, false)?;

    // Create a deck with specific desired retention
    let deck_id = DeckId(1);
    let deck = col.get_deck(deck_id)?.unwrap();
    let mut deck_clone = (*deck).clone();
    deck_clone.normal_mut().unwrap().desired_retention = Some(0.85);
    col.update_deck(&mut deck_clone)?;

    // Create a card in this deck
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, deck_id)?;

    // Get the card using search_cards
    let cards = col.search_cards(note.id, SortMode::NoOrder)?;
    let card = col.storage.get_card(cards[0])?.unwrap();

    // Test that the card state updater uses deck-specific desired retention
    let updater = col.card_state_updater(card, None)?;

    // Print debug information
    println!("FSRS enabled: {}", col.get_config_bool(BoolKey::Fsrs));
    println!("Desired retention: {:?}", updater.desired_retention);

    // Verify that the desired retention is from the deck, not the config
    assert_eq!(updater.desired_retention, Some(0.85));

    Ok(())
}

#[test]
fn leech_only_if_young_gates_sm2_tagging_and_suspension() -> Result<()> {
    let answer_with_lapse_multiplier = |lapse_multiplier: f32| -> Result<(Card, Vec<String>)> {
        let mut col = Collection::new();
        col.update_default_deck_config(|config| {
            config.leech_action = LeechAction::Suspend as i32;
            config.leech_threshold = 2;
            config.leech_only_if_young = true;
            config.lapse_multiplier = lapse_multiplier;
        });
        add_due_review_card(&mut col, 100, 1, None)?;

        let post_answer = col.answer_again();
        let card = col.storage.get_card(post_answer.card_id)?.unwrap();
        let tags = col.storage.get_note(card.note_id)?.unwrap().tags;
        Ok((card, tags))
    };

    let (mature_card, mature_tags) = answer_with_lapse_multiplier(0.5)?;
    assert_eq!(mature_card.interval, 50);
    assert_ne!(mature_card.queue, CardQueue::Suspended);
    assert!(mature_tags.is_empty());

    let (young_card, young_tags) = answer_with_lapse_multiplier(0.1)?;
    assert_eq!(young_card.interval, 10);
    assert_eq!(young_card.queue, CardQueue::Suspended);
    assert!(young_tags.iter().any(|tag| tag == LEECH_TAG));
    assert!(young_tags.iter().any(|tag| tag == AUTO_SUSPEND_TAG));

    Ok(())
}

#[test]
fn desired_retention_override_recomputes_states_and_is_saved() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.65;
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;

    let default_states = col.get_scheduling_states(card.id)?;
    let override_states =
        col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.95))?;

    let CardState::Normal(NormalState::Review(default_good)) = default_states.good else {
        panic!("expected default Good to be review");
    };
    let CardState::Normal(NormalState::Review(override_good)) = override_states.good else {
        panic!("expected override Good to be review");
    };
    assert!(
        override_good.scheduled_days < default_good.scheduled_days,
        "higher desired retention should produce a shorter Good interval"
    );

    col.answer_card(&mut CardAnswer {
        card_id: card.id,
        current_state: override_states.current,
        new_state: override_states.good,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: Some(0.95),
        desired_retention_override_is_final: false,
        rwkv_s90: None,
        rwkv_retrievability: None,
        rwkv_review_kind: None,
        from_queue: true,
    })?;

    let card = col.storage.get_card(card.id)?.unwrap();
    assert_eq!(card.desired_retention, Some(0.95));

    Ok(())
}

#[test]
fn final_desired_retention_override_preserves_the_answer_target() -> Result<()> {
    use crate::services::SchedulerService;

    fn answer(is_final: bool) -> Result<(f32, f32)> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.update_default_deck_config(|config| {
            config.fsrs_dynamic_desired_retention_enabled = true;
            config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
            config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
            config.fsrs_dynamic_desired_retention_avg_drs = vec![0.8, 0.9];
            config.fsrs_dynamic_desired_retention_min = 0.75;
            config.fsrs_dynamic_desired_retention_max = 0.95;
        });
        NoteAdder::basic(&mut col).add(&mut col);
        let card_id = col.answer_easy().card_id;
        col.set_due_date(&[card_id], "0", None)?;
        let states =
            col.get_scheduling_states_with_desired_retention_override(card_id, Some(0.85))?;
        let mapped = states.dynamic_desired_retentions.unwrap()[2];
        let states: anki_proto::scheduler::SchedulingStates = states.into();
        let _ = SchedulerService::answer_card(
            &mut col,
            anki_proto::scheduler::CardAnswer {
                card_id: card_id.0,
                current_state: states.current,
                new_state: states.good,
                rating: anki_proto::scheduler::card_answer::Rating::Good as i32,
                answered_at_millis: TimestampMillis::now().0,
                desired_retention_override: Some(0.85),
                desired_retention_override_is_final: is_final,
                ..Default::default()
            },
        )?;
        Ok((col.get_first_card().desired_retention.unwrap(), mapped))
    }

    let (saved_base, mapped) = answer(false)?;
    let (saved_final, _) = answer(true)?;
    assert_eq!(saved_base, (mapped * 100.0).round() / 100.0);
    assert_ne!(saved_base, 0.85);
    assert_eq!(saved_final, 0.85);
    Ok(())
}

#[test]
fn final_desired_retention_override_requires_a_valid_target() -> Result<()> {
    use crate::services::SchedulerService;

    let mut col = Collection::new();
    NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    let states: anki_proto::scheduler::SchedulingStates =
        col.get_scheduling_states(card.id)?.into();
    for target in [None, Some(0.0), Some(1.1), Some(f32::NAN)] {
        let result = SchedulerService::answer_card(
            &mut col,
            anki_proto::scheduler::CardAnswer {
                card_id: card.id.0,
                current_state: states.current.clone(),
                new_state: states.good.clone(),
                rating: anki_proto::scheduler::card_answer::Rating::Good as i32,
                answered_at_millis: TimestampMillis::now().0,
                desired_retention_override: target,
                desired_retention_override_is_final: true,
                ..Default::default()
            },
        );
        assert!(result.is_err());
        assert_eq!(col.get_first_card(), card);
    }
    Ok(())
}

#[test]
fn desired_retention_override_outside_dynamic_dr_range_uses_fixed_dr() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.85;
        config.fsrs_dynamic_desired_retention_enabled = true;
        config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
        config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
        config.fsrs_dynamic_desired_retention_avg_drs = vec![0.8, 0.9];
        config.fsrs_dynamic_desired_retention_min = 0.75;
        config.fsrs_dynamic_desired_retention_max = 0.95;
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;

    let updater = col.card_state_updater(card.clone(), Some(0.95))?;
    let fixed_states =
        col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.95))?;
    let dynamic_states =
        col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.85))?;

    assert_eq!(updater.desired_retention, Some(0.95));
    assert!(updater.dynamic_desired_retentions.is_none());
    assert!(fixed_states.dynamic_desired_retentions.is_none());
    assert!(dynamic_states.dynamic_desired_retentions.is_some());

    Ok(())
}

#[test]
fn desired_retention_override_outside_dynamic_dr_range_can_clamp() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.85;
        config.fsrs_dynamic_desired_retention_enabled = true;
        config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
        config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
        config.fsrs_dynamic_desired_retention_avg_drs = vec![0.8, 0.9];
        config.fsrs_dynamic_desired_retention_min = 0.75;
        config.fsrs_dynamic_desired_retention_max = 0.95;
        config.fsrs_dynamic_desired_retention_clamp = true;
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;

    let states = col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.95))?;

    assert!(states.dynamic_desired_retentions.is_some());

    Ok(())
}

#[test]
fn desired_retention_override_takes_precedence_over_addon_preset() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.65;
    });
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:matched".into(),
                name: "Matched".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: low_retention_fsrs7_params(),
                desired_retention: 0.8,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "front".into(),
                preset_id: "addon:test:matched".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    NoteAdder::basic(&mut col)
        .fields(&["front", "back"])
        .add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;

    let overlay_updater = col.card_state_updater(card.clone(), None)?;
    assert_eq!(overlay_updater.desired_retention, Some(0.8));

    let override_states =
        col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.95))?;
    col.answer_card(&mut CardAnswer {
        card_id: card.id,
        current_state: override_states.current,
        new_state: override_states.good,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: Some(0.95),
        desired_retention_override_is_final: false,
        rwkv_s90: None,
        rwkv_retrievability: None,
        rwkv_review_kind: None,
        from_queue: true,
    })?;

    let card = col.storage.get_card(card.id)?.unwrap();
    assert_eq!(card.desired_retention, Some(0.95));

    Ok(())
}

#[test]
fn addon_preset_dynamic_dr_is_exposed_on_scheduling_states() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.65;
    });
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:matched".into(),
                name: "Matched".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: low_retention_fsrs7_params(),
                desired_retention: 0.9,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                fsrs_dynamic_desired_retention_enabled: true,
                fsrs_dynamic_desired_retention_params: vec![0.0; 15],
                fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
                fsrs_dynamic_desired_retention_avg_drs: vec![0.9, 0.8],
                fsrs_dynamic_desired_retention_min: 0.75,
                fsrs_dynamic_desired_retention_max: 0.95,
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "front".into(),
                preset_id: "addon:test:matched".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    NoteAdder::basic(&mut col)
        .fields(&["front", "back"])
        .add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;

    let states = col.get_scheduling_states_with_desired_retention_override(card.id, Some(0.9))?;

    assert!(states.dynamic_desired_retention_enabled);
    assert!(states.dynamic_desired_retentions.is_some());

    Ok(())
}

#[test]
fn fsrs_relearning_good_uses_fractional_same_day_elapsed_time() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = SHORT_TERM_RELEARNING_RETENTION;
        config.relearn_steps = vec![];
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;
    let mut card = col.get_first_card();
    let now = TimestampSecs::now();
    card.ctype = CardType::Relearn;
    card.queue = CardQueue::Learn;
    card.due = now.0 as i32;
    card.interval = 1;
    card.lapses = 1;
    card.remaining_steps = 0;
    card.memory_state = Some(FsrsMemoryState {
        stability: 0.0001,
        stability_internal: 0.0001,
        stability_fast: None,
        difficulty: 9.796331,
    });
    card.last_review_time = Some(now.adding_secs(-105));
    col.storage.update_card(&card)?;

    let states = col.get_scheduling_states(card.id)?;
    let CardState::Normal(NormalState::Relearning(state)) = states.good else {
        panic!("expected Good to stay in short-term relearning");
    };
    let good_minutes = state.learning.scheduled_secs as f32 / 60.0;
    assert!(
        good_minutes > 30.0,
        "same-day Good should use elapsed seconds and grow beyond the stuck minute interval, got {good_minutes}m"
    );
    assert!(
        good_minutes < 12.0 * 60.0,
        "regression setup should still exercise short-term relearning, got {good_minutes}m"
    );
    Ok(())
}

#[test]
fn preset_learning_steps_advance_in_review_queue() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
    col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, false, false)?;
    col.update_default_deck_config(|config| {
        config.learn_steps = vec![1.0, 10.0];
        config.review_order = ReviewCardOrder::RetrievabilityAscending as i32;
    });
    NoteAdder::basic(&mut col).add(&mut col);

    let queued = col.get_next_card()?.unwrap();
    let card_id = queued.card.id;
    let states = queued.states.unwrap();
    let answered_at = TimestampSecs::now().adding_secs(-60);
    col.answer_card(&mut CardAnswer {
        card_id,
        current_state: states.current,
        new_state: states.again,
        rating: Rating::Again,
        // The one-minute step has reached its due time when we poll the queue.
        answered_at: answered_at.as_millis(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: None,
        desired_retention_override_is_final: false,
        rwkv_s90: None,
        rwkv_retrievability: None,
        rwkv_review_kind: None,
        from_queue: true,
    })?;
    let waiting = col.storage.get_card(card_id)?.unwrap();
    assert_eq!(waiting.queue, CardQueue::Review);
    assert_eq!(
        waiting.review_step_due_at(),
        Some(answered_at.adding_secs(60))
    );
    assert_eq!(waiting.remaining_steps, 2);
    assert_eq!(col.counts(), [0, 0, 1]);
    assert_eq!(col.search_cards("is:due", SortMode::NoOrder)?, [card_id]);

    assert_eq!(col.answer_good().card_id, card_id);
    let waiting = col.storage.get_card(card_id)?.unwrap();
    assert_eq!(waiting.queue, CardQueue::Review);
    assert_eq!(waiting.remaining_steps, 1);
    let due = waiting.last_review_time.unwrap().adding_secs(600);
    assert_eq!(waiting.review_step_due_at(), Some(due));
    assert_eq!(col.counts(), [0, 0, 0]);
    assert!(col.search_cards("is:due", SortMode::NoOrder)?.is_empty());

    let timing = col.timing_today()?;
    for (now, expected) in [(due.adding_secs(-1), 0), (due, 1)] {
        let counts = col.due_counts(SchedTimingToday { now, ..timing }, 0)?;
        assert_eq!(counts[&waiting.deck_id].review, expected);
        assert_eq!(counts[&waiting.deck_id].learning, 0);
    }
    col.undo()?;
    assert_eq!(col.get_next_card()?.unwrap().card.remaining_steps, 2);
    col.redo()?;
    assert_eq!(
        col.storage.get_card(card_id)?.unwrap().review_step_due_at(),
        Some(due)
    );
    assert!(col.get_next_card()?.is_none());
    Ok(())
}

#[test]
fn fsrs_relearning_good_saves_model_interval_as_timed_review() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)?;
    col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = SHORT_TERM_RELEARNING_RETENTION;
        config.relearn_steps = vec![1.0, 10.0];
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;
    let mut card = col.get_first_card();
    let now = TimestampSecs::now();
    let mut scheduler_info = col.scheduler_info()?;
    scheduler_info.timing.next_day_at = now.adding_secs(60);
    col.state.scheduler_info = Some(scheduler_info);
    card.ctype = CardType::Relearn;
    card.queue = CardQueue::Learn;
    card.due = now.0 as i32;
    card.interval = 1;
    card.lapses = 1;
    card.remaining_steps = 1;
    card.memory_state = Some(FsrsMemoryState {
        stability: 0.0001,
        stability_internal: 0.0001,
        stability_fast: None,
        difficulty: 9.796331,
    });
    card.last_review_time = Some(now.adding_secs(-105));
    col.storage.update_card(&card)?;

    let states = col.get_scheduling_states(card.id)?;
    let IntervalKind::InSecs(scheduled_secs) = states.good.interval_kind() else {
        panic!("expected a short model interval, got {:?}", states.good);
    };
    assert!((1_800..43_200).contains(&scheduled_secs));

    col.answer_card(&mut CardAnswer {
        card_id: card.id,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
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

    let revlogs = col.storage.get_revlog_entries_for_card(card.id)?;
    assert_eq!(revlogs.len(), 1);
    assert_eq!(revlogs[0].interval, -(scheduled_secs as i32));
    let card = col.storage.get_card(card.id)?.unwrap();
    assert_eq!(card.reps, 1);
    assert_eq!(card.ctype, CardType::Relearn);
    assert_eq!(card.queue, CardQueue::Review);
    assert_eq!(card.remaining_steps, 0);
    assert_eq!(card.review_step_secs, Some(scheduled_secs));
    Ok(())
}

#[test]
fn fractional_scheduling_obeys_same_day_setting_when_no_preset_step_applies() -> Result<()> {
    for allow_same_day in [false, true] {
        for skip_learning_queue in [false, true] {
            let mut col = Collection::new();
            col.set_config_bool(BoolKey::Fsrs, true, false)?;
            col.set_config_bool(
                BoolKey::FsrsShortTermWithStepsEnabled,
                allow_same_day,
                false,
            )?;
            col.set_config_bool(
                BoolKey::FsrsLearningQueuesDisabled,
                skip_learning_queue,
                false,
            )?;
            col.update_default_deck_config(|config| {
                config.fsrs_version = FsrsVersion::Seven as i32;
                config.learn_steps.clear();
                config.relearn_steps.clear();
            });
            NoteAdder::basic(&mut col).add(&mut col);
            let mut card = col.get_first_card();
            for card_type in [
                CardType::New,
                CardType::Learn,
                CardType::Review,
                CardType::Relearn,
            ] {
                card.ctype = card_type;
                card.queue = match card_type {
                    CardType::New => CardQueue::New,
                    CardType::Review => CardQueue::Review,
                    _ => CardQueue::Learn,
                };
                card.remaining_steps = 0;
                card.interval = 1;
                card.last_review_time = Some(TimestampSecs::now().adding_secs(-60));
                card.memory_state = Some(FsrsMemoryState {
                    stability: 1.0,
                    stability_internal: 1.0,
                    stability_fast: Some(1.0),
                    difficulty: 5.0,
                });
                col.storage.update_card(&card)?;
                // RWKV-Curve supplies unrounded intervals through this same path.
                let states = col.scheduling_states_with_intervals(
                    card.id,
                    [Some(0.125), Some(0.25), Some(0.375), Some(0.4375)],
                )?;
                for (state, expected_secs) in [states.again, states.hard, states.good, states.easy]
                    .into_iter()
                    .zip([10_800, 21_600, 32_400, 37_800])
                {
                    if allow_same_day {
                        let learning = match state {
                            CardState::Normal(NormalState::Learning(learning)) => learning,
                            CardState::Normal(NormalState::Relearning(relearning)) => {
                                relearning.learning
                            }
                            _ => panic!("expected a short-term state: {state:?}"),
                        };
                        assert_eq!(learning.scheduled_secs, expected_secs);
                        assert_eq!(learning.remaining_steps, 0);
                    } else {
                        let CardState::Normal(NormalState::Review(review)) = state else {
                            panic!("expected day-based Review for {card_type:?}: {state:?}");
                        };
                        assert!(review.scheduled_days >= 1);
                    }
                }
            }
        }
    }
    Ok(())
}

#[test]
fn rwkv_relearning_graduates_on_a_day_interval_after_the_final_step() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)?;
    col.set_config_bool(BoolKey::FsrsLearningQueuesDisabled, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = low_retention_fsrs7_params();
        config.desired_retention = 0.65;
        config.learn_steps = vec![1.0, 10.0];
        config.relearn_steps = vec![1.0, 10.0];
    });

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;
    let now = TimestampSecs::now();
    let mut relearn_card = col.get_first_card();
    relearn_card.ctype = CardType::Relearn;
    relearn_card.queue = CardQueue::Learn;
    relearn_card.due = now.0 as i32;
    relearn_card.interval = 1;
    relearn_card.lapses = 1;
    relearn_card.remaining_steps = 1;
    relearn_card.memory_state = Some(FsrsMemoryState {
        stability: 0.0001,
        stability_internal: 0.0001,
        stability_fast: None,
        difficulty: 9.796331,
    });
    relearn_card.last_review_time = Some(now.adding_secs(-105));
    col.storage.update_card(&relearn_card)?;

    let states =
        col.scheduling_states_with_intervals(relearn_card.id, [None, None, Some(1.0), None])?;
    assert!(matches!(
        states.good,
        CardState::Normal(NormalState::Review(_))
    ));

    col.answer_card(&mut CardAnswer {
        card_id: relearn_card.id,
        current_state: states.current,
        new_state: states.good,
        rating: Rating::Good,
        answered_at: TimestampMillis::now(),
        milliseconds_taken: 0,
        custom_data: None,
        desired_retention_override: None,
        desired_retention_override_is_final: false,
        rwkv_s90: None,
        rwkv_retrievability: None,
        rwkv_review_kind: Some(RevlogReviewKind::Relearning as u32),
        from_queue: true,
    })?;

    let card = col.storage.get_card(relearn_card.id)?.unwrap();
    assert_eq!(card.ctype, CardType::Review);
    assert_eq!(card.queue, CardQueue::Review);
    let revlogs = col.storage.get_revlog_entries_for_card(card.id)?;
    assert_eq!(revlogs.len(), 1);
    assert_eq!(revlogs[0].review_kind, RevlogReviewKind::Relearning);

    col.update_default_deck_config(|config| {
        config.review_order = ReviewCardOrder::RetrievabilityAscending as i32;
        config.rwkv_review_instant_order_enabled = true;
        config.rwkv_review_allow_same_day_review = true;
        config.rwkv_review_min_intervening_reviews = 0;
        config.rwkv_review_min_elapsed_secs = 0;
    });
    col.set_rwkv_review_queue_scores(DeckId(1), std::collections::HashMap::from([(card.id, 0.1)]))?;

    assert_eq!(col.counts(), [0, 0, 1]);
    let queued = col.get_next_card()?.unwrap();
    assert_eq!(queued.card.id, card.id);
    assert_eq!(queued.card.ctype, CardType::Review);
    assert_eq!(queued.card.queue, CardQueue::Review);
    Ok(())
}

#[test]
fn get_scheduling_states_inner_fills_missing_fsrs_fields_on_returned_card() -> Result<()> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    // Graduate without FSRS so the stored card has no decay/dr.
    // This could happen if the card is moved between decks in an earlier version.
    col.answer_easy();
    let card_id = col.get_first_card().id;
    let mut stored = col.storage.get_card(card_id)?.unwrap();
    stored.memory_state = None;
    col.storage.update_card(&stored)?;

    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.clear_study_queues();

    let input = col.storage.get_card(card_id)?.unwrap();
    assert!(input.memory_state.is_none());

    let (_, returned) = col.get_scheduling_states_inner(input, None)?;
    assert!(returned.memory_state.is_some());

    let stored = col.storage.get_card(card_id)?.unwrap();
    assert!(stored.memory_state.is_none());

    Ok(())
}

// make sure the 'current' state for a card matches the
// state we applied to it
#[test]
fn state_application() -> Result<()> {
    let mut col = Collection::new();
    if col.timing_today()?.near_cutoff() {
        return Ok(());
    }
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;

    // new->learning
    let post_answer = col.answer_again();
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Learn);
    assert_eq!(card.remaining_steps, 2);

    // learning step
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let post_answer = col.answer_good();
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Learn);
    assert_eq!(card.remaining_steps, 1);

    // graduation
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let mut post_answer = col.answer_good();
    // compensate for shifting the due date
    if let CardState::Normal(NormalState::Review(state)) = &mut post_answer.new_state {
        state.elapsed_days = 1;
    };
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Review);
    assert_eq!(card.interval, 1);
    assert_eq!(card.remaining_steps, 0);

    // answering a review card again; easy boost
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let mut post_answer = col.answer_easy();
    if let CardState::Normal(NormalState::Review(state)) = &mut post_answer.new_state {
        state.elapsed_days = 4;
    };
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Review);
    assert_eq!(card.interval, 4);
    assert_eq!(card.ease_factor, 2650);

    // Same-day failure after graduation enters relearning without adding a lapse.
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let mut post_answer = col.answer_again();
    if let CardState::Normal(NormalState::Relearning(state)) = &mut post_answer.new_state {
        state.review.elapsed_days = 1;
    };
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Learn);
    assert_eq!(card.ctype, CardType::Relearn);
    assert_eq!(card.interval, 1);
    assert_eq!(card.ease_factor, 2450);
    assert_eq!(card.lapses, 0);

    // failed in relearning
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let mut post_answer = col.answer_again();
    if let CardState::Normal(NormalState::Relearning(state)) = &mut post_answer.new_state {
        state.review.elapsed_days = 1;
    };
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Learn);
    assert_eq!(card.lapses, 0);

    // re-graduating
    col.storage.db.execute_batch("update cards set due=0")?;
    col.clear_study_queues();
    let mut post_answer = col.answer_good();
    if let CardState::Normal(NormalState::Review(state)) = &mut post_answer.new_state {
        state.elapsed_days = 1;
    };
    let mut current = current_state(&mut col, post_answer.card_id);
    col.set_elapsed_secs_equal(&post_answer.new_state, &mut current);
    assert_eq!(post_answer.new_state, current);
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    assert_eq!(card.queue, CardQueue::Review);
    assert_eq!(card.interval, 1);

    Ok(())
}

pub(crate) fn v3_test_collection(cards: usize) -> Result<(Collection, Vec<CardId>)> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    for _ in 0..cards {
        let mut note = Note::new(&nt);
        col.add_note(&mut note, DeckId(1))?;
    }
    let cids = col.search_cards("", SortMode::NoOrder)?;
    Ok((col, cids))
}

macro_rules! assert_counts {
    ($col:ident, $new:expr, $learn:expr, $review:expr) => {{
        let tree = $col.deck_tree(Some(TimestampSecs::now())).unwrap();
        assert_eq!(tree.new_count, $new);
        assert_eq!(tree.learn_count, $learn);
        assert_eq!(tree.review_count, $review);
        let queued = $col.get_queued_cards(1, false, false).unwrap();
        assert_eq!(queued.new_count, $new);
        assert_eq!(queued.learning_count, $learn);
        assert_eq!(queued.review_count, $review);
    }};
}

#[test]
fn new_limited_by_reviews() -> Result<()> {
    let (mut col, cids) = v3_test_collection(4)?;
    // The final answer schedules a learning card a 10-minute step ahead. Run
    // shortly before the daily cutoff (e.g. 3:50-4:00 GMT with the default 4am
    // rollover), that step crosses into the next day and the card is no longer
    // counted as intraday learning, so the expected counts break. Skip in that
    // window, as the sibling timing-sensitive tests do.
    if col.timing_today()?.near_cutoff() {
        return Ok(());
    }
    col.set_due_date(&cids[0..2], "0", None)?;
    // set a limit of 3 reviews, which should give us 2 reviews and 1 new card
    let mut conf = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
    conf.inner.reviews_per_day = 3;
    conf.inner.set_new_mix(ReviewMix::BeforeReviews);
    col.storage.update_deck_conf(&conf)?;

    assert_counts!(col, 1, 0, 2);
    // first card is the new card
    col.answer_good();
    assert_counts!(col, 0, 1, 2);
    // then the two reviews
    col.answer_good();
    assert_counts!(col, 0, 1, 1);
    col.answer_good();
    assert_counts!(col, 0, 1, 0);
    // after the final 10 minute step, the queues should be empty
    col.answer_good();
    assert_counts!(col, 0, 0, 0);

    Ok(())
}

#[test]
fn elapsed_secs() -> Result<()> {
    let mut col = Collection::new();
    let mut conf = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    // Need to set col age for interday learning test, arbitrary
    col.storage
        .db
        .execute_batch("update col set crt=1686045847")?;
    // Fails when near cutoff since it assumes inter- and intraday learning
    if col.timing_today()?.near_cutoff() {
        return Ok(());
    }
    col.add_note(&mut note, DeckId(1))?;
    // 5942.7 minutes for just over four days
    conf.inner.learn_steps = vec![1.0, 10.5, 15.0, 20.0, 5942.7];
    col.storage.update_deck_conf(&conf)?;

    // Intraday learning, review same day
    let expected_elapsed_secs = 662;
    let post_answer = col.answer_good();
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    let shift_due_time = card.due - expected_elapsed_secs;
    assert_elapsed_secs_approx_equal(&mut col, shift_due_time, post_answer, expected_elapsed_secs)?;

    // Intraday learning, learn ahead
    let expected_elapsed_secs = 212;
    let post_answer = col.answer_good();
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    let shift_due_time = card.due - expected_elapsed_secs;
    assert_elapsed_secs_approx_equal(&mut col, shift_due_time, post_answer, expected_elapsed_secs)?;

    // Intraday learning, review two (and some) days later
    let expected_elapsed_secs = 184092;
    let post_answer = col.answer_good();
    let card = col.storage.get_card(post_answer.card_id)?.unwrap();
    let shift_due_time = card.due - expected_elapsed_secs;
    assert_elapsed_secs_approx_equal(&mut col, shift_due_time, post_answer, expected_elapsed_secs)?;

    // Interday learning four (and some) days, review three days late
    let expected_elapsed_secs = 7 * 86_400;
    let post_answer = col.answer_good();
    let now = TimestampSecs::now();
    let timing = col.timing_for_timestamp(now)?;
    let col_age = timing.days_elapsed as i32;
    let shift_due_time = col_age - 3; // Three days late
    assert_elapsed_secs_approx_equal(&mut col, shift_due_time, post_answer, expected_elapsed_secs)?;

    Ok(())
}

fn assert_elapsed_secs_approx_equal(
    col: &mut Collection,
    shift_due_time: i32,
    post_answer: test_helpers::PostAnswerState,
    expected_elapsed_secs: i32,
) -> Result<()> {
    // Change due time to fake card answer_time,
    // works since answer_time is calculated as due - last_ivl
    let update_due_string = format!("update cards set due={shift_due_time}");
    col.storage.db.execute_batch(&update_due_string)?;
    col.clear_study_queues();
    let current_card_state = current_state(col, post_answer.card_id);
    let state = match current_card_state {
        CardState::Normal(NormalState::Learning(state)) => state,
        _ => panic!("State is not Normal: {current_card_state:?}"),
    };
    let elapsed_secs = state.elapsed_secs as i32;
    // Give a 1 second leeway when the test runs on the off chance
    // that the test runs as a second rolls over.
    assert!(
        (elapsed_secs - expected_elapsed_secs).abs() <= 1,
        "elapsed_secs: {elapsed_secs} != expected_elapsed_secs: {expected_elapsed_secs}"
    );

    Ok(())
}

#[test]
fn cached_fsrs_flags_follow_config_changes_removal_and_undo() -> Result<()> {
    let mut col = Collection::new();
    crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    // No active queue: scheduling falls back to config.
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.set_config_bool(BoolKey::FsrsShortTermWithStepsEnabled, true, false)?;
    assert!(col.fsrs_enabled());
    assert!(col.fsrs_short_term_with_steps_enabled());
    col.get_queued_cards(1, false, true)?;
    assert!(col.state.card_queues.as_ref().unwrap().fsrs_enabled);
    assert!(
        col.state
            .card_queues
            .as_ref()
            .unwrap()
            .fsrs_short_term_with_steps
    );

    for key in [BoolKey::Fsrs, BoolKey::FsrsShortTermWithStepsEnabled] {
        col.set_config_bool(key, false, true)?;
        assert!(
            col.state.card_queues.is_some(),
            "config writes preserve the queue"
        );
        assert_eq!(col.fsrs_enabled(), col.get_config_bool(BoolKey::Fsrs));
        assert_eq!(
            col.fsrs_short_term_with_steps_enabled(),
            col.get_config_bool(BoolKey::FsrsShortTermWithStepsEnabled)
        );
        col.undo()?;
        assert!(col.fsrs_enabled());
        assert!(col.fsrs_short_term_with_steps_enabled());
        col.redo()?;
        assert!(!col.get_config_bool(key));
        assert_eq!(col.fsrs_enabled(), col.get_config_bool(BoolKey::Fsrs));
        assert_eq!(
            col.fsrs_short_term_with_steps_enabled(),
            col.get_config_bool(BoolKey::FsrsShortTermWithStepsEnabled)
        );
        col.undo()?;

        let key_str: &str = key.into();
        col.remove_config(key_str)?;
        assert_eq!(col.fsrs_enabled(), col.get_config_bool(BoolKey::Fsrs));
        assert_eq!(
            col.fsrs_short_term_with_steps_enabled(),
            col.get_config_bool(BoolKey::FsrsShortTermWithStepsEnabled)
        );
        col.undo()?;
        assert!(col.fsrs_enabled());
        assert!(col.fsrs_short_term_with_steps_enabled());
    }
    Ok(())
}
