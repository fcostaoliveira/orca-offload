//! Install Mobile Quick Commands through the same host-side mutations as Orca Mobile.
use crate::{id, list, load, lock, save, state, string};
use anyhow::{bail, ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    env, fs,
    io::{BufRead, BufReader, Read, Write},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt},
        net::UnixStream,
    },
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

fn actions() -> Result<Vec<Value>> {
    let profile = crate::executables::profile_path()?;
    let helper =
        PathBuf::from(env::var_os("HOME").context("missing HOME")?).join(".local/bin/orca-offload");
    let prefix = format!(
        "{} _quick {}",
        crate::executables::quote(crate::path(&helper)?),
        crate::executables::quote(crate::path(&profile)?)
    );
    Ok([
        ("preview", "Preview", "setup"),
        ("start", "Offload selected", "start-selected"),
        ("status", "Status", "status"),
        ("review", "Review checkpoints", "review"),
        ("here", "Offload this workspace", "offload-here"),
    ]
    .iter()
    .map(|(id, label, cmd)| {
        json!({
            "id": format!("orca-offload-{id}"), "label":label, "scope":{"type":"global"},
            "action":"terminal-command", "appendEnter":true,
            "command":format!("{prefix} {cmd}"),
        })
    })
    .collect())
}

fn metadata_path() -> Result<PathBuf> {
    let profile = if let Some(path) = env::var_os("ORCA_USER_DATA_PATH") {
        PathBuf::from(path)
    } else {
        let home = PathBuf::from(env::var_os("HOME").context("missing HOME")?);
        if cfg!(target_os = "macos") {
            home.join("Library/Application Support/orca")
        } else {
            env::var_os("XDG_CONFIG_HOME")
                .map(PathBuf::from)
                .unwrap_or_else(|| home.join(".config"))
                .join("orca")
        }
    };
    Ok(profile.join("orca-runtime.json"))
}

fn read_runtime() -> Result<Value> {
    let p = metadata_path()?;
    let f = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&p)
        .context("Open Orca on the source machine and retry installation")?;
    let m = f.metadata()?;
    ensure!(
        m.is_file()
            && m.uid() == unsafe { libc::geteuid() }
            && m.mode() & 0o077 == 0
            && m.len() <= 65536,
        "expected private Orca runtime metadata owned by the current user"
    );
    Ok(serde_json::from_reader(f.take(65536))?)
}

// Verify the connected socket's peer before sending the local runtime credential.
fn verify_peer(s: &UnixStream) -> Result<()> {
    use std::os::fd::AsRawFd;
    #[cfg(target_os = "linux")]
    let uid = {
        let mut cred = std::mem::MaybeUninit::<libc::ucred>::uninit();
        let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
        let rc = unsafe {
            libc::getsockopt(
                s.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PEERCRED,
                cred.as_mut_ptr().cast(),
                &mut len,
            )
        };
        ensure!(
            rc == 0 && len as usize == std::mem::size_of::<libc::ucred>(),
            "cannot verify Orca runtime owner"
        );
        unsafe { cred.assume_init().uid }
    };
    #[cfg(not(target_os = "linux"))]
    let uid = {
        let mut uid = 0;
        let mut gid = 0;
        ensure!(
            unsafe { libc::getpeereid(s.as_raw_fd(), &mut uid, &mut gid) } == 0,
            "cannot verify Orca runtime owner"
        );
        uid
    };
    ensure!(
        uid == unsafe { libc::geteuid() },
        "unexpected owner of Orca runtime socket"
    );
    Ok(())
}

