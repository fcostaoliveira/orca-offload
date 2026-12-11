//! Releasing a batch that will not finish, and getting the source agent back.
//!
//! One rule decides it. Abandon is allowed when the destination is known not to
//! have launched an agent for every unfinished item, whatever happened to the
//! source terminal. The source worktree is never touched by a handoff, so the
//! closed agent can be resumed there. Where the launch is not known, abandon
//! refuses and says what to check; `--force` is the explicit way past that.
use super::*;

pub fn batch_name(dir: &Path) -> Result<String> {
    Ok(dir
        .parent()
        .and_then(Path::file_name)
        .and_then(|name| name.to_str())
        .context("missing batch")?
        .to_owned())
}

fn source_closed(dir: &Path) -> Result<bool> {
    let binding = dir.join("review-binding.json");
    Ok(dir.join("close-requested.json").try_exists()?
        || dir.join("close-confirmed.json").try_exists()?
        || (binding.try_exists()? && load(&binding)?["source_closed"] == true))
}

/// How to get the source agent back. The recorded session identity names the
/// agent; both CLIs resume the latest conversation of the directory they start in.
///
/// The receipts only say a close was requested. Resuming while an agent is
/// still running there would start a second copy, so the live terminal
/// inventory decides whether a command is printed at all.
pub fn resume_hint(item: &Value, dir: &Path) -> Result<String> {
    let source = string(item, "source")?;
    if !source_closed(dir)? {
        return Ok(format!(
            "Source agent in {source} was left open; nothing to resume."
        ));
    }
    let agent = workspace_agent(item)?;
    let command = format!(
        "cd '{}' && {}",
        source.replace('\'', "'\"'\"'"),
        if agent == "claude" {
            "claude --continue"
        } else {
            "codex resume --last"
        }
    );
    Ok(match source_terminals(item) {
        Ok(rows) => {
            let open = rows.iter().find(|row| {
                !row["agentIdentity"].is_null()
                    && row["ptyId"].as_str().is_some_and(|id| !id.is_empty())
            });
            match open {
                Some(row) => format!("An agent session is still open in {source} (terminal {}), although its close was requested. Continue there; do not start another copy.", clean(row["handle"].as_str().unwrap_or("unknown"))),
                None => format!("Source {agent} session in {source} is closed. The worktree is intact. To resume it, open a terminal and run: {command}"),
            }
        }
        Err(error) => format!("The close of the source {agent} session in {source} was requested, but its terminals could not be listed ({}). Look at the worktree in Orca first. Only if no agent is open there, resume it with: {command}", clean(&format!("{error:#}"))),
    })
}

/// A paired upload is sealed and its `_receive` job requested as separate
/// calls. Every failure from the job request onwards is reported with the job
/// ID (src/pairing.rs), so a failure without one happened before the
/// destination was asked to run anything.
pub fn receive_never_ran(config: &Value, error: &anyhow::Error) -> bool {
    config.get("orca_environment").is_some() && !format!("{error:#}").contains("Paired job")
}

// The upload is attempted only from `snapshotted`, and this helper records the
// attempt before it starts. Older batches without that record, and sources an
// older helper closed, are not known to be untransferred.
fn transfer_started(record: &Value, dir: &Path) -> Result<bool> {
    let binding = dir.join("review-binding.json");
    if binding.try_exists()? && load(&binding)?["source_closed"] == true {
        return Ok(true);
    }
    Ok(match record["phase"].as_str() {
        Some(
            "queued" | "checkpointing" | "awaiting-review" | "review-declined" | "checkpointed",
        ) => false,
        Some("snapshotted") => record["transfer"] != "not-started",
        _ => true,
    })
}

/// Destination side. `check` reports whether an agent launch is possible for
/// this transfer; `commit` also marks a transfer that has not launched so that
/// a late or queued receive can no longer launch it.
pub fn destination_transfer(args: &[String]) -> Result<Value> {
    let [transfer, mode] = args else {
        bail!("expected transfer and check or commit");
    };
    valid_id(transfer)?;
    let state = state()?;
    fs::create_dir_all(&state)?;
    let _global = lock(&state.join("incoming.lock"))?;
    let dir = state.join("incoming").join(transfer);
    let record = dir.join("state.json");
    // A receive holds this lock for its whole run.
    let _transfer = if dir.is_dir() {
        let file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(dir.join("lock"))?;
        match FileExt::try_lock_exclusive(&file) {
            Ok(()) => Some(file),
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                return Ok(json!({"launch_possible":true,"phase":"running"}));
            }
            Err(error) => return Err(error.into()),
        }
    } else {
        None
    };
    let mut saved = if record.try_exists()? {
        load(&record)?
    } else {
        Value::Null
    };
    let phase = saved["phase"].as_str().unwrap_or("absent").to_owned();
    // The agent is launched only after `launching` is saved.
    let launch_possible = !matches!(
        phase.as_str(),
        "absent" | "creating" | "prepared" | "restoring" | "abandoned"
    );
    if mode == "commit" && !launch_possible && phase != "abandoned" {
        fs::create_dir_all(&dir)?;
        if !saved.is_object() {
            saved = json!({});
        }
        saved["abandoned_from"] = json!(phase);
        saved["phase"] = json!("abandoned");
        save(&record, &saved)?;
    }
    Ok(
        json!({"launch_possible":launch_possible,"phase":phase,"path":saved["path"],"workspace":saved["workspace"]}),
    )
}

