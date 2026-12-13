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
        include_str!("progress.rs"),
        include_str!("direct.rs"),
        include_str!("executables.rs"),
        include_str!("agents.rs"),
        include_str!("abandon.rs"),
        include_str!("clone.rs"),
        include_str!("fix.rs"),
        include_str!("context.rs"),
        include_str!("agent_plugins.rs"),
        include_str!("safety.rs"),
        include_str!("../receiver/bridge.mjs"),
        include_str!("../receiver/pull.mjs"),
        include_str!("../receiver/runner.mjs"),
        include_str!("../receiver/worker.ts"),
        include_str!("../scripts/install_helpers.py"),
    ]
    .into_iter()
    .chain(crate::agent_plugins::sources())
    {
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
        include_str!("../receiver/pull.mjs"),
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

pub fn offload_here(args: &[String]) -> Result<()> {
    use std::io::Write;
    let follow_batch = match args {
        [] => false,
        [flag] if flag == "--follow" => true,
        _ => bail!("usage: offload-here [--follow]"),
    };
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
    let batch = queue_or_preview(selected, false)?.context("no batch was queued")?;
    if follow_batch {
        follow(&batch)?;
    }
    Ok(())
}

/// Follow one batch in this terminal until it needs nothing more from it:
/// review here when the checkpoint is ready, then report the launch. Stopping
/// the follow stops nothing; the batch runs on its own worker.
pub fn follow(batch: &str) -> Result<()> {
    let dir = state()?.join("batches").join(valid_id(batch)?);
    let mut display = progress::Display::new();
    display.line(&format!("Following batch {batch}. Ctrl-C stops following only; the handoff continues (`orca-offload status {batch}`)."));
    let mut last = String::new();
    let mut reviewed = false;
    loop {
        ensure!(
            !dir.join("abandoned.json").try_exists()?,
            "Batch {batch} was abandoned."
        );
        let rows = batch_rows(&dir)?;
        let phase = |row: &Value| row["phase"].as_str().unwrap_or("queued").to_owned();
        let summary = rows
            .iter()
            .map(|row| {
                format!(
                    "{}: {}",
                    clean(row["source"].as_str().unwrap_or("?")),
                    clean(&phase(row))
                )
            })
            .collect::<Vec<_>>()
            .join("; ");
        if summary != last {
            display.line(&summary);
            last = summary;
        }
        let uploading = display.uploads(&rows, batch);
        // A declined review records why in `error`, but it is an answer, not a
        // failure to retry.
        if let Some(error) = rows
            .iter()
            .filter(|row| phase(row) != "review-declined")
            .find_map(|row| row["error"].as_str().filter(|e| !e.is_empty()))
        {
            bail!("{}\nAfter correcting it, `orca-offload retry {batch}` continues; `orca-offload status {batch}` shows every workspace.", clean(error));
        }
        if rows
            .iter()
            .all(|row| matches!(phase(row).as_str(), "launched" | "review-declined"))
        {
            for row in &rows {
                if let Some(upload) = row["upload"]["summary"].as_str() {
                    if rows.len() > 1 {
                        println!("{}: {upload}", clean(row["source"].as_str().unwrap_or("?")));
                    } else {
                        println!("{upload}");
                    }
                }
                if phase(row) == "launched" {
                    println!(
                        "Launched on the destination: {} (workspace {}).",
                        clean(row["source"].as_str().unwrap_or("?")),
                        clean(row["worktree_id"].as_str().unwrap_or("unknown"))
                    );
                } else {
                    println!(
                        "Declined; nothing was transferred: {}.",
                        clean(row["source"].as_str().unwrap_or("?"))
                    );
                }
            }
            return Ok(());
        }
        let items = list(&load(&dir.join("config.json"))?, "workspaces")?.clone();
        let waiting = rows
            .iter()
            .zip(&items)
            .any(|(row, item)| phase(row).starts_with("awaiting-review") && !decided(&dir, item));
        if waiting {
            ensure!(
                !reviewed,
                "The checkpoint review is still pending. Run `orca-offload review {batch}` when ready; nothing is closed or transferred until you approve it."
            );
            match review::run(&dir) {
                Ok(()) => reviewed = true,
                // The worker still holds the batch while it finishes the checkpoint.
                Err(error) if format!("{error:#}").contains("still being prepared") => {}
                Err(error) => return Err(error),
            }
        }
        // An upload is redrawn about once a second, and is looked for as soon
        // as one is due, so a short one is not missed between two looks.
        let soon = uploading
            || rows
                .iter()
                .any(|row| matches!(phase(row).as_str(), "checkpointed" | "snapshotted"));
        std::thread::sleep(Duration::from_secs(if soon { 1 } else { 2 }));
    }
}

/// Whether this workspace's checkpoint already has an answer.
fn decided(dir: &Path, item: &Value) -> bool {
    item["id"]
        .as_str()
        .and_then(|id| valid_id(id).ok())
        .is_some_and(|id| {
            let transfer = dir.join(id);
            transfer.join("review-approved.json").exists()
                || transfer.join("review-declined.json").exists()
        })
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
