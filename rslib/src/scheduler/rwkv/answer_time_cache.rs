// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

//! The answer-time head's history features after the whole canonical RWKV
//! history, kept between requests. The Card Info panel asks for them each
//! time a question is shown, and a full pass over the revlog holds the
//! collection for hundreds of milliseconds.
//!
//! The canonical rows are a union of per-card sets: a card's rows depend only
//! on its own revlog rows, card type and data, latest Forget marker, history
//! reset key and the ignored review ids. A refresh therefore re-derives the
//! rows of the cards that may have changed, with the same filters as the full
//! query, and replays the accumulator only when an older row changed. The
//! result is always the one a full recomputation gives.

use std::collections::HashMap;
use std::collections::HashSet;
use std::collections::VecDeque;

use super::*;
use crate::config::RWKV_HISTORY_RESET_CONFIG_PREFIX;
use crate::rwkv::AnswerTimeHistory;
use crate::rwkv::PushUndo;
use crate::undo::UndoableChange;

/// More changed cards than this in one operation drop the cache: the next
/// request rebuilds it rather than querying a huge `in (...)` list.
const MAX_TRACKED_CHANGED_CARDS: usize = 5_000;

/// The newest incremental pushes kept undoable: enough for a run of undone
/// answers between two refreshes.
const MAX_PUSH_JOURNAL: usize = 256;

/// The light record of one canonical row: all the answer-time features read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct AnswerTimeRow {
    review_id: i64,
    ease: i64,
    duration_millis: i64,
}

/// One push of the journal: the row pushed and how to take it back.
#[derive(Debug)]
struct JournalEntry {
    card_id: i64,
    review_id: i64,
    /// `last_pushed_id` before this push.
    previous_pushed_id: i64,
    undo: PushUndo,
}

/// Cheap values that change whenever a change the per-card refresh cannot
/// see happens: a revlog row removed or added below the newest id outside an
/// undo step, a card
/// deleted, a sync, or a history reset key written outside an operation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Snapshot {
    revlog_count: i64,
    revlog_max_id: i64,
    graves_count: i64,
    col_usn: i64,
    last_sync: i64,
    reset_key_count: i64,
    reset_key_max_mtime: i64,
}

pub(crate) struct RwkvAnswerTimeHistoryCache {
    /// The key: sorted, deduplicated ignored review ids.
    ignored_review_ids: Vec<RevlogId>,
    /// Each card's canonical rows, in review id order.
    rows_by_card: HashMap<i64, Vec<AnswerTimeRow>>,
    history: AnswerTimeHistory,
    /// The newest review id pushed into `history`.
    last_pushed_id: i64,
    /// The newest pushes into `history`, oldest first, when they were pushed
    /// incrementally (FastAppend or Rewind). A Full build or a Splice replay
    /// empties it: its entries are always the very last pushes.
    journal: VecDeque<JournalEntry>,
    snapshot: Snapshot,
    /// Cards changed by operations since the last refresh (card rows or their
    /// history reset key), recorded from the operations' undo steps.
    changed_cards: HashSet<i64>,
    /// Revlog rows that operations added or removed since the last refresh
    /// with an id at or below `snapshot.revlog_max_id`: the rows the
    /// `id > revlog_max_id` query cannot see (an undone answer's row, the row
    /// a redo puts back with its original id). Rows above that id need no
    /// count: the query sees exactly the ones still present.
    revlog_added_at_or_below_max: i64,
    revlog_removed_at_or_below_max: i64,
    /// How the last request got the history (logged; read by tests).
    last_refresh: RefreshPath,
}

impl std::fmt::Debug for RwkvAnswerTimeHistoryCache {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RwkvAnswerTimeHistoryCache")
            .field("ignored_review_ids", &self.ignored_review_ids.len())
            .field("cards", &self.rows_by_card.len())
            .field("reviews", &self.history.reviews())
            .field("last_pushed_id", &self.last_pushed_id)
            .field("journal", &self.journal.len())
            .field("snapshot", &self.snapshot)
            .field("changed_cards", &self.changed_cards.len())
            .field("last_refresh", &self.last_refresh)
            .finish()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RefreshPath {
    Full,
    Unchanged,
    FastAppend,
    /// The newest pushes were taken back from the journal (an undone answer),
    /// then any newer rows appended.
    Rewind,
    Splice,
}

impl RwkvAnswerTimeHistoryCache {
    #[cfg(test)]
    pub(crate) fn last_refresh(&self) -> RefreshPath {
        self.last_refresh
    }

