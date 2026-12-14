// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashMap;
use std::sync::Arc;

use anki_proto::scheduler::SimulateFsrsReviewRequest;
use fsrs::Card as SimCard;
use fsrs::SimulatorCardUpdatePhase;
use fsrs::SimulatorConfig;
use fsrs::DEFAULT_PARAMETERS;

use super::apply_simulation_desired_retention;
use super::apply_simulation_desired_retention_to_cards;
use super::create_review_priority_fn;
use super::simulate_workload_for_desired_retention;
use super::simulation_dynamic_desired_retention;
use super::simulation_fallback_preset;
use super::SimulationPreset;
use super::SimulationPresetRoute;
use super::SimulationPresetRouter;
use crate::card::Card;
use crate::deckconfig::ReviewCardOrder;
use crate::prelude::*;
use crate::scheduler::fsrs::preset::AddonFsrsPreset;
use crate::scheduler::fsrs::preset::AddonFsrsVersion;
use crate::scheduler::fsrs::preset::FsrsPresetOverlay;
use crate::scheduler::fsrs::preset::FsrsPresetRule;
use crate::scheduler::fsrs::preset::FsrsPresetSimulatorRule;
use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;
use crate::scheduler::fsrs::review_time_model::consume_review_repetition;
use crate::scheduler::fsrs::review_time_model::include_repetitions_in_regression;
use crate::scheduler::fsrs::review_time_model::install_review_time_cost_fn;
use crate::scheduler::fsrs::review_time_model::HelpMeDecideReviewTimeModel;
use crate::scheduler::fsrs::review_time_model::R_BUCKET_COUNT;
use crate::tests::NoteAdder;

#[test]
fn existing_simulator_card_reaches_ninety_percent_at_its_models_s90() -> Result<()> {
    let mut col = Collection::new();
    crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    let mut card = col.get_first_card();
    card.ctype = crate::card::CardType::Review;
    card.queue = crate::card::CardQueue::Review;
    card.interval = 10;
    let state = crate::card::FsrsMemoryState {
        stability: 4.11,
        stability_internal: 10.0,
        stability_fast: Some(3.0),
        difficulty: 8.0,
    };
    card.memory_state = Some(state);
    col.storage.update_card(&card)?;
    let mut custom = fsrs::DEFAULT_PARAMETERS.to_vec();
    custom[28] = 0.4;
    // Manual weights are clipped by the scheduler, while the simulator
    // accepts the supplied finite values.
    let mut manual = fsrs::DEFAULT_PARAMETERS.to_vec();
    manual[28] = 2.0;
    for params in [
        fsrs::DEFAULT_PARAMETERS.to_vec(),
        custom,
        manual,
        fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec(),
    ] {
        let model = fsrs::FSRS::new(&params)?;
        let (_, cards) = col.simulate_request_to_config(&SimulateFsrsReviewRequest {
            params,
            desired_retention: 0.85,
            historical_retention: 0.9,
            max_interval: 36500,
            easy_days_percentages: vec![1.0; 7],
            ..Default::default()
        })?;
        let [card] = cards.as_slice() else {
            panic!("expected one existing simulation card");
        };
        let r = card.retention_on(card.last_date + model.s90(state.into()));
        assert!((r - 0.9).abs() < 1e-5, "{r}");
        if model.version() == fsrs::ModelVersion::Fsrs6 {
            assert_eq!(card.stability, state.stability_internal);
        }
    }
    Ok(())
}

#[test]
fn simulation_preserves_the_first_again_states_sub_minute_s90() -> Result<()> {
    let parameters = Arc::new(fsrs::DEFAULT_PARAMETERS.to_vec());
    let model = fsrs::FSRS::new(&parameters)?;
    let state = model.next_states(None, 0.9, 0)?.again.memory;
    let s90 = model.s90(state);
    assert!(s90 > 0.0 && s90 < 0.0001);
    let card = Card {
        queue: crate::card::CardQueue::Learn,
        ..Default::default()
    };
    let simulated = Card::convert(card, 0, state.into(), 0.9, parameters, &model).unwrap();
    assert!((simulated.retention_on(s90) - 0.9).abs() < 1e-5);
    Ok(())
}

#[test]
fn reviewless_forecast_uses_both_traces_and_the_last_review_time() -> Result<()> {
    let mut col = Collection::new();
    col.set_config_bool(crate::config::BoolKey::Fsrs, true, false)?;
    crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    let id = col.answer_easy().card_id;
    let mut card = col.storage.get_card(id)?.unwrap();
    card.last_review_time = Some(col.timing_today()?.now.adding_secs(-2 * 86_400));
    col.storage.update_card(&card)?;
    let req = SimulateFsrsReviewRequest {
        days_to_simulate: 10,
        deck_size: 0,
        new_limit: 0,
        desired_retention: 0.9,
        historical_retention: 0.9,
        review_limit: 100,
        max_interval: 36500,
        easy_days_percentages: vec![1.0; 7],
        split_workload_by_preset: true,
        ..Default::default()
    };
    let expected =
        fsrs::FSRS::new(&[])?.current_retrievability(card.memory_state.unwrap().into(), 12.0);
    let response = col.simulate_workload(req)?;
    let forecast = response.reviewless_end_memorized;
    let weighted =
        expected * super::stability_weight(card.memory_state.unwrap().stability_internal);
    assert!((response.reviewless_end_weighted_memorized - weighted).abs() < 1e-5);
    for value in response.preset_workload[0]
        .reviewless_end_weighted_memorized
        .values()
    {
        assert!((value - weighted).abs() < 1e-5);
    }
    for value in response.preset_workload[0]
        .reviewless_end_memorized
        .values()
    {
        assert!((forecast - value).abs() < 1e-6);
    }
    assert!(
        (forecast - expected).abs() < 1e-5,
        "{forecast} != {expected}"
    );
    Ok(())
}

fn no_transitions() -> [[u32; 4]; 4] {
    [[0u32; 4]; 4]
}

