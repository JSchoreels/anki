// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::path::Path;
use std::path::PathBuf;
use std::sync::atomic::AtomicI32;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Instant;

use rusqlite::params;
use rusqlite::trace::TraceEvent;
use rusqlite::trace::TraceEventCodes;
use rusqlite::StatementStatus;
use tempfile::tempdir;
use tempfile::TempDir;

use super::*;
use crate::collection::Collection;
use crate::collection::CollectionBuilder;

fn temp_collection(name: &str) -> Result<(Collection, TempDir, PathBuf)> {
    let tempdir = tempdir()?;
    let col_path = tempdir.path().join(format!("{name}.anki2"));
    let mut builder = CollectionBuilder::new(&col_path);
    builder.with_desktop_media_paths();
    let col = builder.build()?;
    Ok((col, tempdir, col_path))
}

#[test]
fn calibration_folds_follow_graph_role_precedence() -> Result<()> {
    let (col, _dir, _) = temp_collection("calibration-folds")?;
    let storage = &col.storage;
    storage.ensure_fsrs_review_retrievability_cache_schema()?;
    storage.ensure_rwkv_review_retrievability_cache_schema()?;
    storage.db.execute_batch(
        "insert into search_stats_fsrs_review_retrievability values
           (1000, 0.5, 'test', 10, 'final_fit', -1),
           (1000, 0.5, 'test', 10, 'validation_fold', 2),
           (2000, 0.5, 'test', 10, 'validation_fold', 3),
           (2000, 0.5, 'test', 11, 'post_optimization', -1),
           (3000, 0.5, 'test', 12, 'validation_fold', 4),
           (4000, 0.5, 'test', 13, 'validation_fold', 1);
         insert into search_stats_rwkv_review_retrievability
           (revlog_id, prediction, source, updated_at, sample_role, fold_index) values
           (1000, 0.5, 'test', 10, 'test_fold', 2),
           (1000, 0.5, 'unrelated', 11, 'final_fit', -1),
           (2000, 0.5, 'test', 10, 'test_fold', 3),
           (2000, 0.5, 'rwkv_calibration_train', 11, 'final_fit', -1);",
    )?;
    assert_eq!(
        storage.active_fsrs_validation_folds(3000)?,
        HashMap::from([(1000, 2), (3000, 4)])
    );
    assert_eq!(
        storage.active_rwkv_test_folds(3000)?,
        HashMap::from([(1000, 2)])
    );
    Ok(())
}

#[test]
fn calibration_folds_avoid_repeated_scans_with_stale_statistics() -> Result<()> {
    let (mut col, _dir, _) = temp_collection("calibration-stale-stats")?;
    let storage = &mut col.storage;
    storage.ensure_fsrs_review_retrievability_cache_schema()?;
    // Analyze a tiny cache, then repopulate it as Prepare Calibration Data does.
    storage.db.execute_batch(
        "insert into search_stats_fsrs_review_retrievability values
           (1, 0.5, 'test', 10, 'final_fit', -1);
         analyze retrievability_cache;
         with recursive reviews(id) as (
           values(1) union all select id + 1 from reviews where id < 256
         )
         insert into search_stats_fsrs_review_retrievability
           select id, 0.5, 'test', 10, 'validation_fold', id % 5 from reviews;",
    )?;

    let steps = Arc::new(AtomicI32::new(0));
    let counter = Arc::clone(&steps);
    storage.db.trace_v2(
        TraceEventCodes::SQLITE_TRACE_PROFILE,
        Some(move |event: TraceEvent<'_>| {
            if let TraceEvent::Profile(stmt, _) = event {
                counter.fetch_add(stmt.get_status(StatementStatus::VmStep), Ordering::Relaxed);
            }
        }),
    )?;
    let folds = storage.active_fsrs_validation_folds(256)?;
    assert_eq!(folds, (1..=256).map(|id| (id, (id % 5) as u32)).collect());
    // Allow ample room for plan changes, but reject a full scan per fold.
    let steps = steps.load(Ordering::Relaxed);
    assert!((1..100_000).contains(&steps), "SQLite took {steps} steps");
    Ok(())
}

#[test]
fn historical_review_count_filters_by_original_deck_and_latest_start() -> Result<()> {
    let (col, _dir, _) = temp_collection("historical-count")?;
    let storage = &col.storage;
    storage.db.execute_batch(
        "insert into cards values (1, 1, 22, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0, 11, 0, '');
         insert into revlog values
           (10, 1, 0, 3, 0, 0, 2500, 500, 0),
           (20, 1, 0, 3, 0, 0, 2500, 500, 1),
           (30, 1, 0, 3, 0, 0, 2500, 500, 0),
           (40, 1, 0, 3, 0, 0, 2500, 500, 1),
           (50, 2, 0, 3, 0, 0, 2500, 500, 0);",
    )?;
    assert_eq!(storage.rwkv_historical_review_count(20, &[])?, 0);
    assert_eq!(storage.rwkv_historical_review_count(30, &[11])?, 1);
    assert_eq!(storage.rwkv_historical_review_count(50, &[22])?, 0);
    assert_eq!(storage.rwkv_historical_review_count(50, &[])?, 2);
    Ok(())
}

fn fsrs_cache_rows(count: usize, offset: i64) -> Vec<FsrsReviewRetrievabilityCacheRow> {
    (0..count)
        .map(|index| FsrsReviewRetrievabilityCacheRow {
            revlog_id: RevlogId(offset + index as i64 + 1),
            prediction: (index % 100) as f32 / 100.0,
            sample_role: FsrsReviewRetrievabilitySampleRole::FinalFit,
            fold_index: -1,
        })
        .collect()
}

