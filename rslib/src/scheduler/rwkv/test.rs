// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use anki_proto::scheduler::RwkvHistoricalReviewFingerprintRequest;
use anki_proto::scheduler::RwkvReviewInputRowsForCardsRequest;
use anki_proto::scheduler::RwkvReviewInputRowsForDeckReviewQueueRequest;
use anki_proto::scheduler::RwkvReviewInputRowsForSearchRequest;

use super::*;
use crate::notes::NoteId;
use crate::revlog::RevlogEntry;
use crate::revlog::RevlogReviewKind;

#[test]
fn historical_fingerprint_matches_python_cache_encoding() {
    let row = RwkvHistoricalReviewRow {
        review_id: 1_700_000_000_123,
        card_id: 1_699_999_000_123,
        note_id: 42,
        deck_id: 100,
        ease: 3,
        duration_millis: 2_345,
        review_kind: RevlogReviewKind::Learning as i64,
        interval_days: 4,
        ease_factor: 2_500,
        is_learning_start: true,
    };
    let hash = rwkv_history_hash_after_review(
        rwkv_empty_history_hash(),
        &RwkvHistoricalFingerprintReview {
            row,
            stable_preset_id: 1_000,
            day_offset: 10,
            elapsed_days: 0,
            elapsed_seconds: 1_000,
        },
    );

    assert_eq!(
        rwkv_history_hash_hex(hash),
        "05a02f4c5e7696f6272742ca01a412e984a07227a561eaa873cbf69a4ebaa226"
    );
}

#[test]
fn historical_fingerprint_retains_latest_learning_sequence_and_ignores_reviews() -> Result<()> {
    let mut col = Collection::new();
    let mut card = Card::new(NoteId(10), 0, DeckId(1), 0);
    card.ctype = CardType::Review;
    col.add_card(&mut card)?;
    let first_review_id = card.id.0 + 10_000;
    let review_ids = [
        first_review_id,
        first_review_id + 1_000,
        first_review_id + 2_000,
        first_review_id + 3_000,
    ];
    for (index, (review_id, review_kind)) in review_ids
        .into_iter()
        .zip([
            RevlogReviewKind::Review,
            RevlogReviewKind::Learning,
            RevlogReviewKind::Learning,
            RevlogReviewKind::Review,
        ])
        .enumerate()
    {
        col.storage.add_revlog_entry(
            &RevlogEntry {
                id: RevlogId(review_id),
                cid: card.id,
                usn: Usn(0),
                button_chosen: (index % 4 + 1) as u8,
                interval: index as i32 + 1,
                ease_factor: 2_500,
                taken_millis: 1_000,
                review_kind,
                ..Default::default()
            },
            false,
        )?;
    }

    let fingerprint =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest::default())?;
    assert_eq!(fingerprint.last_review_id, review_ids[3]);
    assert_eq!(fingerprint.review_count, 3);
    assert_eq!(fingerprint.queried_review_count, 3);
    assert!(fingerprint.active_ignored_review_ids.is_empty());
    assert_eq!(fingerprint.history_hash.len(), 64);
    assert!(!fingerprint.history_is_valid);

    let matching_fingerprint =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest {
            expected_identity: Some(scheduler::RwkvHistoricalReviewIdentity {
                last_review_id: fingerprint.last_review_id,
                review_count: fingerprint.review_count,
                history_hash: fingerprint.history_hash.clone(),
            }),
            ..Default::default()
        })?;
    assert!(matching_fingerprint.history_is_valid);

    let fingerprint =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest {
            ignored_review_ids: vec![review_ids[2]],
            ..Default::default()
        })?;
    assert_eq!(fingerprint.last_review_id, review_ids[3]);
    assert_eq!(fingerprint.review_count, 2);
    assert_eq!(fingerprint.queried_review_count, 2);
    assert_eq!(fingerprint.active_ignored_review_ids, vec![review_ids[2]]);
    assert!(!fingerprint.history_is_valid);

    let ignored_identity = Some(scheduler::RwkvHistoricalReviewIdentity {
        last_review_id: fingerprint.last_review_id,
        review_count: fingerprint.review_count,
        history_hash: fingerprint.history_hash.clone(),
    });
    let matching_ignored_fingerprint =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest {
            ignored_review_ids: vec![review_ids[2]],
            expected_identity: ignored_identity.clone(),
            ..Default::default()
        })?;
    assert!(matching_ignored_fingerprint.history_is_valid);

    let stale_ignored_fingerprint =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest {
            ignored_review_ids: vec![review_ids[2], review_ids[3] + 10_000],
            expected_identity: ignored_identity,
            ..Default::default()
        })?;
    assert!(!stale_ignored_fingerprint.history_is_valid);

    Ok(())
}

