// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::BTreeSet;
use std::collections::HashMap;
use std::collections::HashSet;

use anki_proto::deck_config::preview_study_session_request::Source;
use anki_proto::deck_config::study_session_preview::Card as PreviewCard;
use anki_proto::deck_config::study_session_preview::DailyLimit;
use anki_proto::deck_config::study_session_preview::Kind;
use anki_proto::deck_config::study_session_preview::Reason;
use anki_proto::deck_config::PreviewStudySessionRequest;
use anki_proto::deck_config::StudySessionPreview;
use anki_proto::deck_config::UpdateDeckConfigsMode;
use fsrs::ModelVersion;
use fsrs::FSRS;

use super::deck_is_within_scope;
use super::QueueBuilder;
use crate::card::CardQueue;
use crate::card::CardType;
use crate::cloze::strip_clozes;
use crate::collection::CollectionBuilder;
use crate::collection::RwkvReviewQueueScoreEntry;
use crate::deckconfig::update_deck_limits;
use crate::deckconfig::UpdateDeckConfigsRequest;
use crate::decks::limits::LimitKind;
use crate::notetype::NoteField;
use crate::prelude::*;
use crate::scheduler::fsrs::current_card_retrievability;
use crate::scheduler::fsrs::legacy_fsrs_params;
use crate::scheduler::queue::QueueEntryKind;
use crate::scheduler::timing::SchedTimingToday;
use crate::text::strip_html;

#[derive(Debug, Default)]
pub(super) struct PreviewTrace {
    pub(super) minimum_review_ids: HashSet<CardId>,
    pub(super) new_limit_card: Option<(CardId, LimitKind)>,
    pub(super) review_limit_card: Option<CardId>,
    pub(super) sibling: Option<CardId>,
}

pub(super) fn apply_draft(
    draft: &UpdateDeckConfigsRequest,
    configs: &mut HashMap<DeckConfigId, DeckConfig>,
    root: &Deck,
    decks: &mut HashMap<DeckId, Deck>,
    today: u32,
) -> Result<()> {
    let selected = draft
        .configs
        .last()
        .or_invalid("missing selected preset")?
        .id;
    configs.extend(
        draft
            .configs
            .iter()
            .map(|config| (config.id, config.clone())),
    );
    for id in &draft.removed_config_ids {
        configs.remove(id);
    }
    for deck in decks.values_mut() {
        let Some(id) = deck.config_id() else { continue };
        let in_scope = deck_is_within_scope(deck, root);
        let selected_deck = deck.id == root.id
            || (in_scope && draft.mode == UpdateDeckConfigsMode::ApplyToChildren);
        if selected_deck || draft.removed_config_ids.contains(&id) {
            deck.normal_mut()?.config_id = selected.0;
            update_deck_limits(deck, &draft.limits, today, selected_deck)?;
        }
        if deck.id == root.id
            || (in_scope && draft.limits.rwkv_apply_respect_subdeck_minimums_to_children)
        {
            if let Some(respect) = draft.limits.rwkv_respect_subdeck_minimums {
                deck.set_rwkv_respect_subdeck_minimums(respect)?;
            }
        }
    }
    Ok(())
}

impl Collection {
    pub(crate) fn study_session_preview(
        &mut self,
        request: PreviewStudySessionRequest,
    ) -> Result<StudySessionPreview> {
        let source = request.source();
        let mut draft: UpdateDeckConfigsRequest =
            request.options.or_invalid("missing deck options")?.into();
        if source != Source::Deck {
            let field = &draft
                .configs
                .last()
                .or_invalid("missing selected preset")?
                .inner
                .new_card_gather_field;
            let mut example = example_collection(source, field)?;
            draft.target_deck_id = DeckId(1);
            return example.preview_current_queue(&draft);
        }
        // The queue builder uses a temporary active_decks table. Restore its
        // previous contents even when previewing another deck or gathering fails.
        self.storage.begin_rust_trx()?;
        let result = self.preview_current_queue(&draft);
        self.storage.rollback_rust_trx()?;
        self.storage.commit_rust_trx()?;
        result
    }

