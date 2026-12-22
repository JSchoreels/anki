// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashMap;
use std::collections::HashSet;

use anki_proto::scheduler;
use anki_proto::scheduler::RwkvHistoricalReviewFingerprintRequest;
use anki_proto::scheduler::RwkvHistoricalReviewFingerprintResponse;
use anki_proto::scheduler::RwkvReviewInputRowsForCardsRequest;
use anki_proto::scheduler::RwkvReviewInputRowsForCardsResponse;
use anki_proto::scheduler::RwkvReviewInputRowsForDeckReviewQueueRequest;
use anki_proto::scheduler::RwkvReviewInputRowsForSearchRequest;
use sha2::Digest;
use sha2::Sha256;

use crate::card::Card;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::card::FsrsMemoryState;
use crate::deckconfig::DeckConfig;
use crate::deckconfig::DeckConfigId;
use crate::decks::Deck;
use crate::decks::DeckId;
use crate::ops::Op;
use crate::prelude::*;
use crate::scheduler::fsrs::memory_state::fsrs_memory_state_for_s90;
use crate::scheduler::fsrs::preset::FsrsPresetCard;
use crate::scheduler::fsrs::preset::FsrsPresetId;
use crate::scheduler::timing::SchedTimingToday;
use crate::search::parse_search;
use crate::search::Node;
use crate::search::PropertyKind;
use crate::search::SearchNode;
use crate::search::SortMode;
use crate::search::StateKind;
use crate::storage::RwkvHistoricalReviewRow;

pub(crate) mod answer_time_cache;
mod history;

pub(crate) use answer_time_cache::RwkvAnswerTimeHistoryCache;

const RWKV_HISTORY_HASH_DOMAIN: &[u8] = b"anki-rwkv-state-cache-history-v1\0";

#[derive(Default)]
struct RwkvHistoricalReplayOptions {
    preserved_learning_start_cutoffs: HashMap<i64, i64>,
    first_review_uses_creation: Option<bool>,
    recovery_checkpoint_max_age_millis: Option<i64>,
}

pub(crate) struct RwkvReviewRescheduleItem {
    pub(crate) card_id: CardId,
    pub(crate) interval_days: u32,
    pub(crate) elapsed_days: u32,
    pub(crate) s90: f32,
    pub(crate) target_retention: Option<f32>,
}

impl Collection {
    pub(crate) fn rwkv_historical_review_fingerprint(
        &mut self,
        input: RwkvHistoricalReviewFingerprintRequest,
    ) -> Result<RwkvHistoricalReviewFingerprintResponse> {
        self.visit_rwkv_historical_reviews(input, Default::default(), |_, _, _| {})
    }

