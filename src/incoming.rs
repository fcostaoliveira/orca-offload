//! Shared native receive disk budget. Locks coordinate helpers from both transports.
use super::*;

const ENTRY_BYTES: u64 = 4096;
const RESERVATION: &str = "budget.json";
#[derive(Clone, Copy)]
pub(crate) struct Limits {
    pub bytes: u64,
    pub transfer_bytes: u64,
    pub entries: usize,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            bytes: 8 << 30,
            // Compressed upload plus extracted members, bounded receipt/note
            // writes and their atomic temporary files. Worktree/Git growth is
            // outside incoming and remains the destination owner's responsibility.
            transfer_bytes: MAX_UPLOAD_BYTES + MAX_EXPANDED_BYTES + (64 << 20),
            entries: 4096,
        }
    }
}

fn usage(path: &Path) -> Result<u64> {
    let metadata = fs::symlink_metadata(path)?;
    let mut bytes = ENTRY_BYTES;
    if metadata.is_dir() {
        for entry in fs::read_dir(path)? {
            bytes = bytes
                .checked_add(usage(&entry?.path())?)
                .context("incoming size overflow")?;
        }
    } else {
        bytes = bytes
            .checked_add(metadata.len())
            .context("incoming size overflow")?;
    }
    Ok(bytes)
}
fn transfer_lock(dir: &Path) -> Result<File> {
    let file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("lock"))?;
    FileExt::try_lock_exclusive(&file).context("incoming transfer is already running")?;
    Ok(file)
}

// A stale reservation cannot hide crash-leftover bytes: those are always counted.
// Probe its existing lock only, never create new lock files while scanning legacy
// directories. The global admission lock prevents a new receiver taking it here.
fn reservation(dir: &Path) -> Result<u64> {
    if !dir.join(RESERVATION).try_exists()? {
        return Ok(0);
    }
    let file = match OpenOptions::new()
        .read(true)
        .write(true)
        .open(dir.join("lock"))
    {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(0),
        Err(error) => return Err(error.into()),
    };
    match FileExt::try_lock_exclusive(&file) {
        Ok(()) => Ok(0), // crashed/exited process; actual files still count
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => load(&dir.join(RESERVATION))?
            ["bytes"]
            .as_u64()
            .context("invalid incoming reservation"),
        Err(error) => Err(error.into()),
    }
}

