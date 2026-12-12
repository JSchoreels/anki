// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Bulk sequence-mode historical replay.
//!
//! The per-review warm-up path runs the whole model one review at a time, so
//! a full replay is serial even though most of the math has no cross-review
//! dependency. This module processes a warm-up call layer-at-a-time over
//! per-scope streams instead: all pointwise work (norms, lerp mixes,
//! projections, loras, heads) runs in parallel across reviews, and only the
//! small per-stream recurrence sweep stays sequential, parallelized across
//! streams.
//!
//! Pointwise projection stages run through the blocked `Linear` kernel
//! (`Linear::apply_block_into`), which streams each weight column once per
//! block of rows while preserving the per-output-element operation sequence
//! of the per-review path exactly (bias init, ascending-column fused
//! accumulation, identical zero-column skip). Persisted answer states stay
//! bit-identical to per-review replay. Query rows use an algebraically
//! equivalent recurrence projection that avoids materializing their discarded
//! next state; its different reduction order can introduce tiny score deltas.
//!
//! Stream continuity across calls comes from `ReviewStateMaps`, exactly like
//! the per-review path, so the chunked calls issued by the desktop bridge
//! replay to the same states as one large call.

use std::collections::HashMap;
use std::collections::HashSet;
use std::sync::Mutex;

use super::*;

/// Default limit for an internal chunk of replay scratch buffers.
const BULK_CHUNK_ROWS: usize = 8_192;

#[derive(Clone, Copy)]
#[cfg_attr(not(test), allow(dead_code))]
enum QueryRecurrence {
    Exact,
    Fast,
    // The query reads the compacted state after the corresponding answer.
    FastAfter,
}

impl QueryRecurrence {
    fn fast(self) -> bool {
        matches!(self, Self::Fast | Self::FastAfter)
    }

    fn after(self) -> bool {
        matches!(self, Self::FastAfter)
    }
}

pub(super) fn warm_up_reviews_bulk(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    record_predictions: bool,
) -> io::Result<Vec<(usize, f32)>> {
    let chunk_rows = warm_up_chunk_rows(reviews.len(), record_predictions);
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        record_predictions,
        chunk_rows,
        QueryRecurrence::Fast,
        None,
    )
}

fn warm_up_chunk_rows(rows: usize, record_predictions: bool) -> usize {
    // Big's multicore state-only wavefront is faster with a full desktop batch
    // on Apple Silicon. Its larger scratch buffers are useful only for long
    // replays.
    if cfg!(all(target_arch = "aarch64", target_os = "macos"))
        && !SMALL_MODEL
        && !record_predictions
        && rows > BULK_CHUNK_ROWS
        && rayon::current_num_threads() > 1
    {
        16_384
    } else {
        BULK_CHUNK_ROWS
    }
}

/// Advance a simulation's private state without computing unused answer heads.
/// The feature prepass and stream recurrence preserve the recorded order.
pub(super) fn replay_simulation_background(
    inference: &mut RwkvInference,
    states: &mut ReviewStateMaps,
    inputs: &[ReviewInput],
) -> io::Result<()> {
    if inputs.is_empty() {
        return Ok(());
    }
    validate_stream_states(states, inputs.iter())?;
    let model = &inference.model;
    let features = encode_answers(model, &mut inference.features, inputs);
    let mut x = project_features(model, &features);
    if SMALL_MODEL {
        run_interleaved(
            model,
            &module_plans(model, inputs),
            states,
            &mut x,
            None,
            BULK_CHUNK_ROWS,
            QueryRecurrence::Exact,
            None,
        )
    } else {
        run_state_only_module_wavefront(model, inputs, states, x, BULK_CHUNK_ROWS, None).map(|_| ())
    }
}

/// Compute the common history inputs and stream indices once. Each model
/// still owns its weights, activations, rounded matrices and output curves.
pub(super) fn replay_state_chunk(
    inference: &mut RwkvInference,
    paired: Option<&mut RwkvInference>,
    inputs: &[ReviewInput],
    keep_curve: &[bool],
    checkpoint: bool,
) -> io::Result<()> {
    let chunks = warm_up_chunk_rows(inputs.len(), false);
    let plans = module_plans(&inference.model, inputs);
    for plan in &plans {
        plan.validate(&inference.warm_up_states)?;
        if let Some(other) = &paired {
            plan.validate(&other.warm_up_states)?;
        }
    }
    let features = encode_answers(&inference.model, &mut inference.features, inputs);
    let run = |engine: &mut RwkvInference| -> io::Result<()> {
        let model = &engine.model;
        let states = &mut engine.warm_up_states;
        let mut x = project_features(model, &features);
        if SMALL_MODEL {
            run_interleaved(
                model,
                &plans,
                states,
                &mut x,
                None,
                chunks,
                QueryRecurrence::Exact,
                Some(keep_curve),
            )?;
        } else if inputs.len() <= chunks {
            for (module, plan) in model.modules.iter().zip(&plans) {
                let outputs = (plan.module_id + 1 == plans.len()).then_some(keep_curve);
                run_module(
                    module,
                    plan,
                    states,
                    &mut x,
                    None,
                    chunks,
                    QueryRecurrence::Exact,
                    outputs,
                )?;
            }
        } else {
            x = run_state_only_module_wavefront(
                model,
                inputs,
                states,
                x,
                chunks,
                Some(keep_curve),
            )?;
        }
        let curves: Vec<_> = keep_curve
            .par_iter()
            .enumerate()
            .filter(|(_, keep)| **keep)
            .map(|(i, _)| {
                let prehead = model.prehead_norm.apply(row(&x, i));
                (inputs[i].card_id, model.curve_head(&prehead))
            })
            .collect();
        engine.curves.extend(curves);
        for plan in &plans {
            let keys = plan.streams.iter().filter_map(|s| s.key);
            match plan.module_id {
                0 => states.dirty_card.extend(keys),
                1 => states.dirty_deck.extend(keys),
                2 => states.dirty_note.extend(keys),
                3 => states.dirty_preset.extend(keys),
                _ => states.global_dirty = true,
            }
        }
        Ok(())
    };
    if let Some(other) = paired {
        let (a, b) = rayon::join(|| run(inference), || run(other));
        a?;
        b?;
        if checkpoint {
            other.features.clone_from(&inference.features);
        }
        Ok(())
    } else {
        run(inference)
    }
}

fn encode_answers(model: &SrsModel, state: &mut FeatureState, inputs: &[ReviewInput]) -> Vec<f32> {
    let mut features = Vec::with_capacity(inputs.len() * state.width());
    for input in inputs {
        // These are committed answers. Reserve each new ID once in the
        // same order as a preview, then append directly into the batch.
        let start = features.len();
        state.assign_id_encodings(input);
        state.append_features(input, &mut features);
        model.zero_unused_features(&mut features[start..]);
        state.store_review_after_encoding(input);
    }
    features
}

pub(super) fn warm_up_reviews_post_bulk(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
) -> io::Result<Vec<(usize, f32)>> {
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        true,
        BULK_CHUNK_ROWS,
        QueryRecurrence::FastAfter,
        None,
    )
}

/// Replay actual answers, evaluating an independent query at each answer's
/// pre-answer or post-answer state. Validation precedes any state changes.
pub(super) fn warm_up_reviews_query_bulk(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    queries: Vec<ReviewInput>,
    after: bool,
) -> io::Result<Vec<(usize, f32)>> {
    if reviews.len() != queries.len()
        || reviews.iter().zip(&queries).any(|(answer, query)| {
            !query.is_query
                || query.ease.is_some()
                || query.duration_millis.is_some()
                || query.card_id != answer.card_id
                || query.note_id != answer.note_id
                || query.deck_id != answer.deck_id
                || query.preset_id != answer.preset_id
        })
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid replay queries",
        ));
    }
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        true,
        BULK_CHUNK_ROWS,
        if after {
            QueryRecurrence::FastAfter
        } else {
            QueryRecurrence::Fast
        },
        Some(&queries),
    )
}

#[cfg(test)]
pub(super) fn warm_up_reviews_post_bulk_chunked(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    chunk_rows: usize,
) -> io::Result<Vec<(usize, f32)>> {
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        true,
        chunk_rows.max(1),
        QueryRecurrence::FastAfter,
        None,
    )
}

/// Test hook: a small chunk size exercises cross-chunk stream continuity
/// without needing thousands of reviews.
#[cfg(test)]
pub(super) fn warm_up_reviews_bulk_chunked(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    record_predictions: bool,
    chunk_rows: usize,
) -> io::Result<Vec<(usize, f32)>> {
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        record_predictions,
        chunk_rows.max(1),
        QueryRecurrence::Exact,
        None,
    )
}

#[cfg(test)]
pub(super) fn warm_up_reviews_bulk_fast_query_chunked(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    record_predictions: bool,
    chunk_rows: usize,
) -> io::Result<Vec<(usize, f32)>> {
    warm_up_reviews_bulk_impl(
        inference,
        reviews,
        record_predictions,
        chunk_rows.max(1),
        QueryRecurrence::Fast,
        None,
    )
}

