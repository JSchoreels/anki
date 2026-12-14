// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

mod calibration;

use std::collections::HashMap;
use std::collections::HashSet;
use std::convert::TryFrom;

use rusqlite::params;
use rusqlite::types::FromSql;
use rusqlite::types::FromSqlError;
use rusqlite::types::ValueRef;
use rusqlite::OptionalExtension;
use rusqlite::Row;

use super::ids_to_string;
use super::sqlite::RETRIEVABILITY_CACHE_DB_SCHEMA;
use super::SqliteStorage;
use crate::config::ConfigEntry;
use crate::error::Result;
use crate::prelude::*;
use crate::revlog::RevlogEntry;
use crate::revlog::RevlogReviewKind;

pub(crate) const FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE: &str =
    "search_stats_fsrs_review_retrievability";
pub(crate) const RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE: &str =
    "search_stats_rwkv_review_retrievability";
const REVIEW_RETRIEVABILITY_CACHE_CLEANUP_FULL_SYNC_MARKER: &str =
    "reviewRetrievabilityCacheCleanupFullSync";
const REVIEW_RETRIEVABILITY_CACHE_WRITE_SAVEPOINT: &str = "review_retrievability_cache_write";
// The reset keys are read once through a subquery with `limit -1`, which stops
// SQLite flattening it: it is then materialized with an automatic index. A
// per-card point lookup in `config` (a WITHOUT ROWID table) reads the overflow
// pages of any large unrelated value next to the missing key, which made 66k
// cards take 1.8 s with a 200 KB add-on value. The backtick follows `_`, so
// the range is exactly the key prefix.
const RWKV_HISTORY_RESET_AFTER_SQL: &str = "coalesce(
    (select case when json_valid(cast(rwkv_resets.val as text)) then
       case when json_type(cast(rwkv_resets.val as text), '$.after') = 'integer'
       then max(json_extract(cast(rwkv_resets.val as text), '$.after'), 0) end end
     from (select key, val from config
           where key >= 'rwkvHistoryReset_' and key < 'rwkvHistoryReset`' limit -1) rwkv_resets
     where rwkv_resets.key = 'rwkvHistoryReset_' || c.id),
    case when json_valid(c.data) then
      case when json_type(c.data, '$.rwkv_reset_after') = 'integer'
      then max(json_extract(c.data, '$.rwkv_reset_after'), 0) else 0 end else 0 end)";
/// Revlog rows (alias `r`) the RWKV history replays: answers, except
/// Filtered (type 3) rows with a zero factor.
const RWKV_REPLAYED_ANSWER_SQL: &str = "r.ease between 1 and 4
  and r.type in (0, 1, 2, 3, 4, 5)
  and not (r.type = 3 and r.factor = 0)";
/// A Forget marker: a non-answer Manual row with zero factor. A card's
/// history restarts after its latest one.
const RWKV_FORGET_MARKER_SQL: &str = "type = 4 and ease = 0 and factor = 0";
const FSRS_REVIEW_RETRIEVABILITY_SAMPLE_ROLES: &str =
    "'final_fit', 'validation_fold', 'post_optimization'";
const RWKV_REVIEW_RETRIEVABILITY_SAMPLE_ROLES: &str =
    "'final_fit', 'test_fold', 'validation_fold', 'post_optimization'";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum FsrsReviewRetrievabilitySampleRole {
    FinalFit,
    ValidationFold,
    PostOptimization,
}

impl FsrsReviewRetrievabilitySampleRole {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::FinalFit => "final_fit",
            Self::ValidationFold => "validation_fold",
            Self::PostOptimization => "post_optimization",
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub(crate) struct FsrsReviewRetrievabilityCacheRow {
    pub revlog_id: RevlogId,
    pub prediction: f32,
    pub sample_role: FsrsReviewRetrievabilitySampleRole,
    pub fold_index: i32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RwkvReviewRetrievabilitySampleRole {
    FinalFit,
    TestFold,
    PostOptimization,
}

impl RwkvReviewRetrievabilitySampleRole {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::FinalFit => "final_fit",
            Self::TestFold => "test_fold",
            Self::PostOptimization => "post_optimization",
        }
    }

