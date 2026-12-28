# RWKV Review Scheduler

For the offline comparison of missing whole-card histories versus holes within
histories, see [History Omission Accuracy Benchmark](rwkv-history-ablation.MD).

The RWKV review scheduler is a desktop-only review-time scheduler. In Deck
Options, **Scheduler → Review scheduler** selects FSRS-6, FSRS-7, RWKV-Curve,
or RWKV-Instant for the preset. Curve uses RWKV-Curve answer intervals and stores
RWKV-Curve S90 values. Instant selects review cards independently of their
scheduled due dates.

With Instant selected, **Fallback : Due-Date Calculator** chooses FSRS-6,
FSRS-7, or RWKV-Curve to write intervals and due dates for mobile sync and
statistics. The selectors offer only current models. Existing FSRS-4.5 and FSRS-5 choices
remain saved until a current model is explicitly selected.
Choosing Instant keeps the preset's previous interval model as its initial
companion. In **Review scheduler**, selecting an FSRS model disables both
RWKV overrides; selecting Curve disables Instant. These controls reuse the
existing FSRS version and RWKV boolean fields without a new storage format or
clearing model parameters. They replace the separate Curve and Instant enable
switches.

**Machine Learning Based scheduling** remains a visible, collection-wide switch.
Selecting either model selector enables it, so an FSRS due-date choice uses the
native FSRS scheduler. Turning it off retains Anki's existing global SM2 behavior
for native interval scheduling; RWKV settings remain independent. The model
selectors change the current preset, not the models selected on other presets.

When Curve writes due dates, Deck Options shows desired retention and RWKV
controls while hiding the FSRS-only interval preview and optimization controls.
Scheduler keeps the global switch, model selectors, and shared desired retention.
FSRS previews, optimization, and advanced settings appear in a separate FSRS card
styled like the RWKV card. Instant with an FSRS fallback shows both model cards;
the review scheduler's card comes first and its fallback follows. Instant with
a Curve fallback shows only the RWKV card, with Instant before Curve. Ordering
uses the selected models and keeps the existing components mounted, preserving
editing state and the initial desired-retention baseline.
Synced RWKV-Curve due dates can guide the next mobile session, but mobile
clients do not load the RWKV backend and continue to schedule answers with
FSRS/SM2. Choosing a model affects future answers; use the existing explicit
reschedule controls to update stored due dates for cards already scheduled.

RWKV-Curve keeps answer intervals and S90 values fractional while evaluating
the predicted curve. Curve crossings are refined on the curve itself rather
than treated as straight lines between search points. Interval extraction starts
at one second, the earliest supported model evaluation. If recall is already at
or below the target there, Curve returns a one-second candidate for answer
intervals and S90 instead of the former one-minute fallback. Live answer
scheduling uses the same rule as FSRS-7. When **Allow same day review for
(re)learning steps** is enabled, generated intervals under 12 hours can use
the learning queues. With queue skipping enabled, generated intervals under
one day use timed reviews. Day-based intervals use normal whole-day fuzz and
answer-button ordering.
Preview-only filtered answers do not apply Curve's predicted S90 to the card's
stored memory state.

**Allow same day review for (re)learning steps** defaults to on. **Skip
learning and relearning queues with FSRS/RWKV** defaults to off. Enabling it
schedules preset steps and short model intervals in Review. A configured
`10m` step makes the card due in ten minutes, even across rollover. The card
continues through its preset steps and uses Review ordering and limits.
Older clients can use the saved whole-day due date.
When no preset steps remain, RWKV-Instant scores a learning or relearning card
in its home deck's Review queue even if its saved step duration is missing.
It appears in RWKV Stats and Browser searches and becomes eligible for review
when its recall estimate reaches the deck's target.

## RWKV → Setup

After startup sync, the desktop dashboard opens Setup once per local profile when no preset uses Instant or Curve. Safe mode and backup restoration skip the prompt. Opening Setup records the local profile flag `rwkvSetupSeen`. Opening the guide alone leaves scheduling unchanged. To return later, click **RWKV → Setup**. When RWKV is disabled, the dashboard also offers **Open Setup**.

Setup initially selects all presets used by decks. **Show presets without decks** reveals unused presets in the menu and limits table and switches **All presets in use** to **All presets**. Uncheck it to limit group changes to presets in use. An individual preset stays selected while it remains visible. Collection settings and Anki preferences always apply across the collection.

Check **Show only settings diverging from their recommended values** to focus on what remains to review. A row stays visible if any selected preset differs. Optional suggestions expand automatically. Daily limits appear when a preset has a different suggestion based on its history. Personal choices without a recommendation, such as desired retention, are hidden unless you have an unsaved edit. The filter keeps your preset selection and stays on until you clear it or close the dashboard. Clear it to see matching rows and **Restore original settings** at the bottom. You can still undo the last change while filtering.

**Mixed** means the selected presets have different saved values. Expand **Affected presets** on a recommendation to see which presets would change and their current values. For repeat spacing, retention and optional settings, expand **Current values by preset**. Mixed numeric fields stay blank until you enter a common value.

**Set**, **Apply suggestion** and **Apply recommended deck settings** save immediately. Each suggestion changes the limits only. The recommended deck settings select Instant, keep the existing due-date calculator, sort by ascending retrievability, clear learning and relearning steps and enable precomputation. Presets with both repeat guards at zero get a 60-second gap. Machine learning, skipping learning queues and allowing same-day steps apply to the entire collection. The guide identifies which other presets will switch from SM-2 to FSRS when machine learning turns on. Learn ahead and answer interval display are separate Preferences actions.

**Minimum spacing between repeats** groups two controls. For example, with **3 other reviews** and **90 seconds**, RWKV normally waits for both conditions before repeating the card. Set either value to zero to disable that minimum.

Daily limits, desired retention, optional settings and existing nonzero spacing remain personal choices. The suggested maximum is the nearest-rank 90th percentile of graded answers per active study day over the last 60 complete scheduler days, capped at 9999. Each answer counts, including repeats. Cards are grouped by their current home preset, including cards in filtered decks. Half the suggested maximum, rounded up, is the suggested minimum. A preset without history gets no suggestion.

For a shared preset, the calculation combines answers across its decks. Each deck inherits the full suggested limits unless overridden. Studying those decks separately can therefore give you more reviews than the suggested maximum for one deck. Saving preserves active deck and today overrides without reactivating expired ones. Expand **Decks with their own maximum** to see each override, including today-only limits.

**Show limits by preset** compares the current and suggested maximum and minimum side by side. A check mark means both limits already match. An arrow marks a proposed change. Select a preset name to edit it. For a group, **Set** applies one pair to every selected preset. **Apply each preset’s suggestion** shows how many would change and leaves presets without history alone.

Unsaved fields are marked beside **Set** and in the footer. **Discard edit** reloads the saved value. Drafts are kept by preset until you close the dashboard.

Blue hints explain optional settings. For example, approximate updates can reduce the time spent updating large queues when precomputation is enabled. These options stay separate from the recommended settings button.

Hover over **Revert** to preview the original value or see how many presets a partial revert affects. Clicking it restores the value from before the first Setup edit to that row, even after several saves or a restart. Maximum and minimum limits form one row, as do the two repeat guards. After applying recommendations to all presets, select one preset to revert a single row there or choose **All presets** to restore each preset’s own values. Collection settings and preferences remain shared. Setup lists settings changed elsewhere and excludes them from Restore. If you edit one of those rows in Setup again, Revert brings back the value you chose outside Setup.

**Restore original settings** restores all available rows for the selected presets in one action. Shared settings are included by default for **All presets in use**, **All presets** or a single-preset collection. Clear the checkbox to keep the current shared settings. For one preset among several, check the list of shared settings and opt in if you also want to restore them. Machine learning stays enabled while another preset uses RWKV. Reverting just the scheduler may leave FSRS enabled. Once no preset uses RWKV, **Turn off machine learning (SM-2)** restores only the scheduler if Setup enabled machine learning. Use **Restore original settings** to bring back the other settings, including learning steps and sort order.

**Undo last change** undoes the most recent Setup action as a whole. After a revert or a full restore, use **Undo revert** or **Undo restore**. These controls use the local profile’s `collection.rwkv-setup-undo.json` and leave review history intact.

## Bundled RWKV Models

