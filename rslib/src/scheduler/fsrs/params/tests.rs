// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::path::Path;
use std::path::PathBuf;
use std::time::Instant;

use fsrs::compute_parameters;
use fsrs::CardPrefix;
use fsrs::CardReviews;
use rusqlite::params;
use tempfile::tempdir;
use tempfile::TempDir;

use super::*;
use crate::backend::Backend;
use crate::collection::Collection;
use crate::collection::CollectionBuilder;
use crate::services::BackendCollectionService;
use crate::services::BackendSchedulerService;

const FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE_FOR_BENCH: &str =
    "search_stats_fsrs_review_retrievability";

const NEXT_DAY_AT: TimestampSecs = TimestampSecs(86400 * 1000);

fn days_ago_ms(days_ago: i64) -> TimestampMillis {
    ((NEXT_DAY_AT.0 - days_ago * 86400) * 1000).into()
}

pub(crate) fn revlog(review_kind: RevlogReviewKind, days_ago: i64) -> RevlogEntry {
    let button_chosen = match review_kind {
        RevlogReviewKind::Manual | RevlogReviewKind::Rescheduled => 0,
        _ => 3,
    };
    RevlogEntry {
        review_kind,
        id: days_ago_ms(days_ago).into(),
        button_chosen,
        interval: 1,
        ..Default::default()
    }
}

fn revlog_for_card(cid: i64, review_kind: RevlogReviewKind, days_ago: i64) -> RevlogEntry {
    RevlogEntry {
        cid: CardId(cid),
        ..revlog(review_kind, days_ago)
    }
}

#[test]
fn calibration_preparation_can_be_cancelled_within_one_long_card() {
    let entries = std::iter::once(revlog_for_card(1, RevlogReviewKind::Learning, 300))
        .chain(
            (1..300)
                .rev()
                .map(|day| revlog_for_card(1, RevlogReviewKind::Review, day)),
        )
        .collect();
    let mut checks = 0;
    let result =
        compact_fsrs_items_for_training_with_progress(entries, NEXT_DAY_AT, 0.into(), true, || {
            checks += 1;
            if checks == 3 {
                Err(AnkiError::Interrupted)
            } else {
                Ok(())
            }
        });
    assert!(matches!(result, Err(AnkiError::Interrupted)));
    assert_eq!(checks, 3);
}

#[test]
fn calibration_predictions_honor_cancellation_without_validation_training() {
    let items = compact_test_items(vec![FSRSItem {
        reviews: vec![review(0), review(1)],
    }]);
    let progress = FsrsReviewRetrievabilityProgress {
        training_progress: Arc::new(Mutex::new(CombinedProgressState::default())),
        completed_validation_folds: Arc::new(AtomicUsize::new(0)),
    };
    progress.training_progress.lock().unwrap().want_abort = true;
    let result = fsrs_review_retrievability_predictions(
        &fsrs::DEFAULT_PARAMETERS,
        &items,
        0..items.len(),
        Some(&progress),
    );
    assert!(matches!(result, Err(AnkiError::Interrupted)));
}

#[test]
fn compact_training_preserves_items_parameters_and_evaluation() -> Result<()> {
    let mut revlogs = Vec::new();
    for card in 1..=30 {
        for days_ago in (1..=6).rev() {
            let kind = if days_ago == 6 {
                RevlogReviewKind::Learning
            } else {
                RevlogReviewKind::Review
            };
            let mut entry = revlog_for_card(card, kind, days_ago);
            entry.id.0 += card * 100;
            entry.button_chosen = if (card + days_ago) % 5 == 0 { 1 } else { 3 };
            revlogs.push(entry);
        }
    }
    for version in [
        ComputeParametersVersion::Fsrs6,
        ComputeParametersVersion::Fsrs7,
    ] {
        let include_same_day = version == ComputeParametersVersion::Fsrs7;
        let expanded =
            fsrs_items_for_training(revlogs.clone(), NEXT_DAY_AT, 0.into(), include_same_day);
        let compact = compact_fsrs_items_for_training(
            revlogs.clone(),
            NEXT_DAY_AT,
            0.into(),
            include_same_day,
        )?;
        let roundtrip = compact.expanded();
        assert_eq!(roundtrip.items, expanded.items);
        assert_eq!(roundtrip.card_ids, expanded.card_ids);
        assert_eq!(roundtrip.revlog_ids, expanded.revlog_ids);

        let input = ComputeParametersInput {
            model_version: version,
            enable_short_term: true,
            num_relearning_steps: Some(1),
            ..Default::default()
        };
        let old_params = compute_parameters(ComputeParametersInput {
            train_set: expanded.items.clone(),
            card_ids: expanded.card_ids.clone(),
            ..input.clone()
        })?;
        let new_params = compute_compact_parameters(&compact.prefixes, input)?;
        assert_eq!(old_params, new_params);

        let fsrs = FSRS::new(&old_params)?;
        let old_eval = fsrs.evaluate(expanded.items, |_| true)?;
        let new_eval = fsrs.evaluate_from_card_prefixes(&compact.prefixes, |_| true)?;
        assert_eq!(old_eval.log_loss.to_bits(), new_eval.log_loss.to_bits());
        assert_eq!(old_eval.rmse_bins.to_bits(), new_eval.rmse_bins.to_bits());
    }
    Ok(())
}

#[test]
fn calibration_fold_ranges_preserve_final_remainder_and_small_history() {
    assert_eq!(
        time_series_split_ranges(14, 5).collect_vec(),
        vec![2..4, 4..6, 6..8, 8..10, 10..14]
    );
    assert_eq!(
        time_series_split_ranges(6, 5).collect_vec(),
        vec![1..2, 2..3, 3..4, 4..5, 5..6]
    );
    assert!(time_series_split_ranges(5, 5).next().is_none());
    assert!(time_series_split_ranges(14, 0).next().is_none());
}

pub(crate) fn review(delta_t: u32) -> FSRSReview {
    FSRSReview {
        rating: 3,
        delta_t: delta_t as f32,
    }
}

fn review_f(delta_t: f32) -> FSRSReview {
    FSRSReview { rating: 3, delta_t }
}

pub(crate) fn convert_ignore_before(
    revlog: &[RevlogEntry],
    training: bool,
    ignore_before: TimestampMillis,
) -> Option<Vec<FSRSItem>> {
    reviews_for_fsrs(revlog.to_vec(), NEXT_DAY_AT, training, ignore_before, false)
        .map(|i| i.fsrs_items.into_iter().map(|(_, item)| item).collect_vec())
}

fn convert_with_model(
    revlog: &[RevlogEntry],
    training: bool,
    model_version: ComputeParametersVersion,
) -> Option<Vec<FSRSItem>> {
    reviews_for_fsrs(
        revlog.to_vec(),
        NEXT_DAY_AT,
        training,
        0.into(),
        include_same_day_training_entries(model_version, None),
    )
    .map(|i| i.fsrs_items.into_iter().map(|(_, item)| item).collect_vec())
}

fn convert_with_model_and_override(
    revlog: &[RevlogEntry],
    training: bool,
    model_version: ComputeParametersVersion,
    include_same_day_reviews: Option<bool>,
) -> Option<Vec<FSRSItem>> {
    reviews_for_fsrs(
        revlog.to_vec(),
        NEXT_DAY_AT,
        training,
        0.into(),
        include_same_day_training_entries(model_version, include_same_day_reviews),
    )
    .map(|i| i.fsrs_items.into_iter().map(|(_, item)| item).collect_vec())
}

