// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The next family (D-1203-03, D-1203-05): six models trained with the six
//! session inputs (SM179, 98 inputs). Compiled into both engines; each test
//! checks the models of its engine's architecture (Big on the big engine,
//! Small and the six-layer Tiny on the small engine).
//!
//! Fixtures (SYNTHETIC users 900001 and 900002 of the training repository's
//! `synthetic_testvector_users.py`, first 500 rows each; no dataset row):
//! - `<key>-vectors.json.gz`: the PyTorch / NumPy reference's outputs at
//!   float32 and int8 weights, every row's 98 inputs, its interval inputs and
//!   the raw show time, duration and rating of the review it belongs to.
//! - `<key>-lowrank-vectors.json.gz`: the training repository scorer's outputs
//!   at float32 state and at the size's shipped state format (Big and Small
//!   `w8+lr2.16.4q6x8`, `t24_q6`; Tiny `w8+lr2.16.4q8x8`, `t24`).

use std::io::Read;

use super::*;
use crate::rwkv::ModelKind;

#[derive(serde::Deserialize)]
struct Row {
    features: Vec<f32>,
    ids: [i64; 5],
    skip: bool,
    elapsed: f32,
    fp32: Vec<f32>,
    #[serde(default)]
    int8: Vec<f32>,
    #[serde(default)]
    interval: Option<[f64; 2]>,
    #[serde(default)]
    t24: Vec<f32>,
    #[serde(default)]
    t24_q6: Vec<f32>,
    /// (label_y, has_label, is_query) in the low-rank fixtures.
    #[serde(default)]
    label: Vec<f32>,
    show_millis: i64,
    duration_millis: i64,
    ease: u8,
}

#[derive(serde::Deserialize)]
struct User {
    name: String,
    sweep: Vec<f32>,
    rows: Vec<Row>,
}

struct Model {
    key: &'static str,
    kind: ModelKind,
    big: bool,
    /// The size's shipped state format (fixture field, precision).
    shipped: (&'static str, StatePrecision),
}

const Q6: (&str, StatePrecision) = (
    "t24_q6",
    StatePrecision::CompactLowRankInt6(RankSchedule::DEFAULT),
);
const Q8: (&str, StatePrecision) = ("t24", StatePrecision::CompactLowRank(RankSchedule::DEFAULT));

const MODELS: [Model; 6] = [
    Model {
        key: "sm187",
        kind: ModelKind::Sm187,
        big: true,
        shipped: Q6,
    },
    Model {
        key: "sm188",
        kind: ModelKind::Sm188,
        big: true,
        shipped: Q6,
    },
    Model {
        key: "sm195th",
        kind: ModelKind::Sm195Th,
        big: false,
        shipped: Q6,
    },
    Model {
        key: "sm197sio",
        kind: ModelKind::Sm197Sio,
        big: false,
        shipped: Q6,
    },
    Model {
        key: "sm197tth",
        kind: ModelKind::Sm197Tth,
        big: false,
        shipped: Q8,
    },
    Model {
        key: "sm189tio",
        kind: ModelKind::Sm189Tio,
        big: false,
        shipped: Q8,
    },
];

fn this_engine() -> impl Iterator<Item = &'static Model> {
    MODELS.iter().filter(|model| model.big != SMALL_MODEL)
}

