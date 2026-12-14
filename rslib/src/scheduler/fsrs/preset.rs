// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashMap;
use std::collections::HashSet;
use std::sync::Arc;
use std::time::Instant;

use fsrs::DEFAULT_PARAMETERS;
use fsrs::FSRS;
use serde::Deserialize;
use serde::Serialize;

use crate::card::Card;
use crate::config::ConfigKey;
use crate::deckconfig::DeckConfig;
use crate::deckconfig::DeckConfigId;
use crate::deckconfig::FsrsVersion;
use crate::decks::Deck;
use crate::prelude::*;
use crate::scheduler::fsrs::dynamic_desired_retention::DynamicDesiredRetention;
use crate::scheduler::fsrs::dynamic_desired_retention::DynamicDesiredRetentionFields;
use crate::scheduler::fsrs::params::ignore_revlogs_before_date_to_ms;
use crate::search::FieldSearchMode;
use crate::search::Node;
use crate::search::PropertyKind;
use crate::search::SearchNode;
use crate::search::SortMode;
use crate::search::TryIntoSearch;

pub(crate) const FSRS_PRESET_OVERLAY_CONFIG_KEY: &str = "fsrsPresetOverlay";
const OUTDATED_FSRS7_PREVIEW_PARAM_COUNT: usize = 35;
const FSRS_PRESET_DIRECT_RESOLUTION_MAX_CARDS: usize = 128;
/// Larger rule sets fall back to one search per rule, which keeps each
/// statement well within SQLite's parameter and statement-size limits.
const FSRS_PRESET_ONE_SCAN_MAX_RULES: usize = 256;

/// Preset routing needs identity and home deck, not the full card state.
#[derive(Debug, Clone, Copy)]
pub(crate) struct FsrsPresetCard {
    pub id: CardId,
    pub home_deck_id: DeckId,
}

impl From<&Card> for FsrsPresetCard {
    fn from(card: &Card) -> Self {
        Self {
            id: card.id,
            home_deck_id: card.original_deck_id.or(card.deck_id),
        }
    }
}

/// Metric reads can use the default preset for a broken home-deck reference.
#[derive(Clone, Copy, PartialEq, Eq)]
enum MissingHomePreset {
    Error,
    UseDefault,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub(crate) enum FsrsPresetId {
    DeckConfig(DeckConfigId),
    Addon(String),
}

#[derive(Debug, Clone)]
pub(crate) struct FsrsPreset {
    pub id: FsrsPresetId,
    pub name: String,
    pub fsrs_version: FsrsVersion,
    pub params: Vec<f32>,
    pub desired_retention: f32,
    pub dynamic_desired_retention: Option<DynamicDesiredRetention>,
    pub historical_retention: f32,
    pub ignore_revlogs_before_date: String,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct FsrsPresetOverlayCache {
    presets: HashMap<String, FsrsPreset>,
    rules: Vec<ResolvedFsrsPresetRule>,
    simulator_rules: Vec<FsrsPresetSimulatorRule>,
    card_to_preset: HashMap<CardId, String>,
    cards_without_preset: HashSet<CardId>,
}

#[derive(Debug, Clone)]
struct ResolvedFsrsPresetRule {
    preset_id: String,
    search: String,
    node: Node,
}

impl FsrsPresetOverlayCache {
    pub(crate) fn clear_card_matches(&mut self) {
        self.card_to_preset.clear();
        self.cards_without_preset.clear();
    }

