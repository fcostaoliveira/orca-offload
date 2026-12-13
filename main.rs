//! POSIX Orca worktree handoff client and receiver.
use anyhow::{bail, ensure, Context, Result};
use fs2::FileExt;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    env,
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::unix::{fs::PermissionsExt, process::CommandExt},
    path::{Component, Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use tempfile::{tempdir, NamedTempFile};
use zip::{write::SimpleFileOptions, ZipArchive, ZipWriter};

#[path = "src/abandon.rs"]
mod abandon;
#[path = "src/agent_plugins.rs"]
mod agent_plugins;
#[path = "src/agents.rs"]
mod agents;
#[path = "src/clone.rs"]
mod clone;
#[path = "src/context.rs"]
mod context;
#[path = "src/doctor.rs"]
mod doctor;
#[path = "src/fix.rs"]
mod fix;
#[path = "src/hosts.rs"]
mod hosts;
#[path = "src/incoming.rs"]
mod incoming;
#[path = "src/mobile.rs"]
mod mobile;
#[path = "src/pairing.rs"]
mod pairing;
#[path = "src/picker.rs"]
mod picker;
#[path = "src/progress.rs"]
mod progress;
#[path = "src/rehearsal.rs"]
mod rehearsal;
#[path = "src/review.rs"]
mod review;
#[path = "src/rpc.rs"]
mod rpc;
use rpc::rpc_output;
#[path = "src/executables.rs"]
mod executables;
#[path = "src/safety.rs"]
mod safety;
#[path = "src/setup.rs"]
mod setup;
#[path = "src/submodules.rs"]
mod submodules;
#[path = "src/transport.rs"]
mod transport;

// Keep untrusted diagnostic text on one line when rendering it in a terminal.
fn clean(text: &str) -> String {
    text.chars().filter(|ch| !ch.is_control()).collect()
}
fn string<'a>(v: &'a Value, k: &str) -> Result<&'a str> {
    v[k].as_str()
        .with_context(|| format!("missing string: {k}"))
}
fn list<'a>(v: &'a Value, k: &str) -> Result<&'a Vec<Value>> {
    v[k].as_array()
        .with_context(|| format!("missing array: {k}"))
}
fn path(p: &Path) -> Result<&str> {
    p.to_str().context("expected UTF-8 path")
}
fn load(p: &Path) -> Result<Value> {
    Ok(serde_json::from_reader(
        File::open(p).with_context(|| p.display().to_string())?,
    )?)
}
fn save(p: &Path, v: &Value) -> Result<()> {
    let mut tmp = NamedTempFile::new_in(p.parent().context("missing parent")?)?;
    serde_json::to_writer(&mut tmp, v)?;
    tmp.as_file().sync_all()?;
    tmp.persist(p)?;
    File::open(p.parent().context("missing parent")?)?.sync_all()?;
    Ok(())
}
fn state() -> Result<PathBuf> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    let dir = PathBuf::from(env::var("HOME")?).join(".orca-offload");
    match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(&dir)
    {
        Ok(file) => {
            let metadata = file.metadata()?;
            ensure!(
                metadata.uid() == unsafe { libc::geteuid() },
                "offload state directory belongs to another account"
            );
            if metadata.mode() & 0o777 != 0o700 {
                file.set_permissions(fs::Permissions::from_mode(0o700))?;
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => {
            return Err(error).with_context(|| format!("opening private state directory {dir:?}"))
        }
    }
    Ok(dir)
}
fn lock(p: &Path) -> Result<File> {
    let f = OpenOptions::new().create(true).append(true).open(p)?;
    f.lock_exclusive()?;
    Ok(f)
}
fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}
fn valid_id(s: &str) -> Result<&str> {
    ensure!(
        s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid id"
    );
    Ok(s)
}
fn output(c: &mut Command) -> Result<Vec<u8>> {
    let r = c.output()?;
    ensure!(
        r.status.success(),
        "command failed ({}): {}",
        r.status,
        clean(&String::from_utf8_lossy(&r.stderr))
    );
    Ok(r.stdout)
}
fn git(root: &Path, args: &[&str]) -> Command {
    let mut c = executables::command("git");
    c.arg("-C").arg(root).args(args);
    c
}
fn g(root: &Path, args: &[&str]) -> Result<String> {
    Ok(String::from_utf8(output(&mut git(root, args))?)?
        .trim_end()
        .to_owned())
}
/// An Orca CLI reply that the CLI itself reported as failed. `data` is Orca's
/// machine-readable error detail, such as the request ID to reissue.
struct OrcaFailure {
    message: String,
    /// Original structured diagnostic, before adding context or cleaning terminal text.
    reported_message: Option<String>,
    /// Orca's machine-readable error code, empty when it reported none.
    code: String,
    data: Value,
    /// A result printed alongside a failing exit status, such as a refused send.
    result: Value,
}
fn orca_reply(args: &[&str]) -> Result<std::result::Result<Value, OrcaFailure>> {
    let mut cmd = executables::command("orca");
    cmd.args(args).arg("--json").stdin(Stdio::null());
    let reply = rpc_output(&mut cmd, 360)?;
    let parsed = serde_json::from_slice::<Value>(&reply.stdout);
    let reported_message = parsed
        .as_ref()
        .ok()
        .and_then(|v| v["error"]["message"].as_str())
        .map(str::to_owned);
    let reported = reported_message
        .as_deref()
        .map(clean)
        .filter(|s| !s.is_empty());
    if !reply.status.success() {
        let stderr = clean(String::from_utf8_lossy(&reply.stderr).trim());
        let detail = reported.unwrap_or(stderr);
        let mut envelope = parsed.unwrap_or(Value::Null);
        return Ok(Err(OrcaFailure {
            reported_message,
            message: format!(
                "Orca {} failed ({}): {}",
                args[0],
                reply.status,
                if detail.is_empty() {
                    "no error message; check that Orca is running, then retry".to_owned()
                } else {
                    detail
                }
            ),
            code: envelope["error"]["code"].as_str().unwrap_or("").to_owned(),
            data: envelope["error"]["data"].take(),
            result: envelope["result"].take(),
        }));
    }
    let mut envelope = parsed.context("invalid Orca CLI JSON response")?;
    if envelope["ok"] != true {
        return Ok(Err(OrcaFailure {
            reported_message,
            message: match reported {
                Some(message) => {
                    format!("Orca CLI returned an unsuccessful response: {message}")
                }
                None => "Orca CLI returned an unsuccessful response".to_owned(),
            },
            code: envelope["error"]["code"].as_str().unwrap_or("").to_owned(),
            data: envelope["error"]["data"].take(),
            result: Value::Null,
        }));
    }
    ensure!(
        envelope["result"].is_object(),
        "Orca CLI response has no result object"
    );
    Ok(Ok(envelope["result"].take()))
}
fn orca(args: &[&str]) -> Result<Value> {
    orca_reply(args)?.map_err(|failure| anyhow::anyhow!(failure.message))
}
fn hash(mut r: impl Read) -> Result<String> {
    let mut h = Sha256::new();
    io::copy(&mut r, &mut h)?;
    Ok(format!("{:x}", h.finalize()))
}
fn remote(c: &Value, args: &[&str], input: Option<File>) -> Result<Vec<u8>> {
    remote_with(c, args, input, &mut progress::Recorder::none())
}
/// `remote`, reporting to `progress` how much of `input` has been sent.
fn remote_with(
    c: &Value,
    args: &[&str],
    input: Option<File>,
    progress: &mut progress::Recorder,
) -> Result<Vec<u8>> {
    if c.get("orca_environment").is_some() {
        return pairing::remote(c, args, input, progress);
    }
    let host = string(c, "ssh_host")?;
    ensure!(
        host == "local-test" || doctor::valid_target(host),
        "invalid ssh_host"
    );
    let bin = c["remote_binary"]
        .as_str()
        .or(c["remote_script"].as_str())
        .context("remote_binary missing")?;
    let mut cmd = if host == "local-test" {
        let mut cmd = Command::new(bin);
        cmd.args(args);
        cmd
    } else {
        let line = std::iter::once(bin)
            .chain(args.iter().copied())
            .map(|s| format!("'{}'", s.replace('\'', "'\"'\"'")))
            .collect::<Vec<_>>()
            .join(" ");
        let mut cmd = transport::ssh();
        cmd.args([
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            host,
            &line,
        ]);
        cmd
    };
    // The command reads the snapshot itself. A duplicate of the handle shares
    // its file offset, which is therefore how much the command has taken: over
    // SSH that runs ahead of the network by what ssh buffers.
    let watched = match &input {
        Some(file) if progress.active() => file.try_clone().ok().zip(file.metadata().ok()),
        _ => None,
    };
    cmd.stdin(input.map(Stdio::from).unwrap_or_else(Stdio::null));
    let mut watch = || {
        use std::io::Seek;
        if let Some((file, metadata)) = &watched {
            let mut handle: &File = file;
            if let Ok(position) = handle.stream_position() {
                progress.advance(position, metadata.len());
                if position >= metadata.len() {
                    progress.uploaded();
                }
            }
            progress.tick();
        }
    };
    let reply = rpc::rpc_output_watched(
        &mut cmd,
        match args.first() {
            Some(&"_receive") => 1800,
            Some(&"_clone") => clone::CLONE_TIMEOUT_SECS + 30,
            _ => 90,
        },
        &mut watch,
    )?;
    if reply.status.success() {
        // A command faster than the watch interval was never seen finishing.
        watch();
    }
    ensure!(
        reply.status.success(),
        "remote command failed ({}): {}",
        reply.status,
        clean(&String::from_utf8_lossy(&reply.stderr))
    );
    Ok(reply.stdout)
}
fn transfer_origin(root: &Path) -> Result<String> {
    let origin = g(root, &["remote", "get-url", "origin"])?;
    if let Some((_, address)) = origin.split_once("://") {
        let authority = address.split('/').next().unwrap_or_default();
        ensure!(
            !authority.contains('@') && !address.contains(['?', '#']),
            "remove embedded credentials, query or fragment from the Git origin before transfer"
        );
    }
    Ok(origin)
}

/// The forge host and repository path of an origin in one of the two forms Git
/// forges serve the same repository under: `git@host:owner/repo(.git)` and
/// `https://host/owner/repo(.git)`. Any other form, such as another SSH user
/// (whose relative path is relative to that user's home), an explicit port, an
/// ssh:// URL or a local path, has no key and only matches itself exactly.
fn origin_key(origin: &str) -> Option<(String, String)> {
    let (host, path) = if let Some(address) = origin.strip_prefix("https://") {
        address.split_once('/')?
    } else {
        let (host, path) = origin.strip_prefix("git@")?.split_once(':')?;
        // `git@host:/srv/x` is absolute and names something else than host/srv/x.
        if path.starts_with('/') {
            return None;
        }
        (host, path)
    };
    if host.is_empty()
        || !host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-.".contains(&b))
    {
        return None;
    }
    let path = path.strip_suffix('/').unwrap_or(path);
    let path = path.strip_suffix(".git").unwrap_or(path);
    let plain = !path.is_empty()
        && path
            .split('/')
            .all(|part| !part.is_empty() && part != "." && part != "..")
        && !path.contains(['?', '#', '@', ':', '\\']);
    plain.then(|| (host.to_ascii_lowercase(), path.to_owned()))
}

