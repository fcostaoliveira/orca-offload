//! Cloning a missing repository on the destination.
//!
//! A workspace can only be offloaded to a destination that has a clone of the
//! same origin registered in its Orca. When there is none, the picker offers to
//! make one: the source suggests where (the source clone's place relative to its
//! home), and the destination helper clones the origin there and registers it.
//! The destination accepts only network origins and a plain path under its own
//! home that does not exist yet, so a source can neither read local repositories
//! on the destination nor write into an existing directory.

use super::*;
use std::io::Write;
use std::time::{Duration, Instant};

/// The longest a destination clone may take, in seconds. The paired receiver
/// (receiver/runner.mjs) and the source's wait (src/pairing.rs) allow for it.
pub(crate) const CLONE_TIMEOUT_SECS: u64 = 900;

const MAX_COMPONENTS: usize = 8;

/// Where the destination should clone `source`'s repository, relative to the
/// destination's home: the source's main clone relative to the source's home,
/// or its directory name when that is not under the home or not a plain path.
pub(crate) fn suggested_path(source: &Path) -> Result<String> {
    let common = g(
        source,
        &["rev-parse", "--path-format=absolute", "--git-common-dir"],
    )?;
    let common = Path::new(&common);
    let main = if common.file_name() == Some(std::ffi::OsStr::new(".git")) {
        common.parent().unwrap_or(common)
    } else {
        common
    };
    let main = main.canonicalize().unwrap_or_else(|_| main.to_owned());
    let home = env::var_os("HOME")
        .map(PathBuf::from)
        .and_then(|home| home.canonicalize().ok());
    if let Some(relative) = home
        .as_deref()
        .and_then(|home| main.strip_prefix(home).ok())
    {
        if let Some(relative) = relative.to_str() {
            if valid_relative(relative).is_ok() {
                return Ok(relative.to_owned());
            }
        }
    }
    let name = main
        .file_name()
        .and_then(|name| name.to_str())
        .filter(|name| valid_relative(name).is_ok());
    Ok(name.unwrap_or("orca-offload-clone").to_owned())
}

/// Directories whose contents the destination account loads or runs on its
/// own, compared case-insensitively for case-insensitive volumes: ~/bin is put
/// on PATH by common login profiles, and ~/Library holds LaunchAgents and other
/// autoloaded macOS state. A clone may not create or enter them.
const AUTOLOADED_TOP: &[&str] = &["bin", "sbin", "library", "applications", "system"];
const AUTOLOADED_ANY: &[&str] = &["bin", "sbin"];

/// A path below the destination's home made only of ordinary, visible names.
/// Hidden directories such as ~/.ssh or ~/.config are refused, and so are the
/// directories in AUTOLOADED_TOP and AUTOLOADED_ANY. Validated by splitting on
/// '/' exactly as the receiver does (receiver/bridge.mjs), so that '.' or empty
/// parts are refused rather than normalized away.
fn valid_relative(relative: &str) -> Result<PathBuf> {
    let parts: Vec<_> = relative.split('/').collect();
    ensure!(
        parts.len() <= MAX_COMPONENTS && relative.len() <= 1024,
        "the clone location is too long"
    );
    for (index, name) in parts.iter().enumerate() {
        ensure!(
            name.len() <= 128
                && name.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._- ".contains(&b)),
            "the clone location must be a plain path inside the destination home, using letters, digits, '.', '_', '-' and spaces, with no name starting with '.'"
        );
        let lower = name.to_ascii_lowercase();
        ensure!(
            !AUTOLOADED_ANY.contains(&lower.as_str())
                && !(index == 0 && AUTOLOADED_TOP.contains(&lower.as_str())),
            "the destination does not clone into {name:?}, which the account may load or run automatically; choose another location"
        );
    }
    Ok(PathBuf::from(relative))
}

