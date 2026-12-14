// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

mod current;
mod learning;
mod preview;
mod relearning;
mod review;
mod revlog;

#[cfg(test)]
mod preview_s90_tests;

use anki_i18n::I18n;
use fsrs::NextStates;
use fsrs::FSRS;
use rand::prelude::*;
use rand::rngs::StdRng;
use revlog::RevlogEntryPartial;

use super::queue::BuryMode;
use super::states::load_balancer::LoadBalancerContext;
use super::states::steps::LearningSteps;
use super::states::CardState;
use super::states::FilteredState;
use super::states::NormalState;
use super::states::SchedulingStates;
use super::states::StateContext;
use super::timespan::answer_button_time_collapsible;
use super::timing::SchedTimingToday;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::config::BoolKey;
use crate::deckconfig::DeckConfig;
use crate::deckconfig::LeechAction;
use crate::decks::Deck;
use crate::prelude::*;
use crate::revlog::RevlogReviewKind;
use crate::scheduler::fsrs::dynamic_desired_retention::DynamicDesiredRetentionStates;
use crate::scheduler::fsrs::memory_state::fsrs_item_for_memory_state;
use crate::scheduler::fsrs::memory_state::fsrs_memory_state_for_params;
use crate::scheduler::fsrs::memory_state::fsrs_memory_state_for_s90;
use crate::scheduler::fsrs::memory_state::get_decay_from_params;
use crate::scheduler::fsrs::params_fingerprint;
use crate::scheduler::fsrs::preset::FsrsPreset;
use crate::scheduler::fsrs::round_to_two_decimals;
use crate::scheduler::fsrs::uses_fractional_intervals;
use crate::scheduler::rwkv::card_reviewed_today;
use crate::scheduler::states::fuzz::ReviewFuzzConfig;
use crate::scheduler::states::PreviewState;
use crate::search::SearchNode;
use crate::storage::FsrsReviewRetrievabilityCacheRow;
use crate::storage::FsrsReviewRetrievabilitySampleRole;

const AUTO_SUSPEND_TAG: &str = "auto-suspend";
const LEECH_TAG: &str = "leech";

#[derive(Copy, Clone)]
pub enum Rating {
    Again,
    Hard,
    Good,
    Easy,
}

pub struct CardAnswer {
    pub card_id: CardId,
    pub current_state: CardState,
    pub new_state: CardState,
    pub rating: Rating,
    pub answered_at: TimestampMillis,
    pub milliseconds_taken: u32,
    pub custom_data: Option<String>,
    pub desired_retention_override: Option<f32>,
    pub desired_retention_override_is_final: bool,
    pub rwkv_s90: Option<f32>,
    pub rwkv_retrievability: Option<f32>,
    pub rwkv_review_kind: Option<u32>,
    pub from_queue: bool,
}

impl CardAnswer {
    fn cap_answer_secs(&mut self, max_secs: u32) {
        self.milliseconds_taken = self.milliseconds_taken.min(max_secs * 1000);
    }
}

/// Holds the information required to determine a given card's
/// current state, and to apply a state change to it.
struct CardStateUpdater {
    card: Card,
    deck: Deck,
    original_deck: Deck,
    config: DeckConfig,
    fsrs_preset: FsrsPreset,
    timing: SchedTimingToday,
    now: TimestampSecs,
    fuzz_seed: Option<u64>,
    review_fuzz_config: ReviewFuzzConfig,
    /// Set if FSRS is enabled.
    fsrs_next_states: Option<NextStates>,
    /// Set if FSRS is enabled.
    desired_retention: Option<f32>,
    /// Set if FSRS has a pre-answer retrievability for this review.
    fsrs_review_retrievability: Option<f32>,
    /// Set if dynamic DR is enabled; indexed by answer button order.
    dynamic_desired_retentions: Option<[f32; 4]>,
    fsrs_short_term_with_steps: bool,
    fsrs_learning_queues_disabled: bool,
    count_review_lapse: bool,
    fsrs_allow_short_term: bool,
}

impl CardStateUpdater {
    fn next_answer_states(
        &self,
        current: CardState,
        context: &StateContext,
    ) -> Result<SchedulingStates> {
        let mut states = current.next_states(context);
        if self.fsrs_preset.fsrs_version == crate::deckconfig::FsrsVersion::Seven
            && context.fsrs_next_states.is_some()
        {
            let fsrs = FSRS::new(&self.fsrs_preset.params)?;
            states.update_next_memory_states(|state| state.stability = fsrs.s90((*state).into()));
        }
        states.dynamic_desired_retentions = self.dynamic_desired_retentions;
        states.dynamic_desired_retention_enabled =
            self.fsrs_preset.dynamic_desired_retention.is_some();
        Ok(states)
    }