pub(crate) fn convert(revlog: &[RevlogEntry], training: bool) -> Option<Vec<FSRSItem>> {
    convert_ignore_before(revlog, training, 0.into())
}

#[test]
fn legacy_evaluation_with_empty_params_matches_fsrs6_defaults() -> Result<()> {
    let mut col = Collection::new();
    crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    let cid = col.get_first_card().id;
    for entry in [
        revlog_for_card(cid.0, RevlogReviewKind::Learning, 5),
        revlog_for_card(cid.0, RevlogReviewKind::Review, 3),
        revlog_for_card(cid.0, RevlogReviewKind::Review, 1),
    ] {
        col.storage.add_revlog_entry(&entry, false)?;
    }

    let empty = col.evaluate_params_legacy(&vec![], "", 0.into(), None)?;
    let explicit =
        col.evaluate_params_legacy(&fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec(), "", 0.into(), None)?;

    assert_eq!(empty.log_loss, explicit.log_loss);
    assert_eq!(empty.rmse_bins, explicit.rmse_bins);
    Ok(())
}

#[test]
fn compute_params_from_prepared_returns_current_params_without_items() -> Result<()> {
    let current_params = fsrs::DEFAULT_PARAMETERS.to_vec();
    let output = compute_params_from_prepared(
        PreparedComputeParams {
            current_params: current_params.clone(),
            num_of_relearning_steps: 1,
            model_version: ComputeParametersVersion::Fsrs7,
            include_same_day_reviews: true,
            enable_scheduling_penalties: true,
            dynamic_desired_retention_enabled: false,
            simulator_config: Default::default(),
            existing_card_input: None,
            training: Default::default(),
            target_counts: TrainingTargetCounts::default(),
        },
        None,
        None,
        false,
    )?;

    assert_eq!(output.params, current_params);
    assert_eq!(output.fsrs_items, 0);
    assert_eq!(output.health_check_passed, None);
    Ok(())
}

fn compact_test_items(items: Vec<FSRSItem>) -> CompactTrainingItems {
    let mut compact = CompactTrainingItems::default();
    for (index, item) in items.into_iter().enumerate() {
        let card_index = index as u32;
        let len = item.reviews.len() as u32;
        compact.prefixes.cards.push(CardReviews {
            card_id: index as i64 + 1,
            reviews: item.reviews,
        });
        compact
            .prefixes
            .prefixes
            .push(CardPrefix { card_index, len });
        compact.revlog_ids.push(RevlogId(index as i64 + 1));
    }
    compact
}

fn items_failed_after(days: f32, count: usize) -> CompactTrainingItems {
    compact_test_items(vec![
        FSRSItem {
            reviews: vec![
                FSRSReview {
                    rating: 3,
                    delta_t: 0.0,
                },
                FSRSReview {
                    rating: 1,
                    delta_t: days,
                },
            ],
        };
        count
    ])
}

#[test]
fn optimize_keeps_current_fsrs7_params_when_the_new_ones_fit_worse() -> Result<()> {
    let items = items_failed_after(30.0, 100);
    let good = fsrs::DEFAULT_PARAMETERS.to_vec();
    let mut bad = good.clone();
    bad[2] *= 30.0;

    assert_eq!(params_to_keep(&good, bad.clone(), &items)?, good);
    assert_eq!(params_to_keep(&bad, good.clone(), &items)?, good);
    Ok(())
}

#[test]
fn optimize_keeps_legacy_params_when_too_few_items_to_train() -> Result<()> {
    let legacy = fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec();
    let optimized = fsrs::DEFAULT_PARAMETERS.to_vec();

    let few = items_failed_after(30.0, MIN_ITEMS_FOR_TRAINING - 1);
    assert_eq!(params_to_keep(&legacy, optimized.clone(), &few)?, legacy);
    let enough = items_failed_after(30.0, MIN_ITEMS_FOR_TRAINING);
    assert_eq!(
        params_to_keep(&legacy, optimized.clone(), &enough)?,
        optimized
    );
    Ok(())
}

fn benchmark_collection_from_env(var: &str) -> Result<Option<(Collection, TempDir, PathBuf)>> {
    let Ok(source) = std::env::var(var) else {
        eprintln!("set {var} to a copied collection.anki2 path to run this benchmark");
        return Ok(None);
    };

    let tempdir = tempdir()?;
    let col_path = tempdir.path().join("feature-bench.anki2");
    std::fs::copy(source, &col_path)?;
    let mut builder = CollectionBuilder::new(&col_path);
    builder.with_desktop_media_paths();
    Ok(Some((builder.build()?, tempdir, col_path)))
}

fn benchmark_wal_path(path: &Path) -> PathBuf {
    let mut wal = path.as_os_str().to_os_string();
    wal.push("-wal");
    wal.into()
}

fn benchmark_file_size(path: &Path) -> u64 {
    std::fs::metadata(path)
        .map(|metadata| metadata.len())
        .unwrap_or(0)
}

fn benchmark_checkpoint_truncate(col: &mut Collection) -> Result<()> {
    col.storage
        .db
        .execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
    Ok(())
}

fn benchmark_clear_fsrs_cache_rows(col: &mut Collection) -> Result<()> {
    col.storage.db.execute_batch(&format!(
        "DELETE FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE_FOR_BENCH};"
    ))?;
    Ok(())
}

fn benchmark_legacy_autocommit_fsrs_store(
    col: &mut Collection,
    rows: &[FsrsReviewRetrievabilityCacheRow],
    source: &str,
) -> Result<usize> {
    if let Some(row) = rows.first() {
        col.storage
            .set_fsrs_review_retrievability_predictions(std::slice::from_ref(row), source)?;
        benchmark_clear_fsrs_cache_rows(col)?;
    }

    let updated_at = TimestampMillis::now().0;
    let mut stored = 0;
    let mut stmt = col.storage.db.prepare_cached(&format!(
        "
            INSERT OR REPLACE INTO {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE_FOR_BENCH}
                (revlog_id, prediction, source, updated_at, sample_role, fold_index)
            VALUES (?, ?, ?, ?, ?, ?)
            "
    ))?;

    for row in rows {
        if row.revlog_id.0 > 0
            && row.prediction.is_finite()
            && (0.0..=1.0).contains(&row.prediction)
        {
            stmt.execute(params![
                row.revlog_id,
                row.prediction,
                source,
                updated_at,
                row.sample_role.as_str(),
                row.fold_index
            ])?;
            stored += 1;
        }
    }

    Ok(stored)
}

