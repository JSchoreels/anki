// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The session inputs (SM179) in the primary engine's feature builder and
//! model, on the synthetic parity vectors of `session_inputs.rs` (no dataset
//! row): the training code's values at input indices 24..30, every other
//! input unchanged, the first layer's width as the model's switch, and the
//! released models untouched.

use std::collections::HashMap;
use std::io::Read;
use std::path::PathBuf;

use super::architecture::MODEL_PATH;
use super::session_inputs::SESSION_FEATURES;
use super::session_inputs::SESSION_FEATURE_OFFSET;
use super::*;

#[derive(serde::Deserialize)]
struct Vectors {
    users: Vec<User>,
}

#[derive(serde::Deserialize)]
struct User {
    name: String,
    /// card id, show ms, duration ms, rating
    reviews: Vec<(i64, i64, i64, u8)>,
    z: Vec<[f64; SESSION_FEATURES]>,
}

fn vectors() -> Vectors {
    let mut data = Vec::new();
    flate2::read::GzDecoder::new(&include_bytes!("testdata/session-inputs-vectors.json.gz")[..])
        .read_to_end(&mut data)
        .unwrap();
    serde_json::from_slice(&data).unwrap()
}

const DAY_MILLIS: i64 = 86_400_000;

/// Answered review inputs of a synthetic history, as the fork builds them:
/// intervals from the card's previous show, day from the show time.
fn history(reviews: &[(i64, i64, i64, u8)]) -> Vec<ReviewInput> {
    let mut previous_show = HashMap::new();
    reviews
        .iter()
        .map(|&(card_id, show, duration, rating)| {
            let previous = previous_show.insert(card_id, show);
            let day = show.div_euclid(DAY_MILLIS);
            ReviewInput {
                card_id,
                note_id: Some(card_id / 2 + 1),
                deck_id: Some(1 + card_id % 3),
                preset_id: Some(1),
                is_query: false,
                ease: Some(rating),
                duration_millis: Some(duration),
                card_type: Some(if previous.is_some() { 2 } else { 0 }),
                day_offset: Some(day),
                current_elapsed_days: Some(
                    previous.map_or(-1, |previous| day - previous.div_euclid(DAY_MILLIS)),
                ),
                current_elapsed_seconds: Some(
                    previous.map_or(-1, |previous| ((show - previous) / 1000).max(0)),
                ),
                target_retentions: [Some(0.9); 4],
                enforce_grade_order: true,
                show_millis: Some(show),
            }
        })
        .collect()
}

fn query_of(input: &ReviewInput) -> ReviewInput {
    let mut query = input.clone();
    query.is_query = true;
    query.ease = None;
    query.duration_millis = None;
    query
}

/// The feature builder with session inputs against the training code (to
/// 1e-6) and against the builder without them (every other input bit for
/// bit), on query and update rows, through snapshots (what-if answers that
/// are undone) and a runtime-cache round trip.
#[test]
fn rwkv_session_feature_builder_matches_training_code() {
    let mut rows = 0;
    let mut maximum = 0.0_f64;
    for user in vectors().users {
        let inputs = history(&user.reviews);
        let mut plain = FeatureState::default();
        let mut session = FeatureState::new(true);
        for (index, input) in inputs.iter().enumerate() {
            for row in [query_of(input), input.clone()] {
                let expected = plain.features_for(&row);
                let actual = session.features_for(&row);
                assert_eq!(expected.len(), CARD_FEATURES);
                assert_eq!(actual.len(), CARD_FEATURES + SESSION_FEATURES);
                let end = SESSION_FEATURE_OFFSET + SESSION_FEATURES;
                assert_eq!(
                    &actual[..SESSION_FEATURE_OFFSET],
                    &expected[..SESSION_FEATURE_OFFSET]
                );
                assert_eq!(&actual[end..], &expected[SESSION_FEATURE_OFFSET..]);
                for (column, (&value, &z)) in actual[SESSION_FEATURE_OFFSET..end]
                    .iter()
                    .zip(&user.z[index])
                    .enumerate()
                {
                    let error = (value as f64 - z).abs();
                    maximum = maximum.max(error);
                    assert!(
                        error <= 1e-6,
                        "{} review {index} column {column} query {}: {value} != {z}",
                        user.name,
                        row.is_query
                    );
                }
            }
            if index % 50 == 7 {
                // A what-if answer (an interval preview), then undone.
                let snapshot =
                    session.state_for_review(input.card_id, input.note_id, input.deck_id, None);
                let mut what_if = input.clone();
                what_if.ease = Some(1);
                what_if.duration_millis = Some(3_600_000);
                session.store_review(&what_if);
                session.restore_state(&snapshot);
            }
            if index % 400 == 211 {
                let mut bytes = Vec::new();
                session.write_cache_state(&mut bytes);
                let mut cursor = Cursor::new(&bytes);
                session = FeatureState::read_cache_state(&mut cursor, true).unwrap();
                cursor.expect_end().unwrap();
            }
            plain.store_review(input);
            session.store_review(input);
            rows += 1;
        }
    }
    println!("session feature builder: {rows} reviews, maximum absolute error {maximum:e}");
}