fn warm_up_reviews_bulk_impl(
    inference: &mut RwkvInference,
    reviews: Vec<ReviewInput>,
    record_predictions: bool,
    chunk_size: usize,
    query_recurrence: QueryRecurrence,
    custom_queries: Option<&[ReviewInput]>,
) -> io::Result<Vec<(usize, f32)>> {
    validate_stream_states(
        &inference.warm_up_states,
        reviews.iter().filter(|input| input.ease.is_some()),
    )?;
    // Feature prepass, in review order. Query features are assigned before
    // answer features for each review so first-seen ID encodings keep the
    // same benchmark-compatible order as the per-review path.
    let mut original_indices = Vec::new();
    let mut inputs = Vec::new();
    let mut answer_features: Vec<f32> = Vec::new();
    let mut query_features: Vec<f32> = Vec::new();
    for (index, input) in reviews.into_iter().enumerate() {
        if input.ease.is_none() {
            continue;
        }
        if record_predictions && !query_recurrence.after() {
            let mut query_input =
                custom_queries.map_or_else(|| input.clone(), |queries| queries[index].clone());
            query_input.is_query = true;
            query_input.ease = None;
            query_input.duration_millis = None;
            query_features.extend(inference.features.features_for(&query_input));
        }
        answer_features.extend(inference.features.features_for(&input));
        inference.features.store_review(&input);
        if record_predictions && query_recurrence.after() {
            let mut query_input =
                custom_queries.map_or_else(|| input.clone(), |queries| queries[index].clone());
            query_input.is_query = true;
            query_input.ease = None;
            query_input.duration_millis = None;
            if custom_queries.is_none() {
                query_input.current_elapsed_days = Some(0);
                query_input.current_elapsed_seconds = Some(0);
            }
            query_features.extend(inference.features.features_for(&query_input));
        }
        original_indices.push(index);
        inputs.push(input);
    }
    let rows = inputs.len();
    if rows == 0 {
        return Ok(vec![]);
    }

    let model = inference.model.clone();

    // Trunk activations for every row: answer lane, plus a query lane that
    // reads the same pre-review states but never advances them.
    #[cfg(test)]
    let profile_started = rwkv_warmup_profile_start();
    let mut x = feature_mlp_rows(&model, answer_features);
    let mut x_query = record_predictions.then(|| feature_mlp_rows(&model, query_features));
    #[cfg(test)]
    rwkv_warmup_profile_record(RwkvWarmupProfileBucket::FeatureMlp, profile_started);

    if SMALL_MODEL {
        run_interleaved(
            &model,
            &module_plans(&model, &inputs),
            &mut inference.warm_up_states,
            &mut x,
            x_query.as_deref_mut(),
            chunk_size,
            query_recurrence,
            None,
        )?;
    } else if record_predictions {
        for (module_id, module) in model.modules.iter().enumerate() {
            #[cfg(test)]
            let profile_started = rwkv_warmup_profile_start();
            run_module(
                module,
                &ModulePlan::build(module_id, module, &inputs),
                &mut inference.warm_up_states,
                &mut x,
                x_query.as_deref_mut(),
                chunk_size,
                query_recurrence,
                None,
            )?;
            #[cfg(test)]
            rwkv_warmup_profile_record(module_profile_bucket(module_id), profile_started);
        }
    } else {
        x = run_state_only_module_wavefront(
            &model,
            &inputs,
            &mut inference.warm_up_states,
            x,
            chunk_size,
            None,
        )?;
    }

    // Recall curves: the per-review path stores one curve per answered
    // review, keyed by card, so only each card's chronologically last row
    // survives.
    #[cfg(test)]
    let profile_started = rwkv_warmup_profile_start();
    let mut last_row_by_card = HashMap::new();
    for (row, input) in inputs.iter().enumerate() {
        last_row_by_card.insert(input.card_id, row);
    }
    #[cfg(test)]
    if let Some(captured) = &mut inference.captured_curves {
        *captured = (0..rows)
            .into_par_iter()
            .map(|index| {
                let prehead = model.prehead_norm.apply(row(&x, index));
                model.curve_head(&prehead)
            })
            .collect();
    }
    let curves: Vec<(i64, ReviewCurve)> = last_row_by_card
        .into_par_iter()
        .map(|(card_id, row_index)| {
            let prehead = model.prehead_norm.apply(row(&x, row_index));
            (card_id, model.curve_head(&prehead))
        })
        .collect();
    for (card_id, curve) in curves {
        inference.curves.insert(card_id, curve);
    }
    for input in &inputs {
        inference.warm_up_states.mark_dirty(input);
    }

    let Some(x_query) = x_query else {
        #[cfg(test)]
        rwkv_warmup_profile_record(RwkvWarmupProfileBucket::Heads, profile_started);
        return Ok(vec![]);
    };
    let retrievabilities: Vec<f32> = (0..rows)
        .into_par_iter()
        .map(|row_index| {
            let prehead = model.prehead_norm.apply(row(&x_query, row_index));
            model.retrievability_head(&prehead)
        })
        .collect();
    #[cfg(test)]
    rwkv_warmup_profile_record(RwkvWarmupProfileBucket::Heads, profile_started);
    Ok(original_indices.into_iter().zip(retrievabilities).collect())
}

#[cfg(test)]
fn module_profile_bucket(module_id: usize) -> RwkvWarmupProfileBucket {
    match module_id {
        0 => RwkvWarmupProfileBucket::ModuleCard,
        1 => RwkvWarmupProfileBucket::ModuleDeck,
        2 => RwkvWarmupProfileBucket::ModuleNote,
        3 => RwkvWarmupProfileBucket::ModulePreset,
        _ => RwkvWarmupProfileBucket::ModuleGlobal,
    }
}

fn module_plans(model: &SrsModel, inputs: &[ReviewInput]) -> Vec<ModulePlan> {
    model
        .modules
        .par_iter()
        .enumerate()
        .map(|(id, module)| ModulePlan::build(id, module, inputs))
        .collect()
}

/// Preserve a separate layer-zero value residual for each interleaved stream.
#[allow(clippy::too_many_arguments)]
fn run_interleaved(
    model: &SrsModel,
    plans: &[ModulePlan],
    states: &mut ReviewStateMaps,
    x: &mut [f32],
    mut x_query: Option<&mut [f32]>,
    chunk_size: usize,
    query_recurrence: QueryRecurrence,
    outputs: Option<&[bool]>,
) -> io::Result<()> {
    let rows = x.len() / D_MODEL;
    let mut layers: Vec<_> = plans
        .iter()
        .map(|plan| plan.take_layers(states))
        .collect::<io::Result<_>>()?;
    let mut v0: [Vec<f32>; 5] = std::array::from_fn(|_| vec![0.0; rows * D_MODEL]);
    let mut v0_query: [Option<Vec<f32>>; 5] =
        std::array::from_fn(|_| x_query.as_ref().map(|_| vec![0.0; rows * D_MODEL]));
    for &(id, layer_id) in model.layer_plan.steps {
        run_layer_chunks(LayerChunks {
            layer: &model.modules[id].layers[layer_id],
            layer_id,
            plan: &plans[id],
            outputs: outputs.filter(|_| model.layer_plan.steps.last() == Some(&(id, layer_id))),
            stream_layers: &mut layers[id],
            rows,
            chunk_size,
            x,
            v0: &mut v0[id],
            x_query: x_query.as_deref_mut(),
            v0_query: v0_query[id].as_deref_mut(),
            query_recurrence,
        });
        if layer_id + 1 == plans[id].layer_count {
            plans[id].store_layers(states, std::mem::take(&mut layers[id]));
            v0[id] = Vec::new();
            v0_query[id] = None;
        }
    }
    Ok(())
}

/// Apply the same feature encoder as `SrsModel::feature_mlp` in row blocks,
/// keeping each projection's exact accumulation order.
fn feature_mlp_rows(model: &SrsModel, mut features: Vec<f32>) -> Vec<f32> {
    let width = model.features_0.input;
    for input in features.chunks_exact_mut(width) {
        model.zero_unused_features(input);
    }
    project_features(model, &features)
}

fn project_features(model: &SrsModel, features: &[f32]) -> Vec<f32> {
    let width = model.features_0.input;
    debug_assert!(features.len().is_multiple_of(width));
    let mut out = vec![0.0; features.len() / width * D_MODEL];
    out.par_chunks_mut(LINEAR_BLOCK_ROWS * D_MODEL)
        .zip_eq(features.par_chunks(LINEAR_BLOCK_ROWS * width))
        .for_each(|(output, inputs)| {
            let rows = output.len() / D_MODEL;
            let mut hidden = vec![0.0; rows * HEAD_DIM];
            let mut normalized = vec![0.0; rows * HEAD_DIM];
            model.features_0.apply_block_into(inputs, &mut hidden, rows);
            silu_in_place(&mut hidden);
            model
                .features_norm
                .apply_batch_into(&hidden, &mut normalized);
            model.features_3.apply_block_into(&normalized, output, rows);
            silu_in_place(output);
        });
    out
}

fn row(buffer: &[f32], index: usize) -> &[f32] {
    &buffer[index * D_MODEL..(index + 1) * D_MODEL]
}

