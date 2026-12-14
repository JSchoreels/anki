// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use anki_proto::deck_config::deck_configs_for_update::current_deck::Limits;
use anki_proto::deck_config::UpdateDeckConfigsMode;
use fsrs::MemoryState;
use fsrs::DEFAULT_PARAMETERS;

use super::*;
use crate::deckconfig::FsrsVersion;
use crate::deckconfig::UpdateDeckConfigsRequest;
use crate::revlog::RevlogId;
use crate::revlog::RevlogReviewKind;
use crate::scheduler::fsrs::params::tests::convert;
use crate::scheduler::fsrs::params::tests::revlog;
use crate::scheduler::fsrs::preset::AddonFsrsPreset;
use crate::scheduler::fsrs::preset::AddonFsrsVersion;
use crate::scheduler::fsrs::preset::FsrsPresetOverlay;
use crate::scheduler::fsrs::preset::FsrsPresetRule;
use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;
use crate::search::SortMode;

/// Floating point precision can vary between platforms, and each FSRS
/// update tends to result in small changes to these numbers, so we
/// round them.
fn assert_int_eq(actual: Option<FsrsMemoryState>, expected: Option<FsrsMemoryState>) {
    let actual = actual.unwrap();
    let expected = expected.unwrap();
    assert_eq!(actual.stability.round(), expected.stability.round());
    assert_eq!(actual.difficulty.round(), expected.difficulty.round());
}

fn make_review_card(col: &mut Collection, note_id: NoteId, stability: f32) -> Result<CardId> {
    let mut card = col
        .storage
        .all_cards_of_note(note_id)?
        .into_iter()
        .next()
        .or_not_found(note_id)?;
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    card.due = col.timing_today()?.days_elapsed as i32;
    card.memory_state = Some(FsrsMemoryState {
        stability,
        stability_internal: stability,
        stability_fast: None,
        difficulty: 5.0,
    });
    card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
    col.storage.update_card(&card)?;
    Ok(card.id)
}

fn set_selected_fsrs_params_for_deck(
    col: &mut Collection,
    deck_id: DeckId,
    version: FsrsVersion,
    params: Vec<f32>,
) -> Result<DeckConfigId> {
    let output = col.get_deck_configs_for_update(deck_id)?;
    let mut input = UpdateDeckConfigsRequest {
        target_deck_id: deck_id,
        configs: output
            .all_config
            .into_iter()
            .map(|c| c.config.unwrap().into())
            .collect(),
        removed_config_ids: vec![],
        mode: UpdateDeckConfigsMode::Normal,
        card_state_customizer: String::new(),
        limits: Limits::default(),
        new_cards_ignore_review_limit: false,
        apply_all_parent_limits: false,
        fsrs: true,
        load_balancer_enabled: false,
        fsrs_short_term_with_steps_enabled: false,
        fsrs_learning_queues_disabled: false,
        fsrs_reschedule: false,
        fsrs_health_check: true,
        review_fuzz_config: Default::default(),
    };
    match version {
        FsrsVersion::Six => {
            input.configs[0].inner.fsrs_version = FsrsVersion::Six as i32;
            input.configs[0].inner.fsrs_params_6 = params;
        }
        FsrsVersion::Seven => {
            input.configs[0].inner.fsrs_version = FsrsVersion::Seven as i32;
            input.configs[0].inner.fsrs_params_7 = params;
        }
        _ => unreachable!("unsupported FSRS version in test helper"),
    }
    col.update_deck_configs(input)?;
    let deck = col.get_deck(deck_id)?.or_not_found(deck_id)?;
    Ok(DeckConfigId(deck.normal()?.config_id))
}

fn assign_new_fsrs_config_to_deck(
    col: &mut Collection,
    deck_id: DeckId,
    version: FsrsVersion,
    params: Vec<f32>,
) -> Result<DeckConfigId> {
    let output = col.get_deck_configs_for_update(deck_id)?;
    let mut input = UpdateDeckConfigsRequest {
        target_deck_id: deck_id,
        configs: output
            .all_config
            .into_iter()
            .map(|c| c.config.unwrap().into())
            .collect(),
        removed_config_ids: vec![],
        mode: UpdateDeckConfigsMode::Normal,
        card_state_customizer: String::new(),
        limits: Limits::default(),
        new_cards_ignore_review_limit: false,
        apply_all_parent_limits: false,
        fsrs: true,
        load_balancer_enabled: false,
        fsrs_short_term_with_steps_enabled: false,
        fsrs_learning_queues_disabled: false,
        fsrs_reschedule: false,
        fsrs_health_check: true,
        review_fuzz_config: Default::default(),
    };
    let mut new_config = input.configs[0].clone();
    new_config.id = DeckConfigId(0);
    match version {
        FsrsVersion::Six => {
            new_config.inner.fsrs_version = FsrsVersion::Six as i32;
            new_config.inner.fsrs_params_6 = params;
        }
        FsrsVersion::Seven => {
            new_config.inner.fsrs_version = FsrsVersion::Seven as i32;
            new_config.inner.fsrs_params_7 = params;
        }
        _ => unreachable!("unsupported FSRS version in test helper"),
    }
    input.configs.push(new_config);
    col.update_deck_configs(input)?;
    let deck = col.get_deck(deck_id)?.or_not_found(deck_id)?;
    Ok(DeckConfigId(deck.normal()?.config_id))
}

#[test]
fn bypassed_learning_is_handled() -> Result<()> {
    // cards without any learning steps due to truncated history still have memory
    // state calculated
    let fsrs = FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS).unwrap();
    let item = fsrs_item_for_memory_state(
        &fsrs,
        &[],
        vec![
            RevlogEntry {
                ease_factor: 2500,
                interval: 100,
                ..revlog(RevlogReviewKind::Review, 99)
            },
            revlog(RevlogReviewKind::Review, 0),
        ],
        TimestampSecs::now(),
        0.9,
        0.into(),
    )?
    .unwrap();
    assert_int_eq(
        item.starting_state.map(Into::into),
        Some(FsrsMemoryState {
            stability: 100.0,
            stability_internal: 100.0,
            stability_fast: None,
            difficulty: 5.003576,
        }),
    );
    let mut card = Card {
        reps: 1,
        ..Default::default()
    };
    card.set_memory_state(&fsrs, &[], Some(item), 0.9)?;
    assert_int_eq(
        card.memory_state,
        Some(FsrsMemoryState {
            stability: 248.9251,
            stability_internal: 248.9251,
            stability_fast: None,
            difficulty: 4.9938006,
        }),
    );
    // cards with a single review-type entry also get memory states from revlog
    // rather than card states
    let item = fsrs_item_for_memory_state(
        &fsrs,
        &[],
        vec![RevlogEntry {
            ease_factor: 2500,
            interval: 100,
            ..revlog(RevlogReviewKind::Review, 100)
        }],
        TimestampSecs::now(),
        0.9,
        0.into(),
    )?
    .unwrap();
    assert!(item.item.reviews.is_empty());
    card.set_memory_state(&fsrs, &[], Some(item), 0.9)?;
    assert_int_eq(
        card.memory_state,
        Some(FsrsMemoryState {
            stability: 100.0,
            stability_internal: 100.0,
            stability_fast: None,
            difficulty: 5.003576,
        }),
    );
    Ok(())
}