    /// Share canonical replay semantics between cache validation and rebuilds.
    /// The visitor receives each retained review after hashing it, so
    /// checkpoint metadata and its identity describe exactly the same
    /// chronological prefix.
    fn visit_rwkv_historical_reviews(
        &mut self,
        input: RwkvHistoricalReviewFingerprintRequest,
        options: RwkvHistoricalReplayOptions,
        mut visit: impl FnMut(RwkvHistoricalFingerprintReview, [u8; 32], bool),
    ) -> Result<RwkvHistoricalReviewFingerprintResponse> {
        let started = std::time::Instant::now();
        let mut ignored_review_ids = input
            .ignored_review_ids
            .into_iter()
            .map(RevlogId)
            .collect::<Vec<_>>();
        ignored_review_ids.sort_unstable();
        ignored_review_ids.dedup();
        let (rows, active_ignored_review_ids) =
            self.storage.rwkv_historical_review_rows_with_cutoffs(
                &ignored_review_ids,
                &options.preserved_learning_start_cutoffs,
            )?;
        let queried_review_count = rows.len() as u64;
        let checkpoint_review_count = options.recovery_checkpoint_max_age_millis.and_then(|age| {
            let cutoff = rows.last()?.review_id - age;
            // Match the desktop checkpoint: retain at least one review in the
            // prefix, and leave at least one review for recovery replay.
            let count = rows.partition_point(|row| row.review_id <= cutoff).max(1);
            (count < rows.len()).then_some(count)
        });
        let timing = self.timing_today()?;

        let card_ids = rows
            .iter()
            .map(|row| CardId(row.card_id))
            .collect::<HashSet<_>>();
        // Presets only need each card's home deck, which the rows already carry.
        let mut preset_cards = Vec::with_capacity(card_ids.len());
        let mut seen_cards = HashSet::with_capacity(card_ids.len());
        for row in &rows {
            if seen_cards.insert(row.card_id) {
                preset_cards.push(FsrsPresetCard {
                    id: CardId(row.card_id),
                    home_deck_id: DeckId(row.deck_id),
                });
            }
        }
        let presets_by_card = self.fsrs_presets_for_preset_cards(&preset_cards)?;
        let stable_preset_ids_by_card = presets_by_card
            .into_iter()
            .map(|(card_id, preset)| {
                Ok((
                    card_id,
                    rwkv_stable_preset_id(&preset.id, &input.stable_preset_ids)?,
                ))
            })
            .collect::<Result<HashMap<_, _>>>()?;
        let preset_routes = if input.dynamic_preset_replay {
            self.rwkv_historical_preset_routes(&card_ids, &input.stable_preset_ids)?
        } else {
            Vec::new()
        };
        let decks_by_id = self.storage.get_decks_map()?;
        let configs_by_id = self.storage.get_deck_config_map()?;

        #[derive(Default)]
        struct CardReplayState {
            previous_review_id: Option<i64>,
            previous_interval_days: i64,
            review_count: u32,
        }
        let mut replay_state_by_card: HashMap<CardId, CardReplayState> = HashMap::new();
        let mut history_hash = rwkv_empty_history_hash();
        let mut last_review_id = 0;
        let expected_prefix_len = input
            .expected_identity
            .as_ref()
            .map(|expected| expected.review_count)
            .filter(|&count| count > 0 && count < queried_review_count);
        let mut prefix_matches_expected = false;

        for (index, row) in rows.into_iter().enumerate() {
            if Some(index as u64) == expected_prefix_len {
                // The first review after the prefix must be strictly newer, as
                // incremental replay resumes after the prefix's last review id.
                prefix_matches_expected = prefix_matches_expected && row.review_id > last_review_id;
            }
            let card_id = CardId(row.card_id);
            let day_offset = rwkv_historical_day_offset(row.review_id, &timing);
            let card_state = replay_state_by_card.entry(card_id).or_default();
            let previous_review_id = card_state.previous_review_id.replace(row.review_id);
            let review_count_so_far = card_state.review_count;
            let previous_interval_days = card_state.previous_interval_days;
            card_state.previous_interval_days = row.interval_days;
            card_state.review_count += 1;
            let (elapsed_days, elapsed_seconds) = if let Some(previous_review_id) =
                previous_review_id
            {
                (
                    (day_offset - rwkv_historical_day_offset(previous_review_id, &timing)).max(0),
                    ((row.review_id - previous_review_id) / 1000).max(0),
                )
            } else if row.is_learning_start
                && options.first_review_uses_creation.unwrap_or_else(|| {
                    rwkv_first_review_uses_card_creation(
                        row.deck_id,
                        &decks_by_id,
                        &configs_by_id,
                        &input.first_review_uses_creation_by_config_id,
                    )
                })
            {
                let elapsed_seconds = ((row.review_id - row.card_id) / 1000).max(0);
                (elapsed_seconds / 86_400, elapsed_seconds)
            } else {
                (-1, -1)
            };
            let stable_preset_id = preset_routes
                .iter()
                .find(|route| route.matches(card_id, review_count_so_far, previous_interval_days))
                .map(|route| route.stable_preset_id)
                .or_else(|| stable_preset_ids_by_card.get(&card_id).copied())
                .or_invalid("missing stable RWKV preset id")?;

            last_review_id = last_review_id.max(row.review_id);
            let review = RwkvHistoricalFingerprintReview {
                row,
                stable_preset_id,
                day_offset,
                elapsed_days,
                elapsed_seconds,
            };
            history_hash = rwkv_history_hash_after_review(history_hash, &review);
            visit(
                review,
                history_hash,
                Some(index + 1) == checkpoint_review_count,
            );
            if Some(index as u64 + 1) == expected_prefix_len {
                prefix_matches_expected =
                    input.expected_identity.as_ref().is_some_and(|expected| {
                        expected.last_review_id == last_review_id
                            && expected.history_hash == rwkv_history_hash_hex(history_hash)
                    });
            }
        }

        tracing::debug!(
            reviews = queried_review_count,
            elapsed_ms = started.elapsed().as_secs_f64() * 1000.0,
            "computed RWKV historical review fingerprint in Rust"
        );
        let history_hash = rwkv_history_hash_hex(history_hash);
        let all_ignored_review_ids_are_active = ignored_review_ids
            .iter()
            .map(|review_id| review_id.0)
            .eq(active_ignored_review_ids.iter().copied());
        let history_is_valid = all_ignored_review_ids_are_active
            && input.expected_identity.is_some_and(|expected| {
                expected.last_review_id == last_review_id
                    && expected.review_count == queried_review_count
                    && expected.history_hash == history_hash
            });
        let history_prefix_is_valid = all_ignored_review_ids_are_active && prefix_matches_expected;
        Ok(RwkvHistoricalReviewFingerprintResponse {
            last_review_id,
            review_count: queried_review_count,
            history_hash,
            active_ignored_review_ids,
            queried_review_count,
            history_is_valid,
            history_prefix_is_valid,
        })
    }

    fn rwkv_historical_preset_routes(
        &mut self,
        included_card_ids: &HashSet<CardId>,
        stable_preset_ids: &HashMap<String, i64>,
    ) -> Result<Vec<RwkvHistoricalPresetRoute>> {
        let mut search_cache: HashMap<String, HashSet<CardId>> = HashMap::new();
        self.fsrs_preset_simulator_rules()?
            .into_iter()
            .map(|(rule, preset)| {
                let card_ids = match rule
                    .search
                    .as_deref()
                    .map(str::trim)
                    .filter(|search| !search.is_empty())
                {
                    Some(search) => {
                        if let Some(card_ids) = search_cache.get(search) {
                            Some(card_ids.clone())
                        } else {
                            let card_ids = self
                                .search_cards(search, SortMode::NoOrder)?
                                .into_iter()
                                .filter(|card_id| included_card_ids.contains(card_id))
                                .collect::<HashSet<_>>();
                            search_cache.insert(search.to_string(), card_ids.clone());
                            Some(card_ids)
                        }
                    }
                    None => None,
                };
                Ok(RwkvHistoricalPresetRoute {
                    stable_preset_id: rwkv_stable_preset_id(&preset.id, stable_preset_ids)?,
                    card_ids,
                    min_reps: rule.min_reps,
                    max_reps: rule.max_reps,
                    min_interval_days: rule.min_interval_days,
                    max_interval_days: rule.max_interval_days,
                })
            })
            .collect()
    }

    pub(crate) fn apply_rwkv_review_reschedule(
        &mut self,
        items: Vec<RwkvReviewRescheduleItem>,
    ) -> Result<OpOutput<usize>> {
        let timing = self.timing_today()?;
        let usn = self.usn()?;

        self.transact(Op::Custom("RWKV reschedule".into()), |col| {
            let mut updated = 0;
            for item in items {
                require!(item.interval_days >= 1, "invalid RWKV interval");
                require!(item.s90.is_finite() && item.s90 > 0.0, "invalid RWKV S90");
                if let Some(target_retention) = item.target_retention {
                    require!(
                        valid_card_desired_retention(target_retention),
                        "invalid RWKV target retention"
                    );
                }

                let Some(mut card) = col.storage.get_card(item.card_id)? else {
                    continue;
                };
                if !(card.ctype == CardType::Review && card.queue == CardQueue::Review) {
                    continue;
                }

                let original = card.clone();
                card.interval = item.interval_days;
                card.memory_state = Some(if card.memory_state.is_some() {
                    rwkv_rescheduled_memory_state(&card, item.s90)
                } else {
                    let preset = col.fsrs_preset_for_card(&card)?;
                    fsrs_memory_state_for_s90(&preset.params, item.s90)?
                });
                if let Some(target_retention) = item.target_retention {
                    card.desired_retention = Some(target_retention);
                }

                let due = if card.original_due != 0 {
                    &mut card.original_due
                } else {
                    &mut card.due
                };
                *due = rwkv_rescheduled_due_day(
                    timing.days_elapsed,
                    item.elapsed_days,
                    item.interval_days,
                );

                col.update_card_inner(&mut card, original, usn)?;
                updated += 1;
            }

            Ok(updated)
        })
    }