/// Runs state-only replay as a dependency-safe wavefront over review chunks
/// and state-scope modules. Node `(chunk, module)` depends only on the previous
/// module for the same chunk and the previous chunk for the same module, so all
/// nodes on one anti-diagonal can execute in parallel.
fn run_state_only_module_wavefront(
    model: &SrsModel,
    inputs: &[ReviewInput],
    states: &mut ReviewStateMaps,
    mut x: Vec<f32>,
    chunk_size: usize,
    outputs: Option<&[bool]>,
) -> io::Result<Vec<f32>> {
    debug_assert_eq!(model.modules.len(), 5);
    let chunk_size = chunk_size.max(1);
    let chunks: Vec<Mutex<&mut [f32]>> =
        x.chunks_mut(chunk_size * D_MODEL).map(Mutex::new).collect();
    let module_states: Vec<Mutex<ReviewStateMaps>> = (0..model.modules.len())
        .map(|module_id| Mutex::new(take_module_states(states, module_id)))
        .collect();
    let failure: Mutex<Option<io::Error>> = Mutex::new(None);

    for diagonal in 0..chunks.len() + model.modules.len() - 1 {
        (0..model.modules.len())
            .into_par_iter()
            .for_each(|module_id| {
                let Some(chunk_index) = diagonal.checked_sub(module_id) else {
                    return;
                };
                if chunk_index >= chunks.len() {
                    return;
                }
                if failure
                    .lock()
                    .expect("RWKV replay failure lock poisoned")
                    .is_some()
                {
                    return;
                }

                let input_start = chunk_index * chunk_size;
                let input_end = (input_start + chunk_size).min(inputs.len());
                let mut module_states = module_states[module_id]
                    .lock()
                    .expect("RWKV module state lock poisoned");
                let mut chunk = chunks[chunk_index]
                    .lock()
                    .expect("RWKV replay chunk lock poisoned");
                #[cfg(test)]
                let profile_started = rwkv_warmup_profile_start();
                if let Err(err) = run_module(
                    &model.modules[module_id],
                    &ModulePlan::build(
                        module_id,
                        &model.modules[module_id],
                        &inputs[input_start..input_end],
                    ),
                    &mut module_states,
                    &mut chunk,
                    None,
                    chunk_size,
                    QueryRecurrence::Exact,
                    outputs
                        .filter(|_| module_id + 1 == model.modules.len())
                        .map(|mask| &mask[input_start..input_end]),
                ) {
                    failure
                        .lock()
                        .expect("RWKV replay failure lock poisoned")
                        .get_or_insert(err);
                }
                #[cfg(test)]
                rwkv_warmup_profile_record(module_profile_bucket(module_id), profile_started);
            });
    }

    for (module_id, module_states) in module_states.into_iter().enumerate() {
        put_module_states(
            states,
            module_id,
            module_states
                .into_inner()
                .expect("RWKV module state lock poisoned"),
        );
    }

    drop(chunks);
    match failure
        .into_inner()
        .expect("RWKV replay failure lock poisoned")
    {
        Some(err) => Err(err),
        None => Ok(x),
    }
}

fn take_module_states(states: &mut ReviewStateMaps, module_id: usize) -> ReviewStateMaps {
    let mut module_states = ReviewStateMaps::default();
    match module_id {
        0 => module_states.card = std::mem::take(&mut states.card),
        1 => module_states.deck = std::mem::take(&mut states.deck),
        2 => module_states.note = std::mem::take(&mut states.note),
        3 => module_states.preset = std::mem::take(&mut states.preset),
        4 => module_states.global = states.global.take(),
        _ => unreachable!("unexpected RWKV module {module_id}"),
    }
    module_states
}

fn put_module_states(
    states: &mut ReviewStateMaps,
    module_id: usize,
    mut module_states: ReviewStateMaps,
) {
    match module_id {
        0 => states.card = std::mem::take(&mut module_states.card),
        1 => states.deck = std::mem::take(&mut module_states.deck),
        2 => states.note = std::mem::take(&mut module_states.note),
        3 => states.preset = std::mem::take(&mut module_states.preset),
        4 => states.global = module_states.global.take(),
        _ => unreachable!("unexpected RWKV module {module_id}"),
    }
}

/// The recurrent-state scope a module's streams are keyed by. `None` means
/// the review carries no id for this scope: it sees fresh state and nothing
/// is persisted, matching `ReviewStateMaps::{state_ref, store}`.
fn stream_key(module_id: usize, input: &ReviewInput) -> Option<i64> {
    match module_id {
        0 => Some(input.card_id),
        1 => input.deck_id,
        2 => input.note_id,
        3 => input.preset_id,
        _ => Some(0),
    }
}

fn take_stream_state(
    states: &mut ReviewStateMaps,
    module_id: usize,
    key: i64,
) -> Option<ModuleState> {
    match module_id {
        0 => states.card.remove(&key),
        1 => states.deck.remove(&key),
        2 => states.note.remove(&key),
        3 => states.preset.remove(&key),
        _ => states.global.take(),
    }
}

fn put_stream_state(states: &mut ReviewStateMaps, module_id: usize, key: i64, state: ModuleState) {
    match module_id {
        0 => {
            states.card.insert(key, state);
        }
        1 => {
            states.deck.insert(key, state);
        }
        2 => {
            states.note.insert(key, state);
        }
        3 => {
            states.preset.insert(key, state);
        }
        _ => states.global = Some(state),
    }
}

struct StreamPlan {
    key: Option<i64>,
    rows: Vec<u32>,
}

struct ModulePlan {
    module_id: usize,
    layer_count: usize,
    precision: StatePrecision,
    streams: Vec<StreamPlan>,
    stream_of_row: Vec<u32>,
    prev_row: Vec<Option<u32>>,
}

impl ModulePlan {
    fn build(module_id: usize, module: &RwkvModule, inputs: &[ReviewInput]) -> Self {
        let mut streams: Vec<StreamPlan> = Vec::new();
        let mut stream_of_row = Vec::with_capacity(inputs.len());
        let mut prev_row = Vec::with_capacity(inputs.len());
        let mut stream_by_key: HashMap<i64, u32> = HashMap::new();
        for (row, input) in inputs.iter().enumerate() {
            match stream_key(module_id, input) {
                Some(key) => {
                    let stream_index = *stream_by_key.entry(key).or_insert_with(|| {
                        streams.push(StreamPlan {
                            key: Some(key),
                            rows: Vec::new(),
                        });
                        (streams.len() - 1) as u32
                    });
                    let stream = &mut streams[stream_index as usize];
                    prev_row.push(stream.rows.last().copied());
                    stream.rows.push(row as u32);
                    stream_of_row.push(stream_index);
                }
                None => {
                    streams.push(StreamPlan {
                        key: None,
                        rows: vec![row as u32],
                    });
                    prev_row.push(None);
                    stream_of_row.push((streams.len() - 1) as u32);
                }
            }
        }
        Self {
            module_id,
            layer_count: module.layers.len(),
            precision: module.precision,
            streams,
            stream_of_row,
            prev_row,
        }
    }

    fn validate(&self, states: &ReviewStateMaps) -> io::Result<()> {
        self.streams
            .par_iter()
            .filter_map(|s| s.key)
            .try_for_each(|key| validate_stream(states, self.module_id, key))
    }

    // Keep access to the state maps serial. Individual streams can decode
    // and compact independently, in the same order as the plan.
    fn take_layers(&self, states: &mut ReviewStateMaps) -> io::Result<Vec<Vec<LayerState>>> {
        let initial: Vec<_> = self
            .streams
            .iter()
            .map(|stream| {
                stream
                    .key
                    .and_then(|key| take_stream_state(states, self.module_id, key))
            })
            .collect();
        initial
            .into_par_iter()
            .map(|state| layer_states(state, self.layer_count, self.precision))
            .collect()
    }

    fn store_layers(&self, states: &mut ReviewStateMaps, layers: Vec<Vec<LayerState>>) {
        let compacted: Vec<_> = self
            .streams
            .par_iter()
            .zip_eq(layers)
            .filter_map(|(stream, layers)| {
                let key = stream.key?;
                let state = ModuleState {
                    layers,
                    packed: None,
                }
                .compact(self.precision);
                Some((key, state))
            })
            .collect();
        for (key, state) in compacted {
            put_stream_state(states, self.module_id, key, state);
        }
    }
}

/// Checks every stored state a replay will read before anything changes, so
/// a state that cannot be decoded fails the call without advancing features
/// or states. The caller then discards the cache and replays from scratch.
fn validate_stream_states<'a>(
    states: &ReviewStateMaps,
    inputs: impl Iterator<Item = &'a ReviewInput>,
) -> io::Result<()> {
    let mut seen: [HashSet<i64>; 5] = Default::default();
    for input in inputs {
        for (module_id, seen) in seen.iter_mut().enumerate() {
            let Some(key) = stream_key(module_id, input) else {
                continue;
            };
            if !seen.insert(key) {
                continue;
            }
            validate_stream(states, module_id, key)?;
        }
    }
    Ok(())
}

fn validate_stream(states: &ReviewStateMaps, module_id: usize, key: i64) -> io::Result<()> {
    let state = match module_id {
        0 => states.card.get(&key),
        1 => states.deck.get(&key),
        2 => states.note.get(&key),
        3 => states.preset.get(&key),
        _ => states.global.as_ref(),
    };
    if let Some(state) = state {
        state.validate_for_replay().map_err(|err| {
            io::Error::new(
                err.kind(),
                format!("{err} (RWKV module {module_id} state of id {key})"),
            )
        })?;
    }
    Ok(())
}

fn layer_states(
    initial: Option<ModuleState>,
    layer_count: usize,
    precision: StatePrecision,
) -> io::Result<Vec<LayerState>> {
    let mut layers = match initial {
        Some(state) => state.into_replay_layers(precision)?,
        None => Vec::new(),
    };
    layers.truncate(layer_count);
    while layers.len() < layer_count {
        layers.push(LayerState {
            time: None,
            channel_shift: None,
        });
    }
    Ok(layers)
}

#[allow(clippy::too_many_arguments)]
fn run_module(
    module: &RwkvModule,
    plan: &ModulePlan,
    states: &mut ReviewStateMaps,
    x: &mut [f32],
    mut x_query: Option<&mut [f32]>,
    chunk_size: usize,
    query_recurrence: QueryRecurrence,
    outputs: Option<&[bool]>,
) -> io::Result<()> {
    let rows = x.len() / D_MODEL;
    let mut stream_layers = plan.take_layers(states)?;

    let mut v0 = vec![0.0; rows * D_MODEL];
    let mut v0_query = x_query.as_ref().map(|_| vec![0.0; rows * D_MODEL]);

    for (layer_id, layer) in module.layers.iter().enumerate() {
        run_layer_chunks(LayerChunks {
            layer,
            layer_id,
            plan,
            outputs: outputs.filter(|_| layer_id + 1 == module.layers.len()),
            stream_layers: &mut stream_layers,
            rows,
            chunk_size,
            x,
            v0: &mut v0,
            x_query: x_query.as_deref_mut(),
            v0_query: v0_query.as_deref_mut(),
            query_recurrence,
        });
    }

    plan.store_layers(states, stream_layers);
    Ok(())
}

