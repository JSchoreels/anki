// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

mod burying;
mod gathering;
pub(crate) mod intersperser;
mod preview;
pub(crate) mod sized_chain;
mod sorting;

#[cfg(test)]
mod benchmark;
#[cfg(test)]
mod suspended_tests;

use std::collections::HashMap;
use std::collections::HashSet;
use std::collections::VecDeque;
use std::sync::Arc;

use intersperser::Intersperser;
use sized_chain::SizedChain;

use self::preview::PreviewTrace;
use super::BuryMode;
use super::CardQueues;
use super::Counts;
use super::DeferredRwkvReview;
use super::LearningQueueEntry;
use super::MainQueueEntry;
use super::MainQueueEntryKind;
use super::NewReviewMixProgress;
use crate::card::CardQueue;
use crate::card::FsrsMemoryState;
use crate::collection::RwkvReviewQueueScoreEntry;
use crate::deckconfig::NewCardGatherPriority;
use crate::deckconfig::NewCardSortOrder;
use crate::deckconfig::ReviewCardOrder;
use crate::deckconfig::ReviewMix;
use crate::deckconfig::SuspendedCardOrder;
use crate::decks::limits::LimitKind;
use crate::decks::limits::LimitTreeMap;
use crate::prelude::*;
use crate::scheduler::states::load_balancer::LoadBalancer;
use crate::scheduler::timing::SchedTimingToday;

/// Temporary holder for review cards that will be built into a queue.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct DueCard {
    pub id: CardId,
    pub note_id: NoteId,
    pub mtime: TimestampSecs,
    pub due: i32,
    pub current_deck_id: DeckId,
    pub original_deck_id: DeckId,
    pub kind: DueCardKind,
    pub reps: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum DueCardKind {
    Review,
    Learning,
}

/// Only the scheduling state needed to score and enqueue a due candidate.
#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) struct DueCardWithState {
    pub card: DueCard,
    pub queue: CardQueue,
    pub interval: u32,
    pub original_due: i32,
    pub memory_state: Option<FsrsMemoryState>,
    pub desired_retention: Option<f32>,
    pub last_review_time: Option<TimestampSecs>,
}

impl DueCardWithState {
    fn original_or_current_due(&self) -> i32 {
        if self.card.original_deck_id.0 > 0 {
            self.original_due
        } else {
            self.card.due
        }
    }
}

#[cfg(test)]
impl From<&Card> for DueCardWithState {
    fn from(card: &Card) -> Self {
        Self {
            card: DueCard {
                id: card.id,
                note_id: card.note_id,
                mtime: card.mtime,
                due: card.due,
                current_deck_id: card.deck_id,
                original_deck_id: card.original_deck_id,
                kind: if card.queue == CardQueue::Review {
                    DueCardKind::Review
                } else {
                    DueCardKind::Learning
                },
                reps: card.reps,
            },
            queue: card.queue,
            interval: card.interval,
            original_due: card.original_due,
            memory_state: card.memory_state,
            desired_retention: card.desired_retention,
            last_review_time: card.last_review_time,
        }
    }
}

/// Temporary holder for new cards that will be built into a queue.
#[derive(Debug, Default, Clone, Copy)]
pub(crate) struct NewCard {
    pub id: CardId,
    pub note_id: NoteId,
    pub mtime: TimestampSecs,
    pub current_deck_id: DeckId,
    pub original_deck_id: DeckId,
    pub template_index: u32,
    pub hash: u64,
    pub suspended: bool,
}

impl From<DueCard> for MainQueueEntry {
    fn from(c: DueCard) -> Self {
        MainQueueEntry {
            id: c.id,
            mtime: c.mtime,
            kind: match c.kind {
                DueCardKind::Review => MainQueueEntryKind::Review,
                DueCardKind::Learning => MainQueueEntryKind::InterdayLearning,
            },
        }
    }
}

impl From<NewCard> for MainQueueEntry {
    fn from(c: NewCard) -> Self {
        MainQueueEntry {
            id: c.id,
            mtime: c.mtime,
            kind: MainQueueEntryKind::New,
        }
    }
}