    /// If the newest journal entries are exactly the `removed` rows, the
    /// `last_pushed_id` once they are taken back.
    fn rewound_last_pushed_id(&self, removed: &HashSet<(i64, i64)>) -> Option<i64> {
        let first = self.journal.len().checked_sub(removed.len())?;
        let covered = self
            .journal
            .range(first..)
            .all(|entry| removed.contains(&(entry.card_id, entry.review_id)));
        // Review ids are unique, so `removed.len()` distinct matches are the
        // whole set.
        covered.then(|| {
            self.journal
                .get(first)
                .map_or(self.last_pushed_id, |entry| entry.previous_pushed_id)
        })
    }

    fn push_journaled(&mut self, card_id: i64, row: AnswerTimeRow) {
        let undo = self
            .history
            .push_undoable(card_id, row.ease, row.duration_millis);
        if self.journal.len() == MAX_PUSH_JOURNAL {
            self.journal.pop_front();
        }
        self.journal.push_back(JournalEntry {
            card_id,
            review_id: row.review_id,
            previous_pushed_id: self.last_pushed_id,
            undo,
        });
        self.last_pushed_id = row.review_id;
    }
}

impl Collection {
    /// The answer-time history after the canonical RWKV history with these
    /// ignored review ids, refreshed from the cache when possible.
    pub(crate) fn rwkv_answer_time_history(
        &mut self,
        ignored_review_ids: Vec<i64>,
    ) -> Result<&AnswerTimeHistory> {
        let started = std::time::Instant::now();
        let mut key = ignored_review_ids
            .into_iter()
            .map(RevlogId)
            .collect::<Vec<_>>();
        key.sort_unstable();
        key.dedup();
        let snapshot = self.rwkv_answer_time_snapshot()?;
        let cache = self
            .state
            .rwkv_answer_time_history
            .take()
            .filter(|cache| cache.ignored_review_ids == key);
        let (mut cache, path) = match cache {
            Some(cache) => self.refresh_rwkv_answer_time_cache(cache, snapshot)?,
            None => (
                self.build_rwkv_answer_time_cache(key, snapshot)?,
                RefreshPath::Full,
            ),
        };
        cache.last_refresh = path;
        tracing::debug!(
            path = ?path,
            reviews = cache.history.reviews(),
            elapsed_ms = started.elapsed().as_secs_f64() * 1000.0,
            "computed RWKV answer-time history features in Rust"
        );
        Ok(&self.state.rwkv_answer_time_history.insert(cache).history)
    }

    /// Record the cards an operation changed, from its undo step, before the
    /// step is closed. Without an undo step the changes are unknown. During
    /// undo and redo the step is the one being recorded for the opposite
    /// queue, so it holds the changes just applied (an undone answer shows as
    /// a removed revlog row).
    pub(crate) fn note_rwkv_answer_time_history_changes(&mut self, have_op: bool) {
        let Some(revlog_max_id) = self
            .state
            .rwkv_answer_time_history
            .as_ref()
            .map(|cache| cache.snapshot.revlog_max_id)
        else {
            return;
        };
        let Some(step) = have_op.then(|| self.current_undo_op()).flatten() else {
            self.state.rwkv_answer_time_history = None;
            return;
        };
        let mut changed = Vec::new();
        let (mut added_at_or_below_max, mut removed_at_or_below_max) = (0, 0);
        for change in &step.changes {
            match change {
                UndoableChange::Card(change) => changed.push(change.card_id().0),
                UndoableChange::Revlog(change) => {
                    let (entry, added) = change.entry();
                    changed.push(entry.cid.0);
                    if entry.id.0 <= revlog_max_id {
                        if added {
                            added_at_or_below_max += 1;
                        } else {
                            removed_at_or_below_max += 1;
                        }
                    }
                }
                UndoableChange::Config(change) => {
                    if let Some(card_id) = change
                        .key()
                        .strip_prefix(RWKV_HISTORY_RESET_CONFIG_PREFIX)
                        .and_then(|id| id.parse().ok())
                    {
                        changed.push(card_id);
                    }
                }
                _ => {}
            }
        }
        let cache = self.state.rwkv_answer_time_history.as_mut().unwrap();
        cache.changed_cards.extend(changed);
        cache.revlog_added_at_or_below_max += added_at_or_below_max;
        cache.revlog_removed_at_or_below_max += removed_at_or_below_max;
        if cache.changed_cards.len() > MAX_TRACKED_CHANGED_CARDS {
            self.state.rwkv_answer_time_history = None;
        }
    }

