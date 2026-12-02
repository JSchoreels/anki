// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::hash_map::Entry;
use std::collections::HashMap;
use std::collections::HashSet;
use std::sync::Arc;

use anki_proto::scheduler::ComputeMemoryStateResponse;
use fsrs::FSRSItem;
use fsrs::MemoryState;
use fsrs::FSRS;
use fsrs::FSRS5_DEFAULT_DECAY;
use fsrs::FSRS6_DEFAULT_DECAY;
use itertools::Either;
use itertools::Itertools;
use rayon::prelude::*;
use tracing::debug;

use super::legacy_fsrs_params;
use super::preset::FsrsPreset;
use super::preset::FsrsPresetId;
use super::rescheduler::Rescheduler;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::deckconfig::FsrsVersion;
use crate::prelude::*;
use crate::revlog::RevlogEntry;
use crate::revlog::RevlogReviewKind;
use crate::scheduler::answering::fsrs_elapsed_days;
use crate::scheduler::answering::get_fuzz_seed;
use crate::scheduler::fsrs::params::include_same_day_for_params;
use crate::scheduler::fsrs::params::reviews_for_fsrs;
use crate::scheduler::fsrs::params::Params;
use crate::scheduler::fsrs::params_fingerprint;
use crate::scheduler::fsrs::round_to_two_decimals;
use crate::scheduler::rwkv::rwkv_config_active;
use crate::scheduler::states::fuzz::minimum_review_fuzz_interval;
use crate::scheduler::states::fuzz::with_review_fuzz;
use crate::scheduler::states::fuzz::ReviewFuzzConfig;
use crate::scheduler::SchedTimingToday;
use crate::search::Negated;
use crate::search::Node;
use crate::search::SearchNode;
use crate::search::StateKind;
use crate::storage::comma_separated_ids;
use crate::sync::collection::chunks::FsrsReconcileCandidates;

#[cfg(test)]
const S_MIN: f32 = 0.0001;

#[derive(Debug, Clone, Default)]
pub struct ComputeMemoryProgress {
    pub current_cards: u32,
    pub total_cards: u32,
    pub preset_name: String,
    pub current_preset: u32,
    pub total_presets: u32,
    pub rescheduling: bool,
    pub saving: bool,
    pub presets: Vec<ComputeMemoryPresetProgress>,
}

#[derive(Debug, Clone, Default)]
pub struct ComputeMemoryPresetProgress {
    pub name: String,
    pub current_cards: u32,
    pub total_cards: u32,
    pub finished: bool,
    pub rescheduling: bool,
    pub saving: bool,
}

struct ComputedMemoryState {
    memory_state: Option<FsrsMemoryState>,
    desired_retention: f32,
    decay: f32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FsrsDesiredRetentionForInterval {
    pub interval_target_desired_retention: f32,
    pub dynamic_desired_retention_enabled: bool,
    pub dynamic_desired_retentions: Option<[f32; 4]>,
}

/// Helper function to determine the appropriate decay value based on FSRS
/// parameters
pub(crate) fn get_decay_from_params(params: &[f32]) -> f32 {
    if params.is_empty() {
        FSRS6_DEFAULT_DECAY // default decay for FSRS-6
    } else if params.len() < 21 {
        FSRS5_DEFAULT_DECAY // default decay for FSRS-4.5 and FSRS-5
    } else if params.len() >= 34 {
        // FSRS-7 uses a mixture curve; expose the first decay component for
        // compatibility with existing callers that expect a single decay value.
        params[23]
    } else {
        params[20]
    }
}

pub(crate) fn fsrs_current_retrievability_for_params(
    params: &[f32],
    stability: f32,
    elapsed_days: f32,
) -> Result<f32> {
    fsrs_current_retrievability_scalar_for_params(params, stability, elapsed_days)
}

/// Calculate retrievability from the complete stored FSRS state.
///
/// FSRS-7's forgetting curve depends on both stability traces and difficulty,
/// so built-in callers must use this instead of the scalar compatibility
/// helper below.
pub(crate) fn fsrs_current_retrievability_for_state(
    params: &[f32],
    state: FsrsMemoryState,
    elapsed_days: f32,
) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let retrievability = fsrs.current_retrievability(state.into(), elapsed_days.max(0.0));
    require!(retrievability.is_finite(), "invalid FSRS parameter values");
    Ok(retrievability)
}

/// Return the negative fraction of the target interval that has elapsed.
///
/// The FSRS-7 mixture curve has no scalar decay that can be inverted in SQL,
/// so the target interval must be derived from the complete memory state.
pub(crate) fn fsrs_relative_overdueness_for_state(
    params: &[f32],
    state: FsrsMemoryState,
    elapsed_days: f32,
    target_retrievability: f32,
) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let target_interval =
        fsrs.interval_at_retrievability(state.into(), target_retrievability.clamp(0.0001, 0.9999));
    let relative_overdueness = -elapsed_days.max(0.0) / target_interval.max(0.0001);
    require!(
        relative_overdueness.is_finite(),
        "invalid FSRS parameter values"
    );
    Ok(relative_overdueness)
}

/// Scalar compatibility helper for callers that do not have a complete
/// FSRS-7 state. It assumes difficulty 5 and equal slow/fast stability.
pub(crate) fn fsrs_current_retrievability_scalar_for_params(
    params: &[f32],
    stability: f32,
    elapsed_days: f32,
) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let retrievability = fsrs.current_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        elapsed_days.max(0.0),
    );
    require!(retrievability.is_finite(), "invalid FSRS parameter values");
    Ok(retrievability)
}

/// Return the interval at `desired_retention` for the state whose S90 is
/// `stability`.
///
/// The public add-on API exposes the same stability shown on the card (S90),
/// not FSRS-7's internal slow stability.
pub(crate) fn fsrs_next_interval_for_s90(
    params: &[f32],
    stability: f32,
    desired_retention: f32,
) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let state = memory_state_from_sm2_with_params(&fsrs, params, 2.5, stability, 0.9)?;
    Ok(fsrs.next_interval_for_state(state, desired_retention.clamp(0.0001, 0.9999)))
}

pub(crate) fn fsrs_interval_at_retrievability_for_params(
    params: &[f32],
    stability: f32,
    target_retrievability: f32,
) -> Result<f32> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    Ok(fsrs.interval_at_retrievability(
        MemoryState {
            stability,
            difficulty: 5.0,
            stability_fast: stability,
        },
        target_retrievability.clamp(0.0001, 0.9999),
    ))
}

pub(crate) fn fsrs_memory_state_for_params(
    params: &[f32],
    memory_state: MemoryState,
) -> Result<FsrsMemoryState> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    Ok(fsrs_memory_state_for_fsrs(&fsrs, memory_state))
}

pub(crate) fn fsrs_memory_state_for_fsrs(
    fsrs: &FSRS,
    memory_state: MemoryState,
) -> FsrsMemoryState {
    let stability = fsrs.s90(memory_state);
    FsrsMemoryState {
        stability,
        stability_internal: memory_state.stability,
        stability_fast: Some(memory_state.stability_fast),
        difficulty: memory_state.difficulty,
    }
}

/// Compute the memory state whose forgetting curve reaches `sm2_retention` at
/// `interval` days.
///
/// The fsrs crate handles the version-specific conversion, including scaling
/// both FSRS-7 stability traces while preserving their ratio.
pub(crate) fn memory_state_from_sm2_with_params(
    fsrs: &FSRS,
    _params: &[f32],
    ease_factor: f32,
    interval: f32,
    sm2_retention: f32,
) -> Result<MemoryState> {
    Ok(fsrs.memory_state_from_sm2(ease_factor, interval, sm2_retention)?)
}

/// Build a complete model state from an externally visible S90 value.
pub(crate) fn fsrs_memory_state_for_s90(params: &[f32], s90: f32) -> Result<FsrsMemoryState> {
    let fsrs = FSRS::new(legacy_fsrs_params(params))?;
    let state = memory_state_from_sm2_with_params(&fsrs, params, 2.5, s90, 0.9)?;
    Ok(FsrsMemoryState {
        stability: s90,
        stability_internal: state.stability,
        stability_fast: Some(state.stability_fast),
        difficulty: state.difficulty,
    })
}

/// Build a complete model state from an S90 and difficulty supplied by an
/// older client that did not preserve FSRS-7's internal fields.
pub(crate) fn fsrs_memory_state_for_s90_and_difficulty(
    fsrs: &FSRS,
    s90: f32,
    difficulty: f32,
) -> Option<FsrsMemoryState> {
    try_recover_fsrs_state_from_s90(fsrs, s90, difficulty)
        .ok()
        .flatten()
}

/// An unusable S90 cannot yield a memory estimate. Calibration failures for a
/// usable S90 must leave it available for a later repair.
fn try_recover_fsrs_state_from_s90(
    fsrs: &FSRS,
    s90: f32,
    difficulty: f32,
) -> Result<Option<FsrsMemoryState>> {
    if !s90.is_finite() || s90 <= 0.0 {
        return Ok(None);
    }
    require!(difficulty.is_finite(), "invalid FSRS difficulty");
    if fsrs.version() != fsrs::ModelVersion::Fsrs7 {
        return Ok(Some(FsrsMemoryState {
            stability: s90,
            stability_internal: s90,
            stability_fast: None,
            difficulty: difficulty.clamp(1.0, 10.0),
        }));
    }
    let shape = fsrs.memory_state_from_sm2(2.5, s90, 0.9)?;
    let shape = MemoryState {
        difficulty: difficulty.clamp(1.0, 10.0),
        ..shape
    };
    let state = fsrs.scale_memory_state_to_interval(shape, s90, 0.9)?;
    Ok(Some(FsrsMemoryState {
        stability: s90,
        stability_internal: state.stability,
        stability_fast: Some(state.stability_fast),
        difficulty: state.difficulty,
    }))
}

#[derive(Debug, Clone)]
pub(crate) struct UpdateMemoryStateRequest {
    pub params: Params,
    pub preset_desired_retention: f32,
    pub historical_retention: f32,
    pub max_interval: u32,
    pub review_fuzz_config: ReviewFuzzConfig,
    pub reschedule: bool,
    pub deck_desired_retention: HashMap<DeckId, f32>,
}

pub(crate) struct UpdateMemoryStateEntry {
    pub req: Option<UpdateMemoryStateRequest>,
    pub search: Node,
    pub ignore_before: TimestampMillis,
    pub preset_name: String,
    pub current_preset: u32,
    pub total_presets: u32,
}

trait ChunkIntoVecs<T> {
    fn chunk_into_vecs(&mut self, chunk_size: usize) -> impl Iterator<Item = Vec<T>>;
}

impl<T> ChunkIntoVecs<T> for Vec<T> {
    fn chunk_into_vecs(&mut self, chunk_size: usize) -> impl Iterator<Item = Vec<T>> {
        std::iter::from_fn(move || {
            (!self.is_empty()).then(|| self.drain(..chunk_size.min(self.len())).collect())
        })
    }
}

impl Collection {
    /// Freeze deck-options routing before any card updates can change rule
    /// matches. Keep home-deck scheduling limits while replacing FSRS
    /// settings for overlays.
    pub(crate) fn resolve_memory_state_presets(
        &mut self,
        entries: Vec<UpdateMemoryStateEntry>,
    ) -> Result<Vec<UpdateMemoryStateEntry>> {
        let mut resolved = Vec::new();
        for entry in entries {
            let Some(req) = &entry.req else {
                resolved.push(entry);
                continue;
            };
            let cards = self.all_cards_for_search(SearchBuilder::all([
                entry.search.clone(),
                SearchNode::State(StateKind::New).negated(),
            ]))?;
            if cards.is_empty() {
                resolved.push(entry);
                continue;
            }
            let presets = self.fsrs_presets_for_cards(&cards)?;
            let groups = cards
                .into_iter()
                .into_group_map_by(|card| presets[&card.id].id.clone());
            for (preset_id, cards) in groups
                .into_iter()
                .sorted_by_key(|(_, cards)| cards.iter().map(|card| card.id).min())
            {
                let preset = &presets[&cards[0].id];
                let mut request = req.clone();
                let mut ignore_before = entry.ignore_before;
                let mut preset_name = entry.preset_name.clone();
                if matches!(preset_id, FsrsPresetId::Addon(_)) {
                    request.params.clone_from(&preset.params);
                    request.preset_desired_retention = preset.desired_retention;
                    request.historical_retention = preset.historical_retention;
                    // Overlay retention takes precedence over home-deck overrides.
                    request.deck_desired_retention.clear();
                    ignore_before = preset.ignore_revlogs_before_ms()?;
                    preset_name.clone_from(&preset.name);
                }
                resolved.push(UpdateMemoryStateEntry {
                    req: Some(request),
                    search: Node::Search(SearchNode::CardIds(comma_separated_ids(
                        &cards.iter().map(|card| card.id).collect_vec(),
                    ))),
                    ignore_before,
                    preset_name,
                    current_preset: 0,
                    total_presets: 0,
                });
            }
        }
        let total_presets = resolved.len() as u32;
        for (index, entry) in resolved.iter_mut().enumerate() {
            entry.current_preset = index as u32 + 1;
            entry.total_presets = total_presets;
        }
        Ok(resolved)
    }