/// Whether two origins name the same repository.
fn same_origin(a: &str, b: &str) -> bool {
    a == b || matches!((origin_key(a), origin_key(b)), (Some(x), Some(y)) if x == y)
}

fn valid_repo_id(id: &str) -> Result<()> {
    ensure!(
        id.len() <= 256
            && id.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
            && id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b)),
        "invalid destination repository ID"
    );
    Ok(())
}

fn valid_commit_id(value: &str) -> bool {
    matches!(value.len(), 40 | 64) && value.bytes().all(|b| b.is_ascii_hexdigit())
}

fn shared_history(root: &Path, head: &str, base: &str) -> Result<()> {
    ensure!(
        valid_commit_id(base) && valid_commit_id(head),
        "invalid Git commit ID"
    );
    ensure!(
        head == base || g(root, &["merge-base", head, base]).is_ok(),
        "cannot verify shared Git history; fetch the destination branch on the source before retrying"
    );
    Ok(())
}

/// The newest commit both hosts hold, and the destination's filesystem capabilities.
fn base(c: &Value, item: &Value) -> Result<(String, Value)> {
    let source = Path::new(string(item, "source")?);
    let origin = transfer_origin(source)?;
    let head = g(source, &["rev-parse", "HEAD"])?;
    let v: Value = serde_json::from_slice(&remote(
        c,
        &[
            "_base",
            string(item, "remote_repo_path")?,
            string(item, "remote_repo_id")?,
            &head,
        ],
        None,
    )?)?;
    ensure!(
        same_origin(string(&v, "origin")?, &origin),
        "origin mismatch"
    );
    let capabilities = safety::reported(&v)?;
    if v["hasSourceHead"] == true {
        return Ok((head, capabilities));
    }
    let base = string(&v, "head")?;
    shared_history(source, &head, base)?;
    Ok((base.to_owned(), capabilities))
}
fn diff_command(root: &Path, staged: bool) -> Command {
    let mut cmd = git(
        root,
        &[
            "-c",
            "core.quotePath=true",
            "-c",
            "core.fileMode=true",
            "-c",
            "diff.suppressBlankEmpty=false",
            "diff",
            "--full-index",
            "--unified=3",
            "--inter-hunk-context=0",
            "--diff-algorithm=myers",
            "--no-indent-heuristic",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-O/dev/null",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
        ],
    );
    if staged {
        cmd.args(["--cached", "HEAD"]);
    }
    cmd
}
fn diff(root: &Path, staged: bool, to: &Path) -> Result<()> {
    output(diff_command(root, staged).stdout(File::create(to)?))?;
    Ok(())
}
fn diff_hash(root: &Path, staged: bool, limit: u64) -> Result<String> {
    let mut child = diff_command(root, staged)
        .process_group(0)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut checksum = Sha256::new();
    let copied = copy_limited(
        child.stdout.take().context("missing diff output")?,
        &mut checksum,
        limit,
    );
    if copied.is_err() {
        unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
    }
    let status = child.wait()?;
    copied?;
    ensure!(status.success(), "git diff verification failed ({status})");
    Ok(format!("{:x}", checksum.finalize()))
}
fn is_git_metadata_component(name: &str) -> bool {
    // Match Git's is_hfs_dotgit/next_hfs_char, not general Unicode folding.
    // Apply on both hosts so a Linux selection remains safe to send to macOS.
    // Git v2.52.0, utf8.c (9a2fb147f2c61d0cab52c883e7e26f5b7948e3ed).
    name.chars()
        .filter(|c| {
            !matches!(*c, '\u{200c}'..='\u{200f}' | '\u{202a}'..='\u{202e}' |
                '\u{206a}'..='\u{206f}' | '\u{feff}')
        })
        .map(|c| c.to_ascii_lowercase())
        .eq(".git".chars())
}

fn safe_relative(name: &str) -> Result<()> {
    let p = Path::new(name);
    ensure!(
        !name.contains('\0')
            && name.split('/').all(|segment| {
                !segment.is_empty() && segment != "." && !is_git_metadata_component(segment)
            })
            && p.components().all(|x| matches!(x, Component::Normal(_))),
        "invalid file path"
    );
    Ok(())
}
fn add_file(z: &mut ZipWriter<File>, name: &str, p: &Path) -> Result<()> {
    z.start_file(
        name,
        SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated),
    )?;
    io::copy(&mut File::open(p)?, z)?;
    Ok(())
}
fn validate_source(item: &Value) -> Result<()> {
    let root = Path::new(string(item, "source")?);
    ensure!(
        root.canonicalize()?
            == Path::new(&g(root, &["rev-parse", "--show-toplevel"])?).canonicalize()?,
        "expected worktree root"
    );
    ensure!(
        g(root, &["ls-files", "--unmerged"])?.is_empty(),
        "unsupported unmerged index"
    );
    clean_submodules(root)?;
    let gitdir = PathBuf::from(g(root, &["rev-parse", "--absolute-git-dir"])?);
    for marker in [
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "BISECT_START",
        "rebase-merge",
        "rebase-apply",
        "sequencer",
        "index.lock",
    ] {
        ensure!(
            !gitdir.join(marker).exists(),
            "Git operation in progress: {marker}"
        );
    }
    let tracked = output(&mut git(root, &["ls-files", "-v", "-z"]))?;
    ensure!(
        !tracked
            .split(|b| *b == 0)
            .filter_map(|entry| entry.first())
            .any(|tag| tag.is_ascii_lowercase() || *tag == b'S'),
        "unsupported assume-unchanged or skip-worktree entry"
    );
    let cached_names = |ita: &str| {
        output(&mut git(
            root,
            &[
                "diff",
                "--cached",
                ita,
                "--no-renames",
                "--name-only",
                "-z",
                "HEAD",
            ],
        ))
    };
    ensure!(
        cached_names("--ita-visible-in-index")? == cached_names("--ita-invisible-in-index")?,
        "unsupported intent-to-add index entry"
    );
    untracked_selection(item, root)?;
    Ok(())
}

/// Paths of submodules recorded in the index.
fn gitlinks(root: &Path) -> Result<Vec<String>> {
    let raw = output(&mut git(root, &["ls-files", "--stage", "-z"]))?;
    let mut paths = Vec::new();
    for entry in raw.split(|b| *b == 0).filter(|e| !e.is_empty()) {
        if entry.starts_with(b"160000 ") {
            let name = entry
                .splitn(2, |b| *b == b'\t')
                .nth(1)
                .context("invalid index entry")?;
            paths.push(String::from_utf8(name.to_vec()).context("non-UTF-8 submodule path")?);
        }
    }
    Ok(paths)
}

/// Submodules transfer only as their recorded commit: the gitlink must match in
/// HEAD, index and worktree, and an initialized submodule must have no tracked or
/// untracked changes. `--ignore-submodules=none` overrides `submodule.*.ignore`
/// so configuration cannot hide submodule work that the patches would drop.
fn clean_submodules(root: &Path) -> Result<()> {
    if gitlinks(root)?.is_empty() {
        return Ok(());
    }
    let status = output(&mut git(
        root,
        &[
            "-c",
            "diff.ignoreSubmodules=none",
            "status",
            "--porcelain=v2",
            "-z",
            "--ignore-submodules=none",
            "--untracked-files=no",
        ],
    ))?;
    let mut records = status.split(|b| *b == 0);
    while let Some(record) = records.next() {
        let kind = record.split(|b| *b == b' ').next().unwrap_or_default();
        // Field counts from git-status(1) porcelain v2; the path is the last field.
        let width = match kind {
            b"1" => 9,
            b"2" => 10,
            b"u" => 11,
            _ => continue,
        };
        let fields: Vec<&[u8]> = record.splitn(width, |b| *b == b' ').collect();
        if kind == b"2" {
            // Rename records carry the original path as a separate field.
            records.next();
        }
        let sub = fields.get(2).copied().unwrap_or_default();
        let gitlink_mode = fields
            .iter()
            .skip(3)
            .take(if kind == b"u" { 4 } else { 3 })
            .any(|mode| *mode == b"160000");
        if sub.first() == Some(&b'S') || gitlink_mode {
            let name = String::from_utf8_lossy(fields.last().copied().unwrap_or_default());
            bail!(
                "submodule {name} has changes or a different commit; commit and push them in the submodule, then record or restore its commit in the workspace"
            );
        }
    }
    Ok(())
}

/// Submodules checked out on the source, so the destination can initialize them.
fn initialized_submodules(root: &Path) -> Result<Vec<String>> {
    Ok(gitlinks(root)?
        .into_iter()
        .filter(|name| {
            safe_relative(name).is_ok()
                && g(&root.join(name), &["rev-parse", "--show-toplevel"])
                    .ok()
                    .and_then(|top| Path::new(&top).canonicalize().ok())
                    == root.join(name).canonicalize().ok()
        })
        .collect())
}

fn untracked_selection(item: &Value, root: &Path) -> Result<(Vec<String>, Vec<String>)> {
    let raw = output(&mut git(
        root,
        &["ls-files", "--others", "--exclude-standard", "-z"],
    ))?;
    let mut available: std::collections::BTreeSet<&[u8]> = raw
        .split(|byte| *byte == 0)
        .filter(|name| !name.is_empty())
        .collect();
    let mut files = Vec::new();
    if let Some(value) = item.get("include_untracked") {
        for entry in value
            .as_array()
            .context("include_untracked must be an array")?
        {
            let name = entry.as_str().context("invalid filename")?;
            safe_relative(name)?;
            ensure!(
                available.remove(name.as_bytes()),
                "absent or ignored: {name}"
            );
            let p = root.join(name);
            ensure!(
                p.is_file() && p.canonicalize()? == p,
                "expected regular file: {name}"
            );
            files.push(name.to_owned());
        }
    }
    Ok((
        files,
        available
            .into_iter()
            .map(|name| String::from_utf8_lossy(name).into_owned())
            .collect(),
    ))
}