/// A query without a show time gets neutral (zero) session inputs.
#[test]
fn rwkv_session_inputs_without_show_time_are_neutral() {
    let inputs = history(&vectors().users[2].reviews);
    let mut session = FeatureState::new(true);
    for input in &inputs[..20] {
        session.store_review(input);
    }
    let mut query = query_of(&inputs[20]);
    query.show_millis = None;
    let features = session.features_for(&query);
    let end = SESSION_FEATURE_OFFSET + SESSION_FEATURES;
    assert!(features[SESSION_FEATURE_OFFSET..end]
        .iter()
        .all(|&value| value == 0.0));
}

/// The primary engine's checkpoint with six zero input columns inserted at
/// 24..30: the shape of a session model before training (the training
/// code's `sm179_prepare.py` starts from exactly this).
fn weights_with_session_columns() -> WeightMap {
    let mut weights = WeightMap::load(&model_path()).unwrap();
    let tensor = weights.tensors.get_mut("features2card.0.weight").unwrap();
    assert_eq!(tensor.shape, [HEAD_DIM, CARD_FEATURES]);
    let width = CARD_FEATURES + SESSION_FEATURES;
    let mut values = Vec::with_capacity(HEAD_DIM * width);
    for row in tensor.values.chunks_exact(CARD_FEATURES) {
        values.extend_from_slice(&row[..SESSION_FEATURE_OFFSET]);
        values.extend([0.0; SESSION_FEATURES]);
        values.extend_from_slice(&row[SESSION_FEATURE_OFFSET..]);
    }
    tensor.shape = vec![HEAD_DIM, width];
    tensor.values = values;
    weights
}

fn model_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(MODEL_PATH)
}

fn engine(weights: WeightMap) -> RwkvInference {
    RwkvInference::from_model(
        SrsModel::from_weights(weights).unwrap(),
        0.9,
        36_500,
        StatePrecision::F32,
    )
}