fn ask_destination(config: &Value, transfer: &str, mode: &str) -> Result<Value> {
    let reply: Value = serde_json::from_slice(&remote(
        config,
        &["_abandon-transfer", transfer, mode],
        None,
    )?)?;
    ensure!(
        reply["launch_possible"].is_boolean() && reply["phase"].is_string(),
        "invalid destination reply"
    );
    Ok(reply)
}

fn checks(config: &Value, transfer: &str) -> Result<String> {
    Ok(format!("On the destination {}, read ~/.orca-offload/incoming/{transfer}/state.json. If its phase is launched, the handoff happened: choose Retry here, which only replays the acknowledgement. If it is launching or delivery-review, run `orca terminal list --worktree path:PATH --json` there with the path that file names and look for an agent session in workspace offload-{}. Keep a launched agent.", clean(destination(config)?), &transfer[..16]))
}

fn print_receipts(dir: &Path) -> Result<()> {
    println!("  Saved receipts in {}:", dir.display());
    for name in [
        "state.json",
        "checkpoint-requested.json",
        "review-binding.json",
        "review-approved.json",
        "review-declined.json",
        "close-requested.json",
        "close-confirmed.json",
    ] {
        let file = dir.join(name);
        if !file.try_exists()? {
            continue;
        }
        match load(&file) {
            Ok(value) => println!("    {name}: {}", clean(&value.to_string())),
            Err(error) => println!("    {name}: unreadable ({})", clean(&error.to_string())),
        }
    }
    for name in ["handoff.md", "snapshot.zip"] {
        if dir.join(name).try_exists()? {
            println!("    {name}: kept");
        }
    }
    Ok(())
}