fn snapshot(item: &Value, base: &str, note: &str, to: &Path) -> Result<Vec<String>> {
    validate_source(item)?;
    let root = Path::new(string(item, "source")?);
    let tmp = tempdir()?;
    let head = g(root, &["rev-parse", "HEAD"])?;
    let origin = transfer_origin(root)?;
    shared_history(root, &head, base)?;
    safety::no_filtered_changes(root, &head, base)?;
    let index_digest = || -> Result<String> {
        let listing = output(&mut git(root, &["ls-files", "--stage", "-z"]))?;
        hash(listing.as_slice())
    };
    let initial_index = index_digest()?;
    let mut z = ZipWriter::new(File::create(to)?);
    for (name, staged) in [("staged.patch", true), ("unstaged.patch", false)] {
        let p = tmp.path().join(name);
        diff(root, staged, &p)?;
        add_file(&mut z, name, &p)?;
    }
    let (selected, excluded) = untracked_selection(item, root)?;
    let mut entries = Vec::new();
    for (n, name) in selected.iter().enumerate() {
        let p = root.join(name);
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut input = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&p)?;
        let metadata = input.metadata()?;
        ensure!(metadata.is_file(), "expected regular file: {name}");
        z.start_file(
            format!("files/{n}"),
            SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated),
        )?;
        let mut digest = Sha256::new();
        let mut buffer = [0u8; 65536];
        loop {
            let length = input.read(&mut buffer)?;
            if length == 0 {
                break;
            }
            z.write_all(&buffer[..length])?;
            digest.update(&buffer[..length]);
        }
        entries.push(json!({"name":name,"mode":metadata.permissions().mode() & 0o777,"sha256":format!("{:x}", digest.finalize())}));
    }
    let exclusion = format!("^{base}");
    if head != base && !g(root, &["rev-list", "--max-count=1", &head, &exclusion])?.is_empty() {
        let p = tmp.path().join("bundle");
        output(&mut git(
            root,
            &["bundle", "create", path(&p)?, "HEAD", &exclusion],
        ))?;
        add_file(&mut z, "commits.bundle", &p)?;
    }
    // Compare the captured patches with a second observation after bundling.
    // A writer can still change the source after handoff; this is not a filesystem lock.
    validate_source(item)?;
    for (name, staged) in [("staged.patch", true), ("unstaged.patch", false)] {
        let observed = tmp.path().join("observed.patch");
        diff(root, staged, &observed)?;
        ensure!(
            hash(File::open(observed)?)? == hash(File::open(tmp.path().join(name))?)?,
            "source changed during snapshot: {name}"
        );
    }
    for entry in &entries {
        let file = root.join(string(entry, "name")?);
        ensure!(
            file.canonicalize()? == file
                && file.is_file()
                && json!(file.metadata()?.permissions().mode() & 0o777) == entry["mode"]
                && hash(File::open(&file)?)? == string(entry, "sha256")?,
            "selected file changed during snapshot: {}",
            file.display()
        );
    }
    ensure!(
        initial_index == index_digest()? && head == g(root, &["rev-parse", "HEAD"])?,
        "source HEAD or index changed during snapshot"
    );
    z.start_file("manifest.json", SimpleFileOptions::default())?;
    serde_json::to_writer(
        &mut z,
        &json!({"head":head,"origin":origin,"base":base,"note":note,"untracked":entries,"agent":workspace_agent(item)?,"submodules":initialized_submodules(root)?,
               "branch":g(root, &["symbolic-ref", "--quiet", "--short", "HEAD"]).ok()}),
    )?;
    z.finish()?.sync_all()?;
    Ok(excluded)
}
// These limits apply to the uploaded ZIP and its expanded members, independent
// of the compression ratio. Git object expansion needs additional disk space.
const MAX_UPLOAD_BYTES: u64 = 512 << 20;
const MAX_EXPANDED_BYTES: u64 = 2 << 30;
const MAX_ARCHIVE_MEMBERS: usize = 4096;
const MAX_ZIP_DIRECTORY_BYTES: u64 = 8 << 20;
const MAX_MANIFEST_BYTES: u64 = 8 << 20;

fn copy_limited(input: impl Read, target: &mut impl io::Write, limit: u64) -> Result<u64> {
    let n = io::copy(&mut input.take(limit + 1), target)?;
    ensure!(n <= limit, "snapshot exceeds byte limit");
    Ok(n)
}

fn copy_member(z: &mut ZipArchive<File>, name: &str, target: &mut impl io::Write) -> Result<()> {
    let member = z.by_name(name)?;
    let declared = member.size();
    copy_declared_member(member, target, name, declared, MAX_EXPANDED_BYTES)
}

fn copy_declared_member(
    input: impl Read,
    target: &mut impl io::Write,
    name: &str,
    declared: u64,
    limit: u64,
) -> Result<()> {
    ensure!(declared <= limit, "ZIP member exceeds size limit");
    let actual = copy_limited(input, target, declared)?;
    ensure!(actual == declared, "ZIP member size mismatch: {name}");
    Ok(())
}

fn checked_expanded_size(total: u64, member_size: u64, limit: u64) -> Result<u64> {
    let expanded = total
        .checked_add(member_size)
        .context("ZIP size overflow")?;
    ensure!(expanded <= limit, "expanded snapshot exceeds limit");
    Ok(expanded)
}

/// Optional for archives from helpers that predate submodule support.
fn manifest_submodules(manifest: &Value) -> Result<Vec<String>> {
    let Some(value) = manifest.get("submodules") else {
        return Ok(Vec::new());
    };
    let rows = value.as_array().context("submodules must be an array")?;
    ensure!(rows.len() <= MAX_ARCHIVE_MEMBERS, "too many submodules");
    rows.iter()
        .map(|row| {
            let name = row.as_str().context("invalid submodule path")?;
            safe_relative(name)?;
            ensure!(
                !name.contains('\0') && name.split('/').all(|s| !s.is_empty() && s != "."),
                "invalid submodule path"
            );
            Ok(name.to_owned())
        })
        .collect()
}

/// Checks out the submodules the source had initialized, at their recorded
/// commits. Failure (for example, no credentials for the submodule remote on
/// this host) leaves them uninitialized and is reported to the agent instead
/// of failing a transfer whose superproject state is already restored.
fn init_submodules(root: &Path, trusted_head: &str, paths: &[String]) -> Option<String> {
    submodules::init(root, trusted_head, paths)
}

// The iterable reader checks the EOCD and walks entries one at a time.
// Complete the bounded pass before constructing the in-memory name index.
fn open_archive(file: File) -> Result<ZipArchive<File>> {
    bounded_archive(file, MAX_ZIP_DIRECTORY_BYTES)
}
fn bounded_archive(mut file: File, directory_limit: u64) -> Result<ZipArchive<File>> {
    let length = file.metadata()?.len();
    let config = zip::read::Config {
        archive_offset: zip::read::ArchiveOffset::Known(0),
    };
    let mut directory = zip::unstable::read::ZipIterable::try_new(&mut file, config)?;
    let count = directory.len();
    ensure!(count <= MAX_ARCHIVE_MEMBERS, "too many ZIP members");
    let entries = directory.files()?;
    let first = entries.next().context("empty ZIP directory")??;
    // The index retains names, extra fields and comments for all members.
    // Bound the complete directory and trailer before materializing that index.
    let directory_bytes = length
        .checked_sub(first.central_header_start())
        .context("invalid ZIP directory offset")?;
    ensure!(
        directory_bytes <= directory_limit,
        "ZIP directory exceeds byte limit"
    );
    for entry in entries {
        entry?;
    }
    let archive = ZipArchive::with_config(config, file)?;
    ensure!(!archive.has_duplicate_names(), "duplicate ZIP member");
    ensure!(archive.len() == count, "inconsistent ZIP directory");
    Ok(archive)
}

fn inspect_archive(z: &mut ZipArchive<File>) -> Result<Value> {
    use std::collections::HashSet;
    // ZipArchive indexes by name, so iteration alone cannot see duplicates.
    ensure!(z.len() <= MAX_ARCHIVE_MEMBERS, "too many ZIP members");
    let mut actual = HashSet::new();
    let mut expanded = 0u64;
    for index in 0..z.len() {
        let entry = z.by_index(index)?;
        ensure!(
            actual.insert(entry.name()?.into_owned()),
            "duplicate ZIP member"
        );
        expanded = checked_expanded_size(expanded, entry.size(), MAX_EXPANDED_BYTES)?;
    }

    ensure!(
        z.by_name("manifest.json")?.size() <= MAX_MANIFEST_BYTES,
        "manifest exceeds limit"
    );
    let mut bytes = Vec::new();
    copy_member(z, "manifest.json", &mut bytes)?;
    let manifest: Value = serde_json::from_slice(&bytes)?;
    workspace_agent(&manifest)?;
    for key in ["head", "base"] {
        let value = string(&manifest, key)?;
        ensure!(
            [40, 64].contains(&value.len()) && value.bytes().all(|b| b.is_ascii_hexdigit()),
            "invalid {key}"
        );
    }
    manifest_submodules(&manifest)?;
    safety::manifest_branch(&manifest)?;
    let note = string(&manifest, "note")?;
    ensure!(
        !note.trim().is_empty() && note.len() <= 64000 && !note.contains('\0'),
        "invalid checkpoint note"
    );
    let mut expected: HashSet<String> = ["manifest.json", "staged.patch", "unstaged.patch"]
        .into_iter()
        .map(str::to_owned)
        .collect();
    if manifest["head"] != manifest["base"] {
        expected.insert("commits.bundle".to_owned());
    }

    let mut paths = HashSet::new();
    for (index, entry) in list(&manifest, "untracked")?.iter().enumerate() {
        let name = string(entry, "name")?;
        safe_relative(name)?;
        ensure!(paths.insert(name), "duplicate untracked path");
        let mode = entry["mode"].as_u64().context("invalid file mode")?;
        ensure!(mode <= 0o777, "invalid file mode");
        let expected_hash = string(entry, "sha256")?;
        ensure!(
            expected_hash.len() == 64 && expected_hash.bytes().all(|b| b.is_ascii_hexdigit()),
            "invalid file checksum"
        );
        let member = format!("files/{index}");
        let mut checksum = Sha256::new();
        copy_member(z, &member, &mut checksum)?;
        ensure!(
            format!("{:x}", checksum.finalize()) == expected_hash,
            "file checksum mismatch"
        );
        expected.insert(member);
    }
    for name in &paths {
        for ancestor in Path::new(name).ancestors().skip(1) {
            ensure!(
                !paths.contains(path(ancestor)?),
                "untracked file/directory collision"
            );
        }
    }
    ensure!(actual == expected, "unexpected or missing ZIP members");
    Ok(manifest)
}

