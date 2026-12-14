// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
use std::collections::HashMap;
use std::collections::HashSet;
use std::sync::Arc;
use std::sync::Mutex;
use std::time::Instant;

use anki_proto::deck_config::deck_config::config::ReviewCardOrder;
use anki_proto::scheduler::SimulateFsrsPresetWorkload;
use anki_proto::scheduler::SimulateFsrsReviewRequest;
use anki_proto::scheduler::SimulateFsrsReviewResponse;
use anki_proto::scheduler::SimulateFsrsWorkloadResponse;
use fsrs::simulate;
use fsrs::simulate_summary;
use fsrs::simulate_summary_with_card_update_and_event_fn;
use fsrs::simulate_summary_with_card_update_fn;
use fsrs::simulate_with_card_update_fn;
use fsrs::CostAdrPolicy;
use fsrs::SimulationEvent;
use fsrs::SimulatorCardUpdateFn;
use fsrs::SimulatorCardUpdatePhase;
use fsrs::SimulatorConfig;
use fsrs::SimulatorEventFn;
use fsrs::DEFAULT_PARAMETERS;
use fsrs::FSRS;
use itertools::Itertools;
use rayon::prelude::*;

use super::legacy_fsrs_params;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::prelude::*;
use crate::scheduler::fsrs::dynamic_desired_retention::DynamicDesiredRetention;
use crate::scheduler::fsrs::dynamic_desired_retention::DynamicDesiredRetentionFields;
use crate::scheduler::fsrs::memory_state::memory_state_from_sm2_with_params;
use crate::scheduler::fsrs::preset::FsrsPreset;
use crate::scheduler::fsrs::preset::FsrsPresetId;
use crate::scheduler::fsrs::preset::FsrsPresetSimulatorRule;
use crate::scheduler::fsrs::review_time_model::build_help_me_decide_review_time_model_from_revlogs;
use crate::scheduler::fsrs::review_time_model::install_review_time_cost_fn;
use crate::scheduler::fsrs::review_time_model::HelpMeDecideReviewTimeModel;
use crate::scheduler::fsrs::review_time_model::R_BUCKET_COUNT;
use crate::scheduler::fsrs::review_time_model::S_BUCKET_COUNT_FOR_UI;
use crate::scheduler::rwkv::relative_overdueness;
use crate::scheduler::states::fuzz::ReviewFuzzConfig;
use crate::scheduler::states::load_balancer::parse_easy_days_percentages;
use crate::search::SortMode;

const WORKLOAD_MIN_DR: u32 = 30;
const WORKLOAD_MAX_DR: u32 = 99;

fn create_review_priority_fn(
    review_order: ReviewCardOrder,
    _deck_size: usize,
) -> Option<fsrs::ReviewPriorityFn> {
    match review_order {
        ReviewCardOrder::Day | ReviewCardOrder::DayThenDeck | ReviewCardOrder::DeckThenDay => {
            Some(fsrs::ReviewPriorityFn::new(|card| {
                stable_card_hash(card.id)
            }))
        }
        ReviewCardOrder::IntervalsAscending => Some(fsrs::ReviewPriorityFn::new(|card| {
            scaled_i32(card.interval, 100.0)
        })),
        ReviewCardOrder::IntervalsDescending => Some(fsrs::ReviewPriorityFn::new(|card| {
            -scaled_i32(card.interval, 100.0)
        })),
        ReviewCardOrder::EaseAscending => Some(fsrs::ReviewPriorityFn::new(|card| {
            -scaled_i32(card.difficulty, 100.0)
        })),
        ReviewCardOrder::EaseDescending => Some(fsrs::ReviewPriorityFn::new(|card| {
            scaled_i32(card.difficulty, 100.0)
        })),
        ReviewCardOrder::RetrievabilityAscending => Some(fsrs::ReviewPriorityFn::new(|card| {
            scaled_i32(card.retrievability(), 1000.0)
        })),
        ReviewCardOrder::RetrievabilityDescending => Some(fsrs::ReviewPriorityFn::new(|card| {
            -scaled_i32(card.retrievability(), 1000.0)
        })),
        ReviewCardOrder::RelativeOverdueness => Some(fsrs::ReviewPriorityFn::new(|card| {
            scaled_i32(
                relative_overdueness(card.retrievability(), card.desired_retention),
                1000.0,
            )
        })),
        ReviewCardOrder::Random => Some(fsrs::ReviewPriorityFn::new(|card| {
            stable_card_hash(card.id)
        })),
        ReviewCardOrder::Added => Some(fsrs::ReviewPriorityFn::new(|card| {
            card.id.clamp(i32::MIN as i64, i32::MAX as i64) as i32
        })),
        ReviewCardOrder::ReverseAdded => Some(fsrs::ReviewPriorityFn::new(|card| {
            -(card.id.clamp(i32::MIN as i64, i32::MAX as i64) as i32)
        })),
    }
}

fn scaled_i32(value: f32, scale: f32) -> i32 {
    if value.is_finite() {
        (value * scale)
            .round()
            .clamp(i32::MIN as f32, i32::MAX as f32) as i32
    } else {
        0
    }
}

fn stable_card_hash(id: i64) -> i32 {
    let mut value = id as u64;
    value ^= value >> 33;
    value = value.wrapping_mul(0xff51afd7ed558ccd);
    value ^= value >> 33;
    value = value.wrapping_mul(0xc4ceb9fe1a85ec53);
    value ^= value >> 33;
    (value >> 32) as i32
}

pub(crate) fn is_included_card(c: &Card) -> bool {
    c.queue != CardQueue::Suspended
        && c.queue != CardQueue::PreviewRepeat
        && c.ctype != CardType::New
}

fn help_me_decide_timing_line(
    total_elapsed_ms: u128,
    review_time_model_elapsed_ms: u128,
    workload_sweep_elapsed_ms: u128,
) -> String {
    format!(
        "[help-me-decide timing] total={}ms review_time_model={}ms workload_sweep={}ms",
        total_elapsed_ms, review_time_model_elapsed_ms, workload_sweep_elapsed_ms
    )
}

#[derive(Clone)]
struct SimulationDynamicDesiredRetention {
    dynamic_desired_retention: DynamicDesiredRetention,
    policy: CostAdrPolicy,
}

#[derive(Clone)]
struct SimulationPreset {
    name: String,
    parameters: Option<Arc<Vec<f32>>>,
    dynamic_desired_retention: Option<SimulationDynamicDesiredRetention>,
}

