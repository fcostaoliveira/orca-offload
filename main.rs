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
use zip::{write::FileOptions, ZipArchive, ZipWriter};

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
    Ok(PathBuf::from(env::var("HOME")?).join(".orca-offload"))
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
        String::from_utf8_lossy(&r.stderr)
    );
    Ok(r.stdout)
}
fn git(root: &Path, args: &[&str]) -> Command {
    let mut c = Command::new("git");
    c.arg("-C").arg(root).args(args);
    c
}
fn g(root: &Path, args: &[&str]) -> Result<String> {
    Ok(String::from_utf8(output(&mut git(root, args))?)?
        .trim_end()
        .to_owned())
}
fn orca(args: &[&str]) -> Result<Value> {
    let reply = Command::new(env::var_os("ORCA_BIN").unwrap_or_else(|| "orca".into()))
        .args(args)
        .arg("--json")
        .output()?;
    let parsed = serde_json::from_slice::<Value>(&reply.stdout);
    if !reply.status.success() {
        let stderr = String::from_utf8_lossy(&reply.stderr);
        let message = parsed
            .as_ref()
            .ok()
            .and_then(|v| v["error"]["message"].as_str());
        bail!(
            "Orca {} failed ({}): {}",
            args[0],
            reply.status,
            message.unwrap_or(stderr.trim())
        );
    }
    let mut envelope = parsed.context("invalid Orca CLI JSON response")?;
    ensure!(
        envelope["ok"] == true,
        "Orca CLI returned an unsuccessful response"
    );
    ensure!(
        envelope["result"].is_object(),
        "Orca CLI response has no result object"
    );
    Ok(envelope["result"].take())
}
fn hash(mut r: impl Read) -> Result<String> {
    let mut h = Sha256::new();
    io::copy(&mut r, &mut h)?;
    Ok(format!("{:x}", h.finalize()))
}
fn remote(c: &Value, args: &[&str], input: Option<File>) -> Result<Vec<u8>> {
    let host = string(c, "ssh_host")?;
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
        let mut cmd = Command::new("ssh");
        cmd.args([
            "-o",
            "BatchMode=yes",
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
    cmd.stdin(input.map(Stdio::from).unwrap_or_else(Stdio::null));
    output(&mut cmd)
}
fn base(c: &Value, item: &Value) -> Result<String> {
    let v: Value = serde_json::from_slice(&remote(
        c,
        &[
            "_base",
            string(item, "remote_repo_path")?,
            string(item, "remote_repo_id")?,
        ],
        None,
    )?)?;
    ensure!(
        v["origin"]
            == g(
                Path::new(string(item, "source")?),
                &["remote", "get-url", "origin"]
            )?,
        "origin mismatch"
    );
    Ok(string(&v, "head")?.into())
}
fn diff(root: &Path, staged: bool, to: &Path) -> Result<()> {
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
    cmd.stdout(File::create(to)?);
    output(&mut cmd)?;
    Ok(())
}
fn safe_relative(name: &str) -> Result<()> {
    let p = Path::new(name);
    ensure!(
        !name.is_empty()
            && p.components()
                .all(|x| matches!(x,Component::Normal(s) if !s.eq_ignore_ascii_case(".git"))),
        "invalid file path"
    );
    Ok(())
}
fn add_file(z: &mut ZipWriter<File>, name: &str, p: &Path) -> Result<()> {
    z.start_file(
        name,
        FileOptions::default().compression_method(zip::CompressionMethod::Deflated),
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
        g(root, &["ls-files", "--unmerged"])?.is_empty()
            && !g(root, &["ls-files", "--stage"])?
                .lines()
                .any(|s| s.starts_with("160000 ")),
        "unsupported submodule or unmerged index"
    );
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

fn untracked_selection(item: &Value, root: &Path) -> Result<(Vec<String>, Vec<String>)> {
    let raw = String::from_utf8(output(&mut git(
        root,
        &["ls-files", "--others", "--exclude-standard", "-z"],
    ))?)?;
    let mut available: std::collections::BTreeSet<&str> = raw.split_terminator('\0').collect();
    let mut files = Vec::new();
    if let Some(value) = item.get("include_untracked") {
        for entry in value
            .as_array()
            .context("include_untracked must be an array")?
        {
            let name = entry.as_str().context("invalid filename")?;
            safe_relative(name)?;
            ensure!(available.remove(name), "absent or ignored: {name}");
            let p = root.join(name);
            ensure!(
                p.is_file() && p.canonicalize()? == p,
                "expected regular file: {name}"
            );
            files.push(name.to_owned());
        }
    }
    Ok((files, available.into_iter().map(String::from).collect()))
}

fn snapshot(item: &Value, base: &str, note: &str, to: &Path) -> Result<Vec<String>> {
    validate_source(item)?;
    let root = Path::new(string(item, "source")?);
    let tmp = tempdir()?;
    let head = g(root, &["rev-parse", "HEAD"])?;
    let origin = g(root, &["remote", "get-url", "origin"])?;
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
        entries.push(json!({"name":name,"mode":p.metadata()?.permissions().mode() & 0o777,"sha256":hash(File::open(&p)?)?}));
        add_file(&mut z, &format!("files/{n}"), &p)?;
    }
    if head != base {
        let p = tmp.path().join("bundle");
        let negative = format!("^{base}");
        let mut cmd = git(root, &["bundle", "create", path(&p)?, "HEAD"]);
        if g(root, &["cat-file", "-e", &format!("{base}^{{commit}}")]).is_ok()
            && !g(root, &["rev-list", "--max-count=1", "HEAD", &negative])?.is_empty()
        {
            cmd.arg(negative);
        }
        output(&mut cmd)?;
        add_file(&mut z, "commits.bundle", &p)?;
    }
    z.start_file("manifest.json", FileOptions::default())?;
    serde_json::to_writer(
        &mut z,
        &json!({"head":head,"origin":origin,"base":base,"note":note,"untracked":entries}),
    )?;
    z.finish()?.sync_all()?;
    Ok(excluded)
}
fn extract(z: &mut ZipArchive<File>, name: &str, p: &Path) -> Result<()> {
    io::copy(&mut z.by_name(name)?, &mut File::create(p)?)?;
    Ok(())
}
fn restore(root: &Path, dir: &Path, z: &mut ZipArchive<File>, m: &Value) -> Result<()> {
    let head = string(m, "head")?;
    ensure!(
        [40, 64].contains(&head.len()) && head.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid head"
    );
    if z.file_names().any(|x| x == "commits.bundle") {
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
            let mut cmd = git(root, &["apply"]);
            if staged {
                cmd.arg("--index");
            }
            output(cmd.arg("--").arg(&p))?;
        }
    }
    for (name, staged) in [("staged.patch", true), ("unstaged.patch", false)] {
        let p = dir.join("verify");
        diff(root, staged, &p)?;
        ensure!(
            hash(File::open(p)?)? == hash(File::open(dir.join(name))?)?,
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
            g(root, &["ls-files", "--", name])?.is_empty(),
            "tracked file collision"
        );
        let mut temp = NamedTempFile::new_in(p.parent().context("missing parent")?)?;
        io::copy(&mut z.by_name(&format!("files/{n}"))?, &mut temp)?;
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
    let dir = state()?.join("incoming").join(valid_id(transfer)?);
    fs::create_dir_all(&dir)?;
    let _lock = lock(&dir.join("lock"))?;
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
            io::copy(&mut io::stdin(), &mut io::sink())?;
            return Ok(s);
        }
        ensure!(
            s["phase"] == "prepared",
            "Previous {} result is unknown",
            string(&s, "phase")?
        );
    }
    let mut archive = NamedTempFile::new_in(&dir)?;
    io::copy(&mut io::stdin().lock(), &mut archive)?;
    ensure!(
        hash(File::open(archive.path())?)? == *checksum,
        "Incomplete or mismatched upload"
    );
    let mut z = ZipArchive::new(File::open(archive.path())?)?;
    let m: Value = serde_json::from_reader(z.by_name("manifest.json")?.take(8 << 20))?;
    ensure!(
        m["origin"] == g(repo_path, &["remote", "get-url", "origin"])?,
        "origin mismatch"
    );
    let name = format!("offload-{}", &transfer[..16]);
    if s.is_null() {
        s = json!({"phase":"creating","sha256":checksum,"repo_id":repo,"repo_path":repo_path,"workspace":name});
        save(&record, &s)?;
        orca(&[
            "worktree",
            "create",
            "--repo",
            &format!("id:{repo}"),
            "--name",
            &name,
            "--setup",
            "skip",
        ])?;
        let row = orca(&["worktree", "show", "--worktree", &format!("name:{name}")])?;
        let root =
            Path::new(string(row.get("worktree").unwrap_or(&row), "path")?).canonicalize()?;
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
    restore(&root, &dir, &mut z, &m)?;
    s["phase"] = json!("launching");
    save(&record, &s)?;
    let outcome = orca(&[
        "agent",
        "launch",
        "--worktree",
        &format!("path:{}", root.display()),
        "--agent",
        "codex",
        "--prompt",
        &format!(
            "Continue the transferred task from this checkpoint.\n\n{}",
            string(&m, "note")?
        ),
    ])?;
    // Orca may open a surface even when the continuation prompt was never delivered.
    let prompt = &outcome["prompt"];
    let confirmed = prompt["delivery"] == "submit"
        && match prompt["outcome"].as_str() {
            Some("handed-to-terminal") => true,
            Some("journaled") => prompt["messageId"]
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
    let listing = orca(&[
        "terminal",
        "list",
        "--worktree",
        &format!("path:{}", string(item, "source")?),
    ])?;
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

fn source_codex(item: &Value, terminals: &[Value]) -> Result<Value> {
    let handle = string(item, "terminal")?;
    let source = Path::new(string(item, "source")?);
    let [terminal] = terminals else {
        bail!("expected one local Codex terminal in {}", source.display());
    };
    ensure!(
        terminal["handle"] == handle
            && terminal["executionHostId"] == "local"
            && terminal["agentIdentity"] == "codex"
            && terminal["connected"] == true
            && terminal["writable"] == true
            && terminal["orphaned"] != true
            && terminal["verdict"] == "live"
            && Path::new(string(terminal, "worktreePath")?).canonicalize()?
                == source.canonicalize()?,
        "selected terminal is not a verified live, writable Codex session in {}",
        source.display()
    );
    // An observed incarnation change means the pane now holds another process.
    Ok(
        json!({"handle": handle, "ptyId": terminal["ptyId"], "incarnationId": terminal["incarnationId"]}),
    )
}

fn wait_for_source_idle(handle: &str) -> Result<()> {
    let result = orca(&[
        "terminal",
        "wait",
        "--terminal",
        handle,
        "--for",
        "tui-idle",
        "--timeout-ms",
        "300000",
    ])?;
    let wait = &result["wait"];
    ensure!(
        wait["handle"] == handle
            && wait["condition"] == "tui-idle"
            && wait["status"] == "running"
            && wait["satisfied"] == true
            && wait["blockedReason"].is_null(),
        "source Codex is not ready for handoff (reason: {})",
        wait["blockedReason"]
    );
    Ok(())
}

fn checkpoint(item: &Value, dir: &Path) -> Result<()> {
    use std::os::unix::fs::OpenOptionsExt;
    let handle = string(item, "terminal")?;
    let note = dir.join("handoff.md");
    let receipt = dir.join("close-confirmed.json");
    let inventory = source_terminals(item)?;
    if receipt.exists() {
        let closed = load(&receipt)?;
        ensure!(
            closed["handle"] == handle && closed["ptyKilled"] == true && note.is_file()
                && inventory.is_empty(),
            "source has new sessions or its saved close receipt is incomplete; inspect before resuming"
        );
        return Ok(());
    }
    let identity = source_codex(item, &inventory)?;
    let intent = dir.join("close-requested.json");
    if intent.exists() {
        ensure!(
            load(&intent)? == identity,
            "source identity changed after a prior close request"
        );
    }
    wait_for_source_idle(handle)?;
    ensure!(
        source_codex(item, &source_terminals(item)?)? == identity,
        "source session changed"
    );

    // A new in-worktree directory binds each attempt to a fresh note and permits
    // the normal workspace-write sandbox to produce it. Copy the note to durable state.
    let attempt = tempfile::Builder::new()
        .prefix(".orca-offload-")
        .tempdir_in(string(item, "source")?)?;
    let request = attempt.path().join("handoff.md");
    orca(&["terminal", "send", "--terminal", handle, "--text",
        &format!("At a safe stopping point stop your jobs. Write the goal, constraints, changes, tests, open issues and next action atomically to this exact absolute path: {}. End your turn.", request.display()), "--enter"])?;
    let deadline = Instant::now() + Duration::from_secs(300);
    while request.symlink_metadata().is_err() {
        ensure!(
            Instant::now() < deadline,
            "checkpoint timed out; source terminal was left open"
        );
        std::thread::sleep(Duration::from_millis(200));
    }
    wait_for_source_idle(handle)?;
    let metadata = request.symlink_metadata()?;
    ensure!(
        metadata.is_file() && metadata.len() <= 64000,
        "expected a regular checkpoint note under 64 KB"
    );
    let mut text = String::new();
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&request)?
        .take(64001)
        .read_to_string(&mut text)?;
    ensure!(
        !text.trim().is_empty() && text.len() <= 64000 && !text.contains('\0'),
        "invalid checkpoint"
    );
    let mut stable = NamedTempFile::new_in(dir)?;
    std::io::Write::write_all(&mut stable, text.as_bytes())?;
    stable.as_file().sync_all()?;
    stable.persist(&note)?;
    ensure!(
        source_codex(item, &source_terminals(item)?)? == identity,
        "source session changed before close"
    );
    validate_source(item)?;
    save(&intent, &identity)?;
    let result = orca(&["terminal", "close", "--terminal", handle])?;
    let close = &result["close"];
    ensure!(
        close["handle"] == handle
            && close["ptyKilled"] == true
            && close["ptyStopVerdict"].is_null(),
        "source PTY stop is unconfirmed; inspect the source before retrying"
    );
    save(&receipt, close)?;
    ensure!(
        source_terminals(item)?.is_empty(),
        "source still has terminal sessions after close"
    );
    Ok(())
}
fn work(batch: &Path) -> Result<()> {
    let _lock = lock(&state()?.join("worker.lock"))?;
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
        if s["phase"] == "launched" {
            continue;
        }
        let result = (|| -> Result<()> {
            if s["phase"] == "queued" {
                s["base"] = json!(base(&c, item)?);
                s["phase"] = json!("checkpointing");
                save(&record, &s)?;
            }
            if s["phase"] == "checkpointing" {
                validate_source(item)?;
                checkpoint(item, &dir)?;
                s["phase"] = json!("checkpointed");
                save(&record, &s)?;
            }
            let p = dir.join("snapshot.zip");
            if s["phase"] == "checkpointed" {
                snapshot(
                    item,
                    string(&s, "base")?,
                    &fs::read_to_string(dir.join("handoff.md"))?,
                    &p,
                )?;
                s["bytes"] = json!(p.metadata()?.len());
                s["phase"] = json!("snapshotted");
                save(&record, &s)?;
            }
            let started = Instant::now();
            let r: Value = serde_json::from_slice(&remote(
                &c,
                &[
                    "_receive",
                    transfer,
                    string(item, "remote_repo_id")?,
                    string(item, "remote_repo_path")?,
                    &hash(File::open(&p)?)?,
                ],
                Some(File::open(&p)?),
            )?)?;
            ensure!(r["phase"] == "launched", "missing launch acknowledgement");
            s["workspace"] = r["workspace"].clone();
            s["path"] = r["path"].clone();
            s["phase"] = json!("launched");
            s["upload_restore_launch_seconds"] = json!(started.elapsed().as_secs_f64());
            if let Some(obj) = s.as_object_mut() {
                obj.remove("error");
            }
            Ok(())
        })();
        if let Err(e) = result {
            s["error"] = json!(format!("{e:#}"));
        }
        save(&record, &s)?;
    }
    Ok(())
}
fn spawn(batch: &Path) -> Result<()> {
    let log = OpenOptions::new()
        .create(true)
        .append(true)
        .open(batch.join("worker.log"))?;
    let mut cmd = Command::new(env::current_exe()?);
    cmd.arg("_worker")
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
    cmd.spawn()?;
    Ok(())
}
fn preview(c: &Value) -> Result<()> {
    let tmp = tempdir()?;
    let probe = tmp.path().join("probe");
    let n = 2 * 1024 * 1024;
    io::copy(
        &mut File::open("/dev/urandom")?.take(n),
        &mut File::create(&probe)?,
    )?;
    let start = Instant::now();
    let count = String::from_utf8(remote(c, &["_probe"], Some(File::open(probe)?))?)?;
    ensure!(count.trim() == n.to_string(), "invalid probe reply");
    let speed = n as f64 / start.elapsed().as_secs_f64();
    println!("Destination: {}", string(c, "ssh_host")?);
    let mut total = 0;
    for item in list(c, "workspaces")? {
        source_codex(item, &source_terminals(item)?)?;
        println!(
            "Registered server repository: {}",
            string(item, "remote_repo_path")?
        );
        let p = tmp.path().join("preview.zip");
        let excluded = snapshot(item, &base(c, item)?, "", &p)?;
        let size = p.metadata()?.len();
        total += size;
        println!(
            "{}: {size} bytes, ~{:.2}s transfer",
            string(item, "source")?,
            size as f64 / speed
        );
        if !excluded.is_empty() {
            println!("  Untracked files excluded: {excluded:?}");
        }
    }
    println!(
        "Batch: {total} bytes at {:.1} MB/s, ~{:.2}s transfer",
        speed / 1e6,
        total as f64 / speed
    );
    Ok(())
}
fn main_command() -> Result<()> {
    unsafe {
        libc::umask(0o077);
    }
    let args: Vec<String> = env::args().skip(1).collect();
    let cmd = args.first().map(String::as_str).unwrap_or("--help");
    let arg = || args.get(1).map(String::as_str).context("missing argument");
    let state = state()?;
    let batches = state.join("batches");
    match cmd {
        "--help" | "-h" => println!(
            "orca-offload preview CONFIG | start CONFIG | status [ID] [--json] | retry [ID]"
        ),
        "_probe" => println!("{}", io::copy(&mut io::stdin().lock(), &mut io::sink())?),
        "_base" => {
            let p = Path::new(arg()?);
            let repo_id = args.get(2).context("missing registered repository ID")?;
            let selected = orca(&["repo", "show", "--repo", &format!("id:{repo_id}")])?;
            let registered = string(&selected["repo"], "path")?;
            ensure!(
                p.canonicalize()? == Path::new(registered).canonicalize()?,
                "registered repository path mismatch"
            );
            println!(
                "{}",
                json!({"head":g(p,&["rev-parse","HEAD"])?,"origin":g(p,&["remote","get-url","origin"])?})
            );
        }
        "_receive" => println!("{}", receive(&args[1..])?),
        "_worker" => work(Path::new(arg()?))?,
        "preview" | "start" => {
            let mut c = load(Path::new(arg()?))?;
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
            if cmd == "preview" {
                return preview(&c);
            }
            fs::create_dir_all(&batches)?;
            let _lock = lock(&state.join("batches.lock"))?;
            for entry in fs::read_dir(&batches)? {
                let dir = entry?.path();
                let config = dir.join("config.json");
                if !config.is_file() {
                    continue;
                }
                for old in list(&load(&config)?, "workspaces")? {
                    if paths.contains(Path::new(string(old, "source")?)) {
                        let r = dir.join(valid_id(string(old, "id")?)?).join("state.json");
                        ensure!(
                            r.exists() && load(&r)?["phase"] == "launched",
                            "existing batch owns this workspace: {}",
                            dir.display()
                        );
                    }
                }
            }
            let name = id();
            let batch = batches.join(&name);
            fs::create_dir(&batch)?;
            save(&batch.join("config.json"), &c)?;
            save(&state.join("latest.json"), &json!(name))?;
            spawn(&batch)?;
            println!("Queued batch {name}");
        }
        "retry" | "status" => {
            let name = match args[1..].iter().find(|a| a.as_str() != "--json") {
                Some(x) => x.clone(),
                None => load(&state.join("latest.json"))?
                    .as_str()
                    .context("invalid latest batch")?
                    .into(),
            };
            let dir = batches.join(valid_id(&name)?);
            let c = load(&dir.join("config.json"))?;
            if cmd == "retry" {
                spawn(&dir)?;
                println!("Queued retry for {name}");
                return Ok(());
            }
            let mut rows = Vec::new();
            for item in list(&c, "workspaces")? {
                let p = dir.join(valid_id(string(item, "id")?)?).join("state.json");
                let mut r = if p.exists() {
                    load(&p)?
                } else {
                    json!({"phase":"queued"})
                };
                r["source"] = item["source"].clone();
                rows.push(r);
            }
            let v = json!({"batch_id":name,"workspaces":rows});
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
fn main() {
    if let Err(e) = main_command() {
        eprintln!("{e:#}");
        std::process::exit(1);
    }
}
