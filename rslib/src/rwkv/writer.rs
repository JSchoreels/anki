// Copyright: Ankitects Pty Ltd and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Shared-bottleneck write-back (the five-layer Tiny with a shared writer
//! study, SM199; the idea and its design were suggested by Logic, Anki RWKV
//! Discord). After every answer, a small network reads `h_sup` (the residual
//! stream after the source step, user:0) and, per written stream s (card:0,
//! deck:0, note:0), `h_s` (the residual stream right after that stream's
//! layer-0 step), and writes one rank-1 delta-rule step into that stream's
//! layer-0 state:
//!
//! ```text
//! z_s   = SiLU(fc_sup(LN_sup(h_sup)) + fc_delta(LN_delta(h_sup - h_s)) + bias_s)
//! k_hat = normalise per head(W_k z_s)
//! v     = sigmoid(W_v_scale z_s) (per head) x normalise per head(W_v z_s)
//! a     = sigmoid(W_g z_s) (per head) x sigmoid(W_a z_s) (per channel)
//! S    <- S + (v - S k_hat)(a * k_hat)^T                (each head)
//! ```
//!
//! The write is the RWKV-7 step with decay w = 1, receptance r = 0, removal
//! key k_hat, key k_hat * a and in-context rate a (the training code's
//! `single_timestep` on the write row), placed right after the answer's own
//! update; the answer's output used the state before the write, so only the
//! next row of the same card / deck / note reads it. The stored state (card
//! and note: the state codec) is the one after BOTH steps, and a low-rank
//! state's basis gains the write's value vector (`round_written_matrix_with_write`).
//! The writer adds no state bytes. A model without `writer.` tensors runs
//! exactly as before.
//!
//! Weights (`writer.` prefix in the weights file, the training repository's
//! `SharedBottleneckWriters` state-dict names): `norm_sup`, `norm_delta`
//! (LayerNorm 64), `fc_sup` (64 -> B, bias), `fc_delta` (64 -> B, no bias),
//! per stream `stream_bias.<s>` (B) and `heads.<s>.{W_k, W_v, W_a}` (B -> 64)
//! and `heads.<s>.{W_v_scale, W_g}` (B -> 4), all with bias; `writer.source`
//! = [module, layer] of the step whose output is `h_sup`.

use super::*;

/// The written streams, in stream order (module ids 0, 1, 2).
const WRITER_STREAMS: [(usize, &str); 3] = [(0, "card"), (1, "deck"), (2, "note")];

/// The widest bottleneck the stack buffers hold.
const MAX_BOTTLENECK: usize = 64;
/// The fused heads' outputs: W_k, W_v, W_a (`D_MODEL` each), then W_v_scale
/// and W_g (`HEADS` each).
const HEAD_OUTPUTS: usize = 3 * D_MODEL + 2 * HEADS;

/// One stream's heads, fused into one `B -> HEAD_OUTPUTS` projection (each
/// output is its own head's dot product; the five heads of the training
/// code are its row blocks).
pub(super) struct WriterStream {
    pub(super) module_id: usize,
    bias: Vec<f32>,
    heads: Linear,
}

pub(super) struct SharedWriter {
    norm_sup: Norm,
    norm_delta: Norm,
    fc_sup: Linear,
    fc_delta: Linear,
    pub(super) streams: Vec<WriterStream>,
    /// The (module, layer) step whose output is `h_sup`.
    pub(super) source: (usize, usize),
    bottleneck: usize,
}

/// One stream's write (each `D_MODEL` = `HEADS * HEAD_SIZE` values): removal
/// key `kd` (k_hat), key `k` = k_hat * a, value `v` and rate `a`.
#[derive(Clone)]
pub(super) struct WriterWrite {
    pub(super) kd: [f32; D_MODEL],
    pub(super) k: [f32; D_MODEL],
    pub(super) v: [f32; D_MODEL],
    pub(super) a: [f32; D_MODEL],
}

impl Default for WriterWrite {
    fn default() -> Self {
        Self {
            kd: [0.0; D_MODEL],
            k: [0.0; D_MODEL],
            v: [0.0; D_MODEL],
            a: [0.0; D_MODEL],
        }
    }
}