/// The model's width is its switch: 92 inputs run without session inputs
/// (as before), 98 with them. A session model whose session columns are
/// zero predicts exactly what its release model predicts, through the bulk
/// replay, the per-review replay and batched queries; its runtime cache
/// carries the session state and is refused by a model without it.
#[test]
fn rwkv_session_model_with_zero_columns_matches_its_release_model() {
    let release_weights = WeightMap::load(&model_path()).unwrap();
    assert_eq!(release_weights.card_features().unwrap(), CARD_FEATURES);
    let mut release = engine(release_weights);
    let mut session = engine(weights_with_session_columns());
    assert!(!release.session_inputs());
    assert!(session.session_inputs());

    let vectors = vectors();
    let user = vectors
        .users
        .iter()
        .find(|user| user.name == "interleaved-40")
        .unwrap();
    let inputs = history(&user.reviews);
    let (warm, rest) = inputs.split_at(1_000);
    // Bit for bit on x86; a tolerance for blocked matrix kernels (macOS)
    // that group the sums differently once columns are inserted.
    let mut maximum = 0.0_f32;
    let mut compared = 0;
    let mut close = |a: Vec<(usize, f32)>, b: Vec<(usize, f32)>| {
        assert_eq!(a.len(), b.len());
        assert!(!a.is_empty());
        for ((ia, va), (ib, vb)) in a.into_iter().zip(b) {
            assert_eq!(ia, ib);
            assert!((va - vb).abs() <= 1e-6, "{ia}: {va} != {vb}");
            maximum = maximum.max((va - vb).abs());
            compared += 1;
        }
    };
    close(
        release.warm_up_reviews(warm.to_vec(), true).unwrap(),
        session.warm_up_reviews(warm.to_vec(), true).unwrap(),
    );
    close(
        release
            .warm_up_reviews_sequential(rest.to_vec(), true)
            .unwrap(),
        session
            .warm_up_reviews_sequential(rest.to_vec(), true)
            .unwrap(),
    );
    let queries: Vec<_> = inputs[inputs.len() - 40..]
        .iter()
        .map(|input| {
            let mut query = query_of(input);
            query.show_millis = Some(user.reviews.last().unwrap().1 + 600_000);
            query
        })
        .collect();
    let enumerate = |values: Vec<f32>| values.into_iter().enumerate().collect::<Vec<_>>();
    close(
        enumerate(
            release
                .predict_retrievability_many_from_warm_up(queries.clone())
                .unwrap(),
        ),
        enumerate(
            session
                .predict_retrievability_many_from_warm_up(queries)
                .unwrap(),
        ),
    );

    println!("zero-column session model: {compared} predictions, maximum difference {maximum:e}");

    let release_cache = release.cache_state();
    let session_cache = session.cache_state();
    assert!(release_cache.starts_with(b"ARWKVPROCSTATE4"));
    assert!(session_cache.starts_with(b"ARWKVPROCSTATE5"));
    assert!(release.restore_cache_state(&session_cache).is_err());
    assert!(session.restore_cache_state(&release_cache).is_err());
    let before = session.features.features_for(&queries_tail(&inputs));
    session.restore_cache_state(&session_cache).unwrap();
    assert_eq!(
        session.features.features_for(&queries_tail(&inputs)),
        before
    );
}

fn queries_tail(inputs: &[ReviewInput]) -> ReviewInput {
    let mut query = query_of(inputs.last().unwrap());
    query.show_millis = query.show_millis.map(|show| show + 90_000);
    query
}

fn write_weights(weights: &WeightMap, path: &std::path::Path) {
    let mut out = b"ARWKVWEIGHTS1".to_vec();
    let mut names: Vec<_> = weights.tensors.keys().collect();
    names.sort();
    out.extend((names.len() as u32).to_le_bytes());
    for name in names {
        let tensor = &weights.tensors[name];
        out.extend((name.len() as u16).to_le_bytes());
        out.extend(name.as_bytes());
        out.push(tensor.shape.len() as u8);
        for &dim in &tensor.shape {
            out.extend((dim as u32).to_le_bytes());
        }
        for &value in &tensor.values {
            out.extend(value.to_le_bytes());
        }
    }
    std::fs::write(path, out).unwrap();
}

