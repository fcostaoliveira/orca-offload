//! Read-only setup diagnostics for the source and destination.
use crate::rpc_output;
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::process::{Command, Output, Stdio};

pub(crate) fn valid_target(target: &str) -> bool {
    fn valid_part(value: &str) -> bool {
        !value.is_empty() && !value.starts_with('-')
    }
    if target == "local-test" || !valid_part(target) || target.len() > 320 {
        return false;
    }
    let (user, host) = target
        .split_once('@')
        .map_or((None, target), |(u, h)| (Some(u), h));
    if let Some(user) = user {
        if !valid_part(user)
            || !user
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
        {
            return false;
        }
    }
    if host.contains(':') {
        return host
            .trim_start_matches('[')
            .trim_end_matches(']')
            .parse::<std::net::Ipv6Addr>()
            .is_ok()
            && host.matches('[').count() <= 1
            && host.matches(']').count() <= 1
            && host.starts_with('[') == host.ends_with(']');
    }
    valid_part(host)
        && host
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
}

fn remote_command(target: &str, probe: &str) -> Command {
    let mut cmd = crate::transport::ssh();
    cmd.env("LC_ALL", "C").args([
        "-o",
        "LogLevel=DEBUG1",
        "-o",
        "ConnectTimeout=5",
        "--",
        target,
        probe,
    ]);
    cmd
}

fn probe(cmd: &mut Command) -> Result<Output> {
    rpc_output(cmd.stdin(Stdio::null()), 15)
}

fn result(check: &str, code: &str, detail: &str, next: &str) -> Value {
    json!({"check":check,"status":if code == "ok" {"pass"} else {"fail"},"code":code,"detail":detail,"next_step":next})
}

fn ssh_failure(target: &str, stderr: &[u8]) -> Value {
    let diagnostic = String::from_utf8_lossy(stderr);
    let msg = diagnostic.to_ascii_lowercase();
    let fingerprint = diagnostic.lines().find_map(|line| {
        let key = line.strip_prefix("debug1: Server host key: ")?;
        key.split_whitespace().nth(1).filter(|fp| {
            fp.starts_with("SHA256:")
                && fp.len() <= 64
                && fp[7..]
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"+/=".contains(&c))
        })
    });
    let attempted_account = diagnostic.lines().find_map(|line| {
        let (_, tail) = line
            .strip_prefix("debug1: Authenticating to ")?
            .rsplit_once(" as ")?;
        let user = tail.trim_matches('\'');
        if !user.is_empty()
            && user.len() <= 255
            && user
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
        {
            Some(user)
        } else {
            None
        }
    });

    let (code, detail, next) = if msg.contains("revoked host key")
        || msg.contains("remote host identification has changed")
        || msg.contains("host key for") && msg.contains("has changed")
    {
        ("changed_host_key", "The saved host key differs from the key presented.", "Stop and verify the new fingerprint with the server administrator before updating the saved key.".into())
    } else if msg.contains("host key verification failed")
        || msg.contains("no matching host key is known")
    {
        ("unknown_host_key", "SSH could not verify this destination's host key.", format!("On the Mac run ssh -o StrictHostKeyChecking=ask -- {target}. Compare the fingerprint with the server's fingerprint before accepting, then retry."))
    } else if msg.contains("permission denied") || msg.contains("authentication failed") {
        ("authentication", "The SSH account or key was rejected.", format!("Run ssh -G -- {target} on the source host to check the effective user and identityfile. Authorize that key for the destination account, then retry."))
    } else if msg.contains("could not resolve") || msg.contains("name or service not known") {
        (
            "resolve",
            "The source could not resolve the SSH destination.",
            "Check the SSH alias in ~/.ssh/config or enter the server's reachable DNS name.".into(),
        )
    } else if ["timed out", "refused", "no route", "unreachable"]
        .iter()
        .any(|s| msg.contains(s))
    {
        (
            "unreachable",
            "The SSH endpoint is unreachable from the source.",
            "Check the source network or VPN, SSH port and server's SSH service, then retry."
                .into(),
        )
    } else {
        ("ssh_failure", "The SSH connection or account check failed.", format!("Run ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -- {target} 'id -un' on the source host to inspect the connection."))
    };
    let mut detail = detail.to_owned();
    if matches!(code, "unknown_host_key" | "changed_host_key") {
        if let Some(fp) = fingerprint {
            detail.push_str(&format!(" Presented fingerprint: {fp}."));
        }
    }
    if code == "authentication" {
        if let Some(user) = attempted_account.or_else(|| target.split_once('@').map(|p| p.0)) {
            detail.push_str(&format!(" Attempted account: {user}."));
        }
    }
    result("ssh", code, &detail, &next)
}

