//! Noninteractive SSH policy; ordinary user host, identity and routing config remains active.
use std::process::Command;

pub(crate) const SSH_OPTIONS: &[&str] = &[
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "UpdateHostKeys=no",
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPath=none",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "PermitLocalCommand=no",
];

pub(crate) fn ssh() -> Command {
    let mut command = Command::new("ssh");
    command.args(SSH_OPTIONS);
    command
}

pub(crate) fn git_ssh_command() -> String {
    // Git appends options such as -p for ssh:// URLs before the destination,
    // and rejects destinations beginning with '-'. A trailing -- here would
    // incorrectly turn those Git-supplied options into the destination.
    format!(
        "ssh {} -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3",
        SSH_OPTIONS.join(" ")
    )
}