    fn preview_current_queue(
        &mut self,
        draft: &UpdateDeckConfigsRequest,
    ) -> Result<StudySessionPreview> {
        let mut builder = QueueBuilder::with_options(self, draft.target_deck_id, Some(draft))?;
        self.storage
            .update_active_decks(&builder.context.root_deck)?;
        builder.gather_cards(self)?;
        let trace = builder.preview.take().unwrap_or_default();
        let timing = builder.context.timing;
        let field = builder.context.sort_options.new_gather_field.clone();
        let scores = builder.context.rwkv_review_queue_scores.clone();
        let fsrs = builder.context.fsrs;
        let ranks: HashMap<_, _> = builder
            .new
            .iter()
            .enumerate()
            .map(|(i, card)| (card.id, i as u32 + 1))
            .collect();
        let queues = builder.build(self.learn_ahead_secs() as i64);
        let entries: Vec<_> = queues.iter().collect();
        let mut preview = StudySessionPreview {
            total: entries.len() as u32,
            has_rwkv_scores: scores.is_some(),
            ..Default::default()
        };
        for entry in &entries {
            match entry.kind() {
                QueueEntryKind::New => preview.new_count += 1,
                QueueEntryKind::Review => preview.review_count += 1,
                QueueEntryKind::Learning => preview.learning_count += 1,
            }
        }
        // Return a bounded sample, retaining actual positions for gaps.
        let mut indices: BTreeSet<_> = (0..entries.len().min(12)).collect();
        indices.extend(entries.len().checked_sub(1));
        for kind in [
            QueueEntryKind::New,
            QueueEntryKind::Review,
            QueueEntryKind::Learning,
        ] {
            indices.extend(entries.iter().position(|entry| entry.kind() == kind));
            indices.extend(entries.iter().rposition(|entry| entry.kind() == kind));
        }
        preview.cards.reserve(indices.len() + 1);
        let mut sampled = Vec::with_capacity(indices.len() + 1);
        for i in indices {
            let id = entries[i].card_id();
            let reason = if trace.minimum_review_ids.contains(&id) {
                Reason::Minimum
            } else {
                Reason::Scheduled
            };
            let (mut shown, card) = self.describe_preview_card(id, timing, &field, reason)?;
            shown.position = i as u32 + 1;
            shown.gather_position = ranks.get(&id).copied().unwrap_or_default();
            preview.cards.push(shown);
            sampled.push(card);
        }
        let limit_card = trace
            .new_limit_card
            .or_else(|| trace.review_limit_card.map(|id| (id, LimitKind::Review)));
        let held = limit_card
            .map(|(id, _)| (id, Reason::DailyLimit))
            .or_else(|| trace.sibling.map(|id| (id, Reason::Sibling)));
        let held = match held {
            Some(card) => Some(card),
            None => {
                let included = entries.iter().map(|entry| entry.card_id()).collect();
                self.storage
                    .first_card_outside_preview(&included, timing.days_elapsed)?
                    .map(|(id, queue, due)| {
                        let reason = match queue {
                            CardQueue::Suspended => Reason::Suspended,
                            CardQueue::Learn if i64::from(due) > timing.now.0 => Reason::Later,
                            CardQueue::SchedBuried | CardQueue::UserBuried => Reason::Buried,
                            CardQueue::Review | CardQueue::DayLearn
                                if due > timing.days_elapsed as i32 =>
                            {
                                Reason::Later
                            }
                            _ => Reason::NotSelected,
                        };
                        (id, reason)
                    })
            }
        };
        if let Some((id, reason)) = held {
            let (mut shown, card) = self.describe_preview_card(id, timing, &field, reason)?;
            shown.daily_limit = limit_card.map(|(_, kind)| match kind {
                LimitKind::New => DailyLimit::NewCards as i32,
                LimitKind::Review => DailyLimit::Reviews as i32,
            });
            preview.cards.push(shown);
            sampled.push(card);
        }
        self.add_preview_estimates(
            &mut preview.cards,
            &sampled,
            scores.as_deref(),
            fsrs,
            timing,
        );
        Ok(preview)
    }