    pub(crate) fn rwkv_review_input_rows_for_cards(
        &mut self,
        input: RwkvReviewInputRowsForCardsRequest,
    ) -> Result<RwkvReviewInputRowsForCardsResponse> {
        let card_ids: Vec<CardId> = input.card_ids.into_iter().map(Into::into).collect();
        if card_ids.is_empty() {
            return Ok(RwkvReviewInputRowsForCardsResponse::default());
        }

        let timing = self.timing_today()?;
        let decks_by_id = self.storage.get_decks_map()?;
        let configs_by_id = self.storage.get_deck_config_map()?;
        let enabled_deck_ids = (!input.include_disabled_decks)
            .then(|| rwkv_enabled_deck_ids(&decks_by_id, &configs_by_id));
        let cards = self.storage.rwkv_review_input_candidate_cards_for_ids(
            &card_ids,
            input.include_suspended_review,
            input.include_new_cards,
            enabled_deck_ids.as_ref(),
        )?;
        let mut response = self.rwkv_review_input_rows_from_cards(
            cards,
            timing,
            &decks_by_id,
            &configs_by_id,
            RwkvReviewInputRowOptions {
                include_suspended_review: input.include_suspended_review,
                include_disabled_decks: input.include_disabled_decks,
                include_comparison_data: false,
            },
        )?;
        response.searched_cards = card_ids.len() as u32;
        Ok(response)
    }

    pub(crate) fn rwkv_review_input_rows_for_search(
        &mut self,
        input: RwkvReviewInputRowsForSearchRequest,
    ) -> Result<RwkvReviewInputRowsForCardsResponse> {
        let timing = self.timing_today()?;
        let decks_by_id = self.storage.get_decks_map()?;
        let configs_by_id = self.storage.get_deck_config_map()?;
        let enabled_deck_ids = (!input.include_disabled_decks)
            .then(|| rwkv_enabled_deck_ids(&decks_by_id, &configs_by_id));
        let parsed_search = parse_search(&input.search)?;
        let candidate_search =
            broaden_retrievability_properties(Node::Group(parsed_search.clone()), false);
        let guard = self.search_cards_into_table(candidate_search, SortMode::NoOrder)?;
        let searched_cards = guard.cards as u32;
        let include_new_cards =
            input.include_new_cards || search_explicitly_includes_new_cards(&parsed_search);
        let cards = guard
            .col
            .storage
            .rwkv_review_input_candidate_cards_in_search(
                input.include_suspended_review,
                include_new_cards,
                enabled_deck_ids.as_ref(),
            )?;
        let mut response = guard.col.rwkv_review_input_rows_from_cards(
            cards,
            timing,
            &decks_by_id,
            &configs_by_id,
            RwkvReviewInputRowOptions {
                include_suspended_review: input.include_suspended_review,
                include_disabled_decks: input.include_disabled_decks,
                include_comparison_data: input.include_comparison_data,
            },
        )?;
        response.searched_cards = searched_cards;
        Ok(response)
    }

    pub(crate) fn rwkv_review_input_rows_for_deck_review_queue(
        &mut self,
        input: RwkvReviewInputRowsForDeckReviewQueueRequest,
    ) -> Result<RwkvReviewInputRowsForCardsResponse> {
        let deck_id = DeckId(input.deck_id);
        let Some(deck) = self.get_deck(deck_id)? else {
            return Ok(RwkvReviewInputRowsForCardsResponse::default());
        };
        let deck_ids = self.storage.deck_id_with_children(deck.as_ref())?;
        let timing = self.timing_today()?;
        let decks_by_id = self.storage.get_decks_map()?;
        let configs_by_id = self.storage.get_deck_config_map()?;
        let enabled_deck_ids = (!input.include_disabled_decks)
            .then(|| rwkv_enabled_deck_ids(&decks_by_id, &configs_by_id));
        let suspended_filter = if input.include_new_cards {
            crate::storage::card::learnable::learnable_suspended_filter(
                deck_ids.iter().copied(),
                &decks_by_id,
                &configs_by_id,
                timing,
            )
        } else {
            None
        };
        let (searched_cards, mut cards) = self
            .storage
            .rwkv_review_input_candidate_cards_for_deck_review_queue(
                &deck_ids,
                enabled_deck_ids.as_ref(),
                input.include_new_cards,
                suspended_filter.as_deref(),
            )?;
        for card in &mut cards {
            if card.queue == CardQueue::Suspended {
                card.restore_queue_from_type();
            }
        }
        let mut response = self.rwkv_review_input_rows_from_cards(
            cards,
            timing,
            &decks_by_id,
            &configs_by_id,
            RwkvReviewInputRowOptions {
                include_suspended_review: false,
                include_disabled_decks: input.include_disabled_decks,
                include_comparison_data: false,
            },
        )?;
        response.searched_cards = searched_cards;
        Ok(response)
    }