#[derive(Clone)]
struct SimulationPresetForTarget {
    name: String,
    parameters: Option<Arc<Vec<f32>>>,
    dynamic_desired_retention: Option<SimulationDynamicDesiredRetentionForTarget>,
}

#[derive(Clone)]
struct SimulationDynamicDesiredRetentionForTarget {
    policy: CostAdrPolicy,
    cost_weight: f32,
}

#[derive(Clone)]
struct SimulationPresetRoute {
    card_ids: Option<HashSet<i64>>,
    min_reps: Option<u32>,
    max_reps: Option<u32>,
    min_interval_days: Option<f32>,
    max_interval_days: Option<f32>,
    preset: SimulationPreset,
}

struct SimulationPresetRouter {
    fallback: SimulationPreset,
    presets_by_card: HashMap<i64, SimulationPreset>,
    routes: Vec<SimulationPresetRoute>,
}

fn simulation_dynamic_desired_retention(
    req: &SimulateFsrsReviewRequest,
) -> Result<Option<SimulationDynamicDesiredRetention>> {
    if !req.simulate_dynamic_desired_retention {
        return Ok(None);
    }
    if req.fsrs_dynamic_desired_retention_params.is_empty() {
        return Ok(None);
    }

    let dynamic_desired_retention =
        DynamicDesiredRetention::from_fields(DynamicDesiredRetentionFields {
            policy_params: req.fsrs_dynamic_desired_retention_params.clone(),
            calibration_weights: req.fsrs_dynamic_desired_retention_weights.clone(),
            calibration_avg_drs: req.fsrs_dynamic_desired_retention_avg_drs.clone(),
            fsrs_equivalent_weights: req.fsrs_dynamic_desired_retention_fsrs_eq_weights.clone(),
            fsrs_equivalent_drs: req.fsrs_dynamic_desired_retention_fsrs_eq_drs.clone(),
            fixed_target_weights: req
                .fsrs_dynamic_desired_retention_fixed_target_weights
                .clone(),
            fixed_target_drs: req.fsrs_dynamic_desired_retention_fixed_target_drs.clone(),
            retention_min: req.fsrs_dynamic_desired_retention_min,
            retention_max: req.fsrs_dynamic_desired_retention_max,
            clamp_target: req.fsrs_dynamic_desired_retention_clamp,
            max_interval_days: Some(req.max_interval as f32),
        })?;
    let policy = dynamic_desired_retention.policy()?;

    Ok(Some(SimulationDynamicDesiredRetention {
        dynamic_desired_retention,
        policy,
    }))
}

impl SimulationDynamicDesiredRetention {
    fn from_dynamic_desired_retention(
        dynamic_desired_retention: DynamicDesiredRetention,
    ) -> Result<Self> {
        let policy = dynamic_desired_retention.policy()?;

        Ok(Self {
            dynamic_desired_retention,
            policy,
        })
    }

    fn for_target(
        &self,
        desired_retention: f32,
    ) -> Result<Option<SimulationDynamicDesiredRetentionForTarget>> {
        let Some(target) = self
            .dynamic_desired_retention
            .scheduling_target(desired_retention)?
        else {
            return Ok(None);
        };
        let cost_weight = self
            .dynamic_desired_retention
            .cost_weight_for_average_dr(target)?;
        Ok(Some(SimulationDynamicDesiredRetentionForTarget {
            policy: self.policy.clone(),
            cost_weight,
        }))
    }
}

impl SimulationPreset {
    fn for_target(&self, desired_retention: f32) -> Result<SimulationPresetForTarget> {
        Ok(SimulationPresetForTarget {
            name: self.name.clone(),
            parameters: self.parameters.clone(),
            dynamic_desired_retention: self
                .dynamic_desired_retention
                .as_ref()
                .map(|dynamic| dynamic.for_target(desired_retention))
                .transpose()?
                .flatten(),
        })
    }
}

impl SimulationPresetForTarget {
    fn apply_before_memory_update(&self, card: &mut fsrs::Card, desired_retention: f32) {
        if let Some(parameters) = &self.parameters {
            card.parameters = parameters.clone();
        }
        card.desired_retention = desired_retention;
    }

    fn desired_retention_after_memory_update(
        &self,
        card: &fsrs::Card,
        desired_retention: f32,
    ) -> f32 {
        self.dynamic_desired_retention
            .as_ref()
            .map(|dynamic| {
                dynamic.policy.evaluate_retention(
                    card.stability,
                    card.difficulty,
                    dynamic.cost_weight,
                )
            })
            .unwrap_or(desired_retention)
    }

    fn apply_after_memory_update(&self, card: &mut fsrs::Card, desired_retention: f32) {
        if let Some(parameters) = &self.parameters {
            card.parameters = parameters.clone();
        }
        card.desired_retention =
            self.desired_retention_after_memory_update(card, desired_retention);
    }
}

impl SimulationPresetRoute {
    fn matches_card(&self, card_id: i64) -> bool {
        self.card_ids
            .as_ref()
            .is_none_or(|card_ids| card_ids.contains(&card_id))
    }

    fn matches_reps(&self, reps: u32) -> bool {
        self.min_reps.is_none_or(|min| reps >= min) && self.max_reps.is_none_or(|max| reps <= max)
    }

    fn matches_interval(&self, interval: f32) -> bool {
        if (self.min_interval_days.is_some() || self.max_interval_days.is_some())
            && !interval.is_finite()
        {
            return false;
        }
        self.min_interval_days.is_none_or(|min| interval >= min)
            && self.max_interval_days.is_none_or(|max| interval <= max)
    }

    fn matches_state(&self, card_id: i64, reps: u32, interval: f32) -> bool {
        self.matches_card(card_id) && self.matches_reps(reps) && self.matches_interval(interval)
    }

    fn for_target(&self, desired_retention: f32) -> Result<SimulationPresetRouteForTarget> {
        Ok(SimulationPresetRouteForTarget {
            card_ids: self.card_ids.clone(),
            min_reps: self.min_reps,
            max_reps: self.max_reps,
            min_interval_days: self.min_interval_days,
            max_interval_days: self.max_interval_days,
            preset: self.preset.for_target(desired_retention)?,
        })
    }
}

#[derive(Clone)]
struct SimulationPresetRouteForTarget {
    card_ids: Option<HashSet<i64>>,
    min_reps: Option<u32>,
    max_reps: Option<u32>,
    min_interval_days: Option<f32>,
    max_interval_days: Option<f32>,
    preset: SimulationPresetForTarget,
}