/// The runtime refuses weights whose width does not match the model key's
/// session-input flag; no model key of the 2026-11-28 release has session
/// inputs, and every bundled model (weights and architecture.json) has 92
/// inputs except the next family's, which have 98 and say so.
#[test]
fn rwkv_runtime_checks_session_inputs_of_model_keys() {
    let kind = if SMALL_MODEL {
        ModelKind::Sm40
    } else {
        ModelKind::Legacy
    };
    let dir = tempfile::tempdir().unwrap();
    let session_path = dir.path().join("weights.f32.bin");
    write_weights(&weights_with_session_columns(), &session_path);
    let error =
        RwkvRuntime::load_with_precision(session_path, 0.9, 36_500, StatePrecision::F32, kind)
            .err()
            .expect("a session-width checkpoint under a key without session inputs");
    assert!(error.to_string().contains("session inputs"), "{error}");
    assert!(
        RwkvRuntime::load_with_precision(model_path(), 0.9, 36_500, StatePrecision::F32, kind)
            .is_ok()
    );

    for name in [
        "legacy", "sm40", "sm36", "sm55", "sm56", "sm72", "sm72e20", "sm72e25", "sm92", "sm118",
        "sm57", "sm98", "sm101", "sm99", "sm106", "sm113", "sm115", "sm130th", "sm130io",
        "sm242io", "sm243io",
    ] {
        assert!(!ModelKind::parse(name).unwrap().session_inputs(), "{name}");
    }
    let bundled = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../qt/aqt/rwkv_inference");
    let mut checked = 0;
    for entry in std::fs::read_dir(&bundled).unwrap() {
        let dir = entry.unwrap().path();
        let architecture = dir.join("architecture.json");
        if !architecture.exists() {
            continue;
        }
        let json: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&architecture).unwrap()).unwrap();
        let key = dir.file_name().unwrap().to_str().unwrap();
        let session = ModelKind::parse(key).is_ok_and(ModelKind::session_inputs);
        let width = if session { 98 } else { CARD_FEATURES };
        assert_eq!(json["card_features"], width, "{}", dir.display());
        if session {
            assert_eq!(json["extra_inputs"], "session", "{}", dir.display());
        } else {
            assert!(json.get("extra_inputs").is_none(), "{}", dir.display());
        }
        for weights in ["weights.f32.bin", "weights.int8.bin"] {
            let path = dir.join(weights);
            if path.exists() {
                assert_eq!(
                    WeightMap::load(&path).unwrap().card_features().unwrap(),
                    width,
                    "{}",
                    path.display()
                );
                checked += 1;
            }
        }
    }
    let legacy = bundled.join("RWKV_trained_on_5000_10000.bin");
    assert_eq!(
        WeightMap::load(&legacy).unwrap().card_features().unwrap(),
        CARD_FEATURES
    );
    assert!(checked >= 20, "{checked}");
}

// ---------------------------------------------------------------------------
// Timing (ignored): `--ignored --nocapture rwkv_session_inputs_bench`.

#[cfg(windows)]
fn process_cpu_seconds() -> f64 {
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct FileTime {
        low: u32,
        high: u32,
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> isize;
        fn GetProcessTimes(
            process: isize,
            creation: *mut FileTime,
            exit: *mut FileTime,
            kernel: *mut FileTime,
            user: *mut FileTime,
        ) -> i32;
    }
    let mut times = [FileTime::default(); 4];
    unsafe {
        let [creation, exit, kernel, user] = &mut times;
        GetProcessTimes(GetCurrentProcess(), creation, exit, kernel, user);
    }
    let seconds =
        |time: FileTime| ((u64::from(time.high) << 32) | u64::from(time.low)) as f64 / 1e7;
    seconds(times[2]) + seconds(times[3])
}

#[cfg(not(windows))]
fn process_cpu_seconds() -> f64 {
    f64::NAN
}

/// A synthetic collection: `cards` cards, `reviews` reviews in sessions of
/// about 100 reviews (8 to 40 s apart, a 2 to 20 hour break between
/// sessions), random ratings and durations; a fixed seed.
fn synthetic_collection(cards: i64, reviews: usize) -> Vec<(i64, i64, i64, u8)> {
    let mut seed = 0x2545_f491_4f6c_dd1d_u64;
    let mut next = move |bound: u64| {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed % bound
    };
    let mut answer = 1_700_000_000_000_i64;
    (0..reviews)
        .map(|_| {
            let gap = if next(100) == 0 {
                7_200_000 + next(64_800_000) as i64
            } else {
                8_000 + next(32_000) as i64
            };
            let show = answer + gap;
            let duration = 1_000 + next(20_000) as i64;
            answer = show + duration;
            let rating = [1, 2, 3, 3, 3, 3, 3, 4][next(8) as usize];
            (1 + next(cards as u64) as i64, show, duration, rating)
        })
        .collect()
}

fn env_usize(name: &str, default: usize) -> usize {
    std::env::var(name)
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(default)
}