fn synthetic_fail_model() -> HelpMeDecideReviewTimeModel {
    HelpMeDecideReviewTimeModel::from_samples(
        &[
            (0.9, 5.0, 1.0, 5.0, 1, 27.3),
            (0.8, 7.0, 2.0, 6.0, 1, 40.6),
            (0.7, 9.0, 3.0, 7.0, 1, 53.9),
            (0.6, 6.0, 4.0, 6.5, 1, 47.2),
            (0.5, 8.0, 1.0, 5.5, 1, 40.5),
            (0.85, 10.0, 2.0, 7.5, 1, 52.45),
        ],
        no_transitions(),
        false,
        [20.0, 18.0, 12.0, 9.0],
    )
}

#[test]
fn review_time_model_uses_five_percent_r_buckets() {
    assert_eq!(HelpMeDecideReviewTimeModel::r_bucket(1.0), 0);
    assert_eq!(HelpMeDecideReviewTimeModel::r_bucket(0.95), 0);
    assert_eq!(HelpMeDecideReviewTimeModel::r_bucket(0.949), 1);
    assert_eq!(HelpMeDecideReviewTimeModel::r_bucket(0.90), 1);
}

#[test]
fn review_time_model_uses_linear_regression_on_retrievability() {
    let model = synthetic_fail_model();
    let high_r = model.cost_for(0.9, 7.0, 2.0, 6.0, 1);
    let low_r = model.cost_for(0.7, 7.0, 2.0, 6.0, 1);
    assert!(low_r > high_r);
}

#[test]
fn help_me_decide_timing_line_includes_expected_fields() {
    assert_eq!(
        super::help_me_decide_timing_line(123, 45, 67),
        "[help-me-decide timing] total=123ms review_time_model=45ms workload_sweep=67ms"
    );
}

#[test]
fn weighted_memorized_for_cards_uses_retrievability_times_stability_weight() {
    let parameters = Arc::new(DEFAULT_PARAMETERS.to_vec());
    let high_stability = SimCard {
        id: 1,
        stability: 365.0,
        last_date: 0.0,
        parameters: parameters.clone(),
        ..Default::default()
    };
    let low_stability = SimCard {
        id: 2,
        stability: 1.0,
        last_date: 0.0,
        parameters,
        ..Default::default()
    };
    let never_learned = SimCard {
        id: 3,
        stability: f32::NEG_INFINITY,
        ..Default::default()
    };
    let result = fsrs::SimulationResult {
        memorized_cnt_per_day: Vec::new(),
        review_cnt_per_day: Vec::new(),
        learn_cnt_per_day: Vec::new(),
        cost_per_day: Vec::new(),
        correct_cnt_per_day: Vec::new(),
        introduced_cnt_per_day: Vec::new(),
        cards: vec![high_stability, low_stability, never_learned],
    };

    let end_date = 9.0;
    let expected = result.cards[0].retention_on(end_date)
        * super::stability_weight(result.cards[0].stability)
        + result.cards[1].retention_on(end_date)
            * super::stability_weight(result.cards[1].stability);
    let weighted_memorized =
        super::weighted_memorized_for_cards(&result.cards, super::simulation_end_date(10));

    assert!((weighted_memorized - expected).abs() < 1e-6);
    assert!(super::stability_weight(365.0) > 0.99);
    assert!(super::stability_weight(1.0) < 0.03);
}

#[test]
fn parallel_workload_sweep_matches_sequential_sweep() {
    let model = Arc::new(synthetic_fail_model());
    let cards = vec![SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 10.0,
        last_date: -1.0,
        due: 0.0,
        interval: 1.0,
        reps: 2,
        lapses: 0,
        desired_retention: 0.85,
        parameters: Arc::new(DEFAULT_PARAMETERS.to_vec()),
    }];
    let config = || {
        let mut config = SimulatorConfig {
            deck_size: 1,
            learn_span: 7,
            learn_limit: 0,
            review_limit: 9999,
            review_rating_prob: [0.0, 1.0, 0.0],
            ..Default::default()
        };
        install_review_time_cost_fn(&mut config, model.clone());
        config
    };
    let mut sequential_config = config();
    let parallel_config = config();
    let context = super::WorkloadSweepContext {
        params: &DEFAULT_PARAMETERS,
        cards: &cards,
        preset_router: None,
        model: model.as_ref(),
        blend_alpha_override: None,
        days_to_simulate: 7,
        split_workload_by_preset: false,
        fallback_preset_name: "Preset",
    };

    let sequential =
        super::simulate_workload_sweep_sequential(&mut sequential_config, &context).unwrap();
    let parallel = super::simulate_workload_sweep_parallel(&parallel_config, &context).unwrap();

    assert_eq!(parallel, sequential);
    assert_eq!(parallel.len(), super::workload_dr_count());
    assert!(!parallel.contains_key(&(super::WORKLOAD_MIN_DR - 1)));
    assert!(parallel.contains_key(&super::WORKLOAD_MIN_DR));
    assert!(parallel.contains_key(&super::WORKLOAD_MAX_DR));
}

fn dynamic_desired_retention_request() -> SimulateFsrsReviewRequest {
    SimulateFsrsReviewRequest {
        simulate_dynamic_desired_retention: true,
        fsrs_dynamic_desired_retention_params: vec![0.0; 15],
        fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
        fsrs_dynamic_desired_retention_avg_drs: vec![0.8, 0.9],
        fsrs_dynamic_desired_retention_min: 0.75,
        fsrs_dynamic_desired_retention_max: 0.95,
        max_interval: 36500,
        ..Default::default()
    }
}

#[test]
fn dynamic_desired_retention_request_builds_simulation_policy() {
    let request = dynamic_desired_retention_request();
    let dynamic_desired_retention = simulation_dynamic_desired_retention(&request)
        .unwrap()
        .unwrap();

    assert!(dynamic_desired_retention
        .dynamic_desired_retention
        .scheduling_target(0.85)
        .unwrap()
        .is_some());
}

#[test]
fn dynamic_desired_retention_empty_request_has_no_fallback_policy() {
    let request = SimulateFsrsReviewRequest {
        simulate_dynamic_desired_retention: true,
        ..Default::default()
    };

    assert!(simulation_dynamic_desired_retention(&request)
        .unwrap()
        .is_none());
}