fn fixture(key: &str, kind: &str) -> Vec<User> {
    let bytes: &[u8] = match (key, kind) {
        ("sm187", "vectors") => include_bytes!("testdata/sm187-vectors.json.gz"),
        ("sm188", "vectors") => include_bytes!("testdata/sm188-vectors.json.gz"),
        ("sm195th", "vectors") => include_bytes!("testdata/sm195th-vectors.json.gz"),
        ("sm197sio", "vectors") => include_bytes!("testdata/sm197sio-vectors.json.gz"),
        ("sm197tth", "vectors") => include_bytes!("testdata/sm197tth-vectors.json.gz"),
        ("sm189tio", "vectors") => include_bytes!("testdata/sm189tio-vectors.json.gz"),
        ("sm187", "lowrank") => include_bytes!("testdata/sm187-lowrank-vectors.json.gz"),
        ("sm188", "lowrank") => include_bytes!("testdata/sm188-lowrank-vectors.json.gz"),
        ("sm195th", "lowrank") => include_bytes!("testdata/sm195th-lowrank-vectors.json.gz"),
        ("sm197sio", "lowrank") => include_bytes!("testdata/sm197sio-lowrank-vectors.json.gz"),
        ("sm197tth", "lowrank") => include_bytes!("testdata/sm197tth-lowrank-vectors.json.gz"),
        ("sm189tio", "lowrank") => include_bytes!("testdata/sm189tio-lowrank-vectors.json.gz"),
        _ => unreachable!(),
    };
    let mut data = Vec::new();
    flate2::read::GzDecoder::new(bytes)
        .read_to_end(&mut data)
        .unwrap();
    serde_json::from_slice(&data).unwrap()
}

fn load(model: &Model, format: &str) -> SrsModel {
    let mut loaded = SrsModel::load(&PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(format!(
        "../qt/aqt/rwkv_inference/{}/weights.{format}.bin",
        model.key
    )))
    .unwrap();
    loaded.leak_free_inputs = model.kind.leak_free_inputs();
    loaded
}

fn input(row: &Row) -> ReviewInput {
    ReviewInput {
        card_id: row.ids[0],
        deck_id: Some(row.ids[1]),
        note_id: Some(row.ids[2]),
        preset_id: Some(row.ids[3]),
        is_query: row.skip,
        ease: None,
        duration_millis: None,
        card_type: None,
        day_offset: None,
        current_elapsed_days: None,
        current_elapsed_seconds: None,
        target_retentions: [None; 4],
        enforce_grade_order: true,
        show_millis: None,
    }
}

fn outputs(heads: &ReviewHeads, elapsed: f32, sweep: &[f32]) -> Vec<f32> {
    let mut out = vec![heads.retrievability.clamp(1e-5, 1.0 - 1e-5)];
    out.extend(heads.button_probabilities);
    out.push(predict_curve(&heads.curve, elapsed));
    out.extend(
        sweep
            .iter()
            .map(|&elapsed| predict_curve(&heads.curve, elapsed)),
    );
    out
}

/// Every key has session inputs, the leak-free input rule, the
/// Instant-Only flag of its role and its size's layer plan; its bundled
/// package says 98 inputs and `"extra_inputs": "session"`, and its weights
/// are 98 wide.
#[test]
fn rwkv_next_family_keys_and_packages() {
    for model in &MODELS {
        let kind = ModelKind::parse(model.key).unwrap();
        assert_eq!(kind, model.kind);
        assert!(kind.session_inputs(), "{}", model.key);
        assert!(kind.leak_free_inputs(), "{}", model.key);
        assert_eq!(
            kind.instant_only(),
            matches!(model.key, "sm188" | "sm197sio" | "sm189tio"),
            "{}",
            model.key
        );
        let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../qt/aqt/rwkv_inference")
            .join(model.key);
        let spec: serde_json::Value =
            serde_json::from_slice(&fs::read(dir.join("architecture.json")).unwrap()).unwrap();
        assert_eq!(spec["card_features"], 98, "{}", model.key);
        assert_eq!(spec["extra_inputs"], "session", "{}", model.key);
        let weights = WeightMap::load(&dir.join("weights.f32.bin")).unwrap();
        assert_eq!(weights.card_features().unwrap(), 98, "{}", model.key);
    }
}

