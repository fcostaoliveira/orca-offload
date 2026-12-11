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
use std::path::Component;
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

/// A path below the destination's home made only of ordinary, visible names.
/// Hidden directories such as ~/.ssh or ~/.config are refused.
fn valid_relative(relative: &str) -> Result<PathBuf> {
    let path = Path::new(relative);
    let parts: Vec<_> = path.components().collect();
    ensure!(
        !parts.is_empty()
            && parts.len() <= MAX_COMPONENTS
            && relative.len() <= 1024
            && !relative.ends_with('/')
            && !relative.contains("//"),
        "invalid clone location"
    );
    for part in parts {
        let Component::Normal(name) = part else {
            bail!("the clone location must be a plain path inside the destination home");
        };
        let name = name.to_str().context("invalid clone location")?;
        ensure!(
            name.len() <= 128
                && name.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._- ".contains(&b)),
            "the clone location may only use letters, digits, '.', '_', '-' and spaces, and no name may start with '.'"
        );
    }
    Ok(path.to_owned())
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
    // Every existing parent must be a real directory inside the home, so a
    // symlink cannot redirect the clone elsewhere.
    let mut parent = home.clone();
    for part in relative.parent().into_iter().flat_map(Path::components) {
        parent.push(part);
        match fs::symlink_metadata(&parent) {
            Ok(meta) => ensure!(
                meta.is_dir(),
                "{} on the destination is not a directory; clone the repository yourself and add it in Orca",
                clean(&parent.display().to_string())
            ),
            Err(error) if error.kind() == io::ErrorKind::NotFound => fs::create_dir(&parent)?,
            Err(error) => return Err(error.into()),
        }
    }
    match fs::symlink_metadata(&target) {
        Ok(meta) => {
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
        Err(error) if error.kind() == io::ErrorKind::NotFound => clone_any(origin, &target)?,
        Err(error) => return Err(error.into()),
    }
    let path = target.to_str().context("non-UTF-8 clone location")?;
    let repo = register(path).with_context(|| {
        format!("cloned into {shown} on the destination, but could not add it to Orca; add it there with Orca's Add project, then retry")
    })?;
    println!(
        "{}",
        json!({"id": repo, "path": target, "origin": transfer_origin(&target)?})
    );
    Ok(())
}

/// The same repository over the other transport: HTTPS for an SSH origin and
/// SSH for an HTTPS one. A host often allows only one of them for this account,
/// for example an SSH key not authorized for an organization's single sign-on.
fn counterpart(origin: &str) -> Option<String> {
    let (host, path) = origin_key(origin)?;
    Some(if origin.starts_with("https://") {
        format!("git@{host}:{path}.git")
    } else {
        format!("https://{host}/{path}.git")
    })
}

/// Clones `origin`, or its counterpart over the other transport if that fails.
fn clone_any(origin: &str, target: &Path) -> Result<()> {
    let deadline = Instant::now() + Duration::from_secs(CLONE_TIMEOUT_SECS - 30);
    let first = match clone_into(origin, target, deadline) {
        Ok(()) => return Ok(()),
        Err(error) => error,
    };
    let Some(other) = counterpart(origin).filter(|other| valid_origin(other).is_ok()) else {
        return Err(first.context(HINT));
    };
    match clone_into(&other, target, deadline) {
        Ok(()) => Ok(()),
        Err(second) => bail!(
            "{}; over {other:?} as well: {}. {HINT}",
            clean(&format!("{first:#}")),
            clean(&format!("{second:#}"))
        ),
    }
}

const HINT: &str = "Check that the destination account can fetch this origin (for example its SSH key, its single sign-on authorization, or credentials for the host), then retry";

/// Clones into a hidden sibling and renames it into place, so a failed or
/// interrupted clone never leaves a partial repository at `target`.
fn clone_into(origin: &str, target: &Path, deadline: Instant) -> Result<()> {
    let remaining = deadline.saturating_duration_since(Instant::now()).as_secs();
    ensure!(remaining > 0, "no time left to clone {origin:?}");
    let parent = target.parent().context("invalid clone location")?;
    let staging = parent.join(format!(".orca-offload-clone-{}", id()));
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
    let result = rpc_output(&mut cmd, remaining);
    let failure = match result {
        Ok(reply) if reply.status.success() => None,
        Ok(reply) => Some(format!(
            "git clone failed ({}): {}",
            reply.status,
            clean(String::from_utf8_lossy(&reply.stderr).trim())
        )),
        Err(error) => Some(format!(
            "git clone did not finish: {}",
            clean(&format!("{error:#}"))
        )),
    };
    if let Some(failure) = failure {
        let _ = fs::remove_dir_all(&staging);
        bail!("{failure}");
    }
    if let Err(error) = fs::rename(&staging, target) {
        let _ = fs::remove_dir_all(&staging);
        return Err(error).context("could not move the new clone into place");
    }
    Ok(())
}

/// Adds `path` to this host's Orca and returns its repository ID.
fn register(path: &str) -> Result<String> {
    let find = |listing: &Value| -> Option<String> {
        listing["repos"].as_array()?.iter().find_map(|repo| {
            let same = repo["path"].as_str().map(Path::new) == Some(Path::new(path))
                && repo["connectionId"].is_null();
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
            "https://github.com/redis-performance/json-agent-workspace.git",
            "https://github.com/redis-performance/json-agent-workspace",
            "https://GitHub.com/redis-performance/json-agent-workspace/",
            "ssh://github.com/redis-performance/json-agent-workspace.git",
            "ssh://github.com:22/redis-performance/json-agent-workspace",
            "github.com:redis-performance/json-agent-workspace",
        ] {
            assert!(same_origin(ssh, same), "{same}");
        }
        for other in [
            "git@gitlab.com:redis-performance/json-agent-workspace.git",
            "https://github.com/redis-performance/other.git",
            "https://github.com/someone-else/json-agent-workspace.git",
            "http://github.com/redis-performance/json-agent-workspace.git",
            "/home/fco/redislabs/json-agent-workspace",
        ] {
            assert!(!same_origin(ssh, other), "{other}");
        }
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
        assert_eq!(counterpart("/local/path"), None);
    }

    #[test]
    fn clone_locations_stay_plain_and_inside_home() {
        for ok in ["repo", "redislabs/json-agent-workspace", "a b/c-d_e.f"] {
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
        ] {
            assert!(valid_relative(bad).is_err(), "{bad:?}");
        }
    }
}
