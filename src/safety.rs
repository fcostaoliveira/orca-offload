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

/// Directories that already hold this repository's linked worktrees. Orca does
/// not say where it will put the next one, so the places it used before stand
/// in for it; without any, the repository's own Git directory does.
fn worktree_directories(repo: &Path) -> Result<Vec<PathBuf>> {
    let listing = g(repo, &["worktree", "list", "--porcelain"])?;
    let mut found = BTreeSet::new();
    // The first entry is the registered checkout itself, not a linked worktree.
    for line in listing
        .lines()
        .filter(|line| line.starts_with("worktree "))
        .skip(1)
    {
        let parent = Path::new(&line["worktree ".len()..]).parent();
        if let Some(directory) = parent.and_then(|parent| parent.canonicalize().ok()) {
            found.insert(directory);
        }
    }
    if found.is_empty() {
        found.insert(PathBuf::from(g(
            repo,
            &["rev-parse", "--path-format=absolute", "--git-common-dir"],
        )?));
    }
    Ok(found.into_iter().collect())
}

/// What one directory's filesystem does with names, measured by creating them.
fn probe(directory: &Path) -> Result<(bool, bool, bool)> {
    use std::os::unix::ffi::OsStrExt;
    let probe = tempfile::Builder::new()
        .prefix(".orca-offload-probe-")
        .tempdir_in(directory)?;
    let exists = |name: &str| probe.path().join(name).symlink_metadata().is_ok();
    File::create(probe.path().join("CaseProbe"))?;
    File::create(probe.path().join("caf\u{e9}"))?;
    let raw_name = std::ffi::OsStr::from_bytes(b"raw-\xff");
    Ok((
        exists("caseprobe"),
        exists("cafe\u{301}"),
        File::create(probe.path().join(raw_name)).is_err(),
    ))
}

/// What the destination filesystem can hold, measured where this repository's
/// worktrees are created. Reported by `_base` so the source can refuse before
/// it closes. A property found in any probed directory is reported.
pub fn capabilities(repo: &Path) -> Result<Value> {
    let mut probed = Vec::new();
    let (mut case, mut normalization, mut utf8) = (false, false, false);
    for directory in worktree_directories(repo)? {
        if let Ok(found) = probe(&directory) {
            case |= found.0;
            normalization |= found.1;
            utf8 |= found.2;
            probed.push(directory);
        }
    }
    ensure!(
        !probed.is_empty(),
        "cannot probe the filesystem that holds the destination repository's worktrees"
    );
    Ok(
        json!({"case_insensitive": case, "normalization_insensitive": normalization,
               "utf8_names_only": utf8, "probed": probed}),
    )
}

/// Capabilities from a `_base` reply. A destination helper that predates them
/// cannot say whether the tree fits, so the skew is refused by name.
pub fn reported(reply: &Value) -> Result<Value> {
    let capabilities = &reply["capabilities"];
    ensure!(
        ["case_insensitive", "normalization_insensitive", "utf8_names_only"]
            .iter()
            .all(|key| capabilities[*key].is_boolean()),
        "the destination helper is older than this one and does not report its filesystem capabilities; install the same orca-offload release on both hosts, then retry"
    );
    Ok(capabilities.clone())
}

/// The name a filesystem compares. Case-insensitive APFS and HFS+ also ignore
/// canonical Unicode normalization, so both foldings apply to every comparison.
/// Upper-then-lower casing covers the full case folds that lowercasing alone
/// misses (`ß` and `SS`); it can only report more pairs than the filesystem
/// merges, never fewer.
pub fn fold(name: &str, case: bool, normalization: bool) -> String {
    use unicode_normalization::UnicodeNormalization;
    let decompose = |text: &str| -> String {
        if normalization {
            text.nfd().collect()
        } else {
            text.to_owned()
        }
    };
    let name = decompose(name);
    if case {
        decompose(&name.to_uppercase().to_lowercase())
    } else {
        name
    }
}

