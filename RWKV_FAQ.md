# RWKV FAQ

This FAQ explains RWKV as a spaced-repetition algorithm and summarizes what
the RWKV support in this Anki fork currently does. It uses the benchmark
description, the linked message-level discussions, and the repository
implementation. It intentionally leaves out individual bug reports,
temporary workarounds, and
subjective comparisons unless they clarify a stable behavior.

Behavior can differ between RWKV variants, add-ons, forks, and versions. The
fork-specific statements below describe the current repository and may change
as the code changes.

Last reviewed: 2026-12-15.

## Sources

- [TheMoeWay: deck-scope question](https://discord.com/channels/617136488840429598/1525841501622370476/1551521915452002356)
- [TheMoeWay: calibration-bucket question](https://discord.com/channels/617136488840429598/1525841501622370476/1552174896539238511)
- [TheMoeWay: RWKV-Instant interval explanation](https://discord.com/channels/617136488840429598/1525841501622370476/1553715420295462957)
- [Anki: RWKV-Curve/Instant question](https://discord.com/channels/368267295601983490/1526305928603766784/1552363440973025311)
- [Anki: deck/preset context reply](https://discord.com/channels/368267295601983490/1526305928603766784/1552364924376850545)
- [Anki: mobile-support reply](https://discord.com/channels/368267295601983490/1347982145418694747/1553731488997052537)
- [Reddit: fork description](https://www.reddit.com/r/Anki/comments/1w0p9qc/comment/paqq1oe/)
- [SRS benchmark: RWKV features](https://github.com/open-spaced-repetition/srs-benchmark#features-note)
- GitHub, 2026-10-31 — [FSRS7-Instant experiment](https://github.com/open-spaced-repetition/srs-benchmark/pull/360)

## Table of contents

- [Terminology](#terminology)
- [1. What RWKV is and how it learns](#1-what-rwkv-is-and-how-it-learns)
  - [What is RWKV?](#what-is-rwkv)
  - [Does RWKV train itself on my collection?](#does-rwkv-train-itself-on-my-collection)
  - [What features does RWKV use?](#what-features-does-rwkv-use)
  - [Does RWKV use card content?](#does-rwkv-use-card-content)
  - [Does RWKV adapt to different users and subjects?](#does-rwkv-adapt-to-different-users-and-subjects)
- [2. RWKV-Instant and RWKV-Curve](#2-rwkv-instant-and-rwkv-curve)
  - [How do RWKV-Instant and RWKV-Curve differ?](#how-do-rwkv-instant-and-rwkv-curve-differ)
  - [Why does fresh review information matter?](#why-does-fresh-review-information-matter)
  - [How do intervals and desired retention fit in?](#how-do-intervals-and-desired-retention-fit-in)
  - [How do answer buttons affect the model?](#how-do-answer-buttons-affect-the-model)
- [3. Collection, deck, and preset scope](#3-collection-deck-and-preset-scope)
  - [What scope does the model use?](#what-scope-does-the-model-use)
  - [Can decks and presets have different behavior?](#can-decks-and-presets-have-different-behavior)
  - [What happens when a card or preset moves?](#what-happens-when-a-card-or-preset-moves)
- [4. Scheduling, limits, and workload](#4-scheduling-limits-and-workload)
  - [Do load balancing and review fuzz apply to RWKV?](#do-load-balancing-and-review-fuzz-apply-to-rwkv)
  - [How does the fork handle daily review limits?](#how-does-the-fork-handle-daily-review-limits)
  - [Can RWKV-Instant repeat a card when same-day reviews are disabled?](#can-rwkv-instant-repeat-a-card-when-same-day-reviews-are-disabled)
  - [How do the same-day settings interact?](#how-do-the-same-day-settings-interact)
  - [Does RWKV override standard sibling burying?](#does-rwkv-override-standard-sibling-burying)
  - [Does RWKV guarantee fewer reviews than FSRS?](#does-rwkv-guarantee-fewer-reviews-than-fsrs)
- [5. Calibration and prediction history](#5-calibration-and-prediction-history)
  - [What does a calibration bucket mean?](#what-does-a-calibration-bucket-mean)
  - [Does the first answer on a new card count?](#does-the-first-answer-on-a-new-card-count)
  - [How are learning and relearning steps represented?](#how-are-learning-and-relearning-steps-represented)
- [6. History and state in this fork](#6-history-and-state-in-this-fork)
  - [Which review events enter the RWKV history?](#which-review-events-enter-the-rwkv-history)
  - [How is RWKV state rebuilt?](#how-is-rwkv-state-rebuilt)
  - [Which model does the fork use, and what does leak-free mean?](#which-model-does-the-fork-use-and-what-does-leak-free-mean)
- [7. Platform and implementation scope](#7-platform-and-implementation-scope)
  - [Does the fork run on mobile?](#does-the-fork-run-on-mobile)
  - [Is this an official Anki release?](#is-this-an-official-anki-release)
  - [How much memory does RWKV use, and what can make it faster?](#how-much-memory-does-rwkv-use-and-what-can-make-it-faster)
  - [What does this fork add to Anki?](#what-does-this-fork-add-to-anki)
- [Repository code references](#repository-code-references)

## Terminology

- **R** means estimated retrievability: the probability that a card will be
  recalled at a given moment.
- **Desired retention (DR)** is a target retrievability used by interval-based
  scheduling. It is a scheduling target, not a new set of model weights.
- **Model state** is the information carried forward between review events. In
  a recurrent model, it is what lets the next prediction depend on prior
  history.
- **RWKV-Instant** is the more dynamic variant. It predicts recall directly and
  does not treat the displayed interval as its only scheduling signal.
- **RWKV-Curve** is the interval-producing variant. It presents the model's
  behavior through a more conventional forgetting-curve-style schedule.

## 1. What RWKV is and how it learns

### What is RWKV?

RWKV is a neural-network-based spaced-repetition scheduler. The SRS benchmark
describes its modified RWKV architecture as combining properties of recurrent
neural networks and Transformers. In a scheduler, the model processes review
events and produces a recall prediction or another scheduling signal.

The important difference from a small formula that only transforms the current
card's interval and grade is that RWKV can carry information from a longer
review history. In the benchmark, that history includes all cards in the
collection. The exact inputs and scheduling behavior depend on the RWKV model
variant and the integration using it.

### Does RWKV train itself on my collection?

Not in normal use. The model weights are trained beforehand. When the fork
loads RWKV for a collection, it replays the available review history and
updates model state; it does not run a per-user gradient-optimization step
before making predictions.

This distinction is useful:

- **Pretraining** learns shared model weights from many users.
- **State updates** adapt those weights to the current collection's review
  history.

State adaptation can make the model personal without copying another user's
memories into the collection. The exact state representation is an
implementation detail, not a claim that the model has one independent neural
network per user.

### What features does RWKV use?

The benchmark describes RWKV as using interval lengths and grades together
with features such as:

- review duration;
- the number of new and reviewed cards completed that day;
- sibling-card information;
- deck and preset hierarchy; and
- calendar context such as the day, month, and year.

The available features are model- and build-dependent. A feature listed by the
benchmark should not be assumed to exist in every RWKV fork or every model
version.

### Does RWKV use card content?

The benchmark dataset contains review metadata rather than card text, images,
or audio, so the benchmarked RWKV model does not learn from card content. The
fork's scheduling inputs are review events and collection metadata, not a
semantic analysis of the words or images on a card.

### Does RWKV adapt to different users and subjects?

Yes, through the combination of shared pretrained weights and collection
history. The model can use learner-level signals while also receiving card,
note, deck, and preset context. This allows it to adapt without requiring a
separate parameter-optimization run for each user.

That does not guarantee better predictions for every collection. Benchmark
results are population-level measurements, and individual behavior, data
quality, and the model version still matter.

## 2. RWKV-Instant and RWKV-Curve

| Variant          | Scheduling behavior                                                                                           | Main consequence                                                                                                           |
| ---------------- | ------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| **RWKV-Instant** | Predicts the probability of recall immediately before a review and orders cards from the current model state. | The displayed interval is not authoritative; a card may return sooner or later than a conventional scheduler would choose. |
| **RWKV-Curve**   | Uses RWKV predictions to produce interval-based, forgetting-curve-style scheduling.                           | Intervals and due dates are easier to interpret, while the model still uses its learned state.                             |

### How do RWKV-Instant and RWKV-Curve differ?

RWKV-Instant predicts recall directly at the moment a review is considered. It
does not assume a traditional monotonic forgetting curve, so its outputs can
look unusual: it may not reach exactly 100%, and a predicted recall
probability can sometimes increase with time when other state features change.

RWKV-Curve exposes the model through interval-producing behavior. It is the
closer fit for a user who wants a conventional interval display while still
using RWKV's learned representation. This distinction is also illustrated in
the [RWKV-Curve/Instant discussion](https://discord.com/channels/368267295601983490/1526305928603766784/1552363440973025311).

### Why does fresh review information matter?

An experimental
[FSRS7-Instant study](https://github.com/open-spaced-repetition/srs-benchmark/pull/360)
keeps FSRS-7's formula and updates its 34 parameters after each review. On users
1–300, it reports 7.1% lower per-user mean LogLoss than FSRS-7 when predictions
use parameters updated up to review time (0.3269 versus 0.3519). When predictions
instead use parameters from just after the card's previous review, the reported
change is +0.4%, with the 95% confidence interval for the paired LogLoss
difference including zero. The scheduling-time comparison therefore shows no
comparable improvement.

These results support the value of fresh review information for predicting
current retrievability. They remain experimental prediction-accuracy results;
they do not measure achieved retention or review workload. For the practical
effect on the displayed count, see
[How should I interpret the due count in RWKV-Instant?](FAQ.md#how-should-i-interpret-the-due-count-in-rwkv-instant)

### Which model does RWKV-Instant use?

Anki uses the models for your chosen size. Each size has a two-head model
and an Instant-Only model. Both can estimate how long an answer will take.

- If you use RWKV-Instant without RWKV-Curve, only the Instant-Only model
  runs. FSRS supplies due dates, intervals and memory states. Card Info
  shows FSRS stability and retrievability. RWKV workload simulation needs
  RWKV-Curve.
- If any preset also uses RWKV-Curve, including as Instant's fallback, the
  two-head model supplies intervals, the forgetting curve and workload
  simulation. Big and Small use the Instant-Only model for instant predictions.
  Tiny combines predictions from both models. All three pairs use the
  Instant-Only model's answer-time estimate.
- **Use one model for RWKV** under Advanced lets both schedulers share the
  two-head model to reduce memory use. It has no effect with only one scheduler.

Saving a model size or the one-model setting applies the new choice immediately.
If it changes the models in use, Anki offers to rebuild RWKV state from history;
if the models are unchanged, it keeps the existing state. Choosing **Cancel**
leaves RWKV state unavailable until you build it, for example with **Build Cache**
in Deck Options.
Saving a preset that turns RWKV-Curve on also switches at once. Details:
[integration report](docs/rwkv-sm98-2026-11-10.MD).

### How do intervals and desired retention fit in?

An interval is an important input and output for conventional scheduling, but
it is not RWKV-Instant's only signal. Instant uses the current predicted recall
and queue policy to decide which cards to present; the displayed interval does
not by itself determine the next review. The [fork's interval explanation](https://discord.com/channels/617136488840429598/1525841501622370476/1553715420295462957)
describes the same separation between Instant and interval-producing
schedulers.

The fork contains hooks for desired-retention overrides and reads desired
retention from the relevant scheduling context. An add-on or configuration can
provide different targets for different cards or decks when its integration
matches the fork. Changing desired retention changes scheduling targets; it
does not retrain the RWKV weights.

### How do answer buttons affect the model?

Again, Hard, Good, and Easy are review outcomes supplied to the scheduler.
Again represents a failure; Hard, Good, and Easy represent increasing levels
of successful recall. Using Hard as a substitute for Again gives the model a
different signal from the one intended by Anki's grading semantics.

The fork also distinguishes learning, relearning, filtered, manually
rescheduled, and ordinary review events. Their state labels and queue handling
are described in the implementation sections below.

## 3. Collection, deck, and preset scope

### What scope does the model use?

The benchmark describes RWKV as reading the review history of all cards. The
fork also carries context for cards, notes, decks, presets, and collection-wide
state. As a result, a review in one deck can contribute to shared learner
context while deck and preset features tell the model where that review came
from. This collection-wide behavior is the subject of the [deck-scope question](https://discord.com/channels/617136488840429598/1525841501622370476/1551521915452002356),
and a separate [deck/preset discussion](https://discord.com/channels/368267295601983490/1526305928603766784/1552364924376850545)
highlights the contextual features.

This is not the same as treating all subjects as identical. It means that the
model can combine general learner signals with subject- and deck-specific
context.

### Can decks and presets have different behavior?

Yes. Deck and preset hierarchy are available to the model, and Anki's normal
deck and preset settings continue to apply. Desired-retention and review-limit
values can also be resolved from the applicable deck or preset.

There is no general promise that decks are statistically independent. If strict
isolation is required, use separate profiles or another explicit isolation
boundary rather than relying only on deck names.

### What happens when a card or preset moves?

Moving a card, changing its deck hierarchy, or changing its preset changes the
context used by the scheduler. The fork can therefore recalculate dependent
card, note, deck, or preset state and change predictions or due ordering.
That is a consequence of a stateful, hierarchy-aware scheduler; it is not a
permanent deletion of review history.

## 4. Scheduling, limits, and workload

### Where do I select the scheduler?

In Deck Options, use **Scheduler → Review scheduler** to choose FSRS-6,
FSRS-7, RWKV-Curve, or RWKV-Instant for the preset. Instant adds a separate
**Fallback : Due-Date Calculator**: choose FSRS or Curve for stored due dates
used by mobile sync and statistics. Instant ignores those dates when selecting
reviews. The separate Curve and Instant enable switches have
been replaced by these selectors. Older FSRS versions are no longer offered;
existing saved choices are preserved until you explicitly select a current model.

**Machine Learning Based scheduling** remains collection-wide. Choosing a model
enables it; other presets keep their own model choices. Turning it off restores
SM2 for native intervals, while the existing per-preset RWKV settings remain
independent.

### Do load balancing and review fuzz apply to RWKV?

**Enable load balancer** and **Enable review fuzz** in Deck Options are both
collection-wide switches. The review-fuzz tooltip currently says "this preset",
but the scheduler reads the collection-wide setting.

| Scheduling path                          | Load balancer                                                                           | Review fuzz                                          |
| ---------------------------------------- | --------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| **RWKV-Curve while reviewing**           | Yes, for day-based answer intervals up to 90 days, within the available fuzz window.    | Yes, for day-based passing answer intervals.         |
| **RWKV-Instant scored review selection** | No. Instant chooses eligible reviews from current recall predictions and spacing rules. | No. Fuzz does not change Instant's recall threshold. |

Instant's **Fallback : Due-Date Calculator** still uses these settings when
calculating day-based answer intervals, whether the fallback is FSRS or Curve.
Those stored due dates are used by mobile clients and statistics; they do not
determine when a scored review becomes eligible in Instant.

The interval rules have a few exceptions:

- Disabling review fuzz leaves the load balancer without a range of days to
  choose from, so it cannot spread reviews across days even if its switch is on.
- Curve uses seconds for generated intervals below 12 hours in the learning
  queues or below one day in the Review queue. Same-day reviews must be enabled
  for generated short intervals. Review fuzz and load balancing apply to
  whole-day review intervals.
- Day-based intervals below 2.5 days receive no fuzz. Curve's Again interval
  when answering a review card is also clamped without fuzz or load balancing.

The separate **Reschedule With RWKV-Curve** bulk action currently bypasses both
settings. It writes the predicted whole-day intervals and due dates directly;
the live-answer behavior above applies when reviewing cards.

### How does the fork handle daily review limits?

The fork still uses Anki's normal review limits and queue truncation. RWKV
orders or filters candidates, after which the applicable limits determine how
many cards are gathered. The current code does not solve for a requested daily
cap by automatically changing desired retention or rewriting intervals.

The RWKV-specific `minimum_reviews_per_day` setting is a floor used by Instant
ordering, not a maximum. It applies to the selected deck and its subdecks as one
group, pulling the lowest-retrievability cards if needed. Enable **Also honor
subdeck minimums** on a deck to enforce its direct subdecks' own minimums;
each subdeck independently decides whether to include its children. This option
is deck-specific and can be applied to all subdecks when saving. Same-day-review
exemptions and the option that lets new cards ignore the review limit can also
make the final count differ from a simple cap.

Reviews pulled forward to reach the minimum use the review limit before new
cards do. When the review limit also applies to new cards, a minimum equal to
the maximum reviews can leave no new cards. Turn on **New cards ignore minimum
reviews** in Daily Limits to gather and show new cards first; the minimum then
only fills the review capacity left after them, and new cards do not count
toward it. With Instant enabled, these settings and **Also honor subdeck
minimums** appear in Daily Limits in either layout; **New cards ignore minimum
reviews** is greyed out while the minimum is 0. Instant workload forecasts follow
the same order.

With Instant, a review is due when RWKV predicts its recall has dropped below
the target, not when its FSRS due date has passed. The Congratulations screen
says the review limit was reached only when the limit holds back reviews that
Instant considers due, and Custom study's **Available review cards** counts the
same reviews. **Increase today's review card limit** only raises the cap: it
shows more cards only when the limit was holding some back, and it does not
change **Minimum reviews per day**, which keeps counting the reviews actually
done today.

### Can RWKV-Instant repeat a card when same-day reviews are disabled?

Turning off **Allow same day review for (re)learning steps** blocks ordinary
same-day repeats selected by RWKV-Instant. It also makes FSRS and RWKV-Curve
schedule generated intervals in whole days. Configured learning and
relearning steps still apply.

**Skip learning and relearning queues with FSRS/RWKV** determines where the
steps go. Turn it on to schedule a preset `10m` step as a review due in ten
minutes. Generated intervals under one day also use Review when same-day
reviews are enabled. In Review, these cards follow the selected review order,
daily review limits, and applicable Instant spacing rules.

Same-day Again answers do not add another lapse or trigger leech handling,
across queue settings and schedulers. This also covers rescheduling filtered
decks and **Grade Now**. A review card's first answer of a scheduler day still
adds a lapse when answered Again; later answers that day do not, even after an
earlier successful answer. All answers remain in review history and update the
model.

### How do the same-day settings interact?

FSRS-7 and RWKV-Curve decide answer intervals, while RWKV-Instant independently
decides whether a review card can enter the queue. They share **Allow same day
review for (re)learning steps**, which is shown when FSRS or Instant is enabled.
The decision tree shows both paths. When Instant is enabled, its spacing
minimums also apply to learning/relearning selection, including Learn ahead:

```mermaid
flowchart TD
    A{"Scheduling path"}

    A -->|FSRS-7 / RWKV-Curve| D{"Does a preset step<br/>apply to this answer?"}
    D -->|Yes| E["Use the configured step delay"]
    D -->|No| F{"Allow same day review for<br/>(re)learning steps On?"}
    F -->|No| C["Schedule as Review<br/>Minimum interval: 1 day"]
    F -->|Yes| G{"Under the queue's short-interval cutoff?<br/>12 hours in learning, one day in Review"}
    G -->|Yes| H["Use the generated delay"]
    G -->|No| C

    E --> B{"Skip learning and<br/>relearning queues?"}
    H --> B
    B -->|Yes| R["Schedule a timed review"]
    B -->|No| S["Use a learning or relearning queue"]
    R --> Q{"RWKV-Instant enabled?"}
    S --> Q
    Q -->|No| P
    Q -->|Yes| L

    A -->|RWKV-Instant| I{"Allow same day review for<br/>(re)learning steps On?"}
    I -->|No| J["Same-day RWKV review repeat blocked"]
    I -->|Yes| L{"Minimum other answers reached<br/>since this card's last answer,<br/>or was that on an earlier study day?"}
    L -->|No| M["Wait for enough other answers"]
    L -->|Yes| N{"Minimum seconds elapsed<br/>since this card's last answer?"}
    N -->|No| O["Wait for enough elapsed time"]
    N -->|Yes| P["Card eligible for selection<br/>Other queue conditions still apply"]
```

The **Same-Day Repeats** row sets minimum other reviews and elapsed seconds
between repeats. Both must be satisfied; a value of `0`
removes that minimum. Their defaults are **5 other answers** and **30 seconds**.
The minimum number of other answers resets each study day, so the last cards
answered in a small deck are available again the next day.
For example, values of **3** and **90** require both three other answers and
90 elapsed seconds before the card can repeat while RWKV-Instant is enabled.
This includes learning/relearning cards, even when a step is already due or
Learn ahead would offer it early. Waiting preserves the card's saved interval
and learning steps. Learning cards continue to follow those intervals; Instant's
recall threshold is not added to their selection rules.

**Allow same day review for (re)learning steps** defaults to on. RWKV-Instant
can select ordinary same-day reviews through its recall and spacing rules,
including cards with a future stored review day. For cards with a timed step
in Review, the due time and spacing rules determine eligibility.

### Does RWKV override standard sibling burying?

No. The fork uses Anki's normal bury settings: `bury_new`, `bury_reviews`, and
`bury_interday_learning`. RWKV-Instant does not decide independently whether
sibling cards are buried. The deck configuration remains the source of that
policy.

### Does RWKV guarantee fewer reviews than FSRS?

No. Predictive accuracy and workload are different measurements. A model can
predict recall well without producing a fixed number of reviews, and
RWKV-Instant can request short-term reviews when its current state predicts
that a card is at risk.

The fork therefore does not provide a universal conversion such as “RWKV at
90% equals FSRS at 90%,” nor does it guarantee a particular review count for a
given desired-retention value.

## 5. Calibration and prediction history

### What does a calibration bucket mean?

A calibration graph groups reviews by predicted recall probability and compares
the predictions with the observed outcomes. A 90% bucket means that the
reviews in that bucket were predicted near 90%; it is not a permanent label
attached to a card. This is the interpretation behind the [calibration-bucket question](https://discord.com/channels/617136488840429598/1525841501622370476/1552174896539238511)
in the discussion.

For RWKV, a graph can replay the current model over historical reviews. Anki
does not reliably record which scheduler produced every historical prediction,
so a replay shows what the current model would predict for the past, not
necessarily what it predicted on the original review date.

### Does thinking longer count as a break before the card?

No. RWKV uses the question timer's start to measure the break since the
previous answer, even when Anki asks for a prediction after you reveal the
answer. A history replay estimates that start by subtracting the logged
duration from the answer time. If you exceeded the deck's time limit, the
logged duration is capped, so replay can give a different prediction.
Previously saved predictions keep their original values.

### Does the first answer on a new card count?

In this fork's RWKV calibration cache, an eligible first learning answer is
included and receives a prediction before the answer is applied. It is not the
same model context as a mature review: when enabled, the first answer can use
elapsed time since card creation, while later reviews use elapsed time since
the previous review.

The history builder retains the learning sequence used for replay, so an older
superseded sequence may not be replayed. This is a property of the fork's
calibration history, not a statement that all external graphs use the same
filtering rules.

### How are learning and relearning steps represented?

The replay assigns explicit states to learning, review, relearning, filtered,
manual, and rescheduled events. Learning and relearning events also use their
corresponding queues; mature reviews use the review queue.

The prediction cache records the revlog identifier, prediction, sample role,
and fold information, but not every state label directly in the cache row. A
graph that needs to separate learning, relearning, and mature reviews should
join the cache to the corresponding revlog data.

## 6. History and state in this fork

### Which review events enter the RWKV history?

The current replay query accepts revlog types 0 through 5 and excludes filtered
rows with `type = 3` and `factor = 0`. Eligible learning, review, relearning,
filtered, manual, and rescheduled events can therefore affect the replayed
state.

The code does not assign a fixed numerical weight such as “one filtered review
changes R by X.” The effect depends on the trained model, the preceding state,
and the other features in the review sequence.

### How is RWKV state rebuilt?

The fork reconstructs RWKV state by replaying eligible history in order and
refreshing the prediction cache. Live answers update the relevant model state
immediately; a rebuild is the mechanism used to bring cached state back in
line with the collection history after a substantial change.

The exact time and memory cost depend on the collection, the model, and the
runtime. The repository does not define one fixed rebuild time for all users.

### Which model does the fork use, and what does leak-free mean?

The bundled model weights are not covered by the code's license: see
[WEIGHTS-NOTICE.md](qt/aqt/rwkv_inference/WEIGHTS-NOTICE.md).

In **Deck Options → RWKV → Advanced**, you can choose a size for this profile.
Build 126 uses the same models as build 124. They use the time when a card
appears and do not use the six extra inputs that describe the review session.

| Size            | Two-head model | Instant-Only model |
| --------------- | -------------- | ------------------ |
| Small (default) | SM118          | SM113              |
| Tiny            | SM130th        | SM130io            |
| Big             | SM91s2         | SM99               |

If you used build 125’s session models, Anki rebuilds RWKV state once from
your review history. This keeps your size, one-model setting and existing
due dates. We restored the earlier models while we investigate a report of
unexpected RWKV-Instant counts after restarting Anki.
The [model report](docs/rwkv-next-family-2026-12-03.MD) describes build 125’s
models and the Big curve correction retained in build 126.

The show-time retrain of the release (SM92) stays a preserved choice for profiles
that already hold it (Deck Options lists it only for them): it is the small
model (SM63) retrained so that the time since a card's last review is measured the way Anki
measures it, up to the moment the card is shown, not up to the moment it is
answered. It only pays off once Anki schedules by querying the model at show time
(retrievability below the desired retention). Until then the normal-input model
is better: on normal inputs SM63 scores 0.30003 Curve / 0.27654 Instant against
0.30024 / 0.27676 for SM92 (722 users). SM92 stays bundled.

In the public training data, a card that was deleted before the export is
missing from the cards table. A naive feature builder then marks its note,
deck and preset as missing, which tells a model that the card will be deleted
later. Live Anki never reviews a deleted card, so that is information from the
future. SM72 and SM92 were trained and scored without it: the three missing-identity
inputs are always zero, and the fork forces them to zero whenever SM72
(all its cool-downs, from epoch 15, 20 and 25) or SM92 is selected. The fork's history replay already skips deleted cards' reviews, so
every replayed review has its real note, deck and preset.

On held-out users, with leak-free inputs for every model, SM72's LogLoss is
within about 0.4% of the big model (1 leak-free epoch) and within about 0.2%
of the original big model used at the time, for both Curve and Instant. On the inputs Anki
actually gives (intervals measured when the card is shown), SM92's Instant
LogLoss is about 0.3% lower than SM72's and its Curve LogLoss is unchanged. See
[the model documentation](docs/rwkv.MD#show-time-retrain-of-the-release-sm92)
for the full tables.

## 7. Platform and implementation scope

### Does the fork run on mobile?

The [fork description](https://www.reddit.com/r/Anki/comments/1w0p9qc/comment/paqq1oe/)
is desktop-focused. A [mobile-support reply](https://discord.com/channels/368267295601983490/1347982145418694747/1553731488997052537)
reports that AnkiWeb sync works, while the mobile client falls back to FSRS-6
scheduling rather than running the desktop fork's FSRS-7 or RWKV behavior.
Verify the current fork release before relying on that behavior, because
mobile support is version-specific.

### Is this an official Anki release?

No. The [fork description](https://www.reddit.com/r/Anki/comments/1w0p9qc/comment/paqq1oe/)
describes it as an unofficial, experimental build for testing scheduling ideas
in real use. It should not be treated as a promise about the behavior or
support policy of official Anki releases.

### How much memory does RWKV use, and what can make it faster?

RWKV maintains a memory state for each reviewed card and note. Larger
collections, longer review histories and larger models generally require more
memory.

#### How much RAM should I expect RWKV to use?

The following measurements show **memory after loading a saved cache / peak
memory during a full rebuild**.

| Model configuration |      10,000 cards |        50,000 cards |         100,000 cards |
| ------------------- | ----------------: | ------------------: | --------------------: |
| Tiny — shared       |  76 MiB / 235 MiB |   157 MiB / 406 MiB |     272 MiB / 580 MiB |
| Tiny — two models   |  98 MiB / 370 MiB |   254 MiB / 694 MiB |     481 MiB / 996 MiB |
| Small — shared      |  80 MiB / 255 MiB |   166 MiB / 467 MiB |     296 MiB / 658 MiB |
| Small — two models  | 105 MiB / 406 MiB |   277 MiB / 811 MiB |   526 MiB / 1,120 MiB |
| Big — two models    | 251 MiB / 688 MiB | 944 MiB / 1,475 MiB | 1,579 MiB / 2,237 MiB |

These figures are medians of three independent measurements using a release
build on an ARM64 Mac, with synthetic collections averaging five answers per
reviewed card and one card per note.

They include the Python and Rust inference process. Allow additional memory
for Anki's interface, database operations, add-ons, media and other
applications.

Your review history also matters. For example, with 50,000 cards and two
Small models, increasing the number of answers per card from an average of
five to twenty increased memory after loading from 277 MiB to 353 MiB.

A full rebuild temporarily requires more memory. RWKV automatically adjusts
the amount of work performed in each batch according to available memory.

#### Which settings should I use on a computer with limited resources?

Open **Deck Options → RWKV → Advanced**.

- **Tiny** is recommended when memory or processing power is limited.
- **Small** is the default and offers a balance between prediction accuracy
  and resource consumption.
- **Big** is more computationally demanding and requires considerably more
  memory.
- **Use one model for RWKV** reduces memory consumption when using both
  RWKV-Instant and RWKV-Curve, including Curve as a fallback. The trade-off
  is slightly lower Instant prediction accuracy.

For example, with 50,000 reviewed cards, sharing one Small model reduced
memory consumption by approximately **40%** and peak rebuild memory by
**42%**.

If you only use one RWKV scheduler, only one model is already loaded.

You can also check **Estimated state RAM / disk** in Deck Options for an
estimate based on your own collection. This estimate covers stored card and
note states only.

#### Does my processor matter?

Yes. RWKV includes several CPU optimizations, including SIMD instructions
that allow the processor to perform multiple calculations simultaneously.

| Processor architecture                       | Optimizations                          |
| -------------------------------------------- | -------------------------------------- |
| ARM64, including Apple Silicon               | NEON                                   |
| Supported Intel and AMD x86-64 processors    | AVX2 and FMA                           |
| Processors without the required instructions | Scalar fallback for those calculations |

These optimizations are selected automatically.

Some older or entry-level processors and virtual machines may lack the
required instructions and therefore benefit less from these optimizations.
This can make rebuilding model state and updating large review queues
noticeably slower.

#### How can I make RWKV-Instant faster on large decks?

Under **Deck Options → RWKV → Advanced**, enable both of the following options.

1. **Precompute next card before this card answer**
2. **Use faster, approximate queue updates**

The first option allows Anki to prepare the next card in advance while
updating the review queue in the background.

The second reduces the number of cards whose retrievability (R) needs to be
recomputed after each answer.

With **Ascending retrievability**, RWKV initially scores the entire review
queue. Subsequent updates focus on the most promising candidates, using a
default batch of 512 cards.

- 384 cards with the lowest previously estimated probability of recall.
- 128 rotating candidates from nearby positions in the queue.

Other cards retain their previous estimates until refreshed.

#### How accurate are approximate queue updates?

Backtests on a vocabulary deck showed very high agreement with full queue
updates.

| Candidates refreshed | Decisions tested | Same next card | Within the top five |
| -------------------- | ---------------: | -------------: | ------------------: |
| 512                  |              351 |           100% |                100% |
| 1,024                |            8,000 |         99.25% |              99.91% |

In the longer experiment, the approximate queue selected the same card as the
full queue on **7,940 out of 8,000 decisions**.

Both queues used precomputation. These results measure agreement in next-card
selection. Results can vary depending on your collection and answers.

A card outside the refreshed candidates can occasionally become the best next
review while retaining an older estimate. If you prefer a complete
recalculation after every answer, disable precomputation.

[512-candidate backtest](docs/rwkv-candidate-refresh-backtest.MD) · [8,000-decision simulation](docs-site/manual/deck-options.mdx#use-faster-approximate-queue-updates)

### What does this fork add to Anki?

The current fork integrates RWKV with Anki's existing collection and scheduler
model. In practical terms, it provides:

- RWKV-Instant and RWKV-Curve scheduling modes;
- replay and incremental updates over review history;
- deck, preset, card, note, and collection context;
- calibration and prediction-history support;
- desired-retention and review-limit integration; and
- normal Anki learning, relearning, review, queue-limit, and sibling-burying
  behavior around the RWKV prediction layer.

These are integration capabilities, not guarantees that every model version
will improve retention, reduce workload, or behave like FSRS.

## Repository code references

The fork-specific statements above are primarily grounded in these repository
areas:

- `qt/aqt/rwkv_scheduler.py` for model inputs, replay, prediction caching,
  desired-retention resolution, and calibration handling;
- `rslib/src/rwkv/` for RWKV history queries and state processing;
- `rslib/src/storage/revlog/` for revlog filtering and review kinds;
- `rslib/src/decks/limits.rs` for daily limits and RWKV minimum-review
  handling;
- `rslib/src/scheduler/answering/` and
  `rslib/src/scheduler/queue/builder/` for answer transitions, queueing, and
  sibling burying;
- `rslib/src/scheduler/states/` for review fuzz, load balancing, and intraday
  interval rules; and
- `rslib/src/scheduler/rwkv.rs` for applying bulk RWKV-Curve rescheduling.
