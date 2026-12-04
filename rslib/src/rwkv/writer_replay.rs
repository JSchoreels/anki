// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The state-only replay of a model with a shared writer (`writer.rs`; the
//! shared-bottleneck write-back suggested by Logic, Anki RWKV Discord).
//!
//! Each answer's write reads `h_sup`, the residual stream after the source
//! step (user:0), and goes into the card, deck and note layer-0 states. The
//! deck's next answer is usually the next row, so the trunk up to the source
//! is one chain from row to row: deck:0 at row t needs the write of row
//! t - 1. The steps up to the source therefore run row by row, with the
//! per-review path's own layer code and the bulk path's state handling
//! (shifts kept unrounded and rounded when read back, written matrices
//! rounded before they are read again), so the states are the per-review
//! path's bit for bit. What is off the chain runs beside it:
//!
//! - the written matrices' rounding (the low-rank solves) is deferred until the
//!   stream is read again and batched (`round_written_matrices`, each write's
//!   bytes those of one write alone), in parallel tasks;
//! - with two or more threads, a front thread runs card:0 (which reads only the
//!   card's own earlier writes) and deck:0's projections (which read only
//!   card:0's output and the deck's earlier input) one row ahead of the chain,
//!   and rounds the card writes the chain hands back;
//! - the steps after the source read nothing the writer changes in their row
//!   and run layer at a time (`run_layer_chunks`).

use std::sync::mpsc;

use super::*;

/// Written-stream matrices waiting for their rounding.
const PENDING_WRITES: usize = 1_024;
/// Writes per parallel task of a flush (several batched low-rank solves).
const FLUSH_TASK_WRITES: usize = 16;
/// Rows per message between the front thread and the chain (a message per
/// row would wake a parked thread per row).
const PIPELINE_BATCH: usize = 64;
/// Messages the front thread may run ahead of the chain.
const PIPELINE_DEPTH: usize = 4;

/// A written stream's layer-0 time state after the answer's update and the
/// write, before its rounding.
struct PendingWrite {
    module_id: usize,
    stream_index: usize,
    time: TimeState,
    deferred: DeferredRound,
    v2: [f32; D_MODEL],
}

/// Written matrices waiting for their rounding, per module and stream.
struct Pending {
    writes: Vec<PendingWrite>,
    streams: [Vec<bool>; 3],
}

impl Pending {
    fn new(plans: &[ModulePlan]) -> Self {
        Self {
            writes: Vec::new(),
            streams: std::array::from_fn(|id| vec![false; plans[id].streams.len()]),
        }
    }

    fn holds(&self, module_id: usize, stream_index: usize) -> bool {
        self.streams[module_id][stream_index]
    }

    fn push(&mut self, write: PendingWrite) {
        self.streams[write.module_id][write.stream_index] = true;
        self.writes.push(write);
    }

    /// Rounds every pending matrix (in parallel tasks; the low-rank solves
    /// batched) and hands each back to `put`.
    fn flush(&mut self, model: &SrsModel, mut put: impl FnMut(usize, usize, TimeState)) {
        if self.writes.is_empty() {
            return;
        }
        let round = |chunk: &mut [PendingWrite]| {
            for module_id in 0..3 {
                let precision = model.modules[module_id].precision;
                let mut writes: Vec<precision::WrittenMatrix<'_>> = chunk
                    .iter_mut()
                    .filter(|write| write.module_id == module_id)
                    .map(|write| precision::WrittenMatrix {
                        values: &mut write.time.matrix,
                        packed: &mut write.time.packed_matrix,
                        previous: write.deferred.previous(),
                        v: &write.deferred.v,
                        v2: Some(&write.v2),
                    })
                    .collect();
                if !writes.is_empty() {
                    precision.round_written_matrices(&mut writes);
                }
            }
        };
        if self.writes.len() > FLUSH_TASK_WRITES && rayon::current_num_threads() > 1 {
            self.writes
                .par_chunks_mut(FLUSH_TASK_WRITES)
                .for_each(round);
        } else {
            round(&mut self.writes);
        }
        for write in self.writes.drain(..) {
            self.streams[write.module_id][write.stream_index] = false;
            put(write.module_id, write.stream_index, write.time);
        }
    }
}

