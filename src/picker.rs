use super::*;
use std::collections::{HashMap, HashSet};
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

/// Reads comma-separated 1-based numbers. `q` or end of input cancels; invalid
/// input is explained and asked again instead of aborting the whole picker.
fn choose(prompt: &str, count: usize, allow_empty: bool, single: bool) -> Result<Vec<usize>> {
    loop {
        print!("{prompt} ");
        io::stdout().flush()?;
        let mut line = String::new();
        if io::stdin().read_line(&mut line)? == 0 {
            println!();
            return Err(crate::Cancelled.into());
        }
        let line = line.trim();
        if line.eq_ignore_ascii_case("q") || line.eq_ignore_ascii_case("quit") {
            return Err(crate::Cancelled.into());
        }
        match parse_choice(line, count, allow_empty, single) {
            Ok(indices) => return Ok(indices),
            Err(problem) => eprintln!("{problem}"),
        }
    }
}

fn parse_choice(
    line: &str,
    count: usize,
    allow_empty: bool,
    single: bool,
) -> std::result::Result<Vec<usize>, String> {
    let mut indices = Vec::new();
    if !line.is_empty() {
        for field in line.split(',') {
            let field = field.trim();
            let number = field
                .parse::<usize>()
                .map_err(|_| format!("{field:?} is not a number. Enter numbers from 1 to {count} separated by commas, or q to cancel."))?;
            if !(1..=count).contains(&number) {
                return Err(format!(
                    "{number} is not listed. Choose from 1 to {count}, or q to cancel."
                ));
            }
            if indices.contains(&(number - 1)) {
                return Err(format!("{number} was entered twice."));
            }
            indices.push(number - 1);
        }
    }
    if !allow_empty && indices.is_empty() {
        return Err("Choose at least one number, or q to cancel.".to_owned());
    }
    if single && indices.len() > 1 {
        return Err("Choose exactly one number, or q to cancel.".to_owned());
    }
    Ok(indices)
}

/// A workspace without a live agent terminal: the common, non-actionable skip
/// that the picker summarizes as a count instead of listing.
#[derive(Debug)]
struct NoAgentTerminal;

impl std::fmt::Display for NoAgentTerminal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "no live {} terminal", crate::agents::NAMES)
    }
}

impl std::error::Error for NoAgentTerminal {}

#[derive(Clone)]
struct Candidate {
    item: Value,
    repos: Vec<Value>,
}

fn candidate(source: &Path, repos: &[Value], terminals: &[Value]) -> Result<Candidate> {
    let mut item = json!({"source": source, "include_untracked":[]});
    let agents: Vec<_> = terminals
        .iter()
        .filter(|t| !t["agentIdentity"].is_null())
        .collect();
    let terminal = match agents.as_slice() {
        [] => return Err(NoAgentTerminal.into()),
        [terminal] => terminal,
        _ => bail!(
            "has {} agent terminals; choose a workspace with a single agent to transfer",
            agents.len()
        ),
    };
    item["terminal"] = json!(string(terminal, "handle")?);
    item["agent"] = terminal["agentIdentity"].clone();
    source_agent(&item, terminals)?;
    validate_source(&item)?;
    let origin = transfer_origin(source)?;
    let matches: Vec<_> = repos
        .iter()
        .filter(|r| {
            r["origin"]
                .as_str()
                .is_some_and(|o| same_origin(o, &origin))
        })
        .cloned()
        .collect();
    // No match is offered as a clone on the destination once selected, when
    // the destination can clone this origin at all.
    if matches.is_empty() {
        if let Some(reason) = crate::clone::unclonable(&origin) {
            bail!("register a clone with the same origin on the destination ({reason})");
        }
    }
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
    select_config(&mut config, Selection::OtherWorkspaces(config_path))
}

pub(super) enum Selection<'a> {
    OtherWorkspaces(&'a Path),
    CurrentWorkspace,
}

