//! Executable choices captured in a trusted setup context for Mobile commands.
use crate::{save, string};
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    env,
    ffi::OsString,
    fs::{self, OpenOptions},
    io::Read,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Command,
    sync::OnceLock,
};

static PROFILE: OnceLock<(PathBuf, Value)> = OnceLock::new();
const TOOLS: &[&str] = &["orca", "git", "ssh", "codex", "claude", "vibe", "python3"];
// Every transfer needs these. An agent that is not installed, or python3 on a
// host that never installs helpers, keeps a placeholder pin and is reported by
// the doctor commands instead of blocking every Quick Command.
const REQUIRED: &[&str] = &["orca", "git", "ssh"];
// Variables that make Git read another repository, index or object store, or
// inject configuration, whatever directory `-C` names. The helper always
// selects the repository itself, so its own Git calls never inherit them.
const GIT_REPOSITORY_ENV: &[&str] = &[
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
];
const GIT_CONFIG_PAIRS: &[&str] = &["GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"];

pub(crate) fn profile_path() -> Result<PathBuf> {
    let home = PathBuf::from(env::var_os("HOME").context("missing HOME")?);
    ensure!(home.is_absolute(), "HOME must be absolute");
    Ok(home.join(".orca-offload/executables.json"))
}

pub(crate) fn quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\"'\"'"))
}

fn executable(p: &Path) -> bool {
    p.is_absolute() && fs::metadata(p).is_ok_and(|m| m.is_file() && m.mode() & 0o111 != 0)
}

fn search(name: &str, dirs: &[PathBuf]) -> Option<PathBuf> {
    dirs.iter()
        .map(|dir| dir.join(name))
        .find(|p| executable(p))
}

fn orca_candidates(home: &Path, mac: bool) -> Vec<PathBuf> {
    if mac {
        vec![
            home.join("Applications/Orca.app/Contents/Resources/bin/orca"),
            PathBuf::from("/Applications/Orca.app/Contents/Resources/bin/orca"),
        ]
    } else {
        vec![
            home.join(".config/orca/linux-orca-cli-shim/orca"),
            home.join(".local/bin/orca-ide"),
            PathBuf::from("/usr/local/bin/orca-ide"),
            PathBuf::from("/usr/bin/orca-ide"),
        ]
    }
}

fn capture() -> Result<Value> {
    let home = PathBuf::from(env::var_os("HOME").context("missing HOME")?);
    ensure!(home.is_absolute(), "HOME must be absolute");
    // Installation is an explicit trust decision. Never record relative PATH
    // entries: their meaning would change in the workspace launching a command.
    let mut dirs: Vec<PathBuf> = env::split_paths(&env::var_os("PATH").unwrap_or_default())
        .filter(|p| p.is_absolute())
        .collect();
    for dir in ["/usr/bin", "/bin", "/usr/sbin", "/sbin"] {
        let p = PathBuf::from(dir);
        if !dirs.contains(&p) {
            dirs.push(p);
        }
    }
    let mut tools = json!({});
    for name in TOOLS.iter().copied().filter(|n| *n != "orca") {
        tools[name] = json!(search(name, &dirs).unwrap_or_else(|| {
            if matches!(name, "codex" | "claude" | "vibe") {
                home.join(".local/bin").join(name)
            } else {
                Path::new("/usr/bin").join(name)
            }
        }));
    }
    let candidates = orca_candidates(&home, cfg!(target_os = "macos"));
    let explicit = env::var_os("ORCA_CLI_COMMAND")
        .filter(|s| !s.is_empty())
        .or_else(|| env::var_os("ORCA_BIN").filter(|s| !s.is_empty()));
    let orca = if let Some(value) = explicit {
        let p = PathBuf::from(value);
        ensure!(
            executable(&p),
            "Orca override must be an absolute executable path when preparing Quick Commands"
        );
        p
    } else {
        candidates
            .iter()
            .find(|p| executable(p))
            .cloned()
            .or_else(|| {
                search(
                    if cfg!(target_os = "macos") {
                        "orca"
                    } else {
                        "orca-ide"
                    },
                    &dirs,
                )
            })
            .unwrap_or_else(|| candidates[0].clone())
    };
    // Keep stable symlink/shim paths, rather than pinning an AppImage mount or
    // versioned application bundle target that changes during an upgrade.
    tools["orca"] = json!(orca);
    Ok(
        json!({"version":1,"home":home,"path":env::join_paths(dirs)?.to_str().context("non-UTF-8 PATH")?,"tools":tools}),
    )
}