struct LayerChunks<'a> {
    layer: &'a RwkvLayer,
    layer_id: usize,
    plan: &'a ModulePlan,
    stream_layers: &'a mut [Vec<LayerState>],
    rows: usize,
    chunk_size: usize,
    x: &'a mut [f32],
    v0: &'a mut [f32],
    x_query: Option<&'a mut [f32]>,
    v0_query: Option<&'a mut [f32]>,
    query_recurrence: QueryRecurrence,
    outputs: Option<&'a [bool]>,
}

fn run_layer_chunks(chunks: LayerChunks<'_>) {
    let LayerChunks {
        layer,
        layer_id,
        plan,
        stream_layers,
        rows,
        chunk_size,
        x,
        v0,
        mut x_query,
        mut v0_query,
        query_recurrence,
        outputs,
    } = chunks;

    let mut time_shifts = initial_time_shifts(stream_layers, layer_id);
    let mut chunk_start = 0;
    let mut current = Some(prepare_layer_time_stage(LayerTimeStageInput {
        layer,
        plan,
        outputs,
        time_shifts: &time_shifts,
        chunk_start,
        chunk_rows: chunk_size.min(rows),
        x_snapshot: &x[..chunk_size.min(rows) * D_MODEL],
        v0_snapshot: &v0[..chunk_size.min(rows) * D_MODEL],
        x_query_snapshot: x_query
            .as_deref()
            .map(|x_query| &x_query[..chunk_size.min(rows) * D_MODEL]),
        v0_query_snapshot: v0_query
            .as_deref()
            .map(|v0_query| &v0_query[..chunk_size.min(rows) * D_MODEL]),
        approximate_query_projections: query_recurrence.fast(),
        query_after: query_recurrence.after(),
    }));

    while chunk_start < rows {
        let chunk_end = (chunk_start + chunk_size).min(rows);
        let chunk_layout = ChunkStreamLayout::build(plan, chunk_start, chunk_end);
        let stage = current.take().expect("prepared layer stage");
        let next_chunk_start = chunk_end;
        if next_chunk_start < rows {
            update_time_shifts_for_chunk(&mut time_shifts, &chunk_layout, &stage.x_norm);
            let next_chunk_end = (next_chunk_start + chunk_size).min(rows);
            let next_chunk_rows = next_chunk_end - next_chunk_start;
            // Finishing the current chunk writes only the prefix. The next
            // chunk can read its own activations directly while that runs.
            let start = next_chunk_start * D_MODEL;
            let end = next_chunk_end * D_MODEL;
            let (x_current, x_next) = x[..end].split_at_mut(start);
            let (v0_current, v0_next) = v0[..end].split_at_mut(start);
            let (query_current, query_next) = x_query
                .as_deref_mut()
                .map(|buf| buf[..end].split_at_mut(start))
                .unzip();
            let (v0_query_current, v0_query_next) = v0_query
                .as_deref_mut()
                .map(|buf| buf[..end].split_at_mut(start))
                .unzip();

            let (next, ()) = rayon::join(
                || {
                    prepare_layer_time_stage(LayerTimeStageInput {
                        layer,
                        plan,
                        outputs,
                        time_shifts: &time_shifts,
                        chunk_start: next_chunk_start,
                        chunk_rows: next_chunk_rows,
                        x_snapshot: x_next,
                        v0_snapshot: v0_next,
                        x_query_snapshot: query_next.as_deref(),
                        v0_query_snapshot: v0_query_next.as_deref(),
                        approximate_query_projections: query_recurrence.fast(),
                        query_after: query_recurrence.after(),
                    })
                },
                || {
                    finish_layer_time_stage(LayerTimeStageOutput {
                        layer,
                        layer_id,
                        plan,
                        stream_layers,
                        chunk_layout: &chunk_layout,
                        stage,
                        x: x_current,
                        v0: v0_current,
                        x_query: query_current,
                        v0_query: v0_query_current,
                        query_recurrence,
                        outputs,
                    });
                },
            );
            current = Some(next);
        } else {
            finish_layer_time_stage(LayerTimeStageOutput {
                layer,
                layer_id,
                plan,
                stream_layers,
                chunk_layout: &chunk_layout,
                stage,
                x,
                v0,
                x_query: x_query.as_deref_mut(),
                v0_query: v0_query.as_deref_mut(),
                query_recurrence,
                outputs,
            });
        }

        chunk_start = chunk_end;
    }
}

struct ChunkStreamLayout<'a> {
    chunk_start: usize,
    chunk_rows: usize,
    rows_by_stream: Vec<&'a [u32]>,
    streams: Vec<usize>,
}

impl<'a> ChunkStreamLayout<'a> {
    fn build(plan: &'a ModulePlan, chunk_start: usize, chunk_end: usize) -> Self {
        let mut rows_by_stream: Vec<&[u32]> = vec![&[]; plan.streams.len()];
        let mut streams = Vec::new();
        for (stream_index, stream) in plan.streams.iter().enumerate() {
            let low = stream
                .rows
                .partition_point(|&row| (row as usize) < chunk_start);
            let high = stream
                .rows
                .partition_point(|&row| (row as usize) < chunk_end);
            if low < high {
                rows_by_stream[stream_index] = &stream.rows[low..high];
                streams.push(stream_index);
            }
        }
        Self {
            chunk_start,
            chunk_rows: chunk_end - chunk_start,
            rows_by_stream,
            streams,
        }
    }
}

struct LayerTimeStage {
    chunk_start: usize,
    chunk_rows: usize,
    x_norm: Vec<f32>,
    parts: BulkTimeMixParts,
    parts_query: Option<BulkTimeMixParts>,
}

struct LayerTimeStageInput<'a> {
    layer: &'a RwkvLayer,
    plan: &'a ModulePlan,
    outputs: Option<&'a [bool]>,
    time_shifts: &'a [Option<Vec<f32>>],
    chunk_start: usize,
    chunk_rows: usize,
    x_snapshot: &'a [f32],
    v0_snapshot: &'a [f32],
    x_query_snapshot: Option<&'a [f32]>,
    v0_query_snapshot: Option<&'a [f32]>,
    approximate_query_projections: bool,
    query_after: bool,
}

fn prepare_layer_time_stage(input: LayerTimeStageInput<'_>) -> LayerTimeStage {
    let LayerTimeStageInput {
        layer,
        plan,
        time_shifts,
        outputs,
        chunk_start,
        chunk_rows,
        x_snapshot,
        v0_snapshot,
        x_query_snapshot,
        v0_query_snapshot,
        approximate_query_projections,
        query_after,
    } = input;
    let mixer = &layer.time_mixer;

    let (x_norm, x_norm_query) = if let Some(x_query) = x_query_snapshot {
        let (answer, query) = rayon::join(
            || normed_rows_from(&mixer.layer_norm, x_snapshot, chunk_rows),
            || normed_rows_from(&mixer.layer_norm, x_query, chunk_rows),
        );
        (answer, Some(query))
    } else {
        (
            normed_rows_from(&mixer.layer_norm, x_snapshot, chunk_rows),
            None,
        )
    };

    // Only the final layer can skip readouts. With a channel mixer each
    // selected row also consumes its predecessor, and the final row of
    // every stream must carry its shift to the next chunk.
    let readout = outputs.map(|outputs| {
        let mask = &outputs[chunk_start..chunk_start + chunk_rows];
        if layer.channel_mixer.is_none() {
            return mask.to_vec();
        }
        let mut needed = vec![true; chunk_rows];
        for (index, prev) in plan.prev_row[chunk_start..chunk_start + chunk_rows]
            .iter()
            .enumerate()
        {
            if let Some(prev) = prev.and_then(|row| (row as usize).checked_sub(chunk_start)) {
                needed[prev] = mask[prev] || mask[index];
            }
        }
        needed
    });
    let answer_parts = || {
        time_parts(
            mixer,
            plan,
            time_shifts,
            chunk_start,
            chunk_rows,
            &x_norm,
            &x_norm,
            v0_snapshot,
            readout,
            false,
            false,
        )
    };
    let (parts, parts_query) = if let Some(x_norm_query) = x_norm_query.as_ref() {
        let (answer, query) = rayon::join(answer_parts, || {
            time_parts(
                mixer,
                plan,
                time_shifts,
                chunk_start,
                chunk_rows,
                x_norm_query,
                &x_norm,
                v0_query_snapshot.expect("query v0 buffer"),
                None,
                approximate_query_projections,
                query_after,
            )
        });
        (answer, Some(query))
    } else {
        (answer_parts(), None)
    };

    LayerTimeStage {
        chunk_start,
        chunk_rows,
        x_norm,
        parts,
        parts_query,
    }
}

struct LayerTimeStageOutput<'a> {
    layer: &'a RwkvLayer,
    layer_id: usize,
    plan: &'a ModulePlan,
    stream_layers: &'a mut [Vec<LayerState>],
    chunk_layout: &'a ChunkStreamLayout<'a>,
    stage: LayerTimeStage,
    x: &'a mut [f32],
    v0: &'a mut [f32],
    x_query: Option<&'a mut [f32]>,
    v0_query: Option<&'a mut [f32]>,
    query_recurrence: QueryRecurrence,
    outputs: Option<&'a [bool]>,
}

