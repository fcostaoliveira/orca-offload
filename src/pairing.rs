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
        "Paired job {job} acknowledgement mismatch; it may have started"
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

fn check(name: &str, status: &str, code: &str, detail: &str, next: &str) -> Value {
    json!({"check":name, "status":status, "code":code, "detail":detail, "next_step":next})
}

// Orca keeps running the plugin it loaded until it is loaded and approved
// again, so updating the destination's files or helper is not enough.
fn reload_step(c: &Value) -> String {
    let dir = clean(c["orca_receiver"].as_str().unwrap_or("RECEIVER_DIRECTORY"));
    format!("On the destination, install this build's receiver files in {dir}. Then run `orca plugin dev load {dir}` there, review the access and fingerprint it reports, and approve them with `orca plugin dev load {dir} --approve FINGERPRINT`. Orca keeps running the previously loaded receiver until then. See PAIRING.md.")
}

const FREE_QUOTA_STEP: &str = "On the destination, check that no transfer is running, then remove obsolete failed or uncertain job and upload directories under ~/.orca-offload/paired (see Transfer and recovery in PAIRING.md) and retry.";

fn mib(bytes: u64) -> String {
    format!("{:.1} MiB", bytes as f64 / (1 << 20) as f64)
}

const STATUS_ATTEMPTS: u32 = 4;

// Ask the running receiver what it is and how much quota is left. `size` is the
// upload to plan for; without it the receiver assumes its readiness default.
fn receiver_status(c: &Value, size: Option<u64>) -> Result<Value> {
    let mut request = json!({"op":"status"});
    if let Some(size) = size {
        request["size"] = json!(size);
    }
    // Read-only, so a request lost in transit is repeated. Otherwise one relay
    // hiccup would read as a receiver that lacks this operation.
    let mut attempt = 1;
    loop {
        match rpc(c, request.clone()) {
            Ok(status) => return Ok(status),
            Err(error) if attempt == STATUS_ATTEMPTS => return Err(error),
            Err(_) => std::thread::sleep(Duration::from_millis(250 << attempt)),
        }
        attempt += 1;
    }
}

// The receiver computes both figures from its own reservation rules. They are
// compared here rather than subtracted: free is already clamped at zero.
fn quota_figures(status: &Value) -> Option<(u64, u64)> {
    Some((status["free"].as_u64()?, status["required"].as_u64()?))
}

fn plugin_check(c: &Value, status: &Value) -> Value {
    let expected = setup::receiver_digest();
    if status["sources"] == expected {
        return check(
            "receiver_plugin",
            "pass",
            "ok",
            "The receiver running in the destination's Orca matches this build.",
            "",
        );
    }
    let short = |text: &str| clean(&text.chars().take(12).collect::<String>());
    let detail = match status["sources"].as_str() {
        Some(running) => format!(
            "The receiver running in the destination's Orca ({}) differs from this build ({}).",
            short(running),
            short(&expected)
        ),
        None => "The receiver running in the destination's Orca could not identify its own files."
            .to_owned(),
    };
    check(
        "receiver_plugin",
        "fail",
        "plugin_stale",
        &detail,
        &reload_step(c),
    )
}

fn quota_check(c: &Value, status: &Value) -> Value {
    let Some((free, required)) = quota_figures(status) else {
        return check(
            "receiver_quota",
            "fail",
            "quota_unknown",
            "The running receiver did not report its free quota.",
            &reload_step(c),
        );
    };
    let planned = status["size"].as_u64().map_or(String::new(), |size| {
        format!(
            " (one running job's reservation plus a {} upload)",
            mib(size)
        )
    });
    let detail = format!(
        "Receiver quota has {} free; readiness needs {}{planned}.",
        mib(free),
        mib(required)
    );
    if free >= required {
        check("receiver_quota", "pass", "ok", &detail, "")
    } else {
        check(
            "receiver_quota",
            "fail",
            "quota_low",
            &detail,
            FREE_QUOTA_STEP,
        )
    }
}

/// Called while the source terminal is still open: the upload reserves receiver
/// quota only after the close, when a rejection would strand the handoff.
/// `bytes` is the size of the snapshot to upload, when it is already known.
pub fn require_capacity(c: &Value, bytes: Option<u64>) -> Result<()> {
    let status = receiver_status(c, bytes).with_context(|| {
        format!(
            "Could not confirm the paired receiver's free quota; the source terminal was left open. If the destination is reachable, its running receiver predates this build. {}",
            reload_step(c)
        )
    })?;
    let Some((free, required)) = quota_figures(&status) else {
        bail!(
            "The paired receiver did not report its free quota; the source terminal was left open. {}",
            reload_step(c)
        );
    };
    ensure!(
        free >= required,
        "The paired receiver has {} of quota free but this handoff needs {}; the source terminal was left open and nothing was transferred. {FREE_QUOTA_STEP}",
        mib(free),
        mib(required)
    );
    Ok(())
}

pub fn report(c: &Value) -> Result<Value> {
    validate(c)?;
    let mut checks = doctor::local_checks();
    // An old receiver has no status operation. Whether this failure is that or a
    // lost connection is decided by the helper request below, which every
    // receiver version answers.
    let status = receiver_status(c, None);
    let mut receiver = match &status {
        Ok(status) => vec![plugin_check(c, status), quota_check(c, status)],
        Err(error) => vec![
            check(
                "receiver_plugin",
                "fail",
                "plugin_stale",
                &format!(
                    "The receiver running in the destination's Orca predates this build: it did not answer a status request ({}).",
                    clean(&format!("{error:#}"))
                ),
                &reload_step(c),
            ),
            check(
                "receiver_quota",
                "skipped",
                "receiver_required",
                "Needs a receiver that reports its quota.",
                "Resolve the receiver_plugin check and retry.",
            ),
        ],
    };
    let healthy = receiver.iter().all(|c| c["status"] == "pass");
    match remote(c, &["_paired-doctor"], None) {
        Ok(reply) => {
            let destination: Value = serde_json::from_slice(&reply)?;
            let same_revision = destination["revision"] == setup::revision();
            checks.push(json!({"check":"paired_helper_revision", "status":if same_revision {"pass"} else {"fail"},
                "detail":if same_revision {"Destination helper matches this build."} else {"Destination helper differs from this build."},
                "next_step":if same_revision {""} else {"Build and install the same revision on both hosts, then retry."}}));
            checks.append(&mut receiver);
            checks.extend(list(&destination, "checks")?.iter().cloned());
        }
        // The receiver answered and already explains why a job cannot run, for
        // example an exhausted quota. Report that instead of only this error.
        Err(error) if status.is_ok() && !healthy => {
            checks.append(&mut receiver);
            checks.push(check(
                "paired_helper_revision",
                "skipped",
                "receiver_required",
                &format!(
                    "The destination helper could not be run: {}",
                    clean(&format!("{error:#}"))
                ),
                "Resolve the receiver checks and retry.",
            ));
        }
        Err(error) => return Err(error),
    }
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
