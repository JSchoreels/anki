// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashSet;
use std::io;
use std::path::Path;
use std::path::PathBuf;

use anki_proto::scheduler::rwkv_historical_review_inputs_response::Review as HistoryReview;
use prost::Message;

use super::api::*;
use super::paired;
use super::StatePrecision;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ModelKind {
    Legacy,
    Sm40,
    Sm36,
    Sm55,
    Sm56,
    Sm72,
    Sm72e20,
    Sm72e25,
    /// The show-time retrain (SM92): Small's two-head model until the
    /// 2026-11 release candidate; still a profile value of its own.
    Sm92,
    /// The show-time two-head cool-down for Small (SM118): SM92's epoch 26
    /// with a two-pass 32k Muon cool-down distilled from the show-time big
    /// model (SM91s2). A full model of the small plan with an answer-time
    /// head (SM119); Small's two-head model since the 2026-11 release
    /// candidate, in SM92's place.
    Sm118,
    /// The instant-only small model (SM57): its curve head is untrained, so
    /// it never provides curve outputs (see [`RwkvRuntime::InstantOnly`] and
    /// [`RwkvRuntime::load_paired`]).
    Sm57,
    /// The show-time instant-only model, stage 2 (SM98): instant-only like
    /// SM57, trained on show-time inputs. It serves RWKV-Instant beside the
    /// release, or alone as [`RwkvRuntime::InstantOnly`] when no preset uses
    /// RWKV-Curve; never as a full model.
    Sm98,
    /// The smaller instant-only model (SM101), the "Tiny" choice: SM98 with
    /// one card layer instead of two (a smaller card state), trained the
    /// same way. It serves RWKV-Instant exactly where SM98 does.
    Sm101,
    /// The show-time instant-only big model (SM99), the Big choice's
    /// RWKV-Instant model: the show-time big model (SM91s2, `Legacy`)
    /// trained two more epochs on show-time inputs with the curve loss off.
    /// It runs on the big engine beside `Legacy`, or alone as an instant-only
    /// runtime when no preset uses RWKV-Curve; never as a full model.
    Sm99,
    /// The Tiny two-head model (SM106), the Tiny choice's one model: the
    /// show-time retrain (SM92) cut to one card layer (the tiny plan of
    /// SM101) and trained on with both heads on show-time inputs. A full
    /// model (curve, intervals, S90, instant recall and buttons, answer time
    /// since the time heads for the family (SM117)); it runs alone when the
    /// one-model opt-out is on.
    Sm106,
    /// The longer Small Instant-Only model (SM113): the Small Instant-Only
    /// model (SM98)'s recipe with a two-epoch cool-down distilled from the
    /// show-time instant-only big model (SM99). Small's Instant-Only model
    /// since 2026-11-16, in SM98's place.
    Sm113,
    /// The longer cool-down for Tiny (SM115): the Tiny Instant-Only model
    /// (SM101)'s recipe (one card layer) with the same longer cool-down as
    /// SM113. Tiny's Instant-Only model from 2026-11-16 to the 2026-11
    /// release candidate, in SM101's place.
    Sm115,
    /// The six-layer Tiny two-head model (SM130): the Tiny two-head chain
    /// (SM106's constant-LR epoch 29) cut to six layer steps (arch
    /// `w64-c1-d2p1u1`: card 1, deck 2, note 1, preset 1, user 1 layers; two
    /// schedule rounds), recovered three epochs and cooled down like the
    /// show-time two-head cool-down for Tiny (SM124). A full model; Tiny's
    /// two-head model since the 2026-11 release candidate (user decision
    /// 2026-11-21), in SM106's place. Its answer-time head (SM138) takes 346
    /// inputs.
    Sm130Th,
    /// The six-layer Tiny Instant-Only model (SM130): the Tiny Instant-Only
    /// chain (SM101's epoch 38) cut the same way and cooled down like the
    /// longer cool-down for Tiny (SM115). Tiny's Instant-Only model since the
    /// 2026-11 release candidate, in SM115's place; 346-input answer-time
    /// head (SM138).
    Sm130Io,
    /// The next family (D-1203-03, D-1203-05): every model below was trained
    /// with the six session inputs (SM179, 98 inputs) and needs show times.
    /// Big two-head with session inputs (SM187): the show-time big model
    /// (SM91s2)'s cool-down epoch with the session inputs; big engine.
    Sm187,
    /// Big Instant-Only with session inputs (SM188): the show-time
    /// instant-only big model (SM99)'s two epochs with the session inputs;
    /// big engine, instant-only.
    Sm188,
    /// Small two-head with session inputs (SM185) plus one extra training
    /// pass (SM195 control, SM197): small plan.
    Sm195Th,
    /// Small Instant-Only with session inputs (SM185) plus one extra pass
    /// (SM197): small plan, instant-only.
    Sm197Sio,
    /// Six-layer Tiny two-head with session inputs (SM183) plus one extra
    /// pass (SM197): six-layer plan.
    Sm197Tth,
    /// Six-layer Tiny Instant-Only with session inputs (SM183) plus one
    /// extra pass (SM189 control, SM197): six-layer plan, instant-only. The
    /// next family's Tiny Instant-Only model until 2026-12-06 (D-1206-01);
    /// it stays bundled.
    Sm189Tio,
    /// Six-layer Tiny Instant-Only with session inputs cooled down without
    /// the teacher (SM204 arm I): SM183's two-pass cool-down rerun with hard
    /// labels only; six-layer plan, instant-only. The next family's Tiny
    /// Instant-Only model since 2026-12-06 (D-1206-01), in `sm189tio`'s
    /// place.
    Sm204Tio,
    /// Small Instant-Only with session inputs cooled down without the
    /// teacher (SM205): SM185's two-pass cool-down rerun with hard labels
    /// only; small plan, instant-only. The next family's Small Instant-Only
    /// model since 2026-12-06 (D-1206-02), in `sm197sio`'s place.
    Sm205Sio,
    /// Six-layer Tiny two-head with session inputs cooled down with the
    /// session-aware teacher (the Big two-head with session inputs, SM187;
    /// SM207 arm T), plus SM197's extra pass with the curve loss weighted 2
    /// (SM209 arm X2, seed a): six-layer plan. The next family's Tiny
    /// two-head model since 2026-12-10 (D-1209-03, D-1210-01), in
    /// `sm197tth`'s place.
    Sm209Tth,
    /// `sm209tth` plus one more two-head extra pass (curve loss weighted 2)
    /// with SM216's recall-weighted instant loss `BCE(recall) + K x CE(grade
    /// | pass)` at K 0.2 (SM217 arm thk2, seed 2026): six-layer plan. The next
    /// family's Tiny two-head model since 2026-12-12 (SM217, SM219), in
    /// `sm209tth`'s place.
    Sm217Tth,
    /// `sm204tio` plus one Instant-Only extra pass with the binary recall
    /// loss only (SM216's recall-weighted loss at K 0; SM217 arm tk0, seed
    /// 2026): six-layer plan, instant-only. The next family's Tiny
    /// Instant-Only model since 2026-12-12 (SM217, SM219), in `sm204tio`'s
    /// place.
    Sm217Tio,
    /// Small Instant-Only without session inputs, trained with the grade
    /// cross-entropy given a pass at weight 0.2 (SM242, seed 2026): the small
    /// plan and the 92 inputs of `sm113`, instant-only. Small's Instant-Only
    /// model since 2026-12-25 (SM245), in `sm113`'s place; 474-input
    /// answer-time head.
    Sm242Io,
    /// Six-layer Tiny Instant-Only without session inputs, trained the same
    /// way (SM243, seed 2026): the plan and the 92 inputs of `sm130io`,
    /// instant-only. Tiny's Instant-Only model since 2026-12-25 (SM245), in
    /// `sm130io`'s place, blended with `sm130th`; 346-input answer-time head.
    Sm243Io,
}

impl ModelKind {
    pub fn parse(value: &str) -> io::Result<Self> {
        match value {
            "legacy" => Ok(Self::Legacy),
            "sm40" => Ok(Self::Sm40),
            "sm36" => Ok(Self::Sm36),
            "sm55" => Ok(Self::Sm55),
            "sm56" => Ok(Self::Sm56),
            "sm72" => Ok(Self::Sm72),
            "sm72e20" => Ok(Self::Sm72e20),
            "sm72e25" => Ok(Self::Sm72e25),
            "sm92" => Ok(Self::Sm92),
            "sm118" => Ok(Self::Sm118),
            "sm57" => Ok(Self::Sm57),
            "sm98" => Ok(Self::Sm98),
            "sm101" => Ok(Self::Sm101),
            "sm99" => Ok(Self::Sm99),
            "sm106" => Ok(Self::Sm106),
            "sm113" => Ok(Self::Sm113),
            "sm115" => Ok(Self::Sm115),
            "sm130th" => Ok(Self::Sm130Th),
            "sm130io" => Ok(Self::Sm130Io),
            "sm187" => Ok(Self::Sm187),
            "sm188" => Ok(Self::Sm188),
            "sm195th" => Ok(Self::Sm195Th),
            "sm197sio" => Ok(Self::Sm197Sio),
            "sm197tth" => Ok(Self::Sm197Tth),
            "sm189tio" => Ok(Self::Sm189Tio),
            "sm204tio" => Ok(Self::Sm204Tio),
            "sm205sio" => Ok(Self::Sm205Sio),
            "sm209tth" => Ok(Self::Sm209Tth),
            "sm217tth" => Ok(Self::Sm217Tth),
            "sm217tio" => Ok(Self::Sm217Tio),
            "sm242io" => Ok(Self::Sm242Io),
            "sm243io" => Ok(Self::Sm243Io),
            _ => Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "unknown RWKV model",
            )),
        }
    }

    /// Checkpoints trained without the deleted-card signal: their missing
    /// note, deck and preset flags (inputs 13..15) are always zero. Legacy is
    /// the big model (1 leak-free epoch) since 2026-11-10 and the show-time
    /// big model (SM91s2), trained from it, since 2026-11-11.
    pub fn leak_free_inputs(self) -> bool {
        matches!(
            self,
            Self::Legacy
                | Self::Sm72
                | Self::Sm72e20
                | Self::Sm72e25
                | Self::Sm92
                | Self::Sm118
                | Self::Sm57
                | Self::Sm98
                | Self::Sm101
                | Self::Sm99
                | Self::Sm106
                | Self::Sm113
                | Self::Sm115
                | Self::Sm130Th
                | Self::Sm130Io
                | Self::Sm187
                | Self::Sm188
                | Self::Sm195Th
                | Self::Sm197Sio
                | Self::Sm197Tth
                | Self::Sm189Tio
                | Self::Sm204Tio
                | Self::Sm205Sio
                | Self::Sm209Tth
                | Self::Sm217Tth
                | Self::Sm217Tio
                | Self::Sm242Io
                | Self::Sm243Io
        )
    }

    /// Checkpoints trained with the six session inputs (SM179,
    /// `session_inputs.rs`): 98 inputs instead of 92, read from show times
    /// ([`super::ReviewInput::show_millis`]). The weights must agree (the
    /// width of their first layer), or the model is refused at load. The
    /// next-family candidates (SM187, SM188, and the Small and Tiny models
    /// after one extra pass) have them; no model of the 2026-11-28 release
    /// does.
    pub fn session_inputs(self) -> bool {
        match self {
            Self::Legacy
            | Self::Sm40
            | Self::Sm36
            | Self::Sm55
            | Self::Sm56
            | Self::Sm72
            | Self::Sm72e20
            | Self::Sm72e25
            | Self::Sm92
            | Self::Sm118
            | Self::Sm57
            | Self::Sm98
            | Self::Sm101
            | Self::Sm99
            | Self::Sm106
            | Self::Sm113
            | Self::Sm115
            | Self::Sm130Th
            | Self::Sm130Io
            | Self::Sm242Io
            | Self::Sm243Io => false,
            Self::Sm187
            | Self::Sm188
            | Self::Sm195Th
            | Self::Sm197Sio
            | Self::Sm197Tth
            | Self::Sm189Tio
            | Self::Sm204Tio
            | Self::Sm205Sio
            | Self::Sm209Tth
            | Self::Sm217Tth
            | Self::Sm217Tio => true,
        }
    }

    /// Checkpoints whose curve head was never trained: they may provide
    /// instant recall and button probabilities only, never intervals.
    pub fn instant_only(self) -> bool {
        matches!(
            self,
            Self::Sm57
                | Self::Sm98
                | Self::Sm101
                | Self::Sm99
                | Self::Sm113
                | Self::Sm115
                | Self::Sm130Io
                | Self::Sm188
                | Self::Sm197Sio
                | Self::Sm189Tio
                | Self::Sm204Tio
                | Self::Sm205Sio
                | Self::Sm217Tio
                | Self::Sm242Io
                | Self::Sm243Io
        )
    }

    /// The small architecture; `Legacy`, `Sm99`, `Sm187` and `Sm188` run on
    /// the big engine.
    fn small(self) -> bool {
        !matches!(self, Self::Legacy | Self::Sm99 | Self::Sm187 | Self::Sm188)
    }

    /// Whether the model runs on the primary engine (`super::RwkvInference`)
    /// of this build; otherwise it runs on `super::alternate`.
    fn on_primary_engine(self) -> bool {
        self.small() == super::SMALL_MODEL
    }

    /// Layer counts per stream (card, deck, note, preset, user) of the small
    /// models' checkpoints: the small engine reads them from the weights
    /// (its layer plan), and a file that does not match its model key is
    /// refused, so a key never runs another size's weights.
    fn module_layers(self) -> Option<[usize; 5]> {
        match self {
            Self::Legacy | Self::Sm99 | Self::Sm187 | Self::Sm188 => None,
            Self::Sm101 | Self::Sm106 | Self::Sm115 => Some([1, 4, 1, 3, 3]),
            Self::Sm130Th
            | Self::Sm130Io
            | Self::Sm197Tth
            | Self::Sm189Tio
            | Self::Sm204Tio
            | Self::Sm209Tth
            | Self::Sm217Tth
            | Self::Sm217Tio
            | Self::Sm243Io => Some([1, 2, 1, 1, 1]),
            _ => Some([2, 4, 1, 3, 3]),
        }
    }

    /// Card layers of the small models' checkpoints.
    #[cfg(test)]
    fn card_layers(self) -> Option<usize> {
        self.module_layers().map(|layers| layers[0])
    }
}

/// The Tiny instant ensemble (SM170): the weight of the six-layer Tiny
/// Instant-Only model (SM130)'s logit beside the six-layer Tiny two-head
/// model (SM130)'s instant head, fitted on 100 training users in the
/// deploy-time ensemble test (SM160): -0.067% instant LogLoss against the
/// Instant-Only model alone on the 732 set, -0.062% [-0.066, -0.057] on
/// 1,385 users in the decisive check (SM169).
pub(crate) const TINY_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.69;

/// The Tiny instant ensemble since 2026-12-25 (SM245): the weight of the
/// six-layer Tiny Instant-Only model without session inputs (SM243,
/// `sm243io`)'s logit beside `sm130th`'s instant head. The middle of the
/// weights chosen on one half of 723 public users and judged on the other
/// (0.73 to 0.75, two training seeds): -0.123% [-0.135, -0.112] instant
/// LogLoss against the pair it replaces (`sm130th` + `sm130io` at 0.69), and
/// -0.119% [-0.130, -0.109] with the second seed.
pub(crate) const TINY_SM243_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.74;

/// The next family's Tiny instant ensemble: the weight of the six-layer Tiny
/// Instant-Only model with session inputs (SM183) + one extra pass
/// (`sm189tio`)'s logit beside the six-layer Tiny two-head model with session
/// inputs (SM183) + one extra pass (`sm197tth`)'s instant head. Fitted exactly
/// as SM160 fitted [`TINY_INSTANT_ENSEMBLE_WEIGHT`] (grid 0.00..1.00, T24, the
/// same 100 held-out training users, 4,050,530 reviews): -0.066% instant
/// LogLoss against the Instant-Only model alone on those users. The 732-set
/// check of SM160's go rule was pending when this was set (2026-12-04).
pub(crate) const NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.72;

/// The next family's Tiny instant ensemble with its labels-only Instant-Only
/// model: the weight of the six-layer Tiny Instant-Only model with session
/// inputs cooled down without the teacher (SM204 arm I, `sm204tio`)'s logit
/// beside `sm197tth`'s instant head. Fitted as
/// [`NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT`] (SM160 protocol: grid 0.00..1.00,
/// T24, the same 100 held-out training users, 4,050,530 reviews): -0.091%
/// instant LogLoss against `sm204tio` alone on those users. SM160's go check
/// on the 732 set (SM200LO, 723 users): -0.079% [-0.089, -0.069] against
/// `sm204tio` alone, oracle weight 0.70; go.
pub(crate) const NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.70;

/// The next family's Tiny instant ensemble since 2026-12-10: the weight of
/// `sm204tio`'s logit beside the instant head of the six-layer Tiny two-head
/// with the session-aware teacher and the curve-weighted extra pass (SM209
/// arm X2, `sm209tth`). Fitted as [`NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT`]
/// (SM160 protocol: grid 0.00..1.00, T24, the same 100 held-out training
/// users, 4,050,530 reviews): -0.105% instant LogLoss against `sm204tio`
/// alone on those users. SM160's go check on the 732 set (SM214, 723 users):
/// -0.091% [-0.100, -0.081] against `sm204tio` alone, oracle weight 0.66; go.
/// Against the pair it replaces (`sm197tth` + `sm204tio` at 0.70):
/// -0.012% [-0.016, -0.008].
pub(crate) const NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.66;

/// The next family's Tiny instant ensemble since 2026-12-12: the weight of
/// the recall-weighted Tiny Instant-Only model (`sm217tio`, SM217 arm tk0)'s
/// logit beside the instant head of the recall-weighted Tiny two-head
/// (`sm217tth`, SM217 arm thk2), both seed 2026. Fitted as
/// [`NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT`] (SM160 protocol: grid
/// 0.00..1.00, T24, the same 100 held-out training users, 4,050,530
/// reviews): -0.092% instant LogLoss against `sm217tio` alone on those
/// users. SM160's go check on the 732 set (SM219, 723 users): -0.079%
/// [-0.087, -0.071] against `sm217tio` alone, oracle weight 0.68; go.
/// Against the pair it replaces (`sm209tth` + `sm204tio` at 0.66): -0.036%
/// [-0.043, -0.029].
pub(crate) const NEXT_TINY_SM217_INSTANT_ENSEMBLE_WEIGHT: f64 = 0.68;

/// Probabilities are clipped to `[ENSEMBLE_CLIP, 1 - ENSEMBLE_CLIP]` before
/// the logit, as in the ensemble test (SM160, `sm160_report.py`).
const ENSEMBLE_CLIP: f64 = 1e-7;

/// The weight of the Instant-Only model's logit in a pair's instant
/// prediction, per size: only the Tiny pair (the six-layer Tiny two-head and
/// Instant-Only models (SM130)) has one (SM170), and the next family's Tiny
/// pair (`sm197tth` + `sm189tio`) its own refit, and so do the pair with
/// its labels-only Instant-Only model (`sm197tth` + `sm204tio`), the pair
/// with the SM209 Tiny two-head (`sm209tth` + `sm204tio`) and the
/// recall-weighted pair (`sm217tth` + `sm217tio`). Big and Small show their
/// Instant-Only model alone: their ensembles gained less than 0.05% (SM160).
pub(crate) fn instant_ensemble_weight(release: ModelKind, instant: ModelKind) -> Option<f64> {
    match (release, instant) {
        (ModelKind::Sm130Th, ModelKind::Sm130Io) => Some(TINY_INSTANT_ENSEMBLE_WEIGHT),
        (ModelKind::Sm130Th, ModelKind::Sm243Io) => Some(TINY_SM243_INSTANT_ENSEMBLE_WEIGHT),
        (ModelKind::Sm197Tth, ModelKind::Sm189Tio) => Some(NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT),
        (ModelKind::Sm197Tth, ModelKind::Sm204Tio) => Some(NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT),
        (ModelKind::Sm209Tth, ModelKind::Sm204Tio) => Some(NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT),
        (ModelKind::Sm217Tth, ModelKind::Sm217Tio) => Some(NEXT_TINY_SM217_INSTANT_ENSEMBLE_WEIGHT),
        _ => None,
    }
}

fn ensemble_logit(p: f32) -> f64 {
    let p = f64::from(p).clamp(ENSEMBLE_CLIP, 1.0 - ENSEMBLE_CLIP);
    p.ln() - (-p).ln_1p()
}

/// `sigmoid(w * logit(p_instant) + (1 - w) * logit(p_release))` in float64
/// with clipped probabilities, exactly as the ensemble test (SM160).
pub(crate) fn ensemble_instant(weight: f64, p_instant: f32, p_release: f32) -> f32 {
    let z = weight * ensemble_logit(p_instant) + (1.0 - weight) * ensemble_logit(p_release);
    (1.0 / (1.0 + (-z).exp())) as f32
}

/// Button probabilities that agree with an ensembled recall: Again is
/// `1 - retrievability` and Hard, Good and Easy keep the instant model's
/// shares of a successful answer (as card info's
/// `_rwkv_button_probabilities_with_retrievability`).
fn ensemble_buttons(buttons: [f32; 4], retrievability: f32) -> [f32; 4] {
    let successful = f64::from(buttons[1]) + f64::from(buttons[2]) + f64::from(buttons[3]);
    if successful.is_nan() || successful <= 0.0 || !retrievability.is_finite() {
        return buttons;
    }
    let scale = f64::from(retrievability) / successful;
    [
        1.0 - retrievability,
        (f64::from(buttons[1]) * scale) as f32,
        (f64::from(buttons[2]) * scale) as f32,
        (f64::from(buttons[3]) * scale) as f32,
    ]
}