impl From<DueCard> for LearningQueueEntry {
    fn from(c: DueCard) -> Self {
        LearningQueueEntry {
            due: TimestampSecs(c.due as i64),
            id: c.id,
            mtime: c.mtime,
            reps: c.reps,
        }
    }
}

#[derive(Default, Clone, Debug)]
pub(super) struct QueueSortOptions {
    pub(super) new_order: NewCardSortOrder,
    pub(super) new_gather_priority: NewCardGatherPriority,
    pub(super) new_gather_field: String,
    pub(super) suspended_card_order: SuspendedCardOrder,
    pub(super) review_order: ReviewCardOrder,
    pub(super) day_learn_mix: ReviewMix,
    pub(super) intraday_learn_mix: ReviewMix,
    pub(super) new_review_mix: ReviewMix,
    pub(super) rwkv_review_enabled: bool,
    pub(super) rwkv_review_instant_order_enabled: bool,
    pub(super) rwkv_review_min_intervening_reviews: u32,
    pub(super) rwkv_review_min_elapsed_secs: u32,
    pub(super) rwkv_review_new_cards_ignore_minimum_reviews: bool,
}

#[derive(Debug)]
pub(super) struct QueueBuilder {
    pub(super) new: Vec<NewCard>,
    pub(super) review: Vec<DueCard>,
    pub(super) learning: Vec<DueCard>,
    pub(super) day_learning: Vec<DueCard>,
    pub(super) r_sorted_non_new: Vec<DueCard>,
    r_sorted_intraday_learning: Vec<DueCard>,
    pinned_card_id: Option<CardId>,
    deferred_rwkv_reviews: HashMap<CardId, DeferredRwkvReview>,
    /// Reviews queued only to reach the RWKV-Instant daily minimum.
    minimum_review_ids: HashSet<CardId>,
    new_review_mix_progress: NewReviewMixProgress,
    limits: LimitTreeMap,
    load_balancer: Option<LoadBalancer>,
    preview: Option<PreviewTrace>,
    context: Context,
}

/// Data container and helper for building queues.
#[derive(Debug, Clone)]
struct Context {
    timing: SchedTimingToday,
    config_map: HashMap<DeckConfigId, DeckConfig>,
    root_deck: Deck,
    sort_options: QueueSortOptions,
    seen_note_ids: HashMap<NoteId, BuryMode>,
    deck_map: HashMap<DeckId, Deck>,
    fsrs: bool,
    fsrs_short_term_with_steps: bool,
    rwkv_review_queue_scores: Option<Arc<HashMap<CardId, RwkvReviewQueueScoreEntry>>>,
    reviewed_today_card_ids: HashSet<CardId>,
    same_day_reviews_may_ignore_limit: bool,
}

impl QueueBuilder {
    pub(super) fn new(col: &mut Collection, deck_id: DeckId) -> Result<Self> {
        Self::with_options(col, deck_id, None)
    }