#[test]
fn fsrs_retrievability_cache_rows_can_skip_validation_folds() -> Result<()> {
    let mut items = Vec::new();

    for index in 0..12 {
        let reviews = vec![
            FSRSReview {
                rating: 3,
                delta_t: 0.0,
            },
            FSRSReview {
                rating: if index % 2 == 0 { 3 } else { 1 },
                delta_t: 1.0 + index as f32,
            },
        ];
        items.push(FSRSItem { reviews });
    }

    let context = FsrsReviewPredictionContext {
        training: compact_test_items(items),
        model_version: ComputeParametersVersion::Fsrs7,
        num_relearning_steps: 1,
        enable_scheduling_penalties: false,
    };
    let final_fit_rows =
        fsrs_review_retrievability_cache_rows(&fsrs::DEFAULT_PARAMETERS, &context, false, None)?;
    assert_eq!(
        final_fit_rows.iter().map(|row| row.revlog_id).collect_vec(),
        context.training.revlog_ids
    );
    assert!(final_fit_rows.iter().all(|row| row.sample_role
        == FsrsReviewRetrievabilitySampleRole::FinalFit
        && row.fold_index == -1));

    let validation_rows =
        fsrs_review_retrievability_cache_rows(&fsrs::DEFAULT_PARAMETERS, &context, true, None)?;
    assert_eq!(
        validation_rows
            .iter()
            .filter(|row| row.sample_role == FsrsReviewRetrievabilitySampleRole::ValidationFold)
            .map(|row| (row.revlog_id, row.fold_index))
            .collect_vec(),
        (3..=12)
            .map(|id| (RevlogId(id), ((id - 3) / 2) as i32))
            .collect_vec()
    );
    Ok(())
}

#[test]
fn fsrs_retrievability_cache_rows_preserve_predictions_and_review_ids() -> Result<()> {
    let mut same_day_review = revlog_for_card(1, RevlogReviewKind::Relearning, 9);
    same_day_review.id.0 += 120_000;
    let mut lapse = revlog_for_card(1, RevlogReviewKind::Review, 9);
    // Keep both reviews after rollover, rather than straddling the boundary.
    lapse.id.0 += 60_000;
    lapse.button_chosen = 1;
    let revlogs = vec![
        revlog_for_card(1, RevlogReviewKind::Learning, 10),
        lapse,
        same_day_review.clone(),
        revlog_for_card(1, RevlogReviewKind::Review, 1),
        revlog_for_card(2, RevlogReviewKind::Learning, 9),
        revlog_for_card(2, RevlogReviewKind::Review, 8),
        revlog_for_card(2, RevlogReviewKind::Review, 2),
    ];

    for params in [
        &[][..],
        &fsrs::FSRS6_DEFAULT_PARAMETERS[..],
        &fsrs::DEFAULT_PARAMETERS[..],
    ] {
        let model_version = model_version_for_params(params);
        let include_same_day = include_same_day_training_entries(model_version, None);
        let expanded =
            fsrs_items_for_training(revlogs.clone(), NEXT_DAY_AT, 0.into(), include_same_day);
        let expected = FSRS::new(legacy_fsrs_params(params))?
            .predict_retrievability_with_card_ids(
                expanded.items,
                expanded.card_ids.unwrap(),
                |_| true,
            )?;
        let context = FsrsReviewPredictionContext {
            training: compact_fsrs_items_for_training(
                revlogs.clone(),
                NEXT_DAY_AT,
                0.into(),
                include_same_day,
            )?,
            model_version,
            num_relearning_steps: 1,
            enable_scheduling_penalties: false,
        };
        assert_eq!(context.training.revlog_ids, expanded.revlog_ids.unwrap());

        let rows = fsrs_review_retrievability_cache_rows(params, &context, false, None)?;

        assert_eq!(
            rows.iter().map(|row| row.revlog_id).collect_vec(),
            context.training.revlog_ids
        );
        assert_eq!(
            rows.iter().map(|row| row.prediction).collect_vec(),
            expected,
            "parameter count: {}",
            params.len()
        );
        assert_eq!(
            rows.iter().any(|row| row.revlog_id == same_day_review.id),
            include_same_day
        );
    }
    Ok(())
}

#[test]
fn fsrs_retrievability_cache_rows_return_no_rows_without_targets() -> Result<()> {
    let context = FsrsReviewPredictionContext {
        training: Default::default(),
        model_version: ComputeParametersVersion::Fsrs7,
        num_relearning_steps: 1,
        enable_scheduling_penalties: false,
    };

    let rows = fsrs_review_retrievability_cache_rows(&[], &context, true, None)?;

    assert!(rows.is_empty());
    Ok(())
}

#[test]
fn fsrs6_comparison_returns_separate_saved_and_held_out_predictions() -> Result<()> {
    let tempdir = tempdir()?;
    let backend = Backend::new(I18n::template_only(), false);
    backend.open_collection(anki_proto::collection::OpenCollectionRequest {
        collection_path: tempdir
            .path()
            .join("collection.anki2")
            .to_str()
            .unwrap()
            .into(),
        media_folder_path: tempdir.path().join("media").to_str().unwrap().into(),
        media_db_path: tempdir.path().join("media.db").to_str().unwrap().into(),
    })?;
    let context = backend.with_col(|col| {
        crate::tests::NoteAdder::basic(col).add(col);
        let cid = col.get_first_card().id;
        col.storage.add_revlog_entry(
            &revlog_for_card(cid.0, RevlogReviewKind::Learning, 20),
            false,
        )?;
        for days_ago in (1..=12).rev() {
            col.storage.add_revlog_entry(
                &RevlogEntry {
                    button_chosen: if days_ago % 2 == 0 { 3 } else { 1 },
                    ..revlog_for_card(cid.0, RevlogReviewKind::Review, days_ago)
                },
                false,
            )?;
        }
        let prepared = col.prepare_compute_params(PrepareComputeParamsInput {
            search: "",
            ignore_revlogs_before: 0.into(),
            current_params: &fsrs::FSRS6_DEFAULT_PARAMETERS,
            num_of_relearning_steps: 1,
            include_same_day_reviews: None,
            enable_scheduling_penalties: Some(false),
            model_version_override: Some(ComputeParametersVersion::Fsrs6),
            dynamic_desired_retention_enabled: false,
            historical_retention: 0.9,
            desired_retention: 0.9,
            dynamic_desired_retention_simulator_options:
                DynamicDesiredRetentionSimulatorOptions::default(),
        })?;
        Ok(FsrsReviewPredictionContext::from_prepared(&prepared))
    })?;
    let expected = fsrs_review_retrievability_cache_rows(
        &fsrs::FSRS6_DEFAULT_PARAMETERS,
        &context,
        true,
        None,
    )?;
    let result = backend.compute_fsrs_six_comparison(
        anki_proto::scheduler::ComputeFsrs6ComparisonRequest {
            params: fsrs::FSRS6_DEFAULT_PARAMETERS.to_vec(),
            num_of_relearning_steps: 1,
            include_validation_folds: true,
            ..Default::default()
        },
    )?;
    for (bytes, role) in [
        (
            &result.final_fit,
            FsrsReviewRetrievabilitySampleRole::FinalFit,
        ),
        (
            &result.validation_fold,
            FsrsReviewRetrievabilitySampleRole::ValidationFold,
        ),
    ] {
        let mut expected = expected
            .iter()
            .filter(|row| row.sample_role == role)
            .map(|row| (row.revlog_id.0, row.prediction))
            .collect_vec();
        expected.sort_by_key(|row| row.0);
        let (chunks, remainder) = bytes.as_chunks::<12>();
        assert!(remainder.is_empty());
        let actual = chunks
            .iter()
            .map(|chunk| {
                (
                    i64::from_le_bytes(chunk[..8].try_into().unwrap()),
                    f32::from_le_bytes(chunk[8..].try_into().unwrap()),
                )
            })
            .collect_vec();
        assert!(!actual.is_empty());
        assert_eq!(actual, expected);
    }
    assert_eq!(result.history_fingerprint.len(), 64);
    Ok(())
}