fn commands_rpc(meta: &Value, method: &str, params: Value) -> Result<Vec<Value>> {
    let transport = meta["transports"]
        .as_array()
        .and_then(|t| t.iter().find(|v| v["kind"] == "unix"))
        .or_else(|| (meta["transport"]["kind"] == "unix").then_some(&meta["transport"]))
        .context("Orca has no local Unix socket")?;
    let endpoint = Path::new(string(transport, "endpoint")?);
    ensure!(endpoint.is_absolute(), "invalid Orca runtime socket path");
    let mut socket = UnixStream::connect(endpoint).context("connect to the Orca runtime socket")?;
    verify_peer(&socket)?;
    let deadline = Duration::from_secs(5);
    socket
        .set_write_timeout(Some(deadline))
        .context("set Orca socket write timeout")?;
    let request_id = id();
    let mut request =
        json!({"id":request_id, "authToken":string(meta,"authToken")?, "method":method});
    if !params.is_null() {
        request["params"] = params;
    }
    let mut frame = serde_json::to_vec(&request)?;
    frame.push(b'\n');
    socket
        .write_all(&frame)
        .context("send Orca Quick Command request")?;
    let mut reader = BufReader::new(socket);
    let start = Instant::now();
    let mut buf = Vec::new();
    // Keepalives and fragmented frames share one wall-clock and byte budget.
    loop {
        let remaining = deadline
            .checked_sub(start.elapsed())
            .context("Orca Quick Command timeout")?;
        ensure!(!remaining.is_zero(), "Orca Quick Command timeout");
        // Poll against the original deadline. Only this reader consumes the
        // socket, and buffered frames can be processed without polling again.
        if reader.buffer().is_empty() {
            use std::os::fd::AsRawFd;
            let mut fd = libc::pollfd {
                fd: reader.get_ref().as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            let millis = remaining.as_nanos().div_ceil(1_000_000) as i32;
            let ready = unsafe { libc::poll(&mut fd, 1, millis) };
            if ready < 0 {
                let err = std::io::Error::last_os_error();
                if err.kind() == std::io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(err).context("wait for Orca Quick Command reply");
            }
            ensure!(ready > 0, "Orca Quick Command timeout");
        }
        let bytes = reader.fill_buf().context("read Orca Quick Command reply")?;
        ensure!(!bytes.is_empty(), "Orca closed the connection");
        let newline = bytes.iter().position(|b| *b == b'\n');
        let count = newline.map_or(bytes.len(), |n| n + 1);
        ensure!(
            buf.len() + count <= 8 * 1024 * 1024,
            "Orca response too large"
        );
        buf.extend_from_slice(&bytes[..count]);
        reader.consume(count);
        if newline.is_none() {
            continue;
        }
        let reply: Value = serde_json::from_slice(&buf)?;
        buf.clear();
        if reply["_keepalive"] == true {
            continue;
        }
        ensure!(
            reply["id"] == request_id && reply["ok"] == true,
            "Orca declined {method}; check Quick Commands on the source host"
        );
        ensure!(
            string(&reply["_meta"], "runtimeId")? == string(meta, "runtimeId")?,
            "Orca runtime changed during Quick Command installation"
        );
        return Ok(list(&reply["result"], "terminalQuickCommands")?.clone());
    }
}

fn install(actions: &[Value]) -> Result<()> {
    let meta = read_runtime()?;
    let saved = commands_rpc(&meta, "settings.getTerminalQuickCommands", Value::Null)?;
    reconcile(actions, saved, |action| {
        commands_rpc(
            &meta,
            "settings.updateTerminalQuickCommands",
            json!({"mutation":{"type":"upsert","command":action}}),
        )
    })
}

fn reconcile(
    actions: &[Value],
    mut saved: Vec<Value>,
    mut upsert: impl FnMut(&Value) -> Result<Vec<Value>>,
) -> Result<()> {
    for action in actions {
        if saved.contains(action) {
            continue;
        }
        saved = upsert(action)?;
        ensure!(
            saved.contains(action),
            "Orca did not confirm the saved command"
        );
    }
    ensure!(
        actions.iter().all(|action| saved.contains(action)),
        "Quick Commands changed during installation; rerun to reconcile"
    );
    Ok(())
}

pub(crate) fn run(args: &[String]) -> Result<()> {
    let actions = actions()?;
    match args {
        [] => {
            println!("On the source machine, run orca-offload mobile-actions --install to add the Offload Quick Commands.");
            println!("For manual setup in Orca Mobile, open your source control workspace → Quick Commands → Add → Terminal Command. Enable Run in new terminal.");
            println!("First run mobile-actions --prepare in a trusted terminal to pin executable paths. Use --refresh-executables there after moving a tool or installing a new agent.");
            for a in actions {
                println!("{}\n{}", string(&a, "label")?, string(&a, "command")?);
            }
        }
        [flag] if flag == "--json" => println!("{}", serde_json::to_string_pretty(&actions)?),
        [flag] if flag == "--install" => {
            crate::executables::prepare(false)?;
            install(&actions)
                .context("To add the commands manually, run orca-offload mobile-actions")?;
            println!("Installed Offload this workspace, Preview, Offload selected, Review checkpoints and Status. Open Quick Commands on the source host.");
        }
        [flag] if flag == "--prepare" || flag == "--refresh-executables" => {
            let p = crate::executables::prepare(flag == "--refresh-executables")?;
            println!("Pinned Quick Command executables in {}", p.display());
        }
        _ => bail!(
            "usage: orca-offload mobile-actions [--install|--json|--prepare|--refresh-executables]"
        ),
    }
    Ok(())
}

fn valid_phone_id(id: &str) -> bool {
    id.strip_prefix("host-")
        .is_some_and(|s| !s.is_empty() && s.len() <= 20 && s.bytes().all(|b| b.is_ascii_digit()))
}

pub(crate) fn bind(args: &[String]) -> Result<()> {
    let [ssh, phone] = args else {
        bail!("usage: orca-offload mobile-host SSH_ALIAS PHONE_HOST_ID");
    };
    ensure!(
        crate::doctor::valid_target(ssh) && valid_phone_id(phone),
        "use the SSH target from setup and the phone's own host-<digits> route ID"
    );
    let dir = state()?;
    fs::create_dir_all(&dir)?;
    let _lock = lock(&dir.join("mobile-hosts.lock"))?;
    let p = dir.join("mobile-hosts.json");
    let mut hosts = if p.try_exists()? {
        load(&p)?
    } else {
        json!({})
    };
    hosts
        .as_object_mut()
        .context("invalid mobile host mapping")?
        .insert(ssh.clone(), json!(phone));
    save(&p, &hosts)?;
    println!("Saved the Mobile host for {ssh}.");
    Ok(())
}

fn segment(id: &str) -> String {
    use std::fmt::Write;
    let mut encoded = String::new();
    for b in id.bytes() {
        if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) {
            encoded.push(b as char);
        } else {
            write!(encoded, "%{b:02X}").unwrap();
        }
    }
    encoded
}