fn check_outgoing(archive: &Path) -> Result<()> {
    ensure!(
        archive.metadata()?.len() <= MAX_UPLOAD_BYTES,
        "compressed snapshot exceeds upload limit"
    );
    inspect_archive(&mut open_archive(File::open(archive)?)?)?;
    Ok(())
}
fn extract(z: &mut ZipArchive<File>, name: &str, p: &Path) -> Result<()> {
    copy_member(z, name, &mut File::create(p)?)
}
fn restore(root: &Path, dir: &Path, z: &mut ZipArchive<File>, m: &Value) -> Result<()> {
    // Remove extracted members on success AND error. Crash leftovers remain
    // visible to incoming admission and are cleaned on a later locked retry.
    let scratch = tempfile::Builder::new()
        .prefix("restore-")
        .tempdir_in(dir)?;
    let dir = scratch.path();
    let head = string(m, "head")?;
    ensure!(
        [40, 64].contains(&head.len()) && head.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid head"
    );
    if m["head"] != m["base"] {
        let p = dir.join("bundle");
        extract(z, "commits.bundle", &p)?;
        g(root, &["fetch", "--no-tags", path(&p)?, "HEAD"])?;
        ensure!(
            g(root, &["rev-parse", "FETCH_HEAD"])? == head,
            "bundle mismatch"
        );
    }
    g(root, &["reset", "--hard", head])?;
    for (name, staged) in [("staged.patch", true), ("unstaged.patch", false)] {
        let p = dir.join(name);
        extract(z, name, &p)?;
        if p.metadata()?.len() > 0 {
            let mut cmd = git(root, &["apply", "--whitespace=nowarn"]);
            if staged {
                cmd.arg("--index");
            }
            output(cmd.arg("--").arg(&p))?;
        }
    }
    for (name, staged) in [("staged.patch", true), ("unstaged.patch", false)] {
        let patch = dir.join(name);
        ensure!(
            diff_hash(root, staged, patch.metadata()?.len())? == hash(File::open(patch)?)?,
            "patch verification failed"
        );
    }
    for (n, e) in list(m, "untracked")?.iter().enumerate() {
        let name = string(e, "name")?;
        safe_relative(name)?;
        let p = root.join(name);
        let mut parent = root.to_path_buf();
        for part in Path::new(name)
            .parent()
            .context("missing parent")?
            .components()
        {
            parent.push(part);
            if parent.symlink_metadata().is_ok() {
                ensure!(parent.canonicalize()? == parent, "symlink destination");
            } else {
                fs::create_dir(&parent)?;
            }
        }
        ensure!(
            output(&mut git(
                root,
                &["--literal-pathspecs", "ls-files", "-z", "--", name]
            ))?
            .is_empty(),
            "tracked file collision"
        );
        let mut temp = NamedTempFile::new_in(p.parent().context("missing parent")?)?;
        copy_member(z, &format!("files/{n}"), &mut temp)?;
        ensure!(
            hash(File::open(temp.path())?)? == string(e, "sha256")?,
            "file checksum mismatch"
        );
        if p.symlink_metadata().is_ok() {
            ensure!(
                p.canonicalize()? == p && hash(File::open(&p)?)? == string(e, "sha256")?,
                "destination collision"
            );
        } else {
            temp.persist_noclobber(&p)?;
        }
        fs::set_permissions(
            p,
            fs::Permissions::from_mode(e["mode"].as_u64().context("invalid mode")? as u32 & 0o777),
        )?;
    }
    Ok(())
}
fn receive(args: &[String]) -> Result<Value> {
    ensure!(
        args.len() == 4,
        "expected transfer, repo id, path and checksum"
    );
    let (transfer, repo, repo_path, checksum) = (&args[0], &args[1], Path::new(&args[2]), &args[3]);
    valid_repo_id(repo)?;
    let admission =
        incoming::Admission::acquire(&state()?, valid_id(transfer)?, incoming::Limits::default())?;
    let dir = admission.dir.clone();
    let record = dir.join("state.json");
    let mut s = if record.exists() {
        load(&record)?
    } else {
        Value::Null
    };
    if !s.is_null() {
        ensure!(
            s["sha256"] == checksum.as_str()
                && s["repo_id"] == repo.as_str()
                && s["repo_path"] == args[2],
            "transfer id collision"
        );
        if s["phase"] == "launched" {
            copy_limited(io::stdin().lock(), &mut io::sink(), MAX_UPLOAD_BYTES)?;
            return Ok(s);
        }
        ensure!(
            s["phase"] == "prepared",
            "Previous {} result is unknown; nothing was resent. Inspect the destination worktree {} and the receipt {}",
            string(&s, "phase")?,
            s["path"].as_str().unwrap_or("(not recorded)"),
            record.display()
        );
    }
    let mut archive = tempfile::Builder::new()
        .prefix("incoming-upload-")
        .tempfile_in(&dir)?;
    copy_limited(io::stdin().lock(), &mut archive, MAX_UPLOAD_BYTES)?;
    ensure!(
        hash(File::open(archive.path())?)? == *checksum,
        "Incomplete or mismatched upload"
    );
    let mut z = open_archive(File::open(archive.path())?)?;
    let m = inspect_archive(&mut z)?;
    let agent = workspace_agent(&m)?;
    doctor::require_agent(agent)?;
    ensure!(
        same_origin(string(&m, "origin")?, &transfer_origin(repo_path)?),
        "origin mismatch"
    );
    let name = format!("offload-{}", &transfer[..16]);
    if s.is_null() {
        s = json!({"phase":"creating","sha256":checksum,"repo_id":repo,"repo_path":repo_path,"workspace":name});
        save(&record, &s)?;
        let created = orca(&[
            "worktree",
            "create",
            "--repo",
            &format!("id:{repo}"),
            "--name",
            &name,
            "--setup",
            "skip",
        ])?;
        let workspace_id = string(&created["worktree"], "id")?;
        ensure!(
            !workspace_id.is_empty(),
            "missing created workspace identity"
        );
        let row = orca(&[
            "worktree",
            "show",
            "--worktree",
            &format!("id:{workspace_id}"),
        ])?;
        let workspace = &row["worktree"];
        ensure!(
            workspace["id"] == workspace_id,
            "unexpected created workspace identity"
        );
        let root = Path::new(string(workspace, "path")?).canonicalize()?;
        s["worktree_id"] = json!(workspace_id);
        ensure!(
            root != repo_path.canonicalize()?
                && root.join(".git").is_file()
                && g(&root, &["status", "--porcelain"])?.is_empty(),
            "expected new clean linked worktree"
        );
        let common = ["rev-parse", "--path-format=absolute", "--git-common-dir"];
        ensure!(
            g(&root, &common)? == g(repo_path, &common)?,
            "wrong repository"
        );
        s["path"] = json!(root);
        s["initial_head"] = json!(g(&root, &["rev-parse", "HEAD"])?);
        s["git_dir"] = json!(g(&root, &["rev-parse", "--absolute-git-dir"])?);
        s["phase"] = json!("prepared");
        save(&record, &s)?;
    }
    let workspace_id = string(&s, "worktree_id")?.to_owned();
    let root = PathBuf::from(string(&s, "path")?);
    ensure!(
        root.canonicalize()? == root
            && root != repo_path.canonicalize()?
            && root.join(".git").is_file()
            && g(&root, &["rev-parse", "--absolute-git-dir"])? == string(&s, "git_dir")?
            && g(&root, &["rev-parse", "HEAD"])? == string(&s, "initial_head")?
            && g(
                &root,
                &[
                    "status",
                    "--porcelain",
                    "--ignored",
                    "--untracked-files=all"
                ]
            )?
            .is_empty(),
        "destination changed before restore; inspect the server worktree"
    );
    s["phase"] = json!("restoring");
    save(&record, &s)?;
    if let Err(error) = restore(&root, &dir, &mut z, &m) {
        // A reported failure, unlike a crash, leaves a known state: this transfer
        // created the worktree and verified it clean. Returning it to that state
        // keeps the transfer retryable instead of stranding the closed source.
        if safety::rolled_back(&root, &s) {
            s["phase"] = json!("prepared");
            save(&record, &s)?;
            return Err(error.context(format!("restore failed on the destination; its worktree {} was reset and nothing was launched. Correct the cause on the destination, then Retry; if it cannot be corrected, abandon the batch on the source to resume the agent there", root.display())));
        }
        return Err(error.context(format!("restore failed on the destination and its worktree could not be reset; nothing was launched. Inspect {} and the receipt {} on the destination before any retry", root.display(), record.display())));
    }
    // The restore is complete; a branch that cannot be named must not fail it.
    let branch_note = safety::adopt_branch(&root, &m, &mut s).unwrap_or_default();
    let submodule_warning = init_submodules(
        &root,
        string(&s, "initial_head")?,
        &manifest_submodules(&m)?,
    );
    s["submodule_warning"] = json!(submodule_warning);
    s["phase"] = json!("launching");
    save(&record, &s)?;
    // Keep checkpoint text out of argv and out of the trusted launch instructions.
    let note_path = review::destination_note(&dir, string(&m, "note")?)?;
    let mut prompt = review::launch_prompt(&note_path)?;
    if let Some(sentence) = branch_note {
        prompt = format!("{prompt} {sentence}");
    }
    let outcome = orca(&[
        "agent",
        "launch",
        "--worktree",
        &format!("path:{}", root.display()),
        "--agent",
        agent,
        "--prompt",
        &prompt,
    ])?;
    // Orca may open a surface even when the continuation prompt was never delivered.
    let prompt = &outcome["prompt"];
    let confirmed = outcome["worktreeId"] == workspace_id
        && prompt["delivery"] == "submit"
        && match (
            outcome["outcome"]["kind"].as_str(),
            prompt["outcome"].as_str(),
        ) {
            (Some("terminal"), Some("handed-to-terminal")) => true,
            (Some("structured"), Some("journaled")) => prompt["messageId"]
                .as_str()
                .is_some_and(|id| !id.is_empty()),
            _ => false,
        }
        && outcome["outcome"]["handle"]
            .as_str()
            .is_some_and(|id| !id.is_empty());
    s["launch"] = outcome;
    s["phase"] = json!(if confirmed {
        "launched"
    } else {
        "delivery-review"
    });
    save(&record, &s)?;
    ensure!(
        confirmed,
        "Orca opened a session without confirming checkpoint delivery. Inspect {} on the destination; the launch receipt is saved at {}",
        root.display(),
        record.display()
    );
    Ok(s)
}
fn source_terminals(item: &Value) -> Result<Vec<Value>> {
    terminal_inventory(&[
        "terminal",
        "list",
        "--worktree",
        &format!("path:{}", string(item, "source")?),
    ])
}

fn terminal_inventory(args: &[&str]) -> Result<Vec<Value>> {
    let listing = orca(args)?;
    let scope = &listing["hostScope"];
    let terminals = list(&listing, "terminals")?;
    ensure!(
        list(scope, "hostIds")?.contains(&json!("local"))
            && list(scope, "omittedHostIds")?.iter().all(|id| {
                id.as_str()
                    .and_then(|s| s.strip_prefix("runtime:"))
                    .is_some_and(|s| !s.is_empty())
            })
            && listing["truncated"] == false
            && listing["totalCount"].as_u64() == Some(terminals.len() as u64),
        "incomplete source terminal inventory"
    );
    Ok(terminals.clone())
}

fn workspace_agent(item: &Value) -> Result<&str> {
    let agent = match item.get("agent") {
        None => "codex", // Configurations and snapshots from the original Codex-only helper.
        Some(value) => value
            .as_str()
            .with_context(|| format!("agent must be {}", agents::IDS))?,
    };
    ensure!(
        agents::supported(agent),
        "unsupported agent: {agent}; use {}",
        agents::IDS
    );
    Ok(agent)
}

fn now_secs() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// A passed destination agent check is remembered in the batch's state for a
/// minute, and per process while the batch is being prepared. The check that
/// runs last before the source terminal is closed — the awaiting-review pass —
/// always runs, because the checkpoint wait and the review can take minutes and
/// its answer can go stale; only an earlier pass drops a repeat, and only when
/// the same check for the same agent and destination passed less than this long
/// ago in this batch.
const AGENT_DOCTOR_REMEMBER_SECS: u64 = 60;

/// Passes paid for by this process, keyed by destination and agent, so a batch
/// queued seconds after its Preview can record the pass it already ran.
fn agent_doctor_passes(
) -> &'static std::sync::Mutex<std::collections::HashMap<(String, String), u64>> {
    static PASSES: std::sync::OnceLock<
        std::sync::Mutex<std::collections::HashMap<(String, String), u64>>,
    > = std::sync::OnceLock::new();
    PASSES.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}

fn remember_agent_doctor_pass(destination: &str, agent: &str) {
    agent_doctor_passes()
        .lock()
        .unwrap()
        .insert((destination.to_owned(), agent.to_owned()), now_secs());
}

fn agent_doctor_pass_at(destination: &str, agent: &str) -> Option<u64> {
    agent_doctor_passes()
        .lock()
        .unwrap()
        .get(&(destination.to_owned(), agent.to_owned()))
        .copied()
}

