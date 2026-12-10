//! Guided selection and the one-use Mobile transfer approval.
use super::*;

const PREREVIEW: &str =
    "Run Preview (orca-offload setup) and finish selecting the workspaces first.";

fn config_path() -> Result<PathBuf> {
    Ok(PathBuf::from(env::var("HOME")?).join(".config/orca-offload/config.json"))
}

// Release builds identify the exact revision used by the installer. Developer
// builds on different architectures can compare the compiled helper sources.
pub fn revision() -> String {
    if let Some(rev) = option_env!("ORCA_OFFLOAD_BUILD_REVISION") {
        return rev.into();
    }
    let mut digest = Sha256::new();
    for source in [
        include_str!("../Cargo.lock"),
        include_str!("../Cargo.toml"),
        include_str!("../main.rs"),
        include_str!("setup.rs"),
        include_str!("hosts.rs"),
        include_str!("incoming.rs"),
        include_str!("doctor.rs"),
        include_str!("picker.rs"),
        include_str!("rehearsal.rs"),
        include_str!("review.rs"),
        include_str!("submodules.rs"),
        include_str!("transport.rs"),
        include_str!("rpc.rs"),
        include_str!("mobile.rs"),
        include_str!("pairing.rs"),
        include_str!("executables.rs"),
        include_str!("../receiver/bridge.mjs"),
        include_str!("../receiver/runner.mjs"),
        include_str!("../receiver/worker.ts"),
        include_str!("../scripts/install_helpers.py"),
    ] {
        digest.update((source.len() as u64).to_le_bytes());
        digest.update(source.as_bytes());
    }
    format!("dev-{:x}", digest.finalize())
}

// Must match sourceDigest() in receiver/bridge.mjs, which the running plugin
// computes over the files it loaded.
pub fn receiver_digest() -> String {
    let mut digest = Sha256::new();
    for source in [
        include_str!("../receiver/bridge.mjs"),
        include_str!("../receiver/runner.mjs"),
        include_str!("../receiver/worker.ts"),
    ] {
        digest.update((source.len() as u64).to_le_bytes());
        digest.update(source.as_bytes());
    }
    format!("{:x}", digest.finalize())
}

pub fn install(args: &[String]) -> Result<()> {
    let mut command = executables::command("python3");
    command
        .arg("-c")
        .arg(include_str!("../scripts/install_helpers.py"))
        .args(args);
    if args.len() == 1 {
        if let Some(rev) = option_env!("ORCA_OFFLOAD_BUILD_REVISION") {
            command.args(["--revision", rev]);
        }
    }
    ensure!(
        command
            .status()
            .context("Install Python 3 on the source machine to run the helper installer")?
            .success(),
        "Helper installation failed. Resolve the installer diagnostic and retry."
    );
    Ok(())
}

fn verify_helper(host: &str, binary: &str) -> Result<()> {
    let config = json!({"ssh_host":host, "remote_binary":binary});
    let rev = revision();
    let matches = || {
        remote(&config, &["--revision"], None)
            .is_ok_and(|v| std::str::from_utf8(&v).is_ok_and(|s| s.trim() == rev))
    };
    if matches() {
        return Ok(());
    }
    ensure!(!rev.starts_with("dev-"),
        "Destination helper at {binary:?} is missing or differs from this development build. Build and install the same source tree on both machines, or run orca-offload install-helpers {host} to install a published pair and reopen Preview.");
    println!("Installing helpers for revision {rev} on source and destination…");
    install(&[host.into(), "--revision".into(), rev.clone()])?;
    ensure!(
        matches(),
        "Installed destination helper did not report the expected revision"
    );
    Ok(())
}

fn checked_home(host: &str) -> Result<String> {
    let report = doctor::report(host)?;
    // verify_helper follows and installs or explains the destination helper.
    let pending =
        |check: &&Value| check["check"] != doctor::HELPER_CHECK && check["status"] != "pass";
    if list(&report, "checks")?.iter().any(|check| pending(&check)) {
        for check in list(&report, "checks")?.iter().filter(pending) {
            if let Some(next) = check["next_step"].as_str().filter(|s| !s.is_empty()) {
                println!(
                    "{}: {}. {}",
                    clean(string(check, "check")?),
                    clean(string(check, "detail")?),
                    clean(next)
                );
            }
        }
        bail!("Connection check incomplete. Resolve the reported prerequisites and retry Preview.");
    }
    let home = string(&report, "remote_home")?;
    ensure!(
        Path::new(home).is_absolute(),
        "Destination account has no absolute home directory"
    );
    Ok(home.into())
}

