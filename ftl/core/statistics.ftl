# The date a card will be ready to review
statistics-due-date = Due
# The count of cards waiting to be reviewed
statistics-due-count = Due
# Shown in the Due column of the Browse screen when the card is a new card
statistics-due-for-new-card = New #{ $number }

## eg 16.8s (3.6 cards/minute)

statistics-cards-per-min = { $cards-per-minute } cards/minute
statistics-average-answer-time = { $average-seconds }s ({ statistics-cards-per-min })

## A span of time studying took place in, for example
## "(studied 30 cards) in 3 minutes"

statistics-in-time-span-seconds =
    { $amount ->
        [one] in { $amount } second
       *[other] in { $amount } seconds
    }
statistics-in-time-span-minutes =
    { $amount ->
        [one] in { $amount } minute
       *[other] in { $amount } minutes
    }
statistics-in-time-span-hours =
    { $amount ->
        [one] in { $amount } hour
       *[other] in { $amount } hours
    }
statistics-in-time-span-days =
    { $amount ->
        [one] in { $amount } day
       *[other] in { $amount } days
    }
statistics-in-time-span-months =
    { $amount ->
        [one] in { $amount } month
       *[other] in { $amount } months
    }
statistics-in-time-span-years =
    { $amount ->
        [one] in { $amount } year
       *[other] in { $amount } years
    }
# Shown at the bottom of the deck list, and in the statistics screen.
# eg "Studied 3 cards in 13 seconds today (4.33s/card)."
# The { statistics-in-time-span-seconds } part should be pasted in from the English
# version unmodified.
statistics-studied-today =
    Studied { statistics-cards }
    { $unit ->
        [seconds] { statistics-in-time-span-seconds }
        [minutes] { statistics-in-time-span-minutes }
        [hours] { statistics-in-time-span-hours }
        [days] { statistics-in-time-span-days }
        [months] { statistics-in-time-span-months }
       *[years] { statistics-in-time-span-years }
    } today
    ({ $secs-per-card }s/card)

##

statistics-cards =
    { $cards ->
        [one] { $cards } card
       *[other] { $cards } cards
    }
statistics-notes =
    { $notes ->
        [one] { $notes } note
       *[other] { $notes } notes
    }
# a count of how many cards have been answered, eg "Total: 34 reviews"
statistics-reviews =
    { $reviews ->
        [one] { $reviews } review
       *[other] { $reviews } reviews
    }
# This fragment of the tooltip in the FSRS simulation
# diagram (Deck options -> FSRS) shows the total number of
# cards that can be recalled or retrieved on a specific date.
statistics-memorized = {$memorized} cards memorized
statistics-today-title = Today
statistics-today-again-count = Again count:
statistics-today-type-counts = Learn: { $learnCount }, Review: { $reviewCount }, Relearn: { $relearnCount }, Filtered: { $filteredCount }
statistics-today-no-cards = No cards have been studied today.
statistics-today-no-mature-cards = No mature cards were studied today.
statistics-today-correct-mature = Correct answers on mature cards: { $correct }/{ $total } ({ $percent }%)
statistics-counts-total-cards = Total
statistics-counts-new-cards = New
statistics-counts-young-cards = Young
statistics-counts-mature-cards = Mature
statistics-counts-suspended-cards = Suspended
statistics-counts-buried-cards = Buried
statistics-counts-filtered-cards = Filtered
statistics-counts-learning-cards = Learning
statistics-counts-relearning-cards = Relearning
statistics-counts-title = Card Counts
statistics-counts-separate-suspended-buried-cards = Separate suspended/buried cards

## Retention represents your actual retention from past reviews, in
## comparison to the "desired retention" setting of FSRS, which forecasts
## future retention. Retention is the percentage of cards whose first review of
## the day with an interval ≥ 1 day was marked as "Hard," "Good," or "Easy"
## within a specific time period.
##
## Most of these strings are used as column / row headings in a table.
## (Excluding -title and -subtitle)
## It is important to keep these translations short so that they do not make
## the table too large to display on a single stats card.
##
## N.B. Stats cards may be very small on mobile devices and when the Stats
##      window is certain sizes.

