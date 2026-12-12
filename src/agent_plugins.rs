//! `agents`: the Orca Offload plugin for Claude Code, Codex and Mistral Vibe.
//!
//! One plugin folder serves all three: Claude Code reads `.claude-plugin/`,
//! Codex `.codex-plugin/`, Vibe the Agent Plugins `plugin.json`. Its files are
//! compiled into this binary, so the skill always describes the commands of the
//! helper that installed it. `agents install` writes them to a fixed folder and
//! registers that folder with each agent CLI found; running it again replaces
//! them with this build's copy.
use super::*;
use std::os::unix::fs::PermissionsExt;

macro_rules! plugin_files {
    ($($path:literal),* $(,)?) => {
        &[$(($path, include_str!(concat!("../agent-plugin/", $path)))),*]
    };
}

const FILES: &[(&str, &str)] = plugin_files![
    ".agents/plugins/marketplace.json",
    ".claude-plugin/marketplace.json",
    "plugins/orca-offload/.claude-plugin/plugin.json",
    "plugins/orca-offload/.codex-plugin/plugin.json",
    "plugins/orca-offload/plugin.json",
    "plugins/orca-offload/ai.mistral.vibe/hooks.toml",
    "plugins/orca-offload/hooks/hooks.json",
    "plugins/orca-offload/hooks/session-context.sh",
    "plugins/orca-offload/skills/orca-offload/SKILL.md",
    "plugins/orca-offload/skills/orca-offload/agents/openai.yaml",
];

/// The digest of the embedded plugin, for the development revision.
pub fn sources() -> impl Iterator<Item = &'static str> {
    FILES.iter().map(|(_, text)| *text)
}

const NAME: &str = "orca-offload";
const SELECTOR: &str = "orca-offload@orca-offload";
const PLACEHOLDER: &str = "\"0.0.0-dev\"";

fn home() -> Result<PathBuf> {
    let home = PathBuf::from(env::var_os("HOME").context("missing HOME")?);
    ensure!(home.is_absolute(), "HOME must be absolute");
    Ok(home)
}

fn root() -> Result<PathBuf> {
    Ok(home()?.join(".local/share/orca-offload/agent-plugin"))
}

fn vibe_link() -> Result<PathBuf> {
    let vibe_home = env::var_os("VIBE_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .map_or_else(|| home().map(|h| h.join(".vibe")), Ok)?;
    Ok(vibe_home.join("plugins").join(NAME))
}

/// Plugin version: the release without its `v`, or a prerelease naming the
/// development revision, so an agent sees every rebuild as an update.
fn version() -> String {
    match option_env!("ORCA_OFFLOAD_RELEASE_TAG").filter(|tag| !tag.is_empty()) {
        Some(tag) => tag.trim_start_matches('v').to_owned(),
        None => {
            let revision = setup::revision();
            let short: String = revision
                .trim_start_matches("dev-")
                .chars()
                .take(12)
                .collect();
            format!("0.0.0-dev.{short}")
        }
    }
}

fn write_files(root: &Path) -> Result<()> {
    let parent = root.parent().context("plugin folder has no parent")?;
    fs::create_dir_all(parent)?;
    let staging = tempfile::Builder::new()
        .prefix(".agent-plugin-")
        .tempdir_in(parent)?;
    let version = format!("\"{}\"", version());
    for (path, text) in FILES {
        let target = staging.path().join(path);
        fs::create_dir_all(target.parent().context("bad plugin path")?)?;
        let text = if path.ends_with(".json") {
            text.replace(PLACEHOLDER, &version)
        } else {
            (*text).to_owned()
        };
        fs::write(&target, text)?;
        let mode = if path.ends_with(".sh") { 0o755 } else { 0o644 };
        fs::set_permissions(&target, fs::Permissions::from_mode(mode))?;
    }
    for dir in ["", "plugins", "plugins/orca-offload"] {
        fs::set_permissions(staging.path().join(dir), fs::Permissions::from_mode(0o755))?;
    }
    // Swap whole folders: an agent reading the plugin never sees half of one.
    let old = parent.join(".agent-plugin-old");
    if old.exists() {
        fs::remove_dir_all(&old)?;
    }
    if root.symlink_metadata().is_ok() {
        ensure!(
            root.is_dir() && !root.symlink_metadata()?.file_type().is_symlink(),
            "{} is not a folder this helper made; move it away and retry",
            root.display()
        );
        fs::rename(root, &old)?;
    }
    fs::rename(staging.keep(), root)?;
    if old.exists() {
        fs::remove_dir_all(&old)?;
    }
    Ok(())
}

/// Finds an agent CLI the way the user's shell would, for registration only.
fn cli(name: &str) -> Option<PathBuf> {
    let mut dirs: Vec<PathBuf> = env::split_paths(&env::var_os("PATH").unwrap_or_default())
        .filter(|p| p.is_absolute())
        .collect();
    if let Ok(home) = home() {
        dirs.push(home.join(".local/bin"));
    }
    dirs.into_iter()
        .map(|d| d.join(name))
        .find(|p| fs::metadata(p).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0))
}

struct Step {
    agent: &'static str,
    ok: bool,
    detail: String,
}

/// Agent CLIs can wait on the network or a login; never let one hang install.sh.
const CLI_SECONDS: u64 = 120;

fn run_cli(program: &Path, args: &[&str]) -> Result<(bool, String)> {
    let mut command = Command::new(program);
    command.args(args).stdin(Stdio::null());
    let output = rpc_output(&mut command, CLI_SECONDS)
        .with_context(|| format!("running {} {}", program.display(), args.join(" ")))?;
    let text = String::from_utf8_lossy(&output.stdout).into_owned()
        + &String::from_utf8_lossy(&output.stderr);
    Ok((output.status.success(), clean(text.trim())))
}