#[test]
fn zero_history_is_handled() -> Result<()> {
    // when the history is empty, no items are produced
    assert_eq!(convert(&[], false), None);
    // but memory state should still be inferred, by using the card's current state
    let mut card = Card {
        ctype: CardType::Review,
        interval: 100,
        ease_factor: 1300,
        reps: 1,
        ..Default::default()
    };
    card.set_memory_state(
        &FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS).unwrap(),
        &[],
        None,
        0.9,
    )?;
    assert_int_eq(
        card.memory_state,
        Some(
            MemoryState {
                stability: 99.999954,
                difficulty: 10.0,
                stability_fast: 99.999954,
            }
            .into(),
        ),
    );
    Ok(())
}

fn reconstructed_same_day_delta(params: &[f32]) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let next_day_at = TimestampSecs(86_400 * 1000);
    let base = (next_day_at.0 - 86_400 + 3_600) * 1000;
    let item = fsrs_item_for_memory_state(
        &fsrs,
        params,
        vec![
            RevlogEntry {
                id: RevlogId(base),
                ..revlog(RevlogReviewKind::Learning, 1)
            },
            RevlogEntry {
                id: RevlogId(base + 3_600_000),
                ..revlog(RevlogReviewKind::Review, 1)
            },
        ],
        next_day_at,
        0.9,
        0.into(),
    )?
    .unwrap();
    Ok(item.item.reviews[1].delta_t)
}

fn relearning_card_1779209293223_revlogs() -> Vec<RevlogEntry> {
    let ratings = [1, 1, 3, 3, 3, 3, 3, 3, 1, 3, 3, 3, 3, 3, 3, 3];
    let elapsed_millis = [
        454_026, 1_544, 4_430, 2_798, 1_981, 3_691, 10_876, 80_546, 1_799, 36_528, 2_281, 7_919,
        265_132, 2_144, 13_635,
    ];
    let mut id = 1_779_281_655_000;
    let mut revlogs = Vec::with_capacity(ratings.len());
    for (index, rating) in ratings.into_iter().enumerate() {
        if index > 0 {
            id += elapsed_millis[index - 1];
        }
        revlogs.push(RevlogEntry {
            id: RevlogId(id),
            button_chosen: rating,
            review_kind: RevlogReviewKind::Learning,
            ..Default::default()
        });
    }
    revlogs
}

#[test]
fn fsrs7_memory_state_reconstruction_preserves_reported_relearning_elapsed_time() -> Result<()> {
    let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
    let revlogs = relearning_card_1779209293223_revlogs();
    let next_day_at = TimestampSecs(1_779_292_800);
    let reconstructed = fsrs_item_for_memory_state(
        &fsrs,
        &DEFAULT_PARAMETERS,
        revlogs.clone(),
        next_day_at,
        0.9,
        0.into(),
    )?
    .unwrap();
    let legacy = reviews_for_fsrs(revlogs, next_day_at, false, 0.into(), false)
        .unwrap()
        .fsrs_items
        .pop()
        .unwrap()
        .1;

    let reconstructed_elapsed_secs = reconstructed
        .item
        .reviews
        .iter()
        .map(|review| review.delta_t)
        .sum::<f32>()
        * 86_400.0;
    let legacy_elapsed_secs = legacy
        .reviews
        .iter()
        .map(|review| review.delta_t)
        .sum::<f32>()
        * 86_400.0;

    assert!((reconstructed_elapsed_secs - 889.33).abs() < 0.01);
    assert_eq!(legacy_elapsed_secs, 0.0);

    let reconstructed_state = fsrs.memory_state(reconstructed.item, None)?;
    let legacy_state = fsrs.memory_state(legacy, None)?;
    assert!(reconstructed_state.stability > legacy_state.stability);
    Ok(())
}