    fn describe_preview_card(
        &mut self,
        id: CardId,
        timing: SchedTimingToday,
        field: &str,
        reason: Reason,
    ) -> Result<(PreviewCard, Card)> {
        let card = self.storage.get_card(id)?.or_not_found(id)?;
        let note = self
            .storage
            .get_note(card.note_id)?
            .or_not_found(card.note_id)?;
        let nt = self
            .get_notetype(note.notetype_id)?
            .or_not_found(note.notetype_id)?;
        let plain = |s: &str| {
            strip_html(s)
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(80)
                .collect::<String>()
        };
        let sort_idx = nt.config.sort_field_idx as usize;
        let label_text = |s: &String| plain(&strip_clozes(s));
        let label = note
            .fields()
            .get(sort_idx)
            .map(label_text)
            .filter(|s| !s.is_empty())
            .or_else(|| note.fields().iter().map(label_text).find(|s| !s.is_empty()))
            .unwrap_or_else(|| format!("#{}", id.0));
        let field_idx = if field.is_empty() {
            Some(sort_idx)
        } else {
            nt.get_field_ord(field)
        };
        let field_value = field_idx
            .and_then(|i| note.fields().get(i))
            .map(|s| plain(s))
            .unwrap_or_default();
        let (kind, due) = match card.queue {
            CardQueue::New => (Kind::New, card.due),
            CardQueue::Suspended => (
                Kind::Suspended,
                if card.ctype == CardType::New {
                    card.due
                } else {
                    card.original_position.map_or(0, |p| p as i32)
                },
            ),
            CardQueue::Learn | CardQueue::PreviewRepeat => (
                Kind::SameDay,
                (i64::from(card.due) - timing.now.0).div_euclid(60) as i32,
            ),
            CardQueue::DayLearn => (Kind::CarriedOver, card.due - timing.days_elapsed as i32),
            _ => (Kind::Review, card.due - timing.days_elapsed as i32),
        };
        let shown = PreviewCard {
            id: id.0,
            label,
            kind: kind as i32,
            reason: reason as i32,
            field_value,
            due,
            interval: card.interval,
            template_number: card.template_idx as u32 + 1,
            ..Default::default()
        };
        Ok((shown, card))
    }

    /// Fills in the recall estimates that already exist for the sampled cards.
    /// `shown` and `cards` are parallel.
    fn add_preview_estimates(
        &mut self,
        shown: &mut [PreviewCard],
        cards: &[Card],
        instant_scores: Option<&HashMap<CardId, RwkvReviewQueueScoreEntry>>,
        fsrs: bool,
        timing: SchedTimingToday,
    ) {
        let curve_scores = self.rwkv_curve_retrievability_scores_for_day(timing.days_elapsed, None);
        // Like searches, FSRS uses each card's saved preset, not unsaved edits.
        let presets = if fsrs {
            self.fsrs_metric_presets_for_cards(cards)
                .unwrap_or_else(|err| {
                    tracing::warn!(?err, "Session Preview omits FSRS retrievability");
                    HashMap::new()
                })
        } else {
            HashMap::new()
        };
        for (shown, card) in shown.iter_mut().zip(cards) {
            shown.recall = instant_scores
                .and_then(|scores| scores.get(&card.id))
                .map(|score| score.retrievability);
            shown.curve_recall = curve_scores
                .as_ref()
                .and_then(|scores| scores.get(&card.id))
                .copied();
            let (Some(state), Some(preset)) = (card.memory_state, presets.get(&card.id)) else {
                continue;
            };
            // Unusable parameters only hide this card's value.
            let Ok(model) = FSRS::new(legacy_fsrs_params(&preset.params)) else {
                continue;
            };
            if let Ok(recall) = current_card_retrievability(&model, card, state, &timing) {
                shown.fsrs_recall = Some(recall);
                shown.fsrs_version = match model.version() {
                    ModelVersion::Fsrs6 => 6,
                    ModelVersion::Fsrs7 => 7,
                };
            }
        }
    }
}