The bundled weights under `qt/aqt/rwkv_inference/` are not covered by the
code's license: see [WEIGHTS-NOTICE.md](../qt/aqt/rwkv_inference/WEIGHTS-NOTICE.md)
(the training data's research terms, open upstream question
srs-benchmark#353). The wheel ships the weights from `aqt/rwkv_inference/` only,
and `qt/hatch_build.py` puts a copy of the notice into every model folder there,
so a copy sits beside every shipped weights file. Only what the app loads is
shipped: the int8 variants, the PyTorch checkpoint and code, and the JSON
descriptions stay in the source tree (the `exclude` list in
`qt/pyproject.toml`).

Deck Options → RWKV → **Advanced** offers three model sizes for the entire
local profile (since 2026-11-11, replacing the **Use Smaller Model** switch):

Build 126 restores the November models used in build 124 while we investigate
unexpected RWKV-Instant due counts in build 125. The [session-input models](rwkv-next-family-2026-12-03.MD)
remain loadable by key. No size selects them, and the former
`ANKI_RWKV_NEXT_FAMILY` environment variable is still ignored.
Run the [due-count stability check](rwkv-due-stability.MD) on candidate models
before selecting them for a size.
The profile keeps its saved size and one-model choice. The replay key includes
the active model keys, so switching from build 125's models rebuilds RWKV
state once from retained reviews. The state format is unchanged.

Live recall predictions use the question timer's start. Time spent thinking
or reading the answer does not count as a break between cards. Answered
reviews use the answer timestamp minus the logged duration, matching history
replay even when the deck caps the duration. Previously saved predictions
keep their original values.

| Size | Profile value | Two-head model | Instant-Only model |
| --- | --- | --- | --- |
| Big | `legacy` | `legacy` | `sm99` |
| Small (default) | `sm72e25` | `sm118` | `sm242io` |
| Tiny | `tiny` | `sm130th` | `sm243io` |

`runtime_models()` in `qt/aqt/rwkv_model.py` selects models from the same size
according to the profile's presets. Using RWKV-Curve as Instant's due-date
fallback counts as using Curve.

- With both schedulers, the two-head model supplies the curve, intervals,
  S90 and Curve workload simulation. Big and Small use their Instant-Only
  model for instant recall and button probabilities. Tiny combines the
  logits from the Instant-Only model (0.74) and the two-head model (0.26).
  Tiny's Instant workload forecast uses the Instant-Only model for recall.
  Mixed forecasts also use the two-head model for Curve intervals.
- With **Use one model for RWKV** enabled, both schedulers share the
  two-head model. The switch has no effect with just one scheduler.
- Instant alone uses the Instant-Only model and falls back to FSRS for due
  dates and memory states. Curve alone, or neither scheduler, selects the
  two-head model.

**State format.** The default `compact_lowrank` format stores each card and
note head at rank 1 after the first answer, rank 2 until the 16th answer and
rank 4 from then on. It uses 6-bit factors for Big and Small, 8-bit factors
for Tiny and 8-bit shift vectors for all sizes. Mean bytes per card and per
note over benchmark answer counts for one model are 2,128 / 1,449 for Big,
707 / 402 for Small and 462 / 470 for Tiny. See the [low-rank study](rwkv-lowrank-state-2026-11-23.MD)
for the earlier 8-bit factors and the [November comparison](rwkv-rc-state-format-2026-11-21.MD)
for the previous row format.

**Answer time in every size.** Each model has its own answer-time head
with 1,306 inputs for Big, 474 for Small and 346 for Tiny. A pair uses the
Instant-Only model's head. A model running alone uses its own head. The
estimate covers the time from showing the question to pressing a grade,
including reading the back, capped at the preset's maximum answer seconds.
Card Info's “recall within S s” means a Hard, Good or Easy grade within
that time. Only the first review of a card lacks an estimate.

Previous models remain bundled and loadable by key. In particular, the
runtime key `legacy` identifies the November Big two-head model, whereas
the *profile value* `legacy` selects the current Big size. The profile value
`sm63` still loads the older `sm72e25` weights. Only the models required by
the current choice and their states are loaded.

Each size is a selectable card showing estimated model-state RAM and disk use,
state per card and note, and separately labeled Curve and Instant Factory
LogLoss relative to Big. The LogLoss and replay-time comparisons use the
November 2026 models as a reference. The state estimates use the profile's current card and note
counts, the saved state precision, and the schedulers used by its presets,
including unsaved changes in Deck Options. They add the serialized card and
note states separately; two-model layouts include both states and their pair
headers. They estimate model state for every card and note, not total Anki
memory or disk use: shared states, weights, cache overhead and other allocations
are excluded, and cards without model state can make actual use lower. The
one-model switch updates the estimates, while unavailable Curve or Instant
values are marked as not used. SM40, SM36, SM55, SM56 and the three SM72
cool-downs are not offered and show as Small (they switch to Small on save). A
profile that holds the show-time retrain (SM92) sees it as a fourth, preserved
choice until it picks a size. The expandable explanation retains the upstream
[Model Factory results](https://jschoreels.github.io/anki-rwkv/factory.html)
and the matched five-model backup comparison in the SM56 report.

The [November replay benchmark](rwkv-lowrank-state-2026-11-23.MD#speed)
compares each layout with Big using four threads, 32,000 synthetic answers
and the low-rank format with 8-bit factors. For pairs it measured 72% less
replay time for Small and 84% less for Tiny. These measurements exclude
history loading and cache writes. Actual times depend on the computer,
review history, storage precision and model generation.

The profile key is `rwkvModel`, with `legacy`, `sm40`, `sm36`, `sm55`, `sm56`, `sm72`, `sm72e20`, `sm63`, `sm72e25`, `sm92` and `tiny` as
supported values (`RWKV_MODELS`; the three sizes are `RWKV_MODEL_SIZES`). Big and Small keep the values earlier
builds stored, so existing profiles keep their choice with no migration step; an earlier build reads `tiny` as
unknown and falls back to Small. Missing or unsupported values (including the model keys `sm57`, `sm98`, `sm99`, `sm101`, `sm106`, `sm113` and `sm115`,
which are never a profile value) resolve to `sm72e25` in existing and new profiles.
Opening Deck Options does not change a saved choice. On a successful ordinary
Deck Options save, older `sm40`, `sm36`, `sm55`, `sm56`, `sm72`, `sm72e20` and `sm63` choices switch to `sm72e25` (Small); `legacy`,
`sm72e25`, `tiny` and `sm92` are preserved. Until that save the older models keep running alone as before. The older models remain supported by the runtime. Profile
creation explicitly stores `sm72e25`. Neither model choice nor state precision is synced.
The model control has moved from Preferences into Advanced in the RWKV card.
Storage precision is hidden and keeps its saved value. Use Save to keep model
changes; closing and discarding leaves both profile keys unchanged.
The desktop attaches `rwkv_profile_settings` and read-only collection counts to
the Deck Options response, and sends the profile settings in the save request.
It updates the existing profile keys only after the configuration save succeeds.
The counts are not sent on save or persisted. Failed saves and parameter-only
optimization do not apply these choices.
No collection configuration or synced state is added.

**Build Cache**, **Prepare Calibration Data** and **Reschedule Cards with
RWKV-Curve Intervals** each submit the edited deck settings and the requested
action together. The desktop acknowledges submission with HTTP 202. It starts
the action for the original collection only after the deck settings and profile
choices have both been saved. A rejected or cancelled deck save leaves the draft
and the one-time subdeck choice in the dialog. If only the profile write fails,
Anki reports which settings were saved, reloads the committed deck settings
and keeps the unsaved profile selections for another attempt. The action does
not start in either case.

Saving a model size or the one-model setting applies the choice in the open
profile. If the effective runtime models change, Anki prompts to build state
only or build state with calibration data. **Cancel** leaves RWKV state
unavailable until the user builds it, for example with **Build Cache**; this
does not require a profile reopen. If the effective models are unchanged, Anki keeps the existing state
without prompting. Switching models reconstructs state from canonical retained
review history and does not rewrite collection data or existing scheduling dates.

### Previous model generations

The following sections document earlier releases. See the [current size
mapping](#bundled-rwkv-models) for the active defaults.

The original Legacy (Big) weights are `qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin`. Since
2026-11-11 the file holds the show-time big model (SM91s2): the big model (1 leak-free
epoch) trained one more epoch on show-time intervals (the time since the card's
previous answer up to the moment the card is shown, the time RWKV-Instant gives the
model), same architecture, format and leak-free input rule. On show-time inputs
(722 users of the 732-user set, leak-free scoring, w8+s8, % of the big model (1
leak-free epoch)'s show-time LogLoss, paired user bootstrap 95% CI) it scores Curve
0.299415 against 0.29958 (−0.06% [−0.12, +0.01], a tie) and Instant 0.276183 against
0.277157 (−0.35% [−0.46, −0.27]). On normal inputs it is slightly worse (Curve
+0.12%, Instant +0.10%), but the fork gives show-time inputs. The file name and
profile key stay; the hash changed, so Big profiles rebuild their state once. See
the [Big on the show-time big model report](rwkv-sm107-2026-11-11.MD).

As in build 124, Big runs the show-time instant-only big model (SM99) for
RWKV-Instant: alone when no preset uses RWKV-Curve, or beside SM91s2 when both
schedulers are in use. With both, the one-model opt-out runs SM91s2 alone;
RWKV-Curve alone also uses SM91s2. At the default state precision, one Big model
stores 19,554 B per card and note and the pair stores 39,146 B. SM99's curve is
untrained, and an Instant-only profile uses the FSRS fallback for due dates and
memory states. Changing the active layout rebuilds its state from retained review
history. See the [Big pair integration report](rwkv-sm109-2026-11-12.MD) for the
weights, accuracy, state layouts and verification.

From 2026-11-10 to 2026-11-11 the file held the big model (1 leak-free epoch): the original big model
(fork RWKV) trained one more epoch on leak-free inputs, same architecture and format,
with the leak-free input rule below. On 722 users of the 732-user set (leak-free
scoring, w8+s8; % of the big model (1 leak-free epoch)'s normal-input LogLoss of the
same head) it scores Curve 0.29897 against 0.29966 for the original (−0.23%), Instant
0.27576 against 0.27620 (−0.16%), and Instant on show-time inputs 0.277157 against
0.277559 (−0.15%). The weights file's hash is part of the state cache key, so Legacy
profiles rebuild their state once. See the [leak-free big model integration
report](rwkv-big-leakfree-2026-11-10.MD).
SM40 weights are `qt/aqt/rwkv_inference/sm40v2/weights.f32.bin`; the adjacent
architecture and manifest record the exact upstream export. Weight computation
remains f32 and storage precision defaults to INT4 cards and INT8 notes. SM36, SM55,
SM56, SM72, SM72 (cool-down from epoch 20), SM72 (cool-down from epoch 25) and SM92 weights and metadata are under `qt/aqt/rwkv_inference/sm36/`,
`qt/aqt/rwkv_inference/sm55/`, `qt/aqt/rwkv_inference/sm56/`,
`qt/aqt/rwkv_inference/sm72/`, `qt/aqt/rwkv_inference/sm72e20/`, `qt/aqt/rwkv_inference/sm72e25/` and `qt/aqt/rwkv_inference/sm92/`. Their architecture exports describe SM40's
architecture; the SM72 and SM92 `architecture.json` files are byte-identical to the SM56 release
export and are kept unformatted, so every file matches its release manifest. SM55 retains Muon and extends the final decay from 5,000 training users
to 8,000. SM56 also trains its ten base epochs on all 8,000 users before the
8,000-user Muon decay; these checkpoints change weights without changing feature construction,
recurrent equations, curve evaluation or state encoding. The
[SM36 integration report](rwkv-sm36-2026-10-22.MD),
[SM55 integration report](rwkv-sm55-2026-10-22.MD),
[SM56 integration report](rwkv-sm56-2026-10-24.MD) and
[SM72 integration report](rwkv-sm72-2026-10-28.MD),
[SM72 cool-down from epoch 20 integration report](rwkv-sm72e20-2026-10-29.MD) and
[SM72 cool-down from epoch 25 integration report](rwkv-sm72e25-2026-10-30.MD) and
[SM92 integration report](rwkv-sm92-2026-11-04.MD) record package provenance,
reference/native parity and the scope of the upstream quality evidence. The
[four-model backup comparison](rwkv-four-model-quality-2026-10-22.MD) scores all
four checkpoints on identical retained reviews with f32 compute weights and the
default mixed state precision. A custom
`ANKI_RWKV_MODEL_PATH` must match the selected architecture. The optional
`weights.int8.bin` container dequantizes once to f32; it reduces file size, not the
resident compute representation.

The native runtime compiles the shared `rslib/src/rwkv/engine.rs` source for both
fixed architectures and dispatches at its public operation boundary. Tensor loops
retain their model-specific constant dimensions. The small engine also runs the
smaller instant-only model (SM101): its weights have no `rwkv_modules.0.blocks.1.`
tensor, so the loaded model takes the tiny layer plan (`TINY_MODULE_LAYERS`
1/4/1/3/3 and `TINY_LAYER_STEPS`, the 13 small-model steps without card layer 1)
instead of the engine's; every width, head and kernel is the small model's, and only
the per-model step list differs (a `&'static` slice on the model instead of the
constant). `ModelKind` checks the card layers of the weights it loads (`sm101`: 1,
every other small key: 2) and refuses a mismatch. `rwkv-sm40` selects the primary
engine used by the offline benchmark API, and `--no-default-features` selects
Legacy for those comparisons; all bundled models are available at runtime in
either build. SM91s2, SM99, SM187 and SM188 share the big engine. The remaining
bundled models use the small architecture's specialization. Only two engines are compiled. The standard format/check targets also cover the
included engine source.

SM40, SM36, SM55, SM56, the three SM72 cool-downs, SM92, SM57 and SM98 have width 64, four 16-wide heads and card/deck/note/preset/user depths
2/4/1/3/3. Its 13 layer steps are interleaved, each stream carries its own
layer-zero value residual, and only four layers retain channel mixers. Its input
feature 22 is zeroed in every inference path. The feature builder's timing,
entity codes, canonical history and routing rules are unchanged. Its Curve head
is a mixture of three learned power curves and its Instant head remains a
four-rating classifier.

### Instant Model for RWKV-Instant: the Show-Time Instant-Only Model, Stage 2 (SM98)

With the small model, leak-free, cool-down from epoch 25 (SM63) selected, presets
using both schedulers run RWKV-Instant on the show-time instant-only model, stage 2
(SM98, folder `qt/aqt/rwkv_inference/sm98/`, model kind `sm98`, never a profile's
`rwkvModel` value) beside the small model (SM63). Since 2026-11-13, Instant alone
uses the Tiny Instant-Only model (SM101) instead. The
show-time instant-only model, stage 2 (SM98) is the release trained further with the
curve loss off and with show-time intervals (the interval runs up to the moment the
card is shown, which is what RWKV-Instant gives the model): the show-time
instant-only small model (SM96)'s epoch 31, four more instant-only epochs and the
release's one-epoch 32k Muon cool-down. Its curve head is untrained, so it never
serves a curve: beside it, the small model (SM63) keeps the curve recall, intervals,
S90, the workload simulation and the answer-time estimate. An instant-only model
alone does not compute those, and the presets' FSRS fallback gives the due dates,
intervals and memory states.

Upstream scoring on show-time inputs, 722 users of the 732-user held-out set,
w8+s8, leak-free, paired user bootstrap 95% CI; % of the big model (1 leak-free
epoch)'s normal-input instant LogLoss (0.275757), negative = better: the show-time
instant-only model, stage 2 (SM98) minus the show-time retrain of the release (SM92)
is −0.248% [−0.270, −0.228] (instant LogLoss 0.276191 against 0.276876), minus the
release (SM63) −0.554% [−0.657, −0.474] (against 0.277718), minus the show-time
instant-only small model (SM96, never bundled) −0.035% [−0.041, −0.029]. On the
1,500 validation users outside that set (1,487 scored), against the release (SM63):
−0.512% [−0.564, −0.469] of the release's own LogLoss. Source: anki-rwkv branch
`sm98`, `artifacts/small-model/sm98/sm98-result.md`.

Until 2026-11-13 (before the family wiring (SM114)) Small paired the default
small model (SM63) with SM98; since then Small pairs the show-time retrain (SM92)
with it, see the size table above.

With Small selected (see the size table above for Tiny and Big), the runtime models follow the presets'
schedulers and one Advanced opt-out, read at profile open. Since 2026-11-16 the
longer Small Instant-Only model (SM113) takes the Small Instant-Only model (SM98)'s
place in this table, and the answer time follows the rule above. A preset "uses
RWKV-Curve" when RWKV-Curve is its scheduler or RWKV-Instant's **Fallback : Due-Date
Calculator** (both set `rwkv_review_enabled`):

| Presets use | Opt-out | RWKV-Instant | RWKV-Curve, intervals, S90, answer time | Model states |
| --- | --- | --- | --- | --- |
| RWKV-Instant, no RWKV-Curve | ignored | the Small Instant-Only model (SM98), alone (`InstantOnly`; the Tiny Instant-Only model (SM101) in SM112) | none: FSRS fallback for due dates and memory states | one |
| both | off (default) | the show-time instant-only model, stage 2 (SM98) | the show-time retrain (SM92) (the small model (SM63) until SM114) | two |
| both | on | the show-time retrain of the release (SM92) | the show-time retrain of the release (SM92) | one |
| RWKV-Curve only, or neither | ignored | (none) | the show-time retrain (SM92) (the small model (SM63) until SM114) | one |

**RWKV-Instant without RWKV-Curve (the smart switch).** The size's Instant-Only
model (`sm99` for Big, `sm242io` for Small or `sm243io` for Tiny) gives
RWKV-Instant's recall and button probabilities
(queue order, minimum daily reviews, repeat spacing, Card Info's RWKV recall and
after-review rows, the stats and Browser RWKV recall), and the answer time from
its own head. It has no curve recall,
intervals or S90: scheduling keeps the FSRS states, nothing writes an
RWKV S90, Card Info shows FSRS stability and retrievability and omits the RWKV-Curve
S90 rows (and the answer-time rows without a head), RWKV-Curve searches and columns stay empty, and
**Reschedule with RWKV-Curve** changes no card. The RWKV workload simulation in Deck
Options is unavailable: the simulator shows "RWKV workload simulation needs
RWKV-Curve. Turn on RWKV-Curve in a preset (as its scheduler or as RWKV-Instant's
fallback) and save to simulate RWKV workload." (`rwkvWorkloadAvailable`, string
`deck-config-rwkv-workload-needs-curve`) with its Simulate button disabled, and the
backend refuses such a simulation with the same message before loading any state.
FSRS simulations are unchanged. Saving a preset that turns RWKV-Curve on drops this
instant-only runtime at once (`refresh_rwkv_runtime_models_after_preset_change`), so
the next use loads the pair (or the show-time retrain of the release (SM92) alone with the opt-out) and
rebuilds its state. Other preset scheduler changes still apply at the next profile
open; saving a model size or the opt-out applies that model choice immediately.

Since 2026-11-11 the opt-out runs the show-time retrain of the release (SM92) alone
(a full model: curve, intervals, S90 and answer time all come from it, so nothing is
missing in the UI) instead of the small model (SM63) alone, because show-time inputs
are the standard for all scoring. On 722 users of the 732-user held-out set, % of the
big model (1 leak-free epoch)'s LogLoss, SM92 minus SM63 is −0.019% [−0.092, +0.085]
on the curve (a tie) and −0.305% [−0.405, −0.232] on Instant (better). The state key
changes for these profiles (`model` `sm92`, no `instantModel`), so they rebuild their
state once. Since 2026-11-13 Tiny runs the Tiny two-head model (SM106) alone here
instead (see below).

The opt-out, **Use one model for RWKV**, is shown under Advanced whenever Big, Small
or Tiny is selected and is stored in the profile as `rwkvSingleModel` (default off, not
synced, saved with the model choice through `rwkv_profile_settings.single_model`).
It only matters when presets use both RWKV-Instant and RWKV-Curve, and its
description says so (the runtime follows every preset's scheduler, not just the
one being edited).
It replaces the opt-in toggle `rwkvSpecializedInstantModel`, whose values meant the
opposite: the old key is ignored and dropped at the next Deck Options save. With the
pair, the paired runtime keeps one state per model and per entity, replays every
answer on both, scores the queue with the show-time instant-only model, stage 2
(SM98) alone, and takes curve recall, intervals, S90 and answer times from the small
model (SM63). The replay key's `instantModel` is `sm98`, so the first open after the
update rebuilds the state from history once for every profile that now runs the
pair, and states of other pairs are never reused. The show-time instant-only model,
stage 2 (SM98) alone has its own replay key (`model` `sm98`, no `instantModel`), so a
profile that switches between the pair and the show-time instant-only model, stage 2 (SM98) alone rebuilds its state once, and a
pair's state never serves a single model or the other way round. The native paired
mode accepts a full release and a different instant model of the same architecture
and with the same leak-free input rule; small pairs require the small-model feature.
An instant-only model loaded alone always runs in an instant-only mode, never as a
full model. A profile whose model is the show-time retrain (SM92) or an older small model serves both schedulers
alone.

The show-time retrain (SM92, `RWKV_INSTANT_MODEL`, still a selectable profile model,
and the one-model opt-out's model with both schedulers) and the instant-only small model (SM57,
`RWKV_INSTANT_ONLY_MODEL`, normal inputs, unused by default) stay bundled; the
RWKV-Instant model is the one constant `RWKV_SPECIALIZED_INSTANT_MODEL` in
`qt/aqt/rwkv_model.py`. See the [show-time instant-only model, stage 2 (SM98)
integration report](rwkv-sm98-2026-11-10.MD) and the [instant model for RWKV-Instant
(SM93) integration report](rwkv-sm93-2026-11-07.MD) for the state layouts, tests and
the memory and CPU measurements (paired: about 2× state and answer-replay CPU, queue
scoring unchanged).

### Tiny: the Smaller Instant-Only Model (SM101)

Since 2026-11-11 the **Tiny** size runs RWKV-Instant on the smaller instant-only
model (SM101, folder `qt/aqt/rwkv_inference/sm101/`, model kind `sm101`, never a
profile's `rwkvModel` value) exactly where Small runs the show-time instant-only
model, stage 2 (SM98): alone when no preset uses RWKV-Curve, beside the small model
(SM63) when presets use both. The table above applies with SM101 in SM98's place;
RWKV-Curve, intervals, S90, the workload simulation and the answer-time estimate are
Small's. SM101 is SM98's epoch 35 cut to one card layer (the small architecture with
card depth 1, 311,786 parameters), three more instant-only epochs and the release's
one-epoch 32k Muon cool-down, all on show-time inputs; its curve head is untrained.
Its card state is one layer: at the default storage precision 2,622 B per card and
note instead of SM98's 3,530 B (int8: 3,134 B instead of 4,554 B). Upstream instant
LogLoss on show-time inputs (722 users of the 732-user set, % of the big model (1
leak-free epoch)'s normal-input instant LogLoss): SM101 minus SM98 +0.192% [+0.171,
+0.215], minus the show-time retrain (SM92) −0.057% [−0.079, −0.034]. The replay
keys of SM101 alone (`model` `sm101`) and of its pair (`instantModel` `sm101`) are
their own. See the [Big / Small / Tiny integration report](rwkv-sm101-2026-11-11.MD).

### Tiny's One Model and RWKV-Instant Alone (SM112)

Since 2026-11-13 (the user's decision of 2026-11-12):

- **Tiny with the one-model opt-out** runs the Tiny two-head model (SM106, folder
  `qt/aqt/rwkv_inference/sm106/`, model kind `sm106`, `RWKV_TINY_SINGLE_MODEL`) alone
  instead of the show-time retrain (SM92). The Tiny two-head model (SM106) is the
  show-time retrain (SM92)'s constant-LR epoch 26 cut to one card layer (the tiny plan
  of the Tiny Instant-Only model (SM101)), three more epochs with both heads and the
  release's one-epoch 32k Muon cool-down, all on show-time inputs: a full model (curve,
  intervals, S90, instant recall and buttons) without an answer-time head, so Card
  Info shows no RWKV answer-time rows there. Upstream (722 users of the 732-user set,
  show-time inputs, % of the big model (1 leak-free epoch)'s LogLoss): curve 0.300676,
  +0.37% [+0.18, +0.57]; instant 0.277369, +0.08% [−0.03, +0.16]; against the
  show-time retrain (SM92) curve +0.11% [+0.07, +0.14] and instant +0.18% [+0.16,
  +0.20]. State: 2,622 B per card and note at the default storage precision (the
  show-time retrain (SM92): 3,530 B).
- **RWKV-Instant without RWKV-Curve** runs the Tiny Instant-Only model (SM101) alone
  for Small too (`RWKV_INSTANT_ALONE_MODEL`), not the Small Instant-Only model (SM98);
  Big keeps the show-time instant-only big model (SM99) alone
  (`RWKV_CHOICE_INSTANT_ALONE_MODELS`). Small's pair stays the default small model
  (SM63) beside the Small Instant-Only model (SM98). Small and Tiny then run the same
  runtime, so switching between them keeps the state.

The replay key holds `model` (`sm101`, `sm106`), and the model cache key the weights'
SHA-256 (the Tiny Instant-Only model (SM101) and the Tiny two-head model (SM106) have
the same file size), so a Small RWKV-Instant-only state built on the Small
Instant-Only model (SM98) and a Tiny opt-out state built on the show-time retrain
(SM92) rebuild once from the review history. See the [report](rwkv-sm112-2026-11-13.MD).
The family wiring (SM114, below) replaced the size-crossing rule of the second
point: Small runs its own Small Instant-Only model (SM98) alone again.

### The RWKV Family Release in Every Size (SM114)

Since 2026-11-13 (the user's decision of 2026-11-13: the fork must run exactly the
models of the published family release, and a size never falls back to another
size's model), `runtime_models()` picks, for each size, only between the size's
two-head model and its Instant-Only model (`RWKV_SIZE_MODELS`):

| Size | Two-head model (RWKV-Curve, intervals, S90; both schedulers with the opt-out) | Instant-Only model (RWKV-Instant) |
| --- | --- | --- |
| Big (`legacy`) | the show-time big model (SM91s2), no answer-time head | the show-time instant-only big model (SM99) |
| Small (`sm72e25`) | the show-time retrain (SM92), with an answer-time head | the Small Instant-Only model (SM98) |
| Tiny (`tiny`) | the Tiny two-head model (SM106), no answer-time head | the Tiny Instant-Only model (SM101) |

Both schedulers by default run the pair, with the opt-out the two-head model alone;
RWKV-Instant without RWKV-Curve the Instant-Only model alone; RWKV-Curve only (or
neither) the two-head model alone. The removed constants `RWKV_INSTANT_ALONE_MODEL`,
`RWKV_CHOICE_INSTANT_ALONE_MODELS`, `RWKV_CHOICE_CURVE_MODELS`,
`RWKV_CHOICE_INSTANT_MODELS` and `RWKV_CHOICE_SINGLE_MODELS` held the cross-size
rules. A custom checkpoint (`ANKI_RWKV_MODEL_PATH`) replaces the size's two-head
model, so under Tiny it must have Tiny's one card layer. Show-time curve LogLoss on
722 users of the 732-user set (w8+s8, lower is better): the default small model (SM63)
0.300414, the show-time retrain (SM92) 0.300356, the Tiny two-head model (SM106)
0.300676; the instant models are unchanged. State per card and note at the default
precision: Small 3,530 B with RWKV-Instant alone (2,622 B in SM112, which ran SM101
there) and 7,098 B with both; Tiny 2,622 B and 5,282 B (6,190 B in SM112, with SM63
on the curve).

Eight of the 18 size × scheduler × opt-out combinations changed and rebuild their
state once (their replay key and model hash differ): Small with RWKV-Instant alone
(with and without the opt-out, SM101 → SM98), Small with both (SM63 + SM98 → SM92 +
SM98), Small with RWKV-Curve only or neither (SM63 → SM92), Tiny with both (SM63 +
SM101 → SM106 + SM101), Tiny with RWKV-Curve only or neither (SM63 → SM106). Big,
Small's and Tiny's opt-out with both schedulers and Tiny with RWKV-Instant alone keep
their state. See the [report](rwkv-sm114-2026-11-13.MD).

### The 2026-11 Release Candidate: SM118 and the Six-Layer Tiny (SM130)

Branch `rc-2026-11` ([report](rwkv-rc-2026-11.MD)) changes two sizes' models:

| Size | Two-head model | Instant-Only model |
| --- | --- | --- |
| Big (`legacy`) | the show-time big model (SM91s2), unchanged | the show-time instant-only big model (SM99), unchanged |
| Small (`sm72e25`) | the show-time two-head cool-down for Small (SM118) (`sm118`, small plan, SM119 head), in place of the show-time retrain (SM92) | the longer Small Instant-Only model (SM113), unchanged |
| Tiny (`tiny`) | the six-layer Tiny two-head model (SM130) (`sm130th`, SM138 head), in place of the Tiny two-head model (SM106) | the six-layer Tiny Instant-Only model (SM130) (`sm130io`, SM138 head), in place of the longer cool-down for Tiny (SM115) |

**The six-layer plan.** The six-layer Tiny (arch `w64-c1-d2p1u1`, 185,057
parameters instead of 311,786) keeps Tiny's one card layer and one note layer and
cuts the deck, preset and user streams to 2 / 1 / 1 layers: 6 sequential layer steps
instead of 12, `(0,0) (1,0) (2,0) (3,0) (4,0) (1,1)`, an exact subsequence of Tiny's
schedule, with the same channel mixers (card 0, deck 0, note 0). The small engine
has three layer plans (`SMALL_LAYER_PLANS` in `rslib/src/rwkv/architecture.rs`: the
engine's, the tiny plan and the six-layer plan) and picks the one whose layer
counts the weights hold; every other dimension is compiled in as before. Each small
model key names its layer counts (`ModelKind::module_layers`), and weights with other
counts are refused for that key, so `sm106` weights never load as `sm130th` and the
reverse. The answer-time head's width follows the plan (474 inputs for four layer
rounds, 346 for the six-layer plan's two). Card and note state per card and note are
Tiny's; the int8 weights file is 238,585 B instead of 409,483 B.

**Accuracy** (722 users of the 732 set, show-time inputs, w8+s8; % = 100 x (new /
reference - 1), 95% CI from 2,000 paired user bootstraps): the six-layer Tiny
two-head model (SM130) vs Small's two-head model (SM118): curve +0.467% [+0.398,
+0.546], instant +0.524% [+0.484, +0.567]; the six-layer Tiny Instant-Only model
(SM130) vs the longer Small Instant-Only model (SM113): +0.564% [+0.522, +0.607]; all
within the user's +1% budget for Tiny. Against Big's models (the Deck Options
estimates): Small curve +0.20%, instant +0.01% (shared +0.15%); Tiny curve +0.67%,
instant +0.58% (shared +0.68%). SM118 vs SM92: curve -0.113% [-0.176, -0.062],
instant -0.100% [-0.110, -0.091]. Every Small and Tiny combination of size,
schedulers and opt-out rebuilds its state once (new model keys); Big's keep theirs.

### Answer-Time Heads and the Longer Instant-Only Models (2026-11-16)

Since 2026-11-16 ([report](rwkv-time-heads-2026-11-16.MD)) the table of the
family wiring above reads:

| Size | Two-head model | Instant-Only model |
| --- | --- | --- |
| Big (`legacy`) | the show-time big model (SM91s2), with an answer-time head (`RWKV_trained_on_5000_10000.time_head.f32.bin`) | the show-time instant-only big model (SM99), with an answer-time head |
| Small (`sm72e25`) | the show-time retrain (SM92), with an answer-time head (from the time heads for the family (SM117), replacing the earlier one) | the longer Small Instant-Only model (SM113) (`sm113`), with its own answer-time head (the time heads for the new candidates (SM119)) |
| Tiny (`tiny`) | the Tiny two-head model (SM106), with an answer-time head | the longer cool-down for Tiny (SM115) (`sm115`, one card layer), with its own answer-time head (the time heads for the new candidates (SM119)) |

The heads are those of the time heads for the family (SM117): trained alone on each
frozen model, on show-time inputs with same-day reviews included (head format 2:
every query but a card's first review gets an estimate). The answer time is the
whole time on the card, front and back: question shown to grade press, capped at the
preset's maximum answer seconds; "recall within S s" means recalled and answered
within S s, reading the back included. A head runs on the state of the model it was
trained on: one model alone uses its own head (an Instant-Only model alone too), and
a pair uses its Instant-Only model's head when it has one, else its two-head
model's (`RwkvRuntime::predict_answer_times`, `answer_time_from_instant_model`). The
big engine reads 1,306 head inputs (the residual after the input encoder and after
each of the five streams, 6 x 128, the 512-wide instant hidden layer, the 26 history
features); the small engine 474 as before. The Small Instant-Only model (SM98) and
the Tiny Instant-Only model (SM101) stay bundled but no size runs them. Six of the
18 size x scheduler x opt-out combinations rebuild their state once: Small and Tiny
with RWKV-Instant alone (with and without the opt-out) and with both schedulers.

### Show-Time Retrain of the Release (SM92)

The show-time retrain of the release (SM92, key `sm92`) is an option, not the
default: the default is the small model, leak-free, cool-down from epoch 25 (SM63, key
`sm72e25`, below). SM92 is bundled and stays selectable by a saved choice. It has the
same architecture, size and leak-free input rule; only the weights differ.

**Why it is not the default.** SM92 was trained on show-time intervals, which only pays off once Anki schedules by querying the model at show time (retrievability below the desired retention); until then the normal-input model is better: on normal inputs the small model, leak-free, cool-down from epoch 25 (SM63) scores 0.30003 Curve / 0.27654 Instant against 0.30024 / 0.27676 for the show-time retrain of the release (SM92), on 722 users.

**What changed.** The review log's interval for a review runs from the card's
previous answer to this answer, so it includes the time spent answering. Anki
asks the model before the answer, when the card is shown, and only knows the
time from the previous answer to that moment. SM72 learned every prediction
with the answer-to-answer interval, so its Instant predictions in Anki use an
interval it was not trained on. SM92 starts from SM72's epoch-25 weights, adds
one constant-LR epoch and then SM72's exact one-epoch 32k Muon cool-down (same
users, order, seeds and distillation targets), both with **show-time
intervals**: every query asked before the answer (the Instant query row and the
Curve query time) uses `floor(max(elapsed_seconds − duration / 1000, 0))`
seconds from the previous answer, and the cumulative interval adds that
show-time interval to the card's committed answer-to-answer intervals; a
committed answer keeps its answer-to-answer interval.

The fork already builds its inputs this way: a query's interval is `now` minus
the card's last answer time, a committed answer's interval is its answer time
minus the previous answer time, and `FeatureState` adds the query's interval to
the running sum of committed intervals. `rwkv_sm92_feature_builder_matches_show_time_intervals`
feeds each row's own interval to the native feature builder and reproduces
the published interval inputs (features 0–7) of all 6,543 queries and 7,860
answers of the full release vectors to 7.5e−7.

Upstream LogLoss on the 732-user held-out set (722 users), w8+s8 and leak-free
inputs for every model, paired with SM72 (cool-down from epoch 25) on the same
users (95% review-weighted user-bootstrap intervals; "points" are % of the big
model (1 leak-free epoch) on normal inputs, 0.29897 / 0.27576):

| Inputs | SM92, Curve / Instant | SM72 (cool-down from epoch 25), Curve / Instant | SM92 minus SM72, Curve | SM92 minus SM72, Instant |
| --- | ---: | ---: | ---: | ---: |
| Show-time (what Anki queries) | 0.30036 / 0.27688 | 0.30041 / 0.27772 | −0.000058 [−0.000271, +0.000255] (−0.019 points) | −0.000842 [−0.001136, −0.000630] (−0.305 points) |
| Answer-to-answer (the review log as recorded) | 0.30024 / 0.27676 | 0.30003 / 0.27654 | +0.000210 [+0.000006, +0.000527] (+0.070 points) | +0.000218 [+0.000170, +0.000272] (+0.079 points) |

On show-time inputs SM92's Instant LogLoss is lower for 571 of the 722 users;
Curve is unchanged within noise. The answer-to-answer row does not apply to the
fork. Show-time inputs cost SM92 +0.039 / +0.043 points against its own
answer-to-answer inputs, and SM72 +0.128 / +0.428 points. On the 732+long set
(725 users) the show-time differences are −0.014 [−0.084, +0.087] and −0.299
[−0.397, −0.228] points. On show-time inputs SM92 is +0.26% [+0.07, +0.46]
Curve and −0.10% [−0.21, −0.02] Instant against the big model (1 leak-free
epoch) on the same inputs. The 464-user set, the shipped big model, the
author's own collection and INT4 card state were not scored for SM92.

SM92 bundles its own answer-time head (`qt/aqt/rwkv_inference/sm92/time_head.f32.bin`):
the SM72 head reads SM72's internal states, so it was retrained with the same
recipe on the frozen SM92 model (see the [SM92 integration report](rwkv-sm92-2026-11-04.MD)).
The bundled vectors `rslib/src/rwkv/testdata/sm92-vectors.json.gz` and
`sm92-time-vectors.json.gz` (500 rows per user) are checked by
`rwkv_sm92_matches_published_vectors`, `rwkv_sm92_ignores_missing_id_flags_in_every_inference_path`,
`rwkv_sm92_answer_time_history_matches_published_features` and
`rwkv_sm92_answer_time_head_matches_published_vectors`; `ANKI_RWKV_SM92_VECTORS` and
`ANKI_RWKV_SM92_TIME_VECTORS` point them at the full vectors.

### Small Model, Leak-Free (SM72)

The small model, leak-free, cool-down from epoch 25 (SM72, key `sm72e25`) was the
default small model again (it was replaced by SM92 on 2026-11-04 and restored on 2026-11-05); it and the earlier cool-downs from epoch 15 (key `sm72`) and from
epoch 20 (key `sm72e20`) stay bundled and selectable by a saved choice. All three have the same
architecture and size as SM56 (331,511 parameters, 8.3× fewer than the big
model), but every input it was trained and scored on was built **leak-free**:
the signal that a card is deleted later is removed. In the training data a
deleted card is missing from the cards table, so a naive feature builder sets
the missing-note, missing-deck and missing-preset flags (inputs 13, 14 and 15)
and gives all deleted cards one shared placeholder deck and preset. Live Anki
never reviews a deleted card, so that signal is information from the future.
SM72 (cool-down from epoch 25) was trained for 25 constant-LR epochs on all
8,000 final-tier users, followed by a one-epoch 32k Muon cool-down from epoch 25,
with distillation from the big model (1 leak-free epoch); the cool-downs from
epoch 15 and from epoch 20 used 15 and 20 constant-LR epochs.

Upstream LogLoss on held-out users, scored with INT8 per-channel weights and
INT8 card/note state (w8+s8) and leak-free inputs for every model (lower is
better; brackets are 95% review-weighted user-bootstrap intervals):

| Held-out set | Big model (1 leak-free epoch), Curve / Instant | Original big model, Curve / Instant | SM72 (cool-down from epoch 25), Curve / Instant | vs big model (1 leak-free epoch) | vs original big model |
| --- | ---: | ---: | ---: | ---: | ---: |
| 464-user set (458 users) | 0.29530 / 0.27215 | 0.29591 / 0.27260 | 0.29641 / 0.27293 | +0.38% [+0.18, +0.63] / +0.29% [+0.25, +0.33] | +0.17% / +0.12% |
| 732-user set (722 users) | 0.29897 / 0.27576 | 0.29966 / 0.27620 | 0.30003 / 0.27654 | +0.36% [+0.20, +0.53] / +0.28% [+0.25, +0.31] | +0.12% / +0.12% |
| 732+long set (725 users) | 0.30123 / 0.27658 | 0.30142 / 0.27706 | 0.30199 / 0.27742 | +0.25% [+0.02, +0.47] / +0.31% [+0.26, +0.38] | +0.19% / +0.13% |

On the same leak-free inputs, SM56 scores 0.30066 / 0.27745, the SM72
cool-down from epoch 15 0.30038 / 0.27687 and the SM72 cool-down from epoch 20
0.30019 / 0.27664 on the 732-user set. On that set the cool-down from epoch 25
minus SM56 is −0.000630 [−0.000888, −0.000386] Curve and −0.000908 [−0.001002,
−0.000818] Instant (both clear of zero on all three sets); minus the cool-down
from epoch 20 it is −0.000158 [−0.000364, +0.000014] Curve and −0.000104
[−0.000123, −0.000082] Instant. The Instant gain over the cool-down from epoch
20 is clear of zero on all three sets; the Curve gain only on the 464-user set
(−0.000242 [−0.000565, −0.000016]). Earlier releases were scored with the leak in their
inputs, so their published numbers are not directly comparable with these.
The author's own collection, the spaced-review slice and INT4 card state were
not measured for SM72 (cool-down from epoch 25); the matched backup comparison linked from Deck Options
predates SM72 and does not include it.

**Leak-free input rule.** When any SM72 cool-down, SM92 or Legacy (Big, the show-time
big model (SM91s2)) is selected, and for the instant-only models SM57, SM98, SM99 and SM101, the
runtime forces inputs 13, 14 and 15 to zero on every row, in the per-review, query,
batched-query and bulk-replay paths, because those models never saw them set in
training. The earlier small models (SM40, SM36, SM55, SM56) keep their own feature
path unchanged. The upstream rule for
a card missing from the cards table is: keep a note of its own
(`314159265358979323 + card_id`), take the deck of the existing card with the
nearest card id (ties to the lower id) and that deck's preset (the placeholder
preset if the deck is unknown). The fork never needs that neighbour step:
canonical history joins the review log to `cards`, so a deleted card's reviews
are not replayed (see [Deleted Cards' Reviews](#deleted-cards-reviews)), and
every replayed or live review has its card's real note, deck and preset. An
input that still lacks an identity uses the existing placeholder entities with
the flags at zero.

SM72 shares the small architecture's native engine, state codecs and storage
precisions. Its state per card plus note is the same as SM56's: about 4.6 KB at
INT8 state, against 25.7 KB for the big model. The bundled test vectors
(`rslib/src/rwkv/testdata/sm72-vectors.json.gz`, `sm72e20-vectors.json.gz` and
`sm72e25-vectors.json.gz`, 500 rows per user) are checked for f32 and INT8 weights by
`rwkv_sm72_matches_published_vectors`, `rwkv_sm72e20_matches_published_vectors` and
`rwkv_sm72e25_matches_published_vectors`; `ANKI_RWKV_SM72_VECTORS`,
`ANKI_RWKV_SM72E20_VECTORS` and `ANKI_RWKV_SM72E25_VECTORS` point the same tests at the
full 14,403-row vectors. `rwkv_sm72_ignores_missing_id_flags_in_every_inference_path`,
its `sm72e20` and `sm72e25` twins and `rwkv_runtime_feeds_leak_free_inputs_to_leak_free_models` cover the input rule.

The selected model and content hash participate in cache/replay identity. Native
state-store schema 5, model-tagged runtime marker `ARWKVPROCSTATE4` and desktop
cache metadata version 13 reject incompatible snapshots. Undo state is also
model-specific. The first open after this upgrade rebuilds the previous cache;
subsequent profile opens can restore a valid cache for the selected model.

The [initial SM40 comparison](rwkv-sm40-2026-10-20.MD) records the original matched
full-history resource and quality measurements. The [dual-model follow-up](rwkv-dual-model-2026-10-20.MD) verifies identical predictions after runtime selection was added. Older dated reports below concern
the original model and remain historical evidence.

## Settings And Storage

Desktop-only RWKV review settings are stored in deck config `other` under the
`jschoreels.rwkv` key. This includes `rwkv_review_enabled` and
`rwkv_review_refresh_interval`, which defaults to `1`,
`rwkv_review_refresh_on_exit`, which defaults to `false`, and
`rwkv_review_allow_same_day_review`, which defaults to `true`, and
`rwkv_review_min_intervening_reviews`, which defaults to `5`, and
`rwkv_review_min_elapsed_secs`, which defaults to `30`, and
`rwkv_review_instant_order_enabled`, which defaults to `false`, and
`rwkv_review_minimum_reviews_per_day`, which defaults to `0`, and
`rwkv_review_new_cards_ignore_minimum_reviews`, which defaults to `false`, and
`rwkv_review_candidate_refresh_enabled`, which defaults to `false`, and
`rwkv_review_precompute_next_card`, which defaults to `false`, and
`rwkv_review_dynamic_preset_replay`, which defaults to `false`, and
`rwkv_review_first_review_elapsed_from_card_creation`, which defaults to
`true`, and `rwkv_review_enforce_grade_order`, which defaults to `true`.
Legacy configs may also contain `rwkv_review_batch_size`. It is retained for
compatibility but is no longer exposed in Deck Options.

RWKV-Instant uses its minimum elapsed seconds and minimum intervening reviews
for repeat spacing. The collection-wide **Allow same day review for (re)learning
steps** switch controls the fallback scheduler’s intervals.
Deck Options shows this switch when either FSRS or RWKV-Instant is enabled.
The former `rwkv_review_allow_same_day_review` field is retained for storage
compatibility but no longer affects scheduling or hides the repeat-spacing
fields. The two spacing minimums appear in one row with units inside the fields.

With Instant enabled, **Daily Limits** shows **Minimum reviews per day**,
**New cards ignore minimum reviews** and **Also honor subdeck minimums** in both
layouts: inline in the modern layout, and right after **Maximum reviews/day** in
the classic layout. Under **Minimum reviews per day**, choose **This deck** to
override the shared target or **Today only** to change it until the next Anki
study day. **Today only** preserves the saved deck and preset values. Select
**This deck** to end the temporary change early or **Preset** to clear both
overrides. A value of 0 disables the minimum for the selected scope.
**New cards ignore minimum reviews** is greyed out while the effective minimum
is 0 and keeps its saved value. Their help entries appear in the Daily
Limits help only while Instant is enabled. The RWKV card keeps repeat spacing,
Curve intervals and maintenance actions visible. Its initially collapsed **Advanced** section contains
the profile-wide model switch and **Compare RWKV with FSRS**. With Instant enabled,
it also contains **Precompute next card before this card answer**, **Use faster,
approximate queue updates**, and **Update the RWKV queue every**; these settings
belong to the selected deck preset.

Deck Options hides `rwkv_review_refresh_on_exit` while retaining its saved
behavior. Creation-time prediction is always enabled; the retained
`rwkv_review_first_review_elapsed_from_card_creation` field no longer disables
it. **RWKV support** is now a global option in the Dynamic Preset Selection
add-on. The add-on stores `rwkv_dynamic_preset_replay` locally and writes it to
the synced collection key `rwkvDynamicPresetReplay`. An explicit boolean takes
precedence over all deck-preset replay choices, including an explicit `false`.
Until the add-on option is saved, the former enabled-preset choice is preserved.

Development code that reads deck configs through the legacy Python
`DeckConfigDict` API should tolerate both shapes:
`other["jschoreels.rwkv"]` and a top-level `jschoreels.rwkv` key. The stored
schema is still the nested `other` key, but legacy conversion can flatten
unknown `other` entries into the returned dict during local development or
while inspecting older configs.

The RWKV queue score map and rollback state are transient desktop state. They
are not stored in the collection and are not synced.

The warmed RWKV runtime state is stored in a desktop-local profile cache under
the profile folder. The cache is not part of deck config, is not stored in the
collection database, and is not synced to mobile or other desktop clients. Cache
metadata includes the collection identity, RWKV model content identity, last
processed revlog id, and a count of benchmark-retained historical answers
through that checkpoint. It also records the collection modification marker
from the canonical validation that produced the cache. Historical replay
retains cards without a Learning
start from their first eligible answer without rewriting its state. For cards
with Learning starts, it retains only the sequence beginning at the latest
Learning start, matching the dataset builder. A later card reset therefore
invalidates any cache checkpoint that still contains the older retained
sequence.
The persisted state cache is collection-wide; deck- or preset-scoped replay
histories are transient and must not be written to the profile-local cache.
Storage precision is a hidden setting for the whole local profile:
`compact_lowrank_int8` (default since 2026-11-23: rank-2 / rank-4 int8 factors
per card and note head, INT8 shift vectors), `compact_cards_int4` (INT4 card
rows with float16 scales, INT8 notes), `int8` (INT8 rows with f32 scales and
f16 shifts), or `f32` (the original full-precision fallback). All models support
every mode. The profile key is `rwkvStatePrecision`; absent or unsupported
values default to `compact_lowrank_int8` in both new and existing profiles
(`RWKV_STATE_PRECISION_DEFAULT` in `qt/aqt/rwkv_precision.py`). The release
candidate's default `compact_cards_int8` (INT8 card and note rows with float16
row scales) is no longer a profile value: profiles that saved it move to the
default, and the state cache (version 15) rebuilds once. The former
default `cards_int4_notes_int8` (INT4 cards with f32 row scales) overflowed on
cards with thousands of answers; profiles that still store it, or the removed
full `int4` mode, use the default, and the new value rebuilds the state cache
once. See the [release-candidate state format](rwkv-rc-state-format-2026-11-21.MD)
for the layout, the long-card test and the scorer parity. On a
9,539-step note history from a held-out benchmark user, int4 note state grew to
about 1e32 by step 6000 and overflowed to infinity at step 6843, while f32 stayed
near 5 and int8 near 6.5. Cache identity includes the precision, so a state
written in full int4 is never reused; it is rebuilt from review history. Explicitly saved
precision choices, including `int8`, are preserved when saving Deck Options or
switching models. This choice is local and is
not synced.
Changes take effect when the backend is replaced, such as after reopening the
profile or changing the model, and the next state preparation rebuilds from
retained review history. Precision is part
of the replay identity, so a checkpoint from another mode cannot satisfy either
canonical or fast startup validation. Returning to `f32` replays original
reviews to recover full precision; it does not upcast previously truncated state.
There is no parallel full-precision backup cache.

Compact modes pack only card and note recurrent state: symmetric signed
`int8` (−127…127) or packed `int4` (−7…7) matrix codes with one
absolute-maximum scale per model head row (16 elements for the small models; 32
for the big ones) and round-to-nearest-even codes. The `compact_cards_*` modes
store each row scale as float16 (clamped to 65,504, so a drifting long card
saturates instead of overflowing) and the time/channel shift vectors as INT8
codes with one float16 scale per vector. The plain `int8` and
`cards_int4_notes_int8` layouts store f32 row scales and IEEE f16 shift vectors
using the `half` crate; the decoder reads all four. Matrices are
quantized after each answer's f32 output is calculated, before the next answer
reads them. Queries, preview answers, undo, workload simulation, historical
replay, and Memorised history use the same precision. Weights, activations,
arithmetic, feature context, recall curves, and deck/preset/global state remain
f32. The runtime retains packed card/note modules and decodes only bounded query
batches or active replay streams. Bulk replay preserves the last answer's exact
integer codes and scales, so checkpoint reloads do not add another quantization.
The mixed mode uses the existing INT4 encoding for cards and INT8 encoding for
notes, including during bulk replay and checkpoint continuation; no cache schema
change is needed. Notes stay at INT8 because INT4 note state can diverge on
long note histories. The
[legacy-model mixed-precision comparison](rwkv-hybrid-precision-2026-10-18.MD)
measured a 24.29% smaller total serialized state payload versus INT8 on one
collection; it does not establish SM40's accuracy tradeoff.
See the [native precision benchmark](rwkv-state-precision-2026-10-10.MD) for
measured rebuild, checkpoint, memory, and accuracy tradeoffs.
An [offline shared-state int8 POC](rwkv-shared-state-int8-2026-10-14.MD) also
measures deck/preset/global compression. It saves only 0.46% of the final state
payload on the tested collection and substantially worsens calibration, so these
shared scopes continue to use f32.
The [int4-weight/int8-state POC](rwkv-int4-weights-int8-state-2026-10-14.MD)
measures a separate model-storage and accuracy tradeoff. Its experimental
projection weights decode to f32 before inference; production weights remain f32.
The [runtime and UM+ follow-up](rwkv-runtime-precision-2026-10-14.MD) tests
resident packed weights and a fused NEON projection kernel. Fusing reduces the
buffer-decoding rebuild penalty, but remains slower than current f32 weights;
fresh-process RAM savings are small because recurrent state dominates memory.
These kernels remain offline experiments.

For the previous bundled model, the [earlier runtime comparison](rwkv-runtime-precision-2026-10-14.MD#recommended-default)
recommended f32 weights with int8 card/note matrices and f32 deck/preset/global
state. That configuration used 61.1% less ready RAM than f32 state after fresh
cache restore, with almost identical historical UM+.
F32 remains faster; further quantization trades quality or CPU work for additional
storage or memory savings. This conclusion is scoped to the measured model,
collection and machine.

Reinstalling or moving the app does not invalidate the cache when the bundled
RWKV weights are unchanged.
Rebuilds write each historical recovery checkpoint as soon as it is captured.
The embedded runtime tracks which recurrent-state identities changed since the
previous checkpoint and writes only those entries as a transactional,
parent-linked segment in the local state store. The final segment is also the
effective cache state, so finalization does not serialize a separate full
snapshot. Checkpoint history metadata is generated from one advancing cursor
only when a checkpoint is written, and raw historical database rows are
released as their review inputs are built, so checkpoint count and replay
preparation do not multiply peak memory. After a successful state-store save,
obsolete snapshot and legacy JSON cache files are removed.
The embedded runtime remains the sole long-lived owner of recurrent card, note,
deck, preset, and global state. Python requests only the states needed for an
individual prediction or undo frame, while checkpoint deltas are serialized
directly from Rust into the local state store. State-only replay uses bounded
16,384-review outer chunks so its feature and activation scratch space does not
scale to the complete rebuild history.

During a full state-only rebuild the runtime checks available memory between
outer chunks. It estimates temporary memory from the active layers, matrix
dimensions and activation buffers of every loaded model, assuming each row
could introduce a new card and note. The estimate still budgets for dense
matrices even when a worker can reuse a buffer for many low-rank states.
It targets one eighth of available memory
for this work, with batches between 128 and 16,384 reviews. The estimate uses
free and inactive pages on macOS, available physical memory on Windows and
`MemAvailable` on Linux, subject to the readable cgroup v2 limit. When no
estimate is available the runtime uses a 256 MiB scratch budget. These are
sizing estimates. The resident state, history, allocator and other parts of
Anki also use memory.

Cache size scales with the number of reviewed cards and notes that have RWKV
state, so it can be much larger than the embedded model file on large
collections.
The [lossless checkpoint compression benchmark](rwkv-checkpoint-zstd-2026-10-22.MD)
measures zstd levels 1–3 without changing quantization. On the tested SM40
collection, independently compressed blocks save 12.4–12.8% against matching
raw blocks but increase save/restore time and use slightly more RAM; desktop
checkpoints remain uncompressed.
The cache also stores RWKV ID-feature encodings and the deterministic generator
state used to assign future encodings, so restored desktop sessions keep using
the same benchmark-compatible ID features for cards, notes, decks, and presets.
While the runtime is resident, Anki also keeps its canonical history and replay
identity in memory. A completed local answer clears that identity after updating
the recurrent state. A new card starts a fresh RWKV history, including when its
old history ends in Learning. Deleting and re-importing a deck without its
scheduling can reuse card IDs with old review logs. In that case the imported
card records the last old review ID as `rwkv_reset_after` in its synced card
data and in a separate, versioned `rwkvHistoryReset_<card id>` collection-config
entry. RWKV replay excludes reviews through that boundary while retaining the
underlying logs. Importing with scheduling keeps any source review history and
its boundary; an unscheduled source still starts fresh if the import option is
enabled. For new cards imported by older builds without a boundary, preparation
excludes their old history; the first non-preview answer or Set Due Date stores
the boundary with the card in the operation's undoable transaction. New cards in filtered,
suspended, or buried queues follow the same reset rule. Preview-only answers do
not establish a learning history. The config mirror survives ordinary card edits
by clients that discard unknown card-data fields. Newer clients reconcile newer
per-card mirror decisions when normal sync receives a stale config snapshot and
send the merged settings back during that sync. Import, undo and redo assign
new versions to boundary decisions, including a cleared boundary when a scheduled
import restores earlier history. Scheduled exports from this fork carry the
effective boundary even after an older client stripped it from the card. On
opening a collection, card-only boundaries from the previous implementation are
mirrored before further edits.

Anki's whole-collection full sync can replace a newer mirror, and an older
client exporting a scheduled package after stripping the card field cannot put
the boundary back into that package. If a stale client overwrites the server's
settings, a newer client that still has the boundary must sync before a fresh
device can receive it; a device that has never received the boundary cannot
reconstruct it from the old logs or repetition count alone.
Before applying an answer, Anki falls back to canonical
recovery if an unprepared new learning start replaces older retained history or
if the answer changed dynamic preset routing. With dynamic preset replay, the
answer is applied under the preset historical replay would choose for it. Anki
recovers for replay preset routing only if that choice cannot be computed. Answers
recorded as cramming rows (Filtered with factor 0, such as preview-only filtered
decks) leave the resident state unchanged, matching replay. A Forget review-log
entry excludes the card's earlier reviews immediately, even when the card has
not yet been reviewed after the reset. This lets a rebuild prepare the correct
state before relearning begins, so the first new answer does not require another
collection-wide recovery. Anki's Forget operation does not delete the underlying
review log. Normal preparation, recovery, restart, and **Build Cache** all apply
the same reset boundary. The former profile-local preservation markers are no
longer read or written. Replay semantics version 7 invalidates caches built before
these reset boundaries were applied; the next preparation rebuilds them once. Undoing
Forget removes its boundary through Anki's normal undo operation, restoring the
eligible history on the next replay. The state-store schema
remains version 12. **Grade Now** logs an answer time of 0 ms because no answer
was timed. Live updates and replay treat logged times of 0 ms or less as unknown
and use the neutral duration input. Before replay semantics version 8, 0 ms was
scaled like a measured time, about 6 standard deviations below the mean, and
could shift predictions for other cards. The next preparation rebuilds older
caches once. Append-only **Grade Now** batches apply
their newly written review rows to the same resident state, retain grouped
undo/redo snapshots, and invalidate transient queue work. Batches containing
only excluded cram rows also retain an identity-only rollback entry. If a batch
cannot be reconciled safely, Anki invalidates the resident state instead. Known
non-review mutations and their undo/redo retain the resident state when affected
historical cards keep the same canonical membership and card, note, deck, and
preset identities. Deleting cards that have review history also retains the
resident state: their reviews stay in the resident history even though the
canonical history no longer includes them. The resident identity becomes
unknown, so this state is never persisted or trusted as the cache identity, and
the next canonical restore, normally at the next launch, rebuilds without those
reviews. Undoing the deletion keeps the resident state.
Deck deletion uses the same reconciliation, including subdecks and cards
borrowed by filtered decks. Deleting an empty deck or cards without review
history keeps the resident identity known. Deleting a filtered deck also keeps
the state when its cards return to their original decks without changing their
historical identities. Deletion and its undo/redo do not trigger an automatic
recovery while that resident state remains ready.
Broad mutations such as filtered-deck rebuilds remain
conservative when dynamic preset routing rules make the affected identities
ambiguous. Other collection mutations that can change replay inputs invalidate
the resident state entirely. Each restore or rebuild is tied to the
collection generation at which it started, so a result that finishes after a
review, undo, redo, deck move, preset change, or similar mutation cannot be
published as ready. The desktop scheduler's `ResidentStateLifecycle` tracks
these generations, warm-up claims, temporary holds and cached identities
per backend and collection. Replacing the backend or closing the profile
retires outstanding claims. A worker finishing late cannot release a newer
claim or discard a newer revalidation candidate.

Memorised history reuses the resident identity while it is
known; otherwise it derives the identity once for the current mutation generation
and reuses that canonical result. A failed disk-cache write therefore cannot make
stale on-disk metadata authoritative for the in-memory runtime.
Selecting the current deck or note type, changing deck/sidebar collapse state,
adding a new note, deck, or note type, renaming or reparenting decks without
ambiguous dynamic preset routing, and safely reconciled scheduling, note, tag,
or flag changes retain the collection-wide resident history because they do not
alter replay inputs. They still clear any transient scores or in-flight work
that may depend on the changed content. A reconciled mutation that only removes
cards, such as deleting a note from the reviewer, is the exception: it drops the
removed cards from the installed review-queue
scores and keeps every other card's score, so the next card appears without
rescoring the deck. When the resident and persisted history
identities match, Anki also advances the persisted collection marker so these
changes do not force a full cache validation on the next launch.

State-cache work is serialized across profile changes. Workload simulations and
calibration replays also hide the resident state while they temporarily use the
backend, then restore and republish it only if the collection generation is still
current. A real answer or undo never waits for a long replay: it invalidates that
work, leaves the runtime unready, and lets the next canonical restore include the
collection change. Answers, undo, and redo wait on their collection worker for
an in-flight prediction reader to release the resident backend before applying
the state change. This keeps the UI thread responsive and preserves the resident
state instead of treating ordinary queue scoring as state loss.

Card rendering never starts a cache restore on the UI thread. When the resident
state is cold, review-time predictions temporarily fall back until startup or
background collection work restores it. When deleting the visible reviewer card
makes the persisted history stale, review-time predictions also defer that
restore. An unavailable or failed cache result is remembered for that cold-state
generation and is carried across later answers, preventing queue scoring, Card
Info, and answer preparation from repeating the same validation. An explicit
cache build, recovery before a cold reviewer declares its queue empty, the
coalesced recovery requested when the reviewer closes or a cold overview finishes
rendering, or the next startup recovery can still perform the canonical rebuild.
Automatic recovery runs as a separately labelled
**RWKV State Cache** progress operation, so it is not hidden inside a deck-count
query and repeated exits cannot queue duplicate rebuilds. A failed automatic
recovery is not immediately requeued by its completion refresh; a later state
change or an explicit cache build can try again.

Prediction readers use the same non-blocking execution lease. Stats,
rescheduling, review-queue, deck-count, and Card Info work is bound to the exact
backend assignment, collection backend, resident-state generation, and
study-queue generations it started with. Multi-batch work is discarded as a
whole if any of those identities changes or if a later batch cannot acquire the
lease; partial scores are never installed. Losing resident state also clears
transient queue and Card Info scores so Anki cannot reuse a value produced from
an older recurrent state.

Answered-event state uses the same numeric encoding as the RWKV training
dataset, not Anki's raw revlog kind: learning `1`, review `2`, relearning `3`,
filtered `4`, manual `5`, and rescheduled `6`. The retained learning-sequence
start is `0` in the training data. RWKV subtracts `2` from this value for the
historical `scaled_state` feature; query rows always use `0` for that feature.
Changes to this encoding require a state-cache version bump and a full
recurrent-state cache rebuild. Historical `elapsed_days` likewise follows the
training data's difference between Anki scheduler-day offsets;
`elapsed_seconds` remains the wall-clock difference between answers.

### Deleted Cards' Reviews

Canonical RWKV history includes only reviews of cards that still exist: the
history query joins the review log to `cards` for each review's note and deck,
and the preset is resolved from that deck. This also satisfies the leak-free
input rule of the small models, leak-free (SM72): no replayed review belongs to
a deleted card. Anki keeps a deleted card's review
log rows, but not its note, deck, or preset, and graves record only ids.

Including those reviews was evaluated on 2026-09-26 and rejected. On one
collection (223k retained reviews; 48k reviews from 3.8k deleted cards), the
full history was replayed three times on a backup copy: existing cards only;
plus the 1,384 deleted cards whose note and deck were recovered from older
backups; and plus every deleted card, approximating unrecoverable ones as their
own note in the Default deck. All variants were scored on the same reviews of
existing cards. For reviews at least one day after the card's previous review,
log loss changed by +0.00% and +0.01% (card-clustered 95% intervals include
zero), and UM+ was marginally worse. First-review predictions became 1.3–1.5%
worse, and same-day steps improved by at most 0.14%. Persisting deleted cards'
identities so their reviews could stay in the history is therefore not worth
its cost, and deletions keep excluding them; see the resident-state rule above
for how a deletion is reconciled until the next canonical restore.

To repeat the evaluation, replay a collection copy with
`warm_up_rwkv_state(mw, force_rebuild=True, record_retrievability_cache=True)`
while wrapping `_historical_rwkv_review_rows` to merge the deleted cards'
review-log rows with recovered `(note, deck)` identities, then compare the
recorded `search_stats_rwkv_review_retrievability` predictions per `revlog_id`.

### Review Type Contract

Anki's raw revlog kinds and the answered-event states consumed by RWKV are
related but not interchangeable:

| Answer context                  | Raw `ReviewKind` | RWKV dataset state |
| ------------------------------- | ---------------: | -----------------: |
| First retained learning answer  |     Learning `0` |                `0` |
| Later learning answer           |     Learning `0` |                `1` |
| Normal scheduled review         |       Review `1` |                `2` |
| Relearning step                 |   Relearning `2` |                `3` |
| Filtered/out-of-schedule answer |     Filtered `3` |                `4` |
| Rated manual answer             |       Manual `4` |                `5` |
| Reschedule entry                |  Rescheduled `5` |                `6` |

The dataset builder identifies state `0` from the first answer of the retained
learning sequence; it is not a separate raw revlog kind. Unrated reschedule
entries and filtered entries with `factor = 0` are not answer tokens. An unrated
Manual entry with `factor = 0` marks a Forget boundary: canonical replay excludes
earlier answers in every replay. Rated Manual
answers remain eligible even with zero factor, and unrated Set Due Date entries
with nonzero factor do not reset history. Live
answered inputs must use the scheduler state at answer time, before card state
mutation, instead of copying the persistent card type. When RWKV synthesizes a
same-day state outside Anki's learning queues, Qt places the corresponding raw
kind on `CardAnswer`; the Rust answer transaction validates and writes that kind
to the revlog, so undo and redo keep the card update and review type atomic.
In a rescheduling filtered deck, a learning answer that has no FSRS memory state
keeps Anki's Learning kind, because a factor-0 Filtered row would be excluded as cramming.
Histories without a Learning answer, such as cards introduced through Grade
Now, begin with their actual recorded Review, Relearning, Filtered, Manual, or
Rescheduled state; replay does not synthesize state `0`.

Synthetic scheduling that does not use Anki's learning queues must still track
the equivalent state transition explicitly:

- A new or reset card starts in Learning. Further answers stay Learning until
  the simulated step graduates.
- A normal inter-day review is Review even when RWKV schedules it earlier than
  a legacy FSRS/SM2 due date. Being early relative to another scheduler does not
  make a model-scheduled answer Filtered.
- Review Again followed by another answer on the same scheduler day enters
  Relearning. Further answers remain Relearning while the simulated relearning
  step schedules another step.
- Once Learning or Relearning graduates, another otherwise unsupported
  same-day answer is Filtered. In particular, Relearning Easy graduates, so a
  later same-day answer cannot still be Relearning.
- A same-day repeat after a successful Review answer is Filtered when no normal
  Review, Learning, or Relearning transition can produce it in the training
  workflow. On a later scheduler day, an RWKV-scheduled answer is Review.
- Manual and Rescheduled are reserved for the corresponding Anki operations;
  they must not be used as generic fallbacks for an unknown state.

`just rwkv-review-type-repair` processes each card chronologically while
tracking scheduler-day boundaries and the prior effective state/rating. It
rewrites only `revlog.type`; review id/time, card id, rating, interval, factor,
duration, and due information remain unchanged. Card-reset entries break the
inferred sequence, and explicit Filtered answers are preserved. When a real
Filtered answer hides an original queue state that the revlog cannot
reconstruct, the row is reported as ambiguous instead of being changed.

The command accepts only an explicit `--collection-copy`, requires the IANA
timezone that defines historical scheduler days, and defaults to a dry-run:

```sh
just rwkv-review-type-repair \
  --collection-copy /path/to/copied/collection.anki2 \
  --timezone Europe/Brussels \
  --rollover-hour 4
```

`--apply-to-copy` makes a sibling backup, applies all `revlog.type` changes in
one transaction, clears collection-local RWKV retrievability rows, and writes a
JSON audit containing every changed row and rule. It never locates or opens a
live profile database. Before using a repaired copy, remove that profile's
desktop-local `rwkv-state-cache` directory so the recurrent state is rebuilt.

The local recurrent state cache is stored in `state-v12.sqlite3` as
transactional, append-only segments. Each segment records its parent, canonical
history identity, compact per-card history maps, complete runtime feature state,
and only the card, note, deck, preset, and global recurrent states changed since
its parent. Large state deltas are streamed through ordered 64 MiB rows, avoiding
SQLite's single-BLOB limit without assembling another full snapshot in memory.
Full-precision modules keep the existing `ARWKVMODSTATE1` encoding. Compact
card/note modules use `ARWKVMODSTATE2`, followed by a mode byte (8 or 4), a
little-endian u32 layer count, and each layer's time shift, matrix, and channel
shift. Vector lengths are little-endian u32 element counts; shifts contain f16
bits. Each matrix row contains a little-endian f32 scale followed by 32 signed
int8 codes or 16 bytes containing two signed two's-complement int4 codes each
(first column in the low nibble). Decoders check layer/vector counts, scales,
codes, finite values, truncation, and trailing bytes before retaining packed
state. Checkpoints and stash spills preserve these bytes directly. The state
store schema is unchanged; the new replay identity invalidates earlier caches
once, including when choosing the historical `f32` mode.
New stores use 64 KiB SQLite pages to reduce the page-management cost of
streaming gigabyte-scale state blobs. A full build starts a temporary store and
atomically promotes it after the final segment commits. The store keeps one
full recovery base approximately eight days before the latest retained review
and the current state as its delta child. The recovery-base history identity
and per-card maps are captured during the original chronological history pass
instead of hashing the history again while writing the checkpoint. If recovery
advances the eight-day boundary, it writes a new full root before the current
delta so the old chain becomes unreachable and can be pruned.

Ordinary newer reviews remain in `deltas-v1.log`, avoiding a state-store write
after every answer. Later startup loads restore the effective state-store
segment, replay any delta-log reviews, then replay newer revlogs from the
collection. Those newer revlogs are appended to the delta log as well: only a
checkpoint recovery writes a state-store segment during a restore, because only
recovery adopts that segment as the effective state. Replaying the log costs
about 60-70 µs per review on Apple Silicon at every startup, and the log used to
grow until the next full build: on a copy of a 283k-review collection, replaying
10k, 25k and 50k reviews took 2.8s, 7.7s and 9.4s on a heavily loaded machine
(load average 80-100), about 3.5s for 50k when idle. At about 300 reviews a day
the log reaches 50k reviews in six months. Once the log holds 10,000 reviews, a
restore therefore takes the checkpoint-recovery path from the effective segment
instead: it replays the same reviews, writes the eight-day recovery root and the
current delta, empties the log and prunes the old chain. The replayed history
is unchanged, so a calibration epoch that matched before the fold is carried to
the new segment. Earlier versions also wrote an
unreferenced delta segment on every restore that found newer revlogs, so one
desktop store had grown to 3.06 GB, 1.7 GB of it unreachable. The next restore
that keeps the manifest's segment removes such segments and, when that frees at
least 64 MiB, compacts the file with `VACUUM INTO` and atomically replaces it;
on that store this took 2.9s and left 1.35 GB.
Restores read state deltas through 16 MiB buffered blob reads and seek past
entries that a newer segment already provided. On a copy of that store, a cold
restore of its 1.3 GB chain fell from 2.2s to 0.5s, close to the time needed
just to read the blobs. The format and
restored state are unchanged.
The manifest in `state-v1.meta.json` records the base segment, its
store generation, the latest effective revlog id, and the historical recovery
base. It also records a chained SHA-256 identity of the canonical replay
inputs plus a replay-semantics identity covering state precision, the first-review
elapsed source, the dynamic preset replay flag, and the dynamic preset overlay
when enabled. Per-review deck and preset ids are covered by the chained history
hash instead, so adding, deleting, or re-routing never-reviewed decks and adding
presets keeps the cache. Moving a reviewed deck to another preset still
invalidates it. Filtered cards use their original deck as the effective
historical deck, matching normal review after they leave the filtered deck.
Note and tag edits re-resolve only the affected note's cards when an add-on
preset overlay is active. If those cards remain in the same presets, Anki keeps
the resident recurrent state and refreshes only content-dependent queue inputs.
It falls back to full state invalidation when an affected historical card moves
to a different preset or when the affected cards cannot be identified safely.
At profile startup, Anki invalidates any previous resident state immediately,
then waits for automatic startup sync to finish before attempting the
operational cache restore. On a cold start, Anki can verify the persisted
cache files directly when the saved collection modification marker, latest
revlog ID and replay semantics match. Undo can leave the modification marker
unchanged, so Anki checks the latest ID through the revlog index. Even an
extra non-answer row triggers fingerprint validation. After the resident state
has been invalidated, a disk restore always validates history, including when
a resident fingerprint check has already failed. Anki first asks the Rust
collection backend to validate the expected manifest identity against the
canonical retained-history fingerprint. If Rust returns a match and the replay semantics also match, Anki
verifies and restores the cache without transferring or
materializing the review history in Python. A fingerprint mismatch or an
unavailable backend falls back to the full canonical Python validation, which
also preserves checkpoint recovery for changed history, and refreshes the
marker after success. Anki offers to rebuild only if restoration and validation
fail. This ordering avoids restoring the pre-sync state and immediately
reconciling it in a second progress operation. Deck-count preparation remains
pending during this startup window instead of starting its own cache restore.
Checkpoint construction and recovery validation derive all requested history
prefixes in one chronological pass, and repeated model-identity checks reuse
the content hash until the model file changes.

The modification-marker shortcut is deliberately conservative. A changed
add-on setting can force a fingerprint even if the resulting history is
identical; setting an already identical config value does not advance the
marker. Startup hooks run before the restore and may also change notes, cards,
or preset routing, so their writes cannot all be ignored. In particular, the
current preset overlay affects historical card identities even when dynamic
preset replay is disabled. Skipping validation after startup writes would
require proving that those writes preserved the replay inputs.

Developers can compare the canonical Python builder with the Rust fingerprint
on an explicit copied collection database. The command refuses an omitted path;
never pass a live profile database:

```sh
just rwkv-history-fingerprint-bench \
  --collection-copy /path/to/copied/collection.anki2 \
  --rounds 5
```

After collection sync, Anki reconciles resident RWKV state when sync downloaded
collection changes. A no-change sync, or a sync that only uploads desktop
changes, preserves the resident state and skips the post-sync operation. This
also covers add-ons that call `Collection.sync_collection` and fire the standard
sync hooks. When an add-on's sync outcome is unknown or requires a full sync,
Anki reconciles conservatively. The normal UI reset runs before reconciliation
so it cannot invalidate the newly refreshed state. If synchronized reviews only extend the
cached history, they are replayed incrementally. If a synchronized review
belongs in the middle of history, Anki validates checkpoint structure and
identity without loading the stored state payloads, restores only the newest
checkpoint whose canonical review prefix and replay semantics still match the
merged collection, and replays the suffix in chronological order. The refreshed
suffix is committed as the current delta child. If an older review precedes all
valid checkpoints, Anki rebuilds from the complete retained history. This can
take longer after syncing a device that has been offline for a long time, but
the resulting state includes those reviews. A cache created by an older version
that recorded excluded synchronized reviews is also rebuilt once on its next
load, including any reviews still retained in the collection. A failed post-sync rebuild
leaves resident state unready; it does not restore a pre-sync state that could
overwrite a newer refresh. When a reviewer answer is saved while the resident
state is cold, the live update is deferred: the next preparation replays the
saved history, including that answer, once. This also applies after a template
edit invalidates the resident state.
During resident retrievability scoring, an invalid compact state is reported as
an error with the state scope and detected validation failure; the affected
queue refresh is skipped. The error does not replace the state with an invented
memory estimate or establish why it became invalid.
Rebuilding the RWKV state cache from deck options always writes a fresh,
compacted state store. Cache format version 12 introduces delta state segments,
so older local state caches rebuild once after upgrading.

## Queue Scoring

When `rwkv_review_instant_order_enabled` is enabled, independently of
`rwkv_review_enabled`, the desktop reviewer may install a transient per-card
RWKV-Instant retrievability map for the current deck tree before building the
review queue. The map is scoped to the selected deck and scheduler day. For
every review sort order, the RWKV scores determine which scored review cards
are eligible. Ascending and descending retrievability additionally use the
RWKV score as their sort key; the other review orders retain their normal
sorting behavior after RWKV eligibility is applied. Random order assigns fresh
random positions across the full candidate pool on each queue build, before
eligibility filtering and parent/subdeck limits. The retained queue is a random
sample without replacement; refreshes draw a new sample while preserving an
already-visible question. Random positions do not depend on card IDs or last
modification times. Repeat spacing, custom learning steps, learning priority, and
daily minimum rules still apply, so Random does not prevent eligible repeats.
The preview and reviewer show progress while the desktop prepares scores. A cold build reads a snapshot of review history, replays it in the background, and publishes the result after validating the collection and model state. You can edit Deck Options or leave the reviewer during this work.

With no custom step pending, a scored review enters the ordinary review pool
when its RWKV retrievability is at or below its current target. FSRS and Curve
can still write fallback dates and step durations for other clients. Instant
ignores those dates and generated durations, including on existing cards.
A custom learning or relearning step becomes eligible when its delay expires,
subject to Instant repeat spacing.

`rwkv_review_min_intervening_reviews` can require a number of other answered
reviews in the selected deck tree before the same card is admitted again, and
`rwkv_review_min_elapsed_secs` can require that many seconds since the card's
stored last review time. Both guards must be satisfied; setting either value
to `0` removes that minimum. The intervening-review minimum applies only while
the card's last review is in the current study day. After day rollover it no
longer withholds the card, so a small deck cannot run out of other cards to
answer. The elapsed-seconds minimum still applies across rollover.

While RWKV-Instant is enabled for the selected deck, these same spacing guards
also apply to learning and relearning cards in that deck tree. They are checked
when selecting cards, including already-due steps and cards pulled forward by
Learn ahead, and the reviewer learning count excludes withheld cards. When the
intervening-review minimum alone would withhold every remaining learning card,
because no new, review, or other learning card can be shown, that minimum is
dropped for the selection so the last learning cards are not withheld
indefinitely; the elapsed-seconds minimum still applies, and the counts include
the cards admitted this way. Each
selection reads the latest answer time and recent answered reviews, so answers,
undo, redo, and elapsed time update eligibility without changing stored due
times or step lists. These guards do not apply Instant's recall threshold to
learning cards: their configured or generated intervals still determine when
they are due or fall inside the Learn ahead window. Disabling Instant preserves
normal learning selection. An already displayed card, or a card explicitly
restored by Undo, remains answerable.

Answering Again on a card already answered during the current scheduler day
does not increase its lapse count or trigger leech tagging or suspension.
This applies across schedulers and queue settings, including rescheduling
filtered decks and **Grade Now**. A review card's first answer of a scheduler day
still adds a lapse when answered Again; subsequent answers that day do not, even
if the first answer was successful. Learning and relearning answers continue to
preserve the existing lapse count.
Each answer is still recorded and updates the scheduling model. The day boundary
uses Anki's configured rollover time, including when the last answer time must
be recovered from the revlog.

RWKV-selected cards also honor the general **Same-day reviews ignore review
limit** daily-limits option. When enabled, an eligible scored card already
answered during the current scheduler day remains available after the maximum
review limit is reached. It does not reserve review-limit capacity, and
answering it again does not increment the deck's completed-review counter.

Each deck uses its **Today only** minimum for the matching study day, then
falls back to **This deck** if set, or the preset's
`rwkv_review_minimum_reviews_per_day`. The last temporary value is available
when selecting **Today only** again.
Normally eligible review and interday learning cards, plus
reviews already completed today in the selected deck and its subdecks, count
toward it. If more reviews are needed, RWKV pulls forward scored review cards
from the selected subtree in ascending retrievability, independently of the
configured display order. Ordinary maximum review limits, sibling burying, and
custom steps and repeat spacing still take precedence. Limit-exempt same-day
repeats may bypass the maximum, but do not satisfy the minimum.

Reviews pulled forward only to reach the minimum normally use the review limit
before new cards are gathered. When the review limit also applies to new cards
(**New cards ignore review limit** off), a minimum as large as the maximum can
therefore leave no new cards. `rwkv_review_new_cards_ignore_minimum_reviews`
(**New cards ignore minimum reviews**, off by default) reverses this for the
selected deck's preset: new cards are gathered right after the reviews RWKV
considers due, so they take their share of the daily limits first, and the
minimum only fills the review capacity left after them. In the main queue those
minimum reviews follow the new cards and the merged due reviews and interday
learning, whichever new-card mix is selected; with **Mix with reviews**, new
cards are spread only across the due reviews. New cards never count toward the
minimum, and maximum limits still take precedence. Review counts in the
reviewer still include the minimum reviews. Deck browser counts follow the
same order: interday learning, due reviews, new cards, then minimum reviews in
the review capacity that remains. The deck-options session preview uses the
same queue builder. Instant workload forecasts follow the same rule: they select
due reviews, then new cards, then minimum reviews, and queue the minimum reviews
after the new-card mix. With **Show new cards before reviews**, the main queue is
new cards, due reviews merged with interday learning, then minimum reviews.
The split is recalculated at every queue rebuild. Reviews that become due during
the session are due reviews, so they are placed before the remaining new cards
when new cards are shown after reviews, and when the review limit also applies
to new cards they can reduce the number of new cards. They never make the result
worse than with the option off.

The deck-specific **Also honor subdeck minimums** option is off by default.
When enabled, the selected deck also enforces the minimum of each direct
subdeck. Each of those subdecks independently decides whether to enforce its own
direct children's minimums, allowing some branches to remain pooled while
others are subdivided. Each subdeck uses its own override or preset minimum.
**Apply this setting to all subdecks on
save** copies only the option to every descendant without changing their
presets or their other settings. More specific minimums are satisfied first,
so those reviews also count toward their ancestors' minimums before the
remaining parent-wide target is filled. This can add reviews beyond the parent
minimum when the subdeck minimums together require more.

Ancestor maximums still apply when **Limits start from top** is enabled, but
ancestor minimums do not apply while studying a subdeck. Deck browser counts
and Instant forecasts use the same selected-deck and recursive minimum rules.
Cards currently in a filtered deck's review or interday-learning queue count
toward their original deck's applicable minimums. This accounting is transient
and does not mark those cards as reviewed today. The deck's `other` metadata
stores the optional minimum under `jschoreels.rwkv.minimum_reviews_per_day`,
the temporary minimum and study day as `{limit, today}` under
`jschoreels.rwkv.minimum_reviews_today`, and the subdeck option under
`jschoreels.rwkv.respect_subdeck_minimums`. These settings survive legacy deck
serialization without changing shared presets.

Instant admits reviews once it has their RWKV scores. When the new-card gather order is `Ascending
retrievability (RWKV)` or `Descending retrievability (RWKV)`, queue scoring also
requests new-card inputs and the new queue gathers finite scored new cards by
RWKV retrievability in the selected direction. New cards without a current RWKV
score remain after scored new cards in ascending-position fallback order. These
gather modes are desktop-only in practice, because the RWKV score map is
transient desktop state.

The backend enforces the declared deck scope when it consumes a score map. A
map prepared for a parent deck can be reused while studying one of its
descendants, but a map prepared for an unrelated deck is ignored. Deck-count
adjustments likewise ignore scored cards that no longer belong to the declared
deck tree.

Installing RWKV queue scores or clearing an existing queue score map invalidates
the study queue. With RWKV-Instant ordering enabled, score-driven rebuilds
preserve how many cards from each side of the new/review mix have already been
answered in the selected deck and scheduler day. Fresh scores still determine
eligibility and ordering within each side, but repeated refreshes do not restart
the mix and postpone new cards behind the minimum daily reviews. This also
applies when an answered-card score patch or a newly satisfied repeat guard
requires a rebuild. Mixing progress is transient and resets when the study queue
is otherwise cleared, including deck changes and non-answer queue mutations.
An empty update with no installed queue score map retains the queue. Queue
preparation still clears the count-only cache, including when RWKV-Instant
ordering is disabled.

When a review-time queue refresh runs after the next question is displayed,
the reviewer temporarily shows an ellipsis for the review due count. After the
new RWKV score map is installed, the footer is updated asynchronously from a
fresh reviewer queue that preserves the already-visible card at its head. That
queue is retained for the following card instead of being rebuilt a second
time. A late refresh is ignored after the reviewer advances to another card.
Non-answer operations that change study queues, such as moving, rescheduling,
suspending, or restoring cards, discard transient scores and cached inputs and
advance a queue generation. Model work prepared before that mutation is
rejected when it tries to install.
If a new presentation of a card cannot obtain an RWKV prediction, it does not
attach metadata from an earlier presentation. A redraw of the same answer can
retain metadata matching the scheduling states already shown.
RWKV-Curve rebuilds only the four answer choices. Add-ons receive the current
state captured when Anki fetched the card, including its custom data and the
original elapsed time for a relearning step.

RWKV always uses the time since a new card was created only when predicting
retrievability before its first Learning review. The corresponding answer is
processed with elapsed time unknown, so creation time does not enter recurrent
state or affect later predictions. Historical calibration replay uses the same
split: its query sees creation time, while its answer-state update does not.
Cards whose retained history does not start with Learning do not use creation
time. The former deck-option toggle is hidden, and saved `false` values no
longer disable creation-time prediction. Explicit elapsed-source overrides
remain available to diagnostic replay tools.

If RWKV-Curve is enabled but `rwkv_review_instant_order_enabled` is disabled,
review-order retrievability settings do not use FSRS exact retrievability as a
fallback. Queue gathering treats the review order as normal due-day ordering
until RWKV-Instant ordering is explicitly enabled. This does not affect
answer-button scheduling: RWKV-Curve intervals are still used. If both options
are disabled, FSRS interval and queue behavior is unchanged.

When RWKV-Instant ordering and the `Relative overdueness` review order are
enabled, scored review cards are ordered by
`RWKV retrievability / resolved target retention`, ascending. The resolved
target is the per-card target carried with the transient score, including the
current Dynamic Desired Retention provider result, with the card or preset
target as a fallback. A score of `1` is at the card's target; lower scores are
further below it. This same priority is applied before review limits, when
selecting a daily-minimum card, during partial candidate refresh, and in RWKV
workload simulation.

When `rwkv_review_candidate_refresh_enabled` is enabled, queue refreshes can
reuse the existing transient RWKV queue score map as a stale priority queue.
After the first full update, Ascending Retrievability uses three quarters of
its window for the lowest saved R values. The remaining quarter rotates through
up to eight consecutive blocks immediately below those leaders in the ranking.
The block advances with each configured answer interval. Small pools fit in
one update, and the reviewer also includes the visible card. The Instant
workload forecast uses the same rotation.
Descending Retrievability prioritizes the highest saved R values. Relative
Overdueness prioritizes the lowest `retrievability / target retention`, and
other review orders prioritize the lowest raw R.
The [ascending-R backtest](rwkv-candidate-refresh-backtest.MD) compares both
the precomputed next card and the choice after the background update.
This accelerates frequent review-time refreshes while preserving the full
installed score map for cards outside the refreshed window. Those cards keep their
scores until they are answered or rescored by a later queue update. If the scoring
backend is busy, a synchronous refresh preserves the installed scores and targets.
Background reviewer updates share up to 250 ms of waiting for the model across
preparation, scoring and installation. This lets a short Card Info calculation
finish. If time runs out, the reviewer keeps the installed scores. A timed-out
candidate refresh also skips the full-deck fallback. Refreshes required before
showing the next card still wait for the model and check for stale results.

Deck tree review counts use the same eligibility rules when a current-day RWKV
queue score map is installed. Scored normal-deck review cards above target
retention, or cards blocked by a custom step or Instant repeat spacing, are removed from review counts even if FSRS says they are due. Scored
future review cards below target retention are added to review counts. Cards
already in filtered decks remain due based on filtered-deck membership and are
not re-filtered by RWKV eligibility. Before a RWKV queue score map has been
prepared, deck tree counts continue to show the normal FSRS due counts. The
selected-deck overview prepares and installs the current deck's RWKV queue score
map before rendering its counts when resident or locally cached state is
available. While the scoring backend is busy, the overview displays an ellipsis
in the review count and retries while the overview is open. An ordinary
overview count query never starts a full historical
replay. If the state is cold or profile startup is still restoring it, counts
remain responsive, recovery is scheduled separately, and the pending review
count is shown as an ellipsis when recovery was already requested. The overview
refreshes after recovery finishes. The deck browser renders its initial tree
without waiting for model inference. Once any reviewer queue refresh completes,
the deck browser scores disjoint RWKV-enabled deck scopes one at a time. Model
scoring runs without collection access, and
each completed scope supplies transient count-only caches for its deck rows so
the visible counts can be updated incrementally. Predictions are reused for
each descendant, but every deck row applies its own study-scope repeat rules
and intervening review history. Parent counts are evaluated independently of
their children's displayed counts: a parent requiring six intervening reviews
can show zero while a child requiring two shows one. The uncapped review total
used by daily-limit labels follows the same scope, so different repeat
eligibility is not presented as a daily-limit restriction. The reviewer's bottom
bar shows the same uncapped total in grey beside the green review count when
the total is larger, for example `157 (/959)`. It includes the selected deck's
subdecks and updates after answers and RWKV queue refreshes. While the review
count is pending, the total label is hidden until fresh counts are available.
The deck browser processes the selected scope first. While a scope is pending,
its deck and descendants show `…`. If RWKV is busy or restoring its state,
the list retries automatically while it is open. A successful calculation
replaces the ellipsis with the RWKV count. If the calculation fails, the
affected rows show `?` with the stored due-date count in the tooltip. Leaving
or refreshing the deck browser, or unloading the profile, cancels queued
preparation and later UI updates, and preparing a reviewer queue clears the
count-only cache. This keeps startup responsive while allowing every displayed
RWKV scope to converge to its RWKV eligibility counts before the reviewer is
opened.

For deck list summaries, the GUI hook
`deck_browser_did_update_counts(deck_browser, new_count, learn_count, review_count)`
publishes root totals on the main thread after the initial render and when the
background count refresh finishes for that page. Add-ons can use these values
directly. On the overview, `OverviewContent.deck_id` identifies the displayed
deck. Run any additional collection reads in a `QueryOp` and discard the result
if the user has left the page.

RWKV-Instant review counts also show how many reviews the daily limit still
allows today, for example `50 (≤100)`. The grey `(≤N)` label appears beside the
review count in the reviewer's bottom bar, the deck overview and the deck list.
N is the review count plus the review slots the deck's daily review limit still
leaves after the cards studied today and, when new cards count toward the review
limit, the new cards shown. In the deck list each RWKV-Instant row uses its own
study scope and limits. The tooltip explains that more cards can become due as
recall drops; in the reviewer and the overview it also says how many due reviews
are waiting for spacing between reviews. The label takes the place of the `(/N)`
total in the reviewer and the deck list. It is hidden when no slots remain,
while the review count is pending, when due counts are turned off (reviewer and
overview), and when the daily review limit is effectively unlimited: 9999 or
more, the setting's maximum, including the limit of any parent deck that
applies. Cards reviewed earlier today in a deck where same-day reviews ignore
the review limit use no review slots, so more reviews than N can still happen. N
is a ceiling set by the limit, not a forecast of how many cards will actually
drop below their retention target.

When the desktop Dynamic Desired Retention provider is available, RWKV review
inputs are resolved before queue scoring or RWKV rescheduling predictions are
made. Batches use its bulk API; single-card work uses its single-card API when
available, with the bulk API as a fallback. When the add-on's review-session
cache is enabled, bulk matches can reflect earlier review state until the session
ends. Searches with a required `cid:`
filter prepare exact FSRS metrics only for those cards; searches that do not
require specific IDs retain collection-wide preparation. The resolved target
retention is carried with each transient queue score, so Rust queue gathering
and deck counts compare RWKV retrievability against the same target the desktop
scorer used. RWKV reschedule requests also persist the resolved desired retention
to the card together with the new interval and S90 value. When the provider
reports that its rules changed, RWKV discards resolved targets and transient
scores, rejects in-flight work prepared with the old rules, and refreshes the
current screen's study queues and due counts.

In one benchmark on a copied collection with 7,449 review candidates, one search
rule and three field rules, the warm median for ten one-card Dynamic Desired
Retention lookups fell from 141 ms through the bulk API to 0.25 ms through the
RWKV single-card path. Full-deck rule resolution remained 316 ms in that run,
while prediction with the earlier SM72 cool-down from epoch 15 took 40 ms.
These are separate stage timings, not measurements of the complete delay
between reviews.

In separate five-pass measurements on the same copy, building fresh queue inputs
and predicting with the earlier SM72 cool-down from epoch 15 took a median of
470 ms without the add-on's session cache and 161 ms with it warm; Dynamic DR
resolution fell from 262 ms to 11 ms.
The target-retention results matched in this unchanged collection. These timings
exclude score installation and the UI transition, and the first session refresh
still populates the cache.

Queue loading now applies Dynamic Desired Retention targets as native response
rows are converted to review inputs, avoiding a second copy of changed inputs,
and uses a bounded cache for the stable preset ID conversions.
In 12 alternating warm measurements with session-cached rules on the same copy,
input preparation and prediction with the earlier SM72 cool-down from epoch 15
fell from a median of 157 ms to 117 ms; the non-provider, non-model portion fell
from 114 ms to 73 ms. All 7,449 inputs and predictions matched when the old and
new paths used the same frozen response.
These figures also exclude score installation and the UI transition.

## Stats And Search

Ordinary graph requests return their available statistics immediately when
RWKV warm-up is pending. The response marks RWKV scores as pending and the
stats page retries every two seconds. Searches that use RWKV retrievability
or due properties still wait for warm-up because their matching cards depend
on those scores. Browser and filtered-deck preparation retain their existing
waiting behavior.

When the desktop stats page requests graph data, Anki may install transient
per-card RWKV retrievability scores for cards in the stats search. Recent
current-day Stats snapshots are keyed by their exact search text so concurrent
graphs cannot replace one another before rendering. A Stats graph and its
`prop:rwkv:r` or `prop:rwkv-curve:r` filter use only the matching Stats
snapshot; Card Info and review-queue scores cannot change which cards that graph
selects. Cards without a matching score do not match an explicit RWKV
property. `prop:r` is always the exact FSRS retrievability.

Browser searches using `prop:rwkv:r` or `prop:rwkv-curve:r` prepare a fresh,
search-scoped score snapshot before running the final query, so their results do
not depend on a previously selected deck, Card Info, Stats, or background deck
count calculation. Cards without an applicable current prediction do not match
the explicit RWKV property.

Searches support two explicit RWKV due predicates, and `is:due` follows
RWKV-Instant per card:

- `is:due` keeps its learning and day-learning branches. A review card uses
  `is:rwkv:due` below when its home preset (original deck for a card in a
  filtered deck) has `rwkv_review_instant_order_enabled` and the search's
  prepared scores include the card; otherwise it uses its stored due date or
  review step. RWKV-Curve-only presets keep due dates. The deck-wide daily
  minimum is not added. Without a preset that enables RWKV-Instant, `is:due`
  does not prepare RWKV scores.
- `is:fsrs:due` is the previous `is:due`: stored due dates and review steps
  only.

- `is:rwkv:due` matches review cards whose source deck has
  `rwkv_review_instant_order_enabled` and whose fresh RWKV-Instant score passes
  the same target-retention, same-day, and repeat-spacing eligibility rules as
  the review queue. The deck's daily review minimum is
  not applied because it is not an intrinsic per-card due property. Once
  matching cards are moved into a filtered deck, however, their outstanding
  filtered reviews count toward the source deck's floor as described above.
- `is:rwkv-curve:due` matches review cards whose source deck has
  `rwkv_review_enabled` when the scheduler-day elapsed time since the last
  review has reached the current/query RWKV-Curve interval at the resolved
  target retention.

Desktop filtered-deck creation and rebuilding, and custom study of due cards,
detect these predicates (and `is:due` when a preset enables RWKV-Instant), warm
the RWKV backend, and prepare fresh scores before the final search. Cards
without a fresh applicable prediction do not match either predicate. Candidate
discovery temporarily broadens the RWKV-dependent predicates, including
`is:due`, so future cards that the model considers due are not omitted before
scoring.

Each search uses only scores prepared for it. Browser and `find_cards` searches
use the newest score snapshot whose normalized search text equals the search;
the snapshot must carry RWKV-Instant inputs (`instant_due`) for `is:due` and
`is:rwkv:due` to use it. The Browser prepares one before running a search with
`prop:rwkv:r`, `prop:rwkv-curve:r`, `is:rwkv:due`, `is:rwkv-curve:due`, or (with
an RWKV-Instant preset) `is:due`; if preparation does not finish, the search
still runs, `is:due` uses due dates and the RWKV predicates match nothing.
Filtered-deck preparation publishes its scores under a reserved key; the next
build takes them for all its filters, and later builds do not reuse them. Other
searches (for example FSRS preset rules) find no snapshot. A search that needed
RWKV-Instant scores but found none logs one INFO line when such presets exist.

Known differences from deck-list counts: the deck list applies the selected
deck's preset to every card in its tree, while searches use each card's home
preset; the deck list leaves out cards currently in a filtered deck, while
`deck:X is:due` includes them through their original deck; and the deck list
counts intervening reviews over the selected deck's tree, while search scores
count them over each card's home deck tree.

Filtered-deck preparation waits on its collection worker for concurrent RWKV
predictions to release the resident backend, then holds that access through
scoring and score publication. Blocking filtered-deck preparations share work
with one another, separately from nonblocking Stats preparations that may
return pending. If the captured RWKV state changes while waiting or a prediction
fails, the operation still aborts before creating or rebuilding the filtered deck.

Failed filtered-deck preparation logs warnings through `aqt.rwkv_scheduler` in
the normal application log output. `RWKV filtered-deck preparation failed`
identifies the operation, deck id/name, rescheduling setting, and both configured
filters with their queries, limits, and order names, including zero-limit filters.
The accompanying `RWKV filtered-deck scoring stopped` warning identifies the
reason. Score preparation failures also record the phase, status, backend type,
warm-up pending flag, expected/current model state generations, and elapsed time.
Candidate search construction failures record the searches and traceback.
Reasons distinguish `backend_busy`,
`state_changed`, `state_unavailable`, `warmup_not_ready`, and
`candidate_search_failed`; unexpected errors retain their traceback and scoring
phase. A state change is not attributed to sync unless separate evidence identifies
it. Debug logs also show preparation start/completion, with `not_required` when
the filters do not need RWKV scores. Include these messages together when reporting
a rebuild failure so the effective deck settings can be compared with the reason.

Card Info refreshes its score through the RWKV review-candidate prediction path
each time it renders instead of reusing a score installed by Card Info, review
queue ordering, or stats graphs. It then installs the refreshed card-specific
RWKV-Instant and RWKV-Curve scores in the shared active cache, so their explicit
Browser properties use the latest Card Info values. Queue and stats requests
batch many cards; Card Info sends a one-card batch. When current scheduling
states are available, Card Info uses them directly so Filtered cards report the
same Curve and S90 values as their rendered answer buttons; bulk card-state
reconstruction is only a fallback. The stateful prediction memo may reuse that query only
while the RWKV state and the card's complete query input remain unchanged; an
answered review clears the memo before the next Card Info refresh.

Current-card Review, Relearning, and Filtered RWKV queries derive both elapsed
days and elapsed seconds from the card's stored `last_review_time`, so an early
review cannot combine its scheduled interval with its wall-clock elapsed time.
If that value is missing, the backend falls back to the scheduler's latest
eligible revlog lookup for the card. Rated manual review rows are treated like
normal review rows; reset rows, reschedule rows, and other non-answer rows are
not used as the last review. If neither source exists, the query leaves current
elapsed unknown instead of inferring it from `due - ivl`.

Card Info also simulates Again, Hard, Good, and Easy independently from one
shared RWKV baseline state. The embedded runtime branches directly from the
locked resident state and restores the card's feature state after each answer,
so this one-card operation does not serialize the collection-wide cache.
**R After Review** queries the simulated state with zero elapsed days and
seconds. **R After 10min** queries the same simulated state with zero elapsed
days and 600 elapsed seconds. These rows report RWKV-Instant predictions after
each hypothetical answer; they are separate from the RWKV-Curve predictions
used for answer-button intervals.

When the selected model folder has the optional answer-time head
(`time_head.f32.bin`, bundled with `sm92` and `sm72e25`, each trained on its own
frozen model), Card Info also shows
**RWKV : Answer Time by Button**, the predicted median answer time if the next
answer is Again, Hard, Good or Easy, and **RWKV : Expected Answer Time**, the
median over the four answers weighted by the answer-button probabilities, with
the chance of answering under 3.9 seconds if the button is Good. **RWKV : Time
Under (if Good)** also shows that conditional chance at 2, 4, 6, 8, 10, 15, 20
and 30 seconds. Card Info's **RWKV Recall Within Answer Time** graph shows the
predicted chance that the next answer is recalled and takes less than each time
limit (Again counts as forgotten; Hard, Good and Easy count as recalled).
The Hard-or-better line is identical to Success; Good or better includes Good
and Easy, while Easy includes only Easy. Each line is a joint probability of
the indicated outcome and answering within the time limit. These lines rise
toward their overall outcome probabilities; a low Easy line can mean Easy is
unlikely, rather than that it takes longer. The graph is
not an estimate of the effect of answering faster. It starts at zero and the
lines can only rise as the time limit grows.
The head supplies 16 time bins per grade; thresholds inside a bin use linear
interpolation in log time, matching the median's within-bin assumption. The
graph combines those per-grade time probabilities with the active RWKV button
probabilities shown in Card Info, so in paired mode its grade weights come from
the Instant model. It appears only when both the answer-time prediction and
button probabilities are available.
The head reads the frozen small
model at the query (the residual after the input encoder and after each of the
four layer rounds, layer-normalised, and the Instant head's hidden layer) and 26
causal features of the canonical RWKV history: the card's last three recorded
answer times, review count and last grade, the collection's running median time
per grade, the previous answer time, a running average, elapsed days and the
review count. The rows appear only for a card whose previous review was on an
earlier day; new cards and cards already reviewed today have none. The history
features come from one native pass over the canonical history
(`RwkvAnswerTimeHistoryFeatures`), cached until the review log changes.
Scheduling, queue order and every other prediction never read the answer time;
a model folder without the head file loads and behaves exactly as before.

For RWKV-Curve-enabled cards, **RWKV Curve Next S90** reports the Curve S90
predicted for each hypothetical answer, while **FSRS Next S90** reports Anki's
FSRS S90 from the unmodified scheduling states for the same four answers.
Learning and relearning steps may therefore show a short answer-button delay
even when their underlying next S90 is much longer.

Search Stats Extended can also request an isolated historical RWKV Memorised
build through `aqt.rwkv_scheduler`. The build uses a separate embedded runtime,
replays existing-card answers in scheduler-day order, and batch-queries active
cards after each completed day. It exposes card-day progress and selected-search
daily aggregates while running, so the add-on can extend its RWKV graph from
oldest to newest without mutating the active reviewer runtime. The add-on owns
the compact per-card UInt16 cache in the profile-local retrievability sidecar;
Anki returns the completed packed series and a producer identity covering the
model, scheduler day, relevant RWKV feature settings, replay semantics, and the
chained canonical-history digest. When a ready state cache matches the live
retained-history sentinel, the identity reuses its already validated digest;
otherwise Anki rebuilds the canonical history before accepting a cached result.
When that producer configuration is unchanged and review history has only been
appended, Anki can reuse the completed cache through the day before the first
new answer. It reconstructs recurrent state by replaying answers through the
reused prefix without repeating the cached card-day predictions, then replaces
the affected day and computes later days. Model or feature-setting changes, or
non-append changes within the cached review prefix, still require a full build.

For the add-on's per-answer recall-gain graph, the packed native replay also
exposes a post-answer prediction for each answered row. It queries the updated
recurrent state with zero elapsed time without advancing that state a second
time. The add-on pairs this with a separate pre-answer replay. Both passes use
an isolated runtime; the post-answer query uses the existing fast recurrence
projection, so tiny floating-point differences from scalar queries are possible.

## Answer Button Intervals And S90

When RWKV-Curve is enabled and the desktop RWKV backend is available, the
reviewer computes each answer button by simulating that rating from the current
RWKV state. The embedded runtime evaluates the current query plus hypothetical
Again, Hard, Good, and Easy answer states. Each hypothetical answer state
returns an RWKV-Curve. Anki evaluates that curve and uses it to find the
interval at the target retention for that grade. The Small and Tiny models
(and SM40) use their monotonic power-mixture curve with the constant 1e-5 logit
residual, as in the published reference; they have no learned ahead correction.
The Big two-head models (architecture.json `"ahead_residual": true`) add their
learned piecewise `ahead_logits` residual to the exponential mixture, as the
training code's scorer does, and since 2026-12-09 the app uses it too (before,
it ignored the residual and scheduled about 0.2% worse in curve LogLoss than
the published Big curve; reported by mcgrizzz in
[anki-rwkv issue #5](https://github.com/JSchoreels/anki-rwkv/issues/5)). The
residual alone can make retrievability rise with elapsed time, so above 1 day
`predict_curve` applies a monotone rule: a running minimum on the grid "1 day,
then the residual knots above 1 day", with the residual held at its cell's left
value while it rises. The curve then never rises after 1 day, exactly in
float32; at or below 1 day it is the scored residual curve. The definition is
anki-rwkv `release/package/big/reference/app_curve.py`. The interval is the
first sampled downward crossing of the target; if the curve never reaches the
target, the configured maximum interval is used.

**Enforce Again ≤ Hard ≤ Good ≤ Easy intervals** is enabled by default. It keeps
`Again <= Hard <= Good <= Easy` for both the target-retention intervals and the
per-grade S90 values. When neighboring RWKV predictions conflict, Anki replaces
the conflicting estimates with their shared average until they are in order,
then chooses the intervals from those adjusted estimates. This is the Pool
Adjacent Violators Algorithm (PAVA). With per-grade Dynamic DR targets, Anki
applies the same balancing to each prediction's distance from its own target.
Disabling the option uses the raw, independently calculated RWKV-Curve
crossings.

The target retention is the scheduler's desired retention for the card. If
Dynamic Desired Retention is active for the scheduling states, RWKV receives the
per-grade Dynamic DR targets and uses the matching target for Again, Hard, Good,
and Easy. Otherwise it uses the resolved preset desired retention, with
deck-config desired retention and `0.9` as fallbacks.

When a compatible Dynamic Desired Retention add-on supplies answer-button grade
rules, each configured rule replaces that grade's target before RWKV-Curve is
queried. Unconfigured grades retain their native Dynamic DR or base targets.
The add-on leaves the resulting Curve intervals intact and applies any field
interval bounds afterward. If Curve cannot supply all four answer intervals,
the normal FSRS fallback continues to apply the grade rules.

The same per-grade RWKV-Curve is also evaluated at `90%` retrievability. That
interval is the RWKV S90 equivalent. The selected answer's S90 is written to the
card memory-state payload as `memory_state.stability`, which is the user-facing
S90 field consumed by stats and Browser stability views. Existing FSRS
`memory_state.stability_internal` values are not overwritten by the RWKV S90
write. If the card has no FSRS state yet, Anki derives the complete state for
the card's resolved preset whose S90 matches the RWKV value.

The deck cogwheel's **RWKV** submenu supports rescheduling either the selected
deck tree or all decks. Both operations update the stored RWKV memory state,
first warming or restoring the local RWKV state cache and then querying RWKV
for normal review cards in the requested scope, filtered to RWKV-enabled deck
configs.
Full interval/S90 predictions use a fixed batch size of `128` to bound the
transient recurrent-state memory used by this operation. It uses the
current/query RWKV-Curve, not a
hypothetical answer-button curve, to compute the target-retention interval and
the current S90 value. The backend applies those values to the card without
writing a review-log entry: `memory_state.stability` is updated to the RWKV S90,
existing `memory_state.stability_internal` is preserved (or a matching complete
state is created when absent), and the review interval and due day are
recomputed from the card's last review day. New, learning,
relearning, suspended, and filtered cards are not changed by this maintenance
action.

Deck Options exposes an experimental desktop-only FSRS/RWKV workload comparison
that requires a usable local RWKV state cache. Both schedulers begin with the
same eligible RWKV-enabled new and review cards from the selected search,
including their current due dates, FSRS parameters, and memory states. The
comparison runs each scheduler separately against its own simulated learner,
using the same learner model for both. When the scheduler and learner use the
same model, their identical state is shared within that run. Choose an FSRS-based
or RWKV-based learner: each is a model of recall, not a measurement of the
future, and a learner may favor the scheduler based on its own model. Review
both learner choices before drawing conclusions. Missing or invalid FSRS memory
states are estimated from the card's SM-2 interval and, where supported, ease; the interface
reports how many sampled cards required estimates.

The steady scenario uses the learner's predicted recall. Other scenarios adjust
that recall probability for both schedulers: a temporary 15-percentage-point drop
or 10-point improvement during the middle third of the simulation, or a
15-point drop from the end of the first third onward. Probabilities are clamped
to 0–100%. These are illustrative changes in performance, not calibrated
predictions. An answer's success or failure follows the adjusted learner
probability, with the Hard/Good/Easy mix and average time per grade derived
from historical data where available. A new card's first answer uses an 85%
baseline before the scenario adjustment. The same card and review ordinal use
the same random quantile in both simulations even if review dates differ; each
additional paired run uses a different seed. RWKV updates its recurrent state
after every simulated answer, and the resident state is never changed. Both
models score each scheduler's exact simulated answer history, so the scoring
model can be changed after a run without changing its answers, time, or review
count. Each model's memorized gain is relative to its own no-target-review
baseline; neither score is an observed future outcome.

The preceding 365 complete days of retained review history provide fixed
background activity for RWKV. Reviews of sampled target cards are excluded;
reviews of other cards in the selected deck and outside it are included. The
historical daily pattern repeats for simulations longer than one year, and the
first background answer for each card uses elapsed time from its latest real
answer, and the card's latest known identity and preset route. Historical
learning-start events are replayed as reviews of already existing cards. The
same background is interleaved with target answers in both policy
runs and replayed in the no-target-review baseline. Each day's target answers
are spaced evenly through that day's recorded background order; their exact
time of day is not modeled. Its answers and costs do
not count toward the selected deck's results. The recorded grades and timing
are an assumption about future activity: background scheduling, the effects of
performance scenarios on other cards, and the effects that applying either
policy to every unsampled card would have on shared state are not simulated.

The comparison defaults to a 250-card sample, a 10-percentage-point retention
step from 30% through 99%, and one paired run. Sample selection is deterministic
and results are scaled to the eligible population; scaled fractional daily
limits are distributed over days. Use sample cap `0` for all eligible cards,
step `1` for every retention point, or more paired runs to reduce random noise;
these settings can take substantially longer. The graph can still be jagged:
review counts are actual simulated counts, not forced to rise with retention.
Optionally compare both answer models in one operation. It reuses the prepared
sample, starting RWKV state, grade-time model and background history for both,
and runs both schedulers and both memory estimators for each answer model. The
agreement table compares the schedulers' net memorized gain per hour at the
same requested retention. It shows a winner only when all four answer-model and
memory-estimator combinations agree; differences displayed as 0.0% are ties.
If a scheduler has no review time, or FSRS's net efficiency is nonpositive,
the corresponding percentage is unavailable. The table defaults to showing
retentions of at least 50%; its minimum can be changed without rerunning.
Change the horizon and simulate again to add another row; each row records its
own run and preset rather than combining independently prepared simulations.
Agreement shows the direction of simulated averages, not statistical significance
or proof of an advantage with a real learner. Both-answer-model runs take longer.
Graph hover comparisons use the same requested retention, which can yield
different simulated memory. A separate time-saving range matches each FSRS point
to the cheapest tested RWKV point with at least as much simulated memory; it
excludes unmatched targets and does not interpolate between tested retentions.
Choosing the cheapest point can make this range optimistic when runs are noisy.
The Efficiency view measures memorized gain per hour relative to a shared
reviewless baseline and can be negative.

Independent retention and seed runs may execute concurrently, up to four at a
time. The concurrency limit uses a conservative 256 MiB estimate for the
workers' copied features and recurrent states, including the background cards,
and falls back to one run when the estimate is larger. This is
not a cap on total process memory: the resident model and state, temporary
inference allocations, and estimate error are additional. Results are combined
in a fixed order, and the progress callback can still cancel a running comparison.
Long stretches of background reviews are replayed in batches, preserving their
order and recurrent state while avoiding unused answer-head computations.

This is a day-level approximation over the selected cards, using the same review
and new-card limits, approximated review order, maximum interval, leech setting,
and grade costs for both policies. New cards are introduced after reviews each
day, without modeling the new/review mixing setting. It does not model separate learning or relearning
steps, easy days, additional synthetic new cards, dynamic desired retention,
changes of preset, background scheduling changes, or the live
RWKV-Instant queue. Intervals are rounded to whole days without live scheduling
fuzz. The comparison does not establish which scheduler performs better for a
real learner.

The standalone RWKV workload simulator remains available. Its sample cap
defaults to `250`, its retention step to `1`, and its state stride to `1` so it
updates recurrent state after every answer. Larger strides can be selected for
faster approximate runs, but can substantially alter results. Its embedded Rust
runtime operates from resident warmed state, and a development backend without
that simulator falls back to the Python loop. Optional smoothing applies a
centered moving window to neighboring retention points. Both simulator paths
report progress while running.

### Recall Projection (add-on API)

The recall projection answers "what would each card's recall be in 1 hour, 3
hours, tomorrow, ... if I stopped reviewing now?". It scores the cards matched
by a search with the current resident RWKV state at several future times. It is
a backend for add-ons such as RWKV forecast, which previously rebuilt this from
private helpers on the collection executor.

**Python entry points** (`aqt.rwkv_scheduler`, both return JSON-able data):

- `rwkv_recall_projection_available(mw=None) -> bool`: capability check. False
  when the RWKV backend is not running. Check
  `hasattr(aqt.rwkv_scheduler, "project_rwkv_recall")` first for older builds.
- `project_rwkv_recall(mw=None, *, search="is:review -is:learn -is:suspended
  -is:buried", offsets_seconds=(0,), cancel_event=None) -> dict`: blocking.
  Call it from a background thread that does not hold the collection executor,
  such as a plain thread or `mw.taskman.run_in_background(...,
  uses_collection=False)`, like `forecast_rwkv_workload`. A call on the main
  thread raises `RuntimeError`. Invalid offsets raise `ValueError`.

**Offsets.** `offsets_seconds` holds 1 to 16 entries, each an integer number of
seconds after now (0 to 2^32 - 1) or `None` for the next day rollover
(`col.sched.day_cutoff`), which resolves to the next whole second at or after
the cutoff (at least one second). For each
offset the card's query input moves forward: its elapsed seconds grow by the
offset, and its elapsed days and scheduler day number grow by the number of
rollovers crossed (0 before `cutoff`, then 1 plus one per further 86,400
seconds). Missing fields stay missing. Offset 0 scores the unshifted input, so
it equals the card's current RWKV recall. The model state is never updated.

**Status.** Every result has a `status`:

- `"ready"`: the projection below.
- `"pending"` with `reason`: the resident state is not ready. `warmup_pending`
  means a warm-up or cache restore is running; `state_cold` means no cached
  state could be restored; `state_unavailable` means the state changed while
  it was being captured. The call returns at once: it restores a valid state
  cache when one exists, but never starts a full historical replay and never
  waits for a running warm-up. Try again later.
- `"unavailable"` with `reason`: no backend (`backend_unavailable`), no open
  collection (`collection_unavailable`), the inputs could not be loaded
  (`inputs_unavailable`), or the backend cannot score them
  (`scores_unavailable`).
- `"stale"` with `reason` `state_changed`: an answer, sync, undo or model
  change made the captured state stale during the run. Nothing partial is
  returned.
- `"cancelled"`: `cancel_event` was set; it is checked between chunks.

**Result** (`status` `"ready"`):

```json
{
  "status": "ready", "taken": 1800000000.5, "offsets_seconds": [0, 3600, 7199],
  "cards": [
    {"card_id": 1, "deck_id": 100, "target_retention": 0.9,
     "recall": [0.93, 0.92, 0.91]}
  ],
  "elapsed_ms": 812.0
}
```

`taken` is the epoch time at which the inputs were loaded; offsets are relative
to it. `recall` has one value per offset (`null` when the model gave none).
Cards without a recall at the first offset or without a target retention are
left out. `deck_id` is the card's deck in its review identity; the target is
the preset's desired retention, with Dynamic DR resolved as for `is:rwkv:due`.

**Cost and concurrency.** One model query per card per offset: 4 offsets over
10,000 cards is about 40,000 queries. Scoring runs per offset in chunks of 128
cards. Each chunk takes the backend's prediction lock, waiting for it when a
reviewer answer holds it, so an answer waits for at most one chunk and the run
does not fail because the backend is busy. The collection is read only to load
the inputs. Concurrent calls with the same collection, search, resolved
offsets (`None` keyed by the absolute rollover time) and state generation share
one in-flight computation; each caller gets its own copy. Results are not
cached beyond that. A debug log line summarizes each call (status, cards,
offsets, chunks, lock waits, whether it was shared, elapsed time).

**Example measurement.** In an offscreen macOS run on a copy of a collection
with 8,747 review cards, a forecast add-on requested four time points and
refreshed the deck list three times. A trivial collection task was submitted
every 250 ms while the scenario ran. With the add-on's legacy path, 6 tasks
completed and the longest wait was 19.2 seconds; with the new API and the
add-on's separate refresh fix, 80 completed and the longest wait was 1.1 ms.
The scenarios took 39.61 and 20.07 seconds respectively. This measures one
collection and computer, and requires the updated add-on as well as this API.

### Workload Forecast (dashboard and add-on API)

The RWKV dashboard and Search Stats Extended call the same background forecast
API. The graph starts with the rest of today. Instant shows the central answer
scenario and shades the ranges between ranked daily outcomes. The total range
uses the lowest and highest whole-path totals. Curve shows the daily mean.
With three Curve paths, the estimated range is one sample standard deviation
on either side of the mean, clipped to the simulated extremes recovered from
the 1st, 50th and 99th percentiles. With five or seven Curve paths, the dashed
line is the median and the shading spans the 5th to 95th percentiles.

**Average R of reviews** and **Total memorized** are levels, not counts, so the
graph zooms in on their range and does not add up the days. The header shows
average R over the period, weighted by reviews done, and the change in memorized
cards from the end of today. Days without reviews have no average R.

**Maximum reviews/day** replaces the review limits for one projection without
changing the collection. It covers every preset, deck override and today-only
limit in the forecast, so no subdeck keeps a lower limit. With a selected study
deck, the limits of the decks above it are lifted. With **All Decks**, the limit
is shared by all deck trees. Reviews already done today count toward it. Daily
minimums, new-card limits and the options that let new cards or same-day reviews
ignore the review limit keep working as configured. With an override, Curve uses
the shared limit tree even without a study deck, so parent new-card limits apply
too.

**Instant algorithm.** When the search includes a deck studied with
RWKV-Instant, each path starts from the resident Instant model state and
simulates the actual matched cards. Each simulated day samples one complete
study day from the previous 365 scheduler days with at least two answers. Its
answer timestamps set the session timing, and its Hard/Good/Easy shares
set the successful-answer mix; the current Instant recall probability decides
whether an answer is Again. If the recorded day has no successful answers, the
overall historical successful-answer mix is used. If more answers are needed
than were recorded, the simulation continues at that day's median gap of at
most one minute (or one second if no such gap exists), until the day ends.
Day 0 starts no earlier than the current time. Missing usable historical timing
or successful answers is reported instead of inventing a session. When no card
is selectable, a gap of at least 30 minutes between recorded answers marks the
start of the next simulated session; shorter gaps are not treated as new
sessions after the queue has emptied.

Instant review eligibility uses the model's current prediction and target,
including future-due cards and the daily minimum's pull-forward rule; the
untrained Instant-only curve head is not used. The selected study deck's review
minimum, its recursively enabled subdeck minimums, each deck's maximum, today's
counts, and the new-card limit and **New cards ignore review limit** setting
are applied through Anki's limit tree. When the study preset enables **New cards
ignore minimum reviews**, new cards reserve their limits before the daily-minimum
pass and the minimum reviews are queued after the new-card mix, as in the live
queue. A selected deck's ancestor maximums
participate when **Limits start from top** is enabled. A search spanning
independent deck trees applies each tree's maximums separately. Cards in
non-Instant trees retain normal due-date eligibility. For a search spanning
trees, cards in Instant-enabled subdecks use Instant eligibility even if their
top-level deck uses another preset. The selected study deck sets the queue
order, mix and refresh policy when it is in scope; otherwise the first tree in
name order supplies that policy. Reviews use the configured
refresh interval, candidate window and precomputation setting; queued scores
can stay stale as they do during study, but the simulated answer probability is
evaluated at the answer time. A precomputed card is checked against the
remaining deck and parent limits before it is answered. Paths run concurrently within the workload state
memory budget and support cancellation. The forecast reuses bounded decoded
copies of compressed card and note states across paths and retains a bounded
number of decoded per-path updates. It also reuses new-card ordering when the
gather order does not depend on retrievability. These caches do not change the
selection or compressed-state precision.

**Small refreshes.** The configured refresh would rescore the whole candidate
window, or every review, after each simulated answer. Forecasts instead do that
at the start of each day, when 16 answers have passed since the last full
refresh, and before concluding that no review is left. Refreshes in between only
rescore the first 32 queued reviews and the 32 Instant reviews closest above
their target (without these, reviews could leave a short queue but not enter
it). The recall that decides each answer and the reviews due at the end of the
day are still computed exactly. The Rust setting is
`approximate_refresh_answers`; 0 makes every refresh full.

Measured on 2026-12-24 (M1 Max, three paths, SM113, a 1,024-card window after
every answer), simulation time without preparation:

| Forecast | Full refreshes | Small refreshes |
| --- | --- | --- |
| 9,151-card deck, 7 days | 9.0 s | 3.0 s |
| 9,151-card deck, 30 days | 38.1 s | 13.1 s |
| 28,980 cards in all decks, 7 days | 22.8 s | 8.4 s |

Paired by seed, the mean difference (± standard error) on the deck over 20 seeds
was +3.6 ± 2.1% due, -0.3 ± 0.6% lapses and +0.2 ± 0.3% study time, against a
seed-to-seed deviation of 14%, 4% and 10%. Over all decks (12 seeds), due, lapses
and time were within one standard error, done was -0.9 ± 0.4%, and new cards were
overestimated by 16 ± 5% (about 21 in the week). Going back to full refreshes
while a new card is queued did not reduce that bias and took 18 s.

One local macOS measurement (2026-11-07), using an all-collection search on a
copy with 28,925 matched cards and resident SM57 state warmed from 225,482 reviews at the
default INT4-card/INT8-note precision, compared the same seeded two-day path
with a full refresh after each answer. The forecast took 66.5 s before and
45.7 s after the cache and queue changes (31% less), with identical complete
output. This is one measurement, not an estimate for a 50-path forecast.

Each path also logs per-phase wall time at debug level (`RWKV Instant forecast
path phases`). On a synthetic 10,000-card benchmark (`cargo run -p anki --release
--features bench --example instant_forecast_bench`), scoring the queue after
every answer took about 98% of path time. Per-queue card indexes and skipping
the answered card's score, when a full refresh rescores it before any read,
leave the output byte-identical but remove only a small part of the remaining
time. The calibration replay that estimates the forecast's recall bias is cached
per history digest, runtime and state generation, so repeated forecasts do not
replay the whole history again. Calibration does not read today's answers and
later answers do not change earlier predictions, so the cached replay also serves
a history that only gained answers today, with the same result.

The replay is also saved as `forecast-replay-v1.bin` in the `rwkv-state-cache`
folder, so the first forecast after a launch can skip it. The file holds review
IDs and predictions for the last year, and is used only by the build, models and
state precision that wrote it, when the current history starts with the saved
one. A custom model (`ANKI_RWKV_MODEL_PATH`) is never saved. Deleting the file
only costs one replay.

A cached or saved replay may miss the answers of up to three finished days,
which calibration then skips. A new replay follows on the fourth day. On a
229,798-review history (2026-12-25), missing three of 337 days changed the
outcome spread from 0.8224 to 0.8218 and left the fitted answer times within
0.1 seconds.

New, learning and relearning cards use Anki scheduling states and the preset's
FSRS or SM-2 settings. Intraday learning does not consume a review limit;
interday learning does. Future Dynamic DR targets are held at their initial
resolved values. An Instant deck can use RWKV-Curve as its fallback due-date
calculator. The forecast uses Instant eligibility and keeps the simulator's
FSRS or SM-2 interval updates without recalculating Curve fallback dates.

**Mixed Instant and Curve decks.** Both schedulers share one simulated study
day, including the queue, timing, applicable parent limits and answer history.
Instant predicts recall for every answer. A date-driven Curve card waits for
its stored due date. After each answer, Curve computes new intervals from the
simulated history and the card's retention targets. With FSRS enabled, these
unrounded intervals go through the reviewer's learning-step and interval rules.
With SM-2, the simulator keeps explicit steps and applies whole-day Curve
intervals to reviews. With two separate models, each simulated answer updates
both models' private copies of the history. The graph and API use the Instant
scenarios for the combined forecast.

Suspended and filtered cards, reviews outside the search, sibling burying, future collection changes, load balancing,
and custom review-fuzz settings are not modeled. A run may be slow when it
must refresh a large queue after every answer. The simulation does not predict
skipped days, partial sessions, or model error.

**Curve algorithm.** For the cards matched by a search, the forecast runs `paths`
independent simulated futures of `days` days. Every path starts from the same
resident RWKV state, the cards' real due dates and today's remaining deck
limits, and replays the DR workload simulator's day loop: due reviews in due-day
order (presets' own review orders are not modeled), then new cards in card-ID order.
With an explicit study deck, Curve reserves review and new slots in the same
limit tree as the reviewer, including shared parent maximums, deck overrides,
today-only limits and the counts already studied today. Without a study deck,
Curve uses independent preset limits per deck, minus today's counts on day 0.
Grades are always
drawn from the RWKV curve model's recall probability with the
historical Hard/Good/Easy mix and time per grade. The next interval comes from
the card's own preset:

- RWKV-Curve presets: RWKV curve intervals at the card's desired retention.
- FSRS presets (collection FSRS on, preset not on RWKV): FSRS next states from
  the card's memory state and parameters at its desired retention; missing
  memory states are estimated from the SM-2 interval and ease
  (`estimated_fsrs_states` counts them).
- SM-2 presets: ease-factor intervals (Again 1 day, Hard x1.2, Good x ease,
  Easy x ease x 1.3, ease -200/-150/+150 permille), without fuzz or interval
  modifiers.

A mixed collection is therefore simulated as one population: each card keeps
its own scheduler and desired retention (the input's target retention, which
carries Dynamic DR when it is active, else the preset's DR), every deck keeps
its own limits, and all cards share the one RWKV learner. Paths differ only in
their grade seed (path `i` uses `seed + i`; seed 0 reproduces the DR workload
simulator's draws exactly, and the Rust test
`one_path_with_seed_zero_matches_the_dr_workload_simulation` checks equality of
review count and total cost with it). The bands are per-day quantiles over the
paths (linear interpolation between sorted values).

**Python entry points** (`aqt.rwkv_scheduler`, all return JSON-able data):

- `rwkv_workload_forecast_available(mw) -> bool`: capability check. False on
  builds without the forecast or when the RWKV backend is not running; hide the
  graph then. Check `hasattr(aqt.rwkv_scheduler, "forecast_rwkv_workload")`
  first for older builds.
- `forecast_rwkv_workload(*, mw=None, search="", study_deck_id=None, days=30, paths=200, seed=0,
  state_update_interval=1, fast=False, max_interval=36500, review_limit=None,
  include_memorized=False, progress=None, cancel_event=None) -> dict`: blocking; run it off the UI thread. For Curve,
  `fast=True`
  takes RWKV intervals from the selected grade's curve alone (no grade-order
  check over all four grades), about 1.5x faster; see Speed. `search` is
  an Anki search (`""` = whole collection; SSE can pass `cid:1,2,3`). An optional
  `study_deck_id` restricts the search to that deck and its descendants and
  selects the study preset and limit tree without switching decks in Anki. `days`
  1..365, `paths` 1..2000. `review_limit` (0..9999) replaces the maximum reviews
  per day as described above. `include_memorized=True` also scores every studied
  card at the end of each simulated day. `progress(current_path, total_paths)` is called as
  paths finish; setting `cancel_event` stops the run with an exception. Raises
  `ValueError` when the RWKV state cache is not ready.
- `start_rwkv_workload_forecast(mw, **same keyword arguments) -> progress dict`,
  `rwkv_workload_forecast_progress(job_id) -> dict`,
  `cancel_rwkv_workload_forecast(job_id)`: the same as a background job (one at
  a time; starting a new one cancels the old one), for web pages that poll.
  `on_done`, if given, is called on the job's thread when it ends.
  The progress dict is `{"job_id", "phase": "running" | "complete" | "failed" |
  "missing", "current", "total", "done", "error", "result"}`; `result` is the
  forecast dict once `phase` is `"complete"`. Instant jobs additionally publish
  `partial_result` while running, updating one completed path-day at a time;
  `unit` is `"days"` and `current` / `total` count path-days. Missing scenario
  values are `null` until their paths reach that day. Curve jobs continue to
  report completed paths and return their chart at completion.

**Result** (`version` 1):

```json
{
  "version": 1, "days": 30, "paths": 200, "seed": 0, "cards": 31537,
  "cards_by_scheduler": {"rwkv": 30000, "fsrs": 1537},
  "estimated_fsrs_states": 12, "elapsed_ms": 9000.0, "state_update_interval": 1,
  "fast": false, "model": "instant",
  "daily": [
    {"day": 0,
     "due": {"mean": 0, "p1": 0, "p5": 0, "p50": 0, "p95": 0, "p99": 0},
     "done": {...}, "new": {...}, "lapses": {...}, "seconds": {...},
     "recall": {...}, "memorized": null}
  ],
  "groups": [
    {"deck_id": 1, "due_mean": [...], "done_mean": [...], "new_mean": [...]}
  ]
}
```

Units and meaning, per day (`day` 0 = today, then tomorrow, ...):

- `due`: review workload that day, including backlog carried over from earlier
  days (new cards excluded). `due - done` is the backlog left at the end of the
  day, so do not add up `due` over several days: a waiting card counts on each.
  Curve counts the cards due before limits. In Instant, every answer moves the
  predicted recall of the other cards, which can cross their target and return
  without being reviewed. Instant therefore reports `done` plus the cards still
  due after the day's last answer. Today's cards already answered are not
  included.
- `done`: review cards answered that day after deck limits.
- `new`: new cards introduced that day.
- `lapses`: review answers graded Again.
- `seconds`: estimated answer time of all that day's answers. Instant includes
  learning and relearning, with R- and grade-adjusted historical durations for
  review answers; Curve uses
  the per-grade time model for reviews and new cards.
- `recall`: average predicted recall just before each card's first review of the
  day, from 0 to 1. New cards, learning steps and same-day repeats are excluded.
  Paths without such a review are left out, and the value is `null` when no path
  has one.
- `memorized`: predicted recall summed over all studied cards in the forecast at
  the end of the day, including cards introduced or suspended as leeches during
  the simulation. Forecasts with Instant decks use the Instant prediction for
  all cards. It is `null` unless `include_memorized` is set.
- `groups`: per deck (limit group), the mean over paths of due, done and new
  per day (no bands).

**What the Curve bands cover.** Only answer randomness under the model: which cards
the user fails or passes, and how that moves later due dates. They assume the
user does every review the limits allow, every day, in the simulated order.
They do not cover skipping days, doing only part of the reviews, changing
limits, presets or retention, adding new notes, model error (the RWKV recall
predictions being wrong for this user), or learning/relearning steps within a
day (a day-level simulation: a lapse becomes due the next day). Day 0 is nearly
certain (its due cards are known; only lapses and time vary), and day 1 is
close to it; the bands widen as answers compound. Parent-deck limits, the
new/review mix setting, easy days, burying of siblings and live fuzz are not
modeled, and cards that are in (re)learning right now or suspended are left
out (the same card set as the DR workload simulator).

Instant bands also include the sampled historical day and its answer timings
and successful-answer mix. The sampled days are those with at least 10 answers
(or at least 2 if fewer than 7 days qualify). Only those within the last 90
scheduler days are used when at least 7 of them qualify; otherwise the whole
year is kept. Answer times drift with study habits. On one user's backtest
(2026-11-09, 14 cut dates), the whole year put the forecast's seconds per
review 21% above the actual figure (+7% on the 7 cuts whose settings did not
change afterwards). With 90 days it was 9% above (+5%). On a 100-path
forecast of 10 days, the mean was 12.3 s per review before and 9.6 s after,
against 9.6 s actual. Windows of 45-90 days, or recency weights with a
half-life of 45-60 days, gave similar levels in an offline screen. A day's
Hard/Good/Easy shares are
shrunk toward the pooled shares with a prior of 20 successful answers, and the
durations of a day with fewer than 30 answers are shrunk toward the pooled mean
duration with a prior of 30 answers (the simulation cycles through a day's
durations, so a tiny day would otherwise repeat a handful of values hundreds of
times). `done` counts review-queue answers; `new` counts introductions.

For Instant review answers, a separate regression per grade estimates answer
seconds from the model's pre-answer R, using the same linear R model as the
RWKV workload simulator. It fits eligible review answers from the selected
decks on the sampled days' window (the last 90 days, or the last year when the
whole year is sampled), paired with replayed pre-answer Instant predictions;
durations of zero or at least 10 minutes are excluded. Each grade needs at
least five samples. Predictions are limited to the R range seen for that
grade, and invalid predictions fall back to that grade's historical mean.
The sampled duration is multiplied by the fitted prediction divided by the
mean of the sampled days' mean durations, retaining session-to-session
variation. New, learning and relearning answers retain their sampled duration.
When a grade lacks enough data, or the replay is unavailable, its sampled
duration is used unchanged. The sampled timestamps and gaps do not change,
so adjusted durations are estimates rather than a rescheduled timeline. The
`review_time_model` result is `"r_and_grade"` when at least one regression is
available and `"historical"` otherwise; `review_time_samples` counts the
eligible fitted answers when a model is present.

With three, five or seven Instant paths, the API runs stratified paths, from
the lowest to the highest aggregate answer outcome, with the same historical
sessions and the model's unmodified recall probabilities, and a different
target for each path's daily answer outcomes.
All days have the same weight: a simulated day lasts until the queue is empty
or the limits are hit, so the length of the sampled historical session does not
predict that day's answer count. Each path shares one set of daily noise, which
sums to zero, plus a shift toward the path's target deviation `z` of the
aggregate answer outcome, in standard deviations. With `N` paths and
`c = (N - 1) / 2`, path `i` targets `z = (i - c) / c`: -1, 0, +1 for three
paths; -1, -1/2, 0, +1/2, +1 for five; and -1, -2/3, -1/3, 0, +1/3, +2/3, +1
for seven. The outer paths stay one standard deviation from the central one
whatever the count; more paths add evenly spaced scenarios in between. The
shift is allocated with a cumulative
envelope, `sqrt(scale^2 * t + kappa^2 * t^2 / days)` after `t` days, so the
separation of the paths at any day equals the one-sigma spread of the
cumulative residual up to that day. A linear allocation would make the bands
too narrow early in the horizon. `scale` is the calibration scale below and
`kappa` expresses the systematic recall error below in units of the model's
aggregate sigma. At the first non-empty queue of each day, a preview of up to
512 eligible cards estimates the variance in answer outcomes. For every
simulated answer, its current model prediction and the residual observed so far
inform an approximate conditional draw toward that day's target. The adjustment
is updated as answers arrive, instead of adding the same offset to every recall
prediction. Review, new and learning answers contribute, and the queue and its
refreshes continue to use the unconditioned model predictions. The estimate of
remaining answers is necessarily approximate because future queues and learning
steps can change.

Simulated grades follow predictions that earlier simulated grades have moved, so
the paths can drift away from the learner's real pass rate. The
[forecast backtest](rwkv-forecast-backtest.MD) measures this on a copied backup.

For eligible review days in the last year, a separate replay compares actual
answers with pre-answer model predictions. The variance of daily mean residuals
is compared with the expected Bernoulli variance of those same answers. Their
ratio scales the simulated outcome deviations; the residual variance is not
added on top of answer randomness a second time. The variance estimate blends
in 20 model-based prior days to reduce unstable corrections from little history.
At least two days with two eligible reviews and nonzero predicted variance are
required; otherwise the scale defaults to one.

The same replay measures a systematic recall error that is perfectly correlated
across days and therefore grows linearly in cumulative terms. `bias_sd` is the
root-mean-square of the standard error of the mean residual per answer
(computed from clusters of weeks when at least four weeks have data, otherwise
days) and the measured mean residual itself. It is deliberately symmetric: the
central path is not corrected for the measured bias, and the lower and higher
paths are separated by it. The paths' separation therefore corresponds to one
true aggregate standard deviation when the calibration is right.

What the spread covers: answer-outcome randomness and systematic recall error.
It does not cover the per-day range of `done`, `new`, `lapses` and `seconds`
that comes from the queue, the limits and the sampled days; three to seven paths
are not enough to estimate that, and at least 100 independent paths are needed. It is an
approximation, not a calibrated probability interval for workload.

Lapses follow the answer outcome closely, but `due` and the other workload
metrics are not necessarily ordered by it. Every simulated answer updates the
recurrent model's state, so paths that answer differently soon score cards
differently, reach different cards under the daily limits and count different
cards as due. Many review cards sit close to desired retention, and a small
shift of the state moves hundreds of them in or out of `due`. With five or
seven paths, neighbouring scenarios usually differ by less than this variation
between sessions, so their daily `due` values often cross, and the central path
can be the lowest or the highest. Three paths are ordered more often, but not
always. On one tested collection (7 paths, 7 days, about 10,000 review cards),
about 80% of path pairs were in order on a given day and no day had all seven
in order, while lapses were in order for over 90% of pairs. The variation is
real: making the paths answer the same cards would order them, but they would
no longer be sessions Anki could show, and counting `due` as a snapshot or as
an average over the day removed only a small part of it. Read several paths as
a range of workload, not as a ranking by answer outcome.
The API adds `scenario_kind: "stratified"`, `scenario_history_days` and
`scenario_bias_sd` when calibration succeeds, and `scenario_daily`; each
metric's array has one value per path, ordered from the lowest to the highest
answer outcome (`[lower, central, higher]` for three paths), and the central
scenario is at index `(paths - 1) / 2`. A path's `recall` is `null` on a day
without reviews. In a partial result, a path that has not
reported that day yet is `null`; a day appears once its central path reports. `daily`
and `groups` retain their existing summary format; consumers should use the
middle scenario for the central line rather than assume it is the median. If
calibration is not available, `scenario_calibration` is `"insufficient_history"`.
Other Instant path counts and all Curve forecasts continue to return stochastic
path summaries.

**Curve speed.** Cost is proportional to paths x simulated answers per path; each
answer runs several RWKV steps (recall query, interval curves, state update),
and answers within a path are sequential because every answer updates shared
deck/preset/global streams. Paths run in parallel. Measured 2026-11-07 on a
temporary copy of a 31,537-card collection (13,621 reviewed cards, 214,654
reviews; warm-up 4.1 s) with the release model (SM63), 30 days, 20 paths,
`RAYON_NUM_THREADS=8` on a machine busy with other jobs, due dates derived from
the curve (a 10,535-card day-0 backlog):

| mode | limit/deck | answers/path | time | answers/s |
| --- | --- | ---: | ---: | ---: |
| exact | 400 | 21,929 | 52.9 s | 8.3k |
| `fast=True` | 400 | 21,930 | 35.2 s | 12.5k |
| `state_update_interval=8` | 400 | 24,431 | 42.2 s | 11.6k |
| exact | none | 64,038 | 167.6 s | 7.6k |
| `fast=True` | none | 66,258 | 120.2 s | 11.0k |
| `state_update_interval=8` | none | 68,963 | 118.5 s | 11.6k |

So 200 paths of a ~700-answers/day collection take about 9 minutes exact and 6
minutes fast on 8 busy threads: run it as a background job with progress, and
use 50-100 paths for a quick look (p1/p99 need about 100 paths to mean much).
With the 400 limit, `fast=True` matched the exact forecast (same seeds) to
within 0.1% of total answers and day-7/day-14 means; with the day-0 backlog and
no limit it gave 3.5% more answers in total and a 10% higher day-29 mean.
`state_update_interval` > 1 updates the RWKV state only every n-th answer, so
later recall predictions ignore the skipped answers: at 8 it was no faster than
`fast=True` and biased (+11% answers with the limit; day-7 mean due +38% and
day-29 -27% without), so keep it at 1. Benchmark (copied collections only):
`ANKI_RWKV_FORECAST_BENCH_COLLECTION=<copy.anki2>
ANKI_RWKV_FORECAST_BENCH_MODEL=qt/aqt/rwkv_inference/sm72e25/weights.f32.bin
[ANKI_RWKV_FORECAST_BENCH_PATHS=20 ANKI_RWKV_FORECAST_BENCH_REVIEW_LIMIT=400
ANKI_RWKV_FORECAST_BENCH_SINGLE_STEP=1]
cargo test -p anki --release rwkv::tests::rwkv_workload_forecast_collection_benchmark -- --ignored --nocapture`.

After an answer, the reviewer updates the in-memory RWKV state and the answered
card's queue score. If a new score is unavailable, it removes the old score.
With **Precompute next card before this card answer** enabled, the reviewer can
use the existing scores for the other cards to select the next card. The
precomputed scores use the recorded answer history. Other cards' scores may have
changed since the last refresh. At the configured refresh interval, Anki updates
the queue in the background.
With candidate refresh enabled, a background update scores only its current
candidate window and retains the other scores. A full-deck update scores all
candidates in the deck tree. It calculates elapsed times at a single timestamp
using each card's last review or creation time.

By default precomputation is disabled. Anki waits for a full post-answer update before
fetching the next card, regardless of review order or new-card gather order.
An answer can change which reviews meet their retention target even when the
sort order is random or based on due date. Anki reloads current inputs and
requests dynamic retention targets for all candidates. The Dynamic DR
provider may still reuse session-cached rule matches if configured to do so.
This takes precedence over the refresh interval and approximate-candidate
setting. The Instant workload forecast applies the same rule after each simulated answer.

Both modes use the scheduler's normal answer, eligibility, review-limit, mixing,
and repeat-spacing rules. Installed score requests include intervening-review
counts from the revlog and current session. Before selecting a card from a
deferred map, Anki also updates the necessary session-local spacing metadata.
When the last queued card or review is answered, or the score map was invalidated,
Anki waits for a refresh before fetching again. If a deferred fetch is empty,
the reviewer performs the refresh and retries before ending the session.

The refresh uses a collection task to build candidate inputs, a model task off
the collection executor, and a collection task to install scores only if the
RWKV state and queue context remain current. Required refreshes wait for busy
prediction access and retry once if installation becomes stale. If the backend
cannot provide a usable snapshot, Anki continues with the normal queue instead
of performing a long Python-side full-deck scan.

If that queue is empty while RWKV resident state is unavailable, the
reviewer waits for the labelled state-cache recovery operation, then installs
fresh RWKV queue scores and fetches again before ending the session. An existing
state-cache operation is shared rather than duplicated. Recovery is attempted
once for that empty queue; failure or a still-empty recovered queue ends the
session normally. Completion cannot resume a reviewer session the user has left
or whose collection or card generation has changed.

When `rwkv_review_refresh_on_exit` is enabled, leaving the reviewer after at
least one answered card also starts a background RWKV queue-score refresh. This
allows large `rwkv_review_refresh_interval` values during review while still
refreshing a stale transient score map after the review session ends. If the
latest review-time refresh has already installed a score map for the current
RWKV state generation, Anki skips the redundant exit refresh.
The option is no longer shown in Deck Options; its saved value is retained.

Reviewer queue refreshes do not start an additional prediction-memo prewarm.
The installed queue-score map already serves later queue builds, and another
current/parent-deck pass would immediately rescore the same large scope. The
memo is cleared whenever the stateful RWKV backend advances or restores review
state, so post-answer predictions are not reused across a changed RWKV state;
they are rebuilt on demand or after a later state-cache load or build.

With Instant enabled, the reviewer waits for the current deck's scores before
showing its first card. Deck Options uses the same scoring path for the deck
being previewed and its subdecks. Both reuse current predictions. New cards
need scores only when the new-card gather order uses retrievability. Deck
Options shows progress during replay and refreshes the preview when state is
ready. Closing either view leaves background preparation free to finish.
Review-time RWKV retrievability queries and Card Info diagnostics may restore a
valid local state cache and replay only newer revlogs before querying. They do
not start a synchronous full historical replay. If no warmed or restorable cache
is available, review-time RWKV retrievability and Card Info RWKV diagnostics
stay unavailable until the background warm-up has completed.

After automatic startup sync, Anki restores a usable local cache and replays
newer reviews. With Instant enabled, it restores the cache in the background
and builds state automatically if needed. Curve-only profiles retain their
startup prompt. An explicit build from Deck Options uses the progress dialog.
When the startup prompt appears, users can choose a faster state-only build or
the slower state build that also records historical retrievability rows for
calibration/stat consumers. During an explicit build, the progress dialog
shows how many historical reviews have been applied to the cache, elapsed
time, and estimated time remaining.

Add-on update prompts wait until the RWKV startup question and modal progress
operation have closed. Only one add-on update check or prompt is active at a
time. Closing a profile cancels its pending update prompt and closes any visible
update window, so a later profile load does not retain an old blocked window.

Instant study and preview use the selected deck's queue settings. Each card's
home preset supplies its model inputs and default target retention, including
the original deck of a filtered card. Saving deck or preset changes invalidates
dependent predictions and schedules the same state recovery used by the overview,
even during review.
Recovery restores a compatible saved state or replays history when the preset
routing or replay settings changed. The reviewer refreshes its queue after
recovery without requiring an application restart. Concurrent recovery requests
are coalesced, and a scheduled request is discarded if its collection has closed
or changed.

Open Card Info windows refresh after deck/preset setting changes and after a
successful state load or build. Their retrievability-source label uses the
current preset enablement even if an earlier diagnostic prediction remains
available. The desktop `rwkv_state_did_prepare(mw)` GUI hook reports successful
state preparation on the main thread; Card Info subscribes only while its window
is open. An enabled card can still show RWKV as unavailable while recovery is in
progress or after recovery fails.
Card Info marks temporary inference contention and state recovery separately
from missing backends or prediction errors. Its current/previous-card pages
retry temporary failures after 0.5, 1, 2, 4, and 8 seconds, stopping when values
are ready, the card changes, or the page closes. Each HTTP background request
can wait up to 100 ms for prediction access; it rechecks the RWKV state after
waiting and discards stale results. Retries never wait for the inference lock on
the UI thread. The state-ready hook still refreshes an open window after a longer
recovery finishes.
Before publication, Anki explicitly closes both the state-store writer and its
cache-validation database readers. On Windows, publishing the rebuilt cache also
retries transient file-sharing failures caused by another process briefly holding
an existing cache file. If persistence still fails, the rebuilt state remains
available for the current session and Anki shows a warning with the cache folder
and operating-system error instead of reporting that the cache is ready. The user
may be prompted to rebuild after the next restart; closing Anki and renaming the
profile-local `rwkv-state-cache` folder before rebuilding clears stale derived
cache files without changing the collection.
Rust owns state-store schema 5; desktop metadata, parent-chain and pruning readers
require the same version. Integration tests write real native checkpoints for both
models, read and prune them through the desktop code, and restore the surviving
state into a fresh native runtime.

Automatic RWKV state recovery and the manual **Build Cache** action in Deck
Options replay answers and persist recurrent state without computing a pre-answer
prediction for every historical review. **Build Cache** rebuilds only RWKV state;
it does not clear or recompute the historical FSRS and RWKV calibration tables.
The progress dialog therefore has one state-replay pass. Input preparation,
recovery checkpoints, persistence and the following queue-count refresh still add
work beyond a standalone native state-reconstruction benchmark.
Replay logs report the active model and storage precision.

The **RWKV** button next to **Sync** opens the dashboard for the current profile.
Like **Statistics**, it opens in a separate window that you can keep open while
reviewing. Clicking **RWKV** again brings the same window forward. Use the
standard window controls or press **Esc** to close it. Anki remembers its size
and position. In the diagnostic report, **Back to dashboard** returns to the
previous tab.
The indicator is green when the context is resident and the required state files
are present, yellow while state is being prepared, red when attention is needed,
and grey when no preset uses RWKV. **State files** lists sizes and modification
times. In the red state, **Rebuild state** runs the same state-only build as Deck
Options. **Export diagnostics** previews a report you can copy to the clipboard.
It omits paths, review IDs and card content.

The toolbar and dashboard share one status monitor. Scheduler transitions,
build progress, successful preparation, preset edits and sync all feed the same
evaluation. The monitor combines queued requests for the active collection
and ignores pending work from a closed profile. While RWKV is enabled, it
checks again one second after each evaluation to catch external file changes.
This check reads runtime flags and file metadata without replaying reviews or
querying the collection.

The desktop GUI hook `rwkv_state_did_change(mw, state, message)` publishes the
initial status and subsequent changes on the main thread. The state is
`disabled`, `loading`, `ready` or `error`. A change to the localized message
also triggers the hook, even when the color stays the same. Add-ons that need
to know when preparation succeeds can continue using `rwkv_state_did_prepare`.
Rebuilding the toolbar restores the current indicator without publishing another
change or reloading the dashboard graphs.

**Workload** works without preparing calibration data. The selector defaults
to the current regular deck. Choose a deck to simulate studying it with its
subdecks, or **All Decks** for a collection-wide search. The optional search
further narrows the cards. Selecting a deck here leaves the main window unchanged.
**Reviews done** reflects the remaining review slots and Instant minimums,
including the selected deck's **Also honor subdeck minimums** setting.
**Reviews due** adds the reviews still due at the end of each day, so it can
exceed the maximum. Above its graph, **Still due after N days** shows the backlog
left on the last day instead of a total. To see whether a daily maximum keeps up,
compare that number with today's. Choose the number of days and paths (defaults
of 7 and 3) and click **Run projection**.
Switch between reviews done, reviews due, new cards, lapses and study minutes
without running the simulation again. Instant shows preliminary results as
days finish. Switching tabs keeps the run active. **Cancel** or closing the
window stops it. The dashboard and Search Stats Extended share one forecast
slot, so starting a new projection supersedes any previous run.

The historical graphs use the same local prediction tables as Search Stats
Extended and work without the add-on. Opening the dashboard does not rebuild
calibration data.
**Daily recall** plots the last 30 study days, using the collection's day boundary.
Each observation covers either that day's graded answers or the last N graded
answers through the end of that day, including earlier days when needed.
The dashboard shows how many of those answers have eligible RWKV predictions.
It calculates actual recall and mean predicted recall on exactly those answers.
First answers, same-day repeats and answers without eligible predictions still
count toward the window size. The gap is actual minus predicted recall in
percentage points. With no matches, both rates and the gap stay blank.

All three historical graphs respect Forget markers and the history boundaries
recorded when importing cards without scheduling. The first answer after a
reset starts a new history and cannot qualify as an interday review.

In **Per day**, blue dots connect the measured recall rates across days without
reviews. The solid gray line shows RWKV predictions. For a skipped day between
two study sessions, the dashboard estimates recall on the eligible cards from
the next study day, at their local times shifted back to the skipped day.
It uses the same interday reviews that have eligible RWKV predictions on that
next day. The count shown on a skipped day refers to simulated predictions.
There is no observed recall or gap for that day.

The dashboard displays cached results first. When there are skipped days with
eligible cards, a separate instance of the embedded model replays the history
in the background. At each break it queries every skipped day from the same
state, before applying any answers from the next session. These estimates live
only in the dialog and never enter calibration, UM+, or the review history.
Without an eligible next session or a usable model, the estimate stays blank.
In **Last N reviews**, days without reviews retain the previous window's
values through today, so both lines remain solid.

**Calibration** and **UM+** compare the same eligible reviews with predictions
from both models. Calibration groups predictions separately for each model and
plots observed recall against mean predicted recall. Hovering over either
model's point highlights both available points in that group. UM+ groups reviews by
RWKV minus FSRS prediction in five-point steps and shows each model's mean
prediction minus actual recall. The two UM+ scores include every group, even
when the default display filter hides groups with fewer than 200 reviews.

**Prepare Calibration Data** is the separate manual refresh for historical graph
data. It clears both derived prediction tables, rebuilds FSRS predictions and
validation folds for every deck preset using its current parameters, history
cutoff, relearning steps, same-day optimization and scheduling-penalty settings,
then replays RWKV pre-answer queries aligned to those folds. The active RWKV
review state is snapshotted and restored rather than rebuilt as a persistent
cache. A failed or interrupted preparation can leave partial derived predictions;
rerun **Prepare Calibration Data** to complete it. Neither maintenance action
reschedules cards or changes review history. Live review answers still write their
pre-answer prediction with source `rwkv_review` and role `post_optimization`.

The progress dialog in Deck Options and the RWKV dashboard shows the current
FSRS preset and its validation progress. The bar starts over for each preset.
During RWKV replay it tracks reviews processed and estimates the remaining
replay time. Steps without a known total, such as matching validation folds
and saving predictions, display the current activity.

Historical calibration predictions live in the profile-local
`search_stats_rwkv_review_retrievability` table, attached from
`rwkv-state-cache/collection.retrievability-cache.sqlite`; they are not synced.
The database and its SQLite WAL/SHM sidecars share the recurrent cache folder.
On collection open, Anki checkpoints and moves the old adjacent database when
there is no database at the new location, preserving existing predictions. An
existing database at the new location takes precedence. The table is a
derived cache, separate from the recurrent state database and the
short-lived in-memory query memo. Rows are keyed by `revlog_id`, `sample_role`,
`fold_index`, and `source`.

After FSRS preparation, **Prepare Calibration Data** replays historical RWKV
queries into this derived table. The synchronous
`recompute_rwkv_calibration_data()` and `ensure_rwkv_calibration_data()` APIs keep
their existing RWKV-only behavior and reuse available FSRS validation folds.
When role-aware FSRS calibration data is available, RWKV copies the active FSRS `validation_fold` review ids and fold
indices into its `test_fold` rows. Other historical RWKV rows are written as
`final_fit`, so comparison graphs evaluate both models on the same reviews.
If FSRS validation data is unavailable, RWKV retains the chronological 70%
train / 30% test split as a standalone fallback. Because the cache only
rewrites rows whose prediction changed, a completed recompute then deletes its
own source's rows outside the (review, role, fold) keys it just assigned, plus
all legacy `rwkv_calibration_train` rows; answer-time `rwkv_review` and
`rwkv_state_cache_build` rows are kept. The operation restores the
active RWKV backend state afterward. Calibration graph consumers should ignore
`final_fit` rows and use only `test_fold` plus future `post_optimization` rows.
Add-ons that need these rows can call
`aqt.rwkv_scheduler.ensure_rwkv_calibration_data(mw)` from a background task.
The synchronous API returns immediately when current role-aware data is
complete; otherwise it performs the same calibration-only replay while
snapshotting and restoring active reviewer state. It reuses the history prepared
for the availability check instead of keeping two complete histories alive.
If the backend still needs configuration, the check history is released before
preparing history under the new backend.
Before replay, the backend generation, replay settings and native history
fingerprint must still match; a changed history interrupts the operation for retry.
Calibration replays,
first-review comparisons, and workload simulations claim an exclusive
generation-scoped backend operation. A real answer that arrives during one of
these temporary operations invalidates it and leaves state unready for replay
from canonical history instead of letting the temporary snapshot erase the
answer.

Historical FSRS calibration reads a revlog snapshot under the collection lock,
then converts inputs, predicts and trains outside that lock. Validation prepares
only the current fold's training prefix, avoiding copies of all five folds at
once. Cancellation is checked during conversion, prediction and saving as well
as training. Cache rows are saved in transactions of at most 10,000 rows, releasing
the collection lock between batches. Each batch checks the original collection
session; closing and reopening the collection, including the same path, interrupts
saving into the replacement session. Cancellation may leave completed batches in
the local derived cache. Callers must track incomplete jobs and retry them rather
than infer completion from the presence of validation rows.

A calibration replay can temporarily spill the resident card and note states to
`rwkv-state-cache/stash-spill.bin`, retaining the other scopes and runtime caches
in a stash. A successful restore removes that temporary file. If restoring the
stash fails, Anki discards it and its rollback frames, removes the spill file when
possible, and leaves resident state unready. The next use restores the persistent
state cache and replays newer revlogs through the normal recovery path. Historical
warm-up or restore also removes an orphaned spill file left by a crash, provided
no stash is active. Spill cleanup errors are logged and do not block recovery.

A replay's pre-answer prediction depends only on the model, the replay
semantics, and the reviews before it, never on the role it is stored under:
two full recomputes, and a state build that records predictions, agree bit for
bit. A completed recompute therefore records its **calibration epoch** in
`calibration-epoch-v1.json` next to the state cache: the collection, model,
replay semantics, store generation, snapshot segment, and snapshot history
hash. While that lineage is unchanged, each live answer stores its pre-answer
query as an `rwkv_calibration_recompute` `final_fit` row before the answer
updates the state. Live queries use the per-review path and match the bulk
replay within about 1e-7. When FSRS folds change,
`ensure_rwkv_calibration_data()` first checks that every answer in the current
history has such a row, then only writes the rows whose role or fold changed
and prunes the rest, instead of replaying. A rebuild (new store generation), a
recovery (new segment), ignored synced reviews, a model or replay-semantics
change, or any answer without a recorded prediction falls back to the full
recompute, which starts a new epoch. On a 224,000-review copy the relabel took
6.5 s versus 21.3 s for the replay, with identical keys.

## Inference Runtime

Desktop RWKV inference uses Anki's embedded Rust inference-only runner and
selected bundled checkpoint (SM55 by default). `ANKI_RWKV_MODEL_PATH` overrides the embedded Rust
weight file while keeping the embedded runner. `ANKI_RWKV_BENCHMARK_PATH` plus
`ANKI_RWKV_MODEL_PATH` selects the legacy PyTorch-based `srs-benchmark` bridge
for local development or retrained models.
The embedded runner uses NEON helpers on `aarch64`, runtime-detected AVX2/FMA
helpers on `x86_64`, and scalar helpers as the fallback path.

Queue and stats scoring send retrievability-only query predictions to the
embedded runner in internally managed batches. The R-only path may raise the
effective batch size from `512` to `2048` because it evaluates one query state
per card instead of the full per-grade answer set. Legacy non-default stored
values remain respected for compatibility. RWKV-Curve maintenance rescheduling
uses the fixed batch size documented above. The
embedded Rust runner evaluates those independent query predictions on Rayon
worker lanes without evaluating the four hypothetical answer states. Reviewer
current-card prediction additionally evaluates the four hypothetical answer
states needed for RWKV-Curve intervals and S90 values. Both paths avoid
per-card Python/Rust calls, and the R-only path avoids serialization of
next-state blobs that query predictions do not use. Answered reviews still
update recurrent state sequentially, preserving review-history order.

After warm-up or cache restore, the embedded runner keeps deserialized
recurrent-state maps resident in Rust. Queue and stats R-only scoring can send
one batch of primitive review-input rows and resolve card, note, deck, preset,
and global state inside Rust instead of cloning and deserializing five state
blobs for every card. On macOS, it processes cache-local query chunks on Rayon
worker lanes and uses Accelerate for dense projections. Other platforms retain
the existing per-card Rayon query path. The macOS query-only WKV kernel computes
the retrievability output without retaining transient next-state rows. Answered
reviews, cache restores, undo, and redo keep the resident maps synchronized
with the serialized desktop cache.

Legacy R-only request callers also use the resident path when their supplied
state snapshots match the current warmed state. Requests for another snapshot,
and full answer-state predictions that need interval and S90 heads, retain the
serialized path.

For historical review comparisons, the embedded runtime accepts packed answer
and matching query rows. Each query can use a later scheduler day and elapsed
time, and reads either the state before or immediately after its corresponding
answer without advancing that state. Answer and query identity scopes must
match; invalid requests fail before replay changes state. This permits an add-on
to compare review and no-review projections at the same future time using two
bounded replay passes, including non-monotonic RWKV-Instant predictions.

The embedded runner also exposes a native after-review R-only path for exact
post-answer queue preparation. It restores a supplied snapshot into a temporary
worker, applies one answer state to that worker, and scores the requested query
inputs from that temporary state. The live reviewer state is not advanced by
this call; the normal review-answer path remains the only path that mutates the
stateful backend.

For cold queue and stats scoring, desktop Anki asks the backend for primitive
RWKV review-input rows before it calls the embedded runner. Queue scoring can
request rows directly for the selected deck tree's review queue; fallback queue
paths can still request rows for explicit card ids. Stats preparation can pass
the graph search string directly so Rust builds the search table and filters
candidates before returning rows. The backend applies supported-state and
RWKV-enabled deck-config filtering, resolves the scheduler's FSRS preset id,
target retention, current deck id, batch size, and current elapsed fields, then
Python only materializes `RwkvReviewInput` objects and batches R-only
predictions. If the backend method is unavailable, desktop Anki falls back to
the older Python SQL row builder.

### Query Prediction Memoization

RWKV maintains two different caches that solve different problems:

- The persisted profile-local state cache stores warmed recurrent state after
  historical review replay. It avoids replaying all old revlogs after restart.
- The in-memory query prediction memo stores recent query predictions for the
  current stateful desktop backend. It avoids recomputing R for the same card
  input while the warmed RWKV state has not changed.

The query prediction memo is intentionally short-lived. It is not written to
disk, not stored in the collection, and not synced. Entries are keyed by the
full `RwkvReviewInput`, not by card id alone. That means the key includes card
identity, deck/preset routing, queue/type/due/interval metadata, scheduler-day
offset, and the current scheduling-state elapsed time. This is deliberately
conservative: if those inputs differ, Anki asks RWKV again instead of reusing a
possibly stale R.

The memo is cleared whenever the stateful backend moves to a different RWKV
state:

- restoring the profile-local RWKV state cache
- applying an answered review
- replaying newer revlogs during cache restore or warm-up
- restoring an undo/redo snapshot

This means repeated stats graph loads, Card Info queries, or queue scoring over
the same warmed state can reuse predictions, but any real review-state change
forces fresh predictions. The cache also has a bounded size
(`_RWKV_REVIEW_PREDICTION_CACHE_LIMIT`) so large graph searches cannot grow it
without limit.

For troubleshooting, enable debug logs for `aqt.rwkv_scheduler` and look for
these messages:

- `RWKV stateful prediction cache split`: the stateful backend checked the
  whole candidate set for memo hits before runtime batching. `cache_hits` are
  reusable predictions; `misses` are the candidates that still need inference.
- `RWKV review prediction candidates scored`: the outer scorer finished a
  candidate set. `runtime_requests` is the number of candidates sent through
  inference after cache splitting.
- `RWKV review inputs scored from resident state`: the embedded scorer resolved
  recurrent state inside Rust and avoided per-card serialized state requests.
- `RWKV stateful resident retrievability inputs predicted`: reports the
  resident batch's `cache_hits`, `runtime_requests`, and total elapsed time.
- `RWKV review prediction candidates scored from cache`: the whole candidate
  set was served from memoized predictions, so no runtime batch was needed.
- `RWKV stateful request batch predict_many started`: `requests` is the number
  of cards sent to the runtime for that miss batch after cache splitting.
- `RWKV stateful batch predict_many started`: direct backend batch calls still
  use this older log label; `requests` excludes memoized cache hits.
- `RWKV stateful batch predicted from cache`: the whole batch was served from
  memoized predictions. This can still appear for direct backend batch calls,
  but queue/stat scoring normally avoids those calls after splitting cache hits.
- `RWKV stateful prediction cache hit`: a single-card query reused a memoized
  prediction.
- `RWKV stateful prediction cache cleared`: an invalidation happened; the
  `reason` field explains whether state advanced, state was restored, or the
  profile-local state cache was restored.

If repeated scoring still shows `cache_hits=0`, check whether an answer,
undo/redo, state-cache restore, scheduler day rollover, card metadata change,
or different search/context caused the input key or RWKV state to change. Also
check that the process was not restarted, because the query prediction memo is
memory-only.

Before RWKV queue scoring for a collection, Anki warms the in-memory RWKV state.
If a valid local cache exists, Anki restores the saved snapshot, replays local
delta-log rows, and replays only revlog answer rows newer than the effective
cache checkpoint. Rated manual review rows are included as review answers. If
no valid cache exists, Anki replays historical revlog answer rows for existing
cards in chronological order and then writes a fresh local cache snapshot.
UI-time prediction hooks only use that warmed state after it is ready.

Full collection history preparation shares the Rust fingerprint traversal:
history filtering, elapsed times, preset routing, per-card replay metadata,
history hashing, and the recovery checkpoint are computed together in Rust.
For a full state-only build, the desktop passes the original history response
to the embedded runtime. Rust reads the review rows directly, including the
show times used by models with session inputs. Python still reads the review
IDs and checkpoint metadata. It releases the decoded rows and keeps the
encoded response for replay. Rust scans it once to select curve rows and
decodes the model inputs one outer chunk at a time.
Explicit first-review elapsed overrides, ignored review ids, and preserved
learning-start cutoffs retain the same semantics. Deck-scoped and incremental
replay request chronological rows from the same Rust selector. It filters by
card, home deck and review ID and applies Forget markers and history resets.
The desktop builder applies the caller's prefix maps, ignored review IDs and
learning-start cutoffs. Older backends without the row query use the desktop
SQL selector.
If full native preparation fails, Anki logs a warning and retries with the
desktop builder. Interruptions propagate immediately. Progress callbacks can
cancel preparation before or after a query.
This changes neither the persisted cache format nor the model's replay math.

Historical replay in the embedded Rust runtime batches feature encoding,
normalization and projections across reviews. Each card, note, deck, preset
and global stream still advances in review order. Small and Tiny interleave
layers across scopes in model order. Big can overlap work on successive chunks
across scopes during state-only replay. Long uncompressed streams can advance
their four independent heads in parallel. Each head keeps the original review
order. The blocked kernels preserve the per-review accumulation order for
answers, so persisted states and recall curves remain bit-identical.

A full rebuild computes a card's recall curve only on its last review before
each checkpoint, including the end of the history. Every review advances the
recurrent matrix. The final layer skips the receptance and gate projections,
output dot products and output projections for rows that need no readout.
When the layer has a channel mixer, each selected row also needs the preceding
time-mixer output in its stream. The last row of each stream supplies the
channel shift for the next chunk.
Compatible model pairs share the feature inputs and stream indices. Each
model applies its own weights and advances its own recurrent state. Only
checkpoint boundaries have complete curves and feature state for both models.
Progress and cancellation still run between batches, and interrupted builds
are discarded.

Replay checks stored states before advancing any stream. It validates packed
low-rank factors once and leaves the matrices packed until a worker starts
that stream's layer. The worker reuses dense buffers across groups of streams
within the layer. Consecutive writes keep the rounded left factors and answer
count in memory. Each write uses exactly the stored precision. The final
write of a sweep packs the factors and releases the dense buffer after any
post-answer query. A later chunk restores the matrix from those factors when
needed. Packing a stream for the resident cache reserves space for the shifts
and packed matrices together. The checkpoint format is unchanged.

Optional pre-answer queries run as a second read-only lane over the same
pre-review states. On macOS, large query-only projections use Accelerate/BLAS
and may differ by tiny floating-point rounding amounts without affecting
persisted state. On 2026-07-02, a full state-cache
build over a 207,805-review desktop collection measured about 5x faster than
per-review replay: 153.7s to 30.5s with calibration recording, and 80.3s to
14.9s without.

For partial histories, prediction recording and runtimes without the full
rebuild binding, the desktop bridge sends a packed binary payload
(`warm_up_reviews_packed`, magic `ARWKVWU1`, same row layout as the packed
prediction-request format). It falls back to tuple rows when the packed
binding is unavailable. The pyo3
bindings release the GIL for the duration of each warm-up chunk and while
serializing the warm-up snapshot, so Python-side work such as UI progress
updates no longer stalls behind multi-second replay calls.

### RWKV Performance Investigation Notes

These measurements predate SM40 and use the original width-128 model.

For review-time overhead, run the following against an extracted collection
backup, never the live profile database:

```sh
RELEASE=1 just rwkv-review-performance-bench \
  --collection-copy /private/tmp/rwkv-bench/collection.anki2 \
  --weights qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin \
  --deck-id DECK_ID --queries 8803 --rounds 20 \
  --output /private/tmp/rwkv-bench/review-performance.json
```

The benchmark uses canonical collection-wide history, checks its identity
against the native fingerprint, warms resident state, and alternates tuple and
packed bridge measurements over the same query inputs. It checks exact
prediction parity and reports payload creation, native bridge calls, prediction
object creation, and memo lookup/install/clear costs separately. Use an optimized
build for native throughput comparisons. `--profile-history PATH` writes a
separate Python profile; its instrumented timings are not throughput measurements.
Use `--compare-history` to also time the Python replay builder and compare every
review input, all final per-card metadata, and recovery checkpoint metadata with
the native full-history result. This enables checkpoint preparation in both
builders; the output reports the compared checkpoint prefix lengths.

On 2026-09-28, preparation of 223,463 canonical reviews from a copied backup
took a median 1.40s through the native builder versus 3.06s through Python.
Every replay input and final metadata field matched. The 8,900-card prediction
reference also matched exactly, including ordering.

The same 2026-09-28 investigation tested resolving each query row's time-mixer
state once for all eight mixes. Thirty alternating measurements were initially
about 1.4% faster by paired median, but a repeat was unchanged (77.71ms original
versus 77.70ms fused), so fusion on its own is neutral. With the fused
traversal, 64-row and 256-row GEMM batches were each about 5% slower than the
original 128-row path. All tested variants stayed within `1e-6` prediction error
with no rank changes. Keep the 128-row batch until a repeatable end-to-end
improvement is demonstrated. These are local Apple Silicon measurements, with
background load checked separately, not a claim about other platforms.
A later change on the same day did keep the fused time-shift mix
(`time_shift_mix_row`), as part of the aarch64 query kernels in
`rslib/src/rwkv/query_kernels.rs`. Its gain comes mainly from the NEON
recurrence step (`single_timestep_query_fast_into`), the NEON
`Norm::apply_batch`, and single-pass head normalization and bonus/gate kernels.
Together they scored the 8,900-card deck about 12-14% faster in paired runs
(for example 92.9ms to 81.5ms), with bit-identical predictions. Its
batch/thread sweep again found 128 rows on all ten workers fastest (71ms).
Separate worker-count runs measured the original path at approximately 117ms
with four Rayon workers, 78ms with eight, and 71ms with twelve. The measured
workload therefore still gained some throughput beyond eight workers; these
timings alone do not identify Accelerate/matrix-coprocessor contention.

For native arithmetic comparisons, use `--prediction-output PATH` on the
baseline build, then `--prediction-reference PATH` on later builds. The reference
contains exact query inputs and predictions. Later runs reuse those inputs,
verify the history hash, and report maximum absolute prediction error and the
number of changed positions in the prediction ordering. An error above `1e-6`
fails the benchmark, matching the native scalar/batch parity test tolerance.
References are local benchmark artifacts and are not scheduler state caches.

`just rwkv-query-math-bench` compares the original and optimized normalization
and decay kernels in alternating order within one optimized test process. These
kernel timings do not include the rest of queue scoring or Python overhead.

The macOS batched query path normalizes four independent rows together while
preserving each row's floating-point reduction order. Decay calculation uses
`exp(-exp(-0.5) * sigmoid(x))`, an algebraic simplification of the original
softplus expression. The latter can produce small floating-point differences;
it is checked against the original transform and the existing `1e-6` prediction
parity tolerance. Extremely close scores may exchange order. Recurrent state
updates and serialization retain their original arithmetic and format, so
existing state caches remain compatible. Other platforms retain their scalar
query path.

By default, Dynamic DR timing measures only card loading. To include the
installed provider's rule evaluation, supply `--dynamic-dr-addon PATH` pointing
to a copied add-on directory containing `dynamic_desired_retention/`, and
`--dynamic-dr-config PATH` pointing to its copied configuration object as JSON.
This installs a provider only in the benchmark process, without its GUI hooks,
and compares cold and warm rule caches. `--profile-dynamic-dr PATH` writes a
separate profile. The JSON result includes `dynamic_dr_target_hash` for comparing
all resolved per-card retention targets between provider versions. It does not
modify or synchronize the installed add-on.

`--uncached-field-maps` runs the original Python field-map construction in the
benchmark process for a before/after comparison. Normal note loading reuses
field-map entries per note type, checking field identity, name, ordinal, and
order before reuse. Returned dictionaries remain independent, so callers can
mutate their maps without affecting other notes. Note-type cache invalidation
also clears these entries; unsaved in-place field edits are detected on lookup.

Review history serialization combines optional-field markers and values into
single writes. The binary layout and history hash remain unchanged, so this
optimization does not invalidate existing state caches.

This work log captures the 2026-07-02 RWKV warm-up performance investigation.
Future work should start from these measured facts instead of re-checking the
same SRS-benchmark and scan assumptions.

The local baseline before these performance changes was already the Rust bulk
sequence-mode path: layer-at-a-time replay over card, deck, note, preset, and
global streams. On a 207,805-review desktop collection, that path was measured
against the older per-review replay at about 5x faster: 153.7s to 30.5s with
calibration recording, and 80.3s to 14.9s without calibration recording.

SRS-benchmark was checked first because its GPU path uses the same conceptual
state scopes. The relevant path there is `get_result.py` ->
`model/srs_model.py` -> `model/rwkv_model.py` -> CUDA kernel. The local
SRS-benchmark checkpoint matched the bundled Anki `.pth` checkpoint, but the
full SRS-benchmark LMDB test databases were not present locally, so synthetic
stream probes were used. `SrsRWKV.forward_batch()` matched an explicit
one-stream-at-a-time replay through the same card, deck, note, preset, and
global modules to small floating-point tolerance:

- `ahead_logits` max abs diff: `1.31e-06`
- `w` max abs diff: `1.04e-07`
- `w_log_p` max abs diff: `9.06e-06`
- `p_logits` max abs diff: `1.67e-06`

This means SRS-benchmark batching is still stream-sequential per identity. Its
extra speed opportunity is the custom CUDA time-parallel scan inside long
streams, not a different state-application order.

The CUDA path could not be exercised on the local macOS/Apple Silicon machine:
Torch reported `torch.version.cuda=None`, `cuda_available=False`, and no CUDA
devices. MPS was available and ran synthetic SRS batches correctly, but it was
slower than CPU and did not use the custom CUDA op. Synthetic SRS forward
timings were about 54.6 ms CPU vs 84.9 ms MPS for 64 rows, and 98.6 ms CPU vs
297.0 ms MPS for 256 rows. The Darwin extension imported but did not register
the `torch.ops.rwkv.rwkv7_*` CUDA ops.

The Rust scan/reduce path was also checked and rejected for CPU. The ignored
`rwkv_scan_collection_benchmark` in `rslib/src/rwkv/mod.rs` captures
time-mixer coefficients from the global stream and compares normal sequential
recurrence with a CPU affine scan/reduce prototype. On a synthetic 50,000-review
collection with `RAYON_NUM_THREADS=8`, the normal global recurrence took about
114 ms while the best scan/reduce case took about 1.1 s. This prototype is not
the next CPU win; only revisit it for a real GPU implementation or a much
cheaper transform representation.

The synthetic benchmark collections used for these measurements were copied or
scratch SQLite collections under `/private/tmp`; replace the path or recreate
the same shapes if those files are gone. Do not run these benchmarks directly
against a live profile database. Collection-backed Rust benchmarks resolve each
loaded deck's current deck-config ID from either normalized deck protobufs or
legacy deck JSON and use it as the preset stream ID. They do not evaluate add-on
preset overlay rules; use the production replay path when those rules matter.
The shapes were:

- `rwkv-synthetic-50k.anki2`: 5,000 cards with 10 reviews each.
- `rwkv-synthetic-50k-long-cards.anki2`: 50 cards with 1,000 reviews each.
- `rwkv-synthetic-50k-one-stream.anki2`: one card with 50,000 reviews.

The main bulk warm-up benchmark is:

```sh
env RAYON_NUM_THREADS=8 \
  ANKI_RWKV_BULK_BENCH_COLLECTION=/private/tmp/rwkv-synthetic-50k.anki2 \
  ANKI_RWKV_BULK_BENCH_MODEL=/Users/jschoreels/workspace/anki/qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin \
  ANKI_RWKV_BULK_BENCH_PROFILE=0 \
  cargo test -p anki --release rwkv_bulk_collection_benchmark -- --ignored --nocapture
```

Useful variants:

- Add `ANKI_RWKV_BULK_BENCH_PROFILE=1` to print feature MLP, per-module, head,
  linear, norm, and single-timestep buckets. Linear, norm, and single-timestep
  timings are cumulative across Rayon workers, so they can exceed wall-clock
  time and should be used as relative hotspots.
- Add `ANKI_RWKV_BULK_BENCH_RECORD_PREDICTIONS=1` to exercise the calibration
  query lane.
- Add `ANKI_RWKV_BULK_BENCH_CHUNK_ROWS=<n>` to force an internal chunk size.

The scan/reduce benchmark command is:

```sh
env RAYON_NUM_THREADS=8 \
  ANKI_RWKV_SCAN_BENCH_COLLECTION=/private/tmp/rwkv-synthetic-50k.anki2 \
  ANKI_RWKV_SCAN_BENCH_MODEL=/Users/jschoreels/workspace/anki/qt/aqt/rwkv_inference/RWKV_trained_on_5000_10000.bin \
  ANKI_RWKV_SCAN_BENCH_BULK_SIZES=512,2048,8192,32768,50000 \
  cargo test -p anki --release rwkv_scan_collection_benchmark -- --ignored --nocapture
```

Measured CPU findings and changes:

- The existing Rayon bulk path was about 5x faster than single-thread replay on
  the broad synthetic 50,000-review collection: about 2.9-3.0 s with eight
  Rayon threads versus about 15.7 s with one thread.
- Long card streams were only modestly slower before the deeper changes:
  `rwkv-synthetic-50k-long-cards.anki2` took about 3.17 s and
  `rwkv-synthetic-50k-one-stream.anki2` took about 3.97 s. The bottleneck is
  therefore not just card-stream recurrence length.
- Python's `_RustRwkvRuntime.warm_up_reviews()` previously split backend calls
  by progress-report interval, which was only 500 reviews for a 50,000-review
  history. A chunk sweep on the broad synthetic collection took about 2,928 ms
  with the default 4,096-row Rust chunking, 3,484 ms with 1,000-row backend
  calls, and 3,053 ms with 8,192-row calls. Large Rust warm-ups now call the
  backend in at least 4,096-review chunks while preserving the existing small
  history progress cadence. The regression test is
  `test_rust_rwkv_warmup_chunk_size_preserves_small_progress_chunks`.
- An in-place recurrence-state update experiment was reverted because it was
  neutral to slightly slower in release benchmarks. Recurrence allocation was
  not the main CPU cost.
- The kept deeper CPU change is allocation/layout reduction in the bulk
  time/channel path. `Linear`, `Norm`, and lora helpers now have `apply_into()`
  variants, and `rslib/src/rwkv/bulk.rs` uses fixed per-row time-mix parts
  instead of allocating short vectors for every norm, projection, lora, and row
  output. Parity is covered by the bulk warm-up tests, which compare bulk replay
  with the per-review reference path.

After the allocation/layout change, broad synthetic clean release samples were
3,082 ms, 2,628 ms, and 2,711 ms. The profiled broad run moved from 3,600 ms
before the change to 3,228 ms after it. The long-card shape had one noisy
6,877 ms sample, then repeated at 2,748 ms, and the one-stream shape was
3,868 ms. With `ANKI_RWKV_BULK_BENCH_RECORD_PREDICTIONS=1`, the broad synthetic
collection took 5,570 ms. Treat these as local Apple Silicon measurements; the
important signal is that module and linear hotspot time moved in the intended
direction.

Before the allocation/layout change, a profiled broad synthetic run showed
`warmup_ms=3599.667`, with module buckets card/deck/note/preset/global at about
688.6/753.8/367.4/538.6/1114.1 ms, cumulative `linear_ms=12812.4`,
`norm_ms=1123.7`, and `single_timestep_ms=2339.4`. After the change, the same
profile shape showed `warmup_ms=3228.209`, module buckets
557.8/675.2/330.6/500.4/1020.4 ms, cumulative `linear_ms=12148.1`,
`norm_ms=1083.7`, and `single_timestep_ms=2290.1`.

Verification run during this work:

```sh
cargo test -p anki bulk_warm_up -- --nocapture
cargo fmt --all
just test-py
```

`bulk_warm_up` passed. `cargo fmt --all` completed but printed the repository's
existing nightly-rustfmt-option warnings. `just test-py` collected and ran the
RWKV scheduler tests, but the overall command failed in unrelated installer
tests.

Likely next targets:

- A true batched dense-projection path, such as row-batched GEMM for the many
  small `Linear` calls, is more promising than another recurrence-only CPU
  tweak. The profile remains projection/module dominated.
- A real GPU implementation would need to cover the SRS-benchmark-style
  time-parallel scan and the projection-heavy pointwise work. MPS through Torch
  was not enough on the local machine.
- The CPU scan/reduce prototype should stay as a benchmark and correctness
  reference, not as production direction, until the transform representation or
  execution device changes.

A follow-up pass later on 2026-07-02 implemented the row-batched projection
idea as a bit-exact blocked kernel (`Linear::apply_block_into` plus blocked
lora helpers, used by `rslib/src/rwkv/bulk.rs` with struct-of-arrays part
buffers and 32-row blocks). Because the blocked kernel preserves the
per-output-element accumulation order, the existing bulk parity tests still
pass bit-for-bit. Measured effects on the broad synthetic collection with
eight Rayon threads: cumulative `linear_ms` fell from about 12.1s to 10.2s and
linear call count fell from millions of per-row calls to about 509k block
calls, but wall time was unchanged (about 2.7-2.9s), and a 208,152-review
desktop collection replay was also unchanged (14.2-15.5s unrecorded, about
28.5s recorded). The explanation is that wall time is bounded by the serial
recurrence sweeps of single-stream modules: on the synthetic shape the deck,
preset, and global modules each have one stream, and their sweeps account for
roughly 1.9s of the 2.8s wall. Cores idle during every sweep, so making the
already-parallel pointwise stages faster does not move the wall until sweeps
overlap with pointwise work.

A later prototype moved module replay to a layer-major chunk order and
pipelines each chunk's recurrence/post stages with the next chunk's time-mixer
pointwise stage. The dependency is legal because sweep state for chunk k+1
only needs pointwise `x_norm` data; the stored time `x_shift` is pointwise and
does not depend on the recurrence matrix output. The prototype preserves the
per-review arithmetic order inside the blocked projection and recurrence
kernels, so the bulk parity tests remain bit-exact. On the same 208,502-review
copied desktop collection used for the 2026-07-04 real-data benchmark, release
bulk replay improved from 16.32s to 12.98s without prediction recording, and
from 33.52s to 27.56s with prediction recording. Only after this overlap exists
would a register-tiled multi-row NEON kernel (reusing one weight load across
several row accumulators, still bit-exact) be expected to pay off at the
wall-clock level.

On 2026-07-14, an exact four-row AVX2/FMA projection kernel was measured on a
Windows 11 Intel Core i7-9700K with eight Rayon workers. The kernel keeps four
output rows in registers across the input-column loop, reuses each weight-vector
load, and handles two input columns per inner-loop iteration without changing
any row's accumulation order. The first register-tiled version reduced a
deterministic 50,000-review, 5,000-card replay by 4.61%. Two-column unrolling
then reduced its median from 3.604s to 3.453s in five alternating pairs (4.20%
by separate medians, 4.50% by the paired median). A direct original-to-final
comparison reduced the median from 4.007s to 3.690s (7.90%, 1.086x); the final
build won four of five pairs, with one run reversed by a large background-load
spike. The isolated projection benchmark showed a 16-20% unrolling gain across
the representative 16/32/64/128/256-wide model shapes. The awkward-dimension
unit test covers zero skips and vector, scalar, input-column, and row tails
bit-for-bit. Prediction-enabled synthetic runs also report logloss, and bulk
parity now rejects an absolute sequential-vs-bulk logloss change above 1e-7.

Further i7-9700K experiments retained three more changes. First, the 32-wide
per-head recurrent-state update now uses a runtime-detected AVX2 implementation
that preserves the scalar multiply/subtract/add order and is bit-exact. It was
about 25% faster in isolation and reduced the 50,000-row replay by a paired
median 18.0% (separate medians 2.835s to 2.311s). Fusing the following output
calculation into that kernel was slower and was not retained. Second, sweeping
2,048/4,096/8,192/16,384/32,768-row chunks selected 8,192 rows: its three-run
median was 2.230s versus 2.337s at 16,384 rows, with every 8,192-row sample
faster. Third, when predictions are requested, answer and query normalization
and projection stages now enter the Rayon pool together. On 20,000 prediction
rows this won four of five alternating pairs, improving the paired median by
1.8%, while every run reported the identical logloss
`0.728417944047116`.

Several plausible x86 changes were rejected by end-to-end measurements. A
four-column projection unroll won its isolated microbenchmark but regressed the
full replay by a paired median 20.8%; an eight-row tile similarly turned a
0.1-4.3% isolated win into a 5.6% replay regression. A BLAS-style
`matrixmultiply` backend for disposable query rows was 1.5% slower than the
exact AVX2 kernel, despite preserving the measured logloss, so adding oneDNN or
oneMKL packing and deployment overhead is not justified for these 32-row
matrices. A `target-cpu=native` build was 4.4% faster than the portable runtime-
dispatched build and preserved synthetic logloss exactly, but remains a useful
machine-specific build option rather than a distributable binary assumption.

Across the original Windows baseline and the retained portable changes, five
alternating no-warmup 50,000-row runs reduced the separate median from 3.117s
to 2.211s (29.0%, 1.409x); the paired median reduction was 28.0%, and the final
build won all five pairs. The original and final collection benchmark both
reported logloss `1.228385120180924`. The final deterministic 5,000-row
prediction benchmark reports logloss `1.130982198417313`.

A final set of 9700K experiments did not justify further production changes.
Treating answer and query as one 64-row projection block, so an eight-row
kernel could share weight loads between them, ranged from 0.7% slower to 4.4%
faster in isolated representative shapes; most large shapes were effectively
flat, and the equivalent eight-row full-model kernel had already regressed by
5.6%. A matched Rust 1.97 MSVC PGO build was trained on both 50,000-row
state-only and 20,000-row prediction workloads. Against an uninstrumented build
from the same compiler, its state-only paired median was 1.1% slower amid large
background-load outliers, and its prediction paired median was effectively
flat (-0.06%); prediction logloss was identical at `0.728417944047116`.
Finally, a three-round Rayon sweep on 50,000 rows measured medians of
4.082/3.080/2.815/2.664s for 4/6/7/8 workers, respectively, confirming that all
eight physical cores should remain active. Prediction logloss was identical at
`1.130982198417313` for every tested worker count.

The same follow-up pass also moved the desktop warm-up bridge to a packed
binary payload (`warm_up_reviews_packed`) and released the GIL during warm-up
chunks and snapshot serialization; these help the Python-side build pipeline
and UI responsiveness, which the pure-Rust benchmarks above do not measure. A
copy of the desktop collection used for the replay measurements lives at
`/private/tmp/rwkv-main-profile-copy.anki2`; refresh or recreate it before
trusting new numbers, and check machine load first: a concurrent heavy
process inflated replay samples by 1.5-2x during this session.

On 2026-07-11, state-only replay gained a second level of pipelining across
scope modules. A `(chunk, module)` node depends on the previous module for that
chunk and the previous chunk for that module; nodes on the same anti-diagonal
therefore run concurrently without changing chronological state application or
floating-point operation order. On the copied 208,502-review desktop
collection, the profiled one-call replay fell from 12.44s to 9.88s. Clean
samples were 9.04s and 9.44s. The cross-call/cross-chunk parity test compares
the final state snapshot and runtime cache with sequential replay exactly.

The desktop bridge must expose several internal 16,384-row chunks to one native
call for this wavefront to fill. On the same collection, simulated bridge calls
of 16,384/65,536/131,072 rows measured 13.48s/10.58s/10.26s. State-only bridge
calls therefore use up to 131,072 reviews, while calibration recording retains
the existing 16,384-row calls. The larger state-only call still releases the
Python GIL, and a roughly 208,000-review rebuild reports progress between its
two native calls.

When replaying historical reviews, Anki resolves each card's current FSRS preset
once, including any matching add-on preset overlay, and uses that preset for the
card's retained review history. This approximates the card as staying in its
currently resolved preset for its lifetime without repeatedly evaluating add-on
routing rules.

If **RWKV support** is enabled in the Dynamic Preset Selection add-on,
and the current FSRS preset overlay includes structured `simulator_rules`, as
produced by the dynamic preset add-on for interval-split presets, RWKV
re-evaluates those rules against historical replay facts for every review. In
particular, interval bounds use the card's previous historical interval at the
time of the review, so a card that crosses an `ivl` threshold during replay can
move from the young preset stream to the mature preset stream. Rules that depend
on mutable present-day searches, note fields, tags, or deck membership are still
evaluated from the current collection state and remain an approximation for old
reviews.

The cache also stores the previous review id per card, because incremental
replay needs the elapsed time from each card's prior review. It also stores the
previous interval and review count per card so interval-split dynamic preset
rules can be applied consistently to newer revlogs after a restart. If the
count of historical revlogs through the cached checkpoint changes, if the
configured RWKV model content changes, or if the local cache schema changes, the
cache is treated as stale and rebuilt from history. Changing
the effective global replay choice also makes the cache stale, because the same
historical reviews may be replayed into different preset streams.

## Review Undo And Redo

RWKV review state participates in Anki's review undo model. An answered review
can change five recurrent state scopes:

- card
- note
- deck
- preset
- global

Undoing a review must restore every mutated scope. Restoring only card state is
incorrect, because the shared note, deck, preset, or global streams would still
remember the undone review and could affect later predictions.

The desktop stateful backend keeps a bounded rollback queue aligned with
Anki's undo counters. Each answered review records a rollback frame containing
the state immediately before and after the review. Undo restores the pre-review
snapshot and moves the frame to the redo side. Redo restores the post-review
snapshot and moves the frame back to the undo side. The frame also retains the
full curve prediction shown for the answered card, so an undo redraw can reuse
the exact result without another model call even when wall-clock elapsed seconds
have advanced. The embedded Rust runtime also snapshots its small per-card
runtime state, including feature counters and the cached recall curve, so hidden
runtime bookkeeping rolls back with the five serialized RWKV state blobs.

Rollback state is transient desktop memory. It is not stored in the collection
and is not synced. If the desktop backend is restarted, Anki reconstructs RWKV
state from the local cache plus any newer revlog rows when possible, and only
reviews answered after that warm-up are available in the live rollback queue.
If undo or redo arrives while backend execution or warm-up is already in
progress, Anki does not block the UI or mutate the competing runtime state. It
marks resident state unready so canonical history is replayed before further
RWKV use.

The current serialized state size is about `278,810` bytes for all five scopes.
Because redo support stores both pre-review and post-review snapshots, a
rollback frame is about `557,620` bytes plus small metadata and runtime-state
overhead. The default 30-review rollback depth therefore needs about `16.7 MB`
for serialized RWKV state; a `25 MB` memory budget leaves room for Python
object overhead and normal Anki undo objects.

When an RWKV undo frame is applied in the reviewer, the rollback frame returns
the restored card id. The reviewer queues those ids and shows them before
falling back to the normal review queue, so repeated undo restores answered
cards in reverse review order. Transient RWKV queue score maps are not cleared
by undo itself; later queue refreshes can replace them from the restored state.
Even when no live RWKV rollback frame is available, undo displays Anki's restored
queue directly without waiting for RWKV queue scoring. Review input stays blocked
from the undo request through presentation of the restored card, including when
the reviewer temporarily loses focus. A failed undo releases its input block.

## Rust/NEON Parity Coverage

RWKV Rust/NEON inference parity is covered by replaying Torch-generated trace
files through the Rust runner. On 2026-06-26, a copied collection with 200,000
chronological usable revlog answers was traced with Torch in eval mode and then
replayed with the embedded Rust/NEON implementation using the exact same feature
vectors.

Scalar probability drift stayed at float-noise level:

- Max absolute error: `0.000001073`
- Mean absolute error: `0.000000085`
- RMSE: `0.000000119`
- p99 absolute error: `0.000000358`
- p999 absolute error: `0.000000536`

The 200,000th checkpoint printed zero probability error to nine decimal places,
which means the final scalar probability matched at that precision; it does not
prove that every hidden-state element was identical. This parity check covers
inference math and recurrent state accumulation over long review histories, but
it intentionally does not cover Rust feature construction or deterministic ID
encoding differences.