/// The reference's outputs at float32 weights (and int8 weights where the
/// package has them) from the published 98 inputs, within 1e-5. The Big
/// fixtures' curve columns come from the NumPy reference, which adds the
/// big model's "ahead" logit residual that the runtime never uses
/// (`predict_curve`); for Big only the instant recall and the four buttons
/// are compared here, and the curve is checked against the scorer in
/// `rwkv_next_family_state_matches_the_scorer`.
#[test]
fn rwkv_next_family_matches_published_vectors() {
    for model in this_engine() {
        let vectors = fixture(model.key, "vectors");
        for format in ["f32", "int8"] {
            if model.big && format == "int8" {
                // Big ships float32 weights only, like the show-time
                // instant-only big model (SM99).
                continue;
            }
            let loaded = load(model, format);
            let compared = if model.big { 5 } else { 12 };
            let mut maximum = 0.0_f32;
            for user in &vectors {
                let mut states = ReviewStateMaps::default();
                for (index, row) in user.rows.iter().enumerate() {
                    let input = input(row);
                    let heads = loaded.review(&row.features, states.state_ref(&input));
                    let actual = outputs(&heads, row.elapsed, &user.sweep);
                    let expected = if format == "f32" {
                        &row.fp32
                    } else {
                        &row.int8
                    };
                    assert_eq!(actual.len(), expected.len());
                    for (head, (&a, &b)) in actual.iter().zip(expected).take(compared).enumerate() {
                        maximum = maximum.max((a - b).abs());
                        assert!(
                            (a - b).abs() <= 1e-5,
                            "{} {format} {} row {index} head {head}: {a} != {b}",
                            model.key,
                            user.name
                        );
                    }
                    if !row.skip {
                        states.store(&input, heads.next_state);
                    }
                }
            }
            println!(
                "{} {format} published vectors: maximum absolute probability error {maximum}",
                model.key
            );
        }
    }
}

/// The native feature builder with session inputs, fed each row's interval
/// and the show time, duration and rating of its review (a query row and its
/// update row share the show time; only the update row is stored),
/// reproduces the published interval inputs (0..8) and the six session
/// inputs (24..30) the training code computed, and the missing-ID flags
/// (13..16) stay zero.
#[test]
fn rwkv_next_family_feature_builder_matches_session_inputs() {
    for model in this_engine() {
        let mut maximum = [0.0_f32; 2];
        let mut queries = 0;
        for user in &fixture(model.key, "vectors") {
            let mut features = FeatureState::new(true);
            for (index, row) in user.rows.iter().enumerate() {
                let [seconds, days] = row.interval.expect("rows carry their intervals");
                let mut input = input(row);
                input.current_elapsed_seconds = Some(seconds as i64);
                input.current_elapsed_days = Some(days as i64);
                input.show_millis = Some(row.show_millis);
                if !row.skip {
                    input.ease = Some(row.ease);
                    input.duration_millis = Some(row.duration_millis);
                }
                let actual = features.features_for(&input);
                assert_eq!(actual.len(), 98);
                assert!(row.features[13..16].iter().all(|&flag| flag == 0.0));
                for (range, slot) in [(0..8, 0), (24..30, 1)] {
                    for feature in range {
                        let (a, b) = (actual[feature], row.features[feature]);
                        maximum[slot] = maximum[slot].max((a - b).abs());
                        assert!(
                            (a - b).abs() <= 1e-5,
                            "{} {} row {index} feature {feature}: {a} != {b}",
                            model.key,
                            user.name
                        );
                    }
                }
                if row.skip {
                    queries += 1;
                } else {
                    features.store_review(&input);
                }
            }
        }
        assert!(queries > 0);
        println!(
            "{} feature builder: {queries} queries, maximum absolute error intervals {} session {}",
            model.key, maximum[0], maximum[1]
        );
    }
}