    /// For each provided set of params, locate cards with the provided search,
    /// and update their memory state.
    /// Should be called inside a transaction.
    /// If Params are None, it means the user disabled FSRS, and the existing
    /// memory state should be removed.
    pub(crate) fn update_memory_state(
        &mut self,
        entries: Vec<UpdateMemoryStateEntry>,
    ) -> Result<()> {
        let timing = self.timing_today()?;
        let usn = self.usn()?;
        let mut preset_progress = entries
            .iter()
            .map(|entry| ComputeMemoryPresetProgress {
                name: entry.preset_name.clone(),
                rescheduling: entry.req.as_ref().is_some_and(|req| req.reschedule),
                ..Default::default()
            })
            .collect_vec();

        for (
            entry_index,
            UpdateMemoryStateEntry {
                req,
                search,
                ignore_before,
                preset_name,
                current_preset,
                total_presets,
            },
        ) in entries.into_iter().enumerate()
        {
            let search = SearchBuilder::all([search, SearchNode::State(StateKind::New).negated()]);
            let revlog = self.revlog_for_srs(search)?;

            let Some(req) = &req else {
                let items = fsrs_items_for_memory_states(
                    &FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS)?,
                    &[],
                    revlog,
                    timing.next_day_at,
                    0.9,
                    ignore_before,
                )?;

                Self::prepare_memory_progress_entry(&mut preset_progress, entry_index, items.len());
                let on_updated_card = self.create_progress_closure(
                    preset_progress.clone(),
                    entry_index,
                    preset_name.clone(),
                    current_preset,
                    total_presets,
                    false,
                )?;

                // clear FSRS data if FSRS is disabled
                self.clear_fsrs_data_for_cards(
                    items.iter().map(|(card_id, _)| *card_id),
                    usn,
                    on_updated_card,
                )?;
                Self::finish_memory_progress_entry(&mut preset_progress, entry_index, items.len());
                continue;
            };
            let fsrs = FSRS::new(legacy_fsrs_params(&req.params))?;
            let params = &req.params[..];
            let last_revlog_info = req.reschedule.then(|| get_last_revlog_info(&revlog));
            let items = fsrs_items_for_memory_states(
                &fsrs,
                params,
                revlog,
                timing.next_day_at,
                req.historical_retention,
                ignore_before,
            )?;

            Self::prepare_memory_progress_entry(&mut preset_progress, entry_index, items.len());
            let mut on_updated_card = self.create_progress_closure(
                preset_progress.clone(),
                entry_index,
                preset_name,
                current_preset,
                total_presets,
                req.reschedule,
            )?;
            let item_count = items.len();

            let (items, cards_without_items): (Vec<(CardId, FsrsItemForMemoryState)>, Vec<CardId>) =
                items.into_iter().partition_map(|(card_id, item)| {
                    if let Some(item) = item {
                        Either::Left((card_id, item))
                    } else {
                        Either::Right(card_id)
                    }
                });

            let decay = get_decay_from_params(&req.params);

            // Store decay and desired retention in the card so that add-ons, card info,
            // stats and browser search/sorts don't need to access the deck config.
            // Unlike memory states, scheduler doesn't use decay and dr stored in the card.
            let set_decay_and_desired_retention = move |card: &mut Card| {
                let deck_id = card.original_or_current_deck_id();

                let desired_retention = *req
                    .deck_desired_retention
                    .get(&deck_id)
                    .unwrap_or(&req.preset_desired_retention);

                card.desired_retention = Some(desired_retention);
                card.decay = Some(decay);
            };

            self.update_memory_state_for_itemless_cards(
                cards_without_items,
                set_decay_and_desired_retention,
                usn,
                &mut on_updated_card,
            )?;

            let mut rescheduler =
                if req.reschedule && self.get_config_bool(BoolKey::LoadBalancerEnabled) {
                    Some(Rescheduler::new(self)?)
                } else {
                    None
                };

            let reschedule =
                move |card: &mut Card, collection: &mut Self, fsrs: &FSRS| -> Result<()> {
                    // we are rescheduling
                    let Some(last_revlog_info) = &last_revlog_info else {
                        return Ok(());
                    };

                    // we have a last review time for the card
                    let Some(last_info) = last_revlog_info.get(&card.id) else {
                        return Ok(());
                    };
                    let Some(last_review) = &last_info.last_reviewed_at else {
                        return Ok(());
                    };
                    // the card isn't in (re)learning or suspended
                    if !(card.ctype == CardType::Review && card.queue != CardQueue::Suspended) {
                        return Ok(());
                    };

                    let deck = collection
                        .get_deck(card.original_or_current_deck_id())?
                        .or_not_found(card.original_or_current_deck_id())?;
                    let deckconfig_id = deck.config_id().unwrap();
                    // reschedule it
                    let days_elapsed = timing.next_day_at.elapsed_days_since(*last_review) as i32;
                    let original_interval = card.interval;
                    let previous_interval = last_info.previous_interval.unwrap_or(0);
                    let interval = fsrs.next_interval_for_state(
                        card.memory_state
                            .expect("We set it before this function is called")
                            .into(),
                        card.desired_retention
                            .expect("We set it before this function is called"),
                    );
                    let min_interval = minimum_review_fuzz_interval(
                        interval,
                        previous_interval,
                        req.max_interval,
                        req.review_fuzz_config,
                    )
                    .max(1);
                    card.interval = rescheduler
                        .as_mut()
                        .and_then(|r| {
                            r.find_interval(
                                interval,
                                min_interval,
                                req.max_interval,
                                days_elapsed as u32,
                                deckconfig_id,
                                get_fuzz_seed(card, true),
                            )
                        })
                        .unwrap_or_else(|| {
                            with_review_fuzz(
                                card.get_fuzz_factor(true),
                                interval,
                                min_interval,
                                req.max_interval,
                                req.review_fuzz_config,
                            )
                        });
                    let due = if card.original_due != 0 {
                        &mut card.original_due
                    } else {
                        &mut card.due
                    };
                    let new_due =
                        (timing.days_elapsed as i32) - days_elapsed + card.interval as i32;
                    if let Some(rescheduler) = &mut rescheduler {
                        rescheduler.update_due_cnt_per_day(*due, new_due, deckconfig_id);
                    }
                    *due = new_due;
                    // Add a rescheduled revlog entry
                    collection.log_rescheduled_review(card, original_interval, usn)?;

                    Ok(())
                };

            self.update_memory_state_for_cards_with_items(
                items,
                &fsrs,
                set_decay_and_desired_retention,
                reschedule,
                usn,
                on_updated_card,
            )?;
            Self::finish_memory_progress_entry(&mut preset_progress, entry_index, item_count);
        }
        Ok(())
    }

    fn prepare_memory_progress_entry(
        preset_progress: &mut [ComputeMemoryPresetProgress],
        entry_index: usize,
        total_cards: usize,
    ) {
        if let Some(progress) = preset_progress.get_mut(entry_index) {
            progress.total_cards = total_cards as u32;
            progress.finished = total_cards == 0;
        }
    }

    fn finish_memory_progress_entry(
        preset_progress: &mut [ComputeMemoryPresetProgress],
        entry_index: usize,
        total_cards: usize,
    ) {
        if let Some(progress) = preset_progress.get_mut(entry_index) {
            progress.current_cards = total_cards as u32;
            progress.total_cards = total_cards as u32;
            progress.finished = true;
        }
    }

    fn set_active_memory_progress(progress: &mut ComputeMemoryProgress, active_index: usize) {
        if let Some(active) = progress.presets.get(active_index) {
            progress.current_cards = active.current_cards;
            progress.total_cards = active.total_cards;
            progress.preset_name.clone_from(&active.name);
            progress.rescheduling = active.rescheduling;
            progress.saving = active.saving;
        }
    }

    fn create_progress_closure(
        &self,
        presets: Vec<ComputeMemoryPresetProgress>,
        active_index: usize,
        preset_name: String,
        current_preset: u32,
        total_presets: u32,
        rescheduling: bool,
    ) -> Result<impl FnMut() -> Result<()>> {
        let mut progress = self.new_progress_handler::<ComputeMemoryProgress>();
        progress.update(false, |s| {
            s.presets = presets;
            s.preset_name = preset_name;
            s.current_preset = current_preset;
            s.total_presets = total_presets;
            s.rescheduling = rescheduling;
            s.saving = false;
            Self::set_active_memory_progress(s, active_index);
        })?;
        let on_updated_card = move || {
            progress.update(true, |p| {
                if let Some(active) = p.presets.get_mut(active_index) {
                    active.current_cards = active
                        .current_cards
                        .saturating_add(1)
                        .min(active.total_cards);
                    active.finished = active.current_cards >= active.total_cards;
                }
                Self::set_active_memory_progress(p, active_index);
            })
        };
        Ok(on_updated_card)
    }

    fn clear_fsrs_data_for_cards(
        &mut self,
        cards: impl Iterator<Item = CardId>,
        usn: Usn,
        mut on_updated_card: impl FnMut() -> Result<()>,
    ) -> Result<()> {
        for card_id in cards {
            let mut card = self.storage.get_card(card_id)?.or_not_found(card_id)?;
            let original = card.clone();
            card.clear_fsrs_data();
            self.update_card_inner(&mut card, original, usn)?;
            on_updated_card()?
        }
        Ok(())
    }

    fn update_memory_state_for_itemless_cards(
        &mut self,
        cards: Vec<CardId>,
        mut set_decay_and_desired_retention: impl FnMut(&mut Card),
        usn: Usn,
        mut on_updated_card: impl FnMut() -> Result<()>,
    ) -> Result<()> {
        for card_id in cards {
            let mut card = self.storage.get_card(card_id)?.or_not_found(card_id)?;
            let original = card.clone();
            set_decay_and_desired_retention(&mut card);
            card.memory_state = None;
            self.update_card_inner(&mut card, original, usn)?;
            on_updated_card()?;
        }
        Ok(())
    }

    fn update_memory_state_for_cards_with_items(
        &mut self,
        items: Vec<(CardId, FsrsItemForMemoryState)>,
        fsrs: &FSRS,
        mut set_decay_and_desired_retention: impl FnMut(&mut Card),
        mut maybe_reschedule_card: impl FnMut(&mut Card, &mut Self, &FSRS) -> Result<()>,
        usn: Usn,
        mut on_updated_card: impl FnMut() -> Result<()>,
    ) -> Result<()> {
        for (to_update, memory_states) in memory_state_batches(fsrs, items)? {
            let mut cards: HashMap<CardId, Card> = self
                .all_cards_for_ids(&to_update, false)?
                .into_iter()
                .map(|card| (card.id, card))
                .collect();
            for (card_id, memory_state) in to_update.into_iter().zip_eq(memory_states) {
                let mut card = cards.remove(&card_id).or_not_found(card_id)?;
                let original = card.clone();
                set_decay_and_desired_retention(&mut card);
                card.memory_state = Some(memory_state);
                maybe_reschedule_card(&mut card, self, fsrs)?;
                self.update_card_inner(&mut card, original, usn)?;
                on_updated_card()?;
            }
        }
        Ok(())
    }

    fn fsrs_params_for_card_id(&mut self, card_id: CardId) -> Result<Vec<f32>> {
        let card = self.storage.get_card(card_id)?.or_not_found(card_id)?;
        Ok(self.fsrs_preset_for_card(&card)?.params)
    }

    fn fsrs_params_for_config_id(&mut self, config_id: DeckConfigId) -> Result<Vec<f32>> {
        let config = self
            .storage
            .get_deck_config(config_id)?
            .or_not_found(config_id)?;
        Ok(config.fsrs_params().to_vec())
    }

    pub fn fsrs_current_retrievability_for_card(
        &mut self,
        card_id: CardId,
        stability: f32,
        elapsed_days: f32,
    ) -> Result<f32> {
        let card = self.storage.get_card(card_id)?.or_not_found(card_id)?;
        let preset = self.fsrs_metric_preset_for_card(&card)?;
        fsrs_current_retrievability_for_params(&preset.params, stability, elapsed_days)
    }

    #[cfg(test)]
    pub(crate) fn fsrs_current_retrievability_for_card_state(
        &mut self,
        card_id: CardId,
        state: FsrsMemoryState,
        elapsed_days: f32,
    ) -> Result<f32> {
        let params = self.fsrs_params_for_card_id(card_id)?;
        fsrs_current_retrievability_for_state(&params, state, elapsed_days)
    }

    #[cfg(test)]
    pub(crate) fn fsrs_relative_overdueness_for_card_state(
        &mut self,
        card: &Card,
        state: FsrsMemoryState,
        elapsed_days: f32,
    ) -> Result<f32> {
        let preset = self.fsrs_preset_for_card(card)?;
        fsrs_relative_overdueness_for_state(
            &preset.params,
            state,
            elapsed_days,
            card.desired_retention.unwrap_or(preset.desired_retention),
        )
    }

    pub fn fsrs_next_interval_for_card(
        &mut self,
        card_id: CardId,
        stability: f32,
        desired_retention: f32,
    ) -> Result<f32> {
        let params = self.fsrs_params_for_card_id(card_id)?;
        fsrs_next_interval_for_s90(&params, stability, desired_retention)
    }

    pub fn fsrs_interval_at_retrievability_for_card(
        &mut self,
        card_id: CardId,
        stability: f32,
        target_retrievability: f32,
    ) -> Result<f32> {
        let params = self.fsrs_params_for_card_id(card_id)?;
        fsrs_interval_at_retrievability_for_params(&params, stability, target_retrievability)
    }

    pub fn fsrs_interval_at_retrievability_for_cards(
        &mut self,
        cards: &[(CardId, f32)],
        target_retrievability: f32,
    ) -> Result<Vec<f32>> {
        let cards: Vec<(CardId, f32, f32)> = cards
            .iter()
            .map(|(card_id, stability)| (*card_id, *stability, target_retrievability))
            .collect();
        self.fsrs_interval_at_retrievability_for_card_targets(&cards)
    }

    pub fn fsrs_interval_at_retrievability_for_card_targets(
        &mut self,
        cards: &[(CardId, f32, f32)],
    ) -> Result<Vec<f32>> {
        let card_ids: Vec<CardId> = cards.iter().map(|(card_id, _, _)| *card_id).collect();
        let card_rows = self.all_cards_for_ids(&card_ids, false)?;
        let presets_by_card = self.fsrs_presets_for_cards(&card_rows)?;
        let mut fsrs_by_preset_id = HashMap::new();
        let mut intervals = Vec::with_capacity(cards.len());

        for (card_id, stability, target_retrievability) in cards {
            let preset = presets_by_card.get(card_id).or_not_found(*card_id)?;
            if !fsrs_by_preset_id.contains_key(&preset.id) {
                fsrs_by_preset_id.insert(preset.id.clone(), FSRS::new(&preset.params)?);
            }
            let fsrs = fsrs_by_preset_id
                .get(&preset.id)
                .expect("FSRS instance inserted");
            intervals.push(fsrs.interval_at_retrievability(
                MemoryState {
                    stability: *stability,
                    difficulty: 5.0,
                    stability_fast: *stability,
                },
                target_retrievability.clamp(0.0001, 0.9999),
            ));
        }

        Ok(intervals)
    }

    pub fn fsrs_desired_retention_for_intervals(
        &mut self,
        cards: &[(CardId, f32)],
    ) -> Result<Vec<FsrsDesiredRetentionForInterval>> {
        let card_ids: Vec<CardId> = cards
            .iter()
            .map(|(card_id, _desired_retention)| *card_id)
            .collect();
        let card_rows = self.all_cards_for_ids(&card_ids, false)?;
        let card_by_id: HashMap<CardId, _> = card_rows.iter().map(|card| (card.id, card)).collect();
        let presets_by_card = self.fsrs_presets_for_cards(&card_rows)?;
        let timing = self.timing_today()?;
        let now = TimestampSecs::now();
        let fsrs_enabled = self.get_config_bool(BoolKey::Fsrs);
        let mut fsrs_by_preset_id = HashMap::new();
        let mut targets = Vec::with_capacity(cards.len());

        for (card_id, desired_retention) in cards {
            let card = card_by_id.get(card_id).or_not_found(*card_id)?;
            let preset = presets_by_card.get(card_id).or_not_found(*card_id)?;
            let dynamic_desired_retention_enabled = preset.dynamic_desired_retention.is_some();
            let mut target = FsrsDesiredRetentionForInterval {
                interval_target_desired_retention: *desired_retention,
                dynamic_desired_retention_enabled,
                dynamic_desired_retentions: None,
            };

            if fsrs_enabled {
                if let Some(dynamic_dr) = preset.dynamic_desired_retention.as_ref() {
                    if let Some(scheduling_desired_retention) =
                        dynamic_dr.scheduling_target(*desired_retention)?
                    {
                        if !fsrs_by_preset_id.contains_key(&preset.id) {
                            fsrs_by_preset_id.insert(preset.id.clone(), FSRS::new(&preset.params)?);
                        }
                        let fsrs = fsrs_by_preset_id
                            .get(&preset.id)
                            .expect("FSRS instance inserted");
                        let last_review_time = if card.last_review_time.is_some() {
                            card.last_review_time
                        } else {
                            self.storage.time_of_last_review(card.id)?
                        };
                        let days_elapsed = last_review_time
                            .map(|last_review_time| {
                                fsrs_elapsed_days(
                                    card,
                                    last_review_time,
                                    timing.next_day_at,
                                    now,
                                    super::uses_fractional_intervals(&preset.params),
                                )
                            })
                            .unwrap_or_default();
                        let dynamic_states = dynamic_dr.next_states(
                            fsrs,
                            card.memory_state.map(Into::into),
                            scheduling_desired_retention,
                            days_elapsed,
                        )?;
                        target.interval_target_desired_retention =
                            dynamic_states.desired_retentions[2];
                        target.dynamic_desired_retentions = Some(dynamic_states.desired_retentions);
                    }
                }
            }

            targets.push(target);
        }

        Ok(targets)
    }

    pub fn fsrs_interval_at_retrievability_for_configs(
        &mut self,
        configs: &[(DeckConfigId, f32)],
        target_retrievability: f32,
    ) -> Result<Vec<f32>> {
        let mut params_by_config: HashMap<DeckConfigId, Vec<f32>> = HashMap::new();
        let mut intervals = Vec::with_capacity(configs.len());
        for (config_id, stability) in configs {
            let params = if let Some(params) = params_by_config.get(config_id) {
                params
            } else {
                let params = self.fsrs_params_for_config_id(*config_id)?;
                params_by_config.insert(*config_id, params);
                params_by_config
                    .get(config_id)
                    .expect("config params inserted")
            };
            intervals.push(fsrs_interval_at_retrievability_for_params(
                params,
                *stability,
                target_retrievability,
            )?);
        }
        Ok(intervals)
    }

    pub fn compute_memory_state(&mut self, card_id: CardId) -> Result<ComputeMemoryStateResponse> {
        let card = self.storage.get_card(card_id)?.or_not_found(card_id)?;
        let computed = self.compute_memory_state_for_card(&card, false)?;
        Ok(ComputeMemoryStateResponse {
            state: computed.memory_state.map(Into::into),
            desired_retention: computed.desired_retention,
            decay: computed.decay,
        })
    }

    /// Reconstruct FSRS-6 scores using saved home-deck parameters without
    /// changing the current scheduler's stored state or applying fallbacks.
    pub(crate) fn fsrs6_comparison_current_scores(
        &mut self,
        card_ids: &[CardId],
    ) -> Result<(Vec<(CardId, f32)>, usize)> {
        let cards = self.all_cards_for_ids(card_ids, false)?;
        let mut deck_configs = HashMap::new();
        let mut groups: HashMap<_, (crate::deckconfig::DeckConfig, Vec<CardId>)> = HashMap::new();
        let mut missing_parameters = 0;
        for card in cards {
            let deck_id = card.original_or_current_deck_id();
            let config_id = if let Some(id) = deck_configs.get(&deck_id) {
                *id
            } else {
                let deck = self.get_deck(deck_id)?.or_not_found(deck_id)?;
                let id = deck.config_id().or_not_found(deck_id)?;
                deck_configs.insert(deck_id, id);
                id
            };
            let (config, ids) = match groups.entry(config_id) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => entry.insert((
                    self.get_deck_config(config_id, false)?
                        .or_not_found(config_id)?,
                    Vec::new(),
                )),
            };
            if config.inner.fsrs_params_6.len() == 21
                && config
                    .inner
                    .fsrs_params_6
                    .iter()
                    .all(|param| param.is_finite())
            {
                ids.push(card.id);
            } else {
                missing_parameters += 1;
            }
        }

        let timing = self.timing_today()?;
        let mut scores = Vec::new();
        for (_config_id, (config, ids)) in groups {
            if ids.is_empty() {
                continue;
            }
            let params = &config.inner.fsrs_params_6;
            let fsrs = FSRS::new(params)?;
            let revlogs = self.revlog_for_srs(SearchNode::CardIds(comma_separated_ids(&ids)))?;
            let items = fsrs_items_for_memory_states(
                &fsrs,
                params,
                revlogs,
                timing.next_day_at,
                config.inner.historical_retention,
                crate::scheduler::fsrs::params::ignore_revlogs_before_ms_from_config(&config)?,
            )?;
            for (card_id, item) in items {
                let Some(item) = item else { continue };
                let Some(last_review) = item.filtered_revlogs.last() else {
                    continue;
                };
                let elapsed_days = timing
                    .now
                    .elapsed_secs_since_clamped(last_review.id.as_secs())
                    as f32
                    / 86_400.0;
                let state = fsrs.memory_state(item.item, item.starting_state)?;
                let prediction = fsrs.current_retrievability(state, elapsed_days);
                if prediction.is_finite() && (0.0..=1.0).contains(&prediction) {
                    scores.push((card_id, prediction));
                }
            }
        }
        Ok((scores, missing_parameters))
    }

    pub(crate) fn recompute_fsrs_data_for_card(&mut self, card: &mut Card) -> Result<()> {
        if card.ctype == CardType::New {
            return Ok(());
        }

        let computed = self.compute_memory_state_for_card(card, true)?;
        card.memory_state = computed.memory_state;
        card.desired_retention = Some(computed.desired_retention);
        card.decay = Some(computed.decay);
        Ok(())
    }

    fn compute_memory_state_for_card(
        &mut self,
        card: &Card,
        infer_from_current_card_state: bool,
    ) -> Result<ComputedMemoryState> {
        let fsrs_preset = self.fsrs_preset_for_card(card)?;
        let desired_retention = fsrs_preset.desired_retention;
        let historical_retention = fsrs_preset.historical_retention;
        let params = &fsrs_preset.params;
        let decay = get_decay_from_params(params);
        let fsrs = FSRS::new(legacy_fsrs_params(params))?;
        let mut revlog = self.storage.get_revlog_entries_for_card(card.id)?;
        let revlog_count = revlog.len();
        revlog.sort_unstable_by_key(|entry| entry.id);
        let item = fsrs_item_for_memory_state(
            &fsrs,
            params,
            revlog,
            self.timing_today()?.next_day_at,
            historical_retention,
            fsrs_preset.ignore_revlogs_before_ms()?,
        )?;
        let memory_state = if item.is_some() || infer_from_current_card_state {
            let mut card = card.clone();
            card.set_memory_state(&fsrs, params, item, historical_retention)?;
            card.memory_state
        } else {
            None
        };
        tracing::debug!(
            card_id = card.id.0,
            preset_id = ?fsrs_preset.id,
            preset_name = fsrs_preset.name.as_str(),
            fsrs_version = ?fsrs_preset.fsrs_version,
            params_len = params.len(),
            params_fingerprint = format_args!("{:016x}", params_fingerprint(params)),
            desired_retention = round_to_two_decimals(desired_retention),
            historical_retention = round_to_two_decimals(historical_retention),
            decay = round_to_two_decimals(decay),
            revlog_count,
            computed_s90 = memory_state.map(|state| round_to_two_decimals(state.stability)),
            computed_internal_stability = memory_state
                .map(|state| round_to_two_decimals(state.stability_internal)),
            computed_difficulty = memory_state.map(|state| round_to_two_decimals(state.difficulty)),
            "computed FSRS memory state"
        );

        Ok(ComputedMemoryState {
            memory_state,
            desired_retention,
            decay,
        })
    }

    // Used for extra-ordinary circumstances where a memory state is needed but is
    // not availiable, e.g. the card has been moved to a different deck.
    // Try to use update_memory_state where you can.
    pub fn compute_and_update_memory_state(&mut self, card: &mut Card) -> Result<()> {
        let fsrs_data = self.compute_memory_state(card.id)?;
        card.memory_state = fsrs_data.state.map(Into::into);
        card.desired_retention = Some(fsrs_data.desired_retention);
        card.decay = Some(fsrs_data.decay);
        self.storage.update_card(card)?;
        Ok(())
    }

    /// Restore complete FSRS state on cards written by clients that preserve
    /// only the public S90 and difficulty fields.
    pub(crate) fn repair_foreign_fsrs_memory_states(&mut self) -> Result<usize> {
        let card_ids = self.foreign_fsrs_repair_candidates()?;
        if card_ids.is_empty() {
            return Ok(0);
        }
        // Derived state recovery must not advance the collection modification
        // time or queue cards for upload when opening the collection.
        self.transact(Op::SkipUndo, |col| {
            col.repair_foreign_fsrs_memory_states_inner(card_ids)
        })
        .map(|out| out.output)
    }

    pub(crate) fn foreign_fsrs_repair_candidates(&mut self) -> Result<Vec<CardId>> {
        if !self.get_config_bool(BoolKey::Fsrs) {
            return Ok(vec![]);
        }
        // If eligibility cannot be determined, discover candidates as usual.
        // Replay still reports preset errors if any cards actually need it.
        let home_decks = self.fsrs7_repair_home_decks().unwrap_or_else(|err| {
            tracing::debug!(%err, "could not narrow FSRS repair by home deck");
            None
        });
        self.storage
            .card_ids_with_foreign_fsrs_state(home_decks.as_deref())
    }

    /// Repair a known set of imported/synced cards. Expects a transaction.
    pub(crate) fn repair_foreign_fsrs_memory_states_inner(
        &mut self,
        card_ids: Vec<CardId>,
    ) -> Result<usize> {
        if !self.get_config_bool(BoolKey::Fsrs) {
            return Ok(0);
        }
        self.rebuild_fsrs_states_for_cards(card_ids, |_, preset| {
            preset.fsrs_version == FsrsVersion::Seven
        })
    }

    pub(crate) fn rebuild_fsrs_states_for_cards(
        &mut self,
        card_ids: Vec<CardId>,
        needs_replay: impl Fn(&Card, &FsrsPreset) -> bool,
    ) -> Result<usize> {
        if card_ids.is_empty() {
            return Ok(0);
        }
        let cards = self.all_cards_for_ids(&card_ids, false)?;
        let presets_by_card = self.fsrs_presets_for_cards(&cards)?;
        let mut groups = HashMap::<_, (_, Vec<Card>)>::new();
        for card in cards {
            let preset = presets_by_card.get(&card.id).or_not_found(card.id)?.clone();
            if !needs_replay(&card, &preset) {
                continue;
            }
            groups
                .entry((preset.id.clone(), preset.desired_retention.to_bits()))
                .or_insert_with(|| (preset, Vec::new()))
                .1
                .push(card);
        }
        if groups.is_empty() {
            return Ok(0);
        }

        let timing = self.timing_today()?;
        let mut repaired = 0;
        for (_preset_id, (preset, cards)) in groups {
            let cutoff = match preset.ignore_revlogs_before_ms() {
                Ok(cutoff) => cutoff,
                Err(err) => {
                    tracing::warn!(preset = %preset.name, %err, "FSRS replay deferred; correct the ignore-before date in Deck Options");
                    continue;
                }
            };
            let fsrs = FSRS::new(&preset.params)?;
            let ids = cards.iter().map(|card| card.id).collect_vec();
            let revlog = self.revlog_for_srs(SearchNode::CardIds(comma_separated_ids(&ids)))?;
            let items: HashMap<CardId, FsrsItemForMemoryState> = fsrs_items_for_memory_states(
                &fsrs,
                &preset.params,
                revlog,
                timing.next_day_at,
                preset.historical_retention,
                cutoff,
            )?
            .into_iter()
            .filter_map(|(card_id, item)| item.map(|item| (card_id, item)))
            .collect();
            let decay = get_decay_from_params(&preset.params);

            for mut card in cards {
                let Some(stored) = card.memory_state else {
                    continue;
                };
                card.memory_state = if let Some(item) = items.get(&card.id) {
                    let state = fsrs.memory_state(item.item.clone(), item.starting_state)?;
                    card.last_review_time = self.storage.time_of_last_review(card.id)?;
                    Some(fsrs_memory_state_for_fsrs(&fsrs, state))
                } else {
                    try_recover_fsrs_state_from_s90(&fsrs, stored.stability, stored.difficulty)?
                };
                // AnkiWeb may strip the traces again. Keep this reconstruction
                // local so two clients do not keep uploading each other's repairs.
                if card.memory_state.is_some() {
                    card.desired_retention
                        .get_or_insert(preset.desired_retention);
                    card.decay = Some(decay);
                    self.storage.update_card_data(&card)?;
                } else {
                    self.storage.clear_invalid_fsrs_state(card.id)?;
                }
                repaired += 1;
            }
        }

        if repaired > 0 {
            self.clear_study_queues();
        }
        Ok(repaired)
    }

    /// Rebuild the FSRS state of cards flagged while downloading sync chunks
    /// from the merged revlog. A review card also takes the schedule of its
    /// newest rating review when this download brought a new review for it,
    /// or when the winning row's `last_review_time` is older than that review
    /// (see [should_reschedule_reconciled_card]). Returns the rebuilt card rows
    /// without writing them, so a failure leaves the merged rows as they
    /// are. Cards whose home preset uses RWKV, and cards without any
    /// revlog, are left untouched.
    pub(crate) fn fsrs_cards_reconciled_after_sync(
        &mut self,
        candidates: &FsrsReconcileCandidates,
    ) -> Result<Vec<Card>> {
        if candidates.cards.is_empty() || !self.get_config_bool(BoolKey::Fsrs) {
            return Ok(vec![]);
        }
        let cards_to_reschedule = candidates.cards_to_reschedule();
        let card_ids = candidates.cards.iter().copied().sorted().collect_vec();
        let mut rwkv_by_home_deck = HashMap::new();
        let mut cards = Vec::with_capacity(card_ids.len());
        for card in self.all_cards_for_ids(&card_ids, false)? {
            let home_deck_id = card.original_or_current_deck_id();
            let rwkv = match rwkv_by_home_deck.entry(home_deck_id) {
                Entry::Occupied(entry) => *entry.get(),
                Entry::Vacant(entry) => *entry.insert(self.home_deck_uses_rwkv(home_deck_id)?),
            };
            if !rwkv {
                cards.push(card);
            }
        }
        let presets_by_card = self.fsrs_presets_for_cards(&cards)?;
        let mut groups = HashMap::<_, (Arc<FsrsPreset>, Vec<Card>)>::new();
        for card in cards {
            let preset = presets_by_card.get(&card.id).or_not_found(card.id)?.clone();
            groups
                .entry((preset.id.clone(), preset.desired_retention.to_bits()))
                .or_insert_with(|| (preset, Vec::new()))
                .1
                .push(card);
        }

        let timing = self.timing_today()?;
        let mut reconciled = Vec::new();
        for (preset, cards) in groups.into_values() {
            let cutoff = preset.ignore_revlogs_before_ms()?;
            let params = &preset.params[..];
            let fsrs = FSRS::new(legacy_fsrs_params(params))?;
            let ids = cards.iter().map(|card| card.id).collect_vec();
            let revlog = self.revlog_for_srs(SearchNode::CardIds(comma_separated_ids(&ids)))?;
            let last_revlog_info = get_last_revlog_info(&revlog);
            let synced_revlog_info = synced_revlog_info(&revlog);
            let (items, itemless): (Vec<_>, HashSet<_>) = fsrs_items_for_memory_states(
                &fsrs,
                params,
                revlog,
                timing.next_day_at,
                preset.historical_retention,
                cutoff,
            )?
            .into_iter()
            .partition_map(|(card_id, item)| match item {
                Some(item) => Either::Left((card_id, item)),
                None => Either::Right(card_id),
            });
            let memory_states: HashMap<CardId, FsrsMemoryState> =
                memory_state_batches(&fsrs, items)?
                    .into_iter()
                    .flat_map(|(ids, states)| ids.into_iter().zip_eq(states))
                    .collect();
            let decay = get_decay_from_params(params);
            debug!(
                preset = %preset.name,
                cards = cards.len(),
                cards_with_items = memory_states.len(),
                itemless_cards = itemless.len(),
                "recomputing FSRS state after sync"
            );

            for card in cards {
                let memory_state = if let Some(state) = memory_states.get(&card.id) {
                    Some(*state)
                } else if itemless.contains(&card.id) {
                    None
                } else {
                    // No revlog at all: nothing to rebuild from.
                    continue;
                };
                let mut card = card;
                let merged_last_review_time = card.last_review_time;
                card.memory_state = memory_state;
                if preset.dynamic_desired_retention.is_some() {
                    // The answering device stored the target it used.
                    card.desired_retention
                        .get_or_insert(preset.desired_retention);
                } else {
                    card.desired_retention = Some(preset.desired_retention);
                }
                card.decay = Some(decay);
                let synced = synced_revlog_info.get(&card.id);
                set_reconciled_last_review_time(&mut card, &last_revlog_info, synced);
                let review_schedule = synced.and_then(|info| info.review_schedule.as_ref());
                if should_reschedule_reconciled_card(
                    cards_to_reschedule.contains(&card.id),
                    merged_last_review_time,
                    review_schedule,
                ) {
                    reschedule_reconciled_card_after_sync(&mut card, review_schedule, timing);
                }
                reconciled.push(card);
            }
        }
        Ok(reconciled)
    }

    /// Save cards from [Self::fsrs_cards_reconciled_after_sync] as pending
    /// changes, so they upload in the same sync. Sync is not undoable, and
    /// this is a repair rather than a user action, so no undo entry or
    /// rescheduled revlog entry is written.
    pub(crate) fn save_fsrs_cards_reconciled_after_sync(
        &mut self,
        cards: Vec<Card>,
    ) -> Result<usize> {
        if cards.is_empty() {
            return Ok(0);
        }
        let usn = self.usn()?;
        let ids = cards.iter().map(|card| card.id).collect_vec();
        for mut card in cards {
            let merged_mtime = card.mtime;
            card.set_modified(usn);
            // The server keeps its row unless the upload is strictly newer,
            // and the merged row may have been changed in this same second.
            if card.mtime <= merged_mtime {
                card.mtime = merged_mtime.adding_secs(1);
            }
            self.storage.update_card(&card)?;
        }
        self.forget_fsrs_preset_overlay_card_matches(&ids);
        self.clear_study_queues();
        Ok(ids.len())
    }

    fn home_deck_uses_rwkv(&mut self, home_deck_id: DeckId) -> Result<bool> {
        let Some(deck) = self.get_deck(home_deck_id)? else {
            return Ok(false);
        };
        let Some(config_id) = deck.config_id() else {
            return Ok(false);
        };
        Ok(self
            .storage
            .get_deck_config(config_id)?
            .is_some_and(|config| rwkv_config_active(&config)))
    }
}