#[test]
fn simulator_preset_router_uses_addon_overlay_dynamic_preset_for_matching_cards() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    NoteAdder::basic(&mut col)
        .fields(&["other", "back"])
        .add(&mut col);
    col.add_tags_to_notes(&[tagged_note.id], "adr")?;
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:adr".into(),
                name: "ADR".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: DEFAULT_PARAMETERS.to_vec(),
                desired_retention: 0.85,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                fsrs_dynamic_desired_retention_enabled: true,
                fsrs_dynamic_desired_retention_params: vec![0.0; 15],
                fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
                fsrs_dynamic_desired_retention_avg_drs: vec![0.8, 0.9],
                fsrs_dynamic_desired_retention_fsrs_eq_weights: vec![0.0, 15.0],
                fsrs_dynamic_desired_retention_fsrs_eq_drs: vec![0.95, 0.75],
                fsrs_dynamic_desired_retention_min: 0.75,
                fsrs_dynamic_desired_retention_max: 0.95,
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:adr".into(),
                preset_id: "addon:test:adr".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;
    let cards = col.all_cards_for_search("")?;
    let request = SimulateFsrsReviewRequest {
        simulate_dynamic_desired_retention: true,
        params: DEFAULT_PARAMETERS.to_vec(),
        max_interval: 36500,
        ..Default::default()
    };

    let router = col.simulation_preset_router(&request, &cards)?.unwrap();
    let tagged_card_id = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .unwrap()
        .id
        .0;

    assert!(router.fallback.dynamic_desired_retention.is_none());
    assert!(router.routes.is_empty());
    assert_eq!(router.presets_by_card.len(), 1);
    assert!(router.presets_by_card.contains_key(&tagged_card_id));

    let update_fn = router.card_update_fn(0.9)?;
    let dynamic_for_target = router
        .presets_by_card
        .get(&tagged_card_id)
        .unwrap()
        .dynamic_desired_retention
        .as_ref()
        .unwrap()
        .for_target(0.9)?
        .unwrap();
    assert!((dynamic_for_target.cost_weight - 1.0).abs() < 1e-5);
    let mut card = SimCard {
        id: tagged_card_id,
        difficulty: 5.0,
        stability: 10.0,
        interval: 10.0,
        desired_retention: 0.9,
        parameters: Arc::new(vec![0.0; DEFAULT_PARAMETERS.len()]),
        ..Default::default()
    };

    update_fn(&mut card, SimulatorCardUpdatePhase::BeforeMemoryUpdate);
    assert_eq!(card.parameters.as_slice(), DEFAULT_PARAMETERS.as_slice());

    update_fn(&mut card, SimulatorCardUpdatePhase::AfterMemoryUpdate);
    let expected = dynamic_for_target.policy.evaluate_retention(
        card.stability,
        card.difficulty,
        dynamic_for_target.cost_weight,
    );
    assert!((card.desired_retention - expected).abs() < 1e-6);

    Ok(())
}

#[test]
fn simulator_preset_router_uses_addon_params_when_dynamic_dr_toggle_is_off() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    NoteAdder::basic(&mut col)
        .fields(&["other", "back"])
        .add(&mut col);
    col.add_tags_to_notes(&[tagged_note.id], "fixed")?;
    let addon_params = vec![1.0; DEFAULT_PARAMETERS.len()];
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:fixed".into(),
                name: "Fixed".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: addon_params.clone(),
                desired_retention: 0.85,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                fsrs_dynamic_desired_retention_enabled: true,
                fsrs_dynamic_desired_retention_params: vec![0.0; 15],
                fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
                fsrs_dynamic_desired_retention_avg_drs: vec![0.8, 0.9],
                fsrs_dynamic_desired_retention_min: 0.75,
                fsrs_dynamic_desired_retention_max: 0.95,
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:fixed".into(),
                preset_id: "addon:test:fixed".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;
    let cards = col.all_cards_for_search("")?;
    let request = SimulateFsrsReviewRequest {
        simulate_dynamic_desired_retention: false,
        params: DEFAULT_PARAMETERS.to_vec(),
        max_interval: 36500,
        ..Default::default()
    };

    let router = col.simulation_preset_router(&request, &cards)?.unwrap();
    let tagged_card_id = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .unwrap()
        .id
        .0;

    let preset = router.presets_by_card.get(&tagged_card_id).unwrap();
    assert_eq!(preset.parameters.as_ref().unwrap().as_slice(), addon_params);
    assert!(preset.dynamic_desired_retention.is_none());

    let update_fn = router.card_update_fn(0.9)?;
    let mut card = SimCard {
        id: tagged_card_id,
        difficulty: 5.0,
        stability: 10.0,
        interval: 10.0,
        desired_retention: 0.75,
        parameters: Arc::new(DEFAULT_PARAMETERS.to_vec()),
        ..Default::default()
    };

    update_fn(&mut card, SimulatorCardUpdatePhase::BeforeMemoryUpdate);
    assert_eq!(card.parameters.as_slice(), addon_params);

    update_fn(&mut card, SimulatorCardUpdatePhase::AfterMemoryUpdate);
    assert_eq!(card.parameters.as_slice(), addon_params);
    assert_eq!(card.desired_retention, 0.9);

    Ok(())
}

