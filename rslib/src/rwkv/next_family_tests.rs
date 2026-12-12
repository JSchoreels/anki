// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The next family (D-1203-03, D-1203-05): models trained with the six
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
//! - `<key>-time-vectors.json.gz`: the answer-time head (SM200) of each model
//!   at the rows of `<key>-vectors.json.gz` with a time label (not a card's
//!   first review, duration > 0; same-day reviews included): the 26 history
//!   features, the PyTorch head logits (float32 trunk + float32 head; int8 =
//!   the int8 trunk + int8 head for Small and Tiny, the float32 trunk + int8
//!   head for Big, which ships float32 weights only) and the revlog prefix the
//!   history features come from.

use std::io::Read;

use super::*;
use crate::rwkv::AnswerTimeHistory;
use crate::rwkv::ModelKind;
use crate::rwkv::ANSWER_TIME_BINS;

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

const MODELS: [Model; 11] = [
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
    // The labels-only Instant-Only models (D-1206-01, D-1206-02): the
    // next family's Tiny (until 2026-12-12) and Small Instant-Only models
    // since 2026-12-06.
    Model {
        key: "sm204tio",
        kind: ModelKind::Sm204Tio,
        big: false,
        shipped: Q8,
    },
    Model {
        key: "sm205sio",
        kind: ModelKind::Sm205Sio,
        big: false,
        shipped: Q6,
    },
    // The SM209 Tiny two-head (D-1209-03, D-1210-01): the next family's Tiny
    // two-head model from 2026-12-10 to 2026-12-12.
    Model {
        key: "sm209tth",
        kind: ModelKind::Sm209Tth,
        big: false,
        shipped: Q8,
    },
    // The recall-weighted Tiny pair (SM217 seed 2026, exported by SM219):
    // the next family's Tiny two-head and Instant-Only models since
    // 2026-12-12.
    Model {
        key: "sm217tth",
        kind: ModelKind::Sm217Tth,
        big: false,
        shipped: Q8,
    },
    Model {
        key: "sm217tio",
        kind: ModelKind::Sm217Tio,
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
        ("sm204tio", "vectors") => include_bytes!("testdata/sm204tio-vectors.json.gz"),
        ("sm205sio", "vectors") => include_bytes!("testdata/sm205sio-vectors.json.gz"),
        ("sm209tth", "vectors") => include_bytes!("testdata/sm209tth-vectors.json.gz"),
        ("sm217tth", "vectors") => include_bytes!("testdata/sm217tth-vectors.json.gz"),
        ("sm217tio", "vectors") => include_bytes!("testdata/sm217tio-vectors.json.gz"),
        ("sm187", "lowrank") => include_bytes!("testdata/sm187-lowrank-vectors.json.gz"),
        ("sm188", "lowrank") => include_bytes!("testdata/sm188-lowrank-vectors.json.gz"),
        ("sm195th", "lowrank") => include_bytes!("testdata/sm195th-lowrank-vectors.json.gz"),
        ("sm197sio", "lowrank") => include_bytes!("testdata/sm197sio-lowrank-vectors.json.gz"),
        ("sm197tth", "lowrank") => include_bytes!("testdata/sm197tth-lowrank-vectors.json.gz"),
        ("sm189tio", "lowrank") => include_bytes!("testdata/sm189tio-lowrank-vectors.json.gz"),
        ("sm204tio", "lowrank") => include_bytes!("testdata/sm204tio-lowrank-vectors.json.gz"),
        ("sm205sio", "lowrank") => include_bytes!("testdata/sm205sio-lowrank-vectors.json.gz"),
        ("sm209tth", "lowrank") => include_bytes!("testdata/sm209tth-lowrank-vectors.json.gz"),
        ("sm217tth", "lowrank") => include_bytes!("testdata/sm217tth-lowrank-vectors.json.gz"),
        ("sm217tio", "lowrank") => include_bytes!("testdata/sm217tio-lowrank-vectors.json.gz"),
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

/// Instant recall, the four buttons, then the curve at the row's time and
/// the sweep times from `curve` (`predict_curve`, or for Big the curve its
/// fixture holds: `predict_scored_curve` / `predict_base_curve`).
fn outputs(
    heads: &ReviewHeads,
    elapsed: f32,
    sweep: &[f32],
    curve: fn(&ReviewCurve, f32) -> f32,
) -> Vec<f32> {
    let mut out = vec![heads.retrievability.clamp(1e-5, 1.0 - 1e-5)];
    out.extend(heads.button_probabilities);
    out.push(curve(&heads.curve, elapsed));
    out.extend(sweep.iter().map(|&elapsed| curve(&heads.curve, elapsed)));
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
            matches!(
                model.key,
                "sm188" | "sm197sio" | "sm189tio" | "sm204tio" | "sm205sio" | "sm217tio"
            ),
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
/// fixtures' curve columns come from the NumPy reference: the residual curve
/// the scorer reports (`predict_scored_curve`, all seven columns). The app
/// curve (`predict_curve`) is that curve at or below 1 day, and at most that
/// curve above it (the monotone rule; the rule itself is checked against
/// `app_curve.py` by the engine's `big_app_curve_*` tests).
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
            let curve = if model.big {
                predict_scored_curve
            } else {
                predict_curve
            };
            let mut maximum = 0.0_f32;
            for user in &vectors {
                let mut states = ReviewStateMaps::default();
                for (index, row) in user.rows.iter().enumerate() {
                    let input = input(row);
                    let heads = loaded.review(&row.features, states.state_ref(&input));
                    let actual = outputs(&heads, row.elapsed, &user.sweep, curve);
                    if model.big {
                        let times = std::iter::once(row.elapsed).chain(user.sweep.iter().copied());
                        for (seconds, &scored) in times.zip(&actual[5..]) {
                            let app = predict_curve(&heads.curve, seconds);
                            if seconds <= 86_400.0 {
                                assert_eq!(app, scored, "{} row {index} t {seconds}", model.key);
                            } else {
                                assert!(app <= scored, "{} row {index} t {seconds}", model.key);
                            }
                        }
                    }
                    let expected = if format == "f32" {
                        &row.fp32
                    } else {
                        &row.int8
                    };
                    assert_eq!(actual.len(), expected.len());
                    for (head, (&a, &b)) in actual.iter().zip(expected).enumerate() {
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
/// 3e-4 of the scorer's, the mean signed difference at most 1e-4 above the
/// scorer's, and the rounding's effect (the mean distance from the float32
/// state) within 5% of the scorer's. The profile default (`compact_lowrank`,
/// factor width by size) resolves to that shipped format for each model.
///
/// The mean bound is one-sided here: with two synthetic users the mean is
/// close to a per-user value, and platform kernels (macOS `matmul`, aarch64
/// query kernels) move a q6 factor code now and then, so the runtime can beat
/// the scorer by more than 1e-4 (`sm187` t24_q6 instant on macOS arm64:
/// -1.12e-4). A runtime worse than the scorer still fails at 1e-4, and the
/// per-user 3e-4 bound stays symmetric.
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
                    // Big: these scorer rows hold the mixture alone (the Big
                    // app curve before 2026-12-09)
                    let curve = if model.big {
                        predict_base_curve
                    } else {
                        predict_curve
                    };
                    let actual = outputs(&heads, row.elapsed, &user.sweep, curve);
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
                    worst <= 3e-4 && mean <= 1e-4,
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

#[derive(serde::Deserialize)]
struct AnswerTimeVectors {
    /// The row of `<key>-vectors.json.gz` each time row is.
    rows: Vec<usize>,
    review_th: Vec<usize>,
    explicit: Vec<Vec<f32>>,
    fp32: Vec<Vec<f32>>,
    int8: Vec<Vec<f32>>,
    /// card id, grade, duration ms, elapsed days of each review
    revlog: [Vec<i64>; 4],
}

#[derive(serde::Deserialize)]
struct AnswerTimeUser {
    name: String,
    time: AnswerTimeVectors,
}

fn answer_time_fixture(key: &str) -> Vec<AnswerTimeUser> {
    let bytes: &[u8] = match key {
        "sm187" => include_bytes!("testdata/sm187-time-vectors.json.gz"),
        "sm188" => include_bytes!("testdata/sm188-time-vectors.json.gz"),
        "sm195th" => include_bytes!("testdata/sm195th-time-vectors.json.gz"),
        "sm197sio" => include_bytes!("testdata/sm197sio-time-vectors.json.gz"),
        "sm197tth" => include_bytes!("testdata/sm197tth-time-vectors.json.gz"),
        "sm189tio" => include_bytes!("testdata/sm189tio-time-vectors.json.gz"),
        "sm204tio" => include_bytes!("testdata/sm204tio-time-vectors.json.gz"),
        "sm205sio" => include_bytes!("testdata/sm205sio-time-vectors.json.gz"),
        "sm209tth" => include_bytes!("testdata/sm209tth-time-vectors.json.gz"),
        "sm217tth" => include_bytes!("testdata/sm217tth-time-vectors.json.gz"),
        "sm217tio" => include_bytes!("testdata/sm217tio-time-vectors.json.gz"),
        _ => unreachable!(),
    };
    let mut data = Vec::new();
    flate2::read::GzDecoder::new(bytes)
        .read_to_end(&mut data)
        .unwrap();
    serde_json::from_slice(&data).unwrap()
}

fn package_dir(model: &Model) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../qt/aqt/rwkv_inference")
        .join(model.key)
}

fn grade_softmax(logits: &[f32]) -> Vec<f64> {
    (0..logits.len() / ANSWER_TIME_BINS)
        .map(|grade| &logits[grade * ANSWER_TIME_BINS..(grade + 1) * ANSWER_TIME_BINS])
        .flat_map(|grade| {
            let max = grade.iter().copied().fold(f32::NEG_INFINITY, f32::max) as f64;
            let exp: Vec<f64> = grade.iter().map(|&v| (v as f64 - max).exp()).collect();
            let sum: f64 = exp.iter().sum();
            exp.into_iter().map(move |v| v / sum)
        })
        .collect()
}

/// Every next-family model has its answer-time head (SM200) beside its
/// weights, format 2 (same-day queries answered), as wide as its layer plan
/// gives (six-layer Tiny 346, Small 474, Big 1,306), and the engine loads it
/// with the model (so Card Info, recall within S seconds and the rolling
/// recalibration run for these models as for the 2026-11-28 heads).
#[test]
fn rwkv_next_family_answer_time_heads_load_beside_the_weights() {
    for model in this_engine() {
        let dir = package_dir(model);
        let formats: &[&str] = if model.big {
            &["f32"]
        } else {
            &["f32", "int8"]
        };
        for format in formats {
            let weights = dir.join(format!("weights.{format}.bin"));
            let inputs = answer_time_inputs(load(model, format).layer_plan);
            let expected = match model.key {
                "sm197tth" | "sm189tio" | "sm204tio" | "sm209tth" | "sm217tth" | "sm217tio" => 346,
                "sm195th" | "sm197sio" | "sm205sio" => 474,
                _ => 1306,
            };
            assert_eq!(inputs, expected, "{}", model.key);
            let head = AnswerTimeHead::load_beside(&weights, inputs)
                .unwrap()
                .unwrap_or_else(|| panic!("{} {format}: no answer-time head", model.key));
            assert_eq!(head.inputs, inputs, "{} {format}", model.key);
            assert!(head.same_day, "{} {format}", model.key);
            let engine = RwkvInference::load(weights, 0.9, 36_500).unwrap();
            assert!(engine.has_answer_time_head(), "{} {format}", model.key);
            assert!(engine.session_inputs(), "{} {format}", model.key);
        }
    }
}

/// The 26 history features recomputed from each synthetic user's revlog equal
/// the Python reference's at every published query, same-day ones included.
#[test]
fn rwkv_next_family_answer_time_history_matches_published_features() {
    for model in this_engine() {
        let mut maximum = 0.0_f32;
        for user in answer_time_fixture(model.key) {
            let [cards, grades, durations, elapsed] = &user.time.revlog;
            let wanted: HashMap<usize, usize> = user
                .time
                .review_th
                .iter()
                .enumerate()
                .map(|(index, &review_th)| (review_th, index))
                .collect();
            let mut history = AnswerTimeHistory::new();
            let mut checked = 0;
            for review in 0..cards.len() {
                if let Some(&index) = wanted.get(&(review + 1)) {
                    let actual = history.features(cards[review], elapsed[review]);
                    for (feature, (&a, &b)) in
                        actual.iter().zip(&user.time.explicit[index]).enumerate()
                    {
                        maximum = maximum.max((a - b).abs());
                        assert!(
                            (a - b).abs() <= 1e-6,
                            "{} {} review {} feature {feature}: {a} != {b}",
                            model.key,
                            user.name,
                            review + 1
                        );
                    }
                    checked += 1;
                }
                history.push(cards[review], grades[review], durations[review]);
            }
            assert_eq!(checked, user.time.rows.len(), "{} {}", model.key, user.name);
        }
        println!(
            "{} answer-time history features: maximum absolute error {maximum}",
            model.key
        );
    }
}

/// The engine's answer-time inputs (the frozen trunk on the 98 published
/// inputs, session inputs included) and the head reproduce the PyTorch head's
/// grade-bin probabilities within 1e-5 at every time row, for both head
/// formats (int8 = the int8 trunk + int8 head for Small and Tiny, the float32
/// trunk + int8 head for Big), and the head's trunk pass gives the grade
/// path's button probabilities bit for bit.
#[test]
fn rwkv_next_family_answer_time_head_matches_published_vectors() {
    for model in this_engine() {
        let vectors = fixture(model.key, "vectors");
        let times = answer_time_fixture(model.key);
        for format in ["f32", "int8"] {
            let loaded = load(model, if model.big { "f32" } else { format });
            let head =
                AnswerTimeHead::load(&package_dir(model).join(format!("time_head.{format}.bin")))
                    .unwrap();
            assert_eq!(head.inputs, answer_time_inputs(loaded.layer_plan));
            let (mut maximum, mut logit_maximum, mut checked) = (0.0_f64, 0.0_f32, 0);
            for user in &times {
                let rows = &vectors
                    .iter()
                    .find(|other| other.name == user.name)
                    .unwrap()
                    .rows;
                let time_rows: HashMap<usize, usize> = user
                    .time
                    .rows
                    .iter()
                    .enumerate()
                    .map(|(index, &row)| (row, index))
                    .collect();
                assert!(time_rows
                    .keys()
                    .all(|&row| row < rows.len() && rows[row].skip));
                let mut states = ReviewStateMaps::default();
                for (index, row) in rows.iter().enumerate() {
                    let input = input(row);
                    let heads = loaded.review(&row.features, states.state_ref(&input));
                    if let Some(&time) = time_rows.get(&index) {
                        let (frozen, buttons) =
                            loaded.answer_time_inputs(&row.features, states.state_ref(&input));
                        assert_eq!(
                            buttons, heads.button_probabilities,
                            "{} {} row {index}",
                            model.key, user.name
                        );
                        let logits = head.logits(&frozen, &user.time.explicit[time]);
                        let expected = if format == "f32" {
                            &user.time.fp32[time]
                        } else {
                            &user.time.int8[time]
                        };
                        assert_eq!(logits.len(), 4 * ANSWER_TIME_BINS);
                        for (&a, &b) in logits.iter().zip(expected) {
                            logit_maximum = logit_maximum.max((a - b).abs());
                        }
                        for (bin, (a, b)) in grade_softmax(&logits)
                            .into_iter()
                            .zip(grade_softmax(expected))
                            .enumerate()
                        {
                            maximum = maximum.max((a - b).abs());
                            assert!(
                                (a - b).abs() <= 1e-5,
                                "{} {format} {} row {index} bin {bin}: {a} != {b}",
                                model.key,
                                user.name
                            );
                        }
                        checked += 1;
                    }
                    if !row.skip {
                        states.store(&input, heads.next_state);
                    }
                }
            }
            assert_eq!(
                checked,
                times.iter().map(|user| user.time.rows.len()).sum::<usize>(),
                "{} {format}",
                model.key
            );
            assert!(checked > 0);
            println!(
                "{} {format} answer-time head: {checked} queries, maximum absolute bin probability error {maximum:.2e}, logit error {logit_maximum:.2e}",
                model.key
            );
        }
    }
}
