// Copyright: Anki Software, LLC and contributors
// License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

use std::collections::BTreeSet;
use std::fs::read_dir;
use std::fs::remove_file;
use std::fs::DirEntry;
use std::path::Path;
use std::path::PathBuf;
use std::thread;
use std::thread::JoinHandle;
use std::time::SystemTime;

use anki_io::read_locked_db_file;
use anki_proto::config::preferences::BackupLimits;
use chrono::prelude::*;
use itertools::Itertools;
use serde::Deserialize;
use serde::Serialize;
use tracing::error;
use tracing::warn;

use crate::import_export::package::check_colpkg_header;
use crate::import_export::package::colpkg_hash;
use crate::import_export::package::export_colpkg_from_data;
use crate::import_export::package::validate_colpkg;
use crate::prelude::*;

const BACKUP_FORMAT_STRING: &str = "backup-%Y-%m-%d-%H.%M.%S.colpkg";
const BACKUP_CACHE: &str = ".anki-backup-cache-v1.json";

impl Collection {
    /// Create a backup if enough time has elapsed, or if forced.
    /// Returns a handle that can be awaited if a backup was created.
    pub fn maybe_backup(
        &mut self,
        backup_folder: impl AsRef<Path> + Send + 'static,
        force: bool,
    ) -> Result<Option<JoinHandle<Result<()>>>> {
        if !self.changed_since_last_backup()? {
            return Ok(None);
        }
        let limits = self.get_backup_limits();
        let folder = backup_folder.as_ref();
        if !force && has_recent_backup(folder, limits.minimum_interval_mins)? {
            return Ok(None);
        }
        self.storage.checkpoint()?;
        let col_data = read_locked_db_file(&self.col_path)?;
        let snapshot_modified = self.storage.get_collection_timestamps()?.collection_change;
        let last_backup_modified = self.state.last_backup_modified.clone();
        let cache = BackupCache::load(folder);
        if !force && cache.matches_latest(folder, snapshot_modified, &col_data) {
            *last_backup_modified.lock().unwrap() = Some(snapshot_modified);
            return Ok(None);
        }
        let tr = self.tr.clone();
        Ok(Some(thread::spawn(move || {
            backup_inner(
                &col_data,
                backup_folder.as_ref(),
                limits,
                &tr,
                cache,
                snapshot_modified,
            )?;
            *last_backup_modified.lock().unwrap() = Some(snapshot_modified);
            Ok(())
        })))
    }
}

/// Only fully validated archives enter the cache. Always hash the file again
/// before reusing a result, even if its name, size and timestamps still match.
#[derive(Default, Deserialize, Serialize)]
struct BackupCache {
    snapshot_modified: Option<TimestampMillis>,
    snapshot_hash: String,
    archive_hash: String,
    verified: BTreeSet<String>,
}

impl BackupCache {
    fn load(folder: &Path) -> Self {
        anki_io::read_file(folder.join(BACKUP_CACHE))
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or_default()
    }

    fn save(&self, folder: &Path) -> Result<()> {
        let mut file = anki_io::new_tempfile_in(folder)?;
        serde_json::to_writer(&mut file, self)?;
        anki_io::atomic_rename(file, &folder.join(BACKUP_CACHE), false)?;
        Ok(())
    }

    fn matches_latest(&self, folder: &Path, modified: TimestampMillis, data: &[u8]) -> bool {
        // Keep hashing off the collection lock for changed collections. An
        // equal timestamp alone cannot identify a restored or replaced file.
        self.snapshot_modified == Some(modified)
            && self.snapshot_hash == blake3::hash(data).to_string()
            && backups_in_folder(folder)
                .ok()
                .and_then(|backups| backups.max_by_key(|backup| backup.datetime))
                .and_then(|latest| colpkg_hash(&latest.path).ok())
                .is_some_and(|hash| hash == self.archive_hash)
    }
}

fn backups_in_folder(folder: &Path) -> Result<impl Iterator<Item = Backup>> {
    Ok(read_dir(folder)?.filter_map(|entry| entry.ok().and_then(Backup::from_entry)))
}