pub(crate) struct Admission {
    pub dir: PathBuf,
    state: PathBuf,
    _transfer: File,
}
impl Admission {
    pub fn acquire(state: &Path, id: &str, limits: Limits) -> Result<Self> {
        valid_id(id)?;
        fs::create_dir_all(state)?;
        let _global = lock(&state.join("incoming.lock"))?;
        let incoming = state.join("incoming");
        fs::create_dir_all(&incoming)?;
        ensure!(
            fs::symlink_metadata(&incoming)?.is_dir(),
            "incoming state must be a directory"
        );
        File::open(state)?.sync_all()?;
        let dir = incoming.join(id);
        let exists = dir.try_exists()?;
        if exists {
            ensure!(
                fs::symlink_metadata(&dir)?.is_dir(),
                "incoming transfer must be a directory"
            );
        }
        let transfer = if exists {
            Some(transfer_lock(&dir)?)
        } else {
            None
        };
        let record = dir.join("state.json");
        // Completed replay and uncertain receipts remain inspectable even when
        // full. The caller validates identity/phase before returning or failing.
        let needs_space = if record.try_exists()? {
            let saved = load(&record)?;
            saved.is_null() || saved["phase"] == "prepared"
        } else {
            true
        };
        if needs_space {
            let existing = if exists { usage(&dir)? } else { 0 };
            let wanted = existing
                .checked_add(limits.transfer_bytes)
                .context("incoming size overflow")?;
            let mut used = ENTRY_BYTES; // incoming directory itself
            let mut entries = 0usize;
            for entry in fs::read_dir(&incoming)? {
                let entry = entry?;
                entries += 1;
                if entry.path() == dir {
                    continue;
                }
                let reserved = if entry.file_type()?.is_dir() {
                    reservation(&entry.path())?
                } else {
                    0
                };
                // An active reservation includes the bytes present when it began
                // and the maximum additional writes. Its scratch files may be
                // renamed or unlinked while a different transfer is admitted.
                let charged = if reserved > 0 {
                    reserved
                } else {
                    usage(&entry.path())?
                };
                used = used
                    .checked_add(charged)
                    .context("incoming size overflow")?;
            }
            ensure!(
                exists || entries < limits.entries,
                "incoming transfer limit reached; inspect retained receipts"
            );
            ensure!(
                used.checked_add(wanted)
                    .is_some_and(|total| total <= limits.bytes),
                "incoming disk budget exceeded; inspect retained transfers"
            );
            if !exists {
                fs::create_dir(&dir)?;
                fs::set_permissions(&dir, fs::Permissions::from_mode(0o700))?;
                File::open(&incoming)?.sync_all()?;
            }
            let transfer = match transfer {
                Some(file) => file,
                None => transfer_lock(&dir)?,
            };
            // Persist reservation before streaming or extracting any input.
            if let Err(error) = save(&dir.join(RESERVATION), &json!({"bytes": wanted})) {
                if !exists {
                    let _ = fs::remove_dir_all(&dir);
                }
                return Err(error);
            }
            return Ok(Self {
                dir,
                state: state.into(),
                _transfer: transfer,
            });
        }
        Ok(Self {
            dir,
            state: state.into(),
            _transfer: transfer.context("missing transfer receipt")?,
        })
    }
}
impl Drop for Admission {
    fn drop(&mut self) {
        // Keep reservation charged until all cleanup is finished. If cleanup or
        // locking fails, the next admission still counts every retained byte.
        let Ok(_global) = lock(&self.state.join("incoming.lock")) else {
            return;
        };
        let _ = cleanup_transients(&self.dir);
        let _ = fs::remove_file(self.dir.join(RESERVATION));
        // Invalid preflight attempts must not accumulate empty transfer dirs.
        // Never delete receipts, note sidecars, or unrecognized crash artifacts.
        let only_lock = fs::read_dir(&self.dir).is_ok_and(|entries| {
            entries
                .into_iter()
                .all(|entry| entry.is_ok_and(|entry| entry.file_name() == "lock"))
        });
        if only_lock {
            let _ = fs::remove_file(self.dir.join("lock"));
            let _ = fs::remove_dir(&self.dir);
            if let Some(parent) = self.dir.parent() {
                let _ = File::open(parent).and_then(|f| f.sync_all());
            }
        } else {
            let _ = File::open(&self.dir).and_then(|f| f.sync_all());
        }
    }
}
fn cleanup_transients(dir: &Path) -> Result<()> {
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if [
            "archive.zip",
            "bundle",
            "staged.patch",
            "unstaged.patch",
            "verify",
        ]
        .contains(&name.as_ref())
            || name.starts_with("incoming-upload-")
            || name.starts_with("restore-")
        {
            if entry.file_type()?.is_dir() {
                fs::remove_dir_all(entry.path())?;
            } else {
                fs::remove_file(entry.path())?;
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn transfer(n: u8) -> String {
        format!("{n:032x}")
    }
    fn limits() -> Limits {
        Limits {
            bytes: 100_000,
            transfer_bytes: 32_000,
            entries: 8,
        }
    }
    fn legacy(state: &Path, n: u8, phase: Option<&str>, size: u64) -> PathBuf {
        let dir = state.join("incoming").join(transfer(n));
        fs::create_dir_all(&dir).unwrap();
        if let Some(phase) = phase {
            save(&dir.join("state.json"), &json!({"phase": phase})).unwrap();
        }
        File::create(dir.join("legacy-data"))
            .unwrap()
            .set_len(size)
            .unwrap();
        dir
    }
    #[test]
    fn legacy_and_crash_bytes_deny_admission_without_creating_directory() {
        let state = tempdir().unwrap();
        let dir = legacy(state.path(), 1, None, 70_000);
        // An abandoned reservation cannot make the actual legacy bytes disappear.
        save(&dir.join(RESERVATION), &json!({"bytes": 1})).unwrap();
        for n in 2..6 {
            assert!(Admission::acquire(state.path(), &transfer(n), limits()).is_err());
            assert!(!state.path().join("incoming").join(transfer(n)).exists());
        }
    }
    #[test]
    fn completed_and_uncertain_receipts_remain_available_at_capacity() {
        let state = tempdir().unwrap();
        for (n, phase) in [
            (1, "launched"),
            (2, "launching"),
            (3, "restoring"),
            (4, "delivery-review"),
        ] {
            let dir = legacy(state.path(), n, Some(phase), 100_000);
            let held = Admission::acquire(state.path(), &transfer(n), limits()).unwrap();
            assert!(!held.dir.join(RESERVATION).exists());
            drop(held);
            assert_eq!(load(&dir.join("state.json")).unwrap()["phase"], phase);
            assert!(dir.join("legacy-data").exists());
        }
    }
    #[test]
    fn independent_transfers_reserve_space_concurrently_and_release_it() {
        let state = tempdir().unwrap();
        let mut limit = limits();
        limit.bytes = 110_000;
        let one = Admission::acquire(state.path(), &transfer(1), limit).unwrap();
        let two = Admission::acquire(state.path(), &transfer(2), limit).unwrap();
        let three = Admission::acquire(state.path(), &transfer(3), limit).unwrap();
        assert!(Admission::acquire(state.path(), &transfer(4), limit).is_err());
        assert!(Admission::acquire(state.path(), &transfer(1), limit).is_err());
        drop(two);
        let four = Admission::acquire(state.path(), &transfer(4), limit).unwrap();
        drop((one, three, four));
        assert_eq!(
            fs::read_dir(state.path().join("incoming")).unwrap().count(),
            0
        );
    }
    #[test]
    fn simultaneous_admissions_share_one_budget_without_serializing_work() {
        use std::sync::{Arc, Barrier};
        let state = tempdir().unwrap();
        let barrier = Arc::new(Barrier::new(3));
        let ready = Arc::new(Barrier::new(3));
        std::thread::scope(|scope| {
            for n in 1..=2 {
                let barrier = barrier.clone();
                let ready = ready.clone();
                let state = state.path();
                scope.spawn(move || {
                    barrier.wait();
                    let _held = Admission::acquire(state, &transfer(n), limits()).unwrap();
                    ready.wait();
                    barrier.wait();
                });
            }
            barrier.wait();
            ready.wait();
            // Both workers have returned from admission and remain active.
            let refused = Admission::acquire(state.path(), &transfer(3), limits()).is_err();
            barrier.wait();
            assert!(refused);
        });
    }
    #[test]
    fn stale_reservations_release_only_unused_space_and_count_retained_notes() {
        let state = tempdir().unwrap();
        let dir = legacy(state.path(), 1, Some("launched"), 1);
        File::create(dir.join("lock")).unwrap();
        save(&dir.join(RESERVATION), &json!({"bytes": 1_000_000})).unwrap();
        File::create(dir.join("handoff.md"))
            .unwrap()
            .set_len(10_000)
            .unwrap();
        let two = Admission::acquire(state.path(), &transfer(2), limits()).unwrap();
        assert!(dir.join("state.json").exists());
        assert!(dir.join("handoff.md").exists());
        assert!(Admission::acquire(state.path(), &transfer(3), limits()).is_err());
        drop(two);
    }
    #[test]
    fn null_receipt_does_not_bypass_admission() {
        let state = tempdir().unwrap();
        let dir = legacy(state.path(), 1, None, 100_000);
        save(&dir.join("state.json"), &Value::Null).unwrap();
        assert!(Admission::acquire(state.path(), &transfer(1), limits()).is_err());
    }
    #[test]
    fn cleanup_preserves_receipts_and_notes_on_success_or_failure() {
        let state = tempdir().unwrap();
        let held = Admission::acquire(state.path(), &transfer(1), limits()).unwrap();
        let dir = held.dir.clone();
        save(&dir.join("state.json"), &json!({"phase": "restoring"})).unwrap();
        fs::write(dir.join("handoff.md"), "Harmless checkpoint").unwrap();
        for name in [
            "bundle",
            "staged.patch",
            "unstaged.patch",
            "verify",
            "incoming-upload-fixture",
        ] {
            fs::write(dir.join(name), "fixture").unwrap();
        }
        fs::create_dir(dir.join("restore-fixture")).unwrap();
        fs::write(dir.join("restore-fixture/patch"), "fixture").unwrap();
        drop(held);
        let mut names: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        names.sort();
        assert_eq!(names, ["handoff.md", "lock", "state.json"]);
    }
    #[test]
    fn empty_legacy_directories_and_receipts_consume_slots() {
        let state = tempdir().unwrap();
        let mut limit = limits();
        limit.entries = 2;
        for n in 1..=2 {
            fs::create_dir_all(state.path().join("incoming").join(transfer(n))).unwrap();
        }
        assert!(Admission::acquire(state.path(), &transfer(3), limit).is_err());
        let held = Admission::acquire(state.path(), &transfer(1), limit).unwrap();
        drop(held);
        assert!(Admission::acquire(state.path(), &transfer(3), limit).is_ok());
    }
    #[test]
    fn verification_hash_streams_and_enforces_the_expected_patch_length() {
        let root = tempdir().unwrap();
        for args in [
            vec!["init", "-q"],
            vec!["config", "user.email", "fixture@example.test"],
            vec!["config", "user.name", "Fixture"],
        ] {
            output(&mut git(root.path(), &args)).unwrap();
        }
        fs::write(root.path().join("file"), "before\n").unwrap();
        output(&mut git(root.path(), &["add", "file"])).unwrap();
        output(&mut git(root.path(), &["commit", "-qm", "Fixture"])).unwrap();
        fs::write(root.path().join("file"), "after\n").unwrap();
        let expected = output(&mut diff_command(root.path(), false)).unwrap();
        assert_eq!(
            diff_hash(root.path(), false, expected.len() as u64).unwrap(),
            hash(expected.as_slice()).unwrap()
        );
        assert!(diff_hash(root.path(), false, 1).is_err());
        assert!(!root.path().join("verify").exists());
    }
}