    fn with_options(
        col: &mut Collection,
        deck_id: DeckId,
        draft: Option<&crate::deckconfig::UpdateDeckConfigsRequest>,
    ) -> Result<Self> {
        let timing = col.timing_for_timestamp(TimestampSecs::now())?;
        let new_cards_ignore_review_limit = draft.map_or_else(
            || col.get_config_bool(BoolKey::NewCardsIgnoreReviewLimit),
            |d| d.new_cards_ignore_review_limit,
        );
        let apply_all_parent_limits = draft.map_or_else(
            || col.get_config_bool(BoolKey::ApplyAllParentLimits),
            |d| d.apply_all_parent_limits,
        );
        let mut config_map = col.storage.get_deck_config_map()?;
        let mut deck_map = col.storage.get_decks_map()?;
        let mut root_deck = deck_map.get(&deck_id).cloned().or_not_found(deck_id)?;
        let mut decks = col.storage.child_decks(&root_deck)?;
        decks.insert(0, root_deck.clone());
        if apply_all_parent_limits {
            for parent in col.storage.parent_decks(&root_deck)? {
                decks.insert(0, parent);
            }
        }
        if let Some(draft) = draft {
            preview::apply_draft(
                draft,
                &mut config_map,
                &root_deck,
                &mut deck_map,
                timing.days_elapsed,
            )?;
            for deck in std::iter::once(&mut root_deck).chain(&mut decks) {
                deck.clone_from(deck_map.get(&deck.id).or_not_found(deck.id)?);
            }
        }
        let mut limits = LimitTreeMap::build(
            &decks,
            &config_map,
            timing.days_elapsed,
            new_cards_ignore_review_limit,
            deck_id,
        );
        for (original_deck_id, count) in col.storage.filtered_review_counts_by_original_deck()? {
            limits.reserve_rwkv_reviews_if_present(original_deck_id, count);
        }
        let sort_options = sort_options(&root_deck, &config_map);
        let new_review_mix_progress = col
            .state
            .card_queues
            .as_ref()
            .map(|queues| queues.new_review_mix_progress)
            .or(col.state.pending_new_review_mix)
            .filter(|progress| {
                sort_options.uses_rwkv_review_order()
                    && progress.deck_id == deck_id
                    && progress.day == timing.days_elapsed
            })
            .unwrap_or(NewReviewMixProgress {
                deck_id,
                day: timing.days_elapsed,
                new_answered: 0,
                review_answered: 0,
            });
        let same_day_reviews_may_ignore_limit = config_map
            .values()
            .any(|config| config.inner.same_day_reviews_ignore_review_limit);
        let reviewed_today_card_ids = if same_day_reviews_may_ignore_limit {
            col.storage.card_ids_reviewed_between(
                timing.next_day_at.adding_secs(-86_400),
                timing.next_day_at,
            )?
        } else {
            HashSet::new()
        };
        let rwkv_review_queue_scores = if sort_options.uses_rwkv_retrievability_scores() {
            if let Some(scores) = col.rwkv_review_queue_scores(root_deck.id, timing.days_elapsed) {
                Some(scores)
            } else if let Some((score_deck_id, scores)) =
                col.rwkv_review_queue_scores_for_day(timing.days_elapsed)
            {
                col.storage
                    .get_deck(score_deck_id)?
                    .filter(|score_root| deck_is_within_scope(&root_deck, score_root))
                    .map(|_| scores)
            } else {
                None
            }
        } else {
            None
        };
        // A preview never assigns a new due date.
        let load_balancer = (draft.is_none() && col.get_config_bool(BoolKey::LoadBalancerEnabled))
            .then(|| {
                let did_to_dcid = deck_map
                    .values()
                    .filter_map(|deck| Some((deck.id, deck.config_id()?)))
                    .collect::<HashMap<_, _>>();
                LoadBalancer::new(
                    timing.days_elapsed,
                    did_to_dcid,
                    col.review_fuzz_config(),
                    col.timing_today()?.next_day_at,
                    &col.storage,
                )
            })
            .transpose()?;

        Ok(QueueBuilder {
            new: Vec::new(),
            review: Vec::new(),
            learning: Vec::new(),
            day_learning: Vec::new(),
            r_sorted_non_new: Vec::new(),
            r_sorted_intraday_learning: Vec::new(),
            pinned_card_id: None,
            deferred_rwkv_reviews: HashMap::new(),
            minimum_review_ids: HashSet::new(),
            new_review_mix_progress,
            limits,
            load_balancer,
            preview: draft.map(|_| PreviewTrace::default()),
            context: Context {
                timing,
                config_map,
                root_deck,
                sort_options,
                seen_note_ids: HashMap::new(),
                deck_map,
                fsrs: draft.map_or_else(|| col.get_config_bool(BoolKey::Fsrs), |d| d.fsrs),
                fsrs_short_term_with_steps: draft.map_or_else(
                    || col.get_config_bool(BoolKey::FsrsShortTermWithStepsEnabled),
                    |d| d.fsrs_short_term_with_steps_enabled,
                ),
                rwkv_review_queue_scores,
                reviewed_today_card_ids,
                same_day_reviews_may_ignore_limit,
            },
        })
    }