pub fn ssh_check(target: &str) -> Result<Value> {
    if !valid_target(target) {
        return Ok(result(
            "ssh",
            "invalid_target",
            "Invalid SSH destination.",
            "Enter an SSH alias or user@host. Set a custom port in ~/.ssh/config.",
        ));
    }
    let response = match probe(&mut remote_command(target, "id -un")) {
        Ok(reply) => reply,
        Err(err) => {
            return Ok(result(
                "ssh",
                "ssh_failure",
                &format!("SSH check could not finish: {err}"),
                "Check that OpenSSH is installed and the destination is reachable, then retry.",
            ))
        }
    };
    if !response.status.success() {
        return Ok(ssh_failure(target, &response.stderr));
    }
    let account = String::from_utf8_lossy(&response.stdout);
    let account = account.trim();
    if account.is_empty() || account.len() > 255 || account.chars().any(char::is_control) {
        return Ok(result(
            "ssh",
            "ssh_failure",
            "SSH did not return a valid account name.",
            "Check the destination login shell and run id -un over SSH.",
        ));
    }
    Ok(result(
        "ssh",
        "ok",
        &format!("Authenticated to {target} as {account} with a verified host key."),
        "",
    ))
}

fn supported_git(stdout: &[u8]) -> bool {
    let text = String::from_utf8_lossy(stdout);
    let Some(version) = text
        .trim()
        .strip_prefix("git version ")
        .and_then(|v| v.split_whitespace().next())
    else {
        return false;
    };
    let mut parts = version.split('.');
    let major = parts.next().and_then(|v| v.parse::<u32>().ok());
    let minor = parts.next().and_then(|v| v.parse::<u32>().ok());
    matches!((major,minor),(Some(m),Some(n)) if (m,n) >= (2,31))
}

fn orca_running(stdout: &[u8]) -> bool {
    serde_json::from_slice::<Value>(stdout).is_ok_and(|v| {
        v["ok"] == true
            && v["result"]["runtime"]["state"] == "ready"
            && v["result"]["runtime"]["reachable"] != false
    })
}

// ssh exits 255 for its own failures and also passes through a remote command
// that exits 255. At the DEBUG1 level every probe uses, ssh logs the remote
// command's status, so only a 255 without that line is a lost connection.
fn ssh_lost(reply: &Output) -> bool {
    reply.status.code() == Some(255)
        && !String::from_utf8_lossy(&reply.stderr)
            .lines()
            .any(|line| line.trim_end() == "debug1: Exit status 255")
}

// `over_ssh` is false for commands run on this machine, whose exit status is
// always their own.
fn runtime_check(
    name: &str,
    cmd: &mut Command,
    over_ssh: bool,
    predicate: fn(&[u8]) -> bool,
    message: &str,
    next: &str,
) -> Value {
    match probe(cmd) {
        Ok(r) if r.status.success() && predicate(&r.stdout) => result(name, "ok", message, ""),
        Ok(r) if over_ssh && ssh_lost(&r) => result(
            name,
            "connection_lost",
            "The SSH session ended during this check.",
            "Recheck the SSH connection and retry.",
        ),
        Ok(r) if r.status.code() == Some(127) => result(
            name,
            "command_missing",
            "The required executable was not found at its configured path or in the account's PATH.",
            next,
        ),
        Err(error)
            if error
                .downcast_ref::<std::io::Error>()
                .is_some_and(|err| err.kind() == std::io::ErrorKind::NotFound) =>
        {
            result(
                name,
                "command_missing",
                "The required executable was not found on the source.",
                next,
            )
        }
        Err(_) => result(
            name,
            "probe_failed",
            "The check failed to start or finish within its deadline.",
            next,
        ),
        Ok(_) if name.ends_with("_git") => result(
            name,
            "git_version",
            "Git did not report a supported version (2.31 or later).",
            next,
        ),
        Ok(_) if name.ends_with("_orca") => result(
            name,
            "runtime_unavailable",
            "Orca did not report a reachable, ready runtime.",
            next,
        ),
        Ok(_) => result(
            name,
            "agent_login_required",
            "The selected agent did not confirm an authenticated login on the destination.",
            next,
        ),
    }
}