/// Only network origins Git fetches over SSH or HTTPS. Local paths, file://,
/// ext:: and other transports would let a source read or run things on the
/// destination, so they are refused here and again by Git's protocol policy.
fn valid_origin(origin: &str) -> Result<()> {
    ensure!(
        !origin.is_empty()
            && origin.len() <= 2048
            && !origin.starts_with('-')
            && !origin.chars().any(|c| c.is_control() || c.is_whitespace()),
        "the destination clones only network origins (ssh://, https:// or user@host:path), not {origin:?}"
    );
    if let Some((scheme, address)) = origin.split_once("://") {
        ensure!(
            matches!(scheme, "ssh" | "https"),
            "the destination clones only ssh:// and https:// origins, not {scheme}://"
        );
        let authority = address.split('/').next().unwrap_or_default();
        ensure!(
            !authority.is_empty() && !authority.contains('@') && !address.contains(['?', '#']),
            "remove embedded credentials, query or fragment from the Git origin before transfer"
        );
        return Ok(());
    }
    // Git reads `[user@]host:path` as SSH only when no '/' comes before the ':'.
    let (host, path) = origin
        .split_once(':')
        .context("the destination clones only network origins, not local paths")?;
    let host = host.rsplit('@').next().unwrap_or_default();
    ensure!(
        !host.is_empty()
            && !host.contains('/')
            && !host.starts_with(['-', '.'])
            && host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-._".contains(&b))
            && !path.is_empty()
            && !path.starts_with(':'),
        "the destination clones only network origins, not local paths"
    );
    Ok(())
}

/// Destination side of `_clone ORIGIN RELATIVE_PATH`: clone `origin` into
/// ~/RELATIVE_PATH unless a clone of it is already there, register it in this
/// host's Orca, and print it as a `_repos` entry.
pub(crate) fn run(args: &[String]) -> Result<()> {
    let [origin, relative] = args else {
        bail!("usage: _clone ORIGIN RELATIVE_PATH");
    };
    valid_origin(origin)?;
    let relative = valid_relative(relative)?;
    let home = PathBuf::from(env::var_os("HOME").context("HOME is not set")?).canonicalize()?;
    let target = home.join(&relative);
    let shown = format!("~/{}", relative.display());
    // One clone at a time: a run the source gave up on keeps going here, and a
    // retry must not clear its staging directory or race its rename.
    let state = state()?;
    fs::create_dir_all(&state)?;
    let lock = OpenOptions::new()
        .create(true)
        .append(true)
        .open(state.join("clone.lock"))?;
    match FileExt::try_lock_exclusive(&lock) {
        Ok(()) => {}
        Err(error) if error.kind() == io::ErrorKind::WouldBlock => bail!(
            "another clone is still running on the destination; wait for it to finish (at most {} minutes), then retry",
            CLONE_TIMEOUT_SECS / 60
        ),
        Err(error) => return Err(error.into()),
    }
    match fs::symlink_metadata(&target) {
        Ok(meta) => {
            parents(&home, &relative, false)?;
            // An earlier clone that was never registered, for example because
            // `orca repo add` failed, is reused. Anything else is left alone.
            let reusable = meta.is_dir()
                && g(&target, &["rev-parse", "--show-toplevel"])
                    .ok()
                    .and_then(|top| Path::new(&top).canonicalize().ok())
                    == Some(target.clone())
                && transfer_origin(&target).is_ok_and(|found| same_origin(&found, origin));
            ensure!(
                reusable,
                "{shown} already exists on the destination and is not a clone of this origin. Clone the repository there yourself and add it in Orca, then retry"
            );
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            let created = parents(&home, &relative, true)?;
            if let Err(error) = clone_any(origin, &home, &relative) {
                // Remove only the empty directories this call made, deepest first.
                for dir in created.iter().rev() {
                    let _ = fs::remove_dir(dir);
                }
                return Err(error);
            }
        }
        Err(error) => return Err(error.into()),
    }
    let path = target.to_str().context("non-UTF-8 clone location")?;
    let repo = register(&target, path).with_context(|| {
        format!("cloned into {shown} on the destination, but could not add it to Orca; add it there with Orca's Add project, then retry")
    })?;
    println!(
        "{}",
        json!({"id": repo, "path": target, "origin": transfer_origin(&target)?})
    );
    Ok(())
}

