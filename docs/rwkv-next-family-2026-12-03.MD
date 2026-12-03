# RWKV next family: session-input models in the fork (branch `next-family`, 2026-12-03)

The six next-family candidates (anki-rwkv decisions D-1203-03 and D-1203-05) run in the fork. They are bundled and
loadable by key, and `ANKI_RWKV_NEXT_FAMILY=1` runs each size on them; the default sizes still run the 2026-11-28
models. No release build, tag or package was made.

| Size | Two-head model (key, master sha256) | Instant-Only model (key, master sha256) |
| --- | --- | --- |
| Big | Big cool-down with session inputs (SM187) (`sm187`, `88d28830`) | Big Instant-Only with session inputs (SM188) (`sm188`, `2f8d94ea`) |
| Small | Small two-head with session inputs (SM185) + one extra pass (`sm195th`, `73eebab2`) | Small Instant-Only with session inputs (SM185) + one extra pass (`sm197sio`, `d4cdf423`) |
| Tiny | six-layer Tiny two-head with session inputs (SM183) + one extra pass (`sm197tth`, `aac37db7`) | six-layer Tiny Instant-Only with session inputs (SM183) + one extra pass (`sm189tio`, `e0816e5a`) |

Same architectures, layer plans, state sizes and state formats as the 2026-11-28 models of the same size; each takes
98 inputs (the six session inputs of [the session-input builder](rwkv-session-inputs-2026-11-30.MD) at 24..29).
`ModelKind::session_inputs()` is true for these keys only. Not yet available for them: answer-time heads (none was
trained) and the Tiny instant ensemble (SM170 was fitted on the SM130 pair; the next Tiny pair shows its
Instant-Only model alone).

## Show times end to end

- **History replay (state building, rebuilds, cache recovery):** the native history builder sends each row's show
  time, `review id - revlog time` (`RwkvHistoricalReviewInputsResponse.Review.show_millis`), the training data's
  definition. Python forwards it in packed rows version 3 (`ARWKVWU3`, `ARWKVPR3`: the version-2 row plus an i64 show
  time, presence bit 13; the bridge still reads version 2). The Python fallback builder and the state-cache delta
  records derive the same value (`review id - duration`); the delta format and the history hash are unchanged.
- **Live inputs** (the reviewer's current card and answer, queue and stats scoring, after-review queries, answer
  times): the bridge fills a missing show time with the current time for a query and with the current time minus
  the duration for an answer (`pylib/rsbridge/lib.rs` `fill_live_show_times`). Replay, historical comparisons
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

The Big models' ahead-logit residual: the runtime's curve leaves it out (as for the 2026-11-28 Big model); the
reference and the scorer include it, and on real users the curves then differ by up to 0.48. Its LogLoss cost is not
measured.

## State building speed

SPEED: see the benchmark section of the RC package.
