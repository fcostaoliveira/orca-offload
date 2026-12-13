//! Bound each RPC stream while its process is running. An inherited pipe writer
//! must not extend the deadline or keep a completed RPC open.
use anyhow::{bail, ensure, Context, Result};
use std::io::{self, Read};
use std::os::fd::AsRawFd;
use std::os::unix::process::CommandExt;
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

const OUTPUT_LIMIT: usize = 8 * 1024 * 1024;

fn nonblocking(stream: &impl AsRawFd) -> io::Result<()> {
    let fd = stream.as_raw_fd();
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn read_available(reader: &mut impl Read, bytes: &mut Vec<u8>, limit: usize) -> Result<bool> {
    let mut buffer = [0; 16384];
    loop {
        match reader.read(&mut buffer) {
            Ok(0) => return Ok(true),
            Ok(n) => {
                ensure!(n <= limit - bytes.len(), "RPC output too large");
                bytes.extend_from_slice(&buffer[..n]);
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => return Ok(false),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error.into()),
        }
    }
}

pub(super) fn rpc_output(cmd: &mut Command, default_seconds: u64) -> Result<Output> {
    rpc_output_watched(cmd, default_seconds, &mut || {})
}

/// `watch` is called every few milliseconds while the command runs, so a
/// caller can observe how far the command has read its input.
pub(super) fn rpc_output_watched(
    cmd: &mut Command,
    default_seconds: u64,
    watch: &mut dyn FnMut(),
) -> Result<Output> {
    let seconds = match std::env::var("ORCA_OFFLOAD_RPC_TIMEOUT_SECONDS") {
        Ok(value) => value.parse::<u64>().context("invalid RPC timeout")?,
        Err(std::env::VarError::NotPresent) => default_seconds,
        Err(e) => return Err(e.into()),
    };
    ensure!(
        (1..=3600).contains(&seconds),
        "RPC timeout must be between 1 and 3600 seconds"
    );
    capture(cmd, Duration::from_secs(seconds), OUTPUT_LIMIT, watch)
}

fn capture(
    cmd: &mut Command,
    timeout: Duration,
    limit: usize,
    watch: &mut dyn FnMut(),
) -> Result<Output> {
    let mut child = cmd
        .process_group(0)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let mut out = child.stdout.take().unwrap();
    let mut err = child.stderr.take().unwrap();
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    let deadline = Instant::now() + timeout;
    let status = (|| {
        nonblocking(&out)?;
        nonblocking(&err)?;
        loop {
            let out_eof = read_available(&mut out, &mut stdout, limit)?;
            let err_eof = read_available(&mut err, &mut stderr, limit)?;
            watch();
            if let Some(status) = child.try_wait()? {
                return Ok(status);
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                bail!("RPC deadline exceeded after {}s; verify any remote side effect before retrying", timeout.as_secs());
            }
            let mut fds = [
                libc::pollfd {
                    fd: if out_eof { -1 } else { out.as_raw_fd() },
                    events: libc::POLLIN,
                    revents: 0,
                },
                libc::pollfd {
                    fd: if err_eof { -1 } else { err.as_raw_fd() },
                    events: libc::POLLIN,
                    revents: 0,
                },
            ];
            let result =
                unsafe { libc::poll(fds.as_mut_ptr(), 2, remaining.as_millis().min(20) as i32) };
            if result < 0 {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::Interrupted {
                    return Err(error.into());
                }
            }
        }
    })();
    let status = match status {
        Ok(status) => status,
        Err(error) => {
            // The unreaped group leader still owns this pid.
            unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
            child.wait()?;
            return Err(error);
        }
    };
    read_available(&mut out, &mut stdout, limit)?;
    read_available(&mut err, &mut stderr, limit)?;
    Ok(Output {
        status,
        stdout,
        stderr,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn streams_are_separately_bounded_before_child_exit() {
        for redirect in ["", " >&2"] {
            let mut command = Command::new("sh");
            command
                .arg("-c")
                .arg(format!("printf 12345{redirect}; sleep 3"));
            let error = capture(&mut command, Duration::from_secs(1), 4, &mut || {}).unwrap_err();
            assert!(error.to_string().contains("output too large"));
        }
        let mut command = Command::new("sh");
        command.args(["-c", "printf 1234; printf 5678 >&2"]);
        let output = capture(&mut command, Duration::from_secs(1), 4, &mut || {}).unwrap();
        assert_eq!(output.stdout, b"1234");
        assert_eq!(output.stderr, b"5678");
    }

    #[test]
    fn stalled_child_is_killed_at_the_deadline() {
        let started = Instant::now();
        let mut command = Command::new("sh");
        // The grandchild inherits both pipes; neither may extend the deadline.
        command.args(["-c", "sleep 30 & sleep 30"]);
        let error = capture(&mut command, Duration::from_secs(1), 4, &mut || {}).unwrap_err();
        assert!(error.to_string().contains("RPC deadline exceeded after 1s"));
        assert!(started.elapsed() < Duration::from_secs(10));
    }
}