    fn pin_current_card(&mut self, card: &Card) -> Result<()> {
        require!(
            self.pinned_card_id.is_none(),
            "a queue can only preserve one current card"
        );

        let current_deck_id = card.deck_id;
        let original_deck_id = card.original_deck_id;
        let mut gather_queue = card.queue;
        if card.queue == CardQueue::Suspended
            && self
                .context
                .deck_map
                .get(&current_deck_id)
                .and_then(Deck::config_id)
                .and_then(|id| self.context.config_map.get(&id))
                .is_some_and(|c| c.inner.include_suspended_cards_in_learnable_pool)
        {
            gather_queue = CardQueue::New;
        }
        match gather_queue {
            CardQueue::New => {
                let card = NewCard {
                    id: card.id,
                    note_id: card.note_id,
                    mtime: card.mtime,
                    current_deck_id,
                    original_deck_id,
                    template_index: card.template_idx as u32,
                    hash: 0,
                    suspended: card.queue == CardQueue::Suspended,
                };
                require!(self.add_new_card(card), "current new card was buried");
                self.limits.reserve_new_card(current_deck_id)?;
            }
            CardQueue::Learn | CardQueue::PreviewRepeat => {
                let card = DueCard {
                    id: card.id,
                    note_id: card.note_id,
                    mtime: card.mtime,
                    due: card.due,
                    current_deck_id,
                    original_deck_id,
                    kind: DueCardKind::Learning,
                    reps: card.reps,
                };
                self.get_and_update_bury_mode_for_note(card.into());
                if self.context.non_news_sorted_by_retrievability()
                    && card.due <= self.context.timing.now.0 as i32
                {
                    self.push_retrievability_sorted_card(card, false);
                } else {
                    self.learning.push(card);
                }
            }
            CardQueue::Review | CardQueue::DayLearn => {
                let card = DueCard {
                    id: card.id,
                    note_id: card.note_id,
                    mtime: card.mtime,
                    due: card.due,
                    current_deck_id,
                    original_deck_id,
                    kind: if card.queue == CardQueue::Review {
                        DueCardKind::Review
                    } else {
                        DueCardKind::Learning
                    },
                    reps: card.reps,
                };
                if self.context.non_news_sorted_by_retrievability() {
                    require!(
                        self.add_due_card_for_retrievability_sort(card, true),
                        "current review card was buried"
                    );
                    self.push_retrievability_sorted_card(card, true);
                } else {
                    require!(self.add_due_card(card), "current review card was buried");
                }
                // Gathering exempts same-day reviews from the limit; the
                // preserved card must not take a slot from another review.
                if !self.card_ignores_review_limit(card) {
                    self.limits
                        .reserve_review(current_deck_id, original_deck_id)?;
                }
            }
            CardQueue::Suspended | CardQueue::SchedBuried | CardQueue::UserBuried => {
                invalid_input!("current card is not eligible for the review queue")
            }
        }

        self.pinned_card_id = Some(card.id);
        Ok(())
    }

    fn push_retrievability_sorted_card(&mut self, card: DueCard, interday_or_review: bool) {
        if !interday_or_review
            && self.context.sort_options.intraday_learn_mix != ReviewMix::MixWithReviews
        {
            self.r_sorted_intraday_learning.push(card);
        } else if interday_or_review
            && card.kind == DueCardKind::Learning
            && self.context.sort_options.day_learn_mix != ReviewMix::MixWithReviews
        {
            self.day_learning.push(card);
        } else {
            self.r_sorted_non_new.push(card);
        }
    }

    fn card_is_pinned(&self, card_id: CardId) -> bool {
        self.pinned_card_id == Some(card_id)
    }