    fn rwkv_review_input_rows_from_cards(
        &mut self,
        mut cards: Vec<Card>,
        timing: SchedTimingToday,
        decks_by_id: &HashMap<DeckId, Deck>,
        configs_by_id: &HashMap<DeckConfigId, DeckConfig>,
        options: RwkvReviewInputRowOptions,
    ) -> Result<RwkvReviewInputRowsForCardsResponse> {
        self.populate_rwkv_last_review_times(&mut cards)?;

        let mut deck_config_decks = HashSet::new();
        let mut cards_with_supported_state = 0;
        let mut disabled_config_cards = 0;
        let mut eligible = Vec::new();
        let loaded_cards = cards.len() as u32;

        for card in cards {
            let Some(state) = self.rwkv_review_input_state(
                &card,
                timing,
                options.include_suspended_review,
                true,
            )?
            else {
                continue;
            };
            cards_with_supported_state += 1;

            let current_deck_id = card.original_deck_id.or(card.deck_id);
            deck_config_decks.insert(current_deck_id);
            let Some(deck) = decks_by_id.get(&current_deck_id) else {
                continue;
            };
            let Some(config_id) = deck.config_id() else {
                continue;
            };
            let Some(config) = configs_by_id.get(&config_id) else {
                continue;
            };
            if !rwkv_config_active(config) && !options.include_disabled_decks {
                disabled_config_cards += 1;
                continue;
            }
            eligible.push(RwkvReviewInputRowPartial {
                target_retention: deck.effective_desired_retention(config),
                batch_size: config.inner.rwkv_review_batch_size,
                enforce_grade_order: config.inner.rwkv_review_enforce_grade_order,
                card,
                current_deck_id,
                state,
            });
        }

        let preset_cards: Vec<_> = eligible
            .iter()
            .map(|partial| partial.card.clone())
            .collect();
        let presets_by_card = self.fsrs_presets_for_cards(&preset_cards)?;
        let rows = eligible
            .into_iter()
            .filter_map(|partial| {
                let preset = presets_by_card.get(&partial.card.id)?;
                Some(scheduler::rwkv_review_input_rows_for_cards_response::Row {
                    card_id: partial.card.id.0,
                    note_id: partial.card.note_id.0,
                    deck_id: partial.current_deck_id.0,
                    preset_id: rwkv_fsrs_preset_id_to_string(preset.id.clone()),
                    card_type: partial.card.ctype as i32,
                    card_queue: partial.card.queue as i32,
                    card_due: partial.card.due,
                    interval_days: partial.card.interval,
                    ease_factor: partial.card.ease_factor.into(),
                    reps: partial.card.reps,
                    lapses: partial.card.lapses,
                    day_offset: timing.days_elapsed,
                    current_state_kind: partial.state.state_kind,
                    current_normal_state_kind: partial.state.normal_state_kind,
                    current_elapsed_days: partial.state.elapsed_days,
                    current_elapsed_seconds: partial.state.elapsed_seconds,
                    current_elapsed_since_secs: partial.state.elapsed_since.map(|time| time.0),
                    remaining_steps: Some(partial.card.remaining_steps()),
                    in_filtered_deck: partial.card.original_deck_id.0 != 0,
                    review_step_due_secs: partial.card.review_step_due_at().map(|due| due.0),
                    target_retention: valid_rwkv_target_retention(partial.target_retention),
                    batch_size: partial.batch_size,
                    enforce_grade_order: Some(partial.enforce_grade_order),
                    fsrs_memory_state: options
                        .include_comparison_data
                        .then(|| partial.card.memory_state.map(Into::into))
                        .flatten(),
                    fsrs_parameters: if options.include_comparison_data {
                        preset.params.clone()
                    } else {
                        Vec::new()
                    },
                    fsrs_historical_retention: options
                        .include_comparison_data
                        .then_some(preset.historical_retention),
                })
            })
            .collect();

        Ok(RwkvReviewInputRowsForCardsResponse {
            rows,
            loaded_cards,
            cards_with_supported_state,
            disabled_config_cards,
            deck_configs: deck_config_decks.len() as u32,
            searched_cards: 0,
        })
    }

    fn rwkv_review_input_state(
        &self,
        card: &Card,
        timing: SchedTimingToday,
        include_suspended_review: bool,
        first_review_elapsed_from_card_creation: bool,
    ) -> Result<Option<RwkvReviewInputState>> {
        // A generated step keeps its learning phase even if another client
        // saved the card without its optional step duration.
        let phase_queue = if card.queue == CardQueue::Review
            && (is_model_learning_step(card) || card.review_step_due_at().is_some())
        {
            CardQueue::Learn
        } else {
            card.queue
        };
        match (card.ctype, phase_queue) {
            (CardType::New, CardQueue::New) => {
                let elapsed_since =
                    first_review_elapsed_from_card_creation.then(|| card.id.as_secs());
                let elapsed_seconds =
                    elapsed_since.map(|since| timing.now.elapsed_secs_since_clamped(since));
                Ok(Some(RwkvReviewInputState {
                    state_kind: "normal".to_string(),
                    normal_state_kind: "new".to_string(),
                    elapsed_days: elapsed_seconds.map(|elapsed_seconds| elapsed_seconds / 86_400),
                    elapsed_seconds,
                    elapsed_since,
                }))
            }
            (CardType::Review, CardQueue::Review | CardQueue::Suspended) => {
                if card.queue == CardQueue::Suspended && !include_suspended_review {
                    return Ok(None);
                }

                let last_review_time = self.rwkv_last_review_time(card)?;
                let elapsed_days = last_review_time.map(|last_review_time| {
                    timing
                        .next_day_at
                        .elapsed_days_since_clamped(last_review_time)
                });
                let elapsed_seconds = last_review_time.map(|last_review_time| {
                    TimestampSecs::now().elapsed_secs_since_clamped(last_review_time)
                });
                Ok(Some(RwkvReviewInputState {
                    state_kind: elapsed_days
                        .map(|_| "normal".to_string())
                        .unwrap_or_default(),
                    normal_state_kind: elapsed_days
                        .map(|_| "review".to_string())
                        .unwrap_or_default(),
                    elapsed_days,
                    elapsed_seconds,
                    elapsed_since: last_review_time,
                }))
            }
            (CardType::Learn, CardQueue::Learn | CardQueue::DayLearn) => {
                let elapsed_since = self.rwkv_last_review_time(card)?;
                let elapsed_seconds = elapsed_since.map(|last_review_time| {
                    TimestampSecs::now().elapsed_secs_since_clamped(last_review_time)
                });
                Ok(Some(RwkvReviewInputState {
                    state_kind: elapsed_seconds
                        .map(|_| "normal".to_string())
                        .unwrap_or_default(),
                    normal_state_kind: elapsed_seconds
                        .map(|_| "learning".to_string())
                        .unwrap_or_default(),
                    elapsed_days: elapsed_since.map(|last_review_time| {
                        timing
                            .next_day_at
                            .elapsed_days_since_clamped(last_review_time)
                    }),
                    elapsed_seconds,
                    elapsed_since,
                }))
            }
            (CardType::Relearn, CardQueue::Learn | CardQueue::DayLearn) => {
                let Some(last_review_time) = self.rwkv_last_review_time(card)? else {
                    return Ok(Some(RwkvReviewInputState {
                        state_kind: String::new(),
                        normal_state_kind: String::new(),
                        elapsed_days: None,
                        elapsed_seconds: None,
                        elapsed_since: None,
                    }));
                };
                Ok(Some(RwkvReviewInputState {
                    state_kind: "normal".to_string(),
                    normal_state_kind: "relearning".to_string(),
                    elapsed_days: Some(
                        timing
                            .next_day_at
                            .elapsed_days_since_clamped(last_review_time),
                    ),
                    elapsed_seconds: Some(
                        TimestampSecs::now().elapsed_secs_since_clamped(last_review_time),
                    ),
                    elapsed_since: Some(last_review_time),
                }))
            }
            _ => Ok(None),
        }
    }