fn has_recent_backup(backup_folder: &Path, recent_mins: u32) -> Result<bool> {
    let recent_secs = u64::from(recent_mins) * 60;
    let now = SystemTime::now();
    Ok(backups_in_folder(backup_folder)?
        .filter(|backup| {
            let Ok(meta) = backup.path.metadata() else {
                return false;
            };
            // created time unsupported on Android
            #[cfg(target_os = "android")]
            let time = meta.modified();
            #[cfg(not(target_os = "android"))]
            let time = meta.created();
            time.ok()
                .and_then(|time| now.duration_since(time).ok())
                .is_some_and(|duration| duration.as_secs() < recent_secs)
        })
        // Runs with the collection locked on every periodic check, so only the
        // header is read; archives were fully validated when they were written.
        .any(|backup| backup.has_usable_header()))
}

fn backup_inner(
    col_data: &[u8],
    folder: &Path,
    limits: BackupLimits,
    tr: &I18n,
    mut cache: BackupCache,
    snapshot_modified: TimestampMillis,
) -> Result<()> {
    let out_path = folder.join(Local::now().format(BACKUP_FORMAT_STRING).to_string());
    cache.archive_hash = export_colpkg_from_data(out_path, col_data, tr)?;
    cache.snapshot_modified = Some(snapshot_modified);
    cache.snapshot_hash = blake3::hash(col_data).to_string();
    cache.verified.insert(cache.archive_hash.clone());
    thin_backups(folder, limits, Local::now(), &mut cache)?;
    if let Err(error) = cache.save(folder) {
        warn!(?error, "could not cache backup verification");
    }
    Ok(())
}

fn thin_backups(
    backup_folder: &Path,
    limits: BackupLimits,
    now: DateTime<Local>,
    cache: &mut BackupCache,
) -> Result<()> {
    let backups: Vec<_> = backups_in_folder(backup_folder)?.collect();
    // If all candidates fit, leave every file in place without extracting old
    // collections. Before any deletion, validate which archives can occupy slots.
    if BackupFilter::new(now, limits)
        .obsolete_backups(backups.iter().cloned())
        .is_empty()
    {
        return Ok(());
    }
    // Drop hashes for files that have disappeared since the last rotation.
    let previous = std::mem::take(&mut cache.verified);
    let usable = backups.into_iter().filter(|backup| {
        backup.passes(|path| {
            let hash = colpkg_hash(path)?;
            if !previous.contains(&hash) && !cache.verified.contains(&hash) {
                validate_colpkg(path)?;
            }
            cache.verified.insert(hash);
            Ok(())
        })
    });
    let obsolete_backups = BackupFilter::new(now, limits).obsolete_backups(usable);
    for backup in obsolete_backups {
        if let Err(error) = remove_file(&backup.path) {
            error!("failed to remove {:?}: {error:?}", &backup.path);
        };
    }

    Ok(())
}

fn datetime_from_file_name(file_name: &str) -> Option<DateTime<Local>> {
    NaiveDateTime::parse_from_str(file_name, BACKUP_FORMAT_STRING)
        .ok()
        .and_then(|datetime| Local.from_local_datetime(&datetime).latest())
}

#[derive(Debug, PartialEq, Eq, Clone)]
struct Backup {
    path: PathBuf,
    datetime: DateTime<Local>,
}

impl Backup {
    /// Serial day number
    fn day(&self) -> i32 {
        self.datetime.num_days_from_ce()
    }

    /// Serial week number, starting on Monday
    fn week(&self) -> i32 {
        // Day 1 (01/01/01) was a Monday, meaning week rolled over on Sunday (when day %
        // 7 == 0). We subtract 1 to shift the rollover to Monday.
        (self.day() - 1) / 7
    }

    /// Serial month number
    fn month(&self) -> u32 {
        self.datetime.year() as u32 * 12 + self.datetime.month()
    }
}

impl Backup {
    fn from_entry(entry: DirEntry) -> Option<Self> {
        if !entry.file_type().ok()?.is_file() {
            return None;
        }
        entry
            .file_name()
            .to_str()
            .and_then(datetime_from_file_name)
            .map(|datetime| Self {
                path: entry.path(),
                datetime,
            })
    }

    fn has_usable_header(&self) -> bool {
        self.passes(check_colpkg_header)
    }

    fn passes(&self, check: impl FnOnce(&Path) -> Result<()>) -> bool {
        match check(&self.path) {
            Ok(()) => true,
            Err(error) => {
                warn!(path = ?self.path, ?error, "ignoring unreadable backup");
                false
            }
        }
    }
}