/// A private in-memory collection exercises exactly the same gather, sort and
/// limit code as the user's deck. Numbered cards make the daily cutoff visible.
fn example_collection(source: Source, field: &str) -> Result<Collection> {
    let mut col = CollectionBuilder::default().build()?;
    let mut nt = (*col
        .get_all_notetypes()?
        .into_iter()
        .find(|nt| !nt.is_cloze() && nt.templates.len() == 1 && nt.fields.len() == 2)
        .or_invalid("missing basic note type")?)
    .clone();
    if !field.is_empty() && nt.get_field_ord(field).is_none() {
        nt.fields.push(NoteField::new(field));
        col.update_notetype(&mut nt, false)?;
    }
    let timing = col.timing_today()?;
    let mut scores = HashMap::new();
    let new_count = if source == Source::Numbered { 120 } else { 3 };
    for index in 0..new_count + 6 {
        let label = if index < new_count {
            format!("N{:03}", index + 1)
        } else {
            ["R01", "R02", "S01", "L01", "L02", "R03"][index - new_count].to_string()
        };
        let mut note = nt.new_note();
        note.set_field(0, label)?;
        if let Some(i) = nt.get_field_ord(field).filter(|i| *i > 0) {
            note.set_field(i, ((index * 17) % (new_count + 6) + 1).to_string())?;
        }
        // Stable example IDs also keep the daily randomized orders repeatable.
        let id = CardId(1_700_000_000_000 + index as i64);
        note.id = NoteId(id.0);
        note.prepare_for_update(&nt, true)?;
        col.storage.add_note_if_unique(&note)?;
        let mut card = Card::new(note.id, 0, DeckId(1), index as i32 + 1);
        card.id = id;
        if index < new_count {
            col.storage.add_card_if_unique(&card)?;
            continue;
        }
        let today = timing.days_elapsed as i32;
        (card.queue, card.ctype, card.due) = match index - new_count {
            0 => (CardQueue::Review, CardType::Review, today - 2),
            1 => (CardQueue::Review, CardType::Review, today),
            2 => (CardQueue::Suspended, CardType::New, card.due),
            3 => (CardQueue::Learn, CardType::Learn, timing.now.0 as i32 - 60),
            4 => (CardQueue::DayLearn, CardType::Learn, today),
            _ => (CardQueue::Review, CardType::Review, today + 3),
        };
        if card.ctype == CardType::Review {
            card.interval = 7;
            card.reps = 3;
            let retrievability = if card.due > today {
                0.97
            } else if card.due < today {
                0.68
            } else {
                0.82
            };
            scores.insert(
                id,
                crate::collection::RwkvReviewQueueScoreEntry {
                    retrievability,
                    intervening_reviews: Some(99),
                    target_retention: None,
                },
            );
        }
        col.storage.add_card_if_unique(&card)?;
    }
    col.set_rwkv_review_queue_score_entries(DeckId(1), scores)?;
    Ok(col)
}

#[cfg(test)]
mod tests {
    use anki_proto::deck_config::UpdateDeckConfigsRequest as Options;

    use super::*;
    use crate::card::FsrsMemoryState;
    use crate::config::BoolKey;
    use crate::config::ConfigEntry;
    use crate::deckconfig::FsrsVersion;
    use crate::deckconfig::NewCardGatherPriority;
    use crate::deckconfig::ReviewCardOrder;
    use crate::deckconfig::ReviewMix;
    use crate::deckconfig::SuspendedCardOrder;
    use crate::scheduler::fsrs::preset::tagged_test_overlay;
    use crate::scheduler::fsrs::preset::FSRS_PRESET_OVERLAY_CONFIG_KEY;

