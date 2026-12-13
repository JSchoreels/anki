// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::thread;
use std::thread::ThreadId;

use crate::error::DbErrorKind;
use crate::prelude::*;
use crate::undo::UndoManager;

/// A DBProxy transaction spans multiple backend calls. Rust operations still
/// use their normal savepoints, but their undo changes are provisional.
#[derive(Debug)]
pub(super) struct DbTransaction {
    // Python callbacks are synchronous. Legacy mobile clients can switch threads.
    owner: Option<ThreadId>,
    undo: UndoManager,
    modified: bool,
}

impl Collection {
    pub(crate) fn check_transaction_owner(&self) -> Result<()> {
        if let Some(owner) = self.state.db_transaction.as_ref().and_then(|txn| txn.owner) {
            if owner != thread::current().id() {
                return Err(AnkiError::db_error(
                    "Another thread owns the active collection transaction",
                    DbErrorKind::Other,
                ));
            }
        }
        Ok(())
    }

    pub(crate) fn ensure_no_db_transaction(&self) -> Result<()> {
        if self.state.db_transaction.is_some() {
            return Err(AnkiError::db_error(
                "Cannot perform this operation during an active collection transaction",
                DbErrorKind::Other,
            ));
        }
        Ok(())
    }

    pub(crate) fn begin_db_transaction(&mut self, bind_to_thread: bool) -> Result<()> {
        if self.state.db_transaction.is_some() {
            return Err(AnkiError::db_error(
                "Nested collection transactions are not supported",
                DbErrorKind::Other,
            ));
        }
        self.storage.begin_trx()?;
        self.state.db_transaction = Some(DbTransaction {
            owner: bind_to_thread.then(|| thread::current().id()),
            undo: self.state.undo.clone(),
            modified: self.state.modified_by_dbproxy,
        });
        Ok(())
    }

    pub(crate) fn commit_db_transaction(&mut self) -> Result<()> {
        if self.state.modified_by_dbproxy {
            self.storage.set_modified_time(TimestampMillis::now())?;
        }
        self.storage.commit_trx()?;
        self.state.modified_by_dbproxy = false;
        self.state.db_transaction = None;
        Ok(())
    }

    pub(crate) fn rollback_db_transaction(&mut self) -> Result<()> {
        self.storage.rollback_trx()?;
        if let Some(txn) = self.state.db_transaction.take() {
            self.state.undo = txn.undo;
            self.state.modified_by_dbproxy = txn.modified;
        }
        self.clear_caches();
        self.clear_study_queues();
        self.state.rwkv_retrievability_scores = None;
        self.state.scheduler_info = None;
        self.state.active_browser_columns = None;
        Ok(())
    }
}