fn count_fsrs_cache_rows(storage: &SqliteStorage) -> Result<usize> {
    storage
        .db
        .query_row(
            &format!("SELECT count() FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE}"),
            [],
            |row| row.get::<_, usize>(0),
        )
        .map_err(Into::into)
}

fn clear_fsrs_cache_rows(storage: &SqliteStorage) -> Result<()> {
    storage.db.execute_batch(&format!(
        "DELETE FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE};"
    ))?;
    Ok(())
}

fn checkpoint_truncate(storage: &SqliteStorage) -> Result<()> {
    storage
        .db
        .execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
    Ok(())
}

fn wal_path(path: &Path) -> PathBuf {
    let mut wal = path.as_os_str().to_os_string();
    wal.push("-wal");
    wal.into()
}

fn file_size(path: &Path) -> u64 {
    std::fs::metadata(path)
        .map(|metadata| metadata.len())
        .unwrap_or(0)
}

fn sidecar_table_exists(storage: &SqliteStorage, table: &str) -> Result<bool> {
    storage
        .db
        .prepare(&format!(
            "SELECT null FROM {RETRIEVABILITY_CACHE_DB_SCHEMA}.sqlite_master \
             WHERE type = 'table' AND name = ?"
        ))?
        .exists([table])
        .map_err(Into::into)
}

#[test]
fn retrievability_cache_tables_are_external_to_collection_db() -> Result<()> {
    let (col, _tempdir, col_path) = temp_collection("external-retrievability-cache")?;
    let rows = fsrs_cache_rows(1, 0);

    col.storage
        .set_fsrs_review_retrievability_predictions(&rows, "test")?;
    col.storage
        .set_rwkv_review_retrievability_prediction(RevlogId(1), 0.42, "rwkv_review")?;

    assert!(!col
        .storage
        .main_table_exists(FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE)?);
    assert!(!col
        .storage
        .main_table_exists(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE)?);
    assert!(sidecar_table_exists(
        &col.storage,
        FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE
    )?);
    assert!(sidecar_table_exists(
        &col.storage,
        RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE
    )?);
    assert!(super::super::sqlite::retrievability_cache_path(&col_path).exists());
    assert_eq!(count_fsrs_cache_rows(&col.storage)?, 1);

    let rwkv_count: usize = col.storage.db.query_row(
        &format!("SELECT count() FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}"),
        [],
        |row| row.get(0),
    )?;
    assert_eq!(rwkv_count, 1);
    Ok(())
}

#[test]
fn retrievability_cache_relocation_preserves_wal_predictions() -> Result<()> {
    let (col, source_dir, col_path) = temp_collection("collection")?;
    let cache_path = super::super::sqlite::retrievability_cache_path(&col_path);
    drop(col);
    let old_path = source_dir
        .path()
        .join("collection.retrievability-cache.sqlite");
    std::fs::rename(&cache_path, &old_path)?;
    let old_db = rusqlite::Connection::open(&old_path)?;
    old_db.execute_batch(&format!(
        "PRAGMA journal_mode = WAL; PRAGMA wal_autocheckpoint = 0;
         INSERT INTO {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} VALUES (1, 0.7, 'test', 0, 'final_fit', -1);
         INSERT INTO {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} VALUES (1, 0.6, 'rwkv_review', 0, 'post_optimization', -1);"
    ))?;
    // Snapshot a committed WAL before the source connection checkpoints it.
    let target_dir = tempdir()?;
    let target_col = target_dir.path().join("collection.anki2");
    std::fs::copy(&col_path, &target_col)?;
    let target_old = target_dir
        .path()
        .join("collection.retrievability-cache.sqlite");
    std::fs::copy(&old_path, &target_old)?;
    std::fs::copy(wal_path(&old_path), wal_path(&target_old))?;
    let mut builder = CollectionBuilder::new(&target_col);
    builder.with_desktop_media_paths();
    let col = builder.build()?;
    let target_cache = super::super::sqlite::retrievability_cache_path(&target_col);
    assert_eq!(
        target_cache,
        target_dir
            .path()
            .join("rwkv-state-cache/collection.retrievability-cache.sqlite")
    );
    assert!(target_cache.exists());
    assert!(!target_old.exists());
    assert!(!wal_path(&target_old).exists());
    assert_eq!(count_fsrs_cache_rows(&col.storage)?, 1);
    let prediction: f64 = col.storage.db.query_row(
        &format!("SELECT prediction FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}"),
        [],
        |row| row.get(0),
    )?;
    assert_eq!(prediction, 0.6);
    Ok(())
}

#[test]
fn clear_review_retrievability_cache_clears_both_models() -> Result<()> {
    let (col, _dir, _path) = temp_collection("clear-cache")?;
    col.storage
        .set_fsrs_review_retrievability_predictions(&fsrs_cache_rows(2, 0), "test")?;
    col.storage
        .set_rwkv_review_retrievability_prediction(RevlogId(1), 0.7, "rwkv_review")?;
    col.storage
        .db
        .execute_batch("INSERT INTO revlog VALUES (1, 1, 0, 3, 1, 0, 2500, 1000, 1)")?;
    col.storage.clear_review_retrievability_cache()?;
    assert_eq!(count_fsrs_cache_rows(&col.storage)?, 0);
    let rwkv_count: usize = col.storage.db.query_row(
        &format!("SELECT count() FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}"),
        [],
        |row| row.get(0),
    )?;
    assert_eq!(rwkv_count, 0);
    let reviews: usize =
        col.storage
            .db
            .query_row("SELECT count() FROM revlog WHERE ease = 3", [], |row| {
                row.get(0)
            })?;
    assert_eq!(reviews, 1);
    Ok(())
}