pub fn local_checks() -> Vec<Value> {
    let mut checks = Vec::new();
    let mut git = crate::executables::command("git");
    checks.push(runtime_check(
        "source_git",
        git.arg("--version"),
        false,
        supported_git,
        "Source Git is at least 2.31.",
        "Install Git 2.31 or later on the source and check git --version.",
    ));
    let mut orca = crate::executables::command("orca");
    checks.push(runtime_check(
        "source_orca",
        orca.args(["status", "--json"]),
        false,
        orca_running,
        "Source Orca runtime responded.",
        "Start Orca on the source and verify orca status --json.",
    ));
    checks
}

pub fn destination_report() -> Value {
    let mut checks = local_checks();
    for check in &mut checks {
        if let Some(name) = check["check"].as_str() {
            check["check"] = json!(name.replace("source_", "destination_"));
        }
        // The same checks run here, so say whose Git and Orca they describe.
        for field in ["detail", "next_step"] {
            if let Some(text) = check[field].as_str() {
                check[field] = json!(text
                    .replace("Source ", "Destination ")
                    .replace("on the source", "on the destination"));
            }
        }
    }
    json!({"revision": crate::setup::revision(), "checks":checks})
}

// Agent authentication is checked after selection, before checkpoint/close, and
// again before destination creation. Pairing itself must work without Codex.
pub fn agent_report(agent: &str) -> Result<Value> {
    let spec = crate::agents::find(agent).context("unsupported agent")?;
    let (binary, args) = (spec.binary, spec.login_check);
    let (ok, next) = if spec.login_verified {
        (format!("Destination {binary} reports an authenticated login."),
         format!("Install {binary} and sign in under the destination Orca account; verify `{binary} {}` there.", args.join(" ")))
    } else {
        (format!("Destination {binary} is installed. It has no sign-in status command, so its login is not checked: sign in there before the handoff."),
         format!("Install {binary} under the destination Orca account and sign in there; verify `{binary} {}` there.", args.join(" ")))
    };
    let mut check = runtime_check(
        &format!("destination_{agent}"),
        crate::executables::command(binary).args(args),
        false,
        |_| true,
        &ok,
        &next,
    );
    if !spec.login_verified && check["code"] == "agent_login_required" {
        check["code"] = json!("agent_unavailable");
        check["detail"] = json!(format!("Destination {binary} did not run."));
    }
    check["agent"] = json!(agent);
    Ok(check)
}

pub fn require_agent(agent: &str) -> Result<()> {
    let check = agent_report(agent)?;
    ensure!(
        check["status"] == "pass",
        "Destination {agent} is not ready: {}. {}",
        check["detail"],
        check["next_step"]
    );
    Ok(())
}

/// Preview resolves this check itself: it installs a published helper pair or
/// stops with the same instruction, so it does not treat it as a prerequisite.
pub const HELPER_CHECK: &str = "destination_helper";

// A handoff runs this exact path over SSH. A configuration written by hand
// skips Preview's helper install, and its transfer would fail with exit status
// 127 after the source closed. Read-only: nothing is installed here.
fn helper_check(target: &str, home: Option<&str>) -> Value {
    let Some(home) = home else {
        return json!({"check":HELPER_CHECK,"status":"skipped","code":"home_required","detail":"Needs the destination home directory.","next_step":"Resolve the destination_home check and retry."});
    };
    let binary = format!("{home}/.local/bin/orca-offload");
    let expected = crate::setup::revision();
    // A development build cannot be downloaded; Preview refuses the same way.
    let next = if expected.starts_with("dev-") {
        format!("This is a development build: build and install the same source tree on both machines, or run orca-offload install-helpers {target} to install a published pair.")
    } else {
        format!("Run Preview (orca-offload setup), which installs revision {expected} on both machines, or run orca-offload install-helpers {target}.")
    };
    let line = format!("'{}' --revision", binary.replace('\'', "'\"'\"'"));
    let reply = match probe(&mut remote_command(target, &line)) {
        Ok(reply) => reply,
        Err(_) => {
            return result(
                HELPER_CHECK,
                "probe_failed",
                "The check failed to start or finish within its deadline.",
                "Recheck the SSH connection and retry.",
            )
        }
    };
    if ssh_lost(&reply) {
        return result(
            HELPER_CHECK,
            "connection_lost",
            "The SSH session ended during this check.",
            "Recheck the SSH connection and retry.",
        );
    }
    let found = String::from_utf8_lossy(&reply.stdout);
    if reply.status.success() && found.trim() == expected {
        return result(
            HELPER_CHECK,
            "ok",
            "Destination helper matches this build.",
            "",
        );
    }
    if matches!(reply.status.code(), Some(126 | 127)) {
        return result(
            HELPER_CHECK,
            "helper_missing",
            &format!("No runnable Offload helper at {binary} on the destination."),
            &next,
        );
    }
    result(
        HELPER_CHECK,
        "helper_revision",
        &format!("The Offload helper at {binary} on the destination differs from this build or did not report a revision."),
        &next,
    )
}