/// See the module documentation.
pub(super) fn run_writer_sweep(
    model: &SrsModel,
    inputs: &[ReviewInput],
    states: &mut ReviewStateMaps,
    x: &mut [f32],
    chunk_size: usize,
) -> io::Result<()> {
    let writer = model.writer.as_ref().expect("a shared writer");
    let rows = inputs.len();
    let plans: Vec<_> = model
        .modules
        .iter()
        .enumerate()
        .map(|(id, module)| {
            let mut plan = ModulePlan::build(id, inputs);
            plan.precision = module.precision;
            plan
        })
        .collect();
    let mut layers: Vec<Vec<Vec<LayerState>>> = plans
        .iter()
        .enumerate()
        .map(|(id, plan)| {
            plan.streams
                .iter()
                .map(|stream| {
                    layer_states(
                        stream
                            .key
                            .and_then(|key| take_stream_state(states, id, key)),
                        model.modules[id].layers.len(),
                    )
                })
                .collect::<io::Result<Vec<_>>>()
        })
        .collect::<io::Result<_>>()?;
    let steps = model.layer_plan.steps;
    let source = steps
        .iter()
        .position(|&step| step == writer.source)
        .expect("the writer's source is a step");
    let (sweep_steps, after_steps) = steps.split_at(source + 1);
    // Layer-0 values of the modules with layers after the source.
    let mut v0: [Vec<f32>; 5] = std::array::from_fn(|id| {
        if after_steps.iter().any(|&(module_id, _)| module_id == id) {
            vec![0.0; rows * D_MODEL]
        } else {
            Vec::new()
        }
    });
    let sweep = Sweep {
        model,
        writer,
        plans: &plans,
        steps: sweep_steps,
    };
    if sweep.pipelines() && rows > 1 && rayon::current_num_threads() > 1 {
        sweep.run_pipelined(&mut layers, x, &mut v0);
    } else {
        sweep.run(&mut layers, x, &mut v0);
    }
    let mut v0_query: [Option<Vec<f32>>; 5] = std::array::from_fn(|_| None);
    for &(id, layer_id) in after_steps {
        run_layer_chunks(LayerChunks {
            layer: &model.modules[id].layers[layer_id],
            layer_id,
            plan: &plans[id],
            stream_layers: &mut layers[id],
            rows,
            chunk_size,
            x,
            v0: &mut v0[id],
            x_query: None,
            v0_query: v0_query[id].as_deref_mut(),
            query_recurrence: QueryRecurrence::Fast,
        });
    }
    for (id, plan) in plans.iter().enumerate() {
        for (stream, layers) in plan.streams.iter().zip(std::mem::take(&mut layers[id])) {
            if let Some(key) = stream.key {
                put_stream_state(
                    states,
                    id,
                    key,
                    ModuleState {
                        layers,
                        packed: None,
                    }
                    .compact(model.modules[id].precision),
                );
            }
        }
    }
    Ok(())
}

struct Sweep<'a> {
    model: &'a SrsModel,
    writer: &'a writer::SharedWriter,
    plans: &'a [ModulePlan],
    /// The steps up to and including the source.
    steps: &'a [(usize, usize)],
}

/// A shift this call wrote is read back rounded, as stored.
fn settle_read(plan: &ModulePlan, row_index: usize, state: &mut LayerState) {
    let precision = plan.precision;
    if precision != StatePrecision::F32 && plan.prev_row[row_index].is_some() {
        if let Some(time) = &mut state.time {
            precision.round_shift(&mut time.x_shift);
        }
        if let Some(shift) = &mut state.channel_shift {
            precision.round_shift(shift);
        }
    }
}

