// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use fsrs::FSRS6_DEFAULT_PARAMETERS;
use itertools::Itertools;

use super::*;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::deckconfig::DeckConfigId;
use crate::revlog::RevlogEntry;
use crate::scheduler::fsrs::memory_state::fsrs_current_retrievability_for_params;
use crate::tests::NoteAdder;

#[test]
fn empty_addon_params_resolve_defaults_for_selected_version() -> Result<()> {
    for (version, expected) in [
        (AddonFsrsVersion::Seven, DEFAULT_PARAMETERS.as_slice()),
        (AddonFsrsVersion::Six, FSRS6_DEFAULT_PARAMETERS.as_slice()),
    ] {
        let preset = AddonFsrsPreset {
            id: "addon:defaults".into(),
            fsrs_version: version,
            ..Default::default()
        }
        .into_fsrs_preset()?;

        assert_eq!(preset.params, expected);
        assert_eq!(preset.fsrs()?.version(), FSRS::new(expected)?.version());
    }
    Ok(())
}

#[test]
fn fsrs_preset_is_derived_from_deck_config() -> Result<()> {
    let mut col = Collection::new();
    let params = vec![2.0; 21];
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Six as i32;
        config.fsrs_params_6 = params.clone();
        config.desired_retention = 0.82;
        config.historical_retention = 0.73;
        config.ignore_revlogs_before_date = "2024-01-02".into();
    });
    NoteAdder::basic(&mut col).add(&mut col);

    let card = col.get_first_card();
    let preset = col.fsrs_preset_for_card(&card)?;

    assert_eq!(preset.id, FsrsPresetId::DeckConfig(DeckConfigId(1)));
    assert_eq!(preset.fsrs_version, FsrsVersion::Six);
    assert_eq!(preset.params, params);
    assert_eq!(preset.desired_retention, 0.82);
    assert_eq!(preset.historical_retention, 0.73);
    assert_eq!(preset.ignore_revlogs_before_date, "2024-01-02");
    Ok(())
}

#[test]
fn only_metrics_fall_back_to_default_for_broken_home_decks() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| config.desired_retention = 0.85);
    let filtered = crate::tests::DeckAdder::new("Filtered")
        .filtered(true)
        .add(&mut col);
    let mut broken = col.get_or_create_normal_deck("Missing preset")?;
    broken.normal_mut()?.config_id = 999;
    broken.normal_mut()?.desired_retention = Some(0.8);
    col.add_or_update_deck(&mut broken)?;
    let cards = [
        Card {
            id: CardId(1),
            deck_id: filtered.id,
            original_deck_id: DeckId(999),
            ..Default::default()
        },
        Card {
            id: CardId(2),
            deck_id: filtered.id,
            ..Default::default()
        },
        Card {
            id: CardId(3),
            deck_id: broken.id,
            ..Default::default()
        },
    ];
    let batch = col.fsrs_presets_for_cards_in_batch(
        &cards.iter().map(FsrsPresetCard::from).collect::<Vec<_>>(),
        MissingHomePreset::UseDefault,
    )?;
    for (card, target) in cards.iter().zip([0.85, 0.85, 0.8]) {
        let direct = col.fsrs_metric_preset_for_card(card)?;
        for preset in [&direct, batch[&card.id].as_ref()] {
            assert_eq!(preset.id, FsrsPresetId::DeckConfig(DeckConfigId(1)));
            assert_eq!(preset.desired_retention, target);
        }
        assert!(col.fsrs_preset_for_card(card).is_err());
    }
    Ok(())
}

#[test]
fn fsrs_preset_batch_preserves_home_deck_retention_overrides() -> Result<()> {
    let mut col = Collection::new();
    let mut lower = col.get_or_create_normal_deck("Lower")?;
    lower.normal_mut()?.desired_retention = Some(0.8);
    col.add_or_update_deck(&mut lower)?;
    let mut higher = col.get_or_create_normal_deck("Higher")?;
    higher.normal_mut()?.desired_retention = Some(0.95);
    col.add_or_update_deck(&mut higher)?;
    assert_eq!(lower.config_id(), higher.config_id());

    let cards = [
        Card {
            id: CardId(1),
            deck_id: lower.id,
            ..Default::default()
        },
        Card {
            id: CardId(2),
            deck_id: higher.id,
            ..Default::default()
        },
        Card {
            id: CardId(3),
            deck_id: higher.id,
            original_deck_id: lower.id,
            ..Default::default()
        },
    ];
    let presets = col.fsrs_presets_for_cards_in_batch(
        &cards.iter().map(FsrsPresetCard::from).collect::<Vec<_>>(),
        MissingHomePreset::Error,
    )?;
    let targets = cards
        .iter()
        .map(|card| presets[&card.id].desired_retention)
        .collect::<Vec<_>>();
    assert_eq!(targets, vec![0.8, 0.95, 0.8]);

    lower.normal_mut()?.desired_retention = Some(0.85);
    col.add_or_update_deck(&mut lower)?;
    let presets = col.fsrs_presets_for_cards_in_batch(
        &cards.iter().map(FsrsPresetCard::from).collect::<Vec<_>>(),
        MissingHomePreset::Error,
    )?;
    let targets = cards
        .iter()
        .map(|card| presets[&card.id].desired_retention)
        .collect::<Vec<_>>();
    assert_eq!(targets, vec![0.85, 0.95, 0.85]);
    Ok(())
}