    fn rwkv_last_review_time(&self, card: &Card) -> Result<Option<TimestampSecs>> {
        Ok(card.last_review_time)
    }

    /// Keep older, unlogged new-card resets when a scheduling operation makes
    /// the card non-new. The card update and boundary share the operation's
    /// undo.
    pub(crate) fn prepare_rwkv_new_card_reset(&mut self, card: &mut Card) -> Result<()> {
        if card.ctype == CardType::New {
            if let Some(previous) = self.storage.last_unreset_review(card.id)? {
                card.rwkv_history_reset_after = Some(
                    card.rwkv_history_reset_after
                        .unwrap_or_default()
                        .max(previous.0),
                );
            }
            self.mirror_rwkv_history_reset(card)?;
        }
        Ok(())
    }

    /// Keep the mirror in the same undoable operation as the card change.
    pub(crate) fn mirror_rwkv_history_reset(&mut self, card: &Card) -> Result<()> {
        let key = crate::config::rwkv_history_reset_config_key(card.id);
        let boundary = card.rwkv_history_reset_after.unwrap_or_default().max(0);
        let previous: Option<crate::config::RwkvHistoryResetMirror> =
            self.storage.get_config_value(&key)?;
        if (boundary > 0 || previous.is_some())
            && previous.is_none_or(|mirror| mirror.after != Some(boundary))
        {
            let mirror = crate::config::RwkvHistoryResetMirror::new(Some(boundary), previous);
            self.set_config(key.as_str(), &mirror)?;
        }
        Ok(())
    }

    pub(crate) fn migrate_rwkv_history_reset_mirrors(&mut self) -> Result<()> {
        let boundaries = self.storage.unmirrored_rwkv_history_resets()?;
        if !boundaries.is_empty() {
            self.transact_no_undo(|col| {
                for (card_id, boundary, modified) in boundaries {
                    let key = crate::config::rwkv_history_reset_config_key(card_id);
                    let mirror = crate::config::RwkvHistoryResetMirror {
                        after: Some(boundary),
                        updated: modified.0.saturating_mul(1000),
                    };
                    col.set_config(key.as_str(), &mirror)?;
                }
                Ok(())
            })?;
        }
        Ok(())
    }

    pub(crate) fn mirror_rwkv_card_only_reset(&mut self, card: &Card) -> Result<()> {
        if let Some(boundary) = card.rwkv_history_reset_after.filter(|after| *after > 0) {
            let key = crate::config::rwkv_history_reset_config_key(card.id);
            let mirror = crate::config::RwkvHistoryResetMirror {
                after: Some(boundary),
                updated: card.mtime.0.saturating_mul(1000),
            };
            self.set_config(key.as_str(), &mirror)?;
        }
        Ok(())
    }

    pub(crate) fn populate_rwkv_last_review_times(&self, cards: &mut [Card]) -> Result<()> {
        for card in cards.iter_mut() {
            self.storage.populate_rwkv_history_reset(card)?;
        }
        let needs_review_time = |card: &Card| {
            card.last_review_time.is_none()
                || card.rwkv_history_reset_after.is_some_and(|cutoff| {
                    card.last_review_time
                        .is_some_and(|time| time.0.saturating_mul(1000) <= cutoff)
                })
        };
        let missing_card_ids: Vec<_> = cards
            .iter()
            .filter(|card| needs_review_time(card))
            .map(|card| card.id)
            .collect();
        if missing_card_ids.is_empty() {
            return Ok(());
        }

        let review_times = self.storage.rwkv_times_of_last_review(&missing_card_ids)?;
        for card in cards {
            if needs_review_time(card) {
                card.last_review_time = review_times.get(&card.id).copied();
            }
        }

        Ok(())
    }
}

/// Broaden RWKV-dependent conditions so RWKV can score every potential match.
///
/// The final search runs after the resulting scores have been cached. Treating
/// each model-dependent predicate as independently satisfiable may load extra
/// candidates, but cannot omit a card that the final search could match.
fn broaden_retrievability_properties(node: Node, negated: bool) -> Node {
    match node {
        Node::Not(inner) => Node::Not(Box::new(broaden_retrievability_properties(
            *inner, !negated,
        ))),
        Node::Group(nodes) => Node::Group(
            nodes
                .into_iter()
                .map(|node| broaden_retrievability_properties(node, negated))
                .collect(),
        ),
        Node::Search(SearchNode::Property {
            kind: PropertyKind::RwkvRetrievability(_) | PropertyKind::RwkvCurveRetrievability(_),
            ..
        })
        // `is:due` can follow RWKV-Instant, so cards not yet due by date need
        // scores too.
        | Node::Search(SearchNode::State(
            StateKind::Due | StateKind::RwkvDue | StateKind::RwkvCurveDue,
        )) => boolean_search_node(!negated),
        other => other,
    }
}

