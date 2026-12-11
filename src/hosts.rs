use crate::{clean, doctor::ssh_check, id, list, lock, orca, save, state, string};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Map, Value};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
};

const MISSING: &str = "My host is missing";
const PHONE_HELP: &str = "A host paired only with your phone is absent from this computer's list. For pairing without SSH, add it to this source's Remote Orca Servers, load the destination receiver, then run orca-offload pair ENVIRONMENT_ID ABS_RECEIVER_DIRECTORY. For SSH, enter its alias or user@host below; pairing codes and Relay addresses are not SSH targets.";

fn read_mappings(file: &Path) -> Result<Map<String, Value>> {
    match fs::read(file) {
        Ok(bytes) => Ok(serde_json::from_slice(&bytes).context("invalid hosts.json")?),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(Map::new()),
        Err(e) => Err(e.into()),
    }
}

// `verified` records whether the SSH check passed when this target was saved.
// Only such a target may be chosen without asking again: a mistyped target that
// later happens to resolve to another reachable host must not become the
// destination unseen. Returns false when nothing was written, which happens
// when an unverified target would have replaced a verified one.
fn remember(key: &str, name: &str, target: &str, verified: bool) -> Result<bool> {
    ensure!(
        !name.trim().is_empty() && name.len() <= 512 && clean(name) == name,
        "invalid host name"
    );
    let dir = state()?;
    fs::create_dir_all(&dir)?;
    let _guard = lock(&dir.join("hosts.lock"))?;
    let file = dir.join("hosts.json");
    let mut mappings = read_mappings(&file)?;
    if !verified && mappings.get(key).is_some_and(|m| m["verified"] == true) {
        return Ok(false);
    }
    mappings.insert(
        key.to_owned(),
        json!({"name": name, "ssh_host": target, "verified": verified}),
    );
    save(&file, &Value::Object(mappings))?;
    Ok(true)
}

fn known_hosts() -> Result<Vec<Value>> {
    let result = orca(&["host", "list"])?;
    let mut rows = Vec::new();
    let mut seen = HashSet::new();
    for host in list(&result, "hosts")? {
        let kind = string(host, "kind")?;
        if !matches!(kind, "ssh" | "environment") {
            continue;
        }
        let id = string(host, "id")?;
        ensure!(
            !id.is_empty() && id.len() <= 512 && clean(id) == id,
            "invalid Orca host ID"
        );
        let key = format!("{kind}:{id}");
        ensure!(seen.insert(key.clone()), "duplicate Orca host ID: {key}");
        rows.push(json!({"id": key, "kind": kind, "name": clean(string(host, "name")?)}));
    }
    Ok(rows)
}

// Only suggest explicit, literal Host entries. Wildcards, Match blocks, and
// includes remain usable by entering an alias. OpenSSH resolves the real
// connection settings when the user checks or selects the destination.
fn literal_aliases() -> HashSet<String> {
    let Some(home) = std::env::var_os("HOME") else {
        return HashSet::new();
    };
    let Ok(config) = fs::read_to_string(PathBuf::from(home).join(".ssh/config")) else {
        return HashSet::new();
    };
    let mut aliases = HashSet::new();
    for line in config.lines() {
        let mut fields = line
            .split('#')
            .next()
            .unwrap_or("")
            .split_ascii_whitespace();
        if !fields
            .next()
            .is_some_and(|word| word.eq_ignore_ascii_case("host"))
        {
            continue;
        }
        let names: Vec<_> = fields.collect();
        if names.iter().any(|name| name.starts_with('!')) {
            continue;
        }
        for name in names {
            if name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
                && crate::doctor::valid_target(name)
            {
                aliases.insert(name.to_string());
            }
        }
    }
    aliases
}