#[test]
fn dynamic_desired_retention_is_fsrs7_only() -> Result<()> {
    let mut col = Collection::new();
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Six as i32;
        config.fsrs_dynamic_desired_retention_enabled = true;
        config.fsrs_dynamic_desired_retention_params = vec![0.0; 15];
        config.fsrs_dynamic_desired_retention_weights = vec![0.0, 15.0];
        config.fsrs_dynamic_desired_retention_avg_drs = vec![0.9, 0.8];
        config.fsrs_dynamic_desired_retention_min = 0.75;
        config.fsrs_dynamic_desired_retention_max = 0.95;
    });
    NoteAdder::basic(&mut col).add(&mut col);

    let card = col.get_first_card();
    let preset = col.fsrs_preset_for_card(&card)?;

    assert_eq!(preset.fsrs_version, FsrsVersion::Six);
    assert!(preset.dynamic_desired_retention.is_none());
    Ok(())
}

#[test]
fn addon_fsrs_preset_uses_dynamic_desired_retention_fields() -> Result<()> {
    let preset = AddonFsrsPreset {
        id: "addon:test:dynamic-dr".into(),
        name: "Dynamic DR".into(),
        fsrs_version: AddonFsrsVersion::Seven,
        params: vec![2.0; 34],
        desired_retention: 0.82,
        historical_retention: 0.72,
        ignore_revlogs_before_date: String::new(),
        fsrs_dynamic_desired_retention_enabled: true,
        fsrs_dynamic_desired_retention_params: vec![0.0; 15],
        fsrs_dynamic_desired_retention_weights: vec![0.0, 15.0],
        fsrs_dynamic_desired_retention_avg_drs: vec![0.9, 0.8],
        fsrs_dynamic_desired_retention_fsrs_eq_weights: vec![0.0, 15.0],
        fsrs_dynamic_desired_retention_fsrs_eq_drs: vec![0.91, 0.82],
        fsrs_dynamic_desired_retention_fixed_target_weights: vec![64.0, 16.0],
        fsrs_dynamic_desired_retention_fixed_target_drs: vec![0.8, 0.9],
        fsrs_dynamic_desired_retention_min: 0.3,
        fsrs_dynamic_desired_retention_max: 0.995,
        fsrs_dynamic_desired_retention_clamp: false,
    }
    .into_fsrs_preset()?;

    let dynamic_dr = preset.dynamic_desired_retention.unwrap();
    assert_eq!(
        dynamic_dr.fixed_target_calibration(),
        &[(64.0, 0.8), (16.0, 0.9)]
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_exposes_simulator_rules() -> Result<()> {
    let mut col = Collection::new();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:rep-route".into(),
                name: "Rep Route".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: Vec::new(),
            simulator_rules: vec![FsrsPresetSimulatorRule {
                preset_id: "addon:test:rep-route".into(),
                search: Some("tag:medical".into()),
                min_reps: Some(3),
                max_reps: Some(7),
                min_interval_days: Some(10.0),
                max_interval_days: Some(30.0),
            }],
        },
    )?;

    let routes = col.fsrs_preset_simulator_rules()?;
    assert_eq!(routes.len(), 1);
    assert_eq!(routes[0].0.search.as_deref(), Some("tag:medical"));
    assert_eq!(routes[0].0.min_reps, Some(3));
    assert_eq!(routes[0].0.max_reps, Some(7));
    assert_eq!(routes[0].0.min_interval_days, Some(10.0));
    assert_eq!(routes[0].0.max_interval_days, Some(30.0));
    assert_eq!(
        routes[0].1.id,
        FsrsPresetId::Addon("addon:test:rep-route".into())
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_rejects_invalid_simulator_rule_bounds() {
    let mut col = Collection::new();
    let result = col.build_fsrs_preset_overlay_cache_from_overlay(FsrsPresetOverlay {
        presets: vec![AddonFsrsPreset {
            id: "addon:test:rep-route".into(),
            name: "Rep Route".into(),
            fsrs_version: AddonFsrsVersion::Six,
            params: vec![1.0; 21],
            desired_retention: 0.81,
            historical_retention: 0.71,
            ignore_revlogs_before_date: String::new(),
            ..Default::default()
        }],
        rules: Vec::new(),
        simulator_rules: vec![FsrsPresetSimulatorRule {
            preset_id: "addon:test:rep-route".into(),
            min_reps: Some(8),
            max_reps: Some(7),
            ..Default::default()
        }],
    });

    assert!(result.is_err());
}

#[test]
fn fsrs_preset_overlay_rejects_invalid_simulator_rule_interval_bounds() {
    let mut col = Collection::new();
    let result = col.build_fsrs_preset_overlay_cache_from_overlay(FsrsPresetOverlay {
        presets: vec![AddonFsrsPreset {
            id: "addon:test:interval-route".into(),
            name: "Interval Route".into(),
            fsrs_version: AddonFsrsVersion::Six,
            params: vec![1.0; 21],
            desired_retention: 0.81,
            historical_retention: 0.71,
            ignore_revlogs_before_date: String::new(),
            ..Default::default()
        }],
        rules: Vec::new(),
        simulator_rules: vec![FsrsPresetSimulatorRule {
            preset_id: "addon:test:interval-route".into(),
            min_interval_days: Some(30.0),
            max_interval_days: Some(10.0),
            ..Default::default()
        }],
    });

    assert!(result.is_err());
}

#[test]
fn fsrs_preset_overlay_rejects_invalid_simulator_rule_search() {
    let mut col = Collection::new();
    let result = col.build_fsrs_preset_overlay_cache_from_overlay(FsrsPresetOverlay {
        presets: vec![AddonFsrsPreset {
            id: "addon:test:route".into(),
            name: "Route".into(),
            fsrs_version: AddonFsrsVersion::Six,
            params: vec![1.0; 21],
            desired_retention: 0.81,
            historical_retention: 0.71,
            ignore_revlogs_before_date: String::new(),
            ..Default::default()
        }],
        rules: Vec::new(),
        simulator_rules: vec![FsrsPresetSimulatorRule {
            preset_id: "addon:test:route".into(),
            search: Some("prop:r>0.9".into()),
            ..Default::default()
        }],
    });

    assert!(result.is_err());
}

#[test]
fn fsrs_preset_overlay_uses_first_matching_rule() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col)
        .fields(&["front", "back"])
        .add(&mut col);
    let card = col.get_first_card();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![
                AddonFsrsPreset {
                    id: "addon:test:first".into(),
                    name: "First".into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: vec![1.0; 21],
                    desired_retention: 0.81,
                    historical_retention: 0.71,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                },
                AddonFsrsPreset {
                    id: "addon:test:second".into(),
                    name: "Second".into(),
                    fsrs_version: AddonFsrsVersion::Seven,
                    params: vec![2.0; 34],
                    desired_retention: 0.82,
                    historical_retention: 0.72,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                },
            ],
            rules: vec![
                FsrsPresetRule {
                    search: "front".into(),
                    preset_id: "addon:test:first".into(),
                },
                FsrsPresetRule {
                    search: "front".into(),
                    preset_id: "addon:test:second".into(),
                },
            ],
            simulator_rules: Vec::new(),
        },
    )?;

    let preset = col.fsrs_preset_for_card(&card)?;

    assert_eq!(preset.id, FsrsPresetId::Addon("addon:test:first".into()));
    assert_eq!(preset.name, "First");
    assert_eq!(preset.fsrs_version, FsrsVersion::Six);
    assert_eq!(preset.params, vec![1.0; 21]);
    assert_eq!(preset.desired_retention, 0.81);
    assert_eq!(preset.historical_retention, 0.71);
    Ok(())
}

