//! Restore only submodule origins already recorded by the destination.
use crate::{g, git, gitlinks, output, rpc_output, safe_relative, transport, MAX_ARCHIVE_MEMBERS};
use anyhow::{bail, ensure, Context, Result};
use std::{
    env, fs,
    path::Path,
    process::{Command, Stdio},
};

fn trusted_entry(root: &Path, revision: &str, name: &str) -> Result<(String, String)> {
    let raw = output(&mut git(
        root,
        &["--literal-pathspecs", "ls-tree", "-z", revision, "--", name],
    ))?;
    let entry = std::str::from_utf8(&raw)?.trim_end_matches('\0');
    let (metadata, path) = entry
        .split_once('\t')
        .context("submodule metadata is not recorded at the destination's trusted commit")?;
    let fields: Vec<_> = metadata.split_whitespace().collect();
    ensure!(
        path == name && fields.len() == 3,
        "invalid trusted tree entry"
    );
    Ok((fields[0].into(), fields[2].into()))
}

fn check_metadata(root: &Path, trusted_head: &str) -> Result<()> {
    let (mode, _) = trusted_entry(root, trusted_head, ".gitmodules")?;
    ensure!(
        mode == "100644" || mode == "100755",
        "trusted .gitmodules is not a regular file"
    );
    ensure!(
        fs::symlink_metadata(root.join(".gitmodules"))?
            .file_type()
            .is_file(),
        ".gitmodules must be a regular file"
    );
    let trusted = output(&mut git(
        root,
        &["show", &format!("{trusted_head}:.gitmodules")],
    ))?;
    ensure!(fs::read(root.join(".gitmodules"))? == trusted,
        ".gitmodules differs from the destination's trusted commit; review its origins on the destination before initializing");
    Ok(())
}

fn update_command(root: &Path, paths: &[String], allow_test_file: bool) -> Command {
    let mut cmd = git(
        root,
        &[
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "protocol.git.allow=never",
            "-c",
            if allow_test_file {
                "protocol.file.allow=always"
            } else {
                "protocol.file.allow=never"
            },
            "-c",
            "protocol.http.allow=always",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "protocol.ssh.allow=always",
            "-c",
            "submodule.recurse=false",
            "-c",
            "fetch.recurseSubmodules=false",
            "submodule",
            "update",
            "--init",
            "--checkout",
            "--",
        ],
    );
    cmd.args(paths)
        .stdin(Stdio::null())
        .env("GIT_TERMINAL_PROMPT", "0")
        .env(
            "GIT_ALLOW_PROTOCOL",
            if allow_test_file {
                "http:https:ssh:file"
            } else {
                "http:https:ssh"
            },
        )
        .env("GIT_SSH_VARIANT", "ssh")
        .env("GIT_SSH_COMMAND", transport::git_ssh_command());
    cmd
}

fn initialize(
    root: &Path,
    trusted_head: &str,
    paths: &[String],
    depth: usize,
    remaining: &mut usize,
) -> Result<()> {
    if paths.is_empty() {
        return Ok(());
    }
    ensure!(
        depth < 16 && paths.len() <= *remaining,
        "submodule initialization limit reached"
    );
    *remaining -= paths.len();
    check_metadata(root, trusted_head)?;
    // Shell-valued SSH overrides cannot be safely merged with mandatory options.
    // OpenSSH's ordinary config (aliases, identities, ports, jump hosts) is retained.
    ensure!(env::var_os("GIT_SSH_COMMAND").is_none()
        && env::var_os("GIT_SSH").is_none()
        && g(root, &["config", "core.sshCommand"]).is_err(),
        "custom Git SSH commands require manual submodule initialization after reviewing the SSH policy");
    let recorded = gitlinks(root)?;
    let mut children = Vec::new();
    for name in paths {
        safe_relative(name)?;
        ensure!(
            recorded.contains(name),
            "requested submodule is not a recorded gitlink"
        );
        let (mode, commit) = trusted_entry(root, trusted_head, name)?;
        ensure!(
            mode == "160000",
            "submodule was not recorded at the destination's trusted commit"
        );
        children.push((root.join(name), commit));
    }
    // This opt-in belongs only to a disposable receiver process in the isolated
    // local fixture. Normal Git configuration cannot enable file transports.
    let allow_file = env::var("ORCA_OFFLOAD_TEST_ALLOW_FILE_SUBMODULES").as_deref() == Ok("1");
    let reply = rpc_output(&mut update_command(root, paths, allow_file), 300)?;
    if !reply.status.success() {
        bail!(
            "submodule update failed: {}",
            String::from_utf8_lossy(&reply.stderr)
        );
    }
    // Keep full clones: dumb HTTP and older trusted gitlink baselines need them.
    // Never let --recursive consume a transferred child's .gitmodules unchecked.
    // The parent's trusted gitlink supplies the baseline for each nested module.
    for (child, trusted_commit) in children {
        initialize(
            &child,
            &trusted_commit,
            &gitlinks(&child)?,
            depth + 1,
            remaining,
        )?;
    }
    Ok(())
}

pub(crate) fn init(root: &Path, trusted_head: &str, paths: &[String]) -> Option<String> {
    let mut remaining = MAX_ARCHIVE_MEMBERS;
    initialize(root, trusted_head, paths, 0, &mut remaining).err().map(|error| format!(
        "Submodules {} could not be initialized on this host ({}). Review the submodule origins and SSH configuration on the destination, then run `git submodule update --init --recursive` there if approved.",
        paths.join(", "), format!("{error:#}").lines().last().unwrap_or_default().trim()
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn transport_policy_is_explicit_and_file_opt_in_is_separate() {
        for allow_file in [false, true] {
            let cmd = update_command(Path::new("/fixture"), &["lib".into()], allow_file);
            let args: Vec<_> = cmd.get_args().map(|s| s.to_str().unwrap()).collect();
            assert!(args.contains(&"protocol.ext.allow=never"));
            assert!(args.contains(&"protocol.git.allow=never"));
            assert!(args.contains(&if allow_file {
                "protocol.file.allow=always"
            } else {
                "protocol.file.allow=never"
            }));
            assert!(!args.contains(&"--recursive"));
            let ssh = cmd
                .get_envs()
                .find(|(k, _)| *k == "GIT_SSH_COMMAND")
                .unwrap()
                .1
                .unwrap()
                .to_str()
                .unwrap();
            for option in transport::SSH_OPTIONS {
                assert!(ssh.contains(option));
            }
            assert_eq!(args[args.len() - 2..], ["--", "lib"]);
        }
    }
}