#[test]
fn historical_fingerprint_validates_appended_history_prefix() -> Result<()> {
    let mut col = Collection::new();
    let mut card = Card::new(NoteId(10), 0, DeckId(1), 0);
    card.ctype = CardType::Review;
    col.add_card(&mut card)?;
    let first_review_id = card.id.0 + 10_000;
    let add_review = |col: &mut Collection, review_id: i64, review_kind| {
        col.storage.add_revlog_entry(
            &RevlogEntry {
                id: RevlogId(review_id),
                cid: card.id,
                usn: Usn(0),
                button_chosen: 3,
                interval: 1,
                ease_factor: 2_500,
                taken_millis: 1_000,
                review_kind,
                ..Default::default()
            },
            false,
        )
    };
    add_review(&mut col, first_review_id, RevlogReviewKind::Learning)?;
    add_review(&mut col, first_review_id + 2_000, RevlogReviewKind::Review)?;
    let prefix =
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest::default())?;
    let fingerprint_against_prefix = |col: &mut Collection| {
        col.rwkv_historical_review_fingerprint(RwkvHistoricalReviewFingerprintRequest {
            expected_identity: Some(scheduler::RwkvHistoricalReviewIdentity {
                last_review_id: prefix.last_review_id,
                review_count: prefix.review_count,
                history_hash: prefix.history_hash.clone(),
            }),
            ..Default::default()
        })
    };

    let unchanged = fingerprint_against_prefix(&mut col)?;
    assert!(unchanged.history_is_valid);
    assert!(!unchanged.history_prefix_is_valid);

    add_review(&mut col, first_review_id + 3_000, RevlogReviewKind::Review)?;
    let appended = fingerprint_against_prefix(&mut col)?;
    assert!(!appended.history_is_valid);
    assert!(appended.history_prefix_is_valid);

    add_review(&mut col, first_review_id + 1_000, RevlogReviewKind::Review)?;
    let inserted = fingerprint_against_prefix(&mut col)?;
    assert!(!inserted.history_is_valid);
    assert!(!inserted.history_prefix_is_valid);

    col.storage
        .remove_revlog_entry(RevlogId(first_review_id + 1_000))?;
    add_review(
        &mut col,
        first_review_id + 4_000,
        RevlogReviewKind::Learning,
    )?;
    let relearned = fingerprint_against_prefix(&mut col)?;
    assert!(!relearned.history_is_valid);
    assert!(!relearned.history_prefix_is_valid);

    Ok(())
}

#[test]
fn apply_review_reschedule_does_not_write_revlog() -> Result<()> {
    let mut col = Collection::new();
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 8);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    col.add_card(&mut card)?;

    let revlogs_before = col.storage.get_revlog_entries_for_card(card.id)?.len();
    let result = col.apply_rwkv_review_reschedule(vec![RwkvReviewRescheduleItem {
        card_id: card.id,
        interval_days: 12,
        elapsed_days: 4,
        s90: 9.5,
        target_retention: Some(0.75),
    }])?;

    let updated = col.storage.get_card(card.id)?.unwrap();
    assert_eq!(result.output, 1);
    assert_eq!(updated.interval, 12);
    let memory_state = updated.memory_state.unwrap();
    assert_eq!(memory_state.stability, 9.5);
    let fsrs = fsrs::FSRS::new(&fsrs::DEFAULT_PARAMETERS)?;
    let s90 = fsrs.interval_at_retrievability(memory_state.into(), 0.9);
    assert!((s90 - 9.5).abs() < 0.01, "{s90}");
    assert_eq!(updated.desired_retention, Some(0.75));
    assert_eq!(
        col.storage.get_revlog_entries_for_card(card.id)?.len(),
        revlogs_before
    );

    Ok(())
}

#[test]
fn apply_review_reschedule_rejects_endpoint_target_retentions() -> Result<()> {
    let mut col = Collection::new();
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 8);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    col.add_card(&mut card)?;

    for target_retention in [0.0, 1.0] {
        let result = col.apply_rwkv_review_reschedule(vec![RwkvReviewRescheduleItem {
            card_id: card.id,
            interval_days: 12,
            elapsed_days: 4,
            s90: 9.5,
            target_retention: Some(target_retention),
        }]);
        assert!(result.is_err());
    }

    let stored = col.storage.get_card(card.id)?.unwrap();
    assert_eq!(stored.interval, 4);
    assert_eq!(stored.desired_retention, None);

    Ok(())
}

