use super::*;
use std::collections::HashSet;
use std::io::Write;

pub(super) fn print_repos() -> Result<()> {
    let listing = orca(&["repo", "list"])?;
    let mut repos = Vec::new();
    for row in list(&listing, "repos")? {
        if !row["connectionId"].is_null() || row["kind"] == "folder" {
            continue;
        }
        let root = Path::new(string(row, "path")?);
        if !root.is_absolute() {
            continue;
        }
        if let Ok(origin) = transfer_origin(root) {
            repos.push(json!({"id": string(row, "id")?, "path": root, "origin": origin}));
        }
    }
    println!("{}", json!(repos));
    Ok(())
}

// Display filenames as quoted data so terminal control characters cannot redraw the picker.
pub(super) fn changes(item: &Value) -> Result<()> {
    let root = Path::new(string(item, "source")?);
    for (label, args) in [
        (
            "Staged",
            &["diff", "--cached", "--name-only", "-z", "HEAD"][..],
        ),
        ("Unstaged", &["diff", "--name-only", "-z"][..]),
    ] {
        let names = output(&mut git(root, args))?;
        for name in names.split(|byte| *byte == 0).filter(|n| !n.is_empty()) {
            println!("  {label}: {:?}", String::from_utf8_lossy(name));
        }
    }
    for name in untracked_selection(item, root)?.0 {
        println!("  Selected untracked: {name:?}");
    }
    Ok(())
}

fn choose(prompt: &str, count: usize, allow_empty: bool) -> Result<Vec<usize>> {
    print!("{prompt} ");
    io::stdout().flush()?;
    let mut line = String::new();
    ensure!(io::stdin().read_line(&mut line)? > 0, "selection cancelled");
    let mut indices = Vec::new();
    if !line.trim().is_empty() {
        for field in line.trim().split(',') {
            let number = field
                .trim()
                .parse::<usize>()
                .context("enter numbers separated by commas")?;
            ensure!((1..=count).contains(&number), "selection out of range");
            ensure!(!indices.contains(&(number - 1)), "duplicate selection");
            indices.push(number - 1);
        }
    }
    ensure!(
        allow_empty || !indices.is_empty(),
        "select at least one workspace"
    );
    Ok(indices)
}

struct Candidate {
    item: Value,
    repos: Vec<Value>,
}

fn candidate(source: &Path, repos: &[Value]) -> Result<Candidate> {
    let mut item = json!({"source": source, "include_untracked":[]});
    let terminals = source_terminals(&item)?;
    let [terminal] = terminals.as_slice() else {
        bail!("requires one local Claude or Codex terminal");
    };
    item["terminal"] = json!(string(terminal, "handle")?);
    item["agent"] = terminal["agentIdentity"].clone();
    source_agent(&item, &terminals)?;
    validate_source(&item)?;
    let origin = transfer_origin(source)?;
    let matches: Vec<_> = repos
        .iter()
        .filter(|r| r["origin"] == origin)
        .cloned()
        .collect();
    ensure!(
        !matches.is_empty(),
        "register a clone with the same origin on the destination"
    );
    Ok(Candidate {
        item,
        repos: matches,
    })
}

pub(super) fn run(args: &[String]) -> Result<()> {
    let [host, binary, config_path] = args else {
        bail!("usage: pick SSH_HOST ABS_REMOTE_BINARY CONFIG");
    };
    if host != "local-test" {
        let checks = crate::doctor::report(host)?;
        if checks["ready"] != true {
            for check in list(&checks, "checks")? {
                if check["status"] == "fail" {
                    eprintln!(
                        "{}: {}. {}",
                        string(check, "check")?,
                        string(check, "detail")?,
                        string(check, "next_step")?
                    );
                }
            }
            bail!("resolve the connection checks and repeat the picker");
        }
    }
    select(host, binary, Path::new(config_path)).map(|_| ())
}

pub(super) fn select(host: &str, binary: &str, config_path: &Path) -> Result<Value> {
    ensure!(
        Path::new(binary).is_absolute(),
        "specify the absolute destination helper path"
    );
    let mut config = json!({"ssh_host":host,"remote_binary":binary, "workspaces":[]});
    select_config(&mut config, config_path)
}