#[test]
fn legacy_main_retrievability_cache_tables_migrate_to_sidecar() -> Result<()> {
    let (col, _tempdir, col_path) = temp_collection("migrate-retrievability-cache")?;
    col.storage.db.execute_batch(&format!(
        "
        CREATE TABLE main.{FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} (
            revlog_id INTEGER NOT NULL,
            prediction REAL NOT NULL,
            source TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            sample_role TEXT NOT NULL DEFAULT 'final_fit',
            fold_index INTEGER NOT NULL DEFAULT -1,
            PRIMARY KEY (revlog_id, sample_role, fold_index, source)
        );
        INSERT INTO main.{FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE}
            (revlog_id, prediction, source, updated_at, sample_role, fold_index)
        VALUES (1, 0.25, 'legacy_fsrs', 123, 'validation_fold', 2);
        CREATE TABLE main.{RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} (
            revlog_id INTEGER NOT NULL,
            prediction REAL NOT NULL,
            source TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            sample_role TEXT NOT NULL DEFAULT 'final_fit',
            fold_index INTEGER NOT NULL DEFAULT -1,
            PRIMARY KEY (revlog_id, sample_role, fold_index, source)
        );
        INSERT INTO main.{RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
            (revlog_id, prediction, source, updated_at, sample_role, fold_index)
        VALUES (2, 0.75, 'legacy_rwkv', 456, 'test_fold', 0);
        "
    ))?;
    col.storage
        .set_schema_modified_time(TimestampMillis(1_000))?;
    col.storage.set_last_sync(TimestampMillis(1_000))?;
    col.close(None)?;

    let mut builder = CollectionBuilder::new(&col_path);
    builder.with_desktop_media_paths();
    let col = builder.build()?;

    assert!(!col
        .storage
        .main_table_exists(FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE)?);
    assert!(!col
        .storage
        .main_table_exists(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE)?);
    assert!(col
        .storage
        .get_collection_timestamps()?
        .schema_changed_since_sync());
    assert!(col
        .storage
        .review_retrievability_cache_cleanup_full_sync_marked()?);

    let fsrs: (f64, String, i64) = col.storage.db.query_row(
        &format!(
            "SELECT prediction, sample_role, fold_index \
             FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = 1"
        ),
        [],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    assert_eq!(fsrs, (0.25, "validation_fold".to_string(), 2));

    let rwkv: (f64, String, i64) = col.storage.db.query_row(
        &format!(
            "SELECT prediction, sample_role, fold_index \
             FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = 2"
        ),
        [],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    assert_eq!(rwkv, (0.75, "test_fold".to_string(), 0));
    Ok(())
}

fn legacy_autocommit_fsrs_insert(
    storage: &SqliteStorage,
    rows: &[FsrsReviewRetrievabilityCacheRow],
    source: &str,
) -> Result<usize> {
    storage.ensure_fsrs_review_retrievability_cache_schema()?;
    let updated_at = TimestampMillis::now().0;
    let mut stored = 0;
    let mut stmt = storage.db.prepare_cached(&format!(
        "
        INSERT OR REPLACE INTO {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE}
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
fn fsrs_retrievability_cache_batch_works_inside_transaction() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("fsrs-cache-transaction")?;
    let rows = fsrs_cache_rows(3, 0);

    col.storage.begin_trx()?;
    let stored = col
        .storage
        .set_fsrs_review_retrievability_predictions(&rows, "test")?;
    col.storage.commit_trx()?;

    assert_eq!(stored, 3);
    assert_eq!(count_fsrs_cache_rows(&col.storage)?, 3);
    Ok(())
}

#[test]
fn fsrs_retrievability_cache_skips_unchanged_rebuild_rows() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("fsrs-cache-skip-unchanged")?;
    let mut rows = fsrs_cache_rows(1, 0);

    col.storage
        .set_fsrs_review_retrievability_predictions(&rows, "test")?;
    col.storage.db.execute(
        &format!(
            "
            UPDATE {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE}
            SET updated_at = 123
            WHERE revlog_id = ? AND sample_role = ? AND fold_index = ? AND source = ?
            "
        ),
        params![
            rows[0].revlog_id,
            rows[0].sample_role.as_str(),
            rows[0].fold_index,
            "test",
        ],
    )?;

    assert_eq!(
        col.storage
            .set_fsrs_review_retrievability_predictions(&rows, "test")?,
        1
    );
    let unchanged_updated_at: i64 = col.storage.db.query_row(
        &format!(
            "SELECT updated_at FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = ?"
        ),
        [rows[0].revlog_id],
        |row| row.get(0),
    )?;
    assert_eq!(unchanged_updated_at, 123);

    rows[0].prediction = 0.99;
    col.storage
        .set_fsrs_review_retrievability_predictions(&rows, "test")?;
    let (changed_prediction, changed_updated_at): (f64, i64) = col.storage.db.query_row(
        &format!(
            "SELECT prediction, updated_at FROM {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = ?"
        ),
        [rows[0].revlog_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    assert!((changed_prediction - 0.99).abs() < 1e-6);
    assert_ne!(changed_updated_at, 123);
    Ok(())
}

#[test]
fn rwkv_retrievability_cache_batch_works_inside_transaction() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("rwkv-cache-transaction")?;
    let rows = [
        RwkvReviewRetrievabilityCacheRow {
            revlog_id: RevlogId(1),
            prediction: 0.25,
            sample_role: RwkvReviewRetrievabilitySampleRole::FinalFit,
            fold_index: -1,
        },
        RwkvReviewRetrievabilityCacheRow {
            revlog_id: RevlogId(2),
            prediction: 0.75,
            sample_role: RwkvReviewRetrievabilitySampleRole::PostOptimization,
            fold_index: -1,
        },
    ];

    col.storage.begin_trx()?;
    let stored = col
        .storage
        .set_rwkv_review_retrievability_predictions(&rows, "test")?;
    col.storage.commit_trx()?;

    let count: usize = col.storage.db.query_row(
        &format!("SELECT count() FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}"),
        [],
        |row| row.get(0),
    )?;
    assert_eq!(stored, 2);
    assert_eq!(count, 2);
    Ok(())
}

#[test]
fn rwkv_retrievability_cache_skips_unchanged_rebuild_rows() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("rwkv-cache-skip-unchanged")?;
    let mut rows = [RwkvReviewRetrievabilityCacheRow {
        revlog_id: RevlogId(1),
        prediction: 0.25,
        sample_role: RwkvReviewRetrievabilitySampleRole::FinalFit,
        fold_index: -1,
    }];

    col.storage
        .set_rwkv_review_retrievability_predictions(&rows, "test")?;
    col.storage.db.execute(
        &format!(
            "
            UPDATE {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
            SET updated_at = 123
            WHERE revlog_id = ? AND sample_role = ? AND fold_index = ? AND source = ?
            "
        ),
        params![
            rows[0].revlog_id,
            rows[0].sample_role.as_str(),
            rows[0].fold_index,
            "test",
        ],
    )?;

    assert_eq!(
        col.storage
            .set_rwkv_review_retrievability_predictions(&rows, "test")?,
        1
    );
    let unchanged_updated_at: i64 = col.storage.db.query_row(
        &format!(
            "SELECT updated_at FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = ?"
        ),
        [rows[0].revlog_id],
        |row| row.get(0),
    )?;
    assert_eq!(unchanged_updated_at, 123);

    rows[0].prediction = 0.75;
    col.storage
        .set_rwkv_review_retrievability_predictions(&rows, "test")?;
    let (changed_prediction, changed_updated_at): (f64, i64) = col.storage.db.query_row(
        &format!(
            "SELECT prediction, updated_at FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} WHERE revlog_id = ?"
        ),
        [rows[0].revlog_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    assert!((changed_prediction - 0.75).abs() < 1e-6);
    assert_ne!(changed_updated_at, 123);
    Ok(())
}

#[test]
fn rwkv_retrievability_prune_keeps_only_latest_run_keys() -> Result<()> {
    use RwkvReviewRetrievabilitySampleRole::*;
    let (col, _tempdir, _col_path) = temp_collection("rwkv-cache-prune")?;
    let row = |revlog_id, sample_role, fold_index| RwkvReviewRetrievabilityCacheRow {
        revlog_id: RevlogId(revlog_id),
        prediction: 0.5,
        sample_role,
        fold_index,
    };
    let storage = &col.storage;
    // Review 1 was test fold 2 in an earlier run and test fold 3 now; review
    // 2 left the validation folds; review 3 no longer exists in history.
    storage.set_rwkv_review_retrievability_predictions(
        &[
            row(1, TestFold, 2),
            row(1, TestFold, 3),
            row(2, TestFold, 1),
        ],
        "rwkv_calibration_recompute",
    )?;
    storage.set_rwkv_review_retrievability_predictions(
        &[row(2, FinalFit, -1), row(3, FinalFit, -1)],
        "rwkv_calibration_recompute",
    )?;
    storage.set_rwkv_review_retrievability_predictions(
        &[row(2, FinalFit, -1)],
        "rwkv_calibration_train",
    )?;
    storage.set_rwkv_review_retrievability_predictions(
        &[row(1, PostOptimization, -1)],
        "rwkv_review",
    )?;
    storage.set_rwkv_review_retrievability_predictions(
        &[row(1, FinalFit, -1)],
        "rwkv_state_cache_build",
    )?;
    let superseded = vec!["rwkv_calibration_train".to_string()];
    let remaining = || -> Result<Vec<(i64, String, i32, String)>> {
        let mut stmt = storage.db.prepare(&format!(
            "SELECT revlog_id, sample_role, fold_index, source
             FROM {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE}
             ORDER BY revlog_id, source, sample_role, fold_index"
        ))?;
        let rows = stmt
            .query_map([], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows)
    };

    // An empty run supersedes nothing.
    assert_eq!(
        storage.prune_rwkv_review_retrievability_rows(
            "rwkv_calibration_recompute",
            &[],
            &superseded
        )?,
        0
    );
    assert_eq!(remaining()?.len(), 8);

    let deleted = storage.prune_rwkv_review_retrievability_rows(
        "rwkv_calibration_recompute",
        &[(RevlogId(1), TestFold, 3), (RevlogId(2), FinalFit, -1)],
        &superseded,
    )?;
    assert_eq!(deleted, 4);
    let as_owned = |id: i64, role: &str, fold: i32, source: &str| {
        (id, role.to_string(), fold, source.to_string())
    };
    assert_eq!(
        remaining()?,
        vec![
            as_owned(1, "test_fold", 3, "rwkv_calibration_recompute"),
            as_owned(1, "post_optimization", -1, "rwkv_review"),
            as_owned(1, "final_fit", -1, "rwkv_state_cache_build"),
            as_owned(2, "final_fit", -1, "rwkv_calibration_recompute"),
        ]
    );
    Ok(())
}

#[test]
#[ignore]
fn retrievability_cache_insert_benchmark() -> Result<()> {
    let row_count = std::env::var("ANKI_RETRIEVABILITY_CACHE_BENCH_ROWS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(10_000);
    let repeated_runs = std::env::var("ANKI_RETRIEVABILITY_CACHE_BENCH_REPEATS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(3);
    let (col, _tempdir, col_path) =
        if let Ok(source) = std::env::var("ANKI_RETRIEVABILITY_CACHE_BENCH_COLLECTION") {
            let tempdir = tempdir()?;
            let col_path = tempdir.path().join("bench.anki2");
            std::fs::copy(source, &col_path)?;
            let mut builder = CollectionBuilder::new(&col_path);
            builder.with_desktop_media_paths();
            (builder.build()?, tempdir, col_path)
        } else {
            temp_collection("retrievability-cache-bench")?
        };
    let wal_path = wal_path(&col_path);
    let rows = fsrs_cache_rows(row_count, 1_000_000_000);

    col.storage
        .set_fsrs_review_retrievability_predictions(&rows[0..1], "setup")?;
    clear_fsrs_cache_rows(&col.storage)?;
    checkpoint_truncate(&col.storage)?;

    let legacy_started = Instant::now();
    let legacy_stored = legacy_autocommit_fsrs_insert(&col.storage, &rows, "legacy")?;
    let legacy_elapsed = legacy_started.elapsed();
    let legacy_wal_bytes = file_size(&wal_path);
    clear_fsrs_cache_rows(&col.storage)?;
    checkpoint_truncate(&col.storage)?;

    let batched_started = Instant::now();
    let batched_stored = col
        .storage
        .set_fsrs_review_retrievability_predictions(&rows, "batched")?;
    let batched_elapsed = batched_started.elapsed();
    let batched_wal_bytes = file_size(&wal_path);

    let mut repeated_stored = 0;
    let mut repeated_total_ms = 0.0;
    let mut repeated_wal_bytes = 0;
    for _ in 0..repeated_runs {
        checkpoint_truncate(&col.storage)?;
        let repeated_started = Instant::now();
        repeated_stored += col
            .storage
            .set_fsrs_review_retrievability_predictions(&rows, "batched")?;
        repeated_total_ms += repeated_started.elapsed().as_secs_f64() * 1000.0;
        repeated_wal_bytes += file_size(&wal_path);
    }

    println!(
        "retrievability_cache_insert_benchmark rows={row_count} repeated_runs={repeated_runs} \
         legacy_stored={legacy_stored} legacy_ms={:.3} legacy_wal_bytes={} \
         batched_stored={batched_stored} batched_ms={:.3} batched_wal_bytes={} \
         repeated_stored={repeated_stored} repeated_total_ms={repeated_total_ms:.3} \
         repeated_wal_bytes={repeated_wal_bytes}",
        legacy_elapsed.as_secs_f64() * 1000.0,
        legacy_wal_bytes,
        batched_elapsed.as_secs_f64() * 1000.0,
        batched_wal_bytes,
    );

    assert_eq!(legacy_stored, row_count);
    assert_eq!(batched_stored, row_count);
    assert_eq!(repeated_stored, row_count * repeated_runs);
    Ok(())
}

#[test]
#[ignore]
fn times_of_last_review_benchmark() -> Result<()> {
    let card_count: usize = std::env::var("ANKI_TIMES_BENCH_CARDS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(2048);
    let reviews_per_card: usize = std::env::var("ANKI_TIMES_BENCH_REVIEWS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(20);
    let repeats: usize = std::env::var("ANKI_TIMES_BENCH_REPEATS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(5);

    let (col, _tempdir, _col_path) =
        if let Ok(source) = std::env::var("ANKI_TIMES_BENCH_COLLECTION") {
            let tempdir = tempdir()?;
            let col_path = tempdir.path().join("bench.anki2");
            std::fs::copy(&source, &col_path)?;
            let mut builder = CollectionBuilder::new(&col_path);
            builder.with_desktop_media_paths();
            (builder.build()?, tempdir, col_path)
        } else {
            let (col, tempdir, col_path) = temp_collection("times-bench")?;
            let base_ts: i64 = 1_700_000_000_000;
            col.storage.db.execute_batch("BEGIN")?;
            for card_idx in 0..card_count {
                let card_id = (card_idx + 1) as i64;
                col.storage.db.execute(
                    "INSERT INTO cards (id, nid, did, ord, mod, usn, type, queue, due, ivl, \
                     factor, reps, lapses, left, odue, odid, flags, data) \
                     VALUES (?1, 1, 1, 0, 0, 0, 2, 2, 0, 30, 2500, ?2, 0, 0, 0, 0, 0, '')",
                    params![card_id, reviews_per_card],
                )?;
                for rev_idx in 0..reviews_per_card {
                    let revlog_id = base_ts + (card_idx * reviews_per_card + rev_idx) as i64;
                    col.storage.db.execute(
                        "INSERT INTO revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) \
                         VALUES (?1, ?2, 0, 2, 30, 1, 2500, 10000, 1)",
                        params![revlog_id, card_id],
                    )?;
                }
            }
            col.storage.db.execute_batch("COMMIT")?;
            (col, tempdir, col_path)
        };

    let card_ids: Vec<CardId> = if std::env::var("ANKI_TIMES_BENCH_COLLECTION").is_ok() {
        let mut stmt = col
            .storage
            .db
            .prepare("SELECT id FROM cards WHERE queue = 2 LIMIT ?1")?;
        let ids: Vec<CardId> = stmt
            .query_map([card_count as i64], |row| row.get(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        ids
    } else {
        (1..=card_count as i64).map(CardId).collect()
    };

    println!(
        "times_of_last_review_benchmark: cards={} reviews_per_card={} repeats={}",
        card_ids.len(),
        reviews_per_card,
        repeats,
    );

    // Benchmark: new GROUP BY approach (current)
    let mut group_by_total_ms = 0.0;
    let mut group_by_result = HashMap::new();
    for _ in 0..repeats {
        let start = Instant::now();
        group_by_result = col.storage.times_of_last_review(&card_ids)?;
        group_by_total_ms += start.elapsed().as_secs_f64() * 1000.0;
    }

    // Benchmark: old correlated subquery approach
    let mut correlated_total_ms = 0.0;
    let mut correlated_result = HashMap::new();
    for _ in 0..repeats {
        let start = Instant::now();
        correlated_result = times_of_last_review_correlated(&col.storage, &card_ids)?;
        correlated_total_ms += start.elapsed().as_secs_f64() * 1000.0;
    }

    println!(
        "  GROUP BY:   total={:.1}ms avg={:.2}ms results={}",
        group_by_total_ms,
        group_by_total_ms / repeats as f64,
        group_by_result.len(),
    );
    println!(
        "  CORRELATED: total={:.1}ms avg={:.2}ms results={}",
        correlated_total_ms,
        correlated_total_ms / repeats as f64,
        correlated_result.len(),
    );
    println!(
        "  Speedup: {:.1}x",
        correlated_total_ms / group_by_total_ms.max(0.001),
    );

    assert_eq!(group_by_result.len(), correlated_result.len());
    for (card_id, group_by_time) in &group_by_result {
        assert_eq!(
            correlated_result.get(card_id),
            Some(group_by_time),
            "mismatch for card_id={card_id:?}",
        );
    }
    Ok(())
}

fn times_of_last_review_correlated(
    storage: &SqliteStorage,
    card_ids: &[CardId],
) -> Result<HashMap<CardId, TimestampSecs>> {
    if card_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let mut ids = String::new();
    ids_to_string(&mut ids, card_ids);
    let sql = format!(
        "select id, (select revlog.id / 1000 from revlog \
         where cid = cards.id and ease between 1 and 4 \
         and (type != 3 or factor != 0) \
         order by revlog.id desc limit 1) from cards where id in {ids}"
    );
    let mut review_times = HashMap::new();
    let mut stmt = storage.db.prepare(&sql)?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let cid: CardId = row.get(0)?;
        let last_review_time: Option<TimestampSecs> = row.get(1)?;
        if let Some(time) = last_review_time {
            review_times.insert(cid, time);
        }
    }
    Ok(review_times)
}

#[test]
fn rwkv_historical_rows_preserve_learning_start_at_cutoff() {
    for (cutoff, expected_ids, expected_starts) in [
        (None, vec![3, 5, 6, 7, 8], vec![3, 5]),
        (Some((1, 2)), vec![2, 3, 4, 5, 6, 7, 8], vec![2, 3]),
        (Some((1, 5)), vec![3, 5, 6, 7, 8], vec![3, 5]),
        (Some((1, 0)), vec![1, 2, 3, 4, 5, 6, 7, 8], vec![3]),
        // A card whose first review is a preserved learning review keeps
        // its history without marking that review as a learning start.
        (Some((2, 0)), vec![3, 5, 6, 7, 8], vec![5]),
    ] {
        let mut rows = [
            (1, 1, 1),
            (2, 1, 0),
            (3, 2, 0),
            (4, 1, 1),
            (5, 1, 0),
            (6, 2, 1),
            (7, 1, 0),
            (8, 1, 1),
        ]
        .into_iter()
        .map(
            |(review_id, card_id, review_kind)| RwkvHistoricalReviewRow {
                review_id,
                card_id,
                review_kind,
                note_id: card_id,
                deck_id: 1,
                ease: 3,
                duration_millis: 1_000,
                interval_days: 1,
                ease_factor: 2_500,
                is_learning_start: false,
            },
        )
        .collect::<Vec<_>>();
        let cutoffs = cutoff.into_iter().collect();

        retain_rwkv_rows_from_latest_learning_start(&mut rows, &cutoffs);

        assert_eq!(
            rows.iter().map(|row| row.review_id).collect::<Vec<_>>(),
            expected_ids,
            "cutoff: {cutoff:?}"
        );
        assert_eq!(
            rows.iter()
                .filter(|row| row.is_learning_start)
                .map(|row| row.review_id)
                .collect::<Vec<_>>(),
            expected_starts,
            "cutoff: {cutoff:?}"
        );
    }
}

/// The window-function query `rwkv_historical_review_rows` used before the
/// replay start moved into Rust; kept as the parity reference.
fn reference_rwkv_historical_review_rows(
    storage: &SqliteStorage,
    ignored_clause: &str,
) -> Result<Vec<RwkvHistoricalReviewRow>> {
    let sql = format!(
        "
with latest_resets as (
  select cid, max(id) as reset_id
  from revlog
  where type = 4 and ease = 0 and factor = 0
  group by cid
), eligible as (
  select
r.id, r.cid, c.nid,
case when c.odid != 0 then c.odid else c.did end as deck_id,
r.ease, r.time, r.type,
cast(r.ivl as integer) as interval_days,
cast(r.factor as integer) as ease_factor,
lag(r.type) over (partition by r.cid order by r.id) as previous_type
  from revlog r
  join cards c on c.id = r.cid
  left join latest_resets resets on resets.cid = r.cid
  where r.ease between 1 and 4
and r.type in (0, 1, 2, 3, 4, 5)
and not (r.type = 3 and r.factor = 0)
and r.id > coalesce(resets.reset_id, 0)
and r.id > ({RWKV_HISTORY_RESET_AFTER_SQL})
{ignored_clause}
), pending_restarts as (
  select e.cid
  from eligible e
  join cards c on c.id = e.cid
  where c.type = 0
), retained_starts as (
  select
cid,
coalesce(
  max(case when type = 0 and (previous_type is null or previous_type != 0) then id end),
  min(id)
) as start_id
  from eligible
  where cid not in (select cid from pending_restarts)
  group by cid
)
select e.id, e.cid, e.nid, e.deck_id, e.ease, e.time, e.type, e.interval_days,
  e.ease_factor, e.id = s.start_id and e.type = 0
from eligible e
join retained_starts s on s.cid = e.cid
where e.id >= s.start_id
order by e.id, e.cid"
    );
    storage
        .db
        .prepare(&sql)?
        .query_map([], |row| {
            Ok(RwkvHistoricalReviewRow {
                review_id: row.get(0)?,
                card_id: row.get(1)?,
                note_id: row.get(2)?,
                deck_id: row.get(3)?,
                ease: row.get(4)?,
                duration_millis: row.get(5)?,
                review_kind: row.get(6)?,
                interval_days: row.get(7)?,
                ease_factor: row.get(8)?,
                is_learning_start: row.get(9)?,
            })
        })?
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(Into::into)
}

#[test]
fn rwkv_history_reset_sql_ignores_large_unrelated_config_values() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("rwkv-reset-config")?;
    for card_id in [1_000_i64, 1_001, 1_002] {
        col.storage.db.execute(
            "insert into cards (id, nid, did, ord, mod, usn, type, queue, due, ivl,
             factor, reps, lapses, left, odue, odid, flags, data)
             values (?, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '')",
            params![card_id],
        )?;
    }
    let large = format!(r#"{{"blob":"{}"}}"#, "x".repeat(200_000));
    for (key, value) in [
        ("addonLargeValue", large.as_str()),
        ("rwkvHistoryReset_1000", r#"{"after":777}"#),
        ("rwkvHistoryReset_1002", "not json"),
        ("rwkvHistoryResetZ", r#"{"after":999}"#),
    ] {
        col.storage.db.execute(
            "insert into config (key, val, usn, mtime_secs) values (?, ?, 0, 0)",
            params![key, value.as_bytes()],
        )?;
    }
    let sql = format!("select c.id, ({RWKV_HISTORY_RESET_AFTER_SQL}) from cards c order by c.id");
    let rows = col
        .storage
        .db
        .prepare(&sql)?
        .query_map([], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?)))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    assert_eq!(rows, vec![(1_000, 777), (1_001, 0), (1_002, 0)]);
    Ok(())
}

#[test]
fn rwkv_historical_review_rows_match_window_query() -> Result<()> {
    let (col, _tempdir, _col_path) = temp_collection("rwkv-historical-rows")?;
    let mut seed = 0x2545_f491_4f6c_dd1d_u64;
    let mut next = |bound: u64| {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        seed % bound
    };
    for card_index in 0..40_i64 {
        let card_id = 1_000 + card_index;
        let odid = if card_index % 7 == 0 { 9 } else { 0 };
        let card_type = if card_index % 2 == 0 { 2 } else { 0 };
        let data = if card_index % 4 == 0 {
            r#"{"rwkv_reset_after":13000}"#
        } else {
            ""
        };
        col.storage.db.execute(
            "insert into cards (id, nid, did, ord, mod, usn, type, queue, due, ivl,
             factor, reps, lapses, left, odue, odid, flags, data)
             values (?, ?, ?, 0, 0, 0, ?, 0, 0, 0, 0, 0, 0, 0, 0, ?, 0, ?)",
            params![
                card_id,
                card_id / 3,
                1 + card_index % 4,
                card_type,
                odid,
                data
            ],
        )?;
    }
    // Card 5000 has reviews but no card row, so the join drops them.
    let card_ids = (1_000..1_040).chain([5_000]).collect::<Vec<i64>>();
    let mut review_ids = Vec::new();
    for review_index in 0..2_000_i64 {
        let review_id = 10_000 + review_index * 3 + next(3) as i64;
        let card_id = card_ids[next(card_ids.len() as u64) as usize];
        // Bias towards learning rows so cards restart learning often.
        let kind = [0, 0, 0, 1, 1, 2, 3, 4, 5, 6][next(10) as usize];
        let ease = next(6) as i64;
        let factor = if next(5) == 0 { 0 } else { 2_500 };
        col.storage.db.execute(
            "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type)
             values (?, ?, 0, ?, ?, 0, ?, ?, ?)",
            params![
                review_id,
                card_id,
                ease,
                next(40) as i64 - 10,
                factor,
                next(60_000) as i64,
                kind
            ],
        )?;
        review_ids.push(review_id);
    }

    let (rows, active) = col.storage.rwkv_historical_review_rows(&[])?;
    assert!(active.is_empty());
    assert!(rows.iter().any(|row| row.is_learning_start));
    assert!(rows
        .iter()
        .all(|row| row.card_id % 4 != 0 || row.review_id > 13_000));
    let eligible: usize = col.storage.db.query_row(
        "select count() from revlog r join cards c on c.id = r.cid
         where r.ease between 1 and 4 and r.type in (0, 1, 2, 3, 4, 5)
           and not (r.type = 3 and r.factor = 0)",
        [],
        |row| row.get(0),
    )?;
    assert!(
        rows.len() < eligible,
        "some pre-restart reviews are dropped"
    );
    assert_eq!(
        rows,
        reference_rwkv_historical_review_rows(&col.storage, "")?
    );

    let ignored = review_ids
        .iter()
        .step_by(37)
        .map(|id| RevlogId(*id))
        .collect::<Vec<_>>();
    let mut ids = String::new();
    ids_to_string(&mut ids, &ignored);
    let (rows, _active) = col.storage.rwkv_historical_review_rows(&ignored)?;
    assert_eq!(
        rows,
        reference_rwkv_historical_review_rows(&col.storage, &format!("and r.id not in {ids}"))?
    );

    // The per-card query returns exactly those cards' rows of the full one,
    // with and without ignored ids (card 5000 has no card row, 1001 is new).
    for ignored in [&[][..], &ignored[..]] {
        let (all_rows, _active) = col.storage.rwkv_historical_review_rows(ignored)?;
        let subset = [1_000, 1_001, 1_002, 1_004, 1_007, 1_020, 5_000]
            .map(CardId)
            .to_vec();
        let expected = all_rows
            .into_iter()
            .filter(|row| subset.contains(&CardId(row.card_id)))
            .collect::<Vec<_>>();
        assert!(!expected.is_empty());
        assert_eq!(
            col.storage
                .rwkv_historical_review_rows_for_cards(&subset, ignored)?,
            expected
        );

        // Scoping before replay must yield the same suffix even when a
        // selected card has a Forget marker before or after the boundary.
        let after = review_ids[1_000];
        let decks = [1, 9];
        let all = col.storage.rwkv_historical_review_rows_unretained(
            ignored,
            RwkvHistoryScope {
                include_new_cards: true,
                ..Default::default()
            },
        )?;
        let expected = all
            .into_iter()
            .filter(|row| {
                row.review_id > after
                    && decks.contains(&row.deck_id)
                    && subset.contains(&CardId(row.card_id))
            })
            .collect::<Vec<_>>();
        assert!(!expected.is_empty());
        let scope = RwkvHistoryScope {
            card_ids: &subset,
            deck_ids: &decks,
            after_review_id: Some(after),
            include_new_cards: true,
        };
        assert_eq!(
            col.storage
                .rwkv_historical_review_rows_unretained(ignored, scope)?,
            expected
        );
    }
    Ok(())
}

#[test]
fn rwkv_history_reset_sql_matches_unguarded_lookup() -> Result<()> {
    // The lookup as it was before the "any reset key exists" guard.
    let unguarded = "coalesce(
(select case when json_valid(cast(val as text)) then
   case when json_type(cast(val as text), '$.after') = 'integer'
   then max(json_extract(cast(val as text), '$.after'), 0) end end
 from config where key = 'rwkvHistoryReset_' || c.id),
case when json_valid(c.data) then
  case when json_type(c.data, '$.rwkv_reset_after') = 'integer'
  then max(json_extract(c.data, '$.rwkv_reset_after'), 0) else 0 end else 0 end)";
    let (col, _tempdir, _col_path) = temp_collection("rwkv-reset-sql")?;
    let datas = [
        "",
        "{}",
        r#"{"rwkv_reset_after":13000}"#,
        r#"{"rwkv_reset_after":-5}"#,
        r#"{"rwkv_reset_after":"x"}"#,
        "not json",
    ];
    for (i, data) in datas.iter().enumerate() {
        col.storage.db.execute(
            "insert into cards (id, nid, did, ord, mod, usn, type, queue, due, ivl,
             factor, reps, lapses, left, odue, odid, flags, data)
             values (?, 1, 1, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?)",
            params![1_000 + i as i64, data],
        )?;
    }
    let values = |storage: &SqliteStorage, expr: &str| -> Result<Vec<(i64, i64)>> {
        storage
            .db
            .prepare(&format!("select c.id, ({expr}) from cards c order by c.id"))?
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    };
    // Neighbouring keys and a large value must not affect the range check.
    col.storage.db.execute(
        "insert into config (key, usn, mtime_secs, val) values
         ('rwkvHistoryReset', 0, 0, x'7b226166746572223a39397d'),
         ('rwkvHistoryReset`x', 0, 0, x'7b226166746572223a39397d'),
         ('sm20_state', 0, 0, zeroblob(200000))",
        [],
    )?;
    let without = values(&col.storage, RWKV_HISTORY_RESET_AFTER_SQL)?;
    assert_eq!(without, values(&col.storage, unguarded)?);
    assert_eq!(
        without.iter().map(|v| v.1).collect::<Vec<_>>(),
        [0, 0, 13000, 0, 0, 0]
    );

    // Keys that override card data, including malformed and negative ones.
    let reset = |id: i64, json: &str| {
        col.storage.db.execute(
            "insert into config (key, usn, mtime_secs, val) values (?, 0, 0, ?)",
            params![format!("rwkvHistoryReset_{id}"), json.as_bytes()],
        )
    };
    reset(1_000, r#"{"after":7000}"#)?;
    reset(1_002, r#"{"after":-1}"#)?;
    reset(1_003, "garbage")?;
    reset(1_004, r#"{"after":"x"}"#)?;
    let with = values(&col.storage, RWKV_HISTORY_RESET_AFTER_SQL)?;
    assert_eq!(with, values(&col.storage, unguarded)?);
    assert_eq!(
        with.iter().map(|v| v.1).collect::<Vec<_>>(),
        [7000, 0, 0, 0, 0, 0]
    );
    Ok(())
}