impl Card {
    pub(crate) fn set_memory_state(
        &mut self,
        fsrs: &FSRS,
        params: &[f32],
        item: Option<FsrsItemForMemoryState>,
        historical_retention: f32,
    ) -> Result<()> {
        let memory_state = if let Some(i) = item {
            Some(fsrs.memory_state(i.item, i.starting_state)?)
        } else if self.ctype == CardType::New || self.interval == 0 {
            None
        } else {
            // no valid revlog entries; infer state from current card state
            Some(memory_state_from_sm2_with_params(
                fsrs,
                params,
                self.ease_factor(),
                self.interval as f32,
                historical_retention,
            )?)
        };
        self.memory_state = memory_state.map(|state| fsrs_memory_state_for_fsrs(fsrs, state));
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub(crate) struct FsrsItemForMemoryState {
    pub item: FSRSItem,
    /// When revlogs have been truncated, this stores the initial state at first
    /// review
    pub starting_state: Option<MemoryState>,
    pub filtered_revlogs: Vec<RevlogEntry>,
}

/// Like [fsrs_item_for_memory_state], but for updating multiple cards at once.
pub(crate) fn fsrs_items_for_memory_states(
    fsrs: &FSRS,
    params: &[f32],
    revlogs: Vec<RevlogEntry>,
    next_day_at: TimestampSecs,
    historical_retention: f32,
    ignore_revlogs_before: TimestampMillis,
) -> Result<Vec<(CardId, Option<FsrsItemForMemoryState>)>> {
    revlogs
        .into_iter()
        .chunk_by(|r| r.cid)
        .into_iter()
        .map(|(card_id, group)| {
            Ok((
                card_id,
                fsrs_item_for_memory_state(
                    fsrs,
                    params,
                    group.collect(),
                    next_day_at,
                    historical_retention,
                    ignore_revlogs_before,
                )?,
            ))
        })
        .collect()
}

const FSRS_BATCH_SIZE: usize = 1000;

/// Compute the memory states of `items` in batches, returning each batch's
/// card ids with their states. Cards with similar history lengths are kept
/// together; batches are computed in parallel and returned in a stable
/// order, so callers that write cards stay deterministic.
fn memory_state_batches(
    fsrs: &FSRS,
    items: Vec<(CardId, FsrsItemForMemoryState)>,
) -> Result<Vec<(Vec<CardId>, Vec<FsrsMemoryState>)>> {
    let mut to_update = Vec::new();
    let mut fsrs_items = Vec::new();
    let mut starting_states = Vec::new();

    for (card_id, item) in items.into_iter() {
        to_update.push(card_id);
        fsrs_items.push(item.item);
        starting_states.push(item.starting_state);
    }

    let mut p = permutation::sort_unstable_by_key(&fsrs_items, |item| item.reviews.len());
    p.apply_slice_in_place(&mut to_update);
    p.apply_slice_in_place(&mut fsrs_items);
    p.apply_slice_in_place(&mut starting_states);

    let memory_states: Vec<Vec<FsrsMemoryState>> = fsrs_items
        .chunk_into_vecs(FSRS_BATCH_SIZE)
        .zip_eq(starting_states.chunk_into_vecs(FSRS_BATCH_SIZE))
        .collect_vec()
        .into_par_iter()
        .map(|(items, states)| -> Result<Vec<FsrsMemoryState>> {
            Ok(fsrs
                .memory_state_batch(items, states)?
                .into_iter()
                .map(|state| fsrs_memory_state_for_fsrs(fsrs, state))
                .collect())
        })
        .collect::<Result<_>>()?;
    Ok(to_update
        .chunk_into_vecs(FSRS_BATCH_SIZE)
        .zip_eq(memory_states)
        .collect())
}

pub(crate) struct LastRevlogInfo {
    /// Used to determine the actual elapsed time between the last time the user
    /// reviewed the card and now, so that we can determine an accurate period
    /// when the card has subsequently been rescheduled to a different day.
    pub(crate) last_reviewed_at: Option<TimestampSecs>,
    /// The interval before the latest review. Used to prevent fuzz from going
    /// backwards when rescheduling the card
    pub(crate) previous_interval: Option<u32>,
}

/// Return a map of cards to info about last review.
pub(crate) fn get_last_revlog_info(revlogs: &[RevlogEntry]) -> HashMap<CardId, LastRevlogInfo> {
    let mut out = HashMap::new();
    revlogs
        .iter()
        .chunk_by(|r| r.cid)
        .into_iter()
        .for_each(|(card_id, group)| {
            let mut last_reviewed_at = None;
            let mut previous_interval = None;
            for e in group.into_iter() {
                if e.has_rating_and_affects_scheduling() {
                    last_reviewed_at = Some(e.id.as_secs());
                    previous_interval = if e.last_interval >= 0 && e.button_chosen > 1 {
                        Some(e.last_interval as u32)
                    } else {
                        None
                    };
                } else if e.is_reset() {
                    last_reviewed_at = None;
                    previous_interval = None;
                }
            }
            out.insert(
                card_id,
                LastRevlogInfo {
                    last_reviewed_at,
                    previous_interval,
                },
            );
        });
    out
}

/// The schedule a rating review set, as recorded in its revlog entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ReviewSchedule {
    reviewed_at: TimestampSecs,
    /// Days, after the answering device's fuzz and load balancing.
    interval: u32,
}

/// What reconciliation after sync needs from a card's merged revlog.
#[derive(Debug, Default, PartialEq, Eq)]
struct SyncedRevlogInfo {
    /// The schedule set by the newest rating review. None when there is no
    /// rating review, when it left the card in (re)learning, or when a later
    /// manual scheduling entry (set due date, forget, reschedule) replaced it.
    review_schedule: Option<ReviewSchedule>,
    /// The last rating or reset entry is a reset (Forget). A reset keeps the
    /// card's `last_review_time`, so reconciliation must not clear it.
    ends_in_reset: bool,
}

/// Like [get_last_revlog_info], `revlogs` must be grouped by card in
/// chronological order.
fn synced_revlog_info(revlogs: &[RevlogEntry]) -> HashMap<CardId, SyncedRevlogInfo> {
    revlogs
        .iter()
        .chunk_by(|r| r.cid)
        .into_iter()
        .map(|(card_id, group)| {
            let mut info = SyncedRevlogInfo::default();
            for e in group {
                if e.has_rating_and_affects_scheduling() {
                    info.review_schedule = (e.interval > 0).then(|| ReviewSchedule {
                        reviewed_at: e.id.as_secs(),
                        interval: e.interval as u32,
                    });
                    info.ends_in_reset = false;
                } else if matches!(
                    e.review_kind,
                    RevlogReviewKind::Manual | RevlogReviewKind::Rescheduled
                ) {
                    info.review_schedule = None;
                    if e.is_reset() {
                        info.ends_in_reset = true;
                    }
                }
            }
            (card_id, info)
        })
        .collect()
}

/// Take `last_review_time` from the merged log, unless the history ends in a
/// reset: Forget keeps the card's time while [get_last_revlog_info] clears it.
fn set_reconciled_last_review_time(
    card: &mut Card,
    last_revlog_info: &HashMap<CardId, LastRevlogInfo>,
    synced_revlog_info: Option<&SyncedRevlogInfo>,
) {
    if synced_revlog_info.is_some_and(|info| info.ends_in_reset) {
        return;
    }
    card.last_review_time = last_revlog_info
        .get(&card.id)
        .and_then(|info| info.last_reviewed_at);
}

/// Whether a reconciled card takes the schedule of its newest rating review.
/// Two cases qualify:
/// - this download brought a new rating review for the card
///   (`flagged_with_new_review`), so another device answered it;
/// - the merged (winning) row's `last_review_time` is older than the newest
///   rating review, so the winning device had not seen that review (e.g. it
///   flagged or moved the card after this device answered it).
///
/// A merged row without `last_review_time` does not qualify on its own: it
/// does not tell which reviews the winning device had seen.
fn should_reschedule_reconciled_card(
    flagged_with_new_review: bool,
    merged_last_review_time: Option<TimestampSecs>,
    review_schedule: Option<&ReviewSchedule>,
) -> bool {
    let Some(schedule) = review_schedule else {
        return false;
    };
    flagged_with_new_review
        || merged_last_review_time.is_some_and(|merged| merged < schedule.reviewed_at)
}

/// Applies the schedule of the newest rating review to a review card, so a
/// device whose row lacks that review converges on the answering device's
/// schedule ([should_reschedule_reconciled_card] decides when).
/// The interval is taken from the revlog rather than recomputed: the answer
/// path chains the fuzz floors of Hard, Good and Easy, and Dynamic DR picks a
/// target per rating, so a recomputed interval can differ.
fn reschedule_reconciled_card_after_sync(
    card: &mut Card,
    review_schedule: Option<&ReviewSchedule>,
    timing: SchedTimingToday,
) {
    let Some(schedule) = review_schedule else {
        return;
    };
    if !(card.ctype == CardType::Review && card.queue != CardQueue::Suspended) {
        return;
    }
    let days_since_review = timing.next_day_at.elapsed_days_since(schedule.reviewed_at) as i32;
    card.interval = schedule.interval;
    let due = if card.original_due != 0 {
        &mut card.original_due
    } else {
        &mut card.due
    };
    *due = (timing.days_elapsed as i32) - days_since_review + schedule.interval as i32;
}

/// When calculating memory state, only the last FSRSItem is required. If the
/// revlog is non-empty and no learning steps have been detected (indicative of
/// a truncated revlog), we return the starting state inferred from the first
/// revlog entry, so that the first review is not treated as if started from
/// scratch.
pub(crate) fn fsrs_item_for_memory_state(
    fsrs: &FSRS,
    params: &[f32],
    entries: Vec<RevlogEntry>,
    next_day_at: TimestampSecs,
    historical_retention: f32,
    ignore_revlogs_before: TimestampMillis,
) -> Result<Option<FsrsItemForMemoryState>> {
    struct FirstReview {
        interval: f32,
        ease_factor: f32,
    }
    if let Some(mut output) = reviews_for_fsrs(
        entries,
        next_day_at,
        false,
        ignore_revlogs_before,
        include_same_day_for_params(params),
    ) {
        let mut item = output.fsrs_items.pop().unwrap().1;
        if output.revlogs_complete {
            Ok(Some(FsrsItemForMemoryState {
                item,
                starting_state: None,
                filtered_revlogs: output.filtered_revlogs,
            }))
        } else if let Some(first_user_grade) = output.filtered_revlogs.first() {
            // the revlog has been truncated, but not fully
            let first_review = FirstReview {
                interval: first_user_grade.interval.max(1) as f32,
                ease_factor: if first_user_grade.ease_factor == 0 {
                    2500
                } else {
                    first_user_grade.ease_factor
                } as f32
                    / 1000.0,
            };
            let mut starting_state = memory_state_from_sm2_with_params(
                fsrs,
                params,
                first_review.ease_factor,
                first_review.interval,
                historical_retention,
            )?;
            // if the ease factor is less than 1.1, the revlog entry is generated by FSRS
            if first_review.ease_factor <= 1.1 {
                starting_state.difficulty = (first_review.ease_factor - 0.1) * 9.0 + 1.0;
                // Keep the bridge state if the historical retention was zero.
                starting_state = fsrs
                    .scale_memory_state_to_interval(
                        starting_state,
                        first_review.interval,
                        historical_retention,
                    )
                    .unwrap_or(starting_state);
            }
            // remove the first review because it has been converted to the starting state
            item.reviews.remove(0);
            Ok(Some(FsrsItemForMemoryState {
                item,
                starting_state: Some(starting_state),
                filtered_revlogs: output.filtered_revlogs,
            }))
        } else {
            // only manual and rescheduled revlogs; treat like empty
            Ok(None)
        }
    } else {
        // no revlogs (new card or caused by ignore_revlogs_before or deleted revlogs)
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use anki_proto::deck_config::deck_configs_for_update::current_deck::Limits;
    use anki_proto::deck_config::UpdateDeckConfigsMode;
    use fsrs::MemoryState;
    use fsrs::DEFAULT_PARAMETERS;

    use super::*;
    use crate::deckconfig::FsrsVersion;
    use crate::deckconfig::UpdateDeckConfigsRequest;
    use crate::revlog::RevlogId;
    use crate::revlog::RevlogReviewKind;
    use crate::scheduler::fsrs::params::tests::convert;
    use crate::scheduler::fsrs::params::tests::revlog;
    use crate::scheduler::fsrs::preset::AddonFsrsPreset;
    use crate::scheduler::fsrs::preset::AddonFsrsVersion;
    use crate::scheduler::fsrs::preset::FsrsPresetOverlay;
    use crate::scheduler::fsrs::preset::FsrsPresetRule;
    use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;
    use crate::search::SortMode;

    /// Floating point precision can vary between platforms, and each FSRS
    /// update tends to result in small changes to these numbers, so we
    /// round them.
    fn assert_int_eq(actual: Option<FsrsMemoryState>, expected: Option<FsrsMemoryState>) {
        let actual = actual.unwrap();
        let expected = expected.unwrap();
        assert_eq!(actual.stability.round(), expected.stability.round());
        assert_eq!(actual.difficulty.round(), expected.difficulty.round());
    }

    fn make_review_card(col: &mut Collection, note_id: NoteId, stability: f32) -> Result<CardId> {
        let mut card = col
            .storage
            .all_cards_of_note(note_id)?
            .into_iter()
            .next()
            .or_not_found(note_id)?;
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.interval = 10;
        card.due = col.timing_today()?.days_elapsed as i32;
        card.memory_state = Some(FsrsMemoryState {
            stability,
            stability_internal: stability,
            stability_fast: None,
            difficulty: 5.0,
        });
        card.last_review_time = Some(TimestampSecs::now().adding_secs(-5 * 86_400));
        col.storage.update_card(&card)?;
        Ok(card.id)
    }

    fn set_selected_fsrs_params_for_deck(
        col: &mut Collection,
        deck_id: DeckId,
        version: FsrsVersion,
        params: Vec<f32>,
    ) -> Result<DeckConfigId> {
        let output = col.get_deck_configs_for_update(deck_id)?;
        let mut input = UpdateDeckConfigsRequest {
            target_deck_id: deck_id,
            configs: output
                .all_config
                .into_iter()
                .map(|c| c.config.unwrap().into())
                .collect(),
            removed_config_ids: vec![],
            mode: UpdateDeckConfigsMode::Normal,
            card_state_customizer: String::new(),
            limits: Limits::default(),
            new_cards_ignore_review_limit: false,
            apply_all_parent_limits: false,
            fsrs: true,
            load_balancer_enabled: false,
            fsrs_short_term_with_steps_enabled: false,
            fsrs_learning_queues_disabled: false,
            fsrs_reschedule: false,
            fsrs_health_check: true,
            review_fuzz_config: Default::default(),
        };
        match version {
            FsrsVersion::Six => {
                input.configs[0].inner.fsrs_version = FsrsVersion::Six as i32;
                input.configs[0].inner.fsrs_params_6 = params;
            }
            FsrsVersion::Seven => {
                input.configs[0].inner.fsrs_version = FsrsVersion::Seven as i32;
                input.configs[0].inner.fsrs_params_7 = params;
            }
            _ => unreachable!("unsupported FSRS version in test helper"),
        }
        col.update_deck_configs(input)?;
        let deck = col.get_deck(deck_id)?.or_not_found(deck_id)?;
        Ok(DeckConfigId(deck.normal()?.config_id))
    }

    fn assign_new_fsrs_config_to_deck(
        col: &mut Collection,
        deck_id: DeckId,
        version: FsrsVersion,
        params: Vec<f32>,
    ) -> Result<DeckConfigId> {
        let output = col.get_deck_configs_for_update(deck_id)?;
        let mut input = UpdateDeckConfigsRequest {
            target_deck_id: deck_id,
            configs: output
                .all_config
                .into_iter()
                .map(|c| c.config.unwrap().into())
                .collect(),
            removed_config_ids: vec![],
            mode: UpdateDeckConfigsMode::Normal,
            card_state_customizer: String::new(),
            limits: Limits::default(),
            new_cards_ignore_review_limit: false,
            apply_all_parent_limits: false,
            fsrs: true,
            load_balancer_enabled: false,
            fsrs_short_term_with_steps_enabled: false,
            fsrs_learning_queues_disabled: false,
            fsrs_reschedule: false,
            fsrs_health_check: true,
            review_fuzz_config: Default::default(),
        };
        let mut new_config = input.configs[0].clone();
        new_config.id = DeckConfigId(0);
        match version {
            FsrsVersion::Six => {
                new_config.inner.fsrs_version = FsrsVersion::Six as i32;
                new_config.inner.fsrs_params_6 = params;
            }
            FsrsVersion::Seven => {
                new_config.inner.fsrs_version = FsrsVersion::Seven as i32;
                new_config.inner.fsrs_params_7 = params;
            }
            _ => unreachable!("unsupported FSRS version in test helper"),
        }
        input.configs.push(new_config);
        col.update_deck_configs(input)?;
        let deck = col.get_deck(deck_id)?.or_not_found(deck_id)?;
        Ok(DeckConfigId(deck.normal()?.config_id))
    }

    #[test]
    fn bypassed_learning_is_handled() -> Result<()> {
        // cards without any learning steps due to truncated history still have memory
        // state calculated
        let fsrs = FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS).unwrap();
        let item = fsrs_item_for_memory_state(
            &fsrs,
            &[],
            vec![
                RevlogEntry {
                    ease_factor: 2500,
                    interval: 100,
                    ..revlog(RevlogReviewKind::Review, 99)
                },
                revlog(RevlogReviewKind::Review, 0),
            ],
            TimestampSecs::now(),
            0.9,
            0.into(),
        )?
        .unwrap();
        assert_int_eq(
            item.starting_state.map(Into::into),
            Some(FsrsMemoryState {
                stability: 100.0,
                stability_internal: 100.0,
                stability_fast: None,
                difficulty: 5.003576,
            }),
        );
        let mut card = Card {
            reps: 1,
            ..Default::default()
        };
        card.set_memory_state(&fsrs, &[], Some(item), 0.9)?;
        assert_int_eq(
            card.memory_state,
            Some(FsrsMemoryState {
                stability: 248.9251,
                stability_internal: 248.9251,
                stability_fast: None,
                difficulty: 4.9938006,
            }),
        );
        // cards with a single review-type entry also get memory states from revlog
        // rather than card states
        let item = fsrs_item_for_memory_state(
            &fsrs,
            &[],
            vec![RevlogEntry {
                ease_factor: 2500,
                interval: 100,
                ..revlog(RevlogReviewKind::Review, 100)
            }],
            TimestampSecs::now(),
            0.9,
            0.into(),
        )?
        .unwrap();
        assert!(item.item.reviews.is_empty());
        card.set_memory_state(&fsrs, &[], Some(item), 0.9)?;
        assert_int_eq(
            card.memory_state,
            Some(FsrsMemoryState {
                stability: 100.0,
                stability_internal: 100.0,
                stability_fast: None,
                difficulty: 5.003576,
            }),
        );
        Ok(())
    }

    #[test]
    fn zero_history_is_handled() -> Result<()> {
        // when the history is empty, no items are produced
        assert_eq!(convert(&[], false), None);
        // but memory state should still be inferred, by using the card's current state
        let mut card = Card {
            ctype: CardType::Review,
            interval: 100,
            ease_factor: 1300,
            reps: 1,
            ..Default::default()
        };
        card.set_memory_state(
            &FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS).unwrap(),
            &[],
            None,
            0.9,
        )?;
        assert_int_eq(
            card.memory_state,
            Some(
                MemoryState {
                    stability: 99.999954,
                    difficulty: 10.0,
                    stability_fast: 99.999954,
                }
                .into(),
            ),
        );
        Ok(())
    }