#[test]
fn simulator_preset_router_scopes_simulator_rule_search() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    NoteAdder::basic(&mut col)
        .fields(&["other", "back"])
        .add(&mut col);
    col.add_tags_to_notes(&[tagged_note.id], "route")?;
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:route".into(),
                name: "Route".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.85,
                historical_retention: 0.9,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: Vec::new(),
            simulator_rules: vec![FsrsPresetSimulatorRule {
                preset_id: "addon:test:route".into(),
                search: Some("tag:route".into()),
                min_interval_days: Some(30.0),
                ..Default::default()
            }],
        },
    )?;
    let cards = col.all_cards_for_search("")?;
    let request = SimulateFsrsReviewRequest {
        simulate_dynamic_desired_retention: false,
        params: DEFAULT_PARAMETERS.to_vec(),
        max_interval: 36500,
        ..Default::default()
    };

    let router = col.simulation_preset_router(&request, &cards)?.unwrap();
    let tagged_card_id = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .unwrap()
        .id
        .0;
    let untagged_card_id = cards
        .iter()
        .find(|card| card.note_id != tagged_note.id)
        .unwrap()
        .id
        .0;

    let tagged_young = router
        .parameters_for_card_state(tagged_card_id, 0, 10.0)
        .unwrap();
    let tagged_mature = router
        .parameters_for_card_state(tagged_card_id, 0, 30.0)
        .unwrap();
    let untagged_mature = router
        .parameters_for_card_state(untagged_card_id, 0, 30.0)
        .unwrap();

    assert_eq!(tagged_young.as_slice(), DEFAULT_PARAMETERS.as_slice());
    assert_eq!(tagged_mature.as_slice(), vec![1.0; 21].as_slice());
    assert_eq!(untagged_mature.as_slice(), DEFAULT_PARAMETERS.as_slice());

    // The routed card uses FSRS-6's original scalar, while the fallback
    // uses FSRS-7's full state to calibrate the simulator's scalar.
    let state = crate::card::FsrsMemoryState {
        stability: 4.11,
        stability_internal: 10.0,
        stability_fast: Some(3.0),
        difficulty: 8.0,
    };
    for mut card in cards {
        card.ctype = crate::card::CardType::Review;
        card.queue = crate::card::CardQueue::Review;
        card.interval = 30;
        card.memory_state = Some(state);
        col.storage.update_card(&card)?;
    }
    let request = SimulateFsrsReviewRequest {
        easy_days_percentages: vec![1.0; 7],
        desired_retention: 0.9,
        ..request
    };
    let (_, converted, _) =
        col.simulate_request_to_config_inner(&request, true, |_, _, _, _, _| {})?;
    assert_eq!(converted.len(), 2);
    for card in converted {
        let params = if card.id == tagged_card_id {
            &tagged_mature
        } else {
            &untagged_mature
        };
        let model = fsrs::FSRS::new(params)?;
        let r = card.retention_on(card.last_date + model.s90(state.into()));
        assert!((r - 0.9).abs() < 1e-5, "{r}");
    }
    Ok(())
}

#[test]
fn simulator_preset_router_applies_dynamic_rule_by_reps() {
    let request = dynamic_desired_retention_request();
    let dynamic_desired_retention = simulation_dynamic_desired_retention(&request)
        .unwrap()
        .unwrap();
    let dynamic_for_target = dynamic_desired_retention.for_target(0.85).unwrap().unwrap();
    let fallback_parameters = Arc::new(vec![0.0; DEFAULT_PARAMETERS.len()]);
    let routed_parameters = Arc::new(DEFAULT_PARAMETERS.to_vec());
    let router = SimulationPresetRouter {
        fallback: SimulationPreset {
            name: "Fallback".into(),
            parameters: Some(fallback_parameters.clone()),
            dynamic_desired_retention: None,
        },
        presets_by_card: HashMap::new(),
        routes: vec![SimulationPresetRoute {
            card_ids: None,
            min_reps: Some(1),
            max_reps: None,
            min_interval_days: Some(5.0),
            max_interval_days: Some(20.0),
            preset: SimulationPreset {
                name: "Routed".into(),
                parameters: Some(routed_parameters.clone()),
                dynamic_desired_retention: Some(dynamic_desired_retention),
            },
        }],
    };
    let update_fn = router.card_update_fn(0.85).unwrap();
    let mut card = SimCard {
        difficulty: 5.0,
        stability: 10.0,
        reps: 0,
        interval: 10.0,
        ..Default::default()
    };

    update_fn(&mut card, SimulatorCardUpdatePhase::AfterMemoryUpdate);
    assert_eq!(card.desired_retention, 0.85);

    card.reps = 1;
    update_fn(&mut card, SimulatorCardUpdatePhase::BeforeMemoryUpdate);
    assert!(Arc::ptr_eq(&card.parameters, &routed_parameters));

    update_fn(&mut card, SimulatorCardUpdatePhase::AfterMemoryUpdate);
    let expected = dynamic_for_target.policy.evaluate_retention(
        card.stability,
        card.difficulty,
        dynamic_for_target.cost_weight,
    );
    assert!((card.desired_retention - expected).abs() < 1e-6);

    card.interval = 30.0;
    update_fn(&mut card, SimulatorCardUpdatePhase::BeforeMemoryUpdate);
    assert!(Arc::ptr_eq(&card.parameters, &fallback_parameters));
    update_fn(&mut card, SimulatorCardUpdatePhase::AfterMemoryUpdate);
    assert_eq!(card.desired_retention, 0.85);
}