pub(crate) fn add_destination(row: &mut Value, config: &Value) -> Result<()> {
    if row["phase"] != "launched" {
        return Ok(());
    }
    let ssh = crate::destination(config)?;
    let Some(workspace) = row["workspace"].as_str() else {
        return Ok(());
    };
    let mut dest = json!({"ssh_target":ssh, "workspace": workspace,
        "open_in_mobile": format!("On the phone, open the paired destination for {ssh} and choose {workspace}.")});
    if config.get("orca_environment").is_some() {
        dest.as_object_mut().unwrap().remove("ssh_target");
        dest["orca_environment"] = json!(ssh);
        dest["transport"] = json!("orca");
    }
    let p = state()?.join("mobile-hosts.json");
    if let Some(id) = row["worktree_id"].as_str().filter(|s| !s.is_empty()) {
        // A phone assigns its own host-<timestamp> ID on pairing. SSH aliases cannot substitute for it.
        if let Ok(hosts) = load(&p) {
            if let Some(phone) = hosts
                .get(ssh)
                .and_then(Value::as_str)
                .filter(|s| valid_phone_id(s))
            {
                dest["url"] = json!(format!("orca://h/{phone}/session/{}", segment(id)));
            }
        }
    }
    row["destination"] = dest;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resumes_after_partial_install_without_resending_saved_actions() {
        let desired = actions().unwrap();
        let mut saved = vec![json!({"id":"unrelated"})];
        let partial = reconcile(&desired, saved.clone(), |a| {
            ensure!(a != &desired[1], "simulated refusal");
            saved.push(a.clone());
            Ok(saved.clone())
        });
        assert!(partial.is_err());
        assert_eq!(&saved[1..], &desired[..1]);
        let mut written = Vec::new();
        reconcile(&desired, saved.clone(), |a| {
            written.push(a.clone());
            saved.push(a.clone());
            Ok(saved.clone())
        })
        .unwrap();
        assert_eq!(written, desired[1..]);
        assert_eq!(saved[0]["id"], "unrelated");
        reconcile(&desired, saved, |_| panic!("already installed")).unwrap();
    }

    #[test]
    fn requires_positive_acknowledgement_of_each_command() {
        assert!(reconcile(&actions().unwrap(), vec![], |_| Ok(vec![])).is_err());
    }
}