fn check_destination_agent(c: &Value, item: &Value, s: &mut Value) -> Result<()> {
    let agent = workspace_agent(item)?;
    let destination = destination(c)?;
    // The awaiting-review pass is the one that runs last before the source
    // terminal is closed, so it never drops its check.
    if s["phase"] != "awaiting-review" {
        if let Some(pass) = s.get("agent_doctor_pass") {
            if pass["agent"] == agent
                && pass["destination"] == destination
                && now_secs().saturating_sub(pass["at"].as_u64().unwrap_or(0))
                    < AGENT_DOCTOR_REMEMBER_SECS
            {
                return Ok(());
            }
        }
    }
    let check: Value = serde_json::from_slice(&remote(c, &["_agent-doctor", agent], None)?)?;
    ensure!(
        check["agent"] == agent && check["status"] == "pass",
        "Destination {agent} is not ready: {}. {}",
        check["detail"],
        check["next_step"]
    );
    s["agent_doctor_pass"] = json!({"agent": agent, "destination": destination, "at": now_secs()});
    remember_agent_doctor_pass(destination, agent);
    Ok(())
}

fn source_agent(item: &Value, terminals: &[Value]) -> Result<Value> {
    let handle = string(item, "terminal")?;
    let source = Path::new(string(item, "source")?);
    let mut agents = terminals.iter().filter(|t| !t["agentIdentity"].is_null());
    let (Some(terminal), None) = (agents.next(), agents.next()) else {
        bail!(
            "expected one local {} terminal in {}",
            agents::NAMES,
            source.display()
        );
    };
    let agent = workspace_agent(item)?;
    ensure!(
        terminal["handle"] == handle
            && terminal["executionHostId"] == "local"
            && terminal["agentIdentity"] == agent
            && terminal["connected"] == true
            && terminal["writable"] == true
            && terminal["orphaned"] != true
            // Current Orca terminal list reports connected/writable without a
            // verdict. Still reject an explicit non-live verdict from older hosts.
            && (terminal.get("verdict").is_none() || terminal["verdict"] == "live")
            && Path::new(string(terminal, "worktreePath")?).canonicalize()?
                == source.canonicalize()?,
        "selected terminal is not a verified live, writable {agent} session in {}",
        source.display()
    );
    // Orca can still list a closed pane's handle as connected and writable. Input
    // sent to it makes Orca start a new process, so a checkpoint or approval
    // would bind to a session that no longer exists.
    ensure!(
        ["ptyId", "incarnationId"]
            .iter()
            .all(|key| terminal[*key].as_str().is_some_and(|v| !v.is_empty())),
        "selected {agent} terminal in {} has no running process; reopen the agent there and retry",
        source.display()
    );
    // An observed incarnation change means the pane now holds another process.
    Ok(
        json!({"handle": handle, "ptyId": terminal["ptyId"], "incarnationId": terminal["incarnationId"], "agent": agent}),
    )
}

fn wait_for_source_idle(handle: &str, timeout_ms: u64) -> Result<()> {
    let result = orca(&[
        "terminal",
        "wait",
        "--terminal",
        handle,
        "--for",
        "tui-idle",
        "--timeout-ms",
        &timeout_ms.to_string(),
    ]).with_context(|| format!("Waiting for source terminal {handle} to become idle failed. Check its active tasks or permission prompt before retrying the batch"))?;
    let wait = &result["wait"];
    ensure!(
        wait["handle"] == handle
            && wait["condition"] == "tui-idle"
            && wait["status"] == "running"
            && wait["satisfied"] == true
            && wait["blockedReason"].is_null(),
        "source agent is not ready for handoff (reason: {})",
        wait["blockedReason"]
    );
    Ok(())
}

const SUBMIT_WAIT_SECONDS: &str = "30";

fn checkpoint_timeout() -> Result<Duration> {
    let seconds = match env::var("ORCA_OFFLOAD_CHECKPOINT_TIMEOUT_SECONDS") {
        Ok(value) => value.parse::<u64>().context("invalid checkpoint timeout")?,
        Err(env::VarError::NotPresent) => 300,
        Err(e) => return Err(e.into()),
    };
    ensure!(
        (1..=86400).contains(&seconds),
        "checkpoint timeout must be between 1 and 86400 seconds"
    );
    Ok(Duration::from_secs(seconds))
}

// Keep the in-worktree attempt directory out of `git add -A`, commits and the
// untracked listing. The pattern lives in the repository's private exclude file.
fn exclude_attempts(source: &Path) -> Result<()> {
    use std::io::Write;
    const PATTERN: &str = ".orca-offload-*/";
    let file = PathBuf::from(g(
        source,
        &[
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "info/exclude",
        ],
    )?);
    let existing = match fs::read(&file) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == io::ErrorKind::NotFound => Vec::new(),
        Err(error) => return Err(error.into()),
    };
    if existing
        .split(|b| *b == b'\n')
        .any(|line| line == PATTERN.as_bytes())
    {
        return Ok(());
    }
    fs::create_dir_all(file.parent().context("missing Git info directory")?)?;
    let mut out = OpenOptions::new().create(true).append(true).open(&file)?;
    if !existing.is_empty() && !existing.ends_with(b"\n") {
        out.write_all(b"\n")?;
    }
    out.write_all(format!("{PATTERN}\n").as_bytes())?;
    Ok(())
}

// The request path recorded before the prompt was sent. Accept only the shape
// this helper creates: SOURCE/.orca-offload-XXXX/handoff.md.
fn attempt_note(item: &Value, requested: &Value) -> Result<PathBuf> {
    let request = PathBuf::from(string(requested, "path")?);
    let attempt = request
        .parent()
        .context("invalid checkpoint request path")?;
    ensure!(
        request.file_name().is_some_and(|name| name == "handoff.md")
            && attempt.parent() == Some(Path::new(string(item, "source")?))
            && attempt
                .file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with(".orca-offload-") && name.len() > 14),
        "invalid checkpoint request path"
    );
    Ok(request)
}

fn remove_attempt(item: &Value, dir: &Path) {
    let record = dir.join("checkpoint-requested.json");
    if let Ok(request) = load(&record).and_then(|saved| attempt_note(item, &saved)) {
        let _ = fs::remove_file(&request);
        if let Some(attempt) = request.parent() {
            let _ = fs::remove_dir(attempt);
        }
    }
}

// Submit the request as the user's own prompt and require proof that the turn
// started. `accepted` alone only proves the text reached the input box. After an
// ambiguous failure, Orca reports a request ID; reissuing with it replays the
// earlier result instead of typing the prompt a second time.
fn send_checkpoint_request(handle: &str, text: &str, batch: &str) -> Result<()> {
    let mut args = vec![
        "terminal",
        "send",
        "--terminal",
        handle,
        "--text",
        text,
        "--enter",
        "--wait-submit",
        SUBMIT_WAIT_SECONDS,
    ];
    let mut reply = orca_reply(&args)?;
    let retry = match &reply {
        Err(failure) => failure.data["orchestrationRequestId"]
            .as_str()
            .filter(|id| {
                (1..=128).contains(&id.len())
                    && id.starts_with(|c: char| c.is_ascii_alphanumeric())
                    && id
                        .chars()
                        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.' | ':'))
            })
            .map(str::to_owned),
        Ok(_) => None,
    };
    if let Some(id) = &retry {
        args.extend(["--retry-request", id]);
        reply = orca_reply(&args)?;
    }
    let next = format!("Inspect the source terminal. If the request is in its prompt box, submit it; choose Retry once the agent has written the note. Retry adopts that note and never sends the request again. To give up run `orca-offload abandon {batch}`");
    let send = match reply {
        Ok(mut result) => result["send"].take(),
        Err(mut failure) if failure.result["send"]["accepted"] == false => {
            failure.result["send"].take()
        }
        Err(failure) => bail!(
            "{}. The checkpoint request may not have reached the source agent. {next}",
            failure.message.trim_end_matches('.')
        ),
    };
    ensure!(
        send["handle"] == handle && send["accepted"] == true,
        "source agent did not accept the checkpoint request; inspect its terminal, then run `orca-offload abandon {batch}` and prepare a new handoff"
    );
    let prompt = &send["prompt"];
    ensure!(
        prompt["stages"]
            .as_array()
            .is_some_and(|stages| stages.iter().any(|stage| stage == "turn_started")),
        "the checkpoint request reached the source terminal but no turn started within {SUBMIT_WAIT_SECONDS}s (observation: {}). {next}",
        clean(prompt["observation"].as_str().unwrap_or("none reported"))
    );
    Ok(())
}