/// A long deck, preset or global stream can otherwise leave the other
/// workers idle. Each head owns disjoint matrix rows, so the four sweeps
/// preserve the exact single-timestep recurrence without synchronizing
/// between reviews. The projections consume the results in review order.
fn sweep_heads(
    parts: &BulkTimeMixParts,
    rows: &[u32],
    chunk_start: usize,
    matrix: &mut [f32],
    scratch: &mut [f32],
    out: &mut [f32],
) {
    const AREA: usize = HEAD_SIZE * HEAD_SIZE;
    let [r, k, v, w, a, key] = [
        &parts.r,
        &parts.k,
        &parts.v,
        &parts.w,
        &parts.a,
        &parts.k_deformed,
    ]
    .map(|values| values.as_chunks::<HEAD_SIZE>().0);
    let by_head = out.as_chunks_mut::<HEAD_SIZE>().0;
    matrix
        .as_chunks_mut::<AREA>()
        .0
        .par_iter_mut()
        .zip_eq(scratch.as_chunks_mut::<AREA>().0.par_iter_mut())
        .zip_eq(by_head.par_chunks_mut(rows.len()))
        .enumerate()
        .for_each(|(head, ((current, next), outputs))| {
            let (mut current, mut next) = (current, next);
            for (&row, dest) in rows.iter().zip(outputs) {
                let i = (row as usize - chunk_start) * HEADS + head;
                let step = if parts.needs_readout(row as usize - chunk_start) {
                    single_timestep_head::<true>
                } else {
                    single_timestep_head::<false>
                };
                step(
                    &r[i], &k[i], &v[i], &w[i], &a[i], &key[i], current, dest, next,
                );
                std::mem::swap(&mut current, &mut next);
            }
            // After an odd number of swaps, next points at the original buffer.
            if !rows.len().is_multiple_of(2) {
                next.copy_from_slice(current);
            }
        });
}

// Fold the transpose into the normal scatter back to review order.
fn gather_heads(by_head: &[f32], position: usize, dest: &mut [f32]) {
    let rows = by_head.len() / D_MODEL;
    for (head, target) in dest.chunks_exact_mut(HEAD_SIZE).enumerate() {
        let start = (head * rows + position) * HEAD_SIZE;
        target.copy_from_slice(&by_head[start..start + HEAD_SIZE]);
    }
}

fn finish_layer_time_stage(output: LayerTimeStageOutput<'_>) {
    let LayerTimeStageOutput {
        layer,
        layer_id,
        plan,
        stream_layers,
        chunk_layout,
        stage,
        x,
        v0,
        mut x_query,
        v0_query,
        query_recurrence,
        outputs,
    } = output;
    let LayerTimeStage {
        chunk_start,
        chunk_rows,
        x_norm,
        parts,
        parts_query,
    } = stage;
    debug_assert_eq!(chunk_start, chunk_layout.chunk_start);
    debug_assert_eq!(chunk_rows, chunk_layout.chunk_rows);

    if layer_id == 0 {
        fill_v0(
            &mut v0[chunk_start * D_MODEL..(chunk_start + chunk_rows) * D_MODEL],
            &parts,
        );
        if let (Some(v0_query), Some(parts_query)) = (v0_query, &parts_query) {
            fill_v0(
                &mut v0_query[chunk_start * D_MODEL..(chunk_start + chunk_rows) * D_MODEL],
                parts_query,
            );
        }
    }

    let mixer = &layer.time_mixer;

    // Recurrence sweep: sequential within a stream, parallel across streams.
    // Query rows read the pre-review state; only answer rows advance it.
    let mut recurrence = vec![0.0; chunk_rows * D_MODEL];
    let mut recurrence_query = parts_query
        .as_ref()
        .map(|_| vec![0.0; chunk_rows * D_MODEL]);
    // A low-rank state steps several streams together
    // (`lowrank::batch_writes`, the longest of the chunk first), so each
    // step's writes are factored in one batched solve
    // (`round_written_matrices`). Per stream every operation and its order
    // stay those of one stream at a time.
    let group_size = if plan.precision.is_lowrank() {
        lowrank::batch_writes()
    } else {
        1
    };
    let mut order = chunk_layout.streams.clone();
    if group_size > 1 {
        order.sort_by_key(|&stream_index| {
            std::cmp::Reverse(chunk_layout.rows_by_stream[stream_index].len())
        });
    }
    let mut slots: Vec<Option<&mut Vec<LayerState>>> = stream_layers.iter_mut().map(Some).collect();
    let mut streams: Vec<_> = order
        .into_iter()
        .map(|index| {
            let layers = slots[index].take().expect("stream in one group");
            (index, layers)
        })
        .collect();
    drop(slots);
    let group_outs: Vec<_> = streams
        .par_chunks_mut(group_size)
        // Each Rayon job can reuse the buffers of one group. They never
        // outlive this stage or grow with the number of cards in the plan.
        .map_init(Vec::<Vec<f32>>::new, |buffers, group| {
            struct Sweep<'s> {
                stream_index: usize,
                rows: &'s [u32],
                layer_state: &'s mut LayerState,
                matrix: Vec<f32>,
                packed_matrix: Option<precision::PackedMatrix>,
                factors: lowrank::ReplayFactors,
                next_matrix: Vec<f32>,
                query_next_matrix: Vec<f32>,
                outs: Vec<f32>,
                outs_query: Vec<f32>,
            }
            impl Sweep<'_> {
                fn write<'a>(
                    &'a mut self,
                    position: usize,
                    values: &'a [f32],
                    chunk_start: usize,
                    query_after: bool,
                ) -> precision::WrittenMatrix<'a> {
                    let current = self.rows[position];
                    // A later sweep can restore the packed product on demand.
                    let last = position + 1 == self.rows.len();
                    precision::WrittenMatrix {
                        v: row(values, current as usize - chunk_start),
                        values: &mut self.matrix,
                        packed: &mut self.packed_matrix,
                        previous: &self.next_matrix,
                        factors: Some(&mut self.factors),
                        pack: last,
                        reconstruct: query_after || !last,
                    }
                }
            }
            let mut sweeps: Vec<Sweep<'_>> = group
                .iter_mut()
                .map(|(stream_index, layers)| {
                    let stream_rows = chunk_layout.rows_by_stream[*stream_index];
                    let layer_state = &mut layers[layer_id];
                    let mut buffer = || {
                        buffers
                            .pop()
                            .unwrap_or_else(|| vec![0.0; HEADS * HEAD_SIZE * HEAD_SIZE])
                    };
                    let (matrix, packed_matrix) = match layer_state.time.take() {
                        Some(mut time) => {
                            if time.matrix.is_empty() {
                                time.matrix = buffer();
                                time.packed_matrix
                                    .as_ref()
                                    .expect("deferred matrix")
                                    .restore_for_replay(&mut time.matrix);
                            }
                            (
                                time.matrix,
                                time.packed_matrix.filter(|_| plan.precision.is_lowrank()),
                            )
                        }
                        None => {
                            let mut matrix = buffer();
                            matrix.fill(0.0);
                            (matrix, None)
                        }
                    };
                    Sweep {
                        stream_index: *stream_index,
                        rows: stream_rows,
                        layer_state,
                        matrix,
                        packed_matrix,
                        factors: lowrank::ReplayFactors::default(),
                        // Separate source/destination matrices let the
                        // recurrence kernel vectorize, while swapping reuses
                        // both allocations per stream.
                        next_matrix: buffer(),
                        query_next_matrix: if parts_query.is_some()
                            && matches!(query_recurrence, QueryRecurrence::Exact)
                        {
                            buffer()
                        } else {
                            Vec::new()
                        },
                        outs: vec![0.0; stream_rows.len() * D_MODEL],
                        outs_query: if parts_query.is_some() {
                            vec![0.0; stream_rows.len() * D_MODEL]
                        } else {
                            Vec::new()
                        },
                    }
                })
                .collect();
            let mut steps = sweeps.iter().map(|s| s.rows.len()).max().unwrap_or(0);
            let by_head = plan.precision == StatePrecision::F32
                && parts_query.is_none()
                && steps >= 1024
                && rayon::current_num_threads() >= HEADS;
            if by_head {
                // Uncompressed streams have one sweep per group.
                let sweep = &mut sweeps[0];
                sweep_heads(
                    &parts,
                    sweep.rows,
                    chunk_start,
                    &mut sweep.matrix,
                    &mut sweep.next_matrix,
                    &mut sweep.outs,
                );
                steps = 0;
            }
            for position in 0..steps {
                for sweep in sweeps
                    .iter_mut()
                    .filter(|sweep| position < sweep.rows.len())
                {
                    let index = sweep.rows[position] as usize - chunk_start;
                    let out = &mut sweep.outs[position * D_MODEL..(position + 1) * D_MODEL];
                    if let Some(parts_query) =
                        parts_query.as_ref().filter(|_| !query_recurrence.after())
                    {
                        let out_query =
                            &mut sweep.outs_query[position * D_MODEL..(position + 1) * D_MODEL];
                        match query_recurrence {
                            QueryRecurrence::Exact => single_timestep_into::<true>(
                                row(&parts_query.r, index),
                                row(&parts_query.k, index),
                                row(&parts_query.v, index),
                                row(&parts_query.w, index),
                                row(&parts_query.a, index),
                                row(&parts_query.k_deformed, index),
                                &sweep.matrix,
                                out_query,
                                &mut sweep.query_next_matrix,
                            ),
                            QueryRecurrence::Fast | QueryRecurrence::FastAfter => {
                                single_timestep_query_fast_into(
                                    row(&parts_query.r, index),
                                    row(&parts_query.k, index),
                                    row(&parts_query.v, index),
                                    row(&parts_query.w, index),
                                    row(&parts_query.a, index),
                                    row(&parts_query.k_deformed, index),
                                    Some(&sweep.matrix),
                                    out_query,
                                )
                            }
                        }
                    }
                    let step = if parts.needs_readout(index) {
                        single_timestep_into::<true>
                    } else {
                        single_timestep_into::<false>
                    };
                    step(
                        row(&parts.r, index),
                        row(&parts.k, index),
                        row(&parts.v, index),
                        row(&parts.w, index),
                        row(&parts.a, index),
                        row(&parts.k_deformed, index),
                        &sweep.matrix,
                        out,
                        &mut sweep.next_matrix,
                    );
                    std::mem::swap(&mut sweep.matrix, &mut sweep.next_matrix);
                }
                let query_after = query_recurrence.after();
                if plan.precision == StatePrecision::F32 && !query_after {
                    continue;
                }
                if let [sweep] = sweeps.as_mut_slice() {
                    plan.precision.round_written_matrices(&mut [sweep.write(
                        position,
                        &parts.v,
                        chunk_start,
                        query_after,
                    )]);
                } else {
                    let mut writes: Vec<_> = sweeps
                        .iter_mut()
                        .filter(|sweep| position < sweep.rows.len())
                        .map(|sweep| sweep.write(position, &parts.v, chunk_start, query_after))
                        .collect();
                    plan.precision.round_written_matrices(&mut writes);
                }
                if query_recurrence.after() {
                    if let Some(parts_query) = &parts_query {
                        for sweep in sweeps
                            .iter_mut()
                            .filter(|sweep| position < sweep.rows.len())
                        {
                            let index = sweep.rows[position] as usize - chunk_start;
                            let out_query =
                                &mut sweep.outs_query[position * D_MODEL..(position + 1) * D_MODEL];
                            single_timestep_query_fast_into(
                                row(&parts_query.r, index),
                                row(&parts_query.k, index),
                                row(&parts_query.v, index),
                                row(&parts_query.w, index),
                                row(&parts_query.a, index),
                                row(&parts_query.k_deformed, index),
                                plan.streams[sweep.stream_index]
                                    .key
                                    .map(|_| sweep.matrix.as_slice()),
                                out_query,
                            );
                        }
                    }
                }
            }
            sweeps
                .into_iter()
                .map(|mut sweep| {
                    buffers.push(sweep.next_matrix);
                    if !sweep.query_next_matrix.is_empty() {
                        buffers.push(sweep.query_next_matrix);
                    }
                    if plan.precision.is_lowrank() {
                        debug_assert!(sweep.packed_matrix.is_some());
                        buffers.push(std::mem::take(&mut sweep.matrix));
                    }
                    // An input already in dense form can contribute an extra
                    // allocation. Keep at most current, next and query per lane.
                    buffers.truncate(3 * group_size);
                    if plan.streams[sweep.stream_index].key.is_some() {
                        let last = *sweep.rows.last().unwrap() as usize - chunk_start;
                        sweep.layer_state.time = Some(TimeState {
                            x_shift: row(&x_norm, last).to_vec(),
                            matrix: sweep.matrix,
                            packed_matrix: sweep.packed_matrix,
                        });
                    }
                    (sweep.stream_index, sweep.outs, sweep.outs_query, by_head)
                })
                .collect::<Vec<_>>()
        })
        .collect();
    drop(streams);
    for (stream_index, outs, outs_query, by_head) in group_outs.into_iter().flatten() {
        for (position, &stream_row) in chunk_layout.rows_by_stream[stream_index].iter().enumerate()
        {
            let index = stream_row as usize - chunk_start;
            let dest = &mut recurrence[index * D_MODEL..(index + 1) * D_MODEL];
            if by_head {
                gather_heads(&outs, position, dest);
            } else {
                dest.copy_from_slice(row(&outs, position));
            }
            if let Some(recurrence_query) = &mut recurrence_query {
                recurrence_query[index * D_MODEL..(index + 1) * D_MODEL]
                    .copy_from_slice(&outs_query[position * D_MODEL..(position + 1) * D_MODEL]);
            }
        }
    }

    let outputs = outputs.map(|mask| &mask[chunk_start..chunk_start + chunk_rows]);
    // Time mixer, pointwise post-recurrence stage.
    let time_out = time_outputs(
        mixer,
        &parts,
        &recurrence,
        x,
        chunk_start,
        chunk_rows,
        false,
        parts.readout.as_deref(),
    );
    let time_out_query = parts_query.as_ref().map(|parts_query| {
        time_outputs(
            mixer,
            parts_query,
            recurrence_query.as_ref().expect("query recurrence"),
            x_query.as_deref().expect("query trunk"),
            chunk_start,
            chunk_rows,
            query_recurrence.fast(),
            None,
        )
    });

    // Channel mixer. Shift states must stay pre-chunk until both lanes have
    // resolved their shifts.
    let Some(cm) = &layer.channel_mixer else {
        x[chunk_start * D_MODEL..(chunk_start + chunk_rows) * D_MODEL].copy_from_slice(&time_out);
        if let (Some(x_query), Some(out)) = (x_query, time_out_query) {
            x_query[chunk_start * D_MODEL..(chunk_start + chunk_rows) * D_MODEL]
                .copy_from_slice(&out);
        }
        return;
    };
    let cm_norm = normed_rows_from(&cm.layer_norm, &time_out, chunk_rows);
    let cm_norm_query = time_out_query
        .as_ref()
        .map(|time_out_query| normed_rows_from(&cm.layer_norm, time_out_query, chunk_rows));

    channel_outputs(
        cm,
        layer_id,
        plan,
        stream_layers,
        chunk_start,
        chunk_rows,
        &cm_norm,
        &cm_norm,
        &time_out,
        x,
        false,
        false,
        outputs,
    );
    if let Some(cm_norm_query) = &cm_norm_query {
        channel_outputs(
            cm,
            layer_id,
            plan,
            stream_layers,
            chunk_start,
            chunk_rows,
            cm_norm_query,
            &cm_norm,
            time_out_query.as_ref().expect("query time out"),
            x_query.take().expect("query trunk"),
            query_recurrence.fast(),
            query_recurrence.after(),
            None,
        );
    }

    for &stream_index in &chunk_layout.streams {
        if plan.streams[stream_index].key.is_none() {
            continue;
        }
        let stream_rows = chunk_layout.rows_by_stream[stream_index];
        let last = *stream_rows.last().unwrap() as usize - chunk_start;
        stream_layers[stream_index][layer_id].channel_shift = Some(row(&cm_norm, last).to_vec());
    }
}