    fn reconstructed_same_day_delta(params: &[f32]) -> Result<f32> {
        let fsrs = FSRS::new(legacy_fsrs_params(params))?;
        let next_day_at = TimestampSecs(86_400 * 1000);
        let base = (next_day_at.0 - 86_400 + 3_600) * 1000;
        let item = fsrs_item_for_memory_state(
            &fsrs,
            params,
            vec![
                RevlogEntry {
                    id: RevlogId(base),
                    ..revlog(RevlogReviewKind::Learning, 1)
                },
                RevlogEntry {
                    id: RevlogId(base + 3_600_000),
                    ..revlog(RevlogReviewKind::Review, 1)
                },
            ],
            next_day_at,
            0.9,
            0.into(),
        )?
        .unwrap();
        Ok(item.item.reviews[1].delta_t)
    }

    fn relearning_card_1779209293223_revlogs() -> Vec<RevlogEntry> {
        let ratings = [1, 1, 3, 3, 3, 3, 3, 3, 1, 3, 3, 3, 3, 3, 3, 3];
        let elapsed_millis = [
            454_026, 1_544, 4_430, 2_798, 1_981, 3_691, 10_876, 80_546, 1_799, 36_528, 2_281,
            7_919, 265_132, 2_144, 13_635,
        ];
        let mut id = 1_779_281_655_000;
        let mut revlogs = Vec::with_capacity(ratings.len());
        for (index, rating) in ratings.into_iter().enumerate() {
            if index > 0 {
                id += elapsed_millis[index - 1];
            }
            revlogs.push(RevlogEntry {
                id: RevlogId(id),
                button_chosen: rating,
                review_kind: RevlogReviewKind::Learning,
                ..Default::default()
            });
        }
        revlogs
    }