    fn forget_card_matches(&mut self, card_ids: &[CardId]) {
        for card_id in card_ids {
            self.card_to_preset.remove(card_id);
            self.cards_without_preset.remove(card_id);
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct FsrsPresetOverlay {
    #[serde(default)]
    pub presets: Vec<AddonFsrsPreset>,
    #[serde(default)]
    pub rules: Vec<FsrsPresetRule>,
    #[serde(default)]
    pub simulator_rules: Vec<FsrsPresetSimulatorRule>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct AddonFsrsPreset {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub fsrs_version: AddonFsrsVersion,
    pub params: Vec<f32>,
    pub desired_retention: f32,
    pub historical_retention: f32,
    #[serde(default)]
    pub ignore_revlogs_before_date: String,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_enabled: bool,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_params: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_weights: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_avg_drs: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_fsrs_eq_weights: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_fsrs_eq_drs: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_fixed_target_weights: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_fixed_target_drs: Vec<f32>,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_min: f32,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_max: f32,
    #[serde(default)]
    pub fsrs_dynamic_desired_retention_clamp: bool,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AddonFsrsVersion {
    #[default]
    Seven,
    Six,
    Five,
    Four,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(crate) struct FsrsPresetRule {
    pub search: String,
    pub preset_id: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(crate) struct FsrsPresetSimulatorRule {
    pub preset_id: String,
    #[serde(default)]
    pub search: Option<String>,
    #[serde(default)]
    pub min_reps: Option<u32>,
    #[serde(default)]
    pub max_reps: Option<u32>,
    #[serde(default)]
    pub min_interval_days: Option<f32>,
    #[serde(default)]
    pub max_interval_days: Option<f32>,
}

impl FsrsPreset {
    pub(crate) fn from_deck_config(config: &DeckConfig, deck: Option<&Deck>) -> Result<Self> {
        let fsrs_version =
            FsrsVersion::try_from(config.inner.fsrs_version).unwrap_or(FsrsVersion::Seven);
        let dynamic_desired_retention = if fsrs_version == FsrsVersion::Seven {
            DynamicDesiredRetention::from_deck_config(&config.inner)?
        } else {
            None
        };
        Ok(Self {
            id: FsrsPresetId::DeckConfig(config.id),
            name: config.name.clone(),
            fsrs_version,
            params: config.fsrs_params().to_vec(),
            desired_retention: deck
                .map(|deck| deck.effective_desired_retention(config))
                .unwrap_or(config.inner.desired_retention),
            dynamic_desired_retention,
            historical_retention: config.inner.historical_retention,
            ignore_revlogs_before_date: config.inner.ignore_revlogs_before_date.clone(),
        })
    }

    pub(crate) fn fsrs(&self) -> Result<FSRS> {
        Ok(FSRS::new(&self.params)?)
    }

    pub(crate) fn ignore_revlogs_before_ms(&self) -> Result<TimestampMillis> {
        ignore_revlogs_before_date_to_ms(&self.ignore_revlogs_before_date)
    }
}

impl AddonFsrsVersion {
    fn into_fsrs_version(self) -> FsrsVersion {
        match self {
            AddonFsrsVersion::Seven => FsrsVersion::Seven,
            AddonFsrsVersion::Six => FsrsVersion::Six,
            AddonFsrsVersion::Five => FsrsVersion::Five,
            AddonFsrsVersion::Four => FsrsVersion::Four,
        }
    }
}

impl AddonFsrsPreset {
    fn into_fsrs_preset(self) -> Result<FsrsPreset> {
        require!(
            self.id.starts_with("addon:"),
            "add-on FSRS preset id must start with addon:"
        );
        let fsrs_version = self.fsrs_version.into_fsrs_version();
        let params = if self.params.is_empty() {
            if fsrs_version == FsrsVersion::Seven {
                DEFAULT_PARAMETERS.to_vec()
            } else {
                fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec()
            }
        } else if fsrs_version == FsrsVersion::Seven
            && self.params.len() == OUTDATED_FSRS7_PREVIEW_PARAM_COUNT
        {
            tracing::warn!(
                preset_id = %self.id,
                "ignored outdated 35-parameter FSRS-7 add-on preset overlay params"
            );
            DEFAULT_PARAMETERS.to_vec()
        } else {
            self.params
        };
        FSRS::new(&params)?;
        let dynamic_desired_retention = if fsrs_version == FsrsVersion::Seven
            && self.fsrs_dynamic_desired_retention_enabled
        {
            Some(DynamicDesiredRetention::from_fields(
                DynamicDesiredRetentionFields {
                    policy_params: self.fsrs_dynamic_desired_retention_params,
                    calibration_weights: self.fsrs_dynamic_desired_retention_weights,
                    calibration_avg_drs: self.fsrs_dynamic_desired_retention_avg_drs,
                    fsrs_equivalent_weights: self.fsrs_dynamic_desired_retention_fsrs_eq_weights,
                    fsrs_equivalent_drs: self.fsrs_dynamic_desired_retention_fsrs_eq_drs,
                    fixed_target_weights: self.fsrs_dynamic_desired_retention_fixed_target_weights,
                    fixed_target_drs: self.fsrs_dynamic_desired_retention_fixed_target_drs,
                    retention_min: self.fsrs_dynamic_desired_retention_min,
                    retention_max: self.fsrs_dynamic_desired_retention_max,
                    clamp_target: self.fsrs_dynamic_desired_retention_clamp,
                    max_interval_days: None,
                },
            )?)
        } else {
            None
        };
        Ok(FsrsPreset {
            id: FsrsPresetId::Addon(self.id),
            name: self.name,
            fsrs_version,
            params,
            desired_retention: self.desired_retention,
            dynamic_desired_retention,
            historical_retention: self.historical_retention,
            ignore_revlogs_before_date: self.ignore_revlogs_before_date,
        })
    }
}

fn node_uses_exact_fsrs_metric(node: &Node) -> bool {
    match node {
        Node::Not(inner) => node_uses_exact_fsrs_metric(inner),
        Node::Group(nodes) => nodes.iter().any(node_uses_exact_fsrs_metric),
        Node::Search(SearchNode::Property {
            kind:
                PropertyKind::Retrievability(_)
                | PropertyKind::RwkvRetrievability(_)
                | PropertyKind::RwkvCurveRetrievability(_)
                | PropertyKind::Stability(_)
                | PropertyKind::Difficulty(_),
            ..
        }) => true,
        _ => false,
    }
}

fn node_uses_first_grade(node: &Node) -> bool {
    match node {
        Node::Not(inner) => node_uses_first_grade(inner),
        Node::Group(nodes) => nodes.iter().any(node_uses_first_grade),
        Node::Search(SearchNode::FirstGrade(_)) => true,
        _ => false,
    }
}

fn node_uses_regex(node: &Node) -> bool {
    match node {
        Node::Not(inner) => node_uses_regex(inner),
        Node::Group(nodes) => nodes.iter().any(node_uses_regex),
        Node::Search(
            SearchNode::Regex(_)
            | SearchNode::Tag {
                mode: FieldSearchMode::Regex,
                ..
            }
            | SearchNode::SingleField {
                mode: FieldSearchMode::Regex,
                ..
            },
        ) => true,
        _ => false,
    }
}

impl Collection {
    /// Config writes affect cached overlay matches only through the overlay
    /// itself, or through the day timing used by date-relative searches.
    pub(crate) fn invalidate_fsrs_preset_overlay_for_config_key(&mut self, key: &str) {
        let timing_keys: [&str; 3] = [
            ConfigKey::CreationOffset.into(),
            ConfigKey::LocalOffset.into(),
            ConfigKey::Rollover.into(),
        ];
        if key == FSRS_PRESET_OVERLAY_CONFIG_KEY {
            self.state.fsrs_preset_overlay_cache = None;
        } else if timing_keys.contains(&key) {
            self.clear_fsrs_preset_overlay_card_matches();
        }
    }

    pub(crate) fn clear_fsrs_preset_overlay_card_matches(&mut self) {
        if let Some(cache) = self.state.fsrs_preset_overlay_cache.as_mut() {
            cache.clear_card_matches();
        }
    }

    /// Drop cached overlay matches of cards whose card or note changed
    /// outside an undoable operation, such as when a sync applied them.
    pub(crate) fn forget_fsrs_preset_overlay_card_matches(&mut self, card_ids: &[CardId]) {
        if let Some(cache) = self.state.fsrs_preset_overlay_cache.as_mut() {
            cache.forget_card_matches(card_ids);
        }
    }

    pub(crate) fn fsrs_presets_for_cards(
        &mut self,
        cards: &[Card],
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        self.fsrs_presets_for_preset_cards(
            &cards.iter().map(FsrsPresetCard::from).collect::<Vec<_>>(),
        )
    }

    /// Like `fsrs_presets_for_cards` for callers that only know each card's
    /// id and home deck.
    pub(crate) fn fsrs_presets_for_preset_cards(
        &mut self,
        cards: &[FsrsPresetCard],
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        self.fsrs_presets_for_card_inputs(cards, MissingHomePreset::Error)
    }

    pub(crate) fn fsrs_metric_presets_for_cards(
        &mut self,
        cards: &[Card],
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        self.fsrs_metric_presets_for_card_inputs(
            &cards.iter().map(FsrsPresetCard::from).collect::<Vec<_>>(),
        )
    }

    pub(crate) fn fsrs_metric_presets_for_card_inputs(
        &mut self,
        cards: &[FsrsPresetCard],
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        self.fsrs_presets_for_card_inputs(cards, MissingHomePreset::UseDefault)
    }

    fn fsrs_presets_for_card_inputs(
        &mut self,
        cards: &[FsrsPresetCard],
        missing: MissingHomePreset,
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        if cards.len() <= FSRS_PRESET_DIRECT_RESOLUTION_MAX_CARDS {
            self.fsrs_presets_for_cards_directly(cards, missing)
        } else {
            self.fsrs_presets_for_cards_in_batch(cards, missing)
        }
    }

    fn fsrs_presets_for_cards_directly(
        &mut self,
        cards: &[FsrsPresetCard],
        missing: MissingHomePreset,
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        let start = Instant::now();
        let presets_by_card = cards
            .iter()
            .map(|card| {
                let preset = self.fsrs_preset_for_card_input(*card, missing)?;
                Ok((card.id, Arc::new(preset)))
            })
            .collect::<Result<_>>()?;

        tracing::debug!(
            cards = cards.len(),
            elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
            "resolved FSRS presets directly for small card set"
        );

        Ok(presets_by_card)
    }

    fn fsrs_presets_for_cards_in_batch(
        &mut self,
        cards: &[FsrsPresetCard],
        missing: MissingHomePreset,
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        let decks = self.storage.get_decks_map()?;
        let configs = self.storage.get_deck_config_map()?;
        self.fsrs_presets_from_deck_maps(cards, missing, &decks, &configs)
    }

    pub(crate) fn fsrs_metric_presets_for_draft(
        &mut self,
        cards: &[FsrsPresetCard],
        decks: &HashMap<DeckId, Deck>,
        configs: &HashMap<DeckConfigId, DeckConfig>,
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        self.fsrs_presets_from_deck_maps(cards, MissingHomePreset::UseDefault, decks, configs)
    }

    fn fsrs_presets_from_deck_maps(
        &mut self,
        cards: &[FsrsPresetCard],
        missing: MissingHomePreset,
        decks_by_id: &HashMap<DeckId, Deck>,
        configs_by_id: &HashMap<DeckConfigId, DeckConfig>,
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        let start = Instant::now();
        let mut presets_by_card = self.fsrs_overlay_presets_for_cards(cards)?;
        let overlay_matches = presets_by_card.len();
        presets_by_card.reserve(cards.len() - overlay_matches);
        let fallback_start = Instant::now();
        let mut presets_by_deck = HashMap::new();

        for card in cards {
            if presets_by_card.contains_key(&card.id) {
                continue;
            }
            let deck_id = card.home_deck_id;
            // Decks sharing a config may have different desired-retention overrides.
            let preset = match presets_by_deck.entry(deck_id) {
                std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::hash_map::Entry::Vacant(entry) => {
                    let deck = decks_by_id.get(&deck_id);
                    let config = deck
                        .and_then(Deck::config_id)
                        .and_then(|id| configs_by_id.get(&id));
                    let preset = self.resolve_home_preset(deck_id, deck, config, missing)?;
                    entry.insert(Arc::new(preset))
                }
            };
            presets_by_card.insert(card.id, preset.clone());
        }

        tracing::debug!(
            cards = cards.len(),
            overlay_matches,
            fallback_matches = cards.len() - overlay_matches,
            fallback_elapsed_ms = fallback_start.elapsed().as_secs_f64() * 1000.0,
            elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
            "resolved FSRS presets for card batch"
        );

        Ok(presets_by_card)
    }

    pub(crate) fn fsrs_preset_for_card(&mut self, card: &Card) -> Result<FsrsPreset> {
        self.fsrs_preset_for_card_input(card.into(), MissingHomePreset::Error)
    }

    pub(crate) fn fsrs_metric_preset_for_card(&mut self, card: &Card) -> Result<FsrsPreset> {
        self.fsrs_preset_for_card_input(card.into(), MissingHomePreset::UseDefault)
    }

    fn fsrs_preset_for_card_input(
        &mut self,
        card: FsrsPresetCard,
        missing: MissingHomePreset,
    ) -> Result<FsrsPreset> {
        self.fsrs_preset_overlay_cache()?;
        if let Some(preset) = self
            .state
            .fsrs_preset_overlay_cache
            .as_ref()
            .and_then(|cache| cache.card_to_preset.get(&card.id))
            .and_then(|preset_id| {
                self.state
                    .fsrs_preset_overlay_cache
                    .as_ref()
                    .and_then(|cache| cache.presets.get(preset_id))
            })
        {
            return Ok(preset.clone());
        }

        let no_overlay_match = self
            .state
            .fsrs_preset_overlay_cache
            .as_ref()
            .map(|cache| cache.cards_without_preset.contains(&card.id))
            .unwrap_or_default();
        if !no_overlay_match {
            let start = Instant::now();
            let rules = self
                .state
                .fsrs_preset_overlay_cache
                .as_ref()
                .map(|cache| cache.rules.clone())
                .unwrap_or_default();
            for rule in rules {
                if self.fsrs_preset_rule_matches_card(card.id, rule.node)? {
                    let preset = self
                        .state
                        .fsrs_preset_overlay_cache
                        .as_ref()
                        .and_then(|cache| cache.presets.get(&rule.preset_id))
                        .or_invalid("FSRS preset rule references an unknown preset")?
                        .clone();
                    if let Some(cache) = self.state.fsrs_preset_overlay_cache.as_mut() {
                        cache.card_to_preset.insert(card.id, rule.preset_id);
                    }
                    tracing::debug!(
                        card_id = card.id.0,
                        preset_id = ?preset.id,
                        elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
                        "resolved FSRS preset overlay rule for card"
                    );
                    return Ok(preset);
                }
            }
            if let Some(cache) = self.state.fsrs_preset_overlay_cache.as_mut() {
                if !cache.rules.is_empty() {
                    cache.cards_without_preset.insert(card.id);
                }
            }
            if !self
                .state
                .fsrs_preset_overlay_cache
                .as_ref()
                .map(|cache| cache.rules.is_empty())
                .unwrap_or(true)
            {
                tracing::debug!(
                    card_id = card.id.0,
                    elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
                    "no FSRS preset overlay rule matched card"
                );
            }
        }

        let deck_id = card.home_deck_id;
        let deck = self.storage.get_deck(deck_id)?;
        let config = match deck.as_ref().and_then(Deck::config_id) {
            Some(id) => self.storage.get_deck_config(id)?,
            None => None,
        };
        self.resolve_home_preset(deck_id, deck.as_ref(), config.as_ref(), missing)
    }

    fn resolve_home_preset(
        &self,
        deck_id: DeckId,
        deck: Option<&Deck>,
        config: Option<&DeckConfig>,
        missing: MissingHomePreset,
    ) -> Result<FsrsPreset> {
        if config.is_none() && missing == MissingHomePreset::UseDefault {
            let default = self
                .storage
                .get_deck_config(DeckConfigId(1))?
                .unwrap_or_default();
            return FsrsPreset::from_deck_config(&default, deck);
        }
        let deck = deck.or_not_found(deck_id)?;
        let config_id = deck.config_id().or_invalid("home deck is filtered")?;
        FsrsPreset::from_deck_config(config.or_not_found(config_id)?, Some(deck))
    }

    pub(crate) fn fsrs_preset_simulator_rules(
        &mut self,
    ) -> Result<Vec<(FsrsPresetSimulatorRule, FsrsPreset)>> {
        let cache = self.fsrs_preset_overlay_cache()?;
        cache
            .simulator_rules
            .iter()
            .map(|rule| {
                let preset = cache
                    .presets
                    .get(&rule.preset_id)
                    .or_invalid("FSRS simulator preset rule references an unknown preset")?
                    .clone();
                Ok((rule.clone(), preset))
            })
            .collect()
    }

    fn fsrs_preset_overlay_cache(&mut self) -> Result<&FsrsPresetOverlayCache> {
        if self.state.fsrs_preset_overlay_cache.is_none() {
            let start = Instant::now();
            let cache = self.build_fsrs_preset_overlay_cache()?;
            tracing::debug!(
                presets = cache.presets.len(),
                rules = cache.rules.len(),
                elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
                "built FSRS preset overlay rule cache"
            );
            self.state.fsrs_preset_overlay_cache = Some(cache);
        }
        Ok(self.state.fsrs_preset_overlay_cache.as_ref().unwrap())
    }

    /// A matching overlay can select FSRS-7 regardless of the native deck.
    pub(super) fn fsrs7_repair_home_decks(&mut self) -> Result<Option<Vec<DeckId>>> {
        let cache = self.fsrs_preset_overlay_cache()?;
        if cache
            .rules
            .iter()
            .any(|rule| cache.presets[&rule.preset_id].fsrs_version == FsrsVersion::Seven)
        {
            return Ok(None);
        }
        let fsrs7: HashSet<_> = self
            .storage
            .all_deck_config()?
            .into_iter()
            .filter(|config| {
                FsrsVersion::try_from(config.inner.fsrs_version).unwrap_or(FsrsVersion::Seven)
                    == FsrsVersion::Seven
            })
            .map(|config| config.id)
            .collect();
        if fsrs7.is_empty() {
            return Ok(Some(vec![]));
        }
        let decks = self
            .storage
            .get_decks_map()?
            .into_values()
            .filter(|deck| deck.config_id().is_some_and(|id| fsrs7.contains(&id)))
            .map(|deck| deck.id)
            .collect();
        Ok(Some(decks))
    }

    fn fsrs_preset_rule_matches_card(&mut self, card_id: CardId, rule_node: Node) -> Result<bool> {
        let node = Node::Group(vec![
            Node::Search(SearchNode::CardIds(card_id.to_string())),
            Node::And,
            rule_node,
        ]);
        Ok(!self.search_cards(node, SortMode::NoOrder)?.is_empty())
    }

    fn build_fsrs_preset_overlay_cache(&mut self) -> Result<FsrsPresetOverlayCache> {
        let Some(overlay) =
            self.get_config_optional::<FsrsPresetOverlay, _>(FSRS_PRESET_OVERLAY_CONFIG_KEY)
        else {
            return Ok(FsrsPresetOverlayCache::default());
        };

        self.build_fsrs_preset_overlay_cache_from_overlay(overlay)
    }

    fn fsrs_overlay_presets_for_cards(
        &mut self,
        cards: &[FsrsPresetCard],
    ) -> Result<HashMap<CardId, Arc<FsrsPreset>>> {
        let cache = self.fsrs_preset_overlay_cache()?;
        if cache.rules.is_empty() || cards.is_empty() {
            return Ok(HashMap::new());
        }

        let start = Instant::now();
        let presets: HashMap<_, _> = cache
            .presets
            .iter()
            .map(|(id, preset)| (id.clone(), Arc::new(preset.clone())))
            .collect();
        let rules = cache.rules.clone();
        let uses_first_grade = rules.iter().any(|rule| node_uses_first_grade(&rule.node));
        let mut presets_by_card = HashMap::new();
        let mut unresolved = HashSet::new();
        let mut cached_non_matches = 0;

        for card in cards {
            if let Some(preset_id) = cache.card_to_preset.get(&card.id) {
                let preset = presets
                    .get(preset_id)
                    .or_invalid("FSRS preset rule references an unknown preset")?
                    .clone();
                presets_by_card.insert(card.id, preset);
            } else if cache.cards_without_preset.contains(&card.id) {
                cached_non_matches += 1;
            } else {
                unresolved.insert(card.id);
            }
        }
        tracing::debug!(
            cards = cards.len(),
            cached_matches = presets_by_card.len(),
            cached_non_matches,
            unresolved = unresolved.len(),
            uses_first_grade,
            elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
            "checked cached FSRS preset overlay card matches"
        );

        let mut cache_updates = Vec::new();
        if !unresolved.is_empty() {
            let table_start = Instant::now();
            let unresolved_cards: Vec<CardId> = unresolved.iter().copied().collect();
            self.storage.setup_fsrs_preset_search_cards_table()?;
            let matches = self
                .storage
                .set_fsrs_preset_search_table_to_card_ids(&unresolved_cards)
                .and_then(|()| {
                    tracing::debug!(
                        cards = unresolved_cards.len(),
                        elapsed_ms = table_start.elapsed().as_secs_f64() * 1000.0,
                        "built FSRS preset unresolved card table"
                    );
                    self.first_matching_fsrs_preset_rules_in_search_table(
                        &rules,
                        uses_first_grade,
                        unresolved_cards.len(),
                    )
                });
            if uses_first_grade {
                self.storage.clear_fsrs_preset_first_grades_table()?;
            }
            self.storage.clear_fsrs_preset_search_cards_table()?;
            for (card_id, rule_index) in matches? {
                let rule = &rules[rule_index];
                let preset = presets
                    .get(&rule.preset_id)
                    .or_invalid("FSRS preset rule references an unknown preset")?;
                unresolved.remove(&card_id);
                presets_by_card.insert(card_id, preset.clone());
                cache_updates.push((card_id, rule.preset_id.clone()));
            }
        }

        if let Some(cache) = self.state.fsrs_preset_overlay_cache.as_mut() {
            cache.card_to_preset.extend(cache_updates);
            cache.cards_without_preset.extend(unresolved);
        }
        tracing::debug!(
            cards = cards.len(),
            matched = presets_by_card.len(),
            elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
            "resolved FSRS preset overlay rules for card batch"
        );
        Ok(presets_by_card)
    }

    /// Returns each card in the FSRS preset search table that matches a rule,
    /// with the index of the first rule it matches.
    fn first_matching_fsrs_preset_rules_in_search_table(
        &mut self,
        rules: &[ResolvedFsrsPresetRule],
        uses_first_grade: bool,
        unresolved: usize,
    ) -> Result<Vec<(CardId, usize)>> {
        if uses_first_grade {
            let first_grade_start = Instant::now();
            self.storage.setup_fsrs_preset_first_grades_table()?;
            tracing::debug!(
                cards = unresolved,
                elapsed_ms = first_grade_start.elapsed().as_secs_f64() * 1000.0,
                "built FSRS preset first-grade table"
            );
        }

        // A repeated search can only match cards its first occurrence took.
        let mut seen_searches = HashSet::new();
        let mut rule_indices = Vec::new();
        for (rule_index, rule) in rules.iter().enumerate() {
            if seen_searches.insert(rule.search.as_str()) {
                rule_indices.push(rule_index);
            } else {
                tracing::debug!(
                    rule_index,
                    preset_id = rule.preset_id,
                    search = rule.search,
                    uses_regex = node_uses_regex(&rule.node),
                    "skipped duplicate FSRS preset overlay rule search for card batch"
                );
            }
        }

        if rule_indices.len() > FSRS_PRESET_ONE_SCAN_MAX_RULES {
            return self.first_matching_fsrs_preset_rules_one_by_one(
                rules,
                &rule_indices,
                uses_first_grade,
                unresolved,
            );
        }

        let start = Instant::now();
        let nodes: Vec<&Node> = rule_indices
            .iter()
            .map(|&rule_index| &rules[rule_index].node)
            .collect();
        let mut matches =
            self.first_matching_searches_in_fsrs_preset_search_table(&nodes, uses_first_grade)?;
        let mut matched_per_rule = vec![0; rules.len()];
        for (_, index) in &mut matches {
            *index = rule_indices[*index];
            matched_per_rule[*index] += 1;
        }
        tracing::debug!(
            rules = rule_indices.len(),
            cards = unresolved,
            matched = matches.len(),
            remaining = unresolved - matches.len(),
            ?matched_per_rule,
            elapsed_ms = start.elapsed().as_secs_f64() * 1000.0,
            "resolved FSRS preset overlay rules for card batch in one scan"
        );
        Ok(matches)
    }

    /// Runs one search per rule, removing matched cards from the search table
    /// so later rules only see cards earlier rules did not match.
    fn first_matching_fsrs_preset_rules_one_by_one(
        &mut self,
        rules: &[ResolvedFsrsPresetRule],
        rule_indices: &[usize],
        uses_first_grade: bool,
        unresolved: usize,
    ) -> Result<Vec<(CardId, usize)>> {
        let mut matches = Vec::new();
        for &rule_index in rule_indices {
            if matches.len() == unresolved {
                break;
            }
            let rule = &rules[rule_index];
            let rule_start = Instant::now();
            let matched_card_ids =
                self.search_cards_in_fsrs_preset_search_table(rule.node.clone(), uses_first_grade)?;
            self.storage
                .remove_fsrs_preset_search_table_card_ids(&matched_card_ids)?;
            matches.extend(
                matched_card_ids
                    .iter()
                    .map(|&card_id| (card_id, rule_index)),
            );
            tracing::debug!(
                rule_index,
                preset_id = rule.preset_id,
                search = rule.search,
                uses_regex = node_uses_regex(&rule.node),
                matched = matched_card_ids.len(),
                remaining = unresolved - matches.len(),
                elapsed_ms = rule_start.elapsed().as_secs_f64() * 1000.0,
                "resolved FSRS preset overlay rule for card batch"
            );
        }
        Ok(matches)
    }

    pub(crate) fn validate_fsrs_preset_overlay_json(&mut self, value: &[u8]) -> Result<()> {
        let overlay: FsrsPresetOverlay = serde_json::from_slice(value)?;
        self.build_fsrs_preset_overlay_cache_from_overlay(overlay)?;
        Ok(())
    }

    fn build_fsrs_preset_overlay_cache_from_overlay(
        &mut self,
        overlay: FsrsPresetOverlay,
    ) -> Result<FsrsPresetOverlayCache> {
        let mut presets = HashMap::new();
        for preset in overlay.presets {
            let id = preset.id.clone();
            let preset = preset.into_fsrs_preset()?;
            presets.insert(id, preset);
        }

        let mut rules = Vec::new();
        for rule in overlay.rules {
            require!(
                presets.contains_key(&rule.preset_id),
                "FSRS preset rule references an unknown preset"
            );
            let node = rule.search.try_into_search()?;
            require!(
                !node_uses_exact_fsrs_metric(&node),
                "FSRS preset rule searches must not use retrievability, stability, or difficulty properties"
            );
            rules.push(ResolvedFsrsPresetRule {
                preset_id: rule.preset_id,
                search: rule.search,
                node,
            });
        }
        for rule in &overlay.simulator_rules {
            require!(
                presets.contains_key(&rule.preset_id),
                "FSRS simulator preset rule references an unknown preset"
            );
            if let Some(search) = rule.search.as_ref() {
                let node = search.try_into_search()?;
                require!(
                    !node_uses_exact_fsrs_metric(&node),
                    "FSRS simulator preset rule searches must not use retrievability, stability, or difficulty properties"
                );
            }
            require!(
                rule.min_reps
                    .zip(rule.max_reps)
                    .is_none_or(|(min, max)| min <= max),
                "FSRS simulator preset rule has invalid rep bounds"
            );
            require!(
                rule.min_interval_days
                    .into_iter()
                    .chain(rule.max_interval_days)
                    .all(|value| value.is_finite()),
                "FSRS simulator preset rule has invalid interval bounds"
            );
            require!(
                rule.min_interval_days
                    .zip(rule.max_interval_days)
                    .is_none_or(|(min, max)| min <= max),
                "FSRS simulator preset rule has invalid interval bounds"
            );
        }

        Ok(FsrsPresetOverlayCache {
            presets,
            rules,
            simulator_rules: overlay.simulator_rules,
            card_to_preset: HashMap::new(),
            cards_without_preset: HashSet::new(),
        })
    }
}

/// An overlay routing cards tagged `tag` to the `addon:test:tagged` preset.
#[cfg(test)]
pub(crate) fn tagged_test_overlay(tag: &str) -> FsrsPresetOverlay {
    FsrsPresetOverlay {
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
            search: format!("tag:{tag}"),
            preset_id: "addon:test:tagged".into(),
        }],
        simulator_rules: Vec::new(),
    }
}

#[cfg(test)]
mod test;