statistics-true-retention-title = Retention
statistics-true-retention-subtitle = Pass rate for each card's first review of the day with an interval ≥ 1 day.
statistics-true-retention-tooltip = If you are using FSRS, your retention is expected to be close to your desired retention. Please keep in mind that data for a single day is noisy, so it's better to look at monthly data.
statistics-true-retention-range = Range
statistics-true-retention-pass = Pass
statistics-true-retention-fail = Fail
# This will usually be the same as statistics-counts-total-cards
statistics-true-retention-total = Total
statistics-true-retention-count = Count
statistics-true-retention-retention = Retention
# This will usually be the same as statistics-counts-young-cards
statistics-true-retention-young = Young
# This will usually be the same as statistics-counts-mature-cards
statistics-true-retention-mature = Mature
statistics-true-retention-all = All
statistics-true-retention-today = Today
statistics-true-retention-yesterday = Yesterday
statistics-true-retention-week = Last week
statistics-true-retention-month = Last month
statistics-true-retention-year = Last year
statistics-true-retention-all-time = All time
# If there are no reviews within a specific time period, the retention
# percentage cannot be calculated and is displayed as "N/A."
statistics-true-retention-not-applicable = N/A

##

statistics-range-all-time = all
statistics-range-1-year-history = last 12 months
statistics-range-all-history = all history
statistics-range-deck = deck
statistics-range-collection = collection
statistics-range-search = Search
statistics-card-ease-title = Card Ease
statistics-card-difficulty-title = Card Difficulty
statistics-card-stability-title = Card Stability
statistics-card-stability-subtitle = The delay at which retrievability falls to 90%.
statistics-median-stability = Median stability
statistics-card-retrievability-title = Card Retrievability
statistics-card-ease-subtitle = The lower the ease, the more frequently a card will appear.
statistics-card-difficulty-subtitle2 = The higher the difficulty, the slower stability will increase.
statistics-retrievability-subtitle = The probability of recalling a card today.
# eg "3 cards with 150-170% ease"
statistics-card-ease-tooltip =
    { $cards ->
        [one] { $cards } card with { $percent } ease
       *[other] { $cards } cards with { $percent } ease
    }
statistics-card-difficulty-tooltip =
    { $cards ->
        [one] { $cards } card with { $percent } difficulty
       *[other] { $cards } cards with { $percent } difficulty
    }
statistics-retrievability-tooltip =
    { $cards ->
        [one] { $cards } card with { $percent } retrievability
       *[other] { $cards } cards with { $percent } retrievability
    }
statistics-future-due-title = Future Due
statistics-future-due-subtitle = The number of reviews due in the future.
statistics-added-title = Added
statistics-added-subtitle = The number of new cards you have added.
statistics-reviews-count-subtitle = The number of questions you have answered.
statistics-reviews-time-subtitle = The time taken to answer the questions.
statistics-answer-buttons-title = Answer Buttons
# eg Button: 4
statistics-answer-buttons-button-number = Button
# eg Times pressed: 123
statistics-answer-buttons-button-pressed = Times pressed
statistics-answer-buttons-subtitle = The number of times you have pressed each button.
statistics-reviews-title = Reviews
statistics-reviews-time-checkbox = Time
statistics-in-days-single =
    { $days ->
        [0] Today
        [1] Tomorrow
       *[other] In { $days } days
    }
statistics-in-days-range = In { $daysStart }-{ $daysEnd } days
statistics-days-ago-single =
    { $days ->
        [1] Yesterday
       *[other] { $days } days ago
    }
statistics-days-ago-range = { $daysStart }-{ $daysEnd } days ago
statistics-running-total = Running total
statistics-cards-due =
    { $cards ->
        [one] { $cards } card due
       *[other] { $cards } cards due
    }
statistics-backlog-checkbox = Backlog
statistics-intervals-title = Review Intervals
statistics-intervals-subtitle = Delays until review cards are shown again.
statistics-intervals-day-range =
    { $cards ->
        [one] { $cards } card with a { $daysStart }~{ $daysEnd } day interval
       *[other] { $cards } cards with a { $daysStart }~{ $daysEnd } day interval
    }
statistics-intervals-day-single =
    { $cards ->
        [one] { $cards } card with a { $day } day interval
       *[other] { $cards } cards with a { $day } day interval
    }
statistics-stability-day-range =
    { $cards ->
        [one] { $cards } card with a { $daysStart }~{ $daysEnd } day stability
       *[other] { $cards } cards with a { $daysStart }~{ $daysEnd } day stability
    }