#[test]
fn fsrs7_memory_state_reconstruction_uses_card_1779209293223_real_timestamps() -> Result<()> {
    let params = vec![
        0.164_769_28,
        1.781_043_3,
        3.960_628_7,
        17.227_514,
        5.775_701_5,
        0.350_562_72,
        3.297_959,
        2.193_530_6,
        0.315_878_87,
        1.232_677_5,
        0.383919,
        0.006_497_408_7,
        0.687_791_05,
        0.0,
        0.541_600_17,
        1.3993783,
        0.961_712_66,
        0.372_928_4,
        3.647_044_7,
        0.443_311_54,
        0.001,
        0.37068215,
        2.665_900_5,
        0.563_425_4,
        1.305_368_8,
        2.5,
        0.910_621_2,
        0.134_659_71,
        0.534_766_55,
        0.632_104_46,
        0.978_705_9,
        0.194_363_62,
        0.696_230_1,
        0.121_837_68,
    ];
    let fsrs = FSRS::new(&params)?;
    let revlogs: Vec<_> = [
        (1_779_280_455_399, 1, -794, 631),
        (1_779_280_909_425, 1, -76, 969),
        (1_779_280_910_969, 3, -76, 964),
        (1_779_280_915_399, 3, -76, 958),
        (1_779_280_918_197, 3, -76, 953),
        (1_779_280_920_178, 3, -76, 948),
        (1_779_280_923_869, 3, -76, 942),
        (1_779_280_934_745, 3, -76, 937),
        (1_779_281_015_291, 1, -9, 1050),
        (1_779_281_017_090, 3, -9, 1044),
        (1_779_281_053_618, 3, -49, 1038),
        (1_779_281_055_899, 3, -49, 1032),
        (1_779_281_063_818, 3, -49, 1025),
        (1_779_281_328_950, 3, -248, 1019),
        (1_779_281_331_094, 3, -248, 1013),
        (1_779_281_344_729, 3, -248, 1008),
        (1_779_281_802_797, 3, -572, 1002),
        (1_779_281_809_803, 4, 1, 960),
    ]
    .into_iter()
    .map(|(id, button_chosen, interval, ease_factor)| RevlogEntry {
        id: RevlogId(id),
        button_chosen,
        interval,
        ease_factor,
        review_kind: RevlogReviewKind::Learning,
        ..Default::default()
    })
    .collect();
    let item = fsrs_item_for_memory_state(
        &fsrs,
        &params,
        revlogs.clone(),
        TimestampSecs(1_779_292_800),
        0.9,
        0.into(),
    )?
    .unwrap();
    let elapsed_secs = item
        .item
        .reviews
        .iter()
        .map(|review| review.delta_t)
        .sum::<f32>()
        * 86_400.0;
    let internal = fsrs.memory_state(item.item, item.starting_state)?;
    let s90 = fsrs.interval_at_retrievability(internal, 0.9);

    assert!((elapsed_secs - 1354.404).abs() < 0.01);
    assert!((internal.stability - 0.0033932074).abs() < 1e-6);
    assert!((s90 - 0.03385916).abs() < 1e-6);
    assert!((internal.difficulty - 8.922556).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs7_memory_state_reconstruction_uses_fractional_same_day_delta() -> Result<()> {
    let delta = reconstructed_same_day_delta(&DEFAULT_PARAMETERS)?;
    assert!((delta - (1.0 / 24.0)).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs6_memory_state_reconstruction_keeps_integer_same_day_delta() -> Result<()> {
    let delta = reconstructed_same_day_delta(&DEFAULT_PARAMETERS[0..21])?;
    assert_eq!(delta, 0.0);
    Ok(())
}

#[test]
fn minimum_stability_uses_fsrs_floor() {
    assert_eq!(S_MIN, 0.0001);
}

#[test]
fn fsrs7_sm2_conversion_preserves_the_interval_at_historical_retention() -> Result<()> {
    let alternate_params = vec![
        0.1558, 3.0107, 6.2423, 22.3570, 5.6837, 0.5279, 2.2999, 1.9751, 0.2886, 1.2884, 0.8518,
        0.0149, 0.7189, 0.6297, 0.3777, 2.8929, 0.9740, 0.5923, 3.6757, 0.8299, 0.0010, 0.6994,
        2.6457, 0.5673, 1.3138, 2.5067, 0.9955, 0.0499, 0.4071, 0.5686, 0.8969, 0.2210, 0.8008,
        0.0147,
    ];
    for params in [DEFAULT_PARAMETERS.to_vec(), alternate_params] {
        let fsrs = FSRS::new(&params)?;
        for expected_interval in [1.0, 30.0, 100.0] {
            let state =
                memory_state_from_sm2_with_params(&fsrs, &params, 2.5, expected_interval, 0.9)?;
            assert!(state.stability.is_finite());
            assert!(state.difficulty.is_finite());
            let interval = fsrs.interval_at_retrievability(state, 0.9);
            assert!((interval - expected_interval).abs() < 0.01, "{interval}");
        }
    }
    Ok(())
}

#[test]
fn truncated_fsrs7_history_preserves_interval_after_restoring_difficulty() -> Result<()> {
    let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
    let item = fsrs_item_for_memory_state(
        &fsrs,
        &DEFAULT_PARAMETERS,
        vec![
            RevlogEntry {
                ease_factor: 1050,
                interval: 30,
                ..revlog(RevlogReviewKind::Review, 40)
            },
            revlog(RevlogReviewKind::Review, 0),
        ],
        TimestampSecs::now(),
        0.85,
        0.into(),
    )?
    .unwrap();
    let state = item.starting_state.unwrap();

    assert!((state.difficulty - 9.55).abs() < 0.001);
    let interval = fsrs.interval_at_retrievability(state, 0.85);
    assert!((interval - 30.0).abs() < 0.01, "{interval}");
    Ok(())
}

#[test]
fn fsrs_next_interval_api_treats_stability_as_s90() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col).add(&mut col);
    let card_id = col.get_first_card().id;

    let interval = col.fsrs_next_interval_for_card(card_id, 100.0, 0.9)?;

    assert!((interval - 100.0).abs() < 0.01, "{interval}");
    Ok(())
}

#[test]
fn an_invalid_s90_without_usable_history_clears_only_the_memory_estimate() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    let note = NoteAdder::basic(&mut col).add(&mut col);
    let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
    col.storage.db.execute(
        "update cards set data=?, mod=1700000001, usn=37, type=2, queue=-1, due=123, ivl=30, reps=8, lapses=2 where id=?",
        (r#"{"s":-1,"s_int":17,"d":5,"dr":0.85,"decay":0.25,"lrt":1700000000,"cd":"{\"addon\":1}","extra":{"value":42}}"#, cid),
    )?;
    let entry = crate::revlog::RevlogEntry {
        id: RevlogId(1_700_000_000_000),
        cid,
        review_kind: crate::revlog::RevlogReviewKind::Manual,
        ..Default::default()
    };
    col.storage.add_revlog_entry(&entry, false)?;
    let mut expected = col.storage.get_card(cid)?.unwrap();
    expected.memory_state = None;

    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
    assert_eq!(col.storage.get_card(cid)?.unwrap(), expected);
    let extra: i64 = col.storage.db.query_row(
        "select json_extract(data, '$.extra.value') from cards where id=?",
        [cid],
        |row| row.get(0),
    )?;
    assert_eq!(extra, 42);
    assert_eq!(col.storage.get_revlog_entries_for_card(cid)?, vec![entry]);
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
    Ok(())
}

#[test]
fn foreign_fsrs_state_without_revlog_is_rebuilt_from_s90() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    NoteAdder::basic(&mut col).add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 30;
    card.due = 123;
    card.mtime = TimestampSecs(1_700_000_000);
    card.usn = Usn(12);
    card.reps = 17;
    card.lapses = 3;
    card.custom_data = r#"{"addon":1}"#.into();
    col.storage.update_card(&card)?;
    col.storage.db.execute(
        r#"update cards set data = '{"s":20.0,"d":6.0,"dr":0.85,"cd":"{\"addon\":1}"}' where id = ?"#,
        [card.id],
    )?;
    // Initialize scheduler configuration before measuring repair-only changes.
    col.timing_today()?;
    col.storage.set_schema_modified_time(TimestampMillis(1))?;
    col.storage.set_modified_time(TimestampMillis(2))?;
    col.storage.set_last_sync(TimestampMillis(2))?;

    assert_eq!(
        col.storage.card_ids_with_foreign_fsrs_state(None)?,
        vec![card.id]
    );
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

    let repaired = col.storage.get_card(card.id)?.unwrap();
    let state = repaired.memory_state.unwrap();
    let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
    assert_eq!(state.stability, 20.0);
    assert_eq!(state.difficulty, 6.0);
    assert_eq!(repaired.interval, 30);
    assert_eq!(repaired.due, 123);
    assert_eq!(repaired.mtime, TimestampSecs(1_700_000_000));
    assert_eq!(repaired.usn, Usn(12));
    assert_eq!(repaired.reps, 17);
    assert_eq!(repaired.lapses, 3);
    assert_eq!(repaired.custom_data, r#"{"addon":1}"#);
    assert_eq!(repaired.desired_retention, Some(0.85));
    assert_eq!(
        col.storage.get_collection_timestamps()?.collection_change,
        TimestampMillis(2)
    );
    assert_eq!(
        col.sync_status_offline()?,
        anki_proto::sync::sync_status_response::Required::NoChanges
    );
    let s90 = fsrs.interval_at_retrievability(state.into(), 0.9);
    assert!((s90 - 20.0).abs() < 0.01, "{s90}");
    assert!(col
        .storage
        .card_ids_with_foreign_fsrs_state(None)?
        .is_empty());
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
    Ok(())
}

#[test]
fn foreign_fsrs_state_is_repaired_when_internal_stability_was_filled_on_save() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    NoteAdder::basic(&mut col).add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    // Reading and saving a stripped incoming card fills s_int from s.
    card.memory_state = Some(FsrsMemoryState {
        stability: 20.0,
        stability_internal: 20.0,
        stability_fast: None,
        difficulty: 6.0,
    });
    col.storage.update_card(&card)?;

    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

    let repaired = col.storage.get_card(card.id)?.unwrap();
    let state = repaired.memory_state.unwrap();
    assert!(state.stability_fast.is_some());
    let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
    assert!((fsrs.interval_at_retrievability(state.into(), 0.9) - 20.0).abs() < 0.01);
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
    Ok(())
}

#[test]
fn foreign_fsrs_repair_candidates_use_the_home_preset_in_filtered_decks() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    let legacy = crate::tests::DeckAdder::new("FSRS-6")
        .with_config(|config| config.inner.fsrs_version = FsrsVersion::Six as i32)
        .add(&mut col);
    let filtered = crate::tests::DeckAdder::new("Filtered")
        .filtered(true)
        .add(&mut col);
    let mut all = Vec::new();
    for home in [DeckId(1), legacy.id] {
        let note = NoteAdder::basic(&mut col).deck(home).add(&mut col);
        let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
        col.storage.db.execute(
            r#"update cards set odid=did, did=?, data='{"s":20,"d":6}' where id=?"#,
            (filtered.id, cid),
        )?;
        all.push(cid);
    }
    assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![all[0]]);
    assert_eq!(
        col.storage
            .card_ids_with_foreign_fsrs_state(None)?
            .into_iter()
            .sorted()
            .collect_vec(),
        all.into_iter().sorted().collect_vec()
    );
    Ok(())
}