    /// Returns information required when transitioning from one card state to
    /// another with `next_states()`. This separate structure decouples the
    /// state handling code from the rest of the Anki codebase.
    pub(crate) fn state_context<'a>(
        &'a self,
        load_balancer_ctx: Option<LoadBalancerContext<'a>>,
    ) -> Result<StateContext<'a>> {
        let fsrs_again_s90 = if self.config.inner.leech_only_if_young {
            self.fsrs_next_states
                .as_ref()
                .map(|states| {
                    fsrs_memory_state_for_params(
                        &self.fsrs_preset.params,
                        fsrs::MemoryState {
                            stability: states.again.memory.stability,
                            difficulty: states.again.memory.difficulty,
                            stability_fast: states.again.memory.stability_fast,
                        },
                    )
                    .map(|state| state.stability)
                })
                .transpose()?
        } else {
            None
        };

        Ok(StateContext {
            fuzz_factor: get_fuzz_factor(self.fuzz_seed),
            steps: self.learn_steps(),
            graduating_interval_good: self.config.inner.graduating_interval_good,
            graduating_interval_easy: self.config.inner.graduating_interval_easy,
            initial_ease_factor: self.config.inner.initial_ease,
            hard_multiplier: self.config.inner.hard_multiplier,
            easy_multiplier: self.config.inner.easy_multiplier,
            interval_multiplier: self.config.inner.interval_multiplier,
            review_fuzz_config: self.review_fuzz_config,
            maximum_review_interval: self.config.inner.maximum_review_interval,
            fsrs_minimum_interval_secs: self.config.inner.fsrs_minimum_interval_secs,
            leech_threshold: self.config.inner.leech_threshold,
            count_review_lapse: self.count_review_lapse,
            leech_only_if_young: self.config.inner.leech_only_if_young,
            fsrs_again_s90,
            load_balancer_ctx: load_balancer_ctx
                .map(|load_balancer_ctx| load_balancer_ctx.set_fuzz_seed(self.fuzz_seed)),
            relearn_steps: self.relearn_steps(),
            lapse_multiplier: self.config.inner.lapse_multiplier,
            minimum_lapse_interval: self.config.inner.minimum_lapse_interval,
            in_filtered_deck: self.deck.is_filtered(),
            preview_delays: if let DeckKind::Filtered(deck) = &self.deck.kind {
                PreviewDelays {
                    again: deck.preview_again_secs,
                    hard: deck.preview_hard_secs,
                    good: deck.preview_good_secs,
                }
            } else {
                Default::default()
            },
            fsrs_next_states: self.fsrs_next_states.clone(),
            fsrs_short_term_with_steps_enabled: self.fsrs_short_term_with_steps,
            fsrs_learning_queues_disabled: self.fsrs_learning_queues_disabled,
            fsrs_allow_short_term: self.fsrs_allow_short_term,
            fsrs_fractional_intervals: uses_fractional_intervals(&self.fsrs_preset.params),
        })
    }

    fn learn_steps(&self) -> LearningSteps<'_> {
        LearningSteps::new(&self.config.inner.learn_steps)
    }

    fn relearn_steps(&self) -> LearningSteps<'_> {
        LearningSteps::new(&self.config.inner.relearn_steps)
    }

    fn secs_until_rollover(&self) -> u32 {
        self.timing.next_day_at.elapsed_secs_since(self.now) as u32
    }

    fn into_card(self) -> Card {
        self.card
    }

    fn memory_state_for_storage(
        &self,
        memory_state: Option<crate::card::FsrsMemoryState>,
    ) -> Result<Option<crate::card::FsrsMemoryState>> {
        memory_state
            .map(|state| {
                fsrs_memory_state_for_params(
                    &self.fsrs_preset.params,
                    fsrs::MemoryState {
                        stability: state.stability_internal,
                        difficulty: state.difficulty,
                        stability_fast: state.stability_fast.unwrap_or(state.stability_internal),
                    },
                )
            })
            .transpose()
    }

    fn apply_study_state(
        &mut self,
        current: CardState,
        next: CardState,
        rating: Rating,
    ) -> Result<RevlogEntryPartial> {
        let previous_review_step = self
            .card
            .review_step_due_at()
            .and(self.card.review_step_secs);
        let mut revlog = match next {
            CardState::Normal(normal) => {
                // transitioning from filtered state?
                if let CardState::Filtered(filtered) = &current {
                    match filtered {
                        FilteredState::Preview(_) => {
                            invalid_input!("should set finished=true, not return different state")
                        }
                        FilteredState::Rescheduling(_) => {
                            // card needs to be removed from normal filtered deck, then scheduled
                            // normally
                            self.card.remove_from_filtered_deck_before_reschedule();
                        }
                    }
                }
                // apply normal scheduling
                self.apply_normal_study_state(current, normal, rating)?
            }
            CardState::Filtered(filtered) => {
                self.ensure_filtered()?;
                match filtered {
                    FilteredState::Preview(next) => self.apply_preview_state(current, next),
                    FilteredState::Rescheduling(next) => {
                        let revlog =
                            self.apply_normal_study_state(current, next.original_state, rating)?;
                        self.card.original_due = self.card.due;

                        revlog
                    }
                }
            }
        };

        if !matches!(next, CardState::Filtered(FilteredState::Preview(_))) {
            revlog.set_review_steps(previous_review_step, self.card.review_step_secs);
        }
        Ok(revlog)
    }

    fn apply_normal_study_state(
        &mut self,
        current: CardState,
        next: NormalState,
        rating: Rating,
    ) -> Result<RevlogEntryPartial> {
        self.card.reps += 1;
        self.card.desired_retention = self
            .dynamic_desired_retentions
            .map(|retentions| retentions[rating.index()])
            .or(self.desired_retention);

        let revlog = match next {
            NormalState::New(next) => self.apply_new_state(current, next),
            NormalState::Learning(next) => self.apply_learning_state(current, next)?,
            NormalState::Review(next) => self.apply_review_state(current, next)?,
            NormalState::Relearning(next) => self.apply_relearning_state(current, next)?,
        };

        if next.leeched() && self.config.inner.leech_action() == LeechAction::Suspend {
            self.card.queue = CardQueue::Suspended;
        }

        Ok(revlog)
    }

    fn ensure_filtered(&self) -> Result<()> {
        require!(
            self.card.original_deck_id.0 != 0,
            "card answering can't transition into filtered state",
        );
        Ok(())
    }
}