#[test]
fn review_priority_fn_reflects_review_order() {
    let short_low_r = SimCard {
        id: 1,
        difficulty: 3.0,
        stability: 5.0,
        last_date: -5.0,
        due: -1.0,
        interval: 5.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.9,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let long_high_r = SimCard {
        id: 2,
        difficulty: 7.0,
        stability: 50.0,
        last_date: -5.0,
        due: -5.0,
        interval: 50.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.9,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };

    let interval_ascending =
        create_review_priority_fn(ReviewCardOrder::IntervalsAscending, 2).unwrap();
    assert!(interval_ascending(&short_low_r) < interval_ascending(&long_high_r));

    let interval_descending =
        create_review_priority_fn(ReviewCardOrder::IntervalsDescending, 2).unwrap();
    assert!(interval_descending(&short_low_r) > interval_descending(&long_high_r));

    let retrievability_ascending =
        create_review_priority_fn(ReviewCardOrder::RetrievabilityAscending, 2).unwrap();
    assert!(retrievability_ascending(&short_low_r) < retrievability_ascending(&long_high_r));

    let retrievability_descending =
        create_review_priority_fn(ReviewCardOrder::RetrievabilityDescending, 2).unwrap();
    assert!(retrievability_descending(&short_low_r) > retrievability_descending(&long_high_r));
}

#[test]
fn review_priority_changes_limited_workload_simulation() {
    let short = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 10.0,
        last_date: -10.0,
        due: -1.0,
        interval: 10.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.9,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let long = SimCard {
        id: 2,
        difficulty: 5.0,
        stability: 50.0,
        last_date: -50.0,
        due: -5.0,
        interval: 50.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.9,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let cards = vec![short, long];
    let mut ascending_config = SimulatorConfig {
        deck_size: cards.len(),
        learn_span: 1,
        learn_limit: 0,
        review_limit: 1,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    ascending_config.review_priority_fn =
        create_review_priority_fn(ReviewCardOrder::IntervalsAscending, cards.len());
    let mut descending_config = SimulatorConfig {
        deck_size: cards.len(),
        learn_span: 1,
        learn_limit: 0,
        review_limit: 1,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    descending_config.review_priority_fn =
        create_review_priority_fn(ReviewCardOrder::IntervalsDescending, cards.len());

    let ascending = simulate_workload_for_desired_retention(
        &ascending_config,
        &DEFAULT_PARAMETERS,
        &cards,
        0.9,
        None,
    )
    .unwrap();
    let descending = simulate_workload_for_desired_retention(
        &descending_config,
        &DEFAULT_PARAMETERS,
        &cards,
        0.9,
        None,
    )
    .unwrap();

    assert_eq!(ascending.cards[0].last_date, 0.0);
    assert_eq!(ascending.cards[1].last_date, -50.0);
    assert_eq!(descending.cards[0].last_date, -10.0);
    assert_eq!(descending.cards[1].last_date, 0.0);
}

#[test]
fn grade_matrix_uses_per_grade_regression() {
    let samples = vec![
        (0.9, 5.0, 2.0, 5.0, 1, 30.0),
        (0.9, 5.0, 2.0, 5.0, 2, 20.0),
        (0.9, 5.0, 2.0, 5.0, 3, 10.0),
        (0.9, 5.0, 2.0, 5.0, 4, 5.0),
        (0.8, 5.0, 2.0, 5.0, 1, 33.0),
        (0.8, 5.0, 2.0, 5.0, 2, 23.0),
        (0.8, 5.0, 2.0, 5.0, 3, 13.0),
        (0.8, 5.0, 2.0, 5.0, 4, 8.0),
        (0.7, 5.0, 2.0, 5.0, 1, 36.0),
        (0.7, 5.0, 2.0, 5.0, 2, 26.0),
        (0.7, 5.0, 2.0, 5.0, 3, 16.0),
        (0.7, 5.0, 2.0, 5.0, 4, 11.0),
    ];
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &samples,
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let [again, hard, good, easy] = model.grade_flattened();
    let rb = HelpMeDecideReviewTimeModel::r_bucket(0.9);
    let idx = rb;
    assert!(again[idx] > hard[idx]);
    assert!(hard[idx] > good[idx]);
    assert!(good[idx] > easy[idx]);
}

#[test]
fn sample_count_matrix_tracks_observed_samples() {
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &[(0.9, 5.0, 2.0, 5.0, 1, 30.0), (0.9, 5.0, 2.0, 5.0, 3, 10.0)],
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let rb = HelpMeDecideReviewTimeModel::r_bucket(0.9);
    let counts = model.sample_counts_flattened();
    assert_eq!(counts[rb], 2);
}

#[test]
fn review_time_model_falls_back_to_constant_with_single_sample() {
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &[(0.7, 12.0, 2.0, 5.0, 2, 9.0)],
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    assert!((model.cost_for(0.2, 0.0, 2.0, 5.0, 2) - 9.0).abs() < 0.0001);
    assert!((model.cost_for(0.9, 0.0, 2.0, 5.0, 2) - 9.0).abs() < 0.0001);
}

#[test]
fn review_time_model_uses_stability_factor() {
    let model = synthetic_fail_model();
    let low_s = model.cost_for(0.8, 5.0, 2.0, 6.0, 1);
    let high_s = model.cost_for(0.8, 9.0, 2.0, 6.0, 1);
    assert!(high_s > low_s);
}

#[test]
fn review_time_model_uses_repetition_factor() {
    let model = synthetic_fail_model();
    let low_reps = model.cost_for(0.8, 7.0, 1.0, 6.0, 1);
    let high_reps = model.cost_for(0.8, 7.0, 4.0, 6.0, 1);
    assert!(high_reps > low_reps);
}

#[test]
fn review_time_model_review_cost_uses_card_repetitions() {
    let model = synthetic_fail_model();
    let low_reps = model.review_cost_for_rating(0.8, 7.0, 1.0, 6.0, 1);
    let high_reps = model.review_cost_for_rating(0.8, 7.0, 4.0, 6.0, 1);
    assert!(high_reps > low_reps);
}

#[test]
fn review_time_cost_fn_uses_simulated_card_repetitions() {
    let mut config = SimulatorConfig::default();
    install_review_time_cost_fn(&mut config, Arc::new(synthetic_fail_model()));
    let cost_fn = config.review_rating_cost_fn.as_ref().unwrap();
    let low_reps = SimCard {
        stability: 7.0,
        difficulty: 6.0,
        reps: 1,
        ..Default::default()
    };
    let high_reps = SimCard {
        reps: 4,
        ..low_reps.clone()
    };

    assert!(cost_fn(&high_reps, 1, 0.8) > cost_fn(&low_reps, 1, 0.8));
}

#[test]
fn review_time_model_uses_difficulty_factor() {
    let model = synthetic_fail_model();
    let low_d = model.cost_for(0.8, 7.0, 2.0, 5.0, 1);
    let high_d = model.cost_for(0.8, 7.0, 2.0, 8.0, 1);
    assert!(high_d > low_d);
}

#[test]
fn grade_weights_default_to_uniform_without_transitions() {
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &[
            (0.8, 5.0, 2.0, 5.0, 1, 20.0),
            (0.8, 5.0, 2.0, 5.0, 2, 20.0),
            (0.8, 5.0, 2.0, 5.0, 2, 20.0),
            (0.8, 5.0, 2.0, 5.0, 3, 20.0),
        ],
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let weights = model.grade_weights();
    assert!((weights[0] - 0.25).abs() < 1e-6);
    assert!((weights[1] - 0.25).abs() < 1e-6);
    assert!((weights[2] - 0.25).abs() < 1e-6);
    assert!((weights[3] - 0.25).abs() < 1e-6);
}

#[test]
fn transition_probabilities_and_weights_follow_observed_chain() {
    let transitions = [
        [0, 0, 0, 0],
        [0, 0, 2, 0], // Hard -> Good
        [0, 0, 0, 3], // Good -> Easy
        [4, 0, 0, 0], /* Easy -> Again
                       * Again row has no outgoing transitions in this synthetic example. */
    ];
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &[(0.8, 5.0, 2.0, 5.0, 2, 20.0)],
        transitions,
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let probs = model.transition_probs_flattened();
    // Hard->Good = 1.0
    assert!((probs[6] - 1.0).abs() < 1e-6);
    // Good->Easy = 1.0
    assert!((probs[2 * 4 + 3] - 1.0).abs() < 1e-6);
    // Easy->Again = 1.0
    assert!((probs[3 * 4] - 1.0).abs() < 1e-6);
    let success_probs = model.success_review_rating_prob([0.2, 0.6, 0.2]);
    let sum = success_probs.iter().sum::<f32>();
    assert!((sum - 1.0).abs() < 1e-6);
}

#[test]
fn success_grade_probability_depends_on_r_bucket() {
    let mut samples = Vec::new();
    for _ in 0..20 {
        samples.push((0.95, 5.0, 3.0, 5.0, 4, 8.0));
        samples.push((0.95, 5.0, 3.0, 5.0, 3, 9.0));
        samples.push((0.60, 5.0, 3.0, 5.0, 2, 12.0));
        samples.push((0.60, 5.0, 3.0, 5.0, 3, 10.0));
    }
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &samples,
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let p_hi = model.success_review_rating_prob_for_retrievability(0.95, [0.2, 0.6, 0.2], None);
    let p_lo = model.success_review_rating_prob_for_retrievability(0.60, [0.2, 0.6, 0.2], None);
    // Easy at high R should exceed easy at low R.
    assert!(p_hi[2] > p_lo[2]);
    // Hard at low R should exceed hard at high R.
    assert!(p_lo[0] > p_hi[0]);
}

#[test]
fn success_grade_probs_shrink_sparse_buckets_to_neighbor_trend() {
    let mut samples = Vec::new();
    // Neighboring buckets around low-R with stable ~20/80 hard/good split.
    for _ in 0..200 {
        samples.push((0.35, 5.0, 3.0, 5.0, 2, 12.0));
        samples.push((0.35, 5.0, 3.0, 5.0, 3, 10.0));
        samples.push((0.35, 5.0, 3.0, 5.0, 3, 10.0));
        samples.push((0.35, 5.0, 3.0, 5.0, 3, 10.0));
        samples.push((0.45, 5.0, 3.0, 5.0, 2, 12.0));
        samples.push((0.45, 5.0, 3.0, 5.0, 3, 10.0));
        samples.push((0.45, 5.0, 3.0, 5.0, 3, 10.0));
        samples.push((0.45, 5.0, 3.0, 5.0, 3, 10.0));
    }
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &samples,
        no_transitions(),
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let rb_sparse = HelpMeDecideReviewTimeModel::r_bucket(0.25);
    let probs = model.success_grade_probs_flattened();
    let p_hard_sparse = probs[rb_sparse * 3];
    let p_good_sparse = probs[rb_sparse * 3 + 1];
    // Should follow neighboring trend instead of defaulting to 1/3,1/3,1/3.
    assert!(p_hard_sparse < 0.30);
    assert!(p_good_sparse > 0.60);
}

#[test]
fn success_grade_blend_alpha_override_works() {
    let transitions = [
        [0, 0, 0, 0],
        [0, 0, 10, 0], // Hard -> Good
        [0, 0, 0, 10], // Good -> Easy
        [10, 0, 0, 0], // Easy -> Again
    ];
    let mut samples = Vec::new();
    for _ in 0..20 {
        // High-R mostly Easy in bucket model
        samples.push((0.95, 5.0, 3.0, 5.0, 4, 8.0));
        samples.push((0.95, 5.0, 3.0, 5.0, 4, 8.0));
        samples.push((0.95, 5.0, 3.0, 5.0, 2, 12.0));
    }
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &samples,
        transitions,
        false,
        [1.0, 1.0, 1.0, 1.0],
    );
    let p_r_only =
        model.success_review_rating_prob_for_retrievability(0.95, [0.2, 0.6, 0.2], Some(0.0));
    let p_t_only =
        model.success_review_rating_prob_for_retrievability(0.95, [0.2, 0.6, 0.2], Some(1.0));
    // R-only should prefer Easy, transition-only prior should lean away from Hard
    // in this setup.
    assert!(p_r_only[2] > p_r_only[0]);
    assert!(p_t_only[1] >= p_t_only[0]);
}

#[test]
fn monotonic_toggle_enforces_hard_and_easy_trends() {
    let mut samples = Vec::new();
    // Intentionally noisy pattern across neighboring buckets.
    for _ in 0..120 {
        samples.push((0.62, 5.0, 3.0, 5.0, 2, 12.0)); // hard
        samples.push((0.62, 5.0, 3.0, 5.0, 3, 10.0)); // good
        samples.push((0.58, 5.0, 3.0, 5.0, 3, 10.0)); // good-heavy lower R
        samples.push((0.58, 5.0, 3.0, 5.0, 4, 8.0)); // easy noise
    }
    let model = HelpMeDecideReviewTimeModel::from_samples(
        &samples,
        no_transitions(),
        true,
        [1.0, 1.0, 1.0, 1.0],
    );
    let probs = model.success_grade_probs_flattened();
    for rb in 1..R_BUCKET_COUNT {
        let hard_prev = probs[(rb - 1) * 3];
        let hard_cur = probs[rb * 3];
        let easy_prev = probs[(rb - 1) * 3 + 2];
        let easy_cur = probs[rb * 3 + 2];
        // As R decreases with rb index, hard should not go down and easy should not go
        // up.
        assert!(hard_cur + 1e-6 >= hard_prev);
        assert!(easy_cur <= easy_prev + 1e-6);
    }
}

#[test]
fn repetition_filter_for_regression_is_2_to_30_inclusive() {
    assert!(!include_repetitions_in_regression(1.0));
    assert!(include_repetitions_in_regression(2.0));
    assert!(include_repetitions_in_regression(30.0));
    assert!(!include_repetitions_in_regression(31.0));
}

#[test]
fn review_repetition_counter_uses_review_events_only() {
    let mut prior_review_repetitions = 0;
    assert_eq!(
        consume_review_repetition(&mut prior_review_repetitions, false),
        None
    );
    assert_eq!(
        consume_review_repetition(&mut prior_review_repetitions, true),
        Some(0.0)
    );
    assert_eq!(
        consume_review_repetition(&mut prior_review_repetitions, false),
        None
    );
    assert_eq!(
        consume_review_repetition(&mut prior_review_repetitions, true),
        Some(1.0)
    );
    assert_eq!(
        consume_review_repetition(&mut prior_review_repetitions, true),
        Some(2.0)
    );
}

#[test]
fn simulation_overrides_card_desired_retention_with_request_value() {
    let mut card = Card {
        desired_retention: Some(0.75),
        ..Default::default()
    };
    apply_simulation_desired_retention(&mut card, 0.9);
    assert_eq!(card.desired_retention, Some(0.9));
}

#[test]
fn empty_simulation_params_keep_fsrs6_defaults() -> crate::error::Result<()> {
    let config = SimulatorConfig {
        deck_size: 10,
        learn_span: 30,
        ..Default::default()
    };
    let empty = simulate_workload_for_desired_retention(&config, &[], &[], 0.9, None)?;
    let explicit = simulate_workload_for_desired_retention(
        &config,
        &fsrs::FSRS6_DEFAULT_PARAMETERS,
        &[],
        0.9,
        None,
    )?;

    assert!(empty.review_cnt_per_day.iter().sum::<usize>() > 0);
    assert_eq!(empty.review_cnt_per_day, explicit.review_cnt_per_day);
    assert_eq!(empty.memorized_cnt_per_day, explicit.memorized_cnt_per_day);
    Ok(())
}

#[test]
fn simulation_overrides_existing_sim_cards_for_each_workload_dr() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 365,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 100.0,
        last_date: -10.0,
        due: 0.0,
        interval: 10.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.95,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let cards = vec![card];

    let low_dr =
        simulate_workload_for_desired_retention(&config, &DEFAULT_PARAMETERS, &cards, 0.6, None)
            .unwrap();
    let high_dr =
        simulate_workload_for_desired_retention(&config, &DEFAULT_PARAMETERS, &cards, 0.9, None)
            .unwrap();

    let low_reviews = low_dr.review_cnt_per_day.iter().sum::<usize>();
    let high_reviews = high_dr.review_cnt_per_day.iter().sum::<usize>();
    let low_interval = low_dr.cards[0].interval;
    let high_interval = high_dr.cards[0].interval;
    assert!(
        low_reviews <= high_reviews,
        "lower DR should not increase reviews when existing cards are overridden per DR"
    );
    assert!(
        low_interval > high_interval,
        "lower DR should produce longer intervals when existing cards are overridden per DR"
    );
}

#[test]
fn dynamic_desired_retention_out_of_range_uses_fixed_workload_simulation() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 365,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 100.0,
        last_date: -10.0,
        due: 0.0,
        interval: 10.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.9,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let cards = vec![card];
    let request = dynamic_desired_retention_request();
    let preset_router = SimulationPresetRouter {
        fallback: simulation_fallback_preset(&request).unwrap(),
        presets_by_card: HashMap::new(),
        routes: Vec::new(),
    };

    let fixed =
        simulate_workload_for_desired_retention(&config, &DEFAULT_PARAMETERS, &cards, 0.95, None)
            .unwrap();
    let dynamic_fallback = simulate_workload_for_desired_retention(
        &config,
        &DEFAULT_PARAMETERS,
        &cards,
        0.95,
        Some(&preset_router),
    )
    .unwrap();

    assert_eq!(
        fixed.review_cnt_per_day,
        dynamic_fallback.review_cnt_per_day
    );
    assert_eq!(fixed.learn_cnt_per_day, dynamic_fallback.learn_cnt_per_day);
    assert_eq!(fixed.cost_per_day, dynamic_fallback.cost_per_day);
}

#[test]
fn dynamic_desired_retention_toggle_changes_workload_simulation() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 1,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 10.0,
        last_date: -1.0,
        due: 0.0,
        interval: 1.0,
        reps: 0,
        lapses: 0,
        desired_retention: 0.85,
        parameters: std::sync::Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let cards = vec![card];
    let request = SimulateFsrsReviewRequest {
        fsrs_dynamic_desired_retention_fixed_target_weights: vec![1024.0],
        fsrs_dynamic_desired_retention_fixed_target_drs: vec![0.9],
        ..dynamic_desired_retention_request()
    };
    let preset_router = SimulationPresetRouter {
        fallback: simulation_fallback_preset(&request).unwrap(),
        presets_by_card: HashMap::new(),
        routes: Vec::new(),
    };
    let dynamic_for_target = preset_router
        .fallback
        .dynamic_desired_retention
        .as_ref()
        .unwrap()
        .for_target(0.85)
        .unwrap()
        .unwrap();
    assert_eq!(dynamic_for_target.cost_weight, 1024.0);
    assert!(
        dynamic_for_target
            .policy
            .evaluate_retention(10.0, 5.0, dynamic_for_target.cost_weight)
            < 0.85
    );

    let fixed =
        simulate_workload_for_desired_retention(&config, &DEFAULT_PARAMETERS, &cards, 0.85, None)
            .unwrap();
    let dynamic = simulate_workload_for_desired_retention(
        &config,
        &DEFAULT_PARAMETERS,
        &cards,
        0.85,
        Some(&preset_router),
    )
    .unwrap();

    assert_ne!(fixed.cards[0].interval, dynamic.cards[0].interval);
}

