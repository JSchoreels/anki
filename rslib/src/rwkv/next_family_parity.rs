// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Next-family parity on benchmark users (session inputs, SM179): build a
//! throwaway collection from an offline spec (the SM161 input-parity
//! harness, with the dataset's true review times), run the canonical history
//! builder exactly as the desktop does, and dump the engine's 98 inputs of
//! every answered review and of the show-time query before it, plus the
//! predictions of the next-family models of this engine's architecture.
//! Ignored; driven by `ANKI_NF_PARITY_REQUEST` (a JSON spec written by the
//! training repository's parity script; no data in this repository).

use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;

use anki_proto::scheduler::RwkvHistoricalReviewFingerprintRequest;
use anki_proto::scheduler::RwkvHistoricalReviewInputsRequest;
use serde_json::json;
use serde_json::Value;

use super::*;
use crate::card::Card;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::collection::CollectionBuilder;
use crate::deckconfig::DeckConfig;
use crate::deckconfig::DeckConfigId;
use crate::decks::Deck;
use crate::decks::DeckId;
use crate::decks::NativeDeckName;
use crate::notes::NoteId;
use crate::prelude::*;
use crate::revlog::RevlogEntry;
use crate::revlog::RevlogId;
use crate::revlog::RevlogReviewKind;
use crate::rwkv::ModelKind;

fn i(v: &Value) -> i64 {
    v.as_i64().unwrap()
}

fn build_collection(spec: &Value, path: &str) -> Result<()> {
    let mut col = CollectionBuilder::new(path).build()?;
    col.storage
        .set_creation_stamp(TimestampSecs(i(&spec["crt"])))?;
    let presets = i(&spec["presets"]);
    let decks = spec["decks"].as_array().unwrap();
    let cards = spec["cards"].as_array().unwrap();
    let revlog = spec["revlog"].as_array().unwrap();
    col.transact_no_undo(|col| {
        for p in 0..presets {
            let mut config = DeckConfig {
                id: DeckConfigId(1_000 + p),
                name: format!("parity preset {p}"),
                ..Default::default()
            };
            col.add_or_update_deck_config_legacy(&mut config)?;
        }
        for (index, deck_spec) in decks.iter().enumerate() {
            let mut deck = Deck::new_normal();
            deck.id = DeckId(2_000 + index as i64);
            deck.name = NativeDeckName::from_human_name(format!("parity deck {index}"));
            deck.normal_mut()?.config_id = 1_000 + i(&deck_spec[1]);
            col.storage.add_or_update_deck_with_existing_id(&deck)?;
        }
        for card_spec in cards {
            let mut card = Card::new(
                NoteId(i(&card_spec[1])),
                0,
                DeckId(2_000 + i(&card_spec[2])),
                0,
            );
            card.id = CardId(i(&card_spec[0]));
            card.ctype = CardType::Review;
            card.queue = CardQueue::Review;
            card.interval = 1;
            col.storage.add_or_update_card(&card)?;
        }
        for row in revlog {
            let entry = RevlogEntry {
                id: RevlogId(i(&row[0])),
                cid: CardId(i(&row[1])),
                usn: Usn(0),
                button_chosen: i(&row[2]) as u8,
                interval: i(&row[5]) as i32,
                last_interval: 0,
                ease_factor: i(&row[6]) as u32,
                taken_millis: i(&row[3]) as u32,
                review_kind: RevlogReviewKind::try_from(i(&row[4]) as u8).unwrap(),
            };
            col.storage.add_revlog_entry(&entry, false)?;
        }
        Ok(())
    })?;
    col.close(None)
}

/// The fixed-length day of a millisecond timestamp, as the history replay
/// computes it (rwkv_historical_day_offset).
fn day_of(millis: i64, next_day_at: i64, days_elapsed: i64) -> i64 {
    let secs = millis / 1000;
    (days_elapsed - (next_day_at - 1 - secs).max(0) / 86_400).max(0)
}