fn failed(agent: &'static str, text: String) -> Result<Step> {
    Ok(Step {
        agent,
        ok: false,
        detail: text,
    })
}

// Claude Code re-points a marketplace added from another folder, accepts an
// installed plugin again, and loads a folder plugin in place, so each step's
// exit status is the whole answer.
fn claude(program: &Path, root: &Path) -> Result<Step> {
    let source = path(root)?;
    let (added, text) = run_cli(
        program,
        &["plugin", "marketplace", "add", source, "--scope", "user"],
    )?;
    if !added {
        return failed("Claude Code", text);
    }
    let (installed, text) = run_cli(program, &["plugin", "install", SELECTOR, "--scope", "user"])?;
    if !installed {
        return failed("Claude Code", text);
    }
    Ok(Step {
        agent: "Claude Code",
        ok: true,
        detail: "plugin installed; start a new session (or /reload-plugins) to load it. The skill is /orca-offload:orca-offload.".to_owned(),
    })
}

// Codex accepts the same folder again but refuses a marketplace of this name
// added from elsewhere (an older install path or a Git checkout): that one is
// replaced, since it is this plugin's own marketplace name.
fn codex(program: &Path, root: &Path) -> Result<Step> {
    let source = path(root)?;
    let (mut added, mut text) = run_cli(program, &["plugin", "marketplace", "add", source])?;
    if !added {
        let (removed, removal) = run_cli(program, &["plugin", "marketplace", "remove", NAME])?;
        if !removed {
            return failed("Codex", format!("{text} {removal}"));
        }
        (added, text) = run_cli(program, &["plugin", "marketplace", "add", source])?;
    }
    if !added {
        return failed("Codex", text);
    }
    // A copy is cached at install; adding again caches this build's version.
    let (installed, text) = run_cli(program, &["plugin", "add", SELECTOR])?;
    if !installed {
        return failed("Codex", text);
    }
    Ok(Step {
        agent: "Codex",
        ok: true,
        detail: "plugin installed; start a new session to load it and use $orca-offload. Its session-start hook runs once you trust it in /hooks.".to_owned(),
    })
}

fn vibe(root: &Path) -> Result<Step> {
    let link = vibe_link()?;
    let target = root.join("plugins").join(NAME);
    match link.symlink_metadata() {
        Ok(meta) if meta.file_type().is_symlink() && fs::read_link(&link)? == target => {}
        Ok(_) => {
            return Ok(Step {
                agent: "Mistral Vibe",
                ok: false,
                detail: format!(
                    "{} exists and is not this helper's link; leaving it alone",
                    link.display()
                ),
            })
        }
        Err(_) => {
            fs::create_dir_all(link.parent().context("bad Vibe plugin path")?)?;
            std::os::unix::fs::symlink(&target, &link)?;
        }
    }
    Ok(Step {
        agent: "Mistral Vibe",
        ok: true,
        detail: format!(
            "plugin linked at {}; run /reload-plugins in a session or start a new one. The skill is /orca-offload:orca-offload.",
            link.display()
        ),
    })
}

fn install() -> Result<()> {
    let root = root()?;
    write_files(&root)?;
    println!("Agent plugin {} written to {}", version(), root.display());
    let mut steps = Vec::new();
    match cli("claude") {
        Some(program) => steps.push(claude(&program, &root)?),
        None => steps.push(Step {
            agent: "Claude Code",
            ok: true,
            detail: "not installed; skipped".into(),
        }),
    }
    match cli("codex") {
        Some(program) => steps.push(codex(&program, &root)?),
        None => steps.push(Step {
            agent: "Codex",
            ok: true,
            detail: "not installed; skipped".into(),
        }),
    }
    if cli("vibe").is_some() || vibe_link()?.parent().is_some_and(Path::exists) {
        steps.push(vibe(&root)?);
    } else {
        steps.push(Step {
            agent: "Mistral Vibe",
            ok: true,
            detail: "not installed; skipped".into(),
        });
    }
    for step in &steps {
        println!("{}: {}", step.agent, step.detail);
    }
    ensure!(
        steps.iter().all(|s| s.ok),
        "Some agents could not be set up; see above. Rerun `orca-offload agents install` after resolving it."
    );
    Ok(())
}

fn remove() -> Result<()> {
    if let Some(program) = cli("claude") {
        let _ = run_cli(
            &program,
            &["plugin", "uninstall", SELECTOR, "--scope", "user"],
        );
        let _ = run_cli(&program, &["plugin", "marketplace", "remove", NAME]);
    }
    if let Some(program) = cli("codex") {
        let _ = run_cli(&program, &["plugin", "remove", SELECTOR]);
        let _ = run_cli(&program, &["plugin", "marketplace", "remove", NAME]);
    }
    let link = vibe_link()?;
    if link
        .symlink_metadata()
        .is_ok_and(|m| m.file_type().is_symlink())
        && fs::read_link(&link)? == root()?.join("plugins").join(NAME)
    {
        fs::remove_file(&link)?;
    }
    let root = root()?;
    if root.is_dir() {
        fs::remove_dir_all(&root)?;
    }
    println!("Removed the Orca Offload agent plugin.");
    Ok(())
}

pub fn run(args: &[String]) -> Result<()> {
    match args {
        [cmd] if cmd == "install" => install(),
        [cmd] if cmd == "remove" => remove(),
        _ => bail!("usage: agents install | agents remove"),
    }
}