impl SimulationPresetRouteForTarget {
    fn matches(&self, card: &fsrs::Card) -> bool {
        if (self.min_interval_days.is_some() || self.max_interval_days.is_some())
            && !card.interval.is_finite()
        {
            return false;
        }
        self.card_ids
            .as_ref()
            .is_none_or(|card_ids| card_ids.contains(&card.id))
            && self.min_reps.is_none_or(|min| card.reps >= min)
            && self.max_reps.is_none_or(|max| card.reps <= max)
            && self
                .min_interval_days
                .is_none_or(|min| card.interval >= min)
            && self
                .max_interval_days
                .is_none_or(|max| card.interval <= max)
    }
}

impl SimulationPresetRouter {
    fn preset_for_card_state(&self, card_id: i64, reps: u32, interval: f32) -> &SimulationPreset {
        self.routes
            .iter()
            .find(|route| route.matches_state(card_id, reps, interval))
            .map(|route| &route.preset)
            .or_else(|| self.presets_by_card.get(&card_id))
            .unwrap_or(&self.fallback)
    }

    fn parameters_for_card_state(
        &self,
        card_id: i64,
        reps: u32,
        interval: f32,
    ) -> Option<Arc<Vec<f32>>> {
        self.preset_for_card_state(card_id, reps, interval)
            .parameters
            .clone()
    }

    fn active_preset_name_for_card(&self, card: &fsrs::Card) -> &str {
        self.routes
            .iter()
            .find(|route| route.matches_state(card.id, card.reps, card.interval))
            .map(|route| route.preset.name.as_str())
            .or_else(|| {
                self.presets_by_card
                    .get(&card.id)
                    .map(|preset| preset.name.as_str())
            })
            .unwrap_or(&self.fallback.name)
    }

    fn card_update_fn(&self, desired_retention: f32) -> Result<SimulatorCardUpdateFn> {
        let fallback = self.fallback.for_target(desired_retention)?;
        let presets_by_card = self
            .presets_by_card
            .iter()
            .map(|(card_id, preset)| Ok((*card_id, preset.for_target(desired_retention)?)))
            .collect::<Result<HashMap<_, _>>>()?;
        let routes = self
            .routes
            .iter()
            .map(|route| route.for_target(desired_retention))
            .collect::<Result<Vec<_>>>()?;
        Ok(SimulatorCardUpdateFn::new(move |card, phase| {
            let preset = routes
                .iter()
                .find(|route| route.matches(card))
                .map(|route| &route.preset)
                .or_else(|| presets_by_card.get(&card.id))
                .unwrap_or(&fallback);
            match phase {
                SimulatorCardUpdatePhase::BeforeMemoryUpdate => {
                    preset.apply_before_memory_update(card, desired_retention);
                }
                SimulatorCardUpdatePhase::AfterMemoryUpdate => {
                    preset.apply_after_memory_update(card, desired_retention);
                }
            }
        }))
    }

    fn card_update_fn_for_simulation(
        &self,
        desired_retention: f32,
    ) -> Result<Option<SimulatorCardUpdateFn>> {
        if self.routes.is_empty() {
            self.static_dynamic_desired_retention_card_update_fn(desired_retention)
        } else {
            self.card_update_fn(desired_retention).map(Some)
        }
    }

    fn static_dynamic_desired_retention_card_update_fn(
        &self,
        desired_retention: f32,
    ) -> Result<Option<SimulatorCardUpdateFn>> {
        let fallback = self.fallback.for_target(desired_retention)?;
        let presets_by_card = self
            .presets_by_card
            .iter()
            .map(|(card_id, preset)| Ok((*card_id, preset.for_target(desired_retention)?)))
            .collect::<Result<HashMap<_, _>>>()?;
        if fallback.dynamic_desired_retention.is_none()
            && presets_by_card
                .values()
                .all(|preset| preset.dynamic_desired_retention.is_none())
        {
            return Ok(None);
        }

        Ok(Some(SimulatorCardUpdateFn::new(
            move |card, phase| match phase {
                SimulatorCardUpdatePhase::BeforeMemoryUpdate => {
                    card.desired_retention = desired_retention;
                }
                SimulatorCardUpdatePhase::AfterMemoryUpdate => {
                    let preset = presets_by_card.get(&card.id).unwrap_or(&fallback);
                    card.desired_retention =
                        preset.desired_retention_after_memory_update(card, desired_retention);
                }
            },
        )))
    }
}

fn simulation_fallback_preset(req: &SimulateFsrsReviewRequest) -> Result<SimulationPreset> {
    Ok(SimulationPreset {
        name: if req.workload_preset_label.is_empty() {
            "Preset".to_string()
        } else {
            req.workload_preset_label.clone()
        },
        parameters: None,
        dynamic_desired_retention: simulation_dynamic_desired_retention(req)?,
    })
}

fn simulation_preset_from_fsrs_preset(
    preset: FsrsPreset,
    max_interval: u32,
    apply_dynamic_desired_retention: bool,
) -> Result<SimulationPreset> {
    let dynamic_desired_retention = if apply_dynamic_desired_retention {
        preset
            .dynamic_desired_retention
            .map(|dynamic| {
                SimulationDynamicDesiredRetention::from_dynamic_desired_retention(
                    dynamic.with_max_interval_days(Some(max_interval as f32)),
                )
            })
            .transpose()?
    } else {
        None
    };
    Ok(SimulationPreset {
        name: preset.name,
        parameters: Some(Arc::new(normalized_fsrs_parameters(&preset.params)?)),
        dynamic_desired_retention,
    })
}

fn simulation_preset_route(
    rule: FsrsPresetSimulatorRule,
    preset: FsrsPreset,
    max_interval: u32,
    card_ids: Option<HashSet<i64>>,
    apply_dynamic_desired_retention: bool,
) -> Result<SimulationPresetRoute> {
    Ok(SimulationPresetRoute {
        card_ids,
        min_reps: rule.min_reps,
        max_reps: rule.max_reps,
        min_interval_days: rule.min_interval_days,
        max_interval_days: rule.max_interval_days,
        preset: simulation_preset_from_fsrs_preset(
            preset,
            max_interval,
            apply_dynamic_desired_retention,
        )?,
    })
}

impl Collection {
    fn simulation_route_card_ids(
        &mut self,
        rule: &FsrsPresetSimulatorRule,
        included_card_ids: &HashSet<CardId>,
        search_cache: &mut HashMap<String, HashSet<i64>>,
    ) -> Result<Option<HashSet<i64>>> {
        let Some(search) = rule.search.as_ref() else {
            return Ok(None);
        };
        if let Some(card_ids) = search_cache.get(search) {
            return Ok(Some(card_ids.clone()));
        }

        let card_ids = self
            .search_cards(search, SortMode::NoOrder)?
            .into_iter()
            .filter(|card_id| included_card_ids.contains(card_id))
            .map(|card_id| card_id.0)
            .collect::<HashSet<_>>();
        search_cache.insert(search.clone(), card_ids.clone());
        Ok(Some(card_ids))
    }

