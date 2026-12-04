// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Manual benchmark of the runtimes behind the Big / Small / Tiny model
//! sizes: answer replay (reviews/s), queue scoring, full predictions and the
//! stored state per card, on a synthetic history of 4,000 cards, 2,000
//! notes and 32,000 answers (sizes: `ANKI_RWKV_SIZE_BENCH_CARDS`,
//! `ANKI_RWKV_SIZE_BENCH_ROUNDS`) at the compact int8 card and note state
//! (`compact_cards_int8`) unless `ANKI_RWKV_SIZE_BENCH_PRECISION` says
//! otherwise.
//!
//! ```sh
//! ANKI_RWKV_SIZE_BENCH_RUNTIMES=small,small-pair,small-instant \
//!   cargo test --release rwkv_model_size_benchmark -- --ignored --nocapture
//! ```
//!
//! `ANKI_RWKV_SIZE_BENCH_RUNTIMES` picks runtimes (default: all that load),
//! `ANKI_RWKV_SIZE_BENCH_SAMPLES` the timed samples per runtime (default 5,
//! after one untimed warm-up sample), `ANKI_RWKV_SIZE_BENCH_PRECISION` the
//! state precision (default `compact_cards_int8`). A runtime whose model key
//! the engine does not know is skipped, so the same file runs on older sources.
//!
//! The answers carry show times (sessions of about 100 answers, 2 to 40 s
//! apart, a few hours between sessions), which the next family's session
//! inputs (SM179) read; the `-noshow` runtimes replay the same answers without
//! them (six neutral session inputs and no session state), which isolates the
//! session inputs' cost. `ANKI_RWKV_SIZE_BENCH_CHUNK` replays in calls of
//! that many answers. `ANKI_RWKV_SIZE_BENCH_INTERLEAVE=1` runs the samples
//! round-robin over the selected runtimes (sample-major), so a busy machine
//! affects every runtime alike; the spread (min / max of the samples) is
//! printed with the median.

use std::path::PathBuf;
use std::time::Instant;

use super::*;

const FULL_PREDICTIONS: usize = 500;

/// Cards (default 4,000; `ANKI_RWKV_SIZE_BENCH_CARDS`) and answer rounds
/// (default 8; `ANKI_RWKV_SIZE_BENCH_ROUNDS`, 24 takes every card past the
/// low-rank state's rank-4 tier at 16 answers).
fn shape() -> (i64, i64) {
    let read = |name: &str, default: i64| {
        std::env::var(name)
            .ok()
            .and_then(|value| value.parse::<i64>().ok())
            .unwrap_or(default)
            .max(1)
    };
    (
        read("ANKI_RWKV_SIZE_BENCH_CARDS", 4_000).max(FULL_PREDICTIONS as i64),
        read("ANKI_RWKV_SIZE_BENCH_ROUNDS", 8),
    )
}

fn weights(folder: &str) -> PathBuf {
    // Shared-writer screen packages (`writer.rs`), outside the repository:
    // `w:<folder>` under `ANKI_RWKV_WRITER_BENCH_DIR`.
    if let Some(folder) = folder.strip_prefix("w:") {
        return PathBuf::from(std::env::var("ANKI_RWKV_WRITER_BENCH_DIR").unwrap_or_default())
            .join(folder)
            .join("weights.f32.bin");
    }
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../qt/aqt/rwkv_inference");
    if folder == "legacy" {
        root.join("RWKV_trained_on_5000_10000.bin")
    } else {
        root.join(folder).join("weights.f32.bin")
    }
}