#[test]
fn fsrs_preset_overlay_replaces_outdated_fsrs7_preview_params() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col)
        .fields(&["front", "back"])
        .add(&mut col);
    let card = col.get_first_card();

    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:old-preview".into(),
                name: "Old Preview".into(),
                fsrs_version: AddonFsrsVersion::Seven,
                params: vec![1.0; OUTDATED_FSRS7_PREVIEW_PARAM_COUNT],
                desired_retention: 0.82,
                historical_retention: 0.72,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "front".into(),
                preset_id: "addon:test:old-preview".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let preset = col.fsrs_preset_for_card(&card)?;
    assert_eq!(
        preset.id,
        FsrsPresetId::Addon("addon:test:old-preview".into())
    );
    assert_eq!(preset.fsrs_version, FsrsVersion::Seven);
    assert_eq!(preset.params, DEFAULT_PARAMETERS.to_vec());
    Ok(())
}

#[test]
fn fsrs_preset_overlay_rejects_fsrs_property_rules() -> Result<()> {
    for search in [
        "prop:r<0.9",
        "prop:rwkv:r<0.9",
        "prop:rwkv-curve:r<0.9",
        "prop:s>1",
        "prop:d>0.5",
    ] {
        let mut col = Collection::new();
        NoteAdder::basic(&mut col).add(&mut col);
        assert!(col
            .set_config(
                FSRS_PRESET_OVERLAY_CONFIG_KEY,
                &FsrsPresetOverlay {
                    presets: vec![AddonFsrsPreset {
                        id: "addon:test:first".into(),
                        name: "First".into(),
                        fsrs_version: AddonFsrsVersion::Six,
                        params: vec![1.0; 21],
                        desired_retention: 0.81,
                        historical_retention: 0.71,
                        ignore_revlogs_before_date: String::new(),
                        ..Default::default()
                    }],
                    rules: vec![FsrsPresetRule {
                        search: search.into(),
                        preset_id: "addon:test:first".into(),
                    }],
                    simulator_rules: Vec::new(),
                },
            )
            .is_err());
    }
    Ok(())
}

#[test]
fn fsrs_preset_overlay_rejects_unknown_rule_preset() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col).add(&mut col);

    assert!(col
        .set_config(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            &FsrsPresetOverlay {
                presets: vec![AddonFsrsPreset {
                    id: "addon:test:first".into(),
                    name: "First".into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: vec![1.0; 21],
                    desired_retention: 0.81,
                    historical_retention: 0.71,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                }],
                rules: vec![FsrsPresetRule {
                    search: "front".into(),
                    preset_id: "addon:test:missing".into(),
                }],
                simulator_rules: Vec::new(),
            },
        )
        .is_err());
    Ok(())
}