    pub(crate) fn from_str(value: &str) -> Option<Self> {
        match value {
            "" | "final_fit" => Some(Self::FinalFit),
            "test_fold" | "validation_fold" => Some(Self::TestFold),
            "post_optimization" => Some(Self::PostOptimization),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub(crate) struct RwkvReviewRetrievabilityCacheRow {
    pub revlog_id: RevlogId,
    pub prediction: f32,
    pub sample_role: RwkvReviewRetrievabilitySampleRole,
    pub fold_index: i32,
}

pub(crate) struct StudiedToday {
    pub cards: u32,
    pub seconds: f64,
}

/// The default scope is the full collection, excluding cards that are new
/// again.
#[derive(Default)]
pub(crate) struct RwkvHistoryScope<'a> {
    pub card_ids: &'a [CardId],
    pub deck_ids: &'a [i64],
    pub after_review_id: Option<i64>,
    pub include_new_cards: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct RwkvHistoricalReviewRow {
    pub(crate) review_id: i64,
    pub(crate) card_id: i64,
    pub(crate) note_id: i64,
    pub(crate) deck_id: i64,
    pub(crate) ease: i64,
    pub(crate) duration_millis: i64,
    pub(crate) review_kind: i64,
    pub(crate) interval_days: i64,
    pub(crate) ease_factor: i64,
    pub(crate) is_learning_start: bool,
}

impl FromSql for RevlogReviewKind {
    fn column_result(value: ValueRef<'_>) -> std::result::Result<Self, FromSqlError> {
        if let ValueRef::Integer(i) = value {
            Ok(Self::try_from(i as u8).map_err(|_| FromSqlError::InvalidType)?)
        } else {
            Err(FromSqlError::InvalidType)
        }
    }
}

fn row_to_revlog_entry(row: &Row) -> Result<RevlogEntry> {
    Ok(RevlogEntry {
        id: row.get(0)?,
        cid: row.get(1)?,
        usn: row.get(2)?,
        button_chosen: row.get(3)?,
        interval: row.get(4)?,
        last_interval: row.get(5)?,
        ease_factor: row.get(6)?,
        taken_millis: row.get(7).unwrap_or_default(),
        review_kind: row.get(8).unwrap_or_default(),
    })
}

impl SqliteStorage {
    fn qualified_retrievability_cache_table(table: &str) -> String {
        format!("{RETRIEVABILITY_CACHE_DB_SCHEMA}.{table}")
    }

    fn table_columns(&self, schema: &str, table: &str) -> Result<Vec<String>> {
        self.db
            .prepare(&format!("PRAGMA {schema}.table_info({table})"))?
            .query_map([], |row| row.get::<_, String>(1))?
            .collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    fn main_table_exists(&self, table: &str) -> Result<bool> {
        self.db
            .prepare("SELECT null FROM main.sqlite_master WHERE type = 'table' AND name = ?")?
            .exists([table])
            .map_err(Into::into)
    }

    fn migrate_legacy_retrievability_cache_table(
        &self,
        table: &str,
        valid_sample_roles: &str,
    ) -> Result<bool> {
        if !self.main_table_exists(table)? {
            return Ok(false);
        }

        let columns = self.table_columns("main", table)?;
        let has_required_columns = ["revlog_id", "prediction", "source", "updated_at"]
            .iter()
            .all(|required| columns.iter().any(|column| column == required));
        if has_required_columns {
            let has_sample_role = columns.iter().any(|column| column == "sample_role");
            let has_fold_index = columns.iter().any(|column| column == "fold_index");
            let sample_role = if has_sample_role {
                "sample_role"
            } else {
                "'final_fit'"
            };
            let fold_index = if has_fold_index { "fold_index" } else { "-1" };
            let sample_role_filter = if has_sample_role {
                format!("AND sample_role IN ({valid_sample_roles})")
            } else {
                String::new()
            };
            let target = Self::qualified_retrievability_cache_table(table);
            self.db.execute_batch(&format!(
                "
                INSERT OR REPLACE INTO {target}
                    (revlog_id, prediction, source, updated_at, sample_role, fold_index)
                SELECT revlog_id, prediction, source, updated_at, {sample_role}, {fold_index}
                FROM main.{table}
                WHERE revlog_id > 0
                  AND prediction BETWEEN 0 AND 1
                  AND source IS NOT NULL
                  AND updated_at IS NOT NULL
                  {sample_role_filter};
                "
            ))?;
        }

        self.db
            .execute_batch(&format!("DROP TABLE IF EXISTS main.{table};"))?;
        Ok(true)
    }

    pub(crate) fn migrate_review_retrievability_cache_to_sidecar(&self) -> Result<usize> {
        self.ensure_fsrs_review_retrievability_cache_schema()?;
        let mut dropped = 0;
        if self.migrate_legacy_retrievability_cache_table(
            FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE,
            FSRS_REVIEW_RETRIEVABILITY_SAMPLE_ROLES,
        )? {
            dropped += 1;
        }
        self.ensure_rwkv_review_retrievability_cache_schema()?;
        if self.migrate_legacy_retrievability_cache_table(
            RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE,
            RWKV_REVIEW_RETRIEVABILITY_SAMPLE_ROLES,
        )? {
            dropped += 1;
        }
        Ok(dropped)
    }

    pub(crate) fn clear_review_retrievability_cache(&self) -> Result<()> {
        self.ensure_fsrs_review_retrievability_cache_schema()?;
        self.ensure_rwkv_review_retrievability_cache_schema()?;
        self.with_retrievability_cache_write_batch(|| {
            for table in [
                FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE,
                RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE,
            ] {
                self.db.execute(
                    &format!(
                        "DELETE FROM {}",
                        Self::qualified_retrievability_cache_table(table)
                    ),
                    [],
                )?;
            }
            Ok(0)
        })?;
        Ok(())
    }

    pub(crate) fn review_retrievability_cache_cleanup_full_sync_marked(&self) -> Result<bool> {
        Ok(self
            .get_config_value::<bool>(REVIEW_RETRIEVABILITY_CACHE_CLEANUP_FULL_SYNC_MARKER)?
            .unwrap_or(false))
    }

    pub(crate) fn mark_review_retrievability_cache_cleanup_full_sync(&self) -> Result<()> {
        self.set_config_entry(&ConfigEntry::boxed(
            REVIEW_RETRIEVABILITY_CACHE_CLEANUP_FULL_SYNC_MARKER,
            serde_json::to_vec(&true)?,
            Usn(0),
            TimestampSecs::now(),
        ))
    }

    fn with_retrievability_cache_write_batch(
        &self,
        op: impl FnOnce() -> Result<usize>,
    ) -> Result<usize> {
        let started_savepoint = self.db.is_autocommit();
        if started_savepoint {
            self.db.execute_batch(&format!(
                "SAVEPOINT {REVIEW_RETRIEVABILITY_CACHE_WRITE_SAVEPOINT};"
            ))?;
        }

        let result = op();
        if !started_savepoint {
            return result;
        }

        match result {
            Ok(stored) => {
                self.db.execute_batch(&format!(
                    "RELEASE {REVIEW_RETRIEVABILITY_CACHE_WRITE_SAVEPOINT};"
                ))?;
                Ok(stored)
            }
            Err(err) => {
                if let Err(rollback_err) = self.db.execute_batch(&format!(
                    "ROLLBACK TO {REVIEW_RETRIEVABILITY_CACHE_WRITE_SAVEPOINT};
                     RELEASE {REVIEW_RETRIEVABILITY_CACHE_WRITE_SAVEPOINT};"
                )) {
                    tracing::warn!(
                        ?rollback_err,
                        "failed to roll back retrievability cache write batch"
                    );
                }
                Err(err)
            }
        }
    }

    fn ensure_fsrs_review_retrievability_cache_schema(&self) -> Result<()> {
        let table_info = self.table_columns(
            RETRIEVABILITY_CACHE_DB_SCHEMA,
            FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE,
        )?;
        let has_sample_role = table_info.iter().any(|col| col == "sample_role");
        let has_fold_index = table_info.iter().any(|col| col == "fold_index");
        if !table_info.is_empty() && (!has_sample_role || !has_fold_index) {
            let table =
                Self::qualified_retrievability_cache_table(FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE);
            self.db
                .execute_batch(&format!("DROP TABLE IF EXISTS {table};"))?;
        }

        let table =
            Self::qualified_retrievability_cache_table(FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE);
        self.db.execute_batch(&format!(
            "
            CREATE TABLE IF NOT EXISTS {table} (
                revlog_id INTEGER NOT NULL,
                prediction REAL NOT NULL CHECK(prediction >= 0 AND prediction <= 1),
                source TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                sample_role TEXT NOT NULL DEFAULT 'final_fit'
                    CHECK(sample_role IN ('final_fit', 'validation_fold', 'post_optimization')),
                fold_index INTEGER NOT NULL DEFAULT -1,
                PRIMARY KEY (revlog_id, sample_role, fold_index, source)
            );
            CREATE INDEX IF NOT EXISTS {RETRIEVABILITY_CACHE_DB_SCHEMA}.ix_fsrs_review_retrievability_role_revlog
                ON {FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE} (sample_role, revlog_id);
            "
        ))?;
        Ok(())
    }

    pub(crate) fn set_fsrs_review_retrievability_predictions(
        &self,
        rows: &[FsrsReviewRetrievabilityCacheRow],
        source: &str,
    ) -> Result<usize> {
        if rows.is_empty() {
            return Ok(0);
        }

        self.ensure_fsrs_review_retrievability_cache_schema()?;

        self.with_retrievability_cache_write_batch(|| {
            let updated_at = TimestampMillis::now().0;
            let mut stored = 0;
            let table =
                Self::qualified_retrievability_cache_table(FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE);
            let mut stmt = self.db.prepare_cached(&format!(
                "
                INSERT INTO {table}
                    (revlog_id, prediction, source, updated_at, sample_role, fold_index)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(revlog_id, sample_role, fold_index, source) DO UPDATE SET
                    prediction = excluded.prediction,
                    updated_at = excluded.updated_at
                WHERE {table}.prediction IS NOT excluded.prediction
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
        })
    }

    fn ensure_rwkv_review_retrievability_cache_schema(&self) -> Result<()> {
        let table_info = self.table_columns(
            RETRIEVABILITY_CACHE_DB_SCHEMA,
            RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE,
        )?;
        let required_columns = ["revlog_id", "prediction", "source", "updated_at"];
        let has_sample_role = table_info.iter().any(|col| col == "sample_role");
        let has_fold_index = table_info.iter().any(|col| col == "fold_index");
        if !table_info.is_empty()
            && (!required_columns
                .iter()
                .all(|required| table_info.iter().any(|column| column == required))
                || !has_sample_role
                || !has_fold_index)
        {
            let table =
                Self::qualified_retrievability_cache_table(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE);
            self.db
                .execute_batch(&format!("DROP TABLE IF EXISTS {table};"))?;
        }

        let table =
            Self::qualified_retrievability_cache_table(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE);
        self.db.execute_batch(&format!(
            "
            CREATE TABLE IF NOT EXISTS {table} (
                revlog_id INTEGER NOT NULL,
                prediction REAL NOT NULL CHECK(prediction >= 0 AND prediction <= 1),
                source TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                sample_role TEXT NOT NULL DEFAULT 'final_fit'
                    CHECK(sample_role IN ('final_fit', 'test_fold', 'validation_fold', 'post_optimization')),
                fold_index INTEGER NOT NULL DEFAULT -1,
                PRIMARY KEY (revlog_id, sample_role, fold_index, source)
            );
            CREATE INDEX IF NOT EXISTS {RETRIEVABILITY_CACHE_DB_SCHEMA}.ix_rwkv_review_retrievability_role_revlog
                ON {RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE} (sample_role, revlog_id);
            "
        ))?;
        Ok(())
    }

    pub(crate) fn set_rwkv_review_retrievability_predictions(
        &self,
        rows: &[RwkvReviewRetrievabilityCacheRow],
        source: &str,
    ) -> Result<usize> {
        if rows.is_empty() {
            return Ok(0);
        }

        self.ensure_rwkv_review_retrievability_cache_schema()?;

        self.with_retrievability_cache_write_batch(|| {
            let updated_at = TimestampMillis::now().0;
            let mut stored = 0;
            let table =
                Self::qualified_retrievability_cache_table(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE);
            let mut stmt = self.db.prepare_cached(&format!(
                "
                INSERT INTO {table}
                    (revlog_id, prediction, source, updated_at, sample_role, fold_index)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(revlog_id, sample_role, fold_index, source) DO UPDATE SET
                    prediction = excluded.prediction,
                    updated_at = excluded.updated_at
                WHERE {table}.prediction IS NOT excluded.prediction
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
                        row.fold_index,
                    ])?;
                    stored += 1;
                }
            }
            Ok(stored)
        })
    }

    pub(crate) fn set_rwkv_review_retrievability_prediction(
        &self,
        revlog_id: RevlogId,
        prediction: f32,
        source: &str,
    ) -> Result<()> {
        self.set_rwkv_review_retrievability_predictions(
            &[RwkvReviewRetrievabilityCacheRow {
                revlog_id,
                prediction,
                sample_role: RwkvReviewRetrievabilitySampleRole::PostOptimization,
                fold_index: -1,
            }],
            source,
        )
        .map(|_| ())
    }

    /// Deletes rows of `source` whose (revlog id, role, fold) is not in `keep`,
    /// and every row of `superseded_sources`. A recompute only rewrites rows
    /// whose prediction changed, so rows from earlier runs survive under roles
    /// the latest run no longer assigns, and readers taking the newest row
    /// could pick one of them.
    pub(crate) fn prune_rwkv_review_retrievability_rows(
        &self,
        source: &str,
        keep: &[(RevlogId, RwkvReviewRetrievabilitySampleRole, i32)],
        superseded_sources: &[String],
    ) -> Result<usize> {
        // An empty run never supersedes existing calibration data.
        if keep.is_empty() {
            return Ok(0);
        }

        self.ensure_rwkv_review_retrievability_cache_schema()?;

        self.with_retrievability_cache_write_batch(|| {
            self.db.execute_batch(
                "
                CREATE TEMP TABLE IF NOT EXISTS rwkv_calibration_keep (
                    revlog_id INTEGER NOT NULL,
                    sample_role TEXT NOT NULL,
                    fold_index INTEGER NOT NULL,
                    PRIMARY KEY (revlog_id, sample_role, fold_index)
                ) WITHOUT ROWID;
                DELETE FROM temp.rwkv_calibration_keep;
                ",
            )?;
            let mut insert = self.db.prepare_cached(
                "INSERT OR IGNORE INTO temp.rwkv_calibration_keep VALUES (?, ?, ?)",
            )?;
            for (revlog_id, sample_role, fold_index) in keep {
                insert.execute(params![revlog_id, sample_role.as_str(), fold_index])?;
            }

            let table =
                Self::qualified_retrievability_cache_table(RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE);
            let mut deleted = self.db.execute(
                &format!(
                    "
                    DELETE FROM {table}
                    WHERE source = ?
                      AND NOT EXISTS (
                        SELECT 1 FROM temp.rwkv_calibration_keep keep
                        WHERE keep.revlog_id = {table}.revlog_id
                          AND keep.sample_role = {table}.sample_role
                          AND keep.fold_index = {table}.fold_index
                      )
                    "
                ),
                [source],
            )?;
            if !superseded_sources.is_empty() {
                let placeholders = vec!["?"; superseded_sources.len()].join(", ");
                deleted += self.db.execute(
                    &format!("DELETE FROM {table} WHERE source IN ({placeholders})"),
                    rusqlite::params_from_iter(superseded_sources),
                )?;
            }
            self.db
                .execute_batch("DROP TABLE temp.rwkv_calibration_keep;")?;
            Ok(deleted)
        })
    }

    pub(crate) fn fix_revlog_properties(&self) -> Result<usize> {
        self.db
            .prepare(include_str!("fix_props.sql"))?
            .execute([])
            .map_err(Into::into)
    }

    pub(crate) fn clear_pending_revlog_usns(&self) -> Result<()> {
        self.db
            .prepare("update revlog set usn = 0 where usn = -1")?
            .execute([])?;
        Ok(())
    }

    /// Adds the entry, if its id is unique. If it is not, and `uniquify` is
    /// true, adds it with a new id. Returns the added id.
    /// (I.e., the option is safe to unwrap, if `uniquify` is true.)
    pub(crate) fn add_revlog_entry(
        &self,
        entry: &RevlogEntry,
        uniquify: bool,
    ) -> Result<Option<RevlogId>> {
        let added = self
            .db
            .prepare_cached(include_str!("add.sql"))?
            .execute(params![
                uniquify,
                entry.id,
                entry.cid,
                entry.usn,
                entry.button_chosen,
                entry.interval,
                entry.last_interval,
                entry.ease_factor,
                entry.taken_millis,
                entry.review_kind as u8
            ])?;
        Ok((added > 0).then(|| RevlogId(self.db.last_insert_rowid())))
    }

    pub(crate) fn get_revlog_entry(&self, id: RevlogId) -> Result<Option<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(include_str!("get.sql"), " where id=?"))?
            .query_and_then([id], row_to_revlog_entry)?
            .next()
            .transpose()
    }

    /// Determine the the last review time based on the revlog.
    pub(crate) fn time_of_last_review(&self, card_id: CardId) -> Result<Option<TimestampSecs>> {
        self.db
            .prepare_cached(include_str!("time_of_last_review.sql"))?
            .query_row([card_id], |row| row.get(0))
            .optional()
            .map_err(Into::into)
    }

    /// The newest scheduling answer that has not been followed by a reset.
    pub(crate) fn last_unreset_review(&self, card_id: CardId) -> Result<Option<RevlogId>> {
        self.db
            .prepare_cached(
                "select id from revlog
                 where cid = ?1 and ease between 1 and 4
                   and type in (0, 1, 2, 3, 4, 5)
                   and not (type = 3 and factor = 0)
                   and id > coalesce((
                     select max(id) from revlog
                     where cid = ?1 and type = 4 and ease = 0 and factor = 0
                   ), 0)
                 order by id desc limit 1",
            )?
            .query_row([card_id], |row| row.get(0))
            .optional()
            .map_err(Into::into)
    }

    #[cfg(test)]
    pub(crate) fn times_of_last_review(
        &self,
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
        let mut stmt = self.db.prepare(&sql)?;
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

    pub(crate) fn rwkv_times_of_last_review(
        &self,
        card_ids: &[CardId],
    ) -> Result<HashMap<CardId, TimestampSecs>> {
        if card_ids.is_empty() {
            return Ok(HashMap::new());
        }
        let mut ids = String::new();
        ids_to_string(&mut ids, card_ids);
        let sql = format!(
            "select c.id, (select r.id / 1000 from revlog r
             where r.cid = c.id and r.ease between 1 and 4
               and r.type in (0, 1, 2, 3, 4, 5)
               and not (r.type = 3 and r.factor = 0)
               and r.id > coalesce((select max(id) from revlog
                 where cid = c.id and type = 4 and ease = 0 and factor = 0), 0)
               and r.id > ({RWKV_HISTORY_RESET_AFTER_SQL})
             order by r.id desc limit 1) from cards c where c.id in {ids}"
        );
        let mut stmt = self.db.prepare(&sql)?;
        let mut rows = stmt.query([])?;
        let mut review_times = HashMap::new();
        while let Some(row) = rows.next()? {
            let cid: CardId = row.get(0)?;
            if let Some(time) = row.get::<_, Option<TimestampSecs>>(1)? {
                review_times.insert(cid, time);
            }
        }
        Ok(review_times)
    }

    /// Counts since the most recent answer for cards still inside the repeat
    /// spacing window. Other cards have already met the requested minimum.
    pub(crate) fn recent_rwkv_intervening_reviews(
        &self,
        deck_ids: &[DeckId],
        minimum_reviews: u32,
    ) -> Result<HashMap<CardId, u32>> {
        let mut counts = HashMap::new();
        if minimum_reviews == 0 {
            return Ok(counts);
        }
        let mut ids = String::new();
        ids_to_string(&mut ids, deck_ids);
        let sql = format!(
            "select r.cid from revlog r join cards c on c.id = r.cid \
             where r.ease between 1 and 4 and r.type in (0, 1, 2, 3, 4, 5) \
             and not (r.type = 3 and r.factor = 0) \
             and (case when c.odid != 0 then c.odid else c.did end) in {ids} \
             order by r.id desc limit ?"
        );
        let mut stmt = self.db.prepare(&sql)?;
        let mut rows = stmt.query([minimum_reviews])?;
        let mut count = 0;
        while let Some(row) = rows.next()? {
            counts.entry(row.get(0)?).or_insert(count);
            count += 1;
        }
        Ok(counts)
    }

    /// Cards with a genuine answer in the half-open timestamp range.
    pub(crate) fn card_ids_reviewed_between(
        &self,
        start: TimestampSecs,
        end: TimestampSecs,
    ) -> Result<HashSet<CardId>> {
        self.db
            .prepare_cached(
                "select distinct cid from revlog \
                 where id >= ? and id < ? \
                 and ease between 1 and 4 \
                 and (type != 3 or factor != 0)",
            )?
            .query_map([start.0 * 1000, end.0 * 1000], |row| row.get(0))?
            .collect::<std::result::Result<_, _>>()
            .map_err(Into::into)
    }

    /// Only intended to be used by the undo code, as Anki can not sync revlog
    /// deletions.
    pub(crate) fn remove_revlog_entry(&self, id: RevlogId) -> Result<()> {
        self.db
            .prepare_cached("delete from revlog where id = ?")?
            .execute([id])?;
        Ok(())
    }

    pub(crate) fn get_revlog_entries_for_card(&self, cid: CardId) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(include_str!("get.sql"), " where cid=?"))?
            .query_and_then([cid], row_to_revlog_entry)?
            .collect()
    }

