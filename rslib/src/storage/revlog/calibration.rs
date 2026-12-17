// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::HashMap;

use super::FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE;
use super::FSRS_REVIEW_RETRIEVABILITY_SAMPLE_ROLES;
use super::RWKV_REPLAYED_ANSWER_SQL;
use super::RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE;
use crate::error::Result;
use crate::storage::ids_to_string;
use crate::storage::SqliteStorage;

impl SqliteStorage {
    pub(crate) fn active_fsrs_validation_folds(&self, through: i64) -> Result<HashMap<i64, u32>> {
        self.active_calibration_folds(
            through,
            FSRS_REVIEW_RETRIEVABILITY_CACHE_TABLE,
            &format!("sample_role in ({FSRS_REVIEW_RETRIEVABILITY_SAMPLE_ROLES})"),
            "validation_fold",
        )
    }

    pub(crate) fn active_rwkv_test_folds(&self, through: i64) -> Result<HashMap<i64, u32>> {
        self.active_calibration_folds(
            through,
            RWKV_REVIEW_RETRIEVABILITY_CACHE_TABLE,
            "sample_role in ('test_fold', 'post_optimization') or
             (sample_role = 'final_fit' and source in ('rwkv_calibration_train', 'rwkv_calibration_recompute'))",
            "test_fold",
        )
    }

    // A newer prediction supersedes a fold. A fold tied with a final fit is
    // still visible in the graph and must be included in the comparison.
    fn active_calibration_folds(
        &self,
        through: i64,
        table: &str,
        eligible: &str,
        role: &str,
    ) -> Result<HashMap<i64, u32>> {
        let table = Self::qualified_retrievability_cache_table(table);
        // With stale statistics SQLite can rerun a grouped join for every fold.
        // Compute the latest timestamp before filtering to the requested role.
        let sql = format!(
            "with predictions as (
               select revlog_id, sample_role, fold_index, updated_at,
                      max(updated_at) over (partition by revlog_id) as latest
               from {table}
               where revlog_id between 1 and ?1 and ({eligible})
             )
             select revlog_id, fold_index from predictions
             where updated_at = latest and sample_role = ?2 and fold_index >= 0"
        );
        let mut stmt = self.db.prepare_cached(&sql)?;
        let rows = stmt.query_map(rusqlite::params![through, role], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })?;
        rows.collect::<rusqlite::Result<_>>().map_err(Into::into)
    }

    /// Locate the latest learning start using the entire history before
    /// applying the cutoff. A later restart can supersede earlier answers.
    pub(crate) fn rwkv_historical_review_count(
        &self,
        through: i64,
        deck_ids: &[i64],
    ) -> Result<i64> {
        let mut deck_filter = String::new();
        if !deck_ids.is_empty() {
            deck_filter.push_str("and (case when c.odid != 0 then c.odid else c.did end) in ");
            ids_to_string(&mut deck_filter, deck_ids);
        }
        let sql = format!(
            "with eligible as (
               select r.id, r.cid, r.type,
                      lag(r.type) over (partition by r.cid order by r.id) as previous_type
               from revlog r join cards c on c.id = r.cid
               where {RWKV_REPLAYED_ANSWER_SQL} {deck_filter}
             ), retained_starts as (
               select cid, max(id) as start_id from eligible
               where type = 0 and (previous_type is null or previous_type != 0)
               group by cid
             )
             select count() from eligible e join retained_starts s using (cid)
             where e.id >= s.start_id and e.id <= ?"
        );
        Ok(self.db.query_row(&sql, [through], |row| row.get(0))?)
    }
}
