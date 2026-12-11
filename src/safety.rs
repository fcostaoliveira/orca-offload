//! Checks that keep a transfer from failing, or silently losing content, after
//! the source agent has been closed.
use super::*;
use std::collections::{BTreeMap, BTreeSet};

const LISTED: usize = 10;

fn listed(names: impl IntoIterator<Item = String>) -> String {
    let names: Vec<String> = names.into_iter().collect();
    let more = names.len().saturating_sub(LISTED);
    let mut text = names
        .into_iter()
        .take(LISTED)
        .collect::<Vec<_>>()
        .join(", ");
    if more > 0 {
        text.push_str(&format!(" and {more} more"));
    }
    text
}

fn names(raw: &[u8]) -> impl Iterator<Item = &[u8]> {
    raw.split(|byte| *byte == 0).filter(|name| !name.is_empty())
}

/// What the destination filesystem can hold, measured beside the registered
/// repository. Reported by `_base` so the source can refuse before it closes.
pub fn capabilities(repo: &Path) -> Result<Value> {
    use std::os::unix::ffi::OsStrExt;
    let common = g(
        repo,
        &["rev-parse", "--path-format=absolute", "--git-common-dir"],
    )?;
    let probe = tempfile::Builder::new()
        .prefix("orca-offload-probe-")
        .tempdir_in(&common)
        .context("cannot probe the destination repository's filesystem")?;
    File::create(probe.path().join("CaseProbe"))?;
    let case_insensitive = probe.path().join("caseprobe").symlink_metadata().is_ok();
    let raw_name = std::ffi::OsStr::from_bytes(b"raw-\xff");
    let utf8_names_only = File::create(probe.path().join(raw_name)).is_err();
    Ok(json!({"case_insensitive": case_insensitive, "utf8_names_only": utf8_names_only}))
}

/// Capabilities from a `_base` reply. A destination helper that predates them
/// cannot say whether the tree fits, so the skew is refused by name.
pub fn reported(reply: &Value) -> Result<Value> {
    let capabilities = &reply["capabilities"];
    ensure!(
        capabilities["case_insensitive"].is_boolean()
            && capabilities["utf8_names_only"].is_boolean(),
        "the destination helper is older than this one and does not report its filesystem capabilities; install the same orca-offload release on both hosts, then retry"
    );
    Ok(capabilities.clone())
}

/// Pairs of paths that a case-insensitive filesystem would store as one name.
pub fn case_collisions(paths: &BTreeSet<Vec<u8>>) -> Vec<(String, String)> {
    let mut files: BTreeMap<String, String> = BTreeMap::new();
    let mut directories: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut found = Vec::new();
    for raw in paths {
        let name = String::from_utf8_lossy(raw).into_owned();
        for (at, _) in name.match_indices('/') {
            directories
                .entry(name[..at].to_lowercase())
                .or_default()
                .insert(name[..at].to_owned());
        }
        match files.get(&name.to_lowercase()) {
            Some(first) if *first != name => found.push((first.clone(), name)),
            Some(_) => {}
            None => {
                files.insert(name.to_lowercase(), name);
            }
        }
    }
    for (folded, file) in &files {
        // A file replaced by a same-named directory is an ordinary change.
        for directory in directories.get(folded).into_iter().flatten() {
            if directory != file {
                found.push((file.clone(), format!("{directory}/")));
            }
        }
    }
    found
}

/// Every path the transfer writes on the destination: HEAD, the index and the
/// selected untracked files.
fn transferred_paths(item: &Value, root: &Path) -> Result<BTreeSet<Vec<u8>>> {
    let mut paths = BTreeSet::new();
    for args in [
        &["ls-files", "-z"][..],
        &["ls-tree", "-r", "-z", "--name-only", "HEAD"][..],
    ] {
        let raw = output(&mut git(root, args))?;
        paths.extend(names(&raw).map(<[u8]>::to_vec));
    }
    if let Some(selected) = item.get("include_untracked").and_then(Value::as_array) {
        paths.extend(
            selected
                .iter()
                .filter_map(Value::as_str)
                .map(|name| name.as_bytes().to_vec()),
        );
    }
    Ok(paths)
}

/// Refuses, while the source is still open, a tree the destination filesystem
/// cannot hold. These failures repeat on every retry.
pub fn fits_destination(item: &Value, capabilities: &Value) -> Result<()> {
    let root = Path::new(string(item, "source")?);
    let paths = transferred_paths(item, root)?;
    if capabilities["utf8_names_only"] == true {
        let unrepresentable: Vec<String> = paths
            .iter()
            .filter(|name| std::str::from_utf8(name).is_err())
            .map(|name| String::from_utf8_lossy(name).into_owned())
            .collect();
        ensure!(
            unrepresentable.is_empty(),
            "the destination filesystem cannot store these file names, which are not valid UTF-8: {}. Rename them on the source before offloading; the source session was left open",
            listed(unrepresentable)
        );
    }
    if capabilities["case_insensitive"] == true {
        let collisions = case_collisions(&paths);
        ensure!(
            collisions.is_empty(),
            "the destination filesystem is case-insensitive and cannot hold both paths of: {}. Rename one of each pair and commit the rename before offloading; the source session was left open",
            listed(collisions.into_iter().map(|(a, b)| format!("{a} and {b}")))
        );
    }
    Ok(())
}

