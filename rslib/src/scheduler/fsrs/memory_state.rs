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
mod tests;
