//! Offload over Orca's saved, authenticated server connection. Pairing secrets
//! stay in Orca; batch configurations contain only a stable environment ID.
use super::*;
use std::collections::HashMap;
use std::io::{Seek, SeekFrom};
use std::os::unix::fs::FileExt;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc;
use std::sync::{Mutex, OnceLock};

#[path = "direct.rs"]
mod direct;

const LEGACY_CHUNK: usize = 32 * 1024;
// 45 KiB becomes 60 KiB of base64, leaving room in a 64 KiB bridge envelope.
const BLOCK: usize = 45 * 1024;
const IN_FLIGHT: usize = 4;
pub const PREVIEW_BYTES: u64 = (2 * BLOCK * IN_FLIGHT) as u64;

fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut output = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for group in bytes.chunks(3) {
        let a = group[0];
        let b = group.get(1).copied().unwrap_or(0);
        let c = group.get(2).copied().unwrap_or(0);
        output.push(ALPHABET[(a >> 2) as usize] as char);
        output.push(ALPHABET[((a << 4 | b >> 4) & 63) as usize] as char);
        output.push(if group.len() > 1 {
            ALPHABET[((b << 2 | c >> 6) & 63) as usize] as char
        } else {
            '='
        });
        output.push(if group.len() > 2 {
            ALPHABET[(c & 63) as usize] as char
        } else {
            '='
        });
    }
    output
}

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

// Every `orca host list` costs a full CLI start-up. One process asks once for a
// given environment ID and remembers the answer; a check that failed is not
// remembered, so a refusal is always asked for and earned again.
fn host_list_cache() -> &'static Mutex<HashMap<String, Value>> {
    static CACHE: OnceLock<Mutex<HashMap<String, Value>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn answers_for(hosts: &Value, environment: &str) -> bool {
    list(hosts, "hosts").is_ok_and(|hosts| {
        hosts
            .iter()
            .any(|h| h["kind"] == "environment" && h["id"] == environment)
    })
}

// Remember a fetched list under `environment` only when it answers for it.
fn remember_host_list(environment: &str, hosts: &Value) {
    if answers_for(hosts, environment) {
        host_list_cache()
            .lock()
            .unwrap()
            .insert(environment.to_owned(), hosts.clone());
    }
}

fn host_list(environment: &str) -> Result<Value> {
    if let Some(hosts) = host_list_cache().lock().unwrap().get(environment) {
        return Ok(hosts.clone());
    }
    let hosts = orca(&["host", "list"])?;
    remember_host_list(environment, &hosts);
    Ok(hosts)
}

/// The name Orca shows for a saved environment, read from the same cached
/// `host list` answer that validated it, so recording it costs no extra call.
pub fn environment_name(environment: &str) -> Option<String> {
    let hosts = host_list(environment).ok()?;
    list(&hosts, "hosts")
        .ok()?
        .iter()
        .find(|h| h["kind"] == "environment" && h["id"] == environment)?
        .get("name")?
        .as_str()
        .map(clean)
}

// Match locally against Orca's registry before persisting a hand-written selector
// or passing it as a CLI argument. Pairing codes do not belong in configs or argv.
pub(super) fn validate_saved_host(c: &Value) -> Result<()> {
    validate(c)?;
    let environment = string(c, "orca_environment")?;
    let hosts = host_list(environment)?;
    let saved = list(&hosts, "hosts")?
        .iter()
        .any(|h| h["kind"] == "environment" && h["id"] == environment);
    ensure!(
        saved,
        "choose a saved Orca environment ID from `orca host list --json`"
    );
    Ok(())
}

#[derive(Debug)]
struct UnapprovedPlugin;
impl std::fmt::Display for UnapprovedPlugin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("The destination receiver needs approval before its worker can run.")
    }
}
impl std::error::Error for UnapprovedPlugin {}

#[derive(Debug)]
struct InvalidRunRequest;
impl std::fmt::Display for InvalidRunRequest {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("The receiver refused the run request before starting the job.")
    }
}
impl std::error::Error for InvalidRunRequest {}

// Keep negotiation in this process only. The first status, sealed upload or
// ordinary run acknowledgement identifies what this particular receiver speaks.
static WAIT_RECEIVER: std::sync::Mutex<Option<(String, String)>> = std::sync::Mutex::new(None);