/// `(name, main model, instant model beside it)`: each size's runtimes of
/// the RWKV family release (the family wiring (SM114)), plus the default
/// small model (SM63) alone, which no size runs any more. Tiny is the
/// six-layer Tiny (SM130) since the 2026-11 release candidate; the earlier
/// Tiny runtimes (the Tiny two-head model (SM106), the longer cool-down for
/// Tiny (SM115)) stay for comparison.
/// The next family (session inputs, SM179): `*-next` runtimes.
/// The shared writer (SM199, suggested by Logic, Anki RWKV Discord):
/// `tiny-writer*` run the six-layer Tiny + shared writer screen model (arm c,
/// seed 2025), `tiny-writer-off*` the same trunk with its writer removed
/// (packages under `ANKI_RWKV_WRITER_BENCH_DIR`, kinds of the next Tiny pair).
const RUNTIMES: [(&str, &str, Option<&str>); 26] = [
    ("big", "legacy", None),
    ("big-pair", "legacy", Some("sm99")),
    ("big-instant", "sm99", None),
    ("small", "sm118", None),
    ("small-pair", "sm118", Some("sm113")),
    ("small-instant", "sm113", None),
    ("tiny", "sm130th", None),
    ("tiny-pair", "sm130th", Some("sm130io")),
    ("tiny-instant", "sm130io", None),
    ("tiny-sm106", "sm106", None),
    ("tiny-sm106-pair", "sm106", Some("sm115")),
    ("tiny-sm115-instant", "sm115", None),
    ("sm63", "sm72e25", None),
    ("big-next", "sm187", None),
    ("big-next-pair", "sm187", Some("sm188")),
    ("big-next-instant", "sm188", None),
    ("small-next", "sm195th", None),
    ("small-next-pair", "sm195th", Some("sm197sio")),
    ("small-next-instant", "sm197sio", None),
    ("tiny-next", "sm197tth", None),
    ("tiny-next-pair", "sm197tth", Some("sm189tio")),
    ("tiny-next-instant", "sm189tio", None),
    ("tiny-writer-off", "w:sm199c25-off", None),
    ("tiny-writer", "w:sm199c25", None),
    (
        "tiny-writer-off-pair",
        "w:sm199c25-off",
        Some("w:sm199c25-off"),
    ),
    ("tiny-writer-pair", "w:sm199c25", Some("w:sm199c25")),
];

/// A runtime name, optionally with `-noshow`: the same runtime replaying the
/// answers without show times.
fn runtime_spec(name: &str) -> Option<(&'static str, Option<&'static str>, bool)> {
    let (base, show) = match name.strip_suffix("-noshow") {
        Some(base) => (base, false),
        None => (name, true),
    };
    RUNTIMES
        .iter()
        .find(|(runtime, _, _)| *runtime == base)
        .map(|&(_, main, instant)| (main, instant, show))
}

fn load(main: &str, instant: Option<&str>) -> Option<RwkvRuntime> {
    let precision = StatePrecision::parse(
        &std::env::var("ANKI_RWKV_SIZE_BENCH_PRECISION").unwrap_or("compact_cards_int8".into()),
    )
    .unwrap();
    // A writer screen package runs as the next Tiny pair's kinds.
    let kind = |name: &str, writer: ModelKind| {
        if name.starts_with("w:") {
            Ok(writer)
        } else {
            ModelKind::parse(name)
        }
    };
    let main_kind = kind(
        main,
        if instant.is_some() {
            ModelKind::Sm197Tth
        } else {
            ModelKind::Sm189Tio
        },
    )
    .ok()?;
    Some(match instant {
        None => RwkvRuntime::load_with_precision(weights(main), 0.9, 36_500, precision, main_kind)
            .unwrap(),
        Some(instant) => RwkvRuntime::load_paired(
            weights(main),
            weights(instant),
            0.9,
            36_500,
            precision,
            main_kind,
            kind(instant, ModelKind::Sm189Tio).ok()?,
        )
        .unwrap(),
    })
}

/// Every card answered once per round, rounds three days apart, in time
/// order; two cards per note, three decks, one preset.
fn answers() -> Vec<ReviewInput> {
    let (cards, rounds) = shape();
    let mut state = 0x9e37_79b9_7f4a_7c15_u64;
    let mut next = move || {
        state = state
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        state >> 33
    };
    let mut out = Vec::with_capacity((cards * rounds) as usize);
    // Show times: rounds three days apart; inside a round, sessions of about
    // 100 answers, each shown 2 to 40 s after the previous answer, three
    // hours between sessions.
    let mut clock = 1_700_000_000_000_i64;
    for round in 0..rounds {
        clock = clock.max(1_700_000_000_000 + round * 3 * 86_400_000);
        for card in 0..cards {
            clock += if card % 100 == 0 {
                3 * 3_600_000
            } else {
                2_000 + (next() % 38_000) as i64
            };
            let elapsed_days = if round == 0 { 0 } else { 3 };
            out.push(ReviewInput {
                card_id: 10_000 + card,
                note_id: Some(5_000 + card / 2),
                deck_id: Some(1 + card % 3),
                preset_id: Some(1),
                is_query: false,
                ease: Some((1 + next() % 4) as u8),
                duration_millis: Some(1_000 + (next() % 9_000) as i64),
                card_type: Some(if round == 0 { 0 } else { 2 }),
                day_offset: Some(1_000 + 3 * round),
                current_elapsed_days: Some(elapsed_days),
                current_elapsed_seconds: Some(elapsed_days * 86_400 + (next() % 600) as i64),
                target_retentions: [Some(0.9); 4],
                enforce_grade_order: true,
                show_millis: Some(clock),
            });
            clock += out.last().unwrap().duration_millis.unwrap();
        }
    }
    out
}