#[derive(Debug)]
struct BackupFilter {
    yesterday: i32,
    last_kept_day: i32,
    last_kept_week: i32,
    last_kept_month: u32,
    limits: BackupLimits,
    obsolete: Vec<Backup>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BackupStage {
    Daily,
    Weekly,
    Monthly,
}

impl BackupFilter {
    fn new(today: DateTime<Local>, limits: BackupLimits) -> Self {
        Self {
            yesterday: today.num_days_from_ce() - 1,
            last_kept_day: i32::MAX,
            last_kept_week: i32::MAX,
            last_kept_month: u32::MAX,
            limits,
            obsolete: Vec::new(),
        }
    }

    fn obsolete_backups(mut self, backups: impl Iterator<Item = Backup>) -> Vec<Backup> {
        use BackupStage::*;

        for backup in backups
            .sorted_unstable_by_key(|b| b.datetime.timestamp())
            .rev()
        {
            if self.is_recent(&backup) {
                self.mark_fresh(None, backup);
            } else if self.remaining(Daily) {
                self.mark_fresh_or_obsolete(Daily, backup);
            } else if self.remaining(Weekly) {
                self.mark_fresh_or_obsolete(Weekly, backup);
            } else if self.remaining(Monthly) {
                self.mark_fresh_or_obsolete(Monthly, backup);
            } else {
                self.mark_obsolete(backup);
            }
        }

        self.obsolete
    }

    fn is_recent(&self, backup: &Backup) -> bool {
        backup.day() >= self.yesterday
    }

    fn remaining(&self, stage: BackupStage) -> bool {
        match stage {
            BackupStage::Daily => self.limits.daily > 0,
            BackupStage::Weekly => self.limits.weekly > 0,
            BackupStage::Monthly => self.limits.monthly > 0,
        }
    }

    fn mark_fresh_or_obsolete(&mut self, stage: BackupStage, backup: Backup) {
        let keep = match stage {
            BackupStage::Daily => backup.day() < self.last_kept_day,
            BackupStage::Weekly => backup.week() < self.last_kept_week,
            BackupStage::Monthly => backup.month() < self.last_kept_month,
        };
        if keep {
            self.mark_fresh(Some(stage), backup);
        } else {
            self.mark_obsolete(backup);
        }
    }

    /// Adjusts limits as per the stage of the kept backup, and last kept times.
    fn mark_fresh(&mut self, stage: Option<BackupStage>, backup: Backup) {
        self.last_kept_day = backup.day();
        self.last_kept_week = backup.week();
        self.last_kept_month = backup.month();
        match stage {
            None => (),
            Some(BackupStage::Daily) => self.limits.daily -= 1,
            Some(BackupStage::Weekly) => self.limits.weekly -= 1,
            Some(BackupStage::Monthly) => self.limits.monthly -= 1,
        }
    }

    fn mark_obsolete(&mut self, backup: Backup) {
        self.obsolete.push(backup);
    }
}

#[cfg(test)]
mod test {
    use super::*;
    use crate::collection::CollectionBuilder;

    fn create_backup(path: &Path) {
        let col_dir = tempfile::tempdir().unwrap();
        CollectionBuilder::new(col_dir.path().join("collection.anki2"))
            .build()
            .unwrap()
            .export_colpkg(path, false, false)
            .unwrap();
    }

