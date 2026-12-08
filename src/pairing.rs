//! Offload over Orca's saved, authenticated server connection. Pairing secrets
//! stay in Orca; batch configurations contain only a stable environment ID.
use super::*;
use std::io::{Seek, SeekFrom};

const CHUNK: usize = 32 * 1024;

pub fn validate(c: &Value) -> Result<()> {
    let environment = config_string(c, "orca_environment")?;
    ensure!(
        environment != "local"
            && !environment.starts_with('-')
            && !environment.contains("://")
            && !environment.chars().any(char::is_control),
        "use a saved remote Orca environment ID, not a pairing token or local"
    );
    let receiver = config_string(c, "orca_receiver")?;
    ensure!(
        Path::new(receiver).is_absolute() && !receiver.chars().any(char::is_control),
        "orca_receiver must be the absolute development receiver directory on the destination"
    );
    for key in ["ssh_host", "remote_binary", "remote_script"] {
        ensure!(
            c.get(key).is_none(),
            "paired configuration cannot contain {key}; no SSH fallback is allowed"
        );
    }
    Ok(())
}

// Match locally against Orca's registry before persisting a hand-written selector
// or passing it as a CLI argument. Pairing codes do not belong in configs or argv.
pub(super) fn validate_saved_host(c: &Value) -> Result<()> {
    validate(c)?;
    let hosts = orca(&["host", "list"])?;
    ensure!(
        list(&hosts, "hosts")?
            .iter()
            .any(|h| h["kind"] == "environment" && h["id"] == c["orca_environment"]),
        "choose a saved Orca environment ID from `orca host list --json`"
    );
    Ok(())
}

fn rpc(c: &Value, mut request: Value) -> Result<Value> {
    validate(c)?;
    request["protocol"] = json!(1);
    let data = serde_json::to_string(&request)?;
    let response = orca(&[
        "plugin", "dev", "request", string(c, "orca_receiver")?, "offload.rpc",
        "--data", &data, "--timeout-ms", "10000", "--environment", string(c, "orca_environment")?,
    ]).context("Paired receiver request failed. Pair the destination on this source and load its approved receiver development plugin; no SSH fallback was attempted")?;
    ensure!(
        response["name"] == "offload.rpc",
        "unexpected paired receiver response"
    );
    ensure!(
        response["result"].is_object(),
        "missing paired receiver response"
    );
    Ok(response["result"].clone())
}

pub fn remote(c: &Value, args: &[&str], input: Option<File>) -> Result<Vec<u8>> {
    validate_saved_host(c)?;
    let job = id();
    let mut upload = None;
    if let Some(mut file) = input {
        let length = file.metadata()?.len();
        ensure!(length <= MAX_UPLOAD_BYTES, "paired upload exceeds 512 MiB");
        file.seek(SeekFrom::Start(0))?;
        let checksum = hash(&mut file)?;
        file.seek(SeekFrom::Start(0))?;
        let uid = id();
        ensure!(
            rpc(
                c,
                json!({"op":"begin","id":uid,"size":length,"sha256":checksum})
            )?["accepted"]
                == true,
            "paired receiver did not accept upload"
        );
        let mut offset = 0u64;
        let mut buffer = vec![0u8; CHUNK];
        loop {
            let count = file.read(&mut buffer)?;
            if count == 0 {
                break;
            }
            let mut hex = String::with_capacity(count * 2);
            use std::fmt::Write;
            for byte in &buffer[..count] {
                write!(&mut hex, "{byte:02x}")?;
            }
            let response = rpc(c, json!({"op":"chunk","id":uid,"offset":offset,"hex":hex}))?;
            offset += count as u64;
            ensure!(
                response["offset"].as_u64() == Some(offset),
                "paired upload acknowledgement mismatch"
            );
        }
        ensure!(offset == length, "input changed during upload");
        ensure!(
            rpc(c, json!({"op":"seal","id":uid}))?["sha256"] == checksum,
            "paired upload checksum acknowledgement mismatch"
        );
        upload = Some(uid);
    }
    let response = rpc(c, json!({"op":"run","id":job,"args":args,"upload":upload}))
        .with_context(|| format!("Paired job {job} may have started; inspect ~/.orca-offload/paired/jobs/{job} on the destination before retrying"))?;
    ensure!(
        response["job"] == job,
        "paired job acknowledgement mismatch"
    );
    let timeout = if args.first() == Some(&"_receive") {
        1830
    } else {
        120
    };
    let deadline = Instant::now() + Duration::from_secs(timeout);
    loop {
        let response = rpc(c, json!({"op":"poll","id":job}))
            .with_context(|| format!("Paired job {job} may still be running; inspect its destination receipt before retrying"))?;
        if response["done"] == true {
            ensure!(
                response["ok"] == true,
                "Paired job {job} failed: {}",
                response["error"]
            );
            let stdout = string(&response, "stdout")?.as_bytes().to_vec();
            // Losing cleanup acknowledgement must not turn a successful receive
            // into a failed handoff. The durable receiver receipt remains.
            if let Err(error) = rpc(c, json!({"op":"release","id":job})) {
                eprintln!(
                    "Paired job {job} succeeded; upload cleanup needs attention: {}",
                    clean(&error.to_string())
                );
            }
            return Ok(stdout);
        }
        ensure!(
            Instant::now() < deadline,
            "Paired job {job} completion is unknown; inspect destination state before retrying"
        );
        std::thread::sleep(Duration::from_millis(200));
    }
}