pub fn run(state: &Path, args: &[String]) -> Result<()> {
    let batch_id = valid_id(args.first().context("missing argument")?)?;
    let force = args.get(1).is_some_and(|flag| flag == "--force");
    let dir = state.join("batches").join(batch_id);
    let _admission = lock(&state.join("batches.lock"))?;
    let config = load(&dir.join("config.json"))?;
    let worker = OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("worker.lock"))?;
    FileExt::try_lock_exclusive(&worker)
        .context("batch is still running; retry after it finishes")?;
    let mut unfinished = Vec::new();
    for item in list(&config, "workspaces")? {
        let transfer = valid_id(string(item, "id")?)?;
        let item_dir = dir.join(transfer);
        let file = item_dir.join("state.json");
        let record = if file.try_exists()? {
            load(&file)?
        } else {
            json!({"phase":"queued"})
        };
        if record["phase"] != "launched" {
            unfinished.push((item, transfer, item_dir, record));
        }
    }
    ensure!(!unfinished.is_empty(), "batch is already complete");
    let mut refused = Vec::new();
    let mut started = Vec::new();
    if !force {
        for (item, transfer, item_dir, record) in &unfinished {
            if !transfer_started(record, item_dir)? {
                continue;
            }
            let source = string(item, "source")?;
            match ask_destination(&config, transfer, "check") {
                Ok(reply) if reply["launch_possible"] == false => started.push((*transfer, source)),
                Ok(reply) => refused.push(format!(
                    "{source}: the destination may have launched this transfer (destination phase: {}). {}",
                    clean(string(&reply, "phase")?),
                    checks(&config, transfer)?
                )),
                Err(error) => refused.push(format!(
                    "{source}: an upload was attempted and the destination could not be asked whether it launched ({}). {}",
                    clean(&format!("{error:#}")),
                    checks(&config, transfer)?
                )),
            }
        }
        ensure!(
            refused.is_empty(),
            "abandon refused; nothing was changed. {} Once you know, `orca-offload abandon {batch_id} --force` prints the saved receipts and releases the source.",
            refused.join(" ")
        );
        // Every item is known not to have launched. Make that permanent on the
        // destination before releasing the source.
        for (transfer, source) in &started {
            let reply = ask_destination(&config, transfer, "commit")
                .with_context(|| format!("{source}: could not mark the transfer abandoned on the destination; run abandon again"))?;
            ensure!(
                reply["launch_possible"] == false,
                "{source}: the destination started this transfer while abandon was checking it (phase: {}). {}",
                clean(string(&reply, "phase")?),
                checks(&config, transfer)?
            );
            if let Some(path) = reply["path"].as_str() {
                println!("{source}: the destination created worktree {} and did not launch an agent in it; remove it there when convenient.", clean(path));
            }
        }
    }
    // A forced release still tries to stop a queued or running receive from
    // launching afterwards. Where that cannot be done, say so before releasing.
    let mut unguarded = std::collections::HashSet::new();
    if force {
        for (item, transfer, item_dir, record) in &unfinished {
            if !transfer_started(record, item_dir)? {
                continue;
            }
            let problem = match ask_destination(&config, transfer, "commit") {
                Ok(reply) if reply["launch_possible"] == false => continue,
                Ok(reply) => format!("destination phase: {}", clean(string(&reply, "phase")?)),
                Err(error) => format!(
                    "the destination could not be reached: {}",
                    clean(&format!("{error:#}"))
                ),
            };
            unguarded.insert(*transfer);
            let warning = format!("WARNING: {}: THE DESTINATION MAY HAVE LAUNCHED THIS AGENT, OR MAY STILL LAUNCH IT ({problem}). Do not resume the source agent until the destination has been checked. {}", string(item, "source")?, checks(&config, transfer)?);
            println!("{warning}");
            eprintln!("{warning}");
        }
    }
    save(
        &dir.join("abandoned.json"),
        &json!({"batch_id": batch_id, "forced": force}),
    )?;
    println!("Abandoned batch {batch_id}");
    for (item, transfer, item_dir, record) in &unfinished {
        let source = string(item, "source")?;
        if force {
            if unguarded.contains(transfer) {
                println!("{source} (transfer {transfer}): released although the destination may launch it; see the warning above.");
            } else if transfer_started(record, item_dir)? {
                println!("{source} (transfer {transfer}): released; the destination did not launch it and is marked so it cannot.");
            } else {
                println!("{source} (transfer {transfer}): released; no upload was attempted.");
            }
            print_receipts(item_dir)?;
        } else {
            println!("{source}: the destination did not launch an agent for this workspace.");
        }
        if unguarded.contains(transfer) {
            println!("  Check the destination before resuming anything on the source.");
        }
        println!("  {}", resume_hint(item, item_dir)?);
        remove_attempt(item, item_dir);
    }
    println!("The workspace is released; prepare a new handoff when ready.");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_paired_failure_before_the_job_request_is_known_not_to_have_run() {
        let paired = json!({"orca_environment":"fixture"});
        let ssh = json!({"ssh_host":"fixture"});
        let before = anyhow::anyhow!("paired receiver did not accept upload");
        let after = anyhow::anyhow!("lost").context("Paired job 1 may have started; inspect it");
        let mismatch =
            anyhow::anyhow!("Paired job 1 acknowledgement mismatch; it may have started");
        assert!(receive_never_ran(&paired, &before));
        assert!(!receive_never_ran(&paired, &after));
        assert!(!receive_never_ran(&paired, &mismatch));
        // The one failure after the job request that has no other context.
        let after_request = include_str!("pairing.rs")
            .split_once(r#"{"op":"run""#)
            .unwrap()
            .1
            .split_once("\npub fn ")
            .unwrap()
            .0;
        assert!(after_request.contains("Paired job {job} acknowledgement mismatch"));
        // SSH is a single command: its failure says nothing about the stage.
        assert!(!receive_never_ran(&ssh, &before));
    }

    #[test]
    fn transfer_is_untouched_until_an_upload_is_recorded() {
        let dir = tempdir().unwrap();
        let started = |record: Value| transfer_started(&record, dir.path()).unwrap();
        for phase in [
            "queued",
            "checkpointing",
            "awaiting-review",
            "review-declined",
            "checkpointed",
        ] {
            assert!(!started(json!({"phase":phase})), "{phase}");
        }
        assert!(!started(
            json!({"phase":"snapshotted","transfer":"not-started"})
        ));
        assert!(started(json!({"phase":"snapshotted","transfer":"started"})));
        // A batch from an older helper has no record of the attempt.
        assert!(started(json!({"phase":"snapshotted"})));
        assert!(started(json!({"phase":"awaiting-review-closed"})));
        save(
            &dir.path().join("review-binding.json"),
            &json!({"source_closed":true}),
        )
        .unwrap();
        assert!(started(json!({"phase":"review-declined"})));
    }
}