    #[test]
    fn new_slots_follow_the_remaining_reviews_when_the_review_limit_is_ignored() -> Result<()> {
        let mut col = Collection::new();
        let mut scores = HashMap::new();
        for _ in 0..101 {
            let review = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
            scores.insert(review, 0.5);
        }
        for (front, frequency) in [("A", "1100"), ("B", "1325"), ("C", "1331")] {
            let note = NoteAdder::basic(&mut col)
                .fields(&[front, frequency])
                .add(&mut col);
            let mut card = col.storage.all_cards_of_note(note.id)?.remove(0);
            card.queue = CardQueue::Suspended;
            col.storage.update_card(&card)?;
        }
        let mut preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        preset.inner.new_per_day = 2;
        preset.inner.reviews_per_day = 100;
        preset.inner.rwkv_review_instant_order_enabled = true;
        preset.inner.rwkv_review_minimum_reviews_per_day = 100;
        preset.inner.new_mix = ReviewMix::AfterReviews as i32;
        preset.inner.include_suspended_cards_in_learnable_pool = true;
        preset.inner.new_card_gather_priority = NewCardGatherPriority::NoteFieldAscending as i32;
        preset.inner.new_card_gather_field = "Back".into();
        col.add_or_update_deck_config(&mut preset)?;
        col.set_config_bool(BoolKey::NewCardsIgnoreReviewLimit, true, false)?;
        col.set_rwkv_review_queue_scores(DeckId(1), scores)?;
        let mut options = Options {
            target_deck_id: 1,
            configs: vec![preset.into()],
            new_cards_ignore_review_limit: true,
            ..Default::default()
        };
        let preview = |col: &mut Collection, options: &Options| {
            col.study_session_preview(PreviewStudySessionRequest {
                options: Some(options.clone()),
                source: Source::Deck as i32,
            })
        };
        for (to_answer, remaining_reviews) in [(0, 100), (100, 0)] {
            for _ in 0..to_answer {
                col.answer_easy();
            }
            let sample = preview(&mut col, &options)?;
            let reviewer = col.get_queued_cards(103, false, true)?;
            assert_eq!(
                (reviewer.review_count, reviewer.new_count),
                (remaining_reviews, 2)
            );
            assert_eq!(
                (sample.review_count, sample.new_count, sample.learning_count),
                (remaining_reviews as u32, 2, 0)
            );
            assert_eq!(sample.total as usize, remaining_reviews + 2);
            for card in sample.cards.iter().filter(|card| card.position > 0) {
                assert_eq!(
                    card.id,
                    reviewer.cards[card.position as usize - 1].card.id.0
                );
            }
            let pool: Vec<_> = sample
                .cards
                .iter()
                .filter(|card| card.kind() == Kind::Suspended)
                .map(|card| (card.position as usize, card.label.as_str()))
                .collect();
            assert_eq!(
                pool,
                [
                    (remaining_reviews + 1, "A"),
                    (remaining_reviews + 2, "B"),
                    (0, "C")
                ]
            );
            assert_eq!(
                sample.cards.last().unwrap().daily_limit,
                Some(DailyLimit::NewCards as i32)
            );
        }
        options.new_cards_ignore_review_limit = false;
        let capped = preview(&mut col, &options)?;
        assert_eq!(capped.total, 0);
        assert_eq!(capped.cards[0].label, "A");
        assert_eq!(
            capped.cards[0].daily_limit,
            Some(DailyLimit::Reviews as i32)
        );
        Ok(())
    }

    #[test]
    fn parent_review_limit_can_leave_a_single_new_slot_in_a_subdeck() -> Result<()> {
        use anki_proto::deck_config::deck_configs_for_update::current_deck::Limits;

        let mut col = Collection::new();
        let child = DeckAdder::new("Default::Child").add(&mut col);
        CardAdder::new().due_dates(["0"]).add(&mut col);
        CardAdder::new().deck(child.id).add(&mut col);
        let last = CardAdder::new().deck(child.id).add(&mut col)[0].id;
        let preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        let preview = col.study_session_preview(PreviewStudySessionRequest {
            options: Some(Options {
                target_deck_id: 1,
                configs: vec![preset.into()],
                limits: Some(Limits {
                    review: Some(2),
                    ..Default::default()
                }),
                ..Default::default()
            }),
            source: Source::Deck as i32,
        })?;
        assert_eq!((preview.review_count, preview.new_count), (1, 1));
        let held = preview.cards.last().unwrap();
        assert_eq!(
            (held.id, held.position, held.daily_limit),
            (last.0, 0, Some(DailyLimit::Reviews as i32))
        );
        Ok(())
    }