#[test]
fn a_damaged_overlay_only_affects_repair_when_a_card_needs_replay() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    NoteAdder::basic(&mut col).add(&mut col);
    let cid = col.get_first_card().id;
    // Simulate a stored/synced rule referencing a deleted preset.
    col.storage.set_config_entry(&crate::config::ConfigEntry {
        key: FSRS_PRESET_OVERLAY_CONFIG_KEY.into(),
        value: br#"{"rules":[{"search":"","preset_id":"addon:deleted"}]}"#.to_vec(),
        usn: Usn(0),
        mtime: TimestampSecs(0),
    })?;
    col.invalidate_fsrs_preset_overlay_for_config_key(FSRS_PRESET_OVERLAY_CONFIG_KEY);
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);

    col.storage.db.execute(
        r#"update cards set data='{"s":20,"d":6}' where id=?"#,
        [cid],
    )?;
    assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![cid]);
    let pending = col.storage.get_card(cid)?.unwrap();
    let error = col.repair_foreign_fsrs_memory_states().unwrap_err();
    assert!(matches!(error, AnkiError::InvalidInput { .. }));
    assert_eq!(col.storage.get_card(cid)?.unwrap(), pending);
    Ok(())
}

#[test]
fn a_missing_home_deck_does_not_block_native_fsrs7_repair() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    let mut cards = Vec::new();
    for original_deck in [DeckId(0), DeckId(999)] {
        let note = NoteAdder::basic(&mut col).add(&mut col);
        let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
        col.storage.db.execute(
            r#"update cards set odid=?, data='{"s":20,"d":6}' where id=?"#,
            (original_deck, cid),
        )?;
        cards.push(cid);
    }
    let orphan = col.storage.get_card(cards[1])?.unwrap();
    assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![cards[0]]);
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
    assert!(col
        .storage
        .get_card(cards[0])?
        .unwrap()
        .memory_state
        .unwrap()
        .stability_fast
        .is_some());
    assert_eq!(col.storage.get_card(cards[1])?.unwrap(), orphan);
    Ok(())
}

#[test]
fn foreign_fsrs_state_repair_leaves_older_models_untouched() -> Result<()> {
    for version in [FsrsVersion::Six, FsrsVersion::Five, FsrsVersion::Four] {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.update_default_deck_config(|config| config.fsrs_version = version as i32);
        NoteAdder::basic(&mut col).add(&mut col);
        let card = col.get_first_card();
        col.storage.db.execute(
            r#"update cards set data = '{"s":20.0,"d":6.0}' where id = ?"#,
            [card.id],
        )?;
        let original = col.storage.get_card(card.id)?.unwrap();

        assert!(col.foreign_fsrs_repair_candidates()?.is_empty());
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0, "{version:?}");

        assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
    }
    Ok(())
}

#[test]
fn foreign_fsrs_state_repair_uses_the_overlay_model() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| config.fsrs_version = FsrsVersion::Six as i32);
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:seven".into(),
                name: "FSRS7".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: vec![],
                desired_retention: 0.9,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "".into(),
                preset_id: "addon:test:seven".into(),
            }],
            ..Default::default()
        },
    )?;
    NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    col.storage.db.execute(
        r#"update cards set data = '{"s":20.0,"s_int":20.0,"d":6.0}' where id = ?"#,
        [card.id],
    )?;

    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

    assert!(col
        .storage
        .get_card(card.id)?
        .unwrap()
        .memory_state
        .unwrap()
        .stability_fast
        .is_some());
    Ok(())
}

#[test]
fn foreign_fsrs_state_repair_leaves_cards_untouched_when_fsrs_is_disabled() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, false, false)?;
    NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    col.storage.db.execute(
        r#"update cards set data = '{"s":20.0,"d":6.0}' where id = ?"#,
        [card.id],
    )?;
    let original = col.storage.get_card(card.id)?.unwrap();

    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);

    assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
    Ok(())
}

#[test]
fn foreign_fsrs_state_with_revlog_is_rebuilt_from_history() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    NoteAdder::basic(&mut col).add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 30;
    col.storage.update_card(&card)?;
    let mut entry = revlog(RevlogReviewKind::Review, 10);
    entry.cid = card.id;
    entry.interval = 30;
    entry.ease_factor = 2500;
    col.storage.add_revlog_entry(&entry, false)?;
    let expected: FsrsMemoryState = col.compute_memory_state(card.id)?.state.unwrap().into();
    col.storage.db.execute(
        r#"update cards set data = '{"s":3.0,"d":8.0}' where id = ?"#,
        [card.id],
    )?;

    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

    let repaired = col.storage.get_card(card.id)?.unwrap();
    let actual = repaired.memory_state.unwrap();
    assert!(
        (actual.stability - expected.stability).abs() < 1e-4,
        "actual {actual:?}, expected {expected:?}"
    );
    assert!((actual.stability_internal - expected.stability_internal).abs() < 1e-4);
    assert!((actual.stability_fast.unwrap() - expected.stability_fast.unwrap()).abs() < 1e-4);
    assert!((actual.difficulty - expected.difficulty).abs() < 1e-4);
    assert_eq!(
        repaired.last_review_time,
        Some(TimestampSecs(entry.id.0 / 1000))
    );
    col.storage.db.execute(
        r#"update cards set data = '{"s":-1,"d":8}' where id = ?"#,
        [card.id],
    )?;
    assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
    assert_eq!(col.storage.get_card(card.id)?.unwrap(), repaired);
    Ok(())
}

#[test]
fn fsrs6_comparison_reconstructs_saved_parameters_and_leaves_cards_unchanged() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col).add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = CardType::Review;
    card.queue = CardQueue::Review;
    card.interval = 10;
    col.storage.update_card(&card)?;
    let mut entry = revlog(RevlogReviewKind::Learning, 10);
    entry.cid = card.id;
    entry.interval = 10;
    col.storage.add_revlog_entry(&entry, false)?;

    let (missing, count) = col.fsrs6_comparison_current_scores(&[card.id])?;
    assert!(missing.is_empty());
    assert_eq!(count, 1);

    let mut config = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
    config.inner.fsrs_params_6 = fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec();
    col.add_or_update_deck_config(&mut config)?;
    let original = col.storage.get_card(card.id)?.unwrap();
    let (scores, count) = col.fsrs6_comparison_current_scores(&[card.id])?;
    assert_eq!(count, 0);
    assert_eq!(scores.len(), 1);
    assert_eq!(scores[0].0, card.id);
    assert!(scores[0].1 > 0.0 && scores[0].1 < 1.0);
    assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
    config.inner.fsrs_params_6[2] *= 2.0;
    col.add_or_update_deck_config(&mut config)?;
    let (updated, _) = col.fsrs6_comparison_current_scores(&[card.id])?;
    assert!(updated[0].1 > scores[0].1);
    Ok(())
}