#[derive(Debug, Default)]
pub(crate) struct PreviewDelays {
    pub again: u32,
    pub hard: u32,
    pub good: u32,
}

impl Rating {
    fn as_number(self) -> u8 {
        match self {
            Rating::Again => 1,
            Rating::Hard => 2,
            Rating::Good => 3,
            Rating::Easy => 4,
        }
    }

    fn index(self) -> usize {
        self.as_number() as usize - 1
    }
}

impl Collection {
    /// Return the next states that will be applied for each answer button.
    pub fn get_scheduling_states(&mut self, cid: CardId) -> Result<SchedulingStates> {
        self.get_scheduling_states_with_desired_retention_override(cid, None)
    }

    pub fn get_scheduling_states_with_desired_retention_override(
        &mut self,
        cid: CardId,
        desired_retention_override: Option<f32>,
    ) -> Result<SchedulingStates> {
        let card = self.storage.get_card(cid)?.or_not_found(cid)?;
        self.get_scheduling_states_inner(card, desired_retention_override)
            .map(|r| r.0)
    }

    pub(crate) fn get_scheduling_states_inner(
        &mut self,
        card: Card,
        desired_retention_override: Option<f32>,
    ) -> Result<(SchedulingStates, Card)> {
        let note_id = card.note_id;
        let stored_queue = card.queue;
        let ctx = self.card_state_updater(card, desired_retention_override)?;
        let current = ctx.current_card_state();

        let load_balancer_ctx = self.review_load_balancer_ctx(&ctx, note_id)?;

        let state_ctx = ctx.state_context(load_balancer_ctx)?;
        let states = ctx.next_answer_states(current, &state_ctx)?;
        let mut card = ctx.into_card();
        card.queue = stored_queue;
        Ok((states, card))
    }