#[test]
fn fsrs_calibration_backend_stores_same_rows_as_collection_computation() -> Result<()> {
    for include_validation_folds in [false, true] {
        let tempdir = tempdir()?;
        let backend = Backend::new(I18n::template_only(), false);
        backend.open_collection(anki_proto::collection::OpenCollectionRequest {
            collection_path: tempdir
                .path()
                .join("collection.anki2")
                .to_str()
                .unwrap()
                .into(),
            media_folder_path: tempdir.path().join("media").to_str().unwrap().into(),
            media_db_path: tempdir.path().join("media.db").to_str().unwrap().into(),
        })?;
        let context = backend.with_col(|col| {
            crate::tests::NoteAdder::basic(col).add(col);
            let cid = col.get_first_card().id;
            col.storage.add_revlog_entry(
                &revlog_for_card(cid.0, RevlogReviewKind::Learning, 20),
                false,
            )?;
            for days_ago in (1..=12).rev() {
                let entry = RevlogEntry {
                    button_chosen: if days_ago % 2 == 0 { 3 } else { 1 },
                    ..revlog_for_card(cid.0, RevlogReviewKind::Review, days_ago)
                };
                col.storage.add_revlog_entry(&entry, false)?;
            }
            let prepared = col.prepare_compute_params(PrepareComputeParamsInput {
                search: "",
                ignore_revlogs_before: 0.into(),
                current_params: &fsrs::DEFAULT_PARAMETERS,
                num_of_relearning_steps: 1,
                include_same_day_reviews: Some(true),
                enable_scheduling_penalties: Some(true),
                model_version_override: Some(ComputeParametersVersion::Fsrs7),
                dynamic_desired_retention_enabled: false,
                historical_retention: 0.9,
                desired_retention: 0.9,
                dynamic_desired_retention_simulator_options:
                    DynamicDesiredRetentionSimulatorOptions::default(),
            })?;
            Ok(FsrsReviewPredictionContext::from_prepared(&prepared))
        })?;
        let expected_rows = fsrs_review_retrievability_cache_rows(
            &fsrs::DEFAULT_PARAMETERS,
            &context,
            include_validation_folds,
            None,
        )?;
        assert_eq!(
            expected_rows
                .iter()
                .filter(|row| row.sample_role == FsrsReviewRetrievabilitySampleRole::FinalFit)
                .count(),
            12
        );
        assert_eq!(
            expected_rows.iter().any(|row| {
                row.sample_role == FsrsReviewRetrievabilitySampleRole::ValidationFold
            }),
            include_validation_folds
        );

        backend.set_wants_abort()?;
        let stored = if include_validation_folds {
            backend.rebuild_fsrs_review_retrievability_cache()?
        } else {
            backend.compute_fsrs_review_retrievability_calibration(
                anki_proto::scheduler::ComputeFsrsReviewRetrievabilityCalibrationRequest {
                    params: fsrs::DEFAULT_PARAMETERS.to_vec(),
                    num_of_relearning_steps: 1,
                    include_same_day_reviews: Some(true),
                    include_validation_folds,
                    ..Default::default()
                },
            )?
        };
        assert_eq!(stored.val as usize, expected_rows.len());
        backend.with_col(|col| {
            let count: usize = col.storage.db.query_row(
                "SELECT count(*) FROM search_stats_fsrs_review_retrievability",
                [],
                |row| row.get(0),
            )?;
            assert_eq!(count, expected_rows.len());
            for expected in &expected_rows {
                let stored: (f32, String) = col.storage.db.query_row(
                    "SELECT prediction, source FROM search_stats_fsrs_review_retrievability
                         WHERE revlog_id = ? AND sample_role = ? AND fold_index = ?",
                    params![
                        expected.revlog_id,
                        expected.sample_role.as_str(),
                        expected.fold_index
                    ],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )?;
                assert_eq!(
                    stored,
                    (expected.prediction, "fsrs_calibration_recompute".into())
                );
            }
            Ok(())
        })?;
    }
    Ok(())
}

#[test]
#[ignore]
fn fsrs_optimize_cache_store_feature_benchmark() -> Result<()> {
    let Some((mut col, _tempdir, col_path)) =
        benchmark_collection_from_env("ANKI_FEATURE_BENCH_COLLECTION")?
    else {
        return Ok(());
    };
    let search = std::env::var("ANKI_FEATURE_BENCH_SEARCH").unwrap_or_default();
    let wal_path = benchmark_wal_path(&col_path);

    let prepare_started = Instant::now();
    let prepared = col.prepare_compute_params(PrepareComputeParamsInput {
        search: &search,
        ignore_revlogs_before: TimestampMillis(0),
        current_params: &fsrs::DEFAULT_PARAMETERS,
        num_of_relearning_steps: 1,
        include_same_day_reviews: Some(true),
        enable_scheduling_penalties: Some(false),
        model_version_override: Some(ComputeParametersVersion::Fsrs7),
        dynamic_desired_retention_enabled: false,
        historical_retention: 0.9,
        desired_retention: 0.9,
        dynamic_desired_retention_simulator_options:
            DynamicDesiredRetentionSimulatorOptions::default(),
    })?;
    let prepared_items = prepared.training.len();
    let prepared_targets = prepared.target_counts.total_targets;
    let eval_items = prepared.training.prefixes.clone();
    let fsrs_prediction_context = FsrsReviewPredictionContext::from_prepared(&prepared);
    let prepare_ms = prepare_started.elapsed().as_secs_f64() * 1000.0;

    let optimize_started = Instant::now();
    let output = compute_params_from_prepared(prepared, None, None, false)?;
    let optimize_ms = optimize_started.elapsed().as_secs_f64() * 1000.0;

    let eval_started = Instant::now();
    let eval = FSRS::new(&output.params)?.evaluate_from_card_prefixes(&eval_items, |_| true)?;
    let eval_ms = eval_started.elapsed().as_secs_f64() * 1000.0;

    let rows_started = Instant::now();
    let predictions = fsrs_review_retrievability_cache_rows(
        &output.params,
        &fsrs_prediction_context,
        true,
        None,
    )?;
    let rows_ms = rows_started.elapsed().as_secs_f64() * 1000.0;

    if predictions.is_empty() {
        println!(
            "fsrs_optimize_cache_store_feature_benchmark search={search:?} \
                 prepared_items={prepared_items} prepared_targets={prepared_targets} \
                 cache_rows=0 prepare_ms={prepare_ms:.3} optimize_ms={optimize_ms:.3} \
                 eval_ms={eval_ms:.3} log_loss={:.9} rmse_bins={:.9} rows_ms={rows_ms:.3}",
            eval.log_loss, eval.rmse_bins
        );
        return Ok(());
    }

    benchmark_checkpoint_truncate(&mut col)?;
    let legacy_started = Instant::now();
    let legacy_stored =
        benchmark_legacy_autocommit_fsrs_store(&mut col, &predictions, "fsrs_feature_bench")?;
    let legacy_ms = legacy_started.elapsed().as_secs_f64() * 1000.0;
    let legacy_wal_bytes = benchmark_file_size(&wal_path);

    benchmark_clear_fsrs_cache_rows(&mut col)?;
    benchmark_checkpoint_truncate(&mut col)?;
    let batched_started = Instant::now();
    let batched_stored = col
        .storage
        .set_fsrs_review_retrievability_predictions(&predictions, "fsrs_feature_bench")?;
    let batched_ms = batched_started.elapsed().as_secs_f64() * 1000.0;
    let batched_wal_bytes = benchmark_file_size(&wal_path);

    benchmark_checkpoint_truncate(&mut col)?;
    let repeated_started = Instant::now();
    let repeated_stored = col
        .storage
        .set_fsrs_review_retrievability_predictions(&predictions, "fsrs_feature_bench")?;
    let repeated_ms = repeated_started.elapsed().as_secs_f64() * 1000.0;
    let repeated_wal_bytes = benchmark_file_size(&wal_path);

    let legacy_total_ms = prepare_ms + optimize_ms + rows_ms + legacy_ms;
    let batched_total_ms = prepare_ms + optimize_ms + rows_ms + batched_ms;
    let repeated_total_ms = prepare_ms + optimize_ms + rows_ms + repeated_ms;

    println!(
        "fsrs_optimize_cache_store_feature_benchmark search={search:?} \
             prepared_items={prepared_items} prepared_targets={prepared_targets} \
             cache_rows={} prepare_ms={prepare_ms:.3} optimize_ms={optimize_ms:.3} \
             eval_ms={eval_ms:.3} log_loss={:.9} rmse_bins={:.9} rows_ms={rows_ms:.3} \
             legacy_stored={legacy_stored} legacy_store_ms={legacy_ms:.3} \
             legacy_wal_bytes={legacy_wal_bytes} batched_stored={batched_stored} \
             batched_store_ms={batched_ms:.3} batched_wal_bytes={batched_wal_bytes} \
             repeated_stored={repeated_stored} repeated_store_ms={repeated_ms:.3} \
             repeated_wal_bytes={repeated_wal_bytes} legacy_total_ms={legacy_total_ms:.3} \
             batched_total_ms={batched_total_ms:.3} repeated_total_ms={repeated_total_ms:.3}",
        predictions.len(),
        eval.log_loss,
        eval.rmse_bins
    );

    assert_eq!(legacy_stored, predictions.len());
    assert_eq!(batched_stored, predictions.len());
    assert_eq!(repeated_stored, predictions.len());
    Ok(())
}