fn read_profile(p: &Path) -> Result<Value> {
    ensure!(p.is_absolute(), "executable profile path must be absolute");
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(p)
        .context("Prepare Quick Commands from a trusted terminal with mobile-actions --prepare")?;
    let m = f.metadata()?;
    ensure!(
        m.is_file()
            && m.uid() == unsafe { libc::geteuid() }
            && m.mode() & 0o077 == 0
            && m.len() <= 65536,
        "expected a private executable profile owned by this account"
    );
    let value: Value = serde_json::from_reader(f.take(65536))?;
    ensure!(value["version"] == 1, "unsupported executable profile");
    let home = string(&value, "home")?;
    ensure!(
        Path::new(home).is_absolute() && !home.contains('\0'),
        "invalid pinned home"
    );
    let dirs = string(&value, "path")?;
    ensure!(
        !dirs.is_empty() && !dirs.contains('\0') && env::split_paths(dirs).all(|p| p.is_absolute()),
        "invalid pinned PATH"
    );
    for name in TOOLS {
        let p = string(&value["tools"], name)?;
        ensure!(
            Path::new(p).is_absolute() && !p.contains('\0'),
            "invalid pinned executable: {name}"
        );
    }
    Ok(value)
}

fn pinned(value: &Value, name: &str) -> bool {
    value["tools"][name]
        .as_str()
        .is_some_and(|p| executable(Path::new(p)))
}

fn require_pins(value: &Value) -> Result<()> {
    for name in REQUIRED {
        ensure!(
            pinned(value, name),
            "The {name} executable pinned for Quick Commands is missing or not executable: {}. \
             Install it, or if it moved run `orca-offload mobile-actions --refresh-executables` from a trusted terminal",
            value["tools"][name].as_str().unwrap_or_default()
        );
    }
    Ok(())
}

/// Replace only the pins that no longer name an executable; working pins are
/// an earlier trust decision and survive upgrades.
fn repair(mut value: Value, fresh: &Value) -> Option<Value> {
    let stale: Vec<&str> = TOOLS
        .iter()
        .copied()
        .filter(|name| !pinned(&value, name) && fresh["tools"][name] != value["tools"][name])
        .collect();
    for name in &stale {
        value["tools"][name] = fresh["tools"][name].clone();
    }
    (!stale.is_empty()).then_some(value)
}

pub(crate) fn prepare(refresh: bool) -> Result<PathBuf> {
    let p = profile_path()?;
    if !refresh && p.try_exists()? {
        let value = read_profile(&p)?;
        if TOOLS.iter().any(|name| !pinned(&value, name)) {
            // A failed capture (for example an invalid Orca override) must not
            // turn a usable profile into an installation error.
            if let Some(repaired) = capture().ok().and_then(|fresh| repair(value, &fresh)) {
                save(&p, &repaired)?;
            }
        }
        return Ok(p);
    }
    let value = capture()?;
    fs::create_dir_all(p.parent().context("missing profile parent")?)?;
    save(&p, &value)?;
    Ok(p)
}

pub(crate) fn enter(args: &mut Vec<String>) -> Result<()> {
    if args.first().map(String::as_str) != Some("_quick") {
        return Ok(());
    }
    ensure!(
        args.len() >= 3,
        "_quick requires an executable profile and command"
    );
    let p = PathBuf::from(&args[1]);
    let value = read_profile(&p)?;
    // Doctor commands report each missing tool as a structured check.
    if !args[2].contains("doctor") {
        require_pins(&value)?;
    }
    // Supported Orca launchers and agent scripts themselves invoke interpreters
    // and utilities; their PATH and launcher override must be pinned as well.
    for name in [
        "BASH_ENV",
        "ENV",
        "NODE_OPTIONS",
        "NODE_REPL_EXTERNAL_MODULE",
        "ORCA_NODE_OPTIONS",
        "ORCA_NODE_REPL_EXTERNAL_MODULE",
        "PYTHONPATH",
        "PYTHONHOME",
        "GIT_EXEC_PATH",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "ORCA_CLI_HANDOFF",
    ] {
        env::remove_var(name);
    }
    // Git takes programs (fsmonitor, hooks, pagers, credential and SSH helpers)
    // and whole repositories from its environment and from configuration files
    // named there. A pinned command keeps none of it: Git falls back to the
    // pinned HOME's configuration and the repository the helper names.
    let inherited: Vec<OsString> = env::vars_os().map(|(name, _)| name).collect();
    for name in inherited {
        let bytes = name.as_encoded_bytes();
        if bytes.starts_with(b"GIT_") || bytes == b"XDG_CONFIG_HOME" || bytes == b"SSH_ASKPASS" {
            env::remove_var(name);
        }
    }
    env::set_var("HOME", string(&value, "home")?);
    env::set_var("PATH", string(&value, "path")?);
    env::set_var("ORCA_BIN", string(&value["tools"], "orca")?);
    env::set_var("ORCA_CLI_COMMAND", string(&value["tools"], "orca")?);
    PROFILE
        .set((p, value))
        .map_err(|_| anyhow::anyhow!("executable profile already loaded"))?;
    args.drain(..2);
    Ok(())
}