statistics-stability-day-single =
    { $cards ->
        [one] { $cards } card with a { $day } day stability
       *[other] { $cards } cards with a { $day } day stability
    }
# hour range, eg "From 14:00-15:00"
statistics-hours-range = From { $hourStart }:00~{ $hourEnd }:00
statistics-hours-correct = { $correct }/{ $total } correct ({ $percent }%)
statistics-hours-correct-info = → (not 'Again')
# the emoji depicts the graph displaying this number
statistics-hours-reviews = 📊 { $reviews } reviews
# the emoji depicts the graph displaying this number
statistics-hours-correct-reviews = 📈 { $percent }% correct ({ $reviews })
statistics-hours-title = Hourly Breakdown
statistics-hours-subtitle = Review success rate for each hour of the day.
# shown when graph is empty
statistics-no-data = NO DATA
statistics-calendar-title = Calendar

## An amount of elapsed time, used in the graphs to show the amount of
## time spent studying. For example, English would show "5s" for 5 seconds,
## "13.5m" for 13.5 minutes, and so on.
##
## Please try to keep the text short, as longer text may get cut off.

statistics-elapsed-time-seconds = { $amount }s
statistics-elapsed-time-minutes = { $amount }m
statistics-elapsed-time-hours = { $amount }h
statistics-elapsed-time-days = { $amount }d
statistics-elapsed-time-months = { $amount }mo
statistics-elapsed-time-years = { $amount }y

##

statistics-average-for-days-studied = Average for days studied
# This term is used in a variety of contexts to refers to the total amount of
# items (e.g., cards, mature cards, etc) for a given period, rather than the
# total of all existing items.
statistics-total = Total
statistics-days-studied = Days studied
statistics-average-answer-time-label = Average answer time
statistics-average = Average
statistics-median-interval = Median interval
statistics-due-tomorrow = Due tomorrow
# This string, ‘Daily load,’ appears in the ‘Future due’ table and represents a
# forecasted estimate of the number of cards expected to be reviewed daily in 
# the future. Unlike the other strings in the table that display actual data 
# derived from the current scheduling (e.g., ‘Average’, ‘Due tomorrow’),
# ‘Daily load’ is a projection based on the given data.
statistics-daily-load = Daily load
# eg 5 of 15 (33.3%)
statistics-amount-of-total-with-percentage = { $amount } of { $total } ({ $percent }%)
statistics-average-over-period = Average over period
statistics-reviews-per-day =
    { $count ->
        [one] { $count } review/day
       *[other] { $count } reviews/day
    }
statistics-minutes-per-day =
    { $count ->
        [one] { $count } minute/day
       *[other] { $count } minutes/day
    }
statistics-cards-per-day =
    { $count ->
        [one] { $count } card/day
       *[other] { $count } cards/day
    }
statistics-median-ease = Median ease
statistics-median-difficulty = Median difficulty
statistics-average-retrievability = Average retrievability
statistics-estimated-total-knowledge = Estimated total knowledge
statistics-save-pdf = Save PDF
statistics-saved = Saved.
statistics-stats = stats
statistics-title = Statistics

## RWKV toolbar and diagnostics

