// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use anki_proto::scheduler::rwkv_answer_time_history_features_response::Card as AnswerTimeCard;
use anki_proto::scheduler::rwkv_historical_review_inputs_response::Review;
use anki_proto::scheduler::RwkvAnswerTimeHistoryFeaturesRequest;
use anki_proto::scheduler::RwkvAnswerTimeHistoryFeaturesResponse;
use anki_proto::scheduler::RwkvHistoricalReviewIdentity;
use anki_proto::scheduler::RwkvHistoricalReviewInputsRequest;
use anki_proto::scheduler::RwkvHistoricalReviewInputsResponse;
use anki_proto::scheduler::RwkvHistoricalReviewMetadata;

use super::*;

impl Collection {
    pub(crate) fn rwkv_historical_review_inputs(
        &mut self,
        input: RwkvHistoricalReviewInputsRequest,
    ) -> Result<RwkvHistoricalReviewInputsResponse> {
        if let Some(age) = input.recovery_checkpoint_max_age_millis {
            require!(age >= 0, "negative RWKV recovery checkpoint age");
        }
        let mut output = RwkvHistoricalReviewInputsResponse::default();
        let mut metadata = RwkvHistoricalReviewMetadata::default();
        let fingerprint = self.visit_rwkv_historical_reviews(
            input.history.unwrap_or_default(),
            RwkvHistoricalReplayOptions {
                preserved_learning_start_cutoffs: input.preserved_learning_start_cutoffs,
                first_review_uses_creation: input.first_review_uses_creation,
                recovery_checkpoint_max_age_millis: input.recovery_checkpoint_max_age_millis,
            },
            |review, hash, is_checkpoint| {
                let row = review.row;
                output.reviews.push(Review {
                    review_id: row.review_id,
                    card_id: row.card_id,
                    note_id: row.note_id,
                    deck_id: row.deck_id,
                    preset_id: review.stable_preset_id,
                    ease: row.ease,
                    duration_millis: row.duration_millis,
                    review_kind: row.review_kind,
                    interval_days: row.interval_days,
                    ease_factor: row.ease_factor,
                    // The desktop's legacy card_type field holds RwkvReviewState:
                    // zero marks learning start; other states are revlog kind + 1.
                    card_type: if row.is_learning_start {
                        0
                    } else {
                        row.review_kind + 1
                    },
                    day_offset: review.day_offset,
                    elapsed_days: review.elapsed_days,
                    elapsed_seconds: review.elapsed_seconds,
                    // Session inputs (SM179): shown at the answer time minus
                    // the raw revlog duration, as in training.
                    show_millis: row.review_id - row.duration_millis,
                });
                metadata
                    .previous_review_id_by_card
                    .insert(row.card_id, row.review_id);
                metadata
                    .previous_interval_days_by_card
                    .insert(row.card_id, row.interval_days);
                *metadata
                    .review_count_by_card
                    .entry(row.card_id)
                    .or_default() += 1;
                if is_checkpoint {
                    // Capture the maps after this review, before later reviews
                    // advance them. The traversal supplies this prefix's hash.
                    let mut checkpoint = metadata.clone();
                    checkpoint.identity = Some(RwkvHistoricalReviewIdentity {
                        last_review_id: row.review_id,
                        review_count: output.reviews.len() as u64,
                        history_hash: rwkv_history_hash_hex(hash),
                    });
                    output.recovery_checkpoint = Some(checkpoint);
                }
            },
        )?;
        metadata.identity = Some(RwkvHistoricalReviewIdentity {
            last_review_id: fingerprint.last_review_id,
            review_count: fingerprint.review_count,
            history_hash: fingerprint.history_hash,
        });
        output.metadata = Some(metadata);
        output.active_ignored_review_ids = fingerprint.active_ignored_review_ids;
        Ok(output)
    }