#[test]
fn dynamic_desired_retention_calibration_keeps_weights_and_avg_drs() -> Result<()> {
    let calibration = dynamic_desired_retention_calibration_from_parts(
        vec![1.0; 15],
        [(0.0, Some(0.9)), (16.0, None), (64.0, Some(0.8))],
        [(0.0, 0.91), (64.0, 0.81)],
        [(16.0, 0.9), (64.0, 0.8)],
        DynamicDesiredRetentionBounds {
            retention_min: 0.75,
            retention_max: 0.95,
        },
    )?;

    assert_eq!(calibration.params, vec![1.0; 15]);
    assert_eq!(calibration.weights, vec![0.0, 64.0]);
    assert_eq!(calibration.avg_drs, vec![0.9, 0.8]);
    assert_eq!(calibration.fsrs_eq_weights, vec![0.0, 64.0]);
    assert_eq!(calibration.fsrs_eq_drs, vec![0.91, 0.81]);
    assert_eq!(calibration.fixed_target_weights, vec![16.0, 64.0]);
    assert_eq!(calibration.fixed_target_drs, vec![0.9, 0.8]);
    assert_eq!(calibration.retention_min, 0.75);
    assert_eq!(calibration.retention_max, 0.95);
    Ok(())
}

#[test]
fn dynamic_desired_retention_uses_default_bounds() -> Result<()> {
    let bounds = default_dynamic_desired_retention_bounds();

    assert_eq!(bounds.retention_min, DEFAULT_RETENTION_MIN);
    assert_eq!(bounds.retention_max, DEFAULT_RETENTION_MAX);
    Ok(())
}

#[test]
fn prepare_params_keeps_review_statistics_when_dynamic_retention_is_enabled() -> Result<()> {
    let mut col = Collection::new();
    crate::tests::NoteAdder::basic(&mut col).add(&mut col);
    let cid = col.get_first_card().id;
    let mut learning = revlog_for_card(cid.0, RevlogReviewKind::Learning, 10);
    learning.taken_millis = 70_000;
    let mut review = revlog_for_card(cid.0, RevlogReviewKind::Review, 5);
    review.taken_millis = 70_000;
    col.storage.add_revlog_entry(&learning, false)?;
    col.storage.add_revlog_entry(&review, false)?;

    let prepared = col.prepare_compute_params(PrepareComputeParamsInput {
        search: "",
        ignore_revlogs_before: 0.into(),
        current_params: &fsrs::DEFAULT_PARAMETERS,
        num_of_relearning_steps: 1,
        include_same_day_reviews: Some(true),
        enable_scheduling_penalties: Some(false),
        model_version_override: Some(ComputeParametersVersion::Fsrs7),
        dynamic_desired_retention_enabled: true,
        historical_retention: 0.9,
        desired_retention: 0.9,
        dynamic_desired_retention_simulator_options:
            DynamicDesiredRetentionSimulatorOptions::default(),
    })?;

    assert_eq!(prepared.simulator_config.deck_size, 1);
    assert!(prepared.simulator_config.review_rating_cost_fn.is_some());
    assert_ne!(
        prepared.simulator_config.state_rating_costs[1][2],
        SimulatorConfig::default().state_rating_costs[1][2]
    );
    Ok(())
}

#[test]
fn dynamic_desired_retention_simulator_uses_selected_slice_shape() {
    let mut card_one_learning = revlog(RevlogReviewKind::Learning, 10);
    card_one_learning.cid = CardId(1);
    let mut card_one_review = revlog(RevlogReviewKind::Review, 9);
    card_one_review.cid = CardId(1);
    let mut card_two_learning = revlog(RevlogReviewKind::Learning, 4);
    card_two_learning.cid = CardId(2);
    let mut card_two_review = revlog(RevlogReviewKind::Review, 2);
    card_two_review.cid = CardId(2);
    let mut config = SimulatorConfig::default();

    shape_simulator_config_for_dynamic_desired_retention(
        &mut config,
        &[
            card_one_learning,
            card_one_review,
            card_two_learning,
            card_two_review,
        ],
        NEXT_DAY_AT.0,
        DynamicDesiredRetentionSimulatorOptions::default(),
    )
    .unwrap();

    assert_eq!(config.deck_size, 2);
    assert_eq!(config.learn_span, 2);
    assert_eq!(config.learn_limit, 1);
    assert_eq!(config.review_limit, DYNAMIC_DR_DEFAULT_REVIEW_LIMIT);
    assert_eq!(
        config.max_cost_perday,
        DYNAMIC_DR_DEFAULT_MAX_COST_PERDAY_MINUTES * 60.0
    );
}

#[test]
fn dynamic_desired_retention_simulator_uses_limit_overrides() {
    let mut card_learning = revlog(RevlogReviewKind::Learning, 10);
    card_learning.cid = CardId(1);
    let mut config = SimulatorConfig::default();

    shape_simulator_config_for_dynamic_desired_retention(
        &mut config,
        &[card_learning],
        NEXT_DAY_AT.0,
        DynamicDesiredRetentionSimulatorOptions {
            review_limit: Some(123),
            max_cost_perday_minutes: Some(45.0),
        },
    )
    .unwrap();

    assert_eq!(config.review_limit, 123);
    assert_eq!(config.max_cost_perday, 45.0 * 60.0);
}