fn simulate_summary_with_full_router_update_fn(
    config: &SimulatorConfig,
    params: &[f32],
    cards: &[SimCard],
    desired_retention: f32,
    preset_router: &SimulationPresetRouter,
) -> fsrs::SimulationSummaryResult {
    let mut cards_for_dr = cards.to_vec();
    super::apply_simulation_desired_retention_to_cards(&mut cards_for_dr, desired_retention);
    let card_update_fn = preset_router.card_update_fn(desired_retention).unwrap();
    fsrs::simulate_summary_with_card_update_fn(
        config,
        params,
        desired_retention,
        None,
        Some(cards_for_dr),
        &card_update_fn,
    )
    .unwrap()
}

fn assert_summary_result_matches(
    left: &fsrs::SimulationSummaryResult,
    right: &fsrs::SimulationSummaryResult,
) {
    assert_eq!(left.memorized, right.memorized);
    assert_eq!(left.review_count, right.review_count);
    assert_eq!(left.learn_count, right.learn_count);
    assert_eq!(left.cost, right.cost);
    assert_eq!(left.cards.len(), right.cards.len());
}

#[test]
fn fixed_no_route_preset_router_skips_card_update_fn_without_changing_summary() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 30,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let parameters = Arc::new(DEFAULT_PARAMETERS.to_vec());
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 10.0,
        last_date: -1.0,
        due: 0.0,
        interval: 1.0,
        reps: 1,
        lapses: 0,
        desired_retention: 0.8,
        parameters: parameters.clone(),
    };
    let router = SimulationPresetRouter {
        fallback: SimulationPreset {
            name: "Fallback".into(),
            parameters: Some(Arc::new(DEFAULT_PARAMETERS.to_vec())),
            dynamic_desired_retention: None,
        },
        presets_by_card: HashMap::from([(
            1,
            SimulationPreset {
                name: "Card preset".into(),
                parameters: Some(parameters),
                dynamic_desired_retention: None,
            },
        )]),
        routes: Vec::new(),
    };

    assert!(router.card_update_fn_for_simulation(0.9).unwrap().is_none());
    let fast = super::simulate_workload_summary_for_desired_retention(
        &config,
        &DEFAULT_PARAMETERS,
        std::slice::from_ref(&card),
        0.9,
        Some(&router),
    )
    .unwrap();
    let full = simulate_summary_with_full_router_update_fn(
        &config,
        &DEFAULT_PARAMETERS,
        &[card],
        0.9,
        &router,
    );

    assert_summary_result_matches(&fast, &full);
}