    fn rwkv_answer_time_snapshot(&self) -> Result<Snapshot> {
        let db = &self.storage.db;
        let (revlog_count, revlog_max_id) = db
            .prepare_cached("select count(), coalesce(max(id), 0) from revlog")?
            .query_row([], |row| Ok((row.get(0)?, row.get(1)?)))?;
        let graves_count = db
            .prepare_cached("select count() from graves")?
            .query_row([], |row| row.get(0))?;
        let (col_usn, last_sync) = db
            .prepare_cached("select usn, ls from col")?
            .query_row([], |row| Ok((row.get(0)?, row.get(1)?)))?;
        let (reset_key_count, reset_key_max_mtime) = db
            .prepare_cached(
                "select count(), coalesce(max(mtime_secs), 0) from config
                 where key >= 'rwkvHistoryReset_' and key < 'rwkvHistoryReset`'",
            )?
            .query_row([], |row| Ok((row.get(0)?, row.get(1)?)))?;
        Ok(Snapshot {
            revlog_count,
            revlog_max_id,
            graves_count,
            col_usn,
            last_sync,
            reset_key_count,
            reset_key_max_mtime,
        })
    }

    fn build_rwkv_answer_time_cache(
        &self,
        ignored_review_ids: Vec<RevlogId>,
        snapshot: Snapshot,
    ) -> Result<RwkvAnswerTimeHistoryCache> {
        let (rows, _) = self
            .storage
            .rwkv_historical_review_rows_with_cutoffs(&ignored_review_ids, &HashMap::new())?;
        let mut history = AnswerTimeHistory::new();
        let mut rows_by_card: HashMap<i64, Vec<AnswerTimeRow>> = HashMap::new();
        let mut last_pushed_id = i64::MIN;
        for row in rows {
            history.push(row.card_id, row.ease, row.duration_millis);
            last_pushed_id = row.review_id;
            rows_by_card
                .entry(row.card_id)
                .or_default()
                .push(answer_time_row(&row));
        }
        Ok(RwkvAnswerTimeHistoryCache {
            ignored_review_ids,
            rows_by_card,
            history,
            last_pushed_id,
            journal: VecDeque::new(),
            snapshot,
            changed_cards: HashSet::new(),
            revlog_added_at_or_below_max: 0,
            revlog_removed_at_or_below_max: 0,
            last_refresh: RefreshPath::Full,
        })
    }