    fn simulation_preset_router(
        &mut self,
        req: &SimulateFsrsReviewRequest,
        cards: &[Card],
    ) -> Result<Option<SimulationPresetRouter>> {
        let apply_dynamic_desired_retention = req.simulate_dynamic_desired_retention;
        let mut fallback = simulation_fallback_preset(req)?;
        let mut addon_presets = HashMap::new();
        let mut presets_by_card = HashMap::new();
        for (card_id, preset) in self.fsrs_presets_for_cards(cards)? {
            let FsrsPresetId::Addon(id) = &preset.id else {
                continue;
            };
            let preset = match addon_presets.entry(id.clone()) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => {
                    entry.insert(simulation_preset_from_fsrs_preset(
                        Arc::unwrap_or_clone(preset),
                        req.max_interval,
                        apply_dynamic_desired_retention,
                    )?)
                }
            };
            presets_by_card.insert(card_id.0, preset.clone());
        }
        let included_card_ids = cards.iter().map(|card| card.id).collect::<HashSet<_>>();
        let mut search_cache = HashMap::new();
        let mut routes = Vec::new();
        for (rule, preset) in self.fsrs_preset_simulator_rules()? {
            let card_ids =
                self.simulation_route_card_ids(&rule, &included_card_ids, &mut search_cache)?;
            routes.push(simulation_preset_route(
                rule,
                preset,
                req.max_interval,
                card_ids,
                apply_dynamic_desired_retention,
            )?);
        }
        if !presets_by_card.is_empty() || !routes.is_empty() {
            fallback.parameters = Some(Arc::new(normalized_fsrs_parameters(&req.params)?));
        }
        if fallback.dynamic_desired_retention.is_none()
            && presets_by_card.is_empty()
            && routes.is_empty()
        {
            return Ok(None);
        }