fn can_wait(c: &Value) -> bool {
    WAIT_RECEIVER
        .lock()
        .unwrap()
        .as_ref()
        .is_some_and(|(env, dir)| {
            c["orca_environment"] == env.as_str() && c["orca_receiver"] == dir.as_str()
        })
}

fn request(c: &Value, mut request: Value) -> Result<Value> {
    validate(c)?;
    request["protocol"] = json!(1);
    let data = serde_json::to_string(&request)?;
    let response = orca_reply(&[
        "plugin",
        "dev",
        "request",
        string(c, "orca_receiver")?,
        "offload.rpc",
        "--data",
        &data,
        "--timeout-ms",
        "10000",
        "--environment",
        string(c, "orca_environment")?,
    ])?
    .map_err(|failure| {
        // Orca wraps the worker's thrown Error in a structured panel failure.
        // Match the exact rejection before admission, never stderr or a timeout.
        if request["op"] == "run"
            && failure.code == "plugin_request_failed"
            && failure.data["requestCode"] == "action_failed"
            && failure.reported_message.as_deref() == Some(
                "local.offload-receiver answered offload.rpc with action_failed: Invalid run request",
            )
        {
            anyhow::Error::new(InvalidRunRequest).context(failure.message)
        } else if matches!(
            failure.code.as_str(),
            "plugin_unapproved" | "approval_required"
        ) || failure
            .message
            .contains("is not approved and enabled, so its worker cannot run")
        {
            anyhow::Error::new(UnapprovedPlugin).context(failure.message)
        } else {
            anyhow::anyhow!(failure.message)
        }
    })?;
    ensure!(
        response["name"] == "offload.rpc",
        "unexpected paired receiver response"
    );
    ensure!(
        response["result"].is_object(),
        "missing paired receiver response"
    );
    let result = &response["result"];
    if matches!(request["op"].as_str(), Some("status" | "seal" | "run")) {
        *WAIT_RECEIVER.lock().unwrap() = (result["jobWait"] == 1).then(|| {
            (
                c["orca_environment"].as_str().unwrap().to_owned(),
                c["orca_receiver"].as_str().unwrap().to_owned(),
            )
        });
    }
    Ok(result.clone())
}

// One attempt, for requests that open a conversation with the receiver or
// must not be repeated. A failure here is most often a setup problem.
fn rpc(c: &Value, body: Value) -> Result<Value> {
    request(c, body).context("Paired receiver request failed. Pair the destination on this source and load its approved receiver development plugin; no SSH fallback was attempted")
}

const ATTEMPTS: u32 = 4;

// The receiver's answer when an upload no longer exists, which after `begin`
// means it sat idle past the expiry. Asking again cannot bring it back.
const UPLOAD_GONE: &str = "start the transfer again";

/// A job the destination helper ran and failed. The job's directory on the
/// receiver, with the only other copy of this error and its upload, is kept
/// until `release_reported` is called.
#[derive(Debug)]
pub struct FailedJob {
    destination: Value,
    job: String,
    message: String,
}