    fn review_load_balancer_ctx(
        &self,
        ctx: &CardStateUpdater,
        note_id: NoteId,
    ) -> Result<Option<LoadBalancerContext<'_>>> {
        let Some(load_balancer) = self
            .state
            .card_queues
            .as_ref()
            .and_then(|card_queues| card_queues.load_balancer.as_ref())
        else {
            return Ok(None);
        };
        let Some(deck_config_id) = ctx.original_deck.config_id() else {
            return Ok(None);
        };
        let note_id = self
            .get_deck_config(deck_config_id, false)?
            .map(|deck_config| deck_config.inner.bury_reviews)
            .unwrap_or(false)
            .then_some(note_id);
        Ok(Some(load_balancer.review_context(note_id, deck_config_id)))
    }

    /// Build answer states after replacing any supplied unrounded intervals.
    pub fn scheduling_states_with_intervals(
        &mut self,
        cid: CardId,
        intervals: [Option<f32>; 4],
    ) -> Result<SchedulingStates> {
        let card = self.storage.get_card(cid)?.or_not_found(cid)?;
        let note_id = card.note_id;
        let ctx = self.card_state_updater(card, None)?;
        let current = ctx.current_card_state();
        let load_balancer_ctx = self.review_load_balancer_ctx(&ctx, note_id)?;
        let mut state_ctx = ctx.state_context(load_balancer_ctx)?;
        if let Some(states) = state_ctx.fsrs_next_states.as_mut() {
            for (item, interval) in [
                &mut states.again,
                &mut states.hard,
                &mut states.good,
                &mut states.easy,
            ]
            .into_iter()
            .zip(intervals)
            {
                if let Some(interval) = interval.filter(|days| days.is_finite() && *days > 0.0) {
                    item.interval = interval;
                }
            }
            state_ctx.fsrs_fractional_intervals = true;
        }
        let states = ctx.next_answer_states(current, &state_ctx)?;
        Ok(states)
    }

    /// Describe the next intervals, to display on the answer buttons.
    pub fn describe_next_states(&mut self, choices: &SchedulingStates) -> Result<Vec<String>> {
        let timed_reviews =
            self.fsrs_enabled() && self.get_config_bool(BoolKey::FsrsLearningQueuesDisabled);
        self.describe_next_states_with_timing(choices, timed_reviews)
    }

    pub(crate) fn describe_next_states_with_timing(
        &mut self,
        choices: &SchedulingStates,
        timed_reviews: bool,
    ) -> Result<Vec<String>> {
        let collapse_time = self.learn_ahead_secs();
        let now = TimestampSecs::now();
        let timing = self.timing_for_timestamp(now)?;
        let secs_until_rollover = timing.next_day_at.elapsed_secs_since(now).max(0) as u32;
        let show_fuzz_delta = self.get_config_bool(BoolKey::ShowFuzzDeltaAboveAnswerButtons);

        Ok([choices.again, choices.hard, choices.good, choices.easy]
            .into_iter()
            .map(|state| {
                let timed = timed_reviews
                    && !matches!(state, CardState::Filtered(FilteredState::Preview(_)));
                describe_next_state(
                    state,
                    if timed { u32::MAX } else { secs_until_rollover },
                    if timed { 0 } else { collapse_time },
                    show_fuzz_delta,
                    &self.tr,
                )
            })
            .collect())
    }

    /// Answer card, writing its new state to the database.
    /// Provided [CardAnswer] has its answer time capped to deck preset.
    pub fn answer_card(&mut self, answer: &mut CardAnswer) -> Result<OpOutput<()>> {
        self.transact(Op::AnswerCard, |col| col.answer_card_inner(answer))
    }

    pub(crate) fn answer_card_inner(&mut self, answer: &mut CardAnswer) -> Result<()> {
        let card = self
            .storage
            .get_card(answer.card_id)?
            .or_not_found(answer.card_id)?;
        let original = card.clone();
        let usn = self.usn()?;

        if answer.desired_retention_override_is_final {
            require!(
                answer
                    .desired_retention_override
                    .is_some_and(|value| { value.is_finite() && value > 0.0 && value <= 1.0 }),
                "a final desired retention override must be greater than 0 and at most 1",
            );
        }
        let mut updater = self.card_state_updater(card, answer.desired_retention_override)?;
        let daily_limit_queue = if answer.from_queue
            && original.queue == CardQueue::Suspended
            && updater.card.queue != CardQueue::Suspended
        {
            CardQueue::New
        } else {
            original.queue
        };
        if answer.desired_retention_override_is_final {
            // The supplied scheduling state already uses the final target. Do
            // not replace it with a second native Dynamic DR mapping on save.
            updater.dynamic_desired_retentions = None;
        }
        answer.cap_answer_secs(updater.config.inner.cap_answer_time_to_secs);
        let current_state = updater.current_card_state();
        let is_preview = matches!(
            current_state,
            CardState::Filtered(FilteredState::Preview(_))
        );
        // If the states aren't equal, it's probably because some time has passed.
        // Try to fix this by setting elapsed_secs equal.
        self.set_elapsed_secs_equal(&current_state, &mut answer.current_state);
        require!(
            current_state == answer.current_state,
            "card was modified: {current_state:#?} {:#?}",
            answer.current_state,
        );

        // Older imports and unlogged resets can leave a new card with active
        // history. Preview answers do not start a new learning sequence.
        if original.ctype == CardType::New && !is_preview {
            self.prepare_rwkv_new_card_reset(&mut updater.card)?;
        }

        let mut revlog_partial =
            updater.apply_study_state(current_state, answer.new_state, answer.rating)?;
        if let Some(review_kind) = answer.rwkv_review_kind {
            require!(review_kind <= 3, "invalid RWKV review kind");
            revlog_partial.set_review_kind(match review_kind {
                0 => RevlogReviewKind::Learning,
                1 => RevlogReviewKind::Review,
                2 => RevlogReviewKind::Relearning,
                3 => RevlogReviewKind::Filtered,
                _ => unreachable!(),
            });
        }
        let revlog_id = self.add_partial_revlog(revlog_partial, usn, answer)?;
        if let Some(prediction) = updater.fsrs_review_retrievability {
            if let Err(err) = self.storage.set_fsrs_review_retrievability_predictions(
                &[FsrsReviewRetrievabilityCacheRow {
                    revlog_id,
                    prediction,
                    sample_role: FsrsReviewRetrievabilitySampleRole::PostOptimization,
                    fold_index: -1,
                }],
                "fsrs_review",
            ) {
                tracing::warn!(?err, "failed to store FSRS review retrievability cache");
            }
        }
        if let Some(prediction) = answer.rwkv_retrievability {
            require!(
                prediction.is_finite() && (0.0..=1.0).contains(&prediction),
                "invalid RWKV retrievability"
            );
            if let Err(err) = self.storage.set_rwkv_review_retrievability_prediction(
                revlog_id,
                prediction,
                "rwkv_review",
            ) {
                tracing::warn!(?err, "failed to store RWKV review retrievability cache");
            }
        }

        self.update_deck_stats_from_answer(usn, answer, &updater, daily_limit_queue)?;
        self.maybe_bury_siblings(&original, &updater.config)?;
        let timing = updater.timing;
        let deckconfig_id = updater.original_deck.config_id();
        if let Some(rwkv_s90) = answer.rwkv_s90 {
            require!(rwkv_s90.is_finite() && rwkv_s90 > 0.0, "invalid RWKV S90");
            if !is_preview {
                match &mut updater.card.memory_state {
                    Some(memory_state) => memory_state.stability = rwkv_s90,
                    None => {
                        updater.card.memory_state = Some(fsrs_memory_state_for_s90(
                            &updater.fsrs_preset.params,
                            rwkv_s90,
                        )?);
                    }
                }
            }
        }
        let mut card = updater.into_card();
        if !is_preview {
            card.last_review_time = Some(answer.answered_at.as_secs());
        }
        if let Some(data) = answer.custom_data.take() {
            card.custom_data = data;
            card.validate_custom_data()?;
        }

        self.update_card_inner(&mut card, original, usn)?;
        if answer.new_state.leeched() {
            self.add_leech_tags(card.note_id, card.queue == CardQueue::Suspended)?;
        }

        if card.queue == CardQueue::Review && card.review_step_secs.is_none() {
            if let Some(load_balancer) = self
                .state
                .card_queues
                .as_mut()
                .and_then(|card_queues| card_queues.load_balancer.as_mut())
            {
                if let Some(deckconfig_id) = deckconfig_id {
                    load_balancer.add_card(card.id, card.note_id, deckconfig_id, card.interval)
                }
            }
        }

        // Handle queue updates based on from_queue flag
        if answer.from_queue {
            self.update_queues_after_answering_card(
                &card,
                timing,
                matches!(
                    answer.new_state,
                    CardState::Filtered(FilteredState::Preview(PreviewState {
                        finished: true,
                        ..
                    }))
                ),
            )?;
        }

        Ok(())
    }

    fn maybe_bury_siblings(&mut self, card: &Card, config: &DeckConfig) -> Result<()> {
        let bury_mode = BuryMode::from_deck_config(config);
        if bury_mode.any_burying() {
            self.bury_siblings(card, card.note_id, bury_mode)?;
        }
        Ok(())
    }

    fn add_partial_revlog(
        &mut self,
        partial: RevlogEntryPartial,
        usn: Usn,
        answer: &CardAnswer,
    ) -> Result<RevlogId> {
        let revlog = partial.into_revlog_entry(
            usn,
            answer.card_id,
            answer.rating.as_number(),
            answer.answered_at,
            answer.milliseconds_taken,
        );
        self.add_revlog_entry_undoable(revlog)
    }

    fn update_deck_stats_from_answer(
        &mut self,
        usn: Usn,
        answer: &CardAnswer,
        updater: &CardStateUpdater,
        from_queue: CardQueue,
    ) -> Result<()> {
        let mut new_delta = 0;
        let mut review_delta = 0;
        match from_queue {
            CardQueue::New => new_delta += 1,
            CardQueue::Review | CardQueue::DayLearn
                if updater.config.inner.same_day_reviews_ignore_review_limit
                    && card_reviewed_today(&updater.card, updater.timing) => {}
            CardQueue::Review | CardQueue::DayLearn => review_delta += 1,
            _ => {}
        }
        self.update_deck_stats(
            updater.timing.days_elapsed,
            usn,
            anki_proto::scheduler::UpdateStatsRequest {
                deck_id: updater.deck.id.0,
                new_delta,
                review_delta,
                millisecond_delta: answer.milliseconds_taken as i32,
            },
        )
    }

    pub fn fsrs_enabled(&self) -> bool {
        self.state
            .card_queues
            .as_ref()
            .map(|queues| queues.fsrs_enabled)
            .unwrap_or_else(|| self.get_config_bool(BoolKey::Fsrs))
    }

    fn fsrs_short_term_with_steps_enabled(&self) -> bool {
        self.state
            .card_queues
            .as_ref()
            .map(|queues| queues.fsrs_short_term_with_steps)
            .unwrap_or_else(|| self.get_config_bool(BoolKey::FsrsShortTermWithStepsEnabled))
    }

    fn card_state_updater(
        &mut self,
        mut card: Card,
        desired_retention_override: Option<f32>,
    ) -> Result<CardStateUpdater> {
        let timing = self.timing_today()?;
        let now = TimestampSecs::now();
        let deck = self
            .storage
            .get_deck(card.deck_id)?
            .or_not_found(card.deck_id)?;
        let home_deck = if card.original_deck_id.0 == 0 {
            &deck
        } else {
            &self
                .storage
                .get_deck(card.original_deck_id)?
                .or_not_found(card.original_deck_id)?
        };
        let home_deck_id = home_deck.id;
        let home_deck_config_id = home_deck.config_id().or_invalid("home deck is filtered")?;
        let config = self
            .storage
            .get_deck_config(home_deck_config_id)?
            .unwrap_or_default();
        if card.queue == CardQueue::Suspended
            && !deck.is_filtered()
            && config.inner.include_suspended_cards_in_learnable_pool
        {
            // Only the scheduling copy is unsuspended. The answer transaction
            // records the real transition, with the suspended original for undo.
            card.restore_queue_from_type();
        }
        let fsrs_preset = self.fsrs_preset_for_card(&card)?;

        let desired_retention = desired_retention_override.unwrap_or(fsrs_preset.desired_retention);
        let fsrs_enabled = self.fsrs_enabled();
        let last_review_time = if card.last_review_time.is_some() {
            card.last_review_time
        } else {
            self.storage.time_of_last_review(card.id)?
        };
        let count_review_lapse =
            !last_review_time.is_some_and(|last_review_time| timing.is_today(last_review_time));
        let mut elapsed_days_for_log = None;
        let mut fsrs_review_retrievability = None;
        let mut dynamic_desired_retention = None::<DynamicDesiredRetentionStates>;
        let fsrs_next_states = if fsrs_enabled {
            let params = &fsrs_preset.params;
            let fsrs = FSRS::new(params)?;
            card.decay = Some(get_decay_from_params(params));
            if card.memory_state.is_none() && card.ctype != CardType::New {
                // Card has been moved or imported into an FSRS deck after params were set,
                // and will need its initial memory state to be calculated based on review
                // history.
                let revlog = self.revlog_for_srs(SearchNode::CardIds(card.id.to_string()))?;
                let item = fsrs_item_for_memory_state(
                    &fsrs,
                    params,
                    revlog,
                    timing.next_day_at,
                    fsrs_preset.historical_retention,
                    fsrs_preset.ignore_revlogs_before_ms()?,
                )?;
                card.set_memory_state(&fsrs, params, item, fsrs_preset.historical_retention)?;
            }
            let days_elapsed = last_review_time
                .map(|last_review_time| {
                    fsrs_elapsed_days(
                        &card,
                        last_review_time,
                        timing.next_day_at,
                        now,
                        uses_fractional_intervals(&fsrs_preset.params),
                    )
                })
                .unwrap_or_default();
            elapsed_days_for_log = Some(days_elapsed);
            let current_memory_state = card.memory_state.map(Into::into);
            fsrs_review_retrievability = current_memory_state
                .map(|state| fsrs.current_retrievability(state, days_elapsed))
                .filter(|retrievability| {
                    retrievability.is_finite() && (0.0..=1.0).contains(retrievability)
                });
            if let Some(dynamic_dr) = fsrs_preset.dynamic_desired_retention.as_ref() {
                if let Some(scheduling_desired_retention) =
                    dynamic_dr.scheduling_target(desired_retention)?
                {
                    if scheduling_desired_retention != desired_retention {
                        tracing::debug!(
                            requested_desired_retention = round_to_two_decimals(desired_retention),
                            scheduling_desired_retention =
                                round_to_two_decimals(scheduling_desired_retention),
                            "Dynamic DR target outside range; using clamped target"
                        );
                    }
                    let dynamic_states = dynamic_dr.next_states(
                        &fsrs,
                        current_memory_state,
                        scheduling_desired_retention,
                        days_elapsed,
                    )?;
                    let states = dynamic_states.states.clone();
                    dynamic_desired_retention = Some(dynamic_states);
                    Some(states)
                } else {
                    tracing::debug!(
                        desired_retention = round_to_two_decimals(desired_retention),
                        "Dynamic DR target outside range; using fixed desired retention"
                    );
                    Some(fsrs.next_states_with_elapsed_days(
                        current_memory_state,
                        desired_retention,
                        days_elapsed,
                    )?)
                }
            } else {
                Some(fsrs.next_states_with_elapsed_days(
                    current_memory_state,
                    desired_retention,
                    days_elapsed,
                )?)
            }
        } else {
            None
        };
        if let Some(states) = &fsrs_next_states {
            tracing::debug!(
                card_id = card.id.0,
                preset_id = ?fsrs_preset.id,
                preset_name = fsrs_preset.name.as_str(),
                fsrs_version = ?fsrs_preset.fsrs_version,
                params_len = fsrs_preset.params.len(),
                params_fingerprint = format_args!("{:016x}", params_fingerprint(&fsrs_preset.params)),
                desired_retention = round_to_two_decimals(desired_retention),
                desired_retention_overridden = desired_retention_override.is_some(),
                dynamic_desired_retention = dynamic_desired_retention.is_some(),
                dynamic_desired_retention_weight = dynamic_desired_retention
                    .as_ref()
                    .map(|value| round_to_two_decimals(value.cost_weight)),
                elapsed_days = elapsed_days_for_log.map(round_to_two_decimals),
                current_s90 = card.memory_state.map(|state| round_to_two_decimals(state.stability)),
                current_internal_stability = card
                    .memory_state
                    .map(|state| round_to_two_decimals(state.stability_internal)),
                current_difficulty = card
                    .memory_state
                    .map(|state| round_to_two_decimals(state.difficulty)),
                again_internal_stability = round_to_two_decimals(states.again.memory.stability),
                hard_internal_stability = round_to_two_decimals(states.hard.memory.stability),
                good_internal_stability = round_to_two_decimals(states.good.memory.stability),
                easy_internal_stability = round_to_two_decimals(states.easy.memory.stability),
                again_interval = round_to_two_decimals(states.again.interval),
                hard_interval = round_to_two_decimals(states.hard.interval),
                good_interval = round_to_two_decimals(states.good.interval),
                easy_interval = round_to_two_decimals(states.easy.interval),
                "computed FSRS scheduling states"
            );
        }
        let desired_retention = fsrs_enabled.then_some(desired_retention);
        let dynamic_desired_retentions =
            dynamic_desired_retention.map(|value| value.desired_retentions);
        let fsrs_short_term_with_steps = self.fsrs_short_term_with_steps_enabled();
        let fsrs_learning_queues_disabled =
            fsrs_enabled && self.get_config_bool(BoolKey::FsrsLearningQueuesDisabled);
        let fsrs_allow_short_term = if fsrs_enabled {
            let params = &fsrs_preset.params;
            if params.len() >= 19 {
                params[17] > 0.0 && params[18] > 0.0
            } else if params.is_empty() {
                // fallback to true when using default params
                true
            } else {
                false
            }
        } else {
            false
        };
        let original_deck = self
            .storage
            .get_deck(home_deck_id)?
            .or_not_found(home_deck_id)?;
        Ok(CardStateUpdater {
            fuzz_seed: get_fuzz_seed(&card, false),
            review_fuzz_config: self.review_fuzz_config(),
            card,
            deck,
            original_deck,
            config,
            fsrs_preset,
            timing,
            now,
            fsrs_next_states,
            desired_retention,
            fsrs_review_retrievability,
            dynamic_desired_retentions,
            fsrs_short_term_with_steps,
            fsrs_learning_queues_disabled,
            count_review_lapse,
            fsrs_allow_short_term,
        })
    }

    pub(crate) fn home_deck_config(
        &self,
        config_id: Option<DeckConfigId>,
        home_deck_id: DeckId,
    ) -> Result<DeckConfig> {
        let config_id = if let Some(config_id) = config_id {
            config_id
        } else {
            let home_deck = self
                .storage
                .get_deck(home_deck_id)?
                .or_not_found(home_deck_id)?;
            home_deck.config_id().or_invalid("home deck is filtered")?
        };

        Ok(self.storage.get_deck_config(config_id)?.unwrap_or_default())
    }

    fn add_leech_tags(&mut self, nid: NoteId, auto_suspended: bool) -> Result<()> {
        let tags = if auto_suspended {
            format!("{LEECH_TAG} {AUTO_SUSPEND_TAG}")
        } else {
            LEECH_TAG.to_string()
        };
        self.add_tags_to_notes_inner(&[nid], &tags)?;
        Ok(())
    }

    /// Update the elapsed time of the answer state to match the current state.
    ///
    /// Since the state calculation takes the current time into account, the
    /// elapsed_secs will probably be different for the two states. This is fine
    /// for elapsed_secs, but we set the two values equal to easily compare
    /// the other values of the two states.
    fn set_elapsed_secs_equal(&self, current_state: &CardState, answer_state: &mut CardState) {
        if let (Some(current_state), Some(answer_state)) = (
            match current_state {
                CardState::Normal(normal_state) => Some(normal_state),
                CardState::Filtered(FilteredState::Rescheduling(resched_filter_state)) => {
                    Some(&resched_filter_state.original_state)
                }
                _ => None,
            },
            match answer_state {
                CardState::Normal(normal_state) => Some(normal_state),
                CardState::Filtered(FilteredState::Rescheduling(resched_filter_state)) => {
                    Some(&mut resched_filter_state.original_state)
                }
                _ => None,
            },
        ) {
            match (current_state, answer_state) {
                (NormalState::Learning(answer), NormalState::Learning(current)) => {
                    current.elapsed_secs = answer.elapsed_secs;
                }
                (NormalState::Relearning(answer), NormalState::Relearning(current)) => {
                    current.learning.elapsed_secs = answer.learning.elapsed_secs;
                }
                _ => {} // Other states don't use elapsed_secs.
            }
        }
    }
}