#[test]
fn fsrs_math_helpers_match_inference_fsrs7() -> Result<()> {
    let params = DEFAULT_PARAMETERS.to_vec();
    let stability = 14.2;
    let elapsed_days = 21.0;
    let desired_retention = 0.88;
    let target_retrievability = 0.9;

    let expected = FSRS::new(&params)?.current_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        elapsed_days,
    );
    let actual = fsrs_current_retrievability_for_params(&params, stability, elapsed_days)?;
    assert!((actual - expected).abs() < 1e-6);

    let fsrs = FSRS::new(&params)?;
    let s90_state = memory_state_from_sm2_with_params(&fsrs, &params, 2.5, stability, 0.9)?;
    let expected_interval = fsrs.next_interval_for_state(s90_state, desired_retention);
    let actual_interval = fsrs_next_interval_for_s90(&params, stability, desired_retention)?;
    assert!((actual_interval - expected_interval).abs() < 1e-6);

    let expected_interval_at_target = FSRS::new(&params)?.interval_at_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        target_retrievability,
    );
    let actual_interval_at_target =
        fsrs_interval_at_retrievability_for_params(&params, stability, target_retrievability)?;
    assert!((actual_interval_at_target - expected_interval_at_target).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs7_full_state_retrievability_preserves_fast_stability_and_difficulty() -> Result<()> {
    let params = DEFAULT_PARAMETERS.to_vec();
    let elapsed_days = 20.0;
    let first = FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: Some(5.0),
        difficulty: 5.0,
    };
    let second = FsrsMemoryState {
        stability_fast: Some(20.0),
        ..first
    };
    let third = FsrsMemoryState {
        difficulty: 8.0,
        ..first
    };

    let fsrs = FSRS::new(&params)?;
    let expected = fsrs.current_retrievability(first.into(), elapsed_days);
    let actual = fsrs_current_retrievability_for_state(&params, first, elapsed_days)?;
    assert!((actual - expected).abs() < 1e-6);
    assert_ne!(
        actual,
        fsrs_current_retrievability_for_state(&params, second, elapsed_days)?
    );
    assert_ne!(
        actual,
        fsrs_current_retrievability_for_state(&params, third, elapsed_days)?
    );

    let relative_overdueness =
        fsrs_relative_overdueness_for_state(&params, first, elapsed_days, 0.9)?;
    let expected_target_interval = fsrs.interval_at_retrievability(first.into(), 0.9);
    assert!((relative_overdueness + elapsed_days / expected_target_interval).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_math_helpers_match_inference_fsrs6() -> Result<()> {
    let params = DEFAULT_PARAMETERS[0..21].to_vec();
    let stability = 9.5;
    let elapsed_days = 12.0;
    let desired_retention = 0.9;
    let target_retrievability = 0.9;

    let expected = FSRS::new(&params)?.current_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        elapsed_days,
    );
    let actual = fsrs_current_retrievability_for_params(&params, stability, elapsed_days)?;
    assert!((actual - expected).abs() < 1e-6);

    let expected_interval =
        FSRS::new(&params)?.next_interval(Some(stability), desired_retention, 0);
    let actual_interval = fsrs_next_interval_for_s90(&params, stability, desired_retention)?;
    assert!((actual_interval - expected_interval).abs() < 1e-6);

    let expected_interval_at_target = FSRS::new(&params)?.interval_at_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        target_retrievability,
    );
    let actual_interval_at_target =
        fsrs_interval_at_retrievability_for_params(&params, stability, target_retrievability)?;
    assert!((actual_interval_at_target - expected_interval_at_target).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_batch_matches_singular_calls() -> Result<()> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note1 = nt.new_note();
    let mut note2 = nt.new_note();
    col.add_note(&mut note1, DeckId(1))?;
    col.add_note(&mut note2, DeckId(1))?;

    let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
    card_ids.sort();
    let target_retrievability = 0.9;
    let cards = vec![(card_ids[0], 12.0), (card_ids[1], 42.0)];

    let batch = col.fsrs_interval_at_retrievability_for_cards(&cards, target_retrievability)?;
    let singular_1 =
        col.fsrs_interval_at_retrievability_for_card(card_ids[0], 12.0, target_retrievability)?;
    let singular_2 =
        col.fsrs_interval_at_retrievability_for_card(card_ids[1], 42.0, target_retrievability)?;

    assert_eq!(batch.len(), 2);
    assert!((batch[0] - singular_1).abs() < 1e-6);
    assert!((batch[1] - singular_2).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_batch_uses_overlay_presets() -> Result<()> {
    let mut col = Collection::new();
    let deck_params = DEFAULT_PARAMETERS.to_vec();
    set_selected_fsrs_params_for_deck(
        &mut col,
        DeckId(1),
        FsrsVersion::Seven,
        deck_params.clone(),
    )?;
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut tagged_note = nt.new_note();
    let mut fallback_note = nt.new_note();
    col.add_note(&mut tagged_note, DeckId(1))?;
    col.add_note(&mut fallback_note, DeckId(1))?;
    col.add_tags_to_notes(&[tagged_note.id], "medical")?;

    let addon_params = vec![1.0; 21];
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:medical".into(),
                name: "Medical".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: addon_params.clone(),
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![crate::scheduler::fsrs::preset::FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:medical".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let cids = col.search_cards("", SortMode::NoOrder)?;
    let cards = col.all_cards_for_ids(&cids, false)?;
    let tagged_card = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .or_not_found(tagged_note.id)?;
    let fallback_card = cards
        .iter()
        .find(|card| card.note_id == fallback_note.id)
        .or_not_found(fallback_note.id)?;
    let target_retrievability = 0.9;

    let intervals = col.fsrs_interval_at_retrievability_for_cards(
        &[(tagged_card.id, 12.0), (fallback_card.id, 24.0)],
        target_retrievability,
    )?;
    let expected_tagged =
        fsrs_interval_at_retrievability_for_params(&addon_params, 12.0, target_retrievability)?;
    let expected_fallback =
        fsrs_interval_at_retrievability_for_params(&deck_params, 24.0, target_retrievability)?;

    assert_eq!(intervals.len(), 2);
    assert!((intervals[0] - expected_tagged).abs() < 1e-6);
    assert!((intervals[1] - expected_fallback).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_variable_batch_uses_item_targets() -> Result<()> {
    let mut col = Collection::new();
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note1 = nt.new_note();
    let mut note2 = nt.new_note();
    col.add_note(&mut note1, DeckId(1))?;
    col.add_note(&mut note2, DeckId(1))?;

    let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
    card_ids.sort();
    let cards = vec![(card_ids[0], 12.0, 0.9), (card_ids[1], 12.0, 0.8)];

    let intervals = col.fsrs_interval_at_retrievability_for_card_targets(&cards)?;
    let singular_1 = col.fsrs_interval_at_retrievability_for_card(card_ids[0], 12.0, 0.9)?;
    let singular_2 = col.fsrs_interval_at_retrievability_for_card(card_ids[1], 12.0, 0.8)?;

    assert_eq!(intervals.len(), 2);
    assert!((intervals[0] - singular_1).abs() < 1e-6);
    assert!((intervals[1] - singular_2).abs() < 1e-6);
    require!(
        intervals[0] != intervals[1],
        "test requires distinct targets"
    );
    Ok(())
}

#[test]
fn fsrs_desired_retention_for_intervals_matches_dynamic_scheduling_states() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = DEFAULT_PARAMETERS.to_vec();
        config.desired_retention = 0.9;
        config.fsrs_dynamic_desired_retention_enabled = true;
        config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
        config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
        config.fsrs_dynamic_desired_retention_avg_drs = vec![0.9, 0.8];
        config.fsrs_dynamic_desired_retention_min = 0.75;
        config.fsrs_dynamic_desired_retention_max = 0.95;
    });
    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note = nt.new_note();
    col.add_note(&mut note, DeckId(1))?;
    let card_id = make_review_card(&mut col, note.id, 10.0)?;

    let batch = col.fsrs_desired_retention_for_intervals(&[(card_id, 0.9)])?;
    let states = col.get_scheduling_states_with_desired_retention_override(card_id, Some(0.9))?;
    let states_dynamic_retentions = states.dynamic_desired_retentions.unwrap();

    assert_eq!(batch.len(), 1);
    assert!(batch[0].dynamic_desired_retention_enabled);
    assert_eq!(
        batch[0].dynamic_desired_retentions.unwrap(),
        states_dynamic_retentions
    );
    assert!(
        (batch[0].interval_target_desired_retention - states_dynamic_retentions[2]).abs() < 1e-6
    );
    Ok(())
}

#[test]
fn fsrs_desired_retention_for_intervals_uses_overlay_presets() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(BoolKey::Fsrs, true, false)?;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Seven as i32;
        config.fsrs_params_7 = DEFAULT_PARAMETERS.to_vec();
        config.desired_retention = 0.65;
    });
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:medical".into(),
                name: "Medical".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: DEFAULT_PARAMETERS.to_vec(),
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
                search: "tag:medical".into(),
                preset_id: "addon:test:medical".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut tagged_note = nt.new_note();
    let mut fallback_note = nt.new_note();
    col.add_note(&mut tagged_note, DeckId(1))?;
    col.add_note(&mut fallback_note, DeckId(1))?;
    col.add_tags_to_notes(&[tagged_note.id], "medical")?;
    let tagged_card_id = make_review_card(&mut col, tagged_note.id, 10.0)?;
    let fallback_card_id = make_review_card(&mut col, fallback_note.id, 20.0)?;

    let batch = col
        .fsrs_desired_retention_for_intervals(&[(tagged_card_id, 0.9), (fallback_card_id, 0.9)])?;
    let tagged_states =
        col.get_scheduling_states_with_desired_retention_override(tagged_card_id, Some(0.9))?;
    let tagged_dynamic_retentions = tagged_states.dynamic_desired_retentions.unwrap();

    assert_eq!(batch.len(), 2);
    assert!(batch[0].dynamic_desired_retention_enabled);
    assert_eq!(
        batch[0].dynamic_desired_retentions.unwrap(),
        tagged_dynamic_retentions
    );
    assert!(
        (batch[0].interval_target_desired_retention - tagged_dynamic_retentions[2]).abs() < 1e-6
    );
    assert!(!batch[1].dynamic_desired_retention_enabled);
    assert!(batch[1].dynamic_desired_retentions.is_none());
    assert!((batch[1].interval_target_desired_retention - 0.9).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_by_config_batch_uses_fsrs7_config() -> Result<()> {
    let mut col = Collection::new();
    let params_7 = DEFAULT_PARAMETERS.to_vec();
    let config_id = set_selected_fsrs_params_for_deck(
        &mut col,
        DeckId(1),
        FsrsVersion::Seven,
        params_7.clone(),
    )?;
    let target_retrievability = 0.9;
    let stability = 17.3;

    let actual = col.fsrs_interval_at_retrievability_for_configs(
        &[(config_id, stability)],
        target_retrievability,
    )?[0];
    let expected =
        fsrs_interval_at_retrievability_for_params(&params_7, stability, target_retrievability)?;
    assert!((actual - expected).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_by_config_batch_uses_fsrs6_config() -> Result<()> {
    let mut col = Collection::new();
    let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
    let config_id =
        set_selected_fsrs_params_for_deck(&mut col, DeckId(1), FsrsVersion::Six, params_6.clone())?;
    let target_retrievability = 0.9;
    let stability = 11.2;

    let actual = col.fsrs_interval_at_retrievability_for_configs(
        &[(config_id, stability)],
        target_retrievability,
    )?[0];
    let expected =
        fsrs_interval_at_retrievability_for_params(&params_6, stability, target_retrievability)?;
    assert!((actual - expected).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_by_config_batch_supports_mixed_configs() -> Result<()> {
    let mut col = Collection::new();
    let params_7 = DEFAULT_PARAMETERS.to_vec();
    let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
    let config_1 = set_selected_fsrs_params_for_deck(
        &mut col,
        DeckId(1),
        FsrsVersion::Seven,
        params_7.clone(),
    )?;
    let second_deck = col.get_or_create_normal_deck("second-config-batch")?;
    let config_2 = assign_new_fsrs_config_to_deck(
        &mut col,
        second_deck.id,
        FsrsVersion::Six,
        params_6.clone(),
    )?;
    require!(config_1 != config_2, "test requires different config ids");

    let target_retrievability = 0.9;
    let actual = col.fsrs_interval_at_retrievability_for_configs(
        &[(config_1, 20.0), (config_2, 20.0)],
        target_retrievability,
    )?;
    let expected_1 =
        fsrs_interval_at_retrievability_for_params(&params_7, 20.0, target_retrievability)?;
    let expected_2 =
        fsrs_interval_at_retrievability_for_params(&params_6, 20.0, target_retrievability)?;
    assert_eq!(actual.len(), 2);
    assert!((actual[0] - expected_1).abs() < 1e-6);
    assert!((actual[1] - expected_2).abs() < 1e-6);
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_by_config_batch_preserves_order_with_duplicates() -> Result<()> {
    let mut col = Collection::new();
    let params_7 = DEFAULT_PARAMETERS.to_vec();
    let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
    let config_1 = set_selected_fsrs_params_for_deck(
        &mut col,
        DeckId(1),
        FsrsVersion::Seven,
        params_7.clone(),
    )?;
    let second_deck = col.get_or_create_normal_deck("second-config-duplicates")?;
    let config_2 = assign_new_fsrs_config_to_deck(
        &mut col,
        second_deck.id,
        FsrsVersion::Six,
        params_6.clone(),
    )?;
    let target_retrievability = 0.9;
    let request = vec![
        (config_2, 8.0),
        (config_1, 12.0),
        (config_2, 21.0),
        (config_1, 12.0),
    ];
    let actual =
        col.fsrs_interval_at_retrievability_for_configs(&request, target_retrievability)?;
    let expected = vec![
        fsrs_interval_at_retrievability_for_params(&params_6, 8.0, target_retrievability)?,
        fsrs_interval_at_retrievability_for_params(&params_7, 12.0, target_retrievability)?,
        fsrs_interval_at_retrievability_for_params(&params_6, 21.0, target_retrievability)?,
        fsrs_interval_at_retrievability_for_params(&params_7, 12.0, target_retrievability)?,
    ];
    assert_eq!(actual.len(), expected.len());
    for (a, e) in actual.into_iter().zip(expected) {
        assert!((a - e).abs() < 1e-6);
    }
    Ok(())
}

#[test]
fn fsrs_interval_at_retrievability_by_config_batch_matches_card_helper() -> Result<()> {
    let mut col = Collection::new();
    let params_7 = DEFAULT_PARAMETERS.to_vec();
    let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
    let config_1 =
        set_selected_fsrs_params_for_deck(&mut col, DeckId(1), FsrsVersion::Seven, params_7)?;
    let second_deck = col.get_or_create_normal_deck("second-config-parity")?;
    let config_2 =
        assign_new_fsrs_config_to_deck(&mut col, second_deck.id, FsrsVersion::Six, params_6)?;

    let nt = col.get_notetype_by_name("Basic")?.unwrap();
    let mut note1 = nt.new_note();
    let mut note2 = nt.new_note();
    col.add_note(&mut note1, DeckId(1))?;
    col.add_note(&mut note2, second_deck.id)?;
    let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
    card_ids.sort();
    let card_1 = card_ids[0];
    let card_2 = card_ids[1];

    let target_retrievability = 0.9;
    let stability_1 = 16.0;
    let stability_2 = 24.0;
    let by_config = col.fsrs_interval_at_retrievability_for_configs(
        &[(config_1, stability_1), (config_2, stability_2)],
        target_retrievability,
    )?;
    let by_card_1 =
        col.fsrs_interval_at_retrievability_for_card(card_1, stability_1, target_retrievability)?;
    let by_card_2 =
        col.fsrs_interval_at_retrievability_for_card(card_2, stability_2, target_retrievability)?;
    assert_eq!(by_config.len(), 2);
    assert!((by_config[0] - by_card_1).abs() < 1e-6);
    assert!((by_config[1] - by_card_2).abs() < 1e-6);
    Ok(())
}

mod update_memory_state {
    use anki_proto::scheduler::bury_or_suspend_cards_request::Mode;

    use super::*;

    fn update_memory_state_for_card(
        col: &mut Collection,
        card_id: CardId,
        req: Option<UpdateMemoryStateRequest>,
    ) -> Result<()> {
        let entry = UpdateMemoryStateEntry {
            req,
            search: Node::Search(SearchNode::CardIds(card_id.to_string())),
            ignore_before: TimestampMillis(0),
            preset_name: "Default".to_string(),
            current_preset: 1,
            total_presets: 1,
        };
        col.transact(Op::UpdateDeckConfig, |col| {
            col.update_memory_state(vec![entry]).unwrap();
            Ok(())
        })
        .unwrap();
        Ok(())
    }

    #[test]
    fn parallel_batches_preserve_states_callbacks_and_undo() -> Result<()> {
        use fsrs::FSRSReview;

        for params in [
            fsrs::FSRS6_DEFAULT_PARAMETERS.as_slice(),
            DEFAULT_PARAMETERS.as_slice(),
        ] {
            let mut col = Collection::new();
            let fsrs = FSRS::new(params)?;
            let mut items = Vec::new();
            let mut originals = HashMap::new();
            for i in 0..2005 {
                let mut card = Card {
                    due: i,
                    ..Default::default()
                };
                col.storage.add_card(&mut card)?;
                originals.insert(card.id, card.clone());
                let item = FSRSItem {
                    reviews: (0..1 + i % 11)
                        .map(|review| FSRSReview {
                            rating: 1 + (review % 4) as u32,
                            delta_t: if review == 0 { 0.0 } else { review as f32 },
                        })
                        .collect(),
                };
                let starting_state = (i % 2 == 0).then_some(MemoryState {
                    stability: 5.0,
                    difficulty: 4.0,
                    stability_fast: 5.0,
                });
                items.push((
                    card.id,
                    FsrsItemForMemoryState {
                        item,
                        starting_state,
                        filtered_revlogs: Vec::new(),
                    },
                ));
            }
            // The serial baseline uses the same sorted 1000-card batches.
            let mut ordered_items = items.clone();
            let mut order =
                permutation::sort_unstable_by_key(&items, |(_, item)| item.item.reviews.len());
            order.apply_slice_in_place(&mut ordered_items);
            let mut expected = HashMap::new();
            for batch in ordered_items.chunks(1000) {
                let states = fsrs.memory_state_batch(
                    batch.iter().map(|(_, item)| item.item.clone()).collect(),
                    batch.iter().map(|(_, item)| item.starting_state).collect(),
                )?;
                for ((cid, _), state) in batch.iter().zip(states) {
                    // Compare the exact persisted state, including the
                    // existing card-data precision limits.
                    let mut card = originals[cid].clone();
                    card.memory_state = Some(fsrs_memory_state_for_fsrs(&fsrs, state));
                    col.storage.update_card(&card)?;
                    expected.insert(
                        *cid,
                        col.storage.get_card(*cid)?.unwrap().memory_state.unwrap(),
                    );
                    col.storage.update_card(&originals[cid])?;
                }
            }
            let expected_order: Vec<_> = ordered_items.iter().map(|(cid, _)| *cid).collect();
            let mut callback_order = Vec::new();
            let mut progress = 0;
            col.transact(Op::UpdateDeckConfig, |col| {
                col.update_memory_state_for_cards_with_items(
                    items,
                    &fsrs,
                    |card| card.desired_retention = Some(0.91),
                    |card, _, _| {
                        callback_order.push(card.id);
                        Ok(())
                    },
                    Usn(0),
                    || {
                        progress += 1;
                        Ok(())
                    },
                )
            })?;
            assert_eq!(callback_order, expected_order);
            assert_eq!(progress, expected.len());
            for (cid, state) in &expected {
                let card = col.storage.get_card(*cid)?.unwrap();
                assert_eq!(card.memory_state, Some(*state));
                assert_eq!(card.due, originals[cid].due);
            }
            col.undo()?;
            for cid in expected.keys() {
                let card = col.storage.get_card(*cid)?.unwrap();
                assert_eq!(card.memory_state, None);
                assert_eq!(card.desired_retention, None);
            }
            col.redo()?;
            for (cid, state) in &expected {
                assert_eq!(
                    col.storage.get_card(*cid)?.unwrap().memory_state,
                    Some(*state)
                );
            }
            // An interrupted update must roll back earlier batches too.
            let mut updates = 0;
            let result = col.transact(Op::UpdateDeckConfig, |col| {
                col.update_memory_state_for_cards_with_items(
                    ordered_items,
                    &fsrs,
                    |card| card.desired_retention = Some(0.5),
                    |_, _, _| Ok(()),
                    Usn(0),
                    || {
                        updates += 1;
                        if updates == 1001 {
                            Err(AnkiError::Interrupted)
                        } else {
                            Ok(())
                        }
                    },
                )
            });
            assert!(matches!(result, Err(AnkiError::Interrupted)));
            for (cid, state) in &expected {
                let card = col.storage.get_card(*cid)?.unwrap();
                assert_eq!(card.memory_state, Some(*state));
                assert_eq!(card.desired_retention, Some(0.91));
            }
        }
        Ok(())
    }

    #[test]
    fn no_req_clears_fsrs_data() -> Result<()> {
        let mut col = Collection::new();
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note1 = nt.new_note();
        col.add_note(&mut note1, DeckId(1))?;
        let mut card = col
            .storage
            .all_cards_of_note(note1.id)?
            .into_iter()
            .next()
            .unwrap();
        let card_id = card.id;
        // Make the card not new
        card.ctype = CardType::Review;
        card.interval = 1;
        // Set FSRS parameters
        card.memory_state = Some(FsrsMemoryState {
            stability: 1.0,
            stability_internal: 1.0,
            stability_fast: None,
            difficulty: 1.0,
        });
        card.desired_retention = Some(0.123);
        card.decay = Some(0.456);

        col.storage.update_card(&card)?;

        // Add a revlog entry so the card is found within update_memory_state
        let mut rev = revlog(RevlogReviewKind::Review, 1);
        rev.cid = card_id;
        col.storage.add_revlog_entry(&rev, false)?;

        update_memory_state_for_card(&mut col, card_id, None)?;

        let card = col.storage.get_card(card_id)?.unwrap();
        assert_eq!(card.memory_state, None);
        assert_eq!(card.desired_retention, None);
        assert_eq!(card.decay, None);

        Ok(())
    }

    #[test]
    fn suspended_card_not_rescheduled() -> Result<()> {
        let mut col = Collection::new();
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note1 = nt.new_note();
        col.add_note(&mut note1, DeckId(1))?;
        let card = col
            .storage
            .all_cards_of_note(note1.id)?
            .into_iter()
            .next()
            .unwrap();

        let card_id = card.id;
        col.grade_now(anki_proto::scheduler::GradeNowRequest {
            card_ids: vec![card_id.into()],
            rating: anki_proto::scheduler::card_answer::Rating::Easy as i32,
            card_options: vec![],
        })?;

        let req = Some(UpdateMemoryStateRequest {
            params: vec![],
            preset_desired_retention: 0.9,
            historical_retention: 0.9,
            max_interval: 365,
            review_fuzz_config: ReviewFuzzConfig::default(),
            reschedule: true,
            deck_desired_retention: HashMap::new(),
        });

        update_memory_state_for_card(&mut col, card_id, req.clone())?;

        let mut card = col.storage.get_card(card_id)?.unwrap();
        card.interval = 910;
        card.due = 910;
        col.storage.update_card(&card)?;

        assert_eq!(card.queue, CardQueue::Review);
        assert_eq!(card.ctype, CardType::Review);
        assert!(card.memory_state.is_some());

        update_memory_state_for_card(&mut col, card_id, req.clone())?;
        let mut before_card = col.storage.get_card(card_id)?.unwrap();

        assert_ne!(before_card.interval, 910);
        assert_ne!(before_card.due, 910);

        before_card.interval = 909;
        before_card.due = 909;
        before_card.clear_fsrs_data();
        col.storage.update_card(&before_card)?;
        // One revlog entry for the initial grade, and one for the two reschedules
        assert_eq!(col.get_review_logs(card_id)?.entries.len(), 3);

        col.bury_or_suspend_cards(&[card_id], Mode::Suspend)?;

        update_memory_state_for_card(&mut col, card_id, req)?;

        let suspend_updated_card = col.storage.get_card(card_id)?.unwrap();
        assert_eq!(suspend_updated_card.queue, CardQueue::Suspended);
        assert_eq!(suspend_updated_card.interval, before_card.interval);
        assert_eq!(suspend_updated_card.due, before_card.due);
        assert!(suspend_updated_card.memory_state.is_some());

        // Suspended card does not get an extra review log
        assert_eq!(col.get_review_logs(card_id)?.entries.len(), 3);

        Ok(())
    }
}

fn synced_info(revlogs: &[RevlogEntry]) -> SyncedRevlogInfo {
    let mut info = synced_revlog_info(revlogs);
    assert_eq!(info.len(), 1);
    info.remove(&CardId(0)).unwrap()
}

#[test]
fn newest_rating_review_sets_synced_schedule() {
    let older = RevlogEntry {
        interval: 4,
        ..revlog(RevlogReviewKind::Review, 10)
    };
    let newest = RevlogEntry {
        interval: 9,
        ..revlog(RevlogReviewKind::Review, 2)
    };

    assert_eq!(
        synced_info(&[older, newest.clone()]).review_schedule,
        Some(ReviewSchedule {
            reviewed_at: newest.id.as_secs(),
            interval: 9,
        })
    );
}

#[test]
fn learning_answer_leaves_no_synced_schedule() {
    let review = revlog(RevlogReviewKind::Review, 10);
    let relearning_step = RevlogEntry {
        interval: -600,
        ..revlog(RevlogReviewKind::Relearning, 2)
    };

    assert_eq!(
        synced_info(&[review, relearning_step]).review_schedule,
        None
    );
}

#[test]
fn set_due_date_after_review_leaves_no_synced_schedule() {
    let review = revlog(RevlogReviewKind::Review, 10);
    let set_due_date = RevlogEntry {
        ease_factor: 2500,
        ..revlog(RevlogReviewKind::Manual, 2)
    };

    let info = synced_info(&[review, set_due_date]);

    assert_eq!(info.review_schedule, None);
    assert!(!info.ends_in_reset);
}

#[test]
fn history_ending_in_reset_is_detected() {
    let review = revlog(RevlogReviewKind::Review, 10);
    let reset = revlog(RevlogReviewKind::Manual, 5);
    let set_due_date = RevlogEntry {
        ease_factor: 2500,
        ..revlog(RevlogReviewKind::Manual, 2)
    };

    assert!(synced_info(&[review.clone(), reset.clone()]).ends_in_reset);
    // A set due date does not undo the reset.
    assert!(synced_info(&[review.clone(), reset.clone(), set_due_date]).ends_in_reset);
    // A review after the reset does.
    let later_review = revlog(RevlogReviewKind::Learning, 1);
    assert!(!synced_info(&[review, reset, later_review]).ends_in_reset);
}

const REVIEWED_AT: TimestampSecs = TimestampSecs(1_000_000);
const SCHEDULE: ReviewSchedule = ReviewSchedule {
    reviewed_at: REVIEWED_AT,
    interval: 9,
};

#[test]
fn new_review_reschedules_reconciled_card() {
    assert!(should_reschedule_reconciled_card(
        true,
        Some(REVIEWED_AT),
        Some(&SCHEDULE)
    ));
    assert!(should_reschedule_reconciled_card(
        true,
        None,
        Some(&SCHEDULE)
    ));
}

#[test]
fn winning_row_older_than_newest_review_reschedules_reconciled_card() {
    assert!(should_reschedule_reconciled_card(
        false,
        Some(TimestampSecs(REVIEWED_AT.0 - 1)),
        Some(&SCHEDULE)
    ));
}

#[test]
fn winning_row_with_newest_review_keeps_schedule() {
    assert!(!should_reschedule_reconciled_card(
        false,
        Some(REVIEWED_AT),
        Some(&SCHEDULE)
    ));
}

#[test]
fn winning_row_without_last_review_time_keeps_schedule() {
    assert!(!should_reschedule_reconciled_card(
        false,
        None,
        Some(&SCHEDULE)
    ));
}

#[test]
fn missing_review_schedule_keeps_schedule() {
    assert!(!should_reschedule_reconciled_card(true, None, None));
    assert!(!should_reschedule_reconciled_card(
        false,
        Some(TimestampSecs(REVIEWED_AT.0 - 1)),
        None
    ));
}