/// Pairs of paths that the destination filesystem would store as one name.
pub fn collisions(
    paths: &BTreeSet<Vec<u8>>,
    case: bool,
    normalization: bool,
) -> Vec<(String, String)> {
    let fold = |name: &str| fold(name, case, normalization);
    let mut files: BTreeMap<String, String> = BTreeMap::new();
    let mut directories: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut found = Vec::new();
    for raw in paths {
        let name = String::from_utf8_lossy(raw).into_owned();
        for (at, _) in name.match_indices('/') {
            directories
                .entry(fold(&name[..at]))
                .or_default()
                .insert(name[..at].to_owned());
        }
        match files.get(&fold(&name)) {
            Some(first) if *first != name => found.push((first.clone(), name)),
            Some(_) => {}
            None => {
                files.insert(fold(&name), name);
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

/// Every name the destination worktree holds during the restore: the commit it
/// starts from, then HEAD, the index and the selected untracked files.
fn transferred_paths(item: &Value, root: &Path, base: &str) -> Result<BTreeSet<Vec<u8>>> {
    let mut paths = BTreeSet::new();
    for args in [
        &["ls-files", "-z"][..],
        &["ls-tree", "-r", "-z", "--name-only", "HEAD"][..],
        &["ls-tree", "-r", "-z", "--name-only", base][..],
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
pub fn fits_destination(item: &Value, capabilities: &Value, base: &str) -> Result<()> {
    ensure!(valid_commit_id(base), "invalid Git commit ID");
    let root = Path::new(string(item, "source")?);
    let paths = transferred_paths(item, root, base)?;
    if capabilities["utf8_names_only"] == true {
        let unrepresentable: Vec<String> = paths
            .iter()
            .filter(|name| std::str::from_utf8(name).is_err())
            .map(|name| String::from_utf8_lossy(name).into_owned())
            .collect();
        ensure!(
            unrepresentable.is_empty(),
            "the destination filesystem cannot store these file names, which are not valid UTF-8: {}. Rename them on the source before offloading",
            listed(unrepresentable)
        );
    }
    let case = capabilities["case_insensitive"] == true;
    let normalization = capabilities["normalization_insensitive"] == true;
    if case || normalization {
        let collisions = collisions(&paths, case, normalization);
        ensure!(
            collisions.is_empty(),
            "the destination filesystem ignores {} and cannot hold both paths of: {}. Rename one of each pair and commit the rename before offloading. If one of a pair exists only in the commit the destination already has, fetch the source commit in the destination repository first",
            match (case, normalization) {
                (true, true) => "letter case and Unicode normalization",
                (true, false) => "letter case",
                _ => "Unicode normalization",
            },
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
    use std::io::Write;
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
    let mut input = tempfile::NamedTempFile::new()?;
    for name in &candidates {
        input.write_all(name)?;
        input.write_all(b"\0")?;
    }
    // The destination checks out HEAD with the attributes committed there, the
    // staged patch was cleaned under the index's and the unstaged patch under
    // the worktree's. An uncommitted .gitattributes edit changes only the last,
    // so a filter named by any of the three refuses the path.
    //
    // Every lookup also reads the source's own $GIT_DIR/info/attributes and
    // global attributes file. Those never reach the destination, but the
    // source's clean filter has already turned the content into its filtered
    // form in the blobs being sent, so refusing on them is correct.
    let head_index = tempfile::Builder::new().prefix("attributes-").tempdir()?;
    let head_index = head_index.path().join("index");
    output(git(root, &["read-tree", "HEAD"]).env("GIT_INDEX_FILE", &head_index))?;
    let mut filters: BTreeMap<Vec<u8>, BTreeSet<String>> = BTreeMap::new();
    for (arguments, index) in [
        (&["check-attr", "-z", "--stdin", "filter"][..], None),
        (
            &["check-attr", "--cached", "-z", "--stdin", "filter"][..],
            None,
        ),
        (
            &["check-attr", "--cached", "-z", "--stdin", "filter"][..],
            Some(&head_index),
        ),
    ] {
        let mut command = git(root, arguments);
        if let Some(index) = index {
            command.env("GIT_INDEX_FILE", index);
        }
        let attributes = output(command.stdin(Stdio::from(input.reopen()?)))?;
        let fields: Vec<&[u8]> = attributes.split(|byte| *byte == 0).collect();
        for row in fields.chunks(3) {
            if row.len() == 3 && !matches!(row[2], b"unspecified" | b"unset") {
                filters
                    .entry(row[0].to_vec())
                    .or_default()
                    .insert(String::from_utf8_lossy(row[2]).into_owned());
            }
        }
    }
    let filtered: Vec<String> = filters
        .into_iter()
        .map(|(name, found)| {
            format!(
                "{} (filter={})",
                String::from_utf8_lossy(&name),
                found.into_iter().collect::<Vec<_>>().join("/")
            )
        })
        .collect();
    ensure!(
        filtered.is_empty(),
        "these changed files use a Git filter (Git LFS, git-crypt or another filter attribute), so the snapshot would carry only their filtered form, not their content: {}. Push them and fetch that commit in the destination repository, or revert them, then retry",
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