#[test]
fn exact_retrievability_search_uses_overlay_params() -> Result<()> {
    let mut col = Collection::new();
    let deck_params = FSRS6_DEFAULT_PARAMETERS.to_vec();
    let mut overlay_params = deck_params.clone();
    overlay_params[20] += 0.2;
    col.update_default_deck_config(|config| {
        config.fsrs_version = FsrsVersion::Six as i32;
        config.fsrs_params_6 = deck_params.clone();
    });
    let note = NoteAdder::basic(&mut col).add(&mut col);
    col.add_tags_to_notes(&[note.id], "medical")?;

    let mut card = col.get_first_card();
    let stability = 10.0;
    let elapsed_days = 5.0;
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

    let deck_r = fsrs_current_retrievability_for_params(&deck_params, stability, elapsed_days)?;
    let overlay_r =
        fsrs_current_retrievability_for_params(&overlay_params, stability, elapsed_days)?;
    assert_ne!(deck_r, overlay_r);
    let threshold = (deck_r + overlay_r) / 2.0;
    let query = if overlay_r > deck_r {
        format!("prop:r>{threshold}")
    } else {
        format!("prop:r<{threshold}")
    };

    assert_eq!(col.search_cards(&query, SortMode::NoOrder)?, Vec::new());

    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:medical".into(),
                name: "Medical".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: overlay_params,
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:medical".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    assert_eq!(col.search_cards(&query, SortMode::NoOrder)?, vec![card.id]);
    Ok(())
}

#[test]
fn fsrs_preset_overlay_card_matches_refresh_after_card_membership_changes() -> Result<()> {
    let mut col = Collection::new();
    let note = NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:tagged".into(),
                name: "Tagged".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:tagged".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    assert!(matches!(
        col.fsrs_preset_for_card(&card)?.id,
        FsrsPresetId::DeckConfig(_)
    ));

    col.add_tags_to_notes(&[note.id], "medical")?;
    let preset = col.fsrs_preset_for_card(&card)?;

    assert_eq!(preset.id, FsrsPresetId::Addon("addon:test:tagged".into()));
    Ok(())
}

#[test]
fn fsrs_preset_overlay_cache_stores_rules_without_materializing_cards() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col)
        .fields(&["front", "back"])
        .add(&mut col);

    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:front".into(),
                name: "Front".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "front".into(),
                preset_id: "addon:test:front".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let cache = col.fsrs_preset_overlay_cache()?;

    assert_eq!(cache.presets.len(), 1);
    assert_eq!(cache.rules.len(), 1);
    assert!(cache.card_to_preset.is_empty());
    assert!(cache.cards_without_preset.is_empty());
    Ok(())
}

#[test]
fn fsrs_preset_overlay_direct_matches_selected_cards() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    NoteAdder::basic(&mut col)
        .fields(&["other", "back"])
        .add(&mut col);
    col.add_tags_to_notes(&[tagged_note.id], "medical")?;
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:tagged".into(),
                name: "Tagged".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:tagged".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let cids = col.search_cards("", SortMode::NoOrder)?;
    let cards = col.all_cards_for_ids(&cids, false)?;
    let presets = col.fsrs_presets_for_cards(&cards)?;

    assert_eq!(presets.len(), 2);
    for card in cards {
        let preset = presets.get(&card.id).unwrap();
        if card.note_id == tagged_note.id {
            assert_eq!(preset.id, FsrsPresetId::Addon("addon:test:tagged".into()));
        } else {
            assert!(matches!(preset.id, FsrsPresetId::DeckConfig(_)));
        }
    }
    let cache = col.state.fsrs_preset_overlay_cache.as_ref().unwrap();
    assert_eq!(cache.card_to_preset.len(), 1);
    assert_eq!(cache.cards_without_preset.len(), 1);
    Ok(())
}

#[test]
fn fsrs_preset_overlay_batch_preserves_first_match_for_duplicate_searches() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    for _ in 0..FSRS_PRESET_DIRECT_RESOLUTION_MAX_CARDS {
        NoteAdder::basic(&mut col).add(&mut col);
    }
    col.add_tags_to_notes(&[tagged_note.id], "medical")?;
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![
                AddonFsrsPreset {
                    id: "addon:test:first".into(),
                    name: "First".into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: vec![1.0; 21],
                    desired_retention: 0.81,
                    historical_retention: 0.71,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                },
                AddonFsrsPreset {
                    id: "addon:test:second".into(),
                    name: "Second".into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: vec![1.0; 21],
                    desired_retention: 0.82,
                    historical_retention: 0.72,
                    ignore_revlogs_before_date: String::new(),
                    ..Default::default()
                },
            ],
            rules: vec![
                FsrsPresetRule {
                    search: "tag:medical".into(),
                    preset_id: "addon:test:first".into(),
                },
                FsrsPresetRule {
                    search: "tag:medical".into(),
                    preset_id: "addon:test:second".into(),
                },
            ],
            simulator_rules: Vec::new(),
        },
    )?;

    let cards = col.all_cards_for_search("")?;
    let presets = col.fsrs_presets_for_cards(&cards)?;
    let tagged_card = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .unwrap();

    assert_eq!(
        presets.get(&tagged_card.id).unwrap().id,
        FsrsPresetId::Addon("addon:test:first".into())
    );
    let cache = col.state.fsrs_preset_overlay_cache.as_ref().unwrap();
    assert_eq!(
        cache.card_to_preset.get(&tagged_card.id).unwrap(),
        "addon:test:first"
    );
    // The metric fallback also gives matching overlay rules precedence.
    let mut damaged = tagged_card.clone();
    damaged.original_deck_id = DeckId(999);
    col.clear_fsrs_preset_overlay_card_matches();
    assert_eq!(
        col.fsrs_metric_preset_for_card(&damaged)?.id,
        presets[&damaged.id].id
    );
    Ok(())
}