    #[cfg(test)]
    pub(crate) fn rwkv_historical_review_rows(
        &self,
        ignored_review_ids: &[RevlogId],
    ) -> Result<(Vec<RwkvHistoricalReviewRow>, Vec<i64>)> {
        self.rwkv_historical_review_rows_with_cutoffs(ignored_review_ids, &HashMap::new())
    }

    pub(crate) fn rwkv_historical_review_rows_with_cutoffs(
        &self,
        ignored_review_ids: &[RevlogId],
        preserved_learning_start_cutoffs: &HashMap<i64, i64>,
    ) -> Result<(Vec<RwkvHistoricalReviewRow>, Vec<i64>)> {
        let active_ignored_review_ids = if ignored_review_ids.is_empty() {
            Vec::new()
        } else {
            let mut ids = String::new();
            ids_to_string(&mut ids, ignored_review_ids);
            let active_sql = format!(
                "select r.id
                 from revlog r
                 join cards c on c.id = r.cid
                 where {RWKV_REPLAYED_ANSWER_SQL}
                   and c.type != 0
                   and r.id > coalesce((select max(id) from revlog
                     where cid = r.cid and {RWKV_FORGET_MARKER_SQL}), 0)
                   and r.id > ({RWKV_HISTORY_RESET_AFTER_SQL})
                   and r.id in {ids}
                 order by r.id"
            );
            self.db
                .prepare(&active_sql)?
                .query_map([], |row| row.get(0))?
                .collect::<std::result::Result<Vec<i64>, _>>()?
        };
        let mut rows =
            self.rwkv_historical_review_rows_unretained(ignored_review_ids, Default::default())?;
        // A cutoff needs a retained prefix to preserve. A legacy cutoff before
        // Forget must not turn the first post-reset Learning answer into a
        // continuation of the discarded sequence.
        let mut first_review_ids = HashMap::new();
        if !preserved_learning_start_cutoffs.is_empty() {
            for row in &rows {
                first_review_ids.entry(row.card_id).or_insert(row.review_id);
            }
        }
        let cutoffs = preserved_learning_start_cutoffs
            .iter()
            .filter(|(card_id, cutoff)| {
                first_review_ids
                    .get(*card_id)
                    .is_some_and(|first| first <= *cutoff)
            })
            .map(|(&card_id, &cutoff)| (card_id, cutoff))
            .collect();
        retain_rwkv_rows_from_latest_learning_start(&mut rows, &cutoffs);

        Ok((rows, active_ignored_review_ids))
    }

