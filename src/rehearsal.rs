use crate::{id, orca, source_terminals, string};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{path::Path, thread, time::Duration};

pub fn run(args: &[String]) -> Result<Value> {
    match args {
        [flag, worktree] if flag == "--inspect" => inspect(worktree),
        [] => create(None, "codex"),
        [repo] if !repo.is_empty() && !repo.starts_with('-') => create(Some(repo), "codex"),
        [flag, agent] if flag == "--agent" => create(None, agent),
        [repo, flag, agent] if !repo.is_empty() && !repo.starts_with('-') && flag == "--agent" => create(Some(repo), agent),
        _ => bail!(
            "usage: create-test-workspace [REPO_ID] [--agent codex|claude|mistral-vibe] | create-test-workspace --inspect WORKTREE_ID"
        ),
    }
}

fn create(repo: Option<&str>, agent: &str) -> Result<Value> {
    ensure!(
        crate::agents::supported(agent),
        "agent must be {}",
        crate::agents::IDS
    );
    let name = format!("offload-test-{}", &id()[..12]);
    let mut args = vec![
        "worktree",
        "create",
        "--name",
        &name,
        "--agent",
        agent,
        "--surface",
        "terminal",
        "--setup",
        "skip",
        "--no-parent",
    ];
    let selector = repo.map(|value| format!("id:{}", value.strip_prefix("id:").unwrap_or(value)));
    if let Some(ref selector) = selector {
        args.extend(["--repo", selector]);
    }
    let recovery = || {
        format!("Check the source host for workspace {name} before creating another. If present, get its ID with `orca worktree list --json` and use `create-test-workspace --inspect WORKTREE_ID`.")
    };
    let created = orca(&args).with_context(recovery)?;
    let worktree = string(&created["worktree"], "id").with_context(recovery)?;
    let recheck = || {
        inspect(worktree)
            .with_context(|| format!("Created {name}. Inspect worktree {worktree} to continue."))
    };
    let mut report = recheck()?;
    // The create receipt can arrive before the agent has drawn its first screen.
    for _ in 0..4 {
        if report["status"] != "starting" {
            break;
        }
        thread::sleep(Duration::from_millis(400));
        report = recheck()?;
    }
    report["workspace_name"] = json!(name);
    Ok(report)
}

fn inspect(worktree: &str) -> Result<Value> {
    ensure!(!worktree.is_empty(), "missing workspace ID");
    let result = orca(&["worktree", "show", "--worktree", &format!("id:{worktree}")])?;
    let row = &result["worktree"];
    ensure!(
        row["id"] == worktree,
        "Orca returned a different workspace ID"
    );
    let path = string(row, "path")?;
    ensure!(
        Path::new(path).is_absolute(),
        "expected absolute worktree path"
    );
    let mut report = json!({"worktree_id": worktree, "source": path,
        "status": "inspect_terminal", "next_step": "Open this workspace on the source host in Orca Mobile. Review any agent trust prompt in its terminal, then rerun create-test-workspace --inspect with this worktree_id."});
    let terminals = match source_terminals(&json!({"source": path})) {
        Ok(terminals) => terminals,
        Err(error) => {
            report["detail"] = json!(error.to_string());
            return Ok(report);
        }
    };
    if terminals.is_empty() {
        report["status"] = json!("starting");
        report["detail"] = json!("The agent terminal has not appeared yet.");
        return Ok(report);
    }
    let [terminal] = terminals.as_slice() else {
        report["detail"] = json!(format!(
            "Expected one terminal in the test workspace; found {}.",
            terminals.len()
        ));
        return Ok(report);
    };
    if terminal["executionHostId"] != "local"
        || terminal["worktreePath"] != path
        || terminal["agentIdentity"]
            .as_str()
            .is_none_or(|agent| !crate::agents::supported(agent))
    {
        report["detail"] = json!(format!(
            "Cannot verify that this is the test workspace's local {} terminal.",
            crate::agents::NAMES
        ));
        return Ok(report);
    }
    let handle = string(terminal, "handle")?;
    report["terminal"] = json!(handle);
    report["agent"] = terminal["agentIdentity"].clone();
    let read = match orca(&["terminal", "read", "--terminal", handle, "--screen"]) {
        Ok(read) => read,
        Err(error) => {
            report["detail"] = json!(error.to_string());
            return Ok(report);
        }
    };
    let screen = &read["terminal"];
    if screen["handle"] != handle || screen["source"] != "screen" || screen["status"] != "running" {
        report["detail"] = json!("A current, running terminal screen is unavailable.");
        return Ok(report);
    }
    let Some(lines) = screen["tail"].as_array() else {
        return Ok(report);
    };
    let rendered = lines
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join(" ");
    let normalized = rendered
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    if [
        "trust this folder",
        "trust this directory",
        "trust the contents",
        "trust this workspace",
        "trust this project",
        "do you trust",
        "hooks need review",
        "yes, continue",
    ]
    .iter()
    .any(|s| normalized.contains(s))
        && normalized.contains("trust")
    {
        report["status"] = json!("trust_prompt");
        report["next_step"] = json!("The agent is asking you to review workspace or hook trust. Open its terminal in Orca Mobile, review the requested access, and answer the prompt there. Reinspect the same worktree after answering.");
    } else if normalized.is_empty() {
        report["status"] = json!("starting");
    } else {
        report["status"] = json!("no_trust_prompt_detected");
        report["next_step"] = json!("Check the agent terminal in Orca Mobile. Once it is ready, select this workspace in the picker and preview the transfer.");
    }
    Ok(report)
}