    fn create_legacy_backup(path: &Path, collection: &[u8]) {
        use std::io::Write;

        let mut zip = zip::ZipWriter::new(std::fs::File::create(path).unwrap());
        zip.start_file("collection.anki2", zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(collection).unwrap();
        zip.start_file("media", zip::write::SimpleFileOptions::default())
            .unwrap();
        zip.write_all(b"{}").unwrap();
        zip.finish().unwrap();
    }

    fn create_invalid_collection_backup(path: &Path) {
        create_legacy_backup(path, b"not a SQLite collection");
    }

    #[test]
    fn corrupt_backups_do_not_displace_valid_backups() {
        let now = Local
            .with_ymd_and_hms(2022, 2, 22, 0, 0, 0)
            .latest()
            .unwrap();
        for limits in [
            BackupLimits {
                daily: 1,
                ..Default::default()
            },
            BackupLimits {
                weekly: 1,
                ..Default::default()
            },
            BackupLimits {
                monthly: 1,
                ..Default::default()
            },
        ] {
            for corrupt_data in [b"".as_slice(), b"PK\x03\x04incomplete backup".as_slice()] {
                let dir = tempfile::tempdir().unwrap();
                let valid = dir.path().join("backup-2000-01-01-00.00.00.colpkg");
                let corrupt = dir.path().join("backup-2000-02-01-00.00.00.colpkg");
                create_backup(&valid);
                let original = std::fs::read(&valid).unwrap();
                std::fs::write(&corrupt, corrupt_data).unwrap();
                let mut cache = BackupCache::default();
                thin_backups(dir.path(), limits, now, &mut cache).unwrap();
                assert_eq!(std::fs::read(&valid).unwrap(), original);
                assert_eq!(std::fs::read(&corrupt).unwrap(), corrupt_data);
                // A valid newer backup still occupies the slot and removes the old one.
                create_backup(&corrupt);
                thin_backups(dir.path(), limits, now, &mut cache).unwrap();
                assert!(!valid.exists());
                assert!(corrupt.exists());
            }
        }
    }

    #[test]
    fn invalid_collections_do_not_displace_valid_backups() {
        let dir = tempfile::tempdir().unwrap();
        let valid = dir.path().join("backup-2000-01-01-00.00.00.colpkg");
        let corrupt = dir.path().join("backup-2000-02-01-00.00.00.colpkg");
        create_backup(&valid);
        create_invalid_collection_backup(&corrupt);
        thin_backups(
            dir.path(),
            BackupLimits {
                daily: 1,
                ..Default::default()
            },
            Local::now(),
            &mut BackupCache::default(),
        )
        .unwrap();
        assert!(valid.exists());
        assert!(corrupt.exists());
    }

    #[test]
    fn only_usable_backups_suppress_automatic_backup() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("unrelated.txt"), b"unrelated").unwrap();
        let path = dir
            .path()
            .join(Local::now().format(BACKUP_FORMAT_STRING).to_string());
        std::fs::create_dir(&path).unwrap();
        assert!(!has_recent_backup(dir.path(), 30).unwrap());
        std::fs::remove_dir(&path).unwrap();
        for data in [b"".as_slice(), b"PK\x03\x04incomplete backup".as_slice()] {
            std::fs::write(&path, data).unwrap();
            assert!(!has_recent_backup(dir.path(), 30).unwrap());
        }
        std::fs::remove_file(&path).unwrap();
        create_invalid_collection_backup(&path);
        assert!(!has_recent_backup(dir.path(), 30).unwrap());
        create_backup(&path);
        assert!(has_recent_backup(dir.path(), 30).unwrap());
        assert!(!has_recent_backup(dir.path(), 0).unwrap());
    }