/// Feature-builder time per review (one query row, one update row and the
/// store, as a replay with predictions does) without and with session
/// inputs, then the bulk replay (single thread unless RAYON_NUM_THREADS says
/// otherwise) of the primary engine's checkpoint and of its session-width
/// copy. Wall and process CPU time; alternating order, medians.
#[test]
#[ignore]
fn rwkv_session_inputs_bench() {
    let reviews = env_usize("ANKI_RWKV_SESSION_BENCH_REVIEWS", 1_000_000);
    let cards = env_usize("ANKI_RWKV_SESSION_BENCH_CARDS", 20_000) as i64;
    let replay = env_usize("ANKI_RWKV_SESSION_BENCH_REPLAY", 20_000);
    let samples = env_usize("ANKI_RWKV_SESSION_BENCH_SAMPLES", 5);
    let inputs = history(&synthetic_collection(cards, reviews));
    let queries: Vec<_> = inputs.iter().map(query_of).collect();
    let mut results: HashMap<&str, Vec<(f64, f64)>> = HashMap::new();
    for sample in 0..samples {
        let order = if sample % 2 == 0 {
            [false, true]
        } else {
            [true, false]
        };
        for session_inputs in order {
            let mut features = FeatureState::new(session_inputs);
            let mut sink = 0.0_f32;
            let (wall, cpu) = (std::time::Instant::now(), process_cpu_seconds());
            for (input, query) in inputs.iter().zip(&queries) {
                sink += features.features_for(query)[2];
                sink += features.features_for(input)[2];
                features.store_review(input);
            }
            let elapsed = (
                wall.elapsed().as_secs_f64() * 1e9 / reviews as f64,
                (process_cpu_seconds() - cpu) * 1e9 / reviews as f64,
            );
            assert!(sink.is_finite());
            results
                .entry(if session_inputs {
                    "features_session"
                } else {
                    "features_plain"
                })
                .or_default()
                .push(elapsed);
        }
    }
    let release_weights = WeightMap::load(&model_path()).unwrap();
    let session_weights = weights_with_session_columns();
    for sample in 0..samples.min(3) {
        let order = if sample % 2 == 0 {
            [false, true]
        } else {
            [true, false]
        };
        for session_inputs in order {
            let weights = if session_inputs {
                &session_weights
            } else {
                &release_weights
            };
            let mut runtime = engine(WeightMap {
                tensors: weights
                    .tensors
                    .iter()
                    .map(|(name, tensor)| {
                        (
                            name.clone(),
                            Tensor {
                                shape: tensor.shape.clone(),
                                values: tensor.values.clone(),
                            },
                        )
                    })
                    .collect(),
                packed_linears: HashMap::new(),
            });
            let (wall, cpu) = (std::time::Instant::now(), process_cpu_seconds());
            runtime
                .warm_up_reviews(inputs[..replay].to_vec(), true)
                .unwrap();
            results
                .entry(if session_inputs {
                    "replay_session"
                } else {
                    "replay_plain"
                })
                .or_default()
                .push((
                    wall.elapsed().as_secs_f64() * 1e9 / replay as f64,
                    (process_cpu_seconds() - cpu) * 1e9 / replay as f64,
                ));
        }
    }
    let median = |values: &mut Vec<f64>| {
        values.sort_by(f64::total_cmp);
        values[values.len() / 2]
    };
    println!("reviews={reviews} cards={cards} replay={replay} samples={samples}");
    for name in [
        "features_plain",
        "features_session",
        "replay_plain",
        "replay_session",
    ] {
        let Some(values) = results.get(name) else {
            continue;
        };
        let mut wall: Vec<_> = values.iter().map(|value| value.0).collect();
        let mut cpu: Vec<_> = values.iter().map(|value| value.1).collect();
        let spread = wall.iter().cloned().fold(f64::MIN, f64::max)
            / wall.iter().cloned().fold(f64::MAX, f64::min)
            - 1.0;
        println!(
            "{name}: wall_ns_per_review={:.1} cpu_ns_per_review={:.1} wall_spread={:.3}",
            median(&mut wall),
            median(&mut cpu),
            spread
        );
    }
}