#[test]
fn dynamic_desired_retention_installs_review_time_cost_fn() -> Result<()> {
    let mut config = SimulatorConfig {
        state_rating_costs: [
            [1.0, 2.0, 3.0, 4.0],
            [11.0, 12.0, 13.0, 14.0],
            [21.0, 22.0, 23.0, 24.0],
        ],
        ..Default::default()
    };

    install_dynamic_desired_retention_review_time_cost_fn(
        &mut config,
        &[],
        &fsrs::DEFAULT_PARAMETERS,
        NEXT_DAY_AT,
    )?;

    let cost_fn = config.review_rating_cost_fn.as_ref().unwrap();
    assert_eq!(cost_fn(&fsrs::Card::default(), 3, 0.8), 13.0);
    Ok(())
}

#[macro_export]
macro_rules! fsrs_items {
    ($($reviews:expr),*) => {
        Some(vec![
            $(
                FSRSItem {
                    reviews: $reviews.to_vec()
                }
            ),*
        ])
    };
}

#[test]
fn delta_t_is_correct() -> Result<()> {
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 1),
                revlog(RevlogReviewKind::Review, 0)
            ],
            true,
        ),
        fsrs_items!([review(0), review(1)])
    );
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 15),
                revlog(RevlogReviewKind::Learning, 13),
                revlog(RevlogReviewKind::Review, 10),
                revlog(RevlogReviewKind::Review, 5)
            ],
            true,
        ),
        fsrs_items!(
            [review(0), review(2)],
            [review(0), review(2), review(3)],
            [review(0), review(2), review(3), review(5)]
        )
    );
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 15),
                revlog(RevlogReviewKind::Learning, 13),
            ],
            true,
        ),
        fsrs_items!([review(0), review(2),])
    );
    Ok(())
}

#[test]
fn card_ids_align_with_sorted_training_items() {
    let training_items = fsrs_items_for_training(
        vec![
            revlog_for_card(1, RevlogReviewKind::Learning, 10),
            revlog_for_card(1, RevlogReviewKind::Review, 7),
            revlog_for_card(1, RevlogReviewKind::Review, 1),
            revlog_for_card(2, RevlogReviewKind::Learning, 9),
            revlog_for_card(2, RevlogReviewKind::Review, 8),
        ],
        NEXT_DAY_AT,
        0.into(),
        true,
    );

    assert_eq!(training_items.card_ids.as_deref(), Some(&[2, 1, 1][..]));
    assert_eq!(
        training_items
            .items
            .iter()
            .map(|item| item.reviews.len())
            .collect_vec(),
        vec![2, 2, 3]
    );
}

#[test]
fn cram_is_filtered() {
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 10),
                revlog(RevlogReviewKind::Review, 9),
                revlog(RevlogReviewKind::Filtered, 7),
                revlog(RevlogReviewKind::Review, 4),
            ],
            true,
        ),
        fsrs_items!([review(0), review(1)], [review(0), review(1), review(5)])
    );
}

#[test]
fn set_due_date_is_filtered() {
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 10),
                revlog(RevlogReviewKind::Review, 9),
                RevlogEntry {
                    ease_factor: 100,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
                revlog(RevlogReviewKind::Review, 4),
            ],
            true,
        ),
        fsrs_items!([review(0), review(1)], [review(0), review(1), review(5)])
    );
}

#[test]
fn card_reset_drops_all_previous_history() {
    // If Reset comes in between two Learn entries, only the ones after the Reset
    // are used.
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 10),
                RevlogEntry {
                    ease_factor: 0,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
                revlog(RevlogReviewKind::Learning, 4),
                revlog(RevlogReviewKind::Review, 0),
            ],
            true,
        ),
        fsrs_items!([review(0), review(4)])
    );
    // Return None if Reset is the last entry or is followed by only manual entries.
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 10),
                revlog(RevlogReviewKind::Review, 9),
                RevlogEntry {
                    ease_factor: 0,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
                RevlogEntry {
                    ease_factor: 100,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
            ],
            false,
        ),
        None,
    );
    // If non-learning user-graded entries are found after Reset, return None during
    // training but return the remaining entries during memory state calculation.
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Learning, 10),
                revlog(RevlogReviewKind::Review, 9),
                RevlogEntry {
                    ease_factor: 0,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
                revlog(RevlogReviewKind::Review, 1),
                revlog(RevlogReviewKind::Relearning, 0),
            ],
            true,
        ),
        None,
    );
    assert_eq!(
        convert(
            &[
                revlog(RevlogReviewKind::Review, 9),
                RevlogEntry {
                    ease_factor: 0,
                    ..revlog(RevlogReviewKind::Manual, 7)
                },
                revlog(RevlogReviewKind::Review, 1),
                revlog(RevlogReviewKind::Relearning, 0),
            ],
            false,
        ),
        fsrs_items!([review(0), review(1)])
    );
}

#[test]
fn coerce_computed_params_prefers_computed_when_matches_selected_family() {
    let current = vec![1.0; 21];
    let computed = vec![2.0; 34];
    assert_eq!(
        coerce_computed_params_to_selected_version(
            ComputeParametersVersion::Fsrs7,
            &current,
            computed.clone()
        ),
        computed
    );
}

#[test]
fn coerce_computed_params_keeps_computed_when_lengths_match() {
    let current = vec![1.0; 21];
    let computed = vec![2.0; 21];
    assert_eq!(
        coerce_computed_params_to_selected_version(
            ComputeParametersVersion::Fsrs6,
            &current,
            computed.clone()
        ),
        computed
    );
}

#[test]
fn coerce_computed_params_falls_back_to_current_when_computed_invalid_for_selected_family() {
    let current = vec![1.0; 34];
    let computed = vec![2.0; 21];
    assert_eq!(
        coerce_computed_params_to_selected_version(
            ComputeParametersVersion::Fsrs7,
            &current,
            computed
        ),
        current
    );
}

#[test]
fn single_learning_step_skipped_when_training() {
    assert_eq!(
        convert(&[revlog(RevlogReviewKind::Learning, 1),], true),
        None,
    );
    assert_eq!(
        convert(&[revlog(RevlogReviewKind::Learning, 1),], false),
        fsrs_items!([review(0)])
    );
}

#[test]
fn fsrs7_training_includes_same_day_only_targets() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 1),
        revlog(RevlogReviewKind::Review, 1),
        revlog(RevlogReviewKind::Review, 1),
    ];
    assert_eq!(
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs6),
        None
    );
    assert_eq!(
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs7),
        Some(vec![
            FSRSItem {
                reviews: vec![review(0), review_f(1.0 / 86_400_000.0)],
            },
            FSRSItem {
                reviews: vec![
                    review(0),
                    review_f(1.0 / 86_400_000.0),
                    review_f(1.0 / 86_400_000.0),
                ],
            },
        ])
    );
}