/// Checks that every parent of ~/RELATIVE is a real directory, not a symlink
/// that could redirect the clone, creating missing ones when `create` is set.
/// Returns the directories it created, outermost first; on failure, removes them.
fn parents(home: &Path, relative: &Path, create: bool) -> Result<Vec<PathBuf>> {
    let mut created = Vec::new();
    let result = walk_parents(home, relative, create, &mut created);
    if result.is_err() {
        for dir in created.iter().rev() {
            let _ = fs::remove_dir(dir);
        }
    }
    result.map(|()| created)
}

fn walk_parents(
    home: &Path,
    relative: &Path,
    create: bool,
    created: &mut Vec<PathBuf>,
) -> Result<()> {
    let mut parent = home.to_owned();
    for part in relative.parent().into_iter().flat_map(Path::components) {
        parent.push(part);
        match fs::symlink_metadata(&parent) {
            Ok(meta) => ensure!(
                meta.is_dir(),
                "{} on the destination is not a directory; clone the repository yourself and add it in Orca",
                clean(&parent.display().to_string())
            ),
            Err(error) if create && error.kind() == io::ErrorKind::NotFound => {
                fs::create_dir(&parent)?;
                created.push(parent.clone());
            }
            Err(error) => return Err(error.into()),
        }
    }
    Ok(())
}

/// The same forge repository over the other transport: HTTPS for
/// `git@host:path` and `git@host:path` for HTTPS. A host often lets an account
/// use only one of them, for example an SSH key that is not authorized for an
/// organization's single sign-on while the HTTPS credential is.
fn counterpart(origin: &str) -> Option<String> {
    let (host, path) = origin_key(origin)?;
    Some(if origin.starts_with("https://") {
        format!("git@{host}:{path}.git")
    } else {
        format!("https://{host}/{path}.git")
    })
}

const HINT: &str = "Check that the destination account can fetch this origin: its SSH key and known_hosts entry for the host, the key's single sign-on authorization, or its HTTPS credentials. Then retry";

/// Clones `origin`, or its counterpart over the other transport if Git itself
/// reports a failure. A timeout or a local error is not retried.
fn clone_any(origin: &str, home: &Path, relative: &Path) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(CLONE_TIMEOUT_SECS - 60);
    let first = match clone_into(origin, home, relative, deadline)? {
        None => return Ok(()),
        Some(failure) => failure,
    };
    let Some(other) = counterpart(origin).filter(|other| valid_origin(other).is_ok()) else {
        bail!("{first}. {HINT}");
    };
    match clone_into(&other, home, relative, deadline)? {
        None => Ok(()),
        Some(second) => bail!("{first}. Over {other:?} as well: {second}. {HINT}"),
    }
}

/// Clones into a staging sibling and renames it into place, so a failed or
/// interrupted clone never leaves a partial repository at the target. Returns
/// Git's failure when the clone itself failed, and an error for anything else.
fn clone_into(
    origin: &str,
    home: &Path,
    relative: &Path,
    deadline: Instant,
) -> Result<Option<String>> {
    let target = home.join(relative);
    let parent = target.parent().context("invalid clone location")?;
    let name = target.file_name().context("invalid clone location")?;
    // Named after the target, so a retry removes what a killed run left.
    let staging = parent.join(format!(
        ".{}.orca-offload-clone",
        name.to_str().context("invalid clone location")?
    ));
    remove_staging(&staging)?;
    let remaining = deadline.saturating_duration_since(Instant::now()).as_secs();
    ensure!(remaining > 0, "no time was left to clone {origin:?}");
    let mut cmd = executables::command("git");
    cmd.args([
        "-c",
        "protocol.allow=never",
        "-c",
        "protocol.ssh.allow=always",
        "-c",
        "protocol.https.allow=always",
        "clone",
        "--no-recurse-submodules",
        "--origin",
        "origin",
        "--",
        origin,
    ])
    .arg(&staging)
    .current_dir(parent)
    .env("GIT_TERMINAL_PROMPT", "0")
    .env("SSH_ASKPASS_REQUIRE", "never")
    .env("GCM_INTERACTIVE", "never")
    .stdin(Stdio::null());
    let reply = match rpc_output(&mut cmd, remaining) {
        Ok(reply) => reply,
        Err(error) => {
            let _ = remove_staging(&staging);
            bail!(
                "git clone of {origin:?} did not finish within {} minutes ({}). Clone it on the destination yourself, add it in Orca, then retry",
                CLONE_TIMEOUT_SECS / 60,
                clean(&format!("{error:#}"))
            );
        }
    };
    if !reply.status.success() {
        let _ = remove_staging(&staging);
        return Ok(Some(format!(
            "git clone of {origin:?} failed ({}): {}",
            reply.status,
            // One line, so the source can show it, with Git's lines still apart.
            clean(
                &String::from_utf8_lossy(&reply.stderr)
                    .trim()
                    .replace('\n', " ")
            )
        )));
    }
    // The clone took a while; check again that nothing redirected a parent.
    let placed = parents(home, relative, false).and_then(|_| {
        ensure!(
            fs::symlink_metadata(&target).is_err(),
            "something appeared at the clone location while cloning"
        );
        fs::rename(&staging, &target).context("could not move the new clone into place")
    });
    if let Err(error) = placed {
        let _ = remove_staging(&staging);
        return Err(error);
    }
    Ok(None)
}