        Ok(Some(SimulationPresetRouter {
            fallback,
            presets_by_card,
            routes,
        }))
    }

    fn build_help_me_decide_review_time_model(
        &mut self,
        req: &SimulateFsrsReviewRequest,
        default_review_costs: [f32; 4],
    ) -> Result<HelpMeDecideReviewTimeModel> {
        let next_day_at = self.timing_today()?.next_day_at;
        let guard = self.search_cards_into_table(&req.search, SortMode::NoOrder)?;
        let revlogs = guard
            .col
            .storage
            .get_revlog_entries_for_searched_cards_in_card_order()?;
        drop(guard);
        build_help_me_decide_review_time_model_from_revlogs(
            &revlogs,
            &req.params,
            next_day_at,
            req.help_me_decide_enforce_monotonic_success_grade_probs
                .unwrap_or(false),
            default_review_costs,
        )
    }

    pub fn simulate_request_to_config(
        &mut self,
        req: &SimulateFsrsReviewRequest,
    ) -> Result<(SimulatorConfig, Vec<fsrs::Card>)> {
        let (config, cards, _) =
            self.simulate_request_to_config_inner(req, false, |_, _, _, _, _| {})?;
        Ok((config, cards))
    }

    fn simulate_request_to_config_inner(
        &mut self,
        req: &SimulateFsrsReviewRequest,
        with_preset_router: bool,
        mut observe_state: impl FnMut(
            &fsrs::Card,
            &FSRS,
            FsrsMemoryState,
            f32,
            Option<&SimulationPresetRouter>,
        ),
    ) -> Result<(
        SimulatorConfig,
        Vec<fsrs::Card>,
        Option<SimulationPresetRouter>,
    )> {
        let guard = self.search_cards_into_table(&req.search, SortMode::NoOrder)?;
        let revlogs = guard
            .col
            .storage
            .get_revlog_entries_for_searched_cards_in_card_order()?;
        let mut cards = guard.col.storage.all_searched_cards()?;
        drop(guard);
        // calculate any missing memory state
        for c in &mut cards {
            if is_included_card(c) && c.memory_state.is_none() {
                self.compute_and_update_memory_state(c)?;
            }
        }
        let preset_router = if with_preset_router {
            let included_cards = cards
                .iter()
                .filter(|card| is_included_card(card))
                .cloned()
                .collect_vec();
            self.simulation_preset_router(req, &included_cards)?
        } else {
            None
        };
        let timing = self.timing_today()?;
        let days_elapsed = timing.days_elapsed as i32;
        let new_cards = cards
            .iter()
            .filter(|c| c.ctype == CardType::New && c.queue != CardQueue::Suspended)
            .count()
            + req.deck_size as usize;
        let filled_params = normalized_fsrs_parameters(&req.params)?;
        let shared_parameters = Arc::new(filled_params);
        let mut models = HashMap::new();
        let mut converted_cards = Vec::new();
        for mut card in cards.into_iter().filter(is_included_card) {
            let parameters = preset_router
                .as_ref()
                .and_then(|router| {
                    router.parameters_for_card_state(card.id.0, card.reps, card.interval as f32)
                })
                .unwrap_or_else(|| shared_parameters.clone());
            let model = match models.entry(Arc::as_ptr(&parameters)) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => {
                    entry.insert(FSRS::new(&parameters)?)
                }
            };
            let memory_state = match card.memory_state {
                Some(state) => state,
                // A truncated or ignored revlog may leave no FSRS items.
                None => {
                    let Ok(state) = memory_state_from_sm2_with_params(
                        model,
                        &parameters,
                        card.ease_factor(),
                        card.interval as f32,
                        req.historical_retention,
                    ) else {
                        continue;
                    };
                    state.into()
                }
            };
            apply_simulation_desired_retention(&mut card, req.desired_retention);
            let elapsed = card.days_since_last_review(&timing);
            if let Some(converted) = Card::convert(
                card,
                days_elapsed,
                memory_state,
                req.desired_retention,
                parameters,
                model,
            ) {
                observe_state(
                    &converted,
                    model,
                    memory_state,
                    elapsed,
                    preset_router.as_ref(),
                );
                converted_cards.push(converted);
            }
        }
        let introduced_today_count = self
            .search_cards(&format!("{} introduced:1", req.search), SortMode::NoOrder)?
            .len()
            .min(req.new_limit as usize);
        if req.new_limit > 0 {
            let new_cards = (0..new_cards).map(|i| fsrs::Card {
                id: -(i as i64),
                difficulty: f32::NEG_INFINITY,
                stability: 1e-8,              // Not filtered by fsrs-rs
                last_date: f32::NEG_INFINITY, // Treated as a new card in simulation
                due: ((introduced_today_count + i) / req.new_limit as usize) as f32,
                interval: f32::NEG_INFINITY,
                reps: 0,
                lapses: 0,
                desired_retention: req.desired_retention,
                parameters: shared_parameters.clone(),
            });
            converted_cards.extend(new_cards);
        }
        let deck_size = converted_cards.len();
        let p = self.get_optimal_retention_parameters(revlogs)?;

        let easy_days_percentages = parse_easy_days_percentages(&req.easy_days_percentages)?;
        let mut review_fuzz_config = ReviewFuzzConfig::default();
        if let Some(value) = req.review_fuzz_base {
            review_fuzz_config.base = value;
        }
        if let Some(value) = req.review_fuzz_factor_short {
            review_fuzz_config.factor_short = value;
        }
        if let Some(value) = req.review_fuzz_factor_mid {
            review_fuzz_config.factor_mid = value;
        }
        if let Some(value) = req.review_fuzz_factor_long {
            review_fuzz_config.factor_long = value;
        }
        let next_day_at = self.timing_today()?.next_day_at;

        let post_scheduling_fn = if self.get_config_bool(BoolKey::LoadBalancerEnabled) {
            let _ = (next_day_at, easy_days_percentages, review_fuzz_config);
            None
        } else {
            None
        };

        let review_priority_fn = req
            .review_order
            .try_into()
            .ok()
            .and_then(|order| create_review_priority_fn(order, deck_size));

        let config = SimulatorConfig {
            deck_size,
            learn_span: req.days_to_simulate as usize,
            max_cost_perday: f32::MAX,
            max_ivl: req.max_interval as f32,
            first_rating_prob: p.first_rating_prob,
            review_rating_prob: p.review_rating_prob,
            learn_limit: req.new_limit as usize,
            review_limit: req.review_limit as usize,
            new_cards_ignore_review_limit: req.new_cards_ignore_review_limit,
            suspend_after_lapses: req.suspend_after_lapse_count,
            post_scheduling_fn,
            review_priority_fn,
            review_rating_cost_fn: None,
            learning_step_transitions: p.learning_step_transitions,
            relearning_step_transitions: p.relearning_step_transitions,
            state_rating_costs: p.state_rating_costs,
            learning_step_count: req.learning_step_count as usize,
            relearning_step_count: req.relearning_step_count as usize,
        };

        Ok((config, converted_cards, preset_router))
    }

    pub fn simulate_review(
        &mut self,
        req: SimulateFsrsReviewRequest,
    ) -> Result<SimulateFsrsReviewResponse> {
        let (config, cards, preset_router) =
            self.simulate_request_to_config_inner(&req, true, |_, _, _, _, _| {})?;
        let result = simulate_workload_for_desired_retention(
            &config,
            &req.params,
            &cards,
            req.desired_retention,
            preset_router.as_ref(),
        )?;
        Ok(SimulateFsrsReviewResponse {
            accumulated_knowledge_acquisition: result.memorized_cnt_per_day,
            daily_review_count: result
                .review_cnt_per_day
                .iter()
                .map(|x| *x as u32)
                .collect_vec(),
            daily_new_count: result
                .learn_cnt_per_day
                .iter()
                .map(|x| *x as u32)
                .collect_vec(),
            daily_time_cost: result.cost_per_day,
        })
    }

    pub fn simulate_workload(
        &mut self,
        req: SimulateFsrsReviewRequest,
    ) -> Result<SimulateFsrsWorkloadResponse> {
        let total_start = Instant::now();
        let fallback_preset_name = workload_preset_label(&req);
        let mut reviewless = PresetReviewlessWorkloadPoint::default();
        let mut reviewless_by_preset = HashMap::<String, PresetReviewlessWorkloadPoint>::new();
        let (mut config, cards, preset_router) = self.simulate_request_to_config_inner(
            &req,
            true,
            |card, model, state, elapsed, router| {
                let r = model
                    .current_retrievability(state.into(), elapsed + req.days_to_simulate as f32);
                let weighted = r * stability_weight(state.stability_internal);
                reviewless.memorized += r;
                reviewless.weighted_memorized += weighted;
                if req.split_workload_by_preset {
                    let name = router
                        .map(|router| router.active_preset_name_for_card(card))
                        .unwrap_or(&fallback_preset_name);
                    let point = reviewless_by_preset.entry(name.to_string()).or_default();
                    point.memorized += r;
                    point.weighted_memorized += weighted;
                }
            },
        )?;
        let default_review_costs = config.state_rating_costs[1];
        let review_time_model_start = Instant::now();
        let model = self.build_help_me_decide_review_time_model(&req, default_review_costs)?;
        let review_time_model_elapsed_ms = review_time_model_start.elapsed().as_millis();
        let [review_time_again_seconds, review_time_hard_seconds, review_time_good_seconds, review_time_easy_seconds] =
            model.grade_flattened();
        let review_time_sample_counts = model.sample_counts_flattened();
        let model = Arc::new(model);
        install_review_time_cost_fn(&mut config, model.clone());
        let workload_sweep_start = Instant::now();
        let sweep_context = WorkloadSweepContext {
            params: &req.params,
            cards: &cards,
            preset_router: preset_router.as_ref(),
            model: model.as_ref(),
            blend_alpha_override: req.help_me_decide_transition_blend_alpha,
            days_to_simulate: req.days_to_simulate as usize,
            split_workload_by_preset: req.split_workload_by_preset,
            fallback_preset_name: &fallback_preset_name,
        };
        let dr_workload = simulate_workload_sweep(&mut config, &sweep_context)?;
        let workload_sweep_elapsed_ms = workload_sweep_start.elapsed().as_millis();
        let total_elapsed_ms = total_start.elapsed().as_millis();
        eprintln!(
            "{}",
            help_me_decide_timing_line(
                total_elapsed_ms,
                review_time_model_elapsed_ms,
                workload_sweep_elapsed_ms,
            )
        );
        Ok(SimulateFsrsWorkloadResponse {
            reviewless_end_memorized: reviewless.memorized,
            reviewless_end_weighted_memorized: reviewless.weighted_memorized,
            memorized: dr_workload.iter().map(|(k, v)| (*k, v.memorized)).collect(),
            cost: dr_workload.iter().map(|(k, v)| (*k, v.cost)).collect(),
            review_count: dr_workload
                .iter()
                .map(|(k, v)| (*k, v.review_count))
                .collect(),
            weighted_memorized: dr_workload
                .iter()
                .map(|(k, v)| (*k, v.weighted_memorized))
                .collect(),
            review_time_r_bucket_count: R_BUCKET_COUNT as u32,
            review_time_s_bucket_count: S_BUCKET_COUNT_FOR_UI as u32,
            review_time_again_seconds,
            review_time_hard_seconds,
            review_time_good_seconds,
            review_time_easy_seconds,
            review_time_sample_counts,
            review_time_again_coeffs: model
                .coeffs_for_group(HelpMeDecideReviewTimeModel::AGAIN_GROUP)
                .to_vec(),
            review_time_hard_coeffs: model
                .coeffs_for_group(HelpMeDecideReviewTimeModel::HARD_GROUP)
                .to_vec(),
            review_time_good_coeffs: model
                .coeffs_for_group(HelpMeDecideReviewTimeModel::GOOD_GROUP)
                .to_vec(),
            review_time_easy_coeffs: model
                .coeffs_for_group(HelpMeDecideReviewTimeModel::EASY_GROUP)
                .to_vec(),
            review_time_grade_weights: model.grade_weights().to_vec(),
            review_time_transition_probs: model.transition_probs_flattened(),
            review_time_transition_counts: model.transition_counts_flattened(),
            review_time_success_grade_probs: model.success_grade_probs_flattened(),
            review_time_success_grade_counts: model.success_grade_counts_flattened(),
            preset_workload: preset_workload_response(&dr_workload, &reviewless_by_preset),
        })
    }
}