    #[test]
    fn recent_backup_check_does_not_read_collection_body() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir
            .path()
            .join(Local::now().format(BACKUP_FORMAT_STRING).to_string());
        let mut collection = b"SQLite format 3\0".to_vec();
        collection.resize(4096, 0xff);
        create_legacy_backup(&path, &collection);
        // Full validation is left to backup creation and thinning.
        assert!(validate_colpkg(&path).is_err());
        assert!(has_recent_backup(dir.path(), 30).unwrap());
    }

    fn reopen_after_backup(dir: &Path) -> Result<(Collection, PathBuf)> {
        let mut builder = CollectionBuilder::new(dir.join("collection.anki2"));
        let mut col = builder.build()?;
        col.set_backup_limits(BackupLimits {
            minimum_interval_mins: 0,
            ..col.get_backup_limits()
        })?;
        col.maybe_backup(dir.to_owned(), false)?
            .unwrap()
            .join()
            .unwrap()?;
        col.close(None)?;
        // Leave the current second free for a second backup.
        let backup = dir.join("backup-2000-01-01-00.00.00.colpkg");
        std::fs::rename(backups_in_folder(dir)?.next().unwrap().path, &backup)?;
        Ok((builder.build()?, backup))
    }

    #[test]
    fn automatic_backup_skips_identical_snapshot_after_reopen() -> Result<()> {
        let dir = tempfile::tempdir().unwrap();
        let (mut col, _) = reopen_after_backup(dir.path())?;
        assert!(col.maybe_backup(dir.path().to_owned(), false)?.is_none());
        assert!(!col.changed_since_last_backup()?);
        Ok(())
    }

    #[test]
    fn forced_backup_still_runs_after_reopen() -> Result<()> {
        let dir = tempfile::tempdir().unwrap();
        let (mut col, _) = reopen_after_backup(dir.path())?;
        col.maybe_backup(dir.path().to_owned(), true)?
            .unwrap()
            .join()
            .unwrap()?;
        assert_eq!(backups_in_folder(dir.path())?.count(), 2);
        Ok(())
    }

    #[test]
    fn changed_collection_with_same_timestamp_gets_a_new_backup() -> Result<()> {
        let dir = tempfile::tempdir().unwrap();
        let (mut col, _) = reopen_after_backup(dir.path())?;
        let original = col.storage.get_collection_timestamps()?.collection_change;
        col.set_config("test", &true)?;
        assert_eq!(
            col.storage.get_collection_timestamps()?.collection_change,
            original
        );
        col.maybe_backup(dir.path().to_owned(), false)?
            .unwrap()
            .join()
            .unwrap()?;
        assert_eq!(backups_in_folder(dir.path())?.count(), 2);
        Ok(())
    }

    #[test]
    fn missing_or_corrupt_backup_or_cache_cannot_suppress_a_due_backup() -> Result<()> {
        for case in ["deleted", "damaged", "missing cache", "invalid cache"] {
            let dir = tempfile::tempdir().unwrap();
            let (mut col, backup) = reopen_after_backup(dir.path())?;
            let cache = dir.path().join(BACKUP_CACHE);
            match case {
                "deleted" => std::fs::remove_file(&backup)?,
                "damaged" => damage_archive(&backup)?,
                "missing cache" => std::fs::remove_file(cache)?,
                _ => std::fs::write(cache, b"{")?,
            }
            col.maybe_backup(dir.path().to_owned(), false)?
                .expect(case)
                .join()
                .unwrap()?;
            let new = backups_in_folder(dir.path())?
                .find(|entry| entry.path != backup)
                .expect(case);
            validate_colpkg(&new.path)?;
        }
        Ok(())
    }

    fn damage_archive(path: &Path) -> Result<()> {
        let mut data = std::fs::read(path)?;
        let offset = zip::ZipArchive::new(std::fs::File::open(path)?)?
            .by_name("collection.anki21b")?
            .central_header_start() as usize;
        // Change just the CRC, leaving the collection header and length intact.
        data[offset + 16] ^= 1;
        std::fs::write(path, data)?;
        Ok(())
    }

    #[test]
    fn previously_verified_archive_cannot_displace_a_good_backup_after_corruption() -> Result<()> {
        let dir = tempfile::tempdir().unwrap();
        let (_col, newest) = reopen_after_backup(dir.path())?;
        let older = dir.path().join("backup-1999-12-30-00.00.00.colpkg");
        create_backup(&older);
        damage_archive(&newest)?;
        let mut cache = BackupCache::load(dir.path());
        thin_backups(
            dir.path(),
            BackupLimits {
                daily: 1,
                ..Default::default()
            },
            Local::now(),
            &mut cache,
        )?;
        assert!(older.exists());
        assert!(newest.exists());
        Ok(())
    }

    #[test]
    fn completion_records_snapshot_timestamp() {
        let dir = tempfile::tempdir().unwrap();
        let mut col = CollectionBuilder::new(dir.path().join("collection.anki2"))
            .build()
            .unwrap();
        let snapshot = col
            .storage
            .get_collection_timestamps()
            .unwrap()
            .collection_change;
        let task = col
            .maybe_backup(dir.path().to_path_buf(), true)
            .unwrap()
            .unwrap();
        col.set_modified_time_undoable(TimestampMillis(snapshot.0 + 1), snapshot)
            .unwrap();
        task.join().unwrap().unwrap();
        assert_eq!(
            *col.state.last_backup_modified.lock().unwrap(),
            Some(snapshot)
        );
        assert!(col.changed_since_last_backup().unwrap());
        let next = tempfile::tempdir().unwrap();
        col.maybe_backup(next.path().to_path_buf(), true)
            .unwrap()
            .unwrap()
            .join()
            .unwrap()
            .unwrap();
        assert!(!col.changed_since_last_backup().unwrap());
        assert!(col
            .maybe_backup(next.path().to_path_buf(), true)
            .unwrap()
            .is_none());
    }

    macro_rules! backup {
        ($num_days_from_ce:expr) => {
            Backup {
                datetime: Local
                    .from_local_datetime(
                        &NaiveDate::from_num_days_from_ce_opt($num_days_from_ce)
                            .unwrap()
                            .and_hms_opt(0, 0, 0)
                            .unwrap(),
                    )
                    .latest()
                    .unwrap(),
                path: PathBuf::new(),
            }
        };
        ($year:expr, $month:expr, $day:expr) => {
            Backup {
                datetime: Local
                    .with_ymd_and_hms($year, $month, $day, 0, 0, 0)
                    .latest()
                    .unwrap(),
                path: PathBuf::new(),
            }
        };
        ($year:expr, $month:expr, $day:expr, $hour:expr, $min:expr, $sec:expr) => {
            Backup {
                datetime: Local
                    .with_ymd_and_hms($year, $month, $day, $hour, $min, $sec)
                    .latest()
                    .unwrap(),
                path: PathBuf::new(),
            }
        };
    }

    #[test]
    fn thinning_manual() {
        let today = Local
            .with_ymd_and_hms(2022, 2, 22, 0, 0, 0)
            .latest()
            .unwrap();
        let limits = BackupLimits {
            daily: 3,
            weekly: 2,
            monthly: 1,
            ..Default::default()
        };

        // true => should be removed
        let backups = [
            // grace period
            (backup!(2022, 2, 22), false),
            (backup!(2022, 2, 22), false),
            (backup!(2022, 2, 21), false),
            // daily
            (backup!(2022, 2, 20, 6, 0, 0), true),
            (backup!(2022, 2, 20, 18, 0, 0), false),
            (backup!(2022, 2, 10), false),
            (backup!(2022, 2, 9), false),
            // weekly
            (backup!(2022, 2, 7), true), // Monday, week already backed up
            (backup!(2022, 2, 6, 1, 0, 0), true),
            (backup!(2022, 2, 6, 2, 0, 0), false),
            (backup!(2022, 1, 6), false),
            // monthly
            (backup!(2022, 1, 5), true),
            (backup!(2021, 12, 24), false),
            (backup!(2021, 12, 1), true),
            (backup!(2021, 11, 1), true),
        ];

        let expected: Vec<_> = backups
            .iter()
            .filter(|b| b.1)
            .map(|b| b.0.clone())
            .collect();
        let obsolete_backups =
            BackupFilter::new(today, limits).obsolete_backups(backups.into_iter().map(|b| b.0));

        assert_eq!(obsolete_backups, expected);
    }

    #[test]
    fn thinning_generic() {
        let today = Local
            .with_ymd_and_hms(2022, 1, 1, 0, 0, 0)
            .latest()
            .unwrap();
        let today_ce_days = today.num_days_from_ce();
        let limits = BackupLimits {
            // config defaults
            daily: 12,
            weekly: 10,
            monthly: 9,
            ..Default::default()
        };
        let backups: Vec<_> = (1..366).map(|i| backup!(today_ce_days - i)).collect();
        let mut expected = Vec::new();

        // one day grace period, then daily backups
        let mut backup_iter = backups.iter().skip(1 + limits.daily as usize);

        // weekly backups from the last day of the week (Sunday)
        for _ in 0..limits.weekly {
            for backup in backup_iter.by_ref() {
                if backup.datetime.weekday() == Weekday::Sun {
                    break;
                } else {
                    expected.push(backup.clone())
                }
            }
        }

        // monthly backups from the last day of the month
        for _ in 0..limits.monthly {
            for backup in backup_iter.by_ref() {
                if backup.datetime.month()
                    != backup.datetime.date_naive().succ_opt().unwrap().month()
                {
                    break;
                } else {
                    expected.push(backup.clone())
                }
            }
        }

        // limits reached; collect rest
        backup_iter
            .cloned()
            .for_each(|backup| expected.push(backup));

        let obsolete_backups =
            BackupFilter::new(today, limits).obsolete_backups(backups.into_iter());
        assert_eq!(obsolete_backups, expected);
    }
}