statistics-rwkv-ready = Context loaded
statistics-rwkv-disabled = RWKV is disabled in all presets.
statistics-rwkv-setup = Open Setup to enable RWKV-Instant for one or more presets. You can also choose RWKV-Instant or RWKV-Curve in Deck Options.
statistics-rwkv-setup-open = Open Setup
statistics-rwkv-loading = Preparing RWKV state…
statistics-rwkv-missing = State files are missing or unreadable.
statistics-rwkv-declined = The state build was postponed.
statistics-rwkv-failed = RWKV state could not be built.
statistics-rwkv-write-failed = The context is loaded, but the state could not be saved.
statistics-rwkv-cold = The RWKV context is not loaded.
statistics-rwkv-build = Rebuild state
statistics-rwkv-prepare = Prepare calibration data
statistics-rwkv-preparing = Preparing calibration data…
statistics-rwkv-fsrs-preset = FSRS calibration · Preset { $current_count } of { $total_count }
statistics-rwkv-fsrs-validation = Validation progress · { $percent }%
statistics-rwkv-aligning = Matching RWKV reviews to FSRS validation folds…
statistics-rwkv-saving = Saving RWKV calibration predictions…
statistics-rwkv-reading = Reading cached predictions…
statistics-rwkv-read-failed = Could not load predictions. See the diagnostic report for details.
statistics-rwkv-empty = No current calibration data. Prepare predictions for this profile to see the graphs.
statistics-rwkv-no-pairs = No matching RWKV and FSRS predictions for eligible reviews.
statistics-rwkv-no-days = No graded reviews in the last 30 days.
statistics-rwkv-no-predictions = No RWKV predictions are available for this period.
statistics-rwkv-cache = Prediction cache shared with Search Stats Extended
statistics-rwkv-files = State files
statistics-rwkv-size = Size
statistics-rwkv-modified = Last modified
statistics-rwkv-unavailable = Unavailable
statistics-rwkv-export = Export diagnostics…
statistics-rwkv-copy = Copy diagnostics
statistics-rwkv-copied = Copied
statistics-rwkv-report = RWKV diagnostics
statistics-rwkv-back = Back to dashboard
statistics-rwkv-daily = Daily recall
statistics-rwkv-by-day = Per day
statistics-rwkv-last = Last
statistics-rwkv-reviews = reviews
statistics-rwkv-window = Number of reviews across study days
statistics-rwkv-invalid = Enter a positive whole number of reviews.
statistics-rwkv-only = Gap only
statistics-rwkv-previous = Previous observation
statistics-rwkv-next = Next observation
statistics-rwkv-recall = Actual recall
statistics-rwkv-predicted = RWKV prediction
statistics-rwkv-matched =
    { $total ->
        [one] { $count } of { $total } review matched
       *[other] { $count } of { $total } reviews matched
    }
statistics-rwkv-skipped = No reviews
statistics-rwkv-simulated = { $count } predictions for cards from the next study day
statistics-rwkv-simulating = Estimating recall for days without reviews…
statistics-rwkv-gap = Gap (actual − predicted)
statistics-rwkv-points = pp
statistics-rwkv-calibration = Calibration
statistics-rwkv-ideal = Perfect calibration
statistics-rwkv-probability = Predicted recall
statistics-rwkv-paired = { $count } matched reviews
statistics-rwkv-lower = Lower scores are better.
statistics-rwkv-error = Prediction error (pp)
statistics-rwkv-disagreement = RWKV − FSRS (pp)
statistics-rwkv-filter = Hide groups with fewer than 200 reviews
statistics-rwkv-hidden = { $count } reviews hidden
statistics-rwkv-all-hidden = No groups have 200 reviews yet. Clear the filter to show all groups.
statistics-rwkv-workload = Workload
statistics-rwkv-horizon = Days
statistics-rwkv-paths = Paths
statistics-rwkv-project = Run projection
statistics-rwkv-projecting = Projecting workload…
statistics-rwkv-projection-help = Project daily workload starting with the rest of today. Reviews due are the reviews done plus those still due at the end of the day. Reviews done account for deck limits. Longer periods and more paths take more time.
statistics-rwkv-projection-failed = Could not finish the projection. Try again.
statistics-rwkv-no-cards = No eligible cards match this search.
statistics-rwkv-partial = Preliminary results
statistics-rwkv-done = Reviews done
statistics-rwkv-due = Reviews due
statistics-rwkv-minutes = Study time (min)
statistics-rwkv-average-recall = Average R of reviews
statistics-rwkv-average-recall-help = Average predicted recall just before each review. New cards and same-day repeats are excluded.
statistics-rwkv-memorized = Total memorized
statistics-rwkv-memorized-help = Predicted recall added up over all studied cards in the projection at the end of each day.
statistics-rwkv-deck-limits = Deck limits
statistics-rwkv-limit-help = Use this limit for all reviews in the projection. Leave it empty to use your deck limits. Your deck options do not change.
statistics-rwkv-total = Total over { $days } days
statistics-rwkv-backlog = Still due after { $days } days
statistics-rwkv-average = Average over { $days } days
statistics-rwkv-change = Change from the end of today
statistics-rwkv-central = Central scenario
statistics-rwkv-range = Scenario range
statistics-rwkv-mean = Mean
statistics-rwkv-estimate = Estimated range
statistics-rwkv-percentiles = 5th–95th percentile
statistics-rwkv-instant-help = The line follows the central answer scenario. Shading shows the spread of simulated workloads for each day. The range above the graph compares whole paths.
statistics-rwkv-insufficient = Too little history to calibrate answer variability. The projection uses model probabilities.
statistics-rwkv-curve-help = The line shows the daily mean. Shading estimates the spread from simulated answers. Actual workload can fall outside this range.