#[test]
fn dynamic_no_route_preset_router_uses_static_adr_update_fn_without_changing_summary() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 30,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 10.0,
        last_date: -1.0,
        due: 0.0,
        interval: 1.0,
        reps: 1,
        lapses: 0,
        desired_retention: 0.8,
        parameters: Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let request = SimulateFsrsReviewRequest {
        fsrs_dynamic_desired_retention_fixed_target_weights: vec![1024.0],
        fsrs_dynamic_desired_retention_fixed_target_drs: vec![0.9],
        ..dynamic_desired_retention_request()
    };
    let router = SimulationPresetRouter {
        fallback: simulation_fallback_preset(&request).unwrap(),
        presets_by_card: HashMap::new(),
        routes: Vec::new(),
    };

    assert!(router
        .card_update_fn_for_simulation(0.85)
        .unwrap()
        .is_some());
    let fast = super::simulate_workload_summary_for_desired_retention(
        &config,
        &DEFAULT_PARAMETERS,
        std::slice::from_ref(&card),
        0.85,
        Some(&router),
    )
    .unwrap();
    let full = simulate_summary_with_full_router_update_fn(
        &config,
        &DEFAULT_PARAMETERS,
        &[card],
        0.85,
        &router,
    );

    assert_summary_result_matches(&fast, &full);
}