pub fn report(c: &Value) -> Result<Value> {
    validate(c)?;
    let mut checks = doctor::local_checks();
    let destination: Value = serde_json::from_slice(&remote(c, &["_paired-doctor"], None)?)?;
    let same_revision = destination["revision"] == setup::revision();
    checks.push(json!({"check":"paired_helper_revision", "status":if same_revision {"pass"} else {"fail"},
        "detail":if same_revision {"Destination helper matches this build."} else {"Destination helper differs from this build."},
        "next_step":if same_revision {""} else {"Build and install the same revision on both hosts, then retry."}}));
    checks.extend(list(&destination, "checks")?.iter().cloned());
    Ok(
        json!({"transport":"orca", "orca_environment":c["orca_environment"],
        "ready":checks.iter().all(|c|c["status"]=="pass"), "checks":checks}),
    )
}

fn saved_path() -> Result<PathBuf> {
    Ok(state()?.join("paired-destination.json"))
}

pub fn saved() -> Result<Option<Value>> {
    let p = saved_path()?;
    if !p.try_exists()? {
        return Ok(None);
    }
    let c = load(&p)?;
    validate_saved_host(&c)?;
    Ok(Some(c))
}

pub fn pair(args: &[String]) -> Result<()> {
    if args == ["--clear"] {
        let (_lock, approval) = setup::selection_lock()?;
        if approval.try_exists()? {
            fs::remove_file(approval)?;
        }
        let file = saved_path()?;
        if file.try_exists()? {
            fs::remove_file(file)?;
        }
        println!("Cleared Offload's destination preference. Orca pairing grants are unchanged.");
        return Ok(());
    }
    let [environment, receiver] = args else {
        bail!("usage: pair ENVIRONMENT ABS_RECEIVER_DIRECTORY | pair --clear");
    };
    let inventory = orca(&["host", "list"])?;
    let matches: Vec<_> = list(&inventory, "hosts")?
        .iter()
        .filter(|h| {
            h["kind"] == "environment" && (h["id"] == *environment || h["name"] == *environment)
        })
        .collect();
    ensure!(matches.len() == 1, "Choose one saved remote environment from `orca host list --json`. Pair this source with the destination in Orca first; phone-only pairings are not inherited.");
    let config = json!({"orca_environment":string(matches[0], "id")?, "orca_receiver":receiver});
    let report = report(&config)?;
    println!("{}", serde_json::to_string_pretty(&report)?);
    ensure!(
        report["ready"] == true,
        "resolve paired destination checks before selecting it"
    );
    // Invalidates any earlier Mobile selection, including an SSH selection.
    let (_lock, approval) = setup::selection_lock()?;
    if approval.try_exists()? {
        fs::remove_file(approval)?;
    }
    save(&saved_path()?, &config)?;
    println!(
        "Paired destination selected. Run Preview (orca-offload setup); no SSH key is needed."
    );
    Ok(())
}
