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
collection. The main-window close handler therefore defers profile unload until
the background operation count reaches zero.

## Backup work at close

The normal interval and change checks still apply after reviews. When a backup
is due, Anki checkpoints the database and reads a consistent snapshot while it
has exclusive access. It can then close the live collection while the backup
worker finishes. Application shutdown waits for that worker.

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