fn workload_preset_label(req: &SimulateFsrsReviewRequest) -> String {
    if req.workload_preset_label.is_empty() {
        "Preset".to_string()
    } else {
        req.workload_preset_label.clone()
    }
}

fn preset_workload_response(
    dr_workload: &HashMap<u32, WorkloadSweepPoint>,
    reviewless: &HashMap<String, PresetReviewlessWorkloadPoint>,
) -> Vec<SimulateFsrsPresetWorkload> {
    let mut names = dr_workload
        .values()
        .flat_map(|point| point.preset_workload.keys().cloned())
        .chain(reviewless.keys().cloned())
        .collect::<HashSet<_>>()
        .into_iter()
        .collect_vec();
    names.sort();

    names
        .into_iter()
        .map(|name| {
            let mut cost = HashMap::new();
            let mut review_count = HashMap::new();
            let mut learn_count = HashMap::new();
            let mut memorized = HashMap::new();
            let mut weighted_memorized = HashMap::new();
            let mut reviewless_end_memorized = HashMap::new();
            let mut reviewless_end_weighted_memorized = HashMap::new();
            for (dr, workload) in dr_workload {
                if let Some(point) = workload.preset_workload.get(&name) {
                    cost.insert(*dr, point.cost);
                    review_count.insert(*dr, point.review_count);
                    learn_count.insert(*dr, point.learn_count);
                    memorized.insert(*dr, point.memorized);
                    weighted_memorized.insert(*dr, point.weighted_memorized);
                }
                if let Some(point) = reviewless.get(&name) {
                    reviewless_end_memorized.insert(*dr, point.memorized);
                    reviewless_end_weighted_memorized.insert(*dr, point.weighted_memorized);
                }
            }
            SimulateFsrsPresetWorkload {
                name,
                cost,
                review_count,
                learn_count,
                memorized,
                weighted_memorized,
                reviewless_end_memorized,
                reviewless_end_weighted_memorized,
            }
        })
        .collect()
}

#[derive(Debug, PartialEq)]
struct WorkloadSweepPoint {
    memorized: f32,
    weighted_memorized: f32,
    cost: f32,
    review_count: u32,
    preset_workload: HashMap<String, PresetWorkloadPoint>,
}

#[derive(Clone, Debug, Default, PartialEq)]
struct PresetWorkloadPoint {
    memorized: f32,
    weighted_memorized: f32,
    cost: f32,
    review_count: u32,
    learn_count: u32,
}

#[derive(Clone, Debug, Default, PartialEq)]
struct PresetReviewlessWorkloadPoint {
    memorized: f32,
    weighted_memorized: f32,
}

struct WorkloadSweepContext<'a> {
    params: &'a [f32],
    cards: &'a [fsrs::Card],
    preset_router: Option<&'a SimulationPresetRouter>,
    model: &'a HelpMeDecideReviewTimeModel,
    blend_alpha_override: Option<f32>,
    days_to_simulate: usize,
    split_workload_by_preset: bool,
    fallback_preset_name: &'a str,
}

fn simulate_workload_sweep(
    config: &mut SimulatorConfig,
    context: &WorkloadSweepContext,
) -> Result<HashMap<u32, WorkloadSweepPoint>> {
    if config.post_scheduling_fn.is_some() {
        simulate_workload_sweep_sequential(config, context)
    } else {
        simulate_workload_sweep_parallel(config, context)
    }
}

fn simulate_workload_sweep_sequential(
    config: &mut SimulatorConfig,
    context: &WorkloadSweepContext,
) -> Result<HashMap<u32, WorkloadSweepPoint>> {
    let mut dr_workload = HashMap::with_capacity(workload_dr_count());
    let base_review_rating_prob = config.review_rating_prob;
    for dr in WORKLOAD_MIN_DR..=WORKLOAD_MAX_DR {
        let desired_retention = dr as f32 / 100.;
        config.review_rating_prob = context.model.success_review_rating_prob_for_retrievability(
            desired_retention,
            base_review_rating_prob,
            context.blend_alpha_override,
        );
        dr_workload.insert(
            dr,
            simulate_workload_sweep_point(config, context, desired_retention)?,
        );
    }
    Ok(dr_workload)
}

fn simulate_workload_sweep_parallel(
    config: &SimulatorConfig,
    context: &WorkloadSweepContext,
) -> Result<HashMap<u32, WorkloadSweepPoint>> {
    let base_review_rating_prob = config.review_rating_prob;
    (WORKLOAD_MIN_DR..=WORKLOAD_MAX_DR)
        .into_par_iter()
        .map(|dr| {
            let desired_retention = dr as f32 / 100.;
            let review_rating_prob = context.model.success_review_rating_prob_for_retrievability(
                desired_retention,
                base_review_rating_prob,
                context.blend_alpha_override,
            );
            let config = simulator_config_for_review_rating_prob(config, review_rating_prob);
            Ok((
                dr,
                simulate_workload_sweep_point(&config, context, desired_retention)?,
            ))
        })
        .collect()
}

