//! `doctor --paired --fix`: the repairs that need no judgment.
//!
//! Only one is made: a destination whose helper or receiver differs from this
//! build gets this build's published release, verified against its checksums,
//! and its receiver is loaded again. When Orca then asks to approve the
//! receiver, `--fix` stops and prints the approval command. It never approves:
//! that grants code execution on the destination, and nothing here can tell a
//! person's answer at a prompt from an agent's, so the person runs it.
use super::*;
use std::collections::HashSet;

const RELEASES: &str = "https://github.com/fcostaoliveira/orca-offload/releases/download";
/// Where install.sh links the receiver; the destination home is what precedes it.
const RECEIVER_SUFFIX: &str = "/.local/share/orca-offload/receiver";
const INSTALL_SECONDS: u64 = 600;
const MARKER: &str = "orca-offload-fix-status:";

/// Exit status when everything else is done and only the approval is left.
pub const APPROVAL_PENDING: i32 = 3;

fn failing<'a>(report: &'a Value, name: &str) -> Option<&'a Value> {
    report["checks"]
        .as_array()?
        .iter()
        .find(|c| c["check"] == name && c["status"] != "pass")
}

pub fn run(c: &Value) -> Result<(Value, i32)> {
    let report = pairing::report(c)?;
    if report["ready"] == true || failing(&report, "destination_online").is_some() {
        return Ok((report, 0));
    }
    let helper = failing(&report, "paired_helper_revision").is_some();
    let receiver = failing(&report, "receiver_plugin").is_some();
    if !helper && !receiver {
        // Nothing here is ours to repair: login, quota and Git are the
        // destination owner's decisions. Their next steps are in the report.
        return Ok((report, 0));
    }
    let environment = string(c, "orca_environment")?;
    let directory = string(c, "orca_receiver")?;
    if failing(&report, "receiver_plugin").is_some_and(|check| check["code"] == "plugin_unapproved")
    {
        let code = reload(environment, directory)?;
        return if code == APPROVAL_PENDING {
            Ok((report, code))
        } else {
            Ok((pairing::report(c)?, code))
        };
    }
    let tag = option_env!("ORCA_OFFLOAD_RELEASE_TAG")
        .filter(|tag| !tag.is_empty())
        .context("This is a development build, which cannot be downloaded on the destination. Build and install the same source tree on both machines; see PAIRING.md.")?;
    let home = directory.strip_suffix(RECEIVER_SUFFIX).filter(|home| home.starts_with('/') && !home.contains('\'')).with_context(|| format!(
        "The paired receiver {directory:?} is not where install.sh puts it (~{RECEIVER_SUFFIX}), so it cannot be updated by reinstalling. Update it by hand: see PAIRING.md."
    ))?;
    if helper {
        eprintln!("Installing orca-offload {tag} on the destination…");
        install(environment, home, tag)?;
    }
    let code = reload(environment, directory)?;
    Ok((pairing::report(c)?, code))
}