fn queries() -> Vec<ReviewInput> {
    let (cards, rounds) = shape();
    (0..cards)
        .map(|card| ReviewInput {
            card_id: 10_000 + card,
            note_id: Some(5_000 + card / 2),
            deck_id: Some(1 + card % 3),
            preset_id: Some(1),
            is_query: true,
            ease: None,
            duration_millis: None,
            card_type: Some(2),
            day_offset: Some(1_000 + 3 * rounds),
            current_elapsed_days: Some(3),
            current_elapsed_seconds: Some(3 * 86_400),
            target_retentions: [Some(0.9); 4],
            enforce_grade_order: true,
            // Asked now: after the last answer.
            show_millis: Some(1_700_000_000_000 + (rounds + 1) * 3 * 86_400_000),
        })
        .collect()
}

/// The process's peak working set in MiB (Windows; NaN elsewhere).
#[cfg(windows)]
fn peak_working_set_mib() -> f64 {
    #[repr(C)]
    #[derive(Default)]
    struct Counters {
        cb: u32,
        page_fault_count: u32,
        peak_working_set_size: usize,
        working_set_size: usize,
        quota_peak_paged_pool_usage: usize,
        quota_paged_pool_usage: usize,
        quota_peak_non_paged_pool_usage: usize,
        quota_non_paged_pool_usage: usize,
        pagefile_usage: usize,
        peak_pagefile_usage: usize,
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> isize;
        fn K32GetProcessMemoryInfo(process: isize, counters: *mut Counters, cb: u32) -> i32;
    }
    let mut counters = Counters {
        cb: std::mem::size_of::<Counters>() as u32,
        ..Default::default()
    };
    unsafe {
        K32GetProcessMemoryInfo(GetCurrentProcess(), &mut counters, counters.cb);
    }
    counters.peak_working_set_size as f64 / (1024.0 * 1024.0)
}

#[cfg(not(windows))]
fn peak_working_set_mib() -> f64 {
    f64::NAN
}

fn median(values: &mut [f64]) -> f64 {
    values.sort_by(f64::total_cmp);
    let middle = values.len() / 2;
    if values.len().is_multiple_of(2) {
        (values[middle - 1] + values[middle]) / 2.0
    } else {
        values[middle]
    }
}