/// The scorer's outputs at float32 state (within 1e-5) and at the size's
/// shipped state format, under the low-rank states end-to-end rule (SM151):
/// per user, the runtime's curve LogLoss (non-query labelled rows, curve at
/// the row's elapsed time) and instant LogLoss (labelled query rows) within
/// 3e-4 of the scorer's, the mean signed difference within 1e-4, and the
/// rounding's effect (the mean distance from the float32 state) within 5% of
/// the scorer's. The profile default (`compact_lowrank`, factor width by
/// size) resolves to that shipped format for each model.
#[test]
fn rwkv_next_family_state_matches_the_scorer() {
    for model in this_engine() {
        let vectors = fixture(model.key, "lowrank");
        let probe = load(model, "f32");
        assert_eq!(
            StatePrecision::CompactLowRankBySize(RankSchedule::DEFAULT)
                .for_card_layers(probe.card_layers()),
            model.shipped.1,
            "{}: the profile default is not the shipped format",
            model.key
        );
        for (label, precision) in [("fp32", StatePrecision::F32), model.shipped] {
            let mut loaded = load(model, "f32");
            let (card, note) = precision.module_precisions();
            loaded.modules[0].precision = card;
            loaded.modules[2].precision = note;
            let mut log_loss_differences = [Vec::new(), Vec::new()];
            let (mut count, mut maximum) = (0usize, 0.0_f32);
            let (mut effect, mut scorer_effect) = (0.0_f64, 0.0_f64);
            for user in &vectors {
                let mut labelled: [Vec<(f32, f32, f32)>; 2] = [Vec::new(), Vec::new()];
                let mut states = ReviewStateMaps::default();
                for (index, row) in user.rows.iter().enumerate() {
                    let input = input(row);
                    let heads = loaded.review(&row.features, states.state_ref(&input));
                    let actual = outputs(&heads, row.elapsed, &user.sweep);
                    let expected = match label {
                        "fp32" => &row.fp32,
                        "t24" => &row.t24,
                        _ => &row.t24_q6,
                    };
                    assert_eq!(actual.len(), expected.len());
                    for (head, &a) in actual.iter().enumerate() {
                        let error = (a - expected[head]).abs();
                        if label == "fp32" {
                            assert!(
                                error <= 1e-5,
                                "{} {} row {index} head {head}: {a} != {}",
                                model.key,
                                user.name,
                                expected[head]
                            );
                        }
                        count += 1;
                        maximum = maximum.max(error);
                        effect += f64::from((a - row.fp32[head]).abs());
                        scorer_effect += f64::from((expected[head] - row.fp32[head]).abs());
                    }
                    if row.label[1] > 0.0 {
                        let (head, output) = if row.label[2] > 0.0 { (1, 0) } else { (0, 5) };
                        labelled[head].push((row.label[0], actual[output], expected[output]));
                    }
                    if !row.skip {
                        states.store(&input, heads.next_state);
                    }
                }
                for (head, rows) in labelled.iter().enumerate() {
                    if rows.is_empty() {
                        continue;
                    }
                    let log_loss = |pick: fn(&(f32, f32, f32)) -> f32| {
                        rows.iter()
                            .map(|row| {
                                let (y, p) = (
                                    f64::from(row.0),
                                    f64::from(pick(row)).clamp(1e-7, 1.0 - 1e-7),
                                );
                                -(y * p.ln() + (1.0 - y) * (1.0 - p).ln())
                            })
                            .sum::<f64>()
                            / rows.len() as f64
                    };
                    log_loss_differences[head].push(log_loss(|row| row.1) - log_loss(|row| row.2));
                }
            }
            for (head, differences) in ["curve", "instant"].iter().zip(&log_loss_differences) {
                assert_eq!(
                    differences.len(),
                    vectors.len(),
                    "{} {label} {head}",
                    model.key
                );
                let worst = differences.iter().fold(0.0_f64, |m, d| m.max(d.abs()));
                let mean = differences.iter().sum::<f64>() / differences.len() as f64;
                println!(
                    "{} {label} {head} LogLoss, runtime minus scorer: max abs {worst:.2e}, mean {mean:+.2e}",
                    model.key
                );
                assert!(
                    worst <= 3e-4 && mean.abs() <= 1e-4,
                    "{} {label} {head}: {differences:?}",
                    model.key
                );
            }
            let n = count as f64;
            println!(
                "{} {label}: {count} outputs, maximum difference from the scorer {maximum:.3e}, \
                 mean distance from float32 {:.3e} (scorer {:.3e})",
                model.key,
                effect / n,
                scorer_effect / n
            );
            if label != "fp32" {
                assert!(
                    (effect - scorer_effect).abs() <= 0.05 * scorer_effect,
                    "{} {label}: rounding effect {effect} vs the scorer's {scorer_effect}",
                    model.key
                );
            }
        }
    }
}