    /// Reviews the selected deck's daily limit still allows beyond the queued
    /// cards, for RWKV-Instant queues. Filtered decks have no deck config, so
    /// their default sort options never use RWKV-Instant. The selected deck's
    /// limits are already capped by its parents when they apply. None when
    /// the daily review limit is effectively unlimited (>= 9999).
    fn rwkv_review_headroom(&self) -> Option<u32> {
        let deck_id = self.context.root_deck.id;
        if !self.context.uses_rwkv_review_order()
            || self.limits.review_limit_unlimited(deck_id).unwrap_or(true)
        {
            return None;
        }
        let remaining = self
            .limits
            .remaining_limit(deck_id, LimitKind::Review)
            .ok()?;
        // Gathering new cards only lowers the new limit, but answering them
        // will use review slots. A pinned new card has already reserved one.
        // When new cards ignore minimum reviews, gathering reserves a review
        // slot for every new card, so they are already subtracted.
        let new_cards_using_review_slots = if self.limits.new_cards_count_toward_review_limit()
            && !self.context.sort_options.new_cards_ignore_minimum_reviews()
        {
            self.new
                .iter()
                .filter(|card| !self.card_is_pinned(card.id))
                .count() as u32
        } else {
            0
        };
        Some(remaining.saturating_sub(new_cards_using_review_slots))
    }

    pub(super) fn build(mut self, learn_ahead_secs: i64) -> CardQueues {
        self.sort_new();
        let rwkv_review_headroom = self.rwkv_review_headroom();

        let rwkv_learning_repeat_guards = self
            .context
            .sort_options
            .uses_rwkv_review_order()
            .then_some(super::rwkv::RwkvLearningRepeatGuards {
                min_intervening_reviews: self
                    .context
                    .sort_options
                    .rwkv_review_min_intervening_reviews,
                min_elapsed_secs: self.context.sort_options.rwkv_review_min_elapsed_secs,
            });

        // intraday learning and total learn count
        let intraday_learning = sort_learning(self.learning);
        let now = TimestampSecs::now();
        let cutoff = now.adding_secs(learn_ahead_secs);
        let intraday_learning_count = intraday_learning.iter().filter(|e| e.due <= cutoff).count();
        let shared_r_sort = self.context.non_news_sorted_by_retrievability();
        let r_sorted_learning_count = self
            .r_sorted_non_new
            .iter()
            .filter(|card| matches!(card.kind, DueCardKind::Learning))
            .count();
        let r_sorted_review_count = self
            .r_sorted_non_new
            .iter()
            .filter(|card| matches!(card.kind, DueCardKind::Review))
            .count();
        let learn_count = if shared_r_sort {
            intraday_learning_count
                + r_sorted_learning_count
                + self.day_learning.len()
                + self.r_sorted_intraday_learning.len()
        } else {
            intraday_learning_count + self.day_learning.len()
        };

        let review_count = if shared_r_sort {
            r_sorted_review_count
        } else {
            self.review.len()
        };
        let new_count = self.new.len();

        // Reviews pulled only to reach the daily minimum follow the new cards
        // when new cards ignore the minimum.
        let (reviews, minimum_reviews): (Vec<_>, Vec<_>) =
            if self.context.sort_options.new_cards_ignore_minimum_reviews() {
                self.review
                    .into_iter()
                    .partition(|card| !self.minimum_review_ids.contains(&card.id))
            } else {
                (self.review, Vec::new())
            };

        // merge due non-new and new cards into main
        let with_interday_learn = if shared_r_sort {
            merge_day_learning(
                self.r_sorted_non_new,
                self.day_learning,
                self.context.sort_options.day_learn_mix,
            )
        } else {
            merge_day_learning(
                reviews,
                self.day_learning,
                self.context.sort_options.day_learn_mix,
            )
        };
        let intraday_iter = self
            .r_sorted_intraday_learning
            .into_iter()
            .map(MainQueueEntry::from);
        let main_iter = merge_new(
            with_interday_learn,
            self.new,
            self.context.sort_options.new_review_mix,
            self.new_review_mix_progress,
        );
        let main_iter: Box<dyn ExactSizeIterator<Item = MainQueueEntry>> = Box::new(
            SizedChain::new(main_iter, minimum_reviews.into_iter().map(Into::into)),
        );
        let main_iter: Box<dyn ExactSizeIterator<Item = MainQueueEntry>> =
            match self.context.sort_options.intraday_learn_mix {
                ReviewMix::BeforeReviews => Box::new(SizedChain::new(intraday_iter, main_iter)),
                ReviewMix::AfterReviews => Box::new(SizedChain::new(main_iter, intraday_iter)),
                ReviewMix::MixWithReviews => main_iter,
            };

        CardQueues {
            counts: Counts {
                new: new_count,
                review: review_count,
                learning: learn_count,
            },
            main: main_iter.collect(),
            intraday_learning,
            learn_ahead_secs,
            current_day: self.context.timing.days_elapsed,
            build_time: TimestampMillis::now(),
            load_balancer: self.load_balancer,
            fsrs_enabled: self.context.fsrs,
            fsrs_short_term_with_steps: self.context.fsrs_short_term_with_steps,
            current_learning_cutoff: now,
            shown_top_card: None,
            non_news_sorted_by_retrievability: shared_r_sort,
            new_cards_gathered_by_field: matches!(
                self.context.sort_options.new_gather_priority,
                NewCardGatherPriority::NoteFieldAscending
                    | NewCardGatherPriority::NoteFieldDescending
            ),
            deferred_rwkv_reviews: self.deferred_rwkv_reviews,
            rwkv_review_headroom,
            next_review_step_due: None,
            rwkv_learning_repeat_guards,
            blocked_rwkv_learning_cards: HashSet::new(),
            new_review_mix_progress: self.new_review_mix_progress,
        }
    }
}

