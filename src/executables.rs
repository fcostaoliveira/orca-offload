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
const TOOLS: &[&str] = &["orca", "git", "ssh", "codex", "claude", "python3"];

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
            if matches!(name, "codex" | "claude") {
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

pub(crate) fn prepare(refresh: bool) -> Result<PathBuf> {
    let p = profile_path()?;
    if !refresh && p.try_exists()? {
        read_profile(&p)?;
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
    Command::new(program(name))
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
}