pub(super) fn select_config(config: &mut Value, config_path: &Path) -> Result<Value> {
    let repos: Vec<Value> = serde_json::from_slice(&remote(config, &["_repos"], None).context(
        "check the destination helper path and install the matching revision on both hosts",
    )?)?;
    let current = orca(&["worktree", "current"])
        .context("open the picker from a separate Orca control workspace")?;
    let control = Path::new(string(&current["worktree"], "path")?).canonicalize()?;
    let listing = orca(&["worktree", "list", "--limit", "10000"])?;
    ensure!(
        listing["truncated"] == false
            && listing["totalCount"].as_u64() == Some(list(&listing, "worktrees")?.len() as u64),
        "Orca returned a partial workspace list"
    );
    let mut seen = HashSet::from([control]);
    let mut candidates = Vec::new();
    for row in list(&listing, "worktrees")? {
        if row["hostId"].as_str().is_some_and(|h| h != "local") {
            continue;
        }
        let Ok(source) = Path::new(string(row, "path")?).canonicalize() else {
            continue;
        };
        if !seen.insert(source.clone()) {
            continue;
        }
        match candidate(&source, &repos) {
            Ok(c) => {
                println!(
                    "{}. {:?} ({} terminal {})",
                    candidates.len() + 1,
                    source,
                    c.item["agent"],
                    c.item["terminal"]
                );
                for repo in &c.repos {
                    println!("   Destination {} ({})", repo["path"], repo["id"]);
                }
                candidates.push(c);
            }
            Err(e) => eprintln!("Skipping {source:?}: {e}"),
        }
    }
    ensure!(!candidates.is_empty(), "no eligible workspaces; open a separate workspace with one live Claude or Codex terminal and register its clone on the destination");
    let indices = choose(
        "Select workspace numbers, separated by commas:",
        candidates.len(),
        false,
    )?;
    let mut selected = Vec::new();
    for i in indices {
        let c = &candidates[i];
        let mut item = c.item.clone();
        let index = if c.repos.len() == 1 {
            0
        } else {
            println!("Matching repositories for {}", item["source"]);
            for (j, repo) in c.repos.iter().enumerate() {
                println!("  {}. {} ({})", j + 1, repo["path"], repo["id"]);
            }
            let choice = choose("Select one destination repository:", c.repos.len(), false)?;
            ensure!(choice.len() == 1, "select one destination repository");
            choice[0]
        };
        item["remote_repo_id"] = c.repos[index]["id"].clone();
        item["remote_repo_path"] = c.repos[index]["path"].clone();
        let root = Path::new(string(&item, "source")?);
        let available = untracked_selection(&item, root)?.1;
        if !available.is_empty() {
            println!("Untracked files in {} (all unchecked)", item["source"]);
            for (j, name) in available.iter().enumerate() {
                println!("  {}. {name:?}", j + 1);
            }
            let chosen = choose(
                "Include numbers, or press Enter for none:",
                available.len(),
                true,
            )?;
            item["include_untracked"] =
                json!(chosen.iter().map(|&j| &available[j]).collect::<Vec<_>>());
        }
        selected.push(item);
    }
    config["workspaces"] = json!(selected);
    validate_config(config)?;
    let dest = std::path::absolute(config_path)?;
    // The generated config could otherwise create or change a file after its own preview.
    let parent = dest.parent().context("expected a config filename")?;
    let mut existing = parent;
    while !existing.exists() {
        existing = existing.parent().context("missing output directory")?;
    }
    let missing = parent.strip_prefix(existing)?;
    ensure!(!missing.components().any(|c| matches!(c, Component::ParentDir)), "create the output parent directory or use a config path without unresolved '..' components");
    let physical_parent = existing.canonicalize()?.join(missing);
    for item in list(&config, "workspaces")? {
        ensure!(
            !physical_parent.starts_with(string(item, "source")?),
            "save the configuration outside selected worktrees"
        );
    }
    preview(&config)
        .context("preview failed; resolve the reported prerequisite and run the picker again")?;
    fs::create_dir_all(parent)?;
    save(&dest, &config)?;
    println!("Preview passed. Saved configuration to {dest:?}.");
    Ok(config.clone())
}