    #[test]
    fn preview_uses_the_draft_review_minimum_without_changing_the_live_queue() -> Result<()> {
        use anki_proto::deck_config::RwkvReviewMinimum;

        let mut col = Collection::new();
        let mut preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        preset.inner.rwkv_review_instant_order_enabled = true;
        preset.inner.rwkv_review_minimum_reviews_per_day = 1;
        col.add_or_update_deck_config(&mut preset)?;
        let mut deck = col.get_or_create_normal_deck("Default")?;
        deck.set_rwkv_review_minimum(Some(2))?;
        col.add_or_update_deck(&mut deck)?;
        let first = CardAdder::new().due_dates(["5"]).add(&mut col)[0].id;
        let second = CardAdder::new().due_dates(["5"]).add(&mut col)[0].id;
        col.set_rwkv_review_queue_scores(deck.id, HashMap::from([(first, 0.95), (second, 0.97)]))?;

        for (deck_override, today_override, expected) in [
            (Some(0), None, 0),
            (None, None, 1),
            (Some(2), Some(0), 0),
            (None, Some(2), 2),
        ] {
            let mut options = Options {
                target_deck_id: deck.id.0,
                configs: vec![preset.clone().into()],
                ..Default::default()
            };
            options.limits.get_or_insert_default().rwkv_review_minimum = Some(RwkvReviewMinimum {
                deck_override,
                today_override,
                today_active: Some(today_override.is_some()),
            });
            let preview = col.study_session_preview(PreviewStudySessionRequest {
                options: Some(options),
                source: Source::Deck as i32,
            })?;
            assert_eq!(preview.review_count, expected);
        }
        assert_eq!(col.get_queued_cards(2, false, true)?.review_count, 2);
        Ok(())
    }

    #[test]
    fn preview_and_reviewer_keep_minimum_reviews_in_the_review_queue() -> Result<()> {
        let mut col = Collection::new();
        let due = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
        let minimum = CardAdder::new().due_dates(["5"]).add(&mut col)[0].id;
        let new = CardAdder::new().add(&mut col)[0].id;
        let mut preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        preset.inner.rwkv_review_instant_order_enabled = true;
        preset.inner.rwkv_review_min_intervening_reviews = 0;
        preset.inner.rwkv_review_min_elapsed_secs = 0;
        preset.inner.rwkv_review_minimum_reviews_per_day = 2;
        preset.inner.rwkv_review_new_cards_ignore_minimum_reviews = true;
        preset.inner.new_mix = ReviewMix::AfterReviews as i32;
        col.add_or_update_deck_config(&mut preset)?;
        let scores = HashMap::from([(due, 0.1), (minimum, 0.95)]);
        col.set_rwkv_review_queue_scores(DeckId(1), scores.clone())?;

        let preview = col.study_session_preview(PreviewStudySessionRequest {
            options: Some(Options {
                target_deck_id: 1,
                configs: vec![preset.into()],
                ..Default::default()
            }),
            source: Source::Deck as i32,
        })?;

        let shown: Vec<_> = preview
            .cards
            .iter()
            .filter(|card| card.position > 0)
            .map(|card| (card.position, card.id, card.reason()))
            .collect();
        assert_eq!(
            shown,
            [
                (1, due.0, Reason::Scheduled),
                (2, minimum.0, Reason::Minimum),
                (3, new.0, Reason::Scheduled)
            ]
        );
        col.set_rwkv_review_queue_scores(DeckId(1), scores)?;
        let reviewer: Vec<_> = col
            .get_queued_cards(3, false, true)?
            .cards
            .iter()
            .map(|card| card.card.id)
            .collect();
        assert_eq!(reviewer, [due, minimum, new]);
        Ok(())
    }

