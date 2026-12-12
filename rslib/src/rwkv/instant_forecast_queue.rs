// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! Use the live queue's eligibility and deck-limit rules in Instant forecasts.

use std::collections::HashMap;
use std::collections::HashSet;
use std::io;

use anki_proto::deck_config::deck_config::config::ReviewCardOrder;

use crate::deckconfig::DeckConfig;
use crate::deckconfig::DeckConfigId;
use crate::decks::limits::LimitKind;
use crate::decks::limits::LimitTreeMap;
use crate::decks::Deck;
use crate::decks::DeckId;
use crate::scheduler::rwkv::rwkv_review_score_eligibility;
use crate::scheduler::rwkv::rwkv_review_score_eligibility_ignoring_retention;
use crate::scheduler::rwkv::RwkvReviewCandidateMetadata;
use crate::scheduler::rwkv::RwkvReviewScoreEligibility;

#[derive(Clone, Copy)]
pub(super) struct InstantCandidate {
    pub card_id: i64,
    pub deck_id: i64,
    pub score: f32,
    pub target: f32,
    pub instant_enabled: bool,
    pub due_day: i64,
    pub interval_days: i64,
    pub ease_factor: i64,
    pub reviewed_today: bool,
    pub elapsed_seconds: Option<u32>,
    pub intervening_reviews: Option<u32>,
    pub review_step_due: Option<bool>,
}

#[derive(Clone, Copy)]
pub(super) struct InstantReviewPolicy {
    pub study_deck_id: DeckId,
    /// The study preset's "New cards ignore minimum reviews" with Instant on:
    /// new cards are selected before minimum reviews, which are returned
    /// separately.
    pub new_cards_ignore_minimum_reviews: bool,
    pub min_intervening: u32,
    pub min_elapsed_seconds: u32,
    pub order: ReviewCardOrder,
    pub shuffle: i64,
    pub day: i64,
}

pub(super) struct InstantStudyCandidates {
    pub learning: Vec<usize>,
    /// Due reviews, plus minimum reviews unless new cards ignore the minimum.
    pub review: Vec<usize>,
    /// Reviews pulled only to reach the daily minimum when new cards ignore
    /// it, in review order; empty otherwise.
    pub minimum_review: Vec<usize>,
    pub new: Vec<usize>,
    pub precomputed_allowed: bool,
}

pub(super) fn instant_due(card: &InstantCandidate, policy: InstantReviewPolicy) -> bool {
    if !card.instant_enabled {
        return card.review_step_due.unwrap_or(card.due_day <= policy.day);
    }
    let metadata = RwkvReviewCandidateMetadata {
        target_retention: card.target,
        reviewed_today: card.reviewed_today,
        elapsed_secs_since_last_review: card.elapsed_seconds,
        current_deck_id: DeckId(card.deck_id),
        source_deck_id: DeckId(card.deck_id),
        review_step_due: card.review_step_due,
    };
    rwkv_review_score_eligibility(
        card.score,
        &metadata,
        policy.min_intervening,
        policy.min_elapsed_seconds,
        card.intervening_reviews,
        Some(card.target),
    ) == RwkvReviewScoreEligibility::Eligible
}

#[cfg(test)]
pub(super) fn instant_review_candidates(
    cards: &[InstantCandidate],
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
    today: u32,
    new_cards_ignore_review_limit: bool,
    policy: InstantReviewPolicy,
) -> io::Result<Vec<usize>> {
    if decks.is_empty() {
        return Err(invalid("Instant forecast has no study deck"));
    }
    let mut limits = LimitTreeMap::build(
        decks,
        configs,
        today,
        new_cards_ignore_review_limit,
        policy.study_deck_id,
    );
    select_reviews(cards, decks, configs, &mut limits, policy)
}