/// The models of this engine's architecture among `ANKI_NF_PARITY_MODELS`.
fn engine_models() -> Vec<String> {
    std::env::var("ANKI_NF_PARITY_MODELS")
        .unwrap_or_default()
        .split(',')
        .filter(|key| !key.is_empty())
        .filter(|key| {
            let big = matches!(*key, "sm187" | "sm188" | "legacy" | "sm99");
            big != SMALL_MODEL
        })
        .map(str::to_string)
        .collect()
}

#[test]
#[ignore]
fn rwkv_next_family_parity_dump() {
    let spec: Value = serde_json::from_slice(
        &fs::read(std::env::var("ANKI_NF_PARITY_REQUEST").unwrap()).unwrap(),
    )
    .unwrap();
    let path = spec["collection"].as_str().unwrap().to_string();
    // Both engines run this test; the first builds the collection.
    if !Path::new(&path).exists() {
        build_collection(&spec, &path).unwrap();
    }

    let mut col = CollectionBuilder::new(&path).build().unwrap();
    let timing = col.timing_today().unwrap();
    assert_eq!(
        timing.next_day_at.0,
        i(&spec["next_day_at"]),
        "rollover moved: rebuild the spec"
    );
    // The desktop's production request (see the SM161 harness).
    let configs: HashMap<i64, bool> = col
        .storage
        .all_deck_config()
        .unwrap()
        .into_iter()
        .map(|config| (config.id.0, true))
        .collect();
    let response = col
        .rwkv_historical_review_inputs(RwkvHistoricalReviewInputsRequest {
            history: Some(RwkvHistoricalReviewFingerprintRequest {
                first_review_uses_creation_by_config_id: configs,
                ..Default::default()
            }),
            first_review_uses_creation: None,
            ..Default::default()
        })
        .unwrap();

    let next_day_at = timing.next_day_at.0;
    let days_elapsed = timing.days_elapsed as i64;
    // (kind, input) in replay order: kind 0 = the canonical answer (stored),
    // 1 = the reviewer's show-time query before it (not stored).
    let mut sequence: Vec<(i64, i64, ReviewInput)> = Vec::new();
    let mut previous_by_card: HashMap<i64, i64> = HashMap::new();
    for row in &response.reviews {
        // qt/aqt/rwkv_history.review_input_from_row: the show time is the
        // Rust history row's (review id minus revlog duration).
        let answer = ReviewInput {
            card_id: row.card_id,
            note_id: Some(row.note_id),
            deck_id: Some(row.deck_id),
            preset_id: Some(row.preset_id),
            is_query: false,
            ease: Some(row.ease as u8),
            duration_millis: Some(row.duration_millis),
            card_type: Some(row.card_type),
            day_offset: Some(row.day_offset),
            current_elapsed_days: Some(row.elapsed_days),
            current_elapsed_seconds: Some(row.elapsed_seconds),
            target_retentions: [None; 4],
            enforce_grade_order: false,
            show_millis: Some(row.show_millis),
        };
        if let Some(&previous) = previous_by_card.get(&row.card_id) {
            // The reviewer's query when the card is shown, at answer time
            // minus the duration (the SM161 reviewer rule). Its show time is
            // the moment of asking, which the native bridge fills from the
            // clock (`live_show_millis`): here that moment.
            let shown_millis = row.review_id - row.duration_millis.max(0);
            let now = shown_millis / 1000;
            let last = previous / 1000;
            let show_day = day_of(shown_millis, next_day_at, days_elapsed);
            let previous_day = day_of(previous, next_day_at, days_elapsed);
            let next_day_after_show =
                next_day_at - (next_day_at - 1 - now).max(0) / 86_400 * 86_400;
            let real_seconds = (now - last).max(0);
            let mut query = answer.clone();
            query.is_query = true;
            query.ease = None;
            query.duration_millis = None;
            query.day_offset = Some(show_day);
            query.show_millis = Some(row.review_id - row.duration_millis);
            if row.card_type == 1 {
                query.current_elapsed_days = None;
                query.current_elapsed_seconds = Some(if show_day > previous_day {
                    (show_day - previous_day) * 86_400
                } else {
                    real_seconds
                });
            } else {
                query.current_elapsed_days = Some((next_day_after_show - last).max(0) / 86_400);
                query.current_elapsed_seconds = Some(real_seconds);
            }
            sequence.push((1, row.review_id, query));
        }
        sequence.push((0, row.review_id, answer));
        previous_by_card.insert(row.card_id, row.review_id);
    }

    let output = PathBuf::from(spec["output"].as_str().unwrap());
    fs::create_dir_all(&output).unwrap();
    let mut features = FeatureState::new(true);
    let mut vectors = Vec::with_capacity(sequence.len());
    let mut rows = Vec::with_capacity(sequence.len());
    for (kind, review_id, input) in &sequence {
        let values = features.features_for(input);
        assert_eq!(values.len(), CARD_FEATURES + 6);
        if *kind == 0 {
            features.store_review(input);
        }
        rows.push(json!([
            review_id,
            kind,
            input.card_id,
            input.note_id,
            input.deck_id,
            input.preset_id,
            input.day_offset,
            input.current_elapsed_days,
            input.current_elapsed_seconds,
            input.card_type,
            input.show_millis
        ]));
        vectors.push(values);
    }
    if SMALL_MODEL {
        let mut file =
            std::io::BufWriter::new(fs::File::create(output.join("features.f32")).unwrap());
        for value in vectors.iter().flatten() {
            file.write_all(&value.to_le_bytes()).unwrap();
        }
        file.flush().unwrap();
        fs::write(
            output.join("rows.json"),
            serde_json::to_vec(&json!({
                "columns": ["review_id", "kind", "card_id", "note_id", "deck_id", "preset_id",
                    "day_offset", "elapsed_days", "elapsed_seconds", "card_type", "show_millis"],
                "rows": rows,
                "next_day_at": next_day_at,
                "days_elapsed": days_elapsed,
                "history_reviews": response.reviews.len(),
            }))
            .unwrap(),
        )
        .unwrap();
    }

    // Predictions per row: instant recall, the four buttons and the curve at
    // the six sweep times of the test vectors, float32 weights and state (the
    // reference's precision), stored after every answer row.
    let sweep = [60.0_f32, 3600.0, 86400.0, 604800.0, 2592000.0, 31536000.0];
    for key in engine_models() {
        let kind = ModelKind::parse(&key).unwrap();
        let file = if key == "legacy" {
            "RWKV_trained_on_5000_10000.bin".to_string()
        } else {
            format!("{key}/weights.f32.bin")
        };
        let mut model = SrsModel::load(
            &PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../qt/aqt/rwkv_inference")
                .join(file),
        )
        .unwrap();
        model.leak_free_inputs = kind.leak_free_inputs();
        let width = if kind.session_inputs() {
            CARD_FEATURES + 6
        } else {
            CARD_FEATURES
        };
        let mut states = ReviewStateMaps::default();
        let mut out = std::io::BufWriter::new(
            fs::File::create(output.join(format!("pred-{key}.f32"))).unwrap(),
        );
        for ((kind, _, input), values) in sequence.iter().zip(&vectors) {
            // A model without session inputs reads the 92 inputs: the session
            // columns sit at 24..30.
            let values: Vec<f32> = if width == values.len() {
                values.clone()
            } else {
                values[..24].iter().chain(&values[30..]).copied().collect()
            };
            let heads = model.review(&values, states.state_ref(input));
            let mut row = vec![heads.retrievability];
            row.extend(heads.button_probabilities);
            row.extend(sweep.iter().map(|&t| predict_curve(&heads.curve, t)));
            for value in row {
                out.write_all(&value.to_le_bytes()).unwrap();
            }
            if *kind == 0 {
                states.store(input, heads.next_state);
            }
        }
        out.flush().unwrap();
        println!("{key}: {} rows predicted", sequence.len());
    }
}