#[test]
fn review_input_rows_return_cards_when_only_instant_is_enabled() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = false;
        config.rwkv_review_instant_order_enabled = true;
        config.rwkv_review_batch_size = 1024;
        config.rwkv_review_enforce_grade_order = false;
        config.desired_retention = 0.86;
    });
    let timing = col.timing_today()?;
    let last_review_time = timing.next_day_at.adding_secs(-39 * 86_400);
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 8);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    card.ease_factor = 2500;
    card.reps = 5;
    card.lapses = 1;
    card.last_review_time = Some(last_review_time);
    col.add_card(&mut card)?;

    let response = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;

    assert_eq!(response.loaded_cards, 1);
    assert_eq!(response.cards_with_supported_state, 1);
    assert_eq!(response.disabled_config_cards, 0);
    assert_eq!(response.deck_configs, 1);
    assert_eq!(response.rows.len(), 1);
    let row = &response.rows[0];
    assert_eq!(row.card_id, card.id.0);
    assert_eq!(row.note_id, card.note_id.0);
    assert_eq!(row.deck_id, 1);
    assert_eq!(row.preset_id, "1");
    assert_eq!(row.card_type, CardType::Review as i32);
    assert_eq!(row.card_queue, CardQueue::Review as i32);
    assert_eq!(row.card_due, card.due);
    assert_eq!(row.interval_days, 4);
    assert_eq!(row.ease_factor, 2500);
    assert_eq!(row.reps, 5);
    assert_eq!(row.lapses, 1);
    assert_eq!(row.day_offset, timing.days_elapsed);
    assert_eq!(row.current_state_kind, "normal");
    assert_eq!(row.current_normal_state_kind, "review");
    assert_eq!(row.current_elapsed_days, Some(39));
    let elapsed_seconds = row.current_elapsed_seconds.unwrap();
    assert!((38 * 86_400..=39 * 86_400).contains(&elapsed_seconds));
    assert_eq!(row.current_elapsed_since_secs, Some(last_review_time.0));
    assert_eq!(row.target_retention, 0.86);
    assert_eq!(row.batch_size, 1024);
    assert_eq!(row.enforce_grade_order, Some(false));

    Ok(())
}

#[test]
fn review_input_rows_use_revlog_last_review_time_when_card_data_missing() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
        config.rwkv_review_batch_size = 1024;
    });
    let timing = col.timing_today()?;
    let last_review_time = timing.next_day_at.adding_secs(-39 * 86_400);
    let ignored_filtered_time = timing.next_day_at.adding_secs(-3 * 86_400);
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 8);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    card.ease_factor = 2500;
    card.reps = 5;
    card.lapses = 1;
    col.add_card(&mut card)?;
    col.storage.add_revlog_entry(
        &RevlogEntry {
            id: RevlogId(last_review_time.0 * 1000),
            cid: card.id,
            usn: Usn(0),
            button_chosen: 3,
            interval: 4,
            last_interval: 3,
            ease_factor: 2500,
            review_kind: RevlogReviewKind::Review,
            ..Default::default()
        },
        false,
    )?;
    col.storage.add_revlog_entry(
        &RevlogEntry {
            id: RevlogId(ignored_filtered_time.0 * 1000),
            cid: card.id,
            usn: Usn(0),
            button_chosen: 3,
            review_kind: RevlogReviewKind::Filtered,
            ..Default::default()
        },
        false,
    )?;

    let response = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;

    assert_eq!(response.loaded_cards, 1);
    assert_eq!(response.cards_with_supported_state, 1);
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].current_elapsed_days, Some(39));
    assert!(response.rows[0].current_elapsed_seconds.is_some());
    assert_eq!(
        response.rows[0].current_elapsed_since_secs,
        Some(last_review_time.0)
    );

    Ok(())
}

#[test]
fn review_input_rows_leave_missing_review_time_unset() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
    });
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    col.add_card(&mut card)?;

    let response = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;

    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].current_elapsed_seconds, None);
    assert_eq!(response.rows[0].current_elapsed_since_secs, None);
    Ok(())
}