/// Build the queues in the same limit-reservation order as Anki: interday
/// learning, due reviews, minimum reviews, then new cards (new cards before
/// minimum reviews when new cards ignore the minimum). Returned indices refer
/// to each input.
#[allow(clippy::too_many_arguments)]
pub(super) fn instant_study_candidates(
    reviews: &[InstantCandidate],
    day_learning_cards: &[InstantCandidate],
    new_decks: &[i64],
    precomputed: Option<(i32, InstantCandidate)>,
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
    today: u32,
    new_cards_ignore_review_limit: bool,
    policy: InstantReviewPolicy,
) -> io::Result<InstantStudyCandidates> {
    if decks.is_empty() {
        return Err(invalid("Instant forecast has no study deck"));
    }
    let mut limits = LimitTreeMap::build(
        decks,
        configs,
        today,
        new_cards_ignore_review_limit,
        policy.study_deck_id,
    );
    // A precomputed card can remain ahead of the freshly ordered queue, but
    // the previous answer may have exhausted its deck's remaining limit.
    // Check before the queue reserves any slots for other candidates.
    let precomputed_allowed = if let Some((queue, card)) = precomputed {
        let deck = DeckId(card.deck_id);
        match queue {
            0 => !limits
                .limit_reached(deck, LimitKind::New)
                .map_err(map_error)?,
            1 => true,
            2 | 3 => {
                ignores_review_limit(&card, decks, configs)?
                    || !limits
                        .limit_reached(deck, LimitKind::Review)
                        .map_err(map_error)?
            }
            _ => false,
        }
    } else {
        false
    };
    let mut learning = Vec::new();
    for (index, card) in day_learning_cards.iter().enumerate() {
        let deck = DeckId(card.deck_id);
        let exempt = ignores_review_limit(card, decks, configs)?;
        if exempt
            || !limits
                .limit_reached(deck, LimitKind::Review)
                .map_err(map_error)?
        {
            learning.push(index);
            if !exempt {
                limits.reserve_review(deck, DeckId(0)).map_err(map_error)?;
            }
        }
    }
    let order = ReviewOrder::new(reviews, decks, policy);
    let (eligible, above_target) = classify_reviews(reviews, policy);
    let mut review = reserve_due_reviews(reviews, eligible, &order, decks, configs, &mut limits)?;
    let new;
    let mut minimum_review = Vec::new();
    if policy.new_cards_ignore_minimum_reviews {
        // Like the live queue: new cards take their share of the daily limits
        // before reviews pulled only to reach the minimum, and those minimum
        // reviews are returned separately so they can be queued last.
        new = select_new_cards(new_decks, &mut limits)?;
        minimum_review = pull_minimum_reviews(reviews, above_target, decks, configs, &mut limits)?;
        minimum_review.sort_by(|left, right| order.cmp(left, right));
    } else {
        let pulled = pull_minimum_reviews(reviews, above_target, decks, configs, &mut limits)?;
        if !pulled.is_empty() {
            review.extend(pulled);
            review.sort_by(|left, right| order.cmp(left, right));
        }
        new = select_new_cards(new_decks, &mut limits)?;
    }
    Ok(InstantStudyCandidates {
        learning,
        review,
        minimum_review,
        new,
        precomputed_allowed,
    })
}

fn select_new_cards(new_decks: &[i64], limits: &mut LimitTreeMap) -> io::Result<Vec<usize>> {
    let mut new = Vec::new();
    for (index, deck) in new_decks.iter().copied().enumerate() {
        // Once the root limit is exhausted no descendant can reserve a new
        // card, regardless of whether new cards share the review limit.
        if limits.root_limit_reached(LimitKind::New) {
            break;
        }
        let deck = DeckId(deck);
        if !limits
            .limit_reached(deck, LimitKind::New)
            .map_err(map_error)?
        {
            new.push(index);
            limits.reserve_new_card(deck).map_err(map_error)?;
        }
    }
    Ok(new)
}

/// Due and minimum reviews together, sorted in review order.
#[cfg(test)]
fn select_reviews(
    cards: &[InstantCandidate],
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
    limits: &mut LimitTreeMap,
    policy: InstantReviewPolicy,
) -> io::Result<Vec<usize>> {
    let order = ReviewOrder::new(cards, decks, policy);
    let (eligible, above_target) = classify_reviews(cards, policy);
    let mut selected = reserve_due_reviews(cards, eligible, &order, decks, configs, limits)?;
    selected.extend(pull_minimum_reviews(
        cards,
        above_target,
        decks,
        configs,
        limits,
    )?);
    selected.sort_by(|left, right| order.cmp(left, right));
    Ok(selected)
}

