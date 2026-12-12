//! The coding agents a workspace can be handed off with.
//!
//! `id` is what Orca reports as a terminal's `agentIdentity` and accepts as
//! `orca agent launch --agent`, so it is also what batches record.

pub struct Agent {
    pub id: &'static str,
    /// Executable name, pinned by Quick Commands like the other tools.
    pub binary: &'static str,
    /// Read-only command that exits 0 when the agent is ready to run.
    pub login_check: &'static [&'static str],
    /// Whether `login_check` proves a sign-in or only that the agent runs.
    pub login_verified: bool,
    /// Resumes the most recent session in the current directory.
    pub resume: &'static str,
}

pub const AGENTS: &[Agent] = &[
    Agent {
        id: "codex",
        binary: "codex",
        login_check: &["login", "status"],
        login_verified: true,
        resume: "codex resume --last",
    },
    Agent {
        id: "claude",
        binary: "claude",
        login_check: &["auth", "status", "--json"],
        login_verified: true,
        resume: "claude --continue",
    },
    Agent {
        id: "mistral-vibe",
        binary: "vibe",
        // Vibe has no sign-in status command: its login may be a browser
        // sign-in or an API key, so only the executable itself is checked.
        login_check: &["--version"],
        login_verified: false,
        resume: "vibe --continue",
    },
];

/// Shown wherever a supported agent is described to a person.
pub const NAMES: &str = "Claude, Codex or Mistral Vibe";
/// Shown wherever an agent id is expected as an argument.
pub const IDS: &str = "codex, claude or mistral-vibe";

pub fn find(id: &str) -> Option<&'static Agent> {
    AGENTS.iter().find(|agent| agent.id == id)
}

pub fn supported(id: &str) -> bool {
    find(id).is_some()
}