#[test]
fn review_input_rows_give_learning_cards_calendar_elapsed_days() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
    });
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32);
    card.ctype = CardType::Learn;
    card.queue = CardQueue::DayLearn;
    card.last_review_time = Some(timing.next_day_at.adding_secs(-2 * 86_400 - 5));
    col.add_card(&mut card)?;

    let response = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;

    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].current_normal_state_kind, "learning");
    assert_eq!(response.rows[0].current_elapsed_days, Some(2));
    assert!(response.rows[0].current_elapsed_seconds.is_some());
    Ok(())
}

#[test]
fn review_input_rows_expose_normalized_learning_steps() -> Result<()> {
    let mut col = Collection::new();
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.now.0 as i32);
    card.ctype = CardType::Learn;
    card.queue = CardQueue::Learn;
    card.remaining_steps = 2002;
    card.original_deck_id = DeckId(1);
    col.add_card(&mut card)?;
    let response = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: true,
        include_new_cards: false,
    })?;
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].remaining_steps, Some(2));
    assert!(response.rows[0].in_filtered_deck);
    Ok(())
}

#[test]
fn candidate_metadata_uses_revlog_last_review_time_when_card_data_missing() -> Result<()> {
    let mut col = Collection::new();
    let timing = col.timing_today()?;
    let last_review_time = timing.now.adding_secs(-120);
    let ignored_filtered_time = timing.now.adding_secs(-60);
    let metadata_timing = SchedTimingToday {
        now: timing.now,
        days_elapsed: timing.days_elapsed,
        next_day_at: timing.now.adding_secs(3_600),
    };
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 8);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    card.desired_retention = Some(0.9);
    col.add_card(&mut card)?;
    col.storage.add_revlog_entry(
        &RevlogEntry {
            id: RevlogId(last_review_time.0 * 1000),
            cid: card.id,
            usn: Usn(0),
            button_chosen: 3,
            interval: 4,
            last_interval: 3,
            ease_factor: 2500,
            review_kind: RevlogReviewKind::Review,
            ..Default::default()
        },
        false,
    )?;
    col.storage.add_revlog_entry(
        &RevlogEntry {
            id: RevlogId(ignored_filtered_time.0 * 1000),
            cid: card.id,
            usn: Usn(0),
            button_chosen: 3,
            review_kind: RevlogReviewKind::Filtered,
            ..Default::default()
        },
        false,
    )?;

    let metadata = rwkv_review_candidate_metadata(&mut col, &[card.id], metadata_timing)?;
    let metadata = metadata.get(&card.id).unwrap();
    assert!(metadata.reviewed_today);
    assert_eq!(metadata.elapsed_secs_since_last_review, Some(120));

    Ok(())
}

#[test]
fn review_input_rows_filter_disabled_decks_before_loading() -> Result<()> {
    let mut col = Collection::new();
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 4;
    card.last_review_time = Some(timing.next_day_at.adding_secs(-4 * 86_400));
    col.add_card(&mut card)?;

    let filtered = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;
    assert_eq!(filtered.loaded_cards, 0);
    assert!(filtered.rows.is_empty());

    let included = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: true,
        include_new_cards: false,
    })?;
    assert_eq!(included.loaded_cards, 1);
    assert_eq!(included.rows.len(), 1);

    Ok(())
}

#[test]
fn review_input_rows_for_cards_can_include_new_cards() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
        config.rwkv_review_first_review_elapsed_from_card_creation = false;
    });
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32);
    col.add_card(&mut card)?;

    let excluded = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
    })?;
    assert_eq!(excluded.loaded_cards, 0);
    assert!(excluded.rows.is_empty());

    let included = col.rwkv_review_input_rows_for_cards(RwkvReviewInputRowsForCardsRequest {
        card_ids: vec![card.id.0],
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: true,
    })?;
    assert_eq!(included.loaded_cards, 1);
    assert_eq!(included.cards_with_supported_state, 1);
    assert_eq!(included.rows.len(), 1);
    assert_eq!(included.rows[0].card_id, card.id.0);
    assert_eq!(included.rows[0].current_state_kind, "normal");
    assert_eq!(included.rows[0].current_normal_state_kind, "new");
    assert!(included.rows[0].current_elapsed_days.is_some());
    assert!(included.rows[0].current_elapsed_seconds.is_some());
    assert_eq!(
        included.rows[0].current_elapsed_since_secs,
        Some(card.id.as_secs().0)
    );
    Ok(())
}

