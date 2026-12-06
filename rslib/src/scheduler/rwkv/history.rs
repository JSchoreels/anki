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
    /// the whole canonical RWKV history, kept up to date between requests.
    pub(crate) fn rwkv_answer_time_history_features(
        &mut self,
        input: RwkvAnswerTimeHistoryFeaturesRequest,
    ) -> Result<RwkvAnswerTimeHistoryFeaturesResponse> {
        // The features read only the canonical rows' card, grade and time:
        // no preset, deck or elapsed time, so the other history request
        // fields do not apply.
        let history =
            self.rwkv_answer_time_history(input.history.unwrap_or_default().ignored_review_ids)?;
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
                "sample {sample}: {} rows, build {built:.3} s ({:.2} us/review), encode {encoded:.3} s ({:.2} us/review), {} bytes ({:.1} B/review)",
                output.reviews.len(),
                built / reviews as f64 * 1e6,
                encoded / reviews as f64 * 1e6,
                bytes.len(),
                bytes.len() as f64 / reviews as f64
            );
        }
        Ok(())
    }

    /// Timing (ignored): the answer-time history features after a full build,
    /// then after one more answer (the Card Info request on the next card).
    /// `ANKI_RWKV_HISTORY_BENCH_REVIEWS` (default 228,000) reviews over 20,000
    /// review cards.
    ///
    /// ```sh
    /// cargo test --release -p anki --lib rwkv_answer_time_cache_bench -- --ignored --nocapture
    /// ```
    #[test]
    #[ignore]
    fn rwkv_answer_time_cache_bench() -> Result<()> {
        let reviews: i64 = std::env::var("ANKI_RWKV_HISTORY_BENCH_REVIEWS")
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(228_000);
        let cards = 20_000_i64;
        let mut col = Collection::new();
        let mut ids = Vec::with_capacity(cards as usize);
        for index in 0..cards {
            let mut card = Card::new(NoteId(10 + index), 0, DeckId(1), 0);
            card.ctype = CardType::Review;
            col.add_card(&mut card)?;
            ids.push(card.id);
        }
        let start = 1_600_000_000_000_i64;
        let entry = |index: i64| RevlogEntry {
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
        };
        col.transact_no_undo(|col| {
            for index in 0..reviews {
                col.storage.add_revlog_entry(&entry(index), false)?;
            }
            Ok(())
        })?;
        let request = || RwkvAnswerTimeHistoryFeaturesRequest {
            history: None,
            card_ids: vec![ids[0].0],
        };
        for sample in 0..3 {
            col.state.rwkv_answer_time_history = None;
            let started = std::time::Instant::now();
            let _ = col.rwkv_answer_time_history_features(request())?;
            let full = started.elapsed().as_secs_f64() * 1000.0;
            col.storage
                .add_revlog_entry(&entry(reviews + sample), false)?;
            let started = std::time::Instant::now();
            let _ = col.rwkv_answer_time_history_features(request())?;
            let appended = started.elapsed().as_secs_f64() * 1000.0;
            let started = std::time::Instant::now();
            let _ = col.rwkv_answer_time_history_features(request())?;
            let unchanged = started.elapsed().as_secs_f64() * 1000.0;
            println!(
                "sample {sample}: full {full:.1} ms, after one answer {appended:.2} ms, unchanged {unchanged:.2} ms"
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

    /// The cached features against a fresh full computation over the
    /// canonical rows; returns how the cache answered.
    fn assert_answer_time_features_match_full(
        col: &mut Collection,
        ignored_review_ids: &[i64],
        card_ids: &[i64],
    ) -> Result<super::super::answer_time_cache::RefreshPath> {
        let output =
            col.rwkv_answer_time_history_features(RwkvAnswerTimeHistoryFeaturesRequest {
                history: Some(scheduler::RwkvHistoricalReviewFingerprintRequest {
                    ignored_review_ids: ignored_review_ids.to_vec(),
                    ..Default::default()
                }),
                card_ids: card_ids.to_vec(),
            })?;
        let mut ignored = ignored_review_ids
            .iter()
            .copied()
            .map(RevlogId)
            .collect::<Vec<_>>();
        ignored.sort_unstable();
        ignored.dedup();
        let (rows, _) = col
            .storage
            .rwkv_historical_review_rows_with_cutoffs(&ignored, &HashMap::new())?;
        let mut expected = crate::rwkv::AnswerTimeHistory::new();
        for row in &rows {
            expected.push(row.card_id, row.ease, row.duration_millis);
        }
        assert_eq!(output.review_count, expected.reviews());
        for (&card, row) in card_ids.iter().zip(&output.cards) {
            assert_eq!(row.card_id, card);
            assert_eq!(
                row.features,
                expected.features(card, 0).to_vec(),
                "card {card}"
            );
        }
        Ok(col
            .state
            .rwkv_answer_time_history
            .as_ref()
            .unwrap()
            .last_refresh())
    }

    #[test]
    fn answer_time_history_cache_matches_full_recomputation_after_each_change() -> Result<()> {
        use super::super::answer_time_cache::RefreshPath;
        let mut col = Collection::new();
        let mut cards = Vec::new();
        for (index, ctype) in [
            CardType::Review,
            CardType::Review,
            CardType::New,
            CardType::Review,
        ]
        .into_iter()
        .enumerate()
        {
            let mut card = Card::new(NoteId(10 + index as i64), 0, DeckId(1), 0);
            card.ctype = ctype;
            col.add_card(&mut card)?;
            cards.push(card.id);
        }
        let [a, b, c, d] = cards[..] else {
            unreachable!()
        };
        let all = [a.0, b.0, c.0, d.0, 999];
        let start = 1_700_000_000_000;
        let mut next_id = 0;
        let mut add = |col: &mut Collection, card: CardId, kind, button: u8, factor, millis| {
            next_id += 1;
            let id = start + next_id * 60_000;
            col.storage
                .add_revlog_entry(
                    &RevlogEntry {
                        id: RevlogId(id),
                        cid: card,
                        usn: Usn(0),
                        button_chosen: button,
                        interval: 1,
                        ease_factor: factor,
                        taken_millis: millis,
                        review_kind: kind,
                        ..Default::default()
                    },
                    false,
                )
                .map(|_| id)
        };
        use RevlogReviewKind::*;
        for (card, kind, button, millis) in [
            (a, Learning, 3, 4_000),
            (b, Learning, 1, 7_000),
            (c, Learning, 3, 2_000),
            (a, Review, 4, 2_500),
            (b, Review, 3, 9_000),
            (d, Learning, 3, 3_000),
            (c, Review, 2, 6_000),
            (b, Review, 3, 0),
            (d, Review, 4, 1_500),
        ] {
            add(&mut col, card, kind, button, 2_500, millis)?;
        }
        let path = |col: &mut Collection| assert_answer_time_features_match_full(col, &[], &all);

        assert_eq!(path(&mut col)?, RefreshPath::Full);
        assert_eq!(path(&mut col)?, RefreshPath::Unchanged);

        // A Review answer on a card already in the history.
        add(&mut col, a, Review, 3, 2_500, 3_300)?;
        assert_eq!(path(&mut col)?, RefreshPath::FastAppend);

        // A new learning sequence drops the card's earlier rows.
        add(&mut col, b, Learning, 1, 2_500, 8_000)?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);

        // The new card becomes a review card: its old rows reappear.
        col.transact(Op::UpdateCard, |col| {
            let mut card = col.storage.get_card(c)?.unwrap();
            let original = card.clone();
            card.ctype = CardType::Review;
            col.update_card_inner(&mut card, original, Usn(-1))
        })?;
        add(&mut col, c, Review, 3, 2_500, 5_000)?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);

        // A Forget marker drops the card's rows before it.
        add(&mut col, a, Manual, 0, 0, 0)?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);

        // A history reset key after the card's first answers.
        let d_reset = start + 7 * 60_000;
        col.set_config_json(
            &format!("rwkvHistoryReset_{}", d.0),
            &serde_json::json!({ "after": d_reset, "updated": 1 }),
            true,
        )?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);

        // An unlogged reschedule as new changes the card type without any
        // revlog row; undo restores it.
        col.reschedule_cards_as_new(&[b], false, false, false, None)?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);
        col.undo()?;
        assert_eq!(path(&mut col)?, RefreshPath::Splice);

        // Deleting the newest revlog row (as undoing an answer does).
        let last = add(&mut col, d, Review, 2, 2_500, 4_400)?;
        assert_eq!(path(&mut col)?, RefreshPath::FastAppend);
        col.storage.remove_revlog_entry(RevlogId(last))?;
        assert_eq!(path(&mut col)?, RefreshPath::Full);

        // Other ignored review ids are another history.
        let ignored = [start + 5 * 60_000, start + 4 * 60_000, start + 5 * 60_000];
        assert_eq!(
            assert_answer_time_features_match_full(&mut col, &ignored, &all)?,
            RefreshPath::Full
        );
        add(&mut col, d, Review, 3, 2_500, 2_200)?;
        assert_eq!(
            assert_answer_time_features_match_full(&mut col, &ignored, &all)?,
            RefreshPath::FastAppend
        );
        assert_eq!(path(&mut col)?, RefreshPath::Full);
        Ok(())
    }

    #[test]
    fn answer_time_history_cache_stays_incremental_across_answer_undo_and_redo() -> Result<()> {
        use super::super::answer_time_cache::RefreshPath;
        let mut col = Collection::new();
        if col.timing_today()?.near_cutoff() {
            return Ok(());
        }
        let nt = col
            .get_notetype_by_name("Basic (and reversed card)")?
            .unwrap();
        for front in ["one", "two"] {
            let mut note = nt.new_note();
            note.set_field(0, front)?;
            note.set_field(1, "back")?;
            col.add_note(&mut note, DeckId(1))?;
        }
        let all = col
            .storage
            .get_all_cards()
            .iter()
            .map(|card| card.id.0)
            .collect::<Vec<_>>();
        let path = |col: &mut Collection| assert_answer_time_features_match_full(col, &[], &all);
        let not_full = |col: &mut Collection| {
            let path = path(col)?;
            assert_ne!(path, RefreshPath::Full);
            Ok::<_, AnkiError>(path)
        };

        col.answer_again();
        col.answer_good();
        assert_eq!(path(&mut col)?, RefreshPath::Full);

        // The journal does not cover rows pushed by a Full build: undoing
        // that answer replays everything.
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Splice);
        col.redo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);

        // Answer, undo, redo, each refreshed in between.
        col.answer_good();
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);
        col.redo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);

        // Two answers undone in a row, refreshed after each undo and after
        // both.
        col.answer_easy();
        col.answer_again();
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);
        col.answer_easy();
        col.answer_again();
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        col.undo()?;
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);

        // Undo then answer: take back, then append the new row.
        col.answer_good();
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        col.undo()?;
        col.answer_hard();
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);

        // Answer, undo and redo without a refresh between them, then two
        // answers undone and redone (the redone rows come back at or below
        // the cached newest id).
        col.answer_good();
        col.undo()?;
        col.redo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        let revlog_before = col.storage.get_all_revlog_entries(TimestampSecs(0))?.len();
        col.answer_good();
        col.answer_good();
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        col.undo()?;
        col.undo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::Rewind);
        col.redo()?;
        col.redo()?;
        assert_eq!(not_full(&mut col)?, RefreshPath::FastAppend);
        assert_eq!(
            col.storage.get_all_revlog_entries(TimestampSecs(0))?.len(),
            revlog_before + 2
        );

        // A revlog row removed outside an undo step still rebuilds.
        let newest = col
            .storage
            .get_all_revlog_entries(TimestampSecs(0))?
            .into_iter()
            .map(|entry| entry.id)
            .max()
            .unwrap();
        col.storage.remove_revlog_entry(newest)?;
        assert_eq!(path(&mut col)?, RefreshPath::Full);
        Ok(())
    }
}