    /// The canonical rows of `card_ids` only, exactly as
    /// `rwkv_historical_review_rows_with_cutoffs` without cutoffs returns
    /// them for those cards: every filter and the replay start are per card.
    /// Reads each card's revlog through its index instead of the whole table.
    pub(crate) fn rwkv_historical_review_rows_for_cards(
        &self,
        card_ids: &[CardId],
        ignored_review_ids: &[RevlogId],
    ) -> Result<Vec<RwkvHistoricalReviewRow>> {
        if card_ids.is_empty() {
            return Ok(Vec::new());
        }
        let mut rows = self.rwkv_historical_review_rows_unretained(
            ignored_review_ids,
            RwkvHistoryScope {
                card_ids,
                ..Default::default()
            },
        )?;
        retain_rwkv_rows_from_latest_learning_start(&mut rows, &HashMap::new());
        Ok(rows)
    }

    /// The single source of the canonical row filters, in review id order and
    /// before the per-card replay start is applied. Empty ID lists are
    /// unrestricted.
    ///
    /// Two plain queries are joined in Rust, which is much cheaper than one
    /// SQL join on 200k+ reviews: the selected cards with their reset boundary
    /// (config/card-data key), and the revlog in rowid (review id) order, which
    /// needs no sort. The revlog query returns the replayed answers (minus the
    /// ignored ids) and the Forget markers (which the ignored ids never
    /// exclude). A card's history restarts after the later of its latest
    /// Forget marker and its reset boundary; the per-card replay start is
    /// derived by the callers. Forget keeps the revlog.
    pub(crate) fn rwkv_historical_review_rows_unretained(
        &self,
        ignored_review_ids: &[RevlogId],
        scope: RwkvHistoryScope<'_>,
    ) -> Result<Vec<RwkvHistoricalReviewRow>> {
        let ignored_clause = if ignored_review_ids.is_empty() {
            String::new()
        } else {
            let mut ids = String::new();
            ids_to_string(&mut ids, ignored_review_ids);
            format!("and r.id not in {ids}")
        };
        let mut card_clause = String::new();
        let mut revlog_clause = String::new();
        if !scope.include_new_cards {
            card_clause.push_str(" and c.type != 0");
        }
        if !scope.card_ids.is_empty() {
            let mut ids = String::new();
            ids_to_string(&mut ids, scope.card_ids);
            card_clause.push_str(&format!(" and c.id in {ids}"));
            revlog_clause.push_str(&format!(" and r.cid in {ids}"));
        }
        const HOME_DECK: &str = "case when c.odid != 0 then c.odid else c.did end";
        if !scope.deck_ids.is_empty() {
            card_clause.push_str(&format!(" and ({HOME_DECK}) in "));
            ids_to_string(&mut card_clause, scope.deck_ids);
        }
        if let Some(after) = scope.after_review_id {
            // A Forget at or before the boundary cannot exclude a later answer.
            // Read only changed cards, even when resuming a large collection.
            card_clause.push_str(&format!(
                " and c.id in (select cid from revlog where id > {after})"
            ));
            revlog_clause.push_str(&format!(" and r.id > {after}"));
        }

        struct CardInfo {
            note_id: i64,
            deck_id: i64,
            reset_after: i64,
        }
        let cards_sql = format!(
            "select c.id, c.nid, {HOME_DECK},
  {RWKV_HISTORY_RESET_AFTER_SQL}
from cards c
where 1{card_clause}"
        );
        let mut cards: HashMap<i64, CardInfo> = HashMap::new();
        {
            let mut stmt = self.db.prepare(&cards_sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                cards.insert(
                    row.get(0)?,
                    CardInfo {
                        note_id: row.get(1)?,
                        deck_id: row.get(2)?,
                        reset_after: row.get(3)?,
                    },
                );
            }
        }

        if cards.is_empty() {
            return Ok(Vec::new());
        }

        let revlog_sql = format!(
            "select r.id, r.cid, r.ease, r.time, r.type,
  cast(r.ivl as integer), cast(r.factor as integer)
from revlog r
where (({RWKV_REPLAYED_ANSWER_SQL} {ignored_clause})
    or ({RWKV_FORGET_MARKER_SQL}))
  {revlog_clause}
order by r.id"
        );
        let mut latest_forget: HashMap<i64, i64> = HashMap::new();
        let mut answers = Vec::new();
        {
            let mut stmt = self.db.prepare(&revlog_sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let review_id: i64 = row.get(0)?;
                let card_id: i64 = row.get(1)?;
                let ease: i64 = row.get(2)?;
                if ease == 0 {
                    // Forget marker; rows come in id order, so the last wins.
                    latest_forget.insert(card_id, review_id);
                    continue;
                }
                let Some(card) = cards.get(&card_id) else {
                    continue;
                };
                answers.push(RwkvHistoricalReviewRow {
                    review_id,
                    card_id,
                    note_id: card.note_id,
                    deck_id: card.deck_id,
                    ease,
                    duration_millis: row.get(3)?,
                    review_kind: row.get(4)?,
                    interval_days: row.get(5)?,
                    ease_factor: row.get(6)?,
                    is_learning_start: false,
                });
            }
        }
        answers.retain(|row| {
            let reset_id = latest_forget
                .get(&row.card_id)
                .copied()
                .unwrap_or(0)
                .max(cards[&row.card_id].reset_after);
            row.review_id > reset_id
        });
        Ok(answers)
    }