#[test]
fn stats_preset_batch_skips_cards_without_memory_state() -> Result<()> {
    let mut col = Collection::new();
    let tagged_note = NoteAdder::basic(&mut col).add(&mut col);
    let reviewed_note = NoteAdder::basic(&mut col)
        .fields(&["other", "back"])
        .add(&mut col);
    col.add_tags_to_notes(&[tagged_note.id], "medical")?;
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:tagged".into(),
                name: "Tagged".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:tagged".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;

    let cards = col.all_cards_for_search("")?;
    let tagged_card = cards
        .iter()
        .find(|card| card.note_id == tagged_note.id)
        .unwrap();
    let mut reviewed_card = cards
        .iter()
        .find(|card| card.note_id == reviewed_note.id)
        .unwrap()
        .clone();
    reviewed_card.memory_state = Some(FsrsMemoryState {
        stability: 10.0,
        stability_internal: 10.0,
        stability_fast: None,
        difficulty: 5.0,
    });
    reviewed_card.last_review_time = Some(TimestampSecs::now().adding_secs(-86_400));
    col.storage.update_card(&reviewed_card)?;

    let _ = col.graph_data_for_search("", 365)?;

    let cache = col.state.fsrs_preset_overlay_cache.as_ref().unwrap();
    assert!(!cache.card_to_preset.contains_key(&tagged_card.id));
    assert!(!cache.cards_without_preset.contains(&tagged_card.id));
    assert!(cache.cards_without_preset.contains(&reviewed_card.id));
    Ok(())
}

#[test]
fn fsrs_preset_overlay_cache_keeps_rules_after_card_membership_changes() -> Result<()> {
    let mut col = Collection::new();
    let note = NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: vec![AddonFsrsPreset {
                id: "addon:test:tagged".into(),
                name: "Tagged".into(),
                fsrs_version: AddonFsrsVersion::Six,
                params: vec![1.0; 21],
                desired_retention: 0.81,
                historical_retention: 0.71,
                ignore_revlogs_before_date: String::new(),
                ..Default::default()
            }],
            rules: vec![FsrsPresetRule {
                search: "tag:medical".into(),
                preset_id: "addon:test:tagged".into(),
            }],
            simulator_rules: Vec::new(),
        },
    )?;
    col.fsrs_preset_overlay_cache()?;

    col.add_tags_to_notes(&[note.id], "medical")?;
    let cache = col.state.fsrs_preset_overlay_cache.as_ref().unwrap();

    assert_eq!(cache.rules.len(), 1);
    assert!(cache.card_to_preset.is_empty());
    assert!(cache.cards_without_preset.is_empty());
    assert_eq!(
        col.fsrs_preset_for_card(&card)?.id,
        FsrsPresetId::Addon("addon:test:tagged".into())
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_cache_invalidation_follows_config_keys() -> Result<()> {
    let mut col = Collection::new();
    NoteAdder::basic(&mut col).add(&mut col);
    let card = col.get_first_card();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &tagged_test_overlay("medical"),
    )?;
    col.fsrs_preset_for_card(&card)?;
    let has_cached_match = |col: &Collection| {
        col.state
            .fsrs_preset_overlay_cache
            .as_ref()
            .is_some_and(|cache| cache.cards_without_preset.contains(&card.id))
    };
    assert!(has_cached_match(&col));

    // Selecting a deck, for example, does not affect preset routing.
    col.transact(Op::UpdateConfig, |col| {
        col.set_config(ConfigKey::CurrentDeckId, &DeckId(1))
            .map(|_| ())
    })?;
    assert!(has_cached_match(&col));

    // Day timing changes what date-relative searches match.
    col.transact(Op::UpdateConfig, |col| {
        col.set_config(ConfigKey::Rollover, &5).map(|_| ())
    })?;
    assert!(col.state.fsrs_preset_overlay_cache.is_some());
    assert!(!has_cached_match(&col));

    col.transact(Op::UpdateConfig, |col| {
        col.remove_config_inner(FSRS_PRESET_OVERLAY_CONFIG_KEY)
    })?;
    assert!(col.state.fsrs_preset_overlay_cache.is_none());
    col.fsrs_preset_for_card(&card)?;
    col.undo()?;
    assert!(col.state.fsrs_preset_overlay_cache.is_none());
    Ok(())
}