fn deck_is_within_scope(deck: &Deck, scope_root: &Deck) -> bool {
    let mut deck_components = deck.name.components();
    scope_root
        .name
        .components()
        .all(|component| deck_components.next() == Some(component))
}

impl Context {
    fn non_news_sorted_by_retrievability(&self) -> bool {
        self.fsrs
            && !self.sort_options.uses_rwkv_review_order()
            && !self.sort_options.rwkv_review_enabled
            && matches!(
                self.sort_options.review_order,
                ReviewCardOrder::RetrievabilityAscending
                    | ReviewCardOrder::RetrievabilityDescending
                    | ReviewCardOrder::RelativeOverdueness
            )
    }

    fn uses_rwkv_review_order(&self) -> bool {
        self.rwkv_review_queue_scores.is_some() && self.sort_options.uses_rwkv_review_order()
    }
}

impl QueueSortOptions {
    fn uses_rwkv_review_order(&self) -> bool {
        self.rwkv_review_instant_order_enabled
    }

    /// New cards are gathered and shown before reviews pulled only to reach
    /// the daily minimum.
    fn new_cards_ignore_minimum_reviews(&self) -> bool {
        self.uses_rwkv_review_order() && self.rwkv_review_new_cards_ignore_minimum_reviews
    }

    fn uses_rwkv_retrievability_scores(&self) -> bool {
        self.uses_rwkv_review_order()
            || matches!(
                self.new_gather_priority,
                NewCardGatherPriority::AscendingRetrievability
                    | NewCardGatherPriority::DescendingRetrievability
            )
    }

    fn gather_review_order(&self) -> ReviewCardOrder {
        if (self.rwkv_review_enabled || self.rwkv_review_instant_order_enabled)
            && matches!(
                self.review_order,
                ReviewCardOrder::RetrievabilityAscending
                    | ReviewCardOrder::RetrievabilityDescending
            )
        {
            ReviewCardOrder::Day
        } else {
            self.review_order
        }
    }
}

fn sort_options(deck: &Deck, config_map: &HashMap<DeckConfigId, DeckConfig>) -> QueueSortOptions {
    deck.config_id()
        .and_then(|config_id| config_map.get(&config_id))
        .map(|config| QueueSortOptions {
            new_order: config.inner.new_card_sort_order(),
            new_gather_priority: config.inner.new_card_gather_priority(),
            new_gather_field: config.inner.new_card_gather_field.clone(),
            suspended_card_order: config.inner.suspended_card_order(),
            review_order: config.inner.review_order(),
            day_learn_mix: config.inner.interday_learning_mix(),
            intraday_learn_mix: config.intraday_learning_mix(),
            new_review_mix: config.inner.new_mix(),
            rwkv_review_enabled: config.inner.rwkv_review_enabled,
            rwkv_review_instant_order_enabled: config.inner.rwkv_review_instant_order_enabled,
            rwkv_review_min_intervening_reviews: config.inner.rwkv_review_min_intervening_reviews,
            rwkv_review_min_elapsed_secs: config.inner.rwkv_review_min_elapsed_secs,
            rwkv_review_new_cards_ignore_minimum_reviews: config
                .inner
                .rwkv_review_new_cards_ignore_minimum_reviews,
        })
        .unwrap_or_else(|| {
            // filtered decks do not space siblings
            QueueSortOptions {
                new_order: NewCardSortOrder::NoSort,
                ..Default::default()
            }
        })
}