fn remove_staging(staging: &Path) -> Result<()> {
    match fs::symlink_metadata(staging) {
        Ok(meta) if meta.is_dir() => fs::remove_dir_all(staging)?,
        Ok(_) => fs::remove_file(staging)?,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    Ok(())
}

/// Adds `target` to this host's Orca, unless it is already there, and returns
/// its repository ID. Orca's stored path is compared after resolving it.
fn register(target: &Path, path: &str) -> Result<String> {
    let find = |listing: &Value| -> Option<String> {
        listing["repos"].as_array()?.iter().find_map(|repo| {
            let stored = Path::new(repo["path"].as_str()?);
            let same = repo["connectionId"].is_null()
                && (stored == target || stored.canonicalize().ok().as_deref() == Some(target));
            same.then(|| repo["id"].as_str().map(str::to_owned))
                .flatten()
        })
    };
    if let Some(id) = find(&orca(&["repo", "list"])?) {
        valid_repo_id(&id)?;
        return Ok(id);
    }
    orca(&["repo", "add", "--path", path, "--kind", "git"])?;
    let id = find(&orca(&["repo", "list"])?).context("Orca did not list the added repository")?;
    valid_repo_id(&id)?;
    Ok(id)
}

/// Why `origin` cannot be cloned on a destination, if it cannot.
pub(crate) fn unclonable(origin: &str) -> Option<String> {
    valid_origin(origin)
        .err()
        .map(|error| clean(&error.to_string()))
}

/// Source side: asks before cloning `source`'s origin on the destination and
/// returns the new `_repos` entry. Declining or end of input cancels.
pub(crate) fn offer(config: &Value, source: &Path) -> Result<Value> {
    let origin = transfer_origin(source)?;
    valid_origin(&origin)?;
    let relative = suggested_path(source)?;
    println!("The destination has no clone of {origin:?} registered in Orca.");
    print!("Clone it to ~/{relative} on the destination and add it to Orca there? [y/N] ");
    io::stdout().flush()?;
    let mut answer = String::new();
    if io::stdin().read_line(&mut answer)? == 0 {
        println!();
        return Err(Cancelled.into());
    }
    if !matches!(answer.trim().to_ascii_lowercase().as_str(), "y" | "yes") {
        return Err(Cancelled.into());
    }
    println!("Cloning on the destination. A large repository can take several minutes.");
    let reply = remote(config, &["_clone", &origin, &relative], None)
        .context("the destination could not clone this repository")?;
    let repo: Value = serde_json::from_slice(&reply).context("invalid clone reply")?;
    valid_repo_id(string(&repo, "id")?)?;
    ensure!(
        same_origin(string(&repo, "origin")?, &origin)
            && Path::new(string(&repo, "path")?).is_absolute(),
        "the destination registered a clone with a different origin"
    );
    println!(
        "Destination clone {:?} ({:?}) added.",
        string(&repo, "path")?,
        string(&repo, "id")?
    );
    Ok(repo)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_network_origins_are_cloned() {
        for ok in [
            "git@github.com:redis-performance/json-agent-workspace.git",
            "github.com:owner/repo.git",
            "https://github.com/owner/repo.git",
            "ssh://github.com/owner/repo.git",
        ] {
            assert!(valid_origin(ok).is_ok(), "{ok}");
        }
        for bad in [
            "",
            "/Users/fco/secret",
            "./repo",
            "../repo",
            "repo",
            "file:///etc",
            "ext::sh -c touch% /tmp/x",
            "ext::sh",
            "-uhelp@host:x",
            "--upload-pack=x:y",
            "http://example.com/repo",
            "git://example.com/repo",
            "https://user:token@example.com/repo",
            "ssh://git@example.com/repo",
            "https://example.com/repo?x=1",
            "host:",
            "a/b:c",
            "host :path",
            "host:pa\nth",
        ] {
            assert!(valid_origin(bad).is_err(), "{bad:?}");
        }
    }

    #[test]
    fn ssh_and_https_origins_of_one_repository_match() {
        let ssh = "git@github.com:redis-performance/json-agent-workspace.git";
        for same in [
            ssh,
            "git@github.com:redis-performance/json-agent-workspace",
            "https://github.com/redis-performance/json-agent-workspace.git",
            "https://github.com/redis-performance/json-agent-workspace",
            "https://GitHub.com/redis-performance/json-agent-workspace/",
        ] {
            assert!(same_origin(ssh, same), "{same}");
        }
        for other in [
            "git@gitlab.com:redis-performance/json-agent-workspace.git",
            "https://github.com/redis-performance/other.git",
            "https://github.com/someone-else/json-agent-workspace.git",
            "http://github.com/redis-performance/json-agent-workspace.git",
            "https://github.com:8443/redis-performance/json-agent-workspace.git",
            "ssh://github.com/redis-performance/json-agent-workspace.git",
            "ssh://github.com:2222/redis-performance/json-agent-workspace.git",
            "alice@github.com:redis-performance/json-agent-workspace.git",
            "github.com:redis-performance/json-agent-workspace.git",
            "git@github.com:/redis-performance/json-agent-workspace.git",
            "https://github.com/redis-performance//json-agent-workspace",
            "https://github.com/redis-performance/x/../json-agent-workspace",
            "/home/fco/redislabs/json-agent-workspace",
        ] {
            assert!(!same_origin(ssh, other), "{other}");
        }
        // Without a forge form, only the exact text matches.
        assert!(same_origin("alice@host:proj.git", "alice@host:proj.git"));
        assert!(!same_origin("alice@host:proj.git", "bob@host:proj.git"));
        assert!(!same_origin("host:/srv/a", "host:srv/a"));
        assert!(!same_origin("ssh://host:2222/a", "ssh://host/a"));
        assert!(!same_origin("https://host/a", "host:a"));
        assert!(same_origin("/local/path", "/local/path"));
        assert!(!same_origin("/local/path", "/local/path/"));
        assert_eq!(
            counterpart(ssh).as_deref(),
            Some("https://github.com/redis-performance/json-agent-workspace.git")
        );
        assert_eq!(
            counterpart("https://github.com/o/r").as_deref(),
            Some("git@github.com:o/r.git")
        );
        for none in [
            "/local/path",
            "https://h:8443/o/r",
            "alice@host:proj",
            "ssh://host/o/r",
        ] {
            assert_eq!(counterpart(none), None, "{none}");
        }
    }

    #[test]
    fn clone_locations_stay_plain_and_inside_home() {
        for ok in [
            "repo",
            "redislabs/json-agent-workspace",
            "a b/c-d_e.f",
            "x/Library",
            "binaries",
        ] {
            assert!(valid_relative(ok).is_ok(), "{ok}");
        }
        for bad in [
            "",
            "/abs",
            "../escape",
            "a/../b",
            "./a",
            ".ssh/x",
            "a/.git",
            "Library/.hidden",
            "a/",
            "a//b",
            "-dash",
            "a/b/c/d/e/f/g/h/i",
            "a\nb",
            "tab\there",
            "a/./b",
            "a/-b",
            "bin",
            "BIN",
            "x/bin",
            "sbin/x",
            "Library/LaunchAgents/x",
            "library",
            "Applications/x",
        ] {
            assert!(valid_relative(bad).is_err(), "{bad:?}");
        }
    }
}