/// Sets an overlay with one add-on preset per distinct preset id in
/// `rules`, given as `(search, preset_id)` pairs in priority order.
fn set_test_overlay_rules(col: &mut Collection, rules: &[(&str, &str)]) -> Result<()> {
    let preset_ids: Vec<&str> = rules.iter().map(|(_, id)| *id).unique().collect();
    col.set_config(
        FSRS_PRESET_OVERLAY_CONFIG_KEY,
        &FsrsPresetOverlay {
            presets: preset_ids
                .into_iter()
                .map(|id| AddonFsrsPreset {
                    id: id.into(),
                    name: id.into(),
                    fsrs_version: AddonFsrsVersion::Six,
                    params: vec![1.0; 21],
                    desired_retention: 0.81,
                    historical_retention: 0.71,
                    ..Default::default()
                })
                .collect(),
            rules: rules
                .iter()
                .map(|(search, preset_id)| FsrsPresetRule {
                    search: (*search).into(),
                    preset_id: (*preset_id).into(),
                })
                .collect(),
            simulator_rules: Vec::new(),
        },
    )?;
    Ok(())
}

/// Enough extra cards that resolving every card takes the batch path.
fn add_batch_filler_notes(col: &mut Collection) {
    for _ in 0..FSRS_PRESET_DIRECT_RESOLUTION_MAX_CARDS {
        NoteAdder::basic(col).fields(&["filler", ""]).add(col);
    }
}

/// Resolves every card in one batch, returning the add-on preset of each
/// note's first card, or None when it falls back to its deck preset.
fn batch_addon_presets(col: &mut Collection, notes: &[&Note]) -> Result<Vec<Option<String>>> {
    let cards = col.all_cards_for_search("")?;
    assert!(cards.len() > FSRS_PRESET_DIRECT_RESOLUTION_MAX_CARDS);
    let presets = col.fsrs_presets_for_cards(&cards)?;
    notes
        .iter()
        .map(|note| {
            let card_id = col.storage.card_ids_of_notes(&[note.id])?[0];
            Ok(match &presets[&card_id].id {
                FsrsPresetId::Addon(id) => Some(id.clone()),
                FsrsPresetId::DeckConfig(_) => None,
            })
        })
        .collect()
}

fn addon(id: &str) -> Option<String> {
    Some(id.to_string())
}

