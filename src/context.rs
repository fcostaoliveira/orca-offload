//! `session-context`: what an agent starting in this directory should know
//! about Offload, for the session-start hooks of the agent plugins.
//!
//! A source session resumed after its workspace was handed off would otherwise
//! carry on a task that now runs on the destination, and its changes would not
//! follow. A session started during a handoff must not race the snapshot or
//! answer the review. Prints nothing when no handoff concerns this directory,
//! and never fails: a hook must not stop an agent from starting.
use super::*;

pub fn run(args: &[String]) -> Result<()> {
    let vibe = args.iter().any(|a| a == "--vibe");
    if let Ok(Some(text)) = describe() {
        if vibe {
            // Vibe reads hook output as JSON; Claude Code and Codex take text.
            println!(
                "{}",
                json!({"hook_specific_output": {"additional_context": text}})
            );
        } else {
            println!("{text}");
        }
    }
    Ok(())
}

fn describe() -> Result<Option<String>> {
    let here = env::current_dir()?.canonicalize()?;
    let batches = state()?.join("batches");
    if !batches.is_dir() {
        return Ok(None);
    }
    // The most recent batch that includes this directory decides.
    let mut newest: Option<(std::time::SystemTime, PathBuf, Value)> = None;
    for entry in fs::read_dir(&batches)? {
        let dir = entry?.path();
        let Ok(config) = load(&dir.join("config.json")) else {
            continue;
        };
        if dir.join("abandoned.json").exists() {
            continue;
        }
        let Ok(items) = list(&config, "workspaces") else {
            continue;
        };
        for item in items {
            let Some(source) = item["source"].as_str() else {
                continue;
            };
            if !here.starts_with(source) {
                continue;
            }
            let Some(id) = item["id"].as_str().and_then(|id| valid_id(id).ok()) else {
                continue;
            };
            let record = dir.join(id).join("state.json");
            let state = load(&record).unwrap_or_else(|_| json!({"phase": "queued"}));
            let Ok(modified) = fs::metadata(dir.join("config.json")).and_then(|m| m.modified())
            else {
                continue;
            };
            if newest.as_ref().is_none_or(|(time, _, _)| modified > *time) {
                newest = Some((modified, dir.clone(), state));
            }
        }
    }
    let Some((_, dir, state)) = newest else {
        return Ok(None);
    };
    let batch = dir.file_name().and_then(|n| n.to_str()).unwrap_or("?");
    let phase = state["phase"].as_str().unwrap_or("queued");
    let config = load(&dir.join("config.json")).unwrap_or_default();
    let destination = match (
        config["orca_environment"].as_str(),
        config["ssh_host"].as_str(),
    ) {
        // A queued batch records the destination's display name, so a session
        // start never pays an `orca host list` call just to print it.
        (Some(id), _) => config["destination_name"]
            .as_str()
            .and_then(quoted_destination_name)
            .unwrap_or_else(|| format!("Orca environment {}", clean(id))),
        (None, Some(host)) => clean(host),
        (None, None) => "the destination".to_owned(),
    };
    // A declined review records its reason in `error`; it is an answer, and the
    // workspace is the source's again.
    if phase == "review-declined" {
        return Ok(None);
    }
    if let Some(error) = state["error"].as_str().filter(|e| !e.is_empty()) {
        return Ok(Some(format!(
            "Orca Offload: the handoff of this workspace to {destination} (batch {batch}) stopped at phase {phase} with an error: {}. The user decides whether to retry (`orca-offload retry {batch}`) or abandon it (`orca-offload abandon {batch}`); see `orca-offload status {batch}`.",
            clean(error)
        )));
    }
    Ok(match phase {
        "launched" => Some(format!(
            "Orca Offload: this workspace was handed off to {destination} (batch {batch}), and its agent continues the task there in workspace {}. Unless the user says otherwise, do not continue that task here: changes made in this copy are not transferred.",
            clean(state["worktree_id"].as_str().unwrap_or("unknown"))
        )),
        "awaiting-review" | "awaiting-review-closed" => Some(format!(
            "Orca Offload: a handoff of this workspace to {destination} (batch {batch}) is waiting for the user's checkpoint review. Never answer or approve that review yourself; the user approves it with `orca-offload review {batch}`. Avoid changing files meanwhile: a change after the checkpoint stops the handoff."
        )),
        _ => Some(format!(
            "Orca Offload: a handoff of this workspace to {destination} (batch {batch}) is in progress (phase {phase}). Avoid changing files until it finishes; `orca-offload status {batch}` shows it."
        )),
    })
}

fn quoted_destination_name(name: &str) -> Option<String> {
    let name: String = name
        .chars()
        .filter(|&ch| !review::hidden_character(ch))
        .take(64)
        .collect();
    let name = name.trim();
    (!name.is_empty()).then(|| json!(name).to_string())
}