## These strings are no longer used - you do not need to translate them if they
## are not already translated.

statistics-average-stability = Average stability
statistics-average-interval = Average interval
statistics-average-ease = Average ease
statistics-average-difficulty = Average difficulty

## RWKV setup guide

statistics-rwkv-setup-tab = Setup
statistics-rwkv-setup-title = Set up RWKV-Instant
statistics-rwkv-setup-differences = Show only settings diverging from their recommended values
statistics-rwkv-setup-no-differences = All available recommendations match your selection.
statistics-rwkv-setup-show-all = Show all settings
statistics-rwkv-setup-current-values = Current values by preset
statistics-rwkv-setup-filtered = Clear the filter to see all settings and restore options.
statistics-rwkv-setup-guide = Choose your presets, then apply the recommendations or adjust individual settings.
statistics-rwkv-setup-preset-settings = Preset settings
statistics-rwkv-setup-scope = Preset
statistics-rwkv-setup-all = All presets
statistics-rwkv-setup-used = All presets in use
statistics-rwkv-setup-unused = Presets without decks
statistics-rwkv-setup-show-unused = Show presets without decks
statistics-rwkv-setup-edited-count = { $count } changed
statistics-rwkv-setup-hidden = hidden
statistics-rwkv-setup-global = These settings affect the entire collection, including presets outside your selection.
statistics-rwkv-setup-multiple = Set changes multiple presets. Deck overrides stay in place.
statistics-rwkv-setup-decks = Changes apply to decks using this preset. Deck overrides stay in place.
statistics-rwkv-setup-apply = Apply recommended deck settings
statistics-rwkv-setup-set = Set
statistics-rwkv-setup-undo = Undo last change
statistics-rwkv-setup-revert = Revert
statistics-rwkv-setup-saved = Saved
statistics-rwkv-setup-saving = Saving…
statistics-rwkv-setup-auto = Set and Apply save immediately.
statistics-rwkv-setup-bulk = These recommendations also change collection settings
statistics-rwkv-setup-instant = Selecting RWKV-Instant also enables machine learning for the entire collection.
statistics-rwkv-setup-show-limits = Show limits by preset
statistics-rwkv-setup-hide-limits = Hide limits by preset
statistics-rwkv-setup-current-limits = Current max / min
statistics-rwkv-setup-suggested = Suggested max / min
statistics-rwkv-setup-missing-history = No history
statistics-rwkv-setup-suggestion-count = Updates { $count } of { $total } presets
statistics-rwkv-setup-common-limits = Set applies these limits to all { $count } selected presets.
statistics-rwkv-setup-limits-match = All available suggestions match your limits.
statistics-rwkv-setup-deck-count = Decks
statistics-rwkv-setup-apply-limits = Apply each preset’s suggestion
statistics-rwkv-setup-skip-empty = Presets without history keep their limits.
statistics-rwkv-setup-info = Optional recommendation
statistics-rwkv-setup-repeats = Let repeats through so the daily limit counts distinct review cards.
statistics-rwkv-setup-new = Keep introducing new cards after reaching your review limit.
statistics-rwkv-setup-approximate = With precomputation on, checking fewer cards speeds up large queues at the cost of precision.
statistics-rwkv-setup-match = Matches recommendation
statistics-rwkv-setup-warning = Differs from recommendation
statistics-rwkv-setup-changed = Settings changed. Check the updated values and try again.
statistics-rwkv-setup-loading = Loading presets…
statistics-rwkv-setup-limits = The maximum is your stopping point. The minimum prevents RWKV from stopping too early.
statistics-rwkv-setup-per-deck = Shared presets combine review history across decks. Each deck inherits the full suggested limits unless overridden.
statistics-rwkv-setup-unsaved = Unsaved
statistics-rwkv-setup-history = The maximum is based on your busiest study days (90th percentile over the last 60 complete days). The minimum is half.
statistics-rwkv-setup-max-min = { $maximum } max / { $minimum } min
statistics-rwkv-setup-no-history = No answers in the last 60 complete days. Keep your limits or enter your own.
statistics-rwkv-setup-use = Apply suggestion
statistics-rwkv-setup-retention = Keep your own recall target. Instant uses it to decide when to show cards.
statistics-rwkv-setup-spacing = Before repeating a card, RWKV waits for both minimums. Set either to 0 to disable it.
statistics-rwkv-setup-no-gap = Applying recommendations sets a 60-second gap where both values are zero.
statistics-rwkv-setup-other-reviews =
    { $count ->
        [one] other review
       *[other] other reviews
    }