impl SharedWriter {
    /// The writer of a weights file, or None when it has no `writer.`
    /// tensor (every model before the shared writer).
    pub(super) fn load(weights: &WeightMap, plan: LayerPlan) -> io::Result<Option<Self>> {
        if !weights.tensors.keys().any(|name| name.starts_with("writer.")) {
            return Ok(None);
        }
        let invalid = |what: &str| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("invalid RWKV shared writer: {what}"),
            )
        };
        let bottleneck = weights
            .tensors
            .get("writer.fc_sup.weight")
            .and_then(|tensor| tensor.shape.first().copied())
            .ok_or_else(|| invalid("no fc_sup"))?;
        let source = weights.values("writer.source")?;
        let source = match source.as_slice() {
            [module, layer] => (*module as usize, *layer as usize),
            _ => return Err(invalid("source")),
        };
        let source_index = plan
            .steps
            .iter()
            .position(|&step| step == source)
            .ok_or_else(|| invalid("source step not in the layer plan"))?;
        let mut streams = Vec::new();
        for (module_id, name) in WRITER_STREAMS {
            let prefix = format!("writer.heads.{name}");
            if !weights
                .tensors
                .contains_key(&format!("{prefix}.W_k.weight"))
            {
                continue;
            }
            // A stream's layer 0 must run before the source step.
            if plan.steps[..source_index]
                .iter()
                .all(|&step| step != (module_id, 0))
            {
                return Err(invalid("a written stream's layer 0 runs after the source"));
            }
            let mut weight = Vec::with_capacity(HEAD_OUTPUTS * bottleneck);
            let mut bias = Vec::with_capacity(HEAD_OUTPUTS);
            for (head, outputs) in [
                ("W_k", D_MODEL),
                ("W_v", D_MODEL),
                ("W_a", D_MODEL),
                ("W_v_scale", HEADS),
                ("W_g", HEADS),
            ] {
                weight.extend_from_slice(
                    &weights
                        .tensor(&format!("{prefix}.{head}.weight"), &[outputs, bottleneck])?
                        .values,
                );
                bias.extend_from_slice(
                    &weights
                        .tensor(&format!("{prefix}.{head}.bias"), &[outputs])?
                        .values,
                );
            }
            let mut weight_by_input = vec![0.0; weight.len()];
            for row in 0..HEAD_OUTPUTS {
                for column in 0..bottleneck {
                    weight_by_input[column * HEAD_OUTPUTS + row] = weight[row * bottleneck + column];
                }
            }
            streams.push(WriterStream {
                module_id,
                bias: weights
                    .tensor(&format!("writer.stream_bias.{name}"), &[bottleneck])?
                    .values
                    .clone(),
                heads: Linear {
                    input: bottleneck,
                    output: HEAD_OUTPUTS,
                    weight_by_input,
                    bias: Some(bias),
                    #[cfg(test)]
                    packed_weight: None,
                },
            });
        }
        if streams.is_empty() {
            return Err(invalid("no written stream"));
        }
        if bottleneck == 0 || bottleneck > MAX_BOTTLENECK {
            return Err(invalid("bottleneck width"));
        }
        Ok(Some(Self {
            norm_sup: weights.layer_norm("writer.norm_sup", D_MODEL, 1e-5)?,
            norm_delta: weights.layer_norm("writer.norm_delta", D_MODEL, 1e-5)?,
            fc_sup: weights.linear("writer.fc_sup", D_MODEL, bottleneck, true)?,
            fc_delta: weights.linear("writer.fc_delta", D_MODEL, bottleneck, false)?,
            streams,
            source,
            bottleneck,
        }))
    }

    /// The writer's parameter count (the checkpoint's).
    #[cfg(test)]
    pub(super) fn parameters(&self) -> usize {
        let linear = |l: &Linear| l.input * l.output + l.bias.as_ref().map_or(0, Vec::len);
        4 * D_MODEL
            + linear(&self.fc_sup)
            + linear(&self.fc_delta)
            + self
                .streams
                .iter()
                .map(|s| {
                    s.bias.len() + linear(&s.heads)
                })
                .sum::<usize>()
    }

    /// Whether the layer-0 state of `module_id` is written.
    pub(super) fn writes(&self, module_id: usize) -> bool {
        self.streams
            .iter()
            .any(|stream| stream.module_id == module_id)
    }

    /// The writes of one answer row into `writes` (one per stream, in
    /// `streams` order): `h_sup` and, per written stream, `h_s`.
    pub(super) fn compute_into(
        &self,
        h_sup: &[f32],
        h_streams: &[&[f32]],
        writes: &mut [WriterWrite],
    ) {
        debug_assert_eq!(h_streams.len(), self.streams.len());
        debug_assert_eq!(writes.len(), self.streams.len());
        let b = self.bottleneck;
        let mut normed = [0.0_f32; D_MODEL];
        self.norm_sup.apply_into(h_sup, &mut normed);
        let mut sup = [0.0_f32; MAX_BOTTLENECK];
        self.fc_sup.apply_into(&normed, &mut sup[..b]);
        let mut delta = [0.0_f32; MAX_BOTTLENECK];
        let mut z = [0.0_f32; MAX_BOTTLENECK];
        let mut diff = [0.0_f32; D_MODEL];
        let mut heads = [0.0_f32; HEAD_OUTPUTS];
        for ((stream, h_s), write) in self.streams.iter().zip(h_streams).zip(writes) {
            for ((d, &x), &y) in diff.iter_mut().zip(h_sup).zip(*h_s) {
                *d = x - y;
            }
            self.norm_delta.apply_into(&diff, &mut normed);
            self.fc_delta.apply_into(&normed, &mut delta[..b]);
            for (((value, &s), &d), &bias) in z[..b]
                .iter_mut()
                .zip(&sup[..b])
                .zip(&delta[..b])
                .zip(&stream.bias)
            {
                *value = s + d + bias;
            }
            silu_in_place(&mut z[..b]);
            stream.heads.apply_into(&z[..b], &mut heads);
            let (k, rest) = heads.split_at_mut(D_MODEL);
            let (v, rest) = rest.split_at_mut(D_MODEL);
            let (a, rest) = rest.split_at_mut(D_MODEL);
            let (scale, gate) = rest.split_at_mut(HEADS);
            normalize_heads_in_place(k);
            normalize_heads_in_place(v);
            sigmoid_in_place(scale);
            sigmoid_in_place(a);
            sigmoid_in_place(gate);
            write.kd.copy_from_slice(k);
            for head in 0..HEADS {
                for index in head * HEAD_SIZE..(head + 1) * HEAD_SIZE {
                    write.v[index] = v[index] * scale[head];
                    write.a[index] = a[index] * gate[head];
                    write.k[index] = write.kd[index] * write.a[index];
                }
            }
        }
    }

    /// `compute_into` with fresh buffers.
    pub(super) fn compute(&self, h_sup: &[f32], h_streams: &[&[f32]]) -> Vec<WriterWrite> {
        let mut writes = vec![WriterWrite::default(); self.streams.len()];
        self.compute_into(h_sup, h_streams, &mut writes);
        writes
    }
}