/// A pair's instant recall and buttons: the instant model's, or the
/// ensemble with the release's instant head when the size has a weight.
fn paired_instant_outputs(
    weight: Option<f64>,
    (retrievability, buttons): (f32, [f32; 4]),
    release_retrievability: f32,
) -> (f32, [f32; 4]) {
    match weight {
        Some(weight) => {
            let retrievability = ensemble_instant(weight, retrievability, release_retrievability);
            (retrievability, ensemble_buttons(buttons, retrievability))
        }
        None => (retrievability, buttons),
    }
}

fn mismatched_pair() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "RWKV paired models returned different predictions",
    )
}

fn ensemble_values(weight: f64, instant: Vec<f32>, release: Vec<f32>) -> io::Result<Vec<f32>> {
    if instant.len() != release.len() {
        return Err(mismatched_pair());
    }
    Ok(instant
        .into_iter()
        .zip(release)
        .map(|(instant, release)| ensemble_instant(weight, instant, release))
        .collect())
}

fn ensemble_rows(
    weight: f64,
    instant: Vec<Vec<f32>>,
    release: Vec<Vec<f32>>,
) -> io::Result<Vec<Vec<f32>>> {
    if instant.len() != release.len() {
        return Err(mismatched_pair());
    }
    instant
        .into_iter()
        .zip(release)
        .map(|(instant, release)| ensemble_values(weight, instant, release))
        .collect()
}

fn ensemble_predictions(
    weight: f64,
    instant: Vec<(usize, f32)>,
    release: Vec<(usize, f32)>,
) -> io::Result<Vec<(usize, f32)>> {
    if instant.len() != release.len()
        || instant
            .iter()
            .zip(&release)
            .any(|((instant, _), (release, _))| instant != release)
    {
        return Err(mismatched_pair());
    }
    Ok(instant
        .into_iter()
        .zip(release)
        .map(|((index, instant), (_, release))| (index, ensemble_instant(weight, instant, release)))
        .collect())
}

/// Refuses weights whose input width (with or without the session inputs)
/// is not the one of their model key.
fn check_session_inputs(model: ModelKind, session_inputs: bool) -> io::Result<()> {
    if model.session_inputs() != session_inputs {
        return Err(invalid_input(
            "RWKV weights do not match the model's inputs (session inputs)",
        ));
    }
    Ok(())
}

fn check_module_layers(model: ModelKind, module_layers: [usize; 5]) -> io::Result<()> {
    match model.module_layers() {
        Some(expected) if expected != module_layers => {
            Err(invalid_input("RWKV weights do not match the model"))
        }
        _ => Ok(()),
    }
}

/// The release model and a second small model for RWKV-Instant (the
/// show-time retrain, or the instant-only model) replaying the same history.
/// Both keep their own recurrent state; the release provides the curve,
/// intervals and S90, the instant model provides instant recall and button
/// probabilities, and the answer time comes from the instant model's head
/// when it has one (the head reads the same trunk as the grade
/// probabilities it is mixed with), else from the release's. Every serialized
/// state holds both (`super::paired`). Both models are of one architecture and
/// run on its engine: two small models (Small, Tiny) or the two big models
/// (Big: the show-time big model (SM91s2) and the show-time instant-only big
/// model (SM99)).
///
/// For the Tiny pair every instant recall the pair returns (and the buttons
/// beside it) is the Tiny instant ensemble (SM170) of both models' instant
/// heads, [`instant_ensemble_weight`]. Forecast recall and answer time use the
/// instant model alone. Mixed forecasts also use the release for Curve dates.
pub struct PairedRuntime<E> {
    release: E,
    instant: E,
    /// [`instant_ensemble_weight`] of the pair.
    instant_weight: Option<f64>,
}

pub enum RwkvRuntime {
    Primary(Box<super::RwkvInference>),
    Alternate(Box<super::alternate::RwkvInference>),
    /// An instant-only model alone, for a profile that uses RWKV-Instant and
    /// no RWKV-Curve: instant recall and button probabilities only. Curve
    /// retrievability, intervals and S90 are `None`, there is no answer
    /// time, and workload simulations (which schedule with the curve) fail.
    InstantOnly(Box<super::RwkvInference>),
    /// [`Self::InstantOnly`] on the alternate engine (the instant-only big
    /// model (SM99) with the default features).
    AlternateInstantOnly(Box<super::alternate::RwkvInference>),
    Paired(Box<PairedRuntime<super::RwkvInference>>),
    /// [`Self::Paired`] on the alternate engine (the Big pair with the
    /// default features).
    AlternatePaired(Box<PairedRuntime<super::alternate::RwkvInference>>),
}

/// An independent copy of the model that serves a runtime's answer times
/// (see [`RwkvRuntime::predict_answer_times`]), sharing its weights but no
/// state, so the answer-time recalibration (SM175) can be fitted while the
/// runtime keeps serving the reviewer.
pub enum AnswerTimeRecalibrator {
    Primary(Box<super::RwkvInference>),
    Alternate(Box<super::alternate::RwkvInference>),
}

impl AnswerTimeRecalibrator {
    /// See [`super::RwkvInference::fit_answer_time_recalibration`]: the fit
    /// for `today`'s block from the whole canonical history (the warm-up
    /// rows), or `None` while the history is too short.
    pub fn fit(
        &self,
        reviews: &[ReviewInput],
        today: i64,
    ) -> io::Result<Option<super::AnswerTimeRecalibration>> {
        match self {
            Self::Primary(engine) => engine.fit_answer_time_recalibration(reviews, today),
            Self::Alternate(engine) => engine.fit_answer_time_recalibration(reviews, today),
        }
    }
}

#[derive(Clone)]
pub enum RwkvRuntimeState {
    Primary(super::RwkvInferenceState),
    Alternate(super::alternate::RwkvInferenceState),
    Paired(Box<(super::RwkvInferenceState, super::RwkvInferenceState)>),
    AlternatePaired(
        Box<(
            super::alternate::RwkvInferenceState,
            super::alternate::RwkvInferenceState,
        )>,
    ),
}

/// `$single` runs on a one-model runtime; `$paired` on a paired one (both
/// expand once per engine).
macro_rules! dispatch {
    ($runtime:expr, $engine:ident, $call:expr, $pair:ident => $paired:expr) => {
        match $runtime {
            RwkvRuntime::Primary($engine) => $call,
            RwkvRuntime::Alternate($engine) => $call,
            RwkvRuntime::InstantOnly($engine) => $call,
            RwkvRuntime::AlternateInstantOnly($engine) => $call,
            RwkvRuntime::Paired($pair) => $paired,
            RwkvRuntime::AlternatePaired($pair) => $paired,
        }
    };
}

/// Returns `$body` from the enclosing function for an instant-only runtime
/// on either engine.
macro_rules! return_if_instant_only {
    ($runtime:expr, $engine:ident => $body:expr) => {
        match $runtime {
            RwkvRuntime::InstantOnly($engine) => return $body,
            RwkvRuntime::AlternateInstantOnly($engine) => return $body,
            _ => {}
        }
    };
}

fn invalid_input(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}

fn no_curve_model() -> io::Error {
    invalid_input("RWKV workload simulations need the RWKV-Curve model; the instant-only model has no trained curve")
}

/// A `review` of the instant-only model alone: no curve, intervals or S90.
fn instant_only_review_output(
    (retrievability, button_probabilities, next): (f32, [f32; 4], ReviewStateOwned),
) -> io::Result<ReviewOutput> {
    let take = |state: Option<Vec<u8>>| state.ok_or_else(|| invalid_input("missing RWKV state"));
    Ok(ReviewOutput {
        retrievability,
        curve_retrievability: None,
        button_probabilities,
        current_interval: None,
        current_s90: None,
        intervals: [None; 4],
        s90s: [None; 4],
        card_state: take(next.card)?,
        deck_state: take(next.deck)?,
        note_state: take(next.note)?,
        preset_state: take(next.preset)?,
        global_state: take(next.global)?,
    })
}

/// An output of the instant-only model alone: its curve head is untrained.
fn instant_only_output(
    retrievability: f32,
    button_probabilities: [f32; 4],
) -> ReviewPredictionOutput {
    ReviewPredictionOutput {
        retrievability,
        curve_retrievability: None,
        button_probabilities,
        current_interval: None,
        current_s90: None,
        intervals: [None; 4],
        s90s: [None; 4],
    }
}

fn split_requests(
    requests: Vec<ReviewPredictionRequest>,
) -> io::Result<(Vec<ReviewPredictionRequest>, Vec<ReviewPredictionRequest>)> {
    let mut release = Vec::with_capacity(requests.len());
    let mut instant = Vec::with_capacity(requests.len());
    for request in requests {
        let (release_state, instant_state) = paired::split_owned_state(&request.state)?;
        release.push(ReviewPredictionRequest {
            input: request.input.clone(),
            state: release_state,
        });
        instant.push(ReviewPredictionRequest {
            input: request.input,
            state: instant_state,
        });
    }
    Ok((release, instant))
}

fn instant_requests(
    requests: Vec<ReviewPredictionRequest>,
) -> io::Result<Vec<ReviewPredictionRequest>> {
    requests
        .into_iter()
        .map(|request| {
            let (_, state) = paired::split_owned_state(&request.state)?;
            Ok(ReviewPredictionRequest {
                input: request.input,
                state,
            })
        })
        .collect()
}

fn release_requests(
    requests: Vec<ReviewPredictionRequest>,
) -> io::Result<Vec<ReviewPredictionRequest>> {
    requests
        .into_iter()
        .map(|request| {
            let (state, _) = paired::split_owned_state(&request.state)?;
            Ok(ReviewPredictionRequest {
                input: request.input,
                state,
            })
        })
        .collect()
}

fn spill_path_for_instant(path: &Path) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(".instant");
    PathBuf::from(name)
}

impl<E: Send> PairedRuntime<E> {
    /// Both models advance on every answer, in parallel; their states stay
    /// in step because they see the same inputs in the same order.
    fn advance<T, U>(
        &mut self,
        release: impl FnOnce(&mut E) -> io::Result<T> + Send,
        instant: impl FnOnce(&mut E) -> io::Result<U> + Send,
    ) -> io::Result<(T, U)>
    where
        T: Send,
        U: Send,
    {
        let (release_result, instant_result) =
            rayon::join(|| release(&mut self.release), || instant(&mut self.instant));
        Ok((release_result?, instant_result?))
    }
}

/// The same rank schedule for the other engine (its own copy of the type).
fn alternate_schedule(schedule: super::RankSchedule) -> super::alternate::RankSchedule {
    super::alternate::RankSchedule {
        low: schedule.low,
        switch: schedule.switch,
        high: schedule.high,
    }
}

/// An unpublished full rebuild. Keep only the curve selection and a cursor
/// into the caller's original protobuf. Expanded inputs live for one batch.
pub struct RwkvStateBuild {
    keep_curve: Vec<bool>,
    endpoints: Vec<usize>,
    processed: usize,
    byte_offset: usize,
}

impl RwkvStateBuild {
    pub(super) fn prepare(
        cards: impl Iterator<Item = io::Result<i64>>,
        endpoints: &[usize],
    ) -> io::Result<Self> {
        let mut keep_curve = Vec::with_capacity(cards.size_hint().0);
        let mut last = std::collections::HashMap::new();
        let mut boundaries = endpoints.iter().copied().peekable();
        for (index, card) in cards.enumerate() {
            if boundaries.peek() == Some(&index) {
                last.clear();
                boundaries.next();
            }
            if let Some(previous) = last.insert(card?, index) {
                keep_curve[previous] = false;
            }
            keep_curve.push(true);
        }
        if endpoints.windows(2).any(|ep| ep[0] >= ep[1])
            || endpoints.last().is_some_and(|&end| end > keep_curve.len())
        {
            return Err(invalid_input("invalid RWKV checkpoint boundary"));
        }
        Ok(Self {
            keep_curve,
            endpoints: endpoints.to_vec(),
            processed: 0,
            byte_offset: 0,
        })
    }

    /// The caller checkpoints at the prepared boundaries and discards an
    /// interrupted build. Only those boundaries have a complete set of curves.
    pub fn advance(
        &mut self,
        runtime: &mut RwkvRuntime,
        history: &[u8],
        end: usize,
    ) -> io::Result<()> {
        self.check_end(end)?;
        let mut bytes = history
            .get(self.byte_offset..)
            .ok_or_else(invalid_history)?;
        let mut reviews = Vec::with_capacity(end - self.processed);
        for _ in self.processed..end {
            let review = next_review(&mut bytes)?.ok_or_else(invalid_history)?;
            reviews.push(replay_input(&review)?);
        }
        self.advance_rows(runtime, &reviews)?;
        self.byte_offset = history.len() - bytes.len();
        Ok(())
    }

    fn check_end(&self, end: usize) -> io::Result<()> {
        if end <= self.processed || end > self.keep_curve.len() {
            return Err(invalid_input("invalid RWKV rebuild range"));
        }
        if self
            .endpoints
            .iter()
            .any(|&ep| self.processed < ep && ep < end)
        {
            return Err(invalid_input("skipped RWKV checkpoint"));
        }
        Ok(())
    }

    pub(super) fn advance_rows(
        &mut self,
        runtime: &mut RwkvRuntime,
        rows: &[ReviewInput],
    ) -> io::Result<()> {
        let bytes = dispatch!(runtime, engine, engine.rebuild_bytes_per_row(),
            pair => pair.release.rebuild_bytes_per_row() + pair.instant.rebuild_bytes_per_row());
        self.replay(runtime, rows, super::replay_memory::batch_rows(bytes))
    }

    fn replay(
        &mut self,
        runtime: &mut RwkvRuntime,
        rows: &[ReviewInput],
        batch_rows: usize,
    ) -> io::Result<()> {
        self.check_end(self.processed + rows.len())?;
        for batch in rows.chunks(batch_rows) {
            let end = self.processed + batch.len();
            let keep = &self.keep_curve[self.processed..end];
            let checkpoint = end == self.keep_curve.len() || self.endpoints.contains(&end);
            dispatch!(runtime, engine, engine.replay_state_chunk(None, batch, keep, checkpoint),
                pair => pair.release.replay_state_chunk(Some(&mut pair.instant), batch, keep, checkpoint))?;
            self.processed = end;
        }
        Ok(())
    }
}

fn invalid_history() -> io::Error {
    invalid_input("invalid RWKV history")
}

// Field 1 of RwkvHistoricalReviewInputsResponse is a repeated Review.
// Use prost for keys, lengths, unknown fields and row decoding. Skip the
// checkpoint maps already consumed by Python.
fn next_review(bytes: &mut &[u8]) -> io::Result<Option<HistoryReview>> {
    use prost::encoding::*;
    while !bytes.is_empty() {
        let (tag, wire) = decode_key(bytes).map_err(|_| invalid_history())?;
        if tag == 1 {
            if wire != WireType::LengthDelimited {
                return Err(invalid_history());
            }
            return HistoryReview::decode_length_delimited(bytes)
                .map(Some)
                .map_err(|_| invalid_history());
        }
        skip_field(wire, tag, bytes, DecodeContext::default()).map_err(|_| invalid_history())?;
    }
    Ok(None)
}

pub(super) fn replay_input(row: &HistoryReview) -> io::Result<ReviewInput> {
    Ok(ReviewInput {
        card_id: row.card_id,
        note_id: Some(row.note_id),
        deck_id: Some(row.deck_id),
        preset_id: Some(row.preset_id),
        is_query: false,
        ease: Some(u8::try_from(row.ease).map_err(|_| invalid_input("invalid RWKV answer"))?),
        duration_millis: Some(row.duration_millis),
        card_type: Some(row.card_type),
        day_offset: Some(row.day_offset),
        current_elapsed_days: Some(row.elapsed_days),
        current_elapsed_seconds: Some(row.elapsed_seconds),
        target_retentions: [None; 4],
        enforce_grade_order: true,
        show_millis: Some(row.show_millis),
    })
}

impl RwkvRuntime {
    /// Shared feature preparation assumes both models start from their
    /// initial state. A continuation must use ordinary warm-up.
    pub fn prepare_state_build(
        &self,
        bytes: &[u8],
        endpoints: &[usize],
    ) -> io::Result<Option<RwkvStateBuild>> {
        if dispatch!(self, engine, engine.has_review_history(),
            pair => pair.release.has_review_history() || pair.instant.has_review_history())
        {
            return Ok(None);
        }
        let mut cursor = bytes;
        let cards = std::iter::from_fn(|| next_review(&mut cursor).transpose())
            .map(|row| row.map(|r| r.card_id));
        RwkvStateBuild::prepare(cards, endpoints).map(Some)
    }

    pub fn load_with_precision(
        path: PathBuf,
        target_retention: f32,
        max_interval_days: u32,
        precision: StatePrecision,
        model: ModelKind,
    ) -> io::Result<Self> {
        if model.instant_only() {
            // Small instant-only models need the small-model feature; the
            // instant-only big model (SM99) runs on the big engine of either
            // build.
            if model.small() && !super::SMALL_MODEL {
                return Err(invalid_input("unsupported instant-only RWKV model"));
            }
            return Ok(if model.on_primary_engine() {
                Self::InstantOnly(Box::new(Self::load_primary(
                    path,
                    target_retention,
                    max_interval_days,
                    precision,
                    model,
                )?))
            } else {
                Self::AlternateInstantOnly(Box::new(Self::load_alternate(
                    path,
                    target_retention,
                    max_interval_days,
                    precision,
                    model,
                )?))
            });
        }
        if model.on_primary_engine() {
            Ok(Self::Primary(Box::new(Self::load_primary(
                path,
                target_retention,
                max_interval_days,
                precision,
                model,
            )?)))
        } else {
            Ok(Self::Alternate(Box::new(Self::load_alternate(
                path,
                target_retention,
                max_interval_days,
                precision,
                model,
            )?)))
        }
    }

    fn load_alternate(
        path: PathBuf,
        target_retention: f32,
        max_interval_days: u32,
        precision: StatePrecision,
        model: ModelKind,
    ) -> io::Result<super::alternate::RwkvInference> {
        let precision = match precision {
            StatePrecision::F32 => super::alternate::StatePrecision::F32,
            StatePrecision::Int8 => super::alternate::StatePrecision::Int8,
            StatePrecision::Int4 => super::alternate::StatePrecision::Int4,
            StatePrecision::Int4CardsInt8Notes => {
                super::alternate::StatePrecision::Int4CardsInt8Notes
            }
            StatePrecision::Int8Compact => super::alternate::StatePrecision::Int8Compact,
            StatePrecision::Int4Compact => super::alternate::StatePrecision::Int4Compact,
            StatePrecision::CompactCardsInt8 => super::alternate::StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4 => super::alternate::StatePrecision::CompactCardsInt4,
            StatePrecision::LowRankInt8(schedule) => {
                super::alternate::StatePrecision::LowRankInt8(alternate_schedule(schedule))
            }
            StatePrecision::CompactLowRank(schedule) => {
                super::alternate::StatePrecision::CompactLowRank(alternate_schedule(schedule))
            }
            StatePrecision::LowRankInt6(schedule) => {
                super::alternate::StatePrecision::LowRankInt6(alternate_schedule(schedule))
            }
            StatePrecision::CompactLowRankInt6(schedule) => {
                super::alternate::StatePrecision::CompactLowRankInt6(alternate_schedule(schedule))
            }
            StatePrecision::CompactLowRankBySize(schedule) => {
                super::alternate::StatePrecision::CompactLowRankBySize(alternate_schedule(schedule))
            }
        };
        let engine = super::alternate::RwkvInference::load_with_precision(
            path,
            target_retention,
            max_interval_days,
            precision,
        )?;
        check_module_layers(model, engine.module_layers())?;
        check_session_inputs(model, engine.session_inputs())?;
        if model.leak_free_inputs() {
            engine.with_leak_free_inputs()
        } else {
            Ok(engine)
        }
    }

    fn load_primary(
        path: PathBuf,
        target_retention: f32,
        max_interval_days: u32,
        precision: StatePrecision,
        model: ModelKind,
    ) -> io::Result<super::RwkvInference> {
        let engine = super::RwkvInference::load_with_precision(
            path,
            target_retention,
            max_interval_days,
            precision,
        )?;
        check_module_layers(model, engine.module_layers())?;
        check_session_inputs(model, engine.session_inputs())?;
        if model.leak_free_inputs() {
            engine.with_leak_free_inputs()
        } else {
            Ok(engine)
        }
    }

    /// Loads a release model with an instant model beside it. Both are
    /// distinct models of one architecture (two small models, which need
    /// the small-model feature, or the two big models on the big engine)
    /// with the same inputs and state precision; the instant model may be
    /// instant-only (its curve is never used) or a full model, whose curve
    /// outputs are ignored.
    pub fn load_paired(
        release_path: PathBuf,
        instant_path: PathBuf,
        target_retention: f32,
        max_interval_days: u32,
        precision: StatePrecision,
        release_model: ModelKind,
        instant_model: ModelKind,
    ) -> io::Result<Self> {
        if (release_model.small() && !super::SMALL_MODEL)
            || release_model.small() != instant_model.small()
            || release_model.instant_only()
            || instant_model == release_model
            || release_model.leak_free_inputs() != instant_model.leak_free_inputs()
        {
            return Err(invalid_input("unsupported RWKV model pair"));
        }
        let instant_weight = instant_ensemble_weight(release_model, instant_model);
        if release_model.on_primary_engine() {
            let release = Self::load_primary(
                release_path,
                target_retention,
                max_interval_days,
                precision,
                release_model,
            )?;
            let instant = Self::load_primary(
                instant_path,
                target_retention,
                max_interval_days,
                precision,
                instant_model,
            )?;
            Ok(Self::Paired(Box::new(PairedRuntime {
                release,
                instant,
                instant_weight,
            })))
        } else {
            let release = Self::load_alternate(
                release_path,
                target_retention,
                max_interval_days,
                precision,
                release_model,
            )?;
            let instant = Self::load_alternate(
                instant_path,
                target_retention,
                max_interval_days,
                precision,
                instant_model,
            )?;
            Ok(Self::AlternatePaired(Box::new(PairedRuntime {
                release,
                instant,
                instant_weight,
            })))
        }
    }