pub(super) fn selection_lock() -> Result<(File, PathBuf)> {
    let dir = state()?;
    fs::create_dir_all(&dir)?;
    let path = dir.join("selection.lock");
    let file = OpenOptions::new().create(true).append(true).open(&path)?;
    if let Err(error) = FileExt::try_lock_exclusive(&file) {
        if error.kind() == io::ErrorKind::WouldBlock {
            bail!("Another orca-offload setup, start-selected, or pair command holds the selection lock. \
                   Let it finish, or press Ctrl-C in its terminal if setup was left open, then retry. \
                   To find the terminal, run: ps -Ao pid,tty,args | grep '[o]rca-offload'");
        }
        return Err(error).with_context(|| format!("locking {}", path.display()));
    }
    Ok((file, dir.join("selected.json")))
}

pub fn run() -> Result<()> {
    let (_lock, approval) = selection_lock()?;
    if approval.try_exists()? {
        fs::remove_file(&approval)?;
    }
    let config = config_path()?;
    let selected = guided_preview(picker::Selection::OtherWorkspaces(&config))?;
    save(&approval, &selected)?;
    println!("Preview complete. Use Offload selected to queue this selection.");
    Ok(())
}

pub fn offload_here() -> Result<()> {
    use std::io::Write;
    let selected = guided_preview(picker::Selection::CurrentWorkspace)?;
    print!(
        "Prepare this handoff? The agent will checkpoint, then wait for Review checkpoints before closing or transferring. [y/N] "
    );
    io::stdout().flush()?;
    let mut answer = String::new();
    io::stdin().read_line(&mut answer)?;
    if !matches!(answer.trim().to_ascii_lowercase().as_str(), "y" | "yes") {
        return Err(Cancelled.into());
    }
    queue_or_preview(selected, false)
}

fn guided_preview(selection: picker::Selection<'_>) -> Result<Value> {
    let mut destination = if let Some(destination) = pairing::saved()? {
        println!(
            "Using paired Orca destination {}. Use pair --clear to return to SSH selection.",
            destination["orca_environment"]
        );
        let report = pairing::report(&destination)?;
        ensure!(
            report["ready"] == true,
            "Paired prerequisites failed: {report}"
        );
        destination
    } else {
        let host = hosts::pick()?;
        let home = checked_home(&host)?;
        let binary = Path::new(&home).join(".local/bin/orca-offload");
        verify_helper(&host, path(&binary)?)?;
        json!({"ssh_host": host, "remote_binary": path(&binary)?})
    };
    picker::select_config(&mut destination, selection)
}

pub fn start() -> Result<()> {
    let (_lock, approval) = selection_lock()?;
    ensure!(
        approval.try_exists()?,
        "No saved Preview. Choose Preview (`orca-offload setup`), select the workspaces, and wait for `Preview complete`. Then choose Offload selected (`orca-offload start-selected`)."
    );
    let selected = load(&approval).context(PREREVIEW)?;
    let config = load(&config_path()?).context(PREREVIEW)?;
    ensure!(
        config == selected,
        "Configuration changed since Preview. {PREREVIEW}"
    );
    if selected.get("orca_environment").is_some() {
        let report = pairing::report(&selected)?;
        ensure!(
            report["ready"] == true,
            "Paired prerequisites failed: {report}"
        );
    } else {
        let host = string(&selected, "ssh_host")?;
        checked_home(host)?;
        verify_helper(host, string(&selected, "remote_binary")?)?;
    }
    // Queue the immutable value that was compared, even if a separate process
    // replaces config.json while we run the checks.
    queue_or_preview(selected, false)?;
    fs::remove_file(approval)?;
    Ok(())
}