    fn refresh_rwkv_answer_time_cache(
        &self,
        mut cache: RwkvAnswerTimeHistoryCache,
        snapshot: Snapshot,
    ) -> Result<(RwkvAnswerTimeHistoryCache, RefreshPath)> {
        let old = cache.snapshot;
        let added_at_or_below_max = std::mem::take(&mut cache.revlog_added_at_or_below_max);
        let removed_at_or_below_max = std::mem::take(&mut cache.revlog_removed_at_or_below_max);
        let rebuild = |cache: RwkvAnswerTimeHistoryCache| -> Result<_> {
            Ok((
                self.build_rwkv_answer_time_cache(cache.ignored_review_ids, snapshot)?,
                RefreshPath::Full,
            ))
        };
        if snapshot.graves_count != old.graves_count
            || snapshot.col_usn != old.col_usn
            || snapshot.last_sync != old.last_sync
            || snapshot.reset_key_count < old.reset_key_count
        {
            return rebuild(cache);
        }
        let new_revlog_cards = self
            .storage
            .db
            .prepare_cached("select cid from revlog where id > ?")?
            .query_map([old.revlog_max_id], |row| row.get::<_, i64>(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        // Any revlog row removed, or added at or below the old newest id,
        // other than those the operations' undo steps recorded (their cards
        // are already in `changed_cards`).
        if snapshot.revlog_count
            != old.revlog_count + new_revlog_cards.len() as i64 + added_at_or_below_max
                - removed_at_or_below_max
        {
            return rebuild(cache);
        }
        let mut candidates = std::mem::take(&mut cache.changed_cards);
        candidates.extend(new_revlog_cards);
        let changed_reset_keys = self
            .storage
            .db
            .prepare_cached(
                "select key from config
                 where key >= 'rwkvHistoryReset_' and key < 'rwkvHistoryReset`'
                   and mtime_secs >= ?",
            )?
            .query_map([old.reset_key_max_mtime], |row| row.get::<_, String>(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        // A key that names no card id matches no card in the full query
        // either (it compares the key with `'rwkvHistoryReset_' || c.id`).
        candidates.extend(changed_reset_keys.iter().filter_map(|key| {
            key.strip_prefix(RWKV_HISTORY_RESET_CONFIG_PREFIX)?
                .parse::<i64>()
                .ok()
        }));
        cache.snapshot = snapshot;
        if candidates.is_empty() {
            return Ok((cache, RefreshPath::Unchanged));
        }

        let card_ids = candidates.iter().copied().map(CardId).collect::<Vec<_>>();
        let mut new_rows: HashMap<i64, Vec<AnswerTimeRow>> =
            candidates.iter().map(|&card| (card, Vec::new())).collect();
        for row in self
            .storage
            .rwkv_historical_review_rows_for_cards(&card_ids, &cache.ignored_review_ids)?
        {
            new_rows
                .get_mut(&row.card_id)
                .unwrap()
                .push(answer_time_row(&row));
        }

        // Each changed card keeps a prefix of its old rows: the rest of the old
        // rows were removed and the rest of the new ones added.
        let mut removed = HashSet::new();
        let mut added = Vec::new();
        for (card, rows) in &new_rows {
            let old_rows = cache.rows_by_card.get(card).map_or(&[][..], Vec::as_slice);
            let kept = old_rows
                .iter()
                .zip(rows)
                .take_while(|(old, new)| old == new)
                .count();
            removed.extend(old_rows[kept..].iter().map(|row| (*card, row.review_id)));
            added.extend(rows[kept..].iter().map(|row| (*card, *row)));
        }
        // Fast path: the removed rows are the newest pushes (an undone answer)
        // and every added row is newer than what remains, so taking them back
        // and appending gives the full replay order.
        let rewind_to = cache
            .rewound_last_pushed_id(&removed)
            .filter(|&last| added.iter().all(|(_, row)| row.review_id > last));
        let path = if rewind_to.is_some() {
            for _ in 0..removed.len() {
                let entry = cache.journal.pop_back().unwrap();
                cache.history.pop(entry.undo);
                cache.last_pushed_id = entry.previous_pushed_id;
            }
            added.sort_unstable_by_key(|(_, row)| row.review_id);
            for (card, row) in added {
                cache.push_journaled(card, row);
            }
            if removed.is_empty() {
                RefreshPath::FastAppend
            } else {
                RefreshPath::Rewind
            }
        } else {
            RefreshPath::Splice
        };
        for (card, rows) in new_rows {
            if rows.is_empty() {
                cache.rows_by_card.remove(&card);
            } else {
                cache.rows_by_card.insert(card, rows);
            }
        }
        if let RefreshPath::Splice = path {
            // An older row changed: replay the in-memory rows in id order.
            let mut all = cache
                .rows_by_card
                .iter()
                .flat_map(|(card, rows)| rows.iter().map(|row| (*card, *row)))
                .collect::<Vec<_>>();
            all.sort_unstable_by_key(|(_, row)| row.review_id);
            cache.history = AnswerTimeHistory::new();
            cache.last_pushed_id = i64::MIN;
            cache.journal.clear();
            for (card, row) in all {
                cache.history.push(card, row.ease, row.duration_millis);
                cache.last_pushed_id = row.review_id;
            }
        }
        Ok((cache, path))
    }
}

fn answer_time_row(row: &RwkvHistoricalReviewRow) -> AnswerTimeRow {
    AnswerTimeRow {
        review_id: row.review_id,
        ease: row.ease,
        duration_millis: row.duration_millis,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn push_journal_only_rewinds_the_newest_pushes_it_still_holds() {
        let mut cache = RwkvAnswerTimeHistoryCache {
            ignored_review_ids: Vec::new(),
            rows_by_card: HashMap::new(),
            history: AnswerTimeHistory::new(),
            last_pushed_id: i64::MIN,
            journal: VecDeque::new(),
            snapshot: Snapshot {
                revlog_count: 0,
                revlog_max_id: 0,
                graves_count: 0,
                col_usn: 0,
                last_sync: 0,
                reset_key_count: 0,
                reset_key_max_mtime: 0,
            },
            changed_cards: HashSet::new(),
            revlog_added_at_or_below_max: 0,
            revlog_removed_at_or_below_max: 0,
            last_refresh: RefreshPath::Full,
        };
        let pushes = MAX_PUSH_JOURNAL as i64 + 10;
        for id in 1..=pushes {
            cache.push_journaled(
                id % 7,
                AnswerTimeRow {
                    review_id: id,
                    ease: 3,
                    duration_millis: 1000 + id,
                },
            );
        }
        assert_eq!(cache.journal.len(), MAX_PUSH_JOURNAL);
        let rows =
            |ids: std::ops::RangeInclusive<i64>| ids.map(|id| (id % 7, id)).collect::<HashSet<_>>();
        assert_eq!(cache.rewound_last_pushed_id(&HashSet::new()), Some(pushes));
        assert_eq!(
            cache.rewound_last_pushed_id(&rows(pushes - 1..=pushes)),
            Some(pushes - 2)
        );
        // Not the newest pushes.
        assert_eq!(
            cache.rewound_last_pushed_id(&rows(pushes - 2..=pushes - 1)),
            None
        );
        // The whole journal, but no more: the oldest pushes were dropped.
        assert_eq!(cache.rewound_last_pushed_id(&rows(11..=pushes)), Some(10));
        assert_eq!(cache.rewound_last_pushed_id(&rows(10..=pushes)), None);
    }
}