fn catalog() -> Result<Value> {
    let mappings = read_mappings(&state()?.join("hosts.json"))?;
    let (mut rows, warning) = match known_hosts() {
        Ok(hosts) => (hosts, None),
        Err(e) => (
            Vec::new(),
            Some(format!(
                "Could not read Orca hosts. Check 'orca host list --json' on the source host. {}",
                clean(&format!("{e:#}"))
            )),
        ),
    };
    // A stale Orca pairing must not reappear as a currently discovered host.
    // Only explicit phone entries have a lifetime independent of Orca's registry.
    for (key, mapping) in &mappings {
        if key.starts_with("phone:") {
            rows.push(json!({"id":key, "kind":"phone", "name":clean(string(mapping, "name")?)}));
        }
    }
    let aliases = literal_aliases();
    let mut name_counts = HashMap::new();
    for row in &rows {
        *name_counts
            .entry(string(row, "name")?.to_owned())
            .or_insert(0) += 1;
    }
    for row in &mut rows {
        let name = string(row, "name")?.to_owned();
        let target = if let Some(mapping) = mappings.get(string(row, "id")?) {
            let target = string(mapping, "ssh_host")?.to_owned();
            row["ssh_host"] = json!(target);
            // Entries saved before this flag existed are treated as unverified.
            row["verified"] = json!(mapping["verified"] == true);
            Some(target)
        } else if row["kind"] == "ssh"
            && name_counts.get(&name) == Some(&1)
            && aliases.contains(&name)
        {
            row["suggested_ssh_host"] = json!(name);
            Some(name)
        } else {
            None
        };
        if let Some(target) = target {
            row["ssh"] = match ssh_check(&target) {
                Ok(check) => check,
                Err(e) => {
                    json!({"status":"fail","code":"check_failed","detail":clean(&format!("{e:#}")),"next_step":"Check OpenSSH on the source host and retry."})
                }
            };
        } else {
            row["ssh"] = json!({"status":"fail","code":"missing_mapping","detail":"No source-host SSH account mapped.","next_step":"Select this host and enter its OpenSSH alias or user@host."});
        }
    }
    Ok(json!({"hosts":rows, "discovery_warning":warning, "missing_host":PHONE_HELP}))
}

fn show(inventory: &Value) -> Result<()> {
    if let Some(warning) = inventory["discovery_warning"].as_str() {
        eprintln!("{warning}");
    }
    for (i, h) in list(inventory, "hosts")?.iter().enumerate() {
        let check = &h["ssh"];
        eprintln!(
            "{}. {} [{}] {}\n   {}",
            i + 1,
            string(h, "name")?,
            string(h, "id")?,
            clean(h["ssh_host"].as_str().unwrap_or("")),
            clean(string(check, "detail")?)
        );
        if h["ssh_host"].is_string() && h["verified"] != true {
            eprintln!(
                "   This SSH target was saved without a passing check. Select to confirm it belongs to this host."
            );
        }
        if let Some(alias) = h["suggested_ssh_host"].as_str() {
            eprintln!(
                "   Matching SSH alias: {alias}. Select to confirm it belongs to this Orca host."
            );
        }
        if h["kind"] == "environment" {
            eprintln!("   To use this Orca pairing without SSH, cancel this picker and run `orca-offload pair ENVIRONMENT_ID ABS_RECEIVER_DIRECTORY` (see PAIRING.md).");
        }
        if check["status"] != "pass" {
            eprintln!("   {}", clean(string(check, "next_step")?));
        }
    }
    eprintln!("m. {MISSING}\n   {PHONE_HELP}");
    Ok(())
}

fn prompt(question: &str) -> Result<String> {
    eprint!("{question} ");
    io::stderr().flush()?;
    let mut answer = String::new();
    if io::stdin().read_line(&mut answer)? == 0 {
        return Err(crate::Cancelled.into());
    }
    Ok(answer.trim().to_string())
}

fn manual_name() -> Result<String> {
    let name = prompt("Name shown on your phone:")?;
    if name.is_empty() {
        return Err(crate::Cancelled.into());
    }
    Ok(name)
}

// What to do with a target whose SSH check did not pass.
#[derive(PartialEq)]
enum Unverified {
    // Scripted `hosts map`: leave hosts.json as it was.
    Discard,
    // Keep the entry (a phone-only host exists nowhere else) for a later retry
    // in the picker, which asks before using it.
    Keep,
}

