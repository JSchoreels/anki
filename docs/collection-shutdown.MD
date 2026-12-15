# Collection Shutdown

When the main window is closed while a profile is loaded, Anki first closes
secondary windows, optionally syncs media and the collection, then unloads the
collection.

The unload path performs collection data operations on the GUI thread:

- reads the profile's last optimize timestamp
- may update that timestamp after optimizing
- reads `pragma quick_check` before closing
- may create a collection backup
- closes the collection database

Shutdown must not start those close-time collection operations while a
background `QueryOp` or `CollectionOp` is still active. Those operations
serialize access to the collection backend, and a synchronous close-time read on
the GUI thread can otherwise block until the background operation releases the
collection. Closing the main window, switching profiles and restoring backups
wait for these jobs to finish before syncing and again before closing the
collection. A task submitted through a collection operation keeps the original
collection and its open identity. Qt discards the task or its completion if the
profile has changed, even when the same file has been reopened.

## Full downloads and downgrades

Full download takes a verified backup before detaching the collection. If the
backup fails, Anki reports the original error, balances the temporary close
hooks and leaves the current collection open. After a transfer starts, only
the original client can claim the new collection handle.

Downgrade consumes the open collection even when conversion fails. A rejected
close during an active add-on transaction leaves the collection open. The
profile manager reads the schema version after conversion and reports every
profile it could not verify as version 11.

## Backup work at close

The normal interval and change checks still apply after reviews. When a backup
is due, Anki checkpoints the database and reads a consistent snapshot while it
has exclusive access. It can then close the live collection while the backup
worker finishes. On exit, the task manager waits for the backend's backup
on a background thread, without using the closed collection. Qt keeps
processing events even if the last window has closed. Repeated quit requests
share the pending shutdown. The main thread reports any failure before
closing the error handler, profile manager and web views. If the executor
has already stopped accepting work, shutdown waits synchronously to avoid
abandoning the backup.

The worker uses the same snapshot for SQLite's read-only integrity check and
for writing a complete `.colpkg`. On larger collections those operations can
run in parallel. SQLite needs rollback mode to open a memory buffer, so the
worker preserves the original header for the archive and its fingerprint.
Only the in-memory SQLite view uses the adjusted header.

Before publishing the archive, Anki decompresses the collection into a BLAKE3
hasher and checks the result against the snapshot. It also checks the ZIP and
media entries. If SQLite cannot attach the buffer, the worker verifies an
extracted temporary file instead. A failed integrity check prevents publication
and cleanup. Older archives without a verified fingerprint still use the
file-based check when needed for cleanup.