/// Splits reviews into those RWKV considers due and those only blocked by
/// their retention target (candidates for the daily minimum).
fn classify_reviews(
    cards: &[InstantCandidate],
    policy: InstantReviewPolicy,
) -> (Vec<usize>, Vec<usize>) {
    let mut eligible = Vec::new();
    let mut above_target = Vec::new();
    for (index, card) in cards.iter().enumerate() {
        if !card.instant_enabled {
            if card.review_step_due.unwrap_or(card.due_day <= policy.day) {
                eligible.push(index);
            }
            continue;
        }
        let metadata = RwkvReviewCandidateMetadata {
            target_retention: card.target,
            reviewed_today: card.reviewed_today,
            elapsed_secs_since_last_review: card.elapsed_seconds,
            current_deck_id: DeckId(card.deck_id),
            source_deck_id: DeckId(card.deck_id),
            review_step_due: card.review_step_due,
        };
        let allowed = rwkv_review_score_eligibility(
            card.score,
            &metadata,
            policy.min_intervening,
            policy.min_elapsed_seconds,
            card.intervening_reviews,
            Some(card.target),
        );
        if allowed == RwkvReviewScoreEligibility::Eligible {
            eligible.push(index);
        } else if rwkv_review_score_eligibility_ignoring_retention(
            card.score,
            &metadata,
            policy.min_intervening,
            policy.min_elapsed_seconds,
            card.intervening_reviews,
        ) == RwkvReviewScoreEligibility::Eligible
        {
            above_target.push(index);
        }
    }
    (eligible, above_target)
}

/// The configured review sort.
struct ReviewOrder<'a> {
    cards: &'a [InstantCandidate],
    deck_order: HashMap<i64, i64>,
    policy: InstantReviewPolicy,
}

impl<'a> ReviewOrder<'a> {
    fn new(cards: &'a [InstantCandidate], decks: &[Deck], policy: InstantReviewPolicy) -> Self {
        let deck_order = decks
            .iter()
            .enumerate()
            .map(|(index, deck)| (deck.id.0, index as i64))
            .collect();
        Self {
            cards,
            deck_order,
            policy,
        }
    }

    fn priority(&self, index: usize) -> (i64, i64, i64) {
        let card = &self.cards[index];
        let rank = self
            .deck_order
            .get(&card.deck_id)
            .copied()
            .unwrap_or(i64::MAX);
        match self.policy.order {
            ReviewCardOrder::DeckThenDay => (rank, card.due_day, card.card_id),
            ReviewCardOrder::DayThenDeck => (card.due_day, rank, card.card_id),
            _ => instant_review_priority(card, self.policy),
        }
    }

    fn cmp(&self, left: &usize, right: &usize) -> std::cmp::Ordering {
        let a = &self.cards[*left];
        let b = &self.cards[*right];
        let scores = match self.policy.order {
            ReviewCardOrder::RetrievabilityAscending => Some(a.score.total_cmp(&b.score)),
            ReviewCardOrder::RetrievabilityDescending => Some(b.score.total_cmp(&a.score)),
            ReviewCardOrder::RelativeOverdueness => {
                Some((a.score / a.target.max(0.0001)).total_cmp(&(b.score / b.target.max(0.0001))))
            }
            _ => None,
        };
        scores
            .map(|order| order.then_with(|| a.card_id.cmp(&b.card_id)))
            .unwrap_or_else(|| self.priority(*left).cmp(&self.priority(*right)))
    }
}

/// Reserves due reviews in review order; the result keeps that order.
fn reserve_due_reviews(
    cards: &[InstantCandidate],
    mut eligible: Vec<usize>,
    order: &ReviewOrder,
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
    limits: &mut LimitTreeMap,
) -> io::Result<Vec<usize>> {
    eligible.sort_by(|left, right| order.cmp(left, right));
    let mut selected = Vec::new();
    for index in eligible {
        let card = &cards[index];
        let exempt = ignores_review_limit(card, decks, configs)?;
        if exempt
            || !limits
                .limit_reached(DeckId(card.deck_id), LimitKind::Review)
                .map_err(map_error)?
        {
            selected.push(index);
            if !exempt {
                limits
                    .reserve_review(DeckId(card.deck_id), DeckId(0))
                    .map_err(map_error)?;
            }
        }
    }
    Ok(selected)
}