fn workload_dr_count() -> usize {
    (WORKLOAD_MAX_DR - WORKLOAD_MIN_DR + 1) as usize
}

fn simulator_config_for_review_rating_prob(
    config: &SimulatorConfig,
    review_rating_prob: [f32; 3],
) -> SimulatorConfig {
    SimulatorConfig {
        deck_size: config.deck_size,
        learn_span: config.learn_span,
        max_cost_perday: config.max_cost_perday,
        max_ivl: config.max_ivl,
        first_rating_prob: config.first_rating_prob,
        review_rating_prob,
        learn_limit: config.learn_limit,
        review_limit: config.review_limit,
        new_cards_ignore_review_limit: config.new_cards_ignore_review_limit,
        suspend_after_lapses: config.suspend_after_lapses,
        post_scheduling_fn: None,
        review_priority_fn: config.review_priority_fn.clone(),
        review_rating_cost_fn: config.review_rating_cost_fn.clone(),
        learning_step_transitions: config.learning_step_transitions,
        relearning_step_transitions: config.relearning_step_transitions,
        state_rating_costs: config.state_rating_costs,
        learning_step_count: config.learning_step_count,
        relearning_step_count: config.relearning_step_count,
    }
}

fn simulate_workload_sweep_point(
    config: &SimulatorConfig,
    context: &WorkloadSweepContext,
    desired_retention: f32,
) -> Result<WorkloadSweepPoint> {
    let (result, preset_workload) = if context.split_workload_by_preset {
        simulate_workload_split_summary_for_desired_retention(
            config,
            context.params,
            context.cards,
            desired_retention,
            context.preset_router,
            context.days_to_simulate,
            context.fallback_preset_name,
        )?
    } else {
        (
            simulate_workload_summary_for_desired_retention(
                config,
                context.params,
                context.cards,
                desired_retention,
                context.preset_router,
            )?,
            HashMap::new(),
        )
    };
    Ok(WorkloadSweepPoint {
        memorized: result.memorized,
        weighted_memorized: weighted_memorized_for_cards(
            &result.cards,
            simulation_end_date(context.days_to_simulate),
        ),
        cost: result.cost,
        review_count: result.review_count as u32 + result.learn_count as u32,
        preset_workload,
    })
}

fn apply_simulation_desired_retention(card: &mut Card, desired_retention: f32) {
    card.desired_retention = Some(desired_retention);
}

fn apply_simulation_desired_retention_to_cards(cards: &mut [fsrs::Card], desired_retention: f32) {
    for card in cards {
        card.desired_retention = desired_retention;
    }
}

fn simulate_workload_for_desired_retention(
    config: &SimulatorConfig,
    params: &[f32],
    cards: &[fsrs::Card],
    desired_retention: f32,
    preset_router: Option<&SimulationPresetRouter>,
) -> Result<fsrs::SimulationResult> {
    let params = legacy_fsrs_params(params);
    let mut cards_for_dr = cards.to_vec();
    apply_simulation_desired_retention_to_cards(&mut cards_for_dr, desired_retention);
    if let Some(preset_router) = preset_router {
        if let Some(card_update_fn) =
            preset_router.card_update_fn_for_simulation(desired_retention)?
        {
            return Ok(simulate_with_card_update_fn(
                config,
                params,
                desired_retention,
                None,
                Some(cards_for_dr),
                &card_update_fn,
            )?);
        }
    }
    Ok(simulate(
        config,
        params,
        desired_retention,
        None,
        Some(cards_for_dr),
    )?)
}

fn simulate_workload_summary_for_desired_retention(
    config: &SimulatorConfig,
    params: &[f32],
    cards: &[fsrs::Card],
    desired_retention: f32,
    preset_router: Option<&SimulationPresetRouter>,
) -> Result<fsrs::SimulationSummaryResult> {
    let params = legacy_fsrs_params(params);
    let mut cards_for_dr = cards.to_vec();
    apply_simulation_desired_retention_to_cards(&mut cards_for_dr, desired_retention);
    if let Some(preset_router) = preset_router {
        if let Some(card_update_fn) =
            preset_router.card_update_fn_for_simulation(desired_retention)?
        {
            return Ok(simulate_summary_with_card_update_fn(
                config,
                params,
                desired_retention,
                None,
                Some(cards_for_dr),
                &card_update_fn,
            )?);
        }
    }
    Ok(simulate_summary(
        config,
        params,
        desired_retention,
        None,
        Some(cards_for_dr),
    )?)
}

fn simulate_workload_split_summary_for_desired_retention(
    config: &SimulatorConfig,
    params: &[f32],
    cards: &[fsrs::Card],
    desired_retention: f32,
    preset_router: Option<&SimulationPresetRouter>,
    days_to_simulate: usize,
    fallback_preset_name: &str,
) -> Result<(
    fsrs::SimulationSummaryResult,
    HashMap<String, PresetWorkloadPoint>,
)> {
    let params = legacy_fsrs_params(params);
    let mut cards_for_dr = cards.to_vec();
    apply_simulation_desired_retention_to_cards(&mut cards_for_dr, desired_retention);
    let preset_workload = Arc::new(Mutex::new(HashMap::<String, PresetWorkloadPoint>::new()));
    let event_fn = preset_workload_event_fn(
        desired_retention,
        preset_router,
        fallback_preset_name,
        preset_workload.clone(),
    )?;
    let card_update_fn = preset_router
        .map(|router| router.card_update_fn_for_simulation(desired_retention))
        .transpose()?
        .flatten();
    let result = simulate_summary_with_card_update_and_event_fn(
        config,
        params,
        desired_retention,
        None,
        Some(cards_for_dr),
        card_update_fn.as_ref(),
        &event_fn,
    )?;
    drop(event_fn);

    let mut preset_workload = Arc::try_unwrap(preset_workload)
        .unwrap_or_else(|_| unreachable!("simulation event recorder should not be shared"))
        .into_inner()
        .unwrap_or_else(|err| err.into_inner());
    add_final_preset_memorized(
        &mut preset_workload,
        &result.cards,
        preset_router,
        fallback_preset_name,
        simulation_end_date(days_to_simulate),
    );

    Ok((result, preset_workload))
}