#[test]
fn fsrs7_training_can_ignore_same_day_targets_with_override() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 1),
        revlog(RevlogReviewKind::Review, 1),
        revlog(RevlogReviewKind::Review, 1),
    ];
    assert_eq!(
        convert_with_model_and_override(
            revlogs,
            true,
            ComputeParametersVersion::Fsrs7,
            Some(false),
        ),
        None
    );
}

#[test]
fn fsrs6_training_ignores_same_day_true_override() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 1),
        revlog(RevlogReviewKind::Review, 1),
        revlog(RevlogReviewKind::Review, 1),
    ];
    assert_eq!(
        convert_with_model_and_override(revlogs, true, ComputeParametersVersion::Fsrs6, Some(true),),
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs6)
    );
}

#[test]
fn fsrs7_training_toggle_true_path_is_unchanged() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 1),
        revlog(RevlogReviewKind::Review, 1),
        revlog(RevlogReviewKind::Review, 1),
    ];
    assert_eq!(
        convert_with_model_and_override(revlogs, true, ComputeParametersVersion::Fsrs7, Some(true),),
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs7)
    );
}

#[test]
fn filtered_empty_dataset_returns_not_enough_data() {
    let filtered = filter_non_same_day_evaluation_targets(vec![FSRSItem {
        reviews: vec![review(0), review_f(0.5)],
    }]);
    assert!(filtered.is_empty());
    let err = evaluate_with_time_series_splits(
        ComputeParametersInput {
            training_config: None,
            train_set: filtered,
            card_ids: None,
            progress: None,
            enable_short_term: true,
            enable_sched_penalties: true,
            model_version: ComputeParametersVersion::Fsrs7,
            num_relearning_steps: Some(1),
        },
        |_| true,
    )
    .unwrap_err();
    assert!(matches!(err, fsrs::FSRSError::NotEnoughData));
}

#[test]
fn health_check_adjustment_uses_filtered_target_counts() {
    let mut items = vec![];
    for _ in 0..19 {
        items.push(FSRSItem {
            reviews: vec![review(0), review(2)],
        });
    }
    items.push(FSRSItem {
        reviews: vec![
            review(0),
            FSRSReview {
                rating: 1,
                delta_t: 2.0,
            },
        ],
    });
    for _ in 0..4 {
        items.push(FSRSItem {
            reviews: vec![
                review(0),
                FSRSReview {
                    rating: 1,
                    delta_t: 0.5,
                },
            ],
        });
    }

    let filtered = filter_non_same_day_evaluation_targets(items.clone());
    assert_eq!(filtered.len(), 20);
    let eval = ModelEvaluation {
        log_loss: 0.3,
        rmse_bins: 1.0,
    };
    assert!(HealthCheckTargets::from_items(&items).passed(eval));
    assert!(!HealthCheckTargets::from_items(&filtered).passed(eval));
}

#[test]
fn fsrs7_training_keeps_same_day_targets_after_long_term_review() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 3),
        revlog(RevlogReviewKind::Review, 2),
        revlog(RevlogReviewKind::Review, 2),
    ];
    assert_eq!(
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs6),
        fsrs_items!([review(0), review(1)])
    );
    assert_eq!(
        convert_with_model(revlogs, true, ComputeParametersVersion::Fsrs7),
        Some(vec![
            FSRSItem {
                reviews: vec![review(0), review(1)],
            },
            FSRSItem {
                reviews: vec![review(0), review(1), review_f(1.0 / 86_400_000.0)],
            },
        ])
    );
}

#[test]
fn fsrs_items_for_training_keeps_items_without_long_term_review_for_fsrs7() {
    let revlogs = vec![
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Learning, 1)
        },
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Review, 1)
        },
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Review, 1)
        },
    ];
    let items = fsrs_items_for_training(
        revlogs,
        NEXT_DAY_AT,
        TimestampMillis(0),
        include_same_day_training_entries(ComputeParametersVersion::Fsrs7, None),
    );
    assert_eq!(
        items.items,
        vec![
            FSRSItem {
                reviews: vec![review(0), review_f(1.0 / 86_400_000.0)],
            },
            FSRSItem {
                reviews: vec![
                    review(0),
                    review_f(1.0 / 86_400_000.0),
                    review_f(1.0 / 86_400_000.0),
                ],
            },
        ]
    );
    assert_eq!(items.card_ids, Some(vec![1, 1]));
}

#[test]
fn fsrs_items_for_training_reports_long_and_same_day_target_counts() {
    let revlogs = vec![
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Learning, 3)
        },
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Review, 2)
        },
        RevlogEntry {
            cid: CardId(1),
            ..revlog(RevlogReviewKind::Review, 2)
        },
    ];
    let fsrs6_items = fsrs_items_for_training(
        revlogs.clone(),
        NEXT_DAY_AT,
        TimestampMillis(0),
        include_same_day_training_entries(ComputeParametersVersion::Fsrs6, None),
    );
    let fsrs6_counts = fsrs6_items.target_counts();
    assert_eq!(fsrs6_counts.total_targets, 1);
    assert_eq!(fsrs6_counts.long_term_targets, 1);
    assert_eq!(fsrs6_counts.short_term_targets, 0);

    let fsrs7_items = fsrs_items_for_training(
        revlogs,
        NEXT_DAY_AT,
        TimestampMillis(0),
        include_same_day_training_entries(ComputeParametersVersion::Fsrs7, None),
    );
    let fsrs7_counts = fsrs7_items.target_counts();
    assert_eq!(fsrs7_counts.total_targets, 2);
    assert_eq!(fsrs7_counts.long_term_targets, 1);
    assert_eq!(fsrs7_counts.short_term_targets, 1);
}

#[test]
fn fsrs7_same_day_delta_uses_fractional_elapsed_time() {
    let base = days_ago_ms(1).0 + 3_600_000;
    let revlogs = vec![
        RevlogEntry {
            id: RevlogId(base),
            ..revlog(RevlogReviewKind::Learning, 1)
        },
        RevlogEntry {
            id: RevlogId(base + 3_600_000),
            ..revlog(RevlogReviewKind::Review, 1)
        },
    ];
    let converted = convert_with_model(&revlogs, true, ComputeParametersVersion::Fsrs7).unwrap();
    let delta = converted[0].reviews[1].delta_t;
    assert!(delta > 0.0);
    assert!((delta - (1.0 / 24.0)).abs() < 1e-6);
}

#[test]
fn fsrs7_same_day_delta_is_positive_when_timestamps_equal() {
    let base = days_ago_ms(1).0;
    let revlogs = vec![
        RevlogEntry {
            id: RevlogId(base),
            ..revlog(RevlogReviewKind::Learning, 1)
        },
        RevlogEntry {
            id: RevlogId(base),
            ..revlog(RevlogReviewKind::Review, 1)
        },
    ];
    let converted = convert_with_model(&revlogs, true, ComputeParametersVersion::Fsrs7).unwrap();
    assert!(converted[0].reviews[1].delta_t > 0.0);
}