    #[test]
    fn preview_explains_the_review_cutoff_with_instant_scores() -> Result<()> {
        let mut col = Collection::new();
        let first = CardAdder::new().due_dates(["0"]).add(&mut col)[0].id;
        let next = CardAdder::new().due_dates(["2"]).add(&mut col)[0].id;
        col.set_rwkv_review_queue_scores(DeckId(1), HashMap::from([(first, 0.1), (next, 0.2)]))?;
        let mut preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        preset.inner.reviews_per_day = 1;
        preset.inner.rwkv_review_instant_order_enabled = true;
        for order in [
            ReviewCardOrder::Day,
            ReviewCardOrder::RetrievabilityAscending,
        ] {
            preset.inner.review_order = order as i32;
            let preview = col.study_session_preview(PreviewStudySessionRequest {
                options: Some(Options {
                    target_deck_id: 1,
                    configs: vec![preset.clone().into()],
                    ..Default::default()
                }),
                source: Source::Deck as i32,
            })?;
            assert_eq!(preview.review_count, 1);
            assert_eq!(preview.cards[0].id, first.0);
            assert_eq!(
                (preview.cards[1].id, preview.cards[1].daily_limit),
                (next.0, Some(DailyLimit::Reviews as i32))
            );
        }
        Ok(())
    }

    #[test]
    fn preview_reports_the_recall_estimates_that_exist_for_each_card() -> Result<()> {
        let mut col = Collection::new();
        let mut cards = Vec::new();
        for _ in 0..2 {
            let mut card = CardAdder::new().due_dates(["0"]).add(&mut col).remove(0);
            card.memory_state = Some(FsrsMemoryState {
                stability: 10.0,
                stability_internal: 10.0,
                stability_fast: None,
                difficulty: 5.0,
            });
            card.last_review_time = Some(TimestampSecs::now().adding_secs(-30 * 86_400));
            // Keeps the Instant gather itself from resolving presets.
            card.desired_retention = Some(0.9);
            col.storage.update_card(&card)?;
            cards.push(card.id);
        }
        let (first, held) = (cards[0], cards[1]);
        col.set_rwkv_review_queue_scores(DeckId(1), HashMap::from([(first, 0.1), (held, 0.2)]))?;
        col.set_rwkv_card_info_scores(held, None, Some(0.7))?;
        let mut preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        preset.inner.reviews_per_day = 1;
        preset.inner.rwkv_review_instant_order_enabled = true;
        preset.inner.review_order = ReviewCardOrder::RetrievabilityAscending as i32;
        preset.inner.fsrs_params_7.clear();
        preset.inner.fsrs_params_6 = fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec();
        preset.inner.fsrs_version = FsrsVersion::Six as i32;
        col.add_or_update_deck_config(&mut preset)?;
        let preview = |col: &mut Collection, fsrs| {
            col.study_session_preview(PreviewStudySessionRequest {
                options: Some(Options {
                    target_deck_id: 1,
                    configs: vec![preset.clone().into()],
                    fsrs,
                    ..Default::default()
                }),
                source: Source::Deck as i32,
            })
        };
        let estimates = |sample: &StudySessionPreview| {
            sample
                .cards
                .iter()
                .map(|c| (c.id, c.position, c.recall, c.curve_recall, c.fsrs_version))
                .collect::<Vec<_>>()
        };

        let sample = preview(&mut col, true)?;
        assert_eq!(
            estimates(&sample),
            [
                (first.0, 1, Some(0.1), None, 6),
                (held.0, 0, Some(0.2), Some(0.7), 6)
            ]
        );
        let card = col.storage.get_card(first)?.unwrap();
        let expected = FSRS::new(&fsrs::FSRS6_DEFAULT_PARAMETERS)?.current_retrievability(
            card.memory_state.unwrap().into(),
            card.days_since_last_review(&col.timing_today()?),
        );
        assert!((sample.cards[0].fsrs_recall.unwrap() - expected).abs() < 0.001);

        let off = preview(&mut col, false)?;
        assert!(off
            .cards
            .iter()
            .all(|c| c.fsrs_recall.is_none() && c.fsrs_version == 0));

        // An unusable parameter set only hides the FSRS values. Local writes
        // are validated, so store it directly, as a synced config would be.
        let mut overlay = tagged_test_overlay("unused");
        overlay.presets[0].params = vec![1.0; 3];
        col.storage.set_config_entry(&ConfigEntry::boxed(
            FSRS_PRESET_OVERLAY_CONFIG_KEY,
            serde_json::to_vec(&overlay)?,
            Usn(0),
            TimestampSecs::now(),
        ))?;
        col.invalidate_fsrs_preset_overlay_for_config_key(FSRS_PRESET_OVERLAY_CONFIG_KEY);
        let broken = preview(&mut col, true)?;
        assert_eq!(
            estimates(&broken),
            [
                (first.0, 1, Some(0.1), None, 0),
                (held.0, 0, Some(0.2), Some(0.7), 0)
            ]
        );
        assert!(broken.cards.iter().all(|c| c.fsrs_recall.is_none()));
        Ok(())
    }