impl std::fmt::Display for FailedJob {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for FailedJob {}

/// Call only after `error` has been recorded where it outlasts this process
/// (the batch's state.json, or the terminal for a direct command). A failed
/// job would otherwise keep its upload reserved on the receiver; releasing it
/// earlier would lose the error if this process died in between.
pub fn release_reported(error: &anyhow::Error) {
    let Some(failed) = error
        .chain()
        .find_map(|cause| cause.downcast_ref::<FailedJob>())
    else {
        return;
    };
    cleanup(
        rpc_idempotent(
            &failed.destination,
            json!({"op":"release","id":failed.job,"failed":true}),
        ),
        "The failed job's state",
    );
}

// begin, chunk, seal, poll, release and discard have the same effect however
// often the receiver sees them. A transfer makes thousands of these requests,
// each a separate Orca CLI call, usually after the source terminal is closed,
// so one that fails in transit is repeated before the handoff is given up.
// `run` is never sent through here: its outcome may be unknown.
fn permanent_refusal(op: &str, message: &str) -> bool {
    // Protocol 1 exposes receiver errors as text through the CLI. Match only
    // known receiver diagnostics; a relay or process error can be transient.
    message.contains(UPLOAD_GONE)
        || message.contains(&format!("Invalid {op} request"))
        || [
            "Invalid upload",
            "Invalid request ID",
            "Invalid pull endpoint or attempt",
            "Different direct pull owns the upload",
            "Direct pull owns upload",
            "Invalid status upload size",
            "Invalid base64 chunk",
            "Conflicting repeated chunk",
            "Cannot mix chunk formats",
            "Out-of-order upload chunk",
            "Upload exceeds declared size",
            "Upload ID collision",
            "Upload checksum mismatch",
            "Upload has missing chunks",
            "Upload was already released",
            "Upload is not a regular file",
            "Unsupported pairing protocol",
            "Unknown receiver operation",
        ]
        .iter()
        .any(|reason| message.contains(reason))
}

fn rpc_idempotent(c: &Value, body: Value) -> Result<Value> {
    let op = body["op"].as_str().unwrap_or("request").to_owned();
    let mut attempt = 1;
    loop {
        match request(c, body.clone()) {
            Ok(value) => return Ok(value),
            Err(error) if error.is::<UnapprovedPlugin>() => return Err(error),
            Err(error) if permanent_refusal(&op, &format!("{error:#}")) => {
                return Err(error.context(format!(
                    "Paired receiver refused `{op}`. No SSH fallback was attempted"
                )))
            }
            Err(error) if attempt == ATTEMPTS => {
                return Err(error.context(format!("Paired receiver request `{op}` failed {ATTEMPTS} times in a row; the last error follows. No SSH fallback was attempted")))
            }
            Err(_) => std::thread::sleep(Duration::from_millis(250 << attempt)),
        }
        attempt += 1;
    }
}

// Cleanup the handoff does not depend on. The receiver refuses whatever is not
// safe to drop, and one that predates these requests rejects them.
fn cleanup(result: Result<Value>, what: &str) {
    if let Err(error) = result {
        eprintln!(
            "{what} was left on the paired receiver: {}",
            clean(&format!("{error:#}"))
        );
    }
}

// One attempt: a refusal is the expected answer when a job owns the upload,
// and the receiver expires an abandoned upload by itself.
fn discard(c: &Value, uid: &str, what: &str) {
    cleanup(request(c, json!({"op":"discard","id":uid})), what);
}

fn send_chunk(
    c: &Value,
    uid: &str,
    file: &File,
    offset: u64,
    size: usize,
    indexed: bool,
) -> Result<u64> {
    let mut bytes = vec![0; size];
    file.read_exact_at(&mut bytes, offset)
        .context("input changed during upload")?;
    let request = if indexed {
        json!({"op":"chunk","id":uid,"offset":offset,"base64":base64(&bytes)})
    } else {
        use std::fmt::Write;
        let mut hex = String::with_capacity(size * 2);
        for byte in bytes {
            write!(&mut hex, "{byte:02x}")?;
        }
        json!({"op":"chunk","id":uid,"offset":offset,"hex":hex})
    };
    let reply = rpc_idempotent(c, request)?;
    ensure!(
        reply["offset"].as_u64() == Some(offset + size as u64),
        "paired upload acknowledgement mismatch"
    );
    Ok(size as u64)
}

fn send_upload(
    c: &Value,
    mut file: File,
    uid: &str,
    progress: &mut progress::Recorder,
) -> Result<&'static str> {
    let length = file.metadata()?.len();
    ensure!(length <= MAX_UPLOAD_BYTES, "paired upload exceeds 512 MiB");
    file.seek(SeekFrom::Start(0))?;
    let checksum = hash(&mut file)?;
    let begin = rpc_idempotent(
        c,
        json!({"op":"begin","id":uid,"size":length,"sha256":checksum}),
    )?;
    ensure!(
        begin["accepted"] == true,
        "paired receiver did not accept upload"
    );
    let indexed = begin["base64Block"].as_u64() == Some(BLOCK as u64);
    let (chunk, workers) = if indexed {
        (BLOCK, IN_FLIGHT)
    } else {
        (LEGACY_CHUNK, 1)
    };
    let mut acknowledged = 0;
    // Both transports feed only receiver-confirmed cumulative bytes here.
    let mut confirm = |offset| {
        if offset > acknowledged {
            acknowledged = offset;
            progress.advance(acknowledged, length);
        }
    };
    let (prefix, direct_done) = if indexed
        && begin["directPull"] == 2
        && length > 0
        && env::var_os("ORCA_OFFLOAD_NO_DIRECT").as_deref() != Some(std::ffi::OsStr::new("1"))
    {
        direct::upload(c, uid, &file, length, &mut confirm)?
    } else {
        (0, false)
    };
    let next = AtomicU64::new(prefix);
    let failed = AtomicBool::new(false);
    // Join every caller before returning an error: discard must be the final RPC.
    std::thread::scope(|scope| -> Result<()> {
        let (ack, replies) = mpsc::channel();
        for _ in 0..workers.min((length - prefix).div_ceil(chunk as u64) as usize) {
            let ack = ack.clone();
            let (next, failed, file) = (&next, &failed, &file);
            std::thread::Builder::new().spawn_scoped(scope, move || {
                while !failed.load(Ordering::Acquire) {
                    let offset = next.fetch_add(chunk as u64, Ordering::Relaxed);
                    if offset >= length {
                        break;
                    }
                    let size = (length - offset).min(chunk as u64) as usize;
                    let reply = send_chunk(c, uid, file, offset, size, indexed);
                    if reply.is_err() {
                        failed.store(true, Ordering::Release);
                    }
                    if ack.send(reply).is_err() {
                        break;
                    }
                }
            })?;
        }
        drop(ack);
        let mut offset = prefix;
        for reply in replies {
            offset += reply?;
            confirm(offset);
        }
        Ok(())
    })?;
    ensure!(
        acknowledged == length && file.metadata()?.len() == length,
        "input changed during upload"
    );
    ensure!(
        rpc_idempotent(c, json!({"op":"seal","id":uid}))?["sha256"] == checksum,
        "paired upload checksum acknowledgement mismatch"
    );
    Ok(if direct_done {
        "direct TCP"
    } else if prefix > 0 {
        "direct TCP + Orca"
    } else {
        "Orca"
    })
}