    #[test]
    fn fsrs7_memory_state_reconstruction_preserves_reported_relearning_elapsed_time() -> Result<()>
    {
        let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
        let revlogs = relearning_card_1779209293223_revlogs();
        let next_day_at = TimestampSecs(1_779_292_800);
        let reconstructed = fsrs_item_for_memory_state(
            &fsrs,
            &DEFAULT_PARAMETERS,
            revlogs.clone(),
            next_day_at,
            0.9,
            0.into(),
        )?
        .unwrap();
        let legacy = reviews_for_fsrs(revlogs, next_day_at, false, 0.into(), false)
            .unwrap()
            .fsrs_items
            .pop()
            .unwrap()
            .1;

        let reconstructed_elapsed_secs = reconstructed
            .item
            .reviews
            .iter()
            .map(|review| review.delta_t)
            .sum::<f32>()
            * 86_400.0;
        let legacy_elapsed_secs = legacy
            .reviews
            .iter()
            .map(|review| review.delta_t)
            .sum::<f32>()
            * 86_400.0;

        assert!((reconstructed_elapsed_secs - 889.33).abs() < 0.01);
        assert_eq!(legacy_elapsed_secs, 0.0);

        let reconstructed_state = fsrs.memory_state(reconstructed.item, None)?;
        let legacy_state = fsrs.memory_state(legacy, None)?;
        assert!(reconstructed_state.stability > legacy_state.stability);
        Ok(())
    }

