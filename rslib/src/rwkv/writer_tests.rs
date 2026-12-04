// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The shared-bottleneck write-back (`writer.rs`; suggested by Logic, Anki
//! RWKV Discord) on the six-layer Tiny + shared writer screen model (SM199
//! arm c, seed 2025; `testdata/sm199c25/weights.int8.bin`, trunk and writer
//! at int8 weights, the scorer's w8). Small engine only.
//!
//! Fixture `sm199c25-writer-vectors.json.gz` (SYNTHETIC users 900001 and
//! 900002 of the training repository's `synthetic_testvector_users.py`,
//! first 250 reviews each; no dataset row): the held-out scorer's CPU
//! emulation of its GPU path with the writer run as the true online
//! recurrence (`PicardShared.online`, each answer's write computed from its
//! own settled h), per row `<format>_online` = [p_imm, 4 rating
//! probabilities] for the float32 state (`fp32`), REF (`ref`, `w8+s8hx8`) and
//! the shipped Tiny format T24 (`t24`, `w8+lr2.16.4q8x8`), and the scorer's
//! Picard passes K = 3 and K = 8 (`<format>_3`, `<format>_8`) for comparison.

use std::collections::HashMap;
use std::io::Read;

use super::*;

#[derive(serde::Deserialize)]
struct Row {
    features: Vec<f32>,
    ids: [i64; 5],
    skip: bool,
    /// (label_y, has_label, is_query).
    label: [f32; 3],
    #[serde(flatten)]
    outputs: HashMap<String, serde_json::Value>,
}

#[derive(serde::Deserialize)]
struct User {
    name: String,
    rows: Vec<Row>,
}

fn weights_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("src/rwkv/testdata/sm199c25/weights.int8.bin")
}

fn fixture() -> Vec<User> {
    let bytes: &[u8] = include_bytes!("testdata/sm199c25-writer-vectors.json.gz");
    let mut data = Vec::new();
    flate2::read::GzDecoder::new(bytes)
        .read_to_end(&mut data)
        .unwrap();
    serde_json::from_slice(&data).unwrap()
}