fn select_others(control: &Path, repos: &[Value]) -> Result<Vec<Candidate>> {
    let listing = orca(&["worktree", "list", "--limit", "10000"])?;
    ensure!(
        listing["truncated"] == false
            && listing["totalCount"].as_u64() == Some(list(&listing, "worktrees")?.len() as u64),
        "Orca returned a partial workspace list"
    );
    let mut by_path: HashMap<PathBuf, Vec<Value>> = HashMap::new();
    for terminal in terminal_inventory(&["terminal", "list", "--limit", "10000"])? {
        if terminal["executionHostId"] == "local" && !terminal["agentIdentity"].is_null() {
            if let Ok(path) = Path::new(string(&terminal, "worktreePath")?).canonicalize() {
                by_path.entry(path).or_default().push(terminal);
            }
        }
    }
    let mut seen = HashSet::from([control.to_owned()]);
    let mut candidates = Vec::new();
    let mut without_agent = 0usize;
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
        match candidate(
            &source,
            repos,
            by_path.get(&source).map(Vec::as_slice).unwrap_or_default(),
        ) {
            Ok(c) => {
                println!(
                    "{}. {:?} ({} terminal {})",
                    candidates.len() + 1,
                    source,
                    c.item["agent"],
                    c.item["terminal"]
                );
                for repo in &c.repos {
                    println!(
                        "   Destination {:?} ({:?})",
                        string(repo, "path")?,
                        string(repo, "id")?
                    );
                }
                if c.repos.is_empty() {
                    println!(
                        "   Destination: no clone yet; selecting this offers to clone it there"
                    );
                }
                candidates.push(c);
            }
            Err(e) if e.downcast_ref::<NoAgentTerminal>().is_some() => without_agent += 1,
            Err(e) => eprintln!("Skipping {source:?}: {}", clean(&e.to_string())),
        }
    }
    if without_agent > 0 {
        eprintln!(
            "Not listed: {without_agent} workspace{} without a live {} terminal.",
            if without_agent == 1 { "" } else { "s" },
            crate::agents::NAMES
        );
    }
    ensure!(!candidates.is_empty(), "no eligible workspaces; open a separate workspace with one live {} terminal and register its clone on the destination", crate::agents::NAMES);
    let indices = choose(
        "Select workspace numbers separated by commas, or q to cancel:",
        candidates.len(),
        false,
        false,
    )?;
    Ok(indices.into_iter().map(|i| candidates[i].clone()).collect())
}

pub(super) fn select_config(config: &mut Value, selection: Selection<'_>) -> Result<Value> {
    let current = orca(&["worktree", "current"])?;
    ensure!(
        current["worktree"]["hostId"]
            .as_str()
            .is_none_or(|id| id == "local"),
        "open a local Orca workspace to offload it"
    );
    let control = Path::new(string(&current["worktree"], "path")?).canonicalize()?;
    let repos: Vec<Value> = serde_json::from_slice(&remote(config, &["_repos"], None).context(
        "check the destination helper path and install the matching revision on both hosts",
    )?)?;
    let (candidates, terminals) = match selection {
        Selection::OtherWorkspaces(_) => (select_others(&control, &repos)?, None),
        Selection::CurrentWorkspace => {
            let terminals = source_terminals(&json!({"source":control}))?;
            let candidate = candidate(&control, &repos, &terminals).with_context(|| {
                format!("Cannot offload current workspace {}", control.display())
            })?;
            println!(
                "Current workspace {:?}, {} terminal {}",
                control, candidate.item["agent"], candidate.item["terminal"]
            );
            (vec![candidate], Some(terminals))
        }
    };
    let mut selected = Vec::new();
    // Workspaces of one origin share the clone made for the first of them.
    let mut cloned: Vec<Value> = Vec::new();
    for c in candidates {
        let mut item = c.item.clone();
        let repos = if c.repos.is_empty() {
            let source = Path::new(string(&item, "source")?);
            let origin = transfer_origin(source)?;
            let earlier = cloned.iter().find(|repo| {
                repo["origin"]
                    .as_str()
                    .is_some_and(|o| same_origin(o, &origin))
            });
            match earlier {
                Some(repo) => vec![repo.clone()],
                None => {
                    let repo = crate::clone::offer(config, source)?;
                    cloned.push(repo.clone());
                    vec![repo]
                }
            }
        } else {
            c.repos
        };
        let index = if repos.len() == 1 {
            0
        } else {
            println!("Matching repositories for {}", item["source"]);
            for (j, repo) in repos.iter().enumerate() {
                println!(
                    "  {}. {:?} ({:?})",
                    j + 1,
                    string(repo, "path")?,
                    string(repo, "id")?
                );
            }
            choose(
                "Select one destination repository, or q to cancel:",
                repos.len(),
                false,
                true,
            )?[0]
        };
        item["remote_repo_id"] = repos[index]["id"].clone();
        item["remote_repo_path"] = repos[index]["path"].clone();
        let root = Path::new(string(&item, "source")?);
        let available = untracked_selection(&item, root)?.1;
        if !available.is_empty() {
            println!("Untracked files in {} (all unchecked)", item["source"]);
            for (j, name) in available.iter().enumerate() {
                println!("  {}. {name:?}", j + 1);
            }
            let chosen = choose(
                "Include numbers, press Enter for none, or q to cancel:",
                available.len(),
                true,
                false,
            )?;
            item["include_untracked"] =
                json!(chosen.iter().map(|&j| &available[j]).collect::<Vec<_>>());
        }
        selected.push(item);
    }
    config["workspaces"] = json!(selected);
    validate_config(config)?;
    if let Selection::OtherWorkspaces(config_path) = selection {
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
        for item in list(config, "workspaces")? {
            ensure!(
                !physical_parent.starts_with(string(item, "source")?),
                "save the configuration outside selected worktrees"
            );
        }
        preview(config, None).context(
            "preview failed; resolve the reported prerequisite and run the picker again",
        )?;
        fs::create_dir_all(parent)?;
        save(&dest, config)?;
        println!("Preview passed. Saved configuration to {dest:?}.");
    } else {
        // Pass the inventory this picker already read, so Preview does not ask
        // Orca for the same terminals seconds later.
        preview(config, terminals.as_deref())?;
    }
    Ok(config.clone())
}