fn merge_day_learning(
    reviews: Vec<DueCard>,
    day_learning: Vec<DueCard>,
    mode: ReviewMix,
) -> Box<dyn ExactSizeIterator<Item = MainQueueEntry>> {
    let day_learning_iter = day_learning.into_iter().map(Into::into);
    let reviews_iter = reviews.into_iter().map(Into::into);

    match mode {
        ReviewMix::AfterReviews => Box::new(SizedChain::new(reviews_iter, day_learning_iter)),
        ReviewMix::BeforeReviews => Box::new(SizedChain::new(day_learning_iter, reviews_iter)),
        ReviewMix::MixWithReviews => Box::new(Intersperser::new(reviews_iter, day_learning_iter)),
    }
}

fn merge_new(
    review_iter: impl ExactSizeIterator<Item = MainQueueEntry> + 'static,
    new: Vec<NewCard>,
    mode: ReviewMix,
    progress: NewReviewMixProgress,
) -> Box<dyn ExactSizeIterator<Item = MainQueueEntry>> {
    let new_iter = new.into_iter().map(Into::into);

    match mode {
        ReviewMix::BeforeReviews => Box::new(SizedChain::new(new_iter, review_iter)),
        ReviewMix::AfterReviews => Box::new(SizedChain::new(review_iter, new_iter)),
        ReviewMix::MixWithReviews => Box::new(Intersperser::with_progress(
            review_iter,
            new_iter,
            progress.review_answered,
            progress.new_answered,
        )),
    }
}

fn sort_learning(learning: Vec<DueCard>) -> VecDeque<LearningQueueEntry> {
    let mut entries: Vec<LearningQueueEntry> =
        learning.into_iter().map(LearningQueueEntry::from).collect();
    entries.sort_by(|a, b| a.cmp_by_reps_then_due(b));
    entries.into_iter().collect()
}

impl Collection {
    pub(crate) fn build_queues(&mut self, deck_id: DeckId) -> Result<CardQueues> {
        self.build_queues_with_current_card(deck_id, None)
    }

    pub(crate) fn build_queues_with_current_card(
        &mut self,
        deck_id: DeckId,
        current_card: Option<&Card>,
    ) -> Result<CardQueues> {
        let started = std::time::Instant::now();
        let mut queues = QueueBuilder::new(self, deck_id)?;
        self.storage
            .update_active_decks(&queues.context.root_deck)?;
        let current_card = current_card.filter(|card| {
            queues
                .context
                .deck_map
                .get(&card.deck_id)
                .is_some_and(|deck| deck_is_within_scope(deck, &queues.context.root_deck))
        });

        if let Some(card) = current_card {
            queues.pin_current_card(card)?;
        }
        let prepared = std::time::Instant::now();
        queues.gather_cards(self)?;
        let gathered = std::time::Instant::now();

        let next_review_step_due = self
            .storage
            .next_review_step_in_active_decks(queues.context.timing.now)?;
        let mut queues = queues.build(self.learn_ahead_secs() as i64);
        queues.next_review_step_due = next_review_step_due;
        if let Some(card) = current_card {
            queues.preserve_current_card(card.id)?;
        }

        tracing::debug!(
            prepared_ms = (prepared - started).as_secs_f64() * 1_000.0,
            gathered_ms = (gathered - prepared).as_secs_f64() * 1_000.0,
            finalized_ms = gathered.elapsed().as_secs_f64() * 1_000.0,
            "queue build profile"
        );

        Ok(queues)
    }
}

#[cfg(test)]
mod test;