#[test]
fn fsrs7_interday_delta_uses_fractional_elapsed_time() {
    let revlogs = vec![
        RevlogEntry {
            id: RevlogId(days_ago_ms(3).0),
            ..revlog(RevlogReviewKind::Learning, 3)
        },
        RevlogEntry {
            // 0.5 day after the D-1 boundary -> elapsed days differs from elapsed timestamp.
            id: RevlogId(days_ago_ms(1).0 + 43_200_000),
            ..revlog(RevlogReviewKind::Review, 1)
        },
    ];
    let converted6 = convert_with_model(&revlogs, true, ComputeParametersVersion::Fsrs6).unwrap();
    let converted7 = convert_with_model(&revlogs, true, ComputeParametersVersion::Fsrs7).unwrap();
    assert_eq!(converted6[0].reviews[1].delta_t, 3.0);
    assert!((converted7[0].reviews[1].delta_t - 2.5).abs() < 1e-6);
}

#[test]
fn scheduling_penalties_default_to_enabled_only_for_fsrs7() {
    use ComputeParametersVersion::Fsrs6;
    use ComputeParametersVersion::Fsrs7;

    assert!(super::scheduling_penalties_enabled(Fsrs7, None));
    assert!(!super::scheduling_penalties_enabled(Fsrs6, None));
    assert!(!super::scheduling_penalties_enabled(Fsrs7, Some(false)));
}

#[test]
fn resolved_model_version_prefers_override() {
    assert_eq!(
        super::resolved_model_version(&[0.0; 21], Some(ComputeParametersVersion::Fsrs7)),
        ComputeParametersVersion::Fsrs7
    );
    assert_eq!(
        super::resolved_model_version(&[0.0; 34], Some(ComputeParametersVersion::Fsrs6)),
        ComputeParametersVersion::Fsrs6
    );
}

#[test]
fn resolved_model_version_falls_back_to_param_length() {
    assert_eq!(
        super::resolved_model_version(&[0.0; 34], None),
        ComputeParametersVersion::Fsrs7
    );
    assert_eq!(
        super::resolved_model_version(&[0.0; 21], None),
        ComputeParametersVersion::Fsrs6
    );
}

#[test]
fn ignores_cards_before_ignore_before_date_when_training() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 10),
        revlog(RevlogReviewKind::Learning, 8),
    ];
    // | = Ignore before
    // L = learning step
    // L L |
    assert_eq!(convert_ignore_before(revlogs, true, days_ago_ms(7)), None);
    // L | L
    assert_eq!(convert_ignore_before(revlogs, true, days_ago_ms(9)), None);
    // L (|L) (exact same millisecond)
    assert_eq!(
        convert_ignore_before(revlogs, true, days_ago_ms(10)),
        convert(revlogs, true)
    );
    // | L L
    assert_eq!(
        convert_ignore_before(revlogs, true, days_ago_ms(11)),
        convert(revlogs, true)
    );
}

#[test]
fn partially_ignored_learning_steps_terminate_training() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 10),
        revlog(RevlogReviewKind::Learning, 8),
        revlog(RevlogReviewKind::Review, 6),
    ];
    // | = Ignore before
    // L = learning step
    // L | L R
    assert_eq!(convert_ignore_before(revlogs, true, days_ago_ms(9)), None);
}

#[test]
fn skip_initial_relearning_steps() {
    let revlogs = &[
        revlog(RevlogReviewKind::Review, 10),
        RevlogEntry {
            button_chosen: 1, // Again
            interval: -600,
            ..revlog(RevlogReviewKind::Review, 8)
        },
        revlog(RevlogReviewKind::Relearning, 8),
        revlog(RevlogReviewKind::Review, 6),
    ];
    // | = Ignore before
    // A = Again
    // X = Relearning
    // R | A X R
    assert_eq!(
        convert_ignore_before(revlogs, false, days_ago_ms(9)),
        fsrs_items!([review(0), review(2)])
    );
}

#[test]
fn ignore_before_date_between_learning_steps_when_reviewing() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 10),
        revlog(RevlogReviewKind::Learning, 8),
        revlog(RevlogReviewKind::Review, 2),
    ];
    // L | L R
    assert_ne!(
        convert_ignore_before(revlogs, false, days_ago_ms(9)),
        convert(revlogs, false)
    );
    assert_eq!(
        convert_ignore_before(revlogs, false, days_ago_ms(9))
            .unwrap()
            .last()
            .unwrap()
            .reviews
            .len(),
        2
    );
    // | L L R
    assert_eq!(
        convert_ignore_before(revlogs, false, days_ago_ms(11)),
        convert(revlogs, false)
    );
}

#[test]
fn handle_ignore_before_when_no_learning_steps() {
    let revlogs = &[
        revlog(RevlogReviewKind::Review, 10),
        revlog(RevlogReviewKind::Review, 8),
        revlog(RevlogReviewKind::Review, 6),
    ];
    // R | R R
    assert_eq!(
        convert_ignore_before(revlogs, false, days_ago_ms(9))
            .unwrap()
            .last()
            .unwrap()
            .reviews
            .len(),
        2
    );
}

#[test]
fn ignore_before_after_last_revlog_entry() {
    let revlogs = &[
        revlog(RevlogReviewKind::Learning, 10),
        revlog(RevlogReviewKind::Review, 6),
    ];
    // L R |
    assert_eq!(convert_ignore_before(revlogs, false, days_ago_ms(4)), None);
}

#[test]
fn training_search_uses_override_when_non_empty() {
    assert_eq!(
        super::evaluation::training_search("deck:train", Some("deck:eval")),
        "deck:eval"
    );
    assert_eq!(
        super::evaluation::training_search("deck:train", Some("   deck:eval2  ")),
        "deck:eval2"
    );
}

#[test]
fn training_search_falls_back_to_search_when_empty() {
    assert_eq!(
        super::evaluation::training_search("deck:train", None),
        "deck:train"
    );
    assert_eq!(
        super::evaluation::training_search("deck:train", Some("   ")),
        "deck:train"
    );
}

#[test]
fn external_evaluation_is_enabled_only_for_different_searches() {
    assert!(super::evaluation::uses_external_evaluation(
        "preset:vocabulary rated:1",
        "preset:vocabulary"
    ));
    assert!(!super::evaluation::uses_external_evaluation(
        "preset:vocabulary",
        "preset:vocabulary"
    ));
}

#[test]
fn external_target_evaluation_rejects_empty_sets() {
    let err = super::evaluation::evaluate_from_training_to_external_targets(
        ComputeParametersInput {
            training_config: None,
            train_set: vec![],
            card_ids: None,
            progress: None,
            enable_short_term: true,
            enable_sched_penalties: true,
            model_version: ComputeParametersVersion::Fsrs6,
            num_relearning_steps: Some(1),
        },
        vec![FSRSItem {
            reviews: vec![review(0), review(2)],
        }],
    )
    .unwrap_err();
    assert!(matches!(
        err,
        AnkiError::FsrsInsufficientData | AnkiError::FsrsInsufficientReviews { .. }
    ));
}

#[test]
fn external_target_evaluation_rejects_empty_evaluation_set() {
    let err = super::evaluation::evaluate_from_training_to_external_targets(
        ComputeParametersInput {
            training_config: None,
            train_set: vec![FSRSItem {
                reviews: vec![review(0), review(2)],
            }],
            card_ids: None,
            progress: None,
            enable_short_term: true,
            enable_sched_penalties: true,
            model_version: ComputeParametersVersion::Fsrs6,
            num_relearning_steps: Some(1),
        },
        vec![],
    )
    .unwrap_err();
    assert!(matches!(
        err,
        AnkiError::FsrsInsufficientData | AnkiError::FsrsInsufficientReviews { .. }
    ));
}
