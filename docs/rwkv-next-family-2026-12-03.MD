# RWKV next family: session-input models in the fork (branch `next-family`, 2026-12-03)

Build 126 restores [build 124’s models](rwkv.MD#bundled-rwkv-models) while we investigate unexpected RWKV-Instant due counts. This report describes the session-input models and the experiments behind build 125.

In build 125, all three sizes used session inputs by default. Big used
`sm187` and `sm188`, Small used `sm195th` and `sm205sio`, and Tiny used `sm217tth` and `sm217tio` with
an Instant-Only weight of 0.68. The former `ANKI_RWKV_NEXT_FAMILY` switch has been removed.

## Original candidates (2026-12-03)

The initial six models from anki-rwkv decisions D-1203-03 and D-1203-05 are listed below. Later sections
record the changes to the Small and Tiny candidates and the corresponding ensemble weights.

| Size | Two-head model (key, master sha256) | Instant-Only model (key, master sha256) |
| --- | --- | --- |
| Big | Big cool-down with session inputs (SM187) (`sm187`, `88d28830`) | Big Instant-Only with session inputs (SM188) (`sm188`, `2f8d94ea`) |
| Small | Small two-head with session inputs (SM185) + one extra pass (`sm195th`, `73eebab2`) | Small Instant-Only with session inputs (SM185) + one extra pass (`sm197sio`, `d4cdf423`) |
| Tiny | six-layer Tiny two-head with session inputs (SM183) + one extra pass (`sm197tth`, `aac37db7`) | six-layer Tiny Instant-Only with session inputs (SM183) + one extra pass (`sm189tio`, `e0816e5a`) |

Same architectures, layer plans, state sizes and state formats as the 2026-11-28 models of the same size; each takes
98 inputs (the six session inputs of [the session-input builder](rwkv-session-inputs-2026-11-30.MD) at 24..29).
`ModelKind::session_inputs()` is true for these keys only. Each has its own answer-time head since 2026-12-04 (the
answer-time heads for the next family (SM200), see below). The next Tiny pair has its own instant-ensemble weight,
0.72 (see below).

## Show times end to end

- **History replay (state building, rebuilds, cache recovery):** the native history builder sends each row's show
  time, `review id - revlog time` (`RwkvHistoricalReviewInputsResponse.Review.show_millis`), the training data's
  definition. Python forwards it in packed rows version 3 (`ARWKVWU3`, `ARWKVPR3`: the version-2 row plus an i64 show
  time, presence bit 13; the bridge still reads version 2). The Python fallback builder and the state-cache delta
  records derive the same value (`review id - duration`); the delta format and the history hash are unchanged.
- **Live inputs** use the current card's timer start for reviewer predictions and the pre-answer calibration query.
  Answer updates use the answer timestamp minus the capped duration to reproduce the logged session end.
  Scalar and batch requests preserve explicit show times. For untimed inputs such as queue and stats queries,
  the bridge defaults to the current time for a query and the current time minus the duration for an answer
  (`pylib/rsbridge/lib.rs` `fill_live_show_times`). Replay, historical comparisons
  (`warm_up_reviews_query_packed`, `forecast_history_predictions_packed`) and simulations keep their rows' values:
  a row without a show time gets six neutral (zero) session inputs, as before.
- Models without session inputs never read the show time; their outputs are unchanged bit for bit (every existing
  test passes unchanged).

## Tests

- `next_family_tests` (both engines, synthetic users 900001 / 900002 only): published reference outputs from the 98
  inputs at float32 and int8 weights (max error 1.6e-6; Big: instant and buttons, its fixture's curve adds the ahead
  residual the runtime never uses); the feature builder rebuilds the six session inputs bit for bit and the interval
  inputs within 7.3e-7 from the raw show times, durations and ratings; the training scorer's outputs at the shipped
  state format (Big / Small `w8+lr2.16.4q6x8`, Tiny `w8+lr2.16.4q8x8`) under the low-rank end-to-end rule (per-user
  LogLoss within 9.4e-5 of the scorer, rule 3e-4; rounding effect within 1.2% of the scorer's, rule 5%) and float32 within
  1e-5; the profile default resolves to the shipped format for each model.
- History rows carry `id - duration`; every bundled model has 92 inputs except these six (98, `extra_inputs`
  "session").
- `cargo test -p anki --lib`: 1,817 passed with default features and with `--no-default-features` (Windows, cargo
  1.99); clippy 1.97.1 adds no warning; rustfmt clean. Python edits compile; the Python suites run on the Mac.

## Answer-time heads (SM200, 2026-12-04)

One head per model, trained on its frozen trunk (session inputs included) with the recipe of the 2026-11-28 heads:
`qt/aqt/rwkv_inference/<key>/time_head.f32.bin` (bundled by the build), `time_head.int8.bin` (tests and packages),
`time_head.json` (format 2: show-time inputs, same-day reviews answered). Inputs: 346 for the six-layer Tiny, 474 for
Small, 1,306 for Big. The engine loads a head beside its weights, so Card Info answer times, "recall within S
seconds" and the rolling recalibration (SM175) work for these keys exactly as for the 2026-11-28 heads; no runtime
code changed (only the build's copy list and tests). Live answer-time queries get their show time from the bridge
(`fill_live_request_show_times`); the recalibration replay uses the history rows' show times.

| Key | Head LogLoss (held-out) | vs user median | 2026-11-28 head of the same size and role |
| --- | --- | --- | --- |
| `sm187` | 1.8837 (710 users) | -21.5% | -18.2% (SM91s2) |
| `sm188` | 1.8742 (710 users) | -21.9% | -18.3% (SM99) |
| `sm195th` | 1.8845 (722 users) | -21.0% | -17.4% (SM118) |
| `sm197sio` | 1.8770 (722 users) | -21.3% | -17.8% (SM113) |
| `sm197tth` | 1.9123 (722 users) | -19.8% | -16.4% (SM130) |
| `sm189tio` | 1.9056 (722 users) | -20.1% | -16.6% (SM130) |

All six pass the gate (grade outputs unchanged bit for bit; better than the card's last time and the user's running
median, confidence interval clear of zero) and the recalibration go rules. The Big heads trained on 1,922 of 1,991
users (69 skipped for GPU memory) and are scored on 710 users. Packager: anki-rwkv branch `sm200`,
`artifacts/small-model/sm200/time_heads_package.py` (trunk = the fork's `weights.f32.bin` bit for bit).

Tests (`next_family_tests`, synthetic users 900001 / 900002 only; fixtures `<key>-time-vectors.json.gz` hold the time
part, their rows are those of `<key>-vectors.json.gz` with the session raw values): the heads load beside the
weights with the plan's width (f32 and int8 weights); the 26 history features equal the reference exactly; the
native frozen inputs plus head reproduce the PyTorch head's grade-bin probabilities within 1.24e-6 (logits within
1.14e-5) at f32 and int8 on 461 time rows per model, with button probabilities bit for bit;
`rwkv_runtime_answer_time_head_is_optional_and_leaves_grades_unchanged` covers the three two-head keys.

## Parity on public benchmark users (local, not bundled)

`next_family_parity.rs` (ignored) is the SM161 harness with the dataset's true review times
(`review_time + duration`, one constant shift so the fixed days reproduce `day_offset`) and the models' predictions.
On six users of the 732 held-out set (50,350 reviews, 91,309 rows with the show-time queries):

- Replayed answers: 0 rows differ; the six session inputs are bit-identical, the other inputs within 9.5e-7.
- Show-time queries: the session inputs are bit-identical; the interval seconds differ by the known whole-second
  rounding (0 to +2 s) and, on Learning cards shown on a later day, by SM161's DayLearn rule in the emulated reviewer.
- Predictions: every model's outputs on the fork's inputs match its NumPy reference (instant within 3.8e-6, curve
  within 8.8e-6 without the Big ahead residual); against the scorer as it runs (its own random ID encodings and its
  deleted-card note collapse) the fork's instant LogLoss is 0.015% to 0.131% lower.

## Tiny instant ensemble for the next pair (weight 0.72)

The released Tiny pair shows a logit average of its two instant predictions, weight 0.69 on the Instant-Only model
(SM170, fitted in SM160 on the SM130 pair). The next pair got its own weight, fitted exactly the same way: SM160's
own report code (`sm160_report.py`, imported unedited), the shipped Tiny format T24, the same 100 training users
(validation users of the 8k split with id >= 5000; none is in any training tier of the Tiny models, the 732 set or
the final-test list: checked), grid 0.00..1.00 in steps of 0.01, minimum summed per-review LogLoss of
`sigmoid(w logit p_IO + (1 - w) logit p_TH)`. Those users were scored with the same scorer and flags as SM197
(`wt/sm195-run`), on the CPU (`--device cpu`; SM160 used the GPU); the dumps reproduce their rows within 5e-7.

- Fitted weight: **0.72** (probability average 0.73), on 4,050,530 reviews. On those users the ensemble is -0.066%
  instant LogLoss against the Instant-Only model alone (the two-head model's instant head alone is +0.374%).
- In the fork: `NEXT_TINY_INSTANT_ENSEMBLE_WEIGHT` in `rslib/src/rwkv/runtime.rs`, used for the pair
  (`sm197tth`, `sm189tio`) only; tests `rwkv_next_tiny_instant_ensemble_weight` and the loaded-pair check in
  `rwkv_tiny_instant_ensemble_runs_only_in_tiny_default_mode`.
- Pending: SM160's go rule on the 732 set (at least 0.05% better with the CI upper bound below 0, 715+ users), GPU,
  queued after SM199 (`rc-next-family/work/ens/launch-ens-gpu.sh`, read-out `ens-result.json`). If it fails, remove
  the match arm (the pair then shows the Instant-Only model alone, as before this change).

## Labels-only Instant-Only models (`sm204tio`, `sm205sio`; 2026-12-08)

Since 2026-12-08 the next family's Small and Tiny Instant-Only models are the ones cooled down without the teacher
(labels only; anki-rwkv decisions D-1206-01 and D-1206-02). `RWKV_NEXT_SMALL_INSTANT_MODEL` / `RWKV_NEXT_TINY_INSTANT_MODEL`
point to the new keys; `sm197sio` and `sm189tio` stay bundled (no model folder was ever removed). New keys, not the old
ones in place: a key names one checkpoint (weights sha256, replay key of saved state, build lists, fixtures).

| Key | Model | Master sha256 | Instant LogLoss vs the key it replaces (732 set) |
| --- | --- | --- | --- |
| `sm205sio` | Small Instant-Only with session inputs cooled down without the teacher (SM205) | `27311904` | -0.067% vs `sm197sio` |
| `sm204tio` | six-layer Tiny Instant-Only with session inputs cooled down without the teacher (SM204 arm I) | `2e2d8b16` | -0.048% vs `sm189tio` |

Same layer plans, state sizes and formats as the keys they replace (Tiny T24, Small T24 with int6 factors).

- Answer-time heads (SM200 recipe, run SM200LO): `sm204tio` 1.9039 held-out time LogLoss (722 users, -20.2% vs the
  user median; `sm189tio` 1.9056), `sm205sio` 1.8739 (-21.4%; `sm197sio` 1.8770). Both pass the gate (grade outputs
  unchanged bit for bit) and the recalibration go rules; "Good or Easy within 4 s" is reliable after the rolling
  recalibration only, as for the keys they replace.
- Tiny instant ensemble (`sm197tth` + `sm204tio`): refit with the SM160 protocol above, weight **0.70** (-0.091% on
  the 100 training users); SM160's go check on the 732 set: -0.079% [-0.089, -0.069] instant LogLoss against
  `sm204tio` alone on 723 users, oracle weight 0.70: go. `NEXT_TINY_LO_INSTANT_ENSEMBLE_WEIGHT` in
  `rslib/src/rwkv/runtime.rs`; the old pair (`sm197tth`, `sm189tio`) keeps 0.72.
- Tests: `next_family_tests` covers eight models (published vectors, feature builder, scorer rule at t24 / t24_q6,
  answer-time fixtures `<key>-time-vectors.json.gz`, synthetic users 900001 / 900002 only).

## SM209 Tiny two-head (`sm209tth`; 2026-12-10)

Since 2026-12-10 the next family's Tiny two-head model is the six-layer Tiny two-head with session inputs cooled down
with the session-aware teacher (the Big two-head with session inputs, SM187; SM207 arm T), plus SM197's extra pass
with the curve loss weighted 2 (SM209 arm X2, seed a) (anki-rwkv decisions D-1209-03 and D-1210-01; Small keeps
`sm195th`). `RWKV_NEXT_TINY_TWO_HEAD_MODEL` points to `sm209tth`; `sm197tth` stays bundled
(`RWKV_NEXT_TINY_TWO_HEAD_MODEL_SM197`). Same layer plan, state size and format (T24) as `sm197tth`.

| Key | Model | Master sha256 | vs the key it replaces (732 set, 723 users, REF) |
| --- | --- | --- | --- |
| `sm209tth` | six-layer Tiny two-head with session inputs, session-aware teacher and a curve-weighted extra pass (SM207 arm T, SM209 arm X2) | `ec767ed6` | instant -0.094% [-0.126, -0.066], curve -0.008% [-0.025, +0.007] |

The comparison is against SM209's retrained control (SM183 + SM197's extra pass, within 0.0003% of `sm197tth`); at
T24 instant -0.096%, curve -0.010%; on the decisive users (761) instant -0.104%, curve +0.005%.

- Package: parity PyTorch vs NumPy reference on 3 held-out users, f32 <= 1.4e-6 and int8 <= 1.6e-6 (rule 1e-5);
  `check_testvectors.py` PASS; fixtures `sm209tth-vectors.json.gz` and `sm209tth-lowrank-vectors.json.gz` (t24),
  synthetic users 900001 / 900002 only.
- Answer-time head (SM200 recipe, run SM214): 1.9096 held-out time LogLoss (722 users, -19.9% vs the user median;
  `sm197tth`'s head 1.9123, paired -0.142% [-0.224, -0.073]). Grades unchanged bit for bit; recalibration go
  (reliable 2-10 s cells 12 of 21 raw, 21 of 21 after the rolling recalibration, as for `sm197tth`). Fixture
  `sm209tth-time-vectors.json.gz`.
- Tiny instant ensemble (`sm209tth` + `sm204tio`): refit with the SM160 protocol above, weight **0.66** (-0.105% on
  the 100 training users); SM160's go check on the 732 set: -0.091% [-0.100, -0.081] instant LogLoss against
  `sm204tio` alone on 723 users, oracle weight 0.66: go. Against the pair it replaces (`sm197tth` + `sm204tio` at
  0.70): -0.012% [-0.016, -0.008]. `NEXT_TINY_SM209_INSTANT_ENSEMBLE_WEIGHT` in `rslib/src/rwkv/runtime.rs`; the
  older pairs keep 0.70 (`sm197tth`, `sm204tio`) and 0.72 (`sm197tth`, `sm189tio`).
- Tests: `next_family_tests` covers nine models.

## SM217 recall-weighted Tiny pair (`sm217tth`, `sm217tio`; 2026-12-12)

Since 2026-12-12 both Tiny models of the next family come from SM217 (seed 2026; exported by SM219): each shipped Tiny
model got one more extra pass (5,500 user passes, 2,750 steps, hard labels, no teacher, session inputs on) with the
instant loss replaced by SM216's recall-weighted loss `BCE(recall) + K x CE(grade | pass)`: the binary recall LogLoss
of `p_imm` plus K times the 4-class grade cross-entropy given a pass. `RWKV_NEXT_TINY_TWO_HEAD_MODEL` points to
`sm217tth` and `RWKV_NEXT_TINY_INSTANT_MODEL` to `sm217tio`; `sm209tth` and `sm204tio` stay bundled
(`RWKV_NEXT_TINY_TWO_HEAD_MODEL_SM209`, `RWKV_NEXT_TINY_INSTANT_MODEL_SM204`). Same layer plan, state size and format
(T24) as the keys they replace.

| Key | Model | Master sha256 | vs the key it replaces (732 set REF / 732 set T24 / decisive REF) |
| --- | --- | --- | --- |
| `sm217tth` | `sm209tth` + two-head extra pass, K 0.2, curve weight 2 (SM217 arm thk2, seed 2026) | `33f946e2` | instant -0.009% / -0.008% / -0.005%; curve -0.023% [-0.041, -0.006] / -0.024% / +0.001% [-0.010, +0.013] |
| `sm217tio` | `sm204tio` + Instant-Only extra pass, K 0 (SM217 arm tk0, seed 2026) | `fb453127` | instant -0.045% [-0.054, -0.037] / -0.048% / -0.034% |

The pair is the product: the Tiny instant ensemble of the two vs the shipped one (`sm209tth` + `sm204tio` at 0.66),
732 set at T24, 723 users: -0.0356% [-0.0424, -0.0290] at 0.66 (SM217, seed 2026; seed 2025 -0.0339%), -0.0360%
[-0.0430, -0.0294] at the refit weight 0.68 (SM219). The accepted cost of K 0 is the Instant-Only model's grade split
given a pass: +0.42% grade-given-pass cross-entropy and +0.17% 4-class cross-entropy vs `sm204tio` (guards +1.0% /
+0.5%); the two-head's split moves +0.06% / +0.02%. In the app the ensemble's button probabilities and the answer-time
weighting still come from these outputs; SM219's grade-weighted answer-time check (H3) passed for both keys.

- Packages: parity PyTorch vs NumPy reference on 3 held-out users, `sm217tth` f32 <= 1.3e-6 and int8 <= 1.6e-6,
  `sm217tio` f32 <= 3.5e-6 and int8 <= 1.5e-6 (rule 1e-5); `check_testvectors.py` PASS; fixtures
  `<key>-vectors.json.gz` and `<key>-lowrank-vectors.json.gz` (t24), synthetic users 900001 / 900002 only.
- Answer-time heads (SM200 recipe, run SM219; each key carries its own): `sm217tth` 1.9094 held-out time LogLoss (722
  users, -19.9% vs the user median; `sm209tth`'s head 1.9096, paired -0.013% [-0.061, +0.040]); `sm217tio` 1.9025
  (-20.2%; `sm204tio`'s head 1.9039, paired -0.074% [-0.120, -0.029]). Grades unchanged bit for bit; recalibration go
  for both (reliable 2-10 s cells 12 of 21 raw, 21 of 21 after the rolling recalibration). Fixtures
  `<key>-time-vectors.json.gz`.
- Member re-check (SM219, the exported trunks): SM217's rows reproduced exactly (max |d| 0.0); the two-head curve vs
  `sm209tth` passes SM217's curve rule on all three sets (decisive +0.0014% [-0.0097, +0.0125]).
- Tiny instant ensemble (`sm217tth` + `sm217tio`): refit with the SM160 protocol above, weight **0.68** (-0.092% on the
  100 training users); SM160's go check on the 732 set: -0.079% [-0.087, -0.071] instant LogLoss against `sm217tio`
  alone on 723 users, oracle weight 0.68: go. `NEXT_TINY_SM217_INSTANT_ENSEMBLE_WEIGHT` in `rslib/src/rwkv/runtime.rs`;
  the older pairs keep 0.66 (`sm209tth`, `sm204tio`), 0.70 (`sm197tth`, `sm204tio`) and 0.72 (`sm197tth`, `sm189tio`).
- Tests: `next_family_tests` covers eleven models.

## The Big curve's "ahead" residual (measured 2026-12-04; applied in the app 2026-12-09)

**Update 2026-12-09 (user OK 12-09 ~22:40, branch `big-app-curve`):** `predict_curve` now uses the residual for the
Big two-head models (curves with 128 ahead logits = architecture.json `"ahead_residual": true`), with a monotone rule
from 1 day. At or below 1 day the app curve is the scored residual curve; above 1 day it is
`min(floor[i], L(t) + min(left[i], r(t)))` on the grid "1 day, then the residual knots above 1 day" (cell `i`), where
`floor` is the running minimum over the grid and the residual is held at its cell's left value while it rises, so the
curve never rises after 1 day (exactly, in float32 too). The definition and the test vectors come from anki-rwkv
`release/package/big/reference/app_curve.py` (branch `big-app-curve`); on SM211's 30-user CPU dump the rule gives
-0.116% [-0.226, -0.007] curve LogLoss against the mixture alone (the residual curve without a rule: -0.113%).
Small and Tiny (power mixture) are bit-identical. Interval search, grade order (PAVA), Card Info retrievability and
the workload forecast all read `predict_curve`, so they follow. The pool-wide effect is scored in SM213 (anki-rwkv).
Tests: `big_app_curve_*`, `predict_curve_without_ahead_residual_is_unchanged`,
`bundled_ahead_residual_flag_matches_the_curve_head` (engine.rs); the Big next-family vectors now compare all seven
curve columns with the scored residual curve, and the older Big fixtures (raw-curve columns) check the mixture with
`predict_base_curve`. The text below is the 12-04 measurement, kept as it was.

**Credit and result (2026-12-10, user OK 12-10 to integrate it):** the gap between the app curve and the published
Big curve was reported by mcgrizzz in [anki-rwkv issue #5](https://github.com/JSchoreels/anki-rwkv/issues/5). SM213
scored the three curves on the benchmark reviews (the published curve metric, 95% paired bootstrap):

| Model | Set | Users | App before 12-09 vs published | App with the fix vs published | Fix vs before |
| --- | --- | --- | --- | --- | --- |
| Shipped show-time big model (SM91s2) | 732 set | 716 | +0.220% [+0.149, +0.317] | +0.011% [-0.028, +0.047] | -0.209% [-0.302, -0.138] |
| Big with session inputs (SM187) | 732 set | 716 | +0.224% [+0.150, +0.323] | +0.012% [-0.024, +0.048] | -0.212% [-0.308, -0.139] |
| Shipped show-time big model (SM91s2) | decisive 765 users | 765 | +0.157% [+0.099, +0.217] | +0.037% [-0.009, +0.088] | -0.120% [-0.184, -0.060] |
| Big with session inputs (SM187) | decisive 765 users | 765 | +0.162% [+0.104, +0.225] | +0.037% [-0.009, +0.088] | -0.125% [-0.191, -0.064] |

With the fix the app's Big curve is statistically equal to the published one. The PyTorch developer runners
(`RwkvInferenceProcess.predict_func` in `qt/aqt/rwkv_inference/process.py` and the optional `srs-benchmark` bridge in
`qt/aqt/rwkv_srs_benchmark.py`) use the same rule since 12-10 (`qt/aqt/rwkv_inference/app_curve.py`, tested on the
same vectors in `qt/tests/test_rwkv_inference_process.py`); they are not shipped in the app.

The Big two-head models add a residual to the curve's logit: 128 "ahead" logits from the model, interpolated at the
elapsed time (`interp` in the training code). The runtime computes those logits and even keeps them in the state
cache (`ReviewCurve::ahead_logits`), but `predict_curve` leaves them out, for the 2026-11-28 Big model and for the new
one alike. The scorer, the published accuracy numbers and the reference vectors include the residual. Small and Tiny
have no residual, so their app curve is the scored one.

Cost of leaving it out, curve LogLoss, app curve vs the scored curve (paired user bootstrap, 2,000 draws):

| Model | Set, format | Users | Scored (with residual) | App (without) | Cost | 95% CI |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-11-28 Big two-head (SM91s2) | 732 set, F6 (shipped) | 718 | 0.299325 | 0.300025 | +0.234% | [+0.152, +0.341] |
| next Big two-head (SM187) | 732 set, F6 (shipped) | 718 | 0.299253 | 0.299957 | +0.235% | [+0.153, +0.345] |
| 2026-11-28 Big two-head (SM91s2) | decisive 765 users, REF | 765 | 0.309249 | 0.309705 | +0.147% | [+0.089, +0.207] |
| next Big two-head (SM187) | decisive 765 users, REF | 765 | 0.309153 | 0.309621 | +0.151% | [+0.091, +0.214] |

- Source: the committed scorer rows already carry both values (`curve_log_loss` with the residual,
  `curve_raw_log_loss` without), over all curve labels of each user; no new GPU scoring. At REF the 732-set cost is
  the same (+0.237% / +0.245%). About 71% of users lose.
- Benchmark subset (the reviews behind the published curve numbers), CPU check on 50 random 732-set users with at
  most 120,000 reviews (1.1M benchmark reviews), scorer unedited with the residual set to 0: +0.218% [+0.067, +0.397]
  for the 2026-11-28 Big model, +0.213% [+0.069, +0.381] for the new one; the same users over all labels give
  +0.224% / +0.219%, so the all-label figures above stand for the benchmark too. Checks: the patched rows' all-label
  curve equals the GPU rows' `curve_raw_log_loss` within 3.3e-5 and their instant LogLoss is unchanged (1.5e-5).
- Consequence: in the app the Big curve is about 0.15% to 0.24% worse than published, and the new Big model's gain
  over the old one stays (-0.022% [-0.057, +0.013] with both curves without the residual). Without the residual the
  Big curve is no better than the Small two-head curve over all labels (new models, F6: Small vs Big app +0.057%
  [-0.093, +0.199]), so most of Big's curve advantage over Small in the app is the residual it leaves out.
- **Recommendation: fix it in the app (needs the user's OK; it changes the released Big curve too).** The fix is
  small: in `predict_curve`, for models whose `architecture.json` has `ahead_residual: true` (the Big two-head models),
  add `1e-5 + (1 - 2e-5) * lerp(ahead_logits, t)` to the curve's logit, with the training code's 128 log-spaced points
  (`point_spread` 18.5, `max_e` 21.0, elapsed time clamped to at least 1 s). The logits are already computed and
  cached, so there is no extra model work, no state or cache format change and no rebuild. About 30 lines plus tests:
  the existing reference vectors already contain the residual curve (they would become an exact parity test), the
  test `predict_curve_ignores_ahead_logits_and_is_monotonic` must change, and the interval and grade-order code must
  be checked with a curve that can rise slightly (the interval search takes the first crossing on a grid and grade
  order goes through PAVA, so both should already cope). Measurement scripts: `rc-next-family/work/ahead/`.

## State building speed

### Session-input defaults on macOS (2026-12-12)

The same session-input pairs ran on the engine before the rebuild optimizations
(`fa5418b45`) and after them (`433944183`). A third run used the November pairs
on the optimized engine. The table shows medians of three fresh processes
per combination, rotating the order each round.

| Size | Session models before → after | Peak RSS before → after | November models on optimized engine |
| --- | ---: | ---: | ---: |
| Tiny | 3.37 → 2.73 s (−19.1%) | 710 → 485 MiB | 2.85 s |
| Small | 5.58 → 4.70 s (−15.9%) | 850 → 555 MiB | 4.48 s |
| Big | 16.76 → 13.98 s (−16.6%) | 2,254 → 823 MiB | 13.87 s |

The native rebuild includes history preparation, state replay and checkpoint
writes. Peak RSS covers the whole test process through scoring and restoring
the cache. Python and the UI are excluded. Small took 4.9% longer than the
November pair on the optimized engine. Across all three sizes, the optimized
rebuild finished faster in all nine comparisons with the same session models.

On an Apple M1 Max with 64 GiB of RAM, `just rwkv-app-speed-native` used a
copy of a 228,745-review collection, `ANKI_SPEED_PRECISION=compact_lowrank`, 10 Rayon threads,
16,384 reviews per batch and `ANKI_SPEED_OPS=build,score,load`. Both versions
received the original show times during replay and a fixed query timestamp
for 13,986 cards. The earlier harness needed the show times passed through
to its replay inputs. For each size, the two checkpoint segments and four
state chunks matched byte for byte before and after optimization, and the
score checksums matched across all runs with the same models. Repeating the
optimized run with 2,048 reviews per batch also yielded identical checkpoint
contents and score checksums for all three pairs.

A separate `load,score` run restored each saved cache, then scored the same
13,986 cards. The table shows medians of seven repetitions after one warm-up
for each operation. On the optimized engine the largest scoring difference
between generations was 11.8 ms for Small. These short timings vary with load.

| Size | Session models, cache load before → after | Session models, scoring before → after | November models, optimized scoring |
| --- | ---: | ---: | ---: |
| Tiny | 199.0 → 202.4 ms | 147.7 → 141.5 ms | 137.9 ms |
| Small | 220.0 → 221.3 ms | 141.9 → 154.5 ms | 142.7 ms |
| Big | 441.4 → 439.9 ms | 648.6 → 655.5 ms | 654.7 ms |

### Original candidates on Windows (2026-12-03)

Benchmark `rwkv_model_size_benchmark` (ignored test, release build, Windows, 16 logical CPUs, 2026-12-03 23:57 to
12-04 00:31, with SM199's GPU job and its CPU workers running beside it; runtimes interleaved, warm-up run dropped).
Synthetic history: 20,000 cards on 10,000 notes, 24 rounds = 480,000 answers (4 rayon threads, 3 samples) and
32,000 answers (1 thread, 5 samples); profile default state format (Big and Small `w8+lr2.16.4q6x8`, Tiny
`w8+lr2.16.4q8x8`). "Pair" is what each size runs by default: the two-head model and the Instant-Only model on
every answer. Reviews per second, release (2026-11-28 models) -> next family:

| Model | 4 threads, 480k answers | 1 thread, 32k answers |
| --- | --- | --- |
| Big pair | 7,484 -> 7,416 | 2,741 -> 2,690 |
| Big Instant-Only | 14,710 -> 15,304 | 5,500 -> 5,684 |
| Small pair | 29,552 -> 29,117 | 10,544 -> 10,179 |
| Small Instant-Only | 52,271 -> 49,480 | 20,109 -> 20,944 |
| Tiny pair | 51,119 -> 51,103 | 19,531 -> 18,905 |
| Tiny Instant-Only | 84,662 -> 89,909 | 38,725 -> 40,362 |

- The next pairs run at -3.5% to 0% of the release pairs, the Instant-Only models alone at -5.3% to +6.2%, in both
  directions: inside the run-to-run spread (the slowest and fastest sample of one runtime differ by 3% to 39%). The
  rule was to optimise only if a next runtime is more than 10% slower; none is, so nothing was optimised.
- The session inputs themselves (next pair with show times vs the same pair without them, `-noshow`) cost 0% to 2%
  at 1 thread (Big 1.8%, Small 1.8%, Tiny 0%) and nothing measurable at 4 threads.
- State size per card and note is unchanged (Big pair 11,174 bytes, Small 3,546, Tiny 3,002 at 480k answers).
- Peak working set of the benchmark process: 3.1 GB (480k answers, 4 threads, all 15 runtimes loaded), 1.3 GB
  (32k answers, 1 thread).

Rebuild time of the next pair (all states from the full history), from these rates; the replay is linear in the
number of answers. The 1-thread rates come from the small 32k history, whose states stay in cache, so the 1-thread
times for large collections are a lower bound.

| Size | 100k reviews, 1 / 4 threads | 1M reviews, 1 / 4 threads | 3M reviews, 1 / 4 threads |
| --- | --- | --- | --- |
| Big | 37 s / 13 s | 6.2 min / 2.2 min | 18.6 min / 6.7 min |
| Small | 10 s / 3 s | 1.6 min / 34 s | 4.9 min / 1.7 min |
| Tiny | 5 s / 2 s | 53 s / 20 s | 2.6 min / 59 s |

Native history builder (`rwkv_history_builder_bench`, ignored test, 1M synthetic reviews on 20,000 cards, release
build, 3 samples): 0.65 us per review to build the rows (with the show times), 0.06 us per review to encode the
response proto, 48.6 bytes per review on the wire.

## Moving the state rebuild from Python to Rust: proposal (not done)

Today a rebuild crosses the bridge per review: Rust builds the history rows and sends them to Python as one proto
(`RwkvHistoricalReviewInputs`); Python decodes them, keeps the review ids, packs version-3 rows and sends them back in
16,384-row chunks (`warm_up_reviews_packed`); the optional per-review prediction recorder (Build Cache, calibration)
calls back into Python and SQLite; Rust writes the snapshot itself. The show time is already computed in Rust.

Measured (emulation with protobuf 7.36 upb and the exact packing code, `rc-next-family/bench/pyoverhead/`): Python
spends about 0.8 us per replayed review (0.09 us decode, 0.10 us review id list, 0.59 us packing, of which 0.04 us
is the show time), and holds about 252 bytes per review while the replay runs (62 MiB serialized, 139 MiB parsed and
39 MiB of ids per 1M reviews).

- **Speed:** the engine spends 20 us (Tiny pair, 4 threads) to 372 us (Big pair, 1 thread) per review. A rebuild in
  Rust would save the 0.8 us of Python plus the 0.06 us proto encode, so it is at most about 0.2% (Big) to 4% (Tiny,
  4 threads) faster. Not worth doing for speed.
- **Memory:** the real gain is the transient Python memory: about 0.7 GB at 3M reviews (plus the 146 MB proto on the
  Rust side), freed when the replay ends.
- **Shape:** one runtime method that runs the history builder and feeds the engine in Rust chunks, returning only
  the review ids and metadata Python needs. Large change: checkpoints, progress, cancellation, the calibration
  recorder and the Python fallback builder all live in Python today and would move or need a Rust path.
- **Recommendation:** keep it a proposal; worth doing only if the memory peak on 3M+ review collections becomes a
  user-visible problem.