pub fn probe(c: &Value, file: File) -> Result<Vec<u8>> {
    paired_job(
        c,
        &["_probe"],
        Some(file),
        &mut progress::Recorder::none(),
        true,
    )
}

/// `progress` hears each acknowledged chunk of `input`, then that the upload is
/// complete, then a sign of life on every poll of the job.
pub fn remote(
    c: &Value,
    args: &[&str],
    input: Option<File>,
    progress: &mut progress::Recorder,
) -> Result<Vec<u8>> {
    paired_job(c, args, input, progress, false)
}

fn paired_job(
    c: &Value,
    args: &[&str],
    input: Option<File>,
    progress: &mut progress::Recorder,
    require_release: bool,
) -> Result<Vec<u8>> {
    validate_saved_host(c)?;
    let job = id();
    let mut upload = None;
    let mut upload_path = None;
    if let Some(file) = input {
        let uid = id();
        match send_upload(c, file, &uid, progress) {
            Ok(path) => upload_path = Some(path),
            Err(error) => {
                // No job was submitted, so nothing can still need these bytes. Left
                // in place they would keep their full declared size reserved.
                discard(c, &uid, "An incomplete upload");
                return Err(error);
            }
        }
        progress.uploaded();
        upload = Some(uid);
    }
    let legacy_run = json!({"op":"run","id":job,"args":args,"upload":upload});
    let mut wait = can_wait(c);
    let release_inline = wait
        && !require_release
        && matches!(
            args.first(),
            Some(&("_paired-doctor" | "_repos" | "_agent-doctor" | "_base" | "_probe"))
        );
    let result = if wait {
        let mut run = legacy_run.clone();
        run["waitMs"] = json!(2500);
        if release_inline {
            run["releaseInline"] = json!(true);
        }
        match rpc(c, run) {
            Err(error) if error.is::<InvalidRunRequest>() => {
                // A reload between negotiation and run can restore the old schema.
                // Its field check precedes every job side effect. Keep the same ID.
                *WAIT_RECEIVER.lock().unwrap() = None;
                wait = false;
                rpc(c, legacy_run)
            }
            result => result,
        }
    } else {
        rpc(c, legacy_run)
    };
    let response = match result {
        Ok(response) => response,
        Err(error) => {
            // The receiver keeps an upload that a committed job names, so this
            // only removes the input of a job that was refused.
            if let Some(uid) = &upload {
                discard(c, uid, "An unused upload");
            }
            if error.is::<UnapprovedPlugin>() {
                return Err(error);
            }
            if error.is::<InvalidRunRequest>() {
                return Err(error.context(format!(
                    "The paired receiver refused job {job} before starting it"
                )));
            }
            if wait && release_inline {
                return Err(error.context(format!("Paired read-only job {job} may have started. Retry this check to obtain a fresh result.")));
            }
            return Err(error.context(format!("Paired job {job} may have started; inspect ~/.orca-offload/paired/jobs/{job} on the destination before retrying")));
        }
    };
    ensure!(
        response["job"] == job,
        "Paired job {job} acknowledgement mismatch; it may have started"
    );
    let timeout = match args.first() {
        Some(&"_receive") => 1830,
        Some(&"_clone") => crate::clone::CLONE_TIMEOUT_SECS + 30,
        _ => 120,
    };
    let deadline = Instant::now() + Duration::from_secs(timeout);
    let mut inline = response.get("result").filter(|_| wait);
    let mut poll = json!({"op":"poll","id":job});
    let long_poll = response["jobWait"] == 1;
    if long_poll {
        poll["waitMs"] = json!(4000);
    }
    loop {
        progress.tick();
        let collected_inline = inline.is_some();
        let response = match inline.take() {
            Some(result) => result.clone(),
            None => rpc_idempotent(c, poll.clone()).with_context(|| format!("Paired job {job} may still be running; inspect its destination receipt before retrying"))?,
        };
        if response["done"] == true {
            if response["ok"] != true {
                // Not released here. The receiver's copy of this error goes
                // with the job, so the caller first records the error where
                // it will survive, then calls release_reported.
                return Err(FailedJob {
                    destination: c.clone(),
                    job: job.clone(),
                    message: format!("Paired job {job} failed: {}", response["error"]),
                }
                .into());
            }
            // The receiver releases a finished job nobody collected for a day,
            // and a released job has no output left. The helper did succeed,
            // but its result is what the caller needs, so this is not success.
            if response["released"] == true && response["stdout"].is_null() {
                bail!("Paired job {job} finished on the destination, but the receiver had already released it, so its result can no longer be read. Nothing is wrong with the destination. Retry: a receive is idempotent per transfer, so it reads the result again without launching twice");
            }
            let stdout = string(&response, "stdout")?.as_bytes().to_vec();
            if collected_inline && release_inline && response["released"] == true {
                return Ok(stdout);
            }
            // Losing cleanup acknowledgement must not turn a successful receive
            // into a failed handoff. The durable receiver receipt remains.
            let release = rpc_idempotent(c, json!({"op":"release","id":job}));
            if require_release {
                let reply = release
                    .with_context(|| format!("Could not confirm cleanup of probe job {job}"))?;
                ensure!(
                    reply["released"] == true,
                    "Missing release acknowledgement for probe job {job}"
                );
                if let Some(path) = upload_path {
                    println!("Upload path: {path}");
                }
            } else if let Err(error) = release {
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
        if !long_poll {
            std::thread::sleep(Duration::from_millis(200));
        }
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

// Asks the running receiver what it is and how much quota is left. `size` is
// the upload to plan for; without it the receiver assumes its readiness default.
fn status_request(size: Option<u64>) -> Value {
    let mut request = json!({"op":"status"});
    if let Some(size) = size {
        request["size"] = json!(size);
    }
    request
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
    // Read-only, so a request lost in transit is repeated before refusing.
    let status = rpc_idempotent(c, status_request(bytes)).with_context(|| {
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

pub const OFFLINE_STEP: &str = "Wake the destination and keep it awake, check that its Orca is running and that both machines are online (for example in `tailscale status`), then retry.";

/// One cheap request before the receiver is asked anything: an unreachable
/// destination otherwise costs several retried requests and ends in an error
/// instead of a check that says what to do.
fn online_check(c: &Value) -> Result<Value> {
    let environment = string(c, "orca_environment")?;
    Ok(match crate::orca_reply(&["status", "--environment", environment])? {
        Ok(_) => check("destination_online", "pass", "ok", "The destination's Orca answered.", ""),
        Err(failure) if failure.code.starts_with("remote_") => check(
            "destination_online",
            "fail",
            "destination_offline",
            &clean(&failure.message),
            OFFLINE_STEP,
        ),
        Err(failure) => check(
            "destination_online",
            "fail",
            "destination_unreachable",
            &clean(&failure.message),
            "Check that this environment is still listed by `orca host list` and that Orca can open a terminal there, then retry.",
        ),
    })
}

pub fn report(c: &Value) -> Result<Value> {
    validate(c)?;
    let mut checks = doctor::local_checks();
    let online = online_check(c)?;
    let offline = online["status"] != "pass";
    checks.push(online);
    if offline {
        return Ok(
            json!({"transport":"orca", "orca_environment":c["orca_environment"],
            "ready":false, "checks":checks}),
        );
    }
    // An old receiver has no status operation. Whether this failure is that or a
    // lost connection is decided by the helper request below, which every
    // receiver version answers.
    // Repeated like any read-only request: one relay hiccup must not read as
    // a receiver that lacks this operation.
    let status = rpc_idempotent(c, status_request(None));
    if status.as_ref().is_err_and(|e| e.is::<UnapprovedPlugin>()) {
        return Ok(unapproved_report(c, checks));
    }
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
    match remote(
        c,
        &["_paired-doctor"],
        None,
        &mut progress::Recorder::none(),
    ) {
        Ok(reply) => {
            let destination: Value = serde_json::from_slice(&reply)?;
            let same_revision = destination["revision"] == setup::revision();
            checks.push(json!({"check":"paired_helper_revision", "status":if same_revision {"pass"} else {"fail"},
                "detail":if same_revision {"Destination helper matches this build."} else {"Destination helper differs from this build."},
                "next_step":if same_revision {""} else {"Build and install the same revision on both hosts, then retry."}}));
            checks.append(&mut receiver);
            checks.extend(list(&destination, "checks")?.iter().cloned());
        }
        Err(error) if error.is::<UnapprovedPlugin>() => return Ok(unapproved_report(c, checks)),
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

fn unapproved_report(c: &Value, mut checks: Vec<Value>) -> Value {
    let dir = executables::quote(c["orca_receiver"].as_str().unwrap_or_default());
    let environment = executables::quote(c["orca_environment"].as_str().unwrap_or_default());
    let load = format!("orca plugin dev load {dir} --environment {environment}");
    checks.push(check("receiver_plugin", "fail", "plugin_unapproved",
        "The receiver is loaded and needs approval before its worker can run.",
        &format!("Run `{load}` to review the requested access and fingerprint. If you agree, run `{load} --approve FINGERPRINT`.")));
    for name in ["receiver_quota", "paired_helper_revision"] {
        checks.push(check(
            name,
            "skipped",
            "receiver_required",
            "Requires the approved receiver.",
            "Resolve the receiver_plugin check and retry.",
        ));
    }
    json!({"transport":"orca", "orca_environment":c["orca_environment"], "ready":false, "checks":checks})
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
    let environment = string(matches[0], "id")?;
    // The report below validates this same environment; answer from this list.
    remember_host_list(environment, &inventory);
    let config = json!({"orca_environment":environment, "orca_receiver":receiver});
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

#[cfg(test)]
mod upload_tests {
    use super::*;

    #[test]
    fn base64_encodes_tail_groups_and_fits_the_bridge_envelope() {
        for (input, expected) in [
            (b"".as_slice(), ""),
            (b"f", "Zg=="),
            (b"fo", "Zm8="),
            (b"foo", "Zm9v"),
            (b"foobar", "Zm9vYmFy"),
            (&[251, 255, 255], "+///"),
        ] {
            assert_eq!(base64(input), expected);
        }
        let full = base64(&vec![255; BLOCK]);
        assert_eq!(full.len(), 60 * 1024);
        assert!(full.bytes().all(|b| b == b'/'));
        let body = json!({"protocol":1, "op":"chunk", "id":"a".repeat(32), "offset":MAX_UPLOAD_BYTES, "base64":full});
        assert!(body.to_string().len() + 1024 < 64 * 1024);
    }
}