fn boolean_search_node(value: bool) -> Node {
    let all_cards = Node::Search(SearchNode::WholeCollection);
    if value {
        all_cards
    } else {
        Node::Not(Box::new(all_cards))
    }
}

fn search_explicitly_includes_new_cards(nodes: &[Node]) -> bool {
    nodes
        .iter()
        .any(|node| node_explicitly_includes_new_cards(node, false))
}

fn node_explicitly_includes_new_cards(node: &Node, negated: bool) -> bool {
    match node {
        Node::Search(SearchNode::State(StateKind::New)) => !negated,
        Node::Not(inner) => node_explicitly_includes_new_cards(inner, !negated),
        Node::Group(nodes) => nodes
            .iter()
            .any(|node| node_explicitly_includes_new_cards(node, negated)),
        Node::And | Node::Or | Node::Search(_) => false,
    }
}

#[derive(Debug, Clone, Copy)]
pub(crate) struct RwkvReviewCandidateMetadata {
    pub(crate) target_retention: f32,
    pub(crate) reviewed_today: bool,
    pub(crate) elapsed_secs_since_last_review: Option<u32>,
    pub(crate) current_deck_id: DeckId,
    pub(crate) source_deck_id: DeckId,
    pub(crate) review_step_due: Option<bool>,
}

fn is_model_learning_step(card: &Card) -> bool {
    matches!(card.ctype, CardType::Learn | CardType::Relearn)
        && !card.is_filtered()
        && card.remaining_steps() == 0
}