statistics-rwkv-setup-answers =
    { $count ->
        [one] answer
       *[other] answers
    }
statistics-rwkv-setup-steps = Clearing the steps removes fixed delays for learning and relearning cards.
statistics-rwkv-setup-personal = Mixed means the selected presets have different values.
statistics-rwkv-setup-optional = Optional settings
statistics-rwkv-setup-speed = Use 1 for fresh estimates after every answer, or a higher value to reduce work between cards.
statistics-rwkv-setup-counts = Show the remaining count to see how your workload changes as you study.
statistics-rwkv-setup-shared = Collection settings
statistics-rwkv-setup-preferences = Anki preferences
statistics-rwkv-setup-on = On
statistics-rwkv-setup-off = Off
statistics-rwkv-setup-none = None
statistics-rwkv-setup-invalid = Check the values. The minimum cannot exceed the maximum.
statistics-rwkv-setup-other = Other
statistics-rwkv-setup-mixed = Mixed
statistics-rwkv-setup-retry = Retry
statistics-rwkv-setup-restore = Restore original settings
statistics-rwkv-setup-restore-action = Restore
statistics-rwkv-setup-include = Include changes shared by the entire collection
statistics-rwkv-setup-revert-to = Revert to { $value }
statistics-rwkv-setup-revert-each = Revert to each original
statistics-rwkv-setup-reverted = Reverted
statistics-rwkv-setup-restored = Restored
statistics-rwkv-setup-undone = Undone
statistics-rwkv-setup-undo-revert = Undo revert
statistics-rwkv-setup-undo-restore = Undo restore
statistics-rwkv-setup-last = Last change
statistics-rwkv-setup-discard = Discard edit
statistics-rwkv-setup-drafts = Use Set to save. Closing the dashboard discards drafts.
statistics-rwkv-setup-excludes = Keeps your daily limits, retention, preferences and optional settings.
statistics-rwkv-setup-complete = Recommended deck settings applied
statistics-rwkv-setup-preferences-left = Optional preferences to review
statistics-rwkv-setup-dependency = Machine learning stays on while a preset uses RWKV.
statistics-rwkv-setup-back = Machine learning is still on. Turning it off changes only the scheduler for the entire collection.
statistics-rwkv-setup-sm2 = Turn off machine learning (SM-2)
statistics-rwkv-setup-overrides = Decks with their own maximum
statistics-rwkv-setup-shared-presets = Presets used by several decks
statistics-rwkv-setup-shared-decks = { $count } decks
statistics-rwkv-setup-why-instant = Chooses the next card from your predicted recall instead of a fixed due date.
statistics-rwkv-setup-why-order = Shows the cards you’re most likely to forget first.
statistics-rwkv-setup-why-learning = Lets RWKV decide when to repeat a new card.
statistics-rwkv-setup-why-relearning = Lets RWKV decide when to repeat a missed card.
statistics-rwkv-setup-why-precompute = Prepares the next card while you answer to reduce waiting after grading.
statistics-rwkv-setup-why-machine = Enables prediction-based scheduling across the collection.
statistics-rwkv-setup-why-skip = Keeps learning cards in the same queue as other reviews.
statistics-rwkv-setup-why-same-day = Allows cards with steps to return later today.
statistics-rwkv-setup-why-ahead = Prevents Anki from showing learning cards early when the queue is empty.
statistics-rwkv-setup-why-intervals = Hides intervals that don’t determine when Instant will show a card.
statistics-rwkv-setup-switches = Enabling machine learning also switches these presets
statistics-rwkv-setup-original-sm2 = Originally SM-2. Reverting Instant alone keeps machine learning on.
statistics-rwkv-setup-still-changed = Use Restore for other changes, including
statistics-rwkv-setup-affected = Affected presets
statistics-rwkv-setup-both = Enter both values before choosing Set.
statistics-rwkv-setup-whole = Enter a whole number from { $low } to { $high }.
statistics-rwkv-setup-external = Excluded from Restore because they changed outside Setup