    /// The weight of the instant model's logit in this runtime's instant
    /// recall (the Tiny instant ensemble (SM170)): only the Tiny pair has
    /// one; every other pair and every one-model runtime has none.
    pub fn instant_ensemble_weight(&self) -> Option<f64> {
        match self {
            Self::Paired(pair) => pair.instant_weight,
            Self::AlternatePaired(pair) => pair.instant_weight,
            _ => None,
        }
    }

    pub fn is_paired(&self) -> bool {
        matches!(self, Self::Paired(_) | Self::AlternatePaired(_))
    }

    fn is_instant_only(&self) -> bool {
        matches!(self, Self::InstantOnly(_) | Self::AlternateInstantOnly(_))
    }

    /// Whether this runtime provides curve retrievability, intervals and S90.
    pub fn has_curve(&self) -> bool {
        !self.is_instant_only()
    }

    pub fn state_for_card(&self, card_id: i64) -> RwkvRuntimeState {
        match self {
            Self::Primary(engine) | Self::InstantOnly(engine) => {
                RwkvRuntimeState::Primary(engine.state_for_card(card_id))
            }
            Self::Alternate(engine) | Self::AlternateInstantOnly(engine) => {
                RwkvRuntimeState::Alternate(engine.state_for_card(card_id))
            }
            Self::Paired(pair) => RwkvRuntimeState::Paired(Box::new((
                pair.release.state_for_card(card_id),
                pair.instant.state_for_card(card_id),
            ))),
            Self::AlternatePaired(pair) => RwkvRuntimeState::AlternatePaired(Box::new((
                pair.release.state_for_card(card_id),
                pair.instant.state_for_card(card_id),
            ))),
        }
    }

    pub fn state_for_review(
        &self,
        card_id: i64,
        note_id: Option<i64>,
        deck_id: Option<i64>,
        preset_id: Option<i64>,
    ) -> RwkvRuntimeState {
        match self {
            Self::Primary(engine) | Self::InstantOnly(engine) => RwkvRuntimeState::Primary(
                engine.state_for_review(card_id, note_id, deck_id, preset_id),
            ),
            Self::Alternate(engine) | Self::AlternateInstantOnly(engine) => {
                RwkvRuntimeState::Alternate(
                    engine.state_for_review(card_id, note_id, deck_id, preset_id),
                )
            }
            Self::Paired(pair) => RwkvRuntimeState::Paired(Box::new((
                pair.release
                    .state_for_review(card_id, note_id, deck_id, preset_id),
                pair.instant
                    .state_for_review(card_id, note_id, deck_id, preset_id),
            ))),
            Self::AlternatePaired(pair) => RwkvRuntimeState::AlternatePaired(Box::new((
                pair.release
                    .state_for_review(card_id, note_id, deck_id, preset_id),
                pair.instant
                    .state_for_review(card_id, note_id, deck_id, preset_id),
            ))),
        }
    }