#[test]
fn split_workload_attributes_reviews_to_active_preset_at_each_rep() {
    let config = SimulatorConfig {
        deck_size: 1,
        learn_span: 90,
        learn_limit: 0,
        review_limit: 9999,
        review_rating_prob: [0.0, 1.0, 0.0],
        ..Default::default()
    };
    let card = SimCard {
        id: 1,
        difficulty: 5.0,
        stability: 5.0,
        last_date: -1.0,
        due: 0.0,
        interval: 1.0,
        reps: 1,
        lapses: 0,
        desired_retention: 0.9,
        parameters: Arc::new(DEFAULT_PARAMETERS.to_vec()),
    };
    let router = SimulationPresetRouter {
        fallback: SimulationPreset {
            name: "Fallback".into(),
            parameters: Some(Arc::new(DEFAULT_PARAMETERS.to_vec())),
            dynamic_desired_retention: None,
        },
        presets_by_card: HashMap::new(),
        routes: vec![SimulationPresetRoute {
            card_ids: None,
            min_reps: Some(2),
            max_reps: None,
            min_interval_days: None,
            max_interval_days: None,
            preset: SimulationPreset {
                name: "Routed".into(),
                parameters: Some(Arc::new(DEFAULT_PARAMETERS.to_vec())),
                dynamic_desired_retention: None,
            },
        }],
    };

    let (result, split) = super::simulate_workload_split_summary_for_desired_retention(
        &config,
        &DEFAULT_PARAMETERS,
        std::slice::from_ref(&card),
        0.9,
        Some(&router),
        90,
        "Fallback",
    )
    .unwrap();

    assert!(split["Fallback"].review_count > 0);
    assert!(split["Routed"].review_count > 0);
    assert_eq!(
        split.values().map(|point| point.review_count).sum::<u32>(),
        result.review_count as u32
    );
    assert_eq!(
        split.values().map(|point| point.learn_count).sum::<u32>(),
        result.learn_count as u32
    );
    assert!((split.values().map(|point| point.cost).sum::<f32>() - result.cost).abs() < 1e-3);
}

#[test]
fn apply_simulation_desired_retention_overrides_all_sim_cards() {
    let mut cards = vec![
        SimCard {
            desired_retention: 0.8,
            ..Default::default()
        },
        SimCard {
            desired_retention: 0.95,
            ..Default::default()
        },
    ];
    apply_simulation_desired_retention_to_cards(&mut cards, 0.7);
    assert!(cards
        .iter()
        .all(|c| (c.desired_retention - 0.7).abs() < 1e-6));
}