pub(crate) fn fsrs_elapsed_days(
    card: &Card,
    last_review_time: TimestampSecs,
    next_day_at: TimestampSecs,
    now: TimestampSecs,
    fractional: bool,
) -> f32 {
    if fractional
        || (card.queue == CardQueue::Learn
            || card.review_step_secs.is_some_and(|secs| secs < 86_400))
            && matches!(card.ctype, CardType::Learn | CardType::Relearn)
    {
        (now.elapsed_secs_since(last_review_time).max(0) as f32) / 86_400.0
    } else {
        next_day_at.elapsed_days_since(last_review_time) as f32
    }
}

fn describe_next_state(
    state: CardState,
    secs_until_rollover: u32,
    collapse_time: u32,
    show_fuzz_delta: bool,
    tr: &I18n,
) -> String {
    let seconds = state
        .interval_kind()
        .maybe_as_days(secs_until_rollover)
        .as_seconds();
    let mut label = answer_button_time_collapsible(seconds, collapse_time, tr);
    if show_fuzz_delta {
        if let Some(fuzz_delta_days) = displayed_fuzz_delta_days(state) {
            if fuzz_delta_days != 0 {
                label.push_str(&format!(" ({fuzz_delta_days:+}d)"));
            }
        }
    }
    label
}

fn displayed_fuzz_delta_days(state: CardState) -> Option<i32> {
    match state {
        CardState::Normal(NormalState::Review(state)) => Some(state.fuzz_delta_days),
        CardState::Filtered(FilteredState::Rescheduling(state)) => match state.original_state {
            NormalState::Review(state) => Some(state.fuzz_delta_days),
            _ => None,
        },
        _ => None,
    }
}