    #[test]
    fn an_empty_queue_explains_a_buried_card_or_a_future_learning_step() -> Result<()> {
        let mut col = Collection::new();
        let mut card = CardAdder::new().add(&mut col).remove(0);
        let preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        let request = PreviewStudySessionRequest {
            options: Some(Options {
                target_deck_id: 1,
                configs: vec![preset.into()],
                ..Default::default()
            }),
            source: Source::Deck as i32,
        };
        card.ctype = CardType::Learn;
        card.due = col.timing_today()?.days_elapsed as i32 + 2;
        for (queue, reason) in [
            (CardQueue::UserBuried, Reason::Buried),
            (CardQueue::DayLearn, Reason::Later),
        ] {
            card.queue = queue;
            col.storage.update_card(&card)?;
            let preview = col.study_session_preview(request.clone())?;
            assert_eq!(preview.total, 0);
            assert_eq!(preview.cards.len(), 1);
            assert_eq!(
                (preview.cards[0].id, preview.cards[0].reason()),
                (card.id.0, reason)
            );
        }
        Ok(())
    }

    #[test]
    fn preview_uses_draft_limits_without_changing_the_active_deck_or_unsuspending_cards(
    ) -> Result<()> {
        let mut col = Collection::new();
        let active = CardAdder::new().add(&mut col)[0].id;
        let other = DeckAdder::new("Preview").add(&mut col);
        let mut suspended = CardAdder::new().deck(other.id).add(&mut col).remove(0);
        suspended.queue = CardQueue::Suspended;
        col.storage.update_card(&suspended)?;
        let next = CardAdder::new().deck(other.id).add(&mut col)[0].id;
        assert_eq!(col.get_next_card()?.unwrap().card.id, active);
        let active_decks = col.storage.get_active_deck_ids_sorted()?;
        let preset = col.get_deck_config(DeckConfigId(1), false)?.unwrap();
        let mut edited = preset.clone();
        edited.inner.new_per_day = 1;
        edited.inner.include_suspended_cards_in_learnable_pool = true;
        edited.inner.suspended_card_order = SuspendedCardOrder::SuspendedBeforeNew as i32;
        let preview = col.study_session_preview(PreviewStudySessionRequest {
            options: Some(Options {
                target_deck_id: other.id.0,
                configs: vec![edited.into()],
                ..Default::default()
            }),
            source: Source::Deck as i32,
        })?;
        assert_eq!(preview.total, 1);
        assert_eq!(
            preview
                .cards
                .iter()
                .map(|c| (c.id, c.position, c.reason()))
                .collect::<Vec<_>>(),
            [
                (suspended.id.0, 1, Reason::Scheduled),
                (next.0, 0, Reason::DailyLimit)
            ]
        );
        assert_eq!(col.storage.get_card(suspended.id)?.unwrap(), suspended);
        assert_eq!(col.storage.get_active_deck_ids_sorted()?, active_decks);
        assert_eq!(
            col.get_deck_config(DeckConfigId(1), false)?.unwrap().inner,
            preset.inner
        );
        assert_eq!(col.get_next_card()?.unwrap().card.id, active);
        Ok(())
    }
}