impl Sweep<'_> {
    /// The front / chain split needs card:0 then deck:0 first, both written,
    /// card:0 the card's only layer before the source, and deck:0's channel
    /// mixer (the six-layer Tiny's plan).
    fn pipelines(&self) -> bool {
        self.steps.len() > 2
            && self.steps[0] == (0, 0)
            && self.steps[1] == (1, 0)
            && self.writer.writes(0)
            && self.writer.writes(1)
            && self.steps[2..].iter().all(|&(module_id, _)| module_id != 0)
            && self.model.modules[1].layers[0].channel_mixer.is_some()
    }

    /// One step of one row (not the deferred-written state's rounding):
    /// returns the step's output and, for a written layer 0, what its
    /// rounding needs.
    fn step(
        &self,
        (module_id, layer_id): (usize, usize),
        row_index: usize,
        x_row: &[f32],
        row_v0: &mut [Vec<f32>; 5],
        stream_layers: &mut [Vec<LayerState>],
        v0: &mut [f32],
    ) -> (Vec<f32>, Option<DeferredRound>) {
        let plan = &self.plans[module_id];
        let stream_index = plan.stream_of_row[row_index] as usize;
        let precision = plan.precision;
        let state = &mut stream_layers[stream_index][layer_id];
        settle_read(plan, row_index, state);
        let defer = layer_id == 0 && self.writer.writes(module_id);
        let mut deferred = DeferredRound::default();
        let (out, value, mut next) = self.model.modules[module_id].layers[layer_id].run_deferred(
            x_row,
            &row_v0[module_id],
            Some(&*state),
            precision,
            defer.then_some(&mut deferred),
        );
        if !defer && !precision.is_lowrank() && precision != StatePrecision::F32 {
            let time = next.time.as_mut().expect("a time state");
            precision.round_written_matrix(&mut time.matrix, &mut time.packed_matrix, &[], &[]);
        }
        *state = next;
        if layer_id == 0 {
            if !v0.is_empty() {
                v0[row_index * D_MODEL..(row_index + 1) * D_MODEL].copy_from_slice(&value);
            }
            row_v0[module_id] = value;
        }
        (out, defer.then_some(deferred))
    }

    /// Applies one stream's write to its time state and either keeps it (a
    /// float32 state) or queues its rounding.
    fn write(
        &self,
        module_id: usize,
        stream_index: usize,
        slot: &mut Option<TimeState>,
        deferred: DeferredRound,
        write: &writer::WriterWrite,
        pending: &mut Pending,
    ) {
        let time = slot.as_mut().expect("a written time state");
        writer::apply_write(&mut time.matrix, write);
        if self.plans[module_id].precision != StatePrecision::F32 {
            pending.push(PendingWrite {
                module_id,
                stream_index,
                time: slot.take().unwrap(),
                deferred,
                v2: write.v,
            });
        }
    }

    /// All steps row by row on this thread.
    fn run(&self, layers: &mut [Vec<Vec<LayerState>>], x: &mut [f32], v0: &mut [Vec<f32>; 5]) {
        let writer = self.writer;
        let rows = x.len() / D_MODEL;
        let mut row_v0: [Vec<f32>; 5] = std::array::from_fn(|_| Vec::new());
        let mut captured: [Option<(Vec<f32>, DeferredRound)>; 3] = [None, None, None];
        let mut writes = vec![writer::WriterWrite::default(); writer.streams.len()];
        let mut pending = Pending::new(self.plans);
        for row_index in 0..rows {
            if writer.streams.iter().any(|stream| {
                pending.holds(
                    stream.module_id,
                    self.plans[stream.module_id].stream_of_row[row_index] as usize,
                )
            }) {
                pending.flush(self.model, put_back(layers, 0));
            }
            let mut x_row = row(x, row_index).to_vec();
            for &step in self.steps {
                let (out, deferred) = self.step(
                    step,
                    row_index,
                    &x_row,
                    &mut row_v0,
                    &mut layers[step.0],
                    &mut v0[step.0],
                );
                x_row = out;
                if let Some(deferred) = deferred {
                    captured[step.0] = Some((x_row.clone(), deferred));
                }
            }
            let h_streams: [&[f32]; 3] = std::array::from_fn(|slot| {
                writer.streams.get(slot).map_or(&[][..], |stream| {
                    captured[stream.module_id].as_ref().unwrap().0.as_slice()
                })
            });
            writer.compute_into(&x_row, &h_streams[..writer.streams.len()], &mut writes);
            for (stream, write) in writer.streams.iter().zip(&writes) {
                let module_id = stream.module_id;
                let stream_index = self.plans[module_id].stream_of_row[row_index] as usize;
                let deferred = captured[module_id].take().unwrap().1;
                self.write(
                    module_id,
                    stream_index,
                    &mut layers[module_id][stream_index][0].time,
                    deferred,
                    write,
                    &mut pending,
                );
            }
            if pending.writes.len() >= PENDING_WRITES {
                pending.flush(self.model, put_back(layers, 0));
            }
            x[row_index * D_MODEL..(row_index + 1) * D_MODEL].copy_from_slice(&x_row);
        }
        pending.flush(self.model, put_back(layers, 0));
    }

    /// `run` on two threads: a front thread runs card:0 and deck:0's
    /// projections and rounds the card writes; this thread runs the chain
    /// (the rest of deck:0 and the steps to the source, the writer, the deck
    /// and note writes). Every value is computed by the same code from the
    /// same inputs as in `run`.
    fn run_pipelined(
        &self,
        layers: &mut [Vec<Vec<LayerState>>],
        x: &mut [f32],
        v0: &mut [Vec<f32>; 5],
    ) {
        let (card_layers, rest) = layers.split_at_mut(1);
        let card_layers = &mut card_layers[0];
        // The front thread mixes deck:0's input against the deck's previous
        // input: the stored shifts it starts from.
        let deck_shifts: Vec<Option<Vec<f32>>> = rest[0]
            .iter()
            .map(|layers| layers[0].time.as_ref().map(|time| time.x_shift.clone()))
            .collect();
        let (front_tx, front_rx) = mpsc::sync_channel::<Vec<FrontRow>>(PIPELINE_DEPTH);
        let (back_tx, back_rx) = mpsc::channel::<Vec<CardReturn>>();
        let mut out = vec![0.0_f32; x.len()];
        let (card_v0, chain_v0) = v0.split_at_mut(1);
        {
            let x_in: &[f32] = x;
            std::thread::scope(|scope| {
                scope.spawn(|| {
                    self.front(
                        card_layers,
                        &mut card_v0[0],
                        deck_shifts,
                        x_in,
                        front_tx,
                        back_rx,
                    )
                });
                self.chain(rest, chain_v0, &mut out, front_rx, back_tx);
            });
        }
        x.copy_from_slice(&out);
    }

    fn front(
        &self,
        card_layers: &mut [Vec<LayerState>],
        card_v0: &mut [f32],
        mut deck_shifts: Vec<Option<Vec<f32>>>,
        x: &[f32],
        front_tx: mpsc::SyncSender<Vec<FrontRow>>,
        back_rx: mpsc::Receiver<Vec<CardReturn>>,
    ) {
        let rows = x.len() / D_MODEL;
        let (card_plan, deck_plan) = (&self.plans[0], &self.plans[1]);
        let deck_mixer = &self.model.modules[1].layers[0].time_mixer;
        let mut in_transit = vec![false; card_plan.streams.len()];
        let mut pending = Pending::new(self.plans);
        let mut row_v0: [Vec<f32>; 5] = std::array::from_fn(|_| Vec::new());
        let take_back = |card: CardReturn,
                         in_transit: &mut Vec<bool>,
                         pending: &mut Pending,
                         card_layers: &mut [Vec<LayerState>]| {
            in_transit[card.stream_index] = false;
            if card_plan.precision == StatePrecision::F32 {
                card_layers[card.stream_index][0].time = Some(card.time);
            } else {
                pending.push(PendingWrite {
                    module_id: 0,
                    stream_index: card.stream_index,
                    time: card.time,
                    deferred: card.deferred,
                    v2: card.v2,
                });
            }
        };
        let mut batch = Vec::with_capacity(PIPELINE_BATCH);
        for row_index in 0..rows {
            let stream_index = card_plan.stream_of_row[row_index] as usize;
            if in_transit[stream_index] && !batch.is_empty() {
                // The chain may need this batch to hand the card back.
                let full = std::mem::replace(&mut batch, Vec::with_capacity(PIPELINE_BATCH));
                if front_tx.send(full).is_err() {
                    return;
                }
            }
            while in_transit[stream_index] {
                let cards = back_rx.recv().expect("the chain returns every card");
                for card in cards {
                    take_back(card, &mut in_transit, &mut pending, card_layers);
                }
            }
            while let Ok(cards) = back_rx.try_recv() {
                for card in cards {
                    take_back(card, &mut in_transit, &mut pending, card_layers);
                }
            }
            if pending.holds(0, stream_index) || pending.writes.len() >= PENDING_WRITES {
                pending.flush(self.model, |_, stream_index, time| {
                    card_layers[stream_index][0].time = Some(time);
                });
            }
            let (x1, deferred) = self.step(
                (0, 0),
                row_index,
                row(x, row_index),
                &mut row_v0,
                card_layers,
                card_v0,
            );
            let card_time = card_layers[stream_index][0]
                .time
                .take()
                .expect("card:0 time state");
            in_transit[stream_index] = true;
            // deck:0's projections (`TimeMixer::run` up to the recurrence).
            let deck_stream = deck_plan.stream_of_row[row_index] as usize;
            let deck_xn = deck_mixer.layer_norm.apply(&x1);
            let shift = match (&deck_shifts[deck_stream], deck_plan.prev_row[row_index]) {
                (Some(shift), Some(_)) if deck_plan.precision != StatePrecision::F32 => {
                    let mut rounded = shift.clone();
                    deck_plan.precision.round_shift(&mut rounded);
                    rounded
                }
                (Some(shift), _) => shift.clone(),
                (None, _) => deck_xn.clone(),
            };
            let deck_parts = deck_mixer.mix_parts(&deck_xn, &shift, &[]);
            deck_shifts[deck_stream] = Some(deck_xn.clone());
            batch.push(FrontRow {
                x1,
                card_stream: stream_index,
                card_time,
                card_deferred: deferred.expect("card:0 is written"),
                deck_xn,
                deck_parts,
            });
            if batch.len() == PIPELINE_BATCH {
                let full = std::mem::replace(&mut batch, Vec::with_capacity(PIPELINE_BATCH));
                if front_tx.send(full).is_err() {
                    return;
                }
            }
        }
        if !batch.is_empty() && front_tx.send(batch).is_err() {
            return;
        }
        drop(front_tx);
        while in_transit.iter().any(|&busy| busy) {
            let Ok(cards) = back_rx.recv() else {
                break;
            };
            for card in cards {
                take_back(card, &mut in_transit, &mut pending, card_layers);
            }
        }
        pending.flush(self.model, |_, stream_index, time| {
            card_layers[stream_index][0].time = Some(time);
        });
    }

    fn chain(
        &self,
        // Modules 1.. (deck, note, preset, user).
        layers: &mut [Vec<Vec<LayerState>>],
        v0: &mut [Vec<f32>],
        out: &mut [f32],
        front_rx: mpsc::Receiver<Vec<FrontRow>>,
        back_tx: mpsc::Sender<Vec<CardReturn>>,
    ) {
        let writer = self.writer;
        let deck_plan = &self.plans[1];
        let deck_layer = &self.model.modules[1].layers[0];
        let mut row_v0: [Vec<f32>; 5] = std::array::from_fn(|_| Vec::new());
        let mut captured: [Option<(Vec<f32>, DeferredRound)>; 3] = [None, None, None];
        let mut writes = vec![writer::WriterWrite::default(); writer.streams.len()];
        let mut pending = Pending::new(self.plans);
        let zeros = vec![0.0_f32; HEADS * HEAD_SIZE * HEAD_SIZE];
        let mut row_index = 0;
        let mut returns = Vec::with_capacity(PIPELINE_BATCH);
        // The cards of a batch go back when it ends (the front sends a
        // partial batch before it waits for a card).
        for batch in front_rx.iter() {
            for front in batch {
                if writer.streams.iter().any(|stream| {
                    stream.module_id > 0
                        && pending.holds(
                            stream.module_id,
                            self.plans[stream.module_id].stream_of_row[row_index] as usize,
                        )
                }) {
                    pending.flush(self.model, put_back(layers, 1));
                }
                let FrontRow {
                    x1,
                    card_stream,
                    mut card_time,
                    card_deferred,
                    deck_xn,
                    deck_parts,
                } = front;
                // deck:0 from the recurrence on (`TimeMixer::run`, then
                // `RwkvLayer::run_deferred`'s channel mixer).
                let deck_stream = deck_plan.stream_of_row[row_index] as usize;
                let state = &mut layers[0][deck_stream][0];
                settle_read(deck_plan, row_index, state);
                let (state_matrix, packed_matrix) = match &state.time {
                    Some(time) => (time.matrix.as_slice(), time.packed_matrix.clone()),
                    None => (zeros.as_slice(), None),
                };
                let deferred = DeferredRound {
                    previous_nonzero: !state_matrix.iter().all(|value| *value == 0.0),
                    v: deck_parts.v.clone(),
                };
                let (recurrence, next_matrix) = single_timestep(
                    &deck_parts.r,
                    &deck_parts.k,
                    &deck_parts.v,
                    &deck_parts.w,
                    &deck_parts.a,
                    &deck_parts.k_deformed,
                    state_matrix,
                );
                let time_out = deck_layer
                    .time_mixer
                    .mix_output(&deck_parts, recurrence, &x1);
                let (x2, channel_shift) = deck_layer
                    .channel_mixer
                    .as_ref()
                    .expect("deck:0's channel mixer")
                    .run(&time_out, state.channel_shift.as_ref());
                *state = LayerState {
                    time: Some(TimeState {
                        x_shift: deck_xn,
                        matrix: next_matrix,
                        packed_matrix,
                    }),
                    channel_shift: Some(channel_shift),
                };
                if !v0[0].is_empty() {
                    v0[0][row_index * D_MODEL..(row_index + 1) * D_MODEL]
                        .copy_from_slice(&deck_parts.next_v0);
                }
                row_v0[1] = deck_parts.next_v0;
                captured[1] = Some((x2.clone(), deferred));
                let mut x_row = x2;
                for &step in &self.steps[2..] {
                    let (out, deferred) = self.step(
                        step,
                        row_index,
                        &x_row,
                        &mut row_v0,
                        &mut layers[step.0 - 1],
                        &mut v0[step.0 - 1],
                    );
                    x_row = out;
                    if let Some(deferred) = deferred {
                        captured[step.0] = Some((x_row.clone(), deferred));
                    }
                }
                let h_streams: [&[f32]; 3] = std::array::from_fn(|slot| {
                    writer.streams.get(slot).map_or(&[][..], |stream| {
                        if stream.module_id == 0 {
                            x1.as_slice()
                        } else {
                            captured[stream.module_id].as_ref().unwrap().0.as_slice()
                        }
                    })
                });
                writer.compute_into(&x_row, &h_streams[..writer.streams.len()], &mut writes);
                for (stream, write) in writer.streams.iter().zip(&writes) {
                    let module_id = stream.module_id;
                    if module_id == 0 {
                        writer::apply_write(&mut card_time.matrix, write);
                        continue;
                    }
                    let stream_index = self.plans[module_id].stream_of_row[row_index] as usize;
                    let deferred = captured[module_id].take().unwrap().1;
                    self.write(
                        module_id,
                        stream_index,
                        &mut layers[module_id - 1][stream_index][0].time,
                        deferred,
                        write,
                        &mut pending,
                    );
                }
                let card_write = writer
                    .streams
                    .iter()
                    .position(|stream| stream.module_id == 0)
                    .expect("card:0 is written");
                returns.push(CardReturn {
                    stream_index: card_stream,
                    time: card_time,
                    deferred: card_deferred,
                    v2: writes[card_write].v,
                });
                if pending.writes.len() >= PENDING_WRITES {
                    pending.flush(self.model, put_back(layers, 1));
                }
                out[row_index * D_MODEL..(row_index + 1) * D_MODEL].copy_from_slice(&x_row);
                row_index += 1;
            }
            if back_tx.send(std::mem::take(&mut returns)).is_err() {
                return;
            }
        }
        pending.flush(self.model, put_back(layers, 1));
    }
}

/// Hands rounded matrices back to `layers` (modules from `first_module`).
fn put_back(
    layers: &mut [Vec<Vec<LayerState>>],
    first_module: usize,
) -> impl FnMut(usize, usize, TimeState) + '_ {
    move |module_id, stream_index, time| {
        layers[module_id - first_module][stream_index][0].time = Some(time);
    }
}

/// One row from the front thread to the chain.
struct FrontRow {
    /// The residual stream after card:0 (h_card).
    x1: Vec<f32>,
    card_stream: usize,
    /// card:0's time state after the answer's update, before the write.
    card_time: TimeState,
    card_deferred: DeferredRound,
    /// deck:0's normed input (its next shift) and projections.
    deck_xn: Vec<f32>,
    deck_parts: TimeMixParts,
}

/// A card's written time state back to the front thread.
struct CardReturn {
    stream_index: usize,
    time: TimeState,
    deferred: DeferredRound,
    v2: [f32; D_MODEL],
}