fn preset_workload_event_fn(
    desired_retention: f32,
    preset_router: Option<&SimulationPresetRouter>,
    fallback_preset_name: &str,
    preset_workload: Arc<Mutex<HashMap<String, PresetWorkloadPoint>>>,
) -> Result<SimulatorEventFn> {
    let fallback_name = preset_router
        .map(|router| router.fallback.name.clone())
        .unwrap_or_else(|| fallback_preset_name.to_string());
    let presets_by_card = preset_router
        .map(|router| {
            router
                .presets_by_card
                .iter()
                .map(|(card_id, preset)| (*card_id, preset.name.clone()))
                .collect::<HashMap<_, _>>()
        })
        .unwrap_or_default();
    let routes = preset_router
        .map(|router| {
            router
                .routes
                .iter()
                .map(|route| route.for_target(desired_retention))
                .collect::<Result<Vec<_>>>()
        })
        .transpose()?
        .unwrap_or_default();

    Ok(SimulatorEventFn::new(
        move |card, event: SimulationEvent| {
            let preset_name = routes
                .iter()
                .find(|route| route.matches(card))
                .map(|route| route.preset.name.as_str())
                .or_else(|| presets_by_card.get(&card.id).map(String::as_str))
                .unwrap_or(&fallback_name);
            let mut preset_workload = preset_workload
                .lock()
                .unwrap_or_else(|err| err.into_inner());
            let point = preset_workload.entry(preset_name.to_string()).or_default();
            point.cost += event.cost;
            if event.is_learn {
                point.learn_count += 1;
            } else {
                point.review_count += 1;
            }
        },
    ))
}

fn add_final_preset_memorized(
    preset_workload: &mut HashMap<String, PresetWorkloadPoint>,
    cards: &[fsrs::Card],
    preset_router: Option<&SimulationPresetRouter>,
    fallback_preset_name: &str,
    date: f32,
) {
    for card in cards {
        if !(card.stability.is_finite() && card.stability > 0.0) {
            continue;
        }
        let preset_name = preset_router
            .map(|router| router.active_preset_name_for_card(card))
            .unwrap_or(fallback_preset_name);
        let point = preset_workload.entry(preset_name.to_string()).or_default();
        let retrievability = card.retention_on(date);
        point.memorized += retrievability;
        point.weighted_memorized += retrievability * stability_weight(card.stability);
    }
}

fn stability_weight(stability: f32) -> f32 {
    1.0 - ((-8.0 / 365.0) * stability).exp()
}

fn simulation_end_date(learn_span: usize) -> f32 {
    learn_span.saturating_sub(1) as f32
}

fn weighted_memorized_for_cards(cards: &[fsrs::Card], date: f32) -> f32 {
    cards
        .iter()
        .filter(|card| card.stability.is_finite() && card.stability > 0.0)
        .map(|card| card.retention_on(date) * stability_weight(card.stability))
        .sum()
}

/// fsrs-rs simulates an existing card with equal traces and difficulty 5
/// in its forgetting curve. Match that curve at the full state's S90.
fn simulation_stability(model: &FSRS, state: FsrsMemoryState, parameters: &[f32]) -> f32 {
    if model.version() != fsrs::ModelVersion::Fsrs7 {
        return state.stability_internal;
    }
    let s90 = model.s90(state.into());
    if !s90.is_finite() || s90 <= 0.0 {
        return state.stability_internal;
    }
    // fsrs-rs's state projection clamps the target interval to 8.64 seconds.
    // The simulator curve can reach 90% earlier, e.g. after the first Again.
    // Evaluate it directly with the parameters the simulator actually uses.
    let mut probe = fsrs::Card::default();
    let mut retention = |stability| {
        probe.stability = stability;
        probe.power_forgetting_curve(parameters, s90)
    };
    // The stability bounds used by fsrs-rs's simulator.
    let (mut low, mut high) = (0.0001, 36500.0);
    let (minimum_r, maximum_r) = (retention(low), retention(high));
    if !minimum_r.is_finite() || !maximum_r.is_finite() || minimum_r > maximum_r {
        return state.stability_internal;
    }
    if minimum_r >= 0.9 {
        return low;
    }
    if maximum_r <= 0.9 {
        return high;
    }
    for _ in 0..24 {
        let mid = (low * high).sqrt();
        let r = retention(mid);
        if !r.is_finite() {
            return state.stability_internal;
        }
        if (r - 0.9).abs() <= 1e-6 {
            return mid;
        }
        if r < 0.9 {
            low = mid;
        } else {
            high = mid;
        }
    }
    (low * high).sqrt()
}

impl Card {
    pub(crate) fn convert(
        card: Card,
        days_elapsed: i32,
        memory_state: FsrsMemoryState,
        desired_retention: f32,
        parameters: Arc<Vec<f32>>,
        model: &FSRS,
    ) -> Option<fsrs::Card> {
        let (last_date, due) = match card.queue {
            CardQueue::DayLearn | CardQueue::Review => {
                let due = card.original_or_current_due() - days_elapsed;
                ((due - card.interval as i32).min(0) as f32, due as f32)
            }
            CardQueue::Learn | CardQueue::SchedBuried | CardQueue::UserBuried => (0.0, 0.0),
            CardQueue::New | CardQueue::PreviewRepeat | CardQueue::Suspended => return None,
        };
        Some(fsrs::Card {
            id: card.id.0,
            difficulty: memory_state.difficulty,
            stability: simulation_stability(model, memory_state, &parameters),
            last_date,
            due,
            interval: card.interval as f32,
            reps: card.reps,
            lapses: card.lapses,
            desired_retention: card.desired_retention.unwrap_or(desired_retention),
            parameters,
        })
    }
}

pub(crate) fn normalized_fsrs_parameters(params: &[f32]) -> Result<Vec<f32>> {
    let converted = match params.len() {
        0 => DEFAULT_PARAMETERS.to_vec(),
        17 => {
            let mut parameters = params.to_vec();
            parameters[4] = parameters[5].mul_add(2.0, parameters[4]);
            parameters[5] = parameters[5].mul_add(3.0, 1.0).ln() / 3.0;
            parameters[6] += 0.5;
            parameters.extend_from_slice(&[0.0, 0.0, 0.0, fsrs::FSRS5_DEFAULT_DECAY]);
            parameters
        }
        19 => {
            let mut parameters = params.to_vec();
            parameters.extend_from_slice(&[0.0, fsrs::FSRS5_DEFAULT_DECAY]);
            parameters
        }
        21 => params.to_vec(),
        34 => params.to_vec(),
        _ => invalid_input!("invalid FSRS parameter count"),
    };
    if converted.iter().any(|w| !w.is_finite()) {
        invalid_input!("invalid FSRS parameter values")
    } else {
        Ok(converted)
    }
}

#[cfg(test)]
mod tests;

/// Regression tests added upstream (Anki 26.11), adapted to the fork's
/// simulator API.
#[cfg(test)]
mod upstream_tests;