#[test]
fn new_review_input_uses_card_creation_time() -> Result<()> {
    let col = Collection::new();
    let card = Card {
        id: CardId(1_700_000_000_000),
        ctype: CardType::New,
        queue: CardQueue::New,
        ..Default::default()
    };
    let timing = SchedTimingToday {
        now: TimestampSecs(1_700_086_401),
        days_elapsed: 1,
        next_day_at: TimestampSecs(1_700_100_000),
    };

    let state = col
        .rwkv_review_input_state(&card, timing, false, true)?
        .unwrap();

    assert_eq!(state.elapsed_since, Some(TimestampSecs(1_700_000_000)));
    assert_eq!(state.elapsed_seconds, Some(86_401));
    assert_eq!(state.elapsed_days, Some(1));
    Ok(())
}

#[test]
fn review_input_rows_for_search_uses_search_table() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
        config.rwkv_review_batch_size = 1024;
    });
    let timing = col.timing_today()?;
    let mut review_card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32);
    review_card.ctype = CardType::Review;
    review_card.queue = CardQueue::Review;
    review_card.interval = 4;
    review_card.memory_state = Some(FsrsMemoryState {
        stability: 11.0,
        stability_internal: 10.0,
        stability_fast: Some(6.0),
        difficulty: 5.0,
    });
    review_card.last_review_time = Some(timing.next_day_at.adding_secs(-4 * 86_400));
    col.add_card(&mut review_card)?;
    let mut new_card = Card::new(NoteId(20), 0, DeckId(1), timing.days_elapsed as i32);
    col.add_card(&mut new_card)?;

    let response = col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
        search: format!("cid:{},{}", review_card.id.0, new_card.id.0),
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
        include_comparison_data: false,
    })?;

    assert_eq!(response.searched_cards, 2);
    assert_eq!(response.loaded_cards, 1);
    assert_eq!(response.cards_with_supported_state, 1);
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].card_id, review_card.id.0);
    assert!(response.rows[0].fsrs_memory_state.is_none());

    let comparison =
        col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
            search: format!("cid:{}", review_card.id.0),
            include_suspended_review: false,
            include_disabled_decks: false,
            include_new_cards: false,
            include_comparison_data: true,
        })?;
    let memory = comparison.rows[0].fsrs_memory_state.as_ref().unwrap();
    assert_eq!(memory.stability_internal, Some(10.0));
    assert_eq!(memory.stability_fast, Some(6.0));
    assert_eq!(memory.difficulty, 5.0);
    assert!(comparison.rows[0].fsrs_historical_retention.is_some());

    let response = col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
        search: format!("cid:{},{} is:new", review_card.id.0, new_card.id.0),
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
        include_comparison_data: false,
    })?;

    assert_eq!(response.searched_cards, 1);
    assert_eq!(response.loaded_cards, 1);
    assert_eq!(response.cards_with_supported_state, 1);
    assert_eq!(response.rows.len(), 1);
    let row = &response.rows[0];
    assert_eq!(row.card_id, new_card.id.0);
    assert_eq!(row.current_state_kind, "normal");
    assert_eq!(row.current_normal_state_kind, "new");
    let elapsed_seconds = row.current_elapsed_seconds.unwrap();
    assert_eq!(row.current_elapsed_days, Some(elapsed_seconds / 86_400));
    assert_eq!(
        row.current_elapsed_since_secs,
        Some(new_card.id.as_secs().0)
    );

    let response = col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
        search: format!("cid:{} prop:r<0", review_card.id.0),
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
        include_comparison_data: false,
    })?;

    assert_eq!(response.searched_cards, 0);
    assert!(response.rows.is_empty());

    let response = col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
        search: format!("cid:{} prop:rwkv:r<0", review_card.id.0),
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
        include_comparison_data: false,
    })?;

    assert_eq!(response.searched_cards, 1);
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].card_id, review_card.id.0);

    let response = col.rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
        search: format!("cid:{} prop:rwkv-curve:r<0", review_card.id.0),
        include_suspended_review: false,
        include_disabled_decks: false,
        include_new_cards: false,
        include_comparison_data: false,
    })?;

    assert_eq!(response.searched_cards, 1);
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].card_id, review_card.id.0);

    Ok(())
}