#[cfg(test)]
pub mod test_helpers;

impl Card {
    /// If for_reschedule is true, we use card.reps - 1 to match the previous
    /// review.
    pub(crate) fn get_fuzz_factor(&self, for_reschedule: bool) -> Option<f32> {
        get_fuzz_factor(get_fuzz_seed(self, for_reschedule))
    }
}

/// Return a consistent seed for a given card at a given number of reps.
/// If for_reschedule is true, we use card.reps - 1 to match the previous
/// review.
pub(crate) fn get_fuzz_seed(card: &Card, for_reschedule: bool) -> Option<u64> {
    let reps = if for_reschedule {
        card.reps.saturating_sub(1)
    } else {
        card.reps
    };
    get_fuzz_seed_for_id_and_reps(card.id, reps)
}

/// If in test environment, disable fuzzing.
fn get_fuzz_seed_for_id_and_reps(card_id: CardId, card_reps: u32) -> Option<u64> {
    if *crate::PYTHON_UNIT_TESTS || cfg!(test) {
        None
    } else {
        Some((card_id.0 as u64).wrapping_add(card_reps as u64))
    }
}

/// Return a fuzz factor from the range `0.0..1.0`, using the provided seed.
/// None if seed is None.
fn get_fuzz_factor(seed: Option<u64>) -> Option<f32> {
    seed.map(|s| StdRng::seed_from_u64(s).random_range(0.0..1.0))
}

#[cfg(test)]
pub(crate) mod test;