    pub(crate) fn get_revlog_entries_for_searched_cards_after_stamp(
        &self,
        after: TimestampSecs,
    ) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(
                include_str!("get.sql"),
                " where cid in (select cid from search_cids) and id >= ?"
            ))?
            .query_and_then([after.0 * 1000], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn get_revlog_entries_for_searched_cards(&self) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(
                include_str!("get.sql"),
                " where cid in (select cid from search_cids)"
            ))?
            .query_and_then([], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn get_revlog_entries_for_searched_cards_in_card_order(
        &self,
    ) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(
                include_str!("get.sql"),
                " where cid in (select cid from search_cids) order by cid, id"
            ))?
            .query_and_then([], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn get_revlog_entries_for_export_dataset(&self) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(
                include_str!("get.sql"),
                " where (ease between 1 and 4) or (ease = 0 and factor = 0)",
                " order by cid, id"
            ))?
            .query_and_then([], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn get_all_revlog_entries_in_card_order(&self) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(include_str!("get.sql"), " order by cid, id"))?
            .query_and_then([], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn get_all_revlog_entries(&self, after: TimestampSecs) -> Result<Vec<RevlogEntry>> {
        self.db
            .prepare_cached(concat!(include_str!("get.sql"), " where id >= ?"))?
            .query_and_then([after.0 * 1000], row_to_revlog_entry)?
            .collect()
    }

    pub(crate) fn studied_today(&self, day_cutoff: TimestampSecs) -> Result<StudiedToday> {
        let start = day_cutoff.adding_secs(-86_400).as_millis();
        self.db
            .prepare_cached(include_str!("studied_today.sql"))?
            .query_map(
                [
                    start.0,
                    RevlogReviewKind::Manual as i64,
                    RevlogReviewKind::Rescheduled as i64,
                ],
                |row| {
                    Ok(StudiedToday {
                        cards: row.get(0)?,
                        seconds: row.get(1)?,
                    })
                },
            )?
            .next()
            .unwrap()
            .map_err(Into::into)
    }

    pub(crate) fn studied_today_by_deck(
        &self,
        day_cutoff: TimestampSecs,
    ) -> Result<Vec<(DeckId, usize)>> {
        let start = day_cutoff.adding_secs(-86_400).as_millis();
        self.db
            .prepare_cached(include_str!("studied_today_by_deck.sql"))?
            .query_and_then([start.0], |row| -> Result<_> {
                Ok((DeckId(row.get(0)?), row.get(1)?))
            })?
            .collect()
    }
    pub(crate) fn upgrade_revlog_to_v2(&self) -> Result<()> {
        self.db
            .execute_batch(include_str!("v2_upgrade.sql"))
            .map_err(Into::into)
    }
}