/// The write step in place: per head, `S <- S - (S kd)(a * kd)^T + v k^T`
/// with k = kd * a, the stock recurrence (`update_recurrence_head_scalar`)
/// at decay 1 operation for operation (old * 1 is old exactly).
pub(super) fn apply_write(matrix: &mut [f32], write: &WriterWrite) {
    debug_assert_eq!(matrix.len(), HEADS * HEAD_SIZE * HEAD_SIZE);
    for head in 0..HEADS {
        let state = &mut matrix[head * HEAD_SIZE * HEAD_SIZE..(head + 1) * HEAD_SIZE * HEAD_SIZE];
        let range = head * HEAD_SIZE..(head + 1) * HEAD_SIZE;
        let (kd, k, v, a) = (
            &write.kd[range.clone()],
            &write.k[range.clone()],
            &write.v[range.clone()],
            &write.a[range],
        );
        for row in 0..HEAD_SIZE {
            let values = &mut state[row * HEAD_SIZE..(row + 1) * HEAD_SIZE];
            let mut dot = 0.0_f32;
            for column in 0..HEAD_SIZE {
                dot += values[column] * kd[column];
            }
            for column in 0..HEAD_SIZE {
                values[column] = values[column] - dot * a[column] * kd[column] + v[row] * k[column];
            }
        }
    }
}

/// The historical replay of a model with a shared writer (the bulk path's
/// `warm_up_reviews_bulk_impl` after its feature prepass): row by row, as
/// the per-review path (`warm_up_reviews_sequential`), the same states bit
/// for bit. Query rows (when `query_features` is given) read the states
/// before the answer, or after it with `after`.
pub(super) fn replay(
    inference: &mut RwkvInference,
    model: &SrsModel,
    inputs: &[ReviewInput],
    original_indices: &[usize],
    answer_features: &[f32],
    query_features: Option<&[f32]>,
    after: bool,
) -> io::Result<Vec<(usize, f32)>> {
    let width = model.features_0.input;
    let mut predictions = Vec::new();
    for (row, input) in inputs.iter().enumerate() {
        let query = |states: &ReviewStateMaps| -> io::Result<Option<f32>> {
            query_features
                .map(|features| {
                    model
                        .review_retrievability_query_refs(&[ReviewPredictionQueryRef {
                            features: &features[row * width..(row + 1) * width],
                            state: states.state_ref(input),
                        }])
                        .map(|values| values[0])
                })
                .transpose()
        };
        if !after {
            if let Some(value) = query(&inference.warm_up_states)? {
                predictions.push((original_indices[row], value));
            }
        }
        let heads = model.review(
            &answer_features[row * width..(row + 1) * width],
            inference.warm_up_states.state_ref(input),
        );
        inference.curves.insert(input.card_id, heads.curve);
        inference.warm_up_states.store(input, heads.next_state);
        if after {
            if let Some(value) = query(&inference.warm_up_states)? {
                predictions.push((original_indices[row], value));
            }
        }
    }
    Ok(predictions)
}