pub(crate) fn program(name: &str) -> OsString {
    if let Some((_, profile)) = PROFILE.get() {
        return profile["tools"][name]
            .as_str()
            .expect("known pinned executable")
            .into();
    }
    if name == "orca" {
        env::var_os("ORCA_BIN").unwrap_or_else(|| name.into())
    } else {
        name.into()
    }
}

pub(crate) fn command(name: &str) -> Command {
    let mut command = Command::new(program(name));
    if name == "git" {
        for name in GIT_REPOSITORY_ENV {
            command.env_remove(name);
        }
        for (name, _) in env::vars_os() {
            let bytes = name.as_encoded_bytes();
            if GIT_CONFIG_PAIRS
                .iter()
                .any(|prefix| bytes.starts_with(prefix.as_bytes()))
            {
                command.env_remove(name);
            }
        }
    }
    command
}

pub(crate) fn worker_prefix(cmd: &mut Command) {
    if let Some((profile, _)) = PROFILE.get() {
        cmd.arg("_quick").arg(profile);
    }
}

pub(crate) fn git_ssh() -> String {
    if PROFILE.get().is_some() {
        quote(program("ssh").to_str().expect("UTF-8 pinned path"))
    } else {
        "ssh".into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn supported_orca_paths_include_linux_session_shim_and_mac_bundle() {
        let home = Path::new("/fixture/home");
        assert_eq!(
            orca_candidates(home, false)[0],
            home.join(".config/orca/linux-orca-cli-shim/orca")
        );
        assert!(orca_candidates(home, true).contains(&PathBuf::from(
            "/Applications/Orca.app/Contents/Resources/bin/orca"
        )));
        assert!(!orca_candidates(home, false).contains(&PathBuf::from("/usr/bin/orca")));
    }

    #[test]
    fn git_commands_never_inherit_repository_selection() {
        let removed: Vec<_> = command("git")
            .get_envs()
            .filter(|(_, value)| value.is_none())
            .map(|(name, _)| name.to_str().unwrap().to_owned())
            .collect();
        for name in GIT_REPOSITORY_ENV {
            assert!(removed.iter().any(|n| n == name), "{name}");
        }
        assert_eq!(command("ssh").get_envs().count(), 0);
    }

    #[test]
    fn repair_replaces_only_stale_pins() {
        let sh = "/bin/sh";
        let old = json!({"tools": {"orca": sh, "git": "/opt/old-git/bin/git", "ssh": sh,
                                   "codex": "/missing/codex", "claude": sh, "python3": sh}});
        let fresh = json!({"tools": {"orca": "/bin/cat", "git": "/bin/cat", "ssh": "/bin/cat",
                                     "codex": "/missing/codex", "claude": "/bin/cat", "python3": "/bin/cat"}});
        let repaired = repair(old.clone(), &fresh).unwrap();
        assert_eq!(repaired["tools"]["git"], "/bin/cat");
        assert_eq!(repaired["tools"]["orca"], sh);
        assert_eq!(repaired["tools"]["codex"], "/missing/codex");
        assert!(require_pins(&repaired).is_ok());
        let error = require_pins(&old).unwrap_err().to_string();
        assert!(error.contains("git") && error.contains("--refresh-executables"));
        // Nothing to write when only an uninstalled agent keeps its placeholder.
        assert!(repair(repaired, &fresh).is_none());
    }
}