pub(crate) fn rwkv_review_candidate_metadata(
    col: &mut Collection,
    card_ids: &[CardId],
    timing: SchedTimingToday,
) -> Result<HashMap<CardId, RwkvReviewCandidateMetadata>> {
    let mut cards = col.all_cards_for_ids(card_ids, false)?;
    col.populate_rwkv_last_review_times(&mut cards)?;
    let mut metadata = HashMap::with_capacity(cards.len());
    let mut partial_by_card = HashMap::new();
    let mut without_card_target = Vec::new();

    for card in cards {
        let model_step_in_learning = matches!(card.queue, CardQueue::Learn | CardQueue::DayLearn)
            && is_model_learning_step(&card);
        if card.queue != CardQueue::Review && !model_step_in_learning {
            continue;
        }

        let review_step_due = if card.is_filtered() {
            None
        } else {
            card.review_step_due_at().map(|due| due <= timing.now)
        };
        let partial = RwkvReviewCandidatePartial {
            reviewed_today: card_reviewed_today(&card, timing),
            elapsed_secs_since_last_review: card
                .last_review_time
                .map(|last_review_time| timing.now.elapsed_secs_since_clamped(last_review_time)),
            current_deck_id: card.deck_id,
            source_deck_id: card.original_deck_id.or(card.deck_id),
            review_step_due: review_step_due.filter(|_| card.remaining_steps() > 0),
        };
        if let Some(desired_retention) = card_desired_retention(&card) {
            metadata.insert(card.id, partial.with_target_retention(desired_retention));
        } else {
            partial_by_card.insert(card.id, partial);
            without_card_target.push(card);
        }
    }

    for (card_id, preset) in col.fsrs_presets_for_cards(&without_card_target)? {
        if let Some(partial) = partial_by_card.remove(&card_id) {
            metadata.insert(
                card_id,
                partial.with_target_retention(preset.desired_retention),
            );
        }
    }

    Ok(metadata)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RwkvReviewScoreEligibility {
    Eligible,
    Deferred {
        required_intervening_reviews: Option<u32>,
        intervening_reviews: Option<u32>,
        remaining_elapsed_secs: Option<u32>,
    },
    Blocked,
}

pub(crate) fn rwkv_review_score_eligibility(
    score: f32,
    metadata: &RwkvReviewCandidateMetadata,
    min_intervening_reviews: u32,
    min_elapsed_secs: u32,
    intervening_reviews: Option<u32>,
    target_retention: Option<f32>,
) -> RwkvReviewScoreEligibility {
    rwkv_review_score_eligibility_inner(
        score,
        metadata,
        min_intervening_reviews,
        min_elapsed_secs,
        intervening_reviews,
        RwkvReviewTarget::Enforce(target_retention),
    )
}

pub(crate) fn rwkv_review_score_eligibility_ignoring_retention(
    score: f32,
    metadata: &RwkvReviewCandidateMetadata,
    min_intervening_reviews: u32,
    min_elapsed_secs: u32,
    intervening_reviews: Option<u32>,
) -> RwkvReviewScoreEligibility {
    rwkv_review_score_eligibility_inner(
        score,
        metadata,
        min_intervening_reviews,
        min_elapsed_secs,
        intervening_reviews,
        RwkvReviewTarget::Ignore,
    )
}

enum RwkvReviewTarget {
    Enforce(Option<f32>),
    Ignore,
}

pub(crate) fn relative_overdueness(retrievability: f32, target_retention: f32) -> f32 {
    retrievability / target_retention.max(0.0001)
}

pub(crate) fn rwkv_review_relative_overdueness(
    retrievability: f32,
    metadata: &RwkvReviewCandidateMetadata,
    target_retention: Option<f32>,
) -> f32 {
    relative_overdueness(
        retrievability,
        rwkv_review_target_retention(metadata, target_retention),
    )
}

fn rwkv_review_target_retention(
    metadata: &RwkvReviewCandidateMetadata,
    target_retention: Option<f32>,
) -> f32 {
    target_retention
        .filter(|target| target.is_finite() && (0.0..=1.0).contains(target))
        .unwrap_or(metadata.target_retention)
}

fn rwkv_review_score_eligibility_inner(
    score: f32,
    metadata: &RwkvReviewCandidateMetadata,
    min_intervening_reviews: u32,
    min_elapsed_secs: u32,
    intervening_reviews: Option<u32>,
    target: RwkvReviewTarget,
) -> RwkvReviewScoreEligibility {
    let score_above_target = match target {
        RwkvReviewTarget::Enforce(target_retention) => {
            score > rwkv_review_target_retention(metadata, target_retention)
        }
        RwkvReviewTarget::Ignore => false,
    };

    if !score.is_finite() || !metadata.review_step_due.unwrap_or(!score_above_target) {
        return RwkvReviewScoreEligibility::Blocked;
    }

    rwkv_repeat_spacing_eligibility(
        metadata.reviewed_today,
        metadata.elapsed_secs_since_last_review,
        min_intervening_reviews,
        min_elapsed_secs,
        intervening_reviews,
    )
}

/// The minimum of other reviews only spaces repeats within one study day.
/// Otherwise the last cards answered in a small deck could never return, as
/// nothing else is left to answer.
pub(crate) fn rwkv_repeat_spacing_eligibility(
    reviewed_today: bool,
    elapsed_secs_since_last_review: Option<u32>,
    min_intervening_reviews: u32,
    min_elapsed_secs: u32,
    intervening_reviews: Option<u32>,
) -> RwkvReviewScoreEligibility {
    let required_intervening_reviews = (reviewed_today
        && !rwkv_review_intervening_reviews_elapsed(intervening_reviews, min_intervening_reviews))
    .then_some(min_intervening_reviews);
    let remaining_elapsed_secs = elapsed_secs_since_last_review
        .filter(|elapsed_secs| *elapsed_secs < min_elapsed_secs)
        .map(|elapsed_secs| min_elapsed_secs - elapsed_secs);
    if required_intervening_reviews.is_some() || remaining_elapsed_secs.is_some() {
        RwkvReviewScoreEligibility::Deferred {
            required_intervening_reviews,
            intervening_reviews,
            remaining_elapsed_secs,
        }
    } else {
        RwkvReviewScoreEligibility::Eligible
    }
}

fn rwkv_review_intervening_reviews_elapsed(
    intervening_reviews: Option<u32>,
    min_intervening_reviews: u32,
) -> bool {
    min_intervening_reviews == 0
        || intervening_reviews.is_none_or(|reviews| reviews >= min_intervening_reviews)
}

#[derive(Debug, Clone, Copy)]
struct RwkvReviewCandidatePartial {
    reviewed_today: bool,
    elapsed_secs_since_last_review: Option<u32>,
    current_deck_id: DeckId,
    source_deck_id: DeckId,
    review_step_due: Option<bool>,
}

impl RwkvReviewCandidatePartial {
    fn with_target_retention(self, target_retention: f32) -> RwkvReviewCandidateMetadata {
        RwkvReviewCandidateMetadata {
            target_retention,
            reviewed_today: self.reviewed_today,
            elapsed_secs_since_last_review: self.elapsed_secs_since_last_review,
            current_deck_id: self.current_deck_id,
            source_deck_id: self.source_deck_id,
            review_step_due: self.review_step_due,
        }
    }
}

#[derive(Debug)]
struct RwkvHistoricalPresetRoute {
    stable_preset_id: i64,
    card_ids: Option<HashSet<CardId>>,
    min_reps: Option<u32>,
    max_reps: Option<u32>,
    min_interval_days: Option<f32>,
    max_interval_days: Option<f32>,
}

impl RwkvHistoricalPresetRoute {
    fn matches(&self, card_id: CardId, reps: u32, interval_days: i64) -> bool {
        self.card_ids
            .as_ref()
            .is_none_or(|card_ids| card_ids.contains(&card_id))
            && self.min_reps.is_none_or(|minimum| reps >= minimum)
            && self.max_reps.is_none_or(|maximum| reps <= maximum)
            && self
                .min_interval_days
                .is_none_or(|minimum| interval_days as f32 >= minimum)
            && self
                .max_interval_days
                .is_none_or(|maximum| interval_days as f32 <= maximum)
    }
}

#[derive(Debug, Clone, Copy)]
struct RwkvHistoricalFingerprintReview {
    row: RwkvHistoricalReviewRow,
    stable_preset_id: i64,
    day_offset: i64,
    elapsed_days: i64,
    elapsed_seconds: i64,
}

fn rwkv_stable_preset_id(
    preset_id: &FsrsPresetId,
    stable_preset_ids: &HashMap<String, i64>,
) -> Result<i64> {
    match preset_id {
        FsrsPresetId::DeckConfig(id) => Ok(id.0),
        FsrsPresetId::Addon(id) => id
            .parse()
            .ok()
            .or_else(|| stable_preset_ids.get(id).copied())
            .or_invalid("missing stable id for add-on FSRS preset"),
    }
}

fn rwkv_first_review_uses_card_creation(
    deck_id: i64,
    decks_by_id: &HashMap<DeckId, Deck>,
    configs_by_id: &HashMap<DeckConfigId, DeckConfig>,
    requested_values_by_config_id: &HashMap<i64, bool>,
) -> bool {
    decks_by_id
        .get(&DeckId(deck_id))
        .and_then(Deck::config_id)
        .is_some_and(|config_id| {
            requested_values_by_config_id
                .get(&config_id.0)
                .copied()
                .or_else(|| configs_by_id.get(&config_id).map(|_| true))
                .unwrap_or(false)
        })
}

fn rwkv_historical_day_offset(review_id: i64, timing: &SchedTimingToday) -> i64 {
    let review_secs = review_id / 1000;
    let days_before_today = (timing.next_day_at.0 - 1 - review_secs).max(0) / 86_400;
    (timing.days_elapsed as i64 - days_before_today).max(0)
}

fn rwkv_empty_history_hash() -> [u8; 32] {
    Sha256::digest(RWKV_HISTORY_HASH_DOMAIN).into()
}

fn rwkv_history_hash_after_review(
    previous_hash: [u8; 32],
    review: &RwkvHistoricalFingerprintReview,
) -> [u8; 32] {
    let mut digest = Sha256::new();
    digest.update(RWKV_HISTORY_HASH_DOMAIN);
    digest.update(previous_hash);
    digest.update(rwkv_historical_review_record(review));
    digest.finalize().into()
}

fn rwkv_historical_review_record(review: &RwkvHistoricalFingerprintReview) -> Vec<u8> {
    let row = review.row;
    let mut out = Vec::with_capacity(192);
    rwkv_write_i64(&mut out, row.review_id);
    rwkv_write_i64(&mut out, row.card_id);
    rwkv_write_optional_i64(&mut out, Some(row.note_id));
    rwkv_write_optional_i64(&mut out, Some(row.deck_id));
    rwkv_write_optional_i64(&mut out, Some(review.stable_preset_id));
    out.push(0);
    rwkv_write_optional_i64(&mut out, Some(row.ease));
    rwkv_write_optional_i64(&mut out, Some(row.duration_millis));
    rwkv_write_optional_i64(
        &mut out,
        Some(if row.is_learning_start {
            0
        } else {
            row.review_kind + 1
        }),
    );
    let queue = match row.review_kind {
        0 => CardQueue::Learn as i8 as i64,
        2 => CardQueue::DayLearn as i8 as i64,
        _ => CardQueue::Review as i8 as i64,
    };
    rwkv_write_optional_i64(&mut out, Some(queue));
    rwkv_write_optional_i64(&mut out, None);
    rwkv_write_optional_i64(&mut out, Some(row.interval_days));
    rwkv_write_optional_i64(&mut out, Some(row.ease_factor));
    rwkv_write_optional_i64(&mut out, None);
    rwkv_write_optional_i64(&mut out, None);
    rwkv_write_optional_i64(&mut out, Some(review.day_offset));
    let (state_kind, normal_state_kind) = match row.review_kind {
        0 => (Some("normal"), Some("learning")),
        2 => (Some("normal"), Some("relearning")),
        3 => (Some("filtered"), None),
        _ => (Some("normal"), Some("review")),
    };
    rwkv_write_optional_string(&mut out, state_kind);
    rwkv_write_optional_string(&mut out, normal_state_kind);
    rwkv_write_optional_i64(&mut out, Some(review.elapsed_days));
    rwkv_write_optional_i64(&mut out, Some(review.elapsed_seconds));
    out
}

fn rwkv_write_i64(out: &mut Vec<u8>, value: i64) {
    out.extend_from_slice(&value.to_le_bytes());
}

fn rwkv_write_optional_i64(out: &mut Vec<u8>, value: Option<i64>) {
    match value {
        Some(value) => {
            out.push(1);
            rwkv_write_i64(out, value);
        }
        None => out.push(0),
    }
}

fn rwkv_write_optional_string(out: &mut Vec<u8>, value: Option<&str>) {
    match value {
        Some(value) => {
            out.push(1);
            let value = value.as_bytes();
            out.extend_from_slice(&(value.len() as u32).to_le_bytes());
            out.extend_from_slice(value);
        }
        None => out.push(0),
    }
}

fn rwkv_history_hash_hex(hash: [u8; 32]) -> String {
    use std::fmt::Write;

    hash.into_iter()
        .fold(String::with_capacity(64), |mut output, byte| {
            write!(output, "{byte:02x}").unwrap();
            output
        })
}

struct RwkvReviewInputRowOptions {
    include_suspended_review: bool,
    include_disabled_decks: bool,
    include_comparison_data: bool,
}

#[derive(Debug)]
struct RwkvReviewInputRowPartial {
    card: Card,
    current_deck_id: DeckId,
    state: RwkvReviewInputState,
    target_retention: f32,
    batch_size: u32,
    enforce_grade_order: bool,
}

#[derive(Debug)]
struct RwkvReviewInputState {
    state_kind: String,
    normal_state_kind: String,
    elapsed_days: Option<u32>,
    elapsed_seconds: Option<u32>,
    elapsed_since: Option<TimestampSecs>,
}

fn rwkv_fsrs_preset_id_to_string(id: FsrsPresetId) -> String {
    match id {
        FsrsPresetId::DeckConfig(id) => id.0.to_string(),
        FsrsPresetId::Addon(id) => id,
    }
}

fn valid_rwkv_target_retention(target_retention: f32) -> f32 {
    if target_retention.is_finite() && (0.0..=1.0).contains(&target_retention) {
        target_retention
    } else {
        0.9
    }
}

fn rwkv_enabled_deck_ids(
    decks_by_id: &HashMap<DeckId, Deck>,
    configs_by_id: &HashMap<DeckConfigId, DeckConfig>,
) -> HashSet<DeckId> {
    decks_by_id
        .iter()
        .filter_map(|(deck_id, deck)| {
            let config_id = deck.config_id()?;
            configs_by_id
                .get(&config_id)
                .is_some_and(rwkv_config_active)
                .then_some(*deck_id)
        })
        .collect()
}

pub(crate) fn rwkv_config_active(config: &DeckConfig) -> bool {
    config.inner.rwkv_review_enabled || config.inner.rwkv_review_instant_order_enabled
}

fn card_desired_retention(card: &Card) -> Option<f32> {
    card.desired_retention
        .filter(|dr| valid_card_desired_retention(*dr))
}

fn valid_card_desired_retention(desired_retention: f32) -> bool {
    desired_retention.is_finite() && desired_retention > 0.0 && desired_retention < 1.0
}

pub(crate) fn card_reviewed_today(card: &Card, timing: SchedTimingToday) -> bool {
    card.last_review_time
        .is_some_and(|last_review_time| timing.is_today(last_review_time))
}

fn rwkv_rescheduled_memory_state(card: &Card, s90: f32) -> FsrsMemoryState {
    let existing = card.memory_state;
    FsrsMemoryState {
        stability: s90,
        stability_internal: existing
            .map(|state| state.stability_internal)
            .filter(|stability| stability.is_finite() && *stability > 0.0)
            .unwrap_or(s90),
        stability_fast: existing
            .and_then(|state| state.stability_fast)
            .filter(|stability| stability.is_finite() && *stability > 0.0)
            .or(Some(s90)),
        difficulty: existing
            .map(|state| state.difficulty)
            .filter(|difficulty| difficulty.is_finite() && *difficulty > 0.0)
            .unwrap_or(5.0),
    }
}

fn rwkv_rescheduled_due_day(today: u32, elapsed_days: u32, interval_days: u32) -> i32 {
    ((today as i64) - (elapsed_days as i64) + (interval_days as i64)).clamp(0, i32::MAX as i64)
        as i32
}

#[cfg(test)]
mod test;