fn output(row: &Row, key: &str) -> Vec<f32> {
    serde_json::from_value(row.outputs[key].clone()).unwrap()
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

const FORMATS: [(&str, StatePrecision); 3] = [
    ("fp32", StatePrecision::F32),
    ("ref", StatePrecision::CompactCardsInt8),
    ("t24", StatePrecision::CompactLowRank(RankSchedule::DEFAULT)),
];

fn load(precision: StatePrecision) -> SrsModel {
    let mut model = SrsModel::load(&weights_path()).unwrap();
    model.leak_free_inputs = true;
    let (card, note) = precision.module_precisions();
    model.modules[0].precision = card;
    model.modules[2].precision = note;
    model
}

/// The screen model loads its writer (three streams, h_sup after user:0,
/// 18,424 parameters) and the six-layer plan; the bundled next-family Tiny
/// has none.
#[test]
fn rwkv_shared_writer_loads_and_old_models_have_none() {
    if !SMALL_MODEL {
        return;
    }
    let model = SrsModel::load(&weights_path()).unwrap();
    assert_eq!(model.layer_plan, SIX_LAYER_PLAN);
    let writer = model
        .writer
        .as_ref()
        .expect("the screen model has a writer");
    assert_eq!(writer.source, (4, 0));
    assert_eq!(
        writer
            .streams
            .iter()
            .map(|stream| stream.module_id)
            .collect::<Vec<_>>(),
        [0, 1, 2]
    );
    assert_eq!(writer.parameters(), 18_424);
    let old = SrsModel::load(
        &PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../qt/aqt/rwkv_inference/sm189tio/weights.f32.bin"),
    )
    .unwrap();
    assert!(old.writer.is_none());
}

/// Per format, the runtime's one-row-at-a-time replay against the online
/// reference: every output within 2e-5 at the float32 state; at REF and
/// T24 (where a rounding step can flip on a last-bit difference) each
/// user's instant LogLoss within 3e-4 of the reference's (mean within
/// 1e-4), the outputs' mean distance from the reference below 1e-3, as the
/// next family's state rule. Prints the per-review differences and the
/// Picard passes' (K = 3, 8) distance from the online reference.
#[test]
fn rwkv_shared_writer_matches_the_online_reference() {
    if !SMALL_MODEL {
        return;
    }
    let users = fixture();
    for (format, precision) in FORMATS {
        let model = load(precision);
        let (mut count, mut maximum, mut total) = (0usize, 0.0_f32, 0.0_f64);
        let mut picard = [(0.0_f32, 0.0_f64); 2];
        let mut differences = Vec::new();
        for user in &users {
            let mut states = ReviewStateMaps::default();
            let mut labelled = Vec::new();
            for (index, row) in user.rows.iter().enumerate() {
                let input = input(row);
                let heads = model.review(&row.features, states.state_ref(&input));
                let mut actual = vec![heads.retrievability.clamp(1e-5, 1.0 - 1e-5)];
                actual.extend(heads.button_probabilities);
                let expected = output(row, &format!("{format}_online"));
                for (head, (&a, &b)) in actual.iter().zip(&expected).enumerate() {
                    let error = (a - b).abs();
                    if format == "fp32" {
                        assert!(
                            error <= 2e-5,
                            "{format} {} row {index} head {head}: {a} != {b}",
                            user.name
                        );
                    }
                    count += 1;
                    maximum = maximum.max(error);
                    total += f64::from(error);
                }
                for (slot, k) in ["3", "8"].iter().enumerate() {
                    for (&a, &b) in output(row, &format!("{format}_{k}")).iter().zip(&expected) {
                        picard[slot].0 = picard[slot].0.max((a - b).abs());
                        picard[slot].1 += f64::from((a - b).abs());
                    }
                }
                if row.label[1] > 0.0 && row.label[2] > 0.0 {
                    labelled.push((row.label[0], actual[0], expected[0]));
                }
                if !row.skip {
                    states.store(&input, heads.next_state);
                }
            }
            assert!(!labelled.is_empty());
            let log_loss = |pick: fn(&(f32, f32, f32)) -> f32| {
                labelled
                    .iter()
                    .map(|row| {
                        let (y, p) = (
                            f64::from(row.0),
                            f64::from(pick(row)).clamp(1e-7, 1.0 - 1e-7),
                        );
                        -(y * p.ln() + (1.0 - y) * (1.0 - p).ln())
                    })
                    .sum::<f64>()
                    / labelled.len() as f64
            };
            differences.push(log_loss(|row| row.1) - log_loss(|row| row.2));
        }
        let n = count as f64;
        let worst = differences.iter().fold(0.0_f64, |m, d| m.max(d.abs()));
        let mean = differences.iter().sum::<f64>() / differences.len() as f64;
        println!(
            "shared writer {format}: {count} outputs, runtime vs online reference max {maximum:.3e} \
             mean {:.3e}; instant LogLoss runtime minus reference max abs {worst:.2e}, mean \
             {mean:+.2e}; reference Picard K=3 vs online max {:.3e} mean {:.3e}, K=8 max {:.3e} \
             mean {:.3e}",
            total / n,
            picard[0].0,
            picard[0].1 / n,
            picard[1].0,
            picard[1].1 / n,
        );
        assert!(
            worst <= 3e-4 && mean.abs() <= 1e-4,
            "{format}: {differences:?}"
        );
        assert!(total / n <= 1e-3, "{format}: mean distance {}", total / n);
    }
}

/// The replay (the bulk entry point: `writer_replay.rs` for state-only
/// replays, on one thread and pipelined on several; `writer::replay` with
/// the query lane) gives the per-review path's states, curves and
/// predictions bit for bit, at every format, in one call and in chunks.
#[test]
fn rwkv_shared_writer_replay_matches_per_review_path() {
    if !SMALL_MODEL {
        return;
    }
    let reviews = writer_parity_reviews(400);
    for (threads, (format, precision)) in [1, 4]
        .into_iter()
        .flat_map(|threads| FORMATS.into_iter().map(move |format| (threads, format)))
    {
        let pool = rayon::ThreadPoolBuilder::new()
            .num_threads(threads)
            .build()
            .unwrap();
        pool.install(|| {
            for record_predictions in [false, true] {
                let load = || {
                    RwkvInference::load_with_precision(weights_path(), 0.9, 36_500, precision)
                        .unwrap()
                        .with_leak_free_inputs()
                        .unwrap()
                };
                let mut sequential = load();
                let expected = sequential
                    .warm_up_reviews_sequential(reviews.clone(), record_predictions)
                    .unwrap();
                let mut bulk = load();
                let actual = bulk
                    .warm_up_reviews(reviews.clone(), record_predictions)
                    .unwrap();
                let mut chunked = load();
                let mut chunked_predictions = Vec::new();
                for (start, chunk) in [(0, &reviews[..150]), (150, &reviews[150..])] {
                    chunked_predictions.extend(
                        chunked
                            .warm_up_reviews(chunk.to_vec(), record_predictions)
                            .unwrap()
                            .into_iter()
                            .map(|(index, value)| (index + start, value)),
                    );
                }
                for (label, other, predictions) in [
                    ("bulk", &bulk, &actual),
                    ("chunked", &chunked, &chunked_predictions),
                ] {
                    assert_eq!(
                        snapshot_bytes(&sequential),
                        snapshot_bytes(other),
                        "{format} {label} record={record_predictions}: states diverged"
                    );
                    assert_eq!(
                        curve_bytes(&sequential),
                        curve_bytes(other),
                        "{format} {label}: curves diverged"
                    );
                    assert_eq!(expected.len(), predictions.len());
                    for (&(i, a), &(j, b)) in expected.iter().zip(predictions.iter()) {
                        assert_eq!(i, j);
                        assert!(
                            (a - b).abs() <= 1e-5,
                            "{format} {label} review {i}: {a} != {b}"
                        );
                    }
                }
            }
        });
    }
}

/// The workload simulation's background replay
/// (`bulk::replay_simulation_background`) advances its private states as
/// the per-review path does, bit for bit, on one thread and on several.
#[test]
fn rwkv_shared_writer_simulation_replay_matches_per_review_path() {
    if !SMALL_MODEL {
        return;
    }
    let inputs: Vec<ReviewInput> = writer_parity_reviews(300)
        .into_iter()
        .filter(|input| input.ease.is_some())
        .collect();
    let precision = FORMATS[2].1;
    let load = || {
        RwkvInference::load_with_precision(weights_path(), 0.9, 36_500, precision)
            .unwrap()
            .with_leak_free_inputs()
            .unwrap()
    };
    let mut reference = load();
    let mut expected = ReviewStateMaps::default();
    for input in &inputs {
        let features = reference.features.features_for(input);
        reference.features.store_review(input);
        let heads = reference.model.review(&features, expected.state_ref(input));
        expected.store(input, heads.next_state);
    }
    let bytes = |states: &ReviewStateMaps| {
        let mut out: Vec<(i64, Vec<u8>)> = serialize_state_map(&states.card);
        out.extend(serialize_state_map(&states.note));
        out.extend(serialize_state_map(&states.deck));
        out.sort();
        (out, states.global.as_ref().map(serialize_module_state))
    };
    for threads in [1, 4] {
        let pool = rayon::ThreadPoolBuilder::new()
            .num_threads(threads)
            .build()
            .unwrap();
        let mut inference = load();
        let mut actual = ReviewStateMaps::default();
        pool.install(|| {
            bulk::replay_simulation_background(&mut inference, &mut actual, &inputs).unwrap()
        });
        assert_eq!(bytes(&expected), bytes(&actual), "{threads} threads");
    }
}

/// Answers over 60 cards on 30 notes in 3 decks and 2 presets, with
/// repeated cards close together (learning steps), skipped queries and a
/// few missing note / deck / preset ids.
fn writer_parity_reviews(count: usize) -> Vec<ReviewInput> {
    let mut state = 0x2545_f491_4f6c_dd1d_u64;
    let mut next = move || {
        state = state
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        (state >> 33) as i64
    };
    let mut clock = 1_700_000_000_000_i64;
    let mut last_card = 0;
    (0..count)
        .map(|index| {
            let card_id = if index % 5 == 1 {
                last_card
            } else {
                100 + next().rem_euclid(60)
            };
            last_card = card_id;
            clock += 2_000 + next().rem_euclid(600_000);
            ReviewInput {
                card_id,
                note_id: (index % 41 != 3).then_some(1000 + card_id / 2),
                deck_id: (index % 43 != 5).then_some(2000 + card_id % 3),
                preset_id: (index % 47 != 7).then_some(3000 + card_id % 2),
                is_query: false,
                ease: (index % 19 != 11).then_some((next().rem_euclid(4) + 1) as u8),
                duration_millis: Some(1500 + next().rem_euclid(20_000)),
                card_type: Some(next().rem_euclid(3)),
                day_offset: Some(7300 + (index as i64) / 7),
                current_elapsed_days: Some(next().rem_euclid(45) - 1),
                current_elapsed_seconds: Some(next().rem_euclid(45 * 86_400) - 1),
                target_retentions: [Some(0.9); 4],
                enforce_grade_order: true,
                show_millis: Some(clock),
            }
        })
        .collect()
}

type StateBytes = [Vec<(i64, Vec<u8>)>; 4];

fn snapshot_bytes(inference: &RwkvInference) -> (StateBytes, Option<Vec<u8>>) {
    let snapshot = inference.warm_up_snapshot();
    let sorted = |mut states: Vec<(i64, Vec<u8>)>| {
        states.sort();
        states
    };
    (
        [
            sorted(snapshot.card_states),
            sorted(snapshot.note_states),
            sorted(snapshot.deck_states),
            sorted(snapshot.preset_states),
        ],
        snapshot.global_state,
    )
}

fn curve_bytes(inference: &RwkvInference) -> Vec<(i64, Vec<u8>)> {
    let mut curves: Vec<_> = inference
        .curves
        .iter()
        .map(|(id, curve)| {
            let mut bytes = Vec::new();
            curve.write_cache_state(&mut bytes);
            (*id, bytes)
        })
        .collect();
    curves.sort();
    curves
}

/// Profile of the state-only replay (ignored; `--ignored --nocapture`):
/// the warm-up profile buckets for the writer model and the same trunk
/// without it, `ANKI_RWKV_WRITER_PROFILE_ROWS` answers (default 32,000).
#[test]
#[ignore]
fn rwkv_shared_writer_replay_profile() {
    if !SMALL_MODEL {
        return;
    }
    let rows = std::env::var("ANKI_RWKV_WRITER_PROFILE_ROWS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(32_000);
    let reviews = writer_parity_reviews(rows);
    for precision in [StatePrecision::F32, FORMATS[2].1] {
        let mut inference =
            RwkvInference::load_with_precision(weights_path(), 0.9, 36_500, precision).unwrap();
        let started = std::time::Instant::now();
        start_rwkv_warmup_profile();
        inference.warm_up_reviews(reviews.clone(), false).unwrap();
        let profile = stop_rwkv_warmup_profile();
        println!(
            "{precision:?}: {:.1} ms",
            started.elapsed().as_secs_f64() * 1e3
        );
        for (name, calls, nanos) in profile {
            if calls > 0 {
                println!("  {name}: {calls} calls, {:.1} ms", nanos as f64 / 1e6);
            }
        }
    }
}

/// Per-row cost of each step and of the writer (ignored; `--ignored
/// --nocapture`): the per-review layer code on one row, many times.
#[test]
#[ignore]
fn rwkv_shared_writer_step_costs() {
    if !SMALL_MODEL {
        return;
    }
    let model = SrsModel::load(&weights_path()).unwrap();
    let x: Vec<f32> = (0..D_MODEL)
        .map(|i| ((i * 7919) % 13) as f32 / 13.0 - 0.5)
        .collect();
    let iterations = 20_000;
    let mut state = None;
    for &(module_id, layer_id) in model.layer_plan.steps {
        let layer = &model.modules[module_id].layers[layer_id];
        let v0 = vec![0.1_f32; D_MODEL];
        let started = std::time::Instant::now();
        for _ in 0..iterations {
            let (_, _, next) = layer.run(
                &x,
                if layer_id == 0 { &[] } else { &v0 },
                state.as_ref(),
                StatePrecision::F32,
            );
            state = Some(next);
        }
        let time = started.elapsed().as_secs_f64() * 1e6 / iterations as f64;
        let mixer = &layer.time_mixer;
        let started = std::time::Instant::now();
        for _ in 0..iterations {
            let xn = mixer.layer_norm.apply(&x);
            std::hint::black_box(mixer.mix_parts(&xn, &x, &v0));
        }
        let parts = started.elapsed().as_secs_f64() * 1e6 / iterations as f64;
        println!("step ({module_id}, {layer_id}): {time:.2} us per row, projections {parts:.2} us");
        state = None;
    }
    let writer = model.writer.as_ref().unwrap();
    let started = std::time::Instant::now();
    for _ in 0..iterations {
        std::hint::black_box(writer.compute(&x, &[&x, &x, &x]));
    }
    println!(
        "writer: {:.2} us per row",
        started.elapsed().as_secs_f64() * 1e6 / iterations as f64
    );
    let mut matrix = vec![0.01_f32; HEADS * HEAD_SIZE * HEAD_SIZE];
    let write = writer.compute(&x, &[&x, &x, &x]).remove(0);
    let started = std::time::Instant::now();
    for _ in 0..iterations {
        writer::apply_write(&mut matrix, &write);
    }
    println!(
        "one write: {:.3} us",
        started.elapsed().as_secs_f64() * 1e6 / iterations as f64
    );
}

/// Runtime predictions for rows dumped by the training repository's
/// `make_writer_vectors.py` (ignored; local real-user files never enter the
/// repository): every `user_*.json.gz` in `ANKI_RWKV_WRITER_DUMP_DIR` gets
/// `user_*.rust-<format>.json`, the instant recall per row, at the format
/// `ANKI_RWKV_WRITER_DUMP_FORMAT` (fp32, ref or t24; default ref).
#[test]
#[ignore]
fn rwkv_shared_writer_dump_predictions() {
    if !SMALL_MODEL {
        return;
    }
    let dir = PathBuf::from(std::env::var("ANKI_RWKV_WRITER_DUMP_DIR").unwrap());
    let format = std::env::var("ANKI_RWKV_WRITER_DUMP_FORMAT").unwrap_or("ref".into());
    let precision = FORMATS
        .iter()
        .find(|(label, _)| *label == format)
        .unwrap()
        .1;
    let model = load(precision);
    for entry in fs::read_dir(&dir).unwrap() {
        let path = entry.unwrap().path();
        let name = path.file_name().unwrap().to_string_lossy().to_string();
        let Some(stem) = name.strip_suffix(".json.gz") else {
            continue;
        };
        let mut data = Vec::new();
        flate2::read::GzDecoder::new(fs::File::open(&path).unwrap())
            .read_to_end(&mut data)
            .unwrap();
        let users: Vec<User> = serde_json::from_slice(&data).unwrap();
        let mut states = ReviewStateMaps::default();
        let mut out = Vec::new();
        for row in &users[0].rows {
            let input = input(row);
            let heads = model.review(&row.features, states.state_ref(&input));
            out.push(heads.retrievability);
            if !row.skip {
                states.store(&input, heads.next_state);
            }
        }
        fs::write(
            dir.join(format!("{stem}.rust-{format}.json")),
            serde_json::to_vec(&out).unwrap(),
        )
        .unwrap();
        println!("{stem}: {} rows", out.len());
    }
}