fn checkpoint(
    config: &Value,
    item: &Value,
    dir: &Path,
    base: &str,
    warning: &mut Option<String>,
) -> Result<bool> {
    use std::os::unix::fs::OpenOptionsExt;
    let handle = string(item, "terminal")?;
    let source = Path::new(string(item, "source")?);
    let batch = abandon::batch_name(dir)?;
    let note = dir.join("handoff.md");
    let receipt = dir.join("close-confirmed.json");
    let intent = dir.join("close-requested.json");
    let inventory = source_terminals(item)?;
    let source_cleared = |rows: &[Value]| {
        rows.iter().all(|row| {
            row["handle"].as_str().is_some_and(|found| found != handle)
                && row["agentIdentity"].is_null()
        })
    };
    let later_session = format!("{} has a terminal or agent session after the reviewed session was closed. The reviewed snapshot was transferred unchanged; close that source session if it resumed the same task.", source.display());
    if receipt.exists() {
        let closed = load(&receipt)?;
        ensure!(
            closed["handle"] == handle && closed["ptyKilled"] == true && note.is_file(),
            "saved source close receipt is incomplete; nothing was transferred. Inspect the source, then run `orca-offload abandon {batch}`"
        );
        // The reviewed session is confirmed stopped and the snapshot is immutable.
        // A later session in the worktree cannot change what was approved.
        review::require_approval(dir, config, item)?;
        if !source_cleared(&inventory) {
            *warning = Some(later_session);
        }
        return Ok(true);
    }
    if intent.exists() {
        let requested = load(&intent)?;
        let running = inventory.iter().any(|row| {
            row["handle"] == requested["handle"]
                && ["ptyId", "incarnationId"].iter().all(|key| {
                    row[*key].as_str().is_some_and(|v| !v.is_empty())
                        && row[*key] == requested[*key]
                })
        });
        if !running {
            // Close was requested for the approved process and that process is
            // gone: the reply was lost, or the pane was restored as a new one.
            // Transfer only if the files still match what was reviewed.
            let binding = review::require_approval(dir, config, item)?;
            ensure!(
                binding["identity"] == requested,
                "saved close request does not match the reviewed session; nothing was transferred. Run `orca-offload abandon {batch}`"
            );
            review::unchanged_source(item, dir, base).with_context(|| format!("The reviewed source session is already closed. Run `orca-offload abandon {batch}` for its resume command, then prepare a new handoff"))?;
            save(
                &receipt,
                &json!({"handle":handle,"ptyKilled":true,"ptyStopVerdict":null,
                    "inferred":"reviewed terminal process absent after close request"}),
            )?;
            if !source_cleared(&inventory) {
                *warning = Some(later_session);
            }
            return Ok(true);
        }
    }
    let identity = source_agent(item, &inventory).map_err(|error| {
        anyhow::anyhow!("{error:#}. If its terminal was closed, run `orca-offload abandon {batch}` and prepare a new handoff")
    })?;
    if intent.exists() {
        ensure!(
            load(&intent)? == identity,
            "source identity changed after a prior close request; run `orca-offload abandon {batch}`"
        );
    }
    wait_for_source_idle(handle, 300_000)?;
    let restarted = format!("the agent in this terminal was restarted. Run `orca-offload abandon {batch}` and prepare a new handoff");
    ensure!(
        source_agent(item, &source_terminals(item)?)? == identity,
        "source session changed while waiting for it to become idle; {restarted}"
    );

    if dir.join("review-binding.json").exists() {
        if !dir.join("review-approved.json").exists() {
            return Ok(false);
        }
        let binding = review::require_approval(dir, config, item)?;
        ensure!(
            binding["identity"] == identity,
            "source session changed since checkpoint review; {restarted}"
        );
        review::unchanged_source(item, dir, base)?;
    } else {
        ensure!(
            !intent.exists(),
            "Previous checkpoint request result is unknown; inspect the source and run `orca-offload abandon {batch}` before requesting another checkpoint"
        );
        let requested = dir.join("checkpoint-requested.json");
        let body = dir.join("checkpoint-request.txt");
        let request = if requested.exists() || body.exists() {
            // A request was already sent and is never sent again. Adopt its note
            // when the same session wrote it after the earlier deadline.
            ensure!(
                requested.exists(),
                "Previous checkpoint request result is unknown; inspect the source and run `orca-offload abandon {batch}` before requesting another checkpoint"
            );
            let saved = load(&requested)?;
            ensure!(
                saved["identity"] == identity,
                "Previous checkpoint request went to a source session that is no longer running; run `orca-offload abandon {batch}` and prepare a new handoff"
            );
            let request = attempt_note(item, &saved)?;
            ensure!(
                request.symlink_metadata().is_ok(),
                "Previous checkpoint request was sent and is never sent again, but its note has not appeared at {}. If the agent is still working or waiting on a permission prompt, let it finish and choose Retry; otherwise run `orca-offload abandon {batch}` and prepare a new handoff",
                request.display()
            );
            request
        } else {
            let timeout = checkpoint_timeout()?;
            exclude_attempts(source)?;
            // A new in-worktree directory binds each attempt to a fresh note and permits
            // the normal workspace-write sandbox to produce it. Copy the note to durable
            // state. The directory outlives a timeout so a late note is not lost.
            let attempt = tempfile::Builder::new()
                .prefix(".orca-offload-")
                .tempdir_in(source)?
                .keep();
            let request = attempt.join("handoff.md");
            fs::write(&body, format!("At a safe stopping point stop your jobs. Write the goal, constraints, changes, tests, open issues and next action atomically to this exact absolute path: {}. End your turn.", request.display()))?;
            // Submit the request as the user's own prompt. Agents rightly refuse
            // instructions that arrive only inside a tool result, as an Orca mailbox
            // body does. The tui-idle wait above confirmed no prompt or permission
            // menu is pending, and Orca bracket-pastes agent prompts with Escape
            // bytes made inert. A refused/uncertain delivery is never resent here.
            save(&requested, &json!({"identity":identity,"path":request}))?;
            send_checkpoint_request(handle, &fs::read_to_string(&body)?, &batch)?;
            let deadline = Instant::now() + timeout;
            while request.symlink_metadata().is_err() {
                ensure!(
                    Instant::now() < deadline,
                    "checkpoint timed out after {}s; source terminal was left open. If the agent is still working or waiting on a permission prompt, let it finish and choose Retry: the note is adopted from {} and the request is never sent again. To give up run `orca-offload abandon {batch}`",
                    timeout.as_secs(),
                    request.display()
                );
                std::thread::sleep(Duration::from_millis(200));
            }
            request
        };
        wait_for_source_idle(handle, 300_000)?;
        let rewrite = format!("run `orca-offload abandon {batch}` and prepare a new handoff");
        let metadata = request.symlink_metadata()?;
        ensure!(
            metadata.is_file() && metadata.len() <= 64000,
            "expected a regular checkpoint note under 64 KB; {rewrite}"
        );
        let mut text = String::new();
        OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&request)?
            .take(64001)
            .read_to_string(&mut text)
            .map_err(|error| {
                if error.kind() == io::ErrorKind::InvalidData {
                    anyhow::anyhow!("checkpoint note is not valid UTF-8 text; {rewrite}")
                } else {
                    error.into()
                }
            })?;
        ensure!(
            !text.trim().is_empty() && text.len() <= 64000 && !text.contains('\0'),
            "invalid checkpoint: the note is empty, over 64 KB or contains NUL; {rewrite}"
        );
        let mut stable = NamedTempFile::new_in(dir)?;
        std::io::Write::write_all(&mut stable, text.as_bytes())?;
        stable.as_file().sync_all()?;
        stable.persist(&note)?;
        remove_attempt(item, dir);
        // Finish the exact archive, including quota and integrity checks, while the
        // source session can still recover from a snapshot or local disk failure.
        let staged_archive = NamedTempFile::new_in(dir)?;
        snapshot(item, base, &text, staged_archive.path())?;
        check_outgoing(staged_archive.path())?;
        staged_archive.persist(dir.join("snapshot.zip"))?;
        review::prepare(dir, &identity, config, item)?;
        return Ok(false);
    }
    validate_source(item)?;
    if config.get("orca_environment").is_some() {
        // Last point where a full receiver costs nothing: the upload reserves
        // its quota only after this close.
        let size = fs::metadata(dir.join("snapshot.zip")).map(|m| m.len()).ok();
        pairing::require_capacity(config, size)?;
    }
    // The full comparison above can take minutes on a large repository. Look
    // once more, cheaply, so a prompt given meanwhile is not killed mid-turn
    // and its edits are not silently left behind.
    wait_for_source_idle(handle, 30_000).with_context(|| format!("The source agent is working again after approval; source left open and nothing transferred. Let it finish, then choose Retry. If it changed files, run `orca-offload abandon {batch}` and prepare a new handoff"))?;
    review::still_matches(item, dir)?;
    ensure!(
        source_agent(item, &source_terminals(item)?)? == identity,
        "source session changed before close; {restarted}"
    );
    save(&intent, &identity)?;
    let unconfirmed = format!("Inspect the source terminal, then choose Retry: a reviewed session that is gone is treated as closed. To give up run `orca-offload abandon {batch}`");
    let result = orca(&["terminal", "close", "--terminal", handle])
        .with_context(|| format!("The source close reply was lost. {unconfirmed}"))?;
    let close = &result["close"];
    ensure!(
        close["handle"] == handle
            && close["ptyKilled"] == true
            && close["ptyStopVerdict"].is_null(),
        "source PTY stop is unconfirmed. {unconfirmed}"
    );
    save(&receipt, close)?;
    // The stop is confirmed and recorded. A pane Orca restored afterwards is a new
    // process; failing here would strand a closed source with nothing transferred.
    if !source_terminals(item).is_ok_and(|rows| source_cleared(&rows)) {
        *warning = Some(later_session);
    }
    Ok(true)
}
/// Refuses a tree the destination cannot hold, or a destination helper too old
/// to say. Records a pass so a later resume need not ask again.
fn destination_preflight(c: &Value, item: &Value, s: &mut Value) -> Result<()> {
    if let Some(record) = s.as_object_mut() {
        record.remove("preflight");
    }
    if s["destination_capabilities"].is_null() {
        // Queued by a helper that predates the capability report.
        s["destination_capabilities"] = base(c, item)?.1;
    }
    safety::fits_destination(item, &s["destination_capabilities"], string(s, "base")?)?;
    s["preflight"] = json!("passed");
    Ok(())
}
fn work(batch: &Path, queued: bool) -> Result<()> {
    let worker_lock = OpenOptions::new()
        .create(true)
        .append(true)
        .open(batch.join("worker.lock"))?;
    let request = if queued {
        // Only detached workers wait. The interactive caller has already saved
        // its request and returned; independent batches use different locks.
        worker_lock.lock_exclusive()?;
        let _requests = lock(&batch.join("worker-request.lock"))?;
        let requested = load(&batch.join("worker-request.json"))?;
        valid_id(string(&requested, "id")?)?;
        let claimed = batch.join("worker-claimed.json");
        if claimed.exists() && load(&claimed)?["id"] == requested["id"] {
            return Ok(());
        }
        // Claim before any work, not after: surviving waiters must not replay
        // a pass whose effects became uncertain when its worker died.
        save(&claimed, &json!({"id":requested["id"],"finished":false}))?;
        Some(requested)
    } else {
        // Keep the internal one-pass diagnostic entry point nonblocking.
        match FileExt::try_lock_exclusive(&worker_lock) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => return Ok(()),
            Err(error) => return Err(error.into()),
        }
        None
    };
    ensure!(
        !batch.join("abandoned.json").exists(),
        "batch has been abandoned"
    );
    let c = load(&batch.join("config.json"))?;
    for item in list(&c, "workspaces")? {
        let transfer = valid_id(string(item, "id")?)?;
        let dir = batch.join(transfer);
        fs::create_dir_all(&dir)?;
        let record = dir.join("state.json");
        let mut s = if record.exists() {
            load(&record)?
        } else {
            json!({"phase":"queued"})
        };
        if matches!(s["phase"].as_str(), Some("launched" | "review-declined")) {
            continue;
        }
        // This pass holds the batch, so whatever an upload left here belongs
        // to a worker that is gone.
        progress::clear(&dir);
        let result = (|| -> Result<()> {
            review::recover_legacy(&dir, &c, item, &mut s)?;
            if dir.join("review-binding.json").exists() {
                review::verify_target(&dir, &c, item)?;
            }
            if s["phase"] == "awaiting-review-closed" {
                if !dir.join("review-approved.json").exists() {
                    return Ok(());
                }
                review::require_approval(&dir, &c, item)?;
                // The old helper already closed the source. Never recapture its
                // current files or issue another close during archive recovery.
                s["phase"] = json!("snapshotted");
            }
            if s["phase"] == "queued" {
                let (known, capabilities) = base(&c, item)?;
                s["base"] = json!(known);
                s["destination_capabilities"] = capabilities;
                s["phase"] = json!("checkpointing");
                save(&record, &s)?;
            }
            if matches!(
                s["phase"].as_str(),
                Some("checkpointing" | "awaiting-review")
            ) {
                validate_source(item)?;
                // The source is open and its tree can still change: check every pass.
                destination_preflight(&c, item, &mut s)?;
                check_destination_agent(&c, item, &mut s)?;
                let mut warning = None;
                let closed = checkpoint(&c, item, &dir, string(&s, "base")?, &mut warning)?;
                if let Some(warning) = warning {
                    s["source_warning"] = json!(warning);
                }
                if !closed {
                    s["phase"] = json!("awaiting-review");
                    s["next_step"] = json!(format!("On the source, choose Review checkpoints or run orca-offload review {}. Source remains open; nothing has been transferred.", batch.file_name().unwrap().to_string_lossy()));
                    if let Some(obj) = s.as_object_mut() {
                        obj.remove("error");
                    }
                    return Ok(());
                }
                if let Some(record) = s.as_object_mut() {
                    record.remove("next_step");
                    record.remove("error");
                }
                s["phase"] = json!("checkpointed");
                save(&record, &s)?;
            }
            let p = dir.join("snapshot.zip");
            if s["phase"] == "checkpointed" {
                if !p.is_file() {
                    // Resume a checkpoint produced by an older helper.
                    snapshot(
                        item,
                        string(&s, "base")?,
                        &fs::read_to_string(dir.join("handoff.md"))?,
                        &p,
                    )?;
                    check_outgoing(&p)?;
                }
                s["bytes"] = json!(p.metadata()?.len());
                s["phase"] = json!("snapshotted");
                // Abandon reads this: until the upload is attempted, the
                // destination cannot have launched anything for this transfer.
                s["transfer"] = json!("not-started");
                save(&record, &s)?;
            }
            if s["preflight"] != "passed" {
                // A batch an older helper left past the checkpoint never ran the
                // preflight. Its source is closed, so its tree is what was captured.
                destination_preflight(&c, item, &mut s)?;
                save(&record, &s)?;
            }
            let started = Instant::now();
            review::require_approval(&dir, &c, item)?;
            s["transfer"] = json!("started");
            save(&record, &s)?;
            let checksum = hash(File::open(&p)?)?;
            let snapshot = File::open(&p)?;
            let mut upload = progress::Recorder::start(&dir, snapshot.metadata()?.len());
            let reply = remote_with(
                &c,
                &[
                    "_receive",
                    transfer,
                    string(item, "remote_repo_id")?,
                    string(item, "remote_repo_path")?,
                    &checksum,
                ],
                Some(snapshot),
                &mut upload,
            );
            // The live figures end with the request, whatever its outcome; a
            // completed upload keeps its totals.
            if let Some(totals) = upload.finish() {
                s["upload_bytes"] = json!(totals.bytes);
                s["upload_seconds"] = json!(totals.seconds);
                s["upload_bytes_per_second"] = json!(totals.bytes_per_second());
            }
            if reply
                .as_ref()
                .is_err_and(|error| abandon::receive_never_ran(&c, error))
            {
                s["transfer"] = json!("not-started");
            }
            let r: Value = serde_json::from_slice(&reply?)?;
            ensure!(r["phase"] == "launched", "missing launch acknowledgement");
            s["workspace"] = r["workspace"].clone();
            s["worktree_id"] = r["worktree_id"].clone();
            s["path"] = r["path"].clone();
            for key in ["branch", "source_branch"] {
                if !r[key].is_null() {
                    s[key] = r[key].clone();
                }
            }
            s["phase"] = json!("launched");
            s["upload_restore_launch_seconds"] = json!(started.elapsed().as_secs_f64());
            if let Some(obj) = s.as_object_mut() {
                obj.remove("error");
                obj.remove("next_step");
            }
            Ok(())
        })();
        if let Err(e) = &result {
            s["error"] = json!(clean(&format!("{e:#}")));
            // Advice saved for an earlier state is stale once a pass fails;
            // the error names its own next step.
            if let Some(record) = s.as_object_mut() {
                record.remove("next_step");
            }
        }
        save(&record, &s)?;
        // Only now that the error is on disk may the destination drop its copy.
        if let Err(e) = &result {
            pairing::release_reported(e);
        }
    }
    if let Some(request) = request {
        save(
            &batch.join("worker-claimed.json"),
            &json!({"id":request["id"],"finished":true}),
        )?;
    }
    Ok(())
}
fn spawn(batch: &Path) -> Result<()> {
    // This short lock never spans a batch pass. Requests arriving during an
    // active pass remain newer than its claim, including at the exit boundary.
    {
        let _requests = lock(&batch.join("worker-request.lock"))?;
        save(&batch.join("worker-request.json"), &json!({"id":id()}))?;
    }
    let log = OpenOptions::new()
        .create(true)
        .append(true)
        .open(batch.join("worker.log"))?;
    let mut cmd = Command::new(env::current_exe()?);
    executables::worker_prefix(&mut cmd);
    cmd.arg("_worker-queued")
        .arg(batch)
        .stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log);
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() == -1 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        });
    }
    cmd.spawn().context("worker request was saved but could not be started; inspect batch status and explicitly retry")?;
    Ok(())
}
fn probe_speed(n: u64, send: impl FnOnce(File) -> Result<Vec<u8>>) -> Result<f64> {
    let mut probe = tempfile::tempfile()?;
    io::copy(&mut File::open("/dev/urandom")?.take(n), &mut probe)?;
    ensure!(
        probe.metadata()?.len() == n,
        "could not generate full probe"
    );
    std::io::Seek::rewind(&mut probe)?;
    let start = Instant::now();
    let count = String::from_utf8(send(probe)?)?;
    ensure!(count.trim() == n.to_string(), "invalid probe reply");
    Ok(n as f64 / start.elapsed().as_secs_f64())
}
// `terminals` is the source terminal inventory the picker already fetched for
// this selection, passed along so Preview does not ask Orca for it again. It is
// `Some` only for the single current-workspace selection, whose list was read
// with the same arguments Preview would use.
fn preview(c: &Value, terminals: Option<&[Value]>) -> Result<()> {
    println!("Preview does not include the agent's checkpoint. After queuing, choose Review checkpoints on the source to approve the actual note before source close or transfer.");
    let tmp = tempdir()?;
    // Two full windows on the paired transport; SSH amortizes startup over 2 MiB.
    let n = if c.get("orca_environment").is_some() {
        pairing::PREVIEW_BYTES
    } else {
        2 * 1024 * 1024
    };
    let speed = probe_speed(n, |probe| remote(c, &["_probe"], Some(probe)))?;
    println!("Destination: {}", clean(destination(c)?));
    let mut total = 0;
    for item in list(c, "workspaces")? {
        let rows = match terminals {
            Some(rows) => rows.to_vec(),
            None => source_terminals(item)?,
        };
        source_agent(item, &rows)?;
        // Preview runs before any batch exists, so its pass is not recorded;
        // the queued worker checks again in its own pass.
        check_destination_agent(c, item, &mut json!({}))?;
        println!("Agent: {}", workspace_agent(item)?);
        println!(
            "Registered server repository: {}",
            clean(string(item, "remote_repo_path")?)
        );
        let p = tmp.path().join("preview.zip");
        let (known, capabilities) = base(c, item)?;
        safety::fits_destination(item, &capabilities, &known)?;
        let head = g(Path::new(string(item, "source")?), &["rev-parse", "HEAD"])?;
        let excluded = snapshot(item, &known, "Preview only", &p)?;
        picker::changes(item)?;
        check_outgoing(&p)?;
        if known == head {
            println!("Git history: destination already contains {head}");
        } else {
            println!("Git history range: {known}..{head}");
        }
        let size = p.metadata()?.len();
        total += size;
        println!(
            "{}: {size} bytes, ~{:.2}s transfer",
            clean(string(item, "source")?),
            size as f64 / speed
        );
        if !excluded.is_empty() {
            println!("  Untracked files excluded: {excluded:?}");
        }
        let submodules = initialized_submodules(Path::new(string(item, "source")?))?;
        if !submodules.is_empty() {
            println!(
                "  Submodules at recorded commits, initialized on the destination: {submodules:?}"
            );
        }
    }
    println!(
        "Batch: {total} bytes at {:.1} MB/s, ~{:.2}s transfer",
        speed / 1e6,
        total as f64 / speed
    );
    Ok(())
}
fn validate_cli(cmd: &str, values: &[String]) -> Result<()> {
    let valid = match cmd {
        "mobile-host"
        | "mobile-actions"
        | "hosts"
        | "doctor"
        | "create-test-workspace"
        | "pair" => true,
        "probe" => {
            values.len() == 1
                && values[0]
                    .parse::<u64>()
                    .is_ok_and(|n| (1..=MAX_UPLOAD_BYTES).contains(&n))
        }
        "pick" => values.len() == 3,
        "install-helpers" => values.len() == 1 || (values.len() == 3 && values[1] == "--revision"),
        "offload-here" => values.is_empty() || values == ["--follow"],
        "session-context" => values.is_empty() || values == ["--vibe"],
        "agents" => values == ["install"] || values == ["remove"],
        "setup" | "start-selected" | "_repos" | "--revision" | "--version" | "--help" | "-h"
        | "_probe" | "_paired-doctor" => values.is_empty(),
        "preview" | "start" | "_worker" | "_worker-queued" => {
            values.len() == 1 && !values[0].starts_with('-')
        }
        "_base" => values.len() == 3,
        "_clone" => values.len() == 2,
        "_agent-doctor" => values.len() == 1 && agents::supported(&values[0]),
        "_receive" => values.len() == 4,
        "abandon" => {
            valid_id(values.first().map(String::as_str).unwrap_or_default()).is_ok()
                && (values.len() == 1 || (values.len() == 2 && values[1] == "--force"))
        }
        "_abandon-transfer" => {
            values.len() == 2
                && valid_id(&values[0]).is_ok()
                && matches!(values[1].as_str(), "check" | "commit")
        }
        "retry" | "review" => {
            values.len() <= 1 && values.iter().all(|value| valid_id(value).is_ok())
        }
        "status" => {
            let mut ids = 0;
            let mut flags = 0;
            for value in values {
                if value == "--json" {
                    flags += 1;
                } else {
                    valid_id(value)?;
                    ids += 1;
                }
            }
            ids <= 1 && flags <= 1
        }
        _ => bail!("unknown command: {cmd}"),
    };
    ensure!(
        valid,
        "invalid arguments for {cmd}; run orca-offload --help"
    );
    Ok(())
}