pub fn report(target: &str) -> Result<Value> {
    let ssh = ssh_check(target)?;
    let connected = ssh["status"] == "pass";
    let mut checks = vec![ssh];
    checks.extend(local_checks());
    let mut remote_home = None;
    if connected {
        if let Ok(reply) = probe(&mut remote_command(target, r#"printf '%s' "$HOME""#)) {
            if reply.status.success() {
                if let Ok(value) = String::from_utf8(reply.stdout) {
                    if std::path::Path::new(&value).is_absolute()
                        && !value.chars().any(char::is_control)
                    {
                        remote_home = Some(value);
                    }
                }
            }
        }
        checks.push(if remote_home.is_some() {
            result(
                "destination_home",
                "ok",
                "Destination home directory resolved.",
                "",
            )
        } else {
            result(
                "destination_home",
                "home_unavailable",
                "Destination home directory could not be determined.",
                "Set an absolute HOME for this SSH account and retry.",
            )
        });
        checks.push(runtime_check(
            "destination_git",
            &mut remote_command(target, "git --version"),
            true,
            supported_git,
            "Destination Git is at least 2.31.",
            "Install Git 2.31 or later on the destination and expose it to noninteractive SSH.",
        ));
        checks.push(runtime_check("destination_orca",&mut remote_command(target,"orca status --json"),true,orca_running,"Destination Orca runtime responded.","Start the destination Orca runtime and verify orca status --json over SSH as the selected account."));
        checks.push(helper_check(target, remote_home.as_deref()));
    } else {
        for name in [
            "destination_home",
            "destination_git",
            "destination_orca",
            HELPER_CHECK,
        ] {
            checks.push(json!({"check":name,"status":"skipped","code":"ssh_required","detail":"Needs a verified SSH connection.","next_step":"Resolve the SSH check and retry."}));
        }
    }
    Ok(
        json!({"ready":checks.iter().all(|c|c["status"]=="pass"),"checks":checks,"remote_home":remote_home}),
    )
}

pub fn cli(args: &[String]) -> Result<()> {
    let fix = args.len() >= 2 && args[1] == "--fix";
    let rest = &args[if fix { 2 } else { 1 }.min(args.len())..];
    ensure!(
        !args.is_empty()
            && (!fix || args[0] == "--paired")
            && matches!(rest, [] | [_])
            && rest.iter().all(|flag| flag == "--json"),
        "usage: doctor SSH_TARGET [--json] | doctor --paired [--fix] [--json]"
    );
    let json_output = !rest.is_empty();
    let mut exit = 0;
    let report = if args[0] == "--paired" {
        let selected = crate::pairing::saved()?
            .context("Select a destination with orca-offload pair first")?;
        if fix {
            let (report, code) = crate::fix::run(&selected)?;
            exit = code;
            report
        } else {
            crate::pairing::report(&selected)?
        }
    } else {
        report(&args[0])?
    };
    if json_output {
        println!("{}", serde_json::to_string_pretty(&report)?);
    } else if let Some(checks) = report["checks"].as_array() {
        for check in checks {
            println!(
                "{} [{}] {}",
                crate::clean(check["check"].as_str().unwrap_or("")),
                crate::clean(check["status"].as_str().unwrap_or("")),
                crate::clean(check["detail"].as_str().unwrap_or(""))
            );
            if let Some(next) = check["next_step"].as_str().filter(|s| !s.is_empty()) {
                println!("  {}", crate::clean(next));
            }
        }
    }
    if exit != 0 {
        std::process::exit(exit);
    }
    if report["ready"] != true {
        bail!("connection check incomplete");
    }
    Ok(())
}