/// Pulls the lowest-recall above-target reviews into the remaining review
/// capacity until each deck's daily minimum is met, in pull order.
fn pull_minimum_reviews(
    cards: &[InstantCandidate],
    mut above_target: Vec<usize>,
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
    limits: &mut LimitTreeMap,
) -> io::Result<Vec<usize>> {
    let mut selected = Vec::new();
    if !limits.any_rwkv_review_minimum_remaining() || limits.root_limit_reached(LimitKind::Review) {
        return Ok(selected);
    }
    above_target.sort_by(|left, right| {
        cards[*left]
            .score
            .total_cmp(&cards[*right].score)
            .then_with(|| cards[*left].card_id.cmp(&cards[*right].card_id))
    });
    let mut pulled = HashSet::new();
    for depth in limits.rwkv_review_minimum_depths() {
        for &index in &above_target {
            let card = &cards[index];
            let deck = DeckId(card.deck_id);
            if !pulled.contains(&index)
                && !ignores_review_limit(card, decks, configs)?
                && limits
                    .rwkv_review_minimum_remaining_at_depth(deck, depth)
                    .map_err(map_error)?
                && !limits
                    .limit_reached(deck, LimitKind::Review)
                    .map_err(map_error)?
            {
                selected.push(index);
                pulled.insert(index);
                limits.reserve_review(deck, DeckId(0)).map_err(map_error)?;
            }
        }
    }
    Ok(selected)
}

pub(super) fn ignores_review_limit(
    card: &InstantCandidate,
    decks: &[Deck],
    configs: &HashMap<DeckConfigId, DeckConfig>,
) -> io::Result<bool> {
    let deck = decks
        .iter()
        .find(|deck| deck.id.0 == card.deck_id)
        .ok_or_else(|| invalid("Instant forecast card is outside the study deck"))?;
    Ok(card.reviewed_today
        && deck
            .config_id()
            .and_then(|id| configs.get(&id))
            .is_some_and(|config| config.inner.same_day_reviews_ignore_review_limit))
}

pub(super) fn instant_review_priority(
    card: &InstantCandidate,
    policy: InstantReviewPolicy,
) -> (i64, i64, i64) {
    let score = (card.score * 1_000_000.0).round() as i64;
    let relative = (card.score / card.target.max(0.0001) * 1_000_000.0).round() as i64;
    let (primary, secondary) = match policy.order {
        ReviewCardOrder::RetrievabilityAscending => (score, card.due_day),
        ReviewCardOrder::RetrievabilityDescending => (-score, card.due_day),
        ReviewCardOrder::RelativeOverdueness => (relative, card.due_day),
        ReviewCardOrder::IntervalsAscending => (card.interval_days, card.due_day),
        ReviewCardOrder::IntervalsDescending => (-card.interval_days, card.due_day),
        ReviewCardOrder::EaseAscending => (card.ease_factor, card.due_day),
        ReviewCardOrder::EaseDescending => (-card.ease_factor, card.due_day),
        ReviewCardOrder::Added => (card.card_id, 0),
        ReviewCardOrder::ReverseAdded => (-card.card_id, 0),
        ReviewCardOrder::DeckThenDay => (card.deck_id, card.due_day),
        ReviewCardOrder::DayThenDeck => (card.due_day, card.deck_id),
        ReviewCardOrder::Random => (
            (super::simulation_unit_hash(card.card_id, policy.shuffle, 0) * i64::MAX as f64) as i64,
            0,
        ),
        ReviewCardOrder::Day => (card.due_day, 0),
    };
    (primary, secondary, card.card_id)
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}