/// Patches and bundles carry a filtered path as its clean form (for Git LFS, a
/// pointer). The content stays on the source, so a changed filtered path would
/// arrive as pointer text. Paths unchanged since `base`, a commit the
/// destination already has, are restored by its own checkout.
pub fn no_filtered_changes(root: &Path, head: &str, base: &str) -> Result<()> {
    use std::io::{Seek, Write};
    let changed = |extra: &[&str]| -> Result<Vec<u8>> {
        let mut args = vec![
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            "--diff-filter=d",
            "--no-ext-diff",
        ];
        args.extend_from_slice(extra);
        output(&mut git(root, &args))
    };
    let mut candidates = BTreeSet::new();
    let lists = [
        if head == base {
            Vec::new()
        } else {
            changed(&[base, head])?
        },
        changed(&["--cached", "HEAD"])?,
        changed(&[])?,
    ];
    for raw in &lists {
        candidates.extend(names(raw));
    }
    if candidates.is_empty() {
        return Ok(());
    }
    let mut input = tempfile::tempfile()?;
    for name in &candidates {
        input.write_all(name)?;
        input.write_all(b"\0")?;
    }
    input.rewind()?;
    let attributes =
        output(git(root, &["check-attr", "-z", "--stdin", "filter"]).stdin(Stdio::from(input)))?;
    let fields: Vec<&[u8]> = attributes.split(|byte| *byte == 0).collect();
    let filtered: Vec<String> = fields
        .chunks(3)
        .filter(|row| row.len() == 3 && !matches!(row[2], b"unspecified" | b"unset"))
        .map(|row| {
            format!(
                "{} (filter={})",
                String::from_utf8_lossy(row[0]),
                String::from_utf8_lossy(row[2])
            )
        })
        .collect();
    ensure!(
        filtered.is_empty(),
        "these changed files use a Git filter (Git LFS, git-crypt or another filter attribute), so the snapshot would carry only their filtered form, not their content: {}. Push them and fetch that commit in the destination repository, or revert them, then retry; the source session was left open",
        listed(filtered)
    );
    Ok(())
}

/// The source branch, when the manifest records one this host can name.
pub fn manifest_branch(manifest: &Value) -> Result<Option<&str>> {
    let Some(value) = manifest.get("branch").filter(|value| !value.is_null()) else {
        return Ok(None); // Detached source, or a helper that predates branch transfer.
    };
    let branch = value.as_str().context("invalid source branch")?;
    ensure!(
        !branch.is_empty()
            && branch.len() <= 255
            && !branch.starts_with('-')
            && !branch.chars().any(char::is_control),
        "invalid source branch"
    );
    Ok(Some(branch))
}

/// Puts the restored worktree on the source's branch name when this repository
/// has no branch of that name. Returns the sentence for the launch prompt.
pub fn adopt_branch(root: &Path, manifest: &Value, state: &mut Value) -> Result<Option<String>> {
    let Some(wanted) = manifest_branch(manifest)? else {
        return Ok(None);
    };
    let current = g(root, &["symbolic-ref", "--quiet", "--short", "HEAD"])?;
    let reference = format!("refs/heads/{wanted}");
    let renamed = current == wanted
        || (g(root, &["check-ref-format", &reference]).is_ok()
            && g(root, &["show-ref", "--verify", "--quiet", &reference]).is_err()
            && g(root, &["branch", "-m", &current, wanted]).is_ok());
    let branch = if renamed { wanted } else { &current };
    state["source_branch"] = json!(wanted);
    state["branch"] = json!(branch);
    let quoted = |name: &str| serde_json::to_string(name);
    Ok(Some(if renamed {
        format!(
            "This worktree is on Git branch {}, the name the source worktree used. No upstream is configured for it on this host.",
            quoted(wanted)?
        )
    } else {
        format!(
            "The source worktree was on Git branch {}. That name is not available in this repository, so this worktree is on {} with no upstream configured. Ask the user before pushing to or recreating {}.",
            quoted(wanted)?,
            quoted(branch)?,
            quoted(wanted)?
        )
    }))
}

/// Returns a transfer-owned worktree to the state it was prepared in after a
/// reported restore failure, so the same transfer can be sent again.
pub fn rolled_back(root: &Path, state: &Value) -> bool {
    let Ok(initial) = string(state, "initial_head") else {
        return false;
    };
    g(root, &["reset", "--hard", initial]).is_ok()
        && g(root, &["clean", "-ffdx"]).is_ok()
        && g(root, &["rev-parse", "HEAD"]).is_ok_and(|head| head == initial)
        && g(
            root,
            &[
                "status",
                "--porcelain",
                "--ignored",
                "--untracked-files=all",
            ],
        )
        .is_ok_and(|status| status.is_empty())
}