fn initial_time_shifts(
    stream_layers: &mut [Vec<LayerState>],
    layer_id: usize,
) -> Vec<Option<Vec<f32>>> {
    stream_layers
        .iter_mut()
        .map(|layers| {
            layers[layer_id]
                .time
                .as_mut()
                .map(|time| std::mem::take(&mut time.x_shift))
        })
        .collect()
}

fn update_time_shifts_for_chunk(
    time_shifts: &mut [Option<Vec<f32>>],
    chunk_layout: &ChunkStreamLayout<'_>,
    x_norm: &[f32],
) {
    for &stream_index in &chunk_layout.streams {
        let stream_rows = chunk_layout.rows_by_stream[stream_index];
        if stream_rows.is_empty() {
            continue;
        }
        let last = *stream_rows.last().unwrap() as usize - chunk_layout.chunk_start;
        time_shifts[stream_index] = Some(row(x_norm, last).to_vec());
    }
}

fn normed_rows_from(norm: &Norm, buffer: &[f32], chunk_rows: usize) -> Vec<f32> {
    let block = LINEAR_BLOCK_ROWS * D_MODEL;
    let mut out = vec![0.0; chunk_rows * D_MODEL];
    out.par_chunks_mut(block)
        .zip_eq(buffer.par_chunks(block))
        .for_each(|(output, input)| norm.apply_batch_into(input, output));
    out
}

/// Per-chunk struct-of-arrays buffers for the time mixer's pre-recurrence
/// parts. Each field holds `rows * D_MODEL` values, row-major, so the blocked
/// projection kernels can write rows contiguously.
struct BulkTimeMixParts {
    // All rows update the matrix. Only these rows need r, g and the output dot product.
    readout: Option<Vec<bool>>,
    r: Vec<f32>,
    k: Vec<f32>,
    v: Vec<f32>,
    w: Vec<f32>,
    a: Vec<f32>,
    k_deformed: Vec<f32>,
    g: Vec<f32>,
    next_v0: Vec<f32>,
}

impl BulkTimeMixParts {
    fn needs_readout(&self, index: usize) -> bool {
        self.readout.as_ref().is_none_or(|mask| mask[index])
    }

    fn zeroed(rows: usize) -> Self {
        Self {
            readout: None,
            r: vec![0.0; rows * D_MODEL],
            k: vec![0.0; rows * D_MODEL],
            v: vec![0.0; rows * D_MODEL],
            w: vec![0.0; rows * D_MODEL],
            a: vec![0.0; rows * D_MODEL],
            k_deformed: vec![0.0; rows * D_MODEL],
            g: vec![0.0; rows * D_MODEL],
            next_v0: vec![0.0; rows * D_MODEL],
        }
    }
}

/// One `LINEAR_BLOCK_ROWS`-row block's mutable view over every
/// `BulkTimeMixParts` field.
struct PartsBlockMut<'a> {
    r: &'a mut [f32],
    k: &'a mut [f32],
    v: &'a mut [f32],
    w: &'a mut [f32],
    a: &'a mut [f32],
    k_deformed: &'a mut [f32],
    g: &'a mut [f32],
    next_v0: &'a mut [f32],
}

fn fill_v0(v0: &mut [f32], parts: &BulkTimeMixParts) {
    v0.copy_from_slice(&parts.next_v0);
}