    pub fn restore_state(&mut self, state: &RwkvRuntimeState) -> io::Result<()> {
        match (self, state) {
            (
                Self::Primary(engine) | Self::InstantOnly(engine),
                RwkvRuntimeState::Primary(state),
            ) => engine.restore_state(state),
            (
                Self::Alternate(engine) | Self::AlternateInstantOnly(engine),
                RwkvRuntimeState::Alternate(state),
            ) => engine.restore_state(state),
            (Self::Paired(pair), RwkvRuntimeState::Paired(state)) => {
                pair.release.restore_state(&state.0);
                pair.instant.restore_state(&state.1);
            }
            (Self::AlternatePaired(pair), RwkvRuntimeState::AlternatePaired(state)) => {
                pair.release.restore_state(&state.0);
                pair.instant.restore_state(&state.1);
            }
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "RWKV undo state belongs to a different model",
                ))
            }
        }
        Ok(())
    }

    pub fn review(
        &mut self,
        input: ReviewInput,
        state: ReviewState<'_>,
    ) -> io::Result<ReviewOutput> {
        return_if_instant_only!(self, engine => instant_only_review_output(
            engine.review_query_outputs(input, state)?,
        ));
        dispatch!(self, engine, engine.review(input, state), pair => {
            let weight = pair.instant_weight;
            let (release_state, instant_state) = paired::split_review_state(&state)?;
            let release_input = input.clone();
            let (mut output, (retrievability, button_probabilities, next)) = pair.advance(
                |release| release.review(release_input, paired::as_review_state(&release_state)),
                |instant| instant.review_query_outputs(input, paired::as_review_state(&instant_state)),
            )?;
            let join = |release: &[u8], instant: Option<Vec<u8>>| -> io::Result<Vec<u8>> {
                let instant = instant.ok_or_else(|| invalid_input("missing instant RWKV state"))?;
                Ok(paired::join_state(release, &instant))
            };
            (output.retrievability, output.button_probabilities) = paired_instant_outputs(
                weight,
                (retrievability, button_probabilities),
                output.retrievability,
            );
            output.card_state = join(&output.card_state, next.card)?;
            output.deck_state = join(&output.deck_state, next.deck)?;
            output.note_state = join(&output.note_state, next.note)?;
            output.preset_state = join(&output.preset_state, next.preset)?;
            output.global_state = join(&output.global_state, next.global)?;
            Ok(output)
        })
    }

    pub fn predict_many(
        &mut self,
        requests: Vec<ReviewPredictionRequest>,
    ) -> io::Result<Vec<ReviewPredictionOutput>> {
        return_if_instant_only!(self, engine => Ok(engine
            .predict_query_outputs_many(&requests)?
            .into_iter()
            .map(|(retrievability, buttons)| instant_only_output(retrievability, buttons))
            .collect()));
        dispatch!(self, engine, engine.predict_many(requests), pair => {
            let weight = pair.instant_weight;
            let (release_requests, instant_requests) = split_requests(requests)?;
            let (mut outputs, instant_outputs) = pair.advance(
                |release| release.predict_many(release_requests),
                |instant| instant.predict_query_outputs_many(&instant_requests),
            )?;
            if outputs.len() != instant_outputs.len() {
                return Err(mismatched_pair());
            }
            for (output, instant) in outputs.iter_mut().zip(instant_outputs) {
                (output.retrievability, output.button_probabilities) =
                    paired_instant_outputs(weight, instant, output.retrievability);
            }
            Ok(outputs)
        })
    }

    pub fn predict_retrievability_many(
        &mut self,
        requests: Vec<ReviewPredictionRequest>,
    ) -> io::Result<Vec<f32>> {
        dispatch!(self, engine, engine.predict_retrievability_many(requests), pair => {
            match pair.instant_weight {
                None => pair
                    .instant
                    .predict_retrievability_many(instant_requests(requests)?),
                Some(weight) => {
                    let (release_requests, instant_requests) = split_requests(requests)?;
                    let (release, instant) = pair.advance(
                        |release| release.predict_retrievability_many(release_requests),
                        |instant| instant.predict_retrievability_many(instant_requests),
                    )?;
                    ensemble_values(weight, instant, release)
                }
            }
        })
    }

    /// Whether the model folder had the optional answer-time head (for a
    /// paired runtime: either model's folder). Each head was trained on its
    /// own frozen model, so an instant-only model alone answers with its own
    /// head.
    pub fn has_answer_time_head(&self) -> bool {
        dispatch!(self, engine, engine.has_answer_time_head(), pair => {
            pair.instant.has_answer_time_head() || pair.release.has_answer_time_head()
        })
    }

    /// Whether a paired runtime's answer time comes from its instant model
    /// (see [`Self::predict_answer_times`]); false for one model.
    pub fn answer_time_from_instant_model(&self) -> bool {
        match self {
            Self::Paired(pair) => pair.instant.has_answer_time_head(),
            Self::AlternatePaired(pair) => pair.instant.has_answer_time_head(),
            _ => false,
        }
    }

    /// See [`super::RwkvInference::predict_answer_times`]. Every head runs
    /// on the state of the model it was trained on. A paired runtime uses
    /// the instant model's head when it has one: RWKV-Instant's grade
    /// probabilities come from that model, and the head's per-grade times
    /// are mixed with the grade probabilities of its own trunk, as in its
    /// training and scoring (the time heads for the family (SM117)).
    /// Otherwise it uses the release's head on the release's state.
    pub fn predict_answer_times(
        &mut self,
        requests: Vec<ReviewPredictionRequest>,
        history: Vec<[f32; super::ANSWER_TIME_FEATURES]>,
    ) -> io::Result<Vec<Option<super::AnswerTimePrediction>>> {
        dispatch!(self, engine, engine.predict_answer_times(requests, history), pair => {
            if pair.instant.has_answer_time_head() {
                pair.instant
                    .predict_answer_times(instant_requests(requests)?, history)
            } else {
                pair.release
                    .predict_answer_times(release_requests(requests)?, history)
            }
        })
    }

    /// The model whose head serves [`Self::predict_answer_times`], as an
    /// [`AnswerTimeRecalibrator`]; `None` without an answer-time head.
    pub fn answer_time_recalibrator(&self) -> Option<AnswerTimeRecalibrator> {
        fn primary(engine: &super::RwkvInference) -> Option<AnswerTimeRecalibrator> {
            engine
                .answer_time_recalibration_worker()
                .map(|worker| AnswerTimeRecalibrator::Primary(Box::new(worker)))
        }
        fn alternate(engine: &super::alternate::RwkvInference) -> Option<AnswerTimeRecalibrator> {
            engine
                .answer_time_recalibration_worker()
                .map(|worker| AnswerTimeRecalibrator::Alternate(Box::new(worker)))
        }
        match self {
            Self::Primary(engine) | Self::InstantOnly(engine) => primary(engine),
            Self::Alternate(engine) | Self::AlternateInstantOnly(engine) => alternate(engine),
            Self::Paired(pair) if pair.instant.has_answer_time_head() => primary(&pair.instant),
            Self::Paired(pair) => primary(&pair.release),
            Self::AlternatePaired(pair) if pair.instant.has_answer_time_head() => {
                alternate(&pair.instant)
            }
            Self::AlternatePaired(pair) => alternate(&pair.release),
        }
    }

    pub fn predict_retrievability_many_from_warm_up(
        &mut self,
        inputs: Vec<ReviewInput>,
    ) -> io::Result<Vec<f32>> {
        dispatch!(
            self,
            engine,
            engine.predict_retrievability_many_from_warm_up(inputs),
            pair => match pair.instant_weight {
                None => pair.instant.predict_retrievability_many_from_warm_up(inputs),
                Some(weight) => {
                    let release_inputs = inputs.clone();
                    let (release, instant) = pair.advance(
                        |release| release.predict_retrievability_many_from_warm_up(release_inputs),
                        |instant| instant.predict_retrievability_many_from_warm_up(inputs),
                    )?;
                    ensemble_values(weight, instant, release)
                }
            }
        )
    }

    pub fn predict_retrievability_many_after_review(
        &self,
        answer: ReviewInput,
        query_inputs: Vec<ReviewInput>,
        snapshot: RwkvWorkloadSimulationSnapshot,
    ) -> io::Result<Vec<f32>> {
        dispatch!(
            self,
            engine,
            engine.predict_retrievability_many_after_review(answer, query_inputs, snapshot),
            pair => match pair.instant_weight {
                None => pair.instant.predict_retrievability_many_after_review(
                    answer,
                    query_inputs,
                    paired::simulation_snapshot_half(snapshot, true)?,
                ),
                Some(weight) => {
                    let (release_half, instant_half) = paired::simulation_snapshot_halves(snapshot)?;
                    let release = pair.release.predict_retrievability_many_after_review(
                        answer.clone(),
                        query_inputs.clone(),
                        release_half,
                    )?;
                    let instant = pair.instant.predict_retrievability_many_after_review(
                        answer,
                        query_inputs,
                        instant_half,
                    )?;
                    ensemble_values(weight, instant, release)
                }
            }
        )
    }

    pub fn predict_retrievability_many_after_reviews(
        &self,
        answers: Vec<ReviewInput>,
        query_inputs: Vec<ReviewInput>,
        snapshot: RwkvWorkloadSimulationSnapshot,
    ) -> io::Result<Vec<Vec<f32>>> {
        dispatch!(
            self,
            engine,
            engine.predict_retrievability_many_after_reviews(answers, query_inputs, snapshot),
            pair => match pair.instant_weight {
                None => pair.instant.predict_retrievability_many_after_reviews(
                    answers,
                    query_inputs,
                    paired::simulation_snapshot_half(snapshot, true)?,
                ),
                Some(weight) => {
                    let (release_half, instant_half) = paired::simulation_snapshot_halves(snapshot)?;
                    let release = pair.release.predict_retrievability_many_after_reviews(
                        answers.clone(),
                        query_inputs.clone(),
                        release_half,
                    )?;
                    let instant = pair.instant.predict_retrievability_many_after_reviews(
                        answers,
                        query_inputs,
                        instant_half,
                    )?;
                    ensemble_rows(weight, instant, release)
                }
            }
        )
    }

    pub fn predict_retrievability_many_after_reviews_from_warm_up(
        &mut self,
        answers: Vec<ReviewInput>,
        query_inputs: Vec<ReviewInput>,
    ) -> io::Result<Vec<Vec<f32>>> {
        dispatch!(
            self,
            engine,
            engine.predict_retrievability_many_after_reviews_from_warm_up(answers, query_inputs),
            pair => match pair.instant_weight {
                None => pair
                    .instant
                    .predict_retrievability_many_after_reviews_from_warm_up(answers, query_inputs),
                Some(weight) => {
                    let release_answers = answers.clone();
                    let release_queries = query_inputs.clone();
                    let (release, instant) = pair.advance(
                        |release| {
                            release.predict_retrievability_many_after_reviews_from_warm_up(
                                release_answers,
                                release_queries,
                            )
                        },
                        |instant| {
                            instant.predict_retrievability_many_after_reviews_from_warm_up(
                                answers,
                                query_inputs,
                            )
                        },
                    )?;
                    ensemble_rows(weight, instant, release)
                }
            }
        )
    }

    pub fn warm_up_reviews(
        &mut self,
        reviews: Vec<ReviewInput>,
        record_predictions: bool,
    ) -> io::Result<Vec<(usize, f32)>> {
        dispatch!(self, engine, engine.warm_up_reviews(reviews, record_predictions), pair => {
            let weight = pair.instant_weight.filter(|_| record_predictions);
            let release_reviews = reviews.clone();
            let (release, instant) = pair.advance(
                |release| release.warm_up_reviews(release_reviews, weight.is_some()),
                |instant| instant.warm_up_reviews(reviews, record_predictions),
            )?;
            match weight {
                Some(weight) => ensemble_predictions(weight, instant, release),
                None => Ok(instant),
            }
        })
    }

    pub fn forecast_history_predictions(
        &self,
        reviews: Vec<ReviewInput>,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
    ) -> io::Result<Vec<(usize, f32)>> {
        dispatch!(
            self,
            engine,
            engine.forecast_history_predictions(reviews, progress),
            pair => match pair.instant_weight {
                None => pair.instant.forecast_history_predictions(reviews, progress),
                Some(weight) => {
                    // The release runs first: each model reports half of the
                    // progress.
                    let release = pair.release.forecast_history_predictions(
                        reviews.clone(),
                        &mut |done, total| progress(done / 2, total),
                    )?;
                    let instant = pair.instant.forecast_history_predictions(
                        reviews,
                        &mut |done, total| progress(total / 2 + done.div_ceil(2), total),
                    )?;
                    ensemble_predictions(weight, instant, release)
                }
            }
        )
    }

    /// Replay answers and return each answer's immediate post-review
    /// prediction.
    pub fn warm_up_reviews_post(
        &mut self,
        reviews: Vec<ReviewInput>,
    ) -> io::Result<Vec<(usize, f32)>> {
        dispatch!(self, engine, engine.warm_up_reviews_post(reviews), pair => {
            let release_reviews = reviews.clone();
            match pair.instant_weight {
                None => pair
                    .advance(
                        |release| release.warm_up_reviews(release_reviews, false),
                        |instant| instant.warm_up_reviews_post(reviews),
                    )
                    .map(|(_, predictions)| predictions),
                Some(weight) => {
                    let (release, instant) = pair.advance(
                        |release| release.warm_up_reviews_post(release_reviews),
                        |instant| instant.warm_up_reviews_post(reviews),
                    )?;
                    ensemble_predictions(weight, instant, release)
                }
            }
        })
    }

    pub fn warm_up_reviews_query(
        &mut self,
        reviews: Vec<ReviewInput>,
        queries: Vec<ReviewInput>,
        after: bool,
    ) -> io::Result<Vec<(usize, f32)>> {
        dispatch!(self, engine, engine.warm_up_reviews_query(reviews, queries, after), pair => {
            // Validate before either model advances (the instant model checks
            // the same rule before its replay).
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
                return Err(invalid_input("invalid replay queries"));
            }
            let release_reviews = reviews.clone();
            match pair.instant_weight {
                None => pair
                    .advance(
                        |release| release.warm_up_reviews(release_reviews, false),
                        |instant| instant.warm_up_reviews_query(reviews, queries, after),
                    )
                    .map(|(_, predictions)| predictions),
                Some(weight) => {
                    let release_queries = queries.clone();
                    let (release, instant) = pair.advance(
                        |release| {
                            release.warm_up_reviews_query(release_reviews, release_queries, after)
                        },
                        |instant| instant.warm_up_reviews_query(reviews, queries, after),
                    )?;
                    ensemble_predictions(weight, instant, release)
                }
            }
        })
    }

    pub fn warm_up_snapshot(&self) -> io::Result<RwkvWarmUpSnapshot> {
        dispatch!(self, engine, Ok(engine.warm_up_snapshot()), pair => {
            paired::join_warm_up_snapshot(
                pair.release.warm_up_snapshot(),
                pair.instant.warm_up_snapshot(),
            )
        })
    }

    pub fn warm_up_state(&self, input: &ReviewInput) -> io::Result<ReviewStateOwned> {
        dispatch!(self, engine, Ok(engine.warm_up_state(input)), pair => {
            paired::join_owned_state(
                pair.release.warm_up_state(input),
                pair.instant.warm_up_state(input),
            )
        })
    }

    pub fn append_warm_up_snapshot_binary(&self, path: PathBuf) -> io::Result<()> {
        dispatch!(self, engine, engine.append_warm_up_snapshot_binary(path), pair => {
            pair.release
                .append_paired_warm_up_snapshot_binary(&pair.instant, path)
        })
    }

    // Keep the engine checkpoint API unchanged at the dispatch boundary.
    #[allow(clippy::too_many_arguments)]
    pub fn write_warm_up_state_checkpoint(
        &mut self,
        path: PathBuf,
        store_generation: &str,
        parent_segment_id: Option<i64>,
        last_review_id: i64,
        review_count: i64,
        history_hash: &str,
        replay_key: &str,
        previous_review_ids: &[u8],
        previous_intervals: &[u8],
        review_counts: &[u8],
        full: bool,
        durable: bool,
    ) -> io::Result<i64> {
        dispatch!(
            self,
            engine,
            engine.write_warm_up_state_checkpoint(
                path,
                store_generation,
                parent_segment_id,
                last_review_id,
                review_count,
                history_hash,
                replay_key,
                previous_review_ids,
                previous_intervals,
                review_counts,
                full,
                durable
            ),
            pair => {
                let PairedRuntime { release, instant, .. } = &mut **pair;
                release.write_paired_warm_up_state_checkpoint(
                    instant,
                    path,
                    store_generation,
                    parent_segment_id,
                    last_review_id,
                    review_count,
                    history_hash,
                    replay_key,
                    previous_review_ids,
                    previous_intervals,
                    review_counts,
                    full,
                    durable,
                )
            }
        )
    }

    pub fn finish_warm_up_state_checkpoints(&mut self) -> io::Result<()> {
        dispatch!(self, engine, engine.finish_warm_up_state_checkpoints(), pair => {
            pair.release.finish_warm_up_state_checkpoints()?;
            pair.instant.finish_warm_up_state_checkpoints()
        })
    }

    pub fn restore_warm_up_state_checkpoint(
        &mut self,
        path: PathBuf,
        store_generation: &str,
        segment_id: i64,
    ) -> io::Result<()> {
        dispatch!(
            self,
            engine,
            engine.restore_warm_up_state_checkpoint(path, store_generation, segment_id),
            pair => {
                let PairedRuntime { release, instant, .. } = &mut **pair;
                release.restore_paired_warm_up_state_checkpoint(
                    instant,
                    path,
                    store_generation,
                    segment_id,
                )
            }
        )
    }

    pub fn restore_warm_up_snapshot(&mut self, snapshot: RwkvWarmUpSnapshot) -> io::Result<()> {
        dispatch!(self, engine, engine.restore_warm_up_snapshot(snapshot), pair => {
            let (release, instant) = paired::split_warm_up_snapshot(&snapshot)?;
            drop(snapshot);
            pair.release.restore_warm_up_snapshot(release)?;
            pair.instant.restore_warm_up_snapshot(instant)
        })
    }

    pub fn restore_warm_up_state(
        &mut self,
        card_id: i64,
        note_id: Option<i64>,
        deck_id: Option<i64>,
        preset_id: Option<i64>,
        state: ReviewStateOwned,
    ) -> io::Result<()> {
        dispatch!(
            self,
            engine,
            engine.restore_warm_up_state(card_id, note_id, deck_id, preset_id, state),
            pair => {
                let (release, instant) = paired::split_owned_state(&state)?;
                pair.release
                    .restore_warm_up_state(card_id, note_id, deck_id, preset_id, release)?;
                pair.instant
                    .restore_warm_up_state(card_id, note_id, deck_id, preset_id, instant)
            }
        )
    }

    pub fn stash_warm_up_state(&mut self) -> io::Result<()> {
        dispatch!(self, engine, engine.stash_warm_up_state(), pair => {
            pair.release.stash_warm_up_state()?;
            if let Err(error) = pair.instant.stash_warm_up_state() {
                pair.release.restore_stashed_warm_up_state()?;
                return Err(error);
            }
            Ok(())
        })
    }

    /// A paired runtime spills the instant model's state next to `path`.
    pub fn stash_warm_up_state_to_file(&mut self, path: &Path) -> io::Result<()> {
        dispatch!(self, engine, engine.stash_warm_up_state_to_file(path), pair => {
            pair.release.stash_warm_up_state_to_file(path)?;
            if let Err(error) = pair
                .instant
                .stash_warm_up_state_to_file(&spill_path_for_instant(path))
            {
                pair.release.restore_stashed_warm_up_state()?;
                return Err(error);
            }
            Ok(())
        })
    }

    pub fn restore_stashed_warm_up_state(&mut self) -> io::Result<()> {
        dispatch!(self, engine, engine.restore_stashed_warm_up_state(), pair => {
            pair.release.restore_stashed_warm_up_state()?;
            pair.instant.restore_stashed_warm_up_state()
        })
    }

    pub fn discard_stashed_warm_up_state(&mut self) {
        dispatch!(self, engine, engine.discard_stashed_warm_up_state(), pair => {
            pair.release.discard_stashed_warm_up_state();
            pair.instant.discard_stashed_warm_up_state();
        })
    }

    pub fn reset_warm_up_state(&mut self) {
        dispatch!(self, engine, engine.reset_warm_up_state(), pair => {
            pair.release.reset_warm_up_state();
            pair.instant.reset_warm_up_state();
        })
    }

    pub fn cache_state(&self) -> Vec<u8> {
        dispatch!(self, engine, engine.cache_state(), pair => {
            paired::join_cache(&pair.release.cache_state(), &pair.instant.cache_state())
        })
    }

    pub fn restore_cache_state(&mut self, bytes: &[u8]) -> io::Result<()> {
        dispatch!(self, engine, engine.restore_cache_state(bytes), pair => {
            let (release, instant) = paired::split_cache(bytes)?;
            pair.release.restore_cache_state(release)?;
            pair.instant.restore_cache_state(instant)
        })
    }

    /// Workload simulations schedule with the curve: a paired runtime runs
    /// them on the release model.
    pub fn simulate_workload(
        &self,
        inputs: Vec<RwkvWorkloadSimulationInput>,
        snapshot: RwkvWorkloadSimulationSnapshot,
        config: RwkvWorkloadSimulationConfig,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
    ) -> io::Result<RwkvWorkloadSimulationOutput> {
        if self.is_instant_only() {
            return Err(no_curve_model());
        }
        dispatch!(
            self,
            engine,
            engine.simulate_workload(inputs, snapshot, config, progress),
            pair => pair.release.simulate_workload(
                inputs,
                paired::simulation_snapshot_half(snapshot, false)?,
                config,
                progress,
            )
        )
    }

    pub fn simulate_workload_from_warm_up(
        &self,
        inputs: Vec<RwkvWorkloadSimulationInput>,
        config: RwkvWorkloadSimulationConfig,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
    ) -> io::Result<RwkvWorkloadSimulationOutput> {
        if self.is_instant_only() {
            return Err(no_curve_model());
        }
        dispatch!(
            self,
            engine,
            engine.simulate_workload_from_warm_up(inputs, config, progress),
            pair => pair.release.simulate_workload_from_warm_up(inputs, config, progress)
        )
    }

    /// The forecast schedules RWKV presets with the curve, so a paired runtime
    /// runs it on the release model.
    pub fn forecast_workload_from_warm_up(
        &self,
        inputs: Vec<RwkvForecastCard>,
        config: RwkvWorkloadForecastConfig,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
    ) -> io::Result<RwkvWorkloadForecastOutput> {
        if self.is_instant_only() {
            return Err(no_curve_model());
        }
        dispatch!(
            self,
            engine,
            engine.forecast_workload_from_warm_up(inputs, config, progress),
            pair => pair.release.forecast_workload_from_warm_up(inputs, config, progress)
        )
    }

    pub fn forecast_instant_workload_from_warm_up(
        &self,
        inputs: Vec<RwkvInstantForecastCard>,
        config: RwkvInstantForecastConfig,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
        day_progress: &mut dyn FnMut(u32, u32, RwkvForecastDayValues) -> io::Result<()>,
    ) -> io::Result<RwkvWorkloadForecastOutput> {
        // A Curve fallback on an Instant deck does not drive eligibility.
        // Only date-driven cards need a trained Curve head in this simulation.
        let curve_presets: HashSet<_> = config
            .deck_configs
            .iter()
            .filter(|preset| preset.inner.rwkv_review_enabled)
            .map(|preset| preset.id)
            .collect();
        let curve_decks: HashSet<_> = config
            .decks
            .iter()
            .filter(|deck| {
                deck.config_id()
                    .is_some_and(|id| curve_presets.contains(&id))
            })
            .map(|deck| deck.id.0)
            .collect();
        let needs_curve = inputs
            .iter()
            .any(|card| !card.instant_enabled && curve_decks.contains(&card.group));
        if needs_curve && !self.has_curve() {
            return Err(no_curve_model());
        }
        dispatch!(
            self,
            engine,
            engine.forecast_instant_workload_from_warm_up(inputs, config, progress, day_progress),
            pair => pair.instant.forecast_with_curve(
                inputs, config, needs_curve.then_some(&pair.release), progress, day_progress
            )
        )
    }

    pub fn compare_workloads_from_warm_up(
        &self,
        inputs: Vec<RwkvComparisonCard>,
        config: RwkvComparisonConfig,
        progress: &mut dyn FnMut(u32, u32) -> io::Result<()>,
    ) -> io::Result<RwkvComparisonOutput> {
        if self.is_instant_only() {
            return Err(no_curve_model());
        }
        dispatch!(
            self,
            engine,
            engine.compare_workloads_from_warm_up(inputs, config, progress),
            pair => pair.release.compare_workloads_from_warm_up(inputs, config, progress)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn weights_path(model: ModelKind) -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(match model {
            ModelKind::Legacy => "../qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin",
            ModelKind::Sm40 => "../qt/aqt/rwkv_inference/sm40v2/weights.f32.bin",
            ModelKind::Sm36 => "../qt/aqt/rwkv_inference/sm36/weights.f32.bin",
            ModelKind::Sm55 => "../qt/aqt/rwkv_inference/sm55/weights.f32.bin",
            ModelKind::Sm56 => "../qt/aqt/rwkv_inference/sm56/weights.f32.bin",
            ModelKind::Sm72 => "../qt/aqt/rwkv_inference/sm72/weights.f32.bin",
            ModelKind::Sm72e20 => "../qt/aqt/rwkv_inference/sm72e20/weights.f32.bin",
            ModelKind::Sm72e25 => "../qt/aqt/rwkv_inference/sm72e25/weights.f32.bin",
            ModelKind::Sm92 => "../qt/aqt/rwkv_inference/sm92/weights.f32.bin",
            ModelKind::Sm118 => "../qt/aqt/rwkv_inference/sm118/weights.f32.bin",
            ModelKind::Sm57 => "../qt/aqt/rwkv_inference/sm57/weights.f32.bin",
            ModelKind::Sm98 => "../qt/aqt/rwkv_inference/sm98/weights.f32.bin",
            ModelKind::Sm101 => "../qt/aqt/rwkv_inference/sm101/weights.f32.bin",
            ModelKind::Sm99 => "../qt/aqt/rwkv_inference/sm99/weights.f32.bin",
            ModelKind::Sm106 => "../qt/aqt/rwkv_inference/sm106/weights.f32.bin",
            ModelKind::Sm113 => "../qt/aqt/rwkv_inference/sm113/weights.f32.bin",
            ModelKind::Sm115 => "../qt/aqt/rwkv_inference/sm115/weights.f32.bin",
            ModelKind::Sm130Th => "../qt/aqt/rwkv_inference/sm130th/weights.f32.bin",
            ModelKind::Sm130Io => "../qt/aqt/rwkv_inference/sm130io/weights.f32.bin",
            ModelKind::Sm242Io => "../qt/aqt/rwkv_inference/sm242io/weights.f32.bin",
            ModelKind::Sm243Io => "../qt/aqt/rwkv_inference/sm243io/weights.f32.bin",
            ModelKind::Sm187 => "../qt/aqt/rwkv_inference/sm187/weights.f32.bin",
            ModelKind::Sm188 => "../qt/aqt/rwkv_inference/sm188/weights.f32.bin",
            ModelKind::Sm195Th => "../qt/aqt/rwkv_inference/sm195th/weights.f32.bin",
            ModelKind::Sm197Sio => "../qt/aqt/rwkv_inference/sm197sio/weights.f32.bin",
            ModelKind::Sm197Tth => "../qt/aqt/rwkv_inference/sm197tth/weights.f32.bin",
            ModelKind::Sm189Tio => "../qt/aqt/rwkv_inference/sm189tio/weights.f32.bin",
            ModelKind::Sm204Tio => "../qt/aqt/rwkv_inference/sm204tio/weights.f32.bin",
            ModelKind::Sm205Sio => "../qt/aqt/rwkv_inference/sm205sio/weights.f32.bin",
            ModelKind::Sm209Tth => "../qt/aqt/rwkv_inference/sm209tth/weights.f32.bin",
            ModelKind::Sm217Tth => "../qt/aqt/rwkv_inference/sm217tth/weights.f32.bin",
            ModelKind::Sm217Tio => "../qt/aqt/rwkv_inference/sm217tio/weights.f32.bin",
        })
    }

    fn load(model: ModelKind, precision: StatePrecision) -> RwkvRuntime {
        RwkvRuntime::load_with_precision(weights_path(model), 0.9, 36_500, precision, model)
            .unwrap()
    }

    #[test]
    fn rwkv_rebuild_rejects_malformed_history() {
        let runtime = load(ModelKind::Sm130Th, StatePrecision::F32);
        for bytes in [&[0x0a, 0x02, 0x08][..], &[0x08, 0x01], &[0x00]] {
            assert!(runtime.prepare_state_build(bytes, &[]).is_err());
        }
    }

    #[test]
    fn rwkv_rebuild_rejects_skipped_checkpoints_before_advancing() {
        let reviews = crate::rwkv::precision_tests::reviews(5);
        assert!(RwkvStateBuild::prepare(reviews.iter().map(|r| Ok(r.card_id)), &[4, 3]).is_err());
        assert!(RwkvStateBuild::prepare(reviews.iter().map(|r| Ok(r.card_id)), &[6]).is_err());
        let mut build =
            RwkvStateBuild::prepare(reviews.iter().map(|r| Ok(r.card_id)), &[3]).unwrap();
        let mut runtime = load(ModelKind::Sm130Th, StatePrecision::F32);
        let initial = runtime.cache_state();
        for end in [0, 4, 6] {
            assert!(build.advance(&mut runtime, &[], end).is_err());
            assert_eq!(runtime.cache_state(), initial);
        }
        build.advance_rows(&mut runtime, &reviews[..3]).unwrap();
        build.advance_rows(&mut runtime, &reviews[3..]).unwrap();
    }

    #[test]
    fn rwkv_rebuild_matches_regular_replay_at_each_checkpoint() {
        let precision = StatePrecision::parse("compact_lowrank").unwrap();
        let mut reviews = crate::rwkv::precision_tests::reviews(57);
        for (i, review) in reviews.iter_mut().enumerate() {
            review.show_millis = Some(1_700_000_000_000 + i as i64 * 8_000);
        }
        for (model, instant) in [
            (ModelKind::Legacy, None),
            (ModelKind::Sm118, None),
            (ModelKind::Sm130Th, None),
            (ModelKind::Sm209Tth, None),
            (ModelKind::Sm187, None),
            (ModelKind::Sm188, None),
            (ModelKind::Sm187, Some(ModelKind::Sm188)),
            (ModelKind::Sm195Th, None),
            (ModelKind::Sm205Sio, None),
            (ModelKind::Sm195Th, Some(ModelKind::Sm205Sio)),
            (ModelKind::Sm217Tth, None),
            (ModelKind::Sm217Tio, None),
            (ModelKind::Sm217Tth, Some(ModelKind::Sm217Tio)),
            (ModelKind::Sm242Io, None),
            (ModelKind::Sm243Io, None),
            (ModelKind::Sm118, Some(ModelKind::Sm242Io)),
            (ModelKind::Sm130Th, Some(ModelKind::Sm243Io)),
        ] {
            // Small and Tiny Instant-Only models need the small-model feature.
            let small_instant = |kind: ModelKind| kind.instant_only() && kind.small();
            if !super::super::SMALL_MODEL
                && (small_instant(model) || instant.is_some_and(small_instant))
            {
                continue;
            }
            let runtime = || match instant {
                None => load(model, precision),
                Some(instant) => RwkvRuntime::load_paired(
                    weights_path(model),
                    weights_path(instant),
                    0.9,
                    36_500,
                    precision,
                    model,
                    instant,
                )
                .unwrap(),
            };
            let mut reference = runtime();
            let mut actual = runtime();
            let mut build =
                RwkvStateBuild::prepare(reviews.iter().map(|r| Ok(r.card_id)), &[34]).unwrap();
            let mut start = 0;
            // Some batches contain no final curves, others include cards
            // whose immediate predecessor is in the previous batch.
            for end in [13, 30, 34, 39, 57] {
                build.replay(&mut actual, &reviews[start..end], 5).unwrap();
                reference
                    .warm_up_reviews(reviews[start..end].to_vec(), false)
                    .unwrap();
                start = end;
                if end == 34 || end == 57 {
                    assert_eq!(
                        actual.cache_state(),
                        reference.cache_state(),
                        "{model:?} {instant:?}"
                    );
                    for input in &reviews[..7] {
                        let a = actual.warm_up_state(input).unwrap();
                        let b = reference.warm_up_state(input).unwrap();
                        assert_eq!(
                            [a.card, a.note, a.deck, a.preset, a.global],
                            [b.card, b.note, b.deck, b.preset, b.global]
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn rwkv_runtime_restores_each_model_at_each_precision() {
        for precision in [
            StatePrecision::F32,
            StatePrecision::Int8,
            StatePrecision::Int4CardsInt8Notes,
            StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4,
        ] {
            let mut legacy = load(ModelKind::Legacy, precision);
            let mut small = load(ModelKind::Sm40, precision);
            // Even an empty runtime snapshot must carry the model identity.
            assert!(legacy.restore_cache_state(&small.cache_state()).is_err());
            assert!(small.restore_cache_state(&legacy.cache_state()).is_err());
            assert!(legacy.restore_state(&small.state_for_card(100)).is_err());
            assert!(small.restore_state(&legacy.state_for_card(100)).is_err());
            for (model, mut engine) in [
                (ModelKind::Legacy, legacy),
                (ModelKind::Sm40, small),
                (ModelKind::Sm36, load(ModelKind::Sm36, precision)),
                (ModelKind::Sm55, load(ModelKind::Sm55, precision)),
                (ModelKind::Sm56, load(ModelKind::Sm56, precision)),
                (ModelKind::Sm72, load(ModelKind::Sm72, precision)),
                (ModelKind::Sm72e20, load(ModelKind::Sm72e20, precision)),
                (ModelKind::Sm72e25, load(ModelKind::Sm72e25, precision)),
                (ModelKind::Sm92, load(ModelKind::Sm92, precision)),
                (ModelKind::Sm118, load(ModelKind::Sm118, precision)),
                (ModelKind::Sm106, load(ModelKind::Sm106, precision)),
                (ModelKind::Sm130Th, load(ModelKind::Sm130Th, precision)),
            ] {
                let answers = crate::rwkv::precision_tests::reviews(14);
                engine.warm_up_reviews(answers.clone(), false).unwrap();
                let mut query = answers[0].clone();
                query.is_query = true;
                query.ease = None;
                query.duration_millis = None;
                let before = engine
                    .predict_retrievability_many_from_warm_up(vec![query.clone()])
                    .unwrap();
                let mut restored = load(model, precision);
                restored
                    .restore_warm_up_snapshot(engine.warm_up_snapshot().unwrap())
                    .unwrap();
                restored.restore_cache_state(&engine.cache_state()).unwrap();
                let after = restored
                    .predict_retrievability_many_from_warm_up(vec![query])
                    .unwrap();
                assert_eq!(before, after, "{model:?} {precision:?}");
            }
        }
        assert!(ModelKind::parse("unknown").is_err());
    }

    #[test]
    fn rwkv_runtime_feeds_leak_free_inputs_to_leak_free_models() {
        assert_eq!(ModelKind::parse("sm72").unwrap(), ModelKind::Sm72);
        assert_eq!(ModelKind::parse("sm72e20").unwrap(), ModelKind::Sm72e20);
        assert_eq!(ModelKind::parse("sm72e25").unwrap(), ModelKind::Sm72e25);
        assert_eq!(ModelKind::parse("sm92").unwrap(), ModelKind::Sm92);
        assert_eq!(ModelKind::parse("sm106").unwrap(), ModelKind::Sm106);
        assert_eq!(ModelKind::parse("sm130th").unwrap(), ModelKind::Sm130Th);
        // The same checkpoint without the runtime's input rule.
        let unadjusted = |model: ModelKind| {
            let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(match model {
                ModelKind::Legacy => "../qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin",
                ModelKind::Sm56 => "../qt/aqt/rwkv_inference/sm56/weights.f32.bin",
                ModelKind::Sm72e20 => "../qt/aqt/rwkv_inference/sm72e20/weights.f32.bin",
                ModelKind::Sm72e25 => "../qt/aqt/rwkv_inference/sm72e25/weights.f32.bin",
                ModelKind::Sm92 => "../qt/aqt/rwkv_inference/sm92/weights.f32.bin",
                ModelKind::Sm106 => "../qt/aqt/rwkv_inference/sm106/weights.f32.bin",
                ModelKind::Sm130Th => "../qt/aqt/rwkv_inference/sm130th/weights.f32.bin",
                _ => "../qt/aqt/rwkv_inference/sm72/weights.f32.bin",
            });
            // Legacy runs on the big engine, the small models on the small one.
            if super::super::SMALL_MODEL == model.small() {
                RwkvRuntime::Primary(Box::new(
                    super::super::RwkvInference::load(path, 0.9, 36_500).unwrap(),
                ))
            } else {
                RwkvRuntime::Alternate(Box::new(
                    super::super::alternate::RwkvInference::load(path, 0.9, 36_500).unwrap(),
                ))
            }
        };
        let predict = |mut engine: RwkvRuntime, missing_ids: bool| {
            let mut answers = crate::rwkv::precision_tests::reviews(14);
            if missing_ids {
                // Identities absent from the history set the missing-ID flags.
                for input in &mut answers {
                    input.note_id = None;
                    input.deck_id = None;
                    input.preset_id = None;
                }
            }
            let mut query = answers[0].clone();
            query.is_query = true;
            query.ease = None;
            query.duration_millis = None;
            engine.warm_up_reviews(answers, false).unwrap();
            engine
                .predict_retrievability_many_from_warm_up(vec![query])
                .unwrap()
        };
        for model in [
            ModelKind::Legacy,
            ModelKind::Sm56,
            ModelKind::Sm72,
            ModelKind::Sm72e20,
            ModelKind::Sm72e25,
            ModelKind::Sm92,
            ModelKind::Sm106,
            ModelKind::Sm130Th,
        ] {
            assert_eq!(model.leak_free_inputs(), model != ModelKind::Sm56);
            for missing_ids in [false, true] {
                let runtime = predict(load(model, StatePrecision::F32), missing_ids);
                let raw = predict(unadjusted(model), missing_ids);
                // Only the leak-free models with missing identities see different inputs.
                assert_eq!(
                    runtime == raw,
                    !(model.leak_free_inputs() && missing_ids),
                    "{model:?} missing_ids={missing_ids}: {runtime:?} vs {raw:?}"
                );
            }
        }
        // Only the earlier small models keep the leak-input rule.
        for model in [ModelKind::Sm40, ModelKind::Sm36, ModelKind::Sm55] {
            assert!(!model.leak_free_inputs());
        }
    }

    /// The answer-time head is optional: a model folder without
    /// `time_head.f32.bin` loads as before and predicts no answer time, and
    /// loading the head changes no grade output. Every two-head model of the
    /// family has a head since the time heads for the family (SM117), the
    /// show-time big model (SM91s2) as
    /// `RWKV_trained_on_5000_10000.time_head.f32.bin` beside its weights.
    /// The SM117 heads (format 2) also answer same-day queries.
    /// A synthetic history for the answer-time recalibration (SM175): 60
    /// cards reviewed in turn, 45 reviews a day, varied grades and times.
    fn recal_history(count: usize) -> Vec<ReviewInput> {
        let mut last_day = std::collections::HashMap::new();
        (0..count)
            .map(|index| {
                let card_id = 500 + (index % 60) as i64;
                let day = 2_000 + (index / 45) as i64;
                let previous = last_day.insert(card_id, day);
                let grade = [3_u8, 3, 2, 3, 1, 3, 4, 3, 3, 2][index * 7 % 10];
                ReviewInput {
                    card_id,
                    note_id: Some(card_id / 2),
                    deck_id: Some(1 + (index % 3) as i64),
                    preset_id: Some(1),
                    is_query: false,
                    ease: Some(grade),
                    duration_millis: Some(1_200 + (index * 3_571 % 14_000) as i64),
                    card_type: Some(if previous.is_none() { 0 } else { 2 }),
                    day_offset: Some(day),
                    current_elapsed_days: Some(previous.map_or(-1, |p| day - p)),
                    current_elapsed_seconds: Some(previous.map_or(-1, |p| (day - p) * 86_400)),
                    target_retentions: [Some(0.9); 4],
                    enforce_grade_order: true,
                    show_millis: None,
                }
            })
            .collect()
    }

    fn answer_time_query(review: &ReviewInput) -> ReviewInput {
        let mut query = review.clone();
        query.is_query = true;
        query.ease = None;
        query.duration_millis = None;
        query
    }

    fn answer_time_history(reviews: &[ReviewInput]) -> super::super::AnswerTimeHistory {
        let mut times = super::super::AnswerTimeHistory::new();
        for review in reviews {
            times.push(
                review.card_id,
                i64::from(review.ease.unwrap()),
                review.duration_millis.unwrap(),
            );
        }
        times
    }

    /// The recalibration replays the history on a private state with the
    /// head's raw prediction taken exactly as Card Info queries it, fits
    /// only on reviews before today's block, needs 1,000 of them, and leaves
    /// the runtime's own grade and time outputs bitwise unchanged.
    #[test]
    fn rwkv_runtime_answer_time_recalibration_replays_privately() {
        use crate::rwkv::answer_time_recal::answer_time_recal_window;
        use crate::rwkv::answer_time_recal::ANSWER_TIME_RECAL_SHIPPED;
        use crate::rwkv::TimedEvents;
        let history = recal_history(1_500);
        let today = history.last().unwrap().day_offset.unwrap() + 1;
        let mut runtime = load(ModelKind::Sm130Th, StatePrecision::F32);
        runtime.warm_up_reviews(history.clone(), false).unwrap();
        let mut query = answer_time_query(&history[7]);
        query.current_elapsed_days = Some(2);
        query.current_elapsed_seconds = Some(2 * 86_400);
        let features = answer_time_history(&history).features(query.card_id, 2);
        let outputs = |runtime: &mut RwkvRuntime| {
            let request = |runtime: &RwkvRuntime| ReviewPredictionRequest {
                input: query.clone(),
                state: runtime.warm_up_state(&query).unwrap(),
            };
            let requests = vec![request(runtime)];
            let grades = runtime.predict_many(requests).unwrap();
            let requests = vec![request(runtime)];
            let time = runtime
                .predict_answer_times(requests, vec![features])
                .unwrap();
            let grades: Vec<_> = grades
                .iter()
                .map(|output| {
                    (
                        output.retrievability.to_bits(),
                        output.button_probabilities.map(f32::to_bits),
                        output.curve_retrievability.map(f32::to_bits),
                    )
                })
                .collect();
            (grades, time)
        };
        let before = outputs(&mut runtime);
        let recalibrator = runtime.answer_time_recalibrator().unwrap();
        let fit = recalibrator.fit(&history, today).unwrap().unwrap();
        assert_eq!(outputs(&mut runtime), before);

        // The fit rows: every time-labelled review before today's block.
        let labelled: Vec<i64> = history
            .iter()
            .filter(|review| review.card_type == Some(2))
            .map(|review| review.day_offset.unwrap())
            .collect();
        let window = answer_time_recal_window(&labelled, today, ANSWER_TIME_RECAL_SHIPPED).unwrap();
        assert_eq!(fit.fit_rows, window.fit.len());
        assert_eq!(fit.block_start_day, window.block_start_day);
        assert!(fit.fitted.iter().flatten().any(|&fitted| fitted));
        let raw = TimedEvents::from_prediction(before.1[0].as_ref().unwrap());
        assert_eq!(fit.apply(&raw).grade, raw.grade);

        // Reviews of today's block do not enter the fit.
        let mut changed = history.clone();
        for review in changed
            .iter_mut()
            .filter(|review| review.day_offset.unwrap() >= fit.block_start_day)
        {
            review.ease = Some(1);
            review.duration_millis = Some(59_000);
        }
        assert_eq!(
            recalibrator.fit(&changed, today).unwrap(),
            Some(fit.clone())
        );
        // A short history keeps the raw model.
        assert_eq!(recalibrator.fit(&history[..900], today).unwrap(), None);

        // The replay's raw prediction of a fit row equals the Card Info
        // query on a runtime warmed up to just before that review.
        let (rows, window, _) = match &recalibrator {
            AnswerTimeRecalibrator::Primary(engine) => {
                engine.answer_time_recal_rows(&history, today)
            }
            AnswerTimeRecalibrator::Alternate(engine) => {
                engine.answer_time_recal_rows(&history, today)
            }
        }
        .unwrap()
        .unwrap();
        let target = history
            .iter()
            .enumerate()
            .filter(|(_, review)| review.card_type == Some(2))
            .nth(window.fit.end - 1)
            .unwrap()
            .0;
        let mut resident = load(ModelKind::Sm130Th, StatePrecision::F32);
        resident
            .warm_up_reviews(history[..target].to_vec(), false)
            .unwrap();
        let query = answer_time_query(&history[target]);
        let elapsed = query.current_elapsed_days.unwrap();
        let state = resident.warm_up_state(&query).unwrap();
        let prediction = resident
            .predict_answer_times(
                vec![ReviewPredictionRequest {
                    input: query.clone(),
                    state,
                }],
                vec![answer_time_history(&history[..target]).features(query.card_id, elapsed)],
            )
            .unwrap()[0]
            .clone()
            .unwrap();
        assert_eq!(
            rows.last().unwrap().raw,
            TimedEvents::from_prediction(&prediction)
        );
    }

    #[test]
    fn rwkv_runtime_answer_time_head_is_optional_and_leaves_grades_unchanged() {
        for (model, file, same_day) in [
            (ModelKind::Sm72e25, "sm72e25/weights.f32.bin", false),
            (ModelKind::Sm92, "sm92/weights.f32.bin", true),
            (ModelKind::Sm118, "sm118/weights.f32.bin", true),
            (ModelKind::Sm106, "sm106/weights.f32.bin", true),
            (ModelKind::Sm130Th, "sm130th/weights.f32.bin", true),
            (ModelKind::Legacy, "RWKV_trained_on_5000_10000.bin", true),
            // The next family's two-head models (session inputs, heads from
            // SM200).
            (ModelKind::Sm187, "sm187/weights.f32.bin", true),
            (ModelKind::Sm195Th, "sm195th/weights.f32.bin", true),
            (ModelKind::Sm197Tth, "sm197tth/weights.f32.bin", true),
            (ModelKind::Sm209Tth, "sm209tth/weights.f32.bin", true),
            (ModelKind::Sm217Tth, "sm217tth/weights.f32.bin", true),
        ] {
            check_answer_time_head_is_optional(model, file, same_day);
        }
        // The next family's Instant-Only models have heads too (SM200). The
        // Big one (SM188) runs on the big engine of either build; the Small
        // and Tiny ones load only with the small-model feature, as the older
        // small instant-only models below.
        assert!(load(ModelKind::Sm188, StatePrecision::F32).has_answer_time_head());
        if super::super::SMALL_MODEL {
            for model in [
                ModelKind::Sm197Sio,
                ModelKind::Sm189Tio,
                ModelKind::Sm205Sio,
                ModelKind::Sm204Tio,
                ModelKind::Sm217Tio,
            ] {
                assert!(
                    load(model, StatePrecision::F32).has_answer_time_head(),
                    "{model:?}"
                );
            }
        }
        // Instant-only models with a head of their own (SM99) answer alone;
        // the older ones (SM57, SM98, SM101) have none (small instant-only
        // models load only with the small-model feature). The longer Small
        // and Tiny Instant-Only models (SM113, SM115) have one (SM119), the
        // six-layer Tiny Instant-Only model (SM130) too (SM138, 346 inputs).
        assert!(load(ModelKind::Sm99, StatePrecision::F32).has_answer_time_head());
        if super::super::SMALL_MODEL {
            for model in [
                ModelKind::Sm113,
                ModelKind::Sm115,
                ModelKind::Sm130Io,
                ModelKind::Sm242Io,
                ModelKind::Sm243Io,
            ] {
                assert!(load(model, StatePrecision::F32).has_answer_time_head());
            }
            for model in [ModelKind::Sm57, ModelKind::Sm98, ModelKind::Sm101] {
                assert!(!load(model, StatePrecision::F32).has_answer_time_head());
            }
        }
    }

    fn check_answer_time_head_is_optional(model: ModelKind, file: &str, same_day_head: bool) {
        let dir = tempfile::tempdir().unwrap();
        let bare = dir
            .path()
            .join(Path::new(file).file_name().unwrap().to_str().unwrap());
        std::fs::copy(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join(format!("../qt/aqt/rwkv_inference/{file}")),
            &bare,
        )
        .unwrap();
        let answers = crate::rwkv::precision_tests::reviews(21);
        let mut query = answers[0].clone();
        query.is_query = true;
        query.ease = None;
        query.duration_millis = None;
        query.current_elapsed_days = Some(3);
        query.current_elapsed_seconds = Some(3 * 86_400);
        let mut same_day = query.clone();
        same_day.current_elapsed_days = Some(0);
        same_day.current_elapsed_seconds = Some(600);
        let mut history = super::super::AnswerTimeHistory::new();
        for answer in &answers {
            history.push(
                answer.card_id,
                answer.ease.unwrap() as i64,
                answer.duration_millis.unwrap(),
            );
        }
        let features = history.features(query.card_id, 3);
        let run = |mut engine: RwkvRuntime| {
            engine.warm_up_reviews(answers.clone(), false).unwrap();
            let request = |input: &ReviewInput| ReviewPredictionRequest {
                input: input.clone(),
                state: engine.warm_up_state(input).unwrap(),
            };
            let requests = vec![request(&query), request(&same_day)];
            let again = vec![request(&query), request(&same_day)];
            let grades = engine.predict_many(requests).unwrap();
            let times = engine
                .predict_answer_times(again, vec![features; 2])
                .unwrap();
            let grades: Vec<_> = grades
                .into_iter()
                .map(|output| {
                    (
                        output.retrievability.to_bits(),
                        output.curve_retrievability.map(f32::to_bits),
                        output.button_probabilities.map(f32::to_bits),
                        output.intervals.map(|v| v.map(f32::to_bits)),
                        output.s90s.map(|v| v.map(f32::to_bits)),
                        output.current_interval,
                        output.current_s90.map(f32::to_bits),
                    )
                })
                .collect();
            (engine.has_answer_time_head(), grades, times)
        };
        let (with_head, grades, times) = run(load(model, StatePrecision::F32));
        let (without_head, bare_grades, bare_times) =
            run(
                RwkvRuntime::load_with_precision(bare, 0.9, 36_500, StatePrecision::F32, model)
                    .unwrap(),
            );
        assert!(with_head && !without_head, "{model:?}");
        assert_eq!(grades, bare_grades);
        assert_eq!(bare_times, vec![None, None]);
        let prediction = times[0]
            .as_ref()
            .expect("a later-day query has an answer time");
        assert_eq!(
            times[1].is_some(),
            same_day_head,
            "{model:?}: only format 2 heads answer same-day queries"
        );
        if let Some(same_day) = &times[1] {
            assert_eq!(
                same_day.button_probabilities.map(f32::to_bits),
                grades[1].2,
                "{model:?}: same-day buttons"
            );
        }
        for grade in 0..4 {
            let total: f32 = prediction.probabilities[grade].iter().sum();
            assert!((total - 1.0).abs() < 1e-5);
            let median = prediction.median_seconds(grade);
            assert!(median > 0.25 && median <= 60.0, "{median}");
        }
        assert_eq!(
            prediction.button_probabilities.map(f32::to_bits),
            grades[0].2,
            "the head's trunk pass gives the grade path's button probabilities"
        );
    }

    fn model_path(folder: &str) -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join(format!("../qt/aqt/rwkv_inference/{folder}/weights.f32.bin"))
    }

    /// The instant models the paired runtime accepts beside the release:
    /// the show-time instant-only model, stage 2 (SM98, the Small choice's
    /// RWKV-Instant model), the smaller instant-only model (SM101, the Tiny
    /// choice's, one card layer), the show-time retrain (SM92) and the
    /// instant-only model (SM57).
    const INSTANT_MODELS: [(ModelKind, &str); 4] = [
        (ModelKind::Sm98, "sm98"),
        (ModelKind::Sm101, "sm101"),
        (ModelKind::Sm92, "sm92"),
        (ModelKind::Sm57, "sm57"),
    ];

    /// The instant-only models: never a full model alone.
    const INSTANT_ONLY_MODELS: [(ModelKind, &str); 8] = [
        (ModelKind::Sm57, "sm57"),
        (ModelKind::Sm98, "sm98"),
        (ModelKind::Sm101, "sm101"),
        (ModelKind::Sm113, "sm113"),
        (ModelKind::Sm115, "sm115"),
        (ModelKind::Sm130Io, "sm130io"),
        (ModelKind::Sm242Io, "sm242io"),
        (ModelKind::Sm243Io, "sm243io"),
    ];

    /// A model key loads only weights with its layer counts: the tiny
    /// model's key refuses two-layer weights and every other small key
    /// refuses the tiny weights, and the six-layer Tiny (SM130) keys and the
    /// four-round Tiny keys refuse each other's weights (same card layers,
    /// fewer deck, preset and user layers), alone or in a pair.
    #[test]
    fn rwkv_runtime_refuses_weights_of_another_layer_plan() {
        if !super::super::SMALL_MODEL {
            return;
        }
        for (model, folder) in [
            (ModelKind::Sm101, "sm98"),
            (ModelKind::Sm98, "sm101"),
            (ModelKind::Sm72e25, "sm101"),
            (ModelKind::Sm106, "sm92"),
            (ModelKind::Sm92, "sm106"),
            (ModelKind::Sm72e25, "sm106"),
            (ModelKind::Sm130Th, "sm106"),
            (ModelKind::Sm106, "sm130th"),
            (ModelKind::Sm130Io, "sm115"),
            (ModelKind::Sm115, "sm130io"),
            (ModelKind::Sm242Io, "sm243io"),
            (ModelKind::Sm243Io, "sm242io"),
            (ModelKind::Sm130Th, "sm92"),
            (ModelKind::Sm118, "sm106"),
            (ModelKind::Sm118, "sm130th"),
            (ModelKind::Sm72e25, "sm130th"),
        ] {
            assert!(
                RwkvRuntime::load_with_precision(
                    model_path(folder),
                    0.9,
                    36_500,
                    StatePrecision::F32,
                    model,
                )
                .is_err(),
                "{model:?} with {folder}"
            );
        }
        assert!(RwkvRuntime::load_paired(
            model_path("sm72e25"),
            model_path("sm98"),
            0.9,
            36_500,
            StatePrecision::F32,
            ModelKind::Sm72e25,
            ModelKind::Sm101,
        )
        .is_err());
        assert!(RwkvRuntime::load_paired(
            model_path("sm101"),
            model_path("sm101"),
            0.9,
            36_500,
            StatePrecision::F32,
            ModelKind::Sm72e25,
            ModelKind::Sm101,
        )
        .is_err());
    }

    /// The Tiny two-head model (SM106) and the six-layer Tiny two-head model
    /// (SM130) alone are full runtimes on their plans: curve recall,
    /// intervals and S90 beside instant recall and buttons, one card layer,
    /// and an answer-time head (the time heads for the family (SM117); SM138
    /// for SM130, 346 inputs), at every state precision.
    #[test]
    fn rwkv_tiny_two_head_models_alone_are_full_models() {
        assert_eq!(ModelKind::Sm130Th.module_layers(), Some([1, 2, 1, 1, 1]));
        assert_eq!(ModelKind::Sm130Io.module_layers(), Some([1, 2, 1, 1, 1]));
        assert!(ModelKind::Sm130Io.instant_only() && ModelKind::Sm130Io.small());
        assert_eq!(ModelKind::Sm243Io.module_layers(), Some([1, 2, 1, 1, 1]));
        assert!(ModelKind::Sm243Io.instant_only() && ModelKind::Sm243Io.small());
        for model in [ModelKind::Sm106, ModelKind::Sm130Th] {
            check_tiny_two_head_model_alone(model);
        }
    }

    fn check_tiny_two_head_model_alone(model: ModelKind) {
        assert!(!model.instant_only() && model.leak_free_inputs());
        assert!(model.small() && model.card_layers() == Some(1));
        for precision in [
            StatePrecision::F32,
            StatePrecision::Int8,
            StatePrecision::Int4CardsInt8Notes,
            StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4,
        ] {
            let mut engine = load(model, precision);
            assert!(!engine.is_paired() && engine.has_curve(), "{precision:?}");
            assert!(engine.has_answer_time_head(), "{precision:?}");
            let answers = crate::rwkv::precision_tests::reviews(14);
            engine.warm_up_reviews(answers.clone(), false).unwrap();
            let review = review_with_state(&mut engine, &query_of(&answers[0], 2));
            assert!(
                review.intervals.iter().all(Option::is_some),
                "{precision:?}"
            );
            assert!(review.s90s.iter().all(Option::is_some), "{precision:?}");
            assert!(review.curve_retrievability.is_some(), "{precision:?}");
            assert!(
                (0.0..=1.0).contains(&review.retrievability)
                    && review.button_probabilities.iter().all(|p| p.is_finite()),
                "{precision:?}"
            );
        }
    }

    /// An instant model as a plain engine (for SM57 with its raw, untrained
    /// curve outputs): the reference for the paired runtime's instant outputs.
    fn instant_alone_of(
        precision: StatePrecision,
        (model, folder): (ModelKind, &str),
    ) -> RwkvRuntime {
        RwkvRuntime::Primary(Box::new(
            RwkvRuntime::load_primary(model_path(folder), 0.9, 36_500, precision, model).unwrap(),
        ))
    }

    fn paired_with(precision: StatePrecision, (model, folder): (ModelKind, &str)) -> RwkvRuntime {
        RwkvRuntime::load_paired(
            model_path("sm72e25"),
            model_path(folder),
            0.9,
            36_500,
            precision,
            ModelKind::Sm72e25,
            model,
        )
        .unwrap()
    }

    fn paired(precision: StatePrecision) -> RwkvRuntime {
        paired_with(precision, (ModelKind::Sm57, "sm57"))
    }

    fn query_of(answer: &ReviewInput, days: i64) -> ReviewInput {
        let mut query = answer.clone();
        query.is_query = true;
        query.ease = None;
        query.duration_millis = None;
        query.current_elapsed_days = Some(days);
        query.current_elapsed_seconds = Some(days * 86_400);
        query
    }

    /// An answer after the whole test history (`reviews` ends on day 1003):
    /// replaying an earlier day would move time backwards.
    fn later(answer: &ReviewInput) -> ReviewInput {
        let mut answer = answer.clone();
        answer.day_offset = Some(1010);
        answer.current_elapsed_days = Some(7);
        answer.current_elapsed_seconds = Some(7 * 86_400);
        answer
    }

    fn bits(values: &[f32]) -> Vec<u32> {
        values.iter().map(|value| value.to_bits()).collect()
    }

    fn prediction_bits(predictions: &[(usize, f32)]) -> Vec<(usize, u32)> {
        predictions
            .iter()
            .map(|(index, value)| (*index, value.to_bits()))
            .collect()
    }

    type OutputBits = (
        u32,
        [u32; 4],
        Option<u32>,
        [Option<u32>; 4],
        [Option<u32>; 4],
        Option<u32>,
        Option<u32>,
    );

    fn output_bits(outputs: &[ReviewPredictionOutput]) -> Vec<OutputBits> {
        outputs
            .iter()
            .map(|output| {
                (
                    output.retrievability.to_bits(),
                    output.button_probabilities.map(f32::to_bits),
                    output.curve_retrievability.map(f32::to_bits),
                    output.intervals.map(|v| v.map(f32::to_bits)),
                    output.s90s.map(|v| v.map(f32::to_bits)),
                    output.current_interval,
                    output.current_s90.map(f32::to_bits),
                )
            })
            .collect()
    }

    fn requests(engine: &RwkvRuntime, queries: &[ReviewInput]) -> Vec<ReviewPredictionRequest> {
        queries
            .iter()
            .map(|input| ReviewPredictionRequest {
                input: input.clone(),
                state: engine.warm_up_state(input).unwrap(),
            })
            .collect()
    }

    /// A pair's expected instant recall from its two models alone: the
    /// instant model's, or the Tiny instant ensemble (SM170).
    fn expected_values(weight: Option<f64>, instant: &[f32], release: &[f32]) -> Vec<f32> {
        match weight {
            Some(weight) => ensemble_values(weight, instant.to_vec(), release.to_vec()).unwrap(),
            None => instant.to_vec(),
        }
    }

    fn expected_predictions(
        weight: Option<f64>,
        instant: &[(usize, f32)],
        release: &[(usize, f32)],
    ) -> Vec<(usize, f32)> {
        match weight {
            Some(weight) => {
                ensemble_predictions(weight, instant.to_vec(), release.to_vec()).unwrap()
            }
            None => instant.to_vec(),
        }
    }

    /// Everything a paired runtime outputs, compared bit for bit with the
    /// two models run alone: instant recall and button probabilities from
    /// the instant-only model (for the Tiny pair: the Tiny instant ensemble
    /// (SM170) of both instant heads), the rest from the release.
    fn check_paired_outputs(
        pair: &mut RwkvRuntime,
        release: &mut RwkvRuntime,
        instant: &mut RwkvRuntime,
        queries: &[ReviewInput],
        label: &str,
    ) {
        let weight = pair.instant_ensemble_weight();
        let pair_r = pair
            .predict_retrievability_many_from_warm_up(queries.to_vec())
            .unwrap();
        let instant_r = instant
            .predict_retrievability_many_from_warm_up(queries.to_vec())
            .unwrap();
        let release_r = release
            .predict_retrievability_many_from_warm_up(queries.to_vec())
            .unwrap();
        assert_eq!(
            bits(&pair_r),
            bits(&expected_values(weight, &instant_r, &release_r)),
            "{label}: resident R"
        );
        assert_ne!(bits(&pair_r), bits(&release_r), "{label}: models differ");
        if weight.is_some() {
            assert_ne!(bits(&pair_r), bits(&instant_r), "{label}: ensemble");
        }

        let pair_raw = pair.predict_many(requests(pair, queries)).unwrap();
        let release_raw = release.predict_many(requests(release, queries)).unwrap();
        let instant_raw = instant.predict_many(requests(instant, queries)).unwrap();
        let expected_instant: Vec<_> = instant_raw
            .iter()
            .zip(&release_raw)
            .map(|(instant, release)| {
                let (retrievability, buttons) = paired_instant_outputs(
                    weight,
                    (instant.retrievability, instant.button_probabilities),
                    release.retrievability,
                );
                (retrievability.to_bits(), buttons.map(f32::to_bits))
            })
            .collect();
        let pair_out = output_bits(&pair_raw);
        let release_out = output_bits(&release_raw);
        for ((pair, release), instant) in pair_out.iter().zip(&release_out).zip(&expected_instant) {
            assert_eq!((pair.0, pair.1), *instant, "{label}: instant outputs");
            assert_eq!(
                (pair.2, pair.3, pair.4, pair.5, pair.6),
                (release.2, release.3, release.4, release.5, release.6),
                "{label}: curve outputs"
            );
        }
        let request_instant = instant
            .predict_retrievability_many(requests(instant, queries))
            .unwrap();
        let request_release = release
            .predict_retrievability_many(requests(release, queries))
            .unwrap();
        assert_eq!(
            bits(
                &pair
                    .predict_retrievability_many(requests(pair, queries))
                    .unwrap()
            ),
            bits(&expected_values(weight, &request_instant, &request_release)),
            "{label}: request R"
        );

        let history = vec![[0.25; super::super::ANSWER_TIME_FEATURES]; queries.len()];
        // The pair answers time questions exactly as its instant model alone
        // does when that model has a head (on the instant model's state),
        // else exactly as its release does.
        assert_eq!(
            pair.has_answer_time_head(),
            instant.has_answer_time_head() || release.has_answer_time_head()
        );
        assert_eq!(
            pair.answer_time_from_instant_model(),
            instant.has_answer_time_head(),
            "{label}"
        );
        let expected = if instant.has_answer_time_head() {
            instant
                .predict_answer_times(requests(instant, queries), history.clone())
                .unwrap()
        } else {
            release
                .predict_answer_times(requests(release, queries), history.clone())
                .unwrap()
        };
        assert_eq!(
            pair.predict_answer_times(requests(pair, queries), history)
                .unwrap(),
            expected,
            "{label}: answer time on the state of the model whose head runs"
        );
    }

    fn review_with_state(engine: &mut RwkvRuntime, input: &ReviewInput) -> ReviewOutput {
        let state = engine.warm_up_state(input).unwrap();
        engine
            .review(input.clone(), paired::as_review_state(&state))
            .unwrap()
    }

    /// The precision bytes of every module state in `bytes` (a card or note
    /// state, alone or a paired one holding both models' states).
    fn stored_precisions(bytes: &[u8]) -> Vec<u8> {
        let magic = super::super::precision::MAGIC;
        (0..bytes.len().saturating_sub(magic.len()))
            .filter(|&at| bytes[at..].starts_with(magic))
            .map(|at| bytes[at + magic.len()])
            .collect()
    }

    /// The profile default (`compact_lowrank`) stores int6 factors (0x26)
    /// for Big (the show-time big model (SM91s2), `Legacy`, and the
    /// show-time instant-only big model (SM99)) and Small (the show-time
    /// two-head cool-down for Small (SM118) and the longer Small
    /// Instant-Only model (SM113)) and int8 factors (0x28) for Tiny (the
    /// six-layer Tiny two-head and Instant-Only models (SM130)), each
    /// two-head model alone and in its size's pair; the explicit policies
    /// keep their width on every size.
    #[test]
    fn rwkv_runtime_default_lowrank_factor_width_follows_the_model_size() {
        let by_size = StatePrecision::parse("compact_lowrank").unwrap();
        assert_eq!(
            by_size,
            StatePrecision::CompactLowRankBySize(super::super::RankSchedule::DEFAULT)
        );
        let mut sizes = vec![(ModelKind::Legacy, ModelKind::Sm99, 0x26)];
        if super::super::SMALL_MODEL {
            sizes.push((ModelKind::Sm118, ModelKind::Sm113, 0x26));
            sizes.push((ModelKind::Sm118, ModelKind::Sm242Io, 0x26));
            sizes.push((ModelKind::Sm130Th, ModelKind::Sm130Io, 0x28));
            sizes.push((ModelKind::Sm130Th, ModelKind::Sm243Io, 0x28));
        }
        let folder = |model: ModelKind| match model {
            ModelKind::Legacy => PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin"),
            ModelKind::Sm99 => model_path("sm99"),
            ModelKind::Sm118 => model_path("sm118"),
            ModelKind::Sm113 => model_path("sm113"),
            ModelKind::Sm130Th => model_path("sm130th"),
            ModelKind::Sm130Io => model_path("sm130io"),
            ModelKind::Sm242Io => model_path("sm242io"),
            ModelKind::Sm243Io => model_path("sm243io"),
            _ => unreachable!(),
        };
        let check = |mut engine: RwkvRuntime, expected: u8, label: &str| {
            let answers = crate::rwkv::precision_tests::reviews(14);
            engine.warm_up_reviews(answers.clone(), false).unwrap();
            let output = review_with_state(&mut engine, &answers[0]);
            for state in [&output.card_state, &output.note_state] {
                let codes = stored_precisions(state);
                assert!(!codes.is_empty(), "{label}");
                assert!(
                    codes.iter().all(|&code| code == expected),
                    "{label}: {codes:x?}"
                );
            }
        };
        for (release, instant, expected) in sizes {
            // Alone: the two-head model (an instant-only model alone keeps
            // no state of its own; the pair below stores both).
            for model in [release] {
                for (precision, code) in [
                    (by_size, expected),
                    (StatePrecision::parse("compact_lowrank_int8").unwrap(), 0x28),
                    (StatePrecision::parse("compact_lowrank_int6").unwrap(), 0x26),
                ] {
                    let engine = RwkvRuntime::load_with_precision(
                        folder(model),
                        0.9,
                        36_500,
                        precision,
                        model,
                    )
                    .unwrap();
                    check(engine, code, &format!("{model:?} {precision:?}"));
                }
            }
            let pair = RwkvRuntime::load_paired(
                folder(release),
                folder(instant),
                0.9,
                36_500,
                by_size,
                release,
                instant,
            )
            .unwrap();
            assert!(pair.is_paired());
            check(pair, expected, &format!("{release:?} + {instant:?}"));
        }
    }

    #[test]
    fn rwkv_paired_runtime_matches_each_model_alone() {
        if !super::super::SMALL_MODEL {
            // Without the small-model feature, small models run on the
            // alternate engine, which has no paired or instant-only mode.
            assert!(RwkvRuntime::load_paired(
                model_path("sm72e25"),
                model_path("sm57"),
                0.9,
                36_500,
                StatePrecision::F32,
                ModelKind::Sm72e25,
                ModelKind::Sm57,
            )
            .is_err());
            return;
        }
        for (model, name) in INSTANT_ONLY_MODELS {
            assert!(model.instant_only() && model.leak_free_inputs());
            assert_eq!(ModelKind::parse(name).unwrap(), model);
        }
        for (release_model, instant_model) in [
            (ModelKind::Sm72e25, ModelKind::Sm72e25),
            (ModelKind::Sm92, ModelKind::Sm92),
            (ModelKind::Sm72e25, ModelKind::Legacy),
            (ModelKind::Sm72e25, ModelKind::Sm56),
            (ModelKind::Sm57, ModelKind::Sm92),
            (ModelKind::Sm57, ModelKind::Sm57),
            (ModelKind::Legacy, ModelKind::Sm57),
            (ModelKind::Sm56, ModelKind::Sm57),
            // The show-time instant-only model, stage 2 (SM98): only beside a
            // full leak-free release, never as the release side.
            (ModelKind::Sm98, ModelKind::Sm98),
            (ModelKind::Sm98, ModelKind::Sm72e25),
            (ModelKind::Sm98, ModelKind::Sm57),
            (ModelKind::Legacy, ModelKind::Sm98),
            (ModelKind::Sm56, ModelKind::Sm98),
            // The smaller instant-only model (SM101): the same rule.
            (ModelKind::Sm101, ModelKind::Sm101),
            (ModelKind::Sm101, ModelKind::Sm72e25),
            (ModelKind::Sm101, ModelKind::Sm98),
            (ModelKind::Sm98, ModelKind::Sm101),
            (ModelKind::Legacy, ModelKind::Sm101),
            (ModelKind::Sm56, ModelKind::Sm101),
        ] {
            assert!(RwkvRuntime::load_paired(
                model_path("sm72e25"),
                model_path("sm57"),
                0.9,
                36_500,
                StatePrecision::F32,
                release_model,
                instant_model,
            )
            .is_err());
        }
        for (instant_model, precision) in INSTANT_MODELS.into_iter().flat_map(|model| {
            [
                StatePrecision::F32,
                StatePrecision::Int8,
                StatePrecision::Int4CardsInt8Notes,
                StatePrecision::CompactCardsInt8,
                StatePrecision::CompactCardsInt4,
            ]
            .map(|p| (model, p))
        }) {
            let label = format!("{} {precision:?}", instant_model.1);
            let pair = paired_with(precision, instant_model);
            let release = load(ModelKind::Sm72e25, precision);
            let instant = instant_alone_of(precision, instant_model);
            assert!(pair.is_paired() && pair.has_curve() && !release.is_paired());
            // Only the instant-only models without a head (SM57, SM98,
            // SM101) lack an answer-time head here.
            assert_eq!(
                instant.has_answer_time_head(),
                !instant_model.0.instant_only()
            );
            assert!(pair.has_answer_time_head() && release.has_answer_time_head());
            check_pair_matches_models(pair, release, instant, label);
        }
    }

    /// The pairs of the Small and Tiny sizes (the family wiring (SM114)):
    /// the show-time two-head cool-down for Small (SM118) (until the 2026-11
    /// release candidate: the show-time retrain (SM92)) beside the longer
    /// Small Instant-Only
    /// model (SM113), and the six-layer Tiny two-head model (SM130) beside
    /// the six-layer Tiny Instant-Only model (SM130) (until the 2026-11
    /// release candidate: the Tiny two-head model (SM106) beside the longer
    /// cool-down for Tiny (SM115); until 2026-11-16: SM98 and SM101; all
    /// still checked). Instant recall and buttons come from the Instant-Only
    /// model, the curve, intervals and S90 from the two-head model, bit for
    /// bit, at every state precision. The answer time comes from the
    /// Instant-Only model's head when it has one, else from the two-head
    /// model's (SM113 and SM115 have one since SM119; SM98 and SM101 do not).
    #[test]
    fn rwkv_family_pairs_match_each_model_alone() {
        if !super::super::SMALL_MODEL {
            // Small models run on the alternate engine, which has no pairs.
            assert!(RwkvRuntime::load_paired(
                model_path("sm106"),
                model_path("sm101"),
                0.9,
                36_500,
                StatePrecision::F32,
                ModelKind::Sm106,
                ModelKind::Sm101,
            )
            .is_err());
            return;
        }
        // (two-head model, Instant-Only model, stored pair bytes per card and
        // note at int4 cards + int8 notes and at the compact default)
        for (release, instant, stored, stored_compact) in [
            (
                (ModelKind::Sm118, "sm118"),
                (ModelKind::Sm113, "sm113"),
                7_098,
                7_758,
            ),
            (
                (ModelKind::Sm118, "sm118"),
                (ModelKind::Sm242Io, "sm242io"),
                7_098,
                7_758,
            ),
            (
                (ModelKind::Sm92, "sm92"),
                (ModelKind::Sm113, "sm113"),
                7_098,
                7_758,
            ),
            (
                (ModelKind::Sm130Th, "sm130th"),
                (ModelKind::Sm243Io, "sm243io"),
                5_282,
                5_298,
            ),
            (
                (ModelKind::Sm130Th, "sm130th"),
                (ModelKind::Sm130Io, "sm130io"),
                5_282,
                5_298,
            ),
            (
                (ModelKind::Sm106, "sm106"),
                (ModelKind::Sm115, "sm115"),
                5_282,
                5_298,
            ),
            (
                (ModelKind::Sm92, "sm92"),
                (ModelKind::Sm98, "sm98"),
                7_098,
                7_758,
            ),
            (
                (ModelKind::Sm106, "sm106"),
                (ModelKind::Sm101, "sm101"),
                5_282,
                5_298,
            ),
        ] {
            for precision in [
                StatePrecision::F32,
                StatePrecision::Int8,
                StatePrecision::Int4CardsInt8Notes,
                StatePrecision::CompactCardsInt8,
                StatePrecision::CompactCardsInt4,
            ] {
                let label = format!("{}+{} {precision:?}", release.1, instant.1);
                let pair = || {
                    RwkvRuntime::load_paired(
                        model_path(release.1),
                        model_path(instant.1),
                        0.9,
                        36_500,
                        precision,
                        release.0,
                        instant.0,
                    )
                    .unwrap()
                };
                let alone = load(release.0, precision);
                let instant_alone = instant_alone_of(precision, instant);
                assert!(pair().is_paired() && pair().has_curve(), "{label}");
                // Both two-head models have a head (SM117).
                assert!(pair().has_answer_time_head(), "{label}");
                assert!(alone.has_answer_time_head(), "{label}");
                // The longer Instant-Only models carry their own head (SM119).
                assert_eq!(
                    pair().answer_time_from_instant_model(),
                    matches!(
                        instant.0,
                        ModelKind::Sm113
                            | ModelKind::Sm115
                            | ModelKind::Sm130Io
                            | ModelKind::Sm242Io
                            | ModelKind::Sm243Io
                    ),
                    "{label}"
                );
                let expected = match precision {
                    StatePrecision::Int4CardsInt8Notes => Some(stored),
                    StatePrecision::CompactCardsInt8 => Some(stored_compact),
                    _ => None,
                };
                if let Some(expected) = expected {
                    let mut engine = pair();
                    let answers = crate::rwkv::precision_tests::reviews(14);
                    engine.warm_up_reviews(answers.clone(), false).unwrap();
                    let state = engine.warm_up_state(&answers[0]).unwrap();
                    assert_eq!(
                        state.card.unwrap().len() + state.note.unwrap().len(),
                        expected,
                        "{label}"
                    );
                }
                check_pair_matches_models(pair(), alone, instant_alone, label);
            }
        }
    }

    /// Replays answers, queries and reviews through a pair and through its two
    /// models alone: instant outputs from the instant model (for the Tiny
    /// pair: the Tiny instant ensemble (SM170) of both instant heads), the
    /// rest from the release, bit for bit.
    fn check_pair_matches_models(
        mut pair: RwkvRuntime,
        mut release: RwkvRuntime,
        mut instant: RwkvRuntime,
        label: String,
    ) {
        let weight = pair.instant_ensemble_weight();
        let answers = crate::rwkv::precision_tests::reviews(21);
        let (first, rest) = answers.split_at(14);
        let pair_predictions = pair.warm_up_reviews(first.to_vec(), true).unwrap();
        let release_predictions = release.warm_up_reviews(first.to_vec(), true).unwrap();
        let instant_predictions = instant.warm_up_reviews(first.to_vec(), true).unwrap();
        assert_eq!(
            prediction_bits(&pair_predictions),
            prediction_bits(&expected_predictions(
                weight,
                &instant_predictions,
                &release_predictions
            ))
        );
        // The history predictions of the stats graphs, from a fresh worker.
        let mut ignore = |_: u32, _: u32| Ok(());
        assert_eq!(
            prediction_bits(
                &pair
                    .forecast_history_predictions(first.to_vec(), &mut ignore)
                    .unwrap()
            ),
            prediction_bits(&expected_predictions(
                weight,
                &instant
                    .forecast_history_predictions(first.to_vec(), &mut ignore)
                    .unwrap(),
                &release
                    .forecast_history_predictions(first.to_vec(), &mut ignore)
                    .unwrap(),
            )),
            "{label}: history predictions"
        );
        let queries: Vec<_> = answers[..7]
            .iter()
            .map(|answer| query_of(answer, 3))
            .collect();
        check_paired_outputs(&mut pair, &mut release, &mut instant, &queries, &label);

        // One answer through `review` with explicit states.
        let answer = rest[0].clone();
        let pair_review = review_with_state(&mut pair, &answer);
        let release_review = review_with_state(&mut release, &answer);
        let instant_review = review_with_state(&mut instant, &answer);
        let (expected_r, expected_buttons) = paired_instant_outputs(
            weight,
            (
                instant_review.retrievability,
                instant_review.button_probabilities,
            ),
            release_review.retrievability,
        );
        assert_eq!(pair_review.retrievability.to_bits(), expected_r.to_bits());
        assert_eq!(
            pair_review.button_probabilities.map(f32::to_bits),
            expected_buttons.map(f32::to_bits)
        );
        assert_eq!(
            pair_review.current_interval,
            release_review.current_interval
        );
        assert_eq!(
            pair_review.curve_retrievability.map(f32::to_bits),
            release_review.curve_retrievability.map(f32::to_bits)
        );
        assert_eq!(
            paired::split_state(&pair_review.card_state).unwrap(),
            (
                &release_review.card_state[..],
                &instant_review.card_state[..]
            )
        );
        // A query through `review`: intervals from the release.
        let query = query_of(&answer, 2);
        let pair_query = review_with_state(&mut pair, &query);
        let release_query = review_with_state(&mut release, &query);
        let instant_query = review_with_state(&mut instant, &query);
        assert_eq!(
            pair_query.retrievability.to_bits(),
            expected_values(
                weight,
                &[instant_query.retrievability],
                &[release_query.retrievability]
            )[0]
            .to_bits()
        );
        assert!(pair_query.intervals.iter().all(Option::is_some));
        assert_eq!(
            pair_query.intervals.map(|v| v.map(f32::to_bits)),
            release_query.intervals.map(|v| v.map(f32::to_bits))
        );
        assert_eq!(
            pair_query.s90s.map(|v| v.map(f32::to_bits)),
            release_query.s90s.map(|v| v.map(f32::to_bits))
        );

        // The other replay paths advance both models.
        let post = rest[1..4].to_vec();
        let pair_post = pair.warm_up_reviews_post(post.clone()).unwrap();
        let instant_post = instant.warm_up_reviews_post(post.clone()).unwrap();
        let release_post = release.warm_up_reviews_post(post).unwrap();
        assert_eq!(
            prediction_bits(&pair_post),
            prediction_bits(&expected_predictions(weight, &instant_post, &release_post))
        );
        let replay = rest[4..].to_vec();
        let replay_queries: Vec<_> = replay.iter().map(|answer| query_of(answer, 1)).collect();
        assert!(pair
            .warm_up_reviews_query(replay.clone(), replay_queries[..1].to_vec(), false)
            .is_err());
        let pair_replay = pair
            .warm_up_reviews_query(replay.clone(), replay_queries.clone(), true)
            .unwrap();
        let instant_replay = instant
            .warm_up_reviews_query(replay.clone(), replay_queries.clone(), true)
            .unwrap();
        let release_replay = release
            .warm_up_reviews_query(replay, replay_queries, true)
            .unwrap();
        assert_eq!(
            prediction_bits(&pair_replay),
            prediction_bits(&expected_predictions(
                weight,
                &instant_replay,
                &release_replay
            ))
        );
        check_paired_outputs(
            &mut pair,
            &mut release,
            &mut instant,
            &queries,
            &format!("{label} after review"),
        );

        // Future recall after a hypothetical answer, from a snapshot.
        let simulation_snapshot = |engine: &RwkvRuntime| {
            let snapshot = engine.warm_up_snapshot().unwrap();
            RwkvWorkloadSimulationSnapshot {
                card_states: snapshot.card_states,
                note_states: snapshot.note_states,
                deck_states: snapshot.deck_states,
                preset_states: snapshot.preset_states,
                global_state: snapshot.global_state,
                runtime_state: Some(engine.cache_state()),
            }
        };
        let future = |engine: &RwkvRuntime| {
            engine
                .predict_retrievability_many_after_reviews(
                    vec![later(&answers[0])],
                    vec![query_of(&later(&answers[0]), 4)],
                    simulation_snapshot(engine),
                )
                .unwrap()
                .concat()
        };
        assert_eq!(
            bits(&future(&pair)),
            bits(&expected_values(
                weight,
                &future(&instant),
                &future(&release)
            )),
            "{label}: future R"
        );
        let future_one = |engine: &RwkvRuntime| {
            engine
                .predict_retrievability_many_after_review(
                    later(&answers[1]),
                    vec![query_of(&later(&answers[1]), 5)],
                    simulation_snapshot(engine),
                )
                .unwrap()
        };
        assert_eq!(
            bits(&future_one(&pair)),
            bits(&expected_values(
                weight,
                &future_one(&instant),
                &future_one(&release)
            )),
            "{label}: future R after one answer"
        );
    }

    /// The instant-only model alone (a profile with RWKV-Instant and no
    /// RWKV-Curve) gives its instant outputs and never a curve output.
    #[test]
    fn rwkv_instant_only_runtime_serves_no_curve() {
        if !super::super::SMALL_MODEL {
            // Without the small-model feature, small models run on the
            // alternate engine, which has no paired or instant-only mode.
            assert!(RwkvRuntime::load_paired(
                model_path("sm72e25"),
                model_path("sm57"),
                0.9,
                36_500,
                StatePrecision::F32,
                ModelKind::Sm72e25,
                ModelKind::Sm57,
            )
            .is_err());
            return;
        }
        // Each instant-only model alone loads in the instant-only mode, never
        // as a full model with its untrained curve.
        for (instant_model, precision) in INSTANT_ONLY_MODELS.into_iter().flat_map(|model| {
            [
                StatePrecision::F32,
                StatePrecision::Int8,
                StatePrecision::Int4CardsInt8Notes,
                StatePrecision::CompactCardsInt8,
                StatePrecision::CompactCardsInt4,
            ]
            .map(|p| (model, p))
        }) {
            let alone = RwkvRuntime::load_with_precision(
                model_path(instant_model.1),
                0.9,
                36_500,
                precision,
                instant_model.0,
            )
            .unwrap();
            let raw = instant_alone_of(precision, instant_model);
            assert!(!alone.has_curve() && !alone.is_paired() && raw.has_curve());
            check_instant_only_alone(alone, raw);
        }
    }

    #[test]
    fn instant_forecast_pulls_future_card_for_daily_minimum() {
        if super::super::SMALL_MODEL {
            check_instant_forecast_pulls_future_card(load(ModelKind::Sm57, StatePrecision::F32));
        }
        check_instant_forecast_pulls_future_card(load(ModelKind::Sm99, StatePrecision::F32));
        check_instant_forecast_pulls_future_card(big_pair(StatePrecision::F32));
    }

    fn check_instant_forecast_pulls_future_card(mut runtime: RwkvRuntime) {
        let answers = crate::rwkv::precision_tests::reviews(4);
        runtime.warm_up_reviews(answers.clone(), false).unwrap();
        let card = instant_forecast_card(query_of(&answers[0], 3), 30, 0.01);
        let day = instant_forecast_day(&runtime, vec![card], 1, 0);
        assert_eq!(day.done.mean, 1.0);
        assert_eq!(day.due.mean, 1.0);
    }

    /// Answering one card can lift another above its target. With the daily
    /// limit reached, that other card must not be reported as due.
    #[test]
    fn instant_forecast_due_excludes_reviews_that_recover_unanswered() {
        let mut runtime = load(ModelKind::Sm99, StatePrecision::F32);
        let answers = crate::rwkv::precision_tests::reviews(4);
        runtime.warm_up_reviews(answers.clone(), false).unwrap();
        let query_at = |index: usize, seconds: i64| {
            let mut query = query_of(&answers[index], 3);
            query.day_offset = Some(1003);
            query.current_elapsed_seconds = Some(3 * 86_400 + seconds);
            query
        };
        let mut answer = query_at(0, 10);
        answer.is_query = false;
        answer.ease = Some(3);
        answer.duration_millis = Some(2_000);
        let waiting = query_at(1, 10);
        let before = runtime
            .predict_retrievability_many_from_warm_up(vec![waiting.clone()])
            .unwrap()[0];
        let warm = runtime.warm_up_snapshot().unwrap();
        let snapshot = RwkvWorkloadSimulationSnapshot {
            card_states: warm.card_states,
            note_states: warm.note_states,
            deck_states: warm.deck_states,
            preset_states: warm.preset_states,
            global_state: warm.global_state,
            runtime_state: Some(runtime.cache_state()),
        };
        let after = runtime
            .predict_retrievability_many_after_review(answer, vec![waiting], snapshot)
            .unwrap()[0];
        assert!(after - before > 0.001, "{before} {after}");
        let forecast = |target| {
            let cards = vec![
                instant_forecast_card(query_at(0, 0), 0, 0.99),
                instant_forecast_card(query_at(1, 0), 1, target),
            ];
            let day = instant_forecast_day(&runtime, cards, 1, 0);
            assert_eq!((day.done.mean, day.lapses.mean), (1.0, 0.0));
            day.due.mean
        };
        // Due before the answer, but not after it.
        assert_eq!(forecast((before + after) / 2.0), 1.0);
        // Still due after it.
        assert_eq!(forecast(0.99), 2.0);
    }

    /// Small refreshes cover every review of a deck this small, so they must
    /// not change the forecast, including when the last review leaves the
    /// queue.
    #[test]
    fn instant_forecast_small_refreshes_match_full_ones_on_a_small_deck() {
        let mut runtime = load(ModelKind::Sm99, StatePrecision::F32);
        let answers = crate::rwkv::precision_tests::reviews(8);
        runtime.warm_up_reviews(answers.clone(), false).unwrap();
        let forecast = |approximate_refresh_answers| {
            let cards = answers
                .iter()
                .enumerate()
                .map(|(index, answer)| {
                    let target = if index % 2 == 0 { 0.99 } else { 0.5 };
                    instant_forecast_card(query_of(answer, 3), index as i64, target)
                })
                .collect();
            instant_forecast_day(&runtime, cards, 100, approximate_refresh_answers)
        };
        let exact = forecast(0);
        assert!(exact.done.mean >= 4.0, "{exact:?}");
        assert_eq!(
            exact,
            forecast(crate::rwkv::INSTANT_FORECAST_FULL_REFRESH_ANSWERS)
        );
    }

    fn instant_forecast_card(
        review_input: ReviewInput,
        due_day: i64,
        desired_retention: f32,
    ) -> RwkvInstantForecastCard {
        RwkvInstantForecastCard {
            input: RwkvWorkloadSimulationInput {
                review_input,
                interval_days: Some(30),
                ease_factor: Some(2500),
                reps: Some(3),
                lapses: Some(0),
            },
            due_day,
            group: 1,
            desired_retention,
            instant_enabled: true,
            intervening_reviews: None,
            last_kind_and_grade: None,
            queue: 2,
            learning_due_millis: 0,
            remaining_steps: 0,
            new_position: 0,
            fsrs_memory: None,
            fsrs_parameters: vec![],
            fsrs_historical_retention: 0.9,
            fsrs_enabled: false,
        }
    }

    /// One simulated day in due-date order with a daily minimum of one review.
    fn instant_forecast_day(
        runtime: &RwkvRuntime,
        cards: Vec<RwkvInstantForecastCard>,
        reviews_per_day: u32,
        approximate_refresh_answers: u32,
    ) -> crate::rwkv::RwkvForecastDay {
        let mut deck = crate::decks::Deck::new_normal();
        deck.id = crate::decks::DeckId(1);
        deck.name = crate::decks::NativeDeckName::from_human_name("Study");
        let mut preset = crate::deckconfig::DeckConfig {
            id: crate::deckconfig::DeckConfigId(1),
            ..Default::default()
        };
        preset.inner.rwkv_review_instant_order_enabled = true;
        preset.inner.rwkv_review_minimum_reviews_per_day = 1;
        preset.inner.reviews_per_day = reviews_per_day;
        let output = runtime
            .forecast_instant_workload_from_warm_up(
                cards,
                RwkvInstantForecastConfig {
                    days: 1,
                    paths: 1,
                    scenario_sigma: None,
                    stratified_answers: false,
                    stratified_scale: 1.0,
                    stratified_bias_sd: 0.0,
                    stratified_review_variance: 0.0,
                    report_days: false,
                    include_memorized: false,
                    seed: 0,
                    decks: vec![deck],
                    deck_configs: vec![preset],
                    study_deck_id: 1,
                    today: 0,
                    new_cards_ignore_review_limit: true,
                    fsrs_learning_queues_disabled: false,
                    fsrs_short_term_with_steps_enabled: true,
                    learn_ahead_secs: 0,
                    timing_patterns: vec![vec![(10_000, 2_000), (15_000, 3_000)]],
                    timing_pattern_success_shares: vec![[0.0, 0.0, 1.0, 0.0]],
                    review_time_model: None,
                    now_millis: 0,
                    same_day_allowed: false,
                    min_intervening_reviews: 0,
                    min_elapsed_secs: 0,
                    refresh_interval: 1,
                    approximate_refresh_answers,
                    candidate_refresh_enabled: false,
                    candidate_refresh_limit: 64,
                    precompute_next_card: true,
                    review_order:
                        anki_proto::deck_config::deck_config::config::ReviewCardOrder::Day,
                    review_model: RwkvWorkloadReviewModel {
                        grade_seconds: [1.0; 4],
                        bucket_probabilities: Vec::new(),
                    },
                },
                &mut |_, _| Ok(()),
                &mut |_, _, _| Ok(()),
            )
            .unwrap();
        output.days[0].clone()
    }

    /// An instant-only runtime against the same weights as a plain engine:
    /// the same instant outputs and states, no curve output, no simulation.
    fn check_instant_only_alone(mut alone: RwkvRuntime, mut raw: RwkvRuntime) {
        let answers = crate::rwkv::precision_tests::reviews(21);
        assert_eq!(
            prediction_bits(&alone.warm_up_reviews(answers.clone(), true).unwrap()),
            prediction_bits(&raw.warm_up_reviews(answers.clone(), true).unwrap())
        );
        let queries: Vec<_> = answers[..7]
            .iter()
            .map(|answer| query_of(answer, 3))
            .collect();
        let alone_out = output_bits(&alone.predict_many(requests(&alone, &queries)).unwrap());
        let raw_out = output_bits(&raw.predict_many(requests(&raw, &queries)).unwrap());
        for (alone, raw) in alone_out.iter().zip(&raw_out) {
            assert_eq!((alone.0, alone.1), (raw.0, raw.1));
            assert_eq!(
                (alone.2, alone.3, alone.4, alone.5, alone.6),
                (None, [None; 4], [None; 4], None, None)
            );
        }
        let query = review_with_state(&mut alone, &queries[0]);
        assert!(query.curve_retrievability.is_none() && query.intervals == [None; 4]);
        assert_eq!(
            query.retrievability.to_bits(),
            review_with_state(&mut raw, &queries[0])
                .retrievability
                .to_bits()
        );
        // Answers through `review` advance the state as the raw engine does.
        let answer = later(&answers[3]);
        let alone_answer = review_with_state(&mut alone, &answer);
        let raw_answer = review_with_state(&mut raw, &answer);
        assert_eq!(alone_answer.card_state, raw_answer.card_state);
        assert_eq!(alone_answer.global_state, raw_answer.global_state);
        assert_eq!(
            bits(
                &alone
                    .predict_retrievability_many_from_warm_up(queries.clone())
                    .unwrap()
            ),
            bits(
                &raw.predict_retrievability_many_from_warm_up(queries)
                    .unwrap()
            )
        );
        // An instant-only model alone answers with its own head, if any,
        // exactly as the plain engine of the same weights.
        assert_eq!(alone.has_answer_time_head(), raw.has_answer_time_head());
        if raw.has_answer_time_head() {
            let mut history = super::super::AnswerTimeHistory::new();
            for answer in &answers {
                history.push(
                    answer.card_id,
                    answer.ease.unwrap() as i64,
                    answer.duration_millis.unwrap(),
                );
            }
            let mut later = answers[0].clone();
            later.is_query = true;
            later.ease = None;
            later.duration_millis = None;
            later.current_elapsed_days = Some(3);
            later.current_elapsed_seconds = Some(3 * 86_400);
            let features = history.features(later.card_id, 3);
            let times = |engine: &mut RwkvRuntime| {
                let request = ReviewPredictionRequest {
                    input: later.clone(),
                    state: engine.warm_up_state(&later).unwrap(),
                };
                engine
                    .predict_answer_times(vec![request], vec![features])
                    .unwrap()
            };
            let (alone_times, raw_times) = (times(&mut alone), times(&mut raw));
            assert!(alone_times[0].is_some());
            assert_eq!(alone_times, raw_times);
        }
        let config = || RwkvWorkloadSimulationConfig {
            min_dr: 80,
            max_dr: 90,
            target_dr_step: 5,
            days_to_simulate: 1,
            review_limit: 10,
            new_limit: 0,
            new_cards_ignore_review_limit: false,
            max_interval: 36_500,
            review_order: anki_proto::deck_config::deck_config::config::ReviewCardOrder::Day,
            suspend_after_lapses: None,
            state_update_interval: 1,
            review_model: RwkvWorkloadReviewModel {
                grade_seconds: [1.0; 4],
                bucket_probabilities: Vec::new(),
            },
        };
        assert!(alone
            .simulate_workload_from_warm_up(Vec::new(), config(), &mut |_, _| Ok(()))
            .is_err());
        let error = alone
            .forecast_workload_from_warm_up(
                Vec::new(),
                RwkvWorkloadForecastConfig {
                    days: 1,
                    paths: 1,
                    seed: 0,
                    groups: Vec::new(),
                    deck_limits: None,
                    default_review_limit: 10,
                    default_new_limit: 0,
                    new_cards_ignore_review_limit: false,
                    max_interval: 36_500,
                    review_order:
                        anki_proto::deck_config::deck_config::config::ReviewCardOrder::Day,
                    suspend_after_lapses: None,
                    state_update_interval: 1,
                    single_step_answers: false,
                    include_memorized: false,
                    review_model: RwkvWorkloadReviewModel {
                        grade_seconds: [1.0; 4],
                        bucket_probabilities: Vec::new(),
                    },
                },
                &mut |_, _| Ok(()),
            )
            .expect_err("an instant-only model cannot forecast with a curve");
        assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        assert!(error.to_string().contains("RWKV-Curve"));
    }

    fn read_u32(bytes: &[u8], at: &mut usize) -> usize {
        let value = u32::from_le_bytes(bytes[*at..*at + 4].try_into().unwrap());
        *at += 4;
        value as usize
    }

    type SnapshotBody = (Vec<Vec<(i64, Vec<u8>)>>, Option<Vec<u8>>, Vec<u8>);

    /// The snapshot file layout that the desktop parses (`ARWKVSNAPSHOT12`
    /// body): four id-to-state maps, the global state and the runtime cache.
    fn parse_snapshot_body(bytes: &[u8]) -> SnapshotBody {
        let mut at = 0;
        let mut maps = Vec::new();
        for _ in 0..4 {
            let mut map = Vec::new();
            for _ in 0..read_u32(bytes, &mut at) {
                let identity = i64::from_le_bytes(bytes[at..at + 8].try_into().unwrap());
                at += 8;
                let len = read_u32(bytes, &mut at);
                map.push((identity, bytes[at..at + len].to_vec()));
                at += len;
            }
            maps.push(map);
        }
        let mut optional = || {
            let flag = bytes[at];
            at += 1;
            (flag == 1).then(|| {
                let len = read_u32(bytes, &mut at);
                at += len;
                bytes[at - len..at].to_vec()
            })
        };
        let global = optional();
        let cache = optional().unwrap();
        assert_eq!(at, bytes.len());
        (maps, global, cache)
    }

    #[test]
    fn rwkv_paired_runtime_state_round_trips() {
        if !super::super::SMALL_MODEL {
            // Without the small-model feature, small models run on the
            // alternate engine, which has no paired or instant-only mode.
            assert!(RwkvRuntime::load_paired(
                model_path("sm72e25"),
                model_path("sm57"),
                0.9,
                36_500,
                StatePrecision::F32,
                ModelKind::Sm72e25,
                ModelKind::Sm57,
            )
            .is_err());
            return;
        }
        let precision = StatePrecision::CompactCardsInt8;
        check_pair_state_round_trips(|| paired(precision), load(ModelKind::Sm72e25, precision));
    }

    /// Snapshots, runtime caches, the binary snapshot, the delta store, undo
    /// and stashes of a pair; `single` (the release alone) never reads them.
    fn check_pair_state_round_trips(paired: impl Fn() -> RwkvRuntime, mut single: RwkvRuntime) {
        let answers = crate::rwkv::precision_tests::reviews(28);
        let queries: Vec<_> = answers[..7]
            .iter()
            .map(|answer| query_of(&later(answer), 2))
            .collect();
        let resident = |engine: &mut RwkvRuntime| {
            let r = engine
                .predict_retrievability_many_from_warm_up(queries.clone())
                .unwrap();
            let outputs = engine.predict_many(requests(engine, &queries)).unwrap();
            (bits(&r), output_bits(&outputs))
        };
        let mut pair = paired();
        pair.warm_up_reviews(answers[..14].to_vec(), false).unwrap();

        // In-memory snapshot plus runtime cache.
        let mut restored = paired();
        restored
            .restore_warm_up_snapshot(pair.warm_up_snapshot().unwrap())
            .unwrap();
        restored.restore_cache_state(&pair.cache_state()).unwrap();
        assert_eq!(resident(&mut restored), resident(&mut pair));
        assert!(single.restore_cache_state(&pair.cache_state()).is_err());
        assert!(single
            .restore_warm_up_snapshot(pair.warm_up_snapshot().unwrap())
            .is_err());
        assert!(pair.restore_cache_state(&single.cache_state()).is_err());
        assert!(pair.restore_state(&single.state_for_card(100)).is_err());

        // The binary snapshot holds the same paired states.
        let dir = tempfile::tempdir().unwrap();
        let snapshot_path = dir.path().join("snapshot.bin");
        std::fs::write(&snapshot_path, b"").unwrap();
        pair.append_warm_up_snapshot_binary(snapshot_path.clone())
            .unwrap();
        let (maps, global, cache) = parse_snapshot_body(&std::fs::read(&snapshot_path).unwrap());
        let memory = pair.warm_up_snapshot().unwrap();
        let mut expected = vec![
            memory.card_states,
            memory.note_states,
            memory.deck_states,
            memory.preset_states,
        ];
        for map in &mut expected {
            map.sort_by_key(|(identity, _)| *identity);
        }
        assert_eq!(maps, expected);
        assert_eq!(global, memory.global_state);
        assert_eq!(cache, pair.cache_state());

        // The delta store: a full segment, then a delta segment on top.
        let store = dir.path().join("state.sqlite3");
        let write = |engine: &mut RwkvRuntime, parent: Option<i64>, full: bool| {
            engine
                .write_warm_up_state_checkpoint(
                    store.clone(),
                    "generation",
                    parent,
                    1,
                    1,
                    "hash",
                    "replay",
                    b"",
                    b"",
                    b"",
                    full,
                    false,
                )
                .unwrap()
        };
        let first = write(&mut pair, None, true);
        pair.warm_up_reviews(answers[14..].to_vec(), false).unwrap();
        let second = write(&mut pair, Some(first), false);
        pair.finish_warm_up_state_checkpoints().unwrap();
        let mut from_store = paired();
        from_store
            .restore_warm_up_state_checkpoint(store.clone(), "generation", second)
            .unwrap();
        assert_eq!(resident(&mut from_store), resident(&mut pair));
        let mut from_first = paired();
        from_first
            .restore_warm_up_state_checkpoint(store.clone(), "generation", first)
            .unwrap();
        assert_eq!(resident(&mut from_first), resident(&mut restored));
        // A single-model runtime never reads a paired store.
        assert!(single
            .restore_warm_up_state_checkpoint(store.clone(), "generation", second)
            .is_err());

        // Undo: feature state plus the stream states before the answer.
        let answer = later(&answers[3]);
        let before = resident(&mut pair);
        let undo = pair.state_for_review(
            answer.card_id,
            answer.note_id,
            answer.deck_id,
            answer.preset_id,
        );
        let states = pair.warm_up_state(&answer).unwrap();
        pair.warm_up_reviews(vec![answer.clone()], false).unwrap();
        assert_ne!(resident(&mut pair), before);
        pair.restore_state(&undo).unwrap();
        pair.restore_warm_up_state(
            answer.card_id,
            answer.note_id,
            answer.deck_id,
            answer.preset_id,
            states,
        )
        .unwrap();
        assert_eq!(resident(&mut pair), before);

        // Stash in memory and on disk, then put the state back.
        pair.stash_warm_up_state().unwrap();
        pair.restore_stashed_warm_up_state().unwrap();
        assert_eq!(resident(&mut pair), before);
        let spill = dir.path().join("stash-spill.bin");
        pair.stash_warm_up_state_to_file(&spill).unwrap();
        assert!(spill.exists() && spill_path_for_instant(&spill).exists());
        pair.restore_stashed_warm_up_state().unwrap();
        assert!(!spill.exists() && !spill_path_for_instant(&spill).exists());
        assert_eq!(resident(&mut pair), before);
        pair.reset_warm_up_state();
        assert_ne!(resident(&mut pair), before);
    }

    fn big_path(model: ModelKind) -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(match model {
            ModelKind::Legacy => "../qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin",
            ModelKind::Sm99 => "../qt/aqt/rwkv_inference/sm99/weights.f32.bin",
            _ => unreachable!("not a big model"),
        })
    }

    /// A big model as a plain engine of its build (for the instant-only big
    /// model (SM99) with its raw, untrained curve outputs).
    fn big_alone(precision: StatePrecision, model: ModelKind) -> RwkvRuntime {
        let path = big_path(model);
        if model.on_primary_engine() {
            RwkvRuntime::Primary(Box::new(
                RwkvRuntime::load_primary(path, 0.9, 36_500, precision, model).unwrap(),
            ))
        } else {
            RwkvRuntime::Alternate(Box::new(
                RwkvRuntime::load_alternate(path, 0.9, 36_500, precision, model).unwrap(),
            ))
        }
    }

    /// The Big pair: the show-time big model (SM91s2, `Legacy`) for the
    /// curve, the show-time instant-only big model (SM99) for RWKV-Instant.
    fn big_pair(precision: StatePrecision) -> RwkvRuntime {
        RwkvRuntime::load_paired(
            big_path(ModelKind::Legacy),
            big_path(ModelKind::Sm99),
            0.9,
            36_500,
            precision,
            ModelKind::Legacy,
            ModelKind::Sm99,
        )
        .unwrap()
    }

    /// The Big pair runs on the big engine of either build, the way the
    /// Small pair runs on the small engine: only Legacy beside SM99, never
    /// a big model beside a small one or SM99 as the release side.
    #[test]
    fn rwkv_big_pair_accepts_only_the_big_models() {
        assert_eq!(ModelKind::parse("sm99").unwrap(), ModelKind::Sm99);
        assert!(ModelKind::Sm99.instant_only() && ModelKind::Sm99.leak_free_inputs());
        assert!(!ModelKind::Sm99.small() && ModelKind::Sm99.card_layers().is_none());
        for (release_model, instant_model) in [
            (ModelKind::Sm99, ModelKind::Sm99),
            (ModelKind::Sm99, ModelKind::Legacy),
            (ModelKind::Legacy, ModelKind::Legacy),
            (ModelKind::Legacy, ModelKind::Sm98),
            (ModelKind::Sm72e25, ModelKind::Sm99),
            (ModelKind::Sm92, ModelKind::Sm99),
        ] {
            assert!(
                RwkvRuntime::load_paired(
                    big_path(ModelKind::Legacy),
                    big_path(ModelKind::Sm99),
                    0.9,
                    36_500,
                    StatePrecision::F32,
                    release_model,
                    instant_model,
                )
                .is_err(),
                "{release_model:?} + {instant_model:?}"
            );
        }
        // The big engine refuses small weights under a big key.
        assert!(RwkvRuntime::load_with_precision(
            model_path("sm98"),
            0.9,
            36_500,
            StatePrecision::F32,
            ModelKind::Sm99,
        )
        .is_err());
        let pair = big_pair(StatePrecision::F32);
        // Both big models have a head (SM117); the pair uses the instant
        // model's (SM99).
        assert!(pair.is_paired() && pair.has_curve() && pair.has_answer_time_head());
        assert!(pair.answer_time_from_instant_model());
        assert_eq!(
            matches!(pair, RwkvRuntime::AlternatePaired(_)),
            super::super::SMALL_MODEL
        );
    }

    /// The Tiny instant ensemble (SM170) equals the formula of the
    /// deploy-time ensemble test (SM160, `sm160_report.py`): float64,
    /// probabilities clipped to [1e-7, 1 - 1e-7] before the logit. The
    /// expected values use `sigmoid(w * logit(p_io) + (1 - w) * logit(p_th))`
    /// at w = 0.69 on float32 inputs, including the clipped ends.
    #[test]
    fn rwkv_tiny_instant_ensemble_matches_the_python_formula() {
        assert_eq!(TINY_INSTANT_ENSEMBLE_WEIGHT, 0.69);
        for (p_io, p_th, expected) in [
            (0.8999999761581421, 0.800000011920929, 0.8749918952582605),
            (0.5, 0.5, 0.5),
            (0.9700000286102295, 0.6000000238418579, 0.9258212176015327),
            (0.20000000298023224, 0.75, 0.3506978175292828),
            (0.9990000128746033, 0.949999988079071, 0.9965927805561264),
            (
                0.05000000074505806,
                0.30000001192092896,
                0.09159403693897153,
            ),
            (0.0, 0.8999999761581421, 2.9228227455277834e-05),
            (1.0, 0.20000000298023224, 0.9999772684655834),
            (9.999999717180685e-10, 1.0, 0.002182985854580942),
            (0.8123000264167786, 0.8456000089645386, 0.8231770245135681),
        ] {
            let value = ensemble_instant(TINY_INSTANT_ENSEMBLE_WEIGHT, p_io as f32, p_th as f32);
            assert!(
                (f64::from(value) - expected).abs() < 1e-6,
                "{p_io} {p_th}: {value} vs {expected}"
            );
        }
        // w = 1 is the Instant-Only model alone, w = 0 the two-head model's
        // instant head (within float32 rounding).
        for p in [0.3f32, 0.7, 0.95] {
            assert!((ensemble_instant(1.0, p, 0.5) - p).abs() < 1e-6);
            assert!((ensemble_instant(0.0, 0.5, p) - p).abs() < 1e-6);
        }
        // The buttons follow the ensembled recall: Again is 1 - R, Hard,
        // Good and Easy keep the Instant-Only model's shares.
        let (r, buttons) = paired_instant_outputs(
            Some(TINY_INSTANT_ENSEMBLE_WEIGHT),
            (0.9, [0.1, 0.2, 0.6, 0.1]),
            0.8,
        );
        assert_eq!(r, ensemble_instant(TINY_INSTANT_ENSEMBLE_WEIGHT, 0.9, 0.8));
        assert_eq!(buttons[0], 1.0 - r);
        assert!((buttons.iter().sum::<f32>() - 1.0).abs() < 1e-6);
        assert!((buttons[2] / buttons[1] - 3.0).abs() < 1e-5);
        assert!((buttons[3] / buttons[1] - 0.5).abs() < 1e-5);
        // Without a weight the instant model's outputs pass unchanged.
        assert_eq!(
            paired_instant_outputs(None, (0.9, [0.1, 0.2, 0.6, 0.1]), 0.8),
            (0.9, [0.1, 0.2, 0.6, 0.1])
        );
    }

    /// The next family's Tiny pairs have their own ensemble weights (0.72
    /// for `sm197tth` with `sm189tio`, 0.70 for `sm197tth` with the
    /// labels-only `sm204tio`, 0.66 for the SM209 two-head `sm209tth` with
    /// `sm204tio`, 0.68 for the recall-weighted pair `sm217tth` with
    /// `sm217tio`, each refit on the SM160 training users); the other
    /// next-family pairs, mixed pairs across families and the old weight's
    /// pair keep their own values.
    #[test]
    fn rwkv_next_tiny_instant_ensemble_weight() {
        assert_eq!(NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT, 0.72);
        assert_eq!(NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT, 0.70);
        assert_eq!(NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT, 0.66);
        assert_eq!(NEXT_TINY_SM217_INSTANT_ENSEMBLE_WEIGHT, 0.68);
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm217Tth, ModelKind::Sm217Tio),
            Some(0.68)
        );
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm209Tth, ModelKind::Sm204Tio),
            Some(0.66)
        );
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm197Tth, ModelKind::Sm189Tio),
            Some(0.72)
        );
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm197Tth, ModelKind::Sm204Tio),
            Some(0.70)
        );
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm130Th, ModelKind::Sm130Io),
            Some(0.69)
        );
        for (release, instant) in [
            (ModelKind::Sm187, ModelKind::Sm188),
            (ModelKind::Sm195Th, ModelKind::Sm197Sio),
            (ModelKind::Sm130Th, ModelKind::Sm189Tio),
            (ModelKind::Sm197Tth, ModelKind::Sm130Io),
            (ModelKind::Sm189Tio, ModelKind::Sm197Tth),
            (ModelKind::Sm204Tio, ModelKind::Sm197Tth),
            (ModelKind::Sm195Th, ModelKind::Sm205Sio),
            (ModelKind::Sm130Th, ModelKind::Sm204Tio),
            (ModelKind::Sm209Tth, ModelKind::Sm189Tio),
            (ModelKind::Sm209Tth, ModelKind::Sm130Io),
            (ModelKind::Sm204Tio, ModelKind::Sm209Tth),
            (ModelKind::Sm217Tth, ModelKind::Sm204Tio),
            (ModelKind::Sm209Tth, ModelKind::Sm217Tio),
            (ModelKind::Sm217Tio, ModelKind::Sm217Tth),
            (ModelKind::Sm217Tth, ModelKind::Sm189Tio),
        ] {
            assert_eq!(instant_ensemble_weight(release, instant), None);
        }
        // The combination is the same formula as the released Tiny pair's.
        let (io, th) = (0.9_f32, 0.6_f32);
        let expected = {
            let logit = |p: f32| {
                let p = f64::from(p);
                (p / (1.0 - p)).ln()
            };
            let z = 0.72 * logit(io) + 0.28 * logit(th);
            1.0 / (1.0 + (-z).exp())
        };
        let value = ensemble_instant(NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT, io, th);
        assert!(
            (f64::from(value) - expected).abs() < 1e-6,
            "{value} vs {expected}"
        );
    }

    /// Only the Tiny size's default two-model mode shows the Tiny instant
    /// ensemble (SM170): the six-layer Tiny two-head model (SM130) beside
    /// the six-layer Tiny Instant-Only model (SM130). Big, Small, the older
    /// Tiny pairs and every one-model runtime (the one-model option, or an
    /// Instant-Only model alone) keep their own instant outputs, and the
    /// Tiny pair's curve outputs stay the two-head model's.
    #[test]
    fn rwkv_tiny_instant_ensemble_runs_only_in_tiny_default_mode() {
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm130Th, ModelKind::Sm130Io),
            Some(0.69)
        );
        assert_eq!(
            instant_ensemble_weight(ModelKind::Sm130Th, ModelKind::Sm243Io),
            Some(0.74)
        );
        for (release, instant) in [
            (ModelKind::Legacy, ModelKind::Sm99),
            (ModelKind::Sm118, ModelKind::Sm113),
            (ModelKind::Sm118, ModelKind::Sm242Io),
            (ModelKind::Sm118, ModelKind::Sm243Io),
            (ModelKind::Sm106, ModelKind::Sm243Io),
            (ModelKind::Sm92, ModelKind::Sm113),
            (ModelKind::Sm106, ModelKind::Sm115),
            (ModelKind::Sm106, ModelKind::Sm101),
            (ModelKind::Sm130Th, ModelKind::Sm115),
            (ModelKind::Sm106, ModelKind::Sm130Io),
        ] {
            assert_eq!(instant_ensemble_weight(release, instant), None);
        }
        let precision = StatePrecision::parse("compact_lowrank").unwrap();
        assert_eq!(big_pair(precision).instant_ensemble_weight(), None);
        assert_eq!(
            load(ModelKind::Legacy, precision).instant_ensemble_weight(),
            None
        );
        if !super::super::SMALL_MODEL {
            return;
        }
        let family_pair = |release: (ModelKind, &str), instant: (ModelKind, &str)| {
            RwkvRuntime::load_paired(
                model_path(release.1),
                model_path(instant.1),
                0.9,
                36_500,
                precision,
                release.0,
                instant.0,
            )
            .unwrap()
        };
        let small = family_pair((ModelKind::Sm118, "sm118"), (ModelKind::Sm113, "sm113"));
        assert_eq!(small.instant_ensemble_weight(), None);
        let mut tiny = family_pair(
            (ModelKind::Sm130Th, "sm130th"),
            (ModelKind::Sm130Io, "sm130io"),
        );
        assert_eq!(tiny.instant_ensemble_weight(), Some(0.69));
        let current_tiny = family_pair(
            (ModelKind::Sm130Th, "sm130th"),
            (ModelKind::Sm243Io, "sm243io"),
        );
        assert_eq!(current_tiny.instant_ensemble_weight(), Some(0.74));
        let next_tiny = family_pair(
            (ModelKind::Sm217Tth, "sm217tth"),
            (ModelKind::Sm217Tio, "sm217tio"),
        );
        assert_eq!(next_tiny.instant_ensemble_weight(), Some(0.68));
        let previous_next_tiny = family_pair(
            (ModelKind::Sm209Tth, "sm209tth"),
            (ModelKind::Sm204Tio, "sm204tio"),
        );
        assert_eq!(previous_next_tiny.instant_ensemble_weight(), Some(0.66));
        let older_next_tiny = family_pair(
            (ModelKind::Sm197Tth, "sm197tth"),
            (ModelKind::Sm204Tio, "sm204tio"),
        );
        assert_eq!(older_next_tiny.instant_ensemble_weight(), Some(0.70));
        let next_small = family_pair(
            (ModelKind::Sm195Th, "sm195th"),
            (ModelKind::Sm205Sio, "sm205sio"),
        );
        assert_eq!(next_small.instant_ensemble_weight(), None);
        let mut two_head = load(ModelKind::Sm130Th, precision);
        let mut instant_only = load(ModelKind::Sm130Io, precision);
        assert_eq!(two_head.instant_ensemble_weight(), None);
        assert_eq!(instant_only.instant_ensemble_weight(), None);

        let answers = crate::rwkv::precision_tests::reviews(14);
        for engine in [&mut tiny, &mut two_head, &mut instant_only] {
            engine.warm_up_reviews(answers.clone(), false).unwrap();
        }
        let queries: Vec<_> = answers[..5]
            .iter()
            .map(|answer| query_of(answer, 3))
            .collect();
        let resident = |engine: &mut RwkvRuntime| {
            engine
                .predict_retrievability_many_from_warm_up(queries.clone())
                .unwrap()
        };
        let pair_r = resident(&mut tiny);
        let th_r = resident(&mut two_head);
        let io_r = resident(&mut instant_only);
        for ((pair, th), io) in pair_r.iter().zip(&th_r).zip(&io_r) {
            assert_eq!(pair.to_bits(), ensemble_instant(0.69, *io, *th).to_bits());
            assert_ne!(pair.to_bits(), io.to_bits());
        }
        let pair_out = tiny.predict_many(requests(&tiny, &queries)).unwrap();
        let th_out = two_head
            .predict_many(requests(&two_head, &queries))
            .unwrap();
        for ((pair, th), r) in pair_out.iter().zip(&th_out).zip(&pair_r) {
            assert_eq!(pair.retrievability.to_bits(), r.to_bits());
            assert_eq!(pair.button_probabilities[0], 1.0 - pair.retrievability);
            assert_eq!(
                pair.curve_retrievability.map(f32::to_bits),
                th.curve_retrievability.map(f32::to_bits)
            );
            assert_eq!(
                pair.intervals.map(|v| v.map(f32::to_bits)),
                th.intervals.map(|v| v.map(f32::to_bits))
            );
        }
    }

    #[test]
    fn rwkv_big_pair_matches_each_model_alone() {
        for precision in [
            StatePrecision::F32,
            StatePrecision::Int8,
            StatePrecision::Int4CardsInt8Notes,
            StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4,
        ] {
            let pair = big_pair(precision);
            let release = load(ModelKind::Legacy, precision);
            let instant = big_alone(precision, ModelKind::Sm99);
            assert!(!release.is_paired() && instant.has_answer_time_head());
            check_pair_matches_models(pair, release, instant, format!("big {precision:?}"));
        }
    }

    /// The instant-only big model (SM99) alone (Big with RWKV-Instant and no
    /// RWKV-Curve) gives its instant outputs and never a curve output.
    #[test]
    fn rwkv_big_instant_only_runtime_serves_no_curve() {
        for precision in [
            StatePrecision::F32,
            StatePrecision::Int8,
            StatePrecision::Int4CardsInt8Notes,
            StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4,
        ] {
            let alone = load(ModelKind::Sm99, precision);
            assert!(!alone.is_paired() && !alone.has_curve());
            assert_eq!(
                matches!(alone, RwkvRuntime::AlternateInstantOnly(_)),
                super::super::SMALL_MODEL
            );
            check_instant_only_alone(alone, big_alone(precision, ModelKind::Sm99));
        }
    }

    #[test]
    fn rwkv_big_pair_state_round_trips() {
        let precision = StatePrecision::CompactCardsInt8;
        check_pair_state_round_trips(|| big_pair(precision), load(ModelKind::Legacy, precision));
    }

    /// A profile that switches between sizes, or between a pair, its release
    /// alone and its instant model alone, gets a different replay key (model
    /// key, instant model key and weights hash on the desktop), so its state
    /// is rebuilt from the review history. The runtime also refuses every
    /// saved runtime cache of another architecture or pairing (the desktop
    /// restores the cache first), and every undo state of another engine or
    /// pairing.
    #[test]
    fn rwkv_switching_sizes_never_reuses_another_layout_state() {
        let precision = StatePrecision::CompactCardsInt8;
        let answers = crate::rwkv::precision_tests::reviews(14);
        // (name, small architecture, runtime)
        let mut layouts = vec![
            ("big pair", false, big_pair(precision)),
            ("big alone", false, load(ModelKind::Legacy, precision)),
            ("big instant alone", false, load(ModelKind::Sm99, precision)),
        ];
        if super::super::SMALL_MODEL {
            // The family release's Small and Tiny layouts (SM114).
            let family_pair = |release: (ModelKind, &str), instant: (ModelKind, &str)| {
                RwkvRuntime::load_paired(
                    model_path(release.1),
                    model_path(instant.1),
                    0.9,
                    36_500,
                    precision,
                    release.0,
                    instant.0,
                )
                .unwrap()
            };
            layouts.push((
                "small pair",
                true,
                family_pair((ModelKind::Sm92, "sm92"), (ModelKind::Sm98, "sm98")),
            ));
            layouts.push(("small alone", true, load(ModelKind::Sm92, precision)));
            layouts.push((
                "small instant alone",
                true,
                load(ModelKind::Sm98, precision),
            ));
            layouts.push((
                "tiny pair",
                true,
                family_pair((ModelKind::Sm106, "sm106"), (ModelKind::Sm101, "sm101")),
            ));
            layouts.push(("tiny alone", true, load(ModelKind::Sm106, precision)));
            layouts.push((
                "tiny instant alone",
                true,
                load(ModelKind::Sm101, precision),
            ));
            layouts.push((
                "six-layer tiny pair",
                true,
                family_pair(
                    (ModelKind::Sm130Th, "sm130th"),
                    (ModelKind::Sm130Io, "sm130io"),
                ),
            ));
            layouts.push((
                "six-layer tiny alone",
                true,
                load(ModelKind::Sm130Th, precision),
            ));
            layouts.push((
                "six-layer tiny instant alone",
                true,
                load(ModelKind::Sm130Io, precision),
            ));
        }
        for (_, _, engine) in &mut layouts {
            engine.warm_up_reviews(answers.clone(), false).unwrap();
        }
        let saved: Vec<_> = layouts
            .iter()
            .map(|(name, small, engine)| {
                (
                    *name,
                    *small,
                    engine.is_paired(),
                    engine.cache_state(),
                    engine.state_for_card(answers[0].card_id),
                )
            })
            .collect();
        for (name, small, engine) in &mut layouts {
            for (other, other_small, other_paired, cache, undo) in &saved {
                if *other == *name {
                    continue;
                }
                let label = format!("{other} into {name}");
                if *small != *other_small || engine.is_paired() != *other_paired {
                    assert!(
                        engine.restore_cache_state(cache).is_err(),
                        "{label}: runtime cache"
                    );
                }
                let same_kind = matches!(
                    (&*engine, undo),
                    (
                        RwkvRuntime::Primary(_) | RwkvRuntime::InstantOnly(_),
                        RwkvRuntimeState::Primary(_)
                    ) | (
                        RwkvRuntime::Alternate(_) | RwkvRuntime::AlternateInstantOnly(_),
                        RwkvRuntimeState::Alternate(_)
                    ) | (RwkvRuntime::Paired(_), RwkvRuntimeState::Paired(_))
                        | (
                            RwkvRuntime::AlternatePaired(_),
                            RwkvRuntimeState::AlternatePaired(_)
                        )
                );
                if !same_kind {
                    assert!(engine.restore_state(undo).is_err(), "{label}: undo");
                }
            }
        }
    }

    /// Memory of the Big pair: every card and note keeps one state of each
    /// big model (the pair header plus two big states), the stored state the
    /// desktop keeps per card and note.
    #[test]
    fn rwkv_big_pair_stores_two_big_states_per_card_and_note() {
        let answers = crate::rwkv::precision_tests::reviews(14);
        for precision in [
            StatePrecision::F32,
            StatePrecision::Int8,
            StatePrecision::Int4CardsInt8Notes,
            StatePrecision::CompactCardsInt8,
            StatePrecision::CompactCardsInt4,
        ] {
            let sizes = |mut engine: RwkvRuntime| {
                engine.warm_up_reviews(answers.clone(), false).unwrap();
                let state = engine.warm_up_state(&answers[0]).unwrap();
                (state.card.unwrap().len(), state.note.unwrap().len())
            };
            let (pair_card, pair_note) = sizes(big_pair(precision));
            let (card, note) = sizes(load(ModelKind::Legacy, precision));
            assert_eq!(sizes(load(ModelKind::Sm99, precision)), (card, note));
            assert_eq!(pair_card, paired::paired_len(card, card));
            assert_eq!(pair_note, paired::paired_len(note, note));
            println!(
                "big pair {precision:?}: card {pair_card} B + note {pair_note} B = {} B \
                 (one big model: card {card} B + note {note} B = {} B)",
                pair_card + pair_note,
                card + note
            );
        }
    }
}