#[test]
fn fsrs_preset_overlay_batch_uses_first_rule_when_card_matches_several() -> Result<()> {
    let mut col = Collection::new();
    add_batch_filler_notes(&mut col);
    let both = NoteAdder::basic(&mut col).add(&mut col);
    let later_only = NoteAdder::basic(&mut col).add(&mut col);
    col.add_tags_to_notes(&[both.id], "early later")?;
    col.add_tags_to_notes(&[later_only.id], "later")?;
    set_test_overlay_rules(
        &mut col,
        &[
            ("tag:early", "addon:test:early"),
            ("tag:later", "addon:test:later"),
        ],
    )?;

    let presets = batch_addon_presets(&mut col, &[&both, &later_only])?;

    assert_eq!(
        presets,
        vec![addon("addon:test:early"), addon("addon:test:later")]
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_batch_matches_field_regexes_across_notetypes() -> Result<()> {
    let mut col = Collection::new();
    add_batch_filler_notes(&mut col);
    // Front is the first field of Basic, but the second field here.
    let mut swapped = Notetype {
        name: "Swapped".into(),
        ..Default::default()
    };
    swapped.add_field("Back");
    swapped.add_field("Front");
    swapped.add_template("Card 1", "{{Front}}", "{{Back}}");
    col.add_notetype(&mut swapped, false)?;
    let target = col.get_or_create_normal_deck("Target")?.id;
    let add = |col: &mut Collection, notetype: &Notetype, fields: &[&str], deck| {
        NoteAdder::new(notetype).fields(fields).deck(deck).add(col)
    };
    let basic = col.basic_notetype();
    let basic_front = add(&mut col, &basic, &["ab", ""], target);
    let basic_other_front = add(&mut col, &basic, &["abc", ""], target);
    let basic_other_deck = add(&mut col, &basic, &["ab", ""], DeckId(1));
    let swapped_front = add(&mut col, &swapped, &["zz", "ab"], target);
    let swapped_back_only = add(&mut col, &swapped, &["ab", "zz"], target);
    let excluded = add(&mut col, &basic, &["ab", "skip"], target);
    // The field terms come first, so the resolver must still combine them
    // with the deck term rather than matching any deck.
    set_test_overlay_rules(
        &mut col,
        &[
            (
                "Front:re:^ab$ -Back:re:skip deck:Target",
                "addon:test:front-ab",
            ),
            ("deck:Target", "addon:test:target"),
        ],
    )?;

    let presets = batch_addon_presets(
        &mut col,
        &[
            &basic_front,
            &basic_other_front,
            &basic_other_deck,
            &swapped_front,
            &swapped_back_only,
            &excluded,
        ],
    )?;

    assert_eq!(
        presets,
        vec![
            addon("addon:test:front-ab"),
            addon("addon:test:target"),
            None,
            addon("addon:test:front-ab"),
            addon("addon:test:target"),
            addon("addon:test:target"),
        ]
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_batch_routes_cards_by_first_grade() -> Result<()> {
    let mut col = Collection::new();
    add_batch_filler_notes(&mut col);
    let first_again = NoteAdder::basic(&mut col).add(&mut col);
    let first_good = NoteAdder::basic(&mut col).add(&mut col);
    // A manual reschedule before the first answer does not count.
    for (note, id, button_chosen) in [
        (&first_again, 1_000, 1),
        (&first_again, 2_000, 3),
        (&first_good, 500, 0),
        (&first_good, 1_500, 3),
    ] {
        col.storage.add_revlog_entry(
            &RevlogEntry {
                id: RevlogId(id),
                cid: col.storage.card_ids_of_notes(&[note.id])?[0],
                button_chosen,
                ..Default::default()
            },
            false,
        )?;
    }
    set_test_overlay_rules(
        &mut col,
        &[
            ("firstgrade:1", "addon:test:again"),
            ("firstgrade:3", "addon:test:good"),
        ],
    )?;

    let presets = batch_addon_presets(&mut col, &[&first_again, &first_good])?;

    assert_eq!(
        presets,
        vec![addon("addon:test:again"), addon("addon:test:good")]
    );
    Ok(())
}

#[test]
fn fsrs_preset_overlay_batch_keeps_first_match_for_large_rule_sets() -> Result<()> {
    let mut col = Collection::new();
    add_batch_filler_notes(&mut col);
    let last = FSRS_PRESET_ONE_SCAN_MAX_RULES;
    let early_and_last = NoteAdder::basic(&mut col).add(&mut col);
    let last_only = NoteAdder::basic(&mut col).add(&mut col);
    col.add_tags_to_notes(&[early_and_last.id], &format!("t3 t{last}"))?;
    col.add_tags_to_notes(&[last_only.id], &format!("t{last}"))?;
    let searches: Vec<String> = (0..=last).map(|i| format!("tag:t{i}")).collect();
    let rules: Vec<(&str, &str)> = searches
        .iter()
        .enumerate()
        .map(|(i, search)| {
            let preset_id = if i % 2 == 0 {
                "addon:test:even"
            } else {
                "addon:test:odd"
            };
            (search.as_str(), preset_id)
        })
        .collect();
    set_test_overlay_rules(&mut col, &rules)?;

    let presets = batch_addon_presets(&mut col, &[&early_and_last, &last_only])?;

    assert_eq!(
        presets,
        vec![addon("addon:test:odd"), addon("addon:test:even")]
    );
    Ok(())
}

/// Reports min as well as median, as the min is less sensitive to other
/// load on the machine.
fn min_median_ms(mut samples: Vec<f64>) -> String {
    samples.sort_by(f64::total_cmp);
    format!(
        "min={:.3},median={:.3}",
        samples[0],
        samples[samples.len() / 2]
    )
}

fn elapsed_ms(start: Instant) -> f64 {
    start.elapsed().as_secs_f64() * 1000.0
}

/// Opt-in timing of batch overlay resolution against a copy of a real
/// collection, e.g.
/// `ANKI_FSRS_PRESET_BENCH_COLLECTION=/private/tmp/x/collection.anki2
/// cargo test --release -p anki --lib fsrs_preset_overlay_batch_benchmark
/// -- --ignored --nocapture`. The collection is copied before opening.
/// `ANKI_FSRS_PRESET_BENCH_VERIFY=1` also compares every card against the
/// per-card resolution path, and `ANKI_FSRS_PRESET_BENCH_DUMP=<file>`
/// writes the resolved `card_id preset_id` map for comparisons across
/// builds.
#[test]
#[ignore]
fn fsrs_preset_overlay_batch_benchmark() -> Result<()> {
    let Ok(source) = std::env::var("ANKI_FSRS_PRESET_BENCH_COLLECTION") else {
        println!("set ANKI_FSRS_PRESET_BENCH_COLLECTION to run this benchmark");
        return Ok(());
    };
    let repeats = std::env::var("ANKI_FSRS_PRESET_BENCH_REPEATS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(7);
    let tempdir = tempfile::tempdir()?;
    let col_path = tempdir.path().join("bench.anki2");
    std::fs::copy(source, &col_path)?;
    let mut col = crate::collection::CollectionBuilder::new(&col_path).build()?;
    let cards: Vec<FsrsPresetCard> = col
        .storage
        .db
        .prepare("select id, case when odid != 0 then odid else did end from cards")?
        .query_map([], |row| {
            Ok(FsrsPresetCard {
                id: row.get(0)?,
                home_deck_id: row.get(1)?,
            })
        })?
        .collect::<std::result::Result<_, _>>()?;
    let rules = col.fsrs_preset_overlay_cache()?.rules.clone();
    let uses_first_grade = rules.iter().any(|rule| node_uses_first_grade(&rule.node));
    // Hash order, as the resolver passes unresolved ids.
    let card_ids: Vec<CardId> = cards
        .iter()
        .map(|card| card.id)
        .collect::<HashSet<_>>()
        .into_iter()
        .collect();
    let all_rule_indices: Vec<usize> = (0..rules.len()).collect();
    println!(
        "cards={} rules={} uses_first_grade={uses_first_grade} repeats={repeats}",
        cards.len(),
        rules.len()
    );

    let mut setup_ms = Vec::new();
    let mut one_scan_ms = Vec::new();
    let mut one_by_one_ms = Vec::new();
    let mut one_scan = Vec::new();
    let mut one_by_one = Vec::new();
    let mut per_row_setup_ms = Vec::new();
    for _ in 0..repeats {
        for use_one_scan in [true, false] {
            let start = Instant::now();
            col.storage.setup_fsrs_preset_search_cards_table()?;
            if use_one_scan {
                col.storage
                    .set_fsrs_preset_search_table_to_card_ids(&card_ids)?;
                setup_ms.push(elapsed_ms(start));
            } else {
                // The previous one-insert-per-id table setup.
                let mut stmt = col
                    .storage
                    .db
                    .prepare_cached("insert into fsrs_preset_search_cids values (?)")?;
                for card_id in &card_ids {
                    stmt.execute([card_id])?;
                }
                per_row_setup_ms.push(elapsed_ms(start));
            }
            let start = Instant::now();
            if use_one_scan {
                one_scan = col.first_matching_fsrs_preset_rules_in_search_table(
                    &rules,
                    uses_first_grade,
                    card_ids.len(),
                )?;
                one_scan_ms.push(elapsed_ms(start));
            } else {
                one_by_one = col.first_matching_fsrs_preset_rules_one_by_one(
                    &rules,
                    &all_rule_indices,
                    uses_first_grade,
                    card_ids.len(),
                )?;
                one_by_one_ms.push(elapsed_ms(start));
            }
            col.storage.clear_fsrs_preset_first_grades_table()?;
            col.storage.clear_fsrs_preset_search_cards_table()?;
        }
    }
    if std::env::var("ANKI_FSRS_PRESET_BENCH_TRACE").is_ok() {
        // Print the resolver's own debug events for one more round.
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::DEBUG)
            .with_test_writer()
            .finish();
        tracing::subscriber::with_default(subscriber, || -> Result<()> {
            for rule_indices in [&all_rule_indices[..], &[]] {
                col.storage.setup_fsrs_preset_search_cards_table()?;
                col.storage
                    .set_fsrs_preset_search_table_to_card_ids(&card_ids)?;
                if rule_indices.is_empty() {
                    col.first_matching_fsrs_preset_rules_in_search_table(
                        &rules,
                        uses_first_grade,
                        card_ids.len(),
                    )?;
                } else {
                    col.first_matching_fsrs_preset_rules_one_by_one(
                        &rules,
                        rule_indices,
                        uses_first_grade,
                        card_ids.len(),
                    )?;
                }
                col.storage.clear_fsrs_preset_first_grades_table()?;
                col.storage.clear_fsrs_preset_search_cards_table()?;
            }
            Ok(())
        })?;
    }
    println!("phase,setup_table_json,{}", min_median_ms(setup_ms));
    println!(
        "phase,setup_table_per_row,{}",
        min_median_ms(per_row_setup_ms)
    );
    println!("phase,rules_one_scan,{}", min_median_ms(one_scan_ms));
    println!(
        "phase,rules_one_by_one_incl_deletes,{}",
        min_median_ms(one_by_one_ms)
    );
    one_scan.sort_unstable();
    one_by_one.sort_unstable();
    assert_eq!(one_scan, one_by_one);
    let mut matched_per_rule = vec![0; rules.len()];
    for (_, rule_index) in &one_scan {
        matched_per_rule[*rule_index] += 1;
    }
    for (index, rule) in rules.iter().enumerate() {
        println!(
            "rule,{index},matched={},{}",
            matched_per_rule[index], rule.search
        );
    }

    // End to end, starting from an empty card-match cache each time.
    let mut end_to_end_ms = Vec::new();
    let mut presets_by_card = HashMap::new();
    for _ in 0..repeats {
        col.clear_fsrs_preset_overlay_card_matches();
        let start = Instant::now();
        presets_by_card = col.fsrs_overlay_presets_for_cards(&cards)?;
        end_to_end_ms.push(elapsed_ms(start));
    }
    println!("phase,end_to_end,{}", min_median_ms(end_to_end_ms));
    let mut resolved: Vec<(CardId, Option<String>)> = cards
        .iter()
        .map(|card| {
            let preset = presets_by_card
                .get(&card.id)
                .map(|preset| match &preset.id {
                    FsrsPresetId::Addon(id) => id.clone(),
                    FsrsPresetId::DeckConfig(id) => format!("deck-config:{id}"),
                });
            (card.id, preset)
        })
        .collect();
    resolved.sort_unstable();
    println!(
        "overlay_matches={} without_preset={}",
        presets_by_card.len(),
        cards.len() - presets_by_card.len()
    );

    if let Ok(path) = std::env::var("ANKI_FSRS_PRESET_BENCH_DUMP") {
        let text: String = resolved
            .iter()
            .map(|(card_id, preset)| format!("{card_id} {}\n", preset.as_deref().unwrap_or("-")))
            .collect();
        std::fs::write(path, text)?;
    }
    if std::env::var("ANKI_FSRS_PRESET_BENCH_VERIFY").is_ok() {
        let start = Instant::now();
        col.clear_fsrs_preset_overlay_card_matches();
        let mut mismatches = 0;
        for card in &cards {
            let direct = match col
                .fsrs_preset_for_card_input(*card, MissingHomePreset::Error)?
                .id
            {
                FsrsPresetId::Addon(id) => Some(id),
                FsrsPresetId::DeckConfig(_) => None,
            };
            let batch = resolved
                .binary_search_by_key(&card.id, |(card_id, _)| *card_id)
                .map(|index| resolved[index].1.clone())
                .unwrap();
            if direct != batch {
                mismatches += 1;
            }
        }
        println!(
            "verify,per_card_direct_path,mismatches={mismatches},elapsed_ms={:.0}",
            elapsed_ms(start)
        );
        assert_eq!(mismatches, 0);
    }
    Ok(())
}