/// Resolves the one-step shift value for a row: the previous same-stream row
/// in this chunk, the persisted stream state, or the row's own normed value
/// when the stream has no state yet.
fn resolve_shift<'a>(
    plan: &ModulePlan,
    row_index: usize,
    chunk_start: usize,
    previous_chunk_values: &'a [f32],
    own: &'a [f32],
    stream_state: impl FnOnce(usize) -> Option<&'a [f32]>,
) -> &'a [f32] {
    match plan.prev_row[row_index] {
        Some(previous) if (previous as usize) >= chunk_start => {
            row(previous_chunk_values, previous as usize - chunk_start)
        }
        _ => {
            let stream_index = plan.stream_of_row[row_index] as usize;
            stream_state(stream_index).unwrap_or(own)
        }
    }
}

/// Fresh streams mix against their own unrounded activation. Only a previous
/// answer's persisted shift is truncated, including answers in this chunk.
fn compact_shift<'a>(
    plan: &ModulePlan,
    row_index: usize,
    shift: &'a [f32],
    rounded: &'a mut [f32; D_MODEL],
) -> &'a [f32] {
    if plan.precision == StatePrecision::F32 || plan.prev_row[row_index].is_none() {
        // A stream may have state from an earlier outer call even with no
        // preceding row here. Those shifts were already packed on that call.
        return shift;
    }
    rounded.copy_from_slice(shift);
    plan.precision.round_shift(rounded);
    rounded
}

#[allow(clippy::too_many_arguments)]
fn time_parts(
    mixer: &TimeMixer,
    plan: &ModulePlan,
    time_shifts: &[Option<Vec<f32>>],
    chunk_start: usize,
    chunk_rows: usize,
    x_norm: &[f32],
    x_norm_answer: &[f32],
    v0: &[f32],
    readout: Option<Vec<bool>>,
    approximate_projections: bool,
    query_after: bool,
) -> BulkTimeMixParts {
    let mut parts = BulkTimeMixParts::zeroed(chunk_rows);
    let block_size = LINEAR_BLOCK_ROWS * D_MODEL;
    parts
        .r
        .par_chunks_mut(block_size)
        .zip(parts.k.par_chunks_mut(block_size))
        .zip(parts.v.par_chunks_mut(block_size))
        .zip(parts.w.par_chunks_mut(block_size))
        .zip(parts.a.par_chunks_mut(block_size))
        .zip(parts.k_deformed.par_chunks_mut(block_size))
        .zip(parts.g.par_chunks_mut(block_size))
        .zip(parts.next_v0.par_chunks_mut(block_size))
        .enumerate()
        .for_each(
            |(block_index, (((((((r, k), v), w), a), k_deformed), g), next_v0))| {
                time_parts_block(
                    mixer,
                    plan,
                    time_shifts,
                    chunk_start,
                    block_index * LINEAR_BLOCK_ROWS,
                    x_norm,
                    x_norm_answer,
                    v0,
                    readout.as_deref(),
                    approximate_projections,
                    query_after,
                    PartsBlockMut {
                        r,
                        k,
                        v,
                        w,
                        a,
                        k_deformed,
                        g,
                        next_v0,
                    },
                );
            },
        );
    parts.readout = readout;
    parts
}

/// Computes the time-mix parts for one block of rows. Every projection runs
/// through the blocked `Linear` kernel, which performs the identical
/// per-output-element operation sequence as the per-row path, so results stay
/// bit-identical; only the loop order over rows changes.
#[allow(clippy::too_many_arguments)]
fn time_parts_block(
    mixer: &TimeMixer,
    plan: &ModulePlan,
    time_shifts: &[Option<Vec<f32>>],
    chunk_start: usize,
    block_start: usize,
    x_norm: &[f32],
    x_norm_answer: &[f32],
    v0: &[f32],
    readout: Option<&[bool]>,
    approximate_projections: bool,
    query_after: bool,
    block: PartsBlockMut<'_>,
) {
    let rows = block.r.len() / D_MODEL;
    debug_assert!(rows <= LINEAR_BLOCK_ROWS);

    // The shift source per row is fixed for the whole layer, so resolve it
    // once and reuse it for every lerp mix.
    let mut shifts: [&[f32]; LINEAR_BLOCK_ROWS] = [&[]; LINEAR_BLOCK_ROWS];
    let mut rounded_shifts = [[0.0; D_MODEL]; LINEAR_BLOCK_ROWS];
    for (index, (shift, rounded)) in shifts
        .iter_mut()
        .zip(&mut rounded_shifts)
        .enumerate()
        .take(rows)
    {
        let own = row(x_norm, block_start + index);
        if query_after {
            let row_index = chunk_start + block_start + index;
            let has_state = plan.streams[plan.stream_of_row[row_index] as usize]
                .key
                .is_some();
            *shift = if has_state {
                row(x_norm_answer, block_start + index)
            } else {
                own
            };
            if has_state && plan.precision != StatePrecision::F32 {
                rounded.copy_from_slice(shift);
                plan.precision.round_shift(rounded);
                *shift = rounded;
            }
        } else {
            *shift = resolve_shift(
                plan,
                chunk_start + block_start + index,
                chunk_start,
                x_norm_answer,
                own,
                |stream_index| time_shifts[stream_index].as_deref(),
            );
            *shift = compact_shift(plan, chunk_start + block_start + index, shift, rounded);
        }
    }
    let mix = |mix_id: usize, index: usize, out: &mut [f32]| {
        fill_time_mixed(
            &mixer.rkvdag_lerp,
            mix_id,
            row(x_norm, block_start + index),
            shifts[index],
            out,
        );
    };
    let mut mixed = [0.0f32; LINEAR_BLOCK_ROWS * D_MODEL];
    let mixed = &mut mixed[..rows * D_MODEL];

    // Gather only readout rows into the front of the block. Scatter in
    // reverse so that a destination cannot overwrite a later source.
    let mut ids = [0; LINEAR_BLOCK_ROWS];
    let mut count = rows;
    if let Some(mask) = readout {
        count = 0;
        for index in 0..rows {
            if mask[block_start + index] {
                ids[count] = index;
                count += 1;
            }
        }
    }
    let fill_mixed = |mix_id, mixed: &mut [f32]| {
        let compact = mixed.len() != rows * D_MODEL;
        for (index, dest) in mixed.chunks_exact_mut(D_MODEL).enumerate() {
            mix(mix_id, if compact { ids[index] } else { index }, dest);
        }
    };
    if count > 0 {
        let mixed = &mut mixed[..count * D_MODEL];
        fill_mixed(0, mixed);
        mixer.w_r.apply_block_approx_into(
            mixed,
            &mut block.r[..count * D_MODEL],
            count,
            approximate_projections,
        );
        fill_mixed(5, mixed);
        let mut g_hidden = [0.0f32; LINEAR_BLOCK_ROWS * 16];
        let g_hidden = &mut g_hidden[..count * mixer.lora_a_g.output];
        mixer.lora_a_g.apply_block_into(mixed, g_hidden, count);
        sigmoid_in_place(g_hidden);
        mixer
            .lora_b_g
            .apply_block_into(g_hidden, &mut block.g[..count * D_MODEL], count);
        if count != rows {
            for (source, &dest) in ids[..count].iter().enumerate().rev() {
                let range = source * D_MODEL..(source + 1) * D_MODEL;
                block.r.copy_within(range.clone(), dest * D_MODEL);
                block.g.copy_within(range, dest * D_MODEL);
            }
        }
    }

    fill_mixed(1, mixed);
    mixer
        .w_k
        .apply_block_approx_into(mixed, block.k, rows, approximate_projections);

    fill_mixed(6, mixed);
    let mut k_scale = [0.0f32; LINEAR_BLOCK_ROWS * HEADS];
    let k_scale = &mut k_scale[..rows * HEADS];
    mixer.k_scale_linear.apply_block_into(mixed, k_scale, rows);
    sigmoid_in_place(k_scale);

    fill_mixed(7, mixed);
    let mut v_scale = [0.0f32; LINEAR_BLOCK_ROWS * HEADS];
    let v_scale = &mut v_scale[..rows * HEADS];
    mixer.v_scale_linear.apply_block_into(mixed, v_scale, rows);
    sigmoid_in_place(v_scale);

    fill_mixed(2, mixed);
    if mixer.layer_id == 0 {
        mixer
            .w_v
            .apply_block_approx_into(mixed, block.v, rows, approximate_projections);
        block.next_v0.copy_from_slice(block.v);
    } else {
        mixer.v_lora.apply_sigmoid_block_into(mixed, block.v, rows);
        let mut w_v = [0.0f32; LINEAR_BLOCK_ROWS * D_MODEL];
        let w_v = &mut w_v[..rows * D_MODEL];
        mixer
            .w_v
            .apply_block_approx_into(mixed, w_v, rows, approximate_projections);
        for index in 0..rows {
            let range = index * D_MODEL..(index + 1) * D_MODEL;
            let v0_row = row(v0, block_start + index);
            for ((value, &w_v_value), &v0_value) in block.v[range.clone()]
                .iter_mut()
                .zip(&w_v[range.clone()])
                .zip(v0_row)
            {
                *value = lerp(w_v_value, v0_value, *value);
            }
        }
    }

    fill_mixed(4, mixed);
    mixer.a_lora.apply_sigmoid_block_into(mixed, block.a, rows);

    fill_mixed(3, mixed);
    mixer.d_lora.apply_tanh_block_into(mixed, block.w, rows);
    for value in block.w.iter_mut() {
        let d = -0.5 - softplus(-*value);
        *value = (-d.exp()).exp();
    }

    for index in 0..rows {
        let range = index * D_MODEL..(index + 1) * D_MODEL;
        let scales = index * HEADS..(index + 1) * HEADS;
        normalize_scale_heads_in_place(&mut block.k[range.clone()], &k_scale[scales.clone()]);
        normalize_scale_heads_in_place(&mut block.v[range.clone()], &v_scale[scales]);

        block.k_deformed[range.clone()].copy_from_slice(&block.k[range.clone()]);
        for channel in range {
            block.k[channel] *= block.a[channel];
        }
    }
}