// Returns the check and whether hosts.json now holds this target.
fn map_checked(key: &str, name: &str, target: &str, failed: Unverified) -> Result<(Value, bool)> {
    let check = ssh_check(target)?;
    ensure!(
        check["code"] != "invalid_target",
        "{}",
        clean(string(&check, "next_step")?)
    );
    let verified = check["status"] == "pass";
    let saved = if verified || failed == Unverified::Keep {
        remember(key, name, target, verified)?
    } else {
        false
    };
    Ok((check, saved))
}

pub fn pick() -> Result<String> {
    loop {
        let inventory = catalog()?;
        show(&inventory)?;
        let choice = prompt("Choose a destination number, m for a missing host, or q to cancel:")?;
        if choice.eq_ignore_ascii_case("q") {
            return Err(crate::Cancelled.into());
        }
        let (key, name, previous) = if choice.eq_ignore_ascii_case("m") {
            (format!("phone:{}", id()), manual_name()?, None)
        } else {
            let row = choice
                .parse::<usize>()
                .ok()
                .and_then(|i| i.checked_sub(1))
                .and_then(|i| inventory["hosts"].get(i));
            let Some(row) = row else {
                eprintln!("Choose a number from the list.");
                continue;
            };
            // A target saved without a passing check is confirmed below first.
            if row["ssh"]["status"] == "pass" && row["verified"] == true {
                if let Some(target) = row["ssh_host"].as_str() {
                    return Ok(target.to_owned());
                }
            }
            (
                string(row, "id")?.to_owned(),
                string(row, "name")?.to_owned(),
                row["ssh_host"]
                    .as_str()
                    .or(row["suggested_ssh_host"].as_str()),
            )
        };
        let question = match previous {
            Some(target) => {
                format!("Confirm SSH target for {name} (Enter uses {target}, or type another):")
            }
            None => format!("SSH alias or user@host for {name}:"),
        };
        let answer = prompt(&question)?;
        let target = if answer.is_empty() {
            previous.unwrap_or("")
        } else {
            &answer
        };
        if target.is_empty() {
            continue;
        }
        match map_checked(&key, &name, target, Unverified::Keep) {
            Ok((check, _)) if check["status"] == "pass" => return Ok(target.to_owned()),
            Ok((check, saved)) => eprintln!(
                "{} {}{}",
                clean(string(&check, "detail")?),
                clean(string(&check, "next_step")?),
                if saved {
                    " Saved as unverified; selecting it asks you to confirm the target."
                } else {
                    ""
                }
            ),
            Err(e) => eprintln!("{}", clean(&format!("{e:#}"))),
        }
    }
}

pub fn dispatch(args: &[String]) -> Result<()> {
    match args.iter().map(String::as_str).collect::<Vec<_>>().as_slice() {
        [] => { show(&catalog()?)?; eprintln!("Run orca-offload hosts pick to choose a host."); }
        ["--json"] => println!("{}", serde_json::to_string_pretty(&catalog()?)?),
        // stdout carries the chosen target, so a cancel must not look like success.
        ["pick"] => match pick() {
            Ok(target) => println!("{target}"),
            Err(e) if e.downcast_ref::<crate::Cancelled>().is_some() => {
                eprintln!("{e}");
                std::process::exit(130);
            }
            Err(e) => return Err(e),
        },
        ["map", key, target] => {
            let rows = known_hosts()?;
            let host = rows.iter().find(|h| h["id"] == *key).context("unknown host; use the full kind:id from hosts, or use hosts add for a phone-only host")?;
            let (check, _) = map_checked(key, string(host, "name")?, target, Unverified::Discard)?;
            println!("{}", serde_json::to_string_pretty(&check)?);
            ensure!(check["status"] == "pass", "SSH check failed; the mapping was not saved. Follow the displayed next step and retry.");
        }
        ["add", name, target] => {
            let key = format!("phone:{}", id());
            let (check, saved) = map_checked(&key, name, target, Unverified::Keep)?;
            println!("{}", json!({"id":key, "ssh":check, "saved":saved, "verified":check["status"] == "pass"}));
            ensure!(check["status"] == "pass", "SSH check failed; this host was saved with an unverified SSH target. Retry it with hosts pick, which asks you to confirm the target before using it.");
        }
        _ => bail!("usage: orca-offload hosts [--json | pick | map KIND:ID SSH_TARGET | add NAME SSH_TARGET]"),
    }
    Ok(())
}