/// Drops each card's reviews before its latest learning start, where a
/// learning start is a learning review not preceded by another learning
/// review. Cards without one keep their full history. `rows` must be in
/// review id order. A preserved cutoff prevents later learning sequences from
/// replacing that card's replay start; those later reviews are still replayed.
fn retain_rwkv_rows_from_latest_learning_start(
    rows: &mut Vec<RwkvHistoricalReviewRow>,
    preserved_learning_start_cutoffs: &HashMap<i64, i64>,
) {
    struct CardReplayStart {
        previous_kind: i64,
        latest_learning_start: Option<i64>,
        first_review_id: i64,
    }
    let mut starts: HashMap<i64, CardReplayStart> = HashMap::new();
    for row in rows.iter() {
        let may_start_learning = row.review_kind == 0
            && !preserved_learning_start_cutoffs
                .get(&row.card_id)
                .is_some_and(|cutoff| row.review_id > *cutoff);
        match starts.entry(row.card_id) {
            std::collections::hash_map::Entry::Vacant(entry) => {
                entry.insert(CardReplayStart {
                    previous_kind: row.review_kind,
                    latest_learning_start: may_start_learning.then_some(row.review_id),
                    first_review_id: row.review_id,
                });
            }
            std::collections::hash_map::Entry::Occupied(mut entry) => {
                let start = entry.get_mut();
                if may_start_learning && start.previous_kind != 0 {
                    start.latest_learning_start = Some(row.review_id);
                }
                start.previous_kind = row.review_kind;
            }
        }
    }
    rows.retain_mut(|row| {
        let start = &starts[&row.card_id];
        let start_id = start.latest_learning_start.unwrap_or(start.first_review_id);
        row.is_learning_start = Some(row.review_id) == start.latest_learning_start;
        row.review_id >= start_id
    });
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod test {
    use std::path::Path;

    use anki_i18n::I18n;

    use super::*;
    use crate::card::Card;

    fn create_test_storage() -> SqliteStorage {
        SqliteStorage::open_or_create(Path::new(":memory:"), &I18n::template_only(), false, false)
            .unwrap()
    }

    /// A revlog entry with a fixed card id, used where the card is irrelevant.
    fn revlog(id: i64, kind: RevlogReviewKind, taken_millis: u32) -> RevlogEntry {
        RevlogEntry {
            id: RevlogId(id),
            cid: CardId(1),
            button_chosen: 3,
            taken_millis,
            review_kind: kind,
            ..Default::default()
        }
    }

    fn review_for_card(id: i64, cid: CardId, button_chosen: u8) -> RevlogEntry {
        RevlogEntry {
            id: RevlogId(id),
            cid,
            button_chosen,
            review_kind: RevlogReviewKind::Review,
            ..Default::default()
        }
    }

    #[test]
    fn add_revlog_entry_returns_new_id_and_persists_unique_entry() {
        let storage = create_test_storage();
        let entry = revlog(1000, RevlogReviewKind::Review, 42);

        let added = storage.add_revlog_entry(&entry, false).unwrap();

        assert_eq!(added, Some(RevlogId(1000)));
        assert_eq!(
            storage.get_revlog_entry(RevlogId(1000)).unwrap(),
            Some(entry)
        );
    }

    #[test]
    fn add_revlog_entry_reassigns_id_on_collision_when_uniquify() {
        let storage = create_test_storage();
        storage
            .add_revlog_entry(&revlog(1000, RevlogReviewKind::Review, 0), false)
            .unwrap();

        let added = storage
            .add_revlog_entry(&revlog(1000, RevlogReviewKind::Review, 0), true)
            .unwrap();

        // uniquify picks max(id)+1, so the option is safe to unwrap
        assert_eq!(added, Some(RevlogId(1001)));
        assert!(storage.get_revlog_entry(RevlogId(1000)).unwrap().is_some());
        assert!(storage.get_revlog_entry(RevlogId(1001)).unwrap().is_some());
    }

    #[test]
    fn add_revlog_entry_returns_none_on_collision_without_uniquify() {
        let storage = create_test_storage();
        let original = revlog(1000, RevlogReviewKind::Review, 5);
        storage.add_revlog_entry(&original, false).unwrap();

        let dup = revlog(1000, RevlogReviewKind::Manual, 9);
        let added = storage.add_revlog_entry(&dup, false).unwrap();

        assert_eq!(added, None);
        // the original row must be left untouched (INSERT OR IGNORE)
        assert_eq!(
            storage.get_revlog_entry(RevlogId(1000)).unwrap(),
            Some(original)
        );
    }

    #[test]
    fn get_revlog_entries_for_card_returns_only_matching_entries() {
        let storage = create_test_storage();
        storage
            .add_revlog_entry(&review_for_card(1, CardId(10), 3), false)
            .unwrap();
        storage
            .add_revlog_entry(&review_for_card(2, CardId(10), 3), false)
            .unwrap();
        storage
            .add_revlog_entry(&review_for_card(3, CardId(20), 3), false)
            .unwrap();

        let for_card = storage.get_revlog_entries_for_card(CardId(10)).unwrap();

        assert_eq!(for_card.len(), 2);
        assert!(for_card.iter().all(|e| e.cid == CardId(10)));
        assert!(storage
            .get_revlog_entries_for_card(CardId(999))
            .unwrap()
            .is_empty());
    }

    #[test]
    fn unknown_review_kind_falls_back_to_default() {
        let storage = create_test_storage();
        // A future/unknown review kind must not error when read back.
        storage
            .db
            .execute(
                "insert into revlog (id, cid, usn, ease, ivl, lastIvl, factor, time, type) \
                 values (?,?,?,?,?,?,?,?,?)",
                params![100i64, 1i64, 0, 3, 0, 0, 0, 0, 99],
            )
            .unwrap();

        let entry = storage.get_revlog_entry(RevlogId(100)).unwrap().unwrap();

        assert_eq!(entry.review_kind, RevlogReviewKind::default());
    }

    #[test]
    fn time_of_last_review_returns_most_recent_qualifying_review() {
        let storage = create_test_storage();
        let cid = CardId(42);
        storage
            .add_revlog_entry(&review_for_card(1_000_000, cid, 3), false)
            .unwrap();
        storage
            .add_revlog_entry(&review_for_card(3_000_000, cid, 2), false)
            .unwrap();
        storage
            .add_revlog_entry(&review_for_card(2_000_000, cid, 4), false)
            .unwrap();

        let last = storage.time_of_last_review(cid).unwrap();

        // id is in millis; the stored review time is id / 1000
        assert_eq!(last, Some(TimestampSecs(3_000)));
    }

    #[test]
    fn time_of_last_review_ignores_entries_without_a_rating() {
        let storage = create_test_storage();
        let cid = CardId(7);
        // a reset entry has ease 0, so it is not a real review
        let reset = RevlogEntry {
            id: RevlogId(5_000_000),
            cid,
            button_chosen: 0,
            review_kind: RevlogReviewKind::Manual,
            ..Default::default()
        };
        storage.add_revlog_entry(&reset, false).unwrap();

        assert_eq!(storage.time_of_last_review(cid).unwrap(), None);
        assert_eq!(storage.time_of_last_review(CardId(999)).unwrap(), None);
    }

    #[test]
    fn studied_today_counts_reviews_in_window_excluding_manual_and_rescheduled() {
        let storage = create_test_storage();
        let day_cutoff = TimestampSecs(1_000_000);
        // window start (in millis) is (1_000_000 - 86_400) * 1000 = 913_600_000
        storage
            .add_revlog_entry(&revlog(950_000_000, RevlogReviewKind::Review, 5000), false)
            .unwrap();
        storage
            .add_revlog_entry(
                &revlog(950_000_001, RevlogReviewKind::Learning, 3000),
                false,
            )
            .unwrap();
        // excluded by kind
        storage
            .add_revlog_entry(&revlog(950_000_002, RevlogReviewKind::Manual, 9999), false)
            .unwrap();
        storage
            .add_revlog_entry(
                &revlog(950_000_003, RevlogReviewKind::Rescheduled, 9999),
                false,
            )
            .unwrap();
        // excluded by being before the window
        storage
            .add_revlog_entry(&revlog(900_000_000, RevlogReviewKind::Review, 9999), false)
            .unwrap();

        let studied = storage.studied_today(day_cutoff).unwrap();

        assert_eq!(studied.cards, 2);
        assert_eq!(studied.seconds, 8.0);
    }

    #[test]
    fn studied_today_returns_zero_for_empty_revlog() {
        let storage = create_test_storage();

        let studied = storage.studied_today(TimestampSecs(1_000_000)).unwrap();

        assert_eq!(studied.cards, 0);
        assert_eq!(studied.seconds, 0.0);
    }

    #[test]
    fn studied_today_by_deck_groups_by_home_deck_and_skips_unrated() {
        let mut col = Collection::new();
        let mut in_deck_100 = Card::default();
        let mut in_deck_200 = Card::default();
        let mut filtered_from_999 = Card::default();
        col.add_card(&mut in_deck_100).unwrap();
        col.add_card(&mut in_deck_200).unwrap();
        col.add_card(&mut filtered_from_999).unwrap();
        col.storage
            .db
            .execute(
                "update cards set did = 100, odid = 0 where id = ?",
                params![in_deck_100.id],
            )
            .unwrap();
        col.storage
            .db
            .execute(
                "update cards set did = 200, odid = 0 where id = ?",
                params![in_deck_200.id],
            )
            .unwrap();
        // a card currently in a filtered deck reports its original deck (odid)
        col.storage
            .db
            .execute(
                "update cards set did = 5, odid = 999 where id = ?",
                params![filtered_from_999.id],
            )
            .unwrap();

        let add = |id: i64, cid: CardId, button: u8| {
            col.storage
                .add_revlog_entry(&review_for_card(id, cid, button), false)
                .unwrap();
        };
        add(950_000_000, in_deck_100.id, 3);
        add(950_000_010, in_deck_200.id, 3);
        add(950_000_020, filtered_from_999.id, 3);
        // Repeated reviews still count as one studied card.
        add(950_000_025, in_deck_100.id, 3);
        // ease 0 is filtered out by the query
        add(950_000_030, in_deck_100.id, 0);

        let mut by_deck: Vec<(i64, usize)> = col
            .storage
            .studied_today_by_deck(TimestampSecs(1_000_000))
            .unwrap()
            .into_iter()
            .map(|(deck, count)| (deck.0, count))
            .collect();
        by_deck.sort();

        assert_eq!(by_deck, vec![(100, 1), (200, 1), (999, 1)]);
    }

    #[test]
    fn studied_today_by_deck_counts_only_cards_reviewed_after_day_start() {
        let storage = create_test_storage();
        let day_cutoff = TimestampSecs(1_000_000);
        let start = 913_600_000;
        for (id, stamp) in [(1, start - 1), (2, start), (3, start + 1)] {
            let card = Card {
                id: CardId(id),
                deck_id: DeckId(id),
                ..Default::default()
            };
            storage.add_card_if_unique(&card).unwrap();
            storage
                .add_revlog_entry(&review_for_card(stamp, card.id, 3), false)
                .unwrap();
        }

        assert_eq!(
            storage.studied_today_by_deck(day_cutoff).unwrap(),
            vec![(DeckId(3), 1)]
        );
    }

    #[test]
    fn studied_today_by_deck_requires_rating_and_review_kind_or_factor() {
        let cases = [
            (RevlogReviewKind::Learning, 3, 0, true),
            (RevlogReviewKind::Review, 3, 0, true),
            (RevlogReviewKind::Relearning, 3, 0, true),
            (RevlogReviewKind::Filtered, 3, 0, false),
            (RevlogReviewKind::Filtered, 3, 2500, true),
            (RevlogReviewKind::Manual, 3, 0, false),
            (RevlogReviewKind::Rescheduled, 3, 0, false),
            (RevlogReviewKind::Review, 0, 2500, false),
        ];
        for (kind, button, factor, counted) in cases {
            let storage = create_test_storage();
            let card = Card {
                id: CardId(1),
                ..Default::default()
            };
            storage.add_card_if_unique(&card).unwrap();
            let entry = RevlogEntry {
                review_kind: kind,
                ease_factor: factor,
                ..review_for_card(950_000_000, card.id, button)
            };
            storage.add_revlog_entry(&entry, false).unwrap();

            let expected = if counted {
                vec![(card.deck_id, 1)]
            } else {
                vec![]
            };
            assert_eq!(
                storage
                    .studied_today_by_deck(TimestampSecs(1_000_000))
                    .unwrap(),
                expected,
                "kind {kind:?}, button {button}, factor {factor}"
            );
        }
    }

    #[test]
    fn revlog_review_kind_from_sql_rejects_invalid_values() {
        assert!(matches!(
            <RevlogReviewKind as FromSql>::column_result(ValueRef::Integer(1)),
            Ok(RevlogReviewKind::Review)
        ));
        assert!(matches!(
            <RevlogReviewKind as FromSql>::column_result(ValueRef::Integer(99)),
            Err(FromSqlError::InvalidType)
        ));
        assert!(matches!(
            <RevlogReviewKind as FromSql>::column_result(ValueRef::Text(b"x")),
            Err(FromSqlError::InvalidType)
        ));
    }
}