/// Keep projection blocks full even when only a few outputs are needed.
fn output_blocks(
    out: &mut [f32],
    mask: Option<&[bool]>,
    project: impl Fn(usize, Option<&[usize]>, &mut [f32]) + Sync,
) {
    let block = LINEAR_BLOCK_ROWS * D_MODEL;
    if let Some(mask) = mask {
        let selected: Vec<_> = mask
            .iter()
            .enumerate()
            .filter_map(|(i, &keep)| keep.then_some(i))
            .collect();
        let mut compact = vec![0.0; selected.len() * D_MODEL];
        compact
            .par_chunks_mut(block)
            .zip_eq(selected.par_chunks(LINEAR_BLOCK_ROWS))
            .for_each(|(dest, rows)| project(0, Some(rows), dest));
        for (src, dest) in compact.chunks_exact(D_MODEL).zip(selected) {
            out[dest * D_MODEL..(dest + 1) * D_MODEL].copy_from_slice(src);
        }
    } else {
        out.par_chunks_mut(block)
            .enumerate()
            .for_each(|(i, dest)| project(i * LINEAR_BLOCK_ROWS, None, dest));
    }
}

#[allow(clippy::too_many_arguments)]
fn time_outputs(
    mixer: &TimeMixer,
    parts: &BulkTimeMixParts,
    recurrence: &[f32],
    trunk: &[f32],
    chunk_start: usize,
    chunk_rows: usize,
    approximate_projections: bool,
    mask: Option<&[bool]>,
) -> Vec<f32> {
    let mut out = vec![0.0; chunk_rows * D_MODEL];
    output_blocks(&mut out, mask, |block_start, selected, out_block| {
        let rows = out_block.len() / D_MODEL;
        let mut gated = [0.0f32; LINEAR_BLOCK_ROWS * D_MODEL];
        let gated = &mut gated[..rows * D_MODEL];
        let src = if let Some(selected) = selected {
            for (dest, &index) in out_block.chunks_exact_mut(D_MODEL).zip(selected) {
                dest.copy_from_slice(row(recurrence, index));
            }
            &*out_block
        } else {
            &recurrence[block_start * D_MODEL..(block_start + rows) * D_MODEL]
        };
        mixer.out_group_norm.apply_batch_into(src, gated);
        for index in 0..rows {
            let chunk_index = selected.map_or(block_start + index, |ids| ids[index]);
            bonus_gate_in_place(
                &mut gated[index * D_MODEL..(index + 1) * D_MODEL],
                row(&parts.r, chunk_index),
                &mixer.bonus,
                row(&parts.k, chunk_index),
                row(&parts.v, chunk_index),
                row(&parts.g, chunk_index),
            );
        }
        mixer
            .w_o
            .apply_block_approx_into(gated, out_block, rows, approximate_projections);
        for index in 0..rows {
            let input = row(
                trunk,
                chunk_start + selected.map_or(block_start + index, |ids| ids[index]),
            );
            for channel in 0..D_MODEL {
                out_block[index * D_MODEL + channel] += input[channel];
            }
        }
    });
    out
}

#[allow(clippy::too_many_arguments)]
fn channel_outputs(
    cm: &ChannelMixer,
    layer_id: usize,
    plan: &ModulePlan,
    stream_layers: &[Vec<LayerState>],
    chunk_start: usize,
    chunk_rows: usize,
    cm_norm: &[f32],
    cm_norm_answer: &[f32],
    time_out: &[f32],
    trunk: &mut [f32],
    approximate_projections: bool,
    query_after: bool,
    mask: Option<&[bool]>,
) {
    output_blocks(
        &mut trunk[chunk_start * D_MODEL..(chunk_start + chunk_rows) * D_MODEL],
        mask,
        |block_start, selected, trunk_block| {
            let rows = trunk_block.len() / D_MODEL;
            let mut mixed = [0.0f32; LINEAR_BLOCK_ROWS * D_MODEL];
            let mixed = &mut mixed[..rows * D_MODEL];
            for index in 0..rows {
                let chunk_index = selected.map_or(block_start + index, |ids| ids[index]);
                let own = row(cm_norm, chunk_index);
                let mut rounded_shift = [0.0; D_MODEL];
                let x_shift = if query_after {
                    let row_index = chunk_start + chunk_index;
                    let has_state = plan.streams[plan.stream_of_row[row_index] as usize]
                        .key
                        .is_some();
                    let shift = if has_state {
                        row(cm_norm_answer, chunk_index)
                    } else {
                        own
                    };
                    if has_state && plan.precision != StatePrecision::F32 {
                        rounded_shift.copy_from_slice(shift);
                        plan.precision.round_shift(&mut rounded_shift);
                        &rounded_shift
                    } else {
                        shift
                    }
                } else {
                    let shift = resolve_shift(
                        plan,
                        chunk_start + chunk_index,
                        chunk_start,
                        cm_norm_answer,
                        own,
                        |stream_index| {
                            stream_layers[stream_index][layer_id]
                                .channel_shift
                                .as_deref()
                        },
                    );
                    compact_shift(plan, chunk_start + chunk_index, shift, &mut rounded_shift)
                };
                let out = &mut mixed[index * D_MODEL..(index + 1) * D_MODEL];
                for channel in 0..D_MODEL {
                    out[channel] = lerp(own[channel], x_shift[channel], cm.lerp_k[channel]);
                }
            }

            let channel_dim = cm.w_k.output;
            debug_assert!(channel_dim <= 256);
            let mut k = [0.0f32; LINEAR_BLOCK_ROWS * 256];
            let k = &mut k[..rows * channel_dim];
            cm.w_k
                .apply_block_approx_into(mixed, k, rows, approximate_projections);
            for value in k.iter_mut() {
                *value = value.max(0.0).powi(2);
            }
            cm.w_v
                .apply_block_approx_into(k, trunk_block, rows, approximate_projections);
            for index in 0..rows {
                let input = row(
                    time_out,
                    selected.map_or(block_start + index, |ids| ids[index]),
                );
                for channel in 0..D_MODEL {
                    trunk_block[index * D_MODEL + channel] += input[channel];
                }
            }
        },
    );
}

fn fill_time_mixed(
    lerp_values: &[f32],
    mix_id: usize,
    x: &[f32],
    x_shift: &[f32],
    mixed: &mut [f32],
) {
    debug_assert_eq!(mixed.len(), D_MODEL);
    let lerp_offset = mix_id * D_MODEL;
    for channel in 0..D_MODEL {
        mixed[channel] = lerp(
            x[channel],
            x_shift[channel],
            lerp_values[lerp_offset + channel],
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bulk_state_only_head_sweeps_match_timesteps() {
        let mut parts = BulkTimeMixParts::zeroed(9);
        for (seed, values) in [
            &mut parts.r,
            &mut parts.k,
            &mut parts.v,
            &mut parts.w,
            &mut parts.a,
            &mut parts.k_deformed,
        ]
        .into_iter()
        .enumerate()
        {
            for (i, value) in values.iter_mut().enumerate() {
                *value = ((i * 13 + seed * 17) % 101) as f32 * 0.001;
            }
        }
        // A nonzero chunk offset, interleaved streams, and both possible
        // destinations of the final matrix after swapping scratch buffers.
        let rows = [10, 12, 13, 16, 18];
        let sparse = (0..9).map(|i| i % 3 != 0).collect::<Vec<_>>();
        for (rows, mask) in [
            (&rows[..4], None),
            (&rows[..], None),
            (&rows[..4], Some(sparse.clone())),
            (&rows[..], Some(sparse)),
        ] {
            parts.readout = mask;
            let mut matrix = vec![0.25; HEADS * HEAD_SIZE * HEAD_SIZE];
            let mut expected = matrix.clone();
            let mut scratch = vec![0.0; matrix.len()];
            let mut out = vec![0.0; rows.len() * D_MODEL];
            sweep_heads(&parts, rows, 10, &mut matrix, &mut scratch, &mut out);
            for (position, &index) in rows.iter().enumerate() {
                let mut actual = [0.0; D_MODEL];
                gather_heads(&out, position, &mut actual);
                let i = index as usize - 10;
                let mut reference = [0.0; D_MODEL];
                single_timestep_into::<true>(
                    row(&parts.r, i),
                    row(&parts.k, i),
                    row(&parts.v, i),
                    row(&parts.w, i),
                    row(&parts.a, i),
                    row(&parts.k_deformed, i),
                    &expected,
                    &mut reference,
                    &mut scratch,
                );
                if parts.needs_readout(i) {
                    assert_eq!(actual, reference);
                } else {
                    assert_eq!(actual, [0.0; D_MODEL]);
                }
                std::mem::swap(&mut expected, &mut scratch);
            }
            assert_eq!(matrix, expected);
        }
    }

    #[cfg(all(target_arch = "aarch64", target_os = "macos"))]
    #[test]
    fn larger_chunks_are_limited_to_multicore_big_state_rebuilds() {
        for (threads, expected) in [
            (1, BULK_CHUNK_ROWS),
            (2, if SMALL_MODEL { BULK_CHUNK_ROWS } else { 16_384 }),
        ] {
            let pool = rayon::ThreadPoolBuilder::new()
                .num_threads(threads)
                .build()
                .unwrap();
            pool.install(|| {
                assert_eq!(warm_up_chunk_rows(BULK_CHUNK_ROWS, false), BULK_CHUNK_ROWS);
                assert_eq!(warm_up_chunk_rows(16_384, true), BULK_CHUNK_ROWS);
                assert_eq!(warm_up_chunk_rows(16_384, false), expected);
            });
        }
    }
}