#[test]
#[ignore]
fn rwkv_model_size_benchmark() {
    let selected = std::env::var("ANKI_RWKV_SIZE_BENCH_RUNTIMES").ok();
    let samples = std::env::var("ANKI_RWKV_SIZE_BENCH_SAMPLES")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(5)
        .max(1);
    let answers = answers();
    let queries = queries();
    if let Ok(threads) = std::env::var("RAYON_NUM_THREADS") {
        println!("rayon_num_threads={threads}");
    }
    let (cards, rounds) = shape();
    println!(
        "answers={} cards={cards} rounds={rounds} samples={samples}",
        answers.len()
    );
    let names: Vec<String> = match selected.as_deref() {
        Some(list) => list.split(',').map(str::to_string).collect(),
        None => RUNTIMES
            .iter()
            .map(|(name, _, _)| name.to_string())
            .collect(),
    };
    let interleave = std::env::var("ANKI_RWKV_SIZE_BENCH_INTERLEAVE").is_ok_and(|v| v == "1");
    let no_show: Vec<ReviewInput> = answers
        .iter()
        .map(|input| ReviewInput {
            show_millis: None,
            ..input.clone()
        })
        .collect();
    let no_show_queries: Vec<ReviewInput> = queries
        .iter()
        .map(|input| ReviewInput {
            show_millis: None,
            ..input.clone()
        })
        .collect();
    #[derive(Default)]
    struct Stats {
        warm_up: Vec<f64>,
        scoring: Vec<f64>,
        full: Vec<f64>,
        state_bytes: (usize, usize),
        checksum: f64,
        skipped: bool,
    }
    let mut stats: Vec<Stats> = names.iter().map(|_| Stats::default()).collect();
    let run = |index: usize, sample: usize, stats: &mut Vec<Stats>| {
        let name = &names[index];
        let Some((main, instant, show)) = runtime_spec(name) else {
            stats[index].skipped = true;
            return;
        };
        let Some(mut runtime) = load(main, instant) else {
            stats[index].skipped = true;
            return;
        };
        let (answers, queries) = if show {
            (&answers, &queries)
        } else {
            (&no_show, &no_show_queries)
        };
        // `ANKI_RWKV_SIZE_BENCH_CHUNK`: replay in calls of that many answers,
        // as the desktop bridge does (16,384); default one call.
        let chunk = std::env::var("ANKI_RWKV_SIZE_BENCH_CHUNK")
            .ok()
            .and_then(|value| value.parse::<usize>().ok())
            .filter(|&chunk| chunk > 0)
            .unwrap_or(answers.len());
        let started = Instant::now();
        for part in answers.chunks(chunk) {
            runtime.warm_up_reviews(part.to_vec(), false).unwrap();
        }
        let warm_up_ms = started.elapsed().as_secs_f64() * 1000.0;
        let started = Instant::now();
        let recall = runtime
            .predict_retrievability_many_from_warm_up(queries.clone())
            .unwrap();
        let scoring_ms = started.elapsed().as_secs_f64() * 1000.0;
        let requests: Vec<_> = queries[..FULL_PREDICTIONS]
            .iter()
            .map(|input| ReviewPredictionRequest {
                input: input.clone(),
                state: runtime.warm_up_state(input).unwrap(),
            })
            .collect();
        let started = Instant::now();
        let outputs = runtime.predict_many(requests).unwrap();
        let full_ms = started.elapsed().as_secs_f64() * 1000.0;
        let entry = &mut stats[index];
        entry.checksum = recall.iter().map(|&r| f64::from(r)).sum::<f64>()
            + outputs
                .iter()
                .map(|output| f64::from(output.retrievability))
                .sum::<f64>();
        let snapshot = runtime.warm_up_snapshot().unwrap();
        let bytes = |states: &[(i64, Vec<u8>)]| states.iter().map(|(_, s)| s.len()).sum();
        entry.state_bytes = (bytes(&snapshot.card_states), bytes(&snapshot.note_states));
        if sample > 0 {
            entry.warm_up.push(warm_up_ms);
            entry.scoring.push(scoring_ms);
            entry.full.push(full_ms);
        }
    };
    if interleave {
        for sample in 0..=samples {
            for index in 0..names.len() {
                if !stats[index].skipped {
                    run(index, sample, &mut stats);
                }
            }
        }
    } else {
        for index in 0..names.len() {
            for sample in 0..=samples {
                if !stats[index].skipped {
                    run(index, sample, &mut stats);
                }
            }
        }
    }
    for (name, entry) in names.iter().zip(&mut stats) {
        if entry.skipped || entry.warm_up.is_empty() {
            println!("{name}: skipped (model unknown to this engine)");
            continue;
        }
        let min = entry.warm_up.iter().copied().fold(f64::INFINITY, f64::min);
        let max = entry.warm_up.iter().copied().fold(0.0, f64::max);
        let warm_up_ms = median(&mut entry.warm_up);
        println!(
            "{name}: warm_up_ms={warm_up_ms:.1} reviews_per_s={:.0} min_warm_up_ms={min:.1} \
             max_warm_up_ms={max:.1} scoring_ms={:.1} full_{FULL_PREDICTIONS}_ms={:.1} \
             card_state_bytes={} note_state_bytes={} per_card_and_note={:.0} checksum={:.6}",
            answers.len() as f64 / (warm_up_ms / 1000.0),
            median(&mut entry.scoring),
            median(&mut entry.full),
            entry.state_bytes.0,
            entry.state_bytes.1,
            (entry.state_bytes.0 as f64 + 2.0 * entry.state_bytes.1 as f64) / cards as f64,
            entry.checksum,
        );
    }
    println!("peak_working_set_mib={:.0}", peak_working_set_mib());
}