fn install(environment: &str, home: &str, tag: &str) -> Result<()> {
    ensure!(
        tag.starts_with('v') && tag[1..].chars().all(|ch| ch.is_ascii_digit() || ch == '.'),
        "unexpected release tag {tag:?}"
    );
    // Typed into the destination's login shell, which may be zsh or fish, so
    // the script itself runs under sh. The quotes split the marker: the typed
    // command never contains it, only the line the script prints does.
    // `--no-agents`: repairing the helper does not change the destination's
    // agent CLI setup.
    let script = format!(
        "sh -c 'd=$(mktemp -d) && cd \"$d\" && curl -fsSLO {RELEASES}/{tag}/install.sh && curl -fsSLO {RELEASES}/{tag}/SHA256SUMS \
         && grep \" install.sh$\" SHA256SUMS > install.sum && {{ sha256sum -c install.sum 2>/dev/null || shasum -a 256 -c install.sum; }} \
         && sh install.sh --version {tag} --no-setup --no-agents; echo orca-offload-fix-\"status:$?\"'"
    );
    let created = orca(&[
        "terminal",
        "create",
        "--environment",
        environment,
        "--worktree",
        &format!("path:{home}"),
        "--title",
        &format!("Update orca-offload {tag}"),
        "--command",
        &script,
    ])?;
    let handle = string(&created["terminal"], "handle")?.to_owned();
    let deadline = Instant::now() + Duration::from_secs(INSTALL_SECONDS);
    loop {
        let read = orca(&[
            "terminal",
            "read",
            "--environment",
            environment,
            "--terminal",
            &handle,
        ])?;
        let tail: Vec<&str> = read["terminal"]["tail"]
            .as_array()
            .map(|lines| lines.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        if let Some(status) = tail.iter().find_map(|line| marker_status(line)) {
            if status == "0" {
                let _ = orca(&[
                    "terminal",
                    "close",
                    "--environment",
                    environment,
                    "--terminal",
                    &handle,
                ]);
                return Ok(());
            }
            let shown: Vec<_> = tail
                .iter()
                .rev()
                .take(15)
                .rev()
                .map(|line| clean(line))
                .collect();
            bail!(
                "Installing {tag} on the destination failed (status {}). Its terminal \"Update orca-offload {tag}\" was left open there. Last lines:\n{}",
                clean(status),
                shown.join("\n")
            );
        }
        ensure!(
            Instant::now() < deadline,
            "Installing {tag} on the destination did not finish within {INSTALL_SECONDS}s. Look at its terminal \"Update orca-offload {tag}\" there."
        );
        std::thread::sleep(Duration::from_secs(2));
    }
}

/// The exit status the install script printed, when `line` is exactly that.
fn marker_status(line: &str) -> Option<&str> {
    line.trim()
        .strip_prefix(MARKER)
        .filter(|s| !s.is_empty() && s.len() <= 3 && s.bytes().all(|b| b.is_ascii_digit()))
}

/// Load the installed receiver; returns APPROVAL_PENDING when a person still
/// has to approve it.
fn reload(environment: &str, directory: &str) -> Result<i32> {
    let load = [
        "plugin",
        "dev",
        "load",
        directory,
        "--environment",
        environment,
    ];
    let failure = match orca_reply(&load)? {
        Ok(_) => return Ok(0),
        Err(failure) => failure,
    };
    ensure!(
        failure.code.starts_with("approval_"),
        "Orca could not load the receiver on the destination: {}",
        failure.message
    );
    let text = serde_json::to_string(&failure.data)? + &failure.message;
    let fingerprints: HashSet<&str> = text
        .match_indices("ap1-")
        .map(|(start, _)| {
            let rest = &text[start..];
            let end = rest
                .find(|ch: char| !(ch.is_ascii_alphanumeric() || ch == '-' || ch == '_'))
                .unwrap_or(rest.len());
            &rest[..end]
        })
        .collect();
    let [fingerprint] = fingerprints.into_iter().collect::<Vec<_>>()[..] else {
        bail!(
            "Orca asked to approve the receiver but did not report one fingerprint: {}",
            failure.message
        );
    };
    let quote = executables::quote;
    // Messages go to stderr so `--fix --json` still prints only the report.
    eprintln!("The destination's Orca needs approval to run the updated Offload receiver.");
    eprintln!("It runs code with the destination account's access to that computer. Orca reports:");
    eprintln!("  {}", clean(&failure.message));
    if let Some(grants) = failure.data.get("grants").or(failure.data.get("access")) {
        eprintln!("  {}", clean(&grants.to_string()));
    }
    eprintln!(
        "If you agree, approve it yourself by running:\n  orca plugin dev load {} --environment {} --approve {}\nThen run `orca-offload doctor --paired` again.",
        quote(directory),
        quote(environment),
        quote(fingerprint)
    );
    Ok(APPROVAL_PENDING)
}

#[cfg(test)]
mod tests {
    use super::marker_status;

    #[test]
    fn only_the_printed_status_line_counts() {
        assert_eq!(marker_status("orca-offload-fix-status:0"), Some("0"));
        assert_eq!(marker_status("  orca-offload-fix-status:127 "), Some("127"));
        // The typed command, wrapped or not, never reads as a status.
        assert_eq!(marker_status("orca-offload-fix-status:$?"), None);
        assert_eq!(marker_status("orca-offload-fix-\"status:$?\"'"), None);
        assert_eq!(
            marker_status("% sh -c 'd=$(mktemp -d) ... echo orca-offload-fix-\"status:$?\"'"),
            None
        );
        assert_eq!(marker_status("orca-offload-fix-status:"), None);
        assert_eq!(marker_status("orca-offload-fix-status:0 extra"), None);
    }
}