    /// The answer-time head's history features of each requested card after
    /// the whole canonical RWKV history, in one pass and without building
    /// the review rows.
    pub(crate) fn rwkv_answer_time_history_features(
        &mut self,
        input: RwkvAnswerTimeHistoryFeaturesRequest,
    ) -> Result<RwkvAnswerTimeHistoryFeaturesResponse> {
        let mut history = crate::rwkv::AnswerTimeHistory::new();
        let _ = self.visit_rwkv_historical_reviews(
            input.history.unwrap_or_default(),
            RwkvHistoricalReplayOptions::default(),
            |review, _hash, _is_checkpoint| {
                let row = review.row;
                history.push(row.card_id, row.ease, row.duration_millis);
            },
        )?;
        Ok(RwkvAnswerTimeHistoryFeaturesResponse {
            cards: input
                .card_ids
                .into_iter()
                .map(|card_id| AnswerTimeCard {
                    card_id,
                    // Elapsed days 0: the runtime sets the query's own.
                    features: history.features(card_id, 0).to_vec(),
                })
                .collect(),
            review_count: history.reviews(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::notes::NoteId;
    use crate::revlog::RevlogEntry;
    use crate::revlog::RevlogReviewKind;

    #[test]
    fn historical_inputs_prepare_new_cards_with_old_review_logs() -> Result<()> {
        let mut col = Collection::new();
        let mut card = Card::new(NoteId(10), 0, DeckId(1), 0);
        col.add_card(&mut card)?;
        let start = 1_700_000_000_000;
        for (offset, kind) in [RevlogReviewKind::Learning, RevlogReviewKind::Review]
            .into_iter()
            .enumerate()
        {
            col.storage.add_revlog_entry(
                &RevlogEntry {
                    id: RevlogId(start + offset as i64),
                    cid: card.id,
                    button_chosen: 3,
                    interval: 1,
                    ease_factor: 2_500,
                    review_kind: kind,
                    ..Default::default()
                },
                false,
            )?;
        }

        assert!(col
            .rwkv_historical_review_inputs(Default::default())?
            .reviews
            .is_empty());
        assert_eq!(
            col.rwkv_historical_review_fingerprint(Default::default())?
                .review_count,
            0
        );
        // A Learning-only history is also excluded for a new card.
        let history = col.rwkv_historical_review_inputs(RwkvHistoricalReviewInputsRequest {
            history: Some(scheduler::RwkvHistoricalReviewFingerprintRequest {
                ignored_review_ids: vec![start + 1],
                ..Default::default()
            }),
            ..Default::default()
        })?;
        assert!(history.reviews.is_empty());

        // Reinstating scheduling makes the old history relevant again.
        card.ctype = CardType::Review;
        col.storage.update_card(&card)?;
        assert_eq!(
            col.rwkv_historical_review_inputs(Default::default())?
                .reviews
                .len(),
            2
        );
        card.rwkv_history_reset_after = Some(start);
        col.storage.update_card(&card)?;
        let retained = col.rwkv_historical_review_inputs(Default::default())?;
        assert_eq!(retained.reviews.len(), 1);
        assert_eq!(retained.reviews[0].review_id, start + 1);
        // Borrowing a new card into a filtered deck does not restore old history.
        card.ctype = CardType::New;
        card.original_deck_id = DeckId(1);
        col.storage.update_card(&card)?;
        assert_eq!(
            col.rwkv_historical_review_inputs(Default::default())?
                .reviews
                .len(),
            0
        );
        Ok(())
    }

    #[test]
    fn historical_inputs_use_forget_boundary_before_relearning() -> Result<()> {
        let mut col = Collection::new();
        let mut card = Card::new(NoteId(10), 0, DeckId(1), 0);
        card.ctype = CardType::Review;
        col.add_card(&mut card)?;
        let start = 1_700_000_000_000;
        let add_review = |col: &mut Collection, offset, kind, button, factor| {
            col.storage.add_revlog_entry(
                &RevlogEntry {
                    id: RevlogId(start + offset),
                    cid: card.id,
                    usn: Usn(0),
                    button_chosen: button,
                    interval: 1,
                    ease_factor: factor,
                    taken_millis: 1_000,
                    review_kind: kind,
                    ..Default::default()
                },
                false,
            )
        };
        add_review(&mut col, 0, RevlogReviewKind::Learning, 3, 2_500)?;
        add_review(&mut col, 1, RevlogReviewKind::Review, 3, 2_500)?;
        assert_eq!(
            col.rwkv_historical_review_inputs(Default::default())?
                .reviews
                .len(),
            2
        );

        // Forget writes a non-answer manual row with zero factor. It must
        // exclude the old sequence before the first new learning answer.
        add_review(&mut col, 2, RevlogReviewKind::Manual, 0, 0)?;
        assert!(col
            .rwkv_historical_review_inputs(Default::default())?
            .reviews
            .is_empty());
        assert_eq!(
            col.rwkv_historical_review_fingerprint(Default::default())?
                .review_count,
            0
        );
        let legacy_request = RwkvHistoricalReviewInputsRequest {
            preserved_learning_start_cutoffs: HashMap::from([(card.id.0, start + 1)]),
            ..Default::default()
        };
        assert!(col
            .rwkv_historical_review_inputs(legacy_request.clone())?
            .reviews
            .is_empty());

        add_review(&mut col, 3, RevlogReviewKind::Learning, 3, 2_500)?;
        // Grade Now answers may have zero factor; Set Due Date writes a
        // non-answer manual row with a nonzero factor. Neither is Forget.
        add_review(&mut col, 4, RevlogReviewKind::Manual, 3, 0)?;
        add_review(&mut col, 5, RevlogReviewKind::Manual, 0, 2_500)?;
        let history = col.rwkv_historical_review_inputs(Default::default())?;
        assert_eq!(
            history
                .reviews
                .iter()
                .map(|review| (review.review_id, review.card_type))
                .collect::<Vec<_>>(),
            vec![(start + 3, 0), (start + 4, 5)]
        );
        assert_eq!(
            col.rwkv_historical_review_inputs(legacy_request)?.reviews,
            history.reviews
        );
        assert_eq!(
            col.rwkv_historical_review_fingerprint(Default::default())?
                .review_count,
            2
        );
        Ok(())
    }

    #[test]
    fn historical_inputs_checkpoint_preserves_prefix_maps_and_identity() -> Result<()> {
        let mut col = Collection::new();
        let mut first = Card::new(NoteId(10), 0, DeckId(1), 0);
        let mut second = Card::new(NoteId(20), 0, DeckId(1), 0);
        first.ctype = CardType::Review;
        second.ctype = CardType::Review;
        col.add_card(&mut first)?;
        col.add_card(&mut second)?;
        let day = 86_400_000;
        let start = 1_700_000_000_000;
        let add_review = |col: &mut Collection, card: CardId, offset, interval, kind| {
            col.storage.add_revlog_entry(
                &RevlogEntry {
                    id: RevlogId(start + offset * day),
                    cid: card,
                    usn: Usn(0),
                    button_chosen: 3,
                    interval,
                    ease_factor: 2_500,
                    taken_millis: 1_000,
                    review_kind: kind,
                    ..Default::default()
                },
                false,
            )
        };
        add_review(&mut col, first.id, 0, 1, RevlogReviewKind::Learning)?;
        add_review(&mut col, second.id, 1, 2, RevlogReviewKind::Learning)?;
        add_review(&mut col, first.id, 2, 4, RevlogReviewKind::Review)?;
        let prefix = col.rwkv_historical_review_inputs(Default::default())?;
        add_review(&mut col, second.id, 9, 8, RevlogReviewKind::Review)?;
        add_review(&mut col, first.id, 10, 16, RevlogReviewKind::Review)?;

        let history = col.rwkv_historical_review_inputs(RwkvHistoricalReviewInputsRequest {
            recovery_checkpoint_max_age_millis: Some(8 * day),
            ..Default::default()
        })?;

        assert_eq!(history.reviews.len(), 5);
        let checkpoint = history.recovery_checkpoint.unwrap();
        // The review exactly eight days before the last belongs to the prefix.
        assert_eq!(checkpoint.identity.as_ref().unwrap().review_count, 3);
        assert_eq!(checkpoint, prefix.metadata.unwrap());
        assert_eq!(checkpoint.review_count_by_card[&first.id.0], 2);
        assert_eq!(checkpoint.review_count_by_card[&second.id.0], 1);
        assert_eq!(checkpoint.previous_interval_days_by_card[&first.id.0], 4);
        assert_eq!(checkpoint.previous_interval_days_by_card[&second.id.0], 2);
        assert_ne!(Some(checkpoint), history.metadata);
        Ok(())
    }

    /// Timing (ignored): the native history builder and its protobuf
    /// encoding, the part of a full RWKV replay before Python packs the rows
    /// for the runtime. `ANKI_RWKV_HISTORY_BENCH_REVIEWS` (default 1,000,000)
    /// reviews over 20,000 review cards, one deck.
    ///
    /// ```sh
    /// cargo test --release -p anki --lib rwkv_history_builder_bench -- --ignored --nocapture
    /// ```
    #[test]
    #[ignore]
    fn rwkv_history_builder_bench() -> Result<()> {
        use prost::Message;
        let reviews: i64 = std::env::var("ANKI_RWKV_HISTORY_BENCH_REVIEWS")
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(1_000_000);
        let cards = 20_000_i64;
        let mut col = Collection::new();
        let mut ids = Vec::with_capacity(cards as usize);
        for index in 0..cards {
            let mut card = Card::new(NoteId(10 + index / 2), 0, DeckId(1), 0);
            card.ctype = CardType::Review;
            col.add_card(&mut card)?;
            ids.push(card.id);
        }
        let start = 1_600_000_000_000_i64;
        col.transact_no_undo(|col| {
            for index in 0..reviews {
                col.storage.add_revlog_entry(
                    &RevlogEntry {
                        id: RevlogId(start + index * 30_000),
                        cid: ids[(index % cards) as usize],
                        usn: Usn(0),
                        button_chosen: (1 + index % 4) as u8,
                        interval: 3,
                        ease_factor: 2_500,
                        taken_millis: (1_000 + index % 9_000) as u32,
                        review_kind: if index < cards {
                            RevlogReviewKind::Learning
                        } else {
                            RevlogReviewKind::Review
                        },
                        ..Default::default()
                    },
                    false,
                )?;
            }
            Ok(())
        })?;
        for sample in 0..3 {
            let started = std::time::Instant::now();
            let output = col.rwkv_historical_review_inputs(Default::default())?;
            let built = started.elapsed().as_secs_f64();
            let started = std::time::Instant::now();
            let bytes = output.encode_to_vec();
            let encoded = started.elapsed().as_secs_f64();
            println!(
                "sample {sample}: {} rows, build {built:.3} s ({:.2} us/review), encode {encoded:.3} s                  ({:.2} us/review), {} bytes ({:.1} B/review)",
                output.reviews.len(),
                built / reviews as f64 * 1e6,
                encoded / reviews as f64 * 1e6,
                bytes.len(),
                bytes.len() as f64 / reviews as f64
            );
        }
        Ok(())
    }

    #[test]
    fn answer_time_history_features_follow_the_canonical_history() -> Result<()> {
        let mut col = Collection::new();
        let mut first = Card::new(NoteId(10), 0, DeckId(1), 0);
        let mut second = Card::new(NoteId(20), 0, DeckId(1), 0);
        first.ctype = CardType::Review;
        second.ctype = CardType::Review;
        col.add_card(&mut first)?;
        col.add_card(&mut second)?;
        let day = 86_400_000;
        let start = 1_700_000_000_000;
        let reviews = [
            (first.id, 0, 3, 4_000),
            (second.id, 1, 1, 0),
            (first.id, 3, 4, 2_500),
            (second.id, 4, 3, 9_000),
        ];
        for (card, offset, button, millis) in reviews {
            col.storage.add_revlog_entry(
                &RevlogEntry {
                    id: RevlogId(start + offset * day),
                    cid: card,
                    usn: Usn(0),
                    button_chosen: button,
                    interval: 1,
                    ease_factor: 2_500,
                    taken_millis: millis,
                    review_kind: RevlogReviewKind::Review,
                    ..Default::default()
                },
                false,
            )?;
        }
        let output =
            col.rwkv_answer_time_history_features(RwkvAnswerTimeHistoryFeaturesRequest {
                history: None,
                card_ids: vec![first.id.0, second.id.0, 999],
            })?;
        // The same rows the warm-up replays, pushed in order.
        let canonical = col.rwkv_historical_review_inputs(Default::default())?;
        assert_eq!(canonical.reviews.len(), 4);
        // Session inputs (SM179): each row is shown at its id minus its
        // revlog duration.
        for (review, (_, offset, _, millis)) in canonical.reviews.iter().zip(reviews) {
            assert_eq!(review.show_millis, start + offset * day - i64::from(millis));
        }
        let mut expected = crate::rwkv::AnswerTimeHistory::new();
        for review in &canonical.reviews {
            expected.push(review.card_id, review.ease, review.duration_millis);
        }
        assert_eq!(output.review_count, 4);
        for (card, row) in [first.id.0, second.id.0, 999]
            .into_iter()
            .zip(&output.cards)
        {
            assert_eq!(row.card_id, card);
            assert_eq!(row.features, expected.features(card, 0).to_vec());
        }
        // An unseen card has no time of its own.
        assert_eq!(&output.cards[2].features[3..6], &[1.0, 1.0, 1.0]);
        Ok(())
    }
}