#[test]
fn review_input_rows_for_search_score_cards_not_yet_due_for_is_due() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_instant_order_enabled = true;
    });
    let timing = col.timing_today()?;
    let mut card = Card::new(NoteId(10), 0, DeckId(1), timing.days_elapsed as i32 + 10);
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 30;
    card.last_review_time = Some(timing.now.adding_secs(-20 * 86_400));
    col.add_card(&mut card)?;
    let searched = |col: &mut Collection, search: String| -> Result<u32> {
        Ok(col
            .rwkv_review_input_rows_for_search(RwkvReviewInputRowsForSearchRequest {
                search,
                include_suspended_review: false,
                include_disabled_decks: false,
                include_new_cards: false,
                include_comparison_data: false,
            })?
            .searched_cards)
    };

    // `is:due` may follow RWKV-Instant, so the card needs a score.
    assert_eq!(searched(&mut col, format!("cid:{} is:due", card.id.0))?, 1);
    assert_eq!(searched(&mut col, format!("cid:{} -is:due", card.id.0))?, 1);
    assert_eq!(
        searched(&mut col, format!("cid:{} is:fsrs:due", card.id.0))?,
        0
    );
    Ok(())
}

#[test]
fn review_input_rows_for_deck_review_queue_uses_child_decks() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
        config.rwkv_review_batch_size = 1024;
    });
    let parent = col.get_or_create_normal_deck("Parent")?;
    let child = col.get_or_create_normal_deck("Parent::Child")?;
    let timing = col.timing_today()?;
    let last_review_time = timing.next_day_at.adding_secs(-4 * 86_400);
    let mut review_card = Card::new(NoteId(10), 0, child.id, timing.days_elapsed as i32 + 8);
    review_card.ctype = CardType::Review;
    review_card.queue = CardQueue::Review;
    review_card.interval = 4;
    review_card.last_review_time = Some(last_review_time);
    col.add_card(&mut review_card)?;
    let mut new_card = Card::new(NoteId(20), 0, child.id, timing.days_elapsed as i32);
    col.add_card(&mut new_card)?;

    let response = col.rwkv_review_input_rows_for_deck_review_queue(
        RwkvReviewInputRowsForDeckReviewQueueRequest {
            deck_id: parent.id.0,
            include_disabled_decks: false,
            include_new_cards: false,
        },
    )?;

    assert_eq!(response.searched_cards, 1);
    assert_eq!(response.loaded_cards, 1);
    assert_eq!(response.cards_with_supported_state, 1);
    assert_eq!(response.rows.len(), 1);
    assert_eq!(response.rows[0].card_id, review_card.id.0);
    assert_eq!(response.rows[0].deck_id, child.id.0);

    Ok(())
}

#[test]
fn review_input_rows_for_deck_review_queue_can_include_new_cards() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.rwkv_review_enabled = true;
        config.rwkv_review_first_review_elapsed_from_card_creation = false;
    });
    let deck = col.get_or_create_normal_deck("Default")?;
    let timing = col.timing_today()?;
    let last_review_time = timing.next_day_at.adding_secs(-4 * 86_400);
    let mut review_card = Card::new(NoteId(10), 0, deck.id, timing.days_elapsed as i32 + 8);
    review_card.ctype = CardType::Review;
    review_card.queue = CardQueue::Review;
    review_card.interval = 4;
    review_card.last_review_time = Some(last_review_time);
    col.add_card(&mut review_card)?;
    let mut new_card = Card::new(NoteId(20), 0, deck.id, timing.days_elapsed as i32);
    col.add_card(&mut new_card)?;

    let response = col.rwkv_review_input_rows_for_deck_review_queue(
        RwkvReviewInputRowsForDeckReviewQueueRequest {
            deck_id: deck.id.0,
            include_disabled_decks: false,
            include_new_cards: true,
        },
    )?;

    assert_eq!(response.searched_cards, 2);
    assert_eq!(response.loaded_cards, 2);
    assert_eq!(response.cards_with_supported_state, 2);
    assert_eq!(response.rows.len(), 2);
    let new_row = response
        .rows
        .iter()
        .find(|row| row.card_id == new_card.id.0)
        .unwrap();
    assert_eq!(new_row.current_state_kind, "normal");
    assert_eq!(new_row.current_normal_state_kind, "new");
    let elapsed_seconds = new_row.current_elapsed_seconds.unwrap();
    assert_eq!(new_row.current_elapsed_days, Some(elapsed_seconds / 86_400));
    assert_eq!(
        new_row.current_elapsed_since_secs,
        Some(new_card.id.as_secs().0)
    );

    Ok(())
}