    #[test]
    fn fsrs7_memory_state_reconstruction_uses_card_1779209293223_real_timestamps() -> Result<()> {
        let params = vec![
            0.164_769_28,
            1.781_043_3,
            3.960_628_7,
            17.227_514,
            5.775_701_5,
            0.350_562_72,
            3.297_959,
            2.193_530_6,
            0.315_878_87,
            1.232_677_5,
            0.383919,
            0.006_497_408_7,
            0.687_791_05,
            0.0,
            0.541_600_17,
            1.3993783,
            0.961_712_66,
            0.372_928_4,
            3.647_044_7,
            0.443_311_54,
            0.001,
            0.37068215,
            2.665_900_5,
            0.563_425_4,
            1.305_368_8,
            2.5,
            0.910_621_2,
            0.134_659_71,
            0.534_766_55,
            0.632_104_46,
            0.978_705_9,
            0.194_363_62,
            0.696_230_1,
            0.121_837_68,
        ];
        let fsrs = FSRS::new(&params)?;
        let revlogs: Vec<_> = [
            (1_779_280_455_399, 1, -794, 631),
            (1_779_280_909_425, 1, -76, 969),
            (1_779_280_910_969, 3, -76, 964),
            (1_779_280_915_399, 3, -76, 958),
            (1_779_280_918_197, 3, -76, 953),
            (1_779_280_920_178, 3, -76, 948),
            (1_779_280_923_869, 3, -76, 942),
            (1_779_280_934_745, 3, -76, 937),
            (1_779_281_015_291, 1, -9, 1050),
            (1_779_281_017_090, 3, -9, 1044),
            (1_779_281_053_618, 3, -49, 1038),
            (1_779_281_055_899, 3, -49, 1032),
            (1_779_281_063_818, 3, -49, 1025),
            (1_779_281_328_950, 3, -248, 1019),
            (1_779_281_331_094, 3, -248, 1013),
            (1_779_281_344_729, 3, -248, 1008),
            (1_779_281_802_797, 3, -572, 1002),
            (1_779_281_809_803, 4, 1, 960),
        ]
        .into_iter()
        .map(|(id, button_chosen, interval, ease_factor)| RevlogEntry {
            id: RevlogId(id),
            button_chosen,
            interval,
            ease_factor,
            review_kind: RevlogReviewKind::Learning,
            ..Default::default()
        })
        .collect();
        let item = fsrs_item_for_memory_state(
            &fsrs,
            &params,
            revlogs.clone(),
            TimestampSecs(1_779_292_800),
            0.9,
            0.into(),
        )?
        .unwrap();
        let elapsed_secs = item
            .item
            .reviews
            .iter()
            .map(|review| review.delta_t)
            .sum::<f32>()
            * 86_400.0;
        let internal = fsrs.memory_state(item.item, item.starting_state)?;
        let s90 = fsrs.interval_at_retrievability(internal, 0.9);

        assert!((elapsed_secs - 1354.404).abs() < 0.01);
        assert!((internal.stability - 0.0033932074).abs() < 1e-6);
        assert!((s90 - 0.03385916).abs() < 1e-6);
        assert!((internal.difficulty - 8.922556).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs7_memory_state_reconstruction_uses_fractional_same_day_delta() -> Result<()> {
        let delta = reconstructed_same_day_delta(&DEFAULT_PARAMETERS)?;
        assert!((delta - (1.0 / 24.0)).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs6_memory_state_reconstruction_keeps_integer_same_day_delta() -> Result<()> {
        let delta = reconstructed_same_day_delta(&DEFAULT_PARAMETERS[0..21])?;
        assert_eq!(delta, 0.0);
        Ok(())
    }

    #[test]
    fn minimum_stability_uses_fsrs_floor() {
        assert_eq!(S_MIN, 0.0001);
    }

    #[test]
    fn fsrs7_sm2_conversion_preserves_the_interval_at_historical_retention() -> Result<()> {
        let alternate_params = vec![
            0.1558, 3.0107, 6.2423, 22.3570, 5.6837, 0.5279, 2.2999, 1.9751, 0.2886, 1.2884,
            0.8518, 0.0149, 0.7189, 0.6297, 0.3777, 2.8929, 0.9740, 0.5923, 3.6757, 0.8299, 0.0010,
            0.6994, 2.6457, 0.5673, 1.3138, 2.5067, 0.9955, 0.0499, 0.4071, 0.5686, 0.8969, 0.2210,
            0.8008, 0.0147,
        ];
        for params in [DEFAULT_PARAMETERS.to_vec(), alternate_params] {
            let fsrs = FSRS::new(&params)?;
            for expected_interval in [1.0, 30.0, 100.0] {
                let state =
                    memory_state_from_sm2_with_params(&fsrs, &params, 2.5, expected_interval, 0.9)?;
                assert!(state.stability.is_finite());
                assert!(state.difficulty.is_finite());
                let interval = fsrs.interval_at_retrievability(state, 0.9);
                assert!((interval - expected_interval).abs() < 0.01, "{interval}");
            }
        }
        Ok(())
    }

    #[test]
    fn truncated_fsrs7_history_preserves_interval_after_restoring_difficulty() -> Result<()> {
        let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
        let item = fsrs_item_for_memory_state(
            &fsrs,
            &DEFAULT_PARAMETERS,
            vec![
                RevlogEntry {
                    ease_factor: 1050,
                    interval: 30,
                    ..revlog(RevlogReviewKind::Review, 40)
                },
                revlog(RevlogReviewKind::Review, 0),
            ],
            TimestampSecs::now(),
            0.85,
            0.into(),
        )?
        .unwrap();
        let state = item.starting_state.unwrap();

        assert!((state.difficulty - 9.55).abs() < 0.001);
        let interval = fsrs.interval_at_retrievability(state, 0.85);
        assert!((interval - 30.0).abs() < 0.01, "{interval}");
        Ok(())
    }

    #[test]
    fn fsrs_next_interval_api_treats_stability_as_s90() -> Result<()> {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        let card_id = col.get_first_card().id;

        let interval = col.fsrs_next_interval_for_card(card_id, 100.0, 0.9)?;

        assert!((interval - 100.0).abs() < 0.01, "{interval}");
        Ok(())
    }

    #[test]
    fn an_invalid_s90_without_usable_history_clears_only_the_memory_estimate() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        let note = NoteAdder::basic(&mut col).add(&mut col);
        let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
        col.storage.db.execute(
            "update cards set data=?, mod=1700000001, usn=37, type=2, queue=-1, due=123, ivl=30, reps=8, lapses=2 where id=?",
            (r#"{"s":-1,"s_int":17,"d":5,"dr":0.85,"decay":0.25,"lrt":1700000000,"cd":"{\"addon\":1}","extra":{"value":42}}"#, cid),
        )?;
        let entry = crate::revlog::RevlogEntry {
            id: RevlogId(1_700_000_000_000),
            cid,
            review_kind: crate::revlog::RevlogReviewKind::Manual,
            ..Default::default()
        };
        col.storage.add_revlog_entry(&entry, false)?;
        let mut expected = col.storage.get_card(cid)?.unwrap();
        expected.memory_state = None;

        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
        assert_eq!(col.storage.get_card(cid)?.unwrap(), expected);
        let extra: i64 = col.storage.db.query_row(
            "select json_extract(data, '$.extra.value') from cards where id=?",
            [cid],
            |row| row.get(0),
        )?;
        assert_eq!(extra, 42);
        assert_eq!(col.storage.get_revlog_entries_for_card(cid)?, vec![entry]);
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_without_revlog_is_rebuilt_from_s90() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        NoteAdder::basic(&mut col).add(&mut col);
        let mut card = col.get_first_card();
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.interval = 30;
        card.due = 123;
        card.mtime = TimestampSecs(1_700_000_000);
        card.usn = Usn(12);
        card.reps = 17;
        card.lapses = 3;
        card.custom_data = r#"{"addon":1}"#.into();
        col.storage.update_card(&card)?;
        col.storage.db.execute(
            r#"update cards set data = '{"s":20.0,"d":6.0,"dr":0.85,"cd":"{\"addon\":1}"}' where id = ?"#,
            [card.id],
        )?;
        // Initialize scheduler configuration before measuring repair-only changes.
        col.timing_today()?;
        col.storage.set_schema_modified_time(TimestampMillis(1))?;
        col.storage.set_modified_time(TimestampMillis(2))?;
        col.storage.set_last_sync(TimestampMillis(2))?;

        assert_eq!(
            col.storage.card_ids_with_foreign_fsrs_state(None)?,
            vec![card.id]
        );
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

        let repaired = col.storage.get_card(card.id)?.unwrap();
        let state = repaired.memory_state.unwrap();
        let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
        assert_eq!(state.stability, 20.0);
        assert_eq!(state.difficulty, 6.0);
        assert_eq!(repaired.interval, 30);
        assert_eq!(repaired.due, 123);
        assert_eq!(repaired.mtime, TimestampSecs(1_700_000_000));
        assert_eq!(repaired.usn, Usn(12));
        assert_eq!(repaired.reps, 17);
        assert_eq!(repaired.lapses, 3);
        assert_eq!(repaired.custom_data, r#"{"addon":1}"#);
        assert_eq!(repaired.desired_retention, Some(0.85));
        assert_eq!(
            col.storage.get_collection_timestamps()?.collection_change,
            TimestampMillis(2)
        );
        assert_eq!(
            col.sync_status_offline()?,
            anki_proto::sync::sync_status_response::Required::NoChanges
        );
        let s90 = fsrs.interval_at_retrievability(state.into(), 0.9);
        assert!((s90 - 20.0).abs() < 0.01, "{s90}");
        assert!(col
            .storage
            .card_ids_with_foreign_fsrs_state(None)?
            .is_empty());
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_is_repaired_when_internal_stability_was_filled_on_save() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        NoteAdder::basic(&mut col).add(&mut col);
        let mut card = col.get_first_card();
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        // Reading and saving a stripped incoming card fills s_int from s.
        card.memory_state = Some(FsrsMemoryState {
            stability: 20.0,
            stability_internal: 20.0,
            stability_fast: None,
            difficulty: 6.0,
        });
        col.storage.update_card(&card)?;

        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

        let repaired = col.storage.get_card(card.id)?.unwrap();
        let state = repaired.memory_state.unwrap();
        assert!(state.stability_fast.is_some());
        let fsrs = FSRS::new(&DEFAULT_PARAMETERS)?;
        assert!((fsrs.interval_at_retrievability(state.into(), 0.9) - 20.0).abs() < 0.01);
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);
        Ok(())
    }

    #[test]
    fn foreign_fsrs_repair_candidates_use_the_home_preset_in_filtered_decks() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        let legacy = crate::tests::DeckAdder::new("FSRS-6")
            .with_config(|config| config.inner.fsrs_version = FsrsVersion::Six as i32)
            .add(&mut col);
        let filtered = crate::tests::DeckAdder::new("Filtered")
            .filtered(true)
            .add(&mut col);
        let mut all = Vec::new();
        for home in [DeckId(1), legacy.id] {
            let note = NoteAdder::basic(&mut col).deck(home).add(&mut col);
            let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
            col.storage.db.execute(
                r#"update cards set odid=did, did=?, data='{"s":20,"d":6}' where id=?"#,
                (filtered.id, cid),
            )?;
            all.push(cid);
        }
        assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![all[0]]);
        assert_eq!(
            col.storage
                .card_ids_with_foreign_fsrs_state(None)?
                .into_iter()
                .sorted()
                .collect_vec(),
            all.into_iter().sorted().collect_vec()
        );
        Ok(())
    }

    #[test]
    fn a_damaged_overlay_only_affects_repair_when_a_card_needs_replay() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        NoteAdder::basic(&mut col).add(&mut col);
        let cid = col.get_first_card().id;
        // Simulate a stored/synced rule referencing a deleted preset.
        col.storage.set_config_entry(&crate::config::ConfigEntry {
            key: FSRS_PRESET_OVERLAY_CONFIG_KEY.into(),
            value: br#"{"rules":[{"search":"","preset_id":"addon:deleted"}]}"#.to_vec(),
            usn: Usn(0),
            mtime: TimestampSecs(0),
        })?;
        col.invalidate_fsrs_preset_overlay_for_config_key(FSRS_PRESET_OVERLAY_CONFIG_KEY);
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);

        col.storage.db.execute(
            r#"update cards set data='{"s":20,"d":6}' where id=?"#,
            [cid],
        )?;
        assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![cid]);
        let pending = col.storage.get_card(cid)?.unwrap();
        let error = col.repair_foreign_fsrs_memory_states().unwrap_err();
        assert!(matches!(error, AnkiError::InvalidInput { .. }));
        assert_eq!(col.storage.get_card(cid)?.unwrap(), pending);
        Ok(())
    }

    #[test]
    fn a_missing_home_deck_does_not_block_native_fsrs7_repair() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        let mut cards = Vec::new();
        for original_deck in [DeckId(0), DeckId(999)] {
            let note = NoteAdder::basic(&mut col).add(&mut col);
            let cid = col.storage.card_ids_of_notes(&[note.id])?[0];
            col.storage.db.execute(
                r#"update cards set odid=?, data='{"s":20,"d":6}' where id=?"#,
                (original_deck, cid),
            )?;
            cards.push(cid);
        }
        let orphan = col.storage.get_card(cards[1])?.unwrap();
        assert_eq!(col.foreign_fsrs_repair_candidates()?, vec![cards[0]]);
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
        assert!(col
            .storage
            .get_card(cards[0])?
            .unwrap()
            .memory_state
            .unwrap()
            .stability_fast
            .is_some());
        assert_eq!(col.storage.get_card(cards[1])?.unwrap(), orphan);
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_repair_leaves_older_models_untouched() -> Result<()> {
        for version in [FsrsVersion::Six, FsrsVersion::Five, FsrsVersion::Four] {
            let mut col = Collection::new();
            col.set_config_bool(BoolKey::Fsrs, true, false)?;
            col.update_default_deck_config(|config| config.fsrs_version = version as i32);
            NoteAdder::basic(&mut col).add(&mut col);
            let card = col.get_first_card();
            col.storage.db.execute(
                r#"update cards set data = '{"s":20.0,"d":6.0}' where id = ?"#,
                [card.id],
            )?;
            let original = col.storage.get_card(card.id)?.unwrap();

            assert!(col.foreign_fsrs_repair_candidates()?.is_empty());
            assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0, "{version:?}");

            assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
        }
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_repair_uses_the_overlay_model() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.update_default_deck_config(|config| config.fsrs_version = FsrsVersion::Six as i32);
        col.set_config(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            &FsrsPresetOverlay {
                presets: vec![AddonFsrsPreset {
                    id: "addon:test:seven".into(),
                    name: "FSRS7".into(),
                    fsrs_version: AddonFsrsVersion::Seven,
                    params: vec![],
                    desired_retention: 0.9,
                    historical_retention: 0.9,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                }],
                rules: vec![FsrsPresetRule {
                    search: "".into(),
                    preset_id: "addon:test:seven".into(),
                }],
                ..Default::default()
            },
        )?;
        NoteAdder::basic(&mut col).add(&mut col);
        let card = col.get_first_card();
        col.storage.db.execute(
            r#"update cards set data = '{"s":20.0,"s_int":20.0,"d":6.0}' where id = ?"#,
            [card.id],
        )?;

        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

        assert!(col
            .storage
            .get_card(card.id)?
            .unwrap()
            .memory_state
            .unwrap()
            .stability_fast
            .is_some());
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_repair_leaves_cards_untouched_when_fsrs_is_disabled() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, false, false)?;
        NoteAdder::basic(&mut col).add(&mut col);
        let card = col.get_first_card();
        col.storage.db.execute(
            r#"update cards set data = '{"s":20.0,"d":6.0}' where id = ?"#,
            [card.id],
        )?;
        let original = col.storage.get_card(card.id)?.unwrap();

        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 0);

        assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
        Ok(())
    }

    #[test]
    fn foreign_fsrs_state_with_revlog_is_rebuilt_from_history() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        NoteAdder::basic(&mut col).add(&mut col);
        let mut card = col.get_first_card();
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.interval = 30;
        col.storage.update_card(&card)?;
        let mut entry = revlog(RevlogReviewKind::Review, 10);
        entry.cid = card.id;
        entry.interval = 30;
        entry.ease_factor = 2500;
        col.storage.add_revlog_entry(&entry, false)?;
        let expected: FsrsMemoryState = col.compute_memory_state(card.id)?.state.unwrap().into();
        col.storage.db.execute(
            r#"update cards set data = '{"s":3.0,"d":8.0}' where id = ?"#,
            [card.id],
        )?;

        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);

        let repaired = col.storage.get_card(card.id)?.unwrap();
        let actual = repaired.memory_state.unwrap();
        assert!(
            (actual.stability - expected.stability).abs() < 1e-4,
            "actual {actual:?}, expected {expected:?}"
        );
        assert!((actual.stability_internal - expected.stability_internal).abs() < 1e-4);
        assert!((actual.stability_fast.unwrap() - expected.stability_fast.unwrap()).abs() < 1e-4);
        assert!((actual.difficulty - expected.difficulty).abs() < 1e-4);
        assert_eq!(
            repaired.last_review_time,
            Some(TimestampSecs(entry.id.0 / 1000))
        );
        col.storage.db.execute(
            r#"update cards set data = '{"s":-1,"d":8}' where id = ?"#,
            [card.id],
        )?;
        assert_eq!(col.repair_foreign_fsrs_memory_states()?, 1);
        assert_eq!(col.storage.get_card(card.id)?.unwrap(), repaired);
        Ok(())
    }

    #[test]
    fn fsrs6_comparison_reconstructs_saved_parameters_and_leaves_cards_unchanged() -> Result<()> {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        let mut card = col.get_first_card();
        card.ctype = CardType::Review;
        card.queue = CardQueue::Review;
        card.interval = 10;
        col.storage.update_card(&card)?;
        let mut entry = revlog(RevlogReviewKind::Learning, 10);
        entry.cid = card.id;
        entry.interval = 10;
        col.storage.add_revlog_entry(&entry, false)?;

        let (missing, count) = col.fsrs6_comparison_current_scores(&[card.id])?;
        assert!(missing.is_empty());
        assert_eq!(count, 1);

        let mut config = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        config.inner.fsrs_params_6 = fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec();
        col.add_or_update_deck_config(&mut config)?;
        let original = col.storage.get_card(card.id)?.unwrap();
        let (scores, count) = col.fsrs6_comparison_current_scores(&[card.id])?;
        assert_eq!(count, 0);
        assert_eq!(scores.len(), 1);
        assert_eq!(scores[0].0, card.id);
        assert!(scores[0].1 > 0.0 && scores[0].1 < 1.0);
        assert_eq!(col.storage.get_card(card.id)?.unwrap(), original);
        config.inner.fsrs_params_6[2] *= 2.0;
        col.add_or_update_deck_config(&mut config)?;
        let (updated, _) = col.fsrs6_comparison_current_scores(&[card.id])?;
        assert!(updated[0].1 > scores[0].1);
        Ok(())
    }

    #[test]
    fn fsrs_math_helpers_match_inference_fsrs7() -> Result<()> {
        let params = DEFAULT_PARAMETERS.to_vec();
        let stability = 14.2;
        let elapsed_days = 21.0;
        let desired_retention = 0.88;
        let target_retrievability = 0.9;

        let expected = FSRS::new(&params)?.current_retrievability(
            MemoryState {
                stability,
                difficulty: 5.0,
                stability_fast: stability,
            },
            elapsed_days,
        );
        let actual = fsrs_current_retrievability_for_params(&params, stability, elapsed_days)?;
        assert!((actual - expected).abs() < 1e-6);

        let fsrs = FSRS::new(&params)?;
        let s90_state = memory_state_from_sm2_with_params(&fsrs, &params, 2.5, stability, 0.9)?;
        let expected_interval = fsrs.next_interval_for_state(s90_state, desired_retention);
        let actual_interval = fsrs_next_interval_for_s90(&params, stability, desired_retention)?;
        assert!((actual_interval - expected_interval).abs() < 1e-6);

        let expected_interval_at_target = FSRS::new(&params)?.interval_at_retrievability(
            MemoryState {
                stability,
                difficulty: 5.0,
                stability_fast: stability,
            },
            target_retrievability,
        );
        let actual_interval_at_target =
            fsrs_interval_at_retrievability_for_params(&params, stability, target_retrievability)?;
        assert!((actual_interval_at_target - expected_interval_at_target).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs7_full_state_retrievability_preserves_fast_stability_and_difficulty() -> Result<()> {
        let params = DEFAULT_PARAMETERS.to_vec();
        let elapsed_days = 20.0;
        let first = FsrsMemoryState {
            stability: 10.0,
            stability_internal: 10.0,
            stability_fast: Some(5.0),
            difficulty: 5.0,
        };
        let second = FsrsMemoryState {
            stability_fast: Some(20.0),
            ..first
        };
        let third = FsrsMemoryState {
            difficulty: 8.0,
            ..first
        };

        let fsrs = FSRS::new(&params)?;
        let expected = fsrs.current_retrievability(first.into(), elapsed_days);
        let actual = fsrs_current_retrievability_for_state(&params, first, elapsed_days)?;
        assert!((actual - expected).abs() < 1e-6);
        assert_ne!(
            actual,
            fsrs_current_retrievability_for_state(&params, second, elapsed_days)?
        );
        assert_ne!(
            actual,
            fsrs_current_retrievability_for_state(&params, third, elapsed_days)?
        );

        let relative_overdueness =
            fsrs_relative_overdueness_for_state(&params, first, elapsed_days, 0.9)?;
        let expected_target_interval = fsrs.interval_at_retrievability(first.into(), 0.9);
        assert!((relative_overdueness + elapsed_days / expected_target_interval).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_math_helpers_match_inference_fsrs6() -> Result<()> {
        let params = DEFAULT_PARAMETERS[0..21].to_vec();
        let stability = 9.5;
        let elapsed_days = 12.0;
        let desired_retention = 0.9;
        let target_retrievability = 0.9;

        let expected = FSRS::new(&params)?.current_retrievability(
            MemoryState {
                stability,
                difficulty: 5.0,
                stability_fast: stability,
            },
            elapsed_days,
        );
        let actual = fsrs_current_retrievability_for_params(&params, stability, elapsed_days)?;
        assert!((actual - expected).abs() < 1e-6);

        let expected_interval =
            FSRS::new(&params)?.next_interval(Some(stability), desired_retention, 0);
        let actual_interval = fsrs_next_interval_for_s90(&params, stability, desired_retention)?;
        assert!((actual_interval - expected_interval).abs() < 1e-6);

        let expected_interval_at_target = FSRS::new(&params)?.interval_at_retrievability(
            MemoryState {
                stability,
                difficulty: 5.0,
                stability_fast: stability,
            },
            target_retrievability,
        );
        let actual_interval_at_target =
            fsrs_interval_at_retrievability_for_params(&params, stability, target_retrievability)?;
        assert!((actual_interval_at_target - expected_interval_at_target).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_batch_matches_singular_calls() -> Result<()> {
        let mut col = Collection::new();
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note1 = nt.new_note();
        let mut note2 = nt.new_note();
        col.add_note(&mut note1, DeckId(1))?;
        col.add_note(&mut note2, DeckId(1))?;

        let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
        card_ids.sort();
        let target_retrievability = 0.9;
        let cards = vec![(card_ids[0], 12.0), (card_ids[1], 42.0)];

        let batch = col.fsrs_interval_at_retrievability_for_cards(&cards, target_retrievability)?;
        let singular_1 =
            col.fsrs_interval_at_retrievability_for_card(card_ids[0], 12.0, target_retrievability)?;
        let singular_2 =
            col.fsrs_interval_at_retrievability_for_card(card_ids[1], 42.0, target_retrievability)?;

        assert_eq!(batch.len(), 2);
        assert!((batch[0] - singular_1).abs() < 1e-6);
        assert!((batch[1] - singular_2).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_batch_uses_overlay_presets() -> Result<()> {
        let mut col = Collection::new();
        let deck_params = DEFAULT_PARAMETERS.to_vec();
        set_selected_fsrs_params_for_deck(
            &mut col,
            DeckId(1),
            FsrsVersion::Seven,
            deck_params.clone(),
        )?;
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut tagged_note = nt.new_note();
        let mut fallback_note = nt.new_note();
        col.add_note(&mut tagged_note, DeckId(1))?;
        col.add_note(&mut fallback_note, DeckId(1))?;
        col.add_tags_to_notes(&[tagged_note.id], "medical")?;

        let addon_params = vec![1.0; 21];
        col.set_config(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            &FsrsPresetOverlay {
                presets: vec![AddonFsrsPreset {
                    id: "addon:test:medical".into(),
                    name: "Medical".into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: addon_params.clone(),
                    desired_retention: 0.81,
                    historical_retention: 0.71,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                }],
                rules: vec![crate::scheduler::fsrs::preset::FsrsPresetRule {
                    search: "tag:medical".into(),
                    preset_id: "addon:test:medical".into(),
                }],
                simulator_rules: Vec::new(),
            },
        )?;

        let cids = col.search_cards("", SortMode::NoOrder)?;
        let cards = col.all_cards_for_ids(&cids, false)?;
        let tagged_card = cards
            .iter()
            .find(|card| card.note_id == tagged_note.id)
            .or_not_found(tagged_note.id)?;
        let fallback_card = cards
            .iter()
            .find(|card| card.note_id == fallback_note.id)
            .or_not_found(fallback_note.id)?;
        let target_retrievability = 0.9;

        let intervals = col.fsrs_interval_at_retrievability_for_cards(
            &[(tagged_card.id, 12.0), (fallback_card.id, 24.0)],
            target_retrievability,
        )?;
        let expected_tagged =
            fsrs_interval_at_retrievability_for_params(&addon_params, 12.0, target_retrievability)?;
        let expected_fallback =
            fsrs_interval_at_retrievability_for_params(&deck_params, 24.0, target_retrievability)?;

        assert_eq!(intervals.len(), 2);
        assert!((intervals[0] - expected_tagged).abs() < 1e-6);
        assert!((intervals[1] - expected_fallback).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_variable_batch_uses_item_targets() -> Result<()> {
        let mut col = Collection::new();
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note1 = nt.new_note();
        let mut note2 = nt.new_note();
        col.add_note(&mut note1, DeckId(1))?;
        col.add_note(&mut note2, DeckId(1))?;

        let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
        card_ids.sort();
        let cards = vec![(card_ids[0], 12.0, 0.9), (card_ids[1], 12.0, 0.8)];

        let intervals = col.fsrs_interval_at_retrievability_for_card_targets(&cards)?;
        let singular_1 = col.fsrs_interval_at_retrievability_for_card(card_ids[0], 12.0, 0.9)?;
        let singular_2 = col.fsrs_interval_at_retrievability_for_card(card_ids[1], 12.0, 0.8)?;

        assert_eq!(intervals.len(), 2);
        assert!((intervals[0] - singular_1).abs() < 1e-6);
        assert!((intervals[1] - singular_2).abs() < 1e-6);
        require!(
            intervals[0] != intervals[1],
            "test requires distinct targets"
        );
        Ok(())
    }

    #[test]
    fn fsrs_desired_retention_for_intervals_matches_dynamic_scheduling_states() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.update_default_deck_config(|config| {
            config.fsrs_version = FsrsVersion::Seven as i32;
            config.fsrs_params_7 = DEFAULT_PARAMETERS.to_vec();
            config.desired_retention = 0.9;
            config.fsrs_dynamic_desired_retention_enabled = true;
            config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
            config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
            config.fsrs_dynamic_desired_retention_avg_drs = vec![0.9, 0.8];
            config.fsrs_dynamic_desired_retention_min = 0.75;
            config.fsrs_dynamic_desired_retention_max = 0.95;
        });
        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note = nt.new_note();
        col.add_note(&mut note, DeckId(1))?;
        let card_id = make_review_card(&mut col, note.id, 10.0)?;

        let batch = col.fsrs_desired_retention_for_intervals(&[(card_id, 0.9)])?;
        let states =
            col.get_scheduling_states_with_desired_retention_override(card_id, Some(0.9))?;
        let states_dynamic_retentions = states.dynamic_desired_retentions.unwrap();

        assert_eq!(batch.len(), 1);
        assert!(batch[0].dynamic_desired_retention_enabled);
        assert_eq!(
            batch[0].dynamic_desired_retentions.unwrap(),
            states_dynamic_retentions
        );
        assert!(
            (batch[0].interval_target_desired_retention - states_dynamic_retentions[2]).abs()
                < 1e-6
        );
        Ok(())
    }

    #[test]
    fn fsrs_desired_retention_for_intervals_uses_overlay_presets() -> Result<()> {
        let mut col = Collection::new();
        col.set_config_bool(BoolKey::Fsrs, true, false)?;
        col.update_default_deck_config(|config| {
            config.fsrs_version = FsrsVersion::Seven as i32;
            config.fsrs_params_7 = DEFAULT_PARAMETERS.to_vec();
            config.desired_retention = 0.65;
        });
        col.set_config(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            &FsrsPresetOverlay {
                presets: vec![AddonFsrsPreset {
                    id: "addon:test:medical".into(),
                    name: "Medical".into(),
                    fsrs_version: AddonFsrsVersion::Seven,
                    params: DEFAULT_PARAMETERS.to_vec(),
                    desired_retention: 0.9,
                    historical_retention: 0.9,
                    ignore_revlogs_before_date: String::new(),
                    fsrs_dynamic_desired_retention_enabled: true,
                    fsrs_dynamic_desired_retention_params: vec![0.0; 15],
                    fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
                    fsrs_dynamic_desired_retention_avg_drs: vec![0.9, 0.8],
                    fsrs_dynamic_desired_retention_min: 0.75,
                    fsrs_dynamic_desired_retention_max: 0.95,
                    ..Default::default()
                }],
                rules: vec![FsrsPresetRule {
                    search: "tag:medical".into(),
                    preset_id: "addon:test:medical".into(),
                }],
                simulator_rules: Vec::new(),
            },
        )?;

        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut tagged_note = nt.new_note();
        let mut fallback_note = nt.new_note();
        col.add_note(&mut tagged_note, DeckId(1))?;
        col.add_note(&mut fallback_note, DeckId(1))?;
        col.add_tags_to_notes(&[tagged_note.id], "medical")?;
        let tagged_card_id = make_review_card(&mut col, tagged_note.id, 10.0)?;
        let fallback_card_id = make_review_card(&mut col, fallback_note.id, 20.0)?;

        let batch = col.fsrs_desired_retention_for_intervals(&[
            (tagged_card_id, 0.9),
            (fallback_card_id, 0.9),
        ])?;
        let tagged_states =
            col.get_scheduling_states_with_desired_retention_override(tagged_card_id, Some(0.9))?;
        let tagged_dynamic_retentions = tagged_states.dynamic_desired_retentions.unwrap();

        assert_eq!(batch.len(), 2);
        assert!(batch[0].dynamic_desired_retention_enabled);
        assert_eq!(
            batch[0].dynamic_desired_retentions.unwrap(),
            tagged_dynamic_retentions
        );
        assert!(
            (batch[0].interval_target_desired_retention - tagged_dynamic_retentions[2]).abs()
                < 1e-6
        );
        assert!(!batch[1].dynamic_desired_retention_enabled);
        assert!(batch[1].dynamic_desired_retentions.is_none());
        assert!((batch[1].interval_target_desired_retention - 0.9).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_by_config_batch_uses_fsrs7_config() -> Result<()> {
        let mut col = Collection::new();
        let params_7 = DEFAULT_PARAMETERS.to_vec();
        let config_id = set_selected_fsrs_params_for_deck(
            &mut col,
            DeckId(1),
            FsrsVersion::Seven,
            params_7.clone(),
        )?;
        let target_retrievability = 0.9;
        let stability = 17.3;

        let actual = col.fsrs_interval_at_retrievability_for_configs(
            &[(config_id, stability)],
            target_retrievability,
        )?[0];
        let expected = fsrs_interval_at_retrievability_for_params(
            &params_7,
            stability,
            target_retrievability,
        )?;
        assert!((actual - expected).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_by_config_batch_uses_fsrs6_config() -> Result<()> {
        let mut col = Collection::new();
        let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
        let config_id = set_selected_fsrs_params_for_deck(
            &mut col,
            DeckId(1),
            FsrsVersion::Six,
            params_6.clone(),
        )?;
        let target_retrievability = 0.9;
        let stability = 11.2;

        let actual = col.fsrs_interval_at_retrievability_for_configs(
            &[(config_id, stability)],
            target_retrievability,
        )?[0];
        let expected = fsrs_interval_at_retrievability_for_params(
            &params_6,
            stability,
            target_retrievability,
        )?;
        assert!((actual - expected).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_by_config_batch_supports_mixed_configs() -> Result<()> {
        let mut col = Collection::new();
        let params_7 = DEFAULT_PARAMETERS.to_vec();
        let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
        let config_1 = set_selected_fsrs_params_for_deck(
            &mut col,
            DeckId(1),
            FsrsVersion::Seven,
            params_7.clone(),
        )?;
        let second_deck = col.get_or_create_normal_deck("second-config-batch")?;
        let config_2 = assign_new_fsrs_config_to_deck(
            &mut col,
            second_deck.id,
            FsrsVersion::Six,
            params_6.clone(),
        )?;
        require!(config_1 != config_2, "test requires different config ids");

        let target_retrievability = 0.9;
        let actual = col.fsrs_interval_at_retrievability_for_configs(
            &[(config_1, 20.0), (config_2, 20.0)],
            target_retrievability,
        )?;
        let expected_1 =
            fsrs_interval_at_retrievability_for_params(&params_7, 20.0, target_retrievability)?;
        let expected_2 =
            fsrs_interval_at_retrievability_for_params(&params_6, 20.0, target_retrievability)?;
        assert_eq!(actual.len(), 2);
        assert!((actual[0] - expected_1).abs() < 1e-6);
        assert!((actual[1] - expected_2).abs() < 1e-6);
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_by_config_batch_preserves_order_with_duplicates(
    ) -> Result<()> {
        let mut col = Collection::new();
        let params_7 = DEFAULT_PARAMETERS.to_vec();
        let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
        let config_1 = set_selected_fsrs_params_for_deck(
            &mut col,
            DeckId(1),
            FsrsVersion::Seven,
            params_7.clone(),
        )?;
        let second_deck = col.get_or_create_normal_deck("second-config-duplicates")?;
        let config_2 = assign_new_fsrs_config_to_deck(
            &mut col,
            second_deck.id,
            FsrsVersion::Six,
            params_6.clone(),
        )?;
        let target_retrievability = 0.9;
        let request = vec![
            (config_2, 8.0),
            (config_1, 12.0),
            (config_2, 21.0),
            (config_1, 12.0),
        ];
        let actual =
            col.fsrs_interval_at_retrievability_for_configs(&request, target_retrievability)?;
        let expected = vec![
            fsrs_interval_at_retrievability_for_params(&params_6, 8.0, target_retrievability)?,
            fsrs_interval_at_retrievability_for_params(&params_7, 12.0, target_retrievability)?,
            fsrs_interval_at_retrievability_for_params(&params_6, 21.0, target_retrievability)?,
            fsrs_interval_at_retrievability_for_params(&params_7, 12.0, target_retrievability)?,
        ];
        assert_eq!(actual.len(), expected.len());
        for (a, e) in actual.into_iter().zip(expected) {
            assert!((a - e).abs() < 1e-6);
        }
        Ok(())
    }

    #[test]
    fn fsrs_interval_at_retrievability_by_config_batch_matches_card_helper() -> Result<()> {
        let mut col = Collection::new();
        let params_7 = DEFAULT_PARAMETERS.to_vec();
        let params_6 = DEFAULT_PARAMETERS[0..21].to_vec();
        let config_1 =
            set_selected_fsrs_params_for_deck(&mut col, DeckId(1), FsrsVersion::Seven, params_7)?;
        let second_deck = col.get_or_create_normal_deck("second-config-parity")?;
        let config_2 =
            assign_new_fsrs_config_to_deck(&mut col, second_deck.id, FsrsVersion::Six, params_6)?;

        let nt = col.get_notetype_by_name("Basic")?.unwrap();
        let mut note1 = nt.new_note();
        let mut note2 = nt.new_note();
        col.add_note(&mut note1, DeckId(1))?;
        col.add_note(&mut note2, second_deck.id)?;
        let mut card_ids = col.search_cards("", SortMode::NoOrder)?;
        card_ids.sort();
        let card_1 = card_ids[0];
        let card_2 = card_ids[1];

        let target_retrievability = 0.9;
        let stability_1 = 16.0;
        let stability_2 = 24.0;
        let by_config = col.fsrs_interval_at_retrievability_for_configs(
            &[(config_1, stability_1), (config_2, stability_2)],
            target_retrievability,
        )?;
        let by_card_1 = col.fsrs_interval_at_retrievability_for_card(
            card_1,
            stability_1,
            target_retrievability,
        )?;
        let by_card_2 = col.fsrs_interval_at_retrievability_for_card(
            card_2,
            stability_2,
            target_retrievability,
        )?;
        assert_eq!(by_config.len(), 2);
        assert!((by_config[0] - by_card_1).abs() < 1e-6);
        assert!((by_config[1] - by_card_2).abs() < 1e-6);
        Ok(())
    }

    mod update_memory_state {
        use anki_proto::scheduler::bury_or_suspend_cards_request::Mode;

        use super::*;

        fn update_memory_state_for_card(
            col: &mut Collection,
            card_id: CardId,
            req: Option<UpdateMemoryStateRequest>,
        ) -> Result<()> {
            let entry = UpdateMemoryStateEntry {
                req,
                search: Node::Search(SearchNode::CardIds(card_id.to_string())),
                ignore_before: TimestampMillis(0),
                preset_name: "Default".to_string(),
                current_preset: 1,
                total_presets: 1,
            };
            col.transact(Op::UpdateDeckConfig, |col| {
                col.update_memory_state(vec![entry]).unwrap();
                Ok(())
            })
            .unwrap();
            Ok(())
        }

        #[test]
        fn parallel_batches_preserve_states_callbacks_and_undo() -> Result<()> {
            use fsrs::FSRSReview;

            for params in [
                fsrs::FSRS6_DEFAULT_PARAMETERS.as_slice(),
                DEFAULT_PARAMETERS.as_slice(),
            ] {
                let mut col = Collection::new();
                let fsrs = FSRS::new(params)?;
                let mut items = Vec::new();
                let mut originals = HashMap::new();
                for i in 0..2005 {
                    let mut card = Card {
                        due: i,
                        ..Default::default()
                    };
                    col.storage.add_card(&mut card)?;
                    originals.insert(card.id, card.clone());
                    let item = FSRSItem {
                        reviews: (0..1 + i % 11)
                            .map(|review| FSRSReview {
                                rating: 1 + (review % 4) as u32,
                                delta_t: if review == 0 { 0.0 } else { review as f32 },
                            })
                            .collect(),
                    };
                    let starting_state = (i % 2 == 0).then_some(MemoryState {
                        stability: 5.0,
                        difficulty: 4.0,
                        stability_fast: 5.0,
                    });
                    items.push((
                        card.id,
                        FsrsItemForMemoryState {
                            item,
                            starting_state,
                            filtered_revlogs: Vec::new(),
                        },
                    ));
                }
                // The serial baseline uses the same sorted 1000-card batches.
                let mut ordered_items = items.clone();
                let mut order =
                    permutation::sort_unstable_by_key(&items, |(_, item)| item.item.reviews.len());
                order.apply_slice_in_place(&mut ordered_items);
                let mut expected = HashMap::new();
                for batch in ordered_items.chunks(1000) {
                    let states = fsrs.memory_state_batch(
                        batch.iter().map(|(_, item)| item.item.clone()).collect(),
                        batch.iter().map(|(_, item)| item.starting_state).collect(),
                    )?;
                    for ((cid, _), state) in batch.iter().zip(states) {
                        // Compare the exact persisted state, including the
                        // existing card-data precision limits.
                        let mut card = originals[cid].clone();
                        card.memory_state = Some(fsrs_memory_state_for_fsrs(&fsrs, state));
                        col.storage.update_card(&card)?;
                        expected.insert(
                            *cid,
                            col.storage.get_card(*cid)?.unwrap().memory_state.unwrap(),
                        );
                        col.storage.update_card(&originals[cid])?;
                    }
                }
                let expected_order: Vec<_> = ordered_items.iter().map(|(cid, _)| *cid).collect();
                let mut callback_order = Vec::new();
                let mut progress = 0;
                col.transact(Op::UpdateDeckConfig, |col| {
                    col.update_memory_state_for_cards_with_items(
                        items,
                        &fsrs,
                        |card| card.desired_retention = Some(0.91),
                        |card, _, _| {
                            callback_order.push(card.id);
                            Ok(())
                        },
                        Usn(0),
                        || {
                            progress += 1;
                            Ok(())
                        },
                    )
                })?;
                assert_eq!(callback_order, expected_order);
                assert_eq!(progress, expected.len());
                for (cid, state) in &expected {
                    let card = col.storage.get_card(*cid)?.unwrap();
                    assert_eq!(card.memory_state, Some(*state));
                    assert_eq!(card.due, originals[cid].due);
                }
                col.undo()?;
                for cid in expected.keys() {
                    let card = col.storage.get_card(*cid)?.unwrap();
                    assert_eq!(card.memory_state, None);
                    assert_eq!(card.desired_retention, None);
                }
                col.redo()?;
                for (cid, state) in &expected {
                    assert_eq!(
                        col.storage.get_card(*cid)?.unwrap().memory_state,
                        Some(*state)
                    );
                }
                // An interrupted update must roll back earlier batches too.
                let mut updates = 0;
                let result = col.transact(Op::UpdateDeckConfig, |col| {
                    col.update_memory_state_for_cards_with_items(
                        ordered_items,
                        &fsrs,
                        |card| card.desired_retention = Some(0.5),
                        |_, _, _| Ok(()),
                        Usn(0),
                        || {
                            updates += 1;
                            if updates == 1001 {
                                Err(AnkiError::Interrupted)
                            } else {
                                Ok(())
                            }
                        },
                    )
                });
                assert!(matches!(result, Err(AnkiError::Interrupted)));
                for (cid, state) in &expected {
                    let card = col.storage.get_card(*cid)?.unwrap();
                    assert_eq!(card.memory_state, Some(*state));
                    assert_eq!(card.desired_retention, Some(0.91));
                }
            }
            Ok(())
        }

        #[test]
        fn no_req_clears_fsrs_data() -> Result<()> {
            let mut col = Collection::new();
            let nt = col.get_notetype_by_name("Basic")?.unwrap();
            let mut note1 = nt.new_note();
            col.add_note(&mut note1, DeckId(1))?;
            let mut card = col
                .storage
                .all_cards_of_note(note1.id)?
                .into_iter()
                .next()
                .unwrap();
            let card_id = card.id;
            // Make the card not new
            card.ctype = CardType::Review;
            card.interval = 1;
            // Set FSRS parameters
            card.memory_state = Some(FsrsMemoryState {
                stability: 1.0,
                stability_internal: 1.0,
                stability_fast: None,
                difficulty: 1.0,
            });
            card.desired_retention = Some(0.123);
            card.decay = Some(0.456);

            col.storage.update_card(&card)?;

            // Add a revlog entry so the card is found within update_memory_state
            let mut rev = revlog(RevlogReviewKind::Review, 1);
            rev.cid = card_id;
            col.storage.add_revlog_entry(&rev, false)?;

            update_memory_state_for_card(&mut col, card_id, None)?;

            let card = col.storage.get_card(card_id)?.unwrap();
            assert_eq!(card.memory_state, None);
            assert_eq!(card.desired_retention, None);
            assert_eq!(card.decay, None);

            Ok(())
        }

        #[test]
        fn suspended_card_not_rescheduled() -> Result<()> {
            let mut col = Collection::new();
            let nt = col.get_notetype_by_name("Basic")?.unwrap();
            let mut note1 = nt.new_note();
            col.add_note(&mut note1, DeckId(1))?;
            let card = col
                .storage
                .all_cards_of_note(note1.id)?
                .into_iter()
                .next()
                .unwrap();

            let card_id = card.id;
            col.grade_now(anki_proto::scheduler::GradeNowRequest {
                card_ids: vec![card_id.into()],
                rating: anki_proto::scheduler::card_answer::Rating::Easy as i32,
                card_options: vec![],
            })?;

            let req = Some(UpdateMemoryStateRequest {
                params: vec![],
                preset_desired_retention: 0.9,
                historical_retention: 0.9,
                max_interval: 365,
                review_fuzz_config: ReviewFuzzConfig::default(),
                reschedule: true,
                deck_desired_retention: HashMap::new(),
            });

            update_memory_state_for_card(&mut col, card_id, req.clone())?;

            let mut card = col.storage.get_card(card_id)?.unwrap();
            card.interval = 910;
            card.due = 910;
            col.storage.update_card(&card)?;

            assert_eq!(card.queue, CardQueue::Review);
            assert_eq!(card.ctype, CardType::Review);
            assert!(card.memory_state.is_some());

            update_memory_state_for_card(&mut col, card_id, req.clone())?;
            let mut before_card = col.storage.get_card(card_id)?.unwrap();

            assert_ne!(before_card.interval, 910);
            assert_ne!(before_card.due, 910);

            before_card.interval = 909;
            before_card.due = 909;
            before_card.clear_fsrs_data();
            col.storage.update_card(&before_card)?;
            // One revlog entry for the initial grade, and one for the two reschedules
            assert_eq!(col.get_review_logs(card_id)?.entries.len(), 3);

            col.bury_or_suspend_cards(&[card_id], Mode::Suspend)?;

            update_memory_state_for_card(&mut col, card_id, req)?;

            let suspend_updated_card = col.storage.get_card(card_id)?.unwrap();
            assert_eq!(suspend_updated_card.queue, CardQueue::Suspended);
            assert_eq!(suspend_updated_card.interval, before_card.interval);
            assert_eq!(suspend_updated_card.due, before_card.due);
            assert!(suspend_updated_card.memory_state.is_some());

            // Suspended card does not get an extra review log
            assert_eq!(col.get_review_logs(card_id)?.entries.len(), 3);

            Ok(())
        }
    }

    fn synced_info(revlogs: &[RevlogEntry]) -> SyncedRevlogInfo {
        let mut info = synced_revlog_info(revlogs);
        assert_eq!(info.len(), 1);
        info.remove(&CardId(0)).unwrap()
    }

    #[test]
    fn newest_rating_review_sets_synced_schedule() {
        let older = RevlogEntry {
            interval: 4,
            ..revlog(RevlogReviewKind::Review, 10)
        };
        let newest = RevlogEntry {
            interval: 9,
            ..revlog(RevlogReviewKind::Review, 2)
        };

        assert_eq!(
            synced_info(&[older, newest.clone()]).review_schedule,
            Some(ReviewSchedule {
                reviewed_at: newest.id.as_secs(),
                interval: 9,
            })
        );
    }

    #[test]
    fn learning_answer_leaves_no_synced_schedule() {
        let review = revlog(RevlogReviewKind::Review, 10);
        let relearning_step = RevlogEntry {
            interval: -600,
            ..revlog(RevlogReviewKind::Relearning, 2)
        };

        assert_eq!(
            synced_info(&[review, relearning_step]).review_schedule,
            None
        );
    }

    #[test]
    fn set_due_date_after_review_leaves_no_synced_schedule() {
        let review = revlog(RevlogReviewKind::Review, 10);
        let set_due_date = RevlogEntry {
            ease_factor: 2500,
            ..revlog(RevlogReviewKind::Manual, 2)
        };

        let info = synced_info(&[review, set_due_date]);

        assert_eq!(info.review_schedule, None);
        assert!(!info.ends_in_reset);
    }

    #[test]
    fn history_ending_in_reset_is_detected() {
        let review = revlog(RevlogReviewKind::Review, 10);
        let reset = revlog(RevlogReviewKind::Manual, 5);
        let set_due_date = RevlogEntry {
            ease_factor: 2500,
            ..revlog(RevlogReviewKind::Manual, 2)
        };

        assert!(synced_info(&[review.clone(), reset.clone()]).ends_in_reset);
        // A set due date does not undo the reset.
        assert!(synced_info(&[review.clone(), reset.clone(), set_due_date]).ends_in_reset);
        // A review after the reset does.
        let later_review = revlog(RevlogReviewKind::Learning, 1);
        assert!(!synced_info(&[review, reset, later_review]).ends_in_reset);
    }

    const REVIEWED_AT: TimestampSecs = TimestampSecs(1_000_000);
    const SCHEDULE: ReviewSchedule = ReviewSchedule {
        reviewed_at: REVIEWED_AT,
        interval: 9,
    };

    #[test]
    fn new_review_reschedules_reconciled_card() {
        assert!(should_reschedule_reconciled_card(
            true,
            Some(REVIEWED_AT),
            Some(&SCHEDULE)
        ));
        assert!(should_reschedule_reconciled_card(
            true,
            None,
            Some(&SCHEDULE)
        ));
    }

    #[test]
    fn winning_row_older_than_newest_review_reschedules_reconciled_card() {
        assert!(should_reschedule_reconciled_card(
            false,
            Some(TimestampSecs(REVIEWED_AT.0 - 1)),
            Some(&SCHEDULE)
        ));
    }

    #[test]
    fn winning_row_with_newest_review_keeps_schedule() {
        assert!(!should_reschedule_reconciled_card(
            false,
            Some(REVIEWED_AT),
            Some(&SCHEDULE)
        ));
    }

    #[test]
    fn winning_row_without_last_review_time_keeps_schedule() {
        assert!(!should_reschedule_reconciled_card(
            false,
            None,
            Some(&SCHEDULE)
        ));
    }

    #[test]
    fn missing_review_schedule_keeps_schedule() {
        assert!(!should_reschedule_reconciled_card(true, None, None));
        assert!(!should_reschedule_reconciled_card(
            false,
            Some(TimestampSecs(REVIEWED_AT.0 - 1)),
            None
        ));
    }
}