fn map_error(error: impl std::fmt::Display) -> io::Error {
    invalid(&error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::decks::NativeDeckName;

    fn card(card_id: i64, deck_id: i64, score: f32) -> InstantCandidate {
        InstantCandidate {
            card_id,
            deck_id,
            score,
            target: 0.9,
            instant_enabled: true,
            due_day: 0,
            interval_days: 10,
            ease_factor: 2500,
            reviewed_today: false,
            elapsed_seconds: Some(86_400),
            intervening_reviews: Some(10),
            review_step_due: None,
        }
    }

    fn deck(id: i64, name: &str, config: i64) -> Deck {
        let mut deck = Deck::new_normal();
        deck.id = DeckId(id);
        deck.name = NativeDeckName::from_human_name(name);
        deck.normal_mut().unwrap().config_id = config;
        deck
    }

    fn config(id: i64, minimum: u32, maximum: u32) -> DeckConfig {
        let mut config = DeckConfig {
            id: DeckConfigId(id),
            ..Default::default()
        };
        config.inner.rwkv_review_instant_order_enabled = true;
        config.inner.rwkv_review_minimum_reviews_per_day = minimum;
        config.inner.reviews_per_day = maximum;
        config
    }

    fn policy() -> InstantReviewPolicy {
        InstantReviewPolicy {
            study_deck_id: DeckId(1),
            new_cards_ignore_minimum_reviews: false,
            min_intervening: 5,
            min_elapsed_seconds: 30,
            order: ReviewCardOrder::RetrievabilityAscending,
            shuffle: 0,
            day: 0,
        }
    }

    #[test]
    fn minimum_pulls_only_lowest_above_target_cards() {
        let decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 2, 20))]);
        let cards = [card(1, 1, 0.70), card(2, 1, 0.96), card(3, 1, 0.93)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0, 2]
        );
    }

    #[test]
    fn minimum_uses_selected_deck_across_subdecks() {
        let mut decks = [
            deck(1, "Parent", 1),
            deck(2, "Parent::Lower", 2),
            deck(3, "Parent::Higher", 3),
        ];
        let configs = HashMap::from([
            (DeckConfigId(1), config(1, 2, 20)),
            (DeckConfigId(2), config(2, 1, 20)),
            (DeckConfigId(3), config(3, 1, 20)),
        ]);
        let cards = [card(1, 2, 0.92), card(2, 2, 0.93), card(3, 3, 0.99)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0, 1]
        );
        decks[0].set_rwkv_respect_subdeck_minimums(true).unwrap();
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0, 2]
        );
    }

    #[test]
    fn minimum_uses_deck_overrides_for_subdecks_sharing_a_preset() {
        let mut decks = [
            deck(1, "Parent", 1),
            deck(2, "Parent::Lower", 1),
            deck(3, "Parent::Higher", 1),
        ];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 1, 20))]);
        decks[0].set_rwkv_respect_subdeck_minimums(true).unwrap();
        decks[1].set_rwkv_review_minimum(Some(0)).unwrap();
        decks[2].set_rwkv_review_minimum(Some(2)).unwrap();
        let cards = [card(1, 2, 0.92), card(2, 3, 0.95), card(3, 3, 0.98)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![1, 2]
        );
    }

    #[test]
    fn today_only_minimum_expires_to_the_deck_or_preset_minimum() {
        use crate::decks::NormalDeckDayLimit;

        let mut decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 1, 20))]);
        let cards = [card(1, 1, 0.93), card(2, 1, 0.96)];
        decks[0]
            .set_rwkv_review_minimum_today(Some(NormalDeckDayLimit { today: 5, limit: 0 }))
            .unwrap();
        for (deck_override, next_day) in [(Some(2), vec![0, 1]), (None, vec![0])] {
            decks[0].set_rwkv_review_minimum(deck_override).unwrap();
            let reviews = |today| {
                instant_review_candidates(&cards, &decks, &configs, today, true, policy()).unwrap()
            };
            assert!(reviews(5).is_empty());
            assert_eq!(reviews(6), next_day);
        }
    }

    #[test]
    fn minimum_ignores_ancestor_when_studying_child() {
        let decks = [deck(1, "Parent", 1), deck(2, "Parent::Child", 2)];
        let mut policy = policy();
        policy.study_deck_id = DeckId(2);
        let cards = [card(1, 2, 0.92), card(2, 2, 0.95)];
        let configs = HashMap::from([
            (DeckConfigId(1), config(1, 5, 20)),
            (DeckConfigId(2), config(2, 1, 20)),
        ]);
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy).unwrap(),
            vec![0]
        );
    }

    #[test]
    fn minimum_uses_lowest_recall_with_relative_overdueness() {
        let decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 1, 20))]);
        let mut lower = card(1, 1, 0.80);
        lower.target = 0.75;
        let mut higher = card(2, 1, 0.90);
        higher.target = 0.89;
        let mut policy = policy();
        policy.order = ReviewCardOrder::RelativeOverdueness;
        assert_eq!(
            instant_review_candidates(&[lower, higher], &decks, &configs, 0, true, policy).unwrap(),
            vec![0]
        );
    }

    #[test]
    fn parent_maximum_caps_child_decks() {
        let decks = [deck(1, "Parent", 1), deck(2, "Parent::Child", 2)];
        let configs = HashMap::from([
            (DeckConfigId(1), config(1, 0, 1)),
            (DeckConfigId(2), config(2, 2, 20)),
        ]);
        let cards = [card(1, 2, 0.7), card(2, 2, 0.8)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0]
        );
    }

    #[test]
    fn exhausted_parent_maximum_cannot_pull_above_target_for_child_minimum() {
        let decks = [deck(1, "Parent", 1), deck(2, "Parent::Child", 2)];
        let configs = HashMap::from([
            (DeckConfigId(1), config(1, 1, 1)),
            (DeckConfigId(2), config(2, 2, 20)),
        ]);
        let cards = [card(1, 2, 0.7), card(2, 2, 0.95)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0]
        );
    }

    #[test]
    fn minimum_respects_spacing_and_allows_same_day_reviews() {
        let decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 2, 20))]);
        let mut recent = card(2, 1, 0.91);
        recent.elapsed_seconds = Some(10);
        let mut repeated = card(3, 1, 0.92);
        repeated.reviewed_today = true;
        let cards = [card(1, 1, 0.7), recent, repeated, card(4, 1, 0.95)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0, 2]
        );
    }

    #[test]
    fn maximum_still_allows_an_exempt_same_day_review() {
        let mut root = deck(1, "Parent", 1);
        root.common.review_studied = 1;
        let mut cfg = config(1, 0, 1);
        cfg.inner.same_day_reviews_ignore_review_limit = true;
        let configs = HashMap::from([(DeckConfigId(1), cfg)]);
        let mut repeated = card(2, 1, 0.7);
        repeated.reviewed_today = true;
        let policy = policy();
        assert_eq!(
            instant_review_candidates(
                &[card(1, 1, 0.5), repeated],
                &[root],
                &configs,
                0,
                true,
                policy
            )
            .unwrap(),
            vec![1]
        );
    }

    #[test]
    fn new_cards_respect_the_ignore_review_limit_toggle() {
        let decks = [deck(1, "Parent", 1)];
        let mut preset = config(1, 0, 1);
        preset.inner.new_per_day = 1;
        let configs = HashMap::from([(DeckConfigId(1), preset)]);
        let reviews = [card(1, 1, 0.7)];
        let shared = instant_study_candidates(
            &reviews,
            &[],
            &[1],
            None,
            &decks,
            &configs,
            0,
            false,
            policy(),
        )
        .unwrap();
        let separate = instant_study_candidates(
            &reviews,
            &[],
            &[1],
            None,
            &decks,
            &configs,
            0,
            true,
            policy(),
        )
        .unwrap();
        assert_eq!(shared.review, vec![0]);
        assert!(shared.new.is_empty());
        assert_eq!(separate.review, vec![0]);
        assert_eq!(separate.new, vec![0]);
    }

    #[test]
    fn new_card_reservations_stop_at_parent_limit() {
        let decks = [deck(1, "Parent", 1), deck(2, "Parent::Child", 2)];
        let mut parent = config(1, 0, 20);
        parent.inner.new_per_day = 1;
        let mut child = config(2, 0, 20);
        child.inner.new_per_day = 20;
        let configs = HashMap::from([(DeckConfigId(1), parent), (DeckConfigId(2), child)]);
        for ignore_review_limit in [false, true] {
            let result = instant_study_candidates(
                &[],
                &[],
                &[2, 2, 2],
                None,
                &decks,
                &configs,
                0,
                ignore_review_limit,
                policy(),
            )
            .unwrap();
            assert_eq!(result.new, vec![0]);
        }
    }

    #[test]
    fn interday_learning_reserves_review_capacity() {
        let decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 0, 1))]);
        let result = instant_study_candidates(
            &[card(1, 1, 0.5)],
            &[card(2, 1, 0.9)],
            &[],
            None,
            &decks,
            &configs,
            0,
            true,
            policy(),
        )
        .unwrap();
        assert_eq!(result.learning, vec![0]);
        assert!(result.review.is_empty());
    }

    #[test]
    fn precomputed_review_respects_the_deck_override_and_remaining_capacity() {
        let mut root = deck(1, "Study", 1);
        root.normal_mut().unwrap().review_limit = Some(100);
        root.common.review_studied = 99;
        let configs = HashMap::from([(DeckConfigId(1), config(1, 0, 200))]);
        let precomputed = card(2, 1, 0.8);
        // Only one slot remains, and the newly sorted queue would reserve it
        // for a different card. The precomputed card can still use that slot.
        let reviews = [card(1, 1, 0.7), precomputed];
        let result = instant_study_candidates(
            &reviews,
            &[],
            &[],
            Some((2, precomputed)),
            &[root.clone()],
            &configs,
            0,
            false,
            policy(),
        )
        .unwrap();
        assert_eq!(result.review, vec![0]);
        assert!(result.precomputed_allowed);

        root.common.review_studied = 100;
        let result = instant_study_candidates(
            &reviews,
            &[],
            &[],
            Some((2, precomputed)),
            &[root],
            &configs,
            0,
            false,
            policy(),
        )
        .unwrap();
        assert!(result.review.is_empty());
        assert!(!result.precomputed_allowed);
    }

    #[test]
    fn precomputed_review_respects_an_exhausted_parent_limit() {
        let mut parent = deck(1, "Parent", 1);
        parent.common.review_studied = 1;
        let decks = [parent, deck(2, "Parent::Child", 2)];
        let configs = HashMap::from([
            (DeckConfigId(1), config(1, 0, 1)),
            (DeckConfigId(2), config(2, 0, 20)),
        ]);
        let result = instant_study_candidates(
            &[],
            &[],
            &[],
            Some((2, card(1, 2, 0.7))),
            &decks,
            &configs,
            0,
            false,
            policy(),
        )
        .unwrap();
        assert!(!result.precomputed_allowed);
    }

    #[test]
    fn precomputed_new_card_respects_both_daily_limits() {
        let mut root = deck(1, "Study", 1);
        root.common.review_studied = 1;
        let mut preset = config(1, 0, 1);
        preset.inner.new_per_day = 1;
        let configs = HashMap::from([(DeckConfigId(1), preset)]);
        let check = |deck: Deck, ignore_review_limit| {
            instant_study_candidates(
                &[],
                &[],
                &[],
                Some((0, card(1, 1, 0.7))),
                &[deck],
                &configs,
                0,
                ignore_review_limit,
                policy(),
            )
            .unwrap()
            .precomputed_allowed
        };
        assert!(!check(root.clone(), false));
        assert!(check(root.clone(), true));
        root.common.new_studied = 1;
        assert!(!check(root, true));
    }

    #[test]
    fn precomputed_learning_and_exempt_same_day_review_can_exceed_review_limit() {
        let mut root = deck(1, "Study", 1);
        root.common.review_studied = 1;
        let mut preset = config(1, 0, 1);
        preset.inner.same_day_reviews_ignore_review_limit = true;
        let configs = HashMap::from([(DeckConfigId(1), preset)]);
        let mut repeated = card(1, 1, 0.7);
        repeated.reviewed_today = true;
        let check = |queue, candidate| {
            instant_study_candidates(
                &[],
                &[],
                &[],
                Some((queue, candidate)),
                &[root.clone()],
                &configs,
                0,
                false,
                policy(),
            )
            .unwrap()
            .precomputed_allowed
        };
        assert!(check(1, card(2, 1, 0.7)));
        assert!(!check(3, card(3, 1, 0.7)));
        assert!(check(2, repeated));
    }

    fn study(
        reviews: &[InstantCandidate],
        new_decks: &[i64],
        configs: &HashMap<DeckConfigId, DeckConfig>,
        new_cards_ignore_review_limit: bool,
        policy: InstantReviewPolicy,
    ) -> InstantStudyCandidates {
        instant_study_candidates(
            reviews,
            &[],
            new_decks,
            None,
            &[deck(1, "Parent", 1)],
            configs,
            0,
            new_cards_ignore_review_limit,
            policy,
        )
        .unwrap()
    }

    #[test]
    fn new_cards_take_review_capacity_before_minimum_when_they_ignore_it() {
        // Maximum = minimum = 4, and new cards count toward the review limit.
        let mut preset = config(1, 4, 4);
        preset.inner.new_per_day = 3;
        let configs = HashMap::from([(DeckConfigId(1), preset)]);
        let reviews = [
            card(1, 1, 0.70),
            card(2, 1, 0.91),
            card(3, 1, 0.92),
            card(4, 1, 0.93),
            card(5, 1, 0.94),
        ];
        let mut ignore = policy();
        ignore.new_cards_ignore_minimum_reviews = true;

        // Off: the minimum fills the review limit, leaving nothing for new
        // cards.
        let off = study(&reviews, &[1, 1], &configs, false, policy());
        assert_eq!(off.review, vec![0, 1, 2, 3]);
        assert!(off.minimum_review.is_empty());
        assert!(off.new.is_empty());

        // On: new cards take their share first; the minimum fills only the
        // one slot left.
        let on = study(&reviews, &[1, 1], &configs, false, ignore);
        assert_eq!(on.review, vec![0]);
        assert_eq!(on.new, vec![0, 1]);
        assert_eq!(on.minimum_review, vec![1]);

        // With three new cards no capacity remains for the minimum.
        let on = study(&reviews, &[1, 1, 1], &configs, false, ignore);
        assert_eq!(on.review, vec![0]);
        assert_eq!(on.new, vec![0, 1, 2]);
        assert!(on.minimum_review.is_empty());
    }

    #[test]
    fn minimum_reviews_are_returned_separately_when_new_cards_ignore_it() {
        let mut preset = config(1, 4, 20);
        preset.inner.new_per_day = 3;
        let configs = HashMap::from([(DeckConfigId(1), preset)]);
        let reviews = [
            card(1, 1, 0.70),
            card(2, 1, 0.95),
            card(3, 1, 0.50),
            card(4, 1, 0.93),
            card(5, 1, 0.92),
        ];
        for order in [
            ReviewCardOrder::RetrievabilityAscending,
            ReviewCardOrder::RetrievabilityDescending,
            ReviewCardOrder::Day,
        ] {
            for new_cards_ignore_review_limit in [false, true] {
                let mut off_policy = policy();
                off_policy.order = order;
                let mut on_policy = off_policy;
                on_policy.new_cards_ignore_minimum_reviews = true;
                let off = study(
                    &reviews,
                    &[1, 1, 1],
                    &configs,
                    new_cards_ignore_review_limit,
                    off_policy,
                );
                let on = study(
                    &reviews,
                    &[1, 1, 1],
                    &configs,
                    new_cards_ignore_review_limit,
                    on_policy,
                );
                let order = ReviewOrder::new(&reviews, &[deck(1, "Parent", 1)], off_policy);
                let mut due = vec![0, 2];
                due.sort_by(|a, b| order.cmp(a, b));
                // The two lowest above-target cards fill the minimum; new
                // cards never count toward it.
                let mut minimum = vec![3, 4];
                minimum.sort_by(|a, b| order.cmp(a, b));
                assert_eq!(on.review, due);
                assert_eq!(on.minimum_review, minimum);
                assert_eq!(on.new, vec![0, 1, 2]);
                assert_eq!(off.new, on.new);
                assert!(off.minimum_review.is_empty());
                let mut combined = due.clone();
                combined.extend(&minimum);
                combined.sort_by(|a, b| order.cmp(a, b));
                assert_eq!(off.review, combined);
            }
        }
    }

    #[test]
    fn normal_decks_use_due_dates_instead_of_instant_thresholds() {
        let decks = [deck(1, "Parent", 1)];
        let configs = HashMap::from([(DeckConfigId(1), config(1, 0, 10))]);
        let mut future = card(1, 1, 0.1);
        future.instant_enabled = false;
        future.due_day = 5;
        assert!(
            instant_review_candidates(&[future], &decks, &configs, 0, true, policy())
                .unwrap()
                .is_empty()
        );
        let mut later = policy();
        later.day = 5;
        assert_eq!(
            instant_review_candidates(&[future], &decks, &configs, 5, true, later).unwrap(),
            vec![0]
        );
    }

    #[test]
    fn searches_across_separate_decks_keep_independent_maximums() {
        use prost::Message;
        let deck_bytes = [deck(1, "Alpha", 1), deck(2, "Beta", 2)]
            .into_iter()
            .map(|deck| anki_proto::decks::Deck::from(deck).encode_to_vec())
            .collect();
        let config_bytes = [config(1, 0, 1), config(2, 0, 1)]
            .into_iter()
            .map(|config| anki_proto::deck_config::DeckConfig::from(config).encode_to_vec())
            .collect();
        let (decks, configs) =
            crate::rwkv::decode_instant_forecast_decks(deck_bytes, config_bytes).unwrap();
        let configs = configs
            .into_iter()
            .map(|config| (config.id, config))
            .collect();
        let cards = [card(1, 1, 0.5), card(2, 2, 0.6)];
        assert_eq!(
            instant_review_candidates(&cards, &decks, &configs, 0, true, policy()).unwrap(),
            vec![0, 1]
        );
    }
}