fn check_keys(object: &Value, allowed: &[&str], label: &str) -> Result<()> {
    for key in object
        .as_object()
        .with_context(|| format!("{label} must be an object"))?
        .keys()
    {
        ensure!(
            allowed.contains(&key.as_str()),
            "unknown {label} field: {key}"
        );
    }
    Ok(())
}

fn config_string<'a>(v: &'a Value, key: &str) -> Result<&'a str> {
    let text = string(v, key)?;
    ensure!(
        !text.trim().is_empty() && !text.contains('\0'),
        "invalid {key}"
    );
    Ok(text)
}

fn destination(c: &Value) -> Result<&str> {
    string(
        c,
        if c.get("orca_environment").is_some() {
            "orca_environment"
        } else {
            "ssh_host"
        },
    )
}

fn validate_config(c: &Value) -> Result<()> {
    check_keys(
        c,
        &[
            "ssh_host",
            "remote_script",
            "remote_binary",
            "orca_environment",
            "orca_receiver",
            "destination_name",
            "workspaces",
        ],
        "config",
    )?;
    if c.get("orca_environment").is_some() {
        pairing::validate_saved_host(c)?;
    } else {
        ensure!(
            c.get("orca_receiver").is_none(),
            "orca_receiver needs orca_environment"
        );
        let host = config_string(c, "ssh_host")?;
        ensure!(
            host == "local-test" || doctor::valid_target(host),
            "invalid ssh_host"
        );
        let binary_key = match (c.get("remote_binary"), c.get("remote_script")) {
            (Some(_), None) => "remote_binary",
            (None, Some(_)) => "remote_script",
            _ => bail!("supply exactly one remote_binary or remote_script"),
        };
        config_string(c, binary_key)?;
    }
    let items = list(c, "workspaces")?;
    ensure!(!items.is_empty(), "empty batch");
    for item in items {
        check_keys(
            item,
            &[
                "source",
                "terminal",
                "remote_repo_id",
                "remote_repo_path",
                "include_untracked",
                "agent",
            ],
            "workspace",
        )?;
        workspace_agent(item)?;
        for key in ["source", "terminal", "remote_repo_id", "remote_repo_path"] {
            config_string(item, key)?;
        }
        valid_repo_id(string(item, "remote_repo_id")?)?;
        if item.get("include_untracked").is_some() {
            let mut seen = std::collections::HashSet::new();
            for entry in list(item, "include_untracked")? {
                let name = entry.as_str().context("invalid untracked filename")?;
                safe_relative(name)?;
                ensure!(
                    !name.contains('\0') && seen.insert(name),
                    "invalid or repeated untracked filename: {name}"
                );
            }
        }
    }
    Ok(())
}

fn queue_or_preview(mut c: Value, dry_run: bool) -> Result<Option<String>> {
    let state = state()?;
    let batches = state.join("batches");
    validate_config(&c)?;
    let mut paths = std::collections::HashSet::new();
    let items = c["workspaces"]
        .as_array_mut()
        .context("missing workspaces")?;
    ensure!(!items.is_empty(), "empty batch");
    for item in items {
        let src = Path::new(string(item, "source")?).canonicalize()?;
        ensure!(paths.insert(src.clone()), "duplicate workspace");
        item["source"] = json!(src);
        item["id"] = json!(id());
    }
    // Record the destination's display name in the batch, so `session-context`
    // at every agent session start reads it here instead of asking `orca host
    // list`. The cached answer that validated the environment is reused.
    if let Some(environment) = c.get("orca_environment").and_then(Value::as_str) {
        if let Some(name) = pairing::environment_name(environment) {
            c["destination_name"] = json!(name);
        }
    }
    if dry_run {
        return preview(&c, None).map(|()| None);
    }
    fs::create_dir_all(&batches)?;
    let _lock = lock(&state.join("batches.lock"))?;
    for entry in fs::read_dir(&batches)? {
        let dir = entry?.path();
        let config = dir.join("config.json");
        if !config.is_file() || dir.join("abandoned.json").is_file() {
            continue;
        }
        for old in list(&load(&config)?, "workspaces")? {
            if paths.contains(Path::new(string(old, "source")?)) {
                let transfer = dir.join(valid_id(string(old, "id")?)?);
                let r = transfer.join("state.json");
                let previous = if r.exists() { load(&r)? } else { Value::Null };
                // Refusal is terminal for this item, including in a mixed batch.
                // It cannot strand an open source behind another completed item.
                // A fresh handoff verifies a live agent again, so this holds
                // even when the declined item's source close was requested.
                let declined = previous["phase"] == "review-declined"
                    && transfer.join("review-declined.json").is_file();
                let owner = dir.file_name().and_then(|n| n.to_str()).unwrap_or("?");
                ensure!(
                    previous["phase"] == "launched" || declined,
                    "existing batch owns this workspace: {} (phase {}). Follow it with `orca-offload status {owner}`. If it will not finish, `orca-offload abandon {owner}` releases the workspace; abandon refuses when the destination may already have launched the agent.",
                    dir.display(),
                    clean(previous["phase"].as_str().unwrap_or("queued"))
                );
            }
        }
    }
    let name = id();
    let batch = batches.join(&name);
    fs::create_dir(&batch)?;
    // A Preview that ran in this process already paid for the destination agent
    // check. Record its pass in the workspace's state, like `_base` does, so the
    // worker's checkpointing pass can drop its repeat; the awaiting-review pass,
    // which runs last before the source terminal is closed, still runs its own.
    if let Ok(dest) = destination(&c) {
        for item in list(&c, "workspaces")? {
            let agent = workspace_agent(item)?;
            if let Some(at) = agent_doctor_pass_at(dest, agent) {
                let transfer = batch.join(valid_id(string(item, "id")?)?);
                fs::create_dir_all(&transfer)?;
                save(
                    &transfer.join("state.json"),
                    &json!({"phase":"queued", "agent_doctor_pass":
                        {"agent":agent, "destination":dest, "at":at}}),
                )?;
            }
        }
    }
    save(&batch.join("config.json"), &c)?;
    File::open(&batches)?.sync_all()?;
    save(&state.join("latest.json"), &json!(name))?;
    spawn(&batch)?;
    println!("Queued batch {name}");
    eprintln!("Check progress with `orca-offload status {name}`. At awaiting-review, choose Review checkpoints on the source or run `orca-offload review {name}`. Only explicit checkpoint approval permits source close and transfer. A handoff is complete when every workspace reports launched. An error needs attention.");
    Ok(Some(name))
}

/// Each workspace's saved state, as Status reports it.
fn batch_rows(dir: &Path) -> Result<Vec<Value>> {
    let c = load(&dir.join("config.json"))?;
    let mut rows = Vec::new();
    for item in list(&c, "workspaces")? {
        let transfer = dir.join(valid_id(string(item, "id")?)?);
        let p = transfer.join("state.json");
        let mut r = if p.exists() {
            load(&p)?
        } else {
            json!({"phase":"queued"})
        };
        progress::attach(&mut r, &transfer);
        r["source"] = item["source"].clone();
        mobile::add_destination(&mut r, &c)?;
        rows.push(r);
    }
    Ok(rows)
}

fn main_command() -> Result<()> {
    unsafe {
        libc::umask(0o077);
    }
    let mut args: Vec<String> = env::args().skip(1).collect();
    executables::enter(&mut args)?;
    let cmd = args.first().map(String::as_str).unwrap_or("--help");
    validate_cli(cmd, args.get(1..).unwrap_or_default())?;
    if cmd == "--version" {
        let revision = setup::revision();
        match option_env!("ORCA_OFFLOAD_RELEASE_TAG").filter(|tag| !tag.is_empty()) {
            Some(tag) => println!("orca-offload {tag} ({revision})"),
            None => println!("orca-offload {revision}"),
        }
        return Ok(());
    }
    let arg = || args.get(1).map(String::as_str).context("missing argument");
    let state = state()?;
    let batches = state.join("batches");
    match cmd {
        "--help" | "-h" => println!(
            "orca-offload --version | --revision | pair ENVIRONMENT ABS_RECEIVER_DIRECTORY | pair --clear | probe BYTES | setup | offload-here [--follow] | session-context [--vibe] | agents install|remove | mobile-actions [--install|--json] | mobile-host SSH_ALIAS PHONE_HOST_ID | hosts [--json|pick|map|add] | doctor SSH_TARGET [--json] | doctor --paired [--fix] [--json] | install-helpers SSH_TARGET [--revision SHA] | create-test-workspace [REPO_ID] [--agent codex|claude|mistral-vibe] | pick SSH_TARGET REMOTE_BINARY CONFIG | start-selected | preview CONFIG | start CONFIG | review [ID] | status [ID] [--json] | retry [ID] | abandon ID [--force]"
        ),
        "--revision" => println!("{}", setup::revision()),
        "pair" => pairing::pair(&args[1..])?,
        "probe" => {
            let c = pairing::saved()?.context("choose a paired destination with orca-offload pair first")?;
            let n = arg()?.parse()?;
            println!("{n} bytes at {:.0} bytes/s", probe_speed(n, |file| pairing::probe(&c, file))?);
        }
        "_paired-doctor" => println!("{}", doctor::destination_report()),
        "_agent-doctor" => println!("{}", doctor::agent_report(arg()?)?),
        "mobile-actions" => mobile::run(&args[1..])?,
        "mobile-host" => mobile::bind(&args[1..])?,
        "hosts" => hosts::dispatch(&args[1..])?,
        "doctor" => doctor::cli(&args[1..])?,
        "install-helpers" => setup::install(&args[1..])?,
        "setup" => setup::run()?,
        "offload-here" => setup::offload_here(&args[1..])?,
        "session-context" => context::run(&args[1..])?,
        "agents" => agent_plugins::run(&args[1..])?,
        "start-selected" => setup::start()?,
        "pick" => picker::run(&args[1..])?,
        "_repos" => picker::print_repos()?,
        "_clone" => clone::run(&args[1..])?,
        "create-test-workspace" => println!("{}", serde_json::to_string_pretty(&rehearsal::run(&args[1..])?)?),
        "_probe" => println!("{}", io::copy(&mut io::stdin().lock(), &mut io::sink())?),
        "_base" => {
            let p = Path::new(arg()?);
            let repo_id = args.get(2).context("missing registered repository ID")?;
            let head = args.get(3).context("missing source commit ID")?;
            ensure!(valid_commit_id(head), "invalid source commit ID");
            let selected = orca(&["repo", "show", "--repo", &format!("id:{repo_id}")])?;
            let registered = string(&selected["repo"], "path")?;
            ensure!(
                p.canonicalize()? == Path::new(registered).canonicalize()?,
                "registered repository path mismatch"
            );
            println!(
                "{}",
                json!({"head":g(p,&["rev-parse","HEAD"])?, "origin":transfer_origin(p)?,
                       "capabilities":safety::capabilities(p)?,
                       "hasSourceHead":g(p,&["cat-file","-e",&format!("{head}^{{commit}}")]).is_ok()})
            );
        }
        "_receive" => println!("{}", receive(&args[1..])?),
        "_worker" => work(Path::new(arg()?), false)?,
        "_worker-queued" => work(Path::new(arg()?), true)?,
        "preview" | "start" => {
            let c = load(Path::new(arg()?))?;
            queue_or_preview(c, cmd == "preview")?;
        }
        "abandon" => abandon::run(&state, &args[1..])?,
        "_abandon-transfer" => println!("{}", abandon::destination_transfer(&args[1..])?),
        "retry" | "status" | "review" => {
            let name = match args[1..].iter().find(|a| a.as_str() != "--json") {
                Some(x) => x.clone(),
                None => load(&state.join("latest.json"))?
                    .as_str()
                    .context("invalid latest batch")?
                    .into(),
            };
            let dir = batches.join(valid_id(&name)?);
            let abandoned = dir.join("abandoned.json").try_exists()?;
            if cmd == "review" {
                return review::run(&dir);
            }
            if cmd == "retry" {
                ensure!(!abandoned, "batch has been abandoned");
                spawn(&dir)?;
                println!("Queued retry for {name}");
                return Ok(());
            }
            let rows = batch_rows(&dir)?;
            let v = json!({"batch_id":name,"abandoned":abandoned,"workspaces":rows});
            if args.iter().any(|x| x == "--json") {
                println!("{v}");
            } else {
                println!("{}", serde_json::to_string_pretty(&v)?);
            }
        }
        _ => bail!("unknown command: {cmd}"),
    }
    Ok(())
}
/// The user declined at a prompt. Nothing was saved or transferred, so this is
/// reported plainly and exits successfully rather than as a failure.
#[derive(Debug)]
pub(crate) struct Cancelled;

impl std::fmt::Display for Cancelled {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Cancelled. Nothing was selected or transferred.")
    }
}

impl std::error::Error for Cancelled {}

#[cfg(test)]
#[path = "src/boundary_tests.rs"]
mod boundary_tests;

fn main() {
    if let Err(e) = main_command() {
        if e.downcast_ref::<Cancelled>().is_some() {
            eprintln!("{e}");
            return;
        }
        eprintln!("{}", clean(&format!("{e:#}")));
        // A direct command has no batch record; the terminal is its report.
        pairing::release_reported(&e);
        std::process::exit(1);
    }
}
